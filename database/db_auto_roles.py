"""Auto-Rollen: Rollen, die Nexus neuen Mitgliedern (bzw. neuen Bots) beim Beitritt gibt."""
import database.database as db

TARGETS = ("members", "bots")


async def get_role_ids(guild_id: int, target: str) -> list[int]:
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT role_id FROM auto_roles WHERE guild_id = %s AND target = %s ORDER BY role_id ASC",
                (guild_id, target),
            )
            return [row[0] for row in await cur.fetchall()]


async def get_all(guild_id: int) -> dict[str, list[int]]:
    """{"members": [...], "bots": [...]}"""
    result: dict[str, list[int]] = {target: [] for target in TARGETS}
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT target, role_id FROM auto_roles WHERE guild_id = %s ORDER BY role_id ASC",
                (guild_id,),
            )
            for target, role_id in await cur.fetchall():
                result[target].append(role_id)
    return result


async def set_role_ids(guild_id: int, target: str, role_ids: list[int]) -> None:
    """Ersetzt die Rollen für `target` in einer Transaktion."""
    if target not in TARGETS:
        raise ValueError(f"Unbekanntes Ziel: {target}")
    async with db.pool.acquire() as conn:
        await conn.begin()   # Löschen + Einfügen zusammen, sonst sieht ein Beitritt dazwischen eine halbe Liste
        try:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM auto_roles WHERE guild_id = %s AND target = %s", (guild_id, target))
                if role_ids:
                    await cur.executemany(
                        "INSERT INTO auto_roles (guild_id, target, role_id) VALUES (%s, %s, %s)",
                        [(guild_id, target, role_id) for role_id in role_ids],
                    )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise


async def remove_role(guild_id: int, role_id: int) -> None:
    """Rolle wurde in Discord gelöscht: aus beiden Listen entfernen."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM auto_roles WHERE guild_id = %s AND role_id = %s", (guild_id, role_id))
