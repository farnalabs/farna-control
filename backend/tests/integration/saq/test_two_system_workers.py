"""Two system-worker replicas on one queue — no duplicated effects.

FAR-3338: the saq-system Deployment runs two replicas with ``maxSurge 1`` /
``maxUnavailable 0``. During a roll both replicas poll the SAME ``system``
Redis queue, so this module proves the concurrency properties the chart now
relies on against a REAL Redis and REAL SAQ workers (a unit test cannot):

* ``test_unique_cron_fires_once_across_two_workers`` — a ``unique=True`` cron
  is enqueued under one ``cron:<qualname>`` key and executed ONCE while two
  workers poll (cron fire).
* ``test_boot_reconcile_does_not_duplicate_active_cron`` — a second replica
  booting mid-execution (the roll shape) runs the real
  ``reconcile_cron_registrations`` + its ``schedule()`` and must NOT clear the
  active registration or create a second concurrent execution (roll safety).
* ``test_boot_reconcile_preserves_pending_retry_cron`` — a second replica
  booting while the peer's unique cron is waiting on a SAQ retry (a future
  ``incomplete`` score with attempts>=1) must leave the retry registration
  intact instead of dropping it.
* ``test_boot_reconcile_refreshes_changed_cron_expression_atomically`` — a
  changed cron expression replaces the stale future schedule in one atomic
  step, and a peer still running the old expression cannot re-add the stale
  registration on its next ``schedule()`` tick.
* ``test_shared_queue_job_is_executed_once_by_two_workers`` — a job enqueued
  once is dequeued and executed exactly once across two polling workers
  (dispatch).
* ``test_dispatcher_reconcile_lease_single_flight_across_clients`` — two
  clients racing the dispatcher-reconcile Redis lease produce exactly one
  holder (reconcile), the mechanism FAR-3149 added.
* ``test_notification_claim_is_once_only_across_clients`` — two clients racing
  the HITL deadline-warning ``SET NX EX`` claim produce exactly one sender
  (notification).

It does NOT exercise the database side effects of every individual system cron
on a live Kubernetes cluster; those loops' own atomic/advisory-lock guards are
covered by the unit/integration suites named in docs/operations/topology.md.
The kind lifecycle test exercises two saq-system pods at the chart level with
stub images only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from typing import Any

import pytest
import redis.asyncio as aioredis
from saq import CronJob, Job, Status, Worker
from saq.queue.redis import RedisQueue

from farna.core.cron_helpers import (
    DISPATCHER_RECONCILE_LOCK_KEY,
    acquire_dispatcher_reconcile_lease,
    release_dispatcher_reconcile_lease,
)
from farna.core.hitl_manager.deadline_warning import _claim_deadline_warning
from farna.core.saq_worker import reconcile_cron_registrations

pytestmark = pytest.mark.integration


#: A cron expression whose next fire is far enough away that a test's 0.3s
#: observation window can never cross the next scheduled tick (unlike
#: ``* * * * *``, which flakes near a minute boundary).
_FAR_FUTURE_CRON = "0 0 29 2 *"


def _queue_name() -> str:
    return f"system-{uuid.uuid4().hex[:10]}"


async def _new_redis(url: str) -> aioredis.Redis:
    return aioredis.from_url(url, socket_connect_timeout=10)


async def _shutdown(worker: Worker[Any], task: asyncio.Task[Any]) -> None:
    """Stop a started worker task cleanly (bounded)."""
    await worker.stop()
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def _cleanup_test(
    redis_client: aioredis.Redis,
    queues: tuple[RedisQueue, ...],
    workers: tuple[Worker[Any], ...],
    tasks: tuple[asyncio.Task[Any] | None, ...],
    *,
    abort_keys: tuple[str, ...] = (),
) -> None:
    """Stop every worker, close every queue/client, and clear abort keys.

    SAQ's abort key ``saq:abort:<job.key>`` is global (not queue-scoped), so a
    leftover abort marker can make a later test's enqueue for the same cron key
    fail. Every test uses a unique cron function/key and clears its abort keys
    here as belt-and-braces.
    """
    for worker, task in zip(workers, tasks, strict=True):
        if task is not None:
            if not task.done():
                await worker.stop()
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(Exception):
            worker.pool.shutdown(wait=False)
    for queue in queues:
        with contextlib.suppress(Exception):
            await queue.disconnect()
    if abort_keys:
        with contextlib.suppress(Exception):
            await redis_client.delete(*(f"saq:abort:{key}" for key in abort_keys))
    with contextlib.suppress(Exception):
        await redis_client.aclose()


async def _wait_until(predicate: Any, *, budget_seconds: float = 5.0) -> None:
    """Bounded poll for a test condition (literal small sleep, never unbounded)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within the bounded wait")
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Module-level SAQ job functions (SAQ registers functions by __qualname__).
# ---------------------------------------------------------------------------


