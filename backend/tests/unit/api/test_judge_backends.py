"""Unit/route tests for the typed judge backend registry (ADR 066 S3)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

import farna.api.routes.judge_backends as judge_routes
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_plan_context_any_credential
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.audit_coverage import audit_session
from farna.core.check_engine.typed_judge_jev import JevProbeResult
from farna.core.secrets_backend import CredentialReferenceError
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.model_backend import ModelBackend
from farna.db.models.organisation import Organisation
from farna.db.models.typed_judge_backend import TypedJudgeBackend
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_ORG_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_USER_A = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_USER_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_MB_ACTIVE_A = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_MB_INACTIVE_A = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_MB_ACTIVE_B = uuid.UUID("00000000-0000-0000-0000-0000000000c3")

_SECRET_VALUE = "sk-live-jev-secret-never-serialize"
_SECRET_REF = "secretref://jev-key"
_BASE = "/api/v1/judge-backends"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
        csrf_enabled=False,
    )


class _PlanStub:
    """Plan context stub: typed_judge follows the supplied default, others on."""

    def __init__(self, typed_judge_enabled: bool) -> None:
        self._typed_judge_enabled = typed_judge_enabled

    def feature_enabled(self, name: str) -> bool:
        if name == "typed_judge":
            return self._typed_judge_enabled
        return True

    def tier(self) -> str:
        return "community"


def _principal(role: str, *, org_id: uuid.UUID = _ORG_A, account_id: uuid.UUID = _USER_A) -> TenantPrincipal:
    return TenantPrincipal(username=f"{role}@test", organisation_id=org_id, account_id=account_id, org_role=role)


@pytest_asyncio.fixture
async def maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [
        Organisation.__table__,
        Account.__table__,
        ModelBackend.__table__,
        TypedJudgeBackend.__table__,
        AuditEvent.__table__,
        AuditChainHead.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=_ORG_A, name="Org A", slug="judge-org-a", settings_json={}))
        session.add(Organisation(id=_ORG_B, name="Org B", slug="judge-org-b", settings_json={}))
        session.add(Account(id=_USER_A, email="judge-a@test", display_name="Judge A", auth_provider="local"))
        session.add(Account(id=_USER_B, email="judge-b@test", display_name="Judge B", auth_provider="local"))
        for mb_id, org_id, account_id, name, status in [
            (_MB_ACTIVE_A, _ORG_A, _USER_A, "Active A", "active"),
            (_MB_INACTIVE_A, _ORG_A, _USER_A, "Inactive A", "inactive"),
            (_MB_ACTIVE_B, _ORG_B, _USER_B, "Active B", "active"),
        ]:
            session.add(
                ModelBackend(
                    id=mb_id,
                    organisation_id=org_id,
                    name=name,
                    display_name=name,
                    provider="openai",
                    model_id="gpt-4",
                    credentials_ciphertext=b"encrypted",
                    default_params={},
                    account_id=account_id,
                    status=status,
                )
            )
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fake_secrets_and_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_resolve(_backend: object, reference: str) -> str:
        if reference == _SECRET_REF:
            return _SECRET_VALUE
        key = reference.removeprefix("secretref://")
        raise CredentialReferenceError(key, "vault key not found in this organisation")

    async def _fake_probe(*, api_key: str, base_url: str | None = None, timeout_seconds: float = 10.0) -> JevProbeResult:
        return JevProbeResult(ok=True, detail="Jev backend reachable")

    monkeypatch.setattr(judge_routes, "create_secrets_backend", lambda **kwargs: object())
    monkeypatch.setattr(judge_routes, "resolve_credential_reference", _fake_resolve)
    monkeypatch.setattr(judge_routes, "probe_jev_backend", _fake_probe)


@asynccontextmanager
async def _client(
    maker: async_sessionmaker[AsyncSession],
    *,
    role: str = "operator",
    org_id: uuid.UUID = _ORG_A,
    account_id: uuid.UUID = _USER_A,
    typed_judge_plan_enabled: bool = True,
) -> AsyncGenerator[AsyncClient, None]:
    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    async def _audit_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    principal = _principal(role, org_id=org_id, account_id=account_id)
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[audit_session] = _audit_session
    app.dependency_overrides[_get_engine] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=org_id,
        account_id=account_id,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal
    mock_plan = _PlanStub(typed_judge_plan_enabled)
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    app.dependency_overrides[get_plan_context_any_credential] = lambda: mock_plan
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _make_decision_model(
    client: AsyncClient,
    *,
    name: str = "Jev Judge",
    credential_secret_key: str = "jev-key",
    status: str = "inactive",
    base_url: str | None = None,
    cost_per_call_usd: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "kind": "decision_model",
        "credential_secret_key": credential_secret_key,
        "status": status,
    }
    if base_url is not None:
        payload["base_url"] = base_url
    if cost_per_call_usd is not None:
        payload["cost_per_call_usd"] = cost_per_call_usd
    resp = await client.post(_BASE, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _make_model_backend_judge(
    client: AsyncClient,
    *,
    name: str = "Model Judge",
    model_backend_id: str = str(_MB_ACTIVE_A),
    status: str = "inactive",
) -> dict[str, Any]:
    resp = await client.post(
        _BASE,
        json={
            "name": name,
            "kind": "model_backend",
            "model_backend_id": model_backend_id,
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _set_org_settings(
    maker: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    settings_json: dict[str, Any],
) -> None:
    async with maker() as session, session.begin():
        org = await session.get(Organisation, org_id)
        assert org is not None
        org.settings_json = settings_json


async def _audit_events(maker: async_sessionmaker[AsyncSession], resource_id: str) -> list[AuditEvent]:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        stmt = select(AuditEvent).where(AuditEvent.resource_id == uuid.UUID(resource_id)).order_by(AuditEvent.created_at)
        return list((await session.execute(stmt)).scalars())


async def _load_row(maker: async_sessionmaker[AsyncSession], backend_id: str) -> TypedJudgeBackend | None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        return await session.get(TypedJudgeBackend, uuid.UUID(backend_id))


def test_permission_registry_keys() -> None:
    from farna.auth.permissions import PERMISSIONS

    assert PERMISSIONS["judge.backend.read"] == "viewer"
    assert PERMISSIONS["judge.backend.manage"] == "operator"
    assert [key for key in PERMISSIONS if key.startswith("judge.")] == [
        "judge.backend.read",
        "judge.backend.manage",
    ]


@pytest.mark.asyncio
async def test_every_route_refuses_when_typed_judge_flag_is_off(maker: async_sessionmaker[AsyncSession]) -> None:
    missing_id = uuid.uuid4()
    async with _client(maker, typed_judge_plan_enabled=False) as client:
        listed = await client.get(_BASE)
        created = await client.post(
            _BASE,
            json={"name": "Blocked Judge", "kind": "decision_model", "credential_secret_key": "jev-key"},
        )
        got = await client.get(f"{_BASE}/{missing_id}")
        patched = await client.patch(f"{_BASE}/{missing_id}", json={"name": "Renamed"})
        deleted = await client.delete(f"{_BASE}/{missing_id}")
        probed = await client.post(f"{_BASE}/{missing_id}/probe")
        activated = await client.post(f"{_BASE}/{missing_id}/activate")
    for response in (listed, created, got, patched, deleted, probed, activated):
        assert response.status_code == 402


@pytest.mark.asyncio
async def test_org_override_enables_the_typed_judge_routes(maker: async_sessionmaker[AsyncSession]) -> None:
    await _set_org_settings(maker, _ORG_A, {"feature_overrides": {"typed_judge": True}})
    async with _client(maker, typed_judge_plan_enabled=False) as client:
        listed = await client.get(_BASE)
        created = await _make_decision_model(client, name="Org Enabled Judge")
    assert listed.status_code == 200
    assert listed.json()["total"] == 0
    assert created["kind"] == "decision_model"


@pytest.mark.asyncio
async def test_viewer_can_read_but_not_manage(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker, role="operator") as operator_client:
        created = await _make_decision_model(operator_client)
    async with _client(maker, role="viewer") as viewer_client:
        listed = await viewer_client.get(_BASE)
        assert listed.status_code == 200
        assert listed.json()["total"] == 1
        got = await viewer_client.get(f"{_BASE}/{created['id']}")
        assert got.status_code == 200
        denied = await viewer_client.post(
            _BASE,
            json={"name": "Nope", "kind": "decision_model", "credential_secret_key": "jev-key"},
        )
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_create_decision_model_canonicalises_reference_and_hides_secret(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Jev Judge",
                "kind": "decision_model",
                "credential_secret_key": "jev-key",
                "base_url": " https://jev.example.test ",
                "cost_per_call_usd": 0.25,
            },
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["credential_secret_key"] == _SECRET_REF
    assert body["status"] == "inactive"
    assert body["vendor"] == "jev"
    assert body["model_class"] == "system_one"
    assert body["base_url"] == "https://jev.example.test"
    assert body["cost_per_call_usd"] == 0.25
    assert body["model_backend_id"] is None
    assert _SECRET_VALUE not in resp.text


@pytest.mark.asyncio
async def test_create_decision_model_accepts_explicit_secretref(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client, credential_secret_key=_SECRET_REF)
        got = await client.get(f"{_BASE}/{created['id']}")
    assert created["credential_secret_key"] == _SECRET_REF
    assert got.status_code == 200
    assert got.json()["credential_secret_key"] == _SECRET_REF
    assert _SECRET_VALUE not in got.text


@pytest.mark.asyncio
async def test_create_model_backend_judge_and_get(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_model_backend_judge(client)
        listed = await client.get(_BASE)
        got = await client.get(f"{_BASE}/{created['id']}")
    assert created["kind"] == "model_backend"
    assert created["vendor"] is None
    assert created["model_class"] is None
    assert created["credential_secret_key"] is None
    assert created["model_backend_id"] == str(_MB_ACTIVE_A)
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == created["id"]
    assert got.status_code == 200


@pytest.mark.asyncio
async def test_list_is_ordered_by_name(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        await _make_decision_model(client, name="Zeta")
        await _make_decision_model(client, name="Alpha")
        resp = await client.get(_BASE)
    assert resp.status_code == 200
    names = [item["name"] for item in resp.json()["items"]]
    assert names == ["Alpha", "Zeta"]


@pytest.mark.asyncio
async def test_get_other_org_row_is_404(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client)
    async with _client(maker, org_id=_ORG_B, account_id=_USER_B) as client_b:
        got = await client_b.get(f"{_BASE}/{created['id']}")
        listed = await client_b.get(_BASE)
    assert got.status_code == 404
    assert listed.json()["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        ({"name": "MB1", "kind": "model_backend", "model_backend_id": str(_MB_ACTIVE_A), "model_class": "system_one"}, 422),
        ({"name": "MB2", "kind": "model_backend", "model_backend_id": str(_MB_ACTIVE_A), "vendor": "jev"}, 422),
        ({"name": "MB3", "kind": "model_backend", "model_backend_id": str(_MB_ACTIVE_A), "credential_secret_key": "jev-key"}, 422),
        ({"name": "MB4", "kind": "model_backend"}, 422),
        ({"name": "MB5", "kind": "model_backend", "model_backend_id": str(_MB_ACTIVE_B)}, 422),
        ({"name": "D1", "kind": "decision_model", "credential_secret_key": "jev-key", "vendor": "other"}, 422),
        ({"name": "D2", "kind": "decision_model", "credential_secret_key": "jev-key", "model_class": "other"}, 422),
        ({"name": "D3", "kind": "decision_model"}, 422),
        ({"name": "D4", "kind": "decision_model", "credential_secret_key": "   "}, 422),
        ({"name": "D5", "kind": "decision_model", "credential_secret_key": "jev-key", "model_backend_id": str(_MB_ACTIVE_A)}, 422),
        ({"name": "D6", "kind": "decision_model", "credential_secret_key": "secretref://jev-key", "cost_per_call_usd": -1}, 422),
        ({"name": "D7", "kind": "decision_model", "credential_secret_key": "jev-key", "config_json": {}}, 422),
        ({"name": "X", "kind": "other", "credential_secret_key": "jev-key"}, 422),
    ],
    ids=[
        "mb-with-model-class",
        "mb-with-vendor",
        "mb-with-credential",
        "mb-missing-link",
        "mb-foreign-org-link",
        "decision-wrong-vendor",
        "decision-wrong-model-class",
        "decision-missing-credential",
        "decision-blank-credential",
        "decision-with-link",
        "decision-negative-cost",
        "decision-config-json-rejected",
        "unknown-kind",
    ],
)
async def test_create_validation_errors(
    maker: async_sessionmaker[AsyncSession],
    payload: dict[str, Any],
    expected_status: int,
) -> None:
    async with _client(maker) as client:
        resp = await client.post(_BASE, json=payload)
    assert resp.status_code == expected_status, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected_code"),
    [
        ("http://jev.example.test", "insecure_http_not_allowed"),
        ("https://169.254.169.254/latest/meta-data", None),
        ("https://127.0.0.1", None),
        ("https://user:pass@jev.example.test", None),
        ("https://jev.example.test/path?q=1", None),
        ("https://jev.example.test/path#frag", None),
    ],
    ids=["insecure-http", "metadata", "private", "userinfo", "query", "fragment"],
)
async def test_create_decision_model_rejects_an_invalid_base_url(
    maker: async_sessionmaker[AsyncSession],
    base_url: str,
    expected_code: str | None,
) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Bad Endpoint Judge",
                "kind": "decision_model",
                "credential_secret_key": "jev-key",
                "base_url": base_url,
            },
        )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "base_url" in detail
    assert "URL" in detail
    if expected_code is not None:
        assert expected_code in detail
    assert _SECRET_VALUE not in resp.text


@pytest.mark.asyncio
async def test_create_model_backend_judge_rejects_base_url(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Model With Endpoint",
                "kind": "model_backend",
                "model_backend_id": str(_MB_ACTIVE_A),
                "base_url": "https://unused.example.test",
            },
        )
    assert resp.status_code == 422
    assert "base_url" in resp.json()["detail"]
    assert "not allowed for a model_backend judge" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", ["https://new.example.test", None], ids=["value", "null"])
async def test_patch_model_backend_judge_rejects_base_url(
    maker: async_sessionmaker[AsyncSession],
    base_url: str | None,
) -> None:
    async with _client(maker) as client:
        created = await _make_model_backend_judge(client)
        resp = await client.patch(f"{_BASE}/{created['id']}", json={"base_url": base_url})
    assert resp.status_code == 422
    assert "base_url" in resp.json()["detail"]
    assert "not allowed for a model_backend judge" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://jev.example.test",
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1",
        "https://jev.example.test/path?q=1",
    ],
    ids=["insecure-http", "metadata", "private", "query"],
)
async def test_patch_decision_model_rejects_an_invalid_base_url_and_leaves_row_unchanged(
    maker: async_sessionmaker[AsyncSession],
    base_url: str,
) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client, base_url="https://old.example.test")
        resp = await client.patch(f"{_BASE}/{created['id']}", json={"base_url": base_url})
    assert resp.status_code == 422
    assert "base_url" in resp.json()["detail"]
    row = await _load_row(maker, created["id"])
    assert row is not None
    assert row.base_url == "https://old.example.test"


async def _decision_rows_by_name(maker: async_sessionmaker[AsyncSession], name: str) -> list[TypedJudgeBackend]:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        stmt = select(TypedJudgeBackend).where(TypedJudgeBackend.name == name)
        return list((await session.execute(stmt)).scalars())


@pytest.mark.asyncio
async def test_create_active_second_decision_model_is_409_and_leaves_it_inactive(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="First Active", status="active")
        second = await client.post(
            _BASE,
            json={
                "name": "Second Active",
                "kind": "decision_model",
                "credential_secret_key": "jev-key",
                "status": "active",
            },
        )
    assert first["status"] == "active"
    assert second.status_code == 409
    assert "only one active decision_model judge backend is allowed" in second.text
    created = await _decision_rows_by_name(maker, "Second Active")
    assert len(created) == 1
    assert created[0].status == "inactive"
    first_row = await _load_row(maker, first["id"])
    assert first_row is not None
    assert first_row.status == "active"


@pytest.mark.asyncio
async def test_activating_a_second_decision_model_is_409_and_keeps_the_first_active(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="First Active", status="active")
        second = await _make_decision_model(client, name="Second Inactive")
        activated = await client.post(f"{_BASE}/{second['id']}/activate")
    assert activated.status_code == 409
    assert "only one active decision_model judge backend is allowed" in activated.text
    second_row = await _load_row(maker, second["id"])
    assert second_row is not None
    assert second_row.status == "inactive"
    first_row = await _load_row(maker, first["id"])
    assert first_row is not None
    assert first_row.status == "active"


@pytest.mark.asyncio
async def test_patching_a_second_decision_model_active_is_409_and_keeps_the_first_active(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="First Active", status="active")
        second = await _make_decision_model(client, name="Second Inactive")
        patched = await client.patch(f"{_BASE}/{second['id']}", json={"status": "active"})
    assert patched.status_code == 409
    assert "only one active decision_model judge backend is allowed" in patched.text
    second_row = await _load_row(maker, second["id"])
    assert second_row is not None
    assert second_row.status == "inactive"
    first_row = await _load_row(maker, first["id"])
    assert first_row is not None
    assert first_row.status == "active"


async def _activate_second_decision_row(maker: async_sessionmaker[AsyncSession], backend_id: str) -> None:
    """Activate another decision_model row from a separate session/transaction."""
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        row = await session.get(TypedJudgeBackend, uuid.UUID(backend_id))
        assert row is not None
        row.status = "active"


async def _active_decision_model_ids(maker: async_sessionmaker[AsyncSession]) -> list[uuid.UUID]:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        stmt = select(TypedJudgeBackend).where(
            TypedJudgeBackend.kind == "decision_model",
            TypedJudgeBackend.status == "active",
        )
        return [row.id for row in (await session.execute(stmt)).scalars()]


@pytest.mark.asyncio
async def test_activating_decision_model_race_returns_409_and_keeps_one_active(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A competing activation during the probe is caught by the partial unique index."""
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="Race First")
        second = await _make_decision_model(client, name="Race Second")

    async def _racing_probe(**kwargs: Any) -> JevProbeResult:
        await _activate_second_decision_row(maker, second["id"])
        return JevProbeResult(ok=True, detail="Jev backend reachable")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _racing_probe)
    async with _client(maker) as client:
        response = await client.post(f"{_BASE}/{first['id']}/activate")

    assert response.status_code == 409, response.text
    assert "already exists; only one active decision_model judge backend is allowed" in response.text
    first_row = await _load_row(maker, first["id"])
    assert first_row is not None
    assert first_row.status == "inactive"
    assert await _active_decision_model_ids(maker) == [uuid.UUID(second["id"])]


