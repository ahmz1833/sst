"""Pure deterministic caption state machine independent of I/O and wall-clock time."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class TranscriptEvent:
    """Normalized speech-to-text event passed into CaptionState."""

    session_id: int
    text: str
    is_final: bool
    speech_final: bool = False
    start: float = 0.0
    duration: float = 0.0


@dataclass(frozen=True)
class UtteranceEndEvent:
    """Normalized end-of-utterance event passed into CaptionState."""

    session_id: int
    last_word_end: float = 0.0


@dataclass(frozen=True)
class StateUpdate:
    """Result of applying an event or advancing time in CaptionState."""

    changed: bool
    display: str
    revision: int
    is_priority: bool
    session_id: int
    promoted: bool = False
    committed_text: str = ""

    @property
    def should_publish(self) -> bool:
        """True when OBSWriter should receive this update (text changed or promoted to final)."""
        return self.changed or self.promoted


def _split_overlong_token(token: str, line_width: int) -> list[str]:
    return [token[i : i + line_width] for i in range(0, len(token), line_width)]


def wrap_caption(tokens: Sequence[str], line_width: int = 42, max_lines: int = 2) -> str:
    """Wrap words to line_width at word boundaries and keep only the newest max_lines."""
    if line_width < 1:
        raise ValueError("line_width must be >= 1")
    if max_lines < 1:
        raise ValueError("max_lines must be >= 1")
    if not tokens:
        return ""

    lines: list[str] = []
    current = ""

    for raw_token in tokens:
        token = raw_token.strip()
        if not token:
            continue

        if len(token) > line_width:
            if current:
                lines.append(current)
                current = ""
            chunks = _split_overlong_token(token, line_width)
            lines.extend(chunks[:-1])
            current = chunks[-1]
            continue

        if not current:
            current = token
        elif len(current) + 1 + len(token) <= line_width:
            current = f"{current} {token}"
        else:
            lines.append(current)
            current = token

    if current:
        lines.append(current)

    if not lines:
        return ""
    return "\n".join(lines[-max_lines:])


class CaptionState:
    """Tracks committed words, provisional tail, session epoch, revision, and hold/inactivity timers."""

    def __init__(
        self,
        *,
        line_width: int = 42,
        max_lines: int = 2,
        hold_seconds: float = 3.0,
        inactivity_seconds: float = 4.0,
        max_committed_words: int = 100,
        final_only: bool = False,
    ) -> None:
        if line_width < 1:
            raise ValueError("line_width must be >= 1")
        if max_lines < 1:
            raise ValueError("max_lines must be >= 1")
        if hold_seconds <= 0:
            raise ValueError("hold_seconds must be > 0")
        if inactivity_seconds <= 0:
            raise ValueError("inactivity_seconds must be > 0")

        self.line_width = line_width
        self.max_lines = max_lines
        self.hold_seconds = hold_seconds
        self.inactivity_seconds = max(inactivity_seconds, hold_seconds)
        self.max_committed_words = max_committed_words
        self.final_only = final_only

        self._session_id: int = 1
        self._revision: int = 0
        self._next_word_id: int = 0
        self._committed_words: deque[str] = deque(maxlen=max_committed_words)
        self._committed_entries: deque[tuple[int, str]] = deque(maxlen=max_committed_words)
        self._provisional_words: list[str] = []
        self._utterance_id: int = 1
        self._utterance_entries: deque[tuple[int, str]] = deque(maxlen=max_committed_words)
        self._utterance_ended: bool = False
        self._display: str = ""

        # Segment deduplication and ordering within the active session.
        self._seen_final_segments: deque[tuple[int, int]] = deque(maxlen=512)
        self._seen_final_set: set[tuple[int, int]] = set()
        self._committed_until: float = 0.0

        # Timer state: (expiry_time, owner_revision).
        self._clear_at: float | None = None
        self._timer_revision: int | None = None

    @property
    def session_id(self) -> int:
        return self._session_id

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def display(self) -> str:
        return self._display

    @property
    def committed_words(self) -> tuple[str, ...]:
        return tuple(self._committed_words)

    @property
    def committed_entries(self) -> tuple[tuple[int, str], ...]:
        return tuple(self._committed_entries)

    @property
    def utterance_id(self) -> int:
        return self._utterance_id

    @property
    def utterance_entries(self) -> tuple[tuple[int, str], ...]:
        return tuple(self._utterance_entries)

    @property
    def provisional_words(self) -> tuple[str, ...]:
        return tuple(self._provisional_words)

    @property
    def next_clear_at(self) -> float | None:
        return self._clear_at

    def _render(self) -> str:
        tokens = list(self._committed_words)
        tokens.extend(self._provisional_words)
        return wrap_caption(tokens, line_width=self.line_width, max_lines=self.max_lines)

    def _has_visible_content(self) -> bool:
        return bool(self._committed_words or self._provisional_words)

    def _record_final_segment(self, start: float, duration: float) -> bool:
        """Return True if this segment has not been seen yet in the active session."""
        key = (round(start * 1000), round(duration * 1000))
        if key in self._seen_final_set:
            return False
        if len(self._seen_final_segments) == self._seen_final_segments.maxlen:
            oldest = self._seen_final_segments.popleft()
            self._seen_final_set.discard(oldest)
        self._seen_final_segments.append(key)
        self._seen_final_set.add(key)
        return True

    def _arm_timer(self, now: float, delay: float) -> None:
        if not self._has_visible_content():
            self._clear_at = None
            self._timer_revision = None
            return
        self._clear_at = now + delay
        self._timer_revision = self._revision

    def _clear_buffers(self) -> StateUpdate:
        was_non_empty = bool(self._display or self._committed_words or self._provisional_words)
        self._committed_words.clear()
        self._committed_entries.clear()
        self._provisional_words.clear()
        self._utterance_entries.clear()
        self._utterance_ended = False
        self._utterance_id += 1
        self._clear_at = None
        self._timer_revision = None
        self._display = ""
        if was_non_empty:
            self._revision += 1
        return StateUpdate(
            changed=was_non_empty,
            display="",
            revision=self._revision,
            is_priority=True,
            session_id=self._session_id,
        )

    def _no_change(self, *, is_priority: bool = False) -> StateUpdate:
        return StateUpdate(
            changed=False,
            display=self._display,
            revision=self._revision,
            is_priority=is_priority,
            session_id=self._session_id,
        )

    def apply_transcript(self, event: TranscriptEvent, now: float) -> StateUpdate:
        """Apply an interim or final transcript event at elapsed time `now`."""
        if event.session_id != self._session_id:
            return self._no_change()

        words = [w for w in event.text.strip().split() if w]
        prev_display = self._display
        had_provisional = bool(self._provisional_words)

        if event.is_final:
            committed_text = ""
            if words:
                is_new = self._record_final_segment(event.start, event.duration)
                if not is_new:
                    # Duplicate final event: do not commit words twice.
                    if event.speech_final:
                        self._utterance_ended = True
                        self._arm_timer(now, self.hold_seconds)
                    return self._no_change()

                if self._utterance_ended:
                    self._utterance_id += 1
                    self._utterance_entries.clear()
                    self._utterance_ended = False

                self._provisional_words.clear()
                self._committed_words.extend(words)
                for w in words:
                    self._next_word_id += 1
                    entry = (self._next_word_id, w)
                    self._committed_entries.append(entry)
                    self._utterance_entries.append(entry)
                committed_text = " ".join(words)
                self._committed_until = max(self._committed_until, event.start + event.duration)
            else:
                # Empty final clears any stale provisional tail for this segment.
                if had_provisional:
                    self._provisional_words.clear()

            new_display = self._render()
            display_changed = new_display != prev_display
            promoted = (not display_changed) and had_provisional and bool(words)
            if display_changed or (had_provisional and not words) or promoted:
                self._display = new_display
                self._revision += 1

            if event.speech_final:
                if self._has_visible_content():
                    self._utterance_ended = True
                self._arm_timer(now, self.hold_seconds)
            elif words:
                self._arm_timer(now, self.inactivity_seconds)
            elif not self._has_visible_content():
                self._clear_at = None
                self._timer_revision = None

            return StateUpdate(
                changed=display_changed,
                display=self._display,
                revision=self._revision,
                is_priority=display_changed or promoted,
                session_id=self._session_id,
                promoted=promoted,
                committed_text=committed_text,
            )

        # Interim result handling.
        if self.final_only:
            return self._no_change()

        # Ignore stale interim events belonging to an already-finalized segment.
        if event.duration > 0 and (event.start + event.duration) <= (self._committed_until - 0.05):
            return self._no_change()

        if not words:
            if not had_provisional:
                return self._no_change()
            self._provisional_words.clear()
        else:
            if self._utterance_ended:
                self._utterance_id += 1
                self._utterance_entries.clear()
                self._utterance_ended = False
            if words == self._provisional_words:
                # Refresh inactivity timer while speaker is active even if text matches.
                self._arm_timer(now, self.inactivity_seconds)
                return self._no_change()
            self._provisional_words = words

        new_display = self._render()
        if new_display != prev_display:
            self._display = new_display
            self._revision += 1
            self._arm_timer(now, self.inactivity_seconds)
            return StateUpdate(
                changed=True,
                display=self._display,
                revision=self._revision,
                is_priority=False,
                session_id=self._session_id,
            )

        if words:
            self._arm_timer(now, self.inactivity_seconds)
        return self._no_change()

    def apply_utterance_end(self, event: UtteranceEndEvent, now: float) -> StateUpdate:
        """Arm the post-speech hold timer when an UtteranceEnd event arrives."""
        if event.session_id != self._session_id:
            return self._no_change()
        if self._has_visible_content():
            self._utterance_ended = True
            self._arm_timer(now, self.hold_seconds)
        return self._no_change()

    def poll(self, now: float) -> StateUpdate:
        """Expire visible captions if the active timer has elapsed."""
        if self._clear_at is None or self._timer_revision is None:
            return self._no_change()
        if self._timer_revision != self._revision:
            return self._no_change()
        if now < self._clear_at:
            return self._no_change()
        return self._clear_buffers()

    def fire_timer(self, now: float, owner_revision: int) -> StateUpdate:
        """Fire a previously scheduled timer revision explicitly (useful for tests/timers)."""
        if owner_revision != self._revision:
            return self._no_change()
        if self._clear_at is not None and now < self._clear_at:
            return self._no_change()
        return self._clear_buffers()

    def clear(self, now: float | None = None) -> StateUpdate:
        """Operator-initiated clear: invalidate outstanding revisions and empty the display."""
        del now
        was_non_empty = bool(self._display or self._committed_words or self._provisional_words)
        self._committed_words.clear()
        self._committed_entries.clear()
        self._provisional_words.clear()
        self._utterance_entries.clear()
        self._utterance_ended = False
        self._utterance_id += 1
        self._clear_at = None
        self._timer_revision = None
        self._display = ""
        # Always advance revision on operator clear so any in-flight update with an older revision is rejected.
        self._revision += 1
        return StateUpdate(
            changed=was_non_empty,
            display="",
            revision=self._revision,
            is_priority=True,
            session_id=self._session_id,
        )

    def reset_session(self) -> StateUpdate:
        """Advance session epoch (ignoring late callbacks from prior streams) and expire screen text."""
        self._session_id += 1
        self._seen_final_segments.clear()
        self._seen_final_set.clear()
        self._committed_until = 0.0
        update = self._clear_buffers()
        # Bump revision even if screen was already empty to invalidate any pending writer item.
        if not update.changed:
            self._revision += 1
        return StateUpdate(
            changed=update.changed,
            display="",
            revision=self._revision,
            is_priority=True,
            session_id=self._session_id,
        )
