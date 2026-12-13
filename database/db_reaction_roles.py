from database.query import connection, execute, fetch_all, fetch_one

async def create_group(guild_id: int, name: str, mode: str = "toggle") -> int:
    """Erstellt eine neue Reaktionsrollen-Gruppe. Gibt die ID zurück."""
    result = await execute(
        "INSERT INTO reaction_role_groups (guild_id, name, mode) VALUES (%s, %s, %s)",
        (guild_id, name, mode),
    )
    return result.lastrowid

async def get_groups(guild_id: int) -> list[dict]:
    """Gibt alle Gruppen einer Guild zurück."""
    return await fetch_all(
        "SELECT * FROM reaction_role_groups WHERE guild_id = %s",
        (guild_id,)
    )

async def delete_group(group_id: int, guild_id: int) -> bool:
    """Löscht eine Gruppe und alle zugehörigen Reaktionsrollen."""
    async with connection() as tx:
        await tx.execute(
            "DELETE FROM reaction_roles WHERE group_id = %s AND guild_id = %s",
            (group_id, guild_id),
        )
        result = await tx.execute(
            "DELETE FROM reaction_role_groups WHERE id = %s AND guild_id = %s",
            (group_id, guild_id),
        )
        return result.rowcount > 0

async def add_reaction_role(
    guild_id: int,
    channel_id: int,
    message_id: int,
    role_id: int,
    emoji: str,
    mode: str = "toggle",
    group_id: int | None = None,
) -> int:
    """Fügt eine Reaktionsrolle hinzu. Gibt die ID zurück."""
    result = await execute(
        """INSERT INTO reaction_roles
           (guild_id, channel_id, message_id, role_id, emoji, mode, group_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (guild_id, channel_id, message_id, role_id, emoji, mode, group_id),
    )
    return result.lastrowid

async def get_reaction_roles(guild_id: int, message_id: int) -> list[dict]:
    """Gibt alle Reaktionsrollen für eine Nachricht zurück."""
    return await fetch_all(
        "SELECT * FROM reaction_roles WHERE guild_id = %s AND message_id = %s",
        (guild_id, message_id),
    )

async def get_reaction_roles_for_guild(guild_id: int) -> list[dict]:
    """Alle Reaktionsrollen einer Guild in einer Abfrage (statt einer pro Nachricht)."""
    return await fetch_all(
        "SELECT * FROM reaction_roles WHERE guild_id = %s ORDER BY id ASC",
        (guild_id,),
    )

async def delete_reaction_roles_for_message(guild_id: int, message_id: int) -> int:
    """Löscht alle Reaktionsrollen einer Nachricht auf einmal."""
    result = await execute(
        "DELETE FROM reaction_roles WHERE guild_id = %s AND message_id = %s",
        (guild_id, message_id),
    )
    return result.rowcount

async def get_reaction_role(guild_id: int, message_id: int, emoji: str) -> dict | None:
    """Gibt eine einzelne Reaktionsrolle zurück."""
    return await fetch_one(
        """SELECT * FROM reaction_roles
           WHERE guild_id = %s AND message_id = %s AND emoji = %s""",
        (guild_id, message_id, emoji),
    )

async def get_group_roles(guild_id: int, group_id: int) -> list[dict]:
    """Gibt alle Rollen einer Gruppe zurück — für Unique-Modus."""
    return await fetch_all(
        """SELECT * FROM reaction_roles
           WHERE guild_id = %s AND group_id = %s""",
        (guild_id, group_id),
    )

async def delete_reaction_role(role_id: int, guild_id: int) -> bool:
    """Löscht eine einzelne Reaktionsrolle."""
    result = await execute(
        "DELETE FROM reaction_roles WHERE id = %s AND guild_id = %s",
        (role_id, guild_id),
    )
    return result.rowcount > 0

async def update_reaction_role_role(entry_id: int, guild_id: int, role_id: int) -> bool:
    """Tauscht die Rolle eines bestehenden Eintrags aus — Emoji, Modus und Gruppe bleiben."""
    result = await execute(
        "UPDATE reaction_roles SET role_id = %s WHERE id = %s AND guild_id = %s",
        (role_id, entry_id, guild_id),
    )
    return result.rowcount > 0

async def get_message_refs(guild_id: int) -> list[dict]:
    """Alle Metadaten-Einträge einer Guild — auch Panels, an denen (noch) keine Rolle hängt."""
    return await fetch_all(
        "SELECT * FROM reaction_role_messages WHERE guild_id = %s",
        (guild_id,),
    )

async def create_message_ref(
    guild_id: int,
    channel_id: int,
    message_id: int,
    title: str,
    description: str,
    display_mode: str = "reaction",
) -> int:
    """Legt den Metadaten-Eintrag für eine neu erstellte Reaction-Role-Nachricht an."""
    result = await execute(
        """INSERT INTO reaction_role_messages
           (guild_id, channel_id, message_id, title, description, display_mode)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (guild_id, channel_id, message_id, title, description, display_mode),
    )
    return result.lastrowid

