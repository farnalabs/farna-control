# Coexistence rehearsal (previous and next release on one database)

This runbook rehearses the previous/next release coexistence window. A
zero-downtime upgrade is deferred design work (PKG-10) and is not a Beta or v1
claim; this is design evidence only. A previous release and the next release
both serve the **same** Postgres database and the **same** Redis run queue at
the same time. The [`upgrade-rehearsal.md`](upgrade-rehearsal.md) runbook proves
a single-release cutover and the rollback/recovery path; it does **not** prove
this window, because in that rehearsal only one release is ever serving. This is
the falsifier for the coexistence assumption, and its failing assertions set
the delivery order for the rest of the deferred topology work (FAR-3129, under
FAR-2421).

Release discipline adopted alongside this work (Duncan, 2026-12-10): **expand and
contract**. Pre-deploy migrations may only add; removals land a later release; a
release that must break compatibility is a declared upgrade stop. This rehearsal
does not change that policy or any migration — it observes whether the shipped
pair actually coexists.

## What it runs

`scripts/verify_compose_coexistence.py` drives a purpose-built two-version
Compose stack, `deploy/compose/docker-compose.coexistence.yml`: one Postgres, one
Redis, and two copies of the all-in-one application image (`from-app`, `to-app`)
against the same data on two loopback ports. The stacked `[FROM_TAG, TO_TAG]`
defaults are a previous published release and the **current HEAD build**.

The harness:

1. Brings up the previous release (`FROM`) and waits for `/healthz/ready`.
2. Seeds real state through the FROM REST API: the organisation, a schema, a
   pipeline with a single `manual` node, one **completed** run, one **in-flight**
   run parked at the human gate, and an organisation API key. No model is called.
3. Reads the in-flight run's event stream from FROM (this is the "connected"
   client) and takes a pre-migration `pg_dump`. That pre-read is informational:
   if a previous release predates durable run events or its events endpoint
   errors, the failure is recorded as warning evidence on assertion C and the
   rehearsal continues; C is still decided solely by the candidate's response.
4. Migrates the database to TO's single Alembic head with the product's own
   runner, `alembic upgrade heads`, while FROM keeps serving. That runner holds
   the product's migration advisory lock (`backend/src/farna/db/migrations/env.py`),
   so this is the same path a real rollout uses, not a bespoke `ALTER`.
5. Brings up TO alongside FROM, against the same database and Redis.
6. Asserts A–D below and writes a machine-readable and human-readable matrix.

| Id | Assertion | Expected |
|---|---|---|
| A-from-serves | FROM serves reads (GET pipeline) and writes (POST schema) against the new schema, through real endpoints. | pass |
| A-from-readiness | FROM's readiness body is internally consistent with its own checks (a database ahead of the image is expected to report the `schema_alignment` sub-check degraded with the release distance, never unavailable, not to crash). | pass |
| B-handover | A run FROM started and left parked is handed over and completed by TO, with exactly one review (no duplicate side effect). | pass |
| B-queue-shared | The FROM runs worker is frozen (`SIGSTOP`, proven by `/proc/<pid>/stat` state `T`); a run enqueued by FROM is then drained by TO on the shared Redis queue, exactly once. | pass |
| C-events-across-reconnect | A client that read run events from FROM, disconnected, then reconnected to TO receives the run's events across the gap. | pass |
| D-seeded-data | The seeded organisation, pipeline, completed run and API key survive the migration and are correct through both releases, plus an application-independent probe row. | pass |

Exit status is 0 when every assertion matches its expectation and 1 otherwise.
Every assertion now expects pass; an HTTP error (including a 500) or an empty
replay fails assertion C.

## Commands

Default (previous release = latest published tag, next release = build the
current checkout as the all-in-one image):

```sh
python3 scripts/verify_compose_coexistence.py \
  --from-tag v0.4.8 \
  --evidence-dir /path/to/evidence \
  --timeout 180
```

`--to-tag head` (the default) builds `deploy/docker/Dockerfile.all-in-one` from
the checkout and tags it `ghcr.io/farnalabs/farna-control:coexistence-head`.
Pass `--to-tag <published>` (or `--to-image <ref>`) with `--no-build` to rehearse
two already-published releases instead — faster, and it is how the baseline below
was recorded. That baseline predates FAR-3134; the durable replay shipped since,
so assertion C is now expected to pass.

`scripts/resolve_coexistence_release_tags.py` resolves the pair: with
`--to-tag <RC>` it picks the greatest stable `vX.Y.Z` tag strictly below the
candidate base version, and with `to_tag` blank/`head` it picks the newest
stable tag for the weekly drift run.

