"""Eigene Inhalte entfernen und Server sperren (cogs/owner_tools.py, db_content_blocks, stream_schedule):
nach einer Meldung rechtswidriger Inhalte (Nutzungsbedingungen §6)."""
import base64
import io
import types
from datetime import datetime, timedelta, UTC

import pytest
from discord import app_commands
from PIL import Image

from cogs.owner_tools import OwnerTools, content_status, run_content_action
from config import OWNER_ID
from database import db_content_blocks, db_settings, db_stream_schedule
from systems import stream_schedule
from systems.stream_schedule import ScheduleError
from tests.conftest import query_one, run, set_premium, t
from tests.fakes import FakeInteraction, not_found
from tests.stream_schedule_fakes import cover, follow, segment

TEXT = "Heute {category}! Mehr: {link}"
SOON = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)


@pytest.fixture(autouse=True)
def released(monkeypatch):
    monkeypatch.setattr(stream_schedule, "RELEASED", True)


def picture() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1600, 900), (30, 160, 90)).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def eigenes(bot, guild, twitch):
    """Premium-Server mit eingeschaltetem Streamplan, eigenem Text und eigenem Bild; ein Event ist angelegt."""
    async def setup():
        await set_premium(guild)
        twitch.covers["32982"] = cover()
        twitch.plan("tw-1", segment("a", SOON, category_id="32982"))
        guild.mc_id = await follow(guild)
        await stream_schedule.sync_all(bot)
        [event] = guild.events_by_id.values()
        guild.banner_image = event.image
        await stream_schedule.set_custom_text(bot, guild.id, guild.mc_id, TEXT)
        await stream_schedule.set_custom_image(bot, guild.id, guild.mc_id, picture())
        assert event.description.startswith("Heute") and event.image != guild.banner_image
        guild.event = event
    run(setup())
    return guild


# ── Entfernen ────────────────────────────────────────────────────────────────────────────────

async def test_entfernen_raeumt_texte_und_bilder_weg_und_gleicht_ab(bot, eigenes):
    message = await run_content_action(bot, eigenes.id, "remove", None)
    assert "1 Eintrag" in message

    assert await db_stream_schedule.get_custom_meta(eigenes.id) == {}
    [sync_row] = await db_stream_schedule.get_syncs_for_guild(eigenes.id)
    assert sync_row["image_source"] == stream_schedule.IMAGE_BANNER
    assert not eigenes.event.description.startswith("Heute")   # Standardtext
    assert eigenes.event.image == eigenes.banner_image          # Spiel-Banner statt eigenem Bild
    assert not await db_content_blocks.is_blocked(eigenes.id)  # nur entfernt, nicht gesperrt

    await stream_schedule.set_custom_text(bot, eigenes.id, eigenes.mc_id, TEXT)   # weiter möglich


# ── Sperren ──────────────────────────────────────────────────────────────────────────────────

async def test_sperren_entfernt_und_verhindert_neue_inhalte(bot, eigenes):
    message = await run_content_action(bot, eigenes.id, "block", "Meldung vom 30.11.")
    assert "gesperrt" in message
    assert await db_stream_schedule.get_custom_meta(eigenes.id) == {}
    assert (await db_content_blocks.get_block(eigenes.id))["reason"] == "Meldung vom 30.11."

    for setter, value in ((stream_schedule.set_custom_text, TEXT), (stream_schedule.set_custom_image, picture())):
        with pytest.raises(ScheduleError) as error:
            await setter(bot, eigenes.id, eigenes.mc_id, value)
        assert error.value.reason == "blocked"
    # Zurücksetzen bleibt erlaubt
    await stream_schedule.set_custom_text(bot, eigenes.id, eigenes.mc_id, None)
    await stream_schedule.set_custom_image(bot, eigenes.id, eigenes.mc_id, None)

    assert "aufgehoben" in await run_content_action(bot, eigenes.id, "unblock", None)
    await stream_schedule.set_custom_text(bot, eigenes.id, eigenes.mc_id, TEXT)
    assert "nicht gesperrt" in await run_content_action(bot, eigenes.id, "unblock", None)


