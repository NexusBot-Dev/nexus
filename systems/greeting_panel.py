"""Panel „Aussehen“ für Willkommens-, Boost- und Abschiedsnachrichten (Button in /welcome_message, /boost_message, /goodbye).

Darstellung (Embed/Klartext), Titel, Bild/GIF, Farbe (nur Premium) und je Art:
- welcome: „Begrüßen: sofort / erst nach Regel-Bestätigung“, „Mitglied über dem Embed erwähnen“
- boost:   „Meldung bei neuer Boost-Stufe“"""
import discord

from database import db_greetings
from systems import greeting
from systems.premium import is_premium
from systems.ui import NexusModal, NexusView, error_msg, send_ephemeral
from systems.hierarchy import format_issue


def _on_off(lang: dict, value: bool) -> str:
    return lang.get("setup_on", "ON") if value else lang.get("setup_off", "OFF")


async def build_style_embed(guild_id: int, kind: str, style: dict, lang: dict, premium: bool) -> discord.Embed:
    embed = discord.Embed(
        title=lang.get(f"greeting_style_title_{kind}", "🎨 Appearance"),
        color=await greeting.color_for(guild_id, style),
    )
    text_mode = style["style"] == "text"
    embed.add_field(
        name=lang.get("greeting_style_field_style", "Display"),
        value=lang.get("greeting_style_text" if text_mode else "greeting_style_embed", "Embed"),
        inline=True,
    )
    embed.add_field(
        name=lang.get("greeting_style_field_title", "Title"),
        value=discord.utils.escape_markdown(style["title"]) if style["title"] else lang.get("greeting_style_default", "Default"),
        inline=True,
    )
    if style["color"] is not None and premium:
        color_value = f"#{style['color']:06X}"
    elif premium:
        color_value = lang.get("greeting_style_server_color", "Server color")
    else:
        color_value = lang.get("greeting_style_color_premium", "Server color (custom color with Premium)")
    embed.add_field(name=lang.get("greeting_style_field_color", "Color"), value=color_value, inline=True)
    embed.add_field(
        name=lang.get("greeting_style_field_image", "Image/GIF"),
        value=style["image_url"] or lang.get("greeting_style_none", "None"),
        inline=False,
    )
    if kind == "welcome":
        greet = lang.get("greeting_style_greet_rules" if style["wait_for_rules"] else "greeting_style_greet_now", "")
        embed.add_field(
            name=lang.get("greeting_style_field_greet", "Greet"),
            value=f"{greet}\n-# {lang.get('greeting_style_rules_hint', '')}",
            inline=False,
        )
        mention = lang.get("greeting_style_mention_text", "always in plain text") if text_mode else _on_off(lang, style["mention_user"])
        embed.add_field(name=lang.get("greeting_style_field_mention", "Mention the member above the embed"), value=mention, inline=False)
    elif kind == "boost":
        embed.add_field(
            name=lang.get("greeting_style_field_tier", "Message on a new boost level"),
            value=_on_off(lang, style["tier_message"]),
            inline=False,
        )
    embed.set_footer(text=lang.get("greeting_style_image_hint", ""))
    return embed


class StyleModal(NexusModal):
    """Titel, Bild-Link und (mit Premium) Farbe."""

    def __init__(self, view: "StyleView"):
        super().__init__(view.lang, title=view.lang.get("greeting_style_modal_title", "Appearance"))
        self.view = view
        style = view.style
        self.title_input = discord.ui.TextInput(
            label=self.lang.get("greeting_style_modal_title_label", "Title (empty = default)"),
            default=style["title"] or "", max_length=greeting.TITLE_MAX, required=False,
        )
        self.image_input = discord.ui.TextInput(
            label=self.lang.get("greeting_style_modal_image_label", "Image/GIF link (empty = none)"),
            placeholder=self.lang.get("greeting_style_modal_image_placeholder", "https://…")[:100],
            default=style["image_url"] or "", max_length=greeting.IMAGE_URL_MAX, required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.image_input)
        self.color_input: discord.ui.TextInput | None = None
        if view.premium:
            self.color_input = discord.ui.TextInput(
                label=self.lang.get("greeting_style_modal_color_label", "Color as hex (empty = server color)"),
                placeholder="#1ABC9C",
                default=f"#{style['color']:06X}" if style["color"] is not None else "",
                max_length=7, required=False,
            )
            self.add_item(self.color_input)

    async def on_submit(self, interaction: discord.Interaction):
        title = self.title_input.value.strip() or None
        image = self.image_input.value.strip() or None
        if image and not greeting.valid_image_url(image):
            await interaction.response.send_message(
                error_msg(self.lang.get("greeting_style_invalid_image", "Invalid image link.")), ephemeral=True,
            )
            return
        fields = {"title": title, "image_url": image}
        if self.color_input is not None:
            raw = self.color_input.value.strip()
            color = greeting.parse_color(raw) if raw else None
            if raw and color is None:
                await interaction.response.send_message(
                    error_msg(self.lang.get("greeting_style_invalid_color", "Invalid color.")), ephemeral=True,
                )
                return
            fields["color"] = color
        await self.view.save(interaction, **fields)


