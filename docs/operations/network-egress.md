# Network Egress Audit

> Last updated: 2026-12-28
>
> This document enumerates all outbound network connections made by Farna Control
> components. It is the single source of truth for data residency compliance
> (principle: `docs/core-principles.md` §9 "Self-hosted, no telemetry by
> default"; the PRD is retired) and SOC 2 evidence.
>
> The default-off expectations below are enforced by
> `backend/tests/unit/packaging/test_no_relay_phone_home.py` (a default run
> observes zero outbound attempts) and
> `backend/tests/integration/test_offline_single_org.py` (a single-organisation
> run completes with every non-loopback destination refused).

---

## 1. Default Configuration – Zero Egress

With default settings and **no connectors configured**, Farna Control makes **zero
external network calls**. There are no hardcoded DNS resolutions, phone-home
mechanisms, telemetry endpoints, or cloud API calls in the base runtime.

This satisfies the "no external DNS calls in default config" requirement.

### What runs locally (no egress)

| Service | Port | Notes |
|---|---|---|
| FastAPI backend | 8000 | Local listener, no egress |
| Vue frontend (dev) | 5173 | Dev server, no egress |
| Postgres | 5434 (local Docker) | Local container, no egress |
| Redis | 6380 (local Docker) | Local container, no egress |

### Sandbox job egress (mediated)

Broker-enabled Docker jobs do not get a direct internet route. With the default
`FARNA_CONTROL_EGRESS_MEDIATION=required`, a job joins only the internal
`farna-runner-mediated` network and its outbound traffic goes through the
deployment-run egress mediator (`python -m farna.core.egress_mediator`, port
`3128`; configured at the control plane with `FARNA_CONTROL_EGRESS_MEDIATOR_URL`
and optionally `FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL`). The mediator
authenticates the job's per-run general-egress token, enforces the sealed
destination policy, resolves and pins public addresses, and refuses private,
loopback, link-local and metadata addresses. The only exception is the exact
plain-HTTP model-broker origin the job calls, resolved from
`FARNA_CONTROL_EGRESS_BROKER_URL` (then
`FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER`, then
`FARNA_CONTROL_PUBLIC_URL`); even there only `POST` requests under
`/api/v1/egress/broker/<run_id>/proxy/` and the pinned
`GET /api/v1/agent-versions/<uuid>/bundle` fetch bypass the public-address
check; `CONNECT` to the broker origin is refused. The control plane probes `/health`
before container create and before minting an egress token, and fails closed
with `egress.mediator_unavailable` when the mediator is missing or unhealthy.
The compose runner overlays start the mediator on the app release image and
create the internal job network for a single-host stack; the native launcher
starts a host-side mediator bound to that network's bridge gateway only when
that gateway is bindable on the host. Docker Desktop and remote Docker engines
report a VM-side bridge gateway, so the launcher refuses the host mediator and
`farna-control doctor` fails the runner-network check until the mediator runs
as a container on the engine's mediated network (a remote engine also needs its
own internal network there; see `docs/operations/bundled-runner-rented-compute.md`).
Docker's embedded resolver on the internal bridge still forwards external name
lookups to the host resolver; DNS lookup traffic is a known unmediated channel,
not an approved payload path. Block external DNS for the mediated bridge at the
host firewall when DNS exfiltration is in scope.
Setting `FARNA_CONTROL_EGRESS_MEDIATION=unmediated` is the explicit opt-out
that restores the previous unrestricted Docker network route.

Model calls made through the control-plane broker proxy
(`POST /api/v1/egress/broker/{run_id}/proxy/{credential_env}/{upstream_path:path}`)
add one `model_call_metadata` observation capture per call (served model
identity, token counts, status and observed provenance, never prompt or response
content).

---

## 2. Telemetry & Observability

### OpenTelemetry (default: **disabled**)

