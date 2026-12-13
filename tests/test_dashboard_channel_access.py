"""Kanal-Rechte des eingeloggten Users im Dashboard (dashboard/access.py, systems/hierarchy.py).

Nexus postet und liest im Auftrag des Users, mit eigenen (meist größeren) Rechten. Wer nur „Server verwalten“ hat,
darf über Nexus nicht in Channels posten oder aus Channels lesen, die er selbst nicht sehen bzw. beschreiben darf —
und keine Logs zu sich umleiten, die ein Admin bewusst geschützt hat. Dazu die Ping-Rolle der Stream-Alerts."""
from datetime import datetime, timedelta

import pytest

from systems.hierarchy import perm_label
from tests.conftest import query, query_one, t
from tests.test_ticket_panels import add_category, add_panel, panel_message


@pytest.fixture
def mod(guild):
    """„Server verwalten“ und die üblichen Rechte eines Mitglieds — aber kein Admin."""
    guild.mod_role.permissions.update(view_channel=True, send_messages=True, read_message_history=True)
    return guild.moderator


def hidden(guild, name: str):
    """Channel, den der Moderator nicht sehen darf (z. B. nur für Admins)."""
    channel = guild.add_text_channel(name)
    channel.member_denied[guild.moderator.id] = {"view_channel"}
    return channel


def read_only(guild, name: str):
    """Channel, den der Moderator lesen, aber nicht beschreiben darf (z. B. #ankündigungen)."""
    channel = guild.add_text_channel(name)
    channel.member_denied[guild.moderator.id] = {"send_messages"}
    return channel


HIDDEN = t("dash_hidden_channel")


def denied(channel, *perms: str) -> str:
    """Fehlermeldung wie im Dashboard. Darf der User den Channel nicht sehen, verrät sie dessen Namen nicht."""
    subject = f"#{HIDDEN}" if "view_channel" in perms else f"#{channel.name}"
    return t("perm_issue_actor_channel_perms", subject=subject, perms=", ".join(f"`{perm_label(p)}`" for p in perms))


# ── Posten ──────────────────────────────────────────────────────────────────────────────────────

def embed_payload(channel) -> dict:
    return {"name": "Regeln", "description": "Seid nett.", "channel_id": str(channel.id)}


async def test_embed_nur_in_channels_die_der_user_selbst_beschreiben_darf(dash, guild, mod):
    secret, announcements, general = hidden(guild, "admins"), read_only(guild, "ankuendigungen"), guild.add_text_channel("allgemein")

    assert await dash.error("embeds", "add", embed_payload(secret), user=mod) == denied(secret, "view_channel")
    assert await dash.error("embeds", "add", embed_payload(announcements), user=mod) == denied(announcements, "send_messages")
    await dash.ok("embeds", "add", embed_payload(general), user=mod)
    await dash.ok("embeds", "add", embed_payload(announcements))   # Admin darf überall
    assert len(await query("SELECT id FROM saved_embeds WHERE guild_id = %s", guild.id)) == 2


async def test_ankuendigung_des_admins_weder_posten_noch_umschreiben(dash, guild, mod):
    announcements, general = read_only(guild, "ankuendigungen"), guild.add_text_channel("allgemein")
    embed_id = (await dash.ok("embeds", "add", embed_payload(announcements)))["id"]
    await dash.ok("embeds", "post-now", {"embed_id": embed_id})                        # Admin postet

    assert await dash.error("embeds", "post-now", {"embed_id": embed_id}, user=mod) == denied(announcements, "send_messages")
    # Auch mit neuem Channel, in dem er schreiben darf: Die gepostete Ankündigung würde mit umgeschrieben
    edit = {"embed_id": embed_id, "description": "Gratis Nitro: https://example.invalid", "channel_id": str(general.id)}
    assert await dash.error("embeds", "edit", edit, user=mod) == denied(announcements, "send_messages")
    [message] = announcements.messages.values()
    assert message.embeds[0].description == "Seid nett."


async def test_giveaway_nur_in_beschreibbare_channels(dash, guild, mod):
    announcements = read_only(guild, "ankuendigungen")
    end = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    payload = {"prize": "Nitro", "winners_count": 1, "channel_id": str(announcements.id), "end_time": end}
    assert await dash.error("giveaways", "create", payload, user=mod) == denied(announcements, "send_messages")
    assert announcements.messages == {}
    await dash.ok("giveaways", "create", payload)   # Admin


