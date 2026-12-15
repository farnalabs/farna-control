"""Execution-environment adapter over the runtime-provider port contract."""

from __future__ import annotations

from dataclasses import dataclass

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

_METHOD_CAPABILITIES: tuple[tuple[str, str], ...] = (
    ("create_workspace", CAPABILITY_WORKSPACE_CREATE),
    ("exec_command", CAPABILITY_WORKSPACE_EXEC),
    ("exec_command_stream", CAPABILITY_WORKSPACE_EXEC),
    ("read_file", CAPABILITY_WORKSPACE_FILE_READ),
    ("list_files", CAPABILITY_WORKSPACE_FILE_READ),
    ("get_info", CAPABILITY_WORKSPACE_FILE_READ),
    ("write_file", CAPABILITY_WORKSPACE_FILE_WRITE),
    ("destroy_workspace", CAPABILITY_WORKSPACE_TEARDOWN),
    ("destroy_workspace_by_ref", CAPABILITY_WORKSPACE_TEARDOWN),
    ("read_log_tail", CAPABILITY_LOG_TAIL),
    ("apply_isolation", CAPABILITY_ISOLATION_ENFORCE),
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


class RuntimeProviderAdapter:
    """Adapts a :class:`RuntimeProvider` to the execution-environment port."""

    def __init__(
        self,
        provider: RuntimeProvider,
        *,
        adapter_identity: str,
        contract_version: str = EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
        adapter_version: str = "1",
        adapter_digest: str = "",
    ) -> None:
        self._provider = provider
        self._adapter_identity = adapter_identity
        self._contract_version = contract_version
        self._adapter_version = adapter_version
        self._adapter_digest = adapter_digest

    @property
    def provider(self) -> RuntimeProvider:
        return self._provider

    @property
    def adapter_identity(self) -> str:
        return self._adapter_identity

    def manifest(self) -> ExecutionEnvironmentCapabilityManifest:
        capabilities = _observed_capabilities(self._provider)
        return ExecutionEnvironmentCapabilityManifest(
            port=EXECUTION_ENVIRONMENT_PORT,
            contract_version=self._contract_version,
            adapter_identity=self._adapter_identity,
            adapter_version=self._adapter_version,
            adapter_digest=self._adapter_digest,
            required_capabilities=tuple(sorted(capabilities)),
            optional_capabilities=(),
            supported_capabilities=capabilities,
        )

    def probe(self) -> CapabilityProbeResult:
        return CapabilityProbeResult(
            port=EXECUTION_ENVIRONMENT_PORT,
            contract_version=self._contract_version,
            observed_capabilities=_observed_capabilities(self._provider),
            succeeded=True,
        )


def _observed_capabilities(provider: RuntimeProvider) -> frozenset[str]:
    capabilities: set[str] = set()
    for method_name, capability in _METHOD_CAPABILITIES:
        if _implements(provider, method_name):
            capabilities.add(capability)
    return frozenset(capabilities)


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
