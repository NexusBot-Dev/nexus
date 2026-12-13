"""Sperren für Abläufe „Limit prüfen → bei Discord anlegen → speichern“, die Slash-Commands und Dashboard teilen.

Ohne Sperre prüfen zwei gleichzeitige Anfragen beide „noch unter dem Limit“ und legen beide an — z. B. zwei offene
Fenster von /ticket category-add oder Command und Dashboard zugleich. Die Sperre gilt vom Prüfen bis zum Speichern.

Ticket-Panels und -Formulare brauchen das nicht: Dort zählen und speichern eine Transaktion (SELECT … FOR UPDATE).
Hier liegt dazwischen ein Discord-Aufruf (Kategorie anlegen), den keine Datenbank-Transaktion umschließen soll.
Stream-Alerts haben eigene Sperren (stream_alert_locks). Die Sperren gelten innerhalb des Bot-Prozesses.
"""
import asyncio
import weakref

# Eine Sperre lebt nur, solange jemand sie hält oder auf sie wartet
_locks: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()


def _lock(key: tuple) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


def ticket_category_lock(guild_id: int) -> asyncio.Lock:
    """Ticket-Kategorie anlegen: Limit-Prüfung, Discord-Kategorie und Datenbank-Eintrag."""
    return _lock(("ticket_category", guild_id))
