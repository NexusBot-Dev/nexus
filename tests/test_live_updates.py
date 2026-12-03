"""Live-Nachricht während des Streams aktualisieren (systems/live_updates.py): Titel, Kategorie und „ab 18“.

Twitch meldet Änderungen per channel.update, Kick per livestream.metadata.updated. Dazu die Abos bei den
Plattformen: beim Einrichten angelegt, beim Start nachgerüstet, beim Entfernen gelöscht.
"""
import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

import integrations.kick as kick_module
import integrations.twitch as twitch_module
from config import NEXUS_FOOTER
from database import db_live_streams, db_stream_alerts
from integrations.webhook import KICK_MESSAGE_ID_HEADER, WebhookServer
from systems import alert_dispatch, kick_api, live_embed, live_updates, stream_alert_service, twitch_api
from tests import test_stream_alert_flow
from tests.conftest import add_guild, query, query_one, run, t
from tests.test_stream_alert_flow import edits, end_grace_period, sent, subscribe, twitch_event

live = test_stream_alert_flow.live   # Fixture: Server mit #live, Plattform-APIs nachgebaut

PREVIEW = "https://static-cdn.jtvnw.net/previews-ttv/live_user_shroud-1280x720.jpg"


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    """Ohne die 30 s Wartezeit; Tests, die sie brauchen, setzen sie selbst."""
    monkeypatch.setattr(live_updates, "UPDATE_DELAY_SECONDS", 0)


async def settle(monitored):
    """Wartet, bis die geplante Bearbeitung für diesen Kanal gelaufen ist."""
    task = live_updates._pending.get(monitored["id"])
    if task:
        await task


def channel_update(title, category=None, category_id=None, login="shroud", user_id="tw-1"):
    return {"subscription": {"type": "channel.update"},
            "event": {"broadcaster_user_id": user_id, "broadcaster_user_login": login, "broadcaster_user_name": login,
                      "title": title, "language": "de", "category_id": category_id or "",
                      "category_name": category or "", "content_classification_labels": []}}


def kick_metadata(title, category=None, mature=None, user_id="k-1"):
    meta = {"title": title, "language": "de", "category": {"id": 15, "name": category} if category else None}
    if mature is not None:
        meta["has_mature_content"] = mature
    return {"broadcaster": {"user_id": user_id}, "metadata": meta}


@pytest.fixture
def twitch_live(live, bot, monkeypatch):
    """Twitch-Streamer shroud ist live: Alert mit Ping, eigener Nachricht, Kategorie und Vorschaubild."""
    async def details(user_id):
        return {"title": "Ranked", "game_id": "516575", "game_name": "Valorant",
                "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_shroud-{width}x{height}.jpg"}
    monkeypatch.setattr(twitch_module, "get_stream_by_user_id", details)

    async def setup():
        monitored = await subscribe(live, "twitch", "tw-1", "shroud", message="Los geht's!")
        ping = live.add_role("Live-Ping", 2)
        await db_stream_alerts.set_ping_role(live.id, "all", ping.id)
        twitch = twitch_module.Twitch(bot)
        await twitch.twitch_process_notification(twitch_event("online"))
        return monitored, twitch
    return run(setup())


# ── Twitch ──────────────────────────────────────────────────────────────────────────────────────

async def test_kategorie_wechsel_ist_kein_stream_ende(live, twitch_live):
    """Früher galt jedes Event außer stream.online als offline — channel.update hätte den Stream beendet."""
    monitored, twitch = twitch_live
    await twitch.twitch_process_notification(channel_update("Chill", "Just Chatting", "509658"))
    await settle(monitored)
    row = await query_one("SELECT live, offline_since FROM monitored_channels WHERE id = %s", monitored["id"])
    assert row == {"live": 1, "offline_since": None}


async def test_kategorie_und_titel_werden_aktualisiert(live, twitch_live):
    monitored, twitch = twitch_live
    [message] = sent(live)
    content, view, image = message.content, message.view, message.embeds[0].image.url

    await twitch.twitch_process_notification(channel_update("Chill nach Ranked", "Just Chatting", "509658"))
    await settle(monitored)

    embed = message.embeds[0]
    assert embed.title == t("stream_live_title", streamer="shroud")
    assert embed.description == "Chill nach Ranked"
    assert [(f.name, f.value) for f in embed.fields] == [(t("stream_category"), "Just Chatting")]
    assert embed.image.url == image == PREVIEW
    assert embed.footer.text == NEXUS_FOOTER
    assert (message.content, message.view) == (content, view)   # Ping-Text und Button bleiben
    [(_, message_id, kwargs)] = edits(live)
    assert message_id == message.id and set(kwargs) == {"embed"}   # kein neuer Inhalt, kein erneuter Ping
    assert len(sent(live)) == 1


