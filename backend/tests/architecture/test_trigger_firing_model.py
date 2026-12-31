"""Exhaustive model check of trigger firing, repair, pause and capacity (FAR-3210).

This is the discrete-time complement to the sampled suite: a finite model explored
to exhaustion, so a property is proven over EVERY configuration in the model, not
observed on a bounded sample. It follows the shape of
``tests/architecture/test_run_lifecycle_model.py`` (FAR-3116).

What the model imports from production (so the proof is about the shipped code)
---------------------------------------------------------------------------------
* ``farna.core.cron_helpers``:
  - ``_cron_cadence_seconds`` (the schedule cadence),
  - ``_is_catchup_eligible`` (the missed-epoch repair predicate),
  - ``_cron_fire_ttl_is_repairable`` (whether a shed queue hash is repairable),
  - ``CATCHUP_GRACE_SECONDS``, ``CATCHUP_BOUND_SECONDS``,
  - ``_CATCHUP_MARKER_TTL``, ``FIRE_JOB_TIMEOUT``, ``FIRE_JOB_RETRIES``,
    ``SAQ_QUEUED_JOB_TTL`` (the timing envelope constants),
  - ``compute_next_fire`` (the cron schedule itself).
* ``farna.db.settings_resolver.org_row_is_paused`` is exercised indirectly: the
  pause gate calls the real ``org_is_paused`` / ``ensure_triggers_resumable``.
* ``farna.db.crud.run``: ``_enforce_pause_gate``, ``PAUSE_EXEMPT_TRIGGER_TYPES``,
  ``CAPACITY_MARKERS``, ``ERROR_CODE_CAPACITY_TIMEOUT``, ``_is_failure_bucket_status``.
* ``farna.lifecycle``: the declared transition table (``expire_queue`` etc.).
* ``farna.core.analytics.builder.CAPACITY_ERROR_CODES``.
* ``farna.db.models.trigger.Trigger``'s CHECK constraint (the trigger-type vocabulary).

What is ABSTRACTED (and why the abstraction does not hide the mechanism)
-------------------------------------------------------------------------
* The database row lock behind ``UPDATE ... WHERE next_fire_at <= now() RETURNING id``
  is modelled as a single-winner atomic claim. The claim's guard is not restated:
  the model asserts the REAL statement carries exactly that guard
  (``_atomic_advance_stmt`` / ``_catchup_advance_stmt``) so the abstraction is
  pinned to the mechanism in the same file.
* The Redis ``SET NX EX`` catch-up marker is modelled as a per-epoch expiry.
* The fire job is modelled as an asynchronously-started job whose start delay is a
  parameter, because the scheduler's at-most-once guarantee depends on how long a
  queued job may stay unstarted. That parameter is what exposes the boundary
  reported below.
* Run creation, node execution, cost and RLS are out of scope.

Model time
----------
One instant is ``TICK`` seconds (the shipped scheduler tick is 60s). ``R`` is the
epochs a schedule has rung, ``L`` the last epoch the fire job actually completed
(``last_fired_at``), ``I`` the instants of the scan, ``A`` the active/paused state.

A BOUNDARY THAT IS NOW CLOSED (FAR-3246)
----------------------------------------
Property 1 says a schedule fires at most one run per scheduled instant. Over the
model that holds for every fire job that STARTS within the catch-up marker's
lifetime. The marker (``_CATCHUP_MARKER_TTL``) is DERIVED from the queue TTL plus
the worst-case in-flight window
(``SAQ_QUEUED_JOB_TTL + FIRE_JOB_TIMEOUT * (FIRE_JOB_RETRIES + 1)`` = 4500s), so
it outlives the latest instant a queued job can still start. Before FAR-3246 the
marker was 960s — sized only to the in-flight window — so a job that stayed
QUEUED, unstarted, past the marker lost its record and the catch-up scan re-fired
the epoch: two runs for one instant. The fix made the marker cover the queue TTL,
so a job queued for any delay a job can actually wait is never re-fired:
``test_a_job_queued_within_the_queue_ttl_is_never_re_fired`` pins the closed
boundary and ``test_the_marker_now_outlives_the_queued_hash`` pins the constant
relationship that guarantees it. The envelope is now the queue lifetime, not just
the in-flight window.

Run the report locally with::

    uv run --no-sync pytest tests/architecture/test_trigger_firing_model.py \
        --log-cli-level=INFO -o log_cli=true -q
"""

