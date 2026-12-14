"""HTTP/HTTPS/SOCKS5 proxy parsing, per-API routing, and socket/HTTP transports."""

from __future__ import annotations

import ipaddress
import socket
import struct
import typing
import urllib.parse
from dataclasses import dataclass
from typing import Iterable

import httpcore
import httpx
from httpcore._backends.base import SOCKET_OPTION, NetworkBackend, NetworkStream
from httpcore._backends.sync import SyncStream
from httpx._config import DEFAULT_LIMITS, Limits, create_ssl_context
from httpx._transports.default import ResponseStream, map_httpcore_exceptions

from captioner.config import ConfigError


PROXY_API_NAMES: tuple[str, ...] = ("deepgram", "openrouter")
SUPPORTED_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})
_DEFAULT_PORTS: dict[str, int] = {
    "http": 80,
    "https": 443,
    "socks5": 1080,
    "socks5h": 1080,
}
_SOCKS5_REPLY_ERRORS: dict[int, str] = {
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by ruleset",
    0x03: "network unreachable",
    0x04: "host unreachable",
    0x05: "connection refused",
    0x06: "TTL expired",
    0x07: "command not supported",
    0x08: "address type not supported",
}


class ProxyConnectionError(OSError):
    """Raised when connecting or authenticating through a proxy fails."""


@dataclass(frozen=True)
class ParsedProxy:
    """Validated HTTP, HTTPS, or SOCKS5 proxy configuration."""

    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def is_socks5(self) -> bool:
        return self.scheme in ("socks5", "socks5h")

    @property
    def is_http(self) -> bool:
        return self.scheme in ("http", "https")

    @property
    def url(self) -> str:
        """Canonical proxy URL including credentials if configured."""
        auth = ""
        if self.username is not None:
            user_q = urllib.parse.quote(self.username, safe="")
            pass_q = urllib.parse.quote(self.password or "", safe="")
            auth = f"{user_q}:{pass_q}@"
        host_part = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{auth}{host_part}:{self.port}"

    @property
    def redacted_url(self) -> str:
        """Safe-to-log proxy URL with credentials masked."""
        auth = ""
        if self.username is not None:
            user_q = urllib.parse.quote(self.username, safe="")
            auth = f"{user_q}:[REDACTED]@"
        host_part = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{auth}{host_part}:{self.port}"


def redact_proxy_url(raw: str | None) -> str:
    """Mask user/password credentials in a raw proxy URL string for safe logging."""
    if not raw:
        return ""
    text = raw.strip()
    if "://" not in text or "@" not in text:
        return text
    scheme, rest = text.split("://", 1)
    authority, sep, tail = rest.partition("/")
    if "@" not in authority:
        return text
    creds, host_port = authority.rsplit("@", 1)
    if ":" in creds:
        user, _ = creds.split(":", 1)
        masked_auth = f"{user}:[REDACTED]"
    else:
        masked_auth = "[REDACTED]"
    return f"{scheme}://{masked_auth}@{host_port}{sep}{tail}"


