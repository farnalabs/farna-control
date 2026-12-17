"""Structural capability view for a RuntimeProvider on the execution-environment port.

The execution-environment adapter and the composition-root mint validation both
need the same structural manifest/probe view of a bound runtime provider. This
module owns that view so the two callers cannot drift; it imports only the
provider abstraction and port contracts (never a concrete adapter).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from farna.core.runtime_provider import RuntimeProvider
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

_PORT_CONTRACT_BASELINE: frozenset[str] = frozenset(
    {
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_FILE_READ,
        CAPABILITY_WORKSPACE_FILE_WRITE,
        CAPABILITY_WORKSPACE_TEARDOWN,
    },
)

_CAPABILITY_METHODS: dict[str, tuple[str, ...]] = {
    CAPABILITY_WORKSPACE_CREATE: ("create_workspace",),
    CAPABILITY_WORKSPACE_EXEC: ("exec_command", "exec_command_stream"),
    CAPABILITY_WORKSPACE_FILE_READ: ("read_file", "list_files", "get_info"),
    CAPABILITY_WORKSPACE_FILE_WRITE: ("write_file",),
    CAPABILITY_WORKSPACE_TEARDOWN: ("destroy_workspace", "destroy_workspace_by_ref"),
    CAPABILITY_LOG_TAIL: ("read_log_tail",),
    CAPABILITY_ISOLATION_ENFORCE: ("apply_isolation",),
}

_OPTIONAL_CAPABILITY_METHODS: tuple[tuple[str, str], ...] = (
    (CAPABILITY_LOG_TAIL, "read_log_tail"),
    (CAPABILITY_ISOLATION_ENFORCE, "apply_isolation"),
)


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
    raw_identity = getattr(provider, "provider_id", None)
    if isinstance(raw_identity, str) and raw_identity.strip():
        return raw_identity.strip()
    return type(provider).__name__


def build_execution_environment_manifest(
    provider: object,
    *,
    adapter_identity: str,
    contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    adapter_version: str = "1",
    adapter_digest: str = "",
) -> ExecutionEnvironmentCapabilityManifest:
    """Build the execution-environment capability manifest for *provider*."""
    optional = tuple(sorted(_declared_optional_capabilities(provider)))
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


def build_execution_environment_probe(
    provider: object,
    *,
    contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    manifest: ExecutionEnvironmentCapabilityManifest | None = None,
) -> CapabilityProbeResult:
    """Probe *provider* for the execution-environment capabilities it observes."""
    resolved_manifest = manifest if manifest is not None else build_execution_environment_manifest(provider, adapter_identity=execution_environment_provider_identity(provider), contract_version=contract_version)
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


def _declared_optional_capabilities(provider: object) -> frozenset[str]:
    return frozenset(capability for capability, method_name in _OPTIONAL_CAPABILITY_METHODS if _class_overrides(provider, method_name))


def _capability_available(provider: object, capability: str) -> bool:
    return any(_implements(provider, method_name) for method_name in _CAPABILITY_METHODS[capability])


def _class_overrides(provider: object, method_name: str) -> bool:
    subclass_attr = getattr(type(provider), method_name, None)
    if subclass_attr is None:
        return False
    return subclass_attr is not getattr(RuntimeProvider, method_name)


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
