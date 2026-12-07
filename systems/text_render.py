"""Text auf Bildern (Rank-Karte, Streamplan-Banner) mit Ersatz-Schriften.

Bebas Neue kann nur Latein (samt Umlauten usw.) — Kyrillisch, Japanisch, Emoji & Co. wären Kästchen. Darum:

1. Fancy-Unicode wird normalisiert (NFKC): 𝓝𝓮𝔁𝓾𝓼 und ＮＥＸＵＳ werden zu Nexus und stehen dann in Bebas.
2. Jedes Zeichen bekommt die erste Schrift der Kette, die es hat. Gleiche Schriften hintereinander werden zu
   einem Stück zusammengefasst und auf derselben Grundlinie gezeichnet.
3. Emoji kommen farbig aus Noto Color Emoji. Die Schrift hat nur Bitmaps in einer Größe (109 px) — das Stück wird
   darin gezeichnet und auf die Textgröße skaliert.

Welche Schrift welches Zeichen hat, liest fontTools aus der cmap. Die Lizenzen stehen in assets/fonts/OFL.txt.
Läuft in asyncio.to_thread: FreeType-Schriften werden je Thread geladen (threading.local).
"""
import math
import threading
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"


@dataclass(frozen=True)
class Font:
    name: str
    path: Path
    scale: float = 1.0      # Größe relativ zur Textgröße, damit die Zeichen neben Bebas-Großbuchstaben passen
    emoji: bool = False     # farbige Bitmaps in fester Größe
    skip: tuple[tuple[int, int], ...] = ()   # Bereiche, die die Schrift zwar hat, aber nicht zeichnen soll


# Bebas hat ein paar griechische Großbuchstaben (Ω, Δ …), aber nicht das Alphabet — Griechisch ganz aus Noto,
# sonst mischen sich zwei Schriften in einem Wort
BEBAS = Font("bebas", FONTS / "BebasNeue-Regular.ttf", skip=((0x0370, 0x03FF),))
NOTO_SANS = Font("noto-sans", FONTS / "NotoSans-Bold.ttf", scale=0.92)
CJK = Font("cjk", FONTS / "NotoSansCJKjp-Bold.otf", scale=0.8)
SYMBOLS2 = Font("symbols2", FONTS / "NotoSansSymbols2-Regular.ttf", scale=0.85)
SYMBOLS = Font("symbols", FONTS / "NotoSansSymbols-Bold.ttf", scale=0.85)
EMOJI = Font("emoji", FONTS / "NotoColorEmoji.ttf", scale=0.82, emoji=True)

TEXT_CHAIN = (BEBAS, NOTO_SANS, CJK, SYMBOLS2, SYMBOLS)
EMOJI_PIXEL_SIZE = 109      # einzige Größe, in der Noto Color Emoji Bitmaps hat

ZWJ = "\u200d"
EMOJI_VS = "\ufe0f"         # „als Emoji darstellen“
TEXT_VS = "\ufe0e"          # „als Text darstellen“
KEYCAP = "\u20e3"

# Unicode „Emoji_Presentation“ unterhalb von U+1F000 (emoji-data.txt): von sich aus bunt, z. B. ⭐ ⚡ ✅ ✨.
# Ab U+1F000 sind fast alle Bildzeichen Emoji. Alles andere (♥ ☀ ✔ ©) ist Text, außer mit U+FE0F dahinter.
_EMOJI_PRESENTATION = (
    (0x231A, 0x231B), (0x23E9, 0x23EC), (0x23F0, 0x23F0), (0x23F3, 0x23F3), (0x25FD, 0x25FE), (0x2614, 0x2615),
    (0x2648, 0x2653), (0x267F, 0x267F), (0x2693, 0x2693), (0x26A1, 0x26A1), (0x26AA, 0x26AB), (0x26BD, 0x26BE),
    (0x26C4, 0x26C5), (0x26CE, 0x26CE), (0x26D4, 0x26D4), (0x26EA, 0x26EA), (0x26F2, 0x26F3), (0x26F5, 0x26F5),
    (0x26FA, 0x26FA), (0x26FD, 0x26FD), (0x2705, 0x2705), (0x270A, 0x270B), (0x2728, 0x2728), (0x274C, 0x274C),
    (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757), (0x2795, 0x2797), (0x27B0, 0x27B0), (0x27BF, 0x27BF),
    (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55),
)


def _is_emoji_modifier(char: str) -> bool:
    """Teil einer Emoji-Folge ohne eigenes Zeichen: Hautfarbe, Tag-Zeichen (Flaggen von Regionen), Keycap."""
    cp = ord(char)
    return 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F or char == KEYCAP


def _is_ignorable(char: str) -> bool:
    """Unsichtbare Steuerzeichen (Variantenwähler, Joiner …) — außerhalb von Emoji nicht zeichnen, sonst Kästchen."""
    cp = ord(char)
    return unicodedata.category(char) == "Cf" or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF


@lru_cache(maxsize=None)
def coverage(font: Font) -> frozenset[int]:
    """Alle Zeichen, die die Schrift zeichnen soll (einmal je Prozess aus der cmap gelesen)."""
    with TTFont(font.path, lazy=True) as tt:
        return frozenset(cp for cp in tt.getBestCmap() if not any(lo <= cp <= hi for lo, hi in font.skip))


