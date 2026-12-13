"""Große DB-Module, deren Funktionen bisher nicht direkt getestet waren (Umstellung auf database/query.py,
Schritt 3): gespeicherte Embeds samt geposteten Nachrichten, Level-Import und Ranglisten, Reaktionsrollen-
Gruppen, verknüpfte Stream-Alerts und Shield-Daten. Die Tests prüfen das Verhalten von außen — sie liefen
schon gegen den alten Code."""
from datetime import datetime, timedelta, timezone

import pytest

from database import db_automod, db_embeds, db_levels, db_limits, db_reaction_roles, db_stream_alerts
from tests.conftest import query, run

GUILD = 111
OTHER_GUILD = 222


@pytest.fixture(autouse=True)
def guild_rows():
    """Zwei Server mit Einstellungen (viele Tabellen verweisen per Fremdschlüssel auf guild_settings)."""
    for guild_id in (GUILD, OTHER_GUILD):
        run(query("INSERT INTO guild_settings (guild_id, locale) VALUES (%s, %s)", guild_id, "de"))


# ── Embeds ─────────────────────────────────────────────────────────────────────────────────────────

async def test_embeds_save_list_update_delete():
    first = await db_embeds.save_embed(GUILD, "Regeln", "Titel", "Text", color=0x123456, channel_id=5)
    second = await db_embeds.save_embed(GUILD, "Info", "T2", "x" * 100)
    await db_embeds.save_embed(OTHER_GUILD, "Fremd", "T", "D")
    assert await db_embeds.get_embed_count(GUILD) == 2
    assert {e["id"] for e in await db_embeds.get_embeds(GUILD)} == {first, second}
    summaries = await db_embeds.get_embed_summaries(GUILD)
    assert [s["id"] for s in summaries] == [first, second] and len(summaries[1]["description"]) == 80

    assert await db_embeds.update_embed(first, GUILD, "Titel", "Text", 5)              # unverändert
    assert await db_embeds.update_embed(first, GUILD, "Neu", "Text", 6, name="Regeln 2")
    embed = await db_embeds.get_embed(first, GUILD)
    assert (embed["name"], embed["title"], embed["channel_id"]) == ("Regeln 2", "Neu", 6)
    assert not await db_embeds.update_embed(first, OTHER_GUILD, "X", "Y", None)
    assert await db_embeds.get_embed(first, OTHER_GUILD) is None

    assert not await db_embeds.delete_embed(first, OTHER_GUILD)
    assert await db_embeds.delete_embed(first, GUILD)
    assert await db_embeds.get_embed_count(GUILD) == 1


async def test_embed_limit_and_active_embeds_follow_creation_order():
    limit = await db_limits.get_limit(GUILD, "saved_embeds", False)
    ids = [await db_embeds.save_embed(GUILD, f"E{i}", "T", "D") for i in range(limit + 1)]
    assert not await db_embeds.can_save_embed(GUILD)
    assert await db_embeds.can_save_embed(OTHER_GUILD)
    assert await db_embeds.is_embed_active(ids[0], GUILD, limit)
    assert not await db_embeds.is_embed_active(ids[-1], GUILD, limit)
    assert db_embeds.active_embed_ids(await db_embeds.get_embeds(GUILD), limit) == set(ids[:limit])
    await db_embeds.delete_embed(ids[0], GUILD)
    assert await db_embeds.is_embed_active(ids[-1], GUILD, limit)                    # rückt nach


async def test_scheduled_embeds_are_due_only_with_channel_and_past_time():
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    due = await db_embeds.save_embed(GUILD, "Scheduled: A", "T", "D", channel_id=5)
    no_channel = await db_embeds.save_embed(GUILD, "B", "T", "D")
    await db_embeds.save_embed(GUILD, "C", "T", "D", channel_id=5)                   # ohne Termin
    await query("UPDATE saved_embeds SET scheduled_at = NOW() - INTERVAL 1 HOUR WHERE id IN (%s, %s)", due, no_channel)
    assert [e["id"] for e in await db_embeds.get_scheduled_embeds()] == [due]

    await db_embeds.clear_scheduled(due)
    embed = await db_embeds.get_embed(due, GUILD)
    assert (embed["scheduled_at"], embed["name"]) == (None, "A")
    assert await db_embeds.set_schedule(due, GUILD, past)
    assert not await db_embeds.set_schedule(due, OTHER_GUILD, past)


