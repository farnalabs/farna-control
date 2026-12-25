"""Unit tests for the dispatcher_reconcile readiness check (cross-process stats).

The dispatcher_reconcile system cron runs in the SYSTEM WORKER process; the
/healthz/ready check runs in the WEB process. The check must read the shared
Redis key the cron persists every tick (the cron_helpers in-process dict is
worker-local and invisible to the health check) â€” these tests lock that in.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Generator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Response

import farna.api.routes.health as health_mod
import farna.core.health as health_core_mod
from farna.api.models.problem import ProblemDetail, ProblemException, ProblemType
from farna.core import cron_helpers as ch
from farna.core.health import (
    CheckResult,
    ReadinessResponse,
    _check_decision_record_reconcile,
    _check_dispatcher_reconcile,
    _check_migrations,
    _check_runner_health_probe,
    _check_runner_marker_sweep,
    _check_runner_workspace_reconcile,
    _check_slot_reconciliation,
    _check_stale_run_recovery,
)
from farna.db.migration_guard import DivergenceCheckResult
from farna.settings import Settings


@pytest.fixture(autouse=True)
def _reset_repo_heads_cache() -> Generator[None, None, None]:
    """FAR-1439: ``_check_migrations`` memoizes the parsed alembic heads in a
    process-wide cache; reset it around every test so one test's canned heads
    can never leak into another test's assertions."""
    health_core_mod._REPO_HEADS_CACHE = None
    yield
    health_core_mod._REPO_HEADS_CACHE = None


@pytest.fixture(autouse=True)
def _skip_sweep_warmup_grace() -> Generator[None, None, None]:
    """FAR-1672: push ``_START_TIME`` past the sweeps' warm-up grace by default.

    The advisory sweep readers treat a MISSING stats key as ok while the
    process is younger than the sweep's stale window (the post-boot warm-up
    grace). Tests exercising the genuine never-run signal must start OUTSIDE
    that window, so the module default pushes ``_START_TIME`` an hour into
    the past — enough for every 5-min/60s-cadence sweep. Tests that DO want
    the warm-up grace re-patch ``_START_TIME`` locally (inner patch wins
    while active), as does the hourly decision_record_reconcile
    outside-grace test, which needs > 3h.
    """
    start_time_patch = patch.object(health_core_mod, "_START_TIME", datetime.now(UTC) - timedelta(hours=1))
    start_time_patch.start()
    yield
    start_time_patch.stop()


def _make_settings(redis_url: str = "redis://localhost:6379/0") -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        redis_url=redis_url,
    )


class _FakeStatsRedis:
    """In-memory redis double: get/set over the reconcile stats key."""

    def __init__(self, blob: bytes | None = None, fail_get: bool = False) -> None:
        self._blob = blob
        self._fail_get = fail_get

    async def get(self, _key: str) -> bytes | None:
        if self._fail_get:
            raise RuntimeError("redis down")
        return self._blob

    async def set(self, _key: str, value: str, ex: int | None = None) -> None:
        self._blob = value.encode()

    async def aclose(self) -> None:
        return None


def _fresh_payload(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "last_run_at": datetime.now(UTC).isoformat(),
        "scanned": 3,
        "repaired": 1,
        "skipped": 2,
        "redis_errors": 0,
        "deduped": 0,
        "nodeless_failed": 0,
        "capacity_deferred": 0,
    }
    payload.update(overrides)
    return json.dumps(payload)


