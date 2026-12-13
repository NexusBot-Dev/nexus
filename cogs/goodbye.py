import logging
import discord
from discord import app_commands
from discord.ext import commands
from database import db_settings, db_greetings
from systems import greeting, member_data
from systems.greeting_panel import open_style_panel
from cogs.utils import get_lang
from config import NEXUS_FOOTER
from emojis import NexusEmojis
from systems.ui import NexusView, error_msg, send_ephemeral
from systems.hierarchy import can_set_setting_channel, format_issue

log = logging.getLogger(__name__)

class GoodbyeConfigView(NexusView):
    def __init__(self, lang: dict[str, str], enabled: bool):
        super().__init__(lang, timeout=300)
        self.enabled = enabled
        self.select_goodbye_channel.placeholder = self.lang.get(
            "setup_placeholder", "📋 Choose an existing Channel..."
        )
        self.style_btn.label = self.lang.get("greeting_style_btn", "🎨 Appearance")
        self._update_button()

    def _update_button(self):
        self.toggle_goodbye.style = discord.ButtonStyle.success if self.enabled else discord.ButtonStyle.secondary
        self.toggle_goodbye.label = (
            f"{self.lang.get('goodbye_title', '👋 Goodbye!')}: "
            f"{self.lang.get('setup_on', 'ON') if self.enabled else self.lang.get('setup_off', 'OFF')}"
        )

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text])
    async def select_goodbye_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await interaction.response.defer()
        channel = select.values[0]
        # Wie im Dashboard (Einstellungen): im neuen Channel selbst schreiben dürfen
        stored = await db_settings.get_guild(interaction.guild_id) or {}
        target = interaction.guild.get_channel(channel.id)
        if not (check := can_set_setting_channel(interaction.guild, interaction.user, "goodbye_channel_id", target, stored)):
            await send_ephemeral(interaction, format_issue(check, self.lang))
            return
        # Channel wählen = Opt-in: Goodbye wird gleichzeitig aktiviert.
        await db_settings.update_guild(interaction.guild_id, goodbye_channel_id=channel.id, goodbye_enabled=True)
        self.enabled = True
        self._update_button()
        await interaction.edit_original_response(
            embed=await _goodbye_status_embed(interaction.guild_id, self.lang),
            view=self,
        )

    @discord.ui.button(label="Goodbye: ON", style=discord.ButtonStyle.success)
    async def toggle_goodbye(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        # Einschalten ergibt ohne Channel keinen Sinn (es gibt keinen Log-Channel-Fallback mehr)
        if not self.enabled:
            settings = await db_settings.get_guild(interaction.guild_id) or {}
            if not settings.get("goodbye_channel_id"):
                await interaction.followup.send(
                    error_msg(self.lang.get("announcement_need_channel", "Please select a channel first.")),
                    ephemeral=True,
                )
                return

        self.enabled = not self.enabled
        await db_settings.update_guild(interaction.guild_id, goodbye_enabled=self.enabled)
        self._update_button()
        await interaction.edit_original_response(
            embed=await _goodbye_status_embed(interaction.guild_id, self.lang),
            view=self,
        )

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def style_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await open_style_panel(interaction, "goodbye", self.lang)

async def _goodbye_status_embed(guild_id: int, lang: dict[str, str]) -> discord.Embed:
    settings = await db_settings.get_guild(guild_id) or {}
    color    = await db_settings.get_color(guild_id)

    channel_id = settings.get("goodbye_channel_id")
    ch_display = f"<#{channel_id}>" if channel_id else lang.get("announcement_no_channel", "Not set")
    status = (
        f"{NexusEmojis.CHECKMARK} {lang.get('setup_on', 'ON')}"
        if settings.get("goodbye_enabled", False)
        else f"{NexusEmojis.OFF} {lang.get('setup_off', 'OFF')}"
    )

    embed = discord.Embed(
        title=lang.get("goodbye_title", "👋 Goodbye!"),
        description=lang.get("goodbye_description", "{user} has left the server.").format(user="**Username**"),
        color=color,
    )
    embed.add_field(name=lang.get("settings_goodbye_status", "Status"), value=status, inline=True)
    embed.add_field(name=lang.get("settings_goodbye_channel", "Channel"), value=ch_display, inline=True)
    embed.set_footer(text=NEXUS_FOOTER)
    return embed

class Goodbye(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="goodbye", description=app_commands.locale_str("cmd_goodbye_desc"))
    @app_commands.default_permissions(manage_guild=True)
    async def goodbye_config(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang     = await get_lang(interaction.guild_id)
        settings = await db_settings.get_or_create_guild(interaction.guild_id)

        embed = await _goodbye_status_embed(interaction.guild_id, lang)
        view  = GoodbyeConfigView(lang, settings.get("goodbye_enabled", False))
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view.bind(interaction)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        """Raw statt on_member_remove: Das feuert discord.py nur für Mitglieder im Cache — und der Bot lädt
        beim Start keine Mitgliederlisten (chunk_guilds_at_startup=False). Wer seitdem nicht im Cache
        gelandet ist, dessen Verlassen bliebe sonst unbemerkt: keine Löschung, kein Abschied.
        payload.user ist ein Member (im Cache) oder ein User — beide haben Name, Profilbild und ID."""
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        await self.member_left(guild, payload.user)

    async def member_left(self, guild: discord.Guild, member: discord.Member | discord.User):
        try:
            if member.id == self.bot.user.id:
                return

            # Fehler beim Löschen werden dort geloggt und verhindern die Abschiedsnachricht nicht
            await member_data.delete_member_data(guild.id, member.id)

            settings = await db_settings.get_guild(guild.id)
            if settings is None:
                return

            if not settings.get("goodbye_enabled", False):
                return

            channel_id = settings.get("goodbye_channel_id")
            if not channel_id:
                return

            channel = guild.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except discord.NotFound:
                    await db_settings.update_guild(guild.id, goodbye_channel_id=None)
                    log.warning("Goodbye-Channel %s existiert nicht mehr, Eintrag bereinigt.", channel_id)
                    return
                except discord.Forbidden:
                    log.warning("Kein Zugriff auf Channel %s auf Guild %s.", channel_id, guild.id)
                    return

            lang  = await get_lang(guild.id)
            style = await db_greetings.get_style(guild.id, "goodbye")
            # Das Mitglied ist schon weg: eine Erwähnung erreicht niemanden und erschiene als <@id> — immer der Name
            text = lang.get("goodbye_description", "{user} has left the server.").format(
                user=f"**{discord.utils.escape_markdown(member.display_name)}**"
            )
            message = await greeting.build(
                guild.id, style,
                title=style["title"] or lang.get("goodbye_title", "👋 Goodbye!"),
                embed_text=text,
                plain_text=text,
                text_title=style["title"],
                thumbnail=member.display_avatar.url,
                footer=guild.name,
            )
            try:
                await channel.send(**message)
            except discord.Forbidden:
                log.warning(
                    "Goodbye-Nachricht auf %s (%s) nicht gesendet: Missing Permissions in Channel %s.",
                    guild.name, guild.id, channel_id,
                )
                return
            log.info("%s hat %s verlassen.", member, guild.name)
        except Exception:
            log.exception("Fehler beim Verlassen von %s auf %s", member, guild.name)

async def setup(bot):
    await bot.add_cog(Goodbye(bot))