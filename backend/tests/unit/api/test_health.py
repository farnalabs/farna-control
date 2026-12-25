"""Tests for readiness endpoint — aggregation logic, degraded/unavailable status, and check structure."""

import asyncio
import json
import logging
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Generator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.routes import health as health_mod
from farna.api.routes.health import (
    _LOOP_LAG_DEGRADED_MS,
    CheckResult,
    DbHygieneReading,
    _check_checkpointer,
    _check_database,
    _check_db_hygiene,
    _check_dispatcher_reconcile,
    _check_fleet_saq_workers,
    _check_fleet_system_crons,
    _check_migrations,
    _check_redis,
    _check_saq_workers,
    _check_schema_alignment,
    _check_slot_reconciliation,
    _check_system_crons,
    _collect_fleet_queues,
    _fetch_latest_deploy_run_url,
    _grade_db_hygiene,
    _live_worker_hostnames,
    _per_check_timeout,
    _read_cron_heartbeat_freshness,
    _redis_uptime_seconds,
    _redis_within_restart_grace,
    evaluate_readiness,
)
from farna.core.health_alerts import SEVERE_EVENT_LOOP_STALL_MS
from farna.db.migration_guard import DivergenceCheckResult
from farna.migration_gate.checkpointer import CHECKPOINTER_MIGRATION_VERSION
from farna.settings import Settings, get_settings
from farna.version import get_version


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        redis_url="redis://localhost:6379/0",
    )


