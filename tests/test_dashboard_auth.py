"""Zugriffsschutz der Dashboard-Schnittstelle (dashboard/dashboard_auth.py) — gilt für alle Module."""
import asyncio
import copy
import logging

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cachetools import TTLCache

from dashboard import dashboard_auth, discord_auth_check, registry
from integrations.webhook import WebhookServer
from tests.conftest import add_guild, t
from tests.fakes import FakeGuild, FakeMember, _http_error, not_found

STATUS = "/api/dashboard/module/automod/status"


async def test_ohne_token_abgelehnt(dash, guild):
    status, body = await dash.raw(STATUS, {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id)}, token=None)
    assert (status, body["error"]) == (401, "missing_token")


async def test_falscher_token_abgelehnt(dash, guild):
    status, body = await dash.raw(STATUS, {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id)}, token="x" * 40)
    assert (status, body["error"]) == (401, "invalid_token")


@pytest.mark.parametrize("token", ["", "k" * 31])
async def test_leerer_oder_zu_kurzer_token_sperrt_die_api(bot, guild, token):
    server = WebhookServer(bot)
    server.app["dashboard_token"] = token
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        body = {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id)}
        # Auch der passende Token kommt nicht durch
        response = await client.post(STATUS, json=body, headers={"Authorization": f"Bearer {token}"})
        assert (response.status, (await response.json())["error"]) == (503, "dashboard_disabled")
    finally:
        await client.close()


async def test_token_mit_mindestlaenge_reicht(bot, guild):
    token = "k" * 32
    server = WebhookServer(bot)
    server.app["dashboard_token"] = token
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        body = {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id)}
        response = await client.post(STATUS, json=body, headers={"Authorization": f"Bearer {token}"})
        assert response.status == 200
    finally:
        await client.close()


async def test_kaputter_body_abgelehnt(dash):
    assert await dash.raw(STATUS, ["keine", "dict"]) == (400, {"ok": False, "error": "invalid_request"})
    assert await dash.raw(STATUS, {"acting_user_id": "1"}) == (400, {"ok": False, "error": "invalid_request"})


@pytest.mark.parametrize("guild_id", [" {id}", "+{id}", "{id} ", "0{id}x", "１２３", "1_2", "0", "1" * 21, "", None])
async def test_guild_id_nur_als_ziffern(dash, guild, guild_id):
    """Nur ASCII-Ziffern: int() nähme sonst auch Leerzeichen, "+", "_" oder andere Schriften an."""
    value = guild_id.format(id=guild.id) if isinstance(guild_id, str) else guild_id
    body = {"guild_id": value, "acting_user_id": str(guild.admin.id)}
    assert await dash.raw(STATUS, body) == (400, {"ok": False, "error": "invalid_request"})


async def test_guild_id_als_zahl_abgelehnt(dash, guild):
    """Das Dashboard schickt IDs als String (64-Bit-Zahlen verlieren in JavaScript Stellen)."""
    body = {"guild_id": guild.id, "acting_user_id": str(guild.admin.id)}
    assert await dash.raw(STATUS, body) == (400, {"ok": False, "error": "invalid_request"})


@pytest.mark.parametrize("user_id", ["0", "1" * 21, " 1"])
async def test_user_id_nur_als_ziffern(dash, guild, user_id):
    status, body = await dash.raw(STATUS, {"guild_id": str(guild.id), "acting_user_id": user_id})
    assert (status, body["error"]) == (401, "missing_user")


async def test_ohne_user_abgelehnt(dash, guild):
    status, body = await dash.raw(STATUS, {"guild_id": str(guild.id)})
    assert (status, body["error"]) == (401, "missing_user")


async def test_mitglied_ohne_rechte_abgelehnt(dash, guild):
    assert await dash.error("automod", "status", user=guild.member, status=403) == "guild_access_denied"


async def test_server_verwalten_reicht(dash, guild):
    await dash.ok("automod", "status", user=guild.moderator)


async def test_owner_ohne_rollen_darf(dash, guild):
    await dash.ok("automod", "status", user=guild.owner)


async def test_fremder_server_abgelehnt(dash, guild):
    """Der Bot ist auf dem anderen Server nicht — auch ein Admin von hier kommt nicht dran."""
    other = FakeGuild(name="Fremd")
    assert await dash.error("automod", "status", guild=other, user=guild.admin, status=403) == "guild_access_denied"


async def test_unbekannte_aktion(dash):
    assert await dash.error("automod", "gibt-es-nicht", status=404) == "unknown_action"


async def test_fehler_in_dashboard_sprache(dash):
    """Fehlermeldungen kommen in der Sprache des Dashboards, nicht der Bot-Sprache des Servers."""
    assert await dash.error("automod", "set-honeypot-text", {"warn_text": "x"}, lang="en") == t("dash_err_am_honeypot_missing", "en")
    assert await dash.error("automod", "set-honeypot-text", {"warn_text": "x"}, lang="de") == t("dash_err_am_honeypot_missing", "de")


