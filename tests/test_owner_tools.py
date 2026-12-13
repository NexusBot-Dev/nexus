"""Owner-Befehle als Gruppe /owner … (cogs/owner_tools.py): nur im Support-Server, nur für Admins sichtbar,
nur der Bot-Owner darf sie ausführen. Die einzelnen Befehle testen test_content_blocks.py und test_member_leave.py."""
import asyncio
import types

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.owner_tools import OwnerTools
from emojis import NexusEmojis
from config import settings
from database import db_settings
from tests.conftest import add_guild, query
from tests.test_member_leave import click
from tests.fakes import FakeGuild, FakeInteraction

SUBCOMMANDS = {"broadcast", "command-permissions", "content", "locale-apply", "locale-check", "member-cleanup", "user-count"}


def test_gruppe_nur_im_support_server_und_fuer_admins():
    group = OwnerTools.owner
    assert isinstance(group, app_commands.Group)
    assert group.name == "owner"
    assert group._guild_ids == [settings().support_guild_id]
    assert group.default_permissions == discord.Permissions(administrator=True)
    assert {command.name for command in group.commands} == SUBCOMMANDS


async def test_registrierung_nur_im_support_server():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    await bot.add_cog(OwnerTools(bot))
    support = discord.Object(settings().support_guild_id)
    assert [command.name for command in bot.tree.get_commands(guild=support)] == ["owner"]
    assert bot.tree.get_commands() == []   # nicht global
    names = {command.qualified_name for command in bot.tree.walk_commands(guild=support)}
    assert names == {"owner"} | {f"owner {name}" for name in SUBCOMMANDS}


def _call(cog, name: str, inter, *args):
    command = next(c for c in OwnerTools.owner.commands if c.name == name)
    return command.callback(cog, inter, *args)


async def test_nur_der_owner(guild, bot):
    cog = OwnerTools(bot)
    calls = {
        "broadcast": (),
        "user-count": (),
        "content": (str(guild.id), app_commands.Choice(name="Anzeigen", value="status"), None),
        "member-cleanup": (None,),
        "command-permissions": (None,),
        "locale-check": (),
        "locale-apply": (),
    }
    assert set(calls) == SUBCOMMANDS
    for name, args in calls.items():
        inter = FakeInteraction(guild)   # Admin, aber nicht der Bot-Owner
        defers = []
        original_defer = inter.response.defer

        async def defer(**kwargs):
            defers.append(kwargs)
            await original_defer(**kwargs)
        inter.response.defer = defer
        await _call(cog, name, inter, *args)
        assert defers == [{"ephemeral": True}], name   # sonst wäre die spätere Antwort öffentlich
        assert [m["content"] for m in inter.sent] == [inter.sent[0]["content"]], name
        assert "Nicht autorisiert" in inter.sent[0]["content"], name
        assert inter.sent[0].get("ephemeral") is True, name


async def test_user_count(guild, bot):
    second, third = await add_guild(bot), await add_guild(bot, "Dritter Server")
    guild._member_count, second._member_count, third._member_count = 7_500, 4_000, None   # None: unbekannt
    cog = OwnerTools(bot)
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    await _call(cog, "user-count", inter)
    assert inter.sent[-1]["content"] == "📊 11.500 eindeutige Nutzer über 3 Server (Schwelle: 10.000)"
    assert inter.sent[-1]["ephemeral"] is True


async def test_broadcast_fragt_nach_dem_ziel(guild, bot):
    cog = OwnerTools(bot)
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    await _call(cog, "broadcast", inter)
    assert inter.sent[-1]["content"] == "An wen soll gesendet werden?"
    assert inter.sent[-1]["ephemeral"] is True
    assert len(inter.sent[-1]["view"].children) == 3


# ─── /owner command-permissions ───────────────────────────────────────────────────────────────────

APP_ID = 4242
ADD_XP, WIPE_XP, OWNER_CMD = 501, 502, 503
ROLE, USER, CHANNEL = 1, 2, 3


