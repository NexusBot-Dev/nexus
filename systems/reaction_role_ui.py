"""Reaction Roles in Discord: Einrichtungs-Flow (/reactionrole) und Bearbeitungs-Hub (/reactionrole_edit).

Beide Teile verweisen aufeinander (Hub → Rolle hinzufügen → Modus → zurück zum Hub), deshalb ein Modul.
Aus cogs/reaction_roles.py ausgelagert, Code unverändert.
"""

import logging
import discord
from database import db_settings, db_reaction_roles
from systems.premium import is_premium
from config import NEXUS_FOOTER
from emojis import NexusEmojis
from systems.hierarchy import can_grant_role, can_manage_role, can_use_channel, format_issue
from systems.ui import NexusView, NexusModal, error_msg, send_ephemeral, with_emoji
from systems.premium_ui import send_upsell
from systems.reaction_role_panel import (_clip, _entry_cap, _fetch_panel_message, _limit_text, _mode_label,
                                         _update_dropdown_message, parse_emoji_for_select, repost_panel,
                                         save_panel_text)

log = logging.getLogger(__name__)


def _role_issue(interaction: discord.Interaction, role: discord.Role, lang: dict) -> str | None:
    """
    Fehlermeldung, falls `role` nicht als Reaktionsrolle taugt — sonst None.
    Discords RoleSelect lässt sich nicht vorfiltern: @everyone, Bot-/Integrationsrollen und
    Rollen über Nexus sind dort immer auswählbar, deshalb wird direkt nach der Auswahl geprüft.
    Gemeinsam genutzt vom Setup (RoleSelectView) und vom Edit-Flow (PanelChangeRoleView).
    """
    if role.is_default():
        return format_issue(can_manage_role(interaction.guild, role), lang)

    if (
        interaction.user.id != interaction.guild.owner_id
        and role >= interaction.user.top_role
    ):
        return with_emoji(NexusEmojis.WARNING, lang.get(
            "rr_role_hierarchy_user",
            "**Error:** This role is ranked equal to or higher than your own highest role. "
            "You cannot use it for reaction roles. Please choose a different role.",
        ))

    if role.managed:
        return error_msg(lang.get(
            "rr_role_managed",
            "**Error:** This role is managed by an integration (e.g., another bot or Server Booster). "
            "This role cannot be used for reaction roles. Please choose a different role.",
        ))

    if role >= interaction.guild.me.top_role:
        return with_emoji(NexusEmojis.WARNING, lang.get(
            "rr_role_hierarchy",
            "**Error:** This role is **above** me in the server hierarchy. "
            "I do not have permission to assign this role to users. Please move my role higher up in your server settings."
        ))

    if not (check := can_grant_role(interaction.guild, role, interaction.user)):
        return format_issue(check, lang)

    return None

# ─── Setup Flow Views ────────────────────────────────────────────────────────

class ReactionRoleCreateModal(NexusModal):
    def __init__(self, bot, channel: discord.TextChannel, lang: dict, color: int, premium: bool):
        super().__init__(lang, title=lang.get("rr_modal_create_title", "Create Reaction Role"))
        self.bot = bot
        self.channel = channel
        self.color = color
        self.premium = premium

        self.rr_title = discord.ui.TextInput(
            label=lang.get("rr_modal_field_title", "Message Title",),
            placeholder=lang.get("rr_modal_title_placeholder", "e.g., 🎭 Role Selection"),
            max_length=256,
            required=True
        )
        self.rr_description = discord.ui.TextInput(
            label=lang.get("rr_modal_field_desc", "Description / Instructions"),
            style=discord.TextStyle.paragraph,
            placeholder=lang.get("rr_modal_desc_placeholder", "React to this message to receive a role..."),
            max_length=4000,
            required=True
        )
        self.add_item(self.rr_title)
        self.add_item(self.rr_description)

        if self.premium:
            radio_group = discord.ui.RadioGroup(
                custom_id="rr_display_mode",
                required=True,
                options=[
                    discord.RadioGroupOption(
                        label=lang.get("rr_mode_reaction_label", "Emoji reactions"),
                        value="reaction",
                        description=lang.get("rr_mode_reaction_desc", "Classic — users click an emoji below the message"),
                        default=True,
                    ),
                    discord.RadioGroupOption(
                        label=lang.get("rr_mode_dropdown_label", "Dropdown menu"),
                        value="dropdown",
                        description=lang.get("rr_mode_dropdown_desc", "Tidy overview for many roles — one click opens a personal menu"),
                        default=False,
                    ),
                ],
            )
            self.display_mode_group = discord.ui.Label(
                text=lang.get("rr_mode_select_label", "How should users pick their roles?"),
                component=radio_group,
            )
            self.add_item(self.display_mode_group)
        else:
            self.display_mode_group = None

    async def on_submit(self, interaction: discord.Interaction):
        display_mode = "reaction"
        if self.display_mode_group is not None:
            display_mode = self.display_mode_group.component.value or "reaction"

        embed = discord.Embed(
            title=self.rr_title.value,
            description=self.rr_description.value,
            color=self.color
        )
        embed.set_footer(text=NEXUS_FOOTER)

        # Ohne Admin: Channel-Rechte vorab prüfen (Reaktions-Modus braucht zusätzlich Reaktionen)
        needed = ["send_messages", "embed_links", "read_message_history"]
        if display_mode == "reaction":
            needed.append("add_reactions")
        check = can_use_channel(self.channel, *needed)
        if not check:
            await interaction.response.send_message(format_issue(check, self.lang), ephemeral=True)
            return

        try:
            msg = await self.channel.send(embed=embed)
        except discord.HTTPException as e:
            log.warning("[RR] Konnte RR-Nachricht in %s nicht senden: %s", self.channel.id, e)
            await interaction.response.send_message(
                error_msg(self.lang.get("error_forbidden", "I'm missing permissions or my role is too low for this. Run `/diagnose` to see what's wrong.")),
                ephemeral=True,
            )
            return

        await db_reaction_roles.create_message_ref(
            interaction.guild_id, self.channel.id, msg.id,
            self.rr_title.value, self.rr_description.value,
            display_mode=display_mode,
        )

        setup_embed = discord.Embed(
            title=self.lang.get("rr_setup_title", "⚙️ Nexus Reaction Roles Setup"),
            description=self.lang.get("rr_setup_description",
                "The target message was created in {channel}.\n"
                "[🔗 Jump to message]({url})\n\n"
                "Click **Add Role** to get started!",
            ).format(channel=self.channel.mention, url=msg.jump_url),
            color=self.color,
        )

        view = ReactionRoleSetupView(self.bot, interaction.user.id, self.channel, msg, self.lang)
        await interaction.response.send_message(embed=setup_embed, view=view, ephemeral=True)
        view.bind(interaction)

