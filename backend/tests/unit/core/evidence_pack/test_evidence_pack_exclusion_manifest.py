"""Offline verification of signed evidence packs with an exclusion manifest (OBS-05).

The pack is built over redacted-derived artefacts only, signed with the
instance key, and verified with just the artefact and the pre-published public
key. The verifier must pass a valid pack, fail on tamper, enumerate the
redacted and excluded fields, and surface the signed completeness boundary.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from farna.cli.evidence import evidence as evidence_cli
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    canonical_json_bytes,
    decode_ndjson,
    sign_manifest,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import (
    PACK_EXCLUDED_FIELDS,
    PACK_REDACTION_CLASSES,
    build_exclusion_manifest,
    build_redaction_descriptor,
    redact_event_payloads,
    redact_run_record,
)
from farna.core.evidence_pack.verify import (
    OUTCOME_TAMPERED,
    OUTCOME_UNCHECKED,
    OUTCOME_VERIFIED,
)
from farna.core.evidence_redaction import REDACTED_SENTINEL

_ORG = "00000000-0000-0000-0000-0000000000e1"
_RUN_ID = "00000000-0000-0000-0000-0000000000e2"
_CREATED_AT = "2026-12-22T12:00:00+00:00"
_PR_URL = "https://github.com/farnalabs/farna-control/pull/9"
_SECRET = "SECRET-OBS-05"
_REVIEWER = "Dana Reviewer"
_ERROR_DETAIL = "INTERNAL-ERR-OBS-05"
_EXPECTED_NOTE = "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest."


def _linked_events() -> list[dict[str, Any]]:
    specs = (
        ("run.started", {"raw_output": _SECRET, "actor_display_name": _REVIEWER, "seq": 1}),
        ("run.completed", {"status": "ok", "seq": 2}),
    )
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, (event_type, payload) in enumerate(specs, start=1):
        event_id = f"evt-{index:03d}"
        created_at = f"2026-01-01T00:00:{index:02d}+00:00"
        previous_hash = previous
        previous = compute_event_hash(event_type, None, "run", _RUN_ID, payload, None, previous_hash, event_id, _ORG, created_at)
        events.append(
            {
                "id": event_id,
                "event_type": event_type,
                "actor_user_id": None,
                "resource_type": "run",
                "resource_id": _RUN_ID,
                "payload_json": payload,
                "request_id": None,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    return events


def _redacted_artifacts() -> tuple[list[dict[str, Any]], dict[str, Any], set[str], int]:
    events = _linked_events()
    redacted_events, changed, event_fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))
    record = {
        "record_version": "1",
        "run_id": _RUN_ID,
        "status": "complete",
        "error_detail": _ERROR_DETAIL,
        "run_classification": {"value": "delivered", "delivered_pr_urls": [_PR_URL]},
        "field_provenance": [
            {"field": "run_classification.delivered_pr_urls", "provenance_class": "reported", "author": "agent", "value": [_PR_URL]},
            {"field": "status", "provenance_class": "observed", "value": "complete"},
            {"field": "custom_field", "value": "[REDACTED]"},
            {"field": 123, "value": "[REDACTED]"},
            {"field": 456, "value": "ordinary"},
        ],
    }
    redacted_record, record_fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = event_fields | record_fields | {"exporter_identity"}
    return redacted_events, redacted_record, redacted_fields, changed


def _redacted_pack(private_pem: str) -> dict[str, Any]:
    redacted_events, redacted_record, redacted_fields, changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    return build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(redacted_record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )


def _capture_degraded_pack(private_pem: str) -> dict[str, Any]:
    redacted_events, redacted_record, redacted_fields, changed = _redacted_artifacts()
    degraded_record = {
        **redacted_record,
        "capture_degraded": True,
        "degraded_capture_count": 1,
        "degraded_capture_classes": ["approval"],
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
        capture_degraded=True,
        degraded_capture_count=1,
        degraded_capture_classes=("approval",),
    )
    return build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(degraded_record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        capture_degraded=True,
        capture_degraded_note="This run record is capture-degraded and is not complete; the affected capture record was replaced with a tombstone.",
        scope="run",
    )


def test_capture_degraded_pack_notes_the_degraded_state_and_never_labels_complete(tmp_path: Path) -> None:
    private_pem, public_pem = generate_keypair()
    pack = _capture_degraded_pack(private_pem)

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True
    assert result.outcome == OUTCOME_VERIFIED
    assert result.exclusion_manifest is not None
    assert result.exclusion_manifest["capture_degraded"] is True
    assert result.exclusion_manifest["degraded_capture_count"] == 1
    assert result.exclusion_manifest["degraded_capture_classes"] == ["approval"]
    assert "not complete" in result.exclusion_manifest["degraded_note"]
    assert result.exclusion_manifest["note"] == _EXPECTED_NOTE
    assert pack["manifest"]["capture_degraded"] is True
    assert pack["manifest"].get("record_complete") is not True
    record = json.loads(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]))
    assert record["capture_degraded"] is True
    assert record.get("record_complete") is not True

    pack_path = tmp_path / "degraded-pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")
    invocation = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])
    assert invocation.exit_code == 0, invocation.output
    assert "capture degraded: yes" in invocation.output
    assert "not complete" in invocation.output
    assert "record is complete" not in invocation.output


def test_capture_degraded_default_pack_is_surfaced_by_verification() -> None:
    private_pem, public_pem = generate_keypair()
    record = canonical_json_bytes(
        {
            "record_version": "1",
            "run_id": _RUN_ID,
            "status": "complete",
            "capture_degraded": True,
            "degraded_capture_count": 1,
            "degraded_capture_classes": ["approval"],
        }
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=_linked_events(),
        extra_files={RUN_RECORD_FILE: record},
        run_ids=[_RUN_ID],
        exporter_identity="test-suite",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        capture_degraded=True,
        capture_degraded_note="This run record is capture-degraded and is not complete.",
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True
    assert result.capture_degraded is True
    assert result.capture_degraded_note == "This run record is capture-degraded and is not complete."
    assert result.to_dict()["capture_degraded"] is True
    assert result.to_dict()["capture_degraded_note"] == "This run record is capture-degraded and is not complete."
    assert pack["manifest"].get("record_complete") is not True


def test_manifest_capture_degraded_without_note_omits_the_note() -> None:
    private_pem, _public_pem = generate_keypair()
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=_linked_events(),
        run_ids=[_RUN_ID],
        exporter_identity="test-suite",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        capture_degraded=True,
        scope="run",
    )

    assert pack["manifest"]["capture_degraded"] is True
    assert "capture_degraded_note" not in pack["manifest"]


def test_cli_prints_the_capture_degraded_fallback_note_when_absent() -> None:
    from farna.cli.evidence import _format_result
    from farna.core.evidence_pack.verify import OfflineVerificationResult

    result = OfflineVerificationResult(
        valid=True,
        manifest_ok=True,
        authorship_ok=True,
        files_ok=True,
        chain_ok=True,
        errors=(),
        outcome=OUTCOME_VERIFIED,
        exclusion_manifest={"note": _EXPECTED_NOTE, "capture_degraded": True},
    )

    output = _format_result(result)

    assert "capture degraded: yes" in output
    assert "not complete" in output


def _pack_with_exclusion_manifest(
    private_pem: str,
    *,
    redacted_fields: set[str],
    excluded_fields: set[str],
    redacted_event_count: int,
) -> dict[str, Any]:
    redacted_events, redacted_record, _fields, _changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, redacted_event_count)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=excluded_fields,
        redacted_event_count=redacted_event_count,
    )
    return build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(redacted_record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )


def _decoded_files(pack: dict[str, Any]) -> str:
    parts = [base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")]
    parts.append(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]).decode("utf-8"))
    return "\n".join(parts)


def test_valid_pack_verifies_offline_with_the_published_key() -> None:
    private_pem, public_pem = generate_keypair()

    pack = _redacted_pack(private_pem)
    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True
    assert result.outcome == OUTCOME_VERIFIED
    assert result.authorship_ok is True
    assert result.files_ok is True
    assert result.chain_ok is True
    assert result.exclusion_manifest is not None


def test_tampered_pack_fails_offline_verification() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)

    events = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
    events[0]["payload_json"]["seq"] = 99
    lines = [json.dumps(event, sort_keys=True, separators=(",", ":")) for event in events]
    pack["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert result.files_ok is False


def test_tampering_the_exclusion_manifest_fails_verification() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"]["excluded_fields"] = []

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert result.authorship_ok is False


def test_manifest_enumerates_redacted_and_excluded_fields() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)

    manifest = pack["manifest"]["exclusion_manifest"]
    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert manifest["redacted_fields"] == sorted({"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity"})
    assert manifest["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
    assert {"input_payload", "outputs_json", "node_telemetry_json", "node_telemetry", "fixture_map", "node_labels"} <= set(manifest["excluded_fields"])
    assert "raw_node_outputs" not in manifest["excluded_fields"]
    assert manifest["redacted_event_count"] == 1
    assert manifest["note"] == _EXPECTED_NOTE
    assert result.exclusion_manifest == manifest
    decoded = _decoded_files(pack)
    assert _SECRET not in decoded
    assert _REVIEWER not in decoded
    assert _ERROR_DETAIL not in decoded
    assert _PR_URL not in decoded
    assert REDACTED_SENTINEL in decoded


def test_verifier_surfaces_the_redaction_note_and_completeness_boundary(tmp_path: Path) -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    invocation = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])
    json_invocation = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

    assert result.redaction is not None
    assert result.exclusion_manifest is not None
    assert result.exclusion_manifest["note"] == _EXPECTED_NOTE
    assert invocation.exit_code == 0, invocation.output
    assert invocation.output.splitlines()[0] == "VALID"
    assert "redaction:" in invocation.output
    assert "exclusions:" in invocation.output
    assert "completeness is limited to the signed exclusion manifest" in invocation.output
    assert json_invocation.exit_code == 0, json_invocation.output
    payload = json.loads(json_invocation.output)
    assert payload["redaction"]["applied"] is True
    assert payload["exclusion_manifest"]["note"] == _EXPECTED_NOTE


def test_malformed_exclusion_manifest_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"] = "not-an-object"

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "manifest 'exclusion_manifest' must be an object" in result.errors


def test_missing_exclusion_manifest_field_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    del pack["manifest"]["exclusion_manifest"]["note"]

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "manifest 'exclusion_manifest' is missing 'note'" in result.errors


def test_manifest_omitting_a_redacted_field_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output"},
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=1,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("does not enumerate redacted field(s)" in message for message in result.errors)


def test_manifest_listing_a_field_that_is_not_redacted_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity", "never_redacted"},
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=1,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("not found redacted in the artefacts" in message for message in result.errors)


def test_manifest_declaring_an_excluded_field_present_in_the_artefacts_fails() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity"},
        excluded_fields=set(PACK_EXCLUDED_FIELDS) | {"status"},
        redacted_event_count=1,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present" in message for message in result.errors)


def test_manifest_event_count_mismatch_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity"},
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=2,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("does not match the 1 event(s) containing redacted fields" in message for message in result.errors)


def test_manifest_disagreeing_with_redaction_descriptor_fails() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, {"raw_output"}, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("disagrees with the signed redaction descriptor" in message for message in result.errors)


def test_overlapping_redacted_and_excluded_fields_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"]["excluded_fields"].append("raw_output")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("redacted and excluded fields overlap" in message for message in result.errors)


def test_unsupported_exclusion_manifest_version_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"]["version"] = "2"

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("exclusion_manifest.version" in message for message in result.errors)


def test_missing_events_file_makes_completeness_unavailable() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    del pack["files"][AUDIT_EVENTS_FILE]

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "cannot check exclusion manifest completeness: the audit-events file is unavailable" in result.errors


def test_undecodable_events_file_makes_completeness_unavailable() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(b"not-json\n").decode("ascii")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("audit-events file could not be decoded" in message for message in result.errors)


def test_missing_run_record_makes_completeness_unavailable() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    del pack["files"][RUN_RECORD_FILE]

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "cannot check exclusion manifest completeness: the run record file is unavailable" in result.errors


def test_undecodable_run_record_makes_completeness_unavailable() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["files"][RUN_RECORD_FILE]["content_b64"] = base64.b64encode(b"not-json").decode("ascii")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("run record could not be decoded" in message for message in result.errors)


def test_exclusion_manifest_with_non_list_fields_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"]["redacted_fields"] = "not-a-list"

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "manifest 'exclusion_manifest.redacted_fields' must be a list of strings" in result.errors


def test_list_shaped_payload_redactions_are_enumerated() -> None:
    private_pem, public_pem = generate_keypair()
    payload = [{"raw_output": REDACTED_SENTINEL}]
    events = [
        {
            "id": "evt-list",
            "event_type": "run.started",
            "actor_user_id": None,
            "resource_type": "run",
            "resource_id": _RUN_ID,
            "payload_json": payload,
            "request_id": None,
            "previous_hash": None,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    redacted_fields = {"raw_output"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, 1)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=redacted_fields, excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=1)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_manifest_count_disagreeing_with_redaction_descriptor_fails() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed + 1,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("exclusion_manifest.redacted_event_count" in message for message in result.errors)


def test_non_string_audit_events_file_makes_completeness_unavailable() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["audit_events_file"] = 123
    pack["signature"] = sign_manifest(pack["manifest"], private_pem)

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome != OUTCOME_VERIFIED


def test_exclusion_manifest_without_redacted_exporter_identity_verifies() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    redacted_fields = redacted_fields - {"exporter_identity"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_non_integer_redacted_event_count_is_a_manifest_error() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"]["redacted_event_count"] = "one"

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert "manifest 'exclusion_manifest.redacted_event_count' must be a non-negative integer" in result.errors


def test_undercounted_redacted_event_count_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity"},
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=0,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("redacted_event_count" in message for message in result.errors)


def test_unredacted_vocabulary_field_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    events[0]["payload_json"]["raw_output"] = "still-secret"
    record["field_provenance"].append({"field": "raw_output", "value": "plain-text"})
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert any("sensitive field(s) present unredacted" in message for message in result.errors)


def test_pre_existing_sentinel_under_non_vocabulary_key_is_not_treated_as_redaction() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    record["credential_scrubbed_field"] = REDACTED_SENTINEL
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_old_redacted_pack_without_exclusion_manifest_still_verifies() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors
    assert result.exclusion_manifest is None


def test_excluded_field_nested_in_run_record_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    record["run_classification"]["node_telemetry"] = "RAW-TELEMETRY"
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present" in message for message in result.errors)


def test_excluded_run_field_in_event_payload_is_not_a_run_record_leak() -> None:
    """Audit-event payloads are verbatim event data, not the run record.

    A run-column name the run record excludes (``trigger_id`` is carried by
    real run-scoped webhook events) may legitimately appear in an event payload;
    the exclusion inventory describes run-record omissions and is checked
    against ``run-record.json`` only.
    """
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    events[1]["payload_json"]["trigger_id"] = "00000000-0000-0000-0000-0000000000f1"
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_event_payload_field_provenance_is_scanned_generically() -> None:
    private_pem, public_pem = generate_keypair()
    payload = {
        "status": "ok",
        "field_provenance": [{"field": "custom_field", "value": "ordinary-text"}],
    }
    event = {
        "id": "evt-fp",
        "event_type": "run.started",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=set(), excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=0)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=[event],
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


@pytest.mark.parametrize("field", ["redacted_fields", "excluded_fields"])
@pytest.mark.parametrize("bad_value", [[{"field": "raw_output"}], [["raw_output"]], [{"a": 1}, "raw_output"]])
def test_non_string_list_items_fail_closed_unchecked_and_never_crash(field: str, bad_value: list[Any], tmp_path: Path) -> None:
    """A hostile exclusion manifest with object/array items is unchecked, not a crash.

    ``set(redacted) & set(excluded)`` used to raise ``TypeError: unhashable type:
    'dict'`` after only recording the type error, escaping as a CLI traceback
    (exit 1, the tampered code). The manifest shape error must produce the
    documented ``unchecked`` outcome (exit 2) for the backend and CLI alike.
    """
    private_pem, public_pem = generate_keypair()
    pack = _redacted_pack(private_pem)
    pack["manifest"]["exclusion_manifest"][field] = bad_value
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    invocation = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

    assert result.valid is False
    assert result.outcome == OUTCOME_UNCHECKED
    assert f"manifest 'exclusion_manifest.{field}' must be a list of strings" in result.errors
    assert "unhashable" not in " ".join(result.errors)
    assert invocation.exit_code == 2, invocation.output
    assert "Traceback" not in invocation.output
    payload = json.loads(invocation.output)
    assert payload["outcome"] == "unchecked"


def test_manifest_omitting_a_real_excluded_field_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    omitted = [field for field in PACK_EXCLUDED_FIELDS if field != "input_payload"]
    pack = _pack_with_exclusion_manifest(
        private_pem,
        redacted_fields={"raw_output", "actor_display_name", "error_detail", "delivered_pr_urls", "exporter_identity"},
        excluded_fields=set(omitted),
        redacted_event_count=1,
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("does not enumerate excluded field(s) the exporter omits: input_payload" in message for message in result.errors)


def test_excluded_real_field_injected_into_run_record_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    record["input_payload"] = {"secret": "RAW-INPUT"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present in the artefacts: input_payload" in message for message in result.errors)


def test_exclusion_inventory_is_derived_from_real_run_record_omissions() -> None:
    """The manifest inventory is the real omission set, not placeholder names."""
    from farna.core.evidence_pack.excluded_fields import (
        RUN_RECORD_EXPORTED_COLUMNS,
        derive_excluded_fields,
    )
    from farna.core.redaction_vocabulary import PACK_EXCLUDED_FIELDS as VERIFIER_VOCABULARY
    from farna.db.models.run import Run

    columns = {column.name for column in Run.__table__.columns}
    assert derive_excluded_fields(columns) == PACK_EXCLUDED_FIELDS
    assert set(PACK_EXCLUDED_FIELDS) == set(VERIFIER_VOCABULARY)
    assert columns - RUN_RECORD_EXPORTED_COLUMNS <= set(PACK_EXCLUDED_FIELDS)
    assert not (RUN_RECORD_EXPORTED_COLUMNS & set(PACK_EXCLUDED_FIELDS))
    assert {"input_payload", "outputs_json", "node_telemetry_json", "node_telemetry", "fixture_map", "node_labels"} <= set(PACK_EXCLUDED_FIELDS)
    assert "raw_node_outputs" not in PACK_EXCLUDED_FIELDS
    from farna.core.evidence_pack.excluded_fields import PACK_NEVER_EXPORTED_FIELDS
    from farna.core.redaction_vocabulary import PACK_NEVER_EXPORTED_FIELDS as VERIFIER_NEVER_EXPORTED

    assert set(PACK_NEVER_EXPORTED_FIELDS) == set(VERIFIER_NEVER_EXPORTED)
    assert set(PACK_NEVER_EXPORTED_FIELDS) <= set(PACK_EXCLUDED_FIELDS)
    assert {"outputs_json", "node_telemetry_json", "raw_output_markers", "node_telemetry", "fixture_map", "node_labels"} <= set(PACK_NEVER_EXPORTED_FIELDS)
    assert "input_payload" not in PACK_NEVER_EXPORTED_FIELDS
    assert "input_payload" in PACK_EXCLUDED_FIELDS


def test_run_record_exported_columns_match_what_the_builder_reads() -> None:
    """The declared exported columns track the real build_run_record reads.

    ``seam_coverage_json`` is read only to compose the derived ``not_proven``
    list, so its raw column value is still deliberately omitted from the run
    record and stays in the exclusion inventory.
    """
    from farna.core.evidence_pack.excluded_fields import RUN_RECORD_EXPORTED_COLUMNS
    from farna.core.evidence_pack.run_record import build_run_record

    accessed: list[str] = []

    class _RecordingRun:
        def __getattr__(self, name: str) -> Any:
            accessed.append(name)
            return None

    record = build_run_record(_RecordingRun())

    assert set(accessed) == set(RUN_RECORD_EXPORTED_COLUMNS) | {"seam_coverage_json"}
    assert not set(PACK_EXCLUDED_FIELDS) & set(record)


def test_never_exported_field_in_event_payload_fails_completeness() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    events[1]["payload_json"]["node_telemetry"] = "RAW-TELEMETRY"
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present in the artefacts: node_telemetry" in message for message in result.errors)


def test_nested_user_config_key_matching_an_excluded_name_is_not_a_leak() -> None:
    """A nested config key that shares a run-column name is user data, not a leak."""
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    record["binding_snapshot"] = {"slots": [{"slot": "model_endpoint", "binding_config": {"updated_at": "2026-01-01", "dispatcher": "my-org", "trigger_id": "t-1", "input_payload": "nested-user-config"}}]}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_unredacted_event_payload_field_provenance_fails_completeness() -> None:
    """A vocabulary field value inside an event payload's field_provenance is a leak."""
    private_pem, public_pem = generate_keypair()
    payload = {
        "status": "ok",
        "field_provenance": [{"field": "raw_output", "value": "PLAINTEXT-EVENT-VALUE"}],
    }
    event = {
        "id": "evt-fp-leak",
        "event_type": "run.started",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=set(), excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=0)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=[event],
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("sensitive field(s) present unredacted in the artefacts" in message and "raw_output" in message for message in result.errors)


