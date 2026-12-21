"""
The dark counterpart of a colour a mail's sender wrote.

A mail is designed once, for a white page. Its dark version is derived from
that design colour by colour: each colour's contrast against white becomes
its contrast against the dark canvas, with its hue kept and as much of its
chroma as the sRGB gamut allows. Contrast between any two mapped colours is
their original contrast raised slightly (``EXPANSION``), so a pair that was
readable together stays readable together without anything here knowing
which of the two is the text and which the background.
"""

from __future__ import annotations

import math
from functools import lru_cache

from tinycss2 import color4

RGB = tuple[float, float, float]
"""sRGB channels, 0 to 1."""

DARK_CANVAS: RGB = (9 / 255, 9 / 255, 11 / 255)
"""The sheet a mail is drawn on in dark theme (the colour white maps to)."""

BRIGHTEST_TEXT: RGB = (244 / 255, 244 / 255, 245 / 255)
"""The brightest text dark theme draws; black maps close to it."""

# Contrast against white below the knee is raised to this power; above it,
# the curve runs straight to the brightest text, so black never maps to a
# glaring pure white.
EXPANSION = 1.04
KNEE = 9.0

# A background at or above this luminance, with OKLCH chroma below VIVID,
# is a light, pale region that is darkened; anything else is a dark or
# vivid region kept as written.
LIGHT_REGION_LUMINANCE = 0.30
VIVID_CHROMA = 0.13
OPAQUE_ALPHA = 0.5


def _linear(channel: float) -> float:
    """sRGB transfer function, decoded."""
    if channel <= 0.04045:
        return channel / 12.92
    return float(((channel + 0.055) / 1.055) ** 2.4)


def _encoded(channel: float) -> float:
    """sRGB transfer function, encoded, clamped to the gamut."""
    channel = min(1.0, max(0.0, channel))
    if channel <= 0.0031308:
        return 12.92 * channel
    return float(1.055 * channel ** (1 / 2.4) - 0.055)


def luminance(rgb: RGB) -> float:
    """WCAG relative luminance."""
    r, g, b = (_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: RGB, b: RGB) -> float:
    """WCAG contrast ratio, 1 to 21."""
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _linear_to_oklab(r: float, g: float, b: float) -> RGB:
    cone_l = math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m = math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s = math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * cone_l + 0.7936177850 * m - 0.0040720468 * s,
        1.9779984951 * cone_l - 2.4285922050 * m + 0.4505937099 * s,
        0.0259040371 * cone_l + 0.7827717662 * m - 0.8086757660 * s,
    )


def _oklab_to_linear(lightness: float, a: float, b: float) -> RGB:
    cone_l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        4.0767416621 * cone_l - 3.3077115913 * m + 0.2309699292 * s,
        -1.2684380046 * cone_l + 2.6097574011 * m - 0.3413193965 * s,
        -0.0041960863 * cone_l - 0.7034186147 * m + 1.7076147010 * s,
    )


def chroma(rgb: RGB) -> float:
    """OKLCH chroma."""
    _, a, b = _linear_to_oklab(*(_linear(c) for c in rgb))
    return math.hypot(a, b)


def is_light_region(rgb: RGB) -> bool:
    """Whether a background is light and pale enough to be darkened."""
    return luminance(rgb) >= LIGHT_REGION_LUMINANCE and chroma(rgb) < VIVID_CHROMA


_CANVAS_Y = luminance(DARK_CANVAS)
_MAX_RATIO = (luminance(BRIGHTEST_TEXT) + 0.05) / (_CANVAS_Y + 0.05)
_KNEE_OUT = KNEE**EXPANSION


def _in_gamut(rgb: RGB) -> bool:
    return all(-0.0005 <= c <= 1.0005 for c in rgb)


def _at_lightness(lightness: float, full_chroma: float, hue: float) -> RGB:
    """Linear sRGB at an OKLCH lightness: the hue kept, the chroma as high
    as the gamut allows up to the original."""
    full = _oklab_to_linear(lightness, full_chroma * math.cos(hue), full_chroma * math.sin(hue))
    if _in_gamut(full):
        return full
    low, high = 0.0, full_chroma
    best = _oklab_to_linear(lightness, 0.0, 0.0)
    for _ in range(14):
        mid = (low + high) / 2
        candidate = _oklab_to_linear(lightness, mid * math.cos(hue), mid * math.sin(hue))
        if _in_gamut(candidate):
            best, low = candidate, mid
        else:
            high = mid
    return best


@lru_cache(maxsize=4096)
def dark_counterpart(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """The colour drawn in dark theme for one the sender wrote, 0-255 channels."""
    written = (rgb[0] / 255, rgb[1] / 255, rgb[2] / 255)
    ratio = 1.05 / (luminance(written) + 0.05)
    if ratio <= KNEE:
        target_ratio = ratio**EXPANSION
    else:
        target_ratio = _KNEE_OUT + (ratio - KNEE) * (_MAX_RATIO - _KNEE_OUT) / (21 - KNEE)
    target_y = min(1.0, max(0.0, (_CANVAS_Y + 0.05) * target_ratio - 0.05))

    _, a, b = _linear_to_oklab(*(_linear(c) for c in written))
    full_chroma, hue = math.hypot(a, b), math.atan2(b, a)
    low, high = 0.0, 1.0
    out = (0.0, 0.0, 0.0)
    for _ in range(22):
        lightness = (low + high) / 2
        out = _at_lightness(lightness, full_chroma, hue)
        y = 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]
        if y < target_y:
            low = lightness
        else:
            high = lightness
    r, g, bl = (round(_encoded(c) * 255) for c in out)
    return (r, g, bl)


