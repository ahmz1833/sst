"""Modern dark-studio Tkinter GUI for the live HTML subtitle captioner."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, font as tkfont, messagebox, ttk
from typing import Any, Callable

from captioner.audio import (
    AudioCapture,
    AudioDeviceInfo,
    create_audio_capture,
    list_all_audio_sources,
)
from captioner.browser_overlay import (
    BrowserOverlayServer,
    DEFAULT_BROWSER_HOST,
    ENGLISH_OVERLAY_STYLES,
)
from captioner.config import (
    CaptionerConfig,
    ConfigError,
    DEFAULT_BROWSER_EN_LINES,
    DEFAULT_BROWSER_EN_STYLE,
    DEFAULT_BROWSER_PORT,
    DEFAULT_HOLD_SECONDS,
    DEFAULT_LINE_WIDTH,
    DEFAULT_OBS_HOST,
    DEFAULT_OBS_LEGACY_SUPPORT,
    DEFAULT_OBS_PORT,
    DEFAULT_OBS_SOURCE,
    DEFAULT_SUBTITLE_BOX_ALIGN,
    DEFAULT_SUBTITLE_CARD_BG,
    DEFAULT_SUBTITLE_CARD_BORDER,
    DEFAULT_SUBTITLE_EN_ACTIVE_COLOR,
    DEFAULT_SUBTITLE_EN_ALIGN,
    DEFAULT_SUBTITLE_EN_COLOR,
    DEFAULT_SUBTITLE_EN_DIR,
    DEFAULT_SUBTITLE_EN_FONT_SIZE,
    DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE,
    DEFAULT_SUBTITLE_EN_INTERIM_COLOR,
    DEFAULT_SUBTITLE_FA_ALIGN,
    DEFAULT_SUBTITLE_FA_DIR,
    DEFAULT_SUBTITLE_FA_DUAL_COLOR,
    DEFAULT_SUBTITLE_PAGE_BG,
    DEFAULT_SUBTITLE_SHADOW_COLOR,
    DEFAULT_TRANSLATE_FLOW,
    DEFAULT_TRANSLATE_LINE_WIDTH,
    DEFAULT_TRANSLATE_MODE,
    DEFAULT_TRANSLATE_MODEL,
    DEFAULT_TRANSLATE_OBS_SOURCE,
    OVERLAY_COLOR_PRESETS,
    OVERLAY_COLOR_PRESET_NAMES,
    OverlayColors,
    OverlayLayout,
    SUBTITLE_BOX_ALIGNS,
    SUBTITLE_TEXT_ALIGNS,
    SUBTITLE_TEXT_DIRS,
    SecretRedactingFilter,
    apply_hex_preserving_alpha,
    configure_logging,
    css_color_to_tk_hex,
    env_secrets,
    is_transparent_color,
    load_dotenv_if_present,
    load_keyterms,
    load_overlay_colors_from_env,
    load_overlay_layout_from_env,
    match_overlay_color_preset,
    parse_env_bool,
)
from captioner.deepgram_client import DeepgramConnector
from captioner.obs_client import OBSTransport
from captioner.proxy import (
    extract_proxy_secrets,
    normalize_proxy_url,
    parse_proxy_apis,
    resolve_api_proxies,
)
from captioner.runner import LiveSessionController, SessionSnapshot, run_preflight
from captioner.translator import TextTranslator, shape_persian_for_obs_ft2


logger = logging.getLogger(__name__)

RECOMMENDED_TRANSLATE_MODELS: tuple[str, ...] = (
    "google/gemini-2.5-flash-lite",
    "google/gemini-2.5-flash",
    "google/gemini-2.5-pro",
    "openai/gpt-4o-mini",
    "anthropic/claude-3.5-haiku",
)

_DEVICE_CHOICE_RE = re.compile(r"^\[([^\]]+)\]\s+")

# Dark studio palette
_BG = "#13161c"
_CARD = "#1b2029"
_FIELD = "#232936"
_MONITOR = "#0d1016"
_BORDER = "#2d3546"
_TEXT = "#eef2f9"
_MUTED = "#8e9ab0"
_ACCENT = "#4f8cff"
_ACCENT_HOVER = "#689eff"
_GREEN = "#2ecc71"
_AMBER = "#f39c12"
_RED = "#e05260"
_CLEAR_BTN = "#c97a26"


def pick_font_family(available_families: set[str], candidates: tuple[str, ...], fallback: str = "TkDefaultFont") -> str:
    """Return the first installed font family matching candidates (case-insensitive)."""
    by_lower = {name.lower(): name for name in available_families}
    for cand in candidates:
        matched = by_lower.get(cand.lower())
        if matched is not None:
            return matched
    return fallback


def wrap_logical_text_to_width(
    text: str,
    *,
    max_width_px: int,
    measure_fn: Callable[[str], int],
) -> str:
    """Wrap logical text lines to fit `max_width_px` before visual Bidi reordering."""
    if not text or max_width_px <= 0:
        return text
    out_lines: list[str] = []
    for raw_line in text.split("\n"):
        words = raw_line.split()
        if not words:
            out_lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if measure_fn(candidate) <= max_width_px:
                current = candidate
            else:
                out_lines.append(current)
                current = word
        out_lines.append(current)
    return "\n".join(out_lines)


def format_persian_for_tk(
    text: str,
    *,
    needs_shaping: bool = True,
    max_width_px: int | None = None,
    measure_fn: Callable[[str], int] | None = None,
) -> str:
    """Wrap logical Persian text and (on X11 Tk < 9) shape + Bidi-reorder each line for display."""
    if not text:
        return ""
    wrapped = text
    if max_width_px is not None and max_width_px > 0 and measure_fn is not None:
        wrapped = wrap_logical_text_to_width(text, max_width_px=max_width_px, measure_fn=measure_fn)
    if not needs_shaping:
        return wrapped
    return shape_persian_for_obs_ft2(wrapped)


_PERSIAN_FONT_CANDIDATES: tuple[str, ...] = (
    "Vazirmatn",
    "Noto Sans Arabic",
    "Noto Naskh Arabic",
    "Noto Kufi Arabic",
    "Tahoma",
    "DejaVu Sans",
)
_UI_FONT_CANDIDATES: tuple[str, ...] = (
    "Noto Sans",
    "Inter",
    "DejaVu Sans",
    "Segoe UI",
)


def format_device_choice(dev: AudioDeviceInfo) -> str:
    """Format an AudioDeviceInfo entry for the GUI device dropdown."""
    if dev.source_spec:
        return f"[{dev.source_spec}] {dev.name}"
    rate = int(round(dev.default_samplerate)) if dev.default_samplerate > 0 else 0
    rate_label = f"{rate} Hz" if rate > 0 else "? Hz"
    return f"[{dev.index}] {dev.name} ({dev.max_input_channels}ch, {rate_label})"


def parse_device_choice(choice: str) -> str:
    """Extract device ID or PulseAudio spec from '[ID] Name ...' or return raw device string."""
    stripped = choice.strip()
    match = _DEVICE_CHOICE_RE.match(stripped)
    if match:
        return match.group(1)
    return stripped


def tk_align_for_layout(align: str, direction: str) -> tuple[str, str]:
    """Map CSS text alignment + direction to Tkinter Label (justify, anchor)."""
    a = (align or "center").strip().lower()
    d = (direction or "ltr").strip().lower()
    if a == "left":
        return ("left", "nw")
    if a == "right":
        return ("right", "ne")
    if a == "justify":
        return ("right", "ne") if d == "rtl" else ("left", "nw")
    return ("center", "n")


def credential_status_summary() -> dict[str, bool]:
    """Return non-secret boolean presence flags for required/optional credentials."""
    return {
        "deepgram": bool(os.environ.get("DEEPGRAM_API_KEY", "").strip()),
        "obs": bool(os.environ.get("OBS_WEBSOCKET_PASSWORD", "").strip()),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
    }


def default_gui_settings_path() -> Path:
    """Return the local JSON path for persisted GUI settings."""
    override = os.environ.get("CAPTIONER_SETTINGS_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", str(Path.home())))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / "captioner" / "gui_settings.json"


def load_gui_settings(path: Path | None = None) -> dict[str, Any]:
    """Load persisted local GUI settings if present; return empty dict on missing/corrupt file."""
    target = path if path is not None else default_gui_settings_path()
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable GUI settings file %s: %s", target, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def save_gui_settings(data: dict[str, Any], path: Path | None = None) -> bool:
    """Persist non-secret GUI configuration locally as JSON."""
    target = path if path is not None else default_gui_settings_path()
    sanitized = dict(data)
    # Never persist proxy URLs containing embedded credentials.
    for proxy_key in ("proxy", "deepgram_proxy", "openrouter_proxy"):
        raw_url = str(sanitized.get(proxy_key, "") or "").strip()
        if raw_url and extract_proxy_secrets((raw_url,)):
            sanitized[proxy_key] = ""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        tmp_path.write_text(json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp_path.replace(target)
        return True
    except OSError as exc:
        logger.warning("Unable to save GUI settings to %s: %s", target, exc)
        return False


def build_config_from_fields(
    *,
    device_choice: str,
    obs_host: str = DEFAULT_OBS_HOST,
    obs_port_raw: str = str(DEFAULT_OBS_PORT),
    obs_source: str = DEFAULT_OBS_SOURCE,
    line_width_raw: str = str(DEFAULT_LINE_WIDTH),
    hold_seconds_raw: str = str(DEFAULT_HOLD_SECONDS),
    keyterms_path: str = "",
    final_only: bool = False,
    translate: bool = False,
    translate_model: str = DEFAULT_TRANSLATE_MODEL,
    translate_mode: str = DEFAULT_TRANSLATE_MODE,
    translate_obs_source: str = DEFAULT_TRANSLATE_OBS_SOURCE,
    translate_line_width_raw: str = str(DEFAULT_TRANSLATE_LINE_WIDTH),
    translate_flow: str = DEFAULT_TRANSLATE_FLOW,
    browser_port: int | None = DEFAULT_BROWSER_PORT,
    browser_en_style: str = DEFAULT_BROWSER_EN_STYLE,
    browser_en_lines_raw: str = str(DEFAULT_BROWSER_EN_LINES),
    subtitle_page_bg: str = DEFAULT_SUBTITLE_PAGE_BG,
    subtitle_card_bg: str = DEFAULT_SUBTITLE_CARD_BG,
    subtitle_card_border: str = DEFAULT_SUBTITLE_CARD_BORDER,
    subtitle_en_color: str = DEFAULT_SUBTITLE_EN_COLOR,
    subtitle_en_interim_color: str = DEFAULT_SUBTITLE_EN_INTERIM_COLOR,
    subtitle_en_active_color: str = DEFAULT_SUBTITLE_EN_ACTIVE_COLOR,
    subtitle_fa_color: str = "",
    subtitle_shadow_color: str = DEFAULT_SUBTITLE_SHADOW_COLOR,
    subtitle_en_align: str = DEFAULT_SUBTITLE_EN_ALIGN,
    subtitle_en_dir: str = DEFAULT_SUBTITLE_EN_DIR,
    subtitle_fa_align: str = DEFAULT_SUBTITLE_FA_ALIGN,
    subtitle_fa_dir: str = DEFAULT_SUBTITLE_FA_DIR,
    subtitle_box_align: str = DEFAULT_SUBTITLE_BOX_ALIGN,
    subtitle_en_font_size_raw: str = str(DEFAULT_SUBTITLE_EN_FONT_SIZE),
    subtitle_en_guess_font_size_raw: str = str(DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE),
    obs_legacy_support: bool = DEFAULT_OBS_LEGACY_SUPPORT,
    proxy_raw: str = "",
    proxy_deepgram: bool = True,
    proxy_openrouter: bool = True,
    proxy_custom: bool = False,
    deepgram_proxy_raw: str = "",
    openrouter_proxy_raw: str = "",
) -> CaptionerConfig:
    """Validate GUI input fields and build a CaptionerConfig."""
    device = parse_device_choice(device_choice)
    if not device:
        raise ConfigError("Select an audio input device first.")

    host = obs_host.strip() or DEFAULT_OBS_HOST
    source = obs_source.strip() or DEFAULT_OBS_SOURCE

    if obs_legacy_support:
        try:
            obs_port = int(obs_port_raw.strip())
        except ValueError as exc:
            raise ConfigError(f"OBS Port must be an integer (got '{obs_port_raw}').") from exc
        if not (1 <= obs_port <= 65535):
            raise ConfigError(f"OBS Port must be between 1 and 65535 (got {obs_port}).")
    else:
        try:
            parsed_port = int(obs_port_raw.strip())
            obs_port = parsed_port if (1 <= parsed_port <= 65535) else DEFAULT_OBS_PORT
        except ValueError:
            obs_port = DEFAULT_OBS_PORT

    try:
        line_width = int(line_width_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Line Width must be an integer (got '{line_width_raw}').") from exc
    if line_width < 1:
        raise ConfigError("Line Width must be >= 1.")

    try:
        hold_seconds = float(hold_seconds_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Hold (s) must be a number (got '{hold_seconds_raw}').") from exc
    if hold_seconds <= 0:
        raise ConfigError("Hold (s) must be > 0.")

    try:
        fa_width = int(translate_line_width_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Persian Line Width must be an integer (got '{translate_line_width_raw}').") from exc
    if fa_width < 1:
        raise ConfigError("Persian Line Width must be >= 1.")

    keyterms: tuple[str, ...] = ()
    kt_trimmed = keyterms_path.strip()
    if kt_trimmed:
        keyterms = load_keyterms(kt_trimmed)

    model = translate_model.strip() or DEFAULT_TRANSLATE_MODEL
    fa_source = translate_obs_source.strip() or DEFAULT_TRANSLATE_OBS_SOURCE
    mode = translate_mode.strip() or DEFAULT_TRANSLATE_MODE
    if mode not in ("auto", "browser", "separate", "combined"):
        raise ConfigError(f"Invalid translate mode '{mode}'.")
    if not obs_legacy_support and translate and mode not in ("auto", "browser"):
        raise ConfigError(
            f"Translate mode '{mode}' requires OBS_LEGACY_SUPPORT=true."
        )
    flow = translate_flow.strip() or DEFAULT_TRANSLATE_FLOW
    if flow not in ("stream", "sentence"):
        raise ConfigError(f"Invalid translate flow '{flow}'.")

    en_style = browser_en_style.strip() or DEFAULT_BROWSER_EN_STYLE
    if en_style not in ENGLISH_OVERLAY_STYLES:
        raise ConfigError(f"Invalid English HTML style '{en_style}'.")
    try:
        en_lines = int(browser_en_lines_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"English HTML Lines must be an integer (got '{browser_en_lines_raw}').") from exc
    if not (1 <= en_lines <= 6):
        raise ConfigError("English HTML Lines must be between 1 and 6.")

    subtitle_colors = OverlayColors(
        page_bg=subtitle_page_bg,
        card_bg=subtitle_card_bg,
        card_border=subtitle_card_border,
        en_color=subtitle_en_color,
        en_interim_color=subtitle_en_interim_color,
        en_active_color=subtitle_en_active_color,
        fa_color=subtitle_fa_color if subtitle_fa_color.strip() else None,
        shadow_color=subtitle_shadow_color,
    )
    try:
        en_font_size = int(subtitle_en_font_size_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Text font size must be an integer (got '{subtitle_en_font_size_raw}').") from exc
    try:
        en_guess_font_size = int(subtitle_en_guess_font_size_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Guess font size must be an integer (got '{subtitle_en_guess_font_size_raw}').") from exc

    subtitle_layout = OverlayLayout(
        en_align=subtitle_en_align,
        en_dir=subtitle_en_dir,
        fa_align=subtitle_fa_align,
        fa_dir=subtitle_fa_dir,
        box_align=subtitle_box_align,
        en_font_size=en_font_size,
        en_guess_font_size=en_guess_font_size,
    )

    proxy = normalize_proxy_url(proxy_raw)
    proxy_apis = tuple(
        api
        for api, enabled in (("deepgram", proxy_deepgram), ("openrouter", proxy_openrouter))
        if enabled
    )
    deepgram_proxy = normalize_proxy_url(deepgram_proxy_raw) if (proxy_custom and proxy_deepgram) else None
    openrouter_proxy = normalize_proxy_url(openrouter_proxy_raw) if (proxy_custom and proxy_openrouter) else None
    resolve_api_proxies(
        proxy=proxy,
        proxy_apis=proxy_apis,
        deepgram_proxy=deepgram_proxy,
        openrouter_proxy=openrouter_proxy,
    )

    return CaptionerConfig(
        device=device,
        obs_legacy_support=obs_legacy_support,
        obs_host=host,
        obs_port=obs_port,
        obs_source=source,
        line_width=line_width,
        hold_seconds=hold_seconds,
        inactivity_seconds=max(hold_seconds + 1.0, 4.0),
        keyterms=keyterms,
        final_only=final_only,
        translate=translate,
        translate_model=model,
        translate_obs_source=fa_source,
        translate_mode=mode,
        translate_line_width=fa_width,
        translate_flow=flow,
        browser_port=browser_port,
        browser_en_style=en_style,
        browser_en_lines=en_lines,
        subtitle_colors=subtitle_colors,
        subtitle_layout=subtitle_layout,
        proxy=proxy,
        proxy_apis=proxy_apis,
        deepgram_proxy=deepgram_proxy,
        openrouter_proxy=openrouter_proxy,
    )


class GuiLogHandler(logging.Handler):
    """Thread-safe logging handler pushing redacted messages into a queue for the GUI."""

    def __init__(self, log_queue: queue.SimpleQueue[str], redactor: SecretRedactingFilter) -> None:
        super().__init__(level=logging.INFO)
        self._queue = log_queue
        self.addFilter(redactor)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._queue.put(msg)
        except Exception:
            pass


class CaptionerApp:
    """Tkinter desktop control room for Webinar Live Captioner."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        initial_config: CaptionerConfig | None = None,
        initial_keyterms_file: str = "",
        verbose: bool = False,
        sd_module: Any | None = None,
        obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
        deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
        translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
        settings_path: Path | None = None,
    ) -> None:
        self.root = root
        self._sd_module = sd_module
        self._obs_transport_factory = obs_transport_factory
        self._deepgram_connector_factory = deepgram_connector_factory
        self._translator_factory = translator_factory
        self._settings_path = settings_path if settings_path is not None else default_gui_settings_path()
        self._persist_on_close = (initial_config is None) or (settings_path is not None)

        self._log_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._ui_queue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self._meter_lock = threading.Lock()
        self._meter_rms = -96.0
        self._meter_peak = -96.0
        self._meter_capture: AudioCapture | None = None
        self._meter_obs_transport: OBSTransport | None = None
        self._meter_active = False

        self._controller: LiveSessionController | None = None
        self._starting_live = False
        self._closing = False
        self._fa_raw_text: str = ""
        self._fa_raw_fg: str = _MUTED
        self._redactor = configure_logging(verbose=verbose)
        self._gui_log_handler = GuiLogHandler(self._log_queue, self._redactor)
        logging.getLogger().addHandler(self._gui_log_handler)

        cfg = initial_config
        saved = load_gui_settings(self._settings_path) if cfg is None else {}
        self._obs_legacy_support: bool = (
            bool(cfg.obs_legacy_support)
            if cfg is not None
            else parse_env_bool("OBS_LEGACY_SUPPORT", default=DEFAULT_OBS_LEGACY_SUPPORT)
        )
        if cfg is not None:
            init_colors = cfg.subtitle_colors
            init_layout = cfg.subtitle_layout
        else:
            env_colors = load_overlay_colors_from_env()
            env_layout = load_overlay_layout_from_env()
            saved_colors = saved.get("subtitle_colors")
            if isinstance(saved_colors, dict):
                try:
                    init_colors = OverlayColors(
                        page_bg=str(saved_colors.get("page_bg", env_colors.page_bg)),
                        card_bg=str(saved_colors.get("card_bg", env_colors.card_bg)),
                        card_border=str(saved_colors.get("card_border", env_colors.card_border)),
                        en_color=str(saved_colors.get("en_color", env_colors.en_color)),
                        en_interim_color=str(saved_colors.get("en_interim_color", env_colors.en_interim_color)),
                        en_active_color=str(saved_colors.get("en_active_color", env_colors.en_active_color)),
                        fa_color=saved_colors.get("fa_color", env_colors.fa_color),
                        shadow_color=str(saved_colors.get("shadow_color", env_colors.shadow_color)),
                    )
                except ConfigError:
                    init_colors = env_colors
            else:
                init_colors = env_colors

            saved_layout = saved.get("subtitle_layout")
            if isinstance(saved_layout, dict):
                try:
                    init_layout = OverlayLayout(
                        en_align=str(saved_layout.get("en_align", env_layout.en_align)),
                        en_dir=str(saved_layout.get("en_dir", env_layout.en_dir)),
                        fa_align=str(saved_layout.get("fa_align", env_layout.fa_align)),
                        fa_dir=str(saved_layout.get("fa_dir", env_layout.fa_dir)),
                        box_align=str(saved_layout.get("box_align", env_layout.box_align)),
                        en_font_size=int(saved_layout.get("en_font_size", env_layout.en_font_size)),
                        en_guess_font_size=int(saved_layout.get("en_guess_font_size", env_layout.en_guess_font_size)),
                    )
                except ConfigError:
                    init_layout = env_layout
            else:
                init_layout = env_layout
        self._browser_port: int | None = cfg.browser_port if cfg is not None else DEFAULT_BROWSER_PORT
        self._gui_browser_overlay: BrowserOverlayServer | None = None
        if self._browser_port is not None:
            overlay = BrowserOverlayServer(
                host=DEFAULT_BROWSER_HOST,
                port=self._browser_port,
                colors=init_colors,
                layout=init_layout,
            )
            try:
                overlay.start()
                overlay.publish(
                    "",
                    "",
                    translate_enabled=bool(cfg.translate) if cfg is not None else bool(saved.get("translate", False)),
                    english_style=(
                        cfg.browser_en_style
                        if cfg is not None
                        else str(saved.get("browser_en_style") or os.environ.get("BROWSER_EN_STYLE", DEFAULT_BROWSER_EN_STYLE))
                    ),
                    english_max_lines=(
                        cfg.browser_en_lines
                        if cfg is not None
                        else int(saved.get("browser_en_lines") or os.environ.get("BROWSER_EN_LINES", DEFAULT_BROWSER_EN_LINES))
                    ),
                    colors=init_colors,
                    layout=init_layout,
                )
                self._gui_browser_overlay = overlay
                self._browser_port = overlay.port
            except OSError as exc:
                logger.warning(
                    "Unable to pre-bind HTML subtitle overlay server on %s:%s (%s).",
                    DEFAULT_BROWSER_HOST,
                    self._browser_port,
                    exc,
                )

        self.var_device = tk.StringVar(value="")
        self.var_keyterms = tk.StringVar(value=initial_keyterms_file or str(saved.get("keyterms_file", "")))
        self.var_obs_host = tk.StringVar(
            value=cfg.obs_host if cfg else str(saved.get("obs_host") or os.environ.get("OBS_WEBSOCKET_HOST", DEFAULT_OBS_HOST))
        )
        self.var_obs_port = tk.StringVar(
            value=str(cfg.obs_port if cfg else (saved.get("obs_port") or os.environ.get("OBS_WEBSOCKET_PORT", DEFAULT_OBS_PORT)))
        )
        self.var_obs_source = tk.StringVar(
            value=cfg.obs_source if cfg else str(saved.get("obs_source") or os.environ.get("OBS_CAPTION_SOURCE", DEFAULT_OBS_SOURCE))
        )
        self.var_line_width = tk.StringVar(
            value=str(cfg.line_width if cfg else saved.get("line_width", DEFAULT_LINE_WIDTH))
        )
        self.var_hold = tk.StringVar(
            value=str(cfg.hold_seconds if cfg else saved.get("hold_seconds", DEFAULT_HOLD_SECONDS))
        )
        self.var_final_only = tk.BooleanVar(
            value=cfg.final_only if cfg else bool(saved.get("final_only", False))
        )
        self.var_en_style = tk.StringVar(
            value=(
                cfg.browser_en_style
                if cfg
                else str(saved.get("browser_en_style") or os.environ.get("BROWSER_EN_STYLE", DEFAULT_BROWSER_EN_STYLE))
            )
        )
        self.var_en_lines = tk.StringVar(
            value=str(
                cfg.browser_en_lines
                if cfg
                else (saved.get("browser_en_lines") or os.environ.get("BROWSER_EN_LINES", DEFAULT_BROWSER_EN_LINES))
            )
        )

        self.var_color_preset = tk.StringVar(value=match_overlay_color_preset(init_colors))
        self.var_color_page_bg = tk.StringVar(value=init_colors.page_bg)
        self.var_color_card_bg = tk.StringVar(value=init_colors.card_bg)
        self.var_color_card_border = tk.StringVar(value=init_colors.card_border)
        self.var_color_en = tk.StringVar(value=init_colors.en_color)
        self.var_color_en_interim = tk.StringVar(value=init_colors.en_interim_color)
        self.var_color_en_active = tk.StringVar(value=init_colors.en_active_color)
        self.var_color_fa = tk.StringVar(value=init_colors.fa_color or "")
        self.var_color_shadow = tk.StringVar(value=init_colors.shadow_color)
        self.var_en_align = tk.StringVar(value=init_layout.en_align)
        self.var_en_dir = tk.StringVar(value=init_layout.en_dir)
        self.var_fa_align = tk.StringVar(value=init_layout.fa_align)
        self.var_fa_dir = tk.StringVar(value=init_layout.fa_dir)
        self.var_box_align = tk.StringVar(value=init_layout.box_align)
        self.var_en_font_size = tk.StringVar(value=str(init_layout.en_font_size))
        self.var_en_guess_font_size = tk.StringVar(value=str(init_layout.en_guess_font_size))
        self._color_swatches: dict[str, tk.Button] = {}
        self.combo_mode: ttk.Combobox | None = None
        self.entry_fa_source: ttk.Entry | None = None

        self.var_translate = tk.BooleanVar(
            value=cfg.translate if cfg else bool(saved.get("translate", False))
        )
        self.var_translate_model = tk.StringVar(
            value=(
                cfg.translate_model
                if cfg
                else str(saved.get("translate_model") or os.environ.get("OPENROUTER_MODEL", DEFAULT_TRANSLATE_MODEL))
            )
        )
        self.var_translate_mode = tk.StringVar(
            value=cfg.translate_mode if cfg else str(saved.get("translate_mode") or DEFAULT_TRANSLATE_MODE)
        )
        self.var_translate_source = tk.StringVar(
            value=(
                cfg.translate_obs_source
                if cfg
                else str(saved.get("translate_obs_source") or os.environ.get("OBS_TRANSLATION_SOURCE", DEFAULT_TRANSLATE_OBS_SOURCE))
            )
        )
        self.var_translate_width = tk.StringVar(
            value=str(cfg.translate_line_width if cfg else saved.get("translate_line_width", DEFAULT_TRANSLATE_LINE_WIDTH))
        )
        self.var_translate_flow = tk.StringVar(
            value=cfg.translate_flow if cfg else str(saved.get("translate_flow") or DEFAULT_TRANSLATE_FLOW)
        )

        init_proxy = cfg.proxy if cfg is not None else (str(saved.get("proxy", "")).strip() or os.environ.get("PROXY_URL", "").strip() or None)
        if cfg is not None:
            init_proxy_apis = cfg.proxy_apis
        else:
            raw_env_apis = os.environ.get("PROXY_APIS", "").strip()
            try:
                init_proxy_apis = parse_proxy_apis(raw_env_apis or None)
            except ConfigError:
                init_proxy_apis = ("deepgram", "openrouter")
        init_dg_proxy = (
            cfg.deepgram_proxy
            if cfg is not None
            else (str(saved.get("deepgram_proxy", "")).strip() or os.environ.get("DEEPGRAM_PROXY", "").strip() or None)
        )
        init_or_proxy = (
            cfg.openrouter_proxy
            if cfg is not None
            else (str(saved.get("openrouter_proxy", "")).strip() or os.environ.get("OPENROUTER_PROXY", "").strip() or None)
        )

        self.var_proxy = tk.StringVar(value=init_proxy or "")
        self.var_proxy_deepgram = tk.BooleanVar(
            value=(
                ("deepgram" in init_proxy_apis) or bool(init_dg_proxy)
                if cfg is not None or "proxy_deepgram" not in saved
                else bool(saved.get("proxy_deepgram"))
            )
        )
        self.var_proxy_openrouter = tk.BooleanVar(
            value=(
                ("openrouter" in init_proxy_apis) or bool(init_or_proxy)
                if cfg is not None or "proxy_openrouter" not in saved
                else bool(saved.get("proxy_openrouter"))
            )
        )
        self.var_proxy_custom = tk.BooleanVar(
            value=(
                bool(init_dg_proxy or init_or_proxy)
                if cfg is not None or "proxy_custom" not in saved
                else bool(saved.get("proxy_custom"))
            )
        )
        self.var_deepgram_proxy = tk.StringVar(value=init_dg_proxy or "")
        self.var_openrouter_proxy = tk.StringVar(value=init_or_proxy or "")

        self._configure_window_and_styles()
        self._build_layout()
        initial_dev = cfg.device if cfg is not None else (str(saved.get("device", "")).strip() or None)
        self.refresh_devices(initial_device=initial_dev)
        self._refresh_credentials_badge()
        self._update_controls_state()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_after_id = self.root.after(80, self._poll_ui)

    def _configure_window_and_styles(self) -> None:
        self.root.title("Webinar Live Captioner — Control Room")
        self.root.geometry("1120x840")
        self.root.minsize(880, 520)
        self.root.configure(bg=_BG)

        try:
            families = set(tkfont.families(self.root))
        except Exception:
            families = set()
        self._ui_font = pick_font_family(families, _UI_FONT_CANDIDATES, fallback="TkDefaultFont")
        self._fa_font = pick_font_family(families, _PERSIAN_FONT_CANDIDATES, fallback=self._ui_font)
        self._fa_tk_font = tkfont.Font(root=self.root, family=self._fa_font, size=15)
        try:
            windowing = str(self.root.tk.call("tk", "windowingsystem")).lower()
        except Exception:
            windowing = ""
        self._needs_fa_shaping = (windowing == "x11") and (float(tk.TkVersion) < 9.0)

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=_BG, foreground=_TEXT, fieldbackground=_FIELD, bordercolor=_BORDER)
        style.configure("TFrame", background=_BG)
        style.configure("Card.TFrame", background=_CARD, relief="flat")
        style.configure("TLabel", background=_CARD, foreground=_TEXT, font=("TkDefaultFont", 10))
        style.configure("Muted.TLabel", background=_CARD, foreground=_MUTED, font=("TkDefaultFont", 9))
        style.configure("Header.TLabel", background=_BG, foreground=_TEXT, font=("TkDefaultFont", 15, "bold"))
        style.configure("Subheader.TLabel", background=_BG, foreground=_MUTED, font=("TkDefaultFont", 9))
        style.configure("CardTitle.TLabel", background=_CARD, foreground=_TEXT, font=("TkDefaultFont", 10, "bold"))

        style.configure(
            "TEntry",
            fieldbackground=_FIELD,
            foreground=_TEXT,
            insertcolor=_TEXT,
            bordercolor=_BORDER,
            lightcolor=_BORDER,
            darkcolor=_BORDER,
            padding=5,
        )
        style.configure(
            "TCombobox",
            fieldbackground=_FIELD,
            background=_FIELD,
            foreground=_TEXT,
            arrowcolor=_TEXT,
            bordercolor=_BORDER,
            padding=4,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", _FIELD), ("disabled", "#171b23")],
            foreground=[("readonly", _TEXT), ("disabled", _MUTED)],
        )
        style.configure(
            "TCheckbutton",
            background=_CARD,
            foreground=_TEXT,
            font=("TkDefaultFont", 10),
        )
        style.map("TCheckbutton", background=[("active", _CARD)])

        style.configure(
            "Secondary.TButton",
            background=_FIELD,
            foreground=_TEXT,
            bordercolor=_BORDER,
            padding=(7, 5),
            font=("TkDefaultFont", 9, "bold"),
        )
        style.map("Secondary.TButton", background=[("active", "#2e3647"), ("disabled", "#181c24")])

    def _make_card(self, parent: tk.Widget, title: str) -> ttk.Frame:
        outer = tk.Frame(parent, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1, bd=0)
        outer.pack(fill="x", pady=(0, 8))
        header = tk.Label(
            outer,
            text=title,
            bg=_CARD,
            fg=_TEXT,
            font=("TkDefaultFont", 10, "bold"),
            anchor="w",
        )
        header.pack(fill="x", padx=12, pady=(8, 4))
        body = ttk.Frame(outer, style="Card.TFrame")
        body.pack(fill="x", padx=12, pady=(0, 8))
        return body

    def _build_layout(self) -> None:
        container = ttk.Frame(self.root)
        container.pack(fill="both", expand=True, padx=14, pady=12)

        # Header row
        header = ttk.Frame(container)
        header.pack(fill="x", pady=(0, 10))
        title_box = ttk.Frame(header)
        title_box.pack(side="left", fill="x", expand=True)
        ttk.Label(title_box, text="Webinar Live Captioner", style="Header.TLabel").pack(anchor="w")
        subtitle_text = (
            "Deepgram Nova-3  ·  HTML Overlay + OBS Legacy  ·  OpenRouter Persian"
            if self._obs_legacy_support
            else "Deepgram Nova-3  ·  HTML Subtitle Overlay  ·  OpenRouter Persian"
        )
        ttk.Label(
            title_box,
            text=subtitle_text,
            style="Subheader.TLabel",
        ).pack(anchor="w")

        self._badge_creds = tk.Label(
            header,
            text="Keys: checking...",
            bg=_CARD,
            fg=_MUTED,
            padx=10,
            pady=5,
            font=("TkDefaultFont", 9, "bold"),
            highlightbackground=_BORDER,
            highlightthickness=1,
        )
        self._badge_creds.pack(side="right", padx=(8, 0))

        self._badge_dropped = tk.Label(
            header,
            text="Dropped: 0",
            bg=_CARD,
            fg=_MUTED,
            padx=10,
            pady=5,
            font=("TkDefaultFont", 9, "bold"),
            highlightbackground=_BORDER,
            highlightthickness=1,
        )
        self._badge_dropped.pack(side="right")

        # Status strip
        status_row = ttk.Frame(container)
        status_row.pack(fill="x", pady=(0, 12))
        self._status_pills: dict[str, tuple[tk.Label, tk.Label]] = {}
        pill_specs = [
            ("capture", "Capture"),
            ("deepgram", "Deepgram"),
            ("overlay", "HTML Overlay"),
        ]
        if self._obs_legacy_support:
            pill_specs.append(("obs", "OBS Legacy"))
        pill_specs.append(("translator", "Translator"))
        for idx, (key, title) in enumerate(pill_specs):
            pill = tk.Frame(status_row, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
            pill.pack(side="left", fill="x", expand=True, padx=(0 if idx == 0 else 8, 0))
            tk.Label(pill, text=title, bg=_CARD, fg=_MUTED, font=("TkDefaultFont", 8, "bold")).pack(
                anchor="w", padx=10, pady=(6, 0)
            )
            val_row = tk.Frame(pill, bg=_CARD)
            val_row.pack(fill="x", padx=10, pady=(2, 7))
            dot = tk.Label(val_row, text="●", bg=_CARD, fg=_MUTED, font=("TkDefaultFont", 10))
            dot.pack(side="left")
            lbl = tk.Label(val_row, text="Idle", bg=_CARD, fg=_TEXT, font=("TkDefaultFont", 9, "bold"))
            lbl.pack(side="left", padx=(5, 0))
            self._status_pills[key] = (dot, lbl)

        if self._gui_browser_overlay is not None and self._gui_browser_overlay.is_running:
            self._set_pill("overlay", _GREEN, f"Port {self._browser_port}")
        else:
            self._set_pill("overlay", _MUTED, "Off")

        # Two-column workspace
        panes = ttk.Frame(container)
        panes.pack(fill="both", expand=True)
        panes.columnconfigure(0, weight=5, minsize=460)
        panes.columnconfigure(1, weight=6, minsize=360)
        panes.rowconfigure(0, weight=1)

        left_col = ttk.Frame(panes)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left_col.columnconfigure(0, weight=1)
        left_col.rowconfigure(0, weight=1)
        left_col.rowconfigure(1, weight=0)

        left_scroll_host = ttk.Frame(left_col)
        left_scroll_host.grid(row=0, column=0, sticky="nsew")
        left_scroll_host.columnconfigure(0, weight=1)
        left_scroll_host.rowconfigure(0, weight=1)

        self._left_canvas = tk.Canvas(
            left_scroll_host, bg=_BG, width=400, height=100, highlightthickness=0, bd=0
        )
        self._left_canvas.grid(row=0, column=0, sticky="nsew")
        self._left_scrollbar = ttk.Scrollbar(
            left_scroll_host, orient="vertical", command=self._left_canvas.yview
        )
        self._left_scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 0))
        self._left_canvas.configure(yscrollcommand=self._left_scrollbar.set)

        left_cards = ttk.Frame(self._left_canvas)
        self._left_cards_window = self._left_canvas.create_window((0, 0), window=left_cards, anchor="nw")

        def _sync_left_scroll(_event: tk.Event | None = None) -> None:
            self._left_canvas.configure(scrollregion=self._left_canvas.bbox("all"))
            req_h = left_cards.winfo_reqheight()
            vis_h = self._left_canvas.winfo_height()
            if vis_h > 1 and req_h > vis_h:
                self._left_scrollbar.grid()
            else:
                self._left_scrollbar.grid_remove()
                self._left_canvas.yview_moveto(0.0)

        def _on_canvas_configure(event: tk.Event) -> None:
            self._left_canvas.itemconfigure(self._left_cards_window, width=event.width)
            _sync_left_scroll()

        def _on_left_wheel(event: tk.Event) -> str:
            if left_cards.winfo_reqheight() <= self._left_canvas.winfo_height():
                return ""
            if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
                self._left_canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5 or getattr(event, "delta", 0) < 0:
                self._left_canvas.yview_scroll(1, "units")
            return "break"

        left_cards.bind("<Configure>", _sync_left_scroll)
        self._left_canvas.bind("<Configure>", _on_canvas_configure)
        self._left_canvas.bind(
            "<Enter>",
            lambda _e: (
                self.root.bind_all("<MouseWheel>", _on_left_wheel),
                self.root.bind_all("<Button-4>", _on_left_wheel),
                self.root.bind_all("<Button-5>", _on_left_wheel),
            ),
        )
        self._left_canvas.bind(
            "<Leave>",
            lambda _e: (
                self.root.unbind_all("<MouseWheel>"),
                self.root.unbind_all("<Button-4>"),
                self.root.unbind_all("<Button-5>"),
            ),
        )

        right_col = ttk.Frame(panes)
        right_col.grid(row=0, column=1, sticky="nsew")

        # --- Left Card 1: Audio & Glossary ---
        audio_card = self._make_card(left_cards, "Audio Input & Keyterms")
        audio_card.columnconfigure(1, weight=1)

        ttk.Label(audio_card, text="Device").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 8))
        dev_row = ttk.Frame(audio_card, style="Card.TFrame")
        dev_row.grid(row=0, column=1, sticky="ew", pady=4)
        dev_row.columnconfigure(0, weight=1)
        self.combo_device = ttk.Combobox(dev_row, textvariable=self.var_device, state="normal")
        self.combo_device.grid(row=0, column=0, sticky="ew")
        self.btn_refresh_devices = ttk.Button(
            dev_row, text="Refresh", style="Secondary.TButton", command=self.refresh_devices
        )
        self.btn_refresh_devices.grid(row=0, column=1, padx=(6, 0))

        ttk.Label(audio_card, text="Keyterms").grid(row=1, column=0, sticky="w", pady=4, padx=(0, 8))
        kt_row = ttk.Frame(audio_card, style="Card.TFrame")
        kt_row.grid(row=1, column=1, sticky="ew", pady=4)
        kt_row.columnconfigure(0, weight=1)
        self.entry_keyterms = ttk.Entry(kt_row, textvariable=self.var_keyterms)
        self.entry_keyterms.grid(row=0, column=0, sticky="ew")
        self.btn_browse_keyterms = ttk.Button(
            kt_row, text="Browse...", style="Secondary.TButton", command=self._browse_keyterms
        )
        self.btn_browse_keyterms.grid(row=0, column=1, padx=(6, 0))

        ttk.Label(audio_card, text="Level").grid(row=2, column=0, sticky="w", pady=(8, 2), padx=(0, 8))
        meter_row = ttk.Frame(audio_card, style="Card.TFrame")
        meter_row.grid(row=2, column=1, sticky="ew", pady=(8, 2))
        meter_row.columnconfigure(0, weight=1)
        self.meter_canvas = tk.Canvas(
            meter_row,
            width=100,
            height=18,
            bg=_MONITOR,
            highlightbackground=_BORDER,
            highlightthickness=1,
            bd=0,
        )
        self.meter_canvas.grid(row=0, column=0, sticky="ew")
        self.lbl_meter_db = ttk.Label(meter_row, text="-96.0 dBFS", style="Muted.TLabel", width=11, anchor="e")
        self.lbl_meter_db.grid(row=0, column=1, padx=(8, 0))

        self.btn_check_meter = ttk.Button(
            audio_card,
            text=(
                "Check Device & OBS (Private Meter)"
                if self._obs_legacy_support
                else "Check Audio (Private Meter)"
            ),
            style="Secondary.TButton",
            command=self.toggle_check_meter,
        )
        self.btn_check_meter.grid(row=3, column=1, sticky="ew", pady=(8, 2))

        # --- Left Card 2: English Captions & HTML Overlay ---
        en_card = self._make_card(left_cards, "English Captions & HTML Overlay")
        en_card.columnconfigure(1, weight=1)
        en_card.columnconfigure(3, weight=1)

        ttk.Label(en_card, text="Width").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(en_card, textvariable=self.var_line_width, width=8).grid(
            row=0, column=1, sticky="ew", pady=4, padx=(0, 10)
        )
        ttk.Label(en_card, text="Hold (s)").grid(row=0, column=2, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(en_card, textvariable=self.var_hold, width=8).grid(row=0, column=3, sticky="ew", pady=4)

        self.chk_final_only = ttk.Checkbutton(
            en_card,
            text="Finalized segments only (disable live interim text)",
            variable=self.var_final_only,
        )
        self.chk_final_only.grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 2))

        ttk.Label(en_card, text="EN Style").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 8))
        self.combo_en_style = ttk.Combobox(
            en_card,
            textvariable=self.var_en_style,
            values=ENGLISH_OVERLAY_STYLES,
            state="readonly",
            width=12,
        )
        self.combo_en_style.grid(row=2, column=1, sticky="ew", pady=4, padx=(0, 10))
        self.combo_en_style.bind("<<ComboboxSelected>>", self._on_en_browser_changed)
        ttk.Label(en_card, text="Lines").grid(row=2, column=2, sticky="w", pady=4, padx=(0, 8))
        self.entry_en_lines = ttk.Entry(en_card, textvariable=self.var_en_lines, width=6)
        self.entry_en_lines.grid(row=2, column=3, sticky="ew", pady=4)
        self.entry_en_lines.bind("<Return>", self._on_en_browser_changed)
        self.entry_en_lines.bind("<FocusOut>", self._on_en_browser_changed)

        browser_port = self._browser_port if self._browser_port is not None else DEFAULT_BROWSER_PORT
        self._browser_dual_url = f"http://127.0.0.1:{browser_port}/"
        self._browser_en_url = f"http://127.0.0.1:{browser_port}/en"
        self._browser_fa_url = f"http://127.0.0.1:{browser_port}/fa"
        ttk.Label(en_card, text="URLs").grid(row=3, column=0, sticky="w", pady=(4, 0), padx=(0, 8))
        url_row = ttk.Frame(en_card, style="Card.TFrame")
        url_row.grid(row=3, column=1, columnspan=3, sticky="ew", pady=(4, 0))
        url_row.columnconfigure(0, weight=1)
        ttk.Label(
            url_row,
            text=f"127.0.0.1:{browser_port}" if self._browser_port is not None else "(disabled)",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w")
        copy_state = "normal" if self._browser_port is not None else "disabled"
        ttk.Button(
            url_row,
            text="Dual",
            style="Secondary.TButton",
            state=copy_state,
            command=lambda: self._copy_url(self._browser_dual_url),
        ).grid(row=0, column=1, padx=(4, 2))
        ttk.Button(
            url_row,
            text="EN",
            style="Secondary.TButton",
            state=copy_state,
            command=lambda: self._copy_url(self._browser_en_url),
        ).grid(row=0, column=2, padx=2)
        ttk.Button(
            url_row,
            text="FA",
            style="Secondary.TButton",
            state=copy_state,
            command=lambda: self._copy_url(self._browser_fa_url),
        ).grid(row=0, column=3, padx=(2, 0))

        # --- Left Card 3: HTML Subtitle Text Layout ---
        layout_card = self._make_card(left_cards, "HTML Subtitle Text Layout")
        layout_card.columnconfigure(1, weight=1)
        layout_card.columnconfigure(3, weight=1)

        ttk.Label(layout_card, text="EN Align").grid(row=0, column=0, sticky="w", pady=3, padx=(0, 6))
        self.combo_en_align = ttk.Combobox(
            layout_card,
            textvariable=self.var_en_align,
            values=SUBTITLE_TEXT_ALIGNS,
            state="readonly",
            width=10,
        )
        self.combo_en_align.grid(row=0, column=1, sticky="ew", pady=3, padx=(0, 10))
        self.combo_en_align.bind("<<ComboboxSelected>>", self._on_layout_changed)

        ttk.Label(layout_card, text="EN Dir").grid(row=0, column=2, sticky="w", pady=3, padx=(0, 6))
        self.combo_en_dir = ttk.Combobox(
            layout_card,
            textvariable=self.var_en_dir,
            values=SUBTITLE_TEXT_DIRS,
            state="readonly",
            width=8,
        )
        self.combo_en_dir.grid(row=0, column=3, sticky="ew", pady=3)
        self.combo_en_dir.bind("<<ComboboxSelected>>", self._on_layout_changed)

        ttk.Label(layout_card, text="FA Align").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 6))
        self.combo_fa_align = ttk.Combobox(
            layout_card,
            textvariable=self.var_fa_align,
            values=SUBTITLE_TEXT_ALIGNS,
            state="readonly",
            width=10,
        )
        self.combo_fa_align.grid(row=1, column=1, sticky="ew", pady=3, padx=(0, 10))
        self.combo_fa_align.bind("<<ComboboxSelected>>", self._on_layout_changed)

        ttk.Label(layout_card, text="FA Dir").grid(row=1, column=2, sticky="w", pady=3, padx=(0, 6))
        self.combo_fa_dir = ttk.Combobox(
            layout_card,
            textvariable=self.var_fa_dir,
            values=SUBTITLE_TEXT_DIRS,
            state="readonly",
            width=8,
        )
        self.combo_fa_dir.grid(row=1, column=3, sticky="ew", pady=3)
        self.combo_fa_dir.bind("<<ComboboxSelected>>", self._on_layout_changed)

        ttk.Label(layout_card, text="Text px").grid(row=2, column=0, sticky="w", pady=3, padx=(0, 6))
        self.entry_en_font_size = ttk.Entry(layout_card, textvariable=self.var_en_font_size, width=8)
        self.entry_en_font_size.grid(row=2, column=1, sticky="ew", pady=3, padx=(0, 10))
        self.entry_en_font_size.bind("<Return>", self._on_layout_changed)
        self.entry_en_font_size.bind("<FocusOut>", self._on_layout_changed)

        ttk.Label(layout_card, text="Guess px").grid(row=2, column=2, sticky="w", pady=3, padx=(0, 6))
        self.entry_en_guess_font_size = ttk.Entry(layout_card, textvariable=self.var_en_guess_font_size, width=8)
        self.entry_en_guess_font_size.grid(row=2, column=3, sticky="ew", pady=3)
        self.entry_en_guess_font_size.bind("<Return>", self._on_layout_changed)
        self.entry_en_guess_font_size.bind("<FocusOut>", self._on_layout_changed)

        ttk.Label(layout_card, text="Box Pos").grid(row=3, column=0, sticky="w", pady=3, padx=(0, 6))
        self.combo_box_align = ttk.Combobox(
            layout_card,
            textvariable=self.var_box_align,
            values=SUBTITLE_BOX_ALIGNS,
            state="readonly",
            width=10,
        )
        self.combo_box_align.grid(row=3, column=1, sticky="ew", pady=3, padx=(0, 10))
        self.combo_box_align.bind("<<ComboboxSelected>>", self._on_layout_changed)

        ttk.Button(
            layout_card,
            text="Reset Layout",
            style="Secondary.TButton",
            command=self._reset_layout,
        ).grid(row=3, column=2, columnspan=2, sticky="ew", pady=3)

        ttk.Label(
            layout_card,
            text="Applies live via SSE (align, direction, font px 12–96)",
            style="Muted.TLabel",
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=(3, 0))

        # --- Left Card 4: HTML Subtitle Colors ---
        color_card = self._make_card(left_cards, "HTML Subtitle Colors")
        color_card.columnconfigure(1, weight=1)
        color_card.columnconfigure(3, weight=1)

        ttk.Label(color_card, text="Preset").grid(row=0, column=0, sticky="w", pady=3, padx=(0, 6))
        preset_row = ttk.Frame(color_card, style="Card.TFrame")
        preset_row.grid(row=0, column=1, columnspan=3, sticky="ew", pady=3)
        preset_row.columnconfigure(0, weight=1)
        self.combo_color_preset = ttk.Combobox(
            preset_row,
            textvariable=self.var_color_preset,
            values=(*OVERLAY_COLOR_PRESET_NAMES, "custom"),
            state="readonly",
            width=14,
        )
        self.combo_color_preset.grid(row=0, column=0, sticky="ew")
        self.combo_color_preset.bind("<<ComboboxSelected>>", self._on_color_preset_selected)
        ttk.Button(
            preset_row,
            text="Reset",
            style="Secondary.TButton",
            command=self._reset_colors,
        ).grid(row=0, column=1, padx=(6, 0))

        self._color_field_specs: tuple[tuple[str, str, tk.StringVar, bool], ...] = (
            ("en_color", "EN Text", self.var_color_en, False),
            ("fa_color", "FA Text", self.var_color_fa, False),
            ("en_interim_color", "Interim", self.var_color_en_interim, False),
            ("en_active_color", "Active", self.var_color_en_active, False),
            ("card_bg", "Card BG", self.var_color_card_bg, True),
            ("card_border", "Border", self.var_color_card_border, True),
            ("page_bg", "Page BG", self.var_color_page_bg, False),
            ("shadow_color", "Shadow", self.var_color_shadow, True),
        )
        self._color_entries: dict[str, ttk.Entry] = {}
        for idx, (key, label, var, preserve_alpha) in enumerate(self._color_field_specs):
            row_idx = 1 + (idx // 2)
            col_base = 0 if (idx % 2 == 0) else 2
            pad_right = (0, 8) if col_base == 0 else (0, 0)
            ttk.Label(color_card, text=label).grid(
                row=row_idx, column=col_base, sticky="w", pady=3, padx=(0, 6)
            )
            cell = ttk.Frame(color_card, style="Card.TFrame")
            cell.grid(row=row_idx, column=col_base + 1, sticky="ew", pady=3, padx=pad_right)
            cell.columnconfigure(1, weight=1)
            swatch = tk.Button(
                cell,
                text="",
                width=2,
                relief="flat",
                bd=0,
                highlightbackground=_BORDER,
                highlightthickness=1,
                cursor="hand2",
                command=lambda k=key, lbl=label, v=var, pa=preserve_alpha: self._pick_color(k, lbl, v, pa),
            )
            swatch.grid(row=0, column=0, padx=(0, 4), sticky="ns")
            entry = ttk.Entry(cell, textvariable=var, width=9)
            entry.grid(row=0, column=1, sticky="ew")
            entry.bind("<Return>", self._on_colors_changed)
            entry.bind("<FocusOut>", self._on_colors_changed)
            self._color_swatches[key] = swatch
            self._color_entries[key] = entry

        self.lbl_color_status = ttk.Label(
            color_card,
            text="Applies live via SSE (hex, rgba, transparent; empty FA = auto)",
            style="Muted.TLabel",
        )
        self.lbl_color_status.grid(row=5, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self._refresh_color_swatches()

        # --- Left Card 4: Persian Translation ---
        tr_card = self._make_card(left_cards, "Persian Translation (OpenRouter)")
        tr_card.columnconfigure(1, weight=1)
        tr_card.columnconfigure(3, weight=1)

        self.chk_translate = ttk.Checkbutton(
            tr_card,
            text="Enable simultaneous English → Persian captions",
            variable=self.var_translate,
            command=self._update_controls_state,
        )
        self.chk_translate.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))

        ttk.Label(tr_card, text="Model").grid(row=1, column=0, sticky="w", pady=4, padx=(0, 8))
        self.combo_model = ttk.Combobox(
            tr_card,
            textvariable=self.var_translate_model,
            values=RECOMMENDED_TRANSLATE_MODELS,
            state="normal",
        )
        self.combo_model.grid(row=1, column=1, columnspan=3, sticky="ew", pady=4)

        ttk.Label(tr_card, text="FA Width").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 8))
        self.entry_fa_width = ttk.Entry(tr_card, textvariable=self.var_translate_width, width=8)
        self.entry_fa_width.grid(row=2, column=1, sticky="ew", pady=4, padx=(0, 10))
        ttk.Label(tr_card, text="Flow").grid(row=2, column=2, sticky="w", pady=4, padx=(0, 8))
        self.combo_flow = ttk.Combobox(
            tr_card,
            textvariable=self.var_translate_flow,
            values=("stream", "sentence"),
            state="readonly",
            width=9,
        )
        self.combo_flow.grid(row=2, column=3, sticky="ew", pady=4)

        if self._obs_legacy_support:
            ttk.Label(tr_card, text="OBS Mode").grid(row=3, column=0, sticky="w", pady=4, padx=(0, 8))
            self.combo_mode = ttk.Combobox(
                tr_card,
                textvariable=self.var_translate_mode,
                values=("auto", "browser", "separate", "combined"),
                state="readonly",
                width=11,
            )
            self.combo_mode.grid(row=3, column=1, sticky="ew", pady=4, padx=(0, 10))
            ttk.Label(tr_card, text="FA Source").grid(row=3, column=2, sticky="w", pady=4, padx=(0, 8))
            self.entry_fa_source = ttk.Entry(tr_card, textvariable=self.var_translate_source, width=12)
            self.entry_fa_source.grid(row=3, column=3, sticky="ew", pady=4)

        # --- Optional Legacy OBS Card (only shown when OBS_LEGACY_SUPPORT=true) ---
        if self._obs_legacy_support:
            obs_card = self._make_card(left_cards, "OBS WebSocket (Legacy)")
            obs_card.columnconfigure(1, weight=1)
            obs_card.columnconfigure(3, weight=1)

            ttk.Label(obs_card, text="OBS Host").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 8))
            ttk.Entry(obs_card, textvariable=self.var_obs_host).grid(
                row=0, column=1, sticky="ew", pady=4, padx=(0, 10)
            )
            ttk.Label(obs_card, text="Port").grid(row=0, column=2, sticky="w", pady=4, padx=(0, 8))
            ttk.Entry(obs_card, textvariable=self.var_obs_port, width=8).grid(row=0, column=3, sticky="ew", pady=4)

            ttk.Label(obs_card, text="EN Source").grid(row=1, column=0, sticky="w", pady=4, padx=(0, 8))
            ttk.Entry(obs_card, textvariable=self.var_obs_source).grid(
                row=1, column=1, columnspan=3, sticky="ew", pady=4
            )

        # --- Left Card 4: Network Proxy ---
        proxy_card = self._make_card(left_cards, "Network Proxy (HTTP / SOCKS5)")
        proxy_card.columnconfigure(1, weight=1)

        ttk.Label(proxy_card, text="Proxy URL").grid(row=0, column=0, sticky="w", pady=3, padx=(0, 8))
        proxy_url_row = ttk.Frame(proxy_card, style="Card.TFrame")
        proxy_url_row.grid(row=0, column=1, sticky="ew", pady=3)
        proxy_url_row.columnconfigure(0, weight=1)
        self.entry_proxy = ttk.Entry(proxy_url_row, textvariable=self.var_proxy)
        self.entry_proxy.grid(row=0, column=0, sticky="ew")
        ttk.Label(proxy_url_row, text="http/socks5", style="Muted.TLabel").grid(
            row=0, column=1, padx=(8, 0), sticky="e"
        )

        ttk.Label(proxy_card, text="Use For").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        proxy_api_row = ttk.Frame(proxy_card, style="Card.TFrame")
        proxy_api_row.grid(row=1, column=1, sticky="ew", pady=3)
        self.chk_proxy_deepgram = ttk.Checkbutton(
            proxy_api_row,
            text="Deepgram",
            variable=self.var_proxy_deepgram,
            command=self._update_controls_state,
        )
        self.chk_proxy_deepgram.pack(side="left", padx=(0, 12))
        self.chk_proxy_openrouter = ttk.Checkbutton(
            proxy_api_row,
            text="OpenRouter",
            variable=self.var_proxy_openrouter,
            command=self._update_controls_state,
        )
        self.chk_proxy_openrouter.pack(side="left", padx=(0, 12))
        self.chk_proxy_custom = ttk.Checkbutton(
            proxy_api_row,
            text="Per-API",
            variable=self.var_proxy_custom,
            command=self._update_controls_state,
        )
        self.chk_proxy_custom.pack(side="right")

        self._proxy_overrides_frame = ttk.Frame(proxy_card, style="Card.TFrame")
        self._proxy_overrides_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        self._proxy_overrides_frame.columnconfigure(1, weight=1)

        ttk.Label(self._proxy_overrides_frame, text="DG Proxy").grid(row=0, column=0, sticky="w", pady=3, padx=(0, 8))
        self.entry_dg_proxy = ttk.Entry(self._proxy_overrides_frame, textvariable=self.var_deepgram_proxy)
        self.entry_dg_proxy.grid(row=0, column=1, sticky="ew", pady=3)

        ttk.Label(self._proxy_overrides_frame, text="OR Proxy").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        self.entry_or_proxy = ttk.Entry(self._proxy_overrides_frame, textvariable=self.var_openrouter_proxy)
        self.entry_or_proxy.grid(row=1, column=1, sticky="ew", pady=3)

        # --- Left Action Bar (pinned below scrollable cards) ---
        actions = ttk.Frame(left_col)
        actions.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        actions.columnconfigure(0, weight=2)
        actions.columnconfigure(1, weight=1)
        actions.columnconfigure(2, weight=1)

        self.btn_start = tk.Button(
            actions,
            text="▶ Start Live",
            bg=_ACCENT,
            activebackground=_ACCENT_HOVER,
            fg="#ffffff",
            activeforeground="#ffffff",
            disabledforeground="#a6b6d4",
            relief="flat",
            bd=0,
            padx=14,
            pady=10,
            font=("TkDefaultFont", 10, "bold"),
            cursor="hand2",
            command=self.start_live,
        )
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self.btn_stop = tk.Button(
            actions,
            text="■ Stop",
            bg=_RED,
            activebackground="#eb6b77",
            fg="#ffffff",
            activeforeground="#ffffff",
            disabledforeground="#c89298",
            relief="flat",
            bd=0,
            padx=12,
            pady=10,
            font=("TkDefaultFont", 10, "bold"),
            cursor="hand2",
            command=self.stop_live,
        )
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        self.btn_clear = tk.Button(
            actions,
            text="✕ Clear",
            bg=_CLEAR_BTN,
            activebackground="#df913c",
            fg="#ffffff",
            activeforeground="#ffffff",
            disabledforeground="#cab49b",
            relief="flat",
            bd=0,
            padx=12,
            pady=10,
            font=("TkDefaultFont", 10, "bold"),
            cursor="hand2",
            command=self.clear_captions,
        )
        self.btn_clear.grid(row=0, column=2, sticky="ew")

        # --- Right Panel: Live Caption Preview Cards + Console Log ---
        en_preview_frame = tk.Frame(right_col, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        en_preview_frame.pack(fill="x", pady=(0, 10))
        tk.Label(
            en_preview_frame,
            text="Live Preview — English",
            bg=_CARD,
            fg=_MUTED,
            font=("TkDefaultFont", 9, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(8, 4))
        self.lbl_preview_en = tk.Label(
            en_preview_frame,
            text="(waiting for speech...)",
            bg=_MONITOR,
            fg=_TEXT,
            font=(self._ui_font, 13),
            justify="left",
            anchor="nw",
            padx=12,
            pady=6,
            height=2,
            wraplength=320,
        )
        self.lbl_preview_en.pack(fill="x", padx=10, pady=(0, 8))
        self.lbl_preview_en.bind(
            "<Configure>",
            lambda e: self.lbl_preview_en.configure(wraplength=max(200, e.width - 24)),
        )

        fa_preview_frame = tk.Frame(right_col, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        fa_preview_frame.pack(fill="x", pady=(0, 10))
        fa_badge = shape_persian_for_obs_ft2("فارسی") if self._needs_fa_shaping else "فارسی"
        tk.Label(
            fa_preview_frame,
            text=f"Live Preview — Persian ({fa_badge})",
            bg=_CARD,
            fg=_MUTED,
            font=(self._ui_font, 9, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(8, 4))
        self.lbl_preview_fa = tk.Label(
            fa_preview_frame,
            text="(translation off)",
            bg=_MONITOR,
            fg=_MUTED,
            font=self._fa_tk_font,
            justify="right",
            anchor="ne",
            padx=12,
            pady=6,
            height=3,
            wraplength=0 if self._needs_fa_shaping else 320,
        )
        self.lbl_preview_fa.pack(fill="x", padx=10, pady=(0, 8))
        self.lbl_preview_fa.bind("<Configure>", self._on_fa_preview_configure)
        self._apply_preview_layout(self._read_overlay_layout())

        log_frame = tk.Frame(right_col, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        log_frame.pack(fill="both", expand=True)
        log_head = tk.Frame(log_frame, bg=_CARD)
        log_head.pack(fill="x", padx=12, pady=(8, 4))
        tk.Label(
            log_head,
            text="Operator Console Log",
            bg=_CARD,
            fg=_TEXT,
            font=("TkDefaultFont", 10, "bold"),
        ).pack(side="left")
        ttk.Button(log_head, text="Clear Log", style="Secondary.TButton", command=self._clear_log).pack(
            side="right"
        )

        log_body = tk.Frame(log_frame, bg=_CARD)
        log_body.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.txt_log = tk.Text(
            log_body,
            bg=_MONITOR,
            fg="#cdd6e6",
            insertbackground=_TEXT,
            relief="flat",
            bd=0,
            width=36,
            height=6,
            padx=8,
            pady=8,
            wrap="word",
            state="disabled",
            font=("TkFixedFont", 9),
        )
        scroll = ttk.Scrollbar(log_body, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _set_pill(self, key: str, color: str, text: str) -> None:
        if key not in self._status_pills:
            return
        dot, lbl = self._status_pills[key]
        dot.configure(fg=color)
        lbl.configure(text=text)

    def _refresh_credentials_badge(self) -> None:
        creds = credential_status_summary()
        dg = "✓" if creds["deepgram"] else "✗"
        or_ok = "✓" if creds["openrouter"] else "✗"
        if self._obs_legacy_support:
            obs_ok = "✓" if creds["obs"] else "✗"
            all_req = creds["deepgram"] and creds["obs"] and (not self.var_translate.get() or creds["openrouter"])
            label = f"Keys: DG {dg}  OBS {obs_ok}  OR {or_ok}"
        else:
            all_req = creds["deepgram"] and (not self.var_translate.get() or creds["openrouter"])
            label = f"Keys: DG {dg}  OR {or_ok}"
        self._badge_creds.configure(
            text=label,
            fg=_GREEN if all_req else _AMBER,
        )

    def refresh_devices(self, initial_device: str | int | None = None) -> None:
        try:
            devices = list_all_audio_sources(sd_module=self._sd_module)
        except Exception as exc:
            logger.error("Failed to list audio devices: %s", exc)
            devices = []

        choices = [format_device_choice(d) for d in devices]
        self.combo_device["values"] = choices
        if not choices:
            self.var_device.set("")
            return

        if initial_device is not None and str(initial_device).strip():
            needle = str(initial_device).strip()
            for dev, label in zip(devices, choices):
                if dev.cli_id == needle or needle.lower() in dev.name.lower():
                    self.var_device.set(label)
                    return
            if needle.lower().startswith(("monitor:", "app:", "stream:")):
                self.var_device.set(needle)
                return

        current = self.var_device.get()
        if current in choices:
            return
        self.var_device.set(choices[0])

    def _browse_keyterms(self) -> None:
        selected = filedialog.askopenfilename(
            title="Select Nova-3 Keyterms File",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if selected:
            self.var_keyterms.set(selected)

    def _copy_url(self, url: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        logger.info("Copied HTML subtitle overlay URL: %s", url)

    def _refresh_color_swatches(self) -> None:
        for key, _label, var, _pa in self._color_field_specs:
            swatch = self._color_swatches.get(key)
            if swatch is None:
                continue
            raw = var.get().strip()
            if key == "fa_color" and (not raw or raw.lower() == "auto"):
                swatch.configure(
                    bg=DEFAULT_SUBTITLE_FA_DUAL_COLOR,
                    activebackground=DEFAULT_SUBTITLE_FA_DUAL_COLOR,
                    fg=_MONITOR,
                    text="A",
                )
                continue
            if is_transparent_color(raw):
                swatch.configure(bg=_MONITOR, activebackground=_FIELD, fg=_MUTED, text="∅")
                continue
            tk_hex = css_color_to_tk_hex(raw, fallback=_FIELD)
            swatch.configure(bg=tk_hex, activebackground=tk_hex, fg=_TEXT, text="")

    def _read_overlay_colors(self) -> OverlayColors:
        fa_raw = self.var_color_fa.get().strip()
        return OverlayColors(
            page_bg=self.var_color_page_bg.get(),
            card_bg=self.var_color_card_bg.get(),
            card_border=self.var_color_card_border.get(),
            en_color=self.var_color_en.get(),
            en_interim_color=self.var_color_en_interim.get(),
            en_active_color=self.var_color_en_active.get(),
            fa_color=fa_raw if fa_raw else None,
            shadow_color=self.var_color_shadow.get(),
        )

    def _pick_color(self, key: str, label: str, var: tk.StringVar, preserve_alpha: bool) -> None:
        current = var.get().strip()
        default_hex = DEFAULT_SUBTITLE_FA_DUAL_COLOR if key == "fa_color" else _ACCENT
        initial = css_color_to_tk_hex(current, fallback=default_hex)
        _rgb, chosen_hex = colorchooser.askcolor(
            color=initial,
            title=f"Choose {label} Color",
            parent=self.root,
        )
        if not chosen_hex:
            return
        next_val = apply_hex_preserving_alpha(chosen_hex, current) if preserve_alpha else chosen_hex.lower()
        var.set(next_val)
        self._on_colors_changed()

    def _on_colors_changed(self, _event: tk.Event | None = None) -> None:
        self._refresh_color_swatches()
        try:
            colors = self._read_overlay_colors()
        except ConfigError as exc:
            self.lbl_color_status.configure(text=str(exc), foreground=_AMBER)
            return
        self.lbl_color_status.configure(
            text="Applies live via SSE (hex, rgba, transparent; empty FA = auto)",
            foreground=_MUTED,
        )
        self.var_color_preset.set(match_overlay_color_preset(colors))
        if self._controller is not None and self._controller.is_running:
            self._controller.set_browser_colors(colors)
        elif self._gui_browser_overlay is not None:
            self._gui_browser_overlay.set_colors(colors)

    def _on_color_preset_selected(self, _event: tk.Event | None = None) -> None:
        name = self.var_color_preset.get().strip().lower()
        preset = OVERLAY_COLOR_PRESETS.get(name)
        if preset is None:
            return
        self.var_color_page_bg.set(preset.page_bg)
        self.var_color_card_bg.set(preset.card_bg)
        self.var_color_card_border.set(preset.card_border)
        self.var_color_en.set(preset.en_color)
        self.var_color_en_interim.set(preset.en_interim_color)
        self.var_color_en_active.set(preset.en_active_color)
        self.var_color_fa.set(preset.fa_color or "")
        self.var_color_shadow.set(preset.shadow_color)
        self._on_colors_changed()

    def _reset_colors(self) -> None:
        self.var_color_preset.set("dark")
        self._on_color_preset_selected()

    def _read_overlay_layout(self) -> OverlayLayout:
        try:
            en_fs = int(self.var_en_font_size.get().strip())
        except ValueError as exc:
            raise ConfigError("Text px must be an integer.") from exc
        try:
            guess_fs = int(self.var_en_guess_font_size.get().strip())
        except ValueError as exc:
            raise ConfigError("Guess px must be an integer.") from exc
        return OverlayLayout(
            en_align=self.var_en_align.get() or DEFAULT_SUBTITLE_EN_ALIGN,
            en_dir=self.var_en_dir.get() or DEFAULT_SUBTITLE_EN_DIR,
            fa_align=self.var_fa_align.get() or DEFAULT_SUBTITLE_FA_ALIGN,
            fa_dir=self.var_fa_dir.get() or DEFAULT_SUBTITLE_FA_DIR,
            box_align=self.var_box_align.get() or DEFAULT_SUBTITLE_BOX_ALIGN,
            en_font_size=en_fs,
            en_guess_font_size=guess_fs,
        )

    def _apply_preview_layout(self, layout: OverlayLayout) -> None:
        en_justify, en_anchor = tk_align_for_layout(layout.en_align, layout.en_dir)
        fa_justify, fa_anchor = tk_align_for_layout(layout.fa_align, layout.fa_dir)
        self.lbl_preview_en.configure(justify=en_justify, anchor=en_anchor)
        self.lbl_preview_fa.configure(justify=fa_justify, anchor=fa_anchor)

    def _on_layout_changed(self, _event: tk.Event | None = None) -> None:
        try:
            layout = self._read_overlay_layout()
        except ConfigError:
            return
        self._apply_preview_layout(layout)
        if self._controller is not None and self._controller.is_running:
            self._controller.set_browser_layout(layout)
        elif self._gui_browser_overlay is not None:
            self._gui_browser_overlay.set_layout(layout)

    def _reset_layout(self) -> None:
        self.var_en_align.set(DEFAULT_SUBTITLE_EN_ALIGN)
        self.var_en_dir.set(DEFAULT_SUBTITLE_EN_DIR)
        self.var_fa_align.set(DEFAULT_SUBTITLE_FA_ALIGN)
        self.var_fa_dir.set(DEFAULT_SUBTITLE_FA_DIR)
        self.var_box_align.set(DEFAULT_SUBTITLE_BOX_ALIGN)
        self.var_en_font_size.set(str(DEFAULT_SUBTITLE_EN_FONT_SIZE))
        self.var_en_guess_font_size.set(str(DEFAULT_SUBTITLE_EN_GUESS_FONT_SIZE))
        self._on_layout_changed()

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", line + "\n")
        line_count = int(self.txt_log.index("end-1c").split(".")[0])
        if line_count > 500:
            self.txt_log.delete("1.0", f"{line_count - 500}.0")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _update_controls_state(self) -> None:
        live = (self._controller is not None and self._controller.is_running) or self._starting_live
        meter = self._meter_active
        tr_enabled = self.var_translate.get()

        self.btn_start.configure(state="disabled" if (live or meter) else "normal")
        self.btn_stop.configure(state="normal" if live else "disabled")
        self.btn_clear.configure(state="normal" if (self._controller is not None and self._controller.is_running) else "disabled")
        self.btn_check_meter.configure(
            state="disabled" if live else "normal",
            text=(
                "Stop Private Meter"
                if meter
                else (
                    "Check Device & OBS (Private Meter)"
                    if self._obs_legacy_support
                    else "Check Audio (Private Meter)"
                )
            ),
        )

        tr_state = "normal" if (tr_enabled and not live) else "disabled"
        tr_ro = "readonly" if (tr_enabled and not live) else "disabled"
        self.combo_model.configure(state=tr_state)
        if self.combo_mode is not None:
            self.combo_mode.configure(state=tr_ro)
        self.combo_flow.configure(state=tr_ro)
        self.entry_fa_width.configure(state=tr_state)
        if self.entry_fa_source is not None:
            self.entry_fa_source.configure(state=tr_state)
        self.chk_translate.configure(state="disabled" if live else "normal")

        proxy_state = "disabled" if live else "normal"
        self.entry_proxy.configure(state=proxy_state)
        self.chk_proxy_deepgram.configure(state=proxy_state)
        self.chk_proxy_openrouter.configure(state=proxy_state)
        self.chk_proxy_custom.configure(state=proxy_state)
        if self.var_proxy_custom.get():
            self._proxy_overrides_frame.grid()
        else:
            self._proxy_overrides_frame.grid_remove()
        self.entry_dg_proxy.configure(
            state="normal" if (not live and self.var_proxy_deepgram.get()) else "disabled"
        )
        self.entry_or_proxy.configure(
            state="normal" if (not live and self.var_proxy_openrouter.get()) else "disabled"
        )

        self._refresh_credentials_badge()

        if not tr_enabled and not live:
            self._set_fa_preview("(translation off)", fg=_MUTED)
        elif tr_enabled and not live:
            self._set_fa_preview("(waiting for speech...)", fg=_MUTED)

    def _build_current_config(self) -> CaptionerConfig:
        config = build_config_from_fields(
            device_choice=self.var_device.get(),
            obs_legacy_support=self._obs_legacy_support,
            obs_host=self.var_obs_host.get(),
            obs_port_raw=self.var_obs_port.get(),
            obs_source=self.var_obs_source.get(),
            line_width_raw=self.var_line_width.get(),
            hold_seconds_raw=self.var_hold.get(),
            keyterms_path=self.var_keyterms.get(),
            final_only=self.var_final_only.get(),
            translate=self.var_translate.get(),
            translate_model=self.var_translate_model.get(),
            translate_mode=self.var_translate_mode.get() if self._obs_legacy_support else "browser",
            translate_obs_source=self.var_translate_source.get(),
            translate_line_width_raw=self.var_translate_width.get(),
            translate_flow=self.var_translate_flow.get(),
            browser_port=self._browser_port,
            browser_en_style=self.var_en_style.get(),
            browser_en_lines_raw=self.var_en_lines.get(),
            subtitle_page_bg=self.var_color_page_bg.get(),
            subtitle_card_bg=self.var_color_card_bg.get(),
            subtitle_card_border=self.var_color_card_border.get(),
            subtitle_en_color=self.var_color_en.get(),
            subtitle_en_interim_color=self.var_color_en_interim.get(),
            subtitle_en_active_color=self.var_color_en_active.get(),
            subtitle_fa_color=self.var_color_fa.get(),
            subtitle_shadow_color=self.var_color_shadow.get(),
            subtitle_en_align=self.var_en_align.get(),
            subtitle_en_dir=self.var_en_dir.get(),
            subtitle_fa_align=self.var_fa_align.get(),
            subtitle_fa_dir=self.var_fa_dir.get(),
            subtitle_box_align=self.var_box_align.get(),
            subtitle_en_font_size_raw=self.var_en_font_size.get(),
            subtitle_en_guess_font_size_raw=self.var_en_guess_font_size.get(),
            proxy_raw=self.var_proxy.get(),
            proxy_deepgram=self.var_proxy_deepgram.get(),
            proxy_openrouter=self.var_proxy_openrouter.get(),
            proxy_custom=self.var_proxy_custom.get(),
            deepgram_proxy_raw=self.var_deepgram_proxy.get(),
            openrouter_proxy_raw=self.var_openrouter_proxy.get(),
        )
        for secret in extract_proxy_secrets((config.proxy, config.deepgram_proxy, config.openrouter_proxy)):
            self._redactor.add_secret(secret)
        return config

    def toggle_check_meter(self) -> None:
        if self._meter_active:
            self._stop_meter()
            return
        try:
            config = self._build_current_config()
        except ConfigError as exc:
            messagebox.showerror("Configuration Error", str(exc))
            return

        self._meter_active = True
        self._set_pill("capture", _AMBER, "Checking...")
        self._update_controls_state()

        def worker() -> None:
            try:
                preflight = run_preflight(
                    config,
                    require_deepgram=False,
                    require_openrouter=config.translate,
                    sd_module=self._sd_module,
                    obs_transport_factory=self._obs_transport_factory,
                )
            except Exception as exc:
                self._ui_queue.put(("meter_error", str(exc)))
                return

            if preflight.obs_source_info is not None:
                logger.info(
                    "Check OK: [%s] %s (%d Hz, mono linear16) -> OBS '%s' (%s)",
                    preflight.device.cli_id,
                    preflight.device.name,
                    preflight.sample_rate,
                    preflight.obs_source_info.name,
                    preflight.obs_source_info.input_kind,
                )
            else:
                logger.info(
                    "Check OK: [%s] %s (%d Hz, mono linear16) -> HTML overlay",
                    preflight.device.cli_id,
                    preflight.device.name,
                    preflight.sample_rate,
                )
            if config.translate:
                if preflight.effective_translate_mode == "browser" and config.browser_port is not None:
                    fa_target = f"http://127.0.0.1:{config.browser_port}/fa"
                elif preflight.obs_translation_source_info is not None:
                    fa_target = preflight.obs_translation_source_info.name
                elif preflight.obs_source_info is not None:
                    fa_target = config.obs_source
                else:
                    fa_target = "local preview"
                logger.info(
                    "Translation check OK: model=%s, mode=%s, target='%s'",
                    config.translate_model,
                    preflight.effective_translate_mode,
                    fa_target,
                )

            def on_level(rms_db: float, peak_db: float) -> None:
                with self._meter_lock:
                    self._meter_rms = rms_db
                    self._meter_peak = max(self._meter_peak * 0.85 + peak_db * 0.15, peak_db)

            capture = create_audio_capture(
                device=preflight.device,
                sample_rate=preflight.sample_rate,
                block_ms=config.block_ms,
                sd_module=self._sd_module,
                on_level=on_level,
            )
            self._meter_obs_transport = preflight.obs_transport
            self._meter_capture = capture
            try:
                capture.start()
            except Exception as exc:
                if preflight.obs_transport is not None:
                    preflight.obs_transport.close()
                self._meter_obs_transport = None
                self._meter_capture = None
                self._ui_queue.put(("meter_error", str(exc)))
                return

            self._ui_queue.put(("meter_started", preflight.effective_translate_mode))

        threading.Thread(target=worker, name="gui-check-meter", daemon=True).start()

    def _stop_meter(self) -> None:
        capture = self._meter_capture
        self._meter_capture = None
        if capture is not None:
            try:
                capture.stop()
            except Exception:
                pass
        transport = self._meter_obs_transport
        self._meter_obs_transport = None
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        self._meter_active = False
        with self._meter_lock:
            self._meter_rms = -96.0
            self._meter_peak = -96.0
        self._draw_meter(-96.0)
        if not (self._controller and self._controller.is_running):
            self._set_pill("capture", _MUTED, "Idle")
            self._set_pill("obs", _MUTED, "Disconnected")
        self._update_controls_state()

    def _draw_meter(self, rms_db: float) -> None:
        self.meter_canvas.delete("all")
        w = max(10, self.meter_canvas.winfo_width())
        h = max(8, self.meter_canvas.winfo_height())
        frac = max(0.0, min(1.0, (rms_db + 60.0) / 60.0))
        fill_w = int(round(w * frac))
        if fill_w > 0:
            color = _GREEN if rms_db < -12.0 else (_AMBER if rms_db < -3.0 else _RED)
            self.meter_canvas.create_rectangle(0, 0, fill_w, h, fill=color, width=0)
        self.lbl_meter_db.configure(text=f"{rms_db:5.1f} dBFS")

    def start_live(self) -> None:
        if self._starting_live or (self._controller is not None and self._controller.is_running):
            return
        if self._meter_active:
            self._stop_meter()

        try:
            config = self._build_current_config()
        except ConfigError as exc:
            messagebox.showerror("Configuration Error", str(exc))
            return

        self._starting_live = True
        self._set_pill("capture", _AMBER, "Starting...")
        self._update_controls_state()

        controller = LiveSessionController(
            config,
            sd_module=self._sd_module,
            obs_transport_factory=self._obs_transport_factory,
            deepgram_connector_factory=self._deepgram_connector_factory,
            translator_factory=self._translator_factory,
            on_fatal_error=lambda exc: self._ui_queue.put(("live_fatal", str(exc))),
            browser_overlay=self._gui_browser_overlay,
        )
        self._controller = controller

        def worker() -> None:
            try:
                preflight = controller.start()
                self._ui_queue.put(("live_started", preflight))
            except Exception as exc:
                self._ui_queue.put(("live_start_error", str(exc)))

        threading.Thread(target=worker, name="gui-start-live", daemon=True).start()

    def stop_live(self) -> None:
        controller = self._controller
        if controller is None:
            return
        self._set_pill("capture", _AMBER, "Stopping...")
        self.btn_stop.configure(state="disabled")
        self.btn_clear.configure(state="disabled")

        def worker() -> None:
            controller.stop()
            self._ui_queue.put(("live_stopped", None))

        threading.Thread(target=worker, name="gui-stop-live", daemon=True).start()

    def _on_en_browser_changed(self, _event: tk.Event | None = None) -> None:
        style = self.var_en_style.get().strip() or DEFAULT_BROWSER_EN_STYLE
        try:
            lines = max(1, min(6, int(self.var_en_lines.get().strip())))
        except ValueError:
            lines = DEFAULT_BROWSER_EN_LINES
        if self._controller is not None and self._controller.is_running:
            self._controller.set_browser_en_options(style=style, lines=lines)
        elif self._gui_browser_overlay is not None:
            self._gui_browser_overlay.publish(
                "",
                "",
                translate_enabled=self.var_translate.get(),
                english_style=style,
                english_max_lines=lines,
            )

    def clear_captions(self) -> None:
        controller = self._controller
        if controller is not None and controller.is_running:
            controller.clear_captions()

    def _set_fa_preview(self, raw_text: str, *, fg: str, width_px: int | None = None) -> None:
        self._fa_raw_text = raw_text
        self._fa_raw_fg = fg
        avail = width_px if width_px is not None else max(0, self.lbl_preview_fa.winfo_width() - 24)
        rendered = format_persian_for_tk(
            raw_text,
            needs_shaping=self._needs_fa_shaping,
            max_width_px=avail if avail > 40 else None,
            measure_fn=self._fa_tk_font.measure,
        )
        self.lbl_preview_fa.configure(text=rendered, fg=fg)

    def _on_fa_preview_configure(self, event: tk.Event) -> None:
        avail = max(200, event.width - 24)
        if not self._needs_fa_shaping:
            self.lbl_preview_fa.configure(wraplength=avail)
            return
        if self._fa_raw_text:
            self._set_fa_preview(self._fa_raw_text, fg=self._fa_raw_fg, width_px=avail)

    def _apply_snapshot(self, snap: SessionSnapshot) -> None:
        if snap.running:
            self._set_pill("capture", _GREEN, "Live")
        elif not self._starting_live and not self._meter_active:
            self._set_pill("capture", _MUTED, "Idle")

        if snap.running:
            self._set_pill("deepgram", _GREEN if snap.deepgram_connected else _AMBER, "Connected" if snap.deepgram_connected else "Reconnecting")
            self._set_pill("obs", _GREEN if snap.obs_connected else _AMBER, "Connected" if snap.obs_connected else "Reconnecting")
        elif not self._meter_active:
            self._set_pill("deepgram", _MUTED, "Disconnected")
            self._set_pill("obs", _MUTED, "Disconnected")

        if snap.translate_mode == "off":
            self._set_pill("translator", _MUTED, "Off")
        elif snap.translator_disabled:
            self._set_pill("translator", _RED, "Disabled (credit/auth)")
        else:
            self._set_pill("translator", _GREEN, f"Active ({snap.translate_mode})")

        self._badge_dropped.configure(
            text=f"Dropped: {snap.dropped_blocks}",
            fg=_AMBER if snap.dropped_blocks > 0 else _MUTED,
        )

        self.lbl_preview_en.configure(
            text=snap.english_text or "(listening...)" if snap.running else "(waiting for speech...)",
            fg=_TEXT if snap.english_text else _MUTED,
        )
        if snap.translate_mode != "off":
            fa_raw = snap.persian_text or "(در حال گوش دادن...)" if snap.running else "(waiting for speech...)"
            self._set_fa_preview(fa_raw, fg=_TEXT if snap.persian_text else _MUTED)

    def _poll_ui(self) -> None:
        if self._closing:
            return

        # Drain redacted log lines
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log(line)

        # Drain background UI notifications
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "meter_error":
                self._stop_meter()
                logger.error("Check failed: %s", payload)
                messagebox.showerror("Preflight Check Failed", str(payload))
            elif kind == "meter_started":
                self._set_pill("capture", _GREEN, "Private Meter")
                self._set_pill("obs", _GREEN, "Verified")
                if payload != "off":
                    self._set_pill("translator", _GREEN, f"Ready ({payload})")
            elif kind == "live_start_error":
                self._starting_live = False
                self._controller = None
                self._set_pill("capture", _RED, "Error")
                self._update_controls_state()
                logger.error("Start failed: %s", payload)
                messagebox.showerror("Cannot Start Live Captioning", str(payload))
            elif kind == "live_started":
                self._starting_live = False
                self._update_controls_state()
                logger.info("Live captioning active.")
            elif kind == "live_fatal":
                logger.error("Fatal runtime error: %s", payload)
                self.stop_live()
                messagebox.showerror("Live Captioner Stopped", str(payload))
            elif kind == "live_stopped":
                self._starting_live = False
                self._controller = None
                self._update_controls_state()
                self._apply_snapshot(
                    SessionSnapshot(
                        running=False,
                        deepgram_connected=False,
                        obs_connected=False,
                        translate_mode="off",
                        translator_disabled=False,
                        dropped_blocks=0,
                        english_text="",
                        persian_text="",
                    )
                )

        # Update meter if private meter is active
        if self._meter_active and self._meter_capture is not None:
            while self._meter_capture.queue.queued_blocks > 0:
                self._meter_capture.queue.pop(timeout=0.0)
            with self._meter_lock:
                rms_db = self._meter_rms
                self._meter_peak = -96.0
            self._draw_meter(rms_db)

        # Tick live session timers & refresh preview
        if self._controller is not None and self._controller.is_running:
            snap = self._controller.tick()
            self._apply_snapshot(snap)

        self._poll_after_id = self.root.after(80, self._poll_ui)

    def _collect_settings_dict(self) -> dict[str, Any]:
        try:
            colors_dict = self._read_overlay_colors().to_dict()
        except ConfigError:
            colors_dict = OverlayColors().to_dict()
        try:
            layout_dict = self._read_overlay_layout().to_dict()
        except ConfigError:
            layout_dict = OverlayLayout().to_dict()
        return {
            "device": parse_device_choice(self.var_device.get()),
            "keyterms_file": self.var_keyterms.get().strip(),
            "obs_host": self.var_obs_host.get().strip(),
            "obs_port": self.var_obs_port.get().strip(),
            "obs_source": self.var_obs_source.get().strip(),
            "line_width": self.var_line_width.get().strip(),
            "hold_seconds": self.var_hold.get().strip(),
            "final_only": bool(self.var_final_only.get()),
            "browser_en_style": self.var_en_style.get().strip(),
            "browser_en_lines": self.var_en_lines.get().strip(),
            "subtitle_colors": colors_dict,
            "subtitle_layout": layout_dict,
            "translate": bool(self.var_translate.get()),
            "translate_model": self.var_translate_model.get().strip(),
            "translate_mode": self.var_translate_mode.get().strip(),
            "translate_obs_source": self.var_translate_source.get().strip(),
            "translate_line_width": self.var_translate_width.get().strip(),
            "translate_flow": self.var_translate_flow.get().strip(),
            "proxy": self.var_proxy.get().strip(),
            "proxy_deepgram": bool(self.var_proxy_deepgram.get()),
            "proxy_openrouter": bool(self.var_proxy_openrouter.get()),
            "proxy_custom": bool(self.var_proxy_custom.get()),
            "deepgram_proxy": self.var_deepgram_proxy.get().strip(),
            "openrouter_proxy": self.var_openrouter_proxy.get().strip(),
        }

    def on_close(self) -> None:
        self._closing = True
        if self._persist_on_close:
            save_gui_settings(self._collect_settings_dict(), self._settings_path)
        try:
            self.root.after_cancel(self._poll_after_id)
        except Exception:
            pass
        if self._meter_active:
            self._stop_meter()
        if self._controller is not None:
            try:
                self._controller.stop()
            except Exception:
                pass
            self._controller = None
        if self._gui_browser_overlay is not None:
            try:
                self._gui_browser_overlay.stop()
            except Exception:
                pass
            self._gui_browser_overlay = None
        logging.getLogger().removeHandler(self._gui_log_handler)
        self.root.destroy()


def launch_gui(
    *,
    initial_config: CaptionerConfig | None = None,
    initial_keyterms_file: str = "",
    verbose: bool = False,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
    deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
    translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
    settings_path: Path | None = None,
) -> int:
    """Create the Tk root window and run the CaptionerApp event loop."""
    root = tk.Tk()
    CaptionerApp(
        root,
        initial_config=initial_config,
        initial_keyterms_file=initial_keyterms_file,
        verbose=verbose,
        sd_module=sd_module,
        obs_transport_factory=obs_transport_factory,
        deepgram_connector_factory=deepgram_connector_factory,
        translator_factory=translator_factory,
        settings_path=settings_path,
    )
    root.mainloop()
    return 0


def main() -> int:
    """Standalone console-script entry point (`captioner-gui`)."""
    load_dotenv_if_present(Path(".env"))
    load_dotenv_if_present(Path("api"), allow_bare_openrouter_key=True)
    try:
        parse_env_bool("OBS_LEGACY_SUPPORT", default=DEFAULT_OBS_LEGACY_SUPPORT)
        load_overlay_colors_from_env()
        load_overlay_layout_from_env()
    except ConfigError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    return launch_gui()
