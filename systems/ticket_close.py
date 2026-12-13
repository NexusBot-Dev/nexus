"""Tickets schließen: Berechtigung, Transcript, zentrale Schließ-Logik, Views und Modals des Schließen-Flows.

Aus cogs/tickets.py ausgelagert, Code unverändert.
"""

import logging
import io
import discord
from database import db_settings, db_ticket_categories, db_tickets, db_ticket_settings
from cogs.utils import get_member_safe
from emojis import NexusEmojis
from systems.hierarchy import can_use_channel
from systems.ui import NexusModal, error_msg, with_emoji
from systems.ticket_settings_ui import _duration

log = logging.getLogger(__name__)


CLOSE_TYPE_FALLBACKS = {
    "user_confirmed": "Confirmed by the user",
    "auto_timeout":   "Closed automatically (no response)",
    "support_forced": "Force-closed by the team",
}

async def _set_ticket_write_access(channel: discord.TextChannel, member: discord.Member, can_send: bool) -> bool:
    """Schreibrechte des Ticket-Erstellers setzen. Scheitert still (mit Log), damit der Ticket-Flow nicht abbricht."""
    try:
        await channel.set_permissions(
            member, view_channel=True, send_messages=can_send,
            reason="Nexus Ticketsystem — Schreibrechte angepasst",
        )
        return True
    except discord.HTTPException as e:
        log.warning("Konnte Ticket-Rechte in %s für %s nicht setzen: %s", channel.id, member.id, e)
        return False

def _ticket_matches(ticket: dict | None, interaction: discord.Interaction) -> bool:
    """Die Ticket-ID kommt aus der custom_id — sicherstellen, dass das Ticket wirklich
    zu diesem Server und diesem Channel gehört, bevor darauf gehandelt wird."""
    return (
        ticket is not None
        and ticket["guild_id"] == interaction.guild_id
        and ticket["channel_id"] == interaction.channel_id
    )

# ─── Support-Berechtigung ─────────────────────────────────────────────────────

async def _is_support_for_category(member: discord.Member, category_id: int) -> bool:
    """Admin ODER Inhaber einer der Kategorie zugeordneten Rolle darf das Ticket
    schließen/force-closen. Bewusst NICHT über default_permissions(manage_guild)
    gelöst, da das Support-Trainees ohne Server-weite Mod-Rechte aussperren würde —
    genau das sollte die Rollen-Zuordnung pro Kategorie ja vermeiden."""
    if member.guild_permissions.administrator:
        return True
    role_ids = await db_ticket_categories.get_category_roles(category_id)
    member_role_ids = {r.id for r in member.roles}
    return bool(member_role_ids & set(role_ids))

# ─── Transcript ────────────────────────────────────────────────────────────────

def _embed_to_transcript_text(embed: discord.Embed) -> str:
    """Wandelt ein Embed in lesbaren Text um — nötig, weil Ticket-Erstellung,
    Schließ-Anfrage und Wiedereröffnung alle als Embed gepostet werden, nicht
    als reiner Nachrichtentext. Ohne diese Funktion würden genau diese
    System-Ereignisse im Transcript als leere Zeilen erscheinen."""
    parts = []
    if embed.title:
        parts.append(embed.title)
    if embed.description:
        parts.append(embed.description)
    for field in embed.fields:
        parts.append(f"{field.name}: {field.value}")
    return " | ".join(parts)

