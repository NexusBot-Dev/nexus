"""Aussehen von Willkommens-, Boost- und Abschiedsnachrichten (greeting_settings, systems/greeting.py).

Klartext/Embed, eigener Titel, Bild, Farbe (Premium), Begrüßen erst nach Regel-Bestätigung, Meldung bei neuer Boost-Stufe,
Panel „Aussehen“ in Discord und die Dashboard-Aktionen."""
import types

import discord
import pytest

from cogs.boost_message import BoostMessages
from cogs.boosts import Boosts
from cogs.goodbye import Goodbye, GoodbyeConfigView
from cogs.welcome import Welcome
from cogs.welcome_message import WelcomeMessages
from config import NEXUS_COLOR
from database import db_greetings, db_settings
from emojis import NexusEmojis
from systems import greeting
from systems.greeting_panel import StyleModal, StyleView
from tests.conftest import query, run, set_premium, t
from tests.fakes import FakeInteraction, FakeMember
from translations import TRANSLATIONS

LANG = TRANSLATIONS["de"]
GIF = "https://media.example.com/hallo.gif"


@pytest.fixture
def server(guild, bot):
    """Server mit Willkommen, Boosts und Abschied an, je eigener Kanal."""
    guild._member_count = 42
    guild.premium_subscription_count = 7
    guild.premium_tier = 1
    guild.hallo = guild.add_text_channel("willkommen")
    guild.boosts = guild.add_text_channel("boosts")
    guild.tschuess = guild.add_text_channel("tschuess")
    run(query(
        "UPDATE guild_settings SET welcome_channel_id = %s, boost_channel_id = %s, goodbye_channel_id = %s, "
        "goodbye_enabled = 1, modules = %s WHERE guild_id = %s",
        guild.hallo.id, guild.boosts.id, guild.tschuess.id, '{"welcome": true, "boosts": true}', guild.id,
    ))
    guild.welcome = Welcome(bot)
    guild.boost_cog = Boosts(bot)
    guild.goodbye = Goodbye(bot)
    return guild


def only(channel):
    [message] = channel.messages.values()
    return message


def pings(message) -> tuple[list[int], bool, bool]:
    """Wen die Nachricht pingen darf: (User-IDs, @everyone/@here, Rollen)."""
    allowed = message.allowed_mentions
    users = allowed.users if isinstance(allowed.users, list) else []
    return [u.id for u in users], bool(allowed.everyone), bool(allowed.roles)


# ── Hilfsfunktionen ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, ok", [
    (GIF, True),
    ("https://cdn.discordapp.com/attachments/1/2/bild.png?ex=1", True),
    ("http://example.com/a.gif", False),
    ("https:///a.gif", False),
    ("https://example.com/a b.gif", False),
    ("javascript:alert(1)", False),
    ("", False),
    ("https://example.com/" + "a" * 500, False),
])
def test_bild_link(url, ok):
    assert greeting.valid_image_url(url) is ok


@pytest.mark.parametrize("text, value", [("#1ABC9C", 0x1ABC9C), ("1abc9c", 0x1ABC9C), (" #FFFFFF ", 0xFFFFFF),
                                         ("#FFF", None), ("rot", None), ("#1ABC9CC", None), ("", None)])
def test_farbe_lesen(text, value):
    assert greeting.parse_color(text) == value


async def test_ohne_zeile_standardwerte(guild):
    assert await db_greetings.get_style(guild.id, "welcome") == db_greetings.DEFAULTS


async def test_speichern_einzelner_felder(guild):
    await db_greetings.set_style(guild.id, "boost", style="text")
    style = await db_greetings.set_style(guild.id, "boost", tier_message=True)
    assert (style["style"], style["tier_message"], style["title"]) == ("text", True, None)
    assert (await db_greetings.get_style(guild.id, "welcome"))["style"] == "embed"   # andere Art unberührt


async def test_unbekannte_art_oder_feld(guild):
    with pytest.raises(ValueError):
        await db_greetings.get_style(guild.id, "geburtstag")
    with pytest.raises(ValueError):
        await db_greetings.set_style(guild.id, "welcome", farbe=1)


# ── Willkommen ──────────────────────────────────────────────────────────────────────────────────

