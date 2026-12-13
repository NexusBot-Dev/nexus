"""Aussehen von Willkommens-, Boost- und Abschiedsnachrichten (greeting_settings) fürs Dashboard."""
from .registry import register_action, DashCtx, DashboardError, InvalidRequest
from .access import raise_if_denied
from database import db_greetings
from systems import greeting
from systems.premium import is_premium

# Felder, die nur für eine Art gelten
_KIND_FIELDS = {"welcome": ("mention_user", "wait_for_rules"), "boost": ("tier_message",), "goodbye": ()}
_ALL_KIND_FIELDS = {"mention_user", "wait_for_rules", "tier_message"}


def _out(style: dict) -> dict:
    return {
        "style": style["style"],
        "title": style["title"],
        "image_url": style["image_url"],
        "color": f"#{style['color']:06X}" if style["color"] is not None else None,
        "mention_user": style["mention_user"],
        "wait_for_rules": style["wait_for_rules"],
        "tier_message": style["tier_message"],
    }


@register_action("greetings", "get-styles")
async def get_styles(ctx: DashCtx) -> dict:
    return {
        "premium": await is_premium(ctx.guild_id),
        "styles": {kind: _out(await db_greetings.get_style(ctx.guild_id, kind)) for kind in db_greetings.KINDS},
    }


@register_action("greetings", "set-style")
async def set_style(ctx: DashCtx) -> dict:
    payload = ctx.payload
    kind = payload.get("kind")
    if kind not in db_greetings.KINDS:
        raise InvalidRequest("kind muss welcome, boost oder goodbye sein")
    raise_if_denied(ctx, await greeting.can_change_greeting(ctx.guild, ctx.actor, kind))

    fields: dict = {}
    if "style" in payload:
        if payload["style"] not in ("embed", "text"):
            raise InvalidRequest("style muss embed oder text sein")
        fields["style"] = payload["style"]

    if "title" in payload:
        title = payload["title"]
        if title is not None and not isinstance(title, str):
            raise InvalidRequest("title muss Text sein")
        title = (title or "").strip() or None
        if title and len(title) > greeting.TITLE_MAX:
            raise DashboardError("dash_err_greeting_title_too_long", max=greeting.TITLE_MAX)
        fields["title"] = title

    if "image_url" in payload:
        image = payload["image_url"]
        if image is not None and not isinstance(image, str):
            raise InvalidRequest("image_url muss Text sein")
        image = (image or "").strip() or None
        if image and not greeting.valid_image_url(image):
            raise DashboardError("dash_err_greeting_image")
        fields["image_url"] = image

    if "color" in payload:
        raw = payload["color"]
        if raw is not None and not isinstance(raw, str):
            raise InvalidRequest("color muss Text sein")
        color = None
        if raw:
            color = greeting.parse_color(raw)
            if color is None:
                raise DashboardError("dash_err_greeting_color")
            if not await is_premium(ctx.guild_id):
                raise DashboardError("dash_err_greeting_color_premium")
        fields["color"] = color

    for name in _ALL_KIND_FIELDS & payload.keys():
        if name not in _KIND_FIELDS[kind]:
            raise InvalidRequest(f"{name} gibt es nur bei einer anderen Art")
        if not isinstance(payload[name], bool):
            raise InvalidRequest(f"{name} muss true oder false sein")
        fields[name] = payload[name]

    return {"kind": kind, **_out(await db_greetings.set_style(ctx.guild_id, kind, **fields))}