async def _once_cron(_ctx: dict[str, Any]) -> str:
    _ONCE_RUNS.append("run")
    return "ok"


async def _refresh_cron(_ctx: dict[str, Any]) -> str:
    _REFRESH_RUNS.append("run")
    return "ok"


async def _retry_cron(_ctx: dict[str, Any]) -> str:
    return "ok"


async def _slow_cron(_ctx: dict[str, Any]) -> str:
    _SLOW_EVENTS.append("start")
    _SLOW_STARTED.set()
    await _SLOW_RELEASE.wait()
    _SLOW_EVENTS.append("end")
    return "ok"


async def _record_job(_ctx: dict[str, Any], *, marker: str = "") -> str:
    _RECORDED.append(marker)
    return "recorded"


_ONCE_RUNS: list[str] = []
_SLOW_EVENTS: list[str] = []
_SLOW_STARTED = asyncio.Event()
_SLOW_RELEASE = asyncio.Event()
_RECORDED: list[str] = []
_REFRESH_RUNS: list[str] = []


@pytest.fixture(autouse=True)
def _reset_module_records() -> Any:
    _ONCE_RUNS.clear()
    _SLOW_EVENTS.clear()
    _SLOW_STARTED.clear()
    _SLOW_RELEASE.clear()
    _RECORDED.clear()
    _REFRESH_RUNS.clear()
    return


async def _promote_due_job(queue: RedisQueue, redis_client: aioredis.Redis, job_key: str) -> list[str]:
    """Move a scheduled unique-cron job to the queued list immediately.

    ``Worker.schedule()`` computes the next minute edge; to keep the test fast
    we put the job at score 1 (the range ``queue.schedule`` promotes starts at
    1) and clear the 1-second scheduler lock set by the startup ``schedule()``.

    Seed the sweep lock too: a worker's upkeep runs ``queue.sweep`` immediately
    on start, and a job just moved from ``queued`` to ``active`` still carries
    its serialized QUEUED status until ``Worker.process`` writes ACTIVE. Without
    the lock, startup sweep can abort that fresh job as non-ACTIVE (a race
    unrelated to the cron registration semantics under test).
    """
    incomplete = queue.namespace("incomplete")
    await redis_client.zadd(incomplete, {queue.job_id(job_key): 1})
    await redis_client.delete(queue.namespace("schedule"))
    await redis_client.set(queue.namespace("sweep"), "1", ex=60)
    return await queue.schedule()