@pytest.mark.asyncio
async def test_create_active_decision_model_race_returns_409_and_leaves_new_row_inactive(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client(maker) as client:
        existing = await _make_decision_model(client, name="Existing Inactive")

    async def _racing_probe(**kwargs: Any) -> JevProbeResult:
        await _activate_second_decision_row(maker, existing["id"])
        return JevProbeResult(ok=True, detail="Jev backend reachable")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _racing_probe)
    async with _client(maker) as client:
        response = await client.post(
            _BASE,
            json={
                "name": "Race Created Active",
                "kind": "decision_model",
                "credential_secret_key": "jev-key",
                "status": "active",
            },
        )

    assert response.status_code == 409, response.text
    assert "already exists; only one active decision_model judge backend is allowed" in response.text
    created = await _decision_rows_by_name(maker, "Race Created Active")
    assert len(created) == 1
    assert created[0].status == "inactive"
    assert await _active_decision_model_ids(maker) == [uuid.UUID(existing["id"])]


@pytest.mark.asyncio
async def test_patching_decision_model_active_race_returns_409_and_keeps_one_active(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="Patch Race First")
        second = await _make_decision_model(client, name="Patch Race Second")

    async def _racing_probe(**kwargs: Any) -> JevProbeResult:
        await _activate_second_decision_row(maker, second["id"])
        return JevProbeResult(ok=True, detail="Jev backend reachable")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _racing_probe)
    async with _client(maker) as client:
        response = await client.patch(f"{_BASE}/{first['id']}", json={"status": "active"})

    assert response.status_code == 409, response.text
    assert "already exists; only one active decision_model judge backend is allowed" in response.text
    first_row = await _load_row(maker, first["id"])
    assert first_row is not None
    assert first_row.status == "inactive"
    assert await _active_decision_model_ids(maker) == [uuid.UUID(second["id"])]


