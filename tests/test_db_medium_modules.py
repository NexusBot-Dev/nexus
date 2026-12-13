"""Mittlere DB-Module, deren Funktionen bisher nicht direkt getestet waren (Umstellung auf database/query.py,
Schritt 2): Tickets samt Kategorien und Zähler, Giveaways, Verwarnungen, Server-Einstellungen und die
DSGVO-Löschung. Die Tests prüfen das Verhalten von außen — sie liefen schon gegen den alten Code."""
from datetime import datetime, timedelta, timezone

import pytest

from database import (db_giveaways, db_greetings, db_settings, db_ticket_categories, db_ticket_forms,
                      db_ticket_panels, db_tickets, db_warnings, db_youtube_uploads)
from tests.conftest import query, query_one, run

GUILD = 111
OTHER_GUILD = 222


@pytest.fixture(autouse=True)
def guild_rows():
    """Zwei Server mit Einstellungen (viele Tabellen verweisen per Fremdschlüssel auf guild_settings)."""
    for guild_id in (GUILD, OTHER_GUILD):
        run(query("INSERT INTO guild_settings (guild_id, locale) VALUES (%s, %s)", guild_id, "de"))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


# ── Ticket-Kategorien, Zähler, Rollen ──────────────────────────────────────────────────────────────

async def test_category_lands_in_the_only_panel_but_not_when_there_are_two():
    assert await db_ticket_categories.create_category(GUILD, "Ohne Panel", 1) > 0
    first = await db_ticket_panels.create_panel(GUILD, "A", "A", "", "buttons", limit=5)
    in_one = await db_ticket_categories.create_category(GUILD, "Mit einem", 2)
    assert (await db_ticket_categories.get_category(in_one, GUILD))["panel_id"] == first

    await db_ticket_panels.create_panel(GUILD, "B", "B", "", "buttons", limit=5)
    in_none = await db_ticket_categories.create_category(GUILD, "Mit zweien", 3)
    assert (await db_ticket_categories.get_category(in_none, GUILD))["panel_id"] is None
    assert await db_ticket_panels.count_panels(GUILD) == 2
    assert await db_ticket_panels.count_panels(OTHER_GUILD) == 0


async def test_rename_and_delete_category_check_the_guild():
    cat = await db_ticket_categories.create_category(GUILD, "Alt", 1)
    assert not await db_ticket_categories.rename_category(cat, OTHER_GUILD, "Fremd")
    assert await db_ticket_categories.rename_category(cat, GUILD, "Neu")
    assert (await db_ticket_categories.get_category(cat, GUILD))["name"] == "Neu"
    assert await db_ticket_categories.get_category_count(GUILD) == 1

    assert not await db_ticket_categories.delete_category(cat, OTHER_GUILD)
    assert await db_ticket_categories.delete_category(cat, GUILD)
    assert await db_ticket_categories.get_category(cat, GUILD) is None
    assert await db_ticket_categories.get_category_count(GUILD) == 0


async def test_ticket_numbers_count_up_per_category():
    a = await db_ticket_categories.create_category(GUILD, "A", 1)
    b = await db_ticket_categories.create_category(GUILD, "B", 2)
    assert [await db_ticket_categories.get_next_ticket_number(a) for _ in range(3)] == [1, 2, 3]
    assert await db_ticket_categories.get_next_ticket_number(b) == 1
    assert await db_ticket_categories.get_next_ticket_number(a) == 4
    with pytest.raises(LookupError):
        await db_ticket_categories.get_next_ticket_number(99_999)


