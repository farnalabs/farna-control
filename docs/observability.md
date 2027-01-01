# Observability, SLOs and the smoke probe

Scope: **Farnalabs-operated deployments only** - `staging-control.farna.dev` and
`control.farna.dev`. Farna Control itself is self-hosted and air-gap capable. No
customer instance phones home, and no telemetry path in this document is active
unless the operator explicitly configures it. Every default is "off".

The optional agent trace reference (a run's typed link to the trace its harness
wrote to the customer's own Langfuse) is a self-hosted product feature rather
than Farnalabs-operated telemetry; see
[operations/agent-trace-reference.md](operations/agent-trace-reference.md).

---

## 1. Telemetry defaults (air-gap safe)

| Knob | Default | Effect when set |
|---|---|---|
| `FARNA_CONTROL_TELEMETRY_ENABLED` | `false` | **Master switch.** When `false` no exporters are installed at all - not the stdout span exporter and not the OTLP trace/metric providers, even if an endpoint is named. When `true`, the stdout exporter is active and the OTLP providers are installed only if an endpoint is set. |
| `FARNA_CONTROL_OTLP_TRACES_ENDPOINT` | empty | With telemetry **enabled**, installs a real `TracerProvider` **and** `MeterProvider` exporting to this endpoint over **OTLP/HTTP** (`:4318`, path `/v1/traces`). Empty = neither OTLP provider is installed. Setting only the endpoint (without `FARNA_CONTROL_TELEMETRY_ENABLED=true`) exports nothing. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Standard OTel spelling of the same HTTP endpoint, honoured as a fallback. |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | unset | Overrides the metrics endpoint only. When unset, the metrics URL is **derived** from the traces endpoint by rewriting its signal path to `/v1/metrics` (one collector port, the correct path per signal). |

`otel_bridge.export.resolve_trace_endpoint()` reads the Pydantic setting
`Settings.otlp_traces_endpoint` **first** (so a value supplied through `.env`
counts, not only the process environment), then the two environment spellings,
and returns `None` when all are blank.

`resolve_metrics_endpoint(trace_endpoint)` reuses that value with
`/v1/traces` rewritten to `/v1/metrics` (a base URL gains `/v1/metrics`). This
is what keeps the metric exporter off the trace pipeline: pointing
`OTLPMetricExporter` at the traces URL made every batch POST to `/v1/traces`,
where the collector's trace pipeline drops it, so no metric ever arrived.

**Protocol.** Both exporters are the HTTP/protobuf ones
(`OTLPSpanExporter` / `OTLPMetricExporter` from
`opentelemetry-exporter-otlp-proto-http`). An OTLP/HTTP endpoint is port **4318**
with a `/v1/traces` or `/v1/metrics` path. The shipped collector enables BOTH
receiver transports - `http` on **4318** (what these exporters use) and `grpc`
on **4317** (for gRPC clients) - and `docker-compose.local.yml` publishes both.
A gRPC endpoint must NOT be configured in these variables; the SDK exporter here
speaks HTTP/protobuf.

**Where it is installed.** `setup_otel()` runs in the API process
(`api/main.py`) *and* in the SAQ worker startup hook
(`core/saq_worker.py::_startup_event_bus_hook`). The worker is the process that
executes runs, so installing the providers only in the API left the global meter
provider as the SDK's no-op proxy in the worker - every metric was silently
discarded. `shutdown_otel()` flushes and closes BOTH providers, and the worker's
shutdown hook calls it.

**Proxy detection.** `get_meter()` treats the SDK's `_ProxyMeterProvider` as
"unconfigured" and logs one warning per process, instead of writing into a no-op
that looks configured.

The shipped Fly configs (`fly.toml`, `deploy/fly/fly.staging.toml`) set
`FARNA_CONTROL_OTLP_TRACES_ENDPOINT = ""` deliberately: the variable exists so an
operator has one documented place to fill in, and its empty default keeps the
air-gap guarantee. To activate the metrics and OTLP exporters after filling in
an endpoint, also set `FARNA_CONTROL_TELEMETRY_ENABLED=true`; the endpoint alone
never enables telemetry.

---

## 2. Metric instrument registry - the single source of truth

`farna.otel_bridge.export.INSTRUMENT_REGISTRY` declares every metric the shipped
Grafana dashboards (`configs/grafana/dashboards/`) and the SLO alert rules
(`configs/grafana/alerting/`) query, together with the production module that
emits it (`emitted_at`). Do not add a panel first: add the spec, wire the emit
call, then update the dashboard.

### Exported series names

`configs/otel-collector.yml` sets **no** `namespace` and
`add_metric_suffixes: false`. Every instrument is already `modulo_`-prefixed, so
a collector namespace would have exported `modulo_modulo_*` while every panel
queried `modulo_*` - a permanently empty dashboard. The transform is therefore:

| Instrument kind | Exported series |
|---|---|
| counter / gauge | the instrument name verbatim |
| histogram | `<name>_bucket`, `<name>_sum`, `<name>_count` |

The architecture oracle recomputes this transform from the collector file and
fails on any mismatch, so the dashboards, the SLO rules and the collector cannot
drift apart again.

| Instrument | Kind | Unit | Labels | Emitted at |
|---|---|---|---|---|
| `modulo_pipeline_duration_seconds` | histogram | s | `span_name`, `pipeline_name` | `emit_terminal_run_telemetry` on every terminal write (not a span callback) |
| `modulo_node_duration_seconds` | histogram | s | `span_name`, `pipeline_name`, `node_name` | `LangGraphOtelBridge._end_span()` (graph nodes only; the root chain span is excluded) |
| `modulo_runs_total` | counter | 1 | `pipeline_name`, `status` | `emit_terminal_run_telemetry` on every terminal write - independent of the root span |
| `modulo_runs_active` | gauge | 1 | `pipeline_name` | `start_run_root()` / `end_run_root()` |
| `modulo_llm_tokens_total` | counter | {token} | `cost_org_id`, `cost_pipeline_id`, `cost_model_id`, `llm_type` | `LangGraphOtelBridge._finalize_llm_span()` |
| `modulo_cost_usd_total` | counter | USD | `cost_org_id`, `cost_pipeline_id`, `cost_model_id` | `core/cost_controller/finalize.py` after the ledger row commits |
| `modulo_hitl_reviews_total` | counter | 1 | `pipeline_name`, `hitl_status` | `core/hitl_manager` - gate fire (`reached`) / decision (`approved`\|`rejected`) |
| `modulo_hitl_review_time_seconds` | histogram | s | `pipeline_name` | `core/hitl_manager::_decide` (decision time - gate fire time) |
| `modulo_hitl_reviews_active` | gauge | 1 | `pipeline_name` | `core/hitl_manager::sync_active_gauge` (absolute DB count) and `emit_terminal_run_telemetry` |
| `modulo_hitl_claim_tokens_total` | counter | 1 | `pipeline_name`, `status` | `core/hitl_manager` - `claim()`, `expire_stale()` |
| `modulo_run_queue_wait_seconds` | histogram | s | `pipeline_name` | `executor_parts/admission.py` at the `pending -> running` claim |

`pipeline_name` is the dashboard/SLO label. The execute path takes it from the
`safe_pipeline_name` lookup at the run-claim transition; the resume path passes
`pipeline.name` from the `Pipeline` row it already loads. When neither is
available the value is `"unknown"`, never an invented id.

`status` on `modulo_runs_total` is `ok` for a committed `complete` run and
`error` for every other committed terminal status (`failed`, `cancelled`,
`rejected`, `check_failed`, ...). A run that parks at a HITL gate is NOT counted
here - it is not terminal; it is counted when its resumed execution terminates.
Spans without a deterministic `thread_id` are counted too, because the outcome
comes from the run status, not from a span callback.

The run sample comes from `emit_terminal_run_telemetry`, called by EVERY
terminal writer, not only `cost_controller.finalize`: the dispatcher-reconcile
terminalizers (`hitl_review_expired`, `executor_stalled`, the age gate,
`dispatch_failed`, ...), the derived-deadline/cancel cost writer and
`fail_run_terminal` (the raw failure write shared by the watchdog,
heartbeat-loss and worker-shutdown paths) all emit it too. A run that reaches a
terminal state on any of those paths is therefore counted, including one with
no OTel root span and the terminal classes that reach finalize through a
re-raised `CancelledError` / `NodeCancelledError` / `SandboxNodeFailedError`.
The emission is idempotent per run id, so a path that also re-finalises a run
still counts it exactly once.

`modulo_hitl_reviews_active` is a level derived from the DATABASE at each
transition (`HITLManager.sync_active_gauge`) and at every terminal write
(`emit_terminal_run_telemetry`): an undecided gate counts while its run is not
terminal. That makes it an absolute count in every process, and a decided /
superseded / expired / cancelled gate brings it back down instead of leaking a
process-local `+1` that never returns.

`cost_org_id` / `cost_pipeline_id` are truncated SHA-256 values - the SAME ones
the span attributes carry. Raw tenant UUIDs are never label values: that would
break the "cannot be linked to your instance" consent copy and create unbounded
Prometheus cardinality. `cost_model_id` is the model name on
`modulo_llm_tokens_total` (where the bridge knows it) and a CURATED cost
component key (`llm_tokens`, `sandbox_infra`, ...) on `modulo_cost_usd_total`,
because finalisation prices a run without seeing which model produced the
tokens.

### Local stack

`docker-compose.local.yml` (`--profile observability`) provisions:
otel-collector (4318 OTLP/HTTP, 4317 gRPC, 8889 prometheus), Prometheus
(`configs/prometheus.yml`, scraping `otel-collector:8889`), Grafana (datasource
uid `prometheus`, dashboards). The SLO rules are NOT mounted by default; adding
`./configs/grafana/alerting:/etc/grafana/provisioning/alerting` to the Grafana
service is an operator step (section 3).

### The oracle

`backend/tests/architecture/test_dashboard_instruments.py`:

1. computes the exported names from `configs/otel-collector.yml` and fails when a
   dashboard or SLO query is not one of them (its extractor matches any
   Prometheus selector, not only `modulo_*` names);
2. fails when a queried instrument has no `emitted_at` call site that actually
   calls its emit helper (the four declared-but-never-emitted instruments are the
   defect this catches);
3. fails when an alert rule's `datasourceUid` is not declared by
   `configs/grafana/datasources/prometheus.yml` (which declares `uid: prometheus`);
4. fails when Prometheus has no scrape job for `otel-collector:8889` or compose
   does not mount `configs/prometheus.yml`.

---

## 3. SLOs

Both SLOs cover the Farnalabs-operated deployments only.

### Run success rate

- **Target:** 99.0% of terminal pipeline runs succeed over a rolling 30 days.
- **Error budget:** 1.0% (roughly 7.2 hours of failure in 30 days).
- **SLI:** `sum(rate(modulo_runs_total{status="error"}[W])) / sum(rate(modulo_runs_total[W]))`.
- **Burn rate:** error ratio / 0.01.
- **Fast rule (critical, `for: 5m`), relative window 1h:**

  ```promql
  (
    (((sum(rate(modulo_runs_total{status="error"}[5m])) or vector(0)) / sum(rate(modulo_runs_total[5m]))) / 0.01)
    <
    (((sum(rate(modulo_runs_total{status="error"}[1h])) or vector(0)) / sum(rate(modulo_runs_total[1h]))) / 0.01)
  )
  or
  (((sum(rate(modulo_runs_total{status="error"}[1h])) or vector(0)) / sum(rate(modulo_runs_total[1h]))) / 0.01)
  ```
- **Slow rule (warning, `for: 30m`), relative window 6h:** the same expression
  with `[30m]` / `[6h]` and a threshold of `6`.

`(short < long) or long` is the element-wise minimum of the short and long
window burn rates - PromQL has no `min()` over two vectors, and a multi-argument
aggregation (`min by () (a, b)`) does not parse. Taking the minimum means the
rule fires only when BOTH windows breach the threshold. Each rule's Grafana
`condition` points at the `threshold` expression node (the `gt 14.4` / `gt 6`
comparison), not at the raw query: a condition on the bare query fires on any
non-zero value.

The numerator carries `or vector(0)`: with no errors the selector is empty, and
without the fallback the whole expression is empty (`NoData`) on a HEALTHY
system. A healthy system now evaluates to burn 0.

### Run queue wait

- **Target:** 95.0% of runs start within 50 seconds of being created, over a
  rolling 30 days (p95 queue wait <= 50s).
- **Error budget:** 5.0%.
- **SLI:** `1 - sum(rate(modulo_run_queue_wait_seconds_bucket{le="50"}[W])) / sum(rate(modulo_run_queue_wait_seconds_count[W]))`.
  `le="50"` is one of the OTel default histogram boundaries; a custom bucket
  layout must keep it or update this SLI.
- **Fast rule (critical, `for: 5m`):**

  ```promql
  (
    (((1 - (sum(rate(modulo_run_queue_wait_seconds_bucket{le="50"}[5m])) / sum(rate(modulo_run_queue_wait_seconds_count[5m])))) or vector(0)) / 0.05)
    <
    (((1 - (sum(rate(modulo_run_queue_wait_seconds_bucket{le="50"}[1h])) / sum(rate(modulo_run_queue_wait_seconds_count[1h])))) or vector(0)) / 0.05)
  )
  or
  (((1 - (sum(rate(modulo_run_queue_wait_seconds_bucket{le="50"}[1h])) / sum(rate(modulo_run_queue_wait_seconds_count[1h])))) or vector(0)) / 0.05)
  ```
- **Slow rule (warning, `for: 30m`)** uses `[30m]` / `[6h]` and a threshold of `6`.
  As with the run-success rule, `(short < long) or long` takes the element-wise
  minimum so both windows must breach, and the rule's `condition` points at the
  `threshold` node.
- **Data path:** the histogram is recorded in `admission.py` at the claim
  transition, so this SLO has real samples; it is not `NoData` by construction.

### Zero traffic

The burn-rate rules can no longer report "no runs at all" (their denominator is
empty and the numerator is forced to 0). A separate critical rule,
`modulo-slo-run-traffic-zero`, pages when

```promql
sum(rate(modulo_runs_total[30m])) or vector(0)
```

is below `0.0001` for 15 minutes, and it sets `noDataState: Alerting` so an
absent series pages too. Healthy (burn 0) and dead (no traffic / no scrape) are
now distinguishable.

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
4. Every alert carries `runbook_url`; the anchors below are the runbooks.

### Alert provisioning

Rules live in `configs/grafana/alerting/farnalabs-slo-alerts.yml` (Grafana
unified alerting, `apiVersion: 1`). Every rule carries
`scope: farnalabs-operated`. Every rule addresses `datasourceUid: prometheus`,
which `configs/grafana/datasources/prometheus.yml` declares. The bundled local
stack mounts datasources and dashboards only; to provision the rules, add:

```yaml
# docker-compose.local.yml, grafana service
volumes:
  - ./configs/grafana/alerting:/etc/grafana/provisioning/alerting
```

**Delivery is an operator step.** These files provision RULES only; a Grafana
contact point and a notification policy do not ship (they are
environment-specific). Route on the labels every rule carries:
`scope="farnalabs-operated"` and `severity="critical"` (fast burn, zero traffic)
or `severity="warning"` (slow burn). Until a contact point exists the rules
evaluate and record state but page nobody. See
`configs/grafana/alerting/README.md`.

### Runbooks

#### Run success rate

1. Open the Pipeline Performance dashboard and confirm the error-rate panel is
   the one burning.
2. Identify the first failing run after the last deploy (`/api/v1/runs?status=error`).
3. Check worker liveness and the deploy that preceded the burn; roll back if the
   error was introduced with the deploy.
4. If no deploy correlates, check model-backend health and sandbox capacity.

#### Run queue wait

1. Confirm the queue depth and that workers are alive (`/healthz/ready`,
   worker-liveness alert).
2. Check sandbox concurrency limits and whether runs are claimed but never
   started.
3. Scale workers only after confirming the queue is the bottleneck, not a stuck
   worker.

#### Zero traffic

1. Check `/healthz/ready` and worker liveness - are runs being executed at all?
2. Check the metrics path: the collector's `8889` endpoint, Prometheus's
   `up{job="otel-collector"}` and the worker's OTLP endpoint setting. A dead
   exporter looks exactly like an idle system on every panel.
3. If traffic is genuinely zero (nothing scheduled), this alert is expected;
   silence it for the window rather than deleting the rule.

---

## 4. Smoke probe

`.github/workflows/smoke-probe.yml` runs every 15 minutes (and on manual
dispatch) against both Farnalabs-operated environments, as a matrix. It executes
the `smoke` Playwright project - the `@smoke` tagged subset - never the full
suite.

- **One authentication write per run.** `E2E_SKIP_SEED=true` disables the
  global-setup data seeding, and **global setup performs exactly one real
  login**, saving `storageState-staging.json`. The `smoke` Playwright project
  sets `use.storageState` to that file, so every `@smoke` test starts
  authenticated and none calls `loginAsAdmin` on a remote target. The two tests
  that exercise a real failed login and a real successful login are tagged
  `@regression`, NOT `@smoke`, because they would authenticate again on every
  15-minute tick (and a repeated failed login can trip lockout counters). The
  probe is therefore read-dominated, not strictly read-only.
- **Least privilege:** `permissions: contents: read`, `persist-credentials:
  false`, no `pull_request` trigger.
- **Credentials:** `vars.SMOKE_ADMIN_EMAIL` + `secrets.SMOKE_ADMIN_PASSWORD`.
  A missing credential fails the job with an `::error::` annotation; the password
  is never printed.
- **No retries:** the `smoke` Playwright project sets `retries: 0`. A probe
  reports a failure fast; retrying twice triples the request volume against an
  already-degraded target.
- **Visible failure:** the Playwright step fails the job and a following
  annotation step names the environment and base URL. The job allows 25 minutes
  and the run step 15, so a deploy that restarts machines (global setup polls
  `/healthz` for up to 5 minutes) still has room to complete.
- **Targets:** base URL from `vars.SMOKE_BASE_URL_STAGING` /
  `vars.SMOKE_BASE_URL_PROD`, falling back to `https://staging-control.farna.dev`
  and `https://control.farna.dev`.

Local equivalent:

```bash
cd frontend
pnpm exec playwright test --list --grep @smoke   # show the subset
pnpm exec playwright test --project=smoke        # run it
```
