"""Diagnose connectivity to the database host.

Answers the question "is the database down, or is my network broken?" — most often
it is a published AAAA record with no working IPv6 route, which makes every
connection hang for the full socket timeout before falling back to IPv4.

Usage (with the venv activated):
    python tools/check_net.py
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.config import settings

TIMEOUT = 10


def _host_port() -> tuple[str, int]:
    parsed = urlparse(settings.database_url)
    return parsed.hostname or "", parsed.port or 5432


def _probe(host: str, port: int, family: int, label: str) -> bool:
    try:
        addr = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)[0][4]
    except socket.gaierror:
        print(f"  {label}: no {label} address published")
        return False

    started = time.perf_counter()
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(TIMEOUT)
    try:
        sock.connect(addr)
        print(f"  {label}: reachable in {time.perf_counter() - started:.1f}s  ({addr[0]})")
        return True
    except Exception as exc:
        print(
            f"  {label}: FAILED after {time.perf_counter() - started:.1f}s "
            f"({type(exc).__name__})  ({addr[0]})"
        )
        return False
    finally:
        sock.close()


def main() -> int:
    host, port = _host_port()
    if not host:
        print("DATABASE_URL is not set or has no host.")
        return 1

    print(f"Probing {host}:{port}\n")
    ipv4_ok = _probe(host, port, socket.AF_INET, "IPv4")
    ipv6_ok = _probe(host, port, socket.AF_INET6, "IPv6")

    print()
    if ipv4_ok and not ipv6_ok:
        current = "true" if settings.db_prefer_ipv4 else "false"
        print(
            "IPv4 works but IPv6 does not. Python resolves the AAAA record first, so\n"
            "every connection hangs until timeout before falling back.\n"
            f"Fix: set DB_PREFER_IPV4=true in .env  (currently {current})."
        )
        return 0 if settings.db_prefer_ipv4 else 1
    if not ipv4_ok and not ipv6_ok:
        print("Neither family is reachable. Check your network, VPN, or firewall on port 5432.")
        return 1

    print("Connectivity looks healthy.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