async def _generate_transcript_text(channel: discord.TextChannel) -> str:
    """clean_content statt content — löst Mentions/Rollen lesbar auf,
    keine rohen <@id>-Fragmente im Transcript. Embeds werden zusätzlich
    mit ausgelesen (siehe _embed_to_transcript_text), da die Ticket-Erst-
    nachricht, Schließ-Anfragen und Wiedereröffnungs-Begründungen alle als
    Embed statt reiner Text gepostet werden."""
    lines = []
    async for msg in channel.history(limit=None, oldest_first=True):
        timestamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        author    = msg.author.display_name
        content   = msg.clean_content or ""

        for embed in msg.embeds:
            embed_text = _embed_to_transcript_text(embed)
            if embed_text:
                content += f" [System] {embed_text}" if content else f"[System] {embed_text}"

        if msg.attachments:
            attach_urls = ", ".join(a.url for a in msg.attachments)
            content += f" [Anhang: {attach_urls}]" if content else f"[Anhang: {attach_urls}]"

        if not content:
            continue  # z.B. reine View-Nachrichten ohne Embed/Text/Anhang — nichts Sinnvolles zu protokollieren

        lines.append(f"[{timestamp}] {author}: {content}")
    return "\n".join(lines) if lines else "(Keine Nachrichten)"

def _transcript_file(text: str, channel_name: str) -> discord.File:
    """Erzeugt ein frisches discord.File-Objekt — muss pro Zustellort (Channel,
    DM, Log) neu gebaut werden, da ein discord.File nur einmal versendet werden kann."""
    buffer = io.BytesIO(text.encode("utf-8"))
    return discord.File(buffer, filename=f"transcript-{channel_name}.txt")

# ─── Zentrale Schließ-Logik — genutzt von User-Bestätigung, Auto-Timeout, Force-Close ──

async def _finalize_close(
    bot,
    guild: discord.Guild,
    ticket: dict,
    lang: dict,
    closed_by_type: str,
    closed_by_user_id: int | None = None,
    close_reason: str | None = None,
) -> bool:
    """Schließt das Ticket endgültig. False, wenn es schon geschlossen war.

    Der Status wird ZUERST in der DB gesetzt: Transcript, DM und Log dauern einige
    Sekunden, und in dieser Zeit darf kein zweiter Close (Doppelklick, Auto-Timeout)
    und kein offenes "Ablehnen"-Modal mehr greifen."""
    ticket_settings = await db_ticket_settings.get_ticket_settings(guild.id)
    deletion_hours = ticket_settings["deletion_delay_hours"]
    if not await db_tickets.close_ticket(
        ticket["id"], closed_by_type, closed_by_user_id, close_reason, deletion_hours=deletion_hours,
    ):
        return False

    channel = guild.get_channel(ticket["channel_id"])
    if channel is None:
        # Channel existiert schon nicht mehr (z.B. manuell gelöscht) — kein Transcript möglich
        return True

    # Erst sperren, dann Transcript — sonst fehlt, was der User in der Zwischenzeit schreibt
    member = await get_member_safe(guild, ticket["user_id"])
    if member is not None:
        await _set_ticket_write_access(channel, member, False)   # auch beim Force-Close aus "open"

    transcript_text = await _generate_transcript_text(channel)

    closing_embed = discord.Embed(
        title=with_emoji(NexusEmojis.LOCKED, lang.get("ticket_closed_title", "Ticket closed")),
        description=lang.get(
            "ticket_closed_desc",
            "This channel will be automatically deleted in **{duration}**. You can find the transcript attached.",
        ).format(duration=_duration(deletion_hours, lang)),
        color=discord.Color.dark_grey(),
    )
    if closed_by_type == "support_forced" and close_reason:
        closing_embed.add_field(
            name=lang.get("ticket_closed_reason_field", "Reason"),
            value=close_reason,
            inline=False,
        )

    try:
        await channel.send(embed=closing_embed, file=_transcript_file(transcript_text, channel.name))
    except discord.HTTPException as e:
        log.exception("Konnte Schluss-Nachricht in Ticket-Channel %s nicht posten: %s", channel.id, e)

    # DM an den User — best effort, analog dm_user() in utils.py
    if member is not None:
        try:
            await member.send(
                content=lang.get("ticket_transcript_dm_note", "Here's the transcript of your ticket from **{guild}**:").format(guild=guild.name),
                file=_transcript_file(transcript_text, channel.name),
            )
        except discord.Forbidden:
            log.info("Konnte %s keine Transcript-DM schicken (DMs deaktiviert).", member)
        except discord.HTTPException as e:
            log.warning("Transcript-DM an %s fehlgeschlagen: %s", member, e)

    # Log-Channel für Support/Admins — eigener ticket_log_channel_id mit Fallback auf log_channel_id
    settings = await db_settings.get_guild(guild.id)
    log_channel_id = (settings.get("ticket_log_channel_id") or settings.get("log_channel_id")) if settings else None
    if log_channel_id:
        log_channel = guild.get_channel(log_channel_id)
        if log_channel is not None:
            log_embed = discord.Embed(
                title=lang.get("ticket_log_closed_title", "🎫 Ticket closed — #{number}").format(number=ticket["ticket_number"]),
                color=discord.Color.dark_grey(),
            )
            log_embed.add_field(name=lang.get("log_user", "User"), value=f"<@{ticket['user_id']}>", inline=True)
            closed_by = lang.get(f"ticket_close_type_{closed_by_type}", CLOSE_TYPE_FALLBACKS.get(closed_by_type, closed_by_type))
            if closed_by_user_id:
                closed_by += f"\n<@{closed_by_user_id}>"
            log_embed.add_field(name=lang.get("ticket_log_closed_type", "Closed by"), value=closed_by, inline=True)
            if close_reason:
                log_embed.add_field(name=lang.get("ticket_closed_reason_field", "Reason"), value=close_reason, inline=False)
            try:
                await log_channel.send(embed=log_embed, file=_transcript_file(transcript_text, channel.name))
            except discord.Forbidden:
                check = can_use_channel(log_channel, "send_messages", "embed_links", "attach_files")
                fehlt = ", ".join(check.missing) if check.missing else ("view_channel" if not check.ok else "unbekannt")
                log.warning(
                    "Ticket-Transcript auf %s (%s) nicht in Log-Channel %s gepostet: Missing Permissions (fehlt: %s).",
                    guild.name, guild.id, log_channel_id, fehlt,
                )
            except discord.HTTPException as e:
                log.exception("Konnte Ticket-Transcript nicht in Log-Channel %s posten: %s", log_channel_id, e)

    log.info("Ticket #%s (%s) auf %s geschlossen (%s).", ticket["ticket_number"], channel.id, guild.name, closed_by_type)
    return True

