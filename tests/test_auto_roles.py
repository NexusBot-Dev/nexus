"""Auto-Rollen beim Beitritt (cogs/auto_roles.py, systems/auto_roles.py, dashboard/auto_roles.py)."""
import discord
import pytest

from cogs.auto_roles import AutoRoles, AutoRolesView
from database import db_auto_roles, db_settings
from systems.health_checks import get_guild_issues
from tests.conftest import query, run, set_premium, t
from tests.fakes import FakeInteraction, FakeMember
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]


@pytest.fixture
def ar(guild, bot):
    """Modul an; „Neu“ und „Info“ für Mitglieder, „Bot-Rolle“ für Bots (alle unter Nexus auf Position 8)."""
    run(db_settings.set_module(guild.id, "auto_roles", True))
    guild.neu = guild.add_role("Neu", 2)
    guild.info = guild.add_role("Info", 3)
    guild.botrolle = guild.add_role("Bot-Rolle", 4)
    run(db_auto_roles.set_role_ids(guild.id, "members", [guild.neu.id, guild.info.id]))
    run(db_auto_roles.set_role_ids(guild.id, "bots", [guild.botrolle.id]))
    guild.cog = AutoRoles(bot)
    return guild


def join(guild, name="neuling", *, bot=False, pending=False) -> FakeMember:
    member = FakeMember(guild, name, [], bot=bot)
    member.pending = pending
    guild.members_by_id[member.id] = member
    return member


def role_names(member) -> set[str]:
    return {r.name for r in member.roles if not r.is_default()}


# ── Beitritt ────────────────────────────────────────────────────────────────────────────────────

async def test_mitglied_bekommt_seine_rollen(ar):
    member = join(ar)
    await ar.cog.on_member_join(member)
    assert role_names(member) == {"Neu", "Info"}
    [call] = [c for c in ar.calls if c[0] == "member.add_roles"]
    assert call[2] == [ar.neu.id, ar.info.id]   # ein einziger API-Aufruf


async def test_bot_bekommt_nur_die_bot_rollen(ar):
    bot_member = join(ar, "anderer-bot", bot=True)
    await ar.cog.on_member_join(bot_member)
    assert role_names(bot_member) == {"Bot-Rolle"}


async def test_modul_aus_keine_rollen(ar):
    await db_settings.set_module(ar.id, "auto_roles", False)
    member = join(ar)
    await ar.cog.on_member_join(member)
    assert role_names(member) == set()


async def test_standard_ist_aus(ar):
    await query("UPDATE guild_settings SET modules = %s WHERE guild_id = %s", '{"moderation": true}', ar.id)
    db_settings._settings_cache.clear()
    member = join(ar)
    await ar.cog.on_member_join(member)
    assert role_names(member) == set()


async def test_wartet_bis_die_regeln_akzeptiert_sind(ar):
    """Eine Rolle würde das Mitgliedschafts-Screening überspringen — erst nach dem Akzeptieren vergeben."""
    member = join(ar, pending=True)
    await ar.cog.on_member_join(member)
    assert role_names(member) == set()

    before = FakeMember(ar, member.name, [], id=member.id)
    before.pending = True
    member.pending = False
    await ar.cog.on_member_update(before, member)
    assert role_names(member) == {"Neu", "Info"}


async def test_andere_mitglieder_updates_vergeben_nichts(ar):
    member = join(ar)
    before = FakeMember(ar, member.name, [], id=member.id)   # nicht pending → nicht pending: z. B. Nickname
    await ar.cog.on_member_update(before, member)
    assert role_names(member) == set()


async def test_nicht_vergebbare_rollen_werden_uebersprungen(ar):
    """Über Nexus, inzwischen mit Mod-Rechten oder gelöscht: die übrigen kommen trotzdem."""
    hoch = ar.add_role("Hoch", 9)
    gefaehrlich = ar.add_role("Gefährlich", 1, ban_members=True)   # Rechte erst nach dem Eintragen bekommen
    await set_premium(ar)   # Platz für alle vier Rollen
    await db_auto_roles.set_role_ids(ar.id, "members", [ar.neu.id, hoch.id, gefaehrlich.id, 999999])
    member = join(ar)
    await ar.cog.on_member_join(member)
    assert role_names(member) == {"Neu"}


async def test_ohne_premium_nur_das_free_limit(ar):
    """Premium abgelaufen: Es gelten wieder 2 Rollen je Liste, gespeichert bleiben alle."""
    extra = ar.add_role("Extra", 1)
    await set_premium(ar)
    await db_auto_roles.set_role_ids(ar.id, "members", [ar.neu.id, ar.info.id, extra.id])
    await set_premium(ar, False)
    member = join(ar)
    await ar.cog.on_member_join(member)
    assert len(role_names(member)) == 2
    assert len(await db_auto_roles.get_role_ids(ar.id, "members")) == 3


