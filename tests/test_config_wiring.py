"""Jeder Aufrufer liest das richtige Feld aus config.settings() (Settings-Konzept, Schritt 1).

Die Platzhalter in conftest.py sind je Secret und je ID verschieden — liest eine Stelle das falsche Feld, fällt es
hier auf. Geprüft wird, was tatsächlich hinausgeht: Formulardaten, Header, Parameter, Registrierung."""
import types

import discord

from bot import Nexus
from cogs.owner_tools import OwnerTools
from cogs.support import Support
from config import settings
from integrations.webhook import WebhookServer
from lists import botboard, discordbotlist, topgg
from systems import kick_api, twitch_api, youtube_api
from tests.fakes import FakeInteraction


class FakeResponse:
    status = 200

    def __init__(self, payload=None):
        self._payload = payload or {"access_token": "token", "expires_in": 3600, "data": []}

    async def json(self, **_):
        return self._payload

    async def text(self):
        return ""

    def raise_for_status(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Ersetzt aiohttp.ClientSession: merkt sich jede Anfrage (Methode, URL, Keyword-Argumente)."""
    calls: list[tuple] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _record(self, method, url, **kwargs):
        FakeSession.calls.append((method, url, kwargs))
        return FakeResponse()

    def get(self, url, **kwargs):
        return self._record("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._record("POST", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._record(method, url, **kwargs)


def _patch_session(monkeypatch, *modules):
    FakeSession.calls = []
    for module in modules:
        monkeypatch.setattr(module.aiohttp, "ClientSession", FakeSession)


async def test_twitch_and_kick_tokens_use_their_own_client_credentials(monkeypatch):
    _patch_session(monkeypatch, twitch_api, kick_api)
    await twitch_api._fetch_new_token(FakeSession())
    await kick_api._fetch_new_token(FakeSession())
    (_, _, twitch), (_, _, kick) = FakeSession.calls
    s = settings()
    assert (twitch["data"]["client_id"], twitch["data"]["client_secret"]) == (s.twitch_client_id, s.twitch_client_secret)
    assert (kick["data"]["client_id"], kick["data"]["client_secret"]) == (s.kick_client_id, s.kick_client_secret)


async def test_twitch_helix_sends_client_id(monkeypatch):
    _patch_session(monkeypatch, twitch_api)

    async def token():
        return "token"
    monkeypatch.setattr(twitch_api, "get_app_token", token)
    await twitch_api.helix_get("users", {"login": "x"})
    assert FakeSession.calls[0][2]["headers"]["Client-Id"] == settings().twitch_client_id


async def test_twitch_eventsub_uses_the_webhook_secret(monkeypatch):
    secrets = []

    async def create(sub_type, broadcaster_id, callback_url, secret, **_):
        secrets.append(secret)
        return f"{sub_type}-id"
    monkeypatch.setattr(twitch_api, "create_eventsub_subscription", create)
    await twitch_api._twitch_create_subscriptions("123")
    assert secrets and set(secrets) == {settings().twitch_webhook_secret}


async def test_youtube_api_sends_the_api_key(monkeypatch):
    _patch_session(monkeypatch, youtube_api)
    await youtube_api._api_get("channels", {"id": "UC1"})
    assert FakeSession.calls[0][2]["params"]["key"] == settings().youtube_api_key


async def test_bot_lists_send_their_own_tokens(monkeypatch):
    _patch_session(monkeypatch, topgg, botboard, discordbotlist)
    bot = types.SimpleNamespace(user=discord.Object(1), guilds=[])
    await topgg._topgg_request("POST", "https://top.gg/api/x", {})
    await botboard.post_commands_to_botboard(bot)
    await discordbotlist.post_server_count_to_dbl(bot)
    headers = [kwargs["headers"]["Authorization"] for _, _, kwargs in FakeSession.calls]
    s = settings()
    assert headers == [f"Bearer {s.topgg_token}", s.botboard_token, f"Bot {s.dbl_token}"]


def test_webhook_server_takes_each_secret_from_its_field(bot):
    server = WebhookServer(bot)
    s = settings()
    assert server.app["dashboard_token"] == s.dashboard_token
    assert server.twitch_secret == s.twitch_webhook_secret
    assert server.topgg_secret == s.topgg_webhook_secret


def test_support_and_owner_commands_only_on_the_support_server():
    support_id = settings().support_guild_id
    for command in Support.__cog_app_commands__:
        assert command._guild_ids == [support_id], command.name
    assert OwnerTools.owner._guild_ids == [support_id]


async def test_broadcast_offers_dev_and_support_server(guild, bot, override_settings):
    override_settings(owner_id=guild.admin.id)
    inter = FakeInteraction(guild)
    command = next(c for c in OwnerTools.owner.commands if c.name == "broadcast")
    await command.callback(OwnerTools(bot), inter)
    view = inter.sent[0]["view"]
    assert (view.dev_guild_id, view.support_guild_id) == (settings().dev_guild_id, settings().support_guild_id)


def test_bot_knows_dev_and_support_server():
    nexus = Nexus()
    assert (nexus.dev_guild.id, nexus.support_guild.id) == (settings().dev_guild_id, settings().support_guild_id)