class ReactionRoleSetupView(NexusView):
    def __init__(self, bot, owner_id: int, channel: discord.TextChannel, message: discord.Message, lang: dict):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.channel  = channel
        self.panel_message = message
        self.add_role_btn.label = lang.get("rr_btn_add_role", "➕ Add Role")
        self.finish_btn.label   = lang.get("rr_btn_finish",   "Finish")
        self.finish_btn.emoji = discord.PartialEmoji.from_str(NexusEmojis.CHECKMARK)

    @discord.ui.button(label="➕ Add Role", style=discord.ButtonStyle.success)
    async def add_role_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        # Auch hier begrenzen: nach "Rolle hinzufügen" im Edit-Flow landet der Admin in dieser View
        msg_ref = await db_reaction_roles.get_message_ref(interaction.guild_id, self.panel_message.id)
        cap = _entry_cap(msg_ref["display_mode"] if msg_ref else "reaction")
        entries = await db_reaction_roles.get_reaction_roles(interaction.guild_id, self.panel_message.id)
        if len(entries) >= cap:
            await interaction.followup.send(_limit_text(self.lang, cap), ephemeral=True)
            return

        await self.show(
            interaction,
            RoleSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.lang),
            embed=_step_role_embed(self.lang, await db_settings.get_color(interaction.guild_id)),
        )

    @discord.ui.button(label="✅ Fertig", style=discord.ButtonStyle.secondary)
    async def finish_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        color = await db_settings.get_color(interaction.guild_id)
        embed = discord.Embed(
            title=self.lang.get("rr_done", "{nexus_checkmark} Reaction roles configured!").format(nexus_checkmark=NexusEmojis.CHECKMARK),
            description=self.lang.get("rr_done_description", "The message in {channel} is ready.").format(channel=self.channel.mention),
            color=color,
        )
        self.stop()
        await interaction.edit_original_response(embed=embed, view=None)

class RoleSelectView(NexusView):
    def __init__(self, bot, owner_id: int, channel: discord.TextChannel, message: discord.Message, lang: dict, *, from_edit: bool = False):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.from_edit = from_edit
        self.channel  = channel
        self.panel_message = message
        self.select_role.placeholder = self.lang.get("rr_select_role_placeholder", "🎭 Select a role...")

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="🎭 Select a role...",
    )
    async def select_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role = select.values[0]

        if issue := _role_issue(interaction, role, self.lang):
            await interaction.response.send_message(issue, ephemeral=True)
            return

        await self.show(
            interaction,
            EmojiInputView(self.bot, self.owner_id, self.channel, self.panel_message, role, self.lang, from_edit=self.from_edit),
            embed=_step_emoji_embed(role, self.lang, await db_settings.get_color(interaction.guild_id)),
        )

