# Failure-injection rehearsal (Kubernetes reference topology)

Higher-availability and multi-host topologies are deferred design work (PKG-10)
and are not a Beta or v1 supported topology; this rehearsal is design evidence
only, not a support claim.

FAR-3140. This rehearsal measures what the Kubernetes reference topology does
under the failure cases a deferred higher-availability topology depends on. It
is executable and repeatable: `deploy/kind/failure_injection_rehearsal.py` creates a throwaway
kind cluster, installs the Helm chart with its default backend pod count,
PodDisruptionBudget, per-workload grace periods and single migration Job, seeds
real state through the REST API, injects the failures, and writes a
machine-readable `matrix.json`, a human `report.txt`, the redacted command
transcript and the in-cluster request-loop logs.

The weekly workflow `.github/workflows/failure-injection-rehearsal.yml` runs it
and uploads the evidence artifact. The workflow is not a per-PR gate; it is the
measurement that backs the published RTO/RPO numbers below and is refreshed
whenever the chart or worker shutdown path changes.

## Reference topology

The rehearsal runs the chart's default multi-replica design shape on a two-node kind cluster (design evidence, not a Beta or v1 supported topology):

| Component | Shape in this rehearsal |
|---|---|
| Cluster | kind two-node cluster (control-plane + worker), both schedulable |
| Backend | chart default `backend.replicaCount: 2`, `maxSurge: 1`, `maxUnavailable: 0`, preStop `sleep 10`, `terminationGracePeriodSeconds: 60`, preferred pod anti-affinity across nodes (the soft setting survives a drain, unlike required anti-affinity) |
| Frontend | chart default single replica, preStop `sleep 5`, `terminationGracePeriodSeconds: 30` |
| SAQ workers | this fixture sizes `saq-runner` and `saq-system` to one replica each (`terminationGracePeriodSeconds: 180`); the chart defaults are two `saq-system` replicas. Both carry the FAR-3492 worker-heartbeat readiness probe (`/healthz/worker` on 8082) and `maxSurge: 1` / `maxUnavailable: 0` |
| PodDisruptionBudget | rendered by the chart for the two-replica backend (`minAvailable: 1`); absent for one-replica workloads |
| Migration | chart pre-install/pre-upgrade hook Job (`bootstrap_role`, `alembic upgrade heads`) as the sole migrator; `FARNA_CONTROL_SKIP_BOOT_MIGRATION=1` on every workload |
| Postgres / Redis | in-cluster `postgres:16-alpine` and `redis:8-alpine` fixture pods (single instance each, no persistence volume for Redis), pinned to one node so a node drain does not evict the dependencies. **The chart ships neither; this is a rehearsal fixture, not a production database topology** |
| Application images | the current backend and frontend images built from the checkout (or explicit local images recorded in `matrix.json`); the previous published release image (default tag `v0.4.10`) is used only as the migration case's FROM release |
| In-flight work | a real pipeline with a REST connector node bound to an in-cluster slow HTTP service (45-second response) executing in the SAQ runs worker |
| Request loop | an in-cluster client pod issuing `GET /api/v1/deployment` and `GET /healthz/ready` continuously against the backend Service; a separate request loop runs during the node-drain and dependency cases |

The fixture pins Postgres, Redis, the slow stub and the request-loop client to
the node that is not drained. That is a fixture choice so the node-drain case
measures the application, not a co-located single-instance database. In a real
deployment Postgres and Redis are customer-operated external services.

## Injections (exactly what is done)

1. **backend-pod-kill.** Force-delete one of the two backend pods while the
   request loop runs and the PDB is in place:
   `kubectl delete pod <victim> --grace-period=0 --force --wait=false`
   (the container receives SIGKILL mid-request; the ReplicaSet replaces it).
2. **worker-graceful-stop.** Trigger a run whose connector node is executing a
   45-second HTTP request in the `saq-runner` worker, then
   `kubectl delete pod <saq-runner> --wait=false`: the kubelet sends SIGTERM
   and the worker follows its bounded shutdown path (30s SAQ grace, 60s
   cancellation hard deadline, worker handback).
3. **worker-hard-kill.** Trigger the same in-flight slow run, then
   `kubectl delete pod <saq-runner> --grace-period=0 --force --wait=false`:
   SIGKILL, so no shutdown hook or handback runs.
4. **node-drain.** With the backend PDB rendered and a request loop running,
   `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --timeout=240s`
   then `kubectl uncordon <node>`. The drained node hosts an application
   replica and not the dependency fixture.
5. **postgres-restart (not a failover).** Execute `kill -QUIT 1` inside the
   single Postgres pod: SIGQUIT triggers the postmaster's immediate
   shutdown/crash (a PID-namespace init ignores SIGKILL from inside its own
   namespace); the kubelet restarts the container in the same pod, preserving
   its emptyDir data volume. There is no standby and no promotion. This
   measures a single-instance process crash and restart.
6. **redis-restart (not a failover).** Execute `kill -TERM 1` inside the single
   Redis pod (`redis-server --save "" --appendonly no`, no persistence volume):
   SIGTERM is handled by Redis (a PID-namespace init ignores SIGKILL from inside
   its namespace) and the process restarts with an empty dataset. There is no
   Sentinel/Cluster and no failover. This measures the application against a
   volatile Redis restart.
