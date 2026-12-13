import logging
import discord
from discord import app_commands
from discord.ext import commands
from database import db_settings, db_reaction_roles
from systems.premium import is_premium
from cogs.utils import get_lang, module_required
from emojis import NexusEmojis
from systems.hierarchy import can_manage_role, can_set_up_self_roles, format_issue
from systems.ui import error_msg, with_emoji
from systems.reaction_role_panel import _clip, _mode_label, parse_emoji_for_select
from systems.reaction_role_ui import _show_hub, ReactionRoleCreateModal

log = logging.getLogger(__name__)

# ─── Cog ─────────────────────────────────────────────────────────────────────

class ReactionRoles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.user_id == self.bot.user.id:
            return
        await self._handle_reaction(payload, add=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.user_id == self.bot.user.id:
            return
        await self._handle_reaction(payload, add=False)

    async def _handle_reaction(self, payload: discord.RawReactionActionEvent, add: bool):
        emoji_str = str(payload.emoji)
        rr = await db_reaction_roles.get_reaction_role(
            payload.guild_id, payload.message_id, emoji_str
        )
        if rr is None:
            return

        msg_ref = await db_reaction_roles.get_message_ref(payload.guild_id, payload.message_id)
        display_mode = msg_ref["display_mode"] if msg_ref else "reaction"
        if display_mode != "reaction":
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except (discord.NotFound, discord.HTTPException):
                log.warning(
                    "[RR] Konnte Member %s auf %s nicht auflösen (Cache-Miss + fetch fehlgeschlagen).",
                    payload.user_id, guild.name
                )
                return

        role = guild.get_role(rr["role_id"])
        if not role or member.bot:
            return

        if add:
            if rr["mode"] == "unique" and rr["group_id"]:
                group_roles = await db_reaction_roles.get_group_roles(
                    payload.guild_id, rr["group_id"]
                )
                rr_msg = None
                channel = guild.get_channel(payload.channel_id)
                for gr in group_roles:
                    if gr["role_id"] != rr["role_id"]:
                        other_role = guild.get_role(gr["role_id"])
                        if other_role and other_role in member.roles:
                            if not can_manage_role(guild, other_role):
                                continue
                            try:
                                await member.remove_roles(other_role, reason="Nexus Reaction Roles (unique)")
                            except discord.HTTPException as e:
                                log.warning("[RR] Konnte Rolle %s auf %s nicht entfernen: %s", other_role.id, guild.id, e)
                                continue
                            if isinstance(channel, discord.TextChannel):
                                try:
                                    if rr_msg is None:
                                        rr_msg = await channel.fetch_message(payload.message_id)
                                    await rr_msg.remove_reaction(gr["emoji"], member)
                                except discord.HTTPException:
                                    pass
        check = can_manage_role(guild, role)
        if not check:
            log.warning(
                "[RR] Rolle %s auf %s nicht verwaltbar: %s %s",
                role.id, guild.id, check.issue.value, check.missing,
            )
            return

        try:
            if add:
                await member.add_roles(role, reason="Nexus Reaction Roles")
            else:
                await member.remove_roles(role, reason="Nexus Reaction Roles")
        except discord.HTTPException as e:
            log.warning("[RR] Rollenänderung %s für %s auf %s fehlgeschlagen: %s", role.id, member.id, guild.id, e)

    @app_commands.command(name="reactionrole_create", description=app_commands.locale_str("cmd_rr_create_desc"))
    @app_commands.default_permissions(manage_roles=True)
    @module_required("reaction_roles")
    async def reactionrole_create(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ):
        lang  = await get_lang(interaction.guild_id)
        # default_permissions lässt sich pro Server überschreiben — vor dem Erstellen selbst prüfen
        if not (check := can_set_up_self_roles(interaction.guild, interaction.user)):
            await interaction.response.send_message(format_issue(check, lang), ephemeral=True)
            return

        color = await db_settings.get_color(interaction.guild_id)
        premium = await is_premium(interaction.guild_id)

        await interaction.response.send_modal(
            ReactionRoleCreateModal(self.bot, channel, lang, color, premium)
        )

    @app_commands.command(name="reactionrole_list", description=app_commands.locale_str("cmd_rr_list_desc"))
    @app_commands.default_permissions(manage_roles=True)
    @module_required("reaction_roles")
    async def reactionrole_list(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang     = await get_lang(interaction.guild_id)
        messages = await db_reaction_roles.get_all_panels(interaction.guild_id)

        if not messages:
            await interaction.followup.send(
                lang.get("rr_list_empty"), ephemeral=True
            )
            return

        color = await db_settings.get_color(interaction.guild_id)
        embed = discord.Embed(title=lang.get("rr_list_title"), color=color)
        for msg_data in messages:
            roles = await db_reaction_roles.get_reaction_roles(
                interaction.guild_id, msg_data["message_id"]
            )
            role_list = "\n".join(
                f"{rr['emoji']} → <@&{rr['role_id']}> ({_mode_label(lang, rr['mode'])})"
                for rr in roles
            )
            embed.add_field(
                name=lang.get("rr_list_message", "Message `{message_id}`").format(message_id=msg_data["message_id"])
                    + (f" — {msg_data['title']}" if msg_data.get("title") else ""),
                value=role_list or "—",
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="reactionrole_delete", description=app_commands.locale_str("cmd_rr_delete_desc"))
    @app_commands.default_permissions(manage_roles=True)
    @module_required("reaction_roles")
    async def reactionrole_delete(
        self,
        interaction: discord.Interaction,
        message_id: str,
    ):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        # default_permissions lässt sich pro Server überschreiben — vor dem Löschen selbst prüfen (wie create/edit)
        if not (check := can_set_up_self_roles(interaction.guild, interaction.user)):
            await interaction.followup.send(format_issue(check, lang), ephemeral=True)
            return

        try:
            msg_id = int(message_id)
        except ValueError:
            await interaction.followup.send(
                error_msg(lang.get("invalid_id", "Invalid ID.")), ephemeral=True
            )
            return

        msg_ref = await db_reaction_roles.get_message_ref(interaction.guild_id, msg_id)
        roles = await db_reaction_roles.get_reaction_roles(interaction.guild_id, msg_id)
        if not msg_ref and not roles:
            await interaction.followup.send(
                error_msg(lang.get("rr_not_found", "This reaction role no longer exists.")), ephemeral=True
            )
            return

        channel_id = msg_ref["channel_id"] if msg_ref else roles[0].get("channel_id")
        channel = interaction.guild.get_channel(channel_id)
        display_mode = msg_ref["display_mode"] if msg_ref else "reaction"

        if isinstance(channel, discord.TextChannel):
            try:
                msg = await channel.fetch_message(msg_id)
                if display_mode == "dropdown":
                    await msg.edit(view=None)
                else:
                    await msg.clear_reactions()
            except (discord.NotFound, discord.Forbidden):
                pass

        for rr in roles:
            await db_reaction_roles.delete_reaction_role(rr["id"], interaction.guild_id)
        await db_reaction_roles.delete_message_ref(interaction.guild_id, msg_id)

        await interaction.followup.send(
            lang.get("rr_delete_success", "{nexus_checkmark} All reaction roles for message `{id}` have been removed.").format(
                nexus_checkmark=NexusEmojis.CHECKMARK,
                id=msg_id
            ), ephemeral=True
        )

    @app_commands.command(name="reactionrole_edit", description=app_commands.locale_str("cmd_rr_edit_desc"))
    @app_commands.default_permissions(manage_roles=True)
    @module_required("reaction_roles")
    @app_commands.describe(message_id=app_commands.locale_str("cmd_rr_edit_param_desc"))
    async def reactionrole_edit(
        self,
        interaction: discord.Interaction,
        message_id: str,
    ):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        # default_permissions lässt sich pro Server überschreiben — vor dem Bearbeiten selbst prüfen
        if not (check := can_set_up_self_roles(interaction.guild, interaction.user)):
            await interaction.followup.send(format_issue(check, lang), ephemeral=True)
            return

        try:
            msg_id = int(message_id)
        except ValueError:
            await interaction.followup.send(error_msg(lang.get("invalid_id", "Invalid ID.")), ephemeral=True)
            return

        msg_ref = await db_reaction_roles.get_message_ref(interaction.guild_id, msg_id)
        roles = await db_reaction_roles.get_reaction_roles(interaction.guild_id, msg_id)
        if not msg_ref and not roles:
            await interaction.followup.send(
                error_msg(lang.get("rr_not_found", "This reaction role no longer exists.")), ephemeral=True
            )
            return

        # Der Hub holt die Discord-Nachricht per API — das kann knapp an die 3-Sekunden-Grenze gehen
        await _show_hub(interaction, self.bot, interaction.user.id, msg_id, lang)

    @reactionrole_edit.autocomplete("message_id")
    async def _rr_edit_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        # Auch Panels ohne Rollen anbieten (frisch angelegt oder alle entfernt) — genau die will man bearbeiten
        messages = await db_reaction_roles.get_all_panels(interaction.guild_id)
        return await self._panel_choices(interaction, current, messages)

    @reactionrole_delete.autocomplete("message_id")
    async def _rr_message_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        # Panels ohne Rollen gehören dazu — sonst ließen sie sich nur per Hand-ID löschen
        messages = await db_reaction_roles.get_all_panels(interaction.guild_id)
        return await self._panel_choices(interaction, current, messages)

    async def _panel_choices(
        self,
        interaction: discord.Interaction,
        current: str,
        messages: list[dict],
    ) -> list[app_commands.Choice[str]]:
        lang = await get_lang(interaction.guild_id)
        choices = []

        msg_template = lang.get("rr_autocomplete_label", "Message in {channel_name} ({msg_id})")
        id_fallback = lang.get("rr_autocomplete_id_fallback", "ID:")

        for msg_data in messages:
            msg_id = str(msg_data["message_id"])
            channel_id = msg_data.get("channel_id")

            channel = interaction.guild.get_channel(channel_id)
            channel_name = f"#{channel.name}" if channel else f"{id_fallback} {channel_id}"

            label = msg_template.format(channel_name=channel_name, msg_id=msg_id)

            if len(label) > 100:
                template_base_len = len(msg_template.format(channel_name="", msg_id=msg_id))
                allowed_channel_len = 100 - template_base_len - 3 # -3 für die "..."
                
                short_channel = channel_name[:allowed_channel_len] + "..."
                label = msg_template.format(channel_name=short_channel, msg_id=msg_id)
            
            if current.lower() in label.lower() or current in msg_id:
                choices.append(app_commands.Choice(name=label, value=msg_id))
        
        return choices[:25]

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        custom_id = interaction.data.get("custom_id") if interaction.data else None
        if not custom_id or not custom_id.startswith("rr_"):
            return
        if interaction.type != discord.InteractionType.component:
            return
        if interaction.response.is_done():
            return

        if custom_id.startswith("rr_open_"):
            await self._open_personal_select(interaction, custom_id)
            return

        if custom_id.startswith("rr_submit_"):
            await self._handle_dropdown_submit(interaction, custom_id)
            return

    async def _open_personal_select(self, interaction: discord.Interaction, custom_id: str):
        lang = await get_lang(interaction.guild_id)
        msg_id = int(custom_id.split("rr_open_")[1])
        roles = await db_reaction_roles.get_reaction_roles(interaction.guild_id, msg_id)

        if not roles:
            await interaction.response.send_message(
                error_msg(lang.get("rr_not_found", "This reaction role no longer exists.")), ephemeral=True
            )
            return

        member = interaction.user
        user_role_ids = {r.id for r in member.roles}

        label_prefix = lang.get("rr_prem_label_prefix", "Role:")
        desc_template = lang.get("rr_prem_desc_template", "Select this for the {role_name} role")

        options = []
        for rr in roles:
            role_obj = interaction.guild.get_role(rr["role_id"])
            if not role_obj:
                continue
            label_text, partial_emoji = parse_emoji_for_select(rr["emoji"])
            options.append(
                discord.SelectOption(
                    label=_clip(f"{label_prefix} {role_obj.name}"),
                    value=str(rr["role_id"]),
                    emoji=partial_emoji,
                    description=_clip(desc_template.format(role_name=role_obj.name)),
                    default=(rr["role_id"] in user_role_ids),
                )
            )

        if not options:
            await interaction.response.send_message(
                error_msg(lang.get("rr_not_found", "This reaction role no longer exists.")), ephemeral=True
            )
            return

        options = options[:25]

        select = discord.ui.Select(
            placeholder=lang.get("rr_prem_placeholder", "Select your roles..."),
            options=options,
            custom_id=f"rr_submit_{msg_id}",
            min_values=0,
            max_values=len(options),
        )
        view = discord.ui.View(timeout=300)
        view.add_item(select)

        await interaction.response.send_message(view=view, ephemeral=True)

    async def _handle_dropdown_submit(self, interaction: discord.Interaction, custom_id: str):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)

        selected_role_ids = {int(val) for val in interaction.data.get("values", [])}
        member = interaction.user
        msg_id = int(custom_id.split("rr_submit_")[1])
        roles = await db_reaction_roles.get_reaction_roles(interaction.guild_id, msg_id)

        if not roles:
            await interaction.followup.send(
                error_msg(lang.get("rr_not_found", "This reaction role no longer exists.")), ephemeral=True
            )
            return

        user_role_ids = {r.id for r in member.roles}
        guild = interaction.guild

        # 1. Pro Unique-Gruppe genau EINE Rolle festlegen.
        #    Neu gewählte Rollen haben Vorrang vor bereits vorhandenen.
        group_choice: dict[int, int] = {}
        for rr in roles:
            if rr["mode"] == "unique" and rr["group_id"] and rr["role_id"] in selected_role_ids:
                gid = rr["group_id"]
                prev = group_choice.get(gid)
                if prev is None or (prev in user_role_ids and rr["role_id"] not in user_role_ids):
                    group_choice[gid] = rr["role_id"]

        roles_to_add: set[discord.Role] = set()
        roles_to_remove: set[discord.Role] = set()

        for rr in roles:
            role_obj = guild.get_role(rr["role_id"])
            if not role_obj:
                continue

            if rr["mode"] == "unique" and rr["group_id"]:
                wanted = group_choice.get(rr["group_id"]) == rr["role_id"]
            else:
                wanted = rr["role_id"] in selected_role_ids

            if wanted and rr["role_id"] not in user_role_ids:
                roles_to_add.add(role_obj)
            elif not wanted and rr["role_id"] in user_role_ids:
                roles_to_remove.add(role_obj)

        # 2. Gruppen können über mehrere Nachrichten gehen → andere Gruppenrollen ebenfalls entfernen
        for gid, chosen_id in group_choice.items():
            if chosen_id in user_role_ids:
                continue
            for gr in await db_reaction_roles.get_group_roles(interaction.guild_id, gid):
                other = guild.get_role(gr["role_id"])
                if other and other.id != chosen_id and other.id in user_role_ids:
                    roles_to_remove.add(other)

        # 3. Nur Rollen anfassen, die Nexus auch verwalten darf — sonst scheitert der ganze Batch
        skipped = [r for r in roles_to_add | roles_to_remove if not can_manage_role(guild, r)]
        if skipped:
            log.warning(
                "[RR] Dropdown auf %s: %d Rolle(n) nicht verwaltbar: %s",
                guild.id, len(skipped), [r.id for r in skipped],
            )
            roles_to_add -= set(skipped)
            roles_to_remove -= set(skipped)

        try:
            if roles_to_remove:
                await member.remove_roles(*roles_to_remove, reason="Nexus Dropdown Multi-Select")
            if roles_to_add:
                await member.add_roles(*roles_to_add, reason="Nexus Dropdown Multi-Select")
        except discord.HTTPException as e:
            log.warning("[RR] Dropdown-Rollenänderung auf %s fehlgeschlagen: %s", interaction.guild_id, e)
            await interaction.followup.send(
                error_msg(lang.get("rr_no_permission", "I don't have permission to manage roles.")), ephemeral=True
            )
            return

        if skipped:
            await interaction.followup.send(
                with_emoji(NexusEmojis.WARNING, lang.get(
                    "rr_roles_partially_updated",
                    "Your roles were updated, but I couldn't change: {roles}. Please let a server admin know.",
                ).format(roles=", ".join(r.mention for r in skipped))),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            lang.get("rr_roles_updated", "{nexus_checkmark} Your roles have been updated!").format(
                nexus_checkmark=NexusEmojis.CHECKMARK
            ),
            ephemeral=True,
        )

async def setup(bot):
    await bot.add_cog(ReactionRoles(bot))