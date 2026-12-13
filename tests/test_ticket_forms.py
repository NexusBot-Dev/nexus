"""Eigene Ticket-Formulare (systems/ticket_forms.py, database/db_ticket_forms.py): Prüfung im Dashboard,
Modal beim Öffnen, Antworten und Dateien im Ticket, Limits und Löschen mit den Server-Daten."""
import asyncio
import io
import types

import discord
import pytest

from cogs.tickets import Tickets
from config import DASHBOARD_URL
from database import db_settings, db_ticket_forms
from emojis import NexusEmojis
from systems import ticket_forms, ticket_open
from systems.ticket_category_ui import _category_overview
from systems.ticket_forms import FormError, file_allowed, parse_form, post_files, split_by_size
from systems.ticket_open import TicketProblemModal
from tests.conftest import add_guild, query, query_one, run, t
from translations import TRANSLATIONS
from tests.fakes import FakeInteraction

MB = 1024 * 1024
LANG = TRANSLATIONS["de"]
OPTIONS = [{"label": "PC"}, {"label": "Konsole", "description": "PlayStation, Xbox"}, {"label": "Handy"}]


def form_payload(**changes) -> dict:
    payload = {
        "name": "Bewerbung", "title": "Bewerbung als Mod",
        "fields": [
            {"type": "text", "description": "Bitte ehrlich antworten."},
            {"type": "short", "label": "Ingame-Name", "placeholder": "z. B. Rusi", "max_length": 32},
            {"type": "radio", "label": "Plattform", "options": OPTIONS},
            {"type": "checkbox", "label": "Regeln gelesen"},
            {"type": "file", "label": "Screenshot", "required": False, "max_values": 3},
        ],
    }
    payload.update(changes)
    return payload


@pytest.fixture
def tickets(guild, bot):
    """Ticket-Modul an, eine Kategorie „Support“ mit Discord-Kategorie."""
    run(db_settings.set_module(guild.id, "tickets", True))
    guild.bot_role.permissions.update(attach_files=True)   # braucht Nexus für Ticket-Kanäle ohnehin
    guild.ticket_parent = guild.add_text_channel("Tickets")
    run(query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, 'Support', %s)",
              guild.id, guild.ticket_parent.id))
    guild.category_id = run(query_one("SELECT id FROM ticket_categories WHERE guild_id = %s", guild.id))["id"]
    return guild


async def save(guild, payload=None, limit=10) -> int:
    name, title, fields = parse_form(payload or form_payload())
    return await db_ticket_forms.create_form(guild.id, name, title, fields, limit)


class FakeHttp:
    def __init__(self, *, delay: float = 0):
        self.downloads: list[str] = []
        self.delay = delay

    async def get_from_cdn(self, url):
        self.downloads.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if url.endswith("broken"):
            raise discord.HTTPException(types.SimpleNamespace(status=404, reason="Not Found"), "weg")
        return b"x" * 10


CONTENT_TYPES = {"png": "image/png", "mp4": "video/mp4", "pdf": "application/pdf", "exe": "application/x-msdownload"}


def attachment(http: FakeHttp, name: str, size: int, *, broken=False, content_type=None) -> discord.Attachment:
    """Echtes discord.Attachment — to_file() ist also der Code von discord.py, nur der Download ist nachgebaut."""
    data = {
        "id": str(abs(hash(name)) % 10**17), "filename": name, "size": size,
        "url": f"https://cdn.discordapp.com/{name}" + ("broken" if broken else ""), "proxy_url": "",
    }
    content_type = content_type or CONTENT_TYPES.get(name.rsplit(".", 1)[-1].lower())
    if content_type:
        data["content_type"] = content_type
    return discord.Attachment(state=types.SimpleNamespace(http=http), data=data)


# ── Prüfung der Eingaben ────────────────────────────────────────────────────────────────────────────

