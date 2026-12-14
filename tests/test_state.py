"""Offline tests for the deterministic CaptionState state machine."""

from __future__ import annotations

from captioner.state import CaptionState, TranscriptEvent, UtteranceEndEvent, wrap_caption


def test_revised_interims_keep_committed_words_stable() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0, inactivity_seconds=4.0)

    u1 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Welcome", is_final=False, start=0.0, duration=0.4),
        now=0.4,
    )
    assert u1.changed is True
    assert u1.is_priority is False
    assert u1.display == "Welcome"

    u2 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Welcome everyone", is_final=False, start=0.0, duration=0.8),
        now=0.8,
    )
    assert u2.display == "Welcome everyone"

    u3 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Welcome everyone,", is_final=True, speech_final=False, start=0.0, duration=0.9),
        now=0.9,
    )
    assert u3.is_priority is True
    assert state.committed_words == ("Welcome", "everyone,")
    assert state.provisional_words == ()

    # Next segment's provisional tail must not disturb prior committed words.
    u4 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="to the", is_final=False, start=1.0, duration=0.4),
        now=1.4,
    )
    assert u4.display == "Welcome everyone, to the"
    assert state.committed_words == ("Welcome", "everyone,")

    u5 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="to our webinar.", is_final=False, start=1.0, duration=0.7),
        now=1.7,
    )
    assert u5.display == "Welcome everyone, to our webinar."
    assert state.committed_words == ("Welcome", "everyone,")


def test_consecutive_finals_and_repeated_spoken_phrases() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0)

    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Thank you.", is_final=True, speech_final=False, start=0.0, duration=0.6),
        now=0.6,
    )
    u2 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Thank you.", is_final=True, speech_final=True, start=1.2, duration=0.6),
        now=1.8,
    )
    assert u2.display == "Thank you. Thank you."
    assert state.committed_words == ("Thank", "you.", "Thank", "you.")


def test_duplicate_final_events_committed_once() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0)

    u1 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Hello team.", is_final=True, speech_final=True, start=2.0, duration=0.9),
        now=2.9,
    )
    assert u1.changed is True
    assert u1.display == "Hello team."

    # Duplicate event with same session and segment timing.
    u2 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Hello team.", is_final=True, speech_final=True, start=2.0, duration=0.9),
        now=3.0,
    )
    assert u2.changed is False
    assert state.display == "Hello team."
    assert state.committed_words == ("Hello", "team.")


def test_blank_endpoints_and_silence() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0)

    # Blank events while empty produce no visible change or spurious timer.
    u_blank_interim = state.apply_transcript(
        TranscriptEvent(session_id=1, text="   ", is_final=False, start=0.0, duration=0.2),
        now=0.2,
    )
    assert u_blank_interim.changed is False
    assert state.next_clear_at is None

    u_blank_end = state.apply_transcript(
        TranscriptEvent(session_id=1, text="", is_final=True, speech_final=True, start=0.2, duration=0.1),
        now=0.3,
    )
    assert u_blank_end.changed is False
    assert state.next_clear_at is None

    # UtteranceEnd while empty also stays empty.
    u_utt = state.apply_utterance_end(UtteranceEndEvent(session_id=1, last_word_end=0.3), now=0.4)
    assert u_utt.changed is False
    assert state.display == ""

    # Noisy interim finalized to empty string clears the provisional text immediately.
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="uh", is_final=False, start=1.0, duration=0.2),
        now=1.2,
    )
    assert state.display == "uh"
    u_cleared = state.apply_transcript(
        TranscriptEvent(session_id=1, text="", is_final=True, speech_final=True, start=1.0, duration=0.3),
        now=1.3,
    )
    assert u_cleared.changed is True
    assert u_cleared.is_priority is True
    assert u_cleared.display == ""


