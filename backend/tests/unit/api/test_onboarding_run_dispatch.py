"""Idempotent manual run dispatch + snapshot audit for onboarding (FAR-3568)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.runs import TriggerRunRequest, _idempotency_request_fingerprint
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.crud.run import ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f2")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f3")
_OTHER_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f4")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f5")
_THREAD_ID = str(uuid.uuid4())


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        redis_url="redis://localhost:6379/0",
    )


def _fingerprint(pipeline_id: uuid.UUID = _PIPELINE_ID, input_payload: dict[str, object] | None = None, source: dict[str, str] | None = None) -> str:
    request = TriggerRunRequest(pipeline_id=pipeline_id, input_payload=input_payload or {}, source=source)
    return _idempotency_request_fingerprint(request)


def _make_run(pipeline_id: uuid.UUID = _PIPELINE_ID, fingerprint: str | None = None) -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.pipeline_id = pipeline_id
    run.pipeline_name = "Onboarding Pipeline"
    run.pipeline = None
    run.status = "pending"
    run.queue_priority = 5
    run.langgraph_thread_id = _THREAD_ID
    run.error_detail = None
    run.error_code = None
    run.cancel_reason = None
    run.cancelled_by = None
    run.total_cost_usd = None
    run.total_tokens = None
    run.node_token_usage = None
    run.cost_breakdown = None
    run.trigger_type = "manual"
    run.trigger_id = None
    run.account_id = None
    run.heartbeat_at = None
    run.work_item_refs = None
    run.parent_run_id = None
    run.execution_origin = None
    run.snapshot_id = uuid.uuid4()
    run.input_payload = None
    run.seam_coverage_json = None
    config = {ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD: fingerprint} if fingerprint is not None else {}
    run.snapshot = SimpleNamespace(config_json=config)
    return run


def _mock_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    configure_mock_session(session)
    session.flush = AsyncMock()
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    session = _mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    class _MockFactory:
        def __call__(self) -> _MockFactory:
            return self

        async def __aenter__(self) -> AsyncMock:
            return session

        async def __aexit__(self, *args: object) -> None:
            return None

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[_get_session_factory] = lambda: _MockFactory()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_retry_with_same_idempotency_key_reuses_one_run_and_never_creates_another(client: TestClient) -> None:
    fingerprint = _fingerprint(input_payload={"spec": "do it"})
    run = _make_run(fingerprint=fingerprint)
    create_manual_run = AsyncMock(return_value=run)
    find = AsyncMock(side_effect=[None, run])
    audit = AsyncMock()
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.acquire_onboarding_idempotency_lock", AsyncMock()) as lock,
        patch("farna.api.routes.runs.find_run_by_onboarding_idempotency_key", find),
        patch("farna.api.routes.runs.create_manual_run", create_manual_run),
        patch("farna.api.routes.runs.stamp_onboarding_idempotency_key", AsyncMock()) as stamp,
        patch("farna.api.routes.runs._run_gate_fired", AsyncMock(return_value=False)),
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()) as dispatch,
        patch("farna.api.routes.runs.append_audit_event_isolated", audit),
    ):
        first = client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {"spec": "do it"}},
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )
        second = client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {"spec": "do it"}},
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["run_id"] == str(_RUN_ID)
    assert second.json()["run_id"] == str(_RUN_ID)
    assert create_manual_run.await_count == 1
    assert stamp.await_count == 1
    assert stamp.await_args.args[3] == fingerprint
    assert lock.await_count == 2
    assert dispatch.await_count == 1
    dispatched_events = [call.kwargs for call in audit.await_args_list if call.kwargs.get("event_type") == "onboarding_run_dispatched"]
    assert [event["payload"]["replayed"] for event in dispatched_events] == [False, True]


def test_idempotency_key_reused_for_a_different_pipeline_is_refused(client: TestClient) -> None:
    existing = _make_run(pipeline_id=_OTHER_PIPELINE_ID, fingerprint=_fingerprint(pipeline_id=_OTHER_PIPELINE_ID))
    audit = AsyncMock()
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.acquire_onboarding_idempotency_lock", AsyncMock()),
        patch("farna.api.routes.runs.find_run_by_onboarding_idempotency_key", AsyncMock(return_value=existing)),
        patch("farna.api.routes.runs.create_manual_run", AsyncMock()) as create_manual_run,
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()),
        patch("farna.api.routes.runs.append_audit_event_isolated", audit),
    ):
        response = client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {}},
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )

    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_key_conflict"
    create_manual_run.assert_not_awaited()
    refusal_events = [call.kwargs for call in audit.await_args_list if call.kwargs.get("event_type") == "onboarding_run_dispatch_refused"]
    assert len(refusal_events) == 1
    assert refusal_events[0]["resource_type"] == "run"
    assert refusal_events[0]["payload"] == {"error_code": "idempotency_key_conflict"}
    assert refusal_events[0]["log_key"] == "runs.onboarding_run_dispatch_refused_audit_failed"
    assert "/" not in str(refusal_events[0]["payload"])


def test_idempotency_key_reused_with_a_different_payload_is_refused(client: TestClient) -> None:
    existing = _make_run(fingerprint=_fingerprint(input_payload={"spec": "first"}))
    create_manual_run = AsyncMock()
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.acquire_onboarding_idempotency_lock", AsyncMock()),
        patch("farna.api.routes.runs.find_run_by_onboarding_idempotency_key", AsyncMock(return_value=existing)),
        patch("farna.api.routes.runs.create_manual_run", create_manual_run),
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()),
        patch("farna.api.routes.runs.append_audit_event_isolated", AsyncMock()),
    ):
        response = client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {"spec": "second"}},
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )

    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_key_conflict"
    create_manual_run.assert_not_awaited()


def test_idempotency_key_reused_with_a_different_source_is_refused(client: TestClient) -> None:
    existing = _make_run(fingerprint=_fingerprint(source={"provider": "github", "repository": "org/repo", "ref": "main", "commit_sha": "abc123"}))
    create_manual_run = AsyncMock()
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.acquire_onboarding_idempotency_lock", AsyncMock()),
        patch("farna.api.routes.runs.find_run_by_onboarding_idempotency_key", AsyncMock(return_value=existing)),
        patch("farna.api.routes.runs.create_manual_run", create_manual_run),
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()),
        patch("farna.api.routes.runs.append_audit_event_isolated", AsyncMock()),
    ):
        response = client.post(
            "/api/v1/runs",
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "input_payload": {},
                "source": {"provider": "github", "repository": "org/repo", "ref": "develop", "commit_sha": "abc123"},
            },
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )

    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_key_conflict"
    create_manual_run.assert_not_awaited()


def test_idempotency_replay_without_a_stored_fingerprint_is_refused(client: TestClient) -> None:
    existing = _make_run()
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.acquire_onboarding_idempotency_lock", AsyncMock()),
        patch("farna.api.routes.runs.find_run_by_onboarding_idempotency_key", AsyncMock(return_value=existing)),
        patch("farna.api.routes.runs.create_manual_run", AsyncMock()) as create_manual_run,
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()),
        patch("farna.api.routes.runs.append_audit_event_isolated", AsyncMock()),
    ):
        response = client.post(
            "/api/v1/runs",
            json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {}},
            headers={"Idempotency-Key": "onboarding-attempt-1"},
        )

    assert response.status_code == 409
    create_manual_run.assert_not_awaited()


def test_blank_idempotency_key_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/v1/runs",
        json={"pipeline_id": str(_PIPELINE_ID), "input_payload": {}},
        headers={"Idempotency-Key": "   "},
    )

    assert response.status_code == 422


def test_source_contract_is_passed_into_the_run_creation_payload(client: TestClient) -> None:
    run = _make_run()
    captured: dict[str, object] = {}

    async def fake_create(session: object, principal: object, command: object) -> object:
        captured["source"] = session.info.get("_onboarding_source")  # type: ignore[attr-defined] -- test session double
        return run

    create_manual_run = AsyncMock(side_effect=fake_create)
    with (
        patch("farna.api.routes.runs.set_rls_org"),
        patch("farna.api.routes.runs.create_manual_run", create_manual_run),
        patch("farna.api.routes.runs._run_gate_fired", AsyncMock(return_value=False)),
        patch("farna.api.routes.runs.dispatch_run", AsyncMock()),
    ):
        response = client.post(
            "/api/v1/runs",
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "input_payload": {"spec": "do it", "_onboarding_source": {"ref": "forged"}},
                "source": {
                    "provider": "github",
                    "repository": "org/repo",
                    "ref": "main",
                    "commit_sha": "abc123",
                },
            },
        )

    assert response.status_code == 202
    command = create_manual_run.await_args.args[2]
    assert command.input_payload == {"spec": "do it"}
    assert captured["source"] == {
        "provider": "github",
        "repository": "org/repo",
        "ref": "main",
        "commit_sha": "abc123",
    }
