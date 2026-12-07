import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC
import discord
from discord import app_commands
from discord.ext import commands
from config import OWNER_ID, SUPPORT_GUILD_ID, DEV_GUILD_ID
from cogs.announcements import broadcast_announcement
from database import db_content_blocks, db_settings, db_stream_schedule
from emojis import NexusEmojis
from systems import member_data, stream_schedule
from systems.ui import ConfirmView, error_msg
from translations import LOCALE_MAP, TRANSLATIONS

log = logging.getLogger(__name__)

class BroadcastTargetView(discord.ui.View):
    def __init__(self, support_guild_id: int, dev_guild_id: int):
        super().__init__(timeout=120)
        self.support_guild_id = support_guild_id
        self.dev_guild_id = dev_guild_id

    @discord.ui.button(label="🛠️ Dev Server", style=discord.ButtonStyle.secondary)
    async def dev_only(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BroadcastModal(target_guild_ids=[self.dev_guild_id]))

    @discord.ui.button(label="🧪 Support Server", style=discord.ButtonStyle.secondary)
    async def support_only(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BroadcastModal(target_guild_ids=[self.support_guild_id]))

    @discord.ui.button(label="🚀 Alle Server", style=discord.ButtonStyle.danger)
    async def all_guilds(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BroadcastModal(target_guild_ids=None))

class BroadcastModal(discord.ui.Modal):
    def __init__(self, target_guild_ids: list[int] | None):
        super().__init__(title="Announcement verfassen")
        self.target_guild_ids = target_guild_ids

        self.title_de = discord.ui.TextInput(label="Titel (DE)", max_length=256)
        self.desc_de  = discord.ui.TextInput(label="Beschreibung (DE)", style=discord.TextStyle.paragraph, max_length=4000)
        self.title_en = discord.ui.TextInput(label="Titel (EN)", max_length=256)
        self.desc_en  = discord.ui.TextInput(label="Beschreibung (EN)", style=discord.TextStyle.paragraph, max_length=4000)

        self.add_item(self.title_de)
        self.add_item(self.desc_de)
        self.add_item(self.title_en)
        self.add_item(self.desc_en)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        sent, skipped, failed = await broadcast_announcement(
            interaction.client,
            title={
                "de": self.title_de.value,
                "en": self.title_en.value
            },
            description={
                "de": self.desc_de.value,
                "en": self.desc_en.value
            },
            target_guild_ids=self.target_guild_ids,
        )
        await interaction.followup.send(
            f"{NexusEmojis.CHECKMARK} Broadcast abgeschlossen: {sent} gesendet, {skipped} übersprungen, {failed} fehlgeschlagen.",
            ephemeral=True,
        )


async def _owner_only(interaction: discord.Interaction) -> bool:
    """Antwort zurückstellen (ephemeral, sonst wäre auch die spätere Antwort öffentlich) und prüfen, ob der Bot-Owner fragt.
    Die Gruppe ist nur im Support-Server und nur für Admins sichtbar — das hier ist die eigentliche Sperre."""
    await interaction.response.defer(ephemeral=True)
    if interaction.user.id != OWNER_ID:
        await interaction.followup.send(error_msg("Nicht autorisiert."), ephemeral=True)
        return False
    return True