async def test_unique_cron_fires_once_across_two_workers(saq_redis_url: str) -> None:
    """Two polling workers share one queue; a unique=True cron executes ONCE."""
    name = _queue_name()
    redis_client = await _new_redis(saq_redis_url)
    q1 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    q2 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    cron = CronJob(_once_cron, cron=_FAR_FUTURE_CRON, unique=True, timeout=30, heartbeat=10, retries=0, ttl=300)
    w1 = Worker(queue=q1, functions=[], cron_jobs=[cron], concurrency=1)
    w2 = Worker(queue=q2, functions=[], cron_jobs=[cron], concurrency=1)
    t1: asyncio.Task[Any] | None = None
    t2: asyncio.Task[Any] | None = None
    try:
        # Both replicas register their crons concurrently — the enqueue Lua
        # dedupes on the fixed `cron:<qualname>` key, so only ONE job exists.
        await asyncio.gather(w1.schedule(), w2.schedule())
        incomplete = q1.namespace("incomplete")
        queued = q1.namespace("queued")
        assert await redis_client.zcard(incomplete) == 1
        assert await redis_client.llen(queued) == 0

        promoted = await _promote_due_job(q1, redis_client, "cron:_once_cron")
        assert promoted == [q1.job_id("cron:_once_cron")]
        assert await redis_client.llen(queued) == 1
        await w2.schedule()
        assert await redis_client.zcard(incomplete) == 1

        t1 = asyncio.create_task(w1.start())
        t2 = asyncio.create_task(w2.start())
        await _wait_until(lambda: len(_ONCE_RUNS) >= 1)
        await asyncio.sleep(0.3)
        assert len(_ONCE_RUNS) == 1
    finally:
        await _cleanup_test(redis_client, (q1, q2), (w1, w2), (t1, t2), abort_keys=("cron:_once_cron",))


async def test_boot_reconcile_does_not_duplicate_active_cron(saq_redis_url: str) -> None:
    """A second replica booting mid-cron must not clear the active registration.

    Reproduces the two-replica roll: replica 1 is executing a unique cron when
    replica 2 starts and runs ``reconcile_cron_registrations`` + ``schedule``.
    The active job's registration must stay intact and no second concurrent
    execution may start.
    """
    name = _queue_name()
    redis_client = await _new_redis(saq_redis_url)
    q1 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    q2 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    cron = CronJob(_slow_cron, cron=_FAR_FUTURE_CRON, unique=True, timeout=30, heartbeat=10, retries=0, ttl=300)
    w1 = Worker(queue=q1, functions=[], cron_jobs=[cron], concurrency=1)
    w2 = Worker(queue=q2, functions=[], cron_jobs=[cron], concurrency=1)
    t1: asyncio.Task[Any] | None = None
    t2: asyncio.Task[Any] | None = None
    try:
        await w1.schedule()
        await _promote_due_job(q1, redis_client, "cron:_slow_cron")
        t1 = asyncio.create_task(w1.start())
        await asyncio.wait_for(_SLOW_STARTED.wait(), timeout=5)
        assert _SLOW_EVENTS == ["start"]

        # Replica 2 boots while the peer's cron is active.
        await reconcile_cron_registrations(q2, [cron])
        incomplete = q2.namespace("incomplete")
        active = q2.namespace("active")
        job_id = q2.job_id("cron:_slow_cron")
        assert await redis_client.exists(job_id) == 1
        assert await redis_client.zscore(incomplete, job_id) is not None
        assert await redis_client.lpos(active, job_id) is not None

        # A manual enqueue under the same unique key is also refused while
        # the first job is active/queued.
        duplicate = await q2.enqueue(
            "_slow_cron",
            key="cron:_slow_cron",
            scheduled=1,
            timeout=30,
            heartbeat=10,
            retries=0,
            ttl=300,
        )
        assert duplicate is None

        await w2.schedule()
        t2 = asyncio.create_task(w2.start())
        await asyncio.sleep(0.5)
        assert _SLOW_EVENTS == ["start"]

        # Stop the peer before releasing the job so only one execution ends.
        await _shutdown(w2, t2)
        t2 = None
        _SLOW_RELEASE.set()
        await _wait_until(lambda: len(_SLOW_EVENTS) >= 2)
        assert _SLOW_EVENTS == ["start", "end"]
    finally:
        _SLOW_RELEASE.set()
        await _cleanup_test(redis_client, (q1, q2), (w1, w2), (t1, t2), abort_keys=("cron:_slow_cron",))


