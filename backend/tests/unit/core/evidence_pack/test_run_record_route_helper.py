"""Unit tests for the evidence-pack run-record loader (FAR-2814).

Hermetic: the route's session factory and RLS setter are stubbed, so the helper
that reads the run row and turns it into a signed ``extra_files`` entry is
exercised without a database (the end-to-end proof lives in
``tests/integration/test_evidence_pack_run_record_e2e.py``).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.api.routes import audit as audit_route
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_redaction import REDACTED_SENTINEL

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")


class _FakeBegin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, run: Any, snapshot: Any = None) -> None:
        self._run = run
        self._snapshot = snapshot

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _FakeBegin:
        return _FakeBegin()

    async def get(self, model: object, _run_id: object) -> Any:
        from farna.db.models.pipeline_snapshot import PipelineSnapshot

        if model is PipelineSnapshot:
            return self._snapshot
        return self._run


class _FakeFactory:
    def __init__(self, run: Any, snapshot: Any = None) -> None:
        self._run = run
        self._snapshot = snapshot

    def __call__(self) -> _FakeSession:
        return _FakeSession(self._run, self._snapshot)


_DEFAULT_SNAPSHOT_ID = object()


def _run(*, organisation_id: uuid.UUID = ORG, snapshot_id: Any = _DEFAULT_SNAPSHOT_ID, error_code: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=RUN_ID,
        organisation_id=organisation_id,
        run_number=1,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4() if snapshot_id is _DEFAULT_SNAPSHOT_ID else snapshot_id,
        trigger_type="manual",
        execution_origin=None,
        status="complete",
        created_at=None,
        started_at=None,
        completed_at=None,
        error_code=error_code,
        error_detail=None,
        work_intact=True,
        total_cost_usd=None,
        total_tokens=None,
        owner_team_id=None,
        run_classification={"value": "delivered"},
    )


async def _call(run: Any, snapshot: Any = None) -> dict[str, bytes]:
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(run, snapshot)),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
    ):
        return await audit_route._build_run_record_extra_files(MagicMock(), ORG, RUN_ID)


async def _call_redacted(run: Any, snapshot: Any = None) -> tuple[dict[str, bytes], set[str]]:
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(run, snapshot)),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
    ):
        return await audit_route._build_redacted_run_record_extra_files(MagicMock(), ORG, RUN_ID, frozenset(audit_route.PACK_REDACTION_CLASSES))


def _fake_snapshot(org_id: uuid.UUID = ORG) -> Any:
    from farna.db.models.pipeline_snapshot import PipelineSnapshot

    node_id = "44444444-4444-4444-8444-444444444444"
    return PipelineSnapshot(
        id=uuid.uuid4(),
        organisation_id=org_id,
        pipeline_id=uuid.uuid4(),
        snapshot_version=1,
        graph_json={"nodes": [], "edges": []},
        connector_bindings_json=[],
        schema_pins_json=[],
        prompt_pins_json=[],
        model_backend_pins_json=[],
        run_context_defaults={},
        agent_pins_json={
            "schemaVersion": 1,
            "nodes": {
                node_id: {
                    "node_id": node_id,
                    "agent_id": "11111111-1111-4111-8111-111111111111",
                    "agent_name": "PR Reviewer",
                    "agent_version_id": "22222222-2222-4222-8222-222222222222",
                    "agent_version_no": 3,
                    "kind": "harness",
                    "harness": "opencodev1",
                    "model_class": "builder",
                    "model_id": "router/builder",
                    "resolved_digest": "a" * 64,
                    "bundle_digest": "b" * 64,
                    "capabilities": ["harness:opencodev1"],
                    "snippets": [],
                    "files": [],
                    "mcp_servers": [],
                }
            },
        },
    )


class TestBuildRunRecordExtraFiles:
    async def test_returns_the_run_record_as_the_signed_extra_file(self) -> None:
        extra = await _call(_run())

        assert list(extra) == [RUN_RECORD_FILE]
        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["run_id"] == str(RUN_ID)
        assert record["status"] == "complete"
        assert record["run_classification"]["value"] == "delivered"

    async def test_missing_run_is_a_404_not_a_silent_empty_record(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await _call(None)

        assert exc_info.value.status_code == 404
        assert str(RUN_ID) in str(exc_info.value.detail)

    async def test_cross_org_run_is_a_404(self) -> None:
        other_org = uuid.UUID("00000000-0000-0000-0000-0000000000ff")

        with pytest.raises(HTTPException) as exc_info:
            await _call(_run(organisation_id=other_org))

        assert exc_info.value.status_code == 404

    async def test_extra_file_carries_snapshot_agent_pins(self) -> None:
        extra = await _call(_run(), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        provenance = record["agent_provenance"]
        assert provenance["pins"][0]["agent_name"] == "PR Reviewer"
        assert provenance["pins"][0]["resolved_digest"] == "a" * 64
        assert provenance["pins"][0]["bundle_digest"] == "b" * 64
        assert provenance["observed"]["run_status"] == "complete"

    async def test_extra_file_canonicalises_legacy_bootstrap_error_for_record_and_observed(self) -> None:
        extra = await _call(_run(error_code="missing_config"), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["error_code"] == "bootstrap.control_url_missing"
        observed = record["agent_provenance"]["observed"]
        assert observed["error_code"] == "bootstrap.control_url_missing"
        assert observed["bootstrap_outcome"] == "failed"
        assert observed["bootstrap_failure"] == {"code": "bootstrap.control_url_missing", "stage": "fetch"}

    async def test_snapshot_from_another_org_is_ignored(self) -> None:
        other_org = uuid.UUID("00000000-0000-0000-0000-0000000000ff")

        extra = await _call(_run(), _fake_snapshot(other_org))

        record = json.loads(extra[RUN_RECORD_FILE])
        assert "agent_provenance" not in record

    async def test_run_without_snapshot_id_omits_agent_provenance(self) -> None:
        extra = await _call(_run(snapshot_id=None), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        assert "agent_provenance" not in record

    async def test_redacted_extra_file_keeps_pin_digests_and_redacts_node_id(self) -> None:
        extra, fields = await _call_redacted(_run(), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        pin = record["agent_provenance"]["pins"][0]
        assert pin["node_id"] == REDACTED_SENTINEL
        assert pin["resolved_digest"] == "a" * 64
        assert pin["bundle_digest"] == "b" * 64
        assert "node_id" in fields
