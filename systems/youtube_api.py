import re
import logging
from datetime import datetime

import aiohttp
from config import settings
from systems.platform_registry import register_platform, PlatformHandler

log = logging.getLogger(__name__)

API_BASE = "https://www.googleapis.com/youtube/v3"

CHANNEL_ID_PATTERN = re.compile(r"^UC[a-zA-Z0-9_-]{22}$")
HANDLE_PATTERN = re.compile(r"^@?[a-zA-Z0-9_.-]{3,30}$")

def normalize_youtube_input(raw: str) -> str | None:
    """Gibt entweder eine Channel-ID (UC...) oder ein Handle (@...) zurück,
    je nachdem was erkannt wurde. Die eigentliche Auflösung passiert in resolve_user."""
    value = raw.strip()
    value = re.sub(r"^https?://", "", value, flags=re.IGNORECASE)
    value = re.sub(r"^(www\.)?youtube\.com/", "", value, flags=re.IGNORECASE)
    value = value.split("?")[0].strip()

    # Format: channel/UCxxxxxxxx
    if value.startswith("channel/"):
        value = value[len("channel/"):]

    # Format: @handle oder c/customname oder einfach nur ein Name
    if value.startswith("@"):
        value = value  # Handle bleibt mit @-Präfix
    elif value.startswith("c/"):
        value = "@" + value[len("c/"):]  # alte Custom-URL grob als Handle behandeln

    value = value.split("/")[0].strip()

    if CHANNEL_ID_PATTERN.match(value):
        return value
    if HANDLE_PATTERN.match(value):
        return value if value.startswith("@") else f"@{value}"

    return None

async def _api_get(endpoint: str, params: dict) -> dict:
    params = {**params, "key": settings().youtube_api_key}
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{API_BASE}/{endpoint}", params=params) as resp:
            try:
                body = await resp.json()
            except aiohttp.ContentTypeError:
                raise RuntimeError(f"YouTube-API lieferte kein valides JSON. Status: {resp.status}")

            if resp.status == 403 and body.get("error", {}).get("errors", [{}])[0].get("reason") == "quotaExceeded":
                log.error("YouTube-API-Quota erschöpft — Poll-Zyklus wird pausiert.")
                raise QuotaExceededError()
            if resp.status == 404 and body.get("error", {}).get("errors", [{}])[0].get("reason") == "playlistNotFound":
                raise PlaylistNotFoundError()
            if resp.status >= 400:
                raise RuntimeError(f"YouTube-API-Fehler ({resp.status}): {body}")
            return body

class QuotaExceededError(Exception):
    pass

class PlaylistNotFoundError(Exception):
    pass

async def get_channel_by_input(identifier: str) -> dict | None:
    """Löst Handle ODER Channel-ID zur vollen Channel-Info auf. 1 Unit."""
    if CHANNEL_ID_PATTERN.match(identifier):
        params = {"part": "snippet,contentDetails", "id": identifier}
    else:
        params = {"part": "snippet,contentDetails", "forHandle": identifier}

    data = await _api_get("channels", params)
    results = data.get("items", [])
    if not results:
        return None

    channel = results[0]
    return {
        "id": channel["id"],
        "display_name": channel["snippet"]["title"],
        "uploads_playlist_id": channel["contentDetails"]["relatedPlaylists"]["uploads"],
    }

# Ein Video gilt als Short, wenn es höchstens so lang und hochkant oder quadratisch ist (YouTube, seit 15.10.2024)
SHORT_MAX_SECONDS = 180

