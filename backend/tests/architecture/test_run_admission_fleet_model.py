"""FAR-3295: the fleet admission / queueing / lease model check.

Exhaustive complement to the run-lifecycle model: proves that a fleet of runs
whose admission, queueing and lease ownership share pipeline/organisation
capacity cannot double-run a run or strand one. The model engine is
``tests/architecture/run_admission_model.py``; the design record is
``docs/architecture/run-admission-fleet-model.md`` (that document names every
property below and the test that proves it, and this module names the document —
the bidirectional map is itself checked in ``test_run_admission_wiring.py``).

The properties map to the ticket as:

* P1 ownership       — :func:`test_p1_a_duplicate_claim_of_a_live_run_loses`
* P2 totality        — :func:`test_p2_totality_covers_every_pending_shape`
* P2 liveness        — :func:`test_p2_liveness_forward_progress`
* P2-safety          — :func:`test_p2_supersession_never_terminalises_a_live_run`
* P3 supersession    — :func:`test_p3_no_pending_marker_is_node_started`
* P4 lease           — :func:`test_p4_a_live_claim_is_never_redispatched`
* P5 reservation     — :func:`test_p5_the_script_lease_has_a_single_holder`

The differential (:func:`test_differential_expiry_without_pending_guard_fails`,
:func:`test_differential_redispatch_ignoring_a_live_reservation_fails`,
:func:`test_differential_admission_without_self_credit_fails`) proves each wrong
variant must fail; :func:`test_vacuous_liveness_cannot_distinguish` proves the
"everything reaches terminal by failing" liveness cannot distinguish the wrong
admission from the shipped one.

Run the report locally with::

    uv run --no-sync pytest tests/architecture/test_run_admission_fleet_model.py \
        --log-cli-level=INFO -o log_cli=true -q
"""

from __future__ import annotations

import logging
import time
from typing import Final

import pytest

from tests.architecture import run_admission_model as m

logger = logging.getLogger(__name__)

#: Wall-clock ceiling for building + checking every variant. A future state
#: explosion must fail loudly rather than silently slow the architecture job.
ELAPSED_CEILING_SECONDS: Final[float] = 60.0

_PENDING: Final[str] = "pending"
_RUNNING: Final[str] = "running"


def _shipped_fleet() -> m.Build:
    return m.fleet_build(m.VARIANT_SHIPPED)


def _shipped_lease() -> m.LeaseBuild:
    return m.lease_build(m.VARIANT_SHIPPED)


# ---------------------------------------------------------------------------
# P1 — ownership: a duplicate job loses the claim fence.
# ---------------------------------------------------------------------------
def test_p1_a_duplicate_claim_of_a_live_run_loses() -> None:
    """P1: a live (fresh) claim is never superseded, over the whole shipped graph."""
    build = _shipped_fleet()
    assert build.configs, "the fleet graph is empty"
    assert not m.no_live_claim_is_superseded(build)


def test_p1_teeth_a_superseded_live_claim_is_flagged() -> None:
    """Teeth: an edge that flips a running owner A -> B is reported (not vacuous)."""
    before = m.canonical([m.Run(_RUNNING, 0, m.OWNER_A, m.MARKER_NONE, m.PHASE_PRE, 1, m.DISPATCHER_SAQ, 0, 1)])
    after = m.canonical([m.Run(_RUNNING, 0, m.OWNER_B, m.MARKER_NONE, m.PHASE_PRE, 1, m.DISPATCHER_SAQ, 0, 1)])
    forged = m.Build("forged", (before,), {before: [after]}, 1)
    assert m.no_live_claim_is_superseded(forged)


# ---------------------------------------------------------------------------
# P2 — totality and liveness.
# ---------------------------------------------------------------------------
def test_p2_totality_covers_every_pending_shape() -> None:
    """P2a: no reachable configuration is a pending trap (the reaper union is total)."""
    build = _shipped_fleet()
    assert not m.pending_totality_traps(build)


def test_p2_totality_teeth_a_bound_pending_run_is_a_trap() -> None:
    """Teeth: a non-excluded pending run with no outgoing edge is reported."""
    stuck = m.canonical([m.Run(_PENDING, 0, m.OWNER_NONE, m.MARKER_NONE, m.PHASE_PRE, 1, m.DISPATCHER_NULL, 0, 1)])
    forged = m.Build("forged", (stuck,), {stuck: []}, 0)
    traps = m.pending_totality_traps(forged)
    assert traps, "a pending run with no bound must be flagged as a totality violation"


