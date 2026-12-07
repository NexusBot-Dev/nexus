"""Benachrichtigungen bei neuen YouTube-Videos (systems/youtube_uploads.py).

youtube_upload_settings: Einstellungen je YouTube-Eintrag eines Servers (guild_subscriptions). Keine Zeile = alles aus.
youtube_videos_seen:     Videos, die Nexus schon gesehen hat — jedes wird höchstens einmal gemeldet.
monitored_channels.youtube_websub_expires_at: Ablauf des Push-Abos beim Hub (systems/youtube_websub.py).
"""
from datetime import datetime

import aiomysql

import database.database as db

SEEN_KINDS = ("video", "short", "live")

# Gelesene Felder und Standard, wenn es keine Zeile gibt
DEFAULTS = {"videos": False, "shorts": False, "ping": False, "channel_id": None, "message": None}


def _settings(row: dict | None) -> dict:
    if row is None:
        return dict(DEFAULTS)
    return {
        "videos": bool(row["videos"]),
        "shorts": bool(row["shorts"]),
        "ping": bool(row["ping"]),
        "channel_id": row["channel_id"],
        "message": row["message"],
    }


async def get_settings(subscription_id: int) -> dict:
    """Einstellungen eines YouTube-Eintrags (ohne Zeile: alles aus)."""
    rows = await get_settings_for_subscriptions([subscription_id])
    return rows[subscription_id]


async def get_settings_for_subscriptions(subscription_ids: list[int]) -> dict[int, dict]:
    """Einstellungen mehrerer Einträge auf einmal (Dashboard-Liste) — jeder angefragte Eintrag ist enthalten."""
    if not subscription_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(subscription_ids))
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                f"SELECT * FROM youtube_upload_settings WHERE subscription_id IN ({placeholders})",
                tuple(subscription_ids),
            )
            found = {row["subscription_id"]: row for row in await cur.fetchall()}
    return {sub_id: _settings(found.get(sub_id)) for sub_id in subscription_ids}


async def get_enabled_for_channel(monitored_channel_id: int) -> dict[int, dict]:
    """Einträge dieses YouTube-Kanals, bei denen Videos oder Shorts eingeschaltet sind: Abo-ID → Einstellungen."""
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """SELECT s.* FROM youtube_upload_settings s
                   JOIN guild_subscriptions gs ON gs.id = s.subscription_id
                   WHERE gs.monitored_channel_id = %s AND (s.videos = 1 OR s.shorts = 1)""",
                (monitored_channel_id,),
            )
            return {row["subscription_id"]: _settings(row) for row in await cur.fetchall()}


async def save_settings(subscription_id: int, *, videos: bool, shorts: bool, ping: bool,
                        channel_id: int | None, message: str | None) -> None:
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """INSERT INTO youtube_upload_settings (subscription_id, videos, shorts, ping, channel_id, message)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE videos = VALUES(videos), shorts = VALUES(shorts), ping = VALUES(ping),
                                           channel_id = VALUES(channel_id), message = VALUES(message)""",
                (subscription_id, videos, shorts, ping, channel_id, message),
            )


async def set_switches(subscription_id: int, *, videos: bool, shorts: bool, ping: bool) -> None:
    """Nur die drei Schalter (/stream alerts) — Zielkanal und Nachricht bleiben, wie sie im Dashboard gesetzt sind."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """INSERT INTO youtube_upload_settings (subscription_id, videos, shorts, ping)
                   VALUES (%s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE videos = VALUES(videos), shorts = VALUES(shorts), ping = VALUES(ping)""",
                (subscription_id, videos, shorts, ping),
            )


# ─── Gesehene Videos ─────────────────────────────────────────────────────────

async def has_history(monitored_channel_id: int) -> bool:
    """Hat Nexus bei diesem Kanal schon Videos gesehen? Ohne Vorgeschichte (neuer Kanal, erster Lauf nach dem
    Update) werden die aktuellen Videos nur gemerkt, nicht gemeldet."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM youtube_videos_seen WHERE monitored_channel_id = %s LIMIT 1", (monitored_channel_id,),
            )
            return await cur.fetchone() is not None


async def unseen(monitored_channel_id: int, video_ids: list[str]) -> list[str]:
    """Die Video-IDs, die Nexus bei diesem Kanal noch nicht gesehen hat — in der übergebenen Reihenfolge."""
    if not video_ids:
        return []
    placeholders = ", ".join(["%s"] * len(video_ids))
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT video_id FROM youtube_videos_seen WHERE monitored_channel_id = %s AND video_id IN ({placeholders})",
                (monitored_channel_id, *video_ids),
            )
            seen = {row[0] for row in await cur.fetchall()}
    return [video_id for video_id in video_ids if video_id not in seen]


async def seen_kind(monitored_channel_id: int, video_id: str) -> str | None:
    """Art eines schon gesehenen Videos ("video", "short", "live") — None, wenn noch nicht gesehen."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT kind FROM youtube_videos_seen WHERE monitored_channel_id = %s AND video_id = %s",
                (monitored_channel_id, video_id),
            )
            row = await cur.fetchone()
            return row[0] if row else None


async def mark_seen(monitored_channel_id: int, videos: list[tuple[str, str]]) -> None:
    """videos: (Video-ID, Art). Schon gesehene bleiben unverändert."""
    if not videos:
        return
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.executemany(
                "INSERT IGNORE INTO youtube_videos_seen (monitored_channel_id, video_id, kind) VALUES (%s, %s, %s)",
                [(monitored_channel_id, video_id, kind) for video_id, kind in videos],
            )


async def cleanup(days: int = 30) -> int:
    """Einträge älter als `days` löschen. Je Kanal bleiben die zuletzt gesehenen stehen — sonst hätte ein Kanal, der
    lange nichts hochlädt, keine Vorgeschichte mehr und sein nächstes Video würde nur gemerkt statt gemeldet."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """DELETE s FROM youtube_videos_seen s
                   JOIN (SELECT monitored_channel_id, MAX(seen_at) AS newest
                         FROM youtube_videos_seen GROUP BY monitored_channel_id) n
                     ON n.monitored_channel_id = s.monitored_channel_id
                   WHERE s.seen_at < NOW() - INTERVAL %s DAY AND s.seen_at < n.newest""",
                (days,),
            )
            return cur.rowcount


# ─── Push-Abos (WebSub) ──────────────────────────────────────────────────────

async def set_websub_expires(monitored_channel_id: int, expires_at: datetime | None) -> None:
    """Ablauf des Push-Abos (UTC, ohne Zeitzone) — gesetzt, wenn der Hub das Abo bestätigt."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE monitored_channels SET youtube_websub_expires_at = %s WHERE id = %s",
                (expires_at, monitored_channel_id),
            )


async def get_websub_channels() -> list[dict]:
    """Alle YouTube-Kanäle mit dem Ablauf ihres Push-Abos (None = keins bestätigt)."""
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """SELECT id, platform_channel_id, streamer_name, youtube_websub_expires_at
                   FROM monitored_channels WHERE platform = 'youtube' ORDER BY id"""
            )
            return await cur.fetchall()
