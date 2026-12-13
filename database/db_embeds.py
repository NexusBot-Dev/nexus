from database.query import connection, execute, fetch_all, fetch_one, fetch_value
from database import db_limits
from systems.premium import is_premium

async def get_embed_count(guild_id: int) -> int:
    return await fetch_value(
        "SELECT COUNT(*) FROM saved_embeds WHERE guild_id = %s",
        (guild_id,)
    )

async def can_save_embed(guild_id: int) -> bool:
    """Prüft ob die Guild noch Embeds speichern kann."""
    count   = await get_embed_count(guild_id)
    premium = await is_premium(guild_id)
    limit   = await db_limits.get_limit(guild_id, "saved_embeds", premium)
    return count < limit

def active_embed_ids(embeds: list[dict], limit: int) -> set[int]:
    """FIFO: Die ältesten `limit` Embeds (created_at, id) einer Guild sind aktiv, der Rest ist inaktiv.
    Wird zur Laufzeit berechnet (kein gespeicherter Status): Beim Löschen rücken Embeds automatisch nach.
    Reihenfolge muss mit is_embed_active() übereinstimmen."""
    ordered = sorted(embeds, key=lambda e: (e["created_at"], e["id"]))
    return {e["id"] for e in ordered[:max(limit, 0)]}

async def is_embed_active(embed_id: int, guild_id: int, limit: int) -> bool:
    """Einzelprüfung zu active_embed_ids(), ohne alle Embeds zu laden (z.B. für den Scheduler)."""
    rows = await fetch_all(
        """SELECT id FROM saved_embeds
           WHERE guild_id = %s
           ORDER BY created_at ASC, id ASC
           LIMIT %s""",
        (guild_id, max(limit, 0)),
    )
    return embed_id in {row["id"] for row in rows}

