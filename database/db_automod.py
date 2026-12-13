import base64
import json
from datetime import datetime
from typing import NamedTuple
from database.query import connection, execute, execute_many, fetch_all, fetch_one
from cachetools import TTLCache

# ─── Cache (analog zu _settings_cache in db_settings.py) ──────────────────
_antinuke_cache: TTLCache[int, int] = TTLCache(maxsize=2_000, ttl=900)
_whitelist_cache: TTLCache[int, "ShieldWhitelist"] = TTLCache(maxsize=2_000, ttl=900)
_escalation_cache: TTLCache[int, dict] = TTLCache(maxsize=2_000, ttl=900)

def forget_guild(guild_id: int) -> None:
    """Cache-Eintrag verwerfen — nach dem Löschen aller Guild-Daten (db_settings.delete_guild_data)."""
    _antinuke_cache.pop(guild_id, None)
    _whitelist_cache.pop(guild_id, None)
    _escalation_cache.pop(guild_id, None)

async def get_antinuke(guild_id: int) -> int:
    """Liest den Status von Anti-Nuke aus (0 oder 1) — gecacht."""
    # Ein Blick in den Cache: Mit „in“ und danach [] kann der Eintrag dazwischen ablaufen (KeyError)
    cached = _antinuke_cache.get(guild_id)
    if cached is not None:
        return cached

    row = await fetch_one(
        "SELECT antinuke FROM guild_settings WHERE guild_id = %s",
        (guild_id,),
    )
    value = row["antinuke"] if row else 0

    _antinuke_cache[guild_id] = value
    return value

async def set_antinuke(guild_id: int, status: bool) -> int:
    """De-/Aktiviert den Stand von Antinuke — aktualisiert den Cache."""
    val = int(status)
    await execute(
        "UPDATE guild_settings SET antinuke = %s WHERE guild_id = %s",
        (val, guild_id),
    )

    if not val:
        await delete_shield_assets(guild_id)   # gesicherte Server-Bilder braucht nur ein aktives Shield

    # Cache direkt nach dem erfolgreichen UPDATE mit dem neuen Int-Wert belegen
    _antinuke_cache[guild_id] = val
    return val

# ─── Pausierte Regeln (AutoMod-Modul aus) ─────────────────────────────────

async def add_paused_rule(guild_id: int, rule_id: int) -> None:
    """Merkt sich eine Regel, die beim Ausschalten des Moduls lief (systems/automod_rules.py)."""
    await execute(
        "INSERT IGNORE INTO automod_paused_rules (guild_id, rule_id) VALUES (%s, %s)",
        (guild_id, rule_id),
    )


async def pop_paused_rules(guild_id: int) -> set[int]:
    """Liefert die gemerkten Regeln und vergisst sie (beim Wiedereinschalten des Moduls)."""
    async with connection() as tx:
        rows = await tx.fetch_all("SELECT rule_id FROM automod_paused_rules WHERE guild_id = %s", (guild_id,))
        await tx.execute("DELETE FROM automod_paused_rules WHERE guild_id = %s", (guild_id,))
    rule_ids = {row["rule_id"] for row in rows}
    return rule_ids


# ─── Übernommene Regeln (Regel-ID → Art) ───────────────────────────────────

async def get_rule_kinds(guild_id: int) -> dict[int, str]:
    """Regeln, die Nexus übernommen hat (systems/automod_rules.adopt_rule), mit ihrer Art."""
    rows = await fetch_all("SELECT rule_id, kind FROM automod_rules WHERE guild_id = %s", (guild_id,))
    return {row["rule_id"]: row["kind"] for row in rows}


async def set_rule_kind(guild_id: int, rule_id: int, kind: str) -> None:
    await execute(
        "INSERT INTO automod_rules (guild_id, rule_id, kind) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE kind = VALUES(kind)",
        (guild_id, rule_id, kind),
    )


