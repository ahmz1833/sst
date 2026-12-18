"""Command-line entry point for the live HTML subtitle captioner (with optional legacy OBS support)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from captioner.audio import (
    AudioDeviceError,
    list_all_audio_sources,
    run_level_meter,
)
from captioner.browser_overlay import ENGLISH_OVERLAY_STYLES
from captioner.config import (
    CaptionerConfig,
    ConfigError,
    DEFAULT_BLOCK_MS,
    DEFAULT_BROWSER_EN_LINES,
    DEFAULT_BROWSER_EN_STYLE,
    DEFAULT_BROWSER_PORT,
    DEFAULT_COALESCE_MS,
    DEFAULT_ENDPOINTING_MS,
    DEFAULT_HOLD_SECONDS,
    DEFAULT_INACTIVITY_SECONDS,
    DEFAULT_LINE_WIDTH,
    DEFAULT_OBS_FA_SHAPE,
    DEFAULT_OBS_HOST,
    DEFAULT_OBS_LEGACY_SUPPORT,
    DEFAULT_OBS_PORT,
    DEFAULT_OBS_SOURCE,
    DEFAULT_SUBTITLE_PRESET,
    DEFAULT_TRANSLATE_FLOW,
    DEFAULT_TRANSLATE_LINE_WIDTH,
    DEFAULT_TRANSLATE_MAX_LINES,
    DEFAULT_TRANSLATE_MODE,
    DEFAULT_TRANSLATE_MODEL,
    DEFAULT_TRANSLATE_OBS_SOURCE,
    OVERLAY_COLOR_PRESET_NAMES,
    OverlayColors,
    OverlayLayout,
    SUBTITLE_BOX_ALIGNS,
    SUBTITLE_TEXT_ALIGNS,
    SUBTITLE_TEXT_DIRS,
    configure_logging,
    load_dotenv_if_present,
    load_keyterms,
    parse_env_bool,
    resolve_overlay_colors,
    resolve_overlay_layout,
)
from captioner.obs_client import OBSConnectionError, OBSSourceError, OBSTransport
from captioner.deepgram_client import DeepgramConnector
from captioner.proxy import normalize_proxy_url, parse_proxy_apis, resolve_api_proxies
from captioner.runner import run_live, run_preflight
from captioner.translator import TextTranslator


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _add_obs_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--obs-legacy-support",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Enable optional legacy OBS WebSocket v5 Text source integration "
            "(defaults to OBS_LEGACY_SUPPORT env var, default: false)."
        ),
    )
    parser.add_argument(
        "--obs-host",
        default=os.environ.get("OBS_WEBSOCKET_HOST", DEFAULT_OBS_HOST),
        help=f"[legacy OBS] OBS WebSocket host (default: {DEFAULT_OBS_HOST}).",
    )
    parser.add_argument(
        "--obs-port",
        type=int,
        default=_env_int("OBS_WEBSOCKET_PORT", DEFAULT_OBS_PORT),
        help=f"[legacy OBS] OBS WebSocket port (default: {DEFAULT_OBS_PORT}).",
    )
    parser.add_argument(
        "--obs-source",
        default=os.environ.get("OBS_CAPTION_SOURCE", DEFAULT_OBS_SOURCE),
        help=f"[legacy OBS] OBS Text source name for English captions (default: '{DEFAULT_OBS_SOURCE}').",
    )


def _add_overlay_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--browser-port",
        type=int,
        default=DEFAULT_BROWSER_PORT,
        help=f"Local HTTP/SSE port for the HTML subtitle overlay (default: {DEFAULT_BROWSER_PORT}).",
    )
    parser.add_argument(
        "--no-browser-server",
        action="store_true",
        help="Disable the local HTML subtitle HTTP/SSE overlay server.",
    )
    parser.add_argument(
        "--browser-en-style",
        choices=ENGLISH_OVERLAY_STYLES,
        default=os.environ.get("BROWSER_EN_STYLE", DEFAULT_BROWSER_EN_STYLE),
        help=(
            "English HTML subtitle display style: 'combined' (rolling lines + soft word fade + muted interims), "
            "'broadcast' (rolling lines + muted interims), 'word-reveal' (word animation + active highlight), "
            "'utterance' (phrase-by-phrase card), or 'split-guess' (live guess on a dedicated bottom line, "
            "appending accepted words above) (default: combined)."
        ),
    )
    parser.add_argument(
        "--browser-en-lines",
        type=int,
        default=_env_int("BROWSER_EN_LINES", DEFAULT_BROWSER_EN_LINES),
        help=f"Maximum visible lines in the English HTML subtitle overlay (default: {DEFAULT_BROWSER_EN_LINES}).",
    )
    parser.add_argument(
        "--subtitle-preset",
        choices=OVERLAY_COLOR_PRESET_NAMES,
        default=None,
        help=(
            "HTML subtitle color preset: "
            f"{', '.join(OVERLAY_COLOR_PRESET_NAMES)} "
            f"(defaults to SUBTITLE_PRESET env var, default: {DEFAULT_SUBTITLE_PRESET})."
        ),
    )
    parser.add_argument(
        "--subtitle-page-bg",
        default=None,
        help="HTML subtitle page/canvas background CSS color (env: SUBTITLE_PAGE_BG, e.g. transparent, #000000, #00b140).",
    )
    parser.add_argument(
        "--subtitle-card-bg",
        default=None,
        help="HTML subtitle box background CSS color (env: SUBTITLE_CARD_BG, e.g. 'rgba(12, 15, 22, 0.85)', transparent).",
    )
    parser.add_argument(
        "--subtitle-card-border",
        default=None,
        help="HTML subtitle box border CSS color (env: SUBTITLE_CARD_BORDER).",
    )
    parser.add_argument(
        "--subtitle-en-color",
        default=None,
        help="HTML subtitle English text CSS color (env: SUBTITLE_EN_COLOR, e.g. #f4f7fc).",
    )
    parser.add_argument(
        "--subtitle-en-interim-color",
        default=None,
        help="HTML subtitle English interim/live text CSS color (env: SUBTITLE_EN_INTERIM_COLOR).",
    )
    parser.add_argument(
        "--subtitle-en-active-color",
        default=None,
        help="HTML subtitle English active word highlight CSS color (env: SUBTITLE_EN_ACTIVE_COLOR).",
    )
    parser.add_argument(
        "--subtitle-fa-color",
        default=None,
        help="HTML subtitle Persian text CSS color (env: SUBTITLE_FA_COLOR; 'auto' uses #ffe48f in dual and #ffffff in /fa).",
    )
    parser.add_argument(
        "--subtitle-shadow-color",
        default=None,
        help="HTML subtitle text shadow CSS color (env: SUBTITLE_SHADOW_COLOR; use 'transparent' to disable).",
    )
    parser.add_argument(
        "--subtitle-en-align",
        choices=SUBTITLE_TEXT_ALIGNS,
        default=None,
        help="English HTML subtitle text alignment: left, center, right, justify (env: SUBTITLE_EN_ALIGN, default: center).",
    )
    parser.add_argument(
        "--subtitle-en-dir",
        choices=SUBTITLE_TEXT_DIRS,
        default=None,
        help="English HTML subtitle text direction: ltr, rtl, auto (env: SUBTITLE_EN_DIR, default: ltr).",
    )
    parser.add_argument(
        "--subtitle-fa-align",
        choices=SUBTITLE_TEXT_ALIGNS,
        default=None,
        help="Persian HTML subtitle text alignment: left, center, right, justify (env: SUBTITLE_FA_ALIGN, default: center).",
    )
    parser.add_argument(
        "--subtitle-fa-dir",
        choices=SUBTITLE_TEXT_DIRS,
        default=None,
        help="Persian HTML subtitle text direction: rtl, ltr, auto (env: SUBTITLE_FA_DIR, default: rtl).",
    )
    parser.add_argument(
        "--subtitle-box-align",
        choices=SUBTITLE_BOX_ALIGNS,
        default=None,
        help="HTML subtitle card horizontal placement: center, left, right, wide (env: SUBTITLE_BOX_ALIGN, default: center).",
    )
    parser.add_argument(
        "--subtitle-en-font-size",
        type=int,
        default=None,
        help="English normal text font size in px, 12..96 (env: SUBTITLE_EN_FONT_SIZE, default: 28).",
    )
    parser.add_argument(
        "--subtitle-en-guess-font-size",
        type=int,
        default=None,
        help="English live guess/interim text font size in px, 12..96 (env: SUBTITLE_EN_GUESS_FONT_SIZE, default: 28).",
    )


def _add_translation_args(parser: argparse.ArgumentParser, *, include_layout: bool) -> None:
    parser.add_argument(
        "--translate",
        action="store_true",
        help="Enable live English-to-Persian translation via OpenRouter.",
    )
    parser.add_argument(
        "--translate-model",
        default=os.environ.get("OPENROUTER_MODEL", DEFAULT_TRANSLATE_MODEL),
        help=f"OpenRouter model ID for Persian translation (default: '{DEFAULT_TRANSLATE_MODEL}').",
    )
    parser.add_argument(
        "--translate-mode",
        choices=("auto", "browser", "separate", "combined"),
        default=DEFAULT_TRANSLATE_MODE,
        help=(
            "Subtitle delivery mode for translation: 'browser' (HTML overlay, default when OBS_LEGACY_SUPPORT=false), "
            "'auto' (HTML overlay by default; or legacy OBS separate source if OBS_LEGACY_SUPPORT=true), "
            "'separate' [legacy OBS], or 'combined' [legacy OBS] (default: auto)."
        ),
    )
    parser.add_argument(
        "--translate-obs-source",
        default=os.environ.get("OBS_TRANSLATION_SOURCE", DEFAULT_TRANSLATE_OBS_SOURCE),
        help=f"[legacy OBS] OBS Text source name for Persian captions (default: '{DEFAULT_TRANSLATE_OBS_SOURCE}').",
    )
    _add_overlay_args(parser)
    if include_layout:
        parser.add_argument(
            "--translate-line-width",
            type=int,
            default=DEFAULT_TRANSLATE_LINE_WIDTH,
            help=f"Maximum characters per Persian caption line (default: {DEFAULT_TRANSLATE_LINE_WIDTH}).",
        )
        parser.add_argument(
            "--translate-max-lines",
            type=int,
            default=DEFAULT_TRANSLATE_MAX_LINES,
            help=f"Maximum visible lines for Persian captions (default: {DEFAULT_TRANSLATE_MAX_LINES}).",
        )
        parser.add_argument(
            "--translate-hold-seconds",
            type=float,
            default=None,
            help="Seconds to hold translated Persian captions (defaults to max(--hold-seconds, 5.0)).",
        )
        parser.add_argument(
            "--translate-flow",
            choices=("stream", "sentence"),
            default=DEFAULT_TRANSLATE_FLOW,
            help=(
                "Persian subtitle flow style: 'stream' slides previous sentences upward like "
                "YouTube Live captions; 'sentence' shows one complete sentence at a time (default: stream)."
            ),
        )
        parser.add_argument(
            "--obs-fa-shape",
            choices=("auto", "on", "off"),
            default=DEFAULT_OBS_FA_SHAPE,
            help=(
                "[legacy OBS] Shape and RTL-reorder Persian text for OBS Text (FreeType 2) sources: "
                "'auto' enables on text_ft2_source* inputs (default: auto)."
            ),
        )


def _add_proxy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--proxy",
        default=os.environ.get("PROXY_URL", "").strip() or None,
        help=(
            "HTTP, HTTPS, or SOCKS5 proxy URL for selected APIs "
            "(e.g. 'http://127.0.0.1:7890' or 'socks5://127.0.0.1:1080', or 'none' for direct)."
        ),
    )
    parser.add_argument(
        "--proxy-apis",
        default=os.environ.get("PROXY_APIS", "").strip() or None,
        help=(
            "Comma-separated APIs to route through --proxy: 'deepgram', 'openrouter', "
            "'all', or 'none' (default: deepgram,openrouter)."
        ),
    )
    parser.add_argument(
        "--deepgram-proxy",
        default=os.environ.get("DEEPGRAM_PROXY", "").strip() or None,
        help="Dedicated HTTP/HTTPS/SOCKS5 proxy URL for Deepgram API (overrides --proxy).",
    )
    parser.add_argument(
        "--openrouter-proxy",
        default=os.environ.get("OPENROUTER_PROXY", "").strip() or None,
        help="Dedicated HTTP/HTTPS/SOCKS5 proxy URL for OpenRouter API (overrides --proxy).",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m captioner",
        description="Live English & Persian HTML subtitles via Deepgram Nova-3 (optional legacy OBS support).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose diagnostic logging (credentials and transcripts remain redacted).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # `devices`
    subparsers.add_parser(
        "devices",
        help="List audio input IDs, names, channels, and default sample rates without credentials.",
    )

    # `check`
    check_parser = subparsers.add_parser(
        "check",
        help="Validate audio device and configuration (plus OBS if OBS_LEGACY_SUPPORT=true), then run a private level meter.",
    )
    check_parser.add_argument(
        "--device",
        required=True,
        help="Input device ID or unique substring/name from 'devices'.",
    )
    check_parser.add_argument(
        "--sample-rate",
        type=int,
        default=None,
        help="Optional sample rate override in Hz (auto-selects supported rate if omitted).",
    )
    check_parser.add_argument(
        "--duration",
        type=float,
        default=10.0,
        help="Seconds to run the private level meter (default: 10; 0 runs until Ctrl+C).",
    )
    check_parser.add_argument(
        "--no-meter",
        action="store_true",
        help="Validate device and configuration only without opening the level meter.",
    )
    _add_obs_args(check_parser)
    _add_translation_args(check_parser, include_layout=False)
    _add_proxy_args(check_parser)

    # `run`
    run_parser = subparsers.add_parser(
        "run",
        help="Start live audio capture, Deepgram transcription, and HTML subtitle overlay updates.",
    )
    run_parser.add_argument(
        "--device",
        required=True,
        help="Input device ID or unique substring/name from 'devices'.",
    )
    run_parser.add_argument(
        "--keyterms-file",
        default=None,
        help="Optional path to a UTF-8 file with one Nova-3 keyterm per line.",
    )
    run_parser.add_argument(
        "--sample-rate",
        type=int,
        default=None,
        help="Optional sample rate override in Hz (auto-selects supported rate if omitted).",
    )
    run_parser.add_argument(
        "--line-width",
        type=int,
        default=DEFAULT_LINE_WIDTH,
        help=f"Maximum characters per caption line (default: {DEFAULT_LINE_WIDTH}).",
    )
    run_parser.add_argument(
        "--hold-seconds",
        type=float,
        default=DEFAULT_HOLD_SECONDS,
        help=f"Seconds to hold finalized captions after speech ends (default: {DEFAULT_HOLD_SECONDS}).",
    )
    run_parser.add_argument(
        "--inactivity-seconds",
        type=float,
        default=DEFAULT_INACTIVITY_SECONDS,
        help=f"Fallback hold seconds if no endpoint arrives (default: {DEFAULT_INACTIVITY_SECONDS}).",
    )
    run_parser.add_argument(
        "--block-ms",
        type=int,
        default=DEFAULT_BLOCK_MS,
        help=f"Audio capture block size in milliseconds, typically 20-40 ms (default: {DEFAULT_BLOCK_MS}).",
    )
    run_parser.add_argument(
        "--endpointing-ms",
        type=int,
        default=DEFAULT_ENDPOINTING_MS,
        help=f"Deepgram endpointing silence threshold in ms (default: {DEFAULT_ENDPOINTING_MS}).",
    )
    run_parser.add_argument(
        "--coalesce-ms",
        type=int,
        default=DEFAULT_COALESCE_MS,
        help=f"[legacy OBS] Interim OBS update coalescing interval in ms (default: {DEFAULT_COALESCE_MS}).",
    )
    run_parser.add_argument(
        "--final-only",
        action="store_true",
        help="Publish only finalized transcript segments (disables live interim text).",
    )
    _add_obs_args(run_parser)
    _add_translation_args(run_parser, include_layout=True)
    _add_proxy_args(run_parser)

    # `gui`
    gui_parser = subparsers.add_parser(
        "gui",
        help="Launch the Tkinter desktop GUI control room.",
    )
    gui_parser.add_argument(
        "--device",
        default="",
        help="Optional initial input device ID or name.",
    )
    gui_parser.add_argument(
        "--keyterms-file",
        default="",
        help="Optional initial keyterms file path.",
    )
    gui_parser.add_argument(
        "--line-width",
        type=int,
        default=DEFAULT_LINE_WIDTH,
        help=f"Initial English line width (default: {DEFAULT_LINE_WIDTH}).",
    )
    gui_parser.add_argument(
        "--hold-seconds",
        type=float,
        default=DEFAULT_HOLD_SECONDS,
        help=f"Initial caption hold duration in seconds (default: {DEFAULT_HOLD_SECONDS}).",
    )
    gui_parser.add_argument(
        "--final-only",
        action="store_true",
        help="Start with finalized-segments-only mode checked.",
    )
    _add_obs_args(gui_parser)
    _add_translation_args(gui_parser, include_layout=True)
    _add_proxy_args(gui_parser)

    return parser


def _cmd_devices(sd_module: Any | None = None, stdout: Any | None = None) -> int:
    out = stdout or sys.stdout
    devices = list_all_audio_sources(sd_module=sd_module)
    if not devices:
        out.write("No audio input devices found.\n")
        return 1

    id_width = max(4, max(len(d.cli_id) for d in devices))
    out.write(f"{'ID':<{id_width}}  {'Ch':>3}  {'Rate (Hz)':>9}  {'Source / API':<16}  Name\n")
    out.write(f"{'-' * id_width}  {'--':>3}  {'---------':>9}  {'------------':<16}  ----\n")
    for dev in devices:
        rate_str = f"{int(round(dev.default_samplerate))}" if dev.default_samplerate > 0 else "unknown"
        host_str = (dev.hostapi_name or "-")[:16]
        out.write(
            f"{dev.cli_id:<{id_width}}  {dev.max_input_channels:>3}  {rate_str:>9}  {host_str:<16}  {dev.name}\n"
        )
    return 0


def _validate_positive_args(args: argparse.Namespace) -> None:
    if hasattr(args, "obs_port") and not (1 <= args.obs_port <= 65535):
        raise ConfigError(f"Invalid --obs-port {args.obs_port}; expected 1..65535.")
    if hasattr(args, "line_width") and args.line_width < 1:
        raise ConfigError("--line-width must be >= 1.")
    if hasattr(args, "translate_line_width") and args.translate_line_width < 1:
        raise ConfigError("--translate-line-width must be >= 1.")
    if hasattr(args, "translate_max_lines") and args.translate_max_lines < 1:
        raise ConfigError("--translate-max-lines must be >= 1.")
    if hasattr(args, "browser_port") and not (0 <= args.browser_port <= 65535):
        raise ConfigError("--browser-port must be between 0 and 65535.")
    if hasattr(args, "browser_en_lines") and args.browser_en_lines < 1:
        raise ConfigError("--browser-en-lines must be >= 1.")
    if hasattr(args, "translate_hold_seconds") and args.translate_hold_seconds is not None and args.translate_hold_seconds <= 0:
        raise ConfigError("--translate-hold-seconds must be > 0.")
    if hasattr(args, "hold_seconds") and args.hold_seconds <= 0:
        raise ConfigError("--hold-seconds must be > 0.")
    if hasattr(args, "inactivity_seconds") and args.inactivity_seconds <= 0:
        raise ConfigError("--inactivity-seconds must be > 0.")
    if hasattr(args, "block_ms") and not (5 <= args.block_ms <= 250):
        raise ConfigError("--block-ms must be between 5 and 250 ms.")
    if hasattr(args, "coalesce_ms") and args.coalesce_ms < 0:
        raise ConfigError("--coalesce-ms must be >= 0.")


def _extract_proxy_config(args: argparse.Namespace) -> tuple[str | None, tuple[str, ...], str | None, str | None]:
    proxy = normalize_proxy_url(getattr(args, "proxy", None))
    proxy_apis = parse_proxy_apis(getattr(args, "proxy_apis", None))
    deepgram_proxy = normalize_proxy_url(getattr(args, "deepgram_proxy", None))
    openrouter_proxy = normalize_proxy_url(getattr(args, "openrouter_proxy", None))
    resolve_api_proxies(
        proxy=proxy,
        proxy_apis=proxy_apis,
        deepgram_proxy=deepgram_proxy,
        openrouter_proxy=openrouter_proxy,
    )
    return (proxy, proxy_apis, deepgram_proxy, openrouter_proxy)


def _extract_obs_legacy_support(args: argparse.Namespace) -> bool:
    cli_val = getattr(args, "obs_legacy_support", None)
    if cli_val is not None:
        return bool(cli_val)
    return parse_env_bool("OBS_LEGACY_SUPPORT", default=DEFAULT_OBS_LEGACY_SUPPORT)


def _extract_subtitle_colors(args: argparse.Namespace) -> OverlayColors:
    def _pick(attr: str, env_var: str) -> str | None:
        cli_val = getattr(args, attr, None)
        if cli_val is not None:
            return str(cli_val)
        env_val = os.environ.get(env_var)
        if env_val is not None and env_val.strip():
            return env_val
        return None

    return resolve_overlay_colors(
        preset=_pick("subtitle_preset", "SUBTITLE_PRESET"),
        page_bg=_pick("subtitle_page_bg", "SUBTITLE_PAGE_BG"),
        card_bg=_pick("subtitle_card_bg", "SUBTITLE_CARD_BG"),
        card_border=_pick("subtitle_card_border", "SUBTITLE_CARD_BORDER"),
        en_color=_pick("subtitle_en_color", "SUBTITLE_EN_COLOR"),
        en_interim_color=_pick("subtitle_en_interim_color", "SUBTITLE_EN_INTERIM_COLOR"),
        en_active_color=_pick("subtitle_en_active_color", "SUBTITLE_EN_ACTIVE_COLOR"),
        fa_color=_pick("subtitle_fa_color", "SUBTITLE_FA_COLOR"),
        shadow_color=_pick("subtitle_shadow_color", "SUBTITLE_SHADOW_COLOR"),
    )


def _extract_subtitle_layout(args: argparse.Namespace) -> OverlayLayout:
    def _pick(attr: str, env_var: str) -> str | None:
        cli_val = getattr(args, attr, None)
        if cli_val is not None:
            return str(cli_val)
        env_val = os.environ.get(env_var)
        if env_val is not None and env_val.strip():
            return env_val
        return None

    return resolve_overlay_layout(
        en_align=_pick("subtitle_en_align", "SUBTITLE_EN_ALIGN"),
        en_dir=_pick("subtitle_en_dir", "SUBTITLE_EN_DIR"),
        fa_align=_pick("subtitle_fa_align", "SUBTITLE_FA_ALIGN"),
        fa_dir=_pick("subtitle_fa_dir", "SUBTITLE_FA_DIR"),
        box_align=_pick("subtitle_box_align", "SUBTITLE_BOX_ALIGN"),
        en_font_size=_pick("subtitle_en_font_size", "SUBTITLE_EN_FONT_SIZE"),
        en_guess_font_size=_pick("subtitle_en_guess_font_size", "SUBTITLE_EN_GUESS_FONT_SIZE"),
    )


def _cmd_check(
    args: argparse.Namespace,
    *,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
    stdout: Any | None = None,
) -> int:
    out = stdout or sys.stdout
    _validate_positive_args(args)
    obs_legacy_support = _extract_obs_legacy_support(args)
    subtitle_colors = _extract_subtitle_colors(args)
    subtitle_layout = _extract_subtitle_layout(args)
    proxy, proxy_apis, deepgram_proxy, openrouter_proxy = _extract_proxy_config(args)
    browser_port = None if getattr(args, "no_browser_server", False) else args.browser_port
    config = CaptionerConfig(
        device=args.device,
        obs_legacy_support=obs_legacy_support,
        obs_host=args.obs_host,
        obs_port=args.obs_port,
        obs_source=args.obs_source,
        sample_rate=args.sample_rate,
        translate=bool(args.translate),
        translate_model=args.translate_model,
        translate_obs_source=args.translate_obs_source,
        translate_mode=args.translate_mode,
        browser_port=browser_port,
        browser_en_style=args.browser_en_style,
        browser_en_lines=args.browser_en_lines,
        subtitle_colors=subtitle_colors,
        subtitle_layout=subtitle_layout,
        proxy=proxy,
        proxy_apis=proxy_apis,
        deepgram_proxy=deepgram_proxy,
        openrouter_proxy=openrouter_proxy,
    )
    preflight = run_preflight(
        config,
        require_deepgram=False,
        require_openrouter=bool(args.translate),
        sd_module=sd_module,
        obs_transport_factory=obs_transport_factory,
    )
    try:
        out.write(
            f"OK: Audio source [{preflight.device.cli_id}] '{preflight.device.name}' "
            f"(channels={preflight.device.max_input_channels}, rate={preflight.sample_rate} Hz, format=mono linear16)\n"
        )
        if preflight.obs_source_info is not None:
            out.write(
                f"OK: OBS WebSocket {config.obs_host}:{config.obs_port} authenticated; "
                f"source '{preflight.obs_source_info.name}' "
                f"(type={preflight.obs_source_info.input_kind}, read_from_file=False)\n"
            )
        else:
            out.write("OK: OBS legacy support disabled (OBS_LEGACY_SUPPORT=false; HTML subtitle overlay mode)\n")
        if browser_port is not None:
            out.write(
                f"OK: HTML subtitle overlay http://127.0.0.1:{browser_port}/ "
                f"(dual), /en (style={config.browser_en_style}, lines={config.browser_en_lines}), /fa\n"
            )
        if config.translate:
            if preflight.effective_translate_mode == "browser" and browser_port is not None:
                fa_target = f"http://127.0.0.1:{browser_port}/fa (and / for dual)"
            elif preflight.obs_translation_source_info is not None:
                fa_target = preflight.obs_translation_source_info.name
            elif preflight.obs_source_info is not None:
                fa_target = config.obs_source
            else:
                fa_target = "local preview"
            out.write(
                f"OK: Persian translation configured (model={config.translate_model}, "
                f"mode={preflight.effective_translate_mode}, target='{fa_target}')\n"
            )
        if preflight.deepgram_proxy is not None or preflight.openrouter_proxy is not None:
            dg_route = preflight.deepgram_proxy.redacted_url if preflight.deepgram_proxy else "direct"
            or_route = preflight.openrouter_proxy.redacted_url if preflight.openrouter_proxy else "direct"
            out.write(f"OK: API proxy routing (Deepgram={dg_route}, OpenRouter={or_route})\n")
        out.flush()
    finally:
        if preflight.obs_transport is not None:
            preflight.obs_transport.close()

    if not args.no_meter:
        duration = None if args.duration <= 0 else float(args.duration)
        run_level_meter(
            preflight.device,
            preflight.sample_rate,
            duration=duration,
            sd_module=sd_module,
            output=out,
        )
    return 0


def _cmd_run(
    args: argparse.Namespace,
    *,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
    deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
    translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
) -> int:
    _validate_positive_args(args)
    obs_legacy_support = _extract_obs_legacy_support(args)
    subtitle_colors = _extract_subtitle_colors(args)
    subtitle_layout = _extract_subtitle_layout(args)
    proxy, proxy_apis, deepgram_proxy, openrouter_proxy = _extract_proxy_config(args)
    keyterms = load_keyterms(args.keyterms_file) if args.keyterms_file else ()
    browser_port = None if getattr(args, "no_browser_server", False) else args.browser_port
    config = CaptionerConfig(
        device=args.device,
        obs_legacy_support=obs_legacy_support,
        obs_host=args.obs_host,
        obs_port=args.obs_port,
        obs_source=args.obs_source,
        line_width=args.line_width,
        hold_seconds=args.hold_seconds,
        inactivity_seconds=args.inactivity_seconds,
        coalesce_ms=args.coalesce_ms,
        block_ms=args.block_ms,
        endpointing_ms=args.endpointing_ms,
        sample_rate=args.sample_rate,
        keyterms=keyterms,
        final_only=args.final_only,
        translate=bool(args.translate),
        translate_model=args.translate_model,
        translate_obs_source=args.translate_obs_source,
        translate_mode=args.translate_mode,
        translate_line_width=args.translate_line_width,
        translate_max_lines=args.translate_max_lines,
        translate_hold_seconds=args.translate_hold_seconds,
        translate_flow=args.translate_flow,
        obs_fa_shape=args.obs_fa_shape,
        browser_port=browser_port,
        browser_en_style=args.browser_en_style,
        browser_en_lines=args.browser_en_lines,
        subtitle_colors=subtitle_colors,
        subtitle_layout=subtitle_layout,
        proxy=proxy,
        proxy_apis=proxy_apis,
        deepgram_proxy=deepgram_proxy,
        openrouter_proxy=openrouter_proxy,
    )
    return run_live(
        config,
        sd_module=sd_module,
        obs_transport_factory=obs_transport_factory,
        deepgram_connector_factory=deepgram_connector_factory,
        translator_factory=translator_factory,
    )


_DEFAULT_DOTENV = Path(".env")
_DEFAULT_API_FILE = Path("api")


def main(
    argv: Sequence[str] | None = None,
    *,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
    deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
    translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
    stdout: Any | None = None,
    stderr: Any | None = None,
    dotenv_path: Path | None = _DEFAULT_DOTENV,
    api_key_file: Path | None = _DEFAULT_API_FILE,
) -> int:
    if dotenv_path is not None:
        load_dotenv_if_present(dotenv_path)
    if api_key_file is not None:
        load_dotenv_if_present(api_key_file, allow_bare_openrouter_key=True)
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(verbose=bool(args.verbose))
    err_out = stderr or sys.stderr

    try:
        if args.command == "devices":
            return _cmd_devices(sd_module=sd_module, stdout=stdout)
        if args.command == "check":
            return _cmd_check(
                args,
                sd_module=sd_module,
                obs_transport_factory=obs_transport_factory,
                stdout=stdout,
            )
        if args.command == "run":
            return _cmd_run(
                args,
                sd_module=sd_module,
                obs_transport_factory=obs_transport_factory,
                deepgram_connector_factory=deepgram_connector_factory,
                translator_factory=translator_factory,
            )
        if args.command == "gui":
            from captioner.gui import launch_gui

            _validate_positive_args(args)
            raw_tokens = list(sys.argv[1:] if argv is None else argv)
            try:
                gui_idx = raw_tokens.index("gui")
                gui_extra_args = raw_tokens[gui_idx + 1 :]
            except ValueError:
                gui_extra_args = []

            if not gui_extra_args:
                return launch_gui(
                    initial_config=None,
                    verbose=bool(args.verbose),
                    sd_module=sd_module,
                    obs_transport_factory=obs_transport_factory,
                    deepgram_connector_factory=deepgram_connector_factory,
                    translator_factory=translator_factory,
                )

            obs_legacy_support = _extract_obs_legacy_support(args)
            subtitle_colors = _extract_subtitle_colors(args)
            subtitle_layout = _extract_subtitle_layout(args)
            proxy, proxy_apis, deepgram_proxy, openrouter_proxy = _extract_proxy_config(args)
            browser_port = None if getattr(args, "no_browser_server", False) else args.browser_port
            initial_config = CaptionerConfig(
                device=args.device,
                obs_legacy_support=obs_legacy_support,
                obs_host=args.obs_host,
                obs_port=args.obs_port,
                obs_source=args.obs_source,
                line_width=args.line_width,
                hold_seconds=args.hold_seconds,
                inactivity_seconds=args.hold_seconds + 1.0,
                final_only=bool(args.final_only),
                translate=bool(args.translate),
                translate_model=args.translate_model,
                translate_obs_source=args.translate_obs_source,
                translate_mode=args.translate_mode,
                translate_line_width=args.translate_line_width,
                translate_max_lines=args.translate_max_lines,
                translate_hold_seconds=args.translate_hold_seconds,
                translate_flow=args.translate_flow,
                obs_fa_shape=args.obs_fa_shape,
                browser_port=browser_port,
                browser_en_style=args.browser_en_style,
                browser_en_lines=args.browser_en_lines,
                subtitle_colors=subtitle_colors,
                subtitle_layout=subtitle_layout,
                proxy=proxy,
                proxy_apis=proxy_apis,
                deepgram_proxy=deepgram_proxy,
                openrouter_proxy=openrouter_proxy,
            )
            return launch_gui(
                initial_config=initial_config,
                initial_keyterms_file=args.keyterms_file or "",
                verbose=bool(args.verbose),
                sd_module=sd_module,
                obs_transport_factory=obs_transport_factory,
                deepgram_connector_factory=deepgram_connector_factory,
                translator_factory=translator_factory,
            )
        parser.print_help(err_out)
        return 2
    except (ConfigError, AudioDeviceError, OBSConnectionError, OBSSourceError) as exc:
        err_out.write(f"Error: {exc}\n")
        return 1
