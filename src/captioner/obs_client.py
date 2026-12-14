"""OBS WebSocket v5 client, source validation, and serialized coalescing writer."""

from __future__ import annotations

import logging
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import obsws_python as obs
from obsws_python.error import OBSSDKError, OBSSDKRequestError

from captioner.config import redact_secrets


logger = logging.getLogger(__name__)

# Known OBS Text source kinds across Linux, macOS, and Windows.
TEXT_INPUT_KINDS = frozenset(
    {
        "text_gdiplus",
        "text_gdiplus_v2",
        "text_gdiplus_v3",
        "text_ft2_source",
        "text_ft2_source_v2",
        "text_pango_source",
    }
)


class OBSConnectionError(Exception):
    """Raised when connecting or authenticating to OBS WebSocket fails."""


class OBSAuthError(OBSConnectionError):
    """Raised when OBS WebSocket authentication fails (bad password)."""


class OBSSourceError(Exception):
    """Raised when the configured OBS input is missing, not a Text source, or file-backed."""


@dataclass(frozen=True)
class OBSSourceInfo:
    """Validated OBS Text input metadata."""

    name: str
    input_kind: str
    read_from_file: bool


class OBSTransport(Protocol):
    """Protocol implemented by real and fake OBS clients."""

    def connect(self) -> None: ...

    def validate_source(self, source_name: str) -> OBSSourceInfo: ...

    def set_text(self, source_name: str, text: str) -> None: ...

    def close(self) -> None: ...


def validate_text_input_settings(source_name: str, input_kind: str, input_settings: dict[str, Any]) -> OBSSourceInfo:
    """Validate that an OBS input is a direct-text source (not file-backed)."""
    kind_lower = (input_kind or "").lower()
    is_text_kind = (kind_lower in TEXT_INPUT_KINDS) or kind_lower.startswith("text_")
    if not is_text_kind:
        raise OBSSourceError(
            f"OBS input '{source_name}' has type '{input_kind}', which is not a supported Text source."
        )

    read_from_file = bool(input_settings.get("read_from_file", False))
    if read_from_file:
        raise OBSSourceError(
            f"OBS Text source '{source_name}' has 'Read from file' enabled; turn it off to allow direct updates."
        )

    return OBSSourceInfo(
        name=source_name,
        input_kind=input_kind,
        read_from_file=read_from_file,
    )