The harness always tears its Compose project down (`docker compose down
--volumes --remove-orphans`) in a `finally` block, and it generates its secrets
and Compose environment into a temp directory outside the uploaded evidence.
On a shared host it uses a project name derived from the worktree and PID and
free loopback ports, so it cannot collide with another stack.

## Baseline (observed 2026-12-10 on `dev-1`)

The baseline used two already-cached published images so the rehearsal exercised
a real migration pair without an expensive HEAD rebuild on a shared host. It is
the same command the default runs, with explicit images:

```sh
python3 scripts/verify_compose_coexistence.py \
  --from-tag v0.3.335-rc2 --to-tag v0.4.0-rc1 --no-build \
  --evidence-dir /tmp/opencode/coexist-evidence-v4 --timeout 180
```

Observed inputs and outcome:

```text
from release : ghcr.io/farnalabs/farna-control:v0.3.335-rc2 (v0.3.335-rc2)
to release   : ghcr.io/farnalabs/farna-control:v0.4.0-rc1 (v0.4.0-rc1)
host         : dev-1 (Linux-6.8.0-147-generic-x86_64-with-glibc2.39)
migrations   : 0373_licence_gate -> 0374_continuous_improvement -> 0375_eval_collection_pins
elapsed      : ~237s end to end (B-queue-shared observed 3.5s this run; 156s on an earlier identical run, see blockers)
exit         : 0
```

Pass/fail matrix (verbatim from `matrix.json`):

```text
PASS  A-from-serves            0.2s  GET pipeline and POST schema both succeeded through FROM after migration
PASS  A-from-readiness         0.2s  HTTP 200, aggregate 'degraded', migrations 'degraded', degraded=['break_glass','migrations'], unavailable=[]
PASS  B-handover               1.7s  the parked run was resumed and completed by TO with one review and no duplicate
PASS  B-queue-shared            3.5s  the run was drained to the human gate with exactly one review (FROM runs worker frozen: /proc/<pid>/stat = T)
FAIL  C-events-across-reconnect 0.1s  FROM events=0 (last seq 0), TO events after reconnect=0
PASS  D-seeded-data            0.7s  the seeded objects and API key were readable and correct through both releases
```

Supporting evidence recorded by the run:

- Database before migration `0373_licence_gate`; TO image head
  `0375_eval_collection_pins`; database after migration `0375_eval_collection_pins`.
- FROM readiness after migration (recorded on the pre-ADR-072 0.3.335 image,
  where revision lag surfaced on the `migrations` check): HTTP 200, aggregate
  `degraded`; the only degraded checks are `migrations` and `break_glass`
  (advisory when no break-glass secrets are configured). Current ADR-072 images
  report the skew on the `schema_alignment` sub-check with the direction and
  release distance instead. No check is `unavailable`, so readiness stays HTTP
  200.
- Seeded state: the completed run is still `complete` through both releases, the
  pipeline keeps its `organisation_id`, the pre-migration API key still
  authenticates (`GET /api/v1/pipelines` → 200), and the probe row still reads
  `survives-the-migration`.
- The B-handover run was created and parked by FROM
  (`e8300851-…` in an earlier identical run) and completed by TO with exactly one
  review.

## Ranked blockers (the delivery order for the rest of the deferred topology work)

1. **Run events do not cross a process or release boundary (assertion C, the top
   blocker; resolved by FAR-3134 — replay now reads the durable `run_events` log,
   see [`run-event-continuity.md`](run-event-continuity.md)).**
   - `backend/src/farna/core/pipeline_engine/event_broker.py`: `BrokerRegistry`
     is a module-level singleton per process, and each `RunEventBroker` buffers
     its replay ring in a process-local `deque(maxlen=100)`. `configure_registry`
     (the hook that would attach a Redis broker to the registry) has **no
     production caller**.
   - `backend/src/farna/api/routes/run_ws.py` (`run_websocket`) and
     `backend/src/farna/api/routes/runs.py::get_run_events` both read
     `get_registry()` in the **web** process. A run is executed by the **SAQ
     `runs` worker** process, so its events never reach the web process even
     within one release, let alone across a FROM→TO reconnect.
   - Behaviour: a client reconnecting to a different instance (or the same
     release after a restart) receives no events for the gap. A rolling upgrade
     necessarily moves clients between instances, so zero downtime cannot be
     claimed until run events are shared (Redis relay wired, or the ring/state
     persisted and replayable across processes).
