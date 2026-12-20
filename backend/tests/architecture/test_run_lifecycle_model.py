"""Exhaustive model check of the run-lifecycle transition relation (FAR-3116).

This is the exhaustive complement to
``tests/integration/test_run_lifecycle_stateful.py`` (a Hypothesis state machine
that *samples* the real production functions against Postgres). Here the
relation is a finite state graph explored to exhaustion, so a property is proven
over EVERY reachable configuration, not observed on a bounded sample.

Model boundary (deliberately small — see ``docs/architecture/run-lifecycle-model.md``)
------------------------------------------------------------------------------------
A run is a ``(status, gate)`` pair. ``status`` ranges over the 16 statuses of
``farna.lifecycle.STATUSES``; ``gate`` records the HITL gate a run is holding:

``none`` / ``open`` / ``A`` / ``B`` / ``approved`` / ``rejected``.

Two named claimants (``A`` and ``B``) are enough to express "a gate is never
claimed twice". A configuration is a symmetrised MULTISET of at most ``FLEET_CAP``
runs, canonicalised as a sorted tuple of pairs (runs are interchangeable, and the
only per-run identity that matters — which account holds a gate — lives in
``gate``). Moves are the 47 edges of ``farna.lifecycle.TRANSITIONS`` with an
explicit enabling condition (capacity admission for a move that increases slot
holders; gate validity for a claim/decision) and an explicit effect (the gate
value after the move). ``from_status is None`` create edges add a run while the
fleet is below ``FLEET_CAP``.

The capacity counter is DERIVED from run statuses through a parameterised
slot-holder set. The shipped parameterisation is exactly
``lifecycle.PIPELINE_CAPACITY_STATUSES``; parameterising it is what lets
``test_capacity_differential`` prove the shipped semantics is the only one of the
four that satisfies the properties.

What is OUT of the model
------------------------
Node execution, retries, cost/budget arithmetic, graph compilation, and every DB
mechanism (the conditional UPDATE, the CHECK constraint, RLS, tenancy,
isolation), multiple pipelines and the org-level counter. Those are covered by
the sampled integration test and by the writer census in
``test_run_lifecycle_writer_census.py``.

Operator-only moves
-------------------
``cancel`` (from all six non-terminal statuses) and ``recover_node`` (from the
recoverable terminals) are in the reachable graph for the SAFETY checks but are
excluded from the liveness move set. This is load-bearing: every non-terminal
status is cancellable, so counting ``cancel`` as progress would make liveness
trivially true.

A finding about L1 (do not "fix" this by widening it again)
-----------------------------------------------------------
The literal "liveness = reach an all-terminal configuration over every edge
except cancel/recover" is VACUOUS: every non-terminal status has a capacity-free
edge to a terminal (``fail``, ``check_fail``, ``stall``, a timeout, ...), so every
variant — including a capacity-leaking one — reaches an all-terminal state.
``test_literal_l1_cannot_distinguish_the_variants`` proves that vacuity. The
operative L1 here therefore measures FORWARD progress: can every live run be
driven to ``complete`` using only the edges that keep it alive? That excludes the
give-up edges (failure/timeout terminalisation) and the operator edges, and it
DOES distinguish the buggy capacity semantics (the differential below). This is
exactly the "verify the variant actually traps, do not take it on trust" task:
the meaningful deadlock is a run that cannot make forward progress at all.

Properties checked
------------------
Safety, over every reachable state:
  * S1 ``used <= cap`` (catches over-admission — the FAR-2705 class).
  * S2 a gate is claimed at most once (a claimed gate never sits on a
    non-claim-holding status, and the claim move is disabled on an already-claimed
    gate).
  * S3 no terminal run holds an open gate.
  * S4 every non-terminal status is in exactly one status class (guard).
  * S5 terminal is absorbing except the two declared operator-recovery edges
    (guard).

Liveness, over the forward-progress move set:
  * L1 no non-terminal trap: every reachable configuration can reach an
    all-terminal configuration by forward progress.
  * L2 effective decision: a human decision whose slot delta is <= 0 (it does not
    need a new slot) is NEVER spuriously refused by capacity.

Totality:
  * T1 the effect map is keyed by every ``(action, from_status, to_status)``
    triple of the table and a missing key fails loudly (``KeyError``), never a
    silent no-op.

Run the report locally with::

    uv run --no-sync pytest tests/architecture/test_run_lifecycle_model.py \
        --log-cli-level=INFO -o log_cli=true -q
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, NamedTuple

import pytest

from farna import lifecycle as lc

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The finite model's parameters.
# ---------------------------------------------------------------------------
#: The maximum number of concurrent runs a configuration may hold.
FLEET_CAP: Final[int] = 3

#: The pipeline execution-slot capacity (the PR check's cap).
CAP: Final[int] = 2

#: Wall-clock ceiling for building and checking every variant. A future state
#: explosion must fail loudly here rather than silently slow the architecture job.
ELAPSED_CEILING_SECONDS: Final[float] = 120.0

# -- gate values ------------------------------------------------------------
GATE_NONE: Final[str] = "none"
GATE_OPEN: Final[str] = "open"
GATE_A: Final[str] = "A"
GATE_B: Final[str] = "B"
GATE_APPROVED: Final[str] = "approved"
GATE_REJECTED: Final[str] = "rejected"
#: Sentinel: the move keeps whatever gate the run already holds.
GATE_KEEP: Final[str] = "keep"

CLAIMED_GATES: Final[frozenset[str]] = frozenset({GATE_A, GATE_B})

# -- status sets ------------------------------------------------------------
STATUS_NAMES: Final[tuple[str, ...]] = tuple(status.name for status in lc.STATUSES)
CLAIMS_BY_STATUS: Final[dict[str, str]] = {status.name: status.cls for status in lc.STATUSES}
TERMINAL: Final[frozenset[str]] = frozenset(name for name in STATUS_NAMES if CLAIMS_BY_STATUS[name] == lc.TERMINAL)
NON_TERMINAL: Final[frozenset[str]] = frozenset(STATUS_NAMES) - TERMINAL
#: Statuses that legitimately carry a claimed (A/B) gate.
CHAIN_STATUSES: Final[frozenset[str]] = frozenset({lc.STATUS_CLAIMED, lc.STATUS_HITL_PARKED})

#: Actions that are operator/manual only and therefore excluded from liveness.
OPERATOR_ACTIONS: Final[frozenset[str]] = frozenset({"cancel", "recover_node", "recover_node_redispatch"})

#: Timeout / expiry actions: real edges, but they "give up" rather than progress.
TIMEOUT_ACTIONS: Final[frozenset[str]] = frozenset({"claim_expired", "expire_review", "expire_queue"})


# ---------------------------------------------------------------------------
# Effects: one explicit entry per transition triple. A missing key is a loud
# failure (T1), never a default no-op.
# ---------------------------------------------------------------------------
class Effect(NamedTuple):
    """The explicit effect + enabling guard of one transition triple."""

    gate_in: frozenset[str] | None  # required current gate, or None for "any"
    gate_out: tuple[str, ...]  # produced gate(s); GATE_KEEP keeps the current one
    admit: bool  # capacity admission governs this move
    resume: bool  # this move is a resume/claim into execution


def _e(
    gate_in: frozenset[str] | None,
    gate_out: tuple[str, ...],
    *,
    admit: bool = False,
    resume: bool = False,
) -> Effect:
    return Effect(gate_in, gate_out, admit, resume)


OPEN: Final[frozenset[str]] = frozenset({GATE_OPEN})

#: Every declared transition triple -> its explicit effect. Total by assertion
#: (``test_effect_map_covers_every_transition``). Adding a transition to
#: ``farna.lifecycle`` without adding its effect here fails that test loudly.
EFFECTS: Final[dict[tuple[str, str | None, str], Effect]] = {
    # --- creation (special-cased: they ADD a run) -------------------------
    ("create", None, lc.STATUS_PENDING): _e(None, (GATE_NONE,)),
    ("create_guardrail_blocked", None, lc.STATUS_CHECK_FAILED): _e(None, (GATE_NONE,)),
    # --- pending ----------------------------------------------------------
    ("claim", lc.STATUS_PENDING, lc.STATUS_RUNNING): _e(None, (GATE_NONE,), admit=True, resume=True),
    ("defer_capacity", lc.STATUS_PENDING, lc.STATUS_AWAITING_HUMAN): _e(None, (GATE_OPEN,)),
    ("expire_queue", lc.STATUS_PENDING, lc.STATUS_REJECTED): _e(None, (GATE_NONE,)),
    ("never_dispatched", lc.STATUS_PENDING, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    ("retry_budget_exhausted", lc.STATUS_PENDING, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    # --- running ----------------------------------------------------------
    ("heartbeat", lc.STATUS_RUNNING, lc.STATUS_RUNNING): _e(None, (GATE_KEEP,)),
    ("request_hitl", lc.STATUS_RUNNING, lc.STATUS_AWAITING_HUMAN): _e(None, (GATE_OPEN,)),
    ("defer_capacity", lc.STATUS_RUNNING, lc.STATUS_AWAITING_HUMAN): _e(None, (GATE_OPEN,)),
    ("reclaim_stale", lc.STATUS_RUNNING, lc.STATUS_RUNNING): _e(None, (GATE_KEEP,)),
    ("complete", lc.STATUS_RUNNING, lc.STATUS_COMPLETE): _e(None, (GATE_NONE,)),
    ("fail", lc.STATUS_RUNNING, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    ("reject_terminal", lc.STATUS_RUNNING, lc.STATUS_REJECTED): _e(None, (GATE_REJECTED,)),
    ("check_fail", lc.STATUS_RUNNING, lc.STATUS_CHECK_FAILED): _e(None, (GATE_NONE,)),
    ("stall", lc.STATUS_RUNNING, lc.STATUS_STALLED): _e(None, (GATE_NONE,)),
    ("budget_exceeded", lc.STATUS_RUNNING, lc.STATUS_BUDGET_EXCEEDED): _e(None, (GATE_NONE,)),
    ("router_no_match", lc.STATUS_RUNNING, lc.STATUS_ROUTER_NO_MATCH): _e(None, (GATE_NONE,)),
    ("cost_ceiling_exceeded", lc.STATUS_RUNNING, lc.STATUS_COST_CEILING_EXCEEDED): _e(None, (GATE_NONE,)),
    ("compensation_failed", lc.STATUS_RUNNING, lc.STATUS_COMPENSATION_FAILED): _e(None, (GATE_NONE,)),
    ("mark_unknown", lc.STATUS_RUNNING, lc.STATUS_UNKNOWN): _e(None, (GATE_NONE,)),
    ("heartbeat_stale_reset", lc.STATUS_RUNNING, lc.STATUS_PENDING): _e(None, (GATE_NONE,)),
    # --- awaiting_human (gate is open) ------------------------------------
    ("claim_gate", lc.STATUS_AWAITING_HUMAN, lc.STATUS_CLAIMED): _e(OPEN, (GATE_A, GATE_B), admit=True, resume=True),
    ("decide", lc.STATUS_AWAITING_HUMAN, lc.STATUS_RUNNING): _e(OPEN, (GATE_APPROVED,), admit=True, resume=True),
    ("park", lc.STATUS_AWAITING_HUMAN, lc.STATUS_HITL_PARKED): _e(None, (GATE_OPEN,)),
    ("expire_review", lc.STATUS_AWAITING_HUMAN, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    # --- claimed (a reviewer holds the gate) ------------------------------
    ("decide", lc.STATUS_CLAIMED, lc.STATUS_RUNNING): _e(CLAIMED_GATES, (GATE_APPROVED,), admit=True, resume=True),
    ("reject_terminal", lc.STATUS_CLAIMED, lc.STATUS_REJECTED): _e(CLAIMED_GATES, (GATE_REJECTED,)),
    ("claim_expired", lc.STATUS_CLAIMED, lc.STATUS_AWAITING_HUMAN): _e(CLAIMED_GATES, (GATE_OPEN,)),
    ("reclaim_same_account", lc.STATUS_CLAIMED, lc.STATUS_CLAIMED): _e(CLAIMED_GATES, (GATE_KEEP,)),
    # --- hitl_parked (gate may still be open or claimed-but-undecided) ----
    ("claim_gate", lc.STATUS_HITL_PARKED, lc.STATUS_HITL_PARKED): _e(OPEN, (GATE_A, GATE_B)),
    ("resume_claim", lc.STATUS_HITL_PARKED, lc.STATUS_RUNNING): _e(CLAIMED_GATES, (GATE_APPROVED,), admit=True, resume=True),
    ("unpark", lc.STATUS_HITL_PARKED, lc.STATUS_AWAITING_HUMAN): _e(None, (GATE_OPEN,)),
    ("cancel", lc.STATUS_HITL_PARKED, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    # --- unknown ----------------------------------------------------------
    ("reconcile_unknown", lc.STATUS_UNKNOWN, lc.STATUS_COMPLETE): _e(None, (GATE_NONE,)),
    ("reconcile_unknown_failed", lc.STATUS_UNKNOWN, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    # --- guarded SAQ task-failure fence -----------------------------------
    ("saq_failure", lc.STATUS_AWAITING_HUMAN, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    ("saq_failure", lc.STATUS_CLAIMED, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    ("saq_failure", lc.STATUS_HITL_PARKED, lc.STATUS_FAILED): _e(None, (GATE_NONE,)),
    # --- operator recovery (deliberately re-opens a terminal run) ---------
    ("recover_node", lc.STATUS_FAILED, lc.STATUS_RUNNING): _e(None, (GATE_NONE,), admit=True),
    ("recover_node", lc.STATUS_CHECK_FAILED, lc.STATUS_RUNNING): _e(None, (GATE_NONE,), admit=True),
    ("recover_node_redispatch", lc.STATUS_CHECK_FAILED, lc.STATUS_PENDING): _e(None, (GATE_NONE,)),
    # --- cancellation (every non-terminal status is cancellable) ----------
    ("cancel", lc.STATUS_PENDING, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    ("cancel", lc.STATUS_RUNNING, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    ("cancel", lc.STATUS_AWAITING_HUMAN, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    ("cancel", lc.STATUS_CLAIMED, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
    ("cancel", lc.STATUS_UNKNOWN, lc.STATUS_CANCELLED): _e(None, (GATE_NONE,)),
}


# ---------------------------------------------------------------------------
# Variants: the four capacity semantics the differential compares.
# ---------------------------------------------------------------------------
#: How capacity admission is computed for a resume/claim move.
#:   * "delta"       — the correct rule: ``used - from_holds + to_holds <= cap``.
#:   * "counts_self" — the bug: a resume checks ``used < cap`` without crediting
#:     the moving run's own (holder) row, so a delta-0 resume is refused at cap.
#:   * "free"        — claim/resume skip the cap check entirely.
ADMISSION_DELTA: Final[str] = "delta"
ADMISSION_COUNTS_SELF: Final[str] = "counts_self"
ADMISSION_FREE: Final[str] = "free"

PARKED: Final[frozenset[str]] = frozenset({lc.STATUS_AWAITING_HUMAN, lc.STATUS_HITL_PARKED})


@dataclass(frozen=True)
class Variant:
    """One capacity semantics under test."""

    name: str
    holders: frozenset[str]
    admission: str


VARIANTS: Final[tuple[Variant, ...]] = (
    Variant("derived", lc.PIPELINE_CAPACITY_STATUSES, ADMISSION_DELTA),
    Variant("park_holds_slot", lc.PIPELINE_CAPACITY_STATUSES | PARKED, ADMISSION_DELTA),
    Variant("resume_counts_self", lc.PIPELINE_CAPACITY_STATUSES, ADMISSION_COUNTS_SELF),
    Variant("claim_no_admission", lc.PIPELINE_CAPACITY_STATUSES, ADMISSION_FREE),
)
VARIANTS_BY_NAME: Final[dict[str, Variant]] = {variant.name: variant for variant in VARIANTS}


@dataclass(frozen=True)
class Model:
    """A renderable instance: the transition table, its effects, and a variant."""

    transitions: tuple[lc.Transition, ...]
    effects: dict[tuple[str, str | None, str], Effect]
    variant: Variant


SHIPPED_MODEL: Final[Model] = Model(lc.TRANSITIONS, EFFECTS, VARIANTS_BY_NAME["derived"])


# ---------------------------------------------------------------------------
# The explorer.
# ---------------------------------------------------------------------------
Config = tuple[tuple[str, str], ...]


def _key(transition: lc.Transition) -> tuple[str, str | None, str]:
    return (transition.action, transition.from_status, transition.to_status)


def canonical(runs: list[tuple[str, str]]) -> Config:
    return tuple(sorted(runs))


def used(config: Config, holders: frozenset[str]) -> int:
    """How many runs in *config* occupy a pipeline execution slot."""
    return sum(1 for status, _gate in config if status in holders)


def _admitted(model: Model, config: Config, transition: lc.Transition, effect: Effect) -> bool:
    if not effect.admit:
        return True
    holders = model.variant.holders
    current = used(config, holders)
    from_holds = 1 if transition.from_status in holders else 0
    to_holds = 1 if transition.to_status in holders else 0
    if model.variant.admission == ADMISSION_FREE and effect.resume:
        return True
    if model.variant.admission == ADMISSION_COUNTS_SELF and effect.resume:
        return current < CAP
    return (current - from_holds + to_holds) <= CAP


def _apply(model: Model, config: Config, transition: lc.Transition) -> list[Config]:
    """Every successor configuration of *config* under *transition* (empty if disabled)."""
    effect = model.effects[_key(transition)]  # KeyError on an unmodelled transition (T1)
    if transition.from_status is None:
        if len(config) >= FLEET_CAP:
            return []
        gate = GATE_NONE if effect.gate_out[0] == GATE_KEEP else effect.gate_out[0]
        return [canonical([*config, (transition.to_status, gate)])]
    successors: list[Config] = []
    for index, (status, gate) in enumerate(config):
        if status != transition.from_status:
            continue
        if effect.gate_in is not None and gate not in effect.gate_in:
            continue
        if not _admitted(model, config, transition, effect):
            continue
        for produced in effect.gate_out:
            new_gate = gate if produced == GATE_KEEP else produced
            runs = list(config)
            runs[index] = (transition.to_status, new_gate)
            successors.append(canonical(runs))
    # De-duplicate while preserving deterministic order.
    return list(dict.fromkeys(successors))


class Build(NamedTuple):
    """The explored graph for one variant."""

    configs: tuple[Config, ...]
    edges: dict[Config, list[Config]]
    edge_count: int


def explore(model: Model) -> Build:
    """Breadth-first exploration of every reachable configuration (iterative)."""
    start: Config = ()
    seen: dict[Config, list[Config]] = {start: []}
    order: list[Config] = [start]
    queue: deque[Config] = deque([start])
    while queue:
        config = queue.popleft()
        successors: list[Config] = []
        for transition in model.transitions:
            successors.extend(_apply(model, config, transition))
        successors = list(dict.fromkeys(successors))
        seen[config] = successors
        for successor in successors:
            if successor not in seen:
                seen[successor] = []
                order.append(successor)
                queue.append(successor)
    edge_count = sum(len(successors) for successors in seen.values())
    return Build(tuple(order), seen, edge_count)


def all_terminal(config: Config) -> bool:
    return all(status in TERMINAL for status, _gate in config)


def _backward_good(configs: Iterable[Config], edges: dict[Config, list[Config]]) -> set[Config]:
    """Every configuration from which an all-terminal configuration is reachable."""
    reverse: dict[Config, list[Config]] = {config: [] for config in configs}
    for config, successors in edges.items():
        for successor in successors:
            reverse.setdefault(successor, []).append(config)
    goal = {config for config in configs if all_terminal(config)}
    good = set(goal)
    queue: deque[Config] = deque(goal)
    while queue:
        config = queue.popleft()
        for predecessor in reverse.get(config, []):
            if predecessor not in good:
                good.add(predecessor)
                queue.append(predecessor)
    return good


def _progress_edges(model: Model, build: Build) -> dict[Config, list[Config]]:
    """Edges that make forward progress (exclude operator, failure and timeout give-ups)."""
    edges: dict[Config, list[Config]] = {config: [] for config in build.configs}
    for config in build.configs:
        for transition in model.transitions:
            if transition.action in OPERATOR_ACTIONS:
                continue
            if transition.action in TIMEOUT_ACTIONS:
                continue
            if transition.to_status in TERMINAL and transition.to_status != lc.STATUS_COMPLETE:
                continue
            edges[config].extend(_apply(model, config, transition))
    return edges


def forward_traps(model: Model, build: Build) -> list[Config]:
    """L1: reachable non-terminal configurations that cannot reach an all-terminal one."""
    good = _backward_good(build.configs, _progress_edges(model, build))
    return [config for config in build.configs if not all_terminal(config) and config not in good]


def literal_l1_traps(model: Model, build: Build) -> list[Config]:
    """The literal L1 (every edge except operator-only) — measured, and vacuous."""
    edges: dict[Config, list[Config]] = {config: [] for config in build.configs}
    for config in build.configs:
        for transition in model.transitions:
            if transition.action in OPERATOR_ACTIONS:
                continue
            edges[config].extend(_apply(model, config, transition))
    good = _backward_good(build.configs, edges)
    return [config for config in build.configs if not all_terminal(config) and config not in good]


def capacity_overflow(model: Model, build: Build) -> list[Config]:
    """S1: reachable configurations whose slot holders exceed the capacity."""
    return [config for config in build.configs if used(config, model.variant.holders) > CAP]


def claimed_gate_on_wrong_status(build: Build) -> list[Config]:
    """S2: a reachable configuration where a claimed gate sits on a non-claim status."""
    return [config for config in build.configs if any(gate in CLAIMED_GATES and status not in CHAIN_STATUSES for status, gate in config)]


def terminal_with_open_gate(build: Build) -> list[Config]:
    """S3: a reachable configuration where a terminal run holds an open gate."""
    return [config for config in build.configs if any(status in TERMINAL and gate == GATE_OPEN for status, gate in config)]


def spurious_decision_refusals(model: Model, build: Build) -> list[tuple[Config, str, str, str]]:
    """L2: a human decision with slot delta <= 0 that capacity refuses."""
    decision_actions = frozenset({"decide", "resume_claim", "unpark"})
    offenders: list[tuple[Config, str, str, str]] = []
    for config in build.configs:
        if used(config, model.variant.holders) > CAP:
            continue  # isolate L2 from the separate S1 leak
        for index, (status, gate) in enumerate(config):
            if not _human_actionable(status, gate):
                continue
            for transition in model.transitions:
                if transition.action not in decision_actions:
                    continue
                if transition.from_status != status:
                    continue
                if not _decides_this_run(transition, status, gate):
                    continue
                from_holds = 1 if status in model.variant.holders else 0
                to_holds = 1 if transition.to_status in model.variant.holders else 0
                if to_holds - from_holds > 0:
                    continue  # an increasing decision is legitimately capacity-gated
                if not _apply(model, config, transition):
                    offenders.append((config, status, gate, transition.action))
    return offenders


def _human_actionable(status: str, gate: str) -> bool:
    if status == lc.STATUS_AWAITING_HUMAN:
        return gate == GATE_OPEN
    if status == lc.STATUS_CLAIMED:
        return gate in CLAIMED_GATES
    if status == lc.STATUS_HITL_PARKED:
        return gate in {GATE_OPEN, GATE_A, GATE_B}
    return False


def _decides_this_run(transition: lc.Transition, status: str, gate: str) -> bool:
    """Whether *transition* is a gate-valid decision of the run at (status, gate)."""
    if transition.action == "decide" and status == lc.STATUS_AWAITING_HUMAN:
        return gate == GATE_OPEN
    if transition.action == "decide" and status == lc.STATUS_CLAIMED:
        return gate in CLAIMED_GATES
    if transition.action == "resume_claim":
        return gate in CLAIMED_GATES
    if transition.action == "unpark":
        return gate in CLAIMED_GATES
    return False


_BUILDS: dict[str, Build] = {}


def build_for(name: str) -> Build:
    """Explore one variant once and cache it (deterministic, order-independent)."""
    if name not in _BUILDS:
        _BUILDS[name] = explore(Model(lc.TRANSITIONS, EFFECTS, VARIANTS_BY_NAME[name]))
    return _BUILDS[name]


def model_for(name: str) -> Model:
    return Model(lc.TRANSITIONS, EFFECTS, VARIANTS_BY_NAME[name])


# ---------------------------------------------------------------------------
# T1 and the shipped-table guards (S4, S5) — no exploration needed.
# ---------------------------------------------------------------------------
def _table_triples(transitions: tuple[lc.Transition, ...]) -> set[tuple[str, str | None, str]]:
    return {(transition.action, transition.from_status, transition.to_status) for transition in transitions}


def test_effect_map_covers_every_transition() -> None:
    """T1: the effect map is TOTAL and keyed by the table's exact triples."""
    triples = _table_triples(lc.TRANSITIONS)
    assert len(triples) == len(lc.TRANSITIONS), "the transition table contains duplicate (action, from, to) triples"
    assert set(EFFECTS) == triples, "the effect map drifted from the transition table; add an explicit effect for every new edge"


