# Boot time and node replacement readiness (FAR-3028)

**Status:** Measured and instrumented; Beta targets set
**Date:** 2026-12-20
**Related:** FAR-2785 (Windows compose first-boot), FAR-2997 (system role
bootstrap ordering), FAR-3318 (MXC executor in native bundles), FAR-2667
(pre-upgrade snapshot), FAR-3132 / ADR 072 (migration ownership and alignment)

Product boot time is a customer-facing metric and the input node-replacement
logic is designed around. Higher-availability and multi-host topologies are
deferred design work (PKG-10) and are not a Beta or v1 supported topology; this
document is design evidence for the single-host Beta shape and records the
per-phase instrumentation delivered on every boot, the measured cold-install
and simulated node-replacement numbers, the Beta targets, and the remaining
optimisation opportunities.

## Instrumentation

Every API boot emits structured log records (`startup.timing` per phase and
`startup.timing.total` at lifespan completion and at the first readiness 200),
and every SAQ worker emits a `worker_registration` record when its startup
hooks finish. The implementation lives in `farna/core/boot_timing.py` and is
wired into `api/main.py`, `api/routes/health.py` and `core/saq_worker.py`.

Record shape (one `startup.timing` log record per phase on logger
`farna.api.main`, plus `startup.timing.total`):

- `phase`: `process_start_to_config`, `role_bootstrap`, `migrations`, `seeds`,
  `checkpointer`, or `worker_registration`
- `duration_ms`: how long that phase itself took
- `since_process_start_ms`: elapsed from process start to the end of this phase
  (the cumulative checkpoint)
- `seq`: per-process monotonically increasing sequence
- `trigger` / `total_ms` / `process_start_to_config_ms` on
  `startup.timing.total` (`trigger` is `lifespan_ready` or `first_readiness`)

No secrets are included. Process start is derived from
`psutil.Process().create_time()` (converted to monotonic time), falling back to
the module-import anchor if `psutil` is unavailable. In the API process the
records go through the configured JSON logger; SAQ workers have no JSON logging
configured (their root logger stays at WARNING with no handlers), so
`boot_timing._emit` writes the same structured JSON line to stdout when INFO is
not enabled — otherwise the worker record was silently dropped (observed on the
first measurement build).

Real examples (from the final Compose cold run below):

```json
{"timestamp": "2026-12-20T08:08:54.374768+00:00", "level": null, "logger": "farna.api.main", "module": "boot_timing", "function": "_emit", "line": 114, "message": "startup.timing", "correlation_id": "", "phase": "process_start_to_config", "duration_ms": 28734.7, "seq": 1, "since_process_start_ms": 28734.7}
{"timestamp": "2026-12-20T08:08:55.998463+00:00", "level": null, "logger": "farna.api.main", "module": "boot_timing", "function": "_emit", "line": 114, "message": "startup.timing.total", "correlation_id": "", "trigger": "lifespan_ready", "total_ms": 30358.4, "seq": 7, "process_start_to_config_ms": 28734.7}
{"timestamp": "2026-12-20T08:08:42.017999+00:00", "level": "INFO", "logger": "farna.api.main", "message": "startup.timing", "phase": "worker_registration", "duration_ms": 620.6, "seq": 1, "since_process_start_ms": 16368.0, "role": "saq_worker"}
```

## Measurement method

- Host: Ubuntu 24.04 (dev-1), 16 vCPU, 30 GB RAM, Docker Engine 29.9.0, local
  filesystem. Single stack at a time.
- Code: the branch `boot-failover-3028` built into the all-in-one image
  (`deploy/docker/Dockerfile.all-in-one`, locally tagged
  `ghcr.io/farnalabs/farna-control:v0.4.10-boot3028`), packaged with
  `scripts/package_compose_release.py --version 0.4.10 --tag
  v0.4.10-boot3028` and run from the extracted Compose bundle.
- Cold install: fresh extracted bundle, fresh Compose project (`-p
  far3028-boot`), fresh named volumes (`postgres_data`, `redis_data`,
  `evidence_data`, `snapshot_data`), `./init-env.sh` then
  `docker compose -f docker-compose.prod.yml up -d`, with `PORT=18080` for
  host-port isolation. Time is from the start of `./init-env.sh` (the first
  documented command) to the first HTTP 200 on
  `http://127.0.0.1:18080/healthz/ready`, polled every 0.5 s.
