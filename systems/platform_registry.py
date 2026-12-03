from dataclasses import dataclass
from collections.abc import Callable, Awaitable

@dataclass
class PlatformHandler:
    normalize_input: Callable[[str], str | None]
    resolve_user: Callable[[str], Awaitable[dict | None]]
    create_subscriptions: Callable[[str], Awaitable[dict]] | None = None
    delete_subscriptions: Callable[[dict], Awaitable[None]] | None = None
    on_channel_created: Callable[[int, dict], Awaitable[None]] | None = None
    # Nur das Abo für Titel-/Kategorie-Änderungen — zum Nachrüsten von Streamern, die es noch nicht haben
    create_update_subscription: Callable[[str], Awaitable[str]] | None = None

PLATFORM_HANDLERS: dict[str, PlatformHandler] = {}

def register_platform(name: str, handler: PlatformHandler):
    PLATFORM_HANDLERS[name] = handler
