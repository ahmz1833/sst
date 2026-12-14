"""English-to-Persian live subtitle translation via OpenRouter (default Gemini 2.5 Flash Lite)."""

from __future__ import annotations

import collections
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

import arabic_reshaper
import httpx
from bidi.algorithm import get_display

from captioner.config import DEFAULT_TRANSLATE_MODEL, redact_secrets
from captioner.proxy import ParsedProxy, build_httpx_client
from captioner.state import StateUpdate, wrap_caption


logger = logging.getLogger(__name__)

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
RLM = "\u200f"
_WHITESPACE_RE = re.compile(r"\s+")
_RESHAPER = arabic_reshaper.ArabicReshaper()
_BIDI_STRIP_TRANS = str.maketrans("", "", "\u200c\u200d\u200e\u200f")


def _contains_arabic_script(text: str) -> bool:
    return any(
        ("\u0600" <= ch <= "\u06ff") or ("\u0750" <= ch <= "\u077f") or ("\u08a0" <= ch <= "\u08ff")
        for ch in text
    )


def shape_persian_for_obs_ft2(text: str) -> str:
    """Reshape and visually reorder Persian lines for OBS Text (FreeType 2) without HarfBuzz/Bidi."""
    if not text:
        return ""
    out_lines: list[str] = []
    for line in text.split("\n"):
        if not _contains_arabic_script(line):
            out_lines.append(line)
            continue
        cleaned = line.replace("\u200e", "").replace("\u200f", "")
        reshaped = _RESHAPER.reshape(cleaned)
        visual = get_display(reshaped, base_dir="R")
        out_lines.append(visual.translate(_BIDI_STRIP_TRANS))
    return "\n".join(out_lines)


class TranslatorError(Exception):
    """Base error for translation failures."""


class TranslatorFatalError(TranslatorError):
    """Non-retriable translation error (invalid API key 401/403 or exhausted credit 402)."""


class TranslatorTransientError(TranslatorError):
    """Temporary translation error (timeout, 429 rate limit, 5xx)."""


def clean_persian_translation(text: str) -> str:
    """Normalize LLM Persian output by stripping chatter/quotes and standardizing Persian letters."""
    cleaned = text.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned.strip("`").strip()
    if len(cleaned) >= 2 and (
        (cleaned[0] == '"' and cleaned[-1] == '"')
        or (cleaned[0] == "'" and cleaned[-1] == "'")
        or (cleaned[0] == "«" and cleaned[-1] == "»")
    ):
        cleaned = cleaned[1:-1].strip()
    cleaned = cleaned.replace("\u064a", "\u06cc").replace("\u0649", "\u06cc").replace("\u0643", "\u06a9")
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def format_persian_caption(tokens: Sequence[str], line_width: int = 42, max_lines: int = 2) -> str:
    """Wrap Persian words to max_lines and preserve RTL base direction on mixed-script lines."""
    wrapped = wrap_caption(tokens, line_width=line_width, max_lines=max_lines)
    if not wrapped:
        return ""
    fixed_lines: list[str] = []
    for line in wrapped.splitlines():
        if line and line[0].isascii() and line[0].isalnum():
            fixed_lines.append(f"{RLM}{line}")
        else:
            fixed_lines.append(line)
    return "\n".join(fixed_lines)


@dataclass(frozen=True)
class TranslationSegment:
    """A single discrete translated Persian subtitle segment with a stable ID for UI animation."""

    id: int
    text: str
    line_count: int


