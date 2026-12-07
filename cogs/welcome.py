import random
import logging
import discord
from discord.ext import commands
from database import db_settings, db_limits, db_greetings
from systems import greeting
from systems.premium import is_premium
from cogs.utils import get_lang
from config import NEXUS_FOOTER

log = logging.getLogger(__name__)

def _display_name(member: discord.Member) -> str:
    return discord.utils.escape_markdown(member.display_name)

def render_welcome_template(template: str, member: discord.Member, *, mention: bool = False) -> str:
    """Mentions in Embeds löst Discord nur auf, wenn der Client des Betrachters den User
    schon kennt — bei frisch beigetretenen Membern fast nie, dann steht dort roh <@id>.
    Deshalb wird {user} im Embed als fetter Anzeigename gerendert; im Klartext (mention=True)
    ist es eine echte Erwähnung."""
    return (
        template
        .replace("{user}", member.mention if mention else f"**{_display_name(member)}**")
        .replace("{username}", _display_name(member))
        .replace("{server}", member.guild.name)
        .replace("{membercount}", str(member.guild.member_count))
    )

class Welcome(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        try:
            # Wer erst die Regeln bestätigen muss (Onboarding / Mitgliedschafts-Screening), ist bis dahin „pending“.
            # Will der Server erst danach begrüßen, übernimmt on_member_update.
            if member.pending and (await db_greetings.get_style(member.guild.id, "welcome"))["wait_for_rules"]:
                return
            await self._greet(member)
        except Exception:
            log.exception("Fehler in on_member_join für %s auf %s", member, member.guild.name)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not (before.pending and not after.pending):
            return
        try:
            # Ohne „erst nach Regel-Bestätigung“ wurde schon beim Beitritt begrüßt
            if (await db_greetings.get_style(after.guild.id, "welcome"))["wait_for_rules"]:
                await self._greet(after)
        except Exception:
            log.exception("Fehler in on_member_update (Willkommen) für %s auf %s", after, after.guild.name)

    async def _greet(self, member: discord.Member):
        try:
            settings = await db_settings.get_guild(member.guild.id)
            if not settings or not settings["modules"].get("welcome", False):
                return
            if not settings["welcome_channel_id"]:
                return

            channel = member.guild.get_channel(settings["welcome_channel_id"])
            if channel is None:
                return

            lang = await get_lang(member.guild.id)
            style = await db_greetings.get_style(member.guild.id, "welcome")

            custom_messages = await db_greetings.get_messages(member.guild.id, "welcome")
            limit = await db_limits.get_limit(member.guild.id, "welcome_messages", await is_premium(member.guild.id))
            active_messages = custom_messages[:limit]
            if active_messages:
                template = random.choice(active_messages)["message"]
                embed_text = render_welcome_template(template, member)
                plain_text = render_welcome_template(template, member, mention=True)
            else:
                default = lang.get("welcome_description", "Hey {user}, glad you're here!\nYou are member **#{count}**.")
                embed_text = default.format(user=f"**{_display_name(member)}**", count=member.guild.member_count)
                plain_text = default.format(user=member.mention, count=member.guild.member_count)

            text_mode = style["style"] == "text"
            message = await greeting.build(
                member.guild.id, style,
                title=style["title"] or lang.get("welcome_title", "👋 Welcome!"),
                embed_text=embed_text,
                plain_text=plain_text,
                text_title=style["title"],
                thumbnail=member.display_avatar.url,
                footer=NEXUS_FOOTER,
                ping=member if text_mode or style["mention_user"] else None,
            )

            perms = channel.permissions_for(member.guild.me)
            if not perms.send_messages or (greeting.needs_embed_links(style) and not perms.embed_links):
                log.warning(
                    "Fehlende Rechte (send_messages/embed_links) in Welcome-Channel #%s auf %s.",
                    channel.name, member.guild.name,
                )
                return
            await channel.send(**message)
            log.info("%s ist %s beigetreten.", member, member.guild.name)

        except discord.Forbidden:
            log.warning(
                "Keine Berechtigung, Welcome-Nachricht in %s zu senden (Guild %s).",
                member.guild.name, member.guild.id,
            )

async def setup(bot):
    await bot.add_cog(Welcome(bot))
