import logging
import discord
from datetime import datetime, timedelta, UTC
from discord import app_commands
from discord.ext import commands
from config import NEXUS_COLOR, settings
from emojis import NexusEmojis
from database import db_support, db_settings, db_greetings, db_stream_alerts, db_automod, db_reaction_roles, db_honeypot, db_ticket_categories, db_tickets, db_levels
from systems.premium import get_premium_info, grant_premium_until, PremiumInfo
from cogs.utils import get_user_lang
from systems.ui import error_msg

_PREMIUM_SOURCE_LABELS = {
    "discord": "Discord subscription",
    "gift": "Early Bird",
    "manual": "Support gesture",
}

def _ch(guild: discord.Guild, channel_id: int | None) -> str:
    """Channel-Name statt Erwähnung: Erwähnungen lösen im Support-Server nicht auf."""
    channel = guild.get_channel(channel_id) if channel_id else None
    return f"`#{channel.name}`" if channel else f"`{channel_id}` (missing)" if channel_id else "—"

def _role(guild: discord.Guild, role_id: int) -> str:
    role = guild.get_role(role_id)
    return f"`@{role.name}`" if role else f"`{role_id}` (deleted)"

def _format_premium(info: PremiumInfo | None) -> str:
    """Baut den Premium-Status für guild_info: Quelle + Ablauf."""
    if info is None:
        return f"{NexusEmojis.OFF} No"
    source = _PREMIUM_SOURCE_LABELS.get(info.source, info.source)
    if info.expires_at is None:
        until = "unlimited"
    else:
        until = f"until {discord.utils.format_dt(info.expires_at, 'D')}"
    if info.active:
        return f"{NexusEmojis.CHECKMARK} Yes — {source}, {until}"
    return f"{NexusEmojis.OFF} No — {source} expired ({discord.utils.format_dt(info.expires_at, 'D')})"

def _state(enabled: bool) -> str:
    return f"{NexusEmojis.CHECKMARK} Active" if enabled else f"{NexusEmojis.OFF} Disabled"

def _channel_status(guild: discord.Guild, channel_id: int | None) -> str:
    """Baut den Standard-Textbaustein 'Channel — Can send: ja/nein' für einen konfigurierten Kanal."""
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        return f"{NexusEmojis.WARNING} No channel configured"
    can_send = channel.permissions_for(guild.me).send_messages
    return f"#{channel.name} — Can send: {NexusEmojis.CHECKMARK if can_send else NexusEmojis.OFF}"

async def _format_welcome(guild: discord.Guild, guild_id: int) -> discord.Embed:
    settings = await db_settings.get_guild(guild_id)
    welcome_status = _channel_status(guild, settings.get("welcome_channel_id") if settings else None)
    goodbye_enabled = bool(settings.get("goodbye_enabled")) if settings else False
    goodbye_status = _channel_status(guild, settings.get("goodbye_channel_id") if settings else None)

    embed = discord.Embed(title=f"👋 Welcome / Goodbye — {guild.name}", color=NEXUS_COLOR)
    embed.add_field(name="Welcome", value=welcome_status, inline=False)
    embed.add_field(
        name="Goodbye",
        value=f"{_state(goodbye_enabled)} — {goodbye_status}",
        inline=False,
    )
    return embed

async def _format_boosts(guild: discord.Guild, guild_id: int) -> discord.Embed:
    messages = await db_greetings.get_messages(guild_id, "boost")
    embed = discord.Embed(title=f"{NexusEmojis.Modules.BOOST} Boost Messages — {guild.name}", color=NEXUS_COLOR)
    if not messages:
        embed.description = "No boost messages configured."
    else:
        embed.description = f"**{len(messages)}** configured message(s)."
        for m in messages[:5]:
            embed.add_field(name=f"ID {m['id']}", value=m["message"][:100], inline=False)
    return embed

async def _format_stream_alerts(guild: discord.Guild, guild_id: int) -> discord.Embed:
    subs = await db_stream_alerts.get_subscriptions_for_guild(guild_id)
    embed = discord.Embed(title=f"{NexusEmojis.Modules.BROADCAST} Stream Alerts — {guild.name}", color=NEXUS_COLOR)
    if not subs:
        embed.description = "No stream alerts configured."
    else:
        for platform in ("twitch", "kick", "youtube"):
            entries = [s for s in subs if s["platform"] == platform]
            if not entries:
                continue
            lines = [f"• **{s['streamer_name']}** → {_ch(guild, s['channel_id'])}" for s in entries]
            embed.add_field(name=platform.capitalize(), value="\n".join(lines), inline=False)
    return embed