# ── Mitglieder, die nicht im Cache des Bots stehen (chunk_guilds_at_startup=False) ──────────────


class Uncached:
    """Der Bot kennt die Mitglieder nur über fetch_member. Wie bei Discord liefert jeder Abruf einen eigenen
    Stand (Kopie): Ändern sich danach die Rollen, sieht ein zwischengespeicherter Member das nicht."""

    def __init__(self, guild, monkeypatch):
        self.fetched: list[int] = []
        members = guild.members_by_id
        me = guild.me
        monkeypatch.setattr(guild, "get_member", lambda user_id: me if user_id == me.id else None)

        async def fetch_member(user_id):
            self.fetched.append(user_id)
            await asyncio.sleep(0.01)   # echte API-Anfrage: andere Anfragen laufen in der Zeit weiter
            member = members.get(user_id)
            if member is None:
                raise not_found(10007)
            snapshot = copy.copy(member)
            snapshot.roles = list(member.roles)
            return snapshot

        monkeypatch.setattr(guild, "fetch_member", fetch_member)


@pytest.fixture
def uncached(guild, monkeypatch):
    return Uncached(guild, monkeypatch)


@pytest.fixture
def clock(monkeypatch):
    """Uhr für den Zwischenspeicher, die der Test selbst vorstellt."""
    now = [1000.0]
    cache = TTLCache(maxsize=100, ttl=discord_auth_check.FETCHED_MEMBER_SECONDS, timer=lambda: now[0])
    monkeypatch.setattr(discord_auth_check, "_fetched_members", cache)
    return now


async def test_gleichzeitige_anfragen_holen_das_mitglied_nur_einmal(dash, guild, uncached):
    """Eine Dashboard-Seite schickt mehrere Anfragen auf einmal — Discord wird nur einmal gefragt."""
    await asyncio.gather(*(dash.ok("automod", "status") for _ in range(7)))
    await dash.ok("automod", "status")
    assert uncached.fetched == [guild.admin.id]


async def test_kein_mitglied_wird_nicht_zwischengespeichert(dash, guild, uncached):
    """Wer (noch) kein Mitglied ist, wird jedes Mal neu geprüft — ein gerade Beigetretener wartet nicht."""
    stranger_id = 4_242
    for _ in range(2):
        status, body = await dash.raw(STATUS, {"guild_id": str(guild.id), "acting_user_id": str(stranger_id)})
        assert (status, body["error"]) == (403, "guild_access_denied")
    assert uncached.fetched == [stranger_id, stranger_id]


async def test_entzogene_rechte_gelten_nach_ablauf_des_zwischenspeichers(dash, guild, uncached, clock):
    await dash.ok("automod", "status", user=guild.moderator)
    guild.moderator.roles.remove(guild.mod_role)   # „Server verwalten“ entzogen

    clock[0] += discord_auth_check.FETCHED_MEMBER_SECONDS - 1
    await dash.ok("automod", "status", user=guild.moderator)   # noch der zwischengespeicherte Stand

    clock[0] += 2
    assert await dash.error("automod", "status", user=guild.moderator, status=403) == "guild_access_denied"
    assert uncached.fetched == [guild.moderator.id, guild.moderator.id]


async def test_discord_stoerung_wird_nicht_zwischengespeichert(dash, guild, uncached, monkeypatch):
    """503 bei einer Discord-Störung; die nächste Anfrage fragt erneut."""
    fetch = guild.fetch_member
    failures = [_http_error(discord.DiscordServerError, 503, 0, "Service Unavailable")]

    async def flaky(user_id):
        if failures:
            raise failures.pop()
        return await fetch(user_id)

    monkeypatch.setattr(guild, "fetch_member", flaky)
    assert await dash.error("automod", "status", status=503) == "discord_unavailable"
    await dash.ok("automod", "status")


# ── Interne Fehlertexte gehen nicht an den Admin ────────────────────────────────────────────────

async def test_valueerror_text_geht_ins_log_nicht_ins_dashboard(dash, monkeypatch, caplog):
    """Ein ValueError (z. B. aus einer Spalten-Whitelist in database/) ist ein Programm- oder Eingabefehler: Der Admin
    sieht nur "Ungültige Anfrage", der Text mit Spaltennamen steht im Log."""
    from dashboard import registry

    async def boom(ctx):
        raise ValueError("update_guild: unbekannte Spalte(n): geheim")

    monkeypatch.setitem(registry._MODULE_ACTIONS, "test", {"boom": boom})
    with caplog.at_level(logging.WARNING, logger="integrations.webhook"):
        assert await dash.error("test", "boom") == t("dash_err_invalid_request")
    assert "geheim" in caplog.text


