"""Wächter: Datenbankzugriffe laufen nur über database/query.py (fetch_one, execute, transaction, …).

Verboten außerhalb von database/query.py und database/database.py: pool.acquire(), conn.cursor() und
aiomysql.connect() — dort fehlen sonst wieder Messung, Rollback und Dict-Zeilen. Geprüft wird der Syntaxbaum,
Kommentare und Texte stören also nicht. Tests sind ausgenommen (sie dürfen direkt in die Datenbank schauen)."""
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
ERLAUBT = {"database/query.py", "database/database.py"}
AUSGENOMMEN = ("tests/",)


def _verstoesse(source: str) -> list[tuple[int, str]]:
    """(Zeile, Aufruf) für jeden direkten Zugriff auf Pool, Cursor oder Verbindung."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        attr, owner = node.func.attr, node.func.value
        owner_name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
        if attr == "acquire" and owner_name == "pool":
            found.append((node.lineno, "pool.acquire()"))
        elif attr == "cursor":
            found.append((node.lineno, f"{owner_name}.cursor()"))
        elif attr == "connect" and owner_name == "aiomysql":
            found.append((node.lineno, "aiomysql.connect()"))
    return sorted(found)


def _python_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel_path = path.relative_to(ROOT)
        rel = rel_path.as_posix()
        if any(part.startswith(".") or part in ("__pycache__", "venv", "node_modules") for part in rel_path.parts):
            continue
        if rel in ERLAUBT or rel.startswith(AUSGENOMMEN):
            continue
        yield rel, path


def test_no_direct_database_access_outside_query_module():
    verstoesse = [
        f"{rel}:{line} {call}"
        for rel, path in _python_files()
        for line, call in _verstoesse(path.read_text(encoding="utf-8"))
    ]
    assert not verstoesse, (
        "Direkter Datenbankzugriff — bitte database/query.py benutzen "
        "(fetch_one/fetch_all/fetch_value/execute/execute_many, connection(), transaction()):\n"
        + "\n".join(verstoesse)
    )


def test_guard_finds_the_forbidden_patterns():
    """Der Wächter selbst: erkennt die Muster, aber keine Erwähnung in Kommentaren oder Texten."""
    source = '''
import aiomysql
import database.database as db

async def f():
    async with db.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT 1")
    pool = db.pool
    async with pool.acquire() as conn:
        pass
    await aiomysql.connect(host="x")
    # pool.acquire() in einem Kommentar
    text = "conn.cursor() in einem Text"
'''
    assert _verstoesse(source) == [
        (6, "pool.acquire()"), (7, "conn.cursor()"), (10, "pool.acquire()"), (12, "aiomysql.connect()"),
    ]


def test_guard_scans_the_bot_code():
    """Sonst wäre der erste Test auch dann grün, wenn die Dateisuche ins Leere läuft."""
    files = {rel for rel, _ in _python_files()}
    assert {"bot.py", "systems/premium.py", "database/db_settings.py", "cogs/tickets.py"} <= files
    assert not files & ERLAUBT and not any(rel.startswith("tests/") for rel in files)
