"""FAR-2002 - a queued job hash is TTL'd only where a lost hash is recoverable.

The first change applied the status-gated queued TTL only in
``core.dispatch._enqueue_saq``. It was then extended to two more enqueue
paths, which surfaced the rule this module now pins:

* ``core.cron_helpers._enqueue_fire_job_async`` - the per-item trigger fire job.
  Cron/catch-up fires are repairable by ``_fire_missed_cron_epochs`` and
  polling/ongoing fires re-enqueue at the next interval, so the TTL is safe for
  them. Report fires have NO repair (``next_send_at`` is advanced before the
  enqueue, with no rollback and no missed-report scan), so the helper takes
  ``repairable=False`` for them and the hash stays unbounded while queued.
* ``core.saq_worker._enqueue_suite_run_execution`` - nothing reconciles a
  stranded ``pending`` ``CheckSuiteRun``, so its execution hash is deliberately NOT
  TTL'd either.

The TTL stays status-gated: the Lua script only expires a hash whose stored
status is ``queued``, so a job the worker has picked up (``active``) is never
expired.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import fakeredis.aioredis as fakeredis
import pytest

import farna.core.cron_helpers as ch
import farna.core.saq_worker as sw
from farna.core import dispatch


def _payload(status: str) -> str:
    return json.dumps({"function": "farna.core.saq_worker.execute_run", "status": status})


class _OpenFakeRedis(fakeredis.FakeRedis):
    """FakeRedis whose ``aclose`` is a no-op.

    ``_enqueue_suite_run_execution`` closes its Redis client in a ``finally``;
    the assertions run after it returns, so the fake server must stay usable.
    """

    async def aclose(self, close_connection_pool: bool | None = None) -> None:
        return None


class _FireQueue:
    """Stand-in for the SAQ ``RedisQueue`` handed to the cron enqueue helper."""

    def __init__(self, redis: _OpenFakeRedis, *, status: str = "queued", dedupe: bool = False, missing_on_dedupe: bool = False) -> None:
        self.redis = redis
        self._status = status
        self._dedupe = dedupe
        self._missing_on_dedupe = missing_on_dedupe

    async def enqueue(self, function: str, *, key: str, **kwargs: Any) -> Any:
        job_id = self.job_id(key)
        if not (self._dedupe and self._missing_on_dedupe):
            await self.redis.set(job_id, _payload(self._status))
        if self._dedupe:
            return None
        return SimpleNamespace(id=job_id)

    async def job(self, key: str) -> Any:
        if await self.redis.exists(self.job_id(key)):
            return SimpleNamespace(id=self.job_id(key))
        return None

    def job_id(self, key: str) -> str:
        return f"saq:job:fire:{key}"


class _SuiteQueue:
    """Stand-in for the SAQ ``RedisQueue`` built inside the suite enqueue."""

    def __init__(self, redis: _OpenFakeRedis, name: str | None = None) -> None:
        self.redis = redis
        self.name = name
        self.status = "queued"

    async def enqueue(self, function: str, *, key: str, **kwargs: Any) -> Any:
        job_id = self.job_id(key)
        await self.redis.set(job_id, _payload(self.status))
        return SimpleNamespace(id=job_id)

    def job_id(self, key: str) -> str:
        return f"saq:job:{self.name}:{key}"


# ---------------------------------------------------------------------------
# Trigger-fire enqueue (core.cron_helpers)
# ---------------------------------------------------------------------------


async def test_fire_enqueue_bounds_a_queued_job_hash() -> None:
    redis = _OpenFakeRedis()
    queue = _FireQueue(redis)

    job_id = await ch._enqueue_fire_job_async(queue, "farna.core.saq_worker.fire_cron_trigger", key="epoch-1")

    assert job_id == "saq:job:fire:epoch-1"
    assert await redis.ttl(job_id) == dispatch.SAQ_QUEUED_JOB_TTL


async def test_fire_enqueue_leaves_a_picked_up_job_alone() -> None:
    """The worker's dequeue transition to ``active`` must not acquire a TTL."""
    redis = _OpenFakeRedis()
    queue = _FireQueue(redis, status="active")

    job_id = await ch._enqueue_fire_job_async(queue, "farna.core.saq_worker.fire_cron_trigger", key="epoch-1")

    assert job_id == "saq:job:fire:epoch-1"
    assert await redis.ttl(job_id) == -1


