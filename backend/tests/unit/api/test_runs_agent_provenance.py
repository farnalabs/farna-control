"""FAR-3530: run detail agent provenance and telemetry loader."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as SA_TimeoutError

from farna.api.mcp_tools import runs as mcp_runs_module
from farna.api.routes import runs as runs_module
from farna.auth.jwt import TenantPrincipal
from farna.db.crud.run_node_outputs import OutputsRlsMismatch
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

_ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
_ACCOUNT = uuid.UUID("00000000-0000-4000-8000-000000000002")
_PIPELINE = uuid.UUID("00000000-0000-4000-8000-000000000003")
_NODE = "44444444-4444-4444-8444-444444444444"
_RESOLVED_DIGEST = "a" * 64
_BUNDLE_DIGEST = "b" * 64


def _principal() -> TenantPrincipal:
    return TenantPrincipal(username="testuser", organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")


class _BeginCtx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeSession:
    def begin(self) -> _BeginCtx:
        return _BeginCtx()


class _SessionCtx:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> _FakeSession:
        return self._session

    async def __aexit__(self, *_exc: object) -> bool:
        return False


def _factory() -> MagicMock:
    return MagicMock(return_value=_SessionCtx(_FakeSession()))


def _pins_nodes() -> dict[str, Any]:
    return {
        _NODE: {
            "node_id": _NODE,
            "agent_id": "11111111-1111-4111-8111-111111111111",
            "agent_name": "PR Reviewer",
            "agent_version_id": "22222222-2222-4222-8222-222222222222",
            "agent_version_no": 3,
            "kind": "harness",
            "harness": "opencodev1",
            "model_class": "builder",
            "model_id": "router/builder",
            "bootstrap_version_requirement": "farna-bootstrapper>=0.5.1",
            "resolved_digest": _RESOLVED_DIGEST,
            "bundle_digest": _BUNDLE_DIGEST,
            "capabilities": ["harness:opencodev1"],
            "snippets": [],
            "files": [],
            "mcp_servers": [],
        }
    }


def _snapshot(*, pins: dict[str, Any] | None = None) -> PipelineSnapshot:
    return PipelineSnapshot(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_version=2,
        graph_json={"nodes": [], "edges": []},
        agent_pins_json=None if pins is None else {"schemaVersion": 1, "nodes": pins},
        environment_profile_pins_json=None,
    )


def _run(snapshot: PipelineSnapshot | None = None, **overrides: Any) -> Run:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": _ORG,
        "pipeline_id": _PIPELINE,
        "snapshot_id": snapshot.id if snapshot is not None else uuid.uuid4(),
        "status": "failed",
        "error_code": "bootstrap.digest_mismatch",
        "error_detail": "runner bundle bytes did not match the pinned digest",
        "langgraph_thread_id": "thread-1",
        "trigger_type": "manual",
        "run_number": 4,
        "queue_priority": 5,
    }
    values.update(overrides)
    run = Run(**values)
    if snapshot is not None:
        run.snapshot = snapshot
    return run


async def test_do_get_run_telemetry_returns_telemetry() -> None:
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()),
        patch.object(runs_module, "read_run_telemetry", new=AsyncMock(return_value={_NODE: {"exit_code": 0}})),
    ):
        telemetry = await runs_module._do_get_run_telemetry(_factory(), _principal(), uuid.uuid4())

    assert telemetry == {_NODE: {"exit_code": 0}}


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OperationalError("select 1", {}, Exception("db down")), id="operational-error"),
        pytest.param(SA_TimeoutError("pool timeout"), id="pool-timeout"),
    ],
)
async def test_do_get_run_telemetry_degrades_on_transient_db_error(error: Exception) -> None:
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()),
        patch.object(runs_module, "read_run_telemetry", new=AsyncMock(side_effect=error)),
    ):
        telemetry = await runs_module._do_get_run_telemetry(_factory(), _principal(), uuid.uuid4())

    assert telemetry is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OutputsRlsMismatch("tenant mismatch"), id="rls-mismatch"),
        pytest.param(ProgrammingError("select 1", {}, Exception("bad query")), id="programming-error"),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
async def test_do_get_run_telemetry_propagates_non_transient_faults(error: BaseException) -> None:
    with (
        patch.object(runs_module, "set_rls_org", new=AsyncMock()),
        patch.object(runs_module, "read_run_telemetry", new=AsyncMock(side_effect=error)),
        pytest.raises(type(error)),
    ):
        await runs_module._do_get_run_telemetry(_factory(), _principal(), uuid.uuid4())


def test_attached_snapshot_returns_the_loaded_snapshot() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)

    assert runs_module._attached_snapshot(run) is snapshot


def test_attached_snapshot_is_none_for_non_orm_and_unloaded_snapshots() -> None:
    assert runs_module._attached_snapshot(SimpleNamespace(snapshot_id=uuid.uuid4())) is None
    assert runs_module._attached_snapshot(_run()) is None
    assert runs_module._attached_snapshot(MagicMock()) is None
    assert runs_module._attached_snapshot(_snapshot()) is None


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        pytest.param(_snapshot(pins=_pins_nodes()), True, id="with-pins"),
        pytest.param(_snapshot(), False, id="no-pin-json"),
        pytest.param(SimpleNamespace(agent_pins_json={"nodes": []}), False, id="empty-nodes"),
        pytest.param(SimpleNamespace(agent_pins_json={"nodes": ["bad"]}), False, id="non-mapping-nodes"),
        pytest.param(SimpleNamespace(agent_pins_json=None), False, id="null-pin-json"),
    ],
)
def test_snapshot_has_agent_pins_only_when_nodes_are_populated(snapshot: Any, expected: bool) -> None:
    assert runs_module._snapshot_has_agent_pins(snapshot) is expected


def test_build_run_response_exposes_agent_provenance_when_snapshot_has_pins() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)

    response = runs_module._build_run_response(
        run,
        outputs_json={_NODE: {"status": "complete", "summary": "Opened PR", "pr_url": "https://github.com/farnalabs/farna-control/pull/7"}},
        telemetry={_NODE: {"exit_code": 78}},
    )

    provenance = response.agent_provenance
    assert provenance is not None
    assert len(provenance.pins) == 1
    pin = provenance.pins[0]
    assert pin.agent_name == "PR Reviewer"
    assert pin.bundle_digest == _BUNDLE_DIGEST
    assert provenance.observed.exit_codes[0].exit_code == 78
    assert provenance.observed.bootstrap_failure is not None
    assert provenance.observed.bootstrap_failure.stage == "bootstrap"
    assert provenance.reported.outputs[0].pr_url == "https://github.com/farnalabs/farna-control/pull/7"


def test_build_run_response_omits_agent_provenance_without_pins() -> None:
    response = runs_module._build_run_response(_run())

    assert response.agent_provenance is None


def _governance_binding_snapshot(run: Run) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "snapshot_identity": {
            "run_id": str(run.id),
            "minted_at": "2026-12-21T10:00:00+00:00",
            "snapshot_digest": "sha256:" + "c" * 64,
        },
        "slots": [
            {
                "slot": "execution_environment",
                "contract_version": "1.0",
                "adapter_identifier": "unbound:execution_environment",
                "adapter_version": "0",
                "adapter_digest": "sha256:" + "a" * 64,
                "manifest_digest": "sha256:" + "b" * 64,
                "resolved_capabilities": [],
                "capability_deltas": [],
                "model_requested_classes": [],
                "model_requested_identities": [],
                "model_served_identities": [],
                "model_identity_origins": [],
                "model_identity_provenance": {},
                "binding_config": {
                    "environment_profile": {"provider_type": "e2b", "network_policy": "none"},
                    "egress_mediation": {"mode": "required", "mediated": False, "network": None, "error": None},
                    "conformance_agents": [
                        {
                            "agent_id": "11111111-1111-4111-8111-111111111111",
                            "present": True,
                            "registry_gated": False,
                            "connector_type_refs": ["github"],
                        }
                    ],
                    "conformance_connectors": [
                        {
                            "connector_instance_id": "66666666-6666-4666-8666-666666666666",
                            "present": True,
                            "status": "active",
                            "connector_type_id": "github",
                            "allowed_operations": ["read"],
                        }
                    ],
                },
            }
        ],
    }


def test_build_run_response_exposes_governance_posture_from_frozen_records() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)
    binding_snapshot = _governance_binding_snapshot(run)

    response = runs_module._build_run_response(run, binding_snapshot=binding_snapshot, historical_read=True)

    posture = response.governance_posture
    assert posture is not None
    assert posture.run_id == str(run.id)
    assert posture.requested_target.provenance_class == "unavailable"
    assert posture.credential_scope.provenance_class == "derived"
    assert posture.credential_scope.value["runtime_tier"] == "e2b"
    assert posture.credential_scope.value["connectors"][0]["connector_type_id"] == "github"
    assert posture.run_scope.provenance_class == "derived"
    assert posture.run_scope.value["granted_connector_types"] == ["github"]
    assert posture.launched_config_verification.value["verification_state"] == "consistent"
    assert posture.egress_posture.value["posture"] == "enforced_by_substrate"
    assert posture.node_start_conformance_revalidation.provenance_class == "unavailable"


def test_build_run_response_omits_governance_posture_on_non_historical_responses() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)

    response = runs_module._build_run_response(run)

    assert response.governance_posture is None


def test_build_run_response_governance_posture_is_unverifiable_when_a_frozen_pin_is_malformed() -> None:
    snapshot = _snapshot(pins={**_pins_nodes(), "bad-node": "corrupt-entry"})
    run = _run(snapshot)
    binding_snapshot = _governance_binding_snapshot(run)

    response = runs_module._build_run_response(run, binding_snapshot=binding_snapshot, historical_read=True)

    assert response.agent_provenance is not None
    assert response.agent_provenance.pins
    assert response.governance_posture is not None
    assert response.governance_posture.launched_config_verification.value["verification_state"] == "unverifiable"


def test_build_run_response_governance_posture_is_unverifiable_when_environment_profile_pins_are_malformed() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    snapshot.environment_profile_pins_json = {"schemaVersion": 1, "leaves": {_NODE: "corrupt-leaf"}}
    run = _run(snapshot)
    binding_snapshot = _governance_binding_snapshot(run)

    response = runs_module._build_run_response(run, binding_snapshot=binding_snapshot, historical_read=True)

    assert response.governance_posture is not None
    assert response.governance_posture.launched_config_verification.value["verification_state"] == "unverifiable"


def test_build_run_response_governance_posture_is_honest_without_binding_snapshot() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)

    response = runs_module._build_run_response(run, historical_read=True)

    posture = response.governance_posture
    assert posture is not None
    assert posture.credential_scope.provenance_class == "unavailable"
    assert posture.run_scope.provenance_class == "unavailable"
    assert posture.egress_posture.provenance_class == "unavailable"
    assert posture.launched_config_verification.value["verification_state"] == "unverifiable"


def test_build_run_response_canonicalises_legacy_bootstrap_error_for_top_level_and_observed() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot, error_code="digest_mismatch")

    response = runs_module._build_run_response(run)

    assert response.error_code == "bootstrap.digest_mismatch"
    assert response.agent_provenance is not None
    assert response.agent_provenance.observed.error_code == "bootstrap.digest_mismatch"
    assert response.agent_provenance.observed.bootstrap_failure is not None
    assert response.agent_provenance.observed.bootstrap_failure.code == "bootstrap.digest_mismatch"
    assert response.agent_provenance.observed.bootstrap_failure.stage == "bootstrap"


async def test_get_run_status_reads_telemetry_only_when_snapshot_has_pins() -> None:
    snapshot = _snapshot(pins=_pins_nodes())
    run = _run(snapshot)
    with (
        patch.object(runs_module, "_do_get_run_with_gate", new=AsyncMock(return_value=(run, False))),
        patch.object(runs_module, "_do_get_binding_snapshot", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_child_run_rollup", new=AsyncMock(return_value=(Decimal(0), 0))),
        patch.object(runs_module, "_do_get_otel_endpoint", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_run_observability", new=AsyncMock(return_value=(None, None, None))),
        patch.object(runs_module, "_do_get_workspace_inputs", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_capability_deltas", new=AsyncMock(return_value=[])),
        patch.object(runs_module, "_do_get_deadline_triage", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_run_outputs", new=AsyncMock(return_value={})),
        patch.object(runs_module, "_do_get_run_telemetry", new=AsyncMock(return_value={_NODE: {"exit_code": 0}})),
        patch.object(runs_module, "_do_get_trace_refs", new=AsyncMock(return_value=None)),
    ):
        response = await runs_module.get_run_status(uuid.uuid4(), factory=_factory(), principal=_principal())

    assert response.agent_provenance is not None
    assert response.agent_provenance.pins[0].agent_name == "PR Reviewer"
    assert response.agent_provenance.observed.exit_codes[0].exit_code == 0


async def test_get_run_status_skips_telemetry_when_snapshot_has_no_pins() -> None:
    run = _run()
    telemetry_loader = AsyncMock(return_value=None)
    with (
        patch.object(runs_module, "_do_get_run_with_gate", new=AsyncMock(return_value=(run, False))),
        patch.object(runs_module, "_do_get_binding_snapshot", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_child_run_rollup", new=AsyncMock(return_value=(Decimal(0), 0))),
        patch.object(runs_module, "_do_get_otel_endpoint", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_run_observability", new=AsyncMock(return_value=(None, None, None))),
        patch.object(runs_module, "_do_get_workspace_inputs", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_capability_deltas", new=AsyncMock(return_value=[])),
        patch.object(runs_module, "_do_get_deadline_triage", new=AsyncMock(return_value=None)),
        patch.object(runs_module, "_do_get_run_outputs", new=AsyncMock(return_value={})),
        patch.object(runs_module, "_do_get_run_telemetry", new=telemetry_loader),
        patch.object(runs_module, "_do_get_trace_refs", new=AsyncMock(return_value=None)),
    ):
        response = await runs_module.get_run_status(uuid.uuid4(), factory=_factory(), principal=_principal())

    telemetry_loader.assert_not_awaited()
    assert response.agent_provenance is None


def test_build_list_item_canonicalises_legacy_bootstrap_error_code() -> None:
    run = _run(error_code="digest_mismatch")
    ctx = runs_module._ListPageContext(child_rollup={}, account_labels={}, trigger_labels={}, active_count=0, concurrency_limit=None)

    item = runs_module._build_list_item(run, ctx)

    assert item["error_code"] == "bootstrap.digest_mismatch"


def test_mcp_run_surfaces_canonicalise_legacy_bootstrap_error_code() -> None:
    run = SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=_PIPELINE,
        status="failed",
        trigger_type="manual",
        execution_origin=None,
        run_number=1,
        queue_priority=5,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        started_at=None,
        completed_at=None,
        error_code="digest_mismatch",
        error_detail="boom",
        total_cost_usd=None,
        run_classification=None,
    )

    item = mcp_runs_module._mcp_run_item(run, {})
    status = mcp_runs_module._run_status_base(run)

    assert item["error_code"] == "bootstrap.digest_mismatch"
    assert status["error_code"] == "bootstrap.digest_mismatch"


async def test_mcp_run_resource_canonicalises_legacy_bootstrap_error_code() -> None:
    run = SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=_PIPELINE,
        status="failed",
        trigger_type="manual",
        execution_origin=None,
        queue_priority=5,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        error_code="digest_mismatch",
        error_detail="boom",
        total_cost_usd=None,
        cost_breakdown=None,
    )
    session = AsyncMock()

    @asynccontextmanager
    async def _fake_session(_org: Any) -> Any:
        yield session

    with (
        patch.object(mcp_runs_module, "validate_current_auth", new=AsyncMock(return_value=True)),
        patch.object(mcp_runs_module, "_resource_node_scope_error", return_value=None),
        patch.object(mcp_runs_module, "_ctx_org_id_val", return_value=_ORG),
        patch.object(mcp_runs_module, "_session", new=_fake_session),
        patch.object(mcp_runs_module, "get_run", new=AsyncMock(return_value=run)),
        patch.object(mcp_runs_module, "_run_owner_team_id", new=AsyncMock(return_value=None)),
        patch.object(mcp_runs_module, "_team_scoped_key_mismatch", return_value=False),
        patch("farna.db.crud.run.get_child_run_rollup", new=AsyncMock(return_value={})),
    ):
        text = await mcp_runs_module.resource_run(str(run.id))

    assert "Error: bootstrap.digest_mismatch" in text
