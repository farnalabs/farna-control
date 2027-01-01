# Install, upgrade and rollback recovery model

> Verification deliverable. This document, the model engine
> `backend/tests/architecture/install_recovery_model.py` and the three tests that
> read it define the recovery state machine. The five decisions this record
> carries are implemented by separate behaviour deliveries; the shipped D5
> schema-pin delivery is mapped in §10. The model proves the recovery state
> machine the decisions define has no undecided cell and no unrecoverable
> interruption point.

## 1. Why a model

Install, upgrade, rollback and restore span three stores with no transaction
over them: the release pointer (`current` or the deployed image), the database
schema revision, and the snapshot/restore files on disk. A crash can land
between any two destructive steps. The repository already shipped one recovery
path that was documented but never executed, so "the runbook says restore" is
not evidence.

This delivery makes the recovery protocol explicit as a finite state machine
over a small abstract model, explores every reachable configuration to
exhaustion, and checks the six safety properties and three liveness properties
of the decision record over all of them. The 12 interruption cells are data in
the model (`CELLS`), as are the five recorded decisions (`DECISIONS`), the six
assumptions (`ASSUMPTIONS`) and the explicit undecided set (`UNDECIDED_CELLS`).

**Tool choice: plain Python.** Every property is a first-order predicate over a
finite reachable state set, or a shortest-path reachability query on that
graph. Liveness here is existential reachability ("there exists a path to a
running release with at most one operator action"), not temporal
`always eventually` under fairness. That is why no temporal checker is used,
matching the sibling model checks
(`run-lifecycle-model.md`, `run-admission-fleet-model.md`).

## 2. The model

Three small deterministic transition graphs, all explored by the same BFS
engine:

| Graph | Entry point | Fields | What it answers |
|---|---|---|---|
| Upgrade / recovery | `explore_upgrade` | mode (native / orchestrator / Fly gap), phase, `current`, schema, marker, snapshot, pin, printed command | cells 1–9: dump, stop, swap, marker authority, migration atomicity, health-gate failure |
| Restore protocol | `explore_restore` | mode, phase, schema, `current`, pin, post-commit step index, snapshot integrity, printed command | cells 10–12: replay commit, resumable post-commit steps, completed-restore pin |
| Snapshot store / retention | `explore_snapshots` | database schema, newest-first bounded snapshot store of `(schema, intact)` | S1's integrity predicate and S4's retention rule |

**Shipped scale.** The shipped upgrade graph explores **119 reachable
configurations / 194 edges**, the restore graph **36 / 69**, and the bounded
snapshot store **682 / 1362**. The whole file (all 14 variants, every property,
the differentials, the vacuity control, the teeth and the report) runs in a few
seconds, behind a hard `60 s` ceiling.

**Imported production vocabulary.** The model imports, never copies:

- `farna.launcher.upgrade`: `UPGRADE_MARKER_FILENAME`, `UPGRADE_MARKER_SCHEMA_VERSION`,
  `SNAPSHOT_PREFIX`, `SNAPSHOT_MANIFEST_NAME`, `SNAPSHOT_IN_PROGRESS_NAME`,
  `RETENTION_COUNT`;
- `farna.launcher.restore`: `RESTORE_MARKER_FILENAME`, `RESTORE_MARKER_SCHEMA_VERSION`,
  `RESTORE_PHASES`, `POST_COMMIT_STEPS`, `RESTORE_COMMIT_SENTINEL_TABLE`,
  `SCHEMA_PIN_FILENAME`, `SCHEMA_PIN_SCHEMA_VERSION`, `SCHEMA_PIN_STATE_PINNED`,
  `SCHEMA_PIN_STATE_CLEARED`;
- `farna.db.alignment`: `STATE_AHEAD`, `STATE_OK`, `STATE_PIN_REFUSED`,
  `EXIT_DATABASE_AHEAD`, `EXIT_SCHEMA_PIN_REFUSED`, `FORWARD_UPGRADE_COMMAND`.

`test_vocabulary_and_constants_are_imported_from_production` in
`backend/tests/unit/launcher/test_recovery_boot_wiring.py` asserts each model
constant equals its production value.

**What the abstraction hides.**

- Two releases (`r1` ships schema `s1`, `r2` ships `s2`) and one pending
  migration. The real chain has hundreds of revisions; two complete schemas plus
  one torn schema (`s_torn`) are all the properties need.
- The snapshot integrity predicate is abstracted to one boolean `intact`. In
  production it is `snapshot_is_intact` for upgrade snapshots and retention, and
  the restore-side manifest/dump-completeness checks for a backup directory. The
  one model predicate `passes_integrity` is used by both the retention and
  restore graphs, and the wiring pins both production paths to checksum +
  completeness.
- The upgrade marker is abstracted to `none`, `uncommitted`, `committed` and
  `fallback`. The shipped `write_upgrade_marker` key set is pinned; the
  intent-before-stop write and commit-after-health write are the marker
  behaviour delivery.
- The restore protocol is a step index over the four shipped post-commit steps
  (checkpoint re-insertion, credential re-encryption, posture re-run,
  data-directory adoption). The replay itself is pinned as one `psql -1`
  transaction.
- The Fly `[release]` stage and the Railway boot entrypoint
  (`backend/entrypoint.sh`, when no snapshot directory is configured) migrate
  with no snapshot capability; the Fly mode is declared as `FLY_GAP_EXCLUSION`
  and pinned by reading the Fly scripts. Both are gated on the out-of-band
  backup acknowledgement, and the Fly boot entrypoint never migrates.

**Operator actions.** `acknowledge_failure`, `operator_restore_rollback`,
`operator_forward_upgrade` and `rollback_helper` are real edges in the graphs,
so safety properties quantify over them, but they are excluded from
`AUTOMATED_ACTIONS` and never count as automated progress.

## 3. The 12 interruption cells

| # | Cell id | Interruption point | Status | Resolution | Conformance mechanism |
|---|---|---|---|---|---|
| 1 | `before_dump` | Before the pre-upgrade dump runs | assumed | A1 | `perform_upgrade`: preflight/dump precedes stop/swap/marker/boot |
| 2 | `mid_dump` | During the pre-upgrade dump | assumed | A2 | `snapshot_is_intact` + pg_dump completion trailer; failed dump swept |
| 3 | `after_verified_dump_before_stop` | After the dump is verified, before the stop | assumed | A3 | `perform_upgrade`: verified dump precedes `stop_running_stack` |
| 4 | `after_stop_before_swap` | After the stop, before the swap | assumed | A4 | `perform_upgrade`: stop precedes `atomic_symlink_swap` |
| 5 | `mid_swap` | During the `current` symlink swap | assumed | A5 | `atomic_symlink_swap`: temp symlink then rename over `current` |
| 6 | `after_swap_before_marker` | After the swap, before the marker is committed | decided | D2 | native runs the previous release, recorded once; container refuses (D1) |
| 7 | `mid_migration` | During the migration chain | decided | D3 | whole-chain atomicity: old schema or new, never torn |
| 8 | `migration_applied_before_app_start` | After the chain committed, before the app | decided | D3 | committed chain is a complete new schema; uncommitted marker still refuses/falls back |
| 9 | `boot_health_gate_failure` | After a new-release boot fails the health gate | decided | D1 | fail closed, legible to the orchestrator, never compete; native falls back once (D2) |
| 10 | `mid_restore_before_replay_commit` | During a restore, before the replay commit | assumed | A6 | `psql -1` single transaction; interrupted replay leaves the database unchanged |
| 11 | `after_replay_commit_before_post_steps` | After the replay commit, before post-commit steps | decided | D4 | restore marker + idempotent steps completed by the next start |
| 12 | `rollback_between_restore_and_rollback_helper` | After a completed restore, before the rollback helper | decided | D5 | completed restore pins the schema; boot refuses to migrate above it |

Twelve cells, 12 resolved: six stayed assumed (already safe, each with an
assumption test) and six became decided by the five recorded decisions (D3
covers cells 7 and 8, the two arms of chain atomicity).

## 4. The five recorded decisions

| Id | Decision | Recorded answer |
|---|---|---|
| **D1** | Fail closed and legible to the orchestrator; never compete; expand and contract required | When `FARNA_CONTROL_ORCHESTRATOR` is truthy, an uncommitted upgrade marker makes start and the unit pre-start refuse rather than start silently: non-zero exit, a failing readiness probe, and the state named in the log and in the marker. The product never starts its own restore or rollback while an uncommitted marker exists under an orchestrator. Each release's migrations stay backward compatible with the previous release (expand and contract), so the platform's automatic rollback cannot run old code against a schema it cannot read. Accepted residual: a mid-migration crash ends as a loud crash loop with alerts and a human decides between restoring the snapshot and forward-fixing. Foreclosed: unattended product-level self-healing. |
| **D2** | The native path falls back to the previous release, loudly and once | `current` is authoritative only when the boot that swapped it committed, which happens after a passing health gate. An uncommitted swap makes the next native boot run the previous release, recorded in the marker and reported by the fallback log (not surfaced by `farna-control status`), allowed exactly once so it cannot become a loop; a further upgrade refuses until the previous failure is acknowledged with `farna-control acknowledge-upgrade-failure`. Containers run an image, not the symlink, so the native fallback path is never reached under an orchestrator. |
| **D3** | Whole-chain migration atomicity is declared and gated; exceptions are named | The migration chain is declared atomic: a crash mid-chain leaves the old schema or the new one, never something in between. A structural gate rejects any migration opening a side connection unless its revision is on an allowlist. Each allowlist entry states why the step cannot be transactional and why it is safe to re-run if the version bump rolls back. |
| **D4** | A restore is a resumable protocol and the next start completes it | A restore marker is written before the replay commit and updated after it. Every post-commit step (checkpoint re-insertion, credential re-encryption, posture re-run, data-directory adoption) is idempotent and re-runnable, and the next start reads the marker and completes the remaining steps automatically rather than refusing. |
| **D5** | A restore pins the schema as a migration ceiling | A restore records the restored revision as a durable pin. Any boot refuses to migrate above the pin. The pin is cleared only by an explicit forward upgrade command, never by a boot. |

**The undecided set is empty.** `UNDECIDED_CELLS` is `frozenset()` and
`unresolved_cells()` is empty. Every exploration entry point calls
`assert_no_undecided_cells()` first and raises `UnresolvedRecoveryCellError`
while any cell is in `UNDECIDED_CELLS` or has neither a recorded decision nor an
assumption, so the model cannot quietly invent a transition. No cell was found
that the five decisions do not cover.

**Open item outside the cell table (not a cell).** The decision record left one
smaller question open: `--skip-backup` has two contracts — the installer picks
the newest snapshot directory by mtime without verification, while
`farna-control upgrade --skip-backup` refuses unless a verified snapshot of the
current schema exists. That is not one of the 12 interruption cells and is not
decided by D1–D5; it is carried by the marker delivery, which makes the
installer call the same verified check.

## 5. Assumptions and their tests

| Id | Assumption | Test |
|---|---|---|
| **A1** | Before the dump the upgrade has mutated nothing (verification and preflight are read-only). | `test_recovery_boot_wiring.py::test_a1_before_dump_the_upgrade_has_mutated_nothing` |
| **A2** | An interrupted dump is incomplete and fails the integrity predicate, so it is never accepted or kept. | `test_install_upgrade_recovery_model.py::test_assumption_a2_an_incomplete_snapshot_is_never_intact` |
| **A3** | A verified dump precedes the stop; a crash there leaves the old release current and the database unchanged. | `test_install_upgrade_recovery_model.py::test_assumption_a3_after_verified_dump_before_stop_recovers_old_release` |
| **A4** | The stop precedes the swap; a crash there leaves the old release current and the next start boots it. | `test_recovery_boot_wiring.py::test_a4_stop_precedes_the_swap_and_leaves_old_release_current` |
| **A5** | The swap is a temp symlink renamed over `current`; it leaves the old or the new release, never a missing `current`. | `test_recovery_boot_wiring.py::test_a5_atomic_swap_is_a_rename_that_leaves_old_or_new` |
| **A6** | The restore replay is one psql transaction; an interruption before the commit leaves the database unchanged. | `test_recovery_boot_wiring.py::test_a6_restore_replay_is_one_transaction` |

## 6. Properties and their tests

Safety, over every reachable configuration:

| Id | Property | Test |
|---|---|---|
| **S1** | A snapshot is restored only if it passes the same integrity predicate retention uses. | `test_s1_a_snapshot_is_restored_only_if_intact` |
| **S2** | No release migrates a database above its own head or above the schema pin, and a migration crash leaves a complete chain state, never torn. | `test_s2_no_release_migrates_above_its_head_or_the_pin` |
| **S3** | A path that can snapshot never migrates without one when a migration is pending; the Fly gap is the one pinned exclusion. | `test_s3_a_capable_path_never_migrates_without_a_snapshot` |
| **S4** | Retention never deletes the last intact snapshot of the database's current schema. | `test_s4_retention_never_deletes_the_last_intact_current_schema_snapshot` |
| **S5** | A completed restore pins the schema. | `test_s5_a_completed_restore_pins_the_schema` |
| **S6** | No boot treats `current` as the release to run unless the marker says the swap was committed by a healthy boot. | `test_s6_no_boot_trusts_an_uncommitted_current` |

Decision-coverage properties:

| Id | Property | Test |
|---|---|---|
| **D1** | Under an orchestrator the refusal state has no automated restore or rollback edge. | `test_d1_an_uncommitted_marker_never_competes_under_an_orchestrator` |
| **D2** | A native fallback is recorded in the marker, runs the previous release and blocks the next upgrade until acknowledged. | `test_d2_a_native_fallback_is_recorded_and_blocks_the_next_upgrade` |
| **D5** | No automated boot or edge ever clears a schema pin. | `test_d5_a_pin_is_cleared_only_by_an_explicit_operator_command` |
| **D4** | From every post-commit step index the next start completes the remaining steps; re-running a step is idempotent. | `test_d4_crash_between_every_post_commit_step_resumes`, `test_every_post_commit_step_rerun_is_idempotent` |

Liveness, over the operator-aware move set (at most one operator action counts
as progress):

| Id | Property | Test |
|---|---|---|
| **L1** | Every interruption cell reaches a running release with at most one operator action. | `test_l1_every_interruption_point_reaches_a_running_release_with_at_most_one_operator_action` |
| **L2** | No interruption point is a dead end. | `test_l2_no_interruption_point_is_a_dead_end` |
| **L3** | Every chosen stop prints the next command on the path that stopped. | `test_l3_every_chosen_stop_prints_the_next_command` |

**S2 and ADR 072 — a recorded correction.** The decision record's wording for
S2 says "no release starts against a database whose revision is ahead of it".
ADR 072 (rewritten before this model) deliberately makes a release that is
behind the database boot and serve, skipping the migration it does not own; a
refusal would turn a rollback into an outage. The model therefore proves the
invariant both ADR 072 and D5 actually require: a release never migrates a
database above its own head or above the schema pin, and a mid-migration crash
leaves a complete chain state (`s1` or `s2`), never a torn one (`s_torn`).
`test_recovery_boot_wiring.py::test_s2_alignment_guard_reports_skew_and_skips_the_migration_it_does_not_own`
pins ADR 072's report-and-skip contract on the shipped entrypoints and alignment
module.

## 7. The differential — every wrong variant fails its named property

| Variant | Fails | Test |
|---|---|---|
| `shipped` | clean (no property fails) | `test_report_and_time_budget` |
| `migrate_without_snapshot` | S3 | `test_differential_migrate_without_snapshot_fails_s3` |
| `non_atomic_migration` | S2 (torn schema reachable) | `test_differential_non_atomic_migration_fails_s2` |
| `boot_ignores_pin` | S2 (migrates above the pin) | `test_differential_boot_ignores_pin_fails_s2` |
| `boot_trusts_current` | S6 | `test_differential_boot_trusts_current_fails_s6` |
| `fallback_not_recorded` | D2 | `test_differential_fallback_not_recorded_fails_d2` |
| `stop_without_command` | L3 | `test_differential_stop_without_command_fails_l3` |
| `refusal_dead_end` | L1 | `test_differential_refusal_dead_end_fails_l1` |
| `boot_clears_pin` | D5 pin guard | `test_differential_boot_clears_pin_fails_pin_guard` |
| `orchestrator_competes` | D1 never compete | `test_differential_orchestrator_competes_fails_d1` |
| `restore_accepts_corrupt` | S1 | `test_differential_restore_accepts_corrupt_fails_s1` |
| `restore_without_pin` | S5 | `test_differential_restore_without_pin_fails_s5` |
| `restore_not_resumable` | L1 + L2 | `test_differential_restore_not_resumable_fails_l1_and_l2` |
| `retention_forgets_current_schema` | S4 | `test_differential_retention_forgets_current_schema_fails_s4` |

## 8. The vacuous-liveness control

L1 must not be vacuous. The vacuous form accepts a loud stop as a success: a
configuration "recovers" if it can reach either a running release or any state
that printed a command, over any edge. `refusal_dead_end` removes the operator
move out of the orchestrator's refusal state: the vacuous form passes it (the
refusal is a loud stop that printed the restore command), while the operative
L1 reports the dead-ended cell because no path reaches a running release with at
most one operator action. `test_vacuous_liveness_cannot_distinguish_a_dead_end`
proves both halves and that the shipped model passes both.

