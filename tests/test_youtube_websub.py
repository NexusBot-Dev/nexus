"""Push-Benachrichtigungen von YouTube (WebSub): systems/youtube_websub.py, Route /webhooks/youtube
(integrations/webhook.py), Verarbeitung in systems/youtube_uploads.handle_push und YoutubePolling.handle_push.

Echte Datenbank und echter Webhook-Server; nachgebaut sind nur der Hub von Google, die YouTube-API und Discord.
"""
import asyncio
import hashlib
import hmac
import logging
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer

from database import db_stream_alerts, db_youtube_uploads
from integrations.webhook import WebhookServer
from systems import stream_alert_service, youtube_api, youtube_uploads, youtube_websub
from tests.conftest import query, query_one, run, t
from tests import test_youtube_uploads as uploads_tests
from tests.test_youtube_uploads import channel_with_sub, poll, sent, setup_channel

yt = uploads_tests.yt   # Fixture: nachgebaute YouTube-API und die Abfrage ohne Loops

SECRET = "yt-push-" + "x" * 32
CHANNEL = "UCyt1"   # wie channel_with_sub
TOPIC = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={CHANNEL}"


@pytest.fixture(autouse=True)
def push_state(monkeypatch, override_settings):
    """Geheimnis gesetzt (Push an), Zustand im Speicher je Test leer."""
    override_settings(youtube_webhook_secret=SECRET)
    monkeypatch.setattr(youtube_websub, "_last_request", {})
    monkeypatch.setattr(youtube_websub, "_pending", {})
    monkeypatch.setattr(youtube_uploads, "_pending", set())
    monkeypatch.setattr(youtube_uploads, "_channel_locks", {})


class FakeHub:
    """Der Hub von Google: zeichnet Anfragen auf, antwortet mit `status` oder wirft `error`."""

    def __init__(self):
        self.requests: list[dict] = []
        self.status = 202
        self.error: Exception | None = None

    async def post(self, data):
        self.requests.append(dict(data))
        if self.error:
            raise self.error
        return self.status, "" if self.status == 202 else "Invalid topic"

    def modes(self):
        return [(r["hub.mode"], r["hub.topic"].rsplit("=", 1)[1]) for r in self.requests]


@pytest.fixture
def hub(monkeypatch):
    fake = FakeHub()
    monkeypatch.setattr(youtube_websub, "_post_hub", fake.post)
    return fake


@pytest.fixture
def push(yt, monkeypatch):
    """YouTube-API für den Push-Weg (handle_push holt Videos über youtube_api)."""
    monkeypatch.setattr(youtube_api, "get_videos", yt.get_videos)
    monkeypatch.setattr(youtube_api, "get_recent_uploads", yt.recent_uploads)
    return yt


class FakeCog:
    def __init__(self):
        self.pushes: list[tuple[str, str]] = []

    async def handle_push(self, channel_id, video_id):
        self.pushes.append((channel_id, video_id))


@pytest.fixture
def server(bot):
    server = WebhookServer(bot)
    server.cog = FakeCog()
    bot.get_cog = lambda name: server.cog if name == "YoutubePolling" else None
    return server


@pytest.fixture
def client(server):
    async def start():
        c = TestClient(TestServer(server.app))
        await c.start_server()
        return c
    c = run(start())
    yield c
    run(c.close())


def atom(*entries: tuple[str, str], deleted: str | None = None) -> bytes:
    items = "".join(
        f"""<entry><id>yt:video:{video}</id><yt:videoId>{video}</yt:videoId><yt:channelId>{channel}</yt:channelId>
        <title>Video {video}</title><published>2026-12-04T10:00:00+00:00</published></entry>"""
        for channel, video in entries)
    tomb = f'<at:deleted-entry ref="yt:video:{deleted}" when="2026-12-04T10:00:00+00:00"/>' if deleted else ""
    return f"""<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:at="http://purl.org/atompub/tombstones/1.0"
      xmlns="http://www.w3.org/2005/Atom">{tomb}{items}</feed>""".encode()


def signature(body: bytes, secret: str = SECRET) -> str:
    return "sha1=" + hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()


async def settle():
    """Hintergrund-Aufgaben (z. B. Abo nach dem Anlegen) laufen lassen."""
    for _ in range(5):
        await asyncio.sleep(0)