async def delete_rule_kinds(guild_id: int, rule_ids: set[int]) -> None:
    """Einträge von Regeln entfernen, die es in Discord nicht mehr gibt."""
    if not rule_ids:
        return
    placeholders = ",".join(["%s"] * len(rule_ids))
    await execute(
        f"DELETE FROM automod_rules WHERE guild_id = %s AND rule_id IN ({placeholders})",
        (guild_id, *rule_ids),
    )


# ─── Link-Filter (systems/automod_links.py) ─────────────────────────────────

LINK_DEFAULTS = {"block_invites": True, "allow_support": True, "blocked_domains": [], "partner_codes": []}


async def get_link_settings(guild_id: int) -> dict:
    row = await fetch_one(
        "SELECT block_invites, allow_support, blocked_domains, partner_codes "
        "FROM automod_link_settings WHERE guild_id = %s",
        (guild_id,),
    )
    if row is None:
        return {**LINK_DEFAULTS, "blocked_domains": [], "partner_codes": []}
    return {
        "block_invites": bool(row["block_invites"]), "allow_support": bool(row["allow_support"]),
        "blocked_domains": json.loads(row["blocked_domains"]), "partner_codes": json.loads(row["partner_codes"]),
    }


async def save_link_settings(guild_id: int, settings: dict) -> None:
    await execute(
        "INSERT INTO automod_link_settings (guild_id, block_invites, allow_support, blocked_domains, partner_codes) "
        "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE block_invites = VALUES(block_invites), "
        "allow_support = VALUES(allow_support), blocked_domains = VALUES(blocked_domains), "
        "partner_codes = VALUES(partner_codes)",
        (guild_id, settings["block_invites"], settings["allow_support"],
         json.dumps(settings["blocked_domains"]), json.dumps(settings["partner_codes"])),
    )


async def get_guilds_with_link_rule() -> list[int]:
    """Server mit Nexus-Link-Filter — für den regelmäßigen Abgleich der Einladungen."""
    rows = await fetch_all("SELECT DISTINCT guild_id FROM automod_rules WHERE kind = 'links'")
    return [row["guild_id"] for row in rows]


# ─── Shield-Whitelist (systems/shield_whitelist.py) ─────────────────────────

class ShieldWhitelist(NamedTuple):
    bots: frozenset[int]
    roles: frozenset[int]


async def get_shield_whitelist(guild_id: int) -> ShieldWhitelist:
    """Bots und Rollen, die das Shield nicht bewertet — gecacht (läuft bei jedem Audit-Log-Eintrag)."""
    cached = _whitelist_cache.get(guild_id)
    if cached is not None:
        return cached
    rows = await fetch_all("SELECT target_id, kind FROM shield_whitelist WHERE guild_id = %s", (guild_id,))
    value = ShieldWhitelist(
        bots=frozenset(r["target_id"] for r in rows if r["kind"] == "bot"),
        roles=frozenset(r["target_id"] for r in rows if r["kind"] == "role"),
    )
    _whitelist_cache[guild_id] = value
    return value


async def add_shield_whitelist(guild_id: int, kind: str, target_ids: list[int], added_by: int) -> None:
    if target_ids:
        await execute_many(
            "INSERT IGNORE INTO shield_whitelist (guild_id, target_id, kind, added_by) VALUES (%s, %s, %s, %s)",
            [(guild_id, target_id, kind, added_by) for target_id in target_ids],
        )
    _whitelist_cache.pop(guild_id, None)


async def remove_shield_whitelist(guild_id: int, target_ids: list[int]) -> None:
    if target_ids:
        placeholders = ", ".join(["%s"] * len(target_ids))
        await execute(
            f"DELETE FROM shield_whitelist WHERE guild_id = %s AND target_id IN ({placeholders})",
            (guild_id, *target_ids),
        )
    _whitelist_cache.pop(guild_id, None)


# ─── Shield: gesicherte Server-Bilder (systems/shield_assets.py) ────────────

