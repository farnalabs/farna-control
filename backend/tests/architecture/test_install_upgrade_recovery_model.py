"""Exhaustive model check of the install/upgrade/rollback recovery state machine.

The design record is ``docs/architecture/install-upgrade-recovery-model.md``:
it names the 12 interruption cells, the five recorded decisions and the
assumptions, and every property below names the test that proves it (the
bidirectional map is checked by ``test_recovery_boot_wiring.py``). The support
engine is ``tests/architecture/install_recovery_model.py``; the conformance
pins that read the shipped boot files are in
``tests/unit/launcher/test_recovery_boot_wiring.py``.

Properties proven here:

Safety, over every reachable configuration:
  * S1 a snapshot is restored only if it passes the integrity predicate.
  * S2 no release migrates a database above its own head or above the schema
    pin, and a migration crash leaves a complete chain state (never torn).
  * S3 a path that can snapshot never migrates without one when a migration is
    pending; the Fly gap is the ONE declared, pinned exclusion.
  * S4 retention never deletes the last intact snapshot of the database's
    current schema.
  * S5 a completed restore pins the schema.
  * S6 no boot treats ``current`` as the release to run unless the marker says
    the swap was committed by a healthy boot.
  * D1/D2/D5 decision properties: an uncommitted marker refuses under an
    orchestrator and never competes; a native fallback is recorded once and
    blocks the next upgrade until acknowledged; a pin is cleared only by an
    explicit operator command.

Liveness, over the operator-aware move set (operator actions are modelled but
excluded from automated progress; at most one is allowed):
  * L1 every interruption cell reaches a running release with at most one
    operator action.
  * L2 no interruption point is a dead end.
  * L3 every chosen stop prints the next command on the path that stopped.

Run the report locally with::

    uv run --no-sync pytest tests/architecture/test_install_upgrade_recovery_model.py \
        --log-cli-level=INFO -o log_cli=true -q
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Final

import pytest

from farna.launcher import upgrade
from tests.architecture import install_recovery_model as m

logger = logging.getLogger(__name__)

#: Wall-clock ceiling for building and checking every variant.
ELAPSED_CEILING_SECONDS: Final[float] = 60.0

_COMPLETE_DUMP: Final[bytes] = b"--\n-- PostgreSQL database dump\n--\n\n-- PostgreSQL database dump complete\n\n"
_TRUNCATED_DUMP: Final[bytes] = b"--\n-- PostgreSQL database dump\n--\n\nCREATE TABLE t (id int);\n"


def _up_shipped() -> m.UpgradeBuild:
    return m.explore_upgrade(m.VARIANT_SHIPPED)


def _restore_shipped() -> m.RestoreBuild:
    return m.explore_restore(m.VARIANT_SHIPPED)


def _snapshots_shipped() -> m.RetentionBuild:
    return m.explore_snapshots(m.VARIANT_SHIPPED)


# ---------------------------------------------------------------------------
# S1-S6 safety properties on the shipped model.
# ---------------------------------------------------------------------------
def test_s1_a_snapshot_is_restored_only_if_intact() -> None:
    """S1: the replay commit never accepts a snapshot that fails the integrity predicate."""
    build = _restore_shipped()
    assert not m.s1_restore_integrity_violations(build)


def test_s2_no_release_migrates_above_its_head_or_the_pin() -> None:
    """S2: no migration above the release head or the pin, and no torn schema is reachable."""
    build = _up_shipped()
    assert not m.s2_migration_authority_violations(build)


def test_s3_a_capable_path_never_migrates_without_a_snapshot() -> None:
    """S3: a pending migration on a snapshot-capable path always has a verified snapshot."""
    build = _up_shipped()
    assert not m.s3_migration_snapshot_violations(build)


def test_s4_retention_never_deletes_the_last_intact_current_schema_snapshot() -> None:
    """S4: retention keeps the newest intact snapshot recording the database's current schema."""
    build = _snapshots_shipped()
    assert not m.s4_retention_violations(build)


def test_s5_a_completed_restore_pins_the_schema() -> None:
    """S5: a completed restore (and any post-commit state) carries the restored schema pin."""
    build = _restore_shipped()
    assert not m.s5_restore_pin_violations(build)


