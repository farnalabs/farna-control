from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.connectors.base import ConnectorQuery, ConnectorResult
from farna.connectors.credential_issuance import (
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    AgentIdentity,
    ConnectorCredentialRequest,
    ConnectorCredentialScopeError,
    IssuedConnectorCredential,
    set_run_agent_identities,
)
from farna.core.credential_audit import (
    CREDENTIAL_MINTED_EVENT,
    CREDENTIAL_REVOKED_EVENT,
    credential_audit_payload,
    emit_credential_audit_event,
)
from farna.core.pipeline_engine.decorator import set_connector_hub
from farna.core.pipeline_engine.executor_parts.outcomes import _node_output_connector_failure
from farna.core.pipeline_engine.node_credential_lifecycle import (
    NodeCredentialError,
    issued_node_connector,
    node_capability_scope,
)
from farna.core.pipeline_engine.node_runner import make_connector_fn

_ORG = "11111111-1111-4111-8111-111111111111"
_PIPELINE = "22222222-2222-4222-8222-222222222222"
_NODE = "node-1"
_VERSION = "33333333-3333-4333-8333-333333333333"
_RUN_ID = "44444444-4444-4444-8444-444444444444"
_SECRET = "ghs_installationsecretvalue"
_IDENTITY = AgentIdentity(
    organisation_id=_ORG,
    pipeline_id=_PIPELINE,
    node_id=_NODE,
    agent_version=_VERSION,
)
_EXPIRES = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)


def _credential() -> IssuedConnectorCredential:
    return IssuedConnectorCredential(
        issuer="github_app",
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        secret=_SECRET,
        expires_at=_EXPIRES,
        scopes={"repositories": ["hello"], "permissions": {"pull_requests": "read"}},
    )


class _FakeConnector:
    def __init__(
        self,
        *,
        credential_class: str = CREDENTIAL_CLASS_SHORT_LIVED,
        credential: IssuedConnectorCredential | None = None,
        issue_error: Exception | None = None,
        revoke_result: bool = True,
        revoke_error: Exception | None = None,
    ) -> None:
        self.credential_class = credential_class
        self._credential = credential
        self._issue_error = issue_error
        self._revoke_result = revoke_result
        self._revoke_error = revoke_error
        self.identities: list[AgentIdentity] = []
        self.requests: list[ConnectorCredentialRequest] = []
        self.revoked: list[IssuedConnectorCredential] = []
        self.issued_credential: IssuedConnectorCredential | None = None
        self.issued_identity: AgentIdentity | None = None
        self.query_calls: list[ConnectorQuery] = []

    def with_agent_identity(self, identity: AgentIdentity) -> _FakeConnector:
        self.identities.append(identity)
        self.issued_identity = identity
        return self

    async def issue_connector_credential(self, request: ConnectorCredentialRequest) -> IssuedConnectorCredential | None:
        self.requests.append(request)
        if self._issue_error is not None:
            raise self._issue_error
        return self._credential

    def with_issued_credential(self, credential: IssuedConnectorCredential) -> _FakeConnector:
        self.issued_credential = credential
        return self

    async def revoke_connector_credential(self, credential: IssuedConnectorCredential) -> bool:
        self.revoked.append(credential)
        if self._revoke_error is not None:
            raise self._revoke_error
        return self._revoke_result

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.query_calls.append(query)
        return ConnectorResult(records=[{"id": 1}])


class _Hub:
    def __init__(self, connector: Any) -> None:
        self._connector = connector

    def get(self, _instance_id: uuid.UUID) -> Any:
        return self._connector


@asynccontextmanager
async def _fake_background_session(org_id: uuid.UUID, *, session_factory: Any = None) -> AsyncIterator[Any]:
    yield MagicMock()


