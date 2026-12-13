import aiomysql
import secrets
from database.query import execute, fetch_all, fetch_one, fetch_value
from datetime import datetime
from typing import Literal

_RANDOM = secrets.SystemRandom()

async def create_giveaway(guild_id: int, message_id: int, prize: str, end_time: datetime, host_id: int, channel_id: int, winners_count: int = 1) -> int:
    result = await execute(
        """INSERT INTO giveaways (guild_id, message_id, prize, end_time, host_id, channel_id, winners_count)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (guild_id, message_id, prize, end_time, host_id, channel_id, winners_count),
    )
    return result.lastrowid

async def get_giveaway(guild_id: int, message_id: int) -> dict | None:
    return await fetch_one(
        """SELECT * FROM giveaways WHERE guild_id = %s AND message_id = %s""",
        (guild_id, message_id),
    )

async def get_active_giveaways(guild_id: int) -> list[dict]:
    return await fetch_all(
        "SELECT * FROM giveaways WHERE guild_id = %s AND status = 'running'",
        (guild_id,),
    )

async def get_due_giveaways() -> list[dict]:
    return await fetch_all(
        "SELECT * FROM giveaways WHERE status = 'running' and end_time <= UTC_TIMESTAMP()",
    )

async def update_giveaway(
        guild_id: int,
        message_id: int,
        prize: str | None = None,
        end_time: datetime | None = None,
        winners_count: int | None = None,
    ) -> bool:
    result = await execute(
        """UPDATE giveaways SET prize = COALESCE(%s, prize), end_time = COALESCE(%s, end_time), winners_count = COALESCE(%s, winners_count)
           WHERE guild_id = %s AND message_id = %s AND status = 'running'""",
        (prize, end_time, winners_count, guild_id, message_id),
    )
    return result.rowcount > 0

async def end_giveaway(guild_id: int, message_id: int, status: Literal["ended", "cancelled"]) -> bool:
    result = await execute(
        """UPDATE giveaways SET status = %s WHERE guild_id = %s AND message_id = %s AND status = 'running'""",
        (status, guild_id, message_id),
    )
    return result.rowcount > 0

async def add_participant(giveaway_id: int, user_id: int) -> bool:
    """Trägt einen User als Teilnehmer ein. False, falls er schon dabei ist."""
    try:
        await execute(
            """INSERT INTO giveaway_entries (giveaway_id, user_id) VALUES (%s, %s)""",
            (giveaway_id, user_id),
        )
    except aiomysql.IntegrityError:
        return False
    return True

async def get_participant_count(giveaway_id: int) -> int:
    return await fetch_value(
        """SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id = %s""",
        (giveaway_id,),
    )

async def draw_winners(giveaway_id: int, winners_count: int) -> list[dict]:
    entries = await fetch_all(
        "SELECT * FROM giveaway_entries WHERE giveaway_id = %s",
        (giveaway_id,),
    )
    # Kryptografischer Zufall: random (Mersenne Twister) ließe sich aus genug beobachteten Ziehungen vorhersagen
    return _RANDOM.sample(entries, min(winners_count, len(entries)))

async def delete_user(guild_id: int, user_id: int) -> int:
    result = await execute(
        """DELETE ge FROM giveaway_entries ge
           INNER JOIN giveaways g ON g.id = ge.giveaway_id
           WHERE g.guild_id = %s AND ge.user_id = %s""",
        (guild_id, user_id),
    )
    return result.rowcount

async def get_giveaway_by_id(guild_id: int, giveaway_id: int) -> dict | None:
    return await fetch_one(
        "SELECT * FROM giveaways WHERE guild_id = %s AND id = %s",
        (guild_id, giveaway_id),
    )

async def get_giveaways_overview(guild_id: int, running: bool, limit: int = 25) -> list[dict]:
    """Giveaways inkl. Teilnehmerzahl für das Dashboard (eine Query statt N+1).

    running=True: laufende, nächstes Ende zuerst.
    running=False: beendete/abgebrochene, neueste zuerst.
    """
    status_clause = "g.status = 'running'" if running else "g.status <> 'running'"
    order = "ASC" if running else "DESC"
    return await fetch_all(
        f"""SELECT g.*, COUNT(ge.user_id) AS participant_count
            FROM giveaways g
            LEFT JOIN giveaway_entries ge ON ge.giveaway_id = g.id
            WHERE g.guild_id = %s AND {status_clause}
            GROUP BY g.id
            ORDER BY g.end_time {order}
            LIMIT %s""",
        (guild_id, limit),
    )

async def count_entries_by_user(guild_id: int) -> dict[int, int]:
    """Anzahl der Giveaway-Teilnahmen je User auf dem Server."""
    rows = await fetch_all(
        """SELECT ge.user_id, COUNT(*) AS entries FROM giveaway_entries ge
           INNER JOIN giveaways g ON g.id = ge.giveaway_id
           WHERE g.guild_id = %s GROUP BY ge.user_id""",
        (guild_id,),
    )
    return {row["user_id"]: row["entries"] for row in rows}
