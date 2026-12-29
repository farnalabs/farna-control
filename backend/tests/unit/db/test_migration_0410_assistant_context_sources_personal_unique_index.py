"""Tests for migration 0410 and the matching model partial unique index.

Covers:

* the migration continues the single linear head and passes the expand-only
  migration gate;
* ``upgrade`` dedupes personal rows BEFORE creating the partial unique index;
* the dedupe statement keeps the newest personal row per
  ``(account_id, source_key)`` and leaves organisation-scoped rows alone,
  executed against a real SQLite database;
* the SQLAlchemy model declares the same partial unique index (and keeps the
  existing table constraint) and enforces it on a created schema.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import op

from farna.db.models.assistant_context_source import AssistantContextSource
from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0410_assistant_context_sources_personal_unique_index.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0410_assistant_context_sources_personal_unique_index", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()

    assert module.revision == "0410_assistant_context_sources_personal_unique_index"
    assert module.down_revision == "0409_work_item_refs_reported_backfill"
    assert assert_single_linear_head(script_directory()) == "0410_assistant_context_sources_personal_unique_index"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_dedupes_before_creating_the_partial_unique_index(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)

    module.upgrade()

    assert executed == [module.DELETE_DUPLICATE_PERSONAL_ROWS_SQL, module.CREATE_UNIQUE_INDEX_SQL]
    dedupe_sql = module.DELETE_DUPLICATE_PERSONAL_ROWS_SQL
    assert "DELETE FROM public.assistant_context_sources" in dedupe_sql
    assert "WHERE organisation_id IS NULL" in dedupe_sql
    assert "PARTITION BY account_id, source_key" in dedupe_sql
    assert "ORDER BY created_at DESC, id DESC" in dedupe_sql
    assert "duplicate_rank > 1" in dedupe_sql
    index_sql = module.CREATE_UNIQUE_INDEX_SQL
    assert index_sql.startswith(f"CREATE UNIQUE INDEX IF NOT EXISTS {module.INDEX_NAME} ON public.assistant_context_sources (account_id, source_key) WHERE ")
    assert index_sql.endswith("WHERE organisation_id IS NULL")
    assert "CONCURRENTLY" not in index_sql


def test_downgrade_drops_the_partial_unique_index(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    dropped: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _record(*args: Any, **kwargs: Any) -> None:
        dropped.append((args, kwargs))

    monkeypatch.setattr(op, "drop_index", _record)
    module.downgrade()

    assert len(dropped) == 1
    args, kwargs = dropped[0]
    assert args == (module.INDEX_NAME,)
    assert kwargs == {"table_name": "assistant_context_sources"}


_SQLITE_SCHEMA = """
CREATE TABLE public.assistant_context_sources (
    id text PRIMARY KEY,
    organisation_id text,
    account_id text,
    source_key text NOT NULL,
    source_mode text NOT NULL DEFAULT 'always_on',
    created_at text NOT NULL,
    updated_at text NOT NULL
)
"""


def test_dedupe_keeps_newest_personal_row_per_account_and_source_key() -> None:
    module = _load_migration()
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("ATTACH DATABASE ':memory:' AS public")
        conn.executescript(_SQLITE_SCHEMA)
        conn.executemany(
            "INSERT INTO public.assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("p1-old", None, "acct-a", "page_context", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                ("p1-new", None, "acct-a", "page_context", "2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00+00:00"),
                ("p1-newest", None, "acct-a", "page_context", "2026-01-03T00:00:00+00:00", "2026-01-03T00:00:00+00:00"),
                ("tie-a", None, "acct-a", "product_docs", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                ("tie-b", None, "acct-a", "product_docs", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                ("acct-b-old", None, "acct-b", "page_context", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                ("acct-b-new", None, "acct-b", "page_context", "2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00+00:00"),
                ("org-row", "org-1", None, "page_context", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
            ],
        )

        conn.execute(module.DELETE_DUPLICATE_PERSONAL_ROWS_SQL)
        remaining = {row[0] for row in conn.execute("SELECT id FROM public.assistant_context_sources")}
        assert remaining == {"p1-newest", "tie-b", "acct-b-new", "org-row"}

        conn.execute(module.DELETE_DUPLICATE_PERSONAL_ROWS_SQL)
        assert {row[0] for row in conn.execute("SELECT id FROM public.assistant_context_sources")} == remaining
    finally:
        conn.close()


def _model_index(name: str) -> sa.Index:
    matches = [index for index in AssistantContextSource.__table__.indexes if index.name == name]
    assert len(matches) == 1
    return matches[0]


def test_model_declares_the_partial_unique_index_and_keeps_the_table_constraint() -> None:
    module = _load_migration()
    index = _model_index(module.INDEX_NAME)
    assert index.unique is True
    assert [column.name for column in index.columns] == ["account_id", "source_key"]
    assert index.dialect_options["postgresql"]["where"].text == "organisation_id IS NULL"
    assert index.dialect_options["sqlite"]["where"].text == "organisation_id IS NULL"

    constraints = {constraint.name: constraint for constraint in AssistantContextSource.__table__.constraints}
    table_constraint = constraints["uq_assistant_context_sources_key"]
    assert isinstance(table_constraint, sa.UniqueConstraint)
    assert [column.name for column in table_constraint.columns] == ["organisation_id", "account_id", "source_key"]


def test_model_partial_index_rejects_duplicate_personal_rows() -> None:
    module = _load_migration()
    engine = sa.create_engine("sqlite://")
    try:
        AssistantContextSource.__table__.create(engine)
        insert = sa.text("INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, created_at, updated_at) VALUES (:id, :org, :account, :source_key, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
        with engine.begin() as conn:
            conn.execute(insert, {"id": "p1", "org": None, "account": "acct-a", "source_key": "page_context"})
            conn.execute(insert, {"id": "p2", "org": None, "account": "acct-a", "source_key": "product_docs"})
            conn.execute(insert, {"id": "org-1", "org": "org-a", "account": None, "source_key": "page_context"})
            conn.execute(insert, {"id": "org-2", "org": "org-b", "account": None, "source_key": "page_context"})
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"id": "p1-dup", "org": None, "account": "acct-a", "source_key": "page_context"})
        with engine.connect() as conn:
            indexes = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list('assistant_context_sources')").all()}
            assert module.INDEX_NAME in indexes
    finally:
        engine.dispose()
