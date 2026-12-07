"""Eigene Willkommens- und Boost-Nachrichten in greeting_messages (database/db_greetings.py) und die
Dashboard-Aktionen welcome/* und boosts/* (dashboard/greeting_messages.py)."""
import pytest

from database import db_greetings, db_settings
from tests.conftest import add_guild, query, set_premium, t
from tests.fakes import FakeGuild

# Dashboard-Modul → Art in greeting_messages
AREAS = [("welcome", "welcome"), ("boosts", "boost")]
IDS = [a[0] for a in AREAS]


async def texts(guild_id: int, kind: str) -> list[str]:
    return [m["message"] for m in await db_greetings.get_messages(guild_id, kind)]


# ── Datenbank ───────────────────────────────────────────────────────────────────────────────────

async def test_arten_sind_getrennt(guild):
    w = await db_greetings.add_message(guild.id, "welcome", "Hallo")
    b = await db_greetings.add_message(guild.id, "boost", "Danke")
    assert await texts(guild.id, "welcome") == ["Hallo"]
    assert await texts(guild.id, "boost") == ["Danke"]
    assert await texts(guild.id, "goodbye") == []
    assert (await db_greetings.count_messages(guild.id, "welcome"), await db_greetings.count_messages(guild.id, "boost")) == (1, 1)

    # Eine id der anderen Art lässt sich weder ändern noch löschen
    assert not await db_greetings.update_message(guild.id, "welcome", b, "Gekapert")
    assert not await db_greetings.delete_message(guild.id, "welcome", b)
    assert await texts(guild.id, "boost") == ["Danke"]

    assert await db_greetings.update_message(guild.id, "welcome", w, "Servus")
    assert await db_greetings.delete_message(guild.id, "boost", b)
    assert (await texts(guild.id, "welcome"), await texts(guild.id, "boost")) == (["Servus"], [])


async def test_andere_server_bleiben_unberuehrt(bot, guild):
    other = await add_guild(bot)
    mine = await db_greetings.add_message(guild.id, "welcome", "Meins")
    await db_greetings.add_message(other.id, "welcome", "Fremd")
    assert not await db_greetings.update_message(other.id, "welcome", mine, "Gekapert")
    assert not await db_greetings.delete_message(other.id, "welcome", mine)
    assert await texts(guild.id, "welcome") == ["Meins"]
    assert await texts(other.id, "welcome") == ["Fremd"]


async def test_reihenfolge_bei_gleicher_zeit_nach_id(guild):
    ids = [await db_greetings.add_message(guild.id, "boost", text) for text in ("A", "B", "C")]
    await query("UPDATE greeting_messages SET created_at = '2026-01-01 12:00:00' WHERE guild_id = %s", guild.id)
    # Rückwärts eingefügte ids gleicher Zeit dürfen nicht durcheinandergeraten
    await query("UPDATE greeting_messages SET id = id + 100 WHERE id = %s", ids[0])
    assert await texts(guild.id, "boost") == ["B", "C", "A"]


async def test_aeltere_nachricht_zuerst(guild):
    await db_greetings.add_message(guild.id, "welcome", "Neu")
    old = await db_greetings.add_message(guild.id, "welcome", "Alt")
    await query("UPDATE greeting_messages SET created_at = '2020-01-01' WHERE id = %s", old)
    assert await texts(guild.id, "welcome") == ["Alt", "Neu"]


async def test_anlegen_ohne_einstellungen_legt_server_an():
    g = FakeGuild()   # noch keine Zeile in guild_settings (Fremdschlüssel)
    await db_greetings.add_message(g.id, "welcome", "Hallo")
    assert await texts(g.id, "welcome") == ["Hallo"]
    assert await query("SELECT guild_id FROM guild_settings WHERE guild_id = %s", g.id) == [{"guild_id": g.id}]


async def test_unbekannte_art(guild):
    for call in (
        db_greetings.get_messages(guild.id, "geburtstag"),
        db_greetings.count_messages(guild.id, "geburtstag"),
        db_greetings.add_message(guild.id, "geburtstag", "x"),
        db_greetings.update_message(guild.id, "geburtstag", 1, "x"),
        db_greetings.delete_message(guild.id, "geburtstag", 1),
    ):
        with pytest.raises(ValueError):
            await call


async def test_server_loeschen_entfernt_nachrichten_und_aussehen(guild):
    await db_greetings.add_message(guild.id, "welcome", "Hallo")
    await db_greetings.set_style(guild.id, "welcome", style="text", title="Alt")
    await db_greetings.set_style(guild.id, "goodbye", title="Tschüss")
    assert (await db_greetings.get_style(guild.id, "welcome"))["title"] == "Alt"   # liegt jetzt im Cache

    assert await db_settings.delete_guild_data([guild.id])
    assert await query("SELECT id FROM greeting_messages WHERE guild_id = %s", guild.id) == []
    assert await query("SELECT kind FROM greeting_settings WHERE guild_id = %s", guild.id) == []

    # Sofort neu eingeladen: keine alten Einstellungen aus dem Cache
    await db_settings.get_or_create_guild(guild.id)
    assert await db_greetings.get_style(guild.id, "welcome") == db_greetings.DEFAULTS
    assert await db_greetings.get_style(guild.id, "goodbye") == db_greetings.DEFAULTS