@pytest.mark.asyncio
async def test_patch_name_race_integrity_error_is_not_mislabelled_as_decision_model_conflict(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrelated unique violation re-raises to the generic 409 handler."""
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="Name Race A")
        await _make_decision_model(client, name="Name Race B")

    async def _never_taken(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(judge_routes, "_name_taken", _never_taken)
    async with _client(maker) as client:
        response = await client.patch(f"{_BASE}/{first['id']}", json={"name": "Name Race B"})

    assert response.status_code == 409
    assert "only one active decision_model judge backend is allowed" not in response.text
    row = await _load_row(maker, first["id"])
    assert row is not None
    assert row.name == "Name Race A"


def test_one_active_decision_model_conflict_detection_shapes() -> None:
    postgres_shape = IntegrityError(
        "UPDATE typed_judge_backends SET status = 'active'",
        {},
        Exception('duplicate key value violates unique constraint "uq_typed_judge_backends_one_active_decision_model"'),
    )
    sqlite_columns_shape = IntegrityError(
        "UPDATE typed_judge_backends SET status = 'active'",
        {},
        Exception("UNIQUE constraint failed: typed_judge_backends.organisation_id, typed_judge_backends.vendor, typed_judge_backends.model_class"),
    )
    name_shape = IntegrityError(
        "UPDATE typed_judge_backends SET name = 'x'",
        {},
        Exception("UNIQUE constraint failed: typed_judge_backends.organisation_id, typed_judge_backends.name"),
    )
    assert judge_routes._is_one_active_decision_model_conflict(postgres_shape) is True
    assert judge_routes._is_one_active_decision_model_conflict(sqlite_columns_shape) is True
    assert judge_routes._is_one_active_decision_model_conflict(name_shape) is False


@pytest.mark.asyncio
async def test_probe_and_activate_reraises_an_unrelated_integrity_error(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client(maker) as client:
        created = await _make_model_backend_judge(client, name="Unrelated Integrity")

    real_load = judge_routes._load_row
    calls = {"count": 0}

    async def _failing_load(session: AsyncSession, org_id: uuid.UUID, backend_id: uuid.UUID) -> TypedJudgeBackend | None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise IntegrityError(
                "UPDATE typed_judge_backends SET status = 'active'",
                {},
                Exception("UNIQUE constraint failed: typed_judge_backends.organisation_id, typed_judge_backends.name"),
            )
        return await real_load(session, org_id, backend_id)

    async def _ok_probe(*args: Any, **kwargs: Any) -> JevProbeResult:
        return JevProbeResult(ok=True, detail="ok")

    monkeypatch.setattr(judge_routes, "_load_row", _failing_load)
    monkeypatch.setattr(judge_routes, "_probe_backend", _ok_probe)
    async with maker() as session:
        with pytest.raises(IntegrityError):
            await judge_routes._probe_and_activate(
                session,
                _make_settings(),
                _principal("operator"),
                uuid.UUID(created["id"]),
                kind="model_backend",
                model_backend_id=_MB_ACTIVE_A,
                credential_secret_key=None,
                base_url=None,
            )
    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_duplicate_name_is_409(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        await _make_decision_model(client, name="Same Name")
        resp = await client.post(
            _BASE,
            json={"name": "Same Name", "kind": "decision_model", "credential_secret_key": "jev-key"},
        )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_activation_decision_model_success_audits_and_hides_secret(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    async def _probe(**kwargs: Any) -> JevProbeResult:
        seen.append(kwargs)
        return JevProbeResult(ok=True, detail="Jev backend reachable")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _probe)
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        activated = await client.post(f"{_BASE}/{created['id']}/activate")
    assert activated.status_code == 200, activated.text
    body = activated.json()
    assert body["status"] == "active"
    assert body["credential_secret_key"] == _SECRET_REF
    assert _SECRET_VALUE not in activated.text
    assert len(seen) == 1
    assert seen[0]["api_key"] == _SECRET_VALUE
    events = await _audit_events(maker, created["id"])
    event_types = [event.event_type for event in events]
    assert "judge_backend_created" in event_types
    assert "judge_backend_updated" in event_types
    serialised = json.dumps([event.payload_json for event in events])
    assert _SECRET_VALUE not in serialised


@pytest.mark.asyncio
async def test_activation_decision_model_probe_failure_leaves_inactive(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _probe(**kwargs: Any) -> JevProbeResult:
        return JevProbeResult(ok=False, detail="The optional 'jev' extra is not installed")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _probe)
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        activated = await client.post(f"{_BASE}/{created['id']}/activate")
    assert activated.status_code == 422
    assert "optional 'jev' extra" in activated.text
    row = await _load_row(maker, created["id"])
    assert row is not None
    assert row.status == "inactive"


@pytest.mark.asyncio
async def test_create_active_success_sets_active(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        rescued = await _make_decision_model(client, name="Active On Create", status="active")
        listed = await client.get(_BASE)
    assert rescued["status"] == "active"
    events = await _audit_events(maker, rescued["id"])
    event_types = [event.event_type for event in events]
    assert "judge_backend_created" in event_types
    assert "judge_backend_updated" in event_types
    assert listed.json()["total"] == 1


@pytest.mark.asyncio
async def test_create_active_probe_failure_keeps_row_inactive(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _probe(**kwargs: Any) -> JevProbeResult:
        return JevProbeResult(ok=False, detail="credentials rejected")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _probe)
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Fails Active",
                "kind": "decision_model",
                "credential_secret_key": "jev-key",
                "status": "active",
            },
        )
    assert resp.status_code == 422
    assert "credentials rejected" in resp.text
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_A)
        rows = list((await session.execute(select(TypedJudgeBackend).where(TypedJudgeBackend.name == "Fails Active"))).scalars())
    assert len(rows) == 1
    assert rows[0].status == "inactive"


@pytest.mark.asyncio
async def test_create_active_missing_secret_fails_422(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Missing Secret Active",
                "kind": "decision_model",
                "credential_secret_key": "missing-key",
                "status": "active",
            },
        )
    assert resp.status_code == 422
    assert "vault key" in resp.text


@pytest.mark.asyncio
async def test_probe_endpoint_reports_ok_and_404(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_model_backend_judge(client)
        probe = await client.post(f"{_BASE}/{created['id']}/probe")
        missing = await client.post(f"{_BASE}/{uuid.uuid4()}/probe")
    assert probe.status_code == 200
    assert probe.json()["ok"] is True
    assert probe.json()["detail"] == "linked model backend 'Active A' is active"
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_model_backend_activation_requires_active_link(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        active_row = await _make_model_backend_judge(client, name="Active Link", model_backend_id=str(_MB_ACTIVE_A))
        inactive_row = await _make_model_backend_judge(client, name="Inactive Link", model_backend_id=str(_MB_INACTIVE_A))
        ok = await client.post(f"{_BASE}/{active_row['id']}/activate")
        bad = await client.post(f"{_BASE}/{inactive_row['id']}/activate")
        probe_inactive = await client.post(f"{_BASE}/{inactive_row['id']}/probe")
    assert ok.status_code == 200
    assert ok.json()["status"] == "active"
    assert bad.status_code == 422
    assert "not active" in bad.text
    assert probe_inactive.status_code == 200
    assert probe_inactive.json()["ok"] is False
    row = await _load_row(maker, inactive_row["id"])
    assert row is not None
    assert row.status == "inactive"


@pytest.mark.asyncio
async def test_patch_update_fields_and_audit(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        updated = await client.patch(
            f"{_BASE}/{created['id']}",
            json={
                "name": "Renamed Judge",
                "base_url": "https://new.example.test",
                "cost_per_call_usd": 1.5,
                "credential_secret_key": "secretref://jev-key",
            },
        )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["name"] == "Renamed Judge"
    assert body["base_url"] == "https://new.example.test"
    assert body["cost_per_call_usd"] == 1.5
    assert body["status"] == "inactive"
    events = await _audit_events(maker, created["id"])
    assert any(event.event_type == "judge_backend_updated" for event in events)
    serialised = json.dumps([event.payload_json for event in events])
    assert _SECRET_VALUE not in serialised


@pytest.mark.asyncio
async def test_patch_disable_active_audits_disabled(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client, status="active")
        disabled = await client.patch(f"{_BASE}/{created['id']}", json={"status": "inactive"})
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "inactive"
    events = await _audit_events(maker, created["id"])
    assert any(event.event_type == "judge_backend_disabled" for event in events)


@pytest.mark.asyncio
async def test_patch_activate_probe_failure_leaves_inactive(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _probe(**kwargs: Any) -> JevProbeResult:
        return JevProbeResult(ok=False, detail="probe refused")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _probe)
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        resp = await client.patch(f"{_BASE}/{created['id']}", json={"status": "active"})
    assert resp.status_code == 422
    assert "probe refused" in resp.text
    row = await _load_row(maker, created["id"])
    assert row is not None
    assert row.status == "inactive"


@pytest.mark.asyncio
async def test_patch_activate_success(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        resp = await client.patch(f"{_BASE}/{created['id']}", json={"status": "active"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        ({"kind": "model_backend"}, 422),
        ({"vendor": "jev"}, 422),
        ({"model_class": "system_one"}, 422),
        ({"name": "   "}, 422),
        ({"name": None}, 422),
        ({"status": None}, 422),
    ],
)
async def test_patch_rejects_immutable_or_invalid_fields(
    maker: async_sessionmaker[AsyncSession],
    payload: dict[str, Any],
    expected_status: int,
) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        resp = await client.patch(f"{_BASE}/{created['id']}", json=payload)
    assert resp.status_code == expected_status


@pytest.mark.asyncio
async def test_patch_decision_model_rejects_model_backend_and_credential_on_model_kind(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        decision = await _make_decision_model(client)
        model = await _make_model_backend_judge(client)
        bad_decision = await client.patch(f"{_BASE}/{decision['id']}", json={"model_backend_id": str(_MB_ACTIVE_A)})
        bad_model = await client.patch(f"{_BASE}/{model['id']}", json={"credential_secret_key": "jev-key"})
    assert bad_decision.status_code == 422
    assert bad_model.status_code == 422


@pytest.mark.asyncio
async def test_patch_changes_model_backend_link_and_rejects_foreign_link(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _client(maker) as client:
        created = await _make_model_backend_judge(client, model_backend_id=str(_MB_ACTIVE_A))
        changed = await client.patch(f"{_BASE}/{created['id']}", json={"model_backend_id": str(_MB_INACTIVE_A)})
        foreign = await client.patch(f"{_BASE}/{created['id']}", json={"model_backend_id": str(_MB_ACTIVE_B)})
    assert changed.status_code == 200
    assert changed.json()["model_backend_id"] == str(_MB_INACTIVE_A)
    assert foreign.status_code == 422


@pytest.mark.asyncio
async def test_patch_duplicate_name_is_409(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        first = await _make_decision_model(client, name="First")
        await _make_decision_model(client, name="Second")
        resp = await client.patch(f"{_BASE}/{first['id']}", json={"name": "Second"})
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_delete_disables_and_404_other_org(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client, status="active")
        deleted = await client.delete(f"{_BASE}/{created['id']}")
        missing = await client.delete(f"{_BASE}/{uuid.uuid4()}")
        got = await client.get(f"{_BASE}/{created['id']}")
    assert deleted.status_code == 204
    assert missing.status_code == 404
    assert got.json()["status"] == "inactive"
    events = await _audit_events(maker, created["id"])
    assert any(event.event_type == "judge_backend_disabled" for event in events)
    async with _client(maker, org_id=_ORG_B, account_id=_USER_B) as client_b:
        foreign_delete = await client_b.delete(f"{_BASE}/{created['id']}")
    assert foreign_delete.status_code == 404


@pytest.mark.asyncio
async def test_create_decision_model_valid_explicit_vendor_and_class(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Explicit",
                "kind": "decision_model",
                "vendor": "jev",
                "model_class": "system_one",
                "credential_secret_key": "jev-key",
                "base_url": "   ",
            },
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["base_url"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credential",
    ["secretref://", "bad key", "k" * 250],
    ids=["empty-key", "whitespace-key", "too-long-canonical"],
)
async def test_create_rejects_bad_credential_references(
    maker: async_sessionmaker[AsyncSession],
    credential: str,
) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={"name": "Bad Ref", "kind": "decision_model", "credential_secret_key": credential},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_patch_clears_optional_fields_and_handles_empty_patch(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        created = await _make_decision_model(client, base_url="https://old.example.test", cost_per_call_usd=2.0)
        cleared = await client.patch(f"{_BASE}/{created['id']}", json={"base_url": None, "cost_per_call_usd": None})
        empty = await client.patch(f"{_BASE}/{created['id']}", json={})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["base_url"] is None
    assert cleared.json()["cost_per_call_usd"] is None
    assert empty.status_code == 200


@pytest.mark.asyncio
async def test_patch_rejects_null_required_fields(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        decision = await _make_decision_model(client)
        model = await _make_model_backend_judge(client)
        bad_cred = await client.patch(f"{_BASE}/{decision['id']}", json={"credential_secret_key": None})
        bad_link = await client.patch(f"{_BASE}/{model['id']}", json={"model_backend_id": None})
    assert bad_cred.status_code == 422
    assert bad_link.status_code == 422


@pytest.mark.asyncio
async def test_patch_active_backend_probes_on_capability_change(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def _probe(**kwargs: Any) -> JevProbeResult:
        calls.append(kwargs)
        return JevProbeResult(ok=True, detail="ok")

    monkeypatch.setattr(judge_routes, "probe_jev_backend", _probe)
    async with _client(maker) as client:
        created = await _make_decision_model(client, status="active")
        assert len(calls) == 1
        changed = await client.patch(f"{_BASE}/{created['id']}", json={"base_url": "https://new.example.test"})
        renamed = await client.patch(f"{_BASE}/{created['id']}", json={"name": "Renamed Active"})
    assert changed.status_code == 200
    assert renamed.status_code == 200
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_create_active_model_backend_success(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _client(maker) as client:
        resp = await client.post(
            _BASE,
            json={
                "name": "Active Model Judge",
                "kind": "model_backend",
                "model_backend_id": str(_MB_ACTIVE_A),
                "status": "active",
            },
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "active"


@pytest.mark.asyncio
async def test_probe_decision_model_generic_resolution_error(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(_backend: object, _reference: str) -> str:
        raise RuntimeError("vault backend failure")

    monkeypatch.setattr(judge_routes, "resolve_credential_reference", _boom)
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        resp = await client.post(f"{_BASE}/{created['id']}/probe")
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert "RuntimeError" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_probe_decision_model_empty_resolved_value(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _empty(_backend: object, _reference: str) -> None:
        return None

    monkeypatch.setattr(judge_routes, "resolve_credential_reference", _empty)
    async with _client(maker) as client:
        created = await _make_decision_model(client)
        resp = await client.post(f"{_BASE}/{created['id']}/probe")
    assert resp.status_code == 200
    assert resp.json()["ok"] is False


@pytest.mark.asyncio
async def test_probe_helpers_cover_missing_inputs_and_unknown_kind(maker: async_sessionmaker[AsyncSession]) -> None:
    principal = _principal("operator")
    settings = _make_settings()
    async with maker() as session:
        missing_cred = await judge_routes._probe_backend(
            session,
            settings,
            principal,
            kind="decision_model",
            model_backend_id=None,
            credential_secret_key=None,
            base_url=None,
        )
        missing_link = await judge_routes._probe_backend(
            session,
            settings,
            principal,
            kind="model_backend",
            model_backend_id=None,
            credential_secret_key=None,
            base_url=None,
        )
        unknown_link = await judge_routes._probe_backend(
            session,
            settings,
            principal,
            kind="model_backend",
            model_backend_id=uuid.uuid4(),
            credential_secret_key=None,
            base_url=None,
        )
        unknown_kind = await judge_routes._probe_backend(
            session,
            settings,
            principal,
            kind="other",
            model_backend_id=None,
            credential_secret_key=None,
            base_url=None,
        )
    assert missing_cred.ok is False
    assert missing_link.ok is False
    assert unknown_link.ok is False
    assert unknown_kind.ok is False


@pytest.mark.asyncio
async def test_read_row_response_missing_is_404(maker: async_sessionmaker[AsyncSession]) -> None:
    from fastapi import HTTPException

    principal = _principal("operator")
    async with maker() as session:
        with pytest.raises(HTTPException) as excinfo:
            await judge_routes._read_row_response(session, principal, uuid.uuid4())
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_activate_and_patch_missing_are_404(maker: async_sessionmaker[AsyncSession]) -> None:
    missing_id = uuid.uuid4()
    async with _client(maker) as client:
        activate = await client.post(f"{_BASE}/{missing_id}/activate")
        patch = await client.patch(f"{_BASE}/{missing_id}", json={"name": "Nope"})
    assert activate.status_code == 404
    assert patch.status_code == 404