def normalize(text: str) -> str:
    """Fancy-Unicode (Mathe-Alphabete, Vollbreite, Ligaturen …) auf normale Zeichen zurückführen."""
    return unicodedata.normalize("NFKC", text)


def _wants_emoji(text: str, i: int) -> bool:
    char = text[i]
    following = text[i + 1] if i + 1 < len(text) else ""
    if following == TEXT_VS:
        return False
    if following and (following in (EMOJI_VS, KEYCAP) or _is_emoji_modifier(following)):
        return True
    if following == ZWJ and i + 2 < len(text) and ord(text[i + 2]) in coverage(EMOJI):
        return True   # Teil einer Emoji-Folge mit Joiner (z. B. brennendes Herz, Regenbogenflagge)
    cp = ord(char)
    return cp >= 0x1F000 or any(lo <= cp <= hi for lo, hi in _EMOJI_PRESENTATION)


def font_for(text: str, i: int) -> Font:
    cp = ord(text[i])
    if _wants_emoji(text, i) and cp in coverage(EMOJI):
        return EMOJI
    for font in TEXT_CHAIN:
        if cp in coverage(font):
            return font
    if cp in coverage(EMOJI):
        return EMOJI
    return BEBAS   # keine Schrift hat es: Bebas zeichnet das Ersatzkästchen


def runs(text: str) -> list[tuple[Font, str]]:
    """Text in Stücke gleicher Schrift. Joiner, Variantenwähler und Hautfarben hängen am Emoji davor."""
    pieces: list[tuple[Font, str]] = []
    for i, char in enumerate(text):
        attaches = char in (ZWJ, EMOJI_VS, TEXT_VS) or _is_emoji_modifier(char)
        if attaches and pieces and pieces[-1][0].emoji:
            pieces[-1] = (EMOJI, pieces[-1][1] + char)
            continue
        if _is_ignorable(char) or attaches:
            continue
        font = font_for(text, i)
        if pieces and pieces[-1][0] == font:
            pieces[-1] = (font, pieces[-1][1] + char)
        else:
            pieces.append((font, char))
    return pieces


_loaded = threading.local()   # FreeType-Schriften nicht zwischen Threads teilen


def _freetype(font: Font, pixel_size: int) -> ImageFont.FreeTypeFont:
    cache = _loaded.__dict__.setdefault("fonts", {})
    key = (font.name, pixel_size)
    if key not in cache:
        cache[key] = ImageFont.truetype(str(font.path), pixel_size)
    return cache[key]


def _pixel_size(font: Font, size: int) -> int:
    return EMOJI_PIXEL_SIZE if font.emoji else max(1, round(size * font.scale))


def _emoji_factor(size: int) -> float:
    return size * EMOJI.scale / EMOJI_PIXEL_SIZE


def text_width(text: str, size: int) -> float:
    """Breite des Textes in Pixeln bei Textgröße size (Text muss schon normalisiert sein)."""
    width = 0.0
    for font, piece in runs(text):
        length = _freetype(font, _pixel_size(font, size)).getlength(piece)
        width += length * _emoji_factor(size) if font.emoji else length
    return width


def fit(text: str, max_width: float, max_size: int, min_size: int, step: int = 2) -> tuple[int, str]:
    """Größte Textgröße, in die der Text passt; reicht auch min_size nicht, wird mit „…“ gekürzt."""
    text = normalize(text)
    for size in range(max_size, min_size - 1, -step):
        if text_width(text, size) <= max_width:
            return size, text
    trimmed = text
    while trimmed and text_width(trimmed + "…", min_size) > max_width:
        trimmed = trimmed[:-1]
        while trimmed.endswith(ZWJ):
            trimmed = trimmed[:-1]   # keine halbe Emoji-Folge stehen lassen (U+FE0F/Hautfarbe am Ende sind vollständig)
    return min_size, trimmed.rstrip() + "…"


def draw_text(image: Image.Image, position: tuple[float, float], text: str, size: int,
              fill: tuple[int, int, int]) -> float:
    """Zeichnet den Text mit der Grundlinie auf position[1]. Gibt die Breite zurück."""
    x, baseline = position
    draw = ImageDraw.Draw(image)
    start = x
    for font, piece in runs(text):
        ft = _freetype(font, _pixel_size(font, size))
        if not font.emoji:
            draw.text((x, baseline), piece, font=ft, fill=fill, anchor="ls")
            x += ft.getlength(piece)
            continue
        ascent, descent = ft.getmetrics()
        width = math.ceil(ft.getlength(piece))
        layer = Image.new("RGBA", (max(1, width), ascent + descent), (0, 0, 0, 0))
        ImageDraw.Draw(layer).text((0, ascent), piece, font=ft, embedded_color=True, anchor="ls")
        factor = _emoji_factor(size)
        scaled = layer.resize((max(1, round(layer.width * factor)), max(1, round(layer.height * factor))),
                              Image.LANCZOS)
        image.paste(scaled, (round(x), round(baseline - ascent * factor)), scaled)
        x += width * factor
    return x - start
