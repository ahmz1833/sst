"""End-to-end offline tests for CaptionPipeline, CLI preflight, and secret redaction."""

from __future__ import annotations

import io
import logging
from pathlib import Path

from captioner.cli import main
from captioner.config import configure_logging
from captioner.obs_client import OBSAuthError, OBSConnectionError, OBSSourceInfo, OBSWriter, validate_text_input_settings
from captioner.runner import CaptionPipeline
from captioner.state import CaptionState, TranscriptEvent


class FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeSoundDevice:
    def __init__(self, devices, supported_rates_by_id=None) -> None:
        self._devices = devices
        self._supported = supported_rates_by_id or {}

    def query_devices(self):
        return self._devices

    def query_hostapis(self):
        return [{"name": "ALSA"}]

    def check_input_settings(self, *, device, channels, dtype, samplerate):
        assert channels == 1
        assert dtype == "int16"
        allowed = self._supported.get(device)
        if allowed is not None and samplerate not in allowed:
            raise ValueError(f"Unsupported rate {samplerate}")


def _sample_devices():
    return [
        {"index": 0, "name": "HDMI Output", "max_input_channels": 0, "default_samplerate": 48000.0, "hostapi": 0},
        {"index": 1, "name": "USB Mix Loopback", "max_input_channels": 2, "default_samplerate": 48000.0, "hostapi": 0},
        {"index": 2, "name": "USB Headset Mic", "max_input_channels": 1, "default_samplerate": 16000.0, "hostapi": 0},
        {"index": 3, "name": "Webinar Virtual Mix", "max_input_channels": 2, "default_samplerate": 48000.0, "hostapi": 0},
    ]


class FakeOBSTransport:
    def __init__(
        self,
        *,
        read_from_file: bool = False,
        fail_set_text: bool = False,
        existing_sources: set[str] | None = None,
    ) -> None:
        self.read_from_file = read_from_file
        self.fail_set_text = fail_set_text
        self.existing_sources = existing_sources
        self.sent_texts: list[str] = []
        self.sent_by_source: list[tuple[str, str]] = []

    def connect(self) -> None:
        pass

    def validate_source(self, source_name: str) -> OBSSourceInfo:
        if self.existing_sources is not None and source_name not in self.existing_sources:
            from captioner.obs_client import OBSSourceError

            raise OBSSourceError(
                f"OBS input '{source_name}' was not found. Create a Text source named '{source_name}' in OBS."
            )
        return validate_text_input_settings(
            source_name,
            "text_ft2_source_v2",
            {"read_from_file": self.read_from_file, "text": ""},
        )

    def set_text(self, source_name: str, text: str) -> None:
        if self.fail_set_text:
            raise OBSConnectionError("Simulated OBS disconnect")
        self.sent_texts.append(text)
        self.sent_by_source.append((source_name, text))

    def close(self) -> None:
        pass


def test_end_to_end_pipeline_with_synthetic_events_and_outage() -> None:
    clock = FakeClock(0.0)
    transport = FakeOBSTransport()
    state = CaptionState(line_width=42, hold_seconds=3.0, inactivity_seconds=4.0)
    pipeline_holder: list[CaptionPipeline] = []

    writer = OBSWriter(
        transport,
        "Live Captions",
        coalesce_ms=250,
        reconnect_initial_seconds=0.5,
        clock=clock,
        get_current_display=lambda: pipeline_holder[0].current_display(),
    )
    pipeline = CaptionPipeline(state, writer, clock=clock)
    pipeline_holder.append(pipeline)

    # Interim -> final -> hold expiry.
    pipeline.handle_event(TranscriptEvent(session_id=1, text="Hello", is_final=False, start=0.0, duration=0.3))
    writer.step()
    assert transport.sent_texts == ["Hello"]

    clock.advance(0.1)
    pipeline.handle_event(
        TranscriptEvent(session_id=1, text="Hello world.", is_final=True, speech_final=True, start=0.0, duration=0.6)
    )
    writer.step()
    assert transport.sent_texts == ["Hello", "Hello world."]

    # Hold expires at t=3.1.
    clock.advance(3.0)
    pipeline.poll_timers()
    writer.step()
    assert transport.sent_texts == ["Hello", "Hello world.", ""]

    # Simulate Deepgram reset wiping any in-progress caption.
    clock.advance(1.0)
    pipeline.handle_event(TranscriptEvent(session_id=1, text="Talking", is_final=False, start=4.0, duration=0.3))
    writer.step()
    assert transport.sent_texts[-1] == "Talking"

    pipeline.handle_deepgram_reset(old_session_id=1)
    writer.step()
    assert transport.sent_texts[-1] == ""

    # Operator clear invalidates any older revision and clears OBS.
    clock.advance(0.3)
    pipeline.handle_event(TranscriptEvent(session_id=2, text="Active text", is_final=False, start=0.0, duration=0.4))
    writer.step()
    assert transport.sent_texts[-1] == "Active text"
    stale_rev = state.revision

    pipeline.clear_captions()
    # A delayed interim with the pre-clear revision must be rejected by OBSWriter.
    assert writer.submit("Delayed pre-clear", revision=stale_rev, is_priority=False) is False
    writer.step()
    assert transport.sent_texts[-1] == ""


