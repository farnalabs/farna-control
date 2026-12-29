"""Run-frozen authored values — the instruction a run gave an agent, readable by checks.

ADR 055 §6 requires the instruction the platform gave an agent to be **one
authored value used twice** — given to the agent and read by the check — and
captured for the run, so a check can never test a list the agent never received.

The capture half happens at snapshot mint: ``db.crud.pipeline_snapshot`` resolves
each node's parameter values (schema defaults, then the bound parameter set, then
the node overrides) and stores them twice on the immutable ``PipelineSnapshot`` —
baked onto the frozen graph node as ``_resolved_parameters`` and recorded as
``parameter_bindings_json``. This module is the ONE reader of that frozen record,
so the REST run read, the MCP tool and the snapshot-detail read model expose the
same shape and a check reads the same values the agent received.

Provenance is explicit: values come ONLY from the run's immutable snapshot
(``parameter_bindings_json``, falling back to the frozen graph nodes'
``_resolved_parameters`` for legacy snapshots that predate the bindings column).
Editing the live parameter set or live pipeline after the run cannot change what
this reader returns.

The composed/rendered prompt is deliberately NOT stored: it embeds resolved
parameter values, run input, prior outputs and potentially credential-bearing
context, so persisting it would create a new sensitive store outside the
snapshot's frozen input record. The frozen authored values are the authoritative
instruction record; ``POST /api/v1/runs/{run_id}/nodes/{node_id}/prompt/reveal``
reconstructs the prompt from the run's frozen template and observed run data.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from farna.credential_redaction import mask_config_json

#: Explicit provenance marker on every authored-values read: the values were read
#: from the run's immutable ``PipelineSnapshot``, never from live pipeline or
#: parameter-set rows.
AUTHORED_VALUES_PROVENANCE = "run_snapshot"

_RESOLVED_VALUES_KEY = "resolved_values"


def _as_str_or_none(value: Any) -> str | None:
    """Return *value* as a string when it is a str/UUID, else ``None``."""
    return str(value) if isinstance(value, str | uuid.UUID) else None


def _nodes_from_parameter_bindings(bindings: Any) -> dict[str, dict[str, Any]] | None:
    """Normalise stored ``parameter_bindings_json`` into the read shape.

    Returns ``None`` when the snapshot carries no bindings (absent or empty) so
    the caller can fall back to the frozen graph copy.
    """
    if not isinstance(bindings, dict) or not bindings:
        return None
    nodes: dict[str, dict[str, Any]] = {}
    for node_id, binding in bindings.items():
        if not isinstance(binding, Mapping):
            continue
        resolved = binding.get(_RESOLVED_VALUES_KEY)
        nodes[str(node_id)] = {
            "agent_id": _as_str_or_none(binding.get("agent_id")),
            "parameter_schema_id": _as_str_or_none(binding.get("parameter_schema_id")),
            "parameter_set_id": _as_str_or_none(binding.get("parameter_set_id")),
            "resolved_values": dict(resolved) if isinstance(resolved, dict) else {},
        }
    return nodes


def _nodes_from_snapshot_graph(graph_json: Any) -> dict[str, dict[str, Any]]:
    """Read the per-node ``_resolved_parameters`` baked onto a frozen graph.

    Fallback for snapshots written before ``parameter_bindings_json`` was
    populated; it reads only the snapshot's own frozen graph, never the live
    pipeline graph.
    """
    nodes: dict[str, dict[str, Any]] = {}
    raw_nodes = graph_json.get("nodes") if isinstance(graph_json, dict) else None
    if not isinstance(raw_nodes, list):
        return nodes
    for node in raw_nodes:
        if not isinstance(node, Mapping):
            continue
        node_id = node.get("id")
        resolved = node.get("_resolved_parameters")
        if not isinstance(node_id, str | uuid.UUID) or not isinstance(resolved, dict):
            continue
        nodes[str(node_id)] = {
            "agent_id": _as_str_or_none(node.get("agent_id")),
            "parameter_schema_id": _as_str_or_none(node.get("parameter_schema_id")),
            "parameter_set_id": _as_str_or_none(node.get("parameter_set_id")),
            "resolved_values": dict(resolved),
        }
    return nodes


def build_run_authored_values(snapshot: Any) -> dict[str, Any]:
    """Build the authored-values read view from a run's frozen snapshot.

    Shape::

        {
            "snapshot_id": "<uuid>" | None,
            "snapshot_version": <int> | None,
            "provenance": "run_snapshot",
            "nodes": {
                "<node_id>": {
                    "agent_id": ...,
                    "parameter_schema_id": ...,
                    "parameter_set_id": ...,
                    "resolved_values": {...},
                },
            },
        }

    ``parameter_bindings_json`` is the canonical record; the frozen graph's
    ``_resolved_parameters`` is used only when the bindings record is absent or
    empty (legacy snapshots). Malformed stored shapes degrade to empty entries
    rather than failing the read.
    """
    nodes = _nodes_from_parameter_bindings(getattr(snapshot, "parameter_bindings_json", None))
    if nodes is None:
        nodes = _nodes_from_snapshot_graph(getattr(snapshot, "graph_json", None))
    raw_id = getattr(snapshot, "id", None)
    raw_version = getattr(snapshot, "snapshot_version", None)
    return {
        "snapshot_id": _as_str_or_none(raw_id),
        "snapshot_version": raw_version if isinstance(raw_version, int) else None,
        "provenance": AUTHORED_VALUES_PROVENANCE,
        "nodes": nodes,
    }


def mask_authored_values_nodes(nodes: dict[str, Any]) -> dict[str, Any]:
    """Return a masked copy of an authored-values node mapping.

    Reads use the shipped graph-read masker (``mask_config_json``) on each
    node's ``resolved_values`` so a credential-shaped parameter value or key is
    masked on every read surface, exactly like ``parameter_overrides`` on a
    graph read. The stored snapshot is never mutated.
    """
    masked: dict[str, Any] = {}
    for node_id, entry in nodes.items():
        if not isinstance(entry, dict):
            masked[node_id] = entry
            continue
        safe_entry = dict(entry)
        resolved = entry.get(_RESOLVED_VALUES_KEY)
        if isinstance(resolved, dict):
            safe_entry[_RESOLVED_VALUES_KEY] = mask_config_json(resolved)
        masked[node_id] = safe_entry
    return masked


def mask_run_authored_values(view: dict[str, Any]) -> dict[str, Any]:
    """Mask the ``nodes`` of a :func:`build_run_authored_values` view for a read."""
    masked = dict(view)
    nodes = view.get("nodes")
    if isinstance(nodes, dict):
        masked["nodes"] = mask_authored_values_nodes(nodes)
    return masked


def mask_parameter_bindings_json(bindings: Any) -> dict[str, Any] | None:
    """Mask a stored ``parameter_bindings_json`` value for the snapshot read model."""
    if not isinstance(bindings, dict):
        return None
    return mask_authored_values_nodes(bindings)


__all__ = [
    "AUTHORED_VALUES_PROVENANCE",
    "build_run_authored_values",
    "mask_authored_values_nodes",
    "mask_parameter_bindings_json",
    "mask_run_authored_values",
]
