"""DB-Helfer (database/query.py): Abfragen, Transaktionen, eine Verbindung ohne Transaktion und das Logging
langsamer Abfragen. Läuft gegen die echte Test-Datenbank, mit eigenen Tabellen (nur für diese Tests)."""
import asyncio
import logging

import pytest

import database.database as db
from database import query
from database.query import connection, execute, execute_many, fetch_all, fetch_one, fetch_value, transaction
from tests.conftest import run


async def _create_tables():
    async with connection() as conn:
        await conn.execute("""CREATE TABLE IF NOT EXISTS query_test (
            id INT AUTO_INCREMENT PRIMARY KEY, grp INT NOT NULL, name VARCHAR(50) NOT NULL, KEY idx_grp (grp))""")
        await conn.execute("CREATE TABLE IF NOT EXISTS query_counter (id INT PRIMARY KEY, n INT NOT NULL)")
        await conn.execute("DELETE FROM query_test")
        await conn.execute("DELETE FROM query_counter")


async def _drop_tables():
    async with connection() as conn:
        await conn.execute("DROP TABLE IF EXISTS query_test")
        await conn.execute("DROP TABLE IF EXISTS query_counter")


@pytest.fixture(autouse=True)
def tables():
    run(_create_tables())
    yield
    run(_drop_tables())


async def _names() -> list[str]:
    return [row["name"] for row in await fetch_all("SELECT name FROM query_test ORDER BY id")]


# ── Einzelne Abfragen ──────────────────────────────────────────────────────────────────────────────

async def test_fetch_one_returns_a_dict_or_none():
    await execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
    assert await fetch_one("SELECT grp, name FROM query_test WHERE grp = %s", (1,)) == {"grp": 1, "name": "a"}
    assert await fetch_one("SELECT grp, name FROM query_test WHERE grp = %s", (2,)) is None


async def test_fetch_all_returns_dicts_and_an_empty_list():
    assert await fetch_all("SELECT * FROM query_test") == []
    await execute_many("INSERT INTO query_test (grp, name) VALUES (%s, %s)", [(1, "a"), (1, "b")])
    rows = await fetch_all("SELECT grp, name FROM query_test ORDER BY name")
    assert rows == [{"grp": 1, "name": "a"}, {"grp": 1, "name": "b"}]


async def test_fetch_value_first_column_of_first_row():
    assert await fetch_value("SELECT COUNT(*) FROM query_test") == 0
    assert await fetch_value("SELECT name FROM query_test WHERE id = %s", (1,)) is None
    await execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
    assert await fetch_value("SELECT name, grp FROM query_test") == "a"


async def test_execute_reports_rowcount_and_lastrowid():
    first = await execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
    second = await execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "b"))
    assert (first.rowcount, second.rowcount) == (1, 1)
    assert second.lastrowid == first.lastrowid + 1

    nothing = await execute("UPDATE query_test SET name = 'x' WHERE grp = %s", (99,))
    assert (nothing.rowcount, nothing.lastrowid) == (0, None)
    assert (await execute("UPDATE query_test SET name = 'x' WHERE grp = %s", (1,))).rowcount == 2


async def test_execute_many_counts_rows_and_skips_empty_input():
    assert await execute_many("INSERT INTO query_test (grp, name) VALUES (%s, %s)", [(1, "a"), (2, "b"), (3, "c")]) == 3
    assert await execute_many("INSERT INTO query_test (grp, name) VALUES (%s, %s)", []) == 0
    assert await fetch_value("SELECT COUNT(*) FROM query_test") == 3


async def test_named_parameters_and_percent_without_parameters():
    await execute("INSERT INTO query_test (grp, name) VALUES (%(grp)s, %(name)s)", {"grp": 4, "name": "d"})
    assert await fetch_value("SELECT name FROM query_test WHERE grp = %(grp)s", {"grp": 4}) == "d"
    # Ohne Parameter wird der SQL-Text nicht formatiert: ein % darin ist kein Platzhalter
    assert await fetch_value("SELECT 'a%b'") == "a%b"


async def test_pool_not_started_gives_a_clear_error():
    # Von Hand zurücksetzen statt monkeypatch: monkeypatch räumt erst nach der Tabellen-Fixture auf
    pool, db.pool = db.pool, None
    try:
        with pytest.raises(RuntimeError, match="init_pool"):
            await fetch_one("SELECT 1")
    finally:
        db.pool = pool


# ── Transaktionen ──────────────────────────────────────────────────────────────────────────────────

async def test_transaction_commits_at_the_end():
    async with transaction() as tx:
        await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
        await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "b"))
        assert await tx.fetch_value("SELECT COUNT(*) FROM query_test") == 2   # eigene Änderungen sichtbar
    assert await _names() == ["a", "b"]


