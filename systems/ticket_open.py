"""Ticket öffnen: Problem-Modal, Channel-Erstellung, Pause zwischen zwei Tickets.

Aus cogs/tickets.py ausgelagert, Code unverändert.
"""

import logging
import math
import re
import time
import discord
from database import db_settings, db_ticket_categories, db_tickets, db_support
from emojis import NexusEmojis
from systems.hierarchy import can_apply_overwrites, format_issue
from systems.ticket_forms import add_form_items, post_files, read_answers, split_by_size
from systems.ui import NexusModal, error_msg, with_emoji
from systems.ticket_close import _build_close_request_view

log = logging.getLogger(__name__)


def _category_slug(name: str) -> str:
    """Wandelt einen Kategorienamen in einen Discord-tauglichen Channel-Namen-Präfix um.
    Discord erlaubt in Channel-Namen praktisch nur Kleinbuchstaben, Zahlen und Bindestriche —
    Emojis und Sonderzeichen werden entfernt statt zu crashen."""
    slug = name.lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)  # Emojis/Sonderzeichen raus
    slug = re.sub(r"[\s_]+", "-", slug)                      # Leerzeichen -> Bindestrich
    slug = re.sub(r"-+", "-", slug).strip("-")                # doppelte Bindestriche glätten
    return slug or "ticket"  # Fallback, falls der Name nur aus Emojis bestand

async def _drop_if_channel_gone(guild: discord.Guild, ticket: dict | None) -> dict | None:
    """Offenes Ticket, dessen Channel nicht mehr existiert: Eintrag entfernen, None zurückgeben."""
    if ticket is None or guild.get_channel(ticket["channel_id"]) is not None:
        return ticket
    await db_support.revoke_access(ticket["channel_id"])
    await db_tickets.delete_ticket_record(ticket["id"])
    log.info("Ticket #%s auf %s: Channel existiert nicht mehr, Eintrag entfernt.", ticket["ticket_number"], guild.name)
    return None

# ─── Ticket-Erstellung — Problem-Modal + Channel-Erstellung ──────────────────

