"""/ticket category-add und /ticket category-edit: Modals, Rollen-Auswahl, Übersicht, Löschen.

Aus cogs/tickets.py ausgelagert, Code unverändert.
"""

import logging
import discord
from database import db_settings, db_ticket_categories, db_ticket_forms, db_ticket_panels, db_tickets, db_limits
from systems.premium import is_premium
from config import DASHBOARD_URL, NEXUS_COLOR
from emojis import NexusEmojis
from systems.hierarchy import can_apply_overwrites, can_set_ticket_roles, format_issue
from systems.ticket_panel import move_category, refresh_panel
from systems.ui import NexusView, NexusModal, error_msg, send_ephemeral, with_emoji
from systems.premium_ui import send_upsell
from systems.limit_locks import ticket_category_lock

log = logging.getLogger(__name__)


def _assignable_roles(roles) -> list[discord.Role]:
    """Rollen, die als Ticket-Zugriff gespeichert werden dürfen. @everyone würde das
    view_channel=False im Ticket überschreiben und alle Tickets öffentlich machen,
    Bot-/Integrationsrollen ergeben keinen Sinn — gleicher Filter wie im Dashboard."""
    return [role for role in roles if not role.is_default() and not role.managed]

async def _roles_check(interaction: discord.Interaction, category: dict | None, role_ids: list[int], lang: dict) -> bool:
    """Darf der User die Rollen so setzen (systems/hierarchy.can_set_ticket_roles)? Sonst Hinweis, False.
    Unverändert übernehmen geht immer."""
    current = await db_ticket_categories.get_category_roles(category["id"]) if category else []
    if set(role_ids) == set(current):
        return True
    discord_category = interaction.guild.get_channel(category["category_channel_id"]) if category else None
    if check := can_set_ticket_roles(interaction.guild, interaction.user, discord_category):
        return True
    await send_ephemeral(interaction, format_issue(check, lang))
    return False

def _category_gone_text(lang: dict) -> str:
    return error_msg(lang.get("ticket_category_not_found", "This category was not found."))

# ─── /ticket category-add — Schritt 1: Modal für Name (und Panel) ────────────

async def _category_limit_reached(interaction: discord.Interaction, lang: dict) -> bool:
    """True, wenn der Server keine weitere Ticket-Kategorie anlegen darf — der Hinweis (Premium-Angebot bzw.
    Meldung) ist dann schon gesendet. Geht vor und nach defer()."""
    guild_id = interaction.guild_id
    current_count = await db_ticket_categories.get_category_count(guild_id)
    premium = await is_premium(guild_id)
    limit = await db_limits.get_limit(guild_id, "ticket_categories", premium)
    if current_count < limit:
        return False
    premium_limit = await db_limits.get_limit(guild_id, "ticket_categories", True)
    if not premium and premium_limit > limit:
        await send_upsell(interaction, lang, "ticket_limit", limit=limit, max=premium_limit)
    else:
        await send_ephemeral(interaction, error_msg(lang.get(
            "ticket_category_limit_reached",
            "Limit of {limit} ticket categories reached.{premium_hint}",
        ).format(limit=limit, premium_hint="")))
    return True