async def test_category_roles_replace_and_group_by_category():
    a = await db_ticket_categories.create_category(GUILD, "A", 1)
    b = await db_ticket_categories.create_category(GUILD, "B", 2)
    other = await db_ticket_categories.create_category(OTHER_GUILD, "C", 3)
    await db_ticket_categories.set_category_roles(a, [10, 20])
    await db_ticket_categories.set_category_roles(b, [30])
    await db_ticket_categories.set_category_roles(other, [40])
    await db_ticket_categories.set_category_roles(a, [20, 50])
    assert sorted(await db_ticket_categories.get_category_roles(a)) == [20, 50]

    grouped = await db_ticket_categories.get_category_roles_for_guild(GUILD)
    assert {k: sorted(v) for k, v in grouped.items()} == {a: [20, 50], b: [30]}

    await db_ticket_categories.set_category_roles(a, [])
    assert await db_ticket_categories.get_category_roles(a) == []


async def test_category_roles_failed_replace_keeps_the_old_list():
    cat = await db_ticket_categories.create_category(GUILD, "A", 1)
    await db_ticket_categories.set_category_roles(cat, [10, 20])
    with pytest.raises(Exception):
        await db_ticket_categories.set_category_roles(cat, [30, 30])   # doppelt → Primärschlüssel verletzt
    assert sorted(await db_ticket_categories.get_category_roles(cat)) == [10, 20]


async def test_category_form_is_none_for_unknown_or_foreign_category():
    cat = await db_ticket_categories.create_category(GUILD, "A", 1)
    assert await db_ticket_forms.get_category_form(cat, GUILD) is None          # kein Formular
    assert await db_ticket_forms.get_category_form(cat, OTHER_GUILD) is None    # fremder Server
    assert await db_ticket_forms.get_category_form(99_999, GUILD) is None       # gibt es nicht


async def test_update_panel_without_changes_still_finds_the_panel():
    panel = await db_ticket_panels.create_panel(GUILD, "A", "Titel", "", "buttons", limit=5)
    assert await db_ticket_panels.update_panel(panel, GUILD, title="Titel")     # unverändert: rowcount 0
    assert not await db_ticket_panels.update_panel(panel, OTHER_GUILD, title="X")
    assert not await db_ticket_panels.update_panel(99_999, GUILD, title="X")


# ── Tickets ────────────────────────────────────────────────────────────────────────────────────────

async def test_ticket_lifecycle_only_allows_valid_transitions():
    cat = await db_ticket_categories.create_category(GUILD, "A", 1)
    ticket = await db_tickets.create_ticket(GUILD, 500, 7, cat, 1)
    assert (await db_tickets.get_ticket(ticket))["status"] == "open"
    assert (await db_tickets.get_ticket_by_channel(500))["id"] == ticket
    assert (await db_tickets.get_open_ticket(GUILD, 7, cat))["id"] == ticket
    assert await db_tickets.has_open_tickets_for_category(cat)
    assert [t["id"] for t in await db_tickets.get_open_tickets_for_guild(GUILD)] == [ticket]

    assert not await db_tickets.reopen_ticket(ticket)             # nicht pending
    assert await db_tickets.request_closure(ticket)
    assert not await db_tickets.request_closure(ticket)           # schon pending
    assert await db_tickets.has_open_tickets_for_category(cat)    # pending zählt als offen
    assert await db_tickets.reopen_ticket(ticket)
    assert (await db_tickets.get_ticket(ticket))["closure_requested_at"] is None

    assert await db_tickets.close_ticket(ticket, "support_forced", 9, "fertig", deletion_hours=5)
    assert not await db_tickets.close_ticket(ticket, "support_forced")
    assert not await db_tickets.reopen_ticket(ticket)
    closed = await db_tickets.get_ticket(ticket)
    assert (closed["status"], closed["closed_by_user_id"], closed["close_reason"]) == ("closed", 9, "fertig")
    assert timedelta(hours=4) < closed["scheduled_deletion_at"] - closed["closed_at"] <= timedelta(hours=5)
    assert not await db_tickets.has_open_tickets_for_category(cat)
    assert await db_tickets.get_open_ticket(GUILD, 7, cat) is None
    assert list(await db_tickets.get_open_tickets_for_guild(GUILD)) == []   # alter Code: ()

    await db_tickets.delete_ticket_record(ticket)
    assert await db_tickets.get_ticket(ticket) is None


