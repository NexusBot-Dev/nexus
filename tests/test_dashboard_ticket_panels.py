"""Ticket-Panels im Dashboard (dashboard/tickets.py): list-panels, save-panel, post-panel, delete-panel,
set-category-panel, import-panel, panel_id in list-categories und create-category, get-settings ohne Panel."""
import pytest

from tests.conftest import add_guild, query, set_premium, t
from tests.test_ticket_panels import add_category, add_panel, labels, panel_message, panel_row

T = "tickets"


def payload(**changes) -> dict:
    return {"name": "Support", "title": "🎫 Support", "description": "Klick unten", "mode": "buttons", **changes}


@pytest.fixture
def channel(guild):
    return guild.add_text_channel("tickets")


async def test_leere_liste_mit_limits(dash):
    data = await dash.ok(T, "list-panels")
    assert data["panels"] == []
    assert (data["limit_free"], data["limit_premium"], data["premium_active"]) == (1, 5, False)
    assert data["modes"] == ["buttons", "dropdown"]
    assert data["limits"] == {"name": 100, "title": 256, "description": 1000}


async def test_anlegen_posten_bearbeiten_loeschen(dash, guild, channel):
    first_category = await add_category(guild, "Eins")
    a = await dash.ok(T, "save-panel", payload(name="  Support "))
    assert (a["name"], a["category_ids"], a["message_id"]) == ("Support", [first_category], None)
    assert await dash.error(T, "save-panel", payload(name="Zwei")) == t("dash_err_ticket_panel_limit", limit=1)

    await set_premium(guild)
    b = await dash.ok(T, "save-panel", payload(name="Bewerbungen", mode="dropdown"))
    assert b["category_ids"] == []
    assert await dash.error(T, "post-panel", {"panel_id": b["id"], "channel_id": str(channel.id)}) == \
        t("dash_err_ticket_panel_no_categories")
    assert await dash.error(T, "post-panel", {"panel_id": a["id"]}) == t("dash_err_ticket_panel_no_channel")

    await dash.ok(T, "set-category-panel", {"category_id": first_category, "panel_id": b["id"]})
    posted = await dash.ok(T, "post-panel", {"panel_id": b["id"], "channel_id": str(channel.id)})
    assert (posted["channel_id"], posted["edited"], posted["category_ids"]) == (str(channel.id), False, [first_category])
    message = channel.messages[int(posted["message_id"])]
    assert labels(message) == ["Eins"]

    changed = await dash.ok(T, "save-panel", payload(panel_id=b["id"], name="Bewerbungen", title="Neu"))
    assert (changed["title"], changed["message_id"]) == ("Neu", posted["message_id"])
    assert message.embeds[0].title == "Neu"                           # gepostete Nachricht gleich mit
    again = await dash.ok(T, "post-panel", {"panel_id": b["id"]})
    assert again["edited"] is True

    await dash.ok(T, "delete-panel", {"panel_id": b["id"]})
    assert message.id not in channel.messages
    [left] = (await dash.ok(T, "list-panels"))["panels"]
    assert (left["id"], left["category_ids"]) == (a["id"], [first_category])   # einziges Panel bekommt alle
    assert await dash.error(T, "delete-panel", {"panel_id": b["id"]}) == t("dash_err_ticket_panel_not_found")


async def test_nach_premium_bleiben_alle_panels(dash, guild):
    await set_premium(guild)
    a = await dash.ok(T, "save-panel", payload(name="A"))
    await dash.ok(T, "save-panel", payload(name="B"))
    await set_premium(guild, False)
    assert len((await dash.ok(T, "list-panels"))["panels"]) == 2
    assert (await dash.ok(T, "save-panel", payload(panel_id=a["id"], name="A2")))["name"] == "A2"
    assert await dash.error(T, "save-panel", payload(name="C")) == t("dash_err_ticket_panel_limit", limit=1)


@pytest.mark.parametrize("changes, key, params", [
    ({"name": " "}, "dash_err_ticket_panel_name_invalid", {"max": 100}),
    ({"name": "x" * 101}, "dash_err_ticket_panel_name_invalid", {"max": 100}),
    ({"title": ""}, "dash_err_ticket_panel_text_required", {}),
    ({"description": ""}, "dash_err_ticket_panel_text_required", {}),
    ({"title": "x" * 257}, "dash_err_ticket_panel_text_too_long", {}),
    ({"description": "x" * 1001}, "dash_err_ticket_panel_text_too_long", {}),
])
async def test_pruefung(dash, changes, key, params):
    assert await dash.error(T, "save-panel", payload(**changes)) == t(key, **params)
    assert await query("SELECT id FROM ticket_panels") == []


