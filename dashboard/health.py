import hashlib
import re

import discord

from database import db_settings
from dashboard.registry import register_action, DashCtx, InvalidRequest
from systems.health_checks import GuildIssue, get_guild_issues

_ROLE_MENTION = re.compile(r"<@&(\d+)>")
_CHANNEL_MENTION = re.compile(r"<#(\d+)>")
_ISSUE_KEY = re.compile(r"^[0-9a-f]{32}$")


def hidden_channel_label(lang: dict[str, str]) -> str:
    """Platzhalter statt des Namens eines Kanals, den der eingeloggte User nicht sehen darf."""
    return lang.get("dash_hidden_channel", "(hidden channel)")


def plain_mentions(guild: discord.Guild, text: str, *, viewer: discord.Member, lang: dict[str, str]) -> str:
    """Discord-Mentions (<@&id>, <#id>) sind im Browser nur Rohtext —
    fürs Dashboard in lesbare Namen umwandeln. Kanäle, die `viewer` in Discord nicht sehen darf,
    bekommen den Platzhalter: Sonst verriete z. B. eine Fehlermeldung den Namen von #mod-intern."""
    def role(m):
        r = guild.get_role(int(m[1]))
        return f"@{r.name}" if r else "@deleted-role"

    def channel(m):
        c = guild.get_channel(int(m[1]))
        if c is None:
            return "#deleted-channel"
        return f"#{c.name}" if c.permissions_for(viewer).view_channel else f"#{hidden_channel_label(lang)}"

    return _CHANNEL_MENTION.sub(channel, _ROLE_MENTION.sub(role, text))


def issue_key(issue: GuildIssue) -> str:
    """Kennung fürs „Gelesen“: Hash der sprachunabhängigen Kennung (feste Länge für die DB)."""
    return hashlib.sha256(issue.key.encode()).hexdigest()[:32]


async def _issues_response(ctx: DashCtx) -> dict:
    """Aktuelle Probleme mit Kennung und „Gelesen“-Status. Ausgeblendete Probleme, die es nicht mehr gibt
    (behoben), werden dabei vergessen — tauchen sie später wieder auf, erscheinen sie wieder."""
    guild, guild_id = ctx.guild, ctx.guild_id
    settings = await db_settings.get_guild(guild_id) or {}
    issues = await get_guild_issues(guild, settings, ctx.lang)

    keyed = [(issue_key(i), i) for i in issues]
    dismissed = await db_settings.get_dismissed_issues(guild_id)
    await db_settings.restore_issues(guild_id, dismissed - {key for key, _ in keyed})

    return {
        "issues": [
            {
                "key": key,
                "section": i.section,
                "severity": i.severity,
                "text": plain_mentions(guild, i.text, viewer=ctx.actor, lang=ctx.lang),
                "dismissed": key in dismissed,
            }
            for key, i in keyed
        ],
    }


def _payload_key(ctx: DashCtx) -> str:
    key = ctx.payload.get("key")
    if not isinstance(key, str) or not _ISSUE_KEY.match(key):
        raise InvalidRequest(f"Ungültige Hinweis-Kennung: {key!r}")
    return key


@register_action("guild", "health-issues")
async def get_health_issues(ctx: DashCtx) -> dict:
    """Dieselben strukturierten Probleme wie /diagnose — als JSON fürs
    Notifications-Dropdown im Dashboard statt als Discord-Embed."""
    return await _issues_response(ctx)


@register_action("guild", "health-dismiss")
async def dismiss_health_issue(ctx: DashCtx) -> dict:
    """„Gelesen“: Hinweis für den ganzen Server ausblenden, bis sich das Problem ändert.
    Ist das Problem inzwischen behoben, passiert nichts — die Antwort enthält dann einfach den neuen Stand."""
    key = _payload_key(ctx)
    current = await _issues_response(ctx)
    if any(i["key"] == key for i in current["issues"]):
        await db_settings.dismiss_issue(ctx.guild_id, key)
        for i in current["issues"]:
            if i["key"] == key:
                i["dismissed"] = True
    return current


@register_action("guild", "health-restore")
async def restore_health_issue(ctx: DashCtx) -> dict:
    """„Wieder anzeigen“."""
    key = _payload_key(ctx)
    await db_settings.restore_issues(ctx.guild_id, {key})
    return await _issues_response(ctx)
