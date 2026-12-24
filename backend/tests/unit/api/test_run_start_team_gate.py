"""FAR-2910: starting or resuming a run applies the pipeline's team check.

Every REST route through which a signed-in person starts, re-fires or resumes a
run answers to the same team gate as ``POST /api/v1/runs``: a team-private
pipeline may be run by members of the owning team and by org admins.

The real FastAPI dependency chain runs, from a signed JWT in the
``Authorization`` header. Stubbed per route: the identity re-read (a database
read), the database session, the resource reads that precede the team check, and
the run creation / resume / dispatch calls. The session double does not emulate
Postgres row-level security, so these tests pin the application-layer decision
on its own.
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_system_db_session
from farna.api.main import app
from farna.api.team_scope import enforce_run_start_team_gate
from farna.auth.jwt import TenantPrincipal, create_access_token
from farna.settings import Settings, get_settings
from tests.unit.api.conftest import make_system_session_mock
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000009")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_GROUP_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
_BATCH_ID = uuid.UUID("00000000-0000-0000-0000-000000000012")
_RECORD_ID = uuid.UUID("00000000-0000-0000-0000-000000000013")
_TRIGGER_ID = uuid.UUID("00000000-0000-0000-0000-000000000014")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_NOT_MEMBER_DETAIL = "Not a member of the team that owns this resource"
_SECRET = "a" * 32


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_SECRET,
        fernet_key=_SECRET,
        admin_password="testpass",
    )


class _Pipeline:
    """The team-gate inputs of the pipeline the route would run."""

    def __init__(self) -> None:
        self.owner_team_id: uuid.UUID | None = _TEAM_B
        self.visibility = "team"
        self.present = True


class _Harness(NamedTuple):
    client: TestClient
    pipeline: _Pipeline
    member_of: set[uuid.UUID]
    membership_reads: list[uuid.UUID]


def _table_of(stmt: Any) -> str:
    froms = getattr(stmt, "get_final_froms", None)
    if froms is None:
        return ""
    tables = froms()
    return getattr(tables[0], "name", "") if tables else ""


def _session(pipeline: _Pipeline, member_of: set[uuid.UUID], membership_reads: list[uuid.UUID]) -> AsyncMock:
    """The house session double, answering the team gate and the replay intake reads."""
    session = configure_mock_session(AsyncMock())
    fallback = session.execute.side_effect

    trigger = MagicMock()
    trigger.id = _TRIGGER_ID
    trigger.pipeline_id = _PIPELINE_ID
    trigger.config_json = None

    def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        table = _table_of(stmt)
        result = MagicMock()
        if table == "team_memberships":
            team_id = next(v for k, v in stmt.compile().params.items() if k.startswith("team_id"))
            membership_reads.append(team_id)
            result.first.return_value = (uuid.uuid4(),) if team_id in member_of else None
            return result
        if table == "pipelines":
            result.first.return_value = (pipeline.owner_team_id, pipeline.visibility) if pipeline.present else None
            result.scalar_one_or_none.return_value = None
            return result
        if table == "triggers":
            result.scalar_one_or_none.return_value = trigger
            return result
        return fallback(stmt, *args, **kwargs)

    session.execute.side_effect = _execute
    return session


@pytest.fixture(autouse=True)
def _stub_audit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)

    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncMock, None]:
        yield session

    monkeypatch.setattr("farna.core.audit_coverage._shared_session_factory", lambda: _factory)
    monkeypatch.setattr("farna.core.audit_logger.append_audit_event_isolated", AsyncMock())


@pytest.fixture
def harness() -> Generator[_Harness, None, None]:
    pipeline = _Pipeline()
    member_of: set[uuid.UUID] = set()
    membership_reads: list[uuid.UUID] = []
    session = _session(pipeline, member_of, membership_reads)
    system_session = make_system_session_mock(trigger_config={})

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    async def override_system_session() -> AsyncGenerator[AsyncMock, None]:
        yield system_session

    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_system_db_session] = override_system_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_plan_context] = lambda: plan
    yield _Harness(TestClient(app), pipeline, member_of, membership_reads)
    app.dependency_overrides.clear()


def _headers(role: str) -> dict[str, str]:
    token = create_access_token(
        subject="testuser",
        secret_key=_SECRET,
        organisation_id=str(_ORG_ID),
        account_id=str(_USER_ID),
        org_role=role,
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


def _run() -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.pipeline_id = _PIPELINE_ID
    run.status = "running"
    run.owner_team_id = _TEAM_B
    return run


def _group() -> MagicMock:
    group = MagicMock()
    group.id = _GROUP_ID
    group.organisation_id = _ORG_ID
    group.pipeline_id = _PIPELINE_ID
    group.variants = [{"name": "control", "snapshot_id": str(uuid.uuid4()), "weight": 1.0}]
    return group


def _record() -> MagicMock:
    record = MagicMock()
    record.id = _RECORD_ID
    record.run_id = _RUN_ID
    record.review_id = "review-1"
    record.rejection_reason = "wrong"
    record.account_id = _USER_ID
    record.feedback_status = "pending"
    record.feedback_handler_type = "ai_correction"
    record.check_gap = False
    record.correction_run_id = None
    return record


def _batch_detail() -> dict[str, Any]:
    return {
        "batch_id": str(_BATCH_ID),
        "name": "control comparison",
        "pipeline_id": str(_PIPELINE_ID),
        "pipeline_name": None,
        "status": "pending",
        "created_at": "",
        "updated_at": "",
        "runs": [],
    }


class _Surface(NamedTuple):
    """One run-starting route: how to call it and which calls start the run."""

    method_path: str
    body: dict[str, Any] | None
    success_status: int
    #: ``target -> return value``; patched for every call to the route.
    reads: dict[str, Any]
    #: ``target -> return value``; the calls that create, resume or dispatch a run.
    starts: dict[str, Any]


def _variant_result() -> dict[str, Any]:
    return {"run_id": _RUN_ID, "variant": {"name": "control"}, "merged_payload": {}}


def _surfaces() -> dict[str, _Surface]:
    variants = "farna.api.routes.variants"
    batches = "farna.api.routes.variant_batches"
    runs = "farna.api.routes.runs"
    feedback = "farna.api.routes.feedback"
    manager = "farna.core.feedback_manager.FeedbackManager"
    webhooks = "farna.api.routes.webhooks"
    variant_reads: dict[str, Any] = {
        f"{variants}.get_variant_group": _group(),
        f"{variants}.validate_batch_ownership": True,
        f"{variants}.check_pipeline_run_quota": True,
        f"{variants}.has_pipeline_default_checks": True,
    }
    replayed = MagicMock()
    replayed.id = _RUN_ID
    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    return {
        "variant-run": _Surface(
            f"/api/v1/variant-groups/{_GROUP_ID}/run",
            {"input_payload": {}},
            200,
            variant_reads,
            {f"{variants}.run_variant_weighted": _variant_result()},
        ),
        "variant-batch-run": _Surface(
            f"/api/v1/variant-groups/{_GROUP_ID}/batch-run",
            {"input_payload": {}},
            200,
            variant_reads,
            {f"{variants}.run_variant_batch": [{**_variant_result(), "batch_id": _BATCH_ID}]},
        ),
        "variant-batch-re-fire": _Surface(
            f"/api/v1/variant-batches/{_BATCH_ID}/re-fire",
            None,
            200,
            {
                f"{batches}.get_batch_state": SimpleNamespace(variant_group_id=_GROUP_ID, input_payload={}),
                f"{batches}.get_variant_group": _group(),
                f"{batches}._load_batch_detail": _batch_detail(),
            },
            {f"{batches}.run_variant_batch": [{"frozen_snapshot": {"batch_id": str(_BATCH_ID)}}]},
        ),
        "feedback-ai-correction": _Surface(
            f"/api/v1/runs/{_RUN_ID}/feedback",
            {
                "review_id": "review-1",
                "rejection_reason": "wrong",
                "rejected_output": {"a": 1},
                "producing_node_id": str(uuid.uuid4()),
                "feedback_handler_type": "ai_correction",
            },
            201,
            {f"{feedback}.load_run_in_scope": _run(), f"{feedback}.append_audit_event_isolated": None},
            {f"{manager}.create_feedback_record": _record()},
        ),
        "feedback-correction-run": _Surface(
            f"/api/v1/feedback/inbox/{_RECORD_ID}/review",
            {"action": "create_correction_run"},
            200,
            {
                f"{manager}.get_feedback_record": _record(),
                f"{feedback}.get_run": _run(),
                f"{feedback}.append_audit_event_isolated": None,
            },
            {f"{manager}.spawn_correction_run": uuid.uuid4()},
        ),
        "webhook-replay": _Surface(
            f"/api/v1/triggers/{_TRIGGER_ID}/webhook/replay/{uuid.uuid4()}",
            None,
            202,
            {
                f"{webhooks}.ensure_triggers_resumable": None,
                f"{webhooks}.dispatch_run": ("enqueued", "job"),
                "farna.db.crud.pipeline_snapshot.create_snapshot_from_live_graph": snapshot,
                "farna.api.dependencies._account_is_break_glass": False,
            },
            {f"{webhooks}._trigger_engine.replay_event": (replayed, None, {})},
        ),
        "node-recover": _Surface(
            f"/api/v1/runs/{_RUN_ID}/nodes/manual-node-1/recover",
            {"input_data": {"a": 1}},
            200,
            {f"{runs}._load_run_in_scope": _run(), f"{runs}._resolve_recovery_stamp": None},
            {f"{runs}.recover_node": _run(), f"{runs}.dispatch_run": ("enqueued", "job")},
        ),
        "guardrail-override": _Surface(
            f"/api/v1/runs/{_RUN_ID}/guardrail-override",
            {"input_data": {"a": 1}},
            200,
            {
                f"{runs}._load_run_in_scope": _run(),
                f"{runs}._guardrail_override_rate_limiter.consume": True,
                f"{runs}.guardrail_override_job_type": "resume_run",
            },
            {f"{runs}.guardrail_override": _run(), f"{runs}.dispatch_run": ("enqueued", "job")},
        ),
    }


_SURFACE_IDS = list(_surfaces())


def _target_exists(target: str) -> bool:
    from pkgutil import resolve_name

    try:
        resolve_name(target)
    except (AttributeError, ImportError):
        return False
    return True


def _call(harness: _Harness, name: str, role: str) -> tuple[Any, dict[str, AsyncMock]]:
    surface = _surfaces()[name]
    starts: dict[str, AsyncMock] = {}
    patchers = [patch("farna.auth.dependencies._verify_identity", new=AsyncMock(return_value=role))]
    for target, value in surface.reads.items():
        if _target_exists(target):
            patchers.append(patch(target, new=AsyncMock(return_value=value)))
    for target, value in surface.starts.items():
        starts[target] = AsyncMock(return_value=value)
        patchers.append(patch(target, new=starts[target]))
    if name == "guardrail-override":
        # A synchronous predicate; the AsyncMock default above would hand back a coroutine.
        patchers.append(patch("farna.api.routes.runs.guardrail_override_job_type", new=MagicMock(return_value="resume_run")))
    for patcher in patchers:
        patcher.start()
    try:
        response = harness.client.post(surface.method_path, json=surface.body, headers=_headers(role))
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
    return response, starts


@pytest.mark.parametrize("surface", _SURFACE_IDS)
def test_non_member_cannot_start_a_run_on_a_team_private_pipeline(harness: _Harness, surface: str) -> None:
    response, starts = _call(harness, surface, "operator")

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _NOT_MEMBER_DETAIL
    assert harness.membership_reads == [_TEAM_B]
    for target, mock in starts.items():
        assert mock.await_count == 0, target


@pytest.mark.parametrize("surface", _SURFACE_IDS)
@pytest.mark.parametrize(
    ("role", "owner", "visibility", "member"),
    [
        ("operator", _TEAM_B, "team", True),
        ("admin", _TEAM_B, "team", False),
        ("operator", _TEAM_B, "org", False),
        ("operator", None, "org", False),
    ],
    ids=["team-member", "org-admin", "org-visible", "org-level"],
)
def test_run_start_stays_allowed(
    harness: _Harness,
    surface: str,
    role: str,
    owner: uuid.UUID | None,
    visibility: str,
    member: bool,
) -> None:
    harness.pipeline.owner_team_id = owner
    harness.pipeline.visibility = visibility
    if member and owner is not None:
        harness.member_of.add(owner)

    response, starts = _call(harness, surface, role)

    assert response.status_code == _surfaces()[surface].success_status, response.text
    for target, mock in starts.items():
        assert mock.await_count == 1, target


@pytest.mark.parametrize("surface", _SURFACE_IDS)
def test_pipeline_hidden_from_the_caller_reads_as_not_found(harness: _Harness, surface: str) -> None:
    """A pipeline row the caller's session cannot read answers the gate's 404."""
    harness.pipeline.present = False

    response, starts = _call(harness, surface, "operator")

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Resource not found"
    for target, mock in starts.items():
        assert mock.await_count == 0, target


def test_human_feedback_that_starts_no_run_is_not_team_gated(harness: _Harness) -> None:
    surface = _surfaces()["feedback-ai-correction"]
    record = _record()
    record.feedback_handler_type = "human"
    with (
        patch("farna.auth.dependencies._verify_identity", new=AsyncMock(return_value="operator")),
        patch("farna.api.routes.feedback.load_run_in_scope", new=AsyncMock(return_value=_run())),
        patch("farna.api.routes.feedback.append_audit_event_isolated", new=AsyncMock()),
        patch("farna.core.feedback_manager.FeedbackManager.create_feedback_record", new=AsyncMock(return_value=record)),
    ):
        response = harness.client.post(
            surface.method_path,
            json={**(surface.body or {}), "feedback_handler_type": "human"},
            headers=_headers("operator"),
        )

    assert response.status_code == 201, response.text
    assert not harness.membership_reads


@pytest.mark.parametrize("action", ["mark_reviewed", "dismiss"])
def test_review_actions_that_start_no_run_are_not_team_gated(harness: _Harness, action: str) -> None:
    with (
        patch("farna.auth.dependencies._verify_identity", new=AsyncMock(return_value="operator")),
        patch("farna.api.routes.feedback.append_audit_event_isolated", new=AsyncMock()),
        patch("farna.core.feedback_manager.FeedbackManager.get_feedback_record", new=AsyncMock(return_value=_record())),
        patch("farna.core.feedback_manager.FeedbackManager.update_status", new=AsyncMock(return_value=_record())),
    ):
        response = harness.client.post(
            f"/api/v1/feedback/inbox/{_RECORD_ID}/review",
            json={"action": action},
            headers=_headers("operator"),
        )

    assert response.status_code == 200, response.text
    assert not harness.membership_reads


@pytest.mark.parametrize("visibility", ["team", "org"])
async def test_team_bound_credential_is_held_to_its_own_team(visibility: str) -> None:
    """The shared helper keeps the credential boundary that ``POST /runs`` applies."""
    pipeline = _Pipeline()
    pipeline.visibility = visibility
    session = _session(pipeline, {_TEAM_B}, [])
    principal = TenantPrincipal(
        username="team-a-credential",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
        team_id=_TEAM_A,
    )

    with pytest.raises(HTTPException) as refused:
        await enforce_run_start_team_gate(session, principal, _PIPELINE_ID)

    assert refused.value.status_code == 403
    if visibility == "org":
        assert refused.value.detail["error"] == "team_boundary_violation"
    else:
        assert refused.value.detail == f"This API key is scoped to team {_TEAM_A} and cannot access resources owned by team {_TEAM_B}"


async def test_run_start_gate_resolves_a_soft_deleted_pipeline() -> None:
    """The ``create_run`` state gate, not this check, refuses a deleted pipeline."""
    pipeline = _Pipeline()
    session = _session(pipeline, {_TEAM_B}, [])
    principal = TenantPrincipal(username="member", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="operator")

    await enforce_run_start_team_gate(session, principal, _PIPELINE_ID)

    pipeline_read = session.execute.await_args_list[0].args[0]
    assert pipeline_read.get_execution_options()["include_deleted"] is True
