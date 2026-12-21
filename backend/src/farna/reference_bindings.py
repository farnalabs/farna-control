"""Named Beta reference bindings for the tracker and source-host ports.

Neutral leaf shared by the concrete adapters, the run-binding snapshot builder
and the version-manifest consistency checks. It declares the one named tracker
binding and one named source-host binding the Beta proof path uses, plus the
closed capability-manifest payload builder both the adapters and the snapshot
mint consume.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from farna.port_contracts import CURRENT_CONTRACT_VERSION, CURRENT_MAJOR, Port, port_contract
from farna.ports.source_host import (
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.ports.tracker import TRACKER_REQUIRED_CAPABILITIES

BETA_TRACKER_BINDING: Final[str] = "linear"
BETA_SOURCE_HOST_BINDING: Final[str] = "github"
REFERENCE_ADAPTER_VERSION: Final[str] = "1"
_REFERENCE_LICENCE: Final[str] = "BUSL-1.1"
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$")
_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)\.(\d+)$")

REFERENCE_BINDING_PORTS: Final[tuple[Port, ...]] = (Port.TRACKER, Port.SOURCE_HOST)


class ReferenceBindingError(ValueError):
    """A reference binding was requested for a port without a named Beta binding."""


def reference_adapter_identifier(port: Port) -> str:
    """Return the named Beta adapter identifier for *port*."""
    if port is Port.TRACKER:
        return BETA_TRACKER_BINDING
    if port is Port.SOURCE_HOST:
        return BETA_SOURCE_HOST_BINDING
    raise ReferenceBindingError(f"Port {port.value!r} has no named Beta reference binding.")


def reference_capability_declarations(port: Port) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the ``(required, optional)`` capabilities the named binding declares."""
    if port is Port.TRACKER:
        return tuple(sorted(TRACKER_REQUIRED_CAPABILITIES)), ()
    if port is Port.SOURCE_HOST:
        return (
            tuple(sorted(SOURCE_HOST_REQUIRED_CAPABILITIES)),
            tuple(sorted(SOURCE_HOST_OPTIONAL_CAPABILITIES)),
        )
    raise ReferenceBindingError(f"Port {port.value!r} has no named Beta reference binding.")


