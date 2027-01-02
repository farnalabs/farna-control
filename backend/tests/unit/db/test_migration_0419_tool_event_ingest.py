"""Migration 0419 adds the tool-event ingest tables, expand-only."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0419_tool_event_ingest.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0419_tool_event_ingest", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head_and_is_expand_only() -> None:
    module = _load_migration()

    assert module.revision == "0419_tool_event_ingest"
    assert module.down_revision == "0418_guardrail_evasion_measurements"
    assert assert_single_linear_head(script_directory()) == "0423_check_results_cascade_cost_provenance"
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_creates_both_tables_and_downgrade_removes_them() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
        tables = set(inspect(conn).get_table_names())
        event_columns = {column["name"] for column in inspect(conn).get_columns("run_tool_events")}
        stream_columns = {column["name"] for column in inspect(conn).get_columns("run_tool_event_streams")}
        module.downgrade()
        remaining = set(inspect(conn).get_table_names())

    engine.dispose()

    assert {"run_tool_events", "run_tool_event_streams"} <= tables
    assert {"organisation_id", "run_id", "call_id", "direction", "seq", "seam", "runtime", "tool", "kind", "subject", "args_json", "provenance", "witnessed_via", "received_at"} <= event_columns
    assert {"organisation_id", "run_id", "last_seq", "accepted_count", "rejected_count", "unavailable", "unavailable_reason", "unavailable_at", "last_accepted_at", "last_rejected_at"} <= stream_columns
    assert "run_tool_events" not in remaining
    assert "run_tool_event_streams" not in remaining
