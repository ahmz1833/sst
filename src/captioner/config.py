"""Configuration loading, keyterms parsing, subtitle colors, and credential-safe logging."""

from __future__ import annotations

import colorsys
import logging
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_OBS_LEGACY_SUPPORT = False
DEFAULT_OBS_HOST = "127.0.0.1"
DEFAULT_OBS_PORT = 4455
DEFAULT_OBS_SOURCE = "Live Captions"
DEFAULT_TRANSLATE_OBS_SOURCE = "Live Captions FA"
DEFAULT_TRANSLATE_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_TRANSLATE_MODE = "auto"
DEFAULT_TRANSLATE_LINE_WIDTH = 52
DEFAULT_TRANSLATE_MAX_LINES = 3
DEFAULT_TRANSLATE_FLOW = "stream"
DEFAULT_OBS_FA_SHAPE = "auto"
DEFAULT_BROWSER_HOST = "127.0.0.1"
DEFAULT_BROWSER_PORT = 8765
DEFAULT_BROWSER_EN_STYLE = "combined"
DEFAULT_BROWSER_EN_LINES = 2
DEFAULT_SUBTITLE_PRESET = "dark"
DEFAULT_SUBTITLE_PAGE_BG = "transparent"
DEFAULT_SUBTITLE_CARD_BG = "rgba(12, 15, 22, 0.85)"
DEFAULT_SUBTITLE_CARD_BORDER = "rgba(255, 255, 255, 0.14)"
DEFAULT_SUBTITLE_EN_COLOR = "#f4f7fc"
DEFAULT_SUBTITLE_EN_INTERIM_COLOR = "#cbd5e1"
DEFAULT_SUBTITLE_EN_ACTIVE_COLOR = "#93c5fd"
DEFAULT_SUBTITLE_FA_DUAL_COLOR = "#ffe48f"
DEFAULT_SUBTITLE_FA_SOLO_COLOR = "#ffffff"
DEFAULT_SUBTITLE_SHADOW_COLOR = "rgba(0, 0, 0, 0.85)"
SUBTITLE_TEXT_ALIGNS: tuple[str, ...] = ("left", "center", "right", "justify")
SUBTITLE_TEXT_DIRS: tuple[str, ...] = ("ltr", "rtl", "auto")
SUBTITLE_BOX_ALIGNS: tuple[str, ...] = ("center", "left", "right", "wide")
DEFAULT_SUBTITLE_EN_ALIGN = "center"
DEFAULT_SUBTITLE_EN_DIR = "ltr"
DEFAULT_SUBTITLE_FA_ALIGN = "center"
DEFAULT_SUBTITLE_FA_DIR = "rtl"
DEFAULT_SUBTITLE_BOX_ALIGN = "center"
DEFAULT_SUBTITLE_EN_FONT_SIZE = 28
DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE = 28
MIN_SUBTITLE_FONT_SIZE = 12
MAX_SUBTITLE_FONT_SIZE = 96
DEFAULT_LINE_WIDTH = 42
DEFAULT_MAX_LINES = 2
DEFAULT_HOLD_SECONDS = 3.0
DEFAULT_INACTIVITY_SECONDS = 4.0
DEFAULT_COALESCE_MS = 250
DEFAULT_BLOCK_MS = 30
DEFAULT_MAX_BACKLOG_MS = 500
DEFAULT_ENDPOINTING_MS = 300
DEFAULT_MODEL = "nova-3"
DEFAULT_LANGUAGE = "en"
DEFAULT_PROXY_APIS: tuple[str, ...] = ("deepgram", "openrouter")


class ConfigError(Exception):
    """Raised when required configuration or credentials are missing or invalid."""


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def parse_bool_value(raw: str | None, *, default: bool = False, name: str = "boolean") -> bool:
    """Parse a boolean string (true/false, 1/0, yes/no, on/off) or return default if unset/empty."""
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in _TRUE_VALUES:
        return True
    if cleaned in _FALSE_VALUES:
        return False
    raise ConfigError(f"Invalid boolean value for {name}: '{raw}' (expected true/false or 1/0).")


def parse_env_bool(name: str, *, default: bool = False) -> bool:
    """Read and validate a boolean environment variable."""
    return parse_bool_value(os.environ.get(name), default=default, name=name)


