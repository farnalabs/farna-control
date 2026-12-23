"""Install, upgrade and rollback recovery model — the engine behind the recovery proof.

This is a SUPPORT module (not a test module): it is imported by
``test_install_upgrade_recovery_model.py`` (the exhaustive property checks, the
differentials, the vacuity control and the report), by
``test_recovery_boot_wiring.py`` (the conformance pins that read the shipped
boot files) and by ``docs/architecture/install-upgrade-recovery-model.md`` (the
decision record and the per-cell conformance map).

The model is the specification the five recorded decisions answer, not a
re-implementation of the upgrade code. It explores finite transition graphs to
exhaustion over the recovery-relevant state, so each property is proven over
every reachable configuration rather than sampled:

* :func:`explore_upgrade` — the install/upgrade interruption cells and the
  marker, release, schema, snapshot and pin state they leave behind.
* :func:`explore_restore` — a restore from verified/damaged snapshot through
  the replay commit and the ordered post-commit steps to the pinned schema.
* :func:`explore_snapshots` — the bounded snapshot store and retention.

The 12 interruption cells
-------------------------
``CELLS`` is the cell table from the decision record. Six cells were already
safe and rest on a named assumption (``ASSUMPTIONS``, A1-A6), each with a test
that would fail if the assumption stopped holding. Six cells were the open
questions; all five recorded decisions are now taken and cover them:

* D1 (fail closed and legible to the orchestrator, never compete) covers the
  ``boot_health_gate_failure`` cell.
* D2 (``current`` authority at swap time: native fallback once, recorded)
  covers ``after_swap_before_marker``.
* D3 (whole-chain migration atomicity declared and gated) covers both
  ``mid_migration`` and ``migration_applied_before_app_start``.
* D4 (restore is a resumable protocol completed by the next start) covers
  ``after_replay_commit_before_post_steps``.
* D5 (post-restore schema pin) covers
  ``rollback_between_restore_and_rollback_helper``.

The undecided set is CARRIED EXPLICITLY as :data:`UNDECIDED_CELLS`. Every
exploration entry point calls :func:`assert_no_undecided_cells` first and
raises :class:`UnresolvedRecoveryCellError` while any cell is in that set or
has neither a recorded decision nor an assumption — so the model cannot quietly
invent an answer. All five decisions are taken, so the set is empty.

What is imported from production (so the model cannot drift)
------------------------------------------------------------
The vocabulary and load-bearing constants are imported, never copied:
``farna.launcher.upgrade`` (``UPGRADE_MARKER_FILENAME``,
``UPGRADE_MARKER_SCHEMA_VERSION``, ``SNAPSHOT_PREFIX``,
``SNAPSHOT_MANIFEST_NAME``, ``SNAPSHOT_IN_PROGRESS_NAME``, ``RETENTION_COUNT``)
and ``farna.db.alignment`` (``STATE_AHEAD``, ``STATE_OK``,
``EXIT_DATABASE_AHEAD``). ``test_recovery_boot_wiring.py`` asserts the model's
imported values equal production and pins the shipped boot-file shapes this
model assumes.

What the abstraction hides
--------------------------
* Two releases (``r1`` ships schema ``s1``, ``r2`` ships ``s2``) and one
  pending migration step. The real chain has hundreds of revisions; the model
  only needs old/new/torn to state atomicity, the release ceiling and the pin.
* The snapshot store is a tuple of ``(schema, intact)`` entries; the real
  integrity predicate is ``snapshot_is_intact`` (manifest + checksum + pg_dump
  completion trailer) and the real restore verifier is
  ``_validate_dump_integrity``. The model abstracts both to one ``intact``
  boolean; the wiring pins prove the shipped retention and restore paths both
  enforce checksum + completeness.
* The upgrade marker is abstracted to its decision-relevant states
  (``none`` / ``uncommitted`` / ``committed`` / ``fallback``). The shipped
  writer's key set is pinned; the intent-before-stop and commit-after-health
  writes are a separate behaviour delivery.
* The restore marker and its ordered post-commit steps are modelled as a step
  counter over the four shipped steps; crash-before-replay is one transaction,
  so the database is unchanged at that cell.
* The Fly ``[release]`` stage is the ONE path that migrates without a snapshot
  capability. It is declared as :data:`FLY_GAP_EXCLUSION` and pinned, never
  silently exempt.

The operator move and the vacuous-liveness control
--------------------------------------------------
Operator actions (``acknowledge_failure``, ``operator_restore_rollback``,
``operator_forward_upgrade``, ``rollback_helper``) are modelled as real edges
so safety properties quantify over them, but they are EXCLUDED from
:data:`AUTOMATED_ACTIONS`. The operative liveness property L1 allows at most
ONE operator action on a path to a running release; the vacuous form accepts a
loud stop as a success and so cannot distinguish a refusal dead end — the
differential in the test module proves that.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Final, NamedTuple

from farna.db import alignment
from farna.launcher import restore as restore_protocol
from farna.launcher import upgrade

# ---------------------------------------------------------------------------
# Imported production vocabulary (never copied literals for these).
# ---------------------------------------------------------------------------
MARKER_FILENAME: Final[str] = upgrade.UPGRADE_MARKER_FILENAME
MARKER_SCHEMA_VERSION: Final[int] = upgrade.UPGRADE_MARKER_SCHEMA_VERSION
SNAPSHOT_DIR_PREFIX: Final[str] = upgrade.SNAPSHOT_PREFIX
SNAPSHOT_MANIFEST: Final[str] = upgrade.SNAPSHOT_MANIFEST_NAME
SNAPSHOT_IN_PROGRESS: Final[str] = upgrade.SNAPSHOT_IN_PROGRESS_NAME
RETENTION_RETAIN: Final[int] = upgrade.RETENTION_COUNT
RESTORE_MARKER_FILENAME: Final[str] = restore_protocol.RESTORE_MARKER_FILENAME
RESTORE_MARKER_SCHEMA_VERSION: Final[int] = restore_protocol.RESTORE_MARKER_SCHEMA_VERSION
RESTORE_MARKER_PHASES: Final[frozenset[str]] = restore_protocol.RESTORE_PHASES
RESTORE_COMMIT_SENTINEL_TABLE: Final[str] = restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE
#: The ordered post-commit steps after the replay commit (D4), imported from
#: the shipped restore protocol so the model's step counter cannot drift from
#: the order production records.
POST_COMMIT_STEPS: Final[tuple[str, ...]] = restore_protocol.POST_COMMIT_STEPS
ALIGNMENT_STATE_AHEAD: Final[str] = alignment.STATE_AHEAD
ALIGNMENT_STATE_OK: Final[str] = alignment.STATE_OK
ALIGNMENT_EXIT_DATABASE_AHEAD: Final[int] = alignment.EXIT_DATABASE_AHEAD

#: The exact keys the shipped ``write_upgrade_marker`` persists (pinned by the wiring test).
MARKER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "upgraded_at",
        "previous_version",
        "target_version",
        "pre_upgrade_snapshot",
        "state",
        "fallback_used",
        "fallback_boot_consumed",
        "install_root",
    }
)

#: A snapshot store larger than retention's bound cannot be reached in normal
#: operation; this cap keeps the finite exploration bounded while still letting
#: retention delete a superseded generation.
SNAPSHOT_STORE_CAP: Final[int] = RETENTION_RETAIN + 2

# ---------------------------------------------------------------------------
# The five decisions, the 12 cells and the assumptions.
# ---------------------------------------------------------------------------
DECISION_IDS: Final[tuple[str, ...]] = ("D1", "D2", "D3", "D4", "D5")


class Decision(NamedTuple):
    """One recorded decision from the decision record."""

    id: str
    title: str
    answer: str


DECISIONS: Final[dict[str, Decision]] = {
    "D1": Decision(
        "D1",
        "Fail closed and legible to the orchestrator; never compete; expand and contract required",
        "An uncommitted upgrade marker makes start and the unit pre-start refuse rather "
        "than start silently: non-zero exit, a failing readiness probe, and the state "
        "named in the log and in the marker. The product never starts its own restore or "
        "rollback while an uncommitted marker exists under an orchestrator. Expand and "
        "contract is a requirement so the platform's automatic rollback is safe against a "
        "migrated schema. Accepted residual: a mid-migration crash under an orchestrator "
        "ends as a loud crash loop with alerts, and a human decides between restoring the "
        "snapshot and forward-fixing. Foreclosed: unattended product-level self-healing.",
    ),
    "D2": Decision(
        "D2",
        "The native path falls back to the previous release, loudly and once",
        "`current` is authoritative only when the boot that swapped it committed, which "
        "happens after a passing health gate. An uncommitted swap means the next native "
        "boot runs the previous release, records that it did, and the marker allows that "
        "exactly once so it cannot become a loop; a further upgrade refuses until the "
        "previous failure is acknowledged. Under an orchestrator containers run an image, "
        "not the symlink, so this path is never reached and never competes with a "
        "platform rollback.",
    ),
    "D3": Decision(
        "D3",
        "Whole-chain migration atomicity is declared and gated; exceptions are named",
        "The migration chain is declared atomic: a crash mid-chain leaves the old schema "
        "or the new one, never something in between. A structural gate rejects any "
        "migration opening a side connection unless its revision is on an allowlist. Each "
        "allowlist entry carries two things: why the step cannot be transactional, and "
        "why it is safe to re-run if the version bump rolls back.",
    ),
    "D4": Decision(
        "D4",
        "A restore is a resumable protocol and the next start completes it",
        "A restore marker is written before the replay commit and updated after it. "
        "Every post-commit step (checkpoint re-insertion, credential re-encryption, "
        "posture re-run, data-directory adoption) is idempotent and re-runnable, and the "
        "next start reads the marker and completes the remaining steps automatically "
        "rather than refusing.",
    ),
    "D5": Decision(
        "D5",
        "A restore pins the schema as a migration ceiling",
        "A restore records the restored revision as a durable pin. Any boot refuses to migrate above the pin. The pin is cleared ONLY by an explicit forward upgrade command, never by a boot.",
    ),
}

STATUS_DECIDED: Final[str] = "decided"
STATUS_ASSUMED: Final[str] = "assumed"


class RecoveryCell(NamedTuple):
    """One interruption cell from the decision record."""

    id: str
    point: str
    status: str
    decisions: tuple[str, ...]
    assumptions: tuple[str, ...]
    conformance: str


CELLS: Final[tuple[RecoveryCell, ...]] = (
    RecoveryCell(
        "before_dump",
        "Before the pre-upgrade dump runs",
        STATUS_ASSUMED,
        (),
        ("A1",),
        "launcher/upgrade.py perform_upgrade: preflight and dump precede every destructive step",
    ),
    RecoveryCell(
        "mid_dump",
        "During the pre-upgrade dump",
        STATUS_ASSUMED,
        (),
        ("A2",),
        "launcher/upgrade.py snapshot_is_intact / plain_dump completion trailer; failed dump is swept",
    ),
    RecoveryCell(
        "after_verified_dump_before_stop",
        "After the dump is verified, before the stack is stopped",
        STATUS_ASSUMED,
        (),
        ("A3",),
        "launcher/upgrade.py perform_upgrade: verified snapshot precedes stop_running_stack",
    ),
    RecoveryCell(
        "after_stop_before_swap",
        "After the stack is stopped, before the current swap",
        STATUS_ASSUMED,
        (),
        ("A4",),
        "launcher/upgrade.py perform_upgrade: stop_running_stack precedes the symlink swap",
    ),
    RecoveryCell(
        "mid_swap",
        "During the current symlink swap",
        STATUS_ASSUMED,
        (),
        ("A5",),
        "launcher/upgrade.py atomic_symlink_swap: temp symlink then rename over current",
    ),
    RecoveryCell(
        "after_swap_before_marker",
        "After the swap, before the upgrade marker is committed",
        STATUS_DECIDED,
        ("D2",),
        (),
        "D2: uncommitted swap runs the previous native release once; orchestrator refuses",
    ),
    RecoveryCell(
        "mid_migration",
        "During the migration chain",
        STATUS_DECIDED,
        ("D3",),
        (),
        "D3: whole-chain atomicity; a crash leaves the old schema or the new one, never a torn schema",
    ),
    RecoveryCell(
        "migration_applied_before_app_start",
        "After the migration chain committed, before the app starts",
        STATUS_DECIDED,
        ("D3",),
        (),
        "D3: the committed chain leaves a complete new schema; the uncommitted marker still refuses/falls back",
    ),
    RecoveryCell(
        "boot_health_gate_failure",
        "After a new-release boot fails the health gate",
        STATUS_DECIDED,
        ("D1",),
        (),
        "D1: uncommitted marker refuses legibly to the orchestrator and never competes; native falls back once (D2)",
    ),
    RecoveryCell(
        "mid_restore_before_replay_commit",
        "During a restore, before the replay commit",
        STATUS_ASSUMED,
        (),
        ("A6",),
        "cli/backup.py _run_psql: -1 single transaction; an interrupted replay leaves the database unchanged",
    ),
    RecoveryCell(
        "after_replay_commit_before_post_steps",
        "After the restore replay commit, before the post-commit steps",
        STATUS_DECIDED,
        ("D4",),
        (),
        "D4: restore marker plus idempotent post-commit steps completed by the next start",
    ),
    RecoveryCell(
        "rollback_between_restore_and_rollback_helper",
        "After a completed restore, before the previous release is started",
        STATUS_DECIDED,
        ("D5",),
        (),
        "D5: completed restore pins the schema; a boot refuses to migrate above the pin until an explicit forward upgrade",
    ),
)

CELL_IDS: Final[tuple[str, ...]] = tuple(cell.id for cell in CELLS)
CELL_BY_ID: Final[dict[str, RecoveryCell]] = {cell.id: cell for cell in CELLS}

#: Cells with no recorded decision yet. The model REFUSES to explore while this
#: set is non-empty; all five decisions are now recorded, so it is empty.
UNDECIDED_CELLS: Final[frozenset[str]] = frozenset()


class UnresolvedRecoveryCellError(RuntimeError):
    """The model cannot answer what recovery does at an undecided cell."""


def unresolved_cells() -> frozenset[str]:
    """Every cell the model would have to invent an answer for."""
    explicit = set(UNDECIDED_CELLS)
    unresolved = {cell.id for cell in CELLS if not cell.decisions and not cell.assumptions}
    return frozenset(explicit | unresolved)


def assert_no_undecided_cells() -> None:
    """Fail loudly while any interruption cell has no recorded resolution."""
    remaining = unresolved_cells()
    if remaining:
        names = ", ".join(sorted(remaining))
        raise UnresolvedRecoveryCellError(f"refusing to model undecided recovery cell(s): {names}. Record the decision or the assumption before exploring; never invent a transition.")


class Assumption(NamedTuple):
    """One already-safe cell's supporting assumption and the test that checks it."""

    id: str
    statement: str
    test: str


