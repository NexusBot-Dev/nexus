import logging
import discord
from discord import app_commands
from discord.ext import commands, tasks
from database import (db_settings, db_ticket_categories, db_ticket_forms, db_ticket_panels, db_tickets, db_support,
                      db_ticket_settings)
from cogs.utils import get_lang, module_required, get_member_safe
from emojis import NexusEmojis
from systems.ticket_panel import PANEL_SELECT_ID, PanelError, is_ticket_panel, reset_panel_select
from systems.ui import error_msg, report_interaction_error, with_emoji
from systems.ticket_adopt import _adopt_panel, _panel_error_text, _panel_label, AdoptPanelSelectView
from systems.ticket_settings_ui import _duration, _ticket_settings_embed, TicketPanelModal, TicketSettingsView
from systems.ticket_category_ui import (_category_edit_view, _category_limit_reached, _category_overview,
                                        AddCategoryModal)
from systems.ticket_close import (_build_confirm_decline_view, _finalize_close, _is_support_for_category,
                                  _reject_stale_decision, _remove_buttons, _set_ticket_write_access, _ticket_matches,
                                  DeclineReasonModal, ForceCloseReasonModal)
from systems.ticket_open import _drop_if_channel_gone, _send_cooldown_notice, TicketProblemModal

log = logging.getLogger(__name__)

# ─── Cog ─────────────────────────────────────────────────────────────────────

