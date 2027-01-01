from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import op
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql

from farna.db.models.error_event import (
    ATTRIBUTION_ORGANISATION,
    ATTRIBUTION_UNATTRIBUTED,
    UNATTRIBUTED_EVENT_PREDICATE,
    ErrorEvent,
    UnattributedErrorAggregate,
)
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0420_unattributed_preauth_errors.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0420_unattributed_preauth_errors", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_constraint(table: Any, name: str) -> CheckConstraint:
    match = next((c for c in table.constraints if isinstance(c, CheckConstraint) and c.name == name), None)
    assert match is not None, f"missing check constraint {name}"
    return match


def test_revision_continues_the_current_head_and_passes_the_gate() -> None:
    migration = _load_migration()
    head = assert_single_linear_head(script_directory())
    assert head == "0423_scim_managed_marker"
    assert migration.revision != head
    assert migration.down_revision is not None
    assert script_directory().get_revision(migration.down_revision) is not None
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None
    assert migration._TABLE == "error_events"


def test_error_event_model_matches_the_additive_schema() -> None:
    migration = _load_migration()
    table = ErrorEvent.__table__
    assert table.c.organisation_id.nullable is True
    assert table.c.attribution.nullable is True
    assert table.c.attribution.type.length == 20

    attribution_check = _check_constraint(table, "ck_error_events_attribution")
    assert ATTRIBUTION_ORGANISATION in str(attribution_check.sqltext)
    assert ATTRIBUTION_UNATTRIBUTED in str(attribution_check.sqltext)
    consistent = _check_constraint(table, "ck_error_events_attribution_consistent")
    assert "organisation_id IS NULL AND attribution IS NOT NULL AND attribution = 'unattributed'" in str(consistent.sqltext)
    assert "organisation_id IS NOT NULL" in str(consistent.sqltext)
    assert "attribution IS NULL OR attribution = 'organisation'" in str(consistent.sqltext)

    index = next(i for i in table.indexes if i.name == migration._INDEX_NAME)
    assert [column.name for column in index.columns] == ["created_at"]
    assert index.dialect_options["postgresql"]["where"].text == UNATTRIBUTED_EVENT_PREDICATE
    assert index.dialect_options["sqlite"]["where"].text == UNATTRIBUTED_EVENT_PREDICATE