ASSUMPTIONS: Final[tuple[Assumption, ...]] = (
    Assumption(
        "A1",
        "Before the pre-upgrade dump the upgrade has mutated nothing: bundle verification and preflight are read-only.",
        "test_recovery_boot_wiring.py::test_a1_before_dump_the_upgrade_has_mutated_nothing",
    ),
    Assumption(
        "A2",
        "An interrupted dump is incomplete and fails the integrity predicate, so it is never accepted or kept.",
        "test_install_upgrade_recovery_model.py::test_assumption_a2_an_incomplete_snapshot_is_never_intact",
    ),
    Assumption(
        "A3",
        "A verified dump precedes the stop, so a crash there leaves the old release current and the database unchanged.",
        "test_install_upgrade_recovery_model.py::test_assumption_a3_after_verified_dump_before_stop_recovers_old_release",
    ),
    Assumption(
        "A4",
        "The stop precedes the swap, so a crash there leaves the old release current and the next start boots it.",
        "test_recovery_boot_wiring.py::test_a4_stop_precedes_the_swap_and_leaves_old_release_current",
    ),
    Assumption(
        "A5",
        "The swap is a temp symlink renamed over current, so it leaves the old or the new release, never a missing current.",
        "test_recovery_boot_wiring.py::test_a5_atomic_swap_is_a_rename_that_leaves_old_or_new",
    ),
    Assumption(
        "A6",
        "The restore replay is one psql transaction, so an interruption before the commit leaves the database unchanged.",
        "test_recovery_boot_wiring.py::test_a6_restore_replay_is_one_transaction",
    ),
)

ASSUMPTION_IDS: Final[tuple[str, ...]] = tuple(a.id for a in ASSUMPTIONS)

# ---------------------------------------------------------------------------
# Finite-model vocabulary.
# ---------------------------------------------------------------------------
MODE_NATIVE: Final[str] = "native"
MODE_ORCHESTRATOR: Final[str] = "orchestrator"
MODE_FLY_GAP: Final[str] = "fly_gap"
MODES: Final[tuple[str, ...]] = (MODE_NATIVE, MODE_ORCHESTRATOR, MODE_FLY_GAP)

#: The Fly [release] stage is the ONE path that migrates without snapshot
#: capability. Declared and pinned, never silently exempt (property S3).
FLY_GAP_EXCLUSION: Final[frozenset[str]] = frozenset({MODE_FLY_GAP})

RELEASE_OLD: Final[str] = "r1"
RELEASE_NEW: Final[str] = "r2"
SCHEMA_OLD: Final[str] = "s1"
SCHEMA_NEW: Final[str] = "s2"
SCHEMA_TORN: Final[str] = "s_torn"
RELEASE_SCHEMA: Final[dict[str, str]] = {RELEASE_OLD: SCHEMA_OLD, RELEASE_NEW: SCHEMA_NEW}

MARKER_NONE: Final[str] = "none"
MARKER_UNCOMMITTED: Final[str] = "uncommitted"
MARKER_COMMITTED: Final[str] = "committed"
MARKER_FALLBACK: Final[str] = "fallback"
MARKERS: Final[frozenset[str]] = frozenset({MARKER_NONE, MARKER_UNCOMMITTED, MARKER_COMMITTED, MARKER_FALLBACK})

