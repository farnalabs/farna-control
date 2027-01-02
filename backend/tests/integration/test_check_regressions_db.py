"""FAR-2861: the regression query must execute on Postgres with no pipeline filter.

``GET /api/v1/admin/checks/regressions`` without ``?pipeline_id=`` used to bind
``pipeline_id=None`` into a raw ``(:pipeline_id IS NULL OR r.pipeline_id =
:pipeline_id)`` predicate. asyncpg cannot infer that parameter's type
(``AmbiguousParameterError``, SQLSTATE 42P18), SQLAlchemy maps it to
``ProgrammingError``, and the route answered 501 after a long prepare/retry —
the authenticated fuzz's 15s timeout on that endpoint, and the stalled worker
that timed out concurrent admin GETs.

A mocked session cannot expose this: the failure happens in the asyncpg
statement PREPARE, below the SQLAlchemy call the unit tests inspect. This test
runs the real query against the migrated Postgres fixture, which is the smallest
surface that actually exercises the dialect.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine.regression import detect_regressions
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.run import Run

pytestmark = pytest.mark.integration


async def test_detect_regressions_without_pipeline_filter_executes(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
) -> None:
    """No pipeline filter: the query must execute and return an empty alert list."""
    alerts = await detect_regressions(rls_session, test_org, days=7)

    assert alerts == []


async def test_detect_regressions_with_pipeline_filter_executes(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
) -> None:
    """A supplied pipeline filter must also execute (the scoped query arm)."""
    alerts = await detect_regressions(rls_session, test_org, days=7, pipeline_id=uuid.uuid4())

    assert alerts == []


async def test_detect_regressions_real_rows_exclude_errors_and_count_them_separately(
    db_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    test_pipeline: uuid.UUID,
    test_snapshot: uuid.UUID,
) -> None:
    """Seeded real Postgres rows: errors leave denominators and are counted separately."""
    now = datetime.now(UTC)
    check = Check(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        account_id=test_user,
        name="regression-check",
        check_type="model_judge",
        config_json={},
        version=1,
    )
    baseline_run = Run(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        snapshot_id=test_snapshot,
        trigger_type="manual",
        status="complete",
        run_number=1,
        input_hash="e" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        created_at=now - timedelta(days=3),
    )
    recent_run = Run(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        snapshot_id=test_snapshot,
        trigger_type="manual",
        status="complete",
        run_number=2,
        input_hash="f" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        created_at=now - timedelta(hours=1),
    )
    db_session.add_all([check, baseline_run, recent_run])
    await db_session.flush()
    db_session.add_all(
        [
            CheckResult(
                organisation_id=test_org,
                run_id=baseline_run.id,
                check_id=check.id,
                passed=True,
                outcome="pass",
                score=1.0,
                evaluated_at=now - timedelta(days=3),
            ),
            CheckResult(
                organisation_id=test_org,
                run_id=baseline_run.id,
                check_id=check.id,
                passed=False,
                outcome="error",
                error_code="judge.unavailable",
                score=None,
                evaluated_at=now - timedelta(days=2),
            ),
            CheckResult(
                organisation_id=test_org,
                run_id=recent_run.id,
                check_id=check.id,
                passed=False,
                outcome="fail",
                score=0.0,
                evaluated_at=now - timedelta(minutes=30),
            ),
            CheckResult(
                organisation_id=test_org,
                run_id=recent_run.id,
                check_id=check.id,
                passed=False,
                outcome="error",
                error_code="judge.unavailable",
                score=None,
                evaluated_at=now - timedelta(minutes=20),
            ),
        ]
    )
    await db_session.flush()

    alerts = await detect_regressions(db_session, test_org, days=7, threshold=0.15)

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.check_id == check.id
    assert alert.prev_pass_rate == 1.0
    assert alert.current_pass_rate == 0.0
    assert alert.recent_error_count == 1
    assert alert.baseline_error_count == 1
    assert alert.affected_run_ids == [recent_run.id]


async def test_detect_regressions_segments_question_sets_without_mixing(
    db_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    test_pipeline: uuid.UUID,
    test_snapshot: uuid.UUID,
) -> None:
    """A recent question-set hash with no baseline is skipped, never compared to another hash."""
    now = datetime.now(UTC)
    check = Check(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        account_id=test_user,
        name="segmented-check",
        check_type="model_judge",
        config_json={},
        version=1,
    )
    baseline_run = Run(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        snapshot_id=test_snapshot,
        trigger_type="manual",
        status="complete",
        run_number=1,
        input_hash="1" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        created_at=now - timedelta(days=3),
    )
    recent_run = Run(
        id=uuid.uuid4(),
        organisation_id=test_org,
        pipeline_id=test_pipeline,
        snapshot_id=test_snapshot,
        trigger_type="manual",
        status="complete",
        run_number=2,
        input_hash="2" * 64,
        langgraph_thread_id=str(uuid.uuid4()),
        created_at=now - timedelta(hours=1),
    )
    db_session.add_all([check, baseline_run, recent_run])
    await db_session.flush()
    db_session.add_all(
        [
            CheckResult(
                organisation_id=test_org,
                run_id=baseline_run.id,
                check_id=check.id,
                check_definition_version=1,
                question_set_hash="a" * 64,
                passed=True,
                outcome="pass",
                score=1.0,
                evaluated_at=now - timedelta(days=3),
            ),
            CheckResult(
                organisation_id=test_org,
                run_id=recent_run.id,
                check_id=check.id,
                check_definition_version=1,
                question_set_hash="b" * 64,
                passed=False,
                outcome="fail",
                score=0.0,
                evaluated_at=now - timedelta(minutes=30),
            ),
        ]
    )
    await db_session.flush()

    alerts = await detect_regressions(db_session, test_org, days=7, threshold=0.15)

    assert alerts == []
