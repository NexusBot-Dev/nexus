"""Live-Embed aus dem gespeicherten Stand des Streams (systems/live_embed.py, database/db_live_streams.py).

Der Umbau darf am Aussehen nichts ändern: Die alten Embed-Funktionen von Twitch, Kick und YouTube (Stand 5061202)
stehen hier unverändert als Vorlage, und das neue Embed muss für dieselben Daten genau gleich aussehen.
"""
import discord
import pytest

import integrations.kick as kick_module
import integrations.twitch as twitch_module
import integrations.youtube_polling as youtube_module
from database import db_live_streams, db_stream_alerts
from systems import alert_dispatch, live_embed
from systems.live_embed import build_live_embed
from tests.conftest import query, query_one
from tests import test_stream_alert_flow
from tests.test_stream_alert_flow import edits, end_grace_period, sent, subscribe, twitch_event
from config import NEXUS_FOOTER
from translations import TRANSLATIONS

LANGS = [TRANSLATIONS["de"], TRANSLATIONS["en"]]

live = test_stream_alert_flow.live   # Fixture: Server mit #live, Plattform-APIs nachgebaut


# ── Die alten Funktionen als Vorlage (unverändert aus integrations/*.py) ─────────────────────────

def old_twitch(lang, streamer_name, streamer_login, stream_details):
    embed = discord.Embed(
        title=lang.get("stream_live_title", "🔴 {streamer} is now live!").format(streamer=streamer_name),
        url=f"https://twitch.tv/{streamer_login}",
        color=discord.Color.purple(),
    )
    if stream_details:
        if stream_details.get("title"):
            embed.description = stream_details["title"]
        if stream_details.get("game_name"):
            embed.add_field(name=lang.get("stream_category", "🎮 Category"), value=stream_details["game_name"], inline=True)
        thumb = stream_details.get("thumbnail_url", "")
        if thumb:
            embed.set_image(url=thumb.replace("{width}", "1280").replace("{height}", "720"))
    return embed


def old_kick(lang, streamer_name, streamer_slug, event_data):
    embed = discord.Embed(
        title=lang.get("stream_live_title", "🔴 {streamer} is now live!").format(streamer=streamer_name),
        url=f"https://kick.com/{streamer_slug}",
        color=discord.Color.from_rgb(83, 252, 24),
    )
    title = event_data.get("title")
    if title:
        embed.description = title
    category = event_data.get("category", {})
    category_name = category.get("name") if isinstance(category, dict) else None
    if category_name:
        embed.add_field(name=lang.get("stream_category", "🎮 Category"), value=category_name, inline=True)
    profile_pic = (
        (event_data.get("broadcaster_user") or {}).get("profile_picture")
        or (event_data.get("broadcaster") or {}).get("profile_picture")
        or event_data.get("profile_picture")
    )
    if profile_pic:
        embed.set_thumbnail(url=profile_pic)
    return embed


def old_youtube(lang, streamer_name, status):
    embed = discord.Embed(
        title=lang.get("stream_live_title", "🔴 {streamer} is now live!").format(streamer=streamer_name),
        description=status.get("title", ""),
        url=f"https://youtube.com/watch?v={status['video_id']}",
        color=discord.Color.red(),
    )
    if status.get("thumbnail_url"):
        embed.set_image(url=status["thumbnail_url"])
    return embed


def posted(embed: discord.Embed) -> discord.Embed:
    """Wie früher gepostet: Die Fußzeile setzte der Versand (alert_dispatch) nach dem Bauen."""
    return embed.set_footer(text=NEXUS_FOOTER)


def rendered(embed: discord.Embed) -> dict:
    """Was Discord bekommt. Eine leere Beschreibung zeigt Discord nicht an — "" und keine sind gleich."""
    data = embed.to_dict()
    if data.get("description") == "":
        del data["description"]
    return data


