"""Verlassen eines Servers für Mitglieder, die nicht im Cache sind (on_raw_member_remove), und die
Bereinigung liegengebliebener Daten (systems/member_data.py, /owner member-cleanup in cogs/owner_tools.py).

Hintergrund: Der Bot lädt beim Start keine Mitgliederlisten. on_member_remove kommt nur für Mitglieder im
Cache — wer ohne Cache-Eintrag ging, dessen Verwarnungen, Level und Giveaway-Teilnahmen blieben."""
import asyncio
import types
from datetime import datetime, timedelta

import discord
import pytest

from cogs import shield
from cogs.goodbye import Goodbye
from cogs.owner_tools import OwnerTools, cleanup_preview, format_cleanup_report, run_cleanup
from config import settings
from database import db_automod, db_giveaways, db_levels, db_settings, db_warnings
from systems import member_data
from tests.conftest import add_guild, query, run, t
from tests.fakes import FakeInteraction, FakeMember, FakeUser


def removed(guild, user):
    """GUILD_MEMBER_REMOVE wie von discord.py: Raw-Event, user ist Member (im Cache) oder User."""
    guild.members_by_id.pop(user.id, None)
    return discord.RawMemberRemoveEvent({"guild_id": str(guild.id), "user": {}}, user)


async def store(guild, user_id: int, *, warnings: int = 1, xp: int = 50, entries: int = 1):
    """Daten, die Nexus beim Verlassen löschen muss."""
    for i in range(warnings):
        await db_warnings.add_warning(guild.id, user_id, guild.admin.id, f"Grund {i}")
    if xp:
        await db_levels.add_xp(guild.id, user_id, xp)
    for _ in range(entries):
        giveaway_id = await db_giveaways.create_giveaway(
            guild.id, message_id=next_message_id(), prize="Preis", end_time=datetime.now() + timedelta(days=1),
            host_id=guild.admin.id, channel_id=1)
        await query("INSERT INTO giveaway_entries (giveaway_id, user_id) VALUES (%s, %s)", giveaway_id, user_id)


_message_ids = iter(range(10**15, 10**16))


def next_message_id() -> int:
    return next(_message_ids)


async def data_of(guild, user_id: int) -> tuple[int, int | None, int]:
    """(Verwarnungen, XP, Giveaway-Teilnahmen) — XP None: keine Level-Zeile mehr (gelöscht, nicht genullt)"""
    warnings = len(await db_warnings.get_warnings(guild.id, user_id))
    rows = await query("SELECT xp FROM levels WHERE guild_id = %s AND user_id = %s", guild.id, user_id)
    entries = (await db_giveaways.count_entries_by_user(guild.id)).get(user_id, 0)
    return warnings, (rows[0]["xp"] if rows else None), entries


# ── Verlassen ohne Cache-Eintrag ──────────────────────────────────────────────────────────────────

@pytest.fixture
def goodbye_channel(guild):
    channel = guild.add_text_channel("tschuess")
    run(db_settings.update_guild(guild.id, goodbye_channel_id=channel.id, goodbye_enabled=True))
    return channel


async def test_verlassen_ohne_cache_loescht_und_verabschiedet(guild, bot, goodbye_channel):
    gone = FakeUser("Weg_ohne_Cache")
    await store(guild, gone.id)
    await Goodbye(bot).on_raw_member_remove(removed(guild, gone))

    assert await data_of(guild, gone.id) == (0, None, 0)
    [message] = goodbye_channel.messages.values()
    [embed] = message.embeds
    assert embed.description == t("goodbye_description", user="**Weg\\_ohne\\_Cache**")
    assert embed.thumbnail.url == gone.display_avatar.url
    assert embed.footer.text == guild.name


async def test_verlassen_mit_cache_wie_bisher(guild, bot, goodbye_channel):
    await store(guild, guild.member.id)
    await Goodbye(bot).on_raw_member_remove(removed(guild, guild.member))
    assert await data_of(guild, guild.member.id) == (0, None, 0)
    assert len(goodbye_channel.messages) == 1


async def test_verlassen_andere_server_bleiben(guild, bot):
    other = await add_guild(bot)
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    await store(other, gone.id)
    await Goodbye(bot).on_raw_member_remove(removed(guild, gone))
    assert await data_of(guild, gone.id) == (0, None, 0)
    assert await data_of(other, gone.id) == (1, 50, 1)


async def test_unbekannter_server_wird_ignoriert(guild, bot, goodbye_channel):
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    payload = discord.RawMemberRemoveEvent({"guild_id": "123", "user": {}}, gone)
    await Goodbye(bot).on_raw_member_remove(payload)
    assert await data_of(guild, gone.id) == (1, 50, 1)
    assert goodbye_channel.messages == {}


