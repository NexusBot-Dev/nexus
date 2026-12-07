"""Willkommens-, Boost- und Abschiedsnachrichten.

- greeting_settings: Aussehen, eine Zeile pro Server und Art. Fehlt die Zeile, gelten die Standardwerte —
  die Nachrichten sehen dann aus wie vor dieser Einstellung.
- greeting_messages: eigene Nachrichtentexte, beliebig viele pro Server und Art (Limit: db_limits,
  Schlüssel welcome_messages / boost_messages)."""
import copy
import aiomysql
import database.database as db
from cachetools import TTLCache
from database import db_settings

KINDS = ("welcome", "boost", "goodbye")

DEFAULTS = {
    "style": "embed",          # "embed" oder "text" (Klartext)
    "title": None,             # eigener Titel, None = Standardtitel
    "image_url": None,         # Bild/GIF unter der Nachricht
    "color": None,             # eigene Farbe (nur mit Premium wirksam), None = Serverfarbe
    "mention_user": False,     # welcome, Embed: Mitglied über dem Embed erwähnen (pingt)
    "wait_for_rules": False,   # welcome: erst begrüßen, wenn die Regeln bestätigt sind
    "tier_message": False,     # boost: Meldung bei neuer Boost-Stufe
}
_BOOL_FIELDS = ("mention_user", "wait_for_rules", "tier_message")

_greeting_cache: TTLCache[tuple[int, str], dict] = TTLCache(maxsize=4_000, ttl=900)


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"Unbekannte Art: {kind}")


async def get_style(guild_id: int, kind: str) -> dict:
    """Einstellungen einer Art, fehlende Zeile = DEFAULTS."""
    _check_kind(kind)
    cached = _greeting_cache.get((guild_id, kind))
    if cached is not None:
        return copy.deepcopy(cached)

    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                f"SELECT {', '.join(DEFAULTS)} FROM greeting_settings WHERE guild_id = %s AND kind = %s",
                (guild_id, kind),
            )
            row = await cur.fetchone()

    style = dict(DEFAULTS)
    if row:
        style.update(row)
        for name in _BOOL_FIELDS:
            style[name] = bool(style[name])
    _greeting_cache[(guild_id, kind)] = copy.deepcopy(style)
    return style


async def set_style(guild_id: int, kind: str, **fields) -> dict:
    """Ändert einzelne Felder (z. B. style="text", title=None) und gibt die neuen Einstellungen zurück."""
    _check_kind(kind)
    unknown = fields.keys() - DEFAULTS.keys()
    if unknown:
        raise ValueError(f"set_style: unbekannte Feld(er): {', '.join(sorted(unknown))}")
    if not fields:
        return await get_style(guild_id, kind)

    await db_settings.get_or_create_guild(guild_id)   # Fremdschlüssel auf guild_settings
    columns = ", ".join(f"`{k}`" for k in fields)
    placeholders = ", ".join(["%s"] * len(fields))
    updates = ", ".join(f"`{k}` = VALUES(`{k}`)" for k in fields)
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"INSERT INTO greeting_settings (guild_id, kind, {columns}) VALUES (%s, %s, {placeholders}) "
                f"ON DUPLICATE KEY UPDATE {updates}",
                (guild_id, kind, *fields.values()),
            )
    _greeting_cache.pop((guild_id, kind), None)
    return await get_style(guild_id, kind)


async def get_messages(guild_id: int, kind: str) -> list[dict]:
    """Eigene Nachrichten einer Art, älteste zuerst (bei gleicher Zeit nach id)."""
    _check_kind(kind)
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, message, created_at FROM greeting_messages WHERE guild_id = %s AND kind = %s "
                "ORDER BY created_at ASC, id ASC",
                (guild_id, kind),
            )
            return list(await cur.fetchall())


async def count_messages(guild_id: int, kind: str) -> int:
    _check_kind(kind)
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM greeting_messages WHERE guild_id = %s AND kind = %s", (guild_id, kind)
            )
            (count,) = await cur.fetchone()
            return count


async def add_message(guild_id: int, kind: str, message: str) -> int:
    """Legt eine Nachricht an und gibt ihre id zurück."""
    _check_kind(kind)
    await db_settings.get_or_create_guild(guild_id)   # Fremdschlüssel auf guild_settings
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO greeting_messages (guild_id, kind, message) VALUES (%s, %s, %s)",
                (guild_id, kind, message),
            )
            return cur.lastrowid


async def update_message(guild_id: int, kind: str, message_id: int, message: str) -> bool:
    """False, wenn es die Nachricht für diesen Server und diese Art nicht gibt."""
    _check_kind(kind)
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE greeting_messages SET message = %s WHERE id = %s AND guild_id = %s AND kind = %s",
                (message, message_id, guild_id, kind),
            )
            return cur.rowcount > 0


async def delete_message(guild_id: int, kind: str, message_id: int) -> bool:
    """False, wenn es die Nachricht für diesen Server und diese Art nicht gibt."""
    _check_kind(kind)
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM greeting_messages WHERE id = %s AND guild_id = %s AND kind = %s",
                (message_id, guild_id, kind),
            )
            return cur.rowcount > 0


def forget_guild(guild_id: int) -> None:
    """Cache-Einträge verwerfen — nach dem Löschen aller Guild-Daten (db_settings.delete_guild_data)."""
    for kind in KINDS:
        _greeting_cache.pop((guild_id, kind), None)