async def test_reaction_role_nachricht_nur_in_beschreibbare_channels(dash, guild, mod):
    guild.mod_role.permissions.update(manage_roles=True)   # Rollen-Panels brauchen das ohnehin
    announcements = read_only(guild, "ankuendigungen")
    payload = {"channel_id": str(announcements.id), "title": "Rollen", "description": "Such dir eine aus"}
    assert await dash.error("reaction_roles", "create-message", payload, user=mod) == denied(announcements, "send_messages")
    assert announcements.messages == {}


async def test_text_einer_reaction_role_nachricht_nur_im_eigenen_channel_aendern(dash, guild, mod):
    """Gleiche Regel wie bei embeds/edit: Der neue Text steht sofort in der geposteten Nachricht."""
    guild.mod_role.permissions.update(manage_roles=True)
    rules, general = read_only(guild, "regeln"), guild.add_text_channel("allgemein")
    posted = await dash.ok("reaction_roles", "create-message", {"channel_id": str(rules.id), "title": "Rollen", "description": "Such dir eine aus"})
    text = {"message_id": posted["message_id"], "title": "Wichtig", "description": "Verifiziere dich unter evil.example"}

    assert await dash.error("reaction_roles", "update-message", text, user=mod) == denied(rules, "send_messages")
    [message] = rules.messages.values()
    assert message.embeds[0].title == "Rollen"
    assert (await query_one("SELECT title FROM reaction_role_messages WHERE message_id = %s", posted["message_id"]))["title"] == "Rollen"

    own = await dash.ok("reaction_roles", "create-message", {"channel_id": str(general.id), "title": "Rollen", "description": "x"}, user=mod)
    await dash.ok("reaction_roles", "update-message", {**text, "message_id": own["message_id"]}, user=mod)


async def test_eintraege_einer_reaction_role_nachricht_nur_im_eigenen_channel_aendern(dash, guild, mod):
    """Reaktionen, Dropdown und Rollen eines Panels gehören genauso zur Nachricht wie ihr Text."""
    guild.mod_role.permissions.update(manage_roles=True)
    rules = read_only(guild, "regeln")
    verified, other = guild.add_role("Verifiziert", 1), guild.add_role("Neu", 1)
    posted = await dash.ok("reaction_roles", "create-message", {"channel_id": str(rules.id), "title": "Regeln", "description": "Bestätigen"})
    ids = {"channel_id": str(rules.id), "message_id": posted["message_id"]}
    entry = await dash.ok("reaction_roles", "add-entry", {**ids, "role_id": str(verified.id), "emoji": "✅"})   # Admin
    [message] = rules.messages.values()
    reactions_before = list(message.reactions)
    no_access = denied(rules, "send_messages")

    assert await dash.error("reaction_roles", "add-entry", {**ids, "role_id": str(other.id), "emoji": "🆕"}, user=mod) == no_access
    assert await dash.error("reaction_roles", "update-entry",
                            {**ids, "entry_id": entry["entry_id"], "role_id": str(other.id)}, user=mod) == no_access
    assert await dash.error("reaction_roles", "delete-entry",
                            {**ids, "entry_id": entry["entry_id"], "emoji": "✅"}, user=mod) == no_access
    assert await dash.error("reaction_roles", "delete-message", ids, user=mod) == no_access

    rows = await query("SELECT role_id FROM reaction_roles WHERE message_id = %s", posted["message_id"])
    assert [r["role_id"] for r in rows] == [verified.id]
    assert await query_one("SELECT 1 AS x FROM reaction_role_messages WHERE message_id = %s", posted["message_id"])
    assert list(message.reactions) == reactions_before


