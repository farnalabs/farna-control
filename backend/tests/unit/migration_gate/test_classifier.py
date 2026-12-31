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
    assert not gate._first_keyword("   ")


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


def _expand_migration(
    tmp_path: Path,
    *,
    previous: str | None = "kind IN ('a', 'b')",
    replacement: str = "kind IN ('a', 'b', 'c')",
    create_table: str = "t",
    create_name: str = "ck_t",
    not_valid: bool = True,
    validate: tuple[str, str] | None = ("t", "ck_t"),
    validate_schema: str | None = None,
    annotation_line: str | None = None,
    extra_call: str | None = None,
) -> Path:
    if annotation_line is None:
        annotation_line = '# migration-gate: expand-check previous="' + previous + '"' if previous is not None else "# migration-gate: expand-check"
    not_valid_arg = ", postgresql_not_valid=True" if not_valid else ""
    lines = [
        "from alembic import op",
        "",
        "def upgrade() -> None:",
        f"    {annotation_line}",
        '    op.drop_constraint("ck_t", "t", type_="check")',
        f'    op.create_check_constraint("{create_name}", "{create_table}", {replacement!r}{not_valid_arg})',
    ]
    if extra_call is not None:
        lines.append(f"    {extra_call}")
    if validate is not None:
        table, constraint = validate
        qualified_table = f"{validate_schema}.{table}" if validate_schema else table
        lines.append(f'    op.execute("ALTER TABLE {qualified_table} VALIDATE CONSTRAINT {constraint}")  # migration-gate: additive-sql')
    return _write(tmp_path, "expand_check_case.py", "\n".join(lines) + "\n")


def test_expand_check_annotation_allows_a_wider_not_valid_check_with_validate(tmp_path: Path) -> None:
    path = _expand_migration(tmp_path)
    assert not gate.classify_file(path)


def test_expand_check_accepts_escaped_literal_and_duplicate_old_value(tmp_path: Path) -> None:
    path = _expand_migration(
        tmp_path,
        previous="kind IN ('a''b', 'a''b')",
        replacement="kind IN ('a''b', 'c')",
    )
    assert not gate.classify_file(path)


@pytest.mark.parametrize(
    "overrides",
    [
        {"replacement": "kind IN ('a')"},
        {"replacement": "type IN ('a', 'b', 'c')"},
        {"replacement": "kind IS NOT NULL"},
        {"replacement": "kind IN ('a', 'b', bare)"},
        {"replacement": "kind IN ('a', 'b', 3)"},
        {"replacement": "kind IN ('a', 'b') OR true"},
        {"previous": "kind IS NOT NULL"},
        {"previous": None},
        {"validate": None},
        {"validate": ("t", "ck_other")},
        {"validate": ("other", "ck_t")},
        {"validate": ("t", "ck_t"), "validate_schema": "audit"},
        {"create_name": "ck_other", "validate": ("t", "ck_other")},
        {"create_table": "other", "validate": ("other", "ck_t")},
    ],
    ids=[
        "narrowing-list",
        "different-column",
        "non-list-replacement",
        "bare-literal",
        "numeric-literal",
        "trailing-predicate",
        "non-list-previous",
        "missing-previous",
        "missing-validate",
        "wrong-validate-name",
        "wrong-validate-table",
        "schema-qualified-validate",
        "wrong-create-name",
        "wrong-create-table",
    ],
)
def test_expand_check_rejects_unprovable_replacements(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    path = _expand_migration(tmp_path, **overrides)
    violations = gate.classify_file(path)
    assert [violation.operation for violation in violations] == ["drop_constraint"]
    assert "contraction" in violations[0].detail


def test_expand_check_annotation_without_not_valid_recreate_is_rejected(tmp_path: Path) -> None:
    path = _expand_migration(tmp_path, not_valid=False)
    violations = gate.classify_file(path)
    assert [violation.operation for violation in violations] == ["drop_constraint", "create_check_constraint"]


def test_annotated_drop_without_create_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "no_create.py",
        """
from alembic import op


def upgrade() -> None:
    # migration-gate: expand-check previous="kind IN ('a')"
    op.drop_constraint("ck_t", "t", type_="check")
""",
    )
    violations = gate.classify_file(path)
    assert [violation.operation for violation in violations] == ["drop_constraint"]


