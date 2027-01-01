"""Unit tests for /api/v1/agents endpoints."""

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_AGENT_ID = uuid.uuid4()
_SCHEMA_ID = uuid.uuid4()
_BACKEND_ID = uuid.uuid4()
_PARAM_SCHEMA_ID = uuid.uuid4()
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


@pytest.fixture(autouse=True)
def _allow_workspace_open() -> Generator[None, None, None]:
    with patch("farna.api.routes.agents.require_workspace_open", new_callable=AsyncMock):
        yield


@pytest.fixture(autouse=True)
def _stub_get_agent() -> Generator[None, None, None]:
    """The IDOR ownership check reads the agent via ``get_agent`` before the
    write CRUD, but the write-path cases only mock ``update_agent`` /
    ``delete_agent``. Supply a same-org agent so the ownership check passes for
    the legitimate (same-org) principal these tests use."""
    with patch("farna.api.routes.agents.get_agent", return_value=_make_agent()):
        yield


def _make_agent() -> MagicMock:
    a = MagicMock()
    a.id = _AGENT_ID
    a.organisation_id = _ORG_ID
    a.name = "Test Agent"
    a.description = "A test agent for unit tests"
    a.input_schema_id = _SCHEMA_ID
    a.input_schema_version = "1.0"
    a.output_schema_id = _SCHEMA_ID
    a.output_schema_version = "1.0"
    a.prompt_template = "Hello"
    a.model_backend_id = _BACKEND_ID
    a.connector_type_refs = []
    a.checks = []
    a.retry_policy = {}
    a.token_budget = None
    a.library_id = None
    a.template_id = None
    a.account_id = uuid.uuid4()
    a.required_environment_capabilities = []
    a.template_id = None
    a.parameter_schema_id = None
    a.schema_profile = None
    a.kind = "inline_llm"
    a.slug = None
    a.visibility = "org"
    a.owner_team_id = None
    a.workspace_id = _WORKSPACE_ID
    a.current_version_id = None
    a.created_at = _NOW
    a.updated_at = _NOW
    return a


def _make_mock_session() -> AsyncMock:
    # Contract-correct double: the permission dependency's authz-enforce read
    # calls ``result.scalar_one_or_none()`` (SYNC on a real Result) and the RLS
    # preamble reads ``in_transaction()``/``get_bind()``/``add()`` synchronously;
    # a bare AsyncMock turns each into a never-awaited coroutine.
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


_PATCH_REQUIRED = {"required_environment_capabilities": [], "template_id": None}

_AGENT_BODY = {
    "name": "Test Agent",
    "workspace_id": str(_WORKSPACE_ID),
    "description": "A test agent for unit tests",
    "input_schema_id": str(_SCHEMA_ID),
    "input_schema_version": "1.0",
    "output_schema_id": str(_SCHEMA_ID),
    "output_schema_version": "1.0",
    "prompt_template": "Hello",
    "model_backend_id": str(_BACKEND_ID),
    "required_environment_capabilities": [],
    "template_id": None,
}

_UPDATE_BODY: dict[str, Any] = {
    "required_environment_capabilities": [],
    "template_id": None,
}

_AGENT_PATCH_PREFIX = "farna.api.routes.agents."


