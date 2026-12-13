import asyncio
import logging
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands, tasks
from database import db_settings, db_stream_alerts, db_limits, db_youtube_uploads
from systems.premium import is_premium
from cogs.utils import get_lang, module_required
from emojis import NexusEmojis
from systems.platform_registry import PLATFORM_HANDLERS
from config import DASHBOARD_URL, NEXUS_FOOTER
from systems.ui import NexusView, NexusModal, error_msg, send_ephemeral, with_emoji
from systems.alert_dispatch import ALERT_CHANNEL_PERMS, finish_ended_streams
from systems.hierarchy import can_manage_events, can_set_ping_role, format_issue, missing_perms, perm_label
from systems import stream_alert_service as alert_service
from systems import schedule_images, stream_schedule
from systems.premium_ui import send_upsell

log = logging.getLogger(__name__)

PLATFORM_DISPLAY = {
    "twitch":  {"emoji": NexusEmojis.Integrations.TWITCH, "label": "Twitch"},
    "youtube": {"emoji": NexusEmojis.Integrations.YOUTUBE, "label": "YouTube"},
    "kick":    {"emoji": NexusEmojis.Integrations.KICK, "label": "Kick"},
}

PLATFORM_PLACEHOLDER_FALLBACKS = {
    "twitch":  "z.B. Username oder https://twitch.tv/Username",
    "youtube": "z.B. Username oder https://youtube.com/@Username",
    "kick":    "z.B. Username oder https://kick.com/Username",
}


# Abbruchgründe aus systems/stream_alert_service → (Übersetzungsschlüssel, englischer Fallback)
ALERT_ERRORS = {
    "limit": ("alert_limit_reached", "Limit of {limit} monitored channels reached."),
    "user_not_found": ("alert_user_not_found", "User `{login}` was not found."),
    "subscription_failed": ("alert_subscription_failed", "Subscription could not be created. Please try again later."),
    "already_monitored": ("alert_already_added", "`{login}` is already being monitored on this server."),
    "not_monitored": ("alert_not_monitored", "`{login}` is not being monitored on this server."),
}


def alert_error_text(lang: dict, error: alert_service.AlertError, login: str) -> str:
    key, fallback = ALERT_ERRORS[error.reason]
    return error_msg(lang.get(key, fallback).format(login=login, **error.params))


def channel_warning(lang: dict, channel: discord.abc.GuildChannel | None) -> str:
    """Zusatzzeile für die Bestätigung, wenn Nexus im Alert-Kanal nicht posten kann."""
    if channel is None:
        return ""
    miss = missing_perms(channel, *ALERT_CHANNEL_PERMS)
    if not miss:
        return ""
    return "\n" + with_emoji(NexusEmojis.WARNING, lang.get(
        "alert_channel_missing_perms",
        "Heads up: I'm missing permissions in {channel} ({perms}). Until that's fixed, no alerts will show up there.",
    ).format(channel=channel.mention, perms=", ".join(f"`{perm_label(p)}`" for p in miss)))


# ─── /stream_schedule ────────────────────────────────────────────────────────

# Fehlerzustände aus dem letzten Abgleich → (Übersetzungsschlüssel, englischer Fallback)
SCHEDULE_ERRORS = {
    stream_schedule.ERR_PERMISSION: ("sched_err_missing_permission", "I'm missing the **Create Events** permission."),
    stream_schedule.ERR_NO_SCHEDULE: ("sched_err_no_schedule", "There is no stream schedule on Twitch."),
    stream_schedule.ERR_TWITCH: ("sched_err_twitch_error", "Twitch couldn't be reached — retrying within the hour."),
    stream_schedule.ERR_DISCORD: ("sched_err_discord_error", "Discord didn't accept every event — retrying within the hour."),
}


# Bildquelle → (Übersetzungsschlüssel, englischer Fallback)
SCHEDULE_IMAGES = {
    stream_schedule.IMAGE_BANNER: ("sched_image_banner", "Game banner"),
    stream_schedule.IMAGE_OFFLINE: ("sched_image_offline", "Offline image"),
    stream_schedule.IMAGE_NONE: ("sched_image_none", "No image"),
    stream_schedule.IMAGE_CUSTOM: ("sched_image_custom", "Own image"),
}


def _image_label(source: str, lang: dict) -> str:
    key, fallback = SCHEDULE_IMAGES[source]
    return lang.get(key, fallback)


def _schedule_status(entry: stream_schedule.ScheduleEntry, lang: dict, premium: bool) -> str:
    if not entry.enabled:
        return f"{NexusEmojis.OFF} {lang.get('sched_off', 'Off')}"
    if not entry.active:
        return lang.get("alert_inactive_premium", "⏸️ Inactive (Premium limit)")
    text = f"{NexusEmojis.ON} {lang.get('sched_on', 'On')} · " + lang.get(
        "sched_events", "Upcoming events: {count}").format(count=entry.events)
    text += " · " + lang.get("sched_image_line", "Image: {source}").format(
        source=_image_label(stream_schedule.effective_image_source(entry, premium), lang))
    if premium and entry.custom_text:
        text += " · " + lang.get("sched_text_custom", "Own text")
    if entry.error in SCHEDULE_ERRORS:
        key, fallback = SCHEDULE_ERRORS[entry.error]
        text += "\n> " + with_emoji(NexusEmojis.WARNING, lang.get(key, fallback))
    return text


async def _deny_events(interaction: discord.Interaction, lang: dict) -> bool:
    """Streamplan ändern: Nexus legt Server-Events mit Text und Bild an — wie in Discord nur mit „Events erstellen“
    (systems/hierarchy.can_manage_events). Sonst Hinweis und True."""
    if check := can_manage_events(interaction.user):
        return False
    await send_ephemeral(interaction, format_issue(check, lang))
    return True