async def test_fire_enqueue_bounds_a_hash_deduped_by_another_machine() -> None:
    """A deduped fire whose job still exists is treated as already handled."""
    redis = _OpenFakeRedis()
    await redis.set("saq:job:fire:epoch-1", _payload("queued"))
    queue = _FireQueue(redis, dedupe=True)

    job_id = await ch._enqueue_fire_job_async(queue, "farna.core.saq_worker.fire_cron_trigger", key="epoch-1")

    assert job_id == "saq:job:fire:epoch-1"
    assert await redis.ttl("saq:job:fire:epoch-1") == dispatch.SAQ_QUEUED_JOB_TTL


async def test_fire_enqueue_rejects_dedupe_without_a_job_record() -> None:
    """A missing deduped hash must roll back the scheduler epoch, not disappear."""
    redis = _OpenFakeRedis()
    queue = _FireQueue(redis, dedupe=True, missing_on_dedupe=True)

    with pytest.raises(RuntimeError, match="job record is missing"):
        await ch._enqueue_fire_job_async(queue, "farna.core.saq_worker.fire_cron_trigger", key="epoch-1")


async def test_report_fire_enqueue_is_not_bound() -> None:
    """A report fire has no repair path, so it must not take the queued TTL."""
    redis = _OpenFakeRedis()
    queue = _FireQueue(redis)

    job_id = await ch._enqueue_fire_job_async(
        queue,
        "farna.core.saq_worker.fire_report_trigger",
        key="epoch-1",
        repairable=False,
    )

    assert job_id == "saq:job:fire:epoch-1"
    assert await redis.ttl(job_id) == -1


def _cron_row(expression: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="trigger-1",
        pipeline_id="pipeline-1",
        cron_expression=expression,
        cron_timezone="UTC",
        run_kind="run",
        next_fire_at=datetime.now(UTC),
        last_fired_at=datetime.now(UTC),
    )


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        # FAR-2002 / FAR-3246: a shed hash is gone at ``cadence + 3600s`` past
        # the last fire, but the catch-up can re-fire the epoch only when BOTH
        # the hash AND the 4500s catch-up marker expire while the epoch is still
        # inside the ``min(48h, cadence * 3)`` window. The marker outlives the
        # window for every cadence below ``_CATCHUP_MARKER_TTL // 2`` = 2250s,
        # so the catch-up can NEVER re-fire those and the hash stays unbounded.
        # Every sample here is a UNIFORM cadence: the gap between consecutive
        # fires is the same wherever the wall clock happens to be. Irregular
        # expressions such as ``*/29`` (fires :00, :29, :58 - so :58 -> :00 is
        # only 120s) or ``*/31`` (fires :00, :31 - so :00 -> :31 is 1860s but
        # :31 -> :00 is 1740s) are NOT valid samples: ``_cron_cadence_seconds``
        # derives the period from ``prev -> next`` around ``now``, so their
        # verdict flips with the minute of the hour. The exact floor/ceiling
        # edges are probed in seconds by
        # ``test_repairable_boundaries_exact_seconds``.
        ("* * * * *", False),  # 60s  - window closes at 180s, hash dies at 3660s
        ("*/5 * * * *", False),  # 300s - window closes at 900s, hash dies at 3900s
        ("*/15 * * * *", False),  # 900s - window closes at 2700s, hash dies at 4500s
        # The derived floor/ceiling of the repairable interval (inclusive).
        ("*/30 * * * *", False),  # 1800s - below the 2250s marker floor: shed fire unreachable
        ("0 * * * *", True),  # 3600s - hourly, well inside the window
        ("0 0 * * *", True),  # 86400s - daily, still inside the 48h bound
        ("0 0 * * 0", False),  # 604800s - weekly, beyond the 48h bound
        ("0 0 1 * *", False),  # monthly - beyond the 48h bound
    ],
    ids=[
        "every-minute-60s",
        "every-5-min-300s",
        "every-15-min-900s",
        "30-min-below-floor",
        "hourly-3600s",
        "daily-86400s",
        "weekly-604800s",
        "monthly",
    ],
)
def test_cron_ttl_is_repairable_only_inside_the_catchup_window(expression: str, expected: bool) -> None:
    assert ch._cron_fire_ttl_is_repairable(_cron_row(expression), datetime.now(UTC)) is expected


