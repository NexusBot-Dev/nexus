"""Eigene Willkommens- und Boost-Nachrichten im Dashboard: welcome/* und boosts/* (list, add-message,
edit-message, delete-message). Beide Bereiche teilen sich die Tabelle greeting_messages (Spalte kind)."""
import asyncio
from .registry import register_action, parse_id, DashCtx, DashboardError
from .access import raise_if_denied
from systems import greeting
from database import db_greetings, db_limits
from systems.premium import is_premium

MAX_LENGTH = 1000

# Dashboard-Modul → (Art in greeting_messages, Limit-Schlüssel)
AREAS = {
    "welcome": ("welcome", "welcome_messages"),
    "boosts": ("boost", "boost_messages"),
}


def _text(payload: dict) -> str:
    text = (payload.get("message") or "").strip()
    if not text:
        raise DashboardError("dash_err_msg_empty")
    if len(text) > MAX_LENGTH:
        raise DashboardError("dash_err_msg_too_long")
    return text


def _register(module: str, kind: str, limit_key: str) -> None:
    @register_action(module, "list")
    async def list_messages(ctx: DashCtx) -> dict:
        messages, limit_free, limit_premium = await asyncio.gather(
            db_greetings.get_messages(ctx.guild_id, kind),
            db_limits.get_limit(ctx.guild_id, limit_key, False),
            db_limits.get_limit(ctx.guild_id, limit_key, True),
        )
        return {
            "messages": [{"id": m["id"], "message": m["message"]} for m in messages],
            "limit_free": limit_free,
            "limit_premium": limit_premium,
        }

    @register_action(module, "add-message")
    async def add_message(ctx: DashCtx) -> dict:
        text = _text(ctx.payload)
        raise_if_denied(ctx, await greeting.can_change_greeting(ctx.guild, ctx.actor, kind))
        count = await db_greetings.count_messages(ctx.guild_id, kind)
        limit = await db_limits.get_limit(ctx.guild_id, limit_key, await is_premium(ctx.guild_id))
        if count >= limit:
            raise DashboardError("dash_err_msg_limit", limit=limit)
        message_id = await db_greetings.add_message(ctx.guild_id, kind, text)
        return {"id": message_id, "message": text}

    @register_action(module, "edit-message")
    async def edit_message(ctx: DashCtx) -> dict:
        message_id = parse_id(ctx.payload.get("message_id"), "message_id wird benötigt")
        text = _text(ctx.payload)
        raise_if_denied(ctx, await greeting.can_change_greeting(ctx.guild, ctx.actor, kind))
        if not await db_greetings.update_message(ctx.guild_id, kind, message_id, text):
            raise DashboardError("dash_err_message_not_found")
        return {"id": message_id, "message": text}

    @register_action(module, "delete-message")
    async def delete_message(ctx: DashCtx) -> dict:
        message_id = parse_id(ctx.payload.get("message_id"), "message_id wird benötigt")
        raise_if_denied(ctx, await greeting.can_change_greeting(ctx.guild, ctx.actor, kind))
        if not await db_greetings.delete_message(ctx.guild_id, kind, message_id):
            raise DashboardError("dash_err_message_not_found")
        return {"id": message_id}


for _module, (_kind, _limit_key) in AREAS.items():
    _register(_module, _kind, _limit_key)
