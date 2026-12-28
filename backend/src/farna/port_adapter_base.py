"""Shared binding-state assembly for the tracker and source-host port adapters."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from farna.connectors.base import ConnectorACL
from farna.port_contracts import Port
from farna.reference_bindings import binding_adapter_digest, reference_degraded_modes


class PortAdapterBase:
    """Shared state for a named Beta tracker/source-host adapter binding."""

    def __init__(
        self,
        connector: Any | None,
        *,
        port: Port,
        adapter_identity: str,
        contract_version: str,
        adapter_version: str,
        adapter_digest: str | None,
        required_capabilities: Iterable[str],
        optional_capabilities: Iterable[str],
        degraded_modes: Sequence[Mapping[str, Any]] | None,
        allowed_operations: object,
        visibility: str,
        connector_type_id: str | None,
    ) -> None:
        self._connector = connector
        self._acl = ConnectorACL(
            visibility=visibility,
            allowed_operations=allowed_operations,
            connector_type_id=connector_type_id or adapter_identity,
        )
        self._adapter_identity = adapter_identity
        self._contract_version = contract_version
        self._adapter_version = adapter_version
        self._required_capabilities = tuple(sorted(required_capabilities))
        self._optional_capabilities = tuple(sorted(optional_capabilities))
        self._adapter_digest = (
            adapter_digest
            if adapter_digest is not None
            else binding_adapter_digest(
                port=port,
                adapter_identifier=adapter_identity,
                adapter_version=adapter_version,
                contract_version=contract_version,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
            )
        )
        self._degraded_modes = tuple(dict(mode) for mode in (reference_degraded_modes(port) if degraded_modes is None else degraded_modes))

    @property
    def adapter_identity(self) -> str:
        """Stable adapter identifier for this binding."""
        return self._adapter_identity


__all__ = ["PortAdapterBase"]