async def test_transaction_rolls_back_and_reraises_on_error():
    with pytest.raises(ValueError, match="kaputt"):
        async with transaction() as tx:
            await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
            raise ValueError("kaputt")
    assert await _names() == []


async def test_transaction_rolls_back_on_sql_error():
    with pytest.raises(Exception):
        async with transaction() as tx:
            await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
            await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, None))   # name NOT NULL
    assert await _names() == []


async def _insert_unless_present(name: str) -> bool:
    async with transaction() as tx:
        if await tx.fetch_one("SELECT id FROM query_test WHERE name = %s", (name,)):
            return False          # vorzeitiges Ende → COMMIT (nichts geschrieben)
        await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, name))
        return True


async def test_return_inside_a_transaction_commits():
    assert await _insert_unless_present("a") is True
    assert await _insert_unless_present("a") is False
    assert await _names() == ["a"]


async def test_connection_is_back_on_autocommit_after_a_transaction():
    async with transaction() as tx:
        await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
        conn = tx._conn
    assert conn.get_autocommit() is True
    assert not conn.get_transaction_status()

    with pytest.raises(ValueError):
        async with transaction() as tx:
            conn = tx._conn
            raise ValueError
    assert conn.get_autocommit() is True
    assert not conn.get_transaction_status()


async def _insert_under_limit(name: str, limit: int) -> bool:
    """Wie create_form / create_panel: zählen und anlegen unter Sperre."""
    async with transaction() as tx:
        rows = await tx.fetch_all("SELECT id FROM query_test WHERE grp = %s FOR UPDATE", (1,))
        if len(rows) >= limit:
            return False
        await asyncio.sleep(0.05)   # beide Anfragen sollen sich überschneiden
        await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, name))
        return True


async def test_for_update_serializes_concurrent_transactions():
    await execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "vorhanden"))
    results = await asyncio.gather(_insert_under_limit("x", 2), _insert_under_limit("y", 2))
    assert sorted(results) == [False, True]
    assert await fetch_value("SELECT COUNT(*) FROM query_test WHERE grp = %s", (1,)) == 2


# ── Eine Verbindung ohne Transaktion ───────────────────────────────────────────────────────────────

async def _next_number() -> int:
    """Wie next_ticket_number: LAST_INSERT_ID(expr) gilt nur auf derselben Verbindung."""
    async with connection() as conn:
        result = await conn.execute("UPDATE query_counter SET n = LAST_INSERT_ID(n + 1) WHERE id = %s", (1,))
        value = await conn.fetch_value("SELECT LAST_INSERT_ID()")
        assert result.lastrowid == value   # MariaDB meldet den Wert auch direkt beim UPDATE
        return value


async def test_connection_keeps_last_insert_id_and_numbers_stay_unique():
    await execute("INSERT INTO query_counter (id, n) VALUES (%s, %s)", (1, 0))
    numbers = await asyncio.gather(*(_next_number() for _ in range(20)))
    assert sorted(numbers) == list(range(1, 21))


# ── Messung ────────────────────────────────────────────────────────────────────────────────────────

async def test_slow_queries_are_logged_without_parameters(monkeypatch, caplog):
    monkeypatch.setattr(query, "SLOW_QUERY_MS", 0)
    with caplog.at_level(logging.WARNING, logger="database.query"):
        await fetch_one("SELECT name\n   FROM query_test\n   WHERE name = %s", ("geheimer-name",))
    messages = [r.getMessage() for r in caplog.records]
    assert any("[DB] langsam" in m and "SELECT name FROM query_test WHERE name = %s" in m for m in messages)
    assert not any("geheimer-name" in m for m in messages)


async def test_long_sql_is_shortened_in_the_log(monkeypatch, caplog):
    monkeypatch.setattr(query, "SLOW_QUERY_MS", 0)
    sql = "SELECT " + ", ".join(f"{i} AS c{i}" for i in range(100))
    with caplog.at_level(logging.WARNING, logger="database.query"):
        await fetch_one(sql)
    message = next(r.getMessage() for r in caplog.records if "[DB] langsam" in r.getMessage())
    assert message.endswith(" …")
    assert len(message) < 260


async def test_fast_queries_are_not_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="database.query"):
        await fetch_value("SELECT 1")
    assert caplog.records == []


async def test_slow_pool_and_long_transactions_are_logged(monkeypatch, caplog):
    monkeypatch.setattr(query, "SLOW_ACQUIRE_MS", 0)
    monkeypatch.setattr(query, "SLOW_TRANSACTION_MS", 0)
    with caplog.at_level(logging.WARNING, logger="database.query"):
        async with transaction() as tx:
            await tx.execute("INSERT INTO query_test (grp, name) VALUES (%s, %s)", (1, "a"))
    messages = [r.getMessage() for r in caplog.records]
    assert any("[DB] Pool voll?" in m and "frei:" in m for m in messages)
    assert any("[DB] lange Transaktion" in m for m in messages)
