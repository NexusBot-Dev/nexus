"""Texte bei Reaction Roles in Discord (cogs/reaction_roles.py, systems/reaction_role_*.py): Fehlermeldungen mit Emoji aus emojis.py, Modus und Liste in der Serversprache."""
import types

from emojis import NexusEmojis
from systems.reaction_role_panel import _limit_text
from systems.reaction_role_ui import _panel_gone_text, _role_issue
from tests.conftest import t
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]


def test_panel_voll_und_weg():
    assert _limit_text(LANG, 20) == f"{NexusEmojis.ERROR} {t('rr_edit_limit_reached', max=20)}"
    assert _panel_gone_text(LANG) == f"{NexusEmojis.ERROR} {t('rr_edit_panel_gone')}"


def test_verwaltete_rolle(guild):
    role = guild.add_role("Booster", 2)
    role.managed = True
    interaction = types.SimpleNamespace(guild=guild, user=guild.owner)
    assert _role_issue(interaction, role, LANG) == f"{NexusEmojis.ERROR} {t('rr_role_managed')}"


# ── Modus und „Nachricht“ in der Sprache des Servers (nicht fest auf Deutsch bzw. als Rohwert) ──

async def _panel_mit_zwei_rollen(guild):
    """Panel mit einer Toggle- und einer Unique-Rolle; Serversprache Spanisch (Bezeichnungen ≠ Rohwerte)."""
    from database import db_reaction_roles, db_settings
    await db_settings.update_guild(guild.id, locale="es")
    channel = guild.add_text_channel("rollen")
    message = channel.add_message()
    await db_reaction_roles.create_message_ref(guild.id, channel.id, message.id, "Spiele", "Wähle deine Spiele")
    group_id = await db_reaction_roles.create_group(guild.id, "Farben", "unique")
    await db_reaction_roles.add_reaction_role(guild.id, channel.id, message.id, guild.add_role("Minecraft", 2).id, "⛏️")
    await db_reaction_roles.add_reaction_role(guild.id, channel.id, message.id, guild.add_role("Rot", 3).id, "🔴",
                                              mode="unique", group_id=group_id)
    return message


async def test_liste_in_serversprache(bot, guild):
    from cogs.reaction_roles import ReactionRoles
    from tests.fakes import FakeInteraction

    message = await _panel_mit_zwei_rollen(guild)
    interaction = FakeInteraction(guild)
    await ReactionRoles.reactionrole_list.callback(ReactionRoles(bot), interaction)

    [field] = interaction.sent[-1]["embed"].fields
    assert field.name == f"{t('rr_list_message', 'es', message_id=message.id)} — Spiele"
    assert "Nachricht" not in field.name
    assert f"({t('rr_btn_toggle', 'es')})" in field.value and f"({t('rr_btn_unique_premium', 'es')})" in field.value
    assert "(toggle)" not in field.value and "(unique)" not in field.value


async def test_bearbeiten_zeigt_modus_in_serversprache(bot, guild):
    from systems.reaction_role_ui import PanelEditView, PanelEntrySelectView

    message = await _panel_mit_zwei_rollen(guild)
    lang = TRANSLATIONS["es"]
    hub = PanelEditView(bot, guild.admin.id, message.id, lang)
    embed = await hub.load(guild)

    roles_text = "\n".join(f.value for f in embed.fields)
    assert f"({t('rr_btn_toggle', 'es')})" in roles_text and f"({t('rr_btn_unique_premium', 'es')})" in roles_text
    assert "(toggle)" not in roles_text and "(unique)" not in roles_text

    select = next(i for i in PanelEntrySelectView(hub, guild, action="remove").children if hasattr(i, "options"))
    assert sorted(o.description for o in select.options) == sorted([t("rr_btn_toggle", "es"), t("rr_btn_unique_premium", "es")])


async def test_bestaetigung_nach_dem_hinzufuegen_mit_modus_in_serversprache(bot, guild):
    from systems.reaction_role_ui import ModeSelectView
    from tests.fakes import FakeInteraction

    channel = guild.add_text_channel("rollen")
    message = channel.add_message()
    role = guild.add_role("Minecraft", 2)
    view = ModeSelectView(bot, guild.admin.id, channel, message, role, "⛏️", TRANSLATIONS["es"], has_premium=False)
    interaction = FakeInteraction(guild)
    await view.toggle_btn.callback(interaction)

    assert interaction.edits[-1]["embed"].description == t("rr_added", "es", emoji="⛏️", role=role.mention, mode=t("rr_btn_toggle", "es"))
