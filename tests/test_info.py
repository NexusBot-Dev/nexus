"""/info (cogs/help.py): Links zu Wiki, Support & Co. plus dezenter Vote-Button für top.gg."""
import discord
import pytest

from cogs.help import Help
from config import TOPGG_VOTE_URL
from tests.conftest import t
from tests.fakes import FakeInteraction


@pytest.mark.parametrize("locale, lang", [(discord.Locale.german, "de"), (discord.Locale.spain_spanish, "es")])
async def test_vote_button_in_sprache_des_nutzers(bot, guild, locale, lang):
    interaction = FakeInteraction(guild)
    interaction.locale = locale
    await Help.info.callback(Help(bot), interaction)

    sent = interaction.sent[-1]
    [button] = sent["view"].children
    assert button.style is discord.ButtonStyle.link
    assert button.url == TOPGG_VOTE_URL == "https://top.gg/bot/1510643364104765460/vote"
    assert button.label == t("info_vote", lang) and str(button.emoji) == "⭐"
    assert sent["embed"].fields   # die bisherigen Links bleiben
