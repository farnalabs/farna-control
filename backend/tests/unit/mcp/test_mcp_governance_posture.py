from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from farna.api.mcp_tools import runs as mcp_runs_module
from farna.core.governance_posture import (
    REASON_POSTURE_NOT_SUPPLIED,
    REASON_POSTURE_READ_FAILED,
    serialize_governance_posture,
)
from farna.core.run_field_provenance import serialize_run_agent_provenance
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

_ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-4000-8000-000000000003")
_NODE = "44444444-4444-4444-8444-444444444444"
_AGENT_ID = "11111111-1111-4111-8111-111111111111"
_VERSION_ID = "22222222-2222-4222-8222-222222222222"


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, candidate: Any) -> None:
        self.candidate = candidate
        self.get_calls = 0

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def get(self, *_args: Any, **_kwargs: Any) -> Any:
        self.get_calls += 1
        return self.candidate


def _snapshot(org_id: uuid.UUID = _ORG) -> PipelineSnapshot:
    return PipelineSnapshot(
        id=uuid.uuid4(),
        organisation_id=org_id,
        pipeline_id=_PIPELINE,
        snapshot_version=2,
        graph_json={"nodes": [], "edges": []},
        agent_pins_json={
            "schemaVersion": 1,
            "nodes": {
                _NODE: {
                    "node_id": _NODE,
                    "agent_id": _AGENT_ID,
                    "agent_version_id": _VERSION_ID,
                    "kind": "harness",
                    "harness": "opencodev1",
                    "resolved_digest": "a" * 64,
                    "bundle_digest": "b" * 64,
                    "capabilities": [],
                    "snippets": [],
                    "files": [],
                    "mcp_servers": [],
                }
            },
        },
        environment_profile_pins_json=None,
    )


def _run(snapshot: PipelineSnapshot | None) -> Run:
    return Run(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=snapshot.id if snapshot is not None else uuid.uuid4(),
        status="complete",
        trigger_type="manual",
        run_number=1,
        queue_priority=5,
        execution_origin=None,
    )


def _binding_snapshot(run: Run) -> dict[str, Any]:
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
                "binding_config": {
                    "environment_profile": {"provider_type": "e2b", "network_policy": "none"},
                    "egress_mediation": {"mode": "required", "mediated": False, "network": None, "error": None},
                    "conformance_agents": [
                        {
                            "agent_id": _AGENT_ID,
                            "present": True,
                            "registry_gated": False,
                            "connector_type_refs": ["github"],
                        }
                    ],
                    "conformance_connectors": [],
                },
            }
        ],
    }


async def test_load_governance_posture_reads_frozen_snapshot_and_binding_records() -> None:
    snapshot = _snapshot()
    run = _run(snapshot)
    binding_snapshot = _binding_snapshot(run)
    session = _FakeSession(snapshot)
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(return_value=("rows",))),
        patch("farna.core.binding_snapshot_render.render_binding_snapshot_payload", return_value=binding_snapshot),
    ):
        posture = await mcp_runs_module._load_governance_posture(session, run, _ORG)

    expected = serialize_governance_posture(
        run,
        agent_provenance=serialize_run_agent_provenance(snapshot, run=run),
        binding_snapshot=binding_snapshot,
    )
    assert posture == expected
    assert posture["credential_scope"]["provenance_class"] == "derived"
    assert posture["credential_scope"]["value"]["runtime_tier"] == "e2b"
    assert posture["launched_config_verification"]["value"]["verification_state"] == "consistent"
    assert posture["egress_posture"]["value"]["posture"] == "enforced_by_substrate"


async def test_load_governance_posture_marks_malformed_frozen_pins_unverifiable() -> None:
    snapshot = _snapshot()
    snapshot.environment_profile_pins_json = {"schemaVersion": 1, "leaves": {_NODE: "corrupt-leaf"}}
    run = _run(snapshot)
    binding_snapshot = _binding_snapshot(run)
    session = _FakeSession(snapshot)
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(return_value=("rows",))),
        patch("farna.core.binding_snapshot_render.render_binding_snapshot_payload", return_value=binding_snapshot),
    ):
        posture = await mcp_runs_module._load_governance_posture(session, run, _ORG)

    assert posture["launched_config_verification"]["value"]["verification_state"] == "unverifiable"