def test_an_unmodelled_transition_fails_loudly() -> None:
    """T1: a triple absent from the effect map raises, never silently no-ops."""
    stray = lc.Transition(lc.STATUS_PENDING, "brand_new_action", lc.STATUS_RUNNING, "not modelled")
    with pytest.raises(KeyError):
        _apply(SHIPPED_MODEL, ((lc.STATUS_PENDING, GATE_NONE),), stray)


def test_status_classes_partition_the_non_terminal_set() -> None:
    """S4: every non-terminal status is in exactly one non-terminal class."""
    non_terminal_classes = {CLAIMS_BY_STATUS[name] for name in NON_TERMINAL}
    assert non_terminal_classes == set(lc.NON_TERMINAL_CLASSES)
    for status in sorted(NON_TERMINAL):
        assert CLAIMS_BY_STATUS[status] in lc.NON_TERMINAL_CLASSES
    assert TERMINAL == lc.TERMINAL_STATUSES
    assert NON_TERMINAL == lc.ACTIVE_RUN_STATUSES


def test_terminal_is_absorbing_except_the_declared_recovery_edges() -> None:
    """S5: terminal absorption, and only the two declared operator-recovery edges."""
    recoverable = lc.RECOVERABLE_TERMINAL_STATUSES
    targets = lc.RECOVERY_TARGET_STATUSES
    recovery_edges: set[tuple[str | None, str]] = set()
    for transition in lc.TRANSITIONS:
        if not transition.reopens_terminal:
            continue
        assert transition.from_status in recoverable
        assert transition.to_status in targets
        recovery_edges.add((transition.from_status, transition.to_status))
    assert recovery_edges == {(lc.STATUS_FAILED, lc.STATUS_RUNNING), (lc.STATUS_CHECK_FAILED, lc.STATUS_RUNNING), (lc.STATUS_CHECK_FAILED, lc.STATUS_PENDING)}
    for status in sorted(TERMINAL):
        outgoing = lc.transitions_from(status)
        if status in recoverable:
            assert outgoing, f"recoverable terminal {status!r} has no recovery edge"
        else:
            assert not outgoing, f"terminal {status!r} must have no outgoing transition"