| Setting | Default | Egress When Enabled |
|---|---|---|
| `FARNA_CONTROL_TELEMETRY_ENABLED` | `false` | When `true`: writes JSON lines to stdout (no network) |
| `FARNA_CONTROL_OTLP_TRACES_ENDPOINT` | not set | When set (with telemetry enabled): OTLP/**HTTP** POST of spans and metrics to that endpoint (default port `4318`, paths `/v1/traces` and `/v1/metrics`). Installs the provider in BOTH the API and the SAQ worker. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | not set | Standard OTel spelling of the same HTTP endpoint, used as a fallback |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | not set | Metrics-only endpoint override; defaults to the traces endpoint |
| OTel test connection (`POST /api/v1/settings/observability/test`) | – | Manual test: HTTPS POST to user-specified endpoint |

> **Protocol:** the shipped exporters are HTTP/protobuf (`opentelemetry-exporter-otlp-proto-http`). An endpoint on port **4317** is OTLP/gRPC and is not a valid value for any of the settings above. Metric label values use the same truncated-hash tenant/pipeline ids as the span attributes.

✅ **Data residency OK**: Telemetry is off by default. When opted in via `FARNA_CONTROL_TELEMETRY_ENABLED=true` (Settings > Runtime Configuration), only aggregate counters and sanitized error categories are exported, no personal data, pipeline content, API keys, or raw error messages. Organization ids are truncated hashes, not raw identifiers.

> **Cross-process note:** the runtime-config override applies to the web process immediately. The SAQ worker is a separate process with its own store instance, so for consistent cross-process behavior, set `FARNA_CONTROL_TELEMETRY_ENABLED` in the deployment environment rather than relying on the runtime override.

### Product analytics (default: **off**)

Opt-in aggregate usage metrics are never sent on a default install: with no
stored switch, no environment override and no partner licence requiring
analytics, the instance switch resolves off. All four gates must be on:

| Setting | Default | Egress condition |
|---|---|---|
| `FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL` | empty | Required; empty disables delivery. |
| `FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET` | empty | Required HMAC signing secret; empty disables delivery. The native launcher mints one only when an endpoint is configured. |
| Effective instance switch | off | Resolved by `core/product_analytics/consent.py`, first match wins: (1) stored `system_config.product_analytics_enabled` while the row exists (set by a system admin; clearing removes the row and falls through to the next rule); (2) `FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED` env when set - a set-but-blank value reads OFF (fail-closed), and an unset env var falls through rather than reading OFF; (3) installed licence `product_analytics_required` claim (a partner licence sets the default ON); (4) otherwise off. An explicit operator value (stored or env) wins over the licence claim, including an explicit OFF. |
| Organisation consent level | `off` | Must be `all`; the shipped default consent state is `off`. |

When every gate is on, the daily `metrics_dump` POSTs a signed batch to
`<configured endpoint>/api/v1/batch`. Skipped gates construct no batch and send
no request.

### Version update check (default: **disabled**)

`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED` (default `false`) is the hard egress
ceiling. While it is false no HTTP client is constructed on any update-check
path and no request is made, and stored admin config can never override it.

When the ceiling is true, `UpdateCheckService.resolve_config` resolves the feed
URL, interval and automatic-check toggle:

1. **Stored admin config** - `system_config.update_check.config`
   (`{auto_check_enabled, feed_url, interval_seconds}`), written by a system
   admin via `PUT /api/v1/admin/update-check/config` (or the admin UI). The
   stored toggle controls automatic checks only; it never grants egress.
2. **Settings / environment defaults** - used only when no stored config exists:
   `FARNA_CONTROL_UPDATE_CHECK_FEED_URL` (default empty) and
   `FARNA_CONTROL_UPDATE_CHECK_INTERVAL_SECONDS` (default `86400`, minimum
   `3600`). The feed URL is required for a successful check.

A manual `POST /api/v1/admin/update-check/run` by a system admin performs one
bare `GET` to the configured feed URL (no instance identifier, version or body)
whenever the ceiling is true, regardless of `auto_check_enabled`. When the
ceiling is false that endpoint answers `409` naming
`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`. No scheduler is wired.

| Setting | Default | Egress condition |
|---|---|---|
| `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED` | `false` | Hard ceiling: false constructs no HTTP client and makes no request on any path; stored config cannot override it. |
| `FARNA_CONTROL_UPDATE_CHECK_FEED_URL` | empty | Fallback feed URL only when no stored admin config exists. Required for a successful check; one bare `GET` to the operator-configured feed URL, with no instance identifier, version or body. |

### LangSmith

LangSmith tracing is disabled by default. It can be enabled per-org via the
settings UI, which stores an encrypted API key. Egress uses the configured
LangSmith endpoint.

---

## 3. Connectors (user-configured, opt-in)

All third-party API calls require explicit operator configuration. No connector
makes outbound calls until a user creates a ConnectorInstance with credentials.

| Connector | Default Base URL | Egress |
|---|---|---|
| GitHub | `https://api.github.com` | API calls on user-configured triggers |
| GitLab | `https://gitlab.com/api/v4` | API calls on user-configured triggers |
| Linear | `https://api.linear.app` | API calls on user-configured triggers |
| Jira | User-configured instance URL | API calls on user-configured triggers |
| Slack | `https://slack.com/api` | API calls on user-configured triggers |
| GitHub Actions CI | `https://api.github.com` | API calls on user-configured triggers |
| GitLab CI Runner | `https://gitlab.com/api/v4` | API calls on user-configured triggers |
| Filesystem | N/A (local) | No network egress |

### Default credential URLs

The Ollama model backend defaults to `http://localhost:11434/v1` – a local-only
address. All other model backends (Anthropic, OpenAI) require explicit
configuration of API keys and endpoints.

---

## 4. Webhooks (user-configured, opt-in)

Webhooks are fully user-configured. The operator provides the target URL. No
webhook payloads are sent to hardcoded endpoints.

- Delivery retries: up to 4 attempts (1 initial + 3 retries) with backoff
  delays of 1s, 5s, 30s (`MAX_ATTEMPTS` / `RETRY_DELAYS` in
  `backend/src/farna/core/notifier/__init__.py`); a 429 `Retry-After`
  response header is honored (capped at 60s)
- Signing: HMAC-SHA256 with per-webhook secret
- Payload: JSON body with run/event context

---

## 5. SSO / OIDC (user-configured, opt-in)

| Protocol | Egress |
|---|---|
| OIDC | HTTPS GET to the IdP's discovery URL (configured by operator) |
| SAML 2.0 | HTTPS POST to IdP's ACS endpoint (configured by operator) |

---

## 6. Plugin Registry / Library

---

## 7. Licensing

License validation is local-only. No phone-home calls are made. The license
key is verified against a local algorithm.

---

## 8. Frontend

The frontend makes API calls exclusively to the backend it was built for.
No third-party CDNs, analytics scripts, or tracking pixels are loaded.

- All JS/CSS is self-hosted (no CDN)
- No Google Analytics, Mixpanel, Segment, or similar
- No external font loading
- No tracking pixels

---

## 9. Summary

| Category | Default Egress | User-Configurable Egress |
|---|---|---|
| Telemetry (OTel) | None | Yes - when `FARNA_CONTROL_TELEMETRY_ENABLED=true` AND an OTLP/HTTP endpoint is set (`FARNA_CONTROL_OTLP_TRACES_ENDPOINT` or `OTEL_EXPORTER_OTLP[_METRICS]_ENDPOINT`) |
| Product analytics | None | Yes - only when endpoint URL + instance secret + effective instance switch (stored admin config / env when set / partner-licence claim) + org `all` consent are all on |
| Version update check | None | Yes - only when `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED=true` AND a feed URL is configured (stored admin config `PUT /api/v1/admin/update-check/config`, else `FARNA_CONTROL_UPDATE_CHECK_FEED_URL`) AND a manual check is run (`POST /api/v1/admin/update-check/run`) |
| Sandbox job egress | None outside the mediated job | Yes – broker-enabled Docker jobs use the deployment's egress mediator by default (`FARNA_CONTROL_EGRESS_MEDIATION=required`); the mediator enforces each job's sealed policy |
| Connectors | None | Yes – per-connector API config |
| Webhooks | None | Yes – per-webhook URL config |
| SSO/OIDC | None | Yes – IdP discovery URL |
| License check | None | None |
| Frontend | None | None |

All outbound network calls require explicit operator action. Farna Control
never initiates external connections without configuration.

---

## Appendix: Verification Commands

```bash
# Check if telemetry is enabled
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control env | grep FARNA_CONTROL_TELEMETRY_ENABLED

# Check if OTLP endpoint is configured
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control env | grep OTEL_EXPORTER_OTLP

# List all active connector instances (API)
curl -H "Authorization: Bearer $TOKEN" "$FARNA_CONTROL_URL/api/v1/connectors"

# List all configured webhook endpoints
curl -H "Authorization: Bearer $TOKEN" "$FARNA_CONTROL_URL/api/v1/admin/notifications"

# Verify no unexpected egress (requires host firewall / network policy monitoring)
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control netstat -tlnp  # listening only
```
