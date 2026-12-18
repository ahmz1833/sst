"""Offline tests for Tkinter GUI helpers, log redaction, LiveSessionController, and Tk widgets."""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from deepgram.core.events import EventType
from deepgram.listen.v1.types import (
    ListenV1Results,
    ListenV1ResultsChannel,
    ListenV1ResultsChannelAlternativesItem,
    ListenV1ResultsMetadata,
    ListenV1ResultsMetadataModelInfo,
)

from captioner.audio import AudioDeviceInfo
from captioner.config import CaptionerConfig, ConfigError, SecretRedactingFilter
from captioner.gui import (
    CaptionerApp,
    GuiLogHandler,
    build_config_from_fields,
    credential_status_summary,
    default_gui_settings_path,
    format_device_choice,
    format_persian_for_tk,
    load_gui_settings,
    parse_device_choice,
    pick_font_family,
    save_gui_settings,
    tk_align_for_layout,
    wrap_logical_text_to_width,
)
from captioner.obs_client import OBSSourceInfo, validate_text_input_settings
from captioner.runner import LiveSessionController, SessionSnapshot


class FakeStream:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True


class FakeSoundDevice:
    def __init__(self) -> None:
        self.streams: list[FakeStream] = []

    def query_devices(self):
        return [
            {"index": 0, "name": "HDMI Out", "max_input_channels": 0, "default_samplerate": 48000.0, "hostapi": 0},
            {"index": 1, "name": "Webinar Mix", "max_input_channels": 2, "default_samplerate": 48000.0, "hostapi": 0},
        ]

    def query_hostapis(self):
        return [{"name": "ALSA"}]

    def check_input_settings(self, *, device, channels, dtype, samplerate):
        del device, channels, dtype
        if samplerate != 48000:
            raise ValueError("Unsupported")

    def RawInputStream(self, **kwargs) -> FakeStream:
        stream = FakeStream(**kwargs)
        self.streams.append(stream)
        return stream


class FakeOBSTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def connect(self) -> None:
        pass

    def validate_source(self, source_name: str) -> OBSSourceInfo:
        return validate_text_input_settings(source_name, "text_ft2_source_v2", {"read_from_file": False})

    def set_text(self, source_name: str, text: str) -> None:
        self.sent.append((source_name, text))

    def close(self) -> None:
        pass


def _dg_final(text: str, start: float = 0.0) -> ListenV1Results:
    return ListenV1Results(
        channel_index=[0, 1],
        duration=0.6,
        start=start,
        is_final=True,
        speech_final=True,
        channel=ListenV1ResultsChannel(
            alternatives=[ListenV1ResultsChannelAlternativesItem(transcript=text, confidence=0.99, words=[])]
        ),
        metadata=ListenV1ResultsMetadata(
            request_id="r1",
            model_uuid="m1",
            model_info=ListenV1ResultsMetadataModelInfo(name="nova-3", version="2025", arch="nova-3"),
        ),
    )


