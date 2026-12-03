"""Stand laufender Streams (live_streams): Titel, Kategorie und Bilder, aus denen das Live-Embed gebaut wird.

Eine Zeile pro überwachtem Kanal, solange er live ist — beim Start geschrieben, bei Stream-Ende gelöscht.
Nur öffentliche Daten des Streams und sprachneutral: Die Sprache des Servers kommt erst beim Bauen dazu
(systems/live_embed.py).
"""
import aiomysql

import database.database as db

# Spaltenlängen in live_streams
TEXT_LENGTH = 255
URL_LENGTH = 500


def _text(value) -> str | None:
    return str(value)[:TEXT_LENGTH] if value else None


def _url(value) -> str | None:
    """Abgeschnittene URLs wären kaputt — zu lange lieber gar nicht speichern."""
    return value if isinstance(value, str) and value and len(value) <= URL_LENGTH else None


async def save(monitored_channel_id: int, stream: dict) -> None:
    """Neuer Stream: ersetzt einen alten Stand komplett (auch ein Vorschaubild-Anhang gehört zum alten Stream)."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """REPLACE INTO live_streams
                   (monitored_channel_id, url, title, category_id, category_name, mature, avatar_url, image_url)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (monitored_channel_id, stream["url"], _text(stream.get("title")),
                 _text(stream.get("category_id")), _text(stream.get("category_name")), bool(stream.get("mature")),
                 _url(stream.get("avatar_url")), _url(stream.get("image_url"))),
            )


async def get(monitored_channel_id: int) -> dict | None:
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """SELECT url, title, category_id, category_name, mature, avatar_url, image_url, image_attached, started_at
                   FROM live_streams WHERE monitored_channel_id = %s""",
                (monitored_channel_id,),
            )
            return await cur.fetchone()


async def update_metadata(monitored_channel_id: int, title, category_id, category_name, mature: bool | None = None) -> bool:
    """Titel/Kategorie während des Streams geändert (Twitch channel.update, Kick livestream.metadata.updated).
    mature None: die Plattform liefert die Angabe nicht (Twitch) — gespeicherten Wert behalten.
    True, wenn sich etwas geändert hat; False, wenn alles gleich war oder der Stream nicht (mehr) läuft."""
    title, category_id, category_name = _text(title), _text(category_id), _text(category_name)
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """UPDATE live_streams SET title = %s, category_id = %s, category_name = %s, mature = COALESCE(%s, mature)
                   WHERE monitored_channel_id = %s
                     AND NOT (title <=> %s AND category_id <=> %s AND category_name <=> %s AND mature <=> COALESCE(%s, mature))""",
                (title, category_id, category_name, mature, monitored_channel_id,
                 title, category_id, category_name, mature),
            )
            return cur.rowcount > 0


async def set_image_attached(monitored_channel_id: int) -> bool:
    """Kick: Das Vorschaubild hängt jetzt als Anhang an den Live-Nachrichten. False, wenn der Stream schon vorbei ist."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE live_streams SET image_attached = 1 WHERE monitored_channel_id = %s",
                (monitored_channel_id,),
            )
            return cur.rowcount > 0


async def delete_if_ended(monitored_channel_id: int) -> None:
    """Stream ist beendet (claim_stream_end hat live = 0 gesetzt). Ist er inzwischen schon wieder live, gehört der
    Stand zum neuen Stream — der Start setzt live = 1, bevor er seinen Stand schreibt."""
    async with db.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """DELETE ls FROM live_streams ls
                   JOIN monitored_channels mc ON mc.id = ls.monitored_channel_id
                   WHERE ls.monitored_channel_id = %s AND mc.live = 0""",
                (monitored_channel_id,),
            )
