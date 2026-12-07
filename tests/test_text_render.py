"""Ersatz-Schriften für Rank-Karte und Streamplan-Banner (systems/text_render.py).

Unsichtbare Zeichen (Joiner, Variantenwähler, Hautfarben, Tags) stehen hier bewusst als Escape-Sequenzen.
"""
import colorsys

import pytest
from PIL import Image

from systems import text_render
from systems.text_render import BEBAS, CJK, EMOJI, NOTO_SANS, SYMBOLS, SYMBOLS2

ZWJ, VS16, VS15, KEYCAP = "\u200d", "\ufe0f", "\ufe0e", "\u20e3"
SKIN = "\U0001f3fd"
FAMILY = "\U0001f468" + ZWJ + "\U0001f469" + ZWJ + "\U0001f467"
SCOTLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"


def fonts(text: str) -> list[tuple[str, str]]:
    return [(font.name, piece) for font, piece in text_render.runs(text)]


def test_alle_schriften_liegen_bei_und_haben_eine_lizenz():
    for font in (*text_render.TEXT_CHAIN, EMOJI):
        assert font.path.is_file(), font
        assert font.path.parent == text_render.FONTS, font   # alle Schriften in einem Ordner
        assert text_render.coverage(font), font
    license_text = (text_render.FONTS / "OFL.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in license_text
    for font in (*text_render.TEXT_CHAIN, EMOJI):
        assert font.path.name in license_text, font


@pytest.mark.parametrize("fancy, plain", [
    ("\U0001d4dd\U0001d4ee\U0001d501\U0001d4fe\U0001d4fc", "Nexus"),   # 𝓝𝓮𝔁𝓾𝓼
    ("\U0001d55f\U0001d556\U0001d569\U0001d566\U0001d564", "nexus"),   # 𝕟𝕖𝕩𝕦𝕤
    ("ＮＥＸＵＳ", "NEXUS"),                         # Vollbreite
    ("Jürgen", "Jürgen"),
])
def test_fancy_unicode_wird_normal_und_steht_in_bebas(fancy, plain):
    assert text_render.normalize(fancy) == plain
    assert fonts(text_render.normalize(fancy).upper()) == [("bebas", plain.upper())]


@pytest.mark.parametrize("text, expected", [
    ("JÜRGEN ŁUKASZ ŞAHİN", [("bebas", "JÜRGEN ŁUKASZ ŞAHİN")]),
    ("ДМИТРИЙ", [("noto-sans", "ДМИТРИЙ")]),
    ("ΩΜΕΓΑ", [("noto-sans", "ΩΜΕΓΑ")]),   # Ω gibt es in Bebas — trotzdem alles aus Noto, kein Mischmasch
    ("さくら", [("cjk", "さくら")]),
    ("김민준", [("cjk", "김민준")]),
    ("王小明", [("cjk", "王小明")]),
    ("♛", [("symbols2", "♛")]),
    ("🌸", [("emoji", "🌸")]),
])
def test_jedes_zeichen_aus_der_ersten_schrift_die_es_hat(text, expected):
    assert fonts(text) == expected


def test_jede_schrift_der_kette_wird_gebraucht():
    used = {font for sample in ("A", "Ж", "あ", "♛", "🌸") for font, _ in text_render.runs(sample)}
    assert used == {BEBAS, NOTO_SANS, CJK, SYMBOLS2, EMOJI}
    # Symbols kommt nur dran, wenn Symbols2 ein Zeichen nicht hat
    only_symbols = [cp for cp in text_render.coverage(SYMBOLS)
                    if not any(cp in text_render.coverage(f) for f in (BEBAS, NOTO_SANS, CJK, SYMBOLS2))]
    assert only_symbols
    assert text_render.font_for(chr(only_symbols[0]), 0) == SYMBOLS


def test_gemischter_text_in_stuecken():
    assert fonts("NEXUS さくら🌸 Дима") == [
        ("bebas", "NEXUS "), ("cjk", "さくら"), ("emoji", "🌸"), ("bebas", " "), ("noto-sans", "Дима")]


@pytest.mark.parametrize("text, font", [
    ("⭐", "emoji"), ("⚡", "emoji"), ("✅", "emoji"), ("✨", "emoji"),   # von sich aus Emoji
    ("♥", "bebas-or-text"), ("☀", "bebas-or-text"), ("✔", "bebas-or-text"),   # von sich aus Text
    ("♥" + VS16, "emoji"), ("☀" + VS16, "emoji"),                     # mit U+FE0F: Emoji
    ("⭐" + VS15, "bebas-or-text"),                                     # mit U+FE0E: Text
])
def test_emoji_oder_text_wie_unicode_es_vorsieht(text, font):
    [(name, _)] = fonts(text)
    if font == "emoji":
        assert name == "emoji"
    else:
        assert name != "emoji"


@pytest.mark.parametrize("sequence", [
    "👍" + SKIN,                       # Hautfarbe
    FAMILY,                            # Joiner-Folge
    "❤" + VS16 + ZWJ + "🔥",           # brennendes Herz
    "1" + VS16 + KEYCAP,               # Keycap
    "1" + KEYCAP,                      # Keycap ohne U+FE0F (so tippen es viele)
    "☝" + SKIN,                        # Text-Zeichen, durch die Hautfarbe ein Emoji
    "❤" + ZWJ + "🔥",                   # Joiner-Folge ohne U+FE0F
    "🇩🇪",                              # Flagge aus zwei Regionalbuchstaben
    SCOTLAND,                          # Flagge mit Tag-Zeichen
])
def test_emoji_folgen_bleiben_ein_stueck(sequence):
    assert fonts(sequence) == [("emoji", sequence)]


def test_nur_die_emoji_schrift_hat_es_dann_emoji_auch_als_text():
    """Zeichen, die keine Text-Schrift hat, kommen aus der Emoji-Schrift statt als Kästchen."""
    text_fonts = set().union(*(text_render.coverage(f) for f in text_render.TEXT_CHAIN))
    only_emoji = [cp for cp in text_render.coverage(EMOJI) if cp not in text_fonts and 0x20 < cp < 0x1F000
                  and not text_render._wants_emoji(chr(cp), 0)]
    assert only_emoji
    assert text_render.font_for(chr(only_emoji[0]), 0) == EMOJI


def test_unsichtbare_zeichen_ausserhalb_von_emoji_fallen_weg():
    """Sonst zeichnet Bebas für Joiner & Co. ein Kästchen."""
    assert fonts("A" + ZWJ + "B" + VS16 + "C\u200b\u2060" + SKIN) == [("bebas", "ABC")]


def test_breite_waechst_mit_der_groesse_und_zaehlt_emoji_mit():
    assert text_render.text_width("NEXUS", 64) > text_render.text_width("NEXUS", 32) > 0
    assert text_render.text_width("NEXUS 🌸", 64) > text_render.text_width("NEXUS ", 64) + 30
    assert text_render.text_width("", 64) == 0


def test_fit_verkleinert_und_kuerzt_notfalls():
    assert text_render.fit("NEXUS", 600, 64, 14) == (64, "NEXUS")
    size, text = text_render.fit("NEXUS " * 6, 600, 64, 14)
    assert size < 64 and text == "NEXUS " * 6
    size, text = text_render.fit("X" * 500, 600, 64, 14)
    assert size == 14 and text.endswith("…") and text_render.text_width(text, 14) <= 600
    # normalisiert selbst
    assert text_render.fit("ＮＥＸ", 600, 64, 14) == (64, "NEX")


def test_fit_laesst_keinen_haengenden_joiner_stehen():
    text = "AB😀" + ZWJ + "😀😀"
    width = text_render.text_width("AB😀…", 30)
    assert text_render.fit(text, width, 30, 30) == (30, "AB😀…")


def test_fit_behaelt_emoji_darstellung_und_hautfarbe_am_ende():
    for end in ("❤" + VS16, "👍" + SKIN):
        text = "AB" + end + "XXXXXXXX"
        width = text_render.text_width("AB" + end + "…", 30)
        assert text_render.fit(text, width, 30, 30) == (30, "AB" + end + "…")


def _colorful(pixel) -> bool:
    r, g, b = (c / 255 for c in pixel[:3])
    _, s, v = colorsys.rgb_to_hsv(r, g, b)
    return s > 0.4 and v > 0.3


def test_emoji_werden_farbig_und_auf_der_grundlinie_gezeichnet():
    image = Image.new("RGB", (400, 120), (0, 0, 0))
    width = text_render.draw_text(image, (10, 90), "H🌸", 64, (255, 255, 255))
    assert width == pytest.approx(text_render.text_width("H🌸", 64), abs=1)
    pixels = image.load()
    colored = [(x, y) for x in range(image.width) for y in range(image.height) if _colorful(pixels[x, y])]
    assert colored, "Emoji ist nicht farbig"
    white = [(x, y) for x in range(image.width) for y in range(image.height) if pixels[x, y] == (255, 255, 255)]
    # H und Emoji stehen auf derselben Linie: unterer Rand je nahe der Grundlinie, Emoji rechts vom H
    assert max(y for _, y in white) == pytest.approx(90, abs=3)
    assert max(y for _, y in colored) == pytest.approx(90, abs=12)
    assert min(x for x, _ in colored) > max(x for x, _ in white)


def test_auch_auf_rgba_bildern():
    image = Image.new("RGBA", (200, 100), (0, 0, 0, 255))
    text_render.draw_text(image, (5, 80), "Дима 🌸", 40, (255, 255, 255))
    assert image.getbbox() is not None