# Standard W3C CSS Color Module Level 4 named colors mapped to #rrggbb.
_CSS_NAMED_COLORS: dict[str, str] = {
    "aliceblue": "#f0f8ff",
    "antiquewhite": "#faebd7",
    "aqua": "#00ffff",
    "aquamarine": "#7fffd4",
    "azure": "#f0ffff",
    "beige": "#f5f5dc",
    "bisque": "#ffe4c4",
    "black": "#000000",
    "blanchedalmond": "#ffebcd",
    "blue": "#0000ff",
    "blueviolet": "#8a2be2",
    "brown": "#a52a2a",
    "burlywood": "#deb887",
    "cadetblue": "#5f9ea0",
    "chartreuse": "#7fff00",
    "chocolate": "#d2691e",
    "coral": "#ff7f50",
    "cornflowerblue": "#6495ed",
    "cornsilk": "#fff8dc",
    "crimson": "#dc143c",
    "cyan": "#00ffff",
    "darkblue": "#00008b",
    "darkcyan": "#008b8b",
    "darkgoldenrod": "#b8860b",
    "darkgray": "#a9a9a9",
    "darkgreen": "#006400",
    "darkgrey": "#a9a9a9",
    "darkkhaki": "#bdb76b",
    "darkmagenta": "#8b008b",
    "darkolivegreen": "#556b2f",
    "darkorange": "#ff8c00",
    "darkorchid": "#9932cc",
    "darkred": "#8b0000",
    "darksalmon": "#e9967a",
    "darkseagreen": "#8fbc8f",
    "darkslateblue": "#483d8b",
    "darkslategray": "#2f4f4f",
    "darkslategrey": "#2f4f4f",
    "darkturquoise": "#00ced1",
    "darkviolet": "#9400d3",
    "deeppink": "#ff1493",
    "deepskyblue": "#00bfff",
    "dimgray": "#696969",
    "dimgrey": "#696969",
    "dodgerblue": "#1e90ff",
    "firebrick": "#b22222",
    "floralwhite": "#fffaf0",
    "forestgreen": "#228b22",
    "fuchsia": "#ff00ff",
    "gainsboro": "#dcdcdc",
    "ghostwhite": "#f8f8ff",
    "gold": "#ffd700",
    "goldenrod": "#daa520",
    "gray": "#808080",
    "green": "#008000",
    "greenyellow": "#adff2f",
    "grey": "#808080",
    "honeydew": "#f0fff0",
    "hotpink": "#ff69b4",
    "indianred": "#cd5c5c",
    "indigo": "#4b0082",
    "ivory": "#fffff0",
    "khaki": "#f0e68c",
    "lavender": "#e6e6fa",
    "lavenderblush": "#fff0f5",
    "lawngreen": "#7cfc00",
    "lemonchiffon": "#fffacd",
    "lightblue": "#add8e6",
    "lightcoral": "#f08080",
    "lightcyan": "#e0ffff",
    "lightgoldenrodyellow": "#fafad2",
    "lightgray": "#d3d3d3",
    "lightgreen": "#90ee90",
    "lightgrey": "#d3d3d3",
    "lightpink": "#ffb6c1",
    "lightsalmon": "#ffa07a",
    "lightseagreen": "#20b2aa",
    "lightskyblue": "#87cefa",
    "lightslategray": "#778899",
    "lightslategrey": "#778899",
    "lightsteelblue": "#b0c4de",
    "lightyellow": "#ffffe0",
    "lime": "#00ff00",
    "limegreen": "#32cd32",
    "linen": "#faf0e6",
    "magenta": "#ff00ff",
    "maroon": "#800000",
    "mediumaquamarine": "#66cdaa",
    "mediumblue": "#0000cd",
    "mediumorchid": "#ba55d3",
    "mediumpurple": "#9370db",
    "mediumseagreen": "#3cb371",
    "mediumslateblue": "#7b68ee",
    "mediumspringgreen": "#00fa9a",
    "mediumturquoise": "#48d1cc",
    "mediumvioletred": "#c71585",
    "midnightblue": "#191970",
    "mintcream": "#f5fffa",
    "mistyrose": "#ffe4e1",
    "moccasin": "#ffe4b5",
    "navajowhite": "#ffdead",
    "navy": "#000080",
    "oldlace": "#fdf5e6",
    "olive": "#808000",
    "olivedrab": "#6b8e23",
    "orange": "#ffa500",
    "orangered": "#ff4500",
    "orchid": "#da70d6",
    "palegoldenrod": "#eee8aa",
    "palegreen": "#98fb98",
    "paleturquoise": "#afeeee",
    "palevioletred": "#db7093",
    "papayawhip": "#ffefd5",
    "peachpuff": "#ffdab9",
    "peru": "#cd853f",
    "pink": "#ffc0cb",
    "plum": "#dda0dd",
    "powderblue": "#b0e0e6",
    "purple": "#800080",
    "rebeccapurple": "#663399",
    "red": "#ff0000",
    "rosybrown": "#bc8f8f",
    "royalblue": "#4169e1",
    "saddlebrown": "#8b4513",
    "salmon": "#fa8072",
    "sandybrown": "#f4a460",
    "seagreen": "#2e8b57",
    "seashell": "#fff5ee",
    "sienna": "#a0522d",
    "silver": "#c0c0c0",
    "skyblue": "#87ceeb",
    "slateblue": "#6a5acd",
    "slategray": "#708090",
    "slategrey": "#708090",
    "snow": "#fffafa",
    "springgreen": "#00ff7f",
    "steelblue": "#4682b4",
    "tan": "#d2b48c",
    "teal": "#008080",
    "thistle": "#d8bfd8",
    "tomato": "#ff6347",
    "turquoise": "#40e0d0",
    "violet": "#ee82ee",
    "wheat": "#f5deb3",
    "white": "#ffffff",
    "whitesmoke": "#f5f5f5",
    "yellow": "#ffff00",
    "yellowgreen": "#9acd32",
}

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_UNSAFE_CSS_CHARS_RE = re.compile(r"[;{}<>\"'\\\r\n]")
_NUM_TOKEN = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_RGB_FUNC_RE = re.compile(
    rf"^(rgba?)\(\s*({_NUM_TOKEN}%?)\s*(?:,\s*|\s+)({_NUM_TOKEN}%?)\s*(?:,\s*|\s+)({_NUM_TOKEN}%?)"
    rf"(?:\s*(?:,|/)\s*({_NUM_TOKEN}%?))?\s*\)$",
    re.IGNORECASE,
)
_HSL_FUNC_RE = re.compile(
    rf"^(hsla?)\(\s*({_NUM_TOKEN})(deg|rad|grad|turn)?\s*(?:,\s*|\s+)({_NUM_TOKEN})%\s*(?:,\s*|\s+)({_NUM_TOKEN})%"
    rf"(?:\s*(?:,|/)\s*({_NUM_TOKEN}%?))?\s*\)$",
    re.IGNORECASE,
)


