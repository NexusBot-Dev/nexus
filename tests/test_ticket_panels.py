"""Mehrere Ticket-Panels (Stufe 2): db_ticket_panels, systems/ticket_panel.py, /ticket panel, die
Panel-Auswahl bei den Kategorien und das Kontextmenü „Use as ticket panel“ mit Rückfrage."""
import types

import discord
import pytest

from cogs.tickets import Tickets
from database import db_settings, db_ticket_categories, db_ticket_panels
from emojis import NexusEmojis
from systems import ticket_panel
from systems.ticket_adopt import AdoptPanelConfirmView, AdoptPanelSelectView
from systems.ticket_category_ui import AddCategoryModal, CategoryEditView, EditPanelSelectView, _panel_text
from systems.ticket_panel import PANEL_BUTTON_PREFIX, PANEL_SELECT_ID, PanelError
from systems.ticket_settings_ui import TicketPanelModal
from tests.conftest import add_guild, query, query_one, set_premium, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]
COG = types.SimpleNamespace()


# ── Helfer ────────────────────────────────────────────────────────────────────────────────────────

async def add_category(guild, name="Support", panel_id=None) -> int:
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id, panel_id) VALUES (%s, %s, 1, %s)",
                guild.id, name, panel_id)
    return (await query_one("SELECT MAX(id) AS id FROM ticket_categories WHERE guild_id = %s", guild.id))["id"]