- Failover: same Compose project and same Postgres/Redis volumes, after the
  stack had served a complete first boot. The app container (API and its SAQ
  workers) is killed with `docker rm -f` to simulate node loss, then replaced
  with `docker compose up -d --no-deps farna-control`; time is from the start of
  the start command to the first `/healthz/ready` 200.
- Teardown after every run: `docker compose -p far3028-boot -f
  docker-compose.prod.yml down -v`; containers, volumes and network verified
  absent afterwards.
- What is NOT included in these numbers: host OS and Docker installation (already
  present), registry image pull (the image was built and present locally; a
  2.2 GB all-in-one image pull is additional and not measured here), Windows or
  macOS native paths, and any Kubernetes/kind path. No release-instance snapshot
  or harness-only pre-baked base was used.

## Cold install — Compose package

Final run (code with all fixes in this change):

| Phase | Time | Notes |
|---|---:|---|
| First command → `init-env.sh` done | 0.072 s | generates `.env` secrets |
| `docker compose up -d` (create + start containers) | 6.746 s | waits for Postgres/Redis health, creates fresh volumes |
| Container start → entrypoint migrations start | 0.969 s | container entrypoint runs `python -m farna.db.bootstrap_role` first |
| Migrations block (fresh database) | 19.241 s | alignment check 4.960 s; snapshot decision 1.731 s; Alembic chain 12.550 s |
| Evidence key prep + `Starting supervisord...` | 0.343 s | new key minted on the fresh volume |
| Supervisord start → backend process spawned | 1.267 s | backend/nginx/SAQ worker programs spawned together |
| Backend process start → config ready (`process_start_to_config`) | 28.735 s | Python imports of `farna.api.main` |
| `role_bootstrap` (lifespan, pre-connectivity) | 0.200 s | FAR-3028 ordering change |
| `role_bootstrap` (inside migrations fast-path) | 0.204 s | existing idempotent call |
| `migrations` check (already at head, fast-path) | 0.302 s | Alembic not run |
| `seeds` | 0.358 s | default org + boot seeds |
| `checkpointer` init | 0.142 s | `langgraph.*` schema |
| API `lifespan_ready` total (from backend process start) | 30.358 s | includes import + lifespan boot work |
| First readiness 200 (`first_readiness` total from backend process start) | 31.160 s | 0.008 s before the external 200 observation |
| `worker_registration` (runs worker, since its process start) | 16.368 s | hook duration 0.621 s |
| `worker_registration` (system worker, since its process start) | 16.960 s | hook duration 0.124 s |
| **First command → `/healthz/ready` 200** | **59.053 s** | external poll; `up` command done to ready 52.235 s |

Repeat observations on the same host: earlier full runs measured 58.7 s, 59.1 s
and 63.7 s first-command→ready (the 63.7 s run had a slower 32.5 s Python
import phase; the other phases were stable). The dominant blocks are the Python
`farna.api.main` import (29–32 s), the fresh-database entrypoint migration block
(19–20 s) and the Compose create/start (6.7 s).

Readiness at the first 200 was `status: ok` with `database`, `redis`,
`checkpointer`, `migrations`, `saq_workers` (live on both `runs` and `system`),
`dispatcher_reconcile`, `runner_health_probe` all `ok`.

## Cold install — Native Linux bundle

Two things were measured: the documented install path (current main
`scripts/install.sh`) and the released bundle's own install path as a fallback.

### Documented path: FAILS against the latest published bundle

Running the current main installer (`VERSION=bundle-v0.4.10 bash
scripts/install.sh --no-telemetry-prompt`) against the latest published bundle
`bundle-v0.4.10` fails at bundle verification after 311.95 s:

```
ERROR: malformed bundle: the MXC executor directory mxc/ is missing (expected the pinned linux lxc-exec under mxc/)
```

`bundle-v0.4.10` was published on 2026-12-13, before the MXC executor was
shipped in native bundles (FAR-3318, merged 2026-12-18). The current main
installer hard-requires `mxc/`, so the documented native install is currently
broken for the only published bundle. This needs a fresh bundle release (or a
version-aware check) — it is a release-process issue, not an installer logic
bug to patch here.

