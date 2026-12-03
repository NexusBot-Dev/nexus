"""Glocke im Dashboard: Hinweise „Gelesen“ ausblenden (dashboard/health.py, systems/health_checks.py).

Ausgeblendet wird pro Server (gilt für alle Admins), bis sich das Problem ändert. Ist es behoben, wird das
„Gelesen“ vergessen — taucht es später wieder auf, erscheint es wieder. /diagnose zeigt weiterhin alles."""
import discord

from cogs.diagnose import Diagnose
from database import db_settings
from tests.conftest import query, t
from tests.fakes import FakeInteraction

# Die Fakes liefern immer zwei Hinweise: der Bot-Rolle fehlen „Dateien anhängen“ und „Audit-Log anzeigen“ (Warnung),
# und die Admin-Rolle steht über Nexus (Info)


async def issues(dash, **kwargs) -> list[dict]:
    return (await dash.ok("guild", "health-issues", **kwargs))["issues"]


def by_text(items: list[dict], text_start: str) -> dict | None:
    found = [i for i in items if i["text"].startswith(text_start)]
    assert len(found) <= 1
    return found[0] if found else None


PERMS = t("diag_perms_missing", perms="").split(":")[0]   # „Fehlende Rechte“
ABOVE = t("diag_roles_above_short", roles="").split(":")[0]


async def perms_issue(dash, **kwargs) -> dict | None:
    return by_text(await issues(dash, **kwargs), PERMS)


async def log_kanal_geloescht(guild):
    await db_settings.update_guild(guild.id, log_channel_id=123456789)   # gibt es auf dem Server nicht


async def test_hinweise_haben_kennung_und_sind_nicht_ausgeblendet(dash, guild):
    alle = await issues(dash)
    assert {i["text"].split(":")[0] for i in alle} == {PERMS, ABOVE}
    assert all(len(i["key"]) == 32 and int(i["key"], 16) >= 0 and i["dismissed"] is False for i in alle)
    assert len({i["key"] for i in alle}) == 2


async def test_kennung_ist_unabhaengig_von_der_sprache(dash, guild):
    de = await perms_issue(dash, lang="de")
    en = by_text(await issues(dash, lang="en"), t("diag_perms_missing", "en", perms="").split(":")[0])
    assert de["key"] == en["key"] and de["text"] != en["text"]


async def test_gelesen_gilt_fuer_alle_admins_und_nur_fuer_diesen_hinweis(dash, guild):
    await log_kanal_geloescht(guild)
    perms = by_text(await issues(dash), PERMS)

    antwort = await dash.ok("guild", "health-dismiss", {"key": perms["key"]}, user=guild.admin)
    assert by_text(antwort["issues"], PERMS)["dismissed"] is True

    jetzt = await issues(dash, user=guild.owner_member)   # ein anderer Admin
    assert by_text(jetzt, PERMS)["dismissed"] is True
    assert [i["dismissed"] for i in jetzt if not i["text"].startswith(PERMS)] == [False, False]   # Log-Kanal, Info bleiben


async def test_geaendertes_problem_erscheint_wieder(dash, guild):
    perms = await perms_issue(dash)
    await dash.ok("guild", "health-dismiss", {"key": perms["key"]})

    # Jetzt fehlt noch ein weiteres Recht: anderes Problem, neuer Hinweis
    guild.bot_role.permissions = discord.Permissions(guild.bot_role.permissions.value & ~discord.Permissions(add_reactions=True).value)
    neu = await perms_issue(dash)
    assert neu["key"] != perms["key"] and neu["dismissed"] is False


async def test_behobenes_problem_wird_vergessen_und_kommt_wieder(dash, guild):
    perms = await perms_issue(dash)
    await dash.ok("guild", "health-dismiss", {"key": perms["key"]})

    alte_rechte = guild.bot_role.permissions
    guild.bot_role.permissions = discord.Permissions(administrator=True)   # Problem behoben
    assert await perms_issue(dash) is None
    assert await query("SELECT * FROM dashboard_dismissed_issues WHERE guild_id = %s", guild.id) == []

    guild.bot_role.permissions = alte_rechte   # taucht wieder auf
    wieder = await perms_issue(dash)
    assert wieder["key"] == perms["key"] and wieder["dismissed"] is False


async def test_wieder_anzeigen(dash, guild):
    perms = await perms_issue(dash)
    await dash.ok("guild", "health-dismiss", {"key": perms["key"]})
    antwort = await dash.ok("guild", "health-restore", {"key": perms["key"]})
    assert by_text(antwort["issues"], PERMS)["dismissed"] is False
    assert (await perms_issue(dash))["dismissed"] is False


async def test_auch_info_hinweise_lassen_sich_ausblenden(dash, guild):
    above = by_text(await issues(dash), ABOVE)
    assert above["severity"] == "info"
    await dash.ok("guild", "health-dismiss", {"key": above["key"]})
    assert by_text(await issues(dash), ABOVE)["dismissed"] is True


async def test_inzwischen_behobenes_problem_wird_nicht_gespeichert(dash, guild):
    perms = await perms_issue(dash)
    guild.bot_role.permissions = discord.Permissions(administrator=True)

    antwort = await dash.ok("guild", "health-dismiss", {"key": perms["key"]})
    assert by_text(antwort["issues"], PERMS) is None
    assert await query("SELECT * FROM dashboard_dismissed_issues WHERE guild_id = %s", guild.id) == []


async def test_ungueltige_kennung(dash, guild):
    for key in (None, "", "abc", "x" * 32, "A" * 32, 123):
        assert await dash.error("guild", "health-dismiss", {"key": key}) == t("dash_err_invalid_request")
        assert await dash.error("guild", "health-restore", {"key": key}) == t("dash_err_invalid_request")


async def test_diagnose_zeigt_ausgeblendetes_weiter(dash, bot, guild):
    perms = await perms_issue(dash)
    await dash.ok("guild", "health-dismiss", {"key": perms["key"]})

    interaction = FakeInteraction(guild)
    await Diagnose.diagnose.callback(Diagnose(bot), interaction)
    text = "\n".join(f.value for f in interaction.sent[-1]["embed"].fields)
    assert PERMS in text