async def save_embed(
    guild_id: int,
    name: str,
    title: str,
    description: str,
    color: int | None = None,
    channel_id: int | None = None,
    scheduled_at=None,
) -> int:
    """Speichert einen Embed. Gibt die ID zurück."""
    result = await execute(
        """INSERT INTO saved_embeds
           (guild_id, name, title, description, color, channel_id, scheduled_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (guild_id, name, title, description, color, channel_id, scheduled_at),
    )
    return result.lastrowid

async def get_embeds(guild_id: int) -> list[dict]:
    """Gibt alle gespeicherten Embeds einer Guild zurück."""
    return await fetch_all(
        "SELECT * FROM saved_embeds WHERE guild_id = %s ORDER BY created_at DESC",
        (guild_id,)
    )

async def get_embed_summaries(guild_id: int) -> list[dict]:
    """Leichtgewichtige Embed-Liste für /embed_list und Autocomplete (Beschreibung auf 80 Zeichen gekürzt).
    Sortiert FIFO (älteste zuerst) — dieselbe Reihenfolge wie active_embed_ids()."""
    return await fetch_all(
        """SELECT id, name, title, LEFT(description, 80) AS description, scheduled_at, created_at
           FROM saved_embeds WHERE guild_id = %s
           ORDER BY created_at ASC, id ASC""",
        (guild_id,)
    )

async def get_embed(embed_id: int, guild_id: int) -> dict | None:
    """Gibt einen einzelnen Embed zurück."""
    return await fetch_one(
        "SELECT * FROM saved_embeds WHERE id = %s AND guild_id = %s",
        (embed_id, guild_id)
    )

async def delete_embed(embed_id: int, guild_id: int) -> bool:
    """Löscht einen gespeicherten Embed."""
    result = await execute(
        "DELETE FROM saved_embeds WHERE id = %s AND guild_id = %s",
        (embed_id, guild_id)
    )
    return result.rowcount > 0

async def get_scheduled_embeds() -> list[dict]:
    """Gibt alle Embeds zurück die gepostet werden sollen."""
    return await fetch_all(
        """SELECT * FROM saved_embeds
           WHERE scheduled_at IS NOT NULL
           AND scheduled_at <= NOW()
           AND channel_id IS NOT NULL"""
    )

async def set_schedule(embed_id: int, guild_id: int, scheduled_at) -> bool:
    result = await execute(
        "UPDATE saved_embeds SET scheduled_at = %s WHERE id = %s AND guild_id = %s",
        (scheduled_at, embed_id, guild_id),
    )
    return result.rowcount > 0

async def clear_scheduled(embed_id: int):
    """Löscht den scheduled_at nach dem Posten."""

    await execute(
        """
        UPDATE saved_embeds
        SET scheduled_at = NULL,
            name = REPLACE(name, 'Scheduled: ', '')
        WHERE id = %s
        """,
        (embed_id,)
    )

async def update_embed(
    embed_id: int,
    guild_id: int,
    title: str,
    description: str,
    channel_id: int | None,
    name: str | None = None,
) -> bool:
    """Aktualisiert einen Embed. `name` bleibt unverändert, wenn None (z.B. beim Dashboard).
    Gibt False zurück, wenn der Embed nicht (mehr) existiert."""
    async with connection() as tx:
        if name is None:
            result = await tx.execute(
                """UPDATE saved_embeds SET title = %s, description = %s, channel_id = %s
                   WHERE id = %s AND guild_id = %s""",
                (title, description, channel_id, embed_id, guild_id),
            )
        else:
            result = await tx.execute(
                """UPDATE saved_embeds SET name = %s, title = %s, description = %s, channel_id = %s
                   WHERE id = %s AND guild_id = %s""",
                (name, title, description, channel_id, embed_id, guild_id),
            )
        if result.rowcount > 0:
            return True

        # rowcount zählt nur *geänderte* Zeilen: Speichern ohne Änderung liefert 0, obwohl der Embed existiert.
        row = await tx.fetch_one(
            "SELECT 1 FROM saved_embeds WHERE id = %s AND guild_id = %s",
            (embed_id, guild_id),
        )
        return row is not None

# ─── Gepostete Nachrichten (embed_posts) ─────────────────────────────────────

MAX_TRACKED_POSTS = 25   # pro Embed; ältere Einträge werden beim Hinzufügen verworfen

async def add_post(embed_id: int, guild_id: int, channel_id: int, message_id: int) -> None:
    """Merkt sich eine gepostete Nachricht, damit spätere Bearbeitungen sie aktualisieren können."""
    async with connection() as tx:
        await tx.execute(
            """INSERT INTO embed_posts (embed_id, guild_id, channel_id, message_id)
               VALUES (%s, %s, %s, %s)""",
            (embed_id, guild_id, channel_id, message_id),
        )
        # Nur die neuesten MAX_TRACKED_POSTS behalten
        rows = await tx.fetch_all(
            "SELECT id FROM embed_posts WHERE embed_id = %s ORDER BY id DESC",
            (embed_id,),
        )
        stale = [row["id"] for row in rows][MAX_TRACKED_POSTS:]
        if stale:
            marks = ", ".join(["%s"] * len(stale))
            await tx.execute(f"DELETE FROM embed_posts WHERE id IN ({marks})", stale)

async def get_posts(embed_id: int, guild_id: int) -> list[dict]:
    """Alle gemerkten Nachrichten eines Embeds, neueste zuerst."""
    return await fetch_all(
        """SELECT id, channel_id, message_id FROM embed_posts
           WHERE embed_id = %s AND guild_id = %s ORDER BY id DESC""",
        (embed_id, guild_id),
    )

async def delete_posts(post_ids: list[int]) -> None:
    """Entfernt Einträge zu Nachrichten, die es nicht mehr gibt."""
    if not post_ids:
        return
    marks = ", ".join(["%s"] * len(post_ids))
    await execute(f"DELETE FROM embed_posts WHERE id IN ({marks})", list(post_ids))
