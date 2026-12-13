"""Webhook-Abos bei Twitch (EventSub) mit den überwachten Streamern abgleichen.

Nexus legt die Abos stream.online, stream.offline und channel.update an, wenn der erste Server einen Streamer
hinzufügt (stream_alert_service.add_alert). Twitch kann ein Abo danach von sich aus beenden („revocation“), vor allem
mit notification_failures_exceeded: Zustellungen sind wiederholt gescheitert (Bot länger weg, Deploy, nginx-Limit,
zu langsame Antwort). Ab dann kommen für diesen Streamer keine Live-Meldungen mehr — auf keinem Server und ohne
Fehlermeldung; ein weiterer Server, der ihn hinzufügt, legt nichts neu an.

reconcile() vergleicht die Abos bei Twitch mit monitored_channels und legt fehlende neu an:
  - stündlich und einmal kurz nach dem Start (integrations/twitch.py)
  - REVOCATION_DELAY_SECONDS nach einer revocation (integrations/webhook.py), nicht erst zur nächsten vollen Stunde

Abos, die Twitch nicht mehr zustellt (Status außer enabled/pending), werden bei Twitch gelöscht und neu angelegt.
Abos mit anderer Callback-Adresse (etwa ein Testbot mit derselben Twitch-App) bleiben unberührt, ebenso Abos für
Streamer, die niemand mehr überwacht — die räumt prune_orphaned_channels bzw. das Entfernen des Alerts auf.
"""
import asyncio
import logging

from config import settings
from database import db_stream_alerts
from systems import background, twitch_api
from systems.stream_alert_locks import streamer_lock

log = logging.getLogger(__name__)

# Diese Status stellt Twitch zu (pending: Twitch prüft die Callback-Adresse gerade)
ACTIVE_STATUSES = frozenset({"enabled", "webhook_callback_verification_pending"})

# (Typ, Version, Spalte in monitored_channels) — wie in twitch_api._twitch_create_subscriptions
SUBSCRIPTION_TYPES = (
    ("stream.online", "1", "eventsub_online_id"),
    ("stream.offline", "1", "eventsub_offline_id"),
    ("channel.update", "2", "eventsub_update_id"),
)

# Bei diesen Gründen hilft sofortiges Neuanlegen nicht (Konto weg bzw. Freigabe entzogen) — der stündliche Abgleich
# versucht es trotzdem weiter und loggt das Scheitern
REVOCATION_WITHOUT_RETRY = frozenset({"user_removed", "authorization_revoked"})
REVOCATION_DELAY_SECONDS = 60   # mehrere Widerrufe kurz hintereinander → ein Abgleich

_run_lock = asyncio.Lock()
_tasks: set[asyncio.Task] = set()
_scheduled = False


def _broadcaster(subscription: dict) -> str | None:
    return (subscription.get("condition") or {}).get("broadcaster_user_id")


def _is_ours(subscription: dict) -> bool:
    return (subscription.get("transport") or {}).get("callback") == twitch_api.CALLBACK_URL


async def _create(sub_type: str, version: str, broadcaster_id: str) -> str:
    """Abo anlegen. Gibt es das Abo schon (409, z. B. gerade von add_alert angelegt), dessen ID von Twitch holen."""
    try:
        return await twitch_api.create_eventsub_subscription(
            sub_type, broadcaster_id, twitch_api.CALLBACK_URL, settings().twitch_webhook_secret, version=version)
    except twitch_api.TwitchApiError as e:
        if e.status != 409:
            raise
    for subscription in await twitch_api.list_eventsub_subscriptions(user_id=broadcaster_id):
        if (subscription.get("type") == sub_type and _is_ours(subscription)
                and subscription.get("status") in ACTIVE_STATUSES):
            return subscription["id"]
    raise RuntimeError(f"{sub_type}: Twitch meldet 409, das Abo ist aber nicht aktiv auffindbar")


async def reconcile(pause_seconds: float = 0.5) -> dict:
    """Ein Abgleich (nie zwei gleichzeitig). Gibt Zahlen fürs Log zurück:
    ok (Streamer ohne Änderung), created (neu angelegte Abos), removed (gelöschte tote Abos),
    fixed (nur IDs in der Datenbank korrigiert), failed (Streamer, bei denen etwas nicht geklappt hat)."""
    async with _run_lock:
        return await _reconcile(pause_seconds)


