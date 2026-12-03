"""Shield: Wiederherstellen nach einem Angriff (cogs/shield.py) – gelöschte Rollen samt alter Position,
Servername, Icon und Banner.

Ablauf wie in echt: Discord meldet erst die Aktion (on_guild_role_delete / on_guild_update, Shield merkt sich
den alten Stand – alte Bilder aus der Sicherung, systems/shield_assets.py), dann den Audit-Log-Eintrag des Täters. Drei Aktionen in kurzer Zeit erreichen die
Vorwarnstufe: wiederherstellen, niemanden bestrafen."""
import asyncio
import types

import discord
import pytest

from cogs import shield
from database import db_automod, db_settings
from systems import shield_assets
from tests.conftest import run, t
from tests.fakes import FakeAsset, FakeMember

ROLE_DELETE = discord.AuditLogAction.role_delete
GUILD_UPDATE = discord.AuditLogAction.guild_update


@pytest.fixture(autouse=True)
def shield_state(monkeypatch):
    for state in (shield._shield_action_tracker, shield._restore_cache, shield._restore_flagged,
                  shield._restore_actors, shield._shield_initiated_bans, shield._quarantined_users,
                  shield._guild_restoring):
        state.clear()
    monkeypatch.setattr(shield, "RESTORE_STAGGER_SECONDS", 0)

    async def nichts(*args):
        return None
    monkeypatch.setattr(shield, "_release_quarantine", nichts)

    async def einladungen_pausiert(guild):   # roher HTTP-Aufruf an Discord, den die Fakes nicht nachbauen
        return True
    monkeypatch.setattr(shield, "_pause_all_invites", einladungen_pausiert)


@pytest.fixture
def log_channel(guild):
    channel = guild.add_text_channel("mod-log")
    run(db_settings.update_guild(guild.id, log_channel_id=channel.id))
    run(db_automod.set_antinuke(guild.id, True))
    return channel


@pytest.fixture
def cog(bot):
    c = shield.Shield.__new__(shield.Shield)   # ohne __init__: der startet die Aufräum-Schleife
    c.bot = bot
    return c


@pytest.fixture
def attacker(guild):
    member = FakeMember(guild, "angreifer", [])
    guild.members_by_id[member.id] = member
    return member


async def delete_roles(cog, guild, attacker, *roles):
    """Löscht die Rollen wie Discord: erst das Gateway-Ereignis, dann der Audit-Log-Eintrag."""
    for role in roles:
        guild.role_list.remove(role)
        await cog.on_guild_role_delete(role)
    for role in roles:
        await cog.on_audit_log_entry_create(types.SimpleNamespace(
            guild=guild, user=attacker, action=ROLE_DELETE, target=types.SimpleNamespace(id=role.id),
            extra=None, before=None, after=None,
        ))


def restored(guild, name):
    roles = [r for r in guild.role_list if r.name == name]
    assert len(roles) == 1, f"{name}: {len(roles)} Rollen"
    return roles[0]


def log_text(channel):
    return "\n".join(f.value for m in channel.messages.values() for e in m.embeds for f in e.fields)


# Bot-Rolle „Nexus“ steht auf 8, Mod auf 5, Admin auf 10 (tests/fakes.FakeGuild)

async def test_rollen_kommen_mit_eigenschaften_und_alter_position_zurueck(cog, guild, attacker, log_channel):
    vip = guild.add_role("VIP", 2)
    vip.color, vip.hoist, vip.mentionable = discord.Color(0xFF0000), True, True
    helfer = guild.add_role("Helfer", 4, kick_members=True)
    streamer = guild.add_role("Streamer", 6)

    await delete_roles(cog, guild, attacker, vip, helfer, streamer)

    neu_vip, neu_helfer, neu_streamer = (restored(guild, n) for n in ("VIP", "Helfer", "Streamer"))
    assert (neu_vip.position, neu_helfer.position, neu_streamer.position) == (2, 4, 6)
    assert neu_vip.id != vip.id   # neu angelegt, nicht dieselbe Rolle
    assert (neu_vip.color.value, neu_vip.hoist, neu_vip.mentionable) == (0xFF0000, True, True)
    assert neu_helfer.permissions.kick_members
    # alle Positionen in einem einzigen Aufruf
    assert [c for c in guild.calls if c[0] == "guild.edit_role_positions"] == [
        ("guild.edit_role_positions", {neu_vip.id: 2, neu_helfer.id: 4, neu_streamer.id: 6}),
    ]
    assert f"3 {t('shield_log_restore_roles')}" in log_text(log_channel)
    assert t("shield_log_restore_roles_capped", count=0).split("(")[0] not in log_text(log_channel)