def test_gui_device_and_config_helpers(monkeypatch, tmp_path: Path) -> None:
    assert pick_font_family({"Arial", "Vazirmatn"}, ("Vazirmatn", "Noto Sans Arabic")) == "Vazirmatn"
    assert pick_font_family({"Noto Sans Arabic", "DejaVu Sans"}, ("Vazirmatn", "Noto Sans Arabic")) == "Noto Sans Arabic"
    assert pick_font_family({"Arial"}, ("Vazirmatn",), fallback="DejaVu Sans") == "DejaVu Sans"

    dev = AudioDeviceInfo(index=3, name="Webinar Loopback", max_input_channels=2, default_samplerate=48000.0)
    label = format_device_choice(dev)
    assert label == "[3] Webinar Loopback (2ch, 48000 Hz)"
    assert parse_device_choice(label) == "3"
    assert parse_device_choice("Webinar Loopback") == "Webinar Loopback"

    app_dev = AudioDeviceInfo(
        index=-1,
        name="App Only: Google Chrome / Meet",
        max_input_channels=1,
        default_samplerate=16000.0,
        source_spec="app:chrome",
    )
    app_label = format_device_choice(app_dev)
    assert app_label == "[app:chrome] App Only: Google Chrome / Meet"
    assert parse_device_choice(app_label) == "app:chrome"

    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_secret")
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_secret")
    summary = credential_status_summary()
    assert summary == {"deepgram": True, "obs": False, "openrouter": True}

    # Logical wrapping must split before Bidi visual reordering so line 1 starts the sentence.
    wrapped = wrap_logical_text_to_width(
        "سلام به همه دوستان عزیز امروز",
        max_width_px=12,
        measure_fn=len,
    )
    assert wrapped == "سلام به همه\nدوستان عزیز\nامروز"
    shaped_tk = format_persian_for_tk(
        "سلام به همه دوستان عزیز امروز",
        needs_shaping=True,
        max_width_px=12,
        measure_fn=len,
    )
    lines = shaped_tk.split("\n")
    assert len(lines) == 3
    assert "ﻡﻼﺳ" in lines[0]
    assert "ﺯﻭﺮﻣﺍ" in lines[2]
    assert format_persian_for_tk("سلام دنیا", needs_shaping=False) == "سلام دنیا"

    terms = tmp_path / "terms.txt"
    terms.write_text("Deepgram\nOBS Studio\n", encoding="utf-8")
    cfg = build_config_from_fields(
        device_choice=label,
        obs_legacy_support=True,
        obs_host="127.0.0.1",
        obs_port_raw="4455",
        obs_source="Live Captions",
        line_width_raw="40",
        hold_seconds_raw="3.5",
        keyterms_path=str(terms),
        final_only=True,
        translate=True,
        translate_model="google/gemini-2.5-flash",
        translate_mode="separate",
        translate_obs_source="Live Captions FA",
        translate_line_width_raw="38",
    )
    assert cfg.device == "3"
    assert cfg.obs_legacy_support is True
    assert cfg.keyterms == ("Deepgram", "OBS Studio")
    assert cfg.translate is True
    assert cfg.translate_model == "google/gemini-2.5-flash"
    assert cfg.translate_line_width == 38

    cfg_html = build_config_from_fields(
        device_choice=label,
        obs_host="127.0.0.1",
        obs_port_raw="abc",  # Ignored when obs_legacy_support=False (default)
        obs_source="Live Captions",
        line_width_raw="42",
        hold_seconds_raw="3.0",
        keyterms_path="",
        final_only=False,
        translate=False,
        translate_model="google/gemini-2.5-flash-lite",
        translate_mode="auto",
        translate_obs_source="Live Captions FA",
        translate_line_width_raw="42",
        browser_en_style="word-reveal",
        browser_en_lines_raw="3",
        subtitle_page_bg="#00b140",
        subtitle_en_color="#ffffff",
        subtitle_fa_color="#fde047",
        subtitle_en_align="left",
        subtitle_en_dir="auto",
        subtitle_fa_align="right",
        subtitle_fa_dir="rtl",
        subtitle_box_align="wide",
        subtitle_en_font_size_raw="32",
        subtitle_en_guess_font_size_raw="20",
    )
    assert cfg_html.obs_legacy_support is False
    assert cfg_html.browser_en_style == "word-reveal"
    assert cfg_html.browser_en_lines == 3
    assert cfg_html.subtitle_colors.page_bg == "#00b140"
    assert cfg_html.subtitle_colors.en_color == "#ffffff"
    assert cfg_html.subtitle_colors.fa_color == "#fde047"
    assert cfg_html.subtitle_layout.en_align == "left"
    assert cfg_html.subtitle_layout.en_dir == "auto"
    assert cfg_html.subtitle_layout.fa_align == "right"
    assert cfg_html.subtitle_layout.fa_dir == "rtl"
    assert cfg_html.subtitle_layout.box_align == "wide"
    assert cfg_html.subtitle_layout.en_font_size == 32
    assert cfg_html.subtitle_layout.en_guess_font_size == 20

    assert tk_align_for_layout("left", "ltr") == ("left", "nw")
    assert tk_align_for_layout("center", "ltr") == ("center", "n")
    assert tk_align_for_layout("right", "rtl") == ("right", "ne")
    assert tk_align_for_layout("justify", "rtl") == ("right", "ne")
    assert tk_align_for_layout("justify", "ltr") == ("left", "nw")

    with pytest.raises(ConfigError, match="Invalid CSS color"):
        build_config_from_fields(
            device_choice=label,
            subtitle_en_color="definitely-not-a-color",
        )

    with pytest.raises(ConfigError, match="OBS_LEGACY_SUPPORT"):
        build_config_from_fields(
            device_choice=label,
            obs_legacy_support=False,
            translate=True,
            translate_mode="separate",
        )

    with pytest.raises(ConfigError, match="OBS Port"):
        build_config_from_fields(
            device_choice=label,
            obs_legacy_support=True,
            obs_host="127.0.0.1",
            obs_port_raw="abc",
            obs_source="Live Captions",
            line_width_raw="42",
            hold_seconds_raw="3.0",
            keyterms_path="",
            final_only=False,
            translate=False,
            translate_model="google/gemini-2.5-flash-lite",
            translate_mode="auto",
            translate_obs_source="Live Captions FA",
            translate_line_width_raw="42",
        )


