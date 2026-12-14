"""Fleet admission / queueing / lease model — the engine behind FAR-3295.

This is a SUPPORT module (not a test module): it is imported by
``test_run_admission_fleet_model.py`` (the property checks and the differential)
and by ``test_run_admission_wiring.py`` (the conformance pins). The design
record lives in ``docs/architecture/run-admission-fleet-model.md``; every test
that exercises this engine names that document, and the document names each
property and the test that proves it (the bidirectional map is itself checked).

Why a model, and what it is the complement of
---------------------------------------------
``test_run_lifecycle_model.py`` proved that a SINGLE run cannot strand: its
``(status, gate)`` relation is exhausted and every reachable state makes forward
progress. That model deliberately excluded the fleet-level machinery — the
enqueue, the claim, the capacity demote, the queue reaper, the reserved sandbox
lease and the at-most-once ownership of one attempt. This module models that gap
with two small, exhaustive state graphs over the declared machinery (never a
second implementation — the vocabulary and the load-bearing constants are
imported from production, and ``test_run_admission_wiring`` pins the production
predicate shapes this model assumes):

* :func:`explore_fleet` — a FLEET of at most :data:`FLEET_CAP` runs whose
  admission, queueing and ownership share pipeline and org capacity. Proves the
  ownership fence (P1), totality and operative liveness (P2), the queue
  supersession guard (P2-safety, P3) and the capacity bound.
* :func:`explore_lease` — a tiny run-level fragment carrying the heartbeat
  staleness and the sandbox ``sandbox_dispatch_state`` lease, so the
  reservation (P5) and the heartbeat-stale reset can be checked without crossing
  them with every fleet shape.

The modelled mechanism (mirrors the production shape)
-----------------------------------------------------
Admission at enqueue (``core.dispatch.dispatch_run``) checks terminal refusal,
pipeline ``max_concurrent_runs``, the org ``run_concurrency_limit`` and a
saturation gate, then stamps ``dispatched_at``, then enqueues under a
(suffixed-for-recovery) job key, then records ``dispatcher`` + a fresh
``claim_token`` — each in a SEPARATE transaction. So "dispatched_at set, no job",
"job enqueued, dispatcher not recorded" and "enqueue failed" are real states with
their own reconcile arms. The claim (``pipeline_execution.claim_run_async``) moves
the run ``running`` and rotates the token; ``_claim_under_capacity`` then counts
the pipeline/org occupancy EXCLUDING the run itself and either admits or demotes
it back to ``pending`` with a :data:`CAPACITY_MARKERS` code. A demoted run keeps
``dispatcher='saq'`` and its capacity marker (the claim clears neither), so once
re-dispatched and re-claimed a run can be ``running`` WHILE still carrying a
marker — which is exactly why the queue-expiry reaper must keep its
``status = 'pending'`` guard (the ``expiry_no_pending_guard`` differential).

The recovery job key is modelled as a boolean ``job`` ("a live SAQ job exists"):
a re-dispatch ALWAYS produces a live job (it enqueues under a FRESH suffix, so
SAQ's unsuffixed-key dedupe never suppresses it), while the ordinary enqueue
produces at most one. This is load-bearing: the reap of a stranded foreign
dispatcher and the ``pending + dispatcher='saq'`` re-enqueue leg both depend on a
job being absent under the UNSUFFIXED key while a recovery job may live under a
suffix. Collapsing the key to "the dispatcher is set" would prove a duplicate-
enqueue property that is false and lose the real at-most-once argument.

The clock assumption
--------------------
Production resolves every staleness / age bound against the DATABASE clock
(``now()`` in SQL, ``datetime.now(UTC)`` in the sweeps); each model has ONE
monotonic clock, abstracted as an ``age`` move. Every reaper here is AGE-gated in
production ("older than T"), and the model treats "aged" as reachable for any
timely-eligible shape — i.e. it checks EVENTUAL totality/liveness, not a fixed
wall-clock. ``test_run_admission_wiring`` pins that the age anchors really are the
database clock (``created_at < now() - ...`` / ``COALESCE(heartbeat_at, ...) <
:cutoff``), because the single-clock assumption is only sound while that holds.
The liveness BOUND is therefore eventual with a fleet-dependent constant
(:func:`liveness_bound_seconds`), never a fixed number.

Out of the model
----------------
The HITL gate relation (the run-lifecycle model and the stateful integration test
cover claim/decide/resume), node execution internals, cost arithmetic, the graph
compiler, and the DB mechanics (RLS, the conditional UPDATE, the CHECK
constraint, isolation). Those remain covered by the sampled integration test and
the predicate pins.

The fail-open capacity read is DECLARED, not assumed away
---------------------------------------------------------
``acquire_runner_dispatch_slot`` fails open on a database error, so a capacity
read can admit at cap. :data:`GATE_ERROR_ADMITS` models that as an explicit
assumption: on the modelled (non-error) path admission is the real gate, and the
safety properties hold; with the assumption flipped, admission admits
unconditionally and the capacity bound is deliberately NOT claimed (fail-open is a
degradation outside the proof's scope). ``test_gate_error_is_a_declared_fail_open``
pins both halves so the assumption can never be silently assumed true.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from collections.abc import Iterator
from typing import Final, NamedTuple

from farna import lifecycle as lc
from farna.core.dispatch import SAQ_QUEUED_JOB_TTL, SAQ_RUN_TIMEOUT
from farna.core.run_admission import TRIGGER_PENDING_SLOT_GRACE_SECONDS

# ---------------------------------------------------------------------------
# The finite model's parameters.
# ---------------------------------------------------------------------------
#: The maximum number of runs a fleet Configuration may hold.
FLEET_CAP: Final[int] = 3

#: Per-pipeline ``max_concurrent_runs``. Pipeline 0 is PIPELINE-bound (cap 1);
#: pipeline 1 is ORG-bound below.
PIPELINE_CAP: Final[dict[int, int]] = {0: 1, 1: 2}

#: Per-org ``run_concurrency_limit``. Org 1 binds pipeline 1 at 1, so the model
#: exercises a pipeline-bound gate (pipeline 0) AND an org-bound gate (pipeline 1)
#: — the self-credit rule must hold at both scopes.
ORG_LIMIT: Final[dict[int, int]] = {0: 2, 1: 1}

#: Which org each pipeline lives in.
PIPELINE_ORG: Final[dict[int, int]] = {0: 0, 1: 1}

#: Pipeline 0 has a FINITE ``queue_timeout_seconds``; pipeline 1 has NULL (the
#: deliberately unbounded queue the ticket requires the property to EXCLUDE).
QUEUE_TIMEOUT_FINITE: Final[dict[int, bool]] = {0: True, 1: False}

#: A pipeline may not accumulate more than this many runs — a realistic bound
#: (backpressure keeps a queue near the admission rate) that keeps the explored
#: multiset finite and small without weakening any property.
RUNS_PER_PIPELINE_CAP: Final[int] = 2

#: Statuses that occupy a PIPELINE execution slot (``count_active_runs_for_pipeline``
#: with ``include_pending=False`` uses exactly this projection).
PIPELINE_HOLDERS: Final[frozenset[str]] = frozenset(lc.PIPELINE_CAPACITY_STATUSES)

#: Statuses that occupy an ORG execution slot (``count_active_runs_for_org`` with
#: ``include_pending=False``) — every non-terminal status except an unclaimed
#: ``pending`` run.
ORG_HOLDERS: Final[frozenset[str]] = frozenset(lc.ACTIVE_RUN_STATUSES - lc.QUEUED_STATUSES)

#: The fail-open capacity read (:data:`GATE_ERROR_ADMITS`) — declared, see the
#: module docstring. The proofs are run with it OFF (the real gate); a test flips
#: it to show the fail-open over-admits and is therefore out of the bound's scope.
GATE_ERROR_ADMITS: Final[bool] = False

# -- marker codes -----------------------------------------------------------
MARKER_NONE: Final[str] = "n"
MARKER_ORG: Final[str] = "o"
MARKER_PIPELINE: Final[str] = "p"
MARKERS: Final[frozenset[str]] = frozenset({MARKER_NONE, MARKER_ORG, MARKER_PIPELINE})

# -- phase codes ------------------------------------------------------------
PHASE_PRE: Final[str] = "pre"
PHASE_NODE: Final[str] = "node"

# -- dispatcher codes -------------------------------------------------------
DISPATCHER_NULL: Final[str] = "n"
DISPATCHER_SAQ: Final[str] = "s"
DISPATCHER_FOREIGN: Final[str] = "f"
DISPATCHER_ENQUEUE_FAILED: Final[str] = "e"

# -- owner codes ------------------------------------------------------------
OWNER_NONE: Final[str] = "n"
OWNER_A: Final[str] = "a"
OWNER_B: Final[str] = "b"

# -- heartbeat buckets (lease fragment) -------------------------------------
HB_FRESH: Final[str] = "f"
HB_STALE: Final[str] = "s"

# -- reservation codes (lease fragment) -------------------------------------
RESERVATION_NONE: Final[str] = "n"
RESERVATION_SCRIPT: Final[str] = "x"
LIVE_RESERVATIONS: Final[frozenset[str]] = frozenset({RESERVATION_SCRIPT})

#: Variant names. The shipped model is "shipped"; the rest are the wrong
#: semantics the differential proves must fail.
VARIANT_SHIPPED: Final[str] = "shipped"
VARIANT_EXPIRY_NO_PENDING_GUARD: Final[str] = "expiry_no_pending_guard"
VARIANT_REDISPATCH_IGNORES_RESERVATION: Final[str] = "redispatch_ignores_reservation"
VARIANT_ADMISSION_NO_SELF_CREDIT: Final[str] = "admission_no_self_credit"
VARIANTS: Final[tuple[str, ...]] = (
    VARIANT_SHIPPED,
    VARIANT_EXPIRY_NO_PENDING_GUARD,
    VARIANT_REDISPATCH_IGNORES_RESERVATION,
    VARIANT_ADMISSION_NO_SELF_CREDIT,
)

_PENDING: Final[str] = lc.STATUS_PENDING
_RUNNING: Final[str] = lc.STATUS_RUNNING


# ===========================================================================
# The fleet run + its canonicalisation.
# ===========================================================================
class Run(NamedTuple):
    """One run's admission/ownership state in the fleet model."""

    status: str
    pipeline: int
    owner: str
    marker: str
    phase: str
    dispatched: int
    dispatcher: str
    job: int
    claim_count: int


