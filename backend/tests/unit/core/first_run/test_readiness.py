"""Unit tests for the first-run readiness read model.

The detection is exercised against a real in-memory SQLite schema (only the
tables it queries), so the two defects in the retired ``_check_auto_completion``
are pinned behaviourally: a FAILED first run must not count, and a pipeline the
caller cannot see (archived / soft-deleted / other org) must not count.

``read_onboarding_dismissed`` and ``list_runner_probe_cache`` are seam-patched:
``onboarding_progress`` declares a Postgres ``ARRAY`` column SQLite cannot
render, and the probe cache's ``DateTime(timezone=True)`` round-trips naive on
SQLite, so the runner mapping is covered by the pure resolver tests below with
aware datetimes instead.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.first_run import readiness as first_run
from farna.core.first_run.readiness import (
    FIRST_RUN_STEP,
    MODEL_BACKEND_STEP,
    PIPELINE_STEP,
    build_first_run_readiness,
    caller_can,
    resolve_runner_readiness,
)
from farna.db.bundled_runner_template import BUNDLED_RUNNER_IMAGE_REF
from farna.db.models.base import Base
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.runner_probe_cache import RunnerProbeCache

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
_NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
_REAL_KUBERNETES_IMAGE_REF = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "1" * 64

_TABLES = [
    ModelBackend.__table__,
    Pipeline.__table__,
    Run.__table__,
    EnvironmentProfile.__table__,
    RunnerProbeCache.__table__,
]

_ENGINE_ENV = (
    "FARNA_CONTROL_E2B_API_KEY",
    "FARNA_CONTROL_DOCKER_HOST",
    "DOCKER_HOST",
    "FARNA_CONTROL_KUBERNETES_ENABLED",
)


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENGINE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def db_session(tmp_path) -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'first_run.db'}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def no_side_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _not_dismissed(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
        return False

    async def _no_probe_rows(session: AsyncSession, *, org_id: uuid.UUID) -> list[RunnerProbeCache]:
        return []

    monkeypatch.setattr(first_run, "read_onboarding_dismissed", _not_dismissed)
    monkeypatch.setattr(first_run, "list_runner_probe_cache", _no_probe_rows)


async def _seed(session: AsyncSession, *rows: object) -> None:
    session.add_all(list(rows))
    await session.commit()


def _model_backend(*, status: str = "active", org_id: uuid.UUID = _ORG_ID) -> ModelBackend:
    return ModelBackend(
        organisation_id=org_id,
        account_id=_ACCOUNT_ID,
        name=f"backend-{uuid.uuid4().hex[:8]}",
        display_name="Backend",
        provider="openai",
        model_id="gpt-4o",
        credentials_ciphertext=b"ciphertext",
        status=status,
    )


def _pipeline(*, org_id: uuid.UUID = _ORG_ID, name: str | None = None) -> Pipeline:
    return Pipeline(
        id=_PIPELINE_ID if org_id == _ORG_ID else uuid.uuid4(),
        organisation_id=org_id,
        account_id=_ACCOUNT_ID,
        name=name or f"pipeline-{uuid.uuid4().hex[:8]}",
        description="pipeline",
        workspace_id=uuid.uuid4(),
    )


def _run(*, status: str, run_number: int = 1, org_id: uuid.UUID = _ORG_ID, pipeline_id: uuid.UUID = _PIPELINE_ID) -> Run:
    return Run(
        organisation_id=org_id,
        pipeline_id=pipeline_id,
        snapshot_id=_SNAPSHOT_ID,
        trigger_type="manual",
        run_number=run_number,
        status=status,
        input_hash="0" * 64,
        langgraph_thread_id=f"thread-{uuid.uuid4().hex}",
    )


def _runner_profile(name: str = "Bundled Runner (Docker)", *, org_id: uuid.UUID = _ORG_ID) -> EnvironmentProfile:
    return EnvironmentProfile(
        organisation_id=org_id,
        account_id=_ACCOUNT_ID,
        name=name,
        provider_type="runner_docker",
        visibility="org",
    )


def _kubernetes_runner_profile(*, org_id: uuid.UUID = _ORG_ID, image_ref: str | None = _REAL_KUBERNETES_IMAGE_REF) -> EnvironmentProfile:
    return EnvironmentProfile(
        organisation_id=org_id,
        account_id=_ACCOUNT_ID,
        name="Kubernetes Runner",
        provider_type="kubernetes",
        image_ref=image_ref,
        visibility="org",
    )


def _probe(*, engine_reachable: bool = True, images_present: bool | None = True, age_seconds: int = 0, machine_id: str = "machine-a") -> RunnerProbeCache:
    return RunnerProbeCache(
        organisation_id=_ORG_ID,
        machine_id=machine_id,
        engine_reachable=engine_reachable,
        images_present=images_present,
        probed_at=_NOW - timedelta(seconds=age_seconds),
    )


@pytest.mark.parametrize(
    ("org_role", "permission", "expected"),
    [
        ("admin", "pipeline.create", True),
        ("operator", "pipeline.create", True),
        ("runner", "pipeline.create", False),
        ("viewer", "pipeline.create", False),
        ("runner", "run.trigger", True),
        ("viewer", "run.trigger", False),
        ("admin", "model_backend.create", True),
        ("runner", "model_backend.create", False),
        (None, "pipeline.create", False),
        ("not-a-role", "pipeline.create", False),
    ],
    ids=[
        "admin-pipeline-create",
        "operator-pipeline-create",
        "runner-pipeline-create",
        "viewer-pipeline-create",
        "runner-run-trigger",
        "viewer-run-trigger",
        "admin-model-backend-create",
        "runner-model-backend-create",
        "missing-role",
        "unknown-role",
    ],
)
def test_caller_can_uses_the_permission_registry(org_role: str | None, permission: str, expected: bool) -> None:
    assert caller_can(org_role, None, permission) is expected


def test_caller_can_honours_a_grant_restricted_key() -> None:
    assert caller_can("admin", frozenset({"run.trigger"}), "pipeline.create") is False
    assert caller_can("admin", frozenset({"pipeline.create"}), "pipeline.create") is True
    assert caller_can("admin", frozenset(), "pipeline.create") is False


def test_runner_without_a_docker_endpoint_is_not_ready() -> None:
    readiness = resolve_runner_readiness(engine_configured=False, runner_profiles=[], probe_rows=[], now=_NOW)
    assert readiness.state == "not_ready"
    assert readiness.reason is not None
    assert "No execution engine is configured" in readiness.reason
    assert readiness.fix is not None
    assert "FARNA_CONTROL_KUBERNETES_ENABLED" in readiness.fix


def test_runner_without_a_profile_is_not_ready() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[], probe_rows=[_probe()], now=_NOW)
    assert readiness.state == "not_ready"
    assert readiness.reason is not None
    assert "runner profile" in readiness.reason


def test_runner_with_no_probe_row_is_unknown_not_ready() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[], now=_NOW)
    assert readiness.state == "unknown"
    assert readiness.fix is not None


def test_runner_with_a_stale_probe_is_unknown() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[_probe(age_seconds=600)], now=_NOW)
    assert readiness.state == "unknown"
    assert readiness.reason is not None
    assert readiness.fix is not None


def test_runner_with_a_healthy_fresh_probe_is_ready_and_names_the_runner() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[_probe()], now=_NOW)
    assert readiness.state == "ready"
    assert readiness.runner == "Bundled Runner (Docker)"
    assert readiness.reason is None


def test_runner_names_every_profile_sorted() -> None:
    profiles = [_runner_profile("Zeta Runner"), _runner_profile("Alpha Runner")]
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=profiles, probe_rows=[_probe()], now=_NOW)
    assert readiness.runner == "Alpha Runner, Zeta Runner"


def test_runner_names_a_seeded_kubernetes_profile() -> None:
    readiness = resolve_runner_readiness(
        engine_configured=True,
        runner_profiles=[_kubernetes_runner_profile()],
        probe_rows=[_probe()],
        now=_NOW,
        configured_providers=("kubernetes",),
    )
    assert readiness.state == "ready"
    assert readiness.runner == "Kubernetes Runner"
    assert readiness.reason is None


def test_runner_with_kubernetes_profile_placeholder_image_ref_is_not_ready() -> None:
    readiness = resolve_runner_readiness(
        engine_configured=False,
        runner_profiles=[_kubernetes_runner_profile(image_ref=BUNDLED_RUNNER_IMAGE_REF)],
        probe_rows=[],
        now=_NOW,
        configured_providers=("kubernetes",),
    )
    assert readiness.state == "not_ready"
    assert readiness.reason == ("The Kubernetes Runner profile still carries the release placeholder image_ref, so it cannot provision a workspace pod.")
    assert readiness.fix == ("Set the Kubernetes Runner profile's image_ref to a real runner container image on the Runners page, then re-check.")


def test_runner_with_kubernetes_profile_missing_image_ref_is_not_ready() -> None:
    readiness = resolve_runner_readiness(
        engine_configured=False,
        runner_profiles=[_kubernetes_runner_profile(image_ref=None)],
        probe_rows=[],
        now=_NOW,
        configured_providers=("kubernetes",),
    )
    assert readiness.state == "not_ready"
    assert readiness.reason == "The Kubernetes Runner profile declares no image_ref, so it cannot provision a workspace pod."
    assert readiness.fix is not None


def test_runner_uses_a_ready_docker_engine_when_kubernetes_has_no_profile() -> None:
    # Kubernetes is configured without its seeded Kubernetes Runner profile,
    # but the Docker engine is configured and its healthy profile is
    # dispatch-ready: readiness must be ready naming the Docker profile, not
    # short-circuit to "No Kubernetes Runner profile".
    readiness = resolve_runner_readiness(
        engine_configured=True,
        runner_profiles=[_runner_profile()],
        probe_rows=[_probe()],
        now=_NOW,
        configured_providers=("kubernetes",),
    )
    assert readiness.state == "ready"
    assert readiness.runner == "Bundled Runner (Docker)"
    assert readiness.reason is None


def test_runner_with_kubernetes_configured_without_a_kubernetes_profile_and_no_other_engine_is_not_ready() -> None:
    readiness = resolve_runner_readiness(
        engine_configured=False,
        runner_profiles=[],
        probe_rows=[],
        now=_NOW,
        configured_providers=("kubernetes",),
    )
    assert readiness.state == "not_ready"
    assert readiness.reason == "No Kubernetes Runner profile exists in this organisation."
    assert readiness.fix == "Seed or create the Kubernetes Runner environment profile on the Runners page, then re-check."


def test_runner_names_only_the_docker_profile_ignoring_a_leftover_kubernetes_profile() -> None:
    # A leftover (or operator-created) kubernetes profile in the org must not
    # read as Docker-ready when the Kubernetes provider is unregistered: its
    # row is unavailable and dispatch fails closed.
    readiness = resolve_runner_readiness(
        engine_configured=True,
        runner_profiles=[_runner_profile(), _kubernetes_runner_profile()],
        probe_rows=[_probe()],
        now=_NOW,
        configured_providers=("runner_docker",),
    )
    assert readiness.state == "ready"
    assert readiness.runner == "Bundled Runner (Docker)"
    assert readiness.reason is None


def test_runner_names_both_profiles_when_both_configured_engines_are_ready() -> None:
    readiness = resolve_runner_readiness(
        engine_configured=True,
        runner_profiles=[_runner_profile(), _kubernetes_runner_profile()],
        probe_rows=[_probe()],
        now=_NOW,
        configured_providers=("runner_docker", "kubernetes"),
    )
    assert readiness.state == "ready"
    assert readiness.runner == "Bundled Runner (Docker), Kubernetes Runner"
    assert readiness.reason is None


def test_runner_with_a_missing_image_is_not_ready() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[_probe(images_present=False)], now=_NOW)
    assert readiness.state == "not_ready"
    assert readiness.reason is not None
    assert "image" in readiness.reason


def test_runner_with_an_unreachable_engine_is_not_ready() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[_probe(engine_reachable=False, images_present=None)], now=_NOW)
    assert readiness.state == "not_ready"
    assert readiness.reason is not None
    assert "unreachable" in readiness.reason


def test_runner_readiness_is_never_required_for_the_first_run() -> None:
    readiness = resolve_runner_readiness(engine_configured=True, runner_profiles=[_runner_profile()], probe_rows=[_probe()], now=_NOW)
    assert readiness.required_for_first_run is False


async def test_read_onboarding_dismissed_reads_the_account_row() -> None:
    session = AsyncMock()
    result = MagicMock()
    result.first.return_value = (uuid.uuid4(),)
    session.execute = AsyncMock(return_value=result)

    assert await first_run.read_onboarding_dismissed(session, _ORG_ID, _ACCOUNT_ID) is True
    statement = str(session.execute.await_args.args[0])
    assert "onboarding_dismissal" in statement
    assert "account_id" in statement


async def test_read_onboarding_dismissed_defaults_to_false_without_a_row() -> None:
    session = AsyncMock()
    result = MagicMock()
    result.first.return_value = None
    session.execute = AsyncMock(return_value=result)

    assert await first_run.read_onboarding_dismissed(session, _ORG_ID, _ACCOUNT_ID) is False


async def test_pristine_install_offers_the_actionable_steps(db_session: AsyncSession, no_side_facts: None) -> None:
    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.model_backend_configured is False
    assert result.pipeline_exists is False
    assert result.successful_terminal_run_exists is False
    assert result.runner_readiness.state == "not_ready"
    assert result.actionable_steps == [MODEL_BACKEND_STEP, PIPELINE_STEP]
    assert result.should_show is True


async def test_a_failed_first_run_is_not_a_successful_run(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend(), _pipeline(), _run(status="failed"))

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.pipeline_exists is True
    assert result.successful_terminal_run_exists is False
    assert result.actionable_steps == [FIRST_RUN_STEP]


async def test_a_completed_run_is_a_successful_run(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend(), _pipeline(), _run(status="complete"))

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.successful_terminal_run_exists is True
    assert not result.actionable_steps


@pytest.mark.parametrize(
    "status",
    ["failed", "cancelled", "check_failed", "stalled", "budget_exceeded", "router_no_match", "cost_ceiling_exceeded", "compensation_failed", "rejected"],
    ids=["failed", "cancelled", "check-failed", "stalled", "budget-exceeded", "router-no-match", "cost-ceiling-exceeded", "compensation-failed", "rejected"],
)
async def test_non_successful_terminal_statuses_do_not_count(db_session: AsyncSession, no_side_facts: None, status: str) -> None:
    await _seed(db_session, _pipeline(), _run(status=status))

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.successful_terminal_run_exists is False


async def test_an_inactive_model_backend_does_not_count(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend(status="inactive"))

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.model_backend_configured is False


async def test_an_active_model_backend_counts(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.model_backend_configured is True
    assert MODEL_BACKEND_STEP not in result.actionable_steps


async def test_an_archived_pipeline_does_not_count(db_session: AsyncSession, no_side_facts: None) -> None:
    pipeline = _pipeline()
    pipeline.archived_at = _NOW
    await _seed(db_session, pipeline)

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.pipeline_exists is False


async def test_a_soft_deleted_pipeline_does_not_count(db_session: AsyncSession, no_side_facts: None) -> None:
    pipeline = _pipeline()
    pipeline.deleted_at = _NOW
    await _seed(db_session, pipeline)

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.pipeline_exists is False


async def test_another_orgs_facts_do_not_count(db_session: AsyncSession, no_side_facts: None) -> None:
    other_pipeline_id = uuid.uuid4()
    await _seed(
        db_session,
        _model_backend(org_id=_OTHER_ORG_ID),
        _pipeline(org_id=_OTHER_ORG_ID),
        _run(status="complete", org_id=_OTHER_ORG_ID, pipeline_id=other_pipeline_id),
    )

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.model_backend_configured is False
    assert result.pipeline_exists is False
    assert result.successful_terminal_run_exists is False


@pytest.mark.parametrize("org_role", ["viewer", "runner"])
async def test_a_caller_who_cannot_complete_any_step_is_not_shown_the_wizard(db_session: AsyncSession, no_side_facts: None, org_role: str) -> None:
    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role=org_role, key_grants=None, engine_configured=False)

    assert not result.actionable_steps
    assert result.should_show is False


async def test_a_runner_can_be_offered_the_first_run_once_a_model_backend_and_pipeline_exist(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend(), _pipeline())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="runner", key_grants=None, engine_configured=False)

    assert result.actionable_steps == [FIRST_RUN_STEP]
    assert result.should_show is True


async def test_a_runner_is_not_offered_the_first_run_without_a_model_backend(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _pipeline())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="runner", key_grants=None, engine_configured=False)

    assert not result.actionable_steps
    assert result.should_show is False


async def test_a_grant_narrowed_key_only_gets_the_granted_step(db_session: AsyncSession, no_side_facts: None) -> None:
    await _seed(db_session, _model_backend(), _pipeline())

    result = await build_first_run_readiness(
        db_session,
        org_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        key_grants=frozenset({"run.trigger"}),
        engine_configured=False,
    )

    assert result.actionable_steps == [FIRST_RUN_STEP]


async def test_a_dismissed_wizard_is_not_shown_even_when_actionable(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _dismissed(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
        return True

    async def _no_probe_rows(session: AsyncSession, *, org_id: uuid.UUID) -> list[RunnerProbeCache]:
        return []

    monkeypatch.setattr(first_run, "read_onboarding_dismissed", _dismissed)
    monkeypatch.setattr(first_run, "list_runner_probe_cache", _no_probe_rows)

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False)

    assert result.dismissed is True
    assert result.actionable_steps == [MODEL_BACKEND_STEP, PIPELINE_STEP]
    assert result.should_show is False


async def test_the_builder_reports_a_ready_runner_from_a_fresh_probe(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")

    async def _not_dismissed(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
        return False

    async def _fresh_probe(session: AsyncSession, *, org_id: uuid.UUID) -> list[RunnerProbeCache]:
        return [_probe()]

    monkeypatch.setattr(first_run, "read_onboarding_dismissed", _not_dismissed)
    monkeypatch.setattr(first_run, "list_runner_probe_cache", _fresh_probe)
    await _seed(db_session, _runner_profile())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=True, now=_NOW)

    assert result.runner_readiness.state == "ready"
    assert result.runner_readiness.runner == "Bundled Runner (Docker)"


async def test_the_builder_reads_the_seeded_kubernetes_runner_profile(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    await _seed(db_session, _kubernetes_runner_profile())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False, now=_NOW)

    assert result.runner_readiness.state == "ready"
    assert result.runner_readiness.runner == "Kubernetes Runner"
    assert result.runner_readiness.reason is None
    assert result.runner_readiness.fix is None


async def test_a_kubernetes_enabled_install_reads_as_engine_configured(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # no_side_facts yields NO Docker probe rows: a Kubernetes-only install is
    # ready from provider registration + its seeded profile, never from the
    # Docker probe cache.
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    await _seed(db_session, _kubernetes_runner_profile())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False, now=_NOW)

    assert result.runner_readiness.state == "ready"
    assert result.runner_readiness.runner == "Kubernetes Runner"
    assert result.runner_readiness.reason is None


async def test_a_kubernetes_enabled_install_without_a_kubernetes_profile_is_not_ready(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    await _seed(db_session, _runner_profile())

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False, now=_NOW)

    assert result.runner_readiness.state == "not_ready"
    assert result.runner_readiness.reason == "No Kubernetes Runner profile exists in this organisation."
    assert result.runner_readiness.fix == "Seed or create the Kubernetes Runner environment profile on the Runners page, then re-check."


async def test_a_kubernetes_enabled_install_with_a_placeholder_image_is_not_ready(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    await _seed(db_session, _kubernetes_runner_profile(image_ref=BUNDLED_RUNNER_IMAGE_REF))

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False, now=_NOW)

    assert result.runner_readiness.state == "not_ready"
    assert result.runner_readiness.reason is not None
    assert "placeholder" in result.runner_readiness.reason
    assert result.runner_readiness.fix is not None


async def test_an_e2b_configured_install_is_ready_with_the_e2b_runner(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "e2b-test-key")

    result = await build_first_run_readiness(db_session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, org_role="admin", key_grants=None, engine_configured=False, now=_NOW)

    assert result.runner_readiness.state == "ready"
    assert result.runner_readiness.runner == "E2B"
    assert result.runner_readiness.reason is None
    assert result.runner_readiness.fix is None


async def test_an_e2b_provider_module_import_failure_is_not_ready(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness follows the shared registration gate, including importability."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "e2b-test-key")
    real_import = __import__

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "farna.core.runtime_provider.e2b":
            raise ImportError("e2b provider dependency missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    result = await build_first_run_readiness(
        db_session,
        org_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        key_grants=None,
        engine_configured=False,
        now=_NOW,
    )

    assert result.runner_readiness.state == "not_ready"
    assert result.runner_readiness.reason is not None
    assert "No execution engine is configured" in result.runner_readiness.reason


async def test_a_kubernetes_provider_module_import_failure_is_not_ready(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    await _seed(db_session, _kubernetes_runner_profile())
    real_import = __import__

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "farna.core.runtime_provider.k8s":
            raise ImportError("k8s provider module missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    result = await build_first_run_readiness(
        db_session,
        org_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        key_grants=None,
        engine_configured=False,
        now=_NOW,
    )

    assert result.runner_readiness.state == "not_ready"
    assert result.runner_readiness.reason is not None
    assert "No execution engine is configured" in result.runner_readiness.reason


async def test_a_docker_provider_module_import_failure_reports_no_engine_not_no_profile(
    db_session: AsyncSession,
    no_side_facts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-3490: a Docker endpoint with an unimportable Docker provider module
    is excluded by the shared gate. The route's ``docker_engine_configured()``
    delegates to that gate, so under the import failure it reads False and
    readiness must take the no-engine branch rather than falling through to the
    no-profile answer."""
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    real_import = __import__

    def _fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "farna.core.runtime_provider.docker" or name.startswith("farna.core.runtime_provider.docker."):
            raise ImportError("docker provider dependency missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    engine_configured = docker_engine_configured()
    assert engine_configured is False
    result = await build_first_run_readiness(
        db_session,
        org_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        key_grants=None,
        engine_configured=engine_configured,
        now=_NOW,
    )

    assert result.runner_readiness.state == "not_ready"
    assert result.runner_readiness.reason is not None
    assert "No execution engine is configured" in result.runner_readiness.reason
    assert "No runner profile exists" not in result.runner_readiness.reason
