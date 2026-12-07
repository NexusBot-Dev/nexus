"""Benachrichtigung bei neuen YouTube-Videos und Shorts (systems/youtube_uploads.py, integrations/youtube_polling.py,
db_youtube_uploads, Dashboard-Aktion set-uploads, Auswahl in /stream alerts).

Echte Datenbank und echter Ablauf der 15-Minuten-Abfrage; nur die YouTube-API und Discord sind nachgebaut.
"""
import logging
from datetime import datetime, timedelta, timezone

import discord
import pytest

import integrations.youtube_polling as youtube_module
from database import db_stream_alerts, db_youtube_uploads
from emojis import NexusEmojis
from systems import youtube_api, youtube_uploads
from tests import test_stream_alerts_panel as panel
from tests.conftest import query, query_one, t
from tests.fakes import FakeInteraction

SA = "stream_alerts"
cog, sa = panel.cog, panel.sa   # Fixtures aus den Tests von /stream alerts


class FakeYouTube:
    """Ein YouTube-Kanal mit Upload-Liste (neuestes zuerst), Video-Angaben und Shorts-Liste."""

    def __init__(self):
        self.uploads: list[str] = []
        self.videos: dict[str, dict] = {}
        self.shorts: set[str] = set()
        self.shorts_broken = False
        self.calls: list[tuple] = []

    def upload(self, video_id, *, title=None, minutes_ago=5, duration=600, short=False, stream=False, live="none"):
        self.uploads.insert(0, video_id)
        self.videos[video_id] = {
            "video_id": video_id, "title": title or f"Video {video_id}",
            "thumbnail_url": f"https://i.ytimg.com/{video_id}/hq.jpg",
            "large_thumbnail_url": f"https://i.ytimg.com/{video_id}/maxres.jpg",
            "live_broadcast_content": live, "is_stream": stream, "duration": duration,
            "published_at": datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        }
        if short:
            self.shorts.add(video_id)

    async def recent_uploads(self, playlist_id, count):
        self.calls.append(("playlistItems", playlist_id))
        return self.uploads[:count]

    async def get_videos(self, ids):
        self.calls.append(("videos", tuple(ids)))
        return {video_id: dict(self.videos[video_id]) for video_id in ids if video_id in self.videos}

    async def is_short(self, playlist_id, video_id):
        self.calls.append(("shorts", playlist_id, video_id))
        if self.shorts_broken:
            raise RuntimeError("YouTube-API-Fehler (400)")
        return video_id in self.shorts


@pytest.fixture
def yt(guild, bot, monkeypatch):
    guild.live = guild.add_text_channel("live")
    fake = FakeYouTube()
    monkeypatch.setattr(youtube_module, "get_recent_uploads", fake.recent_uploads)
    monkeypatch.setattr(youtube_module, "get_videos", fake.get_videos)
    monkeypatch.setattr(youtube_api, "is_short", fake.is_short)
    monkeypatch.setattr(youtube_uploads, "_shorts_check_warned", False)
    poller = object.__new__(youtube_module.YoutubePolling)   # ohne die Loops zu starten
    poller.bot = bot
    fake.poller = poller
    return fake


async def channel_with_sub(guild, *, name="MKBHD", channel_id="UCyt1", target=None, message=None):
    monitored = await db_stream_alerts.get_or_create_monitored_channel("youtube", channel_id, name)
    await db_stream_alerts.set_youtube_playlist_id(monitored["id"], "UU" + channel_id[2:])
    await db_stream_alerts.add_subscription(guild.id, (target or guild.live).id, monitored["id"], message)
    sub = await db_stream_alerts.get_subscription(guild.id, monitored["id"])
    return monitored, sub


async def poll(yt, monitored):
    await yt.poller._check_channel(await db_stream_alerts.get_monitored_channel_by_id(monitored["id"]))


def sent(guild):
    return [c[2] for c in guild.calls if c[0] == "channel.send"]