def _parse_alpha_token(token: str) -> float | None:
    if token.endswith("%"):
        val = float(token[:-1]) / 100.0
    else:
        val = float(token)
    if not math.isfinite(val) or not (0.0 <= val <= 1.0):
        return None
    return val


def _parse_rgb_channel(token: str) -> int | None:
    if token.endswith("%"):
        pct = float(token[:-1])
        if not math.isfinite(pct) or not (0.0 <= pct <= 100.0):
            return None
        return int(round(pct * 2.55))
    val = float(token)
    if not math.isfinite(val) or not (0.0 <= val <= 255.0):
        return None
    return int(round(val))


def _parse_css_color_components(value: str) -> tuple[str, tuple[int, int, int] | None, float | None] | None:
    """Parse a CSS color into (normalized_css, (r, g, b) or None, explicit_alpha or None)."""
    stripped = value.strip()
    if not stripped or _UNSAFE_CSS_CHARS_RE.search(stripped):
        return None

    lower = stripped.lower()
    if lower in ("transparent", "none"):
        return ("transparent", None, 0.0)

    if lower in _CSS_NAMED_COLORS:
        hex_val = _CSS_NAMED_COLORS[lower]
        r = int(hex_val[1:3], 16)
        g = int(hex_val[3:5], 16)
        b = int(hex_val[5:7], 16)
        return (lower, (r, g, b), None)

    if _HEX_COLOR_RE.match(stripped):
        h = lower
        if len(h) == 4:
            r, g, b = int(h[1] * 2, 16), int(h[2] * 2, 16), int(h[3] * 2, 16)
            return (h, (r, g, b), None)
        if len(h) == 5:
            r, g, b = int(h[1] * 2, 16), int(h[2] * 2, 16), int(h[3] * 2, 16)
            a = int(h[4] * 2, 16) / 255.0
            return (h, (r, g, b), a)
        if len(h) == 7:
            r, g, b = int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)
            return (h, (r, g, b), None)
        r, g, b = int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)
        a = int(h[7:9], 16) / 255.0
        return (h, (r, g, b), a)

    rgb_match = _RGB_FUNC_RE.match(stripped)
    if rgb_match:
        _fn, c1, c2, c3, alpha_tok = rgb_match.groups()
        r = _parse_rgb_channel(c1)
        g = _parse_rgb_channel(c2)
        b = _parse_rgb_channel(c3)
        if r is None or g is None or b is None:
            return None
        if alpha_tok is not None:
            alpha = _parse_alpha_token(alpha_tok)
            if alpha is None:
                return None
            return (stripped, (r, g, b), alpha)
        return (stripped, (r, g, b), None)

    hsl_match = _HSL_FUNC_RE.match(stripped)
    if hsl_match:
        _fn, hue_s, unit, sat_s, light_s, alpha_tok = hsl_match.groups()
        hue = float(hue_s)
        sat = float(sat_s)
        light = float(light_s)
        if not (math.isfinite(hue) and math.isfinite(sat) and math.isfinite(light)):
            return None
        if not (0.0 <= sat <= 100.0 and 0.0 <= light <= 100.0):
            return None
        alpha: float | None = None
        if alpha_tok is not None:
            alpha = _parse_alpha_token(alpha_tok)
            if alpha is None:
                return None
        u = (unit or "deg").lower()
        if u == "rad":
            hue_deg = math.degrees(hue)
        elif u == "grad":
            hue_deg = hue * 0.9
        elif u == "turn":
            hue_deg = hue * 360.0
        else:
            hue_deg = hue
        rf, gf, bf = colorsys.hls_to_rgb((hue_deg % 360.0) / 360.0, light / 100.0, sat / 100.0)
        return (stripped, (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255))), alpha)

    return None