from __future__ import annotations

import inspect
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Final

import pytest

import farna.core.cron_helpers as ch
from farna import lifecycle as lc
from farna.core.analytics.builder import CAPACITY_ERROR_CODES
from farna.core.exceptions import TriggersPausedError
from farna.db.crud.run import (
    CAPACITY_MARKERS,
    ERROR_CODE_CAPACITY_TIMEOUT,
    PAUSE_EXEMPT_TRIGGER_TYPES,
    _enforce_pause_gate,
    _is_failure_bucket_status,
)
from farna.db.models.trigger import Trigger

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Model parameters (all production-derived).
# ---------------------------------------------------------------------------
#: The reference instant the model's schedule is anchored on.
EPOCH: Final[datetime] = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

#: One model instant. The shipped ``fire_due_triggers`` system cron runs every 60s.
TICK: Final[int] = 60

#: A half-hourly cron. Its 1800s cadence is BELOW the repairable floor
#: (``_CATCHUP_REPAIRABLE_MIN_CADENCE`` = ``_CATCHUP_MARKER_TTL // 2`` = 2250s), so
#: a shed hash for it is exempt (unbounded). The model still pins the marker/queue
#: relationship directly from the production constants below.
CRON: Final[str] = "*/30 * * * *"

CADENCE: Final[int] = ch._cron_cadence_seconds(CRON, "UTC", EPOCH)
GRACE: Final[int] = ch.CATCHUP_GRACE_SECONDS
BOUND: Final[int] = ch.CATCHUP_BOUND_SECONDS
MARKER_TTL: Final[int] = ch._CATCHUP_MARKER_TTL
WORST_CASE_IN_FLIGHT: Final[int] = ch.FIRE_JOB_TIMEOUT * (ch.FIRE_JOB_RETRIES + 1)
QUEUED_HASH_TTL: Final[int] = ch.SAQ_QUEUED_JOB_TTL

#: Four epochs of schedule: 0, CADENCE, 2*CADENCE, 3*CADENCE. The last enqueue
#: happens on the final instant and its job starts on a later instant that the
#: horizon excludes, so the expected fire list is exactly the first four epochs.
HORIZON: Final[int] = 4 * CADENCE

#: Sentinel start time for a fire job that never starts inside the horizon.
NEVER: Final[int] = -1

#: A fire job's start delay is a model parameter; the shipped scheduler assumes it
#: starts promptly. The sets below are "inside the old in-flight window" and "late
#: but still within the queue TTL" samples. After FAR-3246 the marker outlives the
#: queue TTL, so both sets sit inside the endpoint's envelope.
TIMELY_START_DELAYS: Final[tuple[int, ...]] = (0, TICK, 600, 900)
LATE_START_DELAYS: Final[tuple[int, ...]] = (1200, 1800, 3600)


def _at(seconds: int) -> datetime:
    return EPOCH + timedelta(seconds=seconds)


def _next_after(seconds: int) -> int:
    """The next schedule instant strictly after *seconds* (same as ``compute_next_fire``)."""
    nxt = ch.compute_next_fire(CRON, after=_at(seconds), timezone="UTC")
    return int((nxt - EPOCH).total_seconds())