class AddCategoryModal(NexusModal):
    def __init__(self, lang: dict, cog, panels: list[dict] | None = None):
        super().__init__(lang, title=lang.get("ticket_add_category_modal_title", "Create Ticket Category"))
        self.cog  = cog
        self.panel_select: discord.ui.Select | None = None

        self.name_input = discord.ui.TextInput(
            label=lang.get("ticket_add_category_name_label", "Category Name"),
            placeholder=lang.get("ticket_add_category_name_placeholder", "e.g. 🐞 Bug Reports"),
            min_length=1,
            max_length=100,  # Discord-Kategorienamen sind auf 100 Zeichen begrenzt
            required=True,
        )
        self.add_item(self.name_input)

        # Mehrere Panels: gleich mit auswählen, in welchem die Kategorie erscheint.
        # Bei einem Panel kommt sie automatisch dorthin (db_ticket_categories.create_category).
        if panels and len(panels) > 1:
            self.panel_select = discord.ui.Select(
                placeholder=lang.get("ticket_category_panel_placeholder", "Choose a panel …"),
                options=[discord.SelectOption(label=p["name"][:100], value=str(p["id"])) for p in panels[:25]],
                required=True,
            )
            self.add_item(discord.ui.Label(
                text=lang.get("ticket_category_panel_label", "Panel"),
                description=lang.get("ticket_category_panel_desc", "The panel in which this category appears."),
                component=self.panel_select,
            ))

    async def _chosen_panel_id(self, guild_id: int) -> int | None:
        """Gewähltes Panel, sofern es (noch) auf diesem Server existiert."""
        if self.panel_select is None or not self.panel_select.values:
            return None
        value = self.panel_select.values[0]
        if not str(value).isdigit():
            return None
        panel = await db_ticket_panels.get_panel(int(value), guild_id)
        return panel["id"] if panel else None

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        name = self.name_input.value.strip()

        # Gesperrt bis zum Speichern und das Limit erneut prüfen: Beim Öffnen des Fensters war noch Platz, inzwischen
        # kann eine Kategorie dazugekommen sein (zweites Fenster, Dashboard) — siehe systems/limit_locks.py
        async with ticket_category_lock(interaction.guild_id):
            if await _category_limit_reached(interaction, self.lang):
                return

            bot_member = interaction.guild.me or await interaction.guild.fetch_member(interaction.client.user.id)

            overwrites = {
                interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                bot_member: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    read_message_history=True,
                    manage_channels=True,
                ),
            }

            # Ohne Admin: vorab prüfen, ob Nexus diese Overwrites überhaupt setzen darf
            check = can_apply_overwrites(interaction.guild, overwrites)
            if not check:
                await interaction.followup.send(format_issue(check, self.lang), ephemeral=True)
                return

            try:
                discord_category = await interaction.guild.create_category(
                    name=name,
                    overwrites=overwrites,
                    reason=f"Nexus Ticketsystem — Kategorie erstellt von {interaction.user}",
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    error_msg(self.lang.get("ticket_no_permission_category", "I don't have permission to manage categories.")),
                    ephemeral=True,
                )
                return

            category_id = await db_ticket_categories.create_category(
                guild_id=interaction.guild_id,
                name=name,
                category_channel_id=discord_category.id,
                panel_id=await self._chosen_panel_id(interaction.guild_id),
            )
        category = await db_ticket_categories.get_category(category_id, interaction.guild_id)
        await refresh_panel(interaction.guild, category["panel_id"] if category else None)

        embed = discord.Embed(
            title=self.lang.get("ticket_category_created_title", "{nexus_checkmark} Category created!").format(
                nexus_checkmark=NexusEmojis.CHECKMARK
            ),
            description=self.lang.get(
                "ticket_category_created_desc",
                "The category **{name}** has been created.\n\nWould you like to grant access to specific roles "
                "for tickets in this category right away?\n\n"
                "*(Can always be set up later via `/ticket category-edit`.)*",
            ).format(name=name),
            color=NEXUS_COLOR,
        )

        view = RoleSetupPromptView(category_id, self.lang)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view.bind(interaction)
        log.info("Ticket-Kategorie '%s' (ID %s) auf %s erstellt von %s.", name, category_id, interaction.guild.name, interaction.user)

# ─── /ticket category-add — Schritt 2: Ja/Nein für Rollen-Zuordnung ──────────

class RoleSetupPromptView(NexusView):
    def __init__(self, category_id: int, lang: dict):
        super().__init__(lang, owner_id=None, require=None, timeout=180)
        self.category_id = category_id
        self.yes_btn.label = lang.get("ticket_roles_prompt_yes", "Yes, select roles")
        self.yes_btn.emoji = NexusEmojis.CHECKMARK
        self.no_btn.label  = lang.get("ticket_roles_prompt_no", "No, done")

    @discord.ui.button(label="Yes, select roles", style=discord.ButtonStyle.success)
    async def yes_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.show(
            interaction,
            RoleSelectView(self.category_id, self.lang),
            content=self.lang.get("ticket_roles_select_prompt", "Select the roles that should get access:"),
            embed=None,
        )

    @discord.ui.button(label="Nein, fertig", style=discord.ButtonStyle.secondary)
    async def no_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(view=None)