class OwnerTools(commands.Cog):
    owner = app_commands.Group(
        name="owner", description="Owner-only: Werkzeuge für den Bot-Inhaber",
        guild_ids=[SUPPORT_GUILD_ID],
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot):
        self.bot = bot

    @owner.command(name="broadcast", description="Owner-only: sendet ein Announcement")
    async def broadcast(self, interaction: discord.Interaction):
        if not await _owner_only(interaction):
            return
        await interaction.followup.send(
            "An wen soll gesendet werden?",
            view=BroadcastTargetView(support_guild_id=SUPPORT_GUILD_ID, dev_guild_id=DEV_GUILD_ID),
            ephemeral=True,
        )

    @owner.command(name="user-count", description="Owner-only: zeigt eindeutige Nutzer über alle Server")
    async def user_count(self, interaction: discord.Interaction):
        if not await _owner_only(interaction):
            return
        total = sum(g.member_count for g in self.bot.guilds if g.member_count)
        guild_count = len(self.bot.guilds)
        await interaction.followup.send(
            f"📊 {total:,} eindeutige Nutzer über {guild_count} Server (Schwelle: 10.000)".replace(",", "."),
            ephemeral=True,
        )

    @owner.command(name="content", description="Owner-only: eigene Inhalte eines Servers prüfen, entfernen oder sperren")
    @app_commands.describe(
        guild_id="ID des Servers",
        action="Was passieren soll",
        reason="Grund (beim Sperren, wird gespeichert)",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="Anzeigen", value="status"),
        app_commands.Choice(name="Entfernen", value="remove"),
        app_commands.Choice(name="Entfernen und sperren", value="block"),
        app_commands.Choice(name="Sperre aufheben", value="unblock"),
    ])
    async def content(
        self,
        interaction: discord.Interaction,
        guild_id: str,
        action: app_commands.Choice[str],
        reason: app_commands.Range[str, 1, 500] | None = None,
    ):
        if not await _owner_only(interaction):
            return
        if not (guild_id.isascii() and guild_id.isdigit()):
            await interaction.followup.send(error_msg("Ungültige Server-ID."), ephemeral=True)
            return
        await interaction.followup.send(await run_content_action(self.bot, int(guild_id), action.value, reason), ephemeral=True)

    @owner.command(name="member-cleanup", description="Owner-only: Daten von Usern löschen, die einen Server verlassen haben")
    @app_commands.describe(guild_id="Nur diesen Server prüfen (leer: alle Server)")
    async def member_cleanup(self, interaction: discord.Interaction, guild_id: str | None = None):
        if not await _owner_only(interaction):
            return
        if guild_id is not None:
            guild = self.bot.get_guild(int(guild_id)) if guild_id.isascii() and guild_id.isdigit() else None
            if guild is None:
                await interaction.followup.send(error_msg("Unbekannter Server (oder Nexus ist nicht drauf)."), ephemeral=True)
                return
            guilds = [guild]
        else:
            guilds = list(self.bot.guilds)

        report = await cleanup_preview(guilds)
        if not report.found:
            await interaction.followup.send(format_cleanup_report(report), ephemeral=True)
            return

        confirm = ConfirmView(TRANSLATIONS["de"], owner_id=interaction.user.id, timeout=300)
        await interaction.followup.send(format_cleanup_report(report) + "\n\n**Jetzt löschen?**", view=confirm, ephemeral=True)
        confirm.bind(interaction)
        if not await confirm.wait_result():
            await interaction.followup.send("Abgebrochen, nichts gelöscht.", ephemeral=True)
            return
        await interaction.followup.send(await run_cleanup(report), ephemeral=True)

    @owner.command(name="command-permissions",
                   description="Owner-only: auf welchen Servern Admins eigene Rechte für Nexus-Befehle gesetzt haben")
    @app_commands.describe(command="Nur diesen Befehl zeigen, mit den Servern (z. B. xp oder set_level)")
    async def command_permissions(self, interaction: discord.Interaction, command: str | None = None):
        if not await _owner_only(interaction):
            return
        report = await scan_command_permissions(self.bot, list(self.bot.guilds))
        if command is None:
            text = format_permissions_report(report)
        else:
            text = format_command_servers(report, command.strip().lstrip("/"))
        await interaction.followup.send(text, ephemeral=True)

    @owner.command(name="locale-check",
                   description="Owner-only: Nexus-Sprache je Server mit Community-Status und Discord-Serversprache vergleichen")
    async def locale_check(self, interaction: discord.Interaction):
        if not await _owner_only(interaction):
            return
        text = format_locale_report(list(self.bot.guilds), await db_settings.get_active_locales())
        await interaction.followup.send(text, ephemeral=True)

    @owner.command(name="locale-apply",
                   description="Owner-only: Community-Server mit Discord-Sprache außer de/en von Nexus de auf es/pt/en umstellen")
    async def locale_apply(self, interaction: discord.Interaction):
        if not await _owner_only(interaction):
            return
        switches = locale_switches(list(self.bot.guilds), await db_settings.get_active_locales())
        if not switches:
            await interaction.followup.send(format_locale_switches(switches), ephemeral=True)
            return

        confirm = ConfirmView(TRANSLATIONS["de"], owner_id=interaction.user.id, timeout=300)
        await interaction.followup.send(format_locale_switches(switches) + "\n\n**Jetzt umstellen?**", view=confirm, ephemeral=True)
        confirm.bind(interaction)
        if not await confirm.wait_result():
            await interaction.followup.send("Abgebrochen, nichts umgestellt.", ephemeral=True)
            return
        await interaction.followup.send(await run_locale_switches(switches), ephemeral=True)