def test_alle_feldtypen_gueltig():
    fields = [
        {"type": "paragraph", "label": "Problem", "min_length": 20},
        {"type": "select", "label": "Spiele", "options": OPTIONS, "max_values": 3, "placeholder": "Wähle"},
        {"type": "checkboxes", "label": "Wofür?", "options": OPTIONS[:2], "required": False, "max_values": 2},
        {"type": "user", "label": "Wen meldest du?", "max_values": 2},
        {"type": "channel", "label": "Wo?"},
    ]
    name, title, parsed = parse_form(form_payload(name="  Meldung ", fields=fields))
    assert (name, title) == ("Meldung", "Bewerbung als Mod")
    assert [f["type"] for f in parsed] == ["paragraph", "select", "checkboxes", "user", "channel"]
    assert parsed[0]["min_length"] == 20 and parsed[0]["max_length"] == 1000
    assert parsed[1]["max_values"] == 3 and parsed[1]["options"][1] == {"label": "Konsole", "description": "PlayStation, Xbox"}
    assert parsed[2]["required"] is False
    assert parsed[3]["max_values"] == 2 and parsed[4]["max_values"] == 1


def test_haekchen_ist_nie_pflicht_und_hinweis_hat_keine_frage():
    _, _, fields = parse_form(form_payload())
    assert fields[0] == {**fields[0], "type": "text", "label": "", "description": "Bitte ehrlich antworten."}
    assert fields[3]["required"] is False
    assert fields[1]["required"] is True and fields[1]["max_length"] == 32


@pytest.mark.parametrize("change, key, params", [
    ({"name": ""}, "dash_err_ticket_form_name_invalid", {}),
    ({"title": "x" * 46}, "dash_err_ticket_form_title_invalid", {}),
    ({"fields": []}, "dash_err_ticket_form_field_count", {"max": 5}),
    ({"fields": [{"type": "short", "label": "a"}] * 6}, "dash_err_ticket_form_field_count", {"max": 5}),
    ({"fields": [{"type": "text", "description": "Nur Hinweis"}]}, "dash_err_ticket_form_no_question", {}),
    ({"fields": [{"type": "short", "label": "a"}, {"type": "video", "label": "b"}]}, "dash_err_ticket_form_field_invalid", {"field": 2}),
    ({"fields": [{"type": "short", "label": "x" * 46}]}, "dash_err_ticket_form_label_invalid", {"field": 1}),
    ({"fields": [{"type": "short", "label": "a", "description": "x" * 101}]}, "dash_err_ticket_form_description_invalid", {"field": 1}),
    ({"fields": [{"type": "short", "label": "a", "min_length": 50, "max_length": 10}]}, "dash_err_ticket_form_length_invalid", {"field": 1}),
    ({"fields": [{"type": "paragraph", "label": "a", "max_length": 1025}]}, "dash_err_ticket_form_length_invalid", {"field": 1}),
    ({"fields": [{"type": "radio", "label": "a", "options": OPTIONS[:1]}]}, "dash_err_ticket_form_options_count", {"field": 1, "min": 2, "max": 10}),
    ({"fields": [{"type": "select", "label": "a", "options": [{"label": "o"}] * 26}]}, "dash_err_ticket_form_options_count", {"field": 1, "min": 1, "max": 25}),
    ({"fields": [{"type": "select", "label": "a", "options": [{"label": " "}]}]}, "dash_err_ticket_form_option_invalid", {"field": 1}),
    ({"fields": [{"type": "select", "label": "a", "options": OPTIONS, "max_values": 4}]}, "dash_err_ticket_form_max_values_invalid", {"field": 1}),
    ({"fields": [{"type": "file", "label": "a", "max_values": 11}]}, "dash_err_ticket_form_max_values_invalid", {"field": 1}),
    ({"fields": [{"type": "short", "label": "a", "max_length": True}]}, "dash_err_ticket_form_length_invalid", {"field": 1}),
])
def test_ungueltige_formulare(change, key, params):
    with pytest.raises(FormError) as error:
        parse_form(form_payload(**change))
    assert (error.value.key, error.value.params) == (key, params)


# ── Modal ───────────────────────────────────────────────────────────────────────────────────────────

async def test_ohne_formular_die_standardfrage(tickets):
    inter = FakeInteraction(tickets)
    await Tickets._open_ticket_from_panel(types.SimpleNamespace(), inter, tickets.category_id, LANG)
    [modal] = inter.modals
    assert modal.title == t("ticket_problem_modal_title")
    assert modal.form_items is None and modal.description_input.label == t("ticket_problem_label")


