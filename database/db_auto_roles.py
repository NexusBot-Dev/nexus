"""Auto-Rollen: Rollen, die Nexus neuen Mitgliedern (bzw. neuen Bots) beim Beitritt gibt."""
from database.query import execute, fetch_all, transaction

TARGETS = ("members", "bots")


async def get_role_ids(guild_id: int, target: str) -> list[int]:
    rows = await fetch_all(
        "SELECT role_id FROM auto_roles WHERE guild_id = %s AND target = %s ORDER BY role_id ASC",
        (guild_id, target),
    )
    return [row["role_id"] for row in rows]


async def get_all(guild_id: int) -> dict[str, list[int]]:
    """{"members": [...], "bots": [...]}"""
    result: dict[str, list[int]] = {target: [] for target in TARGETS}
    rows = await fetch_all(
        "SELECT target, role_id FROM auto_roles WHERE guild_id = %s ORDER BY role_id ASC",
        (guild_id,),
    )
    for row in rows:
        result[row["target"]].append(row["role_id"])
    return result


async def set_role_ids(guild_id: int, target: str, role_ids: list[int]) -> None:
    """Ersetzt die Rollen für `target` in einer Transaktion."""
    if target not in TARGETS:
        raise ValueError(f"Unbekanntes Ziel: {target}")
    # Löschen + Einfügen zusammen, sonst sieht ein Beitritt dazwischen eine halbe Liste
    async with transaction() as tx:
        await tx.execute("DELETE FROM auto_roles WHERE guild_id = %s AND target = %s", (guild_id, target))
        await tx.execute_many(
            "INSERT INTO auto_roles (guild_id, target, role_id) VALUES (%s, %s, %s)",
            [(guild_id, target, role_id) for role_id in role_ids],
        )


async def remove_role(guild_id: int, role_id: int) -> None:
    """Rolle wurde in Discord gelöscht: aus beiden Listen entfernen."""
    await execute("DELETE FROM auto_roles WHERE guild_id = %s AND role_id = %s", (guild_id, role_id))
