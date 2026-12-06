"""Modern dark-studio Tkinter GUI for the Deepgram-to-OBS live captioner."""

from __future__ import annotations

import logging
import os
import queue
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Any, Callable

from captioner.audio import (
    AudioCapture,
    AudioDeviceInfo,
    create_audio_capture,
    list_all_audio_sources,
)
from captioner.config import (
    CaptionerConfig,
    ConfigError,
    DEFAULT_BROWSER_PORT,
    DEFAULT_HOLD_SECONDS,
    DEFAULT_LINE_WIDTH,
    DEFAULT_OBS_HOST,
    DEFAULT_OBS_PORT,
    DEFAULT_OBS_SOURCE,
    DEFAULT_TRANSLATE_FLOW,
    DEFAULT_TRANSLATE_LINE_WIDTH,
    DEFAULT_TRANSLATE_MODE,
    DEFAULT_TRANSLATE_MODEL,
    DEFAULT_TRANSLATE_OBS_SOURCE,
    SecretRedactingFilter,
    configure_logging,
    env_secrets,
    load_dotenv_if_present,
    load_keyterms,
)
from captioner.deepgram_client import DeepgramConnector
from captioner.obs_client import OBSTransport
from captioner.runner import LiveSessionController, SessionSnapshot, run_preflight
from captioner.translator import TextTranslator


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


def credential_status_summary() -> dict[str, bool]:
    """Return non-secret boolean presence flags for required/optional credentials."""
    return {
        "deepgram": bool(os.environ.get("DEEPGRAM_API_KEY", "").strip()),
        "obs": bool(os.environ.get("OBS_WEBSOCKET_PASSWORD", "").strip()),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
    }


