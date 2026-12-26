"""SNAP-02 historical read projection: snapshot values only, deterministic shape."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from farna.binding_slots import BINDING_SNAPSHOT_SCHEMA_VERSION, BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot import (
    BindingSnapshotIncompleteError,
    BindingSnapshotValidationError,
    SlotBindingSnapshot,
    binding_snapshot_payload,
    build_slot_snapshots,
)
from farna.binding_snapshot_identity import (
    REASON_MINTED_AT_UNAVAILABLE,
    REASON_RUN_ID_UNAVAILABLE,
    compute_binding_snapshot_digest,
)
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK

_MINTED_AT = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def _with_row_identity(snapshots: tuple[SlotBindingSnapshot, ...], *, run_id: str = "run-1") -> tuple[SlotBindingSnapshot, ...]:
    return tuple(
        replace(
            snapshot,
            snapshot_run_id=run_id,
            snapshot_minted_at=_MINTED_AT.isoformat(),
            binding_config={"model_backends": [{"default_params": {"api_key": "raw-secret-value"}}]} if snapshot.slot == "model_endpoint" else snapshot.binding_config,
        )
        for snapshot in snapshots
    )


def test_payload_is_none_when_no_snapshot_was_minted() -> None:
    assert binding_snapshot_payload(None) is None
    assert render_binding_snapshot_payload(None) is None


def test_payload_renders_every_slot_in_closed_slot_order() -> None:
    snapshots = build_slot_snapshots()

    payload = binding_snapshot_payload(snapshots)

    assert payload is not None
    assert payload["schema_version"] == BINDING_SNAPSHOT_SCHEMA_VERSION
    slots = payload["slots"]
    assert [slot["slot"] for slot in slots] == list(BINDING_SNAPSHOT_SLOT_VALUES)
    for slot in slots:
        assert slot["adapter_identifier"]
        assert slot["adapter_digest"].startswith("sha256:")
        assert slot["manifest_digest"].startswith("sha256:")
        assert isinstance(slot["binding_config"], dict)
        assert set(slot["model_identity_provenance"]) == {
            "model_requested_classes",
            "model_requested_identities",
            "model_served_identities",
            "model_identity_origins",
        }
    assert payload["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(payload)
    assert payload["snapshot_identity_provenance"]["run_id"] == {
        "provenance_class": "unavailable",
        "reason": REASON_RUN_ID_UNAVAILABLE,
    }
    assert payload["snapshot_identity_provenance"]["minted_at"] == {
        "provenance_class": "unavailable",
        "reason": REASON_MINTED_AT_UNAVAILABLE,
    }
    assert payload["snapshot_identity_provenance"]["snapshot_digest"] == {
        "provenance_class": "derived",
        "method": "binding_snapshot.canonical_digest",
    }


def test_payload_renders_row_identity_with_observed_provenance() -> None:
    snapshots = _with_row_identity(build_slot_snapshots())

    payload = binding_snapshot_payload(snapshots)

    assert payload is not None
    identity = payload["snapshot_identity"]
    assert identity["run_id"] == "run-1"
    assert identity["minted_at"] == _MINTED_AT.isoformat()
    assert identity["snapshot_digest"] == compute_binding_snapshot_digest(payload)
    provenance = payload["snapshot_identity_provenance"]
    assert provenance["run_id"] == {"provenance_class": "observed"}
    assert provenance["minted_at"] == {"provenance_class": "observed"}
    assert provenance["snapshot_digest"]["provenance_class"] == "derived"


def test_payload_picks_the_earliest_mint_timestamp_when_rows_differ() -> None:
    snapshots = _with_row_identity(build_slot_snapshots())
    later = datetime(2026, 12, 21, 10, 0, 1, tzinfo=UTC)
    mixed = (replace(snapshots[0], snapshot_minted_at=later.isoformat()), *snapshots[1:])

    payload = binding_snapshot_payload(mixed)

    assert payload is not None
    assert payload["snapshot_identity"]["minted_at"] == _MINTED_AT.isoformat()


def test_payload_fails_closed_when_rows_belong_to_more_than_one_run() -> None:
    snapshots = _with_row_identity(build_slot_snapshots())
    mixed = (replace(snapshots[0], snapshot_run_id="other-run"), *snapshots[1:])

    with pytest.raises(BindingSnapshotValidationError):
        binding_snapshot_payload(mixed)


def test_render_masks_credentials_and_seals_the_digest_over_the_masked_content() -> None:
    snapshots = _with_row_identity(build_slot_snapshots())
    raw_payload = binding_snapshot_payload(snapshots)
    rendered = render_binding_snapshot_payload(snapshots)

    assert raw_payload is not None
    assert rendered is not None
    rendered_text = json.dumps(rendered)
    assert "raw-secret-value" not in rendered_text
    model_slot = next(slot for slot in rendered["slots"] if slot["slot"] == "model_endpoint")
    assert model_slot["binding_config"]["model_backends"][0]["default_params"]["api_key"] == SENSITIVE_VALUE_MASK
    assert rendered["snapshot_identity"]["snapshot_digest"] == compute_binding_snapshot_digest(rendered)
    assert rendered["snapshot_identity"]["snapshot_digest"] != raw_payload["snapshot_identity"]["snapshot_digest"]


def test_from_record_reads_snapshot_row_identity_metadata() -> None:
    source = build_slot_snapshots()[0].to_record()
    row = SimpleNamespace(
        **source,
        run_id="run-1",
        created_at=_MINTED_AT,
    )

    rebuilt = SlotBindingSnapshot.from_record(row)

    assert rebuilt.snapshot_run_id == "run-1"
    assert rebuilt.snapshot_minted_at == _MINTED_AT.isoformat()


def test_from_record_accepts_a_string_timestamp_and_ignores_blank_identity() -> None:
    source = build_slot_snapshots()[0].to_record()
    row: dict[str, Any] = {**source, "run_id": "   ", "created_at": _MINTED_AT.isoformat()}

    rebuilt = SlotBindingSnapshot.from_record(SimpleNamespace(**row))

    assert rebuilt.snapshot_run_id is None
    assert rebuilt.snapshot_minted_at == _MINTED_AT.isoformat()


def test_payload_orders_slots_even_when_input_is_reversed() -> None:
    snapshots = build_slot_snapshots()

    payload = binding_snapshot_payload(tuple(reversed(snapshots)))

    assert payload is not None
    assert [slot["slot"] for slot in payload["slots"]] == list(BINDING_SNAPSHOT_SLOT_VALUES)


def test_payload_fails_closed_on_an_incomplete_snapshot() -> None:
    snapshots = build_slot_snapshots()

    with pytest.raises(BindingSnapshotIncompleteError):
        binding_snapshot_payload(snapshots[:-1])
