"""GET /api/v1/runs/{run_id}/agent-activity (RUN-02).

The Agent activity view is a metadata-only, redacted operator view over the
closed capture allowlist. These tests prove the live route emits only allowlisted
capture fields, withholds rogue/degraded records, reports capture-degraded state,
resolves the run through the shared org-scoped loader, and sits behind the
dedicated non-delegable permission key.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.agent_activity import (
    AgentActivityResponse,
    _bind_agent_activity_audit_resource,
    _load_binding_snapshot_rows,
)
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import (
    PERMISSIONS,
    RUNS_AGENT_ACTIVITY_PERMISSION,
    PermissionDenied,
    assert_org_role,
    is_delegable,
    resolve_required,
)
from farna.capture.redaction import capture_tombstone_payload
from farna.core.audit_coverage import audit_session
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_rls_preamble

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_PATH = f"/api/v1/runs/{_RUN_ID}/agent-activity"
_MODULE = "farna.api.routes.agent_activity"

_CAPTURED_AT = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)
_ALLOWED_PAYLOADS: dict[str, dict[str, Any]] = {
    "configuration_snapshot": {
        "snapshot_id": "00000000-0000-0000-0000-0000000000b1",
        "pipeline_id": "00000000-0000-0000-0000-0000000000a1",
        "contract_version": "1",
        "node_count": 2,
        "provenance": "observed",
        "configuration": {"trigger_type": "manual", "execution_origin": "dispatched"},
    },
    "governance_event": {
        "event_id": "evt-1",
        "event_type": "run.started",
        "run_id": "run-1",
        "sequence": 1,
        "provenance": "attested",
    },
    "tool_call_metadata": {"call_id": "call-1", "tool_name": "read_file", "argument_keys": ["path"], "provenance": "reported"},
    "model_call_metadata": {
        "call_id": "call-2",
        "requested_model_class": "builder",
        "served_model_id": "provider/model-a",
        "model_identity_provenance": "observed",
        "total_tokens": 30,
        "cost_usd": 0.25,
        "provenance": "observed",
    },
    "approval": {"approval_id": "approval-1", "decision": "approved", "actor_id": "actor-1", "provenance": "attested"},
    "policy_decision": {"decision_id": "decision-1", "action": "block", "policy_version": 1, "provenance": "attested"},
}


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",  # nosec - test-only value
    )


def _make_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    authz_result = MagicMock()
    authz_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=authz_result)
    return session


def _make_run() -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.organisation_id = _ORG_ID
    return run


def _capture_row(record_class: str, payload: dict[str, Any], *, capture_degraded: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-0000000000c1"),
        run_id=_RUN_ID,
        capture_class=record_class,
        schema_version="1",
        payload=payload,
        capture_degraded=capture_degraded,
        captured_at=_CAPTURED_AT,
    )


def _snapshot_row() -> SimpleNamespace:
    return SimpleNamespace(
        slot="tracker",
        capability_deltas=[
            {
                "port": "tracker",
                "contract_version": "1.0",
                "adapter_identifier": "linear",
                "adapter_version": "1",
                "capability": "work_item.list",
                "required": False,
                "reason": "The tracker binding is bound by issue reference and does not list work items.",
                "effect": "Ticket read, link and write remain available.",
                "reference": "binding_snapshot.tracker:linear",
            }
        ],
    )


def _build_client(role: str = "admin", session: AsyncMock | None = None) -> TestClient:
    session = session or _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[audit_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[_get_session_factory] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    return TestClient(app)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    test_client = _build_client("admin")
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _stub_audit_append(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event", AsyncMock())
    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event_isolated", AsyncMock())


def _get_with(
    client: TestClient,
    *,
    rows: list[SimpleNamespace],
    snapshots: list[SimpleNamespace] | None = None,
    run: Any = "default",
) -> Any:
    resolved_run = _make_run() if run == "default" else run
    patches = [
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=resolved_run)),
        patch(f"{_MODULE}.list_observation_captures", new=AsyncMock(return_value=rows)),
        patch(f"{_MODULE}._load_binding_snapshot_rows", new=AsyncMock(return_value=snapshots or [])),
    ]
    with patches[0], patches[1], patches[2]:
        return client.get(_PATH)


def test_agent_activity_returns_only_allowlisted_metadata_and_configuration(client: TestClient) -> None:
    rows = [_capture_row(record_class, payload) for record_class, payload in _ALLOWED_PAYLOADS.items()]
    rows.append(_capture_row("governance_event", {**_ALLOWED_PAYLOADS["governance_event"], "raw_reasoning": "hidden"}))
    rows.append(_capture_row("approval", capture_tombstone_payload(), capture_degraded=True))

    resp = _get_with(client, rows=rows, snapshots=[_snapshot_row()])

    assert resp.status_code == 200
    body = resp.json()
    validated = AgentActivityResponse.model_validate(body)
    assert validated.run_id == _RUN_ID
    assert body["capture_scope"] == "metadata_and_configuration"
    assert body["scope_note"]
    assert body["capture_degraded"] is True
    assert body["capability_deltas_unavailable"] is False
    assert body["degraded_capture_count"] == 2
    assert body["degraded_capture_classes"] == ["approval", "governance_event"]
    assert len(body["configuration_snapshots"]) == 1
    assert body["configuration_snapshots"][0]["fields"] == _ALLOWED_PAYLOADS["configuration_snapshot"]
    assert body["configuration_snapshots"][0]["provenance"] == "observed"
    assert body["configuration_snapshots"][0]["capture_degraded"] is False
    assert len(body["governance_events"]) == 2
    rogue = body["governance_events"][1]
    assert rogue["capture_degraded"] is True
    assert not rogue["fields"]
    assert rogue["provenance"] is None
    assert len(body["tool_calls"]) == 1
    assert body["tool_calls"][0]["provenance"] == "reported"
    assert len(body["model_calls"]) == 1
    assert body["model_calls"][0]["fields"]["served_model_id"] == "provider/model-a"
    assert len(body["approvals"]) == 2
    assert body["approvals"][0]["fields"] == _ALLOWED_PAYLOADS["approval"]
    assert body["approvals"][1]["capture_degraded"] is True
    assert not body["approvals"][1]["fields"]
    assert len(body["policy_decisions"]) == 1
    assert body["policy_decisions"][0]["fields"]["action"] == "block"
    assert len(body["capability_deltas"]) == 1
    delta = body["capability_deltas"][0]
    assert delta["capability"] == "work_item.list"
    assert delta["requirement"] == "optional"
    serialized = json.dumps(body)
    assert "raw_reasoning" not in serialized
    assert "hidden" not in serialized
    assert "tombstone" not in serialized


def test_bind_agent_activity_audit_resource_ignores_a_missing_run_id() -> None:
    request = SimpleNamespace(path_params={}, state=SimpleNamespace())

    _bind_agent_activity_audit_resource(request)

    assert not hasattr(request.state, "audit_resource_id")


def test_bind_agent_activity_audit_resource_binds_the_run_id_when_present() -> None:
    request = SimpleNamespace(path_params={"run_id": _RUN_ID}, state=SimpleNamespace())

    _bind_agent_activity_audit_resource(request)

    assert request.state.audit_resource_id == str(_RUN_ID)


def test_agent_activity_access_is_attributed_to_the_actor_and_run(client: TestClient) -> None:
    audit = AsyncMock()
    with patch("farna.core.audit_coverage.append_audit_event", new=audit):
        response = _get_with(client, rows=[])

    assert response.status_code == 200
    audit.assert_awaited_once()
    audit_kwargs = audit.await_args.kwargs
    assert audit_kwargs["actor_user_id"] == _USER_ID
    assert audit_kwargs["org_id"] == _ORG_ID
    assert audit_kwargs["event_type"] == "run_agent_activity_viewed"
    assert audit_kwargs["resource_type"] == "run"
    assert audit_kwargs["resource_id"] == _RUN_ID
    assert audit_kwargs["payload_json"]["outcome"] == "success"


def test_agent_activity_view_is_refused_when_audit_append_fails(client: TestClient) -> None:
    failing_append = AsyncMock(side_effect=RuntimeError("audit store unavailable"))
    with patch("farna.core.audit_coverage._append_isolated_or_raise", new=failing_append):
        response = _get_with(client, rows=[])

    assert response.status_code == 500
    assert "configuration_snapshots" not in response.text
    failing_append.assert_awaited_once()


def test_agent_activity_denied_read_records_attempt_with_run_id() -> None:
    audit = AsyncMock()
    client = _build_client("viewer")
    try:
        with patch("farna.core.audit_coverage.append_audit_event_isolated", new=audit):
            response = _get_with(client, rows=[])
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    audit.assert_awaited_once()
    audit_kwargs = audit.await_args.kwargs
    assert audit_kwargs["event_type"] == "run_agent_activity_viewed"
    assert audit_kwargs["resource_id"] == _RUN_ID
    assert audit_kwargs["payload"]["outcome"] == "error"


def test_agent_activity_empty_run_returns_empty_sections_without_degraded_state(client: TestClient) -> None:
    resp = _get_with(client, rows=[])

    assert resp.status_code == 200
    body = resp.json()
    assert body["capture_degraded"] is False
    assert body["capability_deltas_unavailable"] is False
    assert body["degraded_capture_count"] == 0
    assert not body["degraded_capture_classes"]
    for section in (
        "configuration_snapshots",
        "governance_events",
        "tool_calls",
        "model_calls",
        "approvals",
        "policy_decisions",
        "capability_deltas",
    ):
        assert not body[section]


def test_agent_activity_missing_or_out_of_scope_run_returns_404(client: TestClient) -> None:
    list_mock = AsyncMock(return_value=[])
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.list_observation_captures", new=list_mock),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Run not found"
    list_mock.assert_not_awaited()


def test_agent_activity_database_error_returns_503(client: TestClient) -> None:
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_observation_captures", new=AsyncMock(side_effect=SQLAlchemyError("database unavailable"))),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Database temporarily unavailable."


def test_agent_activity_unknown_capture_class_is_withheld_and_marks_degraded(client: TestClient) -> None:
    rows = [_capture_row("raw_runtime_state", {"value": "never-shown"})]
    resp = _get_with(client, rows=rows)

    assert resp.status_code == 200
    body = resp.json()
    assert body["capture_degraded"] is True
    assert body["degraded_capture_count"] == 1
    assert body["degraded_capture_classes"] == ["unknown"]
    assert "raw_runtime_state" not in json.dumps(body)
    assert "never-shown" not in json.dumps(body)


@pytest.mark.parametrize("role", ["viewer", "runner", "operator"])
def test_agent_activity_denies_general_roles(role: str) -> None:
    client = _build_client(role)
    try:
        resp = _get_with(client, rows=[])
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 403
    assert RUNS_AGENT_ACTIVITY_PERMISSION in resp.json()["detail"]


def test_agent_activity_permission_is_dedicated_admin_and_non_delegable() -> None:
    assert RUNS_AGENT_ACTIVITY_PERMISSION == "runs.agent_activity.read"
    assert PERMISSIONS[RUNS_AGENT_ACTIVITY_PERMISSION] == "admin"
    assert resolve_required(RUNS_AGENT_ACTIVITY_PERMISSION) == "admin"
    assert is_delegable(RUNS_AGENT_ACTIVITY_PERMISSION) is False
    assert RUNS_AGENT_ACTIVITY_PERMISSION != "run.status"
    assert assert_org_role("admin", "admin", RUNS_AGENT_ACTIVITY_PERMISSION) is None
    for role in ("viewer", "runner", "operator"):
        with pytest.raises(PermissionDenied):
            assert_org_role(role, "admin", RUNS_AGENT_ACTIVITY_PERMISSION)


@pytest.mark.asyncio
async def test_load_binding_snapshot_rows_queries_snapshot_rows_for_the_run() -> None:
    snapshot = _snapshot_row()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [snapshot]
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)

    rows = await _load_binding_snapshot_rows(session, _RUN_ID)

    assert rows == [snapshot]
    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0]
    compiled = statement.compile()
    sql = str(compiled)
    assert _RUN_ID in compiled.params.values()
    assert "run_binding_snapshots.run_id = " in sql
    assert "ORDER BY run_binding_snapshots.slot ASC" in sql


def test_agent_activity_scopes_both_reads_to_the_requested_run(client: TestClient) -> None:
    load_run = AsyncMock(return_value=_make_run())
    list_captures = AsyncMock(return_value=[])
    snapshot_rows = AsyncMock(return_value=[])
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=load_run),
        patch(f"{_MODULE}.list_observation_captures", new=list_captures),
        patch(f"{_MODULE}._load_binding_snapshot_rows", new=snapshot_rows),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 200
    assert load_run.await_args.args[2] == _RUN_ID
    assert list_captures.await_args.kwargs == {"run_id": _RUN_ID}
    assert snapshot_rows.await_args.args[1] == _RUN_ID


def test_agent_activity_snapshot_read_failure_surfaces_unavailable(client: TestClient) -> None:
    list_captures = AsyncMock(
        return_value=[_capture_row("configuration_snapshot", _ALLOWED_PAYLOADS["configuration_snapshot"])],
    )
    failing_snapshot = AsyncMock(side_effect=RuntimeError("snapshot store unavailable"))
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_observation_captures", new=list_captures),
        patch(f"{_MODULE}._load_binding_snapshot_rows", new=failing_snapshot),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["capability_deltas_unavailable"] is True
    assert not body["capability_deltas"]
    assert body["capture_degraded"] is False
    assert len(body["configuration_snapshots"]) == 1
    failing_snapshot.assert_awaited_once()


def test_agent_activity_snapshot_query_failure_is_caught_inside_its_transaction() -> None:
    session = _make_session()
    default_result = session.execute.return_value
    snapshot_queries: list[str] = []

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        rendered = str(statement)
        if "run_binding_snapshots" in rendered:
            snapshot_queries.append(rendered)
            raise RuntimeError("snapshot store unavailable")
        return default_result

    session.execute = AsyncMock(side_effect=execute)
    client = _build_client("admin", session)
    try:
        with (
            patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
            patch(
                f"{_MODULE}.list_observation_captures",
                new=AsyncMock(return_value=[_capture_row("configuration_snapshot", _ALLOWED_PAYLOADS["configuration_snapshot"])]),
            ),
        ):
            resp = client.get(_PATH)
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["capability_deltas_unavailable"] is True
    assert not body["capability_deltas"]
    assert body["capture_degraded"] is False
    assert len(body["configuration_snapshots"]) == 1
    assert len(snapshot_queries) == 1


def test_agent_activity_malformed_snapshot_delta_surfaces_unavailable(client: TestClient) -> None:
    malformed_snapshot = SimpleNamespace(slot="tracker", capability_deltas=[{"capability": "work_item.list"}])
    resp = _get_with(client, rows=[], snapshots=[malformed_snapshot])

    assert resp.status_code == 200
    body = resp.json()
    assert not body["capability_deltas"]
    assert body["capability_deltas_unavailable"] is True
    assert body["capture_degraded"] is False