def test_s6_no_boot_trusts_an_uncommitted_current() -> None:
    """S6: no boot runs the swapped release unless the marker committed on a healthy boot."""
    build = _up_shipped()
    assert not m.s6_current_authority_violations(build)


# ---------------------------------------------------------------------------
# L1-L3 liveness properties on the shipped model.
# ---------------------------------------------------------------------------
def test_l1_every_interruption_point_reaches_a_running_release_with_at_most_one_operator_action() -> None:
    """L1: every cell reaches a running release using at most one operator action."""
    upgrade_build = _up_shipped()
    restore_build = _restore_shipped()
    assert not m.recovery_traps_upgrade(upgrade_build)
    assert not m.recovery_traps_restore(restore_build)


def test_l2_no_interruption_point_is_a_dead_end() -> None:
    """L2: no reachable cell configuration has zero outgoing recovery moves."""
    assert not m.dead_end_cell_states_upgrade(_up_shipped())
    assert not m.dead_end_cell_states_restore(_restore_shipped())


def test_l3_every_chosen_stop_prints_the_next_command() -> None:
    """L3: every chosen-stop edge lands on a state naming the next command."""
    assert not m.stop_command_violations(_up_shipped())
    assert not m.stop_command_violations(_restore_shipped())


# ---------------------------------------------------------------------------
# Decision-coverage properties (D1, D2, D5).
# ---------------------------------------------------------------------------
def test_d1_an_uncommitted_marker_never_competes_under_an_orchestrator() -> None:
    """D1: the refusal state has no automated restore/rollback edge."""
    assert not m.orchestrator_competition_violations(_up_shipped())


def test_d2_a_native_fallback_is_recorded_and_blocks_the_next_upgrade() -> None:
    """D2: the fallback is recorded in the marker and a further upgrade refuses until acknowledged."""
    assert not m.fallback_once_violations(_up_shipped())


def test_d5_a_pin_is_cleared_only_by_an_explicit_operator_command() -> None:
    """D5: no automated boot or edge ever clears a schema pin."""
    assert not m.pin_cleared_automatically(_up_shipped())
    assert not m.pin_cleared_automatically(_restore_shipped())


# ---------------------------------------------------------------------------
# The cell table, decisions, assumptions and the explicit undecided set.
# ---------------------------------------------------------------------------
def test_all_twelve_cells_are_reachable_and_resolved() -> None:
    reached = m.cells_reached(_up_shipped()) | m.cells_reached(_restore_shipped())
    assert reached == frozenset(m.CELL_IDS)
    assert len(m.CELLS) == 12
    for cell in m.CELLS:
        assert cell.decisions or cell.assumptions, f"cell {cell.id} has neither a decision nor an assumption"
        assert cell.status in (m.STATUS_DECIDED, m.STATUS_ASSUMED)
        if cell.status == m.STATUS_DECIDED:
            assert cell.decisions, f"decided cell {cell.id} names no decision"
            assert not cell.assumptions, f"decided cell {cell.id} also claims an assumption"
        else:
            assert cell.assumptions, f"assumed cell {cell.id} names no assumption"
            assert not cell.decisions, f"assumed cell {cell.id} also claims a decision"


def test_the_undecided_set_is_empty() -> None:
    """All five decisions are taken, so no cell is left undecided."""
    assert not m.UNDECIDED_CELLS
    assert not m.unresolved_cells()
    assert set(m.DECISIONS) == set(m.DECISION_IDS)


def test_each_recorded_decision_decides_a_cell_and_each_assumption_backs_one() -> None:
    decided = {decision for cell in m.CELLS for decision in cell.decisions}
    assumed = {assumption for cell in m.CELLS for assumption in cell.assumptions}
    assert decided == set(m.DECISION_IDS)
    assert assumed == set(m.ASSUMPTION_IDS)
    assert decided.isdisjoint(assumed)


@pytest.mark.parametrize("explorer_name", ["upgrade", "restore", "snapshots"])
def test_an_undecided_cell_refuses_to_explore(monkeypatch: pytest.MonkeyPatch, explorer_name: str) -> None:
    """The model fails loudly while any cell is undecided; it cannot invent an answer."""
    monkeypatch.setattr(m, "UNDECIDED_CELLS", frozenset({"mid_migration"}))
    explorers = {
        "upgrade": m.explore_upgrade,
        "restore": m.explore_restore,
        "snapshots": m.explore_snapshots,
    }
    with pytest.raises(m.UnresolvedRecoveryCellError):
        explorers[explorer_name](m.VARIANT_SHIPPED)


