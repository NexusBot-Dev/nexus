import asyncio
from datetime import UTC
import discord
from cogs.utils import get_lang, post_logging
from database import db_warnings
from .registry import register_action, DashCtx, DashboardError, InvalidRequest, get_bot, parse_id
from systems.hierarchy import can_act_on_member, Issue

_chunk_locks: dict[int, asyncio.Lock] = {}

async def ensure_members_cached(guild: discord.Guild) -> None:
    """Der Bot lädt beim Start keine Mitgliederlisten (chunk_guilds_at_startup=False).
    Für alles, was über ALLE Mitglieder laufen muss (z.B. Timeouts), wird die Liste
    hier einmalig pro Server nachgeladen — danach bleibt sie bis zum Neustart im Cache.
    Der Lock verhindert, dass parallele Requests denselben Server mehrfach laden."""
    if guild.chunked:
        return
    lock = _chunk_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        if guild.chunked:
            return
        try:
            await asyncio.wait_for(guild.chunk(), timeout=10)
        except TimeoutError:
            pass

@register_action("moderation", "list-bans")
async def list_bans(ctx: DashCtx) -> dict:
    guild = ctx.guild
    # Die Bannliste sieht in Discord nur, wer bannen darf — „Server verwalten“ allein reicht nicht
    if not ctx.actor.guild_permissions.ban_members:
        raise DashboardError("dash_err_mod_actor_no_ban")
    # Vorher prüfen statt Discords 403 abzuwarten: Abgelehnte Anfragen zählen gegen die IP des Bots
    if not guild.me.guild_permissions.ban_members:
        raise DashboardError("dash_err_mod_bot_no_ban")
    bans = []
    async for entry in guild.bans(limit=200):
        bans.append({
            "user_id": str(entry.user.id),
            "username": entry.user.name,
            "avatar_url": entry.user.display_avatar.url if entry.user.display_avatar else None,
            "reason": entry.reason,
        })
    return {"bans": bans}

@register_action("moderation", "list-timeouts")
async def list_timeouts(ctx: DashCtx) -> dict:
    guild = ctx.guild
    await ensure_members_cached(guild)
    timeouts = []
    for member in guild.members:
        if member.is_timed_out():
            timeouts.append({
                "user_id": str(member.id),
                "username": member.display_name,
                "avatar_url": member.display_avatar.url if member.display_avatar else None,
                "until": member.timed_out_until.isoformat(),
            })
    return {"timeouts": timeouts}

@register_action("moderation", "unban")
async def unban(ctx: DashCtx) -> dict:
    guild, actor, payload = ctx.guild, ctx.actor, ctx.payload
    user_id = payload.get("user_id")
    if not user_id or not str(user_id).isdigit():
        raise InvalidRequest(f"Ungültige user_id: {user_id!r}")

    # Unban kennt keine Rollen-Hierarchie (der User ist nicht mehr Member) —
    # hier reicht die reine Discord-Berechtigung des Dashboard-Nutzers.
    if not actor.guild_permissions.ban_members:
        raise DashboardError("dash_err_mod_actor_no_ban")
    if not guild.me.guild_permissions.ban_members:
        raise DashboardError("dash_err_mod_bot_no_ban")

    user = discord.Object(id=int(user_id))
    try:
        await guild.unban(user, reason=f"Nexus Dashboard — entbannt von {actor}")
    except discord.NotFound:
        raise DashboardError("dash_err_mod_not_banned") from None
    except discord.Forbidden:
        raise DashboardError("dash_err_mod_bot_no_ban") from None

    return {"user_id": user_id}

