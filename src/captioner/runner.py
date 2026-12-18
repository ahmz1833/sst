"""Pipeline coordinator, local preflight checks, and live operator runtime."""

from __future__ import annotations

import logging
import select
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from captioner.audio import (
    AudioCapture,
    AudioDeviceInfo,
    create_audio_capture,
    resolve_input_device,
    select_supported_sample_rate,
)
from captioner.pulse_audio import PulseAudioCapture
from captioner.browser_overlay import (
    BrowserOverlayServer,
    DEFAULT_BROWSER_HOST,
    DEFAULT_ENGLISH_MAX_LINES,
    DEFAULT_ENGLISH_STYLE,
)
from captioner.config import (
    CaptionerConfig,
    ConfigError,
    OverlayColors,
    OverlayLayout,
    require_deepgram_api_key,
    require_obs_password,
    require_openrouter_api_key,
)
from captioner.deepgram_client import (
    DeepgramAuthError,
    DeepgramConnector,
    DeepgramStreamSession,
    SDKDeepgramConnector,
    build_listen_options,
)
from captioner.obs_client import OBSSourceError, OBSSourceInfo, OBSTransport, OBSWebSocketTransport, OBSWriter
from captioner.proxy import ParsedProxy, resolve_api_proxies
from captioner.state import CaptionState, StateUpdate, TranscriptEvent, UtteranceEndEvent
from captioner.translator import (
    OpenRouterTranslator,
    TextTranslator,
    TranslationClauseBuffer,
    TranslationState,
    TranslationWorker,
    shape_persian_for_obs_ft2,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreflightResult:
    """Validated local hardware, optional legacy OBS, and credential preflight state."""

    device: AudioDeviceInfo
    sample_rate: int
    obs_source_info: OBSSourceInfo | None = None
    obs_transport: OBSTransport | None = None
    deepgram_api_key: str | None = None
    obs_translation_source_info: OBSSourceInfo | None = None
    effective_translate_mode: str = "off"
    openrouter_api_key: str | None = None
    deepgram_proxy: ParsedProxy | None = None
    openrouter_proxy: ParsedProxy | None = None


@dataclass(frozen=True)
class SessionSnapshot:
    """Thread-safe runtime status and preview snapshot for CLI or GUI monitors."""

    running: bool
    deepgram_connected: bool
    obs_connected: bool
    translate_mode: str
    translator_disabled: bool
    dropped_blocks: int
    english_text: str
    persian_text: str
    obs_enabled: bool = False


class CaptionPipeline:
    """Thread-safe bridge between transcript, translation, timers, HTML overlay, and optional OBSWriter."""

    def __init__(
        self,
        state: CaptionState,
        obs_writer: OBSWriter | None = None,
        *,
        clock: Callable[[], float] | None = None,
        obs_source: str | None = None,
        translation_state: TranslationState | None = None,
        clause_buffer: TranslationClauseBuffer | None = None,
        translation_worker: TranslationWorker | None = None,
        translate_obs_source: str | None = None,
        translate_mode: str = "off",
        shape_fa_for_obs: bool = False,
        browser_overlay: BrowserOverlayServer | None = None,
        browser_en_style: str = DEFAULT_ENGLISH_STYLE,
        browser_en_lines: int = DEFAULT_ENGLISH_MAX_LINES,
        browser_colors: OverlayColors | None = None,
        browser_layout: OverlayLayout | None = None,
    ) -> None:
        self.state = state
        self.obs_writer = obs_writer
        self._clock = clock or time.monotonic
        self._obs_source = obs_source or (obs_writer.source_name if obs_writer is not None else "")
        self.translation_state = translation_state
        self.clause_buffer = clause_buffer
        self.translation_worker = translation_worker
        self._translate_obs_source = translate_obs_source
        self._translate_mode = translate_mode
        self._shape_fa_for_obs = shape_fa_for_obs
        self._browser_overlay = browser_overlay
        self._browser_en_style = browser_en_style
        self._browser_en_lines = browser_en_lines
        self._browser_colors = browser_colors if browser_colors is not None else OverlayColors()
        self._browser_layout = browser_layout if browser_layout is not None else OverlayLayout()
        self._lock = threading.Lock()

    def set_browser_en_options(self, *, style: str, lines: int) -> None:
        with self._lock:
            self._browser_en_style = style
            self._browser_en_lines = max(1, int(lines))
        self._sync_browser_overlay()

    def set_browser_colors(self, colors: OverlayColors) -> None:
        with self._lock:
            self._browser_colors = colors
        self._sync_browser_overlay()

    def set_browser_layout(self, layout: OverlayLayout) -> None:
        with self._lock:
            self._browser_layout = layout
        self._sync_browser_overlay()

    def _sync_browser_overlay(self) -> None:
        if self._browser_overlay is None:
            return
        with self._lock:
            en = self.state.display
            en_words = self.state.committed_entries
            en_prov = self.state.provisional_words
            en_utt_id = self.state.utterance_id
            en_utt_words = self.state.utterance_entries
            en_style = self._browser_en_style
            en_lines = self._browser_en_lines
            colors = self._browser_colors
            layout = self._browser_layout
            fa = self.translation_state.display if self.translation_state is not None else ""
            segs = (
                [{"id": s.id, "text": s.text} for s in self.translation_state.segments]
                if self.translation_state is not None
                else []
            )
            flow = self.translation_state.flow_mode if self.translation_state is not None else "stream"
            tr_enabled = self._translate_mode != "off"
        self._browser_overlay.publish(
            en,
            fa,
            translate_enabled=tr_enabled,
            persian_segments=segs,
            translate_flow=flow,
            english_words=en_words,
            english_provisional=en_prov,
            english_utterance_id=en_utt_id,
            english_utterance_words=en_utt_words,
            english_style=en_style,
            english_max_lines=en_lines,
            colors=colors,
            layout=layout,
        )

    def _format_fa_for_obs(self, text: str) -> str:
        if self._shape_fa_for_obs and text:
            return shape_persian_for_obs_ft2(text)
        return text

    def _combined_display(self) -> tuple[str, int]:
        en = self.state.display
        fa = self.translation_state.display if self.translation_state is not None else ""
        if en and fa:
            text = f"{en}\n{fa}"
        else:
            text = en or fa
        rev = self.state.revision + (self.translation_state.revision if self.translation_state is not None else 0)
        return (text, rev)

    def _combined_display_for_obs(self) -> tuple[str, int]:
        en = self.state.display
        fa_raw = self.translation_state.display if self.translation_state is not None else ""
        fa = self._format_fa_for_obs(fa_raw)
        if en and fa:
            text = f"{en}\n{fa}"
        else:
            text = en or fa
        rev = self.state.revision + (self.translation_state.revision if self.translation_state is not None else 0)
        return (text, rev)

    def handle_event(self, event: TranscriptEvent | UtteranceEndEvent) -> StateUpdate:
        clause_to_translate: tuple[int, str] | None = None
        combined_payload: tuple[str, int, bool] | None = None

        with self._lock:
            now = self._clock()
            if isinstance(event, TranscriptEvent):
                update = self.state.apply_transcript(event, now)
                if (
                    self._translate_mode != "off"
                    and self.clause_buffer is not None
                    and event.is_final
                    and event.session_id == self.state.session_id
                ):
                    clause = self.clause_buffer.add_final(
                        event.session_id,
                        update.committed_text,
                        speech_final=event.speech_final,
                    )
                    if clause:
                        clause_to_translate = (event.session_id, clause)
            else:
                update = self.state.apply_utterance_end(event, now)
                if (
                    self._translate_mode != "off"
                    and self.clause_buffer is not None
                    and event.session_id == self.state.session_id
                ):
                    clause = self.clause_buffer.flush(event.session_id)
                    if clause:
                        clause_to_translate = (event.session_id, clause)

            if self._translate_mode == "combined" and update.should_publish:
                text, rev = self._combined_display_for_obs()
                combined_payload = (text, rev, update.is_priority)

        if clause_to_translate is not None and self.translation_worker is not None:
            self.translation_worker.enqueue(clause_to_translate[0], clause_to_translate[1])

        if self.obs_writer is not None:
            if self._translate_mode == "combined":
                if combined_payload is not None:
                    self.obs_writer.submit_for(self._obs_source, *combined_payload)
            elif update.should_publish:
                self.obs_writer.submit_for(self._obs_source, update.display, update.revision, update.is_priority)
        if update.should_publish:
            self._sync_browser_overlay()
        return update

    def handle_translation(self, session_id: int, persian_text: str) -> StateUpdate | None:
        if self.translation_state is None or self._translate_mode == "off":
            return None

        combined_payload: tuple[str, int, bool] | None = None
        with self._lock:
            now = self._clock()
            update = self.translation_state.apply_translation(session_id, persian_text, now)
            if self._translate_mode == "combined" and update.should_publish:
                text, rev = self._combined_display_for_obs()
                combined_payload = (text, rev, True)

        if self.obs_writer is not None:
            if self._translate_mode == "combined":
                if combined_payload is not None:
                    self.obs_writer.submit_for(self._obs_source, *combined_payload)
            elif self._translate_mode == "separate" and self._translate_obs_source and update.should_publish:
                self.obs_writer.submit_for(
                    self._translate_obs_source,
                    self._format_fa_for_obs(update.display),
                    update.revision,
                    True,
                )
        if update.should_publish:
            self._sync_browser_overlay()
        return update

    def poll_timers(self) -> StateUpdate:
        fa_update: StateUpdate | None = None
        combined_payload: tuple[str, int, bool] | None = None

        with self._lock:
            now = self._clock()
            en_update = self.state.poll(now)
            if self.translation_state is not None:
                fa_update = self.translation_state.poll(now)
            if self._translate_mode == "combined" and (
                en_update.should_publish or (fa_update is not None and fa_update.should_publish)
            ):
                text, rev = self._combined_display_for_obs()
                combined_payload = (text, rev, True)

        if self.obs_writer is not None:
            if self._translate_mode == "combined":
                if combined_payload is not None:
                    self.obs_writer.submit_for(self._obs_source, *combined_payload)
            else:
                if en_update.should_publish:
                    self.obs_writer.submit_for(
                        self._obs_source, en_update.display, en_update.revision, en_update.is_priority
                    )
                if (
                    self._translate_mode == "separate"
                    and self._translate_obs_source
                    and fa_update is not None
                    and fa_update.should_publish
                ):
                    self.obs_writer.submit_for(
                        self._translate_obs_source,
                        self._format_fa_for_obs(fa_update.display),
                        fa_update.revision,
                        fa_update.is_priority,
                    )
        if en_update.should_publish or (fa_update is not None and fa_update.should_publish):
            self._sync_browser_overlay()
        return en_update

    def clear_captions(self) -> StateUpdate:
        if self.translation_worker is not None:
            self.translation_worker.invalidate()

        fa_update: StateUpdate | None = None
        combined_rev = 0
        with self._lock:
            now = self._clock()
            en_update = self.state.clear(now)
            if self.clause_buffer is not None:
                self.clause_buffer.reset(self.state.session_id)
            if self.translation_state is not None:
                fa_update = self.translation_state.clear(now)
            if self._translate_mode == "combined":
                _, combined_rev = self._combined_display()

        if self.obs_writer is not None:
            if self._translate_mode == "combined":
                self.obs_writer.submit_for(self._obs_source, "", combined_rev, True)
            else:
                self.obs_writer.submit_for(self._obs_source, "", en_update.revision, True)
                if self._translate_mode == "separate" and self._translate_obs_source and fa_update is not None:
                    self.obs_writer.submit_for(self._translate_obs_source, "", fa_update.revision, True)

        self._sync_browser_overlay()
        logger.info("Operator cleared visible captions.")
        return en_update

    def handle_deepgram_reset(self, old_session_id: int) -> StateUpdate | None:
        fa_update: StateUpdate | None = None
        combined_rev = 0
        with self._lock:
            if old_session_id != self.state.session_id:
                return None
            en_update = self.state.reset_session()
            if self.clause_buffer is not None:
                self.clause_buffer.reset(en_update.session_id)
            if self.translation_state is not None:
                fa_update = self.translation_state.reset_session()
            if self._translate_mode == "combined":
                _, combined_rev = self._combined_display()

        if self.translation_worker is not None:
            self.translation_worker.invalidate()

        if self.obs_writer is not None:
            if self._translate_mode == "combined":
                self.obs_writer.submit_for(self._obs_source, "", combined_rev, True)
            else:
                self.obs_writer.submit_for(self._obs_source, "", en_update.revision, True)
                if self._translate_mode == "separate" and self._translate_obs_source and fa_update is not None:
                    self.obs_writer.submit_for(self._translate_obs_source, "", fa_update.revision, True)
        self._sync_browser_overlay()
        return en_update

    def invalidate_session(self) -> int:
        if self.translation_worker is not None:
            self.translation_worker.invalidate()
        with self._lock:
            update = self.state.reset_session()
            if self.clause_buffer is not None:
                self.clause_buffer.reset(update.session_id)
            if self.translation_state is not None:
                self.translation_state.reset_session()
            return update.session_id

    def get_session_id(self) -> int:
        with self._lock:
            return self.state.session_id

    def current_display(self) -> tuple[str, int]:
        with self._lock:
            if self._translate_mode == "combined":
                return self._combined_display()
            return (self.state.display, self.state.revision)

    def current_displays(self) -> dict[str, tuple[str, int]]:
        with self._lock:
            if self.obs_writer is None or not self._obs_source:
                return {}
            if self._translate_mode == "combined":
                return {self._obs_source: self._combined_display_for_obs()}
            displays: dict[str, tuple[str, int]] = {
                self._obs_source: (self.state.display, self.state.revision)
            }
            if (
                self._translate_mode == "separate"
                and self._translate_obs_source
                and self.translation_state is not None
            ):
                displays[self._translate_obs_source] = (
                    self._format_fa_for_obs(self.translation_state.display),
                    self.translation_state.revision,
                )
            return displays


def _resolve_translation_obs_source(
    transport: OBSTransport,
    config: CaptionerConfig,
) -> tuple[str, OBSSourceInfo | None]:
    if not config.translate:
        return ("off", None)

    mode = config.translate_mode
    if mode not in ("auto", "browser", "separate", "combined"):
        raise OBSSourceError(f"Unsupported translate mode '{mode}'.")

    if mode == "browser":
        return ("browser", None)

    if mode == "combined":
        return ("combined", None)

    if config.translate_obs_source == config.obs_source:
        if mode == "separate":
            raise OBSSourceError(
                "--translate-obs-source must differ from --obs-source in 'separate' mode "
                "(or pass --translate-mode browser or --translate-mode combined)."
            )
        return ("browser" if config.browser_port is not None else "combined", None)

    try:
        fa_info = transport.validate_source(config.translate_obs_source)
        return ("separate", fa_info)
    except OBSSourceError as exc:
        if mode == "auto" and "was not found" in str(exc):
            if config.browser_port is not None:
                logger.info(
                    "OBS Text source '%s' not found; using OBS Browser Source overlay for Persian "
                    "(and keeping '%s' for English).",
                    config.translate_obs_source,
                    config.obs_source,
                )
                return ("browser", None)
            logger.info(
                "OBS translation source '%s' not found; displaying English + Persian together in '%s'.",
                config.translate_obs_source,
                config.obs_source,
            )
            return ("combined", None)
        raise


def run_preflight(
    config: CaptionerConfig,
    *,
    require_deepgram: bool,
    require_openrouter: bool = False,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
) -> PreflightResult:
    """Validate audio device, credentials, and (if OBS_LEGACY_SUPPORT is enabled) OBS WebSocket inputs."""
    from captioner.browser_overlay import ENGLISH_OVERLAY_STYLES

    if config.browser_en_style not in ENGLISH_OVERLAY_STYLES:
        raise ConfigError(
            f"Invalid browser English style '{config.browser_en_style}'; "
            f"expected one of {', '.join(ENGLISH_OVERLAY_STYLES)}."
        )
    if config.browser_en_lines < 1:
        raise ConfigError("browser_en_lines must be >= 1.")
    api_proxies = resolve_api_proxies(
        proxy=config.proxy,
        proxy_apis=config.proxy_apis,
        deepgram_proxy=config.deepgram_proxy,
        openrouter_proxy=config.openrouter_proxy,
    )
    if not config.obs_legacy_support and config.translate and config.translate_mode not in ("auto", "browser"):
        raise ConfigError(
            f"Translate mode '{config.translate_mode}' requires legacy OBS WebSocket support. "
            "Set OBS_LEGACY_SUPPORT=true (or pass --obs-legacy-support), or use --translate-mode browser/auto."
        )

    obs_password = require_obs_password() if config.obs_legacy_support else None
    deepgram_key = require_deepgram_api_key() if require_deepgram else None
    openrouter_key = require_openrouter_api_key() if (config.translate and require_openrouter) else None

    device = resolve_input_device(config.device, sd_module=sd_module)
    sample_rate = select_supported_sample_rate(device, preferred_rate=config.sample_rate, sd_module=sd_module)

    transport: OBSTransport | None = None
    source_info: OBSSourceInfo | None = None
    fa_source_info: OBSSourceInfo | None = None
    if config.obs_legacy_support:
        assert obs_password is not None
        factory = obs_transport_factory or (
            lambda host, port, pwd: OBSWebSocketTransport(host=host, port=port, password=pwd)
        )
        transport = factory(config.obs_host, config.obs_port, obs_password)
        transport.connect()
        try:
            source_info = transport.validate_source(config.obs_source)
            effective_mode, fa_source_info = _resolve_translation_obs_source(transport, config)
        except Exception:
            transport.close()
            raise
    else:
        effective_mode = "browser" if config.translate else "off"

    return PreflightResult(
        device=device,
        sample_rate=sample_rate,
        obs_source_info=source_info,
        obs_transport=transport,
        deepgram_api_key=deepgram_key,
        obs_translation_source_info=fa_source_info,
        effective_translate_mode=effective_mode,
        openrouter_api_key=openrouter_key,
        deepgram_proxy=api_proxies["deepgram"],
        openrouter_proxy=api_proxies["openrouter"],
    )


def _poll_stdin_command() -> str | None:
    """Return a stripped command line from stdin if ready without blocking, else None."""
    try:
        if sys.stdin is None or sys.stdin.closed:
            return None
        ready, _, _ = select.select([sys.stdin], [], [], 0.0)
        if not ready:
            return None
        line = sys.stdin.readline()
        if not line:
            return None
        return line.strip().lower()
    except (OSError, ValueError, TypeError):
        return None


class LiveSessionController:
    """Manages a complete live captioning session for both CLI and GUI frontends."""

    def __init__(
        self,
        config: CaptionerConfig,
        *,
        sd_module: Any | None = None,
        obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
        deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
        translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
        on_fatal_error: Callable[[Exception], None] | None = None,
        browser_overlay: BrowserOverlayServer | None = None,
    ) -> None:
        self.config = config
        self._sd_module = sd_module
        self._obs_transport_factory = obs_transport_factory
        self._deepgram_connector_factory = deepgram_connector_factory
        self._translator_factory = translator_factory
        self._on_fatal_error = on_fatal_error
        self._external_browser_overlay = browser_overlay

        self._lock = threading.Lock()
        self._preflight: PreflightResult | None = None
        self._state: CaptionState | None = None
        self._translation_state: TranslationState | None = None
        self._clause_buffer: TranslationClauseBuffer | None = None
        self._translation_worker: TranslationWorker | None = None
        self._obs_writer: OBSWriter | None = None
        self._capture: AudioCapture | PulseAudioCapture | None = None
        self._deepgram_connector: DeepgramConnector | None = None
        self._deepgram: DeepgramStreamSession | None = None
        self._pipeline: CaptionPipeline | None = None
        self._browser_overlay: BrowserOverlayServer | None = None
        self._owns_browser_overlay: bool = False

        self._running = False
        self._fatal_errors: list[Exception] = []
        self._last_reported_drops = 0
        self._last_drop_log_at = 0.0

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def fatal_errors(self) -> list[Exception]:
        with self._lock:
            return list(self._fatal_errors)

    def start(self) -> PreflightResult:
        """Run preflight checks, clear OBS inputs, and start capture/streaming threads."""
        with self._lock:
            if self._running:
                assert self._preflight is not None
                return self._preflight

        preflight = run_preflight(
            self.config,
            require_deepgram=True,
            require_openrouter=self.config.translate,
            sd_module=self._sd_module,
            obs_transport_factory=self._obs_transport_factory,
        )
        assert preflight.deepgram_api_key is not None

        # Clear leftover legacy OBS text once on startup before opening paid API streams.
        if preflight.obs_transport is not None:
            try:
                preflight.obs_transport.set_text(self.config.obs_source, "")
                if preflight.effective_translate_mode == "separate" and preflight.obs_translation_source_info is not None:
                    preflight.obs_transport.set_text(preflight.obs_translation_source_info.name, "")
            except Exception:
                preflight.obs_transport.close()
                raise

        state = CaptionState(
            line_width=self.config.line_width,
            hold_seconds=self.config.hold_seconds,
            inactivity_seconds=self.config.inactivity_seconds,
            final_only=self.config.final_only,
        )

        translation_state: TranslationState | None = None
        clause_buffer: TranslationClauseBuffer | None = None
        translation_worker: TranslationWorker | None = None
        if self.config.translate:
            fa_hold = (
                self.config.translate_hold_seconds
                if self.config.translate_hold_seconds is not None
                else max(self.config.hold_seconds, 5.0)
            )
            translation_state = TranslationState(
                line_width=self.config.translate_line_width,
                max_lines=self.config.translate_max_lines,
                hold_seconds=fa_hold,
                flow_mode=self.config.translate_flow,
            )
            clause_buffer = TranslationClauseBuffer()

        browser_overlay: BrowserOverlayServer | None = self._external_browser_overlay
        owns_browser_overlay = False
        if browser_overlay is not None:
            try:
                if not browser_overlay.is_running:
                    browser_overlay.start()
                browser_overlay.publish(
                    "",
                    "",
                    translate_enabled=self.config.translate,
                    english_style=self.config.browser_en_style,
                    english_max_lines=self.config.browser_en_lines,
                    colors=self.config.subtitle_colors,
                    layout=self.config.subtitle_layout,
                )
            except OSError as exc:
                if preflight.obs_transport is not None:
                    preflight.obs_transport.close()
                raise ConfigError(
                    f"Unable to bind HTML subtitle overlay server on {DEFAULT_BROWSER_HOST}:{self.config.browser_port}: {exc}"
                ) from exc
        elif self.config.browser_port is not None:
            browser_overlay = BrowserOverlayServer(
                host=DEFAULT_BROWSER_HOST,
                port=self.config.browser_port,
                colors=self.config.subtitle_colors,
                layout=self.config.subtitle_layout,
            )
            owns_browser_overlay = True
            try:
                browser_overlay.start()
                browser_overlay.publish(
                    "",
                    "",
                    translate_enabled=self.config.translate,
                    english_style=self.config.browser_en_style,
                    english_max_lines=self.config.browser_en_lines,
                    colors=self.config.subtitle_colors,
                    layout=self.config.subtitle_layout,
                )
            except OSError as exc:
                if preflight.obs_transport is not None:
                    preflight.obs_transport.close()
                raise ConfigError(
                    f"Unable to bind HTML subtitle overlay server on {DEFAULT_BROWSER_HOST}:{self.config.browser_port}: {exc}"
                ) from exc

        if (
            browser_overlay is not None
            and preflight.obs_transport is not None
            and hasattr(preflight.obs_transport, "refresh_browser_sources")
        ):
            refreshed = preflight.obs_transport.refresh_browser_sources(browser_overlay.port)
            if refreshed:
                logger.info("Auto-refreshed OBS Browser Source(s): %s", ", ".join(refreshed))

        capture = create_audio_capture(
            device=preflight.device,
            sample_rate=preflight.sample_rate,
            block_ms=self.config.block_ms,
            max_backlog_ms=self.config.max_backlog_ms,
            sd_module=self._sd_module,
        )

        pipeline_ref: list[CaptionPipeline] = []
        obs_writer: OBSWriter | None = None
        if preflight.obs_transport is not None:
            extra_sources = (
                (preflight.obs_translation_source_info.name,)
                if preflight.effective_translate_mode == "separate"
                and preflight.obs_translation_source_info is not None
                else ()
            )
            obs_writer = OBSWriter(
                preflight.obs_transport,
                self.config.obs_source,
                extra_sources=extra_sources,
                coalesce_ms=self.config.coalesce_ms,
                get_current_displays=lambda: pipeline_ref[0].current_displays(),
                connected_initially=True,
            )

        if self.config.translate:
            assert preflight.openrouter_api_key is not None
            tr_factory = self._translator_factory or (
                lambda key, cfg: OpenRouterTranslator(
                    key,
                    model=cfg.translate_model,
                    keyterms=cfg.keyterms,
                    proxy=preflight.openrouter_proxy,
                )
            )
            translator = tr_factory(preflight.openrouter_api_key, self.config)
            translation_worker = TranslationWorker(
                translator,
                on_translation=lambda sid, fa_text: pipeline_ref[0].handle_translation(sid, fa_text),
            )

        target_obs_info = (
            preflight.obs_translation_source_info
            if preflight.effective_translate_mode == "separate" and preflight.obs_translation_source_info is not None
            else preflight.obs_source_info
        )
        if target_obs_info is None:
            shape_fa_for_obs = False
        elif self.config.obs_fa_shape == "on":
            shape_fa_for_obs = True
        elif self.config.obs_fa_shape == "off":
            shape_fa_for_obs = False
        else:
            shape_fa_for_obs = target_obs_info.input_kind.lower().startswith("text_ft2_source")

        pipeline = CaptionPipeline(
            state,
            obs_writer,
            obs_source=self.config.obs_source if obs_writer is not None else None,
            translation_state=translation_state,
            clause_buffer=clause_buffer,
            translation_worker=translation_worker,
            translate_obs_source=(
                preflight.obs_translation_source_info.name
                if preflight.obs_translation_source_info is not None
                else None
            ),
            translate_mode=preflight.effective_translate_mode,
            shape_fa_for_obs=shape_fa_for_obs,
            browser_overlay=browser_overlay,
            browser_en_style=self.config.browser_en_style,
            browser_en_lines=self.config.browser_en_lines,
            browser_colors=self.config.subtitle_colors,
            browser_layout=self.config.subtitle_layout,
        )
        pipeline_ref.append(pipeline)

        dg_factory = self._deepgram_connector_factory or (
            lambda key: SDKDeepgramConnector(key, proxy=preflight.deepgram_proxy)
        )
        connector = dg_factory(preflight.deepgram_api_key)
        listen_options = build_listen_options(
            sample_rate=preflight.sample_rate,
            channels=1,
            encoding="linear16",
            model=self.config.model,
            language=self.config.language,
            endpointing_ms=self.config.endpointing_ms,
            punctuate=True,
            interim_results=True,
            keyterms=self.config.keyterms,
        )

        def on_fatal(exc: Exception) -> None:
            with self._lock:
                self._fatal_errors.append(exc)
            if self._on_fatal_error is not None:
                self._on_fatal_error(exc)

        deepgram = DeepgramStreamSession(
            connector=connector,
            audio_queue=capture.queue,
            listen_options=listen_options,
            on_event=pipeline.handle_event,
            on_session_reset=pipeline.handle_deepgram_reset,
            on_fatal_error=on_fatal,
            get_session_id=pipeline.get_session_id,
            api_key_for_redaction=preflight.deepgram_api_key,
        )

        logger.info(
            "Audio input: [%s] %s | %d Hz, mono, linear16, %d ms blocks (backlog cap %d blocks / ~%d ms)",
            preflight.device.cli_id,
            preflight.device.name,
            preflight.sample_rate,
            self.config.block_ms,
            capture.queue.max_blocks,
            capture.queue.max_blocks * self.config.block_ms,
        )
        if preflight.obs_source_info is not None:
            logger.info(
                "OBS legacy output: %s:%d -> '%s' (%s, read_from_file=False)",
                self.config.obs_host,
                self.config.obs_port,
                preflight.obs_source_info.name,
                preflight.obs_source_info.input_kind,
            )
        if browser_overlay is not None:
            logger.info(
                "HTML subtitle overlay: %s/ (dual), %s/en (English, style=%s, max_lines=%d), %s/fa (Persian RTL)",
                browser_overlay.base_url,
                browser_overlay.base_url,
                self.config.browser_en_style,
                self.config.browser_en_lines,
                browser_overlay.base_url,
            )
        elif obs_writer is None:
            logger.warning("Both HTML overlay server and legacy OBS output are disabled; subtitles will only show locally.")
        if self.config.translate:
            if preflight.effective_translate_mode == "browser" and browser_overlay is not None:
                fa_target = f"{browser_overlay.base_url}/fa (and {browser_overlay.base_url}/ for dual)"
            elif preflight.obs_translation_source_info is not None:
                fa_target = preflight.obs_translation_source_info.name
            elif preflight.obs_source_info is not None:
                fa_target = self.config.obs_source
            else:
                fa_target = "local preview"
            logger.info(
                "Persian translation: enabled via OpenRouter (model=%s, mode=%s, target='%s')",
                self.config.translate_model,
                preflight.effective_translate_mode,
                fa_target,
            )
        logger.info(
            "Deepgram config: model=%s, language=%s, endpointing=%dms, keyterms=%d, line_width=%d, hold=%.1fs",
            self.config.model,
            self.config.language,
            self.config.endpointing_ms,
            len(self.config.keyterms),
            self.config.line_width,
            self.config.hold_seconds,
        )
        if preflight.deepgram_proxy is not None or preflight.openrouter_proxy is not None:
            dg_route = preflight.deepgram_proxy.redacted_url if preflight.deepgram_proxy else "direct"
            or_route = preflight.openrouter_proxy.redacted_url if preflight.openrouter_proxy else "direct"
            if self.config.translate:
                logger.info("API proxy routing: Deepgram=%s, OpenRouter=%s", dg_route, or_route)
            else:
                logger.info("API proxy routing: Deepgram=%s", dg_route)

        with self._lock:
            self._preflight = preflight
            self._state = state
            self._translation_state = translation_state
            self._clause_buffer = clause_buffer
            self._translation_worker = translation_worker
            self._obs_writer = obs_writer
            self._capture = capture
            self._deepgram_connector = connector
            self._deepgram = deepgram
            self._pipeline = pipeline
            self._browser_overlay = browser_overlay
            self._owns_browser_overlay = owns_browser_overlay
            self._running = True
            self._fatal_errors.clear()
            self._last_reported_drops = 0
            self._last_drop_log_at = 0.0

        try:
            if obs_writer is not None:
                obs_writer.start()
            if translation_worker is not None:
                translation_worker.start()
            capture.start()
            deepgram.start()
        except Exception:
            self.stop()
            raise
        return preflight

    def tick(self) -> SessionSnapshot:
        """Poll display hold/inactivity timers, surface dropped audio, and return a status snapshot."""
        with self._lock:
            pipeline = self._pipeline
            capture = self._capture

        if pipeline is not None:
            pipeline.poll_timers()

        if capture is not None:
            dropped = capture.queue.dropped_blocks
            now = time.monotonic()
            if dropped > self._last_reported_drops and (now - self._last_drop_log_at) >= 2.0:
                delta = dropped - self._last_reported_drops
                logger.warning(
                    "Dropped %d audio block(s) (~%d ms) due to backlog overflow (total dropped=%d).",
                    delta,
                    delta * self.config.block_ms,
                    dropped,
                )
                self._last_reported_drops = dropped
                self._last_drop_log_at = now

        return self.get_snapshot()

    def set_browser_en_options(self, *, style: str, lines: int) -> None:
        with self._lock:
            pipeline = self._pipeline
        if pipeline is not None:
            pipeline.set_browser_en_options(style=style, lines=lines)

    def set_browser_colors(self, colors: OverlayColors) -> None:
        with self._lock:
            pipeline = self._pipeline
        if pipeline is not None:
            pipeline.set_browser_colors(colors)

    def set_browser_layout(self, layout: OverlayLayout) -> None:
        with self._lock:
            pipeline = self._pipeline
        if pipeline is not None:
            pipeline.set_browser_layout(layout)

    def clear_captions(self) -> None:
        with self._lock:
            pipeline = self._pipeline
        if pipeline is not None:
            pipeline.clear_captions()

    def get_snapshot(self) -> SessionSnapshot:
        with self._lock:
            running = self._running
            deepgram = self._deepgram
            obs_writer = self._obs_writer
            capture = self._capture
            pipeline = self._pipeline
            translation_worker = self._translation_worker
            preflight = self._preflight

        en_text = ""
        fa_text = ""
        if pipeline is not None:
            with pipeline._lock:
                en_text = pipeline.state.display
                if pipeline.translation_state is not None:
                    fa_text = pipeline.translation_state.display

        obs_enabled = (
            preflight.obs_transport is not None
            if preflight is not None
            else self.config.obs_legacy_support
        )

        return SessionSnapshot(
            running=running,
            deepgram_connected=deepgram.is_connected if deepgram is not None else False,
            obs_connected=obs_writer.connected if obs_writer is not None else False,
            translate_mode=preflight.effective_translate_mode if preflight is not None else "off",
            translator_disabled=translation_worker.disabled if translation_worker is not None else False,
            dropped_blocks=capture.queue.dropped_blocks if capture is not None else 0,
            english_text=en_text,
            persian_text=fa_text,
            obs_enabled=obs_enabled,
        )

    def stop(self) -> None:
        """Stop capture, invalidate pending results, close Deepgram, and run bounded cleanup."""
        with self._lock:
            if (
                not self._running
                and self._capture is None
                and self._obs_writer is None
                and self._deepgram is None
                and self._browser_overlay is None
            ):
                return
            self._running = False
            capture = self._capture
            pipeline = self._pipeline
            translation_worker = self._translation_worker
            deepgram_connector = self._deepgram_connector
            deepgram = self._deepgram
            obs_writer = self._obs_writer
            preflight = self._preflight
            browser_overlay = self._browser_overlay
            owns_browser_overlay = getattr(self, "_owns_browser_overlay", True)

            self._capture = None
            self._pipeline = None
            self._translation_worker = None
            self._deepgram_connector = None
            self._deepgram = None
            self._obs_writer = None
            self._preflight = None
            self._browser_overlay = None
            self._owns_browser_overlay = False

        logger.info("Shutting down captioner...")
        if capture is not None:
            capture.stop()
        if pipeline is not None:
            pipeline.invalidate_session()
        if translation_worker is not None:
            translation_worker.stop(timeout=1.5)
        if deepgram is not None:
            deepgram.stop(timeout=2.0)
        if deepgram_connector is not None and hasattr(deepgram_connector, "close"):
            try:
                deepgram_connector.close()
            except Exception:
                pass
        if browser_overlay is not None:
            if owns_browser_overlay:
                browser_overlay.stop()
            else:
                browser_overlay.publish(
                    "",
                    "",
                    translate_enabled=self.config.translate,
                    english_style=self.config.browser_en_style,
                    english_max_lines=self.config.browser_en_lines,
                )
        if obs_writer is not None:
            obs_writer.stop(clear_timeout=1.5)
        elif preflight is not None and preflight.obs_transport is not None:
            preflight.obs_transport.close()


def run_live(
    config: CaptionerConfig,
    *,
    sd_module: Any | None = None,
    obs_transport_factory: Callable[[str, int, str], OBSTransport] | None = None,
    deepgram_connector_factory: Callable[[str], DeepgramConnector] | None = None,
    translator_factory: Callable[[str, CaptionerConfig], TextTranslator] | None = None,
) -> int:
    """Run local preflight, clear OBS caption text, and execute live captioning until stopped."""
    stop_event = threading.Event()

    def request_stop(_signum: int | None = None, _frame: Any = None) -> None:
        stop_event.set()

    controller = LiveSessionController(
        config,
        sd_module=sd_module,
        obs_transport_factory=obs_transport_factory,
        deepgram_connector_factory=deepgram_connector_factory,
        translator_factory=translator_factory,
        on_fatal_error=lambda _exc: stop_event.set(),
    )

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        controller.start()
        logger.info("Live captioning started. Type 'c' + Enter to clear captions, or press Ctrl+C to stop.")

        while not stop_event.is_set():
            controller.tick()
            cmd = _poll_stdin_command()
            if cmd in ("c", "clear"):
                controller.clear_captions()
            stop_event.wait(timeout=0.1)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        controller.stop()

    fatal = controller.fatal_errors
    if fatal:
        if isinstance(fatal[0], DeepgramAuthError):
            return 2
        return 1
    return 0