def test_repairable_interval_requires_both_hash_and_marker_to_expire_in_window() -> None:
    """Pin the arithmetic, not just the sampled cadences above.

    A shed hash is repairable only when BOTH the hash-lifetime condition
    ``c + Q <= W(c)`` AND the marker-reachability condition ``c + M <= W(c)``
    hold: the epoch must still be eligible both when the shed hash disappears
    and when the catch-up marker expires. Because the marker is DERIVED from Q
    (FAR-3246) with M > Q, the marker condition is the binding LOWER bound and
    the hash-lifetime condition the binding upper bound.
    """
    queued_ttl = ch.SAQ_QUEUED_JOB_TTL
    bound = ch.CATCHUP_BOUND_SECONDS
    marker_ttl = ch._CATCHUP_MARKER_TTL
    in_flight = ch.FIRE_JOB_TIMEOUT * (ch.FIRE_JOB_RETRIES + 1)
    floor = ch._CATCHUP_REPAIRABLE_MIN_CADENCE
    ceiling = ch._CATCHUP_REPAIRABLE_MAX_CADENCE

    def window(cadence: int) -> int:
        return min(bound, cadence * 3)

    assert marker_ttl == queued_ttl + in_flight
    assert marker_ttl == 4500

    # The floor is the marker-reachability edge (M/2), which is tighter than the
    # hash-lifetime edge (Q/2). Because the marker now outlives the queue TTL
    # (M > Q), the marker is also the binding ceiling: the latest repairable
    # cadence is the one whose marker still expires inside the 48h bound, i.e.
    # B - M. Both edges are therefore derived from max(Q, M) so the close-out is
    # symmetric.
    assert marker_ttl // 2 == 2250
    assert floor == marker_ttl // 2
    assert floor == 2250  # 37.5 min
    assert floor > queued_ttl // 2
    assert ceiling == bound - marker_ttl
    assert ceiling == 168300  # 46.75 h

    # At the floor the marker expires exactly at the eligibility edge, so the
    # closed edge is repairable; one second lower and the marker outlives the
    # window (the shed fire could never be repaired).
    assert floor + marker_ttl == window(floor)
    assert (floor - 1) + marker_ttl > window(floor - 1)
    # The hash is still shed while the epoch is eligible at the floor too.
    assert floor + queued_ttl <= window(floor)

    # At the ceiling the marker (the last lifetime to expire) is shed exactly at
    # the 48h edge; one second above the marker outlives the bound, so a shed
    # fire could never be repaired. This is the symmetric upper assertion to the
    # floor's ``floor + M == W(floor)``.
    assert ceiling + marker_ttl == window(ceiling)
    assert (ceiling + 1) + marker_ttl > window(ceiling + 1)
    # The hash is still shed while the epoch is eligible at the ceiling too.
    assert ceiling + queued_ttl <= window(ceiling)

    # Repair reachability: an hourly cron's shed fire is still reached inside
    # its window; below the 2250s marker floor it would be lost, not duplicated.
    assert 3600 + marker_ttl <= window(3600)
    assert (floor - 1) + marker_ttl > window(floor - 1)


def test_marker_outlives_every_instant_a_queued_fire_job_can_start() -> None:
    """FAR-3246: the consumed-epoch marker must not expire while a job can start.

    The regression this pins: the marker used to be 960s — the worst-case
    in-flight window only — while a queued fire job's hash lives
    ``SAQ_QUEUED_JOB_TTL`` = 3600s. A job queued past 960s therefore lost its
    marker and ``_fire_missed_cron_epochs`` re-fired the epoch: two runs for one
    scheduled instant. The delays below are the ones the old constant
    duplicated at; every one must now be inside the marker.
    """
    latest_start = ch.SAQ_QUEUED_JOB_TTL
    in_flight = ch.FIRE_JOB_TIMEOUT * (ch.FIRE_JOB_RETRIES + 1)

    # Lower bound, taken from the constants themselves rather than from the
    # shipped expression, so a future tuning change that shortens the marker
    # (or drops its queue-TTL term) fails here.
    assert latest_start <= ch._CATCHUP_MARKER_TTL
    assert latest_start + in_flight <= ch._CATCHUP_MARKER_TTL

    # ...and exactly the tight bound: a marker longer than this is wasted
    # time in which a genuinely lost fire cannot be repaired.
    assert latest_start + in_flight == ch._CATCHUP_MARKER_TTL

    for delayed_start in (1200, 1800, latest_start):
        assert delayed_start < ch._CATCHUP_MARKER_TTL


