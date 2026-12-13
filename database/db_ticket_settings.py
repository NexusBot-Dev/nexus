import copy

from cachetools import TTLCache

from database.query import connection, execute

# Feste Auswahl für die zwei Fristen (Stunden)
CLOSURE_OPTIONS  = (12, 24, 48, 72, 168)   # automatisch schließen ohne Reaktion
DELETION_OPTIONS = (1, 12, 24, 48, 168)    # Channel löschen nach dem Schließen
DEFAULT_CLOSURE_HOURS  = 72
DEFAULT_DELETION_HOURS = 24

_cache: TTLCache[int, dict] = TTLCache(maxsize=2000, ttl=900)

def forget_guild(guild_id: int) -> None:
    """Cache-Eintrag verwerfen — nach dem Löschen aller Guild-Daten (db_settings.delete_guild_data)."""
    _cache.pop(guild_id, None)

# Die Panels stehen seit Stufe 2 in ticket_panels (db_ticket_panels); die alten panel_*-Spalten werden nicht mehr gelesen
UPDATABLE_TICKET_COLUMNS = frozenset({"closure_timeout_hours", "deletion_delay_hours"})

_SELECT = """SELECT closure_timeout_hours, deletion_delay_hours
             FROM ticket_settings WHERE guild_id = %s"""

_DEFAULTS = {"closure_timeout_hours": DEFAULT_CLOSURE_HOURS, "deletion_delay_hours": DEFAULT_DELETION_HOURS}

async def get_ticket_settings(guild_id: int) -> dict:
    """Ticket-Einstellungen einer Guild (die zwei Fristen). Legt bei Bedarf eine Zeile mit Defaults an."""
    cached = _cache.get(guild_id)
    if cached is not None:
        return copy.deepcopy(cached)

    async with connection() as conn:
        row = await conn.fetch_one(_SELECT, (guild_id,))
        if row is None:
            await conn.execute(
                """INSERT INTO ticket_settings (guild_id) VALUES (%s)
                   ON DUPLICATE KEY UPDATE guild_id = guild_id""",
                (guild_id,),
            )
            row = await conn.fetch_one(_SELECT, (guild_id,))

    row = row or dict(_DEFAULTS)
    _cache[guild_id] = copy.deepcopy(row)
    return row

async def update_ticket_settings(guild_id: int, **fields) -> dict:
    """Aktualisiert einzelne Spalten (nur Whitelist) und prüft die Werte."""
    if not fields:
        return await get_ticket_settings(guild_id)

    unknown = fields.keys() - UPDATABLE_TICKET_COLUMNS
    if unknown:
        raise ValueError(f"update_ticket_settings: unbekannte oder nicht erlaubte Spalte(n): {', '.join(sorted(unknown))}")
    if "closure_timeout_hours" in fields and fields["closure_timeout_hours"] not in CLOSURE_OPTIONS:
        raise ValueError(f"closure_timeout_hours muss einer dieser Werte sein: {CLOSURE_OPTIONS}")
    if "deletion_delay_hours" in fields and fields["deletion_delay_hours"] not in DELETION_OPTIONS:
        raise ValueError(f"deletion_delay_hours muss einer dieser Werte sein: {DELETION_OPTIONS}")

    await get_ticket_settings(guild_id)   # stellt sicher, dass die Zeile existiert

    columns = ", ".join(f"`{key}` = %s" for key in fields)
    values = list(fields.values()) + [guild_id]

    await execute(f"UPDATE ticket_settings SET {columns} WHERE guild_id = %s", values)

    _cache.pop(guild_id, None)
    return await get_ticket_settings(guild_id)