def test_credential_audit_payload_carries_identity_scopes_and_expiry_without_secret() -> None:
    payload = credential_audit_payload(
        identity=_IDENTITY,
        run_id=_RUN_ID,
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        issuer="github_app",
        scopes={"repositories": ["hello"], "permissions": {"pull_requests": "read"}},
        expires_at=_EXPIRES,
        ttl_seconds=3600,
    )

    serialised = json.dumps(payload)
    assert _SECRET not in serialised
    assert payload["agent_identity"]["canonical"] == _IDENTITY.canonical
    assert payload["agent_identity"]["digest"] == _IDENTITY.digest
    assert payload["node_id"] == _NODE
    assert payload["run_id"] == _RUN_ID
    assert payload["credential_class"] == CREDENTIAL_CLASS_SHORT_LIVED
    assert payload["issuer"] == "github_app"
    assert payload["scopes"] == {"repositories": ["hello"], "permissions": {"pull_requests": "read"}}
    assert payload["expires_at"] == _EXPIRES.isoformat()
    assert payload["ttl_seconds"] == 3600


def test_credential_audit_payload_optional_fields() -> None:
    payload = credential_audit_payload(
        identity=_IDENTITY,
        run_id=None,
        credential_class=CREDENTIAL_CLASS_STATIC,
        issuer="github_app",
        scopes={},
        expires_at=None,
        outcome="revoked",
    )

    assert "ttl_seconds" not in payload
    assert payload["expires_at"] is None
    assert payload["outcome"] == "revoked"


@pytest.mark.asyncio
async def test_emit_credential_audit_event_appends_an_audit_event() -> None:
    append = AsyncMock()
    with (
        patch("farna.db.background.background_session", side_effect=_fake_background_session),
        patch("farna.core.audit_logger.append_audit_event", append),
    ):
        await emit_credential_audit_event(
            session_factory=MagicMock(),
            event_type=CREDENTIAL_MINTED_EVENT,
            identity=_IDENTITY,
            run_id=_RUN_ID,
            credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
            issuer="github_app",
            scopes={"repositories": ["hello"], "permissions": {"pull_requests": "read"}},
            expires_at=_EXPIRES,
            ttl_seconds=3600,
        )

    append.assert_awaited_once()
    kwargs = append.await_args.kwargs
    assert kwargs["event_type"] == CREDENTIAL_MINTED_EVENT
    assert kwargs["org_id"] == uuid.UUID(_ORG)
    assert kwargs["resource_type"] == "run"
    assert kwargs["resource_id"] == uuid.UUID(_RUN_ID)
    assert kwargs["payload_json"]["agent_identity"]["canonical"] == _IDENTITY.canonical
    assert _SECRET not in json.dumps(kwargs["payload_json"])


@pytest.mark.asyncio
async def test_emit_credential_audit_event_skips_without_session_factory(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="farna.core.credential_audit")

    await emit_credential_audit_event(
        session_factory=None,
        event_type=CREDENTIAL_MINTED_EVENT,
        identity=_IDENTITY,
        run_id=_RUN_ID,
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        issuer="github_app",
        scopes={},
        expires_at=None,
    )

    assert "credential.audit_skipped" in caplog.text


@pytest.mark.asyncio
async def test_emit_credential_audit_event_skips_unparseable_org(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="farna.core.credential_audit")
    bad_identity = AgentIdentity(
        organisation_id="not-a-uuid",
        pipeline_id=_PIPELINE,
        node_id=_NODE,
        agent_version=_VERSION,
    )

    await emit_credential_audit_event(
        session_factory=MagicMock(),
        event_type=CREDENTIAL_MINTED_EVENT,
        identity=bad_identity,
        run_id=_RUN_ID,
        credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
        issuer="github_app",
        scopes={},
        expires_at=None,
    )

    assert "credential.audit_skipped" in caplog.text


@pytest.mark.asyncio
async def test_emit_credential_audit_event_swallows_append_failures(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="farna.core.credential_audit")
    append = AsyncMock(side_effect=RuntimeError("db down"))
    with (
        patch("farna.db.background.background_session", side_effect=_fake_background_session),
        patch("farna.core.audit_logger.append_audit_event", append),
    ):
        await emit_credential_audit_event(
            session_factory=MagicMock(),
            event_type=CREDENTIAL_REVOKED_EVENT,
            identity=_IDENTITY,
            run_id=_RUN_ID,
            credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
            issuer="github_app",
            scopes={},
            expires_at=None,
        )

    assert "credential.audit_failed" in caplog.text


