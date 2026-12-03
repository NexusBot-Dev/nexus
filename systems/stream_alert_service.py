"""Stream-Alert hinzufügen und entfernen — ein Ablauf für Slash-Commands und Dashboard.

Die Aufrufer prüfen vorher ihre Eingaben (Plattform, Name, Kanal, Nachricht) und übersetzen
einen `AlertError` in ihre eigene Meldung; hier passiert alles ab der Limit-Prüfung.
"""
import asyncio
import logging
from dataclasses import dataclass
from database import db_limits, db_stream_alerts
from systems.platform_registry import PLATFORM_HANDLERS
from systems.premium import is_premium
from systems.stream_alert_locks import guild_lock, streamer_lock

log = logging.getLogger(__name__)


class AlertError(Exception):
    """Erwarteter Abbruch. reason: "limit" (limit=), "user_not_found", "subscription_failed",
    "already_monitored" oder "not_monitored"."""

    def __init__(self, reason: str, **params):
        super().__init__(reason)
        self.reason = reason
        self.params = params


@dataclass(frozen=True)
class AddedAlert:
    monitored_channel_id: int
    subscription_id: int
    streamer_name: str   # Anzeigename von der Plattform


async def add_alert(
    guild_id: int, platform: str, login: str, channel_id: int, message: str | None,
) -> AddedAlert:
    """Richtet den Alert ein. `login` ist bereits normalisiert (handler.normalize_input)."""
    handler = PLATFORM_HANDLERS[platform]

    # Gesperrt bis zum Speichern: Limit, gemeinsamer Streamer-Eintrag und Webhook-Abo (siehe stream_alert_locks)
    async with guild_lock(guild_id, platform):
        current_count = await db_stream_alerts.count_subscriptions_for_guild(guild_id, platform)
        limit = await db_limits.get_limit(guild_id, f"stream_alerts_{platform}", await is_premium(guild_id))
        if current_count >= limit:
            raise AlertError("limit", limit=limit)

        user = await handler.resolve_user(login)
        if user is None:
            raise AlertError("user_not_found")

        external_id = user["id"]
        async with streamer_lock(platform, external_id):
            monitored = await db_stream_alerts.get_monitored_channel(platform, external_id)

            if monitored is None:
                sub_ids = {}
                if handler.create_subscriptions:
                    try:
                        sub_ids = await handler.create_subscriptions(external_id)
                    except Exception:
                        log.exception("Subscription-Anlage für %s (%s) fehlgeschlagen.", login, platform)
                        raise AlertError("subscription_failed") from None

                monitored = await db_stream_alerts.get_or_create_monitored_channel(
                    platform, external_id, user["display_name"]
                )
                if sub_ids:
                    await db_stream_alerts.set_eventsub_ids(
                        monitored["id"], sub_ids.get("online_id"), sub_ids.get("offline_id"), sub_ids.get("update_id")
                    )
                if handler.on_channel_created:
                    try:
                        await handler.on_channel_created(monitored["id"], user)
                    except Exception:
                        log.exception("on_channel_created-Hook für %s (%s) fehlgeschlagen.", login, platform)
            elif await db_stream_alerts.get_subscription(guild_id, monitored["id"]) is not None:
                raise AlertError("already_monitored")

            subscription_id = await db_stream_alerts.add_subscription(
                guild_id=guild_id, channel_id=channel_id, monitored_channel_id=monitored["id"], message=message,
            )

    log.info("%s-Alert für %s auf Guild %s eingerichtet.", platform, login, guild_id)
    return AddedAlert(monitored["id"], subscription_id, user["display_name"])