@pytest.fixture(autouse=True)
def _api_contract_warm_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3492: readiness is gated on a background OpenAPI build; these route
    tests exercise the check aggregation, not that unrelated one-time build."""
    monkeypatch.setattr(health_mod, "_api_contract_warm_ready", lambda _app: True)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    app.dependency_overrides.clear()
    app.dependency_overrides[get_settings] = _make_settings
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_repo_heads_cache() -> Generator[None, None, None]:
    """FAR-1439: ``_check_migrations`` memoizes the parsed alembic heads in a
    process-wide cache; reset it around every test so one test's canned (or
    real) heads can never leak into another test's assertions.

    ADR 072: the new ``schema_alignment`` readiness sub-check reads the database
    release identity. Existing readiness tests patch the checks they exercise;
    this autouse fixture defaults it to ``ok`` so they stay isolated from a
    real database, and resets its ADR 043 consecutive-probe counter.
    """
    from farna.api.routes import health as health_mod

    health_mod._REPO_HEADS_CACHE = None
    health_mod._DEPLOY_RUN_URL_CACHE = None
    health_mod._consecutive_schema_alignment_unreadable_probes = 0
    health_mod.set_checkpointer_boot_state("not_run", "checkpointer initialisation has not run in this process")
    schema_alignment_patch = patch(
        "farna.api.routes.health._check_schema_alignment",
        AsyncMock(return_value=_ok_check("schema_alignment")),
    )
    schema_alignment_patch.start()
    yield
    schema_alignment_patch.stop()
    health_mod._REPO_HEADS_CACHE = None
    health_mod._DEPLOY_RUN_URL_CACHE = None
    health_mod._consecutive_schema_alignment_unreadable_probes = 0
    health_mod.set_checkpointer_boot_state("not_run", "checkpointer initialisation has not run in this process")


def _ok_check(name: str = "ok") -> CheckResult:
    return CheckResult(status="ok", latency_ms=1.0, detail=f"{name} reachable")


def _degraded_check(detail: str = "degraded") -> CheckResult:
    return CheckResult(status="degraded", detail=detail)


def _unavailable_check(detail: str = "unavailable") -> CheckResult:
    return CheckResult(status="unavailable", latency_ms=5000.0, detail=detail)


# --- FAR-1439 event-loop stall guard doubles -------------------------------
# Both doubles are deliberately PLAIN module-level functions: the test-suite
# scanner flags ``time.sleep`` anywhere inside an ``async def`` body, and the
# thread-identity probe must be callable from async tests without living in
# them.

#: Threads ``ScriptDirectory.get_heads`` was invoked from, per test.
_GET_HEADS_THREAD_IDS: list[int] = []


def _recorded_get_heads() -> set[str]:
    """``get_heads`` double that records which thread it ran on."""
    _GET_HEADS_THREAD_IDS.append(threading.get_ident())
    return {"0001"}


#: Duration of the simulated sync block in ``_stall_event_loop``.
_STALL_SECONDS = 0.4

#: Duration of the SEVERE (FAR-1771 band C) simulated block — must clear the
#: 1000ms alert threshold with margin for tick granularity.
_LONG_STALL_SECONDS = 1.1


def _stall_event_loop() -> None:
    """Simulate the FAR-1439 bug class: a synchronous call that blocks the
    event loop for a measured duration (literal sleep, hang-simulation)."""
    time.sleep(_STALL_SECONDS)


def _long_stall_event_loop() -> None:
    """Simulate a SEVERE stall — a sync call blocking the loop past the
    FAR-1771 1000ms alert threshold (band C)."""
    time.sleep(_LONG_STALL_SECONDS)


async def _stalling_redis_check() -> CheckResult:
    """Redis-check double that blocks the loop before answering."""
    _stall_event_loop()
    return _ok_check("redis")


async def _long_stalling_redis_check() -> CheckResult:
    """Redis-check double that blocks the loop SEVERE-long before answering."""
    _long_stall_event_loop()
    return _ok_check("redis")


class TestReadiness:
    def test_healthz_ready_mounted(self, client: TestClient) -> None:
        resp = client.get("/healthz/ready")
        assert resp.status_code in (200, 503, 504)

    def test_healthz_ready_structure_when_unavailable(self, client: TestClient) -> None:
        resp = client.get("/healthz/ready")
        assert resp.status_code in (200, 503, 504)
        body = resp.json()
        if resp.status_code == 504:
            return
        if resp.status_code == 503:
            assert body["status"] == "unavailable"
        assert body["version"] == get_version()
        assert isinstance(body["uptime_seconds"], float)
        assert isinstance(body["checks"], dict)
        for key in ("database", "redis", "checkpointer", "migrations"):
            assert key in body["checks"], f"missing check key: {key}"

    def test_healthz_ready_degraded_overall(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_degraded_check("redis not configured"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["checks"]["redis"]["status"] == "degraded"
        for key in ("database", "checkpointer", "migrations"):
            assert body["checks"][key]["status"] == "ok"

    def test_healthz_ready_unavailable_overall(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_unavailable_check("db down"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        assert body["checks"]["database"]["status"] == "unavailable"

    def test_healthz_ready_all_ok(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        for key in ("database", "redis", "checkpointer", "migrations"):
            assert body["checks"][key]["status"] == "ok"

    def test_healthz_ready_check_keys_present(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        body = resp.json()
        for key in ("database", "redis", "checkpointer", "migrations"):
            c = body["checks"][key]
            assert "status" in c
            assert "latency_ms" in c
            assert "detail" in c

    def test_healthz_ready_dispatcher_unavailable_gates(self, client: TestClient) -> None:
        """FAR-199: a dispatcher_reconcile check that is unavailable (reconcile
        stale past the 300s tier — wedged system worker) 503s readiness even
        when every other check is ok."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_unavailable_check("dispatcher_reconcile stale 360s")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        assert body["checks"]["dispatcher_reconcile"]["status"] == "unavailable"

    def test_healthz_ready_system_worker_lag_is_degraded_200(self, client: TestClient) -> None:
        """FAR-3507: a missing system queue and a stale fire_due_triggers
        heartbeat are background-plane advisories — /healthz/ready answers
        HTTP 200 (overall degraded), never 503, so a routine system-worker
        roll never removes the backend's Service endpoints."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch(
                "farna.api.routes.health._check_saq_workers",
                AsyncMock(return_value=_degraded_check("no live saq workers on queue(s) ['system'] (advisory)")),
            ),
            patch(
                "farna.api.routes.health._check_system_crons",
                AsyncMock(return_value=_degraded_check("no fresh fire_due_triggers cron heartbeat (advisory)")),
            ),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["checks"]["saq_workers"]["status"] == "degraded"
        assert body["checks"]["system_crons"]["status"] == "degraded"

    def test_healthz_ready_dispatcher_degraded_stays_advisory(self, client: TestClient) -> None:
        """FAR-199: a dispatcher_reconcile check that is degraded (stale
        past the 180s 3x-cadence tier — sustained slowness or several
        missed 60s ticks) must NOT flip overall readiness — it stays
        advisory. A SINGLE missed tick never reaches this tier (see
        ``tests/unit/api/routes/test_health.py``)."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_degraded_check("dispatcher_reconcile stale 120s")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["checks"]["dispatcher_reconcile"]["status"] == "degraded"

    def test_healthz_ready_break_glass_degraded_stays_advisory(self, client: TestClient) -> None:
        """Break-glass watchdog exposure is ADVISORY: a degraded reading is
        reported in the body but never contributes to the readiness aggregate,
        so it cannot flip /healthz/ready to 503 and gate a deploy."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_break_glass",
                return_value=_degraded_check("break-glass URL configured without a secret"),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["checks"]["break_glass"]["status"] == "degraded"


class TestHttpTimeout:
    def test_healthz_ready_with_timeout_check(self, client: TestClient) -> None:
        with (
            patch(
                "farna.api.routes.health._check_database",
                AsyncMock(return_value=_unavailable_check("timeout after 5s")),
            ),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        assert "timeout" in body["checks"]["database"]["detail"].lower()


class _HangingEngine:
    """Fake SQLAlchemy engine whose connect() never returns."""

    def connect(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        await asyncio.sleep(60)
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class TestPerCheckTimeouts:
    """Configurable per-check timeout limits (feat-infra-health)."""

    def test_settings_defaults_apply(self) -> None:
        settings = _make_settings()
        assert settings.health_timeout_seconds == 5.0
        for field in (
            "health_db_timeout_seconds",
            "health_redis_timeout_seconds",
            "health_checkpointer_timeout_seconds",
            "health_migrations_timeout_seconds",
        ):
            assert getattr(settings, field) == 0.0

    def test_per_check_timeout_falls_back_to_global(self) -> None:
        settings = _make_settings().model_copy(update={"health_timeout_seconds": 2.5})
        assert _per_check_timeout(settings, "health_db_timeout_seconds") == 2.5
        assert _per_check_timeout(settings, "health_redis_timeout_seconds") == 2.5

    def test_per_check_timeout_override_wins(self) -> None:
        settings = _make_settings().model_copy(
            update={
                "health_timeout_seconds": 2.5,
                "health_redis_timeout_seconds": 0.5,
            }
        )
        assert _per_check_timeout(settings, "health_db_timeout_seconds") == 2.5
        assert _per_check_timeout(settings, "health_redis_timeout_seconds") == 0.5

    async def test_database_check_times_out(self) -> None:
        settings = _make_settings().model_copy(update={"health_timeout_seconds": 0.2})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            result = await _check_database()
        assert result.status == "unavailable"
        assert "timed out after 0.2s" in result.detail.lower()
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000

    async def test_redis_check_times_out(self) -> None:
        settings = _make_settings().model_copy(update={"health_redis_timeout_seconds": 0.2})

        async def _hang() -> None:
            await asyncio.sleep(60)

        redis_client = AsyncMock()
        redis_client.ping.side_effect = _hang
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=redis_client),
        ):
            result = await _check_redis()
        assert result.status == "degraded"
        assert "timed out after 0.2s" in result.detail.lower()
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000

    async def test_checkpointer_check_times_out(self) -> None:
        settings = _make_settings().model_copy(update={"health_checkpointer_timeout_seconds": 0.2})
        health_mod.set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")

        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            result = await _check_checkpointer()
        assert result.status == "degraded"
        assert "timed out after 0.2s" in result.detail.lower()
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000

    async def test_checkpointer_check_uses_engine_pool_not_fresh_connection(self) -> None:
        """FAR-1426 regression: the probe must go through the pooled engine.

        The old probe opened a brand-new raw ``asyncpg`` connection from a
        helper-built DSN on every readiness request. On prod, whenever the
        event loop stalled between TCP connect and the StartupPacket, the
        peer closed the fresh connection (~1s startup-idle close) and the
        check reported ``ConnectionDoesNotExistError`` as a checkpointer
        failure — while the pooled ``database`` check (same DB, same
        moment) stayed OK. The probe must therefore depend on the engine
        pool exactly like ``_check_database`` does, and must succeed
        whenever the pool can run the schema query.
        """
        settings = _make_settings()
        health_mod.set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")
        expected = CHECKPOINTER_MIGRATION_VERSION
        result_mock = MagicMock()
        result_mock.first.return_value = (expected,)
        with patch("farna.api.routes.health.get_settings", return_value=settings):
            engine = AsyncMock()
            conn = AsyncMock()
            conn.__aenter__ = AsyncMock(return_value=conn)
            conn.__aexit__ = AsyncMock(return_value=None)
            conn.execute = AsyncMock(return_value=result_mock)
            engine.connect = lambda: conn
            with patch("farna.api.routes.health.get_or_create_engine", return_value=engine) as engine_factory:
                result = await _check_checkpointer()

        engine_factory.assert_called_once_with(settings)
        assert result.status == "ok"
        assert result.detail == f"checkpointer schema accessible (migration version {expected} matches image version {expected})"

    async def test_checkpointer_skew_ahead_is_degraded_with_distance_and_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        expected = CHECKPOINTER_MIGRATION_VERSION
        recorded = expected + 2
        result_mock = MagicMock()
        result_mock.first.return_value = (recorded,)
        conn = AsyncMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=result_mock)
        engine = AsyncMock()
        engine.connect = lambda: conn
        health_mod.set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine),
            caplog.at_level(logging.WARNING, logger="farna.api.routes.health"),
        ):
            result = await _check_checkpointer()

        assert result.status == "degraded"
        assert "ahead" in result.detail
        assert "by 2 migration version(s)" in result.detail
        assert str(recorded) in result.detail
        assert str(expected) in result.detail
        assert any("ahead" in record.getMessage() for record in caplog.records)

    async def test_checkpointer_skew_behind_is_degraded_with_distance(self) -> None:
        expected = CHECKPOINTER_MIGRATION_VERSION
        recorded = expected - 2
        result_mock = MagicMock()
        result_mock.first.return_value = (recorded,)
        conn = AsyncMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=result_mock)
        engine = AsyncMock()
        engine.connect = lambda: conn
        health_mod.set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine),
        ):
            result = await _check_checkpointer()

        assert result.status == "degraded"
        assert "behind" in result.detail
        assert "by 2 migration version(s)" in result.detail
        assert str(recorded) in result.detail

    async def test_checkpointer_missing_recorded_version_is_degraded(self) -> None:
        expected = CHECKPOINTER_MIGRATION_VERSION
        result_mock = MagicMock()
        result_mock.first.return_value = (None,)
        conn = AsyncMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=result_mock)
        engine = AsyncMock()
        engine.connect = lambda: conn
        health_mod.set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine),
        ):
            result = await _check_checkpointer()

        assert result.status == "degraded"
        assert "not recorded" in result.detail
        assert str(expected) in result.detail

    async def test_checkpointer_boot_failure_still_probes_and_enriches_detail(self) -> None:
        """Boot state is process-local detail enrichment, never a gate.

        A failed boot init must still probe the database; the probe verdict
        decides the status and the boot outcome is appended to the detail.
        """
        health_mod.set_checkpointer_boot_state("failed", "checkpointer initialisation failed at startup (RuntimeError)")
        expected = CHECKPOINTER_MIGRATION_VERSION
        result_mock = MagicMock()
        result_mock.first.return_value = (expected,)
        conn = AsyncMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=result_mock)
        engine = AsyncMock()
        engine.connect = lambda: conn

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine) as engine_factory,
        ):
            result = await _check_checkpointer()

        engine_factory.assert_called_once()
        assert result.status == "ok"
        assert "boot-time checkpointer initialisation failed" in result.detail
        assert "RuntimeError" in result.detail

    async def test_checkpointer_boot_not_run_still_probes_db(self) -> None:
        """A fresh process (default not_run boot state) must probe the DB."""
        health_mod.set_checkpointer_boot_state("not_run", "checkpointer initialisation has not run in this process")
        expected = CHECKPOINTER_MIGRATION_VERSION
        result_mock = MagicMock()
        result_mock.first.return_value = (expected,)
        conn = AsyncMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=result_mock)
        engine = AsyncMock()
        engine.connect = lambda: conn

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine) as engine_factory,
        ):
            result = await _check_checkpointer()

        engine_factory.assert_called_once()
        assert result.status == "ok"
        assert "matches image version" in result.detail
        assert "did not run in this process" in result.detail

    def test_fresh_process_default_boot_state_readiness_is_not_degraded(self) -> None:
        """Regression: the SAQ system worker never runs the API lifespan, so
        its boot state is the fresh-process default ``not_run``. Calling
        ``evaluate_readiness()`` there must probe the checkpointer schema and
        report the aggregate as ``ok``, not permanently degraded."""
        script = textwrap.dedent(
            """
            import asyncio
            import json
            from unittest.mock import AsyncMock, MagicMock, patch

            from farna.api.routes import health as health_mod
            from farna.migration_gate.checkpointer import CHECKPOINTER_MIGRATION_VERSION
            from farna.settings import Settings

            settings = Settings(
                database_url="postgresql+asyncpg://localhost/test",
                secret_key="a" * 32,
                fernet_key="a" * 32,
                admin_password="test",
                redis_url="redis://localhost:6379/0",
            )
            ok = health_mod.CheckResult(status="ok", latency_ms=1.0, detail="ok")
            result_mock = MagicMock()
            result_mock.first.return_value = (CHECKPOINTER_MIGRATION_VERSION,)
            conn = AsyncMock()
            conn.__aenter__ = AsyncMock(return_value=conn)
            conn.__aexit__ = AsyncMock(return_value=None)
            conn.execute = AsyncMock(return_value=result_mock)
            engine = AsyncMock()
            engine.connect = lambda: conn

            async def _run():
                with (
                    patch("farna.api.routes.health.get_settings", return_value=settings),
                    patch("farna.api.routes.health.get_or_create_engine", return_value=engine),
                    patch("farna.api.routes.health._check_database", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_redis", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_dispatcher_reconcile", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_sweep_stats_advisory", AsyncMock(return_value=ok)),
                    patch("farna.api.routes.health._check_schema_alignment", AsyncMock(return_value=ok)),
                ):
                    return await health_mod.evaluate_readiness()

            response = asyncio.run(_run())
            print(json.dumps({
                "boot": health_mod._checkpointer_boot_state["status"],
                "checkpointer": response.checks["checkpointer"].status,
                "aggregate": response.status,
            }))
            """
        )
        completed = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell
            [sys.executable, "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        assert payload["boot"] == "not_run"
        assert payload["checkpointer"] == "ok"
        assert payload["aggregate"] == "ok"

    async def test_migrations_check_times_out(self) -> None:
        settings = _make_settings().model_copy(update={"health_migrations_timeout_seconds": 0.2})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            # ScriptDirectory patched so the probe does not spawn a real
            # (lingering) migration-tree parse in a worker thread — this
            # test is about the DB-hang timeout, not the parse (FAR-1439).
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001"}
            result = await _check_migrations()
        assert result.status == "degraded"
        assert "timed out after 0.2s" in result.detail.lower()
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000

    async def test_database_check_ok_reports_latency(self) -> None:
        settings = _make_settings().model_copy(update={"health_timeout_seconds": 1.0})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine") as engine_factory,
        ):
            engine = AsyncMock()
            conn = AsyncMock()
            conn.__aenter__ = AsyncMock(return_value=conn)
            conn.__aexit__ = AsyncMock(return_value=None)
            engine.connect = lambda: conn
            engine_factory.return_value = engine
            result = await _check_database()
        assert result.status == "ok"
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000


class _FakeMigrationResult:
    """Canned result set for a fake ``alembic_version`` SELECT."""

    def __init__(self, applied: list[str]) -> None:
        self._applied = applied

    def fetchall(self) -> list[tuple[str]]:
        return [(rev,) for rev in self._applied]


class _FakeMigrationEngine:
    """Fake SQLAlchemy engine returning a canned ``alembic_version`` result.

    Serves as its own async context manager (mirroring ``_HangingEngine``) so
    the ``async with engine.connect()`` block in ``_check_migrations`` completes.
    """

    def __init__(self, applied: list[str]) -> None:
        self._applied = applied

    def connect(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, _stmt: object) -> _FakeMigrationResult:
        return _FakeMigrationResult(self._applied)


class TestCheckMigrationsDivergence:
    """FAR-872: ``_check_migrations`` surfaces repo-vs-DB divergence.

    The new-code coverage gate needs the success and divergence branches of the
    FAR-872 migration-guard integration exercised, not just the timeout path.
    """

    async def test_migrations_up_to_date(self) -> None:
        settings = _make_settings()
        clean = DivergenceCheckResult(
            diverged=False,
            db_revisions={"0001"},
            repo_revisions={"0001"},
            orphaned_revisions=set(),
            detail="clean",
        )
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_FakeMigrationEngine(["0001"])),
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch("farna.api.routes.health.check_migration_divergence", return_value=clean),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001"}
            result = await _check_migrations()
        assert result.status == "ok"
        assert result.detail == "migrations up to date"

    async def test_migrations_report_pending_and_divergence(self) -> None:
        settings = _make_settings()
        diverged = DivergenceCheckResult(
            diverged=True,
            db_revisions={"0001", "0099"},
            repo_revisions={"0001", "0100"},
            orphaned_revisions={"0099"},
            detail="diverged",
        )
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_FakeMigrationEngine(["0001", "0099"]),
            ),
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch("farna.api.routes.health.check_migration_divergence", return_value=diverged),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001", "0100"}
            result = await _check_migrations()
        detail = result.detail or ""
        assert result.status == "degraded"
        assert "pending migrations: 0100" in detail
        assert "DIVERGENCE" in detail
        assert "0099" in detail

    async def test_divergence_check_error_is_fail_open(self) -> None:
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_FakeMigrationEngine(["0001"])),
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch(
                "farna.api.routes.health.check_migration_divergence",
                side_effect=RuntimeError("divergence probe exploded"),
            ),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001"}
            result = await _check_migrations()
        # FAR-925: a crashed guard returns degraded, not ok — the check
        # could not run, so the result must not read as "clean".
        assert result.status == "degraded"
        assert result.detail is not None
        assert "could not run" in result.detail.lower()


class _FakeGitHubResponse:
    """Minimal httpx.Response double for the deploy-run lookup."""

    def __init__(self, payload: dict | None = None, raise_exc: Exception | None = None) -> None:
        self._payload = payload or {}
        self._raise_exc = raise_exc

    def raise_for_status(self) -> None:
        if self._raise_exc is not None:
            raise self._raise_exc

    def json(self) -> dict:
        return self._payload


class _FakeGitHubClient:
    """Records requests and exposes the async-close contract the route uses."""

    def __init__(self, response: _FakeGitHubResponse) -> None:
        self._response = response
        self.requests: list[dict] = []
        self.closed = False

    async def get(self, path: str, *, params: dict | None = None, headers: dict | None = None) -> _FakeGitHubResponse:
        self.requests.append({"path": path, "params": params, "headers": headers})
        return self._response

    async def aclose(self) -> None:
        self.closed = True


class TestFetchLatestDeployRunUrl:
    """FAR-2156: readiness divergence details link the latest deploy run.

    The review gate requires every branch of the fetch (no token, HTTP error,
    empty runs, success + cache, TTL expiry, negative cache) to be exercised.
    """

    @staticmethod
    def _settings(monkeypatch: pytest.MonkeyPatch, **updates: object) -> Settings:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.delenv("GITHUB_REVIEWBOT_PAT", raising=False)
        return _make_settings().model_copy(update=updates)

    async def test_uses_path_based_workflow_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": "https://github.com/o/r/actions/runs/42"}]}))
        factory = AsyncMock(return_value=client)
        with patch("farna.api.routes.health.pinned_async_client", factory):
            url = await _fetch_latest_deploy_run_url(settings)

        assert url == "https://github.com/o/r/actions/runs/42"
        # The review blocker: the workflow must be in the PATH, not a query
        # param GitHub silently ignores.
        assert client.requests[0]["path"] == "/repos/farnalabs/farna-control/actions/workflows/deploy.yml/runs"
        assert client.requests[0]["params"] == {"per_page": 1}
        assert client.requests[0]["headers"]["Authorization"] == "Bearer test-token"
        assert client.closed
        assert factory.await_args.kwargs["base_url"] == "https://api.github.com"
        assert factory.await_args.kwargs["timeout"] == 2.0

    async def test_falls_back_to_get_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": "https://github.com/o/r/actions/runs/1"}]}))
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.pinned_async_client", AsyncMock(return_value=client)),
        ):
            url = await _fetch_latest_deploy_run_url()

        assert url == "https://github.com/o/r/actions/runs/1"

    async def test_success_is_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": "https://github.com/o/r/actions/runs/7"}]}))
        factory = AsyncMock(return_value=client)
        with patch("farna.api.routes.health.pinned_async_client", factory):
            first = await _fetch_latest_deploy_run_url(settings)
            second = await _fetch_latest_deploy_run_url(settings)

        assert first == "https://github.com/o/r/actions/runs/7"
        assert second == first
        factory.assert_awaited_once()

    async def test_expired_cache_refetches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.routes import health as health_mod

        settings = self._settings(monkeypatch)
        health_mod._DEPLOY_RUN_URL_CACHE = ("https://stale", time.time() - 301)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": "https://github.com/o/r/actions/runs/9"}]}))
        factory = AsyncMock(return_value=client)
        with patch("farna.api.routes.health.pinned_async_client", factory):
            url = await _fetch_latest_deploy_run_url(settings)

        assert url == "https://github.com/o/r/actions/runs/9"
        factory.assert_awaited_once()

    async def test_http_error_is_cached_negatively(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse(raise_exc=RuntimeError("502 Bad Gateway")))
        factory = AsyncMock(return_value=client)
        with patch("farna.api.routes.health.pinned_async_client", factory):
            first = await _fetch_latest_deploy_run_url(settings)
            second = await _fetch_latest_deploy_run_url(settings)

        assert first is None
        assert second is None
        factory.assert_awaited_once()
        assert client.closed

    async def test_empty_runs_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": []}))
        with patch("farna.api.routes.health.pinned_async_client", AsyncMock(return_value=client)):
            assert await _fetch_latest_deploy_run_url(settings) is None

    async def test_non_string_html_url_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": 123}]}))
        with patch("farna.api.routes.health.pinned_async_client", AsyncMock(return_value=client)):
            assert await _fetch_latest_deploy_run_url(settings) is None

    async def test_empty_html_url_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        client = _FakeGitHubClient(_FakeGitHubResponse({"workflow_runs": [{"html_url": ""}]}))
        with patch("farna.api.routes.health.pinned_async_client", AsyncMock(return_value=client)):
            assert await _fetch_latest_deploy_run_url(settings) is None

    async def test_no_token_skips_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_REVIEWBOT_PAT", raising=False)
        factory = AsyncMock()
        with patch("farna.api.routes.health.pinned_async_client", factory):
            assert await _fetch_latest_deploy_run_url(_make_settings()) is None
        factory.assert_not_awaited()

    async def test_empty_repo_disables_lookup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        factory = AsyncMock()
        settings = _make_settings().model_copy(update={"deploy_run_repo": "  "})
        with patch("farna.api.routes.health.pinned_async_client", factory):
            assert await _fetch_latest_deploy_run_url(settings) is None
        factory.assert_not_awaited()

    async def test_client_construction_failure_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = self._settings(monkeypatch)
        with patch(
            "farna.api.routes.health.pinned_async_client",
            AsyncMock(side_effect=RuntimeError("pin failed")),
        ):
            assert await _fetch_latest_deploy_run_url(settings) is None

    async def test_divergence_detail_includes_deploy_url(self) -> None:
        settings = _make_settings()
        diverged = DivergenceCheckResult(
            diverged=True,
            db_revisions={"0001", "0099"},
            repo_revisions={"0001"},
            orphaned_revisions={"0099"},
            detail="diverged",
        )
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_FakeMigrationEngine(["0001", "0099"]),
            ),
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch("farna.api.routes.health.check_migration_divergence", return_value=diverged),
            patch(
                "farna.api.routes.health._fetch_latest_deploy_run_url",
                AsyncMock(return_value="https://github.com/o/r/actions/runs/77"),
            ),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001"}
            result = await _check_migrations()

        assert result.detail is not None
        assert "latest deploy: https://github.com/o/r/actions/runs/77" in result.detail

    async def test_divergence_detail_omits_deploy_url_when_unavailable(self) -> None:
        settings = _make_settings()
        diverged = DivergenceCheckResult(
            diverged=True,
            db_revisions={"0001", "0099"},
            repo_revisions={"0001"},
            orphaned_revisions={"0099"},
            detail="diverged",
        )
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_FakeMigrationEngine(["0001", "0099"]),
            ),
            patch("farna.api.routes.health.ScriptDirectory") as script_cls,
            patch("farna.api.routes.health.check_migration_divergence", return_value=diverged),
            patch("farna.api.routes.health._fetch_latest_deploy_run_url", AsyncMock(return_value=None)),
        ):
            script_cls.from_config.return_value.get_heads.return_value = {"0001"}
            result = await _check_migrations()

        assert result.detail is not None
        assert "DIVERGENCE" in result.detail
        assert "latest deploy:" not in result.detail


class _FakeInfoRedis:
    """Fake redis exposing only INFO (server) for the restart-grace helper."""

    def __init__(self, info: Any = None, *, fail: bool = False) -> None:
        self._info = info
        self._fail = fail

    async def info(self, _section: str) -> Any:
        if self._fail:
            raise RuntimeError("redis down")
        return self._info

    async def aclose(self) -> None:
        return None


class TestRedisRestartGrace:
    """FAR-3491: Redis's own uptime gates the store-restart grace window."""

    async def _uptime(self, fake: _FakeInfoRedis) -> float | None:
        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
        ):
            return await _redis_uptime_seconds(_make_settings())

    async def test_uptime_seconds_returned(self) -> None:
        assert await self._uptime(_FakeInfoRedis({"uptime_in_seconds": 7})) == 7.0

    async def test_uptime_returns_none_on_read_failure(self) -> None:
        assert await self._uptime(_FakeInfoRedis(fail=True)) is None

    async def test_uptime_propagates_cancellation(self) -> None:
        class _CancellingRedis(_FakeInfoRedis):
            async def info(self, _section: str) -> Any:
                raise asyncio.CancelledError

        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=_CancellingRedis()),
            pytest.raises(asyncio.CancelledError),
        ):
            await _redis_uptime_seconds(_make_settings())

    async def test_uptime_returns_none_on_unusable_payload(self) -> None:
        assert await self._uptime(_FakeInfoRedis("not-a-dict")) is None
        assert await self._uptime(_FakeInfoRedis({})) is None
        assert await self._uptime(_FakeInfoRedis({"uptime_in_seconds": "nope"})) is None

    async def test_within_grace_true_only_below_the_threshold(self) -> None:
        with patch("farna.api.routes.health._redis_uptime_seconds", AsyncMock(return_value=5.0)):
            assert await _redis_within_restart_grace(_make_settings()) is True
        with patch(
            "farna.api.routes.health._redis_uptime_seconds",
            AsyncMock(return_value=float(health_mod._REDIS_RESTART_GRACE_SECONDS)),
        ):
            assert await _redis_within_restart_grace(_make_settings()) is False
        with patch("farna.api.routes.health._redis_uptime_seconds", AsyncMock(return_value=None)):
            assert await _redis_within_restart_grace(_make_settings()) is False


