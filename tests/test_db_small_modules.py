"""Kleine DB-Module, die bisher kaum direkt getestet waren (Umstellung auf database/query.py, Schritt 1):
Auto-Rollen, Honeypot-Zähler, Limit-Ausnahmen, Support-PINs, Ticket-Fristen und der Datenbank-Check der
Statusanzeige. Die Tests prüfen das Verhalten von außen — sie liefen schon gegen den alten Code."""
import pytest

from cogs import status_monitor
from database import db_auto_roles, db_honeypot, db_limits, db_support, db_ticket_settings
from tests.conftest import query, query_one, run

GUILD = 111
OTHER_GUILD = 222


@pytest.fixture(autouse=True)
def guild_rows():
    """Zwei Server mit Einstellungen (viele Tabellen verweisen per Fremdschlüssel auf guild_settings)."""
    for guild_id in (GUILD, OTHER_GUILD):
        run(query("INSERT INTO guild_settings (guild_id, locale) VALUES (%s, %s)", guild_id, "de"))


# ── Auto-Rollen ────────────────────────────────────────────────────────────────────────────────────

async def test_auto_roles_get_all_groups_by_target_and_sorts():
    await db_auto_roles.set_role_ids(GUILD, "members", [30, 10])
    await db_auto_roles.set_role_ids(GUILD, "bots", [20])
    await db_auto_roles.set_role_ids(OTHER_GUILD, "members", [99])
    assert await db_auto_roles.get_all(GUILD) == {"members": [10, 30], "bots": [20]}
    assert await db_auto_roles.get_role_ids(GUILD, "members") == [10, 30]
    assert await db_auto_roles.get_all(333) == {"members": [], "bots": []}


async def test_auto_roles_replace_empty_and_remove():
    await db_auto_roles.set_role_ids(GUILD, "members", [1, 2])
    await db_auto_roles.set_role_ids(GUILD, "members", [3])
    assert await db_auto_roles.get_role_ids(GUILD, "members") == [3]
    await db_auto_roles.set_role_ids(GUILD, "members", [])
    assert await db_auto_roles.get_role_ids(GUILD, "members") == []

    await db_auto_roles.set_role_ids(GUILD, "members", [5])
    await db_auto_roles.set_role_ids(GUILD, "bots", [5, 6])
    await db_auto_roles.remove_role(GUILD, 5)
    assert await db_auto_roles.get_all(GUILD) == {"members": [], "bots": [6]}


async def test_auto_roles_failed_replace_keeps_the_old_list():
    await db_auto_roles.set_role_ids(GUILD, "members", [1, 2])
    with pytest.raises(Exception):
        await db_auto_roles.set_role_ids(GUILD, "members", [3, 3])   # doppelt → Primärschlüssel verletzt
    assert await db_auto_roles.get_role_ids(GUILD, "members") == [1, 2]
    with pytest.raises(ValueError):
        await db_auto_roles.set_role_ids(GUILD, "gibt-es-nicht", [1])


# ── Honeypot-Zähler ────────────────────────────────────────────────────────────────────────────────

async def test_honeypot_catches_count_up_per_guild_and_in_total():
    assert await db_honeypot.get_total_catches() == 0
    assert await db_honeypot.increment_catches(GUILD) == 1     # ohne Zeile: wird angelegt
    assert await db_honeypot.increment_catches(GUILD) == 2
    assert await db_honeypot.increment_catches(OTHER_GUILD) == 1
    assert await db_honeypot.get_total_catches() == 3
    assert (await db_honeypot.get_honeypot_settings(GUILD))["catches"] == 2


async def test_honeypot_settings_update_and_validation():
    settings = await db_honeypot.update_honeypot_settings(GUILD, timeout_days=14, punish_bots="ban")
    assert (settings["timeout_days"], settings["punish_bots"]) == (14, "ban")
    assert (await query_one("SELECT timeout_days FROM honeypot_settings WHERE guild_id = %s", GUILD))["timeout_days"] == 14
    with pytest.raises(ValueError):
        await db_honeypot.update_honeypot_settings(GUILD, timeout_days=29)
    with pytest.raises(ValueError):
        await db_honeypot.update_honeypot_settings(GUILD, catches=5)


# ── Limits ─────────────────────────────────────────────────────────────────────────────────────────

async def test_limit_override_wins_over_free_and_premium():
    assert await db_limits.get_limit(GUILD, "auto_roles", False) == 2
    assert await db_limits.get_limit(GUILD, "auto_roles", True) == 5
    await query("INSERT INTO guild_limit_overrides (guild_id, feature_key, limit_value) VALUES (%s, %s, %s)",
                GUILD, "auto_roles", 0)
    assert await db_limits.get_limit(GUILD, "auto_roles", False) == 0    # auch 0 ist eine Ausnahme
    assert await db_limits.get_limit(GUILD, "auto_roles", True) == 0
    assert await db_limits.get_limit(OTHER_GUILD, "auto_roles", False) == 2
    with pytest.raises(ValueError):
        await db_limits.get_limit(GUILD, "gibt-es-nicht", False)