async def test_rolle_ueber_nexus_landet_direkt_darunter_mit_hinweis(cog, guild, attacker, log_channel):
    oben = guild.add_role("Über Nexus", 9)
    a, b = guild.add_role("A", 3), guild.add_role("B", 4)

    await delete_roles(cog, guild, attacker, oben, a, b)

    assert restored(guild, "Über Nexus").position == guild.me.top_role.position - 1
    assert (restored(guild, "A").position, restored(guild, "B").position) == (3, 4)
    assert t("shield_log_restore_roles_capped", count=1) in log_text(log_channel)


async def test_position_scheitert_rollen_sind_trotzdem_da(cog, guild, attacker, log_channel, monkeypatch):
    roles = [guild.add_role(n, p) for n, p in (("A", 2), ("B", 3), ("C", 4))]

    async def abgelehnt(*args, **kwargs):
        raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    monkeypatch.setattr(guild, "edit_role_positions", abgelehnt)

    await delete_roles(cog, guild, attacker, *roles)

    for name in ("A", "B", "C"):
        assert restored(guild, name).position == 1   # angelegt, aber unten geblieben
    assert t("shield_log_restore_roles_capped", count=3) in log_text(log_channel)


async def test_geloeschte_rolle_merkt_sich_die_position(cog, guild):
    rolle = guild.add_role("Merken", 6)
    guild.role_list.remove(rolle)
    await cog.on_guild_role_delete(rolle)

    [eintrag] = shield._restore_cache[guild.id]
    assert eintrag["type"] == "role"
    assert eintrag["data"]["position"] == 6


async def test_vorwarnstufe_auch_mit_position(cog, guild, attacker, log_channel, monkeypatch):
    """Drei Löschungen in normalem Tempo (Punktzahl 3): Vorwarnung – wiederherstellen, aber niemanden bestrafen.
    (Die anderen Tests löschen im Bot-Tempo, das ergibt die volle Strafstufe.)"""
    monkeypatch.setattr(shield, "_calc_tempo", lambda actions: (None, 1.0))
    a, b, c = guild.add_role("A", 3), guild.add_role("B", 6), guild.add_role("C", 2)

    await delete_roles(cog, guild, attacker, a, b, c)

    assert (restored(guild, "A").position, restored(guild, "B").position, restored(guild, "C").position) == (3, 6, 2)
    assert attacker.id in guild.members_by_id and not any(c[0] == "member.edit_roles" for c in guild.calls)


# ─── Servername, Icon, Banner ──────────────────────────────────────────────

@pytest.fixture
def server(guild, log_channel):
    """Server mit Icon und Banner, Shield aktiv, Bilder gesichert (wie nach dem Einschalten)."""
    guild.name = "Original"
    guild.icon = FakeAsset(f"https://cdn.discordapp.com/icons/{guild.id}/alt-icon.png", image=b"altes-icon")
    guild.banner = FakeAsset(f"https://cdn.discordapp.com/banners/{guild.id}/alt-banner.png", image=b"alter-banner")
    guild.features = ["BANNER"]
    run(shield_assets.refresh(guild))
    return guild


async def change_server(cog, guild, actor, **changes):
    """Ändert den Server wie Discord: erst das Gateway-Ereignis, dann der Audit-Log-Eintrag.
    Das alte Bild ist danach nicht mehr ladbar – Discord löscht es sofort vom CDN."""
    before = types.SimpleNamespace(name=guild.name, icon=guild.icon, banner=guild.banner)
    for field in ("icon", "banner"):
        if field in changes and getattr(guild, field) is not None:
            getattr(guild, field).fail = True
    for field, value in changes.items():
        setattr(guild, field, value)
    await cog.on_guild_update(before, guild)
    await cog.on_audit_log_entry_create(types.SimpleNamespace(
        guild=guild, user=actor, action=GUILD_UPDATE, target=guild, extra=None,
        before=types.SimpleNamespace(**{f: getattr(before, f) for f in changes}),
        after=types.SimpleNamespace(**changes),
    ))


def fremd(name):
    return FakeAsset(f"https://cdn.discordapp.com/icons/1/{name}.png", image=name.encode())


def server_edits(guild):
    return [c[1] for c in guild.calls if c[0] == "guild.edit"]


async def sicherungen_fertig():
    while shield_assets._tasks:
        await asyncio.gather(*shield_assets._tasks)


async def gesichert(guild):
    await sicherungen_fertig()
    return await db_automod.get_shield_assets(guild.id)