async def test_embed_posts_keep_only_the_newest():
    embed = await db_embeds.save_embed(GUILD, "A", "T", "D")
    for message_id in range(1, db_embeds.MAX_TRACKED_POSTS + 3):
        await db_embeds.add_post(embed, GUILD, 5, message_id)
    posts = await db_embeds.get_posts(embed, GUILD)
    assert [p["message_id"] for p in posts] == list(range(db_embeds.MAX_TRACKED_POSTS + 2, 2, -1))
    assert list(await db_embeds.get_posts(embed, OTHER_GUILD)) == []   # alter Code: ()

    await db_embeds.delete_posts([posts[0]["id"], posts[1]["id"]])
    await db_embeds.delete_posts([])
    assert len(await db_embeds.get_posts(embed, GUILD)) == db_embeds.MAX_TRACKED_POSTS - 2


# ── Levels ─────────────────────────────────────────────────────────────────────────────────────────

async def test_xp_import_runs_once_adds_and_caps():
    await db_levels.add_xp_mod(GUILD, 1, 100)
    await db_levels.add_xp_mod(GUILD, 2, 100)
    imported = await db_levels.import_xp(GUILD, [(1, 50), (2, db_levels.IMPORT_MAX_XP)])   # 2: über der Grenze
    assert imported == 2
    assert (await db_levels.get_user_xp(GUILD, 1))["xp"] == 150
    capped = await db_levels.get_user_xp(GUILD, 2)
    assert capped["xp"] == db_levels.IMPORT_MAX_XP and capped["level"] > 1               # Level neu berechnet
    assert (await db_levels.get_levels_settings(GUILD))["mee6_imported_at"] is not None

    assert await db_levels.import_xp(GUILD, [(1, 50)]) is None                           # nur einmal
    assert (await db_levels.get_user_xp(GUILD, 1))["xp"] == 150


async def test_leaderboard_rank_and_level_roles():
    for user_id, xp in ((1, 10), (2, 300), (3, 50)):
        await db_levels.set_xp_mod(GUILD, user_id, xp)
    await db_levels.set_xp_mod(OTHER_GUILD, 9, 10_000)
    assert [r["user_id"] for r in await db_levels.get_leaderboard(GUILD, limit=2)] == [2, 3]
    assert await db_levels.get_user_rank(GUILD, 1) == 3

    await db_levels.set_level_role(GUILD, 10, 500)
    await db_levels.set_level_role(GUILD, 5, 400)
    await db_levels.set_level_role(GUILD, 10, 600)                                       # ersetzt
    assert [(r["level"], r["role_id"]) for r in await db_levels.get_all_level_roles(GUILD)] == [(5, 400), (10, 600)]
    assert await db_levels.get_level_role(GUILD, 10) == 600
    await db_levels.remove_level_role(GUILD, 10)
    assert await db_levels.get_level_role(GUILD, 10) is None
    assert list(await db_levels.get_all_level_roles(OTHER_GUILD)) == []


async def test_levels_settings_update_and_reject_unknown_columns():
    defaults = await db_levels.get_levels_settings(GUILD)
    updated = await db_levels.update_levels_settings(GUILD, cooldown=defaults["cooldown"] + 7)
    assert updated["cooldown"] == defaults["cooldown"] + 7
    assert await db_levels.update_levels_settings(GUILD) == updated
    with pytest.raises(ValueError):
        await db_levels.update_levels_settings(GUILD, gibt_es_nicht=1)


# ── Reaktionsrollen ────────────────────────────────────────────────────────────────────────────────

async def test_reaction_role_group_delete_takes_its_roles_along():
    group = await db_reaction_roles.create_group(GUILD, "Farben", mode="unique")
    other = await db_reaction_roles.create_group(GUILD, "Spiele")
    await db_reaction_roles.add_reaction_role(GUILD, 1, 10, 100, "🔴", group_id=group)
    await db_reaction_roles.add_reaction_role(GUILD, 1, 10, 101, "🔵", group_id=group)
    await db_reaction_roles.add_reaction_role(GUILD, 1, 10, 102, "🎮", group_id=other)
    assert sorted(r["role_id"] for r in await db_reaction_roles.get_group_roles(GUILD, group)) == [100, 101]

    assert not await db_reaction_roles.delete_group(group, OTHER_GUILD)
    assert len(await db_reaction_roles.get_group_roles(GUILD, group)) == 2
    assert await db_reaction_roles.delete_group(group, GUILD)
    assert list(await db_reaction_roles.get_group_roles(GUILD, group)) == []
    assert [g["id"] for g in await db_reaction_roles.get_groups(GUILD)] == [other]
    assert [r["role_id"] for r in await db_reaction_roles.get_reaction_roles(GUILD, 10)] == [102]


# ── Stream-Alerts ──────────────────────────────────────────────────────────────────────────────────

