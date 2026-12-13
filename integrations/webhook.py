import logging
import hmac
import hashlib
import json
import aiohttp
import base64
import asyncio
from aiohttp import web
from discord.ext import commands
from config import APPLICATION_ID, settings
from datetime import datetime, timedelta, UTC
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.exceptions import InvalidSignature
from dashboard.dashboard_auth import MIN_TOKEN_LENGTH, dashboard_auth_middleware
from dashboard.registry import DashboardError, InvalidRequest, get_handler
from dashboard import settings as dashboard_settings
from database import db_stream_alerts, db_votes, db_youtube_uploads
from systems import background, twitch_eventsub, youtube_websub
from collections import OrderedDict

MAX_MESSAGE_AGE = timedelta(minutes=10)
MAX_PROCESSED_MESSAGES = 1000
MAX_CONCURRENT_NOTIFICATIONS = 8   # gleichzeitig verarbeitete Twitch-/Kick-Notifications

TWITCH_MESSAGE_TYPE_HEADER      = "Twitch-Eventsub-Message-Type"
TWITCH_MESSAGE_ID_HEADER        = "Twitch-Eventsub-Message-Id"
TWITCH_MESSAGE_TIMESTAMP_HEADER = "Twitch-Eventsub-Message-Timestamp"
TWITCH_MESSAGE_SIGNATURE_HEADER = "Twitch-Eventsub-Message-Signature"

KICK_MESSAGE_ID_HEADER        = "Kick-Event-Message-Id"
KICK_MESSAGE_TIMESTAMP_HEADER = "Kick-Event-Message-Timestamp"
KICK_MESSAGE_SIGNATURE_HEADER = "Kick-Event-Signature"

KICK_PUBLIC_KEY_URL = "https://api.kick.com/public/v1/public-key"

# top.gg Webhooks v1 (docs.top.gg/webhooks): HMAC-SHA256 über "{t}.{body}", Header "t={unix},v1={hex}"
TOPGG_SIGNATURE_HEADER = "x-topgg-signature"
TOPGG_MAX_AGE_SECONDS  = 300
TOPGG_VOTE_DURATION    = timedelta(hours=12)   # so lange gilt ein Vote; webhook.test liefert keinen Ablauf

log = logging.getLogger(__name__)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

def _timestamp_valid(timestamp: str) -> bool:
    try:
        msg_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if msg_time.tzinfo is None:
        return False
    diff = (datetime.now(UTC) - msg_time).total_seconds()
    return -60 <= diff <= MAX_MESSAGE_AGE.total_seconds()

def _topgg_signature_valid(header: str, body: bytes, secret: str, now: float) -> bool:
    if not secret:
        return False
    parts = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
    timestamp, signature = parts.get("t", ""), parts.get("v1", "")
    if not timestamp.isdigit() or not signature or abs(now - int(timestamp)) > TOPGG_MAX_AGE_SECONDS:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)

def _topgg_vote(data: dict, now: datetime) -> tuple[int, datetime] | None:
    """(Discord-ID des Voters, gültig bis — UTC, naiv) aus vote.create bzw. webhook.test; None, wenn der Vote
    nicht für Nexus ist oder Felder fehlen. Der Test aus dem top.gg-Dashboard zählt wie ein echter Vote."""
    if data.get("type") not in ("vote.create", "webhook.test"):
        return None
    payload = data.get("data") or {}
    project = payload.get("project") or {}
    if project.get("type") != "bot" or str(project.get("platform_id")) != str(APPLICATION_ID):
        return None
    user_id = str((payload.get("user") or {}).get("platform_id", ""))
    if not user_id.isdigit():
        return None
    expires_at = now + TOPGG_VOTE_DURATION
    if raw := payload.get("expires_at"):
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        expires_at = min(parsed, now + 2 * TOPGG_VOTE_DURATION)   # Ausreißer begrenzen
    return int(user_id), expires_at.astimezone(UTC).replace(tzinfo=None)

