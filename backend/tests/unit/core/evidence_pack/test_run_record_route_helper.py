"""Unit tests for the evidence-pack run-record loader (FAR-2814).

Hermetic: the route's session factory and RLS setter are stubbed, so the helper
that reads the run row and turns it into a signed ``extra_files`` entry is
exercised without a database (the end-to-end proof lives in
``tests/integration/test_evidence_pack_run_record_e2e.py``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.api.routes import audit as audit_route
from farna.binding_snapshot.build import build_slot_snapshots
from farna.binding_snapshot_identity import compute_binding_snapshot_digest
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK
from farna.db.crud.observation_capture import CaptureDegradedSummary

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_MINTED_AT = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
_RAW_AUTHORIZATION = "Bearer ghp_00112233445566778899aabbccddeeff00112233"
_RAW_API_KEY = "sk-live-raw-binding-secret"


class _FakeBegin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    last_pipeline_snapshot_options: list[object] | None = None

    def __init__(self, run: Any, snapshot: Any = None, snapshot_rows: list[Any] | None = None) -> None:
        self._run = run
        self._snapshot = snapshot
        self._snapshot_rows = snapshot_rows or []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _FakeBegin:
        return _FakeBegin()

    async def get(self, model: object, _run_id: object, *, options: object = None) -> Any:
        from farna.db.models.pipeline_snapshot import PipelineSnapshot

        if model is PipelineSnapshot:
            if options is not None:
                type(self).last_pipeline_snapshot_options = list(options)
            return self._snapshot
        return self._run

    async def execute(self, _statement: object) -> _FakeResult:
        return _FakeResult(self._snapshot_rows)


class _FakeFactory:
    def __init__(self, run: Any, snapshot: Any = None, snapshot_rows: list[Any] | None = None) -> None:
        self._run = run
        self._snapshot = snapshot
        self._snapshot_rows = snapshot_rows or []

    def __call__(self) -> _FakeSession:
        return _FakeSession(self._run, self._snapshot, self._snapshot_rows)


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


async def _call(run: Any, snapshot: Any = None, snapshot_rows: list[Any] | None = None) -> tuple[dict[str, bytes], Any]:
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(run, snapshot, snapshot_rows)),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
    ):
        return await audit_route._build_run_record_extra_files(MagicMock(), ORG, RUN_ID)


async def _call_redacted(run: Any, snapshot: Any = None, snapshot_rows: list[Any] | None = None) -> tuple[dict[str, bytes], set[str], Any]:
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(run, snapshot, snapshot_rows)),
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


def _credential_snapshot_rows() -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    for snapshot in build_slot_snapshots():
        record = snapshot.to_record()
        if snapshot.slot == "model_endpoint":
            record["binding_config"] = {
                **record["binding_config"],
                "model_backends": [
                    {
                        "model_backend_id": "backend-1",
                        "default_params": {
                            "headers": {"Authorization": _RAW_AUTHORIZATION},
                            "api_key": _RAW_API_KEY,
                        },
                    }
                ],
            }
        rows.append(SimpleNamespace(**record, run_id=RUN_ID, created_at=_MINTED_AT))
    return rows


class TestBuildRunRecordExtraFiles:
    async def test_returns_the_run_record_as_the_signed_extra_file(self) -> None:
        extra, summary = await _call(_run())

        assert list(extra) == [RUN_RECORD_FILE]
        assert summary.capture_degraded is False
        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["run_id"] == str(RUN_ID)
        assert record["status"] == "complete"
        assert record["run_classification"]["value"] == "delivered"
        assert "binding_snapshot" not in record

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
        _FakeSession.last_pipeline_snapshot_options = None
        extra, _summary = await _call(_run(), _fake_snapshot())

        options = _FakeSession.last_pipeline_snapshot_options
        assert options is not None
        assert len(options) == 1
        record = json.loads(extra[RUN_RECORD_FILE])
        provenance = record["agent_provenance"]
        assert provenance["pins"][0]["agent_name"] == "PR Reviewer"
        assert provenance["pins"][0]["resolved_digest"] == "a" * 64
        assert provenance["pins"][0]["bundle_digest"] == "b" * 64
        assert provenance["observed"]["run_status"] == "complete"

    async def test_extra_file_canonicalises_legacy_bootstrap_error_for_record_and_observed(self) -> None:
        extra, _summary = await _call(_run(error_code="missing_config"), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["error_code"] == "bootstrap.control_url_missing"
        observed = record["agent_provenance"]["observed"]
        assert observed["error_code"] == "bootstrap.control_url_missing"
        assert observed["bootstrap_outcome"] == "failed"
        assert observed["bootstrap_failure"] == {"code": "bootstrap.control_url_missing", "stage": "fetch"}

    async def test_snapshot_from_another_org_is_ignored(self) -> None:
        other_org = uuid.UUID("00000000-0000-0000-0000-0000000000ff")

        extra, _summary = await _call(_run(), _fake_snapshot(other_org))

        record = json.loads(extra[RUN_RECORD_FILE])
        assert "agent_provenance" not in record

    async def test_run_without_snapshot_id_omits_agent_provenance(self) -> None:
        extra, _summary = await _call(_run(snapshot_id=None), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        assert "agent_provenance" not in record

    async def test_redacted_extra_file_keeps_pin_digests_and_redacts_node_id(self) -> None:
        extra, fields, _summary = await _call_redacted(_run(), _fake_snapshot())

        record = json.loads(extra[RUN_RECORD_FILE])
        pin = record["agent_provenance"]["pins"][0]
        assert pin["node_id"] == REDACTED_SENTINEL
        assert pin["resolved_digest"] == "a" * 64
        assert pin["bundle_digest"] == "b" * 64
        assert "node_id" in fields

    async def test_signed_record_carries_the_snapshot_values_from_the_snapshot_rows(self) -> None:
        snapshots = build_slot_snapshots()
        snapshot_rows = [SimpleNamespace(**snapshot.to_record()) for snapshot in snapshots]

        extra, _summary = await _call(_run(), snapshot_rows=snapshot_rows)

        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["binding_snapshot"]["schema_version"] == "1"
        assert len(record["binding_snapshot"]["slots"]) == len(snapshots)
        assert record["binding_snapshot"]["slots"][0]["slot"] == "agent_runtime"
        assert record["binding_snapshot"]["slots"][1]["slot"] == "model_endpoint"
        assert record["binding_snapshot"]["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(record["binding_snapshot"])
        assert record["binding_snapshot"]["snapshot_identity_provenance"]["snapshot_digest"] == {
            "provenance_class": "derived",
            "method": "binding_snapshot.canonical_digest",
        }

    async def test_signed_record_carries_snapshot_identity_and_provenance_from_the_rows(self) -> None:
        snapshot_rows = _credential_snapshot_rows()

        extra, _summary = await _call(_run(), snapshot_rows=snapshot_rows)

        record = json.loads(extra[RUN_RECORD_FILE])
        snapshot = record["binding_snapshot"]
        assert snapshot["snapshot_identity"]["run_id"] == str(RUN_ID)
        assert snapshot["snapshot_identity"]["minted_at"] == _MINTED_AT.isoformat()
        assert snapshot["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(snapshot)
        provenance = snapshot["snapshot_identity_provenance"]
        assert provenance["run_id"] == {"provenance_class": "observed"}
        assert provenance["minted_at"] == {"provenance_class": "observed"}
        assert provenance["snapshot_digest"] == {
            "provenance_class": "derived",
            "method": "binding_snapshot.canonical_digest",
        }
        model_slot = next(slot for slot in snapshot["slots"] if slot["slot"] == "model_endpoint")
        assert set(model_slot["model_identity_provenance"]) == {
            "model_requested_classes",
            "model_requested_identities",
            "model_served_identities",
            "model_identity_origins",
        }
        classes = {entry["provenance_class"] for entry in model_slot["model_identity_provenance"].values()}
        assert classes == {"unavailable"}
        assert model_slot["model_identity_provenance"]["model_served_identities"]["reason"]

    async def test_signed_record_masks_credential_binding_config_without_mutating_rows(self) -> None:
        snapshot_rows = _credential_snapshot_rows()

        extra, _summary = await _call(_run(), snapshot_rows=snapshot_rows)

        record_bytes = extra[RUN_RECORD_FILE]
        assert _RAW_AUTHORIZATION.encode() not in record_bytes
        assert _RAW_API_KEY.encode() not in record_bytes
        record = json.loads(record_bytes)
        model_slot = next(slot for slot in record["binding_snapshot"]["slots"] if slot["slot"] == "model_endpoint")
        backend = model_slot["binding_config"]["model_backends"][0]
        assert backend["default_params"]["headers"]["Authorization"] == f"Bearer {SENSITIVE_VALUE_MASK}"
        assert backend["default_params"]["api_key"] == SENSITIVE_VALUE_MASK
        assert record["binding_snapshot"]["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(record["binding_snapshot"])
        stored_row = next(row for row in snapshot_rows if row.slot == "model_endpoint")
        stored_backend = stored_row.binding_config["model_backends"][0]
        assert stored_backend["default_params"]["headers"]["Authorization"] == _RAW_AUTHORIZATION
        assert stored_backend["default_params"]["api_key"] == _RAW_API_KEY


def _degraded_summary() -> CaptureDegradedSummary:
    return CaptureDegradedSummary(
        capture_degraded=True,
        degraded_capture_count=2,
        degraded_capture_classes=("approval", "configuration_snapshot"),
    )


async def test_signed_record_carries_the_capture_degraded_marker() -> None:
    degraded = _degraded_summary()
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(_run())),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
        patch.object(audit_route, "summarize_run_capture_degradation", new=AsyncMock(return_value=degraded)),
    ):
        extra, returned = await audit_route._build_run_record_extra_files(MagicMock(), ORG, RUN_ID)

    record = json.loads(extra[RUN_RECORD_FILE])
    assert record["capture_degraded"] is True
    assert record["degraded_capture_count"] == 2
    assert record["degraded_capture_classes"] == ["approval", "configuration_snapshot"]
    assert returned == degraded
    assert record["status"] == "complete"
    assert record["capture_degraded"] is True

    # Negative control: a clean run record carries no capture-degraded marker.
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(_run())),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
        patch.object(audit_route, "summarize_run_capture_degradation", new=AsyncMock(return_value=CaptureDegradedSummary())),
    ):
        clean_extra, _clean_returned = await audit_route._build_run_record_extra_files(MagicMock(), ORG, RUN_ID)
    clean_record = json.loads(clean_extra[RUN_RECORD_FILE])
    assert "capture_degraded" not in clean_record


async def test_redacted_record_keeps_the_capture_degraded_marker() -> None:
    degraded = _degraded_summary()
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(_run())),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
        patch.object(audit_route, "summarize_run_capture_degradation", new=AsyncMock(return_value=degraded)),
    ):
        extra, _fields, returned = await audit_route._build_redacted_run_record_extra_files(MagicMock(), ORG, RUN_ID, frozenset(audit_route.PACK_REDACTION_CLASSES))

    record = json.loads(extra[RUN_RECORD_FILE])
    assert record["capture_degraded"] is True
    assert record["degraded_capture_classes"] == ["approval", "configuration_snapshot"]
    assert returned == degraded