# ─── /ticket category-add — Schritt 3 (optional): Rollen-Auswahl ─────────────

class RoleSelectView(NexusView):
    def __init__(self, category_id: int, lang: dict):
        super().__init__(lang, owner_id=None, require=None, timeout=180)
        self.category_id = category_id
        self.select_roles.placeholder = lang.get("ticket_roles_select_placeholder", "Select roles...")

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Select roles...",
        min_values=0,
        max_values=25,
    )
    async def select_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        await interaction.response.defer()
        roles    = _assignable_roles(select.values)
        role_ids = [role.id for role in roles]
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if not await _roles_check(interaction, category, role_ids, self.lang):
            return
        await db_ticket_categories.set_category_roles(self.category_id, role_ids)

        if role_ids:
            mentions = ", ".join(role.mention for role in roles)
            content = self.lang.get(
                "ticket_roles_saved", "{nexus_checkmark} These roles now have access: {roles}"
            ).format(nexus_checkmark=NexusEmojis.CHECKMARK, roles=mentions)
        else:
            content = self.lang.get(
                "ticket_roles_saved_none",
                "{nexus_checkmark} No roles selected — only server admins automatically see all tickets.",
            ).format(nexus_checkmark=NexusEmojis.CHECKMARK)

        self.stop()
        await interaction.edit_original_response(content=content, view=None)
        log.info("Rollen für Ticket-Kategorie %s aktualisiert: %s", self.category_id, role_ids)

# ─── /ticket category-edit — Übersichts-Embed + Hauptmenü ────────────────────

def _category_overview_embed(category: dict, role_ids: list[int], lang: dict, color: int,
                             form_name: str | None = None, panel_text: str | None = None) -> discord.Embed:
    """panel_text: Anzeige des Panels; None blendet das Feld aus (Server mit höchstens einem Panel)."""
    embed = discord.Embed(
        title=lang.get("ticket_edit_category_title", "{setting} Edit category: {name}").format(setting=NexusEmojis.Modules.SETTINGS, name=category["name"]),
        color=color,
    )
    if role_ids:
        roles_display = "\n".join(f"<@&{role_id}>" for role_id in role_ids)
    else:
        roles_display = lang.get("ticket_edit_no_roles", "*None — only server admins automatically see all tickets.*")
    embed.add_field(
        name=lang.get("ticket_edit_roles_field", "🎭 Authorized Roles"),
        value=roles_display,
        inline=False,
    )
    if panel_text is not None:
        embed.add_field(name=lang.get("ticket_edit_panel_field", "🧩 Panel"), value=panel_text, inline=False)
    form_display = f"**{form_name}**" if form_name else lang.get("ticket_edit_form_default", "*Default question*")
    embed.add_field(
        name=lang.get("ticket_edit_form_field", "📝 Form"),
        value=form_display + "\n" + lang.get(
            "ticket_edit_form_hint", "Forms are created and assigned in the [dashboard]({url})."
        ).format(url=DASHBOARD_URL),
        inline=False,
    )
    embed.set_footer(text=f"Nexus • Ticket-Kategorie #{category['id']}")
    return embed


def _panel_text(category: dict, panels: list[dict], lang: dict) -> str | None:
    """Panel der Kategorie für die Übersicht; None bei höchstens einem Panel (dann gehören alle dazu)."""
    if len(panels) < 2:
        return None
    panel = next((p for p in panels if p["id"] == category.get("panel_id")), None)
    if panel is None:
        return lang.get("ticket_edit_no_panel", "*No panel — this category doesn't appear anywhere.*")
    return f"**{panel['name']}**"

async def _category_overview(category: dict, guild_id: int, lang: dict) -> discord.Embed:
    """Übersicht für /ticket category-edit: Rollen, Panel und Formular frisch aus der DB."""
    role_ids = await db_ticket_categories.get_category_roles(category["id"])
    form = await db_ticket_forms.get_form(category["form_id"], guild_id) if category.get("form_id") else None
    panels = await db_ticket_panels.get_panels(guild_id)
    color = await db_settings.get_color(guild_id)
    return _category_overview_embed(category, role_ids, lang, color, form["name"] if form else None,
                                    _panel_text(category, panels, lang))

