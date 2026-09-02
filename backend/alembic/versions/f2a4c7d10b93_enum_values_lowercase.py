"""Store enum member VALUES, not names, in every VARCHAR-backed enum column.

SQLAlchemy's `Enum` persists `Member.name` by default. For these StrEnums that
means the database held `"PARSE_DOCUMENT"` / `"QUEUED"` while every other layer
speaks the value — `str(job_type)` on a StrEnum yields `"parse_document"`, the
API returns that, and the hand-written SQL in `workers/queue.py` and
`llm/circuit_breaker.py` compares against it.

The consequence was silent and total: the queue's claim statement filters
`WHERE status = 'queued'`, which matched nothing, so jobs were enqueued and never
picked up. Nothing errored — the pipeline simply did no work.

`models._enum()` now passes `values_callable`, so new rows are written as values.
This migration converts the rows already stored. Every member name in this schema
lowercases exactly to its value (`COMPLETED_WITH_ERRORS` -> `completed_with_errors`),
so `lower()` is a faithful conversion rather than a guess.

These columns are plain VARCHAR — SQLAlchemy 2.0 does not emit a CHECK constraint
for `native_enum=False` unless asked — so there is nothing to drop and re-add.

Revision ID: f2a4c7d10b93
Revises: e1bcdd892a64
Create Date: 2026-08-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f2a4c7d10b93"
down_revision: str | None = "e1bcdd892a64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Every VARCHAR-backed enum column in the schema.
ENUM_COLUMNS: tuple[tuple[str, str], ...] = (
    ("app_user_profile", "role"),
    ("batch", "extraction_mode"),
    ("batch", "status"),
    ("circuit_state", "state"),
    ("job", "job_type"),
    ("job", "status"),
    ("document", "extraction_mode"),
    ("document", "status"),
    ("invoice", "extraction_mode"),
    ("invoice", "status"),
    ("vendor_alias", "source"),
    ("llm_call_log", "purpose"),
    ("qbo_push", "status"),
    ("review_task", "reason_code"),
    ("review_task", "status"),
    ("validation_result", "severity"),
)


def upgrade() -> None:
    connection = op.get_bind()
    for table, column in ENUM_COLUMNS:
        connection.execute(
            sa.text(
                f'UPDATE "{table}" SET "{column}" = lower("{column}") '  # noqa: S608
                f'WHERE "{column}" IS NOT NULL AND "{column}" <> lower("{column}")'
            )
        )


def downgrade() -> None:
    """Restore uppercase names.

    Only correct because every member value in this schema uppercases back to its
    own name. That holds today and is checked by
    `tests/unit/test_enum_persistence.py`; a future enum whose value is not just
    its lowercased name would need explicit mapping here.
    """
    connection = op.get_bind()
    for table, column in ENUM_COLUMNS:
        connection.execute(
            sa.text(
                f'UPDATE "{table}" SET "{column}" = upper("{column}") '  # noqa: S608
                f'WHERE "{column}" IS NOT NULL AND "{column}" <> upper("{column}")'
            )
        )