class WebhookServer(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        config = settings()

        self.app = web.Application(middlewares=[dashboard_auth_middleware])
        self.app["dashboard_token"] = config.dashboard_token

        self.app.router.add_post("/webhooks/twitch", self.handle_twitch)
        self.twitch_secret = config.twitch_webhook_secret

        self.app.router.add_post("/webhooks/kick", self.handle_kick)
        try:
            self._kick_public_key = serialization.load_pem_public_key(config.kick_public_key.encode("utf-8"))
        except Exception:
            log.exception("KICK_PUBLIC_KEY ungültig, wird beim ersten Webhook nachgeladen.")
            self._kick_public_key = None

        self.app.router.add_post("/webhooks/topgg", self.handle_topgg)

        # YouTube (WebSub): GET bestätigt Abos, POST bringt neue Videos — systems/youtube_websub.py
        self.app.router.add_get("/webhooks/youtube", self.handle_youtube_verify)
        self.app.router.add_post("/webhooks/youtube", self.handle_youtube)
        self.topgg_secret = config.topgg_webhook_secret

        self.app.router.add_post("/api/dashboard/module/{module}/{action}", self.handle_module_action)
        self.app.router.add_post("/api/dashboard/settings", self.handle_settings_update)
        self.app.router.add_get("/api/dashboard/health", self.handle_dashboard_health)

        self.runner = None
        self._processed_messages = OrderedDict()
        self._last_kick_key_fetch = None
        self._tasks = set()
        self._notification_slots = asyncio.Semaphore(MAX_CONCURRENT_NOTIFICATIONS)

        if not config.dashboard_token or len(config.dashboard_token) < MIN_TOKEN_LENGTH:
            log.warning("DASHBOARD_TOKEN ist leer oder kürzer als %d Zeichen — Dashboard-API ist gesperrt.", MIN_TOKEN_LENGTH)
        if not config.twitch_webhook_secret:
            log.warning("TWITCH_WEBHOOK_SECRET ist leer — Twitch-Webhooks werden abgelehnt.")
        if not config.topgg_webhook_secret:
            log.warning("TOPGG_WEBHOOK_SECRET ist leer — top.gg-Votes werden abgelehnt.")
        if not youtube_websub.enabled():
            log.info("YOUTUBE_WEBHOOK_SECRET ist leer — YouTube-Push aus, neue Videos nur über die Abfrage.")

    def _spawn(self, coro) -> None:
        background.spawn(coro, name="webhook", group=self._tasks)

    async def cog_load(self):
        from dashboard.registry import set_bot
        set_bot(self.bot)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        # 0.0.0.0 ist gewollt: Im Container müssen nginx und das Dashboard den Port erreichen.
        # Webhooks und Dashboard-API teilen sich den Port. Die API schützt der Token
        # (dashboard_auth.py), das Routing in nginx ist nur eine zweite Schicht.
        site = web.TCPSite(self.runner, "0.0.0.0", 8080)
        await site.start()
        log.info("Zentraler Webhook-Server lauscht auf Port 8080.")

    async def cog_unload(self):
        if self.runner:
            await self.runner.cleanup()
        for task in list(self._tasks):
            task.cancel()

    def _seen_before(self, msg_id: str) -> bool:
        if msg_id in self._processed_messages:
            return True
        self._processed_messages[msg_id] = datetime.now(UTC)
        if len(self._processed_messages) > MAX_PROCESSED_MESSAGES:
            self._processed_messages.popitem(last=False)
        return False

    async def handle_module_action(self, request: web.Request) -> web.Response:
        module = request.match_info["module"]
        action = request.match_info["action"]

        handler = get_handler(module, action)
        if handler is None:
            return web.json_response({"ok": False, "error": "unknown_action"}, status=404)

        ctx = request.get("dash_ctx")
        if ctx is None:  # kann nur passieren, wenn die Auth-Middleware umgangen wurde
            log.error("Dashboard-Aktion ohne Auth-Kontext: %s/%s", module, action)
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        try:
            result = await handler(ctx)
            return web.json_response({"ok": True, "data": result})
        except DashboardError as e:
            if isinstance(e, InvalidRequest):
                log.warning("Dashboard-Aktion %s/%s: ungültige Anfrage auf %s: %s", module, action, ctx.guild_id, e.detail)
            return web.json_response({"ok": False, "error": e.render(ctx.lang)}, status=400)
        except ValueError as e:
            # Eingabe, die eine Prüfung tiefer unten (z. B. in database/) ablehnt — über die Oberfläche nicht erreichbar.
            # Der Text ist für Entwickler (Spaltennamen, interne Grenzen): ins Log, der Admin sieht "Ungültige Anfrage".
            log.warning("Dashboard-Aktion %s/%s: abgelehnt auf %s: %s", module, action, ctx.guild_id, e)
            return web.json_response({"ok": False, "error": InvalidRequest(str(e)).render(ctx.lang)}, status=400)
        except Exception:
            log.exception("Dashboard-Aktion fehlgeschlagen: %s/%s", module, action)
            return web.json_response({"ok": False, "error": "internal_error"}, status=500)

    async def _get_kick_public_key(self, force_refresh: bool = False):
        now = datetime.now(UTC)

        # Gecachten Key direkt liefern, außer Refresh ist explizit angefordert
        if self._kick_public_key is not None and not force_refresh:
            return self._kick_public_key

        # Throttle: egal ob Refresh oder fehlender Key, max. 1 Abruf pro 15 Min
        if self._last_kick_key_fetch and now - self._last_kick_key_fetch < timedelta(minutes=15):
            return self._kick_public_key

        self._last_kick_key_fetch = now  # direkt setzen, deckt alle Fehlerpfade ab

        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(KICK_PUBLIC_KEY_URL) as resp:
                    if resp.status != 200:
                        log.error("Kick-Public-Key konnte nicht geladen werden (%s).", resp.status)
                        return self._kick_public_key
                    data = await resp.json()
        except Exception:
            log.exception("Fehler beim Abruf des Kick-Public-Keys.")
            return self._kick_public_key

        if not isinstance(data, dict):
            log.error("Kick-Public-Key-Response hatte unerwartetes Format.")
            return self._kick_public_key

        pem = data.get("data", {}).get("public_key")
        if not pem:
            log.error("Kick-Public-Key-Response hatte kein 'public_key'-Feld: %s", data)
            return self._kick_public_key

        try:
            self._kick_public_key = serialization.load_pem_public_key(pem.encode("utf-8"))
        except ValueError:
            log.exception("Kick-Public-Key-Response enthielt ungültiges PEM.")
        return self._kick_public_key

    @staticmethod
    def _try_verify(key, sig_bytes: bytes, signed_payload: bytes) -> bool:
        try:
            key.verify(sig_bytes, signed_payload, padding.PKCS1v15(), hashes.SHA256())
            return True
        except InvalidSignature:
            return False

    async def _verify_kick_signature(self, request: web.Request, body: bytes) -> bool:
        message_id = request.headers.get(KICK_MESSAGE_ID_HEADER, "")
        timestamp  = request.headers.get(KICK_MESSAGE_TIMESTAMP_HEADER, "")
        signature  = request.headers.get(KICK_MESSAGE_SIGNATURE_HEADER, "")

        if not (message_id and timestamp and signature):
            return False

        if not _timestamp_valid(timestamp):
            log.warning("Kick-Webhook: Nachricht zu alt (%r), abgelehnt.", timestamp)
            return False

        signed_payload = f"{message_id}.{timestamp}.".encode() + body

        try:
            sig_bytes = base64.b64decode(signature, validate=True)
        except Exception:
            return False

        key = await self._get_kick_public_key()
        if key is not None and self._try_verify(key, sig_bytes, signed_payload):
            return True

        key = await self._get_kick_public_key(force_refresh=True)
        if key is not None and self._try_verify(key, sig_bytes, signed_payload):
            log.info("Kick-Webhook: Signatur erst nach Key-Refresh gültig — Key war veraltet.")
            return True

        return False

    def _verify_twitch_signature(self, request: web.Request, body: bytes) -> bool:
        if not self.twitch_secret:
            return False   # leeres Secret = HMAC mit leerem Key = fälschbar
        message_id = request.headers.get(TWITCH_MESSAGE_ID_HEADER, "")
        timestamp  = request.headers.get(TWITCH_MESSAGE_TIMESTAMP_HEADER, "")
        signature  = request.headers.get(TWITCH_MESSAGE_SIGNATURE_HEADER, "")

        if not (message_id and timestamp and signature):
            return False

        if not _timestamp_valid(timestamp):
            log.warning("Twitch-Webhook: Nachricht zu alt (%r), abgelehnt.", timestamp)
            return False

        message_bytes = message_id.encode('utf-8') + timestamp.encode('utf-8') + body
        computed = "sha256=" + hmac.new(
            self.twitch_secret.encode('utf-8'),
            message_bytes,
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(computed.encode(), signature.encode())

    async def handle_settings_update(self, request: web.Request) -> web.Response:
        ctx = request.get("dash_ctx")
        if ctx is None:  # kann nur passieren, wenn die Auth-Middleware umgangen wurde
            log.error("Settings-Update ohne Auth-Kontext")
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        fields = ctx.payload.get("fields", {})
        if not isinstance(fields, dict):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)

        try:
            result = await dashboard_settings.update_settings(ctx.guild_id, fields, ctx.lang, actor=ctx.actor)
            return web.json_response({"ok": True, "data": result})
        except DashboardError as e:
            if isinstance(e, InvalidRequest):
                log.warning("Settings-Update auf %s: ungültige Anfrage: %s", ctx.guild_id, e.detail)
            return web.json_response({"ok": False, "error": e.render(ctx.lang)}, status=400)
        except ValueError as e:
            log.warning("Settings-Update auf %s: abgelehnt: %s", ctx.guild_id, e)
            return web.json_response({"ok": False, "error": InvalidRequest(str(e)).render(ctx.lang)}, status=400)
        except Exception:
            log.exception("Settings-Update fehlgeschlagen für Guild %s", ctx.guild_id)
            return web.json_response({"ok": False, "error": "internal_error"}, status=500)

    async def handle_dashboard_health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "status": "online",
            "bot_ready": self.bot.is_ready(),
            "guilds_count": len(self.bot.guilds),
            "latency_ms": round(self.bot.latency * 1000, 2)
        })

    async def handle_twitch(self, request: web.Request) -> web.Response:
        body = await request.read()

        if not self._verify_twitch_signature(request, body):
            log.warning("Twitch-Webhook: ungültige Signatur, Request abgelehnt.")
            return web.Response(status=403)

        msg_id = request.headers.get(TWITCH_MESSAGE_ID_HEADER)
        if not msg_id or self._seen_before(msg_id):
            return web.Response(status=200)

        msg_type = request.headers.get(TWITCH_MESSAGE_TYPE_HEADER)

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return web.Response(status=400, text="Invalid JSON")

        if msg_type == "webhook_callback_verification":
            challenge = data.get("challenge", "")
            log.info("Twitch-EventSub-Verification empfangen und bestätigt.")
            return web.Response(text=challenge, content_type="text/plain")

        if msg_type == "revocation":
            sub = data.get("subscription", {})
            log.warning(
                "Twitch-EventSub-Abo widerrufen: %s %s für Kanal %s (Grund: %s).",
                sub.get("type"), sub.get("id"), (sub.get("condition") or {}).get("broadcaster_user_id"),
                sub.get("status"),
            )
            # Sonst bleiben die Alerts für diesen Streamer auf allen Servern still aus (systems/twitch_eventsub.py)
            twitch_eventsub.reconcile_soon(sub.get("status"))
            return web.Response(status=200)

        if msg_type == "notification":
            self._spawn(self._execute_twitch(data))
            return web.Response(status=200)

        log.warning("Twitch-Webhook: unbekannter Message-Type '%s'.", msg_type)
        return web.Response(status=400)

    async def _execute_twitch(self, data: dict):
        async with self._notification_slots:
            try:
                twitch_cog = self.bot.get_cog("Twitch")
                if twitch_cog:
                    await twitch_cog.twitch_process_notification(data)
                else:
                    log.error("Twitch-Cog ist nicht geladen! Notification abgebrochen.")
            except Exception:
                log.exception("Fehler bei der Verarbeitung im Twitch-Modul")

    async def handle_topgg(self, request: web.Request) -> web.Response:
        """Vote auf top.gg. Direkt gespeichert statt im Hintergrund: schlägt die DB fehl, antwortet der Bot mit 500
        und top.gg stellt erneut zu. Doppelte Zustellungen schaden nicht (ein Eintrag pro User)."""
        body = await request.read()
        if not _topgg_signature_valid(request.headers.get(TOPGG_SIGNATURE_HEADER, ""), body, self.topgg_secret,
                                      datetime.now(UTC).timestamp()):
            log.warning("top.gg-Webhook: ungültige Signatur, Request abgelehnt.")
            return web.Response(status=403)

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return web.Response(status=400, text="Invalid JSON")
        if not isinstance(data, dict):
            return web.Response(status=400, text="Invalid JSON")

        vote = _topgg_vote(data, datetime.now(UTC))
        if vote is None:
            log.warning("top.gg-Webhook: Ereignis '%s' nicht verwertbar, ignoriert.", data.get("type"))
            return web.Response(status=200)

        user_id, expires_at = vote
        try:
            await db_votes.record_vote(user_id, expires_at)
        except Exception:
            log.exception("top.gg-Vote von %s konnte nicht gespeichert werden.", user_id)
            return web.Response(status=500)
        log.info("[TOPGG] %s von %s (gültig bis %s UTC).",
                 "Test-Vote" if data["type"] == "webhook.test" else "Vote", user_id, expires_at.strftime("%d.%m. %H:%M"))
        return web.Response(status=200)

    async def handle_youtube_verify(self, request: web.Request) -> web.Response:
        """Der Hub fragt nach, ob Nexus ein Abo wirklich will. Bestätigt wird nur eine Anfrage, die Nexus selbst gerade
        gestellt hat (youtube_websub.take_pending) und die zum Stand passt: Abo für einen überwachten Kanal, Kündigung
        für einen nicht mehr überwachten. Sonst 404 — der Hub verwirft die Anfrage."""
        if not youtube_websub.enabled():
            return web.Response(status=404)
        mode = request.query.get("hub.mode", "")
        channel_id = youtube_websub.channel_id_from_topic(request.query.get("hub.topic", ""))
        challenge = request.query.get("hub.challenge", "")
        if mode == "denied":
            # Nur zu einer eigenen offenen Anfrage loggen — sonst könnte jeder das Log mit Ablehnungen füllen
            if channel_id is not None and youtube_websub.take_pending("subscribe", channel_id):
                log.warning("YouTube-Push: Hub hat das Abo für %s abgelehnt (%s).",
                            channel_id, request.query.get("hub.reason", "ohne Grund")[:200])
            return web.Response(status=200)
        if channel_id is None or not challenge or mode not in ("subscribe", "unsubscribe"):
            return web.Response(status=404)
        if not youtube_websub.take_pending(mode, channel_id):
            return web.Response(status=404)

        monitored = await db_stream_alerts.get_monitored_channel("youtube", channel_id)
        if mode == "unsubscribe":
            return web.Response(status=404) if monitored else web.Response(text=challenge)
        if monitored is None:
            return web.Response(status=404)
        expires_at = youtube_websub.lease_expires(request.query.get("hub.lease_seconds"))
        await db_youtube_uploads.set_websub_expires(monitored["id"], expires_at)
        log.info("YouTube-Push: Abo für %s bestätigt (bis %s UTC).", monitored["streamer_name"],
                 expires_at.strftime("%d.%m. %H:%M") if expires_at else "unbekannt")
        return web.Response(text=challenge)

    async def handle_youtube(self, request: web.Request) -> web.Response:
        """Neues oder geändertes Video. Immer 204, auch bei falscher Signatur (so verlangt es WebSub — sonst würde der
        Hub wiederholen); verarbeitet wird im Hintergrund."""
        if request.content_length is not None and request.content_length > youtube_websub.MAX_BODY:
            return web.Response(status=413)
        body = await request.read()
        if not youtube_websub.signature_valid(body, request.headers.get("X-Hub-Signature")):
            log.debug("YouTube-Push: Signatur ungültig oder fehlt, verworfen.")
            return web.Response(status=204)
        cog = self.bot.get_cog("YoutubePolling")
        for pushed in youtube_websub.parse_notification(body):
            if cog is not None:
                self._spawn(cog.handle_push(pushed.channel_id, pushed.video_id))
        return web.Response(status=204)

    async def handle_kick(self, request: web.Request) -> web.Response:
        body = await request.read()

        if not await self._verify_kick_signature(request, body):
            log.warning("Kick-Webhook: ungültige Signatur, Request abgelehnt.")
            return web.Response(status=403)

        msg_id = request.headers.get(KICK_MESSAGE_ID_HEADER)
        if not msg_id or self._seen_before(msg_id):
            return web.Response(status=200)

        msg_type = request.headers.get("Kick-Event-Type")

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return web.Response(status=400, text="Invalid JSON")

        if msg_type == "livestream.status.updated":
            self._spawn(self._execute_kick(data))
            return web.Response(status=200)
        if msg_type == "livestream.metadata.updated":
            self._spawn(self._execute_kick(data, metadata=True))
            return web.Response(status=200)

        log.warning("Kick-Webhook: unbekannter Event-Type '%s'.", msg_type)
        return web.Response(status=200)

    async def _execute_kick(self, data: dict, *, metadata: bool = False):
        async with self._notification_slots:
            try:
                kick_cog = self.bot.get_cog("Kick")
                if kick_cog:
                    if metadata:
                        await kick_cog.kick_process_metadata(data)
                    else:
                        await kick_cog.kick_process_notification(data)
                else:
                    log.error("Kick-Cog ist nicht geladen! Notification abgebrochen.")
            except Exception:
                log.exception("Fehler bei der Verarbeitung im Kick-Modul")

async def setup(bot):
    await bot.add_cog(WebhookServer(bot))