@pytest.mark.asyncio
async def test_emit_credential_audit_event_propagates_cancellation() -> None:
    append = AsyncMock(side_effect=asyncio.CancelledError())
    with (
        patch("farna.db.background.background_session", side_effect=_fake_background_session),
        patch("farna.core.audit_logger.append_audit_event", append),
        pytest.raises(asyncio.CancelledError),
    ):
        await emit_credential_audit_event(
            session_factory=MagicMock(),
            event_type=CREDENTIAL_MINTED_EVENT,
            identity=_IDENTITY,
            run_id=_RUN_ID,
            credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
            issuer="github_app",
            scopes={},
            expires_at=None,
        )


def test_node_capability_scope_extracts_mapping_only() -> None:
    assert node_capability_scope({"capability_scope": {"allowed_connectors": ["github"]}}) == {"allowed_connectors": ["github"]}
    assert not node_capability_scope({"capability_scope": "not-a-mapping"})
    assert not node_capability_scope(None)


@pytest.mark.asyncio
async def test_issued_node_connector_mints_uses_and_revokes_credential() -> None:
    connector = _FakeConnector(credential=_credential())
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={"allowed_connectors": ["github"]},
                operation="query",
                resources=("pulls",),
                filters={"repo": "octo/hello"},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ) as active:
                assert active is connector
                assert connector.issued_credential == _credential()
                assert connector.requests[0].identity == _IDENTITY
                assert connector.requests[0].resources == ("pulls",)
                assert connector.requests[0].filters == {"repo": "octo/hello"}
                assert connector.requests[0].operation == "query"
                assert connector.requests[0].ttl_seconds == 3600
    finally:
        set_run_agent_identities(None)

    assert connector.identities == [_IDENTITY]
    assert len(connector.revoked) == 1
    assert emit.await_count == 2
    mint_kwargs = emit.await_args_list[0].kwargs
    revoke_kwargs = emit.await_args_list[1].kwargs
    assert mint_kwargs["event_type"] == CREDENTIAL_MINTED_EVENT
    assert mint_kwargs["credential_class"] == CREDENTIAL_CLASS_SHORT_LIVED
    assert mint_kwargs["ttl_seconds"] == 3600
    assert revoke_kwargs["event_type"] == CREDENTIAL_REVOKED_EVENT
    assert revoke_kwargs["outcome"] == "revoked"
    assert _SECRET not in str(mint_kwargs)
    assert _SECRET not in str(revoke_kwargs)


@pytest.mark.asyncio
async def test_issued_node_connector_audits_failed_revoke_as_best_effort() -> None:
    connector = _FakeConnector(credential=_credential(), revoke_result=False)
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={"repo": "octo/hello"},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ):
                pass
    finally:
        set_run_agent_identities(None)

    assert emit.await_args_list[1].kwargs["outcome"] == "revoke_failed"


@pytest.mark.asyncio
async def test_issued_node_connector_survives_revoke_exception(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.node_credential_lifecycle")
    connector = _FakeConnector(credential=_credential(), revoke_error=RuntimeError("revoke boom"))
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={"repo": "octo/hello"},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ):
                pass
    finally:
        set_run_agent_identities(None)

    assert "credential.revoke_failed" in caplog.text
    assert emit.await_args_list[1].kwargs["outcome"] == "revoke_failed"


@pytest.mark.asyncio
async def test_issued_node_connector_fails_closed_when_identity_missing_for_short_lived() -> None:
    connector = _FakeConnector(credential=_credential())
    set_run_agent_identities(None)

    with pytest.raises(NodeCredentialError) as excinfo:
        async with issued_node_connector(
            connector=connector,
            node_id=_NODE,
            capability_scope={},
            operation="query",
            resources=("pulls",),
            filters={"repo": "octo/hello"},
            data={},
            state={},
            session_factory=None,
        ):
            raise AssertionError("context body must not run when the identity is missing")

    assert excinfo.value.code == "credential.identity_missing"
    assert not connector.requests