async def test_fremdschluessel_loescht_mit(guild):
    await db_greetings.add_message(guild.id, "boost", "Danke")
    await query("DELETE FROM guild_settings WHERE guild_id = %s", guild.id)
    assert await query("SELECT id FROM greeting_messages WHERE guild_id = %s", guild.id) == []


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("module, kind", AREAS, ids=IDS)
async def test_dashboard_ablauf(dash, guild, module, kind):
    data = await dash.ok(module, "list")
    assert data == {"messages": [], "limit_free": 1, "limit_premium": 5}

    added = await dash.ok(module, "add-message", {"message": "  Hallo {user}  "})
    assert added["message"] == "Hallo {user}"
    assert await texts(guild.id, kind) == ["Hallo {user}"]

    edited = await dash.ok(module, "edit-message", {"message_id": added["id"], "message": "Servus"})
    assert edited == {"id": added["id"], "message": "Servus"}
    assert (await dash.ok(module, "list"))["messages"] == [{"id": added["id"], "message": "Servus"}]

    assert await dash.ok(module, "delete-message", {"message_id": added["id"]}) == {"id": added["id"]}
    assert (await dash.ok(module, "list"))["messages"] == []


@pytest.mark.parametrize("module, kind", AREAS, ids=IDS)
async def test_dashboard_limit(dash, guild, module, kind):
    await dash.ok(module, "add-message", {"message": "Eins"})
    assert await dash.error(module, "add-message", {"message": "Zwei"}) == t("dash_err_msg_limit", limit=1)
    await set_premium(guild)
    for i in range(4):
        await dash.ok(module, "add-message", {"message": f"Mehr {i}"})
    assert await dash.error(module, "add-message", {"message": "Zu viel"}) == t("dash_err_msg_limit", limit=5)
    assert len(await texts(guild.id, kind)) == 5


@pytest.mark.parametrize("module, kind", AREAS, ids=IDS)
async def test_dashboard_limit_zaehlt_nur_eigene_art(dash, guild, module, kind):
    other = "boost" if kind == "welcome" else "welcome"
    await db_greetings.add_message(guild.id, other, "Andere Art")
    await dash.ok(module, "add-message", {"message": "Eigene"})


@pytest.mark.parametrize("module", IDS)
@pytest.mark.parametrize("message, error", [
    ("", "dash_err_msg_empty"),
    ("   ", "dash_err_msg_empty"),
    ("x" * 1001, "dash_err_msg_too_long"),
])
async def test_dashboard_text_pruefen(dash, guild, module, message, error):
    assert await dash.error(module, "add-message", {"message": message}) == t(error)
    mid = (await dash.ok(module, "add-message", {"message": "Ok"}))["id"]
    assert await dash.error(module, "edit-message", {"message_id": mid, "message": message}) == t(error)


@pytest.mark.parametrize("module, kind", AREAS, ids=IDS)
async def test_dashboard_fremde_nachricht_nicht_gefunden(dash, guild, bot, module, kind):
    other = "boost" if kind == "welcome" else "welcome"
    other_kind = await db_greetings.add_message(guild.id, other, "Andere Art")
    other_guild = await db_greetings.add_message((await add_guild(bot)).id, kind, "Anderer Server")
    for mid in (other_kind, other_guild, 999_999):
        assert await dash.error(module, "edit-message", {"message_id": mid, "message": "X"}) == t("dash_err_message_not_found")
        assert await dash.error(module, "delete-message", {"message_id": mid}) == t("dash_err_message_not_found")
    assert await texts(guild.id, other) == ["Andere Art"]


@pytest.mark.parametrize("module, kind", AREAS, ids=IDS)
async def test_dashboard_eigenes_limit_je_bereich(dash, guild, module, kind):
    limit_key = "welcome_messages" if kind == "welcome" else "boost_messages"
    await query("INSERT INTO guild_limit_overrides (guild_id, feature_key, limit_value) VALUES (%s, %s, 2)", guild.id, limit_key)
    other = "boosts" if module == "welcome" else "welcome"
    await dash.ok(module, "add-message", {"message": "Eins"})
    await dash.ok(module, "add-message", {"message": "Zwei"})
    assert await dash.error(module, "add-message", {"message": "Drei"}) == t("dash_err_msg_limit", limit=2)
    await dash.ok(other, "add-message", {"message": "Eins"})
    assert await dash.error(other, "add-message", {"message": "Zwei"}) == t("dash_err_msg_limit", limit=1)


async def test_support_uebersicht_zeigt_boost_nachrichten(guild):
    from cogs.support import _format_boosts
    await db_greetings.add_message(guild.id, "welcome", "Hallo")
    assert (await _format_boosts(guild, guild.id)).description == "No boost messages configured."
    mid = await db_greetings.add_message(guild.id, "boost", "Danke")
    embed = await _format_boosts(guild, guild.id)
    assert [(f.name, f.value) for f in embed.fields] == [(f"ID {mid}", "Danke")]
