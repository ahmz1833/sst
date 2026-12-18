"""Offline tests for HTTP/SOCKS5 proxy parsing, per-API routing, transports, CLI, and GUI."""

from __future__ import annotations

import base64
import io
import json
import select
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from deepgram.environment import DeepgramClientEnvironment
from websockets.sync.server import serve as ws_serve

from captioner.cli import main
from captioner.config import CaptionerConfig, ConfigError, env_secrets, redact_secrets
from captioner.deepgram_client import SDKDeepgramConnector, build_listen_options
from captioner.gui import build_config_from_fields
from captioner.obs_client import OBSSourceInfo, validate_text_input_settings
from captioner.proxy import (
    parse_proxy_apis,
    parse_proxy_url,
    redact_proxy_url,
    resolve_api_proxies,
)
from captioner.runner import run_preflight
from captioner.translator import OpenRouterTranslator, TranslatorTransientError


def _pump_bidirectional(left: socket.socket, right: socket.socket) -> None:
    try:
        while True:
            readable, _, _ = select.select([left, right], [], [], 5.0)
            if not readable:
                break
            for src in readable:
                dst = right if src is left else left
                data = src.recv(4096)
                if not data:
                    return
                dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (left, right):
            try:
                sock.close()
            except OSError:
                pass


class LocalHTTPProxy:
    """Minimal loopback HTTP forward + CONNECT tunnel proxy for tests."""

    def __init__(self, *, expected_auth: tuple[str, str] | None = None) -> None:
        self.expected_auth = expected_auth
        self.requests: list[tuple[str, str]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def _auth_ok(self, header_val: str | None) -> bool:
        if self.expected_auth is None:
            return True
        if not header_val or not header_val.startswith("Basic "):
            return False
        raw = base64.b64decode(header_val[6:].strip()).decode("utf-8")
        return raw == f"{self.expected_auth[0]}:{self.expected_auth[1]}"

    def __enter__(self) -> LocalHTTPProxy:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:
                del format, args

            def do_CONNECT(self) -> None:
                self.close_connection = True
                if not proxy._auth_ok(self.headers.get("Proxy-Authorization")):
                    self.send_response(407, "Proxy Authentication Required")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                host, port_s = self.path.rsplit(":", 1)
                proxy.requests.append(("CONNECT", self.path))
                upstream = socket.create_connection((host, int(port_s)), timeout=5.0)
                self.send_response(200, "Connection Established")
                self.end_headers()
                _pump_bidirectional(self.connection, upstream)

            def do_POST(self) -> None:
                if not proxy._auth_ok(self.headers.get("Proxy-Authorization")):
                    self.send_response(407, "Proxy Authentication Required")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                proxy.requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                # Forward to local origin parsed from absolute-form request URL (bypass env proxy).
                import urllib.request

                req = urllib.request.Request(
                    self.path,
                    data=body,
                    method="POST",
                    headers={"Content-Type": self.headers.get("Content-Type", "application/json")},
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=5.0) as resp:
                    resp_body = resp.read()
                    self.send_response(resp.status)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)

        class _DaemonHTTPServer(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = _DaemonHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1.5)


class LocalSOCKS5Proxy:
    """Minimal loopback RFC 1928/1929 SOCKS5 proxy server for tests."""

    def __init__(self, *, expected_auth: tuple[str, str] | None = None) -> None:
        self.expected_auth = expected_auth
        self.connections: list[tuple[str, int]] = []
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.port: int = 0

    def __enter__(self) -> LocalSOCKS5Proxy:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _recv_n(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError("EOF")
            buf.extend(chunk)
        return bytes(buf)

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        try:
            ver, nmethods = self._recv_n(client, 2)
            methods = self._recv_n(client, nmethods)
            if ver != 5:
                client.close()
                return
            if self.expected_auth is not None:
                if 0x02 not in methods:
                    client.sendall(b"\x05\xff")
                    client.close()
                    return
                client.sendall(b"\x05\x02")
                auth_ver = self._recv_n(client, 1)[0]
                ulen = self._recv_n(client, 1)[0]
                user = self._recv_n(client, ulen).decode("utf-8")
                plen = self._recv_n(client, 1)[0]
                pwd = self._recv_n(client, plen).decode("utf-8")
                if auth_ver != 1 or (user, pwd) != self.expected_auth:
                    client.sendall(b"\x01\x01")
                    client.close()
                    return
                client.sendall(b"\x01\x00")
            else:
                client.sendall(b"\x05\x00")

            _ver, cmd, _rsv, atyp = self._recv_n(client, 4)
            if cmd != 0x01:
                client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                client.close()
                return
            if atyp == 0x01:
                host = socket.inet_ntoa(self._recv_n(client, 4))
            elif atyp == 0x03:
                dlen = self._recv_n(client, 1)[0]
                host = self._recv_n(client, dlen).decode("ascii")
            elif atyp == 0x04:
                host = socket.inet_ntop(socket.AF_INET6, self._recv_n(client, 16))
            else:
                client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                client.close()
                return
            port = struct.unpack("!H", self._recv_n(client, 2))[0]

            self.connections.append((host, port))
            upstream = socket.create_connection((host, port), timeout=5.0)
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            _pump_bidirectional(client, upstream)
        except Exception:
            try:
                client.close()
            except OSError:
                pass

    def __exit__(self, *exc_info) -> None:
        self._stop.set()
        if self._sock is not None:
            self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=1.5)


