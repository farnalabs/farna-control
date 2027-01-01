"""Unit checks for migration 0402 (purge-aware agent-version triggers)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0402_agent_version_purge_triggers.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0402_purge_triggers", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()
    assert module.revision == "0402_agent_version_purge_triggers"
    assert module.down_revision == "0401_farna_agent_backfill"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_trigger_sql_is_purge_aware_and_preserves_immutability() -> None:
    module = _load_migration()
    assert "app.agent_versions_purge" in module._IMMUTABLE_V2_FUNCTION_SQL
    assert "app.agent_versions_purge" in module._CHILD_WRITE_ONCE_V2_FUNCTION_SQL
    assert "DELETE is not permitted" in module._IMMUTABLE_V2_FUNCTION_SQL
    assert "write-once once the parent version" in module._CHILD_WRITE_ONCE_V2_FUNCTION_SQL
    assert "DISABLE TRIGGER" in module._DISABLE_OLD_TRIGGER_SQL
    assert "agent_versions_immutable_purge_aware" in module._CREATE_IMMUTABLE_V2_TRIGGER_SQL
    assert "app.agent_versions_purge" in module._SNIPPET_VERSIONS_IMMUTABLE_V2_FUNCTION_SQL
    assert "snippet_versions_immutable_purge_aware" in module._CREATE_SNIPPET_V2_TRIGGER_SQL
    assert "NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id)" in module._IMMUTABLE_V2_FUNCTION_SQL
    assert "NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id)" in module._CHILD_WRITE_ONCE_V2_FUNCTION_SQL
    assert "NOT EXISTS (SELECT 1 FROM public.organisations WHERE id = OLD.organisation_id)" in module._SNIPPET_VERSIONS_IMMUTABLE_V2_FUNCTION_SQL
    assert "NEW.created_by IS NULL AND OLD.created_by IS NOT NULL" in module._IMMUTABLE_V2_FUNCTION_SQL
    assert "draft agent version cannot be archived directly" in module._IMMUTABLE_V2_FUNCTION_SQL