### Fallback measurement: v0.4.10 bundle's own installer

To obtain boot numbers, the same `farna-control-0.4.10-linux-amd64.tar.gz`
bundle (sha256 `2baebdc…262300`, signature verified against the signed release
manifest) was installed with its own bundled `install.sh --from-bundle` into an
isolated fresh `HOME` on this Linux host:

| Phase | Time | Notes |
|---|---:|---|
| Bundle install (verify/copy into `~/.local/opt/farna-control`) | 299.4 s | bundle's own installer; download 1.65 s and extraction 10.85 s were measured separately and are not in this figure |
| `farna-control start --detach` (returns when the detached handshake fires) | 51.46 s | includes Postgres initdb, Redis, app boot and migrations |
| After `start` returns → `/healthz/ready` 200 | 6.36 s | readiness was 503 while the system worker became live |
| **First command (installer) → `/healthz/ready` 200** | **357.2 s** | total; start-to-ready alone 57.8 s |

Boot-phase breakdown from `launcher.log` for the 57.8 s start-to-ready span
(this bundle predates the instrumentation, so phases come from launcher/Alembic
log timestamps):

| Phase | Time | Notes |
|---|---:|---|
| `start --detach` → Redis accepting connections | 3.8 s | Postgres initdb + start, Redis start |
| Redis ready → `metrics.registered` | 18.5 s | Python imports of the app/launcher modules |
| → `startup.starting` | 3.3 s | settings/config + lifespan prelude |
| DB connectivity probe (3 retries) → `startup.db_unreachable` | 18.9 s | fresh DB had no app role yet: probe ran before role bootstrap (fixed in this change) |
| Migrations (role bootstrap + fresh Alembic chain) | 5.9 s | `07:48:00.8` → `07:48:06.68` |
| Owner guard + seeds + checkpointer + background tasks | 0.6 s | `07:48:06.68` → `Application startup complete` `07:48:07.3` |
| Application startup complete → `/healthz/ready` 200 | 6.4 s | 16 probes returned 503 while the system worker/cron warm-up completed |
| **Total start → ready** | **57.8 s** | matches the harness measurement |

Readiness at 200 was `status: ok`, `saq_workers` live on both `runs` and
`system`, `dispatcher_reconcile` ok and `checkpointer`/`migrations` ok.

Not measurable on this host: Windows and macOS native paths. Prior evidence from
FAR-3028: a 0.3.335 rebuild reached ready in 217.8 s from the first command
(26.6 s to SSH); a pre-baked 0.3.333 harness base reached ready in 88.8 s but is
deliberately not shipped. FAR-2785 measured a Windows Compose first boot at
~12 minutes dominated by Python imports off the bind mount, which FAR-2785
removed from the default Compose file; no Windows host was used for this
measurement. A command that would produce the Windows native number is the
documented Windows installer run on a clean Windows host with the same
first-command-to-`/healthz/ready` stopwatch (none is built/validated yet).

## Simulated node replacement (failover) — Compose

Same Compose project and same Postgres/Redis volumes as the cold run above;
organisations row count was 3 before and 3 after (data persisted).

| Phase | Time | Notes |
|---|---:|---|
| Kill old app container (`docker rm -f`) | 0.404 s | simulated node loss |
| Replacement start command (`up -d --no-deps farna-control`) | 0.683 s | new container `StartedAt` inside this window |
| New container start → entrypoint migrations start | 1.116 s | entrypoint `bootstrap_role` first |
| Entrypoint migration/no-op block | 16.325 s | alignment 5.917 s; snapshot check 3.784 s; Alembic `upgrade heads` no-op 6.625 s |
| Evidence key validation + `Starting supervisord...` | 0.296 s | was 6.8–6.9 s before the FAR-3028 crypto-import fix |
| Supervisord start → backend spawned | 1.242 s | all supervisord programs spawned |
| Backend process start → config ready (`process_start_to_config`) | 27.907 s | Python imports |
| `role_bootstrap` (pre-connectivity) / `role_bootstrap` (in migrations) | 0.337 s / 0.481 s | idempotent |
| `migrations` check (at head fast-path) | 0.783 s | no Alembic run in the lifespan |
| `seeds` | 0.518 s | |
| `checkpointer` init | 0.085 s | |
| API `lifespan_ready` total (from backend process start) | 30.911 s | |
| First readiness 200 (`first_readiness` total) | 31.766 s | external 200 observed 0.007 s later |
| `worker_registration` runs / system (since their process start) | 15.632 s / 16.585 s | both queues registered before API ready |
| **Start command → `/healthz/ready` 200** | **50.000 s** | |
| **Kill → `/healthz/ready` 200** | **51.087 s** | |

