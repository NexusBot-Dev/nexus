import asyncio
import re
import discord
import logging
from .registry import register_action, parse_id, DashCtx, DashboardError, InvalidRequest, RenderedError
from database import db_ticket_categories, db_ticket_forms, db_ticket_panels, db_tickets, db_limits, db_ticket_settings
from systems.premium import is_premium
from systems.limit_locks import ticket_category_lock
from systems.hierarchy import can_apply_overwrites, can_set_ticket_roles, can_use_channel, issue_text
from .access import POST, READ, raise_if_denied, require_channel_access
from systems.ticket_forms import FIELD_TYPES, LIMITS, FormError, parse_form
from systems.ticket_panel import (PanelError, delete_panel as delete_panel_and_message, import_panel, move_category,
                                  publish_panel, refresh_panel)

log = logging.getLogger(__name__)

# PanelError.code → Übersetzungs-Key
_PANEL_ERRORS = {
    "no_categories": "dash_err_ticket_panel_no_categories",
    "no_channel":    "dash_err_ticket_panel_no_channel",
    "no_permission": "dash_err_ticket_panel_no_permission",
    "not_a_panel":   "dash_err_ticket_panel_not_a_panel",
    "not_found":     "dash_err_ticket_panel_not_found",
}

_MESSAGE_LINK = re.compile(r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)")

@register_action("tickets", "list-categories")
async def list_categories(ctx: DashCtx) -> dict:
    guild, guild_id = ctx.guild, ctx.guild_id
    categories, roles_by_category, premium, limit_free, limit_premium = await asyncio.gather(
        db_ticket_categories.get_categories(guild_id),
        db_ticket_categories.get_category_roles_for_guild(guild_id),
        is_premium(guild_id),
        db_limits.get_limit(guild_id, "ticket_categories", False),
        db_limits.get_limit(guild_id, "ticket_categories", True),
    )

    result = []
    for cat in categories:
        role_ids = roles_by_category.get(cat["id"], [])
        role_names = []
        for rid in role_ids:
            role = guild.get_role(rid)
            role_names.append({"id": str(rid), "name": role.name if role else ctx.lang.get("dash_deleted_role", "(deleted role)")})
        result.append({
            "id": cat["id"],
            "name": cat["name"],
            "role_ids": [str(r) for r in role_ids],
            "roles": role_names,
            "form_id": cat.get("form_id"),
            "panel_id": cat.get("panel_id"),
        })

    return {"categories": result, "limit_free": limit_free, "limit_premium": limit_premium, "premium_active": premium}

def _valid_role_ids(guild: discord.Guild, role_ids: list) -> list[int]:
    """Rollen, die Zugriff auf Tickets bekommen dürfen: keine Integrations-Rollen, nicht @everyone (das
    überschriebe view_channel=False im Ticket). Unbekannte und doppelte IDs fallen weg."""
    valid = []
    for rid in role_ids:
        if not str(rid).isdigit():
            continue
        role = guild.get_role(int(rid))
        if role and not role.managed and not role.is_default() and role.id not in valid:
            valid.append(role.id)
    return valid

