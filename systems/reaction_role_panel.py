"""Reaction-Role-Panels: gemeinsame Logik für den Bot-Hub (/reactionrole_edit) und das Dashboard —
Panel-Text speichern, Panel neu senden, Dropdown aktualisieren, Grenzen und Anzeige-Helfer.

Aus cogs/reaction_roles.py ausgelagert, Code unverändert.
"""

import logging
import re
import discord
from dataclasses import dataclass, field
from database import db_settings, db_reaction_roles
from config import NEXUS_FOOTER
from systems.hierarchy import PermCheck, can_use_channel
from systems.ui import error_msg

log = logging.getLogger(__name__)


# ─── Helper zum Parsen von Emojis ─────────────────────────────────────────────

def _clip(text: str, limit: int = 100) -> str:
    """Discord-Limit für SelectOption label/description."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def parse_emoji_for_select(emoji_str: str) -> tuple[str, discord.PartialEmoji]:
    """
    Sorgt dafür, dass Custom Emojis korrekt im Dropdown angezeigt werden.
    Gibt ein (Label, PartialEmoji)-Tupel zurück.
    """
    # Regulärer Ausdruck für Custom Emojis: <:name:id> oder <a:name:id>
    custom_emoji_match = re.match(r'<(a?):([^:]+):(\d+)>', emoji_str)

    if custom_emoji_match:
        animated = bool(custom_emoji_match.group(1))
        name = custom_emoji_match.group(2)
        emoji_id = int(custom_emoji_match.group(3))

        # Erstellt ein PartialEmoji, das discord.ui.Select versteht
        partial = discord.PartialEmoji(animated=animated, name=name, id=emoji_id)
        return name, partial  # Name als Text-Label, PartialEmoji fürs Icon
    else:
        # Standard Unicode Emoji
        partial = discord.PartialEmoji(name=emoji_str)
        return emoji_str, partial

# Discord-Grenzen pro Nachricht: höchstens 20 verschiedene Reaktionen bzw. 25 Optionen im
# Select-Menü. Ein eigenes Premium-Limit (feature_limits) gibt es für Reaction Roles nicht.
_MAX_ENTRIES = {"reaction": 20, "dropdown": 25}

def _entry_cap(display_mode: str) -> int:
    return _MAX_ENTRIES.get(display_mode, _MAX_ENTRIES["reaction"])

def _limit_text(lang: dict, cap: int) -> str:
    return error_msg(lang.get(
        "rr_edit_limit_reached",
        "This panel already has the maximum of {max} roles. Remove a role first or create a second panel.",
    ).format(max=cap))

def _mode_label(lang: dict, mode: str) -> str:
    """Modus einer Reaktionsrolle so benannt wie auf den Buttons beim Anlegen."""
    if mode == "unique":
        return lang.get("rr_btn_unique_premium", "Unique")
    return lang.get("rr_btn_toggle", "Toggle")

# ─── Premium Dropdown ────────────────────────────────────────────────────────

async def _update_dropdown_message(msg: discord.Message, guild_id: int, message_id: int, lang: dict):
    """Baut/aktualisiert den 'Select your roles'-Button unter einer Dropdown-Modus-Nachricht."""
    roles = await db_reaction_roles.get_reaction_roles(guild_id, message_id)
    if not roles:
        # Keine Rollen mehr -> Button entfernen, sonst öffnet er ein leeres Menü
        await msg.edit(view=None)
        return

    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label=lang.get("rr_dropdown_open_button", "🎭 Select your roles"),
            style=discord.ButtonStyle.primary,
            custom_id=f"rr_open_{message_id}",
        )
    )
    await msg.edit(view=view)

async def _fetch_panel_message(
    guild: discord.Guild, channel_id: int, message_id: int,
) -> tuple[discord.TextChannel | None, discord.Message | None, str]:
    """
    Holt Channel + Panel-Nachricht und meldet den Zustand:
      "ok"           — Nachricht erreichbar
      "channel_gone" — Channel gelöscht (oder kein Text-Channel mehr)
      "message_gone" — Nachricht manuell gelöscht
      "no_access"    — Nexus kann den Verlauf nicht lesen. Die Nachricht kann noch existieren,
                       deshalb wird in diesem Fall bewusst KEIN Neu-Posten angeboten (sonst doppelt).
    """
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        return None, None, "channel_gone"
    if not can_use_channel(channel, "read_message_history"):
        return channel, None, "no_access"
    try:
        return channel, await channel.fetch_message(message_id), "ok"
    except discord.NotFound:
        return channel, None, "message_gone"
    except discord.Forbidden:
        return channel, None, "no_access"

# ─── Gemeinsame Edit-Logik (Bot-Hub + Dashboard) ─────────────────────────────

async def save_panel_text(guild: discord.Guild, message_id: int, title: str, description: str) -> str:
    """
    Speichert Titel/Beschreibung eines Panels und zieht die Discord-Nachricht per message.edit nach.
    Erst die DB — so bleibt der neue Text auch erhalten, wenn die Nachricht gerade nicht erreichbar ist.
    Ergebnis:
      "updated"    — DB + Nachricht aktualisiert
      "saved_only" — nur DB, Nachricht nicht erreichbar (der Text wird beim Neu-Posten verwendet)
      "not_own"    — nur DB, die Nachricht stammt nicht von Nexus (Alt-Panels an fremden Nachrichten)
      "failed"     — nur DB, Discord hat das Bearbeiten abgelehnt
      "gone"       — Panel existiert nicht (mehr), nichts gespeichert
    """
    msg_ref = await db_reaction_roles.get_message_ref(guild.id, message_id)
    if msg_ref is not None:
        channel_id = msg_ref["channel_id"]
        await db_reaction_roles.update_message_ref(guild.id, message_id, title, description)
    else:
        entries = await db_reaction_roles.get_reaction_roles(guild.id, message_id)
        if not entries:
            return "gone"
        # Alt-Panel ohne Metadaten: Eintrag nachträglich anlegen, damit der Text beim Neu-Posten bleibt
        channel_id = entries[0]["channel_id"]
        await db_reaction_roles.create_message_ref(guild.id, channel_id, message_id, title, description)

    _, message, _ = await _fetch_panel_message(guild, channel_id, message_id)
    if message is None:
        return "saved_only"
    if message.author.id != guild.me.id:
        return "not_own"

    # Bestehendes Embed übernehmen, damit Farbe/Footer/Bild erhalten bleiben
    if message.embeds:
        embed = message.embeds[0].copy()
    else:
        embed = discord.Embed(color=await db_settings.get_color(guild.id))
    embed.title       = title
    embed.description = description
    try:
        await message.edit(embed=embed)
    except discord.NotFound:
        return "saved_only"
    except discord.HTTPException as e:
        log.warning("[RR] Konnte Panel %s auf %s nicht bearbeiten: %s", message_id, guild.id, e)
        return "failed"
    return "updated"

@dataclass
class RepostResult:
    """
    status:
      "reposted"    — neu gepostet; failed listet Emojis/Button, die nicht wiederhergestellt wurden
      "gone"        — Panel existiert nicht (mehr)
      "still_there" — alte Nachricht ist erreichbar oder nicht prüfbar → bewusst nicht doppelt posten
      "no_perms"    — Nexus fehlen Rechte im Ziel-Channel (Details in check)
      "send_failed" — Discord hat das Senden abgelehnt
    """
    status: str
    message: discord.Message | None = None
    failed: list[str] = field(default_factory=list)
    check: PermCheck | None = None

async def repost_panel(guild: discord.Guild, message_id: int, channel: discord.TextChannel, lang: dict) -> RepostResult:
    """Postet ein Panel neu, dessen Nachricht oder Channel gelöscht wurde, und zieht alle Einträge mit um."""
    msg_ref = await db_reaction_roles.get_message_ref(guild.id, message_id)
    entries = await db_reaction_roles.get_reaction_roles(guild.id, message_id)
    if msg_ref is None and not entries:
        return RepostResult("gone")

    # Nur posten, wenn die alte Nachricht sicher weg ist — bei "no_access" könnte sie noch existieren
    old_channel_id = msg_ref["channel_id"] if msg_ref else entries[0]["channel_id"]
    _, _, status = await _fetch_panel_message(guild, old_channel_id, message_id)
    if status not in ("message_gone", "channel_gone"):
        return RepostResult("still_there")

    display_mode = msg_ref["display_mode"] if msg_ref else "reaction"
    needed = ["send_messages", "embed_links", "read_message_history"]
    if display_mode == "reaction":
        needed.append("add_reactions")
    if not (check := can_use_channel(channel, *needed)):
        return RepostResult("no_perms", check=check)

    title       = (msg_ref or {}).get("title") or lang.get("rr_edit_untitled", "(untitled)")
    description = (msg_ref or {}).get("description") or ""
    embed = discord.Embed(
        title=title,
        description=description or None,
        color=await db_settings.get_color(guild.id),
    )
    embed.set_footer(text=NEXUS_FOOTER)

    try:
        new_msg = await channel.send(embed=embed)
    except discord.HTTPException as e:
        log.warning("[RR] Konnte Panel %s auf %s nicht neu posten: %s", message_id, guild.id, e)
        return RepostResult("send_failed")

    # Metadaten + alle Zuordnungen auf die neue Nachricht umziehen
    await db_reaction_roles.move_message_ref(guild.id, message_id, channel.id, new_msg.id)
    if msg_ref is None:
        await db_reaction_roles.create_message_ref(guild.id, channel.id, new_msg.id, title, description)
    log.info("[RR] Panel %s auf %s neu gepostet als %s in %s.", message_id, guild.id, new_msg.id, channel.id)

    failed = []
    if display_mode == "dropdown":
        try:
            await _update_dropdown_message(new_msg, guild.id, new_msg.id, lang)
        except discord.HTTPException as e:
            log.warning("[RR] Dropdown-Button für neu gepostetes Panel %s fehlt: %s", new_msg.id, e)
            failed.append(lang.get("rr_dropdown_open_button", "🎭 Select your roles"))
    else:
        for rr in entries:
            try:
                await new_msg.add_reaction(rr["emoji"])
            except discord.HTTPException:
                failed.append(rr["emoji"])

    return RepostResult("reposted", message=new_msg, failed=failed)