def build_config_from_fields(
    *,
    device_choice: str,
    obs_host: str,
    obs_port_raw: str,
    obs_source: str,
    line_width_raw: str,
    hold_seconds_raw: str,
    keyterms_path: str,
    final_only: bool,
    translate: bool,
    translate_model: str,
    translate_mode: str,
    translate_obs_source: str,
    translate_line_width_raw: str,
    translate_flow: str = DEFAULT_TRANSLATE_FLOW,
    browser_port: int | None = DEFAULT_BROWSER_PORT,
) -> CaptionerConfig:
    """Validate GUI input fields and build a CaptionerConfig."""
    device = parse_device_choice(device_choice)
    if not device:
        raise ConfigError("Select an audio input device first.")

    host = obs_host.strip() or DEFAULT_OBS_HOST
    source = obs_source.strip() or DEFAULT_OBS_SOURCE

    try:
        obs_port = int(obs_port_raw.strip())
    except ValueError as exc:
        raise ConfigError(f"OBS Port must be an integer (got '{obs_port_raw}').") from exc
    if not (1 <= obs_port <= 65535):
        raise ConfigError(f"OBS Port must be between 1 and 65535 (got {obs_port}).")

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
    flow = translate_flow.strip() or DEFAULT_TRANSLATE_FLOW
    if flow not in ("stream", "sentence"):
        raise ConfigError(f"Invalid translate flow '{flow}'.")

    return CaptionerConfig(
        device=device,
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
    ) -> None:
        self.root = root
        self._sd_module = sd_module
        self._obs_transport_factory = obs_transport_factory
        self._deepgram_connector_factory = deepgram_connector_factory
        self._translator_factory = translator_factory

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
        self._redactor = configure_logging(verbose=verbose)
        self._gui_log_handler = GuiLogHandler(self._log_queue, self._redactor)
        logging.getLogger().addHandler(self._gui_log_handler)

        cfg = initial_config
        self._browser_port: int | None = cfg.browser_port if cfg is not None else DEFAULT_BROWSER_PORT
        self.var_device = tk.StringVar(value="")
        self.var_keyterms = tk.StringVar(value=initial_keyterms_file)
        self.var_obs_host = tk.StringVar(value=cfg.obs_host if cfg else os.environ.get("OBS_WEBSOCKET_HOST", DEFAULT_OBS_HOST))
        self.var_obs_port = tk.StringVar(value=str(cfg.obs_port if cfg else os.environ.get("OBS_WEBSOCKET_PORT", DEFAULT_OBS_PORT)))
        self.var_obs_source = tk.StringVar(value=cfg.obs_source if cfg else os.environ.get("OBS_CAPTION_SOURCE", DEFAULT_OBS_SOURCE))
        self.var_line_width = tk.StringVar(value=str(cfg.line_width if cfg else DEFAULT_LINE_WIDTH))
        self.var_hold = tk.StringVar(value=str(cfg.hold_seconds if cfg else DEFAULT_HOLD_SECONDS))
        self.var_final_only = tk.BooleanVar(value=cfg.final_only if cfg else False)

        self.var_translate = tk.BooleanVar(value=cfg.translate if cfg else False)
        self.var_translate_model = tk.StringVar(
            value=cfg.translate_model if cfg else os.environ.get("OPENROUTER_MODEL", DEFAULT_TRANSLATE_MODEL)
        )
        self.var_translate_mode = tk.StringVar(value=cfg.translate_mode if cfg else DEFAULT_TRANSLATE_MODE)
        self.var_translate_source = tk.StringVar(
            value=cfg.translate_obs_source if cfg else os.environ.get("OBS_TRANSLATION_SOURCE", DEFAULT_TRANSLATE_OBS_SOURCE)
        )
        self.var_translate_width = tk.StringVar(value=str(cfg.translate_line_width if cfg else DEFAULT_TRANSLATE_LINE_WIDTH))
        self.var_translate_flow = tk.StringVar(value=cfg.translate_flow if cfg else DEFAULT_TRANSLATE_FLOW)

        self._configure_window_and_styles()
        self._build_layout()
        self.refresh_devices(initial_device=cfg.device if cfg else None)
        self._refresh_credentials_badge()
        self._update_controls_state()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_after_id = self.root.after(80, self._poll_ui)

    def _configure_window_and_styles(self) -> None:
        self.root.title("Webinar Live Captioner — Control Room")
        self.root.geometry("1080x760")
        self.root.minsize(920, 660)
        self.root.configure(bg=_BG)

        try:
            families = set(tkfont.families(self.root))
        except Exception:
            families = set()
        self._ui_font = pick_font_family(families, _UI_FONT_CANDIDATES, fallback="TkDefaultFont")
        self._fa_font = pick_font_family(families, _PERSIAN_FONT_CANDIDATES, fallback=self._ui_font)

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
            padding=(10, 6),
            font=("TkDefaultFont", 9, "bold"),
        )
        style.map("Secondary.TButton", background=[("active", "#2e3647"), ("disabled", "#181c24")])

    def _make_card(self, parent: tk.Widget, title: str) -> ttk.Frame:
        outer = tk.Frame(parent, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1, bd=0)
        outer.pack(fill="x", pady=(0, 10))
        header = tk.Label(
            outer,
            text=title,
            bg=_CARD,
            fg=_TEXT,
            font=("TkDefaultFont", 10, "bold"),
            anchor="w",
        )
        header.pack(fill="x", padx=12, pady=(10, 6))
        body = ttk.Frame(outer, style="Card.TFrame")
        body.pack(fill="x", padx=12, pady=(0, 10))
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
        ttk.Label(
            title_box,
            text="Deepgram Nova-3  ·  OBS WebSocket v5  ·  OpenRouter Persian",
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
        for idx, (key, title) in enumerate(
            [
                ("capture", "Capture"),
                ("deepgram", "Deepgram"),
                ("obs", "OBS WebSocket"),
                ("translator", "Translator"),
            ]
        ):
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

        # Two-column workspace
        panes = ttk.Frame(container)
        panes.pack(fill="both", expand=True)
        panes.columnconfigure(0, weight=5, minsize=430)
        panes.columnconfigure(1, weight=6, minsize=430)
        panes.rowconfigure(0, weight=1)

        left_col = ttk.Frame(panes)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        right_col = ttk.Frame(panes)
        right_col.grid(row=0, column=1, sticky="nsew")

        # --- Left Card 1: Audio & Glossary ---
        audio_card = self._make_card(left_col, "Audio Input & Keyterms")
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
            text="Check Device & OBS (Private Meter)",
            style="Secondary.TButton",
            command=self.toggle_check_meter,
        )
        self.btn_check_meter.grid(row=3, column=1, sticky="ew", pady=(8, 2))

        # --- Left Card 2: OBS Studio ---
        obs_card = self._make_card(left_col, "OBS WebSocket & English Captions")
        obs_card.columnconfigure(1, weight=1)
        obs_card.columnconfigure(3, weight=1)

        ttk.Label(obs_card, text="OBS Host").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(obs_card, textvariable=self.var_obs_host).grid(row=0, column=1, sticky="ew", pady=4, padx=(0, 10))
        ttk.Label(obs_card, text="Port").grid(row=0, column=2, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(obs_card, textvariable=self.var_obs_port, width=8).grid(row=0, column=3, sticky="ew", pady=4)

        ttk.Label(obs_card, text="EN Source").grid(row=1, column=0, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(obs_card, textvariable=self.var_obs_source).grid(row=1, column=1, columnspan=3, sticky="ew", pady=4)

        ttk.Label(obs_card, text="Width").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(obs_card, textvariable=self.var_line_width, width=8).grid(
            row=2, column=1, sticky="ew", pady=4, padx=(0, 10)
        )
        ttk.Label(obs_card, text="Hold (s)").grid(row=2, column=2, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(obs_card, textvariable=self.var_hold, width=8).grid(row=2, column=3, sticky="ew", pady=4)

        self.chk_final_only = ttk.Checkbutton(
            obs_card,
            text="Finalized segments only (disable live interim text)",
            variable=self.var_final_only,
        )
        self.chk_final_only.grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

        # --- Left Card 3: Persian Translation ---
        tr_card = self._make_card(left_col, "Persian Translation (OpenRouter)")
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

        ttk.Label(tr_card, text="Mode").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 8))
        self.combo_mode = ttk.Combobox(
            tr_card,
            textvariable=self.var_translate_mode,
            values=("auto", "browser", "separate", "combined"),
            state="readonly",
            width=11,
        )
        self.combo_mode.grid(row=2, column=1, sticky="ew", pady=4, padx=(0, 10))
        ttk.Label(tr_card, text="FA Width").grid(row=2, column=2, sticky="w", pady=4, padx=(0, 8))
        self.entry_fa_width = ttk.Entry(tr_card, textvariable=self.var_translate_width, width=8)
        self.entry_fa_width.grid(row=2, column=3, sticky="ew", pady=4)

        ttk.Label(tr_card, text="FA Source").grid(row=3, column=0, sticky="w", pady=4, padx=(0, 8))
        fa_src_row = ttk.Frame(tr_card, style="Card.TFrame")
        fa_src_row.grid(row=3, column=1, columnspan=3, sticky="ew", pady=4)
        fa_src_row.columnconfigure(0, weight=1)
        self.entry_fa_source = ttk.Entry(fa_src_row, textvariable=self.var_translate_source)
        self.entry_fa_source.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ttk.Label(fa_src_row, text="Flow").grid(row=0, column=1, sticky="w", padx=(0, 6))
        self.combo_flow = ttk.Combobox(
            fa_src_row,
            textvariable=self.var_translate_flow,
            values=("stream", "sentence"),
            state="readonly",
            width=9,
        )
        self.combo_flow.grid(row=0, column=2, sticky="e")

        browser_port = self._browser_port if self._browser_port is not None else DEFAULT_BROWSER_PORT
        self._browser_dual_url = f"http://127.0.0.1:{browser_port}/"
        self._browser_fa_url = f"http://127.0.0.1:{browser_port}/fa"
        ttk.Label(tr_card, text="Browser URL").grid(row=4, column=0, sticky="w", pady=(6, 2), padx=(0, 8))
        url_row = ttk.Frame(tr_card, style="Card.TFrame")
        url_row.grid(row=4, column=1, columnspan=3, sticky="ew", pady=(6, 2))
        url_row.columnconfigure(0, weight=1)
        ttk.Label(url_row, text=self._browser_fa_url, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(
            url_row,
            text="Copy FA",
            style="Secondary.TButton",
            command=lambda: self._copy_url(self._browser_fa_url),
        ).grid(row=0, column=1, padx=(6, 4))
        ttk.Button(
            url_row,
            text="Copy Dual",
            style="Secondary.TButton",
            command=lambda: self._copy_url(self._browser_dual_url),
        ).grid(row=0, column=2)

        # --- Left Action Bar ---
        actions = ttk.Frame(left_col)
        actions.pack(fill="x", pady=(4, 0))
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

        # --- Right Panel: Live OBS Monitor Cards + Console Log ---
        en_preview_frame = tk.Frame(right_col, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        en_preview_frame.pack(fill="x", pady=(0, 10))
        tk.Label(
            en_preview_frame,
            text="OBS Preview — English",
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
            pady=10,
            height=3,
            wraplength=500,
        )
        self.lbl_preview_en.pack(fill="x", padx=10, pady=(0, 10))

        fa_preview_frame = tk.Frame(right_col, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        fa_preview_frame.pack(fill="x", pady=(0, 10))
        tk.Label(
            fa_preview_frame,
            text="OBS Preview — Persian (فارسی)",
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
            font=(self._fa_font, 15),
            justify="right",
            anchor="ne",
            padx=12,
            pady=10,
            height=3,
            wraplength=500,
        )
        self.lbl_preview_fa.pack(fill="x", padx=10, pady=(0, 10))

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
        dot, lbl = self._status_pills[key]
        dot.configure(fg=color)
        lbl.configure(text=text)

    def _refresh_credentials_badge(self) -> None:
        creds = credential_status_summary()
        dg = "✓" if creds["deepgram"] else "✗"
        obs_ok = "✓" if creds["obs"] else "✗"
        or_ok = "✓" if creds["openrouter"] else "✗"
        all_req = creds["deepgram"] and creds["obs"] and (not self.var_translate.get() or creds["openrouter"])
        self._badge_creds.configure(
            text=f"Keys: DG {dg}  OBS {obs_ok}  OR {or_ok}",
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
        logger.info("Copied OBS Browser Source URL: %s", url)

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
            text="Stop Private Meter" if meter else "Check Device & OBS (Private Meter)",
        )

        tr_state = "normal" if (tr_enabled and not live) else "disabled"
        tr_ro = "readonly" if (tr_enabled and not live) else "disabled"
        self.combo_model.configure(state=tr_state)
        self.combo_mode.configure(state=tr_ro)
        self.combo_flow.configure(state=tr_ro)
        self.entry_fa_width.configure(state=tr_state)
        self.entry_fa_source.configure(state=tr_state)
        self.chk_translate.configure(state="disabled" if live else "normal")
        self._refresh_credentials_badge()

        if not tr_enabled and not live:
            self.lbl_preview_fa.configure(text="(translation off)", fg=_MUTED)
        elif tr_enabled and not live:
            self.lbl_preview_fa.configure(text="(waiting for speech...)", fg=_MUTED)

    def _build_current_config(self) -> CaptionerConfig:
        return build_config_from_fields(
            device_choice=self.var_device.get(),
            obs_host=self.var_obs_host.get(),
            obs_port_raw=self.var_obs_port.get(),
            obs_source=self.var_obs_source.get(),
            line_width_raw=self.var_line_width.get(),
            hold_seconds_raw=self.var_hold.get(),
            keyterms_path=self.var_keyterms.get(),
            final_only=self.var_final_only.get(),
            translate=self.var_translate.get(),
            translate_model=self.var_translate_model.get(),
            translate_mode=self.var_translate_mode.get(),
            translate_obs_source=self.var_translate_source.get(),
            translate_line_width_raw=self.var_translate_width.get(),
            translate_flow=self.var_translate_flow.get(),
            browser_port=self._browser_port,
        )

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

            logger.info(
                "Check OK: [%s] %s (%d Hz, mono linear16) -> OBS '%s' (%s)",
                preflight.device.cli_id,
                preflight.device.name,
                preflight.sample_rate,
                preflight.obs_source_info.name,
                preflight.obs_source_info.input_kind,
            )
            if config.translate:
                fa_target = (
                    preflight.obs_translation_source_info.name
                    if preflight.obs_translation_source_info is not None
                    else config.obs_source
                )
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

    def clear_captions(self) -> None:
        controller = self._controller
        if controller is not None and controller.is_running:
            controller.clear_captions()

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
            self.lbl_preview_fa.configure(
                text=snap.persian_text or "(در حال گوش دادن...)" if snap.running else "(waiting for speech...)",
                fg=_TEXT if snap.persian_text else _MUTED,
            )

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

    def on_close(self) -> None:
        self._closing = True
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
    )
    root.mainloop()
    return 0


def main() -> int:
    """Standalone console-script entry point (`captioner-gui`)."""
    load_dotenv_if_present(Path(".env"))
    load_dotenv_if_present(Path("api"), allow_bare_openrouter_key=True)
    return launch_gui()
