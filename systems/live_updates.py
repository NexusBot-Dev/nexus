"""Live-Nachricht während des Streams aktualisieren, wenn sich Titel, Kategorie oder „ab 18“ ändern.

Twitch meldet das per EventSub `channel.update`, Kick per Webhook `livestream.metadata.updated`. Der neue Stand
wird sofort gespeichert (live_streams); bearbeitet werden die Nachrichten erst nach UPDATE_DELAY_SECONDS. So gibt
es bei mehreren Änderungen kurz hintereinander nur eine Bearbeitung pro Nachricht — Twitch schickt laut Doku
für eine Änderung manchmal auch mehrere Events.
"""
import asyncio
import logging

import discord

from cogs.utils import get_lang
from database import db_live_streams, db_stream_alerts
from systems import background
from systems.alert_dispatch import ALERT_CONCURRENCY
from systems.live_embed import build_live_embed

log = logging.getLogger(__name__)

UPDATE_DELAY_SECONDS = 30

# Überwachter Kanal → laufende Wartezeit bis zur Bearbeitung
_pending: dict[int, asyncio.Task] = {}


async def metadata_changed(bot, platform: str, monitored_channel_id: int, streamer_name: str, *,
                           title, category_id, category_name, mature: bool | None = None) -> bool:
    """Neuer Stand vom Event. Läuft kein Stream (keine Zeile in live_streams) oder ist alles gleich geblieben,
    passiert nichts. Gibt zurück, ob sich etwas geändert hat."""
    if not await db_live_streams.update_metadata(monitored_channel_id, title, category_id, category_name, mature):
        return False
    pending = _pending.get(monitored_channel_id)
    if pending is None or pending.done():
        _pending[monitored_channel_id] = background.spawn(
            _update_later(bot, platform, monitored_channel_id, streamer_name), name="live-update")
    return True


async def _update_later(bot, platform: str, monitored_channel_id: int, streamer_name: str) -> None:
    try:
        await asyncio.sleep(UPDATE_DELAY_SECONDS)
        await update_live_messages(bot, platform, monitored_channel_id, streamer_name)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Live-Nachrichten von Kanal %s konnten nicht aktualisiert werden.", monitored_channel_id)
    finally:
        if _pending.get(monitored_channel_id) is asyncio.current_task():
            del _pending[monitored_channel_id]


async def update_live_messages(bot, platform: str, monitored_channel_id: int, streamer_name: str) -> int:
    """Alle Live-Nachrichten des Streams mit dem gespeicherten Stand neu bauen. Gibt die Zahl der bearbeiteten zurück."""
    stream = await db_live_streams.get(monitored_channel_id)
    monitored = await db_stream_alerts.get_monitored_channel_by_id(monitored_channel_id)
    # Stream inzwischen beendet: Die Nachrichten sind (gleich) „Stream beendet“ — nicht zurückschreiben
    if stream is None or monitored is None or not monitored.get("live"):
        return 0

    sem = asyncio.Semaphore(ALERT_CONCURRENCY)

    async def edit(sub: dict) -> bool:
        async with sem:
            embed = build_live_embed(await get_lang(sub["guild_id"]), platform, streamer_name, stream)
            message = bot.get_partial_messageable(int(sub["live_message_channel_id"])).get_partial_message(
                int(sub["live_message_id"]))
            try:
                # Ohne attachments: Ein angehängtes Kick-Vorschaubild bleibt. Ein Bearbeiten pingt nicht erneut.
                await message.edit(embed=embed)
                return True
            except (discord.NotFound, discord.Forbidden):
                return False
            except discord.HTTPException:
                log.exception("Live-Nachricht %s konnte nicht aktualisiert werden.", sub["live_message_id"])
                return False

    results = await asyncio.gather(*(edit(sub) for sub in await db_stream_alerts.get_live_messages(monitored_channel_id)))
    edited = sum(results)
    log.info("Live-Nachrichten von %s aktualisiert: %d von %d.", streamer_name, edited, len(results))
    return edited