class TicketProblemModal(NexusModal):
    """Fragen beim Öffnen: die Standardfrage oder das Formular der Kategorie (systems/ticket_forms.py).
    Das Formular wird beim Öffnen des Modals gelesen; die Antworten passen also immer zu den gezeigten Fragen."""

    def __init__(self, category_id: int, category_name: str, lang: dict, form: dict | None = None):
        title = form["title"] if form else lang.get("ticket_problem_modal_title", "Create Ticket")
        super().__init__(lang, title=title)
        self.category_id   = category_id
        self.category_name = category_name
        self.form_items = None
        self.description_input = None

        if form and form["fields"]:
            self.form_items = add_form_items(self, form["fields"])
            return
        self.description_input = discord.ui.TextInput(
            label=lang.get("ticket_problem_label", "Describe your issue"),
            style=discord.TextStyle.paragraph,
            placeholder=lang.get("ticket_problem_placeholder", "What can we help you with?"),
            max_length=1000,
            required=True,
        )
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        key = (interaction.guild_id, interaction.user.id, self.category_id)
        if key in _creating_tickets:
            await interaction.followup.send(
                error_msg(self.lang.get("ticket_creation_in_progress", "Your ticket is already being created.")),
                ephemeral=True,
            )
            return
        _creating_tickets.add(key)
        try:
            await self._create_ticket(interaction)
        finally:
            _creating_tickets.discard(key)

    async def _create_ticket(self, interaction: discord.Interaction):
        lang  = self.lang
        guild = interaction.guild

        category_data = await db_ticket_categories.get_category(self.category_id, guild.id)
        if category_data is None:
            await interaction.followup.send(
                error_msg(lang.get("ticket_category_not_found", "This category was not found.")), ephemeral=True
            )
            return

        existing = await db_tickets.get_open_ticket(guild.id, interaction.user.id, self.category_id)
        existing = await _drop_if_channel_gone(interaction.guild, existing)
        if existing is not None:
            await interaction.followup.send(
                error_msg(lang.get(
                    "ticket_already_open",
                    "You already have an open ticket in this category: <#{channel_id}>",
                ).format(channel_id=existing["channel_id"])),
                ephemeral=True,
            )
            return

        # Zwei offene Modals (oder mehrere Kategorien) dürfen die Pause nicht umgehen
        if await _send_cooldown_notice(interaction, lang, followup=True):
            return

        discord_category = guild.get_channel(category_data["category_channel_id"])
        if discord_category is None:
            await interaction.followup.send(
                error_msg(lang.get(
                    "ticket_category_channel_missing",
                    "The Discord category no longer exists. Please inform an admin.",
                )),
                ephemeral=True,
            )
            return

        bot_member = guild.me or await guild.fetch_member(interaction.client.user.id)
        role_ids = await db_ticket_categories.get_category_roles(self.category_id)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            bot_member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                read_message_history=True,
                manage_channels=True,
            ),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                read_message_history=True,
            ),
        }
        for role_id in role_ids:
            role = guild.get_role(role_id)
            # @everyone nie überschreiben — auch nicht für Altdaten aus der DB
            if role and not role.is_default():
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    read_message_history=True,
                )

        # Ohne Admin: gegen die Kategorie prüfen, dort gelten Nexus' effektive Rechte
        check = can_apply_overwrites(discord_category, overwrites)
        if not check:
            log.warning("Ticket-Overwrites auf %s nicht möglich: %s %s", guild.id, check.issue.value, check.missing)
            await interaction.followup.send(format_issue(check, lang), ephemeral=True)
            return

        ticket_number = await db_ticket_categories.get_next_ticket_number(self.category_id)
        channel_name  = f"{_category_slug(self.category_name)}-{ticket_number:04d}"
        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=discord_category,
                overwrites=overwrites,
                reason=f"Nexus Ticketsystem — geöffnet von {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                error_msg(lang.get("ticket_no_permission_channel", "I don't have permission to create the ticket channel.")),
                ephemeral=True,
            )
            return

        try:
            ticket_id = await db_tickets.create_ticket(
                guild_id=guild.id, channel_id=ticket_channel.id, user_id=interaction.user.id,
                category_id=self.category_id, ticket_number=ticket_number,
            )
        except Exception:
            try:
                await ticket_channel.delete(reason="Nexus Ticketsystem — Anlegen fehlgeschlagen")
            except discord.HTTPException:
                pass
            raise
        _mark_ticket_opened(guild.id, interaction.user.id)

        intro_embed = discord.Embed(
            title=lang.get("ticket_created_intro_title", "🎫 Ticket #{number}").format(number=ticket_number),
            description=self.description_input.value if self.description_input is not None else None,
            color=await db_settings.get_color(guild.id),
            timestamp=discord.utils.utcnow(),
        )
        intro_embed.set_author(name=str(interaction.user), icon_url=interaction.user.display_avatar.url)
        intro_embed.set_footer(text=self.category_name)

        attachments: list[discord.Attachment] = []
        if self.form_items is not None:
            answers, uploaded, skipped = read_answers(self.form_items, lang)
            for question, answer in answers:
                intro_embed.add_field(name=question, value=answer, inline=False)
            attachments, too_big = split_by_size(uploaded, guild.filesize_limit)
            skipped += too_big
            if skipped:
                intro_embed.add_field(**_skipped_files_field(skipped, lang), inline=False)

        role_mentions = " ".join(f"<@&{rid}>" for rid in role_ids)
        try:
            await ticket_channel.send(
                content=f"{interaction.user.mention} {role_mentions}".strip(),
                embed=intro_embed,
                view=_build_close_request_view(ticket_id, lang),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True),
            )
        except discord.HTTPException as e:
            # Ticket steht trotzdem — ohne Close-Button bleibt /force_close als Weg zum Schließen
            log.warning("Intro-Nachricht in Ticket-Channel %s nicht gepostet: %s", ticket_channel.id, e)

        await interaction.followup.send(
            lang.get("ticket_created_success", "{nexus_checkmark} Your ticket has been created: {channel}").format(
                nexus_checkmark=NexusEmojis.CHECKMARK, channel=ticket_channel.mention
            ),
            ephemeral=True,
        )
        log.info("Ticket #%s (%s) für %s in Kategorie '%s' auf %s erstellt.",
                  ticket_number, ticket_channel.id, interaction.user, self.category_name, guild.name)

        # Dateien erst danach: Sie können auf einen freien Platz warten (post_files), das Ticket nicht
        failed = await post_files(ticket_channel, attachments, guild.filesize_limit)
        if failed:
            try:
                await ticket_channel.send(embed=discord.Embed(color=intro_embed.color).add_field(
                    **_skipped_files_field(failed, lang), inline=False))
            except discord.HTTPException as e:
                log.warning("Hinweis auf fehlende Dateien in %s nicht gepostet: %s", ticket_channel.id, e)


def _skipped_files_field(names: list[str], lang: dict) -> dict:
    return {
        "name": with_emoji(NexusEmojis.WARNING, lang.get("ticket_form_files_skipped", "Files not attached")),
        "value": ", ".join(names)[:1024],
    }

# (guild_id, user_id, category_id), für die gerade ein Ticket angelegt wird — zwei
# gleichzeitig offene Modals (z.B. Handy + PC) dürfen nicht zwei Tickets erzeugen
_creating_tickets: set[tuple[int, int, int]] = set()

# Pause nach dem Öffnen eines Tickets, pro Mitglied und Server über alle Kategorien: bremst Kanal-Spam und
# viele gleichzeitige Datei-Uploads. Nur im Arbeitsspeicher, nach einem Neustart beginnt sie neu.
TICKET_COOLDOWN_SECONDS = 60
_last_ticket_opened: dict[tuple[int, int], float] = {}


def _cooldown_remaining(guild_id: int, user_id: int) -> int:
    last = _last_ticket_opened.get((guild_id, user_id))
    if last is None:
        return 0
    return max(0, math.ceil(TICKET_COOLDOWN_SECONDS - (time.monotonic() - last)))


def _mark_ticket_opened(guild_id: int, user_id: int) -> None:
    now = time.monotonic()
    for key in [k for k, at in _last_ticket_opened.items() if now - at >= TICKET_COOLDOWN_SECONDS]:
        del _last_ticket_opened[key]
    _last_ticket_opened[(guild_id, user_id)] = now


async def _send_cooldown_notice(interaction: discord.Interaction, lang: dict, *, followup: bool) -> bool:
    """True (und Hinweis gesendet), wenn das Mitglied noch warten muss."""
    remaining = _cooldown_remaining(interaction.guild_id, interaction.user.id)
    if not remaining:
        return False
    message = error_msg(lang.get(
        "ticket_cooldown", "Please wait {seconds} seconds before opening another ticket.").format(seconds=remaining))
    if followup:
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return True