def _overrides(command_id: int, *types_: int) -> dict:
    return {"id": str(command_id), "application_id": str(APP_ID), "guild_id": "1",
            "permissions": [{"id": str(i), "type": t, "permission": True} for i, t in enumerate(types_)]}


@pytest.fixture
def discord_api(bot):
    """Antworten von Discord: Befehle (global + Support-Server) und eigene Rechte je Server."""
    api = types.SimpleNamespace(per_guild={}, failing=set(), requests=[], fetches=[])

    async def get_guild_application_command_permissions(application_id, guild_id):
        api.requests.append((application_id, guild_id))
        if guild_id in api.failing:
            raise discord.HTTPException(types.SimpleNamespace(status=500, reason="Fehler"), "kaputt")
        return api.per_guild.get(guild_id, [])

    async def fetch_commands(*, guild=None):
        api.fetches.append(guild.id if guild else None)
        if guild is None:
            return [types.SimpleNamespace(id=ADD_XP, name="add_xp"), types.SimpleNamespace(id=WIPE_XP, name="wipe_xp")]
        return [types.SimpleNamespace(id=OWNER_CMD, name="owner")]

    bot.application_id = APP_ID
    bot.http = types.SimpleNamespace(get_guild_application_command_permissions=get_guild_application_command_permissions)
    bot.tree = types.SimpleNamespace(fetch_commands=fetch_commands)
    return api


async def _run_permissions(bot, guild, command=None) -> str:
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    await _call(OwnerTools(bot), "command-permissions", inter, command)
    [message] = inter.sent
    assert message["ephemeral"] is True
    return message["content"]


async def test_command_permissions_nichts_geaendert(guild, bot, discord_api):
    await add_guild(bot)
    text = await _run_permissions(bot, guild)
    assert text == f"{NexusEmojis.CHECKMARK} Auf keinem der 2 Server sind eigene Befehlsrechte gesetzt."
    assert sorted(g for _, g in discord_api.requests) == sorted(bot.guilds_by_id)   # jeder Server einmal
    assert {a for a, _ in discord_api.requests} == {APP_ID}
    assert discord_api.fetches == [None, settings().support_guild_id]


async def test_command_permissions_uebersicht(guild, bot, discord_api):
    second, third = await add_guild(bot), await add_guild(bot, "Dritter Server")
    discord_api.per_guild = {
        guild.id: [_overrides(ADD_XP, ROLE), _overrides(APP_ID, CHANNEL)],
        second.id: [_overrides(ADD_XP, ROLE, USER)],
        third.id: [_overrides(999, ROLE)],
    }
    text = await _run_permissions(bot, guild)
    assert text.splitlines() == [
        "**Eigene Befehlsrechte auf 3 von 3 Servern:**",
        "- `/add_xp`: 2 Server",
        "- (ganzer Bot): 1 Server",
        "- (unbekannt: 999): 1 Server",
        "Details zu einem Befehl: `/owner command-permissions command:<name>`",
    ]


async def test_command_permissions_details_zu_einem_befehl(guild, bot, discord_api):
    second = await add_guild(bot, "Alpha *Server*")
    discord_api.per_guild = {
        guild.id: [_overrides(WIPE_XP, ROLE, ROLE, CHANNEL), _overrides(ADD_XP, USER)],
        second.id: [_overrides(WIPE_XP, USER)],
    }
    text = await _run_permissions(bot, guild, " /wipe_xp ")
    assert text.splitlines() == [
        "**`/wipe_xp`: eigene Rechte auf 2 von 2 Servern**",
        f"- **Alpha \\*Server\\*** (`{second.id}`): 1 Nutzer",
        f"- **Testserver** (`{guild.id}`): 2 Rollen, 1 Kanal",
    ]
    text = await _run_permissions(bot, guild, "set_level")
    assert text == f"{NexusEmojis.CHECKMARK} Für `/set_level` sind auf keinem der 2 Server eigene Rechte gesetzt."


