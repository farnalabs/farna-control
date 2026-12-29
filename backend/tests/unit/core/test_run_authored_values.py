"""The run-frozen authored-values reader (FAR-1397, ADR 055 §6).

Pins the read shape, the snapshot provenance, the legacy graph fallback and the
read-side secret masking so every consumer (REST, MCP, snapshot detail) reads
the same thing.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from farna.core.run_authored_values import (
    AUTHORED_VALUES_PROVENANCE,
    build_run_authored_values,
    mask_authored_values_nodes,
    mask_parameter_bindings_json,
    mask_run_authored_values,
)
from farna.credential_redaction import SENSITIVE_VALUE_MASK

_NODE_ID = "node-1"
_AGENT_ID = str(uuid.UUID("00000000-0000-0000-0000-0000000000a1"))
_SCHEMA_ID = str(uuid.UUID("00000000-0000-0000-0000-0000000000a2"))
_SET_ID = str(uuid.UUID("00000000-0000-0000-0000-0000000000a3"))
_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a4")


def _snapshot(
    *,
    parameter_bindings_json: Any = None,
    graph_json: Any = None,
    snapshot_id: Any = _SNAPSHOT_ID,
    snapshot_version: Any = 3,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=snapshot_id,
        snapshot_version=snapshot_version,
        parameter_bindings_json=parameter_bindings_json,
        graph_json=graph_json,
    )


def _binding() -> dict[str, Any]:
    return {
        "agent_id": _AGENT_ID,
        "parameter_schema_id": _SCHEMA_ID,
        "parameter_set_id": _SET_ID,
        "resolved_values": {"allowed_files": ["alpha.py", "beta.py"], "max_retries": 2},
    }


def test_reads_parameter_bindings_with_explicit_run_snapshot_provenance() -> None:
    snapshot = _snapshot(parameter_bindings_json={_NODE_ID: _binding()})

    view = build_run_authored_values(snapshot)

    assert view["provenance"] == AUTHORED_VALUES_PROVENANCE
    assert view["provenance"] == "run_snapshot"
    assert view["snapshot_id"] == str(_SNAPSHOT_ID)
    assert view["snapshot_version"] == 3
    assert view["nodes"][_NODE_ID] == {
        "agent_id": _AGENT_ID,
        "parameter_schema_id": _SCHEMA_ID,
        "parameter_set_id": _SET_ID,
        "resolved_values": {"allowed_files": ["alpha.py", "beta.py"], "max_retries": 2},
    }


def test_bindings_win_over_the_frozen_graph_copy() -> None:
    graph = {"nodes": [{"id": _NODE_ID, "_resolved_parameters": {"allowed_files": ["stale.py"]}}]}
    snapshot = _snapshot(parameter_bindings_json={_NODE_ID: _binding()}, graph_json=graph)

    view = build_run_authored_values(snapshot)

    assert view["nodes"][_NODE_ID]["resolved_values"]["allowed_files"] == ["alpha.py", "beta.py"]


def test_falls_back_to_frozen_graph_resolved_parameters_for_legacy_snapshots() -> None:
    graph = {
        "nodes": [
            {
                "id": "legacy-node",
                "agent_id": _AGENT_ID,
                "parameter_schema_id": _SCHEMA_ID,
                "parameter_set_id": _SET_ID,
                "_resolved_parameters": {"allowed_files": ["legacy.py"]},
            }
        ],
        "edges": [],
    }
    snapshot = _snapshot(parameter_bindings_json=None, graph_json=graph)

    view = build_run_authored_values(snapshot)

    assert view["nodes"] == {
        "legacy-node": {
            "agent_id": _AGENT_ID,
            "parameter_schema_id": _SCHEMA_ID,
            "parameter_set_id": _SET_ID,
            "resolved_values": {"allowed_files": ["legacy.py"]},
        }
    }


def test_empty_bindings_map_also_falls_back_to_the_graph() -> None:
    graph = {"nodes": [{"id": "g1", "_resolved_parameters": {"x": 1}}]}
    snapshot = _snapshot(parameter_bindings_json={}, graph_json=graph)

    view = build_run_authored_values(snapshot)

    assert view["nodes"]["g1"]["resolved_values"] == {"x": 1}


def test_malformed_stored_shapes_degrade_to_empty_entries() -> None:
    snapshot = _snapshot(
        parameter_bindings_json={
            "broken": "not-a-mapping",
            "odd": {"agent_id": 7, "parameter_schema_id": None, "parameter_set_id": [], "resolved_values": "nope"},
        }
    )

    view = build_run_authored_values(snapshot)

    assert view["nodes"] == {
        "odd": {
            "agent_id": None,
            "parameter_schema_id": None,
            "parameter_set_id": None,
            "resolved_values": {},
        }
    }


def test_malformed_graph_shapes_yield_no_nodes() -> None:
    assert not build_run_authored_values(_snapshot(graph_json=None))["nodes"]
    assert not build_run_authored_values(_snapshot(graph_json={"nodes": "nope"}))["nodes"]
    graph = {"nodes": ["raw", {"id": "no-resolved"}, {"id": 7, "_resolved_parameters": {"x": 1}}]}
    assert not build_run_authored_values(_snapshot(graph_json=graph))["nodes"]


def test_missing_or_odd_snapshot_metadata_degrades_to_none() -> None:
    snapshot = SimpleNamespace(id=None, snapshot_version="3")

    view = build_run_authored_values(snapshot)

    assert view["snapshot_id"] is None
    assert view["snapshot_version"] is None
    assert not view["nodes"]


def test_read_masking_masks_credential_keys_and_secret_values() -> None:
    secret = "ghp_" + "0123456789abcdef" * 3
    nodes = {
        _NODE_ID: {
            "agent_id": _AGENT_ID,
            "resolved_values": {"api_key": "opaque-token", "note": f"token {secret}", "allowed_files": ["a.py"]},
        }
    }

    masked = mask_authored_values_nodes(nodes)

    assert masked[_NODE_ID]["resolved_values"]["api_key"] == SENSITIVE_VALUE_MASK
    assert secret not in masked[_NODE_ID]["resolved_values"]["note"]
    assert masked[_NODE_ID]["resolved_values"]["allowed_files"] == ["a.py"]
    assert masked[_NODE_ID]["agent_id"] == _AGENT_ID
    # The input is never mutated.
    assert nodes[_NODE_ID]["resolved_values"]["api_key"] == "opaque-token"


def test_masking_helpers_tolerate_non_dict_shapes() -> None:
    assert mask_authored_values_nodes({"raw": "value"}) == {"raw": "value"}
    assert mask_authored_values_nodes({"n": {"resolved_values": "not-a-dict", "keep": 1}}) == {"n": {"resolved_values": "not-a-dict", "keep": 1}}
    view: dict[str, Any] = {"nodes": "not-a-dict", "provenance": "run_snapshot"}
    assert mask_run_authored_values(view) == view
    assert mask_parameter_bindings_json(None) is None
    masked = mask_parameter_bindings_json({_NODE_ID: _binding()})
    assert masked is not None
    assert masked[_NODE_ID]["resolved_values"] == {"allowed_files": ["alpha.py", "beta.py"], "max_retries": 2}


def test_mask_run_authored_values_masks_every_node() -> None:
    view = build_run_authored_values(_snapshot(parameter_bindings_json={_NODE_ID: {"resolved_values": {"password": "p"}}}))

    masked = mask_run_authored_values(view)

    assert masked["nodes"][_NODE_ID]["resolved_values"]["password"] == SENSITIVE_VALUE_MASK
    assert view["nodes"][_NODE_ID]["resolved_values"]["password"] == "p"


async def test_editing_live_parameter_set_after_capture_does_not_change_frozen_read() -> None:
    """The snapshot values are the record; a later live parameter-set edit cannot move them."""
    import pytest
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from farna.db.crud.pipeline_snapshot import _resolve_parameter_bindings
    from farna.db.models.parameter_schema import ParameterSchema
    from farna.db.models.parameter_set import ParameterSet

    pytest.importorskip("aiosqlite")
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    schema_id = uuid.uuid4()
    set_id = uuid.uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ParameterSchema.__table__.create)
            await conn.run_sync(ParameterSet.__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            schema = ParameterSchema(
                id=schema_id,
                organisation_id=org_id,
                name="files-schema",
                parameters=[{"name": "allowed_files", "type": "select", "options": ["alpha.py", "beta.py", "gamma.py"]}],
                account_id=account_id,
            )
            param_set = ParameterSet(
                id=set_id,
                organisation_id=org_id,
                parameter_schema_id=schema_id,
                version=1,
                schema_version=1,
                name="default",
                values={"allowed_files": ["alpha.py", "beta.py"]},
                account_id=account_id,
            )
            session.add_all([schema, param_set])
            await session.flush()
            node = {
                "id": "node-1",
                "agent_id": str(uuid.uuid4()),
                "parameter_schema_id": str(schema_id),
                "parameter_set_id": str(set_id),
            }
            bindings = await _resolve_parameter_bindings(session, [node], {schema_id})
            snapshot = _snapshot(parameter_bindings_json=bindings, graph_json={"nodes": [node], "edges": []})
        async with factory() as session, session.begin():
            live_set = await session.get(ParameterSet, set_id)
            assert live_set is not None
            live_set.values = {"allowed_files": ["gamma.py"]}
        async with factory() as session:
            live_set = await session.get(ParameterSet, set_id)
            assert live_set is not None
            assert live_set.values == {"allowed_files": ["gamma.py"]}
    finally:
        await engine.dispose()

    view = build_run_authored_values(snapshot)
    assert view["nodes"]["node-1"]["resolved_values"] == {"allowed_files": ["alpha.py", "beta.py"]}
