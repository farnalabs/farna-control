"""Mint-time builder for immutable run binding snapshots (SNAP-01).

Concrete execution-environment and model-endpoint bindings record capabilities
derived from the real bound provider/adapter implementation (a profile-less run
pins the default execution-environment provider adapter); slots with no bound
concrete adapter record an honest unbound state with no claimed capabilities
and a named delta for every contract capability.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.binding_decision import decide_binding
from farna.binding_slots import BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot.agent_components import AGENT_COMPONENTS_KEY, build_agent_components
from farna.binding_snapshot.schema import (
    MODEL_IDENTITY_PROVENANCE_FIELDS,
    BindingSnapshotValidationError,
    CapabilityDeltaRecord,
    SlotBindingSnapshot,
    SnapshotProvenance,
    SnapshotProvenanceClass,
    validate_complete_slot_set,
)
from farna.endpoint_profiles import (
    EndpointProfileConfigurationError,
    binding_for_profile,
    validate_endpoint_profile_configuration,
)
from farna.execution_environment_capabilities import (
    DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER,
    EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
    execution_environment_capabilities_for_provider_class,
    provider_identity_for_class,
    runtime_provider_class_for_type,
)
from farna.model_class_resolution import (
    MODEL_CLASS_SERVED_ORIGIN_VALUES,
    MODEL_REQUESTED_CLASS_METADATA_KEY,
    MODEL_SERVED_IDENTITY_METADATA_KEY,
    MODEL_SERVED_ORIGIN_METADATA_KEY,
)
from farna.model_endpoint_capabilities import (
    MODEL_ENDPOINT_REQUIRED_CAPABILITIES,
    model_endpoint_capabilities_for_providers,
)
from farna.policy_bundle_pin import PolicyBundlePin, control_plane_policy_bundle_pin
from farna.port_contracts import Port, port_contract, reference_manifest_payload
from farna.ports import BindingRefusedError, CapabilityProbeResult
from farna.ports.source_host import SOURCE_HOST_REQUIRED_CAPABILITIES
from farna.ports.tracker import TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import REFERENCE_LICENCE, ReferenceBindingError, named_binding_payload
from farna.util.uuid import coerce_uuid as _optional_uuid

MODEL_REQUESTED_CLASSES_PROVENANCE_METHOD = "run_snapshot.node_model_requested_class_resolution"
MODEL_REQUESTED_IDENTITIES_PROVENANCE_METHOD = "run_snapshot.graph_json_model_backend_pins_and_rows"
MODEL_IDENTITY_ORIGINS_PROVENANCE_METHOD = "run_snapshot.node_model_origin_pin_or_served_resolution"
MODEL_SERVED_IDENTITIES_PROVENANCE_METHOD = "run_snapshot.node_model_served_identity_resolution"
MODEL_IDENTITY_ORIGIN_GRAPH_RESOLVED = "graph_resolved_model"
MODEL_IDENTITY_ORIGIN_PIN = "model_backend_pin"
MODEL_IDENTITY_ORIGIN_EXTRA_MODEL_BACKEND = "extra_model_backend_id"
MODEL_SERVED_IDENTITY_UNAVAILABLE_REASON = "no model class was resolved to a served identity at mint"
MODEL_REQUESTED_CLASSES_UNAVAILABLE_REASON = "no graph node declares a model_class for this run"
MODEL_REQUESTED_IDENTITIES_UNAVAILABLE_REASON = "no model identity is pinned or requested for this run"
MODEL_IDENTITY_ORIGINS_UNAVAILABLE_REASON = "no model identity origin is recorded for this run"
NON_MODEL_SLOT_PROVENANCE_REASON = "slot is not the model endpoint binding"

_CAPABILITY_DELTA_REASON_NOT_DECLARED = "not_declared"
_CAPABILITY_DELTA_REASON_UNBOUND = "unbound"

_BOUND_SLOT_REQUIRED_CAPABILITIES: dict[Port, frozenset[str]] = {
    Port.TRACKER: TRACKER_REQUIRED_CAPABILITIES,
    Port.SOURCE_HOST: SOURCE_HOST_REQUIRED_CAPABILITIES,
}

EXECUTION_ENVIRONMENT_ADAPTER_VERSION = "1"
MODEL_ENDPOINT_ADAPTER_VERSION = "1"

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


def unbound_manifest_payload(port: Port) -> dict[str, Any]:
    """Closed manifest payload for a slot with no bound concrete adapter.

    Records the adapter identity as unbound with no declared capabilities and no
    conformance proof — it never claims the contract reference surface.
    """
    contract = port_contract(port)
    identifier = f"unbound:{port.value}"
    digest = _canonical_digest(f"{identifier}:{contract.contract_version}:no-adapter-bound")
    return {
        "port": port.value,
        "contract_version": contract.contract_version,
        "adapter": {
            "identifier": identifier,
            "version": "0",
            "digest": digest,
        },
        "required_capabilities": [],
        "optional_capabilities": [],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": sorted(contract.governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": REFERENCE_LICENCE, "bundled_components": []},
        "proof_references": [],
    }


def _adapter_content_digest(
    *,
    identifier: str,
    version: str,
    contract_version: str,
    required_capabilities: list[str],
    optional_capabilities: list[str],
) -> str:
    payload = {
        "identifier": identifier,
        "version": version,
        "contract_version": contract_version,
        "required_capabilities": required_capabilities,
        "optional_capabilities": optional_capabilities,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _canonical_digest(canonical)


def _manifest_with_adapter(
    port: Port,
    *,
    identifier: str,
    version: str,
    digest: str,
    supported_capabilities: tuple[str, ...],
    required_capabilities: frozenset[str],
) -> SlotManifest:
    payload = reference_manifest_payload(port)
    payload["adapter"] = {"identifier": identifier, "version": version, "digest": digest}
    supported = set(supported_capabilities)
    payload["required_capabilities"] = sorted(supported & set(required_capabilities))
    payload["optional_capabilities"] = sorted(supported - set(required_capabilities))
    payload["proof_references"] = []
    return slot_manifest_from_payload(payload)


def _concrete_manifest(
    port: Port,
    *,
    identifier: str,
    version: str,
    supported_capabilities: tuple[str, ...],
    required_capabilities: frozenset[str],
) -> SlotManifest:
    payload = reference_manifest_payload(port)
    supported = set(supported_capabilities)
    required_declared = sorted(supported & set(required_capabilities))
    optional_declared = sorted(supported - set(required_capabilities))
    digest = _adapter_content_digest(
        identifier=identifier,
        version=version,
        contract_version=str(payload["contract_version"]),
        required_capabilities=required_declared,
        optional_capabilities=optional_declared,
    )
    return _manifest_with_adapter(
        port,
        identifier=identifier,
        version=version,
        digest=digest,
        supported_capabilities=supported_capabilities,
        required_capabilities=required_capabilities,
    )


def _capability_deltas(
    port: Port,
    *,
    adapter_identifier: str,
    adapter_version: str,
    resolved_capabilities: tuple[str, ...],
    required_capabilities: frozenset[str],
    reference: str,
) -> tuple[CapabilityDeltaRecord, ...]:
    contract = port_contract(port)
    resolved = set(resolved_capabilities)
    deltas: list[CapabilityDeltaRecord] = []
    for capability in sorted(contract.capabilities - resolved):
        required = capability in required_capabilities
        effect = (
            f"Required capability '{capability}' is not provided by bound adapter '{adapter_identifier}'; the binding is degraded and fails closed where it is required."
            if required
            else f"Optional capability '{capability}' is not provided by bound adapter '{adapter_identifier}'; the run degrades without it."
        )
        deltas.append(
            CapabilityDeltaRecord(
                port=port.value,
                contract_version=contract.contract_version,
                adapter_identifier=adapter_identifier,
                adapter_version=adapter_version,
                capability=capability,
                required=required,
                reason=_CAPABILITY_DELTA_REASON_NOT_DECLARED,
                effect=effect,
                reference=reference,
            )
        )
    return tuple(deltas)


def _is_closed_capability_manifest(binding: Any) -> bool:
    binding_type = type(binding)
    return binding_type.__name__ == "CapabilityManifest" and binding_type.__module__ == "farna.core.capability_manifest.manifest"


def _validated_manifest_and_probe(port: Port, binding: Any) -> tuple[Any, CapabilityProbeResult]:
    """Validate a bound tracker/source-host adapter-shaped binding and its probe result."""
    manifest_method = getattr(binding, "manifest", None)
    probe_method = getattr(binding, "probe", None)
    if _is_closed_capability_manifest(binding) and not callable(manifest_method):
        manifest = binding
        probe = None
    elif callable(manifest_method) and callable(probe_method):
        manifest = manifest_method()
        probe = probe_method()
    else:
        raise ReferenceBindingError(f"Binding for port {port.value!r} must be a validated closed capability manifest adapter exposing manifest() and probe().")
    if not _is_closed_capability_manifest(manifest):
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} must be a validated closed capability manifest.")
    payload = manifest.model_dump(mode="json")
    if str(payload.get("port", "")) != port.value:
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} does not match the closed port contract.")
    if not isinstance(probe, CapabilityProbeResult):
        raise ReferenceBindingError(f"Binding for port {port.value!r} must expose a capability probe result.")
    return manifest, probe


def _bound_slot_manifest_and_deltas(
    port: Port,
    binding: Any,
) -> tuple[SlotManifest, tuple[str, ...], tuple[CapabilityDeltaRecord, ...]]:
    """Resolve a bound tracker/source-host adapter through the core controller's single decision path."""
    manifest, probe = _validated_manifest_and_probe(port, binding)
    required = _BOUND_SLOT_REQUIRED_CAPABILITIES[port]
    optional = port_contract(port).capabilities - required
    decision = decide_binding(
        manifest,
        probe,
        required_capabilities=required,
        optional_capabilities=optional,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=str(manifest.adapter.identifier))
    manifest_facts = slot_manifest_from_payload(manifest.model_dump(mode="json"))
    reference = f"binding_snapshot.{port.value}:{manifest.adapter.identifier}"
    deltas = tuple(
        CapabilityDeltaRecord(
            port=port.value,
            contract_version=manifest.contract_version,
            adapter_identifier=manifest.adapter.identifier,
            adapter_version=manifest.adapter.version,
            capability=delta.capability,
            required=delta.required,
            reason=delta.reason,
            effect=delta.effect,
            reference=reference,
        )
        for delta in decision.capability_deltas
    )
    return manifest_facts, tuple(sorted(decision.available_capabilities)), deltas


