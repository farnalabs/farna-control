from __future__ import annotations

import uuid

from farna.api.routes import runs as runs_module
from farna.connectors.credential_issuance import CREDENTIAL_CLASS_SHORT_LIVED, CREDENTIAL_CLASS_STATIC
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

_ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
_PIPELINE = uuid.UUID("22222222-2222-4222-8222-222222222222")


def _snapshot(bindings: list[dict] | None) -> PipelineSnapshot:
    return PipelineSnapshot(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_version=1,
        graph_json={"nodes": [], "edges": []},
        connector_bindings_json=bindings if bindings is not None else [],
        schema_pins_json=[],
        prompt_pins_json=[],
        model_backend_pins_json=[],
    )


def _run(snapshot: PipelineSnapshot | None = None) -> Run:
    values = {
        "id": uuid.uuid4(),
        "organisation_id": _ORG,
        "pipeline_id": _PIPELINE,
        "snapshot_id": snapshot.id if snapshot is not None else uuid.uuid4(),
        "status": "complete",
        "queue_priority": 5,
        "langgraph_thread_id": "thread-1",
    }
    run = Run(**values)
    if snapshot is not None:
        run.snapshot = snapshot
    return run


def test_resolve_credential_classes_reads_snapshot_bindings() -> None:
    snapshot = _snapshot(
        [
            {"node_id": "n1", "credential_class": CREDENTIAL_CLASS_SHORT_LIVED},
            {"node_id": "n2", "credential_class": CREDENTIAL_CLASS_STATIC},
            {"node_id": "n3", "credential_class": "unknown"},
            {"node_id": 7, "credential_class": CREDENTIAL_CLASS_STATIC},
            "malformed",
        ],
    )

    classes = runs_module._resolve_credential_classes(_run(snapshot))

    assert classes == {"n1": CREDENTIAL_CLASS_SHORT_LIVED, "n2": CREDENTIAL_CLASS_STATIC}


def test_resolve_credential_classes_returns_none_without_bindings_snapshot() -> None:
    assert runs_module._resolve_credential_classes(_run()) is None
    assert runs_module._resolve_credential_classes(_run(_snapshot([]))) is None
    assert runs_module._resolve_credential_classes(_run(_snapshot([{"node_id": "n1"}]))) is None


def test_build_run_response_surfaces_credential_classes() -> None:
    snapshot = _snapshot([{"node_id": "n1", "credential_class": CREDENTIAL_CLASS_SHORT_LIVED}])
    response = runs_module._build_run_response(_run(snapshot))

    assert response.credential_classes == {"n1": CREDENTIAL_CLASS_SHORT_LIVED}


def test_build_run_response_omits_credential_classes_without_snapshot() -> None:
    response = runs_module._build_run_response(_run())

    assert response.credential_classes is None


def test_resolve_credential_classes_returns_none_when_bindings_not_a_list() -> None:
    snapshot = _snapshot([])
    snapshot.connector_bindings_json = {"node_id": "n1", "credential_class": CREDENTIAL_CLASS_SHORT_LIVED}

    assert runs_module._resolve_credential_classes(_run(snapshot)) is None
