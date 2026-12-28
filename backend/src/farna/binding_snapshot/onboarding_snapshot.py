"""Immutable run contract snapshot captured at binding-snapshot mint.

Records the caller-supplied source ref/SHA (labelled supplied and shape-checked,
never verified against the repository), the environment profile and runtime
adapter digests, model backend identities, the workflow snapshot version and
the connector references frozen for the run. Every value is either
observed/resolved, caller-supplied, or explicitly marked ``unresolved``; no
value is invented and no credential value is stored.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

ONBOARDING_RUN_SNAPSHOT_KEY = "onboarding_run_snapshot"
RUN_SNAPSHOT_SCHEMA_VERSION = "1"
SNAPSHOT_DIGEST_KEY = "snapshot_digest"
DIGEST_PREFIX = "sha256:"
STATE_KEY = "state"
REASON_KEY = "reason"
STATE_RESOLVED = "resolved"
STATE_UNRESOLVED = "unresolved"
STATE_SUPPLIED = "supplied"
VERIFIED_KEY = "verified"
SOURCE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")
SOURCE_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{4,64}$")
PROVIDER_KEY = "provider"
REF_KEY = "ref"
COMMIT_SHA_KEY = "commit_sha"
PIPELINE_ID_KEY = "pipeline_id"
SNAPSHOT_ID_KEY = "snapshot_id"
SNAPSHOT_VERSION_KEY = "snapshot_version"
NAME_KEY = "name"
CONNECTOR_INSTANCE_ID_KEY = "connector_instance_id"


def canonical_json(value: Any) -> str:
    """Deterministic JSON for digesting snapshot content."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def snapshot_content_digest(snapshot: Mapping[str, Any]) -> str:
    """SHA-256 digest over the snapshot content excluding its own digest key."""
    content = {key: value for key, value in snapshot.items() if key != SNAPSHOT_DIGEST_KEY}
    return f"{DIGEST_PREFIX}{hashlib.sha256(canonical_json(content).encode()).hexdigest()}"


def verify_run_snapshot_digest(snapshot: Mapping[str, Any]) -> bool:
    """True when the stored digest matches the snapshot content."""
    stored = snapshot.get(SNAPSHOT_DIGEST_KEY)
    return isinstance(stored, str) and stored == snapshot_content_digest(snapshot)


def _clean_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _valid_source_ref(value: str) -> bool:
    return bool(SOURCE_REF_PATTERN.fullmatch(value)) and ".." not in value and not value.endswith(("/", "."))


def _valid_source_sha(value: str) -> bool:
    return bool(SOURCE_SHA_PATTERN.fullmatch(value))


def _source_block(source: Any) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        return {
            STATE_KEY: STATE_UNRESOLVED,
            VERIFIED_KEY: False,
            REASON_KEY: "no source selection was supplied at run creation",
        }
    fields: dict[str, str] = {}
    for key in (PROVIDER_KEY, "repository", REF_KEY, COMMIT_SHA_KEY):
        cleaned = _clean_text(source.get(key))
        if cleaned is not None:
            fields[key] = cleaned
    if REF_KEY in fields and not _valid_source_ref(fields[REF_KEY]):
        return {
            STATE_KEY: STATE_UNRESOLVED,
            VERIFIED_KEY: False,
            REASON_KEY: "source ref is not a valid repository ref name",
            **fields,
        }
    if COMMIT_SHA_KEY in fields and not _valid_source_sha(fields[COMMIT_SHA_KEY]):
        return {
            STATE_KEY: STATE_UNRESOLVED,
            VERIFIED_KEY: False,
            REASON_KEY: "source commit_sha is not a hexadecimal commit SHA",
            **fields,
        }
    if REF_KEY in fields and COMMIT_SHA_KEY in fields:
        return {STATE_KEY: STATE_SUPPLIED, VERIFIED_KEY: False, **fields}
    missing = [key for key in (REF_KEY, COMMIT_SHA_KEY) if key not in fields]
    return {
        STATE_KEY: STATE_UNRESOLVED,
        VERIFIED_KEY: False,
        REASON_KEY: f"source selection is missing {', '.join(missing)}",
        **fields,
    }


def _copy_fields(source: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    return {key: source.get(key) for key in keys}


def _environment_block(
    execution_snapshot: Mapping[str, Any],
    frozen_profile_config: Any,
) -> dict[str, Any]:
    runtime = _copy_fields(execution_snapshot, ("adapter_identifier", "adapter_version", "adapter_digest", "manifest_digest"))
    runtime_digest = f"{DIGEST_PREFIX}{hashlib.sha256(canonical_json(runtime).encode()).hexdigest()}"
    runtime_block: dict[str, Any] = {STATE_KEY: STATE_RESOLVED, **runtime, "runtime_digest": runtime_digest}
    profile_block: dict[str, Any]
    if isinstance(frozen_profile_config, Mapping):
        profile_block = {
            STATE_KEY: STATE_RESOLVED,
            "profile_id": frozen_profile_config.get("id"),
            NAME_KEY: frozen_profile_config.get(NAME_KEY),
            "provider_type": frozen_profile_config.get("provider_type"),
            "config_digest": f"{DIGEST_PREFIX}{hashlib.sha256(canonical_json(frozen_profile_config).encode()).hexdigest()}",
        }
    else:
        profile_block = {
            STATE_KEY: STATE_UNRESOLVED,
            REASON_KEY: "no environment profile was bound at mint",
        }
    return {"profile": profile_block, "runtime": runtime_block}


def _model_block(model_snapshot: Mapping[str, Any]) -> dict[str, Any]:
    backend_config = model_snapshot.get("binding_config")
    backends = backend_config.get("model_backends") if isinstance(backend_config, Mapping) else None
    entries: list[dict[str, Any]] = []
    if isinstance(backends, Sequence) and not isinstance(backends, str):
        for entry in backends:
            if not isinstance(entry, Mapping):
                continue
            identity = {
                "model_backend_id": entry.get("model_backend_id"),
                NAME_KEY: entry.get(NAME_KEY),
                PROVIDER_KEY: entry.get(PROVIDER_KEY),
                "model_id": entry.get("model_id"),
                "fallback_backend_ids": list(entry.get("fallback_backend_ids") or []),
            }
            identity_digest = f"{DIGEST_PREFIX}{hashlib.sha256(canonical_json(identity).encode()).hexdigest()}"
            entries.append({**identity, "identity_digest": identity_digest})
    if not entries:
        return {
            STATE_KEY: STATE_UNRESOLVED,
            REASON_KEY: "no model identity was pinned or requested for this run",
            "backends": [],
        }
    return {
        STATE_KEY: STATE_RESOLVED,
        "backends": entries,
        "served_identities": list(model_snapshot.get("model_served_identities") or []),
    }


def _workflow_block(context: Mapping[str, Any]) -> dict[str, Any]:
    pipeline_id = _clean_text(context.get(PIPELINE_ID_KEY))
    snapshot_id = _clean_text(context.get(SNAPSHOT_ID_KEY))
    snapshot_version = context.get(SNAPSHOT_VERSION_KEY)
    if pipeline_id and snapshot_id and isinstance(snapshot_version, int):
        return {
            STATE_KEY: STATE_RESOLVED,
            PIPELINE_ID_KEY: pipeline_id,
            SNAPSHOT_ID_KEY: snapshot_id,
            SNAPSHOT_VERSION_KEY: snapshot_version,
        }
    missing: list[str] = []
    if not pipeline_id:
        missing.append(PIPELINE_ID_KEY)
    if not snapshot_id:
        missing.append(SNAPSHOT_ID_KEY)
    if not isinstance(snapshot_version, int):
        missing.append(SNAPSHOT_VERSION_KEY)
    return {
        STATE_KEY: STATE_UNRESOLVED,
        REASON_KEY: f"workflow snapshot reference is missing {', '.join(missing)}",
        PIPELINE_ID_KEY: pipeline_id,
        SNAPSHOT_ID_KEY: snapshot_id,
        SNAPSHOT_VERSION_KEY: snapshot_version if isinstance(snapshot_version, int) else None,
    }


def _connector_references(conformance_connectors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    references: list[dict[str, Any]] = []
    for surface in conformance_connectors:
        if not isinstance(surface, Mapping):
            continue
        instance_id = _clean_text(surface.get(CONNECTOR_INSTANCE_ID_KEY))
        if instance_id is None:
            continue
        reference: dict[str, Any] = {CONNECTOR_INSTANCE_ID_KEY: instance_id}
        reference.update(_copy_fields(surface, ("connector_type_id", "status")))
        reference["present"] = surface.get("present") is True
        references.append(reference)
    references.sort(key=lambda item: str(item[CONNECTOR_INSTANCE_ID_KEY]))
    return references


def build_onboarding_run_snapshot(
    *,
    execution_snapshot: Mapping[str, Any],
    model_snapshot: Mapping[str, Any],
    frozen_profile_config: Any,
    conformance_connectors: Sequence[Mapping[str, Any]] = (),
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the immutable run contract snapshot payload for one run."""
    ctx = context if isinstance(context, Mapping) else {}
    payload: dict[str, Any] = {
        "schema_version": RUN_SNAPSHOT_SCHEMA_VERSION,
        "source": _source_block(ctx.get("source")),
        "environment": _environment_block(execution_snapshot, frozen_profile_config),
        "model": _model_block(model_snapshot),
        "workflow": _workflow_block(ctx),
        "connector_references": _connector_references(conformance_connectors),
    }
    payload[SNAPSHOT_DIGEST_KEY] = snapshot_content_digest(payload)
    return payload


def read_onboarding_run_snapshot(snapshot_slot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Read the run contract snapshot from an execution_environment slot payload."""
    if not isinstance(snapshot_slot, Mapping):
        return None
    config = snapshot_slot.get("binding_config")
    if not isinstance(config, Mapping):
        return None
    value = config.get(ONBOARDING_RUN_SNAPSHOT_KEY)
    return dict(value) if isinstance(value, Mapping) else None


__all__ = [
    "COMMIT_SHA_KEY",
    "CONNECTOR_INSTANCE_ID_KEY",
    "DIGEST_PREFIX",
    "NAME_KEY",
    "ONBOARDING_RUN_SNAPSHOT_KEY",
    "PIPELINE_ID_KEY",
    "PROVIDER_KEY",
    "REASON_KEY",
    "REF_KEY",
    "RUN_SNAPSHOT_SCHEMA_VERSION",
    "SNAPSHOT_DIGEST_KEY",
    "SNAPSHOT_ID_KEY",
    "SNAPSHOT_VERSION_KEY",
    "STATE_KEY",
    "STATE_RESOLVED",
    "STATE_SUPPLIED",
    "STATE_UNRESOLVED",
    "VERIFIED_KEY",
    "build_onboarding_run_snapshot",
    "canonical_json",
    "read_onboarding_run_snapshot",
    "snapshot_content_digest",
    "verify_run_snapshot_digest",
]
