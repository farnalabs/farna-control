"""Unit tests for the audit evidence-pack + verification-key routes (FAR-1697).

Hermetic, DB-free: the session factory and the chain streamer are patched out,
and the signing key is supplied through a patched Settings namespace — so the
route is exercised end-to-end (stream -> sign -> publish) and the resulting
pack is then verified offline by an independent verifier.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

import farna.core.evidence_pack.build as evidence_build
import farna.core.evidence_pack.signing as evidence_signing
from farna.api.routes import audit as route
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    EvidenceSigningError,
    canonical_json_bytes,
    decode_ndjson,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import CAPTURE_DEGRADED_EXCLUSION_NOTE, EXCLUSION_MANIFEST_NOTE, PACK_EXCLUDED_FIELDS
from farna.core.hitl_manager.evidence import RUN_EVIDENCE_EVENT_TYPE
from farna.db.crud.observation_capture import CaptureDegradedSummary

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b3")

#: A stand-in for the run/delivery record the route builds from the run row. The
#: route's DB read is stubbed so this test stays hermetic; the record is a real
#: signed extra file and the pack is verified offline at the end of a call.
_RUN_RECORD_BYTES = b'{"record_version":"1","run_id":"00000000-0000-0000-0000-0000000000b3","status":"complete"}\n'


def _principal() -> TenantPrincipal:
    return TenantPrincipal(username="evidence-user", organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")


def _event(
    event_id: str = "evt-1",
    *,
    resource_type: str | None = "run",
    resource_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "event_type": "event.a",
        "actor_user_id": None,
        "resource_type": resource_type,
        "resource_id": str(_RUN_ID) if resource_id is None else resource_id,
        "payload_json": {},
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


async def _stream(*items: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    for item in items:
        yield item


def _linked_run_events(event_types: list[str]) -> list[dict[str, Any]]:
    """A correctly hash-linked run-scoped sequence, so offline verification is real."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, event_type in enumerate(event_types, start=1):
        event_id = f"evt-{index:03d}"
        created_at = f"2026-01-01T00:00:{index:02d}+00:00"
        payload: dict[str, Any] = {"seq": index}
        previous_hash = previous
        previous = compute_event_hash(event_type, None, "run", str(_RUN_ID), payload, None, previous_hash, event_id, str(_ORG), created_at)
        events.append(
            {
                "id": event_id,
                "event_type": event_type,
                "actor_user_id": None,
                "resource_type": "run",
                "resource_id": str(_RUN_ID),
                "payload_json": payload,
                "request_id": None,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    return events


def _settings_namespace(key_pem: str) -> SimpleNamespace:
    return SimpleNamespace(evidence_signing_key=key_pem, evidence_exporter_identity="route-test")


async def _call_pack(
    *,
    key_pem: str,
    stream: Any = None,
    run_id: str | None = str(_RUN_ID),
) -> dict[str, Any]:
    streamer = stream if stream is not None else (lambda **_: _stream(_event()))
    with (
        patch.object(route, "_audit_session_factory", return_value=MagicMock()),
        patch.object(
            route,
            "_build_run_record_extra_files",
            new=AsyncMock(return_value=({RUN_RECORD_FILE: _RUN_RECORD_BYTES}, CaptureDegradedSummary())),
        ),
        patch.object(route, "stream_export_chain", side_effect=streamer),
        patch.object(evidence_signing, "get_settings", lambda: _settings_namespace(key_pem)),
        patch.object(evidence_build, "get_settings", lambda: _settings_namespace(key_pem)),
    ):
        return await route.evidence_pack_endpoint(run_id=run_id, settings=MagicMock(), principal=_principal())


_DEGRADED_SUMMARY = CaptureDegradedSummary(
    capture_degraded=True,
    degraded_capture_count=1,
    degraded_capture_classes=("approval",),
)
_DEGRADED_RECORD_BYTES = canonical_json_bytes(
    {
        "record_version": "1",
        "run_id": str(_RUN_ID),
        "status": "complete",
        "capture_degraded": True,
        "degraded_capture_count": 1,
        "degraded_capture_classes": ["approval"],
    }
)


async def _call_degraded_pack(*, key_pem: str, redact: bool = False) -> dict[str, Any]:
    streamer = lambda **_: _stream(_linked_run_events(["run.started", "run.completed"])[0])  # noqa: E731
    with (
        patch.object(route, "_audit_session_factory", return_value=MagicMock()),
        patch.object(
            route,
            "_build_run_record_extra_files",
            new=AsyncMock(return_value=({RUN_RECORD_FILE: _DEGRADED_RECORD_BYTES}, _DEGRADED_SUMMARY)),
        ),
        patch.object(
            route,
            "_build_redacted_run_record_extra_files",
            new=AsyncMock(return_value=({RUN_RECORD_FILE: _DEGRADED_RECORD_BYTES}, set(), _DEGRADED_SUMMARY)),
        ),
        patch.object(route, "stream_export_chain", side_effect=streamer),
        patch.object(evidence_signing, "get_settings", lambda: _settings_namespace(key_pem)),
        patch.object(evidence_build, "get_settings", lambda: _settings_namespace(key_pem)),
    ):
        return await route.evidence_pack_endpoint(run_id=str(_RUN_ID), redact=redact, settings=MagicMock(), principal=_principal())


def _assert_not_presented_complete(pack: dict[str, Any]) -> None:
    manifest = pack["manifest"]
    assert manifest.get("record_complete") is not True
    assert manifest.get("complete") is not True
    assert manifest.get("capture_degraded") is True
    assert "not complete" in manifest["capture_degraded_note"]
    record = json.loads(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]))
    assert record["capture_degraded"] is True
    assert record.get("record_complete") is not True