async def test_ohne_kategorie(live, twitch_live):
    monitored, twitch = twitch_live
    await twitch.twitch_process_notification(channel_update("Nur reden"))
    await settle(monitored)
    [message] = sent(live)
    assert message.embeds[0].fields == []


async def test_gleicher_stand_keine_bearbeitung(live, twitch_live):
    """Twitch schickt für eine Änderung manchmal mehrere Events; auch eine reine Sprach-Änderung kommt so an."""
    monitored, twitch = twitch_live
    await twitch.twitch_process_notification(channel_update("Ranked", "Valorant", "516575"))   # wie beim Start
    assert live_updates._pending.get(monitored["id"]) is None
    await twitch.twitch_process_notification(channel_update("Neu", "Valorant", "516575"))
    await settle(monitored)
    await twitch.twitch_process_notification(channel_update("Neu", "Valorant", "516575"))
    await settle(monitored)
    assert len(edits(live)) == 1


async def test_mehrere_wechsel_ergeben_eine_bearbeitung(live, twitch_live, monkeypatch):
    monitored, twitch = twitch_live
    monkeypatch.setattr(live_updates, "UPDATE_DELAY_SECONDS", 0.5)
    for title, category in (("A", "Fortnite"), ("B", "Minecraft"), ("C", "Just Chatting")):
        await twitch.twitch_process_notification(channel_update(title, category, category))
    assert edits(live) == []   # Wartezeit läuft noch
    await settle(monitored)
    [message] = sent(live)
    assert len(edits(live)) == 1
    assert (message.embeds[0].description, message.embeds[0].fields[0].value) == ("C", "Just Chatting")


async def test_offline_keine_bearbeitung(live, bot):
    """channel.update kommt auch, wenn jemand offline schon die Kategorie für später setzt."""
    monitored = await subscribe(live, "twitch", "tw-1", "shroud")
    await twitch_module.Twitch(bot).twitch_process_notification(channel_update("Morgen: Minecraft", "Minecraft"))
    assert live_updates._pending.get(monitored["id"]) is None
    assert await query_one("SELECT 1 AS x FROM live_streams") is None
    assert edits(live) == []


async def test_stream_endet_in_der_wartezeit(live, bot, twitch_live, monkeypatch, caplog):
    monitored, twitch = twitch_live
    monkeypatch.setattr(live_updates, "UPDATE_DELAY_SECONDS", 0.3)
    await twitch.twitch_process_notification(channel_update("Gleich Schluss", "Just Chatting"))
    await twitch.twitch_process_notification(twitch_event("offline"))
    await end_grace_period()
    await alert_dispatch.finish_ended_streams(bot)
    await settle(monitored)
    [message] = sent(live)
    assert message.embeds[0].title == t("stream_offline_title")   # nicht zurück auf „live“
    assert len(edits(live)) == 1
    assert "nicht aktualisiert" not in caplog.text   # sauber übersprungen, nicht abgebrochen


async def test_stand_ohne_laufenden_stream_wird_nicht_verwendet(live, twitch_live):
    """Stand ist noch da, der Stream aber beendet (z. B. Löschen fehlgeschlagen): nichts bearbeiten."""
    monitored, _ = twitch_live
    await query("UPDATE monitored_channels SET live = 0 WHERE id = %s", monitored["id"])
    assert await live_updates.update_live_messages(None, "twitch", monitored["id"], "shroud") == 0
    assert edits(live) == []


async def test_geloeschte_nachricht(live, twitch_live):
    monitored, twitch = twitch_live
    live.live.messages.clear()
    await twitch.twitch_process_notification(channel_update("Neu", "Minecraft"))
    await settle(monitored)   # kein Fehler
    assert (await db_live_streams.get(monitored["id"]))["category_name"] == "Minecraft"


async def test_mehrere_server(live, bot, twitch_live):
    """Jeder Server bekommt die Bearbeitung in seiner Sprache."""
    monitored, twitch = twitch_live
    other = await add_guild(bot, "English server")
    other.live = other.add_text_channel("live")
    await query("UPDATE guild_settings SET locale = 'en' WHERE guild_id = %s", other.id)
    await db_stream_alerts.add_subscription(other.id, other.live.id, monitored["id"], None)
    await db_stream_alerts.set_live_message((await db_stream_alerts.get_subscription(other.id, monitored["id"]))["id"],
                                            other.live.id, (await other.live.send(content="alt")).id)
    await twitch.twitch_process_notification(channel_update("Neu", "Minecraft"))
    await settle(monitored)
    [german] = sent(live)
    assert german.embeds[0].fields[0].name == t("stream_category")
    english = list(other.live.messages.values())[0]
    assert english.embeds[0].fields[0].name == t("stream_category", lang="en")