def test_pipeline_obs_agnostic_without_obs_writer() -> None:
    import json

    from captioner.browser_overlay import BrowserOverlayServer
    from captioner.config import OVERLAY_COLOR_PRESETS, OverlayColors
    from captioner.translator import TranslationState

    clock = FakeClock(0.0)
    overlay = BrowserOverlayServer(host="127.0.0.1", port=0, colors=OverlayColors(en_color="#00ff88"))
    en_state = CaptionState(line_width=42, hold_seconds=3.0)
    fa_state = TranslationState(line_width=42, hold_seconds=3.5)
    pipeline = CaptionPipeline(
        en_state,
        obs_writer=None,
        clock=clock,
        translation_state=fa_state,
        translate_mode="browser",
        browser_overlay=overlay,
        browser_colors=OverlayColors(en_color="#00ff88"),
    )

    pipeline.handle_event(
        TranscriptEvent(session_id=1, text="Hello world.", is_final=True, speech_final=True, start=0.0, duration=0.5)
    )
    pipeline.handle_translation(1, "سلام دنیا.")
    snap = json.loads(overlay.snapshot_json())
    assert snap["english"] == "Hello world."
    assert snap["persian"] == "سلام دنیا."
    assert snap["colors"]["en_color"] == "#00ff88"
    assert pipeline.current_displays() == {}

    pipeline.set_browser_colors(OVERLAY_COLOR_PRESETS["light"])
    snap_light = json.loads(overlay.snapshot_json())
    assert snap_light["colors"] == OVERLAY_COLOR_PRESETS["light"].to_dict()

    pipeline.clear_captions()
    snap_cleared = json.loads(overlay.snapshot_json())
    assert snap_cleared["english"] == ""
    assert snap_cleared["persian"] == ""