class _FakeStatsRedis:
    """Fake redis client exposing zrangebyscore/mget over an in-memory zset.

    Scores are milliseconds, matching SAQ 0.26.4 (``saq.utils.now()``).
    """

    def __init__(self, stats: dict[str, int], blobs: dict[str, str]) -> None:
        self._stats = stats
        self._blobs = blobs

    async def zrangebyscore(self, _key: str, min_score: int, max_score: str) -> list[bytes]:
        out = []
        for member, score in self._stats.items():
            if score >= min_score and (max_score == "+inf" or score <= max_score):
                out.append(member.encode())
        return out

    async def mget(self, members: list[bytes]) -> list[bytes | None]:
        return [self._blobs.get(m.decode()).encode() if m.decode() in self._blobs else None for m in members]

    async def aclose(self) -> None:
        return None


class _PerQueueFakeStatsRedis(_FakeStatsRedis):
    """Fake redis that serves per-queue stats (worker_info hashes keyed by the
    ``saq:{queue}:stats`` zset), so ``_check_saq_workers`` can use the REAL
    ``_live_worker_hostnames`` against multiple queues."""

    async def zrangebyscore(self, key: str, min_score: int, max_score: str) -> list[bytes]:
        prefix = f"saq:{key.split(':')[1]}:stats:"
        out = []
        for member, score in self._stats.items():
            if member.startswith(prefix) and score >= min_score and (max_score == "+inf" or score <= max_score):
                out.append(member.encode())
        return out


def _worker_blob(hostname: str) -> str:
    return json.dumps({"metadata": {"hostname": hostname}})


@pytest.fixture(autouse=True)
def reset_stale_probes() -> Generator[None, None, None]:
    """Reset both fleet-gate probe counters AND skip the boot grace window.

    Autouse (ADR 043): every test in this module starts from a clean gate
    state, and ``_START_TIME`` is pushed an hour into the past so the 120s
    fleet boot grace never masks a failure a test intends to exercise. Tests
    that DO want the boot grace re-patch ``_START_TIME`` locally (inner patch
    wins while active).
    """
    import farna.api.routes.health as health_mod

    health_mod._consecutive_stale_probes = 0
    health_mod._consecutive_cron_stale_probes = 0
    health_mod._undeterminable_store_since = None
    start_time_patch = patch.object(health_mod, "_START_TIME", datetime.now(UTC) - timedelta(hours=1))
    start_time_patch.start()
    yield
    start_time_patch.stop()
    health_mod._consecutive_stale_probes = 0
    health_mod._consecutive_cron_stale_probes = 0
    health_mod._undeterminable_store_since = None


class TestConfiguredQueues:
    def test_system_queue_derived_with_prefix(self) -> None:
        settings = _make_settings().model_copy(update={"saq_runs_queue": "staging-runs"})
        with patch("farna.api.routes.health.get_settings", return_value=settings):
            assert health_mod._configured_queues() == ["staging-runs", "staging-system"]

    def test_system_queue_falls_back_when_runs_not_in_name(self) -> None:
        settings = _make_settings().model_copy(update={"saq_runs_queue": "pipeline"})
        with patch("farna.api.routes.health.get_settings", return_value=settings):
            assert health_mod._configured_queues() == ["pipeline", "system"]


class TestLiveWorkerHostnamesMsScores:
    """SAQ stats zset scores are milliseconds — the liveness filter must compare in ms."""

    async def _call(self, stats: dict[str, int], blobs: dict[str, str], now_ms: int) -> set[str]:
        settings = _make_settings()
        fake = _FakeStatsRedis(stats, blobs)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=now_ms / 1000),
        ):
            return await _live_worker_hostnames("runs")

    async def test_fresh_included_stale_excluded_same_ms(self) -> None:
        now_ms = 1_700_000_000_000
        stats = {
            "saq:runs:stats:fresh": now_ms + 90_000,
            "saq:runs:stats:stale": now_ms - 1_000,
            "saq:runs:stats:boundary": now_ms,
        }
        blobs = {
            "saq:runs:stats:fresh": _worker_blob("machine-a"),
            "saq:runs:stats:stale": _worker_blob("machine-b"),
            "saq:runs:stats:boundary": _worker_blob("machine-c"),
        }
        hosts = await self._call(stats, blobs, now_ms)
        # boundary (score == now_ms) is live; stale (now_ms - 1s) is excluded.
        assert hosts == {"machine-a", "machine-c"}

    async def test_crossing_second_boundary(self) -> None:
        # now_ms lands on a fractional second boundary: scores 1ms apart on
        # either side of the comparison point must be correctly split.
        now_ms = int(1_700_000_000.999 * 1000)
        stats = {
            "saq:runs:stats:just_before": now_ms - 1,
            "saq:runs:stats:just_after": now_ms + 1,
        }
        blobs = {
            "saq:runs:stats:just_before": _worker_blob("machine-stale"),
            "saq:runs:stats:just_after": _worker_blob("machine-fresh"),
        }
        hosts = await self._call(stats, blobs, now_ms)
        assert hosts == {"machine-fresh"}


