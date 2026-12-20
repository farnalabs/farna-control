# Network Egress Audit

> Last updated: 2026-12-20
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

`UpdateCheckService.resolve_config` resolves the check's configuration in this
order, first match wins:

1. **Stored admin config** - `system_config.update_check.config` (`{enabled,
   feed_url, interval_seconds}`), written by a system admin via
   `PUT /api/v1/admin/update-check/config` (or the admin UI). When a stored
   config exists it is used verbatim: it can enable the check with a feed URL
   without either environment variable being set, and a stored `enabled: false`
   disables it even when the environment enables it.
2. **Settings / environment defaults** - used only when no stored config exists:
   `FARNA_CONTROL_UPDATE_CHECK_ENABLED` (default `false`) and
   `FARNA_CONTROL_UPDATE_CHECK_FEED_URL` (default empty). The feed URL is
   required when the check is enabled.

When disabled, no HTTP client is constructed and no request is made. When
enabled, one bare `GET` to the configured feed URL, with no instance identifier,
version or body.

| Setting | Default | Egress condition |
|---|---|---|
| `FARNA_CONTROL_UPDATE_CHECK_ENABLED` | `false` | Fallback default only when no stored admin config exists. Disabled constructs no HTTP client and makes no request. |
| `FARNA_CONTROL_UPDATE_CHECK_FEED_URL` | empty | Fallback default only when no stored admin config exists. Required when enabled; one bare `GET` to the operator-configured feed URL, with no instance identifier, version or body. |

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
| Version update check | None | Yes - only when enabled with a feed URL, via stored admin config (`PUT /api/v1/admin/update-check/config`) or, when no stored config exists, `FARNA_CONTROL_UPDATE_CHECK_ENABLED=true` AND `FARNA_CONTROL_UPDATE_CHECK_FEED_URL` set |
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