# ---------------------------------------------------------------------------
# Safety over the DERIVED (shipped) model.
# ---------------------------------------------------------------------------
def test_derived_model_is_safe() -> None:
    """S1/S2/S3 hold over every reachable configuration of the shipped semantics."""
    build = build_for("derived")
    assert build.configs
    assert not capacity_overflow(model_for("derived"), build)
    assert not claimed_gate_on_wrong_status(build)
    assert not terminal_with_open_gate(build)


def test_derived_model_makes_forward_progress() -> None:
    """L1 and L2 hold over every reachable configuration of the shipped semantics."""
    model = model_for("derived")
    build = build_for("derived")
    assert not forward_traps(model, build)
    assert not spurious_decision_refusals(model, build)


# ---------------------------------------------------------------------------
# The differential: only the shipped capacity semantics satisfies the properties.
# ---------------------------------------------------------------------------
def test_park_holds_slot_leaks_capacity_and_traps() -> None:
    """V_park_holds_slot fails S1 (a leak) and L1 (the leaked budget freezes progress)."""
    model = model_for("park_holds_slot")
    build = build_for("park_holds_slot")
    overflow = capacity_overflow(model, build)
    assert overflow, "the wrong projection must leak capacity (an admitted run entering a parked slot)"
    assert forward_traps(model, build), "the capacity leak must produce a reachable non-terminal trap"


