import hmac
import math
import time
import discord
from collections import deque
from aiohttp import web
from .discord_auth_check import resolve_actor
from .registry import DashCtx
from cogs.utils import get_lang
from translations import TRANSLATIONS

# Kürzere Tokens sperren die Dashboard-API ganz (der Token ist der einzige Schlüssel, siehe unten)
MIN_TOKEN_LENGTH = 32
RATE_LIMIT_WINDOW_SECONDS = 10
RATE_LIMIT_MAX_REQUESTS = 60

# Schreibende Aktionen enger: Sie lösen Discord-Aufrufe aus, und jede abgelehnte Antwort (401/403/429) zählt
# Discord gegen die IP des Bots — ab 10.000 in 10 Minuten sperrt Cloudflare die IP für alle Server (die IP teilt
# sich der Bot mit dem Dashboard). Pro User, nicht pro Server: Ein Konto kann beliebig viele eigene Server anlegen.
WRITE_LIMIT_WINDOW_SECONDS = 60
WRITE_LIMIT_MAX_REQUESTS = 30

# Nur lesende Aktionen als "modul/aktion" (dazu alle "list-…" und "get-…"). Mit Modul, weil derselbe Name je nach
# Modul lesen oder schreiben kann (stream_alerts/schedule liest, embeds/schedule plant). Alles andere zählt als
# schreibend — eine neue Aktion ist damit von selbst eng begrenzt, bis sie hier eingetragen wird.
READ_ACTIONS = frozenset({
    "auto_roles/get", "automod/status", "automod/shield-whitelist", "embeds/list", "giveaways/list",
    "guild/channels", "guild/emojis", "guild/health-issues", "guild/info", "guild/overview", "guild/roles",
    "leveling/leaderboard", "stream_alerts/list", "stream_alerts/schedule", "stream_alerts/schedule-custom-image",
})

_PURGE_THRESHOLD = 1000
_request_log: dict[int, deque[float]] = {}
_write_log: dict[int, deque[float]] = {}

def is_read_action(module: str, action: str) -> bool:
    return f"{module}/{action}" in READ_ACTIONS or action.startswith(("list-", "get-"))

def _check_rate_limit(user_id: int, *, request_log: dict[int, deque[float]] = _request_log,
                      window: float = RATE_LIMIT_WINDOW_SECONDS, max_requests: int = RATE_LIMIT_MAX_REQUESTS) -> int | None:
    """None = erlaubt, sonst Sekunden bis wieder Platz im Fenster ist."""
    now = time.monotonic()
    window_start = now - window

    if len(request_log) > _PURGE_THRESHOLD:
        for uid in [u for u, q in request_log.items() if not q or q[-1] < window_start]:
            del request_log[uid]

    log = request_log.setdefault(user_id, deque())
    while log and log[0] < window_start:
        log.popleft()

    if len(log) >= max_requests:
        return max(1, math.ceil(log[0] + window - now))

    log.append(now)
    return None

def _is_write_request(request: web.Request) -> bool:
    """Modul-Aktion nach Name; /api/dashboard/settings (ohne action) schreibt immer."""
    action = request.match_info.get("action")
    return action is None or not is_read_action(request.match_info["module"], action)

def _rate_limited(retry_after: int) -> web.Response:
    return web.json_response(
        {"ok": False, "error": "rate_limited", "retry_after": retry_after},
        status=429,
        headers={"Retry-After": str(retry_after)},
    )

def _is_snowflake(value) -> bool:
    """Discord-ID als String: nur ASCII-Ziffern, höchstens 20 (64 Bit), nicht 0."""
    return (isinstance(value, str) and value.isascii() and value.isdigit()
            and len(value) <= 20 and int(value) > 0)

@web.middleware
async def dashboard_auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/dashboard/"):
        return await handler(request)

    if request.path == "/api/dashboard/health":
        return await handler(request)

    expected = request.app["dashboard_token"]
    if not expected or len(expected) < MIN_TOKEN_LENGTH:
        return web.json_response({"ok": False, "error": "dashboard_disabled"}, status=503)

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return web.json_response({"ok": False, "error": "missing_token"}, status=401)

    token = auth_header.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        return web.json_response({"ok": False, "error": "invalid_token"}, status=401)

    if request.method != "POST":
        return await handler(request)  # aktuell nur /health als GET

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "invalid_request"}, status=400)

    # Nur ASCII-Ziffern wie beim User: int() nähme auch " 123", "+123", "1_23" oder andere Schriften an
    raw_guild_id = body.get("guild_id")
    if not _is_snowflake(raw_guild_id):
        return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
    guild_id = int(raw_guild_id)

    # Dem Dashboard wird als Backend vertraut: Den Login hat es per Discord-OAuth geprüft, hier zählt
    # nur der Token. Die Rechte des Nutzers prüft resolve_actor trotzdem bei jeder Anfrage selbst nach.
    raw_user_id = body.get("acting_user_id")
    if not _is_snowflake(raw_user_id):
        return web.json_response({"ok": False, "error": "missing_user"}, status=401)
    user_id = int(raw_user_id)

    retry_after = _check_rate_limit(user_id)
    if retry_after is None and _is_write_request(request):
        retry_after = _check_rate_limit(user_id, request_log=_write_log, window=WRITE_LIMIT_WINDOW_SECONDS,
                                        max_requests=WRITE_LIMIT_MAX_REQUESTS)
    if retry_after is not None:
        return _rate_limited(retry_after)

    try:
        resolved = await resolve_actor(user_id, guild_id)
    except discord.HTTPException:
        return web.json_response({"ok": False, "error": "discord_unavailable"}, status=503)
    if resolved is None:
        return web.json_response({"ok": False, "error": "guild_access_denied"}, status=403)

    guild, actor = resolved
    body["guild_id"] = guild_id
    # Dashboard-Sprache hat Vorrang vor der Bot-Sprache des Servers
    lang_code = body.get("lang")
    lang = TRANSLATIONS[lang_code] if isinstance(lang_code, str) and lang_code in TRANSLATIONS else await get_lang(guild_id)
    request["dash_ctx"] = DashCtx(guild=guild, actor=actor, payload=body, lang=lang)
    return await handler(request)