async def test_modal_aus_dem_formular(tickets):
    form_id = await save(tickets)
    await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, form_id)
    inter = FakeInteraction(tickets)
    await Tickets._open_ticket_from_panel(types.SimpleNamespace(), inter, tickets.category_id, LANG)
    [modal] = inter.modals
    data = modal.to_dict()
    assert data["title"] == "Bewerbung als Mod"
    hint, name, platform, rules, screenshot = data["components"]
    assert hint == {"type": 10, "content": "Bitte ehrlich antworten."}
    assert (name["label"], name["component"]["type"], name["component"]["max_length"]) == ("Ingame-Name", 4, 32)
    assert name["component"]["placeholder"] == "z. B. Rusi"
    assert platform["component"]["type"] == 21
    assert [(o["label"], o["value"], o.get("description")) for o in platform["component"]["options"]] == [
        ("PC", "0", None), ("Konsole", "1", "PlayStation, Xbox"), ("Handy", "2", None)]
    assert rules["component"]["type"] == 23
    assert screenshot["component"] == {**screenshot["component"], "type": 19, "required": False,
                                       "min_values": 0, "max_values": 3}
    # Nichts davon darf im Ticket-Listener landen (der reagiert auf nexus_ticket_…)
    assert not any(c.get("component", {}).get("custom_id", "").startswith("nexus_ticket_") for c in data["components"])


async def fill_and_submit(guild, modal, *, attachments=()):
    """Antworten wie Discord sie zurückgibt in die Felder setzen und absenden."""
    by_type = {item.field["type"]: item.component for item in modal.form_items if item.component}
    by_type["short"]._value = "Rusi"
    by_type["radio"]._value = "1"
    by_type["checkbox"]._value = True
    by_type["file"]._values = list(attachments)
    inter = FakeInteraction(guild)
    await modal.on_submit(inter)
    return inter


def ticket_channel(guild):
    return next(c for c in guild.channels if c.name.startswith("support-"))


