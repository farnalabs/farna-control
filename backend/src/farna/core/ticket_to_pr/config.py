"""Trigger configuration for the governed ticket-to-PR delivery (TRK-02/TRK-03).

A tracker ``webhook`` trigger opts in to the governed ticket-to-PR loop by
carrying a ``ticket_to_pr`` block in ``config_json``::

    "ticket_to_pr": {
        "repository": "owner/repo",
        "base_branch": "main",
        "tracker_connector_instance_id": "<linear connector uuid>",
        "source_host_connector_instance_id": "<github connector uuid>"
    }

``repository`` and both connector instance ids are required; ``base_branch``
defaults to ``main``. A malformed block fails with a named error rather than
silently skipping the governed delivery.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.ticket_to_pr.service import TicketToPrInputError

DEFAULT_TICKET_TO_PR_BASE_BRANCH = "main"
_TRIGGER_CONFIG_INVALID_ERROR = "ticket_to_pr.trigger_config_invalid"


@dataclass(frozen=True, slots=True)
class TicketToPrTriggerConfig:
    """Validated ``config_json.ticket_to_pr`` block for one tracker trigger."""

    repository: str
    base_branch: str
    tracker_connector_instance_id: uuid.UUID
    source_host_connector_instance_id: uuid.UUID


def _required_text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TicketToPrInputError(
            f"ticket_to_pr trigger config requires a non-empty string {key!r}",
            error_code=_TRIGGER_CONFIG_INVALID_ERROR,
        )
    return value.strip()


def _required_uuid(raw: Mapping[str, Any], key: str) -> uuid.UUID:
    value = raw.get(key)
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        raise TicketToPrInputError(
            f"ticket_to_pr trigger config requires a UUID {key!r}",
            error_code=_TRIGGER_CONFIG_INVALID_ERROR,
        )
    try:
        return uuid.UUID(value.strip())
    except ValueError as exc:
        raise TicketToPrInputError(
            f"ticket_to_pr trigger config {key!r} is not a valid UUID",
            error_code=_TRIGGER_CONFIG_INVALID_ERROR,
        ) from exc


def parse_ticket_to_pr_trigger_config(raw: Any) -> TicketToPrTriggerConfig:
    """Validate and return the ``ticket_to_pr`` trigger config block."""
    if not isinstance(raw, Mapping):
        raise TicketToPrInputError(
            "ticket_to_pr trigger config must be an object",
            error_code=_TRIGGER_CONFIG_INVALID_ERROR,
        )
    base_branch = raw.get("base_branch", DEFAULT_TICKET_TO_PR_BASE_BRANCH)
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise TicketToPrInputError(
            "ticket_to_pr trigger config base_branch must be a non-empty string",
            error_code=_TRIGGER_CONFIG_INVALID_ERROR,
        )
    return TicketToPrTriggerConfig(
        repository=_required_text(raw, "repository"),
        base_branch=base_branch.strip(),
        tracker_connector_instance_id=_required_uuid(raw, "tracker_connector_instance_id"),
        source_host_connector_instance_id=_required_uuid(raw, "source_host_connector_instance_id"),
    )


__all__ = [
    "DEFAULT_TICKET_TO_PR_BASE_BRANCH",
    "TicketToPrTriggerConfig",
    "parse_ticket_to_pr_trigger_config",
]