def _crud_cases() -> list[dict[str, object]]:
    page_result = MagicMock(items=[_make_agent()], total=1, page=1, page_size=20)
    agent = _make_agent()
    updated_agent = _make_agent()
    updated_agent.name = "Updated"
    return [
        {
            "id": "list",
            "method": "GET",
            "url": "/api/v1/agents",
            "body": None,
            "patches": [("list_agents", page_result)],
            "expected_status": 200,
            "check": lambda resp: resp.json()["total"] == 1,
        },
        {
            "id": "create",
            "method": "POST",
            "url": "/api/v1/agents",
            "body": _AGENT_BODY,
            "patches": [("create_agent", _make_agent())],
            "expected_status": 201,
            "check": lambda resp: resp.json()["name"] == "Test Agent",
        },
        {
            "id": "get",
            "method": "GET",
            "url": f"/api/v1/agents/{_AGENT_ID}",
            "body": None,
            "patches": [("get_agent", _make_agent())],
            "expected_status": 200,
        },
        {
            "id": "get_not_found",
            "method": "GET",
            "url": f"/api/v1/agents/{uuid.uuid4()}",
            "body": None,
            "patches": [("get_agent", None)],
            "expected_status": 404,
        },
        {
            "id": "update",
            "method": "PATCH",
            "url": f"/api/v1/agents/{_AGENT_ID}",
            "body": {**_UPDATE_BODY, "name": "Updated"},
            "patches": [("get_agent", agent), ("update_agent", updated_agent)],
            "expected_status": 200,
            "check": lambda resp: resp.json()["name"] == "Updated",
        },
        {
            "id": "update_not_found",
            "method": "PATCH",
            "url": f"/api/v1/agents/{uuid.uuid4()}",
            "body": {**_UPDATE_BODY, "name": "x"},
            "patches": [("get_agent", None), ("update_agent", None)],
            "expected_status": 404,
        },
        {
            "id": "delete",
            "method": "DELETE",
            "url": f"/api/v1/agents/{_AGENT_ID}",
            "body": None,
            "patches": [("delete_agent", True)],
            "expected_status": 204,
        },
        {
            "id": "delete_not_found",
            "method": "DELETE",
            "url": f"/api/v1/agents/{uuid.uuid4()}",
            "body": None,
            "patches": [("delete_agent", False)],
            "expected_status": 404,
        },
    ]


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("case", _crud_cases(), ids=lambda c: c["id"])
def test_crud(client: TestClient, case: dict[str, object]) -> None:
    method = case["method"]
    url = case["url"]
    body = case.get("body")
    expected_status = case["expected_status"]
    check = case.get("check")

    patchers = []
    for func_name, ret in case["patches"]:
        patchers.append(patch(f"{_AGENT_PATCH_PREFIX}{func_name}", return_value=ret))
    patchers.append(patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"))

    for p in patchers:
        p.start()

    try:
        if method == "GET":
            resp = client.get(url)
        elif method == "POST":
            resp = client.post(url, json=body or {})
        elif method == "PATCH":
            resp = client.patch(url, json=body or {})
        elif method == "DELETE":
            resp = client.delete(url)
        elif method == "PUT":
            resp = client.put(url, json=body or {})
        else:
            raise ValueError(f"Unsupported method: {method}")

        assert resp.status_code == expected_status, f"Expected {expected_status}, got {resp.status_code}: {resp.text}"
        if check:
            assert check(resp)
    finally:
        for p in patchers:
            p.stop()


def test_list_agents_unauthenticated_returns_4xx(unauth_client: TestClient) -> None:
    resp = unauth_client.get("/api/v1/agents")
    assert resp.status_code in (401, 403)


def _agent_with_parameter_schema(parameter_schema_id: uuid.UUID | None) -> Any:
    """A real ``Agent`` row so the response field's SOURCE is explicit.

    ``Agent.parameter_schema_id`` is an Agent-authoritative column written by
    the REST create/update path (FAR-3313) and by ``CreateAgentOptions``. The
    list response can only echo the persisted column, so the fixture seeds the
    actual ORM model with the value under test. Delete ``parameter_schema_id``
    from ``AgentResponse`` and the assertions below fail.
    """
    from farna.db.models.agent import Agent

    return Agent(
        id=_AGENT_ID,
        organisation_id=_ORG_ID,
        name="Param Agent",
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        is_executable=True,
        input_schema_id=_SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=_SCHEMA_ID,
        output_schema_version="1.0",
        prompt_template="Hello",
        model_backend_id=_BACKEND_ID,
        description="Agent bound to a parameter schema",
        connector_type_refs=[],
        checks=[],
        retry_policy={},
        token_budget=None,
        max_input_length=None,
        library_id=None,
        prompt_always_visible=False,
        required_environment_capabilities=[],
        template_id=None,
        agent_commands=None,
        schema_profile=None,
        parameter_schema_id=parameter_schema_id,
        kind="inline_llm",
        slug=None,
        visibility="org",
        workspace_id=_WORKSPACE_ID,
        current_version_id=None,
        prompt_version_history=[],
        created_at=_NOW,
        updated_at=_NOW,
    )


@pytest.mark.parametrize(
    ("parameter_schema_id", "expected"),
    [
        (_PARAM_SCHEMA_ID, str(_PARAM_SCHEMA_ID)),
        (None, None),
    ],
    ids=["bound", "unbound"],
)
def test_list_agents_returns_parameter_schema_id(
    client: TestClient,
    parameter_schema_id: uuid.UUID | None,
    expected: str | None,
) -> None:
    """GET /api/v1/agents echoes the Agent row's ``parameter_schema_id``.

    The pipeline editor resolves an agent's parameter schema from this field
    (``agentParamSchema()``); before it was added the response omitted it and
    the frontend read ``undefined``. Covers both a bound agent (non-null id) and
    an unbound one (``null`` serialised as JSON ``null``).
    """
    agent = _agent_with_parameter_schema(parameter_schema_id)
    page_result = MagicMock(items=[agent], total=1, page=1, page_size=20)
    with (
        patch(f"{_AGENT_PATCH_PREFIX}list_agents", return_value=page_result),
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.get("/api/v1/agents")
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["parameter_schema_id"] == expected


def test_create_agent_with_max_input_length(client: TestClient) -> None:
    body = {**_AGENT_BODY, "max_input_length": 5000}
    agent = _make_agent()
    agent.max_input_length = 5000
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201
    assert resp.json()["max_input_length"] == 5000


def test_create_agent_without_max_input_length_defaults_to_null(client: TestClient) -> None:
    agent = _make_agent()
    agent.max_input_length = None
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=_AGENT_BODY)
    assert resp.status_code == 201
    assert resp.json()["max_input_length"] is None


def test_update_agent_max_input_length(client: TestClient) -> None:
    agent = _make_agent()
    agent.max_input_length = 10000
    with (
        patch("farna.api.routes.agents.get_agent", return_value=agent),
        patch("farna.api.routes.agents.update_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.patch(f"/api/v1/agents/{_AGENT_ID}", json={**_UPDATE_BODY, "max_input_length": 10000})
    assert resp.status_code == 200
    assert resp.json()["max_input_length"] == 10000


def test_update_agent_reassigns_input_output_schemas(client: TestClient) -> None:
    """PATCH reassigns input/output schema references after create.

    ``AgentUpdate`` exposes ``input_schema_id``/``output_schema_id`` (plus the
    matching version fields), so a PATCH can (re)bind an agent to a different
    schema — closing the product-map "schemas are fixed after create (no PATCH
    support)" gap. An omitted version resolves to the org's ``latest``
    placeholder version exactly like create_agent_endpoint does.
    """
    agent = _make_agent()
    new_input = uuid.uuid4()
    new_output = uuid.uuid4()
    # The PATCH resolves each requested (schema_id, "latest", org) pair before
    # writing. Serve a resolved row: without an explicit stub the empty default
    # result would be a genuine 422, not a schema reassignment.
    mock_session = _make_mock_session()
    resolved = MagicMock()
    resolved.scalar_one_or_none.return_value = object()
    mock_session.execute = AsyncMock(return_value=resolved)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
    with (
        patch(f"{_AGENT_PATCH_PREFIX}get_agent", return_value=agent),
        patch(f"{_AGENT_PATCH_PREFIX}update_agent", return_value=agent) as mock_update,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={
                **_UPDATE_BODY,
                "input_schema_id": str(new_input),
                "output_schema_id": str(new_output),
            },
        )
    assert resp.status_code == 200, resp.text
    updates = mock_update.call_args[0][2]
    assert updates["input_schema_id"] == new_input
    assert updates["input_schema_version"] == "latest"
    assert updates["output_schema_id"] == new_output
    assert updates["output_schema_version"] == "latest"


def test_update_agent_detaches_output_schema(client: TestClient) -> None:
    """PATCH with an explicit null detaches a schema binding (id + version).

    Closing the same product-map gap: ``None`` clears both the id and its
    version so the (id, version, org) FK stays consistent, and a stray
    version-only entry is dropped instead of being silently applied.
    """
    agent = _make_agent()
    with (
        patch(f"{_AGENT_PATCH_PREFIX}get_agent", return_value=agent),
        patch(f"{_AGENT_PATCH_PREFIX}update_agent", return_value=agent) as mock_update,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={
                **_UPDATE_BODY,
                "input_schema_id": None,
                "input_schema_version": "should-be-dropped",
            },
        )
    assert resp.status_code == 200, resp.text
    updates = mock_update.call_args[0][2]
    assert updates["input_schema_id"] is None
    assert updates["input_schema_version"] is None


def test_update_agent_rejects_unresolvable_schema_reference(client: TestClient) -> None:
    """A schema id that resolves to no org-owned version is refused with 422.

    Exercises the ``_resolve_schema_binding`` refusal path: the (id, version,
    org) lookup returns nothing, so the PATCH is rejected before the write
    rather than surfacing as a 409 FK collision.
    """
    agent = _make_agent()
    mock_session = _make_mock_session()
    empty_result = MagicMock()
    empty_result.scalar_one_or_none.return_value = None
    mock_session.execute = AsyncMock(return_value=empty_result)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
    with (
        patch(f"{_AGENT_PATCH_PREFIX}get_agent", return_value=agent),
        patch(f"{_AGENT_PATCH_PREFIX}update_agent", return_value=agent) as mock_update,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={**_UPDATE_BODY, "input_schema_id": str(uuid.uuid4())},
        )
    assert resp.status_code == 422, resp.text
    assert "Referenced schema version not found" in resp.json()["detail"]
    mock_update.assert_not_called()


def test_update_agent_patch_returns_200_and_reflects_update(client: TestClient) -> None:
    """Regression: PATCH with a valid body must return 200, not 500.

    The CRUD ``update_agent`` flush expires the server-generated ``updated_at``
    column (``onupdate=func.current_timestamp()``). Building the response
    AFTER the ``session.begin()`` block commits — on the ``autobegin=False``
    DI session — used to raise ``InvalidRequestError: Autobegin is disabled``
    when ``AgentResponse.model_validate`` re-loaded the expired attribute,
    turning a successful committed update into a 500.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from farna.db.models.agent import Agent
    from farna.db.models.agent_version import AgentVersion

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    agent_id = uuid.uuid4()
    agent = Agent(
        id=agent_id,
        organisation_id=_ORG_ID,
        name="Test Agent",
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        is_executable=True,
        input_schema_id=_SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=_SCHEMA_ID,
        output_schema_version="1.0",
        prompt_template="Hello",
        model_backend_id=_BACKEND_ID,
        description="A test agent for unit tests",
        connector_type_refs=[],
        checks=[],
        retry_policy={},
        token_budget=None,
        max_input_length=None,
        library_id=None,
        prompt_always_visible=False,
        required_environment_capabilities=[],
        template_id=None,
        agent_commands=None,
        created_at=_NOW,
        updated_at=_NOW,
    )

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with engine.begin() as conn:
            await conn.run_sync(Agent.__table__.create)
            await conn.run_sync(AgentVersion.__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with factory() as session:
            async with session.begin():
                session.add(agent)
                await session.flush()
            yield session
        await engine.dispose()

    client.app.dependency_overrides[get_db_session] = override_session

    with patch("farna.api.routes.agents.set_rls_org"):
        resp = client.patch(f"/api/v1/agents/{agent_id}", json={**_UPDATE_BODY, "name": "Updated"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Updated"


# ── FAR-3313: parameter_schema_id write path (create / update / clear) ──────


def _parameter_schema_row(schema_id: uuid.UUID, org_id: uuid.UUID, name: str) -> Any:
    """A persistable ``ParameterSchema`` row for the SQLite round-trip test."""
    from farna.db.models.parameter_schema import ParameterSchema

    return ParameterSchema(
        id=schema_id,
        organisation_id=org_id,
        name=name,
        description=None,
        version=1,
        parameters=[],
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
    )


def _run_async(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


def _real_get_agent() -> Any:
    """The real CRUD ``get_agent`` (overrides the autouse ownership stub).

    ``_stub_get_agent`` patches the route's ``get_agent`` for the whole module
    so the write-path unit cases can skip a real row. The real-DB round-trip
    tests need the genuine lookup so reads reflect what was persisted.
    """
    from farna.db.crud.agent import get_agent as _crud_get_agent

    return _crud_get_agent


def _seed_parameter_schema_db(engine: Any, rows: list[Any]) -> None:
    """Create the Agent + ParameterSchema tables and seed the given schema rows."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.db.models.agent import Agent
    from farna.db.models.agent_version import AgentVersion
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.parameter_schema import ParameterSchema
    from farna.db.models.pipeline import Pipeline

    async def _setup() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Agent.__table__.create, checkfirst=True)
            await conn.run_sync(AgentVersion.__table__.create, checkfirst=True)
            await conn.run_sync(ParameterSchema.__table__.create, checkfirst=True)
            await conn.run_sync(Pipeline.__table__.create, checkfirst=True)
            await conn.run_sync(CompositeTemplate.__table__.create, checkfirst=True)
        factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with factory() as session, session.begin():
            for row in rows:
                session.add(row)

    _run_async(_setup())


def test_parameter_schema_id_create_read_update_clear_roundtrip(client: TestClient, tmp_path: Any) -> None:
    """POST → GET → PATCH (reassign) → PATCH (clear) persist through the real
    route and real CRUD against a real (SQLite) database.

    This exercises the whole write path end-to-end rather than mocking the CRUD:
    a value that only round-trips through a mock proves nothing about
    persistence. ``set_rls_org`` is stubbed only because SQLite has no RLS.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'agents_param_schema.db'}",
        connect_args={"check_same_thread": False},
    )
    schema_one = uuid.uuid4()
    schema_two = uuid.uuid4()
    _seed_parameter_schema_db(engine, [_parameter_schema_row(schema_one, _ORG_ID, "one"), _parameter_schema_row(schema_two, _ORG_ID, "two")])
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    client.app.dependency_overrides[get_db_session] = override_session
    try:
        with (
            patch("farna.api.routes.agents.set_rls_org"),
            patch("farna.api.routes.agents.get_agent", new=_real_get_agent()),
        ):
            create_resp = client.post("/api/v1/agents", json={**_AGENT_BODY, "parameter_schema_id": str(schema_one)})
            assert create_resp.status_code == 201, create_resp.text
            assert create_resp.json()["parameter_schema_id"] == str(schema_one)
            agent_id = create_resp.json()["id"]

            # Read back: the persisted column (not just the create echo).
            get_resp = client.get(f"/api/v1/agents/{agent_id}")
            assert get_resp.status_code == 200, get_resp.text
            assert get_resp.json()["parameter_schema_id"] == str(schema_one)

            # Reassign to a second org-owned schema.
            reassign_resp = client.patch(f"/api/v1/agents/{agent_id}", json={**_UPDATE_BODY, "parameter_schema_id": str(schema_two)})
            assert reassign_resp.status_code == 200, reassign_resp.text
            assert reassign_resp.json()["parameter_schema_id"] == str(schema_two)
            get_after_reassign = client.get(f"/api/v1/agents/{agent_id}")
            assert get_after_reassign.json()["parameter_schema_id"] == str(schema_two)

            # An omitted key leaves the stored value unchanged.
            omit_resp = client.patch(f"/api/v1/agents/{agent_id}", json={**_UPDATE_BODY, "name": "Renamed"})
            assert omit_resp.status_code == 200, omit_resp.text
            assert omit_resp.json()["parameter_schema_id"] == str(schema_two)

            # An explicit null clears it.
            clear_resp = client.patch(f"/api/v1/agents/{agent_id}", json={**_UPDATE_BODY, "parameter_schema_id": None})
            assert clear_resp.status_code == 200, clear_resp.text
            assert clear_resp.json()["parameter_schema_id"] is None
            get_after_clear = client.get(f"/api/v1/agents/{agent_id}")
            assert get_after_clear.json()["parameter_schema_id"] is None
    finally:
        _run_async(engine.dispose())


def test_create_agent_rejects_missing_parameter_schema(client: TestClient, tmp_path: Any) -> None:
    """A create whose parameter schema is not usable in this org is refused 422.

    Covers a schema id that does not exist, one that belongs to a different
    organisation, and one that is soft-deleted in this org: none may be bound to
    the caller's agent, and the refusal must be a validation error before any
    agent row is written.
    """
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from farna.db.models.agent import Agent

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'agents_param_schema_reject.db'}",
        connect_args={"check_same_thread": False},
    )
    foreign_schema_id = uuid.uuid4()
    soft_deleted_schema = _parameter_schema_row(uuid.uuid4(), _ORG_ID, "deleted")
    soft_deleted_schema.deleted_at = _NOW
    _seed_parameter_schema_db(engine, [_parameter_schema_row(foreign_schema_id, uuid.uuid4(), "foreign"), soft_deleted_schema])
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    async def _agent_count() -> int:
        async with factory() as session, session.begin():
            return (await session.execute(select(func.count()).select_from(Agent))).scalar_one()

    client.app.dependency_overrides[get_db_session] = override_session
    try:
        with patch("farna.api.routes.agents.set_rls_org"):
            missing = client.post("/api/v1/agents", json={**_AGENT_BODY, "parameter_schema_id": str(uuid.uuid4())})
            assert missing.status_code == 422, missing.text
            assert "Referenced parameter schema not found" in missing.json()["detail"]

            foreign = client.post("/api/v1/agents", json={**_AGENT_BODY, "parameter_schema_id": str(foreign_schema_id)})
            assert foreign.status_code == 422, foreign.text
            assert "Referenced parameter schema not found" in foreign.json()["detail"]

            deleted = client.post("/api/v1/agents", json={**_AGENT_BODY, "parameter_schema_id": str(soft_deleted_schema.id)})
            assert deleted.status_code == 422, deleted.text
            assert "Referenced parameter schema not found" in deleted.json()["detail"]

        assert _run_async(_agent_count()) == 0
    finally:
        _run_async(engine.dispose())


def test_update_agent_rejects_foreign_parameter_schema(client: TestClient, tmp_path: Any) -> None:
    """PATCH refuses a foreign-org parameter schema before the write."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from farna.db.models.agent import Agent

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'agents_param_schema_update_reject.db'}",
        connect_args={"check_same_thread": False},
    )
    agent_id = uuid.uuid4()
    foreign_schema_id = uuid.uuid4()
    _seed_parameter_schema_db(engine, [_parameter_schema_row(foreign_schema_id, uuid.uuid4(), "foreign")])
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def _seed_agent() -> None:
        async with factory() as session, session.begin():
            session.add(
                Agent(
                    id=agent_id,
                    organisation_id=_ORG_ID,
                    name="Param Agent",
                    account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
                    is_executable=True,
                    input_schema_id=_SCHEMA_ID,
                    input_schema_version="1.0",
                    output_schema_id=_SCHEMA_ID,
                    output_schema_version="1.0",
                    prompt_template="Hello",
                    model_backend_id=_BACKEND_ID,
                    description="Agent to rebind",
                    connector_type_refs=[],
                    checks=[],
                    retry_policy={},
                    prompt_always_visible=False,
                    required_environment_capabilities=[],
                )
            )

    _run_async(_seed_agent())

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    async def _stored_parameter_schema_id() -> uuid.UUID | None:
        async with factory() as session, session.begin():
            return (await session.execute(select(Agent.parameter_schema_id).where(Agent.id == agent_id))).scalar_one()

    client.app.dependency_overrides[get_db_session] = override_session
    try:
        with (
            patch("farna.api.routes.agents.set_rls_org"),
            patch("farna.api.routes.agents.get_agent", new=_real_get_agent()),
        ):
            resp = client.patch(f"/api/v1/agents/{agent_id}", json={**_UPDATE_BODY, "parameter_schema_id": str(foreign_schema_id)})
            assert resp.status_code == 422, resp.text
            assert "Referenced parameter schema not found" in resp.json()["detail"]

        # The rejected binding must not have been persisted.
        assert _run_async(_stored_parameter_schema_id()) is None
    finally:
        _run_async(engine.dispose())