# ─── Sprachen (nur lesend: nichts wird umgestellt) ─────────────────────────────────────────────
# Discord meldet ohne Community-Funktion immer en-US. Aussagekräftig ist die Serversprache nur bei Community-Servern.

LOCALE_CANDIDATES = ("es", "pt")   # Sprachen, die niemand aus Versehen einstellt
LOCALE_LIST_MAX = 10


def _discord_language(guild: discord.Guild) -> str | None:
    """Bot-Sprache zur Discord-Serversprache, None für Sprachen, die Nexus nicht hat (z. B. fr)."""
    return LOCALE_MAP.get(str(guild.preferred_locale))


def format_locale_report(guilds: list[discord.Guild], db_locales: dict[int, str]) -> str:
    """Server je Nexus-Sprache, aufgeteilt nach Community und Discord-Serversprache."""
    groups: dict[str, dict[str, int]] = {}     # Nexus-Sprache → Gruppe → Anzahl
    candidates: list[tuple[discord.Guild, str, str]] = []
    missing = 0
    for guild in guilds:
        locale = db_locales.get(guild.id)
        if locale is None:
            missing += 1
            continue
        counts = groups.setdefault(locale, {})
        if "COMMUNITY" not in guild.features:
            key = "ohne Community"
        else:
            language = _discord_language(guild)
            key = f"Community, Discord `{language}`" if language else "Community, Discord andere Sprache"
            if language in LOCALE_CANDIDATES and language != locale:
                candidates.append((guild, locale, language))
        counts[key] = counts.get(key, 0) + 1

    total = sum(sum(c.values()) for c in groups.values())
    lines = [f"**Sprache in Nexus und Discord ({total} Server)**"]
    for locale, counts in sorted(groups.items(), key=lambda item: -sum(item[1].values())):
        lines.append(f"**Nexus `{locale}`: {sum(counts.values())}**")
        for key, count in sorted(counts.items(), key=lambda item: (item[0] == "ohne Community", -item[1], item[0])):
            lines.append(f"- {key}: {count}")
    if missing:
        lines.append(f"{NexusEmojis.WARNING} {missing} Server ohne Einstellungen in der Datenbank")

    lines.append("")
    if not candidates:
        lines.append(f"Kandidaten (Community, Discord {'/'.join(LOCALE_CANDIDATES)}, Nexus anders): keine")
    else:
        lines.append(f"**Kandidaten (Community, Discord {'/'.join(LOCALE_CANDIDATES)}, Nexus anders): {len(candidates)}**")
        candidates.sort(key=lambda item: item[0].name.lower())
        shown = 0
        for guild, locale, language in candidates[:LOCALE_LIST_MAX]:
            line = f"- **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`): Nexus `{locale}`, Discord `{language}`"
            if len("\n".join(lines)) + len(line) > REPORT_MAX_CHARS:
                break
            lines.append(line)
            shown += 1
        if shown < len(candidates):
            lines.append(f"- … und {len(candidates) - shown} weitere Server")
    lines.append("Nur lesend: Es wurde nichts umgestellt.")
    return "\n".join(lines)


