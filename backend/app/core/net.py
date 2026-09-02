"""Network resolution helpers.

Some hosts publish both AAAA and A records while the local network has no working
IPv6 path. Python's resolver returns the AAAA record first, so every connection
attempt hangs until the socket timeout rather than failing fast and retrying over
IPv4 — which looks exactly like "the database is down".

`prefer_ipv4()` filters AAAA records out of `socket.getaddrinfo` so asyncpg (and
anything else in the process) resolves to IPv4. It is opt-in via `DB_PREFER_IPV4`
because on an IPv6-only network it would be actively wrong.

Diagnose with `python tools/check_net.py` before reaching for this.
"""

from __future__ import annotations

import socket
from typing import Any

from app.core.logging import get_logger

log = get_logger(__name__)

_original_getaddrinfo = socket.getaddrinfo
_installed = False


def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Drop IPv6 results when at least one IPv4 result exists."""
    results: list[Any] = _original_getaddrinfo(host, port, family, type, proto, flags)
    if family in (socket.AF_INET, socket.AF_INET6):
        # Caller asked for a specific family — respect it.
        return results
    ipv4 = [r for r in results if r[0] == socket.AF_INET]
    return ipv4 or results


def prefer_ipv4() -> None:
    """Install the IPv4-preferring resolver. Idempotent."""
    global _installed
    if _installed:
        return
    socket.getaddrinfo = _ipv4_only_getaddrinfo  # type: ignore[assignment]
    _installed = True
    log.info("net.prefer_ipv4_enabled")


def restore() -> None:
    """Test hook — undo `prefer_ipv4`."""
    global _installed
    socket.getaddrinfo = _original_getaddrinfo  # type: ignore[assignment]
    _installed = False
