"""/stream alerts: Übersicht mit Streamer bearbeiten, hinzufügen, Ping-Rolle und Stream-Plan (cogs/stream_alerts.py).
Ersetzt /alert_add, /alert_edit, /alert_list, /alert_remove und /alert_role."""
import types

import discord
import pytest

from cogs.stream_alerts import StreamAlerts, channel_warning
from config import DASHBOARD_URL
from database import db_stream_alerts
from emojis import NexusEmojis
from tests.conftest import add_guild, query, run, set_premium, t
from tests.fakes import FakeInteraction
from translations import COMMAND_LOCALES, TRANSLATIONS


@pytest.fixture
def cog(bot):
    return StreamAlerts(bot)


@pytest.fixture
def sa(guild, platforms):
    guild.alerts = guild.add_text_channel("live")
    guild.other = guild.add_text_channel("streams")
    guild.ping = guild.add_role("Live-Ping", 2)
    guild.ping.mentionable = True
    platforms.add("twitch", "shroud", "tw-1", "shroud")
    platforms.add("twitch", "pokimane", "tw-2", "Pokimane")
    platforms.add("kick", "trainwreck", "k-1", "Trainwreck")
    platforms.add("youtube", "@mkbhd", "UCyt1", "MKBHD")
    return guild


async def open_alerts(cog, guild) -> tuple[discord.Embed, discord.ui.View]:
    interaction = FakeInteraction(guild)
    await StreamAlerts.stream_alerts_cmd.callback(cog, interaction)
    [message] = interaction.sent
    assert message["ephemeral"] is True
    return message["embed"], message["view"]


def find(view, label):
    return next(i for i in view.children if getattr(i, "label", None) == label)


async def click(view, guild, label) -> FakeInteraction:
    interaction = FakeInteraction(guild)
    await find(view, label).callback(interaction)
    return interaction


async def choose(select, guild, *values) -> FakeInteraction:
    """Auswahl treffen — bei eigenen Selects (callback zugewiesen) über interaction.data, bei den übrigen über _values."""
    interaction = FakeInteraction(guild)
    interaction.data = {"values": [str(getattr(v, "id", v)) for v in values]}
    select._values = list(values)
    await select.callback(interaction)
    return interaction


def shown(interaction) -> dict:
    """Was zuletzt in der Nachricht stand (embed, view, content)."""
    return interaction.edits[-1]


async def add_via_modal(view, guild, platform_label, username, *, channel=None, message="") -> FakeInteraction:
    opened = await click(view, guild, t("alerts_add_button", platform=platform_label))
    [modal] = opened.modals
    modal.streamer_input._value, modal.message_input._value = username, message
    modal.channel_select._values = [channel or guild.alerts]
    interaction = FakeInteraction(guild)
    await modal.on_submit(interaction)
    return interaction


async def subs(guild) -> list[dict]:
    return await query("""SELECT gs.channel_id, gs.message, mc.platform, mc.streamer_name FROM guild_subscriptions gs
                          JOIN monitored_channels mc ON mc.id = gs.monitored_channel_id
                          WHERE gs.guild_id = %s ORDER BY gs.id""", guild.id)


def field(embed, start):
    return next(f for f in embed.fields if f.name.startswith(start))


# ── Befehle ──────────────────────────────────────────────────────────────────────────────────

def test_eine_gruppe_statt_fuenf_befehle(cog):
    [group] = [c for c in cog.__cog_app_commands__ if c.name == "stream"]
    assert isinstance(group, discord.app_commands.Group)
    assert sorted(c.name for c in group.commands) == ["alerts", "schedule"]
    assert group.default_permissions == discord.Permissions(manage_guild=True)
    assert [c.name for c in cog.__cog_app_commands__] == ["stream"]   # /alert_* und /stream_schedule sind weg


async def test_modul_aus(cog, guild):
    await query("UPDATE guild_settings SET modules = '{\"stream_alerts\": false}' WHERE guild_id = %s", guild.id)
    interaction = FakeInteraction(guild)
    assert not await StreamAlerts.stream_alerts_cmd.checks[0](interaction)
    [message] = interaction.sent
    assert message["ephemeral"] is True