async def test_command_permissions_nicht_abrufbare_server(guild, bot, discord_api):
    second = await add_guild(bot)
    discord_api.failing = {second.id}
    discord_api.per_guild = {guild.id: [_overrides(ADD_XP, ROLE)]}
    text = await _run_permissions(bot, guild)
    assert text.splitlines()[0] == "**Eigene Befehlsrechte auf 1 von 1 Servern:**"
    assert text.splitlines()[-1] == f"{NexusEmojis.WARNING} 1 Server übersprungen (nicht abrufbar): `{second.id}`"


async def test_command_permissions_lange_liste_wird_gekuerzt(guild, bot, discord_api):
    guilds = [guild] + [await add_guild(bot, f"Server mit recht langem Namen Nummer {i:03}") for i in range(60)]
    discord_api.per_guild = {g.id: [_overrides(ADD_XP, ROLE)] for g in guilds}
    text = await _run_permissions(bot, guild, "add_xp")
    assert len(text) <= 2000
    lines = text.splitlines()
    assert lines[0] == "**`/add_xp`: eigene Rechte auf 61 von 61 Servern**"
    shown = len(lines) - 2
    assert 0 < shown < 61
    assert lines[-1] == f"- … und {61 - shown} weitere Server"


# ── /owner locale-check ─────────────────────────────────────────────────────────────────────────

async def _locale_guild(bot, name: str, *, nexus: str | None, discord_locale: str, community: bool) -> FakeGuild:
    g = bot.add_guild(FakeGuild(name=name, locale=discord_locale))
    g.features = ["COMMUNITY"] if community else []
    if nexus is not None:
        await query("INSERT INTO guild_settings (guild_id, locale) VALUES (%s, %s)", g.id, nexus)
    return g


async def _run_locale_check(bot, guild) -> str:
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    await _call(OwnerTools(bot), "locale-check", inter)
    [message] = inter.sent
    assert message["ephemeral"] is True
    return message["content"]


async def test_locale_check_uebersicht(guild, bot):
    # guild-Fixture: Nexus de, Discord de, ohne Community
    await _locale_guild(bot, "Community DE", nexus="de", discord_locale="de", community=True)
    await _locale_guild(bot, "Community EN 1", nexus="de", discord_locale="en", community=True)
    await _locale_guild(bot, "Community EN 2", nexus="de", discord_locale="en-GB", community=True)
    brasil = await _locale_guild(bot, "Brasil *Server*", nexus="de", discord_locale="pt-BR", community=True)
    await _locale_guild(bot, "Klein EN", nexus="de", discord_locale="en", community=False)
    await _locale_guild(bot, "France", nexus="de", discord_locale="fr", community=True)
    await _locale_guild(bot, "Englisch", nexus="en", discord_locale="en", community=True)
    espana = await _locale_guild(bot, "España", nexus="en", discord_locale="es-ES", community=True)
    await _locale_guild(bot, "Schon pt", nexus="pt", discord_locale="pt-BR", community=True)
    await _locale_guild(bot, "Ohne Zeile", nexus=None, discord_locale="de", community=True)
    gone = await _locale_guild(bot, "Verlassen", nexus="de", discord_locale="es-ES", community=True)
    await query("UPDATE guild_settings SET left_at = NOW() WHERE guild_id = %s", gone.id)

    text = await _run_locale_check(bot, guild)
    assert len(text) <= 2000
    assert text.splitlines() == [
        "**Sprache in Nexus und Discord (10 Server)**",
        "**Nexus `de`: 7**",
        "- Community, Discord `en`: 2",
        "- Community, Discord `de`: 1",
        "- Community, Discord `pt`: 1",
        "- Community, Discord andere Sprache: 1",
        "- ohne Community: 2",
        "**Nexus `en`: 2**",
        "- Community, Discord `en`: 1",
        "- Community, Discord `es`: 1",
        "**Nexus `pt`: 1**",
        "- Community, Discord `pt`: 1",
        f"{NexusEmojis.WARNING} 2 Server ohne Einstellungen in der Datenbank",
        "",
        "**Kandidaten (Community, Discord es/pt, Nexus anders): 2**",
        f"- **Brasil \\*Server\\*** (`{brasil.id}`): Nexus `de`, Discord `pt`",
        f"- **España** (`{espana.id}`): Nexus `en`, Discord `es`",
        "Nur lesend: Es wurde nichts umgestellt.",
    ]