class EmojiInputView(NexusView):
    def __init__(self, bot, owner_id: int, channel: discord.TextChannel, message: discord.Message, role: discord.Role, lang: dict, *, from_edit: bool = False):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.from_edit = from_edit
        self.channel  = channel
        self.panel_message = message
        self.role     = role
        self.emoji_btn.label = lang.get("rr_btn_emoji", "😀 Select Emoji")

    @discord.ui.button(label="😀 Select Emoji", style=discord.ButtonStyle.primary)
    async def emoji_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        # 1. Update der Setup-Nachricht: Warte auf Reaktion
        await interaction.response.edit_message(
            embed=discord.Embed(
                title=with_emoji(NexusEmojis.LOADING, self.lang.get("rr_waiting_emoji_title", "Waiting for Emoji...")),
                description=self.lang.get("rr_waiting_emoji_desc", 
                    "React to the created message in {channel} now!\n\n"
                    "You have **60 seconds**.",
                ).format(channel=self.channel.mention),
                color=await db_settings.get_color(interaction.guild_id),
            ),
            view=None,
        )

        def check(reaction, user):
            return user.id == self.owner_id and reaction.message.id == self.panel_message.id

        while True:
            try:
                reaction, user = await self.bot.wait_for("reaction_add", timeout=60.0, check=check)
                emoji_str = str(reaction.emoji)

                try:
                    await self.panel_message.remove_reaction(reaction.emoji, user)
                except discord.HTTPException:
                    pass

                if isinstance(reaction.emoji, discord.PartialEmoji) or (
                    isinstance(reaction.emoji, discord.Emoji) and not reaction.emoji.is_usable()
                ):
                    await interaction.followup.send(
                        error_msg(self.lang.get(
                            "rr_emoji_foreign",
                            "I can't use this emoji because it's from a server I'm not on. Please pick another one.",
                        )),
                        ephemeral=True,
                    )
                    continue

                # --- FEHLER-CHECK 1: Wird DIESES EMOJI schon auf der Nachricht genutzt? ---
                existing_rr = await db_reaction_roles.get_reaction_role(
                    interaction.guild_id, self.panel_message.id, emoji_str
                )
                if existing_rr is not None:
                    # Wir bringen den User zurück zur Rollenauswahl, damit er neu ansetzen kann
                    await interaction.followup.send(
                        with_emoji(NexusEmojis.WARNING, self.lang.get(
                            "rr_emoji_already_set",
                            "**Notice:** The emoji {emoji_str} is already assigned to this message.\n"
                            "Returning you to the selection so you can try a different role or emoji!",          
                        ).format(emoji_str=emoji_str)),
                        ephemeral=True
                    )
                    await interaction.edit_original_response(
                        embed=_step_role_embed(self.lang, await db_settings.get_color(interaction.guild_id)),
                        view=RoleSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.lang, from_edit=self.from_edit),
                    )
                    break # Loop beenden, da View gewechselt wurde

                # --- FEHLER-CHECK 2: Wird DIESE ROLLE schon auf dieser Nachricht verwendet? ---
                all_current_roles = await db_reaction_roles.get_reaction_roles(
                    interaction.guild_id, self.panel_message.id
                )
                role_already_used = any(rr["role_id"] == self.role.id for rr in all_current_roles)

                if role_already_used:
                    # Freundlichere Formulierung & automatischer Reset zur Rollenauswahl
                    await interaction.followup.send(
                        self.lang.get(
                            "rr_role_already_set",
                            "ℹ️ **Already assigned:** The role {mentioned_role} is already linked to an emoji.\n"
                            "Simply select a different role to continue!",
                        ).format(mentioned_role=self.role.mention),
                        ephemeral=True
                    )
                    await interaction.edit_original_response(
                        embed=_step_role_embed(self.lang, await db_settings.get_color(interaction.guild_id)),
                        view=RoleSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.lang, from_edit=self.from_edit),
                    )
                    break # Loop beenden!

                # --- ERFOLG: Weiter zu Schritt 3 ---
                await self.channel.send(
                    self.lang.get(
                        "rr_emoji_feedback",
                        "{nexus_checkmark} Emoji {emoji} has been applied! Go back to <#{channel_id}> to continue."
                    ).format(
                        nexus_checkmark=NexusEmojis.CHECKMARK,
                        emoji=emoji_str,
                        channel_id=interaction.channel_id,
                    ),
                    delete_after=5,
                )

                premium_status = await is_premium(interaction.guild_id)
                await interaction.edit_original_response(
                    embed=_step_mode_embed(self.role, emoji_str, self.lang, await db_settings.get_color(interaction.guild_id)),
                    view=ModeSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.role, emoji_str, self.lang, has_premium=premium_status, from_edit=self.from_edit),
                )
                break

            except TimeoutError:
                await interaction.edit_original_response(
                    embed=_step_emoji_embed(self.role, self.lang, await db_settings.get_color(interaction.guild_id)),
                    view=EmojiInputView(self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.lang, from_edit=self.from_edit),
                )
                await interaction.followup.send(
                    error_msg(self.lang.get("rr_timeout", "Time expired. Click the button again.",)),
                    ephemeral=True,
                )
                break

class ModeSelectView(NexusView):
    def __init__(self, bot, owner_id: int, channel: discord.TextChannel, message: discord.Message, role: discord.Role, emoji: str, lang: dict, has_premium: bool, from_edit: bool = False):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.from_edit = from_edit
        self.channel  = channel
        self.panel_message = message
        self.role     = role
        self.emoji    = emoji
        self.toggle_btn.label = lang.get("rr_btn_toggle", "Toggle")
        self.toggle_btn.emoji = discord.PartialEmoji.from_str(NexusEmojis.CHECKMARK)

        if has_premium:
            self.unique_btn.label = lang.get("rr_btn_unique_premium", "Unique")
            self.unique_btn.emoji = discord.PartialEmoji.from_str("🎯")
            self.unique_btn.style = discord.ButtonStyle.primary
        else:
            self.unique_btn.label = lang.get("rr_btn_unique_free", "Unique (Premium)")
            self.unique_btn.emoji = NexusEmojis.LOCKED
            self.unique_btn.style = discord.ButtonStyle.secondary

    @discord.ui.button(label="Toggle", style=discord.ButtonStyle.success)
    async def toggle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._save_and_continue(interaction, mode="toggle")

    @discord.ui.button(label="Unique (Premium)", style=discord.ButtonStyle.secondary)
    async def unique_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()   # ohne Premium: Hinweis als neue Nachricht, sonst weiter in derselben
        if not await is_premium(interaction.guild_id):
            await send_upsell(interaction, self.lang, "rr_unique")
            return
        await self._save_and_continue(interaction, mode="unique")

    async def _save_and_continue(self, interaction: discord.Interaction, mode: str):
        if mode == "unique":
            await self.show(
                interaction,
                GroupInputView(self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.emoji, self.lang, from_edit=self.from_edit),
                embed=_step_group_embed(self.role, self.emoji, self.lang, await db_settings.get_color(interaction.guild_id)),
            )
        else:
            await self._save(interaction, mode=mode, group_id=None, previous_view=self)

    async def _save(
        self, interaction: discord.Interaction, mode: str, group_id: int | None,
        *, previous_view: NexusView | None = None,
    ):
        """previous_view: die View, die bei Erfolg gestoppt werden muss — meist self
        (direkter Button-Klick), bei Aufruf über GroupModal/GroupSelectView aber eine
        ANDERE, noch sichtbare View (siehe dort)."""
        # Erst bestätigen, dann Reaktion setzen bzw. Dropdown anpassen (API) — Discord gibt nur 3 s für die erste Antwort
        if not interaction.response.is_done():
            await interaction.response.defer()
        msg_ref = await db_reaction_roles.get_message_ref(interaction.guild_id, self.panel_message.id)
        display_mode = msg_ref["display_mode"] if msg_ref else "reaction"

        if display_mode == "reaction":
            try:
                await self.panel_message.add_reaction(self.emoji)
            except discord.HTTPException:
                await send_ephemeral(interaction, error_msg(self.lang.get("rr_emoji_failed", "Emoji could not be added to the message.")))
                return

        await db_reaction_roles.add_reaction_role(
            guild_id=interaction.guild_id,
            channel_id=self.channel.id,
            message_id=self.panel_message.id,
            role_id=self.role.id,
            emoji=self.emoji,
            mode=mode,
            group_id=group_id,
        )

        if display_mode == "dropdown":
            await _update_dropdown_message(self.panel_message, interaction.guild_id, self.panel_message.id, self.lang)

        if self.from_edit:
            # Aus /reactionrole_edit gestartet: zurück in den Hub, der zeigt die neue Rolle direkt in der Liste
            await _show_hub(interaction, self.bot, self.owner_id, self.panel_message.id, self.lang, previous=previous_view)
            return

        color = await db_settings.get_color(interaction.guild_id)
        embed = discord.Embed(
            title=self.lang.get("rr_role_added_title", "{nexus_checkmark} Role added!").format(nexus_checkmark=NexusEmojis.CHECKMARK),
            description=self.lang.get(
                "rr_added", "{emoji} → {role} (Mode: {mode})"
            ).format(emoji=self.emoji, role=self.role.mention, mode=_mode_label(self.lang, mode)),
            color=color,
        )
        embed.set_footer(text=self.lang.get("rr_add_another_hint", "Would you like to add more roles?"))
        if previous_view is not None:
            previous_view.stop()
        await interaction.edit_original_response(
            embed=embed,
            view=ReactionRoleSetupView(self.bot, self.owner_id, self.channel, self.panel_message, self.lang),
        )

