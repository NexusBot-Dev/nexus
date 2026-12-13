"""Kleine Schutz- und Anzeige-Regeln im Ticketsystem, die bisher kein Test abgedeckt hat:
Kanal-Prüfung beim Schließen, kein @everyone als Ticket-Rolle, Fristen-Text ohne Übersetzung
und das Zurücksetzen der Ticket-Pause zwischen den Tests."""
import time
import types

from cogs.tickets import Tickets
from database import db_tickets
from emojis import NexusEmojis
from systems import ticket_open
from systems.ticket_category_ui import _assignable_roles
from systems.ticket_settings_ui import _duration
from tests.conftest import _clear_caches, query, query_one, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]
COG = types.SimpleNamespace()   # Tickets(bot) startet Hintergrund-Schleifen — hier nicht nötig


async def open_ticket(guild, channel) -> int:
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, 'Support', 1)", guild.id)
    category_id = (await query_one("SELECT MAX(id) AS id FROM ticket_categories WHERE guild_id = %s", guild.id))["id"]
    # Ersteller ist nicht (mehr) auf dem Server — so bleiben die Kanal-Rechte unangetastet
    return await db_tickets.create_ticket(guild.id, channel.id, 999, category_id, 1)


async def click_close(guild, channel, ticket_id) -> FakeInteraction:
    interaction = FakeInteraction(guild)
    interaction.channel, interaction.channel_id = channel, channel.id
    await Tickets._handle_ticket_component(COG, interaction, f"nexus_ticket_close_request_{ticket_id}", LANG)
    return interaction


# ── Schließen nur im eigenen Ticket-Kanal ────────────────────────────────────────────────────────

async def test_schliessen_aus_fremdem_kanal_wird_abgelehnt(guild):
    """Die Ticket-ID steckt in der custom_id — ein kopierter Button in einem anderen Kanal darf
    das Ticket nicht in die Schließ-Anfrage schicken."""
    ticket_channel, other = guild.add_text_channel("ticket-0001"), guild.add_text_channel("allgemein")
    ticket_id = await open_ticket(guild, ticket_channel)

    interaction = await click_close(guild, other, ticket_id)

    [sent] = interaction.sent
    assert (sent["content"], sent["ephemeral"]) == (f"{NexusEmojis.ERROR} {t('ticket_close_request_invalid')}", True)
    assert (await db_tickets.get_ticket(ticket_id))["status"] == "open"


async def test_schliessen_im_ticket_kanal(guild):
    ticket_channel = guild.add_text_channel("ticket-0001")
    ticket_id = await open_ticket(guild, ticket_channel)

    interaction = await click_close(guild, ticket_channel, ticket_id)

    [sent] = interaction.sent
    assert sent["embed"].title.endswith(t("ticket_pending_closure_title"))
    assert (await db_tickets.get_ticket(ticket_id))["status"] == "pending_closure"


# ── Ticket-Rollen ─────────────────────────────────────────────────────────────────────────────────

def test_everyone_und_bot_rollen_sind_keine_ticket_rollen(guild):
    """@everyone würde view_channel=False im Ticket aufheben und alle Tickets öffentlich machen."""
    support = guild.add_role("Support", 2)
    integration = guild.add_role("Integration", 3)
    integration.managed = True
    assert _assignable_roles([guild.default_role, support, integration]) == [support]


# ── Fristen-Text ──────────────────────────────────────────────────────────────────────────────────

def test_fristen_text():
    assert _duration(24, LANG) == LANG["ticket_dur_24"]
    # Fehlt eine Übersetzung, gibt es den englischen Text statt „168 h“
    assert [_duration(h, {}) for h in (1, 12, 24, 48, 72, 168)] == \
        ["1 hour", "12 hours", "24 hours", "48 hours", "72 hours", "7 days"]
    assert _duration(5, {}) == "5 h"


# ── Ticket-Pause zwischen den Tests ───────────────────────────────────────────────────────────────

def test_cache_reset_leert_die_ticket_pause():
    """Sonst bekäme ein Test, der ein Ticket öffnet, die Pause eines früheren Tests zu spüren."""
    ticket_open._last_ticket_opened[(1, 2)] = time.monotonic()
    _clear_caches()
    assert ticket_open._last_ticket_opened == {}