def _canonicalise(run: Run) -> Run:
    """Collapse fields that are not meaningful for *run*'s status."""
    if run.status in lc.TERMINAL_STATUSES:
        return Run(run.status, run.pipeline, OWNER_NONE, MARKER_NONE, PHASE_PRE, 0, DISPATCHER_NULL, 0, 0)
    if run.status == _RUNNING:
        # A running run has consumed its job; it keeps its owner, marker and phase.
        return Run(_RUNNING, run.pipeline, run.owner if run.owner in (OWNER_A, OWNER_B) else OWNER_NONE, run.marker, run.phase, 1, run.dispatcher, 0, 1)
    # pending — keep marker/phase so a buggy demote or re-dispatch shows.
    return Run(_PENDING, run.pipeline, OWNER_NONE, run.marker, run.phase, run.dispatched, run.dispatcher, run.job, run.claim_count)


def canonical(runs: list[Run]) -> tuple[Run, ...]:
    return tuple(sorted(_canonicalise(run) for run in runs))


Config = tuple[Run, ...]


# ===========================================================================
# Capacity: the two-scope admission the self-credit rule applies to.
# ===========================================================================
def _pipeline_holders(config: Config, pipeline: int, exclude_index: int) -> int:
    return sum(1 for index, run in enumerate(config) if index != exclude_index and run.pipeline == pipeline and run.status in PIPELINE_HOLDERS)


