"""Zählt je Server, auf welche Sprache die Discord-App der Nutzer eingestellt ist (interaction.locale).

Grundlage, um Server, deren Nexus-Sprache nur vom alten Standard `de` stammt, später passend umzustellen —
auch Server ohne Community-Funktion, für die Discord als Serversprache immer en-US meldet.

Gespeichert werden nur Server, Sprache und Anzahl (guild_client_locales), keine Nutzer. Damit ein einzelner
aktiver Nutzer nicht alles überstimmt, zählt jeder höchstens einmal pro Tag und Server: Dafür merkt sich der Bot
(Server, Nutzer) 24 Stunden lang, nur im Arbeitsspeicher. Nach einem Neustart kann jemand doppelt zählen.
"""
import logging

import aiomysql
import discord
from cachetools import TTLCache
from discord.ext import commands

from database import db_settings

log = logging.getLogger(__name__)

SEEN_SECONDS = 24 * 3600
_seen: TTLCache[tuple[int, int], bool] = TTLCache(maxsize=200_000, ttl=SEEN_SECONDS)


class ClientLocales(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.guild_id is None or interaction.user is None:
            return
        key = (interaction.guild_id, interaction.user.id)
        if _seen.get(key):
            return
        _seen[key] = True
        try:
            await db_settings.count_client_locale(interaction.guild_id, str(interaction.locale))
        except (aiomysql.Error, OSError):
            _seen.pop(key, None)   # beim nächsten Mal erneut versuchen
            log.warning("App-Sprache für Guild %s nicht gezählt.", interaction.guild_id, exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(ClientLocales(bot))
