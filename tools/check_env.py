"""Verify the environment is wired up correctly before you start debugging.

Checks configuration presence, database connectivity, required Postgres
extensions, and migration state.

Usage (with the venv activated):
    python tools/check_env.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import text

from app.core.config import settings
from app.db.session import dispose_engine, session_scope

OK = "  [ok]  "
WARN = " [warn] "
FAIL = " [FAIL] "

REQUIRED_EXTENSIONS = ("pg_trgm", "pgcrypto")


def _report(status: str, label: str, detail: str = "") -> None:
    print(f"{status}{label}{(' — ' + detail) if detail else ''}")


def check_config() -> tuple[int, int]:
    print("\nConfiguration")
    print("-" * 60)

    required = {
        "DATABASE_URL": settings.database_url,
        "ENCRYPTION_KEY": settings.encryption_key,
    }
    optional = {
        "NEON_AUTH_BASE_URL": settings.neon_auth_base_url,
        "OPENROUTER_API_KEY": settings.openrouter_api_key,
        "LLAMA_CLOUD_API_KEY": settings.llama_cloud_api_key,
        "QBO_CLIENT_ID": settings.qbo_client_id,
        "QBO_CLIENT_SECRET": settings.qbo_client_secret,
    }

    failures = warnings = 0
    for name, value in required.items():
        if value:
            _report(OK, name, "set")
        else:
            _report(FAIL, name, "missing — required")
            failures += 1

    for name, value in optional.items():
        if value:
            _report(OK, name, "set")
        else:
            _report(WARN, name, "not set — that feature will not work yet")
            warnings += 1

    # Determinism and the token cap are correctness constraints, not preferences.
    if settings.llm_temperature == 0:
        _report(OK, "LLM_TEMPERATURE", "0 (deterministic)")
    else:
        _report(FAIL, "LLM_TEMPERATURE", f"{settings.llm_temperature} — must be 0")
        failures += 1

    budget = settings.llm_content_budget_tokens + settings.llm_prompt_overhead_tokens
    if budget <= settings.llm_max_input_tokens:
        _report(
            OK,
            "Token budget",
            f"{settings.llm_content_budget_tokens} content + "
            f"{settings.llm_prompt_overhead_tokens} overhead <= "
            f"{settings.llm_max_input_tokens} cap",
        )
    else:
        _report(FAIL, "Token budget", f"{budget} exceeds cap {settings.llm_max_input_tokens}")
        failures += 1

    return failures, warnings


async def check_database() -> int:
    print("\nDatabase")
    print("-" * 60)

    if not settings.database_url:
        _report(FAIL, "Connection", "DATABASE_URL not set")
        return 1

    try:
        async with session_scope() as session:
            version = (await session.execute(text("SELECT version()"))).scalar_one()
            _report(OK, "Connection", str(version).split(",")[0])

            failures = 0
            installed = {
                row[0]
                for row in await session.execute(text("SELECT extname FROM pg_extension"))
            }
            for ext in REQUIRED_EXTENSIONS:
                if ext in installed:
                    _report(OK, f"Extension {ext}", "installed")
                else:
                    _report(FAIL, f"Extension {ext}", "missing — run: python tools/init_db.py")
                    failures += 1

            tables = {
                row[0]
                for row in await session.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                )
            }
            if "alembic_version" in tables:
                revision = (
                    await session.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one_or_none()
                _report(OK, "Migrations", f"at revision {revision}")
                _report(OK, "Tables", f"{len(tables)} present")
            else:
                _report(FAIL, "Migrations", "not applied — run: alembic upgrade head")
                failures += 1

            return failures
    except Exception as exc:
        _report(FAIL, "Connection", f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        await dispose_engine()


async def main() -> int:
    print("=" * 60)
    print(f"LedgerLens environment check  ({settings.app_env})")
    print("=" * 60)

    config_failures, warnings = check_config()
    db_failures = await check_database()
    failures = config_failures + db_failures

    print("\n" + "=" * 60)
    if failures:
        print(f"{failures} problem(s) must be fixed, {warnings} warning(s).")
    else:
        print(f"All required checks passed. {warnings} optional item(s) not yet configured.")
    print("=" * 60)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
