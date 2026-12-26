"""Unit tests for check definition CRUD endpoints.

Tests: POST /api/v1/checks, GET /api/v1/checks, GET /api/v1/checks/{check_id},
       PUT /api/v1/checks/{check_id}, DELETE /api/v1/checks/{check_id}
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Select

import farna.api.routes.checks as checks_routes
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.check_engine.policy_gate import PolicyGateBindingViolationError
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session, make_empty_execute_result

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_CHECK_DEF_ID = uuid.UUID("00000000-0000-0000-0000-000000000030")


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_mock_session(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.execute = AsyncMock(return_value=make_empty_execute_result(scalar_value=0))
    bind_mock = MagicMock()
    bind_mock.dialect.name = "postgresql"
    # ``_ensure_active_transaction`` (db/rls.py) reads ``get_bind()``
    # synchronously for a sync Session and awaits a coroutine only when the
    # returned value IS a coroutine — a plain MagicMock keeps it on the sync
    # path instead of leaving an un-awaited coroutine behind.
    session.get_bind = MagicMock(return_value=bind_mock)
    return session


def _make_result(scalar_one_value=None, scalar_value=None, all_value=None) -> MagicMock:
    m = MagicMock()
    m.scalar_one_or_none = MagicMock(return_value=scalar_one_value)
    if scalar_value is not None:
        m.scalar = MagicMock(return_value=scalar_value)
    if all_value is not None:
        m.all = MagicMock(return_value=all_value)
        m.scalars.return_value = m
    return m


class TestCheckDefinitionJudgeDisplay:
    def test_typed_judge_exposes_the_composed_display(self) -> None:
        from farna.api.routes.checks import _check_def_to_dict

        row = _make_check_def(
            check_type="model_judge",
            config_json={
                "answer_contract": "typed_questions",
                "field": "output",
                "backing": {"kind": "model_backend", "model_backend_id": str(uuid.uuid4())},
                "questions": [{"id": "q", "type": "noul"}],
                "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
                "verdict_kind": "assessment",
            },
        )

        body = _check_def_to_dict(row)

        assert body["judge"]["display"].startswith("Typed questions")
        assert "System One" not in body["judge"]["display"]

    def test_legacy_judge_exposes_the_legacy_display(self) -> None:
        from farna.api.routes.checks import _check_def_to_dict

        row = _make_check_def(
            check_type="model_judge",
            config_json={"field": "output", "model_backend_id": str(uuid.uuid4())},
        )

        body = _check_def_to_dict(row)

        assert "legacy" in body["judge"]["display"]


class TestCheckDefinitionGuardrailMasking:
    def test_pre_version_raw_without_config_json_is_untouched(self) -> None:
        from farna.api.routes.checks import _check_def_to_dict

        row = _make_check_def(
            check_type="guardrail",
            config_json={"type": "regex", "pattern": r"AKIA[0-9A-Z]{16}"},
            pre_version_raw={"other": "value"},
        )

        body = _check_def_to_dict(row, mask_guardrail_internals=True)

        assert body["config_json"]["pattern"] == "********"
        assert body["pre_version_raw"] == {"other": "value"}

    def test_non_guardrail_row_is_not_masked(self) -> None:
        from farna.api.routes.checks import _check_def_to_dict

        row = _make_check_def(check_type="regex", config_json={"pattern": r"\d+"})

        body = _check_def_to_dict(row, mask_guardrail_internals=True)

        assert body["config_json"] == {"pattern": r"\d+"}


def _make_check_def(**overrides) -> MagicMock:
    m = MagicMock()
    m.id = overrides.get("id", _CHECK_DEF_ID)
    m.pipeline_id = overrides.get("pipeline_id", _PIPELINE_ID)
    m.node_id = overrides.get("node_id")
    m.name = overrides.get("name", "Test Check")
    m.check_type = overrides.get("check_type", "regex")
    m.config_json = overrides.get("config_json", {"pattern": r"\d+"})
    m.pass_threshold = overrides.get("pass_threshold")
    m.suite_id = overrides.get("suite_id")
    m.created_by = overrides.get("created_by", _USER_ID)
    m.account_id = overrides.get("account_id", _USER_ID)
    m.version = overrides.get("version", 1)
    m.pre_version_raw = overrides.get("pre_version_raw")
    return m


@pytest.fixture
def admin_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def operator_client() -> Generator[TestClient, None, None]:
    """FAR-735: operators may create/update check definitions."""
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="operator",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
    )
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def runner_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="runner",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="runner",
    )
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    """Lowest role — ``check.list`` is viewer-scoped so reads must mask guardrails."""
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="viewer",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_db_session] = override_session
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


# ── POST /api/v1/checks ─────────────────────────────────────────────────────


class TestCreateCheckDefinition:
    URL = "/api/v1/checks"

    def test_create_returns_201(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Test Check",
                "check_type": "regex",
                "config_json": {"pattern": r"\d+"},
                "pass_threshold": 0.8,
                "suite_id": "suite-1",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Test Check"
        assert data["check_type"] == "regex"
        assert data["pass_threshold"] == pytest.approx(0.8)
        assert data["suite_id"] == "suite-1"
        assert data["config_json"] == {"pattern": r"\d+"}
        assert data["version"] == 1

    def test_create_set_relation_operator_round_trips_frontend_payload(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        seeded_config = {
            "function": "set_relation",
            "function_config": {"left_field": "expected", "right_field": "actual", "relation": "subset"},
        }
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Set Relation",
                "check_type": "custom_function",
                "config_json": seeded_config,
            },
        )
        assert resp.status_code == 201
        assert resp.json()["check_type"] == "custom_function"
        assert resp.json()["config_json"] == seeded_config

    def test_create_malformed_set_relation_config_returns_422(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Bad Set Relation",
                "check_type": "custom_function",
                "config_json": {
                    "function": "set_relation",
                    "function_config": {"left_field": "expected", "relation": "subset"},
                },
            },
        )
        assert resp.status_code == 422
        assert "right_field" in resp.json()["detail"]

    def test_create_policy_gate_binding_violation_returns_400(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        with patch.object(
            checks_routes,
            "create_or_update_check",
            new=AsyncMock(side_effect=PolicyGateBindingViolationError([{"exclusion": "node_id_mismatch"}])),
        ):
            resp = admin_client.post(
                self.URL,
                json={
                    "pipeline_id": str(_PIPELINE_ID),
                    "name": "Bad Binding",
                    "check_type": "regex",
                    "config_json": {"pattern": r"\d+"},
                },
            )
        assert resp.status_code == 400
        assert "PolicyGate binding violation" in resp.json()["detail"]

    def test_create_omit_optionals(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Minimal Check",
                "check_type": "regex",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["pass_threshold"] is None
        assert data["suite_id"] is None

    def test_create_operator_succeeds(self, operator_client: TestClient) -> None:
        """FAR-735: operators may create check definitions (admin no longer required)."""
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = operator_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Op Check",
                "check_type": "regex",
                "config_json": {"pattern": r"\d+"},
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Op Check"
        assert data["check_type"] == "regex"

    def test_create_runner_denied(self, runner_client: TestClient) -> None:
        resp = runner_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Test Check",
                "check_type": "regex",
            },
        )
        assert resp.status_code == 403

    def test_create_unauthorized(self, unauth_client: TestClient) -> None:
        resp = unauth_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Test Check",
                "check_type": "regex",
            },
        )
        assert resp.status_code in (401, 403)

    def test_create_invalid_check_type(self, admin_client: TestClient) -> None:
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Bad Check",
                "check_type": "invalid_type",
            },
        )
        assert resp.status_code == 422

    def test_create_guardrail_forbidden_detection_envelope(self, admin_client: TestClient) -> None:
        # PRD §8.17: guardrail detection must be regex|json_schema. A nested
        # ``detection`` envelope that declares a forbidden type is rejected at
        # the API edge (never reaches the engine to fail closed at run time).
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Envelope Check",
                "check_type": "guardrail",
                "config_json": {"detection": {"type": "model_judge"}},
            },
        )
        assert resp.status_code == 422

    def test_create_guardrail_detection_envelope_accepted(self, admin_client: TestClient) -> None:
        mock_pipeline = MagicMock()
        mock_pipeline.id = _PIPELINE_ID
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=mock_pipeline),  # pipeline ownership check
        ]
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.post(
            self.URL,
            json={
                "pipeline_id": str(_PIPELINE_ID),
                "name": "Envelope Regex Check",
                "check_type": "guardrail",
                "config_json": {"detection": {"type": "regex", "field": "body", "pattern": r"SECRET_[A-Z0-9]{8}"}},
            },
        )
        assert resp.status_code == 201
        assert resp.json()["check_type"] == "guardrail"


# ── GET /api/v1/checks ──────────────────────────────────────────────────────


class TestListCheckDefinitions:
    URL = "/api/v1/checks"

    def test_list_returns_200(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_value=2),
            _make_result(
                all_value=[
                    _make_check_def(id=uuid.uuid4(), name="Check 1"),
                    _make_check_def(id=uuid.uuid4(), name="Check 2"),
                ]
            ),
            _make_result(all_value=[]),  # PolicyGate batch query (chunk 3b)
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert len(data["items"]) == 2
        assert data["items"][0]["name"] == "Check 1"
        assert data["page"] == 1
        assert data["page_size"] == 20

    def test_list_masks_guardrail_internals_for_viewer(self, viewer_client: TestClient) -> None:
        """A viewer can list check definitions but must never see a guardrail's
        deny-rule internals — the regex ``pattern`` and ``redaction[].path`` are
        masked, while the topology stays readable."""
        guardrail = _make_check_def(
            check_type="guardrail",
            name="block_aws_keys",
            config_json={
                "type": "regex",
                "action": "block",
                "field": "payload.secret",
                "pattern": r"AKIA[0-9A-Z]{16}",
                "redaction": [{"path": "payload.secret", "mode": "transform"}],
            },
            pre_version_raw={
                "config_json": {
                    "type": "regex",
                    "action": "block",
                    "field": "payload.secret",
                    "pattern": r"AKIA[0-9A-Z]{15}",
                }
            },
        )
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_value=1),
            _make_result(all_value=[guardrail]),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = viewer_client.get(f"{self.URL}?check_type=guardrail")
        assert resp.status_code == 200
        config = resp.json()["items"][0]["config_json"]
        assert config["pattern"] == "********"
        assert config["redaction"][0]["path"] == "********"
        # Topology is preserved for the guardrail management view.
        assert config["action"] == "block"
        assert config["type"] == "regex"
        assert config["field"] == "payload.secret"
        # The pre-edit snapshot carries the same internals and is masked too.
        assert resp.json()["items"][0]["pre_version_raw"]["config_json"]["pattern"] == "********"
        assert "AKIA" not in resp.text

    def test_list_keeps_guardrail_internals_for_admin(self, admin_client: TestClient) -> None:
        """Admins are the elevated guardrail readers — the list stays unmasked."""
        guardrail = _make_check_def(
            check_type="guardrail",
            name="block_aws_keys",
            config_json={"type": "regex", "action": "block", "pattern": r"AKIA[0-9A-Z]{16}"},
        )
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_value=1),
            _make_result(all_value=[guardrail]),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(f"{self.URL}?check_type=guardrail")
        assert resp.status_code == 200
        assert resp.json()["items"][0]["config_json"]["pattern"] == r"AKIA[0-9A-Z]{16}"

    def test_list_empty(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_value=0),
            _make_result(all_value=[]),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert not data["items"]

    def test_list_queries_are_org_scoped(self, admin_client: TestClient) -> None:
        """The check definitions list query must filter by organisation_id — an
        org can never list another org's check definitions."""
        mock_session = _make_mock_session()
        captured_stmts: list[MagicMock] = []

        async def _capturing_execute(stmt: MagicMock, *args: object, **kwargs: object) -> MagicMock:
            captured_stmts.append(stmt)
            idx = len(captured_stmts)
            if idx <= 4:
                return _make_result() if idx == 1 else _make_result(scalar_value=None)
            if idx == 5:
                return _make_result(scalar_value=1)
            return _make_result(all_value=[_make_check_def(id=uuid.uuid4(), name="Check 1")])

        mock_session.execute = _capturing_execute

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(self.URL)
        assert resp.status_code == 200

        # The two real queries (count + select) both carry the org filter. We
        # restrict the scan to the count/list Selects on Check: the RLS
        # setup (`set_config('app.organisation_id', ...)`) is also executed on
        # this session and always contains the literal "organisation_id", so a
        # blanket substring scan could never fail even if the filter regressed.
        check_selects = [stmt for stmt in captured_stmts if isinstance(stmt, Select) and "checks" in str(stmt.compile())]
        assert len(check_selects) == 2, f"expected count + list queries, got {len(check_selects)}"
        for stmt in check_selects:
            where_sql = str(stmt.whereclause) if stmt.whereclause is not None else ""
            assert "organisation_id" in where_sql, "check list query is not org-scoped"

    def test_list_filter_by_pipeline(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_value=1),
            _make_result(
                all_value=[
                    _make_check_def(name="Filtered Check"),
                ]
            ),
            _make_result(all_value=[]),  # PolicyGate batch query (chunk 3b)
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(f"{self.URL}?pipeline_id={_PIPELINE_ID}")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

    def test_list_filter_by_check_type(self, admin_client: TestClient) -> None:
        """The guardrail management view lists bound guardrails by filtering the
        check-definitions list on check_type='guardrail' (FAR-223 PR D)."""
        mock_session = _make_mock_session()
        captured_stmts: list[MagicMock] = []

        async def _capturing_execute(stmt: MagicMock, *args: object, **kwargs: object) -> MagicMock:
            captured_stmts.append(stmt)
            idx = len(captured_stmts)
            if idx <= 4:
                return _make_result() if idx == 1 else _make_result(scalar_value=None)
            if idx == 5:
                return _make_result(scalar_value=1)
            return _make_result(all_value=[_make_check_def(name="Guardrail 1")])

        mock_session.execute = _capturing_execute

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(f"{self.URL}?check_type=guardrail")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

        # The count + list queries must both carry the check_type filter.
        check_selects = [stmt for stmt in captured_stmts if isinstance(stmt, Select) and "checks" in str(stmt.compile())]
        assert len(check_selects) == 2, f"expected count + list queries, got {len(check_selects)}"
        for stmt in check_selects:
            where_sql = str(stmt.whereclause) if stmt.whereclause is not None else ""
            assert "check_type" in where_sql, "check list query is not filtered by check_type"

    def test_list_excludes_soft_deleted(self, admin_client: TestClient) -> None:
        """FAR-1009: the list endpoint must exclude soft-deleted check definitions."""
        mock_session = _make_mock_session()
        captured_stmts: list[MagicMock] = []

        async def _capturing_execute(stmt: MagicMock, *args: object, **kwargs: object) -> MagicMock:
            captured_stmts.append(stmt)
            idx = len(captured_stmts)
            if idx <= 4:
                return _make_result() if idx == 1 else _make_result(scalar_value=None)
            if idx == 5:
                return _make_result(scalar_value=0)
            return _make_result(all_value=[])

        mock_session.execute = _capturing_execute

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(self.URL)
        assert resp.status_code == 200

        # The count + list queries must both carry the deleted_at IS NULL filter.
        check_selects = [stmt for stmt in captured_stmts if isinstance(stmt, Select) and "checks" in str(stmt.compile())]
        assert len(check_selects) == 2, f"expected count + list queries, got {len(check_selects)}"
        for stmt in check_selects:
            where_sql = str(stmt.whereclause) if stmt.whereclause is not None else ""
            assert "deleted_at" in where_sql, "check list query does not filter soft-deleted rows"

    def test_list_rejects_invalid_check_type(self, admin_client: TestClient) -> None:
        resp = admin_client.get(f"{self.URL}?check_type=not_a_real_type")
        assert resp.status_code == 422

    def test_list_unauthorized(self, unauth_client: TestClient) -> None:
        resp = unauth_client.get(self.URL)
        assert resp.status_code in (401, 403)


