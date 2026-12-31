"""Unit tests for the farna_control_system engine selection and worker-sizing math
in farna.core.saq_worker.

Proves that _get_system_async_engine creates an engine from
FARNA_CONTROL_SYSTEM_DATABASE_URL when set, and FAILS CLOSED (raises RuntimeError +
logs an error) when it is not set — refusing to fall back to the app engine
(farna_control_app, NOBYPASSRLS) that would silently return zero RLS-scoped rows. Also
locks the pool-sizing helpers (_max_concurrent_ops, _effective_redis_pool_size,
_effective_db_pool_size), the cron-interval mapping, queue-name derivation,
fail-closed web auth, and the fail-open startup cron reconciliation — the
settings that govern the worker's Redis/DB connection reserve and heartbeat
health.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import farna.core.saq_worker as sw


def test_system_registration_includes_demo_daily_refresh() -> None:
    assert sw.demo_daily_refresh in sw._system_functions()
    assert any(job.function is sw.demo_daily_refresh for job in sw._system_cron_jobs())


def test_system_registration_includes_autonomy_shadow_sweep() -> None:
    assert sw.autonomy_shadow_sweep in sw._system_functions()
    jobs = {job.function.__name__: job for job in sw._system_cron_jobs()}
    job = jobs["autonomy_shadow_sweep"]
    assert job.cron == "0 * * * *"
    assert job.timeout == 300
    assert job.heartbeat == 30
    assert job.retries == 1
    assert job.ttl == 900
    assert job.unique is True


def test_system_registration_includes_guardrail_evasion_sweep() -> None:
    assert sw.guardrail_evasion_sweep in sw._system_functions()
    jobs = {job.function.__name__: job for job in sw._system_cron_jobs()}
    job = jobs["guardrail_evasion_sweep"]
    assert job.cron == "0 * * * *"
    assert job.timeout == 300
    assert job.heartbeat == 30
    assert job.retries == 1
    assert job.ttl == 900
    assert job.unique is True


@pytest.mark.asyncio
async def test_guardrail_evasion_sweep_delegates_on_system_session_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = object()
    monkeypatch.setattr(sw, "_make_system_session_factory", lambda: factory)
    sweep = AsyncMock(return_value={"pipelines": 2, "measured": 2, "insufficient": 0, "skipped": 0, "errors": 0})
    monkeypatch.setattr("farna.core.guardrails.evasion.sweep_guardrail_evasion_measurements", sweep)

    result = await sw.guardrail_evasion_sweep({})

    assert result["measured"] == 2
    sweep.assert_awaited_once_with(factory)


def _settings(system_url: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        system_database_url=system_url,
        db="postgres",
        saq_worker_db_pool_size=7,
        saq_worker_concurrency=2,
        db_pool_recycle_seconds=1500,
    )


@pytest.fixture
def reset_system_engine(monkeypatch: pytest.MonkeyPatch):
    """Reset the module-level _SYSTEM_ASYNC_ENGINE singleton before and after."""
    monkeypatch.setattr(sw, "_SYSTEM_ASYNC_ENGINE", None)
    yield
    sw._SYSTEM_ASYNC_ENGINE = None


@pytest.mark.asyncio
async def test_demo_daily_refresh_is_disabled_without_demo_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(demo_enabled=False))
    result = await sw.demo_daily_refresh({})
    assert result == {"status": "disabled"}


@pytest.mark.asyncio
async def test_demo_daily_refresh_runs_seed_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sw,
        "get_settings",
        lambda: SimpleNamespace(demo_enabled=True, db="sqlite"),
    )
    monkeypatch.setattr(sw, "_make_session_factory", MagicMock(return_value=MagicMock()))
    seed = AsyncMock(return_value="org=demo user=demo@example.com")
    monkeypatch.setattr("farna.db.seed_demo.seed_demo_runtime", seed)
    result = await sw.demo_daily_refresh({})
    assert result == {"status": "refreshed", "summary": "org=demo user=demo@example.com"}
    seed.assert_called_once()


def test_creates_engine_with_system_url_when_configured(reset_system_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    system_url = "postgresql+asyncpg://farna_control_system:s3cret@db.internal:5432/farna_control"
    monkeypatch.setattr(sw, "get_settings", lambda: _settings(system_url))
    create_engine = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("sqlalchemy.ext.asyncio.create_async_engine", create_engine)

    engine = sw._get_system_async_engine()

    assert engine is create_engine.return_value
    create_engine.assert_called_once()
    assert create_engine.call_args.args[0] == system_url


def test_system_engine_pool_recycle_from_settings_below_the_proxy_window(reset_system_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-1524: the worker's system engine must take pool_recycle from
    Settings.db_pool_recycle_seconds (default 1500 s), strictly below the
    Fly HAProxy 30-minute session window (1800 s) — never unbounded, never
    the old 3600 s pattern."""
    system_url = "postgresql+asyncpg://farna_control_system:s3cret@db.internal:5432/farna_control"
    monkeypatch.setattr(sw, "get_settings", lambda: _settings(system_url))
    create_engine = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("sqlalchemy.ext.asyncio.create_async_engine", create_engine)

    sw._get_system_async_engine()

    kwargs = create_engine.call_args.kwargs
    assert kwargs["pool_recycle"] == 1500
    assert kwargs["pool_recycle"] < 1800
    assert kwargs["pool_pre_ping"] is True


