"""Audit recording for denied egress broker tokens."""

from __future__ import annotations

import uuid
from typing import Any

from farna.core.egress_broker import EGRESS_TOKEN_DENIED_EVENT_TYPE, EgressTokenDenial
from farna.util.uuid import coerce_uuid

__all__ = ["record_egress_token_denial_audit"]


async def record_egress_token_denial_audit(
    denial: EgressTokenDenial,
    *,
    session_factory: Any,
    org_id: str | uuid.UUID | None = None,
    resource_id: str | uuid.UUID | None = None,
) -> bool:
    """Append a safe audit event for a denied broker token, never its raw value."""
    if session_factory is None:
        return False
    org_uuid = coerce_uuid(org_id if org_id is not None else denial.org_id)
    if org_uuid is None:
        return False
    run_uuid = coerce_uuid(resource_id if resource_id is not None else denial.expected_run_id)
    payload: dict[str, Any] = {
        "reason": denial.reason,
        "token_hash": denial.token_hash,
        "expected_run_id": denial.expected_run_id,
        "expected_audience": denial.expected_audience,
        "presented_run_id": denial.presented_run_id,
        "presented_audience": denial.presented_audience,
        "occurred_at": denial.occurred_at.isoformat(),
    }
    from farna.core.audit_logger.background import append_background_audit_event

    return await append_background_audit_event(
        session_factory,
        org_id=org_uuid,
        event_type=EGRESS_TOKEN_DENIED_EVENT_TYPE,
        resource_type="run",
        resource_id=run_uuid,
        actor_source="egress_broker",
        payload_json=payload,
        log_key="egress_broker.denial_audit_failed",
    )