async def _category_edit_view(category_id: int, guild_id: int, lang: dict) -> "CategoryEditView":
    """Hub für /ticket category-edit; „Panel ändern“ nur, wenn es mehr als ein Panel gibt."""
    return CategoryEditView(category_id, lang, multi_panel=await db_ticket_panels.count_panels(guild_id) > 1)

class CategoryEditView(NexusView):
    """
    Wiederverwendete Hub-View: Rename und Edit Roles reichen SICH SELBST (self) als
    parent_view weiter und kommen über _update_view() wieder hierher zurück, statt eine
    neue Instanz zu erzeugen. Ihre eigene Timeout-Uhr läuft deshalb schon seit dem
    allerersten Anzeigen, auch während Kind-Views sichtbar sind.

    Deshalb bewusst KEIN NexusView-Standard-Timeout hier: Würde er feuern, während
    z.B. EditRoleSelectView gerade angezeigt wird, würde er diese mit einer
    deaktivierten CategoryEditView überschreiben. on_timeout bleibt daher inert,
    genau wie das ursprüngliche discord.ui.View-Verhalten (Buttons bleiben nach
    Ablauf zwar technisch klickbar, das ist aber unverändert zum Vorher-Zustand).
    """
    def __init__(self, category_id: int, lang: dict, *, multi_panel: bool = False):
        super().__init__(lang, owner_id=None, require=None, timeout=180)
        self.category_id = category_id
        self.panel_btn.label        = lang.get("ticket_edit_btn_panel", "Change panel")
        self.panel_btn.emoji        = "🧩"
        if not multi_panel:
            self.remove_item(self.panel_btn)
        self.rename_btn.label       = lang.get("ticket_edit_btn_rename", "Rename")
        self.rename_btn.emoji       = "✏️"
        self.roles_btn.label        = lang.get("ticket_edit_btn_roles", "Edit Roles")
        self.roles_btn.emoji        = "🎭"
        self.delete_btn.label       = lang.get("ticket_edit_btn_delete", "Delete")
        self.delete_btn.emoji       = "🗑️"

    async def on_timeout(self) -> None:
        pass

    async def _update_view(self, interaction: discord.Interaction):
        """Lädt Kategorie + Rollen frisch aus der DB und aktualisiert das Embed —
        wird nach jeder Änderung aufgerufen, damit die View offen bleiben kann
        und der Admin mehrere Dinge in einem Zug bearbeiten kann."""
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            self.stop()
            await interaction.edit_original_response(content=_category_gone_text(self.lang), embed=None, view=None)
            return
        await interaction.edit_original_response(
            content=None,   # Hinweistext eines Unterschritts (Rollen, Panel) entfernen
            embed=await _category_overview(category, interaction.guild_id, self.lang),
            view=self,
        )

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.secondary)
    async def rename_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            await interaction.response.send_message(_category_gone_text(self.lang), ephemeral=True)
            return
        await interaction.response.send_modal(RenameCategoryModal(self.category_id, category["name"], self.lang, self))

    @discord.ui.button(label="Edit Roles", style=discord.ButtonStyle.secondary)
    async def roles_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        current_role_ids = await db_ticket_categories.get_category_roles(self.category_id)
        await interaction.edit_original_response(
            content=self.lang.get("ticket_roles_select_prompt", "Select the roles that should get access:"),
            embed=None,
            view=EditRoleSelectView(self.category_id, self.lang, self, current_role_ids),
        )

    @discord.ui.button(label="Change panel", style=discord.ButtonStyle.secondary)
    async def panel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            self.stop()
            await interaction.edit_original_response(content=_category_gone_text(self.lang), embed=None, view=None)
            return
        panels = await db_ticket_panels.get_panels(interaction.guild_id)
        await interaction.edit_original_response(
            content=self.lang.get("ticket_panel_select_prompt", "Choose the panel in which this category appears:"),
            embed=None,
            view=EditPanelSelectView(self.category_id, self.lang, self, panels, category.get("panel_id")),
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        has_open = await db_tickets.has_open_tickets_for_category(self.category_id)
        if has_open:
            await interaction.followup.send(
                error_msg(self.lang.get(
                    "ticket_delete_blocked",
                    "This category cannot be deleted while open tickets still exist. "
                    "Please close all tickets in this category first.",
                )),
                ephemeral=True,
            )
            return

        await interaction.edit_original_response(
            content=with_emoji(NexusEmojis.WARNING, self.lang.get(
                "ticket_delete_confirm_prompt",
                "**Are you sure?** The Discord category and its configuration will be permanently deleted.",
            )),
            embed=None,
            view=DeleteCategoryConfirmView(self.category_id, self.lang),
        )

class RenameCategoryModal(NexusModal):
    def __init__(self, category_id: int, current_name: str, lang: dict, parent_view: CategoryEditView):
        super().__init__(lang, title=lang.get("ticket_rename_modal_title", "Rename Category"))
        self.category_id = category_id
        self.parent_view  = parent_view

        self.name_input = discord.ui.TextInput(
            label=lang.get("ticket_add_category_name_label", "Category Name"),
            default=current_name,
            min_length=1,
            max_length=100,
            required=True,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        new_name = self.name_input.value.strip()

        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            await interaction.followup.send(_category_gone_text(self.lang), ephemeral=True)
            return
        discord_category = interaction.guild.get_channel(category["category_channel_id"])

        if discord_category is None:
            await interaction.followup.send(
                error_msg(self.lang.get(
                    "ticket_rename_channel_missing",
                    "The linked Discord category was not found (manually deleted?). "
                    "Rename aborted — please delete and recreate the category instead.",
                )),
                ephemeral=True,
            )
            return

        try:
            await discord_category.edit(name=new_name, reason=f"Nexus Ticketsystem — umbenannt von {interaction.user}")
        except discord.Forbidden:
            await interaction.followup.send(
                error_msg(self.lang.get("ticket_no_permission_category", "I don't have permission to manage categories.")),
                ephemeral=True,
            )
            return

        await db_ticket_categories.rename_category(self.category_id, interaction.guild_id, new_name)
        await refresh_panel(interaction.guild, category.get("panel_id"))
        await self.parent_view._update_view(interaction)

class EditRoleSelectView(NexusView):
    def __init__(self, category_id: int, lang: dict, parent_view: CategoryEditView, current_role_ids: list[int]):
        super().__init__(lang, owner_id=None, require=None, timeout=180)
        self.category_id = category_id
        self.parent_view  = parent_view
        self.select_roles.placeholder = lang.get("ticket_roles_select_placeholder", "Select roles...")
        self.select_roles.default_values = [
            discord.SelectDefaultValue(id=role_id, type=discord.SelectDefaultValueType.role)
            for role_id in current_role_ids
        ]

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Select roles...",
        min_values=0,
        max_values=25,
    )
    async def select_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        await interaction.response.defer()
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            self.stop()
            await interaction.edit_original_response(content=_category_gone_text(self.lang), embed=None, view=None)
            return
        role_ids = [role.id for role in _assignable_roles(select.values)]
        if not await _roles_check(interaction, category, role_ids, self.lang):
            return
        await db_ticket_categories.set_category_roles(self.category_id, role_ids)
        self.stop()  # sonst überschreibt unser eigener Timeout später den zurückgekehrten Hub
        await self.parent_view._update_view(interaction)
        log.info("Rollen für Ticket-Kategorie %s aktualisiert: %s", self.category_id, role_ids)

class EditPanelSelectView(NexusView):
    """Kategorie in ein anderes Panel verschieben; beide Panels werden aktualisiert."""
    def __init__(self, category_id: int, lang: dict, parent_view: CategoryEditView, panels: list[dict],
                 current_panel_id: int | None):
        super().__init__(lang, owner_id=None, require=None, timeout=180)
        self.category_id = category_id
        self.parent_view = parent_view
        self.select_panel.placeholder = lang.get("ticket_category_panel_placeholder", "Choose a panel …")
        self.select_panel.options = [
            discord.SelectOption(label=p["name"][:100], value=str(p["id"]), default=p["id"] == current_panel_id)
            for p in panels[:25]
        ]

    @discord.ui.select(placeholder="Choose a panel …", min_values=1, max_values=1,
                       options=[discord.SelectOption(label="-")])
    async def select_panel(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        panel = await db_ticket_panels.get_panel(int(select.values[0]), interaction.guild_id)
        if panel is None:
            await interaction.followup.send(
                error_msg(self.lang.get("ticket_panel_not_found", "This ticket panel no longer exists.")),
                ephemeral=True,
            )
            return
        self.stop()
        if not await move_category(interaction.guild, self.category_id, panel["id"]):
            await interaction.edit_original_response(content=_category_gone_text(self.lang), embed=None, view=None)
            return
        await self.parent_view._update_view(interaction)
        log.info("Ticket-Kategorie %s ins Panel %s verschoben.", self.category_id, panel["id"])

class DeleteCategoryConfirmView(NexusView):
    def __init__(self, category_id: int, lang: dict):
        super().__init__(lang, owner_id=None, require=None, timeout=60)
        self.category_id = category_id
        self.confirm_btn.label = lang.get("ticket_delete_confirm_btn", "Yes, delete permanently")
        self.confirm_btn.emoji = NexusEmojis.WARNING
        self.cancel_btn.label  = lang.get("rr_btn_cancel", "Abort")

    @discord.ui.button(style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()

        has_open = await db_tickets.has_open_tickets_for_category(self.category_id)
        if has_open:
            self.stop()
            await interaction.edit_original_response(
                content=error_msg(self.lang.get(
                    "ticket_delete_blocked",
                    "This category cannot be deleted while open tickets still exist. "
                    "Please close all tickets in this category first.",
                )),
                embed=None,
                view=None,
            )
            return

        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            # Inzwischen woanders gelöscht (z.B. Dashboard) — nicht fälschlich "gelöscht" melden
            self.stop()
            await interaction.edit_original_response(content=_category_gone_text(self.lang), embed=None, view=None)
            return
        discord_category = interaction.guild.get_channel(category["category_channel_id"])

        if discord_category is not None:
            try:
                await discord_category.delete(reason=f"Nexus Ticketsystem — gelöscht von {interaction.user}")
            except discord.Forbidden:
                await interaction.followup.send(
                    error_msg(self.lang.get("ticket_no_permission_category", "I don't have permission to manage categories.")),
                    ephemeral=True,
                )
                return

        try:
            await db_ticket_categories.delete_category(self.category_id, interaction.guild_id)
        except Exception as e:
            log.exception("DB-Löschung der Kategorie %s auf %s fehlgeschlagen, obwohl die Discord-Kategorie schon gelöscht war: %s", self.category_id, interaction.guild.name, e)
            await interaction.followup.send(
                with_emoji(NexusEmojis.WARNING, self.lang.get(
                    "ticket_delete_db_orphaned",
                    "The Discord category was deleted, but an internal database error occurred. "
                    "Please contact bot support so the configuration can be cleaned up.",
                )),
                ephemeral=True,
            )
            return

        await refresh_panel(interaction.guild, category.get("panel_id"))

        self.stop()
        await interaction.edit_original_response(
            content=self.lang.get("ticket_delete_success", "{nexus_checkmark} Category has been deleted.").format(
                nexus_checkmark=NexusEmojis.CHECKMARK
            ),
            embed=None,
            view=None,
        )
        log.info("Ticket-Kategorie %s auf %s gelöscht von %s.", self.category_id, interaction.guild.name, interaction.user)

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        category = await db_ticket_categories.get_category(self.category_id, interaction.guild_id)
        if category is None:
            await interaction.followup.send(_category_gone_text(self.lang), ephemeral=True)
            return
        await self.show(
            interaction,
            await _category_edit_view(self.category_id, interaction.guild_id, self.lang),
            content=None,
            embed=await _category_overview(category, interaction.guild_id, self.lang),
        )