def normalize_proxy_url(raw: str | None) -> str | None:
    """Normalize an optional proxy string, returning None for empty/'none'/'direct'."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("none", "direct", "off"):
        return None
    return parse_proxy_url(cleaned).url


def parse_proxy_url(raw: str) -> ParsedProxy:
    """Parse and validate an HTTP, HTTPS, or SOCKS5 proxy URL."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ConfigError("Proxy URL cannot be empty.")

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise ConfigError(f"Invalid proxy URL '{redact_proxy_url(cleaned)}': {exc}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in SUPPORTED_PROXY_SCHEMES:
        raise ConfigError(
            f"Unsupported proxy URL '{redact_proxy_url(cleaned)}'; "
            "expected http://, https://, socks5://, or socks5h://."
        )

    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigError(
            f"Proxy URL '{redact_proxy_url(cleaned)}' must not include a path, query, or fragment."
        )

    raw_host = parsed.hostname
    if not raw_host:
        raise ConfigError(f"Proxy URL '{redact_proxy_url(cleaned)}' is missing a host.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Invalid port in proxy URL '{redact_proxy_url(cleaned)}': {exc}") from exc

    if port is None:
        port = _DEFAULT_PORTS[scheme]
    if not (1 <= port <= 65535):
        raise ConfigError(f"Proxy port must be between 1 and 65535 (got {port}).")

    try:
        host = raw_host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ConfigError(f"Invalid proxy host '{raw_host}': {exc}") from exc

    username = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
    password = urllib.parse.unquote(parsed.password) if parsed.password is not None else None
    if password is not None and username is None:
        raise ConfigError(f"Proxy URL '{redact_proxy_url(cleaned)}' specifies a password without a username.")

    if scheme in ("socks5", "socks5h") and username is not None:
        if len(username.encode("utf-8")) > 255 or len((password or "").encode("utf-8")) > 255:
            raise ConfigError("SOCKS5 proxy username and password must each be at most 255 bytes.")

    return ParsedProxy(
        scheme=scheme,
        host=host,
        port=port,
        username=username,
        password=password,
    )


def extract_proxy_secrets(urls: Iterable[str | None]) -> list[str]:
    """Extract non-empty proxy passwords and raw credential strings for log redaction."""
    secrets: list[str] = []
    for raw in urls:
        if not raw:
            continue
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() in ("none", "direct", "off"):
            continue
        try:
            parsed = urllib.parse.urlsplit(cleaned)
        except ValueError:
            continue
        for val in (parsed.password, urllib.parse.unquote(parsed.password) if parsed.password else None):
            if val and val not in secrets:
                secrets.append(val)
    return secrets


def parse_proxy_apis(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Parse API selection ('deepgram,openrouter', 'all', 'none') into a canonical tuple."""
    if raw is None:
        return PROXY_API_NAMES

    if isinstance(raw, str):
        tokens = [part.strip().lower() for part in raw.split(",") if part.strip()]
        if not tokens:
            return ()
    else:
        tokens = [str(part).strip().lower() for part in raw if str(part).strip()]
        if not tokens:
            return ()

    if len(tokens) == 1 and tokens[0] in ("none", "off", "direct"):
        return ()

    selected: list[str] = []
    for tok in tokens:
        if tok == "all":
            for name in PROXY_API_NAMES:
                if name not in selected:
                    selected.append(name)
            continue
        if tok in ("none", "off", "direct"):
            raise ConfigError("Cannot combine 'none' with specific API names in proxy API selection.")
        if tok not in PROXY_API_NAMES:
            raise ConfigError(
                f"Unknown API '{tok}' in proxy API selection; expected 'deepgram', 'openrouter', 'all', or 'none'."
            )
        if tok not in selected:
            selected.append(tok)
    return tuple(selected)


def resolve_api_proxies(
    *,
    proxy: str | None = None,
    proxy_apis: str | Iterable[str] | None = PROXY_API_NAMES,
    deepgram_proxy: str | None = None,
    openrouter_proxy: str | None = None,
) -> dict[str, ParsedProxy | None]:
    """Validate and resolve the effective proxy configuration for each API."""
    shared_str = normalize_proxy_url(proxy)
    shared = parse_proxy_url(shared_str) if shared_str is not None else None
    selected = set(parse_proxy_apis(proxy_apis))

    dg_str = normalize_proxy_url(deepgram_proxy)
    or_str = normalize_proxy_url(openrouter_proxy)

    dg_proxy = parse_proxy_url(dg_str) if dg_str is not None else (shared if "deepgram" in selected else None)
    or_proxy = parse_proxy_url(or_str) if or_str is not None else (shared if "openrouter" in selected else None)

    return {
        "deepgram": dg_proxy,
        "openrouter": or_proxy,
    }


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    """Read exactly `count` bytes from `sock` or raise ProxyConnectionError on EOF."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ProxyConnectionError("Unexpected EOF from SOCKS5 proxy.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def open_socks5_socket(
    proxy: ParsedProxy | str,
    dest_host: str,
    dest_port: int,
    *,
    timeout: float | None = 10.0,
    local_address: str | None = None,
) -> socket.socket:
    """Open a TCP tunnel to `dest_host:dest_port` through a SOCKS5 proxy (RFC 1928/1929)."""
    parsed = parse_proxy_url(proxy) if isinstance(proxy, str) else proxy
    if not parsed.is_socks5:
        raise ConfigError(f"Expected a socks5:// or socks5h:// proxy (got {parsed.scheme}://).")

    source_addr = None if local_address is None else (local_address, 0)
    sock = socket.create_connection(
        (parsed.host, parsed.port),
        timeout=timeout,
        source_address=source_addr,
    )
    try:
        sock.settimeout(timeout)

        # 1. Method negotiation (RFC 1928 §3)
        if parsed.username is not None:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")

        ver, method = _recv_exact(sock, 2)
        if ver != 0x05:
            raise ProxyConnectionError(f"Invalid SOCKS5 greeting version from proxy: {ver}.")
        if method == 0xFF:
            raise ProxyConnectionError("SOCKS5 proxy rejected all offered authentication methods.")

        # 2. Username/password sub-negotiation if selected (RFC 1929)
        if method == 0x02:
            if parsed.username is None:
                raise ProxyConnectionError("SOCKS5 proxy requires username/password authentication.")
            user_bytes = parsed.username.encode("utf-8")
            pass_bytes = (parsed.password or "").encode("utf-8")
            if len(user_bytes) > 255 or len(pass_bytes) > 255:
                raise ProxyConnectionError("SOCKS5 username/password exceeds 255-byte protocol limit.")
            sock.sendall(bytes((0x01, len(user_bytes))) + user_bytes + bytes((len(pass_bytes),)) + pass_bytes)
            auth_ver, status = _recv_exact(sock, 2)
            if auth_ver != 0x01 or status != 0x00:
                raise ProxyConnectionError("SOCKS5 proxy username/password authentication failed.")
        elif method != 0x00:
            raise ProxyConnectionError(f"SOCKS5 proxy selected unsupported auth method {method:#x}.")

        # 3. CONNECT request (RFC 1928 §4)
        try:
            ip_obj = ipaddress.ip_address(dest_host)
        except ValueError:
            ip_obj = None

        if ip_obj is not None:
            atyp = 0x01 if ip_obj.version == 4 else 0x04
            addr_payload = ip_obj.packed
        else:
            host_bytes = dest_host.encode("idna")
            if not host_bytes or len(host_bytes) > 255:
                raise ProxyConnectionError(f"Invalid destination hostname for SOCKS5: {dest_host!r}")
            atyp = 0x03
            addr_payload = bytes((len(host_bytes),)) + host_bytes

        req_packet = bytes((0x05, 0x01, 0x00, atyp)) + addr_payload + struct.pack("!H", dest_port)
        sock.sendall(req_packet)

        # 4. CONNECT reply (RFC 1928 §6)
        rep_ver, rep_code, _rsv, rep_atyp = _recv_exact(sock, 4)
        if rep_ver != 0x05:
            raise ProxyConnectionError(f"Invalid SOCKS5 reply version: {rep_ver}.")

        if rep_atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif rep_atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        elif rep_atyp == 0x03:
            domain_len = _recv_exact(sock, 1)[0]
            _recv_exact(sock, domain_len + 2)
        else:
            raise ProxyConnectionError(f"SOCKS5 proxy returned unknown address type {rep_atyp:#x}.")

        if rep_code != 0x00:
            reason = _SOCKS5_REPLY_ERRORS.get(rep_code, "unknown error")
            raise ProxyConnectionError(f"SOCKS5 CONNECT failed: {reason} (code={rep_code:#x}).")

        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class Socks5NetworkBackend(NetworkBackend):
    """httpcore NetworkBackend that tunnels TCP connections through a SOCKS5 proxy."""

    def __init__(self, proxy: ParsedProxy) -> None:
        self._proxy = proxy

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> NetworkStream:
        exc_map: httpcore._exceptions.ExceptionMapping = {
            socket.timeout: httpcore.ConnectTimeout,
            OSError: httpcore.ConnectError,
        }
        with httpcore._exceptions.map_exceptions(exc_map):
            sock = open_socks5_socket(
                self._proxy,
                host,
                port,
                timeout=timeout,
                local_address=local_address,
            )
            try:
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                sock.close()
                raise
        return SyncStream(sock)


class Socks5HttpxTransport(httpx.BaseTransport):
    """httpx transport that routes requests through a SOCKS5 proxy without external deps."""

    def __init__(
        self,
        proxy: ParsedProxy,
        *,
        verify: bool = True,
        limits: Limits = DEFAULT_LIMITS,
    ) -> None:
        ssl_context = create_ssl_context(verify=verify, trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=Socks5NetworkBackend(proxy),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with map_httpcore_exceptions():
            resp = self._pool.handle_request(req)
        assert isinstance(resp.stream, typing.Iterable)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=ResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    def close(self) -> None:
        self._pool.close()


def build_httpx_client(
    proxy: ParsedProxy | str | None = None,
    *,
    timeout_seconds: float = 10.0,
) -> httpx.Client:
    """Create an httpx.Client configured for direct, HTTP/HTTPS proxy, or SOCKS5 proxy access."""
    parsed = parse_proxy_url(proxy) if isinstance(proxy, str) else proxy
    if parsed is None:
        return httpx.Client(timeout=timeout_seconds, trust_env=False)
    if parsed.is_http:
        return httpx.Client(timeout=timeout_seconds, proxy=parsed.url, trust_env=False)
    return httpx.Client(
        timeout=timeout_seconds,
        transport=Socks5HttpxTransport(parsed),
        trust_env=False,
    )
