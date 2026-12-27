"""Pre-signing redaction for the signed evidence pack (FAR-3215).

Covers the redaction helpers, the manifest descriptor, an end-to-end redacted
pack that verifies VALID offline while hiding the secrets, tamper rejection, and
the ``farna-control evidence verify`` output for a redacted pack.
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from farna.cli.evidence import _format_result
from farna.cli.evidence import evidence as evidence_cli
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    canonical_json_bytes,
    decode_ndjson,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import (
    PACK_EXCLUDED_FIELDS,
    PACK_REDACTION_CLASSES,
    PACK_STRUCTURAL_REDACTED_KEYS,
    build_exclusion_manifest,
    build_redaction_descriptor,
    redact_event_payloads,
    redact_run_record,
)
from farna.core.evidence_pack.verify import OUTCOME_TAMPERED, OUTCOME_VERIFIED, OfflineVerificationResult
from farna.core.evidence_redaction import REDACTED_SENTINEL, apply_redaction_with_extra_keys

_ORG = "00000000-0000-0000-0000-0000000000c1"
_RUN_ID = "00000000-0000-0000-0000-0000000000c2"
_CREATED_AT = "2026-12-12T12:00:00+00:00"
_PR_URL = "https://github.com/farnalabs/farna-control/pull/9"
_SECRET = "SECRET-ALPHA"
_REVIEWER = "Dana Reviewer"
_ERROR_DETAIL = "INTERNAL-ERR-XYZ"


def _event(payload: dict[str, Any], *, event_id: str = "evt-1", previous_hash: str | None = "abc") -> dict[str, Any]:
    return {
        "id": event_id,
        "event_type": "run.completed",
        "actor_user_id": "00000000-0000-0000-0000-0000000000c3",
        "resource_type": "run",
        "resource_id": _RUN_ID,
        "payload_json": payload,
        "request_id": "req-1",
        "previous_hash": previous_hash,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


class TestRedactEventPayloads:
    def test_replaces_class_covered_and_extra_keys(self) -> None:
        events = [
            _event(
                {
                    "raw_output": _SECRET,
                    "actor_display_name": _REVIEWER,
                    "status": "ok",
                    "nested": {"raw": "nested-secret"},
                }
            )
        ]

        redacted, changed, fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))

        payload = redacted[0]["payload_json"]
        assert payload["raw_output"] == REDACTED_SENTINEL
        assert payload["actor_display_name"] == REDACTED_SENTINEL
        assert payload["nested"]["raw"] == REDACTED_SENTINEL
        assert payload["status"] == "ok"
        assert changed == 1
        assert fields == {"raw_output", "actor_display_name", "raw"}

    def test_leaves_structural_event_keys_untouched(self) -> None:
        original = _event({"raw_output": _SECRET})

        redacted, _changed, _fields = redact_event_payloads([original], frozenset(PACK_REDACTION_CLASSES))

        for key in ("id", "created_at", "previous_hash", "event_type", "actor_user_id", "resource_type", "resource_id", "request_id"):
            assert redacted[0][key] == original[key]

    def test_does_not_mutate_the_input(self) -> None:
        events = [_event({"raw_output": _SECRET, "actor_display_name": _REVIEWER})]
        snapshot = copy.deepcopy(events)

        redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))

        assert events == snapshot

    def test_counts_only_events_whose_payload_changed(self) -> None:
        changed_event = _event({"raw_output": _SECRET}, event_id="evt-1")
        clean_event = _event({"status": "ok"}, event_id="evt-2", previous_hash="def")

        redacted, changed, fields = redact_event_payloads([changed_event, clean_event], frozenset(PACK_REDACTION_CLASSES))

        assert changed == 1
        assert redacted[1]["payload_json"] == {"status": "ok"}
        assert fields == {"raw_output"}

    def test_leaves_a_none_payload_unchanged(self) -> None:
        event = _event({}, event_id="evt-1")
        event["payload_json"] = None

        redacted, changed, fields = redact_event_payloads([event], frozenset(PACK_REDACTION_CLASSES))

        assert redacted[0]["payload_json"] is None
        assert changed == 0
        assert not fields

    def test_redacts_field_provenance_values_at_any_depth(self) -> None:
        events = [
            _event(
                {
                    "status": "ok",
                    "field_provenance": [{"field": "config", "value": _SECRET}],
                    "nested": {"field_provenance": [{"field": "run_classification.delivered_pr_urls", "value": [_PR_URL]}]},
                }
            )
        ]
        snapshot = copy.deepcopy(events)

        redacted, changed, fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))

        payload = redacted[0]["payload_json"]
        assert payload["field_provenance"][0]["value"] == REDACTED_SENTINEL
        assert payload["nested"]["field_provenance"][0]["value"] == REDACTED_SENTINEL
        assert changed == 1
        assert fields == {"config", "delivered_pr_urls"}
        assert events == snapshot

    def test_redacts_a_list_payload(self) -> None:
        """A non-dict payload is walked, not skipped — a list must not fail open."""
        event = _event({}, event_id="evt-1")
        event["payload_json"] = [{"raw_output": _SECRET, "actor_display_name": _REVIEWER}, {"status": "ok"}]

        redacted, changed, fields = redact_event_payloads([event], frozenset(PACK_REDACTION_CLASSES))

        payload = redacted[0]["payload_json"]
        assert payload[0]["raw_output"] == REDACTED_SENTINEL
        assert payload[0]["actor_display_name"] == REDACTED_SENTINEL
        assert payload[1]["status"] == "ok"
        assert changed == 1
        assert fields == {"raw_output", "actor_display_name"}

    def test_a_replaced_key_is_not_reported_twice_under_itself(self) -> None:
        """A covered key is reported once; its subtree is replaced wholesale."""
        events = [_event({"config": {"raw_output": _SECRET}})]

        redacted, _changed, fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))

        assert redacted[0]["payload_json"]["config"] == REDACTED_SENTINEL
        assert fields == {"config"}


class TestRedactRunRecord:
    def test_replaces_extra_and_class_keys(self) -> None:
        record = {
            "run_id": _RUN_ID,
            "status": "complete",
            "created_at": _CREATED_AT,
            "snapshot_id": "snap-internal",
            "error_detail": _ERROR_DETAIL,
            "run_classification": {
                "value": "delivered",
                "delivered_pr_urls": [_PR_URL],
            },
        }

        redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

        assert redacted["error_detail"] == REDACTED_SENTINEL
        assert redacted["snapshot_id"] == REDACTED_SENTINEL
        assert redacted["run_classification"]["delivered_pr_urls"] == REDACTED_SENTINEL
        assert redacted["run_classification"]["value"] == "delivered"
        assert redacted["run_id"] == _RUN_ID
        assert redacted["status"] == "complete"
        assert redacted["created_at"] == _CREATED_AT
        assert fields == {"error_detail", "snapshot_id", "delivered_pr_urls"}

    def test_does_not_mutate_the_input(self) -> None:
        record = {"error_detail": _ERROR_DETAIL, "run_classification": {"delivered_pr_urls": [_PR_URL]}}
        snapshot = copy.deepcopy(record)

        redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

        assert record == snapshot


def test_build_exclusion_manifest_enumerates_redacted_and_excluded_fields() -> None:
    manifest = build_exclusion_manifest(
        redacted_fields={"raw_output", "actor_display_name"},
        excluded_fields={"input_payload"},
        redacted_event_count=2,
    )

    assert manifest == {
        "version": "1",
        "redacted_fields": ["actor_display_name", "raw_output"],
        "excluded_fields": ["input_payload"],
        "redacted_event_count": 2,
        "note": "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest.",
    }


def test_build_redaction_descriptor_has_the_exact_shape() -> None:
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, {"raw_output", "actor_display_name"}, 2)

    assert descriptor == {
        "applied": True,
        "rule_set": ["internal_metadata", "sensitive_output"],
        "redacted_fields": ["actor_display_name", "raw_output"],
        "redacted_event_count": 2,
        "chain_recomputed_over_redacted": True,
    }


def test_structural_redacted_keys_are_the_named_extras() -> None:
    assert {"actor_display_name", "error_detail", "delivered_pr_urls"} == PACK_STRUCTURAL_REDACTED_KEYS


def test_apply_redaction_with_extra_keys_empty_set_is_a_noop() -> None:
    """An empty combined key set returns the value unchanged (never mutated)."""
    value = {"raw_output": _SECRET}

    assert apply_redaction_with_extra_keys(value, frozenset(), frozenset()) is value


class TestManifestDescriptor:
    def test_build_embeds_the_descriptor_when_supplied(self) -> None:
        private_pem, _public_pem = generate_keypair()
        descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, {"raw_output"}, 1)

        pack = build_evidence_pack(
            organisation_id=_ORG,
            events=[],
            run_ids=[_RUN_ID],
            created_at=_CREATED_AT,
            private_key_pem=private_pem,
            redaction=descriptor,
        )

        assert pack["manifest"]["redaction"] == descriptor

    def test_build_without_redaction_has_no_key(self) -> None:
        private_pem, _public_pem = generate_keypair()

        pack = build_evidence_pack(
            organisation_id=_ORG,
            events=[],
            run_ids=[_RUN_ID],
            created_at=_CREATED_AT,
            private_key_pem=private_pem,
        )

        assert "redaction" not in pack["manifest"]


def _make_linked_events() -> list[dict[str, Any]]:
    """A run-scoped, hash-linked event list carrying secrets in a payload."""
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


def _redacted_pack(private_pem: str) -> dict[str, Any]:
    """Build a redacted pack end to end (no DB), redacting BEFORE signing."""
    events = _make_linked_events()
    redacted_events, changed, event_fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))
    record = {
        "record_version": "1",
        "run_id": _RUN_ID,
        "status": "complete",
        "error_detail": _ERROR_DETAIL,
        "run_classification": {"value": "delivered", "delivered_pr_urls": [_PR_URL]},
    }
    redacted_record, record_fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = event_fields | record_fields | {"exporter_identity"}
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


def _decoded_files(pack: dict[str, Any]) -> str:
    parts = [base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]).decode("utf-8")]
    parts.append(base64.b64decode(pack["files"][RUN_RECORD_FILE]["content_b64"]).decode("utf-8"))
    return "\n".join(parts)


class TestRedactedPackEndToEnd:
    def test_redacted_pack_hides_secrets_and_verifies_offline(self) -> None:
        private_pem, public_pem = generate_keypair()

        pack = _redacted_pack(private_pem)

        manifest = pack["manifest"]
        assert manifest["redaction"]["applied"] is True
        assert manifest["redaction"]["chain_recomputed_over_redacted"] is True
        assert manifest["exclusion_manifest"]["redacted_fields"] == manifest["redaction"]["redacted_fields"]
        assert manifest["exclusion_manifest"]["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
        assert manifest["exporter_identity"] == REDACTED_SENTINEL

        decoded = _decoded_files(pack)
        assert _SECRET not in decoded
        assert _REVIEWER not in decoded
        assert _ERROR_DETAIL not in decoded
        assert _PR_URL not in decoded
        assert REDACTED_SENTINEL in decoded

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors
        assert result.redaction is not None
        assert result.exclusion_manifest is not None
        assert result.exclusion_manifest["excluded_fields"] == list(PACK_EXCLUDED_FIELDS)
        assert result.to_dict()["redaction"] is not None
        assert result.to_dict()["exclusion_manifest"] is not None

    def test_redacted_pack_keeps_event_identity_fields(self) -> None:
        private_pem, _public_pem = generate_keypair()

        pack = _redacted_pack(private_pem)

        exported = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        originals = _make_linked_events()
        assert [event["id"] for event in exported] == [event["id"] for event in originals]
        assert [event["previous_hash"] for event in exported] == [event["previous_hash"] for event in originals]
        assert [event["created_at"] for event in exported] == [event["created_at"] for event in originals]

    def test_malformed_redaction_descriptor_is_a_manifest_error(self) -> None:
        """A present-but-non-object ``redaction`` is a manifest shape error."""
        private_pem, public_pem = generate_keypair()
        pack = _redacted_pack(private_pem)
        pack["manifest"]["redaction"] = "not-an-object"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert "manifest 'redaction' must be an object" in result.errors

    def test_tampering_a_redacted_pack_fails_verification(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _redacted_pack(private_pem)

        events = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        events[0]["payload_json"]["seq"] = 99
        # Re-encode the two events as NDJSON with the first payload mutated.
        lines = [json.dumps(event, sort_keys=True, separators=(",", ":")) for event in events]
        tampered_bytes = ("\n".join(lines) + "\n").encode("utf-8")
        pack["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(tampered_bytes).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.outcome == OUTCOME_TAMPERED

    def test_unredacted_pack_to_dict_omits_the_redaction_key(self) -> None:
        private_pem, public_pem = generate_keypair()
        pack = build_evidence_pack(
            organisation_id=_ORG,
            events=_make_linked_events()[:1],
            run_ids=[_RUN_ID],
            created_at=_CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True, result.errors
        assert result.redaction is None
        assert "redaction" not in result.to_dict()
        assert "exclusion_manifest" not in result.to_dict()

    def test_a_tampered_manifest_hides_the_descriptor(self) -> None:
        """A descriptor is surfaced only when the signature still verifies."""
        private_pem, public_pem = generate_keypair()
        pack = _redacted_pack(private_pem)
        # Mutating the signed manifest breaks authorship, so the self-reported
        # descriptor is not shown.
        pack["manifest"]["created_at"] = "1999-01-01T00:00:00+00:00"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert result.redaction is None


class TestCliRedactedPack:
    def _write(self, tmp_path: Path, pack: dict[str, Any], public_pem: str) -> tuple[Path, Path]:
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")
        return pack_path, key_path

    def test_cli_reports_the_redaction_note_and_verifies(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = self._write(tmp_path, _redacted_pack(private_pem), public_pem)

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[0] == "VALID"
        assert "redaction:" in result.output
        assert "exclusions:" in result.output
        assert "completeness is limited to the signed exclusion manifest" in result.output
        assert "chain re-derived over redacted events" in result.output

    def test_cli_json_includes_the_redaction_object(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = self._write(tmp_path, _redacted_pack(private_pem), public_pem)

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["redaction"] is not None
        assert payload["redaction"]["applied"] is True

    def test_formatter_tolerates_a_hostile_descriptor(self) -> None:
        """A tampered descriptor (rule_set an object, count a string) never raises."""
        result = OfflineVerificationResult(
            valid=True,
            manifest_ok=True,
            authorship_ok=True,
            files_ok=True,
            chain_ok=True,
            errors=(),
            outcome=OUTCOME_VERIFIED,
            redaction={"rule_set": {"not": "a-list"}, "redacted_event_count": "many"},
        )

        output = _format_result(result)

        assert output.splitlines()[0] == "VALID"
        assert "redaction:" in output
        assert "rule set: " in output


def test_redacted_run_record_preserves_provenance_metadata_and_redacts_values() -> None:
    """Redaction keeps classes/qualifiers but cannot leak a redacted value via provenance."""
    from types import SimpleNamespace

    from farna.core.evidence_pack.run_record import build_run_record

    run = SimpleNamespace(
        id=None,
        organisation_id=None,
        run_number=None,
        pipeline_id=None,
        snapshot_id=None,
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
    record = build_run_record(run)
    before = {entry["field"]: entry for entry in record["field_provenance"]}
    assert before["run_classification.delivered_pr_urls"]["value"] == [_PR_URL]

    redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))
    by_field = {entry["field"]: entry for entry in redacted["field_provenance"]}

    assert by_field["status"]["provenance_class"] == "observed"
    assert by_field["status"]["value"] == "complete"
    assert by_field["run_classification.value"]["provenance_class"] == "derived"
    assert by_field["run_classification.value"]["method"] == "pipeline_engine.classify_run"
    assert by_field["run_classification.delivered_pr_urls"]["provenance_class"] == "reported"
    assert by_field["run_classification.delivered_pr_urls"]["author"] == "agent"
    assert by_field["run_classification.delivered_pr_urls"]["value"] == REDACTED_SENTINEL
    assert by_field["total_cost_usd"]["provenance_class"] == "unavailable"
    assert by_field["total_cost_usd"]["reason"] == "Total cost has not been reported for this run."
    assert _PR_URL not in json.dumps(redacted)
    assert "delivered_pr_urls" in fields


def test_redacted_run_record_keeps_malformed_provenance_entries_without_crashing() -> None:
    record = {
        "field_provenance": [
            "not-a-record",
            {"field": 123, "provenance_class": "observed", "value": "x"},
            {"field": "delivered_pr_urls", "provenance_class": "reported", "author": "agent", "value": None},
        ]
    }

    redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

    assert redacted["field_provenance"] == record["field_provenance"]
    assert not fields


def test_redacted_run_record_reseals_the_binding_snapshot_identity_digest() -> None:
    from farna.binding_snapshot_identity import compute_binding_snapshot_digest, seal_binding_snapshot_payload

    payload = seal_binding_snapshot_payload(
        {
            "schema_version": "1",
            "snapshot_identity": {"run_id": "run-1", "minted_at": "2026-12-21T10:00:00+00:00"},
            "slots": [
                {
                    "slot": "model_endpoint",
                    "binding_config": {"config": {"secret": _SECRET}},
                }
            ],
        }
    )
    assert payload is not None
    before = payload["snapshot_identity"]["snapshot_digest"]
    record = {"binding_snapshot": payload}

    redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

    snapshot = redacted["binding_snapshot"]
    assert snapshot["slots"][0]["binding_config"]["config"] == REDACTED_SENTINEL
    assert snapshot["snapshot_identity"]["run_id"] == "run-1"
    assert snapshot["snapshot_identity_provenance"]["run_id"] == {"provenance_class": "observed"}
    assert snapshot["snapshot_identity"]["snapshot_digest"] != before
    assert snapshot["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(snapshot)
    assert _SECRET not in json.dumps(redacted)
    assert "config" in fields


def test_redacted_run_record_tolerates_a_non_mapping_binding_snapshot() -> None:
    record = {"binding_snapshot": "not-a-mapping", "error_detail": _ERROR_DETAIL}

    redacted, fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))

    assert redacted["binding_snapshot"] == "not-a-mapping"
    assert redacted["error_detail"] == REDACTED_SENTINEL
    assert "error_detail" in fields