7. **migration-db-failure.** Install the previous published release through the
   chart, seed a pipeline and probe row, hold `ACCESS SHARE` on `pipelines`
   (compatible with the pre-upgrade `pg_dump` snapshot, blocking the migration's
   `ALTER TABLE`), and run `helm upgrade` to the current backend image so the
   chart's pre-upgrade migration Job snapshots, then its Alembic step is
   genuinely in flight and blocked on the lock.
   Then repeatedly `kill -QUIT 1` the migration release's single Postgres pod
   until the Job fails. Restore Postgres, record the schema state and whether
   the old release serves, then run `helm upgrade` again (fix-forward). This
   uses the chart's real `alembic upgrade heads` Job; the Job is kept after
   failure (`hookDeletePolicy: before-hook-creation`) so its state can be read,
   which is the only chart value overridden in this case. The chart's migration
   Job now takes its pre-upgrade snapshot on the separate `migration.snapshot.*`
   PVC before Alembic (FAR-2675); the recorded run below predates that change.

## Contract boundary

**Inside the documented contract.**

- Committed Postgres state (a run row and its terminal status, HITL review
  decisions, durable `run_events`, audit rows) that committed before a failure
  is never lost or rewritten by the failure.
- A graceful worker stop (SIGTERM on the SAQ runs worker, as the Helm pod
  termination sends) hands in-flight runs back within the 90s shutdown ceiling
  (30s SAQ grace + 60s cancellation hard deadline, including the handback write). A
  run that is safe to requeue (idempotent graph and a retry policy that permits
  it) is reset to pending and re-executed, so the interrupted node may run
  again. Committed run state must be completed exactly once. An external write
  whose delivery was ambiguous when the executor was cancelled may re-fire
  under the connector's documented fail_open `on_unknown` mode (possible
  duplicate); a connector or graph that opted into suppression (idempotency
  header, fail_closed, or a retry policy that forbids re-execution) must not
  duplicate it. A graceful worker replacement keeps the runs queue's SAQ worker
  heartbeat continuous: a replacement saq-runner pod is Ready only once its own
  heartbeat is registered in Redis, the outgoing worker refreshes its heartbeat
  until it exits, and `maxSurge 1` / `maxUnavailable 0` keeps the old worker
  until then, so `/healthz/ready` does not return 503 for the `saq_workers`
  runs queue during the replacement.
- In this deferred topology rehearsal (design evidence only, PKG-10, not a Beta
  or v1 supported topology), a graceful backend pod replacement or node drain
  with two backend pods, the chart's PodDisruptionBudget (`minAvailable: 1`),
  `maxSurge: 1` / `maxUnavailable: 0`, preStop and termination grace is
  expected to leave at least one backend pod Ready with zero server 5xx, zero
  readiness 503/timeouts and zero client-visible transport errors. A newly Ready backend pod serves its first
  request within the 5s client timeout: the one-time API contract index
  (OpenAPI schema + closed-query-parameter map) is built before readiness
  reports Ready, never on the event loop during the first request. The
  exception is a request already in flight to a pod that is hard-killed
  (SIGKILL): that connection may reset, the Service must serve subsequent
  requests from a ready replica, the server must not return 5xx, and no
  committed state may be lost.
- A database failure during a migration leaves the schema at the last committed
  revision K: the migration chain is one transaction (unless an explicitly
  annotated autocommit migration is in the chain). The previous release
  continues operating once the database is available, and fix-forward (a new `helm
  upgrade`) applies the chain from K. The database roles and migrations remain
  owned by the chart's single migration Job.

**Outside the documented contract** (expected degradation; the customer must
operate the infrastructure that removes it).

- A single-instance Postgres restart is not a failover. A recovery target
  requires customer-operated PostgreSQL with standby promotion and durable
  storage. The chart ships no Postgres; its snapshot PVC is cluster-local and
  is not a failover or off-cluster backup.
- A single-instance Redis restart without persistence loses volatile queue,
  rate-limit and coordination keys. Committed run state remains in Postgres and
  dispatcher reconcile re-dispatches pending rows. Queue durability requires
  customer-operated Redis persistence (Sentinel/Cluster/AOF).
- A hard kill (SIGKILL) of a worker bypasses the graceful handback. Its
  documented backstop is the stale-heartbeat recovery path
  (`2 x SAQ_JOB_HEARTBEAT = 600s`) plus the reconcile window (60s) and the
  re-execution of the run.
- The Helm migration Job takes a pre-upgrade snapshot on the separate
  `migration.snapshot.*` PVC before Alembic (FAR-2675). After data corruption
  or a destructive migration, the controller-managed recovery is to stop
  writers, restore that snapshot with a one-off restore pod, then `helm
  rollback`; `helm rollback` reverts Kubernetes objects only and never data. An
  out-of-band `pg_dump` / `farna-control backup` is still needed for cluster
  loss.

