"""FAR-223 item 11 §4d — check_results consumer filter contract (SQLite).

Guardrail results live in check_results (rows whose ``check_id`` points at an
``check_type='guardrail'`` definition). Every consumer must either include or
exclude them explicitly. These tests prove the run-detail reader
(``get_run_checks``), the dashboard check-rate reader and the prompt-optimizer
feed exclude guardrail rows: a guardrail's ``passed=True`` (regex matched)
must never inflate a normal-check pass rate.

Definitions are seeded into ``checks`` — the storage source since the
FAR-1100/1101 cutover and the table ``check_results.check_id`` references.
Seeding ``check_definitions`` here would silently make the exclusion a no-op
(the FAR-1725 regression); the container-tier twin in
``tests/integration/db/test_far1725_guardrail_clause.py`` pins the real
Postgres storage model.
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import Table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.admin import _check_by_type, _check_summary, _check_trend
from farna.api.routes.dashboard import _check_rate_window, _load_daily_trend, _load_trend_check_rates
from farna.api.routes.variant_batches import _batch_load_check_stats
from farna.core.check_engine.okr import _extract_trend_counts
from farna.db.crud.check_run import get_run_checks
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Pipeline.__table__,
        Account.__table__,
        Run.__table__,
        Check.__table__,
        CheckResult.__table__,
        OrgDailyRunCount.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed_run(session: AsyncSession) -> uuid.UUID:
    session.add(Organisation(id=_ORG, name="test org", slug="test-org"))
    session.add(Account(id=_ACCOUNT, email="admin@example.com", display_name="admin"))
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="pipeline", account_id=_ACCOUNT, visibility="org", workspace_id=uuid.uuid4()))
    run_id = uuid.uuid4()
    session.add(
        Run(
            id=run_id,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            trigger_type="manual",
            input_hash="h",
            langgraph_thread_id=f"{_ORG}:{run_id}",
            run_number=1,
        )
    )
    await session.flush()
    return run_id


async def _seed_check_def(session: AsyncSession, *, check_type: str) -> uuid.UUID:
    check_def = Check(
        id=uuid.uuid4(),
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        node_id=None,
        name=f"{check_type}-check",
        check_type=check_type,
        config_json={},
        account_id=_ACCOUNT,
    )
    session.add(check_def)
    await session.flush()
    return check_def.id


async def _seed_check_result(
    session: AsyncSession,
    run_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    passed: bool,
    observed: bool = False,
    outcome: str | None = None,
    error_code: str | None = None,
) -> uuid.UUID:
    result = CheckResult(
        organisation_id=_ORG,
        run_id=run_id,
        node_id=None,
        check_id=check_id,
        outcome=outcome if outcome is not None else ("pass" if passed else "fail"),
        passed=passed,
        error_code=error_code,
        observed=observed,
    )
    session.add(result)
    await session.flush()
    return result.id


async def test_get_run_checks_excludes_guardrail_rows(session: AsyncSession):
    run_id = await _seed_run(session)
    guardrail_id = await _seed_check_def(session, check_type="guardrail")
    normal_id = await _seed_check_def(session, check_type="regex")
    # A guardrail row (regex matched → passed=True) and a normal check row.
    await _seed_check_result(session, run_id, guardrail_id, passed=True)
    await _seed_check_result(session, run_id, normal_id, passed=True)

    checks = await get_run_checks(session, run_id)
    assert len(checks) == 1
    assert checks[0].check_id == normal_id


async def test_dashboard_check_rate_window_excludes_guardrail_rows(session: AsyncSession):
    run_id = await _seed_run(session)
    guardrail_id = await _seed_check_def(session, check_type="guardrail")
    normal_id = await _seed_check_def(session, check_type="regex")
    # Guardrail "passed" (regex matched = a violation) must NOT lift the rate.
    await _seed_check_result(session, run_id, guardrail_id, passed=True)
    await _seed_check_result(session, run_id, normal_id, passed=True)

    now = datetime.now(UTC)
    rate = await _check_rate_window(session, _ORG, now - timedelta(days=1), now + timedelta(days=1))
    # Only the normal check counts → 100%.
    assert rate == 100.0


async def test_prompt_optimizer_feed_excludes_guardrail_rows(session: AsyncSession):
    """The prompt-optimizer feed (``get_check_results_with_defs``) drops
    guardrail rows even though the fetch is by explicit check-result id — a
    guardrail's inverted passed semantics (regex matched = violation) would
    corrupt the optimizer's failure context. Distinct code path from the SQL
    clause: this filter runs in Python after the by-id fetch."""
    from farna.db.crud.agent import get_check_results_with_defs

    run_id = await _seed_run(session)
    guardrail_id = await _seed_check_def(session, check_type="guardrail")
    normal_id = await _seed_check_def(session, check_type="regex")
    guardrail_result_id = await _seed_check_result(session, run_id, guardrail_id, passed=True)
    normal_result_id = await _seed_check_result(session, run_id, normal_id, passed=True)

    results_list, defs_map = await get_check_results_with_defs(session, [guardrail_result_id, normal_result_id], _ORG)
    # Only the normal check reaches the optimizer; the guardrail row is dropped.
    assert [r["id"] for r in results_list] == [str(normal_result_id)]
    # The definitions map still carries both check definitions — only the RESULT
    # rows are excluded from the feed.
    assert str(guardrail_id) in defs_map
    assert str(normal_id) in defs_map


# ---------------------------------------------------------------------------
# ADR 066 D18 — an ``outcome='error'`` row produced NO verdict.
#
# It is the failed instrument, not a failed check, so every quality aggregate
# must drop it from BOTH the numerator and the denominator. Each aggregate
# below reads through ``non_guardrail_check_results_clause`` (or, for the admin
# by-type breakdown, applies the same predicate explicitly).
# ---------------------------------------------------------------------------


async def _seed_error_result(session: AsyncSession, run_id: uuid.UUID, check_id: uuid.UUID) -> uuid.UUID:
    """Persist a judge row that produced no verdict — ``passed`` projects False."""
    return await _seed_check_result(
        session,
        run_id,
        check_id,
        passed=False,
        outcome="error",
        error_code="judge.timeout",
    )


async def test_get_run_checks_excludes_error_rows(session: AsyncSession):
    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    await _seed_check_result(session, run_id, normal_id, passed=True)
    await _seed_error_result(session, run_id, normal_id)

    checks = await get_run_checks(session, run_id)
    # The verdict row survives; the no-verdict row is not a normal check outcome.
    assert [row.outcome for row in checks] == ["pass"]


async def test_dashboard_check_rate_window_excludes_error_rows(session: AsyncSession):
    """An error row must not enter the denominator (nor the failed numerator)."""
    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    await _seed_check_result(session, run_id, normal_id, passed=True)
    await _seed_error_result(session, run_id, normal_id)

    now = datetime.now(UTC)
    rate = await _check_rate_window(session, _ORG, now - timedelta(days=1), now + timedelta(days=1))
    # Both rows are in the window; only the verdict row counts → 100%, not 50%.
    assert rate == 100.0


async def test_admin_check_summary_and_by_type_exclude_error_rows(session: AsyncSession):
    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    await _seed_check_result(session, run_id, normal_id, passed=True)
    await _seed_check_result(session, run_id, normal_id, passed=False)
    await _seed_error_result(session, run_id, normal_id)

    summary = await _check_summary(session)
    # Two verdicts (one pass, one fail); the error row is neither.
    assert (summary.total_results, summary.passed, summary.failed) == (2, 1, 1)
    assert summary.error_count == 1
    assert summary.error_rate == pytest.approx(0.3333)

    by_type = await _check_by_type(session, _ORG)
    assert [(row.check_type, row.total, row.passed, row.failed) for row in by_type] == [("regex", 2, 1, 1)]
    assert by_type[0].error_count == 1


async def test_dashboard_check_stats_count_errors_separately(session: AsyncSession):
    from farna.api.routes.dashboard import _load_check_stats

    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    await _seed_check_result(session, run_id, normal_id, passed=True)
    await _seed_check_result(session, run_id, normal_id, passed=False)
    await _seed_error_result(session, run_id, normal_id)

    check_pass_rate, _ = await _load_check_stats(session, _ORG)
    assert check_pass_rate is not None
    assert check_pass_rate["total_checks"] == 2
    assert check_pass_rate["passed_checks"] == 1
    assert check_pass_rate["error_count"] == 1
    assert check_pass_rate["overall_pass_rate"] == 50.0
    assert check_pass_rate["error_rate"] == pytest.approx(33.3)


async def test_variant_batch_check_stats_exclude_error_rows(session: AsyncSession):
    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    await _seed_check_result(session, run_id, normal_id, passed=True)
    await _seed_check_result(session, run_id, normal_id, passed=False)
    await _seed_error_result(session, run_id, normal_id)

    stats = await _batch_load_check_stats(session, [run_id])
    assert stats[run_id] == (2, 1)


async def test_admin_check_trend_and_okr_extractor_cover_error_counts():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    trend_row = SimpleNamespace(bucket="2026-12-31", total=2, passed=1, failed=1, error_count=1)
    result = SimpleNamespace(all=lambda: [trend_row])
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    trend = await _check_trend(session, _ORG)
    assert len(trend) == 1
    assert trend[0].total == 2
    assert trend[0].passed == 1
    assert trend[0].failed == 1
    assert trend[0].error_count == 1

    empty = _extract_trend_counts(None)
    assert empty["error_all"] == 0
    assert empty["total_all"] == 0


async def test_dashboard_daily_and_trend_check_rates_include_error_counts():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    today = datetime.now(UTC).date()
    rate_row = SimpleNamespace(check_date=today.isoformat(), total=2, passed=1, error_count=1)
    rate_result = SimpleNamespace(all=lambda: [rate_row])
    session = SimpleNamespace(execute=AsyncMock(return_value=rate_result))
    rates = await _load_trend_check_rates(session, _ORG, today - timedelta(days=1))
    assert len(rates) == 1
    assert rates[0]["total_checks"] == 2
    assert rates[0]["passed_checks"] == 1
    assert rates[0]["error_count"] == 1
    assert rates[0]["error_rate"] == pytest.approx(33.3)

    daily_empty = SimpleNamespace(all=list)
    daily_check_row = SimpleNamespace(check_date=today, total=2, passed=1, error_count=1)
    daily_check_result = SimpleNamespace(all=lambda: [daily_check_row])
    daily_session = SimpleNamespace(execute=AsyncMock(side_effect=[daily_empty, daily_check_result]))
    daily = await _load_daily_trend(daily_session, _ORG)
    today_entry = next(entry for entry in daily if entry["date"] == today.isoformat())
    assert today_entry["check_error_count"] == 1
    assert today_entry["check_pass_rate"] == 50.0


async def test_the_stage_two_contract_rejects_a_null_outcome(session: AsyncSession):
    """FAR-2058 stage 2 closes the FAR-2040 expand window at the DATABASE layer.

    During the expand rollout ``outcome`` was nullable on old rows, so the
    consumer clause used ``IS DISTINCT FROM`` to keep them counted. Migration
    ``0335`` backfills those rows from ``passed`` and sets the column NOT NULL,
    so the legacy shape can no longer be persisted at all — the invariant this
    test now pins. A Core insert bypasses the ORM ``before_insert`` guard,
    proving the database itself is the enforcer rather than the application.
    """
    run_id = await _seed_run(session)
    normal_id = await _seed_check_def(session, check_type="regex")
    with pytest.raises(IntegrityError, match=r"check_results\.outcome"):
        await session.execute(
            CheckResult.__table__.insert().values(
                organisation_id=_ORG,
                run_id=run_id,
                node_id=None,
                check_id=normal_id,
                outcome=None,
                passed=True,
                observed=False,
            )
        )
    await session.rollback()
