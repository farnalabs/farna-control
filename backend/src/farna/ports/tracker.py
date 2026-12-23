"""Capability names and required sets for the tracker port contract."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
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

    read_ticket: Callable[[str], Awaitable[dict[str, Any]]]
    link_ticket: Callable[[str, str], Awaitable[dict[str, Any]]]


__all__ = [
    "CAPABILITY_TICKET_LINK",
    "CAPABILITY_TICKET_READ",
    "CAPABILITY_TICKET_WRITE",
    "CAPABILITY_WORK_ITEM_LIST",
    "TRACKER_OPTIONAL_CAPABILITIES",
    "TRACKER_REQUIRED_CAPABILITIES",
    "TrackerPort",
]