async def test_name_icon_banner_kommen_zurueck_auch_nach_mehrfacher_aenderung(cog, server, attacker, log_channel):
    await change_server(cog, server, attacker, name="Gehackt 1", icon=fremd("hacker"))
    await sicherungen_fertig()   # jetzt ist das Angreifer-Icon gesichert – das gute steckt im Restore-Cache
    await change_server(cog, server, attacker, name="Gehackt 2", banner=fremd("hacker-banner"))
    await delete_roles(cog, server, attacker, server.add_role("VIP", 2))

    assert server.name == "Original"   # Stand vor der ersten Änderung, nicht "Gehackt 1"
    assert server.icon.image == b"altes-icon"
    assert server.banner.image == b"alter-banner"
    assert server_edits(server) == [{"name": "Original", "icon": b"altes-icon", "banner": b"alter-banner"}]   # ein Aufruf
    restored(server, "VIP")
    text = log_text(log_channel)
    assert f"{t('shield_log_restore_server_name')}, {t('shield_log_restore_server_icon')}, {t('shield_log_restore_server_banner')}" in text
    assert "Server:" not in text
    assert t("shield_log_restore_icon_unavailable") not in text


async def test_nach_dem_restore_ist_das_zurueckgesetzte_bild_gesichert(cog, server, attacker, log_channel):
    """Sonst fehlt beim nächsten Angriff die Sicherung: Discord gibt dem zurückgesetzten Icon eine neue Kennung."""
    await change_server(cog, server, attacker, icon=fremd("hacker"))
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))
    assert server.icon.image == b"altes-icon"

    # Discord meldet Nexus' eigene Änderung zurück
    await cog.on_guild_update(types.SimpleNamespace(name=server.name, icon=fremd("hacker"), banner=server.banner), server)
    assert (await gesichert(server))["icon"] == (server.icon.key, b"altes-icon")
    assert not [e for e in shield._restore_cache.get(server.id, []) if e["type"] == "guild"]   # nicht erneut gemerkt


async def test_einmal_umbenennen_loest_nichts_aus(cog, server, attacker, log_channel):
    await change_server(cog, server, attacker, name="Neuer Name")

    assert server.name == "Neuer Name"
    assert server_edits(server) == [] and not log_channel.messages


async def test_legitime_aenderung_wird_die_neue_sicherung(cog, server, log_channel):
    neu = fremd("neues-logo")
    await change_server(cog, server, server.owner_member, icon=neu)

    assert (await gesichert(server))["icon"] == (neu.key, b"neues-logo")
    assert server_edits(server) == []


async def test_vorher_ohne_icon_wird_das_icon_wieder_entfernt(cog, server, attacker, log_channel):
    server.icon = None
    await change_server(cog, server, attacker, icon=fremd("hacker"))
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.icon is None
    assert server_edits(server) == [{"icon": None}]


async def test_ohne_sicherung_hinweis_name_trotzdem_zurueck(cog, server, attacker, log_channel):
    """Z. B. ein Icon, das gesetzt wurde, während Nexus offline war: Discord hat das alte gelöscht, eine Sicherung gibt es nicht."""
    server.icon = FakeAsset(f"https://cdn.discordapp.com/icons/{server.id}/ungesichert.png", image=b"ungesichert")
    await change_server(cog, server, attacker, name="Gehackt", icon=fremd("hacker"))
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.name == "Original" and server.icon.image == b"hacker"
    assert server_edits(server) == [{"name": "Original"}]
    text = log_text(log_channel)
    assert f"\n{t('shield_log_restore_server_name')}\n" in text   # nur der Name, kein Icon in der Zeile
    assert t("shield_log_restore_icon_unavailable") in text


async def test_banner_ohne_boost_stufe_wird_uebersprungen(cog, server, attacker, log_channel):
    await change_server(cog, server, attacker, name="Gehackt", banner=fremd("hacker-banner"))
    server.features = []   # Boosts sind inzwischen weg
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.name == "Original"
    assert server_edits(server) == [{"name": "Original"}]
    assert t("shield_log_restore_banner_no_boost") in log_text(log_channel)


async def test_ohne_server_verwalten_nur_hinweis_rollen_kommen_trotzdem(cog, server, attacker, log_channel):
    server.bot_role.permissions = discord.Permissions(manage_roles=True, manage_channels=True, ban_members=True,
                                                      moderate_members=True, send_messages=True, view_channel=True)
    await change_server(cog, server, attacker, name="Gehackt")
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.name == "Gehackt"
    restored(server, "A"), restored(server, "B")
    text = log_text(log_channel)
    assert t("shield_log_restore_guild_forbidden") in text
    assert f"\n{t('shield_log_restore_server_name')}" not in text


async def test_vorwarnstufe_setzt_auch_zurueck(cog, server, attacker, log_channel, monkeypatch):
    monkeypatch.setattr(shield, "_calc_tempo", lambda actions: (None, 1.0))   # normales Tempo: Punktzahl 3
    await change_server(cog, server, attacker, name="Gehackt")
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.name == "Original"
    assert not any(c[0] == "member.edit_roles" for c in server.calls)   # niemand bestraft
    assert t("shield_warn_title").split("—")[0].strip() in "\n".join(e.title for m in log_channel.messages.values() for e in m.embeds)