SNAPSHOT_NONE: Final[str] = "none"
PIN_NONE: Final[str] = "none"

GUIDANCE_NONE: Final[str] = "none"
GUIDANCE_START: Final[str] = "start"
GUIDANCE_RESTORE: Final[str] = "restore"
GUIDANCE_ACK: Final[str] = "acknowledge"
GUIDANCE_FORWARD_UPGRADE: Final[str] = "forward_upgrade"
GUIDANCE_ROLLBACK_HELPER: Final[str] = "rollback_helper"
GUIDANCES: Final[frozenset[str]] = frozenset(
    {
        GUIDANCE_NONE,
        GUIDANCE_START,
        GUIDANCE_RESTORE,
        GUIDANCE_ACK,
        GUIDANCE_FORWARD_UPGRADE,
        GUIDANCE_ROLLBACK_HELPER,
    }
)

# Action names. Operator actions are modelled as real edges but excluded from
# the automated move set (the liveness property allows at most one of them).
ACT_BEGIN_UPGRADE: Final[str] = "begin_upgrade"
ACT_DEPLOY_NEW_IMAGE: Final[str] = "deploy_new_image"
ACT_TAKE_SNAPSHOT: Final[str] = "take_snapshot"
ACT_SKIP_SNAPSHOT_FLY_GAP: Final[str] = "skip_snapshot_fly_gap"
ACT_CRASH_MID_DUMP: Final[str] = "crash_mid_dump"
ACTION_DISCARD_INCOMPLETE_SNAPSHOT: Final[str] = "discard_incomplete_snapshot"
ACTION_ABORT_TO_OLD: Final[str] = "abort_to_old_release"
ACT_STOP_STACK: Final[str] = "stop_stack"
ACTION_RESTART_OLD_RELEASE: Final[str] = "restart_old_release"
ACT_ATOMIC_SWAP: Final[str] = "atomic_symlink_swap"
ACTION_LEAVE_CURRENT_OLD_OR_NEW: Final[str] = "leave_current_old_or_new"
ACT_BOOT_NEW: Final[str] = "boot_new"
ACT_BOOT_NEW_CRASH: Final[str] = "boot_new_crash_mid_migration"
ACTION_FALLBACK_TO_PREVIOUS: Final[str] = "fallback_to_previous_release"
ACTION_REFUSE_UNCOMMITTED: Final[str] = "refuse_uncommitted_marker"
ACT_HEALTH_GATE_PASS: Final[str] = "health_gate_pass"
ACT_HEALTH_GATE_FAIL: Final[str] = "health_gate_fail"
ACTION_REFUSE_BOOT_ABOVE_PIN: Final[str] = "refuse_boot_above_pin"
ACT_NEXT_START: Final[str] = "next_start"
ACT_PLAIN_BOOT: Final[str] = "plain_boot"
ACT_ACKNOWLEDGE: Final[str] = "acknowledge_failure"
ACT_OPERATOR_RECOVER: Final[str] = "operator_restore_rollback"
ACT_OPERATOR_FORWARD_UPGRADE: Final[str] = "operator_forward_upgrade"
ACT_ROLLBACK_HELPER: Final[str] = "rollback_helper"
ACT_AUTOMATIC_ROLLBACK: Final[str] = "automatic_rollback"

# Restore-flow actions.
ACT_BEGIN_RESTORE_VERIFIED: Final[str] = "begin_restore_verified"
ACT_BEGIN_RESTORE_DAMAGED: Final[str] = "begin_restore_damaged"
ACT_REPLAY_COMMIT: Final[str] = "replay_commit"
ACTION_RESTART_BEFORE_REPLAY: Final[str] = "restart_before_replay"
ACT_REFUSE_DAMAGED_RESTORE: Final[str] = "refuse_damaged_restore"
ACT_RERUN_POST_STEP: Final[str] = "rerun_post_step"
ACTION_RESUME_POST_COMMIT: Final[str] = "resume_post_commit_steps"

# Snapshot-store actions.
ACT_TAKE_STORE_SNAPSHOT: Final[str] = "take_snapshot_store"
ACT_PRUNE: Final[str] = "prune_snapshots"

#: Decisions' recovery action names keyed by (cell id, mode). Total over every
#: cell and every mode; a missing key raises KeyError rather than defaulting.
RECOVERY_TABLE: Final[dict[tuple[str, str], str]] = {
    ("before_dump", MODE_NATIVE): ACTION_ABORT_TO_OLD,
    ("before_dump", MODE_ORCHESTRATOR): ACTION_ABORT_TO_OLD,
    ("before_dump", MODE_FLY_GAP): ACTION_ABORT_TO_OLD,
    ("mid_dump", MODE_NATIVE): ACTION_DISCARD_INCOMPLETE_SNAPSHOT,
    ("mid_dump", MODE_ORCHESTRATOR): ACTION_DISCARD_INCOMPLETE_SNAPSHOT,
    ("mid_dump", MODE_FLY_GAP): ACTION_DISCARD_INCOMPLETE_SNAPSHOT,
    ("after_verified_dump_before_stop", MODE_NATIVE): ACTION_ABORT_TO_OLD,
    ("after_verified_dump_before_stop", MODE_ORCHESTRATOR): ACTION_ABORT_TO_OLD,
    ("after_verified_dump_before_stop", MODE_FLY_GAP): ACTION_ABORT_TO_OLD,
    ("after_stop_before_swap", MODE_NATIVE): ACTION_RESTART_OLD_RELEASE,
    ("after_stop_before_swap", MODE_ORCHESTRATOR): ACTION_RESTART_OLD_RELEASE,
    ("after_stop_before_swap", MODE_FLY_GAP): ACTION_RESTART_OLD_RELEASE,
    ("mid_swap", MODE_NATIVE): ACTION_LEAVE_CURRENT_OLD_OR_NEW,
    ("mid_swap", MODE_ORCHESTRATOR): ACTION_LEAVE_CURRENT_OLD_OR_NEW,
    ("mid_swap", MODE_FLY_GAP): ACTION_LEAVE_CURRENT_OLD_OR_NEW,
    ("after_swap_before_marker", MODE_NATIVE): ACTION_FALLBACK_TO_PREVIOUS,
    ("after_swap_before_marker", MODE_ORCHESTRATOR): ACTION_REFUSE_UNCOMMITTED,
    ("after_swap_before_marker", MODE_FLY_GAP): ACTION_REFUSE_UNCOMMITTED,
    ("mid_migration", MODE_NATIVE): ACTION_FALLBACK_TO_PREVIOUS,
    ("mid_migration", MODE_ORCHESTRATOR): ACTION_REFUSE_UNCOMMITTED,
    ("mid_migration", MODE_FLY_GAP): ACTION_REFUSE_UNCOMMITTED,
    ("migration_applied_before_app_start", MODE_NATIVE): ACTION_FALLBACK_TO_PREVIOUS,
    ("migration_applied_before_app_start", MODE_ORCHESTRATOR): ACTION_REFUSE_UNCOMMITTED,
    ("migration_applied_before_app_start", MODE_FLY_GAP): ACTION_REFUSE_UNCOMMITTED,
    ("boot_health_gate_failure", MODE_NATIVE): ACTION_FALLBACK_TO_PREVIOUS,
    ("boot_health_gate_failure", MODE_ORCHESTRATOR): ACTION_REFUSE_UNCOMMITTED,
    ("boot_health_gate_failure", MODE_FLY_GAP): ACTION_REFUSE_UNCOMMITTED,
    ("mid_restore_before_replay_commit", MODE_NATIVE): ACTION_RESTART_BEFORE_REPLAY,
    ("mid_restore_before_replay_commit", MODE_ORCHESTRATOR): ACTION_RESTART_BEFORE_REPLAY,
    ("mid_restore_before_replay_commit", MODE_FLY_GAP): ACTION_RESTART_BEFORE_REPLAY,
    ("after_replay_commit_before_post_steps", MODE_NATIVE): ACTION_RESUME_POST_COMMIT,
    ("after_replay_commit_before_post_steps", MODE_ORCHESTRATOR): ACTION_RESUME_POST_COMMIT,
    ("after_replay_commit_before_post_steps", MODE_FLY_GAP): ACTION_RESUME_POST_COMMIT,
    ("rollback_between_restore_and_rollback_helper", MODE_NATIVE): ACTION_REFUSE_BOOT_ABOVE_PIN,
    ("rollback_between_restore_and_rollback_helper", MODE_ORCHESTRATOR): ACTION_REFUSE_BOOT_ABOVE_PIN,
    ("rollback_between_restore_and_rollback_helper", MODE_FLY_GAP): ACTION_REFUSE_BOOT_ABOVE_PIN,
}


def recovery_action(cell_id: str, mode: str) -> str:
    """The declared recovery action for one cell in one mode; missing key raises."""
    return RECOVERY_TABLE[(cell_id, mode)]