def test_bot_listen_bekommen_die_unterbefehle(cog):
    """Top.gg und DiscordBotList (lists/) bekommen die Unterbefehle mit Beschreibung statt Übersetzungs-Key."""
    from lists.discordbotlist import build_dbl_commands
    from lists.topgg import prepare_command_payload
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in cog.__cog_app_commands__:
        tree.add_command(command)

    en, de = COMMAND_LOCALES["en"], COMMAND_LOCALES["de"]
    dbl = {c["name"]: c["description"] for c in build_dbl_commands(tree)}
    assert dbl == {"stream alerts": en["cmd_stream_alerts_desc"], "stream schedule": en["cmd_stream_schedule_desc"]}

    [topgg] = [prepare_command_payload(c.to_dict(tree)) for c in tree.get_commands()]
    assert (topgg["name"], topgg["description"]) == ("stream", en["cmd_stream_desc"])
    assert topgg["description_localizations"]["de"] == de["cmd_stream_desc"]
    assert {o["name"]: (o["description"], o["description_localizations"]["de"]) for o in topgg["options"]} == {
        "alerts": (en["cmd_stream_alerts_desc"], de["cmd_stream_alerts_desc"]),
        "schedule": (en["cmd_stream_schedule_desc"], de["cmd_stream_schedule_desc"]),
    }


async def test_hilfe_findet_die_unterbefehle(cog, bot, guild):
    from cogs.help import Help
    bot.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in cog.__cog_app_commands__:
        bot.tree.add_command(command)
    interaction = FakeInteraction(guild)
    interaction.locale = discord.Locale.german
    await Help.help.callback(Help(bot), interaction)
    view = interaction.sent[0]["view"]
    text = view._module_embed("Stream Alerts").description
    assert f"`/stream alerts` — {t('help_cmd_stream_alerts')}" in text
    assert f"`/stream schedule` — {t('help_cmd_stream_schedule')}" in text


# ── Übersicht ────────────────────────────────────────────────────────────────────────────────

async def test_leere_uebersicht(cog, sa):
    embed, view = await open_alerts(cog, sa)
    assert embed.title == t("alerts_title", broadcast=NexusEmojis.Modules.BROADCAST)
    assert embed.description == t("alerts_desc") + "\n" + t("alerts_premium_hint", twitch=5, youtube=3, kick=5)
    names = [f.name for f in embed.fields]
    assert names == [f"{NexusEmojis.Integrations.TWITCH} Twitch · 0/1", f"{NexusEmojis.Integrations.YOUTUBE} YouTube · 0/1",
                     f"{NexusEmojis.Integrations.KICK} Kick · 0/1", f"🔔 {t('alerts_ping_field')}"]
    assert [f.value for f in embed.fields] == [t("alerts_platform_empty")] * 3 + [t("alerts_ping_none")]

    labels = [getattr(i, "label", None) for i in view.children]
    assert labels == [t("alerts_add_button", platform=p) for p in ("Twitch", "YouTube", "Kick")] + [
        t("alerts_ping_button"), t("alerts_schedule_button"), t("alerts_open_dashboard")]   # keine Auswahl ohne Streamer
    assert find(view, t("alerts_open_dashboard")).url == f"{DASHBOARD_URL}/server/{sa.id}/stream-alerts/"


async def test_premium_ohne_hinweis(cog, sa):
    await set_premium(sa)
    embed, _ = await open_alerts(cog, sa)
    assert embed.description == t("alerts_desc")
    assert embed.fields[0].name.endswith("Twitch · 0/5")


async def test_hinzufuegen_ueber_formular(cog, sa, platforms):
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Twitch", "https://twitch.tv/Shroud", message="Los geht's!")
    assert await subs(sa) == [{"channel_id": sa.alerts.id, "message": "Los geht's!", "platform": "twitch",
                               "streamer_name": "shroud"}]
    assert ("subscribe", "twitch", "tw-1") in platforms.calls
    assert interaction.sent == []   # alles in derselben Nachricht

    result = shown(interaction)
    assert result["content"] == (t("alert_add_success", nexus_checkmark=NexusEmojis.CHECKMARK, login="shroud",
                                   channel=sa.alerts.mention) + "\n" + t("alerts_ping_tip"))
    assert field(result["embed"], f"{NexusEmojis.Integrations.TWITCH}").value == \
        f"> **shroud** — {t('alert_offline')} — {sa.alerts.mention}"
    [select] = [i for i in result["view"].children if isinstance(i, discord.ui.Select)]
    [option] = select.options
    assert (option.label, option.description) == ("shroud", "Twitch · #live")


async def test_formular_schlaegt_den_zuletzt_genutzten_kanal_vor(cog, sa):
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Twitch", "shroud", channel=sa.other)
    opened = await click(shown(interaction)["view"], sa, t("alerts_add_button", platform="Kick"))
    [modal] = opened.modals
    assert [d.id for d in modal.channel_select.default_values] == [sa.other.id]

    other_guild = await add_guild(cog.bot)   # anderer Server ohne Alerts: kein Vorschlag
    _, fresh = await open_alerts(cog, other_guild)
    [fresh_modal] = (await click(fresh, other_guild, t("alerts_add_button", platform="Kick"))).modals
    assert fresh_modal.channel_select.default_values == []