class TestCheckSaqWorkersPerQueue:
    async def _run(
        self,
        live_by_queue: dict[str, set[str]],
        *,
        saq_hard_gate: bool = True,
    ) -> CheckResult:
        settings = _make_settings().model_copy(update={"saq_hard_gate": saq_hard_gate})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames") as live,
        ):

            async def _live_side_effect(qname: str, *_args: Any) -> set[str]:
                return live_by_queue.get(qname, set())

            live.side_effect = _live_side_effect
            return await _check_saq_workers()

    async def _run_read_error(self, *, saq_hard_gate: bool = True) -> CheckResult:
        """One probe where EVERY queue read fails (undeterminable, ADR 043)."""
        settings = _make_settings().model_copy(update={"saq_hard_gate": saq_hard_gate})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", side_effect=RuntimeError("redis down")),
        ):
            return await _check_saq_workers()

    async def test_live_on_both_queues_ok(self, reset_stale_probes: None) -> None:
        result = await self._run({"runs": {"machine-a"}, "system": {"machine-a"}})
        assert result.status == "ok"

    async def test_dead_runs_worker_not_masked_by_live_system(self, reset_stale_probes: None) -> None:
        # runs confirmed-empty, system live — the gate must surface runs
        # (degraded during probe grace, ADR 043), never mask it behind the
        # live sibling.
        result = await self._run({"runs": set(), "system": {"machine-a"}})
        assert result.status == "degraded"
        assert "runs" in result.detail

    async def test_dead_system_worker_not_masked_by_live_runs(self, reset_stale_probes: None) -> None:
        result = await self._run({"runs": {"machine-a"}, "system": set()})
        assert result.status == "degraded"
        assert "system" in result.detail

    async def test_missing_system_queue_stays_degraded_never_unavailable(self, reset_stale_probes: None) -> None:
        """FAR-3507: a missing system-queue worker is background-plane liveness
        — degraded (HTTP 200) across any number of probes, never unavailable."""
        import farna.api.routes.health as health_mod

        results = [await self._run({"runs": {"machine-a"}, "system": set()}) for _ in range(5)]
        assert [r.status for r in results] == ["degraded"] * 5
        assert "system" in results[-1].detail
        assert "advisory" in results[-1].detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_system_queue_read_failure_is_advisory(self, reset_stale_probes: None) -> None:
        """FAR-3507: an unreadable system queue with a healthy runs queue is
        advisory degraded — never escalates to unavailable."""

        async def _mixed(qname: str, *_args: Any) -> set[str]:
            if qname == "system":
                raise RuntimeError("redis down for system")
            return {"machine-a"}

        settings = _make_settings()
        results: list[CheckResult] = []
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", side_effect=_mixed),
        ):
            for _ in range(5):
                results.append(await _check_saq_workers())
        assert [r.status for r in results] == ["degraded"] * 5
        assert "system" in results[-1].detail
        assert "advisory" in results[-1].detail

    async def test_missing_system_queue_in_boot_grace_reports_ok(self, reset_stale_probes: None) -> None:
        """A missing system queue inside the boot grace reports ok and does not
        advance the gating counter — the advisory branch shares the grace."""
        import farna.api.routes.health as health_mod

        with patch.object(health_mod, "_START_TIME", datetime.now(UTC)):
            result = await self._run({"runs": {"machine-a"}, "system": set()})
        assert result.status == "ok"
        assert "boot grace" in result.detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_live_runs_queue_resets_counter_after_system_advisory(self, reset_stale_probes: None) -> None:
        """The gating queue's probe counter resets when runs is healthy even
        while the system queue stays missing, so the next runs outage starts
        its grace tier from 1/4."""
        import farna.api.routes.health as health_mod

        for _ in range(3):
            await self._run({"runs": set(), "system": {"machine-a"}})
        assert health_mod._consecutive_stale_probes == 3
        await self._run({"runs": {"machine-a"}, "system": set()})
        assert health_mod._consecutive_stale_probes == 0
        next_result = await self._run({"runs": set(), "system": {"machine-a"}})
        assert next_result.status == "degraded"
        assert "(1/4 probes)" in next_result.detail

    async def test_workers_on_other_node_yield_ready(self, reset_stale_probes: None) -> None:
        """FAR-1158 / ADR 043 (required test): workers on a DIFFERENT node
        than the backend still yield Ready — readiness is deployment-scoped,
        so ANY live worker on each queue covers it, wherever it runs."""
        result = await self._run({"runs": {"worker-node-2"}, "system": {"worker-node-3"}})
        assert result.status == "ok"
        assert "fleet" in result.detail

    async def test_dead_queue_escalates_to_unavailable(self, reset_stale_probes: None) -> None:
        """FAR-1158 (required test): a genuinely dead queue fails CLOSED —
        degraded through the probe-grace tier, then unavailable at the limit
        (SAQ_HARD_GATE=true), while its live sibling never masks it."""
        statuses = [await self._run({"runs": set(), "system": {"machine-b"}}) for _ in range(4)]
        assert [r.status for r in statuses] == ["degraded", "degraded", "degraded", "unavailable"]
        assert "runs" in statuses[-1].detail

    async def test_undeterminable_degrades_then_escalates_only_after_sustained_outage(self, reset_stale_probes: None) -> None:
        """FAR-3491: an unreadable store is undeterminable — degraded
        (non-gating) and never advancing the confirmed-empty probe counter for
        a brief shared-store blip; it escalates to unavailable only once the
        store outage has been sustained (ADR 043 bounded fail-open)."""
        import farna.api.routes.health as health_mod

        results = [await self._run_read_error() for _ in range(5)]
        assert [r.status for r in results] == ["degraded"] * 5
        assert "undeterminable" in results[-1].detail
        assert "does not gate API readiness" in results[-1].detail
        assert health_mod._consecutive_stale_probes == 0
        assert health_mod._undeterminable_store_since is not None

        health_mod._undeterminable_store_since = time.monotonic() - health_mod._UNDETERMINABLE_STORE_OUTAGE_SECONDS - 1
        sustained = await self._run_read_error()
        assert sustained.status == "unavailable"
        assert sustained.detail is not None
        assert "sustained shared-store outage" in sustained.detail

    async def test_a_successful_read_resets_the_undeterminable_store_outage_timer(self, reset_stale_probes: None) -> None:
        """FAR-3491: a readable store ends the undeterminable outage, so a
        later blip starts its sustained window from zero."""
        import farna.api.routes.health as health_mod

        await self._run_read_error()
        assert health_mod._undeterminable_store_since is not None
        live = await self._run({"runs": {"machine-a"}, "system": {"machine-a"}})
        assert live.status == "ok"
        assert health_mod._undeterminable_store_since is None

    async def test_undeterminable_does_not_touch_the_confirmed_empty_counter(self, reset_stale_probes: None) -> None:
        """FAR-3491: confirmed-empty still gates after its grace tier, and a
        read-error probe neither advances nor resets that counter — the
        confirmed-empty evidence survives a transient store blip."""
        import farna.api.routes.health as health_mod

        for _ in range(2):
            assert (await self._run({"runs": set(), "system": set()})).status == "degraded"
        assert health_mod._consecutive_stale_probes == 2

        error = await self._run_read_error()
        assert error.status == "degraded"
        assert health_mod._consecutive_stale_probes == 2

        third = await self._run({"runs": set(), "system": set()})
        assert third.status == "degraded"
        assert "(3/4 probes)" in third.detail
        fourth = await self._run({"runs": set(), "system": set()})
        assert fourth.status == "unavailable"

    async def test_confirmed_empty_inside_redis_restart_grace_degrades_without_gating(self, reset_stale_probes: None) -> None:
        """FAR-3491: right after a Redis restart the volatile worker heartbeat
        keys may not have re-registered yet — a confirmed-empty read inside the
        store-restart grace is degraded and never advances the gating counter."""
        import farna.api.routes.health as health_mod

        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", AsyncMock(return_value=set())),
            patch("farna.api.routes.health._redis_within_restart_grace", AsyncMock(return_value=True)),
        ):
            results = [await _check_fleet_saq_workers() for _ in range(5)]
        assert [r.status for r in results] == ["degraded"] * 5
        assert "Redis restarted" in results[-1].detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_undeterminable_in_boot_grace_reports_ok_without_counter(self, reset_stale_probes: None) -> None:
        """An undeterminable read inside the boot grace is ok and never
        advances the gating counter, matching the confirmed-empty boot grace."""
        import farna.api.routes.health as health_mod

        with patch.object(health_mod, "_START_TIME", datetime.now(UTC)):
            result = await self._run_read_error()
        assert result.status == "ok"
        assert result.detail is not None
        assert "boot grace" in result.detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_undeterminable_in_boot_grace_clears_the_outage_timer(self, reset_stale_probes: None) -> None:
        """FAR-3491 follow-up: an undeterminable read inside the boot grace is
        not part of a sustained-outage window, so it clears any stale timer and
        the first post-grace failure starts a fresh window."""
        import farna.api.routes.health as health_mod

        health_mod._undeterminable_store_since = time.monotonic() - health_mod._UNDETERMINABLE_STORE_OUTAGE_SECONDS - 1
        with patch.object(health_mod, "_START_TIME", datetime.now(UTC)):
            result = await self._run_read_error()
        assert result.status == "ok"
        assert result.detail is not None
        assert "boot grace" in result.detail
        assert health_mod._undeterminable_store_since is None
        post_grace = await self._run_read_error()
        assert post_grace.status == "degraded"

    async def test_hard_gate_false_undeterminable_clears_the_outage_timer(self, reset_stale_probes: None) -> None:
        """FAR-3491 follow-up: SAQ_HARD_GATE=false is alert-only, so it resets
        the sustained-outage timer; re-enabling the hard gate starts a fresh
        window instead of escalating from the stale start."""
        import farna.api.routes.health as health_mod

        health_mod._undeterminable_store_since = time.monotonic() - health_mod._UNDETERMINABLE_STORE_OUTAGE_SECONDS - 1
        relaxed = await self._run_read_error(saq_hard_gate=False)
        assert relaxed.status == "ok"
        assert relaxed.detail is not None
        assert "SAQ_HARD_GATE=false" in relaxed.detail
        assert health_mod._undeterminable_store_since is None
        gated = await self._run_read_error(saq_hard_gate=True)
        assert gated.status == "degraded"

    async def test_redis_restart_grace_resets_a_partial_confirmed_empty_streak(self, reset_stale_probes: None) -> None:
        """FAR-3491 follow-up: a partial confirmed-empty streak from before a
        Redis restart must not escalate the first probe after the restart
        grace ends."""
        import farna.api.routes.health as health_mod

        settings = _make_settings()
        grace = AsyncMock(return_value=False)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", AsyncMock(return_value=set())),
            patch("farna.api.routes.health._redis_within_restart_grace", grace),
        ):
            pre_restart = [await _check_fleet_saq_workers() for _ in range(3)]
            assert [r.status for r in pre_restart] == ["degraded", "degraded", "degraded"]
            assert health_mod._consecutive_stale_probes == 3
            grace.return_value = True
            during_grace = await _check_fleet_saq_workers()
            assert during_grace.status == "degraded"
            assert during_grace.detail is not None
            assert "Redis restarted" in during_grace.detail
            assert health_mod._consecutive_stale_probes == 0
            grace.return_value = False
            post_grace = await _check_fleet_saq_workers()
        assert post_grace.status == "degraded"
        assert post_grace.detail is not None
        assert "(1/4 probes)" in post_grace.detail
        assert health_mod._consecutive_stale_probes == 1

    async def test_confirmed_empty_inside_redis_restart_grace_hard_gate_false_is_alert_only(self, reset_stale_probes: None) -> None:
        """SAQ_HARD_GATE=false keeps its alert-only relaxation inside the
        Redis store-restart grace (ok + warning, never a 503)."""
        import farna.api.routes.health as health_mod

        settings = _make_settings().model_copy(update={"saq_hard_gate": False})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", AsyncMock(return_value=set())),
            patch("farna.api.routes.health._redis_within_restart_grace", AsyncMock(return_value=True)),
        ):
            result = await _check_fleet_saq_workers()
        assert result.status == "ok"
        assert result.detail is not None
        assert "SAQ_HARD_GATE=false" in result.detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_confirmed_empty_outside_redis_restart_grace_still_escalates(self, reset_stale_probes: None) -> None:
        """The store-restart grace is bounded: once Redis has been up past the
        grace window an empty read is the normal confirmed-empty gate."""
        import farna.api.routes.health as health_mod

        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", AsyncMock(return_value=set())),
            patch("farna.api.routes.health._redis_within_restart_grace", AsyncMock(return_value=False)),
        ):
            results = [await _check_fleet_saq_workers() for _ in range(4)]
        assert [r.status for r in results] == ["degraded", "degraded", "degraded", "unavailable"]
        assert results[-1].detail is not None
        assert "no live saq workers" in results[-1].detail
        assert health_mod._consecutive_stale_probes == 4

    async def test_confirmed_empty_beats_sibling_read_failure(self, reset_stale_probes: None) -> None:
        """Aggregation precedence (ADR 043): a confirmed-empty queue forces
        the failed-closed path even when a sibling queue's read failed — the
        classification must stay confirmed-empty, not degrade into
        undeterminable-only."""

        async def _mixed(qname: str, *_args: Any) -> set[str]:
            if qname == "runs":
                return set()
            raise RuntimeError("redis down for system")

        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", side_effect=_mixed),
        ):
            result = await _check_saq_workers()
        assert result.status == "degraded"
        assert "no live saq workers" in result.detail
        assert "undeterminable" not in result.detail

    async def test_boot_grace_reports_ok_without_advancing_counter(self, reset_stale_probes: None) -> None:
        """Both fleet gates get boot grace (ADR 043): inside the 120s window a
        dead deployment reports ok AND the probe counter does not advance —
        the first post-grace probe is 1/4, not 5/4."""
        import farna.api.routes.health as health_mod

        with patch.object(health_mod, "_START_TIME", datetime.now(UTC)):
            result = await self._run({"runs": set(), "system": set()})
        assert result.status == "ok"
        assert "boot grace" in result.detail
        assert health_mod._consecutive_stale_probes == 0

    async def test_stale_four_probes_unavailable_when_gated(self, reset_stale_probes: None) -> None:
        result: CheckResult | None = None
        for _ in range(4):
            result = await self._run({"runs": set(), "system": set()})
        assert result is not None
        assert result.status == "unavailable"

    async def test_hard_gate_false_staleness_alert_only(self, reset_stale_probes: None) -> None:
        result = await self._run({"runs": set(), "system": set()}, saq_hard_gate=False)
        assert result.status == "ok"

    async def test_hard_gate_false_undeterminable_alert_only(self, reset_stale_probes: None) -> None:
        """SAQ_HARD_GATE=false relaxes BOTH outcomes to alert-only (ADR 043):
        a sustained read failure never gates readiness, only logs."""
        result = await self._run_read_error(saq_hard_gate=False)
        assert result.status == "ok"
        assert "SAQ_HARD_GATE=false" in result.detail

    async def test_configured_queues_failure_is_undeterminable(self, reset_stale_probes: None) -> None:
        """Resolving the queue list can itself fail (bad config): readiness
        must not crash — the failed read is classified undeterminable, names
        the ``<queue-config>`` sentinel, and still escalates after the probe
        grace (even inside a Redis restart grace) because it is not a
        transient Redis read failure."""
        import farna.api.routes.health as health_mod

        settings = _make_settings()
        statuses: list[str] = []
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health._configured_queues",
                side_effect=RuntimeError("queue config exploded"),
            ),
            patch("farna.api.routes.health._redis_within_restart_grace", AsyncMock(return_value=True)),
        ):
            for _ in range(3):
                statuses.append((await _check_saq_workers()).status)
            result = await _check_saq_workers()
        assert statuses == ["degraded", "degraded", "degraded"]
        assert result.status == "unavailable"
        assert "undeterminable" in result.detail
        assert "<queue-config>" in result.detail
        assert health_mod._consecutive_stale_probes == 4

    async def test_cancelled_queue_read_propagates(self, reset_stale_probes: None) -> None:
        """Cancellation is never swallowed (ADR 043): an in-flight queue read
        cancelled during shutdown must propagate, NOT be counted as a failed
        probe that would gate readiness."""
        import farna.api.routes.health as health_mod

        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs"])),
            patch(
                "farna.api.routes.health._live_worker_hostnames",
                side_effect=asyncio.CancelledError(),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await _check_saq_workers()
        assert health_mod._consecutive_stale_probes == 0


class TestCheckSaqWorkersEndToEnd:
    """_check_saq_workers through the REAL _live_worker_hostnames (fake Redis)
    — the ok → degraded → unavailable transition is covered without patching
    the mechanism. Uses fake worker_info hashes with millisecond scores."""

    NOW_MS = 1_700_000_000_000

    async def _call(
        self,
        stats: dict[str, int],
        blobs: dict[str, str],
    ) -> CheckResult:
        settings = _make_settings().model_copy(update={"saq_hard_gate": True})
        fake = _PerQueueFakeStatsRedis(stats, blobs)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=self.NOW_MS / 1000),
        ):
            return await _check_saq_workers()

    async def test_ok_then_degraded_then_unavailable(self, reset_stale_probes: None) -> None:
        # Worker live on both queues (score in the future = within the 90s TTL).
        live_stats = {
            "saq:runs:stats:w1": self.NOW_MS + 90_000,
            "saq:system:stats:w1": self.NOW_MS + 90_000,
        }
        live_blobs = {
            "saq:runs:stats:w1": _worker_blob("machine-a"),
            "saq:system:stats:w1": _worker_blob("machine-a"),
        }
        # Worker gone -> stale on BOTH queues.
        stale_stats: dict[str, int] = {}
        stale_blobs: dict[str, str] = {}

        ok = await self._call(live_stats, live_blobs)
        assert ok.status == "ok"

        statuses: list[str] = []
        for _ in range(4):
            result = await self._call(stale_stats, stale_blobs)
            statuses.append(result.status)
        # stale -> degraded (x3) -> unavailable after the 4th stale probe.
        assert statuses == ["degraded", "degraded", "degraded", "unavailable"]
        assert "no live saq workers" in result.detail

    async def test_workers_on_other_hostnames_end_to_end(self, reset_stale_probes: None) -> None:
        """FAR-1158 (required test, real decoder): the live workers carry
        hostnames the backend could never match machine-scoped (other nodes)
        — readiness is still ok, proving the co-location requirement is gone
        end-to-end through the real _live_worker_hostnames path."""
        stats = {
            "saq:runs:stats:w1": self.NOW_MS + 90_000,
            "saq:system:stats:w2": self.NOW_MS + 90_000,
        }
        blobs = {
            "saq:runs:stats:w1": _worker_blob("modulo-saq-runner-node-2-abc"),
            "saq:system:stats:w2": _worker_blob("modulo-saq-system-node-3-def"),
        }
        result = await self._call(stats, blobs)
        assert result.status == "ok"
        assert "fleet" in result.detail

    async def test_stale_on_one_queue_degraded_not_unavailable_yet(self, reset_stale_probes: None) -> None:
        # runs live; system worker dead -> confirmed-empty on system -> degraded, never ok.
        stats = {
            "saq:runs:stats:w1": self.NOW_MS + 90_000,
            "saq:system:stats:w1": self.NOW_MS - 1_000,  # stale -> excluded
        }
        blobs = {
            "saq:runs:stats:w1": _worker_blob("machine-a"),
            "saq:system:stats:w1": _worker_blob("machine-a"),
        }
        result = await self._call(stats, blobs)
        assert result.status == "degraded"
        assert "system" in result.detail


