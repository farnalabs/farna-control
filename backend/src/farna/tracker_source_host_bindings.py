"""Shared structural capability probe and configured binding builder for tracker/source-host.

This neutral module carries the capability detection logic shared by the
tracker/source-host adapters and the run-creation seam. The run-creation seam
cannot statically import concrete adapters (the core controller's import closure
must stay adapter-free), so it uses this module to build the same closed
manifest and structural probe over the concrete connector implementation for a
configured connector type.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from farna.connectors.base import ConnectorACL, ConnectorPermissionError
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.source_host import (
    CAPABILITY_BRANCH_CREATE,
    CAPABILITY_COMMIT_CREATE,
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_PULL_REQUEST_READ,
    CAPABILITY_REPO_READ,
    CAPABILITY_REPO_WRITE,
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.ports.tracker import (
    CAPABILITY_TICKET_LINK,
    CAPABILITY_TICKET_READ,
    CAPABILITY_TICKET_WRITE,
    CAPABILITY_WORK_ITEM_LIST,
    TRACKER_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_SOURCE_HOST_BINDING,
    BETA_TRACKER_BINDING,
    GITLAB_SOURCE_HOST_BINDING,
    JIRA_TRACKER_BINDING,
    REFERENCE_ADAPTER_VERSION,
    SOURCE_HOST_BINDING_IDENTIFIERS,
    STRUCTURAL_PROBE_CREDENTIAL,
    TRACKER_BINDING_IDENTIFIERS,
    binding_adapter_digest,
    binding_manifest_payload,
    named_binding_degraded_modes,
    reference_degraded_modes,
)

TRACKER_PORT = "tracker"
TRACKER_CONTRACT_VERSION = "1.0"
SOURCE_HOST_PORT = "source_host"
SOURCE_HOST_CONTRACT_VERSION = "1.0"

_TRACKER_BASE_MODULES: frozenset[str] = frozenset({"farna.connectors.base", "farna.connectors.ticket_tracker.base"})
_SOURCE_HOST_BASE_MODULES: frozenset[str] = frozenset({"farna.connectors.base"})
_SOURCE_HOST_CAPABILITY_METHODS: dict[str, tuple[str, ...]] = {
    CAPABILITY_COMMIT_CREATE: ("write",),
    CAPABILITY_PULL_REQUEST_CREATE: ("write",),
    CAPABILITY_PULL_REQUEST_READ: ("query",),
    CAPABILITY_REPO_READ: ("get_repository", "query"),
    CAPABILITY_REPO_WRITE: ("write",),
}
_TRACKER_CAPABILITY_ACL_OPERATIONS: dict[str, str] = {
    CAPABILITY_TICKET_READ: "read",
    CAPABILITY_TICKET_WRITE: "write",
    CAPABILITY_TICKET_LINK: "write",
    CAPABILITY_WORK_ITEM_LIST: "read",
}
_SOURCE_HOST_CAPABILITY_ACL_OPERATIONS: dict[str, str] = {
    CAPABILITY_REPO_READ: "read",
    CAPABILITY_PULL_REQUEST_READ: "read",
    CAPABILITY_BRANCH_CREATE: "write",
    CAPABILITY_COMMIT_CREATE: "write",
    CAPABILITY_PULL_REQUEST_CREATE: "write",
    CAPABILITY_REPO_WRITE: "write",
}


def connector_acl_for_surface(connector_type_id: str, connector_surface: Mapping[str, Any] | None = None) -> ConnectorACL:
    """Build the connector ACL for a frozen configured connector surface."""
    surface = connector_surface or {}
    allowed_operations = surface.get("allowed_operations")
    visibility = str(surface.get("visibility", "org") or "org").strip().lower()
    if visibility not in {"org", "team"}:
        visibility = "team"
    return ConnectorACL(visibility=visibility, allowed_operations=allowed_operations, connector_type_id=connector_type_id)


def _acl_permits(acl: ConnectorACL | None, capability: str, *, capability_operations: Mapping[str, str]) -> bool:
    if acl is None:
        return True
    operation = capability_operations.get(capability, "write")
    try:
        acl.check(operation)
    except ConnectorPermissionError:
        return False
    return True


@dataclass(frozen=True)
class ConfiguredSlotBinding:
    """Adapter-shaped binding (manifest + probe) for a configured connector type."""

    _manifest: Any
    _probe: CapabilityProbeResult

    def manifest(self) -> Any:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return self._probe


def _probe_target(connector: Any) -> Any:
    inner = getattr(connector, "_inner", None)
    return inner if inner is not None else connector


def _method_overridden(connector_type: type[Any], method_name: str, *, base_modules: frozenset[str]) -> bool:
    for klass in connector_type.__mro__:
        if method_name in klass.__dict__:
            if klass.__module__ in base_modules:
                return False
            return callable(getattr(connector_type, method_name, None))
    return False


def _supports_comment(connector: Any) -> bool:
    connector_type = type(_probe_target(connector))
    return _method_overridden(connector_type, "comment", base_modules=_TRACKER_BASE_MODULES) or _method_overridden(
        connector_type,
        "_post_comment",
        base_modules=_TRACKER_BASE_MODULES,
    )


def tracker_lists_work_items(connector: Any) -> bool:
    """Whether the bound tracker connector implements work-item listing."""
    return _method_overridden(type(_probe_target(connector)), "list_tickets", base_modules=_TRACKER_BASE_MODULES)


def _tracker_capability_available(connector: Any, capability: str) -> bool:
    connector_type = type(_probe_target(connector))
    if capability == CAPABILITY_TICKET_READ:
        return _method_overridden(connector_type, "resolve", base_modules=_TRACKER_BASE_MODULES) or _method_overridden(
            connector_type,
            "get_ticket",
            base_modules=_TRACKER_BASE_MODULES,
        )
    if capability == CAPABILITY_TICKET_WRITE:
        return _method_overridden(connector_type, "update_status", base_modules=_TRACKER_BASE_MODULES) or _supports_comment(connector)
    if capability == CAPABILITY_TICKET_LINK:
        return _supports_comment(connector) and _method_overridden(connector_type, "get_comments", base_modules=_TRACKER_BASE_MODULES)
    return _method_overridden(connector_type, "list_tickets", base_modules=_TRACKER_BASE_MODULES)


def _source_host_capability_available(connector: Any, capability: str) -> bool:
    connector_type = type(_probe_target(connector))
    if capability == CAPABILITY_BRANCH_CREATE:
        return _method_overridden(connector_type, "create_branch", base_modules=_SOURCE_HOST_BASE_MODULES) and _method_overridden(
            connector_type,
            "get_branch",
            base_modules=_SOURCE_HOST_BASE_MODULES,
        )
    if capability == CAPABILITY_REPO_READ:
        return _method_overridden(connector_type, "get_repository", base_modules=_SOURCE_HOST_BASE_MODULES) and _method_overridden(
            connector_type,
            "query",
            base_modules=_SOURCE_HOST_BASE_MODULES,
        )
    required_methods = _SOURCE_HOST_CAPABILITY_METHODS[capability]
    return any(_method_overridden(connector_type, method_name, base_modules=_SOURCE_HOST_BASE_MODULES) for method_name in required_methods)


def probe_tracker_connector(
    connector: Any | None,
    supported_capabilities: Iterable[str],
    *,
    contract_version: str = TRACKER_CONTRACT_VERSION,
    acl: ConnectorACL | None = None,
) -> CapabilityProbeResult:
    """Observe the tracker capabilities the bound connector actually provides."""
    if connector is None:
        return CapabilityProbeResult(
            port=TRACKER_PORT,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail="no tracker connector is bound",
        )
    try:
        observed = frozenset(capability for capability in supported_capabilities if _tracker_capability_available(connector, capability) and _acl_permits(acl, capability, capability_operations=_TRACKER_CAPABILITY_ACL_OPERATIONS))
    except Exception as exc:
        return CapabilityProbeResult(
            port=TRACKER_PORT,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail=f"tracker capability probe raised {type(exc).__name__}: {exc}",
        )
    succeeded = bool(observed)
    detail = "" if succeeded else "tracker connector exposes no tracker capability method"
    return CapabilityProbeResult(
        port=TRACKER_PORT,
        contract_version=contract_version,
        observed_capabilities=observed,
        succeeded=succeeded,
        detail=detail,
    )


def probe_source_host_connector(
    connector: Any | None,
    supported_capabilities: Iterable[str],
    *,
    contract_version: str = SOURCE_HOST_CONTRACT_VERSION,
    acl: ConnectorACL | None = None,
) -> CapabilityProbeResult:
    """Observe the source-host capabilities the bound connector actually provides."""
    if connector is None:
        return CapabilityProbeResult(
            port=SOURCE_HOST_PORT,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail="no source-host connector is bound",
        )
    try:
        observed = frozenset(capability for capability in supported_capabilities if _source_host_capability_available(connector, capability) and _acl_permits(acl, capability, capability_operations=_SOURCE_HOST_CAPABILITY_ACL_OPERATIONS))
    except Exception as exc:
        return CapabilityProbeResult(
            port=SOURCE_HOST_PORT,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail=f"source-host capability probe raised {type(exc).__name__}: {exc}",
        )
    succeeded = bool(observed)
    detail = "" if succeeded else "source-host connector exposes no source-host capability method"
    return CapabilityProbeResult(
        port=SOURCE_HOST_PORT,
        contract_version=contract_version,
        observed_capabilities=observed,
        succeeded=succeeded,
        detail=detail,
    )


def _connector_type_id(connector: Any) -> str:
    target = _probe_target(connector)
    raw_type = getattr(target, "connector_type", None)
    return str(getattr(raw_type, "value", raw_type) or "").strip().lower()


def _provider_connector_available(connector: Any, expected_type_id: str) -> bool:
    """Whether *connector* is the named provider connector with query/write dispatchers."""
    if _connector_type_id(connector) != expected_type_id:
        return False
    connector_type = type(_probe_target(connector))
    return _method_overridden(connector_type, "query", base_modules=_SOURCE_HOST_BASE_MODULES) and _method_overridden(
        connector_type,
        "write",
        base_modules=_SOURCE_HOST_BASE_MODULES,
    )


def _probe_provider_connector(
    connector: Any | None,
    supported_capabilities: Iterable[str],
    *,
    port: str,
    contract_version: str,
    capability_operations: Mapping[str, str],
    expected_type_id: str,
    missing_detail: str,
    acl: ConnectorACL | None = None,
) -> CapabilityProbeResult:
    if connector is None:
        return CapabilityProbeResult(
            port=port,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail=missing_detail,
        )
    try:
        available = _provider_connector_available(connector, expected_type_id)
        observed = frozenset(capability for capability in supported_capabilities if available and _acl_permits(acl, capability, capability_operations=capability_operations))
    except Exception as exc:
        return CapabilityProbeResult(
            port=port,
            contract_version=contract_version,
            observed_capabilities=frozenset(),
            succeeded=False,
            detail=f"{port.rsplit('_', 1)[-1]} capability probe raised {type(exc).__name__}: {exc}",
        )
    succeeded = bool(observed)
    return CapabilityProbeResult(
        port=port,
        contract_version=contract_version,
        observed_capabilities=observed,
        succeeded=succeeded,
        detail="" if succeeded else missing_detail,
    )


def probe_jira_tracker_connector(
    connector: Any | None,
    supported_capabilities: Iterable[str],
    *,
    contract_version: str = TRACKER_CONTRACT_VERSION,
    acl: ConnectorACL | None = None,
) -> CapabilityProbeResult:
    """Observe the tracker capabilities the Jira connector exposes."""
    return _probe_provider_connector(
        connector,
        supported_capabilities,
        port=TRACKER_PORT,
        contract_version=contract_version,
        capability_operations=_TRACKER_CAPABILITY_ACL_OPERATIONS,
        expected_type_id=JIRA_TRACKER_BINDING,
        missing_detail="Jira tracker connector is unavailable or exposes no tracker capability",
        acl=acl,
    )


def probe_gitlab_source_host_connector(
    connector: Any | None,
    supported_capabilities: Iterable[str],
    *,
    contract_version: str = SOURCE_HOST_CONTRACT_VERSION,
    acl: ConnectorACL | None = None,
) -> CapabilityProbeResult:
    """Observe the source-host capabilities the GitLab connector exposes."""
    return _probe_provider_connector(
        connector,
        supported_capabilities,
        port=SOURCE_HOST_PORT,
        contract_version=contract_version,
        capability_operations=_SOURCE_HOST_CAPABILITY_ACL_OPERATIONS,
        expected_type_id=GITLAB_SOURCE_HOST_BINDING,
        missing_detail="GitLab source-host connector is unavailable or exposes no source-host capability",
        acl=acl,
    )


def _load_capability_manifest(payload: Mapping[str, Any]) -> Any:
    import importlib

    manifest_module = importlib.import_module("farna.core.capability_manifest")
    return manifest_module.load_capability_manifest(payload)


def build_tracker_manifest(
    *,
    adapter_identity: str = BETA_TRACKER_BINDING,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    contract_version: str = TRACKER_CONTRACT_VERSION,
    adapter_digest: str | None = None,
    required_capabilities: Iterable[str] | None = None,
    optional_capabilities: Iterable[str] | None = None,
    degraded_modes: Iterable[Mapping[str, Any]] | None = None,
) -> Any:
    """Build the closed tracker manifest payload shared by adapter and configured binding."""
    required = tuple(sorted(TRACKER_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities))
    optional = tuple(sorted(() if optional_capabilities is None else optional_capabilities))
    resolved_digest = adapter_digest or binding_adapter_digest(
        port=Port.TRACKER,
        adapter_identifier=adapter_identity,
        adapter_version=adapter_version,
        contract_version=contract_version,
        required_capabilities=required,
        optional_capabilities=optional,
    )
    supported = set(required) | set(optional)
    modes = [dict(mode) for mode in (reference_degraded_modes(Port.TRACKER) if degraded_modes is None else degraded_modes)]
    supported_modes = [mode for mode in modes if mode.get("capability") not in supported]
    return _load_capability_manifest(
        binding_manifest_payload(
            Port.TRACKER,
            adapter_identifier=adapter_identity,
            adapter_version=adapter_version,
            adapter_digest=resolved_digest,
            required_capabilities=required,
            optional_capabilities=optional,
            contract_version=contract_version,
            degraded_modes=supported_modes,
        ),
    )


def build_source_host_manifest(
    *,
    adapter_identity: str = BETA_SOURCE_HOST_BINDING,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    contract_version: str = SOURCE_HOST_CONTRACT_VERSION,
    adapter_digest: str | None = None,
    required_capabilities: Iterable[str] | None = None,
    optional_capabilities: Iterable[str] | None = None,
    degraded_modes: Iterable[Mapping[str, Any]] | None = None,
) -> Any:
    """Build the closed source-host manifest payload shared by adapter and configured binding."""
    required = tuple(sorted(SOURCE_HOST_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities))
    optional = tuple(sorted(SOURCE_HOST_OPTIONAL_CAPABILITIES if optional_capabilities is None else optional_capabilities))
    resolved_digest = adapter_digest or binding_adapter_digest(
        port=Port.SOURCE_HOST,
        adapter_identifier=adapter_identity,
        adapter_version=adapter_version,
        contract_version=contract_version,
        required_capabilities=required,
        optional_capabilities=optional,
    )
    supported = set(required) | set(optional)
    modes = [dict(mode) for mode in (reference_degraded_modes(Port.SOURCE_HOST) if degraded_modes is None else degraded_modes)]
    supported_modes = [mode for mode in modes if mode.get("capability") not in supported]
    return _load_capability_manifest(
        binding_manifest_payload(
            Port.SOURCE_HOST,
            adapter_identifier=adapter_identity,
            adapter_version=adapter_version,
            adapter_digest=resolved_digest,
            required_capabilities=required,
            optional_capabilities=optional,
            contract_version=contract_version,
            degraded_modes=supported_modes,
        ),
    )


def _configured_tracker_connector(binding_identifier: str) -> Any:
    import importlib

    if binding_identifier == JIRA_TRACKER_BINDING:
        connector_class = importlib.import_module("farna.connectors.jira").JiraConnector
        return connector_class(instance="structural-probe.invalid", creds={"token": STRUCTURAL_PROBE_CREDENTIAL})
    connector_class = importlib.import_module("farna.connectors.linear").LinearConnector
    return connector_class(token=STRUCTURAL_PROBE_CREDENTIAL)


def _configured_source_host_connector(binding_identifier: str) -> Any:
    import importlib

    if binding_identifier == GITLAB_SOURCE_HOST_BINDING:
        connector_class = importlib.import_module("farna.connectors.gitlab").GitLabConnector
        return connector_class(token=STRUCTURAL_PROBE_CREDENTIAL)
    connector_class = importlib.import_module("farna.connectors.github").GitHubConnector
    return connector_class(token=STRUCTURAL_PROBE_CREDENTIAL)


def _normalized_connector_type(connector_type_id: object) -> str:
    if not isinstance(connector_type_id, str):
        return ""
    return connector_type_id.strip().lower()


def probe_satisfies_required_capabilities(
    probe: CapabilityProbeResult,
    required_capabilities: Iterable[str],
) -> bool:
    """Whether a successful probe observed every required capability."""
    return probe.succeeded and set(required_capabilities) <= set(probe.observed_capabilities)


def build_configured_tracker_binding(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None = None,
) -> ConfiguredSlotBinding | None:
    """Build the eligible configured tracker binding for a connector type, or None."""
    binding_identifier = _normalized_connector_type(connector_type_id)
    if binding_identifier not in TRACKER_BINDING_IDENTIFIERS:
        return None
    manifest = build_tracker_manifest(
        adapter_identity=binding_identifier,
        degraded_modes=named_binding_degraded_modes(Port.TRACKER, binding_identifier),
    )
    acl = connector_acl_for_surface(binding_identifier, connector_surface)
    connector = _configured_tracker_connector(binding_identifier)
    if binding_identifier == JIRA_TRACKER_BINDING:
        probe = probe_jira_tracker_connector(
            connector,
            manifest.supported_capabilities,
            contract_version=manifest.contract_version,
            acl=acl,
        )
    else:
        probe = probe_tracker_connector(
            connector,
            manifest.supported_capabilities,
            contract_version=manifest.contract_version,
            acl=acl,
        )
    if not probe_satisfies_required_capabilities(probe, TRACKER_REQUIRED_CAPABILITIES):
        return None
    return ConfiguredSlotBinding(manifest, probe)


def build_configured_source_host_binding(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None = None,
) -> ConfiguredSlotBinding | None:
    """Build the eligible configured source-host binding for a connector type, or None."""
    binding_identifier = _normalized_connector_type(connector_type_id)
    if binding_identifier not in SOURCE_HOST_BINDING_IDENTIFIERS:
        return None
    manifest = build_source_host_manifest(
        adapter_identity=binding_identifier,
        degraded_modes=named_binding_degraded_modes(Port.SOURCE_HOST, binding_identifier),
    )
    acl = connector_acl_for_surface(binding_identifier, connector_surface)
    connector = _configured_source_host_connector(binding_identifier)
    if binding_identifier == GITLAB_SOURCE_HOST_BINDING:
        probe = probe_gitlab_source_host_connector(
            connector,
            manifest.supported_capabilities,
            contract_version=manifest.contract_version,
            acl=acl,
        )
    else:
        probe = probe_source_host_connector(
            connector,
            manifest.supported_capabilities,
            contract_version=manifest.contract_version,
            acl=acl,
        )
    if not probe_satisfies_required_capabilities(probe, SOURCE_HOST_REQUIRED_CAPABILITIES):
        return None
    return ConfiguredSlotBinding(manifest, probe)


__all__ = [
    "SOURCE_HOST_CONTRACT_VERSION",
    "SOURCE_HOST_PORT",
    "TRACKER_CONTRACT_VERSION",
    "TRACKER_PORT",
    "ConfiguredSlotBinding",
    "build_configured_source_host_binding",
    "build_configured_tracker_binding",
    "build_source_host_manifest",
    "build_tracker_manifest",
    "connector_acl_for_surface",
    "probe_gitlab_source_host_connector",
    "probe_jira_tracker_connector",
    "probe_satisfies_required_capabilities",
    "probe_source_host_connector",
    "probe_tracker_connector",
    "tracker_lists_work_items",
]
