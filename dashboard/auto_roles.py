from .registry import register_action, DashCtx, DashboardError, InvalidRequest, RenderedError
from .health import plain_mentions
from database import db_auto_roles
from systems import auto_roles
from systems.hierarchy import issue_text


@register_action("auto_roles", "get")
async def get_auto_roles(ctx: DashCtx) -> dict:
    guild = ctx.guild
    stored = await db_auto_roles.get_all(ctx.guild_id)
    limit, free, premium = await auto_roles.limits(ctx.guild_id)
    return {
        # In Discord gelöschte Rollen nicht anzeigen (on_guild_role_delete räumt sie sonst auf)
        **{target: [str(rid) for rid in ids if guild.get_role(rid)] for target, ids in stored.items()},
        "limit": limit, "limit_free": free, "limit_premium": premium,
    }


@register_action("auto_roles", "set")
async def set_auto_roles(ctx: DashCtx) -> dict:
    guild, payload = ctx.guild, ctx.payload
    target = payload.get("target")
    raw = payload.get("role_ids")
    if target not in db_auto_roles.TARGETS:
        raise InvalidRequest(f"Ungültiges Ziel: {target!r}")
    if not isinstance(raw, list) or not all(isinstance(i, str) and i.isascii() and i.isdigit() for i in raw):
        raise InvalidRequest("role_ids muss eine Liste gültiger IDs sein")

    ids = list(dict.fromkeys(int(i) for i in raw))
    limit, _free, _premium = await auto_roles.limits(ctx.guild_id)
    if len(ids) > limit:
        raise DashboardError("dash_err_auto_roles_limit", max=limit)

    roles = []
    for rid in ids:
        role = guild.get_role(rid)
        if role is None:
            raise DashboardError("dash_err_role_gone")
        roles.append(role)

    stored = await db_auto_roles.get_role_ids(ctx.guild_id, target)
    # Im Dashboard kommt jede Rolle einzeln dazu: eine abgelehnte Rolle lehnt die Änderung ab (mit Grund)
    _valid, issues = auto_roles.split_new_roles(guild, ctx.actor, roles, stored)
    if issues:
        raise RenderedError(plain_mentions(guild, issue_text(issues[0], ctx.lang), viewer=ctx.actor, lang=ctx.lang))

    await db_auto_roles.set_role_ids(ctx.guild_id, target, ids)
    return {"target": target, "role_ids": [str(rid) for rid in ids]}