async def _format_automod(guild: discord.Guild, guild_id: int) -> discord.Embed:
    antinuke_enabled = bool(await db_automod.get_antinuke(guild_id))
    settings = await db_settings.get_guild(guild_id) or {}
    hp_channel = settings.get("honeypot_channel_id")
    hp = await db_honeypot.get_honeypot_settings(guild_id)

    embed = discord.Embed(title=f"🛡️ AutoMod — {guild.name}", color=NEXUS_COLOR)
    embed.add_field(name="Anti-Nuke", value=_state(antinuke_enabled), inline=False)
    honeypot = _state(bool(hp_channel))
    if hp_channel:
        honeypot += (
            f" — {_ch(guild, hp_channel)} · members: {hp['punish_members']} · bots: {hp['punish_bots']}"
            f" · {hp['timeout_days']} days timeout · {hp['catches']:,} caught"
        )
    embed.add_field(name="Honeypot", value=honeypot, inline=False)
    return embed

async def _format_reaction_roles(guild: discord.Guild, guild_id: int) -> discord.Embed:
    groups = await db_reaction_roles.get_groups(guild_id)
    messages = await db_reaction_roles.get_all_panels(guild_id)
    embed = discord.Embed(title=f"🎭 Reaction Roles — {guild.name}", color=NEXUS_COLOR)
    if not groups and not messages:
        embed.description = "No reaction roles configured."
    else:
        embed.description = f"**{len(groups)}** group(s), **{len(messages)}** message(s)."
        for m in messages[:5]:
            embed.add_field(
                name=m["title"] or f"Message {m['message_id']}",
                value=_ch(guild, m["channel_id"]),
                inline=False,
            )
    return embed