def validate_css_color(value: str, *, field_name: str = "color") -> str:
    """Validate and normalize a CSS color string, raising ConfigError on invalid/unsafe input."""
    parsed = _parse_css_color_components(value)
    if parsed is None:
        raise ConfigError(
            f"Invalid CSS color for {field_name}: '{value}'. "
            "Use hex (#RRGGBB / #RRGGBBAA), rgb()/rgba(), hsl()/hsla(), a CSS color name, or 'transparent'."
        )
    return parsed[0]


def is_transparent_color(value: str | None) -> bool:
    """Return True if the CSS color has zero alpha (transparent)."""
    if not value:
        return False
    parsed = _parse_css_color_components(value)
    if parsed is None:
        return False
    normalized, _rgb, alpha = parsed
    return normalized == "transparent" or (alpha is not None and alpha <= 0.0)


def css_color_to_tk_hex(value: str | None, *, fallback: str = "#1b2029") -> str:
    """Convert any valid CSS color to a #rrggbb hex string usable by Tkinter widgets."""
    if not value:
        return fallback
    parsed = _parse_css_color_components(value)
    if parsed is None or parsed[1] is None:
        return fallback
    r, g, b = parsed[1]
    return f"#{r:02x}{g:02x}{b:02x}"


def apply_hex_preserving_alpha(new_hex: str, previous_css: str | None) -> str:
    """Return #rrggbb or rgba(r, g, b, alpha) preserving partial transparency from previous_css."""
    parsed_new = _parse_css_color_components(new_hex)
    if parsed_new is None or parsed_new[1] is None:
        return new_hex.strip().lower()
    r, g, b = parsed_new[1]
    if previous_css:
        parsed_prev = _parse_css_color_components(previous_css)
        if parsed_prev is not None and parsed_prev[2] is not None and 0.0 < parsed_prev[2] < 1.0:
            alpha_str = f"{parsed_prev[2]:.2f}".rstrip("0").rstrip(".")
            return f"rgba({r}, {g}, {b}, {alpha_str})"
    return f"#{r:02x}{g:02x}{b:02x}"


@dataclass(frozen=True)
class OverlayColors:
    """Validated CSS color palette for the HTML subtitle overlay."""

    page_bg: str = DEFAULT_SUBTITLE_PAGE_BG
    card_bg: str = DEFAULT_SUBTITLE_CARD_BG
    card_border: str = DEFAULT_SUBTITLE_CARD_BORDER
    en_color: str = DEFAULT_SUBTITLE_EN_COLOR
    en_interim_color: str = DEFAULT_SUBTITLE_EN_INTERIM_COLOR
    en_active_color: str = DEFAULT_SUBTITLE_EN_ACTIVE_COLOR
    fa_color: str | None = None
    shadow_color: str = DEFAULT_SUBTITLE_SHADOW_COLOR

    def __post_init__(self) -> None:
        object.__setattr__(self, "page_bg", validate_css_color(self.page_bg, field_name="page_bg"))
        object.__setattr__(self, "card_bg", validate_css_color(self.card_bg, field_name="card_bg"))
        object.__setattr__(self, "card_border", validate_css_color(self.card_border, field_name="card_border"))
        object.__setattr__(self, "en_color", validate_css_color(self.en_color, field_name="en_color"))
        object.__setattr__(
            self,
            "en_interim_color",
            validate_css_color(self.en_interim_color, field_name="en_interim_color"),
        )
        object.__setattr__(
            self,
            "en_active_color",
            validate_css_color(self.en_active_color, field_name="en_active_color"),
        )
        if self.fa_color is None or not self.fa_color.strip() or self.fa_color.strip().lower() == "auto":
            object.__setattr__(self, "fa_color", None)
        else:
            object.__setattr__(self, "fa_color", validate_css_color(self.fa_color, field_name="fa_color"))
        object.__setattr__(self, "shadow_color", validate_css_color(self.shadow_color, field_name="shadow_color"))

    def to_dict(self) -> dict[str, str | None]:
        return {
            "page_bg": self.page_bg,
            "card_bg": self.card_bg,
            "card_border": self.card_border,
            "en_color": self.en_color,
            "en_interim_color": self.en_interim_color,
            "en_active_color": self.en_active_color,
            "fa_color": self.fa_color,
            "shadow_color": self.shadow_color,
        }


