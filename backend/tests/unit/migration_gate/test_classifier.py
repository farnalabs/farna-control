"""Direct unit coverage for the extracted migration-gate classifier (FAR-3138).

The architecture suite and the CLI self-test prove the discrimination end to
end; these tests pin the individual classifier branches (operation capture, the
SQL splitter, each permit/forbid rule and the load-failure paths) so the
shipped core is comprehensively exercised.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from farna.migration_gate import classifier as gate


def _op(name: str, *args: object, lineno: int = 1, filename: str = "m.py", **kwargs: object) -> gate.RecordedOp:
    return gate.RecordedOp(name=name, args=tuple(args), kwargs=dict(kwargs), lineno=lineno, filename=filename)


def _write(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Operation capture
# ---------------------------------------------------------------------------


def test_op_helpers_and_bind_results_are_captured(tmp_path: Path) -> None:
    migration = _write(
        tmp_path,
        "stub_ops.py",
        """
from alembic import op

revision = "stub_ops"


def upgrade() -> None:
    name = op.f("ix_t")
    value = op.inline_literal(1)
    assert name == "ix_t" and value == 1
    bind = op.get_bind()
    bind.execute("SELECT 1").all()
    bind.execute("SELECT 1").fetchall()
    bind.execute("SELECT 1").scalar()
    bind.execute("SELECT 1").scalar_one()