def test_a_cell_with_neither_decision_nor_assumption_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    unresolved_cell = m.RecoveryCell("ghost", "an unrecorded point", m.STATUS_ASSUMED, (), (), "none")
    monkeypatch.setattr(m, "CELLS", (*m.CELLS, unresolved_cell))
    assert "ghost" in m.unresolved_cells()
    with pytest.raises(m.UnresolvedRecoveryCellError):
        m.assert_no_undecided_cells()


# ---------------------------------------------------------------------------
# Totality of the recovery transition table.
# ---------------------------------------------------------------------------
def test_recovery_table_is_total_over_every_cell_and_mode() -> None:
    expected = {(cell, mode) for cell in m.CELL_IDS for mode in m.MODES}
    assert set(m.RECOVERY_TABLE) == expected


def test_a_missing_recovery_table_key_fails_loudly() -> None:
    with pytest.raises(KeyError):
        m.recovery_action("mid_migration", "not_a_mode")
    with pytest.raises(KeyError):
        m.recovery_action("not_a_cell", m.MODE_NATIVE)


def test_every_declared_recovery_action_names_a_reachable_action() -> None:
    declared = set(m.RECOVERY_TABLE.values())
    used = {action for _src, action, _dst in _up_shipped().edges}
    used.update(action for _src, action, _dst in _restore_shipped().edges)
    assert declared <= used
    assert m.OPERATOR_ACTIONS.isdisjoint(m.AUTOMATED_ACTIONS)
    every_action: set[str] = set()
    for name in m.VARIANTS:
        every_action.update(action for _src, action, _dst in m.explore_upgrade(name).edges)
        every_action.update(action for _src, action, _dst in m.explore_restore(name).edges)
        every_action.update(action for _src, action, _dst in m.explore_snapshots(name).edges)
    assert every_action == m.OPERATOR_ACTIONS | m.AUTOMATED_ACTIONS