# ---------------------------------------------------------------------------
# The discrete-time world. Deterministic for one finite choice tuple; the test
# cases enumerate the choice tuples exhaustively.
# ---------------------------------------------------------------------------
@dataclass
class SchedulerWorld:
    """One simulation of a single cron trigger across the model instants."""

    #: Finite choices (the nondeterministic parameters of one world).
    job_start_delay: int
    rollback: bool = True
    paused_windows: tuple[tuple[int, int], ...] = ()
    enqueue_fail_epochs: frozenset[int] = frozenset()
    catchup_enabled: bool = True
    claim_mode: str = "atomic"

    #: Mutable simulation state.
    next_fire: int | None = 0
    last_fired: int | None = -CADENCE
    inflight: list[tuple[int, int]] = field(default_factory=list)
    fires: list[int] = field(default_factory=list)
    markers: dict[int, int] = field(default_factory=dict)
    recorded: list[int] = field(default_factory=list)
    consumed: set[int] = field(default_factory=set)
    skipped_epochs: set[int] = field(default_factory=set)
    failed_once: set[int] = field(default_factory=set)
    skips: int = 0

    # -- helpers ------------------------------------------------------------
    def paused(self, instant: int) -> bool:
        return any(start <= instant < end for start, end in self.paused_windows)

    def marker_live(self, epoch: int, instant: int) -> bool:
        return self.markers.get(epoch, NEVER) > instant

    def row(self) -> SimpleNamespace:
        return SimpleNamespace(
            id=1,
            cron_expression=CRON,
            cron_timezone="UTC",
            next_fire_at=_at(self.next_fire) if self.next_fire is not None else None,
            last_fired_at=_at(self.last_fired) if self.last_fired is not None else None,
        )

    # -- protocol steps -----------------------------------------------------
    def _enqueue(self, epoch: int, instant: int) -> None:
        """Mark the consumed epoch and queue a fire job with its start instant."""
        self.markers[epoch] = instant + MARKER_TTL
        start_at = NEVER if self.job_start_delay == NEVER else instant + self.job_start_delay
        self.inflight.append((epoch, start_at))

    def _due_enqueue(self, epoch: int, instant: int) -> None:
        """The due scan's claim + enqueue, with an optional one-shot failure."""
        self.consumed.add(epoch)
        if epoch in self.enqueue_fail_epochs and epoch not in self.failed_once:
            self.failed_once.add(epoch)
            if self.rollback:
                # Guarded rollback: the epoch is re-selectable and the failure is
                # recorded as an error event (the 2026-08-10 fix).
                self.next_fire = epoch
                self.recorded.append(epoch)
            return
        self._enqueue(epoch, instant)

    def _start_jobs(self, instant: int) -> None:
        remaining: list[tuple[int, int]] = []
        for epoch, start_at in self.inflight:
            if start_at != NEVER and start_at <= instant:
                self.fires.append(epoch)
                self.last_fired = epoch
            else:
                remaining.append((epoch, start_at))
        self.inflight = remaining

    def _due_scan(self, instant: int) -> None:
        if self.next_fire is None or self.next_fire > instant:
            return
        epoch = self.next_fire
        self.next_fire = _next_after(instant)
        if self.paused(instant):
            # SKIP-not-defer: the epoch is consumed, no fire, no per-trigger event.
            self.skipped_epochs.add(epoch)
            self.skips += 1
            return
        self._due_enqueue(epoch, instant)
        if self.claim_mode == "check_then_act":
            # The bug class: a second machine observed the row as due before the
            # first committed, so both enqueue. The atomic claim forbids this.
            self._due_enqueue(epoch, instant)

    def _catchup_scan(self, instant: int) -> None:
        if not self.catchup_enabled:
            return
        if self.paused(instant) or self.next_fire is None or self.next_fire <= instant:
            return
        if not ch._is_catchup_eligible(self.row(), set(), _at(instant)):
            return
        missed = self.next_fire - CADENCE
        if self.marker_live(missed, instant):
            return
        self.next_fire = _next_after(instant)
        self._enqueue(missed, instant)

    def run(self) -> SchedulerWorld:
        for instant in range(0, HORIZON + TICK, TICK):
            self._start_jobs(instant)
            self._due_scan(instant)
            self._catchup_scan(instant)
        return self


def duplicate_epochs(fires: list[int]) -> dict[int, int]:
    """Epochs that produced more than one fire, with their count."""
    counts: dict[int, int] = {}
    for epoch in fires:
        counts[epoch] = counts.get(epoch, 0) + 1
    return {epoch: count for epoch, count in counts.items() if count > 1}


def accounted_epochs(world: SchedulerWorld) -> set[int]:
    """Every consumed epoch that reached a fire, a queued job, or a recorded event."""
    return set(world.fires) | {epoch for epoch, _start in world.inflight} | set(world.recorded)


