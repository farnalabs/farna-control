"""Unit tests for the immutable onboarding run snapshot (FAR-3568)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import farna.binding_snapshot.mint as binding_mint
from farna.binding_snapshot import (
    ONBOARDING_RUN_SNAPSHOT_KEY,
    build_slot_snapshots,
    read_onboarding_run_snapshot,
    snapshot_content_digest,
    verify_run_snapshot_digest,
)
from farna.binding_snapshot.onboarding_snapshot import build_onboarding_run_snapshot
from farna.db.models.run_binding_snapshot import (
    RunBindingSnapshot,
    RunBindingSnapshotImmutableError,
    _block_run_binding_snapshot_update,
)

_EXECUTION_SNAPSHOT = {
    "adapter_identifier": "e2b",
    "adapter_version": "1",
    "adapter_digest": "sha256:" + "a" * 64,
    "manifest_digest": "sha256:" + "b" * 64,
}
_MODEL_SNAPSHOT = {
    "binding_config": {
        "model_backends": [
            {
                "model_backend_id": "backend-1",
                "name": "Primary",
                "provider": "openai",
                "model_id": "gpt-4o",
                "fallback_backend_ids": [],
            }
        ]
    },
    "model_served_identities": ["openai:gpt-4o"],
}
_PROFILE_CONFIG = {
    "id": str(uuid.uuid4()),
    "name": "Local runner",
    "provider_type": "local",
    "config_json": {"workspace_folder_id": str(uuid.uuid4())},
}


def test_snapshot_records_supplied_source_and_resolves_observed_fields() -> None:
    snapshot = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=_MODEL_SNAPSHOT,
        frozen_profile_config=_PROFILE_CONFIG,
        conformance_connectors=(
            {"connector_instance_id": "c-2", "present": True, "connector_type_id": "linear", "status": "active"},
            {"connector_instance_id": "c-1", "present": False},
        ),
        context={
            "pipeline_id": "pipeline-1",
            "snapshot_id": "snapshot-1",
            "snapshot_version": 7,
            "source": {"provider": "github", "repository": "org/repo", "ref": "main", "commit_sha": "abc123"},
        },
    )

    assert snapshot["source"]["state"] == "supplied"
    assert snapshot["source"]["verified"] is False
    assert snapshot["source"]["commit_sha"] == "abc123"
    assert snapshot["environment"]["profile"]["state"] == "resolved"
    assert snapshot["environment"]["runtime"]["state"] == "resolved"
    assert snapshot["environment"]["runtime"]["runtime_digest"].startswith("sha256:")
    assert snapshot["model"]["state"] == "resolved"
    assert snapshot["model"]["backends"][0]["identity_digest"].startswith("sha256:")
    assert snapshot["workflow"] == {
        "state": "resolved",
        "pipeline_id": "pipeline-1",
        "snapshot_id": "snapshot-1",
        "snapshot_version": 7,
    }
    assert [ref["connector_instance_id"] for ref in snapshot["connector_references"]] == ["c-1", "c-2"]
    assert verify_run_snapshot_digest(snapshot)


def test_snapshot_marks_unresolvable_fields_honestly() -> None:
    snapshot = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot={"binding_config": {}, "model_served_identities": []},
        frozen_profile_config=None,
        conformance_connectors=(),
        context={"source": {"ref": "main"}},
    )

    assert snapshot["source"]["state"] == "unresolved"
    assert snapshot["source"]["verified"] is False
    assert "commit_sha" in snapshot["source"]["reason"]
    assert snapshot["source"]["ref"] == "main"
    assert snapshot["environment"]["profile"] == {
        "state": "unresolved",
        "reason": "no environment profile was bound at mint",
    }
    assert snapshot["model"]["state"] == "unresolved"
    assert snapshot["workflow"]["state"] == "unresolved"
    assert not snapshot["connector_references"]


def test_snapshot_marks_malformed_source_shape_unresolved() -> None:
    bad_sha = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=_MODEL_SNAPSHOT,
        frozen_profile_config=_PROFILE_CONFIG,
        context={"source": {"ref": "main", "commit_sha": "not-a-sha"}},
    )
    assert bad_sha["source"]["state"] == "unresolved"
    assert bad_sha["source"]["verified"] is False
    assert "hexadecimal" in bad_sha["source"]["reason"]

    bad_ref = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=_MODEL_SNAPSHOT,
        frozen_profile_config=_PROFILE_CONFIG,
        context={"source": {"ref": "bad ref", "commit_sha": "abc123"}},
    )
    assert bad_ref["source"]["state"] == "unresolved"
    assert "repository ref" in bad_ref["source"]["reason"]


def test_snapshot_digest_changes_when_a_field_changes() -> None:
    snapshot = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=_MODEL_SNAPSHOT,
        frozen_profile_config=_PROFILE_CONFIG,
    )
    original_digest = snapshot["snapshot_digest"]
    assert original_digest == snapshot_content_digest(snapshot)

    tampered = dict(snapshot)
    tampered["source"] = {
        "state": "resolved",
        "provider": "github",
        "repository": "org/repo",
        "ref": "main",
        "commit_sha": "forged",
    }

    assert verify_run_snapshot_digest(tampered) is False


def test_mint_attaches_the_snapshot_to_the_execution_slot() -> None:
    snapshots = binding_mint._attach_run_snapshot(
        build_slot_snapshots(),
        conformance_connectors=(),
        context={
            "pipeline_id": "pipeline-1",
            "snapshot_id": "snapshot-1",
            "snapshot_version": 3,
            "source": None,
        },
    )

    execution_slot = next(slot for slot in snapshots if slot.slot == "execution_environment")
    record = execution_slot.to_record()
    stored = record["binding_config"][ONBOARDING_RUN_SNAPSHOT_KEY]
    assert stored["workflow"]["snapshot_version"] == 3
    assert stored["source"]["state"] == "unresolved"
    assert verify_run_snapshot_digest(stored)
    assert read_onboarding_run_snapshot(record) == stored


def test_build_slot_snapshots_without_context_keeps_the_existing_shape() -> None:
    snapshots = build_slot_snapshots()

    execution_slot = next(slot for slot in snapshots if slot.slot == "execution_environment")
    assert ONBOARDING_RUN_SNAPSHOT_KEY not in execution_slot.binding_config
    assert read_onboarding_run_snapshot(execution_slot.to_record()) is None
    assert read_onboarding_run_snapshot(None) is None


def test_binding_snapshot_content_verifies_the_onboarding_snapshot_digest() -> None:
    from dataclasses import replace

    from farna.binding_snapshot.historical import binding_snapshot_content
    from farna.binding_snapshot.schema import BindingSnapshotValidationError

    snapshots = binding_mint._attach_run_snapshot(
        build_slot_snapshots(),
        conformance_connectors=(),
        context={"pipeline_id": "pipeline-1", "snapshot_id": "snapshot-1", "snapshot_version": 3, "source": None},
    )
    content = binding_snapshot_content(snapshots)
    assert content is not None

    execution = next(slot for slot in snapshots if slot.slot == "execution_environment")
    tampered_config = dict(execution.binding_config)
    stored = dict(tampered_config[ONBOARDING_RUN_SNAPSHOT_KEY])
    stored["source"] = {"state": "resolved", "ref": "main", "commit_sha": "forged"}
    tampered_config[ONBOARDING_RUN_SNAPSHOT_KEY] = stored
    tampered = tuple(replace(slot, binding_config=tampered_config) if slot.slot == "execution_environment" else slot for slot in snapshots)
    with pytest.raises(BindingSnapshotValidationError, match="digest"):
        binding_snapshot_content(tampered)


def test_snapshot_row_update_is_refused() -> None:
    row = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(RunBindingSnapshotImmutableError):
        _block_run_binding_snapshot_update(None, None, row)  # type: ignore[arg-type] -- test passes a bare row double

    assert isinstance(RunBindingSnapshot, type)


def test_read_snapshot_ignores_malformed_shape() -> None:
    assert read_onboarding_run_snapshot({"binding_config": "bad"}) is None
    assert read_onboarding_run_snapshot({"binding_config": {ONBOARDING_RUN_SNAPSHOT_KEY: ["bad"]}}) is None


def test_snapshot_does_not_store_credentials() -> None:
    model_snapshot: dict[str, Any] = {
        "binding_config": {
            "model_backends": [
                {
                    "model_backend_id": "backend-1",
                    "name": "Primary",
                    "provider": "openai",
                    "model_id": "gpt-4o",
                    "fallback_backend_ids": [],
                    "api_key": "sk-super-secret",
                }
            ]
        }
    }
    snapshot = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=model_snapshot,
        frozen_profile_config=_PROFILE_CONFIG,
    )
    serialised = str(snapshot)
    assert "sk-super-secret" not in serialised


def test_snapshot_handles_malformed_model_entries_and_connector_surfaces() -> None:
    snapshot = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot={
            "binding_config": {
                "model_backends": [
                    {"model_backend_id": "b1", "provider": "openai", "model_id": "m", "fallback_backend_ids": []},
                    "not-a-mapping",
                ]
            },
            "model_served_identities": [],
        },
        frozen_profile_config=_PROFILE_CONFIG,
        conformance_connectors=(
            "not-a-mapping",
            {},
            {"connector_instance_id": "c-1", "present": True, "connector_type_id": "github", "status": "active"},
        ),
    )
    assert snapshot["model"]["state"] == "resolved"
    assert [entry["model_backend_id"] for entry in snapshot["model"]["backends"]] == ["b1"]
    assert snapshot["connector_references"] == [
        {
            "connector_instance_id": "c-1",
            "present": True,
            "connector_type_id": "github",
            "status": "active",
        }
    ]


def test_snapshot_handles_non_sequence_backends_and_partial_workflow_contexts() -> None:
    malformed = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot={"binding_config": {"model_backends": "not-a-list"}},
        frozen_profile_config=_PROFILE_CONFIG,
        context={"pipeline_id": "pipeline-1", "snapshot_id": None, "snapshot_version": None},
    )
    assert malformed["model"]["state"] == "unresolved"
    assert "snapshot_id" in malformed["workflow"]["reason"]
    assert "snapshot_version" in malformed["workflow"]["reason"]

    missing_pipeline = build_onboarding_run_snapshot(
        execution_snapshot=_EXECUTION_SNAPSHOT,
        model_snapshot=_MODEL_SNAPSHOT,
        frozen_profile_config=None,
        context={"pipeline_id": None, "snapshot_id": "snapshot-1", "snapshot_version": 2},
    )
    assert "pipeline_id" in missing_pipeline["workflow"]["reason"]
    assert missing_pipeline["workflow"]["snapshot_version"] == 2


def test_resolve_run_snapshot_reference_handles_uuid_string_and_missing() -> None:
    snapshot_uuid = uuid.uuid4()
    assert binding_mint._resolve_run_snapshot_reference(snapshot_id=snapshot_uuid, snapshot_version=4) == (str(snapshot_uuid), 4)
    assert binding_mint._resolve_run_snapshot_reference(snapshot_id="snapshot-1", snapshot_version=None) == ("snapshot-1", None)
    assert binding_mint._resolve_run_snapshot_reference(snapshot_id="   ", snapshot_version=2) == (None, 2)
    assert binding_mint._resolve_run_snapshot_reference(snapshot_id=None, snapshot_version=None) == (None, None)
