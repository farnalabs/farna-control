"""Named Beta reference bindings for the runtime, model-endpoint, tracker, source-host and rules-projection ports.

Neutral leaf shared by the concrete adapters, the run-binding snapshot builder
and the version-manifest consistency checks. It declares the named bindings and
the closed capability-manifest payload builder the adapters and composition-root
helpers consume.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    ENDPOINT_BINDING_PROFILES,
    ENDPOINT_PROFILE_BINDINGS,
    GATEWAY_ENDPOINT_BINDING,
    endpoint_profile_configuration_schema,
)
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
JIRA_TRACKER_BINDING: Final[str] = "jira"
BETA_SOURCE_HOST_BINDING: Final[str] = "github"
GITLAB_SOURCE_HOST_BINDING: Final[str] = "gitlab"
BETA_RULES_PROJECTION_BINDING: Final[str] = "python-workspace-rules"
LOCAL_AGENT_RUNTIME_BINDING: Final[str] = "local-process-runtime"
LOOPBACK_GATEWAY_BINDING: Final[str] = "loopback-http-model-endpoint"
MODEL_ENDPOINT_PROFILE_BINDINGS: Final[tuple[str, ...]] = (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    GATEWAY_ENDPOINT_BINDING,
)
RULES_PROJECTION_SUPPORTED_STACK_TUPLE: Final[str] = "python-uv-pytest"
REFERENCE_ADAPTER_VERSION: Final[str] = "1"
REFERENCE_LICENCE: Final[str] = "BUSL-1.1"
STRUCTURAL_PROBE_CREDENTIAL: Final[str] = "structural-probe-no-credentials"

REFERENCE_BINDING_PORTS: Final[tuple[Port, ...]] = (Port.AGENT_RUNTIME, Port.MODEL_ENDPOINT, Port.TRACKER, Port.SOURCE_HOST, Port.RULES_PROJECTION)
TRACKER_BINDING_IDENTIFIERS: Final[tuple[str, ...]] = (BETA_TRACKER_BINDING, JIRA_TRACKER_BINDING)
SOURCE_HOST_BINDING_IDENTIFIERS: Final[tuple[str, ...]] = (BETA_SOURCE_HOST_BINDING, GITLAB_SOURCE_HOST_BINDING)
LOW_RISK_BINDING_PORTS: Final[tuple[Port, ...]] = (Port.RULES_PROJECTION, Port.TRACKER, Port.SOURCE_HOST)


class ReferenceBindingError(ValueError):
    """A reference binding was requested for a port without a named Beta binding."""


def low_risk_binding_identifiers() -> dict[str, tuple[str, ...]]:
    """Return the named binding identifiers for every low-risk port."""
    return {port.value: named_binding_identifiers(port) for port in LOW_RISK_BINDING_PORTS}


def named_binding_identifiers(port: Port) -> tuple[str, ...]:
    """Return every named binding identifier declared for *port*."""
    if port is Port.TRACKER:
        return TRACKER_BINDING_IDENTIFIERS
    if port is Port.SOURCE_HOST:
        return SOURCE_HOST_BINDING_IDENTIFIERS
    if port is Port.RULES_PROJECTION:
        return (BETA_RULES_PROJECTION_BINDING,)
    if port is Port.AGENT_RUNTIME:
        return (LOCAL_AGENT_RUNTIME_BINDING,)
    if port is Port.MODEL_ENDPOINT:
        return (LOOPBACK_GATEWAY_BINDING, *MODEL_ENDPOINT_PROFILE_BINDINGS)
    raise ReferenceBindingError(f"Port {port.value!r} has no named binding.")


def named_binding_identity_error(port: Port, adapter_identifier: str) -> ReferenceBindingError:
    """Build the named refusal for an identifier not declared for *port*."""
    return ReferenceBindingError(f"Port {port.value!r} has no named binding {adapter_identifier!r}.")


def reference_adapter_identifier(port: Port) -> str:
    """Return the named Beta adapter identifier for *port*."""
    if port is Port.TRACKER:
        return BETA_TRACKER_BINDING
    if port is Port.SOURCE_HOST:
        return BETA_SOURCE_HOST_BINDING
    if port is Port.RULES_PROJECTION:
        return BETA_RULES_PROJECTION_BINDING
    if port is Port.AGENT_RUNTIME:
        return LOCAL_AGENT_RUNTIME_BINDING
    if port is Port.MODEL_ENDPOINT:
        return LOOPBACK_GATEWAY_BINDING
    raise ReferenceBindingError(f"Port {port.value!r} has no named Beta reference binding.")


def named_binding_capability_declarations(
    port: Port,
    adapter_identifier: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the ``(required, optional)`` capabilities one named binding declares."""
    if adapter_identifier not in named_binding_identifiers(port):
        raise named_binding_identity_error(port, adapter_identifier)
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
    return tuple(sorted(port_contract(port).capabilities)), ()