OVERLAY_COLOR_PRESETS: dict[str, OverlayColors] = {
    "dark": OverlayColors(),
    "light": OverlayColors(
        page_bg="transparent",
        card_bg="rgba(255, 255, 255, 0.94)",
        card_border="rgba(15, 23, 42, 0.16)",
        en_color="#0f172a",
        en_interim_color="#475569",
        en_active_color="#2563eb",
        fa_color="#1e3a8a",
        shadow_color="transparent",
    ),
    "high-contrast": OverlayColors(
        page_bg="transparent",
        card_bg="rgba(0, 0, 0, 0.95)",
        card_border="#ffffff",
        en_color="#ffffff",
        en_interim_color="#d1d5db",
        en_active_color="#fde047",
        fa_color="#fde047",
        shadow_color="rgba(0, 0, 0, 0.95)",
    ),
    "transparent": OverlayColors(
        page_bg="transparent",
        card_bg="transparent",
        card_border="transparent",
        en_color="#ffffff",
        en_interim_color="#e2e8f0",
        en_active_color="#60a5fa",
        fa_color="#ffe48f",
        shadow_color="rgba(0, 0, 0, 0.95)",
    ),
    "chroma-green": OverlayColors(
        page_bg="#00b140",
        card_bg="rgba(12, 15, 22, 0.88)",
        card_border="rgba(255, 255, 255, 0.16)",
        en_color="#f4f7fc",
        en_interim_color="#cbd5e1",
        en_active_color="#93c5fd",
        fa_color="#ffe48f",
        shadow_color="rgba(0, 0, 0, 0.85)",
    ),
}

OVERLAY_COLOR_PRESET_NAMES: tuple[str, ...] = tuple(OVERLAY_COLOR_PRESETS.keys())


def resolve_overlay_colors(
    *,
    preset: str | None = None,
    page_bg: str | None = None,
    card_bg: str | None = None,
    card_border: str | None = None,
    en_color: str | None = None,
    en_interim_color: str | None = None,
    en_active_color: str | None = None,
    fa_color: str | None = None,
    shadow_color: str | None = None,
) -> OverlayColors:
    """Build OverlayColors starting from an optional preset and applying explicit overrides."""
    preset_key = (preset or DEFAULT_SUBTITLE_PRESET).strip().lower()
    if preset_key not in OVERLAY_COLOR_PRESETS:
        raise ConfigError(
            f"Unknown subtitle color preset '{preset}'; expected one of {', '.join(OVERLAY_COLOR_PRESET_NAMES)}."
        )
    base = OVERLAY_COLOR_PRESETS[preset_key]

    def _pick(override: str | None, fallback: str) -> str:
        if override is None or not override.strip():
            return fallback
        return override

    if fa_color is None:
        resolved_fa = base.fa_color
    elif not fa_color.strip() or fa_color.strip().lower() == "auto":
        resolved_fa = None
    else:
        resolved_fa = fa_color

    return OverlayColors(
        page_bg=_pick(page_bg, base.page_bg),
        card_bg=_pick(card_bg, base.card_bg),
        card_border=_pick(card_border, base.card_border),
        en_color=_pick(en_color, base.en_color),
        en_interim_color=_pick(en_interim_color, base.en_interim_color),
        en_active_color=_pick(en_active_color, base.en_active_color),
        fa_color=resolved_fa,
        shadow_color=_pick(shadow_color, base.shadow_color),
    )