""",
    )
    revision, ops = gate._run_upgrade(migration)
    assert revision == "stub_ops"
    assert any(op.name == "bind.execute" for op in ops)


def test_run_upgrade_raises_for_a_missing_import_spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(importlib.util, "spec_from_file_location", lambda *a, **k: None)
    with pytest.raises(ImportError):
        gate._run_upgrade(_write(tmp_path, "x.py", "revision = 'x'\n"))


def test_classify_file_reports_a_missing_import_spec_as_unresolved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(importlib.util, "spec_from_file_location", lambda *a, **k: None)
    violations = gate.classify_file(_write(tmp_path, "x.py", "revision = 'x'\n"))
    assert [violation.operation for violation in violations] == ["upgrade()"]


def test_run_upgrade_requires_a_callable_upgrade(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        gate._run_upgrade(_write(tmp_path, "no_upgrade.py", "revision = 'no_upgrade'\n"))


def test_classify_file_wraps_an_execution_fault(tmp_path: Path) -> None:
    violations = gate.classify_file(_write(tmp_path, "boom.py", "def upgrade():\n    raise RuntimeError('boom')\n"))
    assert violations[0].operation == "upgrade()"
    assert "RuntimeError" in violations[0].detail


# ---------------------------------------------------------------------------
# SQL helpers
# ---------------------------------------------------------------------------


def test_sql_text_handles_strings_text_clauses_and_others() -> None:
    assert gate._sql_text("SELECT 1") == "SELECT 1"
    assert gate._sql_text(sa.text("SELECT 2")) == "SELECT 2"
    assert gate._sql_text(SimpleNamespace()) is None


def test_first_keyword_strips_comments_and_handles_empty() -> None:
    assert gate._first_keyword("/* x */ -- y\n  UPDATE t") == "UPDATE"
    assert gate._first_keyword("   ") == ""


def test_split_sql_statements_handles_quotes_dollar_and_comments() -> None:
    sql = "UPDATE t SET a = 'x''y' WHERE b = $$z;z$$; -- trailing\n; /* block; */ SELECT 1"
    statements = gate._split_sql_statements(sql)
    assert statements
    assert any("UPDATE" in statement for statement in statements)
    assert any("SELECT 1" in statement for statement in statements)


def test_split_sql_statements_handles_unterminated_comments() -> None:
    assert gate._split_sql_statements("UPDATE t SET a = 1 -- no newline")
    assert gate._split_sql_statements("UPDATE t SET a = 1 /* open")


def test_annotation_for_reads_a_missing_file_and_out_of_range_line(tmp_path: Path) -> None:
    assert gate._annotation_for(str(tmp_path / "missing.py"), 1, {}) is None
    present = _write(tmp_path, "present.py", "x = 1\n")
    assert gate._annotation_for(str(present), 0, {}) is None
    assert gate._annotation_for(str(present), 1, {}) is None


# ---------------------------------------------------------------------------
# add_column
# ---------------------------------------------------------------------------


def test_add_column_without_a_column_is_unresolved() -> None:
    violations = gate.classify_ops([_op("add_column", "t")], "r")
    assert violations[0].operation == "add_column"


def test_add_column_not_null_on_existing_table_is_rejected() -> None:
    column = SimpleNamespace(nullable=False, server_default=None)
    violations = gate.classify_ops([_op("add_column", "t", column)], "r")
    assert "NOT NULL" in violations[0].detail


def test_add_column_nullable_without_default_is_additive() -> None:
    column = SimpleNamespace(nullable=True, server_default=None)
    assert not gate.classify_ops([_op("add_column", "t", column)], "r")


def test_add_column_volatile_default_is_rejected() -> None:
    column = SimpleNamespace(nullable=True, server_default=sa.text("gen_random_uuid()"))
    violations = gate.classify_ops([_op("add_column", "t", column)], "r")
    assert "volatile" in violations[0].detail


def test_add_column_unresolvable_default_is_rejected() -> None:
    column = SimpleNamespace(nullable=True, server_default=sa.text("some_function()"))
    violations = gate.classify_ops([_op("add_column", "t", column)], "r")
    assert "cannot be resolved" in violations[0].detail


def test_add_column_non_stringable_default_falls_back_to_str() -> None:
    column = SimpleNamespace(nullable=True, server_default=SimpleNamespace())
    violations = gate.classify_ops([_op("add_column", "t", column)], "r")
    assert "cannot be resolved" in violations[0].detail


# ---------------------------------------------------------------------------
# index / constraint / alter_column / execute / unknown
# ---------------------------------------------------------------------------


def test_non_concurrent_index_on_existing_table_is_rejected() -> None:
    violations = gate.classify_ops([_op("create_index", "ix", "t", ["c"])], "r")
    assert violations[0].operation == "create_index"


def test_immediately_valid_constraint_is_rejected() -> None:
    violations = gate.classify_ops([_op("create_unique_constraint", "u", "t", ["c"])], "r")
    assert violations[0].operation == "create_unique_constraint"


def test_bulk_insert_is_additive() -> None:
    assert not gate.classify_ops([_op("bulk_insert", "t", [])], "r")


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"new_column_name": "new"}, "renames"),
        ({"type_": sa.String()}, "changes a column type"),
        ({"nullable": False}, "sets NOT NULL"),
        ({}, "alters an existing column"),
    ],
    ids=["rename", "type", "not-null", "other"],
)
def test_alter_column_reasons(kwargs: dict[str, object], needle: str) -> None:
    violations = gate.classify_ops([_op("alter_column", "t", "c", **kwargs)], "r")
    assert needle in violations[0].detail


def test_unknown_operation_is_unresolved() -> None:
    violations = gate.classify_ops([_op("create_view", "v")], "r")
    assert violations[0].operation == "create_view"


def test_execute_without_resolvable_sql_is_unresolved() -> None:
    violations = gate.classify_ops([_op("execute", 123)], "r")
    assert "not a resolvable SQL string" in violations[0].detail


def test_data_only_with_no_statement_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "empty_data_only.py", "from alembic import op\n\ndef upgrade():\n    op.execute('   ')  # migration-gate: data-only\n")
    violations = gate.classify_file(path)
    assert "no resolvable statement" in violations[0].detail


def test_data_only_with_non_dml_statement_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "non_dml.py", "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE TABLE x (id int)')  # migration-gate: data-only\n")
    violations = gate.classify_file(path)
    assert "not DML" in violations[0].detail