# ---------------------------------------------------------------------------
# Assumption tests (A2 and A3 here; A1/A4/A5/A6 pin the shipped boot files).
# ---------------------------------------------------------------------------
def _write_snapshot(root: Path, payload: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    snapshot = root / f"{m.SNAPSHOT_DIR_PREFIX}test"
    snapshot.mkdir()
    dump = snapshot / "database.sql"
    dump.write_bytes(payload)
    checksum = hashlib.sha256(payload).hexdigest()
    manifest = {
        "snapshot_for_upgrade": True,
        "dump_name": "database.sql",
        "dump_bytes": len(payload),
        "dump_sha256": checksum,
    }
    (snapshot / m.SNAPSHOT_MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    restore_manifest = {"file_checksums": {"database.sql": checksum}, "schema_versions": ["s1"]}
    (snapshot / "backup-info.json").write_text(json.dumps(restore_manifest), encoding="utf-8")
    return snapshot


def test_assumption_a2_an_incomplete_snapshot_is_never_intact(tmp_path: Path) -> None:
    """A2: production's integrity predicate rejects a truncated dump; the model discards it."""
    truncated = _write_snapshot(tmp_path / "truncated", _TRUNCATED_DUMP)
    assert upgrade.snapshot_is_intact(truncated) is False
    intact = _write_snapshot(tmp_path / "intact", _COMPLETE_DUMP)
    assert upgrade.snapshot_is_intact(intact) is True
    build = _up_shipped()
    recovery_edges = [edge for edge in build.edges if edge[0].phase == m.PHASE_MID_DUMP and edge[1] == m.ACTION_DISCARD_INCOMPLETE_SNAPSHOT]
    assert recovery_edges
    saw_fresh_dump = False
    for src, _action, dst in recovery_edges:
        if src.snapshot == m.SNAPSHOT_NONE:
            saw_fresh_dump = True
        assert dst.phase == m.PHASE_RUNNING_OLD
        assert dst.current == m.RELEASE_OLD
        assert dst.schema == src.schema
        assert dst.snapshot == src.snapshot
    assert saw_fresh_dump, "a first upgrade's interrupted dump must be discarded, not recorded"


def test_assumption_a3_after_verified_dump_before_stop_recovers_old_release() -> None:
    """A3: a crash after the verified dump leaves the old release current."""
    build = _up_shipped()
    after_dump = [state for state in build.states if state.phase == m.PHASE_AFTER_DUMP]
    assert after_dump
    for state in after_dump:
        assert state.current == m.RELEASE_OLD
    aborts = [edge for edge in build.edges if edge[0].phase == m.PHASE_AFTER_DUMP and edge[1] == m.ACTION_ABORT_TO_OLD]
    assert aborts
    for src, _action, dst in aborts:
        assert dst.phase == m.PHASE_RUNNING_OLD
        assert dst.current == m.RELEASE_OLD
        assert dst.schema == src.schema


# ---------------------------------------------------------------------------
# D4: crash between every post-commit step resumes to completion.
# ---------------------------------------------------------------------------
def _resume_path_to_done(build: m.RestoreBuild, start: m.RestoreState) -> list[str]:
    """BFS over resume edges to the completed (pinned) restore state."""
    adjacency: dict[m.RestoreState, list[tuple[str, m.RestoreState]]] = {}
    for src, action, dst in build.edges:
        adjacency.setdefault(src, []).append((action, dst))
    previous: dict[m.RestoreState, tuple[m.RestoreState, str]] = {}
    seen = {start}
    queue: deque[m.RestoreState] = deque([start])
    while queue:
        node = queue.popleft()
        if node.phase == m.PHASE_RESTORE_DONE:
            path: list[str] = []
            while node in previous:
                parent, action = previous[node]
                path.append(action)
                node = parent
            return list(reversed(path))
        for action, nxt in adjacency.get(node, []):
            if nxt in seen:
                continue
            seen.add(nxt)
            previous[nxt] = (node, action)
            queue.append(nxt)
    return []


def test_d4_crash_between_every_post_commit_step_resumes() -> None:
    """From every post-commit step index, the next start completes the rest automatically."""
    build = _restore_shipped()
    steps = len(m.POST_COMMIT_STEPS)
    for step_index in range(steps):
        candidates = [state for state in build.states if state.phase == m.PHASE_RESTORE_AFTER_COMMIT and state.restore_step == step_index]
        assert candidates, f"post-commit step {step_index} is not reachable"
        for state in candidates:
            path = _resume_path_to_done(build, state)
            assert path, f"restore did not resume from post-commit step {step_index}"
            assert set(path) == {m.ACTION_RESUME_POST_COMMIT}
            assert len(path) == steps - step_index


def test_every_post_commit_step_rerun_is_idempotent() -> None:
    """Every completed post-commit step can be re-run without changing the state."""
    build = _restore_shipped()
    rerun_sources = {src for src, action, dst in build.edges if action == m.ACT_RERUN_POST_STEP and src == dst}
    for step_index in range(1, len(m.POST_COMMIT_STEPS)):
        assert any(state.restore_step == step_index for state in rerun_sources)


# ---------------------------------------------------------------------------
# Teeth: each checker flags a synthetic violation (not a tautology).
# ---------------------------------------------------------------------------
def test_s6_teeth_an_uncommitted_current_boot_is_flagged() -> None:
    src = m.UpState(m.MODE_ORCHESTRATOR, m.PHASE_AFTER_SWAP, m.RELEASE_NEW, m.SCHEMA_OLD, m.MARKER_UNCOMMITTED, m.SNAPSHOT_NONE, m.PIN_NONE, m.GUIDANCE_NONE)
    dst = src._replace(phase=m.PHASE_RUNNING_NEW)
    forged = m.UpgradeBuild("forged", (src, dst), ((src, m.ACT_NEXT_START, dst),))
    assert m.s6_current_authority_violations(forged)


def test_s2_teeth_a_torn_schema_state_is_flagged() -> None:
    torn = m.UpState(m.MODE_NATIVE, m.PHASE_MID_MIGRATION, m.RELEASE_NEW, m.SCHEMA_TORN, m.MARKER_UNCOMMITTED, m.SCHEMA_OLD, m.PIN_NONE, m.GUIDANCE_NONE)
    forged = m.UpgradeBuild("forged", (torn,), ())
    assert m.s2_migration_authority_violations(forged)


def test_s3_teeth_a_snapshot_capable_migration_without_snapshot_is_flagged() -> None:
    src = m.UpState(m.MODE_ORCHESTRATOR, m.PHASE_AFTER_SWAP, m.RELEASE_NEW, m.SCHEMA_OLD, m.MARKER_UNCOMMITTED, m.SNAPSHOT_NONE, m.PIN_NONE, m.GUIDANCE_NONE)
    dst = src._replace(phase=m.PHASE_MIGRATION_APPLIED, schema=m.SCHEMA_NEW)
    forged = m.UpgradeBuild("forged", (src, dst), ((src, m.ACT_BOOT_NEW, dst),))
    assert m.s3_migration_snapshot_violations(forged)


def test_s1_teeth_a_damaged_snapshot_commit_is_flagged() -> None:
    src = m.RestoreState(m.MODE_NATIVE, m.PHASE_RESTORE_BEFORE_COMMIT, m.SCHEMA_NEW, m.RELEASE_NEW, m.PIN_NONE, 0, False, m.GUIDANCE_NONE)
    dst = src._replace(phase=m.PHASE_RESTORE_AFTER_COMMIT, schema=m.SCHEMA_OLD, intact=True, pin=m.SCHEMA_OLD)
    forged = m.RestoreBuild("forged", (src, dst), ((src, m.ACT_REPLAY_COMMIT, dst),))
    assert m.s1_restore_integrity_violations(forged)


def test_s5_teeth_an_unpinned_completed_restore_is_flagged() -> None:
    done = m.RestoreState(m.MODE_NATIVE, m.PHASE_RESTORE_DONE, m.SCHEMA_OLD, m.RELEASE_NEW, m.PIN_NONE, 4, True, m.GUIDANCE_NONE)
    forged = m.RestoreBuild("forged", (done,), ())
    assert m.s5_restore_pin_violations(forged)


def test_s4_teeth_deleting_the_last_current_schema_snapshot_is_flagged() -> None:
    src = m.RetentionState(m.SCHEMA_OLD, (m.Snap(m.SCHEMA_NEW, True), m.Snap(m.SCHEMA_OLD, True)))
    dst = m.RetentionState(m.SCHEMA_OLD, (m.Snap(m.SCHEMA_NEW, True),))
    forged = m.RetentionBuild("forged", (src, dst), ((src, m.ACT_PRUNE, dst),))
    assert m.s4_retention_violations(forged)


def test_l3_teeth_a_stop_without_a_command_is_flagged() -> None:
    src = m.UpState(m.MODE_ORCHESTRATOR, m.PHASE_AFTER_SWAP, m.RELEASE_NEW, m.SCHEMA_OLD, m.MARKER_UNCOMMITTED, m.SNAPSHOT_NONE, m.PIN_NONE, m.GUIDANCE_NONE)
    dst = src._replace(phase=m.PHASE_REFUSED, guidance=m.GUIDANCE_NONE)
    forged = m.UpgradeBuild("forged", (src, dst), ((src, m.ACTION_REFUSE_UNCOMMITTED, dst),))
    assert m.stop_command_violations(forged)


def test_d1_teeth_an_automated_rollback_under_an_orchestrator_is_flagged() -> None:
    src = m.UpState(m.MODE_ORCHESTRATOR, m.PHASE_REFUSED, m.RELEASE_NEW, m.SCHEMA_OLD, m.MARKER_UNCOMMITTED, m.SCHEMA_OLD, m.PIN_NONE, m.GUIDANCE_RESTORE)
    dst = src._replace(phase=m.PHASE_RUNNING_OLD, current=m.RELEASE_OLD, marker=m.MARKER_NONE, guidance=m.GUIDANCE_NONE)
    forged = m.UpgradeBuild("forged", (src, dst), ((src, m.ACT_AUTOMATIC_ROLLBACK, dst),))
    assert m.orchestrator_competition_violations(forged)


def test_d5_teeth_an_automated_pin_clear_is_flagged() -> None:
    src = m.RestoreState(m.MODE_NATIVE, m.PHASE_RESTORE_HEALTHY, m.SCHEMA_OLD, m.RELEASE_OLD, m.SCHEMA_OLD, 4, True, m.GUIDANCE_NONE)
    dst = src._replace(pin=m.PIN_NONE)
    forged = m.RestoreBuild("forged", (src, dst), ((src, m.ACT_PLAIN_BOOT, dst),))
    assert m.pin_cleared_automatically(forged)


# ---------------------------------------------------------------------------
# Differentials: every wrong variant must fail its named property.
# ---------------------------------------------------------------------------
def test_differential_migrate_without_snapshot_fails_s3() -> None:
    assert not m.s3_migration_snapshot_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_MIGRATE_WITHOUT_SNAPSHOT)
    assert m.s3_migration_snapshot_violations(broken), "dropping the snapshot guard must allow a snapshotless migrate"


def test_differential_non_atomic_migration_fails_s2() -> None:
    assert not m.s2_migration_authority_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_NON_ATOMIC_MIGRATION)
    assert m.s2_migration_authority_violations(broken), "a non-atomic chain must leave a torn schema reachable"


