"""Sprache neuer Server: Beim Beitritt (und bei einem Neustart des Setups) richtet sich die Bot-Sprache
nach der Serversprache in Discord (preferred_locale), sonst Englisch. Bestehende Server behalten ihre Sprache."""
from datetime import UTC, datetime, timedelta

import pytest

from cogs.guild_events import GuildEvents
from cogs.setup import RestoreView, SetupCog
from database import db_settings
from tests.conftest import query, query_one
from tests.fakes import FakeGuild, FakeInteraction
from translations import TRANSLATIONS, guild_locale

# Discord-Serversprache → Bot-Sprache
CASES = [("de", "de"), ("en", "en"), ("en-GB", "en"), ("es-ES", "es"), ("es-419", "es"),
         ("pt-BR", "pt"), ("fr", "en"), ("ja", "en")]


async def locale_of(guild) -> str | None:
    row = await query_one("SELECT locale FROM guild_settings WHERE guild_id = %s", guild.id)
    return row and row["locale"]


def new_guild(bot, locale: str) -> FakeGuild:
    g = bot.add_guild(FakeGuild(locale=locale))
    g.add_text_channel("general")
    return g


@pytest.mark.parametrize(("discord_locale", "expected"), CASES)
def test_guild_locale(discord_locale, expected):
    assert guild_locale(FakeGuild(locale=discord_locale)) == expected


def test_guild_locale_ohne_server():
    assert guild_locale(None) == "en"


@pytest.mark.parametrize(("discord_locale", "expected"), CASES)
async def test_beitritt_neuer_server(bot, discord_locale, expected):
    g = new_guild(bot, discord_locale)
    await GuildEvents(bot).on_guild_join(g)
    assert await locale_of(g) == expected


async def test_beitritt_begruessung_in_derselben_sprache(bot):
    g = new_guild(bot, "pt-BR")
    await GuildEvents(bot).on_guild_join(g)
    sent = [c[2] for c in g.calls if c[0] == "channel.send"]
    assert len(sent) == 1
    assert sent[0].embeds[0].title == TRANSLATIONS["pt"]["setup_hello_title"]


async def test_wiederbeitritt_nach_frist_setzt_sprache_neu(bot):
    g = new_guild(bot, "es-ES")
    await query("INSERT INTO guild_settings (guild_id, locale, left_at) VALUES (%s, 'de', %s)",
                g.id, datetime.now(UTC) - timedelta(days=30))
    await GuildEvents(bot).on_guild_join(g)
    assert await locale_of(g) == "es"


async def test_wiederbeitritt_innerhalb_frist_behaelt_sprache(bot):
    g = new_guild(bot, "en")
    await query("INSERT INTO guild_settings (guild_id, locale, left_at) VALUES (%s, 'de', %s)",
                g.id, datetime.now(UTC) - timedelta(days=2))
    await GuildEvents(bot).on_guild_join(g)
    assert await locale_of(g) == "de"


async def test_vorhandener_server_behaelt_sprache(bot, guild):
    # guild-Fixture: Zeile mit locale 'de', Discord-Sprache wird hier auf Englisch gestellt
    guild.preferred_locale = FakeGuild(locale="en").preferred_locale
    guild.add_text_channel("general")
    await GuildEvents(bot).on_guild_join(guild)
    assert await locale_of(guild) == "de"


async def test_setup_legt_fehlende_zeile_in_serversprache_an(bot):
    g = new_guild(bot, "es-419")
    interaction = FakeInteraction(g)
    await SetupCog(bot).setup.callback(SetupCog(bot), interaction)
    assert await locale_of(g) == "es"


async def test_setup_aendert_vorhandene_sprache_nicht(bot, guild):
    guild.preferred_locale = FakeGuild(locale="pt-BR").preferred_locale
    await SetupCog(bot).setup.callback(SetupCog(bot), FakeInteraction(guild))
    assert await locale_of(guild) == "de"


async def test_neustart_setzt_serversprache(bot, guild):
    guild.preferred_locale = FakeGuild(locale="pt-BR").preferred_locale
    interaction = FakeInteraction(guild)
    interaction.user = guild.owner
    view = RestoreView(guild.owner_id, {})
    await view.restart_btn.callback(interaction)
    assert await locale_of(guild) == "pt"


async def test_zeile_ohne_sprache_bekommt_englisch(bot):
    # Fallback, wenn der Beitritt verpasst wurde und z. B. /help die Zeile zuerst anlegt
    g = new_guild(bot, "de")
    await db_settings.get_or_create_guild(g.id)
    assert await locale_of(g) == "en"