def reference_capability_declarations(port: Port) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the ``(required, optional)`` capabilities the named Beta binding declares."""
    return named_binding_capability_declarations(port, reference_adapter_identifier(port))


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
    configuration_schema: Mapping[str, Any] | None = None,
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
        "configuration_schema": dict(configuration_schema) if configuration_schema is not None else {"type": "object", "properties": {}},
        "credential_requirements": credential_requirements,
        "observability_events": sorted(contract.governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": REFERENCE_LICENCE, "bundled_components": []},
        "proof_references": [],
    }


def named_binding_adapter_digest(port: Port, adapter_identifier: str) -> str:
    """Return the deterministic digest for one named binding of *port*."""
    required, optional = named_binding_capability_declarations(port, adapter_identifier)
    return binding_adapter_digest(
        port=port,
        adapter_identifier=adapter_identifier,
        adapter_version=REFERENCE_ADAPTER_VERSION,
        contract_version=CURRENT_CONTRACT_VERSION,
        required_capabilities=required,
        optional_capabilities=optional,
    )


def reference_adapter_digest(port: Port) -> str:
    """Return the deterministic digest for the named Beta binding of *port*."""
    return named_binding_adapter_digest(port, reference_adapter_identifier(port))


def named_binding_degraded_modes(port: Port, adapter_identifier: str) -> tuple[dict[str, Any], ...]:
    """Return the declared degraded modes for one named binding of *port*."""
    if adapter_identifier not in named_binding_identifiers(port):
        raise named_binding_identity_error(port, adapter_identifier)
    modes: tuple[dict[str, Any], ...] = ()
    if port is Port.TRACKER:
        modes = (
            {
                "name": "work_item_listing_unavailable",
                "capability": "work_item.list",
                "reason": "The tracker binding is bound by issue reference and does not list work items.",
                "effect": "Ticket read, link and write remain available; work-item listing is reported as an optional capability delta.",
            },
        )
    return modes


def reference_degraded_modes(port: Port) -> tuple[dict[str, Any], ...]:
    """Return the declared degraded modes for the named Beta binding of *port*."""
    return named_binding_degraded_modes(port, reference_adapter_identifier(port))


def named_binding_configuration_schema(port: Port, adapter_identifier: str) -> dict[str, Any]:
    """Return the closed configuration schema for one named binding of *port*."""
    if port is Port.MODEL_ENDPOINT and adapter_identifier in ENDPOINT_BINDING_PROFILES:
        return endpoint_profile_configuration_schema(ENDPOINT_BINDING_PROFILES[adapter_identifier])
    return {"type": "object", "properties": {}}


def named_binding_payload(port: Port, adapter_identifier: str) -> dict[str, Any]:
    """Build the closed capability-manifest payload for one named binding of *port*."""
    required, optional = named_binding_capability_declarations(port, adapter_identifier)
    endpoint_profile_binding = port is Port.MODEL_ENDPOINT and adapter_identifier in ENDPOINT_PROFILE_BINDINGS.values()
    return binding_manifest_payload(
        port,
        adapter_identifier=adapter_identifier,
        adapter_version=REFERENCE_ADAPTER_VERSION,
        adapter_digest=named_binding_adapter_digest(port, adapter_identifier),
        required_capabilities=required,
        optional_capabilities=optional,
        degraded_modes=named_binding_degraded_modes(port, adapter_identifier),
        credential_name="api_key" if endpoint_profile_binding else (None if port in (Port.RULES_PROJECTION, Port.AGENT_RUNTIME, Port.MODEL_ENDPOINT) else "token"),
        configuration_schema=named_binding_configuration_schema(port, adapter_identifier),
    )


def reference_binding_payload(port: Port) -> dict[str, Any]:
    """Build the closed capability-manifest payload for the named Beta binding."""
    return named_binding_payload(port, reference_adapter_identifier(port))


__all__ = [
    "BETA_RULES_PROJECTION_BINDING",
    "BETA_SOURCE_HOST_BINDING",
    "BETA_TRACKER_BINDING",
    "DIRECT_PROVIDER_ENDPOINT_BINDING",
    "GATEWAY_ENDPOINT_BINDING",
    "GITLAB_SOURCE_HOST_BINDING",
    "JIRA_TRACKER_BINDING",
    "LOCAL_AGENT_RUNTIME_BINDING",
    "LOOPBACK_GATEWAY_BINDING",
    "LOW_RISK_BINDING_PORTS",
    "MODEL_ENDPOINT_PROFILE_BINDINGS",
    "REFERENCE_ADAPTER_VERSION",
    "REFERENCE_BINDING_PORTS",
    "REFERENCE_LICENCE",
    "RULES_PROJECTION_SUPPORTED_STACK_TUPLE",
    "SOURCE_HOST_BINDING_IDENTIFIERS",
    "STRUCTURAL_PROBE_CREDENTIAL",
    "TRACKER_BINDING_IDENTIFIERS",
    "ReferenceBindingError",
    "binding_adapter_digest",
    "binding_manifest_payload",
    "low_risk_binding_identifiers",
    "named_binding_adapter_digest",
    "named_binding_capability_declarations",
    "named_binding_configuration_schema",
    "named_binding_degraded_modes",
    "named_binding_identifiers",
    "named_binding_identity_error",
    "named_binding_payload",
    "reference_adapter_digest",
    "reference_adapter_identifier",
    "reference_binding_payload",
    "reference_capability_declarations",
    "reference_degraded_modes",
]