OPERATOR_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        ACT_ACKNOWLEDGE,
        ACT_OPERATOR_RECOVER,
        ACT_OPERATOR_FORWARD_UPGRADE,
        ACT_ROLLBACK_HELPER,
    }
)
AUTOMATED_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        ACT_BEGIN_UPGRADE,
        ACT_DEPLOY_NEW_IMAGE,
        ACT_TAKE_SNAPSHOT,
        ACT_SKIP_SNAPSHOT_FLY_GAP,
        ACT_CRASH_MID_DUMP,
        ACTION_DISCARD_INCOMPLETE_SNAPSHOT,
        ACTION_ABORT_TO_OLD,
        ACT_STOP_STACK,
        ACTION_RESTART_OLD_RELEASE,
        ACT_ATOMIC_SWAP,
        ACTION_LEAVE_CURRENT_OLD_OR_NEW,
        ACT_BOOT_NEW,
        ACT_BOOT_NEW_CRASH,
        ACTION_FALLBACK_TO_PREVIOUS,
        ACTION_REFUSE_UNCOMMITTED,
        ACT_HEALTH_GATE_PASS,
        ACT_HEALTH_GATE_FAIL,
        ACTION_REFUSE_BOOT_ABOVE_PIN,
        ACT_NEXT_START,
        ACT_PLAIN_BOOT,
        ACT_AUTOMATIC_ROLLBACK,
        ACT_BEGIN_RESTORE_VERIFIED,
        ACT_BEGIN_RESTORE_DAMAGED,
        ACT_REPLAY_COMMIT,
        ACTION_RESTART_BEFORE_REPLAY,
        ACT_REFUSE_DAMAGED_RESTORE,
        ACT_RERUN_POST_STEP,
        ACTION_RESUME_POST_COMMIT,
        ACT_TAKE_STORE_SNAPSHOT,
        ACT_PRUNE,
    }
)

#: Chosen-stop actions: every one of these must land on a state carrying a
#: printed next command (property L3).
STOP_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        ACTION_REFUSE_UNCOMMITTED,
        ACTION_REFUSE_BOOT_ABOVE_PIN,
        ACTION_FALLBACK_TO_PREVIOUS,
        ACT_HEALTH_GATE_FAIL,
        ACT_REFUSE_DAMAGED_RESTORE,
    }
)


def _stop_guidance(variant: Variant, command: str) -> str:
    """The printed next command for a stop, or none in the broken variant."""
    return GUIDANCE_NONE if variant.stop_without_command else command


# ---------------------------------------------------------------------------
# Variants: the shipped semantics plus each wrong variant it must reject.
# ---------------------------------------------------------------------------
class Variant(NamedTuple):
    """One semantics being checked (shipped, or a deliberate wrong variant)."""

    name: str
    migrate_without_snapshot: bool = False
    non_atomic_migration: bool = False
    boot_ignores_pin: bool = False
    boot_trusts_current: bool = False
    fallback_not_recorded: bool = False
    stop_without_command: bool = False
    refusal_dead_end: bool = False
    boot_clears_pin: bool = False
    orchestrator_competes: bool = False
    restore_accepts_corrupt: bool = False
    restore_without_pin: bool = False
    restore_not_resumable: bool = False
    retention_forgets_current_schema: bool = False


VARIANT_SHIPPED: Final[str] = "shipped"
VARIANT_MIGRATE_WITHOUT_SNAPSHOT: Final[str] = "migrate_without_snapshot"
VARIANT_NON_ATOMIC_MIGRATION: Final[str] = "non_atomic_migration"
VARIANT_BOOT_IGNORES_PIN: Final[str] = "boot_ignores_pin"
VARIANT_BOOT_TRUSTS_CURRENT: Final[str] = "boot_trusts_current"
VARIANT_FALLBACK_NOT_RECORDED: Final[str] = "fallback_not_recorded"
VARIANT_STOP_WITHOUT_COMMAND: Final[str] = "stop_without_command"
VARIANT_REFUSAL_DEAD_END: Final[str] = "refusal_dead_end"
VARIANT_BOOT_CLEARS_PIN: Final[str] = "boot_clears_pin"
VARIANT_ORCHESTRATOR_COMPETES: Final[str] = "orchestrator_competes"
VARIANT_RESTORE_ACCEPTS_CORRUPT: Final[str] = "restore_accepts_corrupt"
VARIANT_RESTORE_WITHOUT_PIN: Final[str] = "restore_without_pin"
VARIANT_RESTORE_NOT_RESUMABLE: Final[str] = "restore_not_resumable"
VARIANT_RETENTION_FORGETS_CURRENT: Final[str] = "retention_forgets_current_schema"

VARIANTS: Final[dict[str, Variant]] = {
    VARIANT_SHIPPED: Variant(VARIANT_SHIPPED),
    VARIANT_MIGRATE_WITHOUT_SNAPSHOT: Variant(VARIANT_MIGRATE_WITHOUT_SNAPSHOT, migrate_without_snapshot=True),
    VARIANT_NON_ATOMIC_MIGRATION: Variant(VARIANT_NON_ATOMIC_MIGRATION, non_atomic_migration=True),
    VARIANT_BOOT_IGNORES_PIN: Variant(VARIANT_BOOT_IGNORES_PIN, boot_ignores_pin=True),
    VARIANT_BOOT_TRUSTS_CURRENT: Variant(VARIANT_BOOT_TRUSTS_CURRENT, boot_trusts_current=True),
    VARIANT_FALLBACK_NOT_RECORDED: Variant(VARIANT_FALLBACK_NOT_RECORDED, fallback_not_recorded=True),
    VARIANT_STOP_WITHOUT_COMMAND: Variant(VARIANT_STOP_WITHOUT_COMMAND, stop_without_command=True),
    VARIANT_REFUSAL_DEAD_END: Variant(VARIANT_REFUSAL_DEAD_END, refusal_dead_end=True),
    VARIANT_BOOT_CLEARS_PIN: Variant(VARIANT_BOOT_CLEARS_PIN, boot_clears_pin=True),
    VARIANT_ORCHESTRATOR_COMPETES: Variant(VARIANT_ORCHESTRATOR_COMPETES, orchestrator_competes=True),
    VARIANT_RESTORE_ACCEPTS_CORRUPT: Variant(VARIANT_RESTORE_ACCEPTS_CORRUPT, restore_accepts_corrupt=True),
    VARIANT_RESTORE_WITHOUT_PIN: Variant(VARIANT_RESTORE_WITHOUT_PIN, restore_without_pin=True),
    VARIANT_RESTORE_NOT_RESUMABLE: Variant(VARIANT_RESTORE_NOT_RESUMABLE, restore_not_resumable=True),
    VARIANT_RETENTION_FORGETS_CURRENT: Variant(VARIANT_RETENTION_FORGETS_CURRENT, retention_forgets_current_schema=True),
}


# ---------------------------------------------------------------------------
# Generic exhaustive exploration.
# ---------------------------------------------------------------------------
def _explore[StateT](
    initial: Iterable[StateT],
    successors: Callable[[StateT], Iterable[tuple[str, StateT]]],
) -> tuple[tuple[StateT, ...], tuple[tuple[StateT, str, StateT], ...]]:
    """BFS to exhaustion over a finite state graph, recording every edge once."""
    seen: list[StateT] = []
    known: set[StateT] = set()
    queue: deque[StateT] = deque()
    edges: list[tuple[StateT, str, StateT]] = []
    for state in initial:
        if state not in known:
            known.add(state)
            seen.append(state)
            queue.append(state)
    while queue:
        current = queue.popleft()
        for action, nxt in successors(current):
            edges.append((current, action, nxt))
            if nxt not in known:
                known.add(nxt)
                seen.append(nxt)
                queue.append(nxt)
    return tuple(seen), tuple(edges)


# ---------------------------------------------------------------------------
# Graph 1: install / upgrade interruption cells and marker decisions.
# ---------------------------------------------------------------------------
PHASE_RUNNING_OLD: Final[str] = "running_old"
PHASE_RUNNING_NEW: Final[str] = "running_new"
PHASE_FALLBACK_RUNNING: Final[str] = "fallback_running"
PHASE_REFUSED: Final[str] = "refused"
PHASE_PIN_REFUSED: Final[str] = "pin_refused"

PHASE_BEFORE_DUMP: Final[str] = "before_dump"
PHASE_MID_DUMP: Final[str] = "mid_dump"
PHASE_AFTER_DUMP: Final[str] = "after_verified_dump_before_stop"
PHASE_AFTER_STOP: Final[str] = "after_stop_before_swap"
PHASE_MID_SWAP: Final[str] = "mid_swap"
PHASE_AFTER_SWAP: Final[str] = "after_swap_before_marker"
PHASE_MID_MIGRATION: Final[str] = "mid_migration"
PHASE_MIGRATION_APPLIED: Final[str] = "migration_applied_before_app_start"
PHASE_BOOT_FAILED: Final[str] = "boot_health_gate_failure"


class UpState(NamedTuple):
    """One configuration of the upgrade/recovery state machine."""

    mode: str
    phase: str
    current: str
    schema: str
    marker: str
    snapshot: str
    pin: str
    guidance: str


class UpgradeBuild(NamedTuple):
    """The explored upgrade graph for one variant."""

    variant: str
    states: tuple[UpState, ...]
    edges: tuple[tuple[UpState, str, UpState], ...]


