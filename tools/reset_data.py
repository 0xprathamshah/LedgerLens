"""Empty the pipeline tables and stored PDFs so a run can start from nothing.

Two rows are **never** deleted, and neither is negotiable:

* `app_user_profile` — signing in is not access (SUMMARY §7.12). Deleting the
  only admin profile locks the application against everyone, and the way back in
  is `tools/grant_access.py` against the live database.
* `alembic_version` — the schema is not being dropped, only emptied. Losing the
  revision would make the next `alembic upgrade` try to re-create tables that
  already exist.

Everything else goes, in one `TRUNCATE`. One statement rather than a loop of
`DELETE`s so foreign keys never have to be satisfied in the middle: Postgres
allows a multi-table truncate exactly when the set is closed under inbound
references, and this tool *verifies* that closure against `pg_constraint` before
running rather than reaching for `CASCADE`. `CASCADE` would silently pull in
whatever it found, and what it would find first is `app_user_profile`.

`--keep-quickbooks` preserves the OAuth connection and the synced masters
(vendors, accounts, learned aliases). Without it you reconnect through
`/settings` in a browser and wait for a masters sync before anything can be
pushed — which is a real cost, so the flag exists.

Usage (with the venv activated):
    python tools/reset_data.py                     # report only, changes nothing
    python tools/reset_data.py --apply
    python tools/reset_data.py --apply --keep-quickbooks
"""

from __future__ import annotations

import argparse
import shutil

from sqlalchemy import text

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path.
from _common import die, field, heading, run
from app.core.config import settings
from app.db.session import session_scope

# Never emptied. See the module docstring — both of these are recovery paths, not
# data.
PRESERVED = ("app_user_profile", "alembic_version")

# Emptied only when `--keep-quickbooks` is absent. Re-obtaining these costs a
# browser round trip (the connection) and an API sync (the masters), which is why
# they are separable from the pipeline data proper.
QUICKBOOKS = (
    "qbo_connection",
    "vendor",
    "vendor_alias",
    "vendor_brand_guard",
    "gl_account",
    "qbo_rate_bucket",
)


async def _public_tables(session) -> list[str]:
    rows = await session.execute(
        text(
            "select tablename from pg_tables "
            "where schemaname = 'public' order by tablename"
        )
    )
    return [r[0] for r in rows]


async def _inbound_references(session, targets: list[str]) -> list[tuple[str, str]]:
    """Foreign keys pointing *into* the truncate set from a table staying behind.

    A multi-table `TRUNCATE` succeeds only when no surviving table references one
    being emptied. Checking beforehand turns a confusing Postgres error into a
    named list — and, more to the point, keeps `CASCADE` off the table entirely.
    """
    rows = await session.execute(
        text(
            """
            select src.relname as referencing, tgt.relname as referenced
            from pg_constraint c
            join pg_class src on src.oid = c.conrelid
            join pg_class tgt on tgt.oid = c.confrelid
            join pg_namespace n on n.oid = src.relnamespace
            where c.contype = 'f' and n.nspname = 'public'
            """
        )
    )
    return [
        (referencing, referenced)
        for referencing, referenced in rows
        if referenced in targets and referencing not in targets
    ]


def _stored_documents() -> tuple[int, int]:
    """(file count, total bytes) under the local storage root."""
    root = settings.storage_local_dir
    if not root.exists():
        return 0, 0
    files = [p for p in root.rglob("*") if p.is_file()]
    return len(files), sum(p.stat().st_size for p in files)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually empty the tables. Without it the tool only reports.",
    )
    parser.add_argument(
        "--keep-quickbooks",
        action="store_true",
        help="preserve the OAuth connection and synced masters, so you can upload "
        "immediately instead of reconnecting through a browser.",
    )
    args = parser.parse_args()

    preserved = set(PRESERVED) | (set(QUICKBOOKS) if args.keep_quickbooks else set())

    async with session_scope() as session:
        tables = await _public_tables(session)
        missing = [t for t in PRESERVED if t not in tables]
        if missing:
            die(f"expected tables are absent: {', '.join(missing)} — wrong database?")

        targets = [t for t in tables if t not in preserved]
        counts = {
            t: (await session.execute(text(f'select count(*) from "{t}"'))).scalar_one()  # noqa: S608
            for t in tables
        }

        dangling = await _inbound_references(session, targets)
        if dangling:
            die(
                "a preserved table references one being emptied, so a single "
                "TRUNCATE cannot run: "
                + ", ".join(f"{a} -> {b}" for a, b in dangling)
            )

        file_count, file_bytes = _stored_documents()

        heading("reset" + ("" if args.apply else " (dry run — nothing written)"))
        field("tables to empty", f"{len(targets)} ({sum(counts[t] for t in targets)} rows)")
        field("tables preserved", f"{len(preserved)} ({sum(counts[t] for t in preserved)} rows)")
        field("stored PDFs", f"{file_count} ({file_bytes / 1024:.0f} KB)")

        print("\n  empty:")
        for t in targets:
            print(f"    {t:<26} {counts[t]:>5}")
        print("\n  keep:")
        for t in sorted(preserved):
            print(f"    {t:<26} {counts[t]:>5}")

        if not args.apply:
            print("\nRe-run with --apply to empty these.")
            return 0

        quoted = ", ".join(f'"{t}"' for t in targets)
        await session.execute(text(f"TRUNCATE TABLE {quoted}"))

    # Only after the tables are committed empty: a file with no row pointing at it
    # is harmless clutter, whereas a row pointing at a file that is gone is a 500
    # on the review screen's PDF pane.
    root = settings.storage_local_dir
    if root.exists():
        shutil.rmtree(root)
        root.mkdir(parents=True, exist_ok=True)

    print(f"\nEmptied {len(targets)} tables and removed {file_count} stored PDFs.")
    if not args.keep_quickbooks:
        print(
            "QuickBooks is disconnected. Reconnect through /settings, let the "
            "masters sync finish, then upload."
        )
    return 0


if __name__ == "__main__":
    run(main)