class TestCheckFleetSaqWorkers:
    """Deployment-scoped fleet SAQ gate — the sole readiness semantics (ADR 043).

    ``_check_fleet_saq_workers`` and ``_check_saq_workers`` are ONE path now;
    these tests exercise the shared implementation directly.
    """

    async def _run(self, live_by_queue: dict[str, set[str]], *, saq_hard_gate: bool = True) -> CheckResult:
        settings = _make_settings().model_copy(update={"saq_hard_gate": saq_hard_gate})
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames") as live,
        ):

            async def _live_side_effect(qname: str, *_args: Any) -> set[str]:
                return live_by_queue.get(qname, set())

            live.side_effect = _live_side_effect
            return await _check_fleet_saq_workers()

    async def test_any_live_worker_on_each_queue_ok(self, reset_stale_probes: None) -> None:
        # A worker anywhere in the deployment covers readiness — no
        # co-location with this backend required (FAR-1158).
        result = await self._run({"runs": {"machine-b"}, "system": {"machine-b"}})
        assert result.status == "ok"
        assert "fleet" in result.detail

    async def test_no_worker_on_one_queue_escalates_to_unavailable(self, reset_stale_probes: None) -> None:
        # probe grace: degraded first, unavailable at the limit (ADR 043 —
        # the fleet gate now HAS a probe tier, unlike the old fail-closed
        # instant 503).
        first = await self._run({"runs": set(), "system": {"machine-b"}})
        assert first.status == "degraded"
        assert "runs" in first.detail
        statuses = [(await self._run({"runs": set(), "system": {"machine-b"}})).status for _ in range(3)]
        assert statuses == ["degraded", "degraded", "unavailable"]

    async def test_no_worker_anywhere_escalates_to_unavailable(self, reset_stale_probes: None) -> None:
        statuses = [(await self._run({"runs": set(), "system": set()})).status for _ in range(4)]
        assert statuses == ["degraded", "degraded", "degraded", "unavailable"]

    async def test_hard_gate_false_alert_only(self, reset_stale_probes: None) -> None:
        result = await self._run({"runs": set(), "system": set()}, saq_hard_gate=False)
        assert result.status == "ok"

    async def test_redis_read_error_fails_open_then_escalates(self, reset_stale_probes: None) -> None:
        """Bounded fail-open (ADR 043): a Redis read failure is NOT
        confirmed-empty — it reports degraded (non-gating) on the first probe
        (the old docstring's fail-open claim, now true), and a SUSTAINED
        failure escalates to unavailable after the grace tier instead of
        staying open forever."""
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch(
                "farna.api.routes.health._live_worker_hostnames",
                side_effect=RuntimeError("redis down"),
            ),
        ):
            first = await _check_fleet_saq_workers()
        assert first.status == "degraded"
        assert "undeterminable" in first.detail


class TestCheckSaqWorkersProcessGroup:
    """FLY_PROCESS_GROUP no longer routes anything (ADR 043 / FAR-1158).

    The machine-scoped branch is deleted: every process-group value — unset,
    ``app``, or ``worker`` — takes the SAME deployment-scoped fleet path.
    These tests pin that the env var cannot resurrect machine-scoping.
    """

    async def _run_with_env(
        self,
        env: dict[str, str],
        live_by_queue: dict[str, set[str]],
    ) -> CheckResult:
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames") as live,
            patch.dict("os.environ", env, clear=False),
        ):

            async def _live_side_effect(qname: str, *_args: Any) -> set[str]:
                return live_by_queue.get(qname, set())

            live.side_effect = _live_side_effect
            return await _check_saq_workers()

    async def test_app_machine_takes_fleet_path(self, reset_stale_probes: None) -> None:
        # FLY_PROCESS_GROUP=app + a worker live on ANOTHER host -> ok (fleet).
        result = await self._run_with_env(
            {"FLY_MACHINE_ID": "app-1", "FLY_PROCESS_GROUP": "app"},
            {"runs": {"machine-b"}, "system": {"machine-b"}},
        )
        assert result.status == "ok"
        assert "fleet" in result.detail

    async def test_worker_machine_takes_fleet_path_too(self, reset_stale_probes: None) -> None:
        """FAR-1158 regression: FLY_PROCESS_GROUP=worker (the OLD trigger for
        the machine-scoped branch) + workers live only on ANOTHER host must
        still be ok — the machine-scoped path is deleted, not re-routed."""
        result = await self._run_with_env(
            {"FLY_MACHINE_ID": "machine-a", "FLY_PROCESS_GROUP": "worker"},
            {"runs": {"machine-b"}, "system": {"machine-b"}},
        )
        assert result.status == "ok"
        assert "fleet" in result.detail

    async def test_fleet_outage_unavailable_on_any_process_group(self, reset_stale_probes: None) -> None:
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health._configured_queues", MagicMock(return_value=["runs", "system"])),
            patch("farna.api.routes.health._live_worker_hostnames", return_value=set()),
            patch.dict("os.environ", {"FLY_MACHINE_ID": "app-1", "FLY_PROCESS_GROUP": "app"}, clear=False),
        ):
            statuses = [(await _check_saq_workers()).status for _ in range(4)]
        assert statuses == ["degraded", "degraded", "degraded", "unavailable"]


class _FakeHeartbeatRedis:
    """Fake redis client for ``saq:cron:heartbeat:fire_due_triggers:*`` reads.

    Exposes ``scan_iter`` (ADR 043: the fleet gate SCANs, never KEYS — a fake
    with only ``keys()`` would let a KEYS regression pass unnoticed).
    """

    def __init__(self, heartbeats: dict[str, str]) -> None:
        self._heartbeats = heartbeats

    async def scan_iter(self, match: str = "*", **_kwargs: object):
        prefix = match.rstrip("*")
        for key in self._heartbeats:
            if key.startswith(prefix):
                yield key.encode()

    async def get(self, key: bytes | str) -> bytes | None:
        decoded = key.decode() if isinstance(key, bytes) else key
        value = self._heartbeats.get(decoded)
        return value.encode() if value is not None else None

    async def aclose(self) -> None:
        return None


class TestCheckFleetSystemCrons:
    """Deployment-scoped fire_due_triggers cron liveness — the sole path (ADR 043).

    Uses ``scan_iter`` (never KEYS) and applies boot grace + probe grace to
    BOTH the confirmed-stale and the undeterminable outcomes.
    """

    NOW = 1_700_000_000.0

    async def _run(
        self,
        heartbeats: dict[str, str],
        *,
        saq_hard_gate: bool = True,
        now: float | None = None,
    ) -> CheckResult:
        settings = _make_settings().model_copy(update={"saq_hard_gate": saq_hard_gate})
        fake = _FakeHeartbeatRedis(heartbeats)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=self.NOW if now is None else now),
        ):
            return await _check_fleet_system_crons()

    async def test_fresh_heartbeat_on_any_machine_ok(self, reset_stale_probes: None) -> None:
        result = await self._run({"saq:cron:heartbeat:fire_due_triggers:machine-b": str(self.NOW - 30)})
        assert result.status == "ok"

    async def test_stale_heartbeat_degrades_never_unavailable(self, reset_stale_probes: None) -> None:
        """FAR-3507: confirmed-stale is background-plane liveness — it stays
        degraded (HTTP 200) across probes and never gates traffic readiness."""
        heartbeats = {"saq:cron:heartbeat:fire_due_triggers:machine-b": str(self.NOW - 121)}
        results = [await self._run(heartbeats) for _ in range(5)]
        assert [r.status for r in results] == ["degraded"] * 5
        assert "advisory" in results[-1].detail

    async def test_no_heartbeat_anywhere_degrades_never_unavailable(self, reset_stale_probes: None) -> None:
        results = [await self._run({}) for _ in range(5)]
        assert [r.status for r in results] == ["degraded"] * 5
        assert "advisory" in results[-1].detail

    async def test_boot_grace_reports_ok(self, reset_stale_probes: None) -> None:
        """Both fleet gates get boot grace (ADR 043): right after process
        start an absent fleet heartbeat reports ok, and the counter does not
        advance."""
        import farna.api.routes.health as health_mod

        with patch.object(health_mod, "_START_TIME", datetime.now(UTC)):
            result = await self._run({})
        assert result.status == "ok"
        assert "boot grace" in result.detail
        assert health_mod._consecutive_cron_stale_probes == 0

    async def test_hard_gate_false_alert_only(self, reset_stale_probes: None) -> None:
        result = await self._run(
            {"saq:cron:heartbeat:fire_due_triggers:machine-b": str(self.NOW - 121)},
            saq_hard_gate=False,
        )
        assert result.status == "ok"

    async def test_redis_read_error_degrades_never_unavailable(self, reset_stale_probes: None) -> None:
        """FAR-3507: an unreadable heartbeat store is undeterminable background
        liveness — degraded (non-gating), never unavailable/503."""
        settings = _make_settings()

        class _BrokenRedis:
            def scan_iter(self, _match: str = "*", **_kwargs: object):
                raise RuntimeError("redis down")

            async def aclose(self) -> None:
                return None

        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=_BrokenRedis()),
        ):
            results = [await _check_fleet_system_crons() for _ in range(4)]
        assert [r.status for r in results] == ["degraded"] * 4
        assert "undeterminable" in results[0].detail

    async def test_unparseable_heartbeat_counts_as_confirmed_stale(self, reset_stale_probes: None) -> None:
        """A corrupt heartbeat value is a READ SUCCESS with garbage — fail
        closed (confirmed-stale tier), never classify it as a read failure."""
        result = await self._run({"saq:cron:heartbeat:fire_due_triggers:machine-b": "not-a-float"})
        assert result.status == "degraded"
        assert "undeterminable" not in result.detail


class TestCheckSystemCronsProcessGroup:
    """FLY_PROCESS_GROUP no longer routes the cron watchdog (ADR 043 / FAR-1158).

    Every process-group value takes the SAME deployment-scoped fleet path.
    """

    NOW = 1_700_000_000.0

    async def test_app_machine_takes_fleet_path(self, reset_stale_probes: None) -> None:
        # Any machine's fresh scheduler covers readiness — no co-location.
        heartbeats = {"saq:cron:heartbeat:fire_due_triggers:machine-b": str(self.NOW - 30)}
        fake = _FakeHeartbeatRedis(heartbeats)
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=self.NOW),
            patch.dict("os.environ", {"FLY_MACHINE_ID": "app-1", "FLY_PROCESS_GROUP": "app"}, clear=False),
        ):
            result = await _check_system_crons()
        assert result.status == "ok"

    async def test_worker_machine_takes_fleet_path_too(self, reset_stale_probes: None) -> None:
        """FAR-1158 regression: FLY_PROCESS_GROUP=worker (the OLD trigger for
        the machine-scoped heartbeat lookup) with NO local heartbeat but a
        fresh one elsewhere must be ok — machine-scoping is deleted."""
        heartbeats = {"saq:cron:heartbeat:fire_due_triggers:machine-b": str(self.NOW - 30)}
        fake = _FakeHeartbeatRedis(heartbeats)
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=self.NOW),
            patch.dict("os.environ", {"FLY_MACHINE_ID": "machine-a", "FLY_PROCESS_GROUP": "worker"}, clear=False),
        ):
            result = await _check_system_crons()
        assert result.status == "ok"

    async def test_fleet_wide_cron_death_degrades_never_unavailable_on_any_process_group(self, reset_stale_probes: None) -> None:
        fake = _FakeHeartbeatRedis({})
        settings = _make_settings()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health.time.time", return_value=self.NOW),
            patch.dict("os.environ", {"FLY_MACHINE_ID": "machine-a", "FLY_PROCESS_GROUP": "worker"}, clear=False),
        ):
            statuses = [(await _check_system_crons()).status for _ in range(4)]
        assert statuses == ["degraded", "degraded", "degraded", "degraded"]


def _fake_migrations_engine(applied: list[str]) -> AsyncMock:
    """Fake engine whose ``connect()`` yields rows for the alembic_version query."""
    engine = AsyncMock()
    conn = AsyncMock()
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)
    rows = MagicMock()
    rows.fetchall.return_value = [(rev,) for rev in applied]
    conn.execute = AsyncMock(return_value=rows)
    engine.connect = lambda: conn
    return engine


class TestMigrationsDivergence:
    """FAR-872: the /healthz/ready migration check surfaces repo-vs-DB divergence.

    The health.py integration is the path that loses status and becomes
    ``degraded``; these tests fail without the health.py change.
    """

    async def test_divergence_surfaces_degraded_detail(self) -> None:
        from farna.db.migration_guard import DivergenceCheckResult

        settings = _make_settings()
        divergent = DivergenceCheckResult(
            diverged=True,
            db_revisions={"0001", "0000"},
            repo_revisions={"0001"},
            orphaned_revisions={"0000"},
            detail="Migration divergence detected: 0000",
        )
        script = MagicMock()
        script.get_heads.return_value = ["0001"]
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_fake_migrations_engine(["0001", "0000"]),
            ),
            patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script),
            patch("farna.api.routes.health.check_migration_divergence", return_value=divergent),
        ):
            result = await _check_migrations()
        assert result.status == "degraded"
        assert "DIVERGENCE" in result.detail
        assert "0000" in result.detail

    async def test_divergence_check_failure_is_logged_and_fail_open(self) -> None:
        settings = _make_settings()
        script = MagicMock()
        script.get_heads.return_value = ["0001"]
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_fake_migrations_engine(["0001"]),
            ),
            patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script),
            patch("farna.api.routes.health.check_migration_divergence", side_effect=RuntimeError("boom")),
            patch("farna.api.routes.health._log") as log,
        ):
            result = await _check_migrations()
        # FAR-925: a crashed guard returns degraded, not ok — the check
        # could not run, so the result must not read as "clean".
        assert result.status == "degraded"
        assert result.detail is not None
        assert "could not run" in result.detail.lower()
        log.exception.assert_called_once()


