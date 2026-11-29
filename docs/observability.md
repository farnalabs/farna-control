# Observability, SLOs and the smoke probe

Scope: **Farnalabs-operated deployments only** - `staging-control.farna.dev` and
`control.farna.dev`. Modulo itself is self-hosted and air-gap capable. No
customer instance phones home, and no telemetry path in this document is active
unless the operator explicitly configures it. Every default is "off".

---

## 1. Telemetry defaults (air-gap safe)

| Knob | Default | Effect when set |
|---|---|---|
| `FARNA_CONTROL_TELEMETRY_ENABLED` | `false` | Enables the local stdout span exporter. Still exports nothing off-box. |
| `FARNA_CONTROL_OTLP_TRACES_ENDPOINT` | empty | Adds an OTLP batch span exporter to this endpoint. Empty = no exporter is created. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Standard OTel spelling, honoured as a fallback for the setting above. |

`otel_bridge.export.resolve_trace_endpoint()` reads the product setting first,
then the standard variable, and returns `None` when both are blank.
`setup_otel()` only creates an `OTLPSpanExporter` when it gets an endpoint, so an
air-gapped instance can neither reach nor attempt to reach a collector.

The shipped Fly configs (`fly.toml`, `deploy/fly/fly.staging.toml`) set
`FARNA_CONTROL_OTLP_TRACES_ENDPOINT = ""` deliberately: the variable exists so an
operator has one documented place to fill in, and its empty default keeps the
air-gap guarantee.

---

## 2. Metric instrument registry - the single source of truth

`farna.otel_bridge.export.INSTRUMENT_REGISTRY` declares every metric the shipped
Grafana dashboards (`configs/grafana/dashboards/`) and the SLO alert rules
(`configs/grafana/alerting/`) query. Do not add a panel first: add the spec to the
registry, then emit it.

| Instrument | Kind | Unit | Labels | Emitted at |
|---|---|---|---|---|
| `modulo_pipeline_duration_seconds` | histogram | s | `span_name`, `pipeline_name` | `LangGraphOtelBridge.end_run_root()` |
| `modulo_node_duration_seconds` | histogram | s | `span_name`, `pipeline_name`, `node_name` | `LangGraphOtelBridge._end_span()` (chain callbacks) |
| `modulo_runs_total` | counter | 1 | `pipeline_name`, `status` | `LangGraphOtelBridge.end_run_root()` |
| `modulo_runs_active` | gauge | 1 | `pipeline_name` | `start_run_root()` / `end_run_root()` |
| `modulo_llm_tokens_total` | counter | {token} | `cost_org_id`, `cost_pipeline_id`, `cost_model_id`, `llm_type` | `LangGraphOtelBridge._finalize_llm_span()` |
| `modulo_cost_usd_total` | counter | USD | `cost_org_id`, `cost_pipeline_id`, `cost_model_id` | `record_cost_usd()` - cost controller (see deferred work) |
| `modulo_hitl_reviews_total` | counter | 1 | `pipeline_name`, `hitl_status` | `record_hitl_review()` - HITL manager (see deferred work) |
| `modulo_hitl_review_time_seconds` | histogram | s | `pipeline_name` | `record_hitl_review_time()` - HITL manager |
| `modulo_hitl_reviews_active` | gauge | 1 | `pipeline_name` | `record_hitl_review()` / resolution path |
| `modulo_hitl_claim_tokens_total` | counter | 1 | `pipeline_name`, `status` | `record_hitl_claim_token()` - HITL manager |
| `modulo_run_queue_wait_seconds` | histogram | s | `pipeline_name` | `record_run_queue_wait()` - run claim path (see deferred work) |

`pipeline_name` is the dashboard/SLO label. The bridge takes it from
`LangGraphOtelBridge.set_run_context(org_id, pipeline_id, pipeline_name)`; when a
caller cannot supply one the value is `"unknown"` rather than an invented id, so a
panel can never misattribute a run.