class TranslationState:
    """Deterministic display state for translated Persian captions (no I/O or wall clock)."""

    def __init__(
        self,
        *,
        line_width: int = 52,
        max_lines: int = 3,
        hold_seconds: float = 5.0,
        flow_mode: str = "stream",
        max_segments: int = 4,
    ) -> None:
        if line_width < 1:
            raise ValueError("line_width must be >= 1")
        if max_lines < 1:
            raise ValueError("max_lines must be >= 1")
        if hold_seconds <= 0:
            raise ValueError("hold_seconds must be > 0")
        if flow_mode not in ("stream", "sentence"):
            raise ValueError("flow_mode must be 'stream' or 'sentence'")

        self.line_width = line_width
        self.max_lines = max_lines
        self.hold_seconds = hold_seconds
        self.flow_mode = flow_mode
        self.max_segments = max(1, max_segments)
        self._session_id: int = 1
        self._revision: int = 0
        self._next_segment_id: int = 0
        self._segments: collections.deque[TranslationSegment] = collections.deque()
        self._display: str = ""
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
    def segments(self) -> tuple[TranslationSegment, ...]:
        return tuple(self._segments)

    def apply_translation(self, session_id: int, persian_text: str, now: float) -> StateUpdate:
        """Append (stream) or replace (sentence) a translated Persian segment without fragmenting sentences."""
        if session_id != self._session_id:
            return self._no_change()

        cleaned = clean_persian_translation(persian_text)
        words = [w for w in cleaned.split() if w]
        if not words:
            return self._no_change()

        formatted = format_persian_caption(
            words,
            line_width=self.line_width,
            max_lines=self.max_lines,
        )
        if not formatted:
            return self._no_change()

        prev_display = self._display
        self._next_segment_id += 1
        seg = TranslationSegment(
            id=self._next_segment_id,
            text=formatted,
            line_count=len(formatted.splitlines()),
        )

        if self.flow_mode == "sentence":
            self._segments.clear()
            self._segments.append(seg)
        else:
            self._segments.append(seg)
            while len(self._segments) > self.max_segments:
                self._segments.popleft()
            while len(self._segments) > 1 and sum(s.line_count for s in self._segments) > self.max_lines:
                self._segments.popleft()

        new_display = "\n".join(s.text for s in self._segments)
        changed = new_display != prev_display or self.flow_mode == "sentence"
        if changed:
            self._display = new_display
            self._revision += 1
        self._clear_at = now + self.hold_seconds
        self._timer_revision = self._revision
        return StateUpdate(
            changed=changed,
            display=self._display,
            revision=self._revision,
            is_priority=True,
            session_id=self._session_id,
        )

    def poll(self, now: float) -> StateUpdate:
        """Clear translated captions after the hold timer expires."""
        if self._clear_at is None or self._timer_revision is None:
            return self._no_change()
        if self._timer_revision != self._revision:
            return self._no_change()
        if now < self._clear_at:
            return self._no_change()
        return self._clear_buffers(force_bump=False)

    def clear(self, now: float | None = None) -> StateUpdate:
        """Operator clear: empty Persian buffer and advance revision."""
        del now
        return self._clear_buffers(force_bump=True)

    def reset_session(self) -> StateUpdate:
        """Advance session epoch on disconnect/restart and clear old Persian text."""
        self._session_id += 1
        return self._clear_buffers(force_bump=True)

    def _clear_buffers(self, *, force_bump: bool) -> StateUpdate:
        was_non_empty = bool(self._display or self._segments)
        self._segments.clear()
        self._display = ""
        self._clear_at = None
        self._timer_revision = None
        if was_non_empty or force_bump:
            self._revision += 1
        return StateUpdate(
            changed=was_non_empty,
            display="",
            revision=self._revision,
            is_priority=True,
            session_id=self._session_id,
        )

    def _no_change(self) -> StateUpdate:
        return StateUpdate(
            changed=False,
            display=self._display,
            revision=self._revision,
            is_priority=False,
            session_id=self._session_id,
        )


class TranslationClauseBuffer:
    """Batches finalized English segments into natural clauses without losing words."""

    def __init__(self, *, max_words_before_flush: int = 10, comma_flush_words: int = 6) -> None:
        self.max_words_before_flush = max_words_before_flush
        self.comma_flush_words = comma_flush_words
        self._session_id: int = 1
        self._words: list[str] = []

    def add_final(self, session_id: int, text: str, *, speech_final: bool) -> str | None:
        if session_id != self._session_id:
            self._session_id = session_id
            self._words.clear()

        cleaned = text.strip()
        if cleaned:
            self._words.extend(cleaned.split())

        if not self._words:
            return None

        last_word = self._words[-1]
        sentence_end = last_word.endswith((".", "?", "!", ";", ":")) and len(self._words) >= 2
        clause_pause = last_word.endswith((",", "—")) and len(self._words) >= self.comma_flush_words
        long_clause = len(self._words) >= self.max_words_before_flush

        if speech_final or sentence_end or clause_pause or long_clause:
            clause = " ".join(self._words)
            self._words.clear()
            return clause
        return None

    def flush(self, session_id: int) -> str | None:
        if session_id != self._session_id or not self._words:
            return None
        clause = " ".join(self._words)
        self._words.clear()
        return clause

    def reset(self, new_session_id: int) -> None:
        self._session_id = new_session_id
        self._words.clear()