async def _reconcile(pause_seconds: float) -> dict:
    stats = {"ok": 0, "created": 0, "removed": 0, "fixed": 0, "failed": 0}

    # Erst die Streamer, dann die Abos bei Twitch: Wer dazwischen hinzukommt, fehlt in der Streamer-Liste
    # (statt mit seinen frischen Abos in der Liste von Twitch zu fehlen und doppelt angelegt zu werden)
    channels = await db_stream_alerts.get_monitored_channels_by_platform("twitch")
    subscriptions = [s for s in await twitch_api.list_eventsub_subscriptions() if _is_ours(s)]

    active: dict[tuple[str, str | None], str] = {}
    for subscription in subscriptions:
        if subscription.get("status") in ACTIVE_STATUSES:
            active[(subscription.get("type"), _broadcaster(subscription))] = subscription["id"]
            continue
        log.warning("Twitch-EventSub: %s-Abo für Kanal %s ist %s — wird gelöscht und neu angelegt.",
                    subscription.get("type"), _broadcaster(subscription), subscription.get("status"))
        try:
            await twitch_api.delete_eventsub_subscription(subscription["id"])
            stats["removed"] += 1
        except Exception as e:
            log.warning("Twitch-EventSub: totes Abo %s ließ sich nicht löschen: %s", subscription["id"], e)

    for row in channels:
        broadcaster_id = row["platform_channel_id"]
        found = {column: active[(sub_type, broadcaster_id)]
                 for sub_type, _, column in SUBSCRIPTION_TYPES if (sub_type, broadcaster_id) in active}
        missing = [(sub_type, version, column) for sub_type, version, column in SUBSCRIPTION_TYPES
                   if column not in found]
        if not missing and all(row.get(column) == sub_id for column, sub_id in found.items()):
            stats["ok"] += 1
            continue

        problems: list[str] = []
        # Gleiche Sperre wie add_alert/remove_alert: Wird der Streamer gerade entfernt, kein neues Abo anlegen
        async with streamer_lock("twitch", broadcaster_id):
            monitored = await db_stream_alerts.get_monitored_channel_by_id(row["id"])
            if monitored is None:
                continue
            ids = {column: sub_id for column, sub_id in found.items() if monitored.get(column) != sub_id}
            if ids and not missing:
                stats["fixed"] += 1
            for sub_type, version, column in missing:
                try:
                    ids[column] = await _create(sub_type, version, broadcaster_id)
                    stats["created"] += 1
                except Exception as e:
                    problems.append(f"{sub_type}: {e}")
            if ids:
                await db_stream_alerts.set_eventsub_columns(row["id"], ids)

        if problems:
            stats["failed"] += 1
            log.warning("Twitch-EventSub: Abos für %s (%s) nicht wiederhergestellt — %s",
                        row["streamer_name"], broadcaster_id, "; ".join(problems))
        elif missing:
            log.info("Twitch-EventSub: %s für %s neu angelegt.",
                     ", ".join(sub_type for sub_type, _, _ in missing), row["streamer_name"])
        await asyncio.sleep(pause_seconds)

    return stats


def log_stats(stats: dict) -> None:
    if stats["created"] or stats["removed"] or stats["fixed"] or stats["failed"]:
        log.info("Twitch-EventSub-Abgleich: %(ok)s in Ordnung, %(created)s neu angelegt, %(removed)s tote gelöscht, "
                 "%(fixed)s IDs korrigiert, %(failed)s mit Fehler.", stats)


def reconcile_soon(reason: str | None) -> None:
    """Nach einer revocation: in REVOCATION_DELAY_SECONDS abgleichen. Mehrere Widerrufe in dieser Zeit ergeben einen
    Lauf; kommt einer während des Laufs, folgt ein weiterer."""
    global _scheduled
    if reason in REVOCATION_WITHOUT_RETRY or _scheduled:
        return
    _scheduled = True
    background.spawn(_reconcile_later(), name="twitch-eventsub-reconcile", group=_tasks)


async def _reconcile_later() -> None:
    global _scheduled
    try:
        await asyncio.sleep(REVOCATION_DELAY_SECONDS)
    finally:
        _scheduled = False
    log_stats(await reconcile())