class TestEventLoopStallGuard:
    """FAR-1439: the ~2.4s event-loop stall on ``/healthz/ready``.

    Root cause: ``_check_migrations`` ran alembic's
    ``ScriptDirectory.from_config()`` + ``get_heads()`` — a synchronous
    parse/execute of every migration module — inline in the async probe on
    every readiness request, freezing the whole event loop for the parse's
    duration (measured: loop heartbeat lag == parse duration).  These tests
    pin both halves of the fix: the parse runs in a worker thread and is
    served from a process-wide cache afterwards, and a sync block on the
    loop surfaces on the advisory ``event_loop_lag`` check.
    """

    async def test_heads_parse_runs_in_worker_thread_not_on_event_loop(self) -> None:
        """``get_heads()`` must not execute on the event-loop thread.

        A regression to the inline synchronous parse runs it on exactly the
        thread the loop runs on, freezing every other readiness sub-check
        for the parse's duration (~2.4s in production).
        """
        _GET_HEADS_THREAD_IDS.clear()
        loop_thread = threading.get_ident()
        script = MagicMock()
        script.get_heads.side_effect = _recorded_get_heads
        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_fake_migrations_engine(["0001"]),
            ),
            patch(
                "farna.api.routes.health.check_migration_divergence",
                return_value=DivergenceCheckResult(
                    diverged=False,
                    db_revisions={"0001"},
                    repo_revisions={"0001"},
                    orphaned_revisions=set(),
                    detail="clean",
                ),
            ),
        ):
            result = await _check_migrations()
        assert result.status == "ok"
        assert _GET_HEADS_THREAD_IDS, "get_heads never ran — the probe did not parse the migration tree"
        assert _GET_HEADS_THREAD_IDS[0] != loop_thread, "get_heads() ran on the event-loop thread; the alembic parse must go through asyncio.to_thread so it can never block /healthz/ready (FAR-1439)"

    async def test_heads_parsed_once_then_served_from_process_cache(self) -> None:
        """Second and later probes must reuse the process-wide heads cache."""
        script = MagicMock()
        script.get_heads.return_value = {"0001"}
        clean = DivergenceCheckResult(
            diverged=False,
            db_revisions={"0001"},
            repo_revisions={"0001"},
            orphaned_revisions=set(),
            detail="clean",
        )
        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_fake_migrations_engine(["0001"]),
            ),
            patch("farna.api.routes.health.check_migration_divergence", return_value=clean),
        ):
            first = await _check_migrations()
            second = await _check_migrations()
        assert first.status == "ok"
        assert second.status == "ok"
        assert script.get_heads.call_count == 1, "second probe re-parsed the migration tree instead of using the process cache"

    def test_readiness_reports_advisory_event_loop_lag_check_when_healthy(self, client: TestClient) -> None:
        """A stall-free probe surfaces an ok ``event_loop_lag`` check."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        lag = resp.json()["checks"]["event_loop_lag"]
        assert lag["status"] == "ok"
        assert lag["latency_ms"] is not None
        assert lag["latency_ms"] < _LOOP_LAG_DEGRADED_MS
        assert "responsive" in lag["detail"]

    def test_readiness_surfaces_sync_loop_stall_as_degraded_event_loop_lag(self, client: TestClient) -> None:
        """A synchronous call blocking the loop mid-probe — the FAR-1439
        failure mode — must surface on the advisory ``event_loop_lag`` check
        and must NOT gate readiness."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", new=_stalling_redis_check),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        body = resp.json()
        lag = body["checks"]["event_loop_lag"]
        assert lag["status"] == "degraded"
        assert lag["latency_ms"] is not None
        assert lag["latency_ms"] >= _LOOP_LAG_DEGRADED_MS
        assert "STALL" in lag["detail"]
        # Advisory only: the stall must not flip overall readiness or gate.
        assert resp.status_code == 200
        assert body["status"] == "ok"

    def test_readiness_severe_stall_reaches_the_payload_above_the_alert_threshold(self, client: TestClient) -> None:
        """FAR-1771 band C: a >=1s stall must surface with ``latency_ms`` at/
        above ``SEVERE_EVENT_LOOP_STALL_MS`` — that number IS the alert-side
        severity gate's trigger, so it has to survive the payload — while the
        endpoint stays HTTP 200 (advisory; still never gates readiness)."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", new=_long_stalling_redis_check),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        body = resp.json()
        lag = body["checks"]["event_loop_lag"]
        assert lag["status"] == "degraded"
        assert lag["latency_ms"] is not None
        assert lag["latency_ms"] >= SEVERE_EVENT_LOOP_STALL_MS
        assert "STALL" in lag["detail"]
        # Advisory still: a severe stall surfaces, it never 503s readiness.
        assert resp.status_code == 200
        assert body["status"] == "ok"

    def test_stall_detection_consults_the_attribution_helper_with_the_worst_window(self, client: TestClient) -> None:
        """FAR-1771 wiring: a detected stall hands the attribution helper the
        WINDOW of the worst oversleep (so it can read the stack samples that
        cover exactly the freeze), and a stall-free probe never consults it."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
            patch("farna.api.routes.health.report_event_loop_stall_attribution") as report,
        ):
            healthy = client.get("/healthz/ready")
            report.assert_not_called()

        assert healthy.status_code == 200

        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", new=_stalling_redis_check),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
            patch("farna.api.routes.health.report_event_loop_stall_attribution") as report,
        ):
            stalled = client.get("/healthz/ready")

        assert stalled.status_code == 200
        report.assert_called_once()
        kwargs = report.call_args.kwargs
        # The window spans the freeze: scheduled wake -> actual wake (the
        # helper only reads the sample ring — the measured lag rides on the
        # stall warning's log ``extra``).
        assert kwargs["window_end"] > kwargs["window_start"]

    @pytest.mark.parametrize(
        ("report_result", "expect_attribution"),
        [
            pytest.param("src/core/blocking.py:42 in sync_call", True, id="attribution"),
            pytest.param(RuntimeError("attribution exploded"), False, id="report-raises"),
        ],
    )
    def test_a_detected_stall_logs_exactly_one_warning_and_readiness_stays_up(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
        report_result: str | Exception,
        expect_attribution: bool,
    ) -> None:
        """FAR-1771 review m4 + m5, both halves of the stall WARNING.

        m4 — ONE warning per detected stall: this line is the single
        WARNING, carrying the attribution when there is one (the attribution
        helper itself deliberately never logs, so the old duplicate
        ``event_loop_stall.attribution`` warning cannot come back).

        m5 — the attribution call is FAIL-OPEN on this Fly/service-health-
        gated endpoint: a raise is logged and swallowed, readiness still
        answers 200, and the stall warning still fires WITHOUT an
        attribution (the pre-FAR-1771 line) instead of erroring the probe.
        """
        report_patch = patch("farna.api.routes.health.report_event_loop_stall_attribution", side_effect=report_result) if isinstance(report_result, Exception) else patch("farna.api.routes.health.report_event_loop_stall_attribution", return_value=report_result)
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", new=_stalling_redis_check),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health._check_decision_record_reconcile",
                AsyncMock(return_value=_ok_check("decision_record_reconcile")),
            ),
            report_patch,
            caplog.at_level(logging.WARNING),
        ):
            resp = client.get("/healthz/ready")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        stall_logs = [record for record in caplog.records if record.levelno >= logging.WARNING and ("event-loop stall" in record.getMessage() or "event_loop_stall" in record.getMessage())]
        assert len(stall_logs) == 1, [record.getMessage() for record in stall_logs]
        message = stall_logs[0].getMessage()
        assert "event-loop stall detected" in message
        assert stall_logs[0].worst_lag_ms >= _LOOP_LAG_DEGRADED_MS
        if expect_attribution:
            assert f"blocking_callback={report_result}" in message
        else:
            # m5: fail-open — the raise is logged, the probe still answered,
            # and the stall warning falls back to the no-attribution line.
            assert "blocking_callback=" not in message
            failure_logs = [record for record in caplog.records if "stall_attribution_failed" in record.getMessage()]
            assert len(failure_logs) == 1

    def test_empty_heads_are_not_cached_so_the_parse_is_retried(self) -> None:
        """A parse yielding no heads must return empty and stay UNcached.

        ``_load_repo_heads`` caches only successful NON-EMPTY loads (mirroring
        ``migration_guard._load_repo_revisions``), so a transient parse that
        yields an empty head set is retried on the next probe rather than
        pinned in the process-wide cache for the process's lifetime.
        """
        from farna.api.routes import health as health_mod

        script = MagicMock()
        script.get_heads.return_value = set()
        with patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script):
            first = health_mod._load_repo_heads(_make_settings())
            second = health_mod._load_repo_heads(_make_settings())
        assert first == set()
        assert second == set()
        assert health_mod._REPO_HEADS_CACHE is None, "an empty head set must not populate the process-wide cache — a transient parse failure has to be retried on the next probe (FAR-1439)"
        assert script.get_heads.call_count == 2, "an empty (uncached) load must re-parse on the next probe, not be served from cache"


