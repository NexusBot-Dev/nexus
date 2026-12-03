import logging
import discord
from discord import app_commands
from discord.ext import commands
from config import NEXUS_FOOTER
from database import db_auto_roles, db_settings
from cogs.utils import get_lang, module_required
from systems import auto_roles
from systems.hierarchy import issue_text
from systems.premium import is_premium
from systems.ui import NexusView, error_msg

log = logging.getLogger(__name__)


class AutoRoles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # Verlangt der Server, dass neue Mitglieder erst die Regeln akzeptieren (Onboarding / Mitgliedschafts-
        # Screening), ist das Mitglied bis dahin „pending“. Eine Rolle würde diesen Schritt überspringen —
        # also warten, bis Discord meldet, dass die Regeln akzeptiert sind (on_member_update).
        if member.pending:
            return
        try:
            await auto_roles.assign(member)
        except Exception:
            log.exception("Fehler bei den Auto-Rollen für %s auf %s", member.id, member.guild.id)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not (before.pending and not after.pending):
            return
        try:
            await auto_roles.assign(after)
        except Exception:
            log.exception("Fehler bei den Auto-Rollen für %s auf %s", after.id, after.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        try:
            await db_auto_roles.remove_role(role.guild.id, role.id)
        except Exception:
            log.exception("Gelöschte Rolle %s auf %s konnte nicht aus den Auto-Rollen entfernt werden", role.id, role.guild.id)

    @app_commands.command(name="autorole", description=app_commands.locale_str("cmd_autorole_desc"))
    @app_commands.default_permissions(manage_guild=True)
    @module_required(auto_roles.MODULE)
    async def autorole(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        stored = await _stored(interaction.guild)
        limit, _free, premium_limit = await auto_roles.limits(interaction.guild_id)
        view = AutoRolesView(lang, stored, limit)
        await interaction.followup.send(
            embed=await _embed(interaction.guild, lang, stored, limit, premium_limit), view=view, ephemeral=True,
        )
        view.bind(interaction)


async def _stored(guild: discord.Guild) -> dict[str, list[int]]:
    """Gespeicherte Rollen, ohne die in Discord gelöschten."""
    stored = await db_auto_roles.get_all(guild.id)
    return {target: [rid for rid in ids if guild.get_role(rid)] for target, ids in stored.items()}


async def _embed(guild: discord.Guild, lang: dict, stored: dict[str, list[int]], limit: int, premium_limit: int) -> discord.Embed:
    embed = discord.Embed(
        title=lang.get("autorole_title", "🏷️ Auto roles"),
        description=lang.get(
            "autorole_desc",
            "Nexus gives these roles to everyone who joins. If your server asks new members to accept "
            "the rules first, the roles are given once they have accepted them.",
        ),
        color=await db_settings.get_color(guild.id),
    )
    none = lang.get("autorole_none", "None")
    for target, key, fallback in (("members", "autorole_members", "👤 Members"), ("bots", "autorole_bots", "🤖 Bots")):
        embed.add_field(
            name=lang.get(key, fallback),
            value=" ".join(f"<@&{rid}>" for rid in stored[target][:limit]) or none,
            inline=False,
        )
    footer = lang.get("autorole_limit", "Up to {limit} roles per list").format(limit=limit)
    if limit < premium_limit and not await is_premium(guild.id):
        footer += " · " + lang.get("autorole_limit_premium", "Premium: up to {max}").format(max=premium_limit)
    embed.set_footer(text=f"{footer} · {NEXUS_FOOTER}")
    return embed


def _defaults(ids: list[int]) -> list[discord.SelectDefaultValue]:
    return [discord.SelectDefaultValue(id=rid, type=discord.SelectDefaultValueType.role) for rid in ids]


class AutoRolesView(NexusView):
    def __init__(self, lang: dict, stored: dict[str, list[int]], limit: int):
        super().__init__(lang, timeout=180)
        self.limit = limit
        self.select_members = self._role_select(
            "members", lang.get("autorole_members_placeholder", "👤 Roles for new members…"), stored, row=0)
        self.select_bots = self._role_select(
            "bots", lang.get("autorole_bots_placeholder", "🤖 Roles for new bots…"), stored, row=1)

    def _role_select(self, target: str, placeholder: str, stored: dict[str, list[int]], row: int) -> discord.ui.RoleSelect:
        select = discord.ui.RoleSelect(
            placeholder=placeholder,
            min_values=0,
            max_values=max(1, self.limit),   # Discord verlangt mindestens 1; bei Limit 0 ist die Auswahl gesperrt
            disabled=self.limit < 1,
            default_values=_defaults(stored[target][:self.limit]),
            row=row,
        )

        async def callback(interaction: discord.Interaction):
            await self._save(interaction, select, target)

        select.callback = callback
        self.add_item(select)
        return select

    async def _save(self, interaction: discord.Interaction, select: discord.ui.RoleSelect, target: str):
        await interaction.response.defer()
        guild = interaction.guild
        stored = await _stored(guild)
        limit, _free, premium_limit = await auto_roles.limits(guild.id)
        roles = list(dict.fromkeys(select.values))[:limit]   # Discord begrenzt die Auswahl schon; Limit kann gesunken sein

        # Gültige Rollen speichern, auch wenn andere abgelehnt werden — die abgelehnten nennt eine Meldung
        valid, issues = auto_roles.split_new_roles(guild, interaction.user, roles, stored[target])
        await db_auto_roles.set_role_ids(guild.id, target, [r.id for r in valid])
        stored[target] = [r.id for r in valid]
        if issues:
            lines = "\n".join(f"- {issue_text(issue, self.lang)}" for issue in issues)
            await interaction.followup.send(
                error_msg(self.lang.get("autorole_rejected", "These roles were not added:")) + "\n" + lines,
                ephemeral=True,
            )
        # Auswahl und Embed zeigen den gespeicherten Stand
        select.default_values = _defaults(stored[target])
        await interaction.edit_original_response(
            embed=await _embed(guild, self.lang, stored, limit, premium_limit), view=self,
        )


async def setup(bot):
    await bot.add_cog(AutoRoles(bot))
