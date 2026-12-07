"""/language (cogs/admin_commands.py): ändert nur die Sprache von Nexus auf dem Server. Dasselbe geht über /settings."""
import discord
import pytest
from discord import app_commands

from cogs.admin_commands import AdminCommands, SettingsView
from database import db_settings
from emojis import NexusEmojis
from tests.conftest import query, query_one, t
from tests.fakes import FakeInteraction
from translations import COMMAND_LOCALES, TRANSLATIONS

CONFIRMATIONS = {
    "de": "Sprache auf **Deutsch** gesetzt.",
    "en": "Language was set to **English**.",
    "es": "Idioma cambiado a **Español**.",
    "pt": "Idioma alterado para **Português**.",
}


async def locale_of(guild) -> str | None:
    row = await query_one("SELECT locale FROM guild_settings WHERE guild_id = %s", guild.id)
    return row and row["locale"]


def choice(code: str) -> app_commands.Choice[str]:
    return next(c for c in AdminCommands.language_command._params["language"].choices if c.value == code)


async def run(bot, guild, code: str) -> FakeInteraction:
    inter = FakeInteraction(guild)
    await AdminCommands.language_command.callback(AdminCommands(bot), inter, choice(code))
    return inter


def test_befehl():
    command = AdminCommands.language_command
    assert command.name == "language"
    assert command.default_permissions == discord.Permissions(manage_guild=True)
    assert [(c.name, c.value) for c in command._params["language"].choices] == [
        ("🇩🇪 Deutsch", "de"), ("🇬🇧 English", "en"), ("🇪🇸 Español", "es"), ("🇧🇷 Português", "pt")]
    assert set(TRANSLATIONS) == {c.value for c in command._params["language"].choices}
    for lang, texts in COMMAND_LOCALES.items():
        for key in ("cmd_language_desc", "cmd_language_param_desc"):
            assert 0 < len(texts[key]) <= 100, (lang, key)   # Discord erlaubt höchstens 100 Zeichen


@pytest.mark.parametrize("code", ["en", "es", "pt", "de"])
async def test_sprache_aendern(guild, bot, code):
    await db_settings.get_or_create_guild(guild.id, "de" if code != "de" else "en")
    await db_settings.get_guild(guild.id)   # Cache füllen: die Änderung muss trotzdem sofort gelten
    inter = await run(bot, guild, code)
    assert inter.sent == [{"content": f"{NexusEmojis.CHECKMARK} {CONFIRMATIONS[code]}", "ephemeral": True}]
    assert await locale_of(guild) == code
    assert (await db_settings.get_guild(guild.id))["locale"] == code


async def test_server_ohne_einstellungen(guild, bot):
    await query("DELETE FROM guild_settings WHERE guild_id = %s", guild.id)
    db_settings._settings_cache.clear()
    await run(bot, guild, "pt")
    assert await locale_of(guild) == "pt"


async def test_settings_menue_server_ohne_einstellungen(guild):
    await query("DELETE FROM guild_settings WHERE guild_id = %s", guild.id)
    db_settings._settings_cache.clear()
    view = SettingsView(guild.admin.id, TRANSLATIONS["de"], guild.id)
    view.select_locale._values = ["es"]
    await view.select_locale.callback(FakeInteraction(guild))
    assert await locale_of(guild) == "es"


async def test_settings_menue_gleiche_sprachen_und_meldung(guild):
    await db_settings.get_or_create_guild(guild.id, "de")
    view = SettingsView(guild.admin.id, TRANSLATIONS["de"], guild.id)
    assert [(o.label, o.value, str(o.emoji)) for o in view.select_locale.options] == [
        ("Deutsch", "de", "🇩🇪"), ("English", "en", "🇬🇧"), ("Español", "es", "🇪🇸"), ("Português", "pt", "🇧🇷")]
    inter = FakeInteraction(guild)
    view.select_locale._values = ["es"]
    await view.select_locale.callback(inter)
    assert [m["content"] for m in inter.sent] == [f"{NexusEmojis.CHECKMARK} {CONFIRMATIONS['es']}"]
    assert await locale_of(guild) == "es"


async def test_hilfe_zeigt_language(guild, bot):
    from cogs.help import ALWAYS_SHOWN, Help
    assert ALWAYS_SHOWN["commands"]["language"] == "help_cmd_language"
    bot.tree = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in AdminCommands.__cog_app_commands__:
        bot.tree.add_command(command)
    inter = FakeInteraction(guild)
    inter.locale = discord.Locale.german
    await Help.help.callback(Help(bot), inter)
    embed = inter.sent[0]["embed"]
    text = "\n".join(field.value for field in embed.fields)
    assert f"`/language` — {t('help_cmd_language')}" in text
    for lang, texts in TRANSLATIONS.items():
        assert texts["help_cmd_language"], lang
