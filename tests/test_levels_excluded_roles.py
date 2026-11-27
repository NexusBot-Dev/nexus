"""Rollen ohne XP: Wer eine ausgeschlossene Rolle hat, bekommt weder Chat- noch Voice-XP noch Punkte.
XP, die ein Admin von Hand vergibt, und bestehende Level bleiben unberührt."""
import pytest

from cogs.levels import LevelExcludeView, Levels
from database import db_levels, db_settings
from tests.conftest import query_one, run, t
from tests.fakes import FakeInteraction, FakeMessage


@pytest.fixture
def lvl(guild, bot):
    """Server mit Level-Modul, Shop (Punkte) und Voice-XP an; eine Rolle "Team" ist ausgeschlossen."""
    run(db_settings.set_module(guild.id, "levels", True))
    run(db_levels.update_levels_settings(guild.id, shop_enabled=True, voice_xp_enabled=True))
    guild.team = guild.add_role("Team", 3)
    guild.chat = guild.add_text_channel("chat")
    guild.zocken = guild.add_voice_channel("Zocken")
    guild.cog = Levels(bot)
    run(db_levels.set_excluded_roles(guild.id, [guild.team.id]))
    return guild


async def xp_of(guild, member) -> int | None:
    row = await query_one("SELECT xp FROM levels WHERE guild_id = %s AND user_id = %s", guild.id, member.id)
    return row["xp"] if row else None


async def points_of(guild, member) -> int:
    row = await query_one("SELECT balance FROM activity_points WHERE guild_id = %s AND user_id = %s", guild.id, member.id)
    return row["balance"] if row else 0


async def test_chat_keine_xp_und_keine_punkte_mit_ausgeschlossener_rolle(lvl):
    teamler = lvl.add_member("Teamler", lvl.team)
    normal = lvl.add_member("Normal")
    await lvl.cog.on_message(FakeMessage(lvl.chat, teamler, content="hi"))
    await lvl.cog.on_message(FakeMessage(lvl.chat, normal, content="hi"))

    assert await xp_of(lvl, teamler) is None
    assert await points_of(lvl, teamler) == 0
    assert 15 <= await xp_of(lvl, normal) <= 25
    assert await points_of(lvl, normal) > 0


async def test_voice_ausgeschlossene_zaehlen_mit_bekommen_aber_nichts(lvl):
    """Zu zweit im Kanal: Der ohne Team-Rolle bekommt XP, der Teamler nicht."""
    teamler = lvl.zocken.join(lvl.add_member("Teamler", lvl.team))
    normal = lvl.zocken.join(lvl.add_member("Normal"))
    await lvl.cog.award_voice_xp(lvl)
    assert await xp_of(lvl, teamler) is None
    assert 5 <= await xp_of(lvl, normal) <= 8


async def test_rolle_wieder_freigeben(lvl):
    teamler = lvl.add_member("Teamler", lvl.team)
    await db_levels.set_excluded_roles(lvl.id, [])
    await lvl.cog.on_message(FakeMessage(lvl.chat, teamler, content="hi"))
    assert await xp_of(lvl, teamler)


async def test_admin_kann_trotzdem_xp_geben(lvl):
    teamler = lvl.add_member("Teamler", lvl.team)
    await db_levels.add_xp_mod(lvl.id, teamler.id, 500)
    assert await xp_of(lvl, teamler) == 500


# ── Discord: /xp_channels ───────────────────────────────────────────────────────────────────────

async def test_rollenauswahl_in_discord(lvl):
    from translations import TRANSLATIONS
    lang = TRANSLATIONS["de"]
    mods = lvl.add_role("Mods", 4)
    view = LevelExcludeView(lang, [], [lvl.team.id])
    assert [d.id for d in view.select_roles.default_values] == [lvl.team.id]

    booster = lvl.add_role("Server Booster", 2)
    booster.managed = True
    view.select_roles._values = [mods, lvl.default_role, booster]   # @everyone und Integrations-Rollen nicht
    inter = FakeInteraction(lvl)
    await view.select_roles.callback(inter)
    assert await db_levels.get_excluded_roles(lvl.id) == frozenset({mods.id})
    embed = inter.edits[-1]["embed"]
    roles_field = next(f for f in embed.fields if f.name == t("xpx_field_roles"))
    assert roles_field.value == mods.mention
    channels_field = next(f for f in embed.fields if f.name == t("xpx_field_channels"))
    assert channels_field.value == t("xpx_none")


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

async def test_dashboard_rollen_ausschliessen(dash, lvl):
    mods = lvl.add_role("Mods", 4)
    data = await dash.ok("leveling", "get-excluded")
    assert data["excluded_role_ids"] == [str(lvl.team.id)]
    assert data["role_limit"] == 25

    assert await dash.ok("leveling", "set-excluded-roles", {"role_ids": [str(mods.id), str(mods.id)]}) == \
        {"excluded_role_ids": [str(mods.id)]}
    assert await db_levels.get_excluded_roles(lvl.id) == frozenset({mods.id})


async def test_dashboard_geloeschte_rolle_wird_ausgeblendet(dash, lvl):
    await db_levels.set_excluded_roles(lvl.id, [lvl.team.id, 999999])
    assert (await dash.ok("leveling", "get-excluded"))["excluded_role_ids"] == [str(lvl.team.id)]


async def test_dashboard_ungueltige_rollen(dash, lvl):
    assert await dash.error("leveling", "set-excluded-roles", {"role_ids": [str(lvl.default_role.id)]}) == \
        t("dash_err_lvl_exclude_invalid_role")
    assert await dash.error("leveling", "set-excluded-roles", {"role_ids": ["123"]}) == \
        t("dash_err_lvl_exclude_invalid_role")
    booster = lvl.add_role("Server Booster", 2)
    booster.managed = True
    assert await dash.error("leveling", "set-excluded-roles", {"role_ids": [str(booster.id)]}) == \
        t("dash_err_lvl_exclude_invalid_role")
    many = [str(lvl.add_role(f"R{i}", 2).id) for i in range(26)]
    assert await dash.error("leveling", "set-excluded-roles", {"role_ids": many}) == \
        t("dash_err_lvl_excluded_roles_limit", max=25)
    await dash.error("leveling", "set-excluded-roles", {"role_ids": "nope"})
    await dash.error("leveling", "set-excluded-roles", {"role_ids": ["abc"]})
    assert await db_levels.get_excluded_roles(lvl.id) == frozenset({lvl.team.id})   # nichts geändert
