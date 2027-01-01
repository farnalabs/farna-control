"""Unit coverage for the upgrade-stop policy (FAR-3138).

The record generator and the preflight share this policy; these tests pin each
kind mapping and the annotation-only exclusion directly.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.migration_gate import acceptances, stops
from farna.migration_gate.model import Violation

REPO_ROOT = Path(__file__).resolve().parents[4]
VERSIONS = REPO_ROOT / "backend" / "src" / "farna" / "db" / "migrations" / "versions"


def _violation(operation: str, detail: str = "", lineno: int = 1) -> Violation:
    return Violation(path="m.py", revision="r", operation=operation, detail=detail, remedy="x", lineno=lineno)


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("DROP TABLE t", "drop-table"),
        ("DROP INDEX ix", "drop-index"),
        ("DROP CONSTRAINT c", "drop-constraint"),
        ("DROP POLICY p", "drop-policy"),
        ("RENAME TO x", "rename"),
        ("SET NOT NULL", "set-not-null"),
        ("ALTER COLUMN t TYPE int", "column-type-change"),
        ("TRUNCATE t", "truncate"),
        ("CREATE OR REPLACE VIEW v", "replace-object"),
        ("DROP SEQUENCE s", "drop-object"),
        ("SOMETHING ELSE", "sql-contraction"),
    ],
    ids=["drop-table", "drop-index", "drop-constraint", "drop-policy", "rename", "set-not-null", "column-type", "truncate", "create-or-replace", "drop-other", "unknown"],
)
def test_kind_for_token(token: str, expected: str) -> None:
    assert stops._kind_for_token(token, [], []) == expected


def test_drop_constraint_with_a_recreate_is_a_replacement() -> None:
    assert stops._kind_for_token("DROP CONSTRAINT c", ["ALTER TABLE t ADD CONSTRAINT c CHECK (x)"], []) == "constraint-replacement"


def test_drop_constraint_operation_with_a_recreate_is_a_replacement() -> None:
    op = SimpleNamespace(name="create_check_constraint")
    assert stops._kind_for_operation(_violation("drop_constraint"), [], [op]) == "constraint-replacement"
    assert stops._kind_for_operation(_violation("drop_constraint"), [], []) == "drop-constraint"


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("renames a column; ...", "column-rename"),
        ("changes a column type; ...", "column-type-change"),
        ("sets NOT NULL; ...", "set-not-null"),
        ("alters an existing column; ...", "alter-column"),
    ],
)
def test_kind_for_alter_column_operation(detail: str, expected: str) -> None:
    assert stops._kind_for_operation(_violation("alter_column", detail), [], []) == expected


def test_kind_for_simple_operation_and_unknown() -> None:
    assert stops._kind_for_operation(_violation("drop_table"), [], []) == "drop-table"
    assert stops._kind_for_operation(_violation("something_new"), [], []) == "unresolved"


def test_ordered_kinds_follows_the_canonical_order() -> None:
    assert stops._ordered_kinds(["rename", "drop-table", "rename"]) == ("drop-table", "rename")


def test_has_add_constraint_and_create_policy_from_sql() -> None:
    assert stops._has_add_constraint(["ALTER TABLE t ADD CONSTRAINT c CHECK (x)"], [])
    assert not stops._has_add_constraint(["SELECT 1"], [])
    assert stops._has_create_policy(["CREATE POLICY p ON t"])
    assert not stops._has_create_policy(["SELECT 1"])


def test_sql_texts_skips_non_sql_operations() -> None:
    ops = [
        SimpleNamespace(name="add_column", args=("t",), lineno=1),
        SimpleNamespace(name="execute", args=(), lineno=2),
        SimpleNamespace(name="execute", args=(123,), lineno=3),
        SimpleNamespace(name="execute", args=("SELECT 1",), lineno=4),
    ]
    texts, by_line = stops._sql_texts(ops)
    assert texts == ["SELECT 1"]
    assert by_line == {4: "SELECT 1"}


def test_kind_for_violation_excludes_annotation_only_raw_sql() -> None:
    violation = _violation("op.execute", lineno=9)
    assert stops._kind_for_violation(violation, [], {}, []) == "unresolved"
    assert stops._kind_for_violation(violation, ["UPDATE t SET x = 1"], {9: "UPDATE t SET x = 1"}, []) is None
    assert stops._kind_for_violation(violation, ["DROP TABLE t"], {9: "DROP TABLE t"}, []) == "drop-table"


def test_kind_for_violation_maps_structured_and_unknown_operations() -> None:
    assert stops._kind_for_violation(_violation("drop_index"), [], {}, []) == "drop-index"
    assert stops._kind_for_violation(_violation("mystery"), [], {}, []) == "unresolved"


def test_classify_stop_is_additive_for_a_clean_migration() -> None:
    assert stops.classify_stop(VERSIONS / "0376_run_events.py") is None


@pytest.mark.parametrize(
    "filename",
    ["0395_secret_use_grandfather.py", "0413_workspaces.py"],
    ids=["plain-dml-stamp-do", "read-only-diagnostic-do"],
)
def test_classify_stop_is_additive_for_existing_plain_do_migrations(filename: str) -> None:
    assert stops.classify_stop(VERSIONS / filename) is None


def test_classify_stop_reports_a_recorded_stop() -> None:
    impact = stops.classify_stop(VERSIONS / "0375_eval_collection_pins.py")
    assert impact is not None
    assert "constraint" in impact.kind
    assert impact.revision == "0375_eval_collection_pins"


def test_classify_stop_reports_a_broken_migration_as_unresolved(tmp_path: Path) -> None:
    broken = tmp_path / "broken.py"
    broken.write_text("def upgrade():\n    raise RuntimeError('boom')\n", encoding="utf-8")
    impact = stops.classify_stop(broken)
    assert impact is not None
    assert impact.kind == "unresolved"
    assert impact.revision == "broken"


def test_classify_stop_treats_an_accepted_blocking_index_as_additive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "BLOCKING_INDEX_ACCEPTANCES", {"accepted": "runs is small and the partial build is fast"})
    accepted = tmp_path / "accepted.py"
    accepted.write_text(
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_runs ON runs (id)')  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    assert stops.classify_stop(accepted) is None


def test_classify_stop_treats_an_accepted_constraint_replacement_as_additive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {"accepted": "atomic widening of ck_t to accept loop"})
    accepted = tmp_path / "accepted.py"
    accepted.write_text(
        "from alembic import op\n\ndef upgrade():\n    op.drop_constraint('ck_t', 't', type_='check')\n    op.create_check_constraint('ck_t', 't', 'x IS NOT NULL', postgresql_not_valid=True)\n    op.execute('ALTER TABLE t VALIDATE CONSTRAINT ck_t')  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    assert stops.classify_stop(accepted) is None


def test_classify_stop_records_a_rejected_raw_blocking_index(tmp_path: Path) -> None:
    rejected = tmp_path / "rejected.py"
    rejected.write_text(
        "from alembic import op\n\ndef upgrade():\n    op.execute('CREATE INDEX ix_runs ON runs (id)')  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(rejected)
    assert impact is not None
    assert impact.kind == "blocking-index"


def test_classify_stop_records_an_unannotated_raw_blocking_index() -> None:
    ops = [
        SimpleNamespace(name="execute", args=("CREATE INDEX ix_runs ON runs (id)",), lineno=7, filename="m.py"),
    ]
    impact = stops.classify_stop_from_ops(ops, "r")
    assert impact is not None
    assert impact.kind == "blocking-index"


def test_classify_stop_excludes_an_unannotated_raw_grant() -> None:
    ops = [
        SimpleNamespace(name="execute", args=("GRANT SELECT ON public.runs TO app",), lineno=7, filename="m.py"),
    ]
    assert stops.classify_stop_from_ops(ops, "r") is None


def test_classify_stop_from_ops_maps_data_only_non_index_ddl_to_blocking(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    sql = "/* a /* b */ UPDATE */ ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id)"
    migration.write_text(
        f"from alembic import op\n\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: data-only\n",
        encoding="utf-8",
    )
    ops = [SimpleNamespace(name="execute", args=(sql,), lineno=5, filename=str(migration))]
    impact = stops.classify_stop_from_ops(ops, "r")
    assert impact is not None
    assert impact.kind == "blocking-constraint"


def test_classify_stop_maps_additive_sql_immediate_constraint_to_blocking(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    migration.write_text(
        "from alembic import op\n\n\ndef upgrade():\n    op.execute('ALTER TABLE runs ADD CONSTRAINT pk_runs PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(migration)
    assert impact is not None
    assert impact.kind == "blocking-constraint"


def test_classify_stop_from_ops_maps_data_only_not_null_column_to_blocking_column(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    sql = "ALTER TABLE runs ADD COLUMN extra TEXT NOT NULL"
    migration.write_text(
        f"from alembic import op\n\n\ndef upgrade():\n    op.execute({sql!r})  # migration-gate: data-only\n",
        encoding="utf-8",
    )
    ops = [SimpleNamespace(name="execute", args=(sql,), lineno=5, filename=str(migration))]
    impact = stops.classify_stop_from_ops(ops, "r")
    assert impact is not None
    assert impact.kind == "blocking-column"


def test_classify_stop_records_additive_sql_do_block_as_unresolved(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    migration.write_text(
        "from alembic import op\n\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'CREATE INDEX ix_runs ON runs (id)'; END $$;\")  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(migration)
    assert impact is not None
    assert impact.kind == "unresolved"


def test_kind_for_declared_raw_ddl_maps_resolvable_forms() -> None:
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id)", set()) == "blocking-constraint"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE fresh ADD CONSTRAINT pk PRIMARY KEY (id)", {"fresh"}) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ADD COLUMN x TEXT NOT NULL", set()) == "blocking-column"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE fresh ADD COLUMN x TEXT NOT NULL", {"fresh"}) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ADD COLUMN x TEXT", set()) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ALTER COLUMN x SET NOT NULL", set()) == "set-not-null"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ALTER COLUMN x DROP NOT NULL", set()) == "alter-column"
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ENABLE ROW LEVEL SECURITY", set()) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("ALTER INDEX ix SET (fillfactor = 90)", set()) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("DO $$ BEGIN NULL; END $$", set()) == "unresolved"
    assert stops._kind_for_declared_raw_ddl("GRANT SELECT ON t TO a", set()) == "unresolved"


def test_kind_for_declared_raw_ddl_inspects_every_alter_action() -> None:
    assert stops._kind_for_declared_raw_ddl("ALTER TABLE runs ADD CONSTRAINT c CHECK (x > 0) NOT VALID", set()) == "unresolved"
    assert (
        stops._kind_for_declared_raw_ddl(
            "ALTER TABLE runs ADD CONSTRAINT c CHECK (x > 0) NOT VALID, ADD CONSTRAINT pk PRIMARY KEY (id)",
            set(),
        )
        == "blocking-constraint"
    )
    assert (
        stops._kind_for_declared_raw_ddl(
            "ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id), ADD CONSTRAINT c CHECK (x > 0) NOT VALID",
            set(),
        )
        == "blocking-constraint"
    )
    assert (
        stops._kind_for_declared_raw_ddl(
            "ALTER TABLE runs ADD CONSTRAINT c CHECK (x > 0) NOT VALID, ADD CONSTRAINT u UNIQUE USING INDEX uq",
            set(),
        )
        == "unresolved"
    )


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
def test_kind_for_declared_raw_ddl_treats_constraint_literals_as_blocking(sql: str) -> None:
    assert stops._kind_for_declared_raw_ddl(sql, set()) == "blocking-constraint"


def test_classify_stop_maps_constraint_literal_bypass_to_blocking_constraint(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    migration.write_text(
        "from alembic import op\n\n\ndef upgrade():\n    op.execute(\"ALTER TABLE runs ADD CONSTRAINT c CHECK (note <> 'NOT VALID')\")  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(migration)
    assert impact is not None
    assert impact.kind == "blocking-constraint"


def test_classify_stop_maps_owner_to_tail_bypass_to_unresolved(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    migration.write_text(
        "from alembic import op\n\n\ndef upgrade():\n    op.execute(\"DO $$ BEGIN EXECUTE 'ALTER TABLE runs OWNER TO app, ADD CONSTRAINT pk PRIMARY KEY (id)'; END $$;\")  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(migration)
    assert impact is not None
    assert impact.kind == "unresolved"


def test_classify_stop_maps_mixed_index_replacement_to_drop_index(tmp_path: Path) -> None:
    migration = tmp_path / "m.py"
    migration.write_text(
        "from alembic import op\n\n\ndef upgrade():\n    op.execute('DROP INDEX ix_a; CREATE INDEX ix_a ON public.runs (a); ALTER TABLE runs ADD CONSTRAINT pk PRIMARY KEY (id)')  # migration-gate: additive-sql\n",
        encoding="utf-8",
    )
    impact = stops.classify_stop(migration)
    assert impact is not None
    assert impact.kind == "drop-index"