@pytest.mark.asyncio
async def test_issued_node_connector_static_connector_runs_without_identity() -> None:
    connector = _FakeConnector(credential_class=CREDENTIAL_CLASS_STATIC)
    set_run_agent_identities(None)

    async with issued_node_connector(
        connector=connector,
        node_id=_NODE,
        capability_scope={},
        operation="query",
        resources=("pulls",),
        filters={},
        data={},
        state={},
        session_factory=None,
    ) as active:
        assert active is connector

    assert not connector.requests


@pytest.mark.asyncio
async def test_issued_node_connector_static_connector_stamps_identity_without_issuing() -> None:
    connector = _FakeConnector(credential_class=CREDENTIAL_CLASS_STATIC)
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ) as active:
                assert active is connector
    finally:
        set_run_agent_identities(None)

    assert connector.identities == [_IDENTITY]
    assert len(connector.requests) == 1
    assert not connector.revoked
    assert emit.await_count == 0


@pytest.mark.asyncio
async def test_issued_node_connector_maps_scope_error_to_node_credential_error() -> None:
    connector = _FakeConnector(issue_error=ConnectorCredentialScopeError("github_scope_unresolvable", "no repo"))
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with (
            patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit),
            pytest.raises(NodeCredentialError) as excinfo,
        ):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={},
                data={},
                state={},
                session_factory=None,
            ):
                raise AssertionError("context body must not run when the scope cannot be expressed")
    finally:
        set_run_agent_identities(None)

    assert excinfo.value.code == "github_scope_unresolvable"
    assert "no repo" in str(excinfo.value)
    assert emit.await_count == 0
    assert not connector.revoked


@pytest.mark.asyncio
async def test_issued_node_connector_maps_mint_failure_to_node_credential_error() -> None:
    connector = _FakeConnector(issue_error=RuntimeError("mint exploded"))
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        with pytest.raises(NodeCredentialError) as excinfo:
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={},
                data={},
                state={},
                session_factory=None,
            ):
                raise AssertionError("context body must not run when the mint fails")
    finally:
        set_run_agent_identities(None)

    assert excinfo.value.code == "credential.mint_failed"


def _node_def(node_id: str) -> dict[str, Any]:
    return {
        "id": node_id,
        "node_type": "connector",
        "connector_binding": {
            "instance_id": str(uuid.uuid4()),
            "type": "stub",
            "operation": "query",
            "resource": "pulls",
            "filters": {"repo": "octo/hello"},
        },
        "capability_scope": {"allowed_connectors": ["stub"]},
    }


@pytest.mark.asyncio
async def test_connector_node_mints_and_revokes_credential_end_to_end() -> None:
    connector = _FakeConnector(credential=_credential())
    node_fn = make_connector_fn(_node_def(_NODE), session_factory=None)
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})
    set_connector_hub(_Hub(connector))
    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            envelope = await node_fn({"run_context": {"input": {}}, "_run_id": _RUN_ID})
    finally:
        set_connector_hub(None)
        set_run_agent_identities(None)

    assert envelope["artifacts"][0]["status"] == "completed"
    assert envelope["output"]["records"] == [{"id": 1}]
    assert connector.issued_credential == _credential()
    assert len(connector.revoked) == 1
    assert connector.requests[0].capability_scope == {"allowed_connectors": ["stub"]}
    assert emit.await_count == 2


@pytest.mark.asyncio
async def test_connector_node_fails_closed_without_identity_when_short_lived() -> None:
    connector = _FakeConnector(credential=_credential())
    node_fn = make_connector_fn(_node_def(_NODE), session_factory=None)
    set_connector_hub(_Hub(connector))
    set_run_agent_identities(None)
    try:
        envelope = await node_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)

    artifact = envelope["artifacts"][0]
    assert artifact["status"] == "failed"
    assert artifact["error_code"] == "credential.identity_missing"
    assert envelope["error_code"] == "credential.identity_missing"
    assert envelope["connector_failure"] is True
    assert _node_output_connector_failure(envelope, node_type="hitl", expected_node_id=_NODE) == str(artifact["error"])
    assert not connector.requests
    assert not connector.query_calls