def _org_holders(config: Config, org: int, exclude_index: int) -> int:
    return sum(1 for index, run in enumerate(config) if index != exclude_index and PIPELINE_ORG[run.pipeline] == org and run.status in ORG_HOLDERS)


def _admission_counts(config: Config, index: int, *, self_credit: bool) -> tuple[int, int, int, int]:
    """Return ``(pipeline_used, pipeline_cap, org_used, org_limit)`` for *index*.

    With *self_credit* (the shipped rule) the moving run is excluded from both
    counts. Without it the moving run is counted too — the ``_claim_under_capacity``
    bug where a freshly-claimed run counts its OWN ``running`` row and refuses
    itself at ``cap - 1``.
    """
    run = config[index]
    pipeline = run.pipeline
    org = PIPELINE_ORG[pipeline]
    pipeline_used = _pipeline_holders(config, pipeline, index)
    org_used = _org_holders(config, org, index)
    if not self_credit:
        pipeline_used += 1
        org_used += 1
    return pipeline_used, PIPELINE_CAP[pipeline], org_used, ORG_LIMIT[org]


def _admitted(config: Config, index: int, variant: str) -> bool:
    if GATE_ERROR_ADMITS:
        return True  # fail-open: the read errored and the gate admits (declared assumption)
    self_credit = variant != VARIANT_ADMISSION_NO_SELF_CREDIT
    pipeline_used, pipeline_cap, org_used, org_limit = _admission_counts(config, index, self_credit=self_credit)
    return pipeline_used < pipeline_cap and org_used < org_limit