TWITCH_DETAILS = [
    None,
    {},
    {"title": "Ranked bis Diamant", "game_id": "21779", "game_name": "League of Legends",
     "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_shroud-{width}x{height}.jpg"},
    {"title": "", "game_name": "", "thumbnail_url": ""},
    {"title": "Nur Titel"},
    {"game_name": "Just Chatting"},
]

KICK_DATA = [
    {"broadcaster": {"user_id": 1}},
    {"broadcaster": {"user_id": 1, "profile_picture": "https://files.kick.com/a.webp"}, "title": "Event-Titel"},
    {"broadcaster": {"user_id": 1}, "title": "Stream", "category": {"id": 15, "name": "Slots"},
     "broadcaster_user": {"profile_picture": "https://files.kick.com/b.webp"}, "thumbnail": "https://x/t.webp"},
    {"broadcaster": {"user_id": 1}, "title": "", "category": None, "profile_picture": "https://files.kick.com/c.webp"},
    {"broadcaster": {"user_id": 1}, "category": {"name": ""}},
]

YOUTUBE_STATUS = [
    {"video_id": "v1", "live_broadcast_content": "live", "title": "Live!", "thumbnail_url": "https://i.ytimg.com/v1.jpg"},
    {"video_id": "v2", "live_broadcast_content": "live"},
    {"video_id": "v3", "live_broadcast_content": "live", "title": ""},
]


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("details", TWITCH_DETAILS)
def test_twitch_sieht_aus_wie_vorher(lang, details):
    new = build_live_embed(lang, "twitch", "Shroud", twitch_module.stream_state("shroud", details))
    assert rendered(new) == rendered(posted(old_twitch(lang, "Shroud", "shroud", details)))


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("data", KICK_DATA)
def test_kick_sieht_aus_wie_vorher(lang, data):
    new = build_live_embed(lang, "kick", "Trainwreck", kick_module.stream_state("trainwreck", data))
    assert rendered(new) == rendered(posted(old_kick(lang, "Trainwreck", "trainwreck", data)))


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("status", YOUTUBE_STATUS)
def test_youtube_sieht_aus_wie_vorher(lang, status):
    new = build_live_embed(lang, "youtube", "MKBHD", youtube_module.stream_state(status))
    assert rendered(new) == rendered(posted(old_youtube(lang, "MKBHD", status)))


async def test_gespeicherter_stand_ergibt_dasselbe_embed(live):
    """Aus der Datenbank neu gebaut (Vorschaubild, später Änderungen) sieht es aus wie beim Posten."""
    cases = [("twitch", twitch_module.stream_state("shroud", details)) for details in TWITCH_DETAILS]
    cases += [("kick", kick_module.stream_state("trainwreck", data)) for data in KICK_DATA]
    cases += [("youtube", youtube_module.stream_state(status)) for status in YOUTUBE_STATUS]
    for i, (platform, stream) in enumerate(cases):
        monitored = await subscribe(live, platform, f"id-{i}", "Streamer")
        await db_live_streams.save(monitored["id"], stream)
        stored = await db_live_streams.get(monitored["id"])
        for lang in LANGS:
            assert rendered(build_live_embed(lang, platform, "Streamer", stored)) == \
                   rendered(build_live_embed(lang, platform, "Streamer", stream)), (platform, stream)


async def test_zu_lange_werte(live):
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    await db_live_streams.save(monitored["id"], {"url": "https://kick.com/x", "title": "x" * 300,
                                                 "avatar_url": "https://files.kick.com/" + "a" * 600, "category_id": 15})
    stored = await db_live_streams.get(monitored["id"])
    assert stored["title"] == "x" * 255
    assert stored["avatar_url"] is None   # abgeschnitten wäre der Link kaputt
    assert stored["category_id"] == "15"


# ── Stand beim Start, in der Schonfrist und am Ende ──────────────────────────────────────────────

async def stand(monitored):
    return await query_one("SELECT url, title, category_name, image_url, image_attached FROM live_streams "
                           "WHERE monitored_channel_id = %s", monitored["id"])