async def test_overdue_closures_use_the_guild_timeout_or_the_fallback():
    cat = await db_ticket_categories.create_category(GUILD, "A", 1)
    other_cat = await db_ticket_categories.create_category(OTHER_GUILD, "B", 2)
    short = await db_tickets.create_ticket(GUILD, 501, 7, cat, 1)
    fallback = await db_tickets.create_ticket(OTHER_GUILD, 502, 7, other_cat, 1)
    for ticket in (short, fallback):
        await db_tickets.request_closure(ticket)
    await query("INSERT INTO ticket_settings (guild_id, closure_timeout_hours) VALUES (%s, 2)", GUILD)
    await query("UPDATE tickets SET closure_requested_at = NOW() - INTERVAL 3 HOUR")
    assert [t["id"] for t in await db_tickets.get_overdue_pending_closures()] == [short]

    await query("UPDATE tickets SET closure_requested_at = NOW() - INTERVAL %s HOUR",
                db_tickets.CLOSURE_TIMEOUT_HOURS + 1)
    assert sorted(t["id"] for t in await db_tickets.get_overdue_pending_closures()) == [short, fallback]


async def test_due_for_deletion_only_returns_expired_closed_tickets():
    cat = await db_ticket_categories.create_category(GUILD, "A", 1)
    due = await db_tickets.create_ticket(GUILD, 501, 7, cat, 1)
    later = await db_tickets.create_ticket(GUILD, 502, 7, cat, 2)
    await db_tickets.create_ticket(GUILD, 503, 7, cat, 3)        # offen
    await db_tickets.close_ticket(due, "user_confirmed", deletion_hours=0)
    await db_tickets.close_ticket(later, "user_confirmed", deletion_hours=24)
    assert [t["id"] for t in await db_tickets.get_due_for_deletion()] == [due]


# ── Giveaways ──────────────────────────────────────────────────────────────────────────────────────

def test_giveaway_zieht_mit_kryptografischem_zufall():
    """Nicht random (Mersenne Twister): Dessen Ziehungen lassen sich aus genug beobachteten vorhersagen."""
    import secrets
    assert isinstance(db_giveaways._RANDOM, secrets.SystemRandom)


async def test_giveaway_entries_count_draw_and_delete_user():
    end = _utcnow() + timedelta(days=1)
    gid = await db_giveaways.create_giveaway(GUILD, 900, "Preis", end, host_id=1, channel_id=2, winners_count=2)
    assert await db_giveaways.add_participant(gid, 10)
    assert not await db_giveaways.add_participant(gid, 10)         # schon dabei
    assert await db_giveaways.add_participant(gid, 11)
    assert await db_giveaways.get_participant_count(gid) == 2

    winners = await db_giveaways.draw_winners(gid, 5)
    assert sorted(w["user_id"] for w in winners) == [10, 11]
    assert len(await db_giveaways.draw_winners(gid, 1)) == 1

    other = await db_giveaways.create_giveaway(OTHER_GUILD, 901, "X", end, host_id=1, channel_id=2)
    await db_giveaways.add_participant(other, 10)
    assert await db_giveaways.count_entries_by_user(GUILD) == {10: 1, 11: 1}
    assert await db_giveaways.delete_user(GUILD, 10) == 1
    assert await db_giveaways.get_participant_count(gid) == 1
    assert await db_giveaways.get_participant_count(other) == 1     # anderer Server bleibt


