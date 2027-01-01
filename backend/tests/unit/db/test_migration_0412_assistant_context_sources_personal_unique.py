"""Tests for migration 0412 and the partial unique indexes on context sources."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest
from alembic import op
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Table, UniqueConstraint, create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from farna.db.models import AssistantContextSource
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0412_assistant_context_sources_personal_unique.py"
_REVISION = "0412_assistant_context_sources_personal_unique"
_INDEX_NAME = "uq_assistant_context_sources_personal_key"
_ORG_INDEX_NAME = "uq_assistant_context_sources_org_key"

_SQLITE_DDL = """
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

_INSERT_SQL = text("INSERT INTO assistant_context_sources (id, organisation_id, account_id, source_key, source_mode, created_at, updated_at) VALUES (:id, :organisation_id, :account_id, :source_key, :source_mode, :created_at, :updated_at)")


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0412_assistant_context_sources_personal_unique", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _insert_values(
    row_id: str,
    *,
    organisation_id: str | None,
    account_id: str | None,
    source_key: str,
    source_mode: str,
    created_at: str,
    updated_at: str,
) -> dict[str, str | None]:
    return {
        "id": row_id,
        "organisation_id": organisation_id,
        "account_id": account_id,
        "source_key": source_key,
        "source_mode": source_mode,
        "created_at": created_at,
        "updated_at": updated_at,
    }


@pytest.fixture
def sqlite_engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    try:
        yield engine
    finally:
        engine.dispose()


