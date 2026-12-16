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
    def adapter_identity(self) -> str:
        return self._adapter_identity

    async def create_workspace(self, spec: object) -> str:
        """Provision a workspace through the bound runtime provider."""
        return await self._provider.create_workspace(spec)  # type: ignore[arg-type]

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: object) -> object:
        """Execute a command through the bound runtime provider."""
        return await self._provider.exec_command(provider_ref, command, **kwargs)  # type: ignore[arg-type]

    async def destroy_workspace(self, provider_ref: str) -> None:
        """Destroy a workspace through the bound runtime provider."""
        await self._provider.destroy_workspace(provider_ref)

    def manifest(self) -> ExecutionEnvironmentCapabilityManifest:
        optional = tuple(sorted(_declared_optional_capabilities(self._provider)))
        supported = _PORT_CONTRACT_BASELINE | frozenset(optional)
        return ExecutionEnvironmentCapabilityManifest(
            port=EXECUTION_ENVIRONMENT_PORT,
            contract_version=self._contract_version,
            adapter_identity=self._adapter_identity,
            adapter_version=self._adapter_version,
            adapter_digest=self._adapter_digest,
            required_capabilities=tuple(sorted(_PORT_CONTRACT_BASELINE)),
            optional_capabilities=optional,
            supported_capabilities=supported,
        )

    def probe(self) -> CapabilityProbeResult:
        declared = self.manifest().supported_capabilities
        observed = frozenset(capability for capability in declared if _capability_available(self._provider, capability))
        succeeded = bool(observed) or isinstance(self._provider, RuntimeProvider)
        detail = "" if succeeded else "provider exposes no execution-environment capability method"
        return CapabilityProbeResult(
            port=EXECUTION_ENVIRONMENT_PORT,
            contract_version=self._contract_version,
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
