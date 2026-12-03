"""Auto-Rollen: Rollen, die Nexus beim Beitritt vergibt — getrennt für Mitglieder und Bots.

Gemeinsame Logik für den Beitritt (cogs/auto_roles.py), /autorole und das Dashboard (dashboard/auto_roles.py).
"""
import logging
import discord
from database import db_auto_roles, db_limits, db_settings
from systems.hierarchy import PermCheck, SELF_ASSIGN_BLOCKED_PERMS, can_auto_assign_role, can_manage_role
from systems.premium import is_premium

log = logging.getLogger(__name__)

MODULE = "auto_roles"
LIMIT_KEY = "auto_roles"


async def limits(guild_id: int) -> tuple[int, int, int]:
    """(aktuelles Limit, Free-Limit, Premium-Limit) — je Liste (Mitglieder bzw. Bots)."""
    free = await db_limits.get_limit(guild_id, LIMIT_KEY, False)
    premium = await db_limits.get_limit(guild_id, LIMIT_KEY, True)
    return (premium if await is_premium(guild_id) else free), free, premium


def split_new_roles(
    guild: discord.Guild, actor: discord.Member, roles: list[discord.Role], stored: list[int],
) -> tuple[list[discord.Role], list[PermCheck]]:
    """Teilt die Auswahl in (gültige Rollen, Probleme der abgelehnten). Geprüft werden nur neu hinzugekommene
    Rollen: Wer eine Liste bearbeitet, soll eine schon eingetragene Rolle, die über ihm steht, behalten oder
    entfernen können — nur hinzufügen darf er sie nicht."""
    valid: list[discord.Role] = []
    issues: list[PermCheck] = []
    for role in roles:
        if role.id in stored or (check := can_auto_assign_role(guild, role, actor)):
            valid.append(role)
        else:
            issues.append(check)
    return valid, issues


def _assignable(guild: discord.Guild, role: discord.Role) -> bool:
    """Beim Beitritt: Rolle (noch) vergebbar? Hat sie inzwischen Mod-/Admin-Rechte bekommen, nicht vergeben."""
    if not can_manage_role(guild, role):
        return False
    return not any(getattr(role.permissions, p) for p in SELF_ASSIGN_BLOCKED_PERMS)


async def assign(member: discord.Member) -> None:
    """Gibt einem neuen Mitglied (bzw. Bot) seine Auto-Rollen."""
    guild = member.guild
    if not await db_settings.is_module_enabled(guild.id, MODULE):
        return
    target = "bots" if member.bot else "members"
    role_ids = await db_auto_roles.get_role_ids(guild.id, target)
    if not role_ids:
        return
    limit, _free, _premium = await limits(guild.id)

    roles: list[discord.Role] = []
    for role_id in role_ids[:limit]:   # Premium abgelaufen: nur noch so viele wie im Free-Limit
        role = guild.get_role(role_id)
        if role is None or role in member.roles:
            continue
        if not _assignable(guild, role):
            log.warning("Auto-Rolle %s (%s) auf %s kann nicht vergeben werden.", role.name, role.id, guild.id)
            continue
        roles.append(role)
    if not roles:
        return

    try:
        await member.add_roles(*roles, reason="Nexus: Auto-Rolle")
    except discord.NotFound:
        pass   # schon wieder weg
    except discord.HTTPException as e:
        log.warning("Auto-Rollen für %s auf %s fehlgeschlagen: %s", member.id, guild.id, e)
