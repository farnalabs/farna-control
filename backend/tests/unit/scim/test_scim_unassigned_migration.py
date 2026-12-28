"""FAR-3551 - the scim_unassigned migration attaches to the current chain."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_VERSIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"
_MIGRATION_PATH = _VERSIONS_DIR / "0396_scim_unassigned.py"


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("scim_unassigned_migration_0396", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scim_unassigned_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory(), versions_dir=_VERSIONS_DIR)
    assert isinstance(head, str)
    assert head


def test_scim_unassigned_migration_declares_its_identity_and_parent() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert 'revision: str = "0396_scim_unassigned"' in source
    assert 'down_revision: str | None = "0393_login_lockouts"' in source


def test_scim_unassigned_migration_adds_and_drops_the_nullable_jsonb_column() -> None:
    migration = _load_migration()
    added: list[tuple[str, object]] = []
    dropped: list[str] = []

    class _FakeOp:
        @staticmethod
        def add_column(table: str, column: object) -> None:
            added.append((table, column))

        @staticmethod
        def drop_column(table: str, column: str) -> None:
            dropped.append(f"{table}.{column}")

    original_op = migration.op
    migration.op = _FakeOp()
    try:
        migration.upgrade()
        migration.downgrade()
    finally:
        migration.op = original_op

    assert len(added) == 1
    table, column = added[0]
    assert table == "org_memberships"
    assert column.name == "scim_unassigned"  # type: ignore[attr-defined]
    assert column.nullable is True  # type: ignore[attr-defined]
    assert column.type.__class__.__name__ == "JSONB"  # type: ignore[attr-defined]
    assert dropped == ["org_memberships.scim_unassigned"]


def test_org_membership_model_declares_scim_unassigned() -> None:
    import farna.db.models  # noqa: F401
    from farna.db.models.base import Base

    column = Base.metadata.tables["org_memberships"].c["scim_unassigned"]
    assert column.nullable is True
    assert column.type.__class__.__name__ == "JSON"
