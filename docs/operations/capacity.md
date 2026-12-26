# Capacity with one replica down

Higher-availability and multi-host topologies are deferred design work (PKG-10)
and are not a Beta or v1 supported topology; the Beta proven shape is one host
and one runner. The figures on this page are design evidence, not a support
claim. See [Deferred topologies](../product-map/infra/deferred-topologies.md).

Measured read capacity of the backend and a real PostgreSQL 16 database at two
backend replicas and at one, so a lost replica or a rolling deploy can be sized
from numbers rather than guesses. The harness is
[`scripts/load_test_capacity.py`](../../scripts/load_test_capacity.py).

Measurements below are from **2026-12-20**, repo commit `6fbc852d1`, on a shared
16 vCPU Linux host (host load average 11-14 during the runs). Re-run the harness
on the target hardware for absolute sizing: ratios, limiting factors and replica
scaling behaviour are stable, absolute throughput is host-dependent.

## Measured sizing (deferred topology design evidence)

- **Measured comparison: two backend replicas versus one** for this read-only
  mix. The Helm chart defaults to two replicas (`backend.replicaCount: 2`, PDB
  enabled at 2+) — deferred topology design evidence (PKG-10), not a Beta or v1
  supported topology. The sizing below is design evidence only too.
- **Documented working load: 10 requests/second at concurrency 10** (80% runs
  list, 20% pipelines list) for this read-only mix. One replica serves it with
  zero errors and p95 ~125 ms (47% headroom below its ~19 req/s error-free
  ceiling); two replicas serve it at p95 ~96 ms (72% headroom below ~36 req/s).
- **Measured planning capacity: ~10 req/s per replica** (p95 under 125 ms, ~66%
  CPU at 10 req/s) against a measured error-free ceiling of ~19 req/s per
  replica. `ceil(target_rps / 10)` sizes read capacity under this measurement. A
  deployment that continues serving after a replica loss is a
  higher-availability topology and is deferred design work (PKG-10), not a Beta
  or v1 supported shape.
- **Do not scale past two replicas without raising PostgreSQL
  `max_connections`** (or adding a pooler): two replicas under concurrency drove
  up to 82 total connections (79 application-role, 2 system-role) against the
  stock `max_connections=100`, and the app pool is 20 + 10 overflow per replica
  process on top of the SAQ worker pools.

## Method

### Harness and environment

```bash
# From the repository root. httpx is already a backend dependency.
uv run --no-project --with httpx python scripts/load_test_capacity.py \
  --output capacity-report.json
# Optional API-key cross-check (same protocol, operator mk_ key instead of JWT):
uv run --no-project --with httpx python scripts/load_test_capacity.py \
  --auth-mode api-key --output capacity-api-key-report.json
```

The harness builds an ephemeral Docker Compose stack on loopback ports and tears
it down in a `finally` block (including its image and temp files):

| Component | What ran |
|---|---|
| Database | `postgres:16-alpine`, stock settings, `max_connections = 100` |
| Queue | `redis:8-alpine`, 256 MB `volatile-lru` |
| Backend replicas | Two containers built from `backend/` at the commit above; one uvicorn process per replica, `--limit-concurrency 100`, SQLAlchemy pool 20 + 10 overflow (30 max connections per process) |
| Workers | Shipped `saq-runner` and `saq-system`, same image and DB/Redis (present and idle during load; seeded runs park at `awaiting_human`) |
| Load balancer | `nginx:alpine`, 2 workers, round-robin over `backend-a`/`backend-b`, `Connection: close` upstream, `proxy_next_upstream off`; the upstream is recorded from an `X-Capacity-Upstream` response header |
| Seeded state | 80 runs (40 created via admin JWT, 40 via an operator `mk_` API key) across 6 pipelines, all settled at `awaiting_human`; one `local` (mxc) environment profile bound to the main pipeline; admin login and operator API key created through the REST API |
| Endpoint mix | 4/5 `GET /api/v1/runs?page_size=20`, 1/5 `GET /api/v1/pipelines?page_size=20` |
| Primary credential | Seeded admin JWT access token (operator API key measured separately as a cross-check) |

