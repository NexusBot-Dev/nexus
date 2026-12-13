import asyncio
import weakref

import discord
from cachetools import TTLCache

from .registry import get_bot

# Mitglieder, die nicht im Cache des Bots stehen (chunk_guilds_at_startup=False), holt resolve_actor per API.
# discord.py legt das Ergebnis von fetch_member nicht im Cache ab — ohne diesen Zwischenspeicher hieße jede
# Dashboard-Anfrage ein Discord-Aufruf, eine Seite mit sieben Anfragen also sieben auf einmal.
# Folge der Wartezeit: Entzieht man jemandem die Rolle mit „Server verwalten“, gilt das im Dashboard erst nach
# höchstens FETCHED_MEMBER_SECONDS. Geänderte Rechte einer Rolle wirken sofort (die Rollen selbst sind live).
FETCHED_MEMBER_SECONDS = 60
_fetched_members = TTLCache[tuple[int, int], discord.Member](maxsize=5_000, ttl=FETCHED_MEMBER_SECONDS)

# Eine Sperre je (Server, User): Kommen mehrere Anfragen gleichzeitig, fragt nur die erste bei Discord nach
_fetch_locks: "weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock]" = weakref.WeakValueDictionary()


def _fetch_lock(key: tuple[int, int]) -> asyncio.Lock:
    lock = _fetch_locks.get(key)
    if lock is None:
        lock = _fetch_locks[key] = asyncio.Lock()
    return lock


async def _get_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    """Member aus dem Cache des Bots, sonst aus dem Zwischenspeicher, sonst von Discord. None = kein Mitglied.
    Nicht-Mitglieder werden nicht zwischengespeichert: Wer gerade beitritt, soll nicht eine Minute warten."""
    member = guild.get_member(user_id)
    if member is not None:
        return member

    key = (guild.id, user_id)
    async with _fetch_lock(key):
        member = _fetched_members.get(key)
        if member is not None:
            return member
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden):
            return None
        _fetched_members[key] = member
        return member


async def resolve_actor(user_id: int, guild_id: int) -> tuple[discord.Guild, discord.Member] | None:
    """Löst Guild und den eingeloggten Dashboard-User als Member auf.

    Gibt None zurück, wenn der Bot nicht auf der Guild ist, der User dort kein
    Mitglied (mehr) ist oder weder Administrator noch 'Server verwalten' hat.
    Discord-Ausfälle (HTTPException außer NotFound/Forbidden) werden bewusst
    durchgereicht — die Middleware macht daraus ein 503.
    """
    guild = get_bot().get_guild(guild_id)
    if guild is None:
        return None

    member = await _get_member(guild, user_id)
    if member is None:
        return None

    # guild_permissions liefert für den Server-Owner automatisch alle Rechte
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild:
        return guild, member
    return None