async def _two_linked_subscriptions():
    twitch = await db_stream_alerts.get_or_create_monitored_channel("twitch", "t1", "Streamer")
    youtube = await db_stream_alerts.get_or_create_monitored_channel("youtube", "y1", "Streamer")
    sub_t = await db_stream_alerts.add_subscription(GUILD, 5, twitch["id"])
    sub_y = await db_stream_alerts.add_subscription(GUILD, 5, youtube["id"])
    await db_stream_alerts.create_link(GUILD, sub_y, sub_t)
    return twitch, youtube, sub_t, sub_y


async def test_linked_subscription_and_duplicate_window():
    twitch, youtube, sub_t, sub_y = await _two_linked_subscriptions()
    linked = await db_stream_alerts.get_linked_subscription(sub_t)
    assert (linked["id"], linked["platform"], linked["streamer_name"]) == (sub_y, "youtube", "Streamer")
    assert (await db_stream_alerts.get_linked_subscription(sub_y))["id"] == sub_t
    assert await db_stream_alerts.get_linked_subscription(99_999) is None

    assert not await db_stream_alerts.should_suppress_duplicate(sub_t)                   # noch kein Alert
    await db_stream_alerts.mark_alert_posted(sub_y)
    assert await db_stream_alerts.should_suppress_duplicate(sub_t)
    await query("UPDATE guild_subscriptions SET last_live_alert_at = NOW() - INTERVAL %s SECOND WHERE id = %s",
                db_stream_alerts.DEDUP_WINDOW_SECONDS + 60, sub_y)
    assert not await db_stream_alerts.should_suppress_duplicate(sub_t)


async def test_update_subscription_reports_existing_rows_even_without_changes():
    twitch, _, _, _ = await _two_linked_subscriptions()
    assert not await db_stream_alerts.update_subscription(GUILD, twitch["id"])           # nichts zu ändern
    assert await db_stream_alerts.update_subscription(GUILD, twitch["id"], channel_id=5)  # gleicher Wert
    assert await db_stream_alerts.update_subscription(GUILD, twitch["id"], message="Live!")
    assert (await db_stream_alerts.get_subscription(GUILD, twitch["id"]))["message"] == "Live!"
    assert await db_stream_alerts.update_subscription(GUILD, twitch["id"], message=None)
    assert (await db_stream_alerts.get_subscription(GUILD, twitch["id"]))["message"] is None
    assert not await db_stream_alerts.update_subscription(OTHER_GUILD, twitch["id"], channel_id=6)


async def test_ping_roles_platform_counts_and_channel_lists():
    twitch, youtube, _, _ = await _two_linked_subscriptions()
    assert [c["id"] for c in await db_stream_alerts.get_monitored_channels_by_platform("youtube")] == [youtube["id"]]
    assert await db_stream_alerts.count_subscriptions_for_guild(GUILD, "twitch") == 1
    assert await db_stream_alerts.is_channel_still_referenced(twitch["id"])

    assert await db_stream_alerts.count_configured_platforms(GUILD) == 0
    await db_stream_alerts.set_ping_role(GUILD, "all", 7)
    await db_stream_alerts.set_ping_role(GUILD, "twitch", 8)
    assert await db_stream_alerts.count_configured_platforms(GUILD) == 2
    assert await db_stream_alerts.get_ping_roles(GUILD) == {"all": 7, "twitch": 8}
    assert await db_stream_alerts.get_ping_role(GUILD, "twitch") == 8
    assert await db_stream_alerts.get_ping_role(GUILD, "youtube") == 7                   # Rückfall auf „all“
    assert await db_stream_alerts.get_ping_role(OTHER_GUILD, "twitch") is None


# ── AutoMod / Shield ───────────────────────────────────────────────────────────────────────────────

async def test_rule_kinds_delete_and_shield_asset_keys():
    for rule_id, kind in ((1, "links"), (2, "spam"), (3, "links")):
        await db_automod.set_rule_kind(GUILD, rule_id, kind)
    await db_automod.delete_rule_kinds(GUILD, {1, 2})
    await db_automod.delete_rule_kinds(GUILD, set())
    assert await db_automod.get_rule_kinds(GUILD) == {3: "links"}

    await db_automod.set_shield_asset(GUILD, "icon", "k1", b"\x89PNG")
    await db_automod.set_shield_asset(GUILD, "banner", "k2", b"\x00\x01")
    await db_automod.set_shield_asset(OTHER_GUILD, "icon", "k3", b"x")
    assert await db_automod.get_shield_asset_keys([GUILD, OTHER_GUILD, 333]) == {
        GUILD: {"icon": "k1", "banner": "k2"}, OTHER_GUILD: {"icon": "k3"},
    }
    assert await db_automod.get_shield_asset_keys([]) == {}
    assert await db_automod.get_shield_assets(GUILD) == {"icon": ("k1", b"\x89PNG"), "banner": ("k2", b"\x00\x01")}