def _unbound_slot_manifest_and_deltas(port: Port) -> tuple[SlotManifest, tuple[CapabilityDeltaRecord, ...]]:
    manifest = slot_manifest_from_payload(unbound_manifest_payload(port))
    contract = port_contract(port)
    deltas = tuple(
        CapabilityDeltaRecord(
            port=port.value,
            contract_version=contract.contract_version,
            adapter_identifier=manifest.adapter_identifier,
            adapter_version=manifest.adapter_version,
            capability=capability,
            required=False,
            reason=_CAPABILITY_DELTA_REASON_UNBOUND,
            effect=(f"No concrete adapter is bound for slot '{port.value}'; capability '{capability}' is unavailable for this run."),
            reference=f"binding_snapshot.unbound:{port.value}",
        )
        for capability in sorted(contract.capabilities)
    )
    return manifest, deltas


def _snapshot_for_manifest(
    manifest: SlotManifest,
    *,
    model_fields: dict[str, Any],
    binding_config: Mapping[str, Any],
    capability_deltas: tuple[CapabilityDeltaRecord, ...] = (),
    resolved_capabilities: tuple[str, ...] | None = None,
) -> SlotBindingSnapshot:
    resolved = manifest.supported_capabilities if resolved_capabilities is None else resolved_capabilities
    return SlotBindingSnapshot(
        slot=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter_identifier,
        adapter_version=manifest.adapter_version,
        adapter_digest=manifest.adapter_digest,
        manifest_digest=manifest.manifest_digest,
        resolved_capabilities=resolved,
        capability_deltas=capability_deltas,
        model_requested_classes=model_fields["requested_classes"],
        model_requested_identities=model_fields["requested_identities"],
        model_served_identities=model_fields["served_identities"],
        model_identity_origins=model_fields["origins"],
        model_identity_provenance=model_fields["provenance"],
        binding_config=dict(binding_config),
    )


