"""Das Limit der Ticket-Kategorien hält auch, wenn mehrere Anlagen gleichzeitig laufen — mehrere Fenster von
/ticket category-add, das Dashboard oder beides (systems/ticket_category_ui.py, dashboard/tickets.py, systems/limit_locks.py).
Free-Limit: 2 Kategorien (tests/conftest.py FEATURE_LIMITS)."""
import asyncio
import types

import pytest

from cogs.tickets import Tickets
from tests.conftest import query, t
from tests.fakes import FakeInteraction
from tests.test_premium_ui import upsell_of


@pytest.fixture(autouse=True)
def bot_can_create_categories(guild):
    guild.bot_role.permissions.update(attach_files=True)   # braucht Nexus für Ticket-Kategorien


async def names(guild) -> list[str]:
    rows = await query("SELECT name FROM ticket_categories WHERE guild_id = %s ORDER BY id", guild.id)
    return [row["name"] for row in rows]


def discord_categories(guild) -> list[str]:
    return [call[2] for call in guild.calls if call[0] == "guild.create_category"]


async def add(guild, name: str):
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, %s, 1)", guild.id, name)


async def open_modal(guild):
    """/ticket category-add: Das Fenster öffnet sich, solange beim Öffnen noch Platz ist."""
    interaction = FakeInteraction(guild)
    await Tickets.category_add.callback(types.SimpleNamespace(), interaction)
    [modal] = interaction.modals
    return modal


async def submit(modal, guild, name: str) -> FakeInteraction:
    modal.name_input._value = name
    interaction = FakeInteraction(guild)
    await modal.on_submit(interaction)
    return interaction


async def test_dashboard_gleichzeitig_nicht_ueber_das_limit(dash, guild):
    results = await asyncio.gather(*(dash.action("tickets", "create-category", {"name": f"Kat {i}"}) for i in range(4)))
    assert sorted(status for status, _ in results) == [200, 200, 400, 400]
    assert [body["error"] for status, body in results if status == 400] == \
        [t("dash_err_ticket_category_limit", limit=2)] * 2
    assert len(await names(guild)) == 2
    assert len(discord_categories(guild)) == 2   # keine überzähligen Kategorien bei Discord


async def test_fenster_offen_inzwischen_voll(guild):
    """Beim Öffnen war noch Platz; beim Absenden nicht mehr — keine Kategorie, weder bei Discord noch gespeichert."""
    await add(guild, "Kat 0")
    modal = await open_modal(guild)
    await add(guild, "Kat 1")   # inzwischen anderswo angelegt (zweites Fenster, Dashboard)

    interaction = await submit(modal, guild, "Zu viel")

    assert await names(guild) == ["Kat 0", "Kat 1"]
    assert discord_categories(guild) == []
    assert upsell_of(interaction).description == t("premium_upsell_ticket_limit_desc", limit=2, max=10)


async def test_zwei_fenster_gleichzeitig_abgeschickt(guild):
    await add(guild, "Kat 0")
    first, second = await open_modal(guild), await open_modal(guild)   # beide noch unter dem Limit geöffnet
    await asyncio.gather(submit(first, guild, "Eins"), submit(second, guild, "Zwei"))
    assert len(await names(guild)) == 2
    assert len(discord_categories(guild)) == 1


async def test_fenster_und_dashboard_gleichzeitig(dash, guild):
    await add(guild, "Kat 0")
    modal = await open_modal(guild)
    await asyncio.gather(
        dash.action("tickets", "create-category", {"name": "Dashboard"}),
        submit(modal, guild, "Fenster"),
    )
    assert len(await names(guild)) == 2
    assert len(discord_categories(guild)) == 1