def _up_successors(state: UpState, variant: Variant) -> list[tuple[str, UpState]]:
    """Every successor edge of one upgrade configuration under one variant."""
    out: list[tuple[str, UpState]] = []
    phase = state.phase
    mode = state.mode

    def add(action: str, **changes: Any) -> None:
        out.append((action, state._replace(**changes)))

    if phase == PHASE_RUNNING_OLD and state.marker == MARKER_NONE:
        add(ACT_BEGIN_UPGRADE, phase=PHASE_BEFORE_DUMP)
        if mode != MODE_NATIVE:
            # A container deploy of a new image while the database is behind:
            # the compose/Fly boot path takes its own pre-migration snapshot
            # (or, for the Fly gap, has none).
            add(
                ACT_DEPLOY_NEW_IMAGE,
                phase=PHASE_AFTER_SWAP,
                current=RELEASE_NEW,
                marker=MARKER_UNCOMMITTED,
            )

    elif phase == PHASE_BEFORE_DUMP:
        add(ACTION_ABORT_TO_OLD, phase=PHASE_RUNNING_OLD)
        if mode in FLY_GAP_EXCLUSION:
            add(ACT_SKIP_SNAPSHOT_FLY_GAP, phase=PHASE_AFTER_DUMP)
        else:
            add(ACT_TAKE_SNAPSHOT, phase=PHASE_AFTER_DUMP, snapshot=state.schema)
        add(ACT_CRASH_MID_DUMP, phase=PHASE_MID_DUMP)

    elif phase == PHASE_MID_DUMP:
        # The incomplete dump is discarded; a previously verified snapshot (if
        # one is still retained) is untouched.
        add(ACTION_DISCARD_INCOMPLETE_SNAPSHOT, phase=PHASE_RUNNING_OLD, marker=MARKER_NONE)

    elif phase == PHASE_AFTER_DUMP:
        add(ACT_STOP_STACK, phase=PHASE_AFTER_STOP)
        add(ACTION_ABORT_TO_OLD, phase=PHASE_RUNNING_OLD, marker=MARKER_NONE)

    elif phase == PHASE_AFTER_STOP:
        add(ACTION_RESTART_OLD_RELEASE, phase=PHASE_RUNNING_OLD, marker=MARKER_NONE)
        # The atomic swap leaves either link intact: old still points here, or
        # the new link was already renamed into place.
        add(ACT_ATOMIC_SWAP, phase=PHASE_MID_SWAP, current=RELEASE_OLD)
        add(ACT_ATOMIC_SWAP, phase=PHASE_MID_SWAP, current=RELEASE_NEW)

    elif phase == PHASE_MID_SWAP:
        if state.current == RELEASE_OLD:
            add(ACTION_LEAVE_CURRENT_OLD_OR_NEW, phase=PHASE_RUNNING_OLD, marker=MARKER_NONE)
        else:
            add(
                ACTION_LEAVE_CURRENT_OLD_OR_NEW,
                phase=PHASE_AFTER_SWAP,
                marker=MARKER_UNCOMMITTED,
            )

    elif phase == PHASE_AFTER_SWAP:
        _after_swap_successors(state, variant, out)
        if variant.boot_trusts_current:
            # Wrong variant: the next boot treats current as authoritative even
            # though the marker never committed.
            add(ACT_NEXT_START, phase=PHASE_RUNNING_NEW)

    elif phase == PHASE_MID_MIGRATION:
        _uncommitted_recovery(state, variant, out)

    elif phase == PHASE_MIGRATION_APPLIED:
        add(ACT_HEALTH_GATE_PASS, phase=PHASE_RUNNING_NEW, marker=MARKER_COMMITTED, guidance=GUIDANCE_NONE)
        add(
            ACT_HEALTH_GATE_FAIL,
            phase=PHASE_BOOT_FAILED,
            marker=MARKER_UNCOMMITTED,
            guidance=_stop_guidance(variant, GUIDANCE_RESTORE),
        )
        _uncommitted_recovery(state, variant, out)

    elif phase == PHASE_BOOT_FAILED:
        _uncommitted_recovery(state, variant, out)

    elif phase == PHASE_FALLBACK_RUNNING:
        add(ACT_ACKNOWLEDGE, phase=PHASE_RUNNING_OLD, marker=MARKER_NONE, guidance=GUIDANCE_NONE)

    elif phase == PHASE_REFUSED:
        if variant.orchestrator_competes:
            # Wrong variant: the product starts its own rollback under an
            # orchestrator, competing with the platform's rollback.
            add(ACT_AUTOMATIC_ROLLBACK, phase=PHASE_RUNNING_OLD, current=RELEASE_OLD, marker=MARKER_NONE, guidance=GUIDANCE_NONE)
        if not variant.refusal_dead_end:
            add(
                ACT_OPERATOR_RECOVER,
                phase=PHASE_RUNNING_OLD,
                current=RELEASE_OLD,
                schema=SCHEMA_OLD if state.snapshot == SCHEMA_OLD else state.schema,
                marker=MARKER_NONE,
                guidance=GUIDANCE_NONE,
            )

    elif phase == PHASE_PIN_REFUSED:
        add(
            ACT_OPERATOR_FORWARD_UPGRADE,
            phase=PHASE_RUNNING_NEW,
            current=RELEASE_NEW,
            schema=SCHEMA_NEW,
            marker=MARKER_NONE,
            pin=PIN_NONE,
            guidance=GUIDANCE_NONE,
        )
        if variant.boot_clears_pin:
            # Wrong variant: a plain boot clears a pin instead of refusing.
            add(ACT_PLAIN_BOOT, phase=PHASE_RUNNING_OLD, pin=PIN_NONE)

    return out


def _after_swap_successors(state: UpState, variant: Variant, out: list[tuple[str, UpState]]) -> None:
    """Next-start recovery and the swap boot's own progress from after_swap."""
    mode = state.mode

    # Next-start recovery at the uncommitted-swap cell (cell 6): D2 native
    # fallback once, D1 orchestrator refusal. Both are chosen stops.
    if mode == MODE_NATIVE:
        fallback_marker = MARKER_FALLBACK
        if variant.fallback_not_recorded:
            fallback_marker = MARKER_UNCOMMITTED
        out.append(
            (
                ACTION_FALLBACK_TO_PREVIOUS,
                state._replace(
                    phase=PHASE_FALLBACK_RUNNING,
                    current=RELEASE_OLD,
                    marker=fallback_marker,
                    guidance=_stop_guidance(variant, GUIDANCE_ACK),
                ),
            )
        )
    else:
        out.append(
            (
                ACTION_REFUSE_UNCOMMITTED,
                state._replace(
                    phase=PHASE_REFUSED,
                    guidance=_stop_guidance(variant, GUIDANCE_RESTORE),
                ),
            )
        )

    # The same boot that performed the swap may still boot the new release.
    if state.schema == SCHEMA_OLD and state.pin == SCHEMA_OLD and not variant.boot_ignores_pin:
        out.append(
            (
                ACTION_REFUSE_BOOT_ABOVE_PIN,
                state._replace(
                    phase=PHASE_PIN_REFUSED,
                    guidance=_stop_guidance(variant, GUIDANCE_FORWARD_UPGRADE),
                ),
            )
        )
        return

    migration_pending = state.schema == SCHEMA_OLD
    snapshot_after = state.snapshot
    if migration_pending and snapshot_after == SNAPSHOT_NONE and mode not in FLY_GAP_EXCLUSION and not variant.migrate_without_snapshot:
        snapshot_after = SCHEMA_OLD

    if migration_pending:
        out.append(
            (
                ACT_BOOT_NEW,
                state._replace(
                    phase=PHASE_MIGRATION_APPLIED,
                    schema=SCHEMA_NEW,
                    snapshot=snapshot_after,
                    guidance=GUIDANCE_NONE,
                ),
            )
        )
        if variant.non_atomic_migration:
            out.append(
                (
                    ACT_BOOT_NEW_CRASH,
                    state._replace(
                        phase=PHASE_MID_MIGRATION,
                        schema=SCHEMA_TORN,
                        snapshot=snapshot_after,
                        guidance=GUIDANCE_NONE,
                    ),
                )
            )
        else:
            for resulting_schema in (SCHEMA_OLD, SCHEMA_NEW):
                out.append(
                    (
                        ACT_BOOT_NEW_CRASH,
                        state._replace(
                            phase=PHASE_MID_MIGRATION,
                            schema=resulting_schema,
                            snapshot=snapshot_after,
                            guidance=GUIDANCE_NONE,
                        ),
                    )
                )
    else:
        out.append(
            (
                ACT_BOOT_NEW,
                state._replace(
                    phase=PHASE_MIGRATION_APPLIED,
                    schema=SCHEMA_NEW,
                    guidance=GUIDANCE_NONE,
                ),
            )
        )


