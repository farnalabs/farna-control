"""SNAP-05 unit contract: snapshot identity, digest and per-field provenance."""

from __future__ import annotations

import re

from farna.binding_snapshot_identity import (
    REASON_MINTED_AT_UNAVAILABLE,
    REASON_RUN_ID_UNAVAILABLE,
    SNAPSHOT_IDENTITY_FIELDS,
    compute_binding_snapshot_digest,
    seal_binding_snapshot_payload,
    snapshot_identity_provenance,
)

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _payload(run_id: str | None = None, minted_at: str | None = None) -> dict[str, object]:
    identity: dict[str, object] = {}
    if run_id is not None:
        identity["run_id"] = run_id
    if minted_at is not None:
        identity["minted_at"] = minted_at
    return {
        "schema_version": "1",
        "snapshot_identity": identity,
        "slots": [
            {
                "slot": "model_endpoint",
                "adapter_identifier": "model_endpoint/custom",
                "adapter_version": "1",
                "binding_config": {"model_backends": [{"model_id": "snapshot-model"}]},
            }
        ],
    }


def test_digest_matches_the_pinned_canonical_bytes_golden() -> None:
    payload = {
        "schema_version": "1",
        "snapshot_identity": {"run_id": "run-1", "minted_at": "2026-12-21T10:00:00+00:00"},
        "slots": [{"slot": "model_endpoint", "adapter_identifier": "adaptér", "binding_config": {"note": "café"}}],
    }

    assert compute_binding_snapshot_digest(payload) == "sha256:6de95ae96d4ccec1709013935cccba3a3c63f41b73aaf5d9ac13368b81cfac81"


def test_compute_digest_tolerates_a_payload_without_identity_or_slots() -> None:
    digest = compute_binding_snapshot_digest({"schema_version": "1"})

    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64


def test_seal_tolerates_a_non_mapping_identity_field() -> None:
    sealed = seal_binding_snapshot_payload({"schema_version": "1", "snapshot_identity": "not-a-mapping", "slots": []})

    assert sealed is not None
    assert "run_id" not in sealed["snapshot_identity"]
    assert sealed["snapshot_identity"]["snapshot_digest"].startswith("sha256:")
    assert sealed["snapshot_identity_provenance"]["run_id"]["provenance_class"] == "unavailable"


def test_identity_fields_are_the_closed_snapshot_identity_vocabulary() -> None:
    assert SNAPSHOT_IDENTITY_FIELDS == ("run_id", "minted_at", "snapshot_digest")


def test_seal_none_returns_none() -> None:
    assert seal_binding_snapshot_payload(None) is None


def test_seal_derives_a_canonical_digest_and_observed_provenance() -> None:
    sealed = seal_binding_snapshot_payload(_payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00"))

    assert sealed is not None
    identity = sealed["snapshot_identity"]
    assert identity["run_id"] == "run-1"
    assert identity["minted_at"] == "2026-12-21T10:00:00+00:00"
    assert _DIGEST_RE.fullmatch(identity["snapshot_digest"])
    assert identity["snapshot_digest"] == compute_binding_snapshot_digest(sealed)
    provenance = sealed["snapshot_identity_provenance"]
    assert provenance["run_id"] == {"provenance_class": "observed"}
    assert provenance["minted_at"] == {"provenance_class": "observed"}
    assert provenance["snapshot_digest"] == {
        "provenance_class": "derived",
        "method": "binding_snapshot.canonical_digest",
    }


def test_missing_row_identity_is_unavailable_with_a_reason_never_a_fabricated_value() -> None:
    sealed = seal_binding_snapshot_payload(_payload())

    assert sealed is not None
    identity = sealed["snapshot_identity"]
    assert "run_id" not in identity
    assert "minted_at" not in identity
    assert _DIGEST_RE.fullmatch(identity["snapshot_digest"])
    provenance = sealed["snapshot_identity_provenance"]
    assert provenance["run_id"] == {"provenance_class": "unavailable", "reason": REASON_RUN_ID_UNAVAILABLE}
    assert provenance["minted_at"] == {"provenance_class": "unavailable", "reason": REASON_MINTED_AT_UNAVAILABLE}


def test_blank_and_non_string_identity_values_are_unavailable() -> None:
    provenance = snapshot_identity_provenance({"run_id": "   ", "minted_at": 12})

    assert provenance["run_id"]["provenance_class"] == "unavailable"
    assert provenance["minted_at"]["provenance_class"] == "unavailable"
    assert provenance["snapshot_digest"]["provenance_class"] == "derived"


def test_digest_is_deterministic_and_changes_when_snapshot_content_or_identity_changes() -> None:
    base = seal_binding_snapshot_payload(_payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00"))
    repeat = seal_binding_snapshot_payload(_payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00"))
    other_identity = seal_binding_snapshot_payload(_payload(run_id="run-2", minted_at="2026-12-21T10:00:00+00:00"))
    other_content_payload = _payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00")
    other_content_payload["slots"] = [{"slot": "model_endpoint", "adapter_identifier": "other", "adapter_version": "1"}]
    other_content = seal_binding_snapshot_payload(other_content_payload)

    assert base is not None
    assert repeat is not None
    assert other_identity is not None
    assert other_content is not None
    assert base["snapshot_identity"]["snapshot_digest"] == repeat["snapshot_identity"]["snapshot_digest"]
    assert base["snapshot_identity"]["snapshot_digest"] != other_identity["snapshot_identity"]["snapshot_digest"]
    assert base["snapshot_identity"]["snapshot_digest"] != other_content["snapshot_identity"]["snapshot_digest"]


def test_seal_does_not_mutate_the_input_payload() -> None:
    original = _payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00")

    sealed = seal_binding_snapshot_payload(original)

    assert sealed is not None
    assert sealed is not original
    assert "snapshot_digest" not in original["snapshot_identity"]
    assert "snapshot_identity_provenance" not in original


def test_seal_recomputes_the_digest_after_a_slot_changes() -> None:
    payload = seal_binding_snapshot_payload(_payload(run_id="run-1", minted_at="2026-12-21T10:00:00+00:00"))
    assert payload is not None
    before = payload["snapshot_identity"]["snapshot_digest"]
    payload["slots"][0]["binding_config"]["config"] = "[REDACTED]"

    resealed = seal_binding_snapshot_payload(payload)

    assert resealed is not None
    after = resealed["snapshot_identity"]["snapshot_digest"]
    assert after != before
    assert after == compute_binding_snapshot_digest(resealed)