def test_fails_closed_when_unset(reset_system_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sw, "get_settings", lambda: _settings(system_url=""))
    errors: list[tuple[object, object]] = []
    monkeypatch.setattr(sw._log, "error", lambda msg, extra=None: errors.append((msg, extra)))

    with pytest.raises(RuntimeError, match="FARNA_CONTROL_SYSTEM_DATABASE_URL"):
        sw._get_system_async_engine()

    assert len(errors) == 1
    msg, extra = errors[0]
    assert msg == "saq_worker.system_engine_misconfigured"
    assert "FARNA_CONTROL_SYSTEM_DATABASE_URL not set" in extra["reason"]


# ---------------------------------------------------------------------------
# Pool-sizing math — the reserve guarantees that keep the worker from wedging.
# ---------------------------------------------------------------------------


class TestMaxConcurrentOps:
    def test_pool_of_one_gets_the_whole_single_connection(self) -> None:
        assert sw._max_concurrent_ops(1) == 1

    def test_small_pools_reserve_one_connection(self) -> None:
        assert sw._max_concurrent_ops(2) == 1
        assert sw._max_concurrent_ops(3) == 2
        assert sw._max_concurrent_ops(4) == 3
        assert sw._max_concurrent_ops(5) == 4

    def test_larger_pools_reserve_five_connections(self) -> None:
        assert sw._max_concurrent_ops(6) == 1
        assert sw._max_concurrent_ops(10) == 5
        assert sw._max_concurrent_ops(20) == 15
        assert sw._max_concurrent_ops(65) == 60

    def test_always_stays_strictly_below_pool_size(self) -> None:
        for pool in range(1, 65):
            assert 1 <= sw._max_concurrent_ops(pool) <= pool


class TestEffectiveRedisPoolSize:
    def test_enforces_concurrency_plus_reserve_floor(self) -> None:
        assert sw._effective_redis_pool_size(1, 1) == 6
        assert sw._effective_redis_pool_size(5, 20) == 25
        assert sw._effective_redis_pool_size(20, 20) == 25

    def test_keeps_larger_configured_pool(self) -> None:
        assert sw._effective_redis_pool_size(10, 5) == 10
        assert sw._effective_redis_pool_size(30, 20) == 30

    def test_never_below_concurrency(self) -> None:
        for pool in range(1, 10):
            for conc in range(1, 10):
                assert sw._effective_redis_pool_size(pool, conc) >= conc


class TestEffectiveDbPoolSize:
    def test_enforces_per_run_fanout_plus_reserve_floor(self) -> None:
        assert sw._effective_db_pool_size(1, 1) == 8
        assert sw._effective_db_pool_size(1, 10) == 35
        assert sw._effective_db_pool_size(30, 20) == 65
        assert sw._effective_db_pool_size(5, 20) == 65

    def test_keeps_larger_configured_pool(self) -> None:
        assert sw._effective_db_pool_size(10, 5) == 20
        assert sw._effective_db_pool_size(65, 20) == 65
        assert sw._effective_db_pool_size(80, 20) == 80

    def test_floor_uses_three_connections_per_run(self) -> None:
        for conc in range(1, 20):
            assert sw._effective_db_pool_size(1, conc) >= conc * 3 + 5


