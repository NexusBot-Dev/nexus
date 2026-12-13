"""Ticket-Panels (systems/ticket_panel.py): ticket_panels, Kategorien verweisen über ticket_categories.panel_id.

Jede Kategorie gehört zu höchstens einem Panel (ON DELETE SET NULL: ohne Panel erscheint sie nirgends).
Regel „ein Panel = alles“: Gibt es genau ein Panel, gehören alle Kategorien dazu. Neue Kategorien landen dort
(db_ticket_categories.create_category), und nach dem Anlegen oder Löschen eines Panels wandern Kategorien ohne
Panel ins einzige Panel. Alle Zugriffe prüfen die guild_id mit, damit niemand über eine fremde ID an Panels
eines anderen Servers kommt.
"""
from database.query import connection, execute, fetch_one, fetch_value, transaction

PANEL_MODES = ("buttons", "dropdown")
NAME_MAX = 100
TITLE_MAX = 256
DESCRIPTION_MAX = 1000

_COLUMNS = "id, name, channel_id, message_id, title, description, mode"
_UPDATABLE = frozenset({"name", "title", "description", "mode", "channel_id", "message_id"})


def check_fields(**fields) -> None:
    """Grenzen der Spalten prüfen (ValueError). Die Oberflächen prüfen vorher selbst und melden verständlich."""
    unknown = fields.keys() - _UPDATABLE
    if unknown:
        raise ValueError(f"Unbekannte Panel-Spalte(n): {', '.join(sorted(unknown))}")
    for key, limit in (("name", NAME_MAX), ("title", TITLE_MAX)):
        if key in fields and not (isinstance(fields[key], str) and 0 < len(fields[key]) <= limit):
            raise ValueError(f"{key} muss 1 bis {limit} Zeichen lang sein")
    if "description" in fields and not (isinstance(fields["description"], str)
                                        and len(fields["description"]) <= DESCRIPTION_MAX):
        raise ValueError(f"description darf höchstens {DESCRIPTION_MAX} Zeichen lang sein")
    if "mode" in fields and fields["mode"] not in PANEL_MODES:
        raise ValueError(f"mode muss einer dieser Werte sein: {PANEL_MODES}")


async def get_panels(guild_id: int) -> list[dict]:
    """Alle Panels des Servers (nach Anlegen sortiert) mit den IDs ihrer Kategorien."""
    async with connection() as tx:
        panels = await tx.fetch_all(
            f"SELECT {_COLUMNS} FROM ticket_panels WHERE guild_id = %s ORDER BY id", (guild_id,)
        )
        rows = await tx.fetch_all(
            """SELECT id, panel_id FROM ticket_categories
               WHERE guild_id = %s AND panel_id IS NOT NULL ORDER BY position, id""",
            (guild_id,),
        )
    used: dict[int, list[int]] = {}
    for row in rows:
        used.setdefault(row["panel_id"], []).append(row["id"])
    return [{**panel, "category_ids": used.get(panel["id"], [])} for panel in panels]


async def get_panel(panel_id: int, guild_id: int) -> dict | None:
    return await fetch_one(
        f"SELECT {_COLUMNS} FROM ticket_panels WHERE id = %s AND guild_id = %s", (panel_id, guild_id)
    )


async def get_panel_by_message(guild_id: int, message_id: int) -> dict | None:
    """Das Panel, das gerade diese Nachricht als gepostetes Panel gespeichert hat."""
    return await fetch_one(
        f"SELECT {_COLUMNS} FROM ticket_panels WHERE guild_id = %s AND message_id = %s",
        (guild_id, message_id),
    )


async def count_panels(guild_id: int) -> int:
    return await fetch_value("SELECT COUNT(*) FROM ticket_panels WHERE guild_id = %s", (guild_id,))


async def _adopt_orphans(tx, guild_id: int) -> None:
    """Regel „ein Panel = alles“: Bei genau einem Panel kommen Kategorien ohne Panel dorthin."""
    rows = await tx.fetch_all("SELECT id FROM ticket_panels WHERE guild_id = %s", (guild_id,))
    if len(rows) == 1:
        await tx.execute(
            "UPDATE ticket_categories SET panel_id = %s WHERE guild_id = %s AND panel_id IS NULL",
            (rows[0]["id"], guild_id),
        )


async def create_panel(guild_id: int, name: str, title: str, description: str, mode: str, limit: int,
                       channel_id: int | None = None, message_id: int | None = None) -> int | None:
    """Panel anlegen, wenn der Server noch unter dem Limit ist. Rückgabe: neue ID oder None (Limit erreicht).
    Zählen und Anlegen in einer Transaktion mit Sperre, damit zwei gleichzeitige Anfragen das Limit nicht
    überschreiten."""
    check_fields(name=name, title=title, description=description, mode=mode)
    async with transaction() as tx:
        # Sperrt die Panels des Servers (Index auf guild_id), bis die Transaktion endet
        existing = await tx.fetch_all("SELECT id FROM ticket_panels WHERE guild_id = %s FOR UPDATE", (guild_id,))
        if len(existing) >= limit:
            return None   # nichts geschrieben — das COMMIT gibt nur die Sperre frei
        result = await tx.execute(
            """INSERT INTO ticket_panels (guild_id, name, title, description, mode, channel_id, message_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (guild_id, name, title, description, mode, channel_id, message_id),
        )
        await _adopt_orphans(tx, guild_id)
        return result.lastrowid


async def update_panel(panel_id: int, guild_id: int, **fields) -> bool:
    """Einzelne Spalten ändern. False, wenn es das Panel (auf diesem Server) nicht gibt."""
    check_fields(**fields)
    if not fields:
        return await get_panel(panel_id, guild_id) is not None
    columns = ", ".join(f"`{key}` = %s" for key in fields)
    result = await execute(
        f"UPDATE ticket_panels SET {columns} WHERE id = %s AND guild_id = %s",
        (*fields.values(), panel_id, guild_id),
    )
    if result.rowcount:
        return True
    # rowcount 0 heißt auch „Werte unverändert“, daher nachsehen
    return await get_panel(panel_id, guild_id) is not None


async def delete_panel(panel_id: int, guild_id: int) -> dict | None:
    """Panel löschen und die gelöschte Zeile zurückgeben (für das Aufräumen der Nachricht), sonst None.
    Seine Kategorien sind danach ohne Panel, außer es bleibt genau ein Panel übrig."""
    async with transaction() as tx:
        panel = await tx.fetch_one(
            f"SELECT {_COLUMNS} FROM ticket_panels WHERE id = %s AND guild_id = %s FOR UPDATE",
            (panel_id, guild_id),
        )
        if panel is None:
            return None
        await tx.execute("DELETE FROM ticket_panels WHERE id = %s", (panel_id,))
        await _adopt_orphans(tx, guild_id)
        return panel


async def set_category_panel(category_id: int, guild_id: int, panel_id: int | None) -> tuple[bool, int | None]:
    """Kategorie einem Panel zuordnen (None: keinem). Das Panel muss der Aufrufer vorher auf diesem Server
    geprüft haben. Rückgabe: (Kategorie gefunden, bisheriges Panel)."""
    async with connection() as tx:
        row = await tx.fetch_one(
            "SELECT panel_id FROM ticket_categories WHERE id = %s AND guild_id = %s", (category_id, guild_id)
        )
        if row is None:
            return False, None
        await tx.execute(
            "UPDATE ticket_categories SET panel_id = %s WHERE id = %s AND guild_id = %s",
            (panel_id, category_id, guild_id),
        )
        return True, row["panel_id"]