async def test_schon_wieder_weg(ar):
    member = join(ar)
    del ar.members_by_id[member.id]
    await ar.cog.on_member_join(member)   # kein Fehler
    assert role_names(member) == set()


async def test_geloeschte_rolle_wird_aus_den_listen_entfernt(ar):
    await ar.cog.on_guild_role_delete(ar.neu)
    assert await db_auto_roles.get_all(ar.id) == {"members": [ar.info.id], "bots": [ar.botrolle.id]}


# ── /autorole ───────────────────────────────────────────────────────────────────────────────────

async def view_for(guild) -> AutoRolesView:
    return AutoRolesView(LANG, await db_auto_roles.get_all(guild.id), 2)


async def test_panel_zeigt_die_rollen_und_speichert(ar):
    view = await view_for(ar)
    assert [d.id for d in view.select_members.default_values] == [ar.neu.id, ar.info.id]
    assert view.select_members.max_values == 2

    neu2 = ar.add_role("Neu 2", 1)
    view.select_members._values = [neu2]
    inter = FakeInteraction(ar)
    await view.select_members.callback(inter)
    assert await db_auto_roles.get_role_ids(ar.id, "members") == [neu2.id]
    embed = inter.edits[-1]["embed"]
    assert next(f for f in embed.fields if f.name == t("autorole_members")).value == neu2.mention
    assert next(f for f in embed.fields if f.name == t("autorole_bots")).value == ar.botrolle.mention


async def test_rolle_mit_mod_rechten_geht_auch_fuer_admins_nicht(ar):
    """Die abgelehnte Rolle blockiert die übrige Auswahl nicht: „Neu“ wird gespeichert, „Mods“ gemeldet."""
    mods = ar.add_role("Mods", 3, kick_members=True)
    view = await view_for(ar)
    view.select_members._values = [ar.neu, mods]
    inter = FakeInteraction(ar)   # Admin
    await view.select_members.callback(inter)

    assert await db_auto_roles.get_role_ids(ar.id, "members") == [ar.neu.id]
    [message] = inter.sent
    assert t("autorole_rejected") in message["content"] and mods.mention in message["content"]
    assert [d.id for d in view.select_members.default_values] == [ar.neu.id]   # Auswahl = gespeicherter Stand


async def test_teilweise_ungueltige_auswahl(ar):
    """Mehrere abgelehnte Rollen: jede steht mit Grund in derselben Meldung, die gültigen sind gespeichert."""
    await set_premium(ar)
    neu2 = ar.add_role("Neu 2", 1)
    mods = ar.add_role("Mods", 3, kick_members=True)
    hoch = ar.add_role("Hoch", 9)
    view = await view_for(ar)
    view.select_members._values = [neu2, mods, hoch]
    inter = FakeInteraction(ar)
    await view.select_members.callback(inter)

    assert await db_auto_roles.get_role_ids(ar.id, "members") == [neu2.id]
    [message] = inter.sent
    lines = message["content"].split("\n")
    assert t("autorole_rejected") in lines[0]
    assert len(lines) == 3 and mods.mention in lines[1] and hoch.mention in lines[2]
    assert neu2.mention not in message["content"]
    embed = inter.edits[-1]["embed"]
    assert next(f for f in embed.fields if f.name == t("autorole_members")).value == neu2.mention


async def test_alles_abgelehnt_bleibt_leer(ar):
    await db_auto_roles.set_role_ids(ar.id, "bots", [])
    mods = ar.add_role("Mods", 3, ban_members=True)
    view = await view_for(ar)
    view.select_bots._values = [mods]
    inter = FakeInteraction(ar)
    await view.select_bots.callback(inter)
    assert await db_auto_roles.get_role_ids(ar.id, "bots") == []
    assert mods.mention in inter.sent[-1]["content"]
    assert await db_auto_roles.get_role_ids(ar.id, "members") == [ar.neu.id, ar.info.id]   # andere Liste unberührt


async def test_auswahlmenues_aus_dem_limit(ar):
    view = AutoRolesView(LANG, await db_auto_roles.get_all(ar.id), 5)
    assert [(s.min_values, s.max_values, s.disabled) for s in (view.select_members, view.select_bots)] == [(0, 5, False)] * 2
    assert [d.id for d in view.select_bots.default_values] == [ar.botrolle.id]
    assert view.select_members.placeholder == t("autorole_members_placeholder")

    gesperrt = AutoRolesView(LANG, await db_auto_roles.get_all(ar.id), 0)   # z. B. Limit per Override auf 0
    assert (gesperrt.select_members.max_values, gesperrt.select_members.disabled) == (1, True)
    assert gesperrt.select_members.default_values == []


async def test_ohne_rollen_verwalten_kein_hinzufuegen(ar):
    inter = FakeInteraction(ar)
    inter.user = ar.moderator   # Server verwalten, aber nicht Rollen verwalten
    view = await view_for(ar)
    view.select_members._values = [ar.neu, ar.info, ar.botrolle]
    await view.select_members.callback(inter)
    assert await db_auto_roles.get_role_ids(ar.id, "members") == [ar.neu.id, ar.info.id]


