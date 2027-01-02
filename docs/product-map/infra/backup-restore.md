---
id: feat-backup-restore
prd: N/A
adr: []
code:
  - backend/src/farna/cli/backup.py
  - backend/src/farna/cli/main.py
  - backend/src/farna/db/plain_dump.py
  - backend/src/farna/launcher/restore.py
  - backend/src/farna/launcher/upgrade.py
  - backend/src/farna/launcher/entry.py
  - backend/src/farna/launcher/supervisor.py
  - deploy/supervisor/entrypoint.sh
  - scripts/backup.py
  - scripts/restore.py
  - scripts/compose-restore.sh
  - scripts/compose-rollback.sh
  - scripts/backup-prune.py
  - scripts/verify_backup_restore.py
  - .github/workflows/backup-restore-nightly.yml
  - docs/operations/backup.md
unit-tests:
  - backend/tests/unit/cli/test_backup.py
  - backend/tests/unit/cli/test_backup_paths.py
  - backend/tests/unit/cli/test_backup_refactor_branches.py
  - backend/tests/unit/cli/test_backup_restore_semantics.py
  - backend/tests/unit/cli/test_restore_protocol_cli.py
  - backend/tests/unit/launcher/test_restore_protocol.py
  - backend/tests/integration/test_restore_resume_protocol.py
  - backend/tests/unit/launcher/test_upgrade.py
  - backend/tests/unit/launcher/test_upgrade_snapshot.py
  - backend/tests/unit/launcher/test_cross_machine_restore.py
  - backend/tests/unit/scripts/test_backup.py
  - backend/tests/unit/scripts/test_restore.py
  - backend/tests/unit/scripts/test_restore_helpers.py
  - backend/tests/unit/scripts/test_backup_prune.py
  - backend/tests/unit/scripts/test_backup_prune_classify_one.py
bdd:
depends-on: []
status: partial
---

# Backup and Restore

Farna Control ships two independent, non-interchangeable recovery tools for
self-hosted operators: the in-product `farna-control backup` / `farna-control
restore` pair (a database-level dump directory) and the legacy
`scripts/backup.py` / `scripts/restore.py` pair (a single encrypted archive).
This is an infra-only surface: it has no manifest route and no in-product UI, so
it is tracked here rather than in the manifest `features:` registry. The
operator-facing contract lives in `docs/operations/backup.md`.

## Behaviors

- [x] `farna-control backup` writes a fresh directory containing six
      checksummed artifacts: `database.sql` (a `pg_dump` of schema and data),
      the three LangGraph checkpoint exports (`checkpoint_blobs.json`,
      `checkpoints.json`, `checkpoint_writes.json`), `credentials_references.json`
      and a versioned `backup-info.json` manifest. Without `--output-dir` it
      creates a collision-free `./modulo-backup-<timestamp>-<rand>` directory;
      with `--output-dir` it reuses and overwrites that directory
      (`backend/src/farna/cli/backup.py`;
      `test_backup_restore_semantics.py::test_backup_manifest_is_versioned`,
      `::test_backup_manifest_documents_ephemeral_by_design`).
      <!-- behaviour: backup-restore-01 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_backup_manifest_is_versioned -->
- [x] The backup manifest is versioned (`MANIFEST_VERSION = 2`) and carries the
      timestamp, `backup_type`, database version, Alembic schema heads, a hash
      of `FERNET_KEY`, per-file SHA-256 checksums and the launcher snapshot
      section. A restore refuses an archive written by a newer manifest version
      and accepts the older supported version, so a legacy archive still
      restores (`backup.py`; `test_backup_restore_semantics.py::test_restore_refuses_newer_manifest_version`,
      `::test_restore_accepts_supported_manifest_version`).
      <!-- behaviour: backup-restore-02 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_restore_refuses_newer_manifest_version -->
- [x] The default archive contains no cleartext secret material: the launcher
      `state.json` rides along credential-free while the 0600 secrets file and
      the credential-bearing conf profile are copied only with the explicit
      `--include-secrets` opt-in, which prints a loud warning. Redis/SAQ queue
      data is excluded by design because it is ephemeral
      (`backup.py`; `test_backup_restore_semantics.py::test_backup_default_archive_carries_no_credentials`,
      `::test_backup_include_secrets_copies_and_warns_loudly`,
      `::test_backup_manifest_documents_ephemeral_by_design`).
      <!-- behaviour: backup-restore-03 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_backup_default_archive_carries_no_credentials -->
- [x] A backup against a launcher data directory takes the data-dir lock and
      records `last_backup_at` in the HMAC'd `state.json`; it may run ALONGSIDE
      a live serving launcher (the native flow: the bundled PostgreSQL only
      runs while the launcher does, and the archive is a logical pg_dump, never
      a copy of live `pgdata`), while a MUTATING holder refuses it with the
      holder PID and the lock is released in a `finally`. Backup artifacts are
      written owner-only, the directory gets the search bit, and an output
      directory under a cloud-synced root warns
      (`backup.py`; `test_backup_restore_semantics.py::test_backup_refuses_while_a_mutating_holder_owns_the_data_dir`,
      `test_backup.py::test_backup_runs_while_the_launcher_serves`,
      `test_supervisor.py::test_lock_lets_a_backup_acquire_accompany_a_serve_holder`,
      `::test_lock_still_refuses_a_mutating_acquire_beside_a_serve_holder`,
      `test_backup_restore_semantics.py::test_backup_persists_last_backup_timestamp`,
      `::test_backup_artifacts_are_owner_only`, `::test_backup_inside_cloud_synced_root_warns`,
      `test_backup_paths.py`).
      <!-- behaviour: backup-restore-04 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_backup_refuses_while_a_mutating_holder_owns_the_data_dir, backend/tests/unit/cli/test_backup.py::test_backup_runs_while_the_launcher_serves, backend/tests/unit/launcher/test_supervisor.py::test_lock_lets_a_backup_acquire_accompany_a_serve_holder, backend/tests/unit/launcher/test_supervisor.py::test_lock_still_refuses_a_mutating_acquire_beside_a_serve_holder, backend/tests/unit/cli/test_backup_paths.py -->