async def test_marker_written_at_enqueue_refuses_a_catchup_claim_for_the_whole_queue_life() -> None:
    """FAR-3246 regression, behaviourally through the real Redis writes.

    The marker the normal enqueue path writes must still be live when a fire job
    has been queued for ``SAQ_QUEUED_JOB_TTL`` seconds (and for the in-flight
    budget after that start), so ``_claim_catchup_marker`` refuses the catch-up
    and the epoch cannot be fired a second time. At the old 960s TTL the key was
    already gone by then, which is exactly the duplicate this closes.
    """
    redis = _OpenFakeRedis(decode_responses=True)
    trigger_id = uuid.uuid4()
    epoch = 1_767_225_600
    await ch._mark_catchup_fired(redis, trigger_id, epoch)
    key = f"{ch._CATCHUP_MARKER_PREFIX}:{trigger_id}:{epoch}"

    remaining = await redis.ttl(key)
    in_flight = ch.FIRE_JOB_TIMEOUT * (ch.FIRE_JOB_RETRIES + 1)
    assert remaining >= ch.SAQ_QUEUED_JOB_TTL
    assert remaining >= ch.SAQ_QUEUED_JOB_TTL + in_flight
    assert remaining > 960  # the old TTL, which a queued job could outlive

    # While the marker is live the catch-up claim loses, so nothing re-fires.
    assert await ch._claim_catchup_marker(redis, trigger_id, epoch) is False


def test_uncomputable_cadence_is_not_repairable(monkeypatch: pytest.MonkeyPatch) -> None:
    """No derivable cadence means no provable repair path — keep the hash unbounded."""
    monkeypatch.setattr(ch, "_cron_cadence_seconds", lambda *args, **kwargs: None)

    assert ch._cron_fire_ttl_is_repairable(_cron_row("0 * * * *"), datetime.now(UTC)) is False


@pytest.mark.parametrize(
    ("cadence", "expected"),
    [
        (1799, False),  # well below the derived floor
        (1800, False),  # the OLD hash-lifetime floor — now below the marker floor
        (2249, False),  # just below the derived floor
        (2250, True),  # the floor itself (closed interval)
        (168300, True),  # the ceiling itself (closed interval)
        (168301, False),  # just above the derived ceiling
    ],
)
def test_repairable_boundaries_exact_seconds(monkeypatch: pytest.MonkeyPatch, cadence: int, expected: bool) -> None:
    """The edges are exact seconds — probe them without an exotic cron string."""
    monkeypatch.setattr(ch, "_cron_cadence_seconds", lambda *args, **kwargs: cadence)

    assert ch._cron_fire_ttl_is_repairable(_cron_row("0 * * * *"), datetime.now(UTC)) is expected


async def test_short_cadence_cron_fire_passes_repairable_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the call site: a */5 fire must NOT take the queued TTL.

    This is the FAR-2002 regression — the helper used to return True for every
    cadence <= 46.75h, so */5 (and * * * * *) took a 3600s TTL they had no repair
    path for.
    """
    enqueue = AsyncMock(return_value="job-1")
    monkeypatch.setattr(ch, "_enqueue_fire_job_async", enqueue)
    redis_client = AsyncMock()
    summary: dict[str, Any] = {"enqueue_failures": 0, "cron_enqueued": 0}

    ok = await ch._enqueue_cron_fire(
        SimpleNamespace(redis=redis_client),  # type: ignore[arg-type]
        redis_client,
        datetime.now(UTC),
        "org-1",
        _cron_row("*/5 * * * *"),
        None,
        set(),
        summary,
    )

    assert ok is True
    assert enqueue.call_args.kwargs["repairable"] is False


async def test_hourly_cron_fire_passes_repairable_true(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other side of the call site: an hourly fire keeps the TTL."""
    enqueue = AsyncMock(return_value="job-1")
    monkeypatch.setattr(ch, "_enqueue_fire_job_async", enqueue)
    redis_client = AsyncMock()
    summary: dict[str, Any] = {"enqueue_failures": 0, "cron_enqueued": 0}

    ok = await ch._enqueue_cron_fire(
        SimpleNamespace(redis=redis_client),  # type: ignore[arg-type]
        redis_client,
        datetime.now(UTC),
        "org-1",
        _cron_row("0 * * * *"),
        None,
        set(),
        summary,
    )

    assert ok is True
    assert enqueue.call_args.kwargs["repairable"] is True