async def test_boot_reconcile_preserves_pending_retry_cron(saq_redis_url: str) -> None:
    """A peer's pending SAQ retry must survive a second replica's boot reconcile.

    SAQ's ``RedisQueue._retry`` stores the job in ``incomplete`` with a future
    score (now + delay), attempts>=1, and removes it from active/queued. The
    booting replica's reconcile must recognise that state as owned and leave the
    retry registration and job hash untouched.
    """
    name = _queue_name()
    redis_client = await _new_redis(saq_redis_url)
    q1 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    q2 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    incomplete = q1.namespace("incomplete")
    job_id = q1.job_id("cron:_retry_cron")
    retry_job = Job(
        function="_retry_cron",
        key="cron:_retry_cron",
        scheduled=1,
        timeout=30,
        heartbeat=10,
        retries=3,
        ttl=300,
        attempts=1,
        error="transient failure",
        status=Status.QUEUED,
        queue=q1,
    )
    serialized = q1.serialize(retry_job)
    await redis_client.set(job_id, serialized)
    retry_score = time.time() + 30
    await redis_client.zadd(incomplete, {job_id: retry_score})

    cron = CronJob(_retry_cron, cron=_FAR_FUTURE_CRON, unique=True, timeout=30, heartbeat=10, retries=0, ttl=300)
    w1 = Worker(queue=q1, functions=[], cron_jobs=[cron], concurrency=1)
    try:
        await reconcile_cron_registrations(q2, [cron])

        assert await redis_client.exists(job_id) == 1
        assert json.loads(await redis_client.get(job_id)) == json.loads(serialized)
        assert await redis_client.zscore(incomplete, job_id) == pytest.approx(retry_score)

        # The peer's next schedule tick must not add a second registration while
        # the retry is still pending under the same unique key.
        await w1.schedule()
        assert await redis_client.zcard(incomplete) == 1
        assert await redis_client.zscore(incomplete, job_id) == pytest.approx(retry_score)
    finally:
        await _cleanup_test(redis_client, (q1, q2), (w1,), (None,), abort_keys=("cron:_retry_cron",))


async def test_boot_reconcile_refreshes_changed_cron_expression_atomically(saq_redis_url: str) -> None:
    """A changed cron expression replaces the stale schedule atomically.

    Replica 1 is still running the OLD expression and its 1s ``schedule()``
    loop keeps trying to enqueue the old next occurrence. A booting replica
    with the NEW expression must replace the stale future registration in one
    step so the peer can never re-add the old schedule in a gap.
    """
    name = _queue_name()
    redis_client = await _new_redis(saq_redis_url)
    q1 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    q2 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    old_cron = CronJob(_refresh_cron, cron=_FAR_FUTURE_CRON, unique=True, timeout=30, heartbeat=10, retries=0, ttl=300)
    new_cron = CronJob(_refresh_cron, cron="* * * * *", unique=True, timeout=30, heartbeat=10, retries=0, ttl=300)
    w1 = Worker(queue=q1, functions=[], cron_jobs=[old_cron], concurrency=1)
    w2 = Worker(queue=q2, functions=[], cron_jobs=[new_cron], concurrency=1)
    try:
        await w1.schedule()
        incomplete = q1.namespace("incomplete")
        job_id = q1.job_id("cron:_refresh_cron")
        old_score = await redis_client.zscore(incomplete, job_id)
        assert old_score is not None
        assert old_score > time.time() + 60

        await reconcile_cron_registrations(q2, [new_cron])
        new_score = await redis_client.zscore(incomplete, job_id)
        assert new_score is not None
        assert time.time() < new_score <= time.time() + 65
        assert new_score < old_score
        payload = json.loads(await redis_client.get(job_id))
        assert payload["function"] == "_refresh_cron"
        assert payload["key"] == "cron:_refresh_cron"
        assert payload["scheduled"] == int(new_score)

        # The new replica's own schedule tick dedupes against the refreshed key.
        await w2.schedule()
        assert await redis_client.zscore(incomplete, job_id) == new_score

        # The peer still running the old expression ticks schedule() and must
        # NOT re-add its stale schedule (the refreshed key dedupes it).
        await w1.schedule()
        assert await redis_client.zscore(incomplete, job_id) == new_score
        assert await redis_client.zcard(incomplete) == 1
    finally:
        await _cleanup_test(redis_client, (q1, q2), (w1, w2), (None, None), abort_keys=("cron:_refresh_cron",))


