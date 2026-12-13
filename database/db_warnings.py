from database.query import connection, execute, fetch_all, fetch_one


async def add_warning(guild_id: int, user_id: int, moderator_id: int, reason: str) -> int:
    async with connection() as tx:
        await tx.execute(
            "INSERT INTO warnings (guild_id, user_id, moderator_id, reason) VALUES (%s, %s, %s, %s)",
            (guild_id, user_id, moderator_id, reason),
        )
        return await tx.fetch_value(
            "SELECT COUNT(*) FROM warnings WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )


async def get_warnings(guild_id: int, user_id: int) -> list[dict]:
    return await fetch_all(
        "SELECT id, moderator_id, reason, created_at FROM warnings WHERE guild_id = %s AND user_id = %s ORDER BY created_at DESC",
        (guild_id, user_id),
    )


async def remove_warning(warning_id: int, guild_id: int, user_id: int | None = None) -> bool:
    """Löscht eine Verwarnung. Mit user_id nur, wenn sie auch diesem User gehört."""
    query = "DELETE FROM warnings WHERE id = %s AND guild_id = %s"
    params: list = [warning_id, guild_id]
    if user_id is not None:
        query += " AND user_id = %s"
        params.append(user_id)
    return (await execute(query, params)).rowcount > 0


async def clear_warnings(guild_id: int, user_id: int) -> int:
    result = await execute(
        "DELETE FROM warnings WHERE guild_id = %s AND user_id = %s",
        (guild_id, user_id),
    )
    return result.rowcount


GUILD_WARNINGS_LIMIT = 1000


async def get_guild_warnings(guild_id: int) -> list[dict]:
    """Alle Verwarnungen eines Servers, neueste zuerst — höchstens GUILD_WARNINGS_LIMIT Einträge."""
    return await fetch_all(
        "SELECT id, user_id, moderator_id, reason, created_at FROM warnings "
        "WHERE guild_id = %s ORDER BY created_at DESC, id DESC LIMIT %s",
        (guild_id, GUILD_WARNINGS_LIMIT),
    )


async def get_warning(guild_id: int, warning_id: int) -> dict | None:
    """Eine Verwarnung dieses Servers (oder None)."""
    return await fetch_one(
        "SELECT id, user_id, moderator_id, reason, created_at FROM warnings WHERE id = %s AND guild_id = %s",
        (warning_id, guild_id),
    )


async def count_by_user(guild_id: int) -> dict[int, int]:
    """Anzahl der Verwarnungen je User auf dem Server."""
    rows = await fetch_all(
        "SELECT user_id, COUNT(*) AS count FROM warnings WHERE guild_id = %s GROUP BY user_id", (guild_id,)
    )
    return {row["user_id"]: row["count"] for row in rows}