def test_differential_boot_ignores_pin_fails_s2() -> None:
    assert not m.s2_migration_authority_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_BOOT_IGNORES_PIN)
    assert m.s2_migration_authority_violations(broken), "a boot that ignores the pin migrates above it"


def test_differential_boot_trusts_current_fails_s6() -> None:
    assert not m.s6_current_authority_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_BOOT_TRUSTS_CURRENT)
    assert m.s6_current_authority_violations(broken), "trusting an uncommitted current must be rejected"


def test_differential_fallback_not_recorded_fails_d2() -> None:
    assert not m.fallback_once_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_FALLBACK_NOT_RECORDED)
    assert m.fallback_once_violations(broken), "a fallback that is not recorded in the marker must fail D2"


def test_differential_stop_without_command_fails_l3() -> None:
    assert not m.stop_command_violations(_up_shipped())
    assert not m.stop_command_violations(_restore_shipped())
    broken_up = m.explore_upgrade(m.VARIANT_STOP_WITHOUT_COMMAND)
    broken_restore = m.explore_restore(m.VARIANT_STOP_WITHOUT_COMMAND)
    assert m.stop_command_violations(broken_up)
    assert m.stop_command_violations(broken_restore)


def test_differential_refusal_dead_end_fails_l1() -> None:
    assert not m.recovery_traps_upgrade(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_REFUSAL_DEAD_END)
    assert m.recovery_traps_upgrade(broken), "a refusal with no operator recovery dead-ends the cell"