# ── Bausteine ───────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("topic, expected", [
    (TOPIC, CHANNEL),
    ("https://www.youtube.com/feeds/videos.xml?channel_id=UCabc", "UCabc"),
    ("https://youtube.com/xml/feeds/videos.xml?channel_id=UCabc", "UCabc"),
    ("http://www.youtube.com/xml/feeds/videos.xml?channel_id=UCabc", None),
    ("https://evil.example/xml/feeds/videos.xml?channel_id=UCabc", None),
    ("https://www.youtube.com/other?channel_id=UCabc", None),
    ("https://www.youtube.com/xml/feeds/videos.xml?channel_id=PLabc", None),
    ("https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCa&channel_id=UCb", None),
    ("https://www.youtube.com/xml/feeds/videos.xml", None),
    ("", None),
])
def test_kanal_aus_dem_thema(topic, expected):
    assert youtube_websub.channel_id_from_topic(topic) == expected


def test_signatur():
    body = atom((CHANNEL, "v1"))
    assert youtube_websub.signature_valid(body, signature(body))
    assert youtube_websub.signature_valid(body, signature(body).upper().replace("SHA1=", "sha1="))
    assert not youtube_websub.signature_valid(body + b" ", signature(body))
    assert not youtube_websub.signature_valid(body, signature(body, "falsch"))
    assert not youtube_websub.signature_valid(body, None)
    assert not youtube_websub.signature_valid(body, "sha1=")
    assert not youtube_websub.signature_valid(body, "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest())


def test_ohne_geheimnis_ist_keine_signatur_gueltig(override_settings):
    override_settings(youtube_webhook_secret="")
    body = atom((CHANNEL, "v1"))
    assert not youtube_websub.signature_valid(body, "sha1=" + hmac.new(b"", body, hashlib.sha1).hexdigest())


def test_xml_lesen():
    P = youtube_websub.Pushed
    assert youtube_websub.parse_notification(atom((CHANNEL, "v1"))) == [P(CHANNEL, "v1")]
    assert youtube_websub.parse_notification(atom((CHANNEL, "v1"), ("UCzwei", "v2"))) == [P(CHANNEL, "v1"), P("UCzwei", "v2")]
    assert youtube_websub.parse_notification(atom(deleted="v1")) == []   # gelöscht: nichts zu tun
    assert youtube_websub.parse_notification(b"<feed><entry>") == []
    assert youtube_websub.parse_notification(b"") == []
    assert youtube_websub.parse_notification(atom(("PLkein-kanal", "v1"))) == []
    # DOCTYPE mit Entität: ohne die Sperre käme "aaaa" als Video-ID heraus
    bomb = atom((CHANNEL, "&a;")).replace(b"<feed", b'<!DOCTYPE feed [<!ENTITY a "aaaa">]><feed', 1)
    assert youtube_websub.parse_notification(bomb) == []
    assert youtube_websub.parse_notification(atom((CHANNEL, "v1")) + b" " * youtube_websub.MAX_BODY) == []


def test_ablauf_aus_der_bestaetigung():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    assert youtube_websub.lease_expires("432000", now) == datetime(2026, 12, 9, 10, 0)
    assert youtube_websub.lease_expires(None, now) is None
    assert youtube_websub.lease_expires("-5", now) is None
    assert youtube_websub.lease_expires("bald", now) is None
    assert youtube_websub.lease_expires("٣٦٠٠", now) is None   # nur ASCII-Ziffern


def test_ablauf_hoechstens_die_angefragte_laufzeit():
    """Der Hub darf kürzen, nicht verlängern — auch riesige Werte enden bei LEASE_SECONDS (statt OverflowError)."""
    now = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    longest = datetime(2026, 12, 4, 10, 0) + timedelta(seconds=youtube_websub.LEASE_SECONDS)
    assert youtube_websub.lease_expires(str(youtube_websub.LEASE_SECONDS + 1), now) == longest
    assert youtube_websub.lease_expires("9" * 30, now) == longest


# ── Bestätigung (GET) ───────────────────────────────────────────────────────────────────────────

def verify(mode="subscribe", topic=TOPIC, challenge="abc123", lease="432000"):
    params = {"hub.mode": mode, "hub.topic": topic, "hub.challenge": challenge}
    if lease is not None:
        params["hub.lease_seconds"] = lease
    return params


async def asked(mode="subscribe", channel=CHANNEL):
    """Nexus stellt die Anfrage selbst beim (nachgebauten) Hub — erst danach passt eine Bestätigung."""
    assert await youtube_websub.request(mode, channel)


async def test_abo_fuer_ueberwachten_kanal_wird_bestaetigt(client, guild, yt, hub):
    monitored, _ = await channel_with_sub(guild)
    await asked()
    before = datetime.now(UTC).replace(tzinfo=None)
    response = await client.get("/webhooks/youtube", params=verify())
    assert response.status == 200
    assert await response.text() == "abc123"
    expires = (await query_one("SELECT youtube_websub_expires_at AS e FROM monitored_channels WHERE id = %s",
                               monitored["id"]))["e"]
    assert before + timedelta(days=5) - timedelta(seconds=5) <= expires <= before + timedelta(days=5, seconds=5)


async def test_abo_ohne_laufzeit_wird_bestaetigt_ohne_ablauf(client, guild, yt, hub):
    monitored, _ = await channel_with_sub(guild)
    await asked()
    response = await client.get("/webhooks/youtube", params=verify(lease=None))
    assert (response.status, await response.text()) == (200, "abc123")
    assert (await query_one("SELECT youtube_websub_expires_at AS e FROM monitored_channels WHERE id = %s",
                            monitored["id"]))["e"] is None


@pytest.mark.parametrize("params", [
    verify(topic="https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCunbekannt"),   # nicht überwacht
    verify(topic="https://evil.example/feed?channel_id=UCyt1"),
    verify(challenge=""),
    verify(mode="irgendwas"),
    {},
])
async def test_abo_wird_sonst_nicht_bestaetigt(client, guild, yt, hub, params):
    await channel_with_sub(guild)
    await asked()
    response = await client.get("/webhooks/youtube", params=params)
    assert response.status == 404
    assert await query("SELECT 1 FROM monitored_channels WHERE youtube_websub_expires_at IS NOT NULL") == []


async def test_kuendigung_nur_fuer_nicht_mehr_ueberwachte_kanaele(client, guild, yt, hub):
    await channel_with_sub(guild)
    await asked("unsubscribe")
    response = await client.get("/webhooks/youtube", params=verify(mode="unsubscribe"))
    assert response.status == 404   # sonst könnte ein Fremder unser Abo kündigen lassen

    await asked("unsubscribe", "UCweg")
    response = await client.get("/webhooks/youtube", params=verify(
        mode="unsubscribe", topic="https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCweg"))
    assert (response.status, await response.text()) == (200, "abc123")


async def test_ohne_eigene_anfrage_wird_nichts_bestaetigt(client, guild, yt):
    """Den GET kann jeder schicken: ohne Anfrage von Nexus weder eine Laufzeit eintragen (dann würde das Abo nie
    erneuert) noch kündigen — und die Antwort verrät nicht, ob der Kanal überwacht wird."""
    await channel_with_sub(guild)
    ten_years = str(10 * 365 * 24 * 3600)
    response = await client.get("/webhooks/youtube", params=verify(lease=ten_years))
    assert response.status == 404
    response = await client.get("/webhooks/youtube", params=verify(
        mode="unsubscribe", topic="https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCweg"))
    assert response.status == 404
    assert await query("SELECT 1 FROM monitored_channels WHERE youtube_websub_expires_at IS NOT NULL") == []


async def test_jede_anfrage_wird_nur_einmal_bestaetigt(client, guild, yt, hub):
    await channel_with_sub(guild)
    await asked()
    assert (await client.get("/webhooks/youtube", params=verify())).status == 200
    assert (await client.get("/webhooks/youtube", params=verify())).status == 404


async def test_alte_anfrage_wird_nicht_mehr_bestaetigt(client, guild, yt, hub):
    await channel_with_sub(guild)
    await asked()
    youtube_websub._pending[("subscribe", CHANNEL)] -= youtube_websub.PENDING_SECONDS + 1
    assert (await client.get("/webhooks/youtube", params=verify())).status == 404


async def test_vom_hub_abgelehnte_anfrage_wird_nicht_bestaetigt(client, guild, yt, hub):
    await channel_with_sub(guild)
    hub.status = 400
    assert not await youtube_websub.request("subscribe", CHANNEL)
    assert (await client.get("/webhooks/youtube", params=verify())).status == 404


async def test_zu_lange_laufzeit_wird_gekuerzt(client, guild, yt, hub):
    monitored, _ = await channel_with_sub(guild)
    await asked()
    before = datetime.now(UTC).replace(tzinfo=None)
    response = await client.get("/webhooks/youtube", params=verify(lease="9" * 30))
    assert response.status == 200
    expires = (await query_one("SELECT youtube_websub_expires_at AS e FROM monitored_channels WHERE id = %s",
                               monitored["id"]))["e"]
    assert expires <= before + timedelta(seconds=youtube_websub.LEASE_SECONDS + 5)


async def test_abgelehntes_abo_wird_geloggt(client, guild, hub, caplog):
    await asked()
    with caplog.at_level(logging.WARNING, logger="integrations.webhook"):
        response = await client.get("/webhooks/youtube", params={
            "hub.mode": "denied", "hub.topic": TOPIC, "hub.reason": "nope"})
    assert response.status == 200
    assert "abgelehnt" in caplog.text and "nope" in caplog.text


async def test_ablehnung_ohne_eigene_anfrage_wird_nicht_geloggt(client, guild, caplog):
    with caplog.at_level(logging.WARNING, logger="integrations.webhook"):
        response = await client.get("/webhooks/youtube", params={
            "hub.mode": "denied", "hub.topic": TOPIC, "hub.reason": "gefälscht"})
    assert response.status == 200
    assert "gefälscht" not in caplog.text


async def test_ohne_geheimnis_keine_bestaetigung(client, guild, yt, override_settings):
    await channel_with_sub(guild)
    override_settings(youtube_webhook_secret="")
    response = await client.get("/webhooks/youtube", params=verify())
    assert response.status == 404


# ── Benachrichtigung (POST) ─────────────────────────────────────────────────────────────────────

async def test_gueltige_benachrichtigung_wird_weitergegeben(client, server):
    body = atom((CHANNEL, "v1"), ("UCzwei", "v2"))
    response = await client.post("/webhooks/youtube", data=body, headers={"X-Hub-Signature": signature(body)})
    assert response.status == 204
    await settle()
    assert server.cog.pushes == [(CHANNEL, "v1"), ("UCzwei", "v2")]


@pytest.mark.parametrize("headers", [{}, {"X-Hub-Signature": "sha1=0000"}, {"X-Hub-Signature": "kaputt"}])
async def test_falsche_signatur_204_und_nichts_passiert(client, server, headers):
    body = atom((CHANNEL, "v1"))
    response = await client.post("/webhooks/youtube", data=body, headers=headers)
    assert response.status == 204   # WebSub: auch dann 2xx, sonst wiederholt der Hub
    await settle()
    assert server.cog.pushes == []


async def test_ohne_geheimnis_wird_nichts_verarbeitet(client, server, override_settings):
    override_settings(youtube_webhook_secret="")
    body = atom((CHANNEL, "v1"))
    response = await client.post("/webhooks/youtube", data=body,
                                 headers={"X-Hub-Signature": "sha1=" + hmac.new(b"", body, hashlib.sha1).hexdigest()})
    assert response.status == 204
    await settle()
    assert server.cog.pushes == []


async def test_zu_grosse_benachrichtigung(client, server):
    body = atom((CHANNEL, "v1")) + b" " * youtube_websub.MAX_BODY
    response = await client.post("/webhooks/youtube", data=body, headers={"X-Hub-Signature": signature(body)})
    assert response.status == 413
    assert server.cog.pushes == []


async def test_geloeschtes_video_und_kaputtes_xml(client, server):
    for body in (atom(deleted="v1"), b"<feed>"):
        response = await client.post("/webhooks/youtube", data=body, headers={"X-Hub-Signature": signature(body)})
        assert response.status == 204
    await settle()
    assert server.cog.pushes == []


# ── Verarbeitung ────────────────────────────────────────────────────────────────────────────────

async def handle(fake, channel_id, video_id):
    await fake.poller.handle_push(channel_id, video_id)


async def test_push_meldet_neues_video_sofort(push, guild):
    monitored, _ = await setup_channel(push, guild)
    push.upload("new", duration=754)
    push.calls.clear()
    await handle(push, CHANNEL, "new")
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_video", streamer="MKBHD")
    assert push.calls == [("videos", ("new",))]   # 1 Einheit, kein Abruf der Upload-Liste
    assert await query_one("SELECT kind FROM youtube_videos_seen WHERE video_id = 'new'") == {"kind": "video"}

    await handle(push, CHANNEL, "new")   # derselbe Push nochmal (z. B. Titel geändert)
    await poll(push, monitored)          # und die Abfrage danach
    assert len(sent(guild)) == 1


async def test_titelaenderung_eines_alten_videos(push, guild):
    await setup_channel(push, guild)
    push.calls.clear()
    await handle(push, CHANNEL, "old1")
    assert sent(guild) == []
    assert push.calls == []   # schon gesehen: keine API-Anfrage


async def test_video_noch_nicht_abrufbar_kommt_ueber_die_abfrage(push, guild):
    monitored, _ = await setup_channel(push, guild)
    await handle(push, CHANNEL, "privat")   # API kennt es (noch) nicht
    assert sent(guild) == []
    assert await query("SELECT 1 FROM youtube_videos_seen WHERE video_id = 'privat'") == []
    push.upload("privat")
    await poll(push, monitored)
    assert len(sent(guild)) == 1


async def test_unbekannter_kanal(push, guild):
    await setup_channel(push, guild)
    push.calls.clear()
    await handle(push, "UCunbekannt", "x")
    assert push.calls == [] and sent(guild) == []


async def test_kurzes_video_wird_nachgeprueft_und_als_short_gemeldet(push, guild, monkeypatch):
    await setup_channel(push, guild, shorts=True)
    monkeypatch.setattr(youtube_uploads, "SHORT_RECHECK_DELAYS", (0, 0))
    push.upload("s", duration=0)   # YouTube verarbeitet noch: Länge 0, noch nicht in der Shorts-Liste
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 1:   # beim zweiten Blick ist er fertig verarbeitet und ein Short
            push.videos["s"]["duration"] = 42
            push.shorts.add("s")
        await real_sleep(0)
    monkeypatch.setattr(youtube_uploads.asyncio, "sleep", fake_sleep)
    await youtube_uploads.handle_push(push.poller.bot, await db_stream_alerts.get_monitored_channel("youtube", CHANNEL),
                                      "s", recheck_delays=(120, 180))
    assert sleeps == [120]
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_short", streamer="MKBHD")


async def test_kurzes_video_ohne_shorts_liste_gilt_nach_5_minuten_als_video(push, guild, monkeypatch):
    await setup_channel(push, guild)
    push.upload("kurz", duration=90)
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr(youtube_uploads.asyncio, "sleep", fake_sleep)
    push.calls.clear()
    await youtube_uploads.handle_push(push.poller.bot, await db_stream_alerts.get_monitored_channel("youtube", CHANNEL),
                                      "kurz", recheck_delays=(120, 180))
    assert sleeps == [120, 180]
    assert [c[0] for c in push.calls].count("shorts") == 3   # sofort, nach 2 und nach 5 Minuten
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_video", streamer="MKBHD")


async def test_langes_video_wird_nicht_nachgeprueft(push, guild, monkeypatch):
    await setup_channel(push, guild)
    push.upload("lang", duration=181)

    async def no_sleep(delay):
        raise AssertionError("darf nicht warten")
    monkeypatch.setattr(youtube_uploads.asyncio, "sleep", no_sleep)
    push.calls.clear()
    await handle(push, CHANNEL, "lang")
    assert len(sent(guild)) == 1
    assert [c[0] for c in push.calls] == ["videos"]


async def test_abfrage_waehrend_des_nachpruefens_meldet_nicht_doppelt(push, guild):
    monitored, _ = await setup_channel(push, guild)
    push.upload("kurz", duration=90)
    task = asyncio.create_task(youtube_uploads.handle_push(
        push.poller.bot, await db_stream_alerts.get_monitored_channel("youtube", CHANNEL), "kurz",
        recheck_delays=(0.2,)))
    await asyncio.sleep(0.05)
    assert youtube_uploads.is_pending(monitored["id"], "kurz")
    await poll(push, monitored)   # läuft genau jetzt: lässt das Video aus
    assert sent(guild) == []
    await task
    assert len(sent(guild)) == 1
    assert not youtube_uploads.is_pending(monitored["id"], "kurz")


def slow_api(push, monkeypatch, *, push_delay=0.02, poll_delay=0.02):
    """Echte API-Anfragen dauern: Push und Abfrage laufen dabei ineinander."""
    def slow(delay):
        async def get_videos(ids):
            await asyncio.sleep(delay)
            return await push.get_videos(ids)
        return get_videos
    monkeypatch.setattr(youtube_api, "get_videos", slow(push_delay))
    monkeypatch.setattr(uploads_tests.youtube_module, "get_videos", slow(poll_delay))


async def test_push_und_abfrage_gleichzeitig_ein_post(push, guild, monkeypatch):
    monitored, _ = await setup_channel(push, guild)
    slow_api(push, monkeypatch)
    push.upload("new", duration=600)
    # Beide finden das Video „ungesehen“, bevor eine Seite es gemerkt hat — die Sperre je Kanal hält sie auseinander
    await asyncio.gather(handle(push, CHANNEL, "new"), poll(push, monitored))
    assert len(sent(guild)) == 1


async def test_abfrage_vor_dem_push_ein_post(push, guild, monkeypatch):
    """Die Abfrage hat das Video schon als ungesehen, braucht aber länger als der Push: Der Push wartet auf die
    Sperre und sieht danach, dass die Abfrage es schon gemeldet hat."""
    monitored, _ = await setup_channel(push, guild)
    slow_api(push, monkeypatch, push_delay=0.01, poll_delay=0.08)

    async def push_shortly_after():
        await asyncio.sleep(0.03)   # die Abfrage hat jetzt „ungesehen“ geprüft und wartet auf die API
        await handle(push, CHANNEL, "new")
    push.upload("new", duration=600)
    await asyncio.gather(poll(push, monitored), push_shortly_after())
    assert len(sent(guild)) == 1


async def test_doppelter_push_gleichzeitig_nur_ein_abruf(push, guild, monkeypatch):
    await setup_channel(push, guild)
    slow_api(push, monkeypatch)
    push.upload("new", duration=600)
    push.calls.clear()
    await asyncio.gather(handle(push, CHANNEL, "new"), handle(push, CHANNEL, "new"))
    assert len(sent(guild)) == 1
    assert push.calls == [("videos", ("new",))]   # der zweite Push kostet keine Einheit


async def test_kanal_waehrend_des_wartens_entfernt(push, guild, monkeypatch, caplog):
    monitored, _ = await setup_channel(push, guild)
    push.upload("kurz", duration=90)

    async def remove_meanwhile(delay):
        await db_stream_alerts.delete_monitored_channel(monitored["id"])
    monkeypatch.setattr(youtube_uploads.asyncio, "sleep", remove_meanwhile)
    with caplog.at_level(logging.ERROR):
        await handle(push, CHANNEL, "kurz")
    assert sent(guild) == []
    assert caplog.records == []   # still beendet, kein Fehler
    assert await query("SELECT 1 FROM youtube_videos_seen") == []


async def test_merken_bei_vorhandener_vorgeschichte_tut_nichts(push, guild):
    monitored, _ = await setup_channel(push, guild)
    push.upload("new")
    push.calls.clear()
    await youtube_uploads.remember_existing(await db_stream_alerts.get_monitored_channel_by_id(monitored["id"]))
    assert push.calls == [] and sent(guild) == []
    assert await query("SELECT 1 FROM youtube_videos_seen WHERE video_id = 'new'") == []   # die Abfrage meldet es noch


async def test_livestart_per_push_loest_den_live_alert_aus(push, guild):
    await setup_channel(push, guild)
    push.upload("stream", stream=True, live="live", duration=0)
    await handle(push, CHANNEL, "stream")
    [message] = sent(guild)   # Live-Alert, keine Video-Meldung
    assert message.view.children[0].label == t("stream_watch_button")
    assert (await db_stream_alerts.get_monitored_channel("youtube", CHANNEL))["live"]


async def test_geplanter_stream_per_push_loest_nichts_aus(push, guild):
    await setup_channel(push, guild)
    push.upload("geplant", stream=True, live="upcoming", duration=0)
    push.calls.clear()
    await handle(push, CHANNEL, "geplant")
    assert sent(guild) == []
    assert ("playlistItems", "UUyt1") not in push.calls   # keine Live-Prüfung


async def test_geplanter_stream_spaeter_live_und_beendet_per_push(push, guild):
    await setup_channel(push, guild)
    push.upload("geplant", stream=True, live="upcoming", duration=0)
    await handle(push, CHANNEL, "geplant")   # Push beim Anlegen: gemerkt als Stream, nichts gemeldet
    assert sent(guild) == []

    push.videos["geplant"]["live_broadcast_content"] = "live"
    await handle(push, CHANNEL, "geplant")   # Push beim Start (falls YouTube ihn schickt)
    [message] = sent(guild)
    assert message.view.children[0].label == t("stream_watch_button")
    assert (await db_stream_alerts.get_monitored_channel("youtube", CHANNEL))["live"]

    push.videos["geplant"]["live_broadcast_content"] = "none"
    await handle(push, CHANNEL, "geplant")   # Push beim Ende: Nachricht wird zu „Stream beendet“
    assert not (await db_stream_alerts.get_monitored_channel("youtube", CHANNEL))["live"]
    assert len(sent(guild)) == 1


async def test_live_per_push_und_abfrage_kein_doppelter_live_alert(push, guild):
    monitored, _ = await setup_channel(push, guild)
    push.upload("stream", stream=True, live="live", duration=0)
    await asyncio.gather(handle(push, CHANNEL, "stream"), poll(push, monitored))
    assert len(sent(guild)) == 1


async def test_kontingent_erschoepft_beim_push(push, guild, caplog):
    await setup_channel(push, guild)

    async def quota(ids):
        raise youtube_api.QuotaExceededError()
    youtube_api_get = youtube_api.get_videos
    try:
        youtube_api.get_videos = quota
        with caplog.at_level(logging.WARNING):
            await handle(push, CHANNEL, "x")
    finally:
        youtube_api.get_videos = youtube_api_get
    assert "Quota" in caplog.text
    assert sent(guild) == []


REAL_REMEMBER = youtube_uploads.remember_existing


@pytest.fixture
def platforms(platforms, monkeypatch):
    """Wie conftest, aber mit dem echten Merken der vorhandenen Videos (gegen die nachgebaute API)."""
    from systems.platform_registry import PLATFORM_HANDLERS
    monkeypatch.setattr(youtube_uploads, "remember_existing", REAL_REMEMBER)
    monkeypatch.setattr(PLATFORM_HANDLERS["youtube"], "delete_subscriptions", youtube_api._delete_youtube_subscriptions)
    return platforms


# ── Abos anlegen, kündigen, erneuern ────────────────────────────────────────────────────────────

async def test_neuer_kanal_merkt_vorhandene_videos_und_abonniert(push, guild, platforms, hub):
    platforms.add("youtube", "@mkbhd", CHANNEL, "MKBHD")
    push.upload("alt", minutes_ago=60)
    await stream_alert_service.add_alert(guild.id, "youtube", "@mkbhd", guild.live.id, None)
    await settle()
    assert hub.modes() == [("subscribe", CHANNEL)]
    [request] = hub.requests
    assert request == {
        "hub.mode": "subscribe", "hub.topic": TOPIC, "hub.callback": "https://hooks.trynexus.de/webhooks/youtube",
        "hub.verify": "async", "hub.secret": SECRET, "hub.lease_seconds": "864000",
    }
    monitored = await db_stream_alerts.get_monitored_channel("youtube", CHANNEL)
    assert monitored["youtube_uploads_playlist_id"] == "UUyt1"
    assert await query("SELECT video_id FROM youtube_videos_seen") == [{"video_id": "alt"}]   # gemerkt, nicht gemeldet
    assert sent(guild) == []

    # Der erste Push danach wird gemeldet — ohne die Vorgeschichte würde er nur gemerkt
    sub = await db_stream_alerts.get_subscription(guild.id, monitored["id"])
    await db_youtube_uploads.save_settings(sub["id"], videos=True, shorts=False, ping=False, channel_id=None, message=None)
    push.upload("new")
    await handle(push, CHANNEL, "new")
    assert len(sent(guild)) == 1


async def test_merken_und_abo_scheitern_kanal_wird_trotzdem_angelegt(push, guild, platforms, hub, caplog):
    platforms.add("youtube", "@mkbhd", CHANNEL, "MKBHD")
    hub.error = OSError("Hub nicht erreichbar")

    async def broken(*args):
        raise RuntimeError("API weg")
    youtube_api_recent = youtube_api.get_recent_uploads
    try:
        youtube_api.get_recent_uploads = broken
        with caplog.at_level(logging.WARNING):
            await stream_alert_service.add_alert(guild.id, "youtube", "@mkbhd", guild.live.id, None)
            await settle()
    finally:
        youtube_api.get_recent_uploads = youtube_api_recent
    assert await db_stream_alerts.get_monitored_channel("youtube", CHANNEL) is not None
    assert "nicht gemerkt" in caplog.text and "Hub nicht erreichbar" in caplog.text


async def test_ohne_geheimnis_kein_abo(push, guild, platforms, hub, override_settings):
    override_settings(youtube_webhook_secret="")
    platforms.add("youtube", "@mkbhd", CHANNEL, "MKBHD")
    await stream_alert_service.add_alert(guild.id, "youtube", "@mkbhd", guild.live.id, None)
    await settle()
    assert hub.requests == []
    assert await youtube_websub.renew_subscriptions(pause=0) == {"active": 0, "requested": 0, "failed": 0, "waiting": 0}
    assert hub.requests == []


async def test_letzter_server_entfernt_kanal_kuendigt_abo(push, guild, platforms, hub):
    platforms.add("youtube", "@mkbhd", CHANNEL, "MKBHD")
    await stream_alert_service.add_alert(guild.id, "youtube", "@mkbhd", guild.live.id, None)
    await settle()
    monitored = await db_stream_alerts.get_monitored_channel("youtube", CHANNEL)
    await stream_alert_service.remove_alert(guild.id, monitored)
    assert hub.modes() == [("subscribe", CHANNEL), ("unsubscribe", CHANNEL)]
    assert "hub.secret" not in hub.requests[1]
    assert await db_stream_alerts.get_monitored_channel("youtube", CHANNEL) is None


async def set_expires(monitored_id, delta: timedelta | None):
    value = None if delta is None else datetime.now(UTC).replace(tzinfo=None) + delta
    await db_youtube_uploads.set_websub_expires(monitored_id, value)


async def test_erneuern_nur_was_fehlt_oder_bald_ablaeuft(guild, yt, hub):
    neu, _ = await channel_with_sub(guild, name="Neu", channel_id="UCneu")
    lange, _ = await channel_with_sub(guild, name="Lange", channel_id="UClange")
    bald, _ = await channel_with_sub(guild, name="Bald", channel_id="UCbald")
    weg, _ = await channel_with_sub(guild, name="Abgelaufen", channel_id="UCweg")
    await set_expires(lange["id"], timedelta(days=5))
    await set_expires(bald["id"], timedelta(days=1))
    await set_expires(weg["id"], timedelta(hours=-1))
    stats = await youtube_websub.renew_subscriptions(pause=0)
    assert sorted(c for _, c in hub.modes()) == ["UCbald", "UCneu", "UCweg"]
    assert stats == {"active": 2, "requested": 3, "failed": 0, "waiting": 0}

    # Gleich danach nochmal (z. B. Neustart der Aufgabe): nicht erneut anfragen
    stats = await youtube_websub.renew_subscriptions(pause=0)
    assert len(hub.requests) == 3
    assert stats == {"active": 2, "requested": 0, "failed": 0, "waiting": 3}


async def test_erneuern_bei_fehler_des_hubs(guild, yt, hub, caplog):
    await channel_with_sub(guild)
    hub.status = 400
    with caplog.at_level(logging.WARNING, logger="systems.youtube_websub"):
        stats = await youtube_websub.renew_subscriptions(pause=0)
    assert stats["failed"] == 1
    assert "abgelehnt (400)" in caplog.text


async def test_erneuern_im_cog_loggt(guild, hub, yt, caplog):
    await channel_with_sub(guild)
    with caplog.at_level(logging.INFO, logger="integrations.youtube_polling"):
        await yt.poller.renew_websub.coro(yt.poller)
    assert "1 angefragt" in caplog.text