async def test_willkommen_wie_bisher(server):
    """Ohne Einstellungen: Embed mit Standardtitel, Name fett, niemand wird gepingt."""
    await server.welcome.on_member_join(server.member)
    message = only(server.hallo)
    [embed] = message.embeds
    assert embed.title == t("welcome_title")
    assert embed.description == t("welcome_description", user="**member**", count=42)
    assert embed.thumbnail.url == server.member.display_avatar.url
    assert embed.image.url is None
    assert embed.color.value == NEXUS_COLOR
    assert message.content is None
    assert pings(message) == ([], False, False)


async def test_willkommen_klartext_pingt_nur_das_mitglied(server):
    await db_greetings.add_message(server.id, "welcome", "Hey {user} @everyone <@&123>, willkommen auf {server}!")
    await db_greetings.set_style(server.id, "welcome", style="text")
    await server.welcome.on_member_join(server.member)
    message = only(server.hallo)
    assert message.content == f"Hey {server.member.mention} @everyone <@&123>, willkommen auf Testserver!"
    assert message.embeds == []
    assert pings(message) == ([server.member.id], False, False)


async def test_willkommen_klartext_mit_titel_und_bild(server):
    await db_greetings.set_style(server.id, "welcome", style="text", title="Neu hier!", image_url=GIF)
    await server.welcome.on_member_join(server.member)
    message = only(server.hallo)
    assert message.content == "**Neu hier!**\n" + t("welcome_description", user=server.member.mention, count=42)
    [embed] = message.embeds
    assert (embed.image.url, embed.title, embed.description) == (GIF, None, None)


async def test_willkommen_klartext_ohne_bild_braucht_keine_embed_rechte(server):
    server.hallo.bot_denied = {"embed_links"}
    await db_greetings.set_style(server.id, "welcome", style="text")
    await server.welcome.on_member_join(server.member)
    assert len(server.hallo.messages) == 1

    await db_greetings.set_style(server.id, "welcome", image_url=GIF)   # mit Bild schon
    await server.welcome.on_member_join(server.admin)
    assert len(server.hallo.messages) == 1


async def test_willkommen_embed_mit_titel_bild_und_erwaehnung(server):
    await db_greetings.set_style(server.id, "welcome", title="Hallo!", image_url=GIF, mention_user=True)
    await server.welcome.on_member_join(server.member)
    message = only(server.hallo)
    [embed] = message.embeds
    assert (embed.title, embed.image.url) == ("Hallo!", GIF)
    assert "**member**" in embed.description   # im Embed weiter fett, die Erwähnung steht darüber
    assert message.content == server.member.mention
    assert pings(message) == ([server.member.id], False, False)


@pytest.mark.parametrize("premium, color", [(True, 0x123456), (False, NEXUS_COLOR)])
async def test_eigene_farbe_nur_mit_premium(server, premium, color):
    await set_premium(server, premium)
    await db_greetings.set_style(server.id, "welcome", color=0x123456)
    await server.welcome.on_member_join(server.member)
    assert only(server.hallo).embeds[0].color.value == color


def pending(member, value: bool):
    copy = FakeMember(member.guild, member.name, member.roles[1:], id=member.id)
    copy.pending = value
    return copy


async def test_erst_nach_regel_bestaetigung(server):
    await db_greetings.set_style(server.id, "welcome", wait_for_rules=True)
    neu = pending(server.member, True)
    await server.welcome.on_member_join(neu)
    assert server.hallo.messages == {}

    await server.welcome.on_member_update(neu, pending(server.member, False))
    assert len(server.hallo.messages) == 1


async def test_erst_nach_regel_bestaetigung_ohne_regeln_auf_dem_server(server):
    """Muss niemand Regeln bestätigen, ist niemand „pending“ — dann wird sofort begrüßt."""
    await db_greetings.set_style(server.id, "welcome", wait_for_rules=True)
    await server.welcome.on_member_join(server.member)
    assert len(server.hallo.messages) == 1


async def test_sofort_begruessen_auch_wenn_regeln_ausstehen(server):
    """Standard: sofort — und nach der Bestätigung nicht noch einmal."""
    neu = pending(server.member, True)
    await server.welcome.on_member_join(neu)
    await server.welcome.on_member_update(neu, pending(server.member, False))
    assert len(server.hallo.messages) == 1


async def test_andere_aenderung_begruesst_nicht(server):
    await db_greetings.set_style(server.id, "welcome", wait_for_rules=True)
    await server.welcome.on_member_update(pending(server.member, False), pending(server.member, False))
    assert server.hallo.messages == {}


