"""Deepgram Nova-3 WebSocket streaming client with backoff, keepalive, and session isolation."""

from __future__ import annotations

import logging
import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import websockets.sync.client as websockets_sync_client
from websockets.uri import parse_uri as parse_ws_uri
from deepgram import DeepgramClient
from deepgram.core.api_error import ApiError
from deepgram.core.events import EventType
from deepgram.listen.v1.types import (
    ListenV1CloseStream,
    ListenV1Error,
    ListenV1KeepAlive,
    ListenV1Results,
    ListenV1UtteranceEnd,
)

from captioner.audio import BoundedAudioQueue
from captioner.config import redact_secrets
from captioner.proxy import ParsedProxy, build_httpx_client, open_socks5_socket, parse_proxy_url
from captioner.state import TranscriptEvent, UtteranceEndEvent


logger = logging.getLogger(__name__)


class DeepgramAuthError(Exception):
    """Raised when Deepgram rejects the API key (401/403); should not retry."""


@dataclass(frozen=True)
class DeepgramStreamErrorEvent:
    """Normalized Deepgram WebSocket error message."""

    code: str | None
    description: str


def compute_backoff(
    attempt: int,
    *,
    base_seconds: float = 0.5,
    max_seconds: float = 15.0,
    rng: Callable[[], float] | None = None,
) -> float:
    """Compute capped exponential backoff with equal jitter."""
    rand_fn = rng or random.random
    ceiling = min(max_seconds, base_seconds * (2 ** max(0, attempt)))
    factor = 0.5 + 0.5 * max(0.0, min(1.0, float(rand_fn())))
    return ceiling * factor


def is_auth_exception(exc: BaseException) -> bool:
    """Return True if an exception represents an authentication/authorization failure."""
    if isinstance(exc, ApiError):
        return exc.status_code in (401, 403)
    msg = str(exc).lower()
    return (
        "invalid credentials" in msg
        or "http 401" in msg
        or "status 401" in msg
        or "401 unauthorized" in msg
        or "http 403" in msg
        or "403 forbidden" in msg
    )


def parse_deepgram_message(
    message: Any,
    session_id: int,
) -> TranscriptEvent | UtteranceEndEvent | DeepgramStreamErrorEvent | None:
    """Parse a Deepgram v1 WebSocket message into normalized captioner events."""
    if message is None or isinstance(message, bytes):
        return None

    msg_type = getattr(message, "type", None)

    if isinstance(message, ListenV1Results) or msg_type == "Results":
        channel = getattr(message, "channel", None)
        alternatives = getattr(channel, "alternatives", None) or []
        transcript = ""
        if alternatives:
            transcript = str(getattr(alternatives[0], "transcript", "") or "")
        return TranscriptEvent(
            session_id=session_id,
            text=transcript,
            is_final=bool(getattr(message, "is_final", False)),
            speech_final=bool(getattr(message, "speech_final", False)),
            start=float(getattr(message, "start", 0.0) or 0.0),
            duration=float(getattr(message, "duration", 0.0) or 0.0),
        )

    if isinstance(message, ListenV1UtteranceEnd) or msg_type == "UtteranceEnd":
        return UtteranceEndEvent(
            session_id=session_id,
            last_word_end=float(getattr(message, "last_word_end", 0.0) or 0.0),
        )

    if isinstance(message, ListenV1Error) or msg_type == "Error":
        code = getattr(message, "code", None)
        desc = str(getattr(message, "description", None) or getattr(message, "message", "") or "Deepgram error")
        return DeepgramStreamErrorEvent(code=code, description=desc)

    return None


class DeepgramSocket(Protocol):
    """Minimal socket protocol matching deepgram.listen.v1.socket_client.V1SocketClient."""

    def on(self, event_name: Any, callback: Callable[[Any], Any]) -> None: ...

    def start_listening(self) -> None: ...

    def send_media(self, message: bytes) -> None: ...

    def send_keep_alive(self, message: Any = None) -> None: ...

    def send_close_stream(self, message: Any = None) -> None: ...


class DeepgramConnector(Protocol):
    """Context-manager factory for opening a Deepgram live streaming socket."""

    def connect(self, **options: Any) -> Any: ...


_proxy_local = threading.local()


