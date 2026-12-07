"""Eigene Ticket-Formulare: Fragen, die beim Öffnen eines Tickets im Modal gestellt werden.

Ein Formular (ticket_forms) gehört zu einem Server und kann mehreren Ticket-Kategorien zugewiesen werden
(ticket_categories.form_id). Ohne Formular gilt die Standardfrage „Beschreibe dein Anliegen“.
Bearbeitet werden Formulare nur im Dashboard (dashboard/tickets.py); hier stehen die Prüfung der Eingaben,
der Aufbau des Modals und die Darstellung der Antworten im Ticket.

Die Antworten werden nicht gespeichert: Sie landen nur als Nachricht im Ticket-Kanal. Hochgeladene Dateien liest
Nexus dafür in den Arbeitsspeicher (Attachment.to_file) und lädt sie in den Kanal hoch, nichts davon auf die Platte.
Damit der Arbeitsspeicher begrenzt bleibt, geht das paketweise (laden, senden, freigeben) und für höchstens
FILE_TRANSFERS Tickets gleichzeitig (post_files).
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

import discord

from emojis import NexusEmojis

log = logging.getLogger(__name__)

# Feldtypen → Discord-Baustein im Modal (alles in einem ui.Label, außer "text" = reiner Hinweistext)
FIELD_TYPES = ("short", "paragraph", "select", "radio", "checkboxes", "checkbox", "user", "role", "channel", "file", "text")
TEXT_TYPES = ("short", "paragraph")
OPTION_TYPES = ("select", "radio", "checkboxes")
ENTITY_TYPES = ("user", "role", "channel")

MAX_FIELDS = 5               # Discord: höchstens 5 Elemente pro Modal
MAX_NAME = 100               # Name im Dashboard
MAX_TITLE = 45               # Modal-Titel
MAX_LABEL = 45               # Frage (Label)
MAX_DESCRIPTION = 100        # Hilfetext unter der Frage
MAX_TEXT = 1000              # Hinweistext (Typ "text")
MAX_PLACEHOLDER = 100
MAX_OPTION_LABEL = 100
MAX_OPTION_DESCRIPTION = 100
MAX_ANSWER_LENGTH = 1024     # passt in ein Embed-Feld
DEFAULT_MAX_LENGTH = {"short": 100, "paragraph": 1000}
OPTION_COUNT = {"select": (1, 25), "radio": (2, 10), "checkboxes": (1, 10)}
MAX_VALUES = {"select": 25, "checkboxes": 10, "user": 25, "role": 25, "channel": 25, "file": 10}
MAX_FILES_TOTAL = 10         # Dateien pro Formular, über alle Datei-Felder zusammen
# Discord: file_types im Datei-Feld, höchstens 10 Einträge; Gruppen oder Endungen mit Punkt (z. B. ".pdf").
# Discord prüft dabei nur die Endung. Die Endungen der Gruppen soll man nicht fest einbauen (ändern sich),
# deshalb prüft Nexus Gruppen über den Dateityp, den Discord pro Datei mitliefert (content_type).
FILE_TYPE_GROUPS = ("image", "video", "audio")
MAX_FILE_TYPES = 10
_EXTENSION = re.compile(r"^\.[a-z0-9]{1,10}$")

# Übertragung der Dateien ins Ticket (Schutz des Arbeitsspeichers)
FILE_TRANSFERS = 2           # Tickets, die gleichzeitig Dateien übertragen dürfen
FILE_QUEUE_TIMEOUT = 120     # Sekunden Warten auf einen freien Platz, danach ohne Dateien
FILE_DOWNLOAD_TIMEOUT = 30   # Sekunden pro Datei
_file_slots = asyncio.Semaphore(FILE_TRANSFERS)

# Für das Dashboard: alle Grenzen auf einen Blick
LIMITS = {
    "fields": MAX_FIELDS, "name": MAX_NAME, "title": MAX_TITLE, "label": MAX_LABEL,
    "description": MAX_DESCRIPTION, "text": MAX_TEXT, "placeholder": MAX_PLACEHOLDER,
    "option_label": MAX_OPTION_LABEL, "option_description": MAX_OPTION_DESCRIPTION,
    "answer_length": MAX_ANSWER_LENGTH, "option_count": OPTION_COUNT, "max_values": MAX_VALUES,
    "files_total": MAX_FILES_TOTAL, "file_types": MAX_FILE_TYPES, "file_type_groups": FILE_TYPE_GROUPS,
}


class FormError(Exception):
    """Ungültiges Formular. key ist ein Übersetzungs-Key (dash_err_ticket_form_*), field die Nummer der Frage (1–5)."""

    def __init__(self, key: str, field: int | None = None, **params):
        super().__init__(key)
        self.key = key
        self.params = {"field": field, **params} if field is not None else params


# ─── Eingaben aus dem Dashboard prüfen ───────────────────────────────────────────────────────────

def _text(value, *, max_len: int, required: bool, error: str, field: int | None = None) -> str | None:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise FormError(error, field)
    value = value.strip()
    if not value:
        if required:
            raise FormError(error, field)
        return None
    if len(value) > max_len:
        raise FormError(error, field)
    return value


def _int(value, *, low: int, high: int, default: int | None, error: str, field: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        raise FormError(error, field)
    value = int(value)
    if not low <= value <= high:
        raise FormError(error, field)
    return value


def _field(raw, number: int) -> dict:
    if not isinstance(raw, dict):
        raise FormError("dash_err_ticket_form_field_invalid", number)
    kind = raw.get("type")
    if kind not in FIELD_TYPES:
        raise FormError("dash_err_ticket_form_field_invalid", number)

    field = {"type": kind, "label": "", "description": None, "placeholder": None, "required": False,
             "min_length": None, "max_length": None, "max_values": None, "options": None, "file_types": None}
    if kind == "text":
        field["description"] = _text(raw.get("description"), max_len=MAX_TEXT, required=True,
                                     error="dash_err_ticket_form_text_invalid", field=number)
        return field

    field["label"] = _text(raw.get("label"), max_len=MAX_LABEL, required=True,
                           error="dash_err_ticket_form_label_invalid", field=number)
    field["description"] = _text(raw.get("description"), max_len=MAX_DESCRIPTION, required=False,
                                 error="dash_err_ticket_form_description_invalid", field=number)
    # Ein einzelnes Häkchen kann Discord nicht als Pflicht markieren
    field["required"] = kind != "checkbox" and bool(raw.get("required", True))

    if kind in TEXT_TYPES or kind == "select" or kind in ENTITY_TYPES:
        field["placeholder"] = _text(raw.get("placeholder"), max_len=MAX_PLACEHOLDER, required=False,
                                     error="dash_err_ticket_form_placeholder_invalid", field=number)

    if kind in TEXT_TYPES:
        max_length = _int(raw.get("max_length"), low=1, high=MAX_ANSWER_LENGTH, default=DEFAULT_MAX_LENGTH[kind],
                          error="dash_err_ticket_form_length_invalid", field=number)
        min_length = _int(raw.get("min_length"), low=0, high=max_length, default=None,
                          error="dash_err_ticket_form_length_invalid", field=number)
        field["max_length"], field["min_length"] = max_length, min_length or None

    if kind in OPTION_TYPES:
        options = raw.get("options")
        low, high = OPTION_COUNT[kind]
        if not isinstance(options, list) or not low <= len(options) <= high:
            raise FormError("dash_err_ticket_form_options_count", number, min=low, max=high)
        cleaned = []
        for option in options:
            if not isinstance(option, dict):
                raise FormError("dash_err_ticket_form_option_invalid", number)
            label = _text(option.get("label"), max_len=MAX_OPTION_LABEL, required=True,
                          error="dash_err_ticket_form_option_invalid", field=number)
            description = _text(option.get("description"), max_len=MAX_OPTION_DESCRIPTION, required=False,
                                error="dash_err_ticket_form_option_invalid", field=number)
            cleaned.append({"label": label, "description": description})
        field["options"] = cleaned

    if kind in MAX_VALUES:
        high = MAX_VALUES[kind]
        if kind in OPTION_TYPES:
            high = min(high, len(field["options"]))
        field["max_values"] = _int(raw.get("max_values"), low=1, high=high, default=1,
                                   error="dash_err_ticket_form_max_values_invalid", field=number)

    if kind == "file":
        field["file_types"] = _file_types(raw.get("file_types"), number)
    return field


def _file_types(value, number: int) -> list[str] | None:
    """Erlaubte Dateitypen: Gruppen (image, video, audio) und Endungen mit Punkt, klein geschrieben, ohne
    Dopplungen. Leer: alles erlaubt."""
    if value is None or value == []:
        return None
    if not isinstance(value, list):
        raise FormError("dash_err_ticket_form_file_types_invalid", number, max=MAX_FILE_TYPES)
    cleaned: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise FormError("dash_err_ticket_form_file_types_invalid", number, max=MAX_FILE_TYPES)
        entry = entry.strip().lower()
        if entry and not entry.startswith(".") and entry not in FILE_TYPE_GROUPS:
            entry = "." + entry   # „pdf“ statt „.pdf“ eingegeben
        if entry not in FILE_TYPE_GROUPS and not _EXTENSION.match(entry):
            raise FormError("dash_err_ticket_form_file_types_invalid", number, max=MAX_FILE_TYPES)
        if entry not in cleaned:
            cleaned.append(entry)
    if len(cleaned) > MAX_FILE_TYPES:
        raise FormError("dash_err_ticket_form_file_types_invalid", number, max=MAX_FILE_TYPES)
    return cleaned


def parse_form(payload: dict) -> tuple[str, str, list[dict]]:
    """Formular aus dem Dashboard prüfen. Rückgabe: (Name, Modal-Titel, Felder in Reihenfolge).
    Wirft FormError mit einem Übersetzungs-Key, der dem Admin zeigt, was nicht passt."""
    name = _text(payload.get("name"), max_len=MAX_NAME, required=True, error="dash_err_ticket_form_name_invalid")
    title = _text(payload.get("title"), max_len=MAX_TITLE, required=True, error="dash_err_ticket_form_title_invalid")
    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, list) or not 1 <= len(raw_fields) <= MAX_FIELDS:
        raise FormError("dash_err_ticket_form_field_count", max=MAX_FIELDS)
    fields = [_field(raw, number) for number, raw in enumerate(raw_fields, start=1)]
    if all(f["type"] == "text" for f in fields):
        raise FormError("dash_err_ticket_form_no_question")
    if sum(f["max_values"] or 1 for f in fields if f["type"] == "file") > MAX_FILES_TOTAL:
        raise FormError("dash_err_ticket_form_files_total", max=MAX_FILES_TOTAL)
    return name, title, fields


# ─── Modal aufbauen ──────────────────────────────────────────────────────────────────────────────

class _FileUpload(discord.ui.FileUpload):
    """discord.py kennt file_types (Filter im Dateiauswahl-Fenster) noch nicht; hier wird es mitgeschickt."""

    def __init__(self, *, file_types: list[str] | None = None, **kwargs):
        super().__init__(**kwargs)
        self.file_types = file_types

    def to_component_dict(self):
        payload = super().to_component_dict()
        if self.file_types:
            payload["file_types"] = list(self.file_types)
        return payload


@dataclass
class FormItem:
    field: dict
    component: discord.ui.Item | None   # None beim Hinweistext


def _component(field: dict, custom_id: str) -> discord.ui.Item:
    kind = field["type"]
    required = bool(field["required"])
    if kind in TEXT_TYPES:
        return discord.ui.TextInput(
            custom_id=custom_id,
            style=discord.TextStyle.paragraph if kind == "paragraph" else discord.TextStyle.short,
            placeholder=field["placeholder"], required=required,
            min_length=field["min_length"], max_length=field["max_length"] or DEFAULT_MAX_LENGTH[kind],
        )
    options = field["options"] or []
    if kind == "select":
        return discord.ui.Select(
            custom_id=custom_id, placeholder=field["placeholder"], required=required,
            min_values=1 if required else 0, max_values=field["max_values"] or 1,
            options=[discord.SelectOption(label=o["label"], value=str(i), description=o.get("description"))
                     for i, o in enumerate(options)],
        )
    if kind == "radio":
        return discord.ui.RadioGroup(
            custom_id=custom_id, required=required,
            options=[discord.RadioGroupOption(label=o["label"], value=str(i), description=o.get("description"))
                     for i, o in enumerate(options)],
        )
    if kind == "checkboxes":
        return discord.ui.CheckboxGroup(
            custom_id=custom_id, required=required,
            min_values=1 if required else 0, max_values=field["max_values"] or 1,
            options=[discord.CheckboxGroupOption(label=o["label"], value=str(i), description=o.get("description"))
                     for i, o in enumerate(options)],
        )
    if kind == "checkbox":
        return discord.ui.Checkbox(custom_id=custom_id)
    if kind in ENTITY_TYPES:
        cls = {"user": discord.ui.UserSelect, "role": discord.ui.RoleSelect, "channel": discord.ui.ChannelSelect}[kind]
        return cls(custom_id=custom_id, placeholder=field["placeholder"], required=required,
                   min_values=1 if required else 0, max_values=field["max_values"] or 1)
    if kind == "file":
        return _FileUpload(custom_id=custom_id, required=required, file_types=field.get("file_types"),
                           min_values=1 if required else 0, max_values=field["max_values"] or 1)
    raise ValueError(f"Unbekannter Feldtyp: {kind!r}")


def add_form_items(modal: discord.ui.Modal, fields: list[dict]) -> list[FormItem]:
    """Felder des Formulars ins Modal setzen. Die Antworten werden später über diese FormItems gelesen,
    also mit genau dem Stand, den der Nutzer gesehen hat — auch wenn das Formular inzwischen geändert wurde."""
    items = []
    for position, field in enumerate(fields):
        if field["type"] == "text":
            modal.add_item(discord.ui.TextDisplay(field["description"]))
            items.append(FormItem(field, None))
            continue
        component = _component(field, f"form_field_{position}")
        modal.add_item(discord.ui.Label(text=field["label"], description=field["description"], component=component))
        items.append(FormItem(field, component))
    return items


# ─── Antworten lesen ─────────────────────────────────────────────────────────────────────────────

_MENTION = {"user": "<@{}>", "role": "<@&{}>", "channel": "<#{}>"}


def _entity(value, kind: str) -> str:
    mention = getattr(value, "mention", None)
    if mention:
        return mention
    value_id = getattr(value, "id", value)
    return _MENTION[kind].format(value_id)


def _clip(text: str) -> str:
    return text if len(text) <= MAX_ANSWER_LENGTH else text[:MAX_ANSWER_LENGTH - 1] + "…"


def file_allowed(attachment: discord.Attachment, file_types: list[str] | None) -> bool:
    """Passt die Datei zu den erlaubten Typen des Feldes? Endungen über den Dateinamen, Gruppen über den
    Dateityp von Discord (content_type, z. B. image/png). Prüft wie Discord nicht den Inhalt."""
    if not file_types:
        return True
    name = attachment.filename.lower()
    content_type = (attachment.content_type or "").lower()
    return any(
        content_type.startswith(entry + "/") if entry in FILE_TYPE_GROUPS else name.endswith(entry)
        for entry in file_types
    )


def read_answers(items: list[FormItem], lang: dict
                 ) -> tuple[list[tuple[str, str]], list[discord.Attachment], list[str]]:
    """Antworten als (Frage, Antwort) fürs Intro-Embed, die hochgeladenen Dateien und die Namen der Dateien, die
    nicht übernommen werden (falscher Typ, mehr als MAX_FILES_TOTAL). Leere Antworten auf optionale Fragen
    werden weggelassen."""
    answers: list[tuple[str, str]] = []
    files: list[discord.Attachment] = []
    rejected: list[str] = []
    for item in items:
        field, component = item.field, item.component
        if component is None:
            continue
        kind = field["type"]
        text = ""
        if kind in TEXT_TYPES:
            text = (component.value or "").strip()
        elif kind in OPTION_TYPES:
            chosen = [component.value] if kind == "radio" else list(component.values)
            labels = [o["label"] for o in field["options"] or []]
            text = ", ".join(labels[int(v)] for v in chosen if v is not None and str(v).isdigit() and int(v) < len(labels))
        elif kind == "checkbox":
            text = (f"{NexusEmojis.ON} {lang.get('ticket_form_yes', 'Yes')}" if component.value
                    else f"{NexusEmojis.OFF} {lang.get('ticket_form_no', 'No')}")
        elif kind in ENTITY_TYPES:
            text = ", ".join(_entity(v, kind) for v in component.values)
        elif kind == "file":
            uploaded = list(component.values)
            for attachment in uploaded:
                # Auch ältere Formulare mit mehr Dateien bleiben bei MAX_FILES_TOTAL
                if file_allowed(attachment, field.get("file_types")) and len(files) < MAX_FILES_TOTAL:
                    files.append(attachment)
                else:
                    rejected.append(attachment.filename)
            text = ", ".join(f"📎 {a.filename}" for a in uploaded)
        if text:
            answers.append((field["label"], _clip(text)))
    return answers, files, rejected


def split_by_size(attachments: list[discord.Attachment], size_limit: int
                  ) -> tuple[list[discord.Attachment], list[str]]:
    """Dateien über der Upload-Grenze des Servers (size_limit) gar nicht erst laden. Rückgabe: (passende,
    Namen der zu großen)."""
    fitting = [a for a in attachments if a.size <= size_limit]
    too_big = [a.filename for a in attachments if a.size > size_limit]
    return fitting, too_big


def _batches(attachments: list[discord.Attachment], size_limit: int) -> list[list[discord.Attachment]]:
    """In Nachrichten zu höchstens 10 Dateien und size_limit Bytes aufteilen (jede Datei passt einzeln)."""
    batches: list[list[discord.Attachment]] = []
    current: list[discord.Attachment] = []
    current_size = 0
    for attachment in attachments:
        if current and (len(current) == 10 or current_size + attachment.size > size_limit):
            batches.append(current)
            current, current_size = [], 0
        current.append(attachment)
        current_size += attachment.size
    if current:
        batches.append(current)
    return batches


async def _load(attachment: discord.Attachment) -> discord.File | None:
    try:
        return await asyncio.wait_for(attachment.to_file(), FILE_DOWNLOAD_TIMEOUT)
    except (discord.HTTPException, OSError, TimeoutError):
        log.warning("Formular-Datei %s ließ sich nicht laden.", attachment.filename, exc_info=True)
        return None


async def post_files(channel: discord.abc.Messageable, attachments: list[discord.Attachment],
                     size_limit: int) -> list[str]:
    """Dateien ins Ticket posten: Paket laden, senden, freigeben, dann das nächste. Höchstens FILE_TRANSFERS
    Tickets gleichzeitig, die übrigen warten bis zu FILE_QUEUE_TIMEOUT Sekunden. So liegen nie mehr als
    FILE_TRANSFERS × size_limit Bytes im Arbeitsspeicher. Rückgabe: Namen der Dateien, die nicht ankamen."""
    if not attachments:
        return []
    try:
        await asyncio.wait_for(_file_slots.acquire(), FILE_QUEUE_TIMEOUT)
    except TimeoutError:
        log.warning("Formular-Dateien: kein freier Platz nach %s s, %s Dateien ausgelassen.",
                    FILE_QUEUE_TIMEOUT, len(attachments))
        return [a.filename for a in attachments]
    failed: list[str] = []
    try:
        for batch in _batches(attachments, size_limit):
            files: list[discord.File] = []
            for attachment in batch:
                file = await _load(attachment)
                if file is None:
                    failed.append(attachment.filename)
                else:
                    files.append(file)
            if not files:
                continue
            try:
                await channel.send(files=files)
            except discord.HTTPException as e:
                log.warning("Formular-Dateien nicht gepostet: %s", e)
                failed.extend(f.filename for f in files)
            finally:
                for file in files:
                    file.close()
    finally:
        _file_slots.release()
    return failed