class TestCheckDispatcherReconcile:
    @pytest.mark.asyncio
    async def test_never_run_unavailable(self) -> None:
        """FAR-199: a reconcile that has never run (Redis reachable, key
        missing) is unavailable â€” the system-worker cron is dead or its stats
        persistence failed, so readiness must gate rather than cut over."""
        fake = _FakeStatsRedis(blob=None)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_ok(self) -> None:
        fake = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "scanned=3" in result.detail
        assert "rows_deferred=0" in result.detail

    @pytest.mark.asyncio
    async def test_single_slow_tick_is_not_stale(self) -> None:
        """61s-stale — ONE tick past the 60s cron cadence — is ``ok``, not
        degraded: the stale tier is 3x the cadence (180s), so a single slow
        or missed tick can never page the operator (FAR-199: "a single missed
        tick must never block bluegreen"; the 60s threshold read one slow
        tick as stale)."""
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=61)).isoformat())
        fake = _FakeStatsRedis(blob=stale.encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"

    @pytest.mark.asyncio
    async def test_stale_run_degraded(self) -> None:
        """Staleness past the 180s (3x-cadence) degraded tier but below the
        300s unavailable tier is degraded, not unavailable — sustained
        staleness stays advisory (FAR-199)."""
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=181)).isoformat())
        fake = _FakeStatsRedis(blob=stale.encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "stale" in result.detail
        assert result.detail is not None
        assert "last_run_at=" in result.detail

    @pytest.mark.asyncio
    async def test_just_past_unavailable_tier_is_unavailable(self) -> None:
        """301s-stale — one second past the 300s unavailable tier — gates
        readiness: at 5x the cadence the reconcile cron is silently dead."""
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=301)).isoformat())
        fake = _FakeStatsRedis(blob=stale.encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail

    @pytest.mark.asyncio
    async def test_long_stale_unavailable(self) -> None:
        """FAR-199: reconcile stale past the 300s unavailable tier (6 min) is
        unavailable and carries the reconcile detail (last_run_at, scanned) so
        the wedge symptom is visible in /healthz/ready output."""
        stale = _fresh_payload(
            last_run_at=(datetime.now(UTC) - timedelta(minutes=6)).isoformat(),
            scanned=7,
            repaired=3,
        )
        fake = _FakeStatsRedis(blob=stale.encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail
        assert result.detail is not None
        assert "last_run_at=" in result.detail
        assert result.detail is not None
        assert "scanned=7" in result.detail
        assert result.detail is not None
        assert "repaired=3" in result.detail

    @pytest.mark.asyncio
    async def test_unparsable_last_run_at_degraded(self) -> None:
        fake = _FakeStatsRedis(blob=_fresh_payload(last_run_at="not-a-date").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "unparsable" in result.detail

    @pytest.mark.asyncio
    async def test_redis_read_error_fails_open(self) -> None:
        fake = _FakeStatsRedis(fail_get=True)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "unavailable" in result.detail

    @pytest.mark.asyncio
    async def test_cron_written_stats_reported_ok(self) -> None:
        """End-to-end fix exercise: the system worker persists its outcome via
        write_dispatcher_reconcile_stats, then the health check reads the SAME
        key and reports ok â€” not 'has never run'."""
        fake = _FakeStatsRedis(blob=None)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            await ch.write_dispatcher_reconcile_stats(fake, {"scanned": 2, "repaired": 0, "skipped": 2})  # type: ignore[arg-type]
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "scanned=2" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_new_counters(self) -> None:
        """The readiness detail surfaces the D1 counters (terminalizers,
        enqueue-failed recovery) and the FAR-714 claimed-but-never-dispatched
        counter even when zero."""
        fake = _FakeStatsRedis(
            blob=_fresh_payload(
                claim_cap_terminalized=1,
                nodeless_failed=2,
                enqueue_failed_redispatched=3,
                age_terminalized=4,
                claimed_but_never_dispatched=5,
            ).encode()
        )
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "claim_cap_terminalized=1" in result.detail
        assert result.detail is not None
        assert "nodeless_failed=2" in result.detail
        assert result.detail is not None
        assert "enqueue_failed_redispatched=3" in result.detail
        assert result.detail is not None
        assert "age_terminalized=4" in result.detail
        assert result.detail is not None
        assert "claimed_but_never_dispatched=5" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_node_started_counters(self) -> None:
        """FAR-1649: the readiness detail must surface the node-started counters
        so an operator reading the /healthz detail sees the regression alarms
        without querying the raw blob. Before this they were written to the
        stats blob but omitted from the detail line."""
        fake = _FakeStatsRedis(
            blob=_fresh_payload(
                node_started_terminalized=2,
                node_started_deferred=3,
            ).encode()
        )
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "node_started_terminalized=2" in result.detail
        assert "node_started_deferred=3" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_defaults_node_started_counters_to_zero(self) -> None:
        """A payload without the FAR-1649 node-started keys still renders them
        as 0 rather than raising (pre-FAR-1649 worker)."""
        fake = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "node_started_terminalized=0" in result.detail
        assert "node_started_deferred=0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_fresh_premise_deferred_separately(self) -> None:
        """FAR-1914: fresh-premise deferrals get their OWN counter, distinct
        from the belt-hit alarm ``node_started_deferred``.

        The fresh-premise deferral is routine (the scan snapshot races the
        executor's first-node dispatch), so conflating it into the belt-hit
        alarm would destroy that counter's documented "non-zero = regression
        alarm" meaning. This asserts the two are rendered independently."""
        fake = _FakeStatsRedis(
            blob=_fresh_payload(
                node_started_deferred=0,
                nodeless_fresh_premise_deferred=4,
            ).encode()
        )
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "nodeless_fresh_premise_deferred=4" in result.detail
        assert "node_started_deferred=0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_node_started_executor_lost_counter(self) -> None:
        """FAR-1803: the readiness detail must surface
        ``node_started_executor_lost`` (the node-started / dead-executor
        gauge). The observed defect was a readiness line whose reconcile
        counters were ALL 0 while such runs sat ``running`` for hours — the
        counter has to be ON the line, and default to 0 (never raise) for a
        pre-FAR-1803 payload."""
        fake = _FakeStatsRedis(blob=_fresh_payload(node_started_executor_lost=4).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "node_started_executor_lost=4" in result.detail

        # Absent key (pre-FAR-1803 worker payload) renders 0, never raises.
        fake_absent = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake_absent),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "node_started_executor_lost=0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_per_org_bounded_failure_counters(self) -> None:
        """FAR-1621: the readiness detail must surface ALL the per-org
        bounded-failure counters (plus ``orgs_deferred``) so an alert email can
        tell the FAR-1525 cut, the FAR-1601 skip, the pool-checkout cut, the
        connect-bound skip, the FAR-1621 statement-bound skip and a deferral
        apart — before this they were absent from the detail entirely, making
        the cases indistinguishable."""
        fake = _FakeStatsRedis(
            blob=_fresh_payload(
                org_timeouts=1,
                orgs_deferred=2,
                org_lock_timeouts=3,
                org_pool_timeouts=4,
                org_connect_timeouts=5,
                org_statement_timeouts=6,
            ).encode()
        )
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "org_timeouts=1" in result.detail
        assert "orgs_deferred=2" in result.detail
        assert "org_lock_timeouts=3" in result.detail
        assert "org_pool_timeouts=4" in result.detail
        assert "org_connect_timeouts=5" in result.detail
        assert "org_statement_timeouts=6" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_defaults_the_per_org_counters_to_zero(self) -> None:
        """A pre-FAR-1621 payload (no org-failure keys at all) still renders —
        every counter defaults to 0 rather than raising."""
        fake = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "org_timeouts=0" in result.detail
        assert "org_pool_timeouts=0" in result.detail
        assert "org_connect_timeouts=0" in result.detail
        assert "org_statement_timeouts=0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_surfaces_row_loop_time_deferral_counters(self) -> None:
        """FAR-1643: a row loop that deferred rows because the org's slice was
        about to cut it reports a DISTINCT counter — ``row_loop_time_deferred``
        — plus the per-row instrumentation ``row_loop_slowest_row_ms``. The
        tick stays ``ok`` by design (the processed prefix commits and the
        remainder drains next tick), so this detail line IS the visibility: it
        must not be folded into ``rows_deferred``, which means the row-budget
        cap / skipped-org markers."""
        fake = _FakeStatsRedis(
            blob=_fresh_payload(
                rows_deferred=2,
                row_loop_time_deferred=7,
                row_loop_slowest_row_ms=700.0,
            ).encode()
        )
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "rows_deferred=2" in result.detail
        assert "row_loop_time_deferred=7" in result.detail
        assert "row_loop_slowest_row_ms=700.0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_detail_defaults_row_loop_counters_to_zero(self) -> None:
        """A pre-FAR-1643 payload carries neither key: the detail must render
        them as 0 rather than raise (the additive ``.get()`` contract every
        counter in this line follows)."""
        fake = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"
        assert result.detail is not None
        assert "row_loop_time_deferred=0" in result.detail
        assert "row_loop_slowest_row_ms=0" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_timeout_status_degraded(self) -> None:
        """FAR-746: a fresh stats blob with status='timeout' (inner deadline
        fired) must return 'degraded' (non-gating) â€” a partially-working
        background sweep degrades the health report, not prod routing."""
        fake = _FakeStatsRedis(blob=_fresh_payload(status="timeout", last_error="TimeoutError: ...").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "status=timeout" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_failed_status_degraded(self) -> None:
        """FAR-746: a fresh stats blob with status='failed' (unexpected
        exception) must return 'degraded' (non-gating)."""
        fake = _FakeStatsRedis(blob=_fresh_payload(status="failed", last_error="RuntimeError: boom").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "status=failed" in result.detail

    @pytest.mark.asyncio
    async def test_stale_timeout_still_unavailable(self) -> None:
        """FAR-746: staleness >300s wins even when status='timeout' â€” the
        system worker's cron is dead, not just partially failing."""
        stale = _fresh_payload(
            last_run_at=(datetime.now(UTC) - timedelta(minutes=6)).isoformat(),
            status="timeout",
            last_error="TimeoutError: ...",
        )
        fake = _FakeStatsRedis(blob=stale.encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_ok_status_ok(self) -> None:
        """FAR-746: a fresh stats blob with status='ok' (or absent, default)
        returns 'ok' â€” the normal path."""
        fake = _FakeStatsRedis(blob=_fresh_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"

    @pytest.mark.asyncio
    async def test_fresh_legacy_blob_without_status_ok(self) -> None:
        """FAR-746 backward compat: a pre-FAR-746 stats blob without the
        'status' key defaults to 'ok' (not degraded)."""
        payload: dict[str, Any] = {
            "last_run_at": datetime.now(UTC).isoformat(),
            "scanned": 3,
            "repaired": 1,
            "skipped": 2,
            "redis_errors": 0,
            "deduped": 0,
            "nodeless_failed": 0,
            "capacity_deferred": 0,
        }
        fake = _FakeStatsRedis(blob=json.dumps(payload).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_dispatcher_reconcile()
        assert result.status == "ok"


class TestDispatcherReconcileBootGrace:
    """FAR-3482: ONLY the missing-stats / never-run tier reports ok within the
    120s fleet boot grace, so a fresh first boot does not serve a non-ready
    /healthz/ready while the system worker's first 60s reconcile tick has yet
    to run. Outside the grace it gates as unavailable. The present-but-stale
    >300s tier is NEVER graced (a content reading always gates), and the
    degraded, fresh-failure and fresh-ok tiers are unaffected."""

    async def _run_check(self, *, blob: bytes | None, started: datetime) -> Any:
        fake = _FakeStatsRedis(blob=blob)
        with (
            patch.object(health_core_mod, "_START_TIME", started),
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            return await _check_dispatcher_reconcile()

    @pytest.mark.asyncio
    async def test_missing_stats_inside_boot_grace_ok(self) -> None:
        result = await self._run_check(blob=None, started=datetime.now(UTC))
        assert result.status == "ok"
        assert result.detail is not None
        assert "has not run yet" in result.detail
        assert "within 120s boot grace" in result.detail
        assert "never run" not in result.detail

    @pytest.mark.asyncio
    async def test_missing_stats_outside_boot_grace_unavailable(self) -> None:
        result = await self._run_check(blob=None, started=datetime.now(UTC) - timedelta(hours=1))
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "has never run" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_stale_beyond_unavailable_inside_boot_grace_still_unavailable(self) -> None:
        """Regression: the boot grace covers never-run ABSENCE only — a
        present-but-stale key (>300s) is a content reading and always gates,
        even inside the 120s grace, so a genuinely dead reconcile cannot pass
        readiness after every API start/deploy."""
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=360)).isoformat())
        result = await self._run_check(blob=stale.encode(), started=datetime.now(UTC))
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_stale_beyond_unavailable_outside_boot_grace_unavailable(self) -> None:
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=360)).isoformat())
        result = await self._run_check(blob=stale.encode(), started=datetime.now(UTC) - timedelta(hours=1))
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_stale_degraded_tier_unaffected_inside_boot_grace(self) -> None:
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=200)).isoformat())
        result = await self._run_check(blob=stale.encode(), started=datetime.now(UTC))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "stale" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_fresh_timeout_status_unaffected_inside_boot_grace(self) -> None:
        fresh = _fresh_payload(status="timeout", last_error="TimeoutError: ...")
        result = await self._run_check(blob=fresh.encode(), started=datetime.now(UTC))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "status=timeout" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_fresh_failed_status_unaffected_inside_boot_grace(self) -> None:
        fresh = _fresh_payload(status="failed", last_error="RuntimeError: boom")
        result = await self._run_check(blob=fresh.encode(), started=datetime.now(UTC))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "status=failed" in result.detail
        assert "boot grace" not in result.detail

    @pytest.mark.asyncio
    async def test_fresh_ok_unaffected_inside_boot_grace(self) -> None:
        result = await self._run_check(blob=_fresh_payload().encode(), started=datetime.now(UTC))
        assert result.status == "ok"
        assert result.detail is not None
        assert "scanned=3" in result.detail
        assert "boot grace" not in result.detail


