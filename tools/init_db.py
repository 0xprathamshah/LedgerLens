"""Prepare the Neon database: install extensions, then apply migrations.

`pg_trgm` powers vendor fuzzy matching (PROJECT.md §6); `pgcrypto` provides
gen_random_uuid(). Extensions must exist before migrations that index on them.

Usage (with the venv activated):
    python tools/init_db.py            # extensions + alembic upgrade head
    python tools/init_db.py --extensions-only
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from sqlalchemy import text  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.db.session import dispose_engine, session_scope  # noqa: E402

EXTENSIONS = ("pg_trgm", "pgcrypto")


async def install_extensions() -> None:
    async with session_scope() as session:
        for ext in EXTENSIONS:
            await session.execute(text(f'CREATE EXTENSION IF NOT EXISTS "{ext}"'))
            print(f"  [ok] extension {ext}")
    await dispose_engine()


def run_migrations() -> int:
    print("\nApplying migrations...")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
    )
    return result.returncode


async def main() -> int:
    parser = argparse.ArgumentParser(description="Initialise the LedgerLens database")
    parser.add_argument("--extensions-only", action="store_true")
    args = parser.parse_args()

    if not settings.database_url:
        print("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
        return 1

    print("Installing Postgres extensions...")
    await install_extensions()

    if args.extensions_only:
        return 0

    return run_migrations()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
