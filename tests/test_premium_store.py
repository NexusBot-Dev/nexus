"""Premium speichern, vergeben, beenden und abgleichen (systems/premium.py). Die Tests liefen schon gegen den Code
vor der Umstellung auf database/db_premium.py (DB-Helfer, Schritt 4) — sie halten das Verhalten fest."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest

from systems import premium
from tests.conftest import query, query_one

GUILD = 111
OTHER_GUILD = 222


class FakeBot:
    """Merkt sich dispatch-Aufrufe und liefert vorgegebene Entitlements."""

    def __init__(self, entitlements=()):
        self.events: list[tuple] = []
        self._entitlements = {e.id: e for e in entitlements}

    def dispatch(self, name, *args):
        self.events.append((name, *args))

    async def entitlements(self, exclude_ended=True, limit=None):
        for entitlement in self._entitlements.values():
            if not (exclude_ended and entitlement.is_expired()):
                yield entitlement

    async def fetch_entitlement(self, entitlement_id):
        return self._entitlements[entitlement_id]


def _entitlement(id_, guild_id, *, expired=False, deleted=False, ends_at=None):
    return SimpleNamespace(id=id_, guild_id=guild_id, deleted=deleted, ends_at=ends_at,
                           is_expired=lambda: expired)


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


async def _row(guild_id=GUILD):
    row = await query_one("SELECT expires_at, source FROM premium WHERE guild_id = %s", guild_id)
    if row and row["expires_at"] is not None:
        row["expires_at"] = row["expires_at"].replace(tzinfo=UTC)
    return row


async def _insert(guild_id, expires_at, source):
    await query("INSERT INTO premium (guild_id, expires_at, source) VALUES (%s, %s, %s)",
                guild_id, expires_at.replace(tzinfo=None) if expires_at else None, source)
    premium.invalidate_cache(guild_id)


def _close(a: datetime, b: datetime) -> bool:
    return abs(a - b) <= timedelta(seconds=5)


# ── Lesen ──────────────────────────────────────────────────────────────────────────────────────────

async def test_is_premium_and_info_for_all_cases():
    assert not await premium.is_premium(GUILD)
    assert await premium.get_premium_info(GUILD) is None

    await _insert(GUILD, None, "manual")
    assert await premium.is_premium(GUILD)
    info = await premium.get_premium_info(GUILD)
    assert (info.active, info.expires_at, info.source) == (True, None, "manual")

    await _insert(OTHER_GUILD, _now() - timedelta(days=1), "gift")
    assert not await premium.is_premium(OTHER_GUILD)
    info = await premium.get_premium_info(OTHER_GUILD)
    assert (info.active, info.source) == (False, "gift") and info.expires_at.tzinfo is not None

    await query("UPDATE premium SET expires_at = %s WHERE guild_id = %s",
                (_now() + timedelta(days=1)).replace(tzinfo=None), OTHER_GUILD)
    assert not await premium.is_premium(OTHER_GUILD)                  # noch im Cache
    premium.invalidate_cache(OTHER_GUILD)
    assert await premium.is_premium(OTHER_GUILD)


# ── Vergabe ────────────────────────────────────────────────────────────────────────────────────────

async def test_grant_creates_premium_and_dispatches():
    bot = FakeBot()
    until = _now() + timedelta(days=30)
    result = await premium.grant_premium_until(bot, GUILD, until, "gift", "Test")
    assert (result.applied, result.expires_at, result.source) == (True, until, "gift")
    assert await _row() == {"expires_at": until, "source": "gift"}
    assert bot.events == [("premium_update", GUILD, until, "Test")]
    assert await premium.is_premium(GUILD)


async def test_grant_keeps_longer_or_unlimited_premium():
    bot = FakeBot()
    longer = _now() + timedelta(days=60)
    await _insert(GUILD, longer, "manual")
    result = await premium.grant_premium_until(bot, GUILD, _now() + timedelta(days=30), "gift", "kürzer")
    assert (result.applied, result.source) == (False, "manual") and _close(result.expires_at, longer)
    assert (await _row())["source"] == "manual"

    await _insert(OTHER_GUILD, None, "discord")
    result = await premium.grant_premium_until(bot, OTHER_GUILD, _now() + timedelta(days=30), "gift", "x", stack=True)
    assert (result.applied, result.expires_at, result.source) == (False, None, "discord")
    assert bot.events == []


async def test_grant_replaces_shorter_or_expired_premium():
    bot = FakeBot()
    await _insert(GUILD, _now() + timedelta(days=5), "gift")
    await _insert(OTHER_GUILD, _now() - timedelta(days=5), "manual")
    until = _now() + timedelta(days=30)
    assert (await premium.grant_premium_until(bot, GUILD, until, "manual", "länger")).applied
    assert (await premium.grant_premium_until(bot, OTHER_GUILD, until, "gift", "abgelaufen")).applied
    assert await _row(GUILD) == {"expires_at": until, "source": "manual"}
    assert await _row(OTHER_GUILD) == {"expires_at": until, "source": "gift"}


async def test_grant_stack_adds_on_top_of_running_premium():
    bot = FakeBot()
    now = _now()
    await _insert(GUILD, now + timedelta(days=10), "gift")
    result = await premium.grant_premium_until(bot, GUILD, now + timedelta(days=30), "gift", "stapeln", stack=True)
    assert result.applied and _close(result.expires_at, now + timedelta(days=40))
    assert _close((await _row())["expires_at"], now + timedelta(days=40))

    await _insert(OTHER_GUILD, now - timedelta(days=3), "gift")       # abgelaufen: nichts obendrauf
    result = await premium.grant_premium_until(bot, OTHER_GUILD, now + timedelta(days=30), "gift", "x", stack=True)
    assert result.applied and _close(result.expires_at, now + timedelta(days=30))


async def test_early_bird_only_until_the_deadline(monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(premium, "EARLY_BIRD_END", _now() - timedelta(days=1))
    assert await premium.grant_early_bird_premium(bot, GUILD) is None
    assert await _row() is None

    monkeypatch.setattr(premium, "EARLY_BIRD_END", _now() + timedelta(days=1))
    result = await premium.grant_early_bird_premium(bot, GUILD)
    assert result.applied and result.source == "gift"
    assert _close(result.expires_at, _now() + timedelta(days=premium.EARLY_BIRD_DAYS))


# ── Discord-Abo ────────────────────────────────────────────────────────────────────────────────────

async def test_discord_purchase_overwrites_gift():
    bot = FakeBot()
    await _insert(GUILD, _now() + timedelta(days=300), "gift")
    assert await premium.set_premium_from_discord(bot, GUILD, _entitlement(1, GUILD)) is None
    assert await _row() == {"expires_at": None, "source": "discord"}
    assert await premium.is_premium(GUILD)
    assert bot.events == [("premium_update", GUILD, None, "Discord Store Kauf")]


async def test_remove_premium_only_ends_discord_premium():
    bot = FakeBot()
    await _insert(GUILD, None, "discord")
    await _insert(OTHER_GUILD, None, "manual")
    await premium.is_premium(GUILD)                                    # Cache füllen
    await premium.remove_premium(bot, GUILD)
    await premium.remove_premium(bot, OTHER_GUILD)
    assert not await premium.is_premium(GUILD)
    assert await premium.is_premium(OTHER_GUILD)
    assert (await _row(OTHER_GUILD))["expires_at"] is None
    assert bot.events == [("premium_update", GUILD, None, "Abo abgelaufen")]


async def test_period_end_respects_longer_non_discord_premium():
    bot = FakeBot()
    end = _now() + timedelta(days=20)
    await _insert(GUILD, _now() + timedelta(days=100), "gift")
    assert not await premium.set_discord_period_end(bot, GUILD, end, "gekündigt")
    assert (await _row())["source"] == "gift"

    await _insert(OTHER_GUILD, None, "discord")
    assert await premium.set_discord_period_end(bot, OTHER_GUILD, end, "gekündigt")
    assert await _row(OTHER_GUILD) == {"expires_at": end, "source": "discord"}
    assert await premium.set_discord_period_end(bot, 333, None, "neu")
    assert await _row(333) == {"expires_at": None, "source": "discord"}
    assert [e[1] for e in bot.events] == [OTHER_GUILD, 333]


async def test_subscription_update_sets_period_end_for_active_entitlements():
    end = _now() + timedelta(days=12)
    bot = FakeBot([_entitlement(1, GUILD), _entitlement(2, OTHER_GUILD, deleted=True),
                   _entitlement(3, 333, expired=True)])
    for guild_id in (GUILD, OTHER_GUILD, 333):
        await _insert(guild_id, None, "discord")
    sub = SimpleNamespace(id=9, entitlement_ids=[1, 2, 3], status=discord.SubscriptionStatus.inactive,
                          current_period_end=end)
    await premium.apply_subscription_update(bot, sub)
    assert (await _row(GUILD))["expires_at"] == end
    assert (await _row(OTHER_GUILD))["expires_at"] is None and (await _row(333))["expires_at"] is None

    sub.status = discord.SubscriptionStatus.active
    await premium.apply_subscription_update(bot, sub)
    assert (await _row(GUILD))["expires_at"] is None


async def test_sync_entitlements_ends_only_stale_discord_premium():
    bot = FakeBot([_entitlement(1, GUILD), _entitlement(2, None)])
    await _insert(GUILD, None, "discord")                              # Abo da: bleibt
    await _insert(OTHER_GUILD, None, "discord")                        # kein Abo mehr: endet
    await _insert(333, None, "gift")                                   # Geschenk: unberührt
    await _insert(444, _now() - timedelta(days=1), "discord")          # schon abgelaufen: zählt nicht
    assert await premium.sync_entitlements(bot) == 1
    assert await premium.is_premium(GUILD)
    assert not await premium.is_premium(OTHER_GUILD)
    assert await premium.is_premium(333)
    assert [e[1] for e in bot.events] == [OTHER_GUILD]


async def test_concurrent_stacked_grants_all_count():
    """Lesen und Schreiben unter Sperre (SELECT … FOR UPDATE): gleichzeitige Geschenke gehen nicht verloren."""
    bot = FakeBot()
    now = _now()
    await _insert(GUILD, now + timedelta(days=10), "gift")
    await asyncio.gather(*(
        premium.grant_premium_until(bot, GUILD, _now() + timedelta(days=10), "gift", f"#{i}", stack=True)
        for i in range(5)
    ))
    assert _close((await _row())["expires_at"], now + timedelta(days=60))


async def test_failed_grant_leaves_old_premium():
    """Scheitert das Schreiben, bleibt das alte Premium unverändert und es gibt kein Event."""
    bot = FakeBot()
    await _insert(GUILD, _now() + timedelta(days=1), "gift")
    with pytest.raises(Exception):
        await premium.grant_premium_until(bot, GUILD, _now() + timedelta(days=30), "x" * 300, "zu lange Quelle")
    assert (await _row())["source"] == "gift"
    assert bot.events == []
