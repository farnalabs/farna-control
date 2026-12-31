"""Credential redaction for the evidence run record (OBS-02)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from farna.core.evidence_pack.redaction import scrub_run_record_credentials
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.credential_redaction import SENSITIVE_VALUE_MASK

_ORG = "00000000-0000-0000-0000-0000000000c1"
_RUN_ID = "00000000-0000-0000-0000-0000000000c2"
_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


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

    def test_record_preserves_credential_class_metadata(self) -> None:
        record = {"credential_class": "browser", "key_scope": "org"}

        scrubbed, changed = scrub_run_record_credentials(record)

        assert changed is False
        assert scrubbed is record


def test_run_record_never_carries_seeded_credential() -> None:
    record = build_run_record(_run_row())
    encoded = encode_run_record(_run_row())

    assert _SEEDED_CREDENTIAL not in str(record)
    assert _SEEDED_CREDENTIAL not in encoded.decode("utf-8")
    assert SENSITIVE_VALUE_MASK in record["error_detail"]