- [x] `farna-control restore` verifies everything before it touches the target:
      manifest shape and scalar types, manifest version, per-file checksums,
      instance identity from the HMAC'd `state.json`, a populated-target
      emptiness probe, a schema-downgrade guard (archive versions must be a
      subset of the running code's heads) and a disk pre-flight. A populated
      instance mismatch refuses unless `--replace-cluster` is given with an
      interactive confirmation; a fresh target is exempt, and a legacy archive
      with no identity warns instead of silently trusting it
      (`backup.py`; `test_backup_restore_semantics.py::test_restore_refuses_populated_instance_mismatch`,
      `::test_restore_fresh_target_is_exempt`,
      `::test_restore_refuses_schema_downgrade`,
      `::test_restore_checks_archived_state_mac_before_adoption`,
      `::test_restore_verifies_ride_along_files_via_manifest_checksums`,
      `::test_restore_typed_field_validation_refuses_wrong_types`).
      <!-- behaviour: backup-restore-05 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_restore_refuses_populated_instance_mismatch -->
- [x] Restore takes an automatic pre-restore safety dump of the target before
      the `psql` import (skippable only with the loud `--no-safety-dump`); a
      safety-dump failure refuses before the wipe, and the import runs as a
      single transaction without putting a password in argv. The import resets
      the `public` schema inside that same transaction before replaying, so an
      archive written at revision N replays over a database a later release
      migrated to N+k instead of failing on a constraint the dump cannot drop
      (`backup.py`; `test_backup_restore_semantics.py::test_restore_writes_pre_restore_safety_dump_before_psql`,
      `::test_restore_safety_dump_failure_refuses_before_the_wipe`,
      `::test_restore_psql_single_transaction_and_no_password_argv`,
      `TestTheReplayResetsPublicFirst`).
      <!-- behaviour: backup-restore-06 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_restore_writes_pre_restore_safety_dump_before_psql -->
- [x] After the database restore, restore re-inserts the checkpoint JSON
      exports, re-encrypts credentials when `FERNET_KEY` changed (using
      `--previous-fernet-key`), and re-adopts launcher artefacts only after the
      database restore succeeds. It then re-runs the first-boot role bootstrap
      for the APPLICATION role resolved from `--app-db-url` or `DATABASE_URL`,
      never from `--db-url`, and a posture failure exits non-zero naming the
      check instead of reporting a cluster that can still bypass RLS as
      complete (`backup.py`; `test_backup_restore_semantics.py::test_restore_reruns_promoted_posture_bootstrap`,
      `::test_restore_resolves_app_role_from_configuration_not_db_url`,
      `::test_restore_fails_when_posture_verification_fails`,
      `::test_restore_adopts_launcher_files_only_after_db_restore_succeeds`).
      <!-- behaviour: backup-restore-07 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_restore_reruns_promoted_posture_bootstrap -->
- [x] A collation-version family change (for example alpine/musl to glibc) is a
      hard refusal, while a compatible-but-older same-family drift warns and
      proceeds with the `reindexdb` remediation. `--dry-run` validates integrity
      and previews every restore step without changing the database
      (`backup.py`; `test_backup_restore_semantics.py::test_restore_collation_drift_prints_hard_warning`,
      `test_backup_paths.py::TestPreviewRestore`).
      <!-- behaviour: backup-restore-08 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py::test_restore_collation_drift_prints_hard_warning, backend/tests/unit/cli/test_backup_paths.py -->
- [x] Machine migration works: a backup from one machine restores onto a fresh
      target on another, and a populated target with a different instance
      identity refuses without `--replace-cluster`
      (`test_cross_machine_restore.py::test_machine_b_restores_machine_a_backup_onto_a_fresh_target`,
      `::test_cross_machine_instance_identity_mismatch_refuses_populated_target`).
      <!-- behaviour: backup-restore-09 | tests: backend/tests/unit/launcher/test_cross_machine_restore.py::test_machine_b_restores_machine_a_backup_onto_a_fresh_target -->
- [x] The legacy `scripts/backup.py` / `scripts/restore.py` pair produces and
      reads a single AES-256-CBC encrypted archive (PBKDF2, 600K iterations)
      containing the dump, collected secrets, manifest and SHA-256 checksums.
      `scripts/restore.py` decrypts, extracts, verifies every checksum and then
      runs in `--dry-run`, `--data-only`, `--config-only` or `--full` mode; the
      two tools are directory-vs-archive incompatible with the in-product pair
      (`scripts/backup.py`, `scripts/restore.py`;
      `tests/unit/scripts/test_backup.py`, `tests/unit/scripts/test_restore.py`).
      <!-- behaviour: backup-restore-10 | tests: backend/tests/unit/scripts/test_restore.py -->
- [x] `scripts/backup-prune.py` applies the documented retention policy (7 daily,
      4 weekly Sunday, 12 monthly first-of-month), scopes retention per org,
      refuses paths outside the backup directory, and offers a `--dry-run`
      (`scripts/backup-prune.py`; `test_backup_prune.py`,
      `test_backup_prune_classify_one.py`).
      <!-- behaviour: backup-restore-11 | tests: backend/tests/unit/scripts/test_backup_prune.py, backend/tests/unit/scripts/test_backup_prune_classify_one.py -->
- [x] `.github/workflows/backup-restore-nightly.yml` runs
      `scripts/verify_backup_restore.py` daily at 04:30 UTC and on manual
      dispatch, once per supported major (PostgreSQL 16, 17 and 18) with a
      matching-major PGDG `pg_dump`/`psql`. Against a throwaway server of each
      major it seeds real rows, creates and seeds the three checkpoint tables,
      runs `farna-control backup` and
      `farna-control restore` into a second empty database, asserts the seeded
      rows and checkpoint rows survived, re-asserts the app role is
      `NOBYPASSRLS` with its grants, then proves `alembic downgrade -1` moves off
      head and `alembic upgrade heads` returns to head with the data intact. It
      also restores a pre-upgrade snapshot over a FORWARD-migrated schema: the
      source is stepped back one revision and snapshotted there (so the dump's
      schema state is one revision behind the head this binary declares),
      migrated forward again and given the object a later release's migration
      would add (an FK onto the existing `organisations` primary key), and the
      restore must replay, return the snapshot's revision and data, and drop the
      drift (FAR-2763).
      The restore's posture step is pointed at the least-privilege
      `farna_control_app` role through `--app-db-url`, never at the privileged
      admin connection the gate writes through, and the script fails when any of
      its legs did not complete rather than reporting success while skipping a
      verification.
      The script refuses a cluster-wide role reset unless its target is provably
      scratch or `--allow-role-reset` is passed
      (`scripts/verify_backup_restore.py`, `.github/workflows/backup-restore-nightly.yml`).
      <!-- behaviour: backup-restore-12 | tests: none -->

- [x] The Compose, native and Helm upgrade paths take a pre-upgrade snapshot
      immediately before migrations run, through one shared callable
      (`launcher/upgrade.py::take_upgrade_snapshot`): the container entrypoint
      (`deploy/supervisor/entrypoint.sh`) writes to the `/backups` bind mount,
      the Helm pre-install/pre-upgrade migration Job writes to its separate
      `migration.snapshot.*` PVC as `DATABASE_ADMIN_URL`, and the native launcher
      writes beside the cluster (a sibling of `pgdata/`, never inside it). Fly
      and Railway are the documented exceptions in the Known Gaps entry, now
      hard-gated on the out-of-band backup acknowledgement. A pristine database
      (first install) is a no-op; a database ahead of the Job's image skips both
      snapshot and migration
      (`deploy/supervisor/entrypoint.sh`, `deploy/helm/farna-control/templates/migration-job.yaml`,
      `launcher/upgrade.py`; `test_upgrade_snapshot.py::TestEntrypointMode`).
      <!-- behaviour: backup-restore-13 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py, backend/tests/unit/test_helm_snapshot.py -->
- [x] The snapshot refuses the upgrade before writing anything when the output
      filesystem has less than `max(2 GB, 1.25 x pg_database_size)` free,
      naming the required space, the available space and that nothing has been
      changed; an unmeasurable database fails closed
      (`launcher/upgrade.py::enforce_snapshot_disk_headroom`;
      `test_upgrade_snapshot.py::TestDiskGuard`).
      <!-- behaviour: backup-restore-14 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py -->
- [x] A dump is accepted only when it is PROVEN complete at dump time:
      pg_dump's completion trailer must be present (a truncated plain dump
      would otherwise replay as a shorter valid script), a `-Fc` archive in the
      plain-SQL path is refused by name, and the dump is checksummed and
      recorded in both manifests. The same gate exists at restore time when the
      manifest attested completeness, and an archive that records no checksum
      for `database.sql` is refused as foreign
      (`backend/src/farna/db/plain_dump.py`, `cli/backup.py`;
      `test_upgrade_snapshot.py::TestVerifyDumpComplete`,
      `test_backup.py::TestRestoreDumpIntegrity`).
      <!-- behaviour: backup-restore-15 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py -->