Operator actions are modelled as edges but excluded from the automated move
set; L1 allows at most one of them. A variant that drops the operator recovery
cannot hide behind the refusal as "already safe".

## 9. Teeth and totality

Every checker has a synthetic-violation test (a forged state/edge is flagged):
`test_s6_teeth_an_uncommitted_current_boot_is_flagged`,
`test_s2_teeth_a_torn_schema_state_is_flagged`,
`test_s3_teeth_a_snapshot_capable_migration_without_snapshot_is_flagged`,
`test_s1_teeth_a_damaged_snapshot_commit_is_flagged`,
`test_s5_teeth_an_unpinned_completed_restore_is_flagged`,
`test_s4_teeth_deleting_the_last_current_schema_snapshot_is_flagged`,
`test_l3_teeth_a_stop_without_a_command_is_flagged`,
`test_d1_teeth_an_automated_rollback_under_an_orchestrator_is_flagged`,
`test_d5_teeth_an_automated_pin_clear_is_flagged`.

**Transition-table totality.** `RECOVERY_TABLE` is keyed by every
`(cell id, mode)` pair — 12 cells times 3 modes = 36 entries — and
`recovery_action` raises `KeyError` for a missing key rather than returning a
default. `test_recovery_table_is_total_over_every_cell_and_mode`,
`test_a_missing_recovery_table_key_fails_loudly` and
`test_every_declared_recovery_action_names_a_reachable_action` pin totality,
loud failure and that every declared action is exercised by the graphs. The
explicit undecided set and the refusal to explore while it is non-empty is
tested by `test_an_undecided_cell_refuses_to_explore`,
`test_a_cell_with_neither_decision_nor_assumption_is_unresolved` and
`test_the_undecided_set_is_empty`.