class Tickets(commands.Cog):
    # Verwaltung (Server verwalten). /force_close bleibt eigenständig, weil Standardrechte immer für die
    # ganze Gruppe gelten und das Support-Team oft keine Verwaltungsrechte hat.
    ticket = app_commands.Group(
        name="ticket", description=app_commands.locale_str("cmd_ticket_desc"),
        default_permissions=discord.Permissions(manage_guild=True), guild_only=True,
    )

    def __init__(self, bot):
        self.bot = bot
        self.check_overdue_closures.start()
        self.check_due_deletions.start()

        # Kontextmenü (Rechtsklick auf Nachricht → Apps): altes Panel übernehmen.
        # Kontextmenüs lassen sich nicht per Decorator in einem Cog definieren, daher hier.
        self.panel_menu = app_commands.ContextMenu(name="Use as ticket panel", callback=self.use_as_ticket_panel)
        self.bot.tree.add_command(self.panel_menu)

    async def cog_unload(self):
        self.check_overdue_closures.cancel()
        self.check_due_deletions.cancel()
        self.bot.tree.remove_command(self.panel_menu.name, type=self.panel_menu.type)

    # ─── Listener ─────────────────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        ticket = await db_tickets.get_ticket_by_channel(channel.id)
        if ticket is None or ticket["status"] == "closed":
            return
        await db_support.revoke_access(channel.id)
        await db_tickets.delete_ticket_record(ticket["id"])
        log.info("Ticket #%s (%s) auf %s: Channel manuell gelöscht, Eintrag entfernt.",
                 ticket["ticket_number"], channel.id, channel.guild.name)

    # ─── Timeout: pending_closure ohne Reaktion automatisch schließen ─────────
    @tasks.loop(minutes=15)
    async def check_overdue_closures(self):
        try:
            overdue = await db_tickets.get_overdue_pending_closures()
            for ticket in overdue:
                guild = self.bot.get_guild(ticket["guild_id"])
                if guild is None:
                    await db_tickets.close_ticket(ticket["id"], "auto_timeout")
                    continue

                lang = await get_lang(guild.id)
                try:
                    await _finalize_close(self.bot, guild, ticket, lang, closed_by_type="auto_timeout")
                except Exception:
                    log.exception("Fehler beim Auto-Timeout-Close für Ticket %s auf %s.", ticket["id"], guild.name)
        except Exception:
            log.exception("Fehler im check_overdue_closures-Loop.")

    @check_overdue_closures.before_loop
    async def before_check_overdue_closures(self):
        await self.bot.wait_until_ready()

    # ─── Löschung: geschlossene Ticket-Channels nach Ablauf der Frist aufräumen ──
    @tasks.loop(minutes=15)
    async def check_due_deletions(self):
        try:
            due = await db_tickets.get_due_for_deletion()
            for ticket in due:
                guild = self.bot.get_guild(ticket["guild_id"])
                if guild is None:
                    await db_support.revoke_access(ticket["channel_id"])
                    await db_tickets.delete_ticket_record(ticket["id"])
                    continue

                channel = guild.get_channel(ticket["channel_id"])
                if channel is not None:
                    try:
                        await channel.delete(reason="Nexus Ticketsystem — Frist nach Schließung abgelaufen")
                    except discord.HTTPException as e:
                        log.exception("Konnte Ticket-Channel %s nicht löschen: %s", ticket["channel_id"], e)
                        continue  # Zeile bleibt stehen, nächster Loop-Durchlauf versucht es erneut

                await db_support.revoke_access(ticket["channel_id"])
                await db_tickets.delete_ticket_record(ticket["id"])
                log.info("Ticket #%s (%s) auf %s nach Ablauf der Frist gelöscht.", ticket["ticket_number"], ticket["channel_id"], guild.name)
        except Exception:
            log.exception("Fehler im check_due_deletions-Loop.")

    @check_due_deletions.before_loop
    async def before_check_due_deletions(self):
        await self.bot.wait_until_ready()

    @ticket.command(name="category-add", description=app_commands.locale_str("cmd_add_category_desc"))
    @module_required("tickets")
    async def category_add(self, interaction: discord.Interaction):
        lang = await get_lang(interaction.guild_id)

        # Früh prüfen, damit niemand umsonst das Fenster ausfüllt — beim Absenden wird erneut geprüft
        if await _category_limit_reached(interaction, lang):
            return

        panels = await db_ticket_panels.get_panels(interaction.guild_id)
        await interaction.response.send_modal(AddCategoryModal(lang, self, panels))

    @ticket.command(name="category-edit", description=app_commands.locale_str("cmd_edit_category_desc"))
    @module_required("tickets")
    @app_commands.describe(category=app_commands.locale_str("cmd_edit_category_param_desc"))
    async def category_edit(self, interaction: discord.Interaction, category: int):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)

        category_data = await db_ticket_categories.get_category(category, interaction.guild_id)
        if category_data is None:
            await interaction.followup.send(
                error_msg(lang.get("ticket_category_not_found", "This category was not found.")),
                ephemeral=True,
            )
            return

        view = await _category_edit_view(category, interaction.guild_id, lang)
        await interaction.followup.send(
            embed=await _category_overview(category_data, interaction.guild_id, lang),
            view=view,
            ephemeral=True,
        )
        view.bind(interaction)

    @category_edit.autocomplete("category")
    async def category_edit_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
        categories = await db_ticket_categories.get_categories(interaction.guild_id)
        return [
            app_commands.Choice(name=cat["name"], value=cat["id"])
            for cat in categories
            if current.lower() in cat["name"].lower()
        ][:25]

    @ticket.command(name="panel", description=app_commands.locale_str("cmd_ticket_panel_desc"))
    @module_required("tickets")
    @app_commands.describe(
        panel=app_commands.locale_str("cmd_ticket_panel_panel_desc"),
        channel=app_commands.locale_str("cmd_ticket_panel_channel_desc"),
    )
    async def panel(self, interaction: discord.Interaction, panel: int | None = None,
                    channel: discord.TextChannel | None = None):
        """Ein vorhandenes Panel posten oder bearbeiten. Weitere Panels werden im Dashboard angelegt;
        nur das erste entsteht auch hier, damit Server ohne Dashboard weiter ein Panel posten können."""
        lang = await get_lang(interaction.guild_id)

        async def fail(key: str, fallback: str):
            await interaction.response.send_message(error_msg(lang.get(key, fallback)), ephemeral=True)

        if not await db_ticket_categories.get_categories(interaction.guild_id):
            await fail("ticket_panel_no_categories",
                       "No ticket category exists yet. Create one first with `/ticket category-add`.")
            return

        panels = await db_ticket_panels.get_panels(interaction.guild_id)
        if panel is not None:
            target = next((p for p in panels if p["id"] == panel), None)
            if target is None:
                await fail("ticket_panel_not_found", "This ticket panel no longer exists.")
                return
        elif len(panels) > 1:
            await fail("ticket_panel_choose", "This server has several panels — please choose one.")
            return
        else:
            target = panels[0] if panels else None

        if target is not None and not target["category_ids"]:
            await interaction.response.send_message(_panel_error_text(PanelError("no_categories"), lang), ephemeral=True)
            return
        if channel is None and (target is None or not target["message_id"]):
            await fail("ticket_panel_need_channel", "There is no panel yet — please choose a channel.")
            return

        await interaction.response.send_modal(TicketPanelModal(
            lang, channel, target["id"] if target else None,
            target["title"] if target else None, target["description"] if target else None,
        ))

    @panel.autocomplete("panel")
    async def panel_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
        panels = await db_ticket_panels.get_panels(interaction.guild_id)
        return [
            app_commands.Choice(name=_panel_label(p, interaction.guild), value=p["id"])
            for p in panels
            if current.lower() in p["name"].lower()
        ][:25]

    @ticket.command(name="settings", description=app_commands.locale_str("cmd_ticket_settings_desc"))
    @module_required("tickets")
    async def settings(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang     = await get_lang(interaction.guild_id)
        settings = await db_ticket_settings.get_ticket_settings(interaction.guild_id)
        color    = await db_settings.get_color(interaction.guild_id)

        view = TicketSettingsView(lang, settings)
        await interaction.followup.send(
            embed=_ticket_settings_embed(settings, lang, color), view=view, ephemeral=True,
        )
        view.bind(interaction)

    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    @module_required("tickets")
    async def use_as_ticket_panel(self, interaction: discord.Interaction, message: discord.Message):
        """Gepostete Nexus-Panel-Nachricht übernehmen. Bei mehreren Panels erst das Ziel wählen,
        vor dem Löschen einer anderen Panel-Nachricht immer nachfragen."""
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        if message.guild is None or message.guild.id != interaction.guild_id or not is_ticket_panel(message, interaction.guild.me.id):
            await interaction.edit_original_response(content=_panel_error_text(PanelError("not_a_panel"), lang))
            return

        panels = await db_ticket_panels.get_panels(interaction.guild_id)
        if len(panels) > 1:
            view = AdoptPanelSelectView(lang, message, panels, interaction.guild)
            await interaction.edit_original_response(
                content=lang.get("ticket_panel_import_choose", "Which panel should this message be used for?"),
                view=view,
            )
            view.bind(interaction)
            return
        await _adopt_panel(interaction, lang, message, panels[0] if panels else None)

    @app_commands.command(name="force_close", description=app_commands.locale_str("cmd_force_close_desc"))
    @app_commands.default_permissions(moderate_members=True)
    @module_required("tickets")
    async def force_close(self, interaction: discord.Interaction):
        lang = await get_lang(interaction.guild_id)

        ticket = await db_tickets.get_ticket_by_channel(interaction.channel_id)
        if ticket is None:
            await interaction.response.send_message(
                error_msg(lang.get("ticket_not_a_ticket_channel", "This is not a ticket channel.")), ephemeral=True
            )
            return
        if ticket["status"] == "closed":
            await interaction.response.send_message(
                error_msg(lang.get("ticket_already_closed", "This ticket is already closed.")), ephemeral=True
            )
            return
        # default_permissions lässt sich pro Server umstellen — Support-Rolle trotzdem selbst prüfen
        if not await _is_support_for_category(interaction.user, ticket["category_id"]):
            await interaction.response.send_message(
                lang.get("no_permission", "You don't have permission to use this command."), ephemeral=True
            )
            return

        await interaction.response.send_modal(ForceCloseReasonModal(ticket, lang))

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("nexus_ticket_"):
            return

        lang = await get_lang(interaction.guild_id)
        try:
            await self._handle_ticket_component(interaction, custom_id, lang)
        except Exception as e:
            await report_interaction_error(interaction, e, lang, where=f"Tickets/{custom_id}")

    async def _open_ticket_from_panel(self, interaction: discord.Interaction, category_id: int, lang: dict):
        """Panel-Button oder -Dropdown: Prüfungen, dann das Modal für die Problembeschreibung."""
        # Alte Panels dürfen bei deaktiviertem Modul keine neuen Tickets mehr öffnen.
        # Schließen bestehender Tickets bleibt bewusst möglich.
        guild_settings = await db_settings.get_guild(interaction.guild_id)
        if not (guild_settings and guild_settings.get("modules", {}).get("tickets", False)):
            await interaction.response.send_message(
                error_msg(lang.get("ticket_module_disabled", "The ticket system is currently disabled on this server.")),
                ephemeral=True,
            )
            return

        category_data = await db_ticket_categories.get_category(category_id, interaction.guild_id)
        if category_data is None:
            await interaction.response.send_message(
                error_msg(lang.get("ticket_category_not_found", "This category was not found.")), ephemeral=True
            )
            return

        existing = await db_tickets.get_open_ticket(interaction.guild_id, interaction.user.id, category_id)
        existing = await _drop_if_channel_gone(interaction.guild, existing)
        if existing is not None:
            await interaction.response.send_message(
                error_msg(lang.get(
                    "ticket_already_open",
                    "You already have an open ticket in this category: <#{channel_id}>",
                ).format(channel_id=existing["channel_id"])),
                ephemeral=True,
            )
            return

        if await _send_cooldown_notice(interaction, lang, followup=False):
            return

        form = await db_ticket_forms.get_form(category_data["form_id"], interaction.guild_id) if category_data.get("form_id") else None
        await interaction.response.send_modal(TicketProblemModal(category_id, category_data["name"], lang, form))

    async def _handle_ticket_component(self, interaction: discord.Interaction, custom_id: str, lang: dict):
        # ── Panel-Button: neues Ticket öffnen ──
        if custom_id.startswith("nexus_ticket_open_"):
            await self._open_ticket_from_panel(interaction, int(custom_id.removeprefix("nexus_ticket_open_")), lang)
            return

        # ── Panel-Dropdown: gleicher Ablauf, die Kategorie steckt im gewählten Wert ──
        if custom_id == PANEL_SELECT_ID:
            values = (interaction.data or {}).get("values") or []
            if not values or not str(values[0]).isdigit():
                return
            await self._open_ticket_from_panel(interaction, int(values[0]), lang)
            # Erst antworten (Modal innerhalb von 3 s), dann die Auswahl zurücksetzen
            if interaction.message is not None:
                await reset_panel_select(interaction.message)
            return

        # ── Support klickt "Ticket schließen" (Schließ-Anfrage stellen) ──
        if custom_id.startswith("nexus_ticket_close_request_"):
            ticket_id = int(custom_id.removeprefix("nexus_ticket_close_request_"))
            ticket    = await db_tickets.get_ticket(ticket_id)

            if not _ticket_matches(ticket, interaction) or ticket["status"] != "open":
                await interaction.response.send_message(
                    error_msg(lang.get("ticket_close_request_invalid", "This ticket cannot be closed right now.")),
                    ephemeral=True,
                )
                return

            is_support = await _is_support_for_category(interaction.user, ticket["category_id"])
            if not is_support:
                await interaction.response.send_message(
                    lang.get("no_permission", "You don't have permission to use this command."), ephemeral=True
                )
                return

            if not await db_tickets.request_closure(ticket_id):
                # Ein anderes Teammitglied war schneller
                await interaction.response.send_message(
                    error_msg(lang.get("ticket_close_request_invalid", "This ticket cannot be closed right now.")),
                    ephemeral=True,
                )
                return

            member = await get_member_safe(interaction.guild, ticket["user_id"])
            if member is not None:
                await _set_ticket_write_access(interaction.channel, member, False)

            ticket_settings = await db_ticket_settings.get_ticket_settings(interaction.guild_id)
            description = lang.get(
                "ticket_pending_closure_desc",
                "<@{user_id}>, is your issue resolved? Please confirm or decline.",
            ).format(user_id=ticket["user_id"])
            description += "\n\n" + lang.get(
                "ticket_pending_closure_auto",
                "Without a response, this ticket closes automatically after **{duration}**.",
            ).format(duration=_duration(ticket_settings["closure_timeout_hours"], lang))

            embed = discord.Embed(
                title=with_emoji(NexusEmojis.LOCKED, lang.get("ticket_pending_closure_title", "Ticket is being closed")),
                description=description,
                color=discord.Color.orange(),
            )
            await interaction.response.send_message(embed=embed, view=_build_confirm_decline_view(ticket_id, lang))
            return

        # ── User bestätigt die Schließung ──
        if custom_id.startswith("nexus_ticket_confirm_"):
            ticket_id = int(custom_id.removeprefix("nexus_ticket_confirm_"))
            ticket    = await db_tickets.get_ticket(ticket_id)

            if not _ticket_matches(ticket, interaction) or ticket["status"] != "pending_closure":
                await _reject_stale_decision(interaction, ticket, lang, declining=False)
                return
            if interaction.user.id != ticket["user_id"]:
                await interaction.response.send_message(
                    error_msg(lang.get("ticket_only_creator", "Only the creator of this ticket can confirm this.")),
                    ephemeral=True,
                )
                return

            await interaction.response.defer()
            await _remove_buttons(interaction.message)
            if not await _finalize_close(self.bot, interaction.guild, ticket, lang, closed_by_type="user_confirmed"):
                await interaction.followup.send(
                    error_msg(lang.get("ticket_already_closed", "This ticket is already closed.")), ephemeral=True
                )
            return

        # ── User lehnt die Schließung ab ──
        if custom_id.startswith("nexus_ticket_decline_"):
            ticket_id = int(custom_id.removeprefix("nexus_ticket_decline_"))
            ticket    = await db_tickets.get_ticket(ticket_id)

            if not _ticket_matches(ticket, interaction) or ticket["status"] != "pending_closure":
                await _reject_stale_decision(interaction, ticket, lang, declining=True)
                return
            if interaction.user.id != ticket["user_id"]:
                await interaction.response.send_message(
                    error_msg(lang.get("ticket_only_creator", "Only the creator of this ticket can confirm this.")),
                    ephemeral=True,
                )
                return

            await interaction.response.send_modal(DeclineReasonModal(ticket, lang))
            return

async def setup(bot):
    await bot.add_cog(Tickets(bot))
