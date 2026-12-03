"""Votes auf top.gg (integrations/webhook.py → /webhooks/topgg). Das Dashboard liest daraus, ob der eingeloggte
User gerade gevotet hat, und zeigt dann „Danke“ statt der Bitte. Gespeichert wird nur die Discord-ID und bis wann
der Vote gilt (top.gg: 12 Stunden) — abgelaufene Einträge werden bei jedem neuen Vote gelöscht."""
from datetime import datetime

import database.database as db


async def record_vote(user_id: int, expires_at: datetime) -> None:
    """expires_at in UTC (naiv), wie UTC_TIMESTAMP() in MariaDB."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM topgg_votes WHERE expires_at < UTC_TIMESTAMP()")
            await cur.execute(
                """INSERT INTO topgg_votes (user_id, expires_at) VALUES (%s, %s)
                   ON DUPLICATE KEY UPDATE expires_at = VALUES(expires_at)""",
                (user_id, expires_at),
            )