Compose was chosen over kind/Helm because it is the smallest environment that
provides real two-replica routing through a real load balancer against real
Postgres and Redis, and is a shipped deployment shape. No mocks are used for
the stack or the endpoints.

### Protocol and definitions

1. **Fixed-rate acceptance load**: three-second warm-up, then 30 seconds at an
   offered **10 requests/second** with a semaphore capping in-flight requests at
   **concurrency 10**. This is the documented working load; acceptance is zero
   errors and p95 <= 250 ms.
2. **Saturation sweep**: closed-loop workers at concurrency
   `1,2,4,8,16,32,64,96,128,192`; each stage runs 2 seconds of warm-up then an
   8-second measured window. The sweep locates the ceiling; it is not a
   recommended operating point.
3. **Two replicas, then one**: after the two-replica stages, nginx is rewritten
   to a single upstream (`backend-a`), reloaded, traffic is confirmed to land
   only on `backend-a`, and `backend-b` is stopped. Routing was verified from
   the response header: 150/150 for the two-replica fixed-rate stage, 300/0 for
   the one-replica stage.
4. **Metric definitions**: fixed-rate throughput is successful requests divided
   by elapsed window seconds; sweep throughput is successful requests completed
   inside the 8-second measured window divided by 8. Latency percentiles are
   linear interpolation over **successful (200)** responses. Error rate counts
   non-200 / invalid responses divided by attempted (completed in window for
   sweep stages). Container CPU is the cgroup `cpu.stat` `usage_usec` delta
   (100% = one full core); database samples are from `pg_stat_activity`.

## Fixed-rate results (10 req/s, concurrency 10, 30 s + 3 s warm-up)

Primary path (seeded admin JWT):

| Metric | 2 replicas | 1 replica |
|---|---|---|
| Requests / successes | 300 / 300 | 300 / 300 |
| Error rate | 0.0% | 0.0% |
| Throughput | 10.01 req/s | 10.02 req/s |
| p50 / p95 / p99 / max | 81.2 / 95.9 / 105.9 / 114.6 ms | 87.4 / 125.3 / 807.7 / 1026.0 ms |
| Schedule lag p95 / max | 2.85 / 10.26 ms | 2.69 / 6.49 ms |
| Upstream distribution | 150 `backend-a`, 150 `backend-b` | 300 `backend-a` |
| Backend CPU mean (each) | 33.6% / 32.2% | 65.7% |
| PostgreSQL CPU mean | 31.7% | 36.3% |
| PostgreSQL max connections | 21 total (18 app + 2 system) | 41 total (38 app + 2 system) |
| Lock waiters max | 0 | 0 |

The one-replica p99/max is a few slow requests in that run; p95 is 125 ms and
the 2-replica run has no comparable tail. The API-key cross-check at the same
load: 2 replicas p50/p95/p99 = 90.9/107.7/118.0 ms, 1 replica =
99.5/128.3/139.3 ms, zero errors, 19 and 39 max DB connections respectively.

## Saturation sweep results (primary: admin JWT)

Latency columns are successful-response latency. `CPU a/b` is the mean container
CPU of each backend replica; `DB` is mean PostgreSQL CPU; `Conns` is the maximum
PostgreSQL connection count out of 100.

### Two replicas

| Concurrency | Throughput | p50 | p95 | p99 | max | Error rate | CPU a/b | DB CPU | Conns | Locks |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 13.25 | 79.2 | 95.4 | 97.5 | 98.3 | 0% | 40.0/41.4 | 39.7 | 21 | 0 |
| 2 | 27.62 | 76.9 | 90.7 | 94.2 | 98.0 | 0% | 74.8/76.6 | 62.4 | 21 | 0 |
| 4 | 31.50 | 120.9 | 225.4 | 331.8 | 421.6 | 0% | 91.5/89.8 | 89.4 | 27 | 0 |
| 8 | 31.12 | 222.6 | 393.2 | 1196.7 | 1277.4 | 0% | 92.6/102.4 | 76.7 | 34 | 0 |
| 16 | 35.75 | 318.0 | 854.9 | 960.0 | 1116.0 | 0% | 95.9/98.2 | 86.1 | 41 | 0 |
| 32 | 36.00 | 868.2 | 1063.0 | 1145.9 | 1195.3 | 0% | 100.1/97.4 | 90.0 | 54 | 0 |
| 64 | 33.12 | 1868.8 | 3256.4 | 3367.8 | 4216.8 | 0% | 98.7/96.4 | 89.7 | 79 | 0 |
| 96 | 35.62 | 2754.4 | 4048.4 | 4721.0 | 5499.7 | 0% | 95.4/95.7 | 91.0 | 82 | 0 |
| 128 | 29.88 | 4153.8 | 6782.3 | 7749.8 | 9140.3 | 0% | 95.6/98.2 | 90.3 | 82 | 0 |
| 192 | 36.38 | 4286.2 | 8211.3 | 9561.6 | 9865.0 | 47.19% (260 × 503) | 99.9/96.6 | 97.3 | 82 | 0 |

All latencies above are milliseconds. The c192 error responses are HTTP 503 with
plain-text body `Service Unavailable`: uvicorn's h11 protocol returns that body
when its `--limit-concurrency 100` connection/task ceiling is exceeded (configured
in `backend/entrypoint.sh`). Successful throughput at c192 does not exceed the
c32 peak. Zero 503s were seen at 64 concurrent requests per replica; the
configured limit is 100 connections, and client-observed 503s begin at 96
concurrent requests per replica.

### One replica (backend-b removed)

| Concurrency | Throughput | p50 | p95 | p99 | max | Error rate | CPU a | DB CPU | Conns | Locks |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 12.38 | 84.2 | 103.1 | 108.5 | 111.0 | 0% | 72.5 | 41.0 | 41 | 0 |
| 2 | 17.88 | 116.8 | 135.9 | 139.4 | 139.5 | 0% | 98.3 | 51.3 | 41 | 0 |
| 4 | 18.88 | 208.8 | 265.3 | 281.1 | 286.6 | 0% | 100.5 | 56.0 | 41 | 0 |
| 8 | 19.00 | 413.0 | 487.6 | 522.4 | 566.9 | 0% | 102.4 | 59.1 | 41 | 0 |
| 16 | 18.00 | 858.7 | 1069.3 | 1125.2 | 1162.8 | 0% | 99.9 | 52.7 | 41 | 0 |
| 32 | 12.62 | 2286.6 | 3502.9 | 3756.9 | 3830.7 | 0% | 92.0 | 46.7 | 50 | 0 |
| 64 | 17.88 | 3292.9 | 4782.2 | 5715.8 | 5958.9 | 0% | 100.3 | 59.6 | 51 | 0 |
| 96 | 17.00 | 4624.5 | 7682.7 | 9349.0 | 9740.6 | 47.29% (122 × 503) | 101.5 | 62.1 | 51 | 0 |
| 128 | 15.50 | 5149.0 | 8178.5 | 8711.0 | 9482.0 | 48.33% (116 × 503) | 101.0 | 52.8 | 51 | 0 |
| 192 | 16.25 | 5650.2 | 8337.7 | 8919.0 | 9144.6 | 48.82% (124 × 503) | 99.6 | 51.5 | 51 | 0 |

Short 8-second windows on a shared host vary by roughly 10-15%, and a high
latency window (for example one-replica c32) can finish fewer requests inside
its measured window; treat the sweep as ceiling-bracketing rather than exact
per-level capacity. The error-free ceiling is consistent across repeated runs
at about 19 req/s for one replica and about 36 req/s for two.

## API-key cross-check and finding

Running the same protocol with the operator `mk_` API key instead of the admin
JWT gives the same ceiling (2 replicas: 36.38 req/s error-free peak at c16; 1
replica: 19.88 req/s at c4) but a worse overload profile:

