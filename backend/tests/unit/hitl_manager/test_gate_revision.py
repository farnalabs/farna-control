"""Unit tests for the composite HITL gate revision helper (FAR-3694)."""

from __future__ import annotations

import uuid

import pytest

from farna.core.hitl_manager.revision import (
    GOVERNANCE_SNAPSHOT_FIELDS,
    NON_GOVERNANCE_SNAPSHOT_FIELDS,
    SET_LIKE_SNAPSHOT_FIELDS,
    compute_gate_revision,
    revision_for_snapshot,
    snapshot_governance_fingerprint,
)
from farna.db.models.pipeline_snapshot import PipelineSnapshot

INPUT_HASH = "a" * 64
FINGERPRINT_A = "f" * 64
FINGERPRINT_B = "e" * 64
ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _snapshot(*, snapshot_id: uuid.UUID | None = None, version: int = 1, **overrides: object) -> PipelineSnapshot:
    values: dict[str, object] = {
        "id": snapshot_id or uuid.uuid4(),
        "organisation_id": ORG_ID,
        "pipeline_id": PIPELINE_ID,
        "snapshot_version": version,
        "account_id": None,
        "graph_json": {"nodes": [], "edges": []},
        "environment_profile_id": None,
        "environment_profile_pins_json": None,
        "agent_pins_json": None,
        "connector_bindings_json": [],
        "schema_pins_json": [],
        "prompt_pins_json": [],
        "model_backend_pins_json": [],
        "composite_bindings_json": None,
        "parameter_bindings_json": None,
        "guardrail_pins_json": None,
        "guardrail_pins_fingerprint": None,
        "policy_gate_pins_json": None,
        "policy_gate_pins_fingerprint": None,
        "tag": None,
        "notes": None,
        "version_kind": "run",
        "created_kind": "run",
        "draft": False,
        "channel": "none",
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": "manual_approval",
        "config_json": {},
        "run_context_defaults": {},
        "stdout_retention_config": None,
    }
    values.update(overrides)
    return PipelineSnapshot(**values)


def _changed_value(field: str, current: object) -> object:
    if field == "default_autonomy_level":
        return "fully_autonomous"
    if field == "max_autonomy_level":
        return "notify_on_complete"
    if isinstance(current, dict):
        return {**current, "changed": True}
    if isinstance(current, list):
        return [*current, {"changed": True}]
    if isinstance(current, str):
        return f"{current}-changed"
    return {"changed": True}


def test_revision_is_a_64_char_sha256_hex_digest() -> None:
    revision = compute_gate_revision(INPUT_HASH, FINGERPRINT_A)
    assert revision is not None
    assert len(revision) == 64
    assert all(character in "0123456789abcdef" for character in revision)


def test_revision_changes_when_only_the_snapshot_fingerprint_changes() -> None:
    assert compute_gate_revision(INPUT_HASH, FINGERPRINT_A) != compute_gate_revision(INPUT_HASH, FINGERPRINT_B)


def test_revision_changes_when_only_the_input_hash_changes() -> None:
    assert compute_gate_revision(INPUT_HASH, FINGERPRINT_A) != compute_gate_revision("b" * 64, FINGERPRINT_A)


def test_revision_is_deterministic() -> None:
    assert compute_gate_revision(INPUT_HASH, FINGERPRINT_A) == compute_gate_revision(INPUT_HASH, FINGERPRINT_A)


def test_revision_encoding_is_injective_across_delimiters() -> None:
    assert compute_gate_revision("ab", "c") != compute_gate_revision("a", "bc")
    assert compute_gate_revision("a:b", "c") != compute_gate_revision("a", "b:c")


def test_missing_input_hash_returns_none() -> None:
    assert compute_gate_revision(None, FINGERPRINT_A) is None
    assert compute_gate_revision("", FINGERPRINT_A) is None


def test_missing_snapshot_fingerprint_returns_none() -> None:
    assert compute_gate_revision(INPUT_HASH, None) is None
    assert compute_gate_revision(INPUT_HASH, "") is None


