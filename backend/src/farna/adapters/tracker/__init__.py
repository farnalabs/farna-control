"""Tracker port adapter over the ticket-tracker connector surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from farna._types import _DICT_STR_ANY
from farna.connectors.base import ConnectorPayload, ConnectorQuery
from farna.connectors.ticket_tracker.base import TicketTrackerBase
from farna.core.capability_manifest import CapabilityManifest
from farna.port_adapter_base import PortAdapterBase
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.ports.tracker import TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import (
    BETA_TRACKER_BINDING,
    JIRA_TRACKER_BINDING,
    REFERENCE_ADAPTER_VERSION,
    named_binding_degraded_modes,
)
from farna.tracker_source_host_bindings import (
    TRACKER_CONTRACT_VERSION,
    TRACKER_PORT,
    build_tracker_manifest,
    probe_jira_tracker_connector,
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


_COMMENT_PREFIX = TicketTrackerBase.COMMENT_PREFIX


def _ticket_link_body(pull_request_url: str) -> str:
    return f"Linked pull request: {pull_request_url}"


def _prefixed_comment_body(body: str) -> str:
    stripped = body.strip()
    if stripped.startswith(_COMMENT_PREFIX):
        return stripped
    return f"{_COMMENT_PREFIX}{stripped}"


def _accepted_ticket_link_bodies(pull_request_url: str) -> set[str]:
    expected_body = _ticket_link_body(pull_request_url)
    return {expected_body, f"{_COMMENT_PREFIX}{expected_body}"}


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
            prefix = getattr(connector, "COMMENT_PREFIX", "")
            expected_body = _ticket_link_body(pull_request_url)
            accepted_bodies = {expected_body, f"{prefix}{expected_body}"} if prefix else {expected_body}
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


def _jira_assignee_name(assignee: Any) -> str | None:
    if not isinstance(assignee, Mapping):
        return None
    for key in ("displayName", "display_name", "emailAddress"):
        raw = assignee.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw
    return None


def _jira_select_transition(records: Iterable[Any], status: str) -> Mapping[str, Any] | None:
    target = status.strip().lower()
    for raw in records:
        if not isinstance(raw, Mapping):
            continue
        names: list[str] = []
        raw_name = raw.get("name")
        if isinstance(raw_name, str):
            names.append(raw_name)
        to_block = raw.get("to")
        if isinstance(to_block, Mapping) and isinstance(to_block.get("name"), str):
            names.append(str(to_block["name"]))
        if any(name.strip().lower() == target for name in names):
            return raw
    return None


def _jira_require_text(value: str, message: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise TrackerInputError(message)


class JiraTrackerAdapter(TrackerAdapter):
    """Adapts the existing JiraConnector to the closed tracker port contract."""

    __all__ = [  # noqa: RUF012 - closed capability name list
        "manifest",
        "probe",
        "read_ticket",
        "write_ticket",
        "link_ticket",
        "find_ticket_link",
    ]

    def __init__(
        self,
        connector: Any | None = None,
        *,
        adapter_identity: str = JIRA_TRACKER_BINDING,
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
        resolved_degraded = named_binding_degraded_modes(Port.TRACKER, adapter_identity) if degraded_modes is None else degraded_modes
        super().__init__(
            connector,
            adapter_identity=adapter_identity,
            contract_version=contract_version,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
            required_capabilities=TRACKER_REQUIRED_CAPABILITIES if required_capabilities is None else required_capabilities,
            optional_capabilities=() if optional_capabilities is None else optional_capabilities,
            degraded_modes=resolved_degraded,
            allowed_operations=allowed_operations,
            visibility=visibility,
            connector_type_id=connector_type_id,
        )

    def probe(self) -> CapabilityProbeResult:
        """Observe the tracker capabilities the bound Jira connector provides."""
        manifest = self.manifest()
        return probe_jira_tracker_connector(
            self._connector,
            manifest.supported_capabilities,
            contract_version=self._contract_version,
            acl=self._acl,
        )

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        """Read one Jira issue and project its observed fields."""
        _jira_require_text(issue_ref, "tracker.read_ticket requires a non-empty issue reference")

        async def _read(connector: Any) -> dict[str, Any]:
            result = await connector.query(ConnectorQuery(resource="issue", filters={"issue_key": issue_ref}))
            records = list(result.records)
            if not records:
                raise TrackerAdapterError("Jira issue query returned no record", error_code="tracker.empty_result")
            raw = records[0]
            if not isinstance(raw, Mapping):
                raise TrackerAdapterError("Jira issue query returned a non-mapping record", error_code="tracker.empty_result")
            fields = raw.get("fields")
            field_map = fields if isinstance(fields, Mapping) else {}
            status = field_map.get("status")
            status_map = status if isinstance(status, Mapping) else {}
            return {
                "id": raw.get("id"),
                "identifier": raw.get("key") or issue_ref,
                "title": field_map.get("summary"),
                "status": status_map.get("name"),
                "assignee": _jira_assignee_name(field_map.get("assignee")),
                "link": raw.get("self"),
                "updated_at": field_map.get("updated"),
            }

        return cast(_DICT_STR_ANY, await self._invoke("read_ticket", _read, acl_operation="read"))

    async def write_ticket(
        self,
        issue_ref: str,
        *,
        status: str | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """Perform a scoped Jira write (transition and/or comment)."""
        _jira_require_text(issue_ref, "tracker.write_ticket requires a non-empty issue reference")
        if status is None and comment is None:
            raise TrackerInputError("tracker.write_ticket requires a status or a comment")
        result: dict[str, Any] = {}
        if status is not None:
            result["status_update"] = await self._write_status(issue_ref, status)
        if comment is not None:
            result["comment"] = await self._write_comment(issue_ref, comment)
        return result

    async def _write_status(self, issue_ref: str, status: str) -> dict[str, Any]:
        _jira_require_text(status, "tracker.write_ticket status must not be blank")

        async def _transition(connector: Any) -> dict[str, Any]:
            queried = await connector.query(ConnectorQuery(resource="transitions", filters={"issue_key": issue_ref}))
            transition = _jira_select_transition(queried.records, status)
            if transition is None:
                raise TrackerAdapterError(
                    f"Jira issue {issue_ref} has no transition to status {status!r}",
                    error_code="tracker.transition_not_found",
                )
            transition_id = transition.get("id")
            if transition_id is None or not str(transition_id).strip():
                raise TrackerAdapterError("Jira transition is missing an id", error_code="tracker.transition_invalid")
            written = await connector.write(
                ConnectorPayload(
                    resource="transition",
                    data={"issue_key": issue_ref, "transition_id": str(transition_id)},
                ),
            )
            payload = dict(written) if isinstance(written, Mapping) else {}
            return {
                "issue_key": payload.get("issue_key", issue_ref),
                "transition_id": str(transition_id),
                "status": status,
                "transitioned": payload.get("transitioned"),
            }

        return cast(_DICT_STR_ANY, await self._invoke("write_ticket", _transition, acl_operation="write"))

    async def _write_comment(self, issue_ref: str, comment: str) -> dict[str, Any]:
        _jira_require_text(comment, "tracker.write_ticket comment must not be blank")
        body = _prefixed_comment_body(comment)

        async def _comment(connector: Any) -> dict[str, Any]:
            recorded = await connector.write(
                ConnectorPayload(resource="issue_comment", data={"issue_key": issue_ref, "body": body}),
            )
            return dict(recorded) if isinstance(recorded, Mapping) else {"result": recorded}

        return cast(_DICT_STR_ANY, await self._invoke("write_ticket", _comment, acl_operation="write"))

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        """Record pull-request linkage as a prefixed Jira issue comment."""
        _jira_require_text(issue_ref, "tracker.link_ticket requires a non-empty issue reference")
        _jira_require_text(pull_request_url, "tracker.link_ticket requires a non-empty pull request URL")
        body = _prefixed_comment_body(_ticket_link_body(pull_request_url))

        async def _link(connector: Any) -> dict[str, Any]:
            recorded = await connector.write(
                ConnectorPayload(resource="issue_comment", data={"issue_key": issue_ref, "body": body}),
            )
            payload = dict(recorded) if isinstance(recorded, Mapping) else {"result": recorded}
            payload["pull_request_url"] = pull_request_url
            return payload

        return cast(_DICT_STR_ANY, await self._invoke("link_ticket", _link, acl_operation="write"))

    async def find_ticket_link(self, issue_ref: str, pull_request_url: str) -> dict[str, Any] | None:
        """Find an existing Jira linkage comment for *pull_request_url*, or ``None``."""
        _jira_require_text(issue_ref, "tracker.find_ticket_link requires a non-empty issue reference")
        _jira_require_text(pull_request_url, "tracker.find_ticket_link requires a non-empty pull request URL")

        async def _find(connector: Any) -> dict[str, Any] | None:
            accepted = _accepted_ticket_link_bodies(pull_request_url)
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                result = await connector.query(
                    ConnectorQuery(resource="issue_comments", filters={"issue_key": issue_ref}, cursor=cursor),
                )
                found = _find_link_comment(result.records, accepted, pull_request_url)
                if found is not None:
                    return found
                next_cursor = result.next_cursor
                if not next_cursor:
                    return None
                if next_cursor in seen_cursors:
                    raise TrackerAdapterError(
                        f"Jira comment pagination repeated cursor {next_cursor!r}",
                        error_code="tracker.pagination_stalled",
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        return cast("dict[str, Any] | None", await self._invoke("find_ticket_link", _find, acl_operation="read"))


__all__ = [
    "TRACKER_CONTRACT_VERSION",
    "TRACKER_PORT",
    "JiraTrackerAdapter",
    "TrackerAdapter",
    "TrackerAdapterError",
    "TrackerConnectorUnboundError",
    "TrackerInputError",
]