async def test_ohne_ping_tipp_wenn_rolle_gesetzt(cog, sa):
    await db_stream_alerts.set_ping_role(sa.id, "all", sa.ping.id)
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Kick", "trainwreck")
    assert "\n" not in shown(interaction)["content"]


async def test_hinweis_wenn_bot_im_kanal_nicht_schreiben_darf(cog, sa):
    sa.alerts.permissions_for = lambda member: discord.Permissions(view_channel=True)
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Twitch", "shroud")
    warning = channel_warning(TRANSLATIONS["de"], sa.alerts)
    assert warning.startswith(f"\n{NexusEmojis.WARNING} ")
    assert shown(interaction)["content"].endswith(warning + "\n" + t("alerts_ping_tip"))


async def test_ungueltiger_name_und_unbekannter_streamer(cog, sa):
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Twitch", "https://example.com/x y")
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alert_invalid_username')}"
    interaction = await add_via_modal(view, sa, "Twitch", "gibtsnicht")
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alert_user_not_found', login='gibtsnicht')}"
    assert interaction.edits == []
    assert await subs(sa) == []


async def test_formular_mit_kanal_den_der_bot_nicht_sieht(cog, sa):
    _, view = await open_alerts(cog, sa)
    interaction = await add_via_modal(view, sa, "Twitch", "shroud", channel=types.SimpleNamespace(id=12345))
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_channel_unknown')}"
    assert await subs(sa) == []


async def test_limit_schon_beim_button(cog, sa):
    """Free: 1 Twitch-Kanal. Der Button öffnet dann kein Formular, sondern gleich den Premium-Hinweis."""
    _, view = await open_alerts(cog, sa)
    await add_via_modal(view, sa, "Twitch", "shroud")
    interaction = await click(view, sa, t("alerts_add_button", platform="Twitch"))
    assert interaction.modals == []
    [message] = interaction.sent
    assert message["embed"].description == t("premium_upsell_alert_limit_desc", limit=1, max=5, platform="Twitch")


async def test_limit_mit_premium_ohne_upsell(cog, sa, monkeypatch):
    await set_premium(sa)
    from database import db_limits

    async def two(guild_id, key, premium):
        return 2
    monkeypatch.setattr(db_limits, "get_limit", two)
    _, view = await open_alerts(cog, sa)
    await add_via_modal(view, sa, "Twitch", "shroud")
    await add_via_modal(view, sa, "Twitch", "pokimane")
    interaction = await click(view, sa, t("alerts_add_button", platform="Twitch"))
    assert interaction.modals == []
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alert_limit_reached', limit=2)}"


async def test_premium_abgelaufen_zeigt_inaktive(cog, sa):
    await set_premium(sa)
    _, view = await open_alerts(cog, sa)
    await add_via_modal(view, sa, "Twitch", "shroud")
    await add_via_modal(view, sa, "Twitch", "pokimane")
    await set_premium(sa, False)
    embed, _ = await open_alerts(cog, sa)
    twitch = embed.fields[0]
    assert twitch.name.endswith("Twitch · 2/1")
    assert twitch.value.splitlines() == [f"> **shroud** — {t('alert_offline')} — {sa.alerts.mention}",
                                         f"> **Pokimane** — {t('alert_inactive_premium')} — {sa.alerts.mention}"]


# ── Einzelner Streamer ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def detail(cog, sa):
    return run(_open_detail(cog, sa))


async def _open_detail(cog, sa):
    """Twitch-Kanal shroud anlegen und in der Übersicht auswählen."""
    _, view = await open_alerts(cog, sa)
    added = await add_via_modal(view, sa, "Twitch", "shroud", message="Hallo")
    panel = shown(added)["view"]
    [select] = [i for i in panel.children if isinstance(i, discord.ui.Select)]
    interaction = await choose(select, sa, select.options[0].value)
    return shown(interaction)


async def test_detailansicht(detail, sa):
    embed, view = detail["embed"], detail["view"]
    assert embed.title == f"{NexusEmojis.Integrations.TWITCH} shroud (Twitch)"
    assert [f.value for f in embed.fields] == [sa.alerts.mention, "Hallo"]
    assert [d.id for d in view.select_channel.default_values] == [sa.alerts.id]
    assert [getattr(i, "label", None) for i in view.children][1:] == [
        t("alert_edit_btn_message"), t("alerts_remove_button"), t("alerts_back")]


