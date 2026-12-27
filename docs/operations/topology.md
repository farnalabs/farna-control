# Deployment topology and concurrency

Higher-availability and multi-host topologies are deferred design work (PKG-10)
and are not a Beta or v1 supported topology. The Beta proven shape is Linux
amd64, Docker Engine, Compose v2, one host, one runner. This page records the
Helm chart's replica and per-loop concurrency design evidence, not a support
claim; see [Deferred topologies](../product-map/infra/deferred-topologies.md).

This page records the Helm chart's replica settings, rollout mechanics and
per-loop concurrency design evidence for deferred topology work (PKG-10), not a
Beta or v1 supported topology: how many pods each workload runs, how it rolls,
and the per-loop guarantees behind the FAR-3338 decision to run **two
`saq-system` pods** (replacing the `Recreate` singleton).

## Topology matrix (Helm chart defaults)

| Workload | Replicas | Strategy | PDB | Main concurrent safety |
|---|---|---|---|---|
| `backend` | 2 | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` | renders at >= 2 (`minAvailable 1`) | Stateless API; shared evidence Secret; boot guards/seeds idempotent; in-process loops guarded (below) |
| `frontend` | 1 | RollingUpdate | omitted at 1 | Static SPA |
| `saq-runner` | 1 | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` | omitted at 1 | SAQ atomic dequeue + at-most-once run claim (`claim_run_async`); scale the runner for capacity. A worker-heartbeat readiness probe (`GET /healthz/worker` on 8082) makes Ready mean the pod's SAQ worker exists in Redis, and the outgoing worker refreshes its heartbeat until it exits (FAR-3492) |
| `saq-system` | 2 | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` | renders at >= 2 (`minAvailable 1`) | Every system cron is `unique=True` (fleet-wide `cron:<qualname>` key), `dispatcher_reconcile` takes a Redis lease, startup reconcile preserves active/queued/due/retry jobs and atomically refreshes a stale schedule (FAR-3338); the same worker-heartbeat readiness probe gates replacement |

`saq-runner` and `saq-system` serve `GET /healthz/worker` on a dedicated
`http-worker` container port (8082) when `FARNA_CONTROL_WORKER_READY_PORT` is
set (the Helm chart sets it; Fly keeps its own worker-health endpoint and the
other shapes leave it unset). It answers 200 only while this pod's own
`saq:{queue}:stats` heartbeat entry is live in Redis and the worker is not
shutting down; the handler fails closed (503) when the check cannot read Redis.
Both workers also refresh their SAQ heartbeat every 10s (TTL 90s) for their
whole lifetime including the drain, in every deployment shape (Helm, Fly,
compose and the native launcher), so the outgoing worker stays visible until it
exits. `maxSurge 1` / `maxUnavailable 0` plus this probe keep the old worker
until the replacement's heartbeat is registered, so a graceful worker
replacement does not leave the gating `runs` queue confirmed-empty and
`/healthz/ready` stays 200 (FAR-3492).

`pdb.yaml` already loops over all four workloads and renders a budget per
workload only when that workload's `replicaCount >= 2`; at two replicas
`minAvailable: 1` permits one voluntary disruption (a node drain) while
another pod stays Ready. The Compose and native deployments still run one
`saq-system` process inside supervisord; the chart's default replica count is
design evidence for deferred topology work (PKG-10), not a Beta or v1 supported
topology. The Compose and native defaults do run two `saq-runs` processes
(FAR-3543: the `saq-runner` service scaled to two replicas, or the all-in-one
image's `saq-runs` + `saq-runs-2` supervisord programs), while Helm's
`saq-runner` replicaCount stays 1 because the chart ships no Docker engine by
default and a live result for runner replicas on separate physical machines
remains unproven: the `--mode separate-hosts` harness and its unit tests exist
for two explicit Linux SSH hosts at the same clean checkout revision and tree, but no second
independent Docker host is available
(two runner pods on one host sharing one Docker endpoint are exercised in kind
by `scripts/helm-runner-replicas-test.sh`; two Helm releases on distinct kind
nodes against distinct Docker engines sharing one queue and machine id are
exercised by that script's `--mode distinct-engines` — design evidence only,
not a Beta or v1 supported topology; distinct engines inside one release remain
unsupported).

## Design decision: two system worker pods (FAR-3338, deferred topology design evidence)

The previous chart used `Recreate` for `saq-system`, so a rollout had no
scheduler during replacement and a crash stalled dispatch until Kubernetes
restarted the pod. The default replica count of two is deferred topology design
evidence (PKG-10), not a Beta or v1 supported topology; the per-loop guarantees
below are why concurrent `saq-system` pods are mechanically safe in the
rehearsal:

1. **Every system cron is `unique=True`.** SAQ's `Worker.schedule()` enqueues
   each cron with the fixed key `cron:<function.__qualname__>`; SAQ's enqueue Lua
   script refuses to create a second job while that key is in the `incomplete`
   zset (which includes scheduled, queued, active and retrying jobs). Across two
   workers polling the same queue only one job exists and only one execution
   runs per cron slot. All 27 system crons have `unique=True`
   (`backend/src/farna/core/saq_worker.py:2944`); the unit suite pins the
   invariant (`backend/tests/unit/test_saq_worker.py:143`).
2. **`dispatcher_reconcile` has a Redis single-flight lease.** The cron itself
   is unique-keyed, but the takeover/drain-release nudge enqueues it under a
   different key (`backend/src/farna/core/takeover_redispatch.py:95`). The
   reconcile body acquires the FAR-3149 lease
   (`backend/src/farna/core/cron_helpers.py:882`,
   `backend/src/farna/core/cron_helpers.py:9390`); a contending invocation
   returns `{"status": "skipped", "reason": "in_flight"}` without writing stats.
3. **Startup cron reconciliation never clears an owned job.** A newly started
   replica runs `reconcile_cron_registrations` before `worker.start()`
   (`backend/src/farna/core/saq_worker.py:3437`). The old pipeline blindly deleted
   the hash and removed the job from `incomplete`/`queued`, which deleted the
   dedupe key of a job the peer worker was actively running and let the next
   `schedule()` enqueue a duplicate concurrent execution (reproduced against
   real SAQ). The atomic Lua guard (`backend/src/farna/core/saq_worker.py:394`)
   leaves any job in `active`, `queued`, already due in `incomplete`, or in a
   pending retry state (future `incomplete` score with `attempts >= 1` or a
   stored `scheduled` differing from the score) untouched. Only a stale
   future-scheduled fresh registration is replaced, and it is replaced in the
   same Lua script with the CURRENT expression's job payload and next score —
   so there is no clear-then-re-enqueue window in which a peer still running
   the old expression could re-add the stale schedule.

The loops below that are not independently idempotent rely on invariant 1.
"Unique cron" in the safety column means the loop is single-writer by
construction through SAQ's fleet-wide key dedupe; do not call one of these
functions from a second non-unique path without adding its own guard.

## System loop safety table

| Loop (system queue unless noted) | Concurrent safety | Evidence |
|---|---|---|
| `fire_due_triggers` (scheduler + due scans) | Atomic per-row `next_fire_at` advance (`UPDATE ... RETURNING`), Redis `SET NX EX` catch-up marker; unique cron | `backend/src/farna/core/cron_helpers.py:3688`, `:3698`, `:3818`, `:4102`; `backend/tests/integration/saq/test_fire_due_triggers.py:85`; `backend/tests/integration/saq/test_saq_recovery.py:404` |
| `dispatcher_reconcile` (reconcile, age gate, re-dispatch) | Redis single-flight lease; re-dispatch uses a fresh key suffix and the atomic run claim for at-most-once execution; unique cron | `backend/src/farna/core/cron_helpers.py:882`, `:8994`; `backend/tests/integration/saq/test_dispatcher_reconcile.py:291` |
| `takeover` nudge (alternate `dispatcher_reconcile` invoker) | Enqueues the same reconcile on a 15s dedupe bucket; the lease serialises it against the cron | `backend/src/farna/core/takeover_redispatch.py:95`, `:113`; `backend/tests/integration/saq/test_two_system_workers.py:415` |
| `claim_expiry` | Per-org `pg_try_advisory_xact_lock`; shared with the API process's `ClaimExpiryJob`; idempotent status guards; unique cron | `backend/src/farna/core/hitl_manager/expiry_job.py:52`, `:83`, `:275` |
| `hitl_overdue` | Per-org `pg_try_advisory_xact_lock`; unique cron | `backend/src/farna/core/hitl_manager/overdue_warning.py:96`, `:171` |
| `hitl_deadline_warning` | Per-org `pg_try_advisory_xact_lock` plus per-claim Redis `SET NX EX` fire-once claim; unique cron | `backend/src/farna/core/hitl_manager/deadline_warning.py:206`, `:291`, `:589`; `backend/tests/integration/saq/test_two_system_workers.py:441` |
| `hitl_park_sweep` | Status-guarded `UPDATE runs ... WHERE status = 'awaiting_human'` (idempotent; a parked run no longer matches); unique cron | `backend/src/farna/core/run_admission.py:379`, `:737` |
| `slot_reconciliation` | Per-org transaction with bounded row lock and status/heartbeat-guarded `UPDATE runs`; unique cron | `backend/src/farna/core/run_admission.py:1004`, `:652` |
| `stale_run_recovery` | Status-guarded `UPDATE runs` arms (a terminalised row no longer matches); unique cron | `backend/src/farna/core/pipeline_execution.py:4502`, `:3944` |
| `runner_marker_sweep` (also called inside `dispatcher_reconcile`) | Session-scoped Postgres advisory dedup lock plus CAS-guarded marker updates; safe concurrent | `backend/src/farna/core/runner_capacity.py:144`, `:1258`, `:1706` |
| `runner_workspace_reconcile` | Orphan destroy is idempotent and label-guarded (an already-gone workspace is a no-op); unique cron | `backend/src/farna/core/bundled_runner/runner_reconciler.py:413`, `:257`, `:263` |
| `runner_health_probe` | Per-(org, machine) probe-cache upsert; transition notification assumes one execution per slot; unique cron | `backend/src/farna/core/bundled_runner/health_probe.py:423`, `:479` |
| `cost_probe` | Advisory-locked (`acquire_kv_lock`) probe-state read-modify-write; unique cron (`retries=0`) | `backend/src/farna/core/cost_controller/probe.py:279`, `:414` |
| `health_readiness_alert` | Redis JSON dedup state is read-modify-write and explicitly assumes one execution per slot; unique cron | `backend/src/farna/core/health_alerts.py:18`, `:110`, `:1035`, `:1074`, `:1088` |
| `metrics_dump` | Relies on unique cron single execution: shared jitter offset, watermark and vendor POST have no lease; a concurrent second run would POST the same payload | `backend/src/farna/core/product_analytics/metrics_dump.py:228`, `:309`, `:341`, `:379` |
| `connector_health_checks` | Per-instance `last_health_check_*` update is last-writer-wins; no cross-instance mutation; unique cron | `backend/src/farna/core/connector_hub/health_sweep.py:198`, `:284` |
| `analytics_facts_maintenance` | Idempotent anti-join inserts and `ON CONFLICT DO NOTHING`; in-memory reconcile-alert cooldown is process-local but relies on unique cron | `backend/src/farna/core/analytics/maintenance.py:86`, `:226`, `:469`, `:683` |
| `journey_reconcile` | Bounded, idempotent (a reconciled ref is no longer drift); unique cron | `backend/src/farna/core/lifecycle_map/reconcile.py:602` |
| `decision_record_reconcile` | Read-only corruption detection; unique cron | `backend/src/farna/core/check_engine/decision_reconcile.py:113` |
| `check_missed_fire_alerts_cron` | Per-trigger Redis `SET NX EX` cooldown; multi-machine safe even concurrent | `backend/src/farna/core/error_tracking/__init__.py:951`, `:1064` |
| `retention_cleanup` | Relies on unique cron single execution for its audit pre-image; batch deletes are idempotent and checkpoint/artifact cleanup is best-effort | `backend/src/farna/core/saq_worker.py:1584`; `backend/src/farna/db/crud/run.py:5651` |
| `webhook_dedup_cleanup`, `expired_webhook_dedup_purge`, `trigger_events_cleanup` | Bounded select-then-delete batches; idempotent; unique cron (the dedup-hash purge also honours the shared advisory-locked helper) | `backend/src/farna/core/cleanup_jobs/webhook_dedup_cleanup.py:23`; `backend/src/farna/core/cleanup_jobs/trigger_events_cleanup.py:40`; `backend/src/farna/core/saq_worker.py:1750`, `:1784`, `:1826` |
| `run_kill_switch_drill` | Appends one system audit fact per invocation; relies on unique cron for once-per-day | `backend/src/farna/core/guardrails/kill_switch_drill.py:172`, `:182` |
| `legacy_agent_return_sweep` | Read-only scan; unique cron | `backend/src/farna/core/cron_helpers.py:12497` |
| `memory_monitor_cron` | Per-process `/proc` capture and advisory log; unique cron picks one host per slot; no shared mutation | `backend/src/farna/core/worker_memory.py:163` |
| `demo_daily_refresh` | Idempotent demo seed convergence; unique cron | `backend/src/farna/core/saq_worker.py:1423`; `backend/src/farna/db/seed_demo.py:2684`, `:3405` |
| `reconcile_cron_registrations` (startup, not a cron) | Atomic Lua guard skips `active`, `queued`, already-due and pending-retry jobs; a stale future-scheduled registration is atomically replaced with the current expression's payload and next score | `backend/src/farna/core/saq_worker.py:394`, `:448`; `backend/tests/integration/saq/test_cron_reconcile.py:104`, `:142`, `:191` |
| `_set_duplicate_terminal_cooldown` (startup task) | Writes the same `system_config` cooldown timestamp; idempotent last-writer-wins | `backend/src/farna/core/cost_controller/probe.py:472`; `backend/src/farna/core/saq_worker.py:3392` |
| SAQ worker upkeep (`schedule`, `sweep`, `worker_info`, `abort`) | `queue.schedule` and `queue.sweep` take short Redis locks; per-worker stats keys; each worker aborts only its own job tasks | SAQ 0.26.5 `saq/queue/redis.py`; `backend/tests/integration/saq/test_two_system_workers.py:196` |
| Worker-liveness watchdog (API process, both backend replicas) | Multi-machine safe: alert edge `SET NX`, recovery edge `GETDEL` on shared Redis state | `backend/src/farna/core/watchdog/worker_liveness.py:246`, `:274`, `:714` |
| In-process `_run_retention_loop` (API process) | Runs per backend replica already; batch delete idempotent; no audit record (the system cron owns the audit record) | `backend/src/farna/api/main.py:989`, `:1260` |

## Design evidence for the default replica count

The chart-level test (`scripts/helm-lifecycle-test.sh`, kind) rolls `saq-system`
1 -> 2 alongside the backend and asserts two Ready `saq-system` pods and a
`saq-system` PDB that permits a drain. It uses stub images, so it proves the
chart and rollout mechanics only.

The concurrency proof uses a real Redis and real SAQ workers in
`backend/tests/integration/saq/test_two_system_workers.py`:

- `test_unique_cron_fires_once_across_two_workers` — two workers schedule and
  poll one queue; a `unique=True` cron has one incomplete registration, one
  queued job, and executes once.
- `test_boot_reconcile_does_not_duplicate_active_cron` — a second replica boots
  (real `reconcile_cron_registrations` + `schedule`) while the peer is executing
  a unique cron; the active registration stays intact, a duplicate enqueue under
  the same key is refused, and no second execution starts.
- `test_boot_reconcile_preserves_pending_retry_cron` — a second replica boots
  while the peer's unique cron is waiting on a SAQ retry (future `incomplete`
  score, `attempts >= 1`); the retry registration and stored job stay intact.
- `test_boot_reconcile_refreshes_changed_cron_expression_atomically` — a changed
  cron expression replaces the stale future schedule in one atomic step and a
  peer still running the old expression cannot re-add it on its next
  `schedule()` tick.
- `test_shared_queue_job_is_executed_once_by_two_workers` — eight jobs enqueued
  once are each executed exactly once by the two workers.
- `test_dispatcher_reconcile_lease_single_flight_across_clients` — two clients
  racing the reconcile lease yield exactly one holder; a foreign token cannot
  release it.
- `test_notification_claim_is_once_only_across_clients` — two clients racing the
  HITL deadline-warning `SET NX EX` claim yield exactly one sender.

These complement the per-loop concurrency integration tests:
`test_fire_due_triggers.py:85`, `test_saq_recovery.py:404`,
`test_dispatcher_reconcile.py:291`, and the boot-reconcile cases in
`test_cron_reconcile.py`. They do not exercise every loop's database side
effects on a live cluster; those rely on the guards and unique-key invariant in
the table above.

## Changing this topology

- Adding a system cron: it must be `unique=True`; the unit suite fails
  otherwise. If the loop has a non-unique alternate invoker (like the reconcile
  nudge), add a Redis single-flight lease like the dispatcher's.
- Running a system cron function from a new path: that path bypasses the
  unique-key dedupe, so the loop needs an explicit concurrency guard.
- Changing `saqSystem.replicaCount`: the default replica count of two is
  deferred topology design evidence (PKG-10), not a Beta or v1 supported
  topology; keep `maxSurge 1` / `maxUnavailable 0` and leave the PDB
  conditional at >= 2.