# ─── Sprachen umstellen (Schritt 1: nur, wo Discord es eindeutig sagt) ──────────────────────────
# `de` war früher der Standard für neue Server. Umgestellt werden nur Server, die noch `de` haben und als
# Community-Server in Discord bewusst eine andere Sprache eingestellt haben: Spanisch/Portugiesisch → `es`/`pt`, eine
# Sprache, die Nexus nicht hat (z. B. fr) → `en`. Discord `en` (dort der Standard) und `de` bleiben, wie sie sind.

LOCALE_OLD_DEFAULT = "de"


def locale_switches(guilds: list[discord.Guild], db_locales: dict[int, str]) -> list[tuple[discord.Guild, str]]:
    """(Server, neue Sprache), nach Servername sortiert."""
    switches = []
    for guild in guilds:
        if db_locales.get(guild.id) != LOCALE_OLD_DEFAULT or "COMMUNITY" not in guild.features:
            continue
        language = _discord_language(guild)
        if language in LOCALE_CANDIDATES:
            switches.append((guild, language))
        elif language is None:
            switches.append((guild, "en"))
    switches.sort(key=lambda item: item[0].name.lower())
    return switches


def _per_language(switches: list[tuple[discord.Guild, str]]) -> str:
    counts: dict[str, int] = {}
    for _guild, language in switches:
        counts[language] = counts.get(language, 0) + 1
    return ", ".join(f"{count} auf `{language}`" for language, count in sorted(counts.items(), key=lambda i: (-i[1], i[0])))


def format_locale_switches(switches: list[tuple[discord.Guild, str]]) -> str:
    if not switches:
        return (f"{NexusEmojis.CHECKMARK} Nichts umzustellen: Kein Community-Server mit einer anderen Discord-Sprache "
                f"als `de`/`en` hat in Nexus noch `{LOCALE_OLD_DEFAULT}`.")
    lines = [f"**{len(switches)} Server von `{LOCALE_OLD_DEFAULT}` umstellen:** {_per_language(switches)}"]
    shown = 0
    for guild, language in switches:
        line = f"- **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`): `{LOCALE_OLD_DEFAULT}` → `{language}`"
        if len("\n".join(lines)) + len(line) > REPORT_MAX_CHARS:
            break
        lines.append(line)
        shown += 1
    if shown < len(switches):
        lines.append(f"- … und {len(switches) - shown} weitere Server")
    return "\n".join(lines)


async def run_locale_switches(switches: list[tuple[discord.Guild, str]]) -> str:
    done, skipped = [], 0
    for guild, language in switches:
        if await db_settings.switch_locale(guild.id, LOCALE_OLD_DEFAULT, language):
            done.append((guild, language))
        else:
            skipped += 1
    log.info("Sprache umgestellt: %s", ", ".join(f"{guild.id}→{language}" for guild, language in done) or "nichts")
    text = f"{NexusEmojis.CHECKMARK} {len(done)} Server umgestellt" + (f" ({_per_language(done)})." if done else ".")
    if skipped:
        text += f" {skipped} übersprungen (Sprache inzwischen geändert)."
    return text


# ─── Eigene Inhalte (Meldungen rechtswidriger Inhalte, Nutzungsbedingungen §6) ────────────────
# Betrifft eigene Texte und Bilder für Streamplan-Events: die einzigen hochgeladenen Bilder, die Nexus speichert.
# Bilder werden hier bewusst nicht angezeigt — bei Missbrauchsdarstellungen wäre schon das Ansehen problematisch.

PREVIEW_LENGTH = 120