def _decline_marker(config: Config, index: int, variant: str) -> str:
    self_credit = variant != VARIANT_ADMISSION_NO_SELF_CREDIT
    pipeline_used, pipeline_cap, _org_used, _org_limit = _admission_counts(config, index, self_credit=self_credit)
    return MARKER_PIPELINE if pipeline_used >= pipeline_cap else MARKER_ORG


# ===========================================================================
# The fleet moves.
# ===========================================================================
def _with(config: Config, index: int, run: Run) -> Config:
    runs = list(config)
    runs[index] = run
    return canonical(runs)


def _runs_in_pipeline(config: Config, pipeline: int) -> int:
    return sum(1 for run in config if run.pipeline == pipeline)


def _fleet_successors(config: Config, variant: str) -> list[Config]:
    out: list[Config] = []
    if len(config) < FLEET_CAP:
        for pipeline in (0, 1):
            if _runs_in_pipeline(config, pipeline) < RUNS_PER_PIPELINE_CAP:
                fresh = Run(_PENDING, pipeline, OWNER_NONE, MARKER_NONE, PHASE_PRE, 0, DISPATCHER_NULL, 0, 0)
                out.append(canonical([*config, fresh]))
    for index, run in enumerate(config):
        if run.status == _PENDING:
            out.extend(_pending_moves(config, index, run, variant))
        elif run.status == _RUNNING:
            out.extend(_running_moves(config, index, run, variant))
    return list(dict.fromkeys(out))


def _pending_moves(config: Config, index: int, run: Run, variant: str) -> Iterator[Config]:
    # -- enqueue (dispatch_run): a live SAQ job, a foreign job, or a failure.
    if run.dispatched == 0:
        yield _with(config, index, run._replace(dispatched=1, dispatcher=DISPATCHER_SAQ, job=1))
        yield _with(config, index, run._replace(dispatched=1, dispatcher=DISPATCHER_FOREIGN, job=1))
        yield _with(config, index, run._replace(dispatched=1, dispatcher=DISPATCHER_ENQUEUE_FAILED, job=0))

    # -- a scheduled re-dispatch restores a live job (the suffixed recovery key).
    if run.dispatched == 1 and run.dispatcher == DISPATCHER_FOREIGN:
        yield _with(config, index, run._replace(dispatcher=DISPATCHER_SAQ, job=1))
        yield _with(config, index, run._replace(status=lc.STATUS_FAILED))
    if run.dispatched == 1 and run.dispatcher == DISPATCHER_NULL:
        yield _with(config, index, run._replace(dispatcher=DISPATCHER_SAQ, job=1))
    if run.dispatcher == DISPATCHER_ENQUEUE_FAILED:
        yield _with(config, index, run._replace(dispatched=1, dispatcher=DISPATCHER_SAQ, job=1))
        yield _with(config, index, run._replace(status=lc.STATUS_FAILED))
    if run.dispatcher == DISPATCHER_SAQ and run.job == 0:
        yield _with(config, index, run._replace(job=1))

    # -- claim (one identity "a"): admitted -> running, else a capacity demote.
    if run.job == 1:
        if _admitted(config, index, variant):
            yield _with(config, index, run._replace(status=_RUNNING, owner=OWNER_A, phase=PHASE_PRE, claim_count=1, job=0))
        else:
            yield _with(config, index, run._replace(marker=_decline_marker(config, index, variant), phase=PHASE_PRE, claim_count=1, job=0))

    # -- never-dispatched age backstop: a never-claimed, never-dispatched row.
    if run.dispatched == 0 and run.claim_count == 0:
        yield _with(config, index, run._replace(status=lc.STATUS_FAILED))

    # -- queue expiry (a SUPERSESSION), guarded on pending. The wrong variant's
    #    running arm lives in ``_running_moves``.
    if run.marker != MARKER_NONE and QUEUE_TIMEOUT_FINITE[run.pipeline]:
        yield _with(config, index, run._replace(status=lc.STATUS_REJECTED))


def _running_moves(config: Config, index: int, run: Run, variant: str) -> Iterator[Config]:
    # -- the queue-expiry-without-pending-guard VARIANT: a running row that still
    #    carries a marker is rejected mid-execution (the shipped predicate keeps
    #    ``status = 'pending'``).
    if variant == VARIANT_EXPIRY_NO_PENDING_GUARD and run.marker != MARKER_NONE and QUEUE_TIMEOUT_FINITE[run.pipeline]:
        yield _with(config, index, run._replace(status=lc.STATUS_REJECTED))

    # -- node starts (the durable first_node_dispatched phase).
    if run.phase == PHASE_PRE:
        yield _with(config, index, run._replace(phase=PHASE_NODE))

    # -- completion requires a started node (the only forward terminalisation).
    if run.phase == PHASE_NODE:
        yield _with(config, index, run._replace(status=lc.STATUS_COMPLETE))

    # -- a stale-heartbeat running row is re-claimed (superseded) by "b". In the
    #    fleet the heartbeat never ages (that lives in ``explore_lease``); the
    #    fleet's ownership content is the FRESH-claim fence, below.
    yield _with(config, index, run._replace(status=lc.STATUS_FAILED))