async def remove_alert(guild_id: int, monitored: dict) -> None:
    """Entfernt den Alert dieses Servers. War es der letzte Server, werden auch das Webhook-Abo
    bei der Plattform und der gemeinsame Streamer-Eintrag gelöscht."""
    async with streamer_lock(monitored["platform"], monitored["platform_channel_id"]):
        if not await db_stream_alerts.remove_subscription(guild_id, monitored["id"]):
            raise AlertError("not_monitored")

        if await db_stream_alerts.is_channel_still_referenced(monitored["id"]):
            return

        await _delete_channel(monitored)
        log.info("Letzter Server hat %s entfernt — Abos und Kanal-Eintrag bereinigt.", monitored["streamer_name"])


async def prune_orphaned_channels() -> int:
    """Löscht Streamer, die kein Server mehr abonniert hat — samt Webhook-Abo bei der Plattform.
    Solche Einträge entstehen, wenn die DSGVO-Löschung (delete_guild_data) die Abos eines Servers
    direkt aus der Tabelle entfernt. Gibt die Zahl der gelöschten Streamer zurück."""
    pruned = 0
    for row in await db_stream_alerts.get_unreferenced_channels():
        try:
            # Gleiche Sperre wie add_alert: Abonniert ein Server den Streamer gerade neu, bleibt er
            async with streamer_lock(row["platform"], row["platform_channel_id"]):
                if await db_stream_alerts.is_channel_still_referenced(row["id"]):
                    continue
                monitored = await db_stream_alerts.get_monitored_channel_by_id(row["id"])
                if monitored is None:
                    continue
                await _delete_channel(monitored)
                pruned += 1
        except Exception:
            log.exception("Verwaisten Streamer %s (%s) konnte ich nicht löschen.", row["streamer_name"], row["platform"])
    if pruned:
        log.info("%s verwaiste(n) Streamer gelöscht (kein Server hatte sie mehr abonniert).", pruned)
    return pruned


async def add_missing_update_subscriptions(pause_seconds: float = 1.0) -> int:
    """Rüstet bei Streamern, die vor den Titel-/Kategorie-Abos eingerichtet wurden, das Abo nach (beim Bot-Start).
    Einer nach dem anderen; schlägt eins fehl, wird es beim nächsten Start erneut versucht."""
    platforms = tuple(name for name, handler in PLATFORM_HANDLERS.items() if handler.create_update_subscription)
    if not platforms:
        return 0
    added = 0
    for row in await db_stream_alerts.get_channels_without_update_subscription(platforms):
        try:
            # Gleiche Sperre wie add_alert/remove_alert: Wird der Streamer gerade entfernt, kein neues Abo anlegen
            async with streamer_lock(row["platform"], row["platform_channel_id"]):
                monitored = await db_stream_alerts.get_monitored_channel_by_id(row["id"])
                if monitored is None or monitored.get("eventsub_update_id"):
                    continue
                handler = PLATFORM_HANDLERS[row["platform"]]
                update_id = await handler.create_update_subscription(row["platform_channel_id"])
                await db_stream_alerts.set_update_subscription(row["id"], update_id)
                added += 1
        except Exception:
            log.exception("Titel-/Kategorie-Abo für %s (%s) konnte nicht nachgerüstet werden.",
                          row["streamer_name"], row["platform"])
        await asyncio.sleep(pause_seconds)
    if added:
        log.info("Titel-/Kategorie-Abos für %s Streamer nachgerüstet.", added)
    return added


async def _delete_channel(monitored: dict) -> None:
    """Webhook-Abo bei der Plattform und den Streamer-Eintrag löschen. Nur unter streamer_lock aufrufen,
    nachdem geprüft wurde, dass kein Server ihn mehr abonniert hat."""
    handler = PLATFORM_HANDLERS.get(monitored["platform"])
    if handler and handler.delete_subscriptions:
        try:
            await handler.delete_subscriptions(monitored)
        except Exception:
            log.exception("Subscription-Löschung für %s fehlgeschlagen — DB-Eintrag wird trotzdem entfernt.",
                          monitored["streamer_name"])
    await db_stream_alerts.delete_monitored_channel(monitored["id"])
