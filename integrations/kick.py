import discord
import logging
import systems.kick_api
import aiohttp
import asyncio
import io
from urllib.parse import urlsplit
from database.db_stream_alerts import get_monitored_channel, get_subscriptions_for_channel
from cogs.utils import get_lang
from database import db_live_streams, db_stream_alerts
from discord.ext import commands
from systems import background, live_embed, live_updates
from systems.alert_dispatch import dispatch_alerts, stream_came_back, stream_went_offline
from systems.downloads import read_limited

log = logging.getLogger(__name__)

MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024  # Sicherheitsgrenze für den Thumbnail-Download
THUMBNAIL_HOST = "web.kick.com"         # liefert Kicks Livestream-API als Vorschaubild (laut Logs immer)


def is_kick_thumbnail_url(url: object) -> bool:
    """Nur https://web.kick.com/… ohne Port oder Zugangsdaten (user@ / user:pw@ / :pw@ setzen alle username)."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and parts.hostname == THUMBNAIL_HOST and port is None and parts.username is None


def _check_redirect(thumb_url: str, final_url: str) -> bool:
    """Leitet Kick weiter, muss auch das Ziel https sein. Ein anderer Host wird geloggt, damit er auffällt."""
    if final_url == thumb_url:
        return True
    if urlsplit(final_url).scheme != "https":
        log.warning("Kick-Thumbnail: Weiterleitung ohne https verworfen: %s → %s", thumb_url, final_url)
        return False
    if urlsplit(final_url).hostname != THUMBNAIL_HOST:
        log.info("Kick-Thumbnail: weitergeleitet auf %s", urlsplit(final_url).hostname)
    return True


class Kick(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._background_tasks: set[asyncio.Task] = set()

    async def cog_unload(self):
        for task in list(self._background_tasks):
            task.cancel()

    def _spawn_background(self, coro):
        return background.spawn(coro, name="kick-thumbnail", group=self._background_tasks)

    async def kick_process_notification(self, data: dict):
        broadcaster = data.get("broadcaster", {})
        broadcaster_id = str(broadcaster.get("user_id"))
        is_live = bool(data.get("is_live", False))

        channel = await get_monitored_channel("kick", broadcaster_id)
        if channel is None:
            log.warning("Notification für unbekannten Kick-Kanal ID %s erhalten.", broadcaster_id)
            return

        streamer_name = channel.get("streamer_name", "Streamer")
        streamer_slug = channel.get("streamer_name", "").lower()

        if not is_live:
            await stream_went_offline(channel["id"])
            return
        if await stream_came_back(channel["id"]):
            log.info("Kick: %s ist innerhalb der Schonfrist wieder live — kein neuer Alert.", streamer_name)
            return
        await db_stream_alerts.set_live_status(channel["id"], True)

        enriched_data = dict(data)
        thumb_url: str | None = None

        try:
            livestream_info = None
            for attempt in range(3):
                livestream_info = await systems.kick_api.get_kick_livestream(broadcaster_id)
                if livestream_info:
                    break
                if attempt < 2:
                    await asyncio.sleep(5)  # Kick-API listet den Stream evtl. erst nach ein paar Sekunden

            if livestream_info:
                log.info("Kick-Livestream-Info für %s: %s", broadcaster_id, livestream_info)
                enriched_data.update(livestream_info)
                raw_thumb = livestream_info.get("thumbnail")
                if is_kick_thumbnail_url(raw_thumb):
                    thumb_url = raw_thumb
                elif raw_thumb:
                    log.warning("Kick: Thumbnail von unerwarteter Adresse wird nicht geladen: %r", raw_thumb)
                else:
                    log.warning("Kick: kein verwertbares Thumbnail in den Livestream-Daten (%r).", raw_thumb)
            else:
                log.warning("Kick: Livestream-API lieferte für %s auch nach 3 Versuchen keine Daten.", broadcaster_id)
        except Exception:
            log.exception("Konnte Kick-Livestream-Details für %s nicht laden.", broadcaster_id)

        stream = stream_state(streamer_slug, enriched_data)
        await live_embed.remember(channel["id"], stream)

        subs = await get_subscriptions_for_channel(channel["id"])
        sent_messages = await dispatch_alerts(
            self.bot,
            platform="kick",
            subs=subs,
            is_live=True,
            streamer_name=streamer_name,
            build_live_embed=lambda lang: live_embed.build_live_embed(lang, "kick", streamer_name, stream),
            stream_url=stream["url"],
        )

        # Hintergrund-Task: Sobald AWS S3 fertig ist, das Vorschaubild nachreichen
        if sent_messages and thumb_url:
            self._spawn_background(
                self._enrich_thumbnail_background(sent_messages, thumb_url, channel["id"], streamer_name))

    async def kick_process_metadata(self, data: dict):
        """livestream.metadata.updated: Titel, Kategorie oder „ab 18“ während des Streams geändert."""
        broadcaster_id = str((data.get("broadcaster") or {}).get("user_id"))
        channel = await get_monitored_channel("kick", broadcaster_id)
        if channel is None:
            log.warning("Metadata-Event für unbekannten Kick-Kanal ID %s erhalten.", broadcaster_id)
            return
        meta = data.get("metadata") or {}
        category = meta.get("category") if isinstance(meta.get("category"), dict) else {}
        await live_updates.metadata_changed(
            self.bot, "kick", channel["id"], channel.get("streamer_name", "Streamer"),
            title=meta.get("title"),
            category_id=category.get("id"),
            category_name=category.get("name"),
            mature=bool(meta["has_mature_content"]) if "has_mature_content" in meta else None,
        )

    async def _enrich_thumbnail_background(self, messages: list[discord.Message], thumb_url: str, monitored_channel_id: int,
                                           streamer_name: str):
        """Wartet nicht-blockierend auf S3 (alle 45s), verifiziert echte Bilddaten und hängt das Bild an die
        Live-Nachrichten. Das Embed wird dabei aus dem aktuellen Stand neu gebaut, nicht aus dem beim Senden."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/128.0.0.0 Safari/537.36",
            "Referer": "https://kick.com/",
        }
        image_ready = False

        # Bis zu 270 Sekunden prüfen (6x alle 45 Sekunden)
        async with aiohttp.ClientSession(headers=headers) as session:
            for attempt in range(6):
                await asyncio.sleep(45)
                try:
                    # Echtes GET, aber nur den Header und ggf. die ersten Bytes streamen
                    timeout = aiohttp.ClientTimeout(total=5)
                    async with session.get(thumb_url, timeout=timeout) as resp:
                        if not _check_redirect(thumb_url, str(resp.url)):
                            return
                        content_type = resp.headers.get("Content-Type", "")
                        content_length = int(resp.headers.get("Content-Length", 0))

                        # Prüfen, ob es wirklich ein Bild ist und echte Daten enthält (> 5 KB)
                        if resp.status == 200 and "image" in content_type:
                            if content_length > 5120:
                                image_ready = True
                            else:
                                chunk = await resp.content.read(6000)
                                if len(chunk) > 5120:
                                    image_ready = True

                        if image_ready:
                            log.info("Kick-Thumbnail auf S3 bereit & valide (Versuch %s/6): %s", attempt + 1, thumb_url)
                            break

                        log.debug(
                            "Kick-Thumbnail noch unvollständig (Status %s, Typ: %s, Größe: %s, Versuch %s/6)",
                            resp.status, content_type, content_length, attempt + 1
                        )
                except Exception as e:
                    log.debug("Kick-Thumbnail-Check fehlgeschlagen (Versuch %s/6): %s", attempt + 1, e)

        if not image_ready:
            log.info("Kick-Thumbnail nach 270s noch immer nicht valide auf S3 verfügbar: %s", thumb_url)
            return

        # Bild selbst laden und als Anhang hochladen: Discord muss dann nichts mehr
        # vom Kick-CDN holen (Bot-Blocking, Hotlink-Schutz, Query-Parameter-Probleme)
        image_bytes = None
        try:
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(thumb_url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200 and _check_redirect(thumb_url, str(resp.url)):
                        image_bytes = await read_limited(resp, MAX_THUMBNAIL_BYTES) or None   # leer zählt nicht
        except Exception:
            log.exception("Konnte Kick-Thumbnail nicht herunterladen: %s", thumb_url)

        if image_bytes is None:
            log.warning("Kick-Thumbnail konnte nicht geladen werden, Embed bleibt ohne Bild: %s", thumb_url)
            return

        # Stream inzwischen (vorläufig) beendet: Die Nachricht ist schon/gleich die Offline-Nachricht —
        # das alte Live-Embed nicht zurückschreiben
        monitored = await db_stream_alerts.get_monitored_channel_by_id(monitored_channel_id)
        if not monitored or not monitored.get("live") or monitored.get("offline_since"):
            log.info("Kick-Thumbnail: Stream inzwischen offline — Vorschaubild wird nicht mehr eingefügt.")
            return

        if not await db_live_streams.set_image_attached(monitored_channel_id):
            log.info("Kick-Thumbnail: kein gespeicherter Stand mehr für %s — Vorschaubild wird nicht eingefügt.",
                     monitored_channel_id)
            return
        stream = await db_live_streams.get(monitored_channel_id)

        # Pro Nachricht eigenes File-Objekt, ein BytesIO ist nach dem Senden verbraucht
        for msg in messages:
            try:
                embed = live_embed.build_live_embed(await get_lang(msg.guild.id), "kick", streamer_name, stream)
                file = discord.File(io.BytesIO(image_bytes), filename=live_embed.ATTACHED_IMAGE)
                await msg.edit(embed=embed, attachments=[file])
            except (discord.NotFound, discord.Forbidden):
                pass
            except Exception:
                log.exception("Fehler beim Aktualisieren der Thumbnail-URL für Nachricht %s", msg.id)


def stream_state(slug: str, data: dict) -> dict:
    """Stand für live_streams aus dem Webhook-Event, ergänzt um Kicks Livestream-Daten (users/livestreams)."""
    category = data.get("category")
    category = category if isinstance(category, dict) else {}
    avatar = (
        (data.get("broadcaster_user") or {}).get("profile_picture")
        or (data.get("broadcaster") or {}).get("profile_picture")
        or data.get("profile_picture")
    )
    return {
        "url": f"https://kick.com/{slug}",
        "title": data.get("title"),
        "category_id": category.get("id"),
        "category_name": category.get("name"),
        "mature": bool(data.get("has_mature_content")),
        "avatar_url": avatar,
    }


async def setup(bot):
    await bot.add_cog(Kick(bot))