async def test_bot_selbst_geht(guild, bot, goodbye_channel):
    me = FakeUser("Nexus", bot=True, id=bot.user.id)
    await Goodbye(bot).on_raw_member_remove(removed(guild, me))
    assert goodbye_channel.messages == {}


async def test_loeschfehler_verhindert_abschied_nicht(guild, bot, goodbye_channel, monkeypatch):
    async def boom(*args):
        raise RuntimeError("DB weg")
    monkeypatch.setattr(db_warnings, "clear_warnings", boom)
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    await Goodbye(bot).on_raw_member_remove(removed(guild, gone))
    assert len(goodbye_channel.messages) == 1
    assert (await data_of(guild, gone.id))[1:] == (None, 0)   # der Rest wurde trotzdem gelöscht


async def test_shield_whitelist_bot_ohne_cache(guild, bot):
    gone_bot = FakeUser("Alter Bot", bot=True)
    await db_automod.add_shield_whitelist(guild.id, "bot", [gone_bot.id], guild.owner_id)
    await shield.Shield(bot).on_raw_member_remove(removed(guild, gone_bot))
    assert (await db_automod.get_shield_whitelist(guild.id)).bots == set()


async def test_shield_whitelist_mensch_bleibt_unberuehrt(guild, bot):
    await db_automod.add_shield_whitelist(guild.id, "bot", [4711], guild.owner_id)
    await shield.Shield(bot).on_raw_member_remove(removed(guild, FakeUser("Mensch", id=4711)))
    assert (await db_automod.get_shield_whitelist(guild.id)).bots == {4711}


# ── Liegengebliebene Daten finden ─────────────────────────────────────────────────────────────────

async def test_findet_nur_ehemalige(guild):
    gone = FakeUser("Weg")
    uncached = guild.add_member("NichtImCache")
    await store(guild, gone.id, warnings=2, entries=3)
    await store(guild, guild.member.id)
    await store(guild, uncached.id)
    cached_ids = {guild.member.id}
    real_get = guild.get_member
    guild.get_member = lambda uid: real_get(uid) if uid in cached_ids else None   # nur member im Cache

    [left] = await member_data.find_leftovers(guild)
    assert left == member_data.Leftover(gone.id, warnings=2, levels=True, giveaway_entries=3)
    # Im Cache: keine Abfrage; nicht im Cache: gezielt abgefragt
    [(_, asked)] = [c for c in guild.calls if c[0] == "query_members"]
    assert set(asked) == {gone.id, uncached.id}


async def test_genullte_level_zeile_zaehlt(guild):
    """Auch eine genullte Zeile (/xp wipe) sind gespeicherte Daten — fällt bei der Bereinigung mit weg."""
    gone = FakeUser("Weg")
    await store(guild, gone.id, warnings=0, entries=0)
    await db_levels.wipe_xp(guild.id, gone.id)
    assert await member_data.find_leftovers(guild) == [member_data.Leftover(gone.id, levels=True)]
    assert await member_data.delete_leftovers(guild, {gone.id}) == 1
    assert await data_of(guild, gone.id) == (0, None, 0)


async def test_abfrage_in_100er_bloecken(guild):
    ids = [9 * 10**17 + i for i in range(250)]
    for uid in ids:
        await db_warnings.add_warning(guild.id, uid, guild.admin.id, "x")
    leftovers = await member_data.find_leftovers(guild)
    assert len(leftovers) == 250
    assert [len(c[1]) for c in guild.calls if c[0] == "query_members"] == [100, 100, 50]


async def test_ohne_daten_keine_abfrage(guild):
    assert await member_data.find_leftovers(guild) == []
    assert not [c for c in guild.calls if c[0] == "query_members"]


async def test_timeout_wird_weitergereicht(guild):
    await store(guild, FakeUser("Weg").id)
    guild.query_timeout = True
    with pytest.raises(asyncio.TimeoutError):
        await member_data.find_leftovers(guild)


# ── Löschen ───────────────────────────────────────────────────────────────────────────────────────

async def test_loescht_nur_wer_weiterhin_weg_ist(guild):
    gone, back = FakeUser("Weg"), FakeUser("Zurück")
    await store(guild, gone.id)
    await store(guild, back.id)
    preview = {left.user_id for left in await member_data.find_leftovers(guild)}
    assert preview == {gone.id, back.id}
    guild.members_by_id[back.id] = FakeMember(guild, "Zurück", [], id=back.id)   # zwischen Vorschau und Bestätigung

    assert await member_data.delete_leftovers(guild, preview) == 1
    assert await data_of(guild, gone.id) == (0, None, 0)
    assert await data_of(guild, back.id) == (1, 50, 1)


async def test_loescht_nur_die_angegebenen(guild):
    a, b = FakeUser("A"), FakeUser("B")
    await store(guild, a.id)
    await store(guild, b.id)
    assert await member_data.delete_leftovers(guild, {a.id}) == 1
    assert await data_of(guild, b.id) == (1, 50, 1)