def test_parse_proxy_url_validation_and_redaction(monkeypatch) -> None:
    p_http = parse_proxy_url("http://127.0.0.1:7890")
    assert p_http.scheme == "http"
    assert p_http.host == "127.0.0.1"
    assert p_http.port == 7890
    assert p_http.is_http and not p_http.is_socks5
    assert p_http.url == "http://127.0.0.1:7890"

    p_socks = parse_proxy_url("socks5://alice:s3cr3t%21@127.0.0.1:1080")
    assert p_socks.scheme == "socks5"
    assert p_socks.is_socks5 and not p_socks.is_http
    assert p_socks.username == "alice"
    assert p_socks.password == "s3cr3t!"
    assert "s3cr3t" not in p_socks.redacted_url
    assert p_socks.redacted_url == "socks5://alice:[REDACTED]@127.0.0.1:1080"

    p_socks5h = parse_proxy_url("socks5h://[::1]")
    assert p_socks5h.port == 1080
    assert p_socks5h.url == "socks5h://[::1]:1080"

    for bad in ("", "ftp://127.0.0.1:21", "127.0.0.1:8080", "http://:8080", "http://host:99999", "http://host/path"):
        with pytest.raises(ConfigError):
            parse_proxy_url(bad)

    scrubbed = redact_secrets("failed via socks5://alice:supersecret@127.0.0.1:1080")
    assert "supersecret" not in scrubbed
    assert "[REDACTED]" in scrubbed
    assert "supersecret" not in redact_proxy_url("http://bob:supersecret@proxy.local:8080")

    monkeypatch.setenv("PROXY_URL", "socks5://u:pw_from_env@127.0.0.1:1080")
    assert "pw_from_env" in env_secrets()


def test_parse_proxy_apis_and_selective_resolution() -> None:
    assert parse_proxy_apis(None) == ("deepgram", "openrouter")
    assert parse_proxy_apis("all") == ("deepgram", "openrouter")
    assert parse_proxy_apis("none") == ()
    assert parse_proxy_apis("openrouter,deepgram,openrouter") == ("openrouter", "deepgram")
    assert parse_proxy_apis("deepgram") == ("deepgram",)

    with pytest.raises(ConfigError):
        parse_proxy_apis("unknown_api")
    with pytest.raises(ConfigError):
        parse_proxy_apis("none,deepgram")

    # Shared proxy routed to Deepgram only -> OpenRouter stays direct.
    only_dg = resolve_api_proxies(proxy="socks5://127.0.0.1:1080", proxy_apis="deepgram")
    assert only_dg["deepgram"] is not None
    assert only_dg["deepgram"].url == "socks5://127.0.0.1:1080"
    assert only_dg["openrouter"] is None

    # Shared proxy overridden per API.
    mixed = resolve_api_proxies(
        proxy="http://127.0.0.1:7890",
        proxy_apis="openrouter",
        deepgram_proxy="socks5://127.0.0.1:1080",
    )
    assert mixed["deepgram"] is not None and mixed["deepgram"].scheme == "socks5"
    assert mixed["openrouter"] is not None and mixed["openrouter"].scheme == "http"