def load_overlay_colors_from_env() -> OverlayColors:
    """Resolve HTML subtitle colors from SUBTITLE_* environment variables."""
    env_fa = os.environ.get("SUBTITLE_FA_COLOR")
    return resolve_overlay_colors(
        preset=os.environ.get("SUBTITLE_PRESET") or None,
        page_bg=os.environ.get("SUBTITLE_PAGE_BG") or None,
        card_bg=os.environ.get("SUBTITLE_CARD_BG") or None,
        card_border=os.environ.get("SUBTITLE_CARD_BORDER") or None,
        en_color=os.environ.get("SUBTITLE_EN_COLOR") or None,
        en_interim_color=os.environ.get("SUBTITLE_EN_INTERIM_COLOR") or None,
        en_active_color=os.environ.get("SUBTITLE_EN_ACTIVE_COLOR") or None,
        fa_color=env_fa if (env_fa is not None and env_fa.strip()) else None,
        shadow_color=os.environ.get("SUBTITLE_SHADOW_COLOR") or None,
    )


def match_overlay_color_preset(colors: OverlayColors) -> str:
    """Return the preset name matching colors, or 'custom' if modified."""
    for name, preset_colors in OVERLAY_COLOR_PRESETS.items():
        if colors == preset_colors:
            return name
    return "custom"


@dataclass(frozen=True)
class OverlayLayout:
    """Validated text alignment, direction, box placement, and font sizes for the HTML subtitle overlay."""

    en_align: str = DEFAULT_SUBTITLE_EN_ALIGN
    en_dir: str = DEFAULT_SUBTITLE_EN_DIR
    fa_align: str = DEFAULT_SUBTITLE_FA_ALIGN
    fa_dir: str = DEFAULT_SUBTITLE_FA_DIR
    box_align: str = DEFAULT_SUBTITLE_BOX_ALIGN
    en_font_size: int = DEFAULT_SUBTITLE_EN_FONT_SIZE
    en_guess_font_size: int = DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE

    def __post_init__(self) -> None:
        en_align = self.en_align.strip().lower()
        if en_align not in SUBTITLE_TEXT_ALIGNS:
            raise ConfigError(
                f"Invalid English text alignment '{self.en_align}'; expected one of {', '.join(SUBTITLE_TEXT_ALIGNS)}."
            )
        en_dir = self.en_dir.strip().lower()
        if en_dir not in SUBTITLE_TEXT_DIRS:
            raise ConfigError(
                f"Invalid English text direction '{self.en_dir}'; expected one of {', '.join(SUBTITLE_TEXT_DIRS)}."
            )
        fa_align = self.fa_align.strip().lower()
        if fa_align not in SUBTITLE_TEXT_ALIGNS:
            raise ConfigError(
                f"Invalid Persian text alignment '{self.fa_align}'; expected one of {', '.join(SUBTITLE_TEXT_ALIGNS)}."
            )
        fa_dir = self.fa_dir.strip().lower()
        if fa_dir not in SUBTITLE_TEXT_DIRS:
            raise ConfigError(
                f"Invalid Persian text direction '{self.fa_dir}'; expected one of {', '.join(SUBTITLE_TEXT_DIRS)}."
            )
        box_align = self.box_align.strip().lower()
        if box_align not in SUBTITLE_BOX_ALIGNS:
            raise ConfigError(
                f"Invalid subtitle box alignment '{self.box_align}'; expected one of {', '.join(SUBTITLE_BOX_ALIGNS)}."
            )
        try:
            en_fs = int(self.en_font_size)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"Invalid English font size '{self.en_font_size}'; expected integer.") from exc
        if not (MIN_SUBTITLE_FONT_SIZE <= en_fs <= MAX_SUBTITLE_FONT_SIZE):
            raise ConfigError(
                f"English font size must be between {MIN_SUBTITLE_FONT_SIZE} and {MAX_SUBTITLE_FONT_SIZE} px (got {en_fs})."
            )
        try:
            guess_fs = int(self.en_guess_font_size)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"Invalid guess font size '{self.en_guess_font_size}'; expected integer.") from exc
        if not (MIN_SUBTITLE_FONT_SIZE <= guess_fs <= MAX_SUBTITLE_FONT_SIZE):
            raise ConfigError(
                f"Guess font size must be between {MIN_SUBTITLE_FONT_SIZE} and {MAX_SUBTITLE_FONT_SIZE} px (got {guess_fs})."
            )
        object.__setattr__(self, "en_align", en_align)
        object.__setattr__(self, "en_dir", en_dir)
        object.__setattr__(self, "fa_align", fa_align)
        object.__setattr__(self, "fa_dir", fa_dir)
        object.__setattr__(self, "box_align", box_align)
        object.__setattr__(self, "en_font_size", en_fs)
        object.__setattr__(self, "en_guess_font_size", guess_fs)

    def to_dict(self) -> dict[str, str | int]:
        return {
            "en_align": self.en_align,
            "en_dir": self.en_dir,
            "fa_align": self.fa_align,
            "fa_dir": self.fa_dir,
            "box_align": self.box_align,
            "en_font_size": self.en_font_size,
            "en_guess_font_size": self.en_guess_font_size,
        }