- [x] Retention is BOUNDED: it keeps the two newest VERIFIED snapshots plus
      the newest snapshot recording EXACTLY the database's current schema - the
      recovery point a database that did not move since (a failed migration, a
      rollback) actually depends on - and never prunes before the new snapshot
      verifies: dump, verify, then prune. Older generations are superseded and
      deleted, so snapshots cannot accumulate until the disk guard refuses every
      upgrade; at most `retain + 1` directories survive. A directory another live
      process is writing (its in-progress marker names a live pid) is never
      touched; pruning and snapshotting serialise on a per-directory lock. A
      snapshot that is not intact - including one whose dump checksum no longer
      matches - is swept, so the corrupt one is pruned rather than the good one
      beside it (`launcher/upgrade.py::prune_snapshots`,
      `_retention_keep_set`, `snapshot_is_intact`;
      `test_upgrade_snapshot.py::TestPruneSnapshots`,
      `::TestRetentionIsBounded`, `::TestRetentionVerifiesTheChecksum`,
      `::TestInFlightSnapshots`).
      <!-- behaviour: backup-restore-16 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py -->
- [x] The snapshot only happens when a migration is PENDING, and the decision
      is made INSIDE the shared helper so no caller can bypass it: a database
      already at the target's migration head takes no snapshot, so a release
      that migrates and then crash-loops - or a plain installer re-run - cannot
      rotate its own pre-upgrade recovery point away. The comparison is against
      the TARGET release (`--target-bundle` for the installer, which runs the
      OLD installation's helper), never the helper's own code
      (`launcher/upgrade.py::migration_pending`, `pre_upgrade_dump`,
      `_pending_for_target`; `test_upgrade_snapshot.py::
      TestMigrationPendingDecision`, `::test_the_pre_upgrade_snapshot_survives_two_failed_restarts`,
      `test_upgrade_skip_backup.py::TestThePendingCheckCannotBeBypassed`).
      <!-- behaviour: backup-restore-17 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py, backend/tests/unit/launcher/test_upgrade_skip_backup.py, backend/tests/unit/launcher/test_upgrade_snapshot.py::test_the_pre_upgrade_snapshot_survives_two_failed_restarts -->
- [x] The disk guard accounts for the snapshots retention KEEPS, not just the
      new dump, so it cannot pass and then hit ENOSPC
      (`launcher/upgrade.py::enforce_snapshot_disk_headroom`;
      `test_upgrade_snapshot.py::TestDiskHeadroomCountsRetainedSnapshots`).
      <!-- behaviour: backup-restore-18 | tests: backend/tests/unit/launcher/test_upgrade_snapshot.py -->
- [x] Both dump producers run ONE shared pipeline
      (`farna.db.plain_dump.dump_plain_sql`): pinned argv, 0600 creation, the
      replay rewrite, then the completeness proof. The URL is normalised to a
      libpq scheme (``postgresql+asyncpg://`` is what the container is
      configured with, and libpq rejects it) in one shared place
      (`farna.db.url_utils.normalise_libpq_url`), and the password is lifted out
      of the DSN so a connection error can never quote it
      (`test_plain_dump.py::TestSharedPipeline`,
      `test_url_utils.py::test_both_url_forms_reach_a_working_psycopg_connection_string`).
      <!-- behaviour: backup-restore-19 | tests: backend/tests/unit/db/test_url_utils.py::test_both_url_forms_reach_a_working_psycopg_connection_string, backend/tests/unit/db/test_plain_dump.py -->
- [x] A dump is replayable by the release that took it: pg_dump emits the
      client's settings as a preamble, so a client newer than the server writes
      GUCs the server rejects (pg_dump 17 writes `SET transaction_timeout` /
      `SELECT pg_catalog.set_config('transaction_timeout', ...)`, PostgreSQL 16
      refuses it) and wraps the dump in `\restrict` / `\unrestrict` meta-commands
      an older psql rejects. The preamble is rewritten to drop unknown settings
      and those meta-commands; the rewrite STREAMS (a multi-GB dump is never
      read into memory) and stops at the first real statement so function bodies
      are never touched (`backend/src/farna/db/plain_dump.py`;
      `test_plain_dump.py::TestPreambleRewrite`).
      <!-- behaviour: backup-restore-20 | tests: backend/tests/unit/db/test_plain_dump.py -->
- [x] Restore stops the writers itself and leaves them stopped: with
      `--data-dir` it stops a live launcher (refusing when it survives the stop
      request), takes the exclusive lock, and prints the exact
      `farna-control start --data-dir <dir>` command; without `--data-dir` it
      prints the compose start command. The command is printed on EVERY exit -
      success, a handled failure, and an interrupt: `KeyboardInterrupt` (Ctrl-C,
      and the window's signal handlers) is a `BaseException`, so guidance that
      lived only in `except` clauses was never printed on the one path where the
      writers are already stopped (`cli/backup.py::_run_restore`;
      `test_backup.py::TestRestoreStartGuidance::test_an_interrupt_mid_restore_still_prints_the_start_command`,
      prove-the-fix: with the guidance back in the `except` clauses that test
      prints nothing).
      Nothing is auto-restarted, and `--safety-dump-dir` keeps the pre-restore
      safety dump on a persistent path when restore runs in a disposable
      container (`cli/backup.py`;
      `test_backup.py::TestRestoreStartGuidance`).
      <!-- behaviour: backup-restore-21 | tests: backend/tests/unit/cli/test_backup.py::test_an_interrupt_mid_restore_still_prints_the_start_command -->
- [x] The stop does not leave the restore without a database: the launcher's
      ordered teardown stops the bundled PostgreSQL it supervises, so when the
      resolved target IS that bundled cluster the restore starts ONLY the
      cluster (the supervisor's own argv and readiness probe) for the duration
      of the safety dump, the replay, the credential re-encryption, the
      collation check and the posture re-run, then stops it again and leaves the
      writers stopped. A target the stop did not take down (an explicitly named
      external database) is never shadowed by a cluster the restore started, and
      a cluster already accepting connections is reused and left running. The
      target and application URLs come from `--db-url`/`--app-db-url`, an
      exported `DATABASE_ADMIN_URL`/`DATABASE_URL`, or the data dir's own
      `config.env`, in that order - a native operator's shell exports none of
      them (`cli/backup.py::_bundled_cluster_for_restore`,
      `::_target_is_bundled_cluster`, `::_launcher_config_values`;
      `test_restore_bundled_cluster_window.py` - a REAL PostgreSQL 16 stopped
      and restarted under the real `_run_restore`; prove-the-fix: with the
      window removed the replay fails with a connection timeout;
      `test_backup.py::TestNativeRestoreServesItsOwnBundledTarget`,
      `::TestBundledClusterWindowInternals`).
      <!-- behaviour: backup-restore-22 | tests: backend/tests/integration/test_restore_bundled_cluster_window.py -->
- [x] An interrupted restore does not leave an unsupervised PostgreSQL behind:
      the window's postmaster runs in its own session, so nothing supervises it.
      SIGTERM, SIGINT and SIGHUP are handled for the whole window - each stops
      that cluster before the command unwinds, and a second signal during that
      stop is ignored so the shutdown can finish - and the previous handlers are
      restored afterwards. The window records the child's IDENTITY - pid, that
      process's start time and the data dir it belongs to - in
      `<data-dir>/restore-window-postmaster.pid` while it is open, because a
      bare pid can belong to any live postgres after a reboot, a `kill -9`, a
      truncated write or a data dir copied to another machine. All recorded
      fields must match before anything is signalled: a reused pid whose start
      time differs is a DIFFERENT process and is never stopped, and an
      unverifiable record (legacy bare pid, truncated or unreadable file, a
      record written for another data dir) is reported with its file, its pid
      and what to do, never acted on. SIGKILL can be handled by no process: the
      record is then the recovery, so the next `farna-control restore
      --data-dir` verifies and stops that process and says so, and
      `farna-control start --data-dir` refuses naming the pid, the recorded file
      and the `kill -INT <pid>` to run - instead of only "belongs to a live
      postgres process" or a port-in-use failure (`cli/backup.py::_bundled_cluster_for_restore`,
      `::_restore_window_signal_handlers`, `::_reap_leftover_window_postmaster`;
      `launcher/supervisor.py::reconcile_orphans`,
      `::inspect_restore_window_postmaster`;
      `test_backup.py::TestBundledClusterWindowInternals::test_a_real_sigterm_stops_the_cluster_before_the_window_unwinds`,
      `::test_a_second_signal_does_not_interrupt_the_stop`,
      `::test_a_leftover_window_postmaster_is_stopped_by_pid_before_the_window`;
      `test_backup_coverage_edges.py::TestReapLeftoverWindowPostmaster`;
      `test_supervisor.py::test_reconcile_names_a_live_restore_window_postmaster_by_pid`,
      `::test_a_reused_pid_is_not_the_window_postmaster`).
      <!-- behaviour: backup-restore-23 | tests: backend/tests/unit/launcher/test_supervisor.py::test_reconcile_names_a_live_restore_window_postmaster_by_pid, backend/tests/unit/cli/test_backup.py::test_a_real_sigterm_stops_the_cluster_before_the_window_unwinds, backend/tests/unit/cli/test_backup.py::test_a_second_signal_does_not_interrupt_the_stop, backend/tests/unit/cli/test_backup.py::test_a_leftover_window_postmaster_is_stopped_by_pid_before_the_window -->
- [x] Restore refuses a MISSING dump when the archive describes one (a silent
      no-op restore is worse than a refusal), refuses a manifest filename that
      escapes the archive directory (absolute, `..`, or a symlink - the
      checksum loop would otherwise hash an arbitrary file), runs psql with
      `-X` so a `~/.psqlrc` cannot disable `ON_ERROR_STOP`, and its disk
      pre-flight measures the DATABASE's filesystem (`--target-fs` /
      `DB_CAPACITY_PATH`) rather than the archive's. `--dry-run` has no side
      effects: it validates before the writers are stopped or the data-dir lock
      is taken (`cli/backup.py`; `test_backup_restore_semantics.py::
      TestMissingDumpFailsClosed`, `::TestManifestContainment`,
      `::TestDryRunHasNoSideEffects`, `::TestDiskPreflightTarget`,
      `test_backup.py::TestRunPsql`).
      <!-- behaviour: backup-restore-24 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py -->
- [x] The compose path's recovery VERIFIES before it destroys: the helper
      requires an explicit `--confirm` argument, verifies the archive with a
      side-effect-free `restore --dry-run`, and refuses a TARGET database whose
      recorded revision is not in the snapshot's lineage (a different release
      train, or not a Farna Control database at all). A target the newer
      release has migrated PAST the snapshot is accepted, because that is the
      rollback the archive exists for (`--verify-target-schema`) - the stand-in
      for the data-dir instance identity guard, which the old no-`--data-dir`
      invocation skipped
      entirely. Every one-off container overrides the image ENTRYPOINT with
      `--entrypoint farna-control`, because the all-in-one image's
      `/entrypoint.sh` ignores its arguments, migrates and execs supervisord -
      without the override the "dry run" MIGRATED the live database and
      restored nothing. The helper never reads or passes a database URL: the
      one-off container inherits `DATABASE_ADMIN_URL` from the service
      environment and the CLI resolves it there, so no superuser password
      reaches a host argv. The exact start command is printed on failure as
      well as success (`scripts/compose-restore.sh`,
      `test_backup_restore_semantics.py::TestVerifyTargetSchema`,
      `test_compose_restore_wiring.py`).
      <!-- behaviour: backup-restore-25 | tests: backend/tests/unit/cli/test_backup_restore_semantics.py, backend/tests/unit/scripts/test_compose_restore_wiring.py -->