def test_resume_counts_self_refuses_a_valid_decision() -> None:
    """V_resume_counts_self fails L2 (a delta-0 resume is refused at cap) and L1."""
    model = model_for("resume_counts_self")
    build = build_for("resume_counts_self")
    assert spurious_decision_refusals(model, build), "a resume that needs no new slot must never be capacity-refused"
    assert forward_traps(model, build)


def test_claim_no_admission_overshoots_capacity() -> None:
    """V_claim_no_admission fails S1 (claims enter execution without a cap check)."""
    model = model_for("claim_no_admission")
    build = build_for("claim_no_admission")
    assert capacity_overflow(model, build), "skipping the cap check must over-admit"
    assert not forward_traps(model, build), "over-admission does not trap: it keeps running work running"


def test_literal_l1_cannot_distinguish_the_variants() -> None:
    """L1 measured over every non-operator edge is VACUOUS — the finding behind it."""
    leaking = model_for("claim_no_admission")
    assert capacity_overflow(leaking, build_for("claim_no_admission"))
    assert not literal_l1_traps(leaking, build_for("claim_no_admission")), "literal L1 must pass even a leaking variant, proving it cannot be the operative property"


# ---------------------------------------------------------------------------
# Teeth: a mutated model must trip the checker, proving it is not a tautology.
# ---------------------------------------------------------------------------
def test_a_mutated_terminal_edge_trips_the_absorption_guard() -> None:
    """A terminal-absorbing violation added to an in-memory copy is reported by name."""
    mutated = (*lc.TRANSITIONS, lc.Transition(lc.STATUS_COMPLETE, "illegal_reopen", lc.STATUS_RUNNING, "teeth probe"))
    violations = lc.lifecycle_violations(lc.STATUSES, mutated)
    assert any("terminal status 'complete'" in violation for violation in violations)