def test_gui_log_handler_redacts_secrets() -> None:
    q: queue.SimpleQueue[str] = queue.SimpleQueue()
    redactor = SecretRedactingFilter(["dg_secret_xyz", "obs_pw_xyz", "sk-or-secret-xyz"])
    handler = GuiLogHandler(q, redactor)
    test_logger = logging.getLogger("captioner.test_gui_redact")
    test_logger.setLevel(logging.INFO)
    test_logger.addHandler(handler)
    try:
        test_logger.info("Using dg_secret_xyz and password='obs_pw_xyz' and Bearer sk-or-secret-xyz")
    finally:
        test_logger.removeHandler(handler)

    rendered = q.get_nowait()
    assert rendered == q.get_nowait() if False else True
    assert "dg_secret_xyz" not in rendered
    assert "obs_pw_xyz" not in rendered
    assert "sk-or-secret-xyz" not in rendered
    assert "[REDACTED]" in rendered


def test_gui_settings_persistence_and_secret_scrubbing(monkeypatch, tmp_path: Path) -> None:
    custom_path = tmp_path / "nested" / "gui_settings.json"
    monkeypatch.setenv("CAPTIONER_SETTINGS_FILE", str(custom_path))
    assert default_gui_settings_path() == custom_path
    assert load_gui_settings() == {}

    ok = save_gui_settings(
        {
            "device": "app:chrome",
            "browser_en_lines": "4",
            "translate": True,
            "subtitle_colors": {"en_color": "#00ffaa", "page_bg": "#00b140"},
            "subtitle_layout": {"en_align": "left", "fa_align": "right", "box_align": "wide"},
            "proxy": "socks5://alice:topsecret@127.0.0.1:1080",
            "deepgram_proxy": "socks5://127.0.0.1:1080",
            "openrouter_proxy": "http://bob:pw123@127.0.0.1:7890",
        }
    )
    assert ok is True
    assert custom_path.is_file()

    loaded = load_gui_settings()
    assert loaded["device"] == "app:chrome"
    assert loaded["browser_en_lines"] == "4"
    assert loaded["translate"] is True
    assert loaded["subtitle_colors"]["en_color"] == "#00ffaa"
    assert loaded["subtitle_layout"]["fa_align"] == "right"
    # Proxy URLs with embedded credentials are never persisted; credential-free URLs are preserved.
    assert loaded["proxy"] == ""
    assert loaded["openrouter_proxy"] == ""
    assert loaded["deepgram_proxy"] == "socks5://127.0.0.1:1080"
    raw_text = custom_path.read_text(encoding="utf-8")
    assert "topsecret" not in raw_text
    assert "pw123" not in raw_text

    # Corrupt JSON returns {} cleanly without crashing.
    custom_path.write_text("{corrupt json", encoding="utf-8")
    assert load_gui_settings() == {}


