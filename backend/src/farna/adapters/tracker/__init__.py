"""Tracker port adapter over the ticket-tracker connector surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from farna._types import _DICT_STR_ANY
from farna.core.capability_manifest import CapabilityManifest
from farna.port_adapter_base import PortAdapterBase
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.tracker import TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import (
    BETA_TRACKER_BINDING,
    REFERENCE_ADAPTER_VERSION,
)
from farna.tracker_source_host_bindings import (
    TRACKER_CONTRACT_VERSION,
    TRACKER_PORT,
    build_tracker_manifest,
    probe_tracker_connector,
    tracker_lists_work_items,
)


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


_CAPABILITY_UNAVAILABLE_ERROR = "tracker.capability_unavailable"


def _ticket_link_body(pull_request_url: str) -> str:
    return f"Linked pull request: {pull_request_url}"


def _find_link_comment(
    comments: Any,
    accepted_bodies: set[str],
    pull_request_url: str,
) -> dict[str, Any] | None:
    for comment in comments or ():
        if not isinstance(comment, Mapping):
            continue
        body = comment.get("body")
        if not isinstance(body, str) or body.strip() not in accepted_bodies:
            continue
        comment_id = comment.get("id")
        return {
            "comment_id": comment_id,
            "id": comment_id,
            "body": body,
            "pull_request_url": pull_request_url,
        }
    return None


class TrackerAdapter(PortAdapterBase):
    """Adapts a ticket-tracker connector to the tracker port contract."""

    __all__ = ["manifest", "probe", "read_ticket", "write_ticket", "link_ticket", "find_ticket_link", "list_work_items"]  # noqa: RUF012 - closed capability name list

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
        allowed_operations: object = None,
        visibility: str = "org",
        connector_type_id: str | None = None,
    ) -> None:
        super().__init__(
            connector,
            port=Port.TRACKER,
            adapter_identity=adapter_identity,
            contract_version=contract_version,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
            required_capabilities=TRACKER_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities,
            optional_capabilities=() if optional_capabilities is None else optional_capabilities,
            degraded_modes=degraded_modes,
            allowed_operations=allowed_operations,
            visibility=visibility,
            connector_type_id=connector_type_id,
        )

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this tracker binding."""
        return cast(
            "CapabilityManifest",
            build_tracker_manifest(
                adapter_identity=self._adapter_identity,
                adapter_version=self._adapter_version,
                contract_version=self._contract_version,
                adapter_digest=self._adapter_digest,
                required_capabilities=self._required_capabilities,
                optional_capabilities=self._optional_capabilities,
                degraded_modes=self._degraded_modes,
            ),
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the tracker capabilities the bound connector actually provides."""
        manifest = self.manifest()
        return probe_tracker_connector(
            self._connector,
            manifest.supported_capabilities,
            contract_version=self._contract_version,
            acl=self._acl,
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
                    error_code=_CAPABILITY_UNAVAILABLE_ERROR,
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

        return cast(_DICT_STR_ANY, await self._invoke("read_ticket", _read, acl_operation="read"))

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
            result["status_update"] = await self._write_status(issue_ref, status)
        if comment is not None:
            result["comment"] = await self._write_comment(issue_ref, comment)
        return result

    async def _write_status(self, issue_ref: str, status: str) -> Any:
        if not status.strip():
            raise TrackerInputError("tracker.write_ticket status must not be blank")

        async def _update_status(connector: Any) -> Any:
            updater = getattr(connector, "update_status", None)
            if not callable(updater):
                raise TrackerAdapterError("tracker connector does not implement update_status", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            return await updater(issue_ref, status)

        return await self._invoke("write_ticket", _update_status, acl_operation="write")

    async def _write_comment(self, issue_ref: str, comment: str) -> Any:
        if not comment.strip():
            raise TrackerInputError("tracker.write_ticket comment must not be blank")

        async def _comment(connector: Any) -> Any:
            commenter = getattr(connector, "comment", None)
            if not callable(commenter):
                raise TrackerAdapterError("tracker connector does not implement comment", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            return await commenter(issue_ref, comment)

        return await self._invoke("write_ticket", _comment, acl_operation="write")

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        """Record pull-request linkage on the work item through the bound tracker."""
        if not isinstance(issue_ref, str) or not issue_ref.strip():
            raise TrackerInputError("tracker.link_ticket requires a non-empty issue reference")
        if not isinstance(pull_request_url, str) or not pull_request_url.strip():
            raise TrackerInputError("tracker.link_ticket requires a non-empty pull request URL")

        async def _link(connector: Any) -> dict[str, Any]:
            commenter = getattr(connector, "comment", None)
            if not callable(commenter):
                raise TrackerAdapterError("tracker connector does not implement comment", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            recorded = await commenter(issue_ref, _ticket_link_body(pull_request_url))
            payload = dict(recorded) if isinstance(recorded, Mapping) else {"result": recorded}
            payload["pull_request_url"] = pull_request_url
            return payload

        return cast(_DICT_STR_ANY, await self._invoke("link_ticket", _link, acl_operation="write"))

    async def find_ticket_link(self, issue_ref: str, pull_request_url: str) -> dict[str, Any] | None:
        """Find an existing linkage comment for *pull_request_url*, or ``None``."""
        if not isinstance(issue_ref, str) or not issue_ref.strip():
            raise TrackerInputError("tracker.find_ticket_link requires a non-empty issue reference")
        if not isinstance(pull_request_url, str) or not pull_request_url.strip():
            raise TrackerInputError("tracker.find_ticket_link requires a non-empty pull request URL")

        async def _find(connector: Any) -> dict[str, Any] | None:
            reader = getattr(connector, "get_comments", None)
            if not callable(reader):
                raise TrackerAdapterError("tracker connector does not implement get_comments", error_code=_CAPABILITY_UNAVAILABLE_ERROR)
            comments = await reader(issue_ref)
            expected_body = _ticket_link_body(pull_request_url)
            prefix = getattr(connector, "COMMENT_PREFIX", "")
            accepted_bodies = {expected_body, f"{prefix}{expected_body}"}
            return _find_link_comment(comments, accepted_bodies, pull_request_url)

        return cast("dict[str, Any] | None", await self._invoke("find_ticket_link", _find, acl_operation="read"))

    async def list_work_items(self, limit: int = 20) -> list[Any]:
        """List work items when the bound tracker connector supports listing."""
        if limit < 1:
            raise TrackerInputError("tracker.list_work_items limit must be at least 1")
        connector = self._connector
        if connector is None:
            raise TrackerConnectorUnboundError("tracker.list_work_items requires a bound tracker connector")
        lister = getattr(connector, "list_tickets", None)
        if not callable(lister) or not tracker_lists_work_items(connector):
            raise TrackerAdapterError("tracker binding does not provide work_item.list", error_code=_CAPABILITY_UNAVAILABLE_ERROR)

        async def _list(_connector: Any) -> list[Any]:
            items = await lister()
            return list(items)[:limit]

        return cast("list[Any]", await self._invoke("list_work_items", _list, acl_operation="read"))

    async def _invoke(self, operation: str, call: Callable[[Any], Awaitable[Any]], *, acl_operation: str) -> Any:
        connector = self._connector
        if connector is None:
            raise TrackerConnectorUnboundError(f"tracker {operation} requires a bound tracker connector")
        self._acl.check(acl_operation)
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


__all__ = [
    "TRACKER_CONTRACT_VERSION",
    "TRACKER_PORT",
    "TrackerAdapter",
    "TrackerAdapterError",
    "TrackerConnectorUnboundError",
    "TrackerInputError",
]