# ---------------------------------------------------------------------------
# Queue-name derivation — the worker MUST listen on the same queues the health
# gate and dispatch path check, or jobs are enqueued but never dequeued.
# ---------------------------------------------------------------------------


class TestQueueNameDerivation:
    def test_runs_queue_derives_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(saq_runs_queue="staging-runs"))
        assert sw._runs_queue_name() == "staging-runs"

    @pytest.mark.parametrize(
        ("runs_queue", "expected"),
        [
            ("runs", "system"),
            ("staging-runs", "staging-system"),
            ("prod-runs", "prod-system"),
            ("custom", "system"),
        ],
    )
    def test_system_queue_derives_from_runs_queue(self, monkeypatch: pytest.MonkeyPatch, runs_queue: str, expected: str) -> None:
        monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(saq_runs_queue=runs_queue))
        assert sw._system_queue_name() == expected


# ---------------------------------------------------------------------------
# Fail-closed system-web auth — refusing to boot is cheaper than exposing the
# worker web UI unauthenticated.
# ---------------------------------------------------------------------------


class TestAssertSystemAuthConfigured:
    def test_missing_password_refuses_to_boot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(saq_auth_password="", saq_auth_username="admin"))
        with pytest.raises(RuntimeError, match="SAQ_AUTH_PASSWORD"):
            sw._assert_system_auth_configured()

    def test_missing_username_refuses_to_boot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(saq_auth_password="s3cret", saq_auth_username=None))
        with pytest.raises(RuntimeError, match="SAQ_AUTH_USERNAME"):
            sw._assert_system_auth_configured()

    def test_configured_auth_allows_boot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "get_settings", lambda: SimpleNamespace(saq_auth_password="s3cret", saq_auth_username="admin"))
        assert sw._assert_system_auth_configured() is None


# ---------------------------------------------------------------------------
# Startup cron registration reconciliation (unit-level, fail-open posture).
# The integration twin (tests/integration/saq/test_cron_reconcile.py) proves
# the real Redis round-trip; these unit tests lock the skip/fail-open branches
# without needing a container.
# ---------------------------------------------------------------------------


class _FakeRedis:
    def __init__(self) -> None:
        self.eval_calls: list[tuple[str, int, tuple[Any, ...]]] = []
        self.result: int = 1
        self._error: Exception | None = None

    def fail_eval(self, exc: Exception) -> None:
        self._error = exc

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        self.eval_calls.append((script, numkeys, args))
        if self._error is not None:
            raise self._error
        return self.result