Earlier failover runs before the evidence-key fix measured 59.6–60.5 s
start-command→ready and 61.5–63.2 s kill→ready, of which 6.8–6.9 s was the
evidence-key validation import (measured in isolation as 7.25 s inside the
pre-fix container). The final run shows that phase at 0.296 s.

### FAR-2997 role-bootstrap ordering check under failover

Confirmed holding. In the final failover run:

- The Compose entrypoint runs `python -m farna.db.bootstrap_role` before
  `/entrypoint.sh` (so before supervisord and the SAQ workers), and the
  lifespan re-runs it before/after migrations.
- At the first readiness 200: `dispatcher_reconcile` was `ok`
  (`last_run_at` on the new node) and `runner_health_probe` was `ok`;
  `saq_workers` was `ok` with live workers on both `runs` and `system`.
- 75 s later (after first 60 s system-cron ticks): `dispatcher_reconcile` `ok`
  (`last_run_at=08:11:01.735Z`, scanned=0, repaired=0, redis_errors=0) and
  `runner_health_probe` `ok` (`last_run_at=08:11:01.277Z`, orgs_probed=0).
- Zero occurrences of `password authentication failed` in the system-worker
  stderr log, the post-75s log, and the container log.

One benign observation: at the first readiness 200 the `saq_workers` fleet
detail briefly listed both the old and new container ids (the old worker's
Redis `worker_info` registration has a 90 s TTL); after 75 s only the new node
remained. Both queues were live throughout.

### Pooler

There is no connection-pooler component (PgBouncer or similar) deployed in the
Compose or Helm deployment shapes; the app connects directly to Postgres. The
database path was verified through the readiness `database` and `checkpointer`
checks (both `ok`; `database` latency ~135 ms at replacement readiness and
~61 ms in the native run). If a pooler is introduced later it must be included
in replacement timing.

## Beta targets (targets, not measurements)

Reference host for the targets: 4 vCPU, 16 GB RAM, SSD, local Docker engine,
same Linux install paths as measured. Numbers measured above were on a 16 vCPU
host, so these targets deliberately leave headroom.

| Target | Value | Basis and reasoning |
|---|---|---|
| **T1 — Compose cold install to ready** | **≤ 180 s p95** | from the first package command (`./init-env.sh`) to `/healthz/ready` 200, fresh volumes, excluding host OS/Docker setup and registry image pull. Measured 59 s on 16 vCPU; ~3x headroom for a 4 vCPU host. Registry pull (2.2 GB image) is additional and should be budgeted separately (~3 min at 100 Mbps). |
| **T2 — Compose node replacement to ready** | **≤ 120 s p95** | from the replacement start command to `/healthz/ready` 200 with the same data, all queues live and `dispatcher_reconcile`/`runner_health_probe` ok. Measured 50.0 s start-command→ready (51.1 s kill→ready) on 16 vCPU; ~2.4x headroom for a slower node. Stretch goal: ≤ 60 s once the no-op entrypoint migration chain and Python import cost are reduced. |
| **T3 — Native Linux cold install to ready** | **≤ 300 s p95** | from the first install command to `/healthz/ready` 200 on a clean host. Measured 357 s with the v0.4.10 bundle's own installer (299 s install + 57.8 s start-to-ready). The bootstrap-ordering fix in this change should remove ~18.9 s from first boot; reaching 300 s also requires cutting the 299 s install step (see proposals). |
| **T4 — Native Linux start (installed) to ready** | **≤ 60 s p95** | `farna-control start --detach` → `/healthz/ready` 200 (installed bundle, fresh data). Measured 57.8 s on 16 vCPU; the bootstrap-ordering fix is expected to bring the same path to ~39 s. |

