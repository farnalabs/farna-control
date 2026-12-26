"""FAR-3519 - snapshot agent pin model, tenant scope and migration metadata."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from farna.db import tenant_scope
from farna.db.models import Base, PipelineSnapshot, SnapshotAgentPin
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0393_snapshot_agent_pins.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0393_snapshot_agent_pins", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_is_registered_and_exported() -> None:
    import farna.db.models as models

    assert Base.metadata.tables["snapshot_agent_pins"] is SnapshotAgentPin.__table__
    assert models.SnapshotAgentPin is SnapshotAgentPin
    assert "SnapshotAgentPin" in models.__all__


def test_model_declares_snapshot_cascade_and_version_restrict() -> None:
    table = SnapshotAgentPin.__table__
    fks = {constraint.name: constraint for constraint in table.foreign_key_constraints if constraint.name}
    snapshot_fk = fks["fk_snapshot_agent_pins_snapshot"]
    assert snapshot_fk.ondelete == "CASCADE"
    version_fk = fks["fk_snapshot_agent_pins_agent_version"]
    assert version_fk.ondelete == "RESTRICT"
    assert {column.name for column in snapshot_fk.columns} == {"snapshot_id", "organisation_id"}
    assert {column.name for column in version_fk.columns} == {"agent_version_id", "organisation_id"}


def test_pipeline_snapshot_carries_agent_pins_json_and_id_org_unique() -> None:
    table = PipelineSnapshot.__table__
    assert "agent_pins_json" in table.c
    index_names = {index.name for index in table.indexes if index.name}
    assert "uq_pipeline_snapshots_id_organisation_id" in index_names


def test_snapshot_agent_pins_is_declared_org_global() -> None:
    assert tenant_scope.scope_of("snapshot_agent_pins") is tenant_scope.TenantScope.ORG_GLOBAL
    assert len(tenant_scope.justification_of("snapshot_agent_pins")) >= 40


def test_migration_declares_identity_and_parent() -> None:
    module = _load_migration()
    assert module.revision == "0393_snapshot_agent_pins"
    assert module.down_revision == "0402_agent_version_purge_triggers"
    assert module._TABLE == "snapshot_agent_pins"


def test_migration_passes_the_expand_only_gate() -> None:
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())
    assert isinstance(head, str)
    assert head


def test_migration_carries_pin_column_fks_rls_and_unique_index() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "agent_pins_json" in source
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation" in source
    assert "fk_snapshot_agent_pins_snapshot" in source
    assert "fk_snapshot_agent_pins_agent_version" in source
    assert 'ondelete="CASCADE"' in source
    assert 'ondelete="RESTRICT"' in source
    assert "uq_pipeline_snapshots_id_organisation_id" in source
    assert "uq_snapshot_agent_pins_snapshot_node" in source


def test_migration_grants_the_new_table() -> None:
    module = _load_migration()
    assert "__TABLE__" in module._GRANT_IF_ROLE_EXISTS
    assert module._TABLE == "snapshot_agent_pins"
    assert module._APP_ROLES == ("farna_control_app", "farna_control_system")


@pytest.mark.parametrize(
    "column_name",
    [
        "snapshot_id",
        "node_id",
        "agent_id",
        "agent_version_id",
        "agent_version_no",
        "parent_version_id",
        "kind",
        "harness",
        "model_class",
        "model_id",
        "resolved_digest",
        "bundle_digest",
        "bootstrap_version_requirement",
        "capabilities_json",
        "snippet_pins_json",
        "file_pins_json",
        "mcp_pins_json",
        "node_addendum_hash",
    ],
    ids=[
        "snapshot-id",
        "node-id",
        "agent-id",
        "agent-version-id",
        "agent-version-no",
        "parent-version-id",
        "kind",
        "harness",
        "model-class",
        "model-id",
        "resolved-digest",
        "bundle-digest",
        "bootstrap-version-requirement",
        "capabilities-json",
        "snippet-pins-json",
        "file-pins-json",
        "mcp-pins-json",
        "node-addendum-hash",
    ],
)
def test_model_and_migration_share_every_pin_column(column_name: str) -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert column_name in SnapshotAgentPin.__table__.c
    assert f'"{column_name}"' in source
