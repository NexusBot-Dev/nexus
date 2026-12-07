import time
import logging
import aiohttp
import asyncio
import re
from config import KICK_CLIENT_ID, KICK_CLIENT_SECRET
from systems.platform_registry import register_platform, PlatformHandler

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.kick.com/oauth/token"
API_BASE  = "https://api.kick.com/public/v1"
KICK_USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9_]{3,30}$")

_app_token: str | None = None
_token_expires_at: float = 0.0
_token_lock = asyncio.Lock()

def normalize_kick_input(raw: str) -> str | None:
    value = raw.strip()
    value = re.sub(r"^https?://", "", value, flags=re.IGNORECASE)
    value = re.sub(r"^(www\.)?kick\.com/", "", value, flags=re.IGNORECASE)
    value = value.split("?")[0].split("/")[0].strip().lower()
    if not KICK_USERNAME_PATTERN.match(value):
        return None
    return value

async def _fetch_new_token(session: aiohttp.ClientSession) -> tuple[str, int]:
    payload = {
        "client_id": KICK_CLIENT_ID,
        "client_secret": KICK_CLIENT_SECRET,
        "grant_type": "client_credentials",
    }
    async with session.post(TOKEN_URL, data=payload) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"Kick-Token-Anfrage fehlgeschlagen ({resp.status}): {body}")
        data = await resp.json()
        return data["access_token"], data.get("expires_in", 3600)

async def get_app_token() -> str:
    """Gibt einen gültigen Kick-App-Access-Token zurück."""
    global _app_token, _token_expires_at

    now = time.monotonic()
    if _app_token and now < _token_expires_at:
        return _app_token

    async with _token_lock:
        now = time.monotonic()
        if _app_token and now < _token_expires_at:
            return _app_token

        async with aiohttp.ClientSession() as session:
            token, expires_in = await _fetch_new_token(session)

        _app_token = token
        _token_expires_at = now + expires_in - 300
        log.info("Neuer Kick App-Access-Token geholt (gültig ~%s Sekunden).", expires_in)
        return _app_token

async def _force_refresh():
    global _app_token, _token_expires_at
    _app_token = None
    _token_expires_at = 0.0

async def get_kick_livestream(broadcaster_id: int | str) -> dict | None:
    """Holt Titel, Kategorie, Thumbnail etc. für einen aktuell laufenden Stream."""
    result = await kick_get("users/livestreams", {"user_id": int(broadcaster_id)})
    data_list = result.get("data", [])
    if not data_list:
        return None

    target_id = int(broadcaster_id)
    for entry in data_list:
        broadcaster = entry.get("broadcaster_user", {})
        if int(broadcaster.get("id", -1)) == target_id:
            return entry

    log.warning(
        "Kick /users/livestreams lieferte keinen Treffer für user_id=%s (%d Einträge erhalten) — Response verworfen.",
        broadcaster_id, len(data_list),
    )
    return None

async def kick_get(endpoint: str, params: dict | None = None) -> dict:
    """Generischer GET-Helper gegen die Kick-API."""
    token = await get_app_token()
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{API_BASE}/{endpoint}", params=params, headers=headers) as resp:
            if resp.status == 401:
                log.warning("Kick-API 401 — erzwinge Token-Refresh und wiederhole einmalig.")
                await _force_refresh()
                token = await get_app_token()
                headers["Authorization"] = f"Bearer {token}"
                async with session.get(f"{API_BASE}/{endpoint}", params=params, headers=headers) as retry_resp:
                    retry_resp.raise_for_status()
                    return await retry_resp.json()
            resp.raise_for_status()
            return await resp.json()

async def kick_post(endpoint: str, json_body: dict) -> dict:
    """Generischer POST-Helper gegen die Kick-API."""
    token = await get_app_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{API_BASE}/{endpoint}", json=json_body, headers=headers) as resp:
            if resp.status == 401:
                await _force_refresh()
                token = await get_app_token()
                headers["Authorization"] = f"Bearer {token}"
                async with session.post(f"{API_BASE}/{endpoint}", json=json_body, headers=headers) as retry_resp:
                    body = await retry_resp.json()
                    if retry_resp.status >= 400:
                        raise RuntimeError(f"Kick-API-Fehler ({retry_resp.status}): {body}")
                    return body
            body = await resp.json()
            if resp.status >= 400:
                raise RuntimeError(f"Kick-API-Fehler ({resp.status}): {body}")
            return body

