import logging
from discord.ext import commands, tasks
from database import db_stream_alerts, db_youtube_uploads
from systems import live_embed, youtube_uploads, youtube_websub
from systems.alert_dispatch import dispatch_alerts, end_stream_now
from systems.youtube_api import get_recent_uploads, get_videos, QuotaExceededError

log = logging.getLogger(__name__)

POLL_INTERVAL_MINUTES = 15
# So viele der neuesten Uploads je Abfrage: Mehrere Videos innerhalb von 15 Minuten gehen nicht verloren.
# Kostet dasselbe wie eins (1 Unit).
RECENT_UPLOADS = youtube_uploads.RECENT_UPLOADS
WEBSUB_RENEW_HOURS = 6

class YoutubePolling(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.poll_youtube_channels.start()
        self.cleanup_seen_videos.start()
        self.renew_websub.start()

    async def cog_unload(self):
        self.poll_youtube_channels.cancel()
        self.cleanup_seen_videos.cancel()
        self.renew_websub.cancel()

    @tasks.loop(hours=WEBSUB_RENEW_HOURS)
    async def renew_websub(self):
        """Push-Abos anfragen bzw. vor dem Ablauf erneuern (beim Start auch das Nachrüsten bestehender Kanäle)."""
        if not youtube_websub.enabled():
            return
        try:
            stats = await youtube_websub.renew_subscriptions()
        except Exception:
            log.exception("YouTube-Push: Abos nicht erneuert.")
            return
        log.info("YouTube-Push: %(active)s Abos aktiv, %(requested)s angefragt, %(failed)s fehlgeschlagen, "
                 "%(waiting)s warten auf Bestätigung.", stats)

    async def handle_push(self, channel_id: str, video_id: str):
        """Von integrations/webhook.py: YouTube meldet ein neues oder geändertes Video."""
        channel = await db_stream_alerts.get_monitored_channel("youtube", channel_id)
        if channel is None or not channel.get("youtube_uploads_playlist_id"):
            return   # nicht (mehr) überwacht
        try:
            video = await youtube_uploads.handle_push(self.bot, channel, video_id)
            # Livestream: nicht auf die nächste Abfrage warten (falls YouTube beim Start bzw. Ende überhaupt pusht).
            # Ein geplanter Stream ist beim Start schon gesehen (Push beim Anlegen) — dann zählt die gemerkte Art.
            if video is not None:
                stream_push = video["is_stream"] and video["live_broadcast_content"] == "live"
            else:
                stream_push = await db_youtube_uploads.seen_kind(channel["id"], video_id) == "live"
            if stream_push:
                await self._check_channel(channel)
        except QuotaExceededError:
            log.warning("YouTube-Quota erschöpft — Push für %s verschoben auf die nächste Abfrage.", channel_id)
        except Exception:
            log.exception("YouTube-Push für %s (%s) nicht verarbeitet.", channel.get("streamer_name"), video_id)

    @tasks.loop(hours=24)
    async def cleanup_seen_videos(self):
        try:
            if removed := await db_youtube_uploads.cleanup():
                log.info("YouTube: %s alte Einträge gesehener Videos gelöscht.", removed)
        except Exception:
            log.exception("YouTube: gesehene Videos nicht aufgeräumt.")

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
    async def poll_youtube_channels(self):
        try:
            channels = await db_stream_alerts.get_monitored_channels_by_platform("youtube")
        except Exception:
            log.exception("Konnte überwachte YouTube-Kanäle nicht laden.")
            return

        if not channels:
            return

        log.info("Starte YouTube-Poll für %s Kanäle...", len(channels))

        for channel in channels:
            try:
                await self._check_channel(channel)
            except QuotaExceededError:
                log.warning("YouTube-Quota erschöpft — Poll-Zyklus wird abgebrochen, Rest verschoben auf nächsten Lauf.")
                break
            except Exception:
                log.exception("Fehler beim Pollen von YouTube-Kanal %s.", channel.get("streamer_name"))

    async def _check_channel(self, channel: dict):
        # Gesperrt wie handle_push: frischer Stand aus der Datenbank, der Push kann ihn gerade geändert haben
        async with youtube_uploads.channel_lock(channel["id"]):
            channel = await db_stream_alerts.get_monitored_channel_by_id(channel["id"])
            if channel is not None:
                await self._check_channel_locked(channel)

    async def _check_channel_locked(self, channel: dict):
        playlist_id = channel.get("youtube_uploads_playlist_id")
        if not playlist_id:
            log.warning("Kein uploads_playlist_id für %s gespeichert — überspringe.", channel["streamer_name"])
            return

        recent_ids = await get_recent_uploads(playlist_id, RECENT_UPLOADS)
        if not recent_ids:
            return
        # Ein Abruf für das neueste Video (Live-Status) und alle noch nicht gesehenen (neue Uploads)
        unseen_ids = [video_id for video_id in await db_youtube_uploads.unseen(channel["id"], recent_ids)
                      if not youtube_uploads.is_pending(channel["id"], video_id)]   # verarbeitet gerade ein Push
        videos = await get_videos(list(dict.fromkeys([recent_ids[0], *unseen_ids])))

        try:
            await youtube_uploads.process_new_videos(self.bot, channel, unseen_ids, videos)
        except QuotaExceededError:
            raise
        except Exception:   # Der Live-Status darf daran nicht scheitern
            log.exception("Neue Videos von %s nicht verarbeitet.", channel.get("streamer_name"))

        status = videos.get(recent_ids[0])
        if status is None:
            return

        previous_video_id = channel.get("youtube_last_video_id")
        previous_live     = bool(channel.get("live"))
        new_video_id      = status["video_id"]
        is_live_now       = status["live_broadcast_content"] == "live"

        video_changed = new_video_id != previous_video_id

        # Nichts hat sich geändert — weder Video noch Live-Status
        if not video_changed and is_live_now == previous_live:
            return

        await db_stream_alerts.set_youtube_last_video_id(channel["id"], new_video_id)
        streamer_name = channel["streamer_name"]

        # Fall A: War live, ist jetzt nicht mehr live (egal ob gleiches oder neues Video) -> Live-Nachricht als
        # beendet bearbeiten. Ohne Schonfrist: Bei 15 Minuten Abfrage-Intervall fällt ein kurzer Abbruch kaum auf.
        if previous_live and not is_live_now:
            await end_stream_now(self.bot, channel["id"])
        await db_stream_alerts.set_live_status(channel["id"], is_live_now)
        subs = await db_stream_alerts.get_subscriptions_for_channel(channel["id"])

        # Fall B: Ist jetzt live (egal ob vorher live oder nicht) -> Live-Alert
        if is_live_now:
            stream = stream_state(status)
            await live_embed.remember(channel["id"], stream)
            await dispatch_alerts(
                self.bot,
                platform="youtube",
                subs=subs,
                is_live=True,
                streamer_name=streamer_name,
                build_live_embed=lambda lang: live_embed.build_live_embed(lang, "youtube", streamer_name, stream),
                stream_url=stream["url"],
                dedupe=False,  # YouTube war bisher nicht Teil der plattformübergreifenden Duplikat-Logik
            )

    @poll_youtube_channels.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    @cleanup_seen_videos.before_loop
    async def before_cleanup(self):
        await self.bot.wait_until_ready()

    @renew_websub.before_loop
    async def before_renew(self):
        await self.bot.wait_until_ready()


def stream_state(status: dict) -> dict:
    """Stand für live_streams aus dem Video-Status (YouTube kennt keine Kategorie)."""
    return {
        "url": f"https://youtube.com/watch?v={status['video_id']}",
        "title": status.get("title"),
        "image_url": status.get("thumbnail_url"),
    }


async def setup(bot):
    await bot.add_cog(YoutubePolling(bot))