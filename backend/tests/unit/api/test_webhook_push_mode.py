"""FAR-2934: ``push_mode`` validation + recording on the webhook intake path.

``push_mode`` is a privilege switch: it decides whether the branch fixer may
commit to the branch a human is reviewing. It is a validated enum accepted only
on the authenticated webhook intake path, forwarded into the run payload
(``runs.input_payload``) and recorded on the audit line. These tests exercise the
real route handler with the dependency overrides the existing webhook suite uses.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_system_db_session
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.conftest import make_system_session_mock
from tests.unit.api.mock_session import configure_mock_session, configure_rls_preamble

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TRIGGER_ID = uuid.uuid4()
_RUN_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _stub_audit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the fresh ``audit_session`` the ``audited_system(...)`` dependency writes on."""
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncMock, None]:
        yield session

    monkeypatch.setattr("farna.core.audit_coverage._shared_session_factory", lambda: _factory)


@pytest.fixture(autouse=True)
def _patch_snapshot_creator() -> Generator[None, None, None]:
    mock_snapshot = MagicMock()
    mock_snapshot.id = uuid.uuid4()
    with patch(
        "farna.db.crud.pipeline_snapshot.create_snapshot_from_live_graph",
        new_callable=AsyncMock,
        return_value=mock_snapshot,
    ):
        yield


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
    )


def _make_mock_run() -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    return run


def _make_mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.in_transaction = MagicMock(return_value=True)
    session.add = MagicMock()
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()
    mock_system_session = make_system_session_mock(trigger_org_id=_ORG_ID, trigger_config={"hmac_secret": "test-hmac-secret"})

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    async def override_system_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_system_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_system_db_session] = override_system_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(username="testuser", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    with patch("farna.db.settings_resolver.org_is_paused", new_callable=AsyncMock, return_value=False):
        yield TestClient(app)
    app.dependency_overrides.clear()


def _post(client: TestClient, body: dict[str, Any], *, hmac_secret: str = "test-hmac-secret") -> Any:
    """POST *body* signed with the trigger's HMAC secret (the authenticated path)."""
    raw_body = json.dumps(body).encode()
    timestamp = str(int(time.time()))
    signature = "sha256=" + hmac.new(hmac_secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return client.post(
        f"/api/v1/triggers/{_TRIGGER_ID}/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Farna-Control-Timestamp": timestamp,
            "X-Farna-Control-Webhook-Secret": signature,
        },
    )


def test_invalid_push_mode_is_refused_before_any_run(client: TestClient) -> None:
    with patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new_callable=AsyncMock) as handle:
        resp = _post(client, {"push_mode": "sideways"})
    assert resp.status_code == 400
    assert "invalid push_mode" in resp.json()["detail"]
    handle.assert_not_awaited()


def test_non_string_push_mode_is_refused(client: TestClient) -> None:
    with patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new_callable=AsyncMock) as handle:
        resp = _post(client, {"push_mode": 1})
    assert resp.status_code == 400
    handle.assert_not_awaited()


def test_new_branch_is_forwarded_into_the_run_payload(client: TestClient) -> None:
    with (
        patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new_callable=AsyncMock) as handle,
        patch("farna.api.routes.webhooks.dispatch_run", new_callable=AsyncMock, return_value=("enqueued", "job-id")),
        patch("farna.api.routes.webhooks.append_audit_event", new_callable=AsyncMock) as audit,
    ):
        handle.return_value = (_make_mock_run(), None, {})
        resp = _post(client, {"push_mode": "new_branch", "prNumber": 42})

    assert resp.status_code == 202, resp.text
    forwarded = handle.await_args.kwargs["raw_payload"]
    assert forwarded["push_mode"] == "new_branch"
    # The audit line records the requested mode and the run it belongs to.
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["event_type"] == "branch_fixer.push_mode_requested"
    assert audit.await_args.kwargs["payload_json"]["push_mode"] == "new_branch"
    assert audit.await_args.kwargs["resource_id"] == _RUN_ID


def test_push_mode_is_refused_on_an_unauthenticated_delivery(client: TestClient) -> None:
    """An HMAC-less trigger accepts public deliveries, but not a push_mode request."""
    no_hmac_session = make_system_session_mock(trigger_config=None, trigger_org_id=_ORG_ID)

    async def override_system_session() -> AsyncGenerator[AsyncMock, None]:
        yield no_hmac_session

    app.dependency_overrides[get_system_db_session] = override_system_session
    try:
        with patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new_callable=AsyncMock) as handle:
            resp = _post(client, {"push_mode": "new_branch"})
    finally:
        app.dependency_overrides.pop(get_system_db_session, None)

    assert resp.status_code == 403
    assert "authenticated webhook delivery" in resp.json()["detail"]
    handle.assert_not_awaited()


def test_absent_push_mode_records_no_audit_line_and_no_key(client: TestClient) -> None:
    with (
        patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new_callable=AsyncMock) as handle,
        patch("farna.api.routes.webhooks.dispatch_run", new_callable=AsyncMock, return_value=("enqueued", "job-id")),
        patch("farna.api.routes.webhooks.append_audit_event", new_callable=AsyncMock) as audit,
    ):
        handle.return_value = (_make_mock_run(), None, {})
        resp = _post(client, {"event": "test"})

    assert resp.status_code == 202, resp.text
    forwarded = handle.await_args.kwargs["raw_payload"]
    assert "push_mode" not in forwarded
    audit.assert_not_awaited()