async def test_kanal_aendern(detail, sa):
    view = detail["view"]
    interaction = await choose(view.select_channel, sa, sa.other)
    assert (await subs(sa))[0]["channel_id"] == sa.other.id
    result = shown(interaction)
    assert result["content"] == t("alert_edit_channel_updated", nexus_checkmark=NexusEmojis.CHECKMARK,
                                  channel=sa.other.mention)
    assert result["embed"].fields[0].value == sa.other.mention


async def test_kanal_den_der_bot_nicht_sieht(detail, sa):
    hidden = types.SimpleNamespace(id=12345)
    interaction = await choose(detail["view"].select_channel, sa, hidden)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_channel_unknown')}"
    assert interaction.edits == []
    assert (await subs(sa))[0]["channel_id"] == sa.alerts.id


async def test_nachricht_aendern_und_loeschen(detail, sa):
    opened = await click(detail["view"], sa, t("alert_edit_btn_message"))
    [modal] = opened.modals
    assert modal.message_input.default == "Hallo"
    modal.message_input._value = "  Neu!  "
    interaction = FakeInteraction(sa)
    await modal.on_submit(interaction)
    assert (await subs(sa))[0]["message"] == "Neu!"
    assert shown(interaction)["embed"].fields[1].value == "Neu!"

    modal = (await click(shown(interaction)["view"], sa, t("alert_edit_btn_message"))).modals[0]
    modal.message_input._value = ""
    interaction = FakeInteraction(sa)
    await modal.on_submit(interaction)
    assert (await subs(sa))[0]["message"] is None
    assert shown(interaction)["embed"].fields[1].value == t("alert_edit_no_message")


async def test_entfernen_mit_rueckfrage(detail, sa, platforms):
    asked = await click(detail["view"], sa, t("alerts_remove_button"))
    confirm = shown(asked)
    assert confirm["content"] == t("alerts_remove_confirm", name="shroud", platform="Twitch")
    assert await subs(sa) != []

    back = await click(confirm["view"], sa, t("confirm_no"))   # Abbrechen: zurück zum Streamer
    assert shown(back)["embed"].title.endswith("shroud (Twitch)")

    asked = await click(shown(back)["view"], sa, t("alerts_remove_button"))
    done = await click(shown(asked)["view"], sa, t("alerts_remove_button"))
    assert await subs(sa) == []
    assert ("unsubscribe", "twitch") in [c[:2] for c in platforms.calls]   # letzter Server: Webhook-Abo weg
    result = shown(done)
    assert result["content"] == t("alert_remove_success", nexus_checkmark=NexusEmojis.CHECKMARK, login="shroud")
    assert result["embed"].fields[0].value == t("alerts_platform_empty")


async def test_inzwischen_im_dashboard_entfernt(detail, sa):
    await query("DELETE FROM guild_subscriptions WHERE guild_id = %s", sa.id)
    interaction = await choose(detail["view"].select_channel, sa, sa.other)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_gone')}"
    assert shown(interaction)["embed"].title == t("alerts_title", broadcast=NexusEmojis.Modules.BROADCAST)

    asked = await click(detail["view"], sa, t("alerts_remove_button"))
    done = await click(shown(asked)["view"], sa, t("alerts_remove_button"))
    assert done.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_gone')}"


async def test_zurueck_zur_uebersicht(detail, sa):
    interaction = await click(detail["view"], sa, t("alerts_back"))
    assert shown(interaction)["embed"].title == t("alerts_title", broadcast=NexusEmojis.Modules.BROADCAST)


# ── Ping-Rolle ───────────────────────────────────────────────────────────────────────────────

async def open_ping(cog, guild) -> dict:
    _, view = await open_alerts(cog, guild)
    return shown(await click(view, guild, t("alerts_ping_button")))


async def test_ping_rolle_free(cog, sa):
    ping = await open_ping(cog, sa)
    assert ping["embed"].description == (t("alerts_ping_desc") + "\n\n" + t("alerts_ping_none") + "\n\n"
                                         + t("alerts_ping_premium_hint"))
    view = ping["view"]
    assert not hasattr(view, "select_scope") or view.select_scope not in view.children   # Plattformen nur mit Premium

    interaction = await choose(view.select_role, sa, sa.ping)
    assert await db_stream_alerts.get_ping_roles(sa.id) == {"all": sa.ping.id}
    result = shown(interaction)
    assert result["content"] == t("alert_role_set", nexus_checkmark=NexusEmojis.CHECKMARK, role=sa.ping.mention,
                                  platform=t("alert_role_all_platforms"))
    assert f"{sa.ping.mention} — {t('alert_role_all_platforms')}" in result["embed"].description
    assert [d.id for d in result["view"].select_role.default_values] == [sa.ping.id]

    interaction = await choose(result["view"].select_role, sa)   # Auswahl leeren = entfernen
    assert await db_stream_alerts.get_ping_roles(sa.id) == {}
    assert shown(interaction)["content"] == t("alert_role_removed", nexus_checkmark=NexusEmojis.CHECKMARK,
                                              platform=t("alert_role_all_platforms"))