def test_p2_liveness_forward_progress() -> None:
    """P2b: every reachable configuration can make forward progress to the goal."""
    build = _shipped_fleet()
    assert not m.forward_traps(build, m.VARIANT_SHIPPED)


def test_p2_supersession_never_terminalises_a_live_run() -> None:
    """P2-safety: the queue supersession never rejects a running run."""
    build = _shipped_fleet()
    assert not m.supersession_terminalised_a_live_run(build)


def test_p2_capacity_bound_holds() -> None:
    """No reachable configuration exceeds a pipeline or org holder bound."""
    build = _shipped_fleet()
    assert not m.capacity_over_holders(build)


# ---------------------------------------------------------------------------
# P3 — supersession: no pending + marker + node-started.
# ---------------------------------------------------------------------------
def test_p3_no_pending_marker_is_node_started() -> None:
    """P3: no reachable run is pending + capacity marker + node-started."""
    build = _shipped_fleet()
    assert not m.pending_with_marker_and_node_started(build)


def test_p3_teeth_a_pending_marker_node_started_state_is_flagged() -> None:
    """Teeth: the exact forbidden triple is reported when it occurs."""
    bad = m.canonical([m.Run(_PENDING, 0, m.OWNER_NONE, m.MARKER_PIPELINE, m.PHASE_NODE, 1, m.DISPATCHER_SAQ, 0, 1)])
    forged = m.Build("forged", (bad,), {bad: []}, 0)
    assert m.pending_with_marker_and_node_started(forged)


# ---------------------------------------------------------------------------
# P4 — lease: a live claim is never re-dispatched.
# ---------------------------------------------------------------------------
def test_p4_a_live_claim_is_never_redispatched() -> None:
    """P4: no reachable edge re-dispatches a run that owns a live claim."""
    build = _shipped_fleet()
    assert not m.no_live_claim_is_redispatched(build)


def test_p4_a_fresh_lease_is_never_reset() -> None:
    """P4: only a STALE heartbeat makes a run re-dispatchable; a fresh one never resets."""
    build = _shipped_lease()
    assert not m.a_fresh_running_lease_is_never_reset(build)


def test_p4_teeth_a_redispatched_live_claim_is_flagged() -> None:
    """Teeth: running(owner) -> pending(job) is reported as a live-claim re-dispatch."""
    before = m.canonical([m.Run(_RUNNING, 0, m.OWNER_A, m.MARKER_NONE, m.PHASE_PRE, 1, m.DISPATCHER_SAQ, 0, 1)])
    after = m.canonical([m.Run(_PENDING, 0, m.OWNER_NONE, m.MARKER_NONE, m.PHASE_PRE, 1, m.DISPATCHER_SAQ, 1, 1)])
    forged = m.Build("forged", (before,), {before: [after]}, 1)
    assert m.no_live_claim_is_redispatched(forged)


# ---------------------------------------------------------------------------
# P5 — reservation: the script lease has a single holder.
# ---------------------------------------------------------------------------
def test_p5_the_script_lease_has_a_single_holder() -> None:
    """P5: no reachable lease state holds a live script lease off a running run."""
    build = _shipped_lease()
    assert not m.lease_pending_with_live_reservation(build)
    assert not m.lease_reset_a_live_lease(build)


def test_p5_teeth_a_pending_script_lease_is_flagged() -> None:
    """Teeth: a pending run still holding the script lease is reported."""
    before = (m.Lease(_RUNNING, m.PHASE_PRE, m.HB_STALE, m.RESERVATION_SCRIPT),)
    after = (m.Lease(_PENDING, m.PHASE_PRE, m.HB_STALE, m.RESERVATION_SCRIPT),)
    forged = m.LeaseBuild("forged", (before, after), {before: [after], after: []}, 1)
    assert m.lease_pending_with_live_reservation(forged)
    assert m.lease_reset_a_live_lease(forged)


# ---------------------------------------------------------------------------
# Differential — each wrong variant must fail.
# ---------------------------------------------------------------------------
def test_differential_expiry_without_pending_guard_fails() -> None:
    """Queue expiry without the pending guard terminalises a live run."""
    assert not m.supersession_terminalised_a_live_run(_shipped_fleet())
    broken = m.fleet_build(m.VARIANT_EXPIRY_NO_PENDING_GUARD)
    assert m.supersession_terminalised_a_live_run(broken), "dropping the pending guard must reject a running run"