def test_openrouter_translator_routes_through_http_and_socks5_and_ignores_env(monkeypatch) -> None:
    seen_payloads: list[dict] = []

    class OriginHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            seen_payloads.append(json.loads(self.rfile.read(length).decode("utf-8")))
            resp = json.dumps({"choices": [{"message": {"content": "سلام دنیا"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    origin = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
    origin_thread.start()
    origin_url = f"http://127.0.0.1:{origin.server_address[1]}/v1/chat/completions"

    try:
        # 1. Direct (proxy=None) must bypass HTTP_PROXY env var.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        tr_direct = OpenRouterTranslator("sk-or-test", endpoint_url=origin_url, proxy=None)
        try:
            assert tr_direct.translate("Hello") == "سلام دنیا"
        finally:
            tr_direct.close()

        # 2. HTTP proxy.
        with LocalHTTPProxy() as http_proxy:
            tr_http = OpenRouterTranslator(
                "sk-or-test",
                endpoint_url=origin_url,
                proxy=f"http://127.0.0.1:{http_proxy.port}",
            )
            try:
                assert tr_http.translate("Hello via HTTP proxy") == "سلام دنیا"
            finally:
                tr_http.close()
            assert len(http_proxy.requests) == 1

        # 3. SOCKS5 proxy without auth.
        with LocalSOCKS5Proxy() as socks_proxy:
            tr_socks = OpenRouterTranslator(
                "sk-or-test",
                endpoint_url=origin_url,
                proxy=f"socks5://127.0.0.1:{socks_proxy.port}",
            )
            try:
                assert tr_socks.translate("Hello via SOCKS5") == "سلام دنیا"
            finally:
                tr_socks.close()
            assert ("127.0.0.1", origin.server_address[1]) in socks_proxy.connections

        # 4. SOCKS5 proxy with username/password auth + wrong password error handling.
        with LocalSOCKS5Proxy(expected_auth=("u1", "p1")) as auth_socks:
            tr_auth = OpenRouterTranslator(
                "sk-or-test",
                endpoint_url=origin_url,
                proxy=f"socks5://u1:p1@127.0.0.1:{auth_socks.port}",
            )
            try:
                assert tr_auth.translate("Hello via auth SOCKS5") == "سلام دنیا"
            finally:
                tr_auth.close()

            tr_bad = OpenRouterTranslator(
                "sk-or-test",
                endpoint_url=origin_url,
                proxy=f"socks5://u1:wrong_pw@127.0.0.1:{auth_socks.port}",
            )
            try:
                with pytest.raises(TranslatorTransientError) as exc_info:
                    tr_bad.translate("Should fail")
                assert "wrong_pw" not in str(exc_info.value)
            finally:
                tr_bad.close()
    finally:
        origin.shutdown()
        origin.server_close()
        origin_thread.join(timeout=1.5)


def test_deepgram_connector_routes_through_http_and_socks5_and_ignores_env(monkeypatch) -> None:
    received_headers: list[str] = []

    def ws_handler(ws) -> None:
        received_headers.append(ws.request.headers.get("Authorization", ""))
        ws.send(json.dumps({"type": "UtteranceEnd", "channel": [0], "last_word_end": 0.5}))
        ws.close()

    with ws_serve(ws_handler, "127.0.0.1", 0) as server:
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            ws_port = int(server.socket.getsockname()[1])
            env = DeepgramClientEnvironment(
                base=f"http://127.0.0.1:{ws_port}",
                production=f"ws://127.0.0.1:{ws_port}",
                agent=f"ws://127.0.0.1:{ws_port}",
                agent_rest=f"http://127.0.0.1:{ws_port}",
            )
            opts = build_listen_options(sample_rate=16000)

            # 1. Direct (proxy=None) bypasses bogus HTTP_PROXY env var.
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
            direct_conn = SDKDeepgramConnector("dg_test_key", proxy=None, environment=env)
            try:
                with direct_conn.connect(**opts) as sock:
                    msg = sock.recv()
                    assert getattr(msg, "type", None) == "UtteranceEnd"
            finally:
                direct_conn.close()

            # 2. HTTP CONNECT proxy.
            with LocalHTTPProxy() as http_proxy:
                http_conn = SDKDeepgramConnector(
                    "dg_test_key",
                    proxy=f"http://127.0.0.1:{http_proxy.port}",
                    environment=env,
                )
                try:
                    with http_conn.connect(**opts) as sock:
                        msg = sock.recv()
                        assert getattr(msg, "type", None) == "UtteranceEnd"
                finally:
                    http_conn.close()
                assert ("CONNECT", f"127.0.0.1:{ws_port}") in http_proxy.requests

            # 3. SOCKS5 proxy with auth.
            with LocalSOCKS5Proxy(expected_auth=("dguser", "dgpass")) as socks_proxy:
                socks_conn = SDKDeepgramConnector(
                    "dg_test_key",
                    proxy=f"socks5://dguser:dgpass@127.0.0.1:{socks_proxy.port}",
                    environment=env,
                )
                try:
                    with socks_conn.connect(**opts) as sock:
                        msg = sock.recv()
                        assert getattr(msg, "type", None) == "UtteranceEnd"
                finally:
                    socks_conn.close()
                assert ("127.0.0.1", ws_port) in socks_proxy.connections
        finally:
            server.shutdown()
            srv_thread.join(timeout=1.5)

    assert all(h == "Token dg_test_key" for h in received_headers)


def test_cli_check_and_gui_config_with_selective_proxies(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OBS_LEGACY_SUPPORT", raising=False)
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)

    class FakeSD:
        def query_devices(self):
            return [{"index": 0, "name": "Webinar Mic", "max_input_channels": 1, "default_samplerate": 48000.0, "hostapi": 0}]

        def query_hostapis(self):
            return [{"name": "ALSA"}]

        def check_input_settings(self, **kwargs):
            del kwargs

    class FakeOBS:
        def connect(self) -> None:
            pass

        def validate_source(self, source_name: str) -> OBSSourceInfo:
            return validate_text_input_settings(source_name, "text_ft2_source_v2", {"read_from_file": False})

        def close(self) -> None:
            pass

    out = io.StringIO()
    err = io.StringIO()
    rc = main(
        [
            "check",
            "--device",
            "0",
            "--no-meter",
            "--proxy",
            "socks5://alice:topsecret_pw@127.0.0.1:1080",
            "--proxy-apis",
            "deepgram",
        ],
        sd_module=FakeSD(),
        stdout=out,
        stderr=err,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc == 0
    text = out.getvalue()
    assert "API proxy routing (Deepgram=socks5://alice:[REDACTED]@127.0.0.1:1080, OpenRouter=direct)" in text
    assert "topsecret_pw" not in text

    # Bad proxy fails preflight before opening OBS (even with OBS_LEGACY_SUPPORT=true).
    monkeypatch.setenv("OBS_LEGACY_SUPPORT", "true")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "obs_secret")
    obs_called = {"count": 0}

    def fail_obs(h, p, pwd):
        obs_called["count"] += 1
        return FakeOBS()

    err_bad = io.StringIO()
    rc_bad = main(
        ["check", "--device", "0", "--no-meter", "--proxy", "ftp://127.0.0.1:21"],
        sd_module=FakeSD(),
        obs_transport_factory=fail_obs,
        stderr=err_bad,
        dotenv_path=None,
        api_key_file=None,
    )
    assert rc_bad == 1
    assert obs_called["count"] == 0
    assert "Unsupported proxy URL" in err_bad.getvalue()

    # GUI helper builds selective proxy config cleanly.
    cfg = build_config_from_fields(
        device_choice="[0] Webinar Mic (1ch, 48000 Hz)",
        obs_host="127.0.0.1",
        obs_port_raw="4455",
        obs_source="Live Captions",
        line_width_raw="42",
        hold_seconds_raw="3.0",
        keyterms_path="",
        final_only=False,
        translate=True,
        translate_model="google/gemini-2.5-flash-lite",
        translate_mode="auto",
        translate_obs_source="Live Captions FA",
        translate_line_width_raw="42",
        proxy_raw="http://127.0.0.1:7890",
        proxy_deepgram=False,
        proxy_openrouter=True,
        proxy_custom=False,
    )
    assert cfg.proxy == "http://127.0.0.1:7890"
    assert cfg.proxy_apis == ("openrouter",)
    resolved = resolve_api_proxies(
        proxy=cfg.proxy,
        proxy_apis=cfg.proxy_apis,
        deepgram_proxy=cfg.deepgram_proxy,
        openrouter_proxy=cfg.openrouter_proxy,
    )
    assert resolved["deepgram"] is None
    assert resolved["openrouter"] is not None and resolved["openrouter"].url == "http://127.0.0.1:7890"

    # Also test run_preflight resolves per-API overrides (without requiring OBS by default).
    dotenv = tmp_path / ".env"
    dotenv.write_text("DEEPGRAM_PROXY=socks5://127.0.0.1:1080\nOPENROUTER_PROXY=http://127.0.0.1:7890\n", encoding="utf-8")
    preflight = run_preflight(
        CaptionerConfig(
            device="0",
            deepgram_proxy="socks5://127.0.0.1:1080",
            openrouter_proxy="http://127.0.0.1:7890",
        ),
        require_deepgram=False,
        sd_module=FakeSD(),
        obs_transport_factory=fail_obs,
    )
    assert preflight.obs_transport is None
    assert obs_called["count"] == 0
    assert preflight.deepgram_proxy is not None and preflight.deepgram_proxy.scheme == "socks5"
    assert preflight.openrouter_proxy is not None and preflight.openrouter_proxy.scheme == "http"
