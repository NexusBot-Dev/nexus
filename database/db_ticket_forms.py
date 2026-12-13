"""Eigene Ticket-Formulare (systems/ticket_forms.py): ticket_forms + ticket_form_fields.

Felder hängen per Kaskade am Formular, Kategorien verweisen über ticket_categories.form_id darauf
(ON DELETE SET NULL: ohne Formular gilt wieder die Standardfrage). Alle Zugriffe prüfen die guild_id mit,
damit niemand über eine fremde ID an Formulare eines anderen Servers kommt.
"""
import json

from database.query import connection, execute, fetch_value, transaction

_FIELD_COLUMNS = ("type", "label", "description", "placeholder", "required",
                  "min_length", "max_length", "max_values", "options", "file_types")
_JSON_COLUMNS = ("options", "file_types")


def _field_from_row(row: dict) -> dict:
    field = {key: row[key] for key in _FIELD_COLUMNS}
    field["required"] = bool(field["required"])
    for key in _JSON_COLUMNS:
        field[key] = json.loads(field[key]) if field[key] else None
    return field


async def get_forms(guild_id: int) -> list[dict]:
    """Alle Formulare des Servers mit Anzahl der Felder und den Kategorien, die sie nutzen."""
    async with connection() as tx:
        forms = await tx.fetch_all(
            """SELECT f.id, f.name, f.title,
                      (SELECT COUNT(*) FROM ticket_form_fields ff WHERE ff.form_id = f.id) AS field_count
               FROM ticket_forms f WHERE f.guild_id = %s ORDER BY f.id""",
            (guild_id,),
        )
        rows = await tx.fetch_all(
            "SELECT id, form_id FROM ticket_categories WHERE guild_id = %s AND form_id IS NOT NULL ORDER BY id",
            (guild_id,),
        )
    used: dict[int, list[int]] = {}
    for row in rows:
        used.setdefault(row["form_id"], []).append(row["id"])
    return [{**form, "category_ids": used.get(form["id"], [])} for form in forms]


async def count_forms(guild_id: int) -> int:
    return await fetch_value("SELECT COUNT(*) FROM ticket_forms WHERE guild_id = %s", (guild_id,))


async def get_form(form_id: int, guild_id: int) -> dict | None:
    """Formular samt Feldern in Reihenfolge, oder None."""
    async with connection() as tx:
        form = await tx.fetch_one(
            "SELECT id, name, title FROM ticket_forms WHERE id = %s AND guild_id = %s", (form_id, guild_id)
        )
        if form is None:
            return None
        rows = await tx.fetch_all(
            f"SELECT {', '.join(_FIELD_COLUMNS)} FROM ticket_form_fields WHERE form_id = %s ORDER BY position",
            (form_id,),
        )
    form["fields"] = [_field_from_row(row) for row in rows]
    return form


async def get_category_form(category_id: int, guild_id: int) -> dict | None:
    """Formular der Ticket-Kategorie, oder None (dann gilt die Standardfrage)."""
    form_id = await fetch_value(
        "SELECT form_id FROM ticket_categories WHERE id = %s AND guild_id = %s", (category_id, guild_id)
    )
    if form_id is None:   # keine Kategorie oder kein Formular zugewiesen
        return None
    return await get_form(form_id, guild_id)


async def _write_fields(tx, form_id: int, fields: list[dict]) -> None:
    await tx.execute("DELETE FROM ticket_form_fields WHERE form_id = %s", (form_id,))
    await tx.execute_many(
        f"""INSERT INTO ticket_form_fields (form_id, position, {', '.join(_FIELD_COLUMNS)})
            VALUES (%s, %s, {', '.join(['%s'] * len(_FIELD_COLUMNS))})""",
        [
            (form_id, position, *(json.dumps(f[key]) if key in _JSON_COLUMNS and f.get(key) is not None
                                  else f.get(key) for key in _FIELD_COLUMNS))
            for position, f in enumerate(fields)
        ],
    )


async def create_form(guild_id: int, name: str, title: str, fields: list[dict], limit: int) -> int | None:
    """Formular anlegen, wenn der Server noch unter dem Limit ist. Rückgabe: neue ID oder None (Limit erreicht).
    Zählen und Anlegen in einer Transaktion mit Sperre, damit zwei gleichzeitige Anfragen das Limit nicht
    überschreiten."""
    async with transaction() as tx:
        # Sperrt die Formulare des Servers (Index auf guild_id), bis die Transaktion endet
        existing = await tx.fetch_all("SELECT id FROM ticket_forms WHERE guild_id = %s FOR UPDATE", (guild_id,))
        if len(existing) >= limit:
            return None   # nichts geschrieben — das COMMIT gibt nur die Sperre frei
        result = await tx.execute(
            "INSERT INTO ticket_forms (guild_id, name, title) VALUES (%s, %s, %s)", (guild_id, name, title)
        )
        await _write_fields(tx, result.lastrowid, fields)
        return result.lastrowid


async def update_form(form_id: int, guild_id: int, name: str, title: str, fields: list[dict]) -> bool:
    """Name, Titel und alle Felder ersetzen. False, wenn es das Formular (auf diesem Server) nicht gibt."""
    async with transaction() as tx:
        found = await tx.fetch_one(
            "SELECT id FROM ticket_forms WHERE id = %s AND guild_id = %s FOR UPDATE", (form_id, guild_id)
        )
        if found is None:
            return False
        await tx.execute("UPDATE ticket_forms SET name = %s, title = %s WHERE id = %s", (name, title, form_id))
        await _write_fields(tx, form_id, fields)
        return True


async def delete_form(form_id: int, guild_id: int) -> bool:
    """Formular löschen; Felder gehen per Kaskade mit, Kategorien fallen auf die Standardfrage zurück."""
    result = await execute("DELETE FROM ticket_forms WHERE id = %s AND guild_id = %s", (form_id, guild_id))
    return result.rowcount > 0


async def set_category_form(category_id: int, guild_id: int, form_id: int | None) -> bool:
    """Formular einer Kategorie zuweisen (None: Standardfrage). Das Formular muss zum selben Server gehören.
    False, wenn Kategorie oder Formular auf diesem Server nicht existieren."""
    async with connection() as tx:
        if form_id is None:
            result = await tx.execute(
                "UPDATE ticket_categories SET form_id = NULL WHERE id = %s AND guild_id = %s",
                (category_id, guild_id),
            )
        else:
            result = await tx.execute(
                """UPDATE ticket_categories c
                   JOIN ticket_forms f ON f.id = %s AND f.guild_id = c.guild_id
                   SET c.form_id = f.id
                   WHERE c.id = %s AND c.guild_id = %s""",
                (form_id, category_id, guild_id),
            )
        if result.rowcount > 0:
            return True
        # rowcount ist 0 auch dann, wenn der Wert schon so gesetzt war
        row = await tx.fetch_one(
            """SELECT 1 FROM ticket_categories c
               WHERE c.id = %s AND c.guild_id = %s AND c.form_id <=> %s""",
            (category_id, guild_id, form_id),
        )
        return row is not None
