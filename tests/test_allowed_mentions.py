"""Standard für Pings (bot.py DEFAULT_ALLOWED_MENTIONS): Ohne eigene Angabe pingt keine Nachricht @everyone, @here oder
Rollen — auch wenn Text von Nutzern, Streamern oder Admins in `content` landet. Ausdrückliche Angaben gelten weiter."""
import discord

from bot import DEFAULT_ALLOWED_MENTIONS, Nexus


def test_bot_nutzt_den_standard():
    assert Nexus().allowed_mentions is DEFAULT_ALLOWED_MENTIONS


def test_standard_nur_user():
    assert DEFAULT_ALLOWED_MENTIONS.to_dict() == {"parse": ["users"], "replied_user": True}


def test_ticket_darf_support_rollen_pingen_aber_kein_everyone():
    """systems/ticket_open.py: AllowedMentions(users=True, roles=True) — everyone kommt aus dem Standard (aus)."""
    merged = DEFAULT_ALLOWED_MENTIONS.merge(discord.AllowedMentions(users=True, roles=True))
    assert sorted(merged.to_dict()["parse"]) == ["roles", "users"]


def test_stream_alert_pingt_nur_die_ping_rolle():
    """systems/alert_dispatch.py: nur die eingestellte Rolle, keine User, kein everyone."""
    merged = DEFAULT_ALLOWED_MENTIONS.merge(discord.AllowedMentions(
        everyone=False, users=False, roles=[discord.Object(id=5)]))
    assert merged.to_dict() == {"parse": [], "roles": [5], "replied_user": True}
