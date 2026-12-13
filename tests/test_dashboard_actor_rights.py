"""Rechte des eingeloggten Users bei AutoMod-Eskalation, Regel-Timeout, Begrüßungen und Ticket-Listen
(Durchsicht aller Dashboard-Aktionen: H1, M1, M2, M4 — M3 Streamplan in test_dashboard_stream_schedule.py).

Nexus handelt mit eigenen Rechten. Was es im Auftrag eines Users tut, soll der User in Discord auch selbst dürfen:
bannen lassen nur, wer bannen darf; in #willkommen schreiben lassen nur, wer dort schreiben darf."""
import types

import pytest

from cogs.goodbye import GoodbyeConfigView
from cogs.welcome_message import WELCOME
from dashboard import overview as dash_overview
from database import db_settings, db_tickets
from emojis import NexusEmojis
from systems.hierarchy import perm_label
from systems.message_panel import MessageModal
from tests.conftest import query, query_one, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]


@pytest.fixture
def mod(guild):
    """„Server verwalten“ und die üblichen Rechte eines Mitglieds — aber kein Admin, kein Bannen, kein Moderieren."""
    guild.mod_role.permissions.update(view_channel=True, send_messages=True, read_message_history=True)
    return guild.moderator


def labels(*perms: str) -> str:
    return ", ".join(f"`{perm_label(p)}`" for p in perms)


def missing(*perms: str) -> str:
    return t("perm_issue_actor_missing_perms", perms=labels(*perms))


def denied(channel, *perms: str) -> str:
    return t("perm_issue_actor_channel_perms", subject=f"#{channel.name}", perms=labels(*perms))


# ── H1: AutoMod-Eskalation ────────────────────────────────────────────────────────────────────────

BAN = {"strikes": 3, "window_minutes": 60, "action": "ban"}
TIMEOUT = {"strikes": 2, "window_minutes": 60, "action": "timeout", "timeout_minutes": 10}


async def escalation(guild) -> dict:
    row = await query_one("SELECT enabled, steps FROM automod_escalation WHERE guild_id = %s", guild.id)
    return {"enabled": bool(row["enabled"]), "steps": row["steps"]} if row else None


async def test_eskalation_mit_bann_nur_wer_selbst_bannen_darf(dash, guild, mod):
    assert await dash.error("automod", "escalation", {"steps": [BAN], "enabled": True}, user=mod) == missing("ban_members")
    assert await dash.error("automod", "escalation", {"steps": [TIMEOUT], "enabled": True}, user=mod) == missing("moderate_members")
    assert await escalation(guild) is None

    # Vorbereiten (ausgeschaltet) geht — einschalten erst mit den Rechten
    await dash.ok("automod", "escalation", {"steps": [BAN]}, user=mod)
    assert await dash.error("automod", "escalation", {"enabled": True}, user=mod) == missing("ban_members")
    guild.mod_role.permissions.update(ban_members=True)
    assert (await dash.ok("automod", "escalation", {"enabled": True}, user=mod))["enabled"] is True


async def test_eskalation_ausschalten_darf_jeder(dash, guild, mod):
    await dash.ok("automod", "escalation", {"steps": [BAN], "enabled": True})   # Admin
    assert (await dash.ok("automod", "escalation", {"enabled": False}, user=mod))["enabled"] is False


async def test_bei_strafender_eskalation_regeln_nur_mit_deren_rechten_aendern(dash, guild, mod):
    """Sonst würde ein weiter gefasster Wortfilter zur Bannfalle, ohne die Eskalation selbst anzufassen."""
    await dash.ok("automod", "set-keywords", {"keywords": ["spam"]})
    await dash.ok("automod", "escalation", {"steps": [BAN], "enabled": True})   # Admin
    expected = t("dash_err_am_escalation_perms", perms=labels("ban_members"))

    assert await dash.error("automod", "set-keywords", {"keywords": ["hallo"]}, user=mod) == expected
    assert await dash.error("automod", "rule-settings", {"rule_key": "keywords", "exempt_role_ids": []}, user=mod) == expected
    assert await dash.error("automod", "toggle-rule", {"rule_key": "spam"}, user=mod) == expected   # einschalten
    [rule] = [r for r in guild.automod_rules if r.trigger.keyword_filter]
    assert rule.trigger.keyword_filter == ["spam"]

    # Ausschalten geht: Damit erkennt AutoMod weniger, nicht mehr
    assert (await dash.ok("automod", "toggle-rule", {"rule_key": "keywords"}, user=mod))["enabled"] is False

    await dash.ok("automod", "escalation", {"enabled": False})   # ohne Eskalation: wie bisher
    await dash.ok("automod", "set-keywords", {"keywords": ["hallo"]}, user=mod)


# ── M1: Timeout als Aktion einer Regel ────────────────────────────────────────────────────────────

async def test_regel_timeout_nur_mit_mitglieder_moderieren(dash, guild, mod):
    await dash.ok("automod", "set-keywords", {"keywords": ["spam"]})
    timeout = {"rule_key": "keywords", "timeout_minutes": 60}
    assert await dash.error("automod", "rule-settings", timeout, user=mod) == missing("moderate_members")
    await dash.ok("automod", "rule-settings", {"rule_key": "keywords", "timeout_minutes": 0}, user=mod)   # kein Timeout

    guild.mod_role.permissions.update(moderate_members=True)
    assert (await dash.ok("automod", "rule-settings", timeout, user=mod))["timeout_minutes"] == 60