def resolve_overlay_layout(
    *,
    en_align: str | None = None,
    en_dir: str | None = None,
    fa_align: str | None = None,
    fa_dir: str | None = None,
    box_align: str | None = None,
    en_font_size: int | str | None = None,
    en_guess_font_size: int | str | None = None,
) -> OverlayLayout:
    """Build OverlayLayout with defaults for any unset/empty fields."""
    def _parse_fs(raw: int | str | None, default: int, label: str) -> int:
        if raw is None:
            return default
        if isinstance(raw, str) and not raw.strip():
            return default
        try:
            return int(str(raw).strip())
        except ValueError as exc:
            raise ConfigError(f"Invalid {label} '{raw}'; expected integer px.") from exc

    return OverlayLayout(
        en_align=en_align.strip() if (en_align and en_align.strip()) else DEFAULT_SUBTITLE_EN_ALIGN,
        en_dir=en_dir.strip() if (en_dir and en_dir.strip()) else DEFAULT_SUBTITLE_EN_DIR,
        fa_align=fa_align.strip() if (fa_align and fa_align.strip()) else DEFAULT_SUBTITLE_FA_ALIGN,
        fa_dir=fa_dir.strip() if (fa_dir and fa_dir.strip()) else DEFAULT_SUBTITLE_FA_DIR,
        box_align=box_align.strip() if (box_align and box_align.strip()) else DEFAULT_SUBTITLE_BOX_ALIGN,
        en_font_size=_parse_fs(en_font_size, DEFAULT_SUBTITLE_EN_FONT_SIZE, "English font size"),
        en_guess_font_size=_parse_fs(en_guess_font_size, DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE, "guess font size"),
    )


def load_overlay_layout_from_env() -> OverlayLayout:
    """Resolve HTML subtitle layout from SUBTITLE_* environment variables."""
    return resolve_overlay_layout(
        en_align=os.environ.get("SUBTITLE_EN_ALIGN"),
        en_dir=os.environ.get("SUBTITLE_EN_DIR"),
        fa_align=os.environ.get("SUBTITLE_FA_ALIGN"),
        fa_dir=os.environ.get("SUBTITLE_FA_DIR"),
        box_align=os.environ.get("SUBTITLE_BOX_ALIGN"),
        en_font_size=os.environ.get("SUBTITLE_EN_FONT_SIZE"),
        en_guess_font_size=os.environ.get("SUBTITLE_EN_GUESS_FONT_SIZE"),
    )


@dataclass(frozen=True)
class CaptionerConfig:
    """Validated runtime configuration for the captioner CLI."""

    device: str | int
    obs_legacy_support: bool = DEFAULT_OBS_LEGACY_SUPPORT
    obs_host: str = DEFAULT_OBS_HOST
    obs_port: int = DEFAULT_OBS_PORT
    obs_source: str = DEFAULT_OBS_SOURCE
    line_width: int = DEFAULT_LINE_WIDTH
    max_lines: int = DEFAULT_MAX_LINES
    hold_seconds: float = DEFAULT_HOLD_SECONDS
    inactivity_seconds: float = DEFAULT_INACTIVITY_SECONDS
    coalesce_ms: int = DEFAULT_COALESCE_MS
    block_ms: int = DEFAULT_BLOCK_MS
    max_backlog_ms: int = DEFAULT_MAX_BACKLOG_MS
    endpointing_ms: int = DEFAULT_ENDPOINTING_MS
    model: str = DEFAULT_MODEL
    language: str = DEFAULT_LANGUAGE
    sample_rate: int | None = None
    keyterms: tuple[str, ...] = ()
    final_only: bool = False
    translate: bool = False
    translate_model: str = DEFAULT_TRANSLATE_MODEL
    translate_obs_source: str = DEFAULT_TRANSLATE_OBS_SOURCE
    translate_mode: str = DEFAULT_TRANSLATE_MODE
    translate_line_width: int = DEFAULT_TRANSLATE_LINE_WIDTH
    translate_max_lines: int = DEFAULT_TRANSLATE_MAX_LINES
    translate_hold_seconds: float | None = None
    translate_flow: str = DEFAULT_TRANSLATE_FLOW
    obs_fa_shape: str = DEFAULT_OBS_FA_SHAPE
    browser_port: int | None = DEFAULT_BROWSER_PORT
    browser_en_style: str = DEFAULT_BROWSER_EN_STYLE
    browser_en_lines: int = DEFAULT_BROWSER_EN_LINES
    subtitle_colors: OverlayColors = OverlayColors()
    subtitle_layout: OverlayLayout = OverlayLayout()
    proxy: str | None = None
    proxy_apis: tuple[str, ...] = DEFAULT_PROXY_APIS
    deepgram_proxy: str | None = None
    openrouter_proxy: str | None = None