def test_attribution_consistency_check_accepts_and_rejects_shapes() -> None:
    attribution = _check_constraint(ErrorEvent.__table__, "ck_error_events_attribution")
    consistent = _check_constraint(ErrorEvent.__table__, "ck_error_events_attribution_consistent")
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(f"CREATE TABLE error_events (organisation_id TEXT, attribution TEXT, CHECK ({attribution.sqltext}), CHECK ({consistent.sqltext}))")

        for organisation_id, attribution_value in ((None, ATTRIBUTION_UNATTRIBUTED), ("org-1", ATTRIBUTION_ORGANISATION), ("org-1", None)):
            connection.execute("INSERT INTO error_events (organisation_id, attribution) VALUES (?, ?)", (organisation_id, attribution_value))

        for organisation_id, attribution_value in (
            (None, None),
            (None, ATTRIBUTION_ORGANISATION),
            ("org-1", ATTRIBUTION_UNATTRIBUTED),
            (None, "other"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO error_events (organisation_id, attribution) VALUES (?, ?)", (organisation_id, attribution_value))
    finally:
        connection.close()


def test_aggregate_model_matches_the_bounded_dedupe_contract() -> None:
    table = UnattributedErrorAggregate.__table__
    unique = next((c for c in table.constraints if c.name == "uq_unattributed_error_aggregates_dedupe_key"), None)
    assert unique is not None
    assert [column.name for column in unique.columns] == ["dedupe_key"]
    assert "event_id" not in table.c
    assert table.c.message.nullable is False
    assert table.c.stacktrace.nullable is True
    assert table.c.context_json.nullable is True
    assert table.c.occurrence_count.nullable is False
    assert table.c.first_seen.nullable is False
    assert table.c.last_seen.nullable is False
    assert any(index.name == "ix_unattributed_error_aggregates_last_seen" for index in table.indexes)


def test_upgrade_statements_are_metadata_only_and_idempotent() -> None:
    migration = _load_migration()
    assert "DROP NOT NULL" in migration._DROP_ORG_NOT_NULL_SQL
    assert "organisation_id" in migration._DROP_ORG_NOT_NULL_SQL
    assert "TYPE" not in migration._DROP_ORG_NOT_NULL_SQL
    assert "ADD COLUMN IF NOT EXISTS attribution" in migration._ADD_ATTRIBUTION_COLUMN_SQL
    assert "NOT VALID" in migration._ADD_ATTRIBUTION_CHECK_SQL
    assert migration._ADD_ATTRIBUTION_CHECK_SQL.startswith("ALTER TABLE public.error_events ADD CONSTRAINT ck_error_events_attribution")
    assert "DO $$" not in migration._ADD_ATTRIBUTION_CHECK_SQL
    assert "NOT VALID" in migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL.startswith("ALTER TABLE public.error_events ADD CONSTRAINT ck_error_events_attribution_consistent")
    assert "DO $$" not in migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert "organisation_id IS NULL AND attribution IS NOT NULL AND attribution = 'unattributed'" in migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert "organisation_id IS NOT NULL" in migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert "attribution IS NULL OR attribution = 'organisation'" in migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert "pg_constraint" in str(migration._CONSTRAINT_EXISTS_SQL)
    assert "conname = :name" in str(migration._CONSTRAINT_EXISTS_SQL)
    assert "to_regclass(:table)" in str(migration._CONSTRAINT_EXISTS_SQL)
    assert "VALIDATE CONSTRAINT ck_error_events_attribution" in migration._VALIDATE_ATTRIBUTION_CHECK_SQL
    assert "VALIDATE CONSTRAINT ck_error_events_attribution_consistent" in migration._VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL
    assert migration._CREATE_INDEX_SQL.startswith("CREATE INDEX IF NOT EXISTS ix_error_events_unattributed_created_at")
    assert migration._CREATE_INDEX_SQL.endswith(f"WHERE {UNATTRIBUTED_EVENT_PREDICATE}")
    assert migration._ENABLE_AGGREGATE_RLS_SQL == "ALTER TABLE public.unattributed_error_aggregates ENABLE ROW LEVEL SECURITY"


def test_upgrade_skips_constraints_that_already_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []

    class _Res:
        def scalar(self) -> int:
            return 1

    fake_bind = type("_FakeBind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()
    fake_bind.execute = lambda *_a, **_k: _Res()  # type: ignore[attr-defined]

    monkeypatch.setattr(op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(op, "create_table", lambda *_a, **_k: None)
    monkeypatch.setattr(op, "create_index", lambda *_a, **_k: None)

    migration.upgrade()

    assert migration._ADD_ATTRIBUTION_CHECK_SQL not in executed
    assert migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL not in executed
    assert migration._VALIDATE_ATTRIBUTION_CHECK_SQL in executed
    assert migration._VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL in executed


def test_upgrade_creates_table_only_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    created: list[str] = []
    created_columns: list[Any] = []

    fake_bind = type("_FakeBind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()
    fake_bind.execute = lambda *_a, **_k: type("_Res", (), {"scalar": lambda self: None})()  # type: ignore[attr-defined]

    monkeypatch.setattr(op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(op, "execute", executed.append)

    def _create_table(name: str, *args: Any, **kwargs: Any) -> None:
        created.append(name)
        created_columns.extend(args)

    monkeypatch.setattr(op, "create_table", _create_table)
    monkeypatch.setattr(op, "create_index", lambda *_a, **_k: None)

    migration.upgrade()

    assert created == [migration._AGGREGATE_TABLE]
    context_column = next(column for column in created_columns if column.name == "context_json")
    assert isinstance(context_column.type, postgresql.JSONB)
    assert migration._DROP_ORG_NOT_NULL_SQL in executed
    assert migration._ADD_ATTRIBUTION_COLUMN_SQL in executed
    assert migration._VALIDATE_ATTRIBUTION_CHECK_SQL in executed
    assert migration._VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL in executed
    assert executed.index(migration._ADD_ATTRIBUTION_CHECK_SQL) < executed.index(migration._VALIDATE_ATTRIBUTION_CHECK_SQL)
    assert executed.index(migration._ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL) < executed.index(migration._VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL)
    assert migration._CREATE_INDEX_SQL in executed
    for statement in executed:
        upper = statement.upper()
        assert " TYPE " not in upper
        assert "UPDATE " not in upper
        assert "SET NOT NULL" not in upper
        if "ALTER COLUMN" in upper:
            assert statement == migration._DROP_ORG_NOT_NULL_SQL


def test_upgrade_is_idempotent_when_aggregate_table_already_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    created: list[str] = []

    class _Res:
        def scalar(self) -> str:
            return "unattributed_error_aggregates"

    fake_bind = type("_FakeBind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()
    fake_bind.execute = lambda *_a, **_k: _Res()  # type: ignore[attr-defined]

    monkeypatch.setattr(op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(op, "create_table", lambda name, *_a, **_k: created.append(name))

    migration.upgrade()

    assert not created
    assert migration._DROP_ORG_NOT_NULL_SQL in executed
    assert migration._ADD_ATTRIBUTION_COLUMN_SQL in executed


def test_downgrade_disables_and_restores_append_only_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    fake_bind = type("_FakeBind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()
    fake_bind.execute = lambda *_a, **_k: type("_Res", (), {"scalar": lambda self: None})()  # type: ignore[attr-defined]

    monkeypatch.setattr(op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(op, "execute", executed.append)

    migration.downgrade()

    disable = migration._DISABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL
    delete = "DELETE FROM public.error_events WHERE organisation_id IS NULL"
    enable = migration._ENABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL
    assert disable in executed
    assert delete in executed
    assert enable in executed
    assert executed.index(disable) < executed.index(delete) < executed.index(enable)


def test_downgrade_reenables_trigger_when_delete_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []

    def _execute(statement: str) -> None:
        executed.append(statement)
        if statement.startswith("DELETE FROM public.error_events"):
            raise RuntimeError("delete boom")

    fake_bind = type("_FakeBind", (), {"dialect": type("_D", (), {"name": "postgresql"})()})()
    fake_bind.execute = lambda *_a, **_k: type("_Res", (), {"scalar": lambda self: None})()  # type: ignore[attr-defined]

    monkeypatch.setattr(op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(op, "execute", _execute)

    with pytest.raises(RuntimeError, match="delete boom"):
        migration.downgrade()

    assert migration._DISABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL in executed
    assert migration._ENABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL in executed
    assert executed.index(migration._DISABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL) < executed.index(migration._ENABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL)