def test_unannotated_check_drop_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "plain_check.py",
        """
from alembic import op


def upgrade() -> None:
    op.drop_constraint("ck_t", "t", type_="check")
    op.create_check_constraint("ck_t", "t", "kind IN ('a', 'b')", postgresql_not_valid=True)
    op.execute("ALTER TABLE public.t VALIDATE CONSTRAINT ck_t")  # migration-gate: additive-sql
""",
    )
    violations = gate.classify_file(path)
    assert [violation.operation for violation in violations] == ["drop_constraint"]


def test_expand_check_annotation_on_execute_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "execute_annotation.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("SELECT 1")  # migration-gate: expand-check
""",
    )
    violations = gate.classify_file(path)
    assert "expand-check is only valid on drop_constraint" in violations[0].detail


def test_expand_check_annotation_above_call_is_read(tmp_path: Path) -> None:
    path = _write(tmp_path, "annotated.py", "x = 1\n# migration-gate: expand-check previous=\"kind IN ('a')\"\n")
    assert gate._annotation_for(str(path), 2, {}) == "expand-check"


def test_normalize_identifier_unquotes_escaped_identifiers() -> None:
    assert gate._normalize_identifier(' "My""Constraint" ') == 'my"constraint'
    assert gate._normalize_identifier("MixedCase") == "mixedcase"


def test_expand_check_helper_rejects_non_matching_replacements(tmp_path: Path) -> None:
    path = _write(tmp_path, "annotated.py", "# migration-gate: expand-check\n")
    annotated = {"filename": str(path), "lineno": 1}
    create_valid = _op("create_check_constraint", "ck_t", "t", "x IN ('a')", postgresql_not_valid=True)
    validate = _op("execute", "ALTER TABLE t VALIDATE CONSTRAINT ck_t")
    assert not gate._is_expand_check_replacement(_op("rename_table", "t", **annotated), [create_valid, validate], {})
    assert not gate._is_expand_check_replacement(_op("drop_constraint", "ck_t", "t", type_="unique", **annotated), [create_valid, validate], {})
    assert not gate._is_expand_check_replacement(_op("drop_constraint", "ck_t", type_="check", **annotated), [create_valid, validate], {})


def test_expand_check_helper_rejects_drop_without_constraint_identity(tmp_path: Path) -> None:
    path = _write(tmp_path, "annotated.py", "# migration-gate: expand-check previous=\"x IN ('a')\"\n")
    annotated = {"filename": str(path), "lineno": 1}
    create_valid = _op("create_check_constraint", "ck_t", "t", "x IN ('a')", postgresql_not_valid=True)
    validate = _op("execute", "ALTER TABLE t VALIDATE CONSTRAINT ck_t")
    assert not gate._is_expand_check_replacement(
        _op("drop_constraint", None, "t", type_="check", **annotated),
        [create_valid, validate],
        {},
    )
    assert not gate._is_expand_check_replacement(
        _op("drop_constraint", "ck_t", type_="check", **annotated),
        [create_valid, validate],
        {},
    )
    assert not gate._is_expand_check_replacement(
        _op("drop_constraint", "ck_t", "t", type_="check", **annotated),
        [_op("create_check_constraint", "ck_other", "t", "x IN ('a')", postgresql_not_valid=True), validate],
        {},
    )


def test_expand_check_helper_accepts_validate_after_intervening_non_execute(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "annotated.py",
        "# migration-gate: expand-check previous=\"kind IN ('a')\"\n",
    )
    annotated = {"filename": str(path), "lineno": 1}
    drop = _op("drop_constraint", "ck_t", "t", type_="check", **annotated)
    create = _op("create_check_constraint", "ck_t", "t", "kind IN ('a', 'b')", postgresql_not_valid=True)
    other = _op("execute", "SELECT 1")
    validate = _op("execute", "ALTER TABLE t VALIDATE CONSTRAINT ck_t")
    assert gate._is_expand_check_replacement(drop, [other, create, validate], {})
    assert gate._is_expand_check_replacement(drop, [create, other, validate], {})


def test_expand_check_predicate_and_validate_parsers_reject_bad_shapes() -> None:
    assert gate._parse_sql_literal_list("'a', 'b', 'it''s'") == frozenset({"a", "b", "it's"})
    assert gate._parse_sql_literal_list("") is None
    assert gate._parse_sql_literal_list("'unterminated") is None
    assert gate._parse_sql_literal_list("'a' 'b'") is None
    assert gate._parse_sql_literal_list("'a', bare") is None
    assert gate._parse_in_list_predicate(None) is None
    assert gate._parse_in_list_predicate("kind IS NOT NULL") is None
    assert gate._parse_in_list_predicate("kind IN ()") is None
    assert gate._validate_constraint_target(_op("create_check_constraint", "ck_t", "t", "x IN ('a')")) is None
    assert gate._validate_constraint_target(_op("execute", 7)) is None
    assert gate._validate_constraint_target(_op("execute", "ALTER TABLE public.t VALIDATE ck_t")) is None
    assert gate._validate_constraint_target(_op("execute", "ALTER TABLE t VALIDATE CONSTRAINT ck_t")) == (None, "t", "ck_t")
    assert gate._validate_constraint_target(_op("execute", "ALTER TABLE audit.t VALIDATE CONSTRAINT ck_t")) == (
        "audit",
        "t",
        "ck_t",
    )
    assert not gate._has_matching_validate("ck_t", "t", [_op("execute", "ALTER TABLE audit.t VALIDATE CONSTRAINT ck_t")])


# ---------------------------------------------------------------------------
# Raw SQL DDL classification (runtime-managed DDL, e.g. the checkpointer)
# ---------------------------------------------------------------------------


def test_raw_sql_create_table_then_index_and_add_column_is_additive() -> None:
    statements = [
        'CREATE TABLE IF NOT EXISTS public."Widget" (id INTEGER PRIMARY KEY);',
        "CREATE INDEX IF NOT EXISTS ix_widget_id ON widget (id);",
        "ALTER TABLE widget ADD COLUMN label TEXT NOT NULL DEFAULT 'x';",
        "ALTER TABLE widget ADD CONSTRAINT ck_widget CHECK (id > 0);",
    ]
    violations = gate.classify_raw_sql(statements)
    assert not violations


def test_raw_sql_non_concurrent_index_on_existing_table_is_rejected() -> None:
    violations = gate.classify_raw_sql(["CREATE UNIQUE INDEX ix_old ON existing_table (id);"], source="runtime.py", revision="rt")
    assert violations[0].operation == "create_index"
    assert "existing_table" in violations[0].detail
    assert violations[0].path == "runtime.py"
    assert violations[0].revision == "rt"


def test_raw_sql_concurrent_index_and_not_valid_constraint_on_existing_table_are_allowed() -> None:
    statements = [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_extra ON existing_table (id);",
        "ALTER TABLE existing_table ADD CONSTRAINT ck_extra CHECK (id IS NOT NULL) NOT VALID;",
    ]
    assert not gate.classify_raw_sql(statements)


def test_raw_sql_add_column_edge_cases() -> None:
    allowed = [
        "ALTER TABLE existing_table ADD COLUMN IF NOT EXISTS extra TEXT;",
        "ALTER TABLE existing_table ADD COLUMN extra TEXT DEFAULT 'literal'::text;",
    ]
    assert not gate.classify_raw_sql(allowed)
    unresolvable = gate.classify_raw_sql(["ALTER TABLE existing_table ADD COLUMN extra TEXT DEFAULT some_function();"])
    assert unresolvable[0].operation == "add_column"
    assert "cannot be resolved" in unresolvable[0].detail


def test_raw_sql_alter_column_and_reloptions_paths() -> None:
    assert not gate.classify_raw_sql(['ALTER TABLE public."widget" SET (autovacuum_vacuum_cost_limit = 10000);'])
    widening = gate.classify_raw_sql(["ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP NOT NULL;"])
    assert not widening
    other = gate.classify_raw_sql(["ALTER TABLE existing_table ALTER COLUMN extra SET DEFAULT 'x';"])
    assert other[0].operation == "alter_column"


def test_raw_sql_contractions_are_rejected_for_every_form() -> None:
    statements = [
        "DROP TABLE existing_table;",
        "CREATE OR REPLACE VIEW existing_view AS SELECT 1;",
        "ALTER TABLE existing_table ADD COLUMN extra TEXT NOT NULL;",
        "ALTER TABLE existing_table DROP COLUMN extra;",
    ]
    operations = [violation.operation for violation in gate.classify_raw_sql(statements)]
    assert operations == ["sql-contraction", "sql-contraction", "add_column", "sql-contraction"]


def test_raw_sql_unresolved_statement_forms_fail_closed() -> None:
    statements = [
        "CREATE VIEW surprise AS SELECT 1;",
        "ALTER INDEX ix_old RENAME TO ix_new;",
        "SELECT 1;",
        "ALTER TABLE existing_table ADD CONSTRAINT ck_unknown IMMEDIATELY;",
    ]
    operations = [violation.operation for violation in gate.classify_raw_sql(statements)]
    assert operations == ["unresolved", "sql-contraction", "unresolved", "alter_table"]


def test_raw_sql_splits_batched_statements_and_handles_empty_input() -> None:
    violations = gate.classify_raw_sql(["CREATE TABLE fresh (id int); CREATE INDEX ix_fresh ON fresh (id);", "   "])
    assert not violations
    batched_bad = gate.classify_raw_sql(["CREATE TABLE fresh (id int); DROP TABLE fresh;"])
    assert batched_bad[0].operation == "sql-contraction"


def test_raw_sql_non_table_alter_fails_closed_as_unresolved() -> None:
    violations = gate.classify_raw_sql(["ALTER DATABASE checkpoint_db SET timezone TO 'UTC';"])
    assert violations[0].operation == "unresolved"
    assert "not an ALTER TABLE" in violations[0].detail


def test_raw_sql_index_without_target_fails_closed() -> None:
    violations = gate.classify_raw_sql(["CREATE INDEX ix_incomplete;"])
    assert violations[0].operation == "unresolved"


def test_raw_sql_default_expression_stops_before_column_constraint() -> None:
    statements = [
        "ALTER TABLE existing_table ADD COLUMN extra TEXT DEFAULT 'literal' UNIQUE;",
        "ALTER TABLE existing_table ADD COLUMN other TEXT DEFAULT 'literal'::text REFERENCES other_table (id);",
    ]
    assert not gate.classify_raw_sql(statements)


def test_raw_sql_default_null_and_quoted_constraint_words_are_allowed() -> None:
    statements = [
        "ALTER TABLE existing_table ADD COLUMN nullable TEXT DEFAULT NULL;",
        "ALTER TABLE existing_table ADD COLUMN cast_null TEXT DEFAULT NULL::text;",
        "ALTER TABLE existing_table ADD COLUMN quoted_null TEXT DEFAULT 'NULL';",
        "ALTER TABLE existing_table ADD COLUMN quoted_unique TEXT DEFAULT 'UNIQUE';",
    ]
    assert not gate.classify_raw_sql(statements)
