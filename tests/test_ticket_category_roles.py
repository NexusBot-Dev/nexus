"""Rollen einer Ticket-Kategorie (dashboard/tickets.py, systems/ticket_category_ui.py, systems/hierarchy.py).

Die Rollen einer Kategorie sehen alle künftigen Tickets dort. Festlegen darf sie deshalb nur, wer in Discord selbst
Zugriff vergeben könnte: „Rollen verwalten“ und die Kategorie selbst sehen. Sonst trüge sich jemand mit
„Server verwalten“ selbst als Support-Rolle von z. B. „Beschwerden“ ein und läse alle Beschwerden mit."""
import types

import pytest

from database import db_ticket_categories
from emojis import NexusEmojis
from systems.hierarchy import perm_label
from systems.ticket_category_ui import EditRoleSelectView, RoleSelectView
from tests.conftest import query_one, t
from tests.fakes import FakeInteraction
from translations import TRANSLATIONS

T = "tickets"
LANG = TRANSLATIONS["de"]
HIDDEN = t("dash_hidden_channel")


@pytest.fixture(autouse=True)
def bot_can_create_categories(guild):
    guild.bot_role.permissions.update(attach_files=True)   # braucht Nexus für Ticket-Kategorien


@pytest.fixture
def mod(guild):
    """„Server verwalten“ und die üblichen Rechte eines Mitglieds — aber kein Admin und ohne „Rollen verwalten“."""
    guild.mod_role.permissions.update(view_channel=True, send_messages=True, read_message_history=True)
    return guild.moderator


def missing(*perms: str) -> str:
    return t("perm_issue_actor_missing_perms", perms=", ".join(f"`{perm_label(p)}`" for p in perms))


async def complaints(dash, guild):
    """Kategorie „Beschwerden“, vom Admin angelegt — und ihre Discord-Kategorie."""
    created = await dash.ok(T, "create-category", {"name": "Beschwerden"})
    row = await query_one("SELECT category_channel_id FROM ticket_categories WHERE id = %s", created["id"])
    return created["id"], guild.get_channel(row["category_channel_id"])


async def roles_of(category_id: int) -> set[int]:
    return set(await db_ticket_categories.get_category_roles(category_id))


def set_roles(category_id: int, *roles) -> dict:
    return {"category_id": category_id, "role_ids": [str(r.id) for r in roles]}


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────

async def test_ohne_rollen_verwalten_keine_eigene_support_rolle(dash, guild, mod):
    category_id, _ = await complaints(dash, guild)
    assert await dash.error(T, "set-category-roles", set_roles(category_id, guild.mod_role), user=mod) == missing("manage_roles")
    assert await roles_of(category_id) == set()


async def test_mit_rollen_verwalten_nur_fuer_sichtbare_kategorien(dash, guild, mod):
    guild.mod_role.permissions.update(manage_roles=True)
    category_id, discord_category = await complaints(dash, guild)

    discord_category.member_denied[mod.id] = {"view_channel"}   # nur für Admins sichtbar (wie nach dem Anlegen)
    expected = t("perm_issue_actor_channel_perms", subject=f"#{HIDDEN}", perms=f"`{perm_label('view_channel')}`")
    assert await dash.error(T, "set-category-roles", set_roles(category_id, guild.mod_role), user=mod) == expected
    assert await roles_of(category_id) == set()

    discord_category.member_denied.clear()   # ein Admin hat sie für die Mods freigegeben
    data = await dash.ok(T, "set-category-roles", set_roles(category_id, guild.mod_role), user=mod)
    assert data["roles"] == [{"id": str(guild.mod_role.id), "name": guild.mod_role.name}]
    assert await roles_of(category_id) == {guild.mod_role.id}


async def test_admin_darf_rollen_setzen_und_unveraendert_speichern_darf_jeder(dash, guild, mod):
    category_id, _ = await complaints(dash, guild)
    await dash.ok(T, "set-category-roles", set_roles(category_id, guild.mod_role))   # Admin
    assert await roles_of(category_id) == {guild.mod_role.id}
    # Dieselbe Liste noch einmal (z. B. andere Einstellung der Kategorie gespeichert): nichts zu prüfen
    await dash.ok(T, "set-category-roles", set_roles(category_id, guild.mod_role, guild.mod_role), user=mod)
    # Entfernen ist genauso eine Änderung
    assert await dash.error(T, "set-category-roles", set_roles(category_id), user=mod) == missing("manage_roles")
    assert await roles_of(category_id) == {guild.mod_role.id}


async def test_neue_kategorie_mit_rollen_nur_von_admins(dash, guild, mod):
    guild.mod_role.permissions.update(manage_roles=True)
    payload = {"name": "Beschwerden", "role_ids": [str(guild.mod_role.id)]}
    assert await dash.error(T, "create-category", payload, user=mod) == missing("administrator")
    assert [c for c in guild.calls if c[0] == "guild.create_category"] == []   # nichts angelegt

    await dash.ok(T, "create-category", {"name": "Beschwerden"}, user=mod)   # ohne Rollen: geht
    created = await dash.ok(T, "create-category", {**payload, "name": "Bewerbungen"})   # Admin
    assert await roles_of(created["id"]) == {guild.mod_role.id}


# ── /ticket category-add und category-edit ──────────────────────────────────────────────────────

def interaction_by(guild, user) -> FakeInteraction:
    interaction = FakeInteraction(guild)
    interaction.user = user
    interaction.client = types.SimpleNamespace(user=guild.me)
    return interaction


async def pick_roles(select, guild, user, *roles) -> FakeInteraction:
    interaction = interaction_by(guild, user)
    select._values = list(roles)
    await select.callback(interaction)
    return interaction


async def test_slash_neue_kategorie_rollen_nur_von_admins(dash, guild, mod):
    guild.mod_role.permissions.update(manage_roles=True)
    category_id, discord_category = await complaints(dash, guild)
    discord_category.member_denied[mod.id] = {"view_channel"}

    view = RoleSelectView(category_id, LANG)
    interaction = await pick_roles(view.select_roles, guild, mod, guild.mod_role)
    text = t("perm_issue_actor_channel_perms", subject=discord_category.mention, perms=f"`{perm_label('view_channel')}`")
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {text}"
    assert await roles_of(category_id) == set()

    await pick_roles(view.select_roles, guild, guild.admin, guild.mod_role)
    assert await roles_of(category_id) == {guild.mod_role.id}


async def test_slash_rollen_bearbeiten_ohne_rollen_verwalten(dash, guild, mod):
    category_id, _ = await complaints(dash, guild)
    view = EditRoleSelectView(category_id, LANG, parent_view=None, current_role_ids=[])
    interaction = await pick_roles(view.select_roles, guild, mod, guild.mod_role)
    assert interaction.sent[-1]["content"] == f"{NexusEmojis.ERROR} {missing('manage_roles')}"
    assert await roles_of(category_id) == set()