def test_a_mutated_capacity_edge_trips_s1() -> None:
    """A capacity leak added to an in-memory copy of the table trips S1 by name."""
    warp = lc.Transition(lc.STATUS_PENDING, "free_warp", lc.STATUS_UNKNOWN, "teeth probe")
    effects = dict(EFFECTS)
    effects[_key(warp)] = _e(None, (GATE_NONE,))
    mutated = Model((*lc.TRANSITIONS, warp), effects, VARIANTS_BY_NAME["derived"])
    overflow = capacity_overflow(mutated, explore(mutated))
    assert overflow, "an un-admitted move into a slot-holding status must trip S1"


def test_a_relaxed_claim_guard_permits_a_second_claimant() -> None:
    """S2's claim guard has teeth: relaxing it lets a second account claim the gate."""
    model = model_for("derived")
    build = build_for("derived")
    parked_with_claim = next(config for config in build.configs if (lc.STATUS_HITL_PARKED, GATE_A) in config)
    relaxed = dict(EFFECTS)
    key = ("claim_gate", lc.STATUS_HITL_PARKED, lc.STATUS_HITL_PARKED)
    relaxed[key] = _e(None, (GATE_A, GATE_B))
    loose = Model(lc.TRANSITIONS, relaxed, VARIANTS_BY_NAME["derived"])
    transition = next(t for t in lc.TRANSITIONS if _key(t) == key)
    successors = _apply(loose, parked_with_claim, transition)
    assert any((lc.STATUS_HITL_PARKED, GATE_B) in successor for successor in successors)
    assert not _apply(model, parked_with_claim, transition), "the shipped guard must refuse the re-claim"