2. **The readiness skew policy for a database ahead of the image is decided in
   ADR 072 (assertion A).** FROM keeps serving and stays HTTP 200, reporting the
   `schema_alignment` sub-check degraded with the direction and release distance
   (`backend/src/farna/api/routes/health.py::_check_schema_alignment`); the
   `migrations` sub-check keeps its own at-head/pending question and no longer
   reports revision lag. Skew is
   degraded-only and never escalates readiness to unavailable; only a genuine
   read failure or a missing release identity advances the grace-tier counter. A
   *restarted* FROM instance no longer refuses at startup:
   `backend/src/farna/db/alignment.py` is a reporter that exits 0 on readable
   skew, and the entrypoints skip `alembic upgrade heads` when the database is
   ahead (ADR 072 Decisions 1/3). The old release therefore both stays ready and
   restarts onto the new schema, so a rolling upgrade can gate readiness on a
   skew-tolerant signal.
3. **Run takeover latency: measured, and the slow path is not the one first
   suspected (FAR-3149).** The single `B-queue-shared` observation (~3.5s on one
   run, ~156s on another) was turned into a distribution with
   `scripts/measure_run_takeover.py` (below). Two distinct paths, two distinct
   bounds:

   - **Shared-queue hand-off (the `B-queue-shared` shape).** With the FROM runs
     worker `SIGSTOP`ped, a job pushed to the shared Redis queue is drained by
     the TO worker in **~1s at the median** (8 samples: min 0.96s, median 1.00s,
     p90 1.15s). The ~156s tail is **not** the reconcile cadence: it is the
     frozen consumer winning the FIFO hand-off. Redis delivers a pushed element
     to the first blocked client, and a `SIGSTOP`ped worker's outstanding
     `BLMOVE` can win it, after which the job has left the queue into a stopped
     process and nothing recovers it until that worker is resumed (measured:
     one of eight samples waited 104-115s, released only by `SIGCONT`). A real
     deploy does not freeze a worker for minutes — it `SIGTERM`s it, SAQ stops
     dequeuing, and in-flight work takes the handback path below — so the
     deploy budget is the handback bound, not this one. If a worker is hard
     killed instead, the bound is the stale-heartbeat recovery path
     (`SAQ_JOB_HEARTBEAT` = 300s) plus the reconcile re-enqueue window.
   - **A run left `pending` with no SAQ job (the deploy handback shape).** The
     worker-shutdown handback (`worker_handoff`) resets a drained worker's
     in-flight runs to `pending` with no `dispatched_at`/`dispatcher`, and only
     the system worker's 60s `dispatcher_reconcile` cron re-dispatched them.
     Measured **before** the fix (8 samples, no nudge): min 21.72s, median
     35.27s, p90 47.21s, max 53.30s — i.e. bounded by the cron cadence, exactly
     the budget the rollout had to assume. **After** the fix (same stack, same
     image, only the TO source differs): 8/8 samples dispatched within 5s of
     the trigger, min 0.78s, median 1.11s, p90 1.15s, max 1.21s.

   The fix is deliberately small (`backend/src/farna/core/takeover_redispatch.py`):
   a best-effort **nudge** of the existing reconcile, enqueued on the system
   queue at the two rollout moments — a `runs` worker starting, and the deploy
   drain being released (`POST /api/v1/deployment/drain?active=false`). It
   reimplements none of the reconcile (every recovery gate still applies), and
   `dispatcher_reconcile` now takes a single-flight Redis lease so a nudge can
   never interleave with a cron tick. The cron cadence itself is unchanged.

   **Beta target:** takeover of a run left `pending` by a drained worker
   **p90 <= 5s, hard bound one reconcile tick**. It is bounded by the nudge
   (drain release / worker start) plus one reconcile sweep plus one SAQ dequeue
   poll; it is not bounded by the 60s cron, and the measured p90 is 1.15s. The
   shared-queue path is unchanged by the fix (~1s median) and its tail is the
   frozen-consumer / stale-heartbeat recovery described above, which a graceful
   drain avoids.

   Reproduce with:

   ```sh
   python3 scripts/measure_run_takeover.py \
     --from-src /path/to/previous/backend/src --to-src /path/to/next/backend/src \
     --from-label previous --to-label next \
     --iterations 8 --pending-iterations 8 --evidence-dir /tmp/takeover
   ```

   It reuses this rehearsal's stack (one pinned all-in-one image, two app copies,
   one Postgres, one Redis), bind-mounts each source tree over `/app/src` so
   before/after differ only in code, warms the workers first, and writes
   `takeover-latency.json` / `takeover-latency.txt` with the per-phase split
   from the run records (`created_at` -> first `claimed` phase -> first
   `first_node_dispatched` -> the parked human gate). The agent-free
   `pr-reviewer`/`branch-fixer` pipelines are unaffected; this is a rehearsal
   measurement, not a deployment.