async def schedule_panel(
    bot, guild: discord.Guild, lang: dict, *, back: bool = False,
) -> tuple[discord.Embed, "NexusView | None"]:
    """Übersicht von /stream schedule — ohne Twitch-Alert nur ein Hinweis, ohne Auswahl.
    back: aus /stream alerts geöffnet — dann gibt es immer eine View mit „Zurück“ zur Übersicht."""
    overview = await stream_schedule.get_overview(guild)
    description = lang.get(
        "sched_desc",
        "Dates from the Twitch schedule show up as server events — for the next **{days} days**. "
        "I check every hour and update or remove events when the schedule changes.",
    ).format(days=overview.days)
    if not overview.premium and overview.premium_limit > overview.limit:
        description += "\n" + lang.get(
            "sched_premium_hint", "With Premium: up to {max} streamers.",
        ).format(max=overview.premium_limit)
    if not overview.can_create_events:
        description += "\n\n" + with_emoji(NexusEmojis.WARNING, lang.get(
            "sched_missing_permission",
            "I'm missing the **Create Events** permission — until it's granted, I can't create any events.",
        ))
    embed = discord.Embed(
        title=lang.get("sched_title", "📅 Stream schedule as events"),
        description=description,
        color=await db_settings.get_color(guild.id),
    )
    embed.set_footer(text=NEXUS_FOOTER)
    if not overview.entries:
        embed.add_field(name="\u200b", value=lang.get(
            "sched_no_twitch", "No Twitch channel is being monitored yet. Add one first with `/stream alerts`.",
        ), inline=False)
        if back:
            view = NexusView(lang)
            view.add_item(BackToAlertsButton(bot, lang, row=0))
            return embed, view
        return embed, None

    used = sum(e.enabled for e in overview.entries)
    display = PLATFORM_DISPLAY["twitch"]
    embed.add_field(
        name=f"{display['emoji']} {display['label']} · {min(used, overview.limit)}/{overview.limit}",
        value="\n".join(f"> **{e.streamer_name}** — {_schedule_status(e, lang, overview.premium)}" for e in overview.entries),
        inline=False,
    )
    return embed, StreamScheduleView(bot, lang, overview.entries, premium=overview.premium, back=back)