def test_none_never_equals_a_computed_revision() -> None:
    revision = compute_gate_revision(INPUT_HASH, FINGERPRINT_A)
    assert revision is not None
    assert compute_gate_revision(INPUT_HASH, None) != revision
    assert compute_gate_revision(None, FINGERPRINT_A) != revision


def test_fingerprint_is_a_64_char_hex_digest() -> None:
    fingerprint = snapshot_governance_fingerprint(_snapshot())
    assert len(fingerprint) == 64
    assert all(character in "0123456789abcdef" for character in fingerprint)


def test_distinct_snapshot_rows_with_identical_governance_content_share_a_fingerprint() -> None:
    first = _snapshot(snapshot_id=uuid.uuid4(), version=1)
    second = _snapshot(snapshot_id=uuid.uuid4(), version=2)
    assert first.id != second.id
    assert first.snapshot_version != second.snapshot_version
    assert snapshot_governance_fingerprint(first) == snapshot_governance_fingerprint(second)


def test_identity_and_lifecycle_fields_do_not_change_the_fingerprint() -> None:
    baseline = snapshot_governance_fingerprint(_snapshot())
    renamed = _snapshot(
        snapshot_id=uuid.uuid4(),
        version=9,
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        tag="release-tag",
        notes="operator note",
        version_kind="edit",
        created_kind="edit",
        draft=True,
        channel="canary",
    )
    assert snapshot_governance_fingerprint(renamed) == baseline


def test_uuid_governance_values_are_normalised() -> None:
    profile_id = uuid.uuid4()
    as_uuid = _snapshot(environment_profile_id=profile_id)
    as_text = _snapshot(environment_profile_id=str(profile_id))
    assert snapshot_governance_fingerprint(as_uuid) == snapshot_governance_fingerprint(as_text)
    other = _snapshot(environment_profile_id=uuid.uuid4())
    assert snapshot_governance_fingerprint(as_uuid) != snapshot_governance_fingerprint(other)


def test_key_order_does_not_change_the_fingerprint() -> None:
    first = _snapshot(graph_json={"nodes": [{"id": "n1", "x": 1, "y": 2}], "edges": []})
    second = _snapshot(graph_json={"edges": [], "nodes": [{"y": 2, "x": 1, "id": "n1"}]})
    assert snapshot_governance_fingerprint(first) == snapshot_governance_fingerprint(second)


@pytest.mark.parametrize("field", GOVERNANCE_SNAPSHOT_FIELDS)
def test_every_governance_field_changes_the_fingerprint(field: str) -> None:
    baseline = _snapshot()
    changed = _snapshot(**{field: _changed_value(field, getattr(baseline, field))})
    assert snapshot_governance_fingerprint(changed) != snapshot_governance_fingerprint(baseline)


def test_revision_for_snapshot_binds_input_hash_and_governance() -> None:
    first = _snapshot(snapshot_id=uuid.uuid4(), version=1)
    second = _snapshot(snapshot_id=uuid.uuid4(), version=2)
    revision = revision_for_snapshot(INPUT_HASH, first)
    assert revision is not None
    assert revision == revision_for_snapshot(INPUT_HASH, second)
    changed = _snapshot(snapshot_id=uuid.uuid4(), version=3, graph_json={"nodes": [{"id": "changed"}], "edges": []})
    assert revision_for_snapshot(INPUT_HASH, changed) != revision
    assert revision_for_snapshot("b" * 64, first) != revision


def test_revision_for_missing_snapshot_is_none() -> None:
    assert revision_for_snapshot(INPUT_HASH, None) is None