async def _format_levels(guild: discord.Guild, guild_id: int) -> discord.Embed:
    cfg = await db_levels.get_levels_settings(guild_id)
    roles = await db_levels.get_all_level_roles(guild_id)
    excluded = await db_levels.get_excluded_channels(guild_id)

    embed = discord.Embed(title=f"📈 Levels — {guild.name}", color=NEXUS_COLOR)
    embed.add_field(
        name="XP per message",
        value=f"{cfg.get('xp_min')}–{cfg.get('xp_max')} · Cooldown: {cfg.get('cooldown')}",
        inline=False,
    )
    levelup = cfg.get("levelup_channel_id")
    embed.add_field(
        name="Level-up channel",
        value=_channel_status(guild, levelup) if levelup else "Default (channel of the message, deleted after 30s)",
        inline=False,
    )

    if roles:
        lines = []
        for r in roles[:10]:
            role = guild.get_role(int(r["role_id"]))
            if role is None:
                issue = f" {NexusEmojis.WARNING} deleted"
            elif role >= guild.me.top_role:
                issue = f" {NexusEmojis.WARNING} above Nexus"
            else:
                issue = ""
            lines.append(f"Level {r['level']}: {_role(guild, int(r['role_id']))}{issue}")
        if len(roles) > 10:
            lines.append(f"… and {len(roles) - 10} more")
        embed.add_field(name=f"Level roles ({len(roles)})", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Level roles", value="None", inline=False)

    if excluded:
        shown = ", ".join(_ch(guild, cid) for cid in sorted(excluded)[:10])
        embed.add_field(name=f"Channels without XP ({len(excluded)})", value=shown, inline=False)

    if imported := cfg.get("mee6_imported_at"):
        embed.add_field(name="MEE6 import", value=f"Done on {discord.utils.format_dt(imported.replace(tzinfo=UTC), 'D')}", inline=False)
    return embed


async def _format_tickets(guild: discord.Guild, guild_id: int) -> discord.Embed:
    categories = await db_ticket_categories.get_categories(guild_id)
    open_tickets = await db_tickets.get_open_tickets_for_guild(guild_id)
    settings = await db_settings.get_guild(guild_id) or {}

    embed = discord.Embed(title=f"{NexusEmojis.Modules.TICKET} Tickets — {guild.name}", color=NEXUS_COLOR)
    log_id = settings.get("ticket_log_channel_id") or settings.get("log_channel_id")
    embed.add_field(name="Transcript log", value=_channel_status(guild, log_id), inline=False)

    if not categories:
        embed.description = "No ticket categories configured."
        return embed

    embed.description = f"**{len(categories)}** categor(y/ies), **{len(open_tickets)}** open ticket(s)."
    for cat in categories[:10]:
        discord_cat = guild.get_channel(cat["category_channel_id"])
        if discord_cat is None:
            status = f"{NexusEmojis.WARNING} Discord category missing"
        else:
            perms = discord_cat.permissions_for(guild.me)
            ok = perms.view_channel and perms.manage_channels
            status = f"{_ch(guild, discord_cat.id)} — Can create channels: {NexusEmojis.CHECKMARK if ok else NexusEmojis.OFF}"
        role_ids = await db_ticket_categories.get_category_roles(cat["id"])
        roles = ", ".join(_role(guild, rid) for rid in role_ids) or "Admins only"
        open_n = sum(1 for t in open_tickets if t["category_id"] == cat["id"])
        embed.add_field(name=cat["name"], value=f"{status}\nRoles: {roles}\nOpen: {open_n}", inline=False)
    return embed

MODULE_CONFIG_FORMATTERS = {
    "welcome": _format_welcome,
    "boosts": _format_boosts,
    "stream_alerts": _format_stream_alerts,
    "automod": _format_automod,
    "reaction_roles": _format_reaction_roles,
    "levels": _format_levels,
    "tickets": _format_tickets,
}

log = logging.getLogger(__name__)

MAX_GRANT_DAYS = 14   # Kulanz-Premium durch den Support, bewusst knapp gehalten

def support_access_required():
    """Ersetzt jede Nutzereingabe einer guild_id: leitet sie ausschließlich aus
    dem verifizierten Channel ab. Sendet bei fehlendem Zugriff selbst eine
    ephemerale Fehlermeldung, statt eine CheckFailure zu werfen."""
    async def predicate(interaction: discord.Interaction) -> bool:
        access = await db_support.get_access(interaction.channel_id)
        if access is None:
            lang = get_user_lang(interaction)
            await interaction.response.send_message(
                error_msg(lang.get(
                    "support_no_access",
                    "This channel has no verified support access. Use `/verify-pin` first.",
                )),
                ephemeral=True,
            )
            return False
        interaction.extras["support_guild_id"] = access["guild_id"]
        return True
    return app_commands.check(predicate)

# Discord braucht den Server schon beim Registrieren der Befehle — gelesen beim Laden des Cogs (nach dem Start)
SUPPORT_GUILD = settings().support_guild_id


class Support(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ─── Zugriff ─────────────────────────────────────────────────────────────

    @app_commands.command(name="verify-pin", description=app_commands.locale_str("cmd_verify_pin_desc"))
    @app_commands.guilds(SUPPORT_GUILD)
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(pin=app_commands.locale_str("cmd_verify_pin_param_desc"))
    async def verify_pin(self, interaction: discord.Interaction, pin: str):
        guild_id = await db_support.verify_pin(pin, interaction.channel_id, interaction.user.id)

        if guild_id is None:
            lang = get_user_lang(interaction)
            await interaction.response.send_message(
                error_msg(lang.get("support_invalid_pin", "Invalid or expired PIN.")),
                ephemeral=True,
            )
            return

        guild = self.bot.get_guild(guild_id)
        guild_name = guild.name if guild else f"`{guild_id}`"

        embed = discord.Embed(
            title=f"{NexusEmojis.CHECKMARK} Access verified",
            description=f"This channel now has support access to **{guild_name}**.",
            color=NEXUS_COLOR,
        )
        await interaction.response.send_message(embed=embed)  # bewusst NICHT ephemeral

    @app_commands.command(name="revoke-access", description=app_commands.locale_str("cmd_revoke_access_desc"))
    @app_commands.guilds(SUPPORT_GUILD)
    @support_access_required()
    async def revoke_access(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        guild_id = interaction.extras["support_guild_id"]
        guild = self.bot.get_guild(guild_id)
        guild_name = guild.name if guild else f"`{guild_id}`"

        await db_support.revoke_access(interaction.channel_id)

        embed = discord.Embed(
            title=f"{NexusEmojis.LOCKED} Access revoked",
            description=f"This channel no longer has support access to **{guild_name}**.",
            color=NEXUS_COLOR,
        )
        await interaction.followup.send(embed=embed)  # bewusst NICHT ephemeral

        log.info(
            "Support-Zugriff widerrufen: %s hat Channel %s (Guild %s) deverifiziert.",
            interaction.user, interaction.channel_id, guild_id,
        )

    # ─── Fach-Commands ───────────────────────────────────────────────────────

    @app_commands.command(name="guild_info", description=app_commands.locale_str("cmd_support_guild_info_desc"))
    @app_commands.guilds(SUPPORT_GUILD)
    @app_commands.default_permissions(moderate_members=True)
    @support_access_required()
    async def guild_info(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        guild_id = interaction.extras["support_guild_id"]
        guild = self.bot.get_guild(guild_id)
        premium_info = await get_premium_info(guild_id)
        enabled_modules = await db_settings.get_enabled_modules(guild_id)

        embed = discord.Embed(
            title=f"📋 {guild.name if guild else guild_id}",
            color=NEXUS_COLOR,
        )
        embed.add_field(name="Premium", value=_format_premium(premium_info), inline=False)
        embed.add_field(name="Members", value=f"{guild.member_count:,}" if guild else "?", inline=True)
        embed.add_field(name="Server ID", value=f"`{guild_id}`", inline=True)
        embed.add_field(
            name="Active modules",
            value=", ".join(enabled_modules) if enabled_modules else "None",
            inline=False,
        )
        await interaction.followup.send(embed=embed)  # non-ephemeral, Kunde sieht mit

    @app_commands.command(name="module-config", description=app_commands.locale_str("cmd_support_module_config_desc"))
    @app_commands.guilds(SUPPORT_GUILD)
    @app_commands.default_permissions(moderate_members=True)
    @support_access_required()
    @app_commands.describe(module=app_commands.locale_str("cmd_support_module_config_param_desc"))
    @app_commands.choices(module=[
        app_commands.Choice(name="Welcome / Goodbye", value="welcome"),
        app_commands.Choice(name="Boost Messages", value="boosts"),
        app_commands.Choice(name="Stream Alerts", value="stream_alerts"),
        app_commands.Choice(name="AutoMod", value="automod"),
        app_commands.Choice(name="Reaction Roles", value="reaction_roles"),
        app_commands.Choice(name="Levels", value="levels"),
        app_commands.Choice(name="Tickets", value="tickets"),
    ])
    async def module_config(self, interaction: discord.Interaction, module: app_commands.Choice[str]):
        guild_id = interaction.extras["support_guild_id"]
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            lang = get_user_lang(interaction)
            await interaction.response.send_message(
                error_msg(lang.get("support_guild_unreachable", "The server is currently not reachable by the bot.")),
                ephemeral=True,
            )
            return

        formatter = MODULE_CONFIG_FORMATTERS.get(module.value)
        embed = await formatter(guild, guild_id)
        await interaction.response.send_message(embed=embed)  # non-ephemeral, Kunde sieht mit

    @app_commands.command(name="grant-premium", description=app_commands.locale_str("cmd_support_grant_premium_desc"))
    @app_commands.guilds(SUPPORT_GUILD)
    @app_commands.default_permissions(moderate_members=True)
    @support_access_required()
    @app_commands.describe(
        days=app_commands.locale_str("cmd_support_grant_premium_days_desc"),
        reason=app_commands.locale_str("cmd_support_grant_premium_reason_desc"),
    )
    async def grant_premium(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, MAX_GRANT_DAYS],
        reason: str,
    ):
        guild_id = interaction.extras["support_guild_id"]
        expires_at = datetime.now(UTC) + timedelta(days=days)

        # Der "reason"-String landet als interner Audit-Eintrag in der DB und bleibt bewusst deutsch.
        result = await grant_premium_until(
            self.bot,
            guild_id,
            expires_at=expires_at,
            source="manual",
            reason=f"Support-Geste ({interaction.user}): {reason}",
        )

        if not result.applied:
            lang = get_user_lang(interaction)
            current = PremiumInfo(active=True, expires_at=result.expires_at, source=result.source)
            await interaction.response.send_message(
                lang.get(
                    "support_premium_already",
                    "ℹ️ The server already has Premium: {status}\nNothing was changed.",
                ).format(status=_format_premium(current)),
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="🎁 Premium granted",
            description=f"**{days} days** of Premium granted.\nPremium now runs until {discord.utils.format_dt(result.expires_at, 'D')}.\nReason: {reason}\nGranted by: {interaction.user.mention} ({interaction.user.name})",
            color=NEXUS_COLOR,
        )
        await interaction.response.send_message(embed=embed)  # bewusst sichtbar für den Kunden

        log.info(
            "Support-Premium: %s hat Guild %s für %s Tage Premium gegeben. Grund: %s",
            interaction.user, guild_id, days, reason,
        )

async def setup(bot):
    await bot.add_cog(Support(bot))