def _deepgram_transport_factory(url: str, headers: dict[str, str]) -> Any:
    """Open a Deepgram WebSocket directly or via the configured HTTP/SOCKS5 proxy."""
    proxy_cfg: ParsedProxy | None = getattr(_proxy_local, "proxy", None)
    if proxy_cfg is None:
        return websockets_sync_client.connect(url, additional_headers=headers, proxy=None, legacy=True)
    if proxy_cfg.is_http:
        return websockets_sync_client.connect(url, additional_headers=headers, proxy=proxy_cfg.url, legacy=True)

    ws_uri = parse_ws_uri(url)
    sock = open_socks5_socket(proxy_cfg, ws_uri.host, ws_uri.port, timeout=10.0)
    try:
        return websockets_sync_client.connect(
            url, additional_headers=headers, sock=sock, proxy=None, legacy=True
        )
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class SDKDeepgramConnector:
    """Production Deepgram connector wrapping deepgram-sdk v7 DeepgramClient."""

    def __init__(
        self,
        api_key: str,
        *,
        proxy: ParsedProxy | str | None = None,
        environment: Any | None = None,
    ) -> None:
        self._api_key = api_key
        self._proxy: ParsedProxy | None = parse_proxy_url(proxy) if isinstance(proxy, str) else proxy
        self._httpx_client = build_httpx_client(self._proxy, timeout_seconds=60.0)
        client_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "transport_factory": _deepgram_transport_factory,
            "httpx_client": self._httpx_client,
        }
        if environment is not None:
            client_kwargs["environment"] = environment
        self._client = DeepgramClient(**client_kwargs)

    @contextmanager
    def connect(self, **options: Any) -> Any:
        prev = getattr(_proxy_local, "proxy", None)
        _proxy_local.proxy = self._proxy
        cm = self._client.listen.v1.connect(**options)
        try:
            sock = cm.__enter__()
        except BaseException as exc:
            _proxy_local.proxy = prev
            if not cm.__exit__(type(exc), exc, exc.__traceback__):
                raise
            return
        _proxy_local.proxy = prev
        try:
            yield sock
        except BaseException as exc:
            if not cm.__exit__(type(exc), exc, exc.__traceback__):
                raise
        else:
            cm.__exit__(None, None, None)

    def close(self) -> None:
        self._httpx_client.close()