# ===========================================================================
# The lease fragment: heartbeat staleness + the sandbox reservation.
# ===========================================================================
class Lease(NamedTuple):
    """One run's lease state: status, node-started phase, heartbeat, reservation."""

    status: str
    phase: str
    hb: str
    reservation: str


LeaseConfig = tuple[Lease, ...]


def _lease_canonicalise(lease: Lease) -> Lease:
    if lease.status in lc.TERMINAL_STATUSES:
        return Lease(lease.status, PHASE_PRE, HB_STALE, RESERVATION_NONE)
    return lease


def _lease_successors(config: LeaseConfig, variant: str) -> list[LeaseConfig]:
    out: list[LeaseConfig] = []
    for index, lease in enumerate(config):
        if lease.status == _RUNNING:
            out.extend(_lease_running_moves(config, index, lease, variant))
    return list(dict.fromkeys(tuple(sorted(_lease_canonicalise(item) for item in successor)) for successor in out))


def _lease_running_moves(config: LeaseConfig, index: int, lease: Lease, variant: str) -> Iterator[LeaseConfig]:
    def _with_lease(next_lease: Lease) -> LeaseConfig:
        items = list(config)
        items[index] = next_lease
        return tuple(sorted(_lease_canonicalise(item) for item in items))

    if lease.hb == HB_FRESH:
        yield _with_lease(lease._replace(hb=HB_STALE))
    if lease.phase == PHASE_PRE:
        yield _with_lease(lease._replace(phase=PHASE_NODE))
    if lease.reservation == RESERVATION_NONE:
        yield _with_lease(lease._replace(reservation=RESERVATION_SCRIPT))
    else:
        yield _with_lease(lease._replace(reservation=RESERVATION_NONE))
    if lease.phase == PHASE_NODE:
        yield _with_lease(lease._replace(status=lc.STATUS_COMPLETE))
    yield _with_lease(lease._replace(status=lc.STATUS_FAILED))
    # The heartbeat-stale reset (running pre-node -> pending). The shipped rule
    # refuses a run that still holds a live sandbox lease (the reconciliation
    # sweep never clears a script_executing lease). The wrong variant ignores it.
    if lease.hb == HB_STALE and lease.phase == PHASE_PRE:
        free = variant == VARIANT_REDISPATCH_IGNORES_RESERVATION or lease.reservation not in LIVE_RESERVATIONS
        if free:
            yield _with_lease(lease._replace(status=_PENDING, hb=HB_STALE))


class Build(NamedTuple):
    """The explored graph for one variant."""

    variant: str
    configs: tuple[Config, ...]
    edges: dict[Config, list[Config]]
    edge_count: int


class LeaseBuild(NamedTuple):
    """The explored lease graph for one variant."""

    variant: str
    configs: tuple[LeaseConfig, ...]
    edges: dict[LeaseConfig, list[LeaseConfig]]
    edge_count: int


_BUILDS: dict[str, Build] = {}
_LEASE_BUILDS: dict[str, LeaseBuild] = {}


def explore_fleet(variant: str) -> Build:
    """Breadth-first exploration of every reachable fleet configuration (iterative)."""
    if variant not in _BUILDS:
        start: Config = ()
        seen: dict[Config, list[Config]] = {start: []}
        order: list[Config] = [start]
        queue: deque[Config] = deque([start])
        while queue:
            config = queue.popleft()
            successors = _fleet_successors(config, variant)
            seen[config] = successors
            for successor in successors:
                if successor not in seen:
                    seen[successor] = []
                    order.append(successor)
                    queue.append(successor)
        _BUILDS[variant] = Build(variant, tuple(order), seen, sum(len(v) for v in seen.values()))
    return _BUILDS[variant]