**Defect boundary.** A defect is any observation that breaches the
inside-the-contract statements: a committed run/review/event/audit row lost; a
completed external side effect duplicated; a run stranded with no recovery
path or recovered with a misattributed error code; a server 5xx while a ready
replica exists; a node drain blocked by the PDB while a healthy replica could
serve; a partial schema revision after a failed migration; the application
failing to become ready after its dependency is restored.

A case whose verdict is `OUTSIDE-CONTRACT` is an expected limitation and a
finding to publish, not a failed gate. A case whose verdict is `DEFECT` is a
breach of the boundary above and is reported as a finding against the product.

## Observed results

### FAR-3492 targeted re-run (2026-12-22)

The two findings from the recorded full run below (the node-drain timeout and
the worker-replacement readiness flap) were reproduced with a controlled
request loop and per-pod/log/endpoint timeline sampling, classified as product
defects, and fixed. The affected cases were re-run on the branch with
`--cases node-drain,worker-graceful-stop` (chart at the branch; backend image
built from the branch); both exited 0 with `completed: true`, `findings: []`
and teardown `deleted`:

| Case | Before (2026-12-19/22 baseline) | After (FAR-3492 fix) |
|---|---|---|
| node-drain | 1 primary 5s timeout + 1 readiness 5s timeout / 1566 samples, 0 5xx, 0 ready 503; drain 33.3s; replacement backend Ready at +51.2s, timeout request began +51.3s; workloads recovered 62.1s — **DEFECT** | 1804/1804 primary 200 and 1804/1804 readiness 200, 0 transport errors, 0 5xx, 0 ready 503 (0 slow responses); drain 33.3s; replacement backend Ready at +70.9s; workloads recovered 83.4s — **INSIDE-CONTRACT** |
| worker-graceful-stop | replacement saq-runner pod Ready at +1.3s after delete (container running; heartbeat not yet registered); recorded run fi-evidence5 saw 56 readiness 503 samples (503 window 8.7s of a 16.7s last-error span); baseline-1 saw 0 flaps because the old worker's 89s heartbeat phase happened to cover the gap | replacement saq-runner Ready at +21.6s (only after its heartbeat registered), old worker terminated at +32.4s; 309/309 primary 200 and 309/309 readiness 200, 0 transport errors, 0 5xx, 0 ready 503; handback 30.9s, run complete 142.2s — **INSIDE-CONTRACT** |

Mechanism evidence (baseline run, old chart/image):

- **node-drain.** The drained backend pod's endpoint was removed at +0.56s and
  its container finished at +14.98s; the timeout was NOT a terminating-pod or
  connection-draining failure. The replacement backend pod became Ready at
  +51.19s; the timed-out `GET /api/v1/deployment` started at +51.34s (0.15s
  later) and the next readiness probe also timed out (both responses
  `phase=response` on an established connection, 5.0s client timeout). Pod
  logs with timestamps show the newly Ready pod served its first API request
  only after a ~10.4s stall, then served every later request fast. Root cause:
  `StrictQueryParameterMiddleware` / the auth-order guard builds the full
  OpenAPI document and closed-query-parameter index lazily on the first
  `/api/v1/...` request (`_contracts_for(app)` -> `app.openapi()`), a
  synchronous 8-18s CPU build on the event loop. The same cold build caused
  the warm-up timeouts before the injection and the post-drain timeout when
  the node's replacement backend pod first received traffic. Fix: readiness
  builds that one-time contract index in a worker thread before reporting
  Ready; on the after run the replacement pod is Ready only after the build
  (+70.9s) and its first client request succeeds with no timeout.
- **worker replacement.** With the old chart, the replacement saq-runner pod
  had no readiness probe, so Kubernetes marked it Ready as soon as its
  container started at +1.3s; the old worker stops refreshing its SAQ
  `worker_info` heartbeat on SIGTERM and that entry can expire at any point
  1-90s later (its 89s refresh cadence), so when the heartbeat expired before
  the replacement registered, the gating `runs` queue read confirmed-empty for
  four probes and `/healthz/ready` returned 503 (56 samples; the client's
  `ready_5xx` count). Fix: `saq-runner` and `saq-system` serve an opt-in
  worker readiness endpoint (`GET /healthz/worker` on 8082, enabled by
  `FARNA_CONTROL_WORKER_READY_PORT`) that returns 200 only once this worker's
  SAQ heartbeat exists in Redis (503 while starting/draining or when the
  check cannot read Redis), the chart probes it and rolls with `maxSurge 1` /
  `maxUnavailable 0`, and the worker refreshes its heartbeat every 10s until
  it exits (so the outgoing worker stays visible through its drain). On the
  after run the replacement pod was Ready only at +21.6s after its heartbeat
  registered and `/healthz/ready` was 200 throughout (309/309).

Harness measurement changes: richer client diagnostics (`ERR ... phase=connect|response`),
readiness 503 bodies, timestamped Kubernetes pod/endpoint timeline sampling,
backend pod logs, `--cases` and `--chart-dir` for targeted before/after runs.
Readiness 503 and readiness transport errors are now defects in both the
node-drain and worker-graceful-stop verdicts.