class _AttemptTrackingLock:
    """Lock wrapper exposing an event when a caller reaches ``__enter__``.

    Lets a concurrency test wait deterministically until a second caller has
    arrived at the lock (and is blocked on it) instead of sleeping.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.attempts = 0
        self.attempted = threading.Event()

    def __enter__(self) -> Self:
        self.attempts += 1
        self.attempted.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._lock.release()
        return False


class TestDbProbesOffEventLoop:
    """FAR-3536: no DB readiness sub-check may do blocking sync work on the loop.

    The DB sub-checks blocked the API event loop during Windows first boot:
    their timeout-branch callbacks and the stall attribution (worst_lag_ms up
    to 14615) pinned the blocking work inside these coroutines.  The engine
    is acquired synchronously (a cold call imports the DBAPI driver and builds
    the async dialect/pool) and the migration-tree parse launched up to three
    concurrent full parses across the sibling checks.  These tests pin both
    fixes: engine acquisition runs in a worker thread while the loop keeps
    ticking, and concurrent cold head parses are single-flight under the lock
    shared with ``migration_guard``.
    """

    @pytest.mark.asyncio
    async def test_engine_acquisition_off_loop_keeps_event_loop_ticking(self) -> None:
        loop_thread = threading.get_ident()
        loop_ticked = threading.Event()
        recorded: list[int] = []
        saw_tick: list[bool] = []

        async def _ticker() -> None:
            await asyncio.sleep(0)
            loop_ticked.set()

        def _slow_engine_factory(_settings: Settings) -> _FakeMigrationEngine:
            recorded.append(threading.get_ident())
            # Blocks until the loop ticks; if the factory ran on the loop
            # thread this would time out because the ticker could not run.
            saw_tick.append(loop_ticked.wait(2.0))
            return _FakeMigrationEngine([])

        settings = _make_settings().model_copy(update={"health_timeout_seconds": 5.0})
        ticker = asyncio.create_task(_ticker())
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", side_effect=_slow_engine_factory),
        ):
            result = await _check_database()
        await ticker

        assert result.status == "ok"
        assert len(recorded) == 1
        assert recorded[0] != loop_thread
        assert saw_tick == [True], "the event loop did not tick while the engine was being acquired"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "probe",
        ["database", "db_hygiene", "checkpointer", "migrations", "schema_alignment"],
    )
    async def test_every_db_probe_acquires_the_engine_off_the_event_loop(self, probe: str) -> None:
        loop_thread = threading.get_ident()
        recorded: list[int] = []
        settings = _make_settings()
        patches: list[Any] = [
            patch("farna.api.routes.health.get_settings", return_value=settings),
        ]

        def _record_and_return(engine_obj: object) -> Any:
            def _factory(_settings: Settings) -> object:
                recorded.append(threading.get_ident())
                return engine_obj

            return _factory

        if probe == "database":
            engine: object = _FakeMigrationEngine([])
            check: Any = _check_database
        elif probe == "db_hygiene":
            engine = _FakeHygieneEngine(_HYGIENE_HEALTHY_ROW)
            check = _check_db_hygiene
        elif probe == "checkpointer":
            result_mock = MagicMock()
            result_mock.first.return_value = (CHECKPOINTER_MIGRATION_VERSION,)
            conn = AsyncMock()
            conn.__aenter__ = AsyncMock(return_value=conn)
            conn.__aexit__ = AsyncMock(return_value=None)
            conn.execute = AsyncMock(return_value=result_mock)
            conn_engine = AsyncMock()
            conn_engine.connect = lambda: conn
            engine = conn_engine
            check = _check_checkpointer
        elif probe == "migrations":
            engine = _FakeMigrationEngine(["0001"])
            clean = DivergenceCheckResult(
                diverged=False,
                db_revisions={"0001"},
                repo_revisions={"0001"},
                orphaned_revisions=set(),
                detail="clean",
            )
            patches.append(patch("farna.api.routes.health._load_repo_heads", return_value={"0001"}))
            patches.append(patch("farna.api.routes.health.check_migration_divergence", return_value=clean))
            check = _check_migrations
        else:
            engine = MagicMock()
            patches.append(patch("farna.api.routes.health.get_version", return_value="0.4.10"))
            patches.append(patch("farna.api.routes.health._image_head_revision", return_value="0001"))
            patches.append(
                patch(
                    "farna.api.routes.health._read_runtime_release_identity",
                    AsyncMock(return_value=("0.4.10", "schema_release")),
                )
            )
            check = _check_schema_alignment
        patches.append(patch("farna.api.routes.health.get_or_create_engine", side_effect=_record_and_return(engine)))

        with ExitStack() as stack:
            for active_patch in patches:
                stack.enter_context(active_patch)
            result = await check()

        assert result.status == "ok"
        assert len(recorded) == 1
        assert recorded[0] != loop_thread, f"{probe} acquired the engine on the event-loop thread"

    def test_concurrent_heads_parses_are_single_flight(self) -> None:
        from farna.api.routes import health as health_mod

        health_mod._REPO_HEADS_CACHE = None
        entered = threading.Event()
        release = threading.Event()
        parse_calls: list[int] = []

        def _get_heads() -> set[str]:
            parse_calls.append(threading.get_ident())
            entered.set()
            assert release.wait(5.0)
            return {"0001"}

        tracking = _AttemptTrackingLock()
        script = MagicMock()
        script.get_heads.side_effect = _get_heads
        results: list[set[str]] = []
        first = threading.Thread(target=lambda: results.append(health_mod._load_repo_heads(_make_settings())))
        second = threading.Thread(target=lambda: results.append(health_mod._load_repo_heads(_make_settings())))
        try:
            with (
                patch.object(health_mod, "_REPO_HEADS_LOCK", tracking),
                patch("farna.api.routes.health.ScriptDirectory.from_config", return_value=script),
            ):
                first.start()
                assert entered.wait(5.0)
                tracking.attempted.clear()
                second.start()
                assert tracking.attempted.wait(5.0)
                assert len(parse_calls) == 1, "second cold caller started its own parse instead of waiting on the lock"
                release.set()
                first.join(timeout=5.0)
                second.join(timeout=5.0)
        finally:
            release.set()
            first.join(timeout=5.0)
            second.join(timeout=5.0)

        assert len(parse_calls) == 1
        assert script.get_heads.call_count == 1
        assert results == [{"0001"}, {"0001"}]

    def test_heads_parse_lock_is_shared_with_migration_guard(self) -> None:
        from farna.api.routes import health as health_mod
        from farna.db import migration_guard

        assert health_mod._REPO_HEADS_LOCK is migration_guard.MIGRATION_TREE_PARSE_LOCK


# --- FAR-1445: database-hygiene sub-check --------------------------------
#
# Two thresholds (both settings) and one routing guarantee: hygiene can move
# the overall readiness status to "degraded" but can NEVER produce
# "unavailable", so it can never take the endpoint to 503.

#: Realistic healthy reading — nothing over the dead-tuple floor, freeze age
#: four orders of magnitude under the ceiling.
_HYGIENE_HEALTHY_ROW: dict[str, object] = {
    "freeze_max_age": 200_000_000,
    "frozen_age": 4_821,
    "relname": None,
    "n_live_tup": None,
    "n_dead_tup": None,
    "dead_ratio": None,
}

#: The FAR-1445 incident's own numbers: the runs table at 361,302 dead
#: tuples against 10,411 live (97% bloat, last_autovacuum = never), which
#: went unnoticed for months and surfaced only as 504-ing readiness.
_HYGIENE_INCIDENT_ROW: dict[str, object] = {
    "freeze_max_age": 200_000_000,
    "frozen_age": 4_821,
    "relname": "runs",
    "n_live_tup": 10_411,
    "n_dead_tup": 361_302,
    "dead_ratio": 0.972,
}


def _reading(
    *,
    frozen_age: int = 4_821,
    freeze_max_age: int = 200_000_000,
    worst_table: str | None = None,
    n_live_tup: int | None = None,
    n_dead_tup: int | None = None,
    dead_ratio: float | None = None,
) -> DbHygieneReading:
    """Build a reading from EXPLICIT literals — never derived from the guards."""
    return DbHygieneReading(
        frozen_age=frozen_age,
        freeze_max_age=freeze_max_age,
        worst_table=worst_table,
        n_live_tup=n_live_tup,
        n_dead_tup=n_dead_tup,
        dead_ratio=dead_ratio,
    )


def _grade(
    reading: DbHygieneReading,
    *,
    min_dead_tuples: int = 10_000,
    dead_ratio_threshold: float = 0.60,
) -> tuple[str, str]:
    status, detail = _grade_db_hygiene(
        reading,
        min_dead_tuples=min_dead_tuples,
        dead_ratio_threshold=dead_ratio_threshold,
    )
    return status, detail


class _FakeHygieneResult:
    """Result double exposing just the ``mappings().first()`` read the probe does."""

    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def mappings(self) -> "_FakeHygieneResult":
        return self

    def first(self) -> dict[str, object] | None:
        return self._row


class _FakeHygieneEngine:
    """Engine double returning a canned hygiene row (mirrors _FakeMigrationEngine)."""

    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row
        self.seen_params: dict[str, object] | None = None

    def connect(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, _stmt: object, params: dict[str, object] | None = None) -> _FakeHygieneResult:
        self.seen_params = params
        return _FakeHygieneResult(self._row)


class _ExplodingHygieneEngine:
    """Engine double whose probe raises — the check-could-not-run path."""

    def connect(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, _stmt: object, params: dict[str, object] | None = None) -> _FakeHygieneResult:
        raise RuntimeError("statistics views unreadable")


class TestDbHygieneGradingBoundaries:
    """Threshold boundaries — every boundary pinned as an explicit literal.

    The numbers are written out, never recomputed from the expression the
    production code uses: a test that mirrors the guard only proves the guard
    agrees with itself.
    """

    # --- absolute dead-tuple floor (default 10,000) ---------------------

    def test_ratio_only_dead_rows_below_floor_are_ok(self) -> None:
        """99.99% dead but only 9,999 dead rows — churn, not bloat → ok."""
        status, detail = _grade(
            _reading(worst_table="small_events", n_live_tup=1, n_dead_tup=9_999, dead_ratio=0.9999),
        )
        assert status == "ok"
        assert "9,999" in detail

    def test_dead_rows_exactly_at_floor_are_degraded(self) -> None:
        status, detail = _grade(
            _reading(worst_table="small_events", n_live_tup=1, n_dead_tup=10_000, dead_ratio=0.9999),
        )
        assert status == "degraded"
        assert "10,000" in detail

    def test_dead_rows_above_floor_are_degraded(self) -> None:
        status, _detail = _grade(
            _reading(worst_table="small_events", n_live_tup=1, n_dead_tup=10_001, dead_ratio=0.9999),
        )
        assert status == "degraded"

    # --- dead-tuple ratio (default 0.60) --------------------------------

    def test_ratio_just_below_threshold_is_ok(self) -> None:
        """59.99% dead on a table well over the floor → within thresholds."""
        status, detail = _grade(
            _reading(worst_table="runs", n_live_tup=40_001, n_dead_tup=60_000, dead_ratio=0.5999),
        )
        assert status == "ok"
        assert "within thresholds" in detail

    def test_ratio_exactly_at_threshold_is_degraded(self) -> None:
        status, detail = _grade(
            _reading(worst_table="runs", n_live_tup=40_000, n_dead_tup=60_000, dead_ratio=0.60),
        )
        assert status == "degraded"
        assert "60% threshold" in detail
        assert "runs" in detail

    def test_ratio_just_above_threshold_is_degraded(self) -> None:
        status, _detail = _grade(
            _reading(worst_table="runs", n_live_tup=40_000, n_dead_tup=60_001, dead_ratio=0.6001),
        )
        assert status == "degraded"

    def test_dead_rows_over_floor_but_ratio_under_threshold_is_ok(self) -> None:
        """400k dead rows on a 1M-row table is under the 60% threshold — the
        floor alone must not flag a table autovacuum services normally."""
        status, _detail = _grade(
            _reading(worst_table="huge", n_live_tup=600_000, n_dead_tup=400_000, dead_ratio=0.40),
        )
        assert status == "ok"

    # --- freeze (wraparound) age against the server's own ceiling -------

    def test_freeze_age_just_below_warning_tier_is_ok(self) -> None:
        status, detail = _grade(_reading(frozen_age=99_999_999, freeze_max_age=200_000_000))
        assert status == "ok"
        assert "freeze age 99,999,999/200,000,000" in detail

    def test_freeze_age_exactly_at_warning_tier_is_degraded(self) -> None:
        status, detail = _grade(_reading(frozen_age=100_000_000, freeze_max_age=200_000_000))
        assert status == "degraded"
        assert "100,000,000" in detail
        assert "autovacuum_freeze_max_age" in detail

    def test_freeze_age_just_above_warning_tier_is_degraded(self) -> None:
        status, _detail = _grade(_reading(frozen_age=100_000_001, freeze_max_age=200_000_000))
        assert status == "degraded"

    def test_freeze_age_at_the_ceiling_is_degraded(self) -> None:
        status, detail = _grade(_reading(frozen_age=200_000_000, freeze_max_age=200_000_000))
        assert status == "degraded"
        assert "AT/ABOVE autovacuum_freeze_max_age" in detail

    def test_minimum_legal_freeze_ceiling_still_grades(self) -> None:
        """There is no "operator-disabled ceiling" state to special-case:
        autovacuum_freeze_max_age is server-start-only and Postgres rejects 0
        ("FATAL: 0 is outside the valid range for parameter
        \"autovacuum_freeze_max_age\" (100000 .. 2000000000)"), so the smallest
        legal ceiling is 100,000 and it grades like any other."""
        ok_status, ok_detail = _grade(_reading(frozen_age=49_999, freeze_max_age=100_000))
        assert ok_status == "ok"
        assert "disabled" not in ok_detail
        bad_status, bad_detail = _grade(_reading(frozen_age=100_000, freeze_max_age=100_000))
        assert bad_status == "degraded"
        assert "AT/ABOVE autovacuum_freeze_max_age" in bad_detail
        assert "disabled" not in bad_detail

    # --- the regression this check exists for ---------------------------

    def test_incident_bloat_numbers_are_flagged(self) -> None:
        """Negative control: the FAR-1445 incident's own row must be caught.

        10,411 live / 361,302 dead (97.2% dead) on ``runs`` sat unnoticed
        for months and only surfaced as 504-ing readiness — this is the
        exact state the check exists to report.
        """
        status, detail = _grade(
            _reading(worst_table="runs", n_live_tup=10_411, n_dead_tup=361_302, dead_ratio=0.972),
        )
        assert status == "degraded"
        assert "runs" in detail
        assert "361,302" in detail
        assert "371,713" in detail
        assert "97.2% dead" in detail

    def test_healthy_database_grades_ok(self) -> None:
        status, detail = _grade(_reading())
        assert status == "ok"
        assert "no table over the 10,000-dead floor" in detail
        assert "freeze age 4,821/200,000,000" in detail

    def test_grading_can_never_produce_unavailable(self) -> None:
        """Structural guarantee: the return type excludes ``unavailable``, so
        a hygiene report can never 503 /healthz/ready on its own."""
        from typing import get_type_hints

        return_hint = get_type_hints(_grade_db_hygiene)["return"]
        allowed = set(return_hint.__args__[0].__args__)
        assert allowed == {"ok", "degraded"}


class TestDbHygieneCheck:
    """``_check_db_hygiene`` end-to-end over a canned query result."""

    async def _run(self, row: dict[str, object] | None, **settings_updates: object) -> tuple[CheckResult, _FakeHygieneEngine]:
        settings = _make_settings().model_copy(update=settings_updates)
        engine = _FakeHygieneEngine(row)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine),
        ):
            return await _check_db_hygiene(), engine

    async def test_healthy_database_grades_ok(self) -> None:
        result, _engine = await self._run(_HYGIENE_HEALTHY_ROW)
        assert result.status == "ok"
        assert result.detail is not None
        assert "freeze age 4,821/200,000,000" in result.detail
        assert result.latency_ms is not None
        # A COMPLETED reading is never advisory (FAR-1510): only a probe that
        # did not run to completion is.
        assert result.advisory is False

    async def test_incident_bloat_grades_degraded_and_names_the_table(self) -> None:
        result, _engine = await self._run(_HYGIENE_INCIDENT_ROW)
        assert result.status == "degraded"
        assert result.detail is not None
        assert "runs" in result.detail
        assert "361,302" in result.detail
        # FAR-1510: a genuinely graded finding still gates (never advisory).
        assert result.advisory is False

    async def test_probe_binds_the_configured_dead_tuple_floor(self) -> None:
        result, engine = await self._run(_HYGIENE_HEALTHY_ROW)
        assert result.status == "ok"
        assert engine.seen_params == {"min_dead": 10_000}

    async def test_probe_binds_an_operator_lowered_floor(self) -> None:
        settings_updates = {"health_db_hygiene_min_dead_tuples": 500}
        result, engine = await self._run(_HYGIENE_HEALTHY_ROW, **settings_updates)
        assert result.status == "ok"
        assert engine.seen_params == {"min_dead": 500}

    async def test_uses_shared_engine_pool_not_a_fresh_connection(self) -> None:
        """FAR-1445 cost contract: one pooled-engine read, never a per-probe
        connection (the FAR-1426 failure mode on the checkpointer probe)."""
        settings = _make_settings()
        engine = _FakeHygieneEngine(_HYGIENE_HEALTHY_ROW)
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.get_or_create_engine", return_value=engine) as engine_factory,
        ):
            result = await _check_db_hygiene()
        engine_factory.assert_called_once_with(settings)
        assert result.status == "ok"

    async def test_timeout_reports_degraded_never_unavailable(self) -> None:
        settings_updates = {"health_db_hygiene_timeout_seconds": 0.2}
        with (
            patch(
                "farna.api.routes.health.get_settings",
                return_value=_make_settings().model_copy(update=settings_updates),
            ),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            result = await _check_db_hygiene()
        assert result.status == "degraded"
        # FAR-1510: a timeout names the REAL condition (the probe never ran to
        # completion — an event-loop stall, not bloat) instead of claiming a
        # hygiene reading, and is marked advisory so it cannot gate readiness.
        detail = result.detail or ""
        assert "did not complete within 0.2s" in detail
        assert "hygiene not measured" in detail
        assert "event_loop_lag" in detail
        assert result.advisory is True
        assert result.latency_ms is not None
        assert result.latency_ms < 60_000

    async def test_probe_failure_reports_degraded_never_unavailable(self) -> None:
        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_ExplodingHygieneEngine()),
        ):
            result = await _check_db_hygiene()
        assert result.status == "degraded"
        assert result.detail is not None
        assert "could not run" in result.detail
        # FAR-1510: no reading was taken, so the result is advisory — it must
        # not be presented or gated as a hygiene failure.
        assert result.advisory is True

    async def test_probe_returning_no_row_is_degraded_never_ok(self) -> None:
        """``row = None`` from ``mappings().first()`` (the query yielded
        nothing): the probe raises and the check reports degraded — a check
        that produced NO reading must never read as a clean one."""
        result, _engine = await self._run(None)
        assert result.status == "degraded"
        assert result.detail is not None
        assert "could not run" in result.detail
        assert result.advisory is True

    async def test_dead_ratio_setting_changes_the_grade_end_to_end(self) -> None:
        """The configured ratio must flow settings → probe → grade.

        The SAME incident row grades degraded at the default 0.60 and ok when
        the operator raises the threshold above it — hardcoding 0.60 inside
        the check would still pass the rest of the suite but fails here.
        """
        default_result, _ = await self._run(_HYGIENE_INCIDENT_ROW)
        assert default_result.status == "degraded"

        raised, _ = await self._run(_HYGIENE_INCIDENT_ROW, health_db_hygiene_dead_ratio=0.99)
        assert raised.status == "ok"
        assert raised.detail is not None
        assert "within thresholds" in raised.detail

        # The other direction: a 40%-dead table over the floor is within
        # thresholds at the default 0.60, degraded when tightened to 0.30.
        mid_dead_row: dict[str, object] = {
            **_HYGIENE_INCIDENT_ROW,
            "relname": "half_dead",
            "n_live_tup": 600_000,
            "n_dead_tup": 400_000,
            "dead_ratio": 0.40,
        }
        at_default, _ = await self._run(mid_dead_row)
        assert at_default.status == "ok"

        tightened, _ = await self._run(mid_dead_row, health_db_hygiene_dead_ratio=0.30)
        assert tightened.status == "degraded"
        assert tightened.detail is not None
        assert "half_dead" in tightened.detail

    def test_settings_defaults(self) -> None:
        settings = _make_settings()
        assert settings.health_db_hygiene_timeout_seconds == 1.0
        assert settings.health_db_hygiene_min_dead_tuples == 10_000
        assert settings.health_db_hygiene_dead_ratio == pytest.approx(0.60)

    def test_db_hygiene_defaults_to_its_own_small_budget(self) -> None:
        """Unlike its neighbours this override defaults to 1s, not 0: the
        probe is one statistics-view read, so it must not inherit the 5s
        global budget that the 504-ing gateway endpoint already runs on."""
        settings = _make_settings().model_copy(update={"health_timeout_seconds": 2.5})
        assert _per_check_timeout(settings, "health_db_hygiene_timeout_seconds") == 1.0

    def test_per_check_timeout_falls_back_to_global_when_cleared(self) -> None:
        """0 keeps the documented escape hatch every other override has."""
        settings = _make_settings().model_copy(
            update={
                "health_timeout_seconds": 2.5,
                "health_db_hygiene_timeout_seconds": 0.0,
            }
        )
        assert _per_check_timeout(settings, "health_db_hygiene_timeout_seconds") == 2.5

    def test_per_check_timeout_override_wins(self) -> None:
        settings = _make_settings().model_copy(
            update={
                "health_timeout_seconds": 2.5,
                "health_db_hygiene_timeout_seconds": 0.5,
            }
        )
        assert _per_check_timeout(settings, "health_db_hygiene_timeout_seconds") == 0.5


class TestDbHygieneAggregation:
    """FAR-1445: a hygiene finding degrades the report, never the status code."""

    def test_degraded_hygiene_keeps_http_200_and_overall_degraded(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch(
                "farna.api.routes.health._check_db_hygiene",
                AsyncMock(return_value=_degraded_check('DEAD-TUPLE BLOAT: worst table "runs"')),
            ),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        # The Fly service check and every deploy gate key on the status CODE:
        # a hygiene report must never take the machine out of rotation.
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["checks"]["db_hygiene"]["status"] == "degraded"
        assert body["checks"]["database"]["status"] == "ok"

    def test_healthy_hygiene_keeps_overall_ok(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["checks"]["db_hygiene"]["status"] == "ok"

    def test_hygiene_cannot_supply_the_503(self, client: TestClient) -> None:
        """Even the worst hygiene outcome leaves the 503 to the real gates:
        with hygiene degraded AND every other gate ok, the endpoint is 200."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch(
                "farna.api.routes.health._check_db_hygiene",
                AsyncMock(return_value=CheckResult(status="degraded", detail="DEAD-TUPLE BLOAT: runs")),
            ),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        assert resp.json()["status"] != "unavailable"