def test_two_line_overflow_and_overlong_token() -> None:
    # Wrap at word boundaries and keep newest two lines.
    words = [
        "one", "two", "three", "four", "five", "six", "seven", "eight",
        "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    ]
    wrapped = wrap_caption(words, line_width=20, max_lines=2)
    lines = wrapped.splitlines()
    assert len(lines) == 2
    assert all(len(line) <= 20 for line in lines)
    assert lines[-1].endswith("fifteen")

    # Single overlong token must not produce a third line.
    overlong = "A" * 95
    wrapped_long = wrap_caption(["Prefix", overlong], line_width=42, max_lines=2)
    long_lines = wrapped_long.splitlines()
    assert len(long_lines) <= 2
    assert all(len(line) <= 42 for line in long_lines)
    assert long_lines[-1] == "A" * (95 - 84)


def test_hold_expiry_releases_buffer_and_inactivity_fallback() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0, inactivity_seconds=4.0)

    # Final without speech_final uses inactivity fallback (4.0s).
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="First sentence.", is_final=True, speech_final=False, start=0.0, duration=1.0),
        now=1.0,
    )
    assert state.poll(4.9).changed is False
    expired = state.poll(5.0)
    assert expired.changed is True
    assert expired.is_priority is True
    assert expired.display == ""

    # Old display buffer must be released so new speech starts fresh.
    new_u = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Fresh start.", is_final=True, speech_final=True, start=6.0, duration=0.8),
        now=6.8,
    )
    assert new_u.display == "Fresh start."
    assert "First" not in new_u.display


def test_timer_firing_after_new_speech_does_not_clear() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0, inactivity_seconds=4.0)

    u1 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="First utterance.", is_final=True, speech_final=True, start=0.0, duration=1.0),
        now=1.0,
    )
    timer_rev = u1.revision

    # New speech arrives at t=3.5 before hold timer at t=4.0.
    u2 = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Second", is_final=False, start=3.2, duration=0.3),
        now=3.5,
    )
    assert u2.revision > timer_rev

    # Firing the stale timer revision at t=4.0 must NOT clear new speech.
    stale_fire = state.fire_timer(now=4.0, owner_revision=timer_rev)
    assert stale_fire.changed is False
    assert state.display == "First utterance. Second"

    # Normal polling at t=4.0 also must not clear because timer was moved to t=7.5.
    assert state.poll(4.0).changed is False
    assert state.poll(7.5).display == ""


def test_session_reset_and_operator_clear_invalidate_stale_events() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0)
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Before disconnect", is_final=False, start=0.0, duration=1.0),
        now=1.0,
    )

    reset = state.reset_session()
    assert reset.session_id == 2
    assert reset.display == ""

    # Late callback from session 1 must be ignored.
    late = state.apply_transcript(
        TranscriptEvent(session_id=1, text="Late ghost text", is_final=True, speech_final=True, start=0.0, duration=1.5),
        now=1.5,
    )
    assert late.changed is False
    assert state.display == ""

    # Session 2 works normally, and operator clear invalidates current buffer.
    state.apply_transcript(
        TranscriptEvent(session_id=2, text="Back online.", is_final=True, speech_final=False, start=0.0, duration=0.7),
        now=2.0,
    )
    rev_before = state.revision
    cleared = state.clear(now=2.1)
    assert cleared.changed is True
    assert cleared.display == ""
    assert cleared.revision > rev_before


def test_caption_state_tracks_word_ids_and_utterances() -> None:
    state = CaptionState(line_width=42, hold_seconds=3.0)

    # Interim words populate provisional_words without minting committed IDs.
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Hello world", is_final=False, start=0.0, duration=0.4),
        now=1.0,
    )
    assert state.committed_entries == ()
    assert state.provisional_words == ("Hello", "world")
    assert state.utterance_id == 1

    # Final commits unique monotonic IDs and speech_final marks utterance complete.
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Hello world.", is_final=True, speech_final=True, start=0.0, duration=0.6),
        now=1.5,
    )
    assert state.committed_entries == ((1, "Hello"), (2, "world."))
    assert state.utterance_entries == ((1, "Hello"), (2, "world."))
    assert state.provisional_words == ()

    # Starting the next utterance rotates utterance_id and clears old utterance_entries,
    # while committed_entries keeps the rolling history.
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Next", is_final=False, start=2.0, duration=0.2),
        now=2.0,
    )
    assert state.utterance_id == 2
    assert state.utterance_entries == ()
    assert state.provisional_words == ("Next",)
    assert state.committed_entries == ((1, "Hello"), (2, "world."))

    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Next sentence.", is_final=True, speech_final=False, start=2.0, duration=0.7),
        now=2.5,
    )
    assert state.committed_entries == ((1, "Hello"), (2, "world."), (3, "Next"), (4, "sentence."))
    assert state.utterance_entries == ((3, "Next"), (4, "sentence."))

    # UtteranceEndEvent closes the utterance so the next interim opens utterance 3.
    state.apply_utterance_end(UtteranceEndEvent(session_id=1, last_word_end=2.7), now=2.8)
    state.apply_transcript(
        TranscriptEvent(session_id=1, text="Third", is_final=False, start=3.2, duration=0.2),
        now=3.2,
    )
    assert state.utterance_id == 3
    assert state.utterance_entries == ()
