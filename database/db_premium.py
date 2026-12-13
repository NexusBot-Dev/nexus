"""Premium-Tabelle: eine Zeile pro Server (expires_at None = unbegrenzt, source discord/gift/manual).

Nur SQL — wann Premium vergeben, verlängert oder beendet wird, entscheidet systems/premium.py. Die Funktionen mit
`tx` laufen in dessen Transaktion (lesen mit Sperre, dann schreiben)."""
from datetime import datetime

from database.query import Tx, execute, fetch_all, fetch_one


async def get(guild_id: int) -> dict | None:
    """{"expires_at", "source"} oder None, wenn der Server nie Premium hatte."""
    return await fetch_one("SELECT expires_at, source FROM premium WHERE guild_id = %s", (guild_id,))


async def get_for_update(tx: Tx, guild_id: int) -> dict | None:
    """Wie get(), sperrt die Zeile aber bis zum Ende der Transaktion (gleichzeitige Vergaben warten)."""
    return await tx.fetch_one("SELECT expires_at, source FROM premium WHERE guild_id = %s FOR UPDATE", (guild_id,))


async def upsert(guild_id: int, expires_at: datetime | None, source: str, now: datetime, tx: Tx | None = None) -> None:
    """Premium anlegen oder Ablauf und Quelle überschreiben."""
    sql = """INSERT INTO premium (guild_id, expires_at, source, updated_at)
             VALUES (%s, %s, %s, %s)
             ON DUPLICATE KEY UPDATE
                 expires_at = VALUES(expires_at),
                 source = VALUES(source),
                 updated_at = VALUES(updated_at)"""
    args = (guild_id, expires_at, source, now)
    if tx is None:
        await execute(sql, args)
    else:
        await tx.execute(sql, args)


async def end_discord(guild_id: int, now: datetime) -> bool:
    """Discord-Abo-Premium enden lassen (expires_at = jetzt). False, wenn der Server keins hat."""
    result = await execute(
        "UPDATE premium SET expires_at = %s, updated_at = %s WHERE guild_id = %s AND source = 'discord'",
        (now, now, guild_id),
    )
    return result.rowcount > 0


async def active_discord_guild_ids() -> set[int]:
    """Server mit laufendem Discord-Abo-Premium laut Datenbank."""
    rows = await fetch_all(
        """SELECT guild_id FROM premium
           WHERE source = 'discord'
           AND (expires_at IS NULL OR expires_at > NOW())"""
    )
    return {row["guild_id"] for row in rows}
