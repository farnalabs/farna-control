"""Credential redaction before evidence-pack signing (OBS-02)."""

from __future__ import annotations

import base64
import uuid
from types import SimpleNamespace
from typing import Any

from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    decode_ndjson,
    verify_evidence_pack,
)
from farna.core.evidence_pack.redaction import (
    scrub_event_credentials,
    scrub_run_record_credentials,
)
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.core.evidence_redaction import REDACTED_SENTINEL

_ORG = "00000000-0000-0000-0000-0000000000c1"
_RUN_ID = "00000000-0000-0000-0000-0000000000c2"
_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


def _event(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "evt-1",
        "event_type": "run.completed",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": None,
        "previous_hash": "prev",
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def _run_row() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID(_RUN_ID),
        organisation_id=uuid.UUID(_ORG),
        run_number=1,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        execution_origin=None,
        status="complete",
        created_at=None,
        started_at=None,
        completed_at=None,
        error_code=None,
        error_detail=f"failed with {_SEEDED_CREDENTIAL}",
        work_intact=True,
        total_cost_usd=None,
        total_tokens=None,
        owner_team_id=None,
        run_classification={"value": "delivered"},
    )


class TestScrubEventCredentials:
    def test_scrubs_secret_values_and_sensitive_keys(self) -> None:
        events = [_event({"api_key": "opaque-key", "detail": f"token {_SEEDED_CREDENTIAL}", "status": "ok"})]

        scrubbed, changed = scrub_event_credentials(events)

        assert changed == 1
        payload = scrubbed[0]["payload_json"]
        assert payload["api_key"] == REDACTED_SENTINEL
        assert _SEEDED_CREDENTIAL not in str(payload)
        assert payload["status"] == "ok"
        assert events[0]["payload_json"]["api_key"] == "opaque-key"

    def test_clean_events_are_unchanged(self) -> None:
        events = [_event({"status": "ok", "seq": 1})]

        scrubbed, changed = scrub_event_credentials(events)

        assert changed == 0
        assert scrubbed[0]["payload_json"] == {"status": "ok", "seq": 1}
        assert scrubbed[0]["id"] == events[0]["id"]
        assert scrubbed[0]["previous_hash"] == events[0]["previous_hash"]


class TestScrubRunRecordCredentials:
    def test_scrubs_record_and_reports_changed(self) -> None:
        record = {"error_detail": f"token {_SEEDED_CREDENTIAL}", "status": "complete"}

        scrubbed, changed = scrub_run_record_credentials(record)

        assert changed is True
        assert _SEEDED_CREDENTIAL not in str(scrubbed)
        assert scrubbed["status"] == "complete"

    def test_clean_record_is_unchanged(self) -> None:
        record = {"error_detail": None, "total_tokens": 5, "status": "complete"}

        scrubbed, changed = scrub_run_record_credentials(record)

        assert changed is False
        assert scrubbed is record


class TestEvidencePackCredentialScrub:
    def test_pack_scrubs_credentials_before_signing_and_verifies(self) -> None:
        private_pem, public_pem = generate_keypair()
        events = [_event({"api_key": "opaque-key", "detail": f"token {_SEEDED_CREDENTIAL}", "seq": 1})]

        pack = build_evidence_pack(
            organisation_id=_ORG,
            events=events,
            run_ids=[_RUN_ID],
            private_key_pem=private_pem,
            scope="run",
        )

        decoded = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        exported = str(decoded)
        assert _SEEDED_CREDENTIAL not in exported
        assert "opaque-key" not in exported
        assert decoded[0]["payload_json"]["api_key"] == REDACTED_SENTINEL
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True
        assert not result.errors

    def test_run_record_never_carries_seeded_credential(self) -> None:
        record = build_run_record(_run_row())
        encoded = encode_run_record(_run_row())

        assert _SEEDED_CREDENTIAL not in str(record)
        assert _SEEDED_CREDENTIAL not in encoded.decode("utf-8")