async def _reject_stale_decision(
    interaction: discord.Interaction, ticket: dict | None, lang: dict, *, declining: bool,
) -> None:
    """Bestätigen/Ablehnen auf einer Schließ-Anfrage, die nicht mehr gilt: passende
    Meldung je nach aktuellem Status, und die veralteten Buttons verschwinden."""
    if ticket is not None and ticket["status"] == "closed":
        if declining:
            text = error_msg(lang.get("ticket_reopen_invalid", "This ticket can no longer be reopened."))
        else:
            text = error_msg(lang.get("ticket_already_closed", "This ticket is already closed."))
    else:
        # Ticket wurde inzwischen wieder geöffnet (oder existiert nicht mehr)
        text = error_msg(lang.get("ticket_close_request_outdated", "This close request is no longer active."))
    await interaction.response.send_message(text, ephemeral=True)

    # Nur Buttons im eigenen Ticket-Channel anfassen — bei fremder channel_id ist die
    # custom_id manipuliert bzw. kopiert, die Nachricht gehört dann nicht hierher
    if ticket is None or ticket["channel_id"] == interaction.channel_id:
        await _remove_buttons(interaction.message)

async def _remove_buttons(message: discord.Message | None) -> None:
    """Bestätigen/Ablehnen-Buttons nach der Entscheidung entfernen — sonst bleiben sie
    unter alten Schließ-Anfragen klickbar. Best effort."""
    if message is None:
        return
    try:
        await message.edit(view=None)
    except discord.HTTPException:
        pass

# ─── Schließen-Flow — Views & Modals ──────────────────────────────────────────