def test_differential_boot_clears_pin_fails_pin_guard() -> None:
    assert not m.pin_cleared_automatically(_up_shipped())
    assert not m.pin_cleared_automatically(_restore_shipped())
    broken_up = m.explore_upgrade(m.VARIANT_BOOT_CLEARS_PIN)
    broken_restore = m.explore_restore(m.VARIANT_BOOT_CLEARS_PIN)
    assert m.pin_cleared_automatically(broken_up)
    assert m.pin_cleared_automatically(broken_restore)


def test_differential_orchestrator_competes_fails_d1() -> None:
    assert not m.orchestrator_competition_violations(_up_shipped())
    broken = m.explore_upgrade(m.VARIANT_ORCHESTRATOR_COMPETES)
    assert m.orchestrator_competition_violations(broken), "an automatic rollback under an orchestrator must be rejected"


def test_differential_restore_accepts_corrupt_fails_s1() -> None:
    assert not m.s1_restore_integrity_violations(_restore_shipped())
    broken = m.explore_restore(m.VARIANT_RESTORE_ACCEPTS_CORRUPT)
    assert m.s1_restore_integrity_violations(broken), "restoring a snapshot that fails the integrity predicate must fail S1"


def test_differential_restore_without_pin_fails_s5() -> None:
    assert not m.s5_restore_pin_violations(_restore_shipped())
    broken = m.explore_restore(m.VARIANT_RESTORE_WITHOUT_PIN)
    assert m.s5_restore_pin_violations(broken), "a completed restore without the schema pin must fail S5"


def test_differential_restore_not_resumable_fails_l1_and_l2() -> None:
    assert not m.recovery_traps_restore(_restore_shipped())
    assert not m.dead_end_cell_states_restore(_restore_shipped())
    broken = m.explore_restore(m.VARIANT_RESTORE_NOT_RESUMABLE)
    assert m.recovery_traps_restore(broken), "a restore whose post-commit steps never resume strands the cell"
    assert m.dead_end_cell_states_restore(broken), "step 0 of a non-resumable restore is a dead end"


