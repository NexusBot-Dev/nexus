import asyncio
import logging
import discord
from zoneinfo import ZoneInfo
from datetime import datetime, UTC
from .registry import register_action, get_bot, parse_id, DashCtx, DashboardError
from database import db_embeds, db_settings, db_limits
from systems.premium import is_premium
from systems.embed_posts import build_embed, track_post, refresh_posts
from systems.hierarchy import can_use_channel
from .access import require_channel_access

log = logging.getLogger(__name__)

async def _ensure_active(guild_id: int, embed_id: int) -> None:
    premium = await is_premium(guild_id)
    limit = await db_limits.get_limit(guild_id, "saved_embeds", premium)
    if not await db_embeds.is_embed_active(embed_id, guild_id, limit):
        raise DashboardError("dash_err_embed_inactive")

@register_action("embeds", "list")
async def list_embeds(ctx: DashCtx) -> dict:
    guild_id = ctx.guild_id
    embeds, premium, limit_free, limit_premium = await asyncio.gather(
        db_embeds.get_embeds(guild_id),
        is_premium(guild_id),
        db_limits.get_limit(guild_id, "saved_embeds", False),
        db_limits.get_limit(guild_id, "saved_embeds", True),
    )
    return {
        "embeds": [
            {
                "id": e["id"],
                "name": e["name"],
                "title": e["title"],
                "description": e["description"],
                "channel_id": str(e["channel_id"]) if e["channel_id"] else None,
                "scheduled_at": e["scheduled_at"].isoformat() + "Z" if e["scheduled_at"] else None,
            }
            for e in embeds
        ],
        "limit_free": limit_free,
        "limit_premium": limit_premium,
        "premium_active": premium,
    }