def test_event_payload_field_provenance_value_is_redacted_and_verified() -> None:
    private_pem, public_pem = generate_keypair()
    payload = {
        "status": "ok",
        "field_provenance": [{"field": "config", "provenance_class": "observed", "value": "SECRET-EVENT-CONFIG"}],
    }
    event = {
        "id": "evt-fp-redacted",
        "event_type": "run.started",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    redacted_events, changed, redacted_fields = redact_event_payloads([event], frozenset(PACK_REDACTION_CLASSES))
    assert redacted_events[0]["payload_json"]["field_provenance"][0]["value"] == REDACTED_SENTINEL
    assert redacted_fields == {"config"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    decoded = base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")

    assert result.valid is True, result.errors
    assert "SECRET-EVENT-CONFIG" not in decoded
    assert REDACTED_SENTINEL in decoded


def test_deeply_nested_event_payload_reads_unchecked_not_crash(tmp_path: Path) -> None:
    """A pathologically nested artefact is unchecked (exit 2), never a traceback."""
    private_pem, public_pem = generate_keypair()
    nested: Any = "leaf"
    for _ in range(1500):
        nested = {"n": nested}
    event = {
        "id": "evt-deep",
        "event_type": "run.started",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": {"nested": nested},
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=set(), excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=0)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=[event],
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )
    pack_path = tmp_path / "deep-pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")

    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    invocation = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

    assert result.valid is False
    assert result.outcome == OUTCOME_UNCHECKED
    assert any("nesting exceeds the supported depth" in message for message in result.errors)
    assert invocation.exit_code == 2, invocation.output
    assert "Traceback" not in invocation.output
    payload = json.loads(invocation.output)
    assert payload["outcome"] == "unchecked"
    assert payload["errors"] == list(result.errors)


