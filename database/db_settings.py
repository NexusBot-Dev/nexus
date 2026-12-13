import logging
import json
import copy
from database.query import execute, fetch_all, fetch_one, transaction
from cachetools import TTLCache
from config import NEXUS_COLOR

log = logging.getLogger(__name__)

DEFAULT_MODULES = {
    "moderation":     True,
    "levels":         False,
    "welcome":        False,
    "auto_roles":     False,
    "reaction_roles": False,
    "boosts":         False,
    "embeds":         False,
    "automod":        False,
    "stream_alerts":  True,
    "tickets":        True,
}
_settings_cache: TTLCache[int, dict] = TTLCache(maxsize=2_000, ttl=900)

UPDATABLE_COLUMNS = frozenset({
    "log_channel_id", "rules_channel_id", "welcome_channel_id",
    "goodbye_enabled", "goodbye_channel_id",
    "boost_channel_id", "announcements_enabled", "announcement_channel_id",
    "ticket_log_channel_id", "honeypot_channel_id",
    "modules", "setup_complete", "color", "locale", "timezone", "left_at",
})

async def get_guild(guild_id: int) -> dict | None:
    # Ein Blick in den Cache: Mit „in“ und danach [] kann der Eintrag dazwischen ablaufen (KeyError)
    cached = _settings_cache.get(guild_id)
    if cached is not None:
        return copy.deepcopy(cached)

    row = await fetch_one(
        "SELECT * FROM guild_settings WHERE guild_id = %s",
        (guild_id,)
    )
    if not row:
        return None

    if isinstance(row.get("modules"), str):
        try:
            row["modules"] = json.loads(row["modules"])
        except json.JSONDecodeError:
            row["modules"] = {}

    _settings_cache[guild_id] = copy.deepcopy(row)
    return row

async def get_or_create_guild(guild_id: int, locale: str | None = None) -> dict:
    """Einstellungen laden, fehlende Zeile anlegen. locale gilt nur für eine neue Zeile (sonst DB-Standard)."""
    row = await get_guild(guild_id)
    if row is not None:
        return row

    if locale is None:
        await execute(
            "INSERT INTO guild_settings (guild_id, modules) VALUES (%s, %s) ON DUPLICATE KEY UPDATE guild_id=guild_id",
            (guild_id, json.dumps(DEFAULT_MODULES))
        )
    else:
        await execute(
            "INSERT INTO guild_settings (guild_id, modules, locale) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE guild_id=guild_id",
            (guild_id, json.dumps(DEFAULT_MODULES), locale)
        )
    row = await get_guild(guild_id)
    if row is None:
        raise RuntimeError(f"Konnte Guild {guild_id} nach Erstellung nicht aus der DB laden.")
    return row

async def update_guild(guild_id: int, **kwargs):
    if not kwargs:
        return

    unknown = kwargs.keys() - UPDATABLE_COLUMNS
    if unknown:
        raise ValueError(f"update_guild: unbekannte oder nicht erlaubte Spalte(n): {', '.join(sorted(unknown))}")

    if "modules" in kwargs and not isinstance(kwargs["modules"], str):
        kwargs["modules"] = json.dumps(kwargs["modules"])

    sets   = ", ".join(f"`{k}` = %s" for k in kwargs)
    values = list(kwargs.values()) + [guild_id]

    await execute(
        f"UPDATE guild_settings SET {sets} WHERE guild_id = %s",
        values,
    )
    # Cache für diese Guild sofort invalidieren
    _settings_cache.pop(guild_id, None)

async def update_timezone(guild_id: int, timezone_str: str):
    """Speichert oder aktualisiert die Zeitzone in den Guild-Settings."""
    await get_or_create_guild(guild_id)
    await update_guild(guild_id, timezone=timezone_str)

async def get_timezone(guild_id: int) -> str:
    """Holt die Zeitzone des Servers aus den Guild-Settings. Fallback: UTC."""
    row = await get_guild(guild_id)
    if row and row.get("timezone"):
        return row["timezone"]
    return "UTC"