async def test_willkommen_modul_aus(server):
    await db_settings.set_module(server.id, "welcome", False)
    await db_greetings.set_style(server.id, "welcome", wait_for_rules=True)
    neu = pending(server.member, True)
    await server.welcome.on_member_update(neu, pending(server.member, False))
    assert server.hallo.messages == {}


# ── Boost ───────────────────────────────────────────────────────────────────────────────────────

async def test_boost_standardtitel_mit_emoji(server):
    """Der Titel enthält {boost} — früher stand das wörtlich im Embed."""
    await server.boost_cog._handle_boost(server.member)
    message = only(server.boosts)
    assert message.embeds[0].title == t("boost_title", boost=NexusEmojis.Modules.BOOST)
    assert message.content == server.member.mention   # wie bisher: Erwähnung im Text → Ping
    assert pings(message) == ([server.member.id], False, False)


async def test_boost_klartext_mit_titel(server):
    await db_greetings.add_message(server.id, "boost", "Danke {user} @here!")
    await db_greetings.set_style(server.id, "boost", style="text", title="Boost!")
    await server.boost_cog._handle_boost(server.member)
    message = only(server.boosts)
    assert message.content == f"**Boost!**\nDanke {server.member.mention} @here!"
    assert pings(message) == ([server.member.id], False, False)


async def test_boost_ohne_erwaehnung_pingt_niemanden(server):
    await db_greetings.add_message(server.id, "boost", "Danke {username}!")
    await server.boost_cog._handle_boost(server.member)
    message = only(server.boosts)
    assert message.content is None
    assert pings(message) == ([], False, False)


async def stufe(server, alt: int, neu: int):
    before = types.SimpleNamespace(premium_tier=alt)
    server.premium_tier = neu
    await server.boost_cog.on_guild_update(before, server)


async def test_stufen_meldung(server):
    await db_greetings.set_style(server.id, "boost", tier_message=True, image_url=GIF)
    await stufe(server, 1, 2)
    [embed] = only(server.boosts).embeds
    assert embed.title == t("boost_tier_title", tier=2)
    assert embed.description == t("boost_tier_description", count=7, server="Testserver", tier=2, perks=t("boost_tier_perks_2"))
    assert embed.image.url == GIF
    assert pings(only(server.boosts)) == ([], False, False)


async def test_stufen_meldung_als_klartext(server):
    await db_greetings.set_style(server.id, "boost", tier_message=True, style="text", title="Eigener Boost-Titel")
    await stufe(server, 2, 3)
    message = only(server.boosts)
    # Der eigene Titel gehört zur Boost-Nachricht; die Stufen-Meldung behält ihren Titel
    assert message.content.startswith(f"**{t('boost_tier_title', tier=3)}**\n")
    assert t("boost_tier_perks_3") in message.content


@pytest.mark.parametrize("alt, neu", [(2, 1), (2, 2)])
async def test_keine_stufen_meldung_ohne_aufstieg(server, alt, neu):
    await db_greetings.set_style(server.id, "boost", tier_message=True)
    await stufe(server, alt, neu)
    assert server.boosts.messages == {}


async def test_stufen_meldung_standardmaessig_aus(server):
    await stufe(server, 0, 1)
    assert server.boosts.messages == {}


async def test_stufen_meldung_nicht_bei_ausgeschaltetem_modul(server):
    await db_greetings.set_style(server.id, "boost", tier_message=True)
    await db_settings.set_module(server.id, "boosts", False)
    await stufe(server, 0, 1)
    assert server.boosts.messages == {}


@pytest.mark.parametrize("lang", ["de", "en", "es", "pt"])
def test_stufen_texte_in_allen_sprachen(lang):
    texts = TRANSLATIONS[lang]
    for tier in (1, 2, 3):
        assert texts[f"boost_tier_perks_{tier}"].startswith("• ")
        assert "{tier}" in texts["boost_tier_title"]
        texts["boost_tier_description"].format(count=1, server="x", tier=tier, perks="y")


# ── Abschied ────────────────────────────────────────────────────────────────────────────────────

def leave(guild, user):
    """Wie Discord: GUILD_MEMBER_REMOVE kommt als Raw-Event — mit Member (im Cache) oder User."""
    payload = discord.RawMemberRemoveEvent({"guild_id": str(guild.id), "user": {}}, user)
    guild.members_by_id.pop(user.id, None)
    return guild.goodbye.on_raw_member_remove(payload)