async def setup_channel(yt, guild, *, videos=True, shorts=False, ping=False, channel_id=None, message=None):
    """Kanal mit zwei alten Videos, Einstellungen gesetzt, erster Abruf schon gelaufen (Vorgeschichte da)."""
    monitored, sub = await channel_with_sub(guild)
    await db_youtube_uploads.save_settings(sub["id"], videos=videos, shorts=shorts, ping=ping,
                                           channel_id=channel_id, message=message)
    yt.upload("old1", minutes_ago=600)
    yt.upload("old2", minutes_ago=300)
    await poll(yt, monitored)
    assert sent(guild) == []
    return monitored, sub


# ── Erster Abruf und einmal melden ──────────────────────────────────────────────────────────────

async def test_erster_abruf_merkt_nur(yt, guild):
    monitored, sub = await channel_with_sub(guild)
    await db_youtube_uploads.save_settings(sub["id"], videos=True, shorts=True, ping=False, channel_id=None, message=None)
    yt.upload("a", minutes_ago=30)
    yt.upload("b", minutes_ago=10, duration=40, short=True)
    await poll(yt, monitored)
    assert sent(guild) == []   # sonst kämen direkt nach dem Hinzufügen alle Videos des letzten Tages
    rows = await query("SELECT video_id, kind FROM youtube_videos_seen ORDER BY video_id")
    assert rows == [{"video_id": "a", "kind": "video"}, {"video_id": "b", "kind": "short"}]