def explore_lease(variant: str) -> LeaseBuild:
    """Breadth-first exploration of every reachable lease configuration (iterative)."""
    if variant not in _LEASE_BUILDS:
        start: LeaseConfig = (Lease(_RUNNING, PHASE_PRE, HB_FRESH, RESERVATION_NONE),)
        seen: dict[LeaseConfig, list[LeaseConfig]] = {start: []}
        order: list[LeaseConfig] = [start]
        queue: deque[LeaseConfig] = deque([start])
        while queue:
            config = queue.popleft()
            successors = _lease_successors(config, variant)
            seen[config] = successors
            for successor in successors:
                if successor not in seen:
                    seen[successor] = []
                    order.append(successor)
                    queue.append(successor)
        _LEASE_BUILDS[variant] = LeaseBuild(variant, tuple(order), seen, sum(len(v) for v in seen.values()))
    return _LEASE_BUILDS[variant]


def fleet_build(variant: str) -> Build:
    return explore_fleet(variant)


def lease_build(variant: str) -> LeaseBuild:
    return explore_lease(variant)


# ===========================================================================
# Properties — fleet.
# ===========================================================================
def is_unbounded_pending(run: Run) -> bool:
    """The deliberately-unbounded queue: a marker on a pipeline with a NULL timeout."""
    return run.status == _PENDING and run.marker != MARKER_NONE and not QUEUE_TIMEOUT_FINITE[run.pipeline]


def no_live_claim_is_superseded(build: Build) -> list[Config]:
    """P1: a FRESH live claim is never superseded — a duplicate job loses the fence.

    Every reachable edge that changes a ``running`` run's owner is a supersession.
    In the fleet the heartbeat never ages (that lives in ``explore_lease``), so a
    reachable owner change here would be a duplicate claim winning against a LIVE
    claim — the exact double-owner the claim-token fence must forbid. Empty for the
    shipped model; the teeth test shows a hand-built violating edge is flagged.
    """
    offenders: list[Config] = []
    for config in build.configs:
        for successor in build.edges[config]:
            if len(successor) != len(config):
                continue
            removed, added = _multiset_delta(config, successor)
            if len(removed) == 1 and len(added) == 1 and removed[0].status == _RUNNING and added[0].status == _RUNNING and removed[0].owner != added[0].owner:
                offenders.append(config)
                break
    return offenders


def no_live_claim_is_redispatched(build: Build) -> list[Config]:
    """P4: a ``running`` run that owns a live claim has no outgoing re-dispatch edge.

    A re-dispatch is an edge from ``running`` (with an owner) to ``pending`` with a
    live job. Empty for the shipped fleet — a live claim is only left by completion,
    a give-up, or (in ``explore_lease``) a reset that requires a STALE heartbeat.
    """
    offenders: list[Config] = []
    for config in build.configs:
        for successor in build.edges[config]:
            if len(successor) != len(config):
                continue
            removed, added = _multiset_delta(config, successor)
            if len(removed) == 1 and len(added) == 1 and removed[0].status == _RUNNING and removed[0].owner != OWNER_NONE and added[0].status == _PENDING and added[0].job == 1:
                offenders.append(config)
                break
    return offenders


def pending_with_marker_and_node_started(build: Build) -> list[Config]:
    """P3: no reachable run is ``pending`` + capacity marker + node-started."""
    return [config for config in build.configs if any(run.status == _PENDING and run.marker != MARKER_NONE and run.phase == PHASE_NODE for run in config)]


def capacity_over_holders(build: Build) -> list[Config]:
    """Safety: no reachable configuration exceeds a pipeline or org holder bound."""
    offenders: list[Config] = []
    for config in build.configs:
        over_pipeline = any(_pipeline_holders(config, pipeline, -1) > cap for pipeline, cap in PIPELINE_CAP.items())
        over_org = any(_org_holders(config, org, -1) > limit for org, limit in ORG_LIMIT.items())
        if over_pipeline or over_org:
            offenders.append(config)
    return offenders


def supersession_terminalised_a_live_run(build: Build) -> list[Config]:
    """P2-safety: the queue supersession never terminalises a ``running`` run.

    The only edge that produces ``rejected`` is the queue supersession; a
    ``running -> rejected`` edge is therefore exactly the ``expiry_no_pending_guard``
    bug, where a ``running`` run still carrying a stale capacity marker (a demote
    re-dispatched and re-claimed — the claim never clears ``error_code``) is
    rejected mid-execution.

    A single-run move changes exactly one multiset element, so the changed run is
    ``(after - before)``; comparing by POSITION is unsound because the canonical
    sort reorders the tuple.
    """
    offenders: list[Config] = []
    for config in build.configs:
        for successor in build.edges[config]:
            if len(successor) != len(config):
                continue
            removed, added = _multiset_delta(config, successor)
            if len(removed) == 1 and len(added) == 1 and removed[0].status == _RUNNING and added[0].status == lc.STATUS_REJECTED:
                offenders.append(config)
                break
    return offenders


