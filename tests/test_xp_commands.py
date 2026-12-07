"""XP von Hand ändern: /xp add|remove|set|wipe (cogs/levels.py). /set_level bleibt eigenständig."""
import discord
import pytest

from cogs.help import MODULE_INFO
from cogs.levels import Levels
from database import db_levels, db_settings
from systems.exp_system import xp_for_level
from tests.conftest import query, query_one, run, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

SUBCOMMANDS = ["add", "remove", "set", "wipe"]


@pytest.fixture
def lvl(guild, bot):
    """Level-Modul an, Log-Kanal, Level-Rollen für Level 2 und 5."""
    run(db_settings.set_module(guild.id, "levels", True))
    guild.chat = guild.add_text_channel("chat")
    guild.log = guild.add_text_channel("mod-log")
    run(db_settings.update_guild(guild.id, log_channel_id=guild.log.id))
    guild.role2 = guild.add_role("Level 2", 2)
    guild.role5 = guild.add_role("Level 5", 3)
    run(db_levels.set_level_role(guild.id, 2, guild.role2.id))
    run(db_levels.set_level_role(guild.id, 5, guild.role5.id))
    guild.cog = Levels(bot)
    return guild


def xp_group() -> discord.app_commands.Group:
    [group] = [c for c in Levels.__cog_app_commands__ if c.name == "xp"]
    return group


def subcommand(name: str):
    return next(c for c in xp_group().commands if c.name == name)


async def run_xp(guild, name: str, *args) -> FakeInteraction:
    inter = FakeInteraction(guild)
    inter.channel = guild.chat
    await subcommand(name).callback(guild.cog, inter, guild.member, *args)
    return inter


async def stored(guild, member) -> tuple[int, int] | None:
    row = await query_one("SELECT xp, level FROM levels WHERE guild_id = %s AND user_id = %s", guild.id, member.id)
    return (row["xp"], row["level"]) if row else None


def log_titles(guild) -> list[str]:
    return [m.embeds[0].title for m in guild.log.messages.values() if m.embeds]


def levelups(guild) -> list[discord.Embed]:
    return [m.embeds[0] for m in guild.chat.messages.values() if m.embeds]


# ── Aufbau ──────────────────────────────────────────────────────────────────────────────────────

def test_gruppe_fuer_mods_und_set_level_bleibt_einzeln():
    group = xp_group()
    assert isinstance(group, discord.app_commands.Group)
    assert sorted(c.name for c in group.commands) == SUBCOMMANDS
    assert group.default_permissions == discord.Permissions(moderate_members=True)
    top_level = {c.name for c in Levels.__cog_app_commands__}
    assert {"xp", "set_level"} <= top_level
    assert not top_level & {"add_xp", "remove_xp", "wipe_xp"}   # alte Namen sind weg


@pytest.mark.parametrize("name", SUBCOMMANDS)
async def test_nur_mit_level_modul(guild, name):
    await query("UPDATE guild_settings SET modules = '{\"levels\": false}' WHERE guild_id = %s", guild.id)
    inter = FakeInteraction(guild)
    assert not await subcommand(name).checks[0](inter)
    assert inter.sent[0]["ephemeral"] is True


def test_beschreibungen_und_hilfe_in_allen_sprachen():
    from translations import COMMAND_LOCALES
    for lang, texts in COMMAND_LOCALES.items():
        for key in ("cmd_xp_desc", "cmd_set_amount_desc", *(f"cmd_xp_{n}_desc" for n in SUBCOMMANDS)):
            assert 0 < len(texts[key]) <= 100, (lang, key)   # Discord erlaubt höchstens 100 Zeichen
    help_commands = MODULE_INFO["Levels"]["commands"]
    assert {name: help_commands[name] for name in help_commands if name.startswith("xp ")} == {
        f"xp {n}": f"help_cmd_xp_{n}" for n in SUBCOMMANDS}
    assert not {"add_xp", "remove_xp", "wipe_xp"} & set(help_commands)
    for lang, texts in TRANSLATIONS.items():
        for key in ("set_xp_success", "log_set_xp", *(f"help_cmd_xp_{n}" for n in SUBCOMMANDS)):
            assert texts[key], (lang, key)