class TextTranslator(Protocol):
    """Protocol implemented by OpenRouterTranslator and offline fake translators."""

    def translate(
        self,
        english_text: str,
        *,
        context: Sequence[tuple[str, str]] = (),
    ) -> str: ...

    def close(self) -> None: ...


def build_translation_messages(
    english_text: str,
    *,
    context: Sequence[tuple[str, str]] = (),
    keyterms: Sequence[str] = (),
) -> list[dict[str, str]]:
    """Build chat messages tuned for natural, concise spoken-register Persian subtitles."""
    terms_hint = ""
    if keyterms:
        joined = ", ".join(keyterms[:40])
        terms_hint = (
            f"\nWebinar terms/names to keep accurate (keep brand/technical acronyms natural for Persian tech viewers): {joined}."
        )

    system_prompt = (
        "You are a professional live English-to-Persian webinar subtitle translator.\n"
        "Rules:\n"
        "1. Translate the user's latest English utterance into natural, fluent, standard spoken-register Persian (فارسی روان و طبیعی).\n"
        "2. Preserve exact meaning, numbers, names, and technical accuracy without adding words or commentary.\n"
        "3. Use standard Persian script (ی and ک) and natural Persian word order (SOV).\n"
        "4. Keep short widely recognized technical acronyms/brands (e.g., OBS, API, AI, Deepgram) readable as appropriate.\n"
        "5. Prior assistant/user turns are context ONLY for pronouns and continuity. Translate ONLY the latest user message.\n"
        "6. Output ONLY the Persian translation text—no quotes, no labels, no notes, no markdown."
        f"{terms_hint}"
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for prev_en, prev_fa in context[-3:]:
        messages.append({"role": "user", "content": prev_en})
        messages.append({"role": "assistant", "content": prev_fa})
    messages.append({"role": "user", "content": english_text})
    return messages


class OpenRouterTranslator:
    """OpenRouter Chat Completions translator using httpx."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_TRANSLATE_MODEL,
        keyterms: Sequence[str] = (),
        timeout_seconds: float = 10.0,
        endpoint_url: str = OPENROUTER_CHAT_URL,
        http_client: httpx.Client | None = None,
        proxy: ParsedProxy | str | None = None,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.keyterms = tuple(keyterms)
        self.endpoint_url = endpoint_url
        self._owns_client = http_client is None
        self._client = http_client or build_httpx_client(proxy, timeout_seconds=timeout_seconds)

    def translate(
        self,
        english_text: str,
        *,
        context: Sequence[tuple[str, str]] = (),
    ) -> str:
        messages = build_translation_messages(
            english_text,
            context=context,
            keyterms=self.keyterms,
        )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://localhost/captioner",
            "X-Title": "Webinar Live Captioner",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": 400,
        }

        try:
            response = self._client.post(self.endpoint_url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise TranslatorTransientError("OpenRouter request timed out.") from exc
        except httpx.HTTPError as exc:
            safe_msg = redact_secrets(f"{type(exc).__name__}: {exc}", (self._api_key,))
            raise TranslatorTransientError(f"OpenRouter network error: {safe_msg}") from exc

        status = response.status_code
        if status in (401, 403):
            raise TranslatorFatalError(
                f"OpenRouter authentication failed ({status}); verify OPENROUTER_API_KEY."
            )
        if status == 402:
            raise TranslatorFatalError(
                "OpenRouter credits exhausted (402 Payment Required); disabling translation."
            )
        if status == 429 or status >= 500:
            raise TranslatorTransientError(f"OpenRouter transient error (HTTP {status}).")
        if status >= 400:
            body_preview = redact_secrets(response.text[:200], (self._api_key,))
            raise TranslatorTransientError(f"OpenRouter error (HTTP {status}): {body_preview}")

        try:
            data = response.json()
            raw_content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TranslatorTransientError(f"Unexpected OpenRouter response format: {type(exc).__name__}") from exc

        return clean_persian_translation(str(raw_content or ""))

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


@dataclass(frozen=True)
class _TranslationJob:
    session_id: int
    epoch: int
    english_text: str


class TranslationWorker:
    """Asynchronous worker that translates all finalized English clauses without dropping speech."""

    def __init__(
        self,
        translator: TextTranslator,
        *,
        on_translation: Callable[[int, str], None],
        on_fatal_error: Callable[[Exception], None] | None = None,
        max_pending: int = 32,
        max_merged_words: int = 45,
    ) -> None:
        self._translator = translator
        self._on_translation = on_translation
        self._on_fatal_error = on_fatal_error
        self._max_pending = max(1, max_pending)
        self._max_merged_words = max(10, max_merged_words)

        self._cond = threading.Condition()
        self._queue: collections.deque[_TranslationJob] = collections.deque()
        self._history: collections.deque[tuple[str, str]] = collections.deque(maxlen=4)
        self._epoch: int = 0
        self._disabled: bool = False
        self._stopping: bool = False
        self._dropped_jobs: int = 0
        self._thread: threading.Thread | None = None

    @property
    def disabled(self) -> bool:
        with self._cond:
            return self._disabled

    @property
    def dropped_jobs(self) -> int:
        with self._cond:
            return self._dropped_jobs

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run_loop, name="openrouter-translate", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.5) -> None:
        with self._cond:
            self._stopping = True
            self._queue.clear()
            self._cond.notify_all()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=timeout)
        self._translator.close()

    def enqueue(self, session_id: int, english_text: str) -> bool:
        cleaned = english_text.strip()
        if not cleaned:
            return False
        with self._cond:
            if self._stopping or self._disabled:
                return False
            if self._queue:
                last = self._queue[-1]
                combined_words = len(last.english_text.split()) + len(cleaned.split())
                if (
                    last.session_id == session_id
                    and last.epoch == self._epoch
                    and combined_words <= self._max_merged_words
                ):
                    self._queue[-1] = _TranslationJob(
                        session_id=session_id,
                        epoch=self._epoch,
                        english_text=f"{last.english_text} {cleaned}",
                    )
                    self._cond.notify_all()
                    return True
            if len(self._queue) >= self._max_pending:
                # Merge the two oldest queued jobs rather than dropping spoken words.
                oldest = self._queue.popleft()
                if self._queue and self._queue[0].session_id == oldest.session_id and self._queue[0].epoch == oldest.epoch:
                    nxt = self._queue[0]
                    self._queue[0] = _TranslationJob(
                        session_id=nxt.session_id,
                        epoch=nxt.epoch,
                        english_text=f"{oldest.english_text} {nxt.english_text}",
                    )
                else:
                    self._dropped_jobs += 1
            self._queue.append(
                _TranslationJob(session_id=session_id, epoch=self._epoch, english_text=cleaned)
            )
            self._cond.notify_all()
            return True

    def invalidate(self) -> None:
        """Discard pending jobs, clear conversational context, and ignore any in-flight result."""
        with self._cond:
            self._epoch += 1
            self._queue.clear()
            self._history.clear()
            self._cond.notify_all()

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping and not self._disabled:
                    self._cond.wait(timeout=0.5)
                if self._stopping or self._disabled:
                    return
                job = self._queue.popleft()
                context_snapshot = list(self._history)

            try:
                persian = self._translator.translate(job.english_text, context=context_snapshot)
            except TranslatorFatalError as exc:
                logger.error("%s", exc)
                with self._cond:
                    self._disabled = True
                    self._queue.clear()
                    self._cond.notify_all()
                if self._on_fatal_error is not None:
                    self._on_fatal_error(exc)
                return
            except TranslatorTransientError as exc:
                logger.warning("Translation skipped (%s); English captions remain active.", exc)
                continue
            except Exception as exc:
                logger.warning("Unexpected translation error (%s); skipping segment.", type(exc).__name__)
                continue

            if not persian:
                continue

            with self._cond:
                if self._stopping or self._disabled or job.epoch != self._epoch:
                    continue
                self._history.append((job.english_text, persian))

            self._on_translation(job.session_id, persian)
