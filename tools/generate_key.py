"""Generate an ENCRYPTION_KEY for `.env`.

Usage (with the venv activated):
    python tools/generate_key.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.crypto import generate_key


def main() -> int:
    key = generate_key()
    print("Add this line to your .env (keep it secret, never commit it):\n")
    print(f"ENCRYPTION_KEY={key}\n")
    print(
        "Rotating this key makes every stored QuickBooks token undecryptable —\n"
        "you will need to reconnect QuickBooks afterwards."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