async def kick_delete(endpoint: str, params: dict) -> None:
    """Generischer DELETE-Helper gegen die Kick-API."""
    token = await get_app_token()
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession() as session:
        async with session.delete(f"{API_BASE}/{endpoint}", params=params, headers=headers) as resp:
            if resp.status not in (200, 204, 404):
                body = await resp.text()
                raise RuntimeError(f"Kick-API-Löschung fehlgeschlagen ({resp.status}): {body}")

async def resolve_kick_user(slug: str) -> dict | None:
    """Holt die User-Daten anhand des Slug-Namens."""
    try:
        data = await kick_get("channels", {"slug": slug})
        results = data.get("data", [])
        if not results:
            return None
        raw = results[0]
        # Mapping auf dieselbe Struktur wie Twitch/Registry (id, display_name etc.)
        return {
            "id": str(raw.get("broadcaster_user_id")),
            "login": raw.get("slug"),
            "display_name": raw.get("slug"),
            "profile_image_url": raw.get("banner_picture_url") or "",
        }
    except Exception as e:
        log.error("Fehler beim Auflösen des Kick-Kanals '%s': %s", slug, e)
        return None

async def create_kick_subscription(broadcaster_id: int | str, event: str = "livestream.status.updated") -> str:
    """Abonniert ein Event bei Kick: livestream.status.updated (live/offline) oder livestream.metadata.updated
    (Titel, Kategorie, ab 18 — während des Streams)."""
    body = {
        "events": [
            {"name": event, "version": 1}
        ],
        "method": "webhook",
        "broadcaster_user_id": int(broadcaster_id),
    }
    result = await kick_post("events/subscriptions", body)

    data_list = result.get("data")
    if not isinstance(data_list, list) or not data_list:
        raise RuntimeError(f"Unerwartete Kick-Response beim Erstellen der Subscription: {result}")

    entry = data_list[0]
    error = entry.get("error")
    if error:
        raise RuntimeError(f"Kick hat die Subscription abgelehnt: {error}")

    sub_id = entry.get("subscription_id")
    if not sub_id:
        raise RuntimeError(f"Kick-Response enthielt keine subscription_id: {result}")

    return sub_id

async def _kick_create_subscriptions(broadcaster_id: str) -> dict:
    sub_id = await create_kick_subscription(broadcaster_id)
    # Bei Kick reicht 1 Subscription für Online & Offline
    return {"online_id": sub_id, "offline_id": None, "update_id": await _optional_update_subscription(broadcaster_id)}

async def _kick_create_update_subscription(broadcaster_id: str) -> str:
    return await create_kick_subscription(broadcaster_id, "livestream.metadata.updated")

async def _optional_update_subscription(broadcaster_id: str) -> str | None:
    """Ohne dieses Abo funktioniert der Alert trotzdem — Fehler nur loggen, beim nächsten Start wird nachgerüstet."""
    try:
        return await _kick_create_update_subscription(broadcaster_id)
    except Exception:
        log.exception("Metadata-Abo für Kick-Kanal %s fehlgeschlagen — wird nachgerüstet.", broadcaster_id)
        return None

async def _kick_delete_subscriptions(monitored: dict) -> None:
    for key in ("eventsub_online_id", "eventsub_update_id"):
        if sub_id := monitored.get(key):
            await kick_delete("events/subscriptions", {"id": sub_id})

register_platform("kick", PlatformHandler(
    normalize_input=normalize_kick_input,
    resolve_user=resolve_kick_user,
    create_subscriptions=_kick_create_subscriptions,
    delete_subscriptions=_kick_delete_subscriptions,
    create_update_subscription=_kick_create_update_subscription,
))