# ── Owner-Befehl ──────────────────────────────────────────────────────────────────────────────────

async def test_vorschau_und_ausfuehren_ueber_mehrere_server(guild, bot):
    other = await add_guild(bot, "Zweiter")
    broken = await add_guild(bot, "Kaputt")
    clean = await add_guild(bot, "Sauber")
    for g in (guild, other, broken):
        await store(g, FakeUser("Weg").id)
    await store(clean, clean.member.id)
    broken.query_timeout = True

    report = await cleanup_preview([guild, other, broken, clean])
    assert set(report.found) == {guild.id, other.id}
    assert report.failed == [broken]
    text = format_cleanup_report(report)
    assert "**2 User auf 2 Server(n)**" in text
    assert f"**Testserver** (`{guild.id}`): 1 User · 1 Verwarnungen · 1 Level-Stände · 1 Giveaway-Teilnahmen" in text
    assert f"`{broken.id}`" in text and "übersprungen" in text
    assert "Sauber" not in text

    result = await run_cleanup(report)
    assert "Daten von 2 User(n) gelöscht" in result
    assert await member_data.find_leftovers(guild) == []
    assert await member_data.find_leftovers(other) == []


async def test_vorschau_leer():
    text = format_cleanup_report(await cleanup_preview([]))
    assert "Nichts zu bereinigen" in text


async def test_vorschau_wird_gekuerzt(bot):
    guilds = []
    for i in range(80):
        g = await add_guild(bot, f"Server mit einem recht langen Namen Nummer {i}")
        await store(g, FakeUser("Weg").id, xp=0, entries=0)
        guilds.append(g)
    text = format_cleanup_report(await cleanup_preview(guilds))
    assert len(text) <= 2000 - 30
    assert "weitere Server" in text and "**80 User auf 80 Server(n)**" in text


async def test_markdown_im_servernamen(bot):
    g = await add_guild(bot, "**fett** _kursiv_")
    await store(g, FakeUser("Weg").id)
    assert "\\*\\*fett\\*\\* \\_kursiv\\_" in format_cleanup_report(await cleanup_preview([g]))


def owner_interaction(guild):
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    return inter


async def click(inter, button: str):
    """Wartet auf die Rückfrage und klickt Bestätigen bzw. Abbrechen."""
    for _ in range(200):
        views = [m["view"] for m in inter.sent if m.get("view")]
        if views:
            break
        await asyncio.sleep(0.01)
    [view] = views
    await getattr(view, button).callback(FakeInteraction(inter.guild))


async def test_befehl_bestaetigen(guild, bot):
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    cog, inter = OwnerTools(bot), owner_interaction(guild)
    task = asyncio.create_task(cog.member_cleanup.callback(cog, inter, None))
    await click(inter, "confirm")
    await task
    assert "**Jetzt löschen?**" in inter.sent[0]["content"]
    assert all(m["ephemeral"] for m in inter.sent)
    assert "Daten von 1 User(n) gelöscht" in inter.sent[-1]["content"]
    assert await data_of(guild, gone.id) == (0, None, 0)


async def test_befehl_abbrechen(guild, bot):
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    cog, inter = OwnerTools(bot), owner_interaction(guild)
    task = asyncio.create_task(cog.member_cleanup.callback(cog, inter, str(guild.id)))
    await click(inter, "cancel")
    await task
    assert inter.sent[-1]["content"] == "Abgebrochen, nichts gelöscht."
    assert await data_of(guild, gone.id) == (1, 50, 1)


async def test_befehl_nichts_zu_tun(guild, bot):
    cog, inter = OwnerTools(bot), owner_interaction(guild)
    await cog.member_cleanup.callback(cog, inter, None)
    [message] = inter.sent
    assert "Nichts zu bereinigen" in message["content"] and "view" not in message


async def test_befehl_nur_owner_und_gueltige_id(guild, bot):
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    cog = OwnerTools(bot)
    inter = FakeInteraction(guild)   # Admin, nicht der Bot-Owner
    await cog.member_cleanup.callback(cog, inter, None)
    assert "Nicht autorisiert" in inter.sent[-1]["content"]
    for bad in ("abc", "123", "１２３"):
        inter = owner_interaction(guild)
        await cog.member_cleanup.callback(cog, inter, bad)
        assert "Unbekannter Server" in inter.sent[-1]["content"]
    assert await data_of(guild, gone.id) == (1, 50, 1)


async def test_fehlgeschlagene_loeschung_zaehlt_nicht(guild, monkeypatch):
    async def boom(*args):
        raise RuntimeError("DB weg")
    gone = FakeUser("Weg")
    await store(guild, gone.id)
    monkeypatch.setattr(db_warnings, "clear_warnings", boom)
    assert await member_data.delete_member_data(guild.id, gone.id) is False
    assert await member_data.delete_leftovers(guild, {gone.id}) == 0
