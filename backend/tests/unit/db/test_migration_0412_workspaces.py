"""Migration 0412 adds workspaces and pipeline workspace containment, expand-only (FAR-3678)."""

from __future__ import annotations

from pathlib import Path

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0412_workspaces.py"


def test_revision_is_the_single_linear_head_and_expand_only() -> None:
    assert assert_single_linear_head(script_directory()) == "0412_workspaces"
    assert not classify_file(_MIGRATION_PATH)


def test_migration_seeds_default_workspace_and_backfills_in_batches() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "'Default', 'Default workspace', 'org'" in source
    assert "workspace_id IS NULL" in source
    assert "ck_pipelines_workspace_id_required" in source
    assert "rls_team_isolation" in source