_SET_LIKE_ENTRIES: dict[str, list[dict[str, object]]] = {
    "guardrail_pins_json": [
        {"guardrail_id": "g1", "version": 1},
        {"guardrail_id": "g2", "version": 2},
    ],
    "policy_gate_pins_json": [
        {"policy_gate_id": "p1", "check_id": "c1", "action": "block", "node_id": "n1", "evaluation_mode": "human"},
        {"policy_gate_id": "p2", "check_id": "c2", "action": "warn", "node_id": "n2", "evaluation_mode": "automatic"},
    ],
    "schema_pins_json": [
        {"schema_id": "s1", "version": "1", "abstract_name": "Input"},
        {"schema_id": "s2", "version": "2", "abstract_name": "Output"},
    ],
    "prompt_pins_json": [
        {"agent_id": "a1", "prompt_version_hash": "h1", "prompt_version_at": "2026-01-01T00:00:00+00:00"},
        {"agent_id": "a2", "prompt_version_hash": "h2", "prompt_version_at": "2026-02-01T00:00:00+00:00"},
    ],
    "model_backend_pins_json": [
        {"agent_id": "a1", "model_backend_id": "b1", "model_id": "m1"},
        {"agent_id": "a2", "model_backend_id": "b2", "model_id": "m2"},
    ],
    "connector_bindings_json": [
        {"node_id": "n1", "connector_instance_id": "c1", "connector_type": "github", "instance_name": "Primary"},
        {"node_id": "n2", "connector_instance_id": "c2", "connector_type": "jira", "instance_name": "Secondary"},
    ],
}


@pytest.mark.parametrize("field", sorted(SET_LIKE_SNAPSHOT_FIELDS))
def test_shuffling_a_set_like_pin_list_does_not_change_the_fingerprint(field: str) -> None:
    entries = _SET_LIKE_ENTRIES[field]
    forwards = _snapshot(**{field: list(entries)})
    reversed_entries = list(reversed(entries))
    backwards = _snapshot(**{field: reversed_entries})
    assert getattr(forwards, field) != getattr(backwards, field)
    assert snapshot_governance_fingerprint(forwards) == snapshot_governance_fingerprint(backwards)


def test_prompt_version_at_metadata_does_not_change_the_fingerprint() -> None:
    base = {
        "agent_id": "a1",
        "prompt_version_hash": "h1",
        "prompt_version_at": "2026-01-01T00:00:00+00:00",
    }
    touched = {**base, "prompt_version_at": "2026-12-31T00:00:00+00:00"}
    assert snapshot_governance_fingerprint(_snapshot(prompt_pins_json=[base])) == snapshot_governance_fingerprint(_snapshot(prompt_pins_json=[touched]))
    changed = {**base, "prompt_version_hash": "h2"}
    assert snapshot_governance_fingerprint(_snapshot(prompt_pins_json=[base])) != snapshot_governance_fingerprint(_snapshot(prompt_pins_json=[changed]))


def test_connector_instance_name_metadata_does_not_change_the_fingerprint() -> None:
    base = {"node_id": "n1", "connector_instance_id": "c1", "connector_type": "github", "instance_name": "Primary"}
    renamed = {**base, "instance_name": "Renamed"}
    assert snapshot_governance_fingerprint(_snapshot(connector_bindings_json=[base])) == snapshot_governance_fingerprint(_snapshot(connector_bindings_json=[renamed]))
    rebound = {**base, "connector_instance_id": "c2"}
    assert snapshot_governance_fingerprint(_snapshot(connector_bindings_json=[base])) != snapshot_governance_fingerprint(_snapshot(connector_bindings_json=[rebound]))


def test_governance_and_non_governance_fields_partition_the_snapshot_model() -> None:
    model_columns = {column.name for column in PipelineSnapshot.__table__.columns}
    assert set(GOVERNANCE_SNAPSHOT_FIELDS) & NON_GOVERNANCE_SNAPSHOT_FIELDS == frozenset()
    assert set(GOVERNANCE_SNAPSHOT_FIELDS) | NON_GOVERNANCE_SNAPSHOT_FIELDS == model_columns
    assert set(GOVERNANCE_SNAPSHOT_FIELDS) >= SET_LIKE_SNAPSHOT_FIELDS