- [x] `--skip-backup` skips the DUMP, not the recovery point: it refuses unless
      an INTACT snapshot of the CURRENT schema state already exists under the
      data dir - the snapshot's recorded revisions must EQUAL the live
      database's, so a snapshot several migrations stale cannot satisfy the
      requirement - and it reads the LIVE database's revisions (not the old
      bundle's script heads) so an already-migrated-ahead database is still
      detected (`launcher/upgrade.py::_require_existing_snapshot`,
      `live_database_revisions`; `test_upgrade_skip_backup.py`).
      <!-- behaviour: backup-restore-26 | tests: backend/tests/unit/launcher/test_upgrade_skip_backup.py -->
- [x] Every upgrade path whose NORMAL migration runs where a snapshot can be
      taken does, through the same helper: the compose entrypoint and the
      supervisor entrypoint call `farna.launcher.upgrade` between the alignment
      guard and the migrations. Fly's `[release]` stage, Railway's backend boot
      entrypoint (`backend/entrypoint.sh`) and the all-in-one supervisor
      entrypoint (`deploy/supervisor/entrypoint.sh`) have no durable snapshot
      directory when `FARNA_CONTROL_SNAPSHOT_DIR` is unset; FAR-3272 requires an
      explicit out-of-band backup acknowledgement instead through the one shared
      gate (`farna.launcher.backup_gate`). A pending migration fails before
      `alembic upgrade heads` unless `FARNA_CONTROL_UPGRADE_BACKUP_ACK` names the
      backup reference, the target release and a backup at most 24 hours
      old (`backup=<ref>;release=<version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>`);
      an acknowledgement naming a different release or a backup older than 24
      hours is rejected as stale, and a naive, unparseable, placeholder or
      future-dated (beyond a 5-minute clock-skew tolerance) timestamp is
      rejected; a fresh, at-head or ahead database needs no acknowledgement; a
      `FARNA_CONTROL_SNAPSHOT_DIR` snapshot never needs one.
      The Fly boot entrypoint no longer migrates at all (the 10-attempt fallback
      is removed): ahead/at-head serves and behind fails loudly naming
      `/release.sh`. Provider-managed backups (Fly Postgres WAL backups listed
      by `fly postgres backup list`, Fly Managed Postgres, Railway Postgres) are
      documented valid recovery points; record the newest DONE backup's id as
      the backup reference and its completion time in UTC as `backed_up_at`
      (`backend/entrypoint.sh`, `deploy/supervisor/entrypoint.sh`,
      `deploy/fly/release.sh`, `deploy/fly/entrypoint.sh`,
      `farna.launcher.backup_gate`,
      `test_alignment_entrypoints.py::test_entrypoint_orders_guard_snapshot_migrate`,
      `test_compose_restore_wiring.py::TestTheFlyBootCannotTakeTheSnapshot`,
      `test_migration_backup_gate.py`).
      <!-- behaviour: backup-restore-27 | tests: backend/tests/unit/db/test_alignment_entrypoints.py::test_entrypoint_orders_guard_snapshot_migrate, backend/tests/unit/scripts/test_compose_restore_wiring.py, backend/tests/unit/db/test_migration_backup_gate.py -->