class TestDispatcherReconcileRedisRestartGrace:
    """FAR-3491: a Redis restart wipes the reconcile stats key; absent inside
    the store-restart grace is degraded (non-gating), a present-but-stale
    reading still gates, and past the grace a missing key gates again."""

    async def _run_check(self, *, blob: bytes | None, within_grace: bool) -> Any:
        fake = _FakeStatsRedis(blob=blob)
        with (
            patch.object(health_core_mod, "_START_TIME", datetime.now(UTC) - timedelta(hours=1)),
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.core.health._redis_within_restart_grace", AsyncMock(return_value=within_grace)),
        ):
            return await _check_dispatcher_reconcile()

    @pytest.mark.asyncio
    async def test_missing_stats_inside_redis_restart_grace_degrades_without_gating(self) -> None:
        result = await self._run_check(blob=None, within_grace=True)
        assert result.status == "degraded"
        assert result.detail is not None
        assert "Redis restarted" in result.detail
        assert "not gating API readiness" in result.detail

    @pytest.mark.asyncio
    async def test_missing_stats_past_redis_restart_grace_still_gates(self) -> None:
        result = await self._run_check(blob=None, within_grace=False)
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_present_but_stale_stats_are_never_graced(self) -> None:
        stale = _fresh_payload(last_run_at=(datetime.now(UTC) - timedelta(seconds=360)).isoformat())
        result = await self._run_check(blob=stale.encode(), within_grace=True)
        assert result.status == "unavailable"
        assert result.detail is not None
        assert "stale" in result.detail
        assert "Redis restarted" not in result.detail

    @pytest.mark.asyncio
    async def test_fresh_stats_ok_inside_redis_restart_grace(self) -> None:
        result = await self._run_check(blob=_fresh_payload().encode(), within_grace=True)
        assert result.status == "ok"


