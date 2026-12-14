"""Offline tests for the local OBS Browser Source HTTP + SSE overlay server."""

from __future__ import annotations

import json
import threading
import time

import httpx

from captioner.browser_overlay import BrowserOverlayServer


def test_browser_overlay_serves_html_state_and_live_sse() -> None:
    server = BrowserOverlayServer(host="127.0.0.1", port=0)
    server.start()
    try:
        base = server.base_url
        with httpx.Client(timeout=3.0) as client:
            r_both = client.get(f"{base}/")
            assert r_both.status_code == 200
            assert "Vazirmatn" in r_both.text
            assert 'id="en-box"' in r_both.text
            assert 'id="fa-box"' in r_both.text

            r_fa = client.get(f"{base}/fa")
            assert r_fa.status_code == 200
            assert 'dir="rtl"' in r_fa.text
            assert "renderPersianSegments" in r_fa.text
            assert 'id="en-box"' not in r_fa.text

            r_en = client.get(f"{base}/en")
            assert r_en.status_code == 200
            assert 'id="en-box"' in r_en.text
            assert 'id="en-track"' in r_en.text
            assert 'id="fa-box"' not in r_en.text
            for style_name in ("combined", "broadcast", "word-reveal", "utterance"):
                assert style_name in r_en.text
            assert "visibilitychange" in r_en.text

            r_state = client.get(f"{base}/state")
            assert r_state.status_code == 200
            assert r_state.json()["english"] == ""
            assert r_state.json()["english_style"] == "combined"

        # Verify SSE pushes live updates immediately.
        received: list[dict] = []
        stream_ready = threading.Event()

        def read_sse() -> None:
            with httpx.Client(timeout=5.0) as client:
                with client.stream("GET", f"{base}/events") as resp:
                    stream_ready.set()
                    for line in resp.iter_lines():
                        if line.startswith("data: "):
                            received.append(json.loads(line[6:]))
                            if len(received) >= 2:
                                break

        t = threading.Thread(target=read_sse, daemon=True)
        t.start()
        assert stream_ready.wait(timeout=2.0)
        time.sleep(0.05)
        server.publish(
            "Hello webinar.",
            "سلام به وبینار.\nخوش آمدید.",
            translate_enabled=True,
            persian_segments=[
                {"id": 1, "text": "سلام به وبینار."},
                {"id": 2, "text": "خوش آمدید."},
            ],
            translate_flow="stream",
            english_words=[(1, "Hello"), (2, "webinar.")],
            english_provisional=["welcome"],
            english_utterance_id=4,
            english_utterance_words=[(2, "webinar.")],
            english_style="word-reveal",
            english_max_lines=3,
        )
        t.join(timeout=2.0)

        assert len(received) >= 2
        assert received[-1]["english"] == "Hello webinar."
        assert received[-1]["english_words"] == [
            {"id": 1, "text": "Hello"},
            {"id": 2, "text": "webinar."},
        ]
        assert received[-1]["english_provisional"] == ["welcome"]
        assert received[-1]["english_utterance_id"] == 4
        assert received[-1]["english_utterance_words"] == [{"id": 2, "text": "webinar."}]
        assert received[-1]["english_style"] == "word-reveal"
        assert received[-1]["english_max_lines"] == 3
        assert received[-1]["persian"] == "سلام به وبینار.\nخوش آمدید."
        assert received[-1]["translate_flow"] == "stream"
        assert received[-1]["persian_segments"] == [
            {"id": 1, "text": "سلام به وبینار."},
            {"id": 2, "text": "خوش آمدید."},
        ]
        assert received[-1]["translate_enabled"] is True
    finally:
        server.stop()