async def _owner_name(bot, guild: discord.Guild) -> str | None:
    """Benutzername des Server-Inhabers. Die Erwähnung allein löst Discord nur auf, wenn der eigene Client den
    Nutzer kennt (meist: gemeinsamer Server) — sonst stünde da nur „@unbekannter-Nutzer“."""
    owner = guild.get_member(guild.owner_id)
    if owner is None:
        try:
            owner = await bot.fetch_user(guild.owner_id)
        except discord.HTTPException:
            return None
    return owner.name


async def content_status(bot, guild_id: int) -> str:
    guild = bot.get_guild(guild_id)
    lines = [f"**Server:** {guild.name if guild else 'Nexus ist nicht (mehr) auf dem Server'} (`{guild_id}`)"]
    if guild:
        name = await _owner_name(bot, guild)
        lines.append(f"**Inhaber:** <@{guild.owner_id}>"
                     + (f" · {discord.utils.escape_markdown(name)}" if name else "") + f" (`{guild.owner_id}`)")

    block = await db_content_blocks.get_block(guild_id)
    if block:
        lines.append(f"**Gesperrt** seit {discord.utils.format_dt(block['blocked_at'].replace(tzinfo=UTC), 'f')}"
                     + (f" – {block['reason']}" if block["reason"] else ""))
    else:
        lines.append("**Nicht gesperrt**")

    custom = await db_stream_schedule.get_custom_meta(guild_id)
    if not custom:
        lines.append("Keine eigenen Streamplan-Texte oder -Bilder gespeichert.")
    for monitored_channel_id, row in custom.items():
        parts = ["eigenes Bild" if row["image_hash"] else None]
        if row["description"]:
            text = row["description"].replace("\n", " ")
            preview = text[:PREVIEW_LENGTH] + ("…" if len(text) > PREVIEW_LENGTH else "")
            parts.append(f"Text: „{discord.utils.escape_markdown(preview)}“")
        lines.append(f"- Streamer-Eintrag `{monitored_channel_id}`: " + (", ".join(p for p in parts if p) or "leer"))
    return "\n".join(lines)


async def run_content_action(bot, guild_id: int, action: str, reason: str | None) -> str:
    if action == "status":
        return await content_status(bot, guild_id)
    if action == "unblock":
        if not await db_content_blocks.unblock(guild_id):
            return error_msg("Der Server ist nicht gesperrt.")
        log.warning("Owner: Sperre für eigene Inhalte auf Guild %s aufgehoben.", guild_id)
        return f"{NexusEmojis.CHECKMARK} Sperre aufgehoben. Eigene Texte und Bilder sind wieder möglich."

    if action == "block":
        await db_content_blocks.block(guild_id, reason)
    removed = await stream_schedule.remove_custom_content(bot, guild_id)
    log.warning("Owner: eigene Inhalte auf Guild %s entfernt (%s Einträge)%s.",
                guild_id, removed, ", Server gesperrt" if action == "block" else "")
    text = f"{NexusEmojis.CHECKMARK} {removed} Eintrag/Einträge entfernt, die Events wurden mit Standardtext und -bild abgeglichen."
    if action == "block":
        text += " Der Server ist für eigene Texte und Bilder gesperrt."
    return text + "\nDenk daran, den Server-Inhaber über die Maßnahme und den Grund zu informieren."


# ─── Bereinigung: Daten von Usern, die einen Server verlassen haben ───────────────────────────────
# Bis Dezember 2026 löschte Nexus nur bei on_member_remove — das kommt nur für Mitglieder im Cache.
# Wer ohne Cache-Eintrag ging, dessen Verwarnungen, Level und Giveaway-Teilnahmen blieben (systems/member_data.py).

REPORT_MAX_CHARS = 1700   # Platz für die Rückfrage, Discord erlaubt 2000 Zeichen


@dataclass
class CleanupReport:
    found: dict[int, tuple[discord.Guild, list[member_data.Leftover]]] = field(default_factory=dict)
    failed: list[discord.Guild] = field(default_factory=list)


