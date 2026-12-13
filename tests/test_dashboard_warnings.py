"""Verwarnungen im Dashboard: moderation/list-warnings, remove-warning und clear-warnings
(dashboard/moderation.py) mit db_warnings.get_guild_warnings."""
from datetime import datetime, timedelta

import discord
import pytest

from dashboard import moderation as dash_moderation
from database import db_settings, db_warnings
from tests.conftest import add_guild, query, run, t
from tests.fakes import FakeRole, next_id

START = datetime(2026, 11, 1, 12, 0)


async def warn(guild, user_id: int, *, moderator_id: int | None = None, reason: str = "Spam", minutes: int = 0) -> int:
    """Verwarnung mit festem Zeitpunkt (START + minutes), gibt die id zurück."""
    await query(
        "INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at) VALUES (%s, %s, %s, %s, %s)",
        guild.id, user_id, moderator_id or guild.admin.id, reason, START + timedelta(minutes=minutes),
    )
    rows = await query("SELECT MAX(id) AS id FROM warnings")
    return rows[0]["id"]


async def remaining(guild) -> list[int]:
    return [r["id"] for r in await query("SELECT id FROM warnings WHERE guild_id = %s ORDER BY id", guild.id)]


class FakeUser:
    """Ein discord.User, der kein Mitglied des Servers ist."""

    def __init__(self, name: str):
        self.id = next_id()
        self.name = self.display_name = name
        self.mention = f"<@{self.id}>"

    def __str__(self):
        return self.name


def user(name: str) -> FakeUser:
    return FakeUser(name)


@pytest.fixture
def log_channel(guild):
    channel = guild.add_text_channel("mod-log")
    run(db_settings.update_guild(guild.id, log_channel_id=channel.id))
    return channel


@pytest.fixture
def mod_with_moderate(guild):
    """Darf ins Dashboard (Server verwalten) und Mitglieder moderieren, ist aber kein Administrator."""
    role = FakeRole(guild, "Mod+", 6, discord.Permissions(manage_guild=True, moderate_members=True))
    guild.role_list.append(role)
    return guild.add_member("modplus", role)


def log_titles(channel) -> list[str]:
    return [e.title for m in channel.messages.values() for e in m.embeds]


# ── Liste ─────────────────────────────────────────────────────────────────────────────────────────

async def test_liste_leer(dash):
    data = await dash.ok("moderation", "list-warnings")
    assert data == {"members": [], "truncated": False, "can_remove": True, "can_clear": True}


async def test_liste_gruppiert_nach_mitglied_neueste_zuerst(dash, guild):
    other = guild.add_member("Zweiter")
    a1 = await warn(guild, guild.member.id, reason="Eins", minutes=0)
    b1 = await warn(guild, other.id, reason="Anderer", minutes=5)
    a2 = await warn(guild, guild.member.id, reason="Zwei", minutes=10)

    data = await dash.ok("moderation", "list-warnings")
    members = data["members"]
    assert [m["user_id"] for m in members] == [str(guild.member.id), str(other.id)]
    first = members[0]
    assert first["username"] == "member"
    assert first["avatar_url"] == guild.member.display_avatar.url
    assert first["last_at"] == "2026-11-01T12:10:00+00:00"
    assert [(w["id"], w["reason"]) for w in first["warnings"]] == [(a2, "Zwei"), (a1, "Eins")]
    assert first["warnings"][1]["created_at"] == "2026-11-01T12:00:00+00:00"
    assert [w["id"] for w in members[1]["warnings"]] == [b1]


async def test_liste_nur_dieser_server(dash, guild, bot):
    other_guild = await add_guild(bot)
    await warn(other_guild, guild.member.id)
    assert (await dash.ok("moderation", "list-warnings"))["members"] == []


async def test_liste_mitglied_fehlt(dash, guild):
    """Rennen mit dem Verlassen: Verwarnung ist noch da, das Mitglied nicht mehr."""
    gone = next_id()
    await warn(guild, gone)
    entry = (await dash.ok("moderation", "list-warnings"))["members"][0]
    assert entry["user_id"] == str(gone)
    assert entry["username"] is None and entry["avatar_url"] is None


async def test_liste_laedt_mitgliederliste_nach(dash, guild):
    """Der Bot lädt Mitgliederlisten nicht beim Start — sonst fehlen Namen und Profilbilder."""
    guild.chunked = False
    await warn(guild, guild.member.id)
    await dash.ok("moderation", "list-warnings")
    assert ("chunk",) in guild.calls


async def test_get_warning_nur_dieser_server(guild, bot):
    other_guild = await add_guild(bot)
    wid = await warn(other_guild, guild.member.id, reason="Fremd")
    assert await db_warnings.get_warning(guild.id, wid) is None
    assert (await db_warnings.get_warning(other_guild.id, wid))["reason"] == "Fremd"


