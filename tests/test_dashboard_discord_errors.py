"""Dashboard-Aktionen lösen keine vermeidbaren Fehlantworten bei Discord aus.

Discord zählt abgelehnte Anfragen (401/403/429) gegen die IP des Bots; ab 10.000 in 10 Minuten sperrt Cloudflare sie
für alle Server. Wer das Dashboard bedient, darf das nicht beliebig oft auslösen können: Fehlen Nexus die Rechte,
lehnt das Dashboard ab, bevor eine Anfrage an Discord geht."""
import discord
import pytest

from systems import embed_posts
from tests.conftest import query, query_one, t
from tests.fakes import forbidden
from tests.test_ticket_panels import panel_message


def record_calls(channel, method: str) -> list:
    """Zählt Aufrufe einer Kanal-Methode — auch die, die Discord ablehnen würde."""
    calls = []
    original = getattr(channel, method)

    async def wrapper(*args, **kwargs):
        calls.append((args, kwargs))
        return await original(*args, **kwargs)

    setattr(channel, method, wrapper)
    return calls


async def add_embed(dash, channel) -> int:
    data = await dash.ok("embeds", "add", {"name": "Regeln", "description": "Seid nett.", "channel_id": str(channel.id)})
    return data["id"]


# ── Posten ──────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("denied", ["view_channel", "send_messages", "embed_links"])
async def test_embed_posten_ohne_rechte_fragt_discord_nicht(dash, guild, denied):
    channel = guild.add_text_channel("ankuendigungen")
    embed_id = await add_embed(dash, channel)
    channel.bot_denied = {denied}
    sends = record_calls(channel, "send")

    assert await dash.error("embeds", "post-now", {"embed_id": embed_id}) == t("dash_err_no_post_permission")
    assert sends == []


async def test_embed_posten_mit_rechten(dash, guild):
    channel = guild.add_text_channel("ankuendigungen")
    embed_id = await add_embed(dash, channel)
    data = await dash.ok("embeds", "post-now", {"embed_id": embed_id})
    assert int(data["message_id"]) in channel.messages


async def test_reaction_role_nachricht_ohne_rechte_fragt_discord_nicht(dash, guild):
    channel = guild.add_text_channel("rollen", bot_denied={"embed_links"})
    sends = record_calls(channel, "send")
    payload = {"channel_id": str(channel.id), "title": "Rollen", "description": "Such dir eine aus"}

    assert await dash.error("reaction_roles", "create-message", payload) == t("dash_err_no_post_permission")
    assert sends == []
    assert await query("SELECT * FROM reaction_role_messages") == []


# ── Tickets ─────────────────────────────────────────────────────────────────────────────────────

async def test_panel_per_link_ohne_leserecht_fragt_discord_nicht(dash, guild):
    channel = guild.add_text_channel("tickets", bot_denied={"read_message_history"})
    message = panel_message(channel)
    fetches = record_calls(channel, "fetch_message")

    assert await dash.error("tickets", "import-panel", {"link": message.jump_url}) == t("dash_err_message_no_access")
    assert fetches == []


async def category_in_discord(guild, **channel_kwargs) -> tuple:
    """Ticket-Kategorie, zu der es die Discord-Kategorie wirklich gibt (ein Textkanal-Fake reicht, siehe fakes.py)."""
    discord_category = guild.add_text_channel("Support", **channel_kwargs)
    await query("INSERT INTO ticket_categories (guild_id, name, category_channel_id) VALUES (%s, %s, %s)",
                guild.id, "Support", discord_category.id)
    row = await query_one("SELECT MAX(id) AS id FROM ticket_categories WHERE guild_id = %s", guild.id)
    return discord_category, row["id"]


async def test_kategorie_ohne_kanaele_verwalten_fragt_discord_nicht(dash, guild):
    discord_category, category_id = await category_in_discord(guild, bot_denied={"manage_channels"})
    missing = t("dash_err_missing_manage_channels")

    assert await dash.error("tickets", "rename-category", {"category_id": category_id, "name": "Neu"}) == missing
    assert await dash.error("tickets", "delete-category", {"category_id": category_id}) == missing
    assert [c for c in guild.calls if c[0] in ("channel.edit", "channel.delete")] == []
    assert (await query_one("SELECT name FROM ticket_categories WHERE id = %s", category_id))["name"] == "Support"

    # Mit dem Recht klappt beides wie bisher
    discord_category.bot_denied = set()
    await dash.ok("tickets", "rename-category", {"category_id": category_id, "name": "Neu"})
    assert discord_category.name == "Neu"
    await dash.ok("tickets", "delete-category", {"category_id": category_id})
    assert guild.get_channel(discord_category.id) is None