@register_action("tickets", "create-category")
async def create_category(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    name = (payload.get("name") or "").strip()
    role_ids = payload.get("role_ids") or []

    if not name or len(name) > 100:
        raise DashboardError("dash_err_ticket_name_invalid")
    if not isinstance(role_ids, list):
        raise InvalidRequest("role_ids muss eine Liste sein")
    # Ohne panel_id: ins Panel, wenn es genau eins gibt (db_ticket_categories.create_category)
    panel_id = None
    if payload.get("panel_id") is not None:
        panel_id = parse_id(payload.get("panel_id"), "Ungültige panel_id")
        if await db_ticket_panels.get_panel(panel_id, guild_id) is None:
            raise DashboardError("dash_err_ticket_panel_not_found")

    # Gesperrt vom Prüfen des Limits bis zum Speichern — sonst legen gleichzeitige Anfragen (auch über
    # /ticket category-add) mehr Kategorien an, als das Limit erlaubt (systems/limit_locks.py)
    valid_role_ids = _valid_role_ids(guild, role_ids)
    if valid_role_ids:   # Die neue Kategorie sieht anfangs nur, wer Admin ist
        raise_if_denied(ctx, can_set_ticket_roles(guild, ctx.actor, None))

    async with ticket_category_lock(guild_id):
        current_count = await db_ticket_categories.get_category_count(guild_id)
        premium = await is_premium(guild_id)
        limit = await db_limits.get_limit(guild_id, "ticket_categories", premium)
        if current_count >= limit:
            raise DashboardError("dash_err_ticket_category_limit", limit=limit)

        bot_member = guild.me
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            bot_member: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, embed_links=True,
                attach_files=True, read_message_history=True, manage_channels=True,
            ),
        }
        check = can_apply_overwrites(guild, overwrites)
        if not check:
            raise RenderedError(issue_text(check, ctx.lang))

        try:
            discord_category = await guild.create_category(
                name=name, overwrites=overwrites, reason="Nexus Dashboard — Kategorie erstellt",
            )
        except discord.Forbidden:
            raise DashboardError("dash_err_missing_manage_channels")
        except discord.HTTPException:
            log.exception("Dashboard: Kategorie erstellen auf %s fehlgeschlagen", guild_id)
            raise DashboardError("dash_err_discord_rejected")

        category_id = await db_ticket_categories.create_category(
            guild_id=guild_id, name=name, category_channel_id=discord_category.id, panel_id=panel_id,
        )
        if valid_role_ids:
            await db_ticket_categories.set_category_roles(category_id, valid_role_ids)

    category = await db_ticket_categories.get_category(category_id, guild_id)
    panel_id = category["panel_id"] if category else None
    await refresh_panel(guild, panel_id)
    return {"id": category_id, "name": name, "panel_id": panel_id}

