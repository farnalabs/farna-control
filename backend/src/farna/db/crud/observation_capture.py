"""Persistence boundary for allowlisted observation capture (OBS-01/OBS-02/OBS-03).

Every durable observation capture record goes through :func:`capture_record`,
which scrubs credentials before validation and before adding the row to the
session. A scrub failure writes a tombstone payload marked capture-degraded and
never persists the unredacted value.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.capture.contract import CAPTURE_SCHEMA_VERSION, validate_capture_payload
from farna.capture.redaction import capture_tombstone_payload, scrub_capture_payload
from farna.db.models.observation_capture import ObservationCapture

__all__ = [
    "capture_record",
    "configuration_snapshot_payload",
    "list_observation_captures",
    "policy_decision_capture_payload",
]

_log = logging.getLogger(__name__)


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


def policy_decision_capture_payload(
    *,
    decision_id: uuid.UUID | str,
    run_id: uuid.UUID | str,
    policy_id: uuid.UUID | str,
    policy_version: int,
    action: str,
    decided_at: datetime,
    node_id: uuid.UUID | str | None = None,
    evidence_ref: uuid.UUID | str | None = None,
) -> dict[str, Any]:
    """Build the allowlisted policy-decision capture payload for a recorded decision."""
    payload: dict[str, Any] = {
        "decision_id": str(decision_id),
        "run_id": str(run_id),
        "policy_id": str(policy_id),
        "policy_version": policy_version,
        "action": action,
        "decided_at": decided_at.isoformat(),
        "provenance": "attested",
    }
    if node_id is not None:
        payload["node_id"] = str(node_id)
    if evidence_ref is not None:
        payload["evidence_ref"] = str(evidence_ref)
    return payload


def _scrub_or_tombstone(
    record_class: str,
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    try:
        scrubbed = scrub_capture_payload(payload)
    except Exception:
        _log.warning("observation_capture.scrub_failed record_class=%s", record_class)
        return capture_tombstone_payload(), True
    return scrubbed, False


def capture_record(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    record_class: str,
    payload: Mapping[str, Any],
) -> ObservationCapture:
    """Scrub, validate and stage the capture row in that order."""
    scrubbed_payload, capture_degraded = _scrub_or_tombstone(record_class, payload)
    validated_payload = scrubbed_payload if capture_degraded else validate_capture_payload(record_class, scrubbed_payload)
    row = ObservationCapture(
        run_id=run_id,
        capture_class=record_class,
        schema_version=CAPTURE_SCHEMA_VERSION,
        payload=validated_payload,
        capture_degraded=capture_degraded,
    )
    session.add(row)
    return row


async def list_observation_captures(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
) -> list[ObservationCapture]:
    """Return the run's capture rows in deterministic capture order.

    Callers resolve and authorise the org-scoped run first (RLS context set);
    this read is keyed to that run and never spans organisations.
    """
    result = await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id).order_by(ObservationCapture.captured_at.asc(), ObservationCapture.id.asc()))
    return list(result.scalars().all())
