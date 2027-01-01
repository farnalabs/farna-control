"""Migration 0411 adds the SSO provider link column, expand-only (FAR-3693)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0411_account_sso_provider_key.py"


def test_revision_continues_the_single_linear_head_and_is_expand_only() -> None:
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_adds_a_nullable_column_and_downgrade_removes_it() -> None:
    spec = importlib.util.spec_from_file_location("migration_0411_account_sso_provider_key", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine("sqlite://")

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE accounts (id TEXT PRIMARY KEY)")
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            added = {column["name"]: column for column in inspect(conn).get_columns("accounts")}
            module.downgrade()
            remaining = [column["name"] for column in inspect(conn).get_columns("accounts")]

    engine.dispose()

    assert added["sso_provider_key"]["nullable"] is True
    assert remaining == ["id"]