def _build_close_request_view(ticket_id: int, lang: dict) -> discord.ui.View:
    """Button in der Ticket-Erstnachricht, für Support klickbar. Wie beim Panel:
    roher on_interaction-Listener statt persistenter View-Klasse, custom_id trägt
    die ticket_id fest codiert, übersteht Neustarts."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(
        label=lang.get("ticket_close_btn_label", "Close Ticket"),
        emoji=NexusEmojis.LOCKED,
        style=discord.ButtonStyle.secondary,
        custom_id=f"nexus_ticket_close_request_{ticket_id}",
    ))
    return view

def _build_confirm_decline_view(ticket_id: int, lang: dict) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(
        label=lang.get("ticket_confirm_btn_label", "Confirm"), style=discord.ButtonStyle.success,
        emoji= NexusEmojis.CHECKMARK,
        custom_id=f"nexus_ticket_confirm_{ticket_id}",
    ))
    view.add_item(discord.ui.Button(
        label=lang.get("ticket_decline_btn_label", "Decline"), style=discord.ButtonStyle.secondary,
        emoji=NexusEmojis.DECLINE,
        custom_id=f"nexus_ticket_decline_{ticket_id}",
    ))
    return view

class DeclineReasonModal(NexusModal):
    def __init__(self, ticket: dict, lang: dict):
        super().__init__(lang, title=lang.get("ticket_decline_modal_title", "Why isn't the issue resolved?"))
        self.ticket = ticket

        self.reason_input = discord.ui.TextInput(
            label=lang.get("ticket_decline_reason_label", "Reason"),
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=True,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        lang = self.lang

        # Zwischen Klick und Absenden kann das Ticket per /force_close oder Timeout
        # geschlossen worden sein — dann darf es hier nicht wieder aufgehen
        if not await db_tickets.reopen_ticket(self.ticket["id"]):
            await _remove_buttons(interaction.message)
            await interaction.followup.send(
                error_msg(lang.get("ticket_reopen_invalid", "This ticket can no longer be reopened.")), ephemeral=True
            )
            return
        await _remove_buttons(interaction.message)

        channel = interaction.channel
        member = await get_member_safe(interaction.guild, self.ticket["user_id"])
        if member is not None:
            # send_messages wieder freigeben — Gegenstück zum Entzug beim close_request
            await _set_ticket_write_access(channel, member, True)

        role_ids      = await db_ticket_categories.get_category_roles(self.ticket["category_id"])
        role_mentions = " ".join(f"<@&{rid}>" for rid in role_ids)

        reopen_embed = discord.Embed(
            title=lang.get("ticket_reopened_title", "🔓 Ticket reopened"),
            description=self.reason_input.value,
            color=discord.Color.orange(),
        )
        await interaction.followup.send(content=role_mentions or None, embed=reopen_embed)
        log.info("Ticket #%s auf %s wieder geöffnet (User lehnte Schließung ab).", self.ticket["ticket_number"], interaction.guild.name)

class ForceCloseReasonModal(NexusModal):
    def __init__(self, ticket: dict, lang: dict):
        super().__init__(lang, title=lang.get("ticket_force_close_modal_title", "Force-close Ticket"))
        self.ticket = ticket

        self.reason_input = discord.ui.TextInput(
            label=lang.get("ticket_force_close_reason_label", "Reason (required)"),
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=True,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang = self.lang

        closed = await _finalize_close(
            interaction.client, interaction.guild, self.ticket, lang,
            closed_by_type="support_forced",
            closed_by_user_id=interaction.user.id,
            close_reason=self.reason_input.value,
        )
        if not closed:
            await interaction.followup.send(
                error_msg(lang.get("ticket_already_closed", "This ticket is already closed.")), ephemeral=True
            )
            return
        await interaction.followup.send(
            lang.get("ticket_force_closed_success", "{nexus_checkmark} Ticket has been permanently closed.").format(
                nexus_checkmark=NexusEmojis.CHECKMARK
            ),
            ephemeral=True,
        )