async def test_stand_lebt_so_lange_wie_der_stream(live, bot, monkeypatch):
    monitored = await subscribe(live, "twitch", "tw-1", "shroud")
    details = {"title": "Ranked", "game_id": "1", "game_name": "Valorant",
               "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_shroud-{width}x{height}.jpg"}

    async def get_stream(user_id):
        return details
    monkeypatch.setattr(twitch_module, "get_stream_by_user_id", get_stream)
    twitch = twitch_module.Twitch(bot)

    await twitch.twitch_process_notification(twitch_event("online"))
    assert await stand(monitored) == {
        "url": "https://twitch.tv/shroud", "title": "Ranked", "category_name": "Valorant",
        "image_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_shroud-1280x720.jpg", "image_attached": 0,
    }

    await twitch.twitch_process_notification(twitch_event("offline"))
    await alert_dispatch.finish_ended_streams(bot)
    assert await stand(monitored) is not None   # Schonfrist: noch derselbe Stream

    await end_grace_period()
    await alert_dispatch.finish_ended_streams(bot)
    assert await stand(monitored) is None


async def test_neuer_stream_ersetzt_den_alten_stand(live, bot):
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    await db_live_streams.save(monitored["id"], {"url": "https://kick.com/trainwreck", "title": "Alt"})
    await db_live_streams.set_image_attached(monitored["id"])

    kick = kick_module.Kick(bot)
    await kick.kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    assert await stand(monitored) == {"url": "https://kick.com/trainwreck", "title": "Kick-Stream",
                                      "category_name": None, "image_url": None, "image_attached": 0}


async def test_ende_loescht_nicht_den_stand_eines_neuen_streams(live):
    """Zwischen dem Abschluss des alten und dem Löschen startet schon der nächste Stream."""
    monitored = await subscribe(live, "twitch", "tw-1", "shroud")
    await query("UPDATE monitored_channels SET live = 1 WHERE id = %s", monitored["id"])
    await db_live_streams.save(monitored["id"], {"url": "https://twitch.tv/shroud", "title": "Neu"})
    await db_live_streams.delete_if_ended(monitored["id"])
    assert (await stand(monitored))["title"] == "Neu"

    await query("UPDATE monitored_channels SET live = 0 WHERE id = %s", monitored["id"])
    await db_live_streams.delete_if_ended(monitored["id"])
    assert await stand(monitored) is None


async def test_youtube_stand_und_ende(live, bot, monkeypatch):
    monitored = await subscribe(live, "youtube", "UCyt1", "MKBHD")
    await db_stream_alerts.set_youtube_playlist_id(monitored["id"], "UUyt1")
    status = {"video_id": "v1", "live_broadcast_content": "live", "title": "Live!", "thumbnail_url": "https://i.ytimg.com/v1.jpg"}

    async def video_status(playlist_id):
        return status
    monkeypatch.setattr(youtube_module, "get_latest_video_status", video_status)
    poller = object.__new__(youtube_module.YoutubePolling)
    poller.bot = bot

    await poller._check_channel(await db_stream_alerts.get_monitored_channel_by_id(monitored["id"]))
    assert (await stand(monitored))["url"] == "https://youtube.com/watch?v=v1"
    status["live_broadcast_content"] = "none"
    await poller._check_channel(await db_stream_alerts.get_monitored_channel_by_id(monitored["id"]))
    assert await stand(monitored) is None


async def test_alert_geht_raus_auch_wenn_speichern_scheitert(live, bot, monkeypatch):
    await subscribe(live, "twitch", "tw-1", "shroud")

    async def broken(*args):
        raise RuntimeError("DB weg")
    monkeypatch.setattr(db_live_streams, "save", broken)
    await twitch_module.Twitch(bot).twitch_process_notification(twitch_event("online"))
    [message] = sent(live)
    assert message.embeds[0].url == "https://twitch.tv/shroud"


# ── Kick-Vorschaubild ────────────────────────────────────────────────────────────────────────────

IMAGE = b"\x00" * 6000   # > 5 KB: gilt als fertiges Bild


