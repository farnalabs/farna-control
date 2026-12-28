"""Backend tests for the onboarding runner preflight (FAR-3568)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from tests.unit.api.mock_session import configure_mock_session

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.onboarding_jobs.contracts import JobKind
from farna.core.onboarding_jobs.preflight import (
    RunnerPreflightRequest,
    build_runner_preflight,
)
from farna.db.bundled_runner_template import BUNDLED_RUNNER_CAPABILITIES
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.organisation import Organisation
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000090a1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000090a2")
_PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000090a3")
_MODEL = uuid.UUID("00000000-0000-0000-0000-0000000090a4")
_MODEL_MISSING = uuid.UUID("00000000-0000-0000-0000-0000000090a5")
_FOLDER = uuid.UUID("00000000-0000-0000-0000-0000000090a6")
_MISSING_FOLDER = uuid.UUID("00000000-0000-0000-0000-0000000090a7")
_VALID_32 = "a" * 32


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [
        Organisation.__table__,
        Account.__table__,
        EnvironmentProfile.__table__,
        ModelBackend.__table__,
    ]
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    yield eng
    await eng.dispose()


async def _seed(
    session: AsyncSession,
    *,
    provider_type: str = "runner_docker",
    config_json: dict[str, object] | None = None,
    capabilities_json: list[str] | None = None,
    folder_path: str,
    read_only: bool = False,
    profile_status: str = "active",
    model_status: str = "active",
    image_ref: str | None = None,
    profile_name: str = "Selected runner",
) -> None:
    session.add(Organisation(id=_ORG, name="Preflight org", slug=f"preflight-{uuid.uuid4().hex[:8]}"))
    session.add(Account(id=_ACCOUNT, email="preflight@example.com", display_name="Preflight"))
    await session.flush()
    session.add(
        EnvironmentProfile(
            id=_PROFILE,
            organisation_id=_ORG,
            name=profile_name,
            provider_type=provider_type,
            account_id=_ACCOUNT,
            visibility="org",
            status=profile_status,
            capabilities_json=capabilities_json if capabilities_json is not None else list(BUNDLED_RUNNER_CAPABILITIES),
            image_ref=image_ref,
            config_json=config_json or {},
        )
    )
    session.add(
        ModelBackend(
            id=_MODEL,
            organisation_id=_ORG,
            name="primary",
            display_name="Primary",
            provider="openai",
            model_id="gpt-4o",
            credentials_ciphertext=b"cipher",
            account_id=_ACCOUNT,
            status=model_status,
        )
    )
    org = await session.get(Organisation, _ORG)
    assert org is not None
    org.settings_json = {
        "runner_workspace_folders": {
            str(_FOLDER): {
                "name": "Project",
                "path": folder_path,
                "read_only": read_only,
                "is_default": False,
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        }
    }
    await session.flush()


async def _run_preflight(
    engine: AsyncEngine,
    *,
    provider_type: str = "runner_docker",
    config_json: dict[str, object] | None = None,
    capabilities_json: list[str] | None = None,
    folder_path: str | None = None,
    folder_read_only: bool = False,
    request: RunnerPreflightRequest | None = None,
    configured_providers: tuple[str, ...] = ("runner_docker",),
    docker_configured: bool = True,
    local_state: str = "available",
    profile_status: str = "active",
    model_status: str = "active",
    image_ref: str | None = None,
    probe_rows: list[object] | None = None,
    profile_name: str = "Selected runner",
) -> object:
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as session, session.begin():
        await _seed(
            session,
            provider_type=provider_type,
            config_json=config_json,
            capabilities_json=capabilities_json,
            folder_path=folder_path or "/definitely/missing/workspace",
            read_only=folder_read_only,
            profile_status=profile_status,
            model_status=model_status,
            image_ref=image_ref,
            profile_name=profile_name,
        )
    req = request or RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX)
    rows = probe_rows if probe_rows is not None else [SimpleNamespace(engine_reachable=True, images_present=True, probed_at=datetime.now(UTC))]
    with (
        patch("farna.core.onboarding_jobs.preflight.configured_runner_providers", return_value=configured_providers),
        patch("farna.core.onboarding_jobs.preflight.docker_engine_configured", return_value=docker_configured),
        patch("farna.core.onboarding_jobs.preflight.list_runner_probe_cache", AsyncMock(return_value=rows)),
        patch(
            "farna.core.onboarding_jobs.preflight.local_runner_status",
            AsyncMock(return_value=SimpleNamespace(state=local_state)),
        ),
    ):
        async with maker() as session, session.begin():
            await set_rls_org(session, _ORG)
            return await build_runner_preflight(session, org_id=_ORG, request=req)


def _mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_mock_session(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    session = _mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = lambda: Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


async def test_preflight_ready_for_configured_runner(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    folder.chmod(0o777)
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            model_backend_id=_MODEL,
            source_ref="main",
            source_sha="abc123",
        ),
    )
    assert response.state == "ready"
    assert response.provider_type == "runner_docker"
    assert response.workspace == {"selected": True, "folder_id": str(_FOLDER), "name": "Project", "read_only": False, "is_default": False}
    assert response.model["id"] == str(_MODEL)
    assert response.model["status"] == "active"
    assert response.source == {"ref": "main", "sha": "abc123", "state": "supplied_unverified"}
    assert str(folder) not in response.model_dump_json()


async def test_preflight_refuses_unavailable_runner(engine: AsyncEngine) -> None:
    response = await _run_preflight(engine, docker_configured=False)
    assert response.state == "refused"
    assert response.error_code == "runner_unavailable"


async def test_preflight_refuses_unsupported_provider(engine: AsyncEngine) -> None:
    response = await _run_preflight(engine, provider_type="kubernetes", configured_providers=())
    assert response.state == "refused"
    assert response.error_code == "unsupported_provider"


async def test_preflight_refuses_missing_allowlist_entry(engine: AsyncEngine, tmp_path: Path) -> None:
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_MISSING_FOLDER)},
        folder_path=str(tmp_path / "other"),
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_folder_not_allowlisted"


async def test_preflight_refuses_missing_folder_on_disk(engine: AsyncEngine, tmp_path: Path) -> None:
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(tmp_path / "gone"),
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_folder_unavailable"


async def test_preflight_refuses_read_only_for_local_runner(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "readonly"
    folder.mkdir()
    response = await _run_preflight(
        engine,
        provider_type="local",
        configured_providers=(),
        local_state="available",
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        folder_read_only=True,
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_read_only_unsupported"


async def test_preflight_refuses_workspace_selection_on_unsupported_provider(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        provider_type="e2b",
        configured_providers=("e2b",),
        config_json={"workspace_folder_id": str(_FOLDER)},
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_selection_unsupported"


async def test_preflight_refuses_unapproved_capability(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            required_capabilities=["merge"],
        ),
    )
    assert response.state == "refused"
    assert response.error_code == "capability_not_approved"
    assert response.missing_capabilities == ["merge"]


async def test_preflight_refuses_otherwise_ready_profile_missing_job_capability(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        capabilities_json=[],
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX),
    )
    assert response.state == "refused"
    assert response.error_code == "capability_not_approved"
    assert response.missing_capabilities == ["harness:opencodev1"]


async def test_preflight_refuses_job_requested_without_required_credential_scope(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            credential_scopes=["push"],
        ),
    )
    assert response.state == "refused"
    assert response.error_code == "capability_not_approved"
    assert response.missing_capabilities == ["repository.read"]


async def test_preflight_defaults_credential_scopes_from_the_job_policy(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.REVIEW_A_PR),
    )
    assert response.state == "ready"


def test_preflight_rejects_malformed_source_shape() -> None:
    with pytest.raises(ValueError, match="commit SHA"):
        RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, source_sha="not-hex")
    with pytest.raises(ValueError, match="repository ref"):
        RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, source_ref="bad ref")
    empty_source = RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, source_ref=None, source_sha=None)
    assert empty_source.source_ref is None
    assert empty_source.source_sha is None


async def test_preflight_refuses_unavailable_model(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            model_backend_id=_MODEL_MISSING,
        ),
    )
    assert response.state == "refused"
    assert response.error_code == "model_unavailable"


async def test_preflight_refuses_unknown_profile(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(profile_id=uuid.uuid4(), job=JobKind.FIND_AND_FIX),
    )
    assert response.state == "refused"
    assert response.error_code == "runner_profile_unavailable"


def test_preflight_refusal_is_audited_without_host_paths(client: TestClient) -> None:
    from farna.core.onboarding_jobs.preflight import RunnerPreflightResponse

    refused = RunnerPreflightResponse(
        state="refused",
        profile_id=_PROFILE,
        profile_name="Selected runner",
        provider_type="local",
        runner="Selected runner",
        workspace={},
        capabilities=[],
        error_code="workspace_folder_unavailable",
        detail="Allowlisted workspace folder 'Project' is no longer available.",
    )
    with (
        patch("farna.api.routes.onboarding.build_runner_preflight", AsyncMock(return_value=refused)),
        patch("farna.api.routes.onboarding.append_audit_event_isolated", AsyncMock()) as audit,
    ):
        response = client.post(
            "/api/v1/onboarding/runner-preflight",
            json={"profile_id": str(_PROFILE), "job": "find-and-fix"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "refused"
    assert body["error_code"] == "workspace_folder_unavailable"
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["event_type"] == "onboarding_runner_preflight_refused"
    assert kwargs["payload"] == {"job": "find-and-fix", "error_code": "workspace_folder_unavailable"}
    assert "/" not in str(kwargs["payload"])


async def test_preflight_ready_ephemeral_workspace_without_model(engine: AsyncEngine) -> None:
    response = await _run_preflight(engine)
    assert response.state == "ready"
    assert response.workspace == {"selected": False, "mode": "ephemeral"}
    assert response.source == {"ref": None, "sha": None, "state": "unresolved"}
    assert response.model == {"id": None, "status": None}


async def test_preflight_refuses_inactive_profile(engine: AsyncEngine) -> None:
    response = await _run_preflight(engine, profile_status="inactive")
    assert response.state == "refused"
    assert response.error_code == "runner_unavailable"


async def test_preflight_ready_for_configured_kubernetes_profile(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        provider_type="kubernetes",
        configured_providers=("kubernetes",),
        image_ref="ghcr.io/example/runner:1",
    )
    assert response.state == "ready"
    assert response.provider_type == "kubernetes"


async def test_preflight_refuses_unreachable_docker_probe(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        probe_rows=[SimpleNamespace(engine_reachable=False, images_present=None, probed_at=datetime.now(UTC))],
    )
    assert response.state == "refused"
    assert response.error_code == "runner_unavailable"


async def test_preflight_refuses_kubernetes_profile_without_image(engine: AsyncEngine) -> None:
    missing = await _run_preflight(engine, provider_type="kubernetes", configured_providers=("kubernetes",))
    assert missing.state == "refused"
    assert missing.error_code == "runner_unavailable"


async def test_preflight_refuses_kubernetes_profile_with_placeholder_image(engine: AsyncEngine) -> None:
    placeholder = await _run_preflight(
        engine,
        provider_type="kubernetes",
        configured_providers=("kubernetes",),
        image_ref="ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "0" * 64,
    )
    assert placeholder.state == "refused"
    assert placeholder.error_code == "runner_unavailable"


async def test_runner_available_rejects_unknown_provider() -> None:
    from farna.core.onboarding_jobs.preflight import _runner_available

    assert await _runner_available(None, _ORG, SimpleNamespace(provider_type="unknown-provider")) is False


async def test_workspace_summary_handles_invalid_uuid_and_missing_allowlist_folder(engine: AsyncEngine, tmp_path: Path) -> None:
    from farna.core.onboarding_jobs.preflight import _workspace_summary
    from farna.db.rls import set_rls_org

    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as session, session.begin():
        await _seed(session, folder_path=str(tmp_path / "project"))
    invalid = SimpleNamespace(config_json={"workspace_folder_id": "not-a-uuid"})
    missing = SimpleNamespace(config_json={"workspace_folder_id": str(_MISSING_FOLDER)})
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        invalid_summary = await _workspace_summary(session, org_id=_ORG, profile=invalid)
        missing_summary = await _workspace_summary(session, org_id=_ORG, profile=missing)
    assert invalid_summary["selected"] is True
    assert invalid_summary["folder_id"] is None
    assert missing_summary["selected"] is True
    assert missing_summary["name"] is None


async def test_preflight_refuses_requested_read_only_for_local_read_write_folder(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "rw"
    folder.mkdir()
    response = await _run_preflight(
        engine,
        provider_type="local",
        configured_providers=(),
        local_state="available",
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        folder_read_only=False,
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, read_only=True),
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_read_only_unsupported"


async def test_preflight_allows_requested_read_only_for_local_ephemeral_workspace(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        provider_type="local",
        configured_providers=(),
        local_state="available",
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, read_only=True),
    )
    assert response.state == "ready"
    assert response.workspace == {"selected": False, "mode": "ephemeral"}


async def test_preflight_refuses_unavailable_local_runner(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        provider_type="local",
        configured_providers=(),
        local_state="unavailable",
    )
    assert response.state == "refused"
    assert response.error_code == "runner_unavailable"


async def test_preflight_refuses_inactive_model(engine: AsyncEngine) -> None:
    response = await _run_preflight(
        engine,
        model_status="inactive",
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            model_backend_id=_MODEL,
        ),
    )
    assert response.state == "refused"
    assert response.error_code == "model_unavailable"


def test_preflight_refusal_suppresses_the_coarse_success_audit(client: TestClient) -> None:
    from farna.core.onboarding_jobs.preflight import RunnerPreflightResponse

    refused = RunnerPreflightResponse(
        state="refused",
        profile_id=_PROFILE,
        profile_name="Selected runner",
        provider_type="local",
        runner="Selected runner",
        workspace={},
        capabilities=[],
        error_code="runner_unavailable",
        detail="The selected runner is not available.",
    )
    with (
        patch("farna.api.routes.onboarding.build_runner_preflight", AsyncMock(return_value=refused)),
        patch("farna.api.routes.onboarding.append_audit_event_isolated", AsyncMock()),
        patch("farna.core.audit_coverage._emit", AsyncMock()) as emit,
    ):
        response = client.post(
            "/api/v1/onboarding/runner-preflight",
            json={"profile_id": str(_PROFILE), "job": "find-and-fix"},
        )
    assert response.status_code == 200
    assert response.json()["state"] == "refused"
    emit.assert_not_awaited()


def test_preflight_ready_route_does_not_audit_a_refusal(client: TestClient) -> None:
    from farna.core.onboarding_jobs.preflight import RunnerPreflightResponse

    ready = RunnerPreflightResponse(
        state="ready",
        profile_id=_PROFILE,
        profile_name="Selected runner",
        provider_type="runner_docker",
        runner="Selected runner",
        workspace={"selected": False, "mode": "ephemeral"},
        capabilities=[],
        source={"ref": None, "sha": None},
        model={"id": None, "status": None},
    )
    with (
        patch("farna.api.routes.onboarding.build_runner_preflight", AsyncMock(return_value=ready)),
        patch("farna.api.routes.onboarding.append_audit_event_isolated", AsyncMock()) as audit,
    ):
        response = client.post(
            "/api/v1/onboarding/runner-preflight",
            json={"profile_id": str(_PROFILE), "job": "find-and-fix"},
        )
    assert response.status_code == 200
    assert response.json()["state"] == "ready"
    audit.assert_not_awaited()


async def test_preflight_refuses_docker_workspace_folder_inaccessible_to_runner(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "private"
    folder.mkdir()
    with patch("farna.core.workspace_selection._docker_runner_can_access", return_value=False):
        response = await _run_preflight(
            engine,
            config_json={"workspace_folder_id": str(_FOLDER)},
            folder_path=str(folder),
        )
    assert response.state == "refused"
    assert response.error_code == "workspace_folder_not_accessible_to_runner"


async def test_preflight_accepts_runner_profile_name_containing_a_comma(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "comma-name"
    folder.mkdir()
    folder.chmod(0o777)
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        profile_name="Runner, One",
    )
    assert response.state == "ready"
    assert response.runner == "Runner, One"


async def test_dispatch_workspace_validation_refuses_missing_org_context(engine: AsyncEngine) -> None:
    from farna.core.workspace_selection import (
        WorkspaceSelectionRefusedError,
        validate_profile_workspace_selection_for_dispatch,
    )

    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as session, session.begin():
        with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
            await validate_profile_workspace_selection_for_dispatch(
                session,
                org_id="not-a-uuid",
                profile_config={"workspace_folder_id": str(_FOLDER)},
                provider_type="runner_docker",
            )
    assert excinfo.value.code == "workspace_allowlist_unavailable"


async def test_preflight_refuses_read_only_request_for_docker_read_write_folder(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "docker-rw"
    folder.mkdir()
    folder.chmod(0o777)
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        folder_read_only=False,
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, read_only=True),
    )
    assert response.state == "refused"
    assert response.error_code == "workspace_read_only_unsupported"


async def test_preflight_accepts_read_only_docker_folder_for_read_only_request(engine: AsyncEngine, tmp_path: Path) -> None:
    folder = tmp_path / "docker-ro"
    folder.mkdir()
    folder.chmod(0o555)
    response = await _run_preflight(
        engine,
        config_json={"workspace_folder_id": str(_FOLDER)},
        folder_path=str(folder),
        folder_read_only=True,
        request=RunnerPreflightRequest(profile_id=_PROFILE, job=JobKind.FIND_AND_FIX, read_only=True),
    )
    assert response.state == "ready"


async def test_preflight_compromise_refuses_disallowed_job_scope(engine: AsyncEngine) -> None:
    refused = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.FIND_AND_FIX,
            credential_scopes=["merge"],
        ),
    )
    assert refused.state == "refused"
    assert refused.error_code == "capability_not_approved"


async def test_preflight_refuses_review_job_with_delivery_scopes(engine: AsyncEngine) -> None:
    review_refused = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.REVIEW_A_PR,
            credential_scopes=["repository.read", "push", "pr.create"],
        ),
    )
    assert review_refused.state == "refused"
    assert review_refused.error_code == "capability_not_approved"


async def test_preflight_accepts_review_job_with_review_scope(engine: AsyncEngine) -> None:
    review_ok = await _run_preflight(
        engine,
        request=RunnerPreflightRequest(
            profile_id=_PROFILE,
            job=JobKind.REVIEW_A_PR,
            credential_scopes=["pr.review"],
        ),
    )
    assert review_ok.state == "ready"
