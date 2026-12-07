"""Hintergrund-Tasks an einer Stelle starten (statt asyncio.create_task direkt).

- Der Task bleibt referenziert, bis er fertig ist — sonst kann Python ihn mittendrin wegräumen.
- Fehler werden sofort mit Stacktrace geloggt, nicht erst später als „Task exception was never retrieved“.
- Beim Herunterfahren beendet shutdown() alle noch laufenden Tasks, bevor der DB-Pool schließt.

group: eigenes Set des Aufrufers (z. B. eines Cogs), um nur dessen Tasks beim Entladen abzubrechen.
"""
import asyncio
import logging
from collections.abc import Coroutine
from functools import partial

log = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()


def spawn(coro: Coroutine, *, name: str | None = None, group: set[asyncio.Task] | None = None) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    if group is not None:
        group.add(task)
    task.add_done_callback(partial(_on_done, group))
    return task


def _on_done(group: set[asyncio.Task] | None, task: asyncio.Task) -> None:
    _tasks.discard(task)
    if group is not None:
        group.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Hintergrund-Task %s fehlgeschlagen.", task.get_name(), exc_info=exc)


def running() -> int:
    """Anzahl der laufenden Hintergrund-Tasks."""
    return len(_tasks)


async def shutdown(timeout: float = 10) -> None:
    """Alle laufenden Hintergrund-Tasks abbrechen und (höchstens timeout Sekunden) auf ihr Ende warten."""
    tasks = [t for t in _tasks if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            log.warning("%s Hintergrund-Task(s) beim Herunterfahren nicht rechtzeitig beendet.", len(pending))