def test_run_live_obs_agnostic_default_and_legacy_obs_opt_in(monkeypatch) -> None:
    import os
    import signal
    import threading
    import time
    from contextlib import contextmanager
    from deepgram.core.events import EventType

    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_secret_live_check")
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)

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

    class LiveFakeSD(FakeSoundDevice):
        def __init__(self) -> None:
            super().__init__(_sample_devices(), supported_rates_by_id={3: {48000}})
            self.streams: list[FakeStream] = []

        def RawInputStream(self, **kwargs) -> FakeStream:
            s = FakeStream(**kwargs)
            self.streams.append(s)
            return s

    class FakeLiveSocket:
        def __init__(self) -> None:
            self._handlers = {}
            self.closed = threading.Event()
            self.close_streams = 0

        def on(self, event_name, cb) -> None:
            self._handlers.setdefault(event_name, []).append(cb)

        def send_media(self, message: bytes) -> None:
            del message

        def send_keep_alive(self, message=None) -> None:
            del message

        def send_close_stream(self, message=None) -> None:
            del message
            self.close_streams += 1
            self.closed.set()

        def start_listening(self) -> None:
            for cb in self._handlers.get(EventType.OPEN, []):
                cb(None)
            self.closed.wait(timeout=2.0)
            for cb in self._handlers.get(EventType.CLOSE, []):
                cb(None)

    class FakeLiveConnector:
        def __init__(self) -> None:
            self.sockets: list[FakeLiveSocket] = []

        @contextmanager
        def connect(self, **options):
            assert options["model"] == "nova-3"
            assert options["sample_rate"] == "48000"
            sock = FakeLiveSocket()
            self.sockets.append(sock)
            yield sock

    def _run_and_stop(argv, *, obs_factory):
        sd_fake = LiveFakeSD()
        connector = FakeLiveConnector()

        def trigger_sigint() -> None:
            deadline = time.monotonic() + 2.0
            while not connector.sockets and time.monotonic() < deadline:
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGINT)

        stopper = threading.Thread(target=trigger_sigint, daemon=True)
        stopper.start()
        rc = main(
            argv,
            sd_module=sd_fake,
            obs_transport_factory=obs_factory,
            deepgram_connector_factory=lambda key: connector,
            dotenv_path=None,
            api_key_file=None,
        )
        stopper.join(timeout=1.0)
        return rc, sd_fake, connector

    # 1. Default (OBS_LEGACY_SUPPORT=false): runs without OBS_WEBSOCKET_PASSWORD or OBS transport.
    obs_called = {"count": 0}

    def fail_if_obs_called(h, p, pwd):
        obs_called["count"] += 1
        raise AssertionError("OBS transport should not be opened when OBS_LEGACY_SUPPORT is false")

    rc_default, sd_default, conn_default = _run_and_stop(
        ["run", "--device", "3", "--browser-port", "0", "--subtitle-en-color", "#00ff88"],
        obs_factory=fail_if_obs_called,
    )
    assert rc_default == 0
    assert obs_called["count"] == 0
    assert sd_default.streams[0].started is True
    assert sd_default.streams[0].stopped is True
    assert sd_default.streams[0].closed is True
    assert conn_default.sockets[0].close_streams == 1

    # 2. Legacy OBS opt-in via OBS_LEGACY_SUPPORT=true: clears OBS on startup and shutdown.
    monkeypatch.setenv("OBS_LEGACY_SUPPORT", "true")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_secret_live_check")
    transport = FakeOBSTransport()
    rc_obs, sd_obs, conn_obs = _run_and_stop(
        ["run", "--device", "3", "--browser-port", "0"],
        obs_factory=lambda h, p, pwd: transport,
    )
    assert rc_obs == 0
    assert sd_obs.streams[0].closed is True
    assert conn_obs.sockets[0].close_streams == 1
    assert transport.sent_texts[0] == ""  # Startup clear.
    assert transport.sent_texts[-1] == ""  # Bounded final clear.


def test_cli_devices_without_credentials(monkeypatch) -> None:
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)

    sd_fake = FakeSoundDevice(_sample_devices())
    out = io.StringIO()
    err = io.StringIO()
    rc = main(["devices"], sd_module=sd_fake, stdout=out, stderr=err, dotenv_path=None, api_key_file=None)
    assert rc == 0
    text = out.getvalue()
    assert "Webinar Virtual Mix" in text
    assert "HDMI Output" not in text