class OBSWebSocketTransport:
    """OBS WebSocket v5 transport backed by obsws-python."""

    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self._password = password
        self.timeout = timeout
        self._client: obs.ReqClient | None = None
        self._io_lock = threading.RLock()

    def connect(self) -> None:
        with self._io_lock:
            self.close()
            try:
                self._client = obs.ReqClient(
                    host=self.host,
                    port=self.port,
                    password=self._password,
                    timeout=self.timeout,
                )
            except OBSSDKError as exc:
                msg = redact_secrets(str(exc), (self._password,))
                lowered = msg.lower()
                if "authentication" in lowered or "identify" in lowered or "opcode 2" in lowered:
                    raise OBSAuthError(
                        f"OBS WebSocket authentication failed at {self.host}:{self.port}; verify OBS_WEBSOCKET_PASSWORD."
                    ) from exc
                raise OBSConnectionError(f"OBS WebSocket error at {self.host}:{self.port}: {msg}") from exc
            except (ConnectionRefusedError, TimeoutError, OSError) as exc:
                msg = redact_secrets(str(exc), (self._password,))
                raise OBSConnectionError(
                    f"Unable to reach OBS WebSocket at {self.host}:{self.port} ({type(exc).__name__}: {msg})."
                ) from exc
            except Exception as exc:
                msg = redact_secrets(str(exc), (self._password,))
                raise OBSConnectionError(
                    f"Failed to connect to OBS WebSocket at {self.host}:{self.port}: {msg}"
                ) from exc

    def _require_client(self) -> obs.ReqClient:
        if self._client is None:
            raise OBSConnectionError("OBS WebSocket client is not connected.")
        return self._client

    def validate_source(self, source_name: str) -> OBSSourceInfo:
        with self._io_lock:
            client = self._require_client()
            try:
                resp = client.get_input_settings(source_name)
            except OBSSDKRequestError as exc:
                if getattr(exc, "code", None) == 600:
                    raise OBSSourceError(
                        f"OBS input '{source_name}' was not found. Create a Text source named '{source_name}' in OBS."
                    ) from exc
                raise OBSSourceError(
                    f"Failed to inspect OBS input '{source_name}' (code={getattr(exc, 'code', '?')}): {exc}"
                ) from exc
            except Exception as exc:
                raise OBSConnectionError(f"Lost OBS connection while inspecting '{source_name}': {exc}") from exc

            input_kind = getattr(resp, "input_kind", "")
            input_settings = getattr(resp, "input_settings", {}) or {}
            return validate_text_input_settings(source_name, input_kind, input_settings)

    def set_text(self, source_name: str, text: str) -> None:
        with self._io_lock:
            client = self._require_client()
            try:
                # overlay=True preserves font, size, color, outline, and positioning configured in OBS.
                client.set_input_settings(
                    name=source_name,
                    settings={"text": text},
                    overlay=True,
                )
            except OBSSDKRequestError as exc:
                if getattr(exc, "code", None) == 600:
                    raise OBSSourceError(f"OBS input '{source_name}' no longer exists.") from exc
                raise OBSConnectionError(f"OBS SetInputSettings failed: {exc}") from exc
            except Exception as exc:
                raise OBSConnectionError(f"OBS SetInputSettings failed ({type(exc).__name__}): {exc}") from exc

    def refresh_browser_sources(self, port: int) -> list[str]:
        """Trigger OBS's Refresh button on any Browser Source pointing at our local overlay port."""
        refreshed: list[str] = []
        with self._io_lock:
            client = self._client
            if client is None:
                return refreshed
            try:
                resp = client.get_input_list(kind="browser_source")
            except Exception as exc:
                logger.debug("Skipping OBS Browser Source auto-refresh (GetInputList failed: %s).", exc)
                return refreshed

            inputs = getattr(resp, "inputs", None) or []
            for item in inputs:
                if isinstance(item, dict):
                    name = item.get("inputName") or item.get("input_name")
                else:
                    name = getattr(item, "inputName", None) or getattr(item, "input_name", None)
                if not name:
                    continue
                try:
                    settings_resp = client.get_input_settings(name)
                    settings = getattr(settings_resp, "input_settings", None) or {}
                    url = str(settings.get("url", "") or "").strip()
                    if not url:
                        continue
                    parsed = urllib.parse.urlsplit(url)
                    host = (parsed.hostname or "").lower()
                    if parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1") and parsed.port == port:
                        client.press_input_properties_button(name, "refreshnocache")
                        refreshed.append(str(name))
                except Exception as exc:
                    logger.debug("Unable to refresh OBS Browser Source '%s': %s", name, exc)
        return refreshed

    def close(self) -> None:
        with self._io_lock:
            client = self._client
            self._client = None
            if client is not None:
                try:
                    client.disconnect()
                except Exception:
                    pass


@dataclass
class _PendingUpdate:
    text: str
    revision: int
    is_priority: bool


@dataclass
class _SourceSlot:
    pending: _PendingUpdate | None = None
    latest_revision: int = -1
    last_sent_text: str | None = None
    last_interim_sent_at: float | None = None


