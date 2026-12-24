"""FAR-3149 takeover-latency tests: the reconcile nudge, its lease, and wiring.

The nudge is one enqueue of the EXISTING ``dispatcher_reconcile`` job — the
tests here pin (a) that it targets the exact function/key/queue/knobs the
system worker actually serves, (b) that it is best-effort, (c) that it is
wired into the runs worker's startup hooks and the deploy drain release, and
(d) that the reconcile body is single-flight across its two invokers.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core import cron_helpers as ch
from farna.core import takeover_redispatch as tr
from tests.unit.cron_helpers._helpers import _patch_env


def _settings(**overrides: object) -> MagicMock:
    base: dict[str, object] = {
        "saq_runs_queue": "runs",
        "redis_url": "redis://localhost:6379/0",
        "saq_redis_pool_size": 5,
        "fernet_key": "b" * 44,
    }
    base.update(overrides)
    return MagicMock(**base)


def _nudge_doubles() -> tuple[MagicMock, MagicMock, MagicMock]:
    """(redis_cls, redis_client, queue) doubles for one nudge call."""
    redis_client = AsyncMock()
    redis_cls = MagicMock()
    redis_cls.from_url.return_value = redis_client
    queue = MagicMock()
    queue.enqueue = AsyncMock()
    return redis_cls, redis_client, queue


class TestSystemQueueName:
    @pytest.mark.parametrize(
        ("runs_queue", "expected"),
        [("runs", "system"), ("staging-runs", "staging-system"), ("custom", "system")],
    )
    def test_derivation_matches_the_live_worker_queue(self, monkeypatch: pytest.MonkeyPatch, runs_queue: str, expected: str) -> None:
        _patch_env(monkeypatch)
        with patch.object(tr, "get_settings", return_value=_settings(saq_runs_queue=runs_queue)):
            assert tr.system_queue_name() == expected

    def test_saq_worker_delegates_to_the_single_derivation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A second hand-written derivation is exactly how the queues drift."""
        _patch_env(monkeypatch)
        from farna.core import saq_worker

        with patch.object(saq_worker, "get_settings", return_value=_settings(saq_runs_queue="staging-runs")):
            assert saq_worker._system_queue_name() == "staging-system"


