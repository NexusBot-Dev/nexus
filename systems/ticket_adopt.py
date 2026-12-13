"""Ticket-Panels übernehmen (Kontextmenü „Use as ticket panel“) und Panel-Fehlertexte.

Aus cogs/tickets.py ausgelagert, Code unverändert.
"""

import logging
import discord
from database import db_ticket_panels
from emojis import NexusEmojis
from systems.ticket_panel import PanelError, import_panel, replaced_channel
from systems.ui import NexusView, error_msg, with_emoji

log = logging.getLogger(__name__)


def _panel_error_text(err: PanelError, lang: dict, channel=None) -> str:
    if err.code == "no_categories":   # das gewählte Panel hat keine Kategorien
        return error_msg(lang.get(
            "ticket_panel_empty",
            "No category is assigned to this panel yet. Assign one with `/ticket category-edit` or in the dashboard.",
        ))
    if err.code == "no_channel":
        return error_msg(lang.get("ticket_panel_need_channel", "There is no panel yet — please choose a channel."))
    if err.code == "no_permission":
        return error_msg(lang.get("ticket_panel_no_permission", "I can't send messages in {channel}.").format(
            channel=channel.mention if channel else "—"
        ))
    if err.code == "not_a_panel":
        return error_msg(lang.get("ticket_panel_not_a_panel", "This message isn't a Nexus ticket panel."))
    if err.code == "not_found":
        return error_msg(lang.get("ticket_panel_not_found", "This ticket panel no longer exists."))
    if err.code == "limit":
        return error_msg(lang.get("ticket_panel_limit", "The limit of ticket panels has been reached."))
    return error_msg(lang.get("error_generic", "Something went wrong. Please try again later."))

# ─── Kontextmenü „Use as ticket panel“ — Ziel-Panel wählen, Rückfrage, übernehmen ─

async def _adopt_panel(interaction: discord.Interaction, lang: dict, message: discord.Message,
                       panel: dict | None) -> None:
    """Rückfrage, falls dabei eine andere Panel-Nachricht gelöscht würde, sonst gleich übernehmen.
    panel=None: Der Server hat noch kein Panel, die Nachricht wird das erste.
    Die Interaction ist schon beantwortet (defer), die Antwort ersetzt die bisherige Nachricht."""
    channel = await replaced_channel(interaction.guild, panel, message) if panel else None
    if channel is None:
        await _finish_adopt(interaction, lang, message, panel["id"] if panel else None)
        return
    view = AdoptPanelConfirmView(lang, message, panel["id"])
    await interaction.edit_original_response(
        content=with_emoji(NexusEmojis.WARNING, lang.get(
            "ticket_panel_import_confirm",
            "The previous panel in {channel} will be deleted. Continue?",
        ).format(channel=channel.mention)),
        view=view,
    )
    view.bind(interaction)

async def _finish_adopt(interaction: discord.Interaction, lang: dict, message: discord.Message,
                        panel_id: int | None) -> None:
    try:
        await import_panel(interaction.guild, message, interaction.guild.me.id, panel_id)
    except PanelError as e:
        await interaction.edit_original_response(content=_panel_error_text(e, lang), view=None)
        return
    await interaction.edit_original_response(
        content=lang.get(
            "ticket_panel_imported",
            "{nexus_checkmark} Panel adopted. Text and buttons are now managed by Nexus — "
            "edit it anytime with `/ticket panel`.",
        ).format(nexus_checkmark=NexusEmojis.CHECKMARK),
        view=None,
    )
    log.info("Ticket-Panel %s auf %s übernommen von %s.", message.id, interaction.guild.name, interaction.user)

class AdoptPanelSelectView(NexusView):
    """Mehrere Panels: Für welches soll die Nachricht verwendet werden? (Neue Panels nur im Dashboard.)"""
    def __init__(self, lang: dict, message: discord.Message, panels: list[dict], guild: discord.Guild):
        super().__init__(lang, owner_id=None, timeout=180)
        self.target_message = message
        self.select_panel.placeholder = lang.get("ticket_category_panel_placeholder", "Choose a panel …")
        self.select_panel.options = [
            discord.SelectOption(label=_panel_label(p, guild), value=str(p["id"])) for p in panels[:25]
        ]

    @discord.ui.select(placeholder="Choose a panel …", min_values=1, max_values=1,
                       options=[discord.SelectOption(label="-")])
    async def select_panel(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        self.stop()
        panel = await db_ticket_panels.get_panel(int(select.values[0]), interaction.guild_id)
        if panel is None:
            await interaction.edit_original_response(
                content=_panel_error_text(PanelError("not_found"), self.lang), view=None,
            )
            return
        await _adopt_panel(interaction, self.lang, self.target_message, panel)

class AdoptPanelConfirmView(NexusView):
    """Rückfrage, bevor die bisherige Nachricht des Panels gelöscht wird."""
    def __init__(self, lang: dict, message: discord.Message, panel_id: int):
        super().__init__(lang, owner_id=None, timeout=60)
        self.target_message = message
        self.panel_id = panel_id
        self.confirm_btn.label = lang.get("ticket_panel_import_confirm_btn", "Yes, use this message")
        self.cancel_btn.label  = lang.get("rr_btn_cancel", "Abort")

    @discord.ui.button(style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.stop()
        await _finish_adopt(interaction, self.lang, self.target_message, self.panel_id)

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            content=self.lang.get("ticket_panel_import_cancelled", "Cancelled — nothing was changed."), view=None,
        )

def _panel_label(panel: dict, guild: discord.Guild) -> str:
    """„Support (#support)“ für Auswahlen; ohne gepostete Nachricht nur der Name."""
    channel = guild.get_channel(panel["channel_id"]) if panel.get("channel_id") and panel.get("message_id") else None
    label = f"{panel['name']} (#{channel.name})" if channel else panel["name"]
    return label[:100]