def _policy_bundle_slot_snapshot(slot: str, pin: PolicyBundlePin) -> SlotBindingSnapshot:
    """Pin the control-plane policy bundle into the decision or enforcement slot."""
    port = Port(slot)
    contract = port_contract(port)
    manifest = _manifest_with_adapter(
        port,
        identifier=pin.bundle_id,
        version=pin.version,
        digest=pin.adapter_digest,
        supported_capabilities=tuple(sorted(contract.capabilities)),
        required_capabilities=frozenset(contract.capabilities),
    )
    return _snapshot_for_manifest(
        manifest,
        model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
        binding_config={
            "policy_bundle": pin.to_dict(),
            "read_only": pin.read_only,
            "artefact": pin.artefact,
        },
    )


def _unavailable_model_fields(*, reason: str) -> dict[str, Any]:
    return {
        "requested_classes": (),
        "requested_identities": (),
        "served_identities": (),
        "origins": (),
        "provenance": {
            field_name: SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
                reason=reason,
            )
            for field_name in MODEL_IDENTITY_PROVENANCE_FIELDS
        },
    }


def _model_fields(  # NOSONAR S3776 - one snapshot field-assembly pass over the frozen graph/model config
    *,
    graph_json: Any,
    model_backend_pins_json: Any,
    model_backend_lookup: Mapping[str, Mapping[str, Any]],
    extra_model_backend_ids: tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    requested_classes: set[str] = set()
    origins: set[str] = set()
    served_identities: set[str] = set()
    legacy_resolved_models: set[str] = set()
    backend_ids: set[str] = set()
    extra_backend_ids: set[str] = set()
    identity_backends: set[str] = set()
    identity_origin_labels: set[str] = set()
    if isinstance(graph_json, Mapping):
        nodes = graph_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, Mapping):
                    continue
                raw_class = node.get("model_class")
                raw_baked_class = node.get(MODEL_REQUESTED_CLASS_METADATA_KEY)
                if isinstance(raw_class, str) and raw_class.strip():
                    class_name: str | None = raw_class.strip()
                elif isinstance(raw_baked_class, str) and raw_baked_class.strip():
                    class_name = raw_baked_class.strip()
                else:
                    class_name = None
                if class_name is not None:
                    requested_classes.add(class_name)
                raw_origin = node.get("_model_origin")
                if isinstance(raw_origin, str) and raw_origin.strip():
                    origins.add(raw_origin.strip())
                raw_served_identity = node.get(MODEL_SERVED_IDENTITY_METADATA_KEY)
                if isinstance(raw_served_identity, str) and raw_served_identity.strip():
                    served_identity = raw_served_identity.strip()
                    raw_served_origin = node.get(MODEL_SERVED_ORIGIN_METADATA_KEY)
                    served_origin = raw_served_origin.strip() if isinstance(raw_served_origin, str) else ""
                    if served_origin not in MODEL_CLASS_SERVED_ORIGIN_VALUES:
                        raw_node_id = node.get("id")
                        node_label = raw_node_id.strip() if isinstance(raw_node_id, str) and raw_node_id.strip() else "<unknown>"
                        raise BindingSnapshotValidationError(f"Node '{node_label}' recorded served model identity '{served_identity}' without a valid served origin (expected one of: {', '.join(MODEL_CLASS_SERVED_ORIGIN_VALUES)}).")
                    served_identities.add(served_identity)
                    origins.add(served_origin)
                else:
                    # Pre-SNAP-03 legacy nodes were minted with only
                    # `_resolved_model` (plus `_model_origin`). Preserve that
                    # resolved identity as the requested identity and keep its
                    # legacy graph-resolution origin rather than silently
                    # dropping it; served identity stays unavailable because
                    # no served-origin metadata was recorded for it.
                    raw_resolved = node.get("_resolved_model")
                    if isinstance(raw_resolved, str) and raw_resolved.strip():
                        legacy_resolved_models.add(raw_resolved.strip())
                        if not (isinstance(raw_origin, str) and raw_origin.strip()):
                            identity_origin_labels.add(MODEL_IDENTITY_ORIGIN_GRAPH_RESOLVED)
                raw_backend = node.get("model_backend_id")
                if isinstance(raw_backend, str) and raw_backend.strip():
                    backend_ids.add(raw_backend.strip())
    for raw_backend in extra_model_backend_ids:
        if isinstance(raw_backend, str) and raw_backend.strip():
            backend_ids.add(raw_backend.strip())
            extra_backend_ids.add(raw_backend.strip())
    requested_backend_ids = set(backend_ids)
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
                identity_origin_labels.add(MODEL_IDENTITY_ORIGIN_PIN)
            if isinstance(backend_id, str) and backend_id.strip():
                pin_entry = pins_by_backend.setdefault(backend_id.strip(), {})
                if isinstance(model_id, str) and model_id.strip():
                    pin_entry["model_id"] = model_id.strip()
    frozen_by_id: dict[str, dict[str, Any]] = {}
    pending_backend_ids = sorted(backend_ids)
    while pending_backend_ids:
        backend_id = pending_backend_ids.pop(0)
        if backend_id in frozen_by_id:
            continue
        lookup = dict(model_backend_lookup.get(backend_id) or {})
        pin = pins_by_backend.get(backend_id, {})
        resolved_model_id = lookup.get("model_id")
        resolved_provider = lookup.get("provider")
        if not (isinstance(resolved_model_id, str) and resolved_model_id.strip() and isinstance(resolved_provider, str) and resolved_provider.strip()):
            pin_model_id = pin.get("model_id")
            if backend_id in requested_backend_ids and isinstance(pin_model_id, str) and pin_model_id.strip():
                model_ids.add(pin_model_id.strip())
            continue
        fallback_ids = [str(value) for value in (lookup.get("fallback_backend_ids") or []) if str(value).strip()]
        entry: dict[str, Any] = {
            "model_backend_id": backend_id,
            "fallback_backend_ids": fallback_ids,
            "model_id": resolved_model_id.strip(),
            "provider": resolved_provider.strip(),
        }
        if backend_id in requested_backend_ids:
            model_ids.add(resolved_model_id.strip())
            identity_backends.add(backend_id)
        if isinstance(lookup.get("name"), str) and lookup["name"].strip():
            entry["name"] = lookup["name"].strip()
        if isinstance(lookup.get("default_params"), Mapping):
            entry["default_params"] = dict(lookup["default_params"])
        frozen_by_id[backend_id] = entry
        for fallback_id in fallback_ids:
            if fallback_id not in frozen_by_id and fallback_id not in pending_backend_ids:
                pending_backend_ids.append(fallback_id)
    frozen_backends = [frozen_by_id[backend_id] for backend_id in sorted(frozen_by_id)]
    model_ids.update(legacy_resolved_models)
    requested_classes_tuple = tuple(sorted(requested_classes))
    requested_identities_tuple = tuple(sorted(model_ids))
    served_identities_tuple = tuple(sorted(served_identities))
    if identity_backends - extra_backend_ids:
        identity_origin_labels.add(MODEL_IDENTITY_ORIGIN_GRAPH_RESOLVED)
    if identity_backends & extra_backend_ids:
        identity_origin_labels.add(MODEL_IDENTITY_ORIGIN_EXTRA_MODEL_BACKEND)
    if pins_by_backend:
        identity_origin_labels.add(MODEL_IDENTITY_ORIGIN_PIN)
    origins.update(identity_origin_labels)
    origins_tuple = tuple(sorted(origins))
    provenance: dict[str, SnapshotProvenance] = {
        "model_requested_classes": (
            SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.DERIVED.value,
                method=MODEL_REQUESTED_CLASSES_PROVENANCE_METHOD,
            )
            if requested_classes_tuple
            else SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
                reason=MODEL_REQUESTED_CLASSES_UNAVAILABLE_REASON,
            )
        ),
        "model_requested_identities": (
            SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.DERIVED.value,
                method=MODEL_REQUESTED_IDENTITIES_PROVENANCE_METHOD,
            )
            if requested_identities_tuple
            else SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
                reason=MODEL_REQUESTED_IDENTITIES_UNAVAILABLE_REASON,
            )
        ),
        "model_served_identities": (
            SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.DERIVED.value,
                method=MODEL_SERVED_IDENTITIES_PROVENANCE_METHOD,
            )
            if served_identities_tuple
            else SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
                reason=MODEL_SERVED_IDENTITY_UNAVAILABLE_REASON,
            )
        ),
        "model_identity_origins": (
            SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.DERIVED.value,
                method=MODEL_IDENTITY_ORIGINS_PROVENANCE_METHOD,
            )
            if origins_tuple
            else SnapshotProvenance(
                provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value,
                reason=MODEL_IDENTITY_ORIGINS_UNAVAILABLE_REASON,
            )
        ),
    }
    fields = {
        "requested_classes": requested_classes_tuple,
        "requested_identities": requested_identities_tuple,
        "served_identities": served_identities_tuple,
        "origins": origins_tuple,
        "provenance": provenance,
    }
    return fields, frozen_backends, backend_ids