async def test_sperre_ueberlebt_das_loeschen_der_serverdaten(eigenes, bot):
    """Sonst ließe sich eine Sperre durch Rauswerfen und neu Einladen umgehen."""
    await run_content_action(bot, eigenes.id, "block", None)
    assert await db_settings.delete_guild_data([eigenes.id])
    assert await db_content_blocks.is_blocked(eigenes.id)
    assert await query_one("SELECT 1 AS x FROM stream_schedule_custom WHERE guild_id = %s", eigenes.id) is None


async def test_dashboard_meldet_die_sperre(dash, eigenes, bot):
    await run_content_action(bot, eigenes.id, "block", None)
    image = base64.b64encode(picture()).decode()
    error = await dash.error("stream_alerts", "schedule-custom", {"monitored_channel_id": str(eigenes.mc_id), "image": image})
    assert error == t("dash_err_sched_blocked")


# ── Anzeigen ─────────────────────────────────────────────────────────────────────────────────

async def test_anzeigen_zeigt_inhaber_sperre_und_texte_aber_kein_bild(bot, eigenes):
    status = await content_status(bot, eigenes.id)
    assert eigenes.name in status and str(eigenes.owner_id) in status
    assert "Nicht gesperrt" in status
    assert "eigenes Bild" in status and "Heute {category}! Mehr: {link}" in status
    assert "cdn" not in status and "http" not in status   # das Bild selbst wird nie angezeigt

    await run_content_action(bot, eigenes.id, "block", "Spam")
    status = await content_status(bot, eigenes.id)
    assert "**Gesperrt**" in status and "Spam" in status
    assert "Keine eigenen" in status


async def test_inhaber_steht_mit_namen_da(bot, eigenes):
    """Auch wenn der Inhaber nicht im Mitglieder-Cache ist: Name per Discord-API, sonst wenigstens die ID."""
    eigenes.owner_member.name = "rusirda_"
    status = await content_status(bot, eigenes.id)
    assert f"<@{eigenes.owner_id}> · rusirda\\_ (`{eigenes.owner_id}`)" in status   # Unterstrich escaped

    del eigenes.members_by_id[eigenes.owner_id]
    fetched = []

    async def fetch_user(user_id):
        fetched.append(user_id)
        return types.SimpleNamespace(id=user_id, name="nur_per_api")
    bot.fetch_user = fetch_user
    assert "nur\\_per\\_api" in await content_status(bot, eigenes.id)
    assert fetched == [eigenes.owner_id]

    async def fetch_user_fails(user_id):
        raise not_found(10013)   # Unknown User
    bot.fetch_user = fetch_user_fails
    status = await content_status(bot, eigenes.id)
    assert f"**Inhaber:** <@{eigenes.owner_id}> (`{eigenes.owner_id}`)" in status


async def test_anzeigen_fuer_server_ohne_nexus(bot):
    status = await content_status(bot, 123456789)
    assert "nicht (mehr) auf dem Server" in status and "Keine eigenen" in status


async def test_langer_text_wird_gekuerzt(bot, eigenes):
    await stream_schedule.set_custom_text(bot, eigenes.id, eigenes.mc_id, "x" * 300)
    status = await content_status(bot, eigenes.id)
    assert "x" * 120 + "…" in status and "x" * 121 not in status


# ── Befehl ───────────────────────────────────────────────────────────────────────────────────

def choice(value: str) -> app_commands.Choice[str]:
    return app_commands.Choice(name=value, value=value)


async def test_nur_fuer_den_owner(bot, eigenes):
    cog = OwnerTools(bot)
    inter = FakeInteraction(eigenes)   # Admin des Servers, nicht der Bot-Owner
    await cog.owner_content.callback(cog, inter, str(eigenes.id), choice("block"), None)
    assert "Nicht autorisiert" in inter.sent[-1]["content"]
    assert not await db_content_blocks.is_blocked(eigenes.id)
    assert await db_stream_schedule.get_custom_meta(eigenes.id) != {}

    inter = FakeInteraction(eigenes)
    inter.user = types.SimpleNamespace(id=OWNER_ID)
    await cog.owner_content.callback(cog, inter, "abc", choice("status"), None)
    assert "Ungültige Server-ID" in inter.sent[-1]["content"]

    await cog.owner_content.callback(cog, inter, str(eigenes.id), choice("block"), "Test")
    assert inter.sent[-1]["ephemeral"] is True
    assert await db_content_blocks.is_blocked(eigenes.id)