class GroupInputView(NexusView):
    def __init__(self, bot, owner_id: int, channel: discord.TextChannel, message: discord.Message, role: discord.Role, emoji: str, lang: dict, *, from_edit: bool = False):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.from_edit = from_edit
        self.channel  = channel
        self.panel_message = message
        self.role     = role
        self.emoji    = emoji
        self.new_group_btn.label      = lang.get("rr_btn_new_group",      "➕ Create New Group")
        self.existing_group_btn.label = lang.get("rr_btn_existing_group", "📋 Existing Group")

    @discord.ui.button(label="➕ Neue Gruppe erstellen", style=discord.ButtonStyle.primary)
    async def new_group_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Öffnet nur das Modal — diese View bleibt bis zum Submit sichtbar,
        # deshalb sich selbst als parent_view mitgeben, damit das Modal sie
        # bei Erfolg stoppen kann (sonst läuft ihr 300s-Timeout unabhängig weiter).
        await interaction.response.send_modal(
            GroupModal(self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.emoji, self.lang, parent_view=self, from_edit=self.from_edit)
        )

    @discord.ui.button(label="📋 Bestehende Gruppe", style=discord.ButtonStyle.secondary)
    async def existing_group_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        groups = await db_reaction_roles.get_groups(interaction.guild_id)
        if not groups:
            await interaction.followup.send(
                self.lang.get("rr_no_groups", "No existing groups found."),
                ephemeral=True,
            )
            return
        await self.show(
            interaction,
            GroupSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.emoji, groups, self.lang, from_edit=self.from_edit),
            embed=_step_group_select_embed(self.lang, await db_settings.get_color(interaction.guild_id)),
        )

class GroupModal(NexusModal):
    def __init__(self, bot, owner_id: int, channel, message, role, emoji, lang: dict, parent_view: NexusView, *, from_edit: bool = False):
        super().__init__(lang, title=lang.get("rr_modal_group_title", "Create Group"))
        self.bot      = bot
        self.from_edit = from_edit
        self.owner_id = owner_id
        self.channel  = channel
        self.panel_message = message
        self.role     = role
        self.emoji    = emoji
        self.parent_view = parent_view

        # Beschriftung im Konstruktor: das nachträgliche Setzen von .label ist seit discord.py 2.6 veraltet
        self.group_name = discord.ui.TextInput(
            label=self.lang.get("rr_modal_group_label", "Group Name"),
            placeholder=self.lang.get("rr_modal_group_placeholder", "e.g., Colors, Teams, Regions..."),
            min_length=1,
            max_length=100,
        )
        self.add_item(self.group_name)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()   # _save setzt danach die Reaktion (API) und bearbeitet die Nachricht
        group_id  = await db_reaction_roles.create_group(
            interaction.guild_id, self.group_name.value, "unique"
        )
        premium_status = await is_premium(interaction.guild_id)
        mode_view = ModeSelectView(
            self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.emoji, self.lang, has_premium=premium_status, from_edit=self.from_edit
        )
        await mode_view._save(interaction, mode="unique", group_id=group_id, previous_view=self.parent_view)

class GroupSelectView(NexusView):
    def __init__(self, bot, owner_id: int, channel, message, role, emoji, groups: list[dict], lang: dict, *, from_edit: bool = False):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot      = bot
        self.from_edit = from_edit
        self.channel  = channel
        self.panel_message = message
        self.role     = role
        self.emoji    = emoji

        options = [
            discord.SelectOption(label=g["name"], value=str(g["id"]))
            for g in groups
        ][:25]
        select = discord.ui.Select(placeholder=self.lang.get("rr_select_group", "Select a group..."), options=options)
        select.callback = self._select_callback
        self.add_item(select)

    async def _select_callback(self, interaction: discord.Interaction):
        group_id  = int(interaction.data["values"][0])
        premium_status = await is_premium(interaction.guild_id)
        mode_view = ModeSelectView(
            self.bot, self.owner_id, self.channel, self.panel_message, self.role, self.emoji, self.lang, has_premium=premium_status, from_edit=self.from_edit
        )
        await mode_view._save(interaction, mode="unique", group_id=group_id, previous_view=self)