async def test_antworten_und_dateien_im_ticket(tickets):
    form_id = await save(tickets)
    await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, form_id)
    http = FakeHttp()
    files = [attachment(http, "a.png", 4 * MB), attachment(http, "b.png", 4 * MB), attachment(http, "c.png", 4 * MB)]
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, await db_ticket_forms.get_form(form_id, tickets.id))
    await fill_and_submit(tickets, modal, attachments=files)

    channel = ticket_channel(tickets)
    intro, first, second = sorted(channel.messages.values(), key=lambda m: m.id)
    embed = intro.embeds[0]
    assert embed.description is None
    assert [(f.name, f.value) for f in embed.fields] == [
        ("Ingame-Name", "Rusi"), ("Plattform", "Konsole"), ("Regeln gelesen", f"{NexusEmojis.ON} {t('ticket_form_yes')}"),
        ("Screenshot", "📎 a.png, 📎 b.png, 📎 c.png")]
    # Erst die Begrüßung, dann die Dateien; 10 MB Upload-Grenze: zwei in der ersten Nachricht, die dritte danach
    assert intro.files == [] and intro.view is not None   # Schließen-Button wie immer
    assert [f.filename for f in first.files] == ["a.png", "b.png"]
    assert [f.filename for f in second.files] == ["c.png"]
    # Die Datei liegt nur im Arbeitsspeicher (discord.py: Attachment.to_file → io.BytesIO)
    assert all(isinstance(f.fp, io.BytesIO) for f in first.files + second.files)
    # Gespeichert wird keine Antwort: das Ticket hat nur die bekannten Spalten
    columns = {r["column_name"] for r in await query(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = 'tickets'")}
    assert not columns & {"answers", "form_answers", "description"}


async def test_optionale_leere_antworten_fehlen_und_haekchen_nein(tickets):
    form_id = await save(tickets)
    form = await db_ticket_forms.get_form(form_id, tickets.id)
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, form)
    by_type = {item.field["type"]: item.component for item in modal.form_items if item.component}
    by_type["short"]._value = "  Rusi  "
    by_type["radio"]._value = "0"
    await modal.on_submit(FakeInteraction(tickets))
    [intro] = ticket_channel(tickets).messages.values()
    assert [(f.name, f.value) for f in intro.embeds[0].fields] == [
        ("Ingame-Name", "Rusi"), ("Plattform", "PC"), ("Regeln gelesen", f"{NexusEmojis.OFF} {t('ticket_form_no')}")]
    assert intro.files == []


async def test_formular_geaendert_waehrend_das_modal_offen_ist(tickets):
    """Die Antworten gehören zu den Fragen, die der Nutzer gesehen hat."""
    form_id = await save(tickets)
    modal = TicketProblemModal(tickets.category_id, "Support", LANG,
                               await db_ticket_forms.get_form(form_id, tickets.id))
    name, title, fields = parse_form(form_payload(fields=[{"type": "short", "label": "Ganz andere Frage"}]))
    await db_ticket_forms.update_form(form_id, tickets.id, name, title, fields)
    await fill_and_submit(tickets, modal)
    [intro] = ticket_channel(tickets).messages.values()
    assert [f.name for f in intro.embeds[0].fields] == ["Ingame-Name", "Plattform", "Regeln gelesen"]


async def test_auswahl_von_mitgliedern_rollen_kanaelen(tickets):
    _, _, fields = parse_form(form_payload(fields=[
        {"type": "user", "label": "Wer?", "max_values": 2}, {"type": "role", "label": "Rolle?"},
        {"type": "channel", "label": "Wo?"}, {"type": "select", "label": "Was?", "options": OPTIONS, "max_values": 2},
        {"type": "checkboxes", "label": "Womit?", "options": OPTIONS, "max_values": 3},
    ]))
    modal = TicketProblemModal(tickets.category_id, "Support", LANG,
                               {"title": "Meldung", "fields": fields})
    user, role, channel, select, boxes = (i.component for i in modal.form_items)
    user._values = [tickets.member, tickets.moderator]
    role._values = [tickets.mod_role]
    channel._values = ["123"]   # nicht aufgelöst: nur die ID
    select._values = ["2", "0"]
    boxes._values = ["1"]
    await modal.on_submit(FakeInteraction(tickets))
    [intro] = ticket_channel(tickets).messages.values()
    assert [f.value for f in intro.embeds[0].fields] == [
        f"{tickets.member.mention}, {tickets.moderator.mention}", tickets.mod_role.mention, "<#123>", "Handy, PC", "Konsole"]


# ── Dateien ─────────────────────────────────────────────────────────────────────────────────────────

class RecordingChannel:
    """Merkt sich pro gesendeter Nachricht die Dateien und wie viele Downloads es bis dahin gab."""

    def __init__(self, http: FakeHttp):
        self.http = http
        self.sent: list[tuple[list[str], int]] = []

    async def send(self, *, files):
        self.sent.append(([f.filename for f in files], len(self.http.downloads)))


async def test_dateien_paketweise_laden_und_senden():
    http = FakeHttp()
    channel = RecordingChannel(http)
    many = [attachment(http, f"{i}.png", 1000) for i in range(12)]
    assert await post_files(channel, many, 10 * MB) == []
    # Höchstens 10 Dateien pro Nachricht, und das zweite Paket wird erst nach dem Senden des ersten geladen
    assert [(len(names), downloads) for names, downloads in channel.sent] == [(10, 10), (2, 12)]

    channel = RecordingChannel(http)
    sized = [attachment(http, f"s{i}.png", 4 * MB) for i in range(3)]
    assert await post_files(channel, sized, 10 * MB) == []
    assert [names for names, _ in channel.sent] == [["s0.png", "s1.png"], ["s2.png"]]


async def test_zu_grosse_dateien_gar_nicht_laden():
    http = FakeHttp()
    big, ok = attachment(http, "gross.mp4", 11 * MB), attachment(http, "ok.png", 10)
    fitting, too_big = split_by_size([big, ok], 10 * MB)
    assert fitting == [ok] and too_big == ["gross.mp4"]
    channel = RecordingChannel(http)
    broken = attachment(http, "kaputt.png", 10, broken=True)
    assert await post_files(channel, [broken, *fitting], 10 * MB) == ["kaputt.png"]
    assert [names for names, _ in channel.sent] == [["ok.png"]]
    assert not any("gross.mp4" in url for url in http.downloads)


async def test_hoechstens_zwei_tickets_uebertragen_gleichzeitig(monkeypatch):
    monkeypatch.setattr(ticket_forms, "FILE_QUEUE_TIMEOUT", 0.05)
    assert ticket_forms.FILE_TRANSFERS == 2
    http = FakeHttp()
    for _ in range(ticket_forms.FILE_TRANSFERS):   # zwei laufende Übertragungen
        await ticket_forms._file_slots.acquire()
    try:
        channel = RecordingChannel(http)
        files = [attachment(http, "warten.png", 10)]
        assert await post_files(channel, files, 10 * MB) == ["warten.png"]
        assert channel.sent == [] and http.downloads == []
    finally:
        for _ in range(ticket_forms.FILE_TRANSFERS):
            ticket_forms._file_slots.release()
    assert await post_files(RecordingChannel(http), files, 10 * MB) == []   # Platz frei: geht wieder


async def test_haengender_download_bricht_ab(monkeypatch):
    monkeypatch.setattr(ticket_forms, "FILE_DOWNLOAD_TIMEOUT", 0.05)
    channel = RecordingChannel(FakeHttp(delay=1))
    assert await post_files(channel, [attachment(channel.http, "langsam.png", 10)], 10 * MB) == ["langsam.png"]
    assert channel.sent == []
    assert ticket_forms._file_slots._value == ticket_forms.FILE_TRANSFERS   # Platz wieder frei


async def test_hinweis_wenn_dateien_nicht_ankommen(tickets, monkeypatch):
    monkeypatch.setattr(ticket_forms, "FILE_DOWNLOAD_TIMEOUT", 0.05)
    form_id = await save(tickets)
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, await db_ticket_forms.get_form(form_id, tickets.id))
    replies_before_files = []
    real_post_files = ticket_open.post_files

    async def post_files_spy(channel, attachments, size_limit):
        replies_before_files.append(len(inter.sent))
        return await real_post_files(channel, attachments, size_limit)

    monkeypatch.setattr(ticket_open, "post_files", post_files_spy)
    inter = FakeInteraction(tickets)
    [item] = [i for i in modal.form_items if i.field["type"] == "file"]
    for other in modal.form_items:
        if other.field["type"] == "short":
            other.component._value = "Rusi"
        if other.field["type"] == "radio":
            other.component._value = "0"
    item.component._values = [attachment(FakeHttp(delay=1), "langsam.png", 10)]
    await modal.on_submit(inter)
    intro, notice = sorted(ticket_channel(tickets).messages.values(), key=lambda m: m.id)
    assert (notice.embeds[0].fields[0].name, notice.embeds[0].fields[0].value) == (
        f"{NexusEmojis.WARNING} {t('ticket_form_files_skipped')}", "langsam.png")
    # Das Ticket ist schon gemeldet, bevor die Dateien übertragen werden (die können in der Schlange warten)
    assert replies_before_files == [1]
    assert [m["content"] for m in inter.sent] == [
        t("ticket_created_success", nexus_checkmark=NexusEmojis.CHECKMARK, channel=intro.channel.mention)]