# --- FAR-1510: a db_hygiene probe that did NOT complete is advisory -------
#
# Production: control.farna.dev emailed "[Modulo] Readiness degraded" several
# times a day, and every incident's detail was "database hygiene check timed
# out after 1s" — never a real hygiene reading (live db_hygiene was clean).
# The timeout co-occurred with the ADVISORY event_loop_lag check reporting a
# 0.6-1.2s stall on the SAQ worker: an event-loop stall was being reported,
# and gated, as a database-hygiene failure — and that aggregate gate is what
# fired the email. The probe's own docstring already stated that a failure to
# INSPECT hygiene says nothing about serving ability; now the aggregate agrees.


class TestDbHygieneProbeDidNotCompleteIsAdvisory:
    """FAR-1510: a probe that produced NO reading stays visible, never gates.

    Every test below patches the OTHER gating sub-checks to ``ok``, so the
    aggregate can only be moved by db_hygiene itself.
    """

    def test_timeout_keeps_overall_ok_while_the_sub_check_stays_visible(self, client: TestClient) -> None:
        """A probe that hangs past its budget: aggregate ``ok`` (so no
        readiness email), while the body still shows db_hygiene as non-ok and
        names the real condition — hygiene was not measured."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            # The REAL _check_db_hygiene runs here, against an engine whose
            # connect() never returns — the production event-loop-stall shape.
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            resp = client.get("/healthz/ready")
        # The gate that fired the false emails: aggregate must stay ok, and
        # the endpoint must stay HTTP 200 (never unavailable / 503).
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        hygiene = body["checks"]["db_hygiene"]
        assert hygiene["status"] == "degraded"
        detail = hygiene["detail"] or ""
        assert "did not complete within" in detail
        assert "hygiene not measured" in detail
        # ``advisory`` is an internal classification, deliberately off the
        # readiness wire contract (the generated schema.ts must not change).
        assert "advisory" not in hygiene

    def test_graded_bloat_over_both_thresholds_still_gates(self, client: TestClient) -> None:
        """A COMPLETED reading over BOTH thresholds still degrades the
        aggregate exactly as before FAR-1510 — the fix excludes only a probe
        that never produced a reading."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch(
                "farna.api.routes.health.get_or_create_engine",
                return_value=_FakeHygieneEngine(_HYGIENE_INCIDENT_ROW),
            ),
        ):
            resp = client.get("/healthz/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        hygiene = body["checks"]["db_hygiene"]
        assert hygiene["status"] == "degraded"
        detail = hygiene["detail"] or ""
        # BOTH configured thresholds are exceeded by this row: 361,302 dead
        # tuples is over the 10,000 floor, and 97.2% dead is over the 60% ratio.
        assert "floor 10,000 dead" in detail
        assert "60% threshold" in detail

    async def test_evaluate_readiness_does_not_degrade_on_a_timeout_alone(self) -> None:
        """The shared implementation (also what the health_readiness_alert
        cron emails from) must not degrade on a db_hygiene timeout alone."""
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_HangingEngine()),
        ):
            result = await evaluate_readiness()
        assert result.status == "ok"
        hygiene = result.checks["db_hygiene"]
        assert hygiene.status == "degraded"
        assert hygiene.advisory is True
        # ...and the not-measured result is what stays out of the gate, not
        # the check itself: a graded reading (TestDbHygieneAggregation above)
        # still moves the aggregate.
        assert hygiene.detail is not None
        assert "hygiene not measured" in hygiene.detail

    async def test_crashed_probe_alone_leaves_aggregate_ok_with_visible_sub_check(self) -> None:
        """FAR-1510, crashed-probe edge: the GENERIC-EXCEPTION path is
        advisory exactly like the timeout path.

        Both shapes produce NO reading — the probe raises, or the query yields
        no row — so both must stay visible in the body as non-ok ("could not
        run", never a clean `ok`) while leaving the aggregate at ``ok``, which
        is what the health_readiness_alert cron keys on.
        """
        # (a) the probe raises
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_ExplodingHygieneEngine()),
        ):
            raised = await evaluate_readiness()
        assert raised.status == "ok"
        raised_hygiene = raised.checks["db_hygiene"]
        assert raised_hygiene.status == "degraded"
        assert raised_hygiene.advisory is True
        assert raised_hygiene.detail is not None
        assert "could not run" in raised_hygiene.detail

        # (b) the query returns no row — same except branch, same verdict
        with (
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_redis", AsyncMock(return_value=_ok_check("redis"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_saq_workers", AsyncMock(return_value=_ok_check("saq_workers"))),
            patch("farna.api.routes.health._check_system_crons", AsyncMock(return_value=_ok_check("system_crons"))),
            patch(
                "farna.api.routes.health._check_dispatcher_reconcile",
                AsyncMock(return_value=_ok_check("dispatcher_reconcile")),
            ),
            patch("farna.api.routes.health.get_or_create_engine", return_value=_FakeHygieneEngine(None)),
        ):
            empty = await evaluate_readiness()
        assert empty.status == "ok"
        empty_hygiene = empty.checks["db_hygiene"]
        assert empty_hygiene.status == "degraded"
        assert empty_hygiene.advisory is True
        assert empty_hygiene.detail is not None
        assert "could not run" in empty_hygiene.detail


class _RecordingRedis:
    """Fake Redis recording reads and whether it was closed."""

    def __init__(self) -> None:
        self.closed = False
        self.get_calls = 0

    async def ping(self) -> bool:
        return True

    async def get(self, _key: str) -> bytes | None:
        self.get_calls += 1
        return None

    async def zrangebyscore(self, _key: str, _min_score: int, _max_score: str) -> list[bytes]:
        return []

    async def mget(self, _members: list[bytes]) -> list[bytes | None]:
        return []

    def scan_iter(self, _match: str = "*", **_kwargs: Any):
        async def _gen():
            for _ in ():
                yield b""

        return _gen()

    async def aclose(self) -> None:
        self.closed = True


class _HangingRedis:
    """Fake Redis whose reads never resolve until cancelled by a timeout."""

    def __init__(self) -> None:
        self.closed = False
        self._never = asyncio.Event()

    async def ping(self) -> bool:
        await self._never.wait()
        return True

    async def get(self, _key: str) -> bytes | None:
        await self._never.wait()
        return None

    async def zrangebyscore(self, _key: str, _min_score: int, _max_score: str) -> list[bytes]:
        await self._never.wait()
        return []

    async def mget(self, _members: list[bytes]) -> list[bytes | None]:
        await self._never.wait()
        return []

    def scan_iter(self, _match: str = "*", **_kwargs: Any):
        async def _gen():
            await self._never.wait()
            yield b""

        return _gen()

    async def aclose(self) -> None:
        self.closed = True


class _ConcurrentProbeRedis:
    """Fake Redis that only completes a read once both queues have started."""

    def __init__(self) -> None:
        self.started = 0
        self.max_concurrent = 0
        self._both_started = asyncio.Event()

    async def zrangebyscore(self, _key: str, _min_score: int, _max_score: str) -> list[bytes]:
        self.started += 1
        self.max_concurrent = max(self.max_concurrent, self.started)
        if self.started >= 2:
            self._both_started.set()
        await asyncio.wait_for(self._both_started.wait(), timeout=1.0)
        return []

    async def aclose(self) -> None:
        return None


class TestHealthRedisDeadlines:
    async def test_evaluate_readiness_shares_one_redis_client_per_evaluation(self) -> None:
        fake = _RecordingRedis()
        with (
            patch("farna.api.routes.health.get_settings", return_value=_make_settings()),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake) as from_url,
            patch("farna.api.routes.health._check_database", AsyncMock(return_value=_ok_check("database"))),
            patch("farna.api.routes.health._check_checkpointer", AsyncMock(return_value=_ok_check("checkpointer"))),
            patch("farna.api.routes.health._check_migrations", AsyncMock(return_value=_ok_check("migrations"))),
            patch("farna.api.routes.health._check_db_hygiene", AsyncMock(return_value=_ok_check("db_hygiene"))),
        ):
            result = await evaluate_readiness()
        assert from_url.call_count == 1
        assert fake.closed
        assert "redis" in result.checks
        assert "saq_workers" in result.checks
        assert "system_crons" in result.checks
        assert "dispatcher_reconcile" in result.checks
        assert "runner_health_probe" in result.checks

    async def test_hung_redis_is_bounded_by_per_check_deadline(self) -> None:
        settings = _make_settings().model_copy(update={"health_redis_timeout_seconds": 0.05})
        fake = _HangingRedis()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health._configured_queues", return_value=["runs", "system"]),
        ):
            async with asyncio.timeout(1.0):
                redis_result = await _check_redis()
                dispatcher = await _check_dispatcher_reconcile()
                sweep = await _check_slot_reconciliation()
                fresh, read_failed = await _read_cron_heartbeat_freshness(settings)
                hosts, failed = await _collect_fleet_queues(settings)
        assert redis_result.status == "degraded"
        assert redis_result.detail is not None
        assert "timed out after 0.05s" in redis_result.detail
        assert dispatcher.status == "ok"
        assert dispatcher.detail is not None
        assert "redis read failed" in dispatcher.detail
        assert sweep.status == "ok"
        assert sweep.detail is not None
        assert "redis read failed" in sweep.detail
        assert fresh is False
        assert read_failed is True
        assert not hosts
        assert sorted(failed) == ["runs", "system"]

    async def test_collect_fleet_queues_reads_concurrently(self) -> None:
        settings = _make_settings()
        fake = _ConcurrentProbeRedis()
        with (
            patch("farna.api.routes.health.get_settings", return_value=settings),
            patch("farna.api.routes.health.aioredis.Redis.from_url", return_value=fake),
            patch("farna.api.routes.health._configured_queues", return_value=["runs", "system"]),
        ):
            async with asyncio.timeout(2.0):
                live, failed = await _collect_fleet_queues(settings)
        assert fake.started == 2
        assert fake.max_concurrent == 2
        assert not failed
        assert set(live) == {"runs", "system"}