async def cleanup_preview(guilds: list[discord.Guild]) -> CleanupReport:
    report = CleanupReport()
    for guild in guilds:
        try:
            leftovers = await member_data.find_leftovers(guild)
        except (asyncio.TimeoutError, discord.HTTPException, discord.ClientException):
            log.warning("Bereinigung: Mitglieder von Guild %s nicht abrufbar — übersprungen.", guild.id, exc_info=True)
            report.failed.append(guild)
            continue
        if leftovers:
            report.found[guild.id] = (guild, leftovers)
    return report


def _guild_line(guild: discord.Guild, leftovers: list[member_data.Leftover]) -> str:
    warnings = sum(left.warnings for left in leftovers)
    levels = sum(left.levels for left in leftovers)
    entries = sum(left.giveaway_entries for left in leftovers)
    return (f"- **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`): {len(leftovers)} User · "
            f"{warnings} Verwarnungen · {levels} Level-Stände · {entries} Giveaway-Teilnahmen")


def format_cleanup_report(report: CleanupReport) -> str:
    if not report.found and not report.failed:
        return f"{NexusEmojis.CHECKMARK} Nichts zu bereinigen: Alle gespeicherten Daten gehören zu aktuellen Mitgliedern."
    total_users = sum(len(leftovers) for _, leftovers in report.found.values())
    lines = [f"**{total_users} User auf {len(report.found)} Server(n)** sind nicht mehr Mitglied, ihre Daten sind noch da:"]
    shown = 0
    for guild, leftovers in sorted(report.found.values(), key=lambda item: -len(item[1])):
        line = _guild_line(guild, leftovers)
        if len("\n".join(lines)) + len(line) > REPORT_MAX_CHARS:
            break
        lines.append(line)
        shown += 1
    if shown < len(report.found):
        lines.append(f"- … und {len(report.found) - shown} weitere Server")
    if report.failed:
        lines.append(f"{NexusEmojis.WARNING} {len(report.failed)} Server übersprungen (Mitglieder nicht abrufbar): "
                     + ", ".join(f"`{g.id}`" for g in report.failed[:10]) + (" …" if len(report.failed) > 10 else ""))
    return "\n".join(lines)


async def run_cleanup(report: CleanupReport) -> str:
    deleted = failed = 0
    for guild, leftovers in report.found.values():
        try:
            deleted += await member_data.delete_leftovers(guild, {left.user_id for left in leftovers})
        except (asyncio.TimeoutError, discord.HTTPException, discord.ClientException):
            log.warning("Bereinigung: Guild %s beim Löschen nicht abrufbar — übersprungen.", guild.id, exc_info=True)
            failed += 1
    text = f"{NexusEmojis.CHECKMARK} Daten von {deleted} User(n) gelöscht."
    if failed:
        text += f" {NexusEmojis.WARNING} {failed} Server übersprungen (Mitglieder nicht abrufbar) — einfach später erneut ausführen."
    return text


# ─── Eigene Befehlsrechte (Servereinstellungen → Integrationen → Nexus) ───────────────────────────
# Vor dem Umbenennen von Befehlen nachsehen, wen es trifft: eigene Rechte hängen an der Befehls-ID und gelten
# für einen neuen Namen (z. B. /add_xp → /xp add) nicht mehr. Lesen geht mit dem Bot-Token (eine Anfrage je
# Server); Discord liefert nur Befehle, für die auf dem Server etwas geändert wurde.

WHOLE_BOT = "(ganzer Bot)"   # Rechte für alle Befehle zusammen: Discord nutzt dafür die ID der Anwendung
_TARGET_TYPES = {1: ("Rolle", "Rollen"), 2: ("Nutzer", "Nutzer"), 3: ("Kanal", "Kanäle")}


@dataclass
class PermissionsReport:
    scanned: int = 0
    # Befehlsname → [(Server, Zahl der Einträge je Art: Rolle/Nutzer/Kanal)]
    commands: dict[str, list[tuple[discord.Guild, dict[int, int]]]] = field(default_factory=dict)
    failed: list[discord.Guild] = field(default_factory=list)

    @property
    def guild_count(self) -> int:
        return len({guild.id for entries in self.commands.values() for guild, _ in entries})


