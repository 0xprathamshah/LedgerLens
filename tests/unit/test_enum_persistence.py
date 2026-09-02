"""Guards on how enums reach the database.

This exists because of a bug that produced no error at all. SQLAlchemy's `Enum`
stores `Member.name` by default, so `job.status` held `"QUEUED"` while the
queue's claim SQL filtered `WHERE status = 'queued'`. Jobs were enqueued, never
claimed, and nothing anywhere logged a problem — the pipeline just quietly did
no work.

The class of bug is worth a permanent test: the ORM writes these columns and
hand-written SQL reads them, and only a test can hold those two halves together.
"""

from __future__ import annotations

import re
from enum import StrEnum

import pytest
from sqlalchemy import Enum as SAEnum

from app.db import enums as enum_module
from app.db.base import Base
from app.db.models import _enum

ALL_ENUMS = [
    value
    for value in vars(enum_module).values()
    if isinstance(value, type) and issubclass(value, StrEnum) and value is not StrEnum
]

# Raw-SQL literals that must match what the ORM writes.
_QUEUE_SQL_LITERALS = {"queued", "running", "succeeded", "failed", "dead_letter"}
_CIRCUIT_SQL_LITERALS = {"closed", "open", "half_open"}


def test_every_enum_is_discovered():
    assert len(ALL_ENUMS) >= 12, "enum discovery is not finding the module's enums"


@pytest.mark.parametrize("enum_cls", ALL_ENUMS, ids=lambda e: e.__name__)
class TestEnumShape:
    def test_values_are_lowercase_snake_case(self, enum_cls):
        for member in enum_cls:
            assert re.fullmatch(r"[a-z0-9_]+", member.value), (
                f"{enum_cls.__name__}.{member.name} = {member.value!r} is not "
                "lowercase snake_case"
            )

    def test_name_lowercases_to_value(self, enum_cls):
        """The property the data migration relies on.

        `f2a4c7d10b93` converts stored names to values with `lower()`. That is
        only a faithful conversion while this holds.
        """
        for member in enum_cls:
            assert member.name.lower() == member.value, (
                f"{enum_cls.__name__}.{member.name} = {member.value!r}: "
                "migration f2a4c7d10b93 assumes name.lower() == value"
            )

    def test_str_yields_the_value(self, enum_cls):
        """`str(status)` is what the API returns and what logs record."""
        for member in enum_cls:
            assert str(member) == member.value


@pytest.mark.parametrize("enum_cls", ALL_ENUMS, ids=lambda e: e.__name__)
def test_enum_column_persists_values_not_names(enum_cls):
    """The actual regression guard.

    `_enum()` must produce a column type whose permitted strings are the enum
    *values*. Without `values_callable`, SQLAlchemy uses the names here.
    """
    column_type = _enum(enum_cls, "test_enum")
    assert isinstance(column_type, SAEnum)
    assert set(column_type.enums) == {m.value for m in enum_cls}, (
        f"{enum_cls.__name__} would persist names, not values — "
        "raw SQL comparing lowercase literals will silently match nothing"
    )


class TestSqlLiteralsMatchEnums:
    """The hand-written SQL and the ORM must agree on the same strings."""

    def test_queue_sql_literals_are_real_job_statuses(self):
        valid = {m.value for m in enum_module.JobStatus}
        assert valid >= _QUEUE_SQL_LITERALS, (
            f"workers/queue.py uses statuses not in JobStatus: "
            f"{_QUEUE_SQL_LITERALS - valid}"
        )

    def test_circuit_sql_literals_are_real_states(self):
        valid = {m.value for m in enum_module.CircuitState}
        assert valid >= _CIRCUIT_SQL_LITERALS, (
            f"llm/circuit_breaker.py uses states not in CircuitState: "
            f"{_CIRCUIT_SQL_LITERALS - valid}"
        )

    def test_job_dedupe_index_predicate_uses_valid_statuses(self):
        """The partial-unique index on `job` names statuses in its predicate."""
        job_table = Base.metadata.tables["job"]
        index = next(i for i in job_table.indexes if i.name == "uq_job_type_dedupe")
        predicate = str(index.dialect_options["postgresql"]["where"])

        valid = {m.value for m in enum_module.JobStatus}
        quoted = set(re.findall(r"'([a-z_]+)'", predicate))
        assert quoted <= valid, f"index predicate references unknown statuses: {quoted - valid}"


class TestEveryEnumColumnIsCovered:
    """The migration must name every enum column, or some rows stay uppercase."""

    def test_migration_covers_all_enum_columns(self):
        # Alembic's versions/ is not a package, so the revision is loaded by
        # path rather than imported.
        import importlib.util
        from pathlib import Path

        revision_path = (
            Path(__file__).resolve().parents[2]
            / "backend/alembic/versions/f2a4c7d10b93_enum_values_lowercase.py"
        )
        assert revision_path.exists(), f"migration not found at {revision_path}"

        spec = importlib.util.spec_from_file_location("_rev_f2a4c7d10b93", revision_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        enum_columns = module.ENUM_COLUMNS

        actual = {
            (table.name, column.name)
            for table in Base.metadata.sorted_tables
            for column in table.columns
            if isinstance(column.type, SAEnum)
        }
        assert set(enum_columns) == actual, (
            "migration f2a4c7d10b93 is out of step with the models. "
            f"Missing: {actual - set(enum_columns)}. Extra: {set(enum_columns) - actual}"
        )