# ─── Embed Helpers ────────────────────────────────────────────────────────────

def _step_role_embed(lang: dict, color: int) -> discord.Embed:
    return discord.Embed(
        title=lang.get("rr_step1_title", "🎭 Step 1: Select Role"),
        description=lang.get("rr_step1_desc", "Select the role that should be assigned."),
        color=color,
    )

def _step_emoji_embed(role: discord.Role, lang: dict, color: int) -> discord.Embed:
    return discord.Embed(
        title=lang.get("rr_step2_title", "😀 Step 2: Choose Emoji"),
        description=lang.get(
            "rr_step2_desc",
            "Role: {role}\n\n1. Click the blue button below.\n" \
            "2. React **directly on the setup message** with your desired emoji.\n\n"
            "Standard and server emojis both work.",
        ).format(role=role.mention),
        color=color,
    )

def _step_mode_embed(role: discord.Role, emoji: str, lang: dict, color: int) -> discord.Embed:
    return discord.Embed(
        title=lang.get("rr_step3_title", "⚙️ Step 3: Choose Mode"),
        description=lang.get(
            "rr_step3_desc",
            "Role: {role} | Emoji: {emoji}\n\n"
            "**Toggle** — Clicking grants the role, clicking again removes it.\n"
            "**Unique** ⭐ — Users can only own one role from this group.",           
        ).format(role=role.mention, emoji=emoji),
        color=color,
    )

def _step_group_embed(role: discord.Role, emoji: str, lang: dict, color: int) -> discord.Embed:
    return discord.Embed(
        title=lang.get("rr_step4_title", "📋 Step 4: Choose Group"),
        description=lang.get(
            "rr_step4_desc",
            "Role: {role} | Emoji: {emoji}\n\nGroups ensure that when selecting a role, all other roles in this group are automatically removed."
        ).format(role=role.mention, emoji=emoji),
        color=color,
    )

def _step_group_select_embed(lang: dict, color: int) -> discord.Embed:
    return discord.Embed(
        title=lang.get("rr_group_select_title", "📋 Select Existing Group"),
        description=lang.get("rr_group_select_desc", "Select an existing group from the dropdown."),
        color=color,
    )

# ─── /reactionrole_edit — Übersicht + Hub ────────────────────────────────────

def _panel_gone_text(lang: dict) -> str:
    return error_msg(lang.get(
        "rr_edit_panel_gone",
        "This reaction role panel no longer exists (deleted in the meantime?).",
    ))

async def _show_hub(
    interaction: discord.Interaction,
    bot,
    owner_id: int,
    message_id: int,
    lang: dict,
    *,
    previous: NexusView | None = None,
):
    """
    Zeigt den Hub frisch aus der DB in der bestehenden (ephemeralen) Nachricht an.
    Anders als CategoryEditView in tickets.py wird hier jedes Mal eine NEUE Instanz gebaut:
    So läuft der Timeout pro Anzeige neu, und ein zwischenzeitlich abgelaufener Hub kann
    keine toten Buttons hinterlassen, wenn der Admin aus einer Unter-View zurückkommt.
    previous: die gerade sichtbare View — wird gestoppt, damit ihr Timeout den Hub nicht überschreibt.
    """
    # Der Hub holt die Panel-Nachricht per API — vorher bestätigen (Discord gibt nur 3 s für die erste Antwort)
    if not interaction.response.is_done():
        await interaction.response.defer()
    if previous is not None:
        previous.stop()

    view = PanelEditView(bot, owner_id, message_id, lang)
    embed = await view.load(interaction.guild)
    if embed is None:
        view.stop()
        kwargs = {"content": _panel_gone_text(lang), "embed": None, "view": None}
    else:
        kwargs = {"content": None, "embed": embed, "view": view}

    await interaction.edit_original_response(**kwargs)

    if embed is not None:
        view.bind(interaction)