_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*(?:token|bearer)?\s*|token\s+|bearer\s+)([^\s'\",;\]}]+)"
)
_PASSWORD_KV_RE = re.compile(
    r"(?i)(password\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,\]}]+)"
)
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s]+)(@)")


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub known secret values and common auth/password patterns from text."""
    if not text:
        return text
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _PASSWORD_KV_RE.sub(r"\1'[REDACTED]'", result)
    result = _URL_CREDS_RE.sub(r"\1[REDACTED]\3", result)
    return result


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips secrets from rendered log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(s for s in secrets if s)

    def add_secret(self, secret: str | None) -> None:
        if secret and secret not in self._secrets:
            self._secrets = (*self._secrets, secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        scrubbed = redact_secrets(rendered, self._secrets)
        record.msg = scrubbed
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text, self._secrets)
        return True


def env_secrets() -> list[str]:
    """Collect non-empty credential values from the environment for redaction."""
    from captioner.proxy import extract_proxy_secrets

    values: list[str] = []
    for var in ("DEEPGRAM_API_KEY", "OBS_WEBSOCKET_PASSWORD", "OPENROUTER_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            values.append(val)
    proxy_urls = [
        os.environ.get(var, "")
        for var in ("PROXY_URL", "DEEPGRAM_PROXY", "OPENROUTER_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    ]
    for secret in extract_proxy_secrets(proxy_urls):
        if secret not in values:
            values.append(secret)
    return values


def load_dotenv_if_present(path: str | Path = ".env", *, allow_bare_openrouter_key: bool = False) -> bool:
    """Load KEY=VALUE pairs from a local env file into os.environ without overwriting existing vars."""
    env_path = Path(path)
    if not env_path.is_file():
        return False
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            if allow_bare_openrouter_key and line.startswith("sk-or-"):
                os.environ.setdefault("OPENROUTER_API_KEY", line)
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        os.environ.setdefault(key, value)
    return True


def configure_logging(verbose: bool = False, extra_secrets: Iterable[str] = ()) -> SecretRedactingFilter:
    """Configure console logging with mandatory secret redaction."""
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)

    secrets = list(env_secrets())
    secrets.extend(s for s in extra_secrets if s)
    redactor = SecretRedactingFilter(secrets)

    # Replace existing handlers cleanly so repeated CLI invocations don't duplicate output.
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
    )
    handler.addFilter(redactor)
    root.addHandler(handler)

    # obsws_python logs raw connection passwords at INFO level; suppress below WARNING.
    obs_logger = logging.getLogger("obsws_python")
    obs_logger.setLevel(logging.WARNING)
    obs_logger.addFilter(redactor)

    for noisy in ("httpx", "httpcore", "websockets", "deepgram"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return redactor


def load_keyterms(path: str | Path) -> tuple[str, ...]:
    """Load distinct non-empty keyterms (one per line) preserving order."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ConfigError(f"Keyterms file not found: {file_path}")
    try:
        raw_lines = file_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"Unable to read keyterms file {file_path}: {exc}") from exc

    seen: dict[str, None] = {}
    for line in raw_lines:
        term = line.strip()
        if term:
            seen.setdefault(term, None)
    return tuple(seen.keys())


def require_obs_password() -> str:
    """Read OBS_WEBSOCKET_PASSWORD from the environment or raise ConfigError (legacy OBS mode)."""
    password = os.environ.get("OBS_WEBSOCKET_PASSWORD", "")
    if not password.strip():
        raise ConfigError(
            "OBS_WEBSOCKET_PASSWORD is not set (required when OBS_LEGACY_SUPPORT=true). "
            "Export it in your environment or disable OBS_LEGACY_SUPPORT to use the HTML overlay directly."
        )
    return password


def require_deepgram_api_key() -> str:
    """Read DEEPGRAM_API_KEY from the environment or raise ConfigError."""
    api_key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "DEEPGRAM_API_KEY is not set. Export it in your environment before running."
        )
    return api_key


def require_openrouter_api_key() -> str:
    """Read OPENROUTER_API_KEY from the environment or raise ConfigError."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "OPENROUTER_API_KEY is not set. Set it in .env, api, or your environment when using --translate."
        )
    return api_key
