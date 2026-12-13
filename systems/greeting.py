"""Baut Willkommens-, Boost- und Abschiedsnachrichten nach den Einstellungen in greeting_settings.

Zwei Darstellungen:
- "embed": wie bisher ein Embed (Titel, Text, Avatar, Farbe), dazu optional Bild/GIF und eine Erwähnung darüber
- "text":  Klartext; ein eigener Titel steht fett in der ersten Zeile, ein Bild hängt als Embed nur mit dem Bild darunter

Gepingt wird höchstens das eine Mitglied (ping), niemals Rollen, @everyone oder @here — auch wenn der Text sie enthält."""
import re
from urllib.parse import urlsplit

import discord

from database import db_settings
from systems.hierarchy import OK, PermCheck, actor_can_use_channel
from systems.premium import is_premium

TITLE_MAX = 256
IMAGE_URL_MAX = 500
_HEX = re.compile(r"#?([0-9a-fA-F]{6})")


def valid_image_url(url: str) -> bool:
    """https-Link ohne Leerzeichen mit Host. Ob dort wirklich ein Bild liegt, prüft erst Discord beim Anzeigen."""
    if not url or len(url) > IMAGE_URL_MAX or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


def parse_color(text: str) -> int | None:
    """"#1abc9c" oder "1abc9c" → Zahl, sonst None."""
    match = _HEX.fullmatch(text.strip())
    return int(match.group(1), 16) if match else None


async def color_for(guild_id: int, style: dict) -> int:
    """Eigene Farbe nur mit Premium (wie die Serverfarbe), sonst die Serverfarbe."""
    if style.get("color") is not None and await is_premium(guild_id):
        return style["color"]
    return await db_settings.get_color(guild_id)


def needs_embed_links(style: dict) -> bool:
    return style["style"] == "embed" or bool(style.get("image_url"))


async def build(
    guild_id: int,
    style: dict,
    *,
    title: str,
    embed_text: str,
    plain_text: str,
    text_title: str | None,
    thumbnail: str | None,
    footer: str,
    ping: discord.Member | None = None,
) -> dict:
    """Argumente für channel.send.

    title:      Titel im Embed (eigener Titel oder Standardtitel)
    embed_text: Text im Embed
    plain_text: Text als Klartext (darf echte Erwähnungen enthalten)
    text_title: fette erste Zeile im Klartext, None = keine
    ping:       wen die Nachricht pingen darf (im Embed: Erwähnung über dem Embed)"""
    color = await color_for(guild_id, style)
    image = style.get("image_url") or None
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[ping]) if ping else discord.AllowedMentions.none()

    if style["style"] == "text":
        content = f"**{text_title}**\n{plain_text}" if text_title else plain_text
        embeds = [discord.Embed(color=color).set_image(url=image)] if image else []
        return {"content": content[:2000], "embeds": embeds, "allowed_mentions": mentions}

    embed = discord.Embed(title=title[:TITLE_MAX], description=embed_text, color=color)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if image:
        embed.set_image(url=image)
    embed.set_footer(text=footer)
    return {"content": ping.mention if ping else None, "embed": embed, "allowed_mentions": mentions}


# Wo Nexus die Begrüßung postet (wie cogs/welcome.py, cogs/boosts.py, cogs/goodbye.py): Boosts ohne eigenen Channel
# im Willkommens-Channel
_CHANNEL_KEYS = {"welcome": ("welcome_channel_id",), "boost": ("boost_channel_id", "welcome_channel_id"),
                 "goodbye": ("goodbye_channel_id",)}


async def greeting_channel(guild: discord.Guild, kind: str) -> discord.abc.GuildChannel | None:
    settings = await db_settings.get_guild(guild.id) or {}
    channel_id = next((settings[key] for key in _CHANNEL_KEYS[kind] if settings.get(key)), None)
    return guild.get_channel(channel_id) if channel_id else None


async def can_change_greeting(guild: discord.Guild, actor: discord.Member, kind: str) -> PermCheck:
    """Text und Aussehen einer Begrüßung ändern: Nexus postet sie in deren Channel — wie bei Embeds nur, wer dort
    selbst schreiben darf. Sonst ließe sich z. B. in #willkommen ein Text mit einem Phishing-Link setzen."""
    channel = await greeting_channel(guild, kind)
    return actor_can_use_channel(actor, channel, "send_messages") if channel is not None else OK
