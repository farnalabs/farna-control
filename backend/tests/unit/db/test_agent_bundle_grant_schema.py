"""FAR-3521 - agent bundle grant model, tenant scope and migration metadata."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from farna.db import tenant_scope
from farna.db.models import AgentBundleGrant, Base
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0394_agent_bundle_grants.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0394_agent_bundle_grants", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_is_registered_and_exported() -> None:
    import farna.db.models as models

    assert Base.metadata.tables["agent_bundle_grants"] is AgentBundleGrant.__table__
    assert models.AgentBundleGrant is AgentBundleGrant
    assert "AgentBundleGrant" in models.__all__


def test_model_declares_run_cascade_version_restrict_and_snapshot_cascade() -> None:
    table = AgentBundleGrant.__table__
    fks = {constraint.name: constraint for constraint in table.foreign_key_constraints if constraint.name}
    assert fks["fk_agent_bundle_grants_run"].ondelete == "CASCADE"
    assert fks["fk_agent_bundle_grants_snapshot"].ondelete == "CASCADE"
    assert fks["fk_agent_bundle_grants_agent_version"].ondelete == "RESTRICT"
    assert {column.name for column in fks["fk_agent_bundle_grants_agent_version"].columns} == {"agent_version_id", "organisation_id"}
    assert {column.name for column in fks["fk_agent_bundle_grants_snapshot"].columns} == {"snapshot_id", "organisation_id"}


def test_agent_bundle_grants_is_declared_org_global() -> None:
    assert tenant_scope.scope_of("agent_bundle_grants") is tenant_scope.TenantScope.ORG_GLOBAL
    assert len(tenant_scope.justification_of("agent_bundle_grants")) >= 40


def test_migration_declares_identity_and_parent() -> None:
    module = _load_migration()
    assert module.revision == "0394_agent_bundle_grants"
    assert module.down_revision == "0393_snapshot_agent_pins"
    assert module._TABLE == "agent_bundle_grants"


def test_migration_passes_the_expand_only_gate() -> None:
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())
    assert head == "0420_definition_workspace_scope"
    assert head == "0420_definition_workspace_scope"


def test_migration_carries_claims_fks_rls_and_lookup_function() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation" in source
    assert "fk_agent_bundle_grants_run" in source
    assert "fk_agent_bundle_grants_agent_version" in source
    assert "fk_agent_bundle_grants_snapshot" in source
    assert "uq_agent_bundle_grants_live_attempt" in source
    assert "lookup_agent_bundle_grant_org" in source


@pytest.mark.parametrize(
    "column_name",
    [
        "run_id",
        "snapshot_id",
        "node_id",
        "attempt_id",
        "agent_version_id",
        "bundle_digest",
        "audience",
        "lookup_prefix",
        "hashed_secret",
        "expires_at",
        "revoked_at",
        "revoked_reason",
        "last_used_at",
    ],
    ids=[
        "run-id",
        "snapshot-id",
        "node-id",
        "attempt-id",
        "agent-version-id",
        "bundle-digest",
        "audience",
        "lookup-prefix",
        "hashed-secret",
        "expires-at",
        "revoked-at",
        "revoked-reason",
        "last-used-at",
    ],
)
def test_model_and_migration_share_every_grant_column(column_name: str) -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert column_name in AgentBundleGrant.__table__.c
    assert f'"{column_name}"' in source