def freeze_egress_mediation(provider_type: FrozenEnvironmentProfile | None) -> dict[str, Any]:
    resolved_provider = getattr(provider_type, "provider_type", provider_type) if provider_type is not None else None
    return {
        "provider_type": resolved_provider,
        "mode": os.environ.get("FARNA_CONTROL_EGRESS_MEDIATION", "").strip().lower() or None,
        "network": os.environ.get("FARNA_CONTROL_EGRESS_MEDIATED_NETWORK", "").strip() or None,
    }


def _model_endpoint_slot_snapshot(
    *,
    model_fields: dict[str, Any],
    frozen_backends: list[dict[str, Any]],
    pinned_endpoint_profile: Mapping[str, Any] | None,
) -> SlotBindingSnapshot:
    """Build the model-endpoint slot from the pinned endpoint profile or model backends."""
    if pinned_endpoint_profile is not None:
        profile_binding = binding_for_profile(str(pinned_endpoint_profile["profile"]))
        profile_manifest = slot_manifest_from_payload(named_binding_payload(Port.MODEL_ENDPOINT, profile_binding))
        deltas = _capability_deltas(
            Port.MODEL_ENDPOINT,
            adapter_identifier=profile_manifest.adapter_identifier,
            adapter_version=profile_manifest.adapter_version,
            resolved_capabilities=profile_manifest.supported_capabilities,
            required_capabilities=MODEL_ENDPOINT_REQUIRED_CAPABILITIES,
            reference="binding_snapshot.model_endpoint",
        )
        return _snapshot_for_manifest(
            profile_manifest,
            model_fields=model_fields,
            binding_config={"model_backends": frozen_backends, "endpoint_profile": dict(pinned_endpoint_profile)},
            capability_deltas=deltas,
        )
    if frozen_backends:
        providers = sorted({str(entry.get("provider")).strip().lower() for entry in frozen_backends if isinstance(entry.get("provider"), str) and str(entry.get("provider")).strip()})
        identifier = f"model_endpoint/{_joined(providers)}"
        resolved_capabilities = model_endpoint_capabilities_for_providers(providers)
        manifest = _concrete_manifest(
            Port.MODEL_ENDPOINT,
            identifier=identifier,
            version=MODEL_ENDPOINT_ADAPTER_VERSION,
            supported_capabilities=resolved_capabilities,
            required_capabilities=MODEL_ENDPOINT_REQUIRED_CAPABILITIES,
        )
        deltas = _capability_deltas(
            Port.MODEL_ENDPOINT,
            adapter_identifier=identifier,
            adapter_version=MODEL_ENDPOINT_ADAPTER_VERSION,
            resolved_capabilities=manifest.supported_capabilities,
            required_capabilities=MODEL_ENDPOINT_REQUIRED_CAPABILITIES,
            reference="binding_snapshot.model_endpoint",
        )
        return _snapshot_for_manifest(
            manifest,
            model_fields=model_fields,
            binding_config={"model_backends": frozen_backends, "endpoint_profile": None},
            capability_deltas=deltas,
        )
    manifest, deltas = _unbound_slot_manifest_and_deltas(Port.MODEL_ENDPOINT)
    return _snapshot_for_manifest(
        manifest,
        model_fields=model_fields,
        binding_config={"model_backends": frozen_backends, "environment_profile": None, "endpoint_profile": None},
        capability_deltas=deltas,
    )


