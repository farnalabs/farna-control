"""Named Beta reference bindings for the tracker, source-host and rules-projection ports.

Neutral leaf shared by the concrete adapters, the run-binding snapshot builder
and the version-manifest consistency checks. It declares the named Beta
bindings for the tracker, source-host and rules-projection ports, plus the
closed capability-manifest payload builder the adapters and composition-root
manifest helpers consume.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from farna.port_contracts import CURRENT_CONTRACT_VERSION, Port, port_contract
from farna.ports.rules_projection import (
    RULES_PROJECTION_OPTIONAL_CAPABILITIES,
    RULES_PROJECTION_REQUIRED_CAPABILITIES,
)
from farna.ports.source_host import (
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.ports.tracker import TRACKER_REQUIRED_CAPABILITIES

BETA_TRACKER_BINDING: Final[str] = "linear"
BETA_SOURCE_HOST_BINDING: Final[str] = "github"
BETA_RULES_PROJECTION_BINDING: Final[str] = "python-workspace-rules"
RULES_PROJECTION_SUPPORTED_STACK_TUPLE: Final[str] = "python-uv-pytest"
REFERENCE_ADAPTER_VERSION: Final[str] = "1"
REFERENCE_LICENCE: Final[str] = "BUSL-1.1"
STRUCTURAL_PROBE_CREDENTIAL: Final[str] = "structural-probe-no-credentials"

REFERENCE_BINDING_PORTS: Final[tuple[Port, ...]] = (Port.TRACKER, Port.SOURCE_HOST, Port.RULES_PROJECTION)


class ReferenceBindingError(ValueError):
    """A reference binding was requested for a port without a named Beta binding."""


def reference_adapter_identifier(port: Port) -> str:
    """Return the named Beta adapter identifier for *port*."""
    if port is Port.TRACKER:
        return BETA_TRACKER_BINDING
    if port is Port.SOURCE_HOST:
        return BETA_SOURCE_HOST_BINDING
    if port is Port.RULES_PROJECTION:
        return BETA_RULES_PROJECTION_BINDING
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
    if port is Port.RULES_PROJECTION:
        return (
            tuple(sorted(RULES_PROJECTION_REQUIRED_CAPABILITIES)),
            tuple(sorted(RULES_PROJECTION_OPTIONAL_CAPABILITIES)),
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
    credential_name: str | None = "token",
) -> dict[str, Any]:
    """Build a closed capability-manifest payload for a named Beta port binding."""
    contract = port_contract(port)
    credential_requirements = [{"name": credential_name, "target": "authorization", "injection": "host_side_broker"}] if credential_name is not None else []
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
        "credential_requirements": credential_requirements,
        "observability_events": sorted(contract.governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": REFERENCE_LICENCE, "bundled_components": []},
        "proof_references": [],
    }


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
    modes: tuple[dict[str, Any], ...] = ()
    if port is Port.TRACKER:
        modes = (
            {
                "name": "work_item_listing_unavailable",
                "capability": "work_item.list",
                "reason": "The Linear tracker binding is bound by issue reference and does not list work items.",
                "effect": "Ticket read, link and write remain available; work-item listing is reported as an optional capability delta.",
            },
        )
    return modes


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
        credential_name=None if port is Port.RULES_PROJECTION else "token",
    )


__all__ = [
    "BETA_RULES_PROJECTION_BINDING",
    "BETA_SOURCE_HOST_BINDING",
    "BETA_TRACKER_BINDING",
    "REFERENCE_ADAPTER_VERSION",
    "REFERENCE_BINDING_PORTS",
    "REFERENCE_LICENCE",
    "RULES_PROJECTION_SUPPORTED_STACK_TUPLE",
    "STRUCTURAL_PROBE_CREDENTIAL",
    "ReferenceBindingError",
    "binding_adapter_digest",
    "binding_manifest_payload",
    "reference_adapter_digest",
    "reference_adapter_identifier",
    "reference_binding_payload",
    "reference_capability_declarations",
    "reference_degraded_modes",
]