@register_action("embeds", "add")
async def add_embed(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    name = (payload.get("name") or "").strip()
    title = (payload.get("title") or "").strip()
    description = (payload.get("description") or "").strip()
    channel_id = payload.get("channel_id")

    if not name or not description:
        raise DashboardError("dash_err_embed_name_content_required")
    if len(title) > 256:
        raise DashboardError("dash_err_embed_title_too_long")
    if len(description) > 4000:
        raise DashboardError("dash_err_embed_content_too_long")
    channel_id = parse_id(channel_id, "Gültiger Channel wird benötigt")

    channel = guild.get_channel(channel_id)
    if channel is None:
        raise DashboardError("dash_err_channel_gone")
    require_channel_access(ctx, channel)

    if not await db_embeds.can_save_embed(guild_id):
        premium = await is_premium(guild_id)
        limit = await db_limits.get_limit(guild_id, "saved_embeds", premium)
        raise DashboardError("dash_err_embed_limit", limit=limit)

    color = await db_settings.get_color(guild_id)
    embed_id = await db_embeds.save_embed(
        guild_id=guild_id, name=name, title=title, description=description,
        color=color, channel_id=channel_id,
    )
    return {"id": embed_id, "name": name, "title": title, "description": description, "channel_id": str(channel_id)}

@register_action("embeds", "edit")
async def edit_embed(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    embed_id = parse_id(payload.get("embed_id"), "embed_id wird benötigt")
    title = (payload.get("title") or "").strip()
    description = (payload.get("description") or "").strip()
    channel_id = payload.get("channel_id")

    if not description:
        raise DashboardError("dash_err_embed_content_required")
    if len(title) > 256:
        raise DashboardError("dash_err_embed_title_too_long")
    if len(description) > 4000:
        raise DashboardError("dash_err_embed_content_too_long")

    existing = await db_embeds.get_embed(embed_id, guild_id)
    if existing is None:
        raise DashboardError("dash_err_embed_not_found")

    bot = get_bot()
    # Wird kein Channel mitgeschickt, bleibt der gespeicherte erhalten (statt auf NULL zu fallen)
    channel_id_int = existing["channel_id"]
    if channel_id not in (None, ""):
        channel_id_int = parse_id(channel_id, "Ungültiger Channel")
        if guild.get_channel(channel_id_int) is None:
            raise DashboardError("dash_err_channel_gone")

    # Bearbeiten ändert auch die schon geposteten Nachrichten: Der User muss in allen betroffenen Channels selbst
    # schreiben dürfen — sonst ließe sich so z. B. eine Ankündigung umschreiben, die ein Admin gepostet hat
    for target_id in sorted({channel_id_int, *(p["channel_id"] for p in await db_embeds.get_posts(embed_id, guild_id))}):
        if target_id and (target := guild.get_channel_or_thread(target_id)) is not None:
            require_channel_access(ctx, target)

    updated = await db_embeds.update_embed(embed_id, guild_id, title, description, channel_id_int)
    if not updated:
        raise DashboardError("dash_err_embed_not_found")

    # Bereits gepostete Nachrichten mitziehen
    refreshed = await refresh_posts(bot, guild_id, {"id": embed_id, "title": title, "description": description})
    return {
        "id": embed_id,
        "posts_updated": refreshed.updated,
        "posts_removed": refreshed.removed,
        "posts_failed": refreshed.failed,
    }

@register_action("embeds", "delete")
async def delete_embed(ctx: DashCtx) -> dict:
    guild_id, payload = ctx.guild_id, ctx.payload
    embed_id = parse_id(payload.get("embed_id"), "embed_id wird benötigt")
    deleted = await db_embeds.delete_embed(embed_id, guild_id)
    if not deleted:
        raise DashboardError("dash_err_embed_not_found")
    return {"id": embed_id}

@register_action("embeds", "post-now")
async def post_now(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    embed_id = parse_id(payload.get("embed_id"), "embed_id wird benötigt")

    embed_data = await db_embeds.get_embed(embed_id, guild_id)
    if embed_data is None:
        raise DashboardError("dash_err_embed_not_found")
    await _ensure_active(guild_id, embed_id)
    if not embed_data.get("channel_id"):
        raise DashboardError("dash_err_embed_no_channel")

    channel = guild.get_channel(embed_data["channel_id"])
    if channel is None:
        raise DashboardError("dash_err_channel_gone")
    require_channel_access(ctx, channel)
    # Vorher prüfen statt Discords 403 abzuwarten: Abgelehnte Anfragen zählen gegen die IP des Bots
    if not can_use_channel(channel, "send_messages", "embed_links"):
        raise DashboardError("dash_err_no_post_permission")

    color = await db_settings.get_color(guild_id)
    discord_embed = build_embed(embed_data["title"], embed_data["description"], color)

    try:
        message = await channel.send(embed=discord_embed)
    except discord.Forbidden:
        raise DashboardError("dash_err_no_post_permission") from None
    except discord.HTTPException:
        log.exception("Dashboard: Embed %s auf %s konnte nicht gepostet werden", embed_id, guild_id)
        raise DashboardError("dash_err_discord_rejected") from None

    # Wie beim Posten über /embed merken, damit spätere Edits die Nachricht mitziehen
    await track_post(embed_data["id"], message)
    return {"id": embed_id, "message_id": str(message.id)}

@register_action("embeds", "schedule")
async def schedule_embed(ctx: DashCtx) -> dict:
    guild_id, payload = ctx.guild_id, ctx.payload
    if not await is_premium(guild_id):
        raise DashboardError("dash_err_embed_schedule_premium")

    embed_id = parse_id(payload.get("embed_id"), "embed_id wird benötigt")
    scheduled_at_iso = payload.get("scheduled_at")
    if not scheduled_at_iso:   # leeres Datumsfeld in der Oberfläche
        raise DashboardError("dash_err_embed_invalid_date")
    await _ensure_active(guild_id, embed_id)
    # Geplant postet Nexus später von selbst — geprüft wird jetzt, beim Planen
    embed_data = await db_embeds.get_embed(embed_id, guild_id)
    channel = ctx.guild.get_channel(embed_data["channel_id"]) if embed_data and embed_data.get("channel_id") else None
    if channel is not None:
        require_channel_access(ctx, channel)

    try:
        tz_name = await db_settings.get_timezone(guild_id)
        local_tz = ZoneInfo(tz_name)
        scheduled_local = datetime.fromisoformat(scheduled_at_iso).replace(tzinfo=local_tz)
    except (ValueError, KeyError, TypeError):
        raise DashboardError("dash_err_embed_invalid_date") from None

    if scheduled_local < datetime.now(local_tz):
        raise DashboardError("dash_err_embed_time_in_past")

    scheduled_utc = scheduled_local.astimezone(UTC).replace(tzinfo=None)
    updated = await db_embeds.set_schedule(embed_id, guild_id, scheduled_utc)
    if not updated:
        raise DashboardError("dash_err_embed_not_found")

    return {"id": embed_id, "scheduled_at": scheduled_utc.isoformat() + "Z"}  # wie in "list": naive UTC + "Z"

@register_action("embeds", "unschedule")
async def unschedule_embed(ctx: DashCtx) -> dict:
    guild_id, payload = ctx.guild_id, ctx.payload
    embed_id = parse_id(payload.get("embed_id"), "embed_id wird benötigt")
    updated = await db_embeds.set_schedule(embed_id, guild_id, None)
    if not updated:
        raise DashboardError("dash_err_embed_not_found")
    return {"id": embed_id}