- [x] The compose release bundle ships `compose-restore.sh` - the one documented
      recovery command for that path - which stops the application, restores
      through a one-off container, and prints the exact start command without
      starting anything (`scripts/compose-restore.sh`,
      `scripts/package_compose_release.py`).
      <!-- behaviour: backup-restore-28 | tests: none -->
- [x] A `--data-dir` restore is a resumable protocol the next `start` completes:
      it writes `<data-dir>/restore.json` before the replay commit, updates it
      to `post_commit` after the replay commit and after each post-commit step
      (checkpoint re-insertion, credential re-encryption, posture re-run,
      data-directory adoption), and the replay transaction carries a commit
      sentinel inside the same `psql -1` transaction so a crash between the
      commit and the marker update is decided by the database rather than
      guessed. The next `farna-control start --data-dir <dir>` completes the
      remaining steps in order before loading any launcher state (or discards a
      replay that never committed and boots the unchanged database), every
      post-commit step is idempotent and re-runnable, and `farna-control status`
      records the restore state including a pending mixed-key credential
      re-encryption (`backend/src/farna/launcher/restore.py`,
      `backend/src/farna/cli/backup.py`, `backend/src/farna/launcher/entry.py`,
      `backend/src/farna/launcher/supervisor.py`;
      `test_restore_resume_protocol.py::test_a_committed_replay_whose_marker_update_never_happened_is_recovered`,
      `::test_each_post_commit_step_rerun_twice_is_idempotent`,
      `test_restore_protocol.py::test_every_post_commit_step_is_idempotent_and_clears_sensitive_marker_data`,
      `test_restore_protocol_cli.py::test_complete_pending_restore_runs_only_the_pending_steps_in_order`).
      <!-- behaviour: backup-restore-29 | tests: backend/tests/integration/test_restore_resume_protocol.py::test_a_committed_replay_whose_marker_update_never_happened_is_recovered, backend/tests/integration/test_restore_resume_protocol.py::test_each_post_commit_step_rerun_twice_is_idempotent, backend/tests/unit/launcher/test_restore_protocol.py::test_every_post_commit_step_is_idempotent_and_clears_sensitive_marker_data, backend/tests/unit/cli/test_restore_protocol_cli.py::test_complete_pending_restore_runs_only_the_pending_steps_in_order -->