class _FakeQueue:
    name = "system"

    def __init__(self, redis: _FakeRedis, job_id_prefix: str = "jid:") -> None:
        self.redis = redis
        self._prefix = job_id_prefix

    def job_id(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def namespace(self, name: str) -> str:
        return f"ns:{name}"

    def serialize(self, job: Any) -> str:
        return json.dumps(job.to_dict())


def _fake_cron(
    *,
    unique: bool = True,
    function: Any = None,
    cron: str = "* * * * *",
    timeout: int | None = None,
    heartbeat: int | None = None,
    retries: int | None = None,
    ttl: int | None = None,
    kwargs: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        unique=unique,
        function=function,
        cron=cron,
        timeout=timeout,
        heartbeat=heartbeat,
        retries=retries,
        ttl=ttl,
        kwargs=kwargs,
    )


def _dummy_cron(*_args: object, **_kwargs: object) -> None:
    return None


class TestReconcileCronRegistrationsUnit:
    @pytest.mark.asyncio
    async def test_unique_cron_registration_cleared(self, monkeypatch: pytest.MonkeyPatch) -> None:
        redis = _FakeRedis()
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=_dummy_cron, unique=True, timeout=30, heartbeat=10, retries=2, ttl=300, kwargs={"k": 1})
        infos: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(sw._log, "info", lambda msg, extra=None: infos.append((msg, extra or {})))

        await sw.reconcile_cron_registrations(queue, [cron])

        assert len(redis.eval_calls) == 1
        _, numkeys, args = redis.eval_calls[0]
        assert numkeys == 4
        assert args[:4] == ("jid:cron:_dummy_cron", "ns:active", "ns:queued", "ns:incomplete")
        assert args[4] > 0
        scheduled = args[6]
        assert scheduled > int(args[4])
        payload = json.loads(args[5])
        assert payload["function"] == "_dummy_cron"
        assert payload["key"] == "cron:_dummy_cron"
        assert payload["scheduled"] == scheduled
        assert payload["timeout"] == 30
        assert payload["heartbeat"] == 10
        assert payload["retries"] == 2
        assert payload["ttl"] == 300
        assert payload["kwargs"] == {"k": 1}
        assert infos == [("saq.reconcile_cron_registrations.refreshed", {"key": "cron:_dummy_cron", "scheduled": scheduled})]

    @pytest.mark.asyncio
    async def test_payload_omits_unset_knobs(self) -> None:
        redis = _FakeRedis()
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=_dummy_cron, unique=True)

        await sw.reconcile_cron_registrations(queue, [cron])

        payload = json.loads(redis.eval_calls[0][2][5])
        assert "timeout" not in payload
        assert "heartbeat" not in payload
        assert "retries" not in payload
        assert "ttl" not in payload
        assert "kwargs" not in payload

    @pytest.mark.asyncio
    async def test_active_or_queued_registration_is_preserved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A guarded refresh returning 0 (job queued, executing, due or retrying) is never a failure."""
        redis = _FakeRedis()
        redis.result = 0
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=_dummy_cron, unique=True)
        infos: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(sw._log, "info", lambda msg, extra=None: infos.append((msg, extra or {})))

        await sw.reconcile_cron_registrations(queue, [cron])

        assert len(redis.eval_calls) == 1
        assert infos == [("saq.reconcile_cron_registrations.skipped_owned_or_due", {"key": "cron:_dummy_cron"})]

    @pytest.mark.asyncio
    async def test_non_unique_cron_is_skipped(self) -> None:
        redis = _FakeRedis()
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=_dummy_cron, unique=False)

        await sw.reconcile_cron_registrations(queue, [cron])

        assert not redis.eval_calls

    @pytest.mark.asyncio
    async def test_cron_without_function_is_skipped(self) -> None:
        redis = _FakeRedis()
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=None, unique=True)

        await sw.reconcile_cron_registrations(queue, [cron])

        assert not redis.eval_calls

    @pytest.mark.asyncio
    async def test_redis_error_is_fail_open_and_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        redis = _FakeRedis()
        redis.fail_eval(RuntimeError("redis down"))
        queue = _FakeQueue(redis)
        cron = _fake_cron(function=_dummy_cron, unique=True)
        errors: list[tuple[str, dict[str, str]]] = []
        monkeypatch.setattr(sw._log, "exception", lambda msg, extra=None: errors.append((msg, extra or {})))

        await sw.reconcile_cron_registrations(queue, [cron])

        assert len(redis.eval_calls) == 1
        assert len(errors) == 1
        assert errors[0][0] == "saq.reconcile_cron_registrations.failed"
        assert errors[0][1] == {"key": "cron:_dummy_cron"}

    @pytest.mark.asyncio
    async def test_mixed_cron_list_clears_only_unique(self) -> None:
        redis = _FakeRedis()
        queue = _FakeQueue(redis)

        await sw.reconcile_cron_registrations(
            queue,
            [
                _fake_cron(function=_dummy_cron, unique=True),
                _fake_cron(function=_dummy_cron, unique=False),
                _fake_cron(function=None, unique=True),
            ],
        )

        assert len(redis.eval_calls) == 1
        assert redis.eval_calls[0][2][0] == "jid:cron:_dummy_cron"


@pytest.mark.asyncio
async def test_resume_run_accepts_claim_token_from_saq_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """SAQ re-invokes resume_run with the ``claim_token`` stamped into job.kwargs
    by a prior attempt. The kwarg must be accepted (not raise TypeError) and
    ignored — the core claim regenerates its own token.
    """
    core_result = {"status": "resumed"}

    async def _fake_core(**_kwargs: Any) -> dict[str, Any]:
        return core_result

    monkeypatch.setattr("farna.core.pipeline_execution.resume_run", _fake_core)
    monkeypatch.setattr(sw, "_get_async_engine", lambda: MagicMock())

    # Mimics SAQ retry re-invocation: claim_token arrives via **job.kwargs.
    result = await sw.resume_run(
        ctx={},
        run_id="run-1",
        org_id="org-1",
        resume_data={"foo": "bar"},
        claim_token="stale-token",
    )
    assert result == core_result

    # And it must still work without the kwarg present.
    result2 = await sw.resume_run(ctx={}, run_id="run-2", org_id="org-2")
    assert result2 == core_result
