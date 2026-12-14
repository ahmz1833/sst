"""Local HTTP + SSE server for OBS Browser Source English, Persian RTL, and Dual captions."""

from __future__ import annotations

import json
import logging
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Sequence


logger = logging.getLogger(__name__)

DEFAULT_BROWSER_HOST = "127.0.0.1"
DEFAULT_BROWSER_PORT = 8765
ENGLISH_OVERLAY_STYLES: tuple[str, ...] = ("combined", "broadcast", "word-reveal", "utterance")
DEFAULT_ENGLISH_STYLE = "combined"
DEFAULT_ENGLISH_MAX_LINES = 2


def _build_overlay_html(mode: str) -> str:
    """Return self-contained transparent HTML/CSS/JS for OBS Browser Source ('both', 'fa', or 'en')."""
    show_en = mode in ("both", "en")
    show_fa = mode in ("both", "fa")

    en_block = (
        '<div id="en-box" class="en-viewport" dir="ltr"><div id="en-track" class="en-track"></div></div>'
        if show_en
        else ""
    )
    fa_block = (
        '<div id="fa-box" class="fa-stream" dir="rtl" lang="fa"></div>'
        if show_fa
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Live Captions ({mode})</title>
<style>
  * {{
    box-sizing: border-box;
  }}
  html, body {{
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: transparent;
    overflow: hidden;
  }}
  .stage {{
    width: 100%;
    height: 100%;
    display: flex;
    align-items: flex-end;
    justify-content: center;
    padding: 20px 36px 28px 36px;
  }}
  .caption-card {{
    max-width: 92vw;
    min-width: 260px;
    padding: 14px 26px;
    border-radius: 14px;
    background: rgba(12, 15, 22, 0.85);
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45);
    opacity: 0;
    transform: translateY(8px);
    transition: opacity 180ms ease, transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
    display: flex;
    flex-direction: column;
    gap: 8px;
    overflow: hidden;
  }}
  .caption-card.visible {{
    opacity: 1;
    transform: translateY(0);
  }}
  .en-viewport {{
    width: 100%;
    overflow: hidden;
    position: relative;
  }}
  .en-viewport.empty,
  .fa-stream:empty {{
    display: none;
  }}
  .en-track {{
    position: relative;
    font-family: "Noto Sans", "Inter", "Segoe UI", Arial, sans-serif;
    font-size: 28px;
    font-weight: 600;
    line-height: 1.38;
    color: #f4f7fc;
    text-align: center;
    unicode-bidi: plaintext;
    text-wrap: pretty;
    will-change: transform, opacity;
  }}
  .en-word {{
    display: inline-block;
    margin-right: 0.27em;
    color: #f4f7fc;
    opacity: 1;
    text-shadow: 0 2px 6px rgba(0, 0, 0, 0.85);
    transition: color 360ms ease, opacity 160ms ease;
    will-change: opacity, transform;
  }}
  .en-word:last-child {{
    margin-right: 0;
  }}
  .en-provisional {{
    opacity: 0.70;
    color: #cbd5e1;
    font-weight: 500;
  }}
  .en-word-active {{
    color: #93c5fd;
  }}
  .en-word-soft {{
    animation: enSoftFade 130ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  .en-word-enter {{
    animation: enWordIn 140ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  .en-utterance-enter {{
    animation: enUtteranceIn 200ms cubic-bezier(0.22, 1, 0.36, 1) both;
  }}
  @keyframes enSoftFade {{
    from {{ opacity: 0; transform: translateY(2px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  @keyframes enWordIn {{
    from {{ opacity: 0; transform: translateY(5px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  @keyframes enUtteranceIn {{
    from {{ opacity: 0; transform: translateY(8px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  .fa-stream {{
    display: flex;
    flex-direction: column;
    gap: 4px;
    overflow: hidden;
  }}
  .fa-seg {{
    font-family: "Vazirmatn", "Noto Sans Arabic", "Noto Naskh Arabic", "Tahoma", sans-serif;
    font-size: 32px;
    font-weight: 600;
    line-height: 1.5;
    color: {"#ffe48f" if show_en else "#ffffff"};
    text-align: center;
    direction: rtl;
    unicode-bidi: plaintext;
    white-space: pre-wrap;
    word-break: break-word;
    text-shadow: 0 2px 6px rgba(0, 0, 0, 0.85);
    will-change: transform, opacity;
  }}
  .fa-seg.old {{
    opacity: 0.74;
    font-weight: 500;
  }}
</style>
</head>
<body>
  <div class="stage">
    <div id="card" class="caption-card">
      {en_block}
      {fa_block}
    </div>
  </div>
  <script>
    const MODE = "{mode}";
    const VALID_STYLES = new Set(["combined", "broadcast", "word-reveal", "utterance"]);
    const params = new URLSearchParams(window.location.search);
    const STYLE_OVERRIDE = VALID_STYLES.has(params.get("style")) ? params.get("style") : null;
    const rawLines = parseInt(params.get("lines") || "0", 10);
    const LINES_OVERRIDE = (rawLines >= 1 && rawLines <= 6) ? rawLines : 0;

    const card = document.getElementById("card");
    const enBox = document.getElementById("en-box");
    const enTrack = document.getElementById("en-track");
    const faBox = document.getElementById("fa-box");
    const ANIM = "transform 280ms cubic-bezier(0.22, 1, 0.36, 1), opacity 260ms ease";
    const EN_ROLL_ANIM = "transform 220ms cubic-bezier(0.22, 1, 0.36, 1)";

    let seenCommittedIds = new Set();
    let prevProvisionalCount = 0;
    let lastUtteranceKey = null;
    let lastEnStyle = null;
    let lastHeartbeatAt = Date.now();
    let activeEs = null;
    let reconnectTimer = null;

    function normalizeWordEntries(rawWords, fallbackText) {{
      if (Array.isArray(rawWords) && rawWords.length > 0) {{
        return rawWords.slice(-60);
      }}
      if (fallbackText && (!rawWords || rawWords.length === 0)) {{
        const tokens = fallbackText.trim().split(/\\s+/).filter(Boolean);
        return tokens.map((t, i) => ({{ id: i + 1, text: t }}));
      }}
      return [];
    }}

    function renderEnglishWords(state) {{
      if (!enBox || !enTrack) return false;
      const style = STYLE_OVERRIDE || (VALID_STYLES.has(state.english_style) ? state.english_style : "combined");
      const maxLines = LINES_OVERRIDE || (state.english_max_lines >= 1 ? state.english_max_lines : 2);
      const provisional = Array.isArray(state.english_provisional) ? state.english_provisional : [];
      const fallbackEn = (state && state.english) ? state.english : "";

      let committed;
      const uttKey = String(state.english_utterance_id || 0);
      if (style === "utterance") {{
        const uttWords = Array.isArray(state.english_utterance_words) ? state.english_utterance_words : null;
        committed = normalizeWordEntries(uttWords, provisional.length === 0 ? fallbackEn : "");
      }} else {{
        const rollingWords = Array.isArray(state.english_words) ? state.english_words : null;
        committed = normalizeWordEntries(rollingWords, provisional.length === 0 ? fallbackEn : "");
      }}

      if (committed.length === 0 && provisional.length === 0) {{
        enTrack.replaceChildren();
        enTrack.style.transition = "none";
        enTrack.style.transform = "translateY(0px)";
        enBox.classList.add("empty");
        seenCommittedIds.clear();
        prevProvisionalCount = 0;
        lastUtteranceKey = null;
        lastEnStyle = style;
        return false;
      }}

      enBox.classList.remove("empty");
      const styleChanged = lastEnStyle !== null && lastEnStyle !== style;
      const utteranceReset = style === "utterance" && lastUtteranceKey !== null && lastUtteranceKey !== uttKey;
      if (styleChanged || utteranceReset) {{
        seenCommittedIds.clear();
        prevProvisionalCount = 0;
      }}
      lastEnStyle = style;
      lastUtteranceKey = uttKey;

      // Snapshot first visible committed word for smooth FLIP line-rolling without top-trim jumps.
      let anchorId = null;
      let anchorVisualTop = 0;
      if (!styleChanged && !utteranceReset) {{
        const committedIdSet = new Set(committed.map((w) => String(w.id)));
        const boxTop = enBox.getBoundingClientRect().top;
        for (const child of enTrack.children) {{
          const wid = child.dataset.wid;
          if (wid && committedIdSet.has(wid)) {{
            const rect = child.getBoundingClientRect();
            if (rect.bottom > boxTop + 2) {{
              anchorId = wid;
              anchorVisualTop = rect.top - boxTop;
              break;
            }}
          }}
        }}
      }}

      const existingByWid = new Map();
      for (const child of enTrack.children) {{
        if (child.dataset.wid) {{
          existingByWid.set(child.dataset.wid, child);
        }}
      }}

      const nextNodes = [];
      const nextSeenIds = new Set();
      let anchorEl = null;

      for (const item of committed) {{
        const wid = String(item.id);
        nextSeenIds.add(wid);
        const isNew = !seenCommittedIds.has(wid);
        let span = existingByWid.get(wid);
        if (!span) {{
          span = document.createElement("span");
          span.dataset.wid = wid;
        }}
        span.textContent = item.text || "";

        if (isNew) {{
          if (style === "word-reveal") {{
            span.className = "en-word en-committed en-word-enter en-word-active";
            const targetSpan = span;
            setTimeout(() => targetSpan.classList.remove("en-word-active"), 380);
          }} else if (style === "combined") {{
            span.className = "en-word en-committed en-word-soft";
          }} else {{
            span.className = "en-word en-committed";
          }}
        }} else {{
          // Preserving existing element cleanly transitions provisional -> committed.
          span.className = "en-word en-committed";
        }}

        if (anchorId !== null && wid === anchorId) {{
          anchorEl = span;
        }}
        nextNodes.push(span);
      }}

      provisional.forEach((word, idx) => {{
        const span = document.createElement("span");
        span.textContent = word;
        const isFreshTail = idx >= prevProvisionalCount;
        if (isFreshTail && (style === "word-reveal" || style === "combined")) {{
          span.className = "en-word en-provisional en-word-soft";
        }} else {{
          span.className = "en-word en-provisional";
        }}
        nextNodes.push(span);
      }});

      seenCommittedIds = nextSeenIds;
      prevProvisionalCount = provisional.length;

      enTrack.replaceChildren(...nextNodes);

      const lh = parseFloat(getComputedStyle(enTrack).lineHeight) || 38.64;
      if (style === "utterance" && !LINES_OVERRIDE) {{
        enBox.style.maxHeight = Math.ceil(lh * Math.max(maxLines, 3)) + "px";
      }} else {{
        enBox.style.maxHeight = Math.ceil(lh * maxLines) + "px";
      }}

      if (utteranceReset) {{
        enTrack.classList.remove("en-utterance-enter");
        void enTrack.offsetHeight;
        enTrack.classList.add("en-utterance-enter");
      }}

      const overflow = Math.max(0, enTrack.scrollHeight - enBox.clientHeight);
      const targetY = -overflow;
      let startY = targetY;
      if (anchorEl !== null) {{
        startY = anchorVisualTop - anchorEl.offsetTop;
      }}

      if (Math.abs(startY - targetY) > 0.5) {{
        enTrack.style.transition = "none";
        enTrack.style.transform = `translateY(${{startY}}px)`;
        void enTrack.offsetHeight;
        enTrack.style.transition = EN_ROLL_ANIM;
        enTrack.style.transform = `translateY(${{targetY}}px)`;
      }} else {{
        enTrack.style.transition = "none";
        enTrack.style.transform = `translateY(${{targetY}}px)`;
      }}

      return true;
    }}

    function renderPersianSegments(segments, flow) {{
      if (!faBox) return;
      const list = Array.isArray(segments) ? segments : [];
      if (list.length === 0) {{
        faBox.replaceChildren();
        return;
      }}

      // Measure existing segment positions for YouTube-style FLIP upward slide.
      const prevTops = new Map();
      const prevEls = new Map();
      for (const child of faBox.children) {{
        const id = child.dataset.segId;
        if (id) {{
          prevTops.set(id, child.getBoundingClientRect().top);
          prevEls.set(id, child);
        }}
      }}

      const nextChildren = [];
      const newEls = [];
      const lastIdx = list.length - 1;

      list.forEach((seg, idx) => {{
        const key = String(seg.id);
        let el = prevEls.get(key);
        if (!el) {{
          el = document.createElement("div");
          el.dataset.segId = key;
          newEls.push(el);
        }}
        el.textContent = seg.text || "";
        el.className = (flow === "stream" && idx < lastIdx) ? "fa-seg old" : "fa-seg";
        nextChildren.push(el);
      }});

      faBox.replaceChildren(...nextChildren);

      // Animate existing segments sliding smoothly upward to their new positions.
      for (const el of nextChildren) {{
        const key = el.dataset.segId;
        if (prevTops.has(key)) {{
          const oldTop = prevTops.get(key);
          const newTop = el.getBoundingClientRect().top;
          const dy = oldTop - newTop;
          if (Math.abs(dy) > 0.5) {{
            el.style.transition = "none";
            el.style.transform = `translateY(${{dy}}px)`;
            void el.offsetHeight;
            el.style.transition = ANIM;
            el.style.transform = "translateY(0)";
          }}
        }}
      }}

      // Animate newly arrived segment gliding up from the bottom.
      for (const el of newEls) {{
        el.style.transition = "none";
        el.style.opacity = "0";
        el.style.transform = flow === "sentence" ? "translateY(10px)" : "translateY(22px)";
        void el.offsetHeight;
        el.style.transition = ANIM;
        el.style.opacity = "1";
        el.style.transform = "translateY(0)";
      }}
    }}

    function render(state) {{
      if (!state) return;
      const hasEn = renderEnglishWords(state);
      const fa = state.persian || "";
      const flow = state.translate_flow || "stream";
      let segments = Array.isArray(state.persian_segments) ? state.persian_segments : null;
      if (!segments) {{
        segments = fa ? [{{ id: state.revision || 1, text: fa }}] : [];
      }}

      renderPersianSegments(segments, flow);

      let hasText = false;
      if (MODE === "en") hasText = hasEn;
      else if (MODE === "fa") hasText = segments.length > 0;
      else hasText = (hasEn || segments.length > 0);

      if (hasText) card.classList.add("visible");
      else card.classList.remove("visible");
    }}

    function syncState() {{
      fetch("/state", {{ cache: "no-store" }})
        .then((r) => r.json())
        .then(render)
        .catch(() => {{}});
    }}

    function connect() {{
      if (reconnectTimer) {{
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }}
      if (activeEs) {{
        try {{ activeEs.close(); }} catch (_err) {{}}
        activeEs = null;
      }}
      const es = new EventSource("/events");
      activeEs = es;
      lastHeartbeatAt = Date.now();
      es.onopen = () => {{
        lastHeartbeatAt = Date.now();
        syncState();
      }};
      es.addEventListener("ping", () => {{
        lastHeartbeatAt = Date.now();
      }});
      es.onmessage = (ev) => {{
        lastHeartbeatAt = Date.now();
        try {{
          render(JSON.parse(ev.data));
        }} catch (_err) {{}}
      }};
      es.onerror = () => {{
        if (activeEs === es) {{
          es.close();
          activeEs = null;
          if (!reconnectTimer) {{
            reconnectTimer = setTimeout(connect, 1000);
          }}
        }}
      }};
    }}

    // Recover automatically if OBS unhides the Browser Source or an SSE TCP socket stalls.
    document.addEventListener("visibilitychange", () => {{
      if (!document.hidden) {{
        syncState();
        if (!activeEs || activeEs.readyState === EventSource.CLOSED) {{
          connect();
        }}
      }}
    }});

    setInterval(() => {{
      const stale = Date.now() - lastHeartbeatAt > 28000;
      if (!activeEs || activeEs.readyState === EventSource.CLOSED || stale) {{
        connect();
      }}
    }}, 5000);

    syncState();
    connect();
  </script>
</body>
</html>
"""


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BrowserOverlayServer:
    """Serves live caption overlays and SSE updates to OBS Browser Sources."""

    def __init__(self, host: str = DEFAULT_BROWSER_HOST, port: int = DEFAULT_BROWSER_PORT) -> None:
        self.host = host
        self._requested_port = port
        self._port = port

        self._lock = threading.Lock()
        self._english = ""
        self._english_words: tuple[dict[str, Any], ...] = ()
        self._english_provisional: tuple[str, ...] = ()
        self._english_utterance_id: int = 1
        self._english_utterance_words: tuple[dict[str, Any], ...] = ()
        self._english_style: str = DEFAULT_ENGLISH_STYLE
        self._english_max_lines: int = DEFAULT_ENGLISH_MAX_LINES
        self._persian = ""
        self._persian_segments: tuple[dict[str, Any], ...] = ()
        self._translate_flow = "stream"
        self._translate_enabled = False
        self._revision = 0
        self._clients: set[queue.SimpleQueue[str | None]] = set()
        self._stopping = False

        self._server: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self._port}"

    @property
    def is_running(self) -> bool:
        return self._server is not None

    def _snapshot_dict_locked(self) -> dict[str, Any]:
        return {
            "english": self._english,
            "english_words": list(self._english_words),
            "english_provisional": list(self._english_provisional),
            "english_utterance_id": self._english_utterance_id,
            "english_utterance_words": list(self._english_utterance_words),
            "english_style": self._english_style,
            "english_max_lines": self._english_max_lines,
            "persian": self._persian,
            "persian_segments": list(self._persian_segments),
            "translate_flow": self._translate_flow,
            "translate_enabled": self._translate_enabled,
            "revision": self._revision,
        }

    def snapshot_json(self) -> str:
        with self._lock:
            return json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)

    def publish(
        self,
        english: str,
        persian: str,
        *,
        translate_enabled: bool,
        persian_segments: Sequence[dict[str, Any]] | None = None,
        translate_flow: str = "stream",
        english_words: Sequence[tuple[int, str] | dict[str, Any]] | None = None,
        english_provisional: Sequence[str] = (),
        english_utterance_id: int = 1,
        english_utterance_words: Sequence[tuple[int, str] | dict[str, Any]] | None = None,
        english_style: str = DEFAULT_ENGLISH_STYLE,
        english_max_lines: int = DEFAULT_ENGLISH_MAX_LINES,
    ) -> None:
        if persian_segments is None:
            seg_tuple: tuple[dict[str, Any], ...] = (
                ({"id": 1, "text": persian},) if persian else ()
            )
        else:
            seg_tuple = tuple({"id": s["id"], "text": s["text"]} for s in persian_segments)

        def _norm_words(raw: Sequence[tuple[int, str] | dict[str, Any]] | None) -> tuple[dict[str, Any], ...]:
            if raw is None:
                return ()
            out: list[dict[str, Any]] = []
            for item in raw:
                if isinstance(item, dict):
                    out.append({"id": item["id"], "text": item["text"]})
                else:
                    out.append({"id": item[0], "text": item[1]})
            return tuple(out)

        if english_words is None:
            en_words_tuple = (
                tuple({"id": idx + 1, "text": tok} for idx, tok in enumerate(english.split()))
                if english
                else ()
            )
        else:
            en_words_tuple = _norm_words(english_words)

        en_prov_tuple = tuple(str(w) for w in english_provisional if str(w))
        if english_utterance_words is None:
            en_utt_tuple = en_words_tuple
        else:
            en_utt_tuple = _norm_words(english_utterance_words)

        style_norm = english_style if english_style in ENGLISH_OVERLAY_STYLES else DEFAULT_ENGLISH_STYLE
        lines_norm = max(1, int(english_max_lines))

        with self._lock:
            if (
                english == self._english
                and en_words_tuple == self._english_words
                and en_prov_tuple == self._english_provisional
                and english_utterance_id == self._english_utterance_id
                and en_utt_tuple == self._english_utterance_words
                and style_norm == self._english_style
                and lines_norm == self._english_max_lines
                and persian == self._persian
                and seg_tuple == self._persian_segments
                and translate_flow == self._translate_flow
                and translate_enabled == self._translate_enabled
            ):
                return
            self._english = english
            self._english_words = en_words_tuple
            self._english_provisional = en_prov_tuple
            self._english_utterance_id = english_utterance_id
            self._english_utterance_words = en_utt_tuple
            self._english_style = style_norm
            self._english_max_lines = lines_norm
            self._persian = persian
            self._persian_segments = seg_tuple
            self._translate_flow = translate_flow
            self._translate_enabled = translate_enabled
            self._revision += 1
            payload = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
            clients = list(self._clients)
        for q in clients:
            q.put(payload)

    def _register_client(self) -> tuple[queue.SimpleQueue[str | None], str]:
        q: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        with self._lock:
            self._clients.add(q)
            initial = json.dumps(self._snapshot_dict_locked(), ensure_ascii=False)
        return (q, initial)

    def _unregister_client(self, q: queue.SimpleQueue[str | None]) -> None:
        with self._lock:
            self._clients.discard(q)

    def start(self) -> None:
        if self._server is not None:
            return
        overlay = self
        self._stopping = False

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/", "/both"):
                    self._send_bytes(200, "text/html; charset=utf-8", _build_overlay_html("both").encode("utf-8"))
                    return
                if path == "/fa":
                    self._send_bytes(200, "text/html; charset=utf-8", _build_overlay_html("fa").encode("utf-8"))
                    return
                if path == "/en":
                    self._send_bytes(200, "text/html; charset=utf-8", _build_overlay_html("en").encode("utf-8"))
                    return
                if path == "/state":
                    self._send_bytes(200, "application/json; charset=utf-8", overlay.snapshot_json().encode("utf-8"))
                    return
                if path == "/events":
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    client_q, initial = overlay._register_client()
                    try:
                        self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        while not overlay._stopping:
                            try:
                                item = client_q.get(timeout=10.0)
                            except queue.Empty:
                                self.wfile.write(b"event: ping\ndata: {}\n\n")
                                self.wfile.flush()
                                continue
                            if item is None:
                                break
                            self.wfile.write(f"data: {item}\n\n".encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        overlay._unregister_client(client_q)
                    return

                self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

        self._server = _QuietThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="browser-overlay", daemon=True)
        self._thread.start()
        logger.info(
            "OBS Browser Source overlay listening at %s/ (dual), %s/en (English), and %s/fa (Persian RTL)",
            self.base_url,
            self.base_url,
            self.base_url,
        )

    def stop(self) -> None:
        self._stopping = True
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            q.put(None)

        server = self._server
        self._server = None
        thread = self._thread
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        if thread is not None:
            thread.join(timeout=1.5)