# ── M2: Begrüßungen ───────────────────────────────────────────────────────────────────────────────

async def welcome_channel(guild, mod, *, writable: bool):
    channel = guild.add_text_channel("willkommen")
    if not writable:
        channel.member_denied[mod.id] = {"send_messages"}
    await db_settings.update_guild(guild.id, welcome_channel_id=channel.id)
    return channel


async def greeting_texts(guild, kind: str) -> list[str]:
    rows = await query("SELECT message FROM greeting_messages WHERE guild_id = %s AND kind = %s", guild.id, kind)
    return [r["message"] for r in rows]


async def test_begruessung_nur_wer_im_channel_schreiben_darf(dash, guild, mod):
    channel = await welcome_channel(guild, mod, writable=False)
    text = {"message": "Willkommen! Verifiziere dich unter evil.example"}
    assert await dash.error("welcome", "add-message", text, user=mod) == denied(channel, "send_messages")
    style = {"kind": "welcome", "title": "Wichtig", "image_url": "https://evil.example/x.png"}
    assert await dash.error("greetings", "set-style", style, user=mod) == denied(channel, "send_messages")
    # Boosts ohne eigenen Channel landen im Willkommens-Channel
    assert await dash.error("boosts", "add-message", text, user=mod) == denied(channel, "send_messages")
    assert await greeting_texts(guild, "welcome") == []

    added = await dash.ok("welcome", "add-message", {"message": "Hallo {user}"})   # Admin
    edit = {"message_id": added["id"], "message": text["message"]}
    assert await dash.error("welcome", "edit-message", edit, user=mod) == denied(channel, "send_messages")
    assert await dash.error("welcome", "delete-message", {"message_id": added["id"]}, user=mod) == denied(channel, "send_messages")
    assert await greeting_texts(guild, "welcome") == ["Hallo {user}"]


async def test_begruessung_im_eigenen_channel_und_ohne_channel(dash, guild, mod):
    await dash.ok("boosts", "add-message", {"message": "Danke!"}, user=mod)   # noch kein Channel: nichts zu prüfen
    await welcome_channel(guild, mod, writable=True)
    await dash.ok("welcome", "add-message", {"message": "Hallo {user}"}, user=mod)
    await dash.ok("greetings", "set-style", {"kind": "welcome", "title": "Hi"}, user=mod)


# Dasselbe über die Slash-Befehle (/welcome_message, /goodbye)

def interaction_by(guild, user) -> FakeInteraction:
    interaction = FakeInteraction(guild)
    interaction.user = user
    interaction.client = types.SimpleNamespace(user=guild.me)
    return interaction


async def test_slash_begruessungstext_nur_wer_im_channel_schreiben_darf(guild, mod):
    channel = await welcome_channel(guild, mod, writable=False)
    modal = MessageModal(WELCOME, LANG, guild.id)
    modal.message_input._value = "Verifiziere dich unter evil.example"
    interaction = interaction_by(guild, mod)
    await modal.on_submit(interaction)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('perm_issue_actor_channel_perms', subject=channel.mention, perms=labels('send_messages'))}"
    assert await greeting_texts(guild, "welcome") == []


async def test_slash_goodbye_channel_nur_wo_man_schreiben_darf(guild, mod):
    channel = guild.add_text_channel("ankuendigungen")
    channel.member_denied[mod.id] = {"send_messages"}
    view = GoodbyeConfigView(LANG, enabled=False)
    interaction = interaction_by(guild, mod)
    view.select_goodbye_channel._values = [channel]
    await view.select_goodbye_channel.callback(interaction)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('perm_issue_actor_channel_perms', subject=channel.mention, perms=labels('send_messages'))}"
    assert (await db_settings.get_guild(guild.id)).get("goodbye_channel_id") is None


# ── M4: offene Tickets ────────────────────────────────────────────────────────────────────────────

async def open_ticket(guild, name: str, number: int):
    channel = guild.add_text_channel(name)
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, %s, 1)", guild.id, name)
    category_id = (await query_one("SELECT MAX(id) AS id FROM ticket_categories WHERE guild_id = %s", guild.id))["id"]
    await db_tickets.create_ticket(guild.id, channel.id, guild.member.id, category_id, number)
    return channel


async def test_offene_tickets_nur_aus_sichtbaren_channels(dash, guild, mod, monkeypatch):
    async def no_guild_info(ctx):   # Name, Icon, Mitgliederzahl … kennen die Fakes nicht; hier geht es um die Tickets
        return {}
    monkeypatch.setattr(dash_overview, "get_guild_info", no_guild_info)
    support = await open_ticket(guild, "support", 1)
    complaint = await open_ticket(guild, "beschwerde", 2)
    complaint.member_denied[mod.id] = {"view_channel"}   # Beschwerden sehen nur Admins

    listed = (await dash.ok("tickets", "list-open", user=mod))["tickets"]
    assert [x["channel_id"] for x in listed] == [str(support.id)]
    overview = await dash.ok("guild", "overview", user=mod)
    assert overview["stats"]["open_tickets"] == 1
    assert [x["category_name"] for x in overview["recent_tickets"]] == ["support"]

    assert len((await dash.ok("tickets", "list-open"))["tickets"]) == 2   # Admin sieht alle