def _srr_payload(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "last_run_at": datetime.now(UTC).isoformat(),
        "recovered": 2,
    }
    payload.update(overrides)
    return json.dumps(payload)


def _rhp_payload(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "last_run_at": datetime.now(UTC).isoformat(),
        "orgs_probed": 1,
        "orgs_failed": 0,
        "transitions": 0,
    }
    payload.update(overrides)
    return json.dumps(payload)


class TestSweepStatsAdvisoryError:
    """FAR-824: a stats payload that carries a non-null ``error`` must degrade
    the advisory â€” a cron that runs but FAILS must not read like a healthy
    one (FAR-808: runner_health_probe reported ok for hours while its stats
    carried ``error: probe_failed, orgs_probed: 0``)."""

    @pytest.mark.asyncio
    async def test_fresh_payload_with_error_reported_ok_before_fix(self) -> None:
        """The bug: a FRESH last_run_at masks the payload error â€” this is the
        exact regime the FAR-808 incident hit (fresh last_run_at, error set)."""
        fake = _FakeStatsRedis(blob=_rhp_payload(error="probe_failed", orgs_probed=0).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_runner_health_probe()
        assert result.status != "ok"
        assert result.status == "degraded"
        assert result.detail is not None
        assert "probe_failed" in result.detail

    @pytest.mark.asyncio
    async def test_error_payload_degrades_via_sweep_wrapper(self) -> None:
        """The general fix applies through the shared reader to every system
        cron reported on this path (here via the stale_run_recovery wrapper)."""
        fake = _FakeStatsRedis(blob=_srr_payload(error="sweep_exploded").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "sweep_exploded" in result.detail

    @pytest.mark.asyncio
    async def test_clean_fresh_payload_still_ok(self) -> None:
        fake = _FakeStatsRedis(blob=_rhp_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_runner_health_probe()
        assert result.status == "ok"
        assert result.detail is not None
        assert "orgs_probed=1" in result.detail

    @pytest.mark.asyncio
    async def test_stale_payload_still_non_ok(self) -> None:
        stale_at = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        fake = _FakeStatsRedis(blob=_rhp_payload(last_run_at=stale_at).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_runner_health_probe()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "stale" in result.detail

    @pytest.mark.asyncio
    async def test_error_wins_even_when_stale(self) -> None:
        """A payload with an error AND a stale last_run_at still degrades and
        surfaces the error text, not just the staleness."""
        stale_at = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        fake = _FakeStatsRedis(blob=_rhp_payload(last_run_at=stale_at, error="probe_failed", orgs_probed=0).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_runner_health_probe()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "probe_failed" in result.detail


class TestCheckStaleRunRecovery:
    """D1 advisory check â€” the stale-run sweep (every 5 min) persists its
    outcome to a shared Redis key; a missing or >15min-stale key warns without
    gating readiness."""

    @pytest.mark.asyncio
    async def test_never_run_degraded(self) -> None:
        fake = _FakeStatsRedis(blob=None)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_ok(self) -> None:
        fake = _FakeStatsRedis(blob=_srr_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "ok"
        assert result.detail is not None
        assert "recovered=2" in result.detail

    @pytest.mark.asyncio
    async def test_stale_run_degraded(self) -> None:
        stale_at = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
        fake = _FakeStatsRedis(blob=_srr_payload(last_run_at=stale_at).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "stale" in result.detail

    @pytest.mark.asyncio
    async def test_unparsable_degraded(self) -> None:
        fake = _FakeStatsRedis(blob=b"not-json")
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "unparsable" in result.detail

    @pytest.mark.asyncio
    async def test_redis_read_error_fails_open(self) -> None:
        fake = _FakeStatsRedis(fail_get=True)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "ok"
        assert result.detail is not None
        assert "unavailable" in result.detail

    @pytest.mark.asyncio
    async def test_deferred_arm_reads_ok_and_names_the_deferral(self) -> None:
        """FAR-2782: a tick that DEFERRED its SAQ zero-progress arm (the
        backend's boot-time checkpointer DDL had not created ``checkpoints``
        yet) ran — only one arm could not — so it is a healthy sweep reading.
        The deferral is named in the detail, not hidden, and the missing schema
        is the gating ``checkpointer`` check's signal to report."""
        fake = _FakeStatsRedis(blob=_srr_payload(deferred="saq zero-progress arm not run yet (checkpointer_schema_missing)").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "ok"
        assert result.detail is not None
        assert "recovered=2" in result.detail
        assert "deferred: saq zero-progress arm not run yet (checkpointer_schema_missing)" in result.detail

    @pytest.mark.asyncio
    async def test_error_still_wins_over_a_deferred_marker(self) -> None:
        """A deferral must never soften a real failure: a payload carrying BOTH
        stays degraded and surfaces the error (the FAR-824 doctrine — a cron
        that runs but fails must not read like a healthy one)."""
        fake = _FakeStatsRedis(blob=_srr_payload(error="sweep_failed (ProgrammingError: boom)", deferred="whatever").encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_stale_run_recovery()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "sweep reported error" in result.detail
        assert "sweep_failed" in result.detail


def _sr_payload(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "last_run_at": datetime.now(UTC).isoformat(),
        "released": 2,
        "per_pipeline": {"p1": 2},
    }
    payload.update(overrides)
    return json.dumps(payload)


class TestCheckSlotReconciliation:
    """FAR-604 F6 advisory check â€” the slot-reconciliation sweep (every 5
    min) persists its outcome to a shared Redis key; a missing or
    >15min-stale key means a silently dead sweep that would re-open the
    FAR-604 admission wedge invisibly, so it warns without gating readiness."""

    @pytest.mark.asyncio
    async def test_never_run_degraded(self) -> None:
        fake = _FakeStatsRedis(blob=None)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_slot_reconciliation()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_run_ok(self) -> None:
        fake = _FakeStatsRedis(blob=_sr_payload().encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_slot_reconciliation()
        assert result.status == "ok"
        assert result.detail is not None
        assert "released=2" in result.detail

    @pytest.mark.asyncio
    async def test_stale_run_degraded(self) -> None:
        stale_at = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
        fake = _FakeStatsRedis(blob=_sr_payload(last_run_at=stale_at).encode())
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_slot_reconciliation()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "stale" in result.detail

    @pytest.mark.asyncio
    async def test_unparsable_degraded(self) -> None:
        fake = _FakeStatsRedis(blob=b"not-json")
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_slot_reconciliation()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "unparsable" in result.detail

    @pytest.mark.asyncio
    async def test_redis_read_error_fails_open(self) -> None:
        fake = _FakeStatsRedis(fail_get=True)
        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_slot_reconciliation()
        assert result.status == "ok"
        assert result.detail is not None
        assert "unavailable" in result.detail


class TestCheckMigrationsDivergence:
    """FAR-925: the migration divergence check must produce distinguishable
    output for three states: checked-and-clean, divergence-found, and
    check-could-not-run.  A crashed guard must not read identically to a
    clean one."""

    @pytest.mark.asyncio
    async def test_checked_and_clean_ok(self) -> None:
        """Divergence check ran and found nothing — detail says 'up to date'."""
        from contextlib import asynccontextmanager

        from farna.db.migration_guard import DivergenceCheckResult

        fake_divergence = DivergenceCheckResult(
            diverged=False,
            db_revisions={"001"},
            repo_revisions={"001"},
            orphaned_revisions=set(),
            detail="All applied revisions are present in the repo migration tree",
        )

        @asynccontextmanager
        async def fake_connect():
            class FakeConn:
                async def execute(self, stmt):
                    class FakeResult:
                        def fetchall(self):
                            return [("001",)]

                    return FakeResult()

            yield FakeConn()

        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health._resolve_alembic_ini", return_value=Path("/fake/alembic.ini")),
            patch("farna.core.health.ScriptDirectory") as mock_sd,
            patch("farna.core.health.get_or_create_engine") as mock_eng,
            patch("farna.core.health.check_migration_divergence", return_value=fake_divergence),
            patch.object(Path, "exists", return_value=True),
        ):
            mock_cfg = mock_sd.from_config.return_value
            mock_cfg.get_heads.return_value = {"001"}
            mock_eng.return_value.connect = fake_connect

            result = await _check_migrations()
        assert result.status == "ok"
        assert result.detail is not None
        assert "migrations up to date" in result.detail

    @pytest.mark.asyncio
    async def test_divergence_found_degraded(self) -> None:
        """Divergence check found orphaned revisions — degraded with detail."""
        from contextlib import asynccontextmanager

        from farna.db.migration_guard import DivergenceCheckResult

        fake_divergence = DivergenceCheckResult(
            diverged=True,
            db_revisions={"001", "orphan"},
            repo_revisions={"001"},
            orphaned_revisions={"orphan"},
            detail="Migration divergence detected",
        )

        @asynccontextmanager
        async def fake_connect():
            class FakeConn:
                async def execute(self, stmt):
                    class FakeResult:
                        def fetchall(self):
                            return [("001",)]

                    return FakeResult()

            yield FakeConn()

        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health._resolve_alembic_ini", return_value=Path("/fake/alembic.ini")),
            patch("farna.core.health.ScriptDirectory") as mock_sd,
            patch("farna.core.health.get_or_create_engine") as mock_eng,
            patch("farna.core.health.check_migration_divergence", return_value=fake_divergence),
            patch.object(Path, "exists", return_value=True),
        ):
            mock_cfg = mock_sd.from_config.return_value
            mock_cfg.get_heads.return_value = {"001"}
            mock_eng.return_value.connect = fake_connect

            result = await _check_migrations()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "DIVERGENCE" in result.detail
        assert "orphan" in result.detail

    @pytest.mark.asyncio
    async def test_divergence_check_failed_degraded(self) -> None:
        """FAR-925: when the divergence check raises, the result must be
        degraded (not ok) with a detail that makes clear the check did NOT
        run.  This MUST fail against the old behaviour (which returned ok /
        'migrations up to date')."""
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def fake_connect():
            class FakeConn:
                async def execute(self, stmt):
                    class FakeResult:
                        def fetchall(self):
                            return [("001",)]

                    return FakeResult()

            yield FakeConn()

        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health._resolve_alembic_ini", return_value=Path("/fake/alembic.ini")),
            patch("farna.core.health.ScriptDirectory") as mock_sd,
            patch("farna.core.health.get_or_create_engine") as mock_eng,
            patch(
                "farna.core.health.check_migration_divergence",
                side_effect=RuntimeError("guard crashed"),
            ),
            patch.object(Path, "exists", return_value=True),
        ):
            mock_cfg = mock_sd.from_config.return_value
            mock_cfg.get_heads.return_value = {"001"}
            mock_eng.return_value.connect = fake_connect

            result = await _check_migrations()
        # Must NOT be "ok" / "migrations up to date" — that was the old bug.
        assert result.status == "degraded"
        assert result.detail is not None
        assert "could not run" in result.detail.lower()


class TestCheckMigrationsAtHeadOrPending:
    """ADR 072: the ``migrations`` check keeps its own "at head or pending"
    question only. The revision-id ordering comparison (``image revision lag``)
    stopped being the skew signal; the distinct ``schema_alignment`` sub-check
    reports the release distance. A DB exactly at the image's head stays ok and
    a DB BEHIND the image reports the pending migration."""

    @staticmethod
    def _fake_connect(applied: tuple[str, ...]):
        @asynccontextmanager
        async def fake_connect():
            class FakeConn:
                async def execute(self, stmt):
                    class FakeResult:
                        def fetchall(self):
                            return [(rev,) for rev in applied]

                    return FakeResult()

            yield FakeConn()

        return fake_connect

    async def _run(
        self,
        *,
        applied: tuple[str, ...],
        image_heads: set[str],
    ):
        clean_divergence = DivergenceCheckResult(
            diverged=False,
            db_revisions=set(applied),
            repo_revisions=set(image_heads),
            orphaned_revisions=set(),
            detail="All applied revisions are present in the repo migration tree",
        )

        with (
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health._resolve_alembic_ini", return_value=Path("/fake/alembic.ini")),
            patch("farna.core.health.ScriptDirectory") as mock_sd,
            patch("farna.core.health.get_or_create_engine") as mock_eng,
            patch("farna.core.health.check_migration_divergence", return_value=clean_divergence),
            patch.object(Path, "exists", return_value=True),
        ):
            mock_sd.from_config.return_value.get_heads.return_value = image_heads
            mock_eng.return_value.connect = self._fake_connect(applied)
            return await _check_migrations()

    @pytest.mark.asyncio
    async def test_db_ahead_of_image_no_longer_uses_the_revision_lag_detail(self) -> None:
        """The revision-ordering skew signal is removed from ``migrations``.

        A DB ahead of the image keeps the check's own question (its head is not
        applied), but the removed ``image revision lag`` ordering detail is never
        emitted - ADR 072 moved distance reporting to ``schema_alignment``.
        """
        result = await self._run(
            applied=("0334_runs_webhook_decay_sweep_index",),
            image_heads={"0333_trigger_event_findings"},
        )
        assert result.status == "degraded"
        assert result.detail is not None
        assert "image revision lag" not in result.detail
        assert "pending migrations" in result.detail

    @pytest.mark.asyncio
    async def test_db_at_image_head_ok(self) -> None:
        """DB revision == image head — nothing pending, nothing lagging."""
        result = await self._run(
            applied=("0333_trigger_event_findings",),
            image_heads={"0333_trigger_event_findings"},
        )
        assert result.status == "ok"
        assert result.detail == "migrations up to date"

    @pytest.mark.asyncio
    async def test_db_behind_image_reports_pending(self) -> None:
        """DB one revision behind is the IMAGE being ahead — it must report the
        pending migration."""
        result = await self._run(
            applied=("0332_check_mute_policy",),
            image_heads={"0333_trigger_event_findings"},
        )
        assert result.status == "degraded"
        assert result.detail is not None
        assert "pending migrations" in result.detail
        assert "0333_trigger_event_findings" in result.detail
        assert "image revision lag" not in result.detail


def _rwr_payload(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "last_run_at": datetime.now(UTC).isoformat(),
        "orphans_destroyed": 0,
    }
    payload.update(overrides)
    return json.dumps(payload)


class TestRunnerWorkspaceReconcileNotApplicable:
    """FAR-1201: engine-less deployments read "not applicable" — distinct
    from a healthy sweep's ``last_run_at=...`` reading and from a failed
    sweep's error reading — while CONFIGURED deployments keep the exact
    stats path (engine-unreachable still surfaces as degraded)."""

    _REASON = "no Docker endpoint configured (FARNA_CONTROL_DOCKER_HOST unset, no socket)"

    async def _read(self, reason: str | None, fake: _FakeStatsRedis) -> Any:
        with (
            patch("farna.core.health.docker_endpoint_skip_reason", return_value=reason),
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            return await _check_runner_workspace_reconcile()

    @pytest.mark.asyncio
    async def test_not_applicable_when_endpoint_missing_and_stats_fresh(self) -> None:
        """EKS steady state: the SAQ wrapper persists clean zeros every tick
        after the sweep skips — the reading must be "not applicable", NOT the
        healthy "last_run_at=..." reading a bare-stats reader would produce."""
        result = await self._read(self._REASON, _FakeStatsRedis(blob=_rwr_payload().encode()))
        assert result.status == "ok"
        assert result.detail is not None
        assert result.detail.startswith("not applicable on this deployment")
        assert "last_run_at=" not in result.detail

    @pytest.mark.asyncio
    async def test_not_applicable_when_stats_never_persisted(self) -> None:
        """No stats blob + no endpoint -> "not applicable", never
        "sweep has never run" (liveness is meaningless when the sweep skips)."""
        result = await self._read(self._REASON, _FakeStatsRedis(blob=None))
        assert result.status == "ok"
        assert result.detail is not None
        assert "not applicable on this deployment" in result.detail
        assert "has never run" not in result.detail

    @pytest.mark.asyncio
    async def test_stale_stats_do_not_degrade_when_not_applicable(self) -> None:
        """Stale last_run_at is a LIVENESS signal — suppressed when the sweep
        is not applicable (worker death is caught by system_crons/saq_workers)."""
        stale = _rwr_payload(last_run_at=(datetime.now(UTC) - timedelta(minutes=30)).isoformat())
        result = await self._read(self._REASON, _FakeStatsRedis(blob=stale.encode()))
        assert result.status == "ok"
        assert result.detail is not None
        assert "not applicable on this deployment" in result.detail
        assert "stale" not in result.detail

    @pytest.mark.asyncio
    async def test_recorded_error_surfaces_when_endpoint_missing(self) -> None:
        """A persisted sweep error is a CONTENT signal and must surface even
        when the local process sees no endpoint — the web and worker endpoint
        views can diverge (raw-socket override mounted into the worker only),
        and a real recorded failure must never be hidden by the skip."""
        fake = _FakeStatsRedis(blob=_rwr_payload(error="sweep_failed (ReconcilerSweepError: engine down)").encode())
        result = await self._read(self._REASON, fake)
        assert result.status == "degraded"
        assert result.detail is not None
        assert "sweep reported error" in result.detail

    @pytest.mark.asyncio
    async def test_unparsable_stats_surface_when_endpoint_missing(self) -> None:
        """A corrupt stats blob is also a content signal — surfaces, never
        skipped away."""
        result = await self._read(self._REASON, _FakeStatsRedis(blob=b"not-json"))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "unparsable" in result.detail

    @pytest.mark.asyncio
    async def test_configured_endpoint_uses_unchanged_stats_path(self) -> None:
        """Endpoint configured: the reader behaves exactly as before the skip
        existed — healthy stats read as "ok" with the count detail."""
        fake = _FakeStatsRedis(blob=_rwr_payload(orphans_destroyed=3).encode())
        result = await self._read(None, fake)
        assert result.status == "ok"
        assert result.detail is not None
        assert "orphans_destroyed=3" in result.detail
        assert "not applicable" not in result.detail

    @pytest.mark.asyncio
    async def test_configured_endpoint_missing_stats_still_degraded(self) -> None:
        """Endpoint configured + never-run stats -> degraded, exactly as
        before (a dead sweep on an applicable deployment must still alert)."""
        result = await self._read(None, _FakeStatsRedis(blob=None))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_configured_endpoint_error_still_degrades(self) -> None:
        """Endpoint configured + recorded error (engine-unreachable) ->
        degraded — the FAR-1201 signal is preserved for configured engines."""
        fake = _FakeStatsRedis(blob=_rwr_payload(error="sweep_failed (ReconcilerSweepError: engine unreachable)").encode())
        result = await self._read(None, fake)
        assert result.status == "degraded"
        assert result.detail is not None
        assert "engine unreachable" in result.detail


class TestSweepStatsWarmupGrace:
    """FAR-1672: a MISSING stats key is ok inside the process's post-boot
    warm-up grace (the sweep simply has not had its first tick yet — the
    cadences range from 60s to hourly, so a fresh deploy has a legitimately
    key-less window), and still degraded outside it (a genuinely dead sweep
    must keep alerting). Covers the class via the shared reader across two
    different cadences — the 5-min stale_run_recovery and the HOURLY
    decision_record_reconcile that produced the 2026-10-11 false page — not
    just the one instance."""

    async def _read_missing_key(self, check: Any, *, started: datetime) -> Any:
        """Run a sweep check with NO stats key and a given process start time."""
        with (
            patch.object(health_core_mod, "_START_TIME", started),
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeStatsRedis(blob=None)),
        ):
            return await check()

    @pytest.mark.asyncio
    async def test_missing_key_inside_grace_reports_ok_hourly_sweep(self) -> None:
        """decision_record_reconcile (hourly, 3h stale window): a fresh
        process with no key yet is the warm-up case, not a dead sweep."""
        result = await self._read_missing_key(_check_decision_record_reconcile, started=datetime.now(UTC))
        assert result.status == "ok"
        assert result.detail is not None
        assert "warm-up grace" in result.detail

    @pytest.mark.asyncio
    async def test_missing_key_inside_grace_reports_ok_5min_sweep(self) -> None:
        """stale_run_recovery (5-min cadence, 15-min stale window): same
        warm-up treatment through the same shared reader."""
        result = await self._read_missing_key(_check_stale_run_recovery, started=datetime.now(UTC))
        assert result.status == "ok"
        assert result.detail is not None
        assert "warm-up grace" in result.detail

    @pytest.mark.asyncio
    async def test_missing_key_outside_grace_still_degraded_hourly_sweep(self) -> None:
        """decision_record_reconcile outside its 3h window: a key that never
        appeared has had multiple missed cadences — the genuine dead-sweep
        signal is unchanged."""
        result = await self._read_missing_key(_check_decision_record_reconcile, started=datetime.now(UTC) - timedelta(hours=4))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_missing_key_outside_grace_still_degraded_5min_sweep(self) -> None:
        """stale_run_recovery outside its 15-min window: still degraded."""
        result = await self._read_missing_key(_check_stale_run_recovery, started=datetime.now(UTC) - timedelta(hours=1))
        assert result.status == "degraded"
        assert result.detail is not None
        assert "has never run" in result.detail

    @pytest.mark.asyncio
    async def test_fresh_key_inside_grace_still_reads_stats_not_grace(self) -> None:
        """Behaviour-neutral once the sweep has ticked: a present fresh key
        takes the NORMAL stats path even inside the grace window — the grace
        only covers key absence, it never masks a content reading."""
        fake = _FakeStatsRedis(blob=_rhp_payload().encode())
        with (
            patch.object(health_core_mod, "_START_TIME", datetime.now(UTC)),
            patch("farna.core.health.get_settings", return_value=_make_settings()),
            patch("farna.core.health.aioredis.Redis.from_url", return_value=fake),
        ):
            result = await _check_runner_health_probe()
        assert result.status == "ok"
        assert result.detail is not None
        assert "orgs_probed=1" in result.detail
        assert "warm-up grace" not in result.detail

    @pytest.mark.asyncio
    async def test_marker_sweep_missing_key_inside_grace_reports_ok(self) -> None:
        """runner_marker_sweep (5-min cadence) — a third sweep of the class,
        confirming the grace is not wired per-instance."""
        result = await self._read_missing_key(_check_runner_marker_sweep, started=datetime.now(UTC))
        assert result.status == "ok"
        assert result.detail is not None
        assert "warm-up grace" in result.detail


class TestReadinessCoalescing:
    """FAR-3483: /healthz/ready coalesces concurrent evaluations."""

    @staticmethod
    def _readiness(status: str = "ok") -> ReadinessResponse:
        return ReadinessResponse(status=status, version="test", uptime_seconds=1.0, checks={})

    @staticmethod
    def _inflight_for_current_loop() -> asyncio.Task[ReadinessResponse] | None:
        return health_mod._readiness_inflight.get(asyncio.get_running_loop())

    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_evaluation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0
        expected = self._readiness()

        async def fake_evaluate() -> ReadinessResponse:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return expected

        with patch.object(health_mod, "evaluate_readiness", fake_evaluate):
            first = asyncio.create_task(health_mod._coalesced_readiness())
            await started.wait()
            second = asyncio.create_task(health_mod._coalesced_readiness())
            await asyncio.sleep(0)
            release.set()
            first_result, second_result = await asyncio.gather(first, second)
            await asyncio.sleep(0)

        assert calls == 1
        assert first_result is expected
        assert second_result is expected
        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_sequential_call_after_completion_runs_a_fresh_evaluation(self) -> None:
        calls = 0
        results = [self._readiness(), self._readiness()]

        async def fake_evaluate() -> ReadinessResponse:
            nonlocal calls
            calls += 1
            return results[calls - 1]

        with patch.object(health_mod, "evaluate_readiness", fake_evaluate):
            first = await health_mod._coalesced_readiness()
            second = await health_mod._coalesced_readiness()
            await asyncio.sleep(0)

        assert calls == 2
        assert first is results[0]
        assert second is results[1]
        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_cancelling_one_waiter_does_not_cancel_the_shared_evaluation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0
        expected = self._readiness()

        async def fake_evaluate() -> ReadinessResponse:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return expected

        with patch.object(health_mod, "evaluate_readiness", fake_evaluate):
            first = asyncio.create_task(health_mod._coalesced_readiness())
            await started.wait()
            second = asyncio.create_task(health_mod._coalesced_readiness())
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            result = await second
            await asyncio.sleep(0)

        assert calls == 1
        assert result is expected
        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_exception_clears_inflight_state_so_next_call_retries(self) -> None:
        calls = 0
        expected = self._readiness()

        async def fake_evaluate() -> ReadinessResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("evaluation failed")
            return expected

        with patch.object(health_mod, "evaluate_readiness", fake_evaluate):
            with pytest.raises(RuntimeError, match="evaluation failed"):
                await health_mod._coalesced_readiness()
            await asyncio.sleep(0)
            assert self._inflight_for_current_loop() is None
            result = await health_mod._coalesced_readiness()
            await asyncio.sleep(0)

        assert calls == 2
        assert result is expected
        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_stale_done_callback_does_not_clear_a_newer_inflight_task(self) -> None:
        loop = asyncio.get_running_loop()
        expected = self._readiness()

        async def fake_evaluate() -> ReadinessResponse:
            return expected

        stale = asyncio.create_task(fake_evaluate())
        current = asyncio.create_task(fake_evaluate())
        health_mod._readiness_inflight[loop] = current
        try:
            health_mod._clear_readiness_inflight(loop, stale)
            assert health_mod._readiness_inflight.get(loop) is current
        finally:
            health_mod._readiness_inflight.pop(loop, None)
            await asyncio.gather(stale, current)

    @pytest.mark.asyncio
    async def test_budget_timeout_clears_inflight_state(self) -> None:
        never = asyncio.Event()

        async def fake_evaluate() -> ReadinessResponse:
            await never.wait()
            return self._readiness()

        with (
            patch.object(health_mod, "evaluate_readiness", fake_evaluate),
            patch.object(health_mod, "_READINESS_EVALUATION_BUDGET_SECONDS", 0.05),
        ):
            with pytest.raises(TimeoutError):
                await health_mod._coalesced_readiness()
            await asyncio.sleep(0)

        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_route_maps_budget_timeout_to_504(self) -> None:
        never = asyncio.Event()

        async def fake_evaluate() -> ReadinessResponse:
            await never.wait()
            return self._readiness()

        with (
            patch.object(health_mod, "evaluate_readiness", fake_evaluate),
            patch.object(health_mod, "_READINESS_EVALUATION_BUDGET_SECONDS", 0.05),
        ):
            with pytest.raises(ProblemException) as excinfo:
                await health_mod.readiness(Response(), None)
            await asyncio.sleep(0)

        assert excinfo.value.status_code == 504
        assert excinfo.value.problem.type == ProblemDetail.from_type(ProblemType.GATEWAY_TIMEOUT, "detail").type
        assert self._inflight_for_current_loop() is None

    @pytest.mark.asyncio
    async def test_route_maps_unavailable_to_503(self) -> None:
        calls = 0
        unavailable = self._readiness(status="unavailable")

        async def fake_evaluate() -> ReadinessResponse:
            nonlocal calls
            calls += 1
            return unavailable

        with patch.object(health_mod, "evaluate_readiness", fake_evaluate):
            first_response = Response()
            first_result = await health_mod.readiness(first_response, None)
            await asyncio.sleep(0)
            second_response = Response()
            second_result = await health_mod.readiness(second_response, None)
            await asyncio.sleep(0)

        assert calls == 2
        assert first_response.status_code == 503
        assert second_response.status_code == 503
        assert first_result.status == "unavailable"
        assert second_result.status == "unavailable"


class TestReadinessRouteDelegatesToCore:
    """FAR-1491: the HTTP route is a thin wrapper over core.health."""

    @pytest.mark.asyncio
    async def test_readiness_route_delegates_to_core_evaluator_and_maps_status(self) -> None:
        from farna.api.routes import health as route_mod
        from farna.core import health as core_mod

        assert route_mod.evaluate_readiness is core_mod.evaluate_readiness

        ok_result = ReadinessResponse(status="ok", version="test", uptime_seconds=1.0, checks={})
        with patch.object(route_mod, "evaluate_readiness", AsyncMock(return_value=ok_result)):
            response = Response()
            result = await route_mod.readiness(response, None)
            await asyncio.sleep(0)
        assert response.status_code == 200
        assert result.status == "ok"

        unavailable = ReadinessResponse(
            status="unavailable",
            version="test",
            uptime_seconds=1.0,
            checks={"database": CheckResult(status="unavailable", detail="down")},
        )
        with patch.object(route_mod, "evaluate_readiness", AsyncMock(return_value=unavailable)):
            response = Response()
            result = await route_mod.readiness(response, None)
            await asyncio.sleep(0)
        assert response.status_code == 503
        assert result.status == "unavailable"