def binding_adapter_digest(
    *,
    port: Port,
    adapter_identifier: str,
    adapter_version: str,
    contract_version: str,
    required_capabilities: Iterable[str],
    optional_capabilities: Iterable[str],
) -> str:
    """Return the deterministic content digest for one binding identity."""
    payload = {
        "port": port.value,
        "identifier": adapter_identifier,
        "version": adapter_version,
        "contract_version": contract_version,
        "required_capabilities": sorted(required_capabilities),
        "optional_capabilities": sorted(optional_capabilities),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def binding_manifest_payload(
    port: Port,
    *,
    adapter_identifier: str,
    adapter_version: str,
    adapter_digest: str,
    required_capabilities: Iterable[str],
    optional_capabilities: Iterable[str],
    contract_version: str = CURRENT_CONTRACT_VERSION,
    degraded_modes: Sequence[Mapping[str, Any]] = (),
    credential_name: str = "token",
) -> dict[str, Any]:
    """Build a closed capability-manifest payload for a tracker/source-host binding."""
    contract = port_contract(port)
    return {
        "port": port.value,
        "contract_version": contract_version,
        "adapter": {
            "identifier": adapter_identifier,
            "version": adapter_version,
            "digest": adapter_digest,
        },
        "required_capabilities": sorted(required_capabilities),
        "optional_capabilities": sorted(optional_capabilities),
        "degraded_modes": [dict(mode) for mode in degraded_modes],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [
            {"name": credential_name, "target": "authorization", "injection": "host_side_broker"},
        ],
        "observability_events": sorted(contract.governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": _REFERENCE_LICENCE, "bundled_components": []},
        "proof_references": [],
    }


def _require_non_empty_text(value: Any, *, message: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReferenceBindingError(message)
    return value.strip()


def _validated_capabilities(port: Port, raw: Any, *, field: str) -> tuple[str, ...]:
    contract = port_contract(port)
    if not isinstance(raw, (list, tuple)):
        raise ReferenceBindingError(f"Binding manifest field {field!r} for port {port.value!r} must be a list of capability names.")
    seen: set[str] = set()
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in contract.capabilities:
            raise ReferenceBindingError(f"Unknown capability {item!r} in {field!r} for port {port.value!r}.")
        if item in seen:
            raise ReferenceBindingError(f"Duplicate capability {item!r} in {field!r} for port {port.value!r}.")
        seen.add(item)
        values.append(item)
    return tuple(values)


def _validated_degraded_modes(port: Port, raw: Any, supported: frozenset[str]) -> tuple[Any, ...]:
    contract = port_contract(port)
    if not isinstance(raw, (list, tuple)):
        raise ReferenceBindingError(f"Binding manifest degraded_modes for port {port.value!r} must be a list.")
    names: set[str] = set()
    modes: list[Any] = []
    for mode in raw:
        if not isinstance(mode, Mapping):
            raise ReferenceBindingError(f"Binding manifest degraded mode for port {port.value!r} must be a mapping.")
        name = _require_non_empty_text(mode.get("name"), message="Binding manifest degraded mode must record a name.")
        capability = _require_non_empty_text(mode.get("capability"), message="Binding manifest degraded mode must record a capability.")
        if name in names:
            raise ReferenceBindingError(f"Duplicate degraded mode {name!r} for port {port.value!r}.")
        if capability not in contract.capabilities:
            raise ReferenceBindingError(f"Unknown degraded-mode capability {capability!r} for port {port.value!r}.")
        if capability in supported:
            raise ReferenceBindingError(f"Degraded mode {name!r} capability {capability!r} is declared as supported on port {port.value!r}.")
        _require_non_empty_text(mode.get("reason"), message=f"Degraded mode {name!r} on port {port.value!r} must record a reason.")
        _require_non_empty_text(mode.get("effect"), message=f"Degraded mode {name!r} on port {port.value!r} must record an effect.")
        names.add(name)
        modes.append(dict(mode))
    return tuple(modes)


def _validated_events(port: Port, raw: Any, *, field: str, canonical_only: bool) -> tuple[str, ...]:
    contract = port_contract(port)
    if not isinstance(raw, (list, tuple)):
        raise ReferenceBindingError(f"Binding manifest {field} for port {port.value!r} must be a list.")
    seen: set[str] = set()
    events: list[str] = []
    for event in raw:
        event_name = _require_non_empty_text(event, message=f"Binding manifest {field} for port {port.value!r} must contain non-empty strings.")
        if event_name in seen:
            raise ReferenceBindingError(f"Duplicate event {event_name!r} in {field} for port {port.value!r}.")
        if canonical_only and event_name not in contract.governance_events:
            raise ReferenceBindingError(f"Unknown governance event {event_name!r} for port {port.value!r}.")
        if not canonical_only and event_name in contract.governance_events:
            raise ReferenceBindingError(f"Adapter-private event {event_name!r} collides with the governance envelope for port {port.value!r}.")
        seen.add(event_name)
        events.append(event_name)
    return tuple(events)


def validate_binding_manifest_payload(port: Port, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a closed tracker/source-host binding manifest payload before minting it."""
    if not isinstance(payload, Mapping):
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} must be a mapping.")
    raw_port = str(payload.get("port", ""))
    if raw_port != port.value:
        raise ReferenceBindingError(f"Binding manifest port {raw_port!r} does not match expected port {port.value!r}.")
    contract_version = str(payload.get("contract_version", ""))
    match = _VERSION_RE.fullmatch(contract_version)
    if match is None:
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} has unknown contract version {contract_version!r}.")
    if int(match.group(1)) != CURRENT_MAJOR:
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} has incompatible contract version {contract_version!r}.")
    adapter = payload.get("adapter")
    if not isinstance(adapter, Mapping):
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} must record an adapter identity mapping.")
    identifier = _require_non_empty_text(adapter.get("identifier"), message=f"Binding manifest for port {port.value!r} must record an adapter identifier.")
    _require_non_empty_text(adapter.get("version"), message=f"Binding manifest for port {port.value!r} must record an adapter version.")
    digest = adapter.get("digest")
    if not isinstance(digest, str) or _DIGEST_RE.fullmatch(digest) is None:
        raise ReferenceBindingError(f"Binding manifest adapter {identifier!r} for port {port.value!r} must record a sha256 digest.")
    required = _validated_capabilities(port, payload.get("required_capabilities", ()), field="required_capabilities")
    optional = _validated_capabilities(port, payload.get("optional_capabilities", ()), field="optional_capabilities")
    overlap = sorted(set(required) & set(optional))
    if overlap:
        raise ReferenceBindingError(f"Capability {overlap[0]!r} is declared both required and optional for port {port.value!r}.")
    supported = frozenset(required) | frozenset(optional)
    _validated_degraded_modes(port, payload.get("degraded_modes", ()), supported)
    _validated_events(port, payload.get("observability_events", ()), field="observability_events", canonical_only=True)
    _validated_events(port, payload.get("adapter_private_events", ()), field="adapter_private_events", canonical_only=False)
    config_schema = payload.get("configuration_schema")
    if not isinstance(config_schema, Mapping) or config_schema.get("type") != "object":
        raise ReferenceBindingError(f"Binding manifest for port {port.value!r} must carry an object configuration schema.")
    return dict(payload)


def reference_adapter_digest(port: Port) -> str:
    """Return the deterministic digest for the named Beta binding of *port*."""
    identifier = reference_adapter_identifier(port)
    required, optional = reference_capability_declarations(port)
    return binding_adapter_digest(
        port=port,
        adapter_identifier=identifier,
        adapter_version=REFERENCE_ADAPTER_VERSION,
        contract_version=CURRENT_CONTRACT_VERSION,
        required_capabilities=required,
        optional_capabilities=optional,
    )


def reference_degraded_modes(port: Port) -> tuple[dict[str, Any], ...]:
    """Return the declared degraded modes for the named Beta binding of *port*."""
    if port is not Port.TRACKER:
        return ()
    return (
        {
            "name": "work_item_listing_unavailable",
            "capability": "work_item.list",
            "reason": "The Linear tracker binding is bound by issue reference and does not list work items.",
            "effect": "Ticket read, link and write remain available; work-item listing is reported as an optional capability delta.",
        },
    )


def reference_binding_payload(port: Port) -> dict[str, Any]:
    """Build the closed capability-manifest payload for the named Beta binding."""
    identifier = reference_adapter_identifier(port)
    required, optional = reference_capability_declarations(port)
    return binding_manifest_payload(
        port,
        adapter_identifier=identifier,
        adapter_version=REFERENCE_ADAPTER_VERSION,
        adapter_digest=reference_adapter_digest(port),
        required_capabilities=required,
        optional_capabilities=optional,
        degraded_modes=reference_degraded_modes(port),
    )


__all__ = [
    "BETA_SOURCE_HOST_BINDING",
    "BETA_TRACKER_BINDING",
    "REFERENCE_ADAPTER_VERSION",
    "REFERENCE_BINDING_PORTS",
    "ReferenceBindingError",
    "binding_adapter_digest",
    "binding_manifest_payload",
    "reference_adapter_digest",
    "reference_adapter_identifier",
    "reference_binding_payload",
    "reference_capability_declarations",
    "reference_degraded_modes",
    "validate_binding_manifest_payload",
]