class PanelEditView(NexusView):
    """Hub für /reactionrole_edit: Text ändern, Rollen hinzufügen/entfernen/tauschen, Neu-Posten."""

    def __init__(self, bot, owner_id: int, message_id: int, lang: dict):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.bot        = bot
        self.message_id = message_id
        self.msg_ref: dict = {}
        self.has_ref    = True
        self.entries: list[dict] = []
        self.channel: discord.TextChannel | None = None
        self.panel_message: discord.Message | None = None
        self.status     = "ok"

        self.text_btn.label   = lang.get("rr_edit_btn_text",   "Edit text")
        self.add_btn.label    = lang.get("rr_edit_btn_add",    "Add role")
        self.remove_btn.label = lang.get("rr_edit_btn_remove", "Remove role")
        self.change_btn.label = lang.get("rr_edit_btn_change", "Change role")
        self.repost_btn.label = lang.get("rr_edit_btn_repost", "Repost")

    async def load(self, guild: discord.Guild) -> discord.Embed | None:
        """Lädt Panel + Einträge frisch und setzt die Buttons passend. None = Panel existiert nicht mehr."""
        msg_ref = await db_reaction_roles.get_message_ref(guild.id, self.message_id)
        entries = await db_reaction_roles.get_reaction_roles(guild.id, self.message_id)
        if msg_ref is None and not entries:
            return None

        if msg_ref is None:
            # Alt-Panel ohne Metadaten-Eintrag: Channel aus den Zuordnungen, klassischer Reaktions-Modus
            msg_ref = {
                "channel_id": entries[0]["channel_id"],
                "title": None,
                "description": None,
                "display_mode": "reaction",
            }
            self.has_ref = False

        self.msg_ref = msg_ref
        self.entries = entries
        self.channel, self.panel_message, self.status = await _fetch_panel_message(
            guild, msg_ref["channel_id"], self.message_id
        )

        # Hinzufügen braucht die Nachricht (Emoji-Reaktion darauf), Neu-Posten nur, wenn sie wirklich weg ist
        self.add_btn.disabled    = self.status != "ok"
        self.remove_btn.disabled = not entries
        self.change_btn.disabled = not entries
        self.repost_btn.disabled = self.status not in ("message_gone", "channel_gone")
        if not self.repost_btn.disabled:
            self.repost_btn.style = discord.ButtonStyle.success

        color = await db_settings.get_color(guild.id)
        return self._overview_embed(guild, color)

    def current_text(self) -> tuple[str, str]:
        """Titel/Beschreibung aus der DB — bei Alt-Panels ohne Eintrag aus dem Embed der Nachricht."""
        title       = self.msg_ref.get("title") or ""
        description = self.msg_ref.get("description") or ""
        if not title and self.panel_message and self.panel_message.embeds:
            source      = self.panel_message.embeds[0]
            title       = source.title or ""
            description = description or source.description or ""
        return title, description

    def _overview_embed(self, guild: discord.Guild, color: int) -> discord.Embed:
        lang = self.lang
        title = self.current_text()[0] or lang.get("rr_edit_untitled", "(untitled)")
        embed = discord.Embed(
            title=lang.get("rr_edit_title", "{setting} Edit message: {name}").format(
                setting=NexusEmojis.Modules.SETTINGS, name=_clip(title, 200)
            ),
            color=color,
        )

        lines = []
        if self.status == "ok":
            lines.append(lang.get("rr_edit_location", "📍 {channel} • [🔗 Jump to message]({url})").format(
                channel=self.channel.mention, url=self.panel_message.jump_url
            ))
        elif self.status == "message_gone":
            lines.append(with_emoji(NexusEmojis.WARNING, lang.get(
                "rr_edit_message_gone",
                "The panel message in {channel} was deleted. Click **Repost** to post it again — all roles are kept.",
            ).format(channel=self.channel.mention)))
        elif self.status == "channel_gone":
            lines.append(with_emoji(NexusEmojis.WARNING, lang.get(
                "rr_edit_channel_gone",
                "The panel's channel no longer exists. Click **Repost** and pick a new channel — all roles are kept.",
            )))
        else:
            # Kein Lesezugriff: konkret sagen, was fehlt (Forbidden trotz passender Rechte → generischer Text)
            issue = format_issue(can_use_channel(self.channel, "read_message_history"), lang)
            lines.append(issue or error_msg(lang.get(
                "error_forbidden",
                "I'm missing permissions or my role is too low for this. Run `/diagnose` to see what's wrong.",
            )))

        mode = self.msg_ref["display_mode"]
        if mode == "dropdown":
            mode_label = lang.get("rr_mode_dropdown_label", "Dropdown menu")
        else:
            mode_label = lang.get("rr_mode_reaction_label", "Emoji reactions")
        lines.append(lang.get("rr_edit_display_mode", "🧩 Display: **{mode}**").format(mode=mode_label))
        embed.description = "\n".join(lines)

        deleted_label = lang.get("rr_edit_role_deleted", "⚠️ deleted role")
        role_lines = []
        for rr in self.entries:
            role_text = f"<@&{rr['role_id']}>" if guild.get_role(rr["role_id"]) else deleted_label
            role_lines.append(f"{rr['emoji']} → {role_text} ({_mode_label(lang, rr['mode'])})")
        embed.add_field(
            name=lang.get("rr_edit_roles_field", "🎭 Roles ({count}/{max})").format(
                count=len(self.entries), max=_entry_cap(mode)
            ),
            value=_clip("\n".join(role_lines), 1024) if role_lines else lang.get(
                "rr_edit_no_roles", "*No roles yet — click **Add role**.*"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Nexus • Reaction Roles • {self.message_id}")
        return embed

    @discord.ui.button(label="Edit text", emoji="✏️", style=discord.ButtonStyle.secondary, row=0)
    async def text_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PanelTextModal(self, self.lang))

    @discord.ui.button(label="Add role", emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        display_mode = self.msg_ref["display_mode"]
        cap = _entry_cap(display_mode)
        entries = await db_reaction_roles.get_reaction_roles(interaction.guild_id, self.message_id)
        if len(entries) >= cap:
            await interaction.followup.send(_limit_text(self.lang, cap), ephemeral=True)
            return

        # Reaktions-Modus: Nexus hängt das Emoji am Ende selbst an die Nachricht
        needed = ["read_message_history"]
        if display_mode == "reaction":
            needed.append("add_reactions")
        if not (check := can_use_channel(self.channel, *needed)):
            await interaction.followup.send(format_issue(check, self.lang), ephemeral=True)
            return

        # Ab hier übernimmt der bestehende Setup-Flow (Rolle → Emoji → Modus) inkl. aller Prüfungen
        await self.show(
            interaction,
            RoleSelectView(self.bot, self.owner_id, self.channel, self.panel_message, self.lang, from_edit=True),
            embed=_step_role_embed(self.lang, await db_settings.get_color(interaction.guild_id)),
        )

    @discord.ui.button(label="Remove role", emoji="➖", style=discord.ButtonStyle.danger, row=0)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.show(
            interaction,
            PanelEntrySelectView(self, interaction.guild, action="remove"),
            embed=discord.Embed(
                title=self.lang.get("rr_edit_remove_title", "➖ Remove roles"),
                description=self.lang.get(
                    "rr_edit_remove_desc",
                    "Select the roles to remove from this panel. Members keep roles they already have.",
                ),
                color=await db_settings.get_color(interaction.guild_id),
            ),
        )

    @discord.ui.button(label="Change role", emoji="🔄", style=discord.ButtonStyle.primary, row=0)
    async def change_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.show(
            interaction,
            PanelEntrySelectView(self, interaction.guild, action="change"),
            embed=discord.Embed(
                title=self.lang.get("rr_edit_change_title", "🔄 Change role"),
                description=self.lang.get(
                    "rr_edit_change_pick_desc",
                    "Select the entry whose role should be replaced. Emoji and mode stay the same. "
                    "Members keep the old role — only new reactions grant the new one.",
                ),
                color=await db_settings.get_color(interaction.guild_id),
            ),
        )

    @discord.ui.button(label="Repost", emoji="📤", style=discord.ButtonStyle.secondary, row=1)
    async def repost_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.show(
            interaction,
            PanelRepostView(self),
            embed=discord.Embed(
                title=self.lang.get("rr_edit_repost_title", "📤 Repost"),
                description=self.lang.get(
                    "rr_edit_repost_desc",
                    "Choose the channel where the panel should be posted again. All roles and settings are kept.",
                ),
                color=await db_settings.get_color(interaction.guild_id),
            ),
        )

class PanelTextModal(NexusModal):
    def __init__(self, hub: PanelEditView, lang: dict):
        super().__init__(lang, title=lang.get("rr_edit_text_modal_title", "Edit text"))
        self.hub = hub
        current_title, current_description = hub.current_text()

        self.rr_title = discord.ui.TextInput(
            label=lang.get("rr_modal_field_title", "Message Title"),
            default=current_title[:256] or None,
            max_length=256,
            required=True,
        )
        self.rr_description = discord.ui.TextInput(
            label=lang.get("rr_modal_field_desc", "Description / Instructions"),
            style=discord.TextStyle.paragraph,
            default=current_description[:4000] or None,
            max_length=4000,
            required=True,
        )
        self.add_item(self.rr_title)
        self.add_item(self.rr_description)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        hub = self.hub

        # "gone": inzwischen woanders gelöscht (Dashboard, /reactionrole_delete) — _show_hub meldet das selbst
        status = await save_panel_text(interaction.guild, hub.message_id, self.rr_title.value, self.rr_description.value)
        if status == "saved_only":
            warning = self.lang.get(
                "rr_edit_text_saved_only",
                "💾 Text saved. The panel message is currently not reachable — the new text will be used when you repost it.",
            )
        elif status == "not_own":
            warning = with_emoji(NexusEmojis.WARNING, self.lang.get(
                "rr_edit_not_own_message",
                "Text saved, but this panel message wasn't posted by me, so I can't edit it.",
            ))
        elif status == "failed":
            warning = error_msg(self.lang.get(
                "error_forbidden",
                "I'm missing permissions or my role is too low for this. Run `/diagnose` to see what's wrong.",
            ))
        else:
            warning = None

        await _show_hub(interaction, hub.bot, hub.owner_id, hub.message_id, self.lang, previous=hub)
        if warning:
            await interaction.followup.send(warning, ephemeral=True)

class PanelEntrySelectView(NexusView):
    """Auswahl von Einträgen des Panels — mehrere zum Entfernen, einer zum Rollentausch."""

    def __init__(self, hub: PanelEditView, guild: discord.Guild, *, action: str):
        super().__init__(hub.lang, owner_id=hub.owner_id, require=None, timeout=180)
        self.hub    = hub
        self.action = action
        self.back_btn.label = self.lang.get("rr_edit_btn_back", "Back")

        deleted_label = self.lang.get("rr_edit_role_deleted", "⚠️ deleted role")
        options = []
        for rr in hub.entries[:25]:
            role = guild.get_role(rr["role_id"])
            _, emoji = parse_emoji_for_select(rr["emoji"])
            options.append(discord.SelectOption(
                label=_clip(role.name if role else deleted_label),
                value=str(rr["id"]),
                emoji=emoji,
                description=_clip(_mode_label(self.lang, rr["mode"])),
            ))

        if action == "remove":
            placeholder = self.lang.get("rr_edit_select_remove", "Select roles to remove...")
        else:
            placeholder = self.lang.get("rr_edit_select_change", "Select the entry to change...")
        select = discord.ui.Select(
            placeholder=placeholder,
            options=options,
            min_values=1,
            max_values=len(options) if action == "remove" else 1,
            row=0,
        )
        select.callback = self._select_callback
        self.add_item(select)

    @discord.ui.button(label="Back", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)

    async def _select_callback(self, interaction: discord.Interaction):
        entry_ids = {int(v) for v in interaction.data["values"]}
        if self.action == "remove":
            await self._remove(interaction, entry_ids)
            return

        entry = next((rr for rr in self.hub.entries if rr["id"] in entry_ids), None)
        if entry is None:
            await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)
            return
        await self.show(
            interaction,
            PanelChangeRoleView(self.hub, entry),
            embed=discord.Embed(
                title=self.lang.get("rr_edit_change_title", "🔄 Change role"),
                description=self.lang.get(
                    "rr_edit_change_desc",
                    "Current: {emoji} → {role}\n\nSelect the new role for this emoji.",
                ).format(emoji=entry["emoji"], role=f"<@&{entry['role_id']}>"),
                color=await db_settings.get_color(interaction.guild_id),
            ),
        )

    async def _remove(self, interaction: discord.Interaction, entry_ids: set[int]):
        await interaction.response.defer()
        hub      = self.hub
        guild_id = interaction.guild_id

        removed = []
        for rr in hub.entries:
            if rr["id"] in entry_ids and await db_reaction_roles.delete_reaction_role(rr["id"], guild_id):
                removed.append(rr)

        reactions_left = False
        message = hub.panel_message
        if message is not None and removed:
            if hub.msg_ref["display_mode"] == "dropdown":
                try:
                    await _update_dropdown_message(message, guild_id, hub.message_id, self.lang)
                except discord.HTTPException as e:
                    log.warning("[RR] Dropdown von Panel %s auf %s nicht aktualisiert: %s", hub.message_id, guild_id, e)
            else:
                for rr in removed:
                    try:
                        await message.clear_reaction(rr["emoji"])
                    except discord.Forbidden:
                        # Ohne "Nachrichten verwalten" bleiben die Reaktionen der Mitglieder stehen —
                        # harmlos (keine Zuordnung mehr), aber wenigstens die eigene entfernen
                        reactions_left = True
                        try:
                            await message.remove_reaction(rr["emoji"], interaction.guild.me)
                        except discord.HTTPException:
                            pass
                    except discord.HTTPException:
                        pass

        await _show_hub(interaction, hub.bot, self.owner_id, hub.message_id, self.lang, previous=self)
        if reactions_left:
            await interaction.followup.send(
                with_emoji(NexusEmojis.WARNING, self.lang.get(
                    "rr_edit_reactions_left",
                    "Roles removed, but I couldn't clear the members' reactions (missing **Manage Messages**). "
                    "They no longer do anything and can be removed manually.",
                )),
                ephemeral=True,
            )

class PanelChangeRoleView(NexusView):
    """Tauscht die Rolle eines Eintrags aus — Emoji, Modus und Gruppe bleiben unverändert."""

    def __init__(self, hub: PanelEditView, entry: dict):
        super().__init__(hub.lang, owner_id=hub.owner_id, require=None, timeout=180)
        self.hub   = hub
        self.entry = entry
        self.select_role.placeholder = self.lang.get("rr_select_role_placeholder", "🎭 Select a role...")
        self.back_btn.label = self.lang.get("rr_edit_btn_back", "Back")

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="🎭 Select a role...", row=0)
    async def select_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role     = select.values[0]
        guild_id = interaction.guild_id

        if issue := _role_issue(interaction, role, self.lang):
            await interaction.response.send_message(issue, ephemeral=True)
            return

        entries = await db_reaction_roles.get_reaction_roles(guild_id, self.hub.message_id)
        current = next((rr for rr in entries if rr["id"] == self.entry["id"]), None)
        if current is None:
            # Eintrag inzwischen woanders entfernt — zurück in den Hub, der zeigt den aktuellen Stand
            await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)
            await interaction.followup.send(
                error_msg(self.lang.get("rr_edit_entry_gone", "This entry no longer exists.")), ephemeral=True
            )
            return

        # Gleiche Rolle gewählt: nichts zu tun (UPDATE würde 0 Zeilen melden und wie ein Fehler aussehen)
        if role.id == current["role_id"]:
            await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)
            return

        if any(rr["role_id"] == role.id for rr in entries):
            await interaction.response.send_message(
                self.lang.get(
                    "rr_role_already_set",
                    "ℹ️ **Already assigned:** The role {mentioned_role} is already linked to an emoji.\n"
                    "Simply select a different role to continue!",
                ).format(mentioned_role=role.mention),
                ephemeral=True,
            )
            return

        await db_reaction_roles.update_reaction_role_role(current["id"], guild_id, role.id)
        log.info("[RR] Panel %s auf %s: %s → Rolle %s getauscht.", self.hub.message_id, guild_id, current["emoji"], role.id)
        await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)

    @discord.ui.button(label="Back", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)

