"""Nutzerdaten eines Servers, die gelöscht werden, wenn jemand den Server verlässt (Datenschutzerklärung, DSGVO):
Verwarnungen, Level-Fortschritt und Giveaway-Teilnahmen.

delete_member_data: beim Verlassen (cogs/goodbye.py) und bei der Bereinigung.
find_leftovers / delete_leftovers: Daten von Usern, die nicht mehr auf dem Server sind, deren Verlassen der Bot
aber nicht mitbekommen hat (bis Dezember 2026 hörte er nur auf on_member_remove, das nur für Mitglieder im
Cache kommt). Für den Owner-Befehl /owner member-cleanup.
"""
import asyncio
import logging
from dataclasses import dataclass

import discord

from database import db_giveaways, db_levels, db_warnings

log = logging.getLogger(__name__)

QUERY_BATCH = 100   # Discord: höchstens 100 User-IDs pro Mitglieder-Abfrage


async def delete_member_data(guild_id: int, user_id: int) -> bool:
    """Löscht die Daten eines Users auf dem Server. Die drei Löschungen laufen unabhängig: Scheitert eine,
    werden die anderen trotzdem ausgeführt. Fehler werden geloggt, nicht weitergereicht (beim Verlassen darf
    daran die Abschiedsnachricht nicht scheitern). Gibt zurück, ob alles geklappt hat."""
    results = await asyncio.gather(
        db_levels.delete_user(guild_id, user_id),
        db_warnings.clear_warnings(guild_id, user_id),
        db_giveaways.delete_user(guild_id, user_id),
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, BaseException)]
    for e in errors:
        log.error("DSGVO-Löschung für User %s auf Guild %s teilweise fehlgeschlagen:", user_id, guild_id, exc_info=e)
    if errors:
        return False
    log.info("DSGVO: Daten von User %s auf Guild %s gelöscht.", user_id, guild_id)
    return True


@dataclass
class Leftover:
    user_id: int
    warnings: int = 0
    levels: bool = False
    giveaway_entries: int = 0


async def stored_users(guild_id: int) -> dict[int, Leftover]:
    """Alle User, von denen Nexus auf dem Server Daten gespeichert hat."""
    warnings, levels, entries = await asyncio.gather(
        db_warnings.count_by_user(guild_id),
        db_levels.stored_user_ids(guild_id),
        db_giveaways.count_entries_by_user(guild_id),
    )
    users: dict[int, Leftover] = {}
    for user_id, count in warnings.items():
        users.setdefault(user_id, Leftover(user_id)).warnings = count
    for user_id in levels:
        users.setdefault(user_id, Leftover(user_id)).levels = True
    for user_id, count in entries.items():
        users.setdefault(user_id, Leftover(user_id)).giveaway_entries = count
    return users


async def find_leftovers(guild: discord.Guild) -> list[Leftover]:
    """Gespeicherte User, die nicht mehr auf dem Server sind.

    Wer im Cache ist, ist Mitglied. Alle anderen fragt Nexus gezielt bei Discord ab (je 100 IDs), statt die
    ganze Mitgliederliste zu laden. Läuft eine Abfrage in einen Timeout, wird die Ausnahme weitergereicht —
    dann darf für diesen Server nichts gelöscht werden."""
    stored = await stored_users(guild.id)
    candidates = sorted(user_id for user_id in stored if guild.get_member(user_id) is None)
    present: set[int] = set()
    for i in range(0, len(candidates), QUERY_BATCH):
        batch = candidates[i:i + QUERY_BATCH]
        members = await guild.query_members(user_ids=batch, limit=len(batch), cache=False)
        present.update(m.id for m in members)
    return [stored[user_id] for user_id in candidates if user_id not in present]


async def delete_leftovers(guild: discord.Guild, user_ids: set[int]) -> int:
    """Daten der angegebenen User löschen — aber nur, wer weiterhin nicht auf dem Server ist
    (zwischen Vorschau und Bestätigung kann jemand zurückgekommen sein). Gibt die Anzahl der User zurück."""
    still_gone = [left.user_id for left in await find_leftovers(guild) if left.user_id in user_ids]
    deleted = 0
    for user_id in still_gone:
        if await delete_member_data(guild.id, user_id):
            deleted += 1
    if still_gone:
        log.warning("Bereinigung: Daten von %s User(n) auf Guild %s gelöscht, die den Server verlassen hatten.",
                    deleted, guild.id)
    return deleted