# ── Generic agent criteria validation tests ──────────────────────────────


def test_create_generic_agent_missing_description_returns_422(client: TestClient) -> None:
    body = {**_AGENT_BODY, "description": None}
    resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert "description" in resp.json()["detail"].lower()


def test_create_generic_agent_with_library_id_skips_description_check(client: TestClient) -> None:
    body = {**_AGENT_BODY, "description": None, "library_id": str(uuid.uuid4())}
    agent = _make_agent()
    agent.library_id = uuid.UUID(body["library_id"])
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201


def test_create_non_executable_agent_missing_description_returns_422(client: TestClient) -> None:
    body = {**_AGENT_BODY, "description": None, "is_executable": False}
    resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert "description" in resp.json()["detail"].lower()


def test_create_generic_agent_with_description_succeeds(client: TestClient) -> None:
    body = {**_AGENT_BODY, "description": "Valid generic agent"}
    agent = _make_agent()
    agent.description = "Valid generic agent"
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201
    assert resp.json()["description"] == "Valid generic agent"


def test_update_generic_agent_clearing_description_returns_422(client: TestClient) -> None:
    agent = _make_agent()
    agent.description = "Current description"
    with (
        patch("farna.api.routes.agents.get_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.patch(f"/api/v1/agents/{_AGENT_ID}", json={**_UPDATE_BODY, "description": ""})
    assert resp.status_code == 422
    assert "description" in resp.json()["detail"].lower()


def test_update_library_agent_clearing_description_succeeds(client: TestClient) -> None:
    agent = _make_agent()
    agent.library_id = uuid.uuid4()
    agent.description = "library-sourced"
    with (
        patch("farna.api.routes.agents.get_agent", return_value=agent),
        patch("farna.api.routes.agents.update_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.patch(f"/api/v1/agents/{_AGENT_ID}", json={**_UPDATE_BODY, "description": ""})
    assert resp.status_code == 200


def test_update_agent_making_non_executable_without_description_returns_422(client: TestClient) -> None:
    agent = _make_agent()
    agent.description = ""
    with (
        patch("farna.api.routes.agents.get_agent", return_value=agent),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={**_UPDATE_BODY, "is_executable": False},
        )
    assert resp.status_code == 422
    assert "description" in resp.json()["detail"].lower()


def _foreign_org_agent() -> MagicMock:
    """An agent owned by a different organisation than the test principal."""
    foreign = MagicMock()
    foreign.id = _AGENT_ID
    foreign.organisation_id = uuid.uuid4()
    return foreign


def test_update_agent_foreign_org_returns_404(client: TestClient) -> None:
    """IDOR regression: a foreign-org principal must not update an agent it
    does not own. The ownership check must raise 404 before any write."""
    with patch("farna.api.routes.agents.get_agent", return_value=_foreign_org_agent()):
        resp = client.patch(f"/api/v1/agents/{_AGENT_ID}", json=_UPDATE_BODY)
    assert resp.status_code == 404


def test_delete_agent_foreign_org_returns_404(client: TestClient) -> None:
    """IDOR regression: a foreign-org principal must not delete an agent it
    does not own."""
    with patch("farna.api.routes.agents.get_agent", return_value=_foreign_org_agent()):
        resp = client.delete(f"/api/v1/agents/{_AGENT_ID}")
    assert resp.status_code == 404


def test_apply_prompt_foreign_org_returns_404(client: TestClient) -> None:
    """IDOR regression: applying an optimized prompt to a foreign-org agent
    must be denied with 404."""
    with patch("farna.api.routes.agents.get_agent", return_value=_foreign_org_agent()):
        resp = client.post(
            f"/api/v1/agents/{_AGENT_ID}/prompts/v1/apply",
            json={"suggested_prompt": "x"},
        )
    assert resp.status_code == 404


def test_rollback_prompt_foreign_org_returns_404(client: TestClient) -> None:
    """IDOR regression: rolling back a foreign-org agent's prompt must be
    denied with 404."""
    with patch("farna.api.routes.agents.get_agent", return_value=_foreign_org_agent()):
        resp = client.put(
            f"/api/v1/agents/{_AGENT_ID}/prompts/rollback/v1",
            json={},
        )
    assert resp.status_code == 404


# ── FAR-3056: template_id is a UUID FK, never a silently-nulled string ─────


def test_create_agent_with_non_uuid_template_id_is_rejected(client: TestClient) -> None:
    """A free-form template_id must be a loud 422, not a silent NULL.

    ``agents.template_id`` is a UUID FK to ``composite_templates.id``. It used
    to be typed ``str`` on the request model, so "opencode" passed validation
    and was downgraded to NULL by the CRUD's lenient ``coerce_uuid`` — the
    caller saw 201 with ``template_id: null`` and never learned the write was
    dropped.
    """
    body = {**_AGENT_BODY, "template_id": "opencode"}
    with patch(f"{_AGENT_PATCH_PREFIX}create_agent") as mock_create:
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422, resp.text
    assert "template_id" in resp.text
    assert not mock_create.called


def test_create_agent_with_uuid_template_id_round_trips(client: TestClient) -> None:
    """A real template UUID reaches the CRUD and comes back on the response."""
    template_id = uuid.uuid4()
    agent = _make_agent()
    agent.template_id = template_id
    body = {**_AGENT_BODY, "template_id": str(template_id)}
    with (
        patch(f"{_AGENT_PATCH_PREFIX}create_agent", return_value=agent) as mock_create,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["template_id"] == str(template_id)
    _, kwargs = mock_create.call_args
    assert kwargs["template_id"] == str(template_id)


def test_update_agent_with_non_uuid_template_id_is_rejected(client: TestClient) -> None:
    """PATCH rejects a malformed template_id before it can null the column."""
    with patch(f"{_AGENT_PATCH_PREFIX}update_agent") as mock_update:
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={**_UPDATE_BODY, "template_id": "opencode"},
        )
    assert resp.status_code == 422, resp.text
    assert "template_id" in resp.text
    assert not mock_update.called


def test_update_agent_with_uuid_template_id_rebinds(client: TestClient) -> None:
    """PATCH forwards a validated template UUID to the write path unchanged."""
    template_id = uuid.uuid4()
    with (
        patch(f"{_AGENT_PATCH_PREFIX}get_agent", return_value=_make_agent()),
        patch(f"{_AGENT_PATCH_PREFIX}update_agent", return_value=_make_agent()) as mock_update,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={**_UPDATE_BODY, "template_id": str(template_id)},
        )
    assert resp.status_code == 200, resp.text
    updates = mock_update.call_args[0][2]
    assert updates["template_id"] == template_id


# ── FAR-900: schema_profile persists through agent creation ────────────────


def test_create_agent_schema_profile_persists(client: TestClient) -> None:
    """FIX 1 regression: POST with schema_profile='provider-strict' must
    pass it through to the CRUD layer and persist it.  The old code accepted
    schema_profile on AgentCreate but never forwarded it to create_agent(),
    so the DB row always had schema_profile=None."""
    agent = _make_agent()
    agent.schema_profile = "provider-strict"
    body = {**_AGENT_BODY, "schema_profile": "provider-strict"}
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent) as mock_create,
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201
    assert resp.json()["schema_profile"] == "provider-strict"
    # Verify the CRUD was called with schema_profile
    _, kwargs = mock_create.call_args
    assert kwargs.get("schema_profile") == "provider-strict"


def test_create_agent_schema_profile_none_by_default(client: TestClient) -> None:
    """Absent schema_profile on POST defaults to None (verbatim)."""
    agent = _make_agent()
    agent.schema_profile = None
    with (
        patch("farna.api.routes.agents.create_agent", return_value=agent) as mock_create,
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=_AGENT_BODY)
    assert resp.status_code == 201
    assert resp.json()["schema_profile"] is None
    _, kwargs = mock_create.call_args
    assert kwargs.get("schema_profile") is None


# ── FAR-220: save-time git-content pin gate for Agent rows ─────────────────


def test_create_agent_with_unpinned_git_prompt_is_rejected(client: TestClient) -> None:
    """Prove-the-fix: a movable ``git+`` ref in prompt_template used to persist
    and only fail at render time; the save-time gate must 422 it instead."""
    body = {
        **_AGENT_BODY,
        "prompt_template": "git+https://github.com/example/repo@main#prompts/x.md",
    }
    with patch("farna.api.routes.agents.create_agent") as mock_create:
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert "not pinned" in resp.json()["detail"]
    assert not mock_create.called


def test_create_agent_with_malformed_git_prompt_is_rejected(client: TestClient) -> None:
    body = {**_AGENT_BODY, "prompt_template": "git+https://github.com/example/repo"}
    with patch("farna.api.routes.agents.create_agent") as mock_create:
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert "invalid git content ref" in resp.json()["detail"]
    assert not mock_create.called


def test_create_agent_with_pinned_git_prompt_is_accepted(client: TestClient) -> None:
    body = {
        **_AGENT_BODY,
        "prompt_template": "git+https://github.com/example/repo@" + "a" * 40 + "#prompts/x.md",
        "agent_commands": ["git+https://github.com/example/other@" + "b" * 40 + "#cmd.sh"],
    }
    with (
        patch("farna.api.routes.agents.create_agent", return_value=_make_agent()),
        patch("farna.api.routes.agents.set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 201


def test_create_agent_with_git_ref_among_several_commands_is_rejected(client: TestClient) -> None:
    body = {
        **_AGENT_BODY,
        "agent_commands": ["echo hi", "git+https://github.com/example/repo@" + "a" * 40 + "#cmd.sh"],
    }
    with patch("farna.api.routes.agents.create_agent") as mock_create:
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert "whole field" in resp.json()["detail"]
    assert not mock_create.called


def test_update_agent_with_unpinned_git_prompt_is_rejected(client: TestClient) -> None:
    with patch("farna.api.routes.agents.update_agent") as mock_update:
        resp = client.patch(
            f"/api/v1/agents/{_AGENT_ID}",
            json={**_UPDATE_BODY, "prompt_template": "git+https://github.com/example/repo@main#prompts/x.md"},
        )
    assert resp.status_code == 422
    assert "not pinned" in resp.json()["detail"]
    assert not mock_update.called


def test_update_agent_unrelated_field_with_stale_stored_prompt_is_not_retroactively_blocked(client: TestClient) -> None:
    """A PATCH of a field OTHER than prompt/commands must not validate the OLD
    stored prompt (exclude_unset semantics) — retroactive breakage of unrelated
    edits is out of scope; run-time rendering stays fail-closed regardless."""
    with (
        patch("farna.api.routes.agents.update_agent", return_value=_make_agent()),
        patch("farna.api.routes.agents.set_rls_org"),
        patch("farna.api.routes.agents._validate_agent_git_content") as mock_gate,
    ):
        resp = client.patch(f"/api/v1/agents/{_AGENT_ID}", json={**_UPDATE_BODY, "name": "Renamed"})
    assert resp.status_code == 200
    assert not mock_gate.called


def test_apply_optimized_prompt_with_unpinned_git_prompt_is_rejected(client: TestClient) -> None:
    resp = client.post(
        f"/api/v1/agents/{_AGENT_ID}/prompts/v1/apply",
        json={
            "suggested_prompt": "git+https://github.com/example/repo@main#prompts/x.md",
            "check_result_ids": [str(uuid.uuid4())],
        },
    )
    assert resp.status_code == 422
    assert "not pinned" in resp.json()["detail"]


def test_agent_response_coerces_version_metadata_types() -> None:
    from farna.api.routes.agents import AgentResponse

    agent = _make_agent()
    int_cases: list[tuple[object, object]] = [
        (True, None),
        (5, 5),
        ("published", None),
        (None, None),
        (object(), None),
    ]
    for value, expected in int_cases:
        agent.current_version_no = value
        response = AgentResponse.model_validate(agent)
        assert response.current_version_no == expected
    str_cases: list[tuple[object, object]] = [
        ("published", "published"),
        (5, None),
        (None, None),
    ]
    for value, expected in str_cases:
        agent.current_version_status = value
        response = AgentResponse.model_validate(agent)
        assert response.current_version_status == expected
    valid_uuid = uuid.uuid4()
    uuid_cases: list[tuple[object, object]] = [
        (valid_uuid, valid_uuid),
        (str(valid_uuid), valid_uuid),
        ("not-a-uuid", None),
        (5, None),
        (None, None),
    ]
    for value, expected in uuid_cases:
        agent.current_version_parent_agent_id = value
        response = AgentResponse.model_validate(agent)
        assert response.current_version_parent_agent_id == expected
    for value, expected in str_cases:
        agent.current_version_parent_agent_name = value
        response = AgentResponse.model_validate(agent)
        assert response.current_version_parent_agent_name == expected


def test_create_agent_requires_workspace_id(client: TestClient) -> None:
    body = {key: value for key, value in _AGENT_BODY.items() if key != "workspace_id"}
    with patch(f"{_AGENT_PATCH_PREFIX}create_agent", new_callable=AsyncMock) as create:
        resp = client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422
    assert resp.json()["code"] == "workspace_required"
    create.assert_not_awaited()


def test_create_agent_forwards_workspace_and_validates_open(client: TestClient) -> None:
    open_mock = AsyncMock()
    with (
        patch(f"{_AGENT_PATCH_PREFIX}require_workspace_open", new=open_mock),
        patch(f"{_AGENT_PATCH_PREFIX}create_agent", new_callable=AsyncMock, return_value=_make_agent()) as create,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.post("/api/v1/agents", json=_AGENT_BODY)
    assert resp.status_code == 201, resp.text
    assert resp.json()["workspace_id"] == str(_WORKSPACE_ID)
    open_mock.assert_awaited_once()
    assert open_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
    assert create.await_args.kwargs["workspace_id"] == _WORKSPACE_ID


def test_list_agents_workspace_filter_validates_open_and_forwards(client: TestClient) -> None:
    page_result = MagicMock(items=[_make_agent()], total=1, page=1, page_size=20)
    open_mock = AsyncMock()
    with (
        patch(f"{_AGENT_PATCH_PREFIX}require_workspace_open", new=open_mock),
        patch(f"{_AGENT_PATCH_PREFIX}list_agents", new=AsyncMock(return_value=page_result)) as list_mock,
        patch(f"{_AGENT_PATCH_PREFIX}set_rls_org"),
    ):
        resp = client.get("/api/v1/agents", params={"workspace_id": str(_WORKSPACE_ID)})
    assert resp.status_code == 200, resp.text
    open_mock.assert_awaited_once()
    assert open_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
    assert list_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