async def test_giveaway_update_end_and_lists():
    now = _utcnow()
    running = await db_giveaways.create_giveaway(GUILD, 900, "A", now + timedelta(hours=2), host_id=1, channel_id=2)
    due = await db_giveaways.create_giveaway(GUILD, 901, "B", now - timedelta(minutes=5), host_id=1, channel_id=2)
    await db_giveaways.add_participant(running, 10)

    assert await db_giveaways.update_giveaway(GUILD, 900, prize="Neu")
    updated = await db_giveaways.get_giveaway_by_id(GUILD, running)
    assert (updated["prize"], updated["winners_count"]) == ("Neu", 1)     # Rest bleibt (COALESCE)
    assert await db_giveaways.get_giveaway_by_id(OTHER_GUILD, running) is None
    assert [g["id"] for g in await db_giveaways.get_due_giveaways()] == [due]
    assert sorted(g["id"] for g in await db_giveaways.get_active_giveaways(GUILD)) == [running, due]

    assert await db_giveaways.end_giveaway(GUILD, 901, "ended")
    assert not await db_giveaways.end_giveaway(GUILD, 901, "cancelled")    # nicht mehr running
    assert not await db_giveaways.update_giveaway(GUILD, 901, prize="Zu spät")
    assert [g["id"] for g in await db_giveaways.get_active_giveaways(GUILD)] == [running]

    overview = await db_giveaways.get_giveaways_overview(GUILD, running=True)
    assert [(g["id"], g["participant_count"]) for g in overview] == [(running, 1)]
    assert [g["id"] for g in await db_giveaways.get_giveaways_overview(GUILD, running=False)] == [due]


# ── Verwarnungen ───────────────────────────────────────────────────────────────────────────────────

async def test_warnings_count_remove_and_clear():
    assert await db_warnings.add_warning(GUILD, 7, 1, "a") == 1
    assert await db_warnings.add_warning(GUILD, 7, 1, "b") == 2
    assert await db_warnings.add_warning(GUILD, 8, 1, "c") == 1
    assert await db_warnings.add_warning(OTHER_GUILD, 7, 1, "d") == 1
    assert await db_warnings.count_by_user(GUILD) == {7: 2, 8: 1}

    first = (await db_warnings.get_warnings(GUILD, 7))[-1]["id"]
    assert not await db_warnings.remove_warning(first, GUILD, user_id=8)     # gehört User 7
    assert not await db_warnings.remove_warning(first, OTHER_GUILD)
    assert await db_warnings.remove_warning(first, GUILD, user_id=7)
    assert await db_warnings.count_by_user(GUILD) == {7: 1, 8: 1}
    assert await db_warnings.clear_warnings(GUILD, 7) == 1
    assert await db_warnings.count_by_user(OTHER_GUILD) == {7: 1}


# ── Server-Einstellungen ───────────────────────────────────────────────────────────────────────────

async def test_get_or_create_guild_uses_locale_only_for_a_new_row():
    created = await db_settings.get_or_create_guild(333, locale="en")
    assert created["locale"] == "en" and created["modules"]["tickets"] is True
    assert (await db_settings.get_or_create_guild(GUILD, locale="en"))["locale"] == "de"


async def test_update_guild_and_modules():
    with pytest.raises(ValueError):
        await db_settings.update_guild(GUILD, gibt_es_nicht=1)
    await db_settings.update_guild(GUILD, modules={"levels": True}, setup_complete=True)
    assert await db_settings.is_setup_complete(GUILD)
    await db_settings.set_modules(GUILD, {"welcome": True})
    row = await query_one("SELECT modules FROM guild_settings WHERE guild_id = %s", GUILD)
    assert '"levels": true' in row["modules"] and '"welcome": true' in row["modules"]
    assert await db_settings.is_module_enabled(GUILD, "welcome")
    assert await db_settings.is_module_enabled(GUILD, "levels")


async def test_locales_switch_only_from_the_expected_value():
    await db_settings.update_guild(OTHER_GUILD, left_at=_utcnow())
    assert await db_settings.get_active_locales() == {GUILD: "de"}
    assert not await db_settings.switch_locale(GUILD, "en", "fr")     # ist gar nicht en
    assert await db_settings.switch_locale(GUILD, "de", "en")
    assert (await db_settings.get_guild(GUILD))["locale"] == "en"

    await db_settings.count_client_locale(GUILD, "en")
    await db_settings.count_client_locale(GUILD, "en")
    row = await query_one("SELECT users FROM guild_client_locales WHERE guild_id = %s AND locale = 'en'", GUILD)
    assert row["users"] == 2


