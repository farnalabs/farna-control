"""Unit checks for migration 0401 (FAR-3516 agent backfill) and its frozen canonicalisation."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from farna.db.crud import agent_version as runtime_agent_version
from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0401_farna_agent_backfill.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0401_farna_agent_backfill", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()
    assert module.revision == "0401_farna_agent_backfill"
    assert module.down_revision == "0400_workspace_rules"
    head = assert_single_linear_head(script_directory())
    assert isinstance(head, str)
    assert head == "0420_definition_workspace_scope"
    assert head == "0420_definition_workspace_scope"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_frozen_slug_and_canonicalisation_match_runtime_module() -> None:
    module = _load_migration()
    for name in ("PR Reviewer", "  Reviewer!! v2  ", "###", "caf\u00e9 agent", f"{'a' * 254}-b"):
        assert module._slugify_agent_name(name) == runtime_agent_version.slugify_agent_name(name)
    taken_sets: list[tuple[str, set[str]]] = [
        ("pr-reviewer", set()),
        ("pr-reviewer", {"pr-reviewer"}),
        ("pr-reviewer", {"pr-reviewer", "pr-reviewer-2"}),
        ("", set()),
        ("a" * 255, {"a" * 255}),
    ]
    for base, taken in taken_sets:
        assert module._collision_safe_slug(base, taken) == runtime_agent_version.collision_safe_slug(base, taken)
    agent_id = uuid.uuid4()
    version_id = uuid.uuid4()
    org_id = uuid.uuid4()
    model_backend_id = uuid.uuid4()
    parameter_schema_id = uuid.uuid4()
    schema_id = uuid.uuid4()
    identity: dict[str, Any] = {
        "agent_id": agent_id,
        "version_id": version_id,
        "organisation_id": org_id,
        "version_no": 1,
        "source": "migration",
    }
    content: dict[str, Any] = {
        "prompt_template": 'Review \u2713 "quoted"',
        "model_backend_id": model_backend_id,
        "agent_commands": ["pytest", "ruff"],
        "token_budget": 4096,
        "parameter_schema_id": parameter_schema_id,
        "input_schema_id": schema_id,
        "input_schema_version": "1.0",
        "output_schema_id": schema_id,
        "output_schema_version": "2.0",
        "schema_profile": "provider-strict",
        "required_environment_capabilities": ["docker", "gpu"],
    }
    migration_artifacts = module._build_inline_artifacts(**identity, content=module._InlineContent(**content))
    runtime_artifacts = runtime_agent_version.build_inline_version_artifacts(**identity, content=runtime_agent_version.InlineVersionContent(**content))
    assert migration_artifacts["resolved_json"] == runtime_artifacts.resolved_json
    assert migration_artifacts["resolved_text"] == runtime_agent_version.canonical_json_text(runtime_artifacts.resolved_json)
    assert migration_artifacts["resolved_digest"] == runtime_artifacts.resolved_digest
    assert migration_artifacts["bundle_text"] == runtime_artifacts.bundle_text
    assert migration_artifacts["bundle_digest"] == runtime_artifacts.bundle_digest
    minimal_content = {
        **content,
        "model_backend_id": None,
        "agent_commands": None,
        "token_budget": None,
        "parameter_schema_id": None,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "schema_profile": None,
        "required_environment_capabilities": None,
    }
    minimal_migration = module._build_inline_artifacts(**identity, content=module._InlineContent(**minimal_content))
    minimal_runtime = runtime_agent_version.build_inline_version_artifacts(**identity, content=runtime_agent_version.InlineVersionContent(**minimal_content))
    assert minimal_migration["resolved_digest"] == minimal_runtime.resolved_digest
    assert minimal_migration["bundle_digest"] == minimal_runtime.bundle_digest


def test_frozen_schema_pair_normalisation_matches_runtime_module() -> None:
    module = _load_migration()
    agent_id = uuid.uuid4()
    version_id = uuid.uuid4()
    org_id = uuid.uuid4()
    identity: dict[str, Any] = {
        "agent_id": agent_id,
        "version_id": version_id,
        "organisation_id": org_id,
        "version_no": 1,
        "source": "migration",
    }
    content: dict[str, Any] = {
        "prompt_template": "prompt",
        "input_schema_id": None,
        "input_schema_version": "latest",
        "output_schema_id": uuid.uuid4(),
        "output_schema_version": None,
    }
    migration_artifacts = module._build_inline_artifacts(**identity, content=module._InlineContent(**content))
    runtime_artifacts = runtime_agent_version.build_inline_version_artifacts(**identity, content=runtime_agent_version.InlineVersionContent(**content))
    assert migration_artifacts["resolved_json"] == runtime_artifacts.resolved_json
    assert migration_artifacts["resolved_digest"] == runtime_artifacts.resolved_digest
    assert migration_artifacts["bundle_text"] == runtime_artifacts.bundle_text
    assert migration_artifacts["bundle_digest"] == runtime_artifacts.bundle_digest
    assert runtime_artifacts.resolved_json["input_schema_version"] is None
    assert runtime_artifacts.resolved_json["output_schema_id"] is None


def test_json_coercion_helpers_cover_null_list_and_json_text() -> None:
    module = _load_migration()
    assert module._agent_commands(None) is None
    assert module._agent_commands(["run"]) == ["run"]
    assert module._agent_commands('["json-command"]') == ["json-command"]
    assert not module._capabilities(None)
    assert module._capabilities(["git"]) == ["git"]
    assert module._capabilities('["json-capability"]') == ["json-capability"]
    assert module._uuid_str(None) is None
    assert module._uuid_str(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"


def test_backfill_agent_rows_with_no_rows_is_a_noop() -> None:
    module = _load_migration()
    assert module.backfill_agent_rows(SimpleNamespace(), []) == (0, 0, 0)


def test_upgrade_skips_non_postgres_and_runs_on_empty_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    sqlite_bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    monkeypatch.setattr(module.op, "get_bind", lambda: sqlite_bind)
    module.upgrade()

    executed: list[str] = []

    class _FakeResult:
        def all(self) -> list[Any]:
            return []

    class _FakeBind:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, statement: Any) -> _FakeResult:
            executed.append(str(statement))
            return _FakeResult()

    monkeypatch.setattr(module.op, "get_bind", lambda: _FakeBind())
    module.upgrade()
    assert len(executed) == 1
    assert "FROM public.agents" in executed[0]


def test_downgrade_is_a_non_destructive_noop() -> None:
    module = _load_migration()
    assert module.downgrade() is None