async def test_locale_check_aendert_nichts(guild, bot):
    g = await _locale_guild(bot, "Brasil", nexus="de", discord_locale="pt-BR", community=True)
    before = await query("SELECT guild_id, locale FROM guild_settings ORDER BY guild_id")
    await _run_locale_check(bot, guild)
    assert await query("SELECT guild_id, locale FROM guild_settings ORDER BY guild_id") == before
    assert {"guild_id": g.id, "locale": "de"} in before


async def test_locale_check_ohne_kandidaten(guild, bot):
    text = await _run_locale_check(bot, guild)
    assert text.splitlines() == [
        "**Sprache in Nexus und Discord (1 Server)**",
        "**Nexus `de`: 1**",
        "- ohne Community: 1",
        "",
        "Kandidaten (Community, Discord es/pt, Nexus anders): keine",
        "Nur lesend: Es wurde nichts umgestellt.",
    ]


async def test_locale_check_lange_kandidatenliste_wird_gekuerzt(guild, bot):
    for i in range(25):
        await _locale_guild(bot, f"Servidor {i:02}", nexus="de", discord_locale="es-419", community=True)
    text = await _run_locale_check(bot, guild)
    assert len(text) <= 2000
    lines = text.splitlines()
    assert "**Kandidaten (Community, Discord es/pt, Nexus anders): 25**" in lines
    assert lines[-2] == "- … und 15 weitere Server"
    assert sum(line.startswith("- **Servidor") for line in lines) == 10


# ── /owner locale-apply ─────────────────────────────────────────────────────────────────────────

async def _start_locale_apply(bot, guild):
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    return inter, asyncio.create_task(_call(OwnerTools(bot), "locale-apply", inter))


async def _locales() -> dict[int, str]:
    return {r["guild_id"]: r["locale"] for r in await query("SELECT guild_id, locale FROM guild_settings")}


async def _apply_cases(bot) -> dict[str, FakeGuild]:
    return {
        "brasil": await _locale_guild(bot, "Brasil *Server*", nexus="de", discord_locale="pt-BR", community=True),
        "comunidade": await _locale_guild(bot, "Comunidade", nexus="de", discord_locale="pt-BR", community=True),
        "espana": await _locale_guild(bot, "España", nexus="de", discord_locale="es-419", community=True),
        "deutsch": await _locale_guild(bot, "Deutsch", nexus="de", discord_locale="de", community=True),
        "community_en": await _locale_guild(bot, "Community EN", nexus="de", discord_locale="en-US", community=True),
        "france": await _locale_guild(bot, "France", nexus="de", discord_locale="fr", community=True),
        "japan": await _locale_guild(bot, "日本", nexus="de", discord_locale="ja", community=True),
        "france_klein": await _locale_guild(bot, "France klein", nexus="de", discord_locale="fr", community=False),
        "france_pt": await _locale_guild(bot, "France pt", nexus="pt", discord_locale="fr", community=True),
        "ohne_community": await _locale_guild(bot, "Klein BR", nexus="de", discord_locale="pt-BR", community=False),
        "bewusst_en": await _locale_guild(bot, "Bewusst EN", nexus="en", discord_locale="pt-BR", community=True),
        "ohne_zeile": await _locale_guild(bot, "Ohne Zeile", nexus=None, discord_locale="es-ES", community=True),
    }