_DURATION_PATTERN = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def parse_duration(value: str | None) -> int | None:
    """ISO-8601-Dauer von YouTube („PT1H2M3S“, „P0D“) in Sekunden. None, wenn sie fehlt oder unbekannt ist."""
    match = _DURATION_PATTERN.match(value or "")
    if not match or not value or value in ("P", "PT"):
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _published_at(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _thumbnail(thumbnails: dict, *sizes: str) -> str | None:
    return next((thumbnails[size]["url"] for size in sizes if thumbnails.get(size, {}).get("url")), None)


async def get_recent_uploads(uploads_playlist_id: str, count: int = 5) -> list[str]:
    """Die neuesten Video-IDs der Upload-Liste, neuestes zuerst. 1 Unit, egal wie viele (bis 50)."""
    try:
        data = await _api_get("playlistItems", {
            "part": "contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": count,
        })
    except PlaylistNotFoundError:
        log.info("Uploads-Playlist %s existiert noch nicht (Kanal ohne Uploads) — überspringe.", uploads_playlist_id)
        return []
    return [item["contentDetails"]["videoId"] for item in data.get("items", [])]


async def get_videos(video_ids: list[str]) -> dict[str, dict]:
    """Angaben zu bis zu 50 Videos mit einem Aufruf (1 Unit). Private oder gelöschte Videos fehlen im Ergebnis."""
    if not video_ids:
        return {}
    data = await _api_get("videos", {
        "part": "snippet,contentDetails,liveStreamingDetails",
        "id": ",".join(video_ids),
    })
    videos = {}
    for video in data.get("items", []):
        snippet = video["snippet"]
        thumbnails = snippet.get("thumbnails", {})
        videos[video["id"]] = {
            "video_id": video["id"],
            "title": snippet["title"],
            "thumbnail_url": _thumbnail(thumbnails, "high"),   # wie bisher beim Live-Embed
            "large_thumbnail_url": _thumbnail(thumbnails, "maxres", "standard", "high"),
            "live_broadcast_content": snippet["liveBroadcastContent"],  # "live" | "upcoming" | "none"
            # Livestreams, geplante Streams, Premieren und deren Aufzeichnungen haben liveStreamingDetails
            "is_stream": "liveStreamingDetails" in video,
            "duration": parse_duration(video.get("contentDetails", {}).get("duration")),
            "published_at": _published_at(snippet.get("publishedAt")),
        }
    return videos


def shorts_playlist_id(uploads_playlist_id: str) -> str:
    """Liste nur mit den Shorts eines Kanals: „UU…“ → „UUSH…“. Von YouTube nicht dokumentiert, aber verbreitet."""
    return "UUSH" + uploads_playlist_id[2:]


async def is_short(uploads_playlist_id: str, video_id: str) -> bool:
    """Steht das Video in der Shorts-Liste des Kanals? 1 Unit. Keine Shorts-Liste = Kanal ohne Shorts.
    Andere Fehler gehen an den Aufrufer (systems/youtube_uploads.py entscheidet dann selbst)."""
    try:
        data = await _api_get("playlistItems", {
            "part": "id",
            "playlistId": shorts_playlist_id(uploads_playlist_id),
            "videoId": video_id,
            "maxResults": 1,
        })
    except PlaylistNotFoundError:
        return False
    return bool(data.get("items"))

# ─── Platform-Registry-Anbindung ───

async def _resolve_youtube_user(identifier: str) -> dict | None:
    channel = await get_channel_by_input(identifier)
    if channel is None:
        return None
    return {
        "id": channel["id"],
        "display_name": channel["display_name"],
        "uploads_playlist_id": channel["uploads_playlist_id"],  # zusätzliches Feld, Registry-Vertrag toleriert Extra-Keys
    }

async def _on_youtube_channel_created(monitored_channel_id: int, user: dict) -> None:
    """Neuer YouTube-Kanal: Upload-Liste speichern, vorhandene Videos merken (ohne zu melden) und Push abonnieren."""
    from database import db_stream_alerts
    from systems import youtube_uploads, youtube_websub
    playlist_id = user.get("uploads_playlist_id")
    if not playlist_id:
        return
    await db_stream_alerts.set_youtube_playlist_id(monitored_channel_id, playlist_id)
    try:
        await youtube_uploads.remember_existing(
            {"id": monitored_channel_id, "youtube_uploads_playlist_id": playlist_id,
             "streamer_name": user.get("display_name", user["id"])})
    except Exception:
        # Kein Problem: Dann merkt sich die erste Abfrage die Videos
        log.warning("Vorhandene Videos von %s nicht gemerkt.", user["id"], exc_info=True)
    youtube_websub.subscribe_soon(user["id"])


async def _delete_youtube_subscriptions(monitored: dict) -> None:
    from systems import youtube_websub
    await youtube_websub.unsubscribe(monitored)


register_platform("youtube", PlatformHandler(
    normalize_input=normalize_youtube_input,
    resolve_user=_resolve_youtube_user,
    create_subscriptions=None,
    delete_subscriptions=_delete_youtube_subscriptions,
    on_channel_created=_on_youtube_channel_created,
))
