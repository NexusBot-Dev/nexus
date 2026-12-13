"""Zugriff auf die Datenbank an einer Stelle: Abfragen, Transaktionen und Messung (Konzept: DB-Helfer).

    row   = await fetch_one("SELECT * FROM tickets WHERE channel_id = %s", (channel_id,))
    rows  = await fetch_all("SELECT * FROM tickets WHERE guild_id = %s", (guild_id,))
    count = await fetch_value("SELECT COUNT(*) FROM tickets WHERE guild_id = %s", (guild_id,))
    result = await execute("UPDATE tickets SET status = 'closed' WHERE id = %s", (ticket_id,))  # .rowcount, .lastrowid

    async with transaction() as tx:          # Ende → COMMIT, Ausnahme → ROLLBACK (Ausnahme wird weitergereicht)
        row = await tx.fetch_one("SELECT … FOR UPDATE", (…,))
        if row is None:
            return None                      # vorzeitiges Ende committet ebenfalls
        await tx.execute("UPDATE …", (…,))

    async with connection() as conn:         # dieselbe Verbindung ohne Transaktion, z. B. für LAST_INSERT_ID()
        ...

Zeilen kommen immer als Dict (Spaltenname → Wert). Der Pool läuft mit autocommit; transaction() startet die
Transaktion ausdrücklich und lässt die Verbindung danach wieder auf autocommit.

Messung: Abfragen ab SLOW_QUERY_MS, Wartezeit auf eine freie Verbindung ab SLOW_ACQUIRE_MS und Transaktionen ab
SLOW_TRANSACTION_MS landen als WARNING im Log — nur der SQL-Text, nie die Parameter (keine Nutzerdaten im Log).
"""
import logging
import time
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import aiomysql

import database.database as db

log = logging.getLogger(__name__)

SLOW_QUERY_MS = 200
SLOW_ACQUIRE_MS = 100
SLOW_TRANSACTION_MS = 500
_SQL_PREVIEW_CHARS = 200

Args = Sequence[Any] | Mapping[str, Any]


@dataclass(frozen=True)
class ExecResult:
    rowcount: int
    lastrowid: int | None


def _preview(sql: str) -> str:
    """SQL-Text für das Log: eine Zeile, gekürzt."""
    text = " ".join(sql.split())
    return text if len(text) <= _SQL_PREVIEW_CHARS else text[:_SQL_PREVIEW_CHARS] + " …"


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


class Tx:
    """Abfragen auf einer festen Verbindung (innerhalb von transaction() oder connection())."""

    def __init__(self, conn: aiomysql.Connection):
        self._conn = conn

    async def _run(self, sql: str, args: Args | None, many: bool = False):
        start = time.perf_counter()
        cur = await self._conn.cursor(aiomysql.DictCursor)
        try:
            if many:
                await cur.executemany(sql, args)
            else:
                await cur.execute(sql, args or None)
            rows = await cur.fetchall() if cur.description else []
            return cur.rowcount, cur.lastrowid, rows
        finally:
            await cur.close()
            ms = _elapsed_ms(start)
            if ms >= SLOW_QUERY_MS:
                log.warning("[DB] langsam (%.0f ms): %s", ms, _preview(sql))

    async def fetch_one(self, sql: str, args: Args = ()) -> dict | None:
        _, _, rows = await self._run(sql, args)
        return rows[0] if rows else None

    async def fetch_all(self, sql: str, args: Args = ()) -> list[dict]:
        _, _, rows = await self._run(sql, args)
        return list(rows)

    async def fetch_value(self, sql: str, args: Args = ()) -> Any:
        """Erste Spalte der ersten Zeile, sonst None."""
        row = await self.fetch_one(sql, args)
        return next(iter(row.values())) if row else None

    async def execute(self, sql: str, args: Args = ()) -> ExecResult:
        rowcount, lastrowid, _ = await self._run(sql, args)
        return ExecResult(rowcount=rowcount, lastrowid=lastrowid or None)

    async def execute_many(self, sql: str, rows: Iterable[Args]) -> int:
        rows = list(rows)
        if not rows:   # executemany ohne Zeilen tut nichts — ohne Umweg über die Datenbank
            return 0
        rowcount, _, _ = await self._run(sql, rows, many=True)
        return rowcount


@asynccontextmanager
async def _acquire() -> AsyncIterator[aiomysql.Connection]:
    pool = db.pool
    if pool is None:
        raise RuntimeError("Datenbank-Pool ist nicht gestartet (database.init_pool()).")
    start = time.perf_counter()
    async with pool.acquire() as conn:
        ms = _elapsed_ms(start)
        if ms >= SLOW_ACQUIRE_MS:
            log.warning("[DB] Pool voll? %.0f ms auf eine Verbindung gewartet (frei: %s/%s)",
                        ms, pool.freesize, pool.maxsize)
        yield conn


@asynccontextmanager
async def connection() -> AsyncIterator[Tx]:
    """Eine Verbindung für mehrere Abfragen, ohne Transaktion (autocommit)."""
    async with _acquire() as conn:
        yield Tx(conn)


@asynccontextmanager
async def transaction() -> AsyncIterator[Tx]:
    """Mehrere Abfragen als Ganzes: normales Ende → COMMIT, Ausnahme → ROLLBACK und Ausnahme weiterreichen."""
    async with _acquire() as conn:
        start = time.perf_counter()
        await conn.begin()
        try:
            yield Tx(conn)
        except BaseException:
            try:
                await conn.rollback()
            except Exception:   # Verbindung kaputt: der ursprüngliche Fehler ist der wichtigere
                log.warning("[DB] Rollback fehlgeschlagen", exc_info=True)
            raise
        else:
            await conn.commit()
        finally:
            ms = _elapsed_ms(start)
            if ms >= SLOW_TRANSACTION_MS:
                log.warning("[DB] lange Transaktion (%.0f ms) — hält so lange ihre Zeilensperren", ms)


async def fetch_one(sql: str, args: Args = ()) -> dict | None:
    async with connection() as tx:
        return await tx.fetch_one(sql, args)


async def fetch_all(sql: str, args: Args = ()) -> list[dict]:
    async with connection() as tx:
        return await tx.fetch_all(sql, args)


async def fetch_value(sql: str, args: Args = ()) -> Any:
    """Erste Spalte der ersten Zeile, sonst None (COUNT(*), SELECT 1, einzelne Spalte)."""
    async with connection() as tx:
        return await tx.fetch_value(sql, args)


async def execute(sql: str, args: Args = ()) -> ExecResult:
    async with connection() as tx:
        return await tx.execute(sql, args)


async def execute_many(sql: str, rows: Iterable[Args]) -> int:
    async with connection() as tx:
        return await tx.execute_many(sql, rows)
