"""SNAP-02 historical read projection: snapshot values only, deterministic shape."""

from __future__ import annotations

import pytest

from farna.binding_slots import BINDING_SNAPSHOT_SCHEMA_VERSION, BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot import (
    BindingSnapshotIncompleteError,
    binding_snapshot_payload,
    build_slot_snapshots,
)


def test_payload_is_none_when_no_snapshot_was_minted() -> None:
    assert binding_snapshot_payload(None) is None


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


def test_payload_orders_slots_even_when_input_is_reversed() -> None:
    snapshots = build_slot_snapshots()

    payload = binding_snapshot_payload(tuple(reversed(snapshots)))

    assert payload is not None
    assert [slot["slot"] for slot in payload["slots"]] == list(BINDING_SNAPSHOT_SLOT_VALUES)


def test_payload_fails_closed_on_an_incomplete_snapshot() -> None:
    snapshots = build_slot_snapshots()

    with pytest.raises(BindingSnapshotIncompleteError):
        binding_snapshot_payload(snapshots[:-1])
