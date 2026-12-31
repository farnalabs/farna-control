"""The signed run/delivery record in a single-run evidence pack (FAR-2814).

Proves the export-side contract: the run record travels as a manifest-covered
``extra_files`` entry (``run-record.json``), the manifest names it, and the
offline verifier - given only the pack and the public key - accepts an untouched
record and fails a tampered one, a missing one, an unlisted one, or a manifest
whose ``run_record_file`` pointer disagrees with its file list.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    sign_manifest,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import PACK_REDACTION_CLASSES, redact_run_record
from farna.core.evidence_pack.run_record import build_run_record, encode_run_record
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.core.run_field_provenance import serialize_run_agent_provenance

ORG = "00000000-0000-0000-0000-0000000000aa"
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
CREATED_AT = "2026-12-05T12:00:00+00:00"


def _fake_run() -> SimpleNamespace:
    """A stand-in for a Run row carrying a delivery determination."""
    return SimpleNamespace(
        id=RUN_ID,
        organisation_id=uuid.UUID(ORG),
        run_number=7,
        pipeline_id=PIPELINE_ID,
        snapshot_id=SNAPSHOT_ID,
        trigger_type="webhook",
        execution_origin="dispatched",
        status="complete",
        created_at=datetime(2026, 12, 5, 11, 0, 0, tzinfo=UTC),
        started_at=datetime(2026, 12, 5, 11, 0, 5, tzinfo=UTC),
        completed_at=datetime(2026, 12, 5, 11, 4, 0, tzinfo=UTC),
        error_code=None,
        error_detail=None,
        work_intact=True,
        total_cost_usd=Decimal("0.012345"),
        total_tokens=4321,
        owner_team_id=None,
        run_classification={
            "value": "delivered",
            "reason": "pr_url observed",
            "delivered_pr_urls": ["https://github.com/farnalabs/farna-control/pull/1"],
            "delivery_confidence": "agent_reported",
            "work_intact": True,
        },
    )


def _build_pack(private_pem: str, extra_files: dict[str, bytes] | None = None) -> dict[str, Any]:
    return build_evidence_pack(
        organisation_id=ORG,
        events=[],
        extra_files=extra_files,
        run_ids=[str(RUN_ID)],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        scope="run",
    )


class TestBuildRunRecord:
    def test_record_carries_identity_outcome_and_delivery_determination(self) -> None:
        record = build_run_record(_fake_run())

        assert record["run_id"] == str(RUN_ID)
        assert record["organisation_id"] == ORG
        assert record["run_number"] == 7
        assert record["status"] == "complete"
        assert record["execution_origin"] == "dispatched"
        # Provenance is engine-derived from execution_origin via the shared
        # serializer (FAR-1565 / ADR-042): a dispatched run is ``reported``.
        assert record["provenance"] == "reported"
        assert record["work_intact"] is True
        # Decimals are rendered as strings so the canonical encoder is lossless.
        assert record["total_cost_usd"] == "0.012345"
        assert record["run_classification"]["value"] == "delivered"
        assert record["run_classification"]["delivered_pr_urls"] == ["https://github.com/farnalabs/farna-control/pull/1"]

    def test_record_is_canonical_json_bytes(self) -> None:
        encoded = encode_run_record(_fake_run())

        decoded = json.loads(encoded.decode("utf-8"))
        assert decoded["record_version"] == "1"
        assert decoded["run_id"] == str(RUN_ID)
        # Canonical form: compact separators, sorted keys, no trailing newline.
        assert b", " not in encoded
        assert b'"organisation_id":"' + ORG.encode() + b'"' in encoded

    def test_non_orm_values_degrade_to_null_not_crash(self) -> None:
        """A test double's MagicMock attributes must not break serialisation.

        ``execution_origin``/``provenance`` are owned by the shared run-provenance
        serializer (FAR-1565 / ADR-042), which deliberately does not coerce a
        non-string value (FAR-1566) — so the double declares a real ``None``
        origin and the remaining non-ORM fields degrade to null.
        """
        double = MagicMock()
        double.execution_origin = None
        record = build_run_record(double)

        assert record["run_id"] is None
        assert record["run_classification"] is None
        assert record["execution_origin"] is None
        assert record["provenance"] is None
        json.dumps(record)  # must be JSON-serialisable

    def test_alternate_column_types_serialise_correctly(self) -> None:
        """Cover the alternate branches: string ids, a list determination, ints."""
        run = SimpleNamespace(
            id="string-run-id",
            organisation_id="string-org-id",
            run_number=True,
            pipeline_id=None,
            snapshot_id="string-snapshot-id",
            trigger_type=None,
            execution_origin=None,
            status=None,
            created_at=None,
            started_at=None,
            completed_at=None,
            error_code=None,
            error_detail=None,
            work_intact=None,
            total_cost_usd=7,
            total_tokens=True,
            owner_team_id="string-team-id",
            run_classification=["delivered"],
        )

        record = build_run_record(run)

        assert record["run_id"] == "string-run-id"
        assert record["run_number"] is None  # a bool is never a run number
        assert record["total_cost_usd"] == "7"
        assert record["total_tokens"] is None
        assert record["run_classification"] == ["delivered"]

    def test_boolean_cost_degrades_to_null(self) -> None:
        run = SimpleNamespace(total_cost_usd=True)

        assert build_run_record(run)["total_cost_usd"] is None

    def test_pinless_legacy_error_code_record_omits_agent_provenance_and_is_canonical(self) -> None:
        run = _fake_run()
        run.error_code = "executor_stalled"

        record = build_run_record(run)
        encoded = encode_run_record(run)

        assert record["error_code"] == "executor_stalled"
        assert "agent_provenance" not in record
        assert len(encoded) == 3231
        assert hashlib.sha256(encoded).hexdigest() == "ce2797edff0a02e64af904b1f45257da54968efb9be1c98c185fdd50347d946b"

    @pytest.mark.parametrize("raw_code", ["executor_stalled", "unmapped-raw-code", "   "])
    def test_pinless_non_bootstrap_error_code_is_kept_verbatim(self, raw_code: str) -> None:
        run = _fake_run()
        run.error_code = raw_code

        assert build_run_record(run)["error_code"] == raw_code

    def test_bootstrap_error_code_is_canonicalised_in_record(self) -> None:
        run = _fake_run()
        run.error_code = "digest_mismatch"

        assert build_run_record(run)["error_code"] == "bootstrap.digest_mismatch"


class TestPackCarriesSignedRunRecord:
    def test_manifest_names_the_record_and_offline_verification_passes(self) -> None:
        private_pem, public_pem = generate_keypair()
        record_bytes = encode_run_record(_fake_run())

        pack = _build_pack(private_pem, {RUN_RECORD_FILE: record_bytes})

        assert pack["manifest"]["run_record_file"] == RUN_RECORD_FILE
        listed = {entry["path"]: entry for entry in pack["manifest"]["files"]}
        assert RUN_RECORD_FILE in listed
        assert listed[RUN_RECORD_FILE]["size"] == len(record_bytes)
        assert base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]) == record_bytes
        assert pack["manifest"]["audit_events_file"] == AUDIT_EVENTS_FILE

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True
        assert result.files_ok is True
        assert not result.errors

    def test_pack_without_a_record_keeps_the_historical_manifest_shape(self) -> None:
        private_pem, _ = generate_keypair()

        pack = _build_pack(private_pem)

        assert "run_record_file" not in pack["manifest"]

    def test_tampered_record_bytes_fail_offline_verification(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(_fake_run())})
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

        tampered = b'{"record_version":"1","run_id":"00000000-0000-0000-0000-00000000dead"}'
        pack["files"][RUN_RECORD_FILE]["content_b64"] = base64.b64encode(tampered).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.files_ok is False
        assert any(RUN_RECORD_FILE in error for error in result.errors)

    def test_missing_record_file_fails_offline_verification(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(_fake_run())})

        del pack["files"][RUN_RECORD_FILE]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.files_ok is False
        assert any("missing file" in error for error in result.errors)

    def test_unlisted_extra_file_fails_offline_verification(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(_fake_run())})

        pack["files"]["smuggled.json"] = {"content_b64": base64.b64encode(b"{}").decode("ascii")}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.files_ok is False
        assert any("unlisted file" in error for error in result.errors)

    def test_pointer_to_an_unlisted_path_is_a_manifest_error(self) -> None:
        """Isolates the pointer check: re-sign a manifest whose pointer lies."""
        private_pem, public_pem = generate_keypair()
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(_fake_run())})

        manifest = dict(pack["manifest"])
        manifest["run_record_file"] = "not-in-the-bundle.json"
        pack["manifest"] = manifest
        pack["signature"] = sign_manifest(manifest, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.authorship_ok is True
        assert result.manifest_ok is False
        assert any("run record file" in error for error in result.errors)

    def test_pointer_with_a_non_string_value_is_a_manifest_error(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(_fake_run())})

        manifest = dict(pack["manifest"])
        manifest["run_record_file"] = 123
        pack["manifest"] = manifest
        pack["signature"] = sign_manifest(manifest, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.authorship_ok is True
        assert result.manifest_ok is False
        assert any("must be a string" in error for error in result.errors)


class TestRunRecordFieldProvenance:
    def test_signed_record_carries_every_provenance_class_and_qualifier(self) -> None:
        run = _fake_run()
        run.total_cost_usd = None

        record = build_run_record(run)
        by_field = {entry["field"]: entry for entry in record["field_provenance"]}

        assert by_field["status"]["provenance_class"] == "observed"
        assert by_field["status"]["value"] == "complete"
        assert by_field["run_classification.value"]["provenance_class"] == "derived"
        assert by_field["run_classification.value"]["method"] == "pipeline_engine.classify_run"
        assert by_field["run_classification.delivered_pr_urls"]["provenance_class"] == "reported"
        assert by_field["run_classification.delivered_pr_urls"]["author"] == "agent"
        assert by_field["total_cost_usd"]["provenance_class"] == "unavailable"
        assert by_field["total_cost_usd"]["reason"] == "Total cost has not been reported for this run."

    def test_record_carries_derived_total_cost_when_present(self) -> None:
        record = build_run_record(_fake_run())
        by_field = {entry["field"]: entry for entry in record["field_provenance"]}

        assert by_field["total_cost_usd"]["provenance_class"] == "derived"
        assert by_field["total_cost_usd"]["value"] == "0.012345"
        assert by_field["total_cost_usd"]["method"] == "cost_components_sum"

    def test_record_field_provenance_is_json_encoded_without_collapse(self) -> None:
        run = _fake_run()
        run.total_cost_usd = None

        decoded = json.loads(encode_run_record(run).decode("utf-8"))
        entry = next(item for item in decoded["field_provenance"] if item["field"] == "run_classification.delivered_pr_urls")

        assert entry["provenance_class"] == "reported"
        assert entry["author"] == "agent"
        assert entry["method"] is None
        assert entry["reason"] is None


def _agent_pin_snapshot() -> SimpleNamespace:
    node_id = "44444444-4444-4444-8444-444444444444"
    return SimpleNamespace(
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
                    "bootstrap_version_requirement": "farna-bootstrapper>=0.5.1",
                    "resolved_digest": "a" * 64,
                    "bundle_digest": "b" * 64,
                    "capabilities": ["harness:opencodev1"],
                    "snippets": [],
                    "files": [],
                    "mcp_servers": [],
                }
            },
        },
        environment_profile_pins_json={
            "schemaVersion": 1,
            "leaves": {
                node_id: {
                    "effective_profile_id": "55555555-5555-4555-8555-555555555555",
                    "scope_source": "node",
                    "profile_runtime_digest": "c" * 64,
                }
            },
        },
    )


def _agent_provenance(snapshot: SimpleNamespace, run: SimpleNamespace) -> dict[str, Any]:
    provenance = serialize_run_agent_provenance(snapshot, run=run)
    assert provenance is not None
    return provenance


class TestRunRecordGovernancePosture:
    def test_signed_record_carries_governance_posture_from_frozen_inputs(self) -> None:
        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)
        binding_snapshot = {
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
                        "conformance_agents": [
                            {
                                "agent_id": "11111111-1111-4111-8111-111111111111",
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

        record = build_run_record(run, agent_provenance=provenance, binding_snapshot=binding_snapshot)

        posture = record["governance_posture"]
        assert posture["schema_version"] == "1"
        assert posture["run_id"] == str(run.id)
        assert posture["requested_target"]["provenance_class"] == "unavailable"
        assert posture["credential_scope"]["provenance_class"] == "derived"
        assert posture["credential_scope"]["value"]["runtime_tier"] == "e2b"
        assert posture["run_scope"]["value"]["granted_connector_types"] == ["github"]
        assert posture["launched_config_verification"]["value"]["verification_state"] == "consistent"
        assert posture["egress_posture"]["value"]["posture"] == "enforced_by_substrate"
        assert posture["node_start_conformance_revalidation"]["provenance_class"] == "unavailable"

    def test_signed_record_governance_posture_matches_the_shared_composer(self) -> None:
        from farna.core.governance_posture import serialize_governance_posture

        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)
        binding_snapshot = {
            "schema_version": "1",
            "snapshot_identity": {"run_id": str(run.id), "minted_at": None, "snapshot_digest": None},
            "slots": [],
        }

        record = build_run_record(run, agent_provenance=provenance, binding_snapshot=binding_snapshot)

        assert record["governance_posture"] == serialize_governance_posture(
            run,
            agent_provenance=provenance,
            binding_snapshot=binding_snapshot,
        )

    def test_signed_record_governance_posture_is_unavailable_without_frozen_inputs(self) -> None:
        record = build_run_record(_fake_run())

        posture = record["governance_posture"]
        assert posture["requested_target"]["provenance_class"] == "unavailable"
        assert posture["credential_scope"]["provenance_class"] == "unavailable"
        assert posture["credential_scope"]["reason"] == "No minted binding snapshot records the run's frozen credential scope."
        assert posture["launched_config_verification"]["provenance_class"] == "unavailable"
        assert posture["egress_posture"]["reason"] == "No minted binding snapshot records the run's frozen environment profile for an egress posture."


class TestRunRecordAgentProvenance:
    def test_record_omits_agent_provenance_when_absent_for_historical_bytes(self) -> None:
        record = build_run_record(_fake_run())

        assert "agent_provenance" not in record
        assert build_run_record(_fake_run(), agent_provenance=None) == record

    def test_record_carries_pin_metadata_and_digests_without_collapsing_classes(self) -> None:
        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)

        record = build_run_record(run, agent_provenance=provenance)

        assert record["agent_provenance"] == provenance
        pin = record["agent_provenance"]["pins"][0]
        assert pin["provenance_class"] == "derived"
        assert pin["agent_name"] == "PR Reviewer"
        assert pin["resolved_digest"] == "a" * 64
        assert pin["bundle_digest"] == "b" * 64
        assert pin["bootstrap_version_requirement"] == "farna-bootstrapper>=0.5.1"
        assert pin["environment_profile_runtime_digest"] == "c" * 64
        assert record["agent_provenance"]["observed"]["provenance_class"] == "observed"
        assert record["agent_provenance"]["reported"]["provenance_class"] == "reported"
        assert record["agent_provenance"]["reported"]["author"] == "agent"

    def test_signed_pack_with_agent_provenance_verifies_offline(self) -> None:
        private_pem, public_pem = generate_keypair()
        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)
        record_bytes = encode_run_record(run, agent_provenance=provenance)

        pack = _build_pack(private_pem, {RUN_RECORD_FILE: record_bytes})

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True
        assert result.files_ok is True
        assert not result.errors
        decoded = json.loads(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]).decode("utf-8"))
        assert decoded["agent_provenance"]["pins"][0]["bundle_digest"] == "b" * 64

    def test_tampered_agent_provenance_record_fails_offline_verification(self) -> None:
        private_pem, public_pem = generate_keypair()
        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)
        pack = _build_pack(private_pem, {RUN_RECORD_FILE: encode_run_record(run, agent_provenance=provenance)})
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

        tampered = encode_run_record(run, agent_provenance={**provenance, "pins": []})
        pack["files"][RUN_RECORD_FILE]["content_b64"] = base64.b64encode(tampered).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.files_ok is False
        assert any(RUN_RECORD_FILE in error for error in result.errors)

    def test_redacted_record_redacts_node_id_but_preserves_pin_digests_and_classes(self) -> None:
        run = _fake_run()
        provenance = _agent_provenance(_agent_pin_snapshot(), run)
        record = build_run_record(run, agent_provenance=provenance)

        redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

        pin = redacted["agent_provenance"]["pins"][0]
        assert pin["node_id"] == REDACTED_SENTINEL
        assert pin["resolved_digest"] == "a" * 64
        assert pin["bundle_digest"] == "b" * 64
        assert pin["provenance_class"] == "derived"
        assert redacted["agent_provenance"]["observed"]["provenance_class"] == "observed"
        assert redacted["agent_provenance"]["reported"]["author"] == "agent"
        assert "node_id" in fields


class TestRunRecordNotProven:
    def test_signed_record_carries_not_proven_and_keeps_existing_fields(self) -> None:
        run = _fake_run()
        run.seam_coverage_json = [
            {
                "seam": "ingestion_edge",
                "state": "degraded",
                "provenance": "attested",
                "reason": "1 ingestion-edge guardrail failed to evaluate",
            },
            {
                "seam": "node_output_edge",
                "state": "enforced",
                "provenance": "attested",
                "reason": "1 node-output guardrail(s) bound at the node-output seam",
            },
            {
                "seam": "runtime_loop",
                "state": "not_applicable",
                "provenance": "derived",
                "reason": "runtime does not expose a tool-event contract Farna Control can verify",
            },
        ]

        record = build_run_record(run)
        encoded = encode_run_record(run)

        assert record["not_proven"] == [
            "ingestion_edge: 1 ingestion-edge guardrail failed to evaluate",
            "runtime_loop: runtime does not expose a tool-event contract Farna Control can verify",
            "run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control",
        ]
        assert record["record_version"] == "1"
        assert record["status"] == "complete"
        assert record["execution_origin"] == "dispatched"
        assert record["provenance"] == "reported"
        assert record["run_classification"]["value"] == "delivered"
        assert len(record["field_provenance"]) == 4
        assert b'"not_proven":' in encoded

    def test_signed_record_reports_missing_seam_coverage_as_not_proven(self) -> None:
        run = _fake_run()
        run.seam_coverage_json = None

        record = build_run_record(run)

        assert record["not_proven"] == [
            "seam_coverage: guardrail seam coverage was not recorded for this run",
            "run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control",
        ]
        assert record["status"] == "complete"
        assert record["run_classification"]["delivered_pr_urls"] == ["https://github.com/farnalabs/farna-control/pull/1"]


def test_capture_degraded_record_carries_the_marker_and_never_claims_complete() -> None:
    record = build_run_record(
        _fake_run(),
        capture_degraded=True,
        degraded_capture_count=2,
        degraded_capture_classes=("policy_decision", "approval"),
    )

    assert record["capture_degraded"] is True
    assert record["degraded_capture_count"] == 2
    assert record["degraded_capture_classes"] == ["approval", "policy_decision"]
    assert record["status"] == "complete"
    # Negative control: a clean record carries no capture-degraded marker.
    assert "capture_degraded" not in build_run_record(_fake_run())
