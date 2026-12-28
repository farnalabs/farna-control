from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, cast

from farna.connectors.credential_issuance import AgentIdentity
from farna.util.uuid import coerce_uuid

_log = logging.getLogger(__name__)

CREDENTIAL_MINTED_EVENT = "credential.minted"
CREDENTIAL_REVOKED_EVENT = "credential.revoked"


def credential_audit_payload(
    *,
    identity: AgentIdentity,
    run_id: str | None,
    credential_class: str,
    issuer: str,
    scopes: Mapping[str, Any],
    expires_at: datetime | None,
    ttl_seconds: int | None = None,
    outcome: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent_identity": identity.to_dict(),
        "node_id": identity.node_id,
        "pipeline_id": identity.pipeline_id,
        "run_id": run_id,
        "credential_class": credential_class,
        "issuer": issuer,
        "scopes": dict(scopes),
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
    }
    if ttl_seconds is not None:
        payload["ttl_seconds"] = ttl_seconds
    if outcome is not None:
        payload["outcome"] = outcome
    return payload


async def emit_credential_audit_event(
    *,
    session_factory: Callable[..., Any] | None,
    event_type: str,
    identity: AgentIdentity,
    run_id: str | None,
    credential_class: str,
    issuer: str,
    scopes: Mapping[str, Any],
    expires_at: datetime | None,
    ttl_seconds: int | None = None,
    outcome: str | None = None,
) -> None:
    org_uuid = coerce_uuid(identity.organisation_id)
    if org_uuid is None:
        _log.warning(
            "credential.audit_skipped",
            extra={
                "reason": "org_id_unparseable",
                "event_type": event_type,
                "node_id": identity.node_id,
            },
        )
        return
    if session_factory is None:
        _log.warning(
            "credential.audit_skipped",
            extra={
                "reason": "no_session_factory",
                "event_type": event_type,
                "node_id": identity.node_id,
            },
        )
        return
    payload = credential_audit_payload(
        identity=identity,
        run_id=run_id,
        credential_class=credential_class,
        issuer=issuer,
        scopes=scopes,
        expires_at=expires_at,
        ttl_seconds=ttl_seconds,
        outcome=outcome,
    )
    try:
        from farna.core.audit_logger import append_audit_event
        from farna.db.background import background_session

        async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
            await append_audit_event(
                session,
                org_id=org_uuid,
                event_type=event_type,
                resource_type="run",
                resource_id=coerce_uuid(run_id),
                payload_json=payload,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "credential.audit_failed",
            extra={
                "event_type": event_type,
                "node_id": identity.node_id,
                "run_id": run_id,
            },
            exc_info=True,
        )