async def get_message_ref(guild_id: int, message_id: int) -> dict | None:
    """Gibt Titel/Beschreibung einer Reaction-Role-Nachricht zurück."""
    return await fetch_one(
        "SELECT * FROM reaction_role_messages WHERE guild_id = %s AND message_id = %s",
        (guild_id, message_id),
    )

async def update_message_ref(guild_id: int, message_id: int, title: str, description: str) -> bool:
    """Aktualisiert Titel/Beschreibung einer bestehenden Reaction-Role-Nachricht."""
    result = await execute(
        """UPDATE reaction_role_messages SET title = %s, description = %s
           WHERE guild_id = %s AND message_id = %s""",
        (title, description, guild_id, message_id),
    )
    return result.rowcount > 0

async def delete_message_ref(guild_id: int, message_id: int) -> bool:
    """Löscht den Metadaten-Eintrag einer Reaction-Role-Nachricht."""
    result = await execute(
        "DELETE FROM reaction_role_messages WHERE guild_id = %s AND message_id = %s",
        (guild_id, message_id),
    )
    return result.rowcount > 0

async def move_message_ref(guild_id: int, old_message_id: int, new_channel_id: int, new_message_id: int) -> bool:
    """
    Zieht eine Reaction-Role-Nachricht auf eine neue Discord-Message um (z.B. nach Neu-Posten).
    Aktualisiert sowohl den Metadaten-Eintrag als auch alle zugehörigen Zuordnungen in einem Rutsch.
    """
    async with connection() as tx:
        result = await tx.execute(
            """UPDATE reaction_role_messages SET channel_id = %s, message_id = %s
               WHERE guild_id = %s AND message_id = %s""",
            (new_channel_id, new_message_id, guild_id, old_message_id),
        )
        await tx.execute(
            """UPDATE reaction_roles SET channel_id = %s, message_id = %s
               WHERE guild_id = %s AND message_id = %s""",
            (new_channel_id, new_message_id, guild_id, old_message_id),
        )
        return result.rowcount > 0

async def get_all_reaction_role_messages(guild_id: int) -> list[dict]:
    """
    Gibt alle Nachrichten mit Reaktionsrollen zurück (inkl. Titel/Beschreibung/Display-Modus, falls vorhanden).
    Quelle der Wahrheit ist reaction_roles — auch Nachrichten ohne (oder mit verlorenem)
    Metadaten-Eintrag in reaction_role_messages werden hier zuverlässig gelistet.
    """
    return await fetch_all(
        """SELECT DISTINCT
               rr.channel_id,
               rr.message_id,
               rrm.title,
               rrm.description,
               COALESCE(rrm.display_mode, 'reaction') AS display_mode
           FROM reaction_roles rr
           LEFT JOIN reaction_role_messages rrm
               ON rrm.guild_id = rr.guild_id AND rrm.message_id = rr.message_id
           WHERE rr.guild_id = %s""",
        (guild_id,)
    )

async def get_all_panels(guild_id: int) -> list[dict]:
    """
    Alle Reaction-Role-Panels einer Guild: die mit Rollen (auch ohne Metadaten-Eintrag) und
    die ohne Rollen (frisch angelegt oder alle entfernt) — für Listen, Autocomplete und Dashboard.
    """
    panels = list(await get_all_reaction_role_messages(guild_id))
    known = {p["message_id"] for p in panels}
    panels += [ref for ref in await get_message_refs(guild_id) if ref["message_id"] not in known]
    return panels

async def delete_user(guild_id: int, user_id: int):
    """DSGVO — keine User-spezifischen Daten in Reaktionsrollen."""
    pass  # Reaktionsrollen speichern keine User-Daten