## 10. Per-cell conformance map (shipped files the wiring pins read)

The conformance pins live in
`backend/tests/unit/launcher/test_recovery_boot_wiring.py` and read the shipped
boot files:

- **Upgrade path — `backend/src/farna/launcher/upgrade.py`.**
  `perform_upgrade` runs `_run_upgrade_preflight` (which takes the enforced
  snapshot) before `stop_running_stack`, `_move_into_place`, `atomic_symlink_swap`,
  `write_upgrade_marker` and `boot_runner`; a failed boot appends
  `restore_guidance`. `atomic_symlink_swap` builds a temp symlink then calls
  `temp_link.replace(link_path)` and never unlinks `link_path`.
  `write_upgrade_marker` persists the pinned key set into `upgrade.json`.
  `snapshot_is_intact` is the shared integrity check used by `_intact_newest_first`,
  `_prune_snapshots_locked` and `_require_existing_snapshot`;
  `_retention_keep_set` keeps the newest intact snapshots plus the newest intact
  snapshot recording the database's current schema.
- **Installer — `scripts/install.sh`.** The pre-upgrade dump
  (`run_pre_upgrade_dump`) precedes the temp symlink `ln -sfn ... .current.new.$$`
  and the atomic `mv -Tf ... current`; a dump failure aborts with "no binary swap
  was made"; `--skip-backup` is the explicit second-pass flag.