async def add_panel(guild, name="Support", *, message=None, title="🎫 Support", description="Klick dich rein",
                    mode="buttons") -> int:
    await query(
        """INSERT INTO ticket_panels (guild_id, name, title, description, mode, channel_id, message_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        guild.id, name, title, description, mode,
        message.channel.id if message else None, message.id if message else None,
    )
    return (await query_one("SELECT MAX(id) AS id FROM ticket_panels WHERE guild_id = %s", guild.id))["id"]


def panel_message(channel, *, title="Neues Panel", description="Neuer Text", dropdown=False, author=None):
    """Eine gepostete Nexus-Panel-Nachricht, wie Discord sie zurückliefert."""
    message = channel.add_message(author=author, embeds=[discord.Embed(title=title, description=description)])
    custom_id = PANEL_SELECT_ID if dropdown else f"{PANEL_BUTTON_PREFIX}1"
    message.components = [types.SimpleNamespace(children=[types.SimpleNamespace(custom_id=custom_id)])]
    return message


def labels(message) -> list[str]:
    view = message.view
    if view is None:
        return []
    [first, *_] = view.children
    if isinstance(first, discord.ui.Select):
        return [o.label for o in first.options]
    return [b.label for b in view.children]


async def panel_row(panel_id) -> dict:
    return await query_one("SELECT * FROM ticket_panels WHERE id = %s", panel_id)


async def category_panel(category_id):
    return (await query_one("SELECT panel_id FROM ticket_categories WHERE id = %s", category_id))["panel_id"]


@pytest.fixture
def channel(guild):
    return guild.add_text_channel("tickets")


# ── Datenbank ─────────────────────────────────────────────────────────────────────────────────────

async def test_limit_und_ein_panel_bekommt_alle_kategorien(guild):
    old = await add_category(guild, "Alt")
    first = await db_ticket_panels.create_panel(guild.id, "A", "Titel", "Text", "buttons", limit=1)
    assert await category_panel(old) == first                       # Regel „ein Panel = alles“
    assert await db_ticket_panels.create_panel(guild.id, "B", "Titel", "Text", "buttons", limit=1) is None

    new = await db_ticket_categories.create_category(guild.id, "Neu", 1)
    assert await category_panel(new) == first                       # neue Kategorie ins einzige Panel

    second = await db_ticket_panels.create_panel(guild.id, "B", "Titel", "Text", "buttons", limit=5)
    third = await db_ticket_categories.create_category(guild.id, "Dritte", 1)
    assert await category_panel(third) is None                      # bei zwei Panels: keins
    chosen = await db_ticket_categories.create_category(guild.id, "Vierte", 1, panel_id=second)
    assert await category_panel(chosen) == second
    panels = await db_ticket_panels.get_panels(guild.id)
    assert [(p["name"], p["category_ids"]) for p in panels] == [("A", [old, new]), ("B", [chosen])]


async def test_loeschen_verteilt_kategorien_nur_bei_einem_restpanel(guild):
    a, b, c = [await add_panel(guild, n) for n in "ABC"]
    in_a = await add_category(guild, "In A", a)
    deleted = await db_ticket_panels.delete_panel(a, guild.id)
    assert deleted["name"] == "A"
    assert await category_panel(in_a) is None                       # noch zwei Panels: nirgends

    await db_ticket_panels.delete_panel(b, guild.id)
    assert await category_panel(in_a) == c                          # ein Panel übrig: alle dorthin
    assert await db_ticket_panels.delete_panel(b, guild.id) is None


async def test_andere_server_bleiben_getrennt(guild, bot):
    other = await add_guild(bot)
    panel = await add_panel(guild)
    category = await add_category(guild, panel_id=panel)
    assert await db_ticket_panels.get_panel(panel, other.id) is None
    assert await db_ticket_panels.update_panel(panel, other.id, name="x") is False
    assert await db_ticket_panels.set_category_panel(category, other.id, None) == (False, None)
    assert await db_ticket_panels.delete_panel(panel, other.id) is None
    assert (await panel_row(panel))["name"] == "Support"
    assert await db_ticket_panels.update_panel(panel, guild.id, name="Support") is True   # unverändert ist kein Fehler


@pytest.mark.parametrize("fields", [
    {"name": ""}, {"name": "x" * 101}, {"title": ""}, {"title": "x" * 257}, {"description": "x" * 1001},
    {"mode": "liste"}, {"created_at": None},
])
async def test_grenzen_der_spalten(guild, fields):
    panel = await add_panel(guild)
    with pytest.raises(ValueError):
        await db_ticket_panels.update_panel(panel, guild.id, **fields)


@pytest.mark.parametrize("column", ["panel_channel_id", "panel_message_id", "panel_title", "panel_description", "panel_mode"])
async def test_alte_panel_spalten_werden_nicht_mehr_benutzt(guild, column):
    """Sie fallen nach dem Deploy weg (Schritt 2); nur die Fristen stehen noch in ticket_settings."""
    from database import db_ticket_settings
    with pytest.raises(ValueError):
        await db_ticket_settings.update_ticket_settings(guild.id, **{column: None})
    assert set(await db_ticket_settings.get_ticket_settings(guild.id)) == {"closure_timeout_hours", "deletion_delay_hours"}


async def test_dsgvo_loescht_panels(guild):
    await add_panel(guild)
    assert await db_settings.delete_guild_data([guild.id])
    assert await query("SELECT id FROM ticket_panels") == []


# ── Posten, aktualisieren, verschieben, löschen ───────────────────────────────────────────────────

async def test_posten_zeigt_nur_die_eigenen_kategorien(guild, channel):
    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    await add_category(guild, "Eins", a)
    await add_category(guild, "Zwei", b)
    await add_category(guild, "Drei", a)

    message, edited = await ticket_panel.publish_panel(guild, a, channel)
    assert not edited and labels(message) == ["Eins", "Drei"]
    assert message.embeds[0].title == "🎫 Support" and message.embeds[0].description == "Klick dich rein"
    row = await panel_row(a)
    assert (row["channel_id"], row["message_id"]) == (channel.id, message.id)

    again, edited = await ticket_panel.publish_panel(guild, a)        # ohne Kanal: dort bleiben, bearbeiten
    assert edited and again.id == message.id

    elsewhere = guild.add_text_channel("anderswo")
    moved, edited = await ticket_panel.publish_panel(guild, a, elsewhere)
    assert not edited and moved.channel is elsewhere
    assert message.id not in channel.messages                        # alte Nachricht weg


async def test_posten_fehler(guild, channel):
    empty = await add_panel(guild, "Leer")
    with pytest.raises(PanelError) as e:
        await ticket_panel.publish_panel(guild, empty, channel)
    assert e.value.code == "no_categories"

    full = await add_panel(guild, "Voll")
    await add_category(guild, panel_id=full)
    for args, code in (((full,), "no_channel"), ((9999, channel), "not_found")):
        with pytest.raises(PanelError) as e:
            await ticket_panel.publish_panel(guild, *args)
        assert e.value.code == code

    closed = guild.add_text_channel("zu", bot_denied={"send_messages"})
    with pytest.raises(PanelError) as e:
        await ticket_panel.publish_panel(guild, full, closed)
    assert e.value.code == "no_permission"


async def test_aktualisieren_und_geloeschte_nachricht(guild, channel):
    panel = await add_panel(guild)
    await add_category(guild, panel_id=panel)
    message, _ = await ticket_panel.publish_panel(guild, panel, channel)

    await db_ticket_panels.update_panel(panel, guild.id, title="Neuer Titel", mode="dropdown")
    await ticket_panel.refresh_panel(guild, panel)
    assert message.embeds[0].title == "Neuer Titel"
    assert isinstance(message.view.children[0], discord.ui.Select)

    channel.messages.pop(message.id)                                  # von Hand gelöscht
    await ticket_panel.refresh_panel(guild, panel)
    row = await panel_row(panel)
    assert row["message_id"] is None and row["title"] == "Neuer Titel"
    await ticket_panel.refresh_panel(guild, None)                     # kein Panel: nichts zu tun


async def test_kategorie_verschieben_aktualisiert_beide_panels(guild, channel):
    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    one = await add_category(guild, "Eins", a)
    two = await add_category(guild, "Zwei", a)
    await add_category(guild, "Drei", b)
    msg_a, _ = await ticket_panel.publish_panel(guild, a, channel)
    msg_b, _ = await ticket_panel.publish_panel(guild, b, channel)

    assert await ticket_panel.move_category(guild, two, b)
    assert labels(msg_a) == ["Eins"] and labels(msg_b) == ["Zwei", "Drei"]
    assert await ticket_panel.move_category(guild, one, None)
    assert labels(msg_a) == []                                        # ohne Kategorien: ohne Buttons
    assert not await ticket_panel.move_category(guild, 9999, a)


async def test_panel_loeschen_mit_nachricht(guild, channel):
    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    await add_category(guild, "Eins", a)
    await add_category(guild, "Zwei", b)
    msg_a, _ = await ticket_panel.publish_panel(guild, a, channel)
    msg_b, _ = await ticket_panel.publish_panel(guild, b, channel)

    assert await ticket_panel.delete_panel(guild, a)
    assert msg_a.id not in channel.messages
    assert labels(msg_b) == ["Eins", "Zwei"]                          # einziges Panel bekommt alle
    assert not await ticket_panel.delete_panel(guild, a)


# ── Übernehmen (Kontextmenü und Dashboard) ────────────────────────────────────────────────────────

async def test_uebernehmen_in_ein_bestehendes_panel(guild, channel):
    panel = await add_panel(guild)
    await add_category(guild, "Eins", panel)
    old, _ = await ticket_panel.publish_panel(guild, panel, channel)
    elsewhere = guild.add_text_channel("alt")
    message = panel_message(elsewhere, title="Altes Panel", description="Alter Text")

    row = await panel_row(panel)
    assert await ticket_panel.replaced_channel(guild, row, message) is channel
    assert await ticket_panel.replaced_channel(guild, row, old) is None   # dieselbe Nachricht: keine Rückfrage

    assert await ticket_panel.import_panel(guild, message, guild.me.id, panel) == panel
    assert old.id not in channel.messages
    row = await panel_row(panel)
    assert (row["channel_id"], row["message_id"], row["title"], row["description"]) == \
        (elsewhere.id, message.id, "Altes Panel", "Alter Text")
    assert labels(message) == ["Eins"]


async def test_uebernehmen_als_neues_panel(guild, channel):
    await add_category(guild, "Eins")
    message = panel_message(channel, title="Bewerbungen", dropdown=True)
    panel = await ticket_panel.import_panel(guild, message, guild.me.id, None)
    row = await panel_row(panel)
    assert (row["name"], row["title"], row["mode"], row["message_id"]) == ("Bewerbungen", "Bewerbungen", "dropdown", message.id)
    assert labels(message) == ["Eins"]                                # erstes Panel bekommt alle Kategorien

    with pytest.raises(PanelError) as e:                              # Free: 1 Panel
        await ticket_panel.import_panel(guild, panel_message(channel), guild.me.id, None)
    assert e.value.code == "limit"


async def test_nachricht_eines_anderen_panels(guild, channel):
    message = panel_message(channel)
    a = await add_panel(guild, "A", message=message)
    b = await add_panel(guild, "B")
    await ticket_panel.import_panel(guild, message, guild.me.id, b)
    assert ((await panel_row(a))["message_id"], (await panel_row(b))["message_id"]) == (None, message.id)
    assert message.id in channel.messages                             # die übernommene Nachricht bleibt


async def test_nur_nexus_panels_lassen_sich_uebernehmen(guild, bot, channel):
    panel = await add_panel(guild)
    plain = channel.add_message(embeds=[discord.Embed(title="Hallo")])
    foreign = panel_message(channel, author=guild.member)
    other_guild = await add_guild(bot)
    elsewhere = panel_message(other_guild.add_text_channel("x"), author=other_guild.me)
    for message in (plain, foreign, elsewhere):
        with pytest.raises(PanelError) as e:
            await ticket_panel.import_panel(guild, message, guild.me.id, panel)
        assert e.value.code == "not_a_panel"
    with pytest.raises(PanelError) as e:
        await ticket_panel.import_panel(guild, panel_message(channel), guild.me.id, 9999)
    assert e.value.code == "not_found"


# ── /ticket panel ─────────────────────────────────────────────────────────────────────────────────

async def run_panel_command(guild, **params) -> FakeInteraction:
    inter = FakeInteraction(guild)
    await Tickets.panel.callback(COG, inter, **params)
    return inter


def error(key, **params) -> str:
    return f"{NexusEmojis.ERROR} {t(key, **params)}"


async def test_panel_befehl_fehler(guild, channel):
    inter = await run_panel_command(guild, channel=channel)
    assert inter.sent[-1]["content"] == error("ticket_panel_no_categories")

    await add_category(guild)
    inter = await run_panel_command(guild)
    assert inter.sent[-1]["content"] == error("ticket_panel_need_channel")   # noch kein Panel, kein Kanal

    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    inter = await run_panel_command(guild, channel=channel)
    assert inter.sent[-1]["content"] == error("ticket_panel_choose")
    inter = await run_panel_command(guild, panel=9999, channel=channel)
    assert inter.sent[-1]["content"] == error("ticket_panel_not_found")
    inter = await run_panel_command(guild, panel=b, channel=channel)
    assert inter.sent[-1]["content"] == error("ticket_panel_empty")
    assert not inter.modals and a


async def test_erstes_panel_entsteht_beim_posten(guild, channel):
    await add_category(guild, "Eins")
    inter = await run_panel_command(guild, channel=channel)
    [modal] = inter.modals
    assert isinstance(modal, TicketPanelModal) and modal.panel_id is None
    modal.title_input._value, modal.desc_input._value = " Hilfe ", "Klick unten"
    submit = FakeInteraction(guild)
    await modal.on_submit(submit)

    [row] = await query("SELECT * FROM ticket_panels")
    assert (row["name"], row["title"], row["description"], row["channel_id"]) == ("Hilfe", "Hilfe", "Klick unten", channel.id)
    assert labels(channel.messages[row["message_id"]]) == ["Eins"]
    assert submit.sent[-1]["content"] == t("ticket_panel_posted", nexus_checkmark=NexusEmojis.CHECKMARK,
                                           channel=channel.mention)


async def test_panel_bearbeiten_ohne_kanal(guild, channel):
    panel = await add_panel(guild, "A")
    await add_category(guild, panel_id=panel)
    message, _ = await ticket_panel.publish_panel(guild, panel, channel)

    inter = await run_panel_command(guild)                            # ein Panel: Parameter kann leer bleiben
    [modal] = inter.modals
    assert (modal.panel_id, modal.title_input.default, modal.desc_input.default) == (panel, "🎫 Support", "Klick dich rein")
    modal.title_input._value, modal.desc_input._value = "Neu", "Neuer Text"
    submit = FakeInteraction(guild)
    await modal.on_submit(submit)
    assert message.embeds[0].title == "Neu"
    assert submit.sent[-1]["content"] == t("ticket_panel_updated", nexus_checkmark=NexusEmojis.CHECKMARK,
                                           channel=channel.mention)

    await db_ticket_panels.delete_panel(panel, guild.id)              # zwischendurch im Dashboard gelöscht
    gone = FakeInteraction(guild)
    await modal.on_submit(gone)
    assert gone.sent[-1]["content"] == error("ticket_panel_not_found")


async def test_autocomplete_mit_kanal(guild, channel):
    message = panel_message(channel)
    a = await add_panel(guild, "Support", message=message)
    b = await add_panel(guild, "Bewerbungen")
    choices = await Tickets.panel_autocomplete(COG, FakeInteraction(guild), "")
    assert [(c.name, c.value) for c in choices] == [("Support (#tickets)", a), ("Bewerbungen", b)]
    assert [c.value for c in await Tickets.panel_autocomplete(COG, FakeInteraction(guild), "bew")] == [b]


# ── Kategorien: Panel wählen und ändern ───────────────────────────────────────────────────────────

async def test_kategorie_anlegen_fragt_nur_bei_mehreren_panels(guild):
    a = await add_panel(guild, "A")
    assert AddCategoryModal(LANG, None, [await panel_row(a)]).panel_select is None
    b = await add_panel(guild, "B")
    modal = AddCategoryModal(LANG, None, await db_ticket_panels.get_panels(guild.id))
    assert [o.label for o in modal.panel_select.options] == ["A", "B"]

    guild.bot_role.permissions.update(attach_files=True)   # braucht Nexus für Ticket-Kategorien
    modal.name_input._value = "Bewerbung"
    modal.panel_select._values = [str(b)]
    await modal.on_submit(FakeInteraction(guild))
    [row] = await query("SELECT panel_id FROM ticket_categories WHERE name = 'Bewerbung'")
    assert row["panel_id"] == b

    await db_ticket_panels.delete_panel(b, guild.id)                  # zwischendurch gelöscht: ins einzige Panel
    modal.name_input._value = "Zweite"
    await modal.on_submit(FakeInteraction(guild))
    [row] = await query("SELECT panel_id FROM ticket_categories WHERE name = 'Zweite'")
    assert row["panel_id"] == a


async def test_uebersicht_und_panel_aendern(guild, channel):
    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    category = await add_category(guild, "Eins", a)
    await add_category(guild, "Zwei", a)
    msg_a, _ = await ticket_panel.publish_panel(guild, a, channel)

    cat = await db_ticket_categories.get_category(category, guild.id)
    assert _panel_text(cat, await db_ticket_panels.get_panels(guild.id), LANG) == "**A**"
    assert _panel_text({**cat, "panel_id": None}, await db_ticket_panels.get_panels(guild.id), LANG) == t("ticket_edit_no_panel")
    assert _panel_text(cat, [await panel_row(a)], LANG) is None       # ein Panel: kein Feld
    single = CategoryEditView(category, LANG)
    assert single.panel_btn not in single.children

    hub = CategoryEditView(category, LANG, multi_panel=True)
    assert hub.panel_btn in hub.children
    picker = EditPanelSelectView(category, LANG, hub, await db_ticket_panels.get_panels(guild.id), a)
    assert [(o.label, o.default) for o in picker.select_panel.options] == [("A", True), ("B", False)]
    picker.select_panel._values = [str(b)]
    inter = FakeInteraction(guild)
    await picker.select_panel.callback(inter)
    assert await category_panel(category) == b
    assert labels(msg_a) == ["Zwei"]                                  # altes Panel ohne die Kategorie
    embed = inter.edits[-1]["embed"]
    assert inter.edits[-1]["content"] is None
    assert [f.value for f in embed.fields if f.name == t("ticket_edit_panel_field")] == ["**B**"]


# ── Kontextmenü „Use as ticket panel“ ─────────────────────────────────────────────────────────────

async def use_as_panel(guild, message) -> FakeInteraction:
    inter = FakeInteraction(guild)
    await Tickets.use_as_ticket_panel(COG, inter, message)
    return inter


def imported_text() -> str:
    return t("ticket_panel_imported", nexus_checkmark=NexusEmojis.CHECKMARK)


async def test_kontextmenue_ohne_panel_legt_das_erste_an(guild, channel):
    await add_category(guild, "Eins")
    message = panel_message(channel, title="Support")
    inter = await use_as_panel(guild, message)
    assert inter.edits[-1]["content"] == imported_text()
    [row] = await query("SELECT * FROM ticket_panels")
    assert (row["name"], row["message_id"]) == ("Support", message.id)

    inter = await use_as_panel(guild, message)                        # dieselbe Nachricht nochmal: keine Rückfrage
    assert inter.edits[-1]["content"] == imported_text()


async def test_kontextmenue_fragt_vor_dem_loeschen(guild, channel):
    panel = await add_panel(guild)
    await add_category(guild, "Eins", panel)
    old, _ = await ticket_panel.publish_panel(guild, panel, channel)
    message = panel_message(guild.add_text_channel("neu"))

    inter = await use_as_panel(guild, message)
    prompt = inter.edits[-1]
    assert prompt["content"] == f"{NexusEmojis.WARNING} " + t("ticket_panel_import_confirm", channel=channel.mention)
    view = prompt["view"]
    assert isinstance(view, AdoptPanelConfirmView)
    assert old.id in channel.messages and (await panel_row(panel))["message_id"] == old.id   # noch nichts passiert

    cancel = FakeInteraction(guild)
    await view.cancel_btn.callback(cancel)
    assert cancel.edits[-1] == {"content": t("ticket_panel_import_cancelled"), "view": None}
    assert old.id in channel.messages

    view = (await use_as_panel(guild, message)).edits[-1]["view"]
    confirm = FakeInteraction(guild)
    await view.confirm_btn.callback(confirm)
    assert confirm.edits[-1]["content"] == imported_text()
    assert old.id not in channel.messages and (await panel_row(panel))["message_id"] == message.id


async def test_kontextmenue_bei_mehreren_panels(guild, channel):
    a = await add_panel(guild, "Support", message=panel_message(channel))
    b = await add_panel(guild, "Bewerbungen")
    await add_category(guild, "Eins", b)
    message = panel_message(channel, title="Alt")

    inter = await use_as_panel(guild, message)
    assert inter.edits[-1]["content"] == t("ticket_panel_import_choose")
    view = inter.edits[-1]["view"]
    assert isinstance(view, AdoptPanelSelectView)
    assert [(o.label, o.value) for o in view.select_panel.options] == [("Support (#tickets)", str(a)), ("Bewerbungen", str(b))]

    view.select_panel._values = [str(b)]
    pick = FakeInteraction(guild)
    await view.select_panel.callback(pick)                           # B hat noch keine Nachricht: keine Rückfrage
    assert pick.edits[-1]["content"] == imported_text()
    assert (await panel_row(b))["message_id"] == message.id and labels(message) == ["Eins"]


async def test_kontextmenue_ohne_panel_nachricht(guild, channel):
    inter = await use_as_panel(guild, channel.add_message(embeds=[discord.Embed(title="Hallo")]))
    assert inter.edits[-1]["content"] == error("ticket_panel_not_a_panel")
    assert await query("SELECT id FROM ticket_panels") == []


async def test_premium_zeigt_panels_als_vorteil(guild):
    from systems.premium_ui import PERK_LIMITS
    assert ("ticket_panels", "premium_perk_ticket_panels") in [(key, text) for key, text, *_ in PERK_LIMITS]
    await set_premium(guild)
    assert await db_ticket_panels.create_panel(guild.id, "A", "T", "", "buttons", limit=5)


# ── Befehlsgruppe /ticket ─────────────────────────────────────────────────────────────────────────

SUBCOMMANDS = {"category-add": "cmd_add_category_desc", "category-edit": "cmd_edit_category_desc",
               "panel": "cmd_ticket_panel_desc", "settings": "cmd_ticket_settings_desc"}


def ticket_group() -> discord.app_commands.Group:
    [group] = [c for c in Tickets.__cog_app_commands__ if c.name == "ticket"]
    return group


def test_gruppe_fuer_verwaltung_und_force_close_bleibt_einzeln():
    group = ticket_group()
    assert sorted(c.name for c in group.commands) == sorted(SUBCOMMANDS)
    assert group.default_permissions == discord.Permissions(manage_guild=True) and group.guild_only
    top_level = {c.name for c in Tickets.__cog_app_commands__}
    assert top_level == {"ticket", "force_close"}                    # alte Namen sind weg
    [force_close] = [c for c in Tickets.__cog_app_commands__ if c.name == "force_close"]
    assert force_close.default_permissions == discord.Permissions(moderate_members=True)
    panel = next(c for c in group.commands if c.name == "panel")
    options = {o["name"]: o for o in panel.to_dict(discord.app_commands.CommandTree(
        discord.Client(intents=discord.Intents.none())))["options"]}
    assert options["panel"]["autocomplete"] and not options["panel"]["required"]
    assert not options["channel"]["required"]


@pytest.mark.parametrize("name", sorted(SUBCOMMANDS))
async def test_nur_mit_ticket_modul(guild, name):
    await query("UPDATE guild_settings SET modules = '{\"tickets\": false}' WHERE guild_id = %s", guild.id)
    inter = FakeInteraction(guild)
    command = next(c for c in ticket_group().commands if c.name == name)
    assert not await command.checks[0](inter)
    assert inter.sent[0]["ephemeral"] is True


def test_beschreibungen_und_hilfe_in_allen_sprachen():
    from cogs.help import MODULE_INFO
    from translations import COMMAND_LOCALES
    for lang, texts in COMMAND_LOCALES.items():
        for key in ("cmd_ticket_desc", "cmd_ticket_panel_panel_desc", "cmd_ticket_panel_channel_desc", *SUBCOMMANDS.values()):
            assert 0 < len(texts[key]) <= 100, (lang, key)          # Discord erlaubt höchstens 100 Zeichen
    help_commands = MODULE_INFO["Tickets"]["commands"]
    assert set(help_commands) == {f"ticket {n}" for n in SUBCOMMANDS} | {"force_close"}
    for lang, texts in TRANSLATIONS.items():
        for value in texts.values():
            for old in ("/add_category", "/edit_category", "/ticket_panel", "/ticket_settings"):
                assert old not in value, (lang, old)


async def test_hilfe_findet_die_unterbefehle(guild, bot):
    from cogs.help import Help
    await query("UPDATE guild_settings SET modules = '{\"tickets\": true}' WHERE guild_id = %s", guild.id)
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in Tickets.__cog_app_commands__:
        bot.tree.add_command(command)
    inter = FakeInteraction(guild)
    inter.locale = discord.Locale.german
    await Help.help.callback(Help(bot), inter)
    text = inter.sent[0]["view"]._module_embed("Tickets").description
    assert f"`/ticket category-edit` — {t('help_cmd_edit_category')}" in text
    assert f"`/ticket panel` — {t('help_cmd_ticket_panel')}" in text
    assert f"`/force_close` — {t('help_cmd_force_close')}" in text
