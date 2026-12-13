from database.query import connection, execute, fetch_all, fetch_one, fetch_value, transaction

# ─── Kategorien ──────────────────────────────────────────────────────────────

async def get_categories(guild_id: int) -> list[dict]:
    """Gibt alle Ticket-Kategorien einer Guild zurück, sortiert nach Position."""
    return await fetch_all(
        "SELECT * FROM ticket_categories WHERE guild_id = %s ORDER BY position ASC, id ASC",
        (guild_id,),
    )

async def get_category(category_id: int, guild_id: int) -> dict | None:
    """Gibt eine einzelne Kategorie zurück — guild_id wird zur Sicherheit mitgeprüft,
    damit niemand über eine fremde category_id auf eine andere Guild zugreifen kann."""
    return await fetch_one(
        "SELECT * FROM ticket_categories WHERE id = %s AND guild_id = %s",
        (category_id, guild_id),
    )

async def get_category_count(guild_id: int) -> int:
    """Für den Free/Premium-Limit-Check vor dem Anlegen einer neuen Kategorie."""
    return await fetch_value(
        "SELECT COUNT(*) FROM ticket_categories WHERE guild_id = %s",
        (guild_id,),
    )

async def get_panel_categories(guild_id: int, panel_id: int) -> list[dict]:
    """Kategorien eines Ticket-Panels, sortiert wie get_categories."""
    return await fetch_all(
        """SELECT * FROM ticket_categories WHERE guild_id = %s AND panel_id = %s
           ORDER BY position ASC, id ASC""",
        (guild_id, panel_id),
    )

async def create_category(guild_id: int, name: str, category_channel_id: int, position: int = 0,
                          panel_id: int | None = None) -> int:
    """Legt eine neue Ticket-Kategorie an. Gibt die ID zurück.
    Wird aufgerufen, NACHDEM die Discord-Kategorie bereits erstellt wurde.
    Ohne panel_id kommt sie ins Ticket-Panel, wenn der Server genau eins hat (sonst in keins);
    ein übergebenes Panel muss der Aufrufer vorher auf diesem Server geprüft haben."""
    async with connection() as tx:
        if panel_id is None:
            # HAVING lässt die Zeile weg, wenn es nicht genau ein Panel gibt → None
            panel_id = await tx.fetch_value(
                "SELECT MIN(id) FROM ticket_panels WHERE guild_id = %s HAVING COUNT(*) = 1", (guild_id,)
            )
        result = await tx.execute(
            """INSERT INTO ticket_categories (guild_id, name, category_channel_id, position, panel_id)
               VALUES (%s, %s, %s, %s, %s)""",
            (guild_id, name, category_channel_id, position, panel_id),
        )
        return result.lastrowid

async def rename_category(category_id: int, guild_id: int, new_name: str) -> bool:
    """Ändert nur den Namen in der DB. Das Umbenennen der Discord-Kategorie selbst
    muss separat im Cog passieren (discord.CategoryChannel.edit)."""
    result = await execute(
        "UPDATE ticket_categories SET name = %s WHERE id = %s AND guild_id = %s",
        (new_name, category_id, guild_id),
    )
    return result.rowcount > 0

async def delete_category(category_id: int, guild_id: int) -> bool:
    """Löscht eine Kategorie samt verknüpfter Rollen (CASCADE via FK).
    Offene/pending Tickets werden bereits VOR diesem Call durch
    has_open_tickets_for_category() im Cog blockiert. Geschlossene Tickets,
    die noch auf ihre 24h-Löschfrist warten, blockieren NICHT mehr —
    deren category_id wird durch ON DELETE SET NULL einfach aufgelöst
    (siehe Migration in schema.sql)."""
    result = await execute(
        "DELETE FROM ticket_categories WHERE id = %s AND guild_id = %s",
        (category_id, guild_id),
    )
    return result.rowcount > 0

# ─── Atomarer Ticket-Counter ─────────────────────────────────────────────────

async def get_next_ticket_number(category_id: int) -> int:
    """Erhöht den Counter atomar direkt in der DB und gibt die neue Nummer zurück.
    Race-Condition-sicher bei gleichzeitigen Klicks: LAST_INSERT_ID(expr) merkt sich den
    neuen Wert pro Verbindung und kommt mit der Antwort auf das UPDATE als lastrowid zurück.
    Ein separates SELECT auf ticket_counter könnte dagegen schon die Erhöhung eines
    parallelen Klicks sehen (autocommit) — doppelte Nummern."""
    result = await execute(
        "UPDATE ticket_categories SET ticket_counter = LAST_INSERT_ID(ticket_counter + 1) WHERE id = %s",
        (category_id,),
    )
    if result.rowcount == 0:
        raise LookupError(f"Ticket-Kategorie {category_id} existiert nicht")
    return result.lastrowid

# ─── Rollen-Zuordnung (n:m) ──────────────────────────────────────────────────

async def get_category_roles(category_id: int) -> list[int]:
    """Gibt alle role_ids zurück, die für diese Kategorie berechtigt sind."""
    rows = await fetch_all(
        "SELECT role_id FROM ticket_category_roles WHERE category_id = %s",
        (category_id,),
    )
    return [row["role_id"] for row in rows]

async def get_category_roles_for_guild(guild_id: int) -> dict[int, list[int]]:
    """category_id -> role_ids für alle Kategorien einer Guild in einer Abfrage."""
    rows = await fetch_all(
        """SELECT tcr.category_id, tcr.role_id
           FROM ticket_category_roles tcr
           JOIN ticket_categories tc ON tc.id = tcr.category_id
           WHERE tc.guild_id = %s""",
        (guild_id,),
    )
    result: dict[int, list[int]] = {}
    for row in rows:
        result.setdefault(row["category_id"], []).append(row["role_id"])
    return result

async def set_category_roles(category_id: int, role_ids: list[int]):
    """Ersetzt die komplette Rollen-Zuordnung einer Kategorie durch die übergebene Liste.
    Einfacher und robuster als einzelne add/remove-Calls, da RoleSelect im UI
    ohnehin immer den kompletten neuen Zustand liefert (keine Diff-Logik nötig).
    Löschen + Einfügen in einer Transaktion: Scheitert das Einfügen, bleibt die alte Liste stehen, und ein
    gleichzeitiger Ticket-Klick sieht nie eine halbe oder leere Liste."""
    async with transaction() as tx:
        await tx.execute(
            "DELETE FROM ticket_category_roles WHERE category_id = %s",
            (category_id,),
        )
        await tx.execute_many(
            "INSERT INTO ticket_category_roles (category_id, role_id) VALUES (%s, %s)",
            [(category_id, role_id) for role_id in role_ids],
        )

async def delete_user(guild_id: int, user_id: int):
    """DSGVO — keine User-spezifischen Daten in den Kategorien selbst, nur Guild-Konfiguration."""
    pass
