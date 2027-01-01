"""FAR-3651 - loop edges persist max_iterations and default_target.

The SQL assertion runs the migration's own widened predicate in a real SQLite
CHECK so it proves the migration admits ``loop`` at the database, not only that
the ORM model declares the value. The model's own CHECK and nullable columns are
pinned separately so a model/migration drift fails here.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import op
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from farna.db.models.pipeline_edge import PipelineEdge
from farna.migration_gate import acceptances, classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0422_pipeline_edge_loop_fields.py"


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_0422_pipeline_edge_loop_fields", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_current_head() -> None:
    migration = _load_migration()

    assert migration.revision == "0422_pipeline_edge_loop_fields"
    assert migration.down_revision == "0421_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0423_check_results_cascade_cost_provenance"


def test_classifies_as_expand_only_under_the_declared_replacement_acceptance() -> None:
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_without_the_declared_acceptance_it_is_a_constraint_replacement_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptances, "CONSTRAINT_REPLACEMENT_ACCEPTANCES", {})

    impact = classify_stop(_MIGRATION_PATH)
    operations = [violation.operation for violation in classify_file(_MIGRATION_PATH)]

    assert impact is not None
    assert "constraint-replacement" in impact.kind
    assert impact.revision == "0422_pipeline_edge_loop_fields"
    assert operations == ["drop_constraint"]


def test_upgrade_widens_the_check_and_adds_nullable_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    dropped: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    created: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    added: list[tuple[str, Any]] = []
    executed: list[str] = []

    def _record(target: list[tuple[tuple[Any, ...], dict[str, Any]]]):
        def _inner(*args: Any, **kwargs: Any) -> None:
            target.append((args, kwargs))

        return _inner

    monkeypatch.setattr(op, "drop_constraint", _record(dropped))
    monkeypatch.setattr(op, "create_check_constraint", _record(created))
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append((table, column)))
    monkeypatch.setattr(op, "execute", executed.append)

    migration.upgrade()

    assert len(dropped) == 1
    assert dropped[0][0][0] == "ck_pipeline_edges_type"
    assert dropped[0][0][1] == "pipeline_edges"
    assert dropped[0][1] == {"type_": "check"}
    assert len(created) == 1
    assert created[0][0][0] == "ck_pipeline_edges_type"
    assert created[0][0][1] == "pipeline_edges"
    assert created[0][0][2] == migration.WIDENED_TYPE_CHECK
    assert created[0][1] == {"postgresql_not_valid": True}
    assert executed == ["ALTER TABLE pipeline_edges VALIDATE CONSTRAINT ck_pipeline_edges_type"]
    assert [(table, column.name) for table, column in added] == [
        ("pipeline_edges", "max_iterations"),
        ("pipeline_edges", "default_target"),
    ]
    for _table, column in added:
        assert column.nullable is True
    assert isinstance(added[0][1].type, sa.Integer)
    assert isinstance(added[1][1].type, sa.String)
    assert added[1][1].type.length == 64


def test_downgrade_drops_columns_and_restores_the_previous_check(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    dropped_columns: list[tuple[Any, ...]] = []
    dropped_constraints: list[tuple[Any, ...]] = []
    created: list[tuple[Any, ...]] = []
    executed: list[str] = []

    monkeypatch.setattr(op, "drop_column", lambda *args, **kwargs: dropped_columns.append((args, kwargs)))
    monkeypatch.setattr(op, "drop_constraint", lambda *args, **kwargs: dropped_constraints.append((args, kwargs)))
    monkeypatch.setattr(op, "create_check_constraint", lambda *args, **kwargs: created.append((args, kwargs)))
    monkeypatch.setattr(op, "execute", executed.append)

    migration.downgrade()

    assert [args for args, _kwargs in dropped_columns] == [
        ("pipeline_edges", "default_target"),
        ("pipeline_edges", "max_iterations"),
    ]
    assert dropped_constraints[0][0][0] == "ck_pipeline_edges_type"
    assert created[0][0][2] == migration.PREVIOUS_TYPE_CHECK
    assert created[0][1] == {"postgresql_not_valid": True}
    assert executed == ["ALTER TABLE pipeline_edges VALIDATE CONSTRAINT ck_pipeline_edges_type"]


def _assert_predicate(predicate: str, *, accepted: str, rejected: str) -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TABLE edge_types_probe (edge_type TEXT NOT NULL CONSTRAINT ck_probe CHECK ({predicate}))")
        conn.exec_driver_sql("INSERT INTO edge_types_probe (edge_type) VALUES (?)", (accepted,))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO edge_types_probe (edge_type) VALUES (?)", (rejected,))
    engine.dispose()


def test_widened_check_accepts_loop_and_the_previous_check_rejected_it() -> None:
    migration = _load_migration()

    _assert_predicate(migration.WIDENED_TYPE_CHECK, accepted="loop", rejected="bogus")
    _assert_predicate(migration.PREVIOUS_TYPE_CHECK, accepted="conditional", rejected="loop")


def test_model_declares_the_same_constraint_and_nullable_columns() -> None:
    migration = _load_migration()
    table = PipelineEdge.__table__

    constraints = {constraint.name: constraint for constraint in table.constraints}
    assert str(constraints["ck_pipeline_edges_type"].sqltext) == migration.WIDENED_TYPE_CHECK
    assert table.c["max_iterations"].nullable is True
    assert isinstance(table.c["max_iterations"].type, sa.Integer)
    assert table.c["default_target"].nullable is True
    assert isinstance(table.c["default_target"].type, sa.String)
    assert table.c["default_target"].type.length == 64