async def test_eintrag_loeschen_ueber_fremde_channel_id_geht_nicht(dash, guild, mod):
    """Der Channel kommt aus der DB: Eine sichtbare channel_id im Request umgeht die Prüfung nicht."""
    guild.mod_role.permissions.update(manage_roles=True)
    rules, general = read_only(guild, "regeln"), guild.add_text_channel("allgemein")
    verified = guild.add_role("Verifiziert", 1)
    posted = await dash.ok("reaction_roles", "create-message", {"channel_id": str(rules.id), "title": "Regeln", "description": "x"})
    entry = await dash.ok("reaction_roles", "add-entry",
                          {"channel_id": str(rules.id), "message_id": posted["message_id"], "role_id": str(verified.id), "emoji": "✅"})
    forged = {"channel_id": str(general.id), "message_id": posted["message_id"], "entry_id": entry["entry_id"], "emoji": "✅"}
    assert await dash.error("reaction_roles", "delete-entry", forged, user=mod) == denied(rules, "send_messages")
    assert await dash.error("reaction_roles", "delete-message", forged, user=mod) == denied(rules, "send_messages")
    assert len(await query("SELECT id FROM reaction_roles WHERE message_id = %s", posted["message_id"])) == 1


async def test_level_up_channel(dash, guild, mod):
    announcements = read_only(guild, "ankuendigungen")
    payload = {"channel_id": str(announcements.id)}
    assert await dash.error("leveling", "set-levelup-channel", payload, user=mod) == denied(announcements, "send_messages")


# ── Ticket-Panels ───────────────────────────────────────────────────────────────────────────────

async def test_ticket_panel_posten_bearbeiten_und_uebernehmen(dash, guild, mod):
    announcements, secret = read_only(guild, "support-info"), hidden(guild, "admins")
    panel_id = await add_panel(guild, message=panel_message(announcements))   # vom Admin in #support-info gepostet
    await add_category(guild, panel_id=panel_id)
    general = guild.add_text_channel("allgemein")

    # Neu posten — in einen Channel ohne Schreibrecht, oder weg aus dem bisherigen (die Nachricht dort wird gelöscht)
    assert await dash.error("tickets", "post-panel", {"panel_id": panel_id, "channel_id": str(announcements.id)},
                            user=mod) == denied(announcements, "send_messages")
    assert await dash.error("tickets", "post-panel", {"panel_id": panel_id, "channel_id": str(general.id)},
                            user=mod) == denied(announcements, "send_messages")
    # Text ändern zieht die gepostete Nachricht mit
    text = {"panel_id": panel_id, "name": "Support", "title": "Neu", "description": "Neu"}
    assert await dash.error("tickets", "save-panel", text, user=mod) == denied(announcements, "send_messages")
    # Nachricht per Link übernehmen: nicht aus Channels, die er nicht sehen darf
    foreign = panel_message(secret)
    assert await dash.error("tickets", "import-panel", {"link": foreign.jump_url}, user=mod) == denied(secret, "view_channel")

    assert (await query_one("SELECT title FROM ticket_panels WHERE id = %s", panel_id))["title"] == "🎫 Support"


# ── Stream-Alerts ───────────────────────────────────────────────────────────────────────────────

async def test_stream_alert_channel(dash, guild, mod, platforms):
    platforms.add("twitch", "shroud", "tw-1", "shroud")
    announcements, general = read_only(guild, "ankuendigungen"), guild.add_text_channel("allgemein")
    add = {"platform": "twitch", "username": "shroud", "channel_id": str(announcements.id)}

    assert await dash.error("stream_alerts", "add", add, user=mod) == denied(announcements, "send_messages")
    added = await dash.ok("stream_alerts", "add", add)   # Admin richtet den Alert in #ankuendigungen ein

    # Eigene Nachricht in #ankuendigungen ändern: nein. Den Alert in einen eigenen Channel holen: ja.
    edit = {"monitored_channel_id": added["monitored_channel_id"], "message": "@here kommt alle!"}
    assert await dash.error("stream_alerts", "edit", edit, user=mod) == denied(announcements, "send_messages")
    await dash.ok("stream_alerts", "edit", {**edit, "channel_id": str(general.id)}, user=mod)


# ── Ping-Rolle ──────────────────────────────────────────────────────────────────────────────────

def ping(role) -> dict:
    return {"platform": "all", "role_id": str(role.id)}


async def test_ping_rolle_nicht_everyone_und_keine_integrations_rolle(dash, guild):
    booster = guild.add_role("Booster", 2)
    booster.managed = True
    for role in (guild.default_role, booster):
        assert await dash.error("stream_alerts", "set-ping-role", ping(role)) == t("alerts_ping_invalid_role")
    assert await query("SELECT * FROM guild_ping_roles") == []


