"""Capability names and required sets for the tracker port contract."""

from __future__ import annotations

from typing import Any, Protocol

CAPABILITY_TICKET_LINK = "ticket.link"
CAPABILITY_TICKET_READ = "ticket.read"
CAPABILITY_TICKET_WRITE = "ticket.write"
CAPABILITY_WORK_ITEM_LIST = "work_item.list"

TRACKER_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_TICKET_LINK,
        CAPABILITY_TICKET_READ,
        CAPABILITY_TICKET_WRITE,
    }
)

TRACKER_OPTIONAL_CAPABILITIES: frozenset[str] = frozenset({CAPABILITY_WORK_ITEM_LIST})


class TrackerPort(Protocol):
    """The tracker operations the governed ticket-to-PR loop consumes."""

    async def read_ticket(self, issue_ref: str) -> dict[str, Any]:
        """Read one work item by canonical reference."""
        ...

    async def link_ticket(self, issue_ref: str, pull_request_url: str) -> dict[str, Any]:
        """Record pull-request linkage on the work item."""
        ...

    async def find_ticket_link(self, issue_ref: str, pull_request_url: str) -> dict[str, Any] | None:
        """Find an already-recorded linkage of *pull_request_url* on the work item, or ``None``."""
        ...


__all__ = [
    "CAPABILITY_TICKET_LINK",
    "CAPABILITY_TICKET_READ",
    "CAPABILITY_TICKET_WRITE",
    "CAPABILITY_WORK_ITEM_LIST",
    "TRACKER_OPTIONAL_CAPABILITIES",
    "TRACKER_REQUIRED_CAPABILITIES",
    "TrackerPort",
]