# ---------------------------------------------------------------------------
# Report + time budget.
# ---------------------------------------------------------------------------
def test_report_and_time_budget() -> None:
    """Build every variant, log the shape + verdicts, and bound the wall clock."""
    started = time.perf_counter()
    report: list[str] = []
    for variant in VARIANTS:
        model = model_for(variant.name)
        build = build_for(variant.name)
        verdict = "clean"
        failures = []
        if capacity_overflow(model, build):
            failures.append("S1")
        if forward_traps(model, build):
            failures.append("L1")
        if spurious_decision_refusals(model, build):
            failures.append("L2")
        if failures:
            verdict = "FAILS " + "+".join(failures)
        report.append(f"variant={variant.name} reachable={len(build.configs)} edges={build.edge_count} verdict={verdict}")
    elapsed = time.perf_counter() - started
    derived = build_for("derived")
    logger.info("run-lifecycle model: variants=%d derived_reachable=%d derived_edges=%d elapsed=%.3fs", len(VARIANTS), len(derived.configs), derived.edge_count, elapsed)
    for line in report:
        logger.info("run-lifecycle model: %s", line)
    assert len(VARIANTS) == 4
    assert len(derived.configs) > 100, "the explored graph is suspiciously small"
    assert elapsed < ELAPSED_CEILING_SECONDS, f"the model check took {elapsed:.1f}s (ceiling {ELAPSED_CEILING_SECONDS:.0f}s)"
