"""Shield: Sicherung von Server-Icon und -Banner, damit cogs/shield.py sie nach einem Angriff zurücksetzen kann.

Discord löscht ein altes Bild sofort vom CDN, sobald es ersetzt wird – nach der Änderung lässt es sich nicht
mehr laden. Deshalb liegt der aktuelle Stand jedes Servers mit aktivem Shield in `shield_guild_assets`:
gesichert beim Einschalten, beim Start (falls etwas fehlt oder sich inzwischen geändert hat) und nach jeder
Änderung. Beim Ausschalten werden die Bilder gelöscht (db_automod.set_antinuke)."""
import asyncio
import logging

import discord

from database import db_automod

log = logging.getLogger(__name__)

KINDS = ("icon", "banner")
MAX_IMAGE_BYTES = 8 * 1024 * 1024    # als Base64 ~11 MB – bleibt unter max_allowed_packet (MariaDB: 16 MB)
BACKFILL_STAGGER_SECONDS = 0.5

_tasks: set[asyncio.Task] = set()


async def refresh(guild: discord.Guild, kinds=KINDS, stored: dict[str, tuple[str, bytes]] | None = None) -> None:
    """Sichert die aktuellen Bilder des Servers. stored: was schon gesichert ist (spart das erneute Laden)."""
    if stored is None:
        stored = await db_automod.get_shield_assets(guild.id)
    gone = []
    for kind in kinds:
        asset = getattr(guild, kind)
        if asset is None:
            if kind in stored:
                gone.append(kind)
            continue
        if kind in stored and stored[kind][0] == asset.key:
            continue
        try:
            image = await asset.read()
        except (discord.DiscordException, ValueError) as e:
            log.warning("[SHIELD] Konnte %s von %s nicht sichern: %s", kind, guild.id, e)
            continue
        if len(image) > MAX_IMAGE_BYTES:
            log.warning("[SHIELD] %s von %s ist zu groß zum Sichern (%s Bytes).", kind, guild.id, len(image))
            continue
        await db_automod.set_shield_asset(guild.id, kind, asset.key, image)
    if gone:
        await db_automod.delete_shield_assets(guild.id, tuple(gone))


def refresh_in_background(guild: discord.Guild, kinds=KINDS, stored=None) -> None:
    task = asyncio.create_task(_safely(refresh(guild, kinds, stored), guild.id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _safely(coro, guild_id: int) -> None:
    try:
        await coro
    except Exception:
        log.exception("[SHIELD] Sichern der Server-Bilder von %s fehlgeschlagen.", guild_id)


async def backfill(bot) -> int:
    """Beim Start: Server mit aktivem Shield, deren Bilder fehlen oder sich geändert haben, neu sichern."""
    guild_ids = await db_automod.get_antinuke_guilds()
    keys = await db_automod.get_shield_asset_keys(guild_ids)
    refreshed = 0
    for guild_id in guild_ids:
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        stored = keys.get(guild_id, {})
        current = {kind: getattr(guild, kind) for kind in KINDS}
        if all((asset.key if asset else None) == stored.get(kind) for kind, asset in current.items()):
            continue
        await _safely(refresh(guild), guild_id)
        refreshed += 1
        await asyncio.sleep(BACKFILL_STAGGER_SECONDS)
    if refreshed:
        log.info("[SHIELD] Server-Bilder von %s Server(n) gesichert.", refreshed)
    return refreshed
