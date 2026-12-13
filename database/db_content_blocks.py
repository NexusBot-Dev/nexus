"""Server, die keine eigenen Inhalte (Streamplan-Texte und -Bilder) mehr hochladen dürfen — gesetzt per Owner-Befehl
(cogs/owner_tools.py), z. B. nach einer Meldung rechtswidriger Inhalte. Bleibt beim Löschen der Server-Daten erhalten."""
from database.query import execute, fetch_one


async def get_block(guild_id: int) -> dict | None:
    return await fetch_one("SELECT reason, blocked_at FROM content_blocks WHERE guild_id = %s", (guild_id,))


async def is_blocked(guild_id: int) -> bool:
    return await get_block(guild_id) is not None


async def block(guild_id: int, reason: str | None) -> None:
    await execute(
        """INSERT INTO content_blocks (guild_id, reason) VALUES (%s, %s)
           ON DUPLICATE KEY UPDATE reason = VALUES(reason), blocked_at = CURRENT_TIMESTAMP""",
        (guild_id, reason),
    )


async def unblock(guild_id: int) -> bool:
    result = await execute("DELETE FROM content_blocks WHERE guild_id = %s", (guild_id,))
    return result.rowcount > 0