# -- P2: totality (all moves) and operative liveness (no give-up) -----------
def _all_pending_resolved(config: Config) -> bool:
    return not any(run.status == _PENDING and not is_unbounded_pending(run) for run in config)


def _multiset_delta(before: Config, after: Config) -> tuple[list[Run], list[Run]]:
    """The runs removed from *before* and added in *after* (single-run move aware)."""
    before_counts = Counter(before)
    after_counts = Counter(after)
    removed = list((before_counts - after_counts).elements())
    added = list((after_counts - before_counts).elements())
    return removed, added


def _gives_up(before: Config, after: Config) -> bool:
    """True when *after* terminalises some run by a give-up (non-``complete``) edge."""
    if len(before) != len(after):
        return False
    _removed, added = _multiset_delta(before, after)
    return any(run.status in lc.TERMINAL_STATUSES and run.status != lc.STATUS_COMPLETE for run in added)


def _liveness_goal(config: Config) -> bool:
    return all(run.status in lc.TERMINAL_STATUSES or is_unbounded_pending(run) for run in config)


def _backward_good(configs: tuple[Config, ...], edges: dict[Config, list[Config]], goal: object) -> set[Config]:
    reverse: dict[Config, list[Config]] = {config: [] for config in configs}
    for config, successors in edges.items():
        for successor in successors:
            reverse.setdefault(successor, []).append(config)
    good = {config for config in configs if goal(config)}  # type: ignore[operator]
    queue: deque[Config] = deque(good)
    while queue:
        config = queue.popleft()
        for predecessor in reverse.get(config, []):
            if predecessor not in good:
                good.add(predecessor)
                queue.append(predecessor)
    return good


def pending_totality_traps(build: Build) -> list[Config]:
    """P2a: no reachable configuration is a pending trap.

    Uses EVERY fleet edge (the give-up reapers count — they ARE decisions). A trap
    is a reachable configuration that cannot reach a configuration with no
    non-excluded pending run: i.e. some pending run is bound by NO move at all. The
    union of the reaper/claim/re-dispatch arms is total, so this is empty for the
    shipped model; the teeth test proves the checker flags a genuine trap.
    """
    good = _backward_good(build.configs, build.edges, _all_pending_resolved)
    return [config for config in build.configs if not _all_pending_resolved(config) and config not in good]


def forward_traps(build: Build, variant: str) -> list[Config]:
    """P2b: operative liveness — no reachable config is a forward-progress deadlock.

    Uses only the edges that do NOT give up (a run may leave ``running`` only by
    ``complete``). A configuration that cannot reach the goal this way is a genuine
    deadlock: a run stuck without ever being able to execute. This is where the
    ``no_self_credit`` admission traps (a run demoted at ``cap - 1`` instead of
    admitted never reaches ``running``).
    """
    edges: dict[Config, list[Config]] = {config: [successor for successor in build.edges[config] if not _gives_up(config, successor)] for config in build.configs}
    good = _backward_good(build.configs, edges, _liveness_goal)
    return [config for config in build.configs if not _liveness_goal(config) and config not in good]


def literal_liveness_traps(build: Build) -> list[Config]:
    """The VACUOUS liveness: reach the goal over EVERY edge, give-up reapers included.

    The goal is the SAME "every run terminal or the deliberately-unbounded pending
    state" the operative liveness uses — but here every give-up edge counts, so a
    run can always be failed out of existence. That makes the property trivially
    true and unable to distinguish the shipped admission from the ``no_self_credit``
    bug: the buggy model passes literal liveness (``literal_liveness_traps`` is
    empty for it) yet FAILS the operative liveness (which forbids the give-up
    edges). This is reported, not hidden — literal liveness is not the property
    that matters.
    """
    good = _backward_good(build.configs, build.edges, _liveness_goal)
    return [config for config in build.configs if not _liveness_goal(config) and config not in good]


# ===========================================================================
# Properties — lease.
# ===========================================================================
def lease_pending_with_live_reservation(build: LeaseBuild) -> list[LeaseConfig]:
    """P5: no reachable lease state is non-``running`` while holding a live lease."""
    return [config for config in build.configs if any(lease.status != _RUNNING and lease.reservation in LIVE_RESERVATIONS for lease in config)]


def lease_reset_a_live_lease(build: LeaseBuild) -> list[LeaseConfig]:
    """P5 (dynamic): no reachable edge resets a run that holds a live lease to ``pending``."""
    offenders: list[LeaseConfig] = []
    for config in build.configs:
        for successor in build.edges[config]:
            if len(successor) != len(config):
                continue
            if any(before.reservation in LIVE_RESERVATIONS and after.reservation in LIVE_RESERVATIONS and after.status == _PENDING for before, after in _sorted_lease_delta(config, successor)):
                offenders.append(config)
                break
    return offenders