@pytest.mark.asyncio
async def test_connector_node_surfaces_scope_error_envelope() -> None:
    connector = _FakeConnector(issue_error=ConnectorCredentialScopeError("github_scope_unresolvable", "no repo"))
    node_fn = make_connector_fn(_node_def(_NODE), session_factory=None)
    set_run_agent_identities({_NODE: _IDENTITY})
    set_connector_hub(_Hub(connector))
    try:
        envelope = await node_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)
        set_run_agent_identities(None)

    artifact = envelope["artifacts"][0]
    assert artifact["status"] == "failed"
    assert artifact["error_code"] == "github_scope_unresolvable"
    assert not connector.query_calls


@pytest.mark.asyncio
async def test_connector_node_returns_scope_violation_before_credential_lifecycle() -> None:
    connector = _FakeConnector(credential=_credential())
    node = _node_def(_NODE)
    node["capability_scope"] = {"allowed_connectors": ["other"]}
    node_fn = make_connector_fn(node, session_factory=None)
    set_connector_hub(_Hub(connector))
    set_run_agent_identities({_NODE: _IDENTITY})
    try:
        envelope = await node_fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)
        set_run_agent_identities(None)

    artifact = envelope["artifacts"][0]
    assert artifact["status"] == "failed"
    assert "not allowed" in artifact["error"] or "scope" in artifact["error"].lower()
    assert not connector.requests
    assert not connector.query_calls


@pytest.mark.asyncio
async def test_issued_node_connector_shields_revoke_from_cancellation() -> None:
    connector = _FakeConnector(credential=_credential())
    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_revoke(credential: IssuedConnectorCredential) -> bool:
        connector.revoked.append(credential)
        started.set()
        await release.wait()
        return True

    connector.revoke_connector_credential = _blocking_revoke  # type: ignore[method-assign]
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})

    async def _use() -> None:
        async with issued_node_connector(
            connector=connector,
            node_id=_NODE,
            capability_scope={},
            operation="query",
            resources=("pulls",),
            filters={},
            data={},
            state={"_run_id": _RUN_ID},
            session_factory=None,
        ):
            pass

    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit):
            task = asyncio.create_task(_use())
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        set_run_agent_identities(None)

    assert connector.revoked == [_credential()]
    assert emit.await_count == 2


@pytest.mark.asyncio
async def test_issued_node_connector_revokes_when_mint_audit_is_cancelled() -> None:
    connector = _FakeConnector(credential=_credential())
    emit = AsyncMock(side_effect=[asyncio.CancelledError(), None])
    set_run_agent_identities({_NODE: _IDENTITY})

    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit), pytest.raises(asyncio.CancelledError):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ):
                pass
    finally:
        set_run_agent_identities(None)

    assert connector.revoked == [_credential()]
    assert emit.await_count == 2


@pytest.mark.asyncio
async def test_issued_node_connector_revokes_when_issued_credential_attach_raises() -> None:
    connector = _FakeConnector(credential=_credential())

    def _boom(_credential: IssuedConnectorCredential) -> Any:
        raise RuntimeError("attach failed")

    connector.with_issued_credential = _boom  # type: ignore[method-assign]
    emit = AsyncMock()
    set_run_agent_identities({_NODE: _IDENTITY})

    try:
        with patch("farna.core.pipeline_engine.node_credential_lifecycle.emit_credential_audit_event", emit), pytest.raises(RuntimeError, match="attach failed"):
            async with issued_node_connector(
                connector=connector,
                node_id=_NODE,
                capability_scope={},
                operation="query",
                resources=("pulls",),
                filters={},
                data={},
                state={"_run_id": _RUN_ID},
                session_factory=None,
            ):
                pass
    finally:
        set_run_agent_identities(None)

    assert connector.revoked == [_credential()]