| Observation | Admin JWT | Operator API key |
|---|---|---|
| Peak error-free throughput (2 / 1 replicas) | 36.00 / 19.00 req/s | 36.38 / 19.88 req/s |
| Fixed 10 req/s p95 (2 / 1 replicas) | 95.9 / 125.3 ms | 107.7 / 128.3 ms |
| Errors at c96, one replica | 47.3% | 74.4% |
| Errors at c192, two replicas | 47.2% | 60.9% |
| Max `Lock:transactionid` / `Lock:tuple` waiters (2 replicas) | 0 | 39 (c64), 43 (c96), 51 (c128), 50 (c192) |
| Max `Lock:transactionid` / `Lock:tuple` waiters (1 replica) | 0 | 15 (c64), 15 (c96), 19 (c128), 17 (c192) |

**Finding (reported, not fixed here):** every API-key-authenticated request
updates `org_api_keys.last_used_at` and flushes it in the auth transaction
(`backend/src/farna/auth/api_key.py:574-580`, called from
`backend/src/farna/auth/dependencies.py:350-364`). Under concurrency that
single-row UPDATE serialises requests on the same key and adds extra DB
round-trips; Postgres reports up to 51 sessions waiting on
`Lock:transactionid`/`Lock:tuple` at 2 replicas / 128 concurrency, and the
API-key path enters the 503 overload wall at lower effective capacity (74%
errors at c96 on one replica vs 47% for JWT). A throttled `last_used_at` update
(at most once per minute per key) or a non-blocking update would remove this
hot row. It is out of scope for this measurement task (no `backend/src`
changes).

## Limiting factor and headroom

1. **Per-replica backend CPU is the primary ceiling.** At saturation one
   backend container averages about 95-105% of one core (`cpu.stat` usage,
   peaks 110-135%) and delivers about 19 req/s of this mix. Two replicas deliver
   about 36 req/s, a 1.9x scaling factor, confirming the replicas are additive
   and the bottleneck is the single uvicorn process per replica, not the load
   balancer (nginx ~1-2% CPU) or Redis (~3% CPU). No `--workers` is set in
   `backend/entrypoint.sh`, so one replica uses one main process. The Helm chart
   caps a backend pod at `cpu: "1"` (`deploy/helm/farna-control/values.yaml`,
   backend resources), which is roughly the measured saturation point; brief
   peaks above one core may be throttled under that limit.
2. **uvicorn `--limit-concurrency 100` is the hard overload wall.** Zero 503s
   were seen at 64 concurrent requests per replica (one replica c64; two
   replicas c128), while 96 concurrent requests per replica (one replica c96;
   two replicas c192) produced 47-61% HTTP 503 `Service Unavailable` responses
   (JWT; higher on API-key). The body and the uvicorn h11 `limit_concurrency`
   check identify these as uvicorn's concurrency rejection, not a Postgres pool
   wait or a 5xx from the route (they never reach the app JSON error envelope).
3. **PostgreSQL is the second-order constraint and the scaling gate.** One
   replica at saturation uses ~47-65% mean DB CPU; two replicas push it to
   ~90-97% mean (peaks to 156%). No DB pool timeout or SQL error was observed:
   the errors in the sweep are all the uvicorn 503s. Connection count is the
   tighter limit for adding replicas: stock `max_connections=100`, observed max
   82 total connections at 2 replicas (79 app + 2 system), and each additional
   replica adds up to 20 + 10 application pool connections on top of worker
   pools. A third replica at default settings would cross 100. Postgres tuning
   (`max_connections`, pooling) is customer-owned; raise it before scaling out.
4. **Headroom at the documented 10 req/s load:** 2 replicas are at 28% of their
   36 req/s error-free ceiling (72% headroom, ~26 req/s spare); 1 replica is at
   53% of its 19 req/s ceiling (47% headroom, ~9 req/s spare). Latency degrades
   before the ceiling: with one replica p95 reaches 265 ms at 18.9 req/s (c4)
   and 488 ms at 19.0 req/s (c8); with two replicas p95 reaches 225 ms at 31.5
   req/s (c4) and 393 ms at 31.1 req/s (c8).