async def test_liste_moderator_namen(dash, guild, bot):
    cached = user("Im Cache")
    fetched = user("Über die API")
    unknown = next_id()
    bot.cached_users[cached.id] = cached
    bot.api_users[fetched.id] = fetched
    await warn(guild, guild.member.id, moderator_id=guild.moderator.id, minutes=0)
    await warn(guild, guild.member.id, moderator_id=cached.id, minutes=1)
    await warn(guild, guild.member.id, moderator_id=fetched.id, minutes=2)
    await warn(guild, guild.member.id, moderator_id=fetched.id, minutes=3)
    await warn(guild, guild.member.id, moderator_id=unknown, minutes=4)
    await warn(guild, guild.member.id, moderator_id=unknown, minutes=5)

    warnings = (await dash.ok("moderation", "list-warnings"))["members"][0]["warnings"]
    assert [(w["moderator_id"], w["moderator_name"]) for w in warnings] == [
        (str(unknown), None), (str(unknown), None),
        (str(fetched.id), "Über die API"), (str(fetched.id), "Über die API"),
        (str(cached.id), "Im Cache"),
        (str(guild.moderator.id), "moderator"),
    ]
    # Jeder unbekannte Moderator wird pro Abruf nur einmal bei Discord nachgefragt
    assert sorted(bot.user_fetches) == sorted([fetched.id, unknown])


async def test_liste_moderator_abfragen_begrenzt(dash, guild, bot, monkeypatch):
    monkeypatch.setattr(dash_moderation, "MAX_USER_FETCHES", 2)
    for i in range(4):
        await warn(guild, guild.member.id, moderator_id=next_id(), minutes=i)
    warnings = (await dash.ok("moderation", "list-warnings"))["members"][0]["warnings"]
    assert len(warnings) == 4 and all(w["moderator_name"] is None for w in warnings)
    assert len(bot.user_fetches) == 2


async def test_liste_obergrenze(dash, guild, monkeypatch):
    monkeypatch.setattr(db_warnings, "GUILD_WARNINGS_LIMIT", 3)
    ids = [await warn(guild, guild.member.id, minutes=i) for i in range(4)]
    data = await dash.ok("moderation", "list-warnings")
    assert [w["id"] for w in data["members"][0]["warnings"]] == ids[:0:-1]   # die drei neuesten
    assert data["truncated"] is True


async def test_liste_unter_obergrenze_nicht_abgeschnitten(dash, guild, monkeypatch):
    monkeypatch.setattr(db_warnings, "GUILD_WARNINGS_LIMIT", 3)
    for i in range(2):
        await warn(guild, guild.member.id, minutes=i)
    assert (await dash.ok("moderation", "list-warnings"))["truncated"] is False


async def test_liste_rechte_flags(dash, guild, mod_with_moderate):
    data = await dash.ok("moderation", "list-warnings", user=mod_with_moderate)
    assert (data["can_remove"], data["can_clear"]) == (True, False)
    data = await dash.ok("moderation", "list-warnings")
    assert (data["can_remove"], data["can_clear"]) == (True, True)


async def test_liste_nur_wer_mitglieder_moderieren_darf(dash, guild):
    """Wie /warnings: Gründe und Moderatoren sieht nicht jeder mit „Server verwalten“."""
    await warn(guild, guild.member.id, reason="Beleidigung im Support")
    assert await dash.error("moderation", "list-warnings", user=guild.moderator) == t("dash_err_warn_no_perm_view")


# ── Entfernen ─────────────────────────────────────────────────────────────────────────────────────

async def test_entfernen(dash, guild, log_channel):
    keep = await warn(guild, guild.member.id, minutes=0)
    gone = await warn(guild, guild.member.id, minutes=1)
    data = await dash.ok("moderation", "remove-warning", {"warning_id": str(gone)})
    assert data == {"warning_id": gone, "user_id": str(guild.member.id)}
    assert await remaining(guild) == [keep]
    [message] = log_channel.messages.values()
    [embed] = message.embeds
    assert embed.title == t("log_unwarn", id=gone, target="member")
    assert embed.color == discord.Color.green()
    assert [f.value for f in embed.fields[:2]] == [guild.member.mention, guild.admin.mention]


async def test_entfernen_log_in_serversprache(dash, guild, log_channel):
    """Der Log-Kanal ist für den Server — Sprache des Servers, nicht des Dashboards."""
    wid = await warn(guild, guild.member.id)
    await dash.ok("moderation", "remove-warning", {"warning_id": wid}, lang="en")
    assert log_titles(log_channel) == [t("log_unwarn", id=wid, target="member")]


async def test_entfernen_mitglied_weg_user_bekannt(dash, guild, bot, log_channel):
    gone = user("Ehemalig")
    bot.api_users[gone.id] = gone
    wid = await warn(guild, gone.id)
    await dash.ok("moderation", "remove-warning", {"warning_id": wid})
    assert log_titles(log_channel) == [t("log_unwarn", id=wid, target="Ehemalig")]


async def test_entfernen_user_unbekannt(dash, guild, log_channel):
    gone = next_id()
    wid = await warn(guild, gone)
    await dash.ok("moderation", "remove-warning", {"warning_id": wid})
    assert await remaining(guild) == []
    [message] = log_channel.messages.values()
    assert message.embeds[0].title == t("log_unwarn", id=wid, target=str(gone))
    assert message.embeds[0].fields[0].value == f"<@{gone}>"


