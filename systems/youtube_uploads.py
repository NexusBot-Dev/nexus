"""Benachrichtigung bei neuen YouTube-Videos und Shorts.

Die 15-Minuten-Abfrage (integrations/youtube_polling.py) holt die letzten Uploads eines Kanals und gibt die noch
nicht gesehenen hierher. Mit Push (systems/youtube_websub.py) kommt ein neues Video meist schon vorher über
handle_push. Jedes Video wird höchstens einmal gemeldet (youtube_videos_seen), und nur, wenn es höchstens MAX_AGE
alt ist. Einstellungen je YouTube-Eintrag in youtube_upload_settings — ohne Zeile ist alles aus.

Livestreams, geplante Streams und Premieren laufen weiter über den Live-Alert, nicht hier.
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import discord

from cogs.utils import get_lang
from config import NEXUS_FOOTER
from database import db_limits, db_stream_alerts, db_youtube_uploads
from systems import youtube_api
from systems.alert_dispatch import ALERT_CONCURRENCY, _resolve_channel, send_alert_message
from systems.live_embed import PLATFORM_COLORS
from systems.premium import is_premium

log = logging.getLogger(__name__)

# Ältere Videos werden nur gemerkt, nicht gemeldet — z. B. ein altes Video, das von privat auf öffentlich geht
MAX_AGE = timedelta(hours=24)
TITLE_LENGTH = 100     # je Video in der Liste bei mehreren Uploads
RECENT_UPLOADS = 5     # so viele der neuesten Uploads je Abfrage (kostet dasselbe wie eins)

_shorts_check_warned = False   # Warnung, wenn die Shorts-Liste nicht mehr funktioniert: einmal je Start

# Push: Ein kurzes Video steht direkt nach dem Upload eventuell noch nicht in der Shorts-Liste. Dann nach diesen
# Wartezeiten erneut prüfen (Sekunden: nach 2 und nach 5 Minuten), erst danach gilt es als Video.
SHORT_RECHECK_DELAYS = (120, 180)

# Je Kanal eine Sperre: Push und Abfrage dürfen dasselbe Video nicht gleichzeitig „ungesehen“ finden
_channel_locks: dict[int, asyncio.Lock] = {}
# Videos, die ein Push gerade verarbeitet (z. B. während des Nachprüfens) — die Abfrage lässt sie so lange aus
_pending: set[tuple[int, str]] = set()


def channel_lock(monitored_channel_id: int) -> asyncio.Lock:
    return _channel_locks.setdefault(monitored_channel_id, asyncio.Lock())


def is_pending(monitored_channel_id: int, video_id: str) -> bool:
    return (monitored_channel_id, video_id) in _pending


@dataclass(frozen=True)
class Upload:
    video_id: str
    kind: str                    # "video" | "short"
    title: str
    duration: int | None         # Sekunden
    image_url: str | None
    published_at: datetime | None

    @property
    def url(self) -> str:
        if self.kind == "short":
            return f"https://youtube.com/shorts/{self.video_id}"
        return f"https://youtube.com/watch?v={self.video_id}"


async def classify(uploads_playlist_id: str, video: dict) -> str:
    """„live“ (Livestream, geplant, Premiere, Aufzeichnung), „video“ oder „short“."""
    global _shorts_check_warned
    if video["is_stream"]:
        return "live"
    if video["duration"] is not None and video["duration"] > youtube_api.SHORT_MAX_SECONDS:
        return "video"
    try:
        return "short" if await youtube_api.is_short(uploads_playlist_id, video["video_id"]) else "video"
    except youtube_api.QuotaExceededError:
        raise
    except Exception:
        # Shorts-Liste geht nicht mehr: kurze Videos lieber als Short behandeln — Server mit „Shorts aus“ bekommen
        # dann ein Video zu wenig statt einer Flut von Shorts
        if not _shorts_check_warned:
            _shorts_check_warned = True
            log.warning("YouTube-Shorts-Liste nicht abrufbar — kurze Videos gelten als Shorts.", exc_info=True)
        return "short"


async def process_new_videos(bot, channel: dict, unseen_ids: list[str], videos: dict[str, dict],
                             kinds: dict[str, str] | None = None) -> int:
    """Noch nicht gesehene Videos eines Kanals einordnen, merken und melden. unseen_ids: neuestes zuerst.
    kinds: schon eingeordnete Videos (Push). Gibt die Zahl der gemeldeten Videos zurück."""
    monitored_channel_id = channel["id"]
    playlist_id = channel["youtube_uploads_playlist_id"]
    known = [video_id for video_id in unseen_ids if video_id in videos]   # private/gelöschte fehlen in `videos`
    if not known:
        return 0

    had_history = await db_youtube_uploads.has_history(monitored_channel_id)
    sorted_videos = [videos[video_id] for video_id in reversed(known)]   # älteste zuerst
    known_kinds = kinds or {}
    kinds = [known_kinds.get(video["video_id"]) or await classify(playlist_id, video) for video in sorted_videos]
    # Vor dem Posten merken: Ein Fehler beim Posten führt so höchstens zu einer fehlenden, nie zu doppelten Meldungen
    await db_youtube_uploads.mark_seen(
        monitored_channel_id, [(video["video_id"], kind) for video, kind in zip(sorted_videos, kinds)])

    if not had_history:
        log.info("YouTube-Kanal %s: %d Videos gemerkt (erster Abruf, nichts gemeldet).",
                 channel["streamer_name"], len(known))
        return 0

    now = datetime.now(timezone.utc)
    uploads = [
        Upload(video_id=video["video_id"], kind=kind, title=video["title"], duration=video["duration"],
               image_url=video["large_thumbnail_url"], published_at=video["published_at"])
        for video, kind in zip(sorted_videos, kinds)
        if kind != "live" and video["published_at"] is not None and now - video["published_at"] <= MAX_AGE
    ]
    if not uploads:
        return 0
    await announce(bot, channel, uploads)
    return len(uploads)


async def remember_existing(channel: dict) -> None:
    """Neuer Kanal: die aktuellen Uploads gleich merken, ohne zu melden. Sonst würde ein Push, der vor der ersten
    Abfrage ankommt, nur gemerkt statt gemeldet (der erste Abruf eines Kanals meldet nichts)."""
    if await db_youtube_uploads.has_history(channel["id"]):
        return
    recent_ids = await youtube_api.get_recent_uploads(channel["youtube_uploads_playlist_id"], RECENT_UPLOADS)
    if recent_ids:
        # Ohne Vorgeschichte meldet process_new_videos nichts — es merkt nur (bot wird nicht gebraucht)
        await process_new_videos(None, channel, recent_ids, await youtube_api.get_videos(recent_ids))


def _maybe_short(video: dict, kind: str) -> bool:
    """Als Video eingeordnet, aber so kurz, dass es ein Short sein könnte, den die Shorts-Liste noch nicht kennt.
    Länge 0 oder unbekannt: YouTube verarbeitet das Video noch."""
    if kind != "video":
        return False
    duration = video["duration"]
    return not duration or duration <= youtube_api.SHORT_MAX_SECONDS


async def handle_push(bot, channel: dict, video_id: str, *, recheck_delays=SHORT_RECHECK_DELAYS) -> dict | None:
    """YouTube meldet ein neues oder geändertes Video. Gibt die Angaben zum Video zurück, wenn es neu war (für die
    Live-Prüfung), sonst None. Fehler beim Abruf: nichts gemerkt — die nächste Abfrage findet das Video."""
    monitored_channel_id = channel["id"]
    key = (monitored_channel_id, video_id)
    if key in _pending:
        return None   # derselbe Push kam doppelt
    _pending.add(key)
    try:
        if not await db_youtube_uploads.unseen(monitored_channel_id, [video_id]):
            return None   # schon bekannt, z. B. geänderter Titel
        video = (await youtube_api.get_videos([video_id])).get(video_id)
        if video is None:
            return None   # privat, gelöscht oder noch nicht abrufbar
        playlist_id = channel["youtube_uploads_playlist_id"]
        kind = await classify(playlist_id, video)
        for delay in recheck_delays:
            if not _maybe_short(video, kind):
                break
            await asyncio.sleep(delay)
            video = (await youtube_api.get_videos([video_id])).get(video_id)
            if video is None:
                return None
            kind = await classify(playlist_id, video)

        async with channel_lock(monitored_channel_id):
            # Während des Wartens kann der Kanal entfernt oder das Video von der Abfrage verarbeitet worden sein
            current = await db_stream_alerts.get_monitored_channel_by_id(monitored_channel_id)
            if current is None or not await db_youtube_uploads.unseen(monitored_channel_id, [video_id]):
                return None
            await process_new_videos(bot, current, [video_id], {video_id: video}, kinds={video_id: kind})
        return video
    finally:
        _pending.discard(key)


# ─── Melden ──────────────────────────────────────────────────────────────────

def _duration_text(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _link_text(title: str) -> str:
    """Titel als Linktext: Markdown entschärfen, eckige Klammern würden den Link zerbrechen."""
    title = title if len(title) <= TITLE_LENGTH else title[:TITLE_LENGTH - 1] + "…"
    return discord.utils.escape_markdown(title).replace("[", "(").replace("]", ")")


def build_upload_embed(lang: dict, streamer_name: str, uploads: list[Upload]) -> discord.Embed:
    newest = uploads[-1]
    if len(uploads) == 1:
        key, fallback = (("yt_upload_title_short", "📱 {streamer} uploaded a new Short") if newest.kind == "short"
                         else ("yt_upload_title_video", "📺 {streamer} uploaded a new video"))
        embed = discord.Embed(
            title=lang.get(key, fallback).format(streamer=streamer_name),
            description=f"**[{_link_text(newest.title)}]({newest.url})**",
            color=PLATFORM_COLORS["youtube"],
        )
        if newest.duration:
            embed.add_field(name=lang.get("yt_upload_duration", "⏱️ Length"), value=_duration_text(newest.duration))
    else:
        lines = [f"{'📱' if upload.kind == 'short' else '▶️'} [{_link_text(upload.title)}]({upload.url})"
                 for upload in reversed(uploads)]   # neuestes oben
        embed = discord.Embed(
            title=lang.get("yt_upload_title_many", "📺 {streamer} uploaded {count} new videos").format(
                streamer=streamer_name, count=len(uploads)),
            description="\n".join(lines),
            color=PLATFORM_COLORS["youtube"],
        )
    if newest.image_url:
        embed.set_image(url=newest.image_url)
    embed.set_footer(text=NEXUS_FOOTER)
    return embed


def build_upload_view(lang: dict, channel_url: str, uploads: list[Upload]) -> discord.ui.View:
    """Ein Video: „Zum Video“. Mehrere: „Zum Kanal“ — die Titel in der Liste sind schon Links."""
    view = discord.ui.View(timeout=None)
    if len(uploads) == 1:
        url, label = uploads[0].url, lang.get("yt_upload_button_video", "Watch video")
    else:
        url, label = channel_url, lang.get("yt_upload_button_channel", "Go to channel")
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, url=url, label=label))
    return view


def wanted(settings: dict, uploads: list[Upload]) -> list[Upload]:
    return [upload for upload in uploads if settings["shorts" if upload.kind == "short" else "videos"]]


async def _post(bot, sub: dict, settings: dict, channel: dict, uploads: list[Upload],
                sem: asyncio.Semaphore) -> discord.Message | None:
    async with sem:
        try:
            guild_id = sub["guild_id"]
            if bot.get_guild(guild_id) is None:
                return None
            # Wie bei den Live-Alerts: über dem Limit liegende Einträge (z. B. nach Ablauf von Premium) bekommen nichts
            limit = await db_limits.get_limit(guild_id, "stream_alerts_youtube", await is_premium(guild_id))
            if not await db_stream_alerts.is_subscription_active(guild_id, "youtube", channel["id"], limit):
                return None
            target = await _resolve_channel(bot, {**sub, "channel_id": settings["channel_id"] or sub["channel_id"]})
            if target is None:
                return None
            lang = await get_lang(guild_id)
            ping_role_id = await db_stream_alerts.get_ping_role(guild_id, "youtube") if settings["ping"] else None
            # is_live=True: Ping und eigene Nachricht mitschicken (dieselben AllowedMentions wie beim Live-Alert)
            return await send_alert_message(
                target, build_upload_embed(lang, channel["streamer_name"], uploads),
                is_live=True, ping_role_id=ping_role_id, custom_message=settings["message"],
                view=build_upload_view(lang, f"https://youtube.com/channel/{channel['platform_channel_id']}", uploads),
            )
        except Exception:
            log.exception("YouTube-Upload-Meldung für Abo %s fehlgeschlagen.", sub.get("id"))
            return None


async def announce(bot, channel: dict, uploads: list[Upload]) -> list[discord.Message]:
    """An alle Einträge des Kanals melden, die Videos bzw. Shorts eingeschaltet haben — je Eintrag eine Nachricht."""
    enabled = await db_youtube_uploads.get_enabled_for_channel(channel["id"])
    if not enabled:
        return []
    subs = [sub for sub in await db_stream_alerts.get_subscriptions_for_channel(channel["id"]) if sub["id"] in enabled]
    sem = asyncio.Semaphore(ALERT_CONCURRENCY)
    results = await asyncio.gather(*(
        _post(bot, sub, enabled[sub["id"]], channel, selected, sem)
        for sub in subs
        if (selected := wanted(enabled[sub["id"]], uploads))
    ))
    sent = [message for message in results if message is not None]
    log.info("YouTube-Upload von %s (%d Video(s)): %d Meldung(en) gesendet.",
             channel["streamer_name"], len(uploads), len(sent))
    return sent