async def test_hinweis_bei_nicht_angehaengten_dateien(tickets):
    form_id = await save(tickets)
    http = FakeHttp()
    modal = TicketProblemModal(tickets.category_id, "Support", LANG,
                               await db_ticket_forms.get_form(form_id, tickets.id))
    await fill_and_submit(tickets, modal, attachments=[attachment(http, "video.mp4", 50 * MB)])
    [intro] = ticket_channel(tickets).messages.values()
    assert (intro.embeds[0].fields[-1].name, intro.embeds[0].fields[-1].value) == (f"{NexusEmojis.WARNING} {t('ticket_form_files_skipped')}", "video.mp4")


# ── /edit_category ──────────────────────────────────────────────────────────────────────────────────

async def test_kategorie_uebersicht_zeigt_formular(tickets):
    category = await query_one("SELECT * FROM ticket_categories WHERE id = %s", tickets.category_id)
    lang = LANG
    hint = t("ticket_edit_form_hint", url=DASHBOARD_URL)
    embed = await _category_overview(category, tickets.id, lang)
    assert (embed.fields[-1].name, embed.fields[-1].value) == (t("ticket_edit_form_field"), f"{t('ticket_edit_form_default')}\n{hint}")

    await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, await save(tickets))
    category = await query_one("SELECT * FROM ticket_categories WHERE id = %s", tickets.category_id)
    embed = await _category_overview(category, tickets.id, lang)
    assert embed.fields[-1].value == f"**Bewerbung**\n{hint}"


# ── Daten ───────────────────────────────────────────────────────────────────────────────────────────

async def test_loeschen_mit_den_server_daten(tickets, guild):
    form_id = await save(tickets)
    await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, form_id)
    assert await db_settings.delete_guild_data([tickets.id])
    assert await query("SELECT id FROM ticket_forms") == []
    assert await query("SELECT id FROM ticket_form_fields") == []