def test_revision_continues_the_single_linear_head_and_passes_the_gate() -> None:
    module = _load_migration()
    assert module.revision == _REVISION
    assert module.down_revision == "0412_typed_judge_backends"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_upgrade_dedupes_personal_rows_keeping_newest(sqlite_engine: Engine) -> None:
    module = _load_migration()
    account_a = str(uuid.uuid4())
    account_b = str(uuid.uuid4())
    organisation_id = str(uuid.uuid4())
    rows = [
        _insert_values("personal-a-old", organisation_id=None, account_id=account_a, source_key="docs", source_mode="off", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("personal-a-new", organisation_id=None, account_id=account_a, source_key="docs", source_mode="always_on", created_at="2026-01-02T00:00:00+00:00", updated_at="2026-01-02T00:00:00+00:00"),
        _insert_values("personal-a-other-source", organisation_id=None, account_id=account_a, source_key="pr", source_mode="tool", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("personal-b-old", organisation_id=None, account_id=account_b, source_key="docs", source_mode="off", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("personal-b-new", organisation_id=None, account_id=account_b, source_key="docs", source_mode="always_on", created_at="2026-01-03T00:00:00+00:00", updated_at="2026-01-03T00:00:00+00:00"),
        _insert_values("org-old", organisation_id=organisation_id, account_id=None, source_key="docs", source_mode="off", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("org-new", organisation_id=organisation_id, account_id=None, source_key="docs", source_mode="always_on", created_at="2026-01-04T00:00:00+00:00", updated_at="2026-01-04T00:00:00+00:00"),
    ]
    with sqlite_engine.begin() as conn:
        conn.execute(text(_SQLITE_DDL))
        conn.execute(_INSERT_SQL, rows)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        remaining = {row.id for row in conn.execute(text("SELECT id FROM assistant_context_sources")).all()}

    assert remaining == {"personal-a-new", "personal-a-other-source", "personal-b-new", "org-new"}


def test_upgrade_dedupes_org_rows_keeping_newest(sqlite_engine: Engine) -> None:
    module = _load_migration()
    org_a = str(uuid.uuid4())
    org_b = str(uuid.uuid4())
    rows = [
        _insert_values("org-a-old", organisation_id=org_a, account_id=None, source_key="docs", source_mode="off", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("org-a-new", organisation_id=org_a, account_id=None, source_key="docs", source_mode="always_on", created_at="2026-01-02T00:00:00+00:00", updated_at="2026-01-02T00:00:00+00:00"),
        _insert_values("org-a-other-source", organisation_id=org_a, account_id=None, source_key="pr", source_mode="tool", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("org-b-old", organisation_id=org_b, account_id=None, source_key="docs", source_mode="off", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        _insert_values("org-b-new", organisation_id=org_b, account_id=None, source_key="docs", source_mode="always_on", created_at="2026-01-03T00:00:00+00:00", updated_at="2026-01-03T00:00:00+00:00"),
    ]
    with sqlite_engine.begin() as conn:
        conn.execute(text(_SQLITE_DDL))
        conn.execute(_INSERT_SQL, rows)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        remaining = {row.id for row in conn.execute(text("SELECT id FROM assistant_context_sources")).all()}

    assert remaining == {"org-a-new", "org-a-other-source", "org-b-new"}


def test_upgrade_adds_partial_unique_index_enforcing_personal_uniqueness(sqlite_engine: Engine) -> None:
    module = _load_migration()
    account_id = str(uuid.uuid4())
    with sqlite_engine.begin() as conn:
        conn.execute(text(_SQLITE_DDL))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        index_sql = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"),
            {"name": _INDEX_NAME},
        ).scalar_one()
        assert "CREATE UNIQUE INDEX" in index_sql.upper()
        assert "ON assistant_context_sources (account_id, source_key)" in index_sql
        assert "WHERE organisation_id IS NULL" in index_sql

        conn.execute(
            _INSERT_SQL,
            _insert_values("personal-1", organisation_id=None, account_id=account_id, source_key="docs", source_mode="always_on", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        )
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(
                _INSERT_SQL,
                _insert_values("personal-2", organisation_id=None, account_id=account_id, source_key="docs", source_mode="off", created_at="2026-01-02T00:00:00+00:00", updated_at="2026-01-02T00:00:00+00:00"),
            )

    with sqlite_engine.connect() as conn:
        personal_count = conn.execute(text("SELECT COUNT(*) FROM assistant_context_sources WHERE organisation_id IS NULL")).scalar_one()
    assert personal_count == 1


def test_upgrade_adds_partial_unique_index_enforcing_org_uniqueness(sqlite_engine: Engine) -> None:
    module = _load_migration()
    organisation_id = str(uuid.uuid4())
    with sqlite_engine.begin() as conn:
        conn.execute(text(_SQLITE_DDL))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        index_sql = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"),
            {"name": _ORG_INDEX_NAME},
        ).scalar_one()
        assert "CREATE UNIQUE INDEX" in index_sql.upper()
        assert "ON assistant_context_sources (organisation_id, source_key)" in index_sql
        assert "WHERE account_id IS NULL" in index_sql

        conn.execute(
            _INSERT_SQL,
            _insert_values("org-1", organisation_id=organisation_id, account_id=None, source_key="docs", source_mode="always_on", created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00"),
        )
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(
                _INSERT_SQL,
                _insert_values("org-2", organisation_id=organisation_id, account_id=None, source_key="docs", source_mode="off", created_at="2026-01-02T00:00:00+00:00", updated_at="2026-01-02T00:00:00+00:00"),
            )

    with sqlite_engine.connect() as conn:
        org_count = conn.execute(text("SELECT COUNT(*) FROM assistant_context_sources WHERE organisation_id = :org"), {"org": organisation_id}).scalar_one()
    assert org_count == 1


def test_downgrade_drops_the_partial_indexes(sqlite_engine: Engine) -> None:
    module = _load_migration()
    with sqlite_engine.begin() as conn:
        conn.execute(text(_SQLITE_DDL))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            module.downgrade()
        index_rows = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (:personal, :org)"),
            {"personal": _INDEX_NAME, "org": _ORG_INDEX_NAME},
        ).all()
    assert index_rows == []


def test_upgrade_dedupes_then_creates_index_on_public_schema_for_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    executed: list[str] = []
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    monkeypatch.setattr(op, "get_bind", lambda: bind)
    monkeypatch.setattr(op, "execute", executed.append)
    module.upgrade()

    assert len(executed) == 4
    personal_dedupe_sql, org_dedupe_sql, personal_index_sql, org_index_sql = executed
    assert "DELETE FROM public.assistant_context_sources" in personal_dedupe_sql
    assert "PARTITION BY account_id, source_key" in personal_dedupe_sql
    assert "ORDER BY created_at DESC, updated_at DESC, id DESC" in personal_dedupe_sql
    assert "WHERE organisation_id IS NULL" in personal_dedupe_sql
    assert "DELETE FROM public.assistant_context_sources" in org_dedupe_sql
    assert "PARTITION BY organisation_id, source_key" in org_dedupe_sql
    assert "ORDER BY created_at DESC, updated_at DESC, id DESC" in org_dedupe_sql
    assert "WHERE account_id IS NULL" in org_dedupe_sql
    assert personal_index_sql.startswith(f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX_NAME} ON public.assistant_context_sources")
    assert personal_index_sql.endswith("WHERE organisation_id IS NULL")
    assert org_index_sql.startswith(f"CREATE UNIQUE INDEX IF NOT EXISTS {_ORG_INDEX_NAME} ON public.assistant_context_sources")
    assert org_index_sql.endswith("WHERE account_id IS NULL")


def test_model_declares_partial_unique_personal_index() -> None:
    table = cast(Table, AssistantContextSource.__table__)
    indexes = [index for index in table.indexes if index.name == _INDEX_NAME]
    assert len(indexes) == 1
    index = indexes[0]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["account_id", "source_key"]
    predicate = text("organisation_id IS NULL")
    assert str(index.dialect_options["postgresql"]["where"]) == str(predicate)
    assert str(index.dialect_options["sqlite"]["where"]) == str(predicate)


def test_model_declares_partial_unique_org_index() -> None:
    table = cast(Table, AssistantContextSource.__table__)
    indexes = [index for index in table.indexes if index.name == _ORG_INDEX_NAME]
    assert len(indexes) == 1
    index = indexes[0]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["organisation_id", "source_key"]
    predicate = text("account_id IS NULL")
    assert str(index.dialect_options["postgresql"]["where"]) == str(predicate)
    assert str(index.dialect_options["sqlite"]["where"]) == str(predicate)


def test_model_retains_existing_owner_unique_constraint() -> None:
    table = cast(Table, AssistantContextSource.__table__)
    constraints = [constraint for constraint in table.constraints if constraint.name == "uq_assistant_context_sources_key"]
    assert len(constraints) == 1
    constraint = cast(UniqueConstraint, constraints[0])
    assert [column.name for column in constraint.columns] == ["organisation_id", "account_id", "source_key"]
