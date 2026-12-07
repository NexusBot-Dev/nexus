"""App-Sprache der Nutzer je Server zählen (cogs/client_locales.py): nur Zahlen, jeder Nutzer einmal pro Tag und Server."""
import types

import aiomysql
import discord

from cogs import client_locales
from cogs.client_locales import ClientLocales
from database import db_settings
from tests.conftest import query
from tests.fakes import FakeUser


def interaction(guild_id, user, locale: discord.Locale):
    return types.SimpleNamespace(guild_id=guild_id, user=user, locale=locale)


async def counts() -> dict[tuple[int, str], int]:
    rows = await query("SELECT guild_id, locale, users FROM guild_client_locales")
    return {(r["guild_id"], r["locale"]): r["users"] for r in rows}


async def test_jeder_nutzer_zaehlt_einmal(guild, bot):
    cog = ClientLocales(bot)
    ana, bruno, karl = FakeUser("Ana"), FakeUser("Bruno"), FakeUser("Karl")
    for _ in range(3):   # viele Klicks derselben Person
        await cog.on_interaction(interaction(guild.id, ana, discord.Locale.brazil_portuguese))
    await cog.on_interaction(interaction(guild.id, bruno, discord.Locale.brazil_portuguese))
    await cog.on_interaction(interaction(guild.id, karl, discord.Locale.german))
    await cog.on_interaction(interaction(guild.id + 1, ana, discord.Locale.brazil_portuguese))   # anderer Server
    assert await counts() == {(guild.id, "pt-BR"): 2, (guild.id, "de"): 1, (guild.id + 1, "pt-BR"): 1}


async def test_nach_einem_tag_zaehlt_er_wieder(guild, bot):
    cog = ClientLocales(bot)
    ana = FakeUser("Ana")
    await cog.on_interaction(interaction(guild.id, ana, discord.Locale.spain_spanish))
    client_locales._seen.clear()   # wie nach 24 Stunden
    await cog.on_interaction(interaction(guild.id, ana, discord.Locale.spain_spanish))
    assert await counts() == {(guild.id, "es-ES"): 2}
    assert client_locales._seen.ttl == 24 * 3600


async def test_ohne_server_nichts(bot, monkeypatch):
    calls = []

    async def record(*args):
        calls.append(args)
    monkeypatch.setattr(db_settings, "count_client_locale", record)
    await ClientLocales(bot).on_interaction(interaction(None, FakeUser("Ana"), discord.Locale.german))
    assert calls == []


async def test_datenbankfehler_stoert_nicht(guild, bot, monkeypatch):
    cog = ClientLocales(bot)
    ana = FakeUser("Ana")

    async def broken(*_args):
        raise aiomysql.OperationalError(2013, "Lost connection")
    monkeypatch.setattr(db_settings, "count_client_locale", broken)
    await cog.on_interaction(interaction(guild.id, ana, discord.Locale.german))
    monkeypatch.undo()
    await cog.on_interaction(interaction(guild.id, ana, discord.Locale.german))   # nächster Versuch zählt
    assert await counts() == {(guild.id, "de"): 1}


async def test_keine_nutzer_gespeichert():
    columns = await query("SELECT column_name FROM information_schema.columns "
                          "WHERE table_schema = DATABASE() AND table_name = 'guild_client_locales'")
    assert {c["column_name"] for c in columns} == {"guild_id", "locale", "users"}


async def test_server_daten_loeschen(guild, bot):
    cog = ClientLocales(bot)
    await cog.on_interaction(interaction(guild.id, FakeUser("Ana"), discord.Locale.german))
    await cog.on_interaction(interaction(guild.id + 1, FakeUser("Bruno"), discord.Locale.german))
    assert await db_settings.delete_guild_data([guild.id])
    assert await counts() == {(guild.id + 1, "de"): 1}
