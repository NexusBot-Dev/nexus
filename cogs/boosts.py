import random
import logging
import time
import discord
from discord.ext import commands
from database import db_settings, db_limits, db_greetings
from emojis import NexusEmojis
from systems import greeting
from systems.premium import is_premium
from cogs.utils import get_lang

log = logging.getLogger(__name__)

def render_boost_template(template: str, member: discord.Member) -> str:
    return (
        template
        .replace("{user}", member.mention)
        .replace("{username}", member.display_name)
        .replace("{server}", member.guild.name)
        .replace("{count}", str(member.guild.premium_subscription_count))
    )

# Systemnachrichten, die Discord bei jedem Boost in den Systemkanal schreibt
BOOST_MESSAGE_TYPES = frozenset({
    discord.MessageType.premium_guild_subscription,
    discord.MessageType.premium_guild_tier_1,
    discord.MessageType.premium_guild_tier_2,
    discord.MessageType.premium_guild_tier_3,
})
# Beim ersten Boost kommen beide Signale (premium_since + Systemnachricht) fast gleichzeitig — so lange zählen sie als einer
SAME_BOOST_SECONDS = 60

class Boosts(commands.Cog):
    """Zwei Signale für einen Boost:
    - premium_since wird gesetzt: nur beim ERSTEN Boost eines Mitglieds (boostet es noch einmal, bleibt der Wert gleich)
    - Discords Boost-Systemnachricht: bei JEDEM Boost, aber nur, wenn sie in den Server-Einstellungen an ist
    Beide zusammen erkennen jeden Boost; was zum selben Boost gehört, wird nur einmal gemeldet."""

    def __init__(self, bot):
        self.bot = bot
        self._recent: dict[tuple[int, int], tuple[str, float]] = {}   # (guild, user) -> (Signal, Zeitpunkt)

    def _is_new_boost(self, member: discord.Member, signal: str) -> bool:
        """False, wenn das andere Signal diesen Boost gerade schon gemeldet hat (und verbraucht es)."""
        now = time.monotonic()
        self._recent = {k: v for k, v in self._recent.items() if now - v[1] < SAME_BOOST_SECONDS}
        key = (member.guild.id, member.id)
        previous = self._recent.get(key)
        if previous and previous[0] != signal:
            del self._recent[key]
            return False
        self._recent[key] = (signal, now)
        return True

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        try:
            if before.premium_since is None and after.premium_since is not None:
                if self._is_new_boost(after, "member_update"):
                    await self._handle_boost(after)
        except Exception:
            log.exception("Fehler in on_member_update für %s auf %s", after, after.guild.name)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.type not in BOOST_MESSAGE_TYPES:
            return
        try:
            member = message.author if isinstance(message.author, discord.Member) else message.guild.get_member(message.author.id)
            if member is not None and self._is_new_boost(member, "system_message"):
                await self._handle_boost(member)
        except Exception:
            log.exception("Fehler bei der Boost-Systemnachricht auf %s", message.guild.id)

    async def _boost_channel(self, guild: discord.Guild) -> discord.abc.Messageable | None:
        """Boost-Channel, sonst Willkommens-Channel — None, wenn das Modul aus ist oder kein Channel passt."""
        settings = await db_settings.get_guild(guild.id)
        if settings is None or not await db_settings.is_module_enabled(guild.id, "boosts"):
            return None
        channel_id = settings.get("boost_channel_id") or settings.get("welcome_channel_id")
        return guild.get_channel(channel_id) if channel_id else None

    async def _handle_boost(self, member: discord.Member):
        try:
            channel = await self._boost_channel(member.guild)
            if channel is None:
                return

            lang  = await get_lang(member.guild.id)
            style = await db_greetings.get_style(member.guild.id, "boost")

            custom_messages = await db_greetings.get_messages(member.guild.id, "boost")
            limit = await db_limits.get_limit(member.guild.id, "boost_messages", await is_premium(member.guild.id))
            active_messages = custom_messages[:limit]
            if active_messages:
                chosen = random.choice(active_messages)
                description = render_boost_template(chosen["message"], member)
            else:
                description = lang.get(
                    "boost_description", "{user} boosted the server! 🎉\nWe now have **{count}** boost(s)!"
                ).format(user=member.mention, count=member.guild.premium_subscription_count)

            # Wie bisher: Steht die Erwähnung im Text, wird das Mitglied gepingt (im Embed allein pingt sie nicht)
            message = await greeting.build(
                member.guild.id, style,
                title=style["title"] or lang.get("boost_title", "{boost} New Server Boost!").format(boost=NexusEmojis.Modules.BOOST),
                embed_text=description,
                plain_text=description,
                text_title=style["title"],
                thumbnail=member.display_avatar.url,
                footer=member.guild.name,
                ping=member if member.mention in description else None,
            )
            await channel.send(**message)

            log.info("%s hat %s geboostet.", member, member.guild.name)

        except Exception:
            log.exception("Fehler in _handle_boost für %s auf %s", member, member.guild.name)

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        """Neue Boost-Stufe erreicht (nur beim Aufstieg) → eigene Meldung, wenn eingeschaltet."""
        if after.premium_tier <= before.premium_tier:
            return
        try:
            style = await db_greetings.get_style(after.id, "boost")
            if not style["tier_message"]:
                return
            channel = await self._boost_channel(after)
            if channel is None:
                return
            lang = await get_lang(after.id)
            tier = after.premium_tier
            title = lang.get("boost_tier_title", "🎉 Level {tier} unlocked!").format(tier=tier)
            description = lang.get(
                "boost_tier_description", "Thanks to **{count}** boosts, {server} is now level {tier}. New perks:\n{perks}",
            ).format(
                count=after.premium_subscription_count, server=after.name, tier=tier,
                perks=lang.get(f"boost_tier_perks_{tier}", ""),
            )
            message = await greeting.build(
                after.id, style,
                title=title,
                embed_text=description,
                plain_text=description,
                text_title=title,
                thumbnail=after.icon.url if after.icon else None,
                footer=after.name,
            )
            await channel.send(**message)
            log.info("%s hat Boost-Stufe %s erreicht.", after.name, tier)
        except Exception:
            log.exception("Fehler bei der Meldung zur Boost-Stufe auf %s", after.id)

async def setup(bot):
    await bot.add_cog(Boosts(bot))