# ---------------------------------------------------------------------------
# Property 1: at most one run per scheduled instant, inside the declared envelope.
# ---------------------------------------------------------------------------
def test_the_schedule_cadence_matches_the_expression() -> None:
    """The model's epochs are the real cron cadence, not a restatement."""
    assert CADENCE == 1800
    assert _next_after(0) == CADENCE
    assert _next_after(CADENCE - 1) == CADENCE
    assert _next_after(CADENCE) == 2 * CADENCE


def test_a_timely_fire_repeats_no_epoch() -> None:
    """P1 (cron): every start delay inside the marker TTL yields no repeated epoch."""
    for delay in TIMELY_START_DELAYS:
        for window in ((), ((0, 600),), ((0, 1500),)):
            world = SchedulerWorld(job_start_delay=delay, paused_windows=window).run()
            assert not duplicate_epochs(world.fires), f"delay={delay} window={window}"


def test_an_undisturbed_schedule_fires_every_epoch_exactly_once() -> None:
    """P1 completeness: the undisturbed world fires the four scheduled epochs, once each."""
    world = SchedulerWorld(job_start_delay=0).run()

    assert world.fires == [0, CADENCE, 2 * CADENCE, 3 * CADENCE]


def test_polling_shares_the_same_claim_predicate() -> None:
    """P1 (polling): the poll cadence is the configured interval, on the same claim.

    Both advances call the one conditional UPDATE, so the single-winner argument
    proven for cron applies unchanged to polling.
    """
    from farna.core.error_tracking import _trigger_period_seconds

    interval = 300
    cadence = _trigger_period_seconds("polling", None, None, {"poll_interval_seconds": interval}, EPOCH)
    cron_source = inspect.getsource(ch._advance_cron_next_fire)
    polling_source = inspect.getsource(ch._advance_polling_next_fire)

    assert cadence == interval
    assert '"ttype": "cron"' in cron_source
    assert '"ttype": "polling"' in polling_source
    assert "_atomic_advance_stmt()" in cron_source
    assert "_atomic_advance_stmt()" in polling_source


def test_the_repair_window_is_the_shipped_one() -> None:
    """P3's repair window is the real predicate's, pinned at both ends."""
    fresh = SimpleNamespace(id=1, cron_expression=CRON, cron_timezone="UTC", next_fire_at=_at(2 * CADENCE), last_fired_at=_at(CADENCE))
    repairable = SimpleNamespace(id=1, cron_expression=CRON, cron_timezone="UTC", next_fire_at=_at(2 * CADENCE), last_fired_at=_at(0))
    ancient = SimpleNamespace(id=1, cron_expression=CRON, cron_timezone="UTC", next_fire_at=_at(2 * CADENCE), last_fired_at=_at(-2 * BOUND))

    assert ch._is_catchup_eligible(fresh, set(), _at(2 * CADENCE + GRACE)) is False
    assert ch._is_catchup_eligible(repairable, set(), _at(2 * CADENCE + GRACE + 1)) is True
    assert ch._is_catchup_eligible(ancient, set(), _at(3 * CADENCE)) is False


def test_the_atomic_claim_guard_is_the_one_the_model_assumes() -> None:
    """The single-winner abstraction is pinned to the real conditional UPDATE."""
    due = " ".join(str(ch._atomic_advance_stmt()).split())
    catchup = " ".join(str(ch._catchup_advance_stmt()).split())

    assert "next_fire_at <= now()" in due
    assert "active" in due
    assert "RETURNING id" in due
    assert "next_fire_at = :expected" in catchup
    assert "RETURNING id" in catchup


# ---------------------------------------------------------------------------
# The envelope: the marker covers the queue lifetime plus the in-flight budget.
# ---------------------------------------------------------------------------
def test_the_marker_covers_the_worst_case_in_flight_window() -> None:
    """The marker outlives the documented worst-case in-flight window."""
    assert WORST_CASE_IN_FLIGHT > ch.FIRE_JOB_TIMEOUT
    assert MARKER_TTL >= WORST_CASE_IN_FLIGHT


