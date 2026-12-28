"""SNAP-04 model hub proof: frozen model identity overrides changed live configuration."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot, slot_snapshot
from farna.binding_snapshot.build import frozen_model_backends
from farna.core.pipeline_engine.executor_parts.hubs import _apply_frozen_model_backends, _frozen_model_backend_ids


def _snapshots() -> tuple[Any, ...]:
    backend_id = str(uuid.uuid4())
    return build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[{"agent_id": str(uuid.uuid4()), "model_backend_id": backend_id, "model_id": "frozen-model"}],
        model_backend_lookup={
            backend_id: {
                "name": "frozen-name",
                "provider": "custom",
                "model_id": "frozen-model",
                "default_params": {"fixture_map": {"hi": "hello"}},
                "fallback_backend_ids": None,
            }
        },
    ), backend_id


def test_frozen_model_backend_overrides_changed_live_row() -> None:
    snapshots, backend_id = _snapshots()
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        frozen = frozen_model_backends(slot_snapshot("model_endpoint"))
    finally:
        clear_run_binding_snapshot()
    live_row = SimpleNamespace(
        id=uuid.UUID(backend_id),
        provider="custom",
        model_id="changed-live-model",
        default_params={"fixture_map": {"hi": "changed"}},
        credentials_ciphertext=b"cipher",
        name="changed-live-name",
        fallback_backend_ids=["live-fallback-id"],
    )
    applied = _apply_frozen_model_backends([live_row], frozen)
    assert len(applied) == 1
    assert applied[0].model_id == "frozen-model"
    assert applied[0].provider == "custom"
    assert applied[0].default_params == {"fixture_map": {"hi": "hello"}}
    assert applied[0].name == "frozen-name"
    assert not applied[0].fallback_backend_ids
    assert applied[0].id == live_row.id


def test_apply_frozen_model_backends_excludes_unlisted_live_rows() -> None:
    snapshots, _backend_id = _snapshots()
    frozen = frozen_model_backends(next(entry for entry in snapshots if entry.slot == "model_endpoint"))
    live_row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model_id="live-model",
        default_params={},
        credentials_ciphertext=b"cipher",
        name="other",
        fallback_backend_ids=None,
    )
    applied = _apply_frozen_model_backends([live_row], frozen)
    assert not applied


def test_apply_frozen_model_backends_empty_snapshot_binds_no_live_rows() -> None:
    live_row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model_id="live-model",
        default_params={},
        credentials_ciphertext=b"cipher",
        name="other",
        fallback_backend_ids=None,
    )
    assert not _apply_frozen_model_backends([live_row], {})


def test_frozen_model_backend_ids_parses_only_valid_ids() -> None:
    backend_id = uuid.uuid4()
    ids = _frozen_model_backend_ids({str(backend_id): {}, "not-a-uuid": {}})
    assert ids == [backend_id]
