"""Ticket-Panels: mehrere pro Server (Limit `ticket_panels`), gespeichert in ticket_panels (db_ticket_panels).

Gemeinsam genutzt von cogs/tickets.py (Slash-Command, Kontextmenü), systems/ticket_*.py und dashboard/tickets.py.
Jedes Panel zeigt nur seine Kategorien (ticket_categories.panel_id). Die Buttons tragen die category_id in der
custom_id, beim Dropdown steckt sie im gewählten Wert — ein Panel funktioniert also auch nach einem Neustart,
ohne dass eine View im Speicher liegt, und gepostete Panels von vor Stufe 2 laufen unverändert weiter.
Darstellung (mode): "buttons" oder "dropdown", pro Panel.
"""
import logging

import discord

from config import NEXUS_FOOTER
from cogs.utils import get_lang
from database import db_limits, db_settings, db_ticket_categories, db_ticket_panels
from systems.hierarchy import can_use_channel
from systems.premium import is_premium

log = logging.getLogger(__name__)

PANEL_BUTTON_PREFIX = "nexus_ticket_open_"
PANEL_SELECT_ID = "nexus_ticket_select"
DEFAULT_TITLE = "🎫 Support"


class PanelError(Exception):
    """code: no_categories | no_channel | no_permission | not_a_panel | not_found | limit"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def build_panel_embed(title: str, description: str, color: int) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text=NEXUS_FOOTER)
    return embed


def build_panel_view(categories: list[dict], mode: str = "buttons", placeholder: str = "") -> discord.ui.View | None:
    """Buttons oder ein Dropdown fürs Panel (je max. 25 Kategorien, Discord-Limit).
    None, wenn es keine Kategorien gibt (dann ohne Bedienelemente)."""
    if not categories:
        return None
    view = discord.ui.View(timeout=None)
    if mode == "dropdown":
        view.add_item(discord.ui.Select(
            custom_id=PANEL_SELECT_ID,
            placeholder=placeholder[:150] or None,
            options=[
                discord.SelectOption(label=cat["name"][:100], value=str(cat["id"]))  # Discord-Limit 100 Zeichen
                for cat in categories[:25]
            ],
        ))
        return view
    for cat in categories[:25]:
        view.add_item(discord.ui.Button(
            label=cat["name"][:80],  # Discord-Button-Label-Limit
            style=discord.ButtonStyle.primary,
            custom_id=f"{PANEL_BUTTON_PREFIX}{cat['id']}",
        ))
    return view


async def _render(guild: discord.Guild, panel: dict) -> tuple[discord.Embed, discord.ui.View | None]:
    """Embed und Bedienelemente eines Panels aus der DB (Text, Darstellung, seine Kategorien)."""
    lang = await get_lang(guild.id)
    categories = await db_ticket_categories.get_panel_categories(guild.id, panel["id"])
    placeholder = lang.get("ticket_panel_select_placeholder", "Choose a category …")
    embed = build_panel_embed(panel["title"], panel["description"], await db_settings.get_color(guild.id))
    return embed, build_panel_view(categories, panel["mode"], placeholder)


def _components(message: discord.Message):
    for row in message.components:
        yield from getattr(row, "children", [])


def is_ticket_panel(message: discord.Message, bot_user_id: int) -> bool:
    """Nachricht von Nexus mit mindestens einem Ticket-Button oder dem Ticket-Dropdown."""
    if message.author.id != bot_user_id:
        return False
    for child in _components(message):
        custom_id = getattr(child, "custom_id", None) or ""
        if custom_id.startswith(PANEL_BUTTON_PREFIX) or custom_id == PANEL_SELECT_ID:
            return True
    return False


def panel_mode_of(message: discord.Message) -> str:
    """Darstellung einer geposteten Panel-Nachricht: Dropdown, wenn sie das Ticket-Dropdown hat."""
    if any(getattr(child, "custom_id", None) == PANEL_SELECT_ID for child in _components(message)):
        return "dropdown"
    return "buttons"


async def _fetch_posted(guild: discord.Guild, panel: dict) -> tuple[discord.Message | None, bool]:
    """(Nachricht, gone). gone=True heißt: Channel oder Nachricht existiert nicht mehr."""
    channel_id, message_id = panel.get("channel_id"), panel.get("message_id")
    if not channel_id or not message_id:
        return None, False
    channel = guild.get_channel(channel_id)
    if channel is None:
        return None, True
    try:
        return await channel.fetch_message(message_id), False
    except discord.NotFound:
        return None, True
    except discord.HTTPException as e:
        log.warning("Ticket-Panel %s auf %s nicht lesbar: %s", message_id, guild.id, e)
        return None, False


async def _delete_quietly(message: discord.Message, guild: discord.Guild) -> None:
    try:
        await message.delete()
    except discord.HTTPException:
        log.info("Ticket-Panel-Nachricht %s auf %s konnte nicht gelöscht werden.", message.id, guild.id)


async def _get_panel(guild: discord.Guild, panel_id: int) -> dict:
    panel = await db_ticket_panels.get_panel(panel_id, guild.id)
    if panel is None:
        raise PanelError("not_found")
    return panel


async def _panel_limit(guild_id: int) -> int:
    return await db_limits.get_limit(guild_id, "ticket_panels", await is_premium(guild_id))


async def create_first_panel(guild: discord.Guild, title: str, description: str) -> int:
    """Server ohne Panel: In Discord entsteht das erste Panel beim ersten Posten (weitere nur im Dashboard).
    Es bekommt alle Kategorien (Regel „ein Panel = alles“)."""
    panel_id = await db_ticket_panels.create_panel(
        guild.id, title[:db_ticket_panels.NAME_MAX], title, description, "buttons", await _panel_limit(guild.id),
    )
    if panel_id is None:
        raise PanelError("limit")
    return panel_id


async def publish_panel(guild: discord.Guild, panel_id: int,
                        channel: discord.abc.Messageable | None = None) -> tuple[discord.Message, bool]:
    """Panel mit dem gespeicherten Text anzeigen. Bearbeitet die gepostete Nachricht, wenn sie im selben
    Channel liegt, sonst wird neu gepostet und die alte gelöscht.
    channel=None: im Channel der geposteten Nachricht bleiben.
    Rückgabe: (Nachricht, bearbeitet statt neu gepostet)."""
    panel = await _get_panel(guild, panel_id)
    if not await db_ticket_categories.get_panel_categories(guild.id, panel_id):
        raise PanelError("no_categories")

    old, _ = await _fetch_posted(guild, panel)
    if channel is None:
        if old is None:
            raise PanelError("no_channel")
        channel = old.channel

    embed, view = await _render(guild, panel)

    message, edited = None, False
    if old is not None and old.channel.id == channel.id:
        try:
            message = await old.edit(embed=embed, view=view)
            edited = True
        except discord.HTTPException as e:
            log.warning("Ticket-Panel %s auf %s ließ sich nicht bearbeiten, poste neu: %s", panel_id, guild.id, e)

    if message is None:
        if not can_use_channel(channel, "send_messages", "embed_links"):
            raise PanelError("no_permission")
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.Forbidden:
            raise PanelError("no_permission")
        if old is not None and old.id != message.id:
            await _delete_quietly(old, guild)

    await db_ticket_panels.update_panel(panel_id, guild.id, channel_id=message.channel.id, message_id=message.id)
    return message, edited


async def refresh_panel(guild: discord.Guild, panel_id: int | None) -> None:
    """Gepostete Nachricht an Text, Darstellung und Kategorien des Panels anpassen (nach Änderungen an
    Kategorien oder am Panel). Best effort: Fehler werden nur geloggt."""
    if panel_id is None:
        return
    try:
        panel = await db_ticket_panels.get_panel(panel_id, guild.id)
        if panel is None or not panel.get("message_id"):
            return
        message, gone = await _fetch_posted(guild, panel)
        if message is None:
            if gone:
                # Nachricht wurde manuell gelöscht: Verweis entfernen, Text bleibt für das nächste Posten
                await db_ticket_panels.update_panel(panel_id, guild.id, message_id=None)
            return
        embed, view = await _render(guild, panel)
        await message.edit(embed=embed, view=view)
    except Exception:
        log.exception("Ticket-Panel %s auf %s konnte nicht aktualisiert werden.", panel_id, guild.id)


async def refresh_panels(guild: discord.Guild, *panel_ids: int | None) -> None:
    """Mehrere Panels aktualisieren, z. B. das alte und das neue beim Umziehen einer Kategorie."""
    for panel_id in dict.fromkeys(p for p in panel_ids if p is not None):
        await refresh_panel(guild, panel_id)


async def single_panel_id(guild_id: int) -> int | None:
    """Die ID des Panels, wenn der Server genau eins hat."""
    panels = await db_ticket_panels.get_panels(guild_id)
    return panels[0]["id"] if len(panels) == 1 else None


async def move_category(guild: discord.Guild, category_id: int, panel_id: int | None) -> bool:
    """Kategorie in ein anderes Panel (oder in keins) verschieben; beide Panels werden aktualisiert.
    Das Ziel-Panel muss der Aufrufer auf diesem Server geprüft haben. False: Kategorie nicht gefunden."""
    found, old_panel_id = await db_ticket_panels.set_category_panel(category_id, guild.id, panel_id)
    if found and old_panel_id != panel_id:
        await refresh_panels(guild, old_panel_id, panel_id)
    return found


async def delete_panel(guild: discord.Guild, panel_id: int) -> bool:
    """Panel löschen, samt geposteter Nachricht (best effort). Bleibt genau ein Panel übrig, bekommt es die
    Kategorien ohne Panel und wird aktualisiert. False: Panel nicht gefunden."""
    panel = await db_ticket_panels.delete_panel(panel_id, guild.id)
    if panel is None:
        return False
    message, _ = await _fetch_posted(guild, panel)
    if message is not None:
        await _delete_quietly(message, guild)
    await refresh_panel(guild, await single_panel_id(guild.id))
    return True


async def replaced_channel(guild: discord.Guild, panel: dict, message: discord.Message) -> discord.abc.GuildChannel | None:
    """Kanal der bisherigen Panel-Nachricht, die beim Übernehmen von `message` gelöscht würde, sonst None.
    Grundlage für die Rückfrage vor dem Übernehmen."""
    if not panel.get("message_id") or panel["message_id"] == message.id:
        return None
    old, _ = await _fetch_posted(guild, panel)
    return old.channel if old is not None else None


async def import_panel(guild: discord.Guild, message: discord.Message, bot_user_id: int,
                       panel_id: int | None) -> int:
    """Eine gepostete Nexus-Panel-Nachricht für ein Panel übernehmen: Text speichern, die bisherige Nachricht
    dieses Panels löschen, Buttons auf seine Kategorien setzen. panel_id=None legt ein neues Panel an
    (Name = Titel, Darstellung wie die Nachricht). Rückgabe: ID des Panels."""
    if message.guild is None or message.guild.id != guild.id or not is_ticket_panel(message, bot_user_id):
        raise PanelError("not_a_panel")

    embed = message.embeds[0] if message.embeds else None
    title = ((embed.title if embed and embed.title else None) or DEFAULT_TITLE)[:db_ticket_panels.TITLE_MAX]
    description = ((embed.description if embed and embed.description else None) or "")[:db_ticket_panels.DESCRIPTION_MAX]

    target = await _get_panel(guild, panel_id) if panel_id is not None else None

    # War die Nachricht bisher das Panel eines anderen Panels: dort nur den Verweis entfernen,
    # damit nicht zwei Panels dieselbe Nachricht bearbeiten
    other = await db_ticket_panels.get_panel_by_message(guild.id, message.id)
    if other is not None and other["id"] != panel_id:
        await db_ticket_panels.update_panel(other["id"], guild.id, channel_id=None, message_id=None)

    if target is None:
        panel_id = await db_ticket_panels.create_panel(
            guild.id, title[:db_ticket_panels.NAME_MAX], title, description, panel_mode_of(message),
            await _panel_limit(guild.id), channel_id=message.channel.id, message_id=message.id,
        )
        if panel_id is None:
            raise PanelError("limit")
    else:
        old, _ = await _fetch_posted(guild, target)
        if old is not None and old.id != message.id:
            await _delete_quietly(old, guild)
        await db_ticket_panels.update_panel(
            panel_id, guild.id, channel_id=message.channel.id, message_id=message.id,
            title=title, description=description,
        )

    await refresh_panel(guild, panel_id)
    return panel_id


async def reset_panel_select(message: discord.Message) -> None:
    """Dropdown nach einer Auswahl zurücksetzen: Discord zeigt sonst weiter die gewählte Kategorie an,
    und dieselbe Kategorie ließe sich kein zweites Mal wählen (keine Änderung = kein Event).
    Das Neusetzen derselben Bedienelemente reicht dafür. Best effort."""
    try:
        await message.edit(view=discord.ui.View.from_message(message, timeout=None))
    except discord.HTTPException as e:
        log.info("Ticket-Dropdown auf Nachricht %s ließ sich nicht zurücksetzen: %s", message.id, e)
