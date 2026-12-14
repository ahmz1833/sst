"""Configuration loading, keyterms parsing, and credential-safe logging."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_OBS_HOST = "127.0.0.1"
DEFAULT_OBS_PORT = 4455
DEFAULT_OBS_SOURCE = "Live Captions"
DEFAULT_TRANSLATE_OBS_SOURCE = "Live Captions FA"
DEFAULT_TRANSLATE_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_TRANSLATE_MODE = "auto"
DEFAULT_TRANSLATE_LINE_WIDTH = 52
DEFAULT_TRANSLATE_MAX_LINES = 3
DEFAULT_TRANSLATE_FLOW = "stream"
DEFAULT_OBS_FA_SHAPE = "auto"
DEFAULT_BROWSER_HOST = "127.0.0.1"
DEFAULT_BROWSER_PORT = 8765
DEFAULT_BROWSER_EN_STYLE = "combined"
DEFAULT_BROWSER_EN_LINES = 2
DEFAULT_LINE_WIDTH = 42
DEFAULT_MAX_LINES = 2
DEFAULT_HOLD_SECONDS = 3.0
DEFAULT_INACTIVITY_SECONDS = 4.0
DEFAULT_COALESCE_MS = 250
DEFAULT_BLOCK_MS = 30
DEFAULT_MAX_BACKLOG_MS = 500
DEFAULT_ENDPOINTING_MS = 300
DEFAULT_MODEL = "nova-3"
DEFAULT_LANGUAGE = "en"
DEFAULT_PROXY_APIS: tuple[str, ...] = ("deepgram", "openrouter")


class ConfigError(Exception):
    """Raised when required configuration or credentials are missing or invalid."""


@dataclass(frozen=True)
class CaptionerConfig:
    """Validated runtime configuration for the captioner CLI."""

    device: str | int
    obs_host: str = DEFAULT_OBS_HOST
    obs_port: int = DEFAULT_OBS_PORT
    obs_source: str = DEFAULT_OBS_SOURCE
    line_width: int = DEFAULT_LINE_WIDTH
    max_lines: int = DEFAULT_MAX_LINES
    hold_seconds: float = DEFAULT_HOLD_SECONDS
    inactivity_seconds: float = DEFAULT_INACTIVITY_SECONDS
    coalesce_ms: int = DEFAULT_COALESCE_MS
    block_ms: int = DEFAULT_BLOCK_MS
    max_backlog_ms: int = DEFAULT_MAX_BACKLOG_MS
    endpointing_ms: int = DEFAULT_ENDPOINTING_MS
    model: str = DEFAULT_MODEL
    language: str = DEFAULT_LANGUAGE
    sample_rate: int | None = None
    keyterms: tuple[str, ...] = ()
    final_only: bool = False
    translate: bool = False
    translate_model: str = DEFAULT_TRANSLATE_MODEL
    translate_obs_source: str = DEFAULT_TRANSLATE_OBS_SOURCE
    translate_mode: str = DEFAULT_TRANSLATE_MODE
    translate_line_width: int = DEFAULT_TRANSLATE_LINE_WIDTH
    translate_max_lines: int = DEFAULT_TRANSLATE_MAX_LINES
    translate_hold_seconds: float | None = None
    translate_flow: str = DEFAULT_TRANSLATE_FLOW
    obs_fa_shape: str = DEFAULT_OBS_FA_SHAPE
    browser_port: int | None = DEFAULT_BROWSER_PORT
    browser_en_style: str = DEFAULT_BROWSER_EN_STYLE
    browser_en_lines: int = DEFAULT_BROWSER_EN_LINES
    proxy: str | None = None
    proxy_apis: tuple[str, ...] = DEFAULT_PROXY_APIS
    deepgram_proxy: str | None = None
    openrouter_proxy: str | None = None


_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*(?:token|bearer)?\s*|token\s+|bearer\s+)([^\s'\",;\]}]+)"
)
_PASSWORD_KV_RE = re.compile(
    r"(?i)(password\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,\]}]+)"
)
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s]+)(@)")


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub known secret values and common auth/password patterns from text."""
    if not text:
        return text
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _PASSWORD_KV_RE.sub(r"\1'[REDACTED]'", result)
    result = _URL_CREDS_RE.sub(r"\1[REDACTED]\3", result)
    return result


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips secrets from rendered log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(s for s in secrets if s)

    def add_secret(self, secret: str | None) -> None:
        if secret and secret not in self._secrets:
            self._secrets = (*self._secrets, secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        scrubbed = redact_secrets(rendered, self._secrets)
        record.msg = scrubbed
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text, self._secrets)
        return True


