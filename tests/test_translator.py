"""Offline tests for OpenRouter Persian translation, clause batching, RTL formatting, and worker."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from captioner.translator import (
    RLM,
    OpenRouterTranslator,
    TranslationClauseBuffer,
    TranslationState,
    TranslationWorker,
    TranslatorFatalError,
    TranslatorTransientError,
    build_translation_messages,
    clean_persian_translation,
    format_persian_caption,
    shape_persian_for_obs_ft2,
)


def test_clean_persian_and_rtl_mixed_script_formatting() -> None:
    raw = ' «سلام به همه ي دوستان كلاس!» '
    assert clean_persian_translation(raw) == "سلام به همه ی دوستان کلاس!"

    # Line starting with ASCII brand/acronym gets RLM prefix so OBS keeps RTL base direction.
    formatted = format_persian_caption(["OBS", "یک", "نرم‌افزار", "عالی", "است."], line_width=42, max_lines=2)
    assert formatted.startswith(f"{RLM}OBS ")

    # Pure Persian line stays clean without extra prefix.
    pure = format_persian_caption(["به", "وبینار", "خوش", "آمدید."], line_width=42, max_lines=2)
    assert not pure.startswith(RLM)


def test_shape_persian_for_obs_ft2_connects_letters_and_preserves_english() -> None:
    # Connected presentation forms for Persian letters, ZWNJ stripped, RTL visual order.
    shaped = shape_persian_for_obs_ft2("امروز درباره OBS صحبت می‌کنیم.")
    assert "\u200c" not in shaped
    assert "\u200f" not in shaped
    assert "OBS" in shaped
    assert "صحبت" not in shaped  # Logical unshaped form replaced by connected presentation forms.

    # Combined English + Persian preserves English line verbatim while shaping Persian line.
    combined = shape_persian_for_obs_ft2("Hello everyone.\nپژواک زیبا است.")
    en_line, fa_line = combined.split("\n")
    assert en_line == "Hello everyone."
    assert "ﮎﺍﻭﮋﭘ" in fa_line


def test_translation_clause_buffer_batches_until_endpoint_or_sentence() -> None:
    buf = TranslationClauseBuffer(max_words_before_flush=6, comma_flush_words=4)
    assert buf.add_final(1, "Welcome", speech_final=False) is None
    assert buf.add_final(1, "to today's webinar.", speech_final=False) == "Welcome to today's webinar."

    # Flushes on comma once comma_flush_words threshold is met (without waiting for pause).
    assert buf.add_final(1, "When we start now,", speech_final=False) == "When we start now,"

    # Flushes on speech_final even for short phrases.
    assert buf.add_final(1, "Thank you.", speech_final=True) == "Thank you."

    # Flushes long uninterrupted speech once word threshold is reached.
    assert buf.add_final(1, "one two three four five six", speech_final=False) == "one two three four five six"


def test_translation_state_expiry_and_session_isolation() -> None:
    st = TranslationState(line_width=52, max_lines=3, hold_seconds=5.0, flow_mode="stream")
    u1 = st.apply_translation(1, "سلام به همه دوستان.", now=1.0)
    assert u1.changed is True
    assert u1.display == "سلام به همه دوستان."
    assert len(st.segments) == 1
    seg1_id = st.segments[0].id

    # Second sentence keeps first sentence as an intact separate segment above it (no mid-sentence merging).
    u2 = st.apply_translation(1, "امروز درباره هوش مصنوعی صحبت می‌کنیم.", now=2.0)
    assert u2.changed is True
    assert len(st.segments) == 2
    assert st.segments[0].id == seg1_id
    assert st.segments[0].text == "سلام به همه دوستان."
    assert st.segments[1].text == "امروز درباره هوش مصنوعی صحبت می‌کنیم."
    assert st.display == "سلام به همه دوستان.\nامروز درباره هوش مصنوعی صحبت می‌کنیم."

    # Pushing enough lines drops oldest complete segment cleanly without leaving half-fragments.
    st.apply_translation(1, "این یک جمله جدید سوم است.", now=3.0)
    st.apply_translation(1, "و این جمله چهارم است که جایگزین می‌شود.", now=4.0)
    assert all(s.id != seg1_id for s in st.segments)

    # Stale session ignored.
    assert st.apply_translation(99, "متن قدیمی", now=4.5).changed is False

    # Hold expires at 9.0s.
    assert st.poll(8.9).changed is False
    expired = st.poll(9.0)
    assert expired.changed is True
    assert expired.display == ""
    assert st.segments == ()


def test_translation_state_sentence_flow_replaces_cleanly() -> None:
    st = TranslationState(line_width=52, max_lines=3, hold_seconds=5.0, flow_mode="sentence")
    st.apply_translation(1, "جمله اول.", now=1.0)
    assert st.display == "جمله اول."
    st.apply_translation(1, "جمله دوم.", now=2.0)
    assert st.display == "جمله دوم."
    assert len(st.segments) == 1


def test_openrouter_translator_payload_context_and_errors() -> None:
    seen_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append({"auth": request.headers["Authorization"], "body": body})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "«به وبینار خوش آمديد»"}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    translator = OpenRouterTranslator(
        "sk-or-test-secret",
        model="google/gemini-2.5-flash-lite",
        keyterms=("Deepgram", "OBS Studio"),
        http_client=client,
    )
    out = translator.translate(
        "Welcome to the webinar.",
        context=[("Hello everyone.", "سلام به همه.")],
    )
    assert out == "به وبینار خوش آمدید"
    assert seen_requests[0]["auth"] == "Bearer sk-or-test-secret"
    req_body = seen_requests[0]["body"]
    assert req_body["model"] == "google/gemini-2.5-flash-lite"
    assert "Deepgram, OBS Studio" in req_body["messages"][0]["content"]
    assert req_body["messages"][1:] == [
        {"role": "user", "content": "Hello everyone."},
        {"role": "assistant", "content": "سلام به همه."},
        {"role": "user", "content": "Welcome to the webinar."},
    ]

    # 402 Payment Required raises TranslatorFatalError without leaking secret.
    def fail_402(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})

    tr_402 = OpenRouterTranslator(
        "sk-or-test-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(fail_402)),
    )
    with pytest.raises(TranslatorFatalError, match="402"):
        tr_402.translate("Hello")

    # 429 raises TranslatorTransientError.
    def fail_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Rate limited")

    tr_429 = OpenRouterTranslator(
        "sk-or-test-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(fail_429)),
    )
    with pytest.raises(TranslatorTransientError, match="429"):
        tr_429.translate("Hello")


def test_translation_worker_invalidates_stale_and_disables_on_402() -> None:
    results: list[tuple[int, str]] = []
    fatal_seen = threading.Event()
    in_flight = threading.Event()
    release_in_flight = threading.Event()

    class SlowOrFailingTranslator:
        def __init__(self) -> None:
            self.calls = 0

        def translate(self, english_text: str, *, context=()) -> str:
            del context
            self.calls += 1
            if english_text == "first":
                in_flight.set()
                release_in_flight.wait(timeout=2.0)
                return "اول"
            if english_text == "trigger_402":
                raise TranslatorFatalError("OpenRouter credits exhausted (402)")
            return "دوم"

        def close(self) -> None:
            pass

    worker = TranslationWorker(
        SlowOrFailingTranslator(),
        on_translation=lambda sid, text: results.append((sid, text)),
        on_fatal_error=lambda _exc: fatal_seen.set(),
        max_pending=2,
    )
    worker.start()
    try:
        worker.enqueue(1, "first")
        assert in_flight.wait(timeout=1.0)
        # Invalidate while "first" is in flight -> result must be discarded.
        worker.invalidate()
        release_in_flight.set()
        time.sleep(0.05)
        assert results == []

        worker.enqueue(2, "second")
        deadline = time.monotonic() + 1.0
        while not results and time.monotonic() < deadline:
            time.sleep(0.01)
        assert results == [(2, "دوم")]

        worker.enqueue(2, "trigger_402")
        assert fatal_seen.wait(timeout=1.0)
        assert worker.disabled is True
        assert worker.enqueue(2, "after_402") is False
    finally:
        release_in_flight.set()
        worker.stop(timeout=1.0)


def test_translation_worker_merges_backlog_without_dropping_words() -> None:
    translated_inputs: list[str] = []
    outputs: list[str] = []
    gate_entered = threading.Event()
    release_gate = threading.Event()

    class GatedTranslator:
        def translate(self, english_text: str, *, context=()) -> str:
            del context
            translated_inputs.append(english_text)
            if english_text == "part one":
                gate_entered.set()
                release_gate.wait(timeout=2.0)
            return f"FA:{english_text}"

        def close(self) -> None:
            pass

    worker = TranslationWorker(
        GatedTranslator(),
        on_translation=lambda _sid, text: outputs.append(text),
        max_pending=2,
        max_merged_words=50,
    )
    worker.start()
    try:
        worker.enqueue(1, "part one")
        assert gate_entered.wait(timeout=1.0)
        worker.enqueue(1, "part two")
        worker.enqueue(1, "part three")
        worker.enqueue(1, "part four")
        release_gate.set()

        deadline = time.monotonic() + 2.0
        while len(outputs) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        release_gate.set()
        worker.stop(timeout=1.0)

    joined = " ".join(translated_inputs)
    assert "part one" in joined
    assert "part two" in joined
    assert "part three" in joined
    assert "part four" in joined
    assert worker.dropped_jobs == 0
