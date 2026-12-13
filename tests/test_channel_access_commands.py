"""Dieselben Kanal-Regeln wie im Dashboard auch in Discord: /settings und /setup (systems/hierarchy.py)."""
import types

import pytest

from cogs.admin_commands import ChannelSelectView
from cogs.setup import LogChannelView
from database import db_settings
from emojis import NexusEmojis
from systems.hierarchy import perm_label
from tests.conftest import t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]


@pytest.fixture
def mod(guild):
    """„Server verwalten“ und die üblichen Rechte eines Mitglieds — aber kein Admin."""
    guild.mod_role.permissions.update(view_channel=True, send_messages=True, read_message_history=True)
    return guild.moderator


def denied(channel, *perms: str) -> str:
    text = t("perm_issue_actor_channel_perms", subject=channel.mention, perms=", ".join(f"`{perm_label(p)}`" for p in perms))
    return f"{NexusEmojis.ERROR} {text}"


def interaction_by(guild, user) -> FakeInteraction:
    interaction = FakeInteraction(guild)
    interaction.user = user
    interaction.client = types.SimpleNamespace(user=guild.me)
    return interaction


async def pick(select, guild, user, channel) -> FakeInteraction:
    interaction = interaction_by(guild, user)
    select._values = [channel]
    await select.callback(interaction)
    return interaction


async def admin_only_logs(guild):
    logs = guild.add_text_channel("admin-logs")
    logs.member_denied[guild.moderator.id] = {"view_channel"}
    await db_settings.update_guild(guild.id, log_channel_id=logs.id)
    return logs


async def test_settings_log_channel_nicht_umleiten(guild, mod):
    logs, own = await admin_only_logs(guild), guild.add_text_channel("mod-ecke")
    view = ChannelSelectView(mod.id, LANG, "log_channel_id", "Log-Channel")
    interaction = await pick(view.select_channel, guild, mod, own)
    assert interaction.sent[-1]["content"] == denied(logs, "view_channel")
    assert (await db_settings.get_guild(guild.id))["log_channel_id"] == logs.id


async def test_settings_willkommen_nur_in_beschreibbare_channels(guild, mod):
    announcements = guild.add_text_channel("ankuendigungen")
    announcements.member_denied[mod.id] = {"send_messages"}
    view = ChannelSelectView(mod.id, LANG, "welcome_channel_id", "Welcome-Channel")
    interaction = await pick(view.select_channel, guild, mod, announcements)
    assert interaction.sent[-1]["content"] == denied(announcements, "send_messages")

    general = guild.add_text_channel("allgemein")
    await pick(view.select_channel, guild, mod, general)
    assert (await db_settings.get_guild(guild.id))["welcome_channel_id"] == general.id


async def test_setup_log_channel_nicht_umleiten(guild, mod):
    logs, own = await admin_only_logs(guild), guild.add_text_channel("mod-ecke")
    view = LogChannelView(mod.id, LANG)
    interaction = await pick(view.select_log_channel, guild, mod, own)
    assert interaction.sent[-1]["content"] == denied(logs, "view_channel")

    interaction = interaction_by(guild, mod)   # „Erstell mir einen“ leitet genauso um
    await view.create_log_channel.callback(interaction)
    assert interaction.sent[-1]["content"] == denied(logs, "view_channel")
    assert (await db_settings.get_guild(guild.id))["log_channel_id"] == logs.id
    assert [c for c in guild.calls if c[0] == "guild.create_text_channel"] == []
