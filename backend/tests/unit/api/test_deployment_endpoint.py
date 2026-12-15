"""Unit tests for the deployment info endpoint.

FAR-880 follow-up: the endpoint stays UNAUTHENTICATED — the CI/CD deploy
pipelines (deploy.yml, rc-validate.yml, deploy-watchdog.yml,
deploy-staleness-check.yml) call it without a principal to verify which build
is live. Sensitive local fields (hostname, ci_job_url) are removed from the
response instead.

FAR-1975: ``git_branch`` and ``git_commit_message`` are also removed. They are
free text from the *deployment's* source repository (which a self-hosted
operator may keep private, so the "the repo is public" premise does not
generalise) and no deploy workflow reads them.
"""

from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes import deployment
from farna.settings import Settings, get_settings


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        redis_url="",
    )


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    # Deliberately NO auth principal override: the endpoint is public.
    session = MagicMock()
    result = MagicMock()
    result.scalar_one.return_value = 0
    # FAR-3135: ``deployment_info`` also aggregates the deferred-admission
    # population, which reads ``.one()`` -> (count, oldest marker).
    result.one.return_value = (0, None)
    result.one_or_none.return_value = (0, None)
    session.execute = AsyncMock(return_value=result)
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[deployment.get_system_db_session] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestDeploymentDrain:
    @pytest.mark.parametrize(
        ("authorization", "expected_status"),
        [(None, 503), ("Basic secret", 503), ("Bearer wrong", 403)],
    )
    def test_missing_or_invalid_token_is_rejected(self, client: TestClient, authorization: str | None, expected_status: int) -> None:
        headers = {} if authorization is None else {"Authorization": authorization}
        with patch.dict("os.environ", {"FARNA_CONTROL_DEPLOY_DRAIN_TOKEN": "right"}, clear=False):
            response = client.post("/api/v1/deployment/drain?active=true", headers=headers)
        assert response.status_code == expected_status

    def test_unconfigured_token_is_rejected(self, client: TestClient) -> None:
        with patch.dict("os.environ", {}, clear=True):
            response = client.post("/api/v1/deployment/drain?active=true", headers={"Authorization": "Bearer right"})
        assert response.status_code == 503

    @pytest.mark.parametrize("active", [True, False])
    def test_valid_token_persists_value_and_audits(self, client: TestClient, active: bool) -> None:
        session = app.dependency_overrides[deployment.get_system_db_session]()
        with (
            patch.dict("os.environ", {"FARNA_CONTROL_DEPLOY_DRAIN_TOKEN": "right"}, clear=False),
            patch.object(deployment, "_set_drain", new_callable=AsyncMock) as set_drain,
            # FAR-3149: releasing the drain also nudges the reconcile. Pinned as
            # its own behaviour in tests/unit/core/test_takeover_redispatch.py.
            patch.object(deployment, "nudge_dispatcher_reconcile", new_callable=AsyncMock),
        ):
            response = client.post(
                f"/api/v1/deployment/drain?active={str(active).lower()}",
                headers={"Authorization": "Bearer right"},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["active"] is active
        if active:
            # Entering the drain releases nothing.
            assert body["admission_deferred_runs_released"] is None
            set_drain.assert_awaited_once_with(session, active, admission_deferred_runs=None)
        else:
            assert body["admission_deferred_runs_released"] == 0
            set_drain.assert_awaited_once_with(session, active, admission_deferred_runs=0)

    @pytest.mark.asyncio
    async def test_set_drain_writes_config_and_audit(self) -> None:
        session = MagicMock()
        with (
            patch.object(deployment, "acquire_deployment_drain_lock", new_callable=AsyncMock) as lock,
            patch.object(deployment, "update_config", new_callable=AsyncMock) as update,
            patch.object(deployment, "append_system_audit_event", new_callable=AsyncMock) as audit,
        ):
            await deployment._set_drain(session, True)
        lock.assert_awaited_once_with(session)
        update.assert_awaited_once()
        assert update.await_args.args[:2] == (session, "deployment_drain")
        assert update.await_args.args[2]["active"] is True
        audit.assert_awaited_once_with(
            session,
            event_type="deployment_drain_changed",
            resource_type="deployment",
            payload_json={"active": True, "source": "deploy-workflow"},
        )

    @pytest.mark.asyncio
    async def test_set_drain_records_the_released_deferred_count(self) -> None:
        """Releasing the drain records how many deferred fires it unblocked."""
        session = MagicMock()
        with (
            patch.object(deployment, "acquire_deployment_drain_lock", new_callable=AsyncMock),
            patch.object(deployment, "update_config", new_callable=AsyncMock),
            patch.object(deployment, "append_system_audit_event", new_callable=AsyncMock) as audit,
        ):
            await deployment._set_drain(session, False, admission_deferred_runs=3)
        audit.assert_awaited_once_with(
            session,
            event_type="deployment_drain_changed",
            resource_type="deployment",
            payload_json={"active": False, "source": "deploy-workflow", "admission_deferred_runs": 3},
        )


class TestDeploymentInfo:
    def test_unauthenticated_reachable_returns_200(self, client: TestClient) -> None:
        """No Authorization header — an unauthenticated caller still gets 200."""
        resp = client.get("/api/v1/deployment")
        assert resp.status_code == 200

    def test_response_has_required_fields(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert "version" in body
        assert "uptime_seconds" in body
        assert "started_at" in body
        assert "python_version" in body
        assert "environment" in body
        assert "git_sha" in body
        assert "git_commit_timestamp" in body
        assert "build_timestamp" in body
        assert body["active_sandbox_runs"] == 0

    def test_source_repo_free_text_absent(self, client: TestClient) -> None:
        """FAR-1975: no free text from the deployment's source repo is exposed."""
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert "git_branch" not in body
        assert "git_commit_message" not in body

    def test_sensitive_fields_absent(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert "hostname" not in body
        assert "ci_job_url" not in body

    def test_no_tenant_or_credential_fields(self, client: TestClient) -> None:
        """The unauthenticated response carries no org/tenant/user/credential key."""
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        forbidden_terms = ("org", "tenant", "user", "secret", "token", "password", "credential", "key")
        matched = [key for key in body if any(term in key.lower() for term in forbidden_terms)]
        assert not matched

    def test_version_is_non_empty_string(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert isinstance(body["version"], str)
        assert body["version"]

    def test_uptime_is_positive_int(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert isinstance(body["uptime_seconds"], int)
        assert body["uptime_seconds"] >= 0

    def test_started_at_is_valid_iso_datetime(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        parsed = datetime.fromisoformat(body["started_at"])
        # started_at is UTC and tz-aware — it must round-trip to the same instant
        assert parsed.tzinfo is not None
        assert parsed.isoformat() == body["started_at"]

    def test_environment_defaults_to_development(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert body["environment"] == "development"

    def test_build_metadata_fields_are_strings(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        for field in (
            "git_sha",
            "git_commit_timestamp",
            "build_timestamp",
        ):
            assert isinstance(body[field], str), f"{field} should be a string"

    def test_active_sandbox_runs_is_reported(self, client: TestClient) -> None:
        session = app.dependency_overrides[deployment.get_system_db_session]()
        result = MagicMock()
        result.scalar_one.return_value = 3
        result.one.return_value = (0, None)
        result.one_or_none.return_value = (0, None)
        session.execute = AsyncMock(return_value=result)
        body = client.get("/api/v1/deployment").json()
        assert body["active_sandbox_runs"] == 3

    def test_active_sandbox_query_excludes_non_running_runs(self, client: TestClient) -> None:
        session = app.dependency_overrides[deployment.get_system_db_session]()
        result = MagicMock()
        result.scalar_one.return_value = 0
        result.one.return_value = (0, None)
        result.one_or_none.return_value = (0, None)
        session.execute = AsyncMock(return_value=result)
        client.get("/api/v1/deployment")
        statements = [str(call.args[0]) for call in session.execute.call_args_list]
        assert any("runs.status" in sql for sql in statements)
        assert any("sandbox_dispatch_state" in sql for sql in statements)

    def test_build_metadata_falls_back_to_empty(self, client: TestClient) -> None:
        resp = client.get("/api/v1/deployment")
        body = resp.json()
        assert not body["git_sha"]

    def test_deferred_admission_population_is_reported(self, client: TestClient) -> None:
        """FAR-3135: the operator sees fires the drain is holding, and how long."""
        session = app.dependency_overrides[deployment.get_system_db_session]()
        result = MagicMock()
        result.scalar_one.return_value = 0
        oldest = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        result.one.return_value = (4, oldest)
        result.one_or_none.return_value = (4, oldest)
        session.execute = AsyncMock(return_value=result)

        body = client.get("/api/v1/deployment").json()

        assert body["deferred_admission_runs"] == 4
        assert body["deferred_admission_oldest_at"] == oldest.isoformat()

    def test_deferred_admission_is_null_when_empty(self, client: TestClient) -> None:
        body = client.get("/api/v1/deployment").json()
        assert body["deferred_admission_runs"] == 0
        assert body["deferred_admission_oldest_at"] is None

    def test_release_nudges_the_reconcile_and_reports_the_released_count(self, client: TestClient) -> None:
        """FAR-3135: releasing is the prompt dispatch, not the next cron tick.

        The release nudge runs ``dispatcher_reconcile`` immediately; its
        pending-not-dispatched leg reaches ``dispatch_run`` for every deferred
        run, which clears the marker and enqueues.
        """
        session = app.dependency_overrides[deployment.get_system_db_session]()
        result = MagicMock()
        result.scalar_one.return_value = 0
        result.one.return_value = (2, datetime(2026, 1, 1, tzinfo=UTC))
        result.one_or_none.return_value = (2, datetime(2026, 1, 1, tzinfo=UTC))
        session.execute = AsyncMock(return_value=result)
        with (
            patch.dict("os.environ", {"FARNA_CONTROL_DEPLOY_DRAIN_TOKEN": "right"}, clear=False),
            patch.object(deployment, "_set_drain", new_callable=AsyncMock) as set_drain,
            patch.object(deployment, "nudge_dispatcher_reconcile", new_callable=AsyncMock) as nudge,
        ):
            response = client.post(
                "/api/v1/deployment/drain?active=false",
                headers={"Authorization": "Bearer right"},
            )

        assert response.status_code == 200
        assert response.json()["admission_deferred_runs_released"] == 2
        set_drain.assert_awaited_once_with(session, False, admission_deferred_runs=2)
        nudge.assert_awaited_once_with(source="deploy-drain-released")


class TestDeploymentInfoAutobeginDisabledSession:
    """Regression: ``deployment_info`` must not read on an untransacted session.

    The unit fixture above mocks ``session.execute`` wholesale, which is exactly
    why the missing ``session.begin()`` was invisible. This drives a real
    sqlite session built with ``autobegin=False`` (the system DI session
    contract) so an unwrapped read raises
    ``InvalidRequestError: Autobegin is disabled on this Session``.
    """

    def test_reads_on_autobegin_disabled_session(self) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

        from farna.db.models.run import Run
        from farna.db.models.system_config import SystemConfig

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        async def override_session() -> AsyncGenerator[AsyncSession, None]:
            async with engine.begin() as conn:
                await conn.run_sync(Run.__table__.create)
                await conn.run_sync(SystemConfig.__table__.create)
            factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
            async with factory() as session:
                yield session
            await engine.dispose()

        app.dependency_overrides[get_settings] = _make_settings
        app.dependency_overrides[deployment.get_system_db_session] = override_session
        try:
            resp = TestClient(app).get("/api/v1/deployment")
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["active_sandbox_runs"] == 0
        assert body["deployment_drain"] is False
