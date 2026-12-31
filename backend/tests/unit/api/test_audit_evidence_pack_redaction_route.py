"""Unit tests for the redacted evidence-pack route path (FAR-3215).

Hermetic, DB-free: the session factory, the audit-event streamer and the run
record builders are patched out, and the signing key is supplied through a
patched Settings namespace. Drives the REAL ``evidence_pack_endpoint`` to prove
the pre-signing redaction path (``redact=true``) and that the default complete
path is unchanged.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import farna.core.evidence_pack.build as evidence_build
import farna.core.evidence_pack.signing as evidence_signing
from farna.api.routes import audit as route
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    decode_ndjson,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import PACK_EXCLUDED_FIELDS, PACK_REDACTION_CLASSES
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.db.crud.observation_capture import CaptureDegradedSummary

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d2")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d3")

_SECRET = "SECRET-ROUTE"
_REVIEWER = "Dana Reviewer"
_ERROR_DETAIL = "SECRET-ERR"
_PR_URL = "https://github.com/farnalabs/farna-control/pull/9"

#: The COMPLETE run record the default path signs (unredacted stand-in).
_RUN_RECORD_BYTES = b'{"record_version":"1","run_id":"00000000-0000-0000-0000-0000000000d3","error_detail":"SECRET-ERR"}\n'
#: The REDACTED run record the redacted path signs.
_RUN_RECORD_REDACTED_BYTES = b'{"record_version":"1","error_detail":"[REDACTED]","run_classification":{"delivered_pr_urls":"[REDACTED]","value":"delivered"},"run_id":"00000000-0000-0000-0000-0000000000d3"}\n'


def _principal() -> TenantPrincipal:
    return TenantPrincipal(username="evidence-user", organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")


async def _stream(*items: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    for item in items:
        yield item


def _linked_route_events() -> list[dict[str, Any]]:
    """A run-scoped, hash-linked event list with a secret-bearing first payload."""
    payloads = (
        {"raw_output": _SECRET, "actor_display_name": _REVIEWER, "seq": 1},
        {"status": "ok", "seq": 2},
    )
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, payload in enumerate(payloads, start=1):
        event_id = f"evt-{index:03d}"
        created_at = f"2026-01-01T00:00:{index:02d}+00:00"
        previous_hash = previous
        previous = compute_event_hash("run.completed", None, "run", str(_RUN_ID), payload, None, previous_hash, event_id, str(_ORG), created_at)
        events.append(
            {
                "id": event_id,
                "event_type": "run.completed",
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


async def _call_pack(*, key_pem: str, redact: bool) -> dict[str, Any]:
    streamer = lambda **_: _stream(*_linked_route_events())  # noqa: E731
    with (
        patch.object(route, "_audit_session_factory", return_value=MagicMock()),
        patch.object(
            route,
            "_build_run_record_extra_files",
            new=AsyncMock(return_value=({RUN_RECORD_FILE: _RUN_RECORD_BYTES}, CaptureDegradedSummary())),
        ),
        patch.object(
            route,
            "_build_redacted_run_record_extra_files",
            new=AsyncMock(
                return_value=(
                    {RUN_RECORD_FILE: _RUN_RECORD_REDACTED_BYTES},
                    {"error_detail", "delivered_pr_urls"},
                    CaptureDegradedSummary(),
                )
            ),
        ),
        patch.object(route, "stream_export_chain", side_effect=streamer),
        patch.object(evidence_signing, "get_settings", lambda: _settings_namespace(key_pem)),
        patch.object(evidence_build, "get_settings", lambda: _settings_namespace(key_pem)),
    ):
        return await route.evidence_pack_endpoint(run_id=str(_RUN_ID), redact=redact, settings=MagicMock(), principal=_principal())


class TestRedactedPackRoute:
    async def test_manifest_declares_the_redaction(self) -> None:
        private_pem, _public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem, redact=True)

        redaction = pack["manifest"]["redaction"]
        assert redaction["applied"] is True
        assert redaction["rule_set"] == ["internal_metadata", "sensitive_output"]
        assert redaction["chain_recomputed_over_redacted"] is True
        assert pack["manifest"]["exporter_identity"] == REDACTED_SENTINEL
        assert "error_detail" in redaction["redacted_fields"]
        assert "delivered_pr_urls" in redaction["redacted_fields"]
        assert "exporter_identity" in redaction["redacted_fields"]
        exclusion = pack["manifest"]["exclusion_manifest"]
        assert exclusion["redacted_fields"] == redaction["redacted_fields"]
        assert exclusion["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
        assert exclusion["redacted_event_count"] == 1
        assert "completeness is limited" in exclusion["note"]

    async def test_event_payloads_are_redacted_before_signing(self) -> None:
        private_pem, public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem, redact=True)

        decoded = base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")
        assert _SECRET not in decoded
        assert _REVIEWER not in decoded
        assert REDACTED_SENTINEL in decoded
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors
        assert result.redaction is not None

    async def test_structural_event_fields_survive_redaction(self) -> None:
        private_pem, _public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem, redact=True)

        exported = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        originals = _linked_route_events()
        assert [event["id"] for event in exported] == [event["id"] for event in originals]
        assert [event["created_at"] for event in exported] == [event["created_at"] for event in originals]
        assert [event["previous_hash"] for event in exported] == [event["previous_hash"] for event in originals]


class TestCompletePackRouteUnchanged:
    async def test_default_path_carries_no_redaction_and_keeps_the_exporter_identity(self) -> None:
        private_pem, public_pem = generate_keypair()

        pack = await _call_pack(key_pem=private_pem, redact=False)

        assert "redaction" not in pack["manifest"]
        assert "exclusion_manifest" not in pack["manifest"]
        assert pack["manifest"]["exporter_identity"] == "route-test"
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors
        assert result.redaction is None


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
    def __init__(self, run: Any) -> None:
        self._run = run

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _FakeBegin:
        return _FakeBegin()

    async def get(self, _model: object, _run_id: object, *, options: object = None) -> Any:
        return self._run

    async def execute(self, _statement: object) -> _FakeResult:
        return _FakeResult([])


class _FakeFactory:
    def __init__(self, run: Any) -> None:
        self._run = run

    def __call__(self) -> _FakeSession:
        return _FakeSession(self._run)


def _run_row() -> SimpleNamespace:
    return SimpleNamespace(
        id=_RUN_ID,
        organisation_id=_ORG,
        run_number=2,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        execution_origin=None,
        status="complete",
        created_at=None,
        started_at=None,
        completed_at=None,
        error_code=None,
        error_detail=_ERROR_DETAIL,
        work_intact=True,
        total_cost_usd=None,
        total_tokens=None,
        owner_team_id=None,
        run_classification={"value": "delivered", "delivered_pr_urls": [_PR_URL]},
    )


class TestRedactedRunRecordHelper:
    async def test_redacts_the_record_and_reports_the_replaced_fields(self) -> None:
        with (
            patch.object(route, "_audit_session_factory", return_value=_FakeFactory(_run_row())),
            patch.object(route, "apply_background_grant", new=AsyncMock()),
        ):
            extra_files, fields, _summary = await route._build_redacted_run_record_extra_files(MagicMock(), _ORG, _RUN_ID, frozenset(PACK_REDACTION_CLASSES))

        record = json.loads(extra_files[RUN_RECORD_FILE])
        assert record["error_detail"] == REDACTED_SENTINEL
        assert record["run_classification"]["delivered_pr_urls"] == REDACTED_SENTINEL
        assert record["run_classification"]["value"] == "delivered"
        assert record["run_id"] == str(_RUN_ID)
        assert "error_detail" in fields
        assert "delivered_pr_urls" in fields
        assert "snapshot_id" in fields
