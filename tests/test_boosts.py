"""Boost-Nachricht beim Server-Boost (cogs/boosts.py)."""
import discord
import pytest

from cogs.boosts import Boosts
from database import db_settings
from tests.conftest import query, run
from tests.fakes import FakeMember, FakeMessage


@pytest.fixture
def boost(guild, bot):
    """Server mit Boost-Kanal; ob das Modul an ist, entscheidet jeder Test selbst."""
    guild.premium_subscription_count = 3
    guild.boosts = guild.add_text_channel("boosts")
    run(query("UPDATE guild_settings SET boost_channel_id = %s WHERE guild_id = %s", guild.boosts.id, guild.id))
    guild.cog = Boosts(bot)
    return guild


async def test_boost_nachricht_bei_aktivem_modul(boost):
    await db_settings.set_module(boost.id, "boosts", True)
    await boost.cog._handle_boost(boost.member)
    [message] = boost.boosts.messages.values()
    assert boost.member.mention in message.embeds[0].description


async def test_keine_boost_nachricht_bei_ausgeschaltetem_modul(boost):
    await db_settings.set_module(boost.id, "boosts", False)
    await boost.cog._handle_boost(boost.member)
    assert boost.boosts.messages == {}


async def test_standard_ist_aus(boost):
    """Fehlt das Modul in den Einstellungen, gilt der Standard des Bots: Boosts aus."""
    await query("UPDATE guild_settings SET modules = %s WHERE guild_id = %s", '{"moderation": true}', boost.id)
    db_settings._settings_cache.clear()
    await boost.cog._handle_boost(boost.member)
    assert boost.boosts.messages == {}


# ── Mehrfach-Boosts: premium_since + Discords Boost-Systemnachricht ──────────────────────────────

def system_message(guild, member, kind=discord.MessageType.premium_guild_subscription) -> FakeMessage:
    message = FakeMessage(guild.boosts, member, content="")
    message.type = kind
    return message


async def first_boost_update(guild, member):
    before = FakeMember(guild, member.name, [], id=member.id)
    before.premium_since = None
    member.premium_since = discord.utils.utcnow()
    await guild.cog.on_member_update(before, member)


@pytest.fixture
def aktiv(boost):
    run(db_settings.set_module(boost.id, "boosts", True))
    boost.member.premium_since = None
    return boost


@pytest.mark.parametrize("systemnachricht_zuerst", [False, True])
async def test_erster_boost_nur_eine_nachricht(aktiv, systemnachricht_zuerst):
    """Beim ersten Boost kommen beide Signale, in beliebiger Reihenfolge."""
    if systemnachricht_zuerst:
        await aktiv.cog.on_message(system_message(aktiv, aktiv.member))
        await first_boost_update(aktiv, aktiv.member)
    else:
        await first_boost_update(aktiv, aktiv.member)
        await aktiv.cog.on_message(system_message(aktiv, aktiv.member))
    assert len(aktiv.boosts.messages) == 1


async def test_weiterer_boost_derselben_person(aktiv):
    """Boostet jemand noch einmal, bleibt premium_since gleich — nur die Systemnachricht kommt."""
    await first_boost_update(aktiv, aktiv.member)
    await aktiv.cog.on_message(system_message(aktiv, aktiv.member))
    aktiv.cog._recent.clear()   # später: das Zeitfenster für den ersten Boost ist vorbei
    await aktiv.cog.on_message(system_message(aktiv, aktiv.member, discord.MessageType.premium_guild_tier_1))
    assert len(aktiv.boosts.messages) == 2


async def test_zwei_boosts_auf_einmal(aktiv):
    """Zwei Boosts gleichzeitig: einmal premium_since, zweimal die Systemnachricht → zwei Nachrichten."""
    await first_boost_update(aktiv, aktiv.member)
    await aktiv.cog.on_message(system_message(aktiv, aktiv.member))
    await aktiv.cog.on_message(system_message(aktiv, aktiv.member))
    assert len(aktiv.boosts.messages) == 2


async def test_ohne_systemnachricht_wie_bisher(aktiv):
    """Hat der Server Discords Boost-Nachrichten abgeschaltet, zählt weiter premium_since."""
    await first_boost_update(aktiv, aktiv.member)
    assert len(aktiv.boosts.messages) == 1


async def test_normale_nachrichten_zaehlen_nicht(aktiv):
    await aktiv.cog.on_message(FakeMessage(aktiv.boosts, aktiv.member, content="hallo"))
    assert aktiv.boosts.messages == {}