# CSS Color 4 matrices: XYZ (D65) to linear sRGB, and the Bradford
# adaptation from D50 that lab()/lch() are defined against.
_XYZ65_TO_SRGB = (
    (3.2409699419045226, -1.537383177570094, -0.4986107602930034),
    (-0.9692436362808796, 1.8759675015077202, 0.04155505740717559),
    (0.05563007969699366, -0.20397695888897652, 1.0569715142428786),
)
_D50_TO_D65 = (
    (0.955473421488075, -0.02309845494876471, 0.06325924320057072),
    (-0.0283697093338637, 1.0099953980813041, 0.021041441191917323),
    (0.012314014864481998, -0.020507649298898964, 1.330365926242124),
)


def _apply(matrix: tuple[tuple[float, float, float], ...], vec: RGB) -> RGB:
    x, y, z = (sum(row[i] * vec[i] for i in range(3)) for row in matrix)
    return (x, y, z)


def to_srgb(colour: color4.Color) -> tuple[RGB, float] | None:
    """A parsed CSS colour as clamped sRGB and its alpha, or None for a colour
    space this module does not convert (it is then left as written)."""
    space = colour.space
    linear: RGB | None = None
    if space in ("srgb", "hsl", "hwb"):
        r, g, b = colour.to("srgb").coordinates if space != "srgb" else colour.coordinates
        return (_clamp(r), _clamp(g), _clamp(b)), float(colour.alpha)
    if space == "srgb-linear":
        linear = tuple(colour.coordinates)  # type: ignore[assignment]
    elif space in ("oklab", "oklch"):
        lightness, c1, c2 = colour.coordinates
        if space == "oklch":
            c1, c2 = c1 * math.cos(math.radians(c2)), c1 * math.sin(math.radians(c2))
        linear = _oklab_to_linear(lightness, c1, c2)
    elif space in ("xyz", "xyz-d65"):
        linear = _apply(_XYZ65_TO_SRGB, tuple(colour.coordinates))  # type: ignore[arg-type]
    elif space in ("lab", "lch", "xyz-d50"):
        d50 = colour.to("xyz-d50").coordinates if space != "xyz-d50" else colour.coordinates
        linear = _apply(_XYZ65_TO_SRGB, _apply(_D50_TO_D65, tuple(d50)))  # type: ignore[arg-type]
    if linear is None:
        return None
    r, g, b = (_encoded(c) for c in linear)
    return (r, g, b), float(colour.alpha)


def _clamp(channel: float) -> float:
    return min(1.0, max(0.0, float(channel)))


def to_bytes(rgb: RGB) -> tuple[int, int, int]:
    """0-1 channels rounded to 0-255."""
    r, g, b = (round(c * 255) for c in rgb)
    return (r, g, b)


def hex_colour(rgb: tuple[int, int, int], alpha: float = 1.0) -> str:
    """``#rrggbb``, or ``#rrggbbaa`` when the colour is translucent."""
    text = "#{:02x}{:02x}{:02x}".format(*rgb)
    if alpha < 1:
        text += f"{round(min(1.0, max(0.0, alpha)) * 255):02x}"
    return text


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def parse_legacy_colour(value: str) -> tuple[int, int, int] | None:
    """An HTML colour attribute (``bgcolor``, ``<font color>``, ``text``) read
    the way a browser reads it: HTML's rules for parsing a legacy colour
    value, which accept far more than CSS does (``bgcolor="chucknorris"`` is
    a red). None where a browser paints nothing."""
    text = value.strip(" \t\n\f\r")
    if not text or text.lower() == "transparent":
        return None
    named = color4._COLOR_KEYWORDS.get(text.lower())
    if named is not None:
        r, g, b = named
        return (int(r), int(g), int(b))
    if len(text) == 4 and text[0] == "#" and all(c in _HEX_DIGITS for c in text[1:]):
        return (int(text[1] * 2, 16), int(text[2] * 2, 16), int(text[3] * 2, 16))
    text = "".join("00" if ord(c) > 0xFFFF else c for c in text)[:128]
    if text.startswith("#"):
        text = text[1:]
    text = "".join(c if c in _HEX_DIGITS else "0" for c in text)
    while not text or len(text) % 3:
        text += "0"
    size = len(text) // 3
    parts = [text[i * size:(i + 1) * size] for i in range(3)]
    if size > 8:
        parts = [p[-8:] for p in parts]
        size = 8
    while size > 2 and all(p.startswith("0") for p in parts):
        parts = [p[1:] for p in parts]
        size -= 1
    if size > 2:
        parts = [p[:2] for p in parts]
    r, g, b = (int(p, 16) for p in parts)
    return (r, g, b)