def test_cli_check_validates_obs_agnostic_default_and_legacy_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)

    sd_fake = FakeSoundDevice(_sample_devices(), supported_rates_by_id={3: {48000}})
    out = io.StringIO()
    err = io.StringIO()

    def fail_if_obs_called(h, p, pwd):
        raise AssertionError("OBS must not be contacted when OBS_LEGACY_SUPPORT is false")

    # 1. Default OBS-agnostic check requires neither Deepgram nor OBS password.
    rc = main(
        [
            "check",
            "--device",
            "3",
            "--no-meter",
            "--subtitle-preset",
            "chroma-green",
            "--subtitle-en-color",
            "#00ffaa",
        ],
        sd_module=sd_fake,
        obs_transport_factory=fail_if_obs_called,
        stdout=out,
        stderr=err,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc == 0
    assert "OK: Audio source [3]" in out.getvalue()
    assert "OBS_LEGACY_SUPPORT=false" in out.getvalue()
    assert "HTML subtitle overlay" in out.getvalue()

    # 2. Invalid color flag fails preflight cleanly.
    err_color = io.StringIO()
    rc_color = main(
        ["check", "--device", "3", "--no-meter", "--subtitle-en-color", "not-a-color"],
        sd_module=sd_fake,
        obs_transport_factory=fail_if_obs_called,
        stderr=err_color,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc_color == 1
    assert "Invalid CSS color" in err_color.getvalue()

    # 3. OBS-only translate mode fails cleanly when OBS_LEGACY_SUPPORT=false.
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_test")
    err_mode = io.StringIO()
    rc_mode = main(
        ["check", "--device", "3", "--no-meter", "--translate", "--translate-mode", "separate"],
        sd_module=sd_fake,
        obs_transport_factory=fail_if_obs_called,
        stderr=err_mode,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc_mode == 1
    assert "OBS_LEGACY_SUPPORT=true" in err_mode.getvalue()

    # 4. Invalid OBS_LEGACY_SUPPORT env value fails cleanly.
    monkeypatch.setenv("OBS_LEGACY_SUPPORT", "maybe")
    err_bool = io.StringIO()
    rc_bool = main(
        ["check", "--device", "3", "--no-meter"],
        sd_module=sd_fake,
        obs_transport_factory=fail_if_obs_called,
        stderr=err_bool,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc_bool == 1
    assert "OBS_LEGACY_SUPPORT" in err_bool.getvalue()

    # 5. Legacy OBS mode via OBS_LEGACY_SUPPORT=true validates OBS without Deepgram key.
    monkeypatch.setenv("OBS_LEGACY_SUPPORT", "true")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "super_secret_obs_pw")
    transport = FakeOBSTransport()
    out_obs = io.StringIO()
    err_obs = io.StringIO()
    rc_obs = main(
        ["check", "--device", "3", "--no-meter"],
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: transport,
        stdout=out_obs,
        stderr=err_obs,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc_obs == 0
    assert "OK: Audio source [3]" in out_obs.getvalue()
    assert "read_from_file=False" in out_obs.getvalue()
    assert "super_secret_obs_pw" not in out_obs.getvalue()


def test_cli_run_preflight_blocks_billable_deepgram_on_bad_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_secret_123")
    monkeypatch.setenv("OBS_LEGACY_SUPPORT", "true")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_secret_456")

    sd_fake = FakeSoundDevice(_sample_devices(), supported_rates_by_id={3: {48000}})
    deepgram_called = {"count": 0}

    def fail_if_called(api_key: str):
        deepgram_called["count"] += 1
        raise AssertionError("Deepgram should not be opened when local preflight fails")

    # 1. File-backed OBS source fails before Deepgram (in legacy OBS mode).
    err = io.StringIO()
    rc = main(
        ["run", "--device", "3"],
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: FakeOBSTransport(read_from_file=True),
        deepgram_connector_factory=fail_if_called,
        stderr=err,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc == 1
    assert "Read from file" in err.getvalue()
    assert deepgram_called["count"] == 0

    # 2. Bad OBS password fails before Deepgram (in legacy OBS mode).
    class BadAuthTransport(FakeOBSTransport):
        def connect(self) -> None:
            raise OBSAuthError("OBS WebSocket authentication failed at 127.0.0.1:4455")

    err2 = io.StringIO()
    rc2 = main(
        ["run", "--device", "3"],
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: BadAuthTransport(),
        deepgram_connector_factory=fail_if_called,
        stderr=err2,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc2 == 1
    assert "authentication failed" in err2.getvalue()
    assert deepgram_called["count"] == 0

    # 3. Missing keyterms file fails before Deepgram (in default OBS-agnostic mode).
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    err3 = io.StringIO()
    rc3 = main(
        ["run", "--device", "3", "--keyterms-file", str(tmp_path / "nope.txt")],
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: FakeOBSTransport(),
        deepgram_connector_factory=fail_if_called,
        stderr=err3,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc3 == 1
    assert "Keyterms file not found" in err3.getvalue()
    assert deepgram_called["count"] == 0


def test_cli_loads_dotenv_without_overwriting_exported_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)
    monkeypatch.setenv("OBS_CAPTION_SOURCE", "Explicit Shell Source")

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# Local credentials\n"
        "OBS_LEGACY_SUPPORT=true\n"
        'export OBS_WEBSOCKET_PASSWORD="pw#from_dotenv"\n'
        "OBS_CAPTION_SOURCE=Ignored Dotenv Source\n"
        "OBS_WEBSOCKET_PORT=4466\n",
        encoding="utf-8",
    )

    seen_conn: dict[str, object] = {}

    class CapturingTransport(FakeOBSTransport):
        def validate_source(self, source_name: str) -> OBSSourceInfo:
            seen_conn["source"] = source_name
            return super().validate_source(source_name)

    def make_transport(host: str, port: int, pwd: str) -> CapturingTransport:
        seen_conn["host"] = host
        seen_conn["port"] = port
        seen_conn["pwd"] = pwd
        return CapturingTransport()

    sd_fake = FakeSoundDevice(_sample_devices(), supported_rates_by_id={3: {48000}})
    out = io.StringIO()
    err = io.StringIO()

    rc = main(
        ["check", "--device", "3", "--no-meter"],
        sd_module=sd_fake,
        obs_transport_factory=make_transport,
        stdout=out,
        stderr=err,
        dotenv_path=dotenv,
        api_key_file=None,
    )
    assert rc == 0
    assert seen_conn["pwd"] == "pw#from_dotenv"
    assert seen_conn["port"] == 4466
    assert seen_conn["source"] == "Explicit Shell Source"
    assert "pw#from_dotenv" not in out.getvalue()
    assert "pw#from_dotenv" not in err.getvalue()


def test_dual_obs_captions_separate_and_combined_modes(monkeypatch, tmp_path: Path) -> None:
    from captioner.translator import TranslationClauseBuffer, TranslationState

    # 1. Separate mode: English -> Live Captions, Persian -> Live Captions FA simultaneously.
    clock = FakeClock(0.0)
    transport = FakeOBSTransport(existing_sources={"Live Captions", "Live Captions FA"})
    en_state = CaptionState(line_width=42, hold_seconds=3.0)
    fa_state = TranslationState(line_width=42, hold_seconds=3.5)
    clause_buf = TranslationClauseBuffer()
    writer = OBSWriter(
        transport,
        "Live Captions",
        extra_sources=("Live Captions FA",),
        coalesce_ms=250,
        clock=clock,
    )
    pipeline = CaptionPipeline(
        en_state,
        writer,
        clock=clock,
        translation_state=fa_state,
        clause_buffer=clause_buf,
        translate_obs_source="Live Captions FA",
        translate_mode="separate",
    )

    pipeline.handle_event(
        TranscriptEvent(session_id=1, text="Hello everyone.", is_final=True, speech_final=True, start=0.0, duration=0.8)
    )
    pipeline.handle_translation(1, "سلام به همه.")
    writer.step()
    writer.step()

    assert ("Live Captions", "Hello everyone.") in transport.sent_by_source
    assert ("Live Captions FA", "سلام به همه.") in transport.sent_by_source

    pipeline.clear_captions()
    writer.step()
    writer.step()
    assert transport.sent_by_source[-2:] == [("Live Captions", ""), ("Live Captions FA", "")]

    # 2. Combined mode: English + Persian stacked inside Live Captions.
    transport_c = FakeOBSTransport(existing_sources={"Live Captions"})
    en_c = CaptionState(line_width=42, hold_seconds=3.0)
    fa_c = TranslationState(line_width=42, hold_seconds=3.5)
    writer_c = OBSWriter(transport_c, "Live Captions", coalesce_ms=250, clock=clock)
    pipeline_c = CaptionPipeline(
        en_c,
        writer_c,
        clock=clock,
        translation_state=fa_c,
        translate_mode="combined",
    )
    pipeline_c.handle_event(
        TranscriptEvent(session_id=1, text="Welcome.", is_final=True, speech_final=True, start=0.0, duration=0.5)
    )
    writer_c.step()
    assert transport_c.sent_by_source[-1] == ("Live Captions", "Welcome.")

    pipeline_c.handle_translation(1, "خوش آمدید.")
    writer_c.step()
    assert transport_c.sent_by_source[-1] == ("Live Captions", "Welcome.\nخوش آمدید.")

    # 2b. When shape_fa_for_obs=True (e.g. Linux text_ft2_source_v2), OBS gets shaped text while state stays logical.
    from captioner.translator import shape_persian_for_obs_ft2

    transport_ft2 = FakeOBSTransport(existing_sources={"Live Captions", "Live Captions FA"})
    writer_ft2 = OBSWriter(
        transport_ft2,
        "Live Captions",
        extra_sources=("Live Captions FA",),
        coalesce_ms=250,
        clock=clock,
    )
    pipeline_ft2 = CaptionPipeline(
        CaptionState(line_width=42, hold_seconds=3.0),
        writer_ft2,
        clock=clock,
        translation_state=TranslationState(line_width=42, hold_seconds=3.5),
        translate_obs_source="Live Captions FA",
        translate_mode="separate",
        shape_fa_for_obs=True,
    )
    pipeline_ft2.handle_translation(1, "سلام به همه.")
    writer_ft2.step()
    expected_shaped = shape_persian_for_obs_ft2("سلام به همه.")
    assert transport_ft2.sent_by_source[-1] == ("Live Captions FA", expected_shaped)
    assert pipeline_ft2.translation_state.display == "سلام به همه."

    # 3. CLI auto mode picks 'browser' in OBS-agnostic mode (no OBS password needed) and in legacy OBS fallback.
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    api_file = tmp_path / "api"
    api_file.write_text("sk-or-v1-test-bare-key\n", encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    sd_fake = FakeSoundDevice(_sample_devices(), supported_rates_by_id={3: {48000}})
    out = io.StringIO()
    err = io.StringIO()
    rc = main(
        ["check", "--device", "3", "--no-meter", "--translate", "--translate-model", "google/gemini-2.5-flash"],
        sd_module=sd_fake,
        stdout=out,
        stderr=err,
        dotenv_path=None,
        api_key_file=api_file,
    )
    assert rc == 0
    assert "mode=browser" in out.getvalue()
    assert "google/gemini-2.5-flash" in out.getvalue()
    assert "sk-or-v1-test-bare-key" not in out.getvalue()

    # Legacy OBS auto mode also falls back to 'browser' when Live Captions FA does not exist.
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_pw")
    out_legacy = io.StringIO()
    err_legacy = io.StringIO()
    rc_legacy = main(
        [
            "check",
            "--obs-legacy-support",
            "--device",
            "3",
            "--no-meter",
            "--translate",
            "--translate-model",
            "google/gemini-2.5-flash",
        ],
        sd_module=sd_fake,
        obs_transport_factory=lambda h, p, pwd: FakeOBSTransport(existing_sources={"Live Captions"}),
        stdout=out_legacy,
        stderr=err_legacy,
        dotenv_path=None,
        api_key_file=api_file,
    )
    assert rc_legacy == 0
    assert "mode=browser" in out_legacy.getvalue()

    # 4. Pipeline sends full finalized English text to translator even when English OBS wraps to 2 lines.
    translated_clauses: list[str] = []

    class RecordingWorker:
        def enqueue(self, session_id: int, text: str) -> bool:
            del session_id
            translated_clauses.append(text)
            return True

        def invalidate(self) -> None:
            pass

    long_sentence = (
        "This very long opening sentence clearly has way more words than two forty two "
        "character English caption lines can display simultaneously."
    )
    p_full = CaptionPipeline(
        CaptionState(line_width=42, hold_seconds=3.0),
        OBSWriter(FakeOBSTransport(), "Live Captions", clock=clock),
        clock=clock,
        translation_state=TranslationState(line_width=52, max_lines=3, hold_seconds=5.0),
        clause_buffer=TranslationClauseBuffer(),
        translation_worker=RecordingWorker(),  # type: ignore[arg-type]
        translate_mode="browser",
    )
    p_full.handle_event(
        TranscriptEvent(session_id=1, text=long_sentence, is_final=True, speech_final=True, start=0.0, duration=4.0)
    )
    assert translated_clauses == [long_sentence]


def test_secret_redaction_blocks_obsws_password_and_deepgram_key(monkeypatch) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg_live_secret_token_999")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_pw_secret_888")

    configure_logging(verbose=True)
    buf = io.StringIO()
    root = logging.getLogger()
    for h in root.handlers:
        h.stream = buf  # type: ignore[attr-defined]

    # Simulate obsws-python INFO log (must be suppressed) and WARNING log with password.
    obs_log = logging.getLogger("obsws_python.baseclient.ObsClient")
    obs_log.info("Connecting with parameters: host='127.0.0.1' port=4455 password='obs_pw_secret_888'")
    obs_log.warning("Reconnect failed with password='obs_pw_secret_888'")

    app_log = logging.getLogger("captioner.test")
    app_log.error("Failed auth Authorization: Token dg_live_secret_token_999")

    logged = buf.getvalue()
    assert "obs_pw_secret_888" not in logged
    assert "dg_live_secret_token_999" not in logged
    assert "[REDACTED]" in logged