async def test_neues_video(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("new", title="Mein *neues* Video [4K]", duration=754)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.channel is guild.live
    assert message.content is None   # ohne Ping und ohne Nachricht
    [embed] = message.embeds
    assert embed.title == t("yt_upload_title_video", streamer="MKBHD")
    # Markdown entschärft, eckige Klammern würden den Link zerbrechen
    assert embed.description == r"**[Mein \*neues\* Video (4K)](https://youtube.com/watch?v=new)**"
    assert [(f.name, f.value) for f in embed.fields] == [(t("yt_upload_duration"), "12:34")]
    assert embed.image.url == "https://i.ytimg.com/new/maxres.jpg"
    assert embed.color == discord.Color.red()
    assert embed.footer.text
    [button] = message.view.children
    assert (button.label, button.url) == (t("yt_upload_button_video"), "https://youtube.com/watch?v=new")

    await poll(yt, monitored)   # dasselbe Video beim nächsten Abruf: nicht nochmal
    assert len(sent(guild)) == 1


async def test_laenge_mit_stunden(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("long", duration=2 * 3600 + 5 * 60 + 9)
    await poll(yt, monitored)
    assert sent(guild)[0].embeds[0].fields[0].value == "2:05:09"


async def test_altes_video_wird_nicht_gemeldet(yt, guild):
    """Z. B. ein altes Video, das von privat auf öffentlich gestellt wird."""
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("rerun", minutes_ago=25 * 60)
    await poll(yt, monitored)
    assert sent(guild) == []
    assert await query_one("SELECT kind FROM youtube_videos_seen WHERE video_id = 'rerun'") == {"kind": "video"}


async def test_geloeschtes_neueres_video_meldet_alte_nicht_nochmal(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("new")
    await poll(yt, monitored)
    yt.uploads.remove("new")   # gelöscht: old2 ist wieder das neueste
    await poll(yt, monitored)
    assert len(sent(guild)) == 1


# ── Shorts ──────────────────────────────────────────────────────────────────────────────────────

async def test_short_nur_wenn_eingeschaltet(yt, guild):
    monitored, sub = await setup_channel(yt, guild)
    yt.upload("s1", duration=45, short=True)
    await poll(yt, monitored)
    assert sent(guild) == []

    await db_youtube_uploads.save_settings(sub["id"], videos=True, shorts=True, ping=False, channel_id=None, message=None)
    yt.upload("s2", duration=45, short=True)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_short", streamer="MKBHD")
    assert message.view.children[0].url == "https://youtube.com/shorts/s2"


async def test_nur_shorts_ohne_videos(yt, guild):
    monitored, _ = await setup_channel(yt, guild, videos=False, shorts=True)
    yt.upload("v", duration=900)
    yt.upload("s", duration=30, short=True)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_short", streamer="MKBHD")


async def test_kurzes_querformat_video_ist_kein_short(yt, guild):
    """Bis 3 Minuten, aber nicht in der Shorts-Liste (z. B. Querformat): normales Video."""
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("clip", duration=120)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_video", streamer="MKBHD")
    assert ("shorts", "UUyt1", "clip") in yt.calls


async def test_lange_videos_ohne_shorts_abfrage(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("long", duration=181)
    await poll(yt, monitored)
    assert not [c for c in yt.calls if c[0] == "shorts"]   # über 3 Minuten: sicher kein Short, kostet nichts
    assert len(sent(guild)) == 1


async def test_shorts_liste_kaputt_kurze_gelten_als_short(yt, guild, caplog):
    monitored, _ = await setup_channel(yt, guild)
    yt.shorts_broken = True
    yt.upload("x1", duration=60)
    yt.upload("x2", duration=60)
    with caplog.at_level(logging.WARNING, logger="systems.youtube_uploads"):
        await poll(yt, monitored)
    assert sent(guild) == []   # Shorts aus: lieber eins zu wenig als eine Flut
    assert len([r for r in caplog.records if "Shorts-Liste" in r.getMessage()]) == 1   # nur einmal gewarnt
    assert await query("SELECT kind FROM youtube_videos_seen WHERE video_id IN ('x1', 'x2')") == [{"kind": "short"}] * 2


async def test_quota_beim_shorts_check_bricht_den_lauf_ab(yt, guild):
    monitored, _ = await setup_channel(yt, guild)

    async def quota(*args):
        raise youtube_api.QuotaExceededError()
    youtube_api.is_short = quota   # monkeypatch aus der Fixture stellt das Original wieder her
    yt.upload("q", duration=30)
    with pytest.raises(youtube_api.QuotaExceededError):
        await poll(yt, monitored)
    assert await query("SELECT 1 FROM youtube_videos_seen WHERE video_id = 'q'") == []   # nächster Lauf versucht es neu


# ── Mehrere Videos ──────────────────────────────────────────────────────────────────────────────

async def test_mehrere_videos_eine_nachricht(yt, guild):
    monitored, sub = await setup_channel(yt, guild, shorts=True)
    yt.upload("n1", title="Erstes", minutes_ago=14)
    yt.upload("n2", title="Zweites", minutes_ago=9, duration=50, short=True)
    yt.upload("n3", title="Drittes", minutes_ago=2)
    await poll(yt, monitored)
    [message] = sent(guild)
    [embed] = message.embeds
    assert embed.title == t("yt_upload_title_many", streamer="MKBHD", count=3)
    assert embed.description.splitlines() == [   # neuestes oben, Shorts markiert
        "▶️ [Drittes](https://youtube.com/watch?v=n3)",
        "📱 [Zweites](https://youtube.com/shorts/n2)",
        "▶️ [Erstes](https://youtube.com/watch?v=n1)",
    ]
    assert embed.image.url == "https://i.ytimg.com/n3/maxres.jpg"
    [button] = message.view.children
    assert (button.label, button.url) == (t("yt_upload_button_channel"), "https://youtube.com/channel/UCyt1")


async def test_mehrere_neue_aber_nur_eins_gewuenscht(yt, guild):
    monitored, _ = await setup_channel(yt, guild)   # Shorts aus
    yt.upload("v1", minutes_ago=10)
    yt.upload("s1", duration=20, short=True)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.embeds[0].title == t("yt_upload_title_video", streamer="MKBHD")
    assert message.view.children[0].url == "https://youtube.com/watch?v=v1"


async def test_ein_abruf_fuer_alle_neuen_videos(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.calls.clear()
    for n in range(3):
        yt.upload(f"m{n}")
    await poll(yt, monitored)
    assert [c for c in yt.calls if c[0] == "videos"] == [("videos", ("m2", "m1", "m0"))]
    assert [c for c in yt.calls if c[0] == "playlistItems"] == [("playlistItems", "UUyt1")]


# ── Einstellungen ───────────────────────────────────────────────────────────────────────────────

async def test_ohne_einstellungen_nichts(yt, guild):
    monitored, sub = await channel_with_sub(guild)
    yt.upload("old")
    await poll(yt, monitored)
    yt.upload("new")
    await poll(yt, monitored)
    assert sent(guild) == []
    assert await db_youtube_uploads.get_settings(sub["id"]) == db_youtube_uploads.DEFAULTS


async def test_ping_und_eigene_nachricht(yt, guild):
    role = guild.add_role("YT-Ping", 2)
    await db_stream_alerts.set_ping_role(guild.id, "youtube", role.id)
    monitored, _ = await setup_channel(yt, guild, ping=True, message="Neues Video!")
    yt.upload("new")
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.content == f"<@&{role.id}> Neues Video!"
    assert [r.id for r in message.allowed_mentions.roles] == [role.id]
    assert message.allowed_mentions.everyone is False


async def test_ohne_ping_keine_erwaehnung(yt, guild):
    role = guild.add_role("YT-Ping", 2)
    await db_stream_alerts.set_ping_role(guild.id, "youtube", role.id)
    monitored, _ = await setup_channel(yt, guild, message="Neu")
    yt.upload("new")
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.content == "Neu"
    assert message.allowed_mentions.roles is False


async def test_livestream_nachricht_wird_fuer_videos_nicht_benutzt(yt, guild):
    monitored, sub = await channel_with_sub(guild, message="Ich bin live!")
    await db_youtube_uploads.save_settings(sub["id"], videos=True, shorts=False, ping=False, channel_id=None, message=None)
    yt.upload("old")
    await poll(yt, monitored)
    yt.upload("new")
    await poll(yt, monitored)
    assert sent(guild)[0].content is None


async def test_eigener_zielkanal(yt, guild):
    videos = guild.add_text_channel("videos")
    monitored, _ = await setup_channel(yt, guild, channel_id=videos.id)
    yt.upload("new")
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.channel is videos


async def test_mehrere_server_je_eigene_einstellungen(yt, guild, bot):
    from tests.conftest import add_guild
    other = await add_guild(bot, name="Zweiter")
    other.live = other.add_text_channel("live")
    monitored, _ = await setup_channel(yt, guild)
    await db_stream_alerts.add_subscription(other.id, other.live.id, monitored["id"], None)
    other_sub = await db_stream_alerts.get_subscription(other.id, monitored["id"])
    await db_youtube_uploads.save_settings(other_sub["id"], videos=False, shorts=True, ping=False,
                                           channel_id=None, message=None)
    yt.upload("new")
    await poll(yt, monitored)
    assert len(sent(guild)) == 1
    assert sent(other) == []   # dort nur Shorts


async def test_ueber_dem_limit_nichts(yt, guild):
    """Wie bei den Live-Alerts: Nach Ablauf von Premium bekommen nur die ältesten Einträge etwas."""
    await channel_with_sub(guild, name="Erster", channel_id="UCfirst")
    monitored, sub = await channel_with_sub(guild, name="Zweiter", channel_id="UCsecond")
    await db_youtube_uploads.save_settings(sub["id"], videos=True, shorts=False, ping=False, channel_id=None, message=None)
    yt.upload("old")
    await poll(yt, monitored)
    yt.upload("new")
    await poll(yt, monitored)
    assert sent(guild) == []


async def test_eintrag_entfernt_einstellungen_weg(yt, guild):
    monitored, sub = await setup_channel(yt, guild)
    await db_stream_alerts.remove_subscription(guild.id, monitored["id"])
    assert await query("SELECT 1 FROM youtube_upload_settings") == []


# ── Livestreams ─────────────────────────────────────────────────────────────────────────────────

async def test_livestream_ist_kein_upload(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    yt.upload("stream", stream=True, live="live", duration=0)
    await poll(yt, monitored)
    [message] = sent(guild)   # nur der Live-Alert
    assert message.embeds[0].title != t("yt_upload_title_video", streamer="MKBHD")
    assert message.view.children[0].label == t("stream_watch_button")
    assert await query_one("SELECT kind FROM youtube_videos_seen WHERE video_id = 'stream'") == {"kind": "live"}

    yt.videos["stream"]["live_broadcast_content"] = "none"   # Stream vorbei, Aufzeichnung bleibt: kein Upload
    await poll(yt, monitored)
    assert len(sent(guild)) == 1


async def test_fehler_bei_uploads_stoppt_den_live_alert_nicht(yt, guild, monkeypatch):
    monitored, _ = await setup_channel(yt, guild)

    async def broken(*args):
        raise RuntimeError("DB weg")
    monkeypatch.setattr(youtube_uploads, "process_new_videos", broken)
    yt.upload("stream", stream=True, live="live", duration=0)
    await poll(yt, monitored)
    [message] = sent(guild)
    assert message.view.children[0].label == t("stream_watch_button")


# ── Aufräumen ───────────────────────────────────────────────────────────────────────────────────

async def test_aufraeumen_laesst_das_neueste_stehen(yt, guild):
    monitored, _ = await channel_with_sub(guild)
    other, _ = await channel_with_sub(guild, name="Andere", channel_id="UCother")
    await db_youtube_uploads.mark_seen(monitored["id"], [("alt1", "video"), ("alt2", "video"), ("neu", "video")])
    await db_youtube_uploads.mark_seen(other["id"], [("ruhig", "video")])
    await query("UPDATE youtube_videos_seen SET seen_at = NOW() - INTERVAL 40 DAY WHERE video_id IN ('alt1', 'ruhig')")
    await query("UPDATE youtube_videos_seen SET seen_at = NOW() - INTERVAL 20 DAY WHERE video_id = 'alt2'")
    assert await db_youtube_uploads.cleanup(30) == 1
    rows = await query("SELECT video_id FROM youtube_videos_seen ORDER BY video_id")
    # Der ruhige Kanal behält sein letztes Video — sonst würde sein nächster Upload nur gemerkt
    assert [r["video_id"] for r in rows] == ["alt2", "neu", "ruhig"]


async def test_aufraeumen_behaelt_vorgeschichte(yt, guild):
    monitored, _ = await setup_channel(yt, guild)
    await query("UPDATE youtube_videos_seen SET seen_at = NOW() - INTERVAL 60 DAY")
    await db_youtube_uploads.cleanup(30)
    yt.upload("new")
    await poll(yt, monitored)
    assert len(sent(guild)) == 1


# ── YouTube-API ─────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, seconds", [
    ("PT12M34S", 754), ("PT1H", 3600), ("PT45S", 45), ("P1DT2M", 86520), ("P0D", 0),
    ("", None), (None, None), ("PT", None), ("P", None), ("quatsch", None),
])
def test_dauer(value, seconds):
    assert youtube_api.parse_duration(value) == seconds


async def test_videos_abrufen(monkeypatch):
    calls = []

    async def api_get(endpoint, params):
        calls.append((endpoint, params))
        return {"items": [
            {"id": "v1", "snippet": {"title": "Hallo", "liveBroadcastContent": "none",
                                     "publishedAt": "2026-12-04T08:00:00Z",
                                     "thumbnails": {"high": {"url": "h"}, "maxres": {"url": "m"}}},
             "contentDetails": {"duration": "PT2M"}},
            {"id": "v2", "snippet": {"title": "Live", "liveBroadcastContent": "live", "thumbnails": {"high": {"url": "h2"}}},
             "contentDetails": {"duration": "P0D"}, "liveStreamingDetails": {}},
        ]}
    monkeypatch.setattr(youtube_api, "_api_get", api_get)
    videos = await youtube_api.get_videos(["v1", "v2", "privat"])
    assert calls == [("videos", {"part": "snippet,contentDetails,liveStreamingDetails", "id": "v1,v2,privat"})]
    assert videos["v1"] == {
        "video_id": "v1", "title": "Hallo", "thumbnail_url": "h", "large_thumbnail_url": "m",
        "live_broadcast_content": "none", "is_stream": False, "duration": 120,
        "published_at": datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc),
    }
    assert (videos["v2"]["is_stream"], videos["v2"]["large_thumbnail_url"], videos["v2"]["published_at"]) == (True, "h2", None)
    assert "privat" not in videos
    assert await youtube_api.get_videos([]) == {}


async def test_shorts_liste(monkeypatch):
    calls = []

    async def api_get(endpoint, params):
        calls.append(params)
        if params["playlistId"] == "UUSHnone":
            raise youtube_api.PlaylistNotFoundError()
        return {"items": [{"id": "x"}] if params["videoId"] == "short" else []}
    monkeypatch.setattr(youtube_api, "_api_get", api_get)
    assert await youtube_api.is_short("UUabc", "short") is True
    assert calls[0] == {"part": "id", "playlistId": "UUSHabc", "videoId": "short", "maxResults": 1}
    assert await youtube_api.is_short("UUabc", "video") is False
    assert await youtube_api.is_short("UUnone", "short") is False   # Kanal ohne Shorts


async def test_neueste_uploads(monkeypatch):
    async def api_get(endpoint, params):
        assert (endpoint, params["maxResults"]) == ("playlistItems", 5)
        return {"items": [{"contentDetails": {"videoId": "b"}}, {"contentDetails": {"videoId": "a"}}]}
    monkeypatch.setattr(youtube_api, "_api_get", api_get)
    assert await youtube_api.get_recent_uploads("UUx", 5) == ["b", "a"]

    async def missing(endpoint, params):
        raise youtube_api.PlaylistNotFoundError()
    monkeypatch.setattr(youtube_api, "_api_get", missing)
    assert await youtube_api.get_recent_uploads("UUx") == []


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

async def add_youtube(dash, guild):
    return await dash.ok(SA, "add", {"platform": "youtube", "username": "@mkbhd", "channel_id": str(guild.alerts.id)},
                         guild=guild, user=guild.admin)


async def test_dashboard_liste_nur_bei_youtube(dash, sa):
    await panel_add(dash, sa, "twitch", "shroud")
    added = await add_youtube(dash, sa)
    data = await dash.ok(SA, "list")
    assert "uploads" not in data["subscriptions"]["twitch"][0]
    assert data["subscriptions"]["youtube"][0]["uploads"] == {
        "videos": False, "shorts": False, "ping": False, "channel_id": None, "channel_name": None, "message": None}

    await dash.ok(SA, "set-uploads", {"monitored_channel_id": added["monitored_channel_id"], "videos": True,
                                      "shorts": False, "ping": True, "channel_id": str(sa.other.id), "message": " Neu! "})
    [entry] = (await dash.ok(SA, "list"))["subscriptions"]["youtube"]
    assert entry["uploads"] == {"videos": True, "shorts": False, "ping": True, "channel_id": str(sa.other.id),
                                "channel_name": "streams", "message": "Neu!"}


async def panel_add(dash, guild, platform, username):
    return await dash.ok(SA, "add", {"platform": platform, "username": username, "channel_id": str(guild.alerts.id)},
                         guild=guild, user=guild.admin)


async def test_dashboard_speichern_und_leeren(dash, sa):
    added = await add_youtube(dash, sa)
    mc_id = added["monitored_channel_id"]
    result = await dash.ok(SA, "set-uploads", {"monitored_channel_id": str(mc_id), "videos": True, "shorts": True,
                                               "ping": False, "channel_id": str(sa.other.id), "message": "Hi"})
    assert result["uploads"]["channel_id"] == str(sa.other.id)
    assert result["warning"] is None
    # Leerer Kanal = wie die Livestreams, leere Nachricht = keine
    result = await dash.ok(SA, "set-uploads", {"monitored_channel_id": mc_id, "videos": False, "shorts": False,
                                               "ping": False, "channel_id": "", "message": "   "})
    assert result["uploads"] == {"videos": False, "shorts": False, "ping": False, "channel_id": None,
                                 "channel_name": None, "message": None}


async def test_dashboard_pruefungen(dash, sa):
    youtube = await add_youtube(dash, sa)
    twitch = await panel_add(dash, sa, "twitch", "shroud")
    base = {"monitored_channel_id": youtube["monitored_channel_id"], "videos": True, "shorts": False, "ping": False}

    assert await dash.error(SA, "set-uploads", {**base, "message": "x" * 201}) == t("dash_err_sa_message_too_long")
    assert await dash.error(SA, "set-uploads", {**base, "channel_id": "999"}) == t("dash_err_channel_gone")
    assert await dash.error(SA, "set-uploads", {**base, "monitored_channel_id": 999999}) == t("dash_err_sa_not_found")
    for broken in ({**base, "videos": "true"}, {**base, "ping": None}, {**base, "channel_id": "abc"},
                   {**base, "message": ["x"]},
                   {**base, "monitored_channel_id": twitch["monitored_channel_id"]}):   # nur YouTube
        await dash.error(SA, "set-uploads", broken)
    assert await query("SELECT 1 FROM youtube_upload_settings") == []
    await dash.ok(SA, "set-uploads", {**base, "message": "x" * 200})


async def test_dashboard_fremder_server(dash, sa, bot):
    from tests.conftest import add_guild
    added = await add_youtube(dash, sa)
    other = await add_guild(bot, name="Fremd")
    assert await dash.error(SA, "set-uploads", {"monitored_channel_id": added["monitored_channel_id"], "videos": True,
                                                "shorts": False, "ping": False},
                            guild=other, user=other.admin) == t("dash_err_sa_not_found")


async def test_dashboard_hinweis_fehlende_rechte(dash, sa):
    added = await add_youtube(dash, sa)
    readonly = sa.add_text_channel("nur-lesen", bot_denied={"send_messages"})
    base = {"monitored_channel_id": added["monitored_channel_id"], "shorts": False, "ping": False,
            "channel_id": str(readonly.id)}
    result = await dash.ok(SA, "set-uploads", {**base, "videos": True})
    assert result["warning"] == t("alert_channel_missing_perms", channel="#nur-lesen", perms="Send Messages")
    assert (await dash.ok(SA, "set-uploads", {**base, "videos": False}))["warning"] is None   # aus: egal


# ── /stream alerts ──────────────────────────────────────────────────────────────────────────────

async def open_detail(cog, guild, platform_label, username):
    _, view = await panel.open_alerts(cog, guild)
    added = await panel.add_via_modal(view, guild, platform_label, username)
    overview = panel.shown(added)["view"]
    [select] = [i for i in overview.children if isinstance(i, discord.ui.Select)]
    option = next(o for o in select.options if username.lstrip("@").lower() in o.label.lower())
    return panel.shown(await panel.choose(select, guild, option.value))


def uploads_select(view):
    return next((i for i in view.children if getattr(i, "custom_id", None) == "nexus_sa_yt_uploads"), None)


async def test_auswahl_nur_bei_youtube(cog, sa):
    twitch = await open_detail(cog, sa, "Twitch", "shroud")
    assert uploads_select(twitch["view"]) is None
    assert [f.name for f in twitch["embed"].fields] == [t("alert_edit_channel_field"), t("alert_edit_message_field")]

    youtube = await open_detail(cog, sa, "YouTube", "@mkbhd")
    select = uploads_select(youtube["view"])
    assert [(o.value, o.default) for o in select.options] == [("videos", False), ("shorts", False), ("ping", False)]
    assert (select.min_values, select.max_values) == (0, 3)
    field = youtube["embed"].fields[-1]
    assert field.name == t("yt_uploads_field")
    assert field.value == f"{NexusEmojis.OFF} Videos · {NexusEmojis.OFF} Shorts · {NexusEmojis.OFF} Ping"


async def test_auswahl_speichert_und_behaelt_kanal_und_nachricht(cog, sa):
    youtube = await open_detail(cog, sa, "YouTube", "@mkbhd")
    sub = await query_one("SELECT id FROM guild_subscriptions")
    await db_youtube_uploads.save_settings(sub["id"], videos=False, shorts=False, ping=False,
                                           channel_id=sa.other.id, message="Aus dem Dashboard")
    interaction = FakeInteraction(sa)
    interaction.data = {"values": ["videos", "ping"]}
    await uploads_select(youtube["view"]).callback(interaction)
    assert await db_youtube_uploads.get_settings(sub["id"]) == {
        "videos": True, "shorts": False, "ping": True, "channel_id": sa.other.id, "message": "Aus dem Dashboard"}
    result = panel.shown(interaction)
    assert result["content"] == t("yt_uploads_saved", nexus_checkmark=NexusEmojis.CHECKMARK)
    assert result["embed"].fields[-1].value == (
        f"{NexusEmojis.CHECKMARK} Videos · {NexusEmojis.OFF} Shorts · {NexusEmojis.CHECKMARK} Ping\n"
        + t("yt_uploads_channel", channel=sa.other.mention))
    assert [(o.value, o.default) for o in uploads_select(result["view"]).options] == [
        ("videos", True), ("shorts", False), ("ping", True)]

    interaction = FakeInteraction(sa)
    interaction.data = {"values": []}   # nichts ausgewählt = alles aus
    await uploads_select(result["view"]).callback(interaction)
    assert (await db_youtube_uploads.get_settings(sub["id"]))["videos"] is False


async def test_auswahl_streamer_inzwischen_entfernt(cog, sa):
    youtube = await open_detail(cog, sa, "YouTube", "@mkbhd")
    await query("DELETE FROM guild_subscriptions")
    interaction = FakeInteraction(sa)
    interaction.data = {"values": ["videos"]}
    await uploads_select(youtube["view"]).callback(interaction)
    assert interaction.sent[-1]["content"].endswith(t("alerts_gone"))
    assert await query("SELECT 1 FROM youtube_upload_settings") == []


async def test_nur_eintraege_mit_videos_oder_shorts(yt, guild, bot):
    from tests.conftest import add_guild
    monitored, sub = await channel_with_sub(guild)
    other = await add_guild(bot, name="Zweiter")
    await db_stream_alerts.add_subscription(other.id, other.add_text_channel("live").id, monitored["id"], None)
    other_sub = await db_stream_alerts.get_subscription(other.id, monitored["id"])
    await db_youtube_uploads.save_settings(sub["id"], videos=False, shorts=True, ping=False, channel_id=None, message=None)
    await db_youtube_uploads.save_settings(other_sub["id"], videos=False, shorts=False, ping=True,
                                           channel_id=None, message=None)
    assert list(await db_youtube_uploads.get_enabled_for_channel(monitored["id"])) == [sub["id"]]