def _uncommitted_recovery(state: UpState, variant: Variant, out: list[tuple[str, UpState]]) -> None:
    """D1 refusal (container) or D2 fallback-once (native) on an uncommitted marker."""
    if state.mode == MODE_NATIVE:
        fallback_marker = MARKER_FALLBACK
        if variant.fallback_not_recorded:
            fallback_marker = MARKER_UNCOMMITTED
        out.append(
            (
                ACTION_FALLBACK_TO_PREVIOUS,
                state._replace(
                    phase=PHASE_FALLBACK_RUNNING,
                    current=RELEASE_OLD,
                    marker=fallback_marker,
                    guidance=_stop_guidance(variant, GUIDANCE_ACK),
                ),
            )
        )
        return
    out.append(
        (
            ACTION_REFUSE_UNCOMMITTED,
            state._replace(
                phase=PHASE_REFUSED,
                guidance=_stop_guidance(variant, GUIDANCE_RESTORE),
            ),
        )
    )


_UPGRADE_BUILDS: dict[str, UpgradeBuild] = {}


def explore_upgrade(variant_name: str = VARIANT_SHIPPED) -> UpgradeBuild:
    """Exhaustively explore the upgrade/recovery state graph for one variant."""
    assert_no_undecided_cells()
    cached = _UPGRADE_BUILDS.get(variant_name)
    if cached is not None:
        return cached
    variant = VARIANTS[variant_name]
    initial = [UpState(mode, PHASE_RUNNING_OLD, RELEASE_OLD, SCHEMA_OLD, MARKER_NONE, SNAPSHOT_NONE, pin, GUIDANCE_NONE) for mode in MODES for pin in (PIN_NONE, SCHEMA_OLD)]
    states, edges = _explore(initial, lambda s: _up_successors(s, variant))
    build = UpgradeBuild(variant_name, states, edges)
    _UPGRADE_BUILDS[variant_name] = build
    return build


# ---------------------------------------------------------------------------
# Graph 2: restore protocol (replay commit, post-commit steps, schema pin).
# ---------------------------------------------------------------------------
PHASE_RESTORE_IDLE: Final[str] = "restore_idle"
PHASE_RESTORE_BEFORE_COMMIT: Final[str] = "mid_restore_before_replay_commit"
PHASE_RESTORE_AFTER_COMMIT: Final[str] = "after_replay_commit_before_post_steps"
PHASE_RESTORE_DONE: Final[str] = "rollback_between_restore_and_rollback_helper"
PHASE_RESTORE_HEALTHY: Final[str] = "restore_healthy"
PHASE_RESTORE_PIN_REFUSED: Final[str] = "pin_refused"

#: The ordered post-commit steps (D4) are imported from production above.

RESTORE_CELL_PHASES: Final[frozenset[str]] = frozenset({PHASE_RESTORE_BEFORE_COMMIT, PHASE_RESTORE_AFTER_COMMIT, PHASE_RESTORE_DONE})


class RestoreState(NamedTuple):
    """One configuration of the restore/resume/pin state machine."""

    mode: str
    phase: str
    schema: str
    current: str
    pin: str
    restore_step: int
    intact: bool
    guidance: str


class RestoreBuild(NamedTuple):
    """The explored restore graph for one variant."""

    variant: str
    states: tuple[RestoreState, ...]
    edges: tuple[tuple[RestoreState, str, RestoreState], ...]


def _restore_successors(state: RestoreState, variant: Variant) -> list[tuple[str, RestoreState]]:
    """Every successor edge of one restore configuration under one variant."""
    out: list[tuple[str, RestoreState]] = []
    phase = state.phase

    if phase == PHASE_RESTORE_IDLE:
        out.append(
            (
                ACT_BEGIN_RESTORE_VERIFIED,
                state._replace(phase=PHASE_RESTORE_BEFORE_COMMIT, restore_step=0, intact=True, guidance=GUIDANCE_NONE),
            )
        )
        out.append(
            (
                ACT_BEGIN_RESTORE_DAMAGED,
                state._replace(phase=PHASE_RESTORE_BEFORE_COMMIT, restore_step=0, intact=False, guidance=GUIDANCE_NONE),
            )
        )

    elif phase == PHASE_RESTORE_BEFORE_COMMIT:
        if state.intact or variant.restore_accepts_corrupt:
            pin = PIN_NONE if variant.restore_without_pin else SCHEMA_OLD
            out.append(
                (
                    ACT_REPLAY_COMMIT,
                    state._replace(
                        phase=PHASE_RESTORE_AFTER_COMMIT,
                        schema=SCHEMA_OLD,
                        pin=pin,
                        restore_step=0,
                        guidance=GUIDANCE_NONE,
                    ),
                )
            )
        out.append(
            (
                ACTION_RESTART_BEFORE_REPLAY,
                state._replace(phase=PHASE_RESTORE_IDLE, restore_step=0, intact=True, guidance=GUIDANCE_NONE),
            )
        )
        if not state.intact:
            out.append(
                (
                    ACT_REFUSE_DAMAGED_RESTORE,
                    state._replace(
                        phase=PHASE_RESTORE_IDLE,
                        restore_step=0,
                        intact=True,
                        guidance=_stop_guidance(variant, GUIDANCE_RESTORE),
                    ),
                )
            )

    elif phase == PHASE_RESTORE_AFTER_COMMIT:
        if state.restore_step > 0:
            # Every post-commit step is idempotent: re-running a completed step
            # leaves the marker and state unchanged.
            out.append((ACT_RERUN_POST_STEP, state))
        if not variant.restore_not_resumable:
            # The next start completes the remaining post-commit steps. One
            # interruption between any two steps lands in the next step state,
            # so the same resume move covers every crash-between-step cell.
            if state.restore_step < len(POST_COMMIT_STEPS) - 1:
                out.append(
                    (
                        ACTION_RESUME_POST_COMMIT,
                        state._replace(restore_step=state.restore_step + 1),
                    )
                )
            else:
                out.append(
                    (
                        ACTION_RESUME_POST_COMMIT,
                        state._replace(
                            phase=PHASE_RESTORE_DONE,
                            restore_step=len(POST_COMMIT_STEPS),
                            guidance=GUIDANCE_NONE,
                        ),
                    )
                )

    elif phase == PHASE_RESTORE_DONE:
        out.append(
            (
                ACTION_REFUSE_BOOT_ABOVE_PIN,
                state._replace(
                    phase=PHASE_RESTORE_PIN_REFUSED,
                    guidance=_stop_guidance(variant, GUIDANCE_FORWARD_UPGRADE),
                ),
            )
        )
        out.append(
            (
                ACT_ROLLBACK_HELPER,
                state._replace(phase=PHASE_RESTORE_HEALTHY, current=RELEASE_OLD, guidance=GUIDANCE_NONE),
            )
        )
        out.append(
            (
                ACT_OPERATOR_FORWARD_UPGRADE,
                state._replace(
                    phase=PHASE_RESTORE_HEALTHY,
                    current=RELEASE_NEW,
                    schema=SCHEMA_NEW,
                    pin=PIN_NONE,
                    restore_step=len(POST_COMMIT_STEPS),
                    guidance=GUIDANCE_NONE,
                ),
            )
        )

    elif phase == PHASE_RESTORE_PIN_REFUSED:
        out.append(
            (
                ACT_ROLLBACK_HELPER,
                state._replace(phase=PHASE_RESTORE_HEALTHY, current=RELEASE_OLD, guidance=GUIDANCE_NONE),
            )
        )
        out.append(
            (
                ACT_OPERATOR_FORWARD_UPGRADE,
                state._replace(
                    phase=PHASE_RESTORE_HEALTHY,
                    current=RELEASE_NEW,
                    schema=SCHEMA_NEW,
                    pin=PIN_NONE,
                    guidance=GUIDANCE_NONE,
                ),
            )
        )
        if variant.boot_clears_pin:
            out.append(
                (
                    ACT_PLAIN_BOOT,
                    state._replace(phase=PHASE_RESTORE_HEALTHY, pin=PIN_NONE),
                )
            )

    elif phase == PHASE_RESTORE_HEALTHY:
        out.append((ACT_PLAIN_BOOT, state))
        if state.pin != PIN_NONE:
            if variant.boot_clears_pin:
                out.append(
                    (
                        ACT_PLAIN_BOOT,
                        state._replace(pin=PIN_NONE),
                    )
                )
            out.append(
                (
                    ACT_OPERATOR_FORWARD_UPGRADE,
                    state._replace(
                        current=RELEASE_NEW,
                        schema=SCHEMA_NEW,
                        pin=PIN_NONE,
                        guidance=GUIDANCE_NONE,
                    ),
                )
            )

    return out


_RESTORE_BUILDS: dict[str, RestoreBuild] = {}


def explore_restore(variant_name: str = VARIANT_SHIPPED) -> RestoreBuild:
    """Exhaustively explore the restore/resume/pin state graph for one variant."""
    assert_no_undecided_cells()
    cached = _RESTORE_BUILDS.get(variant_name)
    if cached is not None:
        return cached
    variant = VARIANTS[variant_name]
    initial = [
        RestoreState(
            mode=mode,
            phase=PHASE_RESTORE_IDLE,
            schema=SCHEMA_NEW,
            current=RELEASE_NEW,
            pin=PIN_NONE,
            restore_step=0,
            intact=True,
            guidance=GUIDANCE_NONE,
        )
        for mode in MODES
    ]
    states, edges = _explore(initial, lambda s: _restore_successors(s, variant))
    build = RestoreBuild(variant_name, states, edges)
    _RESTORE_BUILDS[variant_name] = build
    return build