async def test_formular_loeschen_setzt_kategorie_zurueck(tickets):
    form_id = await save(tickets)
    await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, form_id)
    assert await db_ticket_forms.delete_form(form_id, tickets.id)
    assert await db_ticket_forms.get_category_form(tickets.category_id, tickets.id) is None
    assert await query("SELECT id FROM ticket_form_fields") == []


async def test_limit_beim_anlegen(tickets):
    assert await save(tickets, limit=1)
    assert await save(tickets, limit=1) is None
    assert await db_ticket_forms.count_forms(tickets.id) == 1


def test_premium_perk_liste():
    from systems.premium_ui import PERK_LIMITS
    assert ("ticket_forms", "premium_perk_ticket_forms") in [(k, text) for k, text, *_ in PERK_LIMITS]
    assert ticket_forms.MAX_FIELDS == 5


async def test_formular_eines_anderen_servers_nicht_zuweisbar(tickets, bot):
    """Auch die DB-Funktion selbst prüft den Server (das Dashboard prüft zusätzlich vorher)."""
    other = await add_guild(bot)
    foreign = await save(other)
    assert not await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, foreign)
    assert await db_ticket_forms.get_category_form(tickets.category_id, tickets.id) is None
    own = await save(tickets)
    assert await db_ticket_forms.set_category_form(tickets.category_id, tickets.id, own)
    assert not await db_ticket_forms.set_category_form(tickets.category_id, other.id, own)   # Kategorie gehört nicht zu other


# ── Dateitypen und Grenzen ──────────────────────────────────────────────────────────────────────────

def file_field(**changes) -> dict:
    return {"type": "file", "label": "Datei", **changes}


def test_dateitypen_werden_bereinigt():
    _, _, [field] = parse_form(form_payload(fields=[file_field(file_types=["image", " PDF", ".pdf", ".Log", "video"])]))
    assert field["file_types"] == ["image", ".pdf", ".log", "video"]
    _, _, [field] = parse_form(form_payload(fields=[file_field(file_types=[])]))
    assert field["file_types"] is None
    _, _, [field, short] = parse_form(form_payload(fields=[file_field(), {"type": "short", "label": "a", "file_types": ["image"]}]))
    assert field["file_types"] is None and short["file_types"] is None   # nur Datei-Felder haben Dateitypen


@pytest.mark.parametrize("file_types", [
    "image", ["image", 5], ["b!ld"], [".p df"], [".toolongextension"], [f".e{i}" for i in range(11)],
])
def test_ungueltige_dateitypen(file_types):
    with pytest.raises(FormError) as error:
        parse_form(form_payload(fields=[{"type": "short", "label": "a"}, file_field(file_types=file_types)]))
    assert (error.value.key, error.value.params) == ("dash_err_ticket_form_file_types_invalid", {"field": 2, "max": 10})


def test_hoechstens_zehn_dateien_pro_formular():
    parse_form(form_payload(fields=[file_field(max_values=6), file_field(max_values=4)]))
    for fields in ([file_field(max_values=6), file_field(max_values=5)],
                   [file_field(max_values=10), file_field()]):   # ohne Angabe zählt 1
        with pytest.raises(FormError) as error:
            parse_form(form_payload(fields=fields))
        assert (error.value.key, error.value.params) == ("dash_err_ticket_form_files_total", {"max": 10})


async def test_dateitypen_im_modal_und_in_der_datenbank(tickets):
    form_id = await save(tickets, form_payload(fields=[file_field(file_types=["image", ".pdf"]), file_field()]))
    form = await db_ticket_forms.get_form(form_id, tickets.id)
    assert [f["file_types"] for f in form["fields"]] == [["image", ".pdf"], None]
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, form)
    with_types, without = (c["component"] for c in modal.to_dict()["components"])
    assert with_types["type"] == 19 and with_types["file_types"] == ["image", ".pdf"]
    assert "file_types" not in without


def test_dateityp_pruefung():
    http = FakeHttp()
    png, pdf, exe = attachment(http, "Bild.PNG", 1), attachment(http, "a.pdf", 1), attachment(http, "a.exe", 1)
    renamed = attachment(http, "virus.png", 1, content_type="application/x-msdownload")
    unknown = attachment(http, "noname", 1)
    assert all(file_allowed(a, None) for a in (png, pdf, exe, unknown))
    assert file_allowed(png, ["image"]) and not file_allowed(pdf, ["image"]) and not file_allowed(unknown, ["image"])
    assert file_allowed(pdf, [".pdf"]) and not file_allowed(exe, ["image", ".pdf"])
    # Gruppen gehen über den Dateityp von Discord, nicht über die Endung
    assert not file_allowed(renamed, ["image"])
    assert file_allowed(attachment(http, "foto.heic", 1, content_type="image/heic"), ["image"])
    assert file_allowed(renamed, [".png"])   # Endungen prüft auch Discord nur am Namen


