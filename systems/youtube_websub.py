"""Push-Benachrichtigungen von YouTube (WebSub): Neue Videos kommen in Sekunden statt bis zu 15 Minuten später.

Nexus abonniert beim Hub von Google je überwachtem Kanal das Thema TOPIC_URL. Der Hub bestätigt das Abo per GET an
CALLBACK_URL (integrations/webhook.py) und schickt danach bei neuen Videos (und geänderten Titeln) ein Atom-XML per
POST. Doku: https://developers.google.com/youtube/v3/guides/push_notifications

Ohne youtube_webhook_secret (config.Settings) ist alles aus: keine Abos, Benachrichtigungen werden verworfen. Die 15-Minuten-Abfrage
(integrations/youtube_polling.py) läuft so oder so weiter.
"""
import asyncio
import hashlib
import hmac
import logging
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import aiohttp

import config
from database import db_youtube_uploads
from systems import background

log = logging.getLogger(__name__)

HUB_URL = "https://pubsubhubbub.appspot.com/subscribe"
CALLBACK_URL = "https://hooks.trynexus.de/webhooks/youtube"
TOPIC_URL = "https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}"

LEASE_SECONDS = 10 * 24 * 3600          # gewünscht; der Hub kann kürzen — gespeichert wird, was er bestätigt
RENEW_BEFORE = timedelta(days=2)        # so lange vor Ablauf wird erneuert
MIN_REQUEST_GAP = 6 * 3600              # je Kanal höchstens eine Anfrage in dieser Zeit (Sekunden)
PENDING_SECONDS = 3600                  # so lange nimmt Nexus die Bestätigung einer eigenen Anfrage an (Sekunden)
REQUEST_PAUSE = 1.0                     # Pause zwischen zwei Anfragen beim Erneuern
MAX_BODY = 256 * 1024                   # größere Benachrichtigungen werden verworfen

_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}

_last_request: dict[str, float] = {}    # Kanal-ID → Zeitpunkt der letzten Anfrage (time.monotonic)
# Offene Anfragen beim Hub: (hub.mode, Kanal-ID) → Zeitpunkt (time.monotonic). Nur dazu passt eine Bestätigung
_pending: dict[tuple[str, str], float] = {}
_tasks: set[asyncio.Task] = set()


def enabled() -> bool:
    return bool(config.settings().youtube_webhook_secret)


def topic_url(channel_id: str) -> str:
    return TOPIC_URL.format(channel_id=channel_id)


def channel_id_from_topic(topic: str) -> str | None:
    """Kanal-ID aus einem Thema, das Nexus selbst abonniert haben kann — sonst None."""
    try:
        parts = urlsplit(topic)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc not in ("www.youtube.com", "youtube.com"):
        return None
    if parts.path not in ("/xml/feeds/videos.xml", "/feeds/videos.xml"):
        return None
    ids = parse_qs(parts.query).get("channel_id", [])
    if len(ids) != 1 or not ids[0].startswith("UC"):
        return None
    return ids[0]


def signature_valid(body: bytes, header: str | None) -> bool:
    """X-Hub-Signature: "sha1=<hex>" — HMAC-SHA1 über den Body mit unserem Geheimnis."""
    secret = config.settings().youtube_webhook_secret
    if not secret or not header:
        return False
    method, _, signature = header.partition("=")
    if method.lower() != "sha1" or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


@dataclass(frozen=True)
class Pushed:
    channel_id: str
    video_id: str


def parse_notification(body: bytes) -> list[Pushed]:
    """Neue oder geänderte Videos aus dem Atom-XML. Gelöschte Videos (at:deleted-entry) und Unlesbares: leer."""
    if len(body) > MAX_BODY or b"<!DOCTYPE" in body.upper():
        return []   # keine Entitäten-Tricks — YouTube schickt nie eine DOCTYPE
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    found = []
    for entry in root.findall("atom:entry", _NS):
        video_id = (entry.findtext("yt:videoId", "", _NS) or "").strip()
        channel_id = (entry.findtext("yt:channelId", "", _NS) or "").strip()
        if video_id and channel_id.startswith("UC"):
            found.append(Pushed(channel_id, video_id))
    return found


# ─── Abos beim Hub ───────────────────────────────────────────────────────────

def _remember_request(mode: str, channel_id: str) -> None:
    now = time.monotonic()
    for key in [k for k, asked in _pending.items() if now - asked > PENDING_SECONDS]:
        del _pending[key]
    _pending[(mode, channel_id)] = now