async def test_ping_rolle_nicht_pingbar(cog, sa):
    sa.ping.mentionable = False
    ping = await open_ping(cog, sa)
    interaction = await choose(ping["view"].select_role, sa, sa.ping)
    assert await db_stream_alerts.get_ping_roles(sa.id) == {"all": sa.ping.id}
    assert shown(interaction)["content"] == f"{NexusEmojis.WARNING} " + t("alert_role_not_pingable", role=sa.ping.mention)


async def test_ping_rolle_everyone_und_integration_nicht(cog, sa):
    booster = sa.add_role("Booster", 2)
    booster.managed = True
    for role in (sa.default_role, booster):
        ping = await open_ping(cog, sa)
        interaction = await choose(ping["view"].select_role, sa, role)
        assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_ping_invalid_role')}"
    assert await db_stream_alerts.get_ping_roles(sa.id) == {}


async def test_nicht_pingbare_rolle_nur_wer_sie_selbst_pingen_darf(cog, sa):
    """Sonst ließe sich über Nexus eine Rolle massenhaft anpingen, die man selbst nicht erwähnen darf."""
    sa.ping.mentionable = False
    ping = await open_ping(cog, sa)
    interaction = FakeInteraction(sa)
    interaction.user = sa.moderator   # „Server verwalten“, aber nicht „alle Rollen erwähnen“
    ping["view"].select_role._values = [sa.ping]
    await ping["view"].select_role.callback(interaction)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} " + t(
        "perm_issue_ping_role_not_mentionable", subject=sa.ping.mention, perms="`Mention Everyone`")
    assert await db_stream_alerts.get_ping_roles(sa.id) == {}


async def test_ping_rolle_je_plattform_mit_premium(cog, sa):
    await set_premium(sa)
    ping = await open_ping(cog, sa)
    view = ping["view"]
    assert [o.value for o in view.select_scope.options] == ["all", "twitch", "youtube", "kick"]
    assert view.select_scope.options[0].label == "Alle Plattformen"

    interaction = await choose(view.select_scope, sa, "twitch")
    view = shown(interaction)["view"]
    assert view.select_role.placeholder == t("alerts_ping_role_placeholder", scope="Twitch")
    interaction = await choose(view.select_role, sa, sa.ping)
    assert await db_stream_alerts.get_ping_roles(sa.id) == {"twitch": sa.ping.id}
    assert f"{sa.ping.mention} — Twitch" in shown(interaction)["embed"].description

    await set_premium(sa, False)   # Premium läuft ab, während die Auswahl offen ist
    interaction = await choose(shown(interaction)["view"].select_role, sa, sa.ping)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {t('alerts_ping_platform_premium')}"


# ── Stream-Plan ──────────────────────────────────────────────────────────────────────────────

async def test_stream_plan_mit_zurueck(cog, sa):
    _, view = await open_alerts(cog, sa)
    interaction = await click(view, sa, t("alerts_schedule_button"))
    plan = shown(interaction)
    assert plan["embed"].title == t("sched_title")
    assert plan["embed"].fields[0].value == t("sched_no_twitch")
    back = await click(plan["view"], sa, t("alerts_back"))
    assert shown(back)["embed"].title == t("alerts_title", broadcast=NexusEmojis.Modules.BROADCAST)

    added = await add_via_modal(shown(back)["view"], sa, "Twitch", "shroud")
    plan = shown(await click(shown(added)["view"], sa, t("alerts_schedule_button")))
    view = plan["view"]
    assert find(view, t("alerts_back"))   # auch mit Auswahl
    view.select_streamer._values = [view.select_streamer.options[0].value]
    toggled = FakeInteraction(sa)
    await view.select_streamer.callback(toggled)
    assert find(shown(toggled)["view"], t("alerts_back"))   # bleibt nach dem Umschalten


async def test_stream_schedule_befehl_ohne_zurueck(cog, sa):
    interaction = FakeInteraction(sa)
    await StreamAlerts.stream_schedule_cmd.callback(cog, interaction)
    assert "view" not in interaction.sent[0]