async def test_falscher_dateityp_wird_nicht_angehaengt(tickets):
    form_id = await save(tickets, form_payload(fields=[file_field(file_types=["image"], max_values=3)]))
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, await db_ticket_forms.get_form(form_id, tickets.id))
    http = FakeHttp()
    [item] = modal.form_items
    item.component._values = [attachment(http, "ok.png", 10), attachment(http, "tool.exe", 10)]
    await modal.on_submit(FakeInteraction(tickets))
    intro, files = sorted(ticket_channel(tickets).messages.values(), key=lambda m: m.id)
    assert intro.embeds[0].fields[-1].value == "tool.exe"
    assert [f.filename for f in files.files] == ["ok.png"]
    assert not any("tool.exe" in url for url in http.downloads)


async def test_aeltere_formulare_hoechstens_zehn_dateien(tickets):
    """Formulare von vor der Gesamtgrenze dürfen mehr Datei-Felder haben; übernommen werden trotzdem nur 10."""
    fields = [{**ticket_forms._field(file_field(max_values=10), 1)} for _ in range(2)]
    form_id = await db_ticket_forms.create_form(tickets.id, "Alt", "Alt", fields, 10)
    modal = TicketProblemModal(tickets.category_id, "Support", LANG, await db_ticket_forms.get_form(form_id, tickets.id))
    http = FakeHttp()
    first, second = (item.component for item in modal.form_items)
    first._values = [attachment(http, f"a{i}.png", 10) for i in range(10)]
    second._values = [attachment(http, f"b{i}.png", 10) for i in range(3)]
    await modal.on_submit(FakeInteraction(tickets))
    intro, files = sorted(ticket_channel(tickets).messages.values(), key=lambda m: m.id)
    assert len(files.files) == 10 and intro.embeds[0].fields[-1].value == "b0.png, b1.png, b2.png"
    assert len(http.downloads) == 10


# ── Pause nach dem Öffnen ───────────────────────────────────────────────────────────────────────────

async def test_pause_nach_dem_oeffnen(tickets, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ticket_open.time, "monotonic", lambda: clock[0])
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, 'Andere', %s)",
                tickets.id, tickets.ticket_parent.id)
    other = (await query_one("SELECT id FROM ticket_categories WHERE name = 'Andere'"))["id"]

    modal = TicketProblemModal(tickets.category_id, "Support", LANG)
    modal.description_input._value = "Hilfe"
    await modal.on_submit(FakeInteraction(tickets))

    # Andere Kategorie, 59 Sekunden später: noch gesperrt, schon beim Klick aufs Panel
    clock[0] += 59
    inter = FakeInteraction(tickets)
    await Tickets._open_ticket_from_panel(types.SimpleNamespace(), inter, other, LANG)
    assert inter.modals == [] and inter.sent[0]["content"].endswith(t("ticket_cooldown", seconds=1))

    # Ein Modal, das schon vorher offen war, legt auch kein Ticket an
    modal = TicketProblemModal(other, "Andere", LANG)
    modal.description_input._value = "Noch mal"
    inter = FakeInteraction(tickets)
    await modal.on_submit(inter)
    assert inter.sent[0]["content"].endswith(t("ticket_cooldown", seconds=1))
    assert len(await query("SELECT id FROM tickets")) == 1

    clock[0] += 1
    inter = FakeInteraction(tickets)
    await Tickets._open_ticket_from_panel(types.SimpleNamespace(), inter, other, LANG)
    assert len(inter.modals) == 1


async def test_pause_gilt_pro_mitglied_und_server(tickets, bot):
    ticket_open._mark_ticket_opened(tickets.id, tickets.admin.id)
    assert ticket_open._cooldown_remaining(tickets.id, tickets.admin.id) == 60
    assert ticket_open._cooldown_remaining(tickets.id, tickets.member.id) == 0
    assert ticket_open._cooldown_remaining(tickets.id + 1, tickets.admin.id) == 0