async def test_valueerror_bei_einstellungen_geht_ins_log(dash, guild, monkeypatch, caplog):
    from dashboard import settings as dashboard_settings

    async def boom(guild_id, fields, lang, *, actor):
        raise ValueError("interne Grenze 42")

    monkeypatch.setattr(dashboard_settings, "update_settings", boom)
    body = {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id), "lang": "de", "fields": {}}
    with caplog.at_level(logging.WARNING, logger="integrations.webhook"):
        assert await dash.raw("/api/dashboard/settings", body) == (400, {"ok": False, "error": t("dash_err_invalid_request")})
    assert "interne Grenze 42" in caplog.text


async def test_fertig_uebersetzter_fehler_kommt_unveraendert_an(dash, monkeypatch):
    """RenderedError trägt schon übersetzten Text (z. B. issue_text aus systems/hierarchy)."""
    from dashboard import registry

    async def rendered(ctx):
        raise registry.RenderedError("Nexus fehlt das Recht „Rollen verwalten“.")

    monkeypatch.setitem(registry._MODULE_ACTIONS, "test", {"rendered": rendered})
    assert await dash.error("test", "rendered") == "Nexus fehlt das Recht „Rollen verwalten“."


# ── Rate-Limit für schreibende Aktionen ─────────────────────────────────────────────────────────
# Schreibende Aktionen lösen Discord-Aufrufe aus; jede abgelehnte Antwort zählt gegen die IP des Bots.

WRITE = ("embeds", "delete", {"embed_id": "1"})   # schreibt; schlägt hier fachlich fehl, zählt aber trotzdem


async def use_up_write_limit(dash):
    for _ in range(dashboard_auth.WRITE_LIMIT_MAX_REQUESTS):
        assert await dash.error(*WRITE) == t("dash_err_embed_not_found")


async def test_schreibende_aktionen_eng_begrenzt(dash):
    await use_up_write_limit(dash)
    status, body = await dash.action(*WRITE)
    assert (status, body["error"]) == (429, "rate_limited")
    assert 1 <= body["retry_after"] <= dashboard_auth.WRITE_LIMIT_WINDOW_SECONDS
    # Lesen hat ein eigenes, großzügigeres Limit und geht weiter
    await dash.ok("automod", "status")


async def test_schreib_limit_gilt_pro_user_ueber_alle_server(dash, guild, bot):
    """Ein Konto kann beliebig viele eigene Server anlegen — das Limit beginnt nicht auf jedem Server neu."""
    other = await add_guild(bot)
    same_user = FakeMember(other, "admin", [other.admin_role], id=guild.admin.id)   # derselbe User, auch dort Admin
    other.members_by_id[same_user.id] = same_user
    await dash.ok("automod", "status", guild=other, user=same_user)

    await use_up_write_limit(dash)
    status, body = await dash.action(*WRITE, guild=other, user=same_user)
    assert (status, body["error"]) == (429, "rate_limited")


async def test_einstellungen_speichern_zaehlt_als_schreibend(dash, guild):
    await use_up_write_limit(dash)
    body = {"guild_id": str(guild.id), "acting_user_id": str(guild.admin.id), "lang": "de", "fields": {}}
    status, response = await dash.raw("/api/dashboard/settings", body)
    assert (status, response["error"]) == (429, "rate_limited")


async def test_schreib_limit_pro_user(dash, guild):
    await use_up_write_limit(dash)
    await dash.error("embeds", "delete", {"embed_id": "1"}, user=guild.owner)   # anderer User: eigenes Limit


@pytest.mark.parametrize("module, action, read", [
    ("embeds", "list", True), ("tickets", "list-open", True), ("tickets", "get-form", True),
    ("automod", "status", True), ("guild", "health-issues", True), ("stream_alerts", "schedule", True),
    ("embeds", "post-now", False), ("automod", "create-honeypot", False), ("guild", "health-dismiss", False),
    ("guild", "leave", False),
    ("embeds", "schedule", False),   # gleicher Name wie stream_alerts/schedule, plant aber (schreibt)
    ("embeds", "status", False),     # "status" ist nur bei automod lesend eingetragen
    ("automod", "neue-aktion", False),   # unbekannt = schreibend: neue Aktionen sind von selbst eng begrenzt
])
def test_lesend_oder_schreibend(module, action, read):
    assert dashboard_auth.is_read_action(module, action) is read


def test_lesende_aktionen_gibt_es_alle():
    """Ein Tippfehler in READ_ACTIONS fiele sonst nicht auf: Die Aktion zählte still als schreibend."""
    unknown = [entry for entry in dashboard_auth.READ_ACTIONS if registry.get_handler(*entry.split("/", 1)) is None]
    assert unknown == []