async def test_shared_queue_job_is_executed_once_by_two_workers(saq_redis_url: str) -> None:
    """A job enqueued once is executed exactly ONCE across two polling workers."""
    name = _queue_name()
    redis_client = await _new_redis(saq_redis_url)
    q1 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    q2 = RedisQueue(await _new_redis(saq_redis_url), name=name)
    w1 = Worker(queue=q1, functions=[_record_job], concurrency=2)
    w2 = Worker(queue=q2, functions=[_record_job], concurrency=2)
    t1: asyncio.Task[Any] | None = None
    t2: asyncio.Task[Any] | None = None
    try:
        expected = [f"job-{i}" for i in range(8)]
        for marker in expected:
            await q1.enqueue("_record_job", marker=marker, timeout=30, heartbeat=10, retries=0, ttl=300)

        t1 = asyncio.create_task(w1.start())
        t2 = asyncio.create_task(w2.start())
        await _wait_until(lambda: len(_RECORDED) >= len(expected), budget_seconds=10.0)
        await asyncio.sleep(0.2)
        assert sorted(_RECORDED) == expected
        assert len(_RECORDED) == len(expected)
    finally:
        await _cleanup_test(redis_client, (q1, q2), (w1, w2), (t1, t2))


async def test_dispatcher_reconcile_lease_single_flight_across_clients(saq_redis_url: str) -> None:
    """Two Redis clients racing the FAR-3149 lease produce exactly one holder."""
    c1 = await _new_redis(saq_redis_url)
    c2 = await _new_redis(saq_redis_url)
    try:
        await c1.delete(DISPATCHER_RECONCILE_LOCK_KEY)
        first, second = await asyncio.gather(
            acquire_dispatcher_reconcile_lease(c1),
            acquire_dispatcher_reconcile_lease(c2),
        )
        tokens = [token for token in (first, second) if token is not None]
        assert len(tokens) == 1

        # Only the holder's compare-and-delete releases the lease; a foreign
        # token must leave it held.
        await release_dispatcher_reconcile_lease(c1 if first is not None else c2, "not-the-token")
        assert await c1.get(DISPATCHER_RECONCILE_LOCK_KEY) is not None
        await release_dispatcher_reconcile_lease(c1 if first is not None else c2, tokens[0])
        assert await c1.get(DISPATCHER_RECONCILE_LOCK_KEY) is None
    finally:
        with contextlib.suppress(Exception):
            await c1.delete(DISPATCHER_RECONCILE_LOCK_KEY)
        await c1.aclose()
        await c2.aclose()


async def test_notification_claim_is_once_only_across_clients(saq_redis_url: str) -> None:
    """Two clients racing the deadline-warning ``SET NX EX`` claim: one sender."""
    c1 = await _new_redis(saq_redis_url)
    c2 = await _new_redis(saq_redis_url)
    try:
        claim_id = uuid.uuid4()
        first, second = await asyncio.gather(
            _claim_deadline_warning(c1, claim_id),
            _claim_deadline_warning(c2, claim_id),
        )
        outcomes = [first, second]
        assert outcomes.count(True) == 1
        assert outcomes.count(False) == 1
    finally:
        await c1.aclose()
        await c2.aclose()
