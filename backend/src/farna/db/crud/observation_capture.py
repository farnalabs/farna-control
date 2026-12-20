"""Persistence boundary for allowlisted observation capture (OBS-01).

Every durable observation capture record goes through :func:`capture_record`,
which validates the payload against the closed allowlist schema before adding
the row to the session. The configuration-snapshot payload builder emits only
allowlisted metadata and configuration fields.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from farna.capture.contract import CAPTURE_SCHEMA_VERSION, validate_capture_payload
from farna.db.models.observation_capture import ObservationCapture

__all__ = [
    "capture_record",
    "configuration_snapshot_payload",
]


def _canonical_digest(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _node_count(graph_json: Mapping[str, Any]) -> int:
    nodes = graph_json.get("nodes")
    if isinstance(nodes, list):
        return len(nodes)
    return 0


def configuration_snapshot_payload(
    *,
    snapshot_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    trigger_type: str,
    execution_origin: str | None = None,
    environment_profile_id: uuid.UUID | str | None = None,
    default_autonomy_level: str | None = None,
    max_autonomy_level: str | None = None,
    graph_json: Any = None,
) -> dict[str, Any]:
    """Build the allowlisted configuration-snapshot capture payload for a run."""
    configuration: dict[str, Any] = {"trigger_type": trigger_type}
    if isinstance(execution_origin, str):
        configuration["execution_origin"] = execution_origin
    if isinstance(environment_profile_id, (uuid.UUID, str)):
        configuration["environment_profile_id"] = str(environment_profile_id)
    if isinstance(default_autonomy_level, str):
        configuration["default_autonomy_level"] = default_autonomy_level
    if isinstance(max_autonomy_level, str):
        configuration["max_autonomy_level"] = max_autonomy_level
    payload: dict[str, Any] = {
        "snapshot_id": str(snapshot_id),
        "pipeline_id": str(pipeline_id),
        "contract_version": CAPTURE_SCHEMA_VERSION,
        "provenance": "observed",
        "configuration": configuration,
    }
    if isinstance(graph_json, Mapping):
        payload["content_hash"] = _canonical_digest(graph_json)
        payload["node_count"] = _node_count(graph_json)
    return payload


def capture_record(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    record_class: str,
    payload: Mapping[str, Any],
) -> ObservationCapture:
    """Validate *payload* against its class allowlist and stage the capture row."""
    validated_payload = validate_capture_payload(record_class, payload)
    row = ObservationCapture(
        run_id=run_id,
        capture_class=record_class,
        schema_version=CAPTURE_SCHEMA_VERSION,
        payload=validated_payload,
    )
    session.add(row)
    return row
