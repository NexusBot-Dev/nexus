"""/ticket settings (die zwei Fristen) und das Modal für den Panel-Text.

Aus cogs/tickets.py ausgelagert, Code unverändert.
"""

import discord
from database import db_settings, db_ticket_panels, db_ticket_settings
from config import NEXUS_FOOTER
from emojis import NexusEmojis
from systems.ticket_panel import PanelError, create_first_panel, publish_panel
from systems.ui import NexusView, NexusModal, with_emoji
from systems.ticket_adopt import _panel_error_text


# ─── Fristen (Anzeige) ───────────────────────────────────────────────────────

DURATION_FALLBACKS = {1: "1 hour", 12: "12 hours", 24: "24 hours", 48: "48 hours", 72: "72 hours", 168: "7 days"}

def _duration(hours: int, lang: dict) -> str:
    return lang.get(f"ticket_dur_{hours}", DURATION_FALLBACKS.get(hours, f"{hours} h"))

# ─── Ticket-Panel — Text speichern, bestehendes Panel bearbeiten ─────────────

class TicketPanelModal(NexusModal):
    """Text eines Panels ändern und es posten bzw. die gepostete Nachricht bearbeiten.
    panel_id=None: Der Server hat noch kein Panel, das erste entsteht beim Absenden."""
    def __init__(self, lang: dict, channel: discord.TextChannel | None, panel_id: int | None,
                 title_default: str | None, desc_default: str | None):
        super().__init__(lang, title=lang.get("ticket_panel_modal_title", "Create Ticket Panel"))
        self.channel = channel
        self.panel_id = panel_id

        self.title_input = discord.ui.TextInput(
            label=lang.get("ticket_panel_title_label", "Title"),
            placeholder=lang.get("ticket_panel_title_default", "🎫 Support"),
            default=title_default,
            max_length=256,
            required=True,
        )
        self.desc_input = discord.ui.TextInput(
            label=lang.get("ticket_panel_desc_label", "Description"),
            style=discord.TextStyle.paragraph,
            placeholder=lang.get("ticket_panel_desc_default", "Select a category below to create a ticket."),
            default=desc_default,
            max_length=1000,
            required=True,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        title, description = self.title_input.value.strip(), self.desc_input.value.strip()
        try:
            panel_id = self.panel_id
            if panel_id is None:
                panel_id = await create_first_panel(interaction.guild, title, description)
            elif not await db_ticket_panels.update_panel(panel_id, interaction.guild_id, title=title, description=description):
                raise PanelError("not_found")
            message, edited = await publish_panel(interaction.guild, panel_id, self.channel)
        except PanelError as e:
            await interaction.followup.send(_panel_error_text(e, self.lang, self.channel), ephemeral=True)
            return

        if edited:
            text = self.lang.get("ticket_panel_updated", "{nexus_checkmark} Panel updated in {channel}.")
        else:
            text = self.lang.get("ticket_panel_posted", "{nexus_checkmark} Panel has been posted in {channel}.")
        await interaction.followup.send(
            text.format(nexus_checkmark=NexusEmojis.CHECKMARK, channel=message.channel.mention),
            ephemeral=True,
        )

# ─── /ticket settings — die zwei Fristen ─────────────────────────────────────

def _ticket_settings_embed(settings: dict, lang: dict, color: int) -> discord.Embed:
    embed = discord.Embed(title=lang.get("ticket_settings_title", "⚙️ Ticket settings"), color=color)
    embed.add_field(
        name=with_emoji(NexusEmojis.LOADING, lang.get("ticket_settings_closure_field", "Auto-close without response")),
        value=_duration(settings["closure_timeout_hours"], lang),
        inline=True,
    )
    embed.add_field(
        name=lang.get("ticket_settings_deletion_field", "🗑️ Delete channel after closing"),
        value=_duration(settings["deletion_delay_hours"], lang),
        inline=True,
    )
    embed.set_footer(text=NEXUS_FOOTER)
    return embed

class TicketSettingsView(NexusView):
    def __init__(self, lang: dict, settings: dict):
        super().__init__(lang, timeout=180)
        self.closure_select.placeholder  = lang.get("ticket_settings_closure_placeholder", "Auto-close after …")
        self.deletion_select.placeholder = lang.get("ticket_settings_deletion_placeholder", "Delete channel after …")
        self._sync(settings)

    def _sync(self, settings: dict):
        self.closure_select.options = [
            discord.SelectOption(label=_duration(h, self.lang), value=str(h), emoji=NexusEmojis.LOADING,
                                 default=h == settings["closure_timeout_hours"])
            for h in db_ticket_settings.CLOSURE_OPTIONS
        ]
        self.deletion_select.options = [
            discord.SelectOption(label=_duration(h, self.lang), value=str(h), emoji="🗑️",
                                 default=h == settings["deletion_delay_hours"])
            for h in db_ticket_settings.DELETION_OPTIONS
        ]

    async def _save(self, interaction: discord.Interaction, **fields):
        await interaction.response.defer()
        settings = await db_ticket_settings.update_ticket_settings(interaction.guild_id, **fields)
        self._sync(settings)
        color = await db_settings.get_color(interaction.guild_id)
        await interaction.edit_original_response(embed=_ticket_settings_embed(settings, self.lang, color), view=self)

    @discord.ui.select(cls=discord.ui.Select, min_values=1, max_values=1, row=0)
    async def closure_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self._save(interaction, closure_timeout_hours=int(select.values[0]))

    @discord.ui.select(cls=discord.ui.Select, min_values=1, max_values=1, row=1)
    async def deletion_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self._save(interaction, deletion_delay_hours=int(select.values[0]))