async def test_reset_guild_clears_values_and_sets_locale():
    await db_settings.update_guild(GUILD, log_channel_id=5, setup_complete=True, modules={"levels": True})
    await db_settings.reset_guild(GUILD, "en")
    row = await db_settings.get_guild(GUILD)
    assert (row["log_channel_id"], row["setup_complete"], row["locale"]) == (None, 0, "en")
    assert row["modules"] == db_settings.DEFAULT_MODULES


async def test_dismissed_issues_add_and_restore():
    await db_settings.dismiss_issue(GUILD, "a" * 32)
    await db_settings.dismiss_issue(GUILD, "a" * 32)                  # doppelt: egal
    await db_settings.dismiss_issue(GUILD, "b" * 32)
    await db_settings.dismiss_issue(OTHER_GUILD, "a" * 32)
    assert await db_settings.get_dismissed_issues(GUILD) == {"a" * 32, "b" * 32}
    await db_settings.restore_issues(GUILD, set())
    await db_settings.restore_issues(GUILD, {"a" * 32})
    assert await db_settings.get_dismissed_issues(GUILD) == {"b" * 32}
    assert await db_settings.get_dismissed_issues(OTHER_GUILD) == {"a" * 32}


async def test_delete_old_guilds_removes_only_long_gone_servers():
    await db_warnings.add_warning(GUILD, 7, 1, "a")
    await db_warnings.add_warning(OTHER_GUILD, 7, 1, "b")
    await query("UPDATE guild_settings SET left_at = NOW() - INTERVAL 8 DAY WHERE guild_id = %s", GUILD)
    await query("UPDATE guild_settings SET left_at = NOW() - INTERVAL 2 DAY WHERE guild_id = %s", OTHER_GUILD)
    await db_settings.delete_old_guilds(days=7)
    assert await db_settings.get_guild(GUILD) is None
    assert await db_warnings.count_by_user(GUILD) == {}
    assert await db_settings.get_guild(OTHER_GUILD) is not None
    assert await db_warnings.count_by_user(OTHER_GUILD) == {7: 1}


@pytest.fixture
def table_that_refuses_deletes():
    """Eine weitere Tabelle mit guild_id, deren DELETE scheitert — für den Rollback der DSGVO-Löschung."""
    run(query("CREATE TABLE zz_refuses_delete (guild_id BIGINT NOT NULL)"))
    run(query("CREATE TRIGGER zz_refuse BEFORE DELETE ON zz_refuses_delete FOR EACH ROW "
              "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'nein'"))
    yield
    run(query("DROP TABLE zz_refuses_delete"))


async def test_delete_guild_data_rolls_back_everything_on_error(table_that_refuses_deletes):
    # Zeilen in mehreren Tabellen, damit vor der scheiternden sicher schon etwas gelöscht wurde
    # (die Reihenfolge kommt aus information_schema und ist nicht festgelegt)
    await db_warnings.add_warning(GUILD, 7, 1, "a")
    await db_greetings.add_message(GUILD, "welcome", "Hallo")
    await db_ticket_categories.create_category(GUILD, "A", 1)
    await query("INSERT INTO zz_refuses_delete (guild_id) VALUES (%s)", GUILD)
    assert await db_settings.delete_guild_data([GUILD]) is False
    assert await db_warnings.count_by_user(GUILD) == {7: 1}
    assert await db_greetings.count_messages(GUILD, "welcome") == 1
    assert await db_ticket_categories.get_category_count(GUILD) == 1
    assert await query_one("SELECT guild_id FROM guild_settings WHERE guild_id = %s", GUILD) is not None


# ── Kleinkram ──────────────────────────────────────────────────────────────────────────────────────

async def test_empty_inputs_do_not_touch_the_database():
    assert await db_youtube_uploads.unseen(1, []) == []
    await db_youtube_uploads.mark_seen(1, [])                         # kein Fehler trotz fehlendem Kanal
    assert await db_greetings.set_style(GUILD, "welcome") == db_greetings.DEFAULTS
