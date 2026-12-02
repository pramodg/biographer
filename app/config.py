"""Runtime configuration, secret redaction, and official LLM host guards."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

ALLOWED_PROVIDER_HOSTS: frozenset[str] = frozenset(
    {
        "generativelanguage.googleapis.com",
        "api.openai.com",
        "api.anthropic.com",
    }
)

ALLOWED_AUDIO_MIMES: frozenset[str] = frozenset(
    {
        "audio/webm",
        "audio/ogg",
        "audio/wav",
        "audio/mp4",
        "audio/mpeg",
    }
)

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "local": "biographer-local-v1",
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-latest",
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(AIza[0-9A-Za-z\-_]{10,})"),
    re.compile(r"(sk-ant-[0-9A-Za-z\-_]{10,})"),
    re.compile(r"(sk-[0-9A-Za-z\-_]{12,})"),
    re.compile(r"([?&]key=)([^&\s]+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([^\s,;]+)", re.IGNORECASE),
)


def mask_secret(secret: str | None) -> str | None:
    """Return masked hint like ****1234 without disclosing the secret."""
    if not secret:
        return None
    cleaned = secret.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "****"
    return f"****{cleaned[-4:]}"


def is_masked_hint(value: str | None) -> bool:
    """Return True if value looks like a masked placeholder rather than a new key."""
    if value is None:
        return False
    return value.strip().startswith("****")


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub known API key patterns and explicit secret strings from text."""
    result = text
    for secret in extra_secrets:
        if secret and len(secret.strip()) >= 4:
            result = result.replace(secret.strip(), "[REDACTED]")
    result = _SECRET_PATTERNS[0].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[1].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[2].sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[3].sub(r"\1[REDACTED]", result)
    result = _SECRET_PATTERNS[4].sub(r"\1[REDACTED]", result)
    return result


def resolve_env_key(provider: str) -> str | None:
    """Read optional fallback API key from environment for a given provider."""
    norm = provider.strip().lower()
    if norm == "gemini":
        return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or None
    if norm == "openai":
        return os.getenv("OPENAI_API_KEY") or None
    if norm == "anthropic":
        return os.getenv("ANTHROPIC_API_KEY") or None
    return None


def validate_provider_url(
    url: str,
    allowed_hosts: frozenset[str] = ALLOWED_PROVIDER_HOSTS,
) -> str:
    """Validate outbound provider URL against HTTPS scheme and official host allowlist."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        raise ValueError("Outbound provider URL must use https scheme.")
    hostname = (parsed.hostname or "").lower()
    if hostname not in allowed_hosts:
        raise ValueError(f"Host '{hostname}' is not in official provider allowlist.")
    if parsed.query and "key=" in parsed.query.lower():
        raise ValueError("API keys must not be passed in URL query strings.")
    return url.strip()


class SecretRedactingFilter(logging.Filter):
    """Logging filter scrubbing API keys and query secrets from log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


@dataclass(slots=True)
class AppConfig:
    """Immutable-friendly runtime configuration for the Biographer backend."""

    db_path: Path = field(
        default_factory=lambda: Path(os.getenv("BIOGRAPHER_DB_PATH", "data/biographer.db"))
    )
    media_dir: Path = field(
        default_factory=lambda: Path(os.getenv("BIOGRAPHER_MEDIA_DIR", "data/media"))
    )
    web_dir: Path = field(
        default_factory=lambda: Path(__file__).resolve().parent.parent / "web"
    )
    max_audio_bytes: int = field(
        default_factory=lambda: int(os.getenv("BIOGRAPHER_MAX_AUDIO_BYTES", str(15 * 1024 * 1024)))
    )
    allowed_provider_hosts: frozenset[str] = ALLOWED_PROVIDER_HOSTS
    allowed_audio_mimes: frozenset[str] = ALLOWED_AUDIO_MIMES
    provider_timeout_seconds: float = 25.0

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.media_dir = Path(self.media_dir)
        self.web_dir = Path(self.web_dir)