@register_action("tickets", "rename-category")
async def rename_category(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    category_id = parse_id(payload.get("category_id"), "category_id wird benötigt")
    new_name = (payload.get("name") or "").strip()
    if not new_name or len(new_name) > 100:
        raise DashboardError("dash_err_ticket_name_invalid")

    category = await db_ticket_categories.get_category(category_id, guild_id)
    if category is None:
        raise DashboardError("dash_err_ticket_category_not_found")

    discord_category = guild.get_channel(category["category_channel_id"])
    if discord_category is not None:
        # Vorher prüfen statt Discords 403 abzuwarten: Abgelehnte Anfragen zählen gegen die IP des Bots
        if not can_use_channel(discord_category, "manage_channels"):
            raise DashboardError("dash_err_missing_manage_channels")
        try:
            await discord_category.edit(name=new_name, reason="Nexus Dashboard — umbenannt")
        except discord.Forbidden:
            raise DashboardError("dash_err_missing_manage_channels")
        except discord.HTTPException:
            log.exception("Dashboard: Kategorie umbenennen auf %s fehlgeschlagen", guild_id)
            raise DashboardError("dash_err_discord_rejected")

    await db_ticket_categories.rename_category(category_id, guild_id, new_name)
    await refresh_panel(guild, category.get("panel_id"))
    return {"id": category_id, "name": new_name}

@register_action("tickets", "set-category-roles")
async def set_category_roles(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    category_id = parse_id(payload.get("category_id"), "category_id wird benötigt")
    role_ids = payload.get("role_ids") or []
    if not isinstance(role_ids, list):
        raise InvalidRequest("role_ids muss eine Liste sein")

    category = await db_ticket_categories.get_category(category_id, guild_id)
    if category is None:
        raise DashboardError("dash_err_ticket_category_not_found")

    valid_role_ids = _valid_role_ids(guild, role_ids)
    if set(valid_role_ids) != set(await db_ticket_categories.get_category_roles(category_id)):
        discord_category = guild.get_channel(category["category_channel_id"])
        raise_if_denied(ctx, can_set_ticket_roles(guild, ctx.actor, discord_category))
    role_names = [{"id": str(rid), "name": guild.get_role(rid).name} for rid in valid_role_ids]

    await db_ticket_categories.set_category_roles(category_id, valid_role_ids)
    return {"id": category_id, "roles": role_names}

@register_action("tickets", "delete-category")
async def delete_category(ctx: DashCtx) -> dict:
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    category_id = parse_id(payload.get("category_id"), "category_id wird benötigt")

    category = await db_ticket_categories.get_category(category_id, guild_id)
    if category is None:
        raise DashboardError("dash_err_ticket_category_not_found")

    # Erst nach der Guild-Prüfung — sonst ließe sich über fremde IDs abfragen, ob dort Tickets offen sind
    if await db_tickets.has_open_tickets_for_category(category_id):
        raise DashboardError("dash_err_ticket_category_has_open_tickets")

    discord_category = guild.get_channel(category["category_channel_id"])
    if discord_category is not None:
        if not can_use_channel(discord_category, "manage_channels"):
            raise DashboardError("dash_err_missing_manage_channels")
        try:
            await discord_category.delete(reason="Nexus Dashboard — gelöscht")
        except discord.Forbidden:
            raise DashboardError("dash_err_missing_manage_channels")
        except discord.HTTPException:
            log.exception("Dashboard: Kategorie löschen auf %s fehlgeschlagen", guild_id)
            raise DashboardError("dash_err_discord_rejected")

    await db_ticket_categories.delete_category(category_id, guild_id)
    await refresh_panel(guild, category.get("panel_id"))
    return {"id": category_id}

def visible_tickets(ctx: DashCtx, tickets: list[dict]) -> list[dict]:
    """Nur Tickets, deren Channel der User in Discord sieht. Sonst verriete die Liste, wer gerade z. B. in
    „Beschwerden“ ein Ticket offen hat — auch wenn er für diese Kategorie gar nicht zuständig ist."""
    visible = []
    for t in tickets:
        channel = ctx.guild.get_channel(t["channel_id"])
        if channel is not None and channel.permissions_for(ctx.actor).view_channel:
            visible.append(t)
    return visible

@register_action("tickets", "list-open")
async def list_open(ctx: DashCtx) -> dict:
    guild, guild_id = ctx.guild, ctx.guild_id
    tickets, category_rows = await asyncio.gather(
        db_tickets.get_open_tickets_for_guild(guild_id),
        db_ticket_categories.get_categories(guild_id),
    )
    categories = {c["id"]: c["name"] for c in category_rows}

    result = []
    for t in visible_tickets(ctx, tickets):
        member = guild.get_member(t["user_id"])
        result.append({
            "id": t["id"],
            "ticket_number": t["ticket_number"],
            "status": t["status"],
            "category_name": categories.get(t["category_id"], ctx.lang.get("dash_deleted_category", "(deleted category)")),
            "user_tag": member.display_name if member else ctx.lang.get("dash_unknown_user", "Unknown ({id})").format(id=t["user_id"]),
            "channel_id": str(t["channel_id"]),
        })
    return {"tickets": result}

# ─── Fristen ──────────────────────────────────────────────────────────────────

@register_action("tickets", "get-settings")
async def get_settings(ctx: DashCtx) -> dict:
    """Die zwei Fristen samt erlaubter Werte (die Panels liefert list-panels)."""
    s = await db_ticket_settings.get_ticket_settings(ctx.guild_id)
    return {
        "closure_timeout_hours": s["closure_timeout_hours"],
        "deletion_delay_hours": s["deletion_delay_hours"],
        "closure_options": list(db_ticket_settings.CLOSURE_OPTIONS),
        "deletion_options": list(db_ticket_settings.DELETION_OPTIONS),
    }

@register_action("tickets", "set-timeouts")
async def set_timeouts(ctx: DashCtx) -> dict:
    payload = ctx.payload
    fields = {}
    for key in ("closure_timeout_hours", "deletion_delay_hours"):
        if payload.get(key) is not None:
            try:
                fields[key] = int(payload[key])
            except (TypeError, ValueError):
                raise InvalidRequest(f"Ungültiger Wert für {key}")
    if not fields:
        raise InvalidRequest("Keine Änderung angegeben")
    try:
        s = await db_ticket_settings.update_ticket_settings(ctx.guild_id, **fields)   # prüft die erlaubten Werte
    except ValueError as e:   # Wert nicht in der Auswahl — die Oberfläche bietet nur erlaubte an
        raise InvalidRequest(str(e)) from None
    return {"closure_timeout_hours": s["closure_timeout_hours"], "deletion_delay_hours": s["deletion_delay_hours"]}

# ─── Panels (systems/ticket_panel.py) ─────────────────────────────────────────

def _panel_out(panel: dict) -> dict:
    return {
        "id": panel["id"],
        "name": panel["name"],
        "title": panel["title"],
        "description": panel["description"],
        "mode": panel["mode"],
        "channel_id": str(panel["channel_id"]) if panel.get("channel_id") else None,
        "message_id": str(panel["message_id"]) if panel.get("message_id") else None,
        "category_ids": panel.get("category_ids", []),
    }

def _panel_text(payload: dict) -> dict:
    """Name, Titel, Text und Darstellung aus dem Payload, mit verständlichen Fehlern."""
    name = (payload.get("name") or "").strip()
    title = (payload.get("title") or "").strip()
    description = (payload.get("description") or "").strip()
    mode = payload.get("mode") or "buttons"
    if not name or len(name) > db_ticket_panels.NAME_MAX:
        raise DashboardError("dash_err_ticket_panel_name_invalid", max=db_ticket_panels.NAME_MAX)
    if not title or not description:
        raise DashboardError("dash_err_ticket_panel_text_required")
    if len(title) > db_ticket_panels.TITLE_MAX or len(description) > db_ticket_panels.DESCRIPTION_MAX:
        raise DashboardError("dash_err_ticket_panel_text_too_long")
    if mode not in db_ticket_panels.PANEL_MODES:
        raise InvalidRequest(f"Ungültige Darstellung: {mode!r}")
    return {"name": name, "title": title, "description": description, "mode": mode}

async def _require_panel(ctx: DashCtx) -> dict:
    panel_id = parse_id(ctx.payload.get("panel_id"), "panel_id wird benötigt")
    panel = await db_ticket_panels.get_panel(panel_id, ctx.guild_id)
    if panel is None:
        raise DashboardError("dash_err_ticket_panel_not_found")
    return panel

async def _panel_after(ctx: DashCtx, panel_id: int) -> dict:
    panel = next((p for p in await db_ticket_panels.get_panels(ctx.guild_id) if p["id"] == panel_id), None)
    if panel is None:   # zwischendurch gelöscht
        raise DashboardError("dash_err_ticket_panel_not_found")
    return _panel_out(panel)

def _require_posted_channel_access(ctx: DashCtx, panel: dict) -> None:
    """Die gepostete Panel-Nachricht ändert Nexus mit — der User muss in ihrem Channel selbst schreiben dürfen."""
    posted = ctx.guild.get_channel_or_thread(panel["channel_id"]) if panel.get("channel_id") else None
    if posted is not None:
        require_channel_access(ctx, posted, POST)

@register_action("tickets", "list-panels")
async def list_panels(ctx: DashCtx) -> dict:
    """Panels des Servers mit ihren Kategorien und dem Limit. Endet Premium, bleiben alle bestehen."""
    guild_id = ctx.guild_id
    panels, premium, limit_free, limit_premium = await asyncio.gather(
        db_ticket_panels.get_panels(guild_id),
        is_premium(guild_id),
        db_limits.get_limit(guild_id, "ticket_panels", False),
        db_limits.get_limit(guild_id, "ticket_panels", True),
    )
    return {
        "panels": [_panel_out(p) for p in panels],
        "limit_free": limit_free, "limit_premium": limit_premium, "premium_active": premium,
        "modes": list(db_ticket_panels.PANEL_MODES),
        "limits": {"name": db_ticket_panels.NAME_MAX, "title": db_ticket_panels.TITLE_MAX,
                   "description": db_ticket_panels.DESCRIPTION_MAX},
    }

@register_action("tickets", "save-panel")
async def save_panel(ctx: DashCtx) -> dict:
    """Panel anlegen (ohne panel_id) oder Name, Text und Darstellung ändern. Eine gepostete Nachricht wird
    gleich mit aktualisiert; gepostet wird über post-panel."""
    guild, guild_id, payload = ctx.guild, ctx.guild_id, ctx.payload
    fields = _panel_text(payload)
    if payload.get("panel_id") is None:
        limit = await db_limits.get_limit(guild_id, "ticket_panels", await is_premium(guild_id))
        panel_id = await db_ticket_panels.create_panel(guild_id, limit=limit, **fields)
        if panel_id is None:
            raise DashboardError("dash_err_ticket_panel_limit", limit=limit)
    else:
        panel = await _require_panel(ctx)
        _require_posted_channel_access(ctx, panel)
        panel_id = panel["id"]
        if not await db_ticket_panels.update_panel(panel_id, guild_id, **fields):
            raise DashboardError("dash_err_ticket_panel_not_found")
    await refresh_panel(guild, panel_id)
    return await _panel_after(ctx, panel_id)

@register_action("tickets", "post-panel")
async def post_panel(ctx: DashCtx) -> dict:
    """Panel posten: bearbeitet die gepostete Nachricht, postet sonst neu (die alte wird gelöscht).
    channel_id ist optional, sobald das Panel gepostet ist."""
    guild, payload = ctx.guild, ctx.payload
    panel = await _require_panel(ctx)
    channel_id = payload.get("channel_id")

    channel = None
    if channel_id:
        if not str(channel_id).isdigit():
            raise InvalidRequest(f"Ungültiger Channel: {channel_id!r}")
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            raise DashboardError("dash_err_channel_gone")
        require_channel_access(ctx, channel, POST)
    _require_posted_channel_access(ctx, panel)   # bisherige Nachricht: wird bearbeitet oder gelöscht

    try:
        message, edited = await publish_panel(guild, panel["id"], channel)
    except PanelError as e:
        raise DashboardError(_PANEL_ERRORS.get(e.code, "dash_err_ticket_panel_save_failed")) from None

    return {**await _panel_after(ctx, panel["id"]), "edited": edited}

@register_action("tickets", "delete-panel")
async def delete_panel(ctx: DashCtx) -> dict:
    """Panel löschen, samt geposteter Nachricht. Seine Kategorien erscheinen danach in keinem Panel,
    außer es bleibt genau ein Panel übrig."""
    panel_id = parse_id(ctx.payload.get("panel_id"), "panel_id wird benötigt")
    if not await delete_panel_and_message(ctx.guild, panel_id):
        raise DashboardError("dash_err_ticket_panel_not_found")
    return {"id": panel_id}

@register_action("tickets", "set-category-panel")
async def set_category_panel(ctx: DashCtx) -> dict:
    """Kategorie einem Panel zuordnen; panel_id null: keinem (sie erscheint dann nirgends)."""
    guild_id, payload = ctx.guild_id, ctx.payload
    category_id = parse_id(payload.get("category_id"), "category_id wird benötigt")
    panel_id = None if payload.get("panel_id") is None else parse_id(payload.get("panel_id"), "Ungültige panel_id")

    if await db_ticket_categories.get_category(category_id, guild_id) is None:
        raise DashboardError("dash_err_ticket_category_not_found")
    if panel_id is not None and await db_ticket_panels.get_panel(panel_id, guild_id) is None:
        raise DashboardError("dash_err_ticket_panel_not_found")
    if not await move_category(ctx.guild, category_id, panel_id):
        raise DashboardError("dash_err_ticket_category_not_found")   # zwischendurch gelöscht
    return {"category_id": category_id, "panel_id": panel_id}

@register_action("tickets", "import-panel")
async def import_panel_from_link(ctx: DashCtx) -> dict:
    """Eine gepostete Panel-Nachricht per Nachrichtenlink übernehmen (Rechtsklick → Nachrichtenlink kopieren).
    panel_id: Ziel-Panel; fehlt es, entsteht ein neues Panel (Limit). Die Rückfrage vor dem Löschen der
    bisherigen Nachricht des Ziel-Panels stellt die Oberfläche."""
    guild = ctx.guild
    panel_id = None
    if ctx.payload.get("panel_id") is not None:
        panel = await _require_panel(ctx)
        _require_posted_channel_access(ctx, panel)   # die bisherige Nachricht dieses Panels wird gelöscht
        panel_id = panel["id"]
    match = _MESSAGE_LINK.search(str(ctx.payload.get("link") or ""))
    if match is None:
        raise DashboardError("dash_err_ticket_invalid_link")
    link_guild_id, channel_id, message_id = (int(x) for x in match.groups())
    if link_guild_id != guild.id:
        raise DashboardError("dash_err_ticket_link_other_server")

    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        raise DashboardError("dash_err_channel_gone")
    require_channel_access(ctx, channel, READ)   # sonst ließe sich über Nexus in fremde Channels schauen
    if not can_use_channel(channel, "read_message_history"):
        raise DashboardError("dash_err_message_no_access")
    try:
        message = await channel.fetch_message(message_id)
    except discord.NotFound:
        raise DashboardError("dash_err_message_not_found") from None
    except discord.Forbidden:
        raise DashboardError("dash_err_message_no_access") from None

    try:
        panel_id = await import_panel(guild, message, guild.me.id, panel_id)
    except PanelError as e:
        if e.code == "limit":
            limit = await db_limits.get_limit(guild.id, "ticket_panels", await is_premium(guild.id))
            raise DashboardError("dash_err_ticket_panel_limit", limit=limit) from None
        raise DashboardError(_PANEL_ERRORS.get(e.code, "dash_err_ticket_panel_import_failed")) from None

    return await _panel_after(ctx, panel_id)

# ─── Formulare (Fragen beim Öffnen eines Tickets, systems/ticket_forms.py) ─────────────────────────

@register_action("tickets", "list-forms")
async def list_forms(ctx: DashCtx) -> dict:
    """Formulare des Servers mit Limit und den Grenzen von Discord für den Editor."""
    guild_id = ctx.guild_id
    forms, premium, limit_free, limit_premium = await asyncio.gather(
        db_ticket_forms.get_forms(guild_id),
        is_premium(guild_id),
        db_limits.get_limit(guild_id, "ticket_forms", False),
        db_limits.get_limit(guild_id, "ticket_forms", True),
    )
    return {
        "forms": [
            {"id": f["id"], "name": f["name"], "title": f["title"], "field_count": f["field_count"],
             "category_ids": f["category_ids"]}
            for f in forms
        ],
        "limit_free": limit_free, "limit_premium": limit_premium, "premium_active": premium,
        "field_types": list(FIELD_TYPES), "limits": LIMITS,
    }

@register_action("tickets", "get-form")
async def get_form(ctx: DashCtx) -> dict:
    form_id = parse_id(ctx.payload.get("form_id"), "form_id wird benötigt")
    form = await db_ticket_forms.get_form(form_id, ctx.guild_id)
    if form is None:
        raise DashboardError("dash_err_ticket_form_not_found")
    return form

@register_action("tickets", "save-form")
async def save_form(ctx: DashCtx) -> dict:
    """Formular anlegen (ohne form_id) oder komplett ersetzen. Endet Premium, laufen bestehende Formulare
    weiter und lassen sich bearbeiten; nur neue gibt es erst wieder unter dem Limit."""
    guild_id, payload = ctx.guild_id, ctx.payload
    try:
        name, title, fields = parse_form(payload)
    except FormError as e:
        raise DashboardError(e.key, **e.params) from None

    if payload.get("form_id") is None:
        limit = await db_limits.get_limit(guild_id, "ticket_forms", await is_premium(guild_id))
        form_id = await db_ticket_forms.create_form(guild_id, name, title, fields, limit)
        if form_id is None:
            raise DashboardError("dash_err_ticket_form_limit", limit=limit)
    else:
        form_id = parse_id(payload.get("form_id"), "Ungültige form_id")
        if not await db_ticket_forms.update_form(form_id, guild_id, name, title, fields):
            raise DashboardError("dash_err_ticket_form_not_found")
    return await db_ticket_forms.get_form(form_id, guild_id)

@register_action("tickets", "delete-form")
async def delete_form(ctx: DashCtx) -> dict:
    form_id = parse_id(ctx.payload.get("form_id"), "form_id wird benötigt")
    if not await db_ticket_forms.delete_form(form_id, ctx.guild_id):
        raise DashboardError("dash_err_ticket_form_not_found")
    return {"id": form_id}

@register_action("tickets", "set-category-form")
async def set_category_form(ctx: DashCtx) -> dict:
    """Formular einer Ticket-Kategorie zuweisen; form_id null: wieder die Standardfrage."""
    guild_id, payload = ctx.guild_id, ctx.payload
    category_id = parse_id(payload.get("category_id"), "category_id wird benötigt")
    form_id = None if payload.get("form_id") is None else parse_id(payload.get("form_id"), "Ungültige form_id")

    if await db_ticket_categories.get_category(category_id, guild_id) is None:
        raise DashboardError("dash_err_ticket_category_not_found")
    if form_id is not None and await db_ticket_forms.get_form(form_id, guild_id) is None:
        raise DashboardError("dash_err_ticket_form_not_found")
    if not await db_ticket_forms.set_category_form(category_id, guild_id, form_id):
        raise DashboardError("dash_err_ticket_category_not_found")   # zwischendurch gelöscht
    return {"category_id": category_id, "form_id": form_id}