async def test_load_governance_posture_ignores_a_snapshot_from_another_organisation() -> None:
    foreign = _snapshot(org_id=uuid.uuid4())
    run = _run(None)
    binding_snapshot = _binding_snapshot(run)
    session = _FakeSession(foreign)
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(return_value=None)),
        patch("farna.core.binding_snapshot_render.render_binding_snapshot_payload", return_value=binding_snapshot),
    ):
        posture = await mcp_runs_module._load_governance_posture(session, run, _ORG)

    assert posture["launched_config_verification"]["value"]["verification_state"] == "unverifiable"
    assert not posture["launched_config_verification"]["value"]["snapshot_pins"]
    assert posture["credential_scope"]["provenance_class"] == "derived"


async def test_load_governance_posture_without_snapshot_id_skips_the_snapshot_read() -> None:
    run = _run(None)
    run.snapshot_id = None
    session = _FakeSession(_snapshot())
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(return_value=None)),
        patch("farna.core.binding_snapshot_render.render_binding_snapshot_payload", return_value=None),
    ):
        posture = await mcp_runs_module._load_governance_posture(session, run, _ORG)

    assert session.get_calls == 0
    assert posture["credential_scope"]["provenance_class"] == "unavailable"
    assert posture["requested_target"]["provenance_class"] == "unavailable"


async def test_load_governance_posture_logs_and_degrades_when_the_frozen_read_fails() -> None:
    run = _run(None)
    session = _FakeSession(_snapshot())
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(side_effect=RuntimeError("boom"))),
        patch.object(mcp_runs_module._log, "warning") as warning,
    ):
        posture = await mcp_runs_module._load_governance_posture(session, run, _ORG)

    warning.assert_called_once()
    assert posture["requested_target"]["provenance_class"] == "unavailable"
    assert posture["credential_scope"]["provenance_class"] == "unavailable"
    assert posture["credential_scope"]["reason"] == REASON_POSTURE_READ_FAILED
    assert posture["egress_posture"]["reason"] == REASON_POSTURE_READ_FAILED
    assert posture["launched_config_verification"]["reason"] == REASON_POSTURE_READ_FAILED


async def test_load_governance_posture_propagates_programming_error() -> None:
    from sqlalchemy.exc import ProgrammingError

    run = _run(None)
    session = _FakeSession(_snapshot())
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(side_effect=ProgrammingError("stmt", {}, Exception("missing table")))),
        pytest.raises(ProgrammingError),
    ):
        await mcp_runs_module._load_governance_posture(session, run, _ORG)


async def test_load_governance_posture_propagates_cancellation() -> None:
    run = _run(None)
    session = _FakeSession(_snapshot())
    with (
        patch("farna.binding_snapshot.load_run_binding_snapshot_in_session", AsyncMock(side_effect=__import__("asyncio").CancelledError())),
        pytest.raises(__import__("asyncio").CancelledError),
    ):
        await mcp_runs_module._load_governance_posture(session, run, _ORG)


def _base_run() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=_PIPELINE,
        status="complete",
        trigger_type="manual",
        execution_origin=None,
        queue_priority=5,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        started_at=None,
        completed_at=None,
        error_code=None,
        error_detail=None,
        total_cost_usd=None,
        run_classification=None,
    )


def test_run_status_base_uses_the_supplied_governance_posture() -> None:
    run = _base_run()
    supplied = {"schema_version": "1", "run_id": str(run.id)}

    result = mcp_runs_module._run_status_base(run, supplied)

    assert result["governance_posture"] == supplied


def test_run_status_base_composes_an_honest_default_posture_when_not_supplied() -> None:
    run = _base_run()

    result = mcp_runs_module._run_status_base(run)

    posture = result["governance_posture"]
    assert posture["schema_version"] == "1"
    assert posture["run_id"] == str(run.id)
    assert posture["requested_target"]["provenance_class"] == "unavailable"
    assert posture["credential_scope"]["provenance_class"] == "unavailable"
    assert posture["credential_scope"]["reason"] == REASON_POSTURE_NOT_SUPPLIED
    assert posture["run_scope"]["reason"] == REASON_POSTURE_NOT_SUPPLIED
    assert posture["egress_posture"]["reason"] == REASON_POSTURE_NOT_SUPPLIED
