"""Tracker port adapter over the ticket-tracker connector surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.tracker import (
    CAPABILITY_TICKET_LINK,
    CAPABILITY_TICKET_READ,
    CAPABILITY_TICKET_WRITE,
    TRACKER_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_TRACKER_BINDING,
    REFERENCE_ADAPTER_VERSION,
    binding_adapter_digest,
    binding_manifest_payload,
    reference_degraded_modes,
)

TRACKER_PORT = "tracker"
TRACKER_CONTRACT_VERSION = "1.0"

_BASE_MODULES: frozenset[str] = frozenset({"farna.connectors.base", "farna.connectors.ticket_tracker.base"})


class TrackerAdapterError(RuntimeError):
    """Named fail-closed error for tracker adapter operations."""

    error_code: str = "tracker.adapter_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        if error_code is not None:
            self.error_code = error_code
        super().__init__(message)


class TrackerInputError(TrackerAdapterError):
    """Raised when a tracker operation receives invalid input."""

    error_code = "tracker.invalid_input"


class TrackerConnectorUnboundError(TrackerAdapterError):
    """Raised when an operation is attempted with no tracker connector bound."""

    error_code = "tracker.connector_unbound"


class TrackerAdapter:
    """Adapts a ticket-tracker connector to the tracker port contract."""

    __all__ = ["manifest", "probe", "read_ticket", "write_ticket", "link_ticket", "list_work_items"]  # noqa: RUF012

    def __init__(
        self,
        connector: Any | None = None,
        *,
        adapter_identity: str = BETA_TRACKER_BINDING,
        contract_version: str = TRACKER_CONTRACT_VERSION,
        adapter_version: str = REFERENCE_ADAPTER_VERSION,
        adapter_digest: str | None = None,
        required_capabilities: Iterable[str] | None = None,
        optional_capabilities: Iterable[str] | None = None,
        degraded_modes: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._connector = connector
        self._adapter_identity = adapter_identity
        self._contract_version = contract_version
        self._adapter_version = adapter_version
        self._required_capabilities = tuple(sorted(TRACKER_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities))
        self._optional_capabilities = tuple(sorted(() if optional_capabilities is None else optional_capabilities))
        self._adapter_digest = (
            adapter_digest
            if adapter_digest is not None
            else binding_adapter_digest(
                port=Port.TRACKER,
                adapter_identifier=adapter_identity,
                adapter_version=adapter_version,
                contract_version=contract_version,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
            )
        )
        self._degraded_modes = tuple(dict(mode) for mode in (reference_degraded_modes(Port.TRACKER) if degraded_modes is None else degraded_modes))

    @property
    def adapter_identity(self) -> str:
        """Stable adapter identifier for this binding."""
        return self._adapter_identity

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this tracker binding."""
        supported = set(self._required_capabilities) | set(self._optional_capabilities)
        degraded_modes = [mode for mode in self._degraded_modes if mode.get("capability") not in supported]
        return load_capability_manifest(
            binding_manifest_payload(
                Port.TRACKER,
                adapter_identifier=self._adapter_identity,
                adapter_version=self._adapter_version,
                adapter_digest=self._adapter_digest,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
                contract_version=self._contract_version,
                degraded_modes=degraded_modes,
            ),
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the tracker capabilities the bound connector actually provides."""
        manifest = self.manifest()
        if self._connector is None:
            return CapabilityProbeResult(
                port=TRACKER_PORT,
                contract_version=self._contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail="no tracker connector is bound",
            )
        try:
            observed = frozenset(capability for capability in manifest.supported_capabilities if _capability_available(self._connector, capability))
        except Exception as exc:
            return CapabilityProbeResult(
                port=TRACKER_PORT,
                contract_version=self._contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail=f"tracker capability probe raised {type(exc).__name__}: {exc}",
            )
        succeeded = bool(observed)
        detail = "" if succeeded else "tracker connector exposes no tracker capability method"
        return CapabilityProbeResult(
            port=TRACKER_PORT,
            contract_version=self._contract_version,
            observed_capabilities=observed,
            succeeded=succeeded,
            detail=detail,
        )

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        """Read one work item by reference through the bound tracker connector."""
        if not isinstance(issue_ref, str) or not issue_ref.strip():
            raise TrackerInputError("tracker.read_ticket requires a non-empty issue reference")

        async def _read(connector: Any) -> dict[str, Any]:
            resolver = getattr(connector, "resolve", None)
            if callable(resolver):
                return dict(await resolver(issue_ref))
            getter = getattr(connector, "get_ticket", None)
            if not callable(getter):
                raise TrackerAdapterError(
                    "tracker connector implements neither resolve nor get_ticket",
                    error_code="tracker.capability_unavailable",
                )
            ticket = await getter(issue_ref)
            return {
                "id": getattr(ticket, "id", None),
                "identifier": getattr(ticket, "id", None),
                "title": getattr(ticket, "title", None),
                "status": getattr(ticket, "status", None),
                "assignee": getattr(ticket, "assignee", None),
                "link": getattr(ticket, "url", None),
                "updated_at": getattr(ticket, "updated_at", None),
            }

        return cast("dict[str, Any]", await self._invoke("read_ticket", _read))

    async def write_ticket(
        self,
        issue_ref: str,
        *,
        status: str | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """Perform a scoped tracker write (status update and/or comment)."""
        if not isinstance(issue_ref, str) or not issue_ref.strip():
            raise TrackerInputError("tracker.write_ticket requires a non-empty issue reference")
        if status is None and comment is None:
            raise TrackerInputError("tracker.write_ticket requires a status or a comment")
        result: dict[str, Any] = {}
        if status is not None:
            if not status.strip():
                raise TrackerInputError("tracker.write_ticket status must not be blank")

            async def _update_status(connector: Any) -> Any:
                updater = getattr(connector, "update_status", None)
                if not callable(updater):
                    raise TrackerAdapterError("tracker connector does not implement update_status", error_code="tracker.capability_unavailable")
                return await updater(issue_ref, status)

            result["status_update"] = await self._invoke("write_ticket", _update_status)
        if comment is not None:
            if not comment.strip():
                raise TrackerInputError("tracker.write_ticket comment must not be blank")

            async def _comment(connector: Any) -> Any:
                commenter = getattr(connector, "comment", None)
                if not callable(commenter):
                    raise TrackerAdapterError("tracker connector does not implement comment", error_code="tracker.capability_unavailable")
                return await commenter(issue_ref, comment)

            result["comment"] = await self._invoke("write_ticket", _comment)
        return result

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        """Record pull-request linkage on the work item through the bound tracker."""
        if not isinstance(issue_ref, str) or not issue_ref.strip():
            raise TrackerInputError("tracker.link_ticket requires a non-empty issue reference")
        if not isinstance(pull_request_url, str) or not pull_request_url.strip():
            raise TrackerInputError("tracker.link_ticket requires a non-empty pull request URL")

        async def _link(connector: Any) -> dict[str, Any]:
            commenter = getattr(connector, "comment", None)
            if not callable(commenter):
                raise TrackerAdapterError("tracker connector does not implement comment", error_code="tracker.capability_unavailable")
            recorded = await commenter(issue_ref, f"Linked pull request: {pull_request_url}")
            payload = dict(recorded) if isinstance(recorded, Mapping) else {"result": recorded}
            payload["pull_request_url"] = pull_request_url
            return payload

        return cast("dict[str, Any]", await self._invoke("link_ticket", _link))

    async def list_work_items(self, limit: int = 20) -> list[Any]:
        """List work items when the bound tracker connector supports listing."""
        if limit < 1:
            raise TrackerInputError("tracker.list_work_items limit must be at least 1")
        connector = self._connector
        if connector is None:
            raise TrackerConnectorUnboundError("tracker.list_work_items requires a bound tracker connector")
        lister = getattr(connector, "list_tickets", None)
        if not callable(lister) or not _method_overridden(type(connector), "list_tickets"):
            raise TrackerAdapterError("tracker binding does not provide work_item.list", error_code="tracker.capability_unavailable")

        async def _list(_connector: Any) -> list[Any]:
            items = await lister()
            return list(items)[:limit]

        return cast("list[Any]", await self._invoke("list_work_items", _list))

    async def _invoke(self, operation: str, call: Callable[[Any], Awaitable[Any]]) -> Any:
        connector = self._connector
        if connector is None:
            raise TrackerConnectorUnboundError(f"tracker {operation} requires a bound tracker connector")
        try:
            return await call(connector)
        except TrackerAdapterError:
            raise
        except TimeoutError as exc:
            raise TrackerAdapterError(f"tracker {operation} timed out: {exc}", error_code="tracker.operation_timeout") from exc
        except ConnectionError as exc:
            raise TrackerAdapterError(f"tracker {operation} mediator unavailable: {exc}", error_code="tracker.unavailable_mediator") from exc
        except Exception as exc:
            raise TrackerAdapterError(f"tracker {operation} failed: {type(exc).__name__}: {exc}", error_code="tracker.adapter_exception") from exc


def _capability_available(connector: Any, capability: str) -> bool:
    connector_type = type(connector)
    if capability == CAPABILITY_TICKET_READ:
        return _method_overridden(connector_type, "resolve") or _method_overridden(connector_type, "get_ticket")
    if capability == CAPABILITY_TICKET_WRITE:
        return _method_overridden(connector_type, "update_status") or _supports_comment(connector)
    if capability == CAPABILITY_TICKET_LINK:
        return _supports_comment(connector)
    return _method_overridden(connector_type, "list_tickets")


def _supports_comment(connector: Any) -> bool:
    connector_type = type(connector)
    return _method_overridden(connector_type, "comment") or _method_overridden(connector_type, "_post_comment")


def _method_overridden(connector_type: type[Any], method_name: str) -> bool:
    for klass in connector_type.__mro__:
        if method_name in klass.__dict__:
            if klass.__module__ in _BASE_MODULES:
                return False
            return callable(getattr(connector_type, method_name, None))
    return False


__all__ = [
    "TRACKER_CONTRACT_VERSION",
    "TRACKER_PORT",
    "TrackerAdapter",
    "TrackerAdapterError",
    "TrackerConnectorUnboundError",
    "TrackerInputError",
]