class TestNudgeEnqueue:
    @pytest.mark.asyncio
    async def test_enqueues_the_registered_reconcile_function_on_the_system_queue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_env(monkeypatch)
        redis_cls, redis_client, queue = _nudge_doubles()
        job = MagicMock(id="job-1")
        queue.enqueue.return_value = job
        with (
            patch.object(tr, "get_settings", return_value=_settings()),
            patch.object(tr, "AsyncRedis", redis_cls),
            patch.object(tr, "RedisQueue", MagicMock(return_value=queue)),
            patch.object(tr, "_apply_queued_ttl", new_callable=AsyncMock) as apply_ttl,
        ):
            job_id = await tr.nudge_dispatcher_reconcile(source="runs-worker-start")

        assert job_id == "job-1"
        kwargs = queue.enqueue.await_args.kwargs
        assert queue.enqueue.await_args.args[0] == tr.DISPATCHER_RECONCILE_FUNCTION
        assert kwargs["timeout"] == tr.NUDGE_JOB_TIMEOUT_SECONDS
        assert kwargs["heartbeat"] == tr.NUDGE_JOB_HEARTBEAT_SECONDS
        assert kwargs["retries"] == tr.NUDGE_JOB_RETRIES
        assert kwargs["ttl"] == tr.NUDGE_JOB_TTL_SECONDS
        assert kwargs["key"].startswith("nudge:dispatcher_reconcile:")
        apply_ttl.assert_awaited_once_with(redis_client, job.id)
        redis_client.aclose.assert_awaited_once()

    def test_the_function_name_is_what_the_system_worker_registers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A renamed wrapper must fail here, not silently enqueue a dead job."""
        _patch_env(monkeypatch)
        from farna.core import saq_worker

        registered = {_function_name(fn) for fn in saq_worker._system_functions()}
        assert tr.DISPATCHER_RECONCILE_FUNCTION in registered

    def test_job_knobs_match_the_reconcile_cron(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The nudge must be the same job the cron runs, not a weaker one."""
        _patch_env(monkeypatch)
        from farna.core import saq_worker

        cron = next(job for job in saq_worker._system_cron_jobs() if _function_name(job.function) == tr.DISPATCHER_RECONCILE_FUNCTION)
        assert cron.timeout == tr.NUDGE_JOB_TIMEOUT_SECONDS
        assert cron.heartbeat == tr.NUDGE_JOB_HEARTBEAT_SECONDS
        assert cron.retries == tr.NUDGE_JOB_RETRIES
        assert cron.ttl == tr.NUDGE_JOB_TTL_SECONDS

    @pytest.mark.asyncio
    async def test_deduped_enqueue_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_env(monkeypatch)
        redis_cls, _redis_client, queue = _nudge_doubles()
        queue.enqueue.return_value = None
        with (
            patch.object(tr, "get_settings", return_value=_settings()),
            patch.object(tr, "AsyncRedis", redis_cls),
            patch.object(tr, "RedisQueue", MagicMock(return_value=queue)),
            patch.object(tr, "_apply_queued_ttl", new_callable=AsyncMock) as apply_ttl,
        ):
            assert await tr.nudge_dispatcher_reconcile(source="runs-worker-start") is None
        apply_ttl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_is_best_effort_and_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_env(monkeypatch)
        redis_cls, redis_client, queue = _nudge_doubles()
        queue.enqueue.side_effect = RuntimeError("redis down")
        with (
            patch.object(tr, "get_settings", return_value=_settings()),
            patch.object(tr, "AsyncRedis", redis_cls),
            patch.object(tr, "RedisQueue", MagicMock(return_value=queue)),
        ):
            assert await tr.nudge_dispatcher_reconcile(source="deploy-drain-released") is None
        # The client is still closed on the failure path.
        redis_client.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cannot_construct_the_client_without_raising(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_env(monkeypatch)
        with (
            patch.object(tr, "get_settings", return_value=_settings()),
            patch.object(tr, "AsyncRedis", MagicMock(side_effect=RuntimeError("bad url"))),
        ):
            assert await tr.nudge_dispatcher_reconcile(source="runs-worker-start") is None

    @pytest.mark.asyncio
    async def test_cancellation_propagates_instead_of_being_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cancelled caller must observe CancelledError, not a clean None."""
        import asyncio

        _patch_env(monkeypatch)
        redis_cls, _redis_client, queue = _nudge_doubles()
        queue.enqueue.side_effect = asyncio.CancelledError()
        with (
            patch.object(tr, "get_settings", return_value=_settings()),
            patch.object(tr, "AsyncRedis", redis_cls),
            patch.object(tr, "RedisQueue", MagicMock(return_value=queue)),
            pytest.raises(asyncio.CancelledError),
        ):
            await tr.nudge_dispatcher_reconcile(source="runs-worker-start")

    def test_bucket_key_coalesces_within_a_window_and_moves_between_windows(self) -> None:
        first = tr._nudge_key(now_seconds=0.0)
        same_bucket = tr._nudge_key(now_seconds=tr.NUDGE_BUCKET_SECONDS - 0.1)
        next_bucket = tr._nudge_key(now_seconds=tr.NUDGE_BUCKET_SECONDS + 0.1)
        assert first == same_bucket
        assert next_bucket != first


def _worker_settings() -> MagicMock:
    """Worker settings double (``get_settings`` is lru-cached; patch it directly)."""
    return _settings(
        saq_auth_username="rehearsal",
        saq_auth_password="rehearsal",
        saq_worker_concurrency=5,
        redis_url="redis://localhost:6379/0",
    )


class TestRunsWorkerStartupWiring:
    def test_runs_worker_startup_runs_the_takeover_nudge(self) -> None:
        from farna.core import saq_worker

        with (
            patch.object(saq_worker, "get_settings", return_value=_worker_settings()),
            patch.object(tr, "get_settings", return_value=_worker_settings()),
        ):
            startup = saq_worker.runs_settings()["startup"]
            staging_startup = saq_worker.staging_runs_settings()["startup"]
        assert saq_worker._startup_takeover_nudge_hook in startup
        assert saq_worker._startup_event_bus_hook in startup
        assert staging_startup == startup

    def test_system_worker_startup_does_not_nudge_its_own_cron(self) -> None:
        from farna.core import saq_worker

        with (
            patch.object(saq_worker, "get_settings", return_value=_worker_settings()),
            patch.object(tr, "get_settings", return_value=_worker_settings()),
        ):
            startup = saq_worker.system_settings()["startup"]
        assert startup == [
            saq_worker._startup_event_bus_hook,
            saq_worker._startup_worker_heartbeat_hook,
            saq_worker._startup_worker_readiness_hook,
        ]
        assert saq_worker._startup_takeover_nudge_hook not in startup

    @pytest.mark.asyncio
    async def test_startup_hook_enqueues_one_nudge(self) -> None:
        from farna.core import saq_worker

        with patch.object(tr, "nudge_dispatcher_reconcile", new_callable=AsyncMock) as nudge:
            await saq_worker._startup_takeover_nudge_hook({})
        nudge.assert_awaited_once_with(source="runs-worker-start")


class TestDeployDrainReleaseWiring:
    def test_releasing_the_drain_nudges_and_entering_it_does_not(self) -> None:
        from fastapi.testclient import TestClient

        from farna.api.main import app
        from farna.api.routes import deployment

        session = MagicMock()
        session.begin = MagicMock()
        session.begin.return_value.__aenter__ = AsyncMock(return_value=None)
        session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        app.dependency_overrides[deployment.get_system_db_session] = lambda: session
        try:
            client = TestClient(app)
            with (
                patch.dict("os.environ", {"FARNA_CONTROL_DEPLOY_DRAIN_TOKEN": "right"}, clear=False),
                patch.object(deployment, "_set_drain", new_callable=AsyncMock),
                # FAR-3135: releasing also reports how many deferred-admission
                # runs it unblocks (its own coverage lives in
                # tests/unit/api/test_deployment_endpoint.py).
                patch.object(deployment, "count_admission_deferred_runs", new_callable=AsyncMock, return_value=(0, None)),
                patch.object(deployment, "nudge_dispatcher_reconcile", new_callable=AsyncMock) as nudge,
            ):
                assert client.post("/api/v1/deployment/drain?active=false", headers={"Authorization": "Bearer right"}).status_code == 200
                nudge.assert_awaited_once_with(source="deploy-drain-released")

                nudge.reset_mock()
                assert client.post("/api/v1/deployment/drain?active=true", headers={"Authorization": "Bearer right"}).status_code == 200
                nudge.assert_not_awaited()
        finally:
            app.dependency_overrides.clear()


class TestReconcileLease:
    @pytest.mark.asyncio
    async def test_acquire_sets_nx_with_the_lease_ttl(self) -> None:
        redis_client = AsyncMock()
        redis_client.set.return_value = True
        token = await ch.acquire_dispatcher_reconcile_lease(redis_client)
        assert token
        assert redis_client.set.await_args.kwargs == {"nx": True, "ex": ch.DISPATCHER_RECONCILE_LOCK_TTL_SECONDS}

    @pytest.mark.asyncio
    async def test_acquire_returns_none_when_held(self) -> None:
        redis_client = AsyncMock()
        redis_client.set.return_value = None
        assert await ch.acquire_dispatcher_reconcile_lease(redis_client) is None

    @pytest.mark.asyncio
    async def test_release_compare_and_deletes_its_own_token(self) -> None:
        redis_client = AsyncMock()
        await ch.release_dispatcher_reconcile_lease(redis_client, "tok")
        args = redis_client.eval.await_args.args
        assert args[1] == 1
        assert args[2] == ch.DISPATCHER_RECONCILE_LOCK_KEY
        assert args[3] == "tok"

    @pytest.mark.asyncio
    async def test_release_failure_never_raises(self) -> None:
        redis_client = AsyncMock()
        redis_client.eval.side_effect = RuntimeError("redis down")
        # The call returns normally (no exception escapes) AND it actually
        # attempted the compare-and-delete — the TTL is the backstop.
        await ch.release_dispatcher_reconcile_lease(redis_client, "tok")
        assert redis_client.eval.await_args.args[3] == "tok"

    @pytest.mark.asyncio
    async def test_release_cancellation_propagates(self) -> None:
        import asyncio

        redis_client = AsyncMock()
        redis_client.eval.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await ch.release_dispatcher_reconcile_lease(redis_client, "tok")


class TestReconcileSingleFlight:
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
        _patch_env(monkeypatch)
        redis_client = AsyncMock()
        redis_cls = MagicMock()
        redis_cls.from_url.return_value = redis_client
        return redis_cls, redis_client

    @pytest.mark.asyncio
    async def test_skips_and_writes_no_stats_when_the_lease_is_held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        redis_cls, redis_client = self._env(monkeypatch)
        with (
            patch.object(ch, "get_settings", return_value=_settings()),
            patch.object(ch, "_open_system_factory", return_value=MagicMock()),
            patch.object(ch, "AsyncRedis", redis_cls),
            patch.object(ch, "acquire_dispatcher_reconcile_lease", new_callable=AsyncMock, return_value=None),
            patch.object(ch, "_dispatcher_reconcile_body", new_callable=AsyncMock) as body,
            patch.object(ch, "write_dispatcher_reconcile_stats", new_callable=AsyncMock) as write_stats,
        ):
            summary = await ch.dispatcher_reconcile()
        assert summary == {"status": "skipped", "reason": "in_flight"}
        body.assert_not_awaited()
        write_stats.assert_not_awaited()
        redis_client.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_releases_the_lease_it_acquired(self, monkeypatch: pytest.MonkeyPatch) -> None:
        redis_cls, redis_client = self._env(monkeypatch)
        expected = {"status": "ok"}
        with (
            patch.object(ch, "get_settings", return_value=_settings()),
            patch.object(ch, "_open_system_factory", return_value=MagicMock()),
            patch.object(ch, "AsyncRedis", redis_cls),
            patch.object(ch, "acquire_dispatcher_reconcile_lease", new_callable=AsyncMock, return_value="tok"),
            patch.object(ch, "_dispatcher_reconcile_body", new_callable=AsyncMock, return_value=expected),
            patch.object(ch, "release_dispatcher_reconcile_lease", new_callable=AsyncMock) as release,
        ):
            summary = await ch.dispatcher_reconcile()
        assert summary == expected
        release.assert_awaited_once_with(redis_client, "tok")


def _function_name(function: object) -> str:
    return str(getattr(function, "__qualname__", function))