async def get_color(guild_id: int) -> int:
    """Gibt die Guild-Farbe zurück. Eine eigene Farbe gilt nur, solange Premium aktiv ist;
    der gespeicherte Wert bleibt erhalten und greift nach einer Verlängerung wieder."""
    row = await get_guild(guild_id)
    custom = row.get("color") if row else None
    if custom and custom != NEXUS_COLOR:
        from systems.premium import is_premium
        if await is_premium(guild_id):
            return custom
    return NEXUS_COLOR

async def set_color(guild_id: int, color: int) -> bool:
    """Setzt eine eigene Farbe — nur für Premium Guilds."""
    from systems.premium import is_premium
    if not await is_premium(guild_id):
        return False
    await update_guild(guild_id, color=color)
    return True

async def is_module_enabled(guild_id: int, module: str) -> bool:
    row = await get_guild(guild_id)
    if row is None:
        return DEFAULT_MODULES.get(module, False)
    modules = row.get("modules") or {}
    return modules.get(module, DEFAULT_MODULES.get(module, False))

async def set_module(guild_id: int, module: str, enabled: bool):
    await set_modules(guild_id, {module: enabled})

async def set_modules(guild_id: int, changes: dict[str, bool]):
    """Schaltet Module um, ohne die übrigen anzufassen.

    Die Datenbank ändert nur die übergebenen Schlüssel (JSON_MERGE_PATCH) — kein Lesen,
    Ändern, Zurückschreiben im Bot. Sonst überschreiben sich zwei gleichzeitige Änderungen
    (z. B. zwei Admins im Dashboard) gegenseitig."""
    if not changes:
        return
    await get_or_create_guild(guild_id)
    patch = json.dumps({module: bool(enabled) for module, enabled in changes.items()})
    await execute(
        "UPDATE guild_settings SET modules = JSON_MERGE_PATCH(modules, %s) WHERE guild_id = %s",
        (patch, guild_id),
    )
    _settings_cache.pop(guild_id, None)

async def set_locale(guild_id: int, locale: str):
    """Sprache setzen; fehlt die Zeile des Servers, wird sie gleich mit dieser Sprache angelegt."""
    await get_or_create_guild(guild_id, locale)
    await update_guild(guild_id, locale=locale)

async def get_active_locales() -> dict[int, str]:
    """Sprache aller Server, auf denen Nexus ist (left_at leer): guild_id → locale."""
    rows = await fetch_all("SELECT guild_id, locale FROM guild_settings WHERE left_at IS NULL")
    return {int(row["guild_id"]): row["locale"] for row in rows}

async def switch_locale(guild_id: int, old: str, new: str) -> bool:
    """Sprache nur umstellen, wenn sie noch old ist (sonst hat sie inzwischen jemand geändert). True: umgestellt."""
    result = await execute(
        "UPDATE guild_settings SET locale = %s WHERE guild_id = %s AND locale = %s",
        (new, guild_id, old),
    )
    changed = result.rowcount == 1
    _settings_cache.pop(guild_id, None)
    return changed

async def count_client_locale(guild_id: int, locale: str):
    """Einen Nutzer mit dieser App-Sprache auf dem Server zählen (guild_client_locales)."""
    await execute(
        "INSERT INTO guild_client_locales (guild_id, locale, users) VALUES (%s, %s, 1) "
        "ON DUPLICATE KEY UPDATE users = users + 1",
        (guild_id, locale),
    )

async def reset_guild(guild_id: int, locale: str):
    """Setzt alle Guild-Settings zurück — behält den Eintrag aber löscht alle Werte. locale: neue Sprache."""
    await execute(
        """UPDATE guild_settings SET
            log_channel_id      = NULL,
            rules_channel_id    = NULL,
            welcome_channel_id  = NULL,
            boost_channel_id    = NULL,
            color               = NULL,
            locale              = %s,
            modules             = %s,
            setup_complete      = FALSE,
            left_at             = NULL
        WHERE guild_id = %s""",
        (locale, json.dumps(DEFAULT_MODULES), guild_id),
    )
    _settings_cache.pop(guild_id, None)

