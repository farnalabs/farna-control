# Monitoring Configuration

Farna Control ships a built-in error tracking system (Community tier) and supports
optional third-party monitoring backends, also Community tier and with no license
key required.
This page covers configuration for all monitoring options.

## Backends

Four monitor backends are shipped with the app. At least one is always active.

| Backend | Tier | SDK | Default | Purpose |
|---|---|---|---|---|
| `builtin` | Community | None | Always | DB-backed error storage, dashboard, alerting |
| `sentry` | Community | `@sentry/vue` | Optional | Sentry error tracking + session replays |
| `datadog-rum` | Community | `@datadog/browser-rum` | Optional | Datadog RUM + Logs |
| `grafana-faro` | Community | `@grafana/faro-web-sdk` | Optional | Grafana Faro / OpenTelemetry |

## Built-in error capture

The built-in tracker records authenticated failures against the caller's
organisation and records pre-auth or otherwise organisation-less failures as
unattributed records (never a borrowed organisation, and no `error_events` row
is written). The aggregate is the record of truth: normalised route
(UUID and long hex segments, trailing numeric identifiers and slug-shaped final
segments collapse to `{id}`), method, status, error class, level, source,
environment, version, a UTF-8 message sample capped at 2048 bytes, a stack
sample capped at 8192 bytes and a context sample capped at 4096 bytes.
Occurrence count is cumulative, first seen stays fixed and last seen is
monotonic; window start is stored for the aggregate window but does not gate writes. The table has a hard
1000-row cap: when an insert exceeds it the oldest aggregates are evicted.
Identical failures within 5 seconds are suppressed in process; distinct-key
admissions are capped at 120 per 60 seconds per process. Database writes lock
per dedupe key. Unattributed records are excluded from organisation error
lists and exposed only to system administrators through `scope=unattributed`
on `GET /api/v1/errors/instance` and
`GET /api/v1/errors/instance/{error_id}`, with filters for numeric HTTP
status, exact level/source/environment and message search. The
`farna_unattributed_error_events_total` counter separates persisted,
discarded, suppressed and rate-limited outcomes. The error dashboard UI does not yet render
the unattributed scope, so during an incident check these system-admin
endpoints or the persisted `unattributed_error_aggregates` rows directly.

## Configuration

Backend selection uses two layers:

### Build-time (`VITE_MONITOR_BACKEND`)

Set as a Docker build arg. Controls which SDK code is compiled into the bundle.
Default: `builtin,sentry,datadog-rum,grafana-faro`

```dockerfile
ARG VITE_MONITOR_BACKEND="builtin,sentry"
ENV VITE_MONITOR_BACKEND=${VITE_MONITOR_BACKEND}
```

Set to `builtin` to exclude all third-party SDKs from the bundle:
```bash
docker build --build-arg VITE_MONITOR_BACKEND=builtin -t farna-control .
```

### Runtime (`FARNA_CONTROL_MONITOR_CONFIG`)

Set as a container environment variable. Controls which backends activate at
runtime without rebuilding the Docker image. Takes precedence over build-time.

```yaml
# docker-compose.yml
services:
  app:
    environment:
      FARNA_CONTROL_MONITOR_CONFIG: '{"monitorBackends":["builtin","sentry"],"sentry":{"dsn":"https://xxx@o123.ingest.sentry.io/123"}}'
```

### Per-backend env vars

| Env var | For | Required |
|---|---|---|
| `VITE_SENTRY_DSN` | Sentry DSN URL | Yes (for Sentry) |
| `VITE_DATADOG_RUM_CLIENT_TOKEN` | Datadog RUM client token | Yes (for Datadog RUM) |
| `VITE_GRAFANA_FARO_URL` | Grafana Faro collector URL | Yes (for Grafana Faro) |

These can be set at build time (`ARG`/`ENV` in Dockerfile) or at runtime via
`FARNA_CONTROL_MONITOR_CONFIG`.

## CSP

The backend `SecurityHeadersMiddleware` puts these domains in the
`Content-Security-Policy` `connect-src` directive on **every** response,
whether or not the matching backend is enabled at runtime. A backend whose
endpoint is not in this list is blocked by CSP until its domain is added.

### Default allowed domains

| Backend | Domains in `connect-src` |
|---|---|
| `sentry` | `*.ingest.sentry.io` |
| `datadog-rum` | `*.datadoghq.com`, `*.dd.dg`, `*.rum.browserevents.com` |
| `grafana-faro` | None by default – add the collector URL via `FARNA_CONTROL_MONITOR_DOMAINS` |

### Custom domains

For self-hosted Sentry, custom Grafana Faro collectors, or other custom
endpoints, set `FARNA_CONTROL_MONITOR_DOMAINS`:

```yaml
environment:
  FARNA_CONTROL_MONITOR_DOMAINS: "sentry.example.com,faro-collector.example.com"
```

These are appended to the `connect-src` directive. Note: semicolons are
rejected to prevent CSP injection.

## Upgrade Impact (from no monitoring to monitoring)

- **No `FARNA_CONTROL_MONITOR_CONFIG` set**: only the `builtin` backend activates.
  No data leaves the deployment. No behavior change.
- **npm dependencies increase**: the default Docker build installs all
  optional SDKs (`@sentry/vue`, `@datadog/browser-rum`, `@grafana/faro-web-sdk`).
  Run `pnpm install --no-optional` to exclude them (the frontend uses pnpm, not npm).
- **Existing errors**: the `source: 'frontend'` bugfix means frontend errors
  now successfully reach the DB for the first time. This is a free improvement.
- **No rebuild needed to switch backends**: use `FARNA_CONTROL_MONITOR_CONFIG` at
  runtime.

## Privacy Data Sheets

### Builtin

| Item | Detail |
|---|---|
| Domains contacted | None (same-origin only) |
| Data collected | Error message, stack trace, page URL, user agent |
| Cookies | None |
| Residency | Your own deployment |
| CSP required | None |

### Sentry

| Item | Detail |
|---|---|
| Domains contacted | `*.ingest.sentry.io`, `*.sentry.io` |
| Data collected | Error stack traces, breadcrumbs, user-agent, URL, performance metrics, session replays (if enabled) |
| Cookies | `sentry*` (session replay opt-out, ~1yr persistence) |
| Config knobs | `replaysSessionSampleRate` (0 = no replays), `replaysOnErrorSampleRate` (0 = no error replays), `tracesSampleRate` (0 = no performance) |
| Residency | Configurable via DSN endpoint (US: `o1.ingest.us.sentry.io`, EU: `o1.ingest.sentry.io`) |
| CSP required | `connect-src *.ingest.sentry.io` |

### Datadog RUM

| Item | Detail |
|---|---|
| Domains contacted | `*.datadoghq.com`, `*.dd.dg`, `*.rum.browserevents.com` |
| Data collected | RUM performance metrics, resource timings, user interactions, console logs (if enabled), viewport, page URL, user-agent |
| Cookies | `_dd_*`, `dd_*` (session replay, persistent ~1yr) |
| Config knobs | `sessionSampleRate` (0-100), `sessionReplaySampleRate` (0-100), `trackUserInteractions`, `trackResources`, `trackLongTasks` |
| Residency | Configurable via `site` parameter (US: `datadoghq.com`, EU: `datadoghq.eu`, US3: `us3.datadoghq.com`) |
| CSP required | `connect-src *.datadoghq.com *.dd.dg *.rum.browserevents.com` |

### Grafana Faro

| Item | Detail |
|---|---|
| Domains contacted | User-configured collector URL |
| Data collected | Error stack traces, OTEL traces, user-agent, page URL, resource timings, console logs |
| Cookies | None (Faro intentionally does not set cookies) |
| Config knobs | `url` (collector endpoint, required), `apiKey` (optional, for authenticated collectors) |
| Residency | Determined by collector URL (user-controlled) |
| CSP required | `connect-src <collector-url>` |

## Farna Agents bootstrap and bundle errors

Versioned harness agents fetch a pinned bundle and compile it before the harness
starts. Every failure is fail-closed and recorded on the run as a typed
`error_code`; the class, severity and retryability are defined in
`backend/src/farna/core/pipeline_engine/error_codes.py` and the operational
meaning is in [docs/operations/farna-agents.md](farna-agents.md) section 6.1.

Page on the two critical security-class codes (they indicate a tampered or
mis-pinned artefact, not a transient fault):

| Code | Error class | Alert severity | Retryable |
|---|---|---|---|
| `bootstrap.digest_mismatch` | security | critical | no |
| `agent_bundle.digest_mismatch` | security | critical | no |
| `agent_bundle.auth_failed` | security | warning | no |

`agent_bundle.auth_failed` is security-class but `warning` severity in the
registry (a refused, expired or revoked grant), so it is an operator signal
rather than a paging alert; page only on the two `digest_mismatch` codes.

The config/sandbox-class bootstrap codes (`bootstrap.runtime_missing`,
`bootstrap.version_incompatible`, `bootstrap.compile_failed`,
`bootstrap.path_collision`, `agent_bundle.unreachable`, `agent_bundle.invalid`,
`agent_bundle.too_large`) are warning-severity operator signals — a runner image
or control-URL misconfiguration, not a security event. A rising `warning` rate
on these during rollout points at the soak step in the runbook (section 3).