async def test_default_pack_marks_the_run_record_capture_degraded_and_never_complete() -> None:
    private_pem, public_pem = generate_keypair()

    pack = await _call_degraded_pack(key_pem=private_pem, redact=False)

    _assert_not_presented_complete(pack)
    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    assert result.valid is True, result.errors
    assert result.exclusion_manifest is None


async def test_redacted_pack_notes_the_degraded_state_in_the_exclusion_manifest() -> None:
    private_pem, public_pem = generate_keypair()

    pack = await _call_degraded_pack(key_pem=private_pem, redact=True)

    _assert_not_presented_complete(pack)
    exclusion = pack["manifest"]["exclusion_manifest"]
    assert exclusion["capture_degraded"] is True
    assert exclusion["degraded_capture_count"] == 1
    assert exclusion["degraded_capture_classes"] == ["approval"]
    assert "not complete" in exclusion["degraded_note"]
    assert exclusion["note"] == EXCLUSION_MANIFEST_NOTE
    assert exclusion["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    assert result.valid is True, result.errors
    assert result.exclusion_manifest is not None
    assert result.exclusion_manifest["capture_degraded"] is True
    assert result.exclusion_manifest["degraded_note"] == CAPTURE_DEGRADED_EXCLUSION_NOTE
    assert result.exclusion_manifest.get("record_complete") is not True


class TestEvidencePackRoute:
    async def test_returns_a_pack_that_verifies_offline(self) -> None:
        private_pem, public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem)

        assert pack["manifest"]["organisation_id"] == str(_ORG)
        assert pack["manifest"]["run_ids"] == [str(_RUN_ID)]
        assert pack["manifest"]["audit_chain"]["scope"] == "run"
        # FAR-2814: the run/delivery record travels as a signed extra file and
        # the manifest names it (both in the file list and the dedicated pointer).
        assert pack["manifest"]["run_record_file"] == RUN_RECORD_FILE
        listed_paths = {entry["path"] for entry in pack["manifest"]["files"]}
        assert RUN_RECORD_FILE in listed_paths
        assert base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]) == _RUN_RECORD_BYTES
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True
        assert not result.errors

    async def test_run_scoped_hitl_decision_event_travels_in_the_pack(self) -> None:
        """FAR-3152: the pack's FILTER keeps a run-scoped ``hitl.gate_decided`` event.

        This guards the pack route's scoping, not the manager that emits the
        event: given a run-scoped event of this type in the audit stream, the
        pack collects it and the run-scoped chain still verifies offline. (The
        manager's own emission is proven in the hitl_manager unit tests and the
        integration end-to-end.)
        """
        private_pem, public_pem = generate_keypair()
        gate_event = _event("evt-hitl-decision")
        gate_event["event_type"] = RUN_EVIDENCE_EVENT_TYPE
        gate_event["actor_user_id"] = str(_ACCOUNT)
        gate_event["payload_json"] = {
            "pipeline_run_id": str(_RUN_ID),
            "review_id": "hitl_review_build_release",
            "node_id": "release-node",
            "gate_label": "Build release",
            "decision": "approved",
            "actor_account_id": str(_ACCOUNT),
            "actor_display_name": "Dana Reviewer",
            "decided_at": "2026-12-11T09:30:00+00:00",
            "credential_class": "browser",
            "required_approvals": 1,
        }
        login = _event("evt-login", resource_type="account", resource_id=str(_ACCOUNT))
        streamer = lambda **_: _stream(login, gate_event)  # noqa: E731

        pack = await _call_pack(key_pem=private_pem, stream=streamer)

        events = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        assert [event["id"] for event in events] == ["evt-hitl-decision"]
        assert events[0]["event_type"] == RUN_EVIDENCE_EVENT_TYPE
        assert events[0]["payload_json"]["decision"] == "approved"
        assert pack["manifest"]["audit_chain"]["scope"] == "run"
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

    async def test_pack_contains_only_the_named_run_events(self) -> None:
        """A stream carrying other runs' events must be scoped down to this run."""
        private_pem, public_pem = generate_keypair()
        other = _event("evt-other", resource_type="run", resource_id=str(uuid.uuid4()))
        login = _event("evt-login", resource_type="account", resource_id=str(_ACCOUNT))
        own = _event("evt-own")
        streamer = lambda **_: _stream(other, login, own)  # noqa: E731

        pack = await _call_pack(key_pem=private_pem, stream=streamer)

        events = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        assert [event["id"] for event in events] == ["evt-own"]
        assert all(event["resource_id"] == str(_RUN_ID) for event in events)
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

    async def test_missing_run_id_is_rejected(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", run_id=None)
        assert exc_info.value.status_code == 422
        assert "run_id is required" in str(exc_info.value.detail)

    async def test_malformed_run_id_is_rejected(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", run_id="not-a-uuid")
        assert exc_info.value.status_code == 422
        assert "Invalid run_id format" in str(exc_info.value.detail)

    async def test_signing_unavailable_maps_to_503(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="")
        assert exc_info.value.status_code == 503
        assert "No evidence signing key configured" in str(exc_info.value.detail)

    async def test_programming_error_maps_to_501(self) -> None:
        def _raising(**_: Any) -> AsyncIterator[dict[str, Any]]:
            raise ProgrammingError("stmt", {}, "table not found")

        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", stream=_raising)
        assert exc_info.value.status_code == 501

    async def test_sqlalchemy_error_maps_to_503(self) -> None:
        def _raising(**_: Any) -> AsyncIterator[dict[str, Any]]:
            raise SQLAlchemyError("connection failed")

        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", stream=_raising)
        assert exc_info.value.status_code == 503

    async def test_truncation_keeps_the_newest_event_and_states_the_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Over the cap: the newest event survives and the manifest names the drop."""
        monkeypatch.setattr(route, "_EVIDENCE_PACK_MAX_EVENTS", 1)
        private_pem, public_pem = generate_keypair()
        # A correctly linked chain, so the retained event carries a real recorded
        # predecessor (a clean oldest-prefix drop must not keep the genesis event).
        events = _linked_run_events(["run.started", "run.completed"])

        pack = await _call_pack(key_pem=private_pem, stream=lambda **_: _stream(*events))

        manifest = pack["manifest"]
        assert manifest["audit_chain"]["truncated"] is True
        assert manifest["audit_chain"]["event_count"] == 1
        # FAR-3161: the OLDEST event is dropped and the newest retained, and the
        # signed descriptor states which end went plus the segment's anchor.
        exported = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        assert [event["id"] for event in exported] == ["evt-002"]
        assert manifest["truncation"]["dropped_end"] == "oldest"
        assert manifest["truncation"]["dropped_event_count"] == 1
        assert manifest["truncation"]["retained_event_count"] == 1
        assert manifest["truncation"]["total_event_count"] == 2
        assert manifest["truncation"]["first_retained_id"] == "evt-002"
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

    async def test_a_long_run_retains_its_terminal_decision_and_verifies_offline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A gate decision older than the cap window is kept, not dropped as filler."""
        monkeypatch.setattr(route, "_EVIDENCE_PACK_MAX_EVENTS", 5)
        private_pem, public_pem = generate_keypair()
        # The terminal decision is the SECOND event; eight fillers follow it.
        events = _linked_run_events(["run.started", "hitl.gate_decided"] + ["run.node"] * 8)

        pack = await _call_pack(key_pem=private_pem, stream=lambda **_: _stream(*events))

        manifest = pack["manifest"]
        exported = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        exported_ids = [event["id"] for event in exported]
        # Newest four fillers plus the pinned decision; the oldest filler is gone.
        assert exported_ids == ["evt-002", "evt-007", "evt-008", "evt-009", "evt-010"]
        assert "hitl.gate_decided" in [event["event_type"] for event in exported]
        assert "evt-001" not in exported_ids
        assert manifest["truncation"]["pinned_event_count"] == 1
        assert manifest["truncation"]["pinned_event_types"] == ["hitl.gate_decided"]
        assert manifest["truncation"]["dropped_event_count"] == 5
        assert manifest["truncation"]["retained_event_count"] == 5
        assert manifest["audit_chain"]["event_count"] == 5
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors
        assert result.chain_ok is True

    async def test_a_run_under_the_cap_carries_no_truncation_descriptor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(route, "_EVIDENCE_PACK_MAX_EVENTS", 10)
        private_pem, public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem, stream=lambda **_: _stream(*_linked_run_events(["run.started", "run.completed"])))

        assert "truncation" not in pack["manifest"]
        assert pack["manifest"]["audit_chain"]["truncated"] is False
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

    async def test_http_exception_passes_through(self) -> None:
        def _raising(**_: Any) -> AsyncIterator[dict[str, Any]]:
            raise HTTPException(status_code=418, detail="teapot")

        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", stream=_raising)

        assert exc_info.value.status_code == 418

    async def test_unexpected_error_maps_to_500(self) -> None:
        def _raising(**_: Any) -> AsyncIterator[dict[str, Any]]:
            raise RuntimeError("boom")

        with pytest.raises(HTTPException) as exc_info:
            await _call_pack(key_pem="unused", stream=_raising)

        assert exc_info.value.status_code == 500


class TestVerificationKeyRoute:
    async def test_publishes_the_pem_and_key_id(self) -> None:
        _, public_pem = generate_keypair()
        with patch.object(route, "configured_public_key_pem", return_value=public_pem):
            payload = await route.verification_key_endpoint()
        assert payload["algorithm"] == "ed25519"
        assert payload["public_key_pem"] == public_pem
        assert isinstance(payload["key_id"], str)

    async def test_unconfigured_key_is_a_typed_not_found(self) -> None:
        def _raise() -> str:
            raise EvidenceSigningError("No evidence signing key configured — set FARNA_CONTROL_EVIDENCE_SIGNING_KEY.")

        with (
            patch.object(route, "configured_public_key_pem", side_effect=_raise),
            pytest.raises(HTTPException) as exc_info,
        ):
            await route.verification_key_endpoint()

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail["error"] == "evidence_signing_not_configured"
        assert "signing key is configured" in exc_info.value.detail["detail"]
