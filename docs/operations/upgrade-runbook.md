# Upgrade runbook

Use this page to upgrade an installed Farna Control deployment in place. It has a
shared section and one section per shape: [Helm](#helm-kubernetes),
[Compose](#compose-single-server), [native bundle](#native-bundle-linux-and-macos),
[Fly](#fly) and [Railway](#railway). Follow the shared section first, then the
section for your shape.

This runbook covers the documented install paths: Docker Compose, self-hosted
bare metal or VM, Fly.io, Railway, and the native bundle. The Helm chart is an
operator-deployed shape; higher-availability and multi-host topologies are
deferred design work (PKG-10) and are not a Beta or v1 supported topology.

The shapes share one release discipline:

- migrations move forward, and a shipped migration is never edited;
- a failed upgrade is recovered by rolling forward or, when the schema is invalid
  or data is corrupt, by restoring the pre-upgrade snapshot;
- a schema downgrade is not the way back.

The policy behind the rollback rule is ADR 072 (schema/release skew is never a
boot refusal). It decides that a release does not refuse to start because the
database is ahead of it, that the previous image boots against the new schema and
skips the migration it does not own, and that readiness degrades but stays ready.
The boot guard now reports the release distance (direction, how many releases,
and the recovery guidance) and always proceeds; the Compose, supervisor and Fly
release entrypoints, the Helm migration Job and the application lifespan (native
bundle and bare uvicorn) skip the migration when the database is ahead; and
readiness exposes a degraded-only `schema_alignment` sub-check reporting the same
distance. A shape-specific gap that still remains is named where it applies, so
a target-state note is never read as a description of today.

## Before you start (all shapes)

1. Read the release notes for the target version: breaking changes, new required
   environment variables, changed defaults, and any new service dependency.

2. Run the preflight from the target release, against the live database, before
   the new release starts. That ordering is the only one in which the target's
   migration files are on disk to classify.

   ```bash
   # from the target release, against the database the old release is using:
   farna-control upgrade preflight --db-url "$DATABASE_ADMIN_URL"

   # native single-install: also let it see the snapshots kept in the data dir:
   farna-control upgrade preflight --data-dir "$DATA_DIR"
   ```

   The command is read-only. It never migrates, never writes, and does not need
   the application to be running. It reports the database's schema revision and
   release, the target version, the direction and distance between them, whether
   the target declares an upgrade stop and the ordered releases to step through,
   the migrations this release would run labelled additive or non-additive, and
   the pre-upgrade backup it can see on disk.

   How to read it:

   - A **distance** (the database is behind or ahead by some releases) is
     information, not a refusal under ADR 072. A database behind the code is
     migrated forward. A database one release ahead is the rolling window.
   - A **declared upgrade stop** is the one result that changes the plan. Do not
     jump it: install the listed releases in order.
   - A **non-additive migration** in the deploy window is a breaking change. It
     needs a backup, and it is either a declared stop or a migration that should
     have been deferred to a later release. See [Migrations](#migrations-who-runs-them-and-the-expand-only-rule).

   Each verdict has a stable exit code. The authoritative list is the preflight
   section of [the upgrade process page](../upgrade-process.md#preflight-report-what-an-upgrade-will-do-read-only);
   this runbook does not copy it. Read the command's own text as well as its exit
   code: a non-zero code is a verdict, and only the step-through verdict means
   you must install intermediate releases.

   The preflight reports and warns; it does not block by default. Consistent
   with ADR 072, it never refuses a readable database on skew: a database beyond
   the supported one-release window, or a jump that crosses a declared stop, is
   reported as a warning and exits 0, and `--strict` is the gate (exit 3 beyond
   supported, exit 4 stop-crossing). It exits non-zero by default only when it
   cannot answer (an unreadable database, or an unknown release/revision).

3. Confirm that the target's migrations are additive. If the preflight labels
   any migration non-additive, treat the release as breaking: take the backup
   described below, and check whether the target is a declared upgrade stop.

## Back up before a breaking release (all shapes)

A backup is mandatory when the target declares an upgrade stop, when the
preflight labels any migration non-additive, or when the release notes call the
release breaking. Take one whenever you want a recovery point.

| Shape | Automatic pre-upgrade snapshot | Where it lands |
|---|---|---|
| Compose | Yes, by the container entrypoint immediately before `alembic upgrade heads`, and only when a migration is pending | `/backups/pre-upgrade-dump-<tag>-<timestamp>/` in the `snapshot_data` volume; it needs `DATABASE_ADMIN_URL` |
| Native bundle | Yes, by `farna-control upgrade` or the installer, before the binary swap, and only when a migration is pending against the new bundle | `<data-dir>/pre-upgrade-dump-<version>-<timestamp>/`, a sibling of `pgdata/` |
| Helm | Yes | The pre-install/pre-upgrade migration Job runs the shared snapshot helper as the database owner before Alembic and writes to the separate `migration.snapshot.*` PVC. It skips pristine/already-at-head databases and fails before migration when the disk guard cannot fit the dump. Keep an off-cluster backup as well because the PVC is cluster-local. |
| Fly | No - enforced by an acknowledgement gate instead | The release command migrates before any machine boots and takes no snapshot. A pending migration requires an out-of-band backup acknowledged through `FARNA_CONTROL_UPGRADE_BACKUP_ACK` before the deploy proceeds |
| Railway | No - enforced by the same acknowledgement gate | The boot entrypoint (`backend/entrypoint.sh`) migrates and takes no snapshot when `FARNA_CONTROL_SNAPSHOT_DIR` is unset. A pending migration requires an out-of-band backup acknowledged through `FARNA_CONTROL_UPGRADE_BACKUP_ACK` before `alembic upgrade heads` |

The automatic snapshots share one guarantee: a dump is proven complete at dump
time (pg_dump's completion marker is the final non-empty line) and checksummed,
and retention keeps the two newest verified snapshots plus the newest snapshot
that records the database's current schema. A failed or unverified dump aborts
the upgrade, so no migration runs without a recovery point.

On Fly and Railway there is no automatic snapshot: the migration runs where
there is no durable snapshot directory to write a dump into. Both paths
therefore gate a pending migration on an explicit acknowledgement (one shared
helper, `farna.launcher.backup_gate`). The gate compares the database's
recorded revision with this image's migration head before `alembic upgrade
heads`:

- a fresh database, a database already at head, and a database ahead of this
  image (which serves the existing schema under ADR 072) need no
  acknowledgement;
- a migration pending against this image fails the deploy unless
  `FARNA_CONTROL_UPGRADE_BACKUP_ACK` names the backup reference, THIS target
  release and the backup's completion time in UTC:
  `backup=<backup-reference>;release=<target-version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>`
  (for example `backup=<backup-id>;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z`);
- the gate accepts the acknowledgement only when it names this target release
  and the backup is at most 24 hours old; a stale timestamp, a
  naive or unparseable timestamp, a placeholder, or a timestamp more than 5
  minutes in the future is rejected.

Take the backup with `pg_dump` against the external database, or with
`farna-control backup` from a host that can reach it, and store it off the
cluster or off Fly (and off Railway). Verify it (`pg_restore --list` for a
`pg_dump` archive, or `farna-control restore <dir> --dry-run` for a
`farna-control backup` directory) before you change anything. A
provider-managed database backup is also a valid recovery point: Fly Postgres
WAL backups (enable them with `fly postgres backup enable` - `fly postgres
backup list` returns no rows until backups are enabled, and the CLI prints
that fix; the full backup cadence is set with `fly postgres backup config
update --full-backup-frequency 24h`), Fly Managed Postgres, or Railway
Postgres. Record the newest DONE backup's id
as the backup reference and its completion time in UTC as `backed_up_at`. The
24-hour window is strict against a 24-hour provider backup cadence, so the
newest DONE provider backup can briefly be over 24 hours old just before the
next one finishes; in that window take an out-of-band backup with `pg_dump` (or
`farna-control backup`), or wait for the next DONE backup.

**The Fly acknowledgement refresh is automated.** In `farnalabs/devtools` the
scheduled GitHub Actions workflow `upgrade-backup-ack-refresh.yml` runs daily at
10:30 UTC, shortly after the daily Fly Postgres backup completes, using
`harness/tools/upgrade_backup_ack.py`. It covers both clusters:
`farna-control-db` (Fly app `farna-control`) and `staging-farna-control-db`
(Fly app `staging-farna-control`). Each run reads the newest DONE backup from
`fly postgres backup list`, builds
`backup=fly-postgres-backup:<newest DONE id>;release=<target release>;backed_up_at=<UTC completion time with Z>`,
and stages it with `fly secrets set --stage`. Staging does not restart the app
machines: the staged secret applies on the next deploy, whose release command
sees it (a deploy restarts the machines anyway). The target release is the
version in `backend/pyproject.toml` on `farnalabs/farna-control` main, with an
optional dispatch override. The workflow uses the existing `FLY_API_TOKEN`
GitHub Actions secret in `farnalabs/devtools`; no secret is stored in the repo.
A failed refresh fails the workflow run loudly.

What remains manual: Railway (the automation covers Fly only), and a Fly deploy
the gate blocks - for example because the daily backup is overdue, no DONE
backup is within the gate's 24-hour window, a backup timestamp is unparseable,
or the target release changed since the last refresh. Take an out-of-band
backup with `pg_dump`/`farna-control backup` or wait for the next DONE backup,
then dispatch `upgrade-backup-ack-refresh.yml` (with `apply_now` if the
acknowledgement must take effect before the next deploy) or set
`FARNA_CONTROL_UPGRADE_BACKUP_ACK` by hand with `flyctl secrets set` and re-run
the deploy.

For Helm, the chart-owned snapshot is on a separate in-cluster PVC; still take
an off-cluster backup before a production upgrade because deleting the cluster
loses the PVC.

How to restore, used only when the schema is invalid or data is corrupt:

- **Compose:** `./compose-restore.sh --confirm <snapshot>` verifies the archive,
  verifies the target, stops the application, restores, and stops. It never
  restarts the stack. Start the previous release with
  `./compose-rollback.sh <previous-version>`. Both helpers ship beside the
  release compose file.
- **Native bundle:** `farna-control restore <snapshot> --data-dir <data-dir>
  --yes`, then run the `farna-control start --data-dir <data-dir>` command it
  prints. Restore with the release that wrote the snapshot first, then roll the
  code back if you still need to.
- **Helm (Kubernetes):** the stack is controller-managed, so recovery has a
  fixed order: stop every writer (scale the release's Deployments to zero),
  restore the snapshot from the snapshot PVC into the Postgres service with a
  one-off `farna-control restore <snapshot> --yes --verify-target-schema
  --safety-dump-dir <mount-path>` pod, then `helm rollback` to the previous
  revision, scale the workloads back up and verify the schema and readiness.
  The restore writes its safety dump into the snapshot claim; delete the
  `pre-restore-dump-*` directory after a successful restore. `helm rollback`
  restores Kubernetes objects only and never data; it does not run the
  migration Job. The exact pod and commands are in the chart README,
  "Recovering from a failed migration (Kubernetes)". Keep an off-cluster backup
  for a lost cluster.
- **Fly:** restore the out-of-band dump by hand (`pg_restore`, or
  `farna-control restore` for a directory backup) following
  [Backup and restore](backup.md). There is no shipped shape-specific helper.

The Compose snapshot volume survives image replacement and `docker compose
down`. Only `docker compose down -v` deletes it, and that also deletes the
database.

## The deploy drain (all shapes)

The drain is an instance-wide freeze for **sandbox work**: it holds new sandbox
run admission AND stops the SAQ runs worker claiming a new sandbox-graph
execution (FAR-3841). Enter it before a rollout if you want new sandbox work
held back, and leave it after the new release is verified. Runs already
executing are not cancelled; they finish under their own worker.

```bash
BASE=https://your-deployment.example.com

# enter the drain
curl -X POST "$BASE/api/v1/deployment/drain?active=true" \
  -H "Authorization: Bearer $FARNA_CONTROL_DEPLOY_DRAIN_TOKEN"

# read the drain state, the live sandbox population and any deferred fires
curl -s "$BASE/api/v1/deployment" | python -m json.tool
# look for "deployment_drain", "active_sandbox_runs",
# "deferred_admission_runs" and "deferred_admission_oldest_at"

# leave the drain (this is also what re-dispatches the deferred fires)
curl -X POST "$BASE/api/v1/deployment/drain?active=false" \
  -H "Authorization: Bearer $FARNA_CONTROL_DEPLOY_DRAIN_TOKEN"
```

### Admission, handoff, or both, per run class (FAR-3135)

A drain does one of two things to a NEW run, decided by the run's ORIGIN. It
also stops the SAQ runs worker CLAIMING a new sandbox-graph execution while the
drain is active (see "Claim-time drain gate" below), and it does nothing to a
run already executing (the worker handoff owns that — see below).

| Run class | Origins | Admission decision | A refused creation becomes |
|---|---|---|---|
| Interactive | `manual`, `rerun`, `correction` | Gated when the frozen snapshot graph dispatches a sandbox agent | A typed `409` (`deployment_drain`) the caller retries. Not persisted: the caller is present, and a run that starts minutes later by surprise is worse than a clear "deploy in progress". |
| Fire (one-shot, nobody present) | `cron`, `polling`, `ongoing`, `webhook`, `agent_signal`, `slack_app_mention` | Gated when the frozen snapshot graph dispatches a sandbox agent | **Persisted as a deferred `pending` run** (`runs.admission_deferred_at`) and dispatched after the drain releases. Nothing is lost. |
| Any origin, non-sandbox graph | all | Not gated | n/a — admitted during the drain |

### Claim-time drain gate (FAR-3841)

Admission control alone left a hole: a sandbox-graph run that was already
admitted — queued with a SAQ job, or re-enqueued by `dispatcher_reconcile` —
could still be claimed by the SAQ runs worker and START a sandbox execution
during the drain, racing the deploy workflow's active-run wait. While
`deployment_drain` is active the worker's `execute_run` therefore checks the
gate (`farna.core.deploy_drain_gate`) BEFORE claiming: a `pending`,
non-cancelled run whose frozen snapshot graph contains a `sandbox_agent` node
is parked `pending` with `admission_deferred_at` set (dispatch fields cleared)
and is not claimed. A non-sandbox graph, a non-pending run, a
cancellation-requested run and a missing run proceed to the ordinary claim
path. Runs already executing are untouched — this is not a cancel-on-drain —
and the FAR-1627 shutdown handback is unchanged.

A parked row is queued behind the drain exactly like a deferred fire: it is
excluded from the `never_dispatched` sweep and is not capacity-marked;
`dispatch_run` holds it while the drain is active and clears the marker +
enqueues once released. Leaving the drain therefore releases both deferred
fires and parked runs (the release nudges `dispatcher_reconcile`).

Why fire origins are deferred rather than refused: a cron epoch's
`next_fire_at` is advanced before the fire job runs, so a skipped fire is a
permanently lost epoch; a webhook delivery is acked once and never redelivered;
an agent-signal child is produced once by a parent run; a Slack mention is a
single event. None of them has a human to press "retry" after the rollout.

Why interactive origins are refused rather than deferred: a person (or an API
caller) is waiting for an answer, and a clear retryable `409` is honest. Nothing
is dropped silently — the refusal is the response.

The drain is not a global quiesce. Do not describe it as one.

### What deferred means

- The run row EXISTS and is visible in the runs list (status `pending`), with
  its origin (`trigger_type`), its frozen snapshot and its input payload. The
  deployment endpoint reports `deferred_admission_runs` and the oldest marker so
  an operator can see the drain is holding work and for how long.
- It has executed **zero nodes** (no `dispatched_at`, no dispatch phase, no
  claim), which is the idempotency guarantee: re-dispatching it cannot repeat an
  external side effect (a connector write, PR comment or git push are all
  node-level).
- `dispatch_run` holds it while the drain is active. Releasing the drain nudges
  `dispatcher_reconcile` immediately; its pending-not-dispatched leg reaches
  `dispatch_run` for each deferred run, which clears `admission_deferred_at` and
  enqueues. Promptness is one nudge, not one cron cadence.
- A deferred run is excluded from the stale-run `never_dispatched` sweep exactly
  like a capacity-deferred run: a long deploy is a queue, not a lost dispatch.
  If an operator leaves the drain on, deferred runs wait indefinitely (visible,
  not lost) — leaving the drain is what releases them.

Distinguish the three states an operator can see on a held run:

| Observation | Meaning |
|---|---|
| `deployment_drain: true` and `deferred_admission_runs > 0` | The drain is holding new fires. Release it when the rollout is verified. |
| a run is `pending` with `admission_deferred_at` set | A fire the drain deferred, or a sandbox run the claim-time gate parked; it will run after release. |
| a run is `pending`/`failed` with `org_capacity_limited` / `pipeline_capacity` | Capacity backpressure, not the deploy drain. |

### In-flight runs and the stop window

Admission control cannot bound a run that is already executing. The worker
handoff (FAR-1627) does: on SIGTERM, the SAQ worker drains for 30s, then cancels
with a 60s hard deadline (a 90s ceiling), then hands each run back as `pending`
(with `harness.worker_lost` recorded) or terminal-fails it with the reason when
a re-run is not safe (a non-idempotent graph or a `retry_policy` that forbids
it). A requeued run re-executes the interrupted node — that re-run is gated on
the pipeline's retry policy and graph idempotency, which is the contract for not
repeating a node's external side effect.

A run may legitimately last up to 3300s (the sandbox node ceiling), which no
stop window can wait out. The stop window is therefore sized to the **handoff**,
not to the run: it must cover the 90s ceiling plus the handback, and the
handback — not the window — is what guarantees an in-flight run is finished or
cleanly handed back. Per shape:

| Shape | Worker stop window | Why |
|---|---|---|
| Fly | top-level `kill_timeout` + `WORKER_DRAIN_DEADLINE_S` (see `deploy/fly/`) | Pinned by `tests/architecture/test_deploy_worker_shutdown.py` |
| Helm | `saqRunner.terminationGracePeriodSeconds: 180` | Above the 90s ceiling + handback |
| Compose (split services) | `stop_grace_period: 180s` on `saq-runner` and `saq-system` | Same ceiling + handback |
| Compose (all-in-one bundle) | `stop_grace_period: 420s` on `farna-control`, and `stopwaitsecs=120` on each SAQ program in `deploy/supervisor/supervisord.conf` | supervisord stops its programs sequentially, so the container window must exceed the SUM (3 × 120s workers + 35s API + 10s nginx = 405s worst case since FAR-3543; 420s leaves 15s headroom) |

Docker's default stop timeout is 10s, which SIGKILLs the worker mid-drain and
orphans every in-flight run. All four compose shapes now declare a window, and
`tests/architecture/test_compose_stop_grace.py` fails if one shrinks below the
drain ceiling — or if the packaged release bundle loses it.

**Upgrade behaviour: a second runs worker (FAR-3543).** The default is now two
`saq-runs` workers plus the unchanged one `saq-system` worker. An existing
native install and the root/local Compose stacks gain the second runs worker on
upgrade unless pinned to one with `SAQ_RUNS_WORKER_COUNT=1` (native launcher
`config.env`, or the project `.env` for root/local Compose); the packaged
all-in-one image always starts both in-image `saq-runs` programs. The second
worker is an extra Python process, so budget its memory/CPU and note the
connection math: the native launcher defaults EVERY native SAQ worker's
`SAQ_WORKER_DB_POOL_SIZE` to 20 (both runs workers plus the system worker), and
the Compose files set every SAQ worker to 20, so in both stacks 2 runs + 1
system (60) plus the API's 30-connection pool ceiling = 90 <= the bundled
Postgres `max_connections=100`, leaving headroom for the system cron engine's
~1 real connection. An operator `SAQ_WORKER_DB_POOL_SIZE` value in `config.env`
or the environment overrides the native default.
`FARNA_CONTROL_MAX_LOCAL_CONCURRENCY` is a deployment-wide total split across
the runs workers (`SAQ_RUNS_WORKER_COUNT` / `SAQ_RUNS_WORKER_INDEX`), so the
second worker does not double the local-agent concurrency total.

- Only an exact `active` value of `true` holds anything. A failure to read the
  flag fails closed: an unreadable drain state never silently admits a sandbox
  run, and an unreadable flag at dispatch never releases a deferred run.
- It is instance-wide, not per organisation or per team.
- It does not stop, cancel or quiesce work that is already running. There is no
  cancel-on-drain. An active drain stops the runs worker claiming NEW
  sandbox-graph executions (FAR-3841), so the active sandbox population only
  falls while the drain is active; in-flight runs keep running until they
  finish. Wait for `active_sandbox_runs` to fall to the level you accept, and
  know that non-sandbox runs continue throughout.

Only Farna Control's own deploy pipeline composes the enter, wait and leave
sequence automatically. On Helm, Compose, native and Fly it is optional and
manual. If `FARNA_CONTROL_DEPLOY_DRAIN_TOKEN` is unset, the endpoint answers
`503` with `detail: "deployment drain control unavailable"` and the drain is
unavailable. The production deploy workflow tolerates that exact 503 as a
bootstrap condition: the enter step warns and skips the freeze (the wait gate
degrades because `deployment_drain` reads false), and the clear step first
reads the public `GET /api/v1/deployment` readout and only treats the 503 as
nothing-to-clear when it reports `deployment_drain=false` — an active or
unreadable readout fails closed for manual clearing.

## Migrations: who runs them and the expand-only rule

| Shape | Who migrates | When |
|---|---|---|
| Helm | The chart's pre-install/pre-upgrade migration Job (`deploy/helm/farna-control/templates/migration-job.yaml`, enabled by default via `migration.enabled`) | Once, before any workload rolls. The Job runs `bootstrap_role` and `alembic upgrade heads`, and every workload sets `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1` so backend pods do not migrate. When the database is ahead the Job asks the alignment reporter in report mode, skips the migration and exits 0 |
| Compose | The all-in-one container's entrypoint | On container start: `bootstrap_role`, the alignment report (skips the migration when the database is ahead), the snapshot when one is needed, then `alembic upgrade heads` |
| Native bundle | The new bundle's boot lifespan | After the verified snapshot and the stop-and-swap. The lifespan consults the alignment state in-process and skips the migration when the database is ahead of this image (ADR 072 Decision 3) |
| Fly | The `[release]` command (`deploy/fly/release.sh`) | Once per deploy, before any machine boots. It skips the migration and exits 0 when the database is ahead of this image (ADR 072 Decision 3), and gates a pending migration on `FARNA_CONTROL_UPGRADE_BACKUP_ACK`. The boot entrypoint never migrates: ahead or at-head serves, behind fails loudly naming the release command |
| Railway | The boot entrypoint (`backend/entrypoint.sh`) | On container start, after the alignment report: when `FARNA_CONTROL_SNAPSHOT_DIR` is unset (Railway) a pending migration is gated on `FARNA_CONTROL_UPGRADE_BACKUP_ACK`, then `alembic upgrade heads` |

The migrations are **expand-only in the deploy window**. A rolling upgrade runs
the new release's migrations first and then drains the previous release, so the
previous release continues operating against the newer schema for that window. A migration
that drops, renames, narrows or rewrites something breaks a still-running
previous release. Contraction is therefore a later release, behind a declared
upgrade stop, never part of the deploy-window migration. The full permitted and
forbidden operation table, and the rule for annotating raw SQL with
`migration-gate:`, are in
[Expand-only in the deploy window](../upgrade-process.md#expand-only-in-the-deploy-window-pre-deploy-migration-rule).

The migration advisory lock `(72001, 1)` serialises concurrent migrators. On
Helm the chart's migration Job is the single owner (FAR-3132): every workload
sets `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1`, so the backend pods never attempt the
migration themselves.

`backend/src/farna/db/migrations/env.py` runs the whole upgrade in one
transaction. A failing `alembic upgrade heads` therefore rolls the batch back
and leaves the database at the revision it was at when the run began. A
migration that deliberately uses the autocommit escape hatch can leave partial
effects outside that transaction; those migrations are annotated and reviewed,
and they are the exception to the rollback statement.

## Verify after the rollout (all shapes)

- **Readiness.** `GET /healthz/ready` returns HTTP 200 with top-level
  `"status": "ok"` and each check `ok`. The `break_glass` check may report
  `degraded` when break-glass secrets are not configured; that is advisory.
  During a rolling window an older instance may report
  `schema_alignment: degraded` with the direction and release distance in the
  detail (for example `database release 0.4.10 is ahead of image release 0.4.9
  by 1 release(s)`) and still return HTTP 200. That is expected: readable skew
  is degraded-only and never makes readiness unavailable. During a worker
  rollout `saq_workers: degraded` (no live `system` queue worker) and
  `system_crons: degraded` (stale `fire_due_triggers` heartbeat) are also
  expected and stay HTTP 200 `degraded`; only the `runs` queue (and a
  sustained unreadable queue store) gates traffic readiness (FAR-3507, see
  [Readiness gates during a worker rollout](#readiness-gates-during-a-worker-rollout-far-3507)).
- **Liveness.** `GET /healthz` returns 200.
- **Running version.** `GET /api/v1/deployment` returns `version`, `git_sha`
  and `build_timestamp`. Confirm the version is the release you intended.
- **Distance.** Re-run the preflight against the running database, read the
  `schema_alignment` detail on `/healthz/ready`, or read the boot log: the boot
  guard logs the direction (ahead or behind), the number of releases apart and
  the recovery guidance on every skewed boot (ADR 072, FAR-3205).
- **A real run.** Create and trigger a pipeline run and watch it reach a terminal
  status. A `manual` node run has no sandbox agent, so it is admitted even while
  a drain is active. Leave the drain first if the run must prove a
  `sandbox_agent` node.

## Rollback and recovery: roll forward, never downgrade

The rule is **roll forward**. ADR 072 decides that the previous image boots
against the new schema, skips the migration it does not own, and serves. The
schema is not downgraded. A restore from the pre-upgrade snapshot is the last
resort, used only when the schema is invalid or data is corrupt.

`alembic downgrade` is not the way back. It moves one revision, not one release,
it does not restore data an upgrade removed or rewrote, and not every migration
has a working `downgrade()`. The nightly gate proves only the head migration's
downgrade against a real database.

**What is true today.** The boot guard no longer refuses a database that records
a revision the image does not ship: it reports the direction, the release
distance and the recovery guidance, and exits 0 (ADR 072, FAR-3205). The Compose
and supervisor entrypoints and the Helm migration Job ask that reporter in report
mode and skip `alembic upgrade heads` when the database is ahead (FAR-3132), so a
previous-release image boots and serves the newer schema. Readiness reports
`schema_alignment: degraded` with the distance and stays HTTP 200 on skew; a
sustained unreadable release identity degrades and only escalates to unavailable
after the ADR 043 grace tier. The launcher preflight stays fail-closed when the
live state is unreadable, not on readable skew. The Fly per-machine entrypoint
also asks the reporter in report mode and serves an ahead database (it no longer
has a migration fallback at all), so Fly rollback boots too. The application lifespan (the native bundle and bare
uvicorn) consults the same alignment report in-process and skips `alembic upgrade
heads` when the database is ahead (FAR-3349), and honours
`FARNA_CONTROL_SKIP_BOOT_MIGRATION` so a Helm pod never migrates itself; every
shape now rolls back by booting the previous image against the newer schema and
serving it.

The supported claim is the **adjacent rollover**: the previous release serving
the new schema. That is the only distance rehearsed. Beyond it the result is
best effort, because an intervening contraction can remove a column or narrow a
constraint an older release still reads, and the failure is a runtime query
error rather than a clean refusal. The preflight and the stop record tell you
when a jump crosses a declared stop.

## The exact abort state for a failed migration

This is the state a failed migration leaves behind, and what to do from it.

**The state.**

- The database is at revision **K**, the revision it had when the new release's
  migration run began. For an ordinary migration (no autocommit escape hatch)
  the run is one transaction, so a failing `alembic upgrade heads` rolled the
  batch back to K. Alembic did not leave the schema halfway through the failing
  revision.
- The new release is **not serving**. On Compose and native it failed to start.
  On Helm the migration Job failed and the new backend pod did not roll or is
  not Ready. On Fly the release command failed and the deploy stopped.
- The previous release is either **still serving** (Helm and Fly, where the old
  instance is normally kept until the new one is ready) or **stopped** (Compose
  and native, which stop the old application before starting the new one). A
  previous-release image that is forced to restart against the newer schema now
  boots, skips its migration (ADR 072, FAR-3205) and serves the newer schema on
  every shape; the native lifespan and the Fly boot entrypoint both skip on ahead
  (FAR-3349).

**Check these, in this order.**

1. **Confirm K.** Read the recorded revision:

   ```bash
   # from a checkout of the release that owns the database (it translates the
   # application URL):
   uv run alembic current

   # or with psql, using a synchronous postgresql:// URL:
   psql "postgresql://<user>:<password>@<host>:5432/<database>" \
     -c "SELECT version_num FROM alembic_version;"
   ```

   Compare it with the revision the preflight reported before the upgrade.

2. **Read the failure.** The exact error, not a summary:

   ```bash
   # Helm
   kubectl -n <namespace> logs deploy/farna-control-backend --previous
   kubectl -n <namespace> describe pod -l app.kubernetes.io/component=backend

   # Compose
   TAG=<new-tag> docker compose -f deploy/compose/docker-compose.prod.yml logs farna-control

   # Native bundle: the upgrade output, then the launcher log
   tail -n 100 "<data-dir>/launcher.log"

   # Fly
   flyctl logs -a <app>
   ```

3. **Confirm what is serving.** Call `GET /healthz/ready` and
   `GET /api/v1/deployment` on any surviving instance. If nothing answers, no
   release is serving.

4. **Confirm the recovery point.** Find the snapshot path the entrypoint or the
   upgrade printed, or the out-of-band dump you took. Verify it before you rely
   on it: `compose-restore.sh` runs a dry-run as part of its work,
   `farna-control restore <dir> --dry-run` checks a directory backup, and
   `pg_restore --list` checks a `pg_dump` archive.

**The two valid next moves.**

**A. Fix forward.** This is the preferred move, and it is available whenever the
schema is valid and the previous release is adjacent. Either:

- fix the cause and deploy a **new** release (never edit a shipped migration and
  re-push the same image tag; cut a new release that supersedes it), or
- if the new release failed outside the schema (a missing environment variable, a
  bad secret, a readiness probe), correct that and redeploy the same release.

If the failure is that the jump crossed a declared stop without stepping, do not
retry the jump; install the listed releases in order.

**B. Restore.** Use this only when the schema is invalid or data is corrupt, or
when the preflight shows the next forward release genuinely cannot serve the
schema. Restore the pre-upgrade snapshot, then start the release that owns it.
This discards everything written after the snapshot was taken, which is why it is
the second move and not the first.

**Do not.**

- Do not run `alembic downgrade` as the recovery.
- Do not start a second migrator alongside the first. The advisory lock
  serialises them, but two different images migrating the same chain is how a
  database ends up at a revision neither image ships.
- Do not deploy a release forward while the database's revision is unknown. Read
  `alembic_version` first.

Per shape, the "previous serving" half of the state is:

- **Helm:** the default RollingUpdate for one replica keeps the old backend pod
  until the new one is Ready, so the old release normally continues to run. The
  pre-install/pre-upgrade migration Job failed; the backend pods are told to
  skip their own migration via `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1`.
- **Compose:** the old container is stopped before the new one starts, so a
  failed start leaves nothing running.
- **Native:** the upgrade stops the stack, swaps `current`, and boots the new
  bundle. A failed migration leaves the stack stopped.
- **Fly:** the release command runs before machines roll, so a failed release
  leaves the current machines running.

Backend capacity while one replica is down is measured in
[Capacity with one replica down](capacity.md): one backend replica sustains
about 19 req/s of the documented runs-list/pipelines-list read mix (p95 ~125 ms
at 10 req/s, zero errors) and two replicas about 36 req/s (p95 ~96 ms at
10 req/s). Those measurements are design evidence only: higher-availability and
multi-host topologies are deferred design work (PKG-10) and are not a Beta or
v1 supported topology. In that deferred rehearsal shape, the Helm chart's
default replica count serves the documented 10 req/s load through a roll with
p95 ~125 ms, while a single-pod deployment loses serving capacity during a
Compose restart or lost pod.

## Supported window and upgrade stops

- **Supported claim:** the adjacent-release rollover, previous release serving
  the new schema. Beyond that, best effort (ADR 072 Decision 4).
- **Upgrade stops** are releases that cannot be entered directly from just any
  predecessor. The record is generated from the release tags and is importable
  without a database. Query one pair with:

  ```bash
  uv run --project backend python -m farna.schema_release.report \
    --current v0.3.328 --target v0.4.0
  ```

  The generated list is in
  [Released versions with an upgrade stop](../upgrade-process.md#released-versions-with-an-upgrade-stop).
  The preflight reads the same record and prints the ordered releases to step
  through. Do not rely on a copied list in a runbook; the record and the
  preflight are regenerated every release.

A stop means a rolling upgrade across the boundary is unsafe, and a direct
stop-start jump is not supported either. Install each listed release in order.
Expect lock contention from a non-concurrent index build or an
immediately-valid constraint on a stop-start upgrade; that is not a failure.

## Helm (Kubernetes)

The chart is at `deploy/helm/farna-control/`. This section covers the upgrade of
an existing release. Install steps and required values are in the chart README.

**What is true today.** The chart ships a pre-install and pre-upgrade migration
Job (`templates/migration-job.yaml`, enabled by default via `migration.enabled`)
that runs `bootstrap_role`, a pre-upgrade database snapshot, and `alembic
upgrade heads` once with the product's advisory lock, and completes before any
workload rolls. Every workload sets `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1`, so
the backend entrypoint never migrates itself; on an ahead database the Job asks
the alignment reporter in report mode, skips both the snapshot and the migration
and exits 0 (ADR 072 Decision 3). The snapshot is written by the Job as the
database owner to the separate `migration.snapshot.*` PVC, with the disk guard
and bounded retention shared with the Compose and native paths. `helm rollback`
still reverts Kubernetes objects only, never data: recovery is stop writers,
restore the snapshot, then roll back. Keep an off-cluster backup as well.

The Helm migration Job, the per-workload rollout settings, a
PodDisruptionBudget and a worker-drain-sized grace period are in the chart
(FAR-3132); the Job is the single migrator and the backend entrypoint skips its
own migration via `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1`.

1. **Run the preflight** from the target release against the live database, from
   a host or a one-off pod that can reach it:

   ```bash
   farna-control upgrade preflight --db-url "$DATABASE_ADMIN_URL"
   ```

   Expected: the report described in [Before you start](#before-you-start-all-shapes).
   Note any declared stop, and any non-additive migration.

2. **Take an out-of-cluster backup as well.** The migration Job takes its
   snapshot on a cluster-local PVC, which is lost with the cluster; run the
   off-cluster backup from a host that can reach the database and has `pg_dump`
   and `psql` on `PATH`:

   ```bash
   farna-control backup --db-url "$DATABASE_ADMIN_URL" \
     --output-dir "<off-cluster-path>/pre-upgrade-$(date +%Y%m%d-%H%M%S)"
   farna-control restore "<off-cluster-path>/pre-upgrade-<timestamp>" --dry-run
   ```

   Store the directory off the cluster. Expected: the dry-run verifies every
   checksum in the manifest and exits 0. A `pg_dump` archive works too; if you
   use `pg_dump`, pass it a synchronous `postgresql://` URL rather than a
   `postgresql+asyncpg://` application URL.

3. **Record the starting state.**

   ```bash
   helm list -n <namespace>
   kubectl -n <namespace> get pods
   ```

   Expected: the current chart revision and the running pods. Keep this output
   with the backup path.

4. **(Optional) enter the drain.** If the deployment has
   `FARNA_CONTROL_DEPLOY_DRAIN_TOKEN` configured and you want new sandbox work
   held back, enter it and watch `active_sandbox_runs` (see
   [The deploy drain](#the-deploy-drain-all-shapes)). Remember that it does not
   stop running work (though it does stop the runs worker claiming new sandbox
   executions).

5. **Upgrade the release.**

   ```bash
   helm upgrade farna-control ./deploy/helm/farna-control \
     -n <namespace> -f <your-values-file> \
     --wait --timeout 15m
   ```

   Expected: exit 0, the chart revision increments, the pre-install/pre-upgrade
   migration Job completes, a new backend pod starts, and it becomes Ready. The
   migration Job log shows the snapshot line
   `Pre-upgrade snapshot verified: /backups/pre-upgrade-dump-<version>-<ts>`
   before `=== Migration Job: alembic upgrade heads ===` (or one line saying no
   snapshot was needed when the database was pristine or already at head). The
   default `migration.hookDeletePolicy` deletes the Job on success, so run the
   upgrade with `--set migration.hookDeletePolicy=before-hook-creation` to read
   that log, or list the snapshot claim with the chart README's recovery pod.
   The backend pod log shows `Running database migrations...` followed by the
   `SKIP MIGRATION: FARNA_CONTROL_SKIP_BOOT_MIGRATION is set` line (the Job is
   the sole migrator), not `alembic upgrade heads`. With the default
   RollingUpdate for one replica the old backend pod is terminated only after the
   new one is Ready.

6. **Verify** with the shared checks in
   [Verify after the rollout](#verify-after-the-rollout-all-shapes). For
   Kubernetes, a port-forward or your ingress is the way to reach the API:

   ```bash
   kubectl -n <namespace> port-forward svc/farna-control-backend 8000:8000
   curl -s http://127.0.0.1:8000/healthz/ready | python -m json.tool
   curl -s http://127.0.0.1:8000/api/v1/deployment | python -m json.tool
   ```

   Expected: HTTP 200 from readiness with `status: ok` (or `status: degraded`
   with `schema_alignment: degraded` when an older pod is still serving against
   the newer schema), and the intended `version`.

7. **Leave the drain** if you entered it.

8. **If the migration fails**, follow
   [the abort state](#the-exact-abort-state-for-a-failed-migration). The
   migration Job fails and the new backend pod does not roll (or is not Ready);
   the old pod normally continues to run, and the database is at K. If the
   migration failed after the snapshot, the default hook delete policy removes
   the failed Job; list the snapshot PVC with the one-off pod in the chart
   README and follow its controller-managed recovery: scale writers to zero,
   restore from the snapshot PVC with a one-off restore pod, then `helm
   rollback` and verify. If the snapshot itself could not be taken, there is no
   in-cluster recovery point: use the off-cluster dump. `helm rollback` alone
   is not data recovery: it reverts Kubernetes objects only. Fix forward with a
   corrected release when the schema is valid, or restore when data or schema
   is corrupt.

### Measured failure-injection reference (Helm)

The Kubernetes reference topology is rehearsed by the kind failure-injection
harness ([failure-injection-rehearsal.md](failure-injection-rehearsal.md),
FAR-3140). These measurements predate FAR-1626: current code records a hard
worker kill as `harness.worker_lost` and applies the pipeline's
`lost_run_policy` (`fail` by default, or a bounded `requeue`). Measured on
2026-12-19 on the chart default shape (two backend
pods spread across two nodes, PDB `minAvailable: 1`, `maxSurge: 1` /
`maxUnavailable: 0`, backend grace 60s, worker grace 180s, shared evidence-key
Secret; the fixture runs single-instance Postgres 16 and Redis 8
pods). These are observed numbers, not SLA guarantees, and the full report
carries the exact injections, error counts and contract boundary.

| Failure injected | Observed result | RTO | RPO / work | Verdict |
|---|---|---|---|---|
| Force-delete one of two backend pods mid-request | 2 replicas ready again in 51.1s; 223/223 requests 200; 0 5xx | first success 0.001s; 51.1s steady | 0 committed rows lost | inside contract |
| Drain a node with the PDB in place | drain completed in 181.2s, all workloads ready 181.8s; 1 of 1377 requests timed out (readiness 200 throughout, 0 5xx) | 181.8s steady | 0 committed rows lost | **defect** (one transport timeout) |
| Graceful worker stop (SIGTERM) mid-run | handback at 31.2s; run re-executed and complete at 138.2s; 260/260 requests 200 | handback 31.2s; complete 138.2s | 0 committed runs lost; 1 interrupted + 1 completed node execution | inside contract |
| Hard kill worker (SIGKILL) mid-run | run terminal-failed `harness.heartbeat_stale` at 571.7s, not re-executed; 276/276 requests 200 | 571.7s to terminal state | 0 committed rows lost; 1 in-flight run not completed | outside contract (no handback) |
| Restart the single Postgres instance (SIGQUIT; NOT failover) | DB back in 3.9s; readiness restored 10.6s; 313 requests, 1 transport failure, 0 5xx | 10.2s to next success; 10.6s readiness | 0 committed rows lost | outside contract (customer-operated PostgreSQL standby promotion required) |
| Restart the single volatile Redis instance (SIGTERM; NOT failover) | Redis back 3.9s, but readiness 503 until 85.3s and Service refused connections from ~29s; 16 transport failures, 0 5xx; Redis keys 48 -> 30 | 85.3s readiness | 0 committed rows lost; volatile queue keys lost | outside contract (customer-operated persistent Redis required) |
| Fail Postgres during the pre-upgrade migration Job | old release served after DB restore; schema stayed at K=0378 (no partial objects); fix-forward to 0384 in 198.7s; no chart snapshot at run time (FAR-2675 now ships one) | DB restored 49.1s; steady 247.8s | 0 committed rows lost | inside contract |

FAR-3492 (2026-12-22) reproduced and fixed both worker-era findings. The
node-drain timeout was a cold first API request: the first `/api/v1/...`
request on a fresh API process built the OpenAPI query-contract index
synchronously on the event loop (~8-18s), so the first request to the
replacement backend pod timed out the 5s client. Readiness now builds that
index off the event loop before reporting Ready; the targeted re-run recorded
1804/1804 primary and readiness 200 responses (0 transport errors, 0 5xx, 0
readiness 503) with drain 33.3s. The worker-replacement readiness flap was the
replacement saq-runner pod being Ready before its SAQ heartbeat registered;
`saq-runner`/`saq-system` now gate readiness on `/healthz/worker` (only 200
once the worker heartbeat exists) with `maxSurge 1` / `maxUnavailable 0` and
the worker refreshes its heartbeat until it exits; the targeted re-run
recorded 309/309 primary and readiness 200 responses. The node-drain defect
row above is therefore historical and resolved; details and before/after
numbers are in
[failure-injection-rehearsal.md](failure-injection-rehearsal.md#far-3492-targeted-re-run-2026-12-22).

Infrastructure the customer must operate for these numbers: a Kubernetes
cluster with two or more nodes, two backend pods spread across nodes plus
the PDB and drain grace, customer-operated PostgreSQL with durable storage and
standby promotion (for real recovery targets - this rehearsal only restarts a
single instance), customer-operated Redis persistence (for queue durability -
the volatile restart loses keys), and an out-of-band `pg_dump` /
`farna-control backup` before a schema-changing Helm upgrade as protection
against loss of the cluster-local snapshot PVC. The node-drain timeout is fixed
(FAR-3492); the fresh-install environment-binding gap remains a finding in the
rehearsal report.

**Frontend rollout and asset window (FAR-3337).** The frontend defaults to
**two pods** with `maxSurge 1` / `maxUnavailable 0`, `minReadySeconds 5`, a
five-second `preStop` and a 30-second `terminationGracePeriodSeconds`. The
strategy rolls a ready frontend pod in before removing the old one, and the
PodDisruptionBudget above is rendered for the frontend at two or more replicas;
at one replica the PDB is omitted and a node drain may briefly interrupt it.

The frontend image retains the previous release's hashed files under
`/assets/` for one release window. The publish and release workflows resolve
the previous published frontend image and pass it as the
`PREVIOUS_FRONTEND_IMAGE` build arg; the build copies only the previous build's
listed assets and never overwrites files from the new build. A build with no
previous image behaves as before. This keeps a tab that loaded the old `index.html` able to fetch its lazy
chunks after a roll, at the cost of one previous release's asset storage in
each frontend image and one registry metadata read during publication. The
nginx `/assets/` location returns 404 for an unknown hashed file rather than the
SPA `index.html`, so the client can detect a missing chunk and reload the page
once while preserving path, query and hash; a second failure surfaces the
error instead of reloading forever.

### Readiness gates during a worker rollout (FAR-3507)

A rolling upgrade replaces the SAQ workers while the backend pods stay up.
The API's traffic readiness (`GET /healthz/ready`, which drives the Kubernetes
Service endpoints and the Fly service check) therefore gates only on checks that
determine whether this API can serve requests:

| Check | During a worker rollout | Gates traffic (can 503)? |
|---|---|---|
| `database`, `checkpointer`, `migrations`, `db_hygiene` | normal | yes (`migrations`/`db_hygiene` degrade only; they never 503) |
| `redis` (PING) | normal | no - reports `degraded` (HTTP 200) when unreachable, never `unavailable` |
| `saq_workers` - `runs` queue | the replacement saq-runner pod is Ready only after its own SAQ heartbeat registers (`/healthz/worker`) and the old worker refreshes its heartbeat until it exits (FAR-3492), so the queue stays covered through a roll | yes, per the ADR 043 determination contract |
| `saq_workers` - `system` queue | missing while the single `saq-system` pod is replaced | no - reports `degraded` (HTTP 200), never `unavailable` |
| `system_crons` (`fire_due_triggers` heartbeat) | stale until the new system worker's first cron tick | no - reports `degraded` (HTTP 200), never `unavailable` |
| `dispatcher_reconcile` | degraded past 180s | only at its `unavailable` tier (5 min, FAR-199) |

Why this split: ADR 043 made readiness deployment-scoped (a live worker
anywhere in the deployment counts), and FAR-3507 keeps that scope. Applying the
ADR 072 principle - a normal rolling-upgrade state reports `degraded` and stays
ready, because an unavailable instance during a rollout is the outage the
decision exists to prevent - the system worker and its cron heartbeat are
background-plane liveness. Taking the API's Service endpoints out of rotation
cannot restart a system worker; it only turns a routine worker replacement into
an API outage. A missing system worker is still loud: `saq_workers`/`system_crons`
show `degraded` in the readiness body, the `health_readiness_alert` system cron
emails on the aggregate degradation, and the in-process worker-liveness watchdog
(ADR 021) alerts independently when the whole worker fleet is dead.

Measured on the real-image roll rehearsal for the Kubernetes chart (FAR-3339,
FAR-3507): the `saq-system` pod's graceful shutdown held its 180s
termination grace, so with `Recreate` the old pod was deleted at `15:46:13`, its
SAQ stats key expired at `15:46:16`, the new pod was created at `15:49:13` and
its worker registered at `15:49:32` - 196s with zero live system workers. All 55
HTTP 503 responses were `/healthz/ready` responses from `saq_workers`
(`system` queue) and `system_crons`, and 6 connection errors followed the
kubelet marking both backend pods NotReady and removing all Service endpoints.
No API request failed during the 18s migration Job. After the split, new-code
backend pods return HTTP 200 `degraded` for that window and are never removed
from the Service.

The 180s termination was a product defect, not a grace-period requirement:
`saq_worker._start_system_worker` now raises aiohttp's `GracefulExit` after
SAQ's `Worker.start()` returns on SIGTERM (SAQ installs its own SIGTERM handler
over aiohttp's, so the web app previously kept serving until SIGKILL). That
shortens the system-worker replacement for releases that carry the fix; it
cannot change a previous release's running pods.

Bounded residual when rolling FROM a release whose backend pods predate this
fix (measured rolling `v0.4.10` -> HEAD, 2026-12-21): the old backend pod keeps
its old system-worker readiness gate until the Deployment terminates it, so
while it is still in the Service during the system-worker gap it answers 503 on
`/healthz/ready` only. Observed: 8 x 503 over 9.983s (all `/healthz/ready`,
all from the old `v0.4.10` backend pod), 0 connection errors, 0 failed
`/api/v1/pipelines` requests, and every new-code pod returning HTTP 200
`degraded` throughout. New-code backend pods never gate traffic on the system
queue or the system-cron heartbeat. Eliminating the old-release window requires
a rolling (overlapping) system-worker replacement, tracked as FAR-3338 / PR
#4514 (two replicas plus the cron-concurrency guard) - not merged here because
it changes system-worker concurrency semantics. `dispatcher_reconcile` still
gates at its 5-minute unavailable tier (FAR-199), so a system-worker outage
longer than five minutes still turns readiness unavailable.

### Readiness during a Redis outage and restart (FAR-3491)

Redis is a single shared dependency, so an unreachable or freshly-restarted
Redis is observed by every backend replica at the same moment. Readiness
separates a **confirmed-bad** reading from an **undeterminable** one for every
Redis-backed check:

| Check | Redis unreachable (read fails) | Redis reachable, empty / missing | Gates traffic (can 503)? |
|---|---|---|---|
| `redis` (PING) | `degraded` | `ok` once reachable | no |
| `saq_workers` - `runs` queue | `degraded` for the first 300s of a sustained outage (never advances the confirmed-empty probe counter), then `unavailable` | `degraded` inside the Redis store-restart grace, then the normal confirmed-empty probe grace (4 probes) | yes - confirmed-empty, or a sustained (300s) store outage |
| `dispatcher_reconcile` | `ok` (fail-open) | present-but-stale past 300s gates; a missing key reports `degraded` inside the store-restart grace and `unavailable` (never-run) after it | yes - stale / never-run outside the grace |
| `saq_workers` - `system` queue, `system_crons` | `degraded` | `degraded` | no (FAR-3507) |
| advisory sweeps | `ok` (fail-open) | `degraded` on a missing/stale key after warm-up | no |

The rule applies the ADR 072 principle (a normal transient state reports
`degraded` and stays ready): a shared-dependency blip that makes every
replica report the same failure must not remove every Service endpoint, because
that turns a short dependency outage into an API outage that outlasts it. An
unreachable Redis is **undeterminable** about the deployment — it is not
evidence the worker pool is dead — so the `runs` queue's read failure reports
`degraded` and never advances the confirmed-empty probe counter
(`confirmed-empty` still fails closed after its grace tier, because the store
answered). The ADR 043 Decision 3 bounded fail-open is kept: once the store
outage has been sustained for 300s (`_UNDETERMINABLE_STORE_OUTAGE_SECONDS`) the
check reports `unavailable` (503). The grace is time-based rather than the
shared 4-probe counter because per-request pollers (the launcher, the rehearsal
client) age 4 probes in seconds; the ADR text in `devtools` should be amended
to describe the sustained-outage window. The fault stays loud: `redis` is
`degraded`, the aggregate is `degraded`, and the `health_readiness_alert` cron
alerts on sustained degradation.

A volatile Redis restart also wipes the liveness keys the checks read (the SAQ
`worker_info` heartbeat zset and the `dispatcher_reconcile` stats key). A read
can therefore succeed and be empty/missing until the workers re-register or
the next system-cron tick rewrites the key. The **store-restart grace**
(`_REDIS_RESTART_GRACE_SECONDS` = 240s, keyed on the Redis server's own
`uptime_in_seconds`) treats an empty/missing reading in that window as lost
metadata (`degraded`, non-gating) instead of confirmed-empty / never-run. The
240s window is longer than both repopulation cadences (SAQ `worker_info` 89s,
`dispatcher_reconcile` 60s cron tick) and the worst healthy reconcile
inter-stamp gap (the 95s inner budget plus one 60s tick = 155s, bounded at
179s with the 119s maximum budget), so the keys have a full cadence to return
before the grace closes; after it, an empty queue or missing stats key gates
again. A present-but-stale `dispatcher_reconcile` reading is never
graced — it is content.

Measured on the targeted `redis-restart` kind rehearsal (FAR-3140 harness,
`--cases redis-restart`, 2026-12-22, two backend replicas, volatile single-instance
Redis):

| Metric | Before FAR-3491 | After FAR-3491 |
|---|---|---|
| Redis restored | 3.862s | 1.72s |
| Readiness HTTP 503 samples | 201 (request loop) | 0 |
| Service endpoints | 2 -> 0 at 27.2s -> 2 at ~52.7s | 2 throughout |
| Client connection errors | 13 | 0 |
| HTTP 5xx | 0 | 0 |
| Readiness 200 restored | 52.0s | n/a — never left 200 (first 200 after injection 0.01s) |

Volatile Redis keys are still reset by the restart (45 keys before; 0-30 observed after, depending on sampling instant) and committed Postgres state was
intact in both runs. Queue durability and availability across a Redis failure
still require customer-operated Redis persistence (Sentinel/Cluster with AOF
or equivalent); this change stops the API traffic gate from amplifying a brief
Redis blip into a Service-wide outage. The aggregate readiness body remains
`degraded` while the SAQ heartbeat and reconcile stats keys repopulate (bounded
by the 89s / 60s cadences), returning to `ok` once they are back; traffic is
served throughout.

## Compose (single server)

The production compose file is `deploy/compose/docker-compose.prod.yml`. The
repository file selects the image by `TAG`; the released bundle's copy pins that
release's image literally. An upgrade pulls the new immutable image and restarts
the all-in-one container. The commands below use the repository file, so `TAG`
selects the release. If you deploy from the bundle, use the new bundle's
`docker-compose.prod.yml` instead and run the same commands without changing
`TAG`.

**What is true today.** Compose stops the old container before starting the new
one, so an upgrade has brief downtime and is not a rolling update. The service
declares `stop_grace_period: 420s` (sized to supervisord's 405s sequential stop
budget across two runs workers, the system worker, the API and nginx; FAR-3135 /
FAR-3543), so a stop lets the SAQ workers drain and hand back in-flight work.
The pre-upgrade snapshot is automatic when a migration is pending.

1. **Run the preflight from a container of the target image**, with the service
   entrypoint overridden. The image's own entrypoint runs `bootstrap_role` and
   the migrations, so it must not be used for a read-only command:

   ```bash
   TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml \
     run --rm --no-deps --entrypoint farna-control farna-control \
     upgrade preflight
   ```

   Expected: the report described in [Before you start](#before-you-start-all-shapes).
   The container inherits `DATABASE_ADMIN_URL` from the service environment, so
   no URL has to be exported in your shell.

2. **Take a backup before a breaking release.** A routine additive upgrade gets
   the automatic snapshot in step 4. For a breaking release, also copy the
   snapshot volume off the host after step 4 (or take a `pg_dump` off host
   first), so the recovery point does not live only on the failing host.

3. **Pull the exact tag.**

   ```bash
   TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml \
     pull farna-control
   ```

   Expected: the named image is pulled. Do not change a floating tag silently;
   `TAG` names the release you intend to run.

4. **Restart with the new image.**

   ```bash
   TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml \
     up -d farna-control
   ```

   Expected: the container is recreated. The log shows the role bootstrap, then
   `Running database migrations...`, then
   `Pre-upgrade snapshot verified: /backups/pre-upgrade-dump-...` (or
   `No pre-upgrade snapshot was needed ...`), then `Starting supervisord...`.
   Read the snapshot path from the log and record it.

5. **Verify** with the shared checks in
   [Verify after the rollout](#verify-after-the-rollout-all-shapes):

   ```bash
   curl -s http://localhost/healthz/ready | python -m json.tool
   curl -s http://localhost/api/v1/deployment | python -m json.tool
   ```

   Expected: HTTP 200 from readiness with `status: ok`, and the intended
   `version`.

6. **Leave the drain** if you entered it.

7. **If the new container fails**, follow
   [the abort state](#the-exact-abort-state-for-a-failed-migration). The old
   container has already been stopped, so nothing is serving, and the database is
   at K. The log names the snapshot path. For an invalid schema or corrupt data,
   restore with the shipped helpers:

   ```bash
   ./compose-restore.sh --confirm /backups/pre-upgrade-dump-<tag>-<timestamp>
   ./compose-rollback.sh <previous-version>
   ```

   Otherwise fix forward with a new tag. Compose rollback that changes the
   database must go through the snapshot; a plain image swap back to the
   previous image on a forward-migrated schema now boots (the previous image
   skips the migration when the database is ahead, ADR 072) and serves the
   existing schema, subject to its own compatibility with that schema. See
   [rollback and recovery](#rollback-and-recovery-roll-forward-never-downgrade).

## Native bundle (Linux and macOS)

This section covers the published Linux bundle (`scripts/install.sh`) and the
signed, notarized macOS installers. `farna-control upgrade <version>` drives the
same upgrade. Windows native support is Beta and no signed Windows installer is
published yet (FAR-2250), so there is no supported native Windows upgrade path
today.

**What is true today.** `farna-control upgrade` verifies the signed release
manifest, takes an enforced pre-upgrade snapshot only when a migration is
pending, stops the stack, swaps the `current` symlink, boots the new bundle's
migrations and gates on health. It does not auto-restore on failure; it prints
the snapshot path and the exact manual restore command instead.

1. **Run the preflight** from the target release against the live database. The
   installed (old) release's stop record may not know a future target, so use a
   checkout or bundle of the target release:

   ```bash
   # from a target-release checkout that can reach the bundled database:
   farna-control upgrade preflight --db-url "$DATABASE_ADMIN_URL"

   # or from the target release's own CLI, pointed at the data dir:
   farna-control upgrade preflight --data-dir "$DATA_DIR"
   ```

   Expected: the report described in [Before you start](#before-you-start-all-shapes),
   including the pre-upgrade snapshots it can see in the data dir. If the target
   bundle cannot be run before the swap, the upgrade's own fail-closed preflight
   and its enforced snapshot are the safety net, and you can run the
   schema-release preflight against the new release once it starts.

2. **Take an extra backup for a breaking release.** The upgrade's enforced
   snapshot is the recovery point when a migration is pending. For a breaking
   release, also take an out-of-band backup, for example
   `farna-control backup --data-dir "$DATA_DIR" --output-dir "<off-host-path>"`
   while the launcher is running. A stopped native install has no bundled
   database to dump.

3. **Run the upgrade.**

   ```bash
   farna-control upgrade <target-version>
   ```

   Or run the published installer, which performs the same verified swap:

   ```bash
   bash scripts/install.sh
   ```

   Expected on success: `upgraded <previous> -> <target>`, the bundle path, and
   the pre-upgrade snapshot path when one was taken. Expected on failure: a
   refusal that names the snapshot and the exact `farna-control restore`
   command, with no automatic restore.

   `--skip-backup` skips the enforced dump, not the recovery point: it refuses
   unless an intact snapshot of the database's current schema is already present.

4. **Verify** with the shared checks in
   [Verify after the rollout](#verify-after-the-rollout-all-shapes). The native
   launcher prints its API port; use that for `/healthz/ready` and
   `/api/v1/deployment`.

5. **If the migration fails**, follow
   [the abort state](#the-exact-abort-state-for-a-failed-migration). The stack
   is stopped and the database is at K. Restore from the snapshot with the new
   bundle first, then start the stack:

   ```bash
   farna-control restore <snapshot> --data-dir "$DATA_DIR" --yes
   # then run the printed:
   farna-control start --data-dir "$DATA_DIR"
   ```

   Roll the code back only after the restore if you still need to.

macOS: `brew upgrade --cask farna-control`, then open the app. The package
manager owns the app bytes and there is no in-app self-update. The DMG installer
and the drag-to-Applications path are described in
[the upgrade process page](../upgrade-process.md#native-single-install-linux-and-macos).
A Mac that quarantines the download asks for permission on first launch; that
is expected.

## Fly

Farna Control's own managed deployment runs on Fly.io. A Fly deploy uses the
`[release]` command as the single migrator and a rolling strategy for the app
machine.

**What is true today.** `deploy/fly/release.sh` runs once per deploy, before any
machine boots, and applies the migrations there. When the database is ahead of
this image it skips `alembic upgrade heads` and exits 0 instead of refusing or
failing, so the image starts and serves the existing schema (ADR 072 Decision 3).
Fly takes no automatic pre-upgrade snapshot (the release command has no durable
volume to write a dump to). That out-of-band backup is now ENFORCED: when a
migration is pending, the release command calls the shared gate
(`farna.launcher.backup_gate`), which fails the deploy before any
migration runs unless `FARNA_CONTROL_UPGRADE_BACKUP_ACK` names the backup
reference, this release and a backup completion time at most 24 hours old.
The boot entrypoint
(`deploy/fly/entrypoint.sh`) no longer migrates at all: an ahead database
serves, an at-head database serves, and a behind database fails loudly naming
the `/release.sh` release command as the owner. The unguarded 10-attempt boot
fallback migration is gone.

1. **Run the preflight** from the target release against the live database.
   Proxy the database and point the target release's CLI at it:

   ```bash
   flyctl proxy 5432 -a <db-app> &
   farna-control upgrade preflight --db-url "postgresql://<user>:<password>@127.0.0.1:5432/<database>"
   ```

   Expected: the report described in [Before you start](#before-you-start-all-shapes).
   Stop the proxy afterwards.

2. **Take an out-of-band backup and acknowledge it** before a schema-changing
   deploy. Use the owner-role URL (a synchronous `postgresql://` form of
   `DATABASE_ADMIN_URL` if the value carries `+asyncpg`):

   ```bash
   pg_dump "$DATABASE_ADMIN_URL" -Fc \
     -f "pre-upgrade-$(date +%Y%m%d-%H%M%S).dump"
   pg_restore --list "pre-upgrade-<timestamp>.dump" > /dev/null
   ```

   Or produce a directory backup with
   `farna-control backup --db-url "$DATABASE_ADMIN_URL" --output-dir "<off-host-path>/pre-upgrade-<timestamp>"`
   and verify it with `farna-control restore <dir> --dry-run`. Store it off Fly.
   Expected: `pg_restore --list` (or the dry-run) exits 0. A provider-managed
   backup is also a valid recovery point: Fly Postgres WAL backups or Fly
   Managed Postgres. `fly postgres backup list` prints no rows until backups
   are enabled on the cluster with `fly postgres backup enable` (the CLI prints
   that fix itself); the full backup cadence is set with
   `fly postgres backup config update --full-backup-frequency 24h`. List the
   Fly Postgres backups and take the newest DONE row's id as the backup
   reference; its END TIME is printed in a non-RFC3339 format (for example
   `Mon Jul 15 15:17:54 2024`), so convert END TIME to UTC ISO-8601 for
   `backed_up_at`:

   ```bash
   fly postgres backup list -a <db-app>
   ```

   For example, if the newest DONE row reports id `20270101T065627` with END
   TIME `Fri Jan 1 06:56:27 2027`, that converts to `2027-01-01T06:56:27Z`,
   giving `backup=20270101T065627` and `backed_up_at=2027-01-01T06:56:27Z`.

   Then set the acknowledgement for THIS target release and that backup time
   (the release command's gate error prints the exact `release=` value to use):

   ```bash
   flyctl secrets set \
     'FARNA_CONTROL_UPGRADE_BACKUP_ACK=backup=20270101T065627;release=<target-version>;backed_up_at=2027-01-01T06:56:27Z' \
     -a <app>
   ```

   Expected: the secret is set on the app. The gate accepts the acknowledgement
   only when it names this target release and the backup is at most 24 hours
   old; a stale timestamp (older than 24 hours, or more than 5 minutes
   in the future), a naive timestamp or a placeholder is rejected with the
   exact form to use. Update it for each schema-changing deploy. A fresh,
   at-head or ahead database needs no acknowledgement.

3. **(Optional) enter the drain** if the deployment has
   `FARNA_CONTROL_DEPLOY_DRAIN_TOKEN` configured (see
   [The deploy drain](#the-deploy-drain-all-shapes)).

4. **Deploy through the normal path.**

   ```bash
   flyctl deploy
   ```

   Expected: the release command runs once and logs `backup acknowledgement
   accepted` when a migration is pending (or `acknowledgement not required`
   when none is pending, or `SKIP MIGRATION` when the database is ahead of this
   image), then `Migrations complete`, then the machines roll
   (`strategy = 'rolling'`, with at least one machine kept running).
   `flyctl status` shows the new release, and `/healthz/ready` returns 200.
   Deploy with the normal command so the `[release]` command runs; an image-only
   rollout that bypasses the release command applies no migration, and a
   behind-database boot now fails loudly instead of migrating at boot.

5. **Verify** with the shared checks in
   [Verify after the rollout](#verify-after-the-rollout-all-shapes). On Fly,
   `flyctl status` gives the app URL, and `flyctl logs` shows the boot lines.

6. **Leave the drain** if you entered it.

7. **If the release fails**, follow
   [the abort state](#the-exact-abort-state-for-a-failed-migration).
   A failed release command stops the deploy before machines roll, so the
   previous machines continue to run and the database is at K. Fix forward with a
   new deploy, or restore the out-of-band dump. The boot entrypoint does not
   migrate at all, so it is not a recovery path for a failed release.

## Railway

A Railway deployment of the backend container image
(`ghcr.io/farnalabs/farna-control/backend`) runs `backend/entrypoint.sh` with
managed Postgres and Redis, configured through the Railway dashboard with the
same environment variables (see
[Option B of the deployment journey](../deployment-journey.md#option-b-railway)).
It has no separate release stage, so migrations run through that boot
entrypoint rather than a Fly-style release command. Railway's boot has
`FARNA_CONTROL_SNAPSHOT_DIR` unset (no durable snapshot directory), so the same
shared gate runs before `alembic upgrade heads`: a pending migration fails the
deploy before migrating unless `FARNA_CONTROL_UPGRADE_BACKUP_ACK` names the
backup reference, this target release and a backup completion time at most 24
hours old.

The all-in-one image (`ghcr.io/farnalabs/farna-control`) runs
`deploy/supervisor/entrypoint.sh` instead; with `FARNA_CONTROL_SNAPSHOT_DIR`
unset it calls the same shared gate before `alembic upgrade heads`. Set the
acknowledgement in the container environment and restart the container.

Follow the shared steps and run the preflight, then before a schema-changing
deploy:

1. Take an out-of-band backup with the commands in [Fly](#fly) step 2, using
   Railway's database connection details (or `pg_dump "$DATABASE_ADMIN_URL"`
   directly against the Railway Postgres URL). A provider-managed Railway
   Postgres backup is also a valid recovery point; record the newest DONE
   backup's id as the backup reference and its completion time in UTC as
   `backed_up_at`.
2. Set the acknowledgement in the Railway service **Variables**:
   `FARNA_CONTROL_UPGRADE_BACKUP_ACK` =
   `backup=<backup-reference>;release=<target-version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>`.
   The gate error on a missed or stale value prints the exact `release` for the
   target image. An acknowledgement from an earlier schema-changing release or
   naming a backup older than 24 hours is rejected as stale; update it for each
   schema-changing deploy.
3. Redeploy. Expected: the boot log shows `backup acknowledgement accepted`
   before `alembic upgrade heads`, or `acknowledgement not required` when the
   database is fresh or at head, or `SKIP MIGRATION` when the database is ahead
   of this image.

## Related pages

- [Upgrade process](../upgrade-process.md): expand and contract, the stop record,
  the preflight, and the shape notes.
- [Backup and restore](backup.md): the snapshot formats and the restore tools.
- [Installed-version upgrade rehearsal](upgrade-rehearsal.md): the observed
  single-release cutover (recorded before ADR 072 replaced the boot refusal).
- [Coexistence rehearsal](coexistence-rehearsal.md): the observed two-release
  window and its ranked blockers.
- [Deployment drain](../product-map/infra/deployment-drain.md): the shipped
  behaviour and its known gaps.