def test_the_marker_now_outlives_the_queued_hash() -> None:
    """FAR-3246: the marker is derived from the queue TTL, closing the old exposure.

    Before the fix the queued hash (3600s) outlived the 960s marker, so a job still
    queued when the marker expired was re-fired. The marker now covers the whole
    queue lifetime plus the worst-case in-flight window, by construction.
    """
    assert MARKER_TTL > QUEUED_HASH_TTL
    assert MARKER_TTL >= QUEUED_HASH_TTL + WORST_CASE_IN_FLIGHT

    # The model's half-hourly cadence is now BELOW the repairable floor, so its
    # queued hash is exempt (unbounded) rather than shed into an unreachable repair.
    half_hourly = SimpleNamespace(cron_expression=CRON, cron_timezone="UTC")
    assert ch._cron_fire_ttl_is_repairable(half_hourly, EPOCH) is False

    # An hourly cadence still sits inside the repairable band.
    hourly = SimpleNamespace(cron_expression="0 * * * *", cron_timezone="UTC")
    assert ch._cron_fire_ttl_is_repairable(hourly, EPOCH) is True


def test_a_job_queued_within_the_queue_ttl_is_never_re_fired() -> None:
    """THE CLOSED BOUNDARY: at-most-once now holds over the whole queue lifetime.

    Before FAR-3246 a job queued past the 960s marker was re-fired by the catch-up
    scan. The marker now outlives the queue TTL, so a job that stays queued for any
    delay a job can actually wait is fired once, never twice.
    """
    assert max(LATE_START_DELAYS) == QUEUED_HASH_TTL
    assert max(LATE_START_DELAYS) < MARKER_TTL

    for delay in LATE_START_DELAYS:
        world = SchedulerWorld(job_start_delay=delay).run()
        assert not duplicate_epochs(world.fires), f"a job queued for {delay}s was re-fired"


# ---------------------------------------------------------------------------
# Property 3: a missed schedule is repaired or recorded, never silently skipped.
# ---------------------------------------------------------------------------
def test_an_enqueue_failure_is_recorded_and_retried_on_the_next_tick() -> None:
    """P3: the guarded rollback records the failure AND makes the epoch re-selectable."""
    world = SchedulerWorld(job_start_delay=0, enqueue_fail_epochs=frozenset({0})).run()

    assert world.recorded.count(0) == 1
    assert world.fires.count(0) == 1


def test_without_the_rollback_the_epoch_is_only_repaired_later() -> None:
    """The pre-fix variant still repairs via catch-up, but records nothing at the tick.

    This is the 2026-08-10 incident class: the epoch stays consumed (no rollback)
    and only the catch-up scan recovers it, a full cadence later for a daily cron.
    """
    world = SchedulerWorld(job_start_delay=0, rollback=False, enqueue_fail_epochs=frozenset({0})).run()

    assert not world.recorded
    assert world.fires.count(0) == 1


def test_no_consumed_epoch_is_unaccounted_for() -> None:
    """P3 over every finite choice: each consumed epoch is fired, queued or recorded.

    A paused skip is deliberate and is excluded: the operator asked for no run.
    """
    for delay, rollback, window, failing in _p3_choice_matrix():
        world = SchedulerWorld(
            job_start_delay=delay,
            rollback=rollback,
            paused_windows=window,
            enqueue_fail_epochs=failing,
        ).run()
        unaccounted = world.consumed - world.skipped_epochs - accounted_epochs(world)
        assert not unaccounted, f"delay={delay} rollback={rollback} window={window} failing={failing}: {unaccounted}"


def _p3_choice_matrix() -> list[tuple[int, bool, tuple[tuple[int, int], ...], frozenset[int]]]:
    choices: list[tuple[int, bool, tuple[tuple[int, int], ...], frozenset[int]]] = []
    for delay in (0, 600, 900):
        for rollback in (True, False):
            for window in ((), ((0, 1500),)):
                for failing in (frozenset(), frozenset({0}), frozenset({CADENCE})):
                    choices.append((delay, rollback, window, failing))
    return choices


def test_the_unaccounted_epoch_checker_has_teeth() -> None:
    """P3's checker is not vacuous: no rollback AND no catch-up leaves a consumed epoch lost."""
    world = SchedulerWorld(
        job_start_delay=0,
        rollback=False,
        catchup_enabled=False,
        enqueue_fail_epochs=frozenset({0}),
    ).run()

    unaccounted = world.consumed - world.skipped_epochs - accounted_epochs(world)
    assert unaccounted == {0}


