"""Offline tests for the local HTML subtitle HTTP + SSE overlay server and color customization."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from captioner.browser_overlay import BrowserOverlayServer, _build_overlay_html
from captioner.config import (
    ConfigError,
    OVERLAY_COLOR_PRESETS,
    OverlayColors,
    OverlayLayout,
    apply_hex_preserving_alpha,
    css_color_to_tk_hex,
    is_transparent_color,
    load_overlay_colors_from_env,
    load_overlay_layout_from_env,
    match_overlay_color_preset,
    resolve_overlay_colors,
    resolve_overlay_layout,
    validate_css_color,
)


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
            assert "--fa-default-color: #ffe48f;" in r_both.text
            assert "--fa-color:" not in r_both.text
            assert "COLOR_OVERRIDES" in r_both.text
            assert "applyColors" in r_both.text

            r_fa = client.get(f"{base}/fa")
            assert r_fa.status_code == 200
            assert 'dir="rtl"' in r_fa.text
            assert "renderPersianSegments" in r_fa.text
            assert 'id="en-box"' not in r_fa.text
            assert "--fa-default-color: #ffffff;" in r_fa.text

            r_en = client.get(f"{base}/en")
            assert r_en.status_code == 200
            assert 'id="en-box"' in r_en.text
            assert 'id="en-track"' in r_en.text
            assert 'id="fa-box"' not in r_en.text
            for style_name in ("combined", "broadcast", "word-reveal", "utterance", "split-guess"):
                assert style_name in r_en.text
            assert "visibilitychange" in r_en.text

            r_state = client.get(f"{base}/state")
            assert r_state.status_code == 200
            state_json = r_state.json()
            assert state_json["english"] == ""
            assert state_json["english_style"] == "combined"
            assert state_json["colors"] == OverlayColors().to_dict()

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
        assert received[-1]["colors"] == OverlayColors().to_dict()
    finally:
        server.stop()


def test_overlay_colors_validation_presets_and_tk_helpers(monkeypatch) -> None:
    assert validate_css_color("#ABC") == "#abc"
    assert validate_css_color("#112233") == "#112233"
    assert validate_css_color("#11223380") == "#11223380"
    assert validate_css_color("rgba(12, 15, 22, 0.85)") == "rgba(12, 15, 22, 0.85)"
    assert validate_css_color("rgb(255 128 0 / 50%)") == "rgb(255 128 0 / 50%)"
    assert validate_css_color("hsl(210, 50%, 40%)") == "hsl(210, 50%, 40%)"
    assert validate_css_color("hsla(120deg 100% 50% / 0.7)") == "hsla(120deg 100% 50% / 0.7)"
    assert validate_css_color("Gold") == "gold"
    assert validate_css_color("transparent") == "transparent"
    assert validate_css_color("none") == "transparent"

    for bad in (
        "",
        "   ",
        "notacolor",
        "ff0000",
        "#12345",
        "rgb(256, 0, 0)",
        "rgba(0, 0, 0, 1.5)",
        "hsl(120, 105%, 50%)",
        "#fff; body{background:red}",
        "<script>alert(1)</script>",
    ):
        with pytest.raises(ConfigError):
            validate_css_color(bad)

    assert is_transparent_color("transparent") is True
    assert is_transparent_color("none") is True
    assert is_transparent_color("#0000") is True
    assert is_transparent_color("#12345600") is True
    assert is_transparent_color("rgba(10, 20, 30, 0)") is True
    assert is_transparent_color("rgba(10, 20, 30, 0.0)") is True
    assert is_transparent_color("rgba(10, 20, 30, 0%)") is True
    assert is_transparent_color("rgba(10, 20, 30, 0.5)") is False
    assert is_transparent_color("#ffffff") is False

    assert css_color_to_tk_hex("#f0a") == "#ff00aa"
    assert css_color_to_tk_hex("rgba(12, 15, 22, 0.85)") == "#0c0f16"
    assert css_color_to_tk_hex("hsl(120, 100%, 50%)") == "#00ff00"
    assert css_color_to_tk_hex("gold") == "#ffd700"
    assert css_color_to_tk_hex("transparent", fallback="#111111") == "#111111"

    assert apply_hex_preserving_alpha("#ff0000", "rgba(12, 15, 22, 0.85)") == "rgba(255, 0, 0, 0.85)"
    assert apply_hex_preserving_alpha("#00FF00", "#112233") == "#00ff00"
    assert apply_hex_preserving_alpha("#00FF00", "transparent") == "#00ff00"

    light = resolve_overlay_colors(preset="light")
    assert light == OVERLAY_COLOR_PRESETS["light"]
    assert match_overlay_color_preset(light) == "light"

    custom = resolve_overlay_colors(preset="light", en_color="#112233", fa_color="auto")
    assert custom.en_color == "#112233"
    assert custom.card_bg == light.card_bg
    assert custom.fa_color is None
    assert match_overlay_color_preset(custom) == "custom"

    with pytest.raises(ConfigError, match="preset"):
        resolve_overlay_colors(preset="neon-invalid")

    monkeypatch.setenv("SUBTITLE_PRESET", "chroma-green")
    monkeypatch.setenv("SUBTITLE_EN_COLOR", "#00ffee")
    monkeypatch.setenv("SUBTITLE_FA_COLOR", "#ffaa00")
    env_colors = load_overlay_colors_from_env()
    assert env_colors.page_bg == "#00b140"
    assert env_colors.en_color == "#00ffee"
    assert env_colors.fa_color == "#ffaa00"


def test_browser_overlay_custom_colors_html_and_live_sse_updates() -> None:
    initial_colors = OverlayColors(
        page_bg="#00b140",
        card_bg="transparent",
        card_border="transparent",
        en_color="#ffffff",
        en_interim_color="#e2e8f0",
        en_active_color="#fde047",
        fa_color="#00ffcc",
        shadow_color="transparent",
    )
    html_both = _build_overlay_html("both", colors=initial_colors)
    assert "--page-bg: #00b140;" in html_both
    assert "--card-bg: transparent;" in html_both
    assert "--card-shadow: none;" in html_both
    assert "--en-color: #ffffff;" in html_both
    assert "--en-interim-color: #e2e8f0;" in html_both
    assert "--en-active-color: #fde047;" in html_both
    assert "--fa-color: #00ffcc;" in html_both
    assert "--text-shadow: none;" in html_both

    server = BrowserOverlayServer(host="127.0.0.1", port=0, colors=initial_colors)
    server.start()
    try:
        base = server.base_url
        with httpx.Client(timeout=3.0) as client:
            r_html = client.get(f"{base}/")
            assert "--page-bg: #00b140;" in r_html.text
            assert "--fa-color: #00ffcc;" in r_html.text

            r_state = client.get(f"{base}/state")
            assert r_state.json()["colors"] == initial_colors.to_dict()

        # Subscribe to SSE and update colors live via set_colors().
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

        updated_colors = OVERLAY_COLOR_PRESETS["light"]
        server.set_colors(updated_colors)
        t.join(timeout=2.0)

        assert len(received) >= 2
        assert received[0]["colors"] == initial_colors.to_dict()
        assert received[-1]["colors"] == updated_colors.to_dict()

        with httpx.Client(timeout=3.0) as client:
            r_html2 = client.get(f"{base}/fa")
            assert f"--card-bg: {updated_colors.card_bg};" in r_html2.text
            assert f"--fa-color: {updated_colors.fa_color};" in r_html2.text
    finally:
        server.stop()


def test_overlay_layout_validation_html_css_and_live_sse_updates(monkeypatch) -> None:
    default_layout = OverlayLayout()
    assert default_layout.to_dict() == {
        "en_align": "center",
        "en_dir": "ltr",
        "fa_align": "center",
        "fa_dir": "rtl",
        "box_align": "center",
        "en_font_size": 28,
        "en_guess_font_size": 28,
    }

    with pytest.raises(ConfigError, match="English text alignment"):
        OverlayLayout(en_align="diagonal")
    with pytest.raises(ConfigError, match="Persian text direction"):
        OverlayLayout(fa_dir="sideways")
    with pytest.raises(ConfigError, match="box alignment"):
        OverlayLayout(box_align="floating")
    with pytest.raises(ConfigError, match="English font size"):
        OverlayLayout(en_font_size=6)
    with pytest.raises(ConfigError, match="Guess font size"):
        OverlayLayout(en_guess_font_size=120)

    monkeypatch.setenv("SUBTITLE_EN_ALIGN", "left")
    monkeypatch.setenv("SUBTITLE_EN_DIR", "auto")
    monkeypatch.setenv("SUBTITLE_FA_ALIGN", "justify")
    monkeypatch.setenv("SUBTITLE_FA_DIR", "rtl")
    monkeypatch.setenv("SUBTITLE_BOX_ALIGN", "wide")
    monkeypatch.setenv("SUBTITLE_EN_FONT_SIZE", "34")
    monkeypatch.setenv("SUBTITLE_EN_GUESS_FONT_SIZE", "22")
    env_layout = load_overlay_layout_from_env()
    assert env_layout == OverlayLayout(
        en_align="left",
        en_dir="auto",
        fa_align="justify",
        fa_dir="rtl",
        box_align="wide",
        en_font_size=34,
        en_guess_font_size=22,
    )

    custom_layout = resolve_overlay_layout(
        en_align="left",
        en_dir="auto",
        fa_align="right",
        fa_dir="rtl",
        box_align="wide",
        en_font_size=32,
        en_guess_font_size=20,
    )
    html = _build_overlay_html("both", layout=custom_layout)
    assert "--en-align: left;" in html
    assert "--en-dir: ltr;" in html
    assert "--en-bidi: plaintext;" in html
    assert "--en-font-size: 32px;" in html
    assert "--en-guess-font-size: 20px;" in html
    assert "en-line-guess" in html
    assert "--fa-align: right;" in html
    assert "--fa-dir: rtl;" in html
    assert "--fa-bidi: isolate;" in html
    assert "--card-width: 92vw;" in html
    assert 'id="en-box" class="en-viewport" dir="auto"' in html
    assert 'id="fa-box" class="fa-stream" dir="rtl"' in html
    assert "LAYOUT_OVERRIDES" in html
    assert "applyLayout" in html

    server = BrowserOverlayServer(host="127.0.0.1", port=0, layout=custom_layout)
    server.start()
    try:
        base = server.base_url
        with httpx.Client(timeout=3.0) as client:
            r_state = client.get(f"{base}/state")
            assert r_state.json()["layout"] == custom_layout.to_dict()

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

        next_layout = OverlayLayout(
            en_align="justify",
            en_dir="rtl",
            fa_align="left",
            fa_dir="ltr",
            box_align="right",
        )
        server.set_layout(next_layout)
        t.join(timeout=2.0)

        assert len(received) >= 2
        assert received[-1]["layout"] == next_layout.to_dict()

        with httpx.Client(timeout=3.0) as client:
            r_html2 = client.get(f"{base}/")
            assert "--en-align: justify;" in r_html2.text
            assert "--en-dir: rtl;" in r_html2.text
            assert "--fa-align: left;" in r_html2.text
            assert "--fa-dir: ltr;" in r_html2.text
            assert "--stage-justify: flex-end;" in r_html2.text
    finally:
        server.stop()


def test_browser_overlay_uses_dynamic_rendered_line_buffer_not_fixed_word_slice() -> None:
    html = _build_overlay_html("en")
    assert "text-wrap: wrap;" in html
    assert "text-wrap: pretty;" not in html
    assert ".slice(-60)" not in html
    assert "measureRenderedLines" in html
    assert "enLockedLines" in html
    assert "en-line-locked" in html
    assert "enDropBeforeId" in html
    assert "ResizeObserver" in html
