"""Coverage-focused unit tests for ``farna.core.check_engine.suite_run``.

These complement the behaviour/API tests in ``test_check_leaderboards.py`` and
``test_check_regression_alert.py`` by exercising the branches those files do not
reach:

* version resolution (pinned / resolved-from-DB / missing);
* the immutable baseline tuple and the deterministic prior-run resolution,
  including the ``(created_at, id)`` tiebreak, the org/state/tuple filters and
  the rolling ``baseline_window``;
* the Postgres-only advisory-lock path and its non-Postgres no-op;
* pass-rate aggregation edge cases and the SQL condition builders;
* the two independent spend counters;
* subscriber-event normalisation (JSON string / native list / malformed);
* rate-limit / notify guards and alert-metric derivation;
* ``run_suite_comparison`` / ``record_completion`` orchestration.

No Docker is used. DB-backed functions are driven through a small fake session;
the regression detector (a collaborator with its own tests) is patched where the
orchestration - not the detector - is under test.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.check_engine.suite_run import (
    CheckSuiteRunError,
    _strictly_prior,
    acquire_org_advisory_lock,
    bucket_check_timeseries,
    build_baseline_tuple,
    build_check_leaderboard_query,
    claim_suite_run_cost,
    daily_spend_exceeded,
    is_suite_rate_limited,
    load_check_subscriber_events,
    maybe_alert_check_regression,
    pass_rate_by_check_type,
    record_completion,
    resolve_baseline_run,
    resolve_check_definition_version,
    run_suite_comparison,
    should_notify_regression,
    suite_alert_metrics,
    suite_cumulative_exceeded,
    suite_pass_rate,
    tuple_is_matching,
)
from farna.db.models.check_suite_run import CheckSuiteRun, CheckSuiteRunState

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ORG_ID_2 = uuid.UUID("00000000-0000-0000-0000-000000000002")


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #
def _sr(
    *,
    org: uuid.UUID = _ORG_ID,
    state: str = CheckSuiteRunState.COMPLETED.value,
    created_at: datetime | None = None,
    baseline_tuple: dict[str, Any] | None = None,
    run_id: uuid.UUID | None = None,
) -> CheckSuiteRun:
    """Build a transient (unpersisted) CheckSuiteRun for pure-function tests."""
    run = CheckSuiteRun(
        organisation_id=org,
        suite_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        dataset_version=1,
        definition_checksum="a" * 64,
        model_backend_id=uuid.uuid4(),
        state=state,
        baseline_tuple=baseline_tuple,
    )
    run.id = run_id or uuid.uuid4()
    run.created_at = created_at
    return run


def _scalars_session(rows: list[Any]) -> MagicMock:
    """A fake AsyncSession whose ``scalars(...).all()`` returns *rows*."""
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = rows
    session.scalars = AsyncMock(return_value=result)
    return session


def _execute_session(scalar_one_or_none: Any) -> MagicMock:
    session = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar_one_or_none
    session.execute = AsyncMock(return_value=result)
    return session


# --------------------------------------------------------------------------- #
# Version resolution                                                          #
# --------------------------------------------------------------------------- #
class TestResolveCheckDefinitionVersion:
    async def test_pinned_version_returned_unchanged(self) -> None:
        session = MagicMock()
        session.execute = AsyncMock()
        resolved = await resolve_check_definition_version(session, _ORG_ID, uuid.uuid4(), pinned_version=7)
        assert resolved == 7
        session.execute.assert_not_awaited()

    async def test_unpinned_resolves_current_version_from_db(self) -> None:
        check_id = uuid.uuid4()
        session = _execute_session(SimpleNamespace(version=4))
        resolved = await resolve_check_definition_version(session, _ORG_ID, check_id)
        assert resolved == 4

    async def test_missing_definition_raises(self) -> None:
        session = _execute_session(None)
        with pytest.raises(CheckSuiteRunError, match="not found while resolving version"):
            await resolve_check_definition_version(session, _ORG_ID, uuid.uuid4())


# --------------------------------------------------------------------------- #
# Baseline tuple + prior-run resolution                                       #
# --------------------------------------------------------------------------- #
def test_build_baseline_tuple_snapshots_and_sorts_definition_ids() -> None:
    suite_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    model_id = uuid.uuid4()
    id_a = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
    id_b = uuid.UUID("00000000-0000-0000-0000-0000000000bb")

    snapshot = build_baseline_tuple(
        suite_id=suite_id,
        dataset_id=dataset_id,
        dataset_version=3,
        check_definition_ids=[id_b, id_a],
        definition_checksum="c" * 64,
        model_backend_id=model_id,
        scenario_signature="sig",
    )

    assert snapshot["suite_id"] == str(suite_id)
    assert snapshot["dataset_id"] == str(dataset_id)
    assert snapshot["dataset_version"] == 3
    assert snapshot["check_definition_ids"] == [str(id_a), str(id_b)]
    assert snapshot["definition_checksum"] == "c" * 64
    assert snapshot["model_backend_id"] == str(model_id)
    assert snapshot["scenario_signature"] == "sig"


def test_tuple_is_matching_compares_whole_tuple() -> None:
    tup = {"suite_id": "s", "dataset_version": 1}
    assert tuple_is_matching(_sr(baseline_tuple=tup), tup) is True
    assert tuple_is_matching(_sr(baseline_tuple={"suite_id": "other"}), tup) is False


class TestStrictlyPrior:
    def test_missing_timestamps_are_never_prior(self) -> None:
        assert _strictly_prior(_sr(created_at=None), _sr(created_at=datetime.now(UTC))) is False
        assert _strictly_prior(_sr(created_at=datetime.now(UTC)), _sr(created_at=None)) is False

    def test_earlier_timestamp_is_prior(self) -> None:
        now = datetime.now(UTC)
        assert _strictly_prior(_sr(created_at=now), _sr(created_at=now - timedelta(minutes=1))) is True

    def test_later_timestamp_is_not_prior(self) -> None:
        now = datetime.now(UTC)
        assert _strictly_prior(_sr(created_at=now), _sr(created_at=now + timedelta(minutes=1))) is False

    def test_equal_timestamp_tiebreaks_on_id(self) -> None:
        now = datetime.now(UTC)
        low = uuid.UUID("00000000-0000-0000-0000-000000000001")
        high = uuid.UUID("00000000-0000-0000-0000-0000000000ff")
        # other.id < run.id -> other is "prior"
        assert _strictly_prior(_sr(created_at=now, run_id=high), _sr(created_at=now, run_id=low)) is True
        # other.id > run.id -> not prior
        assert _strictly_prior(_sr(created_at=now, run_id=low), _sr(created_at=now, run_id=high)) is False


class TestResolveBaselineRun:
    async def test_no_candidates_returns_warning(self) -> None:
        run = _sr(created_at=datetime.now(UTC), baseline_tuple={"k": "v"})
        runs, warning = await resolve_baseline_run(_scalars_session([]), run)
        assert not runs
        assert warning is not None

    async def test_filters_by_org_state_tuple_and_prior(self) -> None:
        now = datetime.now(UTC)
        tup = {"k": "v"}
        run = _sr(created_at=now, baseline_tuple=tup)

        matching = _sr(created_at=now - timedelta(minutes=5), baseline_tuple=tup)
        newer = _sr(created_at=now + timedelta(minutes=5), baseline_tuple=tup)
        other_org = _sr(org=_ORG_ID_2, created_at=now - timedelta(minutes=5), baseline_tuple=tup)
        not_completed = _sr(state=CheckSuiteRunState.PARTIAL.value, created_at=now - timedelta(minutes=5), baseline_tuple=tup)
        other_tuple = _sr(created_at=now - timedelta(minutes=5), baseline_tuple={"k": "other"})
        current = run

        runs, warning = await resolve_baseline_run(
            _scalars_session([matching, newer, other_org, not_completed, other_tuple, current]),
            run,
        )
        assert warning is None
        assert runs == [matching]

    async def test_window_returns_n_most_recent_descending(self) -> None:
        now = datetime.now(UTC)
        tup = {"k": "v"}
        run = _sr(created_at=now, baseline_tuple=tup)
        old = _sr(created_at=now - timedelta(minutes=10), baseline_tuple=tup)
        mid = _sr(created_at=now - timedelta(minutes=5), baseline_tuple=tup)
        newer = _sr(created_at=now - timedelta(minutes=1), baseline_tuple=tup)

        runs, warning = await resolve_baseline_run(_scalars_session([old, mid, newer]), run, baseline_window=2)
        assert warning is None
        assert runs == [newer, mid]

    async def test_non_positive_window_keeps_single_latest(self) -> None:
        now = datetime.now(UTC)
        tup = {"k": "v"}
        run = _sr(created_at=now, baseline_tuple=tup)
        old = _sr(created_at=now - timedelta(minutes=10), baseline_tuple=tup)
        newer = _sr(created_at=now - timedelta(minutes=1), baseline_tuple=tup)

        runs, _ = await resolve_baseline_run(_scalars_session([old, newer]), run, baseline_window=0)
        assert runs == [newer]


# --------------------------------------------------------------------------- #
# Advisory lock                                                               #
# --------------------------------------------------------------------------- #
class TestAcquireOrgAdvisoryLock:
    async def test_postgres_takes_lock_and_returns_key(self) -> None:
        session = MagicMock()
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        session.get_bind.return_value = bind
        session.execute = AsyncMock()
        run = _sr()

        key = await acquire_org_advisory_lock(session, run)
        assert key is not None
        session.execute.assert_awaited_once()

    async def test_non_postgres_backend_is_a_noop(self) -> None:
        session = MagicMock()
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        session.get_bind.return_value = bind
        session.execute = AsyncMock()

        assert await acquire_org_advisory_lock(session, _sr()) is None
        session.execute.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Aggregation edge cases                                                      #
# --------------------------------------------------------------------------- #
class TestPassRates:
    def test_pass_rate_by_check_type_partitions_and_rounds(self) -> None:
        rows = [("regex", True), ("regex", False), ("model_judge", True)]
        result = pass_rate_by_check_type(rows)
        assert result["regex"] == {"passed": 1, "total": 2, "pass_rate": 0.5}
        assert result["model_judge"] == {"passed": 1, "total": 1, "pass_rate": 1.0}

    def test_pass_rate_empty_returns_empty_mapping(self) -> None:
        assert not pass_rate_by_check_type([])

    def test_suite_pass_rate_all_errored_reports_excluded_total(self) -> None:
        assert suite_pass_rate([], excluded_case_count=3) == {
            "passed": 0,
            "total": 3,
            "pass_rate": 0.0,
            "excluded": 3,
        }

    def test_suite_pass_rate_counts_passes_and_excludes_errors(self) -> None:
        results = [SimpleNamespace(passed=True), SimpleNamespace(passed=False), SimpleNamespace(passed=True)]
        summary = suite_pass_rate(results, excluded_case_count=1)
        assert summary["passed"] == 2
        assert summary["total"] == 4
        assert summary["pass_rate"] == pytest.approx(2 / 3, abs=1e-4)
        assert summary["excluded"] == 1


def test_leaderboard_query_binds_model_backend_filter() -> None:
    model_id = uuid.uuid4()
    statement, params = build_check_leaderboard_query(org_id=_ORG_ID, group_by="agent", model_backend_id=model_id)
    assert "sr.model_backend_id = :model_backend_id" in statement
    assert params["model_backend_id"] == model_id


def test_bucket_timeseries_skips_rows_with_no_bucket() -> None:
    since = datetime.now(UTC) - timedelta(days=1)
    rows = [
        SimpleNamespace(bucket=None, passed_count=1, total_count=1, run_count=1),
        SimpleNamespace(bucket=datetime.now(UTC), passed_count=2, total_count=2, run_count=1),
    ]
    buckets = bucket_check_timeseries(rows, since=since)
    assert sum(b["total"] for b in buckets) == 2


# --------------------------------------------------------------------------- #
# Spend counters                                                              #
# --------------------------------------------------------------------------- #
class TestSpend:
    def test_daily_spend_no_limit_is_never_exceeded(self) -> None:
        assert daily_spend_exceeded(Decimal(100), None) is False

    def test_daily_spend_at_or_over_limit_is_exceeded(self) -> None:
        assert daily_spend_exceeded(Decimal(10), Decimal(10)) is True
        assert daily_spend_exceeded(Decimal(11), Decimal(10)) is True
        assert daily_spend_exceeded(Decimal(9), Decimal(10)) is False

    def test_suite_cumulative_no_ceiling_is_never_exceeded(self) -> None:
        assert suite_cumulative_exceeded(Decimal(100), None) is False

    def test_suite_cumulative_treats_none_claim_as_zero(self) -> None:
        assert suite_cumulative_exceeded(None, Decimal(1)) is False

    def test_suite_cumulative_at_or_over_ceiling(self) -> None:
        assert suite_cumulative_exceeded(Decimal(5), Decimal(5)) is True
        assert suite_cumulative_exceeded(Decimal(4), Decimal(5)) is False

    async def test_claim_cost_sets_run_claimed_cost(self) -> None:
        run = _sr()
        session = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = Decimal("3.5")
        session.execute = AsyncMock(return_value=result)

        new_total = await claim_suite_run_cost(session, run, Decimal("1.5"))
        assert new_total == Decimal("3.5")
        assert run.claimed_cost == Decimal("3.5")

    async def test_claim_cost_with_ceiling_and_missing_row_raises(self) -> None:
        run = _sr()
        session = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=result)

        with pytest.raises(CheckSuiteRunError, match="not found"):
            await claim_suite_run_cost(session, run, Decimal("1.5"), ceiling=Decimal(5))


# --------------------------------------------------------------------------- #
# Subscriber-event normalisation                                              #
# --------------------------------------------------------------------------- #
class TestLoadCheckSubscriberEvents:
    async def test_merges_list_and_json_string_events(self) -> None:
        endpoints = [
            SimpleNamespace(events=["check_regression"]),
            SimpleNamespace(events=json.dumps(["check_blocked", "check_regression"])),
        ]
        assert await load_check_subscriber_events(_scalars_session(endpoints), _ORG_ID) == [
            "check_regression",
            "check_blocked",
            "check_regression",
        ]

    async def test_malformed_json_is_skipped(self) -> None:
        endpoints = [SimpleNamespace(events="{not json"), SimpleNamespace(events=["check_blocked"])]
        assert await load_check_subscriber_events(_scalars_session(endpoints), _ORG_ID) == ["check_blocked"]

    async def test_non_list_json_and_non_str_raw_are_ignored(self) -> None:
        endpoints = [
            SimpleNamespace(events=json.dumps({"check": "regression"})),
            SimpleNamespace(events=None),
            SimpleNamespace(events=["ok", 123]),
        ]
        assert await load_check_subscriber_events(_scalars_session(endpoints), _ORG_ID) == ["ok"]


# --------------------------------------------------------------------------- #
# Rate-limit / notify guards + alert metrics                                  #
# --------------------------------------------------------------------------- #
class TestRateLimitAndNotifyGuards:
    def test_no_last_alert_is_not_rate_limited(self) -> None:
        assert is_suite_rate_limited(None, timedelta(minutes=5)) is False

    def test_non_positive_interval_is_not_rate_limited(self) -> None:
        now = datetime.now(UTC)
        assert is_suite_rate_limited(now, timedelta(seconds=0)) is False

    def test_recent_alert_is_rate_limited(self) -> None:
        recent = datetime.now(UTC) - timedelta(minutes=1)
        assert is_suite_rate_limited(recent, timedelta(minutes=5)) is True

    def test_old_alert_is_not_rate_limited(self) -> None:
        old = datetime.now(UTC) - timedelta(minutes=10)
        assert is_suite_rate_limited(old, timedelta(minutes=5)) is False

    def test_should_notify_requires_baseline(self) -> None:
        assert should_notify_regression(_sr(), None) is False

    def test_should_notify_when_not_yet_notified(self) -> None:
        assert should_notify_regression(_sr(), _sr()) is True

    def test_should_not_notify_twice(self) -> None:
        run = _sr()
        run.notified_at = datetime.now(UTC)
        assert should_notify_regression(run, _sr()) is False

    def test_alert_metrics_none_without_comparison(self) -> None:
        assert suite_alert_metrics(None) is None
        assert suite_alert_metrics({}) is None

    def test_alert_metrics_none_without_alerts(self) -> None:
        assert suite_alert_metrics({"alerts": []}) is None

    def test_alert_metrics_picks_worst_drop(self) -> None:
        metrics = suite_alert_metrics(
            {
                "alerts": [
                    {"prev_pass_rate": 0.9, "current_pass_rate": 0.7, "drop_pct": 0.2},
                    {"prev_pass_rate": 0.9, "current_pass_rate": 0.2, "drop_pct": 0.7},
                ]
            }
        )
        assert metrics == {
            "alert_count": 2,
            "prev_pass_rate": 0.9,
            "current_pass_rate": 0.2,
            "drop_pct": 0.7,
        }


# --------------------------------------------------------------------------- #
# Alerting: the non-rate-limited path with a cooldown configured              #
# --------------------------------------------------------------------------- #
async def test_alert_proceeds_when_cooldown_elapsed() -> None:
    """A configured cooldown only suppresses a RECENT alert; an old one dispatches."""
    from farna.db.models.check_suite import CheckSuite

    run = _sr()
    run.regressed = True
    run.comparison_json = {"alerts": [{"prev_pass_rate": 0.9, "current_pass_rate": 0.3, "drop_pct": 0.6}]}
    baseline = _sr()
    suite = CheckSuite(organisation_id=_ORG_ID, name="suite")
    suite.id = uuid.uuid4()
    suite.minimum_delta = None
    suite.cooldown = 60

    old_alert = datetime.now(UTC) - timedelta(minutes=90)
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = old_alert
    session.execute = AsyncMock(return_value=result)
    scalars_result = MagicMock()
    scalars_result.all.return_value = [SimpleNamespace(events=["check_regression"])]
    session.scalars = AsyncMock(return_value=scalars_result)
    session.flush = AsyncMock()
    notifier = AsyncMock()

    outcome = await maybe_alert_check_regression(session, run, suite, baseline, notifier)
    assert outcome == "dispatched"
    notifier.dispatch_event.assert_awaited_once()


# --------------------------------------------------------------------------- #
# Orchestration: run_suite_comparison / record_completion                    #
# --------------------------------------------------------------------------- #
def _prior_and_current() -> tuple[CheckSuiteRun, CheckSuiteRun]:
    tup = {"suite_id": "s"}
    now = datetime.now(UTC)
    baseline = _sr(created_at=now - timedelta(minutes=5), baseline_tuple=tup)
    run = _sr(created_at=now, baseline_tuple=tup)
    return baseline, run


class TestRunSuiteComparison:
    async def test_no_baseline_skips_comparison(self) -> None:
        run = _sr(created_at=datetime.now(UTC), baseline_tuple={"suite_id": "s"})
        comparison = await run_suite_comparison(_scalars_session([]), run, {})
        assert run.regressed is None
        assert comparison["baseline_run_id"] is None
        assert comparison["warning"] is not None

    async def test_regression_alerts_recorded_on_run(self) -> None:
        baseline, run = _prior_and_current()
        alert = SimpleNamespace(check_id=uuid.uuid4(), drop_pct=0.6)
        with patch(
            "farna.core.check_engine.regression.detect_regressions",
            new=AsyncMock(return_value=[alert]),
        ):
            comparison = await run_suite_comparison(
                _scalars_session([baseline]),
                run,
                {"absolute_drop": 0.1, "relative_drop": 0.2},
            )
        assert run.regressed is True
        assert run.baseline_run_id == baseline.id
        assert comparison["regressed"] is True
        assert comparison["alert_count"] == 1
        assert comparison["alerts"] == [alert.__dict__]
        assert comparison["thresholds"] == {"absolute_drop": 0.1, "relative_drop": 0.2}

    async def test_no_alerts_marks_not_regressed(self) -> None:
        baseline, run = _prior_and_current()
        with patch(
            "farna.core.check_engine.regression.detect_regressions",
            new=AsyncMock(return_value=[]),
        ):
            comparison = await run_suite_comparison(_scalars_session([baseline]), run, {})
        assert run.regressed is False
        assert comparison["regressed"] is False
        assert comparison["alert_count"] == 0

    async def test_record_completion_persists_comparison(self) -> None:
        baseline, run = _prior_and_current()
        session = _scalars_session([baseline])
        session.refresh = AsyncMock()
        session.flush = AsyncMock()
        with patch(
            "farna.core.check_engine.regression.detect_regressions",
            new=AsyncMock(return_value=[]),
        ):
            await record_completion(session, run, {})
        session.refresh.assert_awaited_once()
        session.flush.assert_awaited_once()
        assert run.comparison_json is not None
        assert run.comparison_json["regressed"] is False
