# Deployment Guide

## Which deployment to use

| Requirement | Use |
|-------------|-----|
| Server or production deployment, multiple operators, replicas, reverse proxy | **Docker Compose** (this guide's main path) |
| Workstation or single-machine evaluation on Linux, no Docker installed | **Native install** (`scripts/install.sh`, or on Ubuntu 22.04/24.04 `sudo apt install farna-control` from the signed apt repository at `https://apt.farna.dev`; see [Installing with apt](./system-requirements.md#installing-with-apt-deb-ubuntu-2204--2404)) |

The support split is deliberate: Compose is the server/production path
(vertical scaling, reverse proxy, observability stack), while the native
bundle is the workstation/evaluation path (self-contained, no container
runtime, per-user install root). The native path's requirements and
limitations are in [system-requirements.md](./system-requirements.md) and
the launcher command surface starts at `farna-control start`.

> **Deployment topology scope.** The Beta proven shape is Linux amd64, Docker
> Engine, Compose v2, one host, one runner. Higher-availability and multi-host
> topologies are deferred design work (PKG-10) and are not a Beta or v1
> supported topology or claim; see
> [Deferred topologies](./product-map/infra/deferred-topologies.md).

---

## Running from source (development only)

This is the develop-from-source path, not a deployment path. For a server or
production install use Docker Compose (*Docker Compose (single-server,
multi-user)* below); for a workstation evaluation use the native install
(`scripts/install.sh`, Linux only - requirements in
[system-requirements.md](./system-requirements.md)). The full local-development
setup is in [quickstart.md](./quickstart.md).

### Prerequisites

- Python 3.12-3.14 (the Docker images build on 3.14)
- PostgreSQL 16, 17 or 18 (the tested supported range; see [system-requirements.md](./system-requirements.md#postgresql-requirements))
- Redis 8+ (required for the SAQ task queue, scheduling, and coordination)

### Installation

```bash
cd backend
uv sync
```

### Configuration

Set environment variables in `.env`:

```env
DATABASE_URL=postgresql+asyncpg://farna_control_app:farna_control@localhost:5434/farna_control
DATABASE_ADMIN_URL=postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control
FARNA_CONTROL_SYSTEM_DATABASE_URL=postgresql+asyncpg://farna_control_system:farna_control@localhost:5434/farna_control
SECRET_KEY=<random-64-char-string>
FERNET_KEY=<random-44-char-base64>
```

The API connects as the least-privilege `farna_control_app` role and the
system worker's cross-org crons connect as `farna_control_system`; the API boot
creates both roles with the passwords in those URLs. Migrations and the role
bootstrap connect as the `farna_control` owner role through `DATABASE_ADMIN_URL`,
which must already exist (see [quickstart.md](./quickstart.md) for the local
compose database that creates it).

Generate the Fernet key with:

```bash
FERNET_KEY=$(openssl rand -base64 32)
```

### Running

```bash
# Apply database migrations first
uv run alembic upgrade heads

# Start the API server
uv run uvicorn farna.api.main:app --host 0.0.0.0 --port 8000
```

---

## Observability Stack

The local Docker Compose file includes an optional observability stack behind the `--profile observability` flag:

| Service | Image | Port | Purpose |
|---|---|---|---|
| `otel-collector` | `otel/opentelemetry-collector-contrib` | 4318 (HTTP), 4317 (gRPC) | Receives OTLP metrics, exports to Prometheus + file + console |
| `prometheus` | `prom/prometheus` | 9090 | Metrics store with 7-day retention |
| `grafana` | `grafana/grafana` | 3000 | Pre-provisioned dashboards + Prometheus datasource |

### Start

The local compose file – like the root `docker-compose.yml` – refuses to start
without a valid `FERNET_KEY` (compose prints
`required variable FERNET_KEY is missing a value` and the generation command).
Generate the key once and put it in `.env` at the repo root:

```bash
printf 'FERNET_KEY=%s\n' "$(uv run --with cryptography --no-project python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")" > .env
docker compose -f docker-compose.local.yml --profile observability up -d
```

### URLs

| Service | URL | Credentials |
|---|---|---|
| Grafana | http://localhost:3000 | `admin` / `admin` |
| Prometheus | http://localhost:9090 | – |

### Configuration

Files are in `configs/`:

| File | Purpose |
|---|---|
| `configs/otel-collector.yml` | OTel Collector pipeline: OTLP receiver → batch → Prometheus + debug + file exporters |
| `configs/grafana/datasources/prometheus.yml` | Pre-provisioned Prometheus datasource pointing at `http://prometheus:9090` |
| `configs/grafana/dashboards/dashboard.yml` | Dashboard provider that loads JSON models from `configs/grafana/dashboards/` |

Pre-built Grafana dashboards are loaded automatically from `configs/grafana/dashboards/`:
- `pipeline-performance.json` – run durations, volumes, error rates
- `hitl-review.json` – HITL gate activity, review speed, approval rates
- `cost-tracking.json` – LLM spend by org/model/pipeline

### OTel Integration

To send metrics from your application, configure its OTLP exporter to point at:

```
http://localhost:4318
```

Set the `OTEL_EXPORTER_OTLP_ENDPOINT` environment variable:

```env
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
```

The shipped exporters are HTTP/protobuf, so they POST to 4318 (`/v1/traces`,
`/v1/metrics`). The collector also exposes a gRPC receiver on 4317 for gRPC-only
clients; a 4317 endpoint is not valid for these settings.

---

## Health watchdog (Docker Compose)

The root `docker-compose.yml` ships a **`watchdog` service** - a [Gatus](https://gatus.io)
instance that runs **by default**, so `docker compose up -d` starts it along with
the rest of the stack. It exists for the one failure Farna Control cannot report about
itself: Farna Control being down. (Like the rest of that file it needs a valid
`FERNET_KEY` in `.env` - see the README quick start.)

| | |
|---|---|
| **What it monitors** | `GET http://backend:8000/healthz/ready` over the compose network, asserting **both** the HTTP status (`200`) **and** the body's top-level `status` (`ok`) |
| **Why both** | `/healthz/ready` answers `200` with `"status": "degraded"` when a non-gating sub-check is degraded, and only answers `503` for `"unavailable"` - a status-code-only check would pass exactly the degradation it is there to catch |
| **Cadence** | every 60s; alerts after **3 consecutive failures** (~3 minutes, so one blip does not page you), clears after **2 consecutive successes**, and sends a *resolved* message so an outage has a visible end |
| **Dashboard** | <http://127.0.0.1:8082> (loopback-only, like every other published port in this file) |
| **Health** | the service has its own Docker healthcheck, so a wedged watchdog shows as `unhealthy` in `docker ps` |
| **Config** | [`deploy/watchdog/`](../deploy/watchdog/) - config-as-code, mounted read-only into the container |

### Enabling email alerting

Monitoring is on from the first `up`. **Email alerting is off until you set the
SMTP variables** - the same ones the app already uses for HITL email alerts, so
one SMTP setup serves both:

| Variable | Required for watchdog alerts | Purpose |
|---|---|---|
| `SMTP_HOST` | **Yes** | SMTP server hostname |
| `SMTP_PORT` | **Yes** | SMTP server port (e.g. `587`) |
| `EMAIL_FROM` | **Yes** | From-address |
| `ALERT_EMAIL_TO` | **Yes** | Comma-separated recipients |
| `SMTP_USERNAME` | Only if your server requires auth | SMTP username |
| `SMTP_PASSWORD` | Only if your server requires auth | SMTP password |

Leaving all of them unset is a **supported state, not a misconfiguration**: the
watchdog still starts, still probes, still updates the dashboard - it just never
sends mail. It says so once at startup, rather than failing silently:

```text
watchdog: email alerting DISABLED (not set: SMTP_HOST SMTP_PORT EMAIL_FROM ALERT_EMAIL_TO). Monitoring is ON - ... set those variables to enable email alerts (see docs/deployment.md).
```

Gatus adds its own confirmation on the next line
(`Ignoring provider=email due to error=from and to fields are required` when off,
`configuredProviders=[email]` when on), so the state is visible in
`docker compose logs watchdog` either way. Nothing about the missing credentials
can stop the container: with them absent the service starts, runs, and reports
health normally.

Two caveats on the values themselves (both are Gatus behavior, verified against
the pinned image):

- A literal `$` in a value must be written `$$` - Gatus expands `${VAR}` in the
  config before parsing it, and treats a lone `$` as a variable reference.
- Because expansion happens *before* YAML parsing, a `"` or `\` inside
  `SMTP_PASSWORD` would break the parse. Use a password without those characters
  (or escape them for YAML).

### Notes

- The watchdog does **not** `depends_on` the backend - it has to start when the
  backend does not, because reporting that is its job.
- The config lives in [`deploy/watchdog/config.yaml`](../deploy/watchdog/config.yaml);
  edits apply on the next `docker compose up -d watchdog` (the file is mounted,
  so no rebuild is needed).
- Scope: the root `docker-compose.yml` and the production compose
  (`deploy/compose/docker-compose.prod.yml`). The two probe different targets:
  the production compose runs the all-in-one image, so it probes
  `GET http://farna-control:80/healthz/ready` (service `farna-control` behind nginx on port
  80 - uvicorn's own `127.0.0.1:8000` is loopback-bound inside the container),
  and its dashboard is loopback-bound at `127.0.0.1:8083`. The Helm chart does
  not have it.

---

## TLS / HTTPS

For production, terminate TLS at a reverse proxy:

**nginx:**
```nginx
server {
    listen 443 ssl;
    server_name farna-control.example.com;

    ssl_certificate     /etc/ssl/certs/modulo.crt;
    ssl_certificate_key /etc/ssl/private/modulo.key;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

**Caddy** (automatic TLS):
```caddyfile
farna-control.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Set `FARNA_CONTROL_PUBLIC_URL=https://farna-control.example.com` so OAuth redirect URIs and
WebSocket connections use the correct origin.

---

## Migration

The `farna-control migrate` CLI tool exports, imports, and verifies organization data
between Farna Control instances. It is installed as a console script entry point.

### Authentication

Authentication is required for all commands. Provide an admin-level JWT:

```bash
farna-control migrate --token <admin-jwt> export-org <org-id>
```

Or set the `FARNA_CONTROL_ADMIN_SECRET` environment variable (bypasses JWT validation):

```bash
export FARNA_CONTROL_ADMIN_SECRET=<shared-secret>
farna-control migrate export-org <org-id>
```

The token can also be passed via `FARNA_CONTROL_ADMIN_TOKEN` environment variable.

### Commands

#### export-org

Export all org-scoped data (users, pipelines, runs, audit events, library
primitives, connector instances, model backends) as a JSONL bundle with
per-record SHA-256 hashes.

```bash
farna-control migrate export-org <org-id> --output ./backup.jsonl
```

Partial export:

```bash
farna-control migrate export-org <org-id> --output ./pipelines.jsonl --pipelines-only
farna-control migrate export-org <org-id> --output ./users.jsonl --users-only
```

#### import-org

Import from a previously exported JSONL bundle. Conflict resolution strategies:

| Strategy     | Behavior |
|--------------|-----------|
| `skip`       | Leave existing records untouched (default) |
| `overwrite`  | Replace existing records with imported values |
| `merge`      | Only fill null/empty fields on existing records |

```bash
farna-control migrate import-org <org-id> --input ./backup.jsonl --on-conflict merge
```

Partial import:

```bash
farna-control migrate import-org <org-id> --input ./pipelines.jsonl --pipelines-only
```

#### verify-export

Re-compute hashes on an export file and compare against the stored export hash.

```bash
farna-control migrate verify-export <org-id> --input ./backup.jsonl
```

### Output Format

The export is a JSONL file where:

- **Line 1**: Metadata header with version, export timestamp, and aggregate
  SHA-256 hash of the entire bundle.
- **Subsequent lines**: One JSON object per record, with keys:
  - `__table__` – table name (e.g. `"users"`, `"pipelines"`)
  - `id` – record primary key (string-formatted UUID)
  - `data` – full column data for the record
  - `__hash__` – SHA-256 of the sorted serialized `data`

### Progress Bars

All long-running operations (export, import) display progress bars via `tqdm`,
showing per-table and per-row progress.

### Error Handling

- Import errors are counted per-table (reported as `errors` in the summary).
- Verification exits with code 1 on hash mismatch.
- Admin auth failures exit with a descriptive message.

---

## Break-Glass Admin Recovery Deploy Gate

The break-glass enforcement ships in two deliverables – **(A)** last-admin
prevention + operator role + migration, **(B)** CLI + login-hook consumption +
SQL-predicate deny. The (B) deploy carries a one-time precondition:

1. **Zero live break-glass rows.** Run `farna-control break-glass status --all`
   before deploying (B). A non-zero exit (`5`) means a live row exists –
   resolve it (`deactivate` / `deactivate --force`) before deploying. See
   `docs/operations/break-glass-admin-recovery-runbook.md`.
2. **Expired rows must NOT block deploys.** A row past `break_glass_expires_at`
   is deny-covered by the enforcement code itself; it is a hygiene item for
   the daily sweep, not a deploy blocker.

From (B) onward the daily `status --all` sweep (§8 of the runbook) is the
ongoing monitoring surface.

---

## CORS Configuration

Cross-Origin Resource Sharing (CORS) is configured via environment variables.

**`CORS_ORIGINS`** – Comma-separated list of allowed origins:

```env
CORS_ORIGINS=http://localhost:5173,https://farna-control.example.com
```

Each origin must be a full origin including scheme and host, without a trailing slash:
- ✅ `https://farna-control.example.com`
- ❌ `https://farna-control.example.com/`
- ❌ `*`

**`CORS_MAX_AGE`** – Preflight cache duration in seconds (default: `600` / 10 minutes):

```env
CORS_MAX_AGE=3600
```

### Security recommendations

1. **Never use `*` (wildcard) in production.** If `debug=False` and `CORS_ORIGINS` contains `*`, startup will reject the configuration. Wildcard origins prevent browsers from sending credentials and bypass the security model entirely.
2. **Always explicitly list your frontend origins.** Include both the exact development URL (`http://localhost:5173`) and the production URL (`https://app.farna-control.example.com`).
3. **No trailing slashes.** Origins with trailing slashes are rejected at startup.
4. **Per-origin method restrictions** are not supported by the underlying Starlette CORSMiddleware. The allowed methods (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`) apply uniformly to all origins. If per-origin method control is required, configure it at the reverse proxy layer.
5. **CORS is enforced by the browser, not the server.** It does not protect against direct API calls from server-side or non-browser clients. Use authentication and rate limiting for API security.

---

## Scaling the executors

This section states the executor scaling model exactly as it stands, separating
what is proved from what is not. It applies to every deployment mode; the
worker roles are the same whether they run under one container's `supervisord`
(the all-in-one image) or as separate `saq-runner` / `saq-system` Deployments
(Helm / the split-service Compose files).

**Default runs-worker count (FAR-3543).** The default deployment runs **two
`saq-runs` workers** and **one `saq-system` worker**:

- the native launcher starts two `saq-runs` children plus one `saq-system`
  child; `SAQ_RUNS_WORKER_COUNT` defaults to `2` (range 1-4) and
  `SAQ_RUNS_WORKER_INDEX` is set per runs child;
- the root `docker-compose.yml` and `docker-compose.local.yml` set the
  `saq-runner` service to `deploy.replicas: ${SAQ_RUNS_WORKER_COUNT:-2}` and
  pass the same count to the worker; set `SAQ_RUNS_WORKER_COUNT=1` in the
  project `.env` to run one;
- the packaged all-in-one image runs `saq-runs` and `saq-runs-2` under
  supervisord beside the unchanged single `saq-system` program.

Helm's `saqRunner.replicaCount` default and Fly's single machine stay at **1**.
A Helm install can be configured with two runner pods against one shared Docker
endpoint — deferred topology design evidence (PKG-10), not a Beta or v1
supported topology. Its kind rehearsal across two distinct nodes behind a
filtered socket proxy or a TLS-only remote Docker engine, with injected and
crash-induced orphan reclamation, is recorded as design evidence only (see
*What has been exercised today*). A
second rehearsal runs two releases (the primary release plus a
`saqRunnerOnly: true` runner-only release) on two distinct kind nodes against
two distinct Docker engines while sharing Postgres, Redis, one `runs` queue and
one `FARNA_CONTROL_RUNNER_MACHINE_ID`; a harness for two releases on two
explicit Linux SSH hosts at the same clean checkout revision and tree (`--mode separate-hosts`)
exists with unit tests, but runners on separate physical machines remain
unproven live (no second independent Docker host is available here or in CI)
and distinct engines inside one release remain unsupported. The native launcher defaults every SAQ worker's Postgres pool
to 20 (both runs workers plus the system worker), and the root, local, prod and
coexistence Compose files default every SAQ worker to 20 (Settings' 65 default
is sized for Fly's larger Postgres). In both the native and the
Compose/all-in-one stacks the three SAQ worker pools total 60 (3 x 20), plus
the API's 30-connection pool ceiling (20 + 10 overflow) = 90 <= the bundled
Postgres `max_connections=100`; the system cron engine's separate pool
(30-connection ceiling, ~1 real) fits in the remaining headroom. An operator
`SAQ_WORKER_DB_POOL_SIZE` value in `config.env` or the environment overrides the
native default. Raising `SAQ_RUNS_WORKER_COUNT` to 4 requires a higher Postgres
`max_connections` / pool sizing.

An existing native or root/local Compose deployment gains the second runs
worker on upgrade unless pinned to 1 (`SAQ_RUNS_WORKER_COUNT=1` in the native
launcher's `config.env` or the project `.env`). The packaged all-in-one image
always starts both in-image runs programs.

**Two queues, two roles.**

- `saq-runs` (`runs_settings`, queue `runs`) executes pipeline runs. A worker
  claims a `pending` run atomically (`claim_run_async`), executes the LangGraph
  pipeline, and any `sandbox_agent` node provisions a workspace through the
  runtime provider bound by the pipeline's Environment Profile.
- `saq-system` (`system_settings`, queue `system`) owns the system cron
  schedule: `fire_due_triggers` (every cron and polling trigger),
  `dispatcher_reconcile`, retention, and the other cross-org crons.

**What a second runner worker does.** A second `saq-runs` process is an
independent consumer of the same `runs` Redis queue. SAQ's atomic dequeue hands
each job to exactly one worker, and the run claim is at-most-once regardless of
how many workers are polling, so two runner workers add concurrent run capacity
without double-executing a run. The per-org ceiling on concurrent sandbox
dispatches is enforced by the atomic capacity gate
(`farna.core.runner_capacity.acquire_runner_dispatch_slot`), which is scoped
per organisation (`sandbox_concurrency_limit`) and counts live dispatch markers
rather than containers. The deployment-wide local-agent concurrency total
(`FARNA_CONTROL_MAX_LOCAL_CONCURRENCY`) is split across the runs workers by
`SAQ_RUNS_WORKER_COUNT` and `SAQ_RUNS_WORKER_INDEX`, so adding a worker does not
multiply that total. With `SAQ_RUNS_WORKER_INDEX` set, each worker gets
`total // count` plus one for the first `total % count` workers. Identical
Compose replicas share one environment and carry no index, so each replica gets
the floor `total // count` instead; the replicas then never exceed the total
while the total is at least the worker count. Every worker is clamped to at
least 1, so a total below the worker count yields one per worker — lower
`SAQ_RUNS_WORKER_COUNT` to reduce it. An invalid value at a resolution rung is
skipped in favour of the next source (runtime override, environment, Settings,
default 2); the admin runtime-config route rejects non-integers and values
below 1.

**What has been exercised today.**

- **Two real runner workers, one queue, one engine, one cap**, end to end
  (FAR-3278; `backend/tests/docker/test_two_runners_capacity_e2e.py`). The proof boots
  Postgres and Redis, runs the real migration chain, starts two
  `python -m saq farna.core.saq_worker.runs_settings` worker processes (each with
  its own log file) on the one `runs` queue, and queues four runs behind an
  organisation runner cap of 2. It asserts from observable evidence, not from
  code reading:
  - the live dispatch-marker population (`runs.sandbox_dispatch_state` on
    `running` rows, tombstone-excluded - exactly the gate's own population)
    reaches the cap and never exceeds it;
  - all four runs reach `complete`;
  - the Docker engine records exactly ONE workspace-container create per run
    id (`farna-control.run.id`) and never more than the cap of them alive at
    once, so no run gets a second workspace;
  - at least one attempt is durably recorded as a capacity refusal
    (`run_attempts.terminal_reason = 'reset'`, `error_code = 'capacity.org'`),
    which is what proves the cap was binding rather than merely idle;
  - no live dispatch marker survives the terminal transition or the shipped
    `reconcile_runner_dispatch_markers` sweep;
  - two DISTINCT worker identities consumed the jobs (both registered in
    `saq:runs:stats` and both stamped on job payloads).

  It runs in the reusable Runner CI harness workflow as the `two-worker-capacity`
  job: on the weekly backstop schedule, and whenever a change touches the test's
  own inputs (`test_two_runners_capacity_e2e.py`, `_two_worker_harness.py` or the
  shared `_backend_stack.py`). It is not run on an ordinary runner-surface PR,
  because it is minutes of real Docker work.
- **A native Linux install runs two local MXC profiles plus a Docker runner under
  one org cap, on the launcher's default two `saq-runs` workers** (`scripts/linux/native-runner-matrix.sh`,
  `backend/tests/native/test_native_runner_matrix.py`). The proof installs the
  real built bundle through the trusted checked-out `scripts/install.sh
  --from-file` (never an installer extracted from the tarball, so the signed
  manifest is verified against the repo's trusted key), boots it, and drives the
  installed app over its API, database and Docker engine. The native launcher
  starts two `saq-runs` workers by default (`SAQ_RUNS_WORKER_COUNT` unset,
  Settings default 2; children `saq-runs` and `saq-runs-2`), and each worker
  gets the deployment-wide local concurrency total (default 2) split by
  `effective_local_concurrency` into an effective per-worker semaphore of 1,
  host total 2. The test asserts that topology and split from runtime product
  records (`farna-control status --json` reports both workers alive with
  distinct pids; each worker's `/proc/<pid>/environ` carries
  `SAQ_RUNS_WORKER_COUNT=2` and its own `SAQ_RUNS_WORKER_INDEX` 0/1 with no
  local-concurrency override; the split resolves to 1 per worker, host total 2).
  It separates sampled observations from deterministic assertions:
  - with an org `sandbox_concurrency_limit` of 2 and four `sandbox_agent` nodes
    across two local MXC environment profiles, triggered in two stages: an
    admission batch of exactly `cap` (2) runs is triggered concurrently first
    (it cannot all-park: each claim-time admission snapshot excludes its own row
    and counts at most `cap - 1` other claimed runs, below the cap); once its
    live dispatch markers are read from the database holding the cap, the
    remaining runs are triggered into the held cap. *Sampled maxima* (0.2s DB
    poll, 0.2s `/proc` poll): the live dispatch-marker population reached 2 and
    was never sampled above 2, at most 2 real bundled-executor processes
    (`<install_root>/mxc/lxc-exec`) were seen overlapping, and no single worker
    parent pid ever overlapped more than its effective per-worker limit of 1
    (both admission runs may land on the same worker, so this scenario asserts
    the org-cap upper bound; the exact host total of 2 is proved by the
    cap-absent scenario below, where both workers are forced to hold work).
    *Read from product records (deterministic):* the overflow runs were waited
    into the sustained parked state `runs.status='pending'` with
    `runs.error_code='org_capacity_limited'` (held for the ~300s re-dispatch
    TTL); after completion every parked run had `claim_count >= 2` and the
    admission batch had `claim_count == 1`, so the parked set is exactly the
    re-claimed set; every run recorded exactly one execution-attempt row (the
    completed one), so no run started while the cap was full; all four completed,
    each executed once in its own workspace, both profiles were used, and no
    marker leaked after terminal or after the shipped reconciliation sweep
    cleared a seeded terminal marker;
  - the capacity-parked runs completed after roughly 300s; the fast re-dispatch
    path is the shipped `dispatcher_reconcile` cron, whose per-row job gate
    waits for the denied attempt's finished SAQ job record to expire
    (`SAQ_RUN_TTL` hard-coded 300s in `dispatch.py`, finish-origin) plus the 60s tick
    (`stale_run_recovery_sweep` is a slower backstop: 5-minute sweep with a
    12-minute stranded-redispatch TTL, up to ~17 minutes). The test asserts the
    parked and re-claimed records and the completed end state, not the cron
    invocation;
  - with the org cap absent (key removed; the default flag
    `RUNNER_CAPACITY_GATE_ENABLED=false`) the org gate is OFF - the sampled live
    dispatch-marker population reached 5 (above the absent-key default of 4,
    proving no default gate enforced), with no capacity denial or park, and
    every run's `claim_count` stayed 1 (no re-claim). The matrix pins
    `SAQ_WORKER_CONCURRENCY=3` (an operator setting), so the two workers offer 6
    SAQ job slots: all five runs are claimed at once while no single worker can
    hold more than 3, so by pigeonhole BOTH workers take work (the runs'
    `claimed_by` records name exactly the two runs-worker identities). Each
    worker's effective per-worker semaphore of 1 bounded its overlapping bundled
    executor processes at 1 (parent-pid attribution), and the sampled `/proc`
    host peak reached exactly 2 with the two distinct worker parent pids - the
    sum of the two per-worker limits, the two-worker host total;
  - on the same install the launcher discovered the local Docker engine at boot
    and set `FARNA_CONTROL_DOCKER_HOST`; the seeded Bundled Runner (Docker)
    profile executed a `sandbox_agent` node in a real workspace container
    (engine-recorded create, start, in-container exec, then teardown); one
    local MXC node and one Docker node ran under cap 2 (both claimed once), and
    under cap 1 the local run was admitted first, the Docker run was triggered
    while the local live marker held the cap, waited into the parked state
    (`pending` + `org_capacity_limited`), re-claimed after the TTL, and the two
    executions never overlapped - the shared cap counts both `local` and
    `runner_docker` dispatches;
  - the atomic `acquire_runner_dispatch_slot` gate itself is asserted
    provider-agnostically in
    `backend/tests/integration/test_runner_capacity_gate.py`, including an
    over-cap `local` dispatch denial that commits no marker.

  It runs in `.github/workflows/native-runner-matrix.yml` **post-merge only**:
  on push to `main` touching the workflow, proof scripts/tests, the dispatch
  guard, or the product inputs named in the workflow's `push.paths` filter; on
  the weekly schedule; and on manual `workflow_dispatch` on
  `main`. It never runs on `pull_request`; the bundle job receiving the signing
  secret is gated to `refs/heads/main`, and a standalone `dispatch-guard` job
  fails any manual dispatch from another ref instead of letting it conclude
  success with the bundle and matrix jobs skipped. The native launcher starts
  two `saq-runs` workers by default (`SAQ_RUNS_WORKER_COUNT` unset, Settings
  default 2; range 1-4) and the proof above exercises that default split; two
  or more runs workers on one native install are no longer out of scope.
- The capacity gate admits at most `sandbox_concurrency_limit` concurrent
  sandbox dispatches even when independent database sessions race it, with
  per-org isolation (`backend/tests/integration/test_runner_capacity_gate.py`).
- A Docker-marked suite proves one workspace container provisions, is isolated
  from the socket proxy, and round-trips through it.
- The Helm chart renders `saqRunner.replicaCount` into the `saq-runner`
  Deployment and defines no HorizontalPodAutoscaler for `saq-runner` (the HPA
  template targets only the backend and frontend), so a fixed runner replica
  count is the supported Helm shape.
- **Two Helm `saq-runner` replicas across nodes behind one filtered Docker
  socket proxy** (`scripts/helm-runner-replicas-test.sh`, wired into
  `.github/workflows/helm-runner-replicas.yml`). A throwaway three-node kind
  cluster (control-plane plus two workers) installs the chart at
  `saqRunner.replicaCount: 2` with a required pod anti-affinity on
  `kubernetes.io/hostname`, real backend/frontend images, real Postgres and
  Redis, and a test-only privileged Docker-in-Docker engine paired with the
  digest-pinned filtered `docker-socket-proxy` in the same pod. The engine
  listens only on a Unix socket; the proxy runs the compose allowlist
  (containers, exec, images, ping/version/info) plus `EVENTS=1` for the rehearsal's
  container-create observer with no other widening, under the supported
  `docker-socket-proxy:2375` name, with no insecure-endpoint allowance on the
  chart workloads. Four runs are queued behind an org cap of 2. Observed on
  dev-1 2026-12-22: cluster has three nodes, the two runner pods are Running and
  Ready on distinct `nodeName` values; two distinct worker identities in Redis
  `saq:runs:stats` and on job payloads; peak live dispatch markers 2 and peak
  concurrent workspace containers 2 (never above the cap); one attempt durably
  recorded as `capacity.org` reset with parked rows reclaimed; every run had
  exactly one workspace-container create and one completed attempt and reached
  `complete`; every workspace attached only to the dedicated workspace bridge
  and every container create carried the expected
  `FARNA_CONTROL_RUNNER_MACHINE_ID` label value `helm-replica-proof`; zero
  dispatch markers and zero workspace containers remained after completion.
  A denied `GET /networks` through the proof proxy returned HTTP 403 (recorded
  as `socket_proxy_denied_status` in the evidence), proving the proxy filter is
  active rather than an open passthrough.
  An old orphan container carrying that shared machine-id label and a foreign
  machine-id container were then injected from a runner pod: the deployed
  `saq-system` reconciler destroyed the shared-machine-id orphan (the Redis
  reconciler stats record the sweep), the foreign-machine-id container survived,
  and zero injected containers remained after cleanup. The chart default remains
  `saqRunner.replicaCount: 1`; an operator opting into two replicas must give
  `backend`, `saqRunner` and `saqSystem` one shared Docker endpoint, one shared
  `FARNA_CONTROL_RUNNER_MACHINE_ID`, and a pre-created workspace bridge (see the
  chart README "Running multiple `saq-runner` replicas"). Run the proof locally
  with `bash scripts/helm-runner-replicas-test.sh --evidence-dir /tmp/helm-runner-replicas-evidence`
  (allow for the five-minute reconciler tick; socket-proxy mode also runs the
  crash-induced orphan proof described below). The three kind-hosted CI jobs
  run on `ubicloud-standard-4`: all three failed on `ubicloud-standard-2` at
  `kind load` with `no space left on device` importing the dependency image
  archive (observed 2026-12-28), so the smaller runner cannot hold the built
  backend/frontend images together with the three kind nodes.
- **TLS-only remote Docker endpoint inside the Helm runner-replica kind rehearsal**
  (`scripts/helm-runner-replicas-test.sh --mode tls`, the `runner-tls` job in
  `.github/workflows/helm-runner-replicas.yml`). Observed on dev-1
  2026-12-23: a throwaway three-node kind cluster (control-plane plus two
  workers) with two `saq-runner` pods on distinct `nodeName` values and a
  test-only privileged Docker-in-Docker engine running `dockerd --tlsverify` on
  TCP port 2376 with a generated proof CA, server certificate and client
  certificate, no socket proxy and no plaintext TCP listener. The proof creates
  the chart's `docker.tls.existingSecret`, installs with
  `docker.tls.enabled=true` and `FARNA_CONTROL_DOCKER_HOST=tcp://docker-tls-engine:2376`
  on `backend`, `saqRunner` and `saqSystem`, and asserts each pod carries
  `DOCKER_TLS_VERIFY=1`, `DOCKER_CERT_PATH=/etc/docker/certs`, the read-only
  Secret mount (`ca.pem`, `cert.pem`, `key.pem`) and no
  `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT`. Observed: a verified TLS
  request to `/version` returned HTTP 200 with Docker version `28.5.2`; a
  request without the chart-mounted client certificate was rejected
  (`TLSV13_ALERT_CERTIFICATE_REQUIRED`), a client not trusting the proof CA was
  rejected (`CERTIFICATE_VERIFY_FAILED`), and cleartext HTTP to port 2376 was
  rejected with HTTP 400. The same capacity assertions held over TLS: peak live
  dispatch markers 2, peak concurrent workspace containers 2, one attempt
  durably recorded as `capacity.org` reset, one workspace create and one
  completed attempt per run, all four runs `complete`, dedicated workspace
  network only, expected `FARNA_CONTROL_RUNNER_MACHINE_ID` label
  `helm-replica-proof`, zero remaining markers/containers. The injected orphan
  was destroyed by the deployed `saq-system` reconciler (reconciler stats
  `scanned: 1`, `orphans_destroyed: 1`), the foreign-machine-id container
  survived, and zero injected containers remained after cleanup.
- **Crash-induced workspace leakage reclaimed by the deployed reconciler**
  (socket-proxy mode of the same proof). Observed on dev-1 2026-12-23: the proof
  seeded a real run with a long-running node, confirmed its workspace container
  (run label, shared machine-id label, creation marker) and matching SAQ worker
  hostname, then force-deleted the runner pod hosting that run
  (`kubectl delete pod --grace-period=0 --force`) mid-run and confirmed the
  workspace container survived as an abandoned container. The harness
  terminalized that run row and revoked its per-run API key so the separate
  run-seal sweep could not race the orphan reconciler. The deployed
  `saq-system` reconciler destroyed the real abandoned workspace at age
  513.831s (configured 300s grace, five-minute cron tick; reconciler stats at
  `2026-12-23T15:00:05Z`: `scanned: 1`, `orphans_destroyed: 1`); a
  foreign-machine-id container survived, and zero proof containers remained
  after cleanup. In the same run the injected-orphan proof also passed
  (destroyed 198.5s after injection, foreign container survived, zero left).
- **Two Helm runner pods reaching distinct Docker engines**
  (`python3 deploy/kind/verify_helm_runner_replicas.py --mode distinct-engines`,
  the `runner-distinct-engines` job in
  `.github/workflows/helm-runner-replicas.yml`; `.sh` wrapper takes the same
  `--mode distinct-engines`). Observed on dev-1 2026-12-24: one throwaway
  three-node kind cluster (control-plane plus two workers) with two privileged
  Docker-in-Docker engines in separate namespaces, each behind its own filtered
  `docker-socket-proxy`; the primary `farna-control` release in
  `farna-helm-runners` (backend, frontend, one `saq-system`, one runner) and a
  `saqRunnerOnly` `farna-control-runner-b` release in `farna-helm-runners-b`
  (one runner Deployment and pod only) shared one Postgres, one Redis, one
  `runs` queue and `FARNA_CONTROL_RUNNER_MACHINE_ID=helm-replica-proof`. The
  two runner pods ran on distinct worker nodes (`...-worker`, `...-worker2`),
  both configured `FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375`
  with each namespace's proxy Service pointing at its own engine; each runner's
  engine probe returned a distinct engine ID matching the engine pod behind its
  Service (`069d573a-4216-4b58-b2ea-88d56e611559` and
  `72d99d2b-51d3-4454-b8f0-76f1b526dd82`, Docker 28.5.2). Both proxies denied
  `GET /networks` with HTTP 403. With the org cap of 2 and each runner at
  `SAQ_WORKER_CONCURRENCY=1`, peak live dispatch markers was 2 and peak
  concurrent workspace containers was 2 across the two engines (never
  exceeded); all four runs completed with exactly one completed attempt and one
  workspace-container create each (two on engine A, two on engine B), every
  workspace attached only to the dedicated workspace bridge and carried the
  expected machine-id label, and zero workspace containers remained on either
  engine. An expired shared-machine-id orphan injected on engine A was
  destroyed by the primary `saq-system` reconciler after 213.582s
  (`scanned: 1`, `orphans_destroyed: 1`) while a foreign-machine-id container
  survived; an expired shared-machine-id container and a foreign-machine-id
  container injected on engine B before the same sweep both survived it (the
  single reconciler is scoped to engine A) and were cleaned by the harness with
  zero peer containers left. Run locally with
  `python3 deploy/kind/verify_helm_runner_replicas.py --mode distinct-engines --evidence-dir /tmp/helm-runner-distinct-engines-evidence2 --cluster-name helm-runner-distinct-engines-proof2`
  (allow ~13 minutes including image builds).

**Separate-host harness (FAR-3584), not yet live-proven.**
`python3 deploy/kind/verify_helm_runner_replicas.py --mode separate-hosts`
(module `scripts/verify_helm_runner_replicas_separate_hosts.py`) implements the
two-host topology over two explicit SSH targets. Both hosts must be Linux hosts
with `/etc/machine-id`, a local Docker daemon and a **clean** repository checkout
at the **same clean checkout revision and tree** (matching git HEAD SHA and
`HEAD^{tree}`; dirty checkouts are refused); each host builds the backend and
frontend images and the harness records their actual Docker image IDs as
observations (they need not match across independent builds). It requires
`--host-a`, `--host-b`, both with the repository checked out (`--host-a-repo`,
`--host-b-repo`), advertised IP literals (`--host-a-address`,
`--host-b-address`, defaulting to each endpoint's host part only when that host
part is itself an IP literal; shorthand IPv4 literals are canonicalized), SSH
ports and a cluster base name. It runs the primary release
(`farna-control`) with Postgres and Redis on Host A, a `saqRunnerOnly` runner
release (`farna-control-runner-b`) on Host B whose chart values point at Host
A's advertised Postgres (host port 15432 -> node port 30432) and Redis (host
port 16379 -> node port 30379), and a NodePort for Host B's filtered Docker
socket proxy (host port 22375 -> node port 30375) so Host A's backend can
observe Host B's engine. Host-port mappings bind the advertised IP literal (not
`0.0.0.0`); the mapped NodePorts bind cluster-wide inside each kind cluster and
Redis is unauthenticated, so this proof requires a private or tailnet network
with an external firewall boundary. Each runner keeps
`FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375` inside its own
cluster, both use `FARNA_CONTROL_RUNNER_MACHINE_ID=helm-replica-proof`, and each
cluster runs its own privileged Docker-in-Docker engine. The harness refuses
loopback (including IPv4-mapped IPv6 and shorthand forms), unspecified or
same-host endpoints before any cluster command, refuses non-Linux hosts and
endpoints whose SSH probes report the same `machine-id` or the same host Docker
daemon id, and deletes both kind clusters in teardown even after a failed phase
(`--keep` leaves them and records `kept`). Unit tests cover endpoint validation
and refusal, input and SSH key/known_hosts validation, host identity
validation, cross-host clean-checkout and revision/tree identity, clean-up and
teardown after phase failure, plan and chart-value rendering, evidence
validation and workflow structure; the live flow itself has not been observed
because no second independent Docker host is available (see the blocker
below).

**Observed blocker for the live separate-host proof (2026-12-24).** The
workstation has one Linux host and one Docker daemon: `docker context ls`
lists only the default `unix:///var/run/docker.sock` context, and `docker info`
reports a single daemon id. No second independently reachable Docker host is
configured or authorized for this task, and GitHub-hosted
`ubicloud-standard-4` runners are likewise single VMs with one Docker daemon
and no provisioned external host credentials. Observed locally:
`python3 deploy/kind/verify_helm_runner_replicas.py --mode separate-hosts
--host-a dev@localhost --host-b dev@127.0.0.1 --host-a-repo /home/dev/Farna
--host-b-repo /home/dev/Farna --evidence-dir /tmp/far3584-refusal` exited 1
with `refusing loopback or local SSH host endpoint ...; the separate-hosts
proof requires two distinct machines`, and an identical-host pair exited 1 with
`refusing the same SSH host for both endpoints`; no matrix evidence was
written. The dedicated workflow `.github/workflows/helm-runner-separate-hosts.yml`
is dispatch-only with required host/checkout inputs and fixed concurrency, and
requires both `SEPARATE_HOSTS_SSH_KEY` and `SEPARATE_HOSTS_KNOWN_HOSTS` (pinned
known_hosts entries for both hosts, rejecting marker lines). It validates
inputs before any SSH use and
has no remote cluster-deletion step; the harness owns teardown. It has not been
run. Manual run instructions are in the Helm chart README section "Runner
replica rehearsal (kind)".

**What is not yet proved (deferred).**

- A **live** result for runner workers on **separate physical machines**. All
  observed proofs above run on one physical host (dev-1 or the
  GitHub-hosted `ubicloud-standard-4` runner); kind nodes are containers on
  that host's one Docker daemon, not separate physical machines. The
  `--mode separate-hosts` harness and its unit tests are ready (Linux hosts,
  same clean checkout revision and tree, recorded image IDs, pinned known
  hosts), but no second host was available to run it (observed blocker above).
- Distinct Docker engines **inside one Helm release**. The chart deliberately
  exposes one `FARNA_CONTROL_DOCKER_HOST` per release and scopes the
  deployment's orphan reconciler to that endpoint (see "One Docker endpoint per
  deployment" below). The distinct-engine proof uses two releases (primary plus
  `saqRunnerOnly`), not two engines under one release.
- A capacity-denial reset in the distinct-engines mode: each runner ran at
  `SAQ_WORKER_CONCURRENCY=1`, so the shared cap of 2 was reached exactly and a
  third concurrent dispatch was not attempted. The `capacity.org` denial/reset
  path is proved in the socket-proxy and TLS modes; peak live markers and peak
  concurrent workspace containers across the two engines (2, never above 2)
  prove the cap held across engines.
- Orphan reclamation on a second engine: the single `saq-system` reconciler in
  the distinct-engine proof is scoped to engine A, so the expired shared
  machine-id container injected on engine B survived (and was harness-cleaned).
  A second engine needs its own reconciler deployment to reclaim its orphans.
- The crash-induced orphan proof in the distinct-engines mode: it runs in the
  socket-proxy mode only.

Two runner processes against one Docker endpoint are therefore *observed correct
end to end*, not merely correct by construction. Two runner processes on two
different Helm releases and two distinct Docker engines sharing one queue are
*observed correct end to end* too, including capacity cap and endpoint scoping.
A replica count spanning physical machines or one release spanning engines is
not - see "One Docker endpoint per deployment" below.

**Why the chart defaults `saq-system` to two pods (FAR-3338).** `saq-system`
owns the system cron schedule, the dispatcher reconcile and the cross-org
sweeps. The Helm chart renders two `saq-system` pods by default with `maxSurge 1`
/ `maxUnavailable 0` — deferred topology design evidence (PKG-10), not a Beta or
v1 supported topology. The single-writer guarantees are structural: every system
cron is `unique=True` (SAQ dedupes on the fleet-wide `cron:<function>` key),
`dispatcher_reconcile` takes a Redis single-flight lease (including the
alternate nudge invoker), and startup cron reconciliation skips active/queued
jobs atomically (FAR-3338). The per-loop safety table, evidence and the
concurrency tests are in
[`docs/operations/topology.md`](operations/topology.md). Do not add a
non-unique system cron; the unit suite pins the unique-key invariant. The
non-Helm (Compose all-in-one) stack still runs one `saq-system` process inside
its supervisord container; a second system worker is deferred design work
(PKG-10) and not a Beta or v1 supported topology — it adds scheduler
redundancy, not capacity for pipeline runs (scale `saq-runs` for that).

**One Docker endpoint per deployment.** A deployment provisions workspaces
against a single Docker endpoint (the local socket, or `FARNA_CONTROL_DOCKER_HOST`
/ `DOCKER_HOST`). Workspace capacity and the reconciler's orphan sweep are
scoped to that endpoint by the deployment-identity label, so two deployments
sharing one engine never destroy each other's workspaces. Running two independent
Docker engines inside ONE release is **not** a supported model: it would split
the orphan reconciler across engines that cannot see each other. To reach a
second engine, install a second, runner-only release (`saqRunnerOnly: true`) in
its own namespace against the same Postgres, Redis and `runs` queue and the same
`FARNA_CONTROL_RUNNER_MACHINE_ID`; that is the topology exercised by
`--mode distinct-engines`. Keep one `saq-system` per shared queue: the orphan
reconciler of a release only lists and destroys on its own configured endpoint,
so a second engine's abandoned workspaces need a reconciler configured for that
engine. Do not attempt to scale one release's runner by adding engines. On a
native install the launcher discovers a LOCAL Docker endpoint at boot (unix
socket, loopback TCP, named pipe or a local Docker context) and sets
`FARNA_CONTROL_DOCKER_HOST` for the API and every SAQ child, so the seeded
Bundled Runner (Docker) profile is dispatchable without operator configuration;
a REMOTE endpoint is never auto-established and still requires explicit
configuration with TLS.

**A capacity denial is not terminal while budget remains.** A fresh
`execute_run` that is denied at dispatch because the org is at capacity raises
the retryable `SandboxCapacityExceededError` (`capacity.org`). The executor
fenced-resets the run to `pending`, and the run is then recovered - not failed -
by `dispatcher_reconcile`, whose `pending` + `dispatcher='saq'` leg re-enqueues
it once `dispatched_at` is older than `SAQ_REENQUEUE_WINDOW`. Note the recovery
is owned by that cron, not by an SAQ job retry: the executor's re-raise is
caught by the executor wrapper's token-guarded failure path (the row has already
left `running`, so its terminal write is a no-op) and the job ends. Because the
reconcile leg skips a row whose finished job record still exists in Redis, the
observed re-dispatch happens on the first reconcile tick after that record
expires - the shipped `dispatch_run` sets the job `ttl` to 300s, which bounds
exactly how long a completed job record is retained - or immediately when the
job record is discarded (`ttl=-1`). The run terminal-fails as `capacity.org`
only when its execution budget (`SAQ_RUN_RETRIES`) is spent, or when the graph
is non-idempotent (a re-dispatch could double-execute a node). A queued run
therefore waits for capacity rather than failing.

---

## Related Documentation

For the full environment variable reference, see [`docs/configuration-reference.md`](./configuration-reference.md).

For system requirements (minimum resources, supported databases), see [`docs/system-requirements.md`](./system-requirements.md).

For upgrade procedures on existing deployments, see [`docs/upgrade-process.md`](./upgrade-process.md).

For what a customer or successor keeps if Farnalabs stops operating, and how to
build the image from source, see
[`docs/continuity-and-escrow.md`](./continuity-and-escrow.md).

For the production launch checklist, see [`docs/public-launch-checklist.md`](./public-launch-checklist.md).

---

## Environment variable reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | **Yes** | – | `postgresql+asyncpg://user:pass@host:port/db` |
| `SECRET_KEY` | **Yes** | – | 32+ byte random string for JWT signing |
| `FERNET_KEY` | **Yes** | – | 44-char base64 Fernet key for credential encryption |
| `FARNA_CONTROL_USERS` | No | – | Comma-separated `email:password` (or `email:$2b$...` bcrypt hash) pairs for the initial user seed (plaintext is bcrypt-hashed at seed time). The first human account becomes the organisation admin and the instance system administrator regardless of its email; a later account keeps the legacy rule (`admin` for the literal `admin` address or the seeder's built-in first-party admin address, otherwise `runner`). This is the fallback bootstrap for a public, automated or TLS-proxied install; a fresh direct/loopback install with `FARNA_CONTROL_FIRST_RUN_SETUP=1` (default off) can instead create the first admin in the browser at `/setup` (see *Docker Compose* step 1). Without either, no account exists and login returns `401`. |
| `FARNA_CONTROL_FIRST_RUN_SETUP` | No | `false` | Enables the browser first-run admin setup route (`GET /api/v1/setup/status`, `POST /api/v1/setup/admin`). The route requires this flag AND zero human accounts AND a loopback/RFC1918 client AND a passing browser-origin check; the flag never weakens those gates, and an https `Origin` is refused by design. The Compose release and the native bundles set it to `1`; the Helm chart sets it to `false` and takes the first admin from a Secret. See *First admin* under Docker Compose and Kubernetes |
| `FARNA_CONTROL_DB` | No | `postgres` | Supported: `postgres` only. `sqlite` is refused unless the test-only `FARNA_CONTROL_ALLOW_SQLITE=1` opt-in is also set (never an operator option, never a deployment backend). `mariadb` and `mysql` are rejected at startup. |
| `FARNA_CONTROL_ALLOW_SQLITE` | No | `false` | **TEST-ONLY escape hatch, not an operator option.** Permits `FARNA_CONTROL_DB=sqlite` for the automated test suite, and only together with a SQLite `DATABASE_URL`. Never set it in a deployment. |
| `REDIS_URL` | **Yes** | `redis://localhost:6379/0` | Redis URL for the SAQ broker, scheduling, event coordination, and rate limiting. The API refuses to boot when this is explicitly empty. |
| `FARNA_CONTROL_PUBLIC_URL` | For SSO | `http://localhost:8000` | Public-facing URL for OAuth redirects |
| `CORS_ORIGINS` | No | `http://localhost:5173` | Comma-separated allowed CORS origins |
| `CORS_MAX_AGE` | No | `600` | Preflight cache max-age in seconds |
| `FARNA_CONTROL_SECRETS_BACKEND` | No | `fernet` | Secrets backend: `fernet`, `openbao`, `vault`, or `aws` |
| `FARNA_CONTROL_OIDC_PROVIDERS` | No | `[]` | JSON array of OIDC provider configs. **Deprecated**; use the admin SSO providers UI. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | – | OTLP/HTTP exporter endpoint (port 4318). The shipped exporters are HTTP/protobuf, so a gRPC endpoint on 4317 cannot be used |
| `FARNA_CONTROL_E2B_API_KEY` | For E2B | – | E2B sandbox API key for runtime provider |
| `FARNA_CONTROL_ADMIN_SECRET` | No | – | Shared secret for `farna-control migrate` CLI auth |


---

## Deployment Modes

The deployment modes are Docker Compose (server and production on the single-host
Beta shape), the Kubernetes Helm chart (replica scaling is deferred design work
under PKG-10 and not a Beta or v1 supported topology), and the native install
on a Linux workstation. All of them run on PostgreSQL 16, 17 or 18, the only
supported runtime database engine.

### SQLite is not a supported deployment

SQLite is used only by the automated test suite. It is not a deployment backend:

- There is no row-level security. The production tenant boundary is PostgreSQL
  RLS, so another backend could only offer application-level filtering.
- The Alembic migration chain is PostgreSQL-only. The `0350` baseline is
  PostgreSQL DDL, so a fresh SQLite `alembic upgrade heads` fails at the first
  migration with a SQL syntax error. There is no SQLite migration path.

Use [Docker Compose](#docker-compose-single-server-multi-user) for a server, the
native install for a Linux workstation (see
[`docs/system-requirements.md`](./system-requirements.md#native-single-install-bundle-linux)),
or Fly.io for a managed host (see
[`docs/deployment-journey.md`](./deployment-journey.md)). `FARNA_CONTROL_DB`
accepts only `postgres` in a deployment: `mariadb` and `mysql` are rejected at
startup, and `sqlite` is refused unless the test-only
`FARNA_CONTROL_ALLOW_SQLITE=1` escape hatch is set, which no deployment should
ever do (ADR 068).

### Docker Compose (single-server, multi-user)

The compose file pulls the all-in-one image from GHCR. To build that image
yourself from source (for example as a continuity plan), see
[Continuity and Escrow](continuity-and-escrow.md).

Each release also publishes the stack as a downloadable asset,
`farna-control-<version>-compose.tar.gz`. It contains `docker-compose.prod.yml` with
the image hard-pinned to that release's immutable tag, a copy named
`docker-compose.yml`, a working `.env.example`, `init-env.sh` (copies the
example env file into place), `quickstart.md` and `SHA256SUMS`; the bundle is
standalone (the repository-internal health
watchdog service is removed), so you do not need a checkout to run it. The
asset is listed in the release `SHA256SUMS` and `RELEASE_MANIFEST.json`.

**1. Create the environment file.** The stack will not start without it: compose
refuses to run (naming the variable) until `FARNA_CONTROL_DB_PASSWORD`, `SECRET_KEY`,
`FERNET_KEY`, `SAQ_AUTH_USERNAME` and `SAQ_AUTH_PASSWORD` are set.

```bash
cp .env.prod.example deploy/compose/.env
# then edit deploy/compose/.env and generate the REQUIRED values:
#   FARNA_CONTROL_DB_PASSWORD=$(openssl rand -hex 24)
#   SECRET_KEY=$(openssl rand -base64 48)
#   FERNET_KEY=$(python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
#   SAQ_AUTH_PASSWORD=$(openssl rand -hex 24)
```

Those five start the stack, but **none of them creates a login**: with no user
in the database, `POST /api/v1/auth/login` answers **401** and a perfectly
healthy deployment looks broken.

**First admin.** The Compose release enables browser first-run setup by default
(`FARNA_CONTROL_FIRST_RUN_SETUP: "1"` in `deploy/compose/docker-compose.prod.yml`).
On a fresh install with no human account whose UI is opened directly on the host
(`127.0.0.1`) or the same private network, the browser sends the operator to
`/setup`, where they create the first administrator. The bundled all-in-one image
serves through its own loopback nginx, so a browser on the host or the same
private network reaches it through a single forwarded hop. That first human
account becomes the organisation admin role **and** the instance system
administrator regardless of its email; a later account keeps the legacy rule
(`admin` for the literal `admin` / legacy admin address, otherwise `runner`).

The setup route is deliberately narrow. It requires the flag AND zero human
accounts AND a loopback/RFC1918 client AND a passing browser-origin check, and it
refuses an https `Origin` by design. So the browser path does **not** apply when:

- the browser reaches the API through a reverse proxy, so the client the API
  sees is the proxy (the setup endpoint answers **403** there and the login page
  names the fallbacks); or
- the operator serves a private host behind a TLS reverse proxy (the https
  `Origin` is refused by design); or
- the install is public or fully automated (no browser on the host).

Those installs keep the env seed, or create the account with the CLI after the
stack is up:

- **Seed it at boot (the fallback).** Add `FARNA_CONTROL_USERS=admin:<password>`
  to the compose env file you created in step 1, **before** step 2. The boot
  seeder creates the account and the setup screen does not appear. The first
  seeded human is org admin and system admin; only when a human already exists
  does the legacy rule apply (literal `admin` / `admin@farna.dev` gets the admin
  role, any other address is a `runner`). Plaintext is bcrypt-hashed at seed
  time.
- **Create it after the stack is up.** From the `farna-control` container:

  ```bash
  docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control \
    farna-control users add admin@example.com --admin
  # prompts for the password; pass --password '<pw>' for a non-interactive run
  ```

Either way, do not skip this for a deployment you intend to log into - there is
no admin account unless you create one.

**2. Start the stack.**

```bash
docker compose -f deploy/compose/docker-compose.prod.yml up -d
```

**3. Verify it can actually execute work.** The readiness probe's `saq_workers`
check reports live workers per queue. Both queues must be `ok` to run work, but
only the `runs` queue gates API traffic (503 and Service-endpoint removal): a
missing `system` queue worker or a stale `fire_due_triggers` heartbeat
(`system_crons`) reports `degraded` (HTTP 200, advisory) so a routine system
worker rollout never takes the API out of rotation (FAR-3507):

```bash
curl -s http://localhost/healthz/ready | python -m json.tool
# look for "saq_workers": { "status": "ok", ... }
```

If the `runs` queue has no live worker, no pipeline run will execute and
readiness turns 503 after the probe grace; if only the `system` queue is missing,
the detail names the missing queue, readiness stays HTTP 200 `degraded`, and
cron triggers and polling triggers wait for the system worker - see *What the
single container runs* below.

**3b. Verify a login actually works.** Readiness says nothing about accounts;
a user-less stack is ready and still answers `401`.

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST http://localhost/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin","password":"<the password from step 1>"}'
# 200 = the account exists and the credentials work
# 401 = no such user (create one - step 1), or a wrong password
```

**3c. Enable the Bundled Runner executor (optional).** The stack above runs
pipelines without a local executor. To run `sandbox_agent` nodes on this host's
Docker engine, apply the executor overlay shipped in the release bundle
(`runner-all-in-one.yml`, also at
[`deploy/compose/runner-all-in-one.yml`](../deploy/compose/runner-all-in-one.yml)
in this repository):

```bash
docker compose -f docker-compose.prod.yml -f runner-all-in-one.yml up -d
```

(In a repository checkout, prepend `deploy/compose/` to both file names.)

The overlay adds a filtered, digest-pinned Docker socket proxy (no published
host ports; the engine socket is mounted read-only) and points the all-in-one
`farna-control` container - the API and all three SAQ workers (two runs workers
plus the system worker) - at it through
`FARNA_CONTROL_DOCKER_HOST`. It also declares a dedicated workspace bridge under
a fixed engine-side name, so provisioned workspaces attach to it and never join
the stack's default network.

The overlay is opt-in: without the second `-f` file the stack is exactly as
before. Once enabled, repeat BOTH `-f` flags on every compose invocation against
this stack (logs, ps, pull, up, down) and on an upgrade. The bundled
`compose-rollback.sh` starts the previous application image from the base file
only; if you enabled the executor and need to keep it across a rollback, start
the rollback through both files with the same one-off image override the helper
writes (the helper's own comment documents the override shape).

**Pull requests on this tier.** The shipped runner image does not include the
`gh` CLI, so the one-PR-per-run `gh` guard is inert here and `gh pr create`
fails. A pipeline on this tier opens a pull request with the GitHub REST API
from the agent (`curl` with the run-scoped `GITHUB_TOKEN`, which is scoped to
github.com), or - preferably - by pushing its branch and opening the PR through
a separate connector or API step. The post-run check that flags a run reporting
more than one pull request still applies. See
[`docs/security/bundled-runner-trust-boundary.md`](./security/bundled-runner-trust-boundary.md)
for the endpoint allowlist and the container hardening defaults.

**What runs.** The `farna-control` service runs the **all-in-one image**: one
container whose `supervisord` starts the API (`uvicorn`), `nginx`, and **all
three SAQ worker programs** - `saq-runs` and `saq-runs-2` are two independent
consumers of the `runs` queue that execute pipeline runs (the default two runs
workers, FAR-3543), and `saq-system` owns the `system` queue
(`fire_due_triggers`, i.e. every cron and polling trigger, plus the system
crons). The workers run *inside* the application container
deliberately: that is what guarantees they receive exactly the same environment
the API receives (compose `environment:` + the project `.env`), with no second
copy of `DATABASE_URL` / `SECRET_KEY` / `FERNET_KEY` to fall out of sync. It is
also why the image is "all-in-one" rather than an API-only artifact.

An existing deployment upgrading to the two-worker image starts the second
`runs` program automatically; each SAQ worker defaults its Postgres pool to 20
so the three worker pools + API pool (90 connections) fit the bundled Postgres
100-connection limit, with the system cron engine's ~1 real connection inside
the remaining headroom.

Worker output lands beside the API and nginx logs, under
`/var/log/supervisor/` inside the container:

```bash
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control \
  tail -f /var/log/supervisor/saq-runs.out.log     # also: saq-runs-2.*, saq-system.*, backend.*, nginx.*
```

The native single-install script is a *different* path - it installs a
self-contained bundle (own Python runtime, PostgreSQL, Redis) for a workstation
or single machine without Docker; it does not bootstrap this Compose stack.
Download it to a file and run it rather than streaming it into a shell:
`install.sh` verifies every download's sha256 before executing anything, and a
`curl ... | bash` pipe skips that verification entirely. The Linux installer
accepts a pre-MXC bundle with no `mxc/` directory (leaving any already-installed
executor tree untouched); a bundle that carries or declares `mxc/` must contain
a valid, verifiable executor tree. A deployment whose
reverse proxy publishes the installer entry point serves it at a stable URL; the
GitHub raw URL always works as a fallback. The stable URL ships in the bundled
Caddy config (`deploy/caddy/Caddyfile`), the Fly nginx ingress
(`deploy/fly/nginx.conf`, which fronts `control.farna.dev`), the all-in-one
nginx image (`deploy/nginx/all-in-one.conf`) and the production frontend image
(`frontend/Dockerfile.prod`, whose nginx server block is baked in with a
`COPY <<'EOF'` heredoc).

```bash
# Stable: the stable installer entry point (Caddy, nginx or the production frontend image)
curl -fsSL https://<your-domain>/install.sh -o farna-control-install.sh

# Pinned: install a release selected from the release assets
curl -fsSL 'https://<your-domain>/install.sh?version=<X.Y.Z>' -o farna-control-install.sh
VERSION='bundle-v<X.Y.Z>' bash farna-control-install.sh

# Always-available fallback: the script on the default branch
curl -fsSL https://raw.githubusercontent.com/farnalabs/farna-control/main/scripts/install.sh -o farna-control-install.sh

bash farna-control-install.sh
```

For any given release, the release assets are the authority on which versions
exist; substitute the `X.Y.Z` you want for the `<X.Y.Z>` placeholder rather than
copying a version out of this page. A pinned install needs both the
`?version=X.Y.Z` URL *and* `VERSION=bundle-v<X.Y.Z>`:
the URL fetches the installer script as it shipped in that release, but the
installer downloads the latest bundle unless `VERSION` is set (its usage text:
`VERSION=<tag>  Install a specific bundle tag (default: latest release)`). The
`version=X.Y.Z` maps to the release tag `bundle-v<X.Y.Z>`; any other version
shape is refused with `400` rather than silently falling back to the default
branch. The Helm frontend configmap
(`deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml`) and
`deploy/nginx/default.conf` carry the same entry point.

| Component | How it runs |
|---|---|
| Database | PostgreSQL 16 (separate container) |
| Application + web tier | uvicorn + nginx inside the single `farna-control` container, under supervisord |
| Task scheduling | SAQ system-worker cron (`fire_due_triggers`) - the `saq-system` program in the **same** container's supervisord |
| Task queue | SAQ Redis queue, consumed by the two `saq-runs` programs (`saq-runs`, `saq-runs-2`) in the **same** container's supervisord |
| Rate limiting | Redis sliding window |
| Concurrency | Single backend replica, multiple simultaneous requests |

Redis is required: the dispatcher enqueues every run to SAQ's Redis queue and cron/polling triggers run as Redis-backed SAQ system crons, and `api/main.py` refuses to boot if `REDIS_URL` is empty. `REDIS_URL` defaults to `redis://localhost:6379/0`; if it is explicitly set to an empty value, startup aborts with a `RuntimeError` (see `api/main.py`) instead of a silent fallback.

The bundled Redis is **bounded and evicts safely** (FAR-2002): the compose runs
it with `--maxmemory ${REDIS_MAXMEMORY:-256mb} --maxmemory-policy
volatile-lru`. Without a bound Redis ran `noeviction`, so a worker wedge could
grow the SAQ queue until every enqueue failed. `volatile-lru` evicts only
TTL-bearing job hashes; the queue's structural keys are persistent, and no
accepted work is silently dropped: a shed **run** job is re-dispatched by
`dispatcher_reconcile`, a shed **cron** fire whose cadence is inside the
catch-up range (`37.5 min .. 46.75 h`) is re-fired by `_fire_missed_cron_epochs`, and
a **polling/ongoing** fire is re-enqueued by its next scan. The paths with no
repair - scheduled reports, `suite_run` executions, and cron fires outside that
cadence range - deliberately keep their job hash unbounded while queued instead
of taking the TTL (see
[`docs/configuration-reference.md`](./configuration-reference.md#redis--task-queue)). Raise
`REDIS_MAXMEMORY` in your `deploy/compose` environment file for a larger queue
budget; keep the policy. The Helm chart's embedded Redis
(`redis.embedded=true`) is bounded the same way: `--maxmemory 256mb
--maxmemory-policy volatile-lru`. The capacity alert sweep raises a
`capacity_redis_pressure` admin notification at 85% of the bound, so the
operator sees the pressure before any enqueue is refused. If you point
`REDIS_URL` at an external/managed Redis, that instance's bound and eviction
policy are yours to set.

The queue workers are **not** separate compose services here - they are
supervisord programs inside the `farna-control` container
(`deploy/supervisor/supervisord.conf`): two runs workers (`saq-runs` and
`saq-runs-2`, with `SAQ_RUNS_WORKER_COUNT="2"` and indexes 0/1) plus one system
worker (`saq-system`). That is what keeps the deployment
"all-in-one": one artifact, one environment, no duplicated credentials block.
They run the same commands the root `docker-compose.yml` uses for its separate
`saq-runner` (two worker processes by default since FAR-3543) / `saq-system` services. On an existing deployment
whose `.env` predates this, add the now-required variables before upgrading
(`FARNA_CONTROL_DB_PASSWORD`, `SAQ_AUTH_USERNAME`, `SAQ_AUTH_PASSWORD`) - a database
already initialized on the old `changeme` default keeps that value until you
rotate it.

The compose also constructs one URL the system worker needs:
`FARNA_CONTROL_SYSTEM_DATABASE_URL` (`farna_control_system` + `FARNA_CONTROL_DB_PASSWORD` @ the
bundled Postgres). `dispatcher_reconcile` and the other cross-org system
crons fail closed without it, and `dispatcher_reconcile` gates
`/healthz/ready` after the post-start warm-up grace - so leaving it out gives an API
that can report ready briefly during warm-up, then remains non-ready.

**Upgrading a database that already ran:** the `farna_control_system` role is
created on the *first* boot, when the URL above did not exist yet, so it
carries a random password - and a warm boot (migrations already at head)
does not re-run the role bootstrap to correct it. The symptom is
`password authentication failed for user "farna_control_system"` in the
`saq-system` worker log and `dispatcher_reconcile` reporting `failed` in
readiness. Reconcile the role once after upgrading:

```bash
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control \
  python -m farna.db.bootstrap_role
```

It is idempotent (it re-applies the roles/grants from the URLs in the
container's environment), after which the system crons pass and readiness
reports `dispatcher_reconcile: ok`.

### Kubernetes (Helm chart; replica scaling is deferred design work)

The Helm chart ships, but a higher-availability or multi-host topology is
deferred design work (PKG-10) and is not a Beta or v1 supported shape; the Beta
proven shape remains Linux amd64, Docker Engine, Compose v2, one host, one
runner. The chart's multi-replica defaults are design evidence, not a support
claim.

A maintained, vendor-neutral Helm chart ships in this repository at
`deploy/helm/farna-control/`. It deploys the **Farna Control stack** - backend API, SAQ
runner and system workers, frontend, and an optional in-cluster Redis, against
an external PostgreSQL - and includes ResourceQuota, LimitRange, optional HPA,
ingress and namespace templates. `deploy/helm/farna-control/values.eks.example.yaml`
is a validated EKS example (RDS, ElastiCache, ALB). The chart was first deployed
and exercised end-to-end on an EKS cluster on 2026-09-23 (FAR-1052) and
re-validated end-to-end on 2026-11-26 (FAR-2770, below); that exercise is
deferred topology design evidence (PKG-10), not a Beta or v1 supported
topology. See `deploy/helm/farna-control/README.md` §Validation Status for what
was observed and which follow-ups remain open.

**The chart was deployed and exercised end to end on a real EKS cluster on
2026-11-26** (FAR-2770) — deferred topology design evidence (PKG-10), not a
Beta or v1 supported topology. Cluster shape: eksctl in `us-east-1` (AWS account 365370368472),
cluster `farna-control-validation`, EKS 1.34 (Kubernetes `v1.34.12-eks-9adbfea`),
2 x `m7i-flex.large` managed nodes, chart `farna-control-0.3.330`, embedded Redis
(`redis.embedded=true` with a password), Postgres `postgres:16` in the sibling
namespace `farna-control-db` with an admin role holding CREATEROLE + CREATEDB,
ingress disabled, and images built from the current tree for `linux/amd64` and
tagged `helm-validate-20261126` in ECR. On a fresh database the backend migrated
with a single `alembic upgrade heads` (`0350_baseline_schema` to
`0368_invitations_quarantine_rls`), all five workloads became Ready across both
nodes, `/healthz/ready` returned 200 with top-level `status: ok`, sign-in through
the UI worked, a model backend was created (proving the `FERNET_KEY` credential
path), one pipeline ran to terminal status `complete` (run id
`2384d050-194b-4599-bbf5-0cf235542b29`), and `helm upgrade` followed by
`helm rollback` left readiness green, sign-in working and the pipeline list
intact. This supersedes the 2026-11-25 attempt (FAR-2770; PR #3525), which failed
only because `backend/entrypoint.sh` still booted the retired
`alembic upgrade 0001_v2_identity_org` revision; FAR-2777 (PR #3527) replaced it
with the single `alembic upgrade heads` and the 2026-11-26 run re-validated the
chart. `deploy/helm/farna-control/README.md` §Validation Status carries the full
evidence and the open follow-ups.

The 2026-11-26 run also observed (FAR-2803, since fixed): the boot seed logged an
RLS rejection for `environment_profiles` and left the table empty. Current
behaviour (FAR-2803 + FAR-3490) seeds a runner profile only for the execution
engines configured on the install: **Bundled Runner (Docker)** when a Docker
endpoint is configured and passes the FAR-1038 TLS gate, **Kubernetes Runner**
when `FARNA_CONTROL_KUBERNETES_ENABLED` is enabling and the `kubernetes-asyncio`
SDK is available, and no shipped profile for E2B (profile-less default route). A
default chart with no engine configured therefore ships no seeded environment
profile; configure an engine (see "First Run: Configure an Execution Engine" in
`deploy/helm/farna-control/README.md`) and restart so the boot seed creates the
matching profile.

The Helm chart takes a verified pre-upgrade database snapshot from its single
pre-install/pre-upgrade migration Job before Alembic runs (FAR-2675), written as
the owner role to a separate retained PVC with the shared disk guard and bounded
retention. Recovery on Kubernetes is controller-managed: stop the release's
writers, restore the snapshot with a one-off `farna-control restore` pod, then
`helm rollback` and verify. `helm rollback` itself reverts Kubernetes objects
only and never restores data. The chart README carries the exact procedure and
its limits; keep an off-cluster backup because the snapshot PVC is
cluster-local.

**First admin on Kubernetes.** The Kubernetes path is the automated path, so the
chart sets `FARNA_CONTROL_FIRST_RUN_SETUP: "false"`: browser first-run setup is
closed, and the first administrator is seeded from a Kubernetes Secret through
the chart's `backend.admin` values:

- `backend.admin.existingSecret` (preferred) names a Secret you already manage
  (External Secrets, Vault, SOPS, sealed-secrets). The chart references a key in
  it with a `secretKeyRef` and never renders the value; the key defaults to
  `FARNA_CONTROL_USERS` and can be changed with `backend.admin.existingSecretKey`.
- `backend.admin.users` sets `"email:password"` (or `"email:$2b$..."` for a
  bcrypt hash) and is rendered into the chart's **own** Secret, only when no
  `existingSecret` is set.

`backend.env.FARNA_CONTROL_USERS` is retired on the chart and the render fails if
it is set - a breaking change with no migration path, acceptable pre-alpha. A
missing `backend.admin`, or a `backend.admin.users` with no colon, also fails at
render rather than leaving the install without a login. The seeded first human
becomes the organisation admin and the instance system administrator regardless
of its email; later accounts keep the legacy rule. `deploy/helm/farna-control/README.md`
carries the field-by-field detail.

**Stack versus runtime provider.** The chart installs the stack, not the agent
runtime. The Kubernetes *runtime provider*, which runs agent workspaces as
long-lived pods, ships on main (FAR-1051): an admin enables it with
`FARNA_CONTROL_KUBERNETES_ENABLED` and selects it per dispatch with an Environment
Profile whose `provider_type` is `kubernetes`, and agents then run as
long-lived pods in the customer's cluster under that cluster's ServiceAccount
(`FARNA_CONTROL_KUBERNETES_SERVICE_ACCOUNT`). The kind conformance gate is green
(FAR-1053); the managed conformance rotation covers EKS, AKS and GKE, but
the scheduled managed-cluster leg has not run yet - its kubeconfig secrets are
not provisioned - so no managed cluster is claimed
(`docs/deployment/k8s-conformance-parity.md` records exactly what each leg
proves). DigitalOcean live validation is parked (FAR-3637 Canceled), so DOKS is
not in the managed rotation; the DOKS and Droplet operator runbooks are in
`docs/operations/digitalocean.md`. Chart setup and validation status:
`deploy/helm/farna-control/README.md`.
The reader-facing guide covering both halves - installing the stack and
running agent workspaces as pods - is published at
https://farna.dev/control/docs/kubernetes.

**Supported paths remain unchanged:** Docker Compose
(`deploy/compose/docker-compose.prod.yml`) is the default server/production
install, and the native install (`scripts/install.sh`) is the workstation
path. Farna Control's own managed deployment runs on Fly.io.

---

## Scaling

### Horizontal scaling (design evidence; deferred design work)

Horizontal scaling across multiple backend replicas is deferred design work
(PKG-10) and is not a Beta or v1 supported topology; the Beta proven shape is
one host and one runner. The measurements and coordination notes below are
design evidence, not a support claim. See
[Deferred topologies](./product-map/infra/deferred-topologies.md).

**Redis is mandatory, and since `REDIS_URL` must always be set (the API refuses to boot without it), a shared Redis is required even for a single replica.** As replicas grow, that shared Redis is what coordinates them. Here's why:

| Feature | Single replica (Redis required) | 2+ replicas (shared Redis) | What the shared Redis solves at 2+ replicas |
|---|---|---|---|
| Cron triggers | SAQ system worker cron | SAQ system worker cron | A single shared Redis queue ensures each trigger fires exactly once; without coordination, every replica would fire every trigger and runs would execute twice. |
| Polling triggers | SAQ system worker cron | SAQ system worker cron | Same – duplicate execution is avoided by the shared queue. |
| Task queue | SAQ broker (Redis) | SAQ broker (Redis) | Jobs live in Redis, so a crash or scale-down of a replica never loses the job. |
| Rate limiting | Redis sliding window | Redis sliding window | All replicas share one sliding-window counter in Redis instead of each counting independently. |
| Lock coordination | PG advisory locks | PG advisory locks | These work across replicas via PostgreSQL – no Redis needed for locks. |

**The pattern:** every replica connects to the same Redis. SAQ runs the system worker that owns the triggers and queue; the Helm chart runs two `saq-system` replicas as deferred design work (not a Beta or v1 supported topology), which is safe because every system cron is `unique=True`, `dispatcher_reconcile` holds a Redis single-flight lease, and startup reconcile preserves active/queued/due/retry registrations and atomically refreshes stale schedules — see [`docs/operations/topology.md`](operations/topology.md) — while the Compose all-in-one install runs one. Because the queue lives in shared Redis, each run and trigger executes exactly once no matter how many replicas are running.

**The one exception** is PG advisory locks – they coordinate across any number of replicas via PostgreSQL itself, so locking patterns work regardless of replica count.

### Vertical scaling (bigger machine)

Adding CPU/RAM to a single replica still requires Redis (`REDIS_URL` must always be set). The asyncio event loop handles many concurrent requests within one process. Uvicorn worker processes (configurable via `uvicorn --workers`) use multiple CPU cores on a single machine.

### Capacity and minimum replicas

Measured on a reference 16 vCPU host with `scripts/load_test_capacity.py`
(real backend, Postgres 16, Redis, two replicas behind a round-robin load
balancer, then one): a single backend replica sustains about **19 req/s** of a
runs-list/pipelines-list read mix with zero errors; at the documented working
load of **10 req/s at concurrency 10** one replica serves p95 ~125 ms and two
replicas p95 ~96 ms, and two replicas reach about **36 req/s** error-free before
the single uvicorn process per replica saturates (~1 core) and uvicorn's
`--limit-concurrency 100` starts returning 503s. That gives roughly **10 req/s
of planning capacity per replica**.

A deployment that keeps serving through a lost replica or rolling deploy is a
higher-availability topology and is deferred design work (PKG-10), not a Beta
or v1 supported shape; the Helm chart's default replica count is deferred
topology design evidence only, not a Beta or v1 supported topology. A third
replica would require raising PostgreSQL
`max_connections` (or adding a pooler): two replicas already reached 82 of the
stock 100 connections under high concurrency. Full numbers, limiting-factor
evidence, the API-key `last_used_at` lock finding and alerting thresholds are in
[Capacity with one replica down](./operations/capacity.md).

### Configuration

```env
# Single replica – no cross-replica coordination needed.
# REDIS_URL defaults to redis://localhost:6379/0; do not set it empty (startup aborts).
REDIS_URL=redis://localhost:6379/0

# Multiple replicas – Redis required for coordination
REDIS_URL=redis://redis:6379/0
```