def test_differential_retention_forgets_current_schema_fails_s4() -> None:
    assert not m.s4_retention_violations(_snapshots_shipped())
    broken = m.explore_snapshots(m.VARIANT_RETENTION_FORGETS_CURRENT)
    assert m.s4_retention_violations(broken), "retention that forgets the current schema must fail S4"


# ---------------------------------------------------------------------------
# Vacuity control: literal liveness accepts a loud stop and cannot distinguish.
# ---------------------------------------------------------------------------
def test_vacuous_liveness_cannot_distinguish_a_dead_end() -> None:
    """A property that accepts a loud stop passes the dead-end variant; the operative L1 fails it."""
    broken = m.explore_upgrade(m.VARIANT_REFUSAL_DEAD_END)
    assert not m.vacuous_liveness_traps_upgrade(broken), "vacuous liveness must pass the broken refusal dead end"
    assert m.recovery_traps_upgrade(broken), "the operative L1 must report the dead-ended cell"
    assert not m.vacuous_liveness_traps_upgrade(_up_shipped())
    assert not m.recovery_traps_upgrade(_up_shipped())


# ---------------------------------------------------------------------------
# Report and wall-clock budget.
# ---------------------------------------------------------------------------
def test_report_and_time_budget() -> None:
    """Build every variant, log the shape and verdicts, and bound the wall clock."""
    started = time.perf_counter()
    for name in m.VARIANTS:
        upgrade_build = m.explore_upgrade(name)
        restore_build = m.explore_restore(name)
        retention_build = m.explore_snapshots(name)
        failures: list[str] = []
        if m.s2_migration_authority_violations(upgrade_build):
            failures.append("S2")
        if m.s3_migration_snapshot_violations(upgrade_build):
            failures.append("S3")
        if m.s6_current_authority_violations(upgrade_build):
            failures.append("S6")
        if m.fallback_once_violations(upgrade_build):
            failures.append("D2")
        if m.orchestrator_competition_violations(upgrade_build):
            failures.append("D1")
        if m.pin_cleared_automatically(upgrade_build):
            failures.append("D5-pin")
        if m.stop_command_violations(upgrade_build):
            failures.append("L3")
        if m.recovery_traps_upgrade(upgrade_build):
            failures.append("L1")
        if m.dead_end_cell_states_upgrade(upgrade_build):
            failures.append("L2")
        if m.s1_restore_integrity_violations(restore_build):
            failures.append("S1")
        if m.s5_restore_pin_violations(restore_build):
            failures.append("S5")
        if m.stop_command_violations(restore_build):
            failures.append("L3-restore")
        if m.recovery_traps_restore(restore_build):
            failures.append("L1-restore")
        if m.dead_end_cell_states_restore(restore_build):
            failures.append("L2-restore")
        if m.s4_retention_violations(retention_build):
            failures.append("S4")
        verdict = "clean" if not failures else "FAILS " + "+".join(failures)
        logger.info(
            "install-recovery model: variant=%s upgrade=%d/%d restore=%d/%d snapshots=%d/%d verdict=%s",
            name,
            len(upgrade_build.states),
            len(upgrade_build.edges),
            len(restore_build.states),
            len(restore_build.edges),
            len(retention_build.states),
            len(retention_build.edges),
            verdict,
        )
    elapsed = time.perf_counter() - started
    shipped_upgrade = _up_shipped()
    shipped_restore = _restore_shipped()
    shipped_snapshots = _snapshots_shipped()
    logger.info(
        "install-recovery model: variants=%d shipped_upgrade=%d/%d shipped_restore=%d/%d shipped_snapshots=%d/%d elapsed=%.3fs",
        len(m.VARIANTS),
        len(shipped_upgrade.states),
        len(shipped_upgrade.edges),
        len(shipped_restore.states),
        len(shipped_restore.edges),
        len(shipped_snapshots.states),
        len(shipped_snapshots.edges),
        elapsed,
    )
    assert len(m.VARIANTS) == 14
    assert len(shipped_upgrade.states) > 100
    assert len(shipped_restore.states) > 20
    assert len(shipped_snapshots.states) > 100
    assert elapsed < ELAPSED_CEILING_SECONDS