# ── Kick ────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def kick_live(live, monkeypatch):
    state = {"has_mature_content": True}

    async def details(broadcaster_id):
        return {"title": "Slots", "category": {"id": 28, "name": "Slots & Casino"},
                "has_mature_content": state["has_mature_content"], "thumbnail": None,
                "broadcaster_user": {"profile_picture": "https://files.kick.com/a.webp"}}
    monkeypatch.setattr(kick_module.systems.kick_api, "get_kick_livestream", details)
    return state


async def test_kick_ab_18_schon_im_ersten_alert(live, bot, kick_live):
    await subscribe(live, "kick", "k-1", "Trainwreck")
    await kick_module.Kick(bot).kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    [message] = sent(live)
    assert [(f.name, f.value) for f in message.embeds[0].fields] == [
        (t("stream_category"), "Slots & Casino"), (t("stream_mature"), t("stream_mature_value"))]


async def test_kick_ohne_ab_18_kein_hinweis(live, bot, kick_live):
    kick_live["has_mature_content"] = False
    await subscribe(live, "kick", "k-1", "Trainwreck")
    await kick_module.Kick(bot).kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    [message] = sent(live)
    assert [f.value for f in message.embeds[0].fields] == ["Slots & Casino"]


async def test_kick_metadata_aktualisiert_und_behaelt_vorschaubild(live, bot, kick_live):
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    kick = kick_module.Kick(bot)
    await kick.kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    await db_live_streams.set_image_attached(monitored["id"])   # Vorschaubild wurde schon nachgereicht

    await kick.kick_process_metadata(kick_metadata("Jetzt Fortnite", "Fortnite", mature=False))
    await settle(monitored)
    [message] = sent(live)
    embed = message.embeds[0]
    assert embed.description == "Jetzt Fortnite"
    assert [f.value for f in embed.fields] == ["Fortnite"]   # 🔞 weg
    assert embed.image.url == f"attachment://{live_embed.ATTACHED_IMAGE}"
    assert embed.thumbnail.url == "https://files.kick.com/a.webp"
    assert "attachments" not in edits(live)[-1][2]   # Anhang bleibt an der Nachricht

    await kick.kick_process_metadata(kick_metadata("Jetzt Fortnite", "Fortnite", mature=True))
    await settle(monitored)
    assert [f.name for f in message.embeds[0].fields] == [t("stream_category"), t("stream_mature")]


async def test_kick_metadata_ohne_ab_18_angabe_behaelt_den_wert(live, bot, kick_live):
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    kick = kick_module.Kick(bot)
    await kick.kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    await kick.kick_process_metadata(kick_metadata("Neuer Titel", "Slots & Casino"))
    await settle(monitored)
    assert (await db_live_streams.get(monitored["id"]))["mature"] == 1


async def test_kick_metadata_fuer_unbekannten_kanal(live, bot):
    await kick_module.Kick(bot).kick_process_metadata(kick_metadata("x", user_id="gibt-es-nicht"))   # kein Fehler


async def test_kick_webhook_leitet_metadata_weiter(bot, monkeypatch):
    received = []

    class KickCog:
        async def kick_process_metadata(self, data):
            received.append(("metadata", data))

        async def kick_process_notification(self, data):
            received.append(("status", data))
    monkeypatch.setattr(bot, "get_cog", lambda name: KickCog() if name == "Kick" else None, raising=False)

    server = WebhookServer(bot)

    async def valid(*args):
        return True
    monkeypatch.setattr(server, "_verify_kick_signature", valid)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        for i, event in enumerate(("livestream.metadata.updated", "livestream.status.updated")):
            response = await client.post("/webhooks/kick", json={"broadcaster": {"user_id": 1}},
                                         headers={KICK_MESSAGE_ID_HEADER: f"m-{i}", "Kick-Event-Type": event})
            assert response.status == 200
        await asyncio.gather(*list(server._tasks))
    finally:
        await client.close()
    assert [kind for kind, _ in received] == ["metadata", "status"]


# ── Abos bei den Plattformen ────────────────────────────────────────────────────────────────────

async def test_neuer_alert_legt_auch_das_update_abo_an(live, platforms):
    platforms.add("twitch", "shroud", "tw-1")
    added = await stream_alert_service.add_alert(live.id, "twitch", "shroud", live.live.id, None)
    row = await query_one("SELECT eventsub_update_id FROM monitored_channels WHERE id = %s", added.monitored_channel_id)
    assert row["eventsub_update_id"] == "twitch-upd-tw-1"


