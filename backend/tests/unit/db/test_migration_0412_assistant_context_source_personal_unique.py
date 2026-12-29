"""Migration 0412 deduplicates personal context sources and adds a partial unique index."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from farna.db.models import Base
from farna.db.models.assistant_context_source import AssistantContextSource
from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0412_assistant_context_source_personal_unique.py"
_TABLE = "assistant_context_sources"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0412_assistant_context_source_personal_unique", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_table(conn: Connection) -> None:
    conn.exec_driver_sql(
        """
        CREATE TABLE assistant_context_sources (
            id TEXT PRIMARY KEY,
            organisation_id TEXT,
            account_id TEXT,
            source_key TEXT NOT NULL,
            source_mode TEXT NOT NULL DEFAULT 'always_on',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def _insert(conn: Connection, row_id: str, organisation_id: str | None, account_id: str | None, source_key: str, created_at: str) -> None:
    conn.exec_driver_sql(
        "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (row_id, organisation_id, account_id, source_key, created_at, created_at),
    )


def test_revision_continues_the_single_linear_head_and_passes_the_gate() -> None:
    module = _load_migration()

    assert module.revision == "0412_assistant_context_source_personal_unique"
    assert module.down_revision == "0411_account_sso_provider_key"
    assert assert_single_linear_head(script_directory()) == "0412_assistant_context_source_personal_unique"
    assert not classify_file(_MIGRATION_PATH)
    assert module._CREATE_INDEX_SQL == ("CREATE UNIQUE INDEX IF NOT EXISTS uq_assistant_context_sources_personal_key ON assistant_context_sources (account_id, source_key) WHERE organisation_id IS NULL")


def test_upgrade_keeps_newest_personal_rows_and_creates_the_partial_unique_index() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        _create_table(conn)
        _insert(conn, "a-old", None, "acct-a", "product_docs", "2026-01-01T00:00:00+00:00")
        _insert(conn, "a-mid", None, "acct-a", "product_docs", "2026-01-02T00:00:00+00:00")
        _insert(conn, "a-new", None, "acct-a", "product_docs", "2026-01-03T00:00:00+00:00")
        _insert(conn, "a-s2-1", None, "acct-a", "org_config", "2026-01-01T00:00:00+00:00")
        _insert(conn, "a-s2-2", None, "acct-a", "org_config", "2026-01-04T00:00:00+00:00")
        _insert(conn, "b-only", None, "acct-b", "product_docs", "2026-01-01T00:00:00+00:00")
        _insert(conn, "org-old", "org-1", None, "product_docs", "2026-01-01T00:00:00+00:00")
        _insert(conn, "org-new", "org-1", None, "product_docs", "2026-01-02T00:00:00+00:00")

        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

        remaining = {row[0] for row in conn.execute(text("SELECT id FROM assistant_context_sources")).all()}
        assert remaining == {"a-new", "a-s2-2", "b-only", "org-old", "org-new"}
        indexes = {index["name"] for index in inspect(conn).get_indexes(_TABLE)}
        assert module.INDEX_NAME in indexes

    engine.dispose()


def test_upgrade_rejects_new_duplicate_personal_rows_only() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        _create_table(conn)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("p1", None, "acct-a", "product_docs", "2026-01-01", "2026-01-01"),
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("p2", None, "acct-a", "product_docs", "2026-01-02", "2026-01-02"),
        )
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("o1", "org-1", None, "product_docs", "2026-01-01", "2026-01-01"),
        )
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("o2", "org-1", None, "product_docs", "2026-01-02", "2026-01-02"),
        )
    engine.dispose()


def test_downgrade_drops_the_partial_unique_index() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        _create_table(conn)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            module.downgrade()
        indexes = {index["name"] for index in inspect(conn).get_indexes(_TABLE)}
        assert module.INDEX_NAME not in indexes
    engine.dispose()


def test_model_declares_matching_partial_unique_index_and_keeps_the_constraint() -> None:
    module = _load_migration()
    table = Base.metadata.tables[_TABLE]

    matches = [index for index in table.indexes if index.name == module.INDEX_NAME]
    assert len(matches) == 1
    index = matches[0]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["account_id", "source_key"]
    assert index.dialect_options["postgresql"]["where"].text == module.PERSONAL_PREDICATE_SQL
    assert index.dialect_options["sqlite"]["where"].text == module.PERSONAL_PREDICATE_SQL
    constraint_names = {constraint.name for constraint in table.constraints}
    assert "uq_assistant_context_sources_key" in constraint_names


def test_model_index_enforces_personal_uniqueness_on_sqlite() -> None:
    engine = create_engine("sqlite://")
    AssistantContextSource.__table__.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, source_mode, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("p1", None, "acct-a", "product_docs", "always_on", "2026-01-01", "2026-01-01"),
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, source_mode, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("p2", None, "acct-a", "product_docs", "always_on", "2026-01-02", "2026-01-02"),
        )
    engine.dispose()