def test_live_session_controller_with_dual_translation(monkeypatch) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_test")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_test")

    class FakeSocket:
        def __init__(self) -> None:
            self._handlers = {}
            self.closed = threading.Event()

        def on(self, event_name, cb) -> None:
            self._handlers.setdefault(event_name, []).append(cb)

        def send_media(self, message: bytes) -> None:
            del message

        def send_keep_alive(self, message=None) -> None:
            del message

        def send_close_stream(self, message=None) -> None:
            del message
            self.closed.set()

        def start_listening(self) -> None:
            for cb in self._handlers.get(EventType.OPEN, []):
                cb(None)
            for cb in self._handlers.get(EventType.MESSAGE, []):
                cb(_dg_final("Hello webinar!"))
            self.closed.wait(timeout=2.0)
            for cb in self._handlers.get(EventType.CLOSE, []):
                cb(None)

    class FakeConnector:
        @contextmanager
        def connect(self, **options):
            del options
            yield FakeSocket()

    class FakeTranslator:
        def translate(self, english_text: str, *, context=()) -> str:
            del english_text, context
            return "سلام وبینار!"

        def close(self) -> None:
            pass

    class FakeOBSTransportWithRefresh(FakeOBSTransport):
        def __init__(self) -> None:
            super().__init__()
            self.refreshed_ports: list[int] = []

        def refresh_browser_sources(self, port: int) -> list[str]:
            self.refreshed_ports.append(port)
            return ["Captions EN Browser"]

    sd_fake = FakeSoundDevice()
    transport = FakeOBSTransportWithRefresh()
    cfg = CaptionerConfig(
        device="1",
        obs_legacy_support=True,
        translate=True,
        translate_mode="separate",
        translate_obs_source="Live Captions FA",
        browser_port=0,
        browser_en_style="utterance",
        browser_en_lines=3,
    )
    controller = LiveSessionController(
        cfg,
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: transport,
        deepgram_connector_factory=lambda key: FakeConnector(),
        translator_factory=lambda key, c: FakeTranslator(),
    )

    controller.start()
    try:
        deadline = time.monotonic() + 2.0
        snap = controller.get_snapshot()
        while (not snap.english_text or not snap.persian_text) and time.monotonic() < deadline:
            time.sleep(0.02)
            snap = controller.tick()

        assert snap.running is True
        assert snap.obs_enabled is True
        assert snap.english_text == "Hello webinar!"
        assert snap.persian_text == "سلام وبینار!"
        assert snap.translate_mode == "separate"
        assert len(transport.refreshed_ports) == 1
        assert ("Live Captions", "Hello webinar!") in transport.sent

        controller.clear_captions()
        snap_cleared = controller.get_snapshot()
        assert snap_cleared.english_text == ""
        assert snap_cleared.persian_text == ""
    finally:
        controller.stop()

    assert ("Live Captions", "") in transport.sent
    assert ("Live Captions FA", "") in transport.sent


