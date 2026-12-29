"""Composite HITL gate revision (ADR 076).

A gate approval's revision binds the run's ``input_hash`` to a stable
fingerprint of the governance configuration frozen in the run's
``PipelineSnapshot``. The fingerprint is computed over the snapshot's CONTENT,
never its row identity, so two snapshot rows with identical governance content
(the same graph, pins, guardrails, policy gates, environment and autonomy
settings) yield the same revision. Editing ``GOVERNANCE_SNAPSHOT_FIELDS``,
``SET_LIKE_SNAPSHOT_FIELDS``, the ignored metadata keys or the encoding changes
the persisted revision format and retro-invalidates in-flight stored revisions
at deploy.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

GOVERNANCE_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "graph_json",
    "environment_profile_id",
    "environment_profile_pins_json",
    "agent_pins_json",
    "connector_bindings_json",
    "schema_pins_json",
    "prompt_pins_json",
    "model_backend_pins_json",
    "composite_bindings_json",
    "parameter_bindings_json",
    "guardrail_pins_json",
    "guardrail_pins_fingerprint",
    "policy_gate_pins_json",
    "policy_gate_pins_fingerprint",
    "config_json",
    "run_context_defaults",
    "default_autonomy_level",
    "max_autonomy_level",
    "stdout_retention_config",
)

NON_GOVERNANCE_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "organisation_id",
        "pipeline_id",
        "snapshot_version",
        "account_id",
        "tag",
        "notes",
        "version_kind",
        "created_kind",
        "draft",
        "channel",
        "created_at",
        "updated_at",
    }
)

SET_LIKE_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
    {
        "guardrail_pins_json",
        "policy_gate_pins_json",
        "schema_pins_json",
        "prompt_pins_json",
        "model_backend_pins_json",
        "connector_bindings_json",
    }
)

IGNORED_SNAPSHOT_ENTRY_KEYS: dict[str, frozenset[str]] = {
    "prompt_pins_json": frozenset({"prompt_version_at"}),
    "connector_bindings_json": frozenset({"instance_name"}),
}


def _normalise(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _normalise(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalise(item) for item in value]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _canonical_set_like(field: str, value: Any) -> Any:
    if not isinstance(value, (list, tuple)):
        return _normalise(value)
    ignored = IGNORED_SNAPSHOT_ENTRY_KEYS.get(field, frozenset())
    entries: list[Any] = []
    for item in value:
        normalised = _normalise(item)
        if ignored and isinstance(normalised, dict):
            normalised = {key: item_value for key, item_value in normalised.items() if key not in ignored}
        entries.append(normalised)
    return sorted(entries, key=_canonical_json)


def snapshot_governance_fingerprint(snapshot: Any) -> str:
    """Canonical sha256 hex digest of a snapshot's frozen governance content.

    Covers ``GOVERNANCE_SNAPSHOT_FIELDS`` only; ``NON_GOVERNANCE_SNAPSHOT_FIELDS``
    are excluded identity, lifecycle and annotation fields. Set-like pin lists
    are sorted by canonical JSON so unordered SELECT results hash identically.
    Audit-metadata entry members that are not governance identity are excluded:
    ``prompt_version_at`` in prompt pins and ``instance_name`` in connector
    bindings.
    """
    payload: dict[str, Any] = {}
    for field in GOVERNANCE_SNAPSHOT_FIELDS:
        raw = getattr(snapshot, field, None)
        payload[field] = _canonical_set_like(field, raw) if field in SET_LIKE_SNAPSHOT_FIELDS else _normalise(raw)
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_gate_revision(input_hash: str | None, snapshot_fingerprint: str | None) -> str | None:
    """Return the sha256 hex digest of the length-prefixed pair, or ``None``.

    ``None`` when either component is missing: callers compare computed
    revisions and must treat ``None`` as unequal to every value (fail closed).
    A legacy gate whose STORED ``hitl_claims.revision`` is NULL is a separate,
    documented exception: resume skips validation for it (cannot validate).
    """
    if not isinstance(input_hash, str) or not input_hash:
        return None
    if not isinstance(snapshot_fingerprint, str) or not snapshot_fingerprint:
        return None
    encoded = f"{len(input_hash)}:{input_hash}:{len(snapshot_fingerprint)}:{snapshot_fingerprint}"
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def revision_for_snapshot(input_hash: str | None, snapshot: Any) -> str | None:
    """Composite revision for a run's input hash and frozen snapshot row."""
    if snapshot is None:
        return None
    return compute_gate_revision(input_hash, snapshot_governance_fingerprint(snapshot))