# ── Bearbeitete Embeds in bereits geposteten Nachrichten ───────────────────────────────────────

async def test_embed_bearbeiten_ohne_kanalzugriff_fragt_discord_nicht(dash, guild):
    channel = guild.add_text_channel("ankuendigungen")
    embed_id = await add_embed(dash, channel)
    for _ in range(3):
        await dash.ok("embeds", "post-now", {"embed_id": embed_id})

    data = await dash.ok("embeds", "edit", {"embed_id": embed_id, "description": "Erste Änderung"})
    assert (data["posts_updated"], data["posts_failed"], data["posts_removed"]) == (3, 0, 0)
    assert all(m.embeds[0].description == "Erste Änderung" for m in channel.messages.values())
    assert channel.edit_attempts == 3

    channel.bot_denied = {"view_channel"}
    data = await dash.ok("embeds", "edit", {"embed_id": embed_id, "description": "Zweite Änderung"})
    assert (data["posts_updated"], data["posts_failed"], data["posts_removed"]) == (0, 3, 0)
    assert channel.edit_attempts == 3   # kein weiterer Versuch


async def test_embed_bearbeiten_bricht_nach_wenigen_403_ab(dash, guild):
    """Lehnt Discord trotz sichtbarem Kanal ab (z. B. archivierter Thread), bleibt es bei wenigen Versuchen —
    sonst brächte jede Bearbeitung bis zu MAX_TRACKED_POSTS (25) abgelehnte Anfragen."""
    channel = guild.add_text_channel("ankuendigungen")
    embed_id = await add_embed(dash, channel)
    for _ in range(5):
        await dash.ok("embeds", "post-now", {"embed_id": embed_id})

    attempts = []

    class Rejecting:
        def __init__(self, message_id):
            self.id = message_id

        async def edit(self, **kwargs):
            attempts.append(self.id)
            raise forbidden(50001)

    channel.get_partial_message = Rejecting
    data = await dash.ok("embeds", "edit", {"embed_id": embed_id, "description": "Neu"})

    assert len(attempts) == embed_posts.MAX_FORBIDDEN_PER_REFRESH
    assert (data["posts_updated"], data["posts_failed"], data["posts_removed"]) == (0, 5, 0)


# ── Lesende Aktionen (großzügiges Limit, deshalb besonders wichtig) ────────────────────────────────

def take_bot_permission(guild, name: str) -> None:
    perms = guild.bot_role.permissions
    guild.bot_role.permissions = discord.Permissions(perms.value & ~discord.Permissions(**{name: True}).value)


async def test_bannliste_ohne_bannrecht_fragt_discord_nicht(dash, guild):
    take_bot_permission(guild, "ban_members")
    assert await dash.error("moderation", "list-bans") == t("dash_err_mod_bot_no_ban")
    assert guild.ban_list_fetches == 0


async def test_bannliste_nur_wer_selbst_bannen_darf(dash, guild):
    """Discord zeigt die Bannliste nur mit „Mitglieder bannen“ — „Server verwalten“ reicht nicht."""
    guild.banned[123456789] = "Spam"
    assert await dash.error("moderation", "list-bans", user=guild.moderator) == t("dash_err_mod_actor_no_ban")
    assert guild.ban_list_fetches == 0


async def test_bannliste_mit_bannrecht(dash, guild):
    guild.banned[123456789] = "Spam"
    data = await dash.ok("moderation", "list-bans")
    assert [(b["user_id"], b["reason"]) for b in data["bans"]] == [("123456789", "Spam")]


async def test_automod_uebersicht_ohne_server_verwalten_fragt_discord_nicht(dash, guild):
    take_bot_permission(guild, "manage_guild")
    assert await dash.error("automod", "status") == t("perm_issue_missing_perms", perms="`Manage Guild`")
    assert guild.automod_fetches == 0


async def test_entbannen_ohne_bannrecht_fragt_discord_nicht(dash, guild):
    guild.banned[123456789] = "Spam"
    take_bot_permission(guild, "ban_members")
    unbans = record_calls(guild, "unban")
    assert await dash.error("moderation", "unban", {"user_id": "123456789"}) == t("dash_err_mod_bot_no_ban")
    assert unbans == []


async def test_entbannen_mit_bannrecht(dash, guild):
    guild.banned[123456789] = "Spam"
    await dash.ok("moderation", "unban", {"user_id": "123456789"})
    assert 123456789 not in guild.banned