async def get_antinuke_guilds() -> list[int]:
    rows = await fetch_all("SELECT guild_id FROM guild_settings WHERE antinuke = 1")
    return [row["guild_id"] for row in rows]


async def get_shield_assets(guild_id: int) -> dict[str, tuple[str, bytes]]:
    """{"icon": (Bild-Kennung, Bild), "banner": …} — nur, was gesichert ist."""
    rows = await fetch_all("SELECT kind, asset_key, image FROM shield_guild_assets WHERE guild_id = %s", (guild_id,))
    return {row["kind"]: (row["asset_key"], bytes(row["image"])) for row in rows}


async def get_shield_asset_keys(guild_ids: list[int]) -> dict[int, dict[str, str]]:
    """Nur die Kennungen, ohne die Bilder — zum Abgleich beim Start."""
    if not guild_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(guild_ids))
    rows = await fetch_all(
        f"SELECT guild_id, kind, asset_key FROM shield_guild_assets WHERE guild_id IN ({placeholders})",
        tuple(guild_ids),
    )
    keys: dict[int, dict[str, str]] = {}
    for row in rows:
        keys.setdefault(row["guild_id"], {})[row["kind"]] = row["asset_key"]
    return keys


async def set_shield_asset(guild_id: int, kind: str, asset_key: str, image: bytes) -> None:
    # Als Base64-Text übergeben: aiomysql 0.3 kann mit PyMySQL 2 keine Bytes-Parameter mehr escapen
    await execute(
        """INSERT INTO shield_guild_assets (guild_id, kind, asset_key, image) VALUES (%s, %s, %s, FROM_BASE64(%s))
           ON DUPLICATE KEY UPDATE asset_key = VALUES(asset_key), image = VALUES(image), updated_at = current_timestamp()""",
        (guild_id, kind, asset_key, base64.b64encode(image).decode("ascii")),
    )


async def delete_shield_assets(guild_id: int, kinds: tuple[str, ...] = ("icon", "banner")) -> None:
    placeholders = ", ".join(["%s"] * len(kinds))
    await execute(
        f"DELETE FROM shield_guild_assets WHERE guild_id = %s AND kind IN ({placeholders})",
        (guild_id, *kinds),
    )


# ─── Eskalation (systems/automod_escalation.py) ─────────────────────────────

async def get_escalation(guild_id: int) -> dict:
    """{"enabled": bool, "steps": [...]} — gecacht (läuft bei jedem AutoMod-Eingriff)."""
    cached = _escalation_cache.get(guild_id)
    if cached is not None:
        return cached
    row = await fetch_one("SELECT enabled, steps FROM automod_escalation WHERE guild_id = %s", (guild_id,))
    value = {"enabled": bool(row["enabled"]), "steps": json.loads(row["steps"])} if row else {"enabled": False, "steps": []}
    _escalation_cache[guild_id] = value
    return value


async def save_escalation(guild_id: int, enabled: bool, steps: list[dict]) -> None:
    await execute(
        "INSERT INTO automod_escalation (guild_id, enabled, steps) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE enabled = VALUES(enabled), steps = VALUES(steps)",
        (guild_id, enabled, json.dumps(steps)),
    )
    _escalation_cache.pop(guild_id, None)


async def add_strike(guild_id: int, user_id: int, rule_kind: str, at: datetime) -> None:
    await execute(
        "INSERT INTO automod_strikes (guild_id, user_id, rule_kind, created_at) VALUES (%s, %s, %s, %s)",
        (guild_id, user_id, rule_kind, at),
    )


async def get_strike_times(guild_id: int, user_id: int, since: datetime) -> list[datetime]:
    rows = await fetch_all(
        "SELECT created_at FROM automod_strikes WHERE guild_id = %s AND user_id = %s AND created_at >= %s",
        (guild_id, user_id, since),
    )
    return [row["created_at"] for row in rows]


async def delete_strikes_before(before: datetime) -> int:
    result = await execute("DELETE FROM automod_strikes WHERE created_at < %s", (before,))
    return result.rowcount
