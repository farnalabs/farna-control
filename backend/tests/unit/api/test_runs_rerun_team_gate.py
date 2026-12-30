"""FAR-2908: re-run applies the same team check as a new run.

``POST /api/v1/runs/{run_id}/rerun`` creates a new run on the source run's
pipeline, so it answers to the same team gate as ``POST /api/v1/runs``: a
team-private pipeline may be run by members of the owning team and by org
admins.

The real FastAPI dependency chain runs, from a signed JWT in the
``Authorization`` header. Stubbed: the identity re-read (a database read), the
database session, the run / pipeline CRUD reads, run creation and dispatch.
The session double does not emulate Postgres row-level security, so these
tests pin the application-layer decision on its own.
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import runs as runs_module
from farna.api.services import run_application as run_application_module
from farna.api.team_scope import TEAM_BOUNDARY_VIOLATION_CODE
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal, create_access_token
from farna.settings import get_settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.api.test_runs_rerun_endpoint import (
    _ORG_ID,
    _SOURCE_RUN_ID,
    _USER_ID,
    _VALID_32,
    _make_pipeline,
    _make_rerun_run,
    _make_settings,
    _make_snapshot,
    _make_source_run,
)

_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_NOT_MEMBER_DETAIL = "Not a member of the team that owns this resource"


class _Harness(NamedTuple):
    client: TestClient
    member_of: set[uuid.UUID]
    membership_reads: list[uuid.UUID]


def _session(member_of: set[uuid.UUID], membership_reads: list[uuid.UUID]) -> AsyncMock:
    """The house session double, answering the membership probe and snapshot read."""
    session = configure_mock_session(AsyncMock())
    fallback = session.execute.side_effect

    def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        sql = str(stmt)
        if "FROM team_memberships" in sql:
            team_id = next(v for k, v in stmt.compile().params.items() if k.startswith("team_id"))
            membership_reads.append(team_id)
            result = MagicMock()
            result.first.return_value = (uuid.uuid4(),) if team_id in member_of else None
            return result
        if "FROM pipeline_snapshots" in sql:
            result = MagicMock()
            result.scalar_one_or_none.return_value = _make_snapshot()
            return result
        if "FROM observation_captures" in sql:
            result = MagicMock()
            result.all.return_value = []
            return result
        return fallback(stmt, *args, **kwargs)

    session.execute.side_effect = _execute
    return session


@pytest.fixture(autouse=True)
def _stub_run_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _markers(session: Any, *, run_id: Any, organisation_id: Any = None) -> Any:
        return None

    monkeypatch.setattr(runs_module, "read_run_markers", _markers)


@pytest.fixture
def harness() -> Generator[_Harness, None, None]:
    member_of: set[uuid.UUID] = set()
    membership_reads: list[uuid.UUID] = []
    session = _session(member_of, membership_reads)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_plan_context] = lambda: plan
    yield _Harness(TestClient(app), member_of, membership_reads)
    app.dependency_overrides.clear()


def _headers(role: str) -> dict[str, str]:
    token = create_access_token(
        subject="testuser",
        secret_key=_VALID_32,
        organisation_id=str(_ORG_ID),
        account_id=str(_USER_ID),
        org_role=role,
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


def _pipeline(owner_team_id: uuid.UUID | None, visibility: str) -> MagicMock:
    pipeline = _make_pipeline()
    pipeline.owner_team_id = owner_team_id
    pipeline.visibility = visibility
    return pipeline


def _source_run(owner_team_id: uuid.UUID | None) -> MagicMock:
    run = _make_source_run()
    run.owner_team_id = owner_team_id
    return run


def _rerun(
    harness: _Harness,
    *,
    role: str,
    pipeline: MagicMock,
    source_run: MagicMock,
) -> tuple[Any, AsyncMock, AsyncMock]:
    create_run = AsyncMock(return_value=_make_rerun_run())
    dispatch = AsyncMock()
    with (
        patch("farna.auth.dependencies._verify_identity", new=AsyncMock(return_value=role)),
        # Read only when the source run carries no owner stamp.
        patch(
            "farna.db.crud.team_scope.pipeline_team_scope_team_blind",
            new=AsyncMock(return_value=SimpleNamespace(owner_team_id=pipeline.owner_team_id, visibility=pipeline.visibility)),
        ),
        patch.object(runs_module, "get_run", new=AsyncMock(return_value=source_run)),
        # The rerun use case (pipeline load + run insertion) lives in the
        # run-start application service, so its collaborators are patched there.
        patch.object(run_application_module, "get_pipeline", new=AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "create_run", new=create_run),
        patch.object(runs_module, "dispatch_run", new=dispatch),
    ):
        response = harness.client.post(
            f"/api/v1/runs/{_SOURCE_RUN_ID}/rerun",
            headers=_headers(role),
        )
    return response, create_run, dispatch


@pytest.mark.parametrize("role", ["runner", "operator"])
def test_rerun_by_non_member_of_team_private_pipeline_is_refused(harness: _Harness, role: str) -> None:
    response, create_run, dispatch = _rerun(
        harness,
        role=role,
        pipeline=_pipeline(_TEAM_B, "team"),
        source_run=_source_run(_TEAM_B),
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _NOT_MEMBER_DETAIL
    assert harness.membership_reads == [_TEAM_B]
    create_run.assert_not_awaited()
    dispatch.assert_not_awaited()


def test_rerun_team_check_follows_the_pipeline_current_owner(harness: _Harness) -> None:
    """A source run stamped with the caller's team does not outrank the pipeline's owner."""
    harness.member_of.add(_TEAM_A)

    response, create_run, dispatch = _rerun(
        harness,
        role="runner",
        pipeline=_pipeline(_TEAM_B, "team"),
        source_run=_source_run(_TEAM_A),
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _NOT_MEMBER_DETAIL
    assert harness.membership_reads == [_TEAM_B]
    create_run.assert_not_awaited()
    dispatch.assert_not_awaited()


def test_rerun_by_team_scoped_key_follows_the_pipeline_current_owner(harness: _Harness) -> None:
    """A team-bound credential is held to the team-private pipeline's current owner."""
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="team-a-key",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="runner",
        via_api_key=True,
        team_id=_TEAM_A,
    )
    harness.member_of.add(_TEAM_B)

    response, create_run, dispatch = _rerun(
        harness,
        role="runner",
        pipeline=_pipeline(_TEAM_B, "team"),
        source_run=_source_run(_TEAM_A),
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == f"This API key is scoped to team {_TEAM_A} and cannot access resources owned by team {_TEAM_B}"
    create_run.assert_not_awaited()
    dispatch.assert_not_awaited()


def test_rerun_by_team_scoped_key_on_org_visible_pipeline_of_another_team_is_refused(harness: _Harness) -> None:
    """A team-bound credential cannot re-run another team's ORG-VISIBLE pipeline.

    The source run is stamped with the credential's own team, so the run-level
    boundary permits the read; the pipeline it belongs to has since been handed
    to another team and is now org-visible. ``POST /runs`` bounds a team-scoped
    credential to the resolved pipeline owner regardless of visibility, and a
    rerun creates a new run on that same pipeline, so it must apply the same
    boundary.
    """
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="team-a-key",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="runner",
        via_api_key=True,
        team_id=_TEAM_A,
    )

    response, create_run, dispatch = _rerun(
        harness,
        role="runner",
        pipeline=_pipeline(_TEAM_B, "org"),
        source_run=_source_run(_TEAM_A),
    )

    assert response.status_code == 403, response.text
    assert response.json()["code"] == TEAM_BOUNDARY_VIOLATION_CODE
    create_run.assert_not_awaited()
    dispatch.assert_not_awaited()


@pytest.mark.parametrize(
    ("role", "owner", "visibility", "member"),
    [
        ("runner", _TEAM_B, "team", True),
        ("admin", _TEAM_B, "team", False),
        ("runner", _TEAM_B, "org", False),
        ("runner", None, "org", False),
    ],
    ids=["team-member", "org-admin", "org-visible", "org-level"],
)
def test_rerun_stays_allowed(
    harness: _Harness,
    role: str,
    owner: uuid.UUID | None,
    visibility: str,
    member: bool,
) -> None:
    if member and owner is not None:
        harness.member_of.add(owner)

    response, create_run, dispatch = _rerun(
        harness,
        role=role,
        pipeline=_pipeline(owner, visibility),
        source_run=_source_run(owner),
    )

    assert response.status_code == 202, response.text
    create_run.assert_awaited_once()
    dispatch.assert_awaited_once()