## Design-evidence replica sizing and alerting thresholds

**Measured sizing basis (deferred topology design evidence):** one replica's
error-free ceiling is ~19 req/s at p95 488 ms (c8) and its documented 10 req/s
load has p95 125 ms with only ~9 req/s spare; losing the only replica or
restarting it loses all capacity. Two replicas double the error-free ceiling to
~36 req/s and at the same 10 req/s load give p95 ~96 ms; losing one replica
still leaves the documented load served at p95 ~125 ms with zero errors. The
Helm chart defaults `backend.replicaCount` to 2 and renders a PDB at 2+
replicas. That sizing is design evidence for the deferred higher-availability
topology work (PKG-10), not a Beta or v1 support claim or recommendation;
`replicas >= max(2, ceil(target_rps / 10))` is the measured relationship, and a
deployment that keeps serving through a replica loss is deferred design work
(PKG-10), not a Beta or v1 supported shape. Raise PostgreSQL `max_connections`
or add a pooler before going beyond two replicas.

Alerting thresholds (design-evidence signals; sustained 5 minutes unless
stated):

| Signal | Warning | Critical | Action |
|---|---|---|---|
| Runs-list p95 latency | > 250 ms | > 500 ms | Scale backend replicas / investigate CPU and DB |
| HTTP error rate (5xx, incl. 503) | > 1% | > 5% | Scale out; 503 bursts are the uvicorn concurrency wall; check DB connections |
| Successful request rate per replica | > 10 req/s | > 15 req/s | Scale out before reaching the ~19 req/s single-replica ceiling |
| Backend container CPU | > 70% sustained | > 90% sustained | Scale out; measured saturation is ~100% of one core |
| PostgreSQL connection usage | > 80% of `max_connections` | > 90% | Raise `max_connections`/add pooler before adding replicas |

Where these values live in the deferred topology design:

- **Helm:** in the operator's values file over `deploy/helm/farna-control/values.yaml`:
  `backend.replicaCount` (default 2), `autoscaling.enabled` (default false),
  `autoscaling.minReplicas` (default 1; the measured two-replica floor is 2
  when HPA is enabled), `autoscaling.maxReplicas`,
  `autoscaling.targetCPUUtilizationPercentage` (default 75, aligned with the
  measured saturation point; lower toward 65-70 for more headroom), and
  `autoscaling.targetMemoryUtilizationPercentage` (default 80). The chart does
  not auto-set `minReplicas` to the backend default.
- **Docker Compose:** the measured two-replica comparison used two backend
  services (`--scale backend=2`) behind a reverse proxy; there is no
  autoscaler, and that layout is deferred design work (PKG-10), not a Beta or
  v1 supported topology. The bundled Gatus watchdog
  (`deploy/watchdog/config.yaml`) only checks readiness (`/healthz/ready` every
  60 s, 3 failures to alert); configure latency and error-rate alerts in the
  operator's LB/APM (for example the Prometheus/Grafana stack in `configs/`)
  using the thresholds above.
- This page is the reference for the thresholds; the cross-references live in
  [Deployment: Scaling](../deployment.md#scaling), the
  [upgrade process](../upgrade-process.md#upgrade-downtime-requirements) and the
  [upgrade runbook](upgrade-runbook.md).

## What was not measured

Read-only endpoints only (runs list, pipelines list); no run creation/trigger,
HITL writes, WebSocket event streams, MCP calls, auth login bursts, model calls,
sandbox/runner provisioning, Redis limits, or background workers under load. The
dataset is 80 seeded runs and 6 pipelines, smaller than a long-lived production
database. The host is shared (load average 11-14 on 16 vCPU), so absolute
numbers are a lower bound for an idle host; the two-versus-one ratio, the 503
wall, pool accounting and the API-key lock finding are structural.