def _sorted_lease_delta(before: LeaseConfig, after: LeaseConfig) -> list[tuple[Lease, Lease]]:
    """Pair the changed lease element: ``(before_run, after_run)`` for a single-run move."""
    before_counts = Counter(before)
    after_counts = Counter(after)
    removed = list((before_counts - after_counts).elements())
    added = list((after_counts - before_counts).elements())
    return list(zip(removed, added, strict=False))


def a_fresh_running_lease_is_never_reset(build: LeaseBuild) -> list[LeaseConfig]:
    """P4: a run with a FRESH heartbeat is never reset to ``pending``.

    Only a stale heartbeat makes a run re-dispatchable; resetting a live executor's
    row would run the work twice.
    """
    offenders: list[LeaseConfig] = []
    for config in build.configs:
        for successor in build.edges[config]:
            if len(successor) != len(config):
                continue
            if any(before.status == _RUNNING and before.hb == HB_FRESH and after.status == _PENDING for before, after in _sorted_lease_delta(config, successor)):
                offenders.append(config)
                break
    return offenders


# ---------------------------------------------------------------------------
# The liveness bound: eventual, with a fleet-dependent constant.
# ---------------------------------------------------------------------------
def liveness_bound_seconds(queue_timeout_seconds: int, *, sweep_period_seconds: int, eligible_rows: int, rows_per_tick: int) -> int:
    """``T + one sweep period + this pipeline's share of the per-tick row budget``.

    ``T`` is the relevant timeout (the pipeline's ``queue_timeout_seconds`` for a
    capacity-queued run, else the stranded/never-dispatched age bound). The bound is
    EVENTUAL: it holds only once the run's own deadline has passed AND one more
    sweep has run AND the sweep has worked through this pipeline's share of the
    per-tick row budget (``ceil(eligible_rows / rows_per_tick)`` ticks). The model
    proves liveness (no trap), never a fixed wall-clock.
    """
    share_ticks = math.ceil(eligible_rows / rows_per_tick) if rows_per_tick > 0 else 0
    return int(queue_timeout_seconds) + int(sweep_period_seconds) * (1 + share_ticks)


__all__ = [
    "DISPATCHER_ENQUEUE_FAILED",
    "DISPATCHER_FOREIGN",
    "DISPATCHER_NULL",
    "DISPATCHER_SAQ",
    "FLEET_CAP",
    "GATE_ERROR_ADMITS",
    "HB_FRESH",
    "HB_STALE",
    "LIVE_RESERVATIONS",
    "MARKERS",
    "MARKER_NONE",
    "MARKER_ORG",
    "MARKER_PIPELINE",
    "ORG_HOLDERS",
    "ORG_LIMIT",
    "OWNER_A",
    "OWNER_B",
    "OWNER_NONE",
    "PHASE_NODE",
    "PHASE_PRE",
    "PIPELINE_CAP",
    "PIPELINE_HOLDERS",
    "PIPELINE_ORG",
    "QUEUE_TIMEOUT_FINITE",
    "RESERVATION_NONE",
    "RESERVATION_SCRIPT",
    "RUNS_PER_PIPELINE_CAP",
    "SAQ_QUEUED_JOB_TTL",
    "SAQ_RUN_TIMEOUT",
    "TRIGGER_PENDING_SLOT_GRACE_SECONDS",
    "VARIANTS",
    "VARIANT_ADMISSION_NO_SELF_CREDIT",
    "VARIANT_EXPIRY_NO_PENDING_GUARD",
    "VARIANT_REDISPATCH_IGNORES_RESERVATION",
    "VARIANT_SHIPPED",
    "Build",
    "Config",
    "Lease",
    "LeaseBuild",
    "LeaseConfig",
    "Run",
    "a_fresh_running_lease_is_never_reset",
    "canonical",
    "capacity_over_holders",
    "explore_fleet",
    "explore_lease",
    "fleet_build",
    "forward_traps",
    "is_unbounded_pending",
    "lease_build",
    "lease_pending_with_live_reservation",
    "lease_reset_a_live_lease",
    "literal_liveness_traps",
    "liveness_bound_seconds",
    "no_live_claim_is_redispatched",
    "no_live_claim_is_superseded",
    "pending_totality_traps",
    "pending_with_marker_and_node_started",
    "supersession_terminalised_a_live_run",
]