class StreamScheduleView(NexusView):
    """Auswahl 1: einen Twitch-Kanal ein- oder ausschalten. Auswahl 2: Bildquelle eines eingeschalteten Kanals.
    Button „Text & Bild“: eigene Beschreibung und eigenes Bild (Premium). Danach zeigt sich die Übersicht neu."""

    def __init__(self, bot, lang: dict, entries: list[stream_schedule.ScheduleEntry], *, premium: bool, back: bool = False):
        super().__init__(lang, timeout=300)
        self.bot = bot
        self.premium = premium
        self.with_back = back
        if back:
            self.add_item(BackToAlertsButton(bot, lang, row=3))
        self.entries = {e.monitored_channel_id: e for e in entries}
        self.select_streamer.placeholder = lang.get("sched_select_placeholder", "Turn a streamer on or off…")
        self.select_streamer.options = [
            discord.SelectOption(
                label=e.streamer_name[:100], value=str(e.monitored_channel_id),
                description=lang.get("sched_opt_disable", "Turn off") if e.enabled else lang.get("sched_opt_enable", "Turn on"),
                emoji=NexusEmojis.ON if e.enabled else NexusEmojis.OFF,
            )
            for e in entries
        ][:25]
        # Pro eingeschaltetem Kanal die jeweils anderen Quellen, z. B. „Rusirda → Offline-Bild“
        self.select_image.placeholder = lang.get("sched_image_placeholder", "Change image…")
        self.select_image.options = [
            discord.SelectOption(
                label=f"{e.streamer_name} → {_image_label(source, lang)}"[:100], value=f"{e.monitored_channel_id}:{source}",
            )
            for e in entries if e.enabled
            for source in stream_schedule.IMAGE_SOURCES if source != stream_schedule.effective_image_source(e, premium)
            and (source != stream_schedule.IMAGE_CUSTOM or (premium and e.custom_image_hash))   # nur mit Premium und Bild
        ][:25]
        if not self.select_image.options:
            self.remove_item(self.select_image)
        self.enabled_entries = [e for e in entries if e.enabled]
        self.custom_button.label = lang.get("sched_custom_button", "Text & image")
        if not self.enabled_entries:
            self.remove_item(self.custom_button)

    @discord.ui.select(row=0)
    async def select_streamer(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        if await _deny_events(interaction, self.lang):
            return
        entry = self.entries[int(select.values[0])]
        try:
            await stream_schedule.set_enabled(self.bot, interaction.guild_id, entry.monitored_channel_id, not entry.enabled)
        except stream_schedule.ScheduleError as e:
            if e.reason == "limit" and e.params["max"] > e.params["limit"]:   # mit Premium mehr möglich
                await send_upsell(interaction, self.lang, "stream_schedule_limit", limit=e.params["limit"], max=e.params["max"])
            elif e.reason == "limit":
                await interaction.followup.send(error_msg(self.lang.get(
                    "sched_limit_reached", "Limit of {limit} streamers reached. Turn another one off first.",
                ).format(limit=e.params["limit"])), ephemeral=True)
            # not_monitored: Alert inzwischen entfernt — die neue Übersicht zeigt es
        embed, view = await schedule_panel(self.bot, interaction.guild, self.lang, back=self.with_back)
        await self.show(interaction, view or NexusView(self.lang), embed=embed)

    @discord.ui.select(row=1)
    async def select_image(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        if await _deny_events(interaction, self.lang):
            return
        monitored_channel_id, source = select.values[0].split(":", 1)
        try:
            await stream_schedule.set_image_source(self.bot, interaction.guild_id, int(monitored_channel_id), source)
        except stream_schedule.ScheduleError:
            pass   # inzwischen ausgeschaltet — die neue Übersicht zeigt es
        embed, view = await schedule_panel(self.bot, interaction.guild, self.lang, back=self.with_back)
        await self.show(interaction, view or NexusView(self.lang), embed=embed)

    @discord.ui.button(row=2, style=discord.ButtonStyle.secondary, emoji="✏️")
    async def custom_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await is_premium(interaction.guild_id):
            await send_upsell(interaction, self.lang, "stream_schedule_custom")
            return
        if len(self.enabled_entries) == 1:
            await interaction.response.send_modal(ScheduleCustomModal(self, self.enabled_entries[0]))
            return
        await self.show(interaction, ScheduleCustomPickView(self))   # Übersicht bleibt stehen, nur die Auswahl wechselt

    async def refresh(self, interaction: discord.Interaction) -> None:
        """Übersicht in derselben Nachricht neu aufbauen (nach Formular oder Auswahl)."""
        embed, view = await schedule_panel(self.bot, interaction.guild, self.lang, back=self.with_back)
        await self.show(interaction, view or NexusView(self.lang), embed=embed)


class ScheduleCustomPickView(NexusView):
    """Mehrere eingeschaltete Streamer: erst auswählen, für wen Text und Bild gelten."""

    def __init__(self, panel: StreamScheduleView):
        super().__init__(panel.lang, timeout=300)
        self.bot = panel.bot
        self.panel = panel
        self.with_back = panel.with_back
        self.select_entry.placeholder = panel.lang.get("sched_custom_pick", "Text & image for which streamer?")
        self.select_entry.options = [
            discord.SelectOption(label=e.streamer_name[:100], value=str(e.monitored_channel_id))
            for e in panel.enabled_entries
        ][:25]
        self.back.label = panel.lang.get("sched_custom_back", "Back")

    @discord.ui.select(row=0)
    async def select_entry(self, interaction: discord.Interaction, select: discord.ui.Select):
        entry = next(e for e in self.panel.enabled_entries if str(e.monitored_channel_id) == select.values[0])
        await interaction.response.send_modal(ScheduleCustomModal(self, entry))

    @discord.ui.button(row=1, style=discord.ButtonStyle.secondary)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.refresh(interaction)

    async def refresh(self, interaction: discord.Interaction) -> None:
        embed, view = await schedule_panel(self.bot, interaction.guild, self.lang, back=self.with_back)
        await self.show(interaction, view or NexusView(self.lang), embed=embed)


# Gründe aus schedule_images.ImageRejected → (Übersetzungsschlüssel, englischer Fallback)
SCHEDULE_IMAGE_PROBLEMS = {
    "too_large": ("sched_custom_err_too_large", "The image is too large — at most {mb} MB."),
    "too_many_pixels": ("sched_custom_err_too_many_pixels", "The image has too many pixels."),
    "not_an_image": ("sched_custom_err_not_an_image", "That's not a supported image — please use PNG, JPG or WebP."),
}


class ScheduleCustomModal(NexusModal):
    """Eigene Beschreibung und eigenes Bild für einen Streamer (Premium). Danach einmal abgleichen und die
    Übersicht neu zeigen; Fehler kommen als eigene, nur sichtbare Nachricht."""

    def __init__(self, origin: "StreamScheduleView | ScheduleCustomPickView", entry: stream_schedule.ScheduleEntry):
        lang = origin.lang
        super().__init__(lang, title=lang.get("sched_custom_title", "Text & image: {streamer}").format(
            streamer=entry.streamer_name))
        self.origin, self.entry = origin, entry
        self.bot = origin.bot
        placeholders = " ".join(f"{{{p}}}" for p in stream_schedule.TEXT_PLACEHOLDERS)

        self.text_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=stream_schedule.MAX_TEXT_LENGTH,
            default=entry.custom_text or "",
            placeholder=lang.get("sched_custom_text_placeholder", "Live now: {title}")[:100],
        )
        self.add_item(discord.ui.Label(
            text=lang.get("sched_custom_text_label", "Description"),
            description=lang.get("sched_custom_text_hint", "Placeholders: {placeholders} · empty = default text")
            .format(placeholders=placeholders)[:100],
            component=self.text_input,
        ))

        self.image_upload = discord.ui.FileUpload(required=False, max_values=1)
        self.add_item(discord.ui.Label(
            text=lang.get("sched_custom_image_label", "Image (cropped to 800×320)"),
            description=lang.get("sched_custom_image_hint", "PNG, JPG or WebP, max. {mb} MB · empty = keep current")
            .format(mb=schedule_images.MAX_UPLOAD_BYTES // (1024 * 1024))[:100],
            component=self.image_upload,
        ))

        self.remove_image = None
        if entry.custom_image_hash:
            self.remove_image = discord.ui.Checkbox()
            self.add_item(discord.ui.Label(
                text=lang.get("sched_custom_remove_label", "Remove own image"),
                description=lang.get("sched_custom_remove_hint", "The game banner is used again.")[:100],
                component=self.remove_image,
            ))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if await _deny_events(interaction, self.lang):
            return
        guild_id, mc_id = interaction.guild_id, self.entry.monitored_channel_id
        problems: list[str] = []
        premium_lost = changed = False
        try:
            text = self.text_input.value.strip() or None
            if text != self.entry.custom_text:
                await stream_schedule.set_custom_text(self.bot, guild_id, mc_id, text, sync=False)
                changed = True
            upload = self.image_upload.values[0] if self.image_upload.values else None
            if upload is not None:
                problem = await self._store_image(guild_id, mc_id, upload)
                if problem:
                    problems.append(problem)
                else:
                    changed = True
            elif self.remove_image is not None and self.remove_image.value:
                await stream_schedule.set_custom_image(self.bot, guild_id, mc_id, None, sync=False)
                changed = True
        except stream_schedule.ScheduleError as e:
            if e.reason == "premium":   # Premium inzwischen abgelaufen
                premium_lost = True
            elif e.reason == "blocked":
                problems.append(self.lang.get(
                    "sched_custom_blocked",
                    "Custom texts and images are blocked for this server because of a rule violation.",
                ))
            elif e.reason == "text_too_long":
                problems.append(self.lang.get("sched_custom_err_text_too_long", "The text is too long — at most {max} characters.")
                                .format(max=e.params["max"]))
            # not_enabled: inzwischen ausgeschaltet — die neue Übersicht zeigt es
        if changed:
            await stream_schedule.sync_guild(self.bot, guild_id)
        await self.origin.refresh(interaction)
        if premium_lost:
            await send_upsell(interaction, self.lang, "stream_schedule_custom")
        for problem in problems:
            await interaction.followup.send(error_msg(problem), ephemeral=True)

    async def _store_image(self, guild_id: int, mc_id: int, upload: discord.Attachment) -> str | None:
        """Bild laden und speichern. Gibt den Fehlertext zurück, wenn es abgelehnt wurde."""
        mb = schedule_images.MAX_UPLOAD_BYTES // (1024 * 1024)
        if upload.size > schedule_images.MAX_UPLOAD_BYTES:   # gar nicht erst herunterladen
            key, fallback = SCHEDULE_IMAGE_PROBLEMS["too_large"]
            return self.lang.get(key, fallback).format(mb=mb)
        try:
            data = await upload.read()
        except discord.HTTPException:
            return self.lang.get("sched_custom_err_download", "I couldn't load the image — please try again.")
        try:
            await stream_schedule.set_custom_image(self.bot, guild_id, mc_id, data, sync=False)
        except stream_schedule.ScheduleError as e:
            if e.reason != "image_rejected":
                raise
            key, fallback = SCHEDULE_IMAGE_PROBLEMS.get(e.params["problem"], SCHEDULE_IMAGE_PROBLEMS["not_an_image"])
            return self.lang.get(key, fallback).format(mb=mb)
        return None


# ─── /stream alerts ──────────────────────────────────────────────────────────
# Eine Übersicht statt einzelner Befehle: Streamer bearbeiten (Kanal, Nachricht, entfernen), hinzufügen,
# Ping-Rolle festlegen und zum Stream-Plan wechseln — alles in derselben, nur für dich sichtbaren Nachricht.

PLATFORMS = tuple(PLATFORM_DISPLAY)   # Reihenfolge in Übersicht und Buttons
ALERT_CHANNEL_TYPES = [discord.ChannelType.text, discord.ChannelType.news]
PING_SCOPES = ("all", *PLATFORMS)


@dataclass
class AlertsState:
    subs: dict[str, list[dict]]   # Plattform → Abos, älteste zuerst; "active": im Limit (wie beim Versand)
    limits: dict[str, int]
    premium_limits: dict[str, int]
    ping_roles: dict[str, int]    # "all" oder Plattform → Rollen-ID (nur gesetzte)


async def load_alerts_state(guild_id: int) -> AlertsState:
    premium = await is_premium(guild_id)
    subs: dict[str, list[dict]] = {p: [] for p in PLATFORMS}
    for s in await db_stream_alerts.get_subscriptions_for_guild(guild_id):
        if s["platform"] in subs:
            subs[s["platform"]].append(s)
    limits, premium_limits = {}, {}
    for platform, entries in subs.items():
        limits[platform] = await db_limits.get_limit(guild_id, f"stream_alerts_{platform}", premium)
        premium_limits[platform] = await db_limits.get_limit(guild_id, f"stream_alerts_{platform}", True)
        entries.sort(key=lambda s: (s["created_at"], s["id"]))
        for i, s in enumerate(entries):
            s["active"] = i < limits[platform]
    return AlertsState(subs, limits, premium_limits, await db_stream_alerts.get_ping_roles(guild_id))


def _scope_label(scope: str, lang: dict) -> str:
    if scope == "all":
        return lang.get("alert_role_all_platforms", "all platforms")
    return PLATFORM_DISPLAY[scope]["label"]


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def _ping_roles_text(ping_roles: dict[str, int], lang: dict) -> str:
    lines = [f"<@&{ping_roles[scope]}> — {_scope_label(scope, lang)}" for scope in PING_SCOPES if ping_roles.get(scope)]
    return "\n".join(lines) or lang.get("alerts_ping_none", "No role — alerts are posted without a ping.")


def _status_text(sub: dict, lang: dict) -> str:
    if not sub["active"]:
        return lang.get("alert_inactive_premium", "⏸️ Inactive (Premium limit)")
    return lang.get("alert_live", "🔴 Live") if sub["live"] else lang.get("alert_offline", "⚫ Offline")


def alerts_embed(state: AlertsState, lang: dict, color: int) -> discord.Embed:
    description = lang.get(
        "alerts_desc",
        "Add streamers, edit them or set the ping role. Links between channels and everything else are in the dashboard.",
    )
    if any(state.premium_limits[p] > state.limits[p] for p in PLATFORMS):   # ohne Premium: was mehr ginge
        description += "\n" + lang.get(
            "alerts_premium_hint",
            "With Premium: up to {twitch} Twitch, {youtube} YouTube and {kick} Kick channels, plus a ping role per platform.",
        ).format(**state.premium_limits)
    embed = discord.Embed(
        title=lang.get("alerts_title", "{broadcast} Stream Alerts").format(broadcast=NexusEmojis.Modules.BROADCAST),
        description=description,
        color=color,
    )
    for platform in PLATFORMS:
        entries = state.subs[platform]
        display = PLATFORM_DISPLAY[platform]
        value = "\n".join(
            f"> **{discord.utils.escape_markdown(s['streamer_name'])}** — {_status_text(s, lang)} — <#{s['channel_id']}>"
            for s in entries
        ) or lang.get("alerts_platform_empty", "*No one yet*")
        embed.add_field(
            name=f"{display['emoji']} {display['label']} · {len(entries)}/{state.limits[platform]}",
            value=value[:1024],
            inline=False,
        )
    embed.add_field(name=f"🔔 {lang.get('alerts_ping_field', 'Ping role')}",
                    value=_ping_roles_text(state.ping_roles, lang), inline=False)
    embed.set_footer(text=NEXUS_FOOTER)
    return embed


async def alerts_panel(bot, guild: discord.Guild, lang: dict) -> tuple[discord.Embed, "StreamAlertsView"]:
    state = await load_alerts_state(guild.id)
    return alerts_embed(state, lang, await db_settings.get_color(guild.id)), StreamAlertsView(bot, guild, lang, state)


async def back_to_alerts(origin: NexusView, interaction: discord.Interaction, bot, *, content: str | None = None):
    """Übersicht in derselben Nachricht zeigen (nach Bearbeiten, Entfernen, Zurück). Gibt die neue View zurück."""
    embed, view = await alerts_panel(bot, interaction.guild, origin.lang)
    await origin.show(interaction, view, embed=embed, content=content)
    return view


async def _current_sub(guild_id: int, monitored_channel_id: int) -> dict | None:
    """Abo frisch aus der DB — es kann inzwischen im Dashboard geändert oder entfernt worden sein."""
    return next((s for s in await db_stream_alerts.get_subscriptions_for_guild(guild_id)
                 if s["monitored_channel_id"] == monitored_channel_id), None)


async def _gone(origin: NexusView, interaction: discord.Interaction, bot) -> None:
    """Streamer wurde inzwischen entfernt: zurück zur Übersicht, mit Hinweis."""
    await back_to_alerts(origin, interaction, bot)
    await interaction.followup.send(error_msg(origin.lang.get(
        "alerts_gone", "This streamer is no longer being monitored.")), ephemeral=True)


class BackToAlertsButton(discord.ui.Button):
    """„Zurück“ zur Übersicht von /stream alerts — auch aus dem Stream-Plan."""

    def __init__(self, bot, lang: dict, *, row: int):
        super().__init__(style=discord.ButtonStyle.secondary, row=row, label=lang.get("alerts_back", "Back"))
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await back_to_alerts(self.view, interaction, self.bot)


class StreamAlertsView(NexusView):
    """Übersicht: Auswahl „Streamer bearbeiten“, je Plattform ein „Hinzufügen“-Button, Ping-Rolle, Stream-Plan, Dashboard."""

    def __init__(self, bot, guild: discord.Guild, lang: dict, state: AlertsState):
        super().__init__(lang, timeout=300)
        self.bot, self.guild, self.state = bot, guild, state
        self._build()

    def _build(self) -> None:
        lang, state = self.lang, self.state
        options = []
        for platform in PLATFORMS:
            for s in state.subs[platform]:
                channel = self.guild.get_channel(s["channel_id"])
                where = f"#{channel.name}" if channel else lang.get("alerts_channel_deleted", "channel deleted")
                options.append(discord.SelectOption(
                    label=s["streamer_name"][:100], value=str(s["monitored_channel_id"]),
                    description=f"{PLATFORM_DISPLAY[platform]['label']} · {where}"[:100],
                    emoji=PLATFORM_DISPLAY[platform]["emoji"],
                ))
        if options:
            select = discord.ui.Select(row=0, options=options[:25],
                                       placeholder=lang.get("alerts_edit_placeholder", "Edit a streamer…"))
            select.callback = self._streamer_chosen
            self.add_item(select)

        for platform in PLATFORMS:
            if platform not in PLATFORM_HANDLERS:
                continue
            button = discord.ui.Button(
                row=1, style=discord.ButtonStyle.secondary, emoji=PLATFORM_DISPLAY[platform]["emoji"],
                label=lang.get("alerts_add_button", "Add {platform}").format(platform=PLATFORM_DISPLAY[platform]["label"]),
            )
            button.callback = self._add_callback(platform)
            self.add_item(button)

        ping = discord.ui.Button(row=2, style=discord.ButtonStyle.secondary, emoji="🔔",
                                 label=lang.get("alerts_ping_button", "Ping role"))
        ping.callback = self._open_ping
        self.add_item(ping)
        schedule = discord.ui.Button(row=2, style=discord.ButtonStyle.secondary, emoji="📅",
                                     label=lang.get("alerts_schedule_button", "Stream schedule"))
        schedule.callback = self._open_schedule
        self.add_item(schedule)
        self.add_item(discord.ui.Button(
            row=2, style=discord.ButtonStyle.link, url=f"{DASHBOARD_URL}/server/{self.guild.id}/stream-alerts/",
            label=lang.get("alerts_open_dashboard", "Open dashboard"),
        ))

    async def _streamer_chosen(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        sub = await _current_sub(self.guild.id, int(interaction.data["values"][0]))
        if sub is None:
            await _gone(self, interaction, self.bot)
            return
        await show_detail(self, interaction, sub)

    def _add_callback(self, platform: str):
        async def callback(interaction: discord.Interaction) -> None:
            await self._add(interaction, platform)
        return callback

    async def _add(self, interaction: discord.Interaction, platform: str) -> None:
        # Limit schon vor dem Formular prüfen — sonst tippt man den Namen umsonst (add_alert prüft trotzdem noch einmal)
        limit = await db_limits.get_limit(self.guild.id, f"stream_alerts_{platform}", await is_premium(self.guild.id))
        if await db_stream_alerts.count_subscriptions_for_guild(self.guild.id, platform) >= limit:
            await send_limit_error(interaction, self.lang, platform, limit)
            return
        await interaction.response.send_modal(AddAlertModal(self, platform))

    async def _open_ping(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await show_ping_roles(self, interaction, "all")

    async def _open_schedule(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        embed, view = await schedule_panel(self.bot, interaction.guild, self.lang, back=True)
        await self.show(interaction, view, embed=embed, content=None)


async def send_limit_error(interaction: discord.Interaction, lang: dict, platform: str, limit: int) -> None:
    """Limit erreicht: mit Premium mehr möglich → Premium-Hinweis, sonst Fehlermeldung."""
    if not await is_premium(interaction.guild_id):
        premium_max = await db_limits.get_limit(interaction.guild_id, f"stream_alerts_{platform}", True)
        if premium_max > limit:
            await send_upsell(interaction, lang, "alert_limit", limit=limit, max=premium_max,
                              platform=PLATFORM_DISPLAY[platform]["label"])
            return
    await send_ephemeral(interaction, error_msg(lang.get(
        "alert_limit_reached", "Limit of {limit} monitored channels reached.").format(limit=limit)))


class AddAlertModal(NexusModal):
    """Streamer hinzufügen: Name oder Link, Alert-Kanal, eigene Nachricht. Danach zeigt sich die Übersicht neu."""

    def __init__(self, panel: StreamAlertsView, platform: str):
        lang = panel.lang
        label = PLATFORM_DISPLAY[platform]["label"]
        super().__init__(lang, title=lang.get("alert_add_modal_title", "Add {platform} Channel").format(platform=label))
        self.panel, self.platform = panel, platform

        self.streamer_input = discord.ui.TextInput(
            required=True, max_length=200,
            placeholder=lang.get(f"alert_add_modal_streamer_{platform}_placeholder",
                                 PLATFORM_PLACEHOLDER_FALLBACKS.get(platform, "Username"))[:100],
        )
        self.add_item(discord.ui.Label(text=lang.get("alert_add_modal_streamer_label", "Username or Link"),
                                       component=self.streamer_input))

        # Vorschlag: der Kanal, in den auf diesem Server zuletzt ein Alert eingerichtet wurde
        recent = max((s for entries in panel.state.subs.values() for s in entries),
                     key=lambda s: (s["created_at"], s["id"]), default=None)
        defaults = []
        if recent and panel.guild.get_channel(recent["channel_id"]):
            defaults = [discord.SelectDefaultValue(id=recent["channel_id"], type=discord.SelectDefaultValueType.channel)]
        self.channel_select = discord.ui.ChannelSelect(
            channel_types=ALERT_CHANNEL_TYPES, required=True, min_values=1, max_values=1, default_values=defaults,
            placeholder=lang.get("alerts_add_channel_placeholder", "Select a channel…"),
        )
        self.add_item(discord.ui.Label(text=lang.get("alerts_add_channel_label", "Post alerts in"),
                                       component=self.channel_select))

        self.message_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=200,
            placeholder=lang.get("alert_add_modal_message_placeholder", "e.g., Let's go, team! 🎉")[:100],
        )
        self.add_item(discord.ui.Label(text=lang.get("alert_add_modal_message_label", "Custom Message (optional)"),
                                       component=self.message_input))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        lang, handler = self.lang, PLATFORM_HANDLERS[self.platform]

        login = handler.normalize_input(self.streamer_input.value)
        if login is None:
            await interaction.followup.send(error_msg(lang.get(
                "alert_invalid_username", "That doesn't look like a valid Username or Link.")), ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.channel_select.values[0].id)
        if channel is None:
            await interaction.followup.send(error_msg(lang.get(
                "alerts_channel_unknown", "I can't see that channel.")), ephemeral=True)
            return

        try:
            await alert_service.add_alert(interaction.guild_id, self.platform, login, channel.id,
                                          self.message_input.value.strip() or None)
        except alert_service.AlertError as e:
            if e.reason == "limit":
                await send_limit_error(interaction, lang, self.platform, e.params["limit"])
            else:
                await interaction.followup.send(alert_error_text(lang, e, login), ephemeral=True)
            return

        content = lang.get(
            "alert_add_success", "{nexus_checkmark} `{login}` is now being monitored — alerts will be posted in {channel}.",
        ).format(nexus_checkmark=NexusEmojis.CHECKMARK, login=login, channel=channel.mention)
        content += channel_warning(lang, channel)
        if await db_stream_alerts.get_ping_role(interaction.guild_id, self.platform) is None:
            content += "\n" + lang.get("alerts_ping_tip", "Tip: Use “Ping role” to choose who gets pinged when someone goes live.")
        await back_to_alerts(self.panel, interaction, self.panel.bot, content=content)


# ─── Einzelner Streamer ──────────────────────────────────────────────────────

_UPLOAD_SWITCHES = ("videos", "shorts", "ping")


def _uploads_text(uploads: dict, lang: dict) -> str:
    """Kurzfassung der Einstellungen für neue Videos, z. B. „✅ Videos · ⭕ Shorts · ✅ Ping“."""
    names = {"videos": "Videos", "shorts": "Shorts", "ping": "Ping"}
    text = " · ".join(f"{NexusEmojis.CHECKMARK if uploads[key] else NexusEmojis.OFF} {names[key]}"
                      for key in _UPLOAD_SWITCHES)
    if uploads["channel_id"]:
        text += "\n" + lang.get("yt_uploads_channel", "Channel: {channel}").format(channel=f"<#{uploads['channel_id']}>")
    return text


def detail_embed(sub: dict, lang: dict, color: int, uploads: dict | None = None) -> discord.Embed:
    display = PLATFORM_DISPLAY[sub["platform"]]
    embed = discord.Embed(
        title=f"{display['emoji']} {sub['streamer_name']} ({display['label']})",
        color=color,
    )
    embed.add_field(name=lang.get("alert_edit_channel_field", "📺 Channel"), value=f"<#{sub['channel_id']}>", inline=True)
    embed.add_field(
        name=lang.get("alert_edit_message_field", "💬 Message"),
        value=sub.get("message") or lang.get("alert_edit_no_message", "*None set*"),
        inline=False,
    )
    if uploads is not None:   # nur YouTube
        embed.add_field(name=lang.get("yt_uploads_field", "📺 New videos"), value=_uploads_text(uploads, lang), inline=False)
    embed.set_footer(text=NEXUS_FOOTER)
    return embed


async def show_detail(origin: NexusView, interaction: discord.Interaction, sub: dict, *, content: str | None = None):
    uploads = await db_youtube_uploads.get_settings(sub["id"]) if sub["platform"] == "youtube" else None
    view = AlertDetailView(origin.bot, interaction.guild, origin.lang, sub, uploads)
    embed = detail_embed(sub, origin.lang, await db_settings.get_color(interaction.guild_id), uploads)
    await origin.show(interaction, view, embed=embed, content=content)


class AlertDetailView(NexusView):
    """Ein Streamer: Kanal direkt in der Auswahl ändern, Nachricht ändern, entfernen, zurück zur Übersicht.
    Bei YouTube zusätzlich die Auswahl für neue Videos (Videos, Shorts, Ping)."""

    def __init__(self, bot, guild: discord.Guild, lang: dict, sub: dict, uploads: dict | None = None):
        super().__init__(lang, timeout=300)
        self.bot, self.guild, self.sub = bot, guild, sub
        self.select_channel.placeholder = lang.get("alert_edit_channel_placeholder", "Select new channel...")
        if guild.get_channel(sub["channel_id"]):
            self.select_channel.default_values = [
                discord.SelectDefaultValue(id=sub["channel_id"], type=discord.SelectDefaultValueType.channel)]
        self.edit_message.label = lang.get("alert_edit_btn_message", "✏️ Change Message")
        self.remove.label = lang.get("alerts_remove_button", "Remove")
        self.add_item(BackToAlertsButton(bot, lang, row=1))
        if uploads is not None:
            self.add_item(self._uploads_select(lang, uploads))

    def _uploads_select(self, lang: dict, uploads: dict) -> discord.ui.Select:
        """Mehrfachauswahl: Was ausgewählt ist, ist an. Nichts auswählen = alles aus."""
        select = discord.ui.Select(
            custom_id="nexus_sa_yt_uploads", row=2, min_values=0, max_values=len(_UPLOAD_SWITCHES),
            placeholder=lang.get("yt_uploads_select_placeholder", "New videos: choose what gets announced")[:150],
            options=[
                discord.SelectOption(
                    value=key, default=uploads[key], emoji=emoji,
                    label=lang.get(f"yt_uploads_opt_{key}", fallback)[:100],
                    description=lang.get(f"yt_uploads_opt_{key}_desc", "")[:100] or None,
                )
                for key, emoji, fallback in (
                    ("videos", "📺", "Announce new videos"),
                    ("shorts", "📱", "Announce Shorts too"),
                    ("ping", "🔔", "Ping the YouTube role"),
                )
            ],
        )
        select.callback = self._uploads_chosen
        return select

    async def _uploads_chosen(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        chosen = set(interaction.data.get("values", []))
        sub = await _current_sub(interaction.guild_id, self.sub["monitored_channel_id"])
        if sub is None:
            await _gone(self, interaction, self.bot)
            return
        await db_youtube_uploads.set_switches(sub["id"], **{key: key in chosen for key in _UPLOAD_SWITCHES})
        await show_detail(self, interaction, sub, content=self.lang.get(
            "yt_uploads_saved", "{nexus_checkmark} Settings for new videos saved.",
        ).format(nexus_checkmark=NexusEmojis.CHECKMARK))

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=ALERT_CHANNEL_TYPES, row=0)
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await interaction.response.defer()
        channel = interaction.guild.get_channel(select.values[0].id)
        mc_id = self.sub["monitored_channel_id"]
        if channel is None:
            await interaction.followup.send(error_msg(self.lang.get(
                "alerts_channel_unknown", "I can't see that channel.")), ephemeral=True)
            return
        # update_subscription meldet False nur, wenn es das Abo nicht mehr gibt — das zeigt auch _current_sub
        await db_stream_alerts.update_subscription(interaction.guild_id, mc_id, channel_id=channel.id)
        sub = await _current_sub(interaction.guild_id, mc_id)
        if sub is None:
            await _gone(self, interaction, self.bot)
            return
        content = self.lang.get(
            "alert_edit_channel_updated", "{nexus_checkmark} Alert channel was changed to {channel}.",
        ).format(nexus_checkmark=NexusEmojis.CHECKMARK, channel=channel.mention) + channel_warning(self.lang, channel)
        await show_detail(self, interaction, sub, content=content)

    @discord.ui.button(row=1, style=discord.ButtonStyle.primary)
    async def edit_message(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AlertMessageModal(self))

    @discord.ui.button(row=1, style=discord.ButtonStyle.danger, emoji="🗑️")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.show(interaction, RemoveConfirmView(self), content=self.lang.get(
            "alerts_remove_confirm", "Really remove **{name}** ({platform})? No more alerts will be posted for them.",
        ).format(name=discord.utils.escape_markdown(self.sub["streamer_name"]),
                 platform=PLATFORM_DISPLAY[self.sub["platform"]]["label"]))


class AlertMessageModal(NexusModal):
    def __init__(self, detail: AlertDetailView):
        lang = detail.lang
        super().__init__(lang, title=lang.get("alert_message_modal_title", "Edit Custom Message"))
        self.detail = detail
        self.message_input = discord.ui.TextInput(
            label=lang.get("alert_message_modal_label", "Message (leave empty to remove)"),
            style=discord.TextStyle.paragraph,
            placeholder=lang.get("alert_add_modal_message_placeholder", "e.g., Let's go, team! 🎉")[:100],
            default=detail.sub.get("message") or "",
            max_length=200,
            required=False,
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        mc_id = self.detail.sub["monitored_channel_id"]
        updated = await db_stream_alerts.update_subscription(
            interaction.guild_id, mc_id, message=self.message_input.value.strip() or None)
        sub = await _current_sub(interaction.guild_id, mc_id) if updated else None
        if sub is None:
            await _gone(self.detail, interaction, self.detail.bot)
            return
        await show_detail(self.detail, interaction, sub)


class RemoveConfirmView(NexusView):
    """Rückfrage vor dem Entfernen. Abbrechen führt zurück zum Streamer."""

    def __init__(self, detail: AlertDetailView):
        super().__init__(detail.lang, timeout=120)
        self.bot, self.sub = detail.bot, detail.sub
        self.confirm.label = detail.lang.get("alerts_remove_button", "Remove")
        self.cancel.label = detail.lang.get("confirm_no", "Cancel")

    @discord.ui.button(style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        monitored = await db_stream_alerts.get_monitored_channel_by_id(self.sub["monitored_channel_id"])
        try:
            if monitored is None:
                raise alert_service.AlertError("not_monitored")
            await alert_service.remove_alert(interaction.guild_id, monitored)
        except alert_service.AlertError:
            await _gone(self, interaction, self.bot)
            return
        await back_to_alerts(self, interaction, self.bot, content=self.lang.get(
            "alert_remove_success", "{nexus_checkmark} `{login}` is no longer being monitored.",
        ).format(nexus_checkmark=NexusEmojis.CHECKMARK, login=self.sub["streamer_name"]))

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        sub = await _current_sub(interaction.guild_id, self.sub["monitored_channel_id"])
        if sub is None:
            await _gone(self, interaction, self.bot)
            return
        await show_detail(self, interaction, sub)


# ─── Ping-Rolle ──────────────────────────────────────────────────────────────

async def show_ping_roles(origin: NexusView, interaction: discord.Interaction, scope: str, *, content: str | None = None):
    lang = origin.lang
    premium = await is_premium(interaction.guild_id)
    roles = await db_stream_alerts.get_ping_roles(interaction.guild_id)
    description = lang.get(
        "alerts_ping_desc", "This role is pinged when a streamer goes live – for YouTube, optionally also for new videos.",
    ) + "\n\n" + _ping_roles_text(roles, lang)
    if not premium:
        description += "\n\n" + lang.get("alerts_ping_premium_hint", "With Premium: a separate role for each platform.")
    embed = discord.Embed(title=f"🔔 {lang.get('alerts_ping_field', 'Ping role')}", description=description,
                          color=await db_settings.get_color(interaction.guild_id))
    embed.set_footer(text=NEXUS_FOOTER)
    view = PingRoleView(origin.bot, lang, scope if premium else "all", roles, premium=premium)
    await origin.show(interaction, view, embed=embed, content=content)


class PingRoleView(NexusView):
    """Rollenauswahl für einen Bereich (alle Plattformen oder — mit Premium — eine Plattform). Leeren entfernt die Rolle."""

    def __init__(self, bot, lang: dict, scope: str, roles: dict[str, int], *, premium: bool):
        super().__init__(lang, timeout=300)
        self.bot, self.scope = bot, scope
        if premium:
            self.select_scope.placeholder = lang.get("alerts_ping_scope_placeholder", "For which platform?")
            self.select_scope.options = [
                discord.SelectOption(label=_upper_first(_scope_label(s, lang))[:100], value=s, default=s == scope,
                                     emoji=PLATFORM_DISPLAY[s]["emoji"] if s in PLATFORM_DISPLAY else "🌐")
                for s in PING_SCOPES
            ]
        else:
            self.remove_item(self.select_scope)
        self.select_role.placeholder = lang.get("alerts_ping_role_placeholder", "Role for {scope}…").format(
            scope=_scope_label(scope, lang))[:150]
        if roles.get(scope):
            self.select_role.default_values = [
                discord.SelectDefaultValue(id=roles[scope], type=discord.SelectDefaultValueType.role)]
        self.add_item(BackToAlertsButton(bot, lang, row=2))

    @discord.ui.select(row=0)
    async def select_scope(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        await show_ping_roles(self, interaction, select.values[0])

    @discord.ui.select(cls=discord.ui.RoleSelect, row=1, min_values=0, max_values=1)
    async def select_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        await interaction.response.defer()
        lang, scope = self.lang, self.scope
        if scope != "all" and not await is_premium(interaction.guild_id):   # Premium inzwischen abgelaufen
            await show_ping_roles(self, interaction, "all")
            await interaction.followup.send(error_msg(lang.get(
                "alerts_ping_platform_premium", "Separate roles per platform require Premium.")), ephemeral=True)
            return
        label = _scope_label(scope, lang)
        if not select.values:
            await db_stream_alerts.remove_ping_role(interaction.guild_id, scope)
            await show_ping_roles(self, interaction, scope, content=lang.get(
                "alert_role_removed", "{nexus_checkmark} Ping role for {platform} has been removed.",
            ).format(nexus_checkmark=NexusEmojis.CHECKMARK, platform=label))
            return
        role = select.values[0]
        if role.is_default() or role.managed:
            await interaction.followup.send(error_msg(lang.get(
                "alerts_ping_invalid_role", "@everyone and roles managed by an integration can't be used as ping role.")),
                ephemeral=True)
            return
        # Nicht erwähnbare Rolle: nur, wer sie selbst pingen dürfte (systems/hierarchy.can_set_ping_role)
        if not (check := can_set_ping_role(interaction.user, role)):
            await interaction.followup.send(format_issue(check, lang), ephemeral=True)
            return
        await db_stream_alerts.set_ping_role(interaction.guild_id, scope, role.id)
        if role.mentionable or interaction.guild.me.guild_permissions.mention_everyone:
            content = lang.get("alert_role_set", "{nexus_checkmark} {role} will now be pinged for {platform}.").format(
                nexus_checkmark=NexusEmojis.CHECKMARK, role=role.mention, platform=label)
        else:
            content = with_emoji(NexusEmojis.WARNING, lang.get(
                "alert_role_not_pingable",
                "{role} was saved, but is currently not marked as mentionable by everyone.\n"
                "For the ping to actually notify (not just display), enable "
                "**'Allow anyone to @mention this role'** in Server Settings → Roles → {role}, "
                "or grant me the 'Mention @everyone, @here, and All Roles' permission.",
            ).format(role=role.mention))
        await show_ping_roles(self, interaction, scope, content=content)


# ─── Cog ─────────────────────────────────────────────────────────────────────

class StreamAlerts(commands.Cog):
    stream = app_commands.Group(
        name="stream", description=app_commands.locale_str("cmd_stream_desc"),
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.finish_streams_loop.start()
        self._backfill_task = asyncio.create_task(self._add_missing_update_subscriptions())

    async def cog_unload(self):
        self.finish_streams_loop.cancel()
        self._backfill_task.cancel()

    async def _add_missing_update_subscriptions(self):
        """Einmal nach dem Start: Titel-/Kategorie-Abos für Streamer nachrüsten, die noch keins haben."""
        await self.bot.wait_until_ready()
        try:
            await alert_service.add_missing_update_subscriptions()
        except Exception:
            log.exception("Nachrüsten der Titel-/Kategorie-Abos fehlgeschlagen.")

    @tasks.loop(seconds=30)
    async def finish_streams_loop(self):
        """Beendet Streams nach Ablauf der Schonfrist (Live-Nachricht -> "Stream beendet")."""
        try:
            await finish_ended_streams(self.bot)
        except Exception:
            log.exception("Schonfrist-Prüfung der Stream-Alerts fehlgeschlagen.")

    @finish_streams_loop.before_loop
    async def _before_finish_streams(self):
        await self.bot.wait_until_ready()

    @stream.command(name="alerts", description=app_commands.locale_str("cmd_stream_alerts_desc"))
    @module_required("stream_alerts")
    async def stream_alerts_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        embed, view = await alerts_panel(self.bot, interaction.guild, lang)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view.bind(interaction)

    @stream.command(name="schedule", description=app_commands.locale_str("cmd_stream_schedule_desc"))
    @module_required("stream_alerts")
    async def stream_schedule_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        lang = await get_lang(interaction.guild_id)
        embed, view = await schedule_panel(self.bot, interaction.guild, lang)
        if view is None:
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view.bind(interaction)


async def setup(bot):
    await bot.add_cog(StreamAlerts(bot))