def build_slot_snapshots(  # NOSONAR S3776 - one closed-port snapshot assembly step; every slot arm is the documented slot contract
    *,
    graph_json: Any = None,
    model_backend_pins_json: Any = None,
    environment_profile: Any | None = None,
    model_backend_lookup: Mapping[str, Mapping[str, Any]] | None = None,
    extra_model_backend_ids: tuple[str, ...] = (),
    conformance_agents: tuple[Mapping[str, Any], ...] = (),
    conformance_connectors: tuple[Mapping[str, Any], ...] = (),
    runner_binding_backends: tuple[Mapping[str, Any], ...] = (),
    tracker_binding: Any = None,
    source_host_binding: Any = None,
    policy_bundle_pin: PolicyBundlePin | None = None,
    compiled_rules_digest: str | None = None,
    agent_versions: Mapping[uuid.UUID, Any] | None = None,
    endpoint_profile: Any | None = None,
) -> tuple[SlotBindingSnapshot, ...]:
    """Build every closed slot snapshot for a run's mint before any node executes.

    The policy decision and policy enforcement slots pin the read-only baked
    control-plane policy bundle identity, version and digest. The tracker and
    source-host slots record the named Beta adapters only when a bound adapter is
    supplied; with no bound adapter they record the same honest unbound state as
    every other unbound slot, never claiming the reference capability surface.
    """
    frozen_profile = FrozenEnvironmentProfile.from_profile(environment_profile) if environment_profile is not None else None
    frozen_egress_mediation = freeze_egress_mediation(frozen_profile)
    resolved_policy_pin = policy_bundle_pin if policy_bundle_pin is not None else control_plane_policy_bundle_pin()
    model_fields, frozen_backends, _backend_ids = _model_fields(
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
        model_backend_lookup=model_backend_lookup or {},
        extra_model_backend_ids=extra_model_backend_ids,
    )
    pinned_endpoint_profile = _resolve_pinned_endpoint_profile(endpoint_profile)
    frozen_agents = [dict(entry) for entry in conformance_agents]
    frozen_connectors = [dict(entry) for entry in conformance_connectors]
    frozen_binding_backends = [dict(entry) for entry in runner_binding_backends]
    snapshots: list[SlotBindingSnapshot] = []
    for slot in BINDING_SNAPSHOT_SLOT_VALUES:
        execution_binding_config: dict[str, Any] = {
            "environment_profile": frozen_profile.to_binding_config() if frozen_profile is not None else None,
            "egress_mediation": frozen_egress_mediation,
            "conformance_agents": frozen_agents,
            "conformance_connectors": frozen_connectors,
            "runner_binding_backends": frozen_binding_backends,
        }
        if slot in {Port.POLICY_DECISION.value, Port.POLICY_ENFORCEMENT.value}:
            snapshots.append(_policy_bundle_slot_snapshot(slot, resolved_policy_pin))
            continue
        if slot == Port.EXECUTION_ENVIRONMENT.value:
            provider_type = frozen_profile.provider_type.strip().lower() if frozen_profile is not None else DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER
            provider_type = provider_type or "unknown"
            provider_cls = runtime_provider_class_for_type(provider_type)
            if provider_cls is not None:
                identifier = provider_identity_for_class(provider_cls, fallback=provider_type)
                resolved_capabilities = execution_environment_capabilities_for_provider_class(provider_cls)
                manifest = _concrete_manifest(
                    Port.EXECUTION_ENVIRONMENT,
                    identifier=identifier,
                    version=EXECUTION_ENVIRONMENT_ADAPTER_VERSION,
                    supported_capabilities=resolved_capabilities,
                    required_capabilities=EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
                )
                reference_profile = frozen_profile.id if frozen_profile is not None and frozen_profile.id else provider_type
                deltas = _capability_deltas(
                    Port.EXECUTION_ENVIRONMENT,
                    adapter_identifier=identifier,
                    adapter_version=EXECUTION_ENVIRONMENT_ADAPTER_VERSION,
                    resolved_capabilities=manifest.supported_capabilities,
                    required_capabilities=EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
                    reference=f"binding_snapshot.execution_environment:{reference_profile}",
                )
                snapshots.append(
                    _snapshot_for_manifest(
                        manifest,
                        model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
                        binding_config=execution_binding_config,
                        capability_deltas=deltas,
                    )
                )
                continue
        if slot == Port.MODEL_ENDPOINT.value:
            snapshots.append(
                _model_endpoint_slot_snapshot(
                    model_fields=model_fields,
                    frozen_backends=frozen_backends,
                    pinned_endpoint_profile=pinned_endpoint_profile,
                )
            )
            continue
        if slot in {Port.TRACKER.value, Port.SOURCE_HOST.value}:
            port = Port(slot)
            bound_adapter = tracker_binding if port is Port.TRACKER else source_host_binding
            if bound_adapter is None:
                manifest, deltas = _unbound_slot_manifest_and_deltas(port)
                snapshots.append(
                    _snapshot_for_manifest(
                        manifest,
                        model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
                        binding_config={},
                        capability_deltas=deltas,
                    )
                )
            else:
                manifest, resolved, deltas = _bound_slot_manifest_and_deltas(port, bound_adapter)
                snapshots.append(
                    _snapshot_for_manifest(
                        manifest,
                        resolved_capabilities=resolved,
                        model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
                        binding_config={"binding": manifest.adapter_identifier},
                        capability_deltas=deltas,
                    )
                )
            continue
        manifest, deltas = _unbound_slot_manifest_and_deltas(Port(slot))
        binding_config: dict[str, Any] = {}
        if slot == Port.AGENT_RUNTIME.value:
            binding_config = {AGENT_COMPONENTS_KEY: build_agent_components(graph_json, agent_versions or {})}
        elif slot == Port.EXECUTION_ENVIRONMENT.value:
            binding_config = execution_binding_config
        elif slot == Port.RULES_PROJECTION.value:
            binding_config = {"compiled_artefact_digest": compiled_rules_digest}
        snapshots.append(
            _snapshot_for_manifest(
                manifest,
                model_fields=_unavailable_model_fields(reason=NON_MODEL_SLOT_PROVENANCE_REASON),
                binding_config=binding_config,
                capability_deltas=deltas,
            )
        )
    result = tuple(snapshots)
    validate_complete_slot_set(result)
    return result