def take_pending(mode: str, channel_id: str) -> bool:
    """True, wenn Nexus genau diese Anfrage (Abo bzw. Kündigung für diesen Kanal) in den letzten PENDING_SECONDS
    selbst beim Hub gestellt hat — und danach nicht mehr: Jede Anfrage wird höchstens einmal bestätigt.

    Den Bestätigungs-GET an CALLBACK_URL kann jeder schicken. Ohne diese Prüfung könnte ein Fremder z. B. eine lange
    Laufzeit eintragen (dann erneuert Nexus das Abo nicht mehr und Pushes bleiben aus) oder herausfinden, welche
    Kanäle überwacht werden."""
    asked = _pending.pop((mode, channel_id), None)
    return asked is not None and time.monotonic() - asked <= PENDING_SECONDS


async def request(mode: str, channel_id: str) -> bool:
    """Abo anfragen bzw. kündigen. Der Hub bestätigt danach per GET (verify=async). True = angenommen."""
    if not enabled():
        return False
    _last_request[channel_id] = time.monotonic()
    # Vor dem Senden merken: Der Hub kann schon bestätigen, bevor seine Antwort auf die Anfrage hier ankommt
    _remember_request(mode, channel_id)
    data = {
        "hub.mode": mode,
        "hub.topic": topic_url(channel_id),
        "hub.callback": CALLBACK_URL,
        "hub.verify": "async",
    }
    if mode == "subscribe":
        data["hub.secret"] = config.settings().youtube_webhook_secret
        data["hub.lease_seconds"] = str(LEASE_SECONDS)
    try:
        status, text = await _post_hub(data)
    except Exception as e:
        _pending.pop((mode, channel_id), None)
        log.warning("YouTube-Push: %s für %s fehlgeschlagen: %r", mode, channel_id, e)
        return False
    if status in (202, 204):
        return True
    _pending.pop((mode, channel_id), None)
    log.warning("YouTube-Push: %s für %s abgelehnt (%s): %s", mode, channel_id, status, text[:200])
    return False


async def _post_hub(data: dict) -> tuple[int, str]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.post(HUB_URL, data=data) as resp:
            return resp.status, await resp.text()


def _spawn(coro) -> None:
    background.spawn(coro, name="youtube-websub", group=_tasks)


def subscribe_soon(channel_id: str) -> None:
    """Neuer Kanal: im Hintergrund abonnieren — das Anlegen im Dashboard wartet nicht auf den Hub."""
    if enabled():
        _spawn(request("subscribe", channel_id))


async def unsubscribe(monitored: dict) -> None:
    """Kanal wird gelöscht. Klappt das nicht, läuft das Abo von selbst aus; Pushes für unbekannte Kanäle verwirft
    Nexus ohnehin."""
    if enabled():
        await request("unsubscribe", monitored["platform_channel_id"])


def lease_expires(lease_seconds: str | None, now: datetime | None = None) -> datetime | None:
    """Ablauf aus hub.lease_seconds der Bestätigung (UTC, ohne Zeitzone wie in der Datenbank). Höchstens die
    angefragte Laufzeit (LEASE_SECONDS): Der Hub darf kürzen, nicht verlängern — mehr hieße zu spät erneuern."""
    if not lease_seconds or not lease_seconds.isascii() or not lease_seconds.isdigit():
        return None
    now = now or datetime.now(UTC)
    return (now + timedelta(seconds=min(int(lease_seconds), LEASE_SECONDS))).replace(tzinfo=None)


async def renew_subscriptions(*, pause: float = REQUEST_PAUSE) -> dict:
    """Abos ohne Bestätigung oder mit baldigem Ablauf (erneut) anfragen — auch das Nachrüsten bestehender Kanäle.
    Gibt Zahlen fürs Log zurück."""
    stats = {"active": 0, "requested": 0, "failed": 0, "waiting": 0}
    if not enabled():
        return stats
    now = datetime.now(UTC).replace(tzinfo=None)
    for channel in await db_youtube_uploads.get_websub_channels():
        expires = channel["youtube_websub_expires_at"]
        if expires is not None and expires - now > RENEW_BEFORE:
            stats["active"] += 1
            continue
        if expires is not None and expires > now:
            stats["active"] += 1   # läuft noch, wird aber erneuert
        last = _last_request.get(channel["platform_channel_id"])
        if last is not None and time.monotonic() - last < MIN_REQUEST_GAP:
            stats["waiting"] += 1
            continue
        if await request("subscribe", channel["platform_channel_id"]):
            stats["requested"] += 1
        else:
            stats["failed"] += 1
        await asyncio.sleep(pause)
    return stats
