"""Rechte des eingeloggten Users in Channels, für Dashboard-Aktionen (Prüfung: systems/hierarchy.actor_can_use_channel).

Nexus postet und liest im Auftrag des Users — mit eigenen, meist größeren Rechten. Deshalb muss der User das,
was Nexus für ihn tut, im Ziel-Channel auch selbst dürfen."""
import discord

from systems.hierarchy import PermCheck, actor_can_use_channel, issue_text
from .health import hidden_channel_label, plain_mentions
from .registry import DashCtx, RenderedError

POST = ("send_messages",)          # Nexus schreibt dort (Embeds, Giveaways, Panels, Alerts, Begrüßungen …)
READ = ("read_message_history",)   # Nexus liest dort bzw. schickt Logs dorthin


def raise_if_denied(ctx: DashCtx, check: PermCheck) -> None:
    if not check:
        raise RenderedError(plain_mentions(ctx.guild, issue_text(check, ctx.lang), viewer=ctx.actor, lang=ctx.lang))


def require_channel_access(ctx: DashCtx, channel: discord.abc.GuildChannel, perms: tuple[str, ...] = POST) -> None:
    raise_if_denied(ctx, actor_can_use_channel(ctx.actor, channel, *perms))


# ── Kanalnamen in Listen ─────────────────────────────────────────────────────
# Discord zeigt Kanäle ohne „Kanal ansehen“ gar nicht an. Das Dashboard soll ihre Namen (z. B. #mod-intern)
# ebenfalls nicht verraten — die ID bleibt, damit gespeicherte Einstellungen beim Speichern erhalten bleiben.

def can_view(ctx: DashCtx, channel: discord.abc.GuildChannel) -> bool:
    return channel.permissions_for(ctx.actor).view_channel


def hidden_channel_name(ctx: DashCtx) -> str:
    return hidden_channel_label(ctx.lang)


def channel_name(ctx: DashCtx, channel: discord.abc.GuildChannel | None) -> str | None:
    """Name des Kanals, wenn der User ihn sieht, sonst ein Platzhalter. None für gelöschte Kanäle."""
    if channel is None:
        return None
    return channel.name if can_view(ctx, channel) else hidden_channel_name(ctx)
