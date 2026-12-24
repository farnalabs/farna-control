"""Structural capability view for a RuntimeProvider on the execution-environment port.

The execution-environment adapter and the composition-root mint validation both
need the same structural manifest/probe view of a bound runtime provider. This
module owns that view so the two callers cannot drift; it imports only the
provider abstraction and port contracts (never a concrete adapter).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from farna.core.capability_manifest.contracts import Port, port_contract, validate_contract_version
from farna.core.capability_manifest.manifest import CapabilityManifest, load_capability_manifest
from farna.core.runtime_provider import RuntimeProvider
from farna.execution_environment_capabilities import (
    EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
    declared_optional_capabilities_for_provider_class,
    provider_identity_for_class,
)
from farna.ports import CapabilityProbeResult
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)

EXECUTION_ENVIRONMENT_PORT = "execution_environment"
EXECUTION_ENVIRONMENT_CONTRACT_VERSION = "1.0"

_WORKING_BASE_METHODS: frozenset[str] = frozenset({"read_file", "write_file", "list_files", "get_info"})

_PORT_CONTRACT_BASELINE: frozenset[str] = EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

_CAPABILITY_METHODS: dict[str, tuple[str, ...]] = {
    CAPABILITY_WORKSPACE_CREATE: ("create_workspace",),
    CAPABILITY_WORKSPACE_EXEC: ("exec_command", "exec_command_stream"),
    CAPABILITY_WORKSPACE_FILE_READ: ("read_file", "list_files", "get_info"),
    CAPABILITY_WORKSPACE_FILE_WRITE: ("write_file",),
    CAPABILITY_WORKSPACE_TEARDOWN: ("destroy_workspace", "destroy_workspace_by_ref"),
    CAPABILITY_LOG_TAIL: ("read_log_tail",),
    CAPABILITY_ISOLATION_ENFORCE: ("apply_isolation",),
}


@dataclass
class ExecutionEnvironmentCapabilityManifest:
    """Capability manifest declared by the execution-environment adapter."""

    port: str
    contract_version: str
    adapter_identity: str
    adapter_version: str
    adapter_digest: str
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    supported_capabilities: frozenset[str]


def execution_environment_provider_identity(provider: Any) -> str:
    """Return the stable identity string for a bound runtime provider."""
    return provider_identity_for_class(type(provider), fallback=type(provider).__name__)


def build_execution_environment_manifest(
    provider: object,
    *,
    adapter_identity: str,
    contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    adapter_version: str = "1",
    adapter_digest: str = "",
) -> ExecutionEnvironmentCapabilityManifest:
    """Build the execution-environment capability manifest for *provider*."""
    validate_contract_version(
        contract_version,
        port=EXECUTION_ENVIRONMENT_PORT,
        adapter=adapter_identity,
    )
    optional = declared_optional_capabilities_for_provider_class(type(provider))
    supported = _PORT_CONTRACT_BASELINE | frozenset(optional)
    return ExecutionEnvironmentCapabilityManifest(
        port=EXECUTION_ENVIRONMENT_PORT,
        contract_version=contract_version,
        adapter_identity=adapter_identity,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
        required_capabilities=tuple(sorted(_PORT_CONTRACT_BASELINE)),
        optional_capabilities=optional,
        supported_capabilities=supported,
    )


def _adapter_content_digest(
    *,
    identifier: str,
    version: str,
    contract_version: str,
    required_capabilities: tuple[str, ...],
    optional_capabilities: tuple[str, ...],
) -> str:
    """Deterministic adapter digest for a runtime adapter with no supplied digest."""
    payload = {
        "identifier": identifier,
        "version": version,
        "contract_version": contract_version,
        "required_capabilities": list(required_capabilities),
        "optional_capabilities": list(optional_capabilities),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def build_execution_environment_capability_manifest(
    provider: object,
    *,
    adapter_identity: str,
    contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    adapter_version: str = "1",
    adapter_digest: str = "",
) -> CapabilityManifest:
    """Build the closed, validated execution-environment capability manifest.

    The closed manifest rejects an unknown contract version, an incompatible
    major version or an undeclared capability with a named capability-manifest
    error naming the port, contract version and adapter. When no adapter digest
    was supplied, a deterministic content digest of the adapter identity and
    declared capabilities is recorded instead of failing on an unnamed one.
    """
    legacy = build_execution_environment_manifest(
        provider,
        adapter_identity=adapter_identity,
        contract_version=contract_version,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )
    digest = legacy.adapter_digest or _adapter_content_digest(
        identifier=legacy.adapter_identity,
        version=legacy.adapter_version,
        contract_version=legacy.contract_version,
        required_capabilities=legacy.required_capabilities,
        optional_capabilities=legacy.optional_capabilities,
    )
    contract = port_contract(Port(legacy.port))
    return load_capability_manifest(
        {
            "port": legacy.port,
            "contract_version": legacy.contract_version,
            "adapter": {
                "identifier": legacy.adapter_identity,
                "version": legacy.adapter_version,
                "digest": digest,
            },
            "required_capabilities": list(legacy.required_capabilities),
            "optional_capabilities": list(legacy.optional_capabilities),
            "degraded_modes": [],
            "configuration_schema": {"type": "object", "properties": {}},
            "credential_requirements": [],
            "observability_events": sorted(contract.governance_events),
            "adapter_private_events": [],
            "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
            "proof_references": [],
        },
    )


def build_execution_environment_probe(
    provider: object,
    *,
    contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    manifest: ExecutionEnvironmentCapabilityManifest | None = None,
) -> CapabilityProbeResult:
    """Probe *provider* for the execution-environment capabilities it observes."""
    resolved_manifest = manifest if manifest is not None else build_execution_environment_manifest(provider, adapter_identity=execution_environment_provider_identity(provider), contract_version=contract_version)
    validate_contract_version(
        resolved_manifest.contract_version,
        port=EXECUTION_ENVIRONMENT_PORT,
        adapter=resolved_manifest.adapter_identity,
    )
    try:
        observed = frozenset(capability for capability in resolved_manifest.supported_capabilities if _capability_available(provider, capability))
    except Exception as exc:
        return CapabilityProbeResult(
            port=EXECUTION_ENVIRONMENT_PORT,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail=f"provider capability probe raised {type(exc).__name__}: {exc}",
        )
    succeeded = bool(observed) or isinstance(provider, RuntimeProvider)
    detail = "" if succeeded else "provider exposes no execution-environment capability method"
    return CapabilityProbeResult(
        port=EXECUTION_ENVIRONMENT_PORT,
        contract_version=contract_version,
        observed_capabilities=observed,
        succeeded=succeeded,
        detail=detail,
    )


def _capability_available(provider: object, capability: str) -> bool:
    return any(_implements(provider, method_name) for method_name in _CAPABILITY_METHODS[capability])


def _implements(provider: object, method_name: str) -> bool:
    instance_attr = getattr(provider, method_name, None)
    if not callable(instance_attr):
        return False
    if method_name in _WORKING_BASE_METHODS:
        return True
    subclass_attr = getattr(type(provider), method_name, None)
    if subclass_attr is None:
        return True
    return subclass_attr is not getattr(RuntimeProvider, method_name)
