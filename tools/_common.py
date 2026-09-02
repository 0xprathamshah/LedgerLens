"""Shared plumbing for the `tools/` CLI scripts (WAT layer 3).

Every tool is a thin, deterministic entrypoint over `backend/app/`. This module
holds the three things they all need — import path setup, an async entrypoint
wrapper, and consistent output — so the tools themselves stay about their own job.

All of these are run with the venv activated:

    .\\.venv\\Scripts\\Activate.ps1
    python tools/<tool>.py --help
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

REPO_ROOT = Path(__file__).resolve().parents[1]

# Windows consoles default to cp1252, which cannot encode the box-drawing and
# currency characters these tools print — and, more importantly, cannot encode
# vendor names or invoice text from any non-Latin-1 document. Without this a
# perfectly good extraction dies in `print()`.
for _stream in (sys.stdout, sys.stderr):
    with contextlib.suppress(AttributeError, ValueError):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# Tools live outside the package, so the backend has to be on the path before
# anything under `app.` can be imported.
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))


class Encoder(json.JSONEncoder):
    """Serialises the types our models actually hold.

    `Decimal` becomes a string, never a float: printing money through a float
    would reintroduce exactly the representation error the rest of the system
    goes to some trouble to avoid.
    """

    def default(self, o: Any) -> Any:
        if isinstance(o, Decimal):
            return str(o)
        if isinstance(o, UUID):
            return str(o)
        if hasattr(o, "isoformat"):
            return o.isoformat()
        if hasattr(o, "model_dump"):
            return o.model_dump(mode="json")
        return super().default(o)


def emit(payload: Any) -> None:
    """Print a JSON result. Machine-readable so tools can be piped together."""
    print(json.dumps(payload, indent=2, cls=Encoder, ensure_ascii=False))


def heading(text: str) -> None:
    print(f"\n{text}\n{'─' * len(text)}")


def field(label: str, value: Any, width: int = 22) -> None:
    print(f"  {label + ':':<{width}} {value}")


def run(main: Callable[[], Awaitable[int]]) -> None:
    """Run an async main and exit with its status code.

    Disposes the engine on the way out so a CLI invocation does not leave a
    Neon connection hanging around after the process would otherwise be done.
    """

    async def _wrapped() -> int:
        from app.db.session import dispose_engine

        try:
            return await main()
        finally:
            await dispose_engine()

    try:
        raise SystemExit(asyncio.run(_wrapped()))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        raise SystemExit(130) from None


def die(message: str, code: int = 1) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


def resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (REPO_ROOT / path).resolve()