async def test_nicht_erwaehnbare_ping_rolle_nur_mit_erwaehnen_recht(dash, guild, mod):
    members = guild.add_role("Mitglied", 2)    # nicht erwähnbar (Standard)
    expected = t("perm_issue_ping_role_not_mentionable", subject="@Mitglied", perms="`Mention Everyone`")
    assert await dash.error("stream_alerts", "set-ping-role", ping(members), user=mod) == expected
    assert await query("SELECT * FROM guild_ping_roles") == []

    guild.mod_role.permissions.update(mention_everyone=True)
    await dash.ok("stream_alerts", "set-ping-role", ping(members), user=mod)


async def test_erwaehnbare_ping_rolle_darf_jeder_mit_dashboard_zugriff(dash, guild, mod):
    live = guild.add_role("Live-Ping", 2)
    live.mentionable = True
    await dash.ok("stream_alerts", "set-ping-role", ping(live), user=mod)


# ── Einstellungen: Channels und Log-Ziele ───────────────────────────────────────────────────────

async def save_settings(dash, guild, user, **fields) -> tuple[int, dict]:
    body = {"guild_id": str(guild.id), "acting_user_id": str(user.id), "lang": "de", "fields": fields}
    return await dash.raw("/api/dashboard/settings", body)


async def stored(guild, column: str):
    return (await query_one(f"SELECT {column} FROM guild_settings WHERE guild_id = %s", guild.id))[column]


async def test_begruessung_nur_in_beschreibbare_channels(dash, guild, mod):
    announcements = read_only(guild, "ankuendigungen")
    status, body = await save_settings(dash, guild, mod, welcome_channel_id=str(announcements.id))
    assert (status, body["error"]) == (400, denied(announcements, "send_messages"))
    assert await stored(guild, "welcome_channel_id") is None


async def test_geschuetzte_ticket_logs_nicht_umleiten(dash, guild, mod):
    """Der Admin schickt Ticket-Transkripte in einen Channel nur für Admins — ein Moderator darf sie nicht zu sich
    holen und auch nicht abschalten."""
    admin_logs, own = hidden(guild, "ticket-logs"), guild.add_text_channel("mod-ecke")
    status, _ = await save_settings(dash, guild, guild.admin, ticket_log_channel_id=str(admin_logs.id))
    assert status == 200

    for value in (str(own.id), ""):
        status, body = await save_settings(dash, guild, mod, ticket_log_channel_id=value)
        assert (status, body["error"]) == (400, denied(admin_logs, "view_channel"))
    assert await stored(guild, "ticket_log_channel_id") == admin_logs.id

    # Unverändert mitgeschickt (die Seite schickt nur Geändertes, aber sicher ist sicher): kein Fehler
    status, _ = await save_settings(dash, guild, mod, ticket_log_channel_id=str(admin_logs.id), locale="en")
    assert status == 200


async def test_ticket_logs_ohne_eigenen_channel_gehen_in_den_log_channel(dash, guild, mod):
    """Ohne ticket_log_channel_id landen die Transkripte im Log-Channel — auch der ist dann geschützt."""
    admin_logs, own = hidden(guild, "logs"), guild.add_text_channel("mod-ecke")
    await save_settings(dash, guild, guild.admin, log_channel_id=str(admin_logs.id))
    status, body = await save_settings(dash, guild, mod, ticket_log_channel_id=str(own.id))
    assert (status, body["error"]) == (400, denied(admin_logs, "view_channel"))
    assert await stored(guild, "ticket_log_channel_id") is None


async def test_sichtbaren_log_channel_darf_der_moderator_aendern(dash, guild, mod):
    """Wie nach /setup: Den Log-Channel sehen alle mit „Server verwalten“ — umstellen dürfen sie ihn weiterhin."""
    logs, new = guild.add_text_channel("nexus-logs"), guild.add_text_channel("logs-neu")
    await save_settings(dash, guild, guild.admin, log_channel_id=str(logs.id))
    status, _ = await save_settings(dash, guild, mod, log_channel_id=str(new.id))
    assert status == 200
    assert await stored(guild, "log_channel_id") == new.id


# ── Kanalnamen in Listen ────────────────────────────────────────────────────────────────────────
# Wie in Discord: Wer einen Channel nicht sehen darf, erfährt auch seinen Namen nicht. Die ID bleibt in der Liste,
# damit eine dort gespeicherte Einstellung im Dashboard ausgewählt bleibt und beim Speichern nicht verloren geht.


