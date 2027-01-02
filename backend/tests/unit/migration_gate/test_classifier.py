"""Direct unit coverage for the extracted migration-gate classifier (FAR-3138).

The architecture suite and the CLI self-test prove the discrimination end to
end; these tests pin the individual classifier branches (operation capture, the
SQL splitter, each permit/forbid rule and the load-failure paths) so the
shipped core is comprehensively exercised.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from farna.migration_gate import acceptances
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
    assert gate._annotation_for(str(present), 7, {}) is None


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


def test_add_column_not_null_with_constant_server_default_is_additive() -> None:
    column = SimpleNamespace(nullable=False, server_default=sa.text("5"))
    assert not gate.classify_ops([_op("add_column", "t", column)], "r")


def test_add_column_not_null_with_volatile_default_is_rejected() -> None:
    column = SimpleNamespace(nullable=False, server_default=sa.text("gen_random_uuid()"))
    violations = gate.classify_ops([_op("add_column", "t", column)], "r")
    assert "volatile" in violations[0].detail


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


def test_same_name_index_replacement_is_additive(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "replace_index.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_index('ix_runs_candidate', table_name='runs')\n    op.execute('CREATE INDEX IF NOT EXISTS ix_runs_candidate ON public.runs (a, b)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_drop_index_without_same_name_recreation_is_rejected() -> None:
    ops = [_op("drop_index", "ix_runs_candidate", table_name="runs")]
    violations = gate.classify_ops(ops, "r")
    assert violations[0].operation == "drop_index"


def test_drop_index_recreated_under_different_name_is_rejected() -> None:
    ops = [
        _op("drop_index", "ix_runs_candidate", table_name="runs"),
        _op("execute", "CREATE INDEX IF NOT EXISTS ix_runs_candidate_v2 ON public.runs (a, b)"),
    ]
    violations = gate.classify_ops(ops, "r")
    assert violations[0].operation == "drop_index"


def test_raw_sql_drop_index_recreated_same_name_is_allowed_only_in_replacement(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_replace.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP INDEX ix_runs_candidate; CREATE INDEX ix_runs_candidate ON public.runs (a, b)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_raw_sql_drop_index_without_recreation_is_still_a_contraction(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_drop.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP INDEX ix_runs_candidate')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert "execute" in violations[0].operation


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


def test_expand_check_helper_rejects_non_matching_replacements(tmp_path: Path) -> None:
    path = _write(tmp_path, "annotated.py", "# migration-gate: expand-check\n")
    annotated = {"filename": str(path), "lineno": 1}
    create_valid = _op("create_check_constraint", "ck_t", "t", "x IN ('a')", postgresql_not_valid=True)
    validate = _op("execute", "ALTER TABLE t VALIDATE CONSTRAINT ck_t")
    assert not gate._is_expand_check_replacement(_op("rename_table", "t", **annotated), [create_valid, validate], {})
    assert not gate._is_expand_check_replacement(_op("drop_constraint", "ck_t", "t", type_="unique", **annotated), [create_valid, validate], {})
    assert not gate._is_expand_check_replacement(_op("drop_constraint", "ck_t", type_="check", **annotated), [create_valid, validate], {})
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


@pytest.mark.parametrize(
    ("sql", "expected_keyword"),
    [
        ("/* a /* b */ UPDATE */ CREATE INDEX ix_runs ON runs (id)", "CREATE"),
        ("/* a /* b */ UPDATE */ ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id)", "ALTER"),
    ],
    ids=["hides-create-index", "hides-add-primary-key"],
)
def test_data_only_nested_comment_cannot_hide_ddl(tmp_path: Path, sql: str, expected_keyword: str) -> None:
    path = _write(
        tmp_path,
        "nested_data_only.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: data-only\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert f"starts with {expected_keyword!r}" in violations[0].detail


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


def test_raw_sql_nested_comment_before_create_table_is_additive() -> None:
    statements = [
        "/* a /* b */ c */ CREATE TABLE fresh (id int); CREATE INDEX ix ON fresh (id)",
        "/* a /* b */ ; c */ CREATE TABLE other (id int)",
    ]
    assert not gate.classify_raw_sql(statements)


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


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE IF EXISTS existing_table ADD CONSTRAINT pk_runs PRIMARY KEY (id);",
        'ALTER TABLE existing_table ADD CONSTRAINT "pk runs" PRIMARY KEY (id);',
        "ALTER TABLE existing_table ADD CONSTRAINT pk_runs PRIMARY KEY (id), ADD CONSTRAINT ck CHECK (id > 0) NOT VALID;",
        "ALTER TABLE existing_table ADD CONSTRAINT ck CHECK (id > 0) NOT VALID, ADD CONSTRAINT pk_runs PRIMARY KEY (id);",
        "ALTER TABLE existing_table ADD CONSTRAINT u UNIQUE USING INDEX uq_runs, ADD CONSTRAINT pk_runs PRIMARY KEY (id);",
        "ALTER TABLE existing_table ADD CONSTRAINT pk_runs PRIMARY KEY (id), ADD CONSTRAINT u UNIQUE USING INDEX uq_runs;",
    ],
    ids=[
        "if-exists",
        "quoted-constraint-name-with-space",
        "not-valid-second-action",
        "not-valid-first-action",
        "using-index-first-action",
        "using-index-second-action",
    ],
)
def test_raw_sql_constraint_spelling_and_mixed_action_bypasses_are_rejected(sql: str) -> None:
    violations = gate.classify_raw_sql([sql])
    assert len(violations) == 1
    assert violations[0].operation == "add_constraint"
    assert "immediately valid" in violations[0].detail


def test_raw_sql_if_exists_constraint_on_same_statement_created_table_is_allowed() -> None:
    statements = ["CREATE TABLE fresh (id int); ALTER TABLE IF EXISTS fresh ADD CONSTRAINT pk_fresh PRIMARY KEY (id);"]
    assert not gate.classify_raw_sql(statements)


def test_raw_sql_safe_mixed_alter_actions_with_nested_commas_are_allowed() -> None:
    statements = [
        "ALTER TABLE existing_table ADD CONSTRAINT ck CHECK (id > 0, id < 100) NOT VALID, ADD CONSTRAINT ck2 CHECK (id > 0) NOT VALID;",
        'ALTER TABLE existing_table ADD CONSTRAINT "ck, runs" CHECK (id > 0) NOT VALID;',
        "ALTER TABLE existing_table ADD CONSTRAINT u UNIQUE USING INDEX uq_runs, ADD CONSTRAINT u2 UNIQUE USING INDEX uq_runs2;",
    ]
    assert not gate.classify_raw_sql(statements)


def test_raw_sql_empty_alter_table_action_fails_closed() -> None:
    violation = gate._classify_raw_alter_table("", "existing_table", set(), "m.py", "r")
    assert violation is not None
    assert violation.operation == "alter_table"


# ---------------------------------------------------------------------------
# Execute raw SQL CREATE INDEX classification
# ---------------------------------------------------------------------------


def test_execute_non_concurrent_index_on_existing_table_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_index.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_runs_created ON public.runs (created_at)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "runs" in violations[0].detail


def test_execute_unique_index_with_quoted_multiline_sql_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_unique.py",
        "from alembic import op\n\nSQL = '''\nCREATE UNIQUE INDEX IF NOT EXISTS \"ix_runs\"\nON \"public\".\"Runs\" (id)\nWHERE id IS NOT NULL\n'''\n\ndef upgrade():\n    op.execute(SQL)  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "runs" in violations[0].detail


def test_execute_concurrent_index_on_existing_table_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_concurrent.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_extra ON public.runs (id)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_index_on_table_created_in_same_migration_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_new_table.py",
        "import sqlalchemy as sa\nfrom alembic import op\n\ndef upgrade():\n    op.create_table('fresh', sa.Column('id', sa.Integer(), nullable=False))\n    op.execute('CREATE INDEX ix_fresh ON public.fresh (id)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_raw_create_table_then_index_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_create_table.py",
        'from alembic import op\n\ndef upgrade():\n    op.execute(\'CREATE TABLE "public"."Fresh" (id integer); CREATE INDEX ix_fresh ON fresh (id)\')  # migration-gate: additive-sql\n',
    )
    assert not gate.classify_file(path)


def test_execute_raw_create_table_if_not_exists_then_index_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_create_if_not_exists.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE TABLE IF NOT EXISTS runs (id integer); CREATE INDEX ix_runs ON runs (id)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "runs" in violations[0].detail


def test_execute_additive_sql_without_index_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_other.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('GRANT SELECT ON public.t TO app; CREATE POLICY p ON public.t USING (true)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_immediately_valid_constraint_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_bad_constraint.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "add_constraint"
    assert "immediately valid" in violations[0].detail
    assert "runs" in violations[0].detail


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE IF EXISTS runs ADD CONSTRAINT pk_runs PRIMARY KEY (id)",
        'ALTER TABLE runs ADD CONSTRAINT "pk runs" PRIMARY KEY (id)',
        "ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id), ADD CONSTRAINT ck CHECK (id > 0) NOT VALID",
        "ALTER TABLE runs ADD CONSTRAINT ck CHECK (id > 0) NOT VALID, ADD CONSTRAINT pk_runs PRIMARY KEY (id)",
        "ALTER TABLE runs ADD CONSTRAINT u UNIQUE USING INDEX uq_runs, ADD CONSTRAINT pk_runs PRIMARY KEY (id)",
        "ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id), ADD CONSTRAINT u UNIQUE USING INDEX uq_runs",
    ],
    ids=[
        "if-exists",
        "quoted-constraint-name-with-space",
        "not-valid-second-action",
        "not-valid-first-action",
        "using-index-first-action",
        "using-index-second-action",
    ],
)
def test_execute_additive_sql_constraint_spelling_and_mixed_action_bypasses_are_rejected(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_constraint_bypass.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "add_constraint"
    assert "immediately valid" in violations[0].detail


def test_execute_additive_sql_if_exists_constraint_on_created_table_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_new_table_if_exists_constraint.py",
        "import sqlalchemy as sa\nfrom alembic import op\n\ndef upgrade():\n    op.create_table('fresh', sa.Column('id', sa.Integer(), nullable=False))\n    op.execute('ALTER TABLE IF EXISTS fresh ADD CONSTRAINT pk_fresh PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_not_valid_constraint_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_not_valid_constraint.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('ALTER TABLE runs ADD CONSTRAINT ck_runs CHECK (id > 0) NOT VALID')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_constraint_on_created_table_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_new_table_constraint.py",
        "import sqlalchemy as sa\nfrom alembic import op\n\ndef upgrade():\n    op.create_table('fresh', sa.Column('id', sa.Integer(), nullable=False))\n    op.execute('ALTER TABLE fresh ADD CONSTRAINT pk_fresh PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_unresolved_do_block_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_do_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'CREATE INDEX ix_runs ON runs (id)'; END $$;\")  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert "unresolved DO" in violations[0].detail


def test_execute_additive_sql_grant_do_block_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_safe_do_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'GRANT SELECT ON TABLE public.runs TO app'; END $$;\")  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_plain_dml_do_block_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_dml_do_block.py",
        'from alembic import op\n\ndef upgrade():\n    op.execute("DO $$ BEGIN INSERT INTO public.runs (id) VALUES (1) ON CONFLICT (id) DO NOTHING; END $$;")  # migration-gate: additive-sql\n',
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_read_only_diagnostic_do_block_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_read_only_do_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ DECLARE n bigint; BEGIN SELECT count(*) INTO n FROM public.runs; IF n > 0 THEN RAISE EXCEPTION 'runs has rows'; END IF; END $$;\")  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_plain_dml_do_block_with_do_update_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_dml_do_update_block.py",
        'from alembic import op\n\ndef upgrade():\n    op.execute("DO $$ BEGIN INSERT INTO public.runs (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id; END $$;")  # migration-gate: additive-sql\n',
    )
    assert not gate.classify_file(path)


def test_execute_additive_sql_plain_do_block_with_ddl_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_do_hidden_ddl.py",
        'from alembic import op\n\ndef upgrade():\n    op.execute("DO $$ BEGIN CREATE TABLE hidden (id integer); END $$;")  # migration-gate: additive-sql\n',
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert "unresolved DO" in violations[0].detail


@pytest.mark.parametrize(
    "sql",
    [
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; COMMENT ON TABLE public.runs IS 'x'; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; REFRESH MATERIALIZED VIEW public.mv; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; REASSIGN OWNED BY app TO other; END $$;",
        "DO $$ BEGIN SET ROLE other; END $$;",
        "DO $$ BEGIN SET LOCAL ROLE other; END $$;",
        "DO $$ BEGIN SET SESSION ROLE other; END $$;",
        "DO $$ BEGIN SET SESSION AUTHORIZATION other; END $$;",
        "DO $$ BEGIN SET LOCAL SESSION AUTHORIZATION other; END $$;",
        "DO $$ BEGIN LOCK TABLE public.runs IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK public.runs IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK public.runs; END $$;",
        "DO $$ BEGIN LOCK ONLY public.runs; END $$;",
        "DO $$ BEGIN LOCK a, b IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK ONLY a, b IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK public.runs *; END $$;",
        "DO $$ BEGIN LOCK ONLY public.runs *; END $$;",
        "DO $$ BEGIN LOCK ONLY a, ONLY b IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK a, ONLY b IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN LOCK ONLY (a) IN ACCESS EXCLUSIVE MODE; END $$;",
        "DO $$ BEGIN ANALYSE public.runs; END $$;",
        "DO $$ BEGIN IMPORT FOREIGN SCHEMA s FROM SERVER srv INTO public; END $$;",
        "DO $o$ BEGIN DO $i$ BEGIN CREATE INDEX ix_runs ON public.runs (id); END $i$; END $o$;",
    ],
    ids=[
        "dynamic-comment-on",
        "dynamic-refresh-matview",
        "dynamic-reassign-owned",
        "plain-set-role",
        "plain-set-local-role",
        "plain-set-session-role",
        "plain-set-session-authorization",
        "plain-set-local-session-authorization",
        "plain-lock-table",
        "plain-lock-no-table",
        "plain-lock-bare",
        "plain-lock-only",
        "plain-lock-multi-table",
        "plain-lock-only-multi-table",
        "plain-lock-star",
        "plain-lock-only-star",
        "plain-lock-only-per-element",
        "plain-lock-mixed-only",
        "plain-lock-only-parenthesized",
        "plain-analyse",
        "plain-import-foreign-schema",
        "nested-do-hidden-index",
    ],
)
def test_execute_additive_sql_do_block_with_forbidden_code_is_rejected(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_do_forbidden_code.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert "unresolved DO" in violations[0].detail


def test_execute_additive_sql_role_guarded_grant_do_block_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_role_guarded_do_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app') THEN EXECUTE 'GRANT SELECT ON TABLE public.runs TO app'; END IF; END $$;\")  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


@pytest.mark.parametrize(
    "sql",
    [
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON runs TO app; CREATE INDEX ix_runs ON runs (id)'; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON runs TO app; ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id)'; END $$;",
        "DO $$ BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app; CREATE INDEX ix_runs ON runs (id)'; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON runs TO app; INSERT INTO runs VALUES (1)'; END $$;",
        "DO $$ BEGIN EXECUTE $q$GRANT SELECT ON runs TO app; CREATE INDEX ix_runs ON runs (id)$q$; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON runs TO app' || '; CREATE INDEX ix_runs ON runs (id)'; END $$;",
        "DO $$ BEGIN EXECUTE 'GRANT SELECT ON runs TO app' USING 1; END $$;",
        "DO $$ BEGIN EXECUTE E'GRANT SELECT ON runs TO app; CREATE INDEX ix_runs ON runs (id)'; END $$;",
    ],
    ids=[
        "grant-prefix-index",
        "grant-prefix-constraint",
        "owner-to-prefix-index",
        "grant-prefix-insert",
        "dollar-quoted-multi-statement",
        "concatenation-after-literal",
        "using-clause-after-literal",
        "escape-string-multi-statement",
    ],
)
def test_execute_additive_sql_do_block_rejects_multi_statement_literals(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_do_bypass.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert "unresolved DO" in violations[0].detail


@pytest.mark.parametrize(
    "sql",
    [
        "DO E'BEGIN \\x43REATE TABLE evil (id int); END';",
        "DO $$ BEGIN EXECUTE E'GRANT SELECT ON TABLE public.runs TO app \\x3b DROP TABLE public.runs'; END $$;",
        "DO E'BEGIN \\103REATE TABLE evil (id int); END';",
        "DO $$ BEGIN EXECUTE E'GRANT SELECT ON TABLE public.runs TO app \\073 DROP TABLE public.runs'; END $$;",
        "DO E'BEGIN \\u0043REATE TABLE evil (id int); END';",
        "DO E'BEGIN \\U00000043REATE TABLE evil (id int); END';",
    ],
    ids=[
        "hex-escape-do-body",
        "hex-escape-execute-literal",
        "octal-escape-do-body",
        "octal-escape-execute-literal",
        "unicode-escape-do-body",
        "long-unicode-escape-do-body",
    ],
)
def test_execute_additive_sql_do_block_decodes_escape_strings_before_classifying(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_do_escape_bypass.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert "unresolved DO" in violations[0].detail or "contraction token" in violations[0].detail


def test_bind_execute_additive_sql_unresolved_do_block_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_bind_do_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.get_bind().execute(\"DO $$ BEGIN EXECUTE 'CREATE INDEX ix_runs ON runs (id)'; END $$;\")  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "bind.execute"
    assert "unresolved DO" in violations[0].detail


def test_execute_additive_sql_top_level_execute_block_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_execute_block.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"EXECUTE 'CREATE INDEX ix_runs ON runs (id)'\")  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert "unresolved EXECUTE" in violations[0].detail


def test_data_only_and_unannotated_do_blocks_stay_fail_closed(tmp_path: Path) -> None:
    data_only = _write(
        tmp_path,
        "do_data_only.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'GRANT SELECT ON TABLE public.runs TO app'; END $$;\")  # migration-gate: data-only\n",
    )
    unannotated = _write(
        tmp_path,
        "do_unannotated.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'GRANT SELECT ON TABLE public.runs TO app'; END $$;\")\n",
    )
    assert gate.classify_file(data_only)
    assert gate.classify_file(unannotated)


def test_execute_index_with_unresolvable_target_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_incomplete.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_incomplete')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "could not resolve" in violations[0].detail


@pytest.mark.parametrize(
    "sql",
    [
        "-- index for reconcile\nCREATE INDEX ix_runs ON runs (id)",
        "/* idx */ CREATE INDEX ix_runs ON runs (id)",
        "CREATE /* c */ INDEX ix_runs ON runs (id)",
        "CREATE -- c\nINDEX ix_runs ON runs (id)",
        "GRANT SELECT ON t TO app; -- c\nCREATE INDEX ix_runs ON runs (id)",
        "CREATE /* a /* b */ c */ INDEX ix_runs ON runs (id)",
        "/* a /* b */ c */ CREATE INDEX ix_runs ON runs (id)",
        "GRANT SELECT ON t TO app; /* a /* b */ c */ CREATE INDEX ix_runs ON runs (id)",
        "/* a /* b */ ; c */ CREATE INDEX ix_runs ON runs (id)",
    ],
    ids=[
        "leading-line",
        "leading-block",
        "between-create-index",
        "line-between-create-index",
        "batch-leading-comment",
        "nested-between-create-index",
        "nested-leading-block",
        "nested-batch-leading",
        "nested-semicolon",
    ],
)
def test_execute_sql_comments_cannot_hide_a_blocking_index(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "commented_index.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "runs" in violations[0].detail


def test_execute_bare_create_index_fails_closed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "bare_index.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"


def test_strip_sql_comments_preserves_quoted_text_and_drops_comment_tails() -> None:
    quoted = "CREATE INDEX ix ON t (id) WHERE note = '--not a comment' AND x = 'it''s' AND y = $$/*still*/$$"
    assert gate._strip_sql_comments(quoted) == quoted
    assert gate._strip_sql_comments("SELECT 1 -- trailing") == "SELECT 1 "
    assert gate._strip_sql_comments("SELECT 1 /* open") == "SELECT 1 "
    assert gate._strip_sql_comments("SELECT 1 /* a /* b */") == "SELECT 1 "
    assert gate._strip_sql_comments("SELECT 1 /* a /* b */ c */") == "SELECT 1  "
    assert gate._strip_sql_comments("SELECT $x$ open") == "SELECT $x$ open"
    assert gate._strip_sql_comments("SELECT 'open") == "SELECT 'open"


def test_strip_sql_comments_preserves_escape_string_literals() -> None:
    escaped = "SELECT E'it\\'s -- not comment' -- tail"
    assert gate._strip_sql_comments(escaped) == "SELECT E'it\\'s -- not comment' "
    doubled = "SELECT E'it''s -- not comment' -- tail"
    assert gate._strip_sql_comments(doubled) == "SELECT E'it''s -- not comment' "
    assert gate._strip_sql_comments("SELECT E'a\\'b /* not comment */' /* tail */") == "SELECT E'a\\'b /* not comment */'  "
    assert gate._strip_sql_comments("SELECT E x") == "SELECT E x"
    assert gate._strip_sql_comments("SELECT E'abc\\") == "SELECT E'abc\\"


def test_split_sql_statements_preserves_escape_string_literals() -> None:
    sql = "UPDATE t SET note = E'it\\'s; -- not split' -- tail\n; SELECT 1"
    statements = gate._split_sql_statements(sql)
    assert len(statements) == 2
    assert "E'it\\'s; -- not split'" in statements[0]
    assert statements[1].strip() == "SELECT 1"
    doubled = "UPDATE t SET note = E'it''s;still'; SELECT 2"
    statements = gate._split_sql_statements(doubled)
    assert len(statements) == 2
    assert "E'it''s;still'" in statements[0]
    assert statements[1].strip() == "SELECT 2"
    non_literal = gate._split_sql_statements("SELECT E x; SELECT 3")
    assert len(non_literal) == 2
    trailing_backslash = gate._split_sql_statements("SELECT E'abc\\")
    assert len(trailing_backslash) == 1


def test_escape_string_helpers_cover_boundary_cases() -> None:
    assert not gate._is_escape_string_start("x'", 0)
    assert not gate._is_escape_string_start("E", 0)
    assert gate._is_escape_string_start("E'", 0)
    assert gate._is_escape_string_start(" E'", 1)
    assert not gate._is_escape_string_start("aE'", 1)
    assert gate._read_quoted_content("", 0) is None
    content, next_index = gate._read_quoted_content("E'it\\'s' rest", 0)
    assert content == "it's"
    assert next_index == len("E'it\\'s'")
    doubled_content, _ = gate._read_quoted_content("'it''s'", 0)
    assert doubled_content == "it's"
    assert gate._read_quoted_content("'abc", 0) is None
    assert gate._read_quoted_content("$$abc", 0) is None
    assert gate._read_quoted_content("abc", 0) is None
    assert gate._read_quoted_content("E'abc\\", 0) is None


def test_read_quoted_content_decodes_postgres_escape_sequences() -> None:
    escaped = "E'a\\nb\\tc\\rd\\be\\ff\\\\g\\'h' rest"
    content, next_index = gate._read_quoted_content(escaped, 0)
    assert content == "a\nb\tc\rd\be\ff\\g'h"
    assert next_index == len("E'a\\nb\\tc\\rd\\be\\ff\\\\g\\'h'")
    numeric = "E'\\x41\\x4\\101\\1\\777\\12A'"
    assert gate._read_quoted_content(numeric, 0) == (
        "A" + chr(4) + "A" + chr(1) + chr(255) + chr(10) + "A",
        len(numeric),
    )
    unicode_literals = "E'\\U0001F600\\u00e9'"
    assert gate._read_quoted_content(unicode_literals, 0) == ("\U0001f600\u00e9", len(unicode_literals))


def test_decode_escape_sequence_falls_back_on_malformed_escapes() -> None:
    malformed = "E'\\xG\\x4G\\u12\\uD800\\U00110000\\q'"
    assert gate._read_quoted_content(malformed, 0) == (
        "xG" + chr(4) + "Gu12uD800U00110000q",
        len(malformed),
    )
    assert gate._decode_escape_sequence("\\", 0) == ("", 1)


def test_skip_double_quoted_identifier_handles_doubled_quotes_and_unterminated() -> None:
    assert gate._skip_double_quoted_identifier('"a""b" rest', 0) == 6
    assert gate._skip_double_quoted_identifier('"abc', 0) == 4
    assert gate._skip_double_quoted_identifier('"', 0) == 1


def test_do_body_literal_end_returns_next_index_for_bare_dollar() -> None:
    assert gate._do_body_literal_end("$x", 0) == 1


def test_blank_sql_literals_handles_unterminated_literal_and_doubled_identifier() -> None:
    assert gate._blank_sql_literals("x <> 'unterminated") == "x <>  "
    assert gate._blank_sql_literals('CHECK (a <> "q""x")') == "CHECK (a <>  )"


def test_consume_do_body_execute_returns_none_when_literal_is_missing() -> None:
    assert gate._consume_do_body_execute("EXECUTE", 7) is None
    assert gate._consume_do_body_execute("EXECUTE   ", 7) is None


def test_is_nested_do_statement_requires_a_body_literal() -> None:
    assert gate._is_nested_do_statement("DO", 2) is False
    assert gate._is_nested_do_statement("DO LANGUAGE plpgsql", 2) is False
    assert gate._is_nested_do_statement("DO $$BEGIN NULL; END$$", 2) is True
    assert gate._is_nested_do_statement("DO LANGUAGE plpgsql $i$BEGIN NULL; END$i$", 2) is True


def test_scan_do_body_code_returns_none_for_unterminated_literal() -> None:
    assert gate._scan_do_body_code("BEGIN SELECT 'unterminated") is None
    assert gate._scan_do_body_code('BEGIN RAISE NOTICE "a""b"; END') == ("BEGIN RAISE NOTICE  _q_ ; END", False)
    assert gate._scan_do_body_code("BEGIN SELECT $x; END") == ("BEGIN SELECT  x; END", False)


def test_extract_do_body_handles_forms_and_failures() -> None:
    assert gate._extract_do_body("SELECT 1") is None
    assert gate._extract_do_body("DO") is None
    assert gate._extract_do_body("DO 123") is None
    assert gate._extract_do_body("DO 'unterminated") is None
    assert gate._extract_do_body("DO $$BEGIN NULL; END$$") == "BEGIN NULL; END"
    assert gate._extract_do_body("DO LANGUAGE plpgsql $$BEGIN NULL; END$$") == "BEGIN NULL; END"
    assert gate._extract_do_body("DO E'BEGIN NULL; END'") == "BEGIN NULL; END"


def test_do_body_resolution_handles_safe_and_unresolved_forms() -> None:
    assert gate._do_body_is_resolvable_additive("BEGIN NULL; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE some_var; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'unterminated; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a'; DROP TABLE t; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a; CREATE INDEX ix ON t (id)'; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a' || '; CREATE INDEX ix ON t (id)'; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a' USING 1; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a' END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a'; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a' ; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a'")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'ALTER TABLE t OWNER TO r'; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE r IN SCHEMA public GRANT SELECT ON TABLES TO a'; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE $q$GRANT SELECT ON t TO a$q$; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE E'GRANT SELECT ON t TO a'; END")
    assert gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'GRANT SELECT ON t TO a'; EXECUTE 'REVOKE SELECT ON t FROM a'; END")


@pytest.mark.parametrize(
    "body",
    [
        "BEGIN INSERT INTO public.t (id) VALUES (1) ON CONFLICT (id) DO NOTHING; END",
        "BEGIN FOR rec IN SELECT id FROM public.t LOOP UPDATE public.t SET x = 1 WHERE id = rec.id; END LOOP; END",
        "BEGIN SELECT count(*) INTO n FROM public.t; IF n > 0 THEN RAISE EXCEPTION 't has rows'; END IF; END",
        "BEGIN RAISE EXCEPTION 'CREATE TABLE x; ALTER TABLE y; DROP TABLE z'; END",
        "BEGIN RAISE NOTICE E'EXECUTE ''DROP TABLE t'''; END",
        "BEGIN RAISE NOTICE $$CREATE TABLE hidden$$; END",
        "BEGIN -- CREATE TABLE x\n    /* ALTER TABLE y */ NULL; END",
        "BEGIN EXECUTE 'GRANT SELECT ON t TO a'; RAISE NOTICE $$DO $i$ BEGIN CREATE INDEX ix ON t (id); END $i$;$$; END",
        "BEGIN SELECT lock FROM public.t; END",
        "BEGIN SELECT lock, x FROM public.t; END",
        "BEGIN SELECT lock; END",
        "BEGIN UPDATE public.t SET lock = false WHERE lock IS TRUE; END",
        "BEGIN SELECT id FROM public.t WHERE lock IN (1, 2); END",
        'BEGIN SELECT "LOCK TABLE" FROM public.t; END',
    ],
    ids=[
        "insert-on-conflict",
        "dml-loop",
        "read-only-diagnostic",
        "keyword-in-single-quoted-literal",
        "keyword-in-escape-literal",
        "keyword-in-dollar-quoted-literal",
        "keyword-in-comments",
        "nested-do-text-in-dollar-literal",
        "column-named-lock-is-not-a-lock-command",
        "lock-column-in-select-list-is-not-a-lock-command",
        "bare-lock-column-read-is-not-a-lock-command",
        "lock-column-in-update-is-not-a-lock-command",
        "lock-column-in-where-is-not-a-lock-command",
        "quoted-identifier-named-lock-table-is-not-a-lock-command",
    ],
)
def test_do_body_plain_dml_and_read_only_bodies_are_resolvable(body: str) -> None:
    assert gate._do_body_is_resolvable_additive(body)


@pytest.mark.parametrize(
    "body",
    [
        "BEGIN CREATE TABLE x (id integer); END",
        "BEGIN ALTER TABLE public.t ADD COLUMN x integer; END",
        "BEGIN DROP TABLE public.t; END",
        "BEGIN TRUNCATE public.t; END",
        "BEGIN RENAME TABLE a TO b; END",
        "BEGIN GRANT SELECT ON public.t TO app; END",
        "BEGIN REVOKE SELECT ON public.t FROM app; END",
        "BEGIN COPY public.t TO '/tmp/t.csv'; END",
        "BEGIN INSERT INTO public.log VALUES ('ok'); ALTER TABLE public.t DROP COLUMN c; END",
        "LOCK public.runs IN ACCESS EXCLUSIVE MODE;",
        "  LOCK ONLY a, ONLY b IN ACCESS EXCLUSIVE MODE;",
    ],
    ids=[
        "create",
        "alter",
        "drop",
        "truncate",
        "rename",
        "grant",
        "revoke",
        "copy",
        "ddl-after-dml",
        "lock-body-start",
        "lock-body-start-leading-whitespace",
    ],
)
def test_do_body_with_forbidden_operation_without_execute_is_rejected(body: str) -> None:
    assert not gate._do_body_is_resolvable_additive(body)


@pytest.mark.parametrize(
    "body",
    [
        "BEGIN REASSIGN OWNED BY app TO other; END",
        "BEGIN SET ROLE other; END",
        "BEGIN SET LOCAL ROLE other; END",
        "BEGIN SET SESSION ROLE other; END",
        "BEGIN SET SESSION AUTHORIZATION other; END",
        "BEGIN SET LOCAL SESSION AUTHORIZATION other; END",
        "BEGIN RESET ROLE; END",
        "BEGIN RESET SESSION AUTHORIZATION; END",
        "BEGIN CLUSTER public.runs; END",
        "BEGIN LOCK TABLE public.runs IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK public.runs IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK public.runs; END",
        "BEGIN LOCK ONLY public.runs; END",
        "BEGIN LOCK TABLE ONLY public.runs; END",
        'BEGIN LOCK "public"."runs"; END',
        "BEGIN LOCK a, b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK ONLY a, b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK public.runs *; END",
        "BEGIN LOCK ONLY public.runs *; END",
        "BEGIN LOCK ONLY a, ONLY b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK a, ONLY b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK ONLY (a) IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN LOCK ONLY (public.a), ONLY b * IN SHARE MODE; END",
        "BEGIN LOCK a, ONLY (b) * IN SHARE ROW EXCLUSIVE MODE NOWAIT; END",
        "BEGIN SELECT 1; LOCK ONLY a; END",
        "BEGIN IF true THEN LOCK ONLY a; END IF; END",
        "BEGIN IF true THEN NULL; ELSE LOCK ONLY (a); END IF; END",
        "BEGIN LOOP LOCK a, ONLY b; EXIT; END LOOP; END",
        "BEGIN NULL; EXCEPTION WHEN others THEN LOCK a; END",
        "BEGIN ANALYSE public.runs; END",
        "BEGIN IMPORT FOREIGN SCHEMA s FROM SERVER srv INTO public; END",
        "BEGIN DO $i$ BEGIN CREATE INDEX ix_runs ON public.runs (id); END $i$; END",
        "BEGIN DO LANGUAGE plpgsql $i$ BEGIN CREATE INDEX ix_runs ON public.runs (id); END $i$; END",
        "BEGIN ANALYZE public.runs; END",
        "BEGIN LOAD 'auto_explain'; END",
        "BEGIN VACUUM public.runs; END",
        "BEGIN REINDEX TABLE public.runs; END",
        "BEGIN CALL public.evil(); END",
        "BEGIN COMMENT ON TABLE public.runs IS 'x'; END",
        "BEGIN SECURITY LABEL ON TABLE public.runs IS 'x'; END",
        "BEGIN REFRESH MATERIALIZED VIEW public.mv; END",
    ],
    ids=[
        "reassign-owned",
        "set-role",
        "set-local-role",
        "set-session-role",
        "set-session-authorization",
        "set-local-session-authorization",
        "reset-role",
        "reset-session-authorization",
        "cluster",
        "lock-table",
        "lock-no-table",
        "lock-bare",
        "lock-only",
        "lock-table-only",
        "lock-quoted-identifiers",
        "lock-multi-table",
        "lock-only-multi-table",
        "lock-star",
        "lock-only-star",
        "lock-only-per-element",
        "lock-mixed-only",
        "lock-only-parenthesized",
        "lock-only-parenthesized-list",
        "lock-mixed-only-parenthesized",
        "lock-after-semicolon",
        "lock-after-then",
        "lock-after-else",
        "lock-after-loop",
        "lock-after-exception",
        "analyse",
        "import-foreign-schema",
        "nested-do",
        "nested-do-language",
        "analyze",
        "load",
        "vacuum",
        "reindex",
        "call",
        "comment-on",
        "security-label",
        "refresh-materialized-view",
    ],
)
def test_do_body_rejects_ddl_dcl_and_utility_operations_in_code(body: str) -> None:
    assert not gate._do_body_is_resolvable_additive(body)


@pytest.mark.parametrize(
    "body",
    [
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; COMMENT ON TABLE public.runs IS 'x'; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; SECURITY LABEL ON TABLE public.runs IS 'x'; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; REFRESH MATERIALIZED VIEW public.mv; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; CALL public.evil(); END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; REASSIGN OWNED BY app TO other; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; SET ROLE other; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; SET SESSION AUTHORIZATION other; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; RESET ROLE; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; CLUSTER public.runs; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; LOCK TABLE public.runs IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; LOCK a, b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; LOCK ONLY a, ONLY b IN ACCESS EXCLUSIVE MODE; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; ANALYZE public.runs; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; ANALYSE public.runs; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; LOAD 'auto_explain'; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; VACUUM public.runs; END",
        "BEGIN EXECUTE 'GRANT SELECT ON public.runs TO app'; REINDEX TABLE public.runs; END",
    ],
    ids=[
        "comment-on",
        "security-label",
        "refresh-materialized-view",
        "call",
        "reassign-owned",
        "set-role",
        "set-session-authorization",
        "reset-role",
        "cluster",
        "lock-table",
        "lock-multi-table",
        "lock-only-per-element",
        "analyze",
        "analyse",
        "load",
        "vacuum",
        "reindex",
    ],
)
def test_do_body_with_safe_execute_rejects_forbidden_operations_in_code(body: str) -> None:
    assert not gate._do_body_is_resolvable_additive(body)


def test_do_body_with_safe_execute_allows_forbidden_keywords_in_literals_and_comments() -> None:
    body = "BEGIN EXECUTE 'GRANT SELECT ON t TO a'; RAISE NOTICE 'COMMENT ON TABLE t; LOCK TABLE t'; -- CALL x\n END"
    assert gate._do_body_is_resolvable_additive(body)


def test_safe_execute_statement_requires_one_anchored_statement() -> None:
    assert not gate._safe_execute_statement("   ")
    assert not gate._safe_execute_statement("GRANT SELECT ON t TO a;")
    assert not gate._safe_execute_statement("GRANT SELECT ON t TO a; DROP TABLE t")
    assert not gate._safe_execute_statement("CREATE INDEX ix ON t (id)")
    assert not gate._safe_execute_statement("ALTER TABLE t RENAME TO u")
    assert gate._safe_execute_statement("GRANT SELECT ON t TO a")
    assert gate._safe_execute_statement("REVOKE SELECT ON t FROM a")
    assert gate._safe_execute_statement("ALTER TABLE t OWNER TO r")
    assert gate._safe_execute_statement("ALTER DEFAULT PRIVILEGES FOR ROLE r IN SCHEMA public GRANT SELECT ON TABLES TO a")
    assert gate._safe_execute_statement("/* lead */ GRANT SELECT ON t TO a")


def test_split_alter_table_actions_keeps_quoted_and_nested_commas() -> None:
    actions = gate._split_alter_table_actions("ADD CONSTRAINT c CHECK (a IN (1, 2)) NOT VALID, ALTER COLUMN \"a,b\" SET DEFAULT E'x,y', ALTER COLUMN c SET DEFAULT $$p,q$$")
    assert len(actions) == 3
    assert actions[0] == "ADD CONSTRAINT c CHECK (a IN (1, 2)) NOT VALID"
    assert actions[1] == "ALTER COLUMN \"a,b\" SET DEFAULT E'x,y'"
    assert actions[2] == "ALTER COLUMN c SET DEFAULT $$p,q$$"
    assert not gate._split_alter_table_actions("  ")


def test_raw_blocking_constraint_handles_multiple_and_non_table_alters() -> None:
    assert gate._raw_blocking_constraint("ALTER INDEX ix SET (fillfactor = 90)", set()) == (False, None)
    assert gate._raw_blocking_constraint("ALTER TABLE runs ADD CONSTRAINT u UNIQUE USING INDEX uq", set()) == (False, None)
    assert gate._raw_blocking_constraint("ALTER TABLE IF EXISTS runs ADD CONSTRAINT pk PRIMARY KEY (id)", set()) == (True, "runs")
    assert gate._raw_blocking_constraint('ALTER TABLE runs ADD CONSTRAINT "pk runs" PRIMARY KEY (id)', set()) == (True, "runs")
    assert gate._raw_blocking_constraint(
        "ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id), ADD CONSTRAINT ck CHECK (id > 0) NOT VALID",
        set(),
    ) == (True, "runs")
    assert gate._raw_blocking_constraint("CREATE TABLE fresh (id int); ALTER TABLE fresh ADD CONSTRAINT pk PRIMARY KEY (id)", set()) == (False, None)
    assert gate._raw_blocking_constraint(
        "ALTER TABLE runs ADD CONSTRAINT ck CHECK (id > 0) NOT VALID, ADD CONSTRAINT pk PRIMARY KEY (id)",
        set(),
    ) == (True, "runs")
    found_fresh, table_fresh = gate._raw_blocking_constraint(
        "CREATE TABLE IF NOT EXISTS fresh (id int); ALTER TABLE fresh ADD CONSTRAINT pk PRIMARY KEY (id)",
        set(),
    )
    assert found_fresh
    assert table_fresh == "fresh"
    assert gate._raw_blocking_constraint("ALTER TABLE fresh ADD CONSTRAINT pk PRIMARY KEY (id)", {"fresh"}) == (False, None)
    found_multiple, table_multiple = gate._raw_blocking_constraint(
        "ALTER TABLE alpha ADD CONSTRAINT c1 CHECK (x > 0); ALTER TABLE beta ADD CONSTRAINT c2 CHECK (y > 0)",
        set(),
    )
    assert found_multiple
    assert table_multiple == "alpha"


def test_quoted_identifier_with_hyphen_does_not_match_a_created_table_prefix(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "quoted_hyphen.py",
        "from alembic import op\nimport sqlalchemy as sa\n\ndef upgrade():\n    op.create_table('runs', sa.Column('id', sa.Integer(), nullable=False))\n    op.execute('CREATE INDEX ix_runs_v2 ON \"runs-v2\" (id)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "runs-v2" in violations[0].detail


def test_quoted_hyphen_table_created_in_same_migration_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "quoted_hyphen_new.py",
        'from alembic import op\n\ndef upgrade():\n    op.execute(\'CREATE TABLE "runs-v2" (id integer); CREATE INDEX ix_runs_v2 ON "runs-v2" (id)\')  # migration-gate: additive-sql\n',
    )
    assert not gate.classify_file(path)


def test_execute_annotation_on_the_comment_block_above_is_accepted(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "comment_block.py",
        "from alembic import op\n\ndef upgrade():\n    # migration-gate: additive-sql\n    # validated separately after the NOT VALID add\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')\n",
    )
    assert not gate.classify_file(path)


def test_declared_acceptance_is_required_for_raw_blocking_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ok.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_runs ON runs (id)')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {})
    rejected = gate.classify_file(path)
    assert len(rejected) == 1
    assert rejected[0].operation == "create_index"
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"accepted_ok": "runs is small and the partial build is fast"})
    assert not gate.classify_file(path)


def test_declared_acceptance_applies_to_op_create_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ops.py",
        "from alembic import op\n\ndef upgrade():\n    op.create_index('ix_runs', 'runs', ['id'])\n",
    )
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"accepted_ops": "runs is small and the partial build is fast"})
    assert not gate.classify_file(path)


def test_unaccepted_op_create_index_is_rejected_on_existing_table(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "rejected_ops.py",
        "from alembic import op\n\ndef upgrade():\n    op.create_index('ix_runs', 'runs', ['id'])\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"


def test_accepted_revision_cannot_pass_a_malformed_op_create_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"malformed_ops": "runs is small and the partial build is fast"})
    path = _write(
        tmp_path,
        "malformed_ops.py",
        "from alembic import op\n\ndef upgrade():\n    op.create_index('ix_runs')\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"
    assert "no resolvable table name" in violations[0].detail


def test_declared_acceptance_with_a_short_rationale_is_not_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"accepted_short": "small"})
    path = _write(
        tmp_path,
        "accepted_short.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_runs ON runs (id)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "create_index"


def test_acceptance_rationale_lookup_returns_none_when_missing_or_short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"short": "tiny", "ok": "a justified plain build"})
    assert acceptances.blocking_index_acceptance_rationale("missing") is None
    assert acceptances.blocking_index_acceptance_rationale("short") is None
    assert acceptances.blocking_index_acceptance_rationale("ok") == "a justified plain build"


def test_declared_constraint_replacement_acceptance_requires_a_same_name_recreate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck": "atomic widening of ck_t to accept loop"})
    assert not gate.classify_file(path)


def test_declared_constraint_replacement_rejects_a_different_constraint_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_other_name.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_old', 't', type_='check')\n    op.create_check_constraint('ck_new', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_new')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_other_name": "atomic widening declared for another constraint"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_does_not_waive_a_bare_drop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_bare_drop.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_bare_drop": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_rejects_a_missing_validate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_no_validate.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_no_validate": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_rejects_a_validate_for_another_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_wrong_validate.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_other')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_wrong_validate": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_rejects_a_unique_constraint_of_another_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_unique_other_table.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n    op.create_unique_constraint('ck_t', 'other', ['x'], postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_unique_other_table": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_rejects_a_non_check_drop_of_the_same_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_non_check_drop.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='foreignkey')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_non_check_drop": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_declared_constraint_replacement_rejects_a_drop_without_a_check_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(
        tmp_path,
        "accepted_ck_untyped_drop.py",
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')  # migration-gate: additive-sql\n",
    )
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted_ck_untyped_drop": "atomic widening of ck_t to accept loop"})
    assert [violation.operation for violation in gate.classify_file(path)] == ["drop_constraint"]


def test_constraint_name_helpers_handle_kwargs_and_non_string_names() -> None:
    ops = [
        _op("create_check_constraint", constraint_name='"public"."CK_New"', table_name='"Public"."T"'),
        _op("create_unique_constraint", "ck_u", "t"),
        _op("create_check_constraint", 123, "t"),
        _op("create_check_constraint", "ck_t", ""),
        _op("create_check_constraint", "ck_t"),
        _op("drop_constraint", constraint_name="ck_old", table_name='"public"."T"', type_="check"),
        _op("drop_constraint", 123, "t", "check"),
        _op("drop_constraint", "ck_fk", "t", type_="foreignkey"),
        _op("drop_constraint", "ck_missing_type", "t"),
        _op("drop_column", "ck_t", "t"),
        _op("drop_constraint", "ck_pos_check", "t", "check"),
    ]
    assert gate._recreated_check_constraints(ops) == {("t", "ck_new")}
    assert gate._dropped_constraint(ops[5]) == ("t", "ck_old")
    assert gate._dropped_constraint(ops[6]) is None
    assert gate._dropped_constraint(ops[7]) is None
    assert gate._dropped_constraint(ops[8]) is None
    assert gate._dropped_constraint(ops[9]) is None
    assert gate._dropped_constraint(ops[10]) == ("t", "ck_pos_check")
    assert gate._validated_constraints(
        [
            _op("execute", "ALTER TABLE public.t VALIDATE CONSTRAINT ck_t;"),
            _op("execute", "SELECT 1"),
            _op("create_check_constraint", "ck_t", "t"),
        ]
    ) == {("t", "ck_t")}


def test_constraint_replacement_acceptance_rationale_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"short": "tiny", "ok": "a justified atomic widening"})
    assert acceptances.constraint_replacement_acceptance_rationale("missing") is None
    assert acceptances.constraint_replacement_acceptance_rationale("short") is None
    assert acceptances.constraint_replacement_acceptance_rationale("ok") == "a justified atomic widening"


def test_declared_acceptance_does_not_waive_contraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"accepted_drop": "runs is small and the partial build is fast"})
    path = _write(
        tmp_path,
        "accepted_drop.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP INDEX ix_old')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert "DROP INDEX" in violations[0].detail


def test_created_table_normalisation_applies_to_structured_operations() -> None:
    created = _op("create_table", '"Public"."Fresh"')
    assert not gate.classify_ops([created, _op("create_index", "ix", "public.fresh", ["id"])], "r")
    assert not gate.classify_ops([created, _op("create_unique_constraint", "u", "public.fresh", ["id"])], "r")
    column = SimpleNamespace(nullable=False, server_default=None)
    assert not gate.classify_ops([created, _op("add_column", "public.fresh", column)], "r")


def test_operations_without_a_table_name_are_not_treated_as_created() -> None:
    column = SimpleNamespace(nullable=False, server_default=None)
    assert gate.classify_ops([_op("create_index")], "r")[0].operation == "create_index"
    assert gate.classify_ops([_op("create_unique_constraint")], "r")[0].operation == "create_unique_constraint"
    assert gate.classify_ops([_op("add_column", None, column)], "r")[0].operation == "add_column"


VERSIONS = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"


@pytest.mark.parametrize(
    "filename",
    [
        "0378_hitl_claims_pending_expiry_redrive.py",
        "0380_pipeline_create_idempotency.py",
        "0384_scim_external_id.py",
        "0386_eval_to_check_rename.py",
        "0393_snapshot_agent_pins.py",
        "0399_farna_agent_schema.py",
        "0408_runs_reconcile_candidate_page_index.py",
    ],
)
def test_existing_accepted_index_migrations_classify_as_additive(filename: str) -> None:
    assert not gate.classify_file(VERSIONS / filename)


@pytest.mark.parametrize(
    "filename",
    [
        "0393_ticket_to_pr_deliveries.py",
        "0399_farna_agent_schema.py",
        "0406_break_glass_function_ownership.py",
        "0412_run_budget_reservations.py",
    ],
)
def test_role_guarded_do_migrations_classify_as_additive(filename: str) -> None:
    assert not gate.classify_file(VERSIONS / filename)


@pytest.mark.parametrize(
    "filename",
    [
        "0395_secret_use_grandfather.py",
        "0413_workspaces.py",
    ],
)
def test_existing_plain_dml_and_read_only_do_migrations_classify_as_additive(filename: str) -> None:
    assert not gate.classify_file(VERSIONS / filename)


_REVISION_RE = re.compile(r'^revision(?:\s*:\s*str)?\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)


def test_acceptance_keys_name_existing_migration_revisions() -> None:
    revisions = set()
    for path in VERSIONS.glob("*.py"):
        match = _REVISION_RE.search(path.read_text(encoding="utf-8"))
        if match:
            revisions.add(match.group(1))
    missing = set(acceptances.BLOCKING_INDEX_ACCEPTANCES) - revisions
    assert not missing
    missing_constraints = set(acceptances.CONSTRAINT_REPLACEMENT_ACCEPTANCES) - revisions
    assert not missing_constraints


def test_recreated_index_names_handles_kwargs_and_non_string_names() -> None:
    ops = [
        _op("create_index", index_name="ix_kwarg"),
        _op("create_index", 123),
        _op("execute", 123),
    ]
    assert gate._recreated_index_names(ops) == {"ix_kwarg"}


def test_dropped_index_name_returns_none_for_other_and_nameless_ops() -> None:
    assert gate._dropped_index_name(_op("create_index", "ix")) is None
    assert gate._dropped_index_name(_op("drop_index")) is None


def test_statement_replaces_recreated_index_handles_empty_and_unmatched_statements() -> None:
    recreated = {"ix_a"}
    assert gate._statement_replaces_recreated_index("", recreated) is True
    assert gate._statement_replaces_recreated_index("-- only a comment", recreated) is True
    assert gate._statement_replaces_recreated_index("DROP INDEX ix_other", recreated) is False
    assert gate._statement_replaces_recreated_index("CREATE INDEX (a) ON t", recreated) is False
    assert gate._statement_replaces_recreated_index("DROP INDEX ix_a", recreated) is True
    assert gate._statement_replaces_recreated_index("CREATE INDEX ix_a ON t (a)", recreated) is True
    assert gate._statement_replaces_recreated_index("CREATE INDEX ix_other ON t (a)", recreated) is False
    assert gate._statement_replaces_recreated_index("ALTER TABLE t ADD COLUMN x int", recreated) is False


def test_execute_only_replaces_indexes_rejects_comment_only_contraction() -> None:
    assert gate._execute_only_replaces_indexes("-- DROP INDEX ix_a", {"ix_a"}) is False


def test_execute_only_replaces_indexes_rejects_non_replacement_shapes() -> None:
    assert gate._execute_only_replaces_indexes("DROP INDEX ix_a", set()) is False
    assert gate._execute_only_replaces_indexes("DROP TABLE t; DROP INDEX ix_a", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("CREATE INDEX ix_a ON t (a)", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("DROP INDEX;", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("DROP INDEX ix_other; CREATE INDEX ix_a ON t (a)", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("DROP INDEX public.ix_a; CREATE INDEX ix_a ON t (a)", {"ix_a"}) is True


def test_drop_constraint_is_still_a_contraction() -> None:
    violations = gate.classify_ops([_op("drop_constraint", "ck_t", "t")], "r")
    assert violations[0].operation == "drop_constraint"


@pytest.mark.parametrize("default", [sa.text("NULL"), sa.text("NULL::text")])
def test_add_not_null_column_with_null_default_on_existing_table_is_rejected(default: sa.TextClause) -> None:
    column = SimpleNamespace(nullable=False, server_default=default)
    violations = gate.classify_ops([_op("add_column", "existing_table", column)], "r")
    assert violations[0].operation == "add_column"
    assert "NULL server default" in violations[0].detail


def test_add_not_null_column_with_string_literal_null_default_on_existing_table_is_allowed() -> None:
    column = SimpleNamespace(nullable=False, server_default=sa.text("'NULL'"))
    assert not gate.classify_ops([_op("add_column", "existing_table", column)], "r")


def test_execute_only_replaces_indexes_rejects_multi_name_drop_list() -> None:
    assert not gate._execute_only_replaces_indexes("DROP INDEX ix_a, ix_b", {"ix_a", "ix_b"})


@pytest.mark.parametrize(
    "sql",
    [
        "DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a); ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id)",
        "DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a); DO $$ BEGIN CREATE TABLE evil (id int); END $$",
        "ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id); DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a)",
        "DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a); CREATE TABLE evil (id int)",
    ],
    ids=[
        "replacement-then-constraint",
        "replacement-then-do",
        "constraint-before-replacement",
        "replacement-then-create-table",
    ],
)
def test_execute_additive_sql_index_replacement_rejects_mixed_statements(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_mixed_replacement.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert "DROP INDEX" in violations[0].detail


def test_execute_additive_sql_pure_same_name_index_replacement_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_pure_replacement.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP INDEX public.ix_a; CREATE UNIQUE INDEX IF NOT EXISTS ix_a ON public.runs (a, b)')  # migration-gate: additive-sql\n",
    )
    assert not gate.classify_file(path)


def test_execute_only_replaces_indexes_requires_pure_index_statements() -> None:
    sql = "DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a)"
    assert gate._execute_only_replaces_indexes(sql, {"ix_a"}) is True
    assert gate._execute_only_replaces_indexes("DROP INDEX ix_a; CREATE INDEX ix_a ON t (a); ALTER TABLE t ADD COLUMN x int", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("DROP INDEX ix_a; CREATE INDEX ix_a ON t (a); DO $$ BEGIN NULL; END $$", {"ix_a"}) is False
    assert gate._execute_only_replaces_indexes("ALTER TABLE t ADD CONSTRAINT pk PRIMARY KEY (id); DROP INDEX ix_a; CREATE INDEX ix_a ON t (a)", {"ix_a"}) is False


@pytest.mark.parametrize(
    ("sql", "needle"),
    [
        ("DO $$ BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, ADD CONSTRAINT pk PRIMARY KEY (id)'; END $$;", "unresolved DO"),
        ("DO $$ BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, ADD COLUMN x int NOT NULL'; END $$;", "unresolved DO"),
        ("DO $$ BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, DROP TABLE other'; END $$;", "DROP TABLE"),
    ],
    ids=["constraint-tail", "not-null-column-tail", "drop-table-tail"],
)
def test_execute_additive_sql_do_owner_to_rejects_extra_actions(tmp_path: Path, sql: str, needle: str) -> None:
    path = _write(
        tmp_path,
        "raw_owner_tail.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
    assert needle in violations[0].detail


def test_do_body_owner_to_rejects_extra_actions_directly() -> None:
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, ADD CONSTRAINT pk PRIMARY KEY (id)'; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, ADD COLUMN x int NOT NULL'; END")
    assert not gate._do_body_is_resolvable_additive("BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, DROP TABLE other'; END")


@pytest.mark.parametrize(
    "statement",
    [
        'ALTER TABLE runs OWNER TO "app role"',
        'ALTER TABLE "public"."runs" OWNER TO "farna_control_migrate"',
        "ALTER TABLE runs OWNER TO CURRENT_USER",
        "ALTER TABLE runs OWNER TO farna_control_migrate",
        "ALTER FUNCTION public.lookup_api_key_org(text) OWNER TO farna_control_migrate",
        "ALTER MATERIALIZED VIEW public.mv OWNER TO app",
    ],
    ids=["quoted-role", "quoted-identifiers", "current-user", "bare-role", "function-signature", "materialized-view"],
)
def test_safe_execute_statement_allows_quoted_owner_forms(statement: str) -> None:
    assert gate._safe_execute_statement(statement)


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'NOT VALID')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'USING INDEX')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> E'NOT VALID')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> $$USING INDEX$$)",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (\"NOT VALID\" <> 'x')",
    ],
    ids=["not-valid-literal", "using-index-literal", "escape-literal", "dollar-literal", "quoted-identifier"],
)
def test_execute_additive_sql_constraint_literals_do_not_bypass_immediate_valid_check(tmp_path: Path, sql: str) -> None:
    path = _write(
        tmp_path,
        "raw_constraint_literal.py",
        f"from alembic import op\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "add_constraint"
    assert "immediately valid" in violations[0].detail


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'NOT VALID')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'USING INDEX')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> E'NOT VALID')",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> $$USING INDEX$$)",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (\"NOT VALID\" <> 'x')",
    ],
)
def test_raw_sql_constraint_literals_do_not_bypass_immediate_valid_check(sql: str) -> None:
    violations = gate.classify_raw_sql([sql])
    assert len(violations) == 1
    assert violations[0].operation == "add_constraint"
    blocking, table = gate._raw_blocking_constraint(sql, set())
    assert blocking
    assert table == "runs"


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'NOT VALID') NOT VALID",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'USING INDEX') NOT VALID",
        "ALTER TABLE runs ADD CONSTRAINT c CHECK (\"note\" <> 'x') NOT VALID",
        "ALTER TABLE runs ADD CONSTRAINT u UNIQUE USING INDEX uq_runs",
    ],
    ids=["actual-not-valid-with-literal", "literal-using-index-with-not-valid", "quoted-identifier-with-not-valid", "actual-using-index"],
)
def test_actual_not_valid_and_using_index_remain_allowed(sql: str) -> None:
    assert not gate.classify_raw_sql([sql])
    assert gate._raw_blocking_constraint(sql, set()) == (False, None)


def test_raw_sql_index_replacement_with_constraint_rejects_constraint(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "raw_mixed_replacement_file.py",
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a); ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
    )
    violations = gate.classify_file(path)
    assert len(violations) == 1
    assert violations[0].operation == "op.execute"
