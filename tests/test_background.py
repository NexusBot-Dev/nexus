"""Zentrale Hintergrund-Tasks (systems/background.py), Downloads mit Größengrenze (systems/downloads.py)
und die Reihenfolge beim Herunterfahren (bot.Nexus.close)."""
import asyncio
import logging

from aiohttp import web
from aiohttp.test_utils import TestServer

from database import db_levels
from systems import automod_links, background
from systems.downloads import read_limited
from tests.conftest import query


async def settle():
    for _ in range(3):
        await asyncio.sleep(0)


# ── Hintergrund-Tasks ─────────────────────────────────────────────────────────────────────────────

async def test_fehler_wird_sofort_mit_stacktrace_geloggt(caplog):
    async def boom():
        raise ValueError("kaputt")

    with caplog.at_level(logging.ERROR, logger="systems.background"):
        task = background.spawn(boom(), name="test-boom")
        await asyncio.wait([task])
        await settle()
    [record] = [r for r in caplog.records if r.name == "systems.background"]
    assert "test-boom" in record.getMessage()
    assert record.exc_info[0] is ValueError


async def test_abbruch_und_erfolg_werden_nicht_geloggt(caplog):
    async def ok():
        return 1

    async def forever():
        await asyncio.Event().wait()

    with caplog.at_level(logging.DEBUG):
        done = background.spawn(ok())
        cancelled = background.spawn(forever())
        await settle()
        cancelled.cancel()
        await asyncio.wait([done, cancelled])
        await settle()
    # auch kein „Exception in callback“ von asyncio (task.exception() wirft bei abgebrochenen Tasks)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_task_bleibt_referenziert_bis_er_fertig_ist():
    group: set[asyncio.Task] = set()
    gate = asyncio.Event()

    async def wait():
        await gate.wait()

    before = background.running()
    task = background.spawn(wait(), group=group)
    assert task in group and background.running() == before + 1
    gate.set()
    await task
    await settle()
    assert task not in group and background.running() == before


async def test_shutdown_bricht_laufende_tasks_ab_und_wartet():
    cleaned = []

    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    tasks = [background.spawn(worker()) for _ in range(3)]
    await settle()
    await background.shutdown(timeout=1)
    assert all(t.cancelled() for t in tasks)
    assert cleaned == [True, True, True]
    assert background.running() == 0


async def test_shutdown_ohne_tasks():
    await background.shutdown(timeout=1)


async def test_automod_links_sync_laeuft_ueber_background(guild, monkeypatch):
    """Früher ohne Referenz gestartet — Python durfte den Task mittendrin wegräumen."""
    gate = asyncio.Event()

    async def delayed(g):
        await gate.wait()
    monkeypatch.setattr(automod_links, "_delayed_sync", delayed)
    before = background.running()
    automod_links.schedule_sync(guild)
    assert background.running() == before + 1
    gate.set()
    await settle()
    automod_links._scheduled.discard(guild.id)


# ── Downloads ─────────────────────────────────────────────────────────────────────────────────────

async def _serve(handler):
    app = web.Application()
    app.router.add_get("/", handler)
    server = TestServer(app)
    await server.start_server()
    return server


async def _read(server, max_bytes):
    import aiohttp
    async with aiohttp.ClientSession() as session:
        async with session.get(str(server.make_url("/"))) as resp:
            return await read_limited(resp, max_bytes)


async def test_ohne_content_length_bricht_beim_lesen_ab():
    """Gestreamte Antwort ohne Content-Length, endlos: Abbruch kurz nach der Grenze statt alles zu laden."""
    sent = []

    async def endless(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        try:
            for _ in range(10_000):   # bis zu 640 MB, wenn niemand abbricht
                await resp.write(b"x" * 64 * 1024)
                sent.append(1)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    server = await _serve(endless)
    try:
        assert await _read(server, 200 * 1024) is None
    finally:
        await server.close()
    assert len(sent) < 200   # weit weniger als die 10.000 Blöcke


async def test_ohne_content_length_unter_grenze():
    body = bytes(range(256)) * 1000

    async def chunked(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        await resp.write(body[:100_000])
        await resp.write(body[100_000:])
        return resp

    server = await _serve(chunked)
    try:
        assert await _read(server, len(body)) == body
        assert await _read(server, len(body) - 1) is None
    finally:
        await server.close()


async def test_content_length_ueber_grenze_wird_gar_nicht_gelesen():
    async def big(request):
        return web.Response(body=b"x" * 5000)

    server = await _serve(big)
    try:
        assert await _read(server, 4999) is None
        assert await _read(server, 5000) == b"x" * 5000
    finally:
        await server.close()


# ── Levels ────────────────────────────────────────────────────────────────────────────────────────

async def test_get_or_create_user_gleichzeitig(guild):
    """Zwei gleichzeitige Erstzugriffe: früher scheiterte der zweite am doppelten Schlüssel."""
    rows = await asyncio.gather(*[db_levels.get_or_create_user(guild.id, 4242) for _ in range(5)])
    assert all(r["xp"] == 0 and r["level"] == 1 for r in rows)
    assert len(await query("SELECT * FROM levels WHERE guild_id = %s AND user_id = 4242", guild.id)) == 1


async def test_get_or_create_user_vorhandene_zeile_bleibt(guild):
    await db_levels.add_xp(guild.id, 4242, 50)
    row = await db_levels.get_or_create_user(guild.id, 4242)
    assert row["xp"] == 50 and row["last_xp"] is not None


# ── Herunterfahren ────────────────────────────────────────────────────────────────────────────────

async def test_close_reihenfolge(monkeypatch):
    """Erst Discord trennen und Cogs entladen, dann Hintergrund-Tasks beenden, zuletzt den DB-Pool schließen."""
    import bot as bot_module

    order = []

    async def bot_close(self):
        order.append("bot")

    async def shutdown(timeout=10):
        order.append("background")

    async def close_pool():
        order.append("pool")

    # die close()-Methode, die super().close() in Nexus erreicht (discord.ext.commands)
    parent = next(c for c in bot_module.Nexus.__mro__[1:] if "close" in c.__dict__)
    monkeypatch.setattr(parent, "close", bot_close)
    monkeypatch.setattr(bot_module.background, "shutdown", shutdown)
    monkeypatch.setattr(bot_module, "close_pool", close_pool)

    nexus = bot_module.Nexus.__new__(bot_module.Nexus)
    upload = asyncio.create_task(asyncio.Event().wait())
    nexus._sync_retry_task, nexus._upload_task = None, upload
    await bot_module.Nexus.close(nexus)
    assert order == ["bot", "background", "pool"]
    await asyncio.sleep(0)
    assert upload.cancelled()