async def test_eingetragene_rolle_ueber_dem_user_bleibt_bearbeitbar(ar):
    """Ein Rollenverwalter unter „Info“ darf „Neu“ entfernen, ohne an „Info“ zu scheitern."""
    verwalter = ar.add_member("verwalter", ar.add_role("Verwalter", 3, manage_roles=True, manage_guild=True))
    inter = FakeInteraction(ar)
    inter.user = verwalter
    view = await view_for(ar)
    view.select_members._values = [ar.info]
    await view.select_members.callback(inter)
    assert await db_auto_roles.get_role_ids(ar.id, "members") == [ar.info.id]


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

async def test_dashboard_lesen(dash, ar):
    await db_auto_roles.set_role_ids(ar.id, "bots", [ar.botrolle.id, 999999])   # gelöschte Rolle ausblenden
    data = await dash.ok("auto_roles", "get")
    assert data == {"members": [str(ar.neu.id), str(ar.info.id)], "bots": [str(ar.botrolle.id)],
                    "limit": 2, "limit_free": 2, "limit_premium": 5}


async def test_dashboard_speichern(dash, ar):
    data = await dash.ok("auto_roles", "set", {"target": "bots", "role_ids": [str(ar.neu.id), str(ar.neu.id)]})
    assert data == {"target": "bots", "role_ids": [str(ar.neu.id)]}
    assert await db_auto_roles.get_all(ar.id) == {"members": [ar.neu.id, ar.info.id], "bots": [ar.neu.id]}

    assert await dash.ok("auto_roles", "set", {"target": "members", "role_ids": []}) == {"target": "members", "role_ids": []}
    assert await db_auto_roles.get_role_ids(ar.id, "members") == []


async def test_dashboard_limit(dash, ar):
    extra = ar.add_role("Extra", 1)
    ids = [str(ar.neu.id), str(ar.info.id), str(extra.id)]
    assert await dash.error("auto_roles", "set", {"target": "members", "role_ids": ids}) == \
        t("dash_err_auto_roles_limit", max=2)

    await set_premium(ar)
    await dash.ok("auto_roles", "set", {"target": "members", "role_ids": ids})
    assert (await dash.ok("auto_roles", "get"))["limit"] == 5


async def test_dashboard_abgelehnte_rollen(dash, ar):
    mods = ar.add_role("Mods", 3, manage_messages=False, ban_members=True)
    message = await dash.error("auto_roles", "set", {"target": "members", "role_ids": [str(mods.id)]})
    assert "@Mods" in message and "Ban Members" in message

    hoch = ar.add_role("Hoch", 9)
    assert "@Hoch" in await dash.error("auto_roles", "set", {"target": "members", "role_ids": [str(hoch.id)]})
    assert await dash.error("auto_roles", "set", {"target": "members", "role_ids": [str(ar.default_role.id)]})
    assert await dash.error("auto_roles", "set", {"target": "members", "role_ids": ["999999"]}) == t("dash_err_role_gone")
    assert await db_auto_roles.get_role_ids(ar.id, "members") == [ar.neu.id, ar.info.id]


@pytest.mark.parametrize("payload", [
    {"target": "alle", "role_ids": []},
    {"target": "members", "role_ids": "123"},
    {"target": "members", "role_ids": [123]},
    {"target": "members"},
])
async def test_dashboard_ungueltige_anfragen(dash, ar, payload):
    assert await dash.error("auto_roles", "set", payload) == t("dash_err_invalid_request")


async def test_dashboard_modul_schalten(dash, ar):
    await dash.ok("modules", "toggle", {"changes": {"auto_roles": False}})
    assert not await db_settings.is_module_enabled(ar.id, "auto_roles")


# ── Diagnose ────────────────────────────────────────────────────────────────────────────────────

async def test_diagnose_meldet_probleme_mit_auto_rollen(ar):
    hoch = ar.add_role("Hoch", 9)
    ar.info.permissions = discord.Permissions(mention_everyone=True)
    await db_auto_roles.set_role_ids(ar.id, "members", [ar.neu.id, ar.info.id, hoch.id])
    settings = await db_settings.get_guild(ar.id)
    texts = [i.text for i in await get_guild_issues(ar, settings, LANG) if i.section == "roles"]

    assert any(hoch.mention in text and t("diag_src_auto_role") in text for text in texts)
    assert any(ar.info.mention in text and "Mention Everyone" in text for text in texts)
    assert not any(ar.neu.mention in text for text in texts)


async def test_diagnose_ohne_modul_still(ar):
    hoch = ar.add_role("Hoch", 9)
    await db_auto_roles.set_role_ids(ar.id, "members", [hoch.id])
    await db_settings.set_module(ar.id, "auto_roles", False)
    settings = await db_settings.get_guild(ar.id)
    assert not [i for i in await get_guild_issues(ar, settings, LANG) if i.section == "roles"]