`status` on `modulo_runs_total` is `error` when any instrumented span in the run
ended with an error (LangGraph's `on_*_error` callbacks), otherwise `ok`.

The helpers record through the process's global OTel `MeterProvider`, exactly
like every other `modulo_*` instrument in the product. Exporting those series
requires the deployment to configure a meter provider / collector-side scrape;
that is a pre-existing, repo-wide requirement and is not changed here. With no
meter provider the helpers are silent no-ops and never break a run.

### The oracle

`backend/tests/architecture/test_dashboard_instruments.py` parses every `expr`
(and templating query) in the dashboard JSON and the PromQL in
`configs/grafana/alerting/`, resolves histogram `_bucket`/`_sum`/`_count`
suffixes to their base instrument, and fails when a queried metric is not
declared in `INSTRUMENT_REGISTRY`. It also fails if a histogram-derived series
points at a non-histogram. That is the guard against future drift: a panel cannot
silently query an instrument nobody emits.

---

## 3. SLOs

Both SLOs cover the Farnalabs-operated deployments only.

### Run success rate

- **Target:** 99.0% of terminal pipeline runs succeed over a rolling 30 days.
- **Error budget:** 1.0% (roughly 7.2 hours of failure in 30 days).
- **SLI:**
  `sum(rate(modulo_runs_total{status="error"}[W])) / sum(rate(modulo_runs_total[W]))`.
- **Burn rate:** error ratio / 0.01.
- **Alert windows:**
  - fast - 1h and 5m windows, page at 14.4x burn (2% of the budget consumed in 1h);
  - slow - 6h and 30m windows, warn at 6.0x burn (5% of the budget consumed in 6h).

### Run queue wait

- **Target:** 95.0% of runs start within 50 seconds of being claimed, over a
  rolling 30 days (p95 queue wait <= 50s).
- **Error budget:** 5.0%.
- **SLI:**
  `1 - sum(rate(modulo_run_queue_wait_seconds_bucket{le="50"}[W])) / sum(rate(modulo_run_queue_wait_seconds_count[W]))`.
  The `le="50"` bucket is one of the OTel default histogram boundaries; a custom
  bucket layout must keep it or update this SLI.
- **Burn rate:** slow-run ratio / 0.05.
- **Alert windows:** identical shape (1h/5m at 14.4x, 6h/30m at 6.0x).

### Error-budget policy

1. **Fast burn (critical, page).** Freeze non-urgent deploys to the affected
   environment until the fast window is under 2x burn. Triage the failing runs
   and the change that preceded them.
2. **Slow burn (warning, ticket).** Any sustained 6h burn above 6x opens a
   follow-up ticket; no deploy freeze, but the next release must include a fix or
   an explicit written acceptance.
3. **Budget exhausted (1.0% / 5.0% consumed).** Reliability work takes priority
   over feature delivery for the affected environment until the 30-day budget
   recovers above 25% remaining.
4. Every alert carries `runbook_url`; the anchor below is the runbook.

### Alert provisioning

Rules live in `configs/grafana/alerting/farnalabs-slo-alerts.yml` (Grafana
unified alerting, `apiVersion: 1`). Every rule carries `scope:
farnalabs-operated` so a shared notification receiver can filter customer-irrelevant
noise out. The bundled local stack mounts datasources and dashboards only; to
provision the rules, add:

```yaml
# docker-compose.local.yml, grafana service
volumes:
  - ./configs/grafana/alerting:/etc/grafana/provisioning/alerting
```

### Runbooks

#### Run success rate

1. Open the Pipeline Performance dashboard and confirm the error-rate panel is
   the one burning.
2. Identify the first failing run after the last deploy (`/api/v1/runs?status=error`).
3. Check worker liveness and the deploy that preceded the burn; roll back if the
   error introduced with the deploy.
4. If no deploy correlates, check model-backend health and sandbox capacity.

#### Run queue wait

1. Confirm the queue depth and that workers are alive (`/healthz/ready`,
   worker-liveness alert).
2. Check sandbox concurrency limits and whether runs are claimed but never
   started.
3. Scale workers only after confirming the queue is the bottleneck, not a stuck
   worker.

---

## 4. Smoke probe

`.github/workflows/smoke-probe.yml` runs every 15 minutes (and on manual
dispatch) against both Farnalabs-operated environments, as a matrix. It executes
the `smoke` Playwright project - the `@smoke` tagged subset - never the full
suite.

- **Read-only:** `E2E_SKIP_SEED=true` disables the global-setup seeding; the
  `@smoke` journeys only read routes and render pages.
- **Least privilege:** `permissions: contents: read`, `persist-credentials:
  false`, no `pull_request` trigger.
- **Credentials:** `vars.SMOKE_ADMIN_EMAIL` + `secrets.SMOKE_ADMIN_PASSWORD`.
  A missing credential fails the job with an `::error::` annotation; the password
  is never printed.
- **Visible failure:** the Playwright step fails the job and a following
  annotation step names the environment and base URL.
- **Targets:** base URL from `vars.SMOKE_BASE_URL_STAGING` /
  `vars.SMOKE_BASE_URL_PROD`, falling back to `https://staging-control.farna.dev`
  and `https://control.farna.dev`.

Local equivalent:

```bash
cd frontend
pnpm exec playwright test --list --grep @smoke   # show the subset
pnpm exec playwright test --project=smoke        # run it
```

---

## 5. Deferred wiring (known, tracked)

The registry declares the full contract; three emitters live outside the
`otel_bridge` module that FAR-2704 was allowed to change. They are called through
the public helpers in `farna.otel_bridge.export` and need one call each:

| Instrument | Call site still to wire | Helper |
|---|---|---|
| `modulo_cost_usd_total` | cost finalisation in `core/cost_controller` | `record_cost_usd(...)` |
| `modulo_hitl_*` | HITL gate transitions / claim tokens in `core/hitl_manager` | `record_hitl_review(...)`, `record_hitl_review_time(...)`, `record_hitl_claim_token(...)` |
| `modulo_run_queue_wait_seconds` | the run-claim path before execution starts | `record_run_queue_wait(...)` |
| `pipeline_name` label | `set_run_context(org_id, pipeline_id, pipeline_name)` in `core/pipeline_engine/executor_parts/run_execute.py` | pass the pipeline's name |

Until those calls land, the corresponding panels read "No data" and the
queue-wait SLO evaluates to `NoData` (which the alert rule surfaces as
`noDataState: NoData`, never as a false green).