def _resolve_pinned_endpoint_profile(endpoint_profile: Any | None) -> dict[str, Any] | None:
    """Validate and normalise an explicit endpoint-profile selection at mint time."""
    if endpoint_profile is None:
        return None
    if hasattr(endpoint_profile, "profile_config"):
        raw: Any = endpoint_profile.profile_config
    else:
        raw = endpoint_profile
    if not isinstance(raw, Mapping):
        raise EndpointProfileConfigurationError("endpoint_profile.invalid_configuration", "endpoint profile configuration must be a mapping")
    profile = raw.get("profile")
    if not isinstance(profile, str):
        raise EndpointProfileConfigurationError("endpoint_profile.unknown_profile", "endpoint profile configuration must declare a profile")
    return validate_endpoint_profile_configuration(profile, raw)


def frozen_endpoint_profile(snapshot: SlotBindingSnapshot | None) -> dict[str, Any] | None:
    """Reconstruct the frozen endpoint-profile configuration from the model slot snapshot."""
    if snapshot is None or snapshot.slot != Port.MODEL_ENDPOINT.value:
        return None
    raw = snapshot.binding_config.get("endpoint_profile")
    if not isinstance(raw, Mapping):
        return None
    return dict(raw)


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


def frozen_conformance_agent_entries(snapshot: SlotBindingSnapshot | None) -> dict[str, dict[str, Any]]:
    """Return frozen conformance agent entries keyed by agent id."""
    if snapshot is None or snapshot.slot != Port.EXECUTION_ENVIRONMENT.value:
        return {}
    raw = snapshot.binding_config.get("conformance_agents")
    if not isinstance(raw, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        agent_id = entry.get("agent_id")
        if agent_id is not None:
            result[str(agent_id)] = dict(entry)
    return result


def frozen_runner_binding_backends(snapshot: SlotBindingSnapshot | None) -> dict[str, dict[str, Any]]:
    """Return frozen runner-binding model-backend metadata keyed by backend id."""
    if snapshot is None or snapshot.slot != Port.EXECUTION_ENVIRONMENT.value:
        return {}
    raw = snapshot.binding_config.get("runner_binding_backends")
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
    "MODEL_IDENTITY_ORIGINS_PROVENANCE_METHOD",
    "MODEL_REQUESTED_CLASSES_PROVENANCE_METHOD",
    "MODEL_REQUESTED_IDENTITIES_PROVENANCE_METHOD",
    "MODEL_SERVED_IDENTITIES_PROVENANCE_METHOD",
    "FrozenEnvironmentProfile",
    "Port",
    "SlotManifest",
    "adapter_digest",
    "base_cell_slot_manifests",
    "build_slot_snapshots",
    "freeze_egress_mediation",
    "frozen_conformance_agent_entries",
    "frozen_endpoint_profile",
    "frozen_environment_profile",
    "frozen_model_backends",
    "frozen_runner_binding_backends",
    "reference_manifest_payload",
    "slot_manifest_from_payload",
    "unbound_manifest_payload",
]