## Consistency guarantee (FAR-2949)

The whole archive is read from ONE exported PostgreSQL snapshot
(`pg_export_snapshot()` on a `REPEATABLE READ`, `READ ONLY` transaction). The
`pg_dump` reads it with `--snapshot=<id>` and each JSON export imports it with
`SET TRANSACTION SNAPSHOT`, so a concurrent writer cannot land between
`database.sql` and the checkpoint exports and make restore reload state that
never coexisted with the dump. The exporting transaction is rolled back and
closed on success and on failure, and an unexportable snapshot fails the backup
with the reason rather than writing a mixed-time archive. The archive file set
and the restore path are unchanged, so pre-change archives remain valid. Proven
on real Postgres by
`backend/tests/integration/test_backup_snapshot_consistency.py` (seeds a
checkpoint row, commits a purge after the dump, restores into a fresh database
and asserts the purge is not visible) and at the unit level by
`backend/tests/unit/cli/test_backup_snapshot.py`.

## Accepted Residuals

- The exporting snapshot transaction is held open for the whole archive build.
  A large database with a long `pg_dump` therefore keeps one session idle in
  transaction for that duration: it holds back vacuum's cleanup of dead tuples
  and it counts against the server's `idle_in_transaction_session_timeout`. If
  that timeout is configured shorter than the build, the server terminates the
  exporter and a later export fails closed (the backup fails; it does not fall
  back to mixed time). Operators with a large database should keep the timeout
  above their expected backup duration. Read-only, so no row locks are taken.

- The pre-upgrade dump is written by the tenant-serving application container,
  so that process can read and write its own disaster-recovery point. Accepted
  deliberately: the same container already holds the owner/superuser DB URL and
  can read every row, and an unskippable snapshot is worth more than the
  marginal confidentiality gain. Recorded in
  `docs/deployment-security.md` §3.6; the follow-up (a separate one-off
  snapshot container) is out of scope here.

## Known Gaps
- **Fly and Railway take no automatic app-level pre-upgrade snapshot; both now
  have a hard out-of-band backup acknowledgement gate (FAR-3272).** Fly's
  `[release]` command (`deploy/fly/release.sh`) and Railway's boot entrypoint
  (`backend/entrypoint.sh`) migrate where there is no durable snapshot
  directory. Duncan's decision keeps the out-of-band backup as the documented
  procedure for both and enforces it through the one shared helper
  (`farna.launcher.backup_gate`): when a migration is pending,
  `FARNA_CONTROL_UPGRADE_BACKUP_ACK` must name the backup reference, THIS
  target release and a backup at most 24 hours old
  (`backup=<ref>;release=<version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>`); a
  missing, malformed, stale or future-dated acknowledgement fails before
  `alembic upgrade heads` with the exact `pg_dump` / `farna-control backup`
  commands and how to set the variable. No acknowledgement is needed for a
  fresh, at-head or ahead database, and a `FARNA_CONTROL_SNAPSHOT_DIR` snapshot
  (the production Compose stack) never reaches the gate. Provider-managed
  database backups (Fly Postgres WAL backups listed by `fly postgres backup
  list`, Fly Managed Postgres, Railway Postgres) are documented as another
  valid recovery point; record the newest DONE backup's id as the backup
  reference and its completion time in UTC as `backed_up_at`. The unguarded Fly
  boot fallback (`deploy/fly/entrypoint.sh`) is closed: the boot entrypoint
  never migrates, serves an ahead/at-head database, and fails loudly naming
  `/release.sh` when the database is behind. The all-in-one supervisor
  entrypoint (`deploy/supervisor/entrypoint.sh`) applies the same gate when
  `FARNA_CONTROL_SNAPSHOT_DIR` is unset; the production Compose stack sets the
  snapshot directory. Horizontal scaling and an automatic provider-side snapshot
  inside the product remain the gap.
- The RC matrix (`scripts/verify_compose_upgrade_rollback.py`) rehearses the
  snapshot-restore leg (FAR-2674): it verifies the pre-upgrade snapshot, asserts
  the previous image is refused by the startup guard, restores the snapshot with
  the shipped `compose-restore.sh`, then starts the previous release with
  `compose-rollback.sh` and asserts the data written before the upgrade is still
  present. The green path through the restore is still gated on FAR-2763.
- The in-product `farna-control backup` directory is written unencrypted. An
  operator who needs encryption at rest must use the `scripts/backup.py`
  archive or store the backup directory on encrypted media.
- There is no built-in backup scheduler or in-product backup/restore UI. The
  documented pattern is an external cron job, and the in-product tools are CLI
  only.