async def test_ungueltige_darstellung_und_ids(dash, guild):
    await dash.error(T, "save-panel", payload(mode="liste"))
    panel = await add_panel(guild)
    for action, extra in (("post-panel", {}), ("delete-panel", {}), ("save-panel", payload())):
        await dash.error(T, action, {**extra, "panel_id": "abc"})
    await dash.error(T, "set-category-panel", {"category_id": "x", "panel_id": panel})
    await dash.error(T, "post-panel", {"panel_id": panel, "channel_id": "kanal"})
    assert await dash.error(T, "post-panel", {"panel_id": panel, "channel_id": "123"}) == t("dash_err_channel_gone")


async def test_fremde_server_bleiben_getrennt(dash, guild, bot):
    other = await add_guild(bot)
    foreign = await add_panel(other, "Fremd")
    category = await add_category(guild)
    not_found = t("dash_err_ticket_panel_not_found")
    assert await dash.error(T, "save-panel", payload(panel_id=foreign)) == not_found
    assert await dash.error(T, "post-panel", {"panel_id": foreign}) == not_found
    assert await dash.error(T, "delete-panel", {"panel_id": foreign}) == not_found
    assert await dash.error(T, "set-category-panel", {"category_id": category, "panel_id": foreign}) == not_found
    assert await dash.error(T, "import-panel", {"panel_id": foreign, "link": "x"}) == not_found
    assert (await panel_row(foreign))["name"] == "Fremd"
    assert (await dash.ok(T, "list-panels"))["panels"] == []


async def test_kategorien_zuordnen_und_anlegen(dash, guild):
    guild.bot_role.permissions.update(attach_files=True)
    a, b = await add_panel(guild, "A"), await add_panel(guild, "B")
    created = await dash.ok(T, "create-category", {"name": "Bewerbung", "panel_id": b})
    assert created["panel_id"] == b
    unassigned = await dash.ok(T, "create-category", {"name": "Lose"})
    assert unassigned["panel_id"] is None                             # zwei Panels: ohne Angabe in keins
    assert await dash.error(T, "create-category", {"name": "X", "panel_id": 9999}) == t("dash_err_ticket_panel_not_found")

    await dash.ok(T, "set-category-panel", {"category_id": unassigned["id"], "panel_id": a})
    await dash.ok(T, "set-category-panel", {"category_id": created["id"], "panel_id": None})
    categories = {c["name"]: c["panel_id"] for c in (await dash.ok(T, "list-categories"))["categories"]}
    assert categories == {"Bewerbung": None, "Lose": a}
    assert await dash.error(T, "set-category-panel", {"category_id": 9999, "panel_id": a}) == \
        t("dash_err_ticket_category_not_found")


async def test_uebernehmen_per_link(dash, guild, bot, channel):
    category = await add_category(guild, "Eins")
    old = panel_message(channel, title="Erstes")
    new = await dash.ok(T, "import-panel", {"link": old.jump_url})        # ohne panel_id: neues Panel
    assert (new["name"], new["message_id"], new["category_ids"]) == ("Erstes", str(old.id), [category])
    assert labels(old) == ["Eins"]

    replacement = panel_message(guild.add_text_channel("neu"), title="Zweites")
    assert await dash.error(T, "import-panel", {"link": replacement.jump_url}) == t("dash_err_ticket_panel_limit", limit=1)
    swapped = await dash.ok(T, "import-panel", {"link": replacement.jump_url, "panel_id": new["id"]})
    assert (swapped["id"], swapped["title"], swapped["message_id"]) == (new["id"], "Zweites", str(replacement.id))
    assert old.id not in channel.messages                             # bisherige Nachricht des Panels gelöscht

    other = await add_guild(bot)
    foreign = panel_message(other.add_text_channel("x"), author=other.me)
    assert await dash.error(T, "import-panel", {"link": foreign.jump_url}) == t("dash_err_ticket_link_other_server")
    plain = channel.add_message()
    assert await dash.error(T, "import-panel", {"link": plain.jump_url}) == t("dash_err_ticket_panel_not_a_panel")


async def test_einstellungen_ohne_panel(dash):
    data = await dash.ok(T, "get-settings")
    assert set(data) == {"closure_timeout_hours", "deletion_delay_hours", "closure_options", "deletion_options"}
