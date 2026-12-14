"""Offline tests for OBS validation, serialized coalescing writer, stalls, and recovery."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from captioner.obs_client import (
    OBSConnectionError,
    OBSSourceError,
    OBSSourceInfo,
    OBSWebSocketTransport,
    OBSWriter,
    validate_text_input_settings,
)


class FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeOBSTransport:
    def __init__(
        self,
        *,
        fail_set_text: bool = False,
        fail_connect: bool = False,
        stall_event: threading.Event | None = None,
        source_kind: str = "text_ft2_source_v2",
        read_from_file: bool = False,
    ) -> None:
        self.fail_set_text = fail_set_text
        self.fail_connect = fail_connect
        self.stall_event = stall_event
        self.source_kind = source_kind
        self.read_from_file = read_from_file
        self.connect_calls = 0
        self.close_calls = 0
        self.sent_texts: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.in_flight_started = threading.Event()
        self._lock = threading.Lock()

    def connect(self) -> None:
        self.connect_calls += 1
        if self.fail_connect:
            raise OBSConnectionError("Simulated OBS offline")

    def validate_source(self, source_name: str) -> OBSSourceInfo:
        return validate_text_input_settings(
            source_name,
            self.source_kind,
            {"read_from_file": self.read_from_file, "text": ""},
        )

    def set_text(self, source_name: str, text: str) -> None:
        del source_name
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.in_flight_started.set()
        try:
            if self.stall_event is not None:
                self.stall_event.wait(timeout=2.0)
            if self.fail_set_text:
                raise OBSConnectionError("Simulated OBS disconnect")
            with self._lock:
                self.sent_texts.append(text)
        finally:
            with self._lock:
                self.in_flight -= 1

    def close(self) -> None:
        self.close_calls += 1


def test_validate_text_input_rejects_file_backed_and_non_text() -> None:
    ok = validate_text_input_settings("Live Captions", "text_gdiplus_v3", {"read_from_file": False})
    assert ok.name == "Live Captions"
    assert ok.read_from_file is False

    with pytest.raises(OBSSourceError, match="Read from file"):
        validate_text_input_settings("Live Captions", "text_ft2_source_v2", {"read_from_file": True})

    with pytest.raises(OBSSourceError, match="browser_source"):
        validate_text_input_settings("Slides", "browser_source", {})


def test_obs_transport_preserves_formatting_with_overlay_true() -> None:
    calls: list[tuple[str, dict, bool]] = []

    class MockReqClient:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        def get_input_settings(self, name: str):
            assert name == "Live Captions"
            return SimpleNamespace(input_kind="text_ft2_source_v2", input_settings={"read_from_file": False})

        def set_input_settings(self, name: str, settings: dict, overlay: bool) -> None:
            calls.append((name, settings, overlay))

        def disconnect(self) -> None:
            pass

    with patch("captioner.obs_client.obs.ReqClient", MockReqClient):
        transport = OBSWebSocketTransport("127.0.0.1", 4455, "secret")
        transport.connect()
        info = transport.validate_source("Live Captions")
        assert info.input_kind == "text_ft2_source_v2"
        transport.set_text("Live Captions", "Hello OBS")
        transport.close()

    assert calls == [("Live Captions", {"text": "Hello OBS"}, True)]


def test_coalesces_interims_prioritizes_finals_and_skips_identical() -> None:
    clock = FakeClock(10.0)
    transport = FakeOBSTransport()
    writer = OBSWriter(transport, "Live Captions", coalesce_ms=250, clock=clock)

    # First interim sends immediately.
    writer.submit("Hello", revision=1, is_priority=False)
    assert writer.step() is True
    assert transport.sent_texts == ["Hello"]

    # Rapid interims within 250ms are coalesced to the latest one.
    writer.submit("Hello world", revision=2, is_priority=False)
    writer.submit("Hello world today", revision=3, is_priority=False)
    clock.advance(0.10)
    assert writer.step() is False  # Coalescing wait.

    clock.advance(0.16)
    assert writer.step() is True
    assert transport.sent_texts == ["Hello", "Hello world today"]

    # Identical text is skipped.
    assert writer.submit("Hello world today", revision=4, is_priority=False) is False

    # Priority final bypasses the 250ms coalesce window immediately.
    writer.submit("Hello world today!", revision=5, is_priority=True)
    clock.advance(0.01)
    assert writer.step() is True
    assert transport.sent_texts == ["Hello", "Hello world today", "Hello world today!"]

    # Delayed interim with older revision cannot overwrite newer final.
    assert writer.submit("Stale interim", revision=4, is_priority=False) is False
    assert writer.step() is False
    assert transport.sent_texts[-1] == "Hello world today!"


def test_obs_stall_keeps_single_in_flight_and_single_pending_latest() -> None:
    stall = threading.Event()
    transport = FakeOBSTransport(stall_event=stall)
    writer = OBSWriter(transport, "Live Captions", coalesce_ms=250)
    writer.start()
    try:
        writer.submit("First", revision=1, is_priority=True)
        assert transport.in_flight_started.wait(timeout=1.0)

        # While "First" is stalled in flight, queue several newer updates.
        writer.submit("Interim A", revision=2, is_priority=False)
        writer.submit("Interim B", revision=3, is_priority=False)
        writer.submit("Final C", revision=4, is_priority=True)

        # Release stalled OBS call.
        stall.set()
        deadline = time.monotonic() + 2.0
        while len(transport.sent_texts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)

        assert transport.max_in_flight == 1
        assert transport.sent_texts == ["First", "Final C"]
    finally:
        stall.set()
        writer.stop(clear_timeout=0.5)


def test_obs_reconnect_publishes_only_current_display_including_empty_after_expiry() -> None:
    clock = FakeClock(0.0)
    transport = FakeOBSTransport(fail_set_text=True)
    current = {"display": "Active caption", "revision": 5}

    writer = OBSWriter(
        transport,
        "Live Captions",
        coalesce_ms=250,
        reconnect_initial_seconds=0.5,
        clock=clock,
        get_current_display=lambda: (current["display"], current["revision"]),
    )

    writer.submit("Active caption", revision=5, is_priority=True)
    assert writer.step() is True
    assert writer.connected is False
    assert transport.sent_texts == []

    # During outage, caption expires to empty string at revision 6.
    current["display"] = ""
    current["revision"] = 6

    # Reconnect succeeds once OBS returns.
    transport.fail_set_text = False
    clock.advance(0.6)
    assert writer.step() is True  # Reconnect + validate + enqueue current display.
    assert writer.connected is True
    assert writer.step() is True  # Publish current display ("").
    assert transport.sent_texts == [""]


def test_obs_transport_refreshes_matching_local_browser_sources() -> None:
    refreshed_calls: list[tuple[str, str]] = []

    class MockReqClient:
        def __init__(self, **kwargs) -> None:
            del kwargs

        def get_input_list(self, kind: str | None = None):
            assert kind == "browser_source"
            return SimpleNamespace(
                inputs=[
                    {"inputName": "Captions EN Browser"},
                    {"inputName": "Captions FA Browser"},
                    {"inputName": "Other Browser"},
                    {"inputName": "Remote Browser"},
                ]
            )

        def get_input_settings(self, name: str):
            urls = {
                "Captions EN Browser": "http://127.0.0.1:8765/en?style=utterance",
                "Captions FA Browser": "http://localhost:8765/fa",
                "Other Browser": "http://127.0.0.1:9999/",
                "Remote Browser": "https://example.com/widget",
            }
            return SimpleNamespace(input_kind="browser_source", input_settings={"url": urls[name]})

        def press_input_properties_button(self, input_name: str, prop_name: str) -> None:
            refreshed_calls.append((input_name, prop_name))

        def disconnect(self) -> None:
            pass

    with patch("captioner.obs_client.obs.ReqClient", MockReqClient):
        transport = OBSWebSocketTransport("127.0.0.1", 4455, "secret")
        transport.connect()
        refreshed = transport.refresh_browser_sources(8765)
        transport.close()

    assert refreshed == ["Captions EN Browser", "Captions FA Browser"]
    assert refreshed_calls == [
        ("Captions EN Browser", "refreshnocache"),
        ("Captions FA Browser", "refreshnocache"),
    ]
