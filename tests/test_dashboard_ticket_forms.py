"""Ticket-Formulare im Dashboard (dashboard/tickets.py): list-forms, get-form, save-form, delete-form,
set-category-form und form_id in list-categories."""
import pytest

from tests.conftest import add_guild, query, query_one, run, set_premium, t

T = "tickets"
FIELDS = [
    {"type": "short", "label": "Ingame-Name"},
    {"type": "select", "label": "Plattform", "options": [{"label": "PC"}, {"label": "Konsole"}], "max_values": 2},
]


def payload(**changes) -> dict:
    return {"name": "Bewerbung", "title": "Bewerbung als Mod", "fields": FIELDS, **changes}


async def add_category(guild, name="Support") -> int:
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, %s, 1)", guild.id, name)
    return (await query_one("SELECT MAX(id) AS id FROM ticket_categories WHERE guild_id = %s", guild.id))["id"]


@pytest.fixture
def category(guild):
    return run(add_category(guild))


async def test_leere_liste_mit_limits(dash):
    data = await dash.ok(T, "list-forms")
    assert data["forms"] == []
    assert (data["limit_free"], data["limit_premium"], data["premium_active"]) == (1, 10, False)
    assert data["field_types"][:2] == ["short", "paragraph"] and "file" in data["field_types"]
    assert data["limits"]["fields"] == 5 and data["limits"]["option_count"]["radio"] == [2, 10]


async def test_anlegen_lesen_bearbeiten(dash, category):
    form = await dash.ok(T, "save-form", payload(name="  Bewerbung "))
    assert (form["name"], form["title"]) == ("Bewerbung", "Bewerbung als Mod")
    assert [(f["type"], f["label"], f["max_values"]) for f in form["fields"]] == [("short", "Ingame-Name", None),
                                                                                 ("select", "Plattform", 2)]
    assert form["fields"][1]["options"] == [{"label": "PC", "description": None}, {"label": "Konsole", "description": None}]
    assert await dash.ok(T, "get-form", {"form_id": form["id"]}) == form

    changed = await dash.ok(T, "save-form", payload(form_id=form["id"], title="Neu", fields=FIELDS[:1]))
    assert (changed["id"], changed["title"], len(changed["fields"])) == (form["id"], "Neu", 1)
    await dash.ok(T, "set-category-form", {"category_id": category, "form_id": form["id"]})
    [listed] = (await dash.ok(T, "list-forms"))["forms"]
    assert listed == {"id": form["id"], "name": "Bewerbung", "title": "Neu", "field_count": 1, "category_ids": [category]}
    [cat] = (await dash.ok(T, "list-categories"))["categories"]
    assert cat["form_id"] == form["id"]


async def test_fehler_mit_nummer_des_felds(dash):
    fields = [FIELDS[0], {"type": "radio", "label": "Nur eine", "options": [{"label": "A"}]}]
    assert await dash.error(T, "save-form", payload(fields=fields)) == \
        t("dash_err_ticket_form_options_count", field=2, min=2, max=10)
    assert await dash.error(T, "save-form", payload(title="")) == t("dash_err_ticket_form_title_invalid")
    assert await query("SELECT id FROM ticket_forms") == []


async def test_limit_free_und_premium(dash, guild):
    await dash.ok(T, "save-form", payload())
    assert await dash.error(T, "save-form", payload(name="Zweites")) == t("dash_err_ticket_form_limit", limit=1)
    await set_premium(guild)
    for i in range(9):
        await dash.ok(T, "save-form", payload(name=f"Formular {i}"))
    assert await dash.error(T, "save-form", payload(name="Elftes")) == t("dash_err_ticket_form_limit", limit=10)


async def test_nach_premium_laufen_alle_weiter(dash, guild, category):
    await set_premium(guild)
    forms = [await dash.ok(T, "save-form", payload(name=f"F{i}")) for i in range(3)]
    await set_premium(guild, active=False)
    # Bestehende bleiben, lassen sich bearbeiten und zuweisen – nur neue gehen nicht
    await dash.ok(T, "save-form", payload(form_id=forms[2]["id"], name="Geändert"))
    await dash.ok(T, "set-category-form", {"category_id": category, "form_id": forms[2]["id"]})
    assert await dash.error(T, "save-form", payload(name="Neu")) == t("dash_err_ticket_form_limit", limit=1)
    assert len((await dash.ok(T, "list-forms"))["forms"]) == 3


async def test_zuweisen_und_zuruecksetzen(dash, category):
    form = await dash.ok(T, "save-form", payload())
    assert await dash.ok(T, "set-category-form", {"category_id": category, "form_id": form["id"]}) == \
        {"category_id": category, "form_id": form["id"]}
    # derselbe Wert noch einmal ist kein Fehler
    await dash.ok(T, "set-category-form", {"category_id": category, "form_id": form["id"]})
    await dash.ok(T, "set-category-form", {"category_id": category, "form_id": None})
    assert (await query_one("SELECT form_id FROM ticket_categories WHERE id = %s", category))["form_id"] is None


async def test_loeschen_setzt_kategorie_auf_standardfrage(dash, category):
    form = await dash.ok(T, "save-form", payload())
    await dash.ok(T, "set-category-form", {"category_id": category, "form_id": form["id"]})
    assert await dash.ok(T, "delete-form", {"form_id": form["id"]}) == {"id": form["id"]}
    assert (await query_one("SELECT form_id FROM ticket_categories WHERE id = %s", category))["form_id"] is None
    assert await dash.error(T, "get-form", {"form_id": form["id"]}) == t("dash_err_ticket_form_not_found")


async def test_fremde_server_bleiben_getrennt(dash, guild, bot, category):
    other = await add_guild(bot)
    other_category = await add_category(other, "Fremd")
    foreign = await dash.ok(T, "save-form", payload(name="Fremdes"), guild=other)
    own = await dash.ok(T, "save-form", payload())
    not_found = t("dash_err_ticket_form_not_found")

    assert await dash.error(T, "get-form", {"form_id": foreign["id"]}) == not_found
    assert await dash.error(T, "save-form", payload(form_id=foreign["id"])) == not_found
    assert await dash.error(T, "delete-form", {"form_id": foreign["id"]}) == not_found
    assert await dash.error(T, "set-category-form", {"category_id": category, "form_id": foreign["id"]}) == not_found
    assert await dash.error(T, "set-category-form", {"category_id": other_category, "form_id": own["id"]}) == \
        t("dash_err_ticket_category_not_found")
    assert (await query_one("SELECT name FROM ticket_forms WHERE id = %s", foreign["id"]))["name"] == "Fremdes"
    assert (await query_one("SELECT form_id FROM ticket_categories WHERE id = %s", other_category))["form_id"] is None
    assert [f["name"] for f in (await dash.ok(T, "list-forms"))["forms"]] == ["Bewerbung"]


@pytest.mark.parametrize("bad", [{"form_id": "abc"}, {"form_id": -1}, {"form_id": [1]}])
async def test_kaputte_ids(dash, bad):
    assert await dash.error(T, "get-form", bad) == t("dash_err_invalid_request")
