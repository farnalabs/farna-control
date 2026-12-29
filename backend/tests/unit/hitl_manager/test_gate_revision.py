"""Unit tests for the composite HITL gate revision helper (FAR-3694)."""

from __future__ import annotations

import hashlib
import uuid

from farna.core.hitl_manager.revision import compute_gate_revision

INPUT_HASH = "a" * 64
SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
OTHER_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-000000000022")


def test_revision_is_a_64_char_sha256_hex_digest() -> None:
    revision = compute_gate_revision(INPUT_HASH, SNAPSHOT_ID)
    assert revision == hashlib.sha256(f"{INPUT_HASH}:{SNAPSHOT_ID}".encode()).hexdigest()
    assert len(revision) == 64


def test_revision_changes_when_only_the_snapshot_changes() -> None:
    first = compute_gate_revision(INPUT_HASH, SNAPSHOT_ID)
    second = compute_gate_revision(INPUT_HASH, OTHER_SNAPSHOT_ID)
    assert first is not None
    assert second is not None
    assert first != second


def test_revision_changes_when_only_the_input_hash_changes() -> None:
    first = compute_gate_revision(INPUT_HASH, SNAPSHOT_ID)
    second = compute_gate_revision("b" * 64, SNAPSHOT_ID)
    assert first is not None
    assert second is not None
    assert first != second


def test_revision_accepts_uuid_and_string_snapshot_equivalently() -> None:
    assert compute_gate_revision(INPUT_HASH, SNAPSHOT_ID) == compute_gate_revision(INPUT_HASH, str(SNAPSHOT_ID))


def test_revision_is_deterministic() -> None:
    assert compute_gate_revision(INPUT_HASH, SNAPSHOT_ID) == compute_gate_revision(INPUT_HASH, SNAPSHOT_ID)


def test_missing_input_hash_returns_none() -> None:
    assert compute_gate_revision(None, SNAPSHOT_ID) is None
    assert compute_gate_revision("", SNAPSHOT_ID) is None


def test_missing_snapshot_returns_none() -> None:
    assert compute_gate_revision(INPUT_HASH, None) is None
    assert compute_gate_revision(INPUT_HASH, "") is None


def test_none_never_equals_a_computed_revision() -> None:
    revision = compute_gate_revision(INPUT_HASH, SNAPSHOT_ID)
    assert revision is not None
    assert compute_gate_revision(INPUT_HASH, None) != revision
    assert compute_gate_revision(None, SNAPSHOT_ID) != revision
    assert compute_gate_revision(None, None) != revision
