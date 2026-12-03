"""Server, die keine eigenen Inhalte (Streamplan-Texte und -Bilder) mehr hochladen dürfen — gesetzt per Owner-Befehl
(cogs/owner_tools.py), z. B. nach einer Meldung rechtswidriger Inhalte. Bleibt beim Löschen der Server-Daten erhalten."""
import aiomysql
import database.database as db


async def get_block(guild_id: int) -> dict | None:
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT reason, blocked_at FROM content_blocks WHERE guild_id = %s", (guild_id,))
            return await cur.fetchone()


async def is_blocked(guild_id: int) -> bool:
    return await get_block(guild_id) is not None


async def block(guild_id: int, reason: str | None) -> None:
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """INSERT INTO content_blocks (guild_id, reason) VALUES (%s, %s)
                   ON DUPLICATE KEY UPDATE reason = VALUES(reason), blocked_at = CURRENT_TIMESTAMP""",
                (guild_id, reason),
            )


async def unblock(guild_id: int) -> bool:
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM content_blocks WHERE guild_id = %s", (guild_id,))
            return cur.rowcount > 0