Risks behind the targets:

- **Python import cost** is 28–32 s in Compose/failover and ~22 s in the native
  launcher on this host. It is the single largest block and scales with CPU
  speed; on a 4 vCPU host it could be 2–3x larger.
- **Fresh migration chain** is ~19–20 s in Compose and ~6 s in the native
  bundle run (different Python/installation paths).
- **Failover currently pays ~16 s of no-op entrypoint migration work** (alignment
  + snapshot check + `alembic upgrade heads` against an already-at-head schema).
- **Native installer install step** is 299 s, dominated by bundle
  verification/copy/extraction; it is larger than the whole boot.
- **The latest published bundle cannot be installed by current main** (missing
  `mxc/`), which blocks native T3 until a new bundle is published.
- **Windows/macOS native and Windows Compose** are unmeasured here; FAR-2785
  showed Windows bind-mount imports were catastrophic before the mount was
  removed, and the Windows native installer has no installed-base validation yet.

## Cheapest changes to hit the targets

### Implemented in this change (cheap and tested)

1. **Boot timing instrumentation** (`core/boot_timing.py`, wired into API
   lifespan, readiness, SAQ worker startup) — makes every subsequent change
   measurable on every boot; structured JSON, no secrets, fallback emission in
   worker processes without JSON logging configured.
2. **Role bootstrap before the app-role connectivity probe** (`api/main.py`):
   on a fresh native boot the app role does not exist yet, so
   `_verify_db_connectivity` failed three times through its 2 s/4 s backoff
   (~18.9 s observed) before `_run_migrations` created the roles anyway. The
   idempotent, fail-open `_run_bootstrap` now runs first. Covered by
   `tests/unit/api/test_boot_phase_order.py`. Expected saving ~18.9 s on native
   first boot (measured window; not re-measured end-to-end because a native
   bundle containing this change has not been cut).
3. **Validate an existing evidence key with the lightweight crypto module**
   (`launcher/evidence_key.py` imports `farna.core.crypto` instead of
   `farna.core.evidence_pack.signing`). The old import pulled the whole
   evidence-pack package `__init__` (~7 s; 7.25 s measured in isolation) on
   every restart/failover where the key file already existed. Measured failover
   step: 6.8–6.9 s before, 0.296 s after (~6.5 s saved).

### Proposed (not implemented here; cost in T-shirt size)

1. **Skip the no-op entrypoint migration chain when the database is at the
   image head** (`deploy/supervisor/entrypoint.sh`, `backend/entrypoint.sh`).
   Today a replacement node still pays alignment + snapshot check + Alembic
   no-op (~16.3 s measured on failover). An at-head fast-path in the entrypoint
   (using an alignment report token, preserving ADR 072 ordering) would remove
   most of that on failover/warm restarts. Cost **S/M**; touches the shared
   migration ownership path and tests.
2. **Reduce Python import cost** of `farna.api.main` (29–32 s Compose/failover,
   ~22 s native): precompile bytecode in the image (`python -m compileall`),
   lazy-import heavy route/engine modules, and trim package-init fan-out.
   Cost **M**; potential 10–20 s off every boot. Needs measurement after the
   change to prove the win.
3. **Cut the native installer install step** (299 s observed): profile the
   installer's verification + copy/extraction; verify/hash and extract in one
   pass and avoid redundant copying. Cost **M**; this is the largest absolute
   cold-install cost (bigger than start-to-ready).
4. **Publish a native bundle that includes `mxc/` (or make the installer's MXC
   check version-aware)** so the documented native install path works again.
   Cost **S** (release cut / installer guard), release-process owned.
5. **Eliminate duplicate role bootstrap calls** (now 3× per fresh boot: compose
   entrypoint + lifespan pre-connectivity + migrations pre/post). Cost **XS**;
   ~0.2 s per redundant call; worth doing only alongside entrypoint fast-path
   work.
6. **Investigate the native 6.4 s readiness-503 window** after `Application
   startup complete` (system worker/cron warm-up) — could tighten readiness
   boot grace or accelerate system-worker registration. Cost **S**; potential
   ~6 s off native start-to-ready.