class PanelRepostView(NexusView):
    """Postet ein Panel neu, dessen Nachricht oder Channel gelöscht wurde, und zieht alle Einträge mit um."""

    def __init__(self, hub: PanelEditView):
        super().__init__(hub.lang, owner_id=hub.owner_id, require=None, timeout=180)
        self.hub = hub
        self.select_channel.placeholder = self.lang.get("rr_edit_repost_placeholder", "📍 Select a channel...")
        self.back_btn.label = self.lang.get("rr_edit_btn_back", "Back")

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="📍 Select a channel...",
        row=0,
    )
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        hub     = self.hub
        guild   = interaction.guild
        channel = guild.get_channel(select.values[0].id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                error_msg(self.lang.get("error_generic", "Something went wrong. Please try again later.")), ephemeral=True
            )
            return

        await interaction.response.defer()
        result = await repost_panel(guild, hub.message_id, channel, self.lang)

        # Bei fehlenden Rechten bleibt die Channel-Auswahl offen, damit ein anderer Channel gewählt werden kann
        if result.status == "no_perms":
            await interaction.followup.send(format_issue(result.check, self.lang), ephemeral=True)
            return
        if result.status == "send_failed":
            await interaction.followup.send(
                error_msg(self.lang.get("error_forbidden", "I'm missing permissions or my role is too low for this. Run `/diagnose` to see what's wrong.")),
                ephemeral=True,
            )
            return

        # "gone" / "still_there": der Hub zeigt den aktuellen Stand (Panel weg bzw. Nachricht wieder erreichbar)
        new_id = result.message.id if result.message else hub.message_id
        await _show_hub(interaction, hub.bot, self.owner_id, new_id, self.lang, previous=self)
        if failed := result.failed:
            await interaction.followup.send(
                with_emoji(NexusEmojis.WARNING, self.lang.get(
                    "rr_edit_repost_partial",
                    "Panel reposted, but I couldn't restore: {items}. Remove and re-add these roles if needed.",
                ).format(items=" ".join(failed))),
                ephemeral=True,
            )

    @discord.ui.button(label="Back", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_hub(interaction, self.hub.bot, self.owner_id, self.hub.message_id, self.lang, previous=self)