# ── GET /api/v1/checks/{check_id} ────────────────────────────────────────────


class TestGetCheckDefinition:
    URL = "/api/v1/checks"

    def test_get_returns_200(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def(name="My Check")),
            _make_result(scalar_one_value=None),  # PolicyGate query (chunk 3b, no gate)
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "My Check"

    def test_get_masks_guardrail_internals_for_viewer(self, viewer_client: TestClient) -> None:
        guardrail = _make_check_def(
            check_type="guardrail",
            name="block_aws_keys",
            config_json={
                "type": "json_schema",
                "action": "block",
                "schema": {"type": "object", "properties": {"secret": {"type": "string"}}},
            },
        )
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=guardrail),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = viewer_client.get(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 200
        config = resp.json()["config_json"]
        assert config["schema"] == {"redacted": True}
        assert config["type"] == "json_schema"
        assert "secret" not in resp.text

    def test_get_not_found(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=None),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.get(f"{self.URL}/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_get_unauthorized(self, unauth_client: TestClient) -> None:
        resp = unauth_client.get(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code in (401, 403)


# ── PUT /api/v1/checks/{check_id} ────────────────────────────────────────────


class TestUpdateCheckDefinition:
    URL = "/api/v1/checks"

    def test_update_returns_200(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        check_def = _make_check_def(name="Original", pass_threshold=None, suite_id=None)
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # Check lookup (chunk 3b: reads from checks)
            _make_result(scalar_one_value=None),  # PolicyGate lookup for current failure_behaviour
            _make_result(scalar_one_value=check_def),  # judge chokepoint: stored row (reused as the update row)
            _make_result(scalar_one_value=None),  # create_or_update_check: PolicyGate lookup
            _make_result(scalar_one_value=None),  # create_or_update_check: flush
            _make_result(scalar_one_value=None),  # PolicyGate reload for response mapping
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.put(
            f"{self.URL}/{_CHECK_DEF_ID}",
            json={
                "name": "Updated Check",
                "pass_threshold": 0.9,
                "suite_id": "suite-2",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Updated Check"
        assert data["pass_threshold"] == pytest.approx(0.9)
        assert data["suite_id"] == "suite-2"
        # FAR-382: an update bumps the version and snapshots the pre-edit config
        # so a rubric change is explicitly version-scoped.
        assert data["version"] == 2
        assert data["pre_version_raw"] == {"config_json": {"pattern": r"\d+"}}

    def test_update_legacy_judge_config_is_a_typed_422(self, admin_client: TestClient) -> None:
        """Editing a frozen legacy judge config is a coded 422 at the REST edge."""
        legacy_config = {"field": "output", "model_backend_id": str(uuid.uuid4())}
        check_def = _make_check_def(check_type="model_judge", config_json=legacy_config)
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # Check lookup
            _make_result(scalar_one_value=None),  # PolicyGate lookup
            _make_result(scalar_one_value=check_def),  # judge chokepoint: stored row
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.put(
            f"{self.URL}/{_CHECK_DEF_ID}",
            json={"config_json": {**legacy_config, "instructions": "changed"}},
        )

        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "judge_config_legacy_read_only"
        assert "typed" in body["detail"]

    def test_update_not_found(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=None),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.put(f"{self.URL}/{uuid.uuid4()}", json={"name": "Nope"})
        assert resp.status_code == 404

    def test_update_policy_gate_binding_violation_returns_400(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        check_def = _make_check_def(name="Original", pass_threshold=None, suite_id=None)
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # Check lookup
            _make_result(scalar_one_value=None),  # PolicyGate lookup for current failure_behaviour
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        with patch.object(
            checks_routes,
            "create_or_update_check",
            new=AsyncMock(side_effect=PolicyGateBindingViolationError([{"exclusion": "node_id_mismatch"}])),
        ):
            resp = admin_client.put(f"{self.URL}/{_CHECK_DEF_ID}", json={"name": "Updated"})
        assert resp.status_code == 400
        assert "PolicyGate binding violation" in resp.json()["detail"]

    def test_update_operator_succeeds(self, operator_client: TestClient) -> None:
        """FAR-735: operators may update check definitions."""
        mock_session = _make_mock_session()
        check_def = _make_check_def(name="Original", pass_threshold=None, suite_id=None)
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # Check lookup (chunk 3b: reads from checks)
            _make_result(scalar_one_value=None),  # PolicyGate lookup for current failure_behaviour
            _make_result(scalar_one_value=check_def),  # judge chokepoint: stored row (reused as the update row)
            _make_result(scalar_one_value=None),  # create_or_update_check: PolicyGate lookup
            _make_result(scalar_one_value=None),  # create_or_update_check: flush
            _make_result(scalar_one_value=None),  # PolicyGate reload for response mapping
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = operator_client.put(
            f"{self.URL}/{_CHECK_DEF_ID}",
            json={"name": "Op Update"},
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "Op Update"

    def test_update_runner_denied(self, runner_client: TestClient) -> None:
        resp = runner_client.put(f"{self.URL}/{_CHECK_DEF_ID}", json={"name": "Should Fail"})
        assert resp.status_code == 403

    def test_update_unauthorized(self, unauth_client: TestClient) -> None:
        resp = unauth_client.put(f"{self.URL}/{_CHECK_DEF_ID}", json={"name": "Should Fail"})
        assert resp.status_code in (401, 403)


# ── DELETE /api/v1/checks/{check_id} ─────────────────────────────────────────


class TestDeleteCheckDefinition:
    URL = "/api/v1/checks"

    def test_delete_returns_204(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def()),
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204

    def test_delete_not_found(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=None),
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_delete_operator_denied(self, operator_client: TestClient) -> None:
        """FAR-735: DELETE is stricter than its registry floor — admins only."""
        resp = operator_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 403

    def test_delete_runner_denied(self, runner_client: TestClient) -> None:
        resp = runner_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 403

    def test_delete_unauthorized(self, unauth_client: TestClient) -> None:
        resp = unauth_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code in (401, 403)


class TestDeleteCheckDefinitionTwoStep:
    """FAR-309 PR B two-step soft-delete for GUARDRAIL check definitions.

    Step 1 — soft-delete: ``DELETE`` stamps ``deleted_at``/``deleted_by`` on a
    guardrail check definition (the row is retained so snapshot pins referencing
    it take the skipped-with-audit path). Step 2 — purge: ``DELETE ?purge=true``
    hard-removes soft-deleted rows. Non-guardrail checks keep their existing
    hard delete.
    """

    URL = "/api/v1/checks"

    def test_delete_guardrail_check_soft_deletes(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        check_def = _make_check_def(check_type="guardrail")
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # select(Check)
            _make_result(scalar_one_value=None),  # select(PolicyGate) — no live gate
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204
        # Step 1: soft-delete stamps deleted_at/deleted_by; the row is NOT
        # hard-deleted.
        assert check_def.deleted_at is not None
        assert check_def.deleted_by == _USER_ID
        mock_session.delete.assert_not_called()

    def test_delete_guardrail_check_soft_deletes_live_gate(self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """When a live PolicyGate exists for the guardrail, the soft-delete
        stamps deleted_at/deleted_by on the gate too — no orphaned gate."""
        audit = AsyncMock()
        monkeypatch.setattr(checks_routes, "append_audit_event", audit)
        mock_session = _make_mock_session()
        check_def = _make_check_def(check_type="guardrail", name="gatekeeper")
        live_gate = MagicMock()
        live_gate.deleted_at = None
        live_gate.deleted_by = None
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # select(Check)
            _make_result(scalar_one_value=live_gate),  # select(PolicyGate) — live gate
        ]

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204
        assert check_def.deleted_at is not None
        assert live_gate.deleted_at is not None, "the live PolicyGate must be soft-deleted too"
        assert live_gate.deleted_by == _USER_ID
        mock_session.delete.assert_not_called()

    def test_delete_guardrail_check_purge_hard_deletes(self, admin_client: TestClient) -> None:
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def(check_type="guardrail")),
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}?purge=true")
        assert resp.status_code == 204
        # Step 2: purge hard-removes the soft-deleted row.
        mock_session.delete.assert_called_once()

    def test_delete_guardrail_check_soft_delete_writes_audit(self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """The two-step soft-delete writes an org-scoped audit event
        (``check_definition.soft_deleted``) carrying the check identity + name."""
        audit = AsyncMock()
        monkeypatch.setattr(checks_routes, "append_audit_event", audit)
        mock_session = _make_mock_session()
        check_def = _make_check_def(check_type="guardrail", name="no-secrets")
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=check_def),  # select(Check)
            _make_result(scalar_one_value=None),  # select(PolicyGate) — no live gate
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204
        audit.assert_awaited_once()
        _, kwargs = audit.call_args
        assert kwargs["event_type"] == "check_definition.soft_deleted"
        assert kwargs["org_id"] == _ORG_ID
        assert kwargs["resource_type"] == "check_definition"
        assert kwargs["resource_id"] == _CHECK_DEF_ID
        assert kwargs["payload_json"]["check_id"] == str(_CHECK_DEF_ID)
        assert kwargs["payload_json"]["name"] == "no-secrets"
        assert kwargs["payload_json"]["purge"] is False

    def test_delete_guardrail_check_purge_writes_audit(self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """The purge step writes its own audit event
        (``check_definition.purged``) before the row is removed."""
        audit = AsyncMock()
        monkeypatch.setattr(checks_routes, "append_audit_event", audit)
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def(check_type="guardrail")),
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}?purge=true")
        assert resp.status_code == 204
        audit.assert_awaited_once()
        _, kwargs = audit.call_args
        assert kwargs["event_type"] == "check_definition.purged"
        assert kwargs["payload_json"]["purge"] is True

    def test_delete_non_guardrail_check_keeps_hard_delete(self, admin_client: TestClient) -> None:
        """Non-guardrail check definitions keep their existing HARD delete —
        the row is removed, never soft-stamped."""
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def(check_type="regex")),
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204
        mock_session.delete.assert_called_once()

    def test_delete_non_guardrail_check_writes_no_audit_event(self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """The two-step soft-delete audit applies to GUARDRAIL rows only — a
        non-guardrail check keeps its pre-PR-B hard delete WITHOUT an audit
        event (``check_definition.soft_deleted``/``check_definition.purged`` are
        guardrail-row events)."""
        audit = AsyncMock()
        monkeypatch.setattr(checks_routes, "append_audit_event", audit)
        mock_session = _make_mock_session()
        mock_session.execute.side_effect = [
            _make_result(),  # require_permission authz_enforce (kill-switch) read
            _make_result(scalar_value=None),  # set_rls_org
            _make_result(scalar_value=None),  # set_rls_user_context (user_id)
            _make_result(scalar_value=None),  # set_rls_user_context (org_role)
            _make_result(scalar_one_value=_make_check_def(check_type="regex")),
        ]
        mock_session.delete = AsyncMock()

        async def override_session() -> AsyncGenerator[AsyncMock, None]:
            yield mock_session

        app.dependency_overrides[get_db_session] = override_session
        resp = admin_client.delete(f"{self.URL}/{_CHECK_DEF_ID}")
        assert resp.status_code == 204
        mock_session.delete.assert_called_once()
        audit.assert_not_awaited()


# ── POST /api/v1/checks/from-run — redirected insert binding violation ────────


class TestInsertCheckDefinitionBindingViolation:
    """The from-run insert redirects through ``create_or_update_check``; a
    binding violation surfaces as a 400 (chunk 3b write-cutover)."""

    async def test_insert_binding_violation_returns_400(self) -> None:
        from fastapi import HTTPException

        from farna.api.routes.checks import _insert_check_definition

        session = _make_mock_session()
        principal = MagicMock()
        principal.organisation_id = _ORG_ID
        principal.account_id = _USER_ID
        principal.org_role = "admin"
        principal.key_grants = frozenset({"gate.create"})
        run = MagicMock()
        run.pipeline_id = _PIPELINE_ID
        req = MagicMock()
        req.node_id = uuid.uuid4()
        req.name = "from-run"
        req.check_type = "regex"

        with (
            patch.object(
                checks_routes,
                "create_or_update_check",
                new=AsyncMock(side_effect=PolicyGateBindingViolationError([{"exclusion": "node_id_mismatch"}])),
            ),
            pytest.raises(HTTPException) as excinfo,
        ):
            await _insert_check_definition(session, principal, req, run, {"pattern": "x"})

        assert excinfo.value.status_code == 400
        assert "PolicyGate binding violation" in excinfo.value.detail


# --------------------------------------------------------------------------- #
# FAR-1729: source-table pins — the checks routes read ``checks``              #
# --------------------------------------------------------------------------- #
class TestFar1729CheckSourcePins:
    """These routes must look definitions up in ``checks``, not the frozen table.

    ``check_definitions`` was frozen by the 0254 cutover (no production write
    path post-cutover): coverage would silently report every post-cutover
    node uncovered, ``/checks/{id}/timeseries`` would 404 post-cutover checks,
    and ``/checks/compare`` would label their results ``check_name: "unknown"``.
    Each pin fails if the source is reverted.
    """

    @staticmethod
    def _install_capture(session: AsyncMock, *, check_scalar: object = None, check_rows: list | None = None) -> list[str]:
        """Route ``session.execute`` on the compiled statement, capturing SQL text."""
        captured: list[str] = []

        def _execute(stmt, params=None):
            s = str(stmt)
            captured.append(s)
            result = MagicMock()
            result.scalars = MagicMock(return_value=result)
            result.all = MagicMock(return_value=[])
            result.scalar_one_or_none = MagicMock(return_value=None)
            if "set_config" in s:
                return result
            if "FROM pipelines" in s:
                node_id = uuid.uuid4()
                pipeline = MagicMock()
                pipeline.id = _PIPELINE_ID
                pipeline.graph_nodes_json = [{"id": str(node_id)}]
                result.scalar_one_or_none = MagicMock(return_value=pipeline)
                return result
            if "FROM checks" in s:
                result.scalar_one_or_none = MagicMock(return_value=check_scalar)
                result.all = MagicMock(return_value=check_rows or [])
                return result
            return result

        session.execute = AsyncMock(side_effect=_execute)
        return captured

    @staticmethod
    def _principal() -> MagicMock:
        principal = MagicMock()
        principal.organisation_id = _ORG_ID
        principal.account_id = _USER_ID
        principal.org_role = "admin"
        return principal

    async def test_check_coverage_reads_checks_table(self) -> None:
        session = _make_mock_session()
        captured = self._install_capture(session)
        principal = self._principal()

        response = await checks_routes.check_coverage(pipeline_id=_PIPELINE_ID, session=session, principal=principal)

        assert response["summary"]["total_nodes"] == 1
        stale = [s for s in captured if "check_definitions" in s]
        assert not stale, f"check_coverage must not read the frozen table: {stale}"
        assert any("FROM checks" in s for s in captured), f"no checks read captured: {captured}"

    async def test_check_timeseries_exists_lookup_reads_checks_table(self) -> None:
        """The exists/name lookup (not the FAR-1725-owned raw aggregates)."""
        session = _make_mock_session()
        check_row = MagicMock()
        check_row.name = "post-cutover-check"
        captured = self._install_capture(session, check_scalar=check_row)
        principal = self._principal()

        response = await checks_routes.check_timeseries(check_id=_CHECK_DEF_ID, days=7, session=session, principal=principal)

        assert response["check_name"] == "post-cutover-check"
        # The definition lookup is the ORM select against ``checks`` (the raw
        # aggregate queries — FAR-1725-owned — join ``checks`` as ``ed`` and
        # never emit a ``FROM checks`` clause).
        lookups = [s for s in captured if "FROM checks" in s]
        assert lookups, f"no definition lookup captured: {captured}"
        stale = [s for s in lookups if "check_definitions" in s]
        assert not stale, f"timeseries lookup must not read the frozen table: {stale}"

    async def test_fetch_check_definitions_reads_checks_table(self) -> None:
        session = _make_mock_session()
        captured = self._install_capture(session, check_rows=[])
        principal = self._principal()

        defs = await checks_routes._fetch_check_definitions({_CHECK_DEF_ID}, session, principal)

        assert defs == {}
        stale = [s for s in captured if "check_definitions" in s]
        assert not stale, f"_fetch_check_definitions must not read the frozen table: {stale}"
        assert any("FROM checks" in s for s in captured), f"no checks read captured: {captured}"