### Recorded full run (2026-12-19, before FAR-3492)

Recorded run: 2026-12-19 on `dev-1` (Linux 6.8, kind), chart
`deploy/helm/farna-control` at the checkout, cluster `farna-fi-23942ed1`
(deleted after the run, teardown verified). Images: backend
`farna-coexistence/backend:head-709b28f` (digest `sha256:8cf584de19c2a746b86dfa432508a1d6b8852ad01da3418d16a513860213ae75`,
the checkout's backend source), frontend
`farna-coexistence/frontend:head-709b28f`, previous release
`ghcr.io/farnalabs/farna-control/backend:v0.4.10` (and frontend `v0.4.10`) for
the migration case, deps `postgres:16-alpine` and `redis:8-alpine`. The
harness exited `0` with `completed: true`; total elapsed 1996.4s. The full
machine-readable record is `matrix.json` in the run artifact; the table below
is rendered from it.

| Case | Verdict | First success after injection | Steady / recovery | HTTP 5xx | Transport failures | Lost / duplicated committed work | RTO | RPO |
|---|---|---|---|---|---|---|---|---|
| backend-pod-kill | INSIDE-CONTRACT | 0.001s | 51.1s (2 ready replicas) | 0 | 0 | 0 / 0 | 0.001s to service; 51.1s steady | 0 committed items lost |
| node-drain | DEFECT | 0.153s | 181.8s (all workloads ready) | 0 | 1 (5s timeout) | 0 / 0 | 0.153s service; 181.8s steady | 0 committed items lost |
| worker-graceful-stop | INSIDE-CONTRACT | 0.039s | handback 31.2s; run complete 138.2s | 0 | 0 | 0 / 0 | handback 31.2s; completion 138.2s | 0 committed runs lost |
| worker-hard-kill | OUTSIDE-CONTRACT | 0.097s | 571.7s (run terminal-failed) | 0 | 0 | 0 committed / 0 completed; 1 in-flight run failed | 571.7s to terminal | 0 committed rows; 1 in-flight run not completed |
| postgres-restart | OUTSIDE-CONTRACT | 0.046s | 10.6s (readiness restored) | 0 | 1 | 0 / 0 | 10.2s | 0 committed rows lost |
| redis-restart | OUTSIDE-CONTRACT | 0.025s | 85.3s (readiness restored) | 0 | 16 (Service refused) | 0 / 0 | 85.3s | 0 committed rows lost; volatile Redis keys 48 -> 30 |
| migration-db-failure | INSIDE-CONTRACT | 0.095s (pre-failure); none after outage in 60s window | 247.8s (fix-forward complete) | 0 | 12 | 0 / 0 | DB restored 49.1s; old release verified serving; fix-forward complete 247.8s | 0 committed rows lost; no chart snapshot at run time |

### backend-pod-kill - INSIDE-CONTRACT

Force-deleted backend pod `fi-farna-control-backend-f7769c7b-dlwx6` (one of two
backend pods, on the control-plane node; the other was on the worker node) while
the client loop ran 223 requests. PDB `fi-farna-control-backend` was present
with `minAvailable: 1` and `disruptionsAllowed: 1`. Result: 223/223 requests
returned HTTP 200 on both primary and readiness; zero 5xx and zero transport
failures; the deployment returned to 2 ready replicas in 51.1s (the new pod
cold-starts in the same shape; the Service was served throughout by the
surviving replica). Seeded pipeline and completed run verified intact.

### node-drain - DEFECT (2026-12-19 historical; fixed and re-verified by FAR-3492)

Drained `farna-fi-23942ed1-worker` (the node hosting the second backend
replica, the frontend and the SAQ workers (runs and system); Postgres and Redis
were pinned to the control-plane node). PDB before and after: `minAvailable: 1`,
`disruptionsAllowed: 1`; `kubectl drain` returned 0 after 181.2s and the node
was uncordoned; all workloads returned ready at 181.8s. The request loop made
1377 primary/readiness samples: 1376 primary HTTP 200 and exactly **one primary
transport timeout** at +41.5s (`GET /api/v1/deployment` timed out; the readiness
probe in the same iteration returned 200); the next successful primary request
was at +46.6s. Zero HTTP 5xx. The same single timeout reproduced in every run
of the harness. A single request failing with no server 5xx during a graceful
drain breaches the zero-client-visible-transport-error boundary; it is a
finding (the mechanism is not proven - a terminating-pod/endpoint race or
reschedule contention during the 182s drain are candidates).

### worker-graceful-stop - INSIDE-CONTRACT

Deleted the `saq-runner` pod gracefully (SIGTERM) while run
`07136799-2ad7-463a-8675-3e0359854a5c` was executing the slow connector call
(45s response). The run transitioned: `running` -> `pending` with
`error_code: harness.worker_lost` at **31.2s** (inside the 90s shutdown
ceiling), was claimed again at 91.2s, and reached `complete` at **138.2s**.
Client loop: 260/260 HTTP 200 on primary and readiness (0 5xx, 0 transport
failures). Work evidence: 1 interrupted node execution and 1 completed
execution; the slow stub logged 2 `DONE` requests (the interrupted write's
server-side work completed after the executor was cancelled, and the requeued
attempt re-delivered it under the connector's default `on_unknown: fail_open`).
That duplicate delivery is the documented ambiguous-write exposure; committed
run state completed exactly once. Seeded state intact.

### worker-hard-kill - OUTSIDE-CONTRACT

This rehearsal measurement predates FAR-1626. Current code records the same
terminal loss as `harness.worker_lost` and applies the pipeline's
`lost_run_policy` (`fail` by default, or a bounded `requeue`).

Force-deleted the `saq-runner` pod (SIGKILL, no handback) while run
`3e9f19da-0a6e-4857-9e58-9360bed610b4` was executing the slow connector call.
The run stayed `running` after the kill and was terminal-failed at **571.7s**
by slot reconciliation with `error_code: harness.heartbeat_stale` and detail:
`Slot reconciliation: node started (dispatch_phase=first_node_dispatched) but
its executor stopped heartbeating past the dead-heartbeat bound; run
terminal-failed without re-dispatch (a started node may already have executed
side effects — FAR-1649; FAR-2005).` It was not re-executed. Client loop:
276/276 HTTP 200 (0 5xx, 0 transport failures). Work evidence: 1 interrupted
node execution, 0 completed node executions, the slow stub logged 1 `DONE`
(the server finished the single request after the worker died), no duplicated
completed side effect, no committed state lost. This is outside the graceful
handback contract; recovery stayed inside the documented 660s stale-heartbeat
backstop (`2 x SAQ_JOB_HEARTBEAT` 600s + 60s reconcile). The in-flight run did
not complete: it is a recorded terminal failure, not silently lost state.

### postgres-restart - OUTSIDE-CONTRACT (single-instance restart, not failover)

Sent `kill -QUIT 1` to the single Postgres postmaster (SIGQUIT immediate
shutdown/crash; a PID-namespace init ignores SIGKILL from inside its own
namespace). The kubelet restarted the container in the same pod, preserving the
emptyDir data volume. Container restart count went 0 -> 1; Postgres answered
`SELECT 1` again at **3.9s**; backend readiness returned 200 at **10.6s** (the
client's first successful request after the last failure at **10.2s**).
Client loop: 313 requests, 312 HTTP 200, 1 transport failure, 0 HTTP 5xx; seeded
pipeline and completed run verified intact (0 committed rows lost). No standby
was promoted and no failover was exercised; a recovery target depends on
customer-operated PostgreSQL, not on this restart figure.

### redis-restart - OUTSIDE-CONTRACT (single-instance restart, not failover)

Sent `kill -TERM 1` to Redis (`redis-server --save "" --appendonly no`, no
persistence volume). Redis answered PING again at **3.9s**; however backend
readiness returned HTTP 503 for a sustained period and the Service endpoints
were removed: the client loop saw 16 transport failures (connection refused
from +29.3s onward) and 163 readiness 503 samples; no HTTP 5xx. Readiness
restored at **85.3s**. Volatile Redis keys fell from 48 to 30 after the
restart; committed Postgres state was intact (0 rows lost). A run triggered
after recovery completed normally (`b5b7c453-...`, status complete). RTO
published as the observed readiness-restored time (85.3s); queue durability
requires customer-operated Redis persistence.

**FAR-3491 (2026-12-22): the row above predates the readiness fix.** The
rehearsal now accepts `--cases redis-restart` and samples, during the case,
per-replica readiness bodies (which sub-checks are `unavailable`/`degraded`),
Service endpoints, live SAQ worker stats keys and the request loop
(`redis-restart-timeline.json`). The targeted redis-restart case was re-run
before and after the fix on the same two-pod topology, waiting past the
120s backend boot grace so the steady state is measured:

| Metric | Before (`origin/main`) | After (FAR-3491) |
|---|---|---|
| Redis restored | 3.862s | 1.72s |
| Readiness HTTP 503 samples | 201 (request loop) | 0 |
| Service endpoints | 2 -> 0 at 27.2s -> 2 at 52.7s | 2 throughout |
| Client connection errors | 13 | 0 |
| HTTP 5xx | 0 | 0 |
| Readiness 200 restored | 52.0s | n/a — never left 200 (first 200 after injection 0.01s) |
| Checks `unavailable` | `saq_workers` (0.5-39.3s), `dispatcher_reconcile` (0.5-47.3s) | none |

Sampler caveat: the timeline sampler polls each backend pod's `/healthz/ready`
about once per second while the case runs. Like the kubelet and the
request-loop client that is a readiness consumer as well as an observer: each
call evaluates readiness and advances the per-process consecutive-probe
counters, so the observed escalation onset is partly a function of total probe
cadence in both runs.

The baseline timeline shows both causes of the long recovery: the SAQ
`worker_info` heartbeat key and the `dispatcher_reconcile` stats key are
volatile and were wiped by the restart, so readiness stayed gated until the
workers re-registered (up to the 89s `worker_info` timer phase; 39.3s in this
run) and the system-cron reconcile tick rewrote its key (up to 60s; 47.3s in
this run), after which the kubelet restored endpoints at ~52.7s. The original
full run's 85.3s was the same heartbeat phase dominating.

The fix (documented under "Readiness during a Redis outage and restart" in
`docs/operations/upgrade-runbook.md`) classifies a Redis read failure as
undeterminable (`degraded` and never advancing the confirmed-empty probe
counter; it escalates to `unavailable` only once the store outage has been
sustained for 300s, keeping the ADR 043 bounded fail-open), keeps
confirmed-empty gating, and adds a 240s store-restart grace keyed on Redis's
own uptime so an empty/missing liveness key after a restart is degraded
(non-gating) rather than confirmed-empty/never-run. A brief Redis
restart no longer removes any Service endpoint. Volatile Redis keys still reset
(45 keys before; 0-30 sampled after) and the customer still operates Redis persistence for queue
durability.

### migration-db-failure - INSIDE-CONTRACT

With `ACCESS EXCLUSIVE` held on `pipelines` (the recorded run predates the chart snapshot and the lock-mode change), started `helm upgrade` to the
current backend image from the previous release's database revision
`0378_hitl_claims_pending_expiry_redrive`, confirmed the chart's pre-upgrade
migration Job was blocked on the lock, then repeatedly sent `kill -QUIT 1` to
the migration release's single Postgres pod until the Job failed. The first
`helm upgrade` exited 1 at 35.9s with
`Error: UPGRADE FAILED: pre-upgrade hooks failed: job fim-farna-control-migrate
failed: BackoffLimitExceeded`. After stopping the kills, Postgres answered
again at **49.1s**; the database stayed at the same revision **K =
0378_hitl_claims_pending_expiry_redrive** and no partial objects were present
(`schema_release` table absent, `pipelines.idempotency_key` absent). The old
release was verified serving the seeded pipeline after the database was
restored. A second `helm upgrade` (fix-forward) succeeded; the migration Job
applied the chain to **0384_scim_external_id** and the release rolled; steady
healthy was **247.8s** after injection (fix-forward took 198.7s). Seeded
pipeline and probe row survived. At the time of that run `helm template`
confirmed the chart set no `FARNA_CONTROL_SNAPSHOT_DIR` (pre-FAR-2675); the
chart now takes the pre-upgrade snapshot before Alembic on upgrades. During the
outage the old release's readiness returned 503 and the client saw transport
failures (timeouts/connection refused, 12 of 15 samples); no HTTP 5xx. The
60s client window ended before the first post-outage success, so no client-side
"first success" is published for this case; the 49.1s database recovery is
observed and the old release was explicitly verified serving afterwards.

### Errors and lost/duplicated work semantics

"Transport failures" counts client-side timeouts and connection refusals
(probe code 0), distinct from HTTP 5xx responses. "Lost committed work" means
committed Postgres state (runs, reviews, run events, audit rows) that was
present before the injection and absent or altered after recovery; "duplicated
completed work" means a completed run or confirmed external side effect
recorded twice. Every case verified the seeded pipeline and completed manual
run after recovery. The only external delivery duplication observed was the
worker-graceful-stop slow-stub write described above (2 server-side `DONE`
events; one interrupted and re-sent under default fail_open), which is inside
the documented ambiguous-write contract. No committed row was lost or
duplicated in any case.

## Infrastructure the customer must operate

| Case | Required customer infrastructure |
|---|---|
| backend-pod-kill | Kubernetes 1.27+; 2+ nodes; >=2 backend replicas spread across nodes (anti-affinity/topology spread); the chart PDB (`minAvailable: 1`); a load-balanced Service; shared evidence-key Secret. |
| node-drain | Kubernetes; 2+ nodes; backend replicas >=2 spread with the PDB (`minAvailable: 1`), `maxSurge: 1` / `maxUnavailable: 0`, preStop and termination grace; a CNI/Service implementation that removes terminating endpoints cleanly; capacity on the surviving node for rescheduled pods. |
| worker-graceful-stop | Kubernetes; SAQ runs worker with `terminationGracePeriodSeconds` >= 180 (the chart default); durable Postgres holding run state; Redis queue; scheduling headroom for the replacement worker; the 90s worker shutdown ceiling. |
| worker-hard-kill | Kubernetes; SAQ runs worker; durable Postgres; Redis; the stale-heartbeat recovery window (`2 x SAQ_JOB_HEARTBEAT`, 600s, plus a 60s reconcile tick). A hard kill is outside the graceful handback contract. |
| postgres-restart | External PostgreSQL 16 with durable storage. For a recovery target the customer must operate PostgreSQL with standby promotion (for example a managed standby or Patroni); this rehearsal restarts a single instance and does NOT perform a failover. The chart snapshot PVC is not a failover or off-cluster backup. |
| redis-restart | External Redis 8. For queue durability and availability across a failure the customer must operate Redis persistence (Sentinel/Cluster with AOF or equivalent). This rehearsal restarts a single volatile Redis (no persistence) and measures the app. |
| migration-db-failure | External PostgreSQL 16 with durable storage (standby recommended); the chart pre-install/pre-upgrade migration Job as sole migrator and snapshot owner; the chart snapshot PVC (FAR-2675) plus an operator-managed out-of-band `pg_dump` / `farna-control backup` before `helm upgrade` for cluster-loss recovery. |

## What was not truthfully injected (and what was substituted)

What was **not** truthfully injected, and what the harness substituted:

- **No Postgres primary-to-standby failover.** The fixture has one Postgres
  pod. The case crashes and restarts the single instance with SIGQUIT (SIGKILL
  is ignored by a PID-namespace init from inside its namespace); there is no
  standby, no promotion and no client endpoint change. The measured 10.2s/10.6s
  is a single-instance restart figure, not a recovery target for a deferred topology.
- **No Redis Sentinel/Cluster failover.** The fixture has one volatile Redis
  pod with no persistence; SIGTERM restarts it. No failover was exercised and
  its volatile keys were reset.
- **Dependencies are in-cluster fixture pods**, pinned to the control-plane
  node so a node drain does not evict them; the chart ships neither. A real
  deployment uses customer-operated external services.
- **Previous release image compatibility:** `ghcr.io/farnalabs/farna-control/backend:v0.4.10`
  tries to chmod the evidence key to `0600`; with the chart's default
  read-only Secret mount (`evidenceSigningKey.mint: true`) the old image
  failed to start (`Read-only file system`). The migration case used the
  chart's documented `mint: false` path with an operator-provided inline
  Ed25519 key for both the FROM and TO releases. The current checkout image
  works with the default minted Secret.
- **Seeded run creation required an environment profile.** On the fresh chart
  install a profile-less pipeline run is rejected with
  `409 binding.unbound_slot` (default provider `e2b` unconfigured; the
  boot-seeded Bundled Runner profile uses `runner_docker`, which is
  unregistered without a Docker endpoint). The rehearsal created an
  org-visible `local` profile with `config_json.sandbox.engine = mxc` via the
  API and bound every seeded pipeline to it; no `sandbox_agent` node was
  dispatched, so no workspace was provisioned.
- **In-flight slow work is a real REST connector write** against an in-cluster
  slow HTTP service (45s response), not a model or sandbox agent call. The
  worker still executes a real run graph through SAQ. During development the
  first version used a connector `query` node; that exposed a product defect
  (below) and the harness switched to the `write` operation, which returns a
  JSON-serialisable dict.
- **Migration failure uses a deterministic held lock** (`ACCESS SHARE` on
  `pipelines`, which blocks migration `0380`'s `ALTER TABLE` without blocking
  the pre-upgrade `pg_dump` snapshot) so the real `alembic upgrade heads` step
  is provably in flight before Postgres is killed.
  Data corruption and snapshot restore are not simulated: the chart's migration
  Job now mounts the snapshot PVC and takes the pre-upgrade snapshot (FAR-2675),
  but the rehearsal still measures the fix-forward path rather than restoring
  that snapshot.
- **Node drain/network shape** is kind with kindnet (no NetworkPolicy
  enforcement); it does not exercise a cloud CNI's endpoint propagation
  timing.

## Findings

1. **Node drain: one request timeout (DEFECT against the rolling-replacement
   expectation) — fixed in FAR-3492.** Every recorded run of this harness observed
   exactly one `GET /api/v1/deployment` 5-second timeout while `kubectl drain`
   was evicting a node (here at +41.5s of a 181.2s drain; 1376/1377 primary
   requests returned 200, readiness returned 200 throughout, drain returned 0,
   PDB permitted the disruption). FAR-3492 reproduced it with timeline and pod
   log evidence: it was not a terminating-pod or endpoint race (the drained
   pod's endpoint was removed at +0.56s and its container finished at +15.0s);
   the timeout began 0.15s after the replacement backend pod became Ready
   (+51.2s) because the first `/api/v1/...` request on a fresh API process
   builds the OpenAPI query-contract index synchronously on the event loop
   (~8-18s). Readiness now builds that index off the event loop before
   reporting Ready; the FAR-3492 re-run recorded 1804/1804 primary and
   readiness responses 200 with 0 transport errors, 0 5xx and 0 readiness 503
   (see "FAR-3492 targeted re-run" above).
2. **Connector `query` nodes fail to persist their output (product defect
   observed during rehearsal development).** With a REST connector `query`
   node, the run failed at node completion with
   `dual_write_failed: run_node_outputs store write failed ... (builtins.TypeError)
   Object of type ConnectorResult is not JSON serializable` for
   `run_node_outputs.outputs_json`. The connector returns a `ConnectorResult`
   dataclass directly from `_run_connector_action`; the JSON column cannot
   encode it. The rehearsal uses a connector `write` operation (returns a
   dict) instead. This is outside the ticket's write allowlist and is reported
   as a product defect.
3. **Fresh chart install rejects all run creation without an execution
   environment binding.** `POST /api/v1/runs` returned `409` with
   `binding.unbound_slot`: "no execution-environment binding profile is
   selected and the default 'e2b' execution-environment provider is not
   configured". A default chart install configures no E2B key, and its
   boot-seeded Bundled Runner profile uses `runner_docker` with no Docker
   endpoint. Operators must create/bind a usable local or Kubernetes profile
   (as this rehearsal does) or configure E2B. This is a self-host usability
   gap worth documenting or defaulting in the chart.
4. **A Redis restart cascades into Service unavailability through readiness.**
   Redis restarted in 3.9s, but backend `/healthz/ready` returned 503 for a
   sustained window (163 samples); after the kubelet readiness failure
   threshold both backend replicas left the Service endpoints, and the client
   saw connection-refused failures from +29.3s through its 55s window.
   Readiness restored at 85.3s. A single-instance Redis is outside the
   supported single-host contract, but the readiness gate amplifies a short
   dependency blip into a full API endpoint removal; worth considering for a
   deferred topology guide.
   (Addressed by FAR-3491: see the redis-restart section for the targeted
   re-run where readiness never left 200 and no endpoint was removed.)
5. **The v0.4.10 published backend image does not tolerate the chart's read-only evidence Secret
   mount.** `backend:v0.4.10` fails startup with `Read-only file system` while
   chmod'ing `/var/lib/farna/evidence/evidence-signing-key.pem`; the rehearsal
   used the documented `mint:false` + inline key path. Operators upgrading
   from older releases or running the previous release against the new chart
   need that note; the current image handles the read-only Secret.
6. **Hard-kill recovery ends in a terminal failure, not a requeue.** The
   in-flight run was terminal-failed `harness.heartbeat_stale` by slot
   reconciliation at 571.7s (no re-execution), though the slow stub completed
   the single HTTP request after the worker died (1 `DONE`, 0 `ABORT`). This
   is the documented safe choice (a started node may have executed side
   effects); callers of non-idempotent work must expect the run to fail and be
   re-driven, not silently resumed.
7. **Worker graceful shutdown: transient readiness flap observed in an earlier
   run — fixed in FAR-3492.** The recorded run's client saw readiness HTTP 200
   throughout (260/260). An earlier identical run observed 56 readiness 503
   samples while the replacement worker started; if that flap exceeds the
   kubelet's 30s readiness failure threshold it would remove both backend
   replicas from Service. FAR-3492 measured the mechanism: the old saq-runner
   pod had no readiness probe, so its replacement was Ready at +1.3s while its
   SAQ heartbeat was not yet registered, and the outgoing worker's stats entry
   could expire at any point in its 89s refresh cadence. The chart now gates
   `saq-runner` and `saq-system` replacement on `/healthz/worker` (200 only
   when that worker's heartbeat exists), rolls with `maxSurge 1` /
   `maxUnavailable 0`, and the worker refreshes its heartbeat until it exits.
   The FAR-3492 re-run recorded replacement Ready at +21.6s after heartbeat
   registration and 309/309 primary and readiness responses 200 (0 readiness
   503, 0 transport errors).
8. **No pre-upgrade snapshot on Helm (FAR-2675 at the time of that run).** A
   failed migration left the schema at K (0378 here) with no partial objects;
   old release stayed able to serve once the database was back; fix-forward
   upgraded to 0384. Without an operator's out-of-band `pg_dump`, a destructive
   migration or data corruption had no chart-owned recovery point then; the
   chart now takes the pre-upgrade snapshot on the separate PVC (FAR-2675).

## Reproduce

```sh
python3 deploy/kind/failure_injection_rehearsal.py \
  --evidence-dir /path/to/evidence \
  --release-tag v0.4.10
```

For a targeted re-run of the two FAR-3492 cases (about 10 minutes on `dev-1`)
pass `--cases node-drain,worker-graceful-stop`; `--chart-dir`/`--app-backend-image`
/ `--app-frontend-image` let a before/after comparison pin the pre-change chart
and images without disturbing the worktree. `node-drain` and `worker-graceful-stop`
write `<case>-timeline.jsonl` (pod/endpoint transition samples); `node-drain`
also writes its timestamped backend pod logs as
`node-drain-pod-<pod>.log`; the client logs are `client-node-drain.log` and
`client-worker-graceful.log` (including `ERR ... phase=connect|response` and
readiness 503 bodies), alongside `matrix.json`, `report.txt` and the
per-case request summaries.

With no `--app-backend-image` / `--app-frontend-image` the harness builds the
current checkout's backend and frontend images locally (as the weekly workflow
does). Last-run evidence is uploaded by the workflow as the
`failure-injection-evidence` artifact: `matrix.json` (machine-readable),
`report.txt` (human-readable), `commands.jsonl` (redacted transcript), the
in-cluster client logs and the per-case request summaries.

The pure verdict and report logic lives in
`scripts/failure_injection_lib.py` and is unit-tested by
`backend/tests/unit/scripts/test_failure_injection_rehearsal.py` without a
cluster.

## Related pages

- [Upgrade runbook](upgrade-runbook.md): the per-shape upgrade procedure, the
  exact abort state of a failed migration, and the measured failure-injection
  reference.
- [Coexistence rehearsal](coexistence-rehearsal.md): the previous/next release
  window test.
- [Upgrade rehearsal](upgrade-rehearsal.md): the single-release cutover and
  rollback/recovery path.