async def test_entfernen_ohne_logkanal(dash, guild):
    wid = await warn(guild, guild.member.id)
    await dash.ok("moderation", "remove-warning", {"warning_id": wid})
    assert await remaining(guild) == []


async def test_entfernen_fremder_server(dash, guild, bot, log_channel):
    other_guild = await add_guild(bot)
    wid = await warn(other_guild, guild.member.id)
    assert await dash.error("moderation", "remove-warning", {"warning_id": wid}) == t("dash_err_warn_not_found")
    assert await remaining(other_guild) == [wid]
    assert log_titles(log_channel) == []


async def test_entfernen_nicht_vorhanden(dash):
    assert await dash.error("moderation", "remove-warning", {"warning_id": 999999}) == t("dash_err_warn_not_found")


async def test_entfernen_ohne_moderieren(dash, guild, log_channel):
    wid = await warn(guild, guild.member.id)
    error = await dash.error("moderation", "remove-warning", {"warning_id": wid}, user=guild.moderator)
    assert error == t("dash_err_warn_no_perm_remove")
    assert await remaining(guild) == [wid]
    assert log_titles(log_channel) == []


async def test_entfernen_mit_moderieren_ohne_admin(dash, guild, mod_with_moderate):
    wid = await warn(guild, guild.member.id)
    await dash.ok("moderation", "remove-warning", {"warning_id": wid}, user=mod_with_moderate)
    assert await remaining(guild) == []


@pytest.mark.parametrize("value", [None, "", "abc", "-1", 0, True, [1], "1.5"])
async def test_entfernen_ungueltige_id(dash, value):
    assert await dash.error("moderation", "remove-warning", {"warning_id": value}) == t("dash_err_invalid_request")


# ── Alle löschen ──────────────────────────────────────────────────────────────────────────────────

async def test_alle_loeschen(dash, guild, log_channel):
    other = guild.add_member("Zweiter")
    keep = await warn(guild, other.id)
    for i in range(3):
        await warn(guild, guild.member.id, minutes=i)
    data = await dash.ok("moderation", "clear-warnings", {"user_id": str(guild.member.id)})
    assert data == {"user_id": str(guild.member.id), "count": 3}
    assert await remaining(guild) == [keep]
    [message] = log_channel.messages.values()
    [embed] = message.embeds
    assert embed.title == t("log_clearwarnings", target="member", count=3)
    assert embed.color == discord.Color.green()
    assert [f.value for f in embed.fields[:2]] == [guild.member.mention, guild.admin.mention]


async def test_alle_loeschen_nur_dieser_server(dash, guild, bot):
    other_guild = await add_guild(bot)
    keep = await warn(other_guild, guild.member.id)
    await warn(guild, guild.member.id)
    await dash.ok("moderation", "clear-warnings", {"user_id": guild.member.id})
    assert await remaining(guild) == []
    assert await remaining(other_guild) == [keep]


async def test_alle_loeschen_nichts_da(dash, guild, log_channel):
    error = await dash.error("moderation", "clear-warnings", {"user_id": guild.member.id})
    assert error == t("dash_err_warn_not_found")
    assert log_titles(log_channel) == []


async def test_alle_loeschen_user_unbekannt(dash, guild, log_channel):
    gone = next_id()
    await warn(guild, gone)
    await dash.ok("moderation", "clear-warnings", {"user_id": gone})
    assert log_titles(log_channel) == [t("log_clearwarnings", target=str(gone), count=1)]


async def test_alle_loeschen_nur_admin(dash, guild, mod_with_moderate, log_channel):
    wid = await warn(guild, guild.member.id)
    for actor in (mod_with_moderate, guild.moderator):
        error = await dash.error("moderation", "clear-warnings", {"user_id": guild.member.id}, user=actor)
        assert error == t("dash_err_warn_no_perm_clear")
    assert await remaining(guild) == [wid]
    assert log_titles(log_channel) == []


async def test_alle_loeschen_owner_darf(dash, guild):
    await warn(guild, guild.member.id)
    await dash.ok("moderation", "clear-warnings", {"user_id": guild.member.id}, user=guild.owner_member)
    assert await remaining(guild) == []


@pytest.mark.parametrize("value", [None, "", "abc", 0, False])
async def test_alle_loeschen_ungueltige_id(dash, value):
    assert await dash.error("moderation", "clear-warnings", {"user_id": value}) == t("dash_err_invalid_request")


# ── Übersetzungen ─────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lang", ["de", "en", "es", "pt"])
async def test_fehlertexte_in_jeder_sprache(dash, guild, lang):
    wid = await warn(guild, guild.member.id)
    assert await dash.error("moderation", "remove-warning", {"warning_id": wid}, user=guild.moderator, lang=lang) \
        == t("dash_err_warn_no_perm_remove", lang)
    assert await dash.error("moderation", "clear-warnings", {"user_id": guild.member.id}, user=guild.moderator, lang=lang) \
        == t("dash_err_warn_no_perm_clear", lang)
    assert await dash.error("moderation", "remove-warning", {"warning_id": 999999}, lang=lang) \
        == t("dash_err_warn_not_found", lang)