- **Container entrypoints — `backend/entrypoint.sh`, `deploy/supervisor/entrypoint.sh`.**
  Each runs the shared alignment report (`python -m farna.db.alignment --report`)
  before the pre-upgrade snapshot (`python -m farna.launcher.upgrade`) before
  `alembic upgrade heads`, inside the `SKIP_MIGRATION` guard, and never falls
  back to `DATABASE_URL` for the dump. With no snapshot directory configured,
  both `backend/entrypoint.sh` and `deploy/supervisor/entrypoint.sh` run the
  backup acknowledgement gate (`farna.launcher.backup_gate`) before migrating.
- **Fly gap — `deploy/fly/entrypoint.sh`, `deploy/fly/release.sh`.** Neither
  calls the snapshot helper. Both run the alignment report; only `release.sh`
  runs an `alembic upgrade`, gated on the FAR-3272 out-of-band backup
  acknowledgement (`farna.launcher.backup_gate`), and the Fly mode is the
  sole declared exclusion in `FLY_GAP_EXCLUSION`. The boot entrypoint never
  migrates: ahead/at-head serves and behind fails loudly naming `/release.sh`.
- **Restore — `backend/src/farna/cli/backup.py`, `backend/src/farna/launcher/restore.py`.**
  `_run_psql` passes `-X`, `-1`, `-v ON_ERROR_STOP=1`, the schema reset (`-c`)
  before the dump (`-f`), and (for a data-dir restore) the replay commit
  sentinel inside the SAME transaction. `_run_restore` writes the restore
  marker (`_begin_restore_protocol`) BEFORE `_restore_cluster`, runs
  `_restore_cluster` before `_ensure_restore_posture` before `_restore_data_dir`,
  and marks each post-commit step complete; `_restore_cluster` runs the replay
  (`_run_psql`) before the marker's `post_commit` update before the checkpoint
  exports before credential re-encryption. `_validate_dump_integrity`
  and `_verify_file_checksums` enforce dump presence, checksum and completion
  before the target is wiped. `launcher/restore.py` owns the marker state
  machine (`replaying` -> `post_commit` -> `completed`, `POST_COMMIT_STEPS`);
  `entry._run_foreground` calls `_complete_pending_restore_before_boot` (which
  delegates to `cli/backup.complete_pending_restore`) BEFORE loading launcher
  state, so the next `start` completes the pending post-commit steps.
  `supervisor.collect_status` surfaces the credential-free marker readout
  (`restore_status`), including `mixed_key_pending`.
  **D5 schema pin (shipped):** `mark_replay_committed` records the restored
  database's recorded revision (read after the replay commit through
  `upgrade._database_revisions(strict=True)` by `restored_database_revision`)
  as `<data-dir>/schema-pin.json` (`record_schema_pin`, state `pinned`) BEFORE
  the marker leaves `replaying`; an export-only restore (no `database.sql`)
  records no pin. `schema_pin_path`, `load_schema_pin` and `clear_schema_pin`
  own the record: clearing writes state `cleared` (still naming the restore
  marker) so resuming that same restore does not re-pin, and `load_schema_pin`
  returns only an active (`pinned`) record. `backend/src/farna/launcher/entry.py`
  `_assert_schema_pin_allows_start` runs first in `run_start` (before the
  upgrade-marker fallback can re-exec an older release) unless a pending
  restore marker exists, and again in `_run_foreground` immediately after
  `_complete_pending_restore_before_boot`, so a pending restore resumed by the
  next start completes its post-commit steps and records its pin before the
  same boot refuses above it. It reads the pin through
  `alignment.evaluate_schema_pin` and raises `SchemaPinRefusedError` (exit
  `EXIT_SCHEMA_PIN_REFUSED` = 77, listed in the systemd unit's
  `RestartPreventExitStatus` rendered by
  `backend/src/farna/launcher/service.py`'s `render_unit`) without ever writing
  or clearing the pin; `backend/src/farna/cli/main.py`
  `start --check-upgrade-marker` runs the same gate as the systemd pre-start
  check (skipped while a pending restore must complete).
  `upgrade.clear_restore_schema_pin` is the ONLY clearer, called by
  `upgrade.perform_upgrade` (after the verified pre-upgrade snapshot, before
  the swap/boot) and by `cli/main.py` `upgrade forward`, which clears the pin
  and then boots the release so its migrations run
  (`test_d5_restore_pin_vocabulary_and_refusal_state_are_shipped`,
  `test_d5_a_boot_cannot_clear_the_pin_and_only_forward_upgrade_clears_it`).
  Both forward paths clear the pin BEFORE the forward boot deliberately: the
  boot they start runs the same pin gate in `entry.run_start`, so a pin left in
  place would make the target release refuse to boot. The explicit operator
  command is the consent, and clearing sits before the destructive phase, so any
  later abort or failed boot leaves the pin cleared (`state: cleared`) rather
  than re-pinned: `perform_upgrade` recovers from the verified pre-upgrade
  snapshot it took before clearing (a restore re-pins), while `upgrade forward`
  is retried or recovered by restoring an archive (pinned in
  `backend/tests/unit/launcher/test_schema_pin.py`). On a `start --detach`
  whose resumed restore records a pin this release cannot cross, the refusal
  travels through the detach handshake so the launching process exits with the
  same `EXIT_SCHEMA_PIN_REFUSED` (77) status as a foreground refusal (pinned in
  `backend/tests/unit/launcher/test_schema_pin.py`). The pin is the
  native-launcher, data-dir mechanism only: the container entrypoints
  (`backend/entrypoint.sh`, `deploy/supervisor/entrypoint.sh`,
  `deploy/fly/entrypoint.sh`, `deploy/fly/release.sh`) honour the alignment
  report but neither read nor enforce the schema pin.
- **Alignment — `backend/src/farna/db/alignment.py`.** `ensure_release_aligned`
  reports skew with a warning and never refuses on skew (ADR 072).
  `evaluate_schema_pin` is the mirror-image ceiling check: it compares this
  release's own migration head with the restored pin using the same
  `release_revision_ids`/`release_head` primitives and returns
  `STATE_PIN_REFUSED` when the head would migrate above the pin, so a restored
  ceiling is refused rather than migrated past. It returns `STATE_OK` when the
  pin revision is not present in this release's migration tree: that release
  predates the restore (the database is ahead), so per ADR 072 it boots and
  serves the restored schema and skips the migration it does not own rather
  than refusing (pinned in `backend/tests/unit/launcher/test_schema_pin.py`).

## 11. How to run it

From `backend/`:

```text
uv run --no-sync pytest tests/architecture/test_install_upgrade_recovery_model.py \
    tests/unit/launcher/test_recovery_boot_wiring.py -q

# the model report (reachable/edge counts, per-variant verdicts, elapsed)
uv run --no-sync pytest tests/architecture/test_install_upgrade_recovery_model.py \
    --log-cli-level=INFO -o log_cli=true -q
```

No workflow change is needed: the backend architecture job already runs
`tests/architecture/` on every PR and the launcher unit tests run in the unit
shard.
