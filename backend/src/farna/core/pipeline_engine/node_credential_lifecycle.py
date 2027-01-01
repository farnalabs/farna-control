from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from farna.connectors.credential_issuance import (
    CONNECTOR_CREDENTIAL_TTL_SECONDS,
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    AgentIdentity,
    ConnectorCredentialRequest,
    ConnectorCredentialScopeError,
    IssuedConnectorCredential,
    current_agent_identity,
)
from farna.core.credential_audit import (
    CREDENTIAL_MINTED_EVENT,
    CREDENTIAL_REVOKED_EVENT,
    emit_credential_audit_event,
)

_log = logging.getLogger(__name__)


class NodeCredentialError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"credential failure {code}: {detail}")
        self.code = code
        self.detail = detail


def failed_node_envelope(
    node_id: str,
    reason: str,
    *,
    error_code: str | None = None,
    connector_failure: bool = False,
) -> dict[str, Any]:
    artifact: dict[str, Any] = {"node_id": node_id, "status": "failed", "error": reason}
    envelope: dict[str, Any] = {"artifacts": [artifact]}
    if error_code:
        artifact["error_code"] = error_code
        envelope["error_code"] = error_code
    if connector_failure:
        envelope["connector_failure"] = True
    return envelope


def node_capability_scope(node_def: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(node_def, Mapping):
        return {}
    raw = node_def.get("capability_scope")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _required_identity(connector: Any, node_id: str) -> AgentIdentity | None:
    identity = current_agent_identity(node_id)
    credential_class = str(getattr(connector, "credential_class", CREDENTIAL_CLASS_STATIC) or CREDENTIAL_CLASS_STATIC)
    if identity is None and credential_class == CREDENTIAL_CLASS_SHORT_LIVED:
        _log.error("credential.identity_missing", extra={"node_id": node_id})
        raise NodeCredentialError(
            "credential.identity_missing",
            f"node {node_id!r} requires a run agent identity to mint a short-lived credential",
        )
    return identity


async def _mint_node_credential(
    *,
    connector: Any,
    identity: AgentIdentity,
    node_id: str,
    capability_scope: Mapping[str, Any] | None,
    operation: str,
    resources: Sequence[str],
    filters: Mapping[str, Any] | None,
    data: Mapping[str, Any] | None,
    ttl_seconds: int,
) -> IssuedConnectorCredential | None:
    request = ConnectorCredentialRequest(
        identity=identity,
        capability_scope=dict(capability_scope or {}),
        operation=operation,
        resources=tuple(resources),
        filters=dict(filters or {}),
        data=dict(data or {}),
        ttl_seconds=ttl_seconds,
    )
    try:
        issued: IssuedConnectorCredential | None = await connector.issue_connector_credential(request)
        return issued
    except ConnectorCredentialScopeError as exc:
        _log.exception(
            "credential.scope_unresolvable",
            extra={"node_id": node_id, "code": exc.code, "identity": identity.canonical},
        )
        raise NodeCredentialError(exc.code, exc.detail) from exc
    except Exception as exc:
        _log.exception(
            "credential.mint_failed",
            extra={"node_id": node_id, "identity": identity.canonical},
        )
        raise NodeCredentialError(
            "credential.mint_failed",
            f"could not mint a node credential: {type(exc).__name__}",
        ) from exc


async def _revoke_issued_credential(
    *,
    connector: Any,
    credential: IssuedConnectorCredential,
    identity: AgentIdentity,
    node_id: str,
    session_factory: Callable[..., Any] | None,
    run_id: str | None,
) -> None:
    revoked = False
    try:
        revoked = bool(await connector.revoke_connector_credential(credential))
    except Exception:
        _log.warning(
            "credential.revoke_failed",
            extra={"node_id": node_id, "identity": identity.canonical},
            exc_info=True,
        )
    await emit_credential_audit_event(
        session_factory=session_factory,
        event_type=CREDENTIAL_REVOKED_EVENT,
        identity=identity,
        run_id=run_id,
        credential_class=credential.credential_class,
        issuer=credential.issuer,
        scopes=credential.scopes,
        expires_at=credential.expires_at,
        outcome="revoked" if revoked else "revoke_failed",
    )


@asynccontextmanager
async def issued_node_connector(
    *,
    connector: Any,
    node_id: str,
    capability_scope: Mapping[str, Any] | None,
    operation: str,
    resources: Sequence[str],
    filters: Mapping[str, Any] | None,
    data: Mapping[str, Any] | None,
    state: Mapping[str, Any],
    session_factory: Callable[..., Any] | None,
) -> AsyncIterator[Any]:
    identity = _required_identity(connector, node_id)
    if identity is not None:
        connector = connector.with_agent_identity(identity)
    ttl_seconds = CONNECTOR_CREDENTIAL_TTL_SECONDS
    run_id = str(state.get("_run_id") or "") or None
    credential: IssuedConnectorCredential | None = None
    try:
        if identity is not None:
            credential = await _mint_node_credential(
                connector=connector,
                identity=identity,
                node_id=node_id,
                capability_scope=capability_scope,
                operation=operation,
                resources=resources,
                filters=filters,
                data=data,
                ttl_seconds=ttl_seconds,
            )
        if credential is not None and identity is not None:
            await emit_credential_audit_event(
                session_factory=session_factory,
                event_type=CREDENTIAL_MINTED_EVENT,
                identity=identity,
                run_id=run_id,
                credential_class=credential.credential_class,
                issuer=credential.issuer,
                scopes=credential.scopes,
                expires_at=credential.expires_at,
                ttl_seconds=ttl_seconds,
            )
            connector = connector.with_issued_credential(credential)
        yield connector
    finally:
        if credential is not None and identity is not None:
            cleanup_task = asyncio.ensure_future(
                _revoke_issued_credential(
                    connector=connector,
                    credential=credential,
                    identity=identity,
                    node_id=node_id,
                    session_factory=session_factory,
                    run_id=run_id,
                ),
            )
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                await cleanup_task
                raise
