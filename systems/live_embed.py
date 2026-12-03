"""Live-Embed für Stream-Alerts (Twitch, Kick, YouTube): wird immer aus dem gespeicherten Stand des Streams gebaut
(database/db_live_streams.py) — beim Posten, beim Nachreichen des Kick-Vorschaubilds und bei Änderungen
während des Streams (systems/live_updates.py). So schreibt keine Bearbeitung einen veralteten Stand zurück.
"""
import logging

import discord

from config import NEXUS_FOOTER
from database import db_live_streams

log = logging.getLogger(__name__)

KICK_GREEN = discord.Color.from_rgb(83, 252, 24)   # Kick Brand Green (#53FC18)
PLATFORM_COLORS = {"twitch": discord.Color.purple(), "kick": KICK_GREEN, "youtube": discord.Color.red()}

# Kick: Das Vorschaubild wird hochgeladen statt verlinkt (siehe integrations/kick.py)
ATTACHED_IMAGE = "thumbnail.webp"


def build_live_embed(lang: dict, platform: str, streamer_name: str, stream: dict) -> discord.Embed:
    """stream: Stand aus live_streams (bzw. derselbe Aufbau, falls das Speichern fehlgeschlagen ist)."""
    embed = discord.Embed(
        title=lang.get("stream_live_title", "🔴 {streamer} is now live!").format(streamer=streamer_name),
        url=stream["url"],
        color=PLATFORM_COLORS[platform],
    )
    if stream.get("title"):
        embed.description = stream["title"]
    if stream.get("category_name"):
        embed.add_field(name=lang.get("stream_category", "🎮 Category"), value=stream["category_name"], inline=True)
    if stream.get("mature"):   # Kick: vom Streamer als „ab 18“ markiert
        embed.add_field(name=lang.get("stream_mature", "🔞 18+"),
                        value=lang.get("stream_mature_value", "Marked as mature content"), inline=True)
    if stream.get("avatar_url"):
        embed.set_thumbnail(url=stream["avatar_url"])
    if stream.get("image_attached"):
        embed.set_image(url=f"attachment://{ATTACHED_IMAGE}")
    elif stream.get("image_url"):
        embed.set_image(url=stream["image_url"])
    # Hier statt erst beim Versand: Auch nachträgliche Bearbeitungen (Vorschaubild, Änderungen) behalten sie
    embed.set_footer(text=NEXUS_FOOTER)
    return embed


async def remember(monitored_channel_id: int, stream: dict) -> None:
    """Stand beim Stream-Start speichern. Schlägt das fehl, geht der Alert trotzdem raus — nur spätere
    Bearbeitungen (Vorschaubild, Änderungen) fallen dann aus."""
    try:
        await db_live_streams.save(monitored_channel_id, stream)
    except Exception:
        log.exception("Stand des Streams %s konnte nicht gespeichert werden.", monitored_channel_id)