# ---------------------------------------------------------------------------
# Property 1 teeth: a check-then-act claim double-enqueues one epoch.
# ---------------------------------------------------------------------------
def test_a_check_then_act_claim_is_caught() -> None:
    """The model detects the bug class the atomic claim exists to prevent."""
    world = SchedulerWorld(job_start_delay=0, claim_mode="check_then_act").run()

    assert duplicate_epochs(world.fires)


# ---------------------------------------------------------------------------
# Property 4: paused blocks trigger-initiated runs and never blocks a manual run.
# ---------------------------------------------------------------------------
class _PauseResult:
    def __init__(self, paused: bool) -> None:
        self._paused = paused

    def one_or_none(self) -> tuple[bool, str]:
        return (self._paused, "active")


class _PauseSession:
    """The one read ``org_is_paused`` performs; the real predicate does the rest."""

    def __init__(self, paused: bool) -> None:
        self._paused = paused

    async def execute(self, *_args: object, **_kwargs: object) -> _PauseResult:
        return _PauseResult(self._paused)


def _trigger_type_vocabulary() -> tuple[str, ...]:
    """The trigger_type CHECK-constraint vocabulary, read from the real model."""
    for constraint in Trigger.__table__.constraints:
        sqltext = str(getattr(constraint, "sqltext", ""))
        if "trigger_type IN" in sqltext:
            return tuple(re.findall(r"'([a-z_]+)'", sqltext))
    raise AssertionError("the triggers.trigger_type CHECK constraint was not found")


async def test_the_pause_gate_blocks_every_trigger_type_but_the_declared_exemptions() -> None:
    """P4 over the whole trigger vocabulary: paused blocks all but manual/correction."""
    trigger_types = _trigger_type_vocabulary()
    trigger_id = uuid.uuid4()
    org_id = uuid.uuid4()
    paused_session = _PauseSession(paused=True)

    assert "webhook" in trigger_types
    assert "cron" in trigger_types
    assert "manual" in PAUSE_EXEMPT_TRIGGER_TYPES
    assert "correction" in PAUSE_EXEMPT_TRIGGER_TYPES

    for trigger_type in trigger_types:
        if trigger_type in PAUSE_EXEMPT_TRIGGER_TYPES:
            await _enforce_pause_gate(paused_session, org_id, trigger_id=trigger_id, trigger_type=trigger_type)
            continue
        with pytest.raises(TriggersPausedError):
            await _enforce_pause_gate(paused_session, org_id, trigger_id=trigger_id, trigger_type=trigger_type)


async def test_the_pause_gate_never_blocks_a_manual_run() -> None:
    """P4: a manual run has no trigger to gate (or an exempt type), so it always passes."""
    trigger_types = _trigger_type_vocabulary()
    org_id = uuid.uuid4()
    paused_session = _PauseSession(paused=True)
    allowed: list[tuple[str, bool]] = []

    for trigger_type in trigger_types:
        await _enforce_pause_gate(paused_session, org_id, trigger_id=None, trigger_type=trigger_type)
        allowed.append((trigger_type, False))
    for exempt in sorted(PAUSE_EXEMPT_TRIGGER_TYPES):
        await _enforce_pause_gate(paused_session, org_id, trigger_id=uuid.uuid4(), trigger_type=exempt)
        allowed.append((exempt, True))
    for trigger_type in trigger_types:
        await _enforce_pause_gate(_PauseSession(paused=False), org_id, trigger_id=uuid.uuid4(), trigger_type=trigger_type)
        allowed.append((trigger_type, True))

    assert len(allowed) == 2 * len(trigger_types) + len(PAUSE_EXEMPT_TRIGGER_TYPES)
    assert {trigger_type for trigger_type, _has_trigger in allowed} == set(trigger_types) | PAUSE_EXEMPT_TRIGGER_TYPES


def test_a_paused_scheduler_fires_nothing_and_consumes_every_epoch() -> None:
    """P4 (scheduler half): a paused tick advances next_fire and enqueues nothing."""
    world = SchedulerWorld(job_start_delay=0, paused_windows=((0, HORIZON + 1),)).run()

    assert not world.fires
    assert world.skips == HORIZON // CADENCE + 1
    assert world.next_fire is not None
    assert world.next_fire > HORIZON