async def test_abschied_wie_bisher(server):
    await leave(server, server.member)
    [embed] = only(server.tschuess).embeds
    assert embed.title == t("goodbye_title")
    assert embed.description == t("goodbye_description", user="**member**")


async def test_abschied_klartext_ohne_ping(server):
    """Das Mitglied ist schon weg — auch im Klartext nur der Name, kein Ping."""
    await db_greetings.set_style(server.id, "goodbye", style="text", title="Tschüss", image_url=GIF)
    await leave(server, server.member)
    message = only(server.tschuess)
    assert message.content == "**Tschüss**\n" + t("goodbye_description", user="**member**")
    assert message.embeds[0].image.url == GIF
    assert pings(message) == ([], False, False)


# ── Panel „Aussehen“ in Discord ─────────────────────────────────────────────────────────────────

async def open_message_panel(guild, bot, cog_cls, command):
    interaction = FakeInteraction(guild)
    await getattr(cog_cls, command).callback(cog_cls(bot), interaction)
    [message] = interaction.sent
    return message["view"]


async def open_style(guild, view) -> StyleView:
    interaction = FakeInteraction(guild)
    await view.style_btn.callback(interaction)
    [message] = interaction.sent
    assert message["ephemeral"]
    return message["view"]


def buttons(view) -> set[str]:
    return {item.callback.callback.__name__ for item in view.children if isinstance(item, discord.ui.Button)}


@pytest.mark.parametrize("cog_cls, command, kind, extra", [
    (WelcomeMessages, "welcome_message", "welcome", {"rules_btn", "mention_btn"}),
    (BoostMessages, "boost_message", "boost", {"tier_btn"}),
])
async def test_aussehen_aus_dem_nachrichten_panel(guild, bot, cog_cls, command, kind, extra):
    panel = await open_message_panel(guild, bot, cog_cls, command)
    assert panel.style_btn.label == t("greeting_style_btn")
    style = await open_style(guild, panel)
    assert style.kind == kind
    assert buttons(style) == {"edit_btn"} | extra


async def test_aussehen_aus_dem_abschieds_panel(guild):
    view = GoodbyeConfigView(LANG, enabled=True)
    style = await open_style(guild, view)
    assert (style.kind, buttons(style)) == ("goodbye", {"edit_btn"})


def style_view(guild, kind="welcome", premium=False, **style) -> StyleView:
    return StyleView(LANG, owner_id=guild.admin.id, guild_id=guild.id, kind=kind,
                     style={**db_greetings.DEFAULTS, **style}, premium=premium)


async def test_darstellung_umschalten(guild):
    view = style_view(guild)
    interaction = FakeInteraction(guild)
    view.select_style._values = ["text"]
    await view.select_style.callback(interaction)
    assert (await db_greetings.get_style(guild.id, "welcome"))["style"] == "text"
    [edit] = interaction.edits
    assert edit["embed"].fields[0].value == t("greeting_style_text")
    assert view.mention_btn.disabled   # im Klartext wird immer erwähnt


async def test_schalter(guild):
    view = style_view(guild)
    await view.rules_btn.callback(FakeInteraction(guild))
    await view.mention_btn.callback(FakeInteraction(guild))
    style = await db_greetings.get_style(guild.id, "welcome")
    assert (style["wait_for_rules"], style["mention_user"]) == (True, True)
    assert view.rules_btn.label == t("greeting_style_btn_rules", value=t("greeting_style_greet_rules"))

    boost = style_view(guild, "boost")
    await boost.tier_btn.callback(FakeInteraction(guild))
    assert (await db_greetings.get_style(guild.id, "boost"))["tier_message"]


async def submit(guild, view, **values):
    interaction = FakeInteraction(guild)
    await view.edit_btn.callback(interaction)
    [modal] = interaction.modals
    for name, value in values.items():
        getattr(modal, f"{name}_input")._value = value
    reply = FakeInteraction(guild)
    await modal.on_submit(reply)
    return modal, reply