def build_listen_options(
    *,
    sample_rate: int,
    channels: int = 1,
    encoding: str = "linear16",
    model: str = "nova-3",
    language: str = "en",
    endpointing_ms: int = 300,
    punctuate: bool = True,
    interim_results: bool = True,
    keyterms: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build keyword arguments for DeepgramClient.listen.v1.connect."""
    options: dict[str, Any] = {
        "model": model,
        "language": language,
        "punctuate": punctuate,
        "interim_results": interim_results,
        "endpointing": str(endpointing_ms),
        "encoding": encoding,
        "sample_rate": str(sample_rate),
        "channels": str(channels),
    }
    if keyterms:
        options["keyterm"] = list(keyterms)
    return options


class DeepgramStreamSession:
    """Manages Deepgram WebSocket connections, audio sending, keepalive, and reconnects."""

    def __init__(
        self,
        *,
        connector: DeepgramConnector,
        audio_queue: BoundedAudioQueue,
        listen_options: dict[str, Any],
        on_event: Callable[[TranscriptEvent | UtteranceEndEvent], None],
        on_session_reset: Callable[[int], None],
        on_fatal_error: Callable[[Exception], None],
        get_session_id: Callable[[], int],
        api_key_for_redaction: str = "",
        keepalive_interval: float = 5.0,
        backoff_base_seconds: float = 0.5,
        backoff_max_seconds: float = 15.0,
        clock: Callable[[], float] | None = None,
        rng: Callable[[], float] | None = None,
    ) -> None:
        self._connector = connector
        self._audio_queue = audio_queue
        self._listen_options = listen_options
        self._on_event = on_event
        self._on_session_reset = on_session_reset
        self._on_fatal_error = on_fatal_error
        self._get_session_id = get_session_id
        self._secret = api_key_for_redaction
        self._keepalive_interval = keepalive_interval
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds
        self._clock = clock or time.monotonic
        self._rng = rng

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._active_socket: DeepgramSocket | None = None
        self._active_session_id: int = 0
        self._last_tx_at: float = 0.0

        self._conn_thread: threading.Thread | None = None
        self._send_thread: threading.Thread | None = None

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._active_socket is not None

    def start(self) -> None:
        if self._conn_thread is not None:
            return
        self._stop_event.clear()
        self._conn_thread = threading.Thread(target=self._connection_loop, name="deepgram-conn", daemon=True)
        self._send_thread = threading.Thread(target=self._send_loop, name="deepgram-send", daemon=True)
        self._conn_thread.start()
        self._send_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        with self._lock:
            sock = self._active_socket
            self._active_socket = None
        if sock is not None:
            try:
                sock.send_close_stream(ListenV1CloseStream(type="CloseStream"))
            except Exception:
                pass
        if self._send_thread is not None:
            self._send_thread.join(timeout=timeout)
            self._send_thread = None
        if self._conn_thread is not None:
            self._conn_thread.join(timeout=min(1.0, timeout))
            if self._conn_thread.is_alive() and sock is not None:
                ws = getattr(sock, "_websocket", None)
                if ws is not None and hasattr(ws, "close"):
                    try:
                        ws.close()
                    except Exception:
                        pass
                self._conn_thread.join(timeout=timeout)
            self._conn_thread = None

    def _safe_err(self, exc: BaseException) -> str:
        return redact_secrets(f"{type(exc).__name__}: {exc}", (self._secret,))

    def _connection_loop(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            session_id = self._get_session_id()
            connection_failed_cleanly = False
            try:
                logger.info(
                    "Connecting to Deepgram (%s, %s, %s Hz, mono, linear16)...",
                    self._listen_options.get("model"),
                    self._listen_options.get("language"),
                    self._listen_options.get("sample_rate"),
                )
                with self._connector.connect(**self._listen_options) as sock:
                    self._run_single_socket(sock, session_id)
                    attempt = 0
                    connection_failed_cleanly = True
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                if is_auth_exception(exc):
                    auth_err = DeepgramAuthError(
                        "Deepgram authentication failed (401/403); verify DEEPGRAM_API_KEY."
                    )
                    logger.error("%s", auth_err)
                    self._on_fatal_error(auth_err)
                    self._stop_event.set()
                    return
                logger.warning("Deepgram connection error (%s); dropping outage audio and retrying.", self._safe_err(exc))
            finally:
                with self._lock:
                    if self._active_session_id == session_id:
                        self._active_socket = None

            if self._stop_event.is_set():
                break

            # Reset session and expire displayed captions on outage/disconnect.
            self._audio_queue.clear()
            self._on_session_reset(session_id)

            if connection_failed_cleanly:
                # Server closed an established stream unexpectedly; reconnect with backoff.
                pass

            delay = compute_backoff(
                attempt,
                base_seconds=self._backoff_base,
                max_seconds=self._backoff_max,
                rng=self._rng,
            )
            attempt += 1
            logger.info("Reconnecting to Deepgram in %.2f s (attempt %d).", delay, attempt)
            self._stop_event.wait(timeout=delay)

    def _run_single_socket(self, sock: DeepgramSocket, conn_session_id: int) -> None:
        closed_event = threading.Event()
        had_open = False

        def on_open(_event: Any) -> None:
            nonlocal had_open
            if self._stop_event.is_set():
                return
            with self._lock:
                self._active_session_id = conn_session_id
                self._active_socket = sock
                self._last_tx_at = self._clock()
            had_open = True
            self._audio_queue.clear()
            logger.info("Deepgram stream open (session %d).", conn_session_id)

        def on_message(raw_msg: Any) -> None:
            if self._stop_event.is_set():
                return
            with self._lock:
                if conn_session_id != self._active_session_id:
                    return
            parsed = parse_deepgram_message(raw_msg, conn_session_id)
            if parsed is None:
                return
            if isinstance(parsed, DeepgramStreamErrorEvent):
                logger.error(
                    "Deepgram server error (code=%s): %s",
                    parsed.code or "unknown",
                    redact_secrets(parsed.description, (self._secret,)),
                )
                return
            self._on_event(parsed)

        def on_error(err: Any) -> None:
            if self._stop_event.is_set():
                return
            logger.warning("Deepgram stream error (session %d): %s", conn_session_id, redact_secrets(str(err), (self._secret,)))

        def on_close(_event: Any) -> None:
            with self._lock:
                if self._active_session_id == conn_session_id:
                    self._active_socket = None
            if had_open and not self._stop_event.is_set():
                logger.warning("Deepgram stream closed (session %d).", conn_session_id)
            closed_event.set()

        sock.on(EventType.OPEN, on_open)
        sock.on(EventType.MESSAGE, on_message)
        sock.on(EventType.ERROR, on_error)
        sock.on(EventType.CLOSE, on_close)

        # Run blocking listener; exits when socket closes or stop_event closes stream.
        sock.start_listening()
        closed_event.wait(timeout=0.1)

    def _send_loop(self) -> None:
        while not self._stop_event.is_set():
            block = self._audio_queue.pop(timeout=0.1)
            with self._lock:
                sock = self._active_socket
                last_tx = self._last_tx_at

            if sock is None:
                # Outage or not yet connected: discard queued audio so stale audio does not pile up.
                if block is not None:
                    self._audio_queue.clear()
                continue

            now = self._clock()
            if block is not None:
                try:
                    sock.send_media(block)
                    with self._lock:
                        if self._active_socket is sock:
                            self._last_tx_at = now
                except Exception as exc:
                    if not self._stop_event.is_set():
                        logger.warning("Deepgram send_media failed: %s", self._safe_err(exc))
                    with self._lock:
                        if self._active_socket is sock:
                            self._active_socket = None
                continue

            # No audio block in this interval; send KeepAlive if transmission is intentionally paused.
            if self._keepalive_interval > 0 and (now - last_tx) >= self._keepalive_interval:
                try:
                    sock.send_keep_alive(ListenV1KeepAlive(type="KeepAlive"))
                    with self._lock:
                        if self._active_socket is sock:
                            self._last_tx_at = now
                except Exception as exc:
                    if not self._stop_event.is_set():
                        logger.warning("Deepgram KeepAlive failed: %s", self._safe_err(exc))
                    with self._lock:
                        if self._active_socket is sock:
                            self._active_socket = None