async def test_hilfe_findet_die_unterbefehle(lvl, bot):
    from cogs.help import Help
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in Levels.__cog_app_commands__:
        bot.tree.add_command(command)
    inter = FakeInteraction(lvl)
    inter.locale = discord.Locale.german
    await Help.help.callback(Help(bot), inter)
    text = inter.sent[0]["view"]._module_embed("Levels").description
    for name in SUBCOMMANDS:
        assert f"`/xp {name}` — {t(f'help_cmd_xp_{name}')}" in text
    assert f"`/set_level` — {t('help_cmd_set_level')}" in text


# ── /xp set ─────────────────────────────────────────────────────────────────────────────────────

async def test_set_hebt_das_level_und_vergibt_rollen(lvl):
    xp = xp_for_level(5) + 10
    inter = await run_xp(lvl, "set", xp)
    assert await stored(lvl, lvl.member) == (xp, 5)
    assert {lvl.role2, lvl.role5} <= set(lvl.member.roles)
    assert [e.description for e in levelups(lvl)] == [t("level_up", user=lvl.member.mention, level=5)]
    assert log_titles(lvl) == [t("log_set_xp", mod=lvl.admin, target=lvl.member, amount=xp)]
    [message] = inter.sent
    assert message["content"] == t("set_xp_success", user=lvl.member.mention, xp=xp, level=5)
    assert message["ephemeral"] is True


async def test_set_senkt_das_level_und_nimmt_rollen(lvl):
    await run_xp(lvl, "set", xp_for_level(5))
    await run_xp(lvl, "set", xp_for_level(2))
    assert await stored(lvl, lvl.member) == (xp_for_level(2), 2)
    assert lvl.role2 in lvl.member.roles and lvl.role5 not in lvl.member.roles
    assert len(levelups(lvl)) == 1   # kein Level-Up beim Absteigen


async def test_set_auf_genau_den_wert_auch_null(lvl):
    await run_xp(lvl, "add", 5000)
    inter = await run_xp(lvl, "set", 0)
    assert await stored(lvl, lvl.member) == (0, 1)
    assert lvl.role2 not in lvl.member.roles
    assert inter.sent[0]["content"] == t("set_xp_success", user=lvl.member.mention, xp=0, level=1)
    await run_xp(lvl, "set", 150)
    await run_xp(lvl, "set", 150)   # gleicher Wert: nichts doppelt
    assert await stored(lvl, lvl.member) == (150, 2)
    assert len(levelups(lvl)) == 2


async def test_set_wertebereich():
    [amount] = [p for p in subcommand("set").parameters if p.name == "amount"]
    assert (amount.min_value, amount.max_value) == (0, 1_000_000)


# ── add, remove, wipe wie bisher ────────────────────────────────────────────────────────────────

async def test_add_remove_wipe_unter_neuem_namen(lvl):
    await run_xp(lvl, "add", 150)
    assert await stored(lvl, lvl.member) == (150, 2)
    await run_xp(lvl, "remove", 100)
    assert await stored(lvl, lvl.member) == (50, 1)
    await run_xp(lvl, "remove", 500)
    assert await stored(lvl, lvl.member) == (0, 1)   # nie unter 0
    await run_xp(lvl, "add", xp_for_level(5))
    inter = await run_xp(lvl, "wipe")
    assert await stored(lvl, lvl.member) == (0, 1)
    assert lvl.role5 not in lvl.member.roles
    assert inter.sent[0]["content"] == t("wipe_xp_success", user=lvl.member.mention)
    assert log_titles(lvl) == [
        t("log_add_xp", mod=lvl.admin, target=lvl.member, amount=150),
        t("log_remove_xp", mod=lvl.admin, target=lvl.member, amount=100),
        t("log_remove_xp", mod=lvl.admin, target=lvl.member, amount=500),
        t("log_add_xp", mod=lvl.admin, target=lvl.member, amount=xp_for_level(5)),
        t("log_wipe_xp", mod=lvl.admin, target=lvl.member),
    ]