# ---------------------------------------------------------------------------
# Graph 3: bounded snapshot store and retention.
# ---------------------------------------------------------------------------
class Snap(NamedTuple):
    """One snapshot in the abstract store: the schema it records and integrity."""

    schema: str
    intact: bool


def passes_integrity(snapshot: Snap) -> bool:
    """The ONE integrity predicate this model uses for retention AND restore.

    Production applies it in two code paths (``snapshot_is_intact`` for upgrade
    snapshots and retention; the restore dump/manifest checks for a backup
    directory); the wiring tests pin both paths to checksum + completeness and
    this model uses the single predicate for both decisions.
    """
    return snapshot.intact


class RetentionState(NamedTuple):
    """The database's current schema plus a newest-first snapshot store."""

    db_schema: str
    snapshots: tuple[Snap, ...]


class RetentionBuild(NamedTuple):
    """The explored snapshot/retention graph for one variant."""

    variant: str
    states: tuple[RetentionState, ...]
    edges: tuple[tuple[RetentionState, str, RetentionState], ...]


SNAP_TYPES: Final[tuple[Snap, ...]] = (
    Snap(SCHEMA_OLD, True),
    Snap(SCHEMA_OLD, False),
    Snap(SCHEMA_NEW, True),
    Snap(SCHEMA_NEW, False),
)


def _retention_keep(state: RetentionState, variant: Variant) -> tuple[Snap, ...]:
    """Keep the newest intact ``RETENTION_RETAIN`` plus the newest intact of the db schema."""
    keep: set[int] = set()
    intact_kept = 0
    for index, snap in enumerate(state.snapshots):
        if passes_integrity(snap) and intact_kept < RETENTION_RETAIN:
            keep.add(index)
            intact_kept += 1
    if not variant.retention_forgets_current_schema:
        for index, snap in enumerate(state.snapshots):
            if passes_integrity(snap) and snap.schema == state.db_schema:
                keep.add(index)
                break
    return tuple(snap for index, snap in enumerate(state.snapshots) if index in keep)


def _retention_successors(state: RetentionState, variant: Variant) -> list[tuple[str, RetentionState]]:
    """Take a snapshot entry or prune the store under the retention rule."""
    out: list[tuple[str, RetentionState]] = []
    if len(state.snapshots) < SNAPSHOT_STORE_CAP:
        for snap in SNAP_TYPES:
            out.append((ACT_TAKE_STORE_SNAPSHOT, RetentionState(state.db_schema, (snap, *state.snapshots))))
    pruned = _retention_keep(state, variant)
    out.append((ACT_PRUNE, RetentionState(state.db_schema, pruned)))
    return out


_RETENTION_BUILDS: dict[str, RetentionBuild] = {}


def explore_snapshots(variant_name: str = VARIANT_SHIPPED) -> RetentionBuild:
    """Exhaustively explore the bounded snapshot/retention graph for one variant."""
    assert_no_undecided_cells()
    cached = _RETENTION_BUILDS.get(variant_name)
    if cached is not None:
        return cached
    variant = VARIANTS[variant_name]
    initial = [RetentionState(db_schema, ()) for db_schema in (SCHEMA_OLD, SCHEMA_NEW)]
    states, edges = _explore(initial, lambda s: _retention_successors(s, variant))
    build = RetentionBuild(variant_name, states, edges)
    _RETENTION_BUILDS[variant_name] = build
    return build


# ---------------------------------------------------------------------------
# Property checkers. Each returns the list of reachable violations; empty means
# the property holds over every reachable configuration.
# ---------------------------------------------------------------------------
def _migration_edges(build: UpgradeBuild) -> Iterator[tuple[UpState, str, UpState]]:
    for src, action, dst in build.edges:
        if src.phase != PHASE_AFTER_SWAP:
            continue
        if src.schema != SCHEMA_OLD:
            continue
        if action in (ACT_BOOT_NEW, ACT_BOOT_NEW_CRASH):
            yield src, action, dst


def s2_migration_authority_violations(build: UpgradeBuild) -> list[tuple[UpState, str, UpState]]:
    """S2: no migration above the release head or the pin, and no torn schema.

    ADR 072 makes a release serve against a database AHEAD of it (skipping the
    migration it does not own), so the invariant proven here is the one both
    ADR 072 and D5 actually require: a release never migrates a database above
    its own head or above the schema pin, and a migration crash leaves a
    complete chain state, never a torn one.
    """
    violations: list[tuple[UpState, str, UpState]] = []
    for state in build.states:
        if state.schema == SCHEMA_TORN:
            violations.append((state, "torn_schema_state", state))
    for src, action, dst in _migration_edges(build):
        if src.pin != PIN_NONE and src.pin == SCHEMA_OLD:
            violations.append((src, action, dst))
        if src.schema == SCHEMA_NEW:
            violations.append((src, action, dst))
        if RELEASE_SCHEMA[src.current] != SCHEMA_NEW:
            violations.append((src, action, dst))
    return violations


def s3_migration_snapshot_violations(build: UpgradeBuild) -> list[tuple[UpState, str, UpState]]:
    """S3: a path that can snapshot never migrates without one; Fly is the pinned exclusion."""
    violations: list[tuple[UpState, str, UpState]] = []
    for src, action, dst in _migration_edges(build):
        if src.mode in FLY_GAP_EXCLUSION:
            continue
        if dst.snapshot == SNAPSHOT_NONE:
            violations.append((src, action, dst))
    return violations


def s6_current_authority_violations(build: UpgradeBuild) -> list[tuple[UpState, str, UpState]]:
    """S6: no boot runs `current` as the release unless the marker committed on a healthy boot."""
    violations: list[tuple[UpState, str, UpState]] = []
    for src, action, dst in build.edges:
        if dst.phase != PHASE_RUNNING_NEW:
            continue
        if action in OPERATOR_ACTIONS:
            # An explicit operator forward-upgrade command is not a boot.
            continue
        if action != ACT_HEALTH_GATE_PASS or dst.marker != MARKER_COMMITTED:
            violations.append((src, action, dst))
        if src.phase != PHASE_MIGRATION_APPLIED:
            violations.append((src, action, dst))
    return violations


def fallback_once_violations(build: UpgradeBuild) -> list[tuple[UpState, str, UpState]]:
    """D2: a fallback is recorded, printed, and blocks the next upgrade until acknowledged."""
    violations: list[tuple[UpState, str, UpState]] = []
    for src, action, dst in build.edges:
        if action == ACTION_FALLBACK_TO_PREVIOUS:
            if dst.marker != MARKER_FALLBACK:
                violations.append((src, action, dst))
            if dst.current != RELEASE_OLD:
                violations.append((src, action, dst))
        if action == ACT_BEGIN_UPGRADE and src.marker == MARKER_FALLBACK:
            violations.append((src, action, dst))
    return violations


def orchestrator_competition_violations(build: UpgradeBuild) -> list[tuple[UpState, str, UpState]]:
    """D1: under an orchestrator the refusal never starts its own restore or rollback."""
    violations: list[tuple[UpState, str, UpState]] = []
    for src, action, dst in build.edges:
        if src.phase == PHASE_REFUSED and action not in OPERATOR_ACTIONS:
            violations.append((src, action, dst))
    return violations


def pin_cleared_automatically(
    build: UpgradeBuild | RestoreBuild,
) -> list[tuple[object, str, object]]:
    """D5: no automated boot/edge clears a schema pin; only an explicit operator command does."""
    violations: list[tuple[object, str, object]] = []
    for src, action, dst in build.edges:
        if isinstance(src, UpState):
            src_pin, dst_pin = src.pin, dst.pin
        else:
            src_pin, dst_pin = src.pin, dst.pin
        if src_pin != PIN_NONE and dst_pin == PIN_NONE and action not in OPERATOR_ACTIONS:
            violations.append((src, action, dst))
    return violations


def stop_command_violations(
    build: UpgradeBuild | RestoreBuild,
) -> list[tuple[object, str, object]]:
    """L3: every chosen stop lands on a state naming the next command."""
    violations: list[tuple[object, str, object]] = []
    for src, action, dst in build.edges:
        if action in STOP_ACTIONS and dst.guidance == GUIDANCE_NONE:
            violations.append((src, action, dst))
    return violations


def s1_restore_integrity_violations(build: RestoreBuild) -> list[tuple[RestoreState, str, RestoreState]]:
    """S1: a snapshot is restored only if it passes the same integrity predicate retention uses."""
    violations: list[tuple[RestoreState, str, RestoreState]] = []
    for src, action, dst in build.edges:
        if action == ACT_REPLAY_COMMIT and not passes_integrity(Snap(SCHEMA_OLD, src.intact)):
            violations.append((src, action, dst))
    return violations


def s5_restore_pin_violations(build: RestoreBuild) -> list[tuple[RestoreState, str, RestoreState]]:
    """S5: a completed restore (and any post-commit state after it) carries the schema pin."""
    violations: list[tuple[RestoreState, str, RestoreState]] = []
    for src, action, dst in build.edges:
        if dst.phase in (PHASE_RESTORE_AFTER_COMMIT, PHASE_RESTORE_DONE) and dst.pin != SCHEMA_OLD:
            violations.append((src, action, dst))
    for state in build.states:
        if state.phase in (PHASE_RESTORE_AFTER_COMMIT, PHASE_RESTORE_DONE) and state.pin != SCHEMA_OLD:
            violations.append((state, "completed_restore_unpinned", state))
    return violations