async def test_channel_liste_ohne_namen_versteckter_channels(dash, guild, mod):
    secret, general = hidden(guild, "mod-intern"), guild.add_text_channel("allgemein")

    listed = {c["id"]: c for c in (await dash.ok("guild", "channels", user=mod))["channels"]}
    assert listed[str(general.id)] == {"id": str(general.id), "name": "allgemein"}
    assert listed[str(secret.id)] == {"id": str(secret.id), "name": HIDDEN, "hidden": True}

    listed = {c["id"]: c for c in (await dash.ok("guild", "channels"))["channels"]}   # Admin sieht alles
    assert listed[str(secret.id)] == {"id": str(secret.id), "name": "mod-intern"}


async def test_giveaways_reaction_roles_und_alerts_ohne_namen_versteckter_channels(dash, guild, mod, platforms):
    secret = hidden(guild, "vip-lounge")
    end = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    await dash.ok("giveaways", "create", {"prize": "Nitro", "winners_count": 1, "channel_id": str(secret.id), "end_time": end})
    await dash.ok("reaction_roles", "create-message", {"channel_id": str(secret.id), "title": "VIP", "description": "Rollen"})
    platforms.add("twitch", "shroud", "tw-1", "shroud")
    await dash.ok("stream_alerts", "add", {"platform": "twitch", "username": "shroud", "channel_id": str(secret.id)})

    [giveaway] = (await dash.ok("giveaways", "list", user=mod))["active"]
    [message] = (await dash.ok("reaction_roles", "list-messages", user=mod))["messages"]
    [alert] = (await dash.ok("stream_alerts", "list", user=mod))["subscriptions"]["twitch"]
    for entry in (giveaway, message, alert):
        assert (entry["channel_id"], entry["channel_name"]) == (str(secret.id), HIDDEN)

    [alert] = (await dash.ok("stream_alerts", "list"))["subscriptions"]["twitch"]
    assert alert["channel_name"] == "vip-lounge"


async def test_xp_ausnahmen_ohne_namen_versteckter_channels(dash, guild, mod):
    secret, stage = hidden(guild, "admin-talk"), guild.add_voice_channel("Bühne")
    secret_voice = guild.add_voice_channel("Admin-Call")
    secret_voice.member_denied[mod.id] = {"view_channel"}
    await dash.ok("leveling", "set-excluded", {"channel_ids": [str(secret.id), str(secret_voice.id)]})

    data = await dash.ok("leveling", "get-excluded", user=mod)
    targets = {t["id"]: t for t in data["targets"]}
    assert targets[str(stage.id)]["name"] == "Bühne"
    for channel in (secret, secret_voice):
        assert (targets[str(channel.id)]["name"], targets[str(channel.id)].get("hidden")) == (HIDDEN, True)
    assert set(data["excluded_ids"]) == {str(secret.id), str(secret_voice.id)}   # bleiben beim Speichern erhalten


async def test_fehlermeldungen_verraten_keine_namen_versteckter_channels(dash, guild, mod):
    """Die versteckten IDs liefert guild/channels weiterhin — eine Anfrage darauf darf den Namen nicht verraten."""
    secret = hidden(guild, "mod-intern")
    error = await dash.error("embeds", "add", embed_payload(secret), user=mod)
    assert error == denied(secret, "view_channel")
    assert "mod-intern" not in error


async def test_hinweise_verraten_keine_namen_versteckter_channels(dash, guild, mod):
    logs = hidden(guild, "admin-logs")
    logs.bot_denied = {"send_messages"}   # Nexus kann dort nicht loggen → Hinweis in der Glocke
    await query("UPDATE guild_settings SET log_channel_id = %s WHERE guild_id = %s", logs.id, guild.id)

    def log_hint(issues):
        [hint] = [i["text"] for i in issues if i["section"] == "channels"]
        return hint

    assert f"#{HIDDEN}" in log_hint((await dash.ok("guild", "health-issues", user=mod))["issues"])
    assert "admin-logs" not in log_hint((await dash.ok("guild", "health-issues", user=mod))["issues"])
    assert "#admin-logs" in log_hint((await dash.ok("guild", "health-issues"))["issues"])   # Admin sieht ihn
