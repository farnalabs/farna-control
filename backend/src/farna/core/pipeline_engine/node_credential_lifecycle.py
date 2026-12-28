from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from farna.connectors.credential_issuance import (
    CONNECTOR_CREDENTIAL_TTL_SECONDS,
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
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


def node_capability_scope(node_def: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(node_def, Mapping):
        return {}
    raw = node_def.get("capability_scope")
    return dict(raw) if isinstance(raw, Mapping) else {}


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
    identity = current_agent_identity(node_id)
    credential_class = str(getattr(connector, "credential_class", CREDENTIAL_CLASS_STATIC) or CREDENTIAL_CLASS_STATIC)
    if identity is None and credential_class == CREDENTIAL_CLASS_SHORT_LIVED:
        _log.error("credential.identity_missing", extra={"node_id": node_id})
        raise NodeCredentialError(
            "credential.identity_missing",
            f"node {node_id!r} requires a run agent identity to mint a short-lived credential",
        )
    if identity is not None:
        connector = connector.with_agent_identity(identity)
    ttl_seconds = CONNECTOR_CREDENTIAL_TTL_SECONDS
    credential: IssuedConnectorCredential | None = None
    if identity is not None:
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
            credential = await connector.issue_connector_credential(request)
        except ConnectorCredentialScopeError as exc:
            _log.error(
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
    run_id = str(state.get("_run_id") or "") or None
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
    try:
        yield connector
    finally:
        if credential is not None and identity is not None:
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