@register_action("moderation", "remove-timeout")
async def remove_timeout(ctx: DashCtx) -> dict:
    guild, actor, payload = ctx.guild, ctx.actor, ctx.payload
    user_id = payload.get("user_id")
    if not user_id or not str(user_id).isdigit():
        raise InvalidRequest(f"Ungültige user_id: {user_id!r}")

    member = guild.get_member(int(user_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(user_id))
        except discord.NotFound:
            raise DashboardError("dash_err_mod_member_not_found") from None

    check = can_act_on_member(
        guild, member,
        actor=actor, perms=("moderate_members",), is_timeout=True,
    )
    if not check:
        if check.issue is Issue.ACTOR_HIERARCHY:
            raise DashboardError("dash_err_mod_timeout_hierarchy")
        raise DashboardError("dash_err_mod_timeout_no_perm")

    try:
        await member.timeout(None, reason=f"Nexus Dashboard — Timeout aufgehoben von {actor}")
    except discord.Forbidden:
        raise DashboardError("dash_err_mod_bot_timeout_forbidden") from None

    return {"user_id": user_id}


# ── Verwarnungen ─────────────────────────────────────────────────────────────

MAX_USER_FETCHES = 10   # Moderatoren, die nicht mehr auf dem Server sind: höchstens so viele API-Abfragen


def _iso_utc(value) -> str | None:
    """DB-Zeitstempel kommen ohne Zeitzone zurück — als UTC markieren (wie in overview.py)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


class _UnknownUser:
    """Stellvertreter für Log-Einträge, wenn Discord den User nicht (mehr) kennt."""

    def __init__(self, user_id: int):
        self.id = user_id
        self.mention = f"<@{user_id}>"

    def __str__(self):
        return str(self.id)


async def _resolve_user(guild: discord.Guild, user_id: int, fetched: dict | None = None):
    """Mitglied, sonst User aus dem Cache bzw. per API, sonst None.
    fetched merkt sich API-Ergebnisse innerhalb eines Requests (auch Fehlschläge)."""
    member = guild.get_member(user_id)
    if member is not None:
        return member
    bot = get_bot()
    user = bot.get_user(user_id)
    if user is not None:
        return user
    if fetched is not None:
        if user_id in fetched:
            return fetched[user_id]
        if len(fetched) >= MAX_USER_FETCHES:
            return None
    try:
        user = await bot.fetch_user(user_id)
    except discord.HTTPException:
        user = None
    if fetched is not None:
        fetched[user_id] = user
    return user


@register_action("moderation", "list-warnings")
async def list_warnings(ctx: DashCtx) -> dict:
    guild, actor = ctx.guild, ctx.actor
    if not actor.guild_permissions.moderate_members:   # wie /warnings
        raise DashboardError("dash_err_warn_no_perm_view")
    await ensure_members_cached(guild)
    rows = await db_warnings.get_guild_warnings(guild.id)

    by_user: dict[int, dict] = {}
    fetched: dict[int, discord.User | None] = {}
    for row in rows:   # neueste zuerst → Reihenfolge der Mitglieder = letzte Verwarnung
        entry = by_user.get(row["user_id"])
        if entry is None:
            member = guild.get_member(row["user_id"])
            entry = by_user[row["user_id"]] = {
                "user_id": str(row["user_id"]),
                "username": member.display_name if member else None,
                "avatar_url": member.display_avatar.url if member and member.display_avatar else None,
                "last_at": _iso_utc(row["created_at"]),
                "warnings": [],
            }
        moderator = await _resolve_user(guild, row["moderator_id"], fetched)
        entry["warnings"].append({
            "id": row["id"],
            "reason": row["reason"],
            "moderator_id": str(row["moderator_id"]),
            "moderator_name": getattr(moderator, "display_name", None) or getattr(moderator, "name", None),
            "created_at": _iso_utc(row["created_at"]),
        })

    perms = actor.guild_permissions
    return {
        "members": list(by_user.values()),
        "truncated": len(rows) >= db_warnings.GUILD_WARNINGS_LIMIT,
        "can_remove": perms.moderate_members,
        "can_clear": perms.administrator,
    }


@register_action("moderation", "remove-warning")
async def remove_warning(ctx: DashCtx) -> dict:
    guild, actor = ctx.guild, ctx.actor
    warning_id = parse_id(ctx.payload.get("warning_id"), "Ungültige warning_id")
    if not actor.guild_permissions.moderate_members:   # wie /unwarn
        raise DashboardError("dash_err_warn_no_perm_remove")

    warning = await db_warnings.get_warning(guild.id, warning_id)
    if warning is None or not await db_warnings.remove_warning(warning_id, guild.id):
        raise DashboardError("dash_err_warn_not_found")

    target = await _resolve_user(guild, warning["user_id"]) or _UnknownUser(warning["user_id"])
    lang = await get_lang(guild.id)
    await post_logging(
        get_bot(), guild.id,
        title=lang.get("log_unwarn", "Warning #{id} from {target} was removed.").format(id=warning_id, target=target),
        moderator=actor, target=target, lang=lang, color=discord.Color.green(),
    )
    return {"warning_id": warning_id, "user_id": str(warning["user_id"])}


@register_action("moderation", "clear-warnings")
async def clear_warnings(ctx: DashCtx) -> dict:
    guild, actor = ctx.guild, ctx.actor
    user_id = parse_id(ctx.payload.get("user_id"), "Ungültige user_id")
    if not actor.guild_permissions.administrator:   # wie /clearwarnings
        raise DashboardError("dash_err_warn_no_perm_clear")

    count = await db_warnings.clear_warnings(guild.id, user_id)
    if count == 0:
        raise DashboardError("dash_err_warn_not_found")

    target = await _resolve_user(guild, user_id) or _UnknownUser(user_id)
    lang = await get_lang(guild.id)
    await post_logging(
        get_bot(), guild.id,
        title=lang.get("log_clearwarnings", "All warnings from {target} were cleared. ({count} entries)").format(
            target=target, count=count),
        moderator=actor, target=target, lang=lang, color=discord.Color.green(),
    )
    return {"user_id": str(user_id), "count": count}