async def test_locale_apply_bestaetigen(guild, bot):
    g = await _apply_cases(bot)
    before = await _locales()
    inter, task = await _start_locale_apply(bot, guild)
    await click(inter, "confirm")
    await task
    assert all(m["ephemeral"] for m in inter.sent)
    assert inter.sent[0]["content"].splitlines() == [
        "**5 Server von `de` umstellen:** 2 auf `en`, 2 auf `pt`, 1 auf `es`",
        f"- **Brasil \\*Server\\*** (`{g['brasil'].id}`): `de` → `pt`",
        f"- **Comunidade** (`{g['comunidade'].id}`): `de` → `pt`",
        f"- **España** (`{g['espana'].id}`): `de` → `es`",
        f"- **France** (`{g['france'].id}`): `de` → `en`",
        f"- **日本** (`{g['japan'].id}`): `de` → `en`",
        "",
        "**Jetzt umstellen?**",
    ]
    assert inter.sent[-1]["content"] == f"{NexusEmojis.CHECKMARK} 5 Server umgestellt (2 auf `en`, 2 auf `pt`, 1 auf `es`)."
    expected = before | {g["brasil"].id: "pt", g["comunidade"].id: "pt", g["espana"].id: "es",
                         g["france"].id: "en", g["japan"].id: "en"}
    assert await _locales() == expected
    assert g["ohne_zeile"].id not in expected


async def test_locale_apply_abbrechen(guild, bot):
    await _apply_cases(bot)
    before = await _locales()
    inter, task = await _start_locale_apply(bot, guild)
    await click(inter, "cancel")
    await task
    assert inter.sent[-1]["content"] == "Abgebrochen, nichts umgestellt."
    assert await _locales() == before


async def test_locale_apply_inzwischen_geaendert(guild, bot):
    g = await _apply_cases(bot)
    inter, task = await _start_locale_apply(bot, guild)
    for _ in range(200):   # Vorschau steht, dann stellt ein Admin selbst um
        if inter.sent:
            break
        await asyncio.sleep(0.01)
    await db_settings.set_locale(g["espana"].id, "en")
    await click(inter, "confirm")
    await task
    assert inter.sent[-1]["content"] == (f"{NexusEmojis.CHECKMARK} 4 Server umgestellt (2 auf `en`, 2 auf `pt`). "
                                         "1 übersprungen (Sprache inzwischen geändert).")
    assert (await _locales())[g["espana"].id] == "en"


async def test_locale_apply_nichts_zu_tun(guild, bot):
    await _locale_guild(bot, "Schon pt", nexus="pt", discord_locale="pt-BR", community=True)
    await _locale_guild(bot, "Community DE", nexus="de", discord_locale="de", community=True)
    await _locale_guild(bot, "Community EN", nexus="de", discord_locale="en-GB", community=True)
    inter = FakeInteraction(guild)
    inter.user = types.SimpleNamespace(id=settings().owner_id)
    await asyncio.wait_for(_call(OwnerTools(bot), "locale-apply", inter), 5)   # keine Rückfrage, auf die er wartet
    [message] = inter.sent
    assert message["content"] == (f"{NexusEmojis.CHECKMARK} Nichts umzustellen: Kein Community-Server mit einer "
                                  "anderen Discord-Sprache als `de`/`en` hat in Nexus noch `de`.")
    assert "view" not in message


async def test_locale_apply_lange_liste_wird_gekuerzt(guild, bot):
    guilds = [await _locale_guild(bot, f"Servidor com um nome bem comprido número {i:03}", nexus="de",
                                  discord_locale="pt-BR", community=True) for i in range(60)]
    inter, task = await _start_locale_apply(bot, guild)
    await click(inter, "confirm")
    await task
    text = inter.sent[0]["content"]
    assert len(text) <= 2000
    lines = text.splitlines()
    shown = sum(line.startswith("- **Servidor") for line in lines)
    assert 0 < shown < 60
    assert f"- … und {60 - shown} weitere Server" in lines
    assert inter.sent[-1]["content"] == f"{NexusEmojis.CHECKMARK} 60 Server umgestellt (60 auf `pt`)."
    assert {(await _locales())[g.id] for g in guilds} == {"pt"}
