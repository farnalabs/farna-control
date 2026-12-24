"""Execution-environment adapter over the runtime-provider port contract."""

from __future__ import annotations

from farna.core.capability_manifest.manifest import CapabilityManifest
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.execution_environment_capabilities import (
    EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    EXECUTION_ENVIRONMENT_PORT,
    ExecutionEnvironmentCapabilityManifest,
    build_execution_environment_capability_manifest,
    build_execution_environment_manifest,
    build_execution_environment_probe,
)
from farna.ports import CapabilityProbeResult

__all__ = [
    "EXECUTION_ENVIRONMENT_CONTRACT_VERSION",
    "EXECUTION_ENVIRONMENT_PORT",
    "ExecutionEnvironmentCapabilityManifest",
    "RuntimeProviderAdapter",
]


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
        return build_execution_environment_manifest(
            self._provider,
            adapter_identity=self._adapter_identity,
            contract_version=self._contract_version,
            adapter_version=self._adapter_version,
            adapter_digest=self._adapter_digest,
        )

    def capability_manifest(self) -> CapabilityManifest:
        """Return the closed, validated capability manifest for this adapter."""
        return build_execution_environment_capability_manifest(
            self._provider,
            adapter_identity=self._adapter_identity,
            contract_version=self._contract_version,
            adapter_version=self._adapter_version,
            adapter_digest=self._adapter_digest,
        )

    def probe(self) -> CapabilityProbeResult:
        manifest = self.manifest()
        return build_execution_environment_probe(
            self._provider,
            contract_version=self._contract_version,
            manifest=manifest,
        )
