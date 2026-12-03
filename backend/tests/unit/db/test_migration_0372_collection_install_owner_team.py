"""0372 - collection install owner team (FAR-2883).

Structural proof, runnable without Docker: the migration adds exactly one
nullable, indexed ``owner_team_id`` column with an ``ON DELETE RESTRICT`` FK to
``teams`` and its downgrade removes everything it added. The SQLAlchemy model
must declare the SAME schema object, in both directions.

The executable upgrade/downgrade against real Postgres (and the read boundary)
is left to CI; this module pins the graph shape and the model/migration parity
that a mocked unit test cannot see.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic import op

from farna.db.models.collection_install import CollectionInstall

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0372_collection_install_owner_team.py"

_EXPECTED_REVISION = "0372_collection_install_owner_team"
_EXPECTED_DOWN_REVISION = "0371_hitl_claims_revision"
_COLUMN = "owner_team_id"
_TABLE = "collection_install"
_INDEX = f"ix_{_TABLE}_{_COLUMN}"
_FK = f"fk_{_TABLE}_{_COLUMN}"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0372_collection_install_owner_team", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _capture(monkeypatch: pytest.MonkeyPatch, run_name: str) -> list[tuple[object, ...]]:
    module = _load_migration()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: calls.append(("add_column", table, column.name, column.nullable)))
    monkeypatch.setattr(op, "create_index", lambda name, table, columns, **kw: calls.append(("create_index", table, name, tuple(columns))))
    monkeypatch.setattr(
        op,
        "create_foreign_key",
        lambda name, table, referent, columns, referent_columns, **kw: calls.append(("create_foreign_key", table, name, referent, tuple(columns), tuple(referent_columns), kw.get("ondelete"))),
    )
    monkeypatch.setattr(op, "drop_column", lambda table, name: calls.append(("drop_column", table, name)))
    monkeypatch.setattr(op, "drop_index", lambda name, table_name=None: calls.append(("drop_index", table_name, name)))
    monkeypatch.setattr(op, "drop_constraint", lambda name, table, type_=None: calls.append(("drop_constraint", table, name, type_)))
    getattr(module, run_name)()
    return calls


def test_migration_revision_chains_off_the_current_head() -> None:
    module = _load_migration()
    assert module.revision == _EXPECTED_REVISION
    assert module.down_revision == _EXPECTED_DOWN_REVISION


def test_upgrade_adds_one_nullable_indexed_restrict_fk_column(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(monkeypatch, "upgrade")

    added = [(c[1], c[2]) for c in calls if c[0] == "add_column"]
    assert added == [(_TABLE, _COLUMN)]
    assert [c[3] for c in calls if c[0] == "add_column"] == [True]

    indexes = [c for c in calls if c[0] == "create_index"]
    assert [(c[1], c[2], c[3]) for c in indexes] == [(_TABLE, _INDEX, (_COLUMN,))]

    fks = [c for c in calls if c[0] == "create_foreign_key"]
    assert len(fks) == 1
    assert fks[0][1:7] == (_TABLE, _FK, "teams", (_COLUMN,), ("id",), "RESTRICT")


def test_downgrade_drops_the_column_index_and_constraint(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(monkeypatch, "downgrade")

    assert ("drop_constraint", _TABLE, _FK, "foreignkey") in calls
    assert ("drop_index", _TABLE, _INDEX) in calls
    assert ("drop_column", _TABLE, _COLUMN) in calls


def test_model_declares_the_same_column_index_and_foreign_key() -> None:
    model = CollectionInstall.__table__
    column = model.columns[_COLUMN]
    assert column.nullable is True

    fks = list(column.foreign_keys)
    assert len(fks) == 1
    foreign_key = fks[0]
    assert foreign_key.target_fullname == "teams.id"
    assert foreign_key.ondelete == "RESTRICT"
    assert foreign_key.constraint.name == _FK

    indexes = {index.name for index in model.indexes}
    assert _INDEX in indexes