async def delete_old_guilds(days: int = 7):
    """Löscht alle Daten von Guilds, die länger als X Tage entfernt sind (DSGVO)."""
    rows = await fetch_all(
        """SELECT guild_id FROM guild_settings
           WHERE left_at IS NOT NULL
           AND left_at < NOW() - INTERVAL %s DAY""",
        (days,)
    )
    if not rows:
        return

    await delete_guild_data([row["guild_id"] for row in rows])

async def delete_guild_data(guild_ids: list[int]) -> bool:
    """Löscht alle Daten der Guilds aus jeder Tabelle mit guild_id — außer premium, damit bezahltes
    oder geschenktes Premium bei einer erneuten Einladung erhalten bleibt, und content_blocks, damit eine
    Sperre wegen rechtswidriger Inhalte nicht durch Rauswerfen und neu Einladen verschwindet.
    Alles oder nichts (eine Transaktion); False, wenn die Löschung zurückgerollt wurde."""
    if not guild_ids:
        return True
    format_strings = ','.join(['%s'] * len(guild_ids))

    EXCLUDED_TABLES = {"premium", "content_blocks"}
    # Alias, weil information_schema den Spaltennamen je nach Server groß zurückgibt (TABLE_NAME)
    rows = await fetch_all(
        """SELECT table_name AS name FROM information_schema.columns
           WHERE table_schema = DATABASE() AND column_name = 'guild_id'"""
    )
    tables = [row["name"] for row in rows if row["name"] not in EXCLUDED_TABLES]
    tables.sort(key=lambda t: t == "guild_settings")

    try:
        async with transaction() as tx:
            for table in tables:
                await tx.execute(
                    f"DELETE FROM `{table}` WHERE guild_id IN ({format_strings})",
                    tuple(guild_ids)
                )
    except Exception:
        log.error(
            "DSGVO-Löschung fehlgeschlagen, Rollback ausgeführt für Guilds: %s",
            guild_ids, exc_info=True
        )
        return False

    # Caches erst NACH erfolgreichem Commit säubern — sonst sähe eine sofort wieder eingeladene
    # Guild bis zu 15 Minuten lang noch ihre alten Einstellungen
    from database import db_automod, db_greetings, db_honeypot, db_levels, db_ticket_settings
    for g_id in guild_ids:
        _settings_cache.pop(g_id, None)
        for module in (db_automod, db_greetings, db_honeypot, db_levels, db_ticket_settings):
            module.forget_guild(g_id)
    log.info("DSGVO: Daten von %s Guild(s) gelöscht (%s Tabellen bereinigt): %s", len(guild_ids), len(tables), guild_ids)
    return True

async def get_enabled_modules(guild_id: int) -> list[str]:
    """Liste aller aktiven Module — berücksichtigt DEFAULT_MODULES für Keys, die (noch) nicht in der DB stehen."""
    row = await get_guild(guild_id)
    modules = row["modules"] if row else {}
    merged = {**DEFAULT_MODULES, **modules}
    return [module for module, enabled in merged.items() if enabled]

async def is_setup_complete(guild_id: int) -> bool:
    row = await get_guild(guild_id)
    if row is None:
        return False
    return bool(row["setup_complete"])

# ─── Dashboard-Hinweise „Gelesen“ (dashboard/health.py) ──────────────────────

async def get_dismissed_issues(guild_id: int) -> set[str]:
    rows = await fetch_all("SELECT issue_key FROM dashboard_dismissed_issues WHERE guild_id = %s", (guild_id,))
    return {row["issue_key"] for row in rows}


async def dismiss_issue(guild_id: int, issue_key: str) -> None:
    await execute(
        "INSERT IGNORE INTO dashboard_dismissed_issues (guild_id, issue_key) VALUES (%s, %s)",
        (guild_id, issue_key),
    )


async def restore_issues(guild_id: int, issue_keys: set[str]) -> None:
    """„Wieder anzeigen“ — und Aufräumen, wenn ein ausgeblendetes Problem behoben ist."""
    if not issue_keys:
        return
    placeholders = ", ".join(["%s"] * len(issue_keys))
    await execute(
        f"DELETE FROM dashboard_dismissed_issues WHERE guild_id = %s AND issue_key IN ({placeholders})",
        (guild_id, *sorted(issue_keys)),
    )