def _event_with_payload(payload: Any, *, event_id: str = "evt-custom") -> dict[str, Any]:
    return {
        "id": event_id,
        "event_type": "run.started",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": None,
        "previous_hash": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def test_binding_snapshot_default_params_fixture_map_is_not_treated_as_a_leak() -> None:
    """A real snapshot's default_params.fixture_map is user config, not a leak."""
    from farna.binding_snapshot_identity import seal_binding_snapshot_payload

    private_pem, public_pem = generate_keypair()
    events = _linked_events()
    redacted_events, changed, event_fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))
    record = {
        "record_version": "1",
        "run_id": _RUN_ID,
        "status": "complete",
        "error_detail": _ERROR_DETAIL,
        "run_classification": {"value": "delivered", "delivered_pr_urls": [_PR_URL]},
        "binding_snapshot": seal_binding_snapshot_payload(
            {
                "schema_version": "1",
                "snapshot_identity": {"run_id": _RUN_ID, "minted_at": "2026-12-22T12:00:00+00:00"},
                "slots": [
                    {
                        "slot": "model_endpoint",
                        "binding_config": {
                            "model_backends": [
                                {
                                    "model_backend_id": "00000000-0000-0000-0000-0000000000b1",
                                    "provider": "stub",
                                    "model_id": "stub-model",
                                    "default_params": {"fixture_map": {"{'prompt': 'hello'}": "{'text': 'hello from the stub'}"}},
                                }
                            ]
                        },
                    }
                ],
            }
        ),
    }
    redacted_record, record_fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = event_fields | record_fields | {"exporter_identity"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(redacted_record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors
    assert result.outcome == OUTCOME_VERIFIED
    assert "fixture_map" in _decoded_files(pack)


def test_top_level_fixture_map_in_run_record_is_still_a_leak() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    record["fixture_map"] = {"{'prompt': 'hello'}": "raw"}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present in the artefacts: fixture_map" in message for message in result.errors)


def test_nested_fixture_map_in_event_payload_is_still_a_leak() -> None:
    private_pem, public_pem = generate_keypair()
    events, record, redacted_fields, changed = _redacted_artifacts()
    events[1]["payload_json"]["nested"] = {"fixture_map": {"k": "v"}}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(record)},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("declares excluded field(s) present in the artefacts: fixture_map" in message for message in result.errors)


def test_nested_vocabulary_key_inside_provenance_value_is_redacted_and_verifies() -> None:
    """The exporter redacts a vocabulary key nested in a provenance entry value."""
    private_pem, public_pem = generate_keypair()
    payload = {"field_provenance": [{"field": "custom", "value": {"raw_output": _SECRET}}]}
    events = [_event_with_payload(payload, event_id="evt-fp-nested")]
    redacted_events, changed, redacted_fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))

    assert redacted_fields == {"raw_output"}
    assert redacted_events[0]["payload_json"]["field_provenance"][0]["value"]["raw_output"] == REDACTED_SENTINEL
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=redacted_events,
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)
    decoded = base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")

    assert result.valid is True, result.errors
    assert result.outcome == OUTCOME_VERIFIED
    assert _SECRET not in decoded
    assert REDACTED_SENTINEL in decoded