def env_secrets() -> list[str]:
    """Collect non-empty credential values from the environment for redaction."""
    from captioner.proxy import extract_proxy_secrets

    values: list[str] = []
    for var in ("DEEPGRAM_API_KEY", "OBS_WEBSOCKET_PASSWORD", "OPENROUTER_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            values.append(val)
    proxy_urls = [
        os.environ.get(var, "")
        for var in ("PROXY_URL", "DEEPGRAM_PROXY", "OPENROUTER_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    ]
    for secret in extract_proxy_secrets(proxy_urls):
        if secret not in values:
            values.append(secret)
    return values


def load_dotenv_if_present(path: str | Path = ".env", *, allow_bare_openrouter_key: bool = False) -> bool:
    """Load KEY=VALUE pairs from a local env file into os.environ without overwriting existing vars."""
    env_path = Path(path)
    if not env_path.is_file():
        return False
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            if allow_bare_openrouter_key and line.startswith("sk-or-"):
                os.environ.setdefault("OPENROUTER_API_KEY", line)
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        os.environ.setdefault(key, value)
    return True


def configure_logging(verbose: bool = False, extra_secrets: Iterable[str] = ()) -> SecretRedactingFilter:
    """Configure console logging with mandatory secret redaction."""
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)

    secrets = list(env_secrets())
    secrets.extend(s for s in extra_secrets if s)
    redactor = SecretRedactingFilter(secrets)

    # Replace existing handlers cleanly so repeated CLI invocations don't duplicate output.
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
    )
    handler.addFilter(redactor)
    root.addHandler(handler)

    # obsws_python logs raw connection passwords at INFO level; suppress below WARNING.
    obs_logger = logging.getLogger("obsws_python")
    obs_logger.setLevel(logging.WARNING)
    obs_logger.addFilter(redactor)

    for noisy in ("httpx", "httpcore", "websockets", "deepgram"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return redactor


def load_keyterms(path: str | Path) -> tuple[str, ...]:
    """Load distinct non-empty keyterms (one per line) preserving order."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ConfigError(f"Keyterms file not found: {file_path}")
    try:
        raw_lines = file_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"Unable to read keyterms file {file_path}: {exc}") from exc

    seen: dict[str, None] = {}
    for line in raw_lines:
        term = line.strip()
        if term:
            seen.setdefault(term, None)
    return tuple(seen.keys())


def require_obs_password() -> str:
    """Read OBS_WEBSOCKET_PASSWORD from the environment or raise ConfigError."""
    password = os.environ.get("OBS_WEBSOCKET_PASSWORD", "")
    if not password.strip():
        raise ConfigError(
            "OBS_WEBSOCKET_PASSWORD is not set. Export it in your environment before running check/run."
        )
    return password


def require_deepgram_api_key() -> str:
    """Read DEEPGRAM_API_KEY from the environment or raise ConfigError."""
    api_key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "DEEPGRAM_API_KEY is not set. Export it in your environment before running."
        )
    return api_key


def require_openrouter_api_key() -> str:
    """Read OPENROUTER_API_KEY from the environment or raise ConfigError."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "OPENROUTER_API_KEY is not set. Set it in .env, api, or your environment when using --translate."
        )
    return api_key