async def test_aenderung_eines_anderen_bleibt(cog, server, attacker, log_channel):
    """Der Owner benennt den Server um, kurz danach greift jemand an: der neue Name des Owners bleibt."""
    await change_server(cog, server, server.owner_member, name="Vom Owner")
    await change_server(cog, server, attacker, icon=fremd("hacker"))
    await delete_roles(cog, server, attacker, server.add_role("A", 2), server.add_role("B", 3))

    assert server.name == "Vom Owner"
    assert server.icon.image == b"altes-icon"
    assert server_edits(server) == [{"icon": b"altes-icon"}]


async def test_andere_server_aenderungen_zaehlen_nicht(cog, server, attacker):
    """Zum Beispiel die Verifizierungsstufe: kein Gewicht, kein Restore-Eintrag."""
    entry = {"action": GUILD_UPDATE, "count": 1, "after": types.SimpleNamespace(verification_level=discord.VerificationLevel.high)}
    assert shield._event_weight(server, [entry], entry) == 0.0
    entry["after"] = types.SimpleNamespace(name="Gehackt")
    assert shield._event_weight(server, [entry], entry) == 1.0

    await cog.on_guild_update(types.SimpleNamespace(name=server.name, icon=server.icon, banner=server.banner), server)
    assert server.id not in shield._restore_cache


async def test_ohne_shield_wird_nichts_gemerkt(cog, guild):
    guild.icon = fremd("logo")
    await cog.on_guild_update(types.SimpleNamespace(name="Vorher", icon=None, banner=None), guild)
    assert guild.id not in shield._restore_cache
    assert await gesichert(guild) == {}


# ─── Sicherung der Server-Bilder (systems/shield_assets.py) ────────────────

async def test_ausschalten_loescht_die_sicherung(server):
    assert set(await gesichert(server)) == {"icon", "banner"}
    await db_automod.set_antinuke(server.id, False)
    assert await gesichert(server) == {}


async def test_entferntes_bild_wird_aus_der_sicherung_geloescht(server):
    server.banner = None
    await shield_assets.refresh(server)
    assert set(await gesichert(server)) == {"icon"}


async def test_unveraendertes_bild_wird_nicht_neu_geladen(server):
    reads = len(server.icon.reads)
    await shield_assets.refresh(server)
    assert len(server.icon.reads) == reads


async def test_start_sichert_nur_fehlendes_und_geaendertes(bot, server):
    """Beim Start: fehlt eine Sicherung oder hat sich ein Bild geändert, während Nexus offline war → neu sichern."""
    unveraendert_reads = len(server.banner.reads)
    server.icon = fremd("offline-geaendert")

    assert await shield_assets.backfill(bot) == 1
    stand = await gesichert(server)
    assert stand["icon"] == (server.icon.key, b"offline-geaendert")
    assert len(server.banner.reads) == unveraendert_reads   # der Banner war schon gesichert
    assert await shield_assets.backfill(bot) == 0   # alles aktuell


async def test_zu_grosses_bild_wird_nicht_gesichert(server, monkeypatch):
    monkeypatch.setattr(shield_assets, "MAX_IMAGE_BYTES", 5)
    server.icon = fremd("riesiges-logo")
    await shield_assets.refresh(server)
    assert (await gesichert(server))["icon"][1] == b"altes-icon"   # alte Sicherung bleibt


async def test_ladefehler_beim_sichern_bricht_nichts_ab(server):
    server.icon = FakeAsset("https://cdn.discordapp.com/icons/1/kaputt.png", fail=True)
    server.banner = fremd("neuer-banner")
    await shield_assets.refresh(server)
    stand = await gesichert(server)
    assert stand["icon"][1] == b"altes-icon" and stand["banner"][1] == b"neuer-banner"


async def test_einschalten_im_dashboard_sichert_ausschalten_loescht(dash, guild):
    guild.icon = fremd("logo")
    assert (await dash.ok("automod", "toggle-shield", user=guild.owner_member))["shield_enabled"] is True
    assert await gesichert(guild) == {"icon": (guild.icon.key, b"logo")}

    assert (await dash.ok("automod", "toggle-shield", user=guild.owner_member))["shield_enabled"] is False
    assert await gesichert(guild) == {}


async def test_einschalten_per_button_sichert(bot, guild):
    from cogs.automod import AutoModView, _load_state
    from tests.fakes import FakeInteraction

    guild.icon = fremd("logo")
    view = AutoModView(guild, guild.owner_member.id, {}, await _load_state(guild, {}))
    owner = FakeInteraction(guild)
    owner.user = guild.owner_member
    await view._toggle_shield(owner)
    assert await gesichert(guild) == {"icon": (guild.icon.key, b"logo")}