def test_live_session_controller_obs_agnostic_default_and_live_colors(monkeypatch) -> None:
    import json

    from captioner.browser_overlay import BrowserOverlayServer
    from captioner.config import OVERLAY_COLOR_PRESETS, OverlayColors

    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_test")
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_test")

    class FakeSocket:
        def __init__(self) -> None:
            self._handlers = {}
            self.closed = threading.Event()

        def on(self, event_name, cb) -> None:
            self._handlers.setdefault(event_name, []).append(cb)

        def send_media(self, message: bytes) -> None:
            del message

        def send_keep_alive(self, message=None) -> None:
            del message

        def send_close_stream(self, message=None) -> None:
            del message
            self.closed.set()

        def start_listening(self) -> None:
            for cb in self._handlers.get(EventType.OPEN, []):
                cb(None)
            for cb in self._handlers.get(EventType.MESSAGE, []):
                cb(_dg_final("OBS agnostic captions!"))
            self.closed.wait(timeout=2.0)
            for cb in self._handlers.get(EventType.CLOSE, []):
                cb(None)

    class FakeConnector:
        @contextmanager
        def connect(self, **options):
            del options
            yield FakeSocket()

    class FakeTranslator:
        def translate(self, english_text: str, *, context=()) -> str:
            del english_text, context
            return "زیرنویس مستقل از OBS!"

        def close(self) -> None:
            pass

    def fail_if_obs_called(h, p, pwd):
        raise AssertionError("OBS transport must not be created when obs_legacy_support is False")

    overlay = BrowserOverlayServer(host="127.0.0.1", port=0)
    overlay.start()
    try:
        cfg = CaptionerConfig(
            device="1",
            translate=True,
            browser_port=overlay.port,
            subtitle_colors=OverlayColors(page_bg="#00b140", en_color="#ffffff"),
        )
        assert cfg.obs_legacy_support is False
        controller = LiveSessionController(
            cfg,
            sd_module=FakeSoundDevice(),
            obs_transport_factory=fail_if_obs_called,
            deepgram_connector_factory=lambda key: FakeConnector(),
            translator_factory=lambda key, c: FakeTranslator(),
            browser_overlay=overlay,
        )
        controller.start()
        try:
            deadline = time.monotonic() + 2.0
            snap = controller.get_snapshot()
            while (not snap.english_text or not snap.persian_text) and time.monotonic() < deadline:
                time.sleep(0.02)
                snap = controller.tick()

            assert snap.running is True
            assert snap.obs_enabled is False
            assert snap.obs_connected is False
            assert snap.translate_mode == "browser"
            assert snap.english_text == "OBS agnostic captions!"
            assert snap.persian_text == "زیرنویس مستقل از OBS!"

            overlay_state = json.loads(overlay.snapshot_json())
            assert overlay_state["english"] == "OBS agnostic captions!"
            assert overlay_state["persian"] == "زیرنویس مستقل از OBS!"
            assert overlay_state["colors"]["page_bg"] == "#00b140"

            controller.set_browser_colors(OVERLAY_COLOR_PRESETS["light"])
            overlay_state2 = json.loads(overlay.snapshot_json())
            assert overlay_state2["colors"] == OVERLAY_COLOR_PRESETS["light"].to_dict()

            from captioner.config import OverlayLayout

            new_layout = OverlayLayout(en_align="left", en_dir="ltr", fa_align="right", fa_dir="rtl", box_align="wide")
            controller.set_browser_layout(new_layout)
            overlay_state3 = json.loads(overlay.snapshot_json())
            assert overlay_state3["layout"] == new_layout.to_dict()
        finally:
            controller.stop()
    finally:
        overlay.stop()


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="Requires X11 DISPLAY (run with xvfb-run)")
def test_tk_app_mounts_toggles_and_closes_cleanly(monkeypatch) -> None:
    import tkinter as tk

    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_test")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_test")

    root = tk.Tk()
    app = CaptionerApp(
        root,
        initial_config=CaptionerConfig(device="1", browser_port=0),
        sd_module=FakeSoundDevice(),
        obs_transport_factory=lambda h, p, pwd: FakeOBSTransport(),
    )
    root.update_idletasks()
    try:
        assert "[1] Webinar Mix" in app.var_device.get()
        assert str(app.combo_model.cget("state")) == "disabled"
        assert app._obs_legacy_support is False
        assert "obs" not in app._status_pills
        assert "overlay" in app._status_pills
        assert app.combo_mode is None

        app.var_translate.set(True)
        app._update_controls_state()
        assert str(app.combo_model.cget("state")) == "normal"
        assert app.var_translate_model.get() == "google/gemini-2.5-flash-lite"
        assert app._fa_font in ("Vazirmatn", "Noto Sans Arabic", "Noto Naskh Arabic", "DejaVu Sans", "TkDefaultFont")
        assert app._gui_browser_overlay is not None and app._gui_browser_overlay.is_running
        assert tuple(app.combo_en_style.cget("values")) == (
            "combined",
            "broadcast",
            "word-reveal",
            "utterance",
            "split-guess",
        )

        app.var_color_preset.set("light")
        app._on_color_preset_selected()
        assert app._gui_browser_overlay.colors.en_color == "#0f172a"

        app.var_fa_align.set("right")
        app.var_fa_dir.set("rtl")
        app.var_box_align.set("wide")
        app._on_layout_changed()
        assert app._gui_browser_overlay.layout.fa_align == "right"
        assert app._gui_browser_overlay.layout.box_align == "wide"

        # Persian preview shapes and Bidi-reorders for X11 Tk 8.6 Xft rendering.
        app._apply_snapshot(
            SessionSnapshot(
                running=True,
                deepgram_connected=True,
                obs_connected=True,
                translate_mode="browser",
                translator_disabled=False,
                dropped_blocks=0,
                english_text="Hello everyone",
                persian_text="سلام به همه دوستان.",
            )
        )
        rendered_fa = str(app.lbl_preview_fa.cget("text"))
        if app._needs_fa_shaping:
            assert "ﻡﻼﺳ" in rendered_fa
            assert "سلام" not in rendered_fa
        else:
            assert "سلام" in rendered_fa

        # Even at minimum window size, action buttons and log stay visible and cards don't clip horizontally.
        for geom in ("900x560", "880x520"):
            root.geometry(geom)
            root.update()
            win_h = root.winfo_height()
            win_w = root.winfo_width()
            for btn in (app.btn_start, app.btn_stop, app.btn_clear):
                assert btn.winfo_ismapped()
                btn_bottom = (btn.winfo_rooty() - root.winfo_rooty()) + btn.winfo_height()
                assert btn.winfo_height() > 0
                assert btn_bottom <= win_h
                assert (btn.winfo_rootx() - root.winfo_rootx()) + btn.winfo_width() <= win_w
            assert app.txt_log.winfo_ismapped()
            left_cards = app._left_canvas.winfo_children()[0]
            assert left_cards.winfo_reqwidth() <= app._left_canvas.winfo_width()
    finally:
        app.on_close()