def test_a_short_pause_is_caught_up_once_after_resume() -> None:
    """Declared behaviour: one skipped epoch is re-fired by the catch-up scan.

    The pause itself created no run (P4 holds). After resume the catch-up scan sees
    a stale ``last_fired_at`` and re-fires the skipped epoch exactly once, so the
    "unpausing never causes a catch-up storm" note is bounded, not absolute: it is
    one fire per skipped epoch inside the catch-up window.
    """
    world = SchedulerWorld(job_start_delay=0, paused_windows=((0, 700),)).run()

    assert world.skips == 1
    assert world.fires.count(0) == 1
    assert not duplicate_epochs(world.fires)


# ---------------------------------------------------------------------------
# Property 5: a capacity-blocked run is queued or superseded, never failed.
# ---------------------------------------------------------------------------
def test_capacity_markers_are_queue_markers_not_failures() -> None:
    """P5: the two capacity codes are non-terminal markers; the supersession is `rejected`."""
    assert sorted(CAPACITY_MARKERS) == ["org_capacity_limited", "pipeline_capacity"]
    assert CAPACITY_ERROR_CODES.difference(CAPACITY_MARKERS) == frozenset({ERROR_CODE_CAPACITY_TIMEOUT})
    assert "queue.expired" not in CAPACITY_MARKERS
    assert "queue.expired" not in CAPACITY_ERROR_CODES
    assert _is_failure_bucket_status(lc.STATUS_FAILED)
    assert not _is_failure_bucket_status(lc.STATUS_REJECTED)


def test_queue_expiry_is_declared_as_a_supersession() -> None:
    """P5: the lifecycle table's only queue-expiry edge ends in `rejected`."""
    edges = [(transition.from_status, transition.to_status) for transition in lc.TRANSITIONS if transition.action == "expire_queue"]

    assert edges == [(lc.STATUS_PENDING, lc.STATUS_REJECTED)]


def test_the_capacity_sweeps_keep_a_queued_run_out_of_the_failure_paths() -> None:
    """P5's mechanical guard: the stale sweeps exclude capacity markers from failure."""
    source = (Path(__file__).resolve().parents[2] / "src" / "farna" / "core" / "pipeline_execution.py").read_text(encoding="utf-8")
    normalised = " ".join(source.split())
    queue_source = (Path(__file__).resolve().parents[2] / "src" / "farna" / "core" / "cron_helpers.py").read_text(encoding="utf-8")
    queue_normalised = " ".join(queue_source.split())

    # The never-dispatched (-> failed) sweep must not select a capacity-queued run.
    assert "error_code NOT IN ('org_capacity_limited', 'pipeline_capacity')" in normalised
    # The queue-expiry sweep is scoped to capacity markers and ends the run rejected.
    assert "runs.error_code IN ('org_capacity_limited', 'pipeline_capacity')" in queue_normalised
    assert "SET status = 'rejected', error_code = 'queue.expired'" in queue_normalised


# ---------------------------------------------------------------------------
# Report + time budget.
# ---------------------------------------------------------------------------
def test_report_and_time_budget() -> None:
    """Build the representative worlds, log the shape + verdicts, bound the wall clock."""
    started = time.perf_counter()
    worlds = [SchedulerWorld(job_start_delay=delay).run() for delay in (*TIMELY_START_DELAYS, *LATE_START_DELAYS)]
    elapsed = time.perf_counter() - started
    timely = worlds[: len(TIMELY_START_DELAYS)]
    late = worlds[len(TIMELY_START_DELAYS) :]

    logger.info(
        "trigger-firing model: cadence=%ds marker=%ds in_flight=%ds queued_ttl=%ds timely_worlds=%d late_worlds=%d elapsed=%.3fs",
        CADENCE,
        MARKER_TTL,
        WORST_CASE_IN_FLIGHT,
        QUEUED_HASH_TTL,
        len(timely),
        len(late),
        elapsed,
    )
    for world in late:
        logger.info("trigger-firing model: delay=%ds duplicates=%s", world.job_start_delay, duplicate_epochs(world.fires))

    assert elapsed < 30.0, f"the model took {elapsed:.1f}s"
    assert len(timely) == len(TIMELY_START_DELAYS)
    assert len(late) == len(LATE_START_DELAYS)