def s4_retention_violations(build: RetentionBuild) -> list[tuple[RetentionState, str, RetentionState]]:
    """S4: retention never deletes the last intact snapshot of the database's current schema."""
    violations: list[tuple[RetentionState, str, RetentionState]] = []
    for src, action, dst in build.edges:
        if action != ACT_PRUNE:
            continue
        had_current = any(passes_integrity(snap) and snap.schema == src.db_schema for snap in src.snapshots)
        keeps_current = any(passes_integrity(snap) and snap.schema == src.db_schema for snap in dst.snapshots)
        if had_current and not keeps_current:
            violations.append((src, action, dst))
    return violations


# -- Liveness: operator actions excluded from automated progress, at most one allowed. --
_UPGRADE_GOALS: Final[frozenset[str]] = frozenset({PHASE_RUNNING_OLD, PHASE_RUNNING_NEW, PHASE_FALLBACK_RUNNING})


def _upgrade_goal(state: UpState) -> bool:
    return state.phase in _UPGRADE_GOALS


def _restore_goal(state: RestoreState) -> bool:
    if state.phase in (PHASE_RESTORE_HEALTHY, PHASE_RESTORE_DONE):
        return True
    return state.phase == PHASE_RESTORE_IDLE and RELEASE_SCHEMA[state.current] == state.schema


def _shortest_operator_cost[StateT](
    start: StateT,
    edges: tuple[tuple[StateT, str, StateT], ...],
    goal: Callable[[StateT], bool],
    max_operator_actions: int,
) -> int | None:
    """Minimum number of operator edges on a path to a goal, or None if unreachable/beyond the cap."""
    adjacency: dict[StateT, list[tuple[str, StateT]]] = {}
    for src, action, dst in edges:
        adjacency.setdefault(src, []).append((action, dst))
    best: dict[tuple[StateT, int], int] = {}
    queue: deque[tuple[StateT, int, int]] = deque([(start, 0, 0)])
    best[(start, 0)] = 0
    while queue:
        node, used, steps = queue.popleft()
        if goal(node):
            return used
        for action, nxt in adjacency.get(node, ()):
            next_used = used + (1 if action in OPERATOR_ACTIONS else 0)
            if next_used > max_operator_actions:
                continue
            key = (nxt, next_used)
            if key in best and best[key] <= steps + 1:
                continue
            best[key] = steps + 1
            queue.append((nxt, next_used, steps + 1))
    return None


def recovery_traps_upgrade(build: UpgradeBuild) -> list[UpState]:
    """L1 (upgrade cells): every cell state reaches a running release with <= 1 operator action."""
    traps: list[UpState] = []
    for state in build.states:
        if state.phase not in CELL_PHASE_SET_UPGRADE:
            continue
        cost = _shortest_operator_cost(state, build.edges, _upgrade_goal, 1)
        if cost is None:
            traps.append(state)
    return traps


def recovery_traps_restore(build: RestoreBuild) -> list[RestoreState]:
    """L1 (restore cells): every cell state reaches a running release with <= 1 operator action."""
    traps: list[RestoreState] = []
    for state in build.states:
        if state.phase not in RESTORE_CELL_PHASES:
            continue
        cost = _shortest_operator_cost(state, build.edges, _restore_goal, 1)
        if cost is None:
            traps.append(state)
    return traps


CELL_PHASE_SET_UPGRADE: Final[frozenset[str]] = frozenset(
    {
        PHASE_BEFORE_DUMP,
        PHASE_MID_DUMP,
        PHASE_AFTER_DUMP,
        PHASE_AFTER_STOP,
        PHASE_MID_SWAP,
        PHASE_AFTER_SWAP,
        PHASE_MID_MIGRATION,
        PHASE_MIGRATION_APPLIED,
        PHASE_BOOT_FAILED,
    }
)


def dead_end_cell_states_upgrade(build: UpgradeBuild) -> list[UpState]:
    """L2 (upgrade): no interruption point is a dead end."""
    outgoing: dict[UpState, int] = {}
    for src, _action, _dst in build.edges:
        outgoing[src] = outgoing.get(src, 0) + 1
    return [state for state in build.states if state.phase in CELL_PHASE_SET_UPGRADE and outgoing.get(state, 0) == 0]


def dead_end_cell_states_restore(build: RestoreBuild) -> list[RestoreState]:
    """L2 (restore): no interruption point is a dead end."""
    outgoing: dict[RestoreState, int] = {}
    for src, _action, _dst in build.edges:
        outgoing[src] = outgoing.get(src, 0) + 1
    return [state for state in build.states if state.phase in RESTORE_CELL_PHASES and outgoing.get(state, 0) == 0]


def _settled_upgrade(state: UpState) -> bool:
    """Vacuous liveness goal: running OR a loud stop (a state carrying a printed command)."""
    return _upgrade_goal(state) or state.guidance != GUIDANCE_NONE


def vacuous_liveness_traps_upgrade(build: UpgradeBuild) -> list[UpState]:
    """The VACUOUS liveness property: reach running or a loud stop using any edge."""
    traps: list[UpState] = []
    for state in build.states:
        if state.phase not in CELL_PHASE_SET_UPGRADE:
            continue
        cost = _shortest_operator_cost(state, build.edges, _settled_upgrade, 1_000)
        if cost is None:
            traps.append(state)
    return traps


def _settled_restore(state: RestoreState) -> bool:
    return _restore_goal(state) or state.guidance != GUIDANCE_NONE


def vacuous_liveness_traps_restore(build: RestoreBuild) -> list[RestoreState]:
    traps: list[RestoreState] = []
    for state in build.states:
        if state.phase not in RESTORE_CELL_PHASES:
            continue
        cost = _shortest_operator_cost(state, build.edges, _settled_restore, 1_000)
        if cost is None:
            traps.append(state)
    return traps


def cells_reached(build: UpgradeBuild | RestoreBuild) -> frozenset[str]:
    """Every cell id whose phase has at least one reachable configuration in *build*."""
    phases = {state.phase for state in build.states}
    return frozenset(cell_id for cell_id in CELL_IDS if cell_id in phases)


__all__ = [
    "ACTION_ABORT_TO_OLD",
    "ACTION_DISCARD_INCOMPLETE_SNAPSHOT",
    "ACTION_FALLBACK_TO_PREVIOUS",
    "ACTION_LEAVE_CURRENT_OLD_OR_NEW",
    "ACTION_REFUSE_BOOT_ABOVE_PIN",
    "ACTION_REFUSE_UNCOMMITTED",
    "ACTION_RESTART_BEFORE_REPLAY",
    "ACTION_RESTART_OLD_RELEASE",
    "ACTION_RESUME_POST_COMMIT",
    "ALIGNMENT_EXIT_DATABASE_AHEAD",
    "ALIGNMENT_STATE_AHEAD",
    "ALIGNMENT_STATE_OK",
    "ASSUMPTIONS",
    "ASSUMPTION_IDS",
    "AUTOMATED_ACTIONS",
    "CELLS",
    "CELL_BY_ID",
    "CELL_IDS",
    "DECISIONS",
    "DECISION_IDS",
    "FLY_GAP_EXCLUSION",
    "GUIDANCES",
    "MARKERS",
    "MARKER_FILENAME",
    "MARKER_KEYS",
    "MARKER_SCHEMA_VERSION",
    "MODES",
    "OPERATOR_ACTIONS",
    "POST_COMMIT_STEPS",
    "RECOVERY_TABLE",
    "RESTORE_COMMIT_SENTINEL_TABLE",
    "RESTORE_MARKER_FILENAME",
    "RESTORE_MARKER_PHASES",
    "RESTORE_MARKER_SCHEMA_VERSION",
    "RETENTION_RETAIN",
    "SNAPSHOT_DIR_PREFIX",
    "SNAPSHOT_IN_PROGRESS",
    "SNAPSHOT_MANIFEST",
    "STOP_ACTIONS",
    "UNDECIDED_CELLS",
    "VARIANTS",
    "UnresolvedRecoveryCellError",
    "assert_no_undecided_cells",
    "cells_reached",
    "dead_end_cell_states_restore",
    "dead_end_cell_states_upgrade",
    "explore_restore",
    "explore_snapshots",
    "explore_upgrade",
    "fallback_once_violations",
    "orchestrator_competition_violations",
    "pin_cleared_automatically",
    "recovery_action",
    "recovery_traps_restore",
    "recovery_traps_upgrade",
    "s1_restore_integrity_violations",
    "s2_migration_authority_violations",
    "s3_migration_snapshot_violations",
    "s4_retention_violations",
    "s5_restore_pin_violations",
    "s6_current_authority_violations",
    "stop_command_violations",
    "unresolved_cells",
    "vacuous_liveness_traps_restore",
    "vacuous_liveness_traps_upgrade",
]
