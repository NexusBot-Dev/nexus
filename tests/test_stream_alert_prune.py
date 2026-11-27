"""Verwaiste Streamer aufräumen: Nach der DSGVO-Löschung eines Servers darf kein Streamer übrig bleiben,
den niemand mehr abonniert hat — sonst pollt der Bot weiter YouTube und die Webhook-Abos bei Twitch/Kick bleiben."""
import pytest

from cogs.guild_events import GuildEvents
from database import db_settings, db_stream_alerts
from systems import stream_alert_service
from tests.conftest import add_guild, query

SA = "stream_alerts"


@pytest.fixture
def sa(guild, platforms):
    guild.alerts = guild.add_text_channel("live")
    platforms.add("twitch", "shroud", "tw-1", "shroud")
    platforms.add("kick", "trainwreck", "k-1", "Trainwreck")
    platforms.add("youtube", "@mkbhd", "UCyt1", "MKBHD")
    return guild


async def add(dash, guild, platform, username) -> dict:
    return await dash.ok(SA, "add", {"platform": platform, "username": username,
                                     "channel_id": str(guild.alerts.id)}, guild=guild, user=guild.admin)


async def channels() -> list[str]:
    return sorted(r["platform_channel_id"] for r in await query("SELECT platform_channel_id FROM monitored_channels"))


async def test_dsgvo_loeschung_hinterlaesst_verwaiste_streamer_prune_raeumt_auf(dash, sa, bot, platforms):
    zweiter = await add_guild(bot)
    zweiter.alerts = zweiter.add_text_channel("live")
    for platform, username in (("twitch", "shroud"), ("kick", "trainwreck"), ("youtube", "@mkbhd")):
        await add(dash, sa, platform, username)
    await add(dash, zweiter, "twitch", "shroud")   # shroud braucht der zweite Server weiter

    assert await db_settings.delete_guild_data([sa.id])
    assert await channels() == ["UCyt1", "k-1", "tw-1"]   # das ist die Lücke: Streamer bleiben stehen
    assert sorted(r["platform_channel_id"] for r in await db_stream_alerts.get_unreferenced_channels()) == ["UCyt1", "k-1"]

    assert await stream_alert_service.prune_orphaned_channels() == 2
    assert await channels() == ["tw-1"]
    assert ("kick", "k-1") not in platforms.active
    assert ("twitch", "tw-1") in platforms.active
    assert not [c for c in platforms.calls if c[0] == "unsubscribe" and c[1] == "twitch"]

    assert await stream_alert_service.prune_orphaned_channels() == 0   # nichts mehr zu tun


async def test_server_abonniert_waehrenddessen_neu_streamer_bleibt(dash, sa, bot, platforms, monkeypatch):
    """Zwischen der Suche nach verwaisten Streamern und dem Löschen abonniert ein anderer Server den Streamer:
    Er darf nicht mitsamt Webhook-Abo verschwinden."""
    await add(dash, sa, "twitch", "shroud")
    await db_settings.delete_guild_data([sa.id])
    zweiter = await add_guild(bot)
    zweiter.alerts = zweiter.add_text_channel("live")

    original = db_stream_alerts.get_unreferenced_channels

    async def find_then_subscribe():
        rows = await original()
        await db_stream_alerts.add_subscription(zweiter.id, zweiter.alerts.id, rows[0]["id"], None)
        return rows
    monkeypatch.setattr(db_stream_alerts, "get_unreferenced_channels", find_then_subscribe)

    assert await stream_alert_service.prune_orphaned_channels() == 0
    assert await channels() == ["tw-1"]
    assert ("twitch", "tw-1") in platforms.active


async def test_fehler_bei_einem_streamer_haelt_die_anderen_nicht_auf(dash, sa, platforms, monkeypatch):
    await add(dash, sa, "twitch", "shroud")
    await add(dash, sa, "kick", "trainwreck")
    await db_settings.delete_guild_data([sa.id])

    original = db_stream_alerts.delete_monitored_channel
    first = await query("SELECT id FROM monitored_channels ORDER BY id LIMIT 1")

    async def delete_fails_once(monitored_channel_id):
        if monitored_channel_id == first[0]["id"]:
            raise RuntimeError("DB weg")
        await original(monitored_channel_id)
    monkeypatch.setattr(db_stream_alerts, "delete_monitored_channel", delete_fails_once)

    assert await stream_alert_service.prune_orphaned_channels() == 1
    assert len(await channels()) == 1


async def test_cleanup_loop_raeumt_auch_nach_fehler_bei_alten_guilds_auf(bot, monkeypatch):
    called = []

    async def broken(days):
        raise RuntimeError("DB weg")

    async def prune():
        called.append(True)
        return 0
    monkeypatch.setattr(db_settings, "delete_old_guilds", broken)
    monkeypatch.setattr(stream_alert_service, "prune_orphaned_channels", prune)

    await GuildEvents(bot).cleanup_old_guilds.coro(GuildEvents(bot))
    assert called == [True]
