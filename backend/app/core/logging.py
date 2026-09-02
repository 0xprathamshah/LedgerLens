"""Structured logging.

PROJECT.md §10: invoice content is sensitive. Loggers carry IDs, hashes and counts —
never invoice text, vendor addresses, or raw LLM payloads. `redact()` is the escape
hatch when a value must be referenced at all.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from typing import Any

import structlog

from app.core.config import settings

_SENSITIVE_KEYS = {
    "api_key",
    "authorization",
    "access_token",
    "refresh_token",
    "client_secret",
    "encryption_key",
    "password",
    "prompt",
    "markdown",
    "raw_json",
    "content",
}


def redact(value: str | None, keep: int = 4) -> str:
    """Return a stable, non-reversible reference to a sensitive value."""
    if not value:
        return "<empty>"
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"<redacted:{digest}:len={len(value)}>" if len(value) > keep else "<redacted>"


def _scrub(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    for key in list(event_dict):
        if key.lower() in _SENSITIVE_KEYS:
            event_dict[key] = redact(str(event_dict[key]))
    return event_dict


def configure_logging() -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    for noisy in ("httpx", "httpcore", "botocore", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    renderer = (
        structlog.processors.JSONRenderer()
        if settings.is_production
        else structlog.dev.ConsoleRenderer(colors=True)
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            _scrub,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