def test_differential_redispatch_ignoring_a_live_reservation_fails() -> None:
    """A reset that ignores a live script lease leaves pending + live lease reachable."""
    assert not m.lease_pending_with_live_reservation(_shipped_lease())
    broken = m.lease_build(m.VARIANT_REDISPATCH_IGNORES_RESERVATION)
    assert m.lease_pending_with_live_reservation(broken), "ignoring the live lease must leave pending + live lease"


def test_differential_admission_without_self_credit_fails() -> None:
    """Admission without self-credit refuses a legitimately-admittable run: it never runs."""
    shipped = _shipped_fleet()
    assert any(run.status == _RUNNING and run.pipeline == 0 for config in shipped.configs for run in config)
    broken = m.fleet_build(m.VARIANT_ADMISSION_NO_SELF_CREDIT)
    # At cap 1 with zero other holders the shipped rule admits (0 < 1) but the bug
    # counts the run itself (1 < 1 is false), so NO pipeline-0 run ever starts.
    assert not any(run.status == _RUNNING and run.pipeline == 0 for config in broken.configs for run in config), "the no-self-credit admission must never start a run"
    assert m.forward_traps(broken, m.VARIANT_ADMISSION_NO_SELF_CREDIT), "the no-self-credit admission must trap forward progress"


def test_vacuous_liveness_cannot_distinguish() -> None:
    """The 'everything reaches terminal by failing' liveness is vacuous.

    It passes the broken ``no_self_credit`` model (``literal_liveness_traps`` is
    empty for it) and therefore cannot distinguish the shipped admission from the
    bug; the operative liveness (which forbids the give-up edges) does.
    """
    broken = m.fleet_build(m.VARIANT_ADMISSION_NO_SELF_CREDIT)
    assert not m.literal_liveness_traps(broken), "literal liveness must pass the broken model (that is the vacuity)"
    assert m.forward_traps(broken, m.VARIANT_ADMISSION_NO_SELF_CREDIT), "the operative liveness must fail the broken model"


def test_gate_error_is_a_declared_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fail-open capacity read is an explicit assumption, and it can over-admit.

    With the assumption OFF (the shipped proofs) the capacity bound holds; flipped
    ON (a database error in the capacity read), admission admits unconditionally and
    the bound is deliberately NOT claimed — the fail-open is a degradation outside
    the proof's scope, never silently assumed true.
    """
    assert not m.capacity_over_holders(_shipped_fleet())
    monkeypatch.setattr(m, "GATE_ERROR_ADMITS", True)
    monkeypatch.setattr(m, "_BUILDS", {})
    monkeypatch.setattr(m, "_LEASE_BUILDS", {})
    fail_open = m.fleet_build(m.VARIANT_SHIPPED)
    assert m.capacity_over_holders(fail_open), "a fail-open capacity read must be able to over-admit"


# ---------------------------------------------------------------------------
# Report + time budget.
# ---------------------------------------------------------------------------
def test_report_and_time_budget() -> None:
    """Build every variant, log the shape + verdicts, and bound the wall clock."""
    started = time.perf_counter()
    report: list[str] = []
    for variant in m.VARIANTS:
        fleet = m.fleet_build(variant)
        lease = m.lease_build(variant)
        verdict = "clean"
        failures: list[str] = []
        if m.pending_totality_traps(fleet):
            failures.append("P2a")
        if m.forward_traps(fleet, variant):
            failures.append("P2b")
        if m.pending_with_marker_and_node_started(fleet):
            failures.append("P3")
        if m.no_live_claim_is_superseded(fleet):
            failures.append("P1")
        if m.no_live_claim_is_redispatched(fleet):
            failures.append("P4")
        if m.lease_pending_with_live_reservation(lease):
            failures.append("P5")
        if m.supersession_terminalised_a_live_run(fleet):
            failures.append("P2safe")
        if failures:
            verdict = "FAILS " + "+".join(failures)
        report.append(f"variant={variant} fleet={len(fleet.configs)} fleet_edges={fleet.edge_count} lease={len(lease.configs)} verdict={verdict}")
    elapsed = time.perf_counter() - started
    shipped = _shipped_fleet()
    logger.info("run-admission fleet model: variants=%d shipped_reachable=%d shipped_edges=%d elapsed=%.3fs", len(m.VARIANTS), len(shipped.configs), shipped.edge_count, elapsed)
    for line in report:
        logger.info("run-admission fleet model: %s", line)
    assert len(m.VARIANTS) == 4
    assert len(shipped.configs) > 100, "the explored graph is suspiciously small"
    assert elapsed < ELAPSED_CEILING_SECONDS
    assert m.liveness_bound_seconds(600, sweep_period_seconds=60, eligible_rows=500, rows_per_tick=100) == 960