class FakeResponse:
    status = 200
    headers = {"Content-Type": "image/webp", "Content-Length": str(len(IMAGE))}
    content_length = len(IMAGE)

    async def read(self):
        return IMAGE

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    def get(self, url, **kwargs):
        return FakeResponse()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.fixture
def kick_thumbnail(live, bot, monkeypatch):
    """Kick-Alert mit Vorschaubild; S3 ist sofort fertig, die 45 s Wartezeit entfallen."""
    async def details(broadcaster_id):
        return {"title": "Kick-Stream", "category": {"id": 15, "name": "Slots"}, "thumbnail": "https://images.kick.com/t.webp",
                "broadcaster_user": {"profile_picture": "https://files.kick.com/a.webp"}}
    monkeypatch.setattr(kick_module.systems.kick_api, "get_kick_livestream", details)
    monkeypatch.setattr(kick_module.aiohttp, "ClientSession", FakeSession)

    async def no_wait(seconds):
        return None
    monkeypatch.setattr(kick_module.asyncio, "sleep", no_wait)

    kick = kick_module.Kick(bot)
    tasks = []
    kick._spawn_background = lambda coro: tasks.append(coro)   # erst im Test ausführen
    return kick, tasks


async def test_vorschaubild_behaelt_einen_neueren_stand(live, kick_thumbnail):
    """Die Lücke von früher: Der Task schrieb das Embed vom Senden zurück und machte eine Änderung rückgängig."""
    kick, tasks = kick_thumbnail
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    await kick.kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    [message] = sent(live)
    assert [f.value for f in message.embeds[0].fields] == ["Slots"]

    # In der Zwischenzeit hat sich der Stand geändert (ab Schritt 2: Kategorie-Wechsel während des Streams)
    await query("UPDATE live_streams SET category_name = 'Just Chatting', title = 'Neuer Titel' "
                "WHERE monitored_channel_id = %s", monitored["id"])
    [task] = tasks
    await task

    embed = message.embeds[0]
    assert embed.description == "Neuer Titel"
    assert [f.value for f in embed.fields] == ["Just Chatting"]
    assert embed.image.url == f"attachment://{live_embed.ATTACHED_IMAGE}"
    assert embed.thumbnail.url == "https://files.kick.com/a.webp"
    assert embed.footer.text == NEXUS_FOOTER   # früher ging die Fußzeile beim Nachreichen verloren
    [(_, _, kwargs)] = edits(live)
    [file] = kwargs["attachments"]
    assert file.filename == live_embed.ATTACHED_IMAGE
    assert (await stand(monitored))["image_attached"] == 1

    # Später neu gebaut (z. B. bei einer Änderung) zeigt es weiter den Anhang
    stored = await db_live_streams.get(monitored["id"])
    assert build_live_embed({}, "kick", "Trainwreck", stored).image.url == f"attachment://{live_embed.ATTACHED_IMAGE}"


async def test_vorschaubild_nach_stream_ende_nicht_mehr(live, bot, kick_thumbnail):
    kick, tasks = kick_thumbnail
    await subscribe(live, "kick", "k-1", "Trainwreck")
    event = {"broadcaster": {"user_id": "k-1"}}
    await kick.kick_process_notification({**event, "is_live": True})
    await kick.kick_process_notification({**event, "is_live": False})
    await end_grace_period()
    await alert_dispatch.finish_ended_streams(bot)
    [message] = sent(live)
    ended = message.embeds[0]

    await tasks[0]
    assert message.embeds[0] is ended   # Offline-Nachricht bleibt
    assert len(edits(live)) == 1


async def test_vorschaubild_ohne_gespeicherten_stand(live, kick_thumbnail):
    kick, tasks = kick_thumbnail
    monitored = await subscribe(live, "kick", "k-1", "Trainwreck")
    await kick.kick_process_notification({"broadcaster": {"user_id": "k-1"}, "is_live": True})
    await query("DELETE FROM live_streams WHERE monitored_channel_id = %s", monitored["id"])
    await tasks[0]
    assert edits(live) == []