async def test_titel_und_bild(guild):
    modal, reply = await submit(guild, style_view(guild), title="  Hallo  ", image=GIF)
    assert modal.color_input is None   # ohne Premium kein Farbfeld
    style = await db_greetings.get_style(guild.id, "welcome")
    assert (style["title"], style["image_url"]) == ("Hallo", GIF)
    assert reply.edits[0]["embed"].fields[3].value == GIF

    await submit(guild, style_view(guild, **style), title="", image="")   # leeren = Standard
    style = await db_greetings.get_style(guild.id, "welcome")
    assert (style["title"], style["image_url"]) == (None, None)


async def test_ungueltiger_bild_link(guild):
    _, reply = await submit(guild, style_view(guild), title="x", image="http://example.com/a.gif")
    assert [m["content"] for m in reply.sent] == [f"{NexusEmojis.ERROR} {t('greeting_style_invalid_image')}"]
    assert (await db_greetings.get_style(guild.id, "welcome"))["title"] is None   # nichts gespeichert


async def test_farbe_mit_premium(guild):
    await set_premium(guild)
    modal, reply = await submit(guild, style_view(guild, premium=True), color="#1abc9c")
    assert (await db_greetings.get_style(guild.id, "welcome"))["color"] == 0x1ABC9C
    assert reply.edits[0]["embed"].fields[2].value == "#1ABC9C"

    _, reply = await submit(guild, style_view(guild, premium=True), color="grün")
    assert [m["content"] for m in reply.sent] == [f"{NexusEmojis.ERROR} {t('greeting_style_invalid_color')}"]
    assert (await db_greetings.get_style(guild.id, "welcome"))["color"] == 0x1ABC9C


async def test_panel_zeigt_farbe_ohne_premium_als_serverfarbe(guild):
    await db_greetings.set_style(guild.id, "welcome", color=0x123456)   # aus einer früheren Premium-Zeit
    view = style_view(guild, color=0x123456)
    embed = await view.embed()
    assert embed.fields[2].value == t("greeting_style_color_premium")
    assert StyleModal(view).color_input is None


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

async def test_dashboard_standardwerte(dash):
    data = await dash.ok("greetings", "get-styles")
    assert data["premium"] is False
    assert data["styles"]["goodbye"] == {
        "style": "embed", "title": None, "image_url": None, "color": None,
        "mention_user": False, "wait_for_rules": False, "tier_message": False,
    }


async def test_dashboard_speichern(dash, guild):
    data = await dash.ok("greetings", "set-style", {
        "kind": "welcome", "style": "text", "title": "  Hi  ", "image_url": GIF, "wait_for_rules": True,
    })
    assert (data["style"], data["title"], data["image_url"], data["wait_for_rules"]) == ("text", "Hi", GIF, True)
    data = await dash.ok("greetings", "set-style", {"kind": "welcome", "title": "", "image_url": None})
    assert (data["style"], data["title"], data["image_url"]) == ("text", None, None)   # Rest bleibt


async def test_dashboard_farbe_nur_mit_premium(dash, guild):
    assert await dash.error("greetings", "set-style", {"kind": "boost", "color": "#112233"}) == t("dash_err_greeting_color_premium")
    assert (await dash.ok("greetings", "set-style", {"kind": "boost", "color": None}))["color"] is None   # zurücksetzen geht immer
    await set_premium(guild)
    assert (await dash.ok("greetings", "set-style", {"kind": "boost", "color": "#112233"}))["color"] == "#112233"
    assert (await dash.ok("greetings", "get-styles"))["premium"] is True


@pytest.mark.parametrize("payload, error", [
    ({"kind": "welcome", "image_url": "http://example.com/a.gif"}, "dash_err_greeting_image"),
    ({"kind": "welcome", "color": "rot"}, "dash_err_greeting_color"),
    ({"kind": "welcome", "title": "x" * 257}, "dash_err_greeting_title_too_long"),
])
async def test_dashboard_fehler(dash, payload, error):
    assert await dash.error("greetings", "set-style", payload) == t(error, max=256)


@pytest.mark.parametrize("payload", [
    {"kind": "geburtstag"},
    {"kind": "welcome", "style": "bild"},
    {"kind": "welcome", "tier_message": True},
    {"kind": "goodbye", "wait_for_rules": True},
    {"kind": "boost", "tier_message": "ja"},
    {"kind": "welcome", "title": 5},
])
async def test_dashboard_ungueltige_anfrage(dash, payload):
    assert await dash.error("greetings", "set-style", payload) == t("dash_err_invalid_request")