class StyleView(NexusView):
    def __init__(self, lang: dict, *, owner_id: int, guild_id: int, kind: str, style: dict, premium: bool):
        super().__init__(lang, owner_id=owner_id, require=None, timeout=300)
        self.guild_id = guild_id
        self.kind = kind
        self.style = style
        self.premium = premium
        self.select_style.options = [
            discord.SelectOption(
                label=lang.get("greeting_style_embed", "Embed"), value="embed",
                description=lang.get("greeting_style_embed_desc", "")[:100] or None,
            ),
            discord.SelectOption(
                label=lang.get("greeting_style_text", "Plain text"), value="text",
                description=lang.get("greeting_style_text_desc", "")[:100] or None,
            ),
        ]
        self.edit_btn.label = lang.get("greeting_style_btn_edit" if premium else "greeting_style_btn_edit_free", "✏️ Edit")
        if kind != "welcome":
            self.remove_item(self.rules_btn)
            self.remove_item(self.mention_btn)
        if kind != "boost":
            self.remove_item(self.tier_btn)
        self._refresh()

    def _refresh(self) -> None:
        for option in self.select_style.options:
            option.default = option.value == self.style["style"]
        lang = self.lang
        greet = lang.get("greeting_style_greet_rules" if self.style["wait_for_rules"] else "greeting_style_greet_now", "")
        self.rules_btn.label = lang.get("greeting_style_btn_rules", "Greet: {value}").format(value=greet)[:80]
        self.mention_btn.label = lang.get("greeting_style_btn_mention", "Mention: {value}").format(value=_on_off(lang, self.style["mention_user"]))
        self.mention_btn.disabled = self.style["style"] == "text"   # im Klartext wird immer erwähnt
        self.tier_btn.label = lang.get("greeting_style_btn_tier", "Level message: {value}").format(value=_on_off(lang, self.style["tier_message"]))
        for button, on in ((self.mention_btn, self.style["mention_user"]), (self.tier_btn, self.style["tier_message"])):
            button.style = discord.ButtonStyle.success if on else discord.ButtonStyle.secondary
        self.rules_btn.style = discord.ButtonStyle.success if self.style["wait_for_rules"] else discord.ButtonStyle.secondary

    async def embed(self) -> discord.Embed:
        return await build_style_embed(self.guild_id, self.kind, self.style, self.lang, self.premium)

    async def save(self, interaction: discord.Interaction, **fields) -> None:
        """Speichern und das Panel in derselben Nachricht aktualisieren (auch aus dem Modal heraus)."""
        if not (check := await greeting.can_change_greeting(interaction.guild, interaction.user, self.kind)):
            await send_ephemeral(interaction, format_issue(check, self.lang))
            return
        self.style = await db_greetings.set_style(self.guild_id, self.kind, **fields)
        self._refresh()
        await interaction.response.edit_message(embed=await self.embed(), view=self)

    @discord.ui.select(placeholder="Embed / Plain text", row=0)
    async def select_style(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self.save(interaction, style=select.values[0])

    @discord.ui.button(style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StyleModal(self))

    @discord.ui.button(row=2)
    async def rules_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.save(interaction, wait_for_rules=not self.style["wait_for_rules"])

    @discord.ui.button(row=2)
    async def mention_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.save(interaction, mention_user=not self.style["mention_user"])

    @discord.ui.button(row=2)
    async def tier_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.save(interaction, tier_message=not self.style["tier_message"])


async def open_style_panel(interaction: discord.Interaction, kind: str, lang: dict) -> None:
    """Panel als neue ephemere Nachricht (Antwort auf einen Button-Klick)."""
    guild_id = interaction.guild_id
    style = await db_greetings.get_style(guild_id, kind)
    premium = await is_premium(guild_id)
    view = StyleView(lang, owner_id=interaction.user.id, guild_id=guild_id, kind=kind, style=style, premium=premium)
    await interaction.response.send_message(embed=await view.embed(), view=view, ephemeral=True)
    view.bind(interaction)

