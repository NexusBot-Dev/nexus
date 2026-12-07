"""/delete_my_data (cogs/user_commands.py): Level-Zeile und Giveaway-Teilnahmen des Users auf diesem Server
werden gelöscht — die Level-Zeile ganz, nicht nur genullt. Verwarnungen bleiben (Moderation)."""
from datetime import datetime, timedelta

from cogs.user_commands import DeleteDataConfirmView
from database import db_giveaways, db_levels, db_warnings
from tests.conftest import add_guild, query, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS


async def test_loescht_level_zeile_und_teilnahmen(guild, bot):
    other = await add_guild(bot)
    user = guild.member
    for g in (guild, other):
        await db_levels.add_xp(g.id, user.id, 80)
        giveaway_id = await db_giveaways.create_giveaway(
            g.id, message_id=g.id + 1, prize="Preis", end_time=datetime.now() + timedelta(days=1),
            host_id=guild.admin.id, channel_id=1)
        await query("INSERT INTO giveaway_entries (giveaway_id, user_id) VALUES (%s, %s)", giveaway_id, user.id)
    await db_levels.add_xp(guild.id, guild.admin.id, 30)
    await db_warnings.add_warning(guild.id, user.id, guild.admin.id, "bleibt")

    inter = FakeInteraction(guild)
    inter.user = user
    view = DeleteDataConfirmView(TRANSLATIONS["de"], 0x123456, inter)
    await view.confirm_btn.callback(inter)

    levels = await query("SELECT guild_id, user_id FROM levels ORDER BY guild_id, user_id")
    assert {(r["guild_id"], r["user_id"]) for r in levels} == {(other.id, user.id), (guild.id, guild.admin.id)}
    assert (await db_giveaways.count_entries_by_user(guild.id)).get(user.id, 0) == 0
    assert (await db_giveaways.count_entries_by_user(other.id)).get(user.id) == 1
    assert len(await db_warnings.get_warnings(guild.id, user.id)) == 1
    assert inter.edits[-1]["embed"].title == t("delete_data_title")
    assert inter.edits[-1]["view"] is None


async def test_ohne_daten_kein_fehler(guild):
    inter = FakeInteraction(guild)
    inter.user = guild.member
    view = DeleteDataConfirmView(TRANSLATIONS["de"], 0x123456, inter)
    await view.confirm_btn.callback(inter)
    assert inter.edits[-1]["embed"].title == t("delete_data_title")