async def _command_names(bot) -> dict[int, str]:
    names = {bot.application_id: WHOLE_BOT}
    for command in await bot.tree.fetch_commands():
        names[command.id] = command.name
    for command in await bot.tree.fetch_commands(guild=discord.Object(SUPPORT_GUILD_ID)):
        names[command.id] = command.name   # /owner gibt es nur im Support-Server
    return names


async def scan_command_permissions(bot, guilds: list[discord.Guild]) -> PermissionsReport:
    names = await _command_names(bot)
    report = PermissionsReport()
    for guild in guilds:
        try:
            entries = await bot.http.get_guild_application_command_permissions(bot.application_id, guild.id)
        except discord.HTTPException:
            log.warning("Befehlsrechte von Guild %s nicht abrufbar — übersprungen.", guild.id, exc_info=True)
            report.failed.append(guild)
            continue
        report.scanned += 1
        for entry in entries:
            command_id = int(entry["id"])
            name = names.get(command_id, f"(unbekannt: {command_id})")
            counts: dict[int, int] = {}
            for permission in entry["permissions"]:
                counts[permission["type"]] = counts.get(permission["type"], 0) + 1
            report.commands.setdefault(name, []).append((guild, counts))
    return report


def _failed_line(report: PermissionsReport) -> str | None:
    if not report.failed:
        return None
    return (f"{NexusEmojis.WARNING} {len(report.failed)} Server übersprungen (nicht abrufbar): "
            + ", ".join(f"`{g.id}`" for g in report.failed[:10]) + (" …" if len(report.failed) > 10 else ""))


def _command_label(name: str) -> str:
    return name if name.startswith("(") else f"`/{name}`"


def format_permissions_report(report: PermissionsReport) -> str:
    if not report.commands:
        lines = [f"{NexusEmojis.CHECKMARK} Auf keinem der {report.scanned} Server sind eigene Befehlsrechte gesetzt."]
    else:
        lines = [f"**Eigene Befehlsrechte auf {report.guild_count} von {report.scanned} Servern:**"]
        for name, entries in sorted(report.commands.items(), key=lambda item: (-len(item[1]), item[0])):
            line = f"- {_command_label(name)}: {len(entries)} Server"
            if len("\n".join(lines)) + len(line) > REPORT_MAX_CHARS:
                lines.append("- … weitere Befehle")
                break
            lines.append(line)
        lines.append("Details zu einem Befehl: `/owner command-permissions command:<name>`")
    if failed := _failed_line(report):
        lines.append(failed)
    return "\n".join(lines)


def _counts_text(counts: dict[int, int]) -> str:
    parts = []
    for kind, (one, many) in _TARGET_TYPES.items():
        if count := counts.get(kind):
            parts.append(f"{count} {one if count == 1 else many}")
    return ", ".join(parts) or "keine Einträge"


def format_command_servers(report: PermissionsReport, name: str) -> str:
    entries = report.commands.get(name, [])
    if not entries:
        lines = [f"{NexusEmojis.CHECKMARK} Für `/{name}` sind auf keinem der {report.scanned} Server eigene Rechte gesetzt."]
    else:
        lines = [f"**`/{name}`: eigene Rechte auf {len(entries)} von {report.scanned} Servern**"]
        shown = 0
        for guild, counts in sorted(entries, key=lambda item: item[0].name.lower()):
            line = f"- **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`): {_counts_text(counts)}"
            if len("\n".join(lines)) + len(line) > REPORT_MAX_CHARS:
                break
            lines.append(line)
            shown += 1
        if shown < len(entries):
            lines.append(f"- … und {len(entries) - shown} weitere Server")
    if failed := _failed_line(report):
        lines.append(failed)
    return "\n".join(lines)


async def setup(bot):
    await bot.add_cog(OwnerTools(bot))