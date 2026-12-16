"""Mint-time builder for immutable run binding snapshots (SNAP-01).

The base cell binds the closed contract reference adapter for every registered
port; concrete execution-environment and model-endpoint bindings overlay their
frozen identity and dispatch configuration for the run.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.binding_slots import BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot.schema import (
    CapabilityDeltaRecord,
    SlotBindingSnapshot,
    SnapshotProvenance,
    SnapshotProvenanceClass,
    validate_complete_slot_set,
)
from farna.port_contracts import CURRENT_CONTRACT_VERSION, Port, port_contract

MODEL_IDENTITY_PROVENANCE_METHOD = "binding_snapshot.mint_model_endpoint"
MODEL_IDENTITY_UNAVAILABLE_REASON = "no model endpoint identity is pinned for this run"
NON_MODEL_SLOT_PROVENANCE_REASON = "slot is not the model endpoint binding"

EXECUTION_ENVIRONMENT_ADAPTER_VERSION = "1"
MODEL_ENDPOINT_ADAPTER_VERSION = "1"
_REFERENCE_LICENCE = "BUSL-1.1"

_ENVIRONMENT_PROFILE_ATTRIBUTES: tuple[str, ...] = (
    "id",
    "organisation_id",
    "name",
    "provider_type",
    "image_ref",
    "capabilities_json",
    "config_json",
    "network_policy",
    "persistence_policy",
    "max_node_seconds",
    "visibility",
    "owner_team_id",
    "status",
    "provider_hint",
)


@dataclass(frozen=True, slots=True)
class SlotManifest:
    """Resolved manifest facts for one port slot."""

    port: str
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    adapter_digest: str
    manifest_digest: str
    supported_capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FrozenEnvironmentProfile:
    """Immutable dispatch view of the environment-profile binding frozen at mint."""

    id: uuid.UUID | None
    organisation_id: uuid.UUID | None
    name: str
    provider_type: str
    image_ref: str | None
    capabilities_json: list[str]
    config_json: dict[str, Any]
    network_policy: str
    persistence_policy: str
    max_node_seconds: int | None
    visibility: str
    owner_team_id: uuid.UUID | None
    status: str
    provider_hint: str | None = None
    deleted_at: None = None

    @classmethod
    def from_profile(cls, profile: Any) -> FrozenEnvironmentProfile:
        profile_id = _optional_uuid(getattr(profile, "id", None))
        organisation_id = _optional_uuid(getattr(profile, "organisation_id", None))
        owner_team_id = _optional_uuid(getattr(profile, "owner_team_id", None))
        capabilities = getattr(profile, "capabilities_json", None)
        config = getattr(profile, "config_json", None)
        raw_max = getattr(profile, "max_node_seconds", None)
        return cls(
            id=profile_id,
            organisation_id=organisation_id,
            name=str(getattr(profile, "name", "") or ""),
            provider_type=str(getattr(profile, "provider_type", "") or ""),
            image_ref=str(getattr(profile, "image_ref", "") or "") or None,
            capabilities_json=[str(value) for value in capabilities] if isinstance(capabilities, list | tuple) else [],
            config_json=dict(config) if isinstance(config, Mapping) else {},
            network_policy=str(getattr(profile, "network_policy", "outbound") or "outbound"),
            persistence_policy=str(getattr(profile, "persistence_policy", "ephemeral") or "ephemeral"),
            max_node_seconds=int(raw_max) if isinstance(raw_max, int | float | str) and str(raw_max).strip() else None,
            visibility=str(getattr(profile, "visibility", "org") or "org"),
            owner_team_id=owner_team_id,
            status=str(getattr(profile, "status", "active") or "active"),
            provider_hint=_provider_hint(profile, config),
        )

    def to_binding_config(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for name in _ENVIRONMENT_PROFILE_ATTRIBUTES:
            value = getattr(self, name)
            payload[name] = str(value) if isinstance(value, uuid.UUID) else value
        return payload

    @classmethod
    def from_binding_config(cls, payload: Mapping[str, Any] | None) -> FrozenEnvironmentProfile | None:
        if not isinstance(payload, Mapping):
            return None
        capabilities = payload.get("capabilities_json")
        config = payload.get("config_json")
        return cls(
            id=_optional_uuid(payload.get("id")),
            organisation_id=_optional_uuid(payload.get("organisation_id")),
            name=str(payload.get("name", "") or ""),
            provider_type=str(payload.get("provider_type", "") or ""),
            image_ref=_optional_string(payload.get("image_ref")),
            capabilities_json=[str(value) for value in capabilities] if isinstance(capabilities, list | tuple) else [],
            config_json=dict(config) if isinstance(config, Mapping) else {},
            network_policy=str(payload.get("network_policy", "outbound") or "outbound"),
            persistence_policy=str(payload.get("persistence_policy", "ephemeral") or "ephemeral"),
            max_node_seconds=_optional_int(payload.get("max_node_seconds")),
            visibility=str(payload.get("visibility", "org") or "org"),
            owner_team_id=_optional_uuid(payload.get("owner_team_id")),
            status=str(payload.get("status", "active") or "active"),
            provider_hint=_optional_string(payload.get("provider_hint")),
        )


def adapter_digest(identifier: str, version: str) -> str:
    """Deterministic adapter identity digest for a declared adapter identity."""
    payload = f"{identifier}@{version}".encode()
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _canonical_digest(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def _manifest_digest(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _canonical_digest(canonical)


def reference_manifest_payload(port: Port) -> dict[str, Any]:
    """Build the closed reference adapter manifest payload for a registered port."""
    contract = port_contract(port)
    identifier = f"contract-reference:{port.value}"
    digest = _canonical_digest(f"{identifier}:{contract.contract_version}")
    capabilities = sorted(contract.capabilities)
    events = sorted(contract.governance_events)
    return {
        "port": port.value,
        "contract_version": contract.contract_version,
        "adapter": {
            "identifier": identifier,
            "version": contract.contract_version,
            "digest": digest,
        },
        "required_capabilities": capabilities,
        "optional_capabilities": [],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": events,
        "adapter_private_events": [],
        "licence_metadata": {"licence": _REFERENCE_LICENCE, "bundled_components": []},
        "proof_references": [
            {
                "kind": "conformance_kit",
                "reference": f"conformance-kit:{port.value}:{CURRENT_CONTRACT_VERSION}",
                "passed": True,
                "contract_version": CURRENT_CONTRACT_VERSION,
                "adapter_digest": digest,
                "kit_contract_version": CURRENT_CONTRACT_VERSION,
            }
        ],
    }


def slot_manifest_from_payload(payload: Mapping[str, Any]) -> SlotManifest:
    """Resolve the snapshot manifest facts from a closed manifest payload."""
    adapter = payload["adapter"]
    required = set(payload.get("required_capabilities") or [])
    optional = set(payload.get("optional_capabilities") or [])
    return SlotManifest(
        port=str(payload["port"]),
        contract_version=str(payload["contract_version"]),
        adapter_identifier=str(adapter["identifier"]),
        adapter_version=str(adapter["version"]),
        adapter_digest=str(adapter["digest"]),
        manifest_digest=_manifest_digest(payload),
        supported_capabilities=tuple(sorted(required | optional)),
    )


def base_cell_slot_manifests() -> dict[str, SlotManifest]:
    """Return the base-cell reference adapter manifest for every closed port slot."""
    return {port.value: slot_manifest_from_payload(reference_manifest_payload(port)) for port in Port}


def _manifest_with_adapter(
    port: Port,
    *,
    identifier: str,
    version: str,
    digest: str,
) -> SlotManifest:
    payload = reference_manifest_payload(port)
    payload["adapter"] = {"identifier": identifier, "version": version, "digest": digest}
    payload["proof_references"] = []
    return slot_manifest_from_payload(payload)


def _snapshot_for_manifest(
    manifest: SlotManifest,
    *,
    model_fields: dict[str, Any],
    binding_config: Mapping[str, Any],
    capability_deltas: tuple[CapabilityDeltaRecord, ...] = (),
) -> SlotBindingSnapshot:
    return SlotBindingSnapshot(
        slot=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter_identifier,
        adapter_version=manifest.adapter_version,
        adapter_digest=manifest.adapter_digest,
        manifest_digest=manifest.manifest_digest,
        resolved_capabilities=manifest.supported_capabilities,
        capability_deltas=capability_deltas,
        model_requested_class=model_fields["requested_class"],
        model_requested_identity=model_fields["requested_identity"],
        model_served_identity=model_fields["served_identity"],
        model_identity_origin=model_fields["origin"],
        model_identity_provenance=model_fields["provenance"],
        binding_config=dict(binding_config),
    )


def _unavailable_model_fields(*, reason: str) -> dict[str, Any]:
    return {
        "requested_class": None,
        "requested_identity": None,
        "served_identity": None,
        "origin": None,
        "provenance": SnapshotProvenance(
            provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
            reason=reason,
        ),
    }


def _model_fields(
    *,
    graph_json: Any,
    model_backend_pins_json: Any,
    model_backend_lookup: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    requested_classes: set[str] = set()
    origins: set[str] = set()
    backend_ids: set[str] = set()
    resolved_models: set[str] = set()
    if isinstance(graph_json, Mapping):
        nodes = graph_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, Mapping):
                    continue
                raw_class = node.get("model_class")
                if isinstance(raw_class, str) and raw_class.strip():
                    requested_classes.add(raw_class.strip())
                raw_origin = node.get("_model_origin")
                if isinstance(raw_origin, str) and raw_origin.strip():
                    origins.add(raw_origin.strip())
                raw_resolved = node.get("_resolved_model")
                if isinstance(raw_resolved, str) and raw_resolved.strip():
                    resolved_models.add(raw_resolved.strip())
                raw_backend = node.get("model_backend_id")
                if isinstance(raw_backend, str) and raw_backend.strip():
                    backend_ids.add(raw_backend.strip())
    model_ids: set[str] = set()
    pins_by_backend: dict[str, dict[str, Any]] = {}
    if isinstance(model_backend_pins_json, list):
        for pin in model_backend_pins_json:
            if not isinstance(pin, Mapping):
                continue
            backend_id = pin.get("model_backend_id")
            if isinstance(backend_id, str) and backend_id.strip():
                backend_ids.add(backend_id.strip())
            model_id = pin.get("model_id")
            if isinstance(model_id, str) and model_id.strip():
                model_ids.add(model_id.strip())
            if isinstance(backend_id, str) and backend_id.strip():
                pin_entry = pins_by_backend.setdefault(backend_id.strip(), {})
                if isinstance(model_id, str) and model_id.strip():
                    pin_entry["model_id"] = model_id.strip()
    frozen_backends: list[dict[str, Any]] = []
    for backend_id in sorted(backend_ids):
        lookup = dict(model_backend_lookup.get(backend_id) or {})
        pin = pins_by_backend.get(backend_id, {})
        entry: dict[str, Any] = {
            "model_backend_id": backend_id,
            "fallback_backend_ids": list(lookup.get("fallback_backend_ids") or []),
        }
        model_id = lookup.get("model_id") or pin.get("model_id")
        if isinstance(model_id, str) and model_id.strip():
            entry["model_id"] = model_id.strip()
            model_ids.add(model_id.strip())
        if isinstance(lookup.get("provider"), str) and lookup["provider"].strip():
            entry["provider"] = lookup["provider"].strip()
        if isinstance(lookup.get("default_params"), Mapping):
            entry["default_params"] = dict(lookup["default_params"])
        frozen_backends.append(entry)
    model_ids.update(resolved_models)
    requested_class = _joined(sorted(requested_classes)) if requested_classes else None
    requested_identity = _joined(sorted(model_ids)) if model_ids else None
    if requested_identity is None:
        return (
            _unavailable_model_fields(reason=MODEL_IDENTITY_UNAVAILABLE_REASON),
            frozen_backends,
            backend_ids,
        )
    origin = _joined(sorted(origins)) if origins else ("model_backend_pin" if pins_by_backend else "graph_resolved_model")
    fields = {
        "requested_class": requested_class,
        "requested_identity": requested_identity,
        "served_identity": requested_identity,
        "origin": origin,
        "provenance": SnapshotProvenance(
            provenance_class=SnapshotProvenanceClass.DERIVED.value,
            method=MODEL_IDENTITY_PROVENANCE_METHOD,
        ),
    }
    return fields, frozen_backends, backend_ids


def build_slot_snapshots(
    *,
    graph_json: Any = None,
    model_backend_pins_json: Any = None,
    environment_profile: Any | None = None,
    model_backend_lookup: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[SlotBindingSnapshot, ...]:
    """Build every closed slot snapshot for a run's mint before any node executes."""
    frozen_profile = FrozenEnvironmentProfile.from_profile(environment_profile) if environment_profile is not None else None
    model_fields, frozen_backends, _backend_ids = _model_fields(
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
        model_backend_lookup=model_backend_lookup or {},
    )
    base_manifests = base_cell_slot_manifests()
    snapshots: list[SlotBindingSnapshot] = []
    for slot in BINDING_SNAPSHOT_SLOT_VALUES:
        if slot == Port.EXECUTION_ENVIRONMENT.value and frozen_profile is not None:
            provider_type = frozen_profile.provider_type.strip().lower() or "unknown"
            identifier = f"execution_environment/{provider_type}"
            digest = adapter_digest(identifier, EXECUTION_ENVIRONMENT_ADAPTER_VERSION)
            manifest = _manifest_with_adapter(
                Port.EXECUTION_ENVIRONMENT,
                identifier=identifier,
                version=EXECUTION_ENVIRONMENT_ADAPTER_VERSION,
                digest=digest,
            )
            snapshots.append(
                _snapshot_for_manifest(
                    manifest,
                    model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
                    binding_config={"environment_profile": frozen_profile.to_binding_config()},
                )
            )
            continue
        if slot == Port.MODEL_ENDPOINT.value and (model_fields["served_identity"] is not None or frozen_backends):
            providers = sorted({str(entry.get("provider")) for entry in frozen_backends if isinstance(entry.get("provider"), str) and entry.get("provider")})
            identifier = "model_endpoint" + (f"/{_joined(providers)}" if providers else "")
            digest = adapter_digest(identifier, MODEL_ENDPOINT_ADAPTER_VERSION)
            manifest = _manifest_with_adapter(
                Port.MODEL_ENDPOINT,
                identifier=identifier,
                version=MODEL_ENDPOINT_ADAPTER_VERSION,
                digest=digest,
            )
            snapshots.append(
                _snapshot_for_manifest(
                    manifest,
                    model_fields=model_fields,
                    binding_config={"model_backends": frozen_backends},
                )
            )
            continue
        manifest = base_manifests[slot]
        model_slot_fields = model_fields if slot == Port.MODEL_ENDPOINT.value else _unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON)
        binding_config = {"model_backends": frozen_backends, "environment_profile": None} if slot in {Port.MODEL_ENDPOINT.value, Port.EXECUTION_ENVIRONMENT.value} else {}
        if slot == Port.EXECUTION_ENVIRONMENT.value:
            binding_config = {"environment_profile": None}
        snapshots.append(
            _snapshot_for_manifest(
                manifest,
                model_fields=model_slot_fields,
                binding_config=binding_config,
            )
        )
    result = tuple(snapshots)
    validate_complete_slot_set(result)
    return result


def frozen_environment_profile(snapshot: SlotBindingSnapshot | None) -> FrozenEnvironmentProfile | None:
    """Reconstruct the frozen environment-profile dispatch view from a slot snapshot."""
    if snapshot is None or snapshot.slot != Port.EXECUTION_ENVIRONMENT.value:
        return None
    return FrozenEnvironmentProfile.from_binding_config(snapshot.binding_config.get("environment_profile"))


def frozen_model_backends(snapshot: SlotBindingSnapshot | None) -> dict[str, dict[str, Any]]:
    """Reconstruct the frozen model-backend identity map from the model slot snapshot."""
    if snapshot is None or snapshot.slot != Port.MODEL_ENDPOINT.value:
        return {}
    raw = snapshot.binding_config.get("model_backends")
    if not isinstance(raw, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        backend_id = entry.get("model_backend_id")
        if isinstance(backend_id, str) and backend_id.strip():
            result[backend_id.strip()] = dict(entry)
    return result


def _provider_hint(profile: Any, config: Any) -> str | None:
    raw = getattr(profile, "provider_hint", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(config, Mapping):
        hint = config.get("provider_hint")
        if isinstance(hint, str) and hint.strip():
            return hint.strip()
    return None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return uuid.UUID(value.strip())
        except ValueError:
            return None
    return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _joined(values: list[str]) -> str:
    return "|".join(values)


__all__ = [
    "EXECUTION_ENVIRONMENT_ADAPTER_VERSION",
    "MODEL_ENDPOINT_ADAPTER_VERSION",
    "MODEL_IDENTITY_PROVENANCE_METHOD",
    "FrozenEnvironmentProfile",
    "Port",
    "SlotManifest",
    "adapter_digest",
    "base_cell_slot_manifests",
    "build_slot_snapshots",
    "frozen_environment_profile",
    "frozen_model_backends",
    "reference_manifest_payload",
    "slot_manifest_from_payload",
]