- `scripts/backup-prune.py` prunes only the encrypted
  `modulo-backup-*.tar.gz.enc` archives. It does not prune `farna-control
  backup` directories, which the operator must delete.
- The nightly gate proves the backup/restore/downgrade path on PostgreSQL 16,
  17 and 18, each leg with a matching-major client, and it deliberately resets
  cluster-scoped runtime roles, so it must never be pointed at a shared
  database server.
- Restore requires the running release's migration heads to be a superset of
  the archive's recorded heads. A dump from a newer release than the binary
  doing the restore is refused, so a rollback-and-restore must use the matching
  release.

## QA History

- 2027-01-01 (FAR-3831): the FAR-3272 backup acknowledgement gate was bound to
  the migration head rather than the age of the backup, so an acknowledgement
  naming a matching release and head accepted any backup, however old.
  Replaced the head binding with a 24-hour freshness window: the
  acknowledgement names the backup's completion time in UTC
  (`backup=<ref>;release=<version>;backed_up_at=<ISO-8601 timestamp with an
  explicit UTC offset, converted to UTC>`), and is accepted only when it names
  the target release and the backup is at most 24 hours old; a naive,
  unparseable, placeholder or future-dated (beyond a 5-minute clock-skew
  tolerance) timestamp is rejected. Provider-managed backups (Fly Postgres WAL
  backups listed by `fly postgres backup list`) were documented as a valid
  recovery point. Verified by the whole gate suite in
  `test_migration_backup_gate.py`, including the exact 24-hour boundary and the
  5-minute future skew limits.

- 2026-12-25 (FAR-3272): Fly's release command and Railway's boot entrypoint
  had no pre-upgrade snapshot and nothing enforced the runbook's out-of-band
  backup step; the Fly boot entrypoint additionally kept an unguarded 10-attempt
  `alembic upgrade heads` fallback. Added one shared gate
  (`farna.launcher.backup_gate`) requiring a release/head-bound
  `FARNA_CONTROL_UPGRADE_BACKUP_ACK` before a pending migration on both paths,
  removed the Fly boot fallback (ahead/at-head serves; behind fails loudly
  naming `/release.sh`), and documented provider-managed database backups as a
  valid recovery point. Executed both entrypoints with stubbed binaries against
  throwaway databases in `test_migration_backup_gate.py`.

- 2026-12-04 (FAR-2949): `farna-control backup` now builds the whole archive
  from one exported PostgreSQL snapshot. Previously `database.sql` was a
  consistent `pg_dump`, but the three checkpoint JSON exports ran afterwards on
  their own connections, so a concurrent writer (a retention purge, a run
  finishing) between the dump and an export produced an archive mixing two
  moments; restore then reloaded checkpoint rows that never coexisted with the
  dump. The fix threads one `pg_export_snapshot()` id through `--snapshot=` and
  `SET TRANSACTION SNAPSHOT`, holds the exporting transaction for the whole
  build, and fails closed if it cannot be exported. The archive file set and the
  restore path are unchanged, so old archives still restore. Verified by a
  real-Postgres test that commits a purge after the dump, restores into a fresh
  database, and asserts the purge is not visible.

- 2026-11-24 (FAR-2667 seventh review round): three findings on the restore
  window. (1) The POSIX-only E2E in `test_upgrade.py` still asserted a restore
  line ending in `--db-url` after `restore_guidance` stopped emitting one, so
  backend-test on Linux (the only platform the native launcher ships on) failed
  while Windows skipped the test. (2) The window's postmaster was spawned with
  `start_new_session=True` and stopped only by the Python `finally`: SIGTERM,
  SIGKILL or a second Ctrl-C during a window that can run ~18 minutes left an
  unsupervised postmaster holding `pgdata` and the port, and the next start
  failed on a stale `postmaster.pid` or a bound port with nothing naming the
  process. SIGTERM/SIGINT/SIGHUP now stop the window before exiting (handlers
  restored, a second signal during the stop ignored), the child's pid is
  recorded in `restore-window-postmaster.pid`, and a later restore stops that
  pid while a later start refuses naming it; SIGKILL has no handler, so the pid
  record is the documented recovery. (3) `farna-control start` guidance lived in
  `except click.ClickException` / `except Exception`, so a Ctrl-C
  (`BaseException`) during the dump or replay exited silently with the writers
  stopped and the database possibly part-restored; the guidance now prints from
  a `finally` on every exit, and a test interrupts the replay and asserts the
  command appears.
- 2026-11-24 (FAR-2667 sixth review round): the native `--data-dir` restore
  stopped the database it then needed. Its own launcher stop is the ordered
  teardown that stops the bundled PostgreSQL, so the safety dump, the replay,
  the credential re-encryption, the collation check and the posture re-run all
  connected to a server the same command had just stopped - and nothing
  restarted it. The earlier "mitigation" (refuse unless an explicit,
  independently reachable `--db-url` is given) only dodged it: a native
  operator's shell has no `DATABASE_ADMIN_URL`, which is also what the printed
  recovery command named, so the documented native recovery could not run.
  Now: the target and application URLs resolve from the data dir's own
  `config.env` when nothing is exported, and when the target IS the bundled
  cluster the restore starts ONLY that cluster for the dump-and-replay window
  and stops it again, leaving the writers stopped. Proven against a REAL
  PostgreSQL 16 with the window removed as the negative control (the replay
  fails with a connection timeout); `restore_guidance` no longer prints a
  `--db-url` the operator does not have.
- 2026-11-23 (FAR-2667 fifth review round): the printed compose rollback command
  did not roll back - the packaged bundle rewrites the image line to a literal
  release tag, so `TAG=<previous-version> docker compose up -d` only set
  `FARNA_CONTROL_VERSION` and restarted the failed release. The instruction is
  now `compose-rollback.sh <previous-version>`, which ships in the bundle and
  merges a one-line image override (pinned by a test that runs the real
  packaging transform). Also: `check_no_downgrade` treated an unreadable target
  migrations tree as "every live revision is ahead" and refused a legitimate
  install with a misleading DOWNGRADE; it is now undecidable-and-proceeds, in
  line with `_pending_for_target`. And the Fly docs overstated the fix: the
  release stage is the normal migrator, but the boot entrypoint's 10-attempt
  `alembic upgrade heads` fallback still exists and is not snapshot-protected,
  so that stays a known gap.