4. **This pair is additive-only, which is why A passes.** The migration pair
   `0374_continuous_improvement` (new tables) and `0375_eval_collection_pins`
   (widened CHECK constraint) adds only, exactly as the expand/contract policy
   requires. The rehearsal is only as strong as the pair it is pinned to; re-run
   it at every release boundary, and treat any pair that adds a `NOT NULL`
   column without a default, renames a column the old release reads, or removes
   anything as an expected assertion-A failure and a declared upgrade stop.

## The kind leg (Helm chart, FAR-3150)

`deploy/kind/verify_kind_coexistence.py` is the Kubernetes-shape rehearsal.
It runs the same seeding and A–D assertions through the shared helper
`scripts/coexistence_assertions.py` (imported by both the Compose harness and
this one; no assertion logic is duplicated), and substitutes only the transport:

1. Creates a throwaway single-node `kind` cluster with a unique name and three
   namespaces (`farna-coexistence-deps`, `...-from`, `...-to`), and installs
   Postgres 16 and Redis 8 in-cluster. They are reachable as
   `postgres.farna-coexistence-deps.svc.cluster.local` and
   `redis.farna-coexistence-deps.svc.cluster.local`.
2. Installs release N-1 through `deploy/helm/farna-control` (its own
   pre-install migration Job brings the empty database to N-1's head), then
   port-forwards its `backend` Service and waits for `/healthz/ready`.
3. Seeds the same REST state as the Compose leg (organisation, schema, manual
   pipeline, completed run, in-flight run parked at the gate, API key), takes a
   pre-migration `pg_dump`, writes the application-independent probe row, and
   records the FROM image's `alembic heads`.
4. Installs release N alongside N-1 in the second release namespace, pointed at
   the same Postgres and Redis. The chart's pre-install migration Job
   (`coexist-to-farna-control-migrate`, running the real backend image's
   `bootstrap_role` + `alembic upgrade heads`) moves the database to N's head
   before N's workloads are created. The harness records the Job's completion
   timestamp and proves it precedes the first N backend pod, then confirms the
   database revisions equal the N image's `alembic heads`.
5. Port-forwards N's `backend` Service and runs the shared assertions A–D
   through both releases' Services.

The default pair mirrors the Compose leg's weekly shape: previous published
stable release (`v0.4.10` at time of writing) as N-1, current checkout as N.
`--from-tag` names the previous release and always pulls its published backend
and frontend images from GHCR. `--to-tag` defaults to `head`, which builds the
current checkout's split `backend` and `frontend` images locally from
`backend/Dockerfile` and `frontend/Dockerfile.prod` and loads them into kind as
release N. Passing an explicit `--to-tag` (for example `--from-tag v0.4.9
--to-tag v0.4.10`) instead pulls that release's published backend and frontend
images, so both sides are pulled and no local build runs.

```sh
# Default: previous published stable -> current checkout (builds N)
python3 deploy/kind/verify_kind_coexistence.py \
  --evidence-dir /tmp/kind-coexistence-evidence

# Two published images only (no build)
python3 deploy/kind/verify_kind_coexistence.py \
  --from-tag v0.4.9 --to-tag v0.4.10 \
  --evidence-dir /tmp/kind-coexistence-evidence
```

The harness prints the same pass/fail matrix and writes `matrix.json`,
`report.txt`, `commands.jsonl`, `schema-revisions.json` and the pre-migration
`pre-migration.dump` into the evidence directory. It records elapsed time and
per-phase timings in `matrix.json` (`metadata.phases` / `metadata.elapsed_seconds`)
and prints them in `report.txt`. The release pair uses the same canonical
resolver (`scripts/resolve_coexistence_release_tags.py`) as the Compose leg:
explicit tags are checked against `git tag --list`. An explicit `--cluster-name`
that already exists is refused before any work, and teardown only deletes a
cluster this run created (recorded as `teardown: not-created` when creation
failed); `--keep` leaves a created cluster for debugging and prints its name.

Test-only values passed to the chart (production defaults unchanged):

- `migration.hookDeletePolicy: before-hook-creation` keeps the completed Job so
  the harness can read its `completionTime` and verify it ran before the first N
  backend pod.
- `evidenceSigningKey.mint: false` with the same generated Ed25519 key supplied
  inline as `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` to both releases. Published
  v0.4.9/v0.4.10 images predate the read-only Secret fix in
  `farna.launcher.evidence_key` and fail closed when their entrypoint chmods a
  read-only Secret mount; the inline-key path is the chart's documented
  `mint:false` alternative.
- `saqRunner.command` wraps the real worker command in a tiny `/bin/sh -c`
  parent (`python -m saq farna.core.saq_worker.runs_settings & wait`) so the
  worker is not PID 1. Linux ignores SIGSTOP from the same PID namespace
  directed at PID 1; the shared `B-queue-shared` assertion uses SIGSTOP to
  freeze the FROM runs worker and attribute the shared-queue drain to TO.

Two findings from running against published releases:

- The `v0.4.9`/`v0.4.10` published pair reports C (`events-across-reconnect`) as
  a real HTTP 500: `v0.4.10` predates the `RunEventStore` transaction fix
  (FAR-3445), so the FROM events pre-read fails and is recorded as a warning
  while the candidate's durable replay is still evaluated. Running the current
  checkout as N (the default) includes the fix and passes C.
- `B-queue-shared` can take ~2 minutes on kind, matching the known frozen-consumer
  FIFO hand-off tail documented for the Compose leg.

Observed baseline on `dev-1` (2026-12-19, default `v0.4.10` -> `head-709b28f`,
`kind v0.33.0`, single-node kind cluster, one replica per workload):

```text
PASS  A-from-serves            0.2s
PASS  A-from-readiness         0.1s
PASS  B-handover               1.9s
PASS  B-queue-shared         143.1s
PASS  C-events-across-reconnect 0.1s
PASS  D-seeded-data            0.7s
exit  0; elapsed 706.7s (build-head-images 172.5s, image-load 146.0s,
cluster 35.1s, FROM install 74.5s, TO install 59.1s, teardown 11.5s)
```

## CI

`.github/workflows/coexistence-rehearsal.yml` is the one definition of the
rehearsal and runs in two places:

- **Release boundary gate (FAR-3151).** `rc-validate.yml` calls it as the
  `compose-coexistence` job with `to_tag` set to the immutable RC tag. The
  resolver chooses the previous published stable release, the harness rehearses
  that pair once per release (not per PR), and `clean-host-compose` depends on
  the job so a regression skips every downstream leg. The
  `validated/<rc_tag>` marker is only pushed when the whole validation
  (including coexistence) succeeds, so promotion cannot carry an RC whose
  migration pair breaks coexistence. The job summary records the previous and
  candidate tags, the job outcome and the full matrix.
- **Weekly drift detection.** The same workflow runs on the weekly schedule
  (`cron: 17 5 * * 1`) and on `workflow_dispatch`, with `to_tag` blank so the
  current checkout is built as TO. This remains the schedule that catches drift
  between releases; it is deliberately **not** a required per-PR check (it needs
  Docker, builds the all-in-one image and takes several minutes).

Both paths upload `matrix.json`/`report.txt`/the transcript/the `pg_dump` as the
`coexistence-evidence` artifact. A green run means every assertion met its
expectation, including C replaying events across the release gap; read the
matrix for the per-assertion detail.

The kind leg has its own scheduled workflow, `.github/workflows/kind-coexistence.yml`
(`cron: 43 4 * * 1` weekly, plus `workflow_dispatch` with optional
`from_tag`/`to_tag` inputs). It checks out full history/tags, runs the same
shared release-tag resolver step as the Compose leg, installs pinned
kind/kubectl/helm, runs `deploy/kind/verify_kind_coexistence.py`, uploads
`kind-coexistence-evidence`, and writes the matrix to the job summary. It is
independent of the Compose release-boundary gate and is not a per-PR check.

## Caveats

- **Not a deployment.** The coexistence stack is a rehearsal artifact: both app
  copies publish on `127.0.0.1` only, on caller-chosen ports, with one shared set
  of volumes. Never point it at a real deployment.
- **Shared hosts.** Always let the harness pick the project name and ports (the
  defaults), or pass a unique `--project-name`/`--from-port`/`--to-port`.
- **Images.** The default builds HEAD, which needs a working Docker build of
  `deploy/docker/Dockerfile.all-in-one` and a few GB of disk. `--no-build` with
  explicit tags avoids that and is how the recorded baseline was taken.
- **Kind images.** In the kind leg, `--from-tag` pulls the previous release's
  published images; the default `--to-tag head` builds the current checkout's
  `backend` and `frontend` split images locally, while an explicit published
  `--to-tag` pulls both releases' images instead.
- **Secrets.** The harness generates its own DB password, `SECRET_KEY`,
  `FERNET_KEY`, SAQ password and admin password into a temp directory outside the
  evidence, and redacts them (and the minted API key / access tokens) from every
  recorded command, stdout and stderr.