async def test_short_cadence_catchup_fire_passes_repairable_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catch-up fire path uses the same classification (no second opinion)."""
    enqueue = AsyncMock(return_value="job-1")
    monkeypatch.setattr(ch, "_enqueue_fire_job_async", enqueue)
    redis_client = AsyncMock()
    summary: dict[str, Any] = {"enqueue_failures": 0, "cron_catchup_enqueued": 0}
    now = datetime.now(UTC)

    await ch._enqueue_catchup_fire(
        object(),  # type: ignore[arg-type]
        redis_client,
        SimpleNamespace(redis=redis_client),  # type: ignore[arg-type]
        "org-1",
        _cron_row("*/5 * * * *"),
        now,
        None,
        now,
        int(now.timestamp()),
        summary,
    )

    assert enqueue.call_args.kwargs["repairable"] is False


async def test_weekly_cron_fire_passes_repairable_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the cron call-site wiring: a long-cadence row opts OUT of the TTL."""
    enqueue = AsyncMock(return_value="job-1")
    monkeypatch.setattr(ch, "_enqueue_fire_job_async", enqueue)
    redis_client = AsyncMock()
    row = _cron_row("0 0 * * 0")
    summary: dict[str, Any] = {"enqueue_failures": 0, "cron_enqueued": 0}

    ok = await ch._enqueue_cron_fire(
        SimpleNamespace(redis=redis_client),  # type: ignore[arg-type]
        redis_client,
        datetime.now(UTC),
        "org-1",
        row,
        None,
        set(),
        summary,
    )

    assert ok is True
    assert enqueue.call_args.kwargs["repairable"] is False


async def test_report_due_row_passes_repairable_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the call-site wiring: the report path is the one that opts OUT."""
    enqueue = AsyncMock(return_value="job-1")
    monkeypatch.setattr(ch, "_enqueue_fire_job_async", enqueue)
    monkeypatch.setattr(ch, "_advance_report_next_send", AsyncMock(return_value=True))
    row = SimpleNamespace(id="report-1", cron_expression="0 * * * *", run_kind="run")
    summary: dict[str, Any] = {"report_due": 0, "report_enqueued": 0, "enqueue_failures": 0}

    await ch._process_one_due_report_row(object(), None, datetime.now(UTC), "org-1", row, summary)  # type: ignore[arg-type]

    assert enqueue.call_args.kwargs["repairable"] is False
    assert summary["report_enqueued"] == 1


# ---------------------------------------------------------------------------
# Suite-run execution enqueue (core.saq_worker)
# ---------------------------------------------------------------------------


def _patch_suite_enqueue(monkeypatch: pytest.MonkeyPatch, queue: _SuiteQueue, redis: _OpenFakeRedis) -> None:
    monkeypatch.setattr(sw, "aioredis", SimpleNamespace(from_url=lambda *args, **kwargs: redis))
    monkeypatch.setattr("saq.queue.redis.RedisQueue", lambda *args, **kwargs: queue)
    monkeypatch.setattr(
        sw,
        "get_settings",
        lambda: SimpleNamespace(
            redis_url="redis://localhost:6379/0",
            saq_runs_queue="runs",
            saq_redis_pool_size=5,
        ),
    )


@pytest.mark.parametrize("status", ["queued", "active"])
async def test_suite_enqueue_never_applies_the_queued_ttl(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    """No stranded-``pending`` ``CheckSuiteRun`` is ever reconciled, so no TTL here.

    The hash keeps whatever SAQ wrote (no expiry) in BOTH the queued and the
    already-picked-up case: the deliberate trade-off is an unbounded queue hash
    rather than a suite run silently lost forever.
    """
    redis = _OpenFakeRedis()
    queue = _SuiteQueue(redis, name="runs")
    queue.status = status
    _patch_suite_enqueue(monkeypatch, queue, redis)

    job_id = await sw._enqueue_suite_run_execution("suite-run-1", "org-1")

    assert job_id == "saq:job:runs:suite_run:suite-run-1"
    assert await redis.ttl(job_id) == -1