# ── Support-PINs ───────────────────────────────────────────────────────────────────────────────────

async def test_support_pin_can_be_redeemed_once():
    pin = await db_support.create_pin(GUILD)
    assert len(pin) == db_support.PIN_LENGTH and pin.isdigit()

    assert await db_support.verify_pin(pin, channel_id=500, verified_by=7) == GUILD
    access = await db_support.get_access(500)
    assert (access["guild_id"], access["verified_by"]) == (GUILD, 7)
    assert await db_support.verify_pin(pin, channel_id=501, verified_by=7) is None   # schon eingelöst
    assert await db_support.get_access(501) is None

    await db_support.revoke_access(500)
    assert await db_support.get_access(500) is None


async def test_support_pin_wrong_or_expired():
    assert await db_support.verify_pin("00000000", channel_id=500, verified_by=7) is None
    pin = await db_support.create_pin(GUILD)
    await query("UPDATE support_pins SET expires_at = NOW() - INTERVAL 1 MINUTE WHERE pin = %s", pin)
    assert await db_support.verify_pin(pin, channel_id=500, verified_by=7) is None
    await db_support.create_pin(OTHER_GUILD)   # räumt abgelaufene PINs auf
    assert await query("SELECT pin FROM support_pins WHERE pin = %s", pin) == []


async def test_support_pin_retries_on_collision(monkeypatch):
    first = await db_support.create_pin(GUILD)
    pins = iter([first, "12345678"])   # erster Versuch kollidiert mit einem bestehenden PIN
    monkeypatch.setattr(db_support, "_generate_pin", lambda: next(pins))
    assert await db_support.create_pin(OTHER_GUILD) == "12345678"


async def test_support_pin_gives_up_after_five_collisions(monkeypatch):
    taken = await db_support.create_pin(GUILD)
    monkeypatch.setattr(db_support, "_generate_pin", lambda: taken)
    with pytest.raises(RuntimeError):
        await db_support.create_pin(OTHER_GUILD)


async def test_support_access_moves_to_the_new_guild():
    await db_support.verify_pin(await db_support.create_pin(GUILD), channel_id=500, verified_by=7)
    await db_support.verify_pin(await db_support.create_pin(OTHER_GUILD), channel_id=500, verified_by=8)
    access = await db_support.get_access(500)
    assert (access["guild_id"], access["verified_by"]) == (OTHER_GUILD, 8)


async def test_support_access_expires():
    """Ohne Löschen des Tickets oder /revoke-access endet der Zugriff nach ACCESS_VALID_DAYS."""
    days = db_support.ACCESS_VALID_DAYS
    await db_support.verify_pin(await db_support.create_pin(GUILD), channel_id=500, verified_by=7)
    await query("UPDATE support_access SET verified_at = NOW() - INTERVAL %s DAY + INTERVAL 1 HOUR", days)
    assert (await db_support.get_access(500))["guild_id"] == GUILD

    await query("UPDATE support_access SET verified_at = NOW() - INTERVAL %s DAY - INTERVAL 1 HOUR", days)
    assert await db_support.get_access(500) is None
    await db_support.create_pin(OTHER_GUILD)   # räumt abgelaufene Zugriffe auf
    assert await query("SELECT 1 FROM support_access WHERE channel_id = 500") == []


# ── Ticket-Fristen ─────────────────────────────────────────────────────────────────────────────────

async def test_ticket_settings_defaults_and_update():
    assert await db_ticket_settings.get_ticket_settings(GUILD) == {
        "closure_timeout_hours": db_ticket_settings.DEFAULT_CLOSURE_HOURS,
        "deletion_delay_hours": db_ticket_settings.DEFAULT_DELETION_HOURS,
    }
    updated = await db_ticket_settings.update_ticket_settings(GUILD, closure_timeout_hours=12)
    assert updated["closure_timeout_hours"] == 12
    row = await query_one("SELECT closure_timeout_hours FROM ticket_settings WHERE guild_id = %s", GUILD)
    assert row["closure_timeout_hours"] == 12
    assert (await db_ticket_settings.get_ticket_settings(OTHER_GUILD))["closure_timeout_hours"] == 72
    with pytest.raises(ValueError):
        await db_ticket_settings.update_ticket_settings(GUILD, closure_timeout_hours=5)
    with pytest.raises(ValueError):
        await db_ticket_settings.update_ticket_settings(GUILD, panel_title="x")


# ── Statusanzeige ──────────────────────────────────────────────────────────────────────────────────

async def test_status_monitor_database_check():
    assert await status_monitor._check_db() is True


def test_status_monitor_database_check_fails_without_pool():
    import database.database as db
    pool, db.pool = db.pool, None
    try:
        assert run(status_monitor._check_db()) is False
    finally:
        db.pool = pool