async def test_nachruesten_beim_start(live, platforms):
    old_twitch = await db_stream_alerts.get_or_create_monitored_channel("twitch", "tw-1", "shroud")
    old_kick = await db_stream_alerts.get_or_create_monitored_channel("kick", "k-1", "Trainwreck")
    youtube = await db_stream_alerts.get_or_create_monitored_channel("youtube", "UC1", "MKBHD")
    done = await db_stream_alerts.get_or_create_monitored_channel("twitch", "tw-2", "pokimane")
    await db_stream_alerts.set_eventsub_ids(done["id"], "on", "off", "schon-da")

    assert await stream_alert_service.add_missing_update_subscriptions(pause_seconds=0) == 2
    ids = {r["id"]: r["eventsub_update_id"] for r in await query("SELECT id, eventsub_update_id FROM monitored_channels")}
    assert ids == {old_twitch["id"]: "twitch-upd-tw-1", old_kick["id"]: "kick-upd-k-1",
                   youtube["id"]: None, done["id"]: "schon-da"}
    assert [c for c in platforms.calls if c[0] == "subscribe_update"] == [
        ("subscribe_update", "twitch", "tw-1"), ("subscribe_update", "kick", "k-1")]

    assert await stream_alert_service.add_missing_update_subscriptions(pause_seconds=0) == 0   # nichts doppelt


async def test_nachruesten_fehler_beim_naechsten_start_erneut(live, platforms):
    monitored = await db_stream_alerts.get_or_create_monitored_channel("twitch", "tw-1", "shroud")
    platforms.fail_subscriptions = True
    assert await stream_alert_service.add_missing_update_subscriptions(pause_seconds=0) == 0   # kein Fehler
    platforms.fail_subscriptions = False
    assert await stream_alert_service.add_missing_update_subscriptions(pause_seconds=0) == 1
    assert (await db_stream_alerts.get_monitored_channel_by_id(monitored["id"]))["eventsub_update_id"] == "twitch-upd-tw-1"


async def test_twitch_abos_bei_der_plattform(monkeypatch):
    bodies, deleted = [], []

    async def post(endpoint, body):
        bodies.append(body)
        return {"data": [{"id": f"sub-{len(bodies)}"}]}

    async def delete(endpoint, params):
        deleted.append(params["id"])
    monkeypatch.setattr(twitch_api, "helix_post", post)
    monkeypatch.setattr(twitch_api, "helix_delete", delete)

    ids = await twitch_api._twitch_create_subscriptions("tw-1")
    assert ids == {"online_id": "sub-1", "offline_id": "sub-2", "update_id": "sub-3"}
    assert [(b["type"], b["version"]) for b in bodies] == [
        ("stream.online", "1"), ("stream.offline", "1"), ("channel.update", "2")]
    assert all(b["condition"] == {"broadcaster_user_id": "tw-1"} for b in bodies)

    await twitch_api._twitch_delete_subscriptions(
        {"eventsub_online_id": "sub-1", "eventsub_offline_id": "sub-2", "eventsub_update_id": "sub-3"})
    assert deleted == ["sub-1", "sub-2", "sub-3"]


async def test_twitch_update_abo_scheitert_alert_trotzdem(monkeypatch):
    async def post(endpoint, body):
        if body["type"] == "channel.update":
            raise RuntimeError("Twitch-API-Fehler (409)")
        return {"data": [{"id": body["type"]}]}
    monkeypatch.setattr(twitch_api, "helix_post", post)
    ids = await twitch_api._twitch_create_subscriptions("tw-1")
    assert ids == {"online_id": "stream.online", "offline_id": "stream.offline", "update_id": None}


async def test_kick_abos_bei_der_plattform(monkeypatch):
    bodies, deleted = [], []

    async def post(endpoint, body):
        bodies.append(body)
        return {"data": [{"subscription_id": f"k-sub-{len(bodies)}"}]}

    async def delete(endpoint, params):
        deleted.append(params["id"])
    monkeypatch.setattr(kick_api, "kick_post", post)
    monkeypatch.setattr(kick_api, "kick_delete", delete)

    ids = await kick_api._kick_create_subscriptions("100")
    assert ids == {"online_id": "k-sub-1", "offline_id": None, "update_id": "k-sub-2"}
    assert [b["events"] for b in bodies] == [[{"name": "livestream.status.updated", "version": 1}],
                                             [{"name": "livestream.metadata.updated", "version": 1}]]
    await kick_api._kick_delete_subscriptions({"eventsub_online_id": "k-sub-1", "eventsub_update_id": "k-sub-2"})
    assert deleted == ["k-sub-1", "k-sub-2"]