class OBSWriter:
    """Serialized OBS caption writer supporting one or more Text sources with coalescing and recovery."""

    def __init__(
        self,
        transport: OBSTransport,
        source_name: str,
        *,
        extra_sources: tuple[str, ...] = (),
        coalesce_ms: int = 250,
        reconnect_initial_seconds: float = 0.5,
        reconnect_max_seconds: float = 10.0,
        clock: Callable[[], float] | None = None,
        get_current_display: Callable[[], tuple[str, int]] | None = None,
        get_current_displays: Callable[[], dict[str, tuple[str, int]]] | None = None,
        connected_initially: bool = True,
    ) -> None:
        self.transport = transport
        self.source_name = source_name
        sources: list[str] = [source_name]
        for extra in extra_sources:
            if extra and extra not in sources:
                sources.append(extra)
        self._sources: tuple[str, ...] = tuple(sources)

        self.coalesce_seconds = max(0.0, coalesce_ms / 1000.0)
        self.reconnect_initial_seconds = reconnect_initial_seconds
        self.reconnect_max_seconds = reconnect_max_seconds
        self._clock = clock or time.monotonic
        self._get_current_display = get_current_display
        self._get_current_displays = get_current_displays

        self._cond = threading.Condition()
        self._slots: dict[str, _SourceSlot] = {name: _SourceSlot() for name in self._sources}
        self._in_flight: bool = False

        self._connected: bool = connected_initially
        self._reconnect_attempt: int = 0
        self._next_reconnect_at: float = 0.0

        self._stopping: bool = False
        self._thread: threading.Thread | None = None

    @property
    def sources(self) -> tuple[str, ...]:
        return self._sources

    @property
    def connected(self) -> bool:
        with self._cond:
            return self._connected

    @property
    def last_sent_text(self) -> str | None:
        with self._cond:
            return self._slots[self.source_name].last_sent_text

    def last_sent_for(self, source_name: str) -> str | None:
        with self._cond:
            slot = self._slots.get(source_name)
            return None if slot is None else slot.last_sent_text

    def submit(self, text: str, revision: int, is_priority: bool) -> bool:
        """Queue the latest display value for the primary OBS source."""
        return self.submit_for(self.source_name, text, revision, is_priority)

    def submit_for(self, target_source: str, text: str, revision: int, is_priority: bool) -> bool:
        """Queue the latest caption display value for `target_source`; older revisions are dropped."""
        with self._cond:
            slot = self._slots.get(target_source)
            if slot is None:
                raise KeyError(f"Unknown OBSWriter target source: {target_source}")
            if revision < slot.latest_revision:
                return False
            slot.latest_revision = revision

            if slot.pending is not None:
                keep_priority = slot.pending.is_priority or is_priority
                slot.pending = _PendingUpdate(text=text, revision=revision, is_priority=keep_priority)
                self._cond.notify_all()
                return True

            if (not self._in_flight) and (slot.last_sent_text == text):
                return False

            slot.pending = _PendingUpdate(text=text, revision=revision, is_priority=is_priority)
            self._cond.notify_all()
            return True

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run_loop, name="obs-writer", daemon=True)
        self._thread.start()

    def stop(self, clear_timeout: float = 1.5) -> None:
        """Attempt a bounded final clear on all targets if connected, stop writer, and close transport."""
        with self._cond:
            if self._connected:
                for slot in self._slots.values():
                    next_rev = slot.latest_revision + 1
                    slot.latest_revision = next_rev
                    slot.pending = _PendingUpdate(text="", revision=next_rev, is_priority=True)
                self._cond.notify_all()

        deadline = self._clock() + clear_timeout
        with self._cond:
            while (
                any(slot.pending is not None for slot in self._slots.values()) or self._in_flight
            ) and self._connected:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            self._stopping = True
            self._cond.notify_all()

        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=max(0.2, clear_timeout))
        self.transport.close()

    def _pick_ready_source_locked(self, cur: float) -> tuple[str, _PendingUpdate] | None:
        # First pass: priority updates (finals, translations, clears).
        for name in self._sources:
            slot = self._slots[name]
            if slot.pending is not None and slot.pending.is_priority:
                pending = slot.pending
                slot.pending = None
                if pending.text == slot.last_sent_text:
                    continue
                return (name, pending)

        # Second pass: coalesced interim updates ready past the coalesce window.
        for name in self._sources:
            slot = self._slots[name]
            if slot.pending is None:
                continue
            if slot.last_interim_sent_at is not None and cur < slot.last_interim_sent_at + self.coalesce_seconds:
                continue
            pending = slot.pending
            slot.pending = None
            if pending.text == slot.last_sent_text:
                continue
            return (name, pending)
        return None

    def step(self, now: float | None = None) -> bool:
        """Perform at most one serialized OBS operation (reconnect or send). Returns True if work ran."""
        cur = self._clock() if now is None else now

        with self._cond:
            if not self._connected:
                if cur < self._next_reconnect_at:
                    return False
                self._in_flight = True
                action = "reconnect"
                target_name = ""
                pending_item: _PendingUpdate | None = None
            else:
                picked = self._pick_ready_source_locked(cur)
                if picked is None:
                    return False
                target_name, pending_item = picked
                self._in_flight = True
                action = "send"

        if action == "reconnect":
            return self._do_reconnect(cur)
        assert pending_item is not None
        return self._do_send(target_name, pending_item, cur)

    def _do_reconnect(self, cur: float) -> bool:
        try:
            self.transport.connect()
            for name in self._sources:
                self.transport.validate_source(name)
        except OBSAuthError as exc:
            logger.error("OBS reconnect authentication failed: %s", exc)
            self._schedule_reconnect(cur)
            return True
        except (OBSConnectionError, OBSSourceError) as exc:
            logger.warning("OBS reconnect failed (%s); retrying.", exc)
            self._schedule_reconnect(cur)
            return True
        except Exception as exc:
            logger.warning("OBS reconnect error (%s); retrying.", type(exc).__name__)
            self._schedule_reconnect(cur)
            return True

        with self._cond:
            self._connected = True
            self._reconnect_attempt = 0
            for slot in self._slots.values():
                slot.last_sent_text = None

            displays: dict[str, tuple[str, int]] = {}
            if self._get_current_displays is not None:
                displays = self._get_current_displays()
            elif self._get_current_display is not None:
                displays = {self.source_name: self._get_current_display()}

            for name, (display, revision) in displays.items():
                slot = self._slots.get(name)
                if slot is not None and revision >= slot.latest_revision:
                    slot.latest_revision = revision
                    slot.pending = _PendingUpdate(text=display, revision=revision, is_priority=True)

            self._in_flight = False
            self._cond.notify_all()
        logger.info("OBS reconnected and validated input(s): %s.", ", ".join(self._sources))
        return True

    def _schedule_reconnect(self, cur: float) -> None:
        with self._cond:
            delay = min(
                self.reconnect_max_seconds,
                self.reconnect_initial_seconds * (2 ** self._reconnect_attempt),
            )
            self._reconnect_attempt += 1
            self._next_reconnect_at = cur + delay
            self._in_flight = False
            self._cond.notify_all()

    def _do_send(self, target_name: str, pending: _PendingUpdate, cur: float) -> bool:
        try:
            self.transport.set_text(target_name, pending.text)
        except OBSSourceError as exc:
            logger.error("OBS source error during write to '%s': %s", target_name, exc)
            with self._cond:
                self._connected = False
                for slot in self._slots.values():
                    slot.last_sent_text = None
                self._next_reconnect_at = cur + self.reconnect_initial_seconds
                self._in_flight = False
                self._cond.notify_all()
            return True
        except Exception as exc:
            logger.warning(
                "OBS write failed (%s); continuing caption state while reconnecting. "
                "Fallback: hide caption source(s) in OBS if captions are stuck.",
                exc,
            )
            with self._cond:
                self._connected = False
                for slot in self._slots.values():
                    slot.last_sent_text = None
                self._next_reconnect_at = cur + self.reconnect_initial_seconds
                self._in_flight = False
                self._cond.notify_all()
            return True

        with self._cond:
            slot = self._slots[target_name]
            slot.last_sent_text = pending.text
            if not pending.is_priority:
                slot.last_interim_sent_at = cur
            self._in_flight = False
            self._cond.notify_all()
        return True

    def _next_wait_timeout(self, cur: float) -> float:
        with self._cond:
            if self._stopping:
                return 0.0
            if not self._connected:
                return max(0.05, self._next_reconnect_at - cur)

            min_wait: float | None = None
            for slot in self._slots.values():
                if slot.pending is None:
                    continue
                if slot.pending.is_priority or slot.last_interim_sent_at is None:
                    return 0.0
                wait = max(0.0, (slot.last_interim_sent_at + self.coalesce_seconds) - cur)
                min_wait = wait if min_wait is None else min(min_wait, wait)
            return 0.5 if min_wait is None else min_wait

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
            cur = self._clock()
            wait = self._next_wait_timeout(cur)
            if wait > 0:
                with self._cond:
                    if self._stopping:
                        return
                    self._cond.wait(timeout=wait)
                continue
            self.step(self._clock())