def test_unredacted_vocabulary_key_inside_provenance_value_fails() -> None:
    """A plaintext vocabulary key nested in a provenance entry value is a leak."""
    private_pem, public_pem = generate_keypair()
    payload = {"field_provenance": [{"field": "custom", "value": {"raw_output": "PLAINTEXT-NESTED"}}]}
    events = [_event_with_payload(payload, event_id="evt-fp-nested-leak")]
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=set(),
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=0,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("sensitive field(s) present unredacted in the artefacts: raw_output" in message for message in result.errors)


def test_non_vocabulary_nested_provenance_value_is_accepted() -> None:
    private_pem, public_pem = generate_keypair()
    payload = {"field_provenance": [{"field": "custom", "value": {"status": "ok", "items": [{"note": "hello"}]}}]}
    events = [_event_with_payload(payload, event_id="evt-fp-nested-safe")]
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=set(),
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=0,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors
    assert result.outcome == OUTCOME_VERIFIED


def test_non_mapping_provenance_entry_is_ignored_without_crashing() -> None:
    private_pem, public_pem = generate_keypair()
    payload = {"field_provenance": ["not-an-entry", {"field": "custom", "value": {"note": "ok"}}]}
    event = _event_with_payload(payload, event_id="evt-fp-invalid-entry")
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=set(), excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=0)
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=[event],
        run_ids=[_RUN_ID],
        exporter_identity="analyst",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is True, result.errors


def test_non_mapping_run_record_is_checked_without_crashing() -> None:
    private_pem, public_pem = generate_keypair()
    events, _record, redacted_fields, changed = _redacted_artifacts()
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = build_evidence_pack(
        organisation_id=_ORG,
        events=events,
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(["not-a-record"])},
        run_ids=[_RUN_ID],
        exporter_identity=REDACTED_SENTINEL,
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )

    result = verify_evidence_pack(pack, public_key_pem=public_pem)

    assert result.valid is False
    assert result.outcome == OUTCOME_TAMPERED
    assert any("not found redacted" in message for message in result.errors)