- 2026-11-23 (FAR-2667 fourth review round): the POSIX-only upgrade tests were
  faking `pre_upgrade_dump` without the `target_heads` the production flow now
  passes, so the full-flow, poisoned-artifact, matrix and disk-preflight tests
  raised `TypeError` on Linux CI while the Windows run (which skips them) stayed
  green. Also: the container restore's printed start command named a path that
  does not exist in the shipped bundle and carried no `TAG`; the compose
  quickstart mis-stated the retention rule; the Fly boot carried a
  `FARNA_CONTROL_SNAPSHOT_DIR` opt-in that could never fire (the release stage
  migrates first) - removed, and Fly is documented as unsupported; the native
  pre-flight now runs the FAR-2659 downgrade refusal BEFORE the dump; and the
  dead `_run_dump` producer was deleted.
- 2026-11-22 (FAR-2667 third review round): fixed the nine findings from the
  independent verification pass. The documented compose recovery command did
  not work at all: `docker compose run` never overrode the image ENTRYPOINT, so
  the "read-only verification" ran `/entrypoint.sh`, migrated the live database
  and restored nothing, and the bare token `restore` is not installed (now
  `--entrypoint farna-control --no-deps`). It also required
  `$DATABASE_ADMIN_URL` in the operator's shell - unbound, so `set -u` aborted,
  and exporting it put the superuser password on a host argv (now the script
  references no URL at all; the container resolves it). Seven probes still
  handed the password-bearing DSN to psycopg, so a password with a space or a
  bad percent escape reached stderr (now every connection goes through
  `_connect` and driver error text is scrubbed). Also: the native restore
  prints its start command on the failure path; `--skip-backup` requires a
  snapshot of the CURRENT schema; retention is bounded at two snapshots plus
  the recovery point; the pending check moved inside the shared helper with
  `--target-bundle` so the installer cannot bypass it; and the docs no longer
  claim the RC matrix rehearses the restore (at the time it did not; FAR-2674
  has since taught the harness that leg).
- 2026-11-22 (FAR-2667 review round): fixed the findings from the five-lens
  review. The compose snapshot could not run at all (libpq rejects the
  `postgresql+asyncpg://` scheme the compose file exports; the `/backups` bind
  directory was root-owned while the image runs as `www-data`), the
  snapshot-on-every-boot plus two-snapshot retention could delete the only real
  recovery point (now: only when a migration is pending; retention keeps the two
  newest verified snapshots plus the newest one at the database's current
  schema, and prunes an older-schema snapshot only once it is neither), the
  FAR-2659 alignment guard was dropped from both
  entrypoints (restored, guard -> snapshot -> migrate), and restore reported
  success when `database.sql` was absent (now fails closed). Also hardened:
  the shared dump pipeline's completeness rule (final non-empty line, streamed
  rewrite, set_config / `\restrict` handling), the workspace-vs-retained
  disk guard, snapshot locking, release-segment validation, manifest path
  containment, `psql -X`, the dry-run's side effects, the skip-backup live DB
  probe, and the compose recovery's confirmation/verification contract.

- 2026-11-22 (FAR-2667): made the pre-upgrade snapshot real on both deployment
  paths and made the documented recovery work end to end. Added the disk guard,
  the dump-time completeness proof, two-snapshot retention, the shared
  `take_upgrade_snapshot` callable, the container entrypoint snapshot, the
  restore-side corrupt/foreign refusal, stop-writers-and-leave-stopped
  semantics, and the client-newer-than-server replay rewrite. Verified with a
  real Docker end-to-end: snapshot from PostgreSQL 16, damage the database,
  restore through the documented command and get the rows back; a truncated
  dump and a foreign dump are both refused; the disk guard refuses on a 1 MB
  filesystem; retention keeps the newest two.
- 2026-11-22: Added this tracker after walking the product map and finding the
  shipped backup/restore surface had no entry in either product-map layer.
  Verified each behaviour against `backend/src/farna/cli/backup.py`, the
  `scripts/` pair, the prune and nightly-gate scripts, the nightly workflow and
  the unit suites cited above, then reconciled the operator contract in
  `docs/operations/backup.md`. No product code changed in this pass.

## Recovery state machine model (verification)

The install, upgrade and rollback recovery protocol is modelled as a finite
state machine over 12 interruption cells in
`docs/architecture/install-upgrade-recovery-model.md`, with the engine at
`backend/tests/architecture/install_recovery_model.py` and the property checks
at `backend/tests/architecture/test_install_upgrade_recovery_model.py`. Six
cells rest on named assumptions and six are decided by five recorded decisions
(fail closed and never compete; native fallback once; whole-chain migration
atomicity gated with named exceptions; restore as a resumable protocol; a
completed restore pins the schema). The undecided set is empty and the model
refuses to explore while any cell is undecided.

The model checks, over every reachable configuration:

- **S1** a snapshot is restored only if it passes the integrity predicate
  (checksum and pg_dump completion) retention uses;
- **S2** no release migrates a database above its own head or above the schema
  pin, and a mid-migration crash leaves a complete chain state, never a torn
  one (ADR 072 lets an ahead database boot and skip its migration; it is never
  migrated above);
- **S3** a path that can snapshot never migrates without one when a migration
  is pending, with the Fly `[release]` path the one declared, pinned exclusion;
- **S4** retention never deletes the last intact snapshot of the database's
  current schema;
- **S5** a completed restore pins the restored schema;
- **S6** no boot runs `current` as the release unless the marker says the swap
  was committed by a healthy boot;
- **L1** from every interruption cell there is a path to a running release
  requiring at most one operator action;
- **L2** no interruption point is a dead end;
- **L3** every chosen stop prints the next command on the path that stopped.

The boot-file conformance pins (guard before snapshot before migrate, the
installed-swap ordering, the marker write, restore guidance, the restore replay
transaction and post-commit step order, and ADR 072's report-and-skip
alignment contract) are in
`backend/tests/unit/launcher/test_recovery_boot_wiring.py`. No production
behaviour changed in this pass; the boot decisions land in separate deliveries.
