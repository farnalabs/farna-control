# Configuration Reference

Complete reference for all environment variables supported by Farna Control. Variables are grouped by function.

---

## Required

| Variable | Description | Example |
|----------|-------------|---------|
| `DATABASE_URL` | Async PostgreSQL connection string | `postgresql+asyncpg://farna_control:pass@localhost:5434/farna_control` |
| `SECRET_KEY` | JWT signing key, minimum 32 bytes | `openssl rand -base64 32` |
| `FERNET_KEY` | Fernet encryption key, 44-char base64 | `python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |

The application refuses to start if any required variable is absent or invalid.

---

## Database

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | **Yes** | – | `postgresql+asyncpg://user:pass@host:port/db` |
| `DATABASE_ADMIN_URL` | No | – | Privileged owner-role connection string read directly by Alembic from the process environment, the launcher-pinned config, or the `.env` file in `backend/` (not a `Settings` field). When set it wins over `DATABASE_URL` for migrations, so `uv run alembic upgrade heads` runs as the table owner rather than the RLS-bound app role. It is also the privileged connection for the role bootstrap (`python -m farna.db.bootstrap_role` requires it) and the URL `farna-control restore --db-url` points at. If neither it nor `DATABASE_URL` is set, migrations refuse to run instead of defaulting to a local database (FAR-2183). |
| `FARNA_CONTROL_DB` | No | `postgres` | Supported: `postgres` only. `sqlite` is refused unless the test-only `FARNA_CONTROL_ALLOW_SQLITE=1` opt-in is also set (never an operator option, never a deployment backend). `mariadb` and `mysql` are rejected at startup. |
| `FARNA_CONTROL_ALLOW_SQLITE` | No | `false` | **TEST-ONLY escape hatch, not an operator option.** Permits `FARNA_CONTROL_DB=sqlite` for the automated test suite, and only together with a SQLite `DATABASE_URL`. Never set it in a deployment; PostgreSQL 16, 17 and 18 are the only supported runtime versions (ADR 071 amends ADR 068; see [`docs/system-requirements.md`](./system-requirements.md)). |
| `FARNA_CONTROL_SYSTEM_DATABASE_URL` | No | `""` | Dedicated connection string for cross-org system cron jobs (`farna_control_system` role). The system worker's cross-org crons (including `dispatcher_reconcile`, which gates `/healthz/ready`) **require** a value and fail closed without one: there is no silent fallback to the RLS-bound `DATABASE_URL`, which would read zero rows. The shipped compose files and the native launcher supply it; a plain-process deployment must set it explicitly (in the test suite, point it at the same in-memory database). |

PostgreSQL is the only supported database engine (ADR 068). The supported
server versions are 16, 17 and 18; ADR 071
(`Repos/devtools/adr/071-supported-postgresql-range.md`) amends ADR 068 with that tested range,
and the authoritative statement lives in
[`docs/system-requirements.md`](./system-requirements.md). The tenant boundary
is PostgreSQL row-level security, and the Alembic migration chain is
PostgreSQL-only, so no other backend can stand in for it. SQLite is used only by
the automated test suite.

### DB Capacity Monitor

Controls a 98% hard-stop that refuses new runs when database capacity is nearly full.

Capacity is **auto-detected by default**; there is normally nothing to configure. The
monitor resolves a capacity figure from the first available source and compares
it with that source's usage numerator: the measured database size (`pg_database_size`) for
`env` and `platform`, or the mounted volume's used space (`total - free`) for
`filesystem`. The hard-stop applies in `DB_CAPACITY_MODE=fixed` only (the default),
refusing to create new runs once usage reaches `DB_CAPACITY_HARD_STOP_PCT`.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DB_CAPACITY_MODE` | No | `fixed` | Capacity mode: `fixed` (enforced), `elastic` (advisory only), or `disabled` |
| `DB_CAPACITY_SOURCE` | No | `auto` | Where capacity comes from: `auto`, `env`, `filesystem`, or `disabled` |
| `DB_CAPACITY_PATH` | No | Compose: `/var/lib/farna/db-volume`; Settings: `/var/lib/modulo/db-volume` | Mount point of the Postgres data volume, for the `filesystem` source. The shipped Compose files set this path and mount the `postgres_data` volume there (`docker-compose.prod.yml`), so on a Compose deployment that path wins; a plain-Python deployment falls back to the `Settings` field default, which is the pre-rebrand path shown in the default column |
| `DB_CAPACITY_BYTES` | No | `None` | Explicit capacity in bytes. An **override**, not a requirement - see below |
| `DB_CAPACITY_BYPASS` | No | `false` | Operator bypass for the 98% hard-stop (e.g. deliberate migrations) |
| `DB_CAPACITY_HARD_STOP_PCT` | No | `98.0` | Percent of capacity at/above which new runs are refused (mode=fixed only) |
| `DB_CAPACITY_PLATFORM_PROVIDER` | No | `auto` | Provider capacity probe for an unmountable DB volume: `auto`/`fly`, or `none` to disable |
| `DB_CAPACITY_FLY_APP` | For the Fly probe | - | Fly **app** whose volume holds the Postgres data directory (e.g. `modulo-app-db`) |
| `DB_CAPACITY_FLY_VOLUME` | No | - | Fly volume name (or id) to read; empty means the app's single volume |
| `DB_CAPACITY_FLY_API_TOKEN` | For the Fly probe | - | Fly API token (read access to that app's volumes). Set as a secret, never inline |

#### How capacity is detected

`DB_CAPACITY_SOURCE` selects the detection strategy:

| Value | Behavior |
|-------|-----------|
| `auto` (default) | Tries `env`, then `filesystem`, then `platform`; uses the first source that resolves |
| `env` | Uses `DB_CAPACITY_BYTES` only. The pre-auto-detection behavior, kept as an escape hatch |
| `filesystem` | Measures the filesystem at `DB_CAPACITY_PATH` only |
| `disabled` | Resolves nothing at all, even when `DB_CAPACITY_BYTES` is set |

An unrecognized value falls back to `auto`.

- **`env`** uses `DB_CAPACITY_BYTES` as the capacity and the measured database size as
  the numerator.
- **`filesystem`** uses the total size of the mounted filesystem at `DB_CAPACITY_PATH`
  and its **used** space (`total - free`) as the numerator. The Docker Compose files mount
  the Postgres data volume read-only at this path, for the API/MCP process and for the
  workers that create runs (cron and polling triggers). If the path is missing or
  unreadable the source resolves nothing - the monitor never judges capacity from a
  filesystem it cannot actually see.
- **`platform`** is the last auto source: it asks the hosting provider's API for the
  capacity of the volume that holds the database, and pairs it with the measured
  database size as the numerator. It exists for deployments where the database volume
  is **not mountable** into the app - on Fly the application and the Postgres machine
  are separate apps, so a `filesystem` probe can never see the volume. It is reported
  as `source: "platform"`, so an operator can always tell which mechanism produced the
  number.

##### The provider/platform probe

The probe is optional and provider-agnostic: it is injected into the DB layer at
startup, so enabling or adding a provider never changes the DB layer and never
weakens the `db → core` import contract. It is only consulted in the `auto` chain
(after `filesystem`) and is reported as `source: "platform"`.

Today one provider is implemented - **Fly** (the Machines API volumes endpoint,
`GET /v1/apps/{app}/volumes`):

- `DB_CAPACITY_PLATFORM_PROVIDER` selects the probe. `auto` (the default) builds it
  when its config is complete and is a no-op otherwise; `fly` is the same, stated
  explicitly; `none` disables it. An unrecognized value disables it (with a warning)
  rather than guessing a provider.
- `DB_CAPACITY_FLY_APP` (required) names the **Fly app whose volume holds the Postgres
  data directory** - not the app serving the UI. `DB_CAPACITY_FLY_VOLUME` is optional;
  leave it empty when that app has a single volume.
- `DB_CAPACITY_FLY_API_TOKEN` (required) is a Fly token with read access to that app's
  volumes.

With the Fly probe configured, a Fly deployment reports `source: "platform"` and a real
`capacity_percent` with **no** `DB_CAPACITY_BYTES`. The capacity is the volume's
**configured size**; the numerator is `pg_database_size`, because the volumes API
reports capacity, not consumption - so WAL, temp files and other databases on the
volume are not counted. It is therefore a late signal (like `env`), while `filesystem`
remains the accurate one wherever the volume *is* mountable.

The probe fails **open**: missing credentials/config, an ambiguous volume selection
(zero or multiple volumes and no selector), an HTTP error or a malformed body all
resolve nothing, so the chain falls through to `none` and the hard-stop stays inert.
It never guesses a volume.

**An auto-detected candidate is rejected when it is physically impossible.** A volume
whose total is *smaller than the database it holds* cannot exist, so the `filesystem`
or `platform` reading is the wrong volume: the monitor discards it and logs a warning.
The `auto` order is `env`, `filesystem`, `platform`; a discarded candidate falls
through to the next one, and if none resolves the monitor reports `source: "none"` and
the hard-stop goes inert. This is an impossibility test, not a margin, so a small-but-valid
volume whose total is genuinely just above the database size still resolves and still
arms the hard-stop. The check is scoped to **auto-detected** sources only - an explicit
`DB_CAPACITY_BYTES` (`env`) is the operator asserting the capacity and is never
second-guessed, so a deliberately-small override still enforces.

#### Failure behavior

Detection failure never **raises** - every failure fails open - but it does not always
leave the monitor inert, because the two failure kinds differ:

- **No source resolved, or the filesystem/platform probe itself fails or is
  unconfigured** - `capacity_percent: null`, `source: "none"`, alert level `ok`,
  hard-stop inert.
- **A `pg_database_size` query failure** - the resolved source still resolves. For `env`
  and `platform` the capacity is known with the numerator unknown, so the status reads
  `source: "env"`/`"platform"` and `capacity_percent: null`, and the hard-stop is inert.
  For `filesystem` the numerator is the mount's own `total - free`, which does not depend
  on the database, so the percent and alert level stay real and the hard-stop **stays
  armed**.

On the default self-hosted Compose deployment `filesystem` is the source that resolves,
so a database blip on a near-full volume does not disarm the gate - new runs can still
be refused. Detection is a safety advisory, and it fails open. The resolved source is
reported by `GET /api/v1/admin/db-capacity` so an operator can see which mechanism is
active (`env`, `filesystem`, `platform`, or `none`).

`DB_CAPACITY_BYTES` is therefore optional everywhere: set it to pin capacity explicitly
(pair it with `DB_CAPACITY_SOURCE=env` to pin it exclusively), or leave it unset and let
detection work.

---

## Authentication & Secrets

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SECRET_KEY` | **Yes** | – | JWT signing key, minimum 32 bytes (256 bits) |
| `FERNET_KEY` | **Yes** | – | Fernet encryption key, minimum 32 bytes (typically 44 for a standard Fernet key) |
| `FERNET_KEY_OLD` | No | – | Previous Fernet key for no-downtime rotation; decrypt falls back to this when `FERNET_KEY` is rotated, including durable runtime-config overrides persisted in `system_config` |
| `FARNA_CONTROL_USERS` | For seeding | – | Comma-separated `email:password` (or `email:$2b$...` bcrypt hash) pairs for the initial user seed. This is the fallback bootstrap for public, automated or TLS-proxied installs; the first human account becomes the organisation admin and the instance system administrator regardless of its email, and later accounts keep the legacy rule (`admin` for the literal `admin` address or the seeder's built-in first-party admin address, otherwise `runner`). |
| `FARNA_CONTROL_FIRST_RUN_SETUP` | No | `false` | Opt-in switch for the browser first-run setup route (`GET /api/v1/setup/status` and `POST /api/v1/setup/admin`), which creates the first administrator at `/setup` while no human account exists. It is an ADDITIONAL AND on top of the route's own gates, never a replacement: the request must arrive from a loopback or RFC1918 private client (a forwarded request is trusted only from the bundled loopback proxy, exactly one hop; a public client, a non-loopback reverse proxy, or a multi-hop forwarded chain answers 403) and must pass the browser-origin/CSRF check. Off by default, so a fresh install bootstraps with `FARNA_CONTROL_USERS` or `farna-control users add <email> --admin`. The bundled native launcher (macOS, Linux and the Windows Beta) sets it to `1` for every single-user native install by writing it into the `config.env` it composes on start (FAR-3080/FAR-3082), never by forcing it into the process environment. That is a default, not a lock: a persisted `config.env` value still wins, and on macOS and Linux an operator's exported `FARNA_CONTROL_FIRST_RUN_SETUP` wins too (the Windows launcher's clean child environment does not forward `FARNA_CONTROL_FIRST_RUN_SETUP`, so set it in `config.env` there). A deployment behind a TLS reverse proxy should use the env seed or CLI instead, since a public/TLS origin is refused. The published Compose release (`deploy/compose/docker-compose.prod.yml`) sets it to `1` as well, while the source-build root `docker-compose.yml` keeps it off (`0`) and seeds `admin:admin`; the Helm chart sets it to `false` and takes the first admin from a Secret (`backend.admin`). |
| `FARNA_CONTROL_ADMIN_PASSWORD` | No | – | Admin password for single-admin alpha auth (at least one of `FARNA_CONTROL_ADMIN_PASSWORD` or `FARNA_CONTROL_USERS` must be set) |
| `FARNA_CONTROL_ADMIN_SECRET` | No | – | **CLI-only**. Shared secret for `farna-control migrate` CLI auth bypass (not part of the Settings class; read directly by the CLI tool). `FARNA_CONTROL_ADMIN_SECRET` is the only spelling read; there is no legacy alias. |
| `FARNA_CONTROL_ADMIN_TOKEN` | No | – | **CLI-only**. Admin JWT for `farna-control migrate` CLI (alternative to env; not part of the Settings class). The `--token` flag takes precedence. |
| `FARNA_CONTROL_SECRETS_BACKEND` | No | `fernet` | Secrets backend: `fernet`, `openbao`, `vault`, or `aws` |
| `GUARDRAIL_DESTROY_PEPPER` | For destroy-mode redaction | `""` | HMAC pepper used by guardrails in `destroy` redaction mode to key replacement tokens. Empty (the default) leaves it unset, and a guardrail that declares a destroy-mode redaction rule then fails closed - the rule is rejected at save time and the block is terminal at the edge. Never logged. Rotating it breaks cross-run linkage of already-destroyed tokens by design. |
| `INVITATION_EXPIRY_HOURS` | No | `72` | How long an in-app invitation token stays consumable |

See [`docs/deployment-security.md`](./deployment-security.md) for key rotation procedures and [`docs/security/secret-management.md`](./security/secret-management.md) for backend-specific configuration.

Declarative `farna-control apply` configs reference these vault entries by key rather
than embedding a value: `credential_ref: <key>` (or `api_key: secretref://<key>`)
is resolved through the `FARNA_CONTROL_SECRETS_BACKEND` above, under the calling
organization's context. A `credential_ref` that names no vault entry fails the
plan; a `secretref://` that cannot be resolved fails the apply (typed 422).
See [`docs/product-map/configure/apply.md`](./product-map/configure/apply.md).

---

## License Key

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_LICENSE_KEY` | No | – | Base64-encoded, Ed25519-signed JSON payload enabling Team-tier features. Verified against the configured trust anchor (`FARNA_CONTROL_LICENSE_PUBLIC_KEY`). Outside debug, configuring a license key while only the built-in development key is available fails startup closed instead of silently running on Community. |
| `FARNA_CONTROL_LICENSE_PUBLIC_KEY` | No | built-in development key | Ed25519 public key (hex, 64 chars) that verifies the license signature – the production trust anchor. The default is the **development** keypair's public half, shipped so local and debug instances can exercise licensing; it is only trusted in debug and cannot verify a Farnalabs-issued production license. Set it to the public key Farnalabs issued with your license. |
| `FARNA_CONTROL_LICENSE_PRIVATE_KEY` | No | – | Ed25519 private key (hex) used to SIGN team license keys issued via the admin license-issue endpoint and Stripe purchase fulfilment. Empty disables issuance (signing fails closed). |

---

## Evidence Signing

Signs the offline-verifiable evidence export: an Ed25519 signature over the
canonical manifest, so a third party holding only the artifact and the
pre-published public key can verify authorship and re-derive the embedded
audit chain without contacting Farna Control. See
[`docs/offline-verifiable-evidence.md`](./offline-verifiable-evidence.md).
Signing is disabled by default and fails closed: an instance that has not
configured a signing key cannot emit signed evidence. A key can be supplied
inline or as a file path; the inline key wins when both are set.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` | One key source | – | PEM-encoded Ed25519 private key that signs the evidence manifest. Set it to enable signing; the matching public key is derived and published automatically via the admin verification-key endpoint. Takes precedence over `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` when both are set. Empty leaves signing disabled unless a key file supplies the key. |
| `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` | One key source | `""` | Path to a PEM-encoded Ed25519 private key file. Used when `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` is unset; the native launcher mints a key on first boot and points this at it, so a default install needs no manual key handling. Only the path is stored, never key material. Empty means no key file is configured. |
| `FARNA_CONTROL_EVIDENCE_EXPORTER_IDENTITY` | No | `""` (falls back to `farna-control` at stamp time) | Human-readable identity stamped into the signed manifest as the exporter. Never a credential. |

---

## Stripe (Purchase Fulfilment)

The `POST /api/v1/webhooks/stripe` webhook verifies the `Stripe-Signature`
header (HMAC-SHA256 over `t=<timestamp>.<body>` with the webhook secret,
±300s replay window), then idempotently generates an Ed25519-signed
team license and emails it, with the public key that verifies it (derived from
the signing key), to the customer on each paid invoice that buys a
term (`invoice.paid`). `checkout.session.completed` is treated as a pure
ack and never fulfils, so a single card-paid purchase (which emits both
events) issues exactly one license.

Which invoices issue a license is decided by the invoice's `billing_reason`:

- `subscription_cycle` (renewal): the key covers exactly the period on the
  invoice's non-proration subscription line and renews automatically. Any
  `starts_at` metadata is ignored. If the invoice carries no single usable line
  period (or one longer than 400 days), the answer is 422
  `renewal_period_unusable` and no key is issued.
- `subscription_update`, `subscription_threshold`,
  `automatic_pending_invoice_item_invoice`, `upcoming`: no key is issued. The
  event is acknowledged and the operator is asked to check it.
- Any other value, or none: a first purchase whose 12-month licence starts at
  the payment instant and expires 12 months later; the email says the licence
  is active now. There is no chosen start at purchase: a `starts_at` value in
  the invoice, subscription or parent metadata is ignored, so it never delays
  the licence and never refuses the paid invoice. The key renews automatically
  if the invoice names a subscription
  (`parent.subscription_details.subscription`, or the top-level `subscription`
  of Stripe API versions before 2025-03-31); otherwise it is marked for manual
  renewal.

The invoice amount does not gate fulfilment: a zero-value first invoice (a
fully discounted subscription, such as a 100% coupon) still mints its 12-month
key. No free trial is offered; every paid invoice that buys a term produces a
licence for the full term.

The webhook answers 2xx for a paid purchase only once the key email has been
accepted by the SMTP server, so keep `SMTP_*` configured. If the key cannot be
generated or sent it answers 503 `licence_not_delivered`; Stripe then
redelivers the event (for up to three days in live mode) and each redelivery
tries again. It answers 503 `fulfilment_in_progress` when an attempt takes
longer than 10 seconds (it keeps running) or another delivery of the same event
is in flight. Delivery is at least once: a process that stops between the SMTP
send and recording it can send the same purchase's email again. Run Redis so
this record survives restarts and is shared between processes. If Redis is
unavailable, the process records the delivery itself and keeps honouring that
record after Redis returns, but other processes and restarts do not see it. An invoice with
no customer email is acknowledged with 200 (a redelivery cannot add one) and
raises an operator alert; that customer must be fulfilled manually.

Fulfilment is separate from operator alerting. Every commercially meaningful
event additionally emails `ALERT_EMAIL_TO`: `invoice.paid` (which reads as a
sale, not an incident), `checkout.session.completed`,
`checkout.session.expired`, `payment_intent.requires_action`,
`payment_intent.payment_failed`, `charge.dispute.created`, `charge.refunded`
and `radar.early_fraud_warning.created`. Alerts reuse the SMTP configuration
below (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
`EMAIL_FROM`, `ALERT_EMAIL_TO`), are deduplicated by Stripe event id, and are
skipped for test-mode events (`livemode: false`) and for any environment the
`ALERT_ENVIRONMENTS` allowlist excludes. An alert delivery failure never
changes the webhook's answer – it is logged with the event id and type. The
`invoice.paid` alert follows the outcome: it reads as a sale only once the
purchase is delivered, while a paid invoice that left no delivered key raises
an `ACTION REQUIRED` alert, sent once per event; if that one cannot be sent it
is logged at error level (`stripe.alert.action_required_not_sent`). Alerts can only fire for events Stripe actually delivers, so the
endpoint's subscription in the Stripe dashboard must cover them; an unknown or
unsubscribed event type is logged and acknowledged without an alert.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `STRIPE_SECRET_KEY` | For Stripe | – | Stripe secret key, used for customer email lookups. When both Stripe keys are empty the webhook is inactive. |
| `STRIPE_WEBHOOK_SECRET` | For Stripe | – | Stripe webhook signing secret (`whsec_...`), used to verify `Stripe-Signature`. When both Stripe keys are empty the webhook is inactive. |

---

## Demo Mode

Optional visitor demo experience (FAR-535): navigating to `/demo` logs the visitor in as a known read-only demo user in a dedicated `Demo` organization with benign sample data. All three variables must be set, otherwise the endpoint answers 404 and nothing is seeded. A browser that already has a working session keeps it when it visits `/demo`. If the stored session no longer works, an expired real session is refreshed where possible, and a new demo session is started only when it cannot be refreshed (always the case for a demo session). A refresh that fails without an answer from the server (network error, rate limit, server error) leaves a real session in place on that visit.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_DEMO_ENABLED` | Yes (for demo) | `false` | Kill switch. Truthy (`true`/`1`) activates the `POST /api/v1/auth/demo` endpoint and the demo seed. |
| `FARNA_CONTROL_DEMO_USER` | Yes (for demo) | – | Email of the demo user account (created/updated idempotently at boot). |
| `FARNA_CONTROL_DEMO_PASSWORD` | Yes (for demo) | – | Password of the demo user. The seed re-stamps the stored hash to match on every boot, so rotating the secret takes effect on restart. |
| `FARNA_CONTROL_DEMO_TOKEN_MINUTES` | No | `120` | Demo access-token TTL in minutes. The demo session carries no refresh token and dies with this token. |

Point `FARNA_CONTROL_DEMO_USER` at a **dedicated** account: if it names an existing account, boot re-stamps that account's password to the demo password. Regardless, the demo endpoint only ever mints a session scoped to the `demo` organization with the `viewer` role; an authenticating account without a viewer membership in the demo org (e.g. a privileged account) answers the same 404 as the kill switch.

The demo user gets a `viewer`-role membership (read-only; `is_system_admin` is forced off) and the seed is idempotent: it creates the `demo` organization, the user, and benign sample data at boot, or immediately via `python -m farna.db.seed_demo`: five schemas, six agents, four pipelines with editor-valid graphs (UUID node ids, first-class edges), including the Demo Governance Pipeline (Implement → PR risk level → Human review when risk > 0.50 → Open PR, with a conditional edge straight to Open PR when risk ≤ 0.50); twenty synthetic runs carrying per-node execution traces and costs, three triggers (including "Ticket ready" on the governance pipeline), a published default System Map ("Demo Delivery System") with pipeline-backed nodes, intake and improvement loops, and other benign sample data. Lifecycle Maps are internal-only and withdrawn from Alpha; they are not ordinary demo data and are not part of the public demo seed. Every boot converges existing demo rows to the current seed, so an upgrade repairs demo data seeded by an older release. Rate limiting: 10 requests/hour per IP on the demo endpoint.

---

## SSO / SAML 2.0

Team-tier feature (requires valid `FARNA_CONTROL_LICENSE_KEY`). Configurable via env vars or the admin SSO providers UI.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_OIDC_PROVIDERS` | No | `[]` | JSON array of `{provider_id, client_id, client_secret, discovery_url}` objects. **Deprecated**; use the admin SSO providers UI. |
| `FARNA_CONTROL_SAML_ENABLED` | No | `false` | Enable SAML 2.0 authentication |
| `FARNA_CONTROL_SAML_IDP_METADATA_URL` | No | – | SAML IdP metadata URL |
| `FARNA_CONTROL_SAML_IDP_METADATA_XML` | No | – | SAML IdP metadata XML (alternative to URL) |
| `FARNA_CONTROL_SAML_ENTITY_ID` | No | `farna-control` | SAML SP entity ID |
| `FARNA_CONTROL_SAML_SP_PRIVATE_KEY` | No | – | SAML SP private key |
| `FARNA_CONTROL_SAML_SP_X509_CERT` | No | – | SAML SP X.509 certificate |
| `FARNA_CONTROL_SSO_DEFAULT_ROLE` | No | `runner` | Default org role assigned on JIT provisioning |

---

## Server & Networking

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_PUBLIC_URL` | For SSO | `http://localhost:8000` | Public-facing URL for OAuth redirects, webhook callbacks, email links |
| `FARNA_CONTROL_EGRESS_BROKER_URL` | No | `""` (falls back to `FARNA_CONTROL_PUBLIC_URL`) | Provider-agnostic base URL for the control-plane egress broker proxy that sandbox model calls route through. Set it when workspaces cannot reach the public URL (for example a remote sandbox or an in-cluster Kubernetes service URL). For local Docker workspaces a loopback fallback is rewritten to `http://host.docker.internal:<port>` and unmediated broker-enabled workspace containers receive the `host.docker.internal:host-gateway` host mapping, which requires Docker 20.10 or later. A mediated job reaches the broker through the egress mediator instead and does not receive the host gateway mapping. The mediator resolves its broker-origin exemption from this explicit value, then `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER`, then `FARNA_CONTROL_PUBLIC_URL` (with a Docker loopback URL rewritten to `host.docker.internal:<port>`); it must be able to reach that job-facing origin. The broker origin must be plain HTTP: only `POST` requests under `/api/v1/egress/broker/<run_id>/proxy/` and the pinned `GET /api/v1/agent-versions/<uuid>/bundle` fetch are exempt, and `CONNECT` to the broker origin is refused. |
| `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER` | No | `""` (falls back to `FARNA_CONTROL_EGRESS_BROKER_URL`, then `FARNA_CONTROL_PUBLIC_URL`) | Docker-provider-only broker origin, used ahead of the global URL for `runner_docker`/Docker jobs so compose-internal names such as `http://backend:8000` or `http://farna-control:80` do not leak into E2B or Kubernetes sandboxes. The compose overlays set this on the app and workers and set the global value only on the mediator. |
| `FARNA_CONTROL_EGRESS_MEDIATION` | No | `required` | Whether broker-enabled Docker jobs must go through the egress mediator. `required` (default) attaches jobs only to the internal mediated network and fails closed with `egress.mediator_unavailable` when the mediator is absent or unhealthy. `unmediated` is the explicit opt-out that keeps the previous unmediated Docker route; a `selected` allowlist is still refused without mediation. Any other value fails closed with `egress.mediation_misconfigured`. A native launcher starts the host-side mediator automatically when the internal network's bridge gateway is bindable on the host; Docker Desktop and remote engines report a VM-side gateway, so the launcher refuses and `farna-control doctor` fails until the mediator runs on the engine. Compose starts it as the `egress-mediator` service. Docker's embedded DNS can still forward lookups from the internal bridge to the host resolver; treat DNS as an unmediated channel and block it at the firewall if required. |
| `FARNA_CONTROL_EGRESS_BROKER_CONNECT_HOST` | No | unset | Optional host override the mediator uses when connecting to the broker origin (the native launcher sets `127.0.0.1` so the mediator reaches the host API on loopback). Leave unset in compose, where the broker service name resolves normally. |
| `FARNA_CONTROL_EGRESS_MEDIATED_NETWORK` | No | `farna-runner-mediated` | Name of the deployment-owned internal Docker network for mediated jobs. It is validated with the workspace-network rules; an invalid value fails closed with `egress.mediation_misconfigured`. |
| `FARNA_CONTROL_EGRESS_MEDIATOR_URL` | No | `http://egress-mediator:3128` | Base URL (must be `http://host:port`) the job receives as `HTTP_PROXY`/`HTTPS_PROXY` for mediated egress and the host probes for mediator health. |
| `FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL` | No | unset (falls back to `FARNA_CONTROL_EGRESS_MEDIATOR_URL`) | Optional host-side base URL probed at `/health` before a mediated container is created and before an egress token is minted. Set it when the job-side mediator URL is not reachable from the control plane. |
| `FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST` | No | `0.0.0.0` | Listen address used by the egress mediator process (`python -m farna.core.egress_mediator`). The process listens on port `3128`. The compose runner overlays run this process on the app release image for a single-host stack; a remote Docker engine needs a mediator and internal network on that engine (see `docs/operations/bundled-runner-rented-compute.md`). |
| `FARNA_CONTROL_FRONTEND_URL` | No | `""` | Browser-facing SPA base URL for SSO post-login redirects and MCP OAuth authorize links. Set only for a split-origin deployment (SPA and API on different origins); empty falls back to `FARNA_CONTROL_PUBLIC_URL`, then `http://localhost:5173`. CORS origins are not used for post-login routing. |
| `FARNA_CONTROL_LAN_ORIGINS` | No | `""` | Comma-separated LAN hostnames added to the loopback Host/Origin allowlist. Only consulted when the API serves the SPA itself (`FARNA_CONTROL_SERVE_SPA=1`, the native single-port path): a Host or Origin outside loopback plus this list is rejected with 403. An empty value keeps the allowlist loopback-only. Docker and Fly deployments are unaffected because nginx terminates the public Host there. These are the only spellings read; there is no legacy alias. |
| `CORS_ORIGINS` | No | `http://localhost:5173` | Comma-separated allowed CORS origins |
| `CORS_MAX_AGE` | No | `600` | Preflight cache max-age in seconds |
| `FARNA_CONTROL_LOG_LEVEL` | No | `INFO` | Logging level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `FARNA_CONTROL_WS_TOKEN_TTL_SECONDS` | No | `60` | WebSocket auth token TTL in seconds |
| `FARNA_CONTROL_ACCESS_TOKEN_MINUTES` | No | `15` | Access token TTL in minutes (min 5, max 1440) |
| `FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS` | No | `24` | Refresh-token lifetime in hours (min 1, max 168). The refresh token slides on every rotation, so this is the idle-logout window: an abandoned session cannot refresh after it lapses. |
| `REFRESH_REUSE_GRACE_SECONDS` | No | `30` | Refresh-token reuse grace window in seconds (min 0, max 120). A refresh presented with a stale family sequence within this window after the most recent rotation is treated as a benign retry/replay rather than a theft signal, so the token family is not blacklisted. `0` disables the grace: any reuse blacklists the family immediately. |
| `DEBUG` | No | `false` | Enable debug mode (test/staging environments) |
| `FARNA_CONTROL_DEV_MODE` | No | `false` | Enable preview / in-development features |

---

## Redis & Task Queue

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `REDIS_URL` | No | `redis://localhost:6379/0` | `redis://host:port/db` for the SAQ broker and rate limiting |
| `REDIS_MAXMEMORY` | No | `256mb` | Compose only: the `maxmemory` bound passed to the bundled `redis` service in `docker-compose.yml`, `docker-compose.local.yml` and `deploy/compose/docker-compose.prod.yml`. Raise it (e.g. `1gb`) for a larger queue budget. Ignored when `REDIS_URL` points at an external/managed Redis; bound that instance yourself. |

Redis is **required** for production: the SAQ workers (runs + system) provide
run dispatch, cron firing, and the scheduler. Without Redis there is no
executor – only in-memory rate limiting and an in-memory event broker.

**The queue store is bounded on both sides.**

*Deployment side.* The shipped Compose runs Redis with
`--maxmemory ${REDIS_MAXMEMORY:-256mb} --maxmemory-policy volatile-lru`.
The Helm chart's embedded Redis (`redis.embedded=true`) passes the same pair
(`--maxmemory 256mb --maxmemory-policy volatile-lru`).
Previously it set no bound at all, so Redis ran `noeviction`: under a worker
wedge (nothing defers, every accepted trigger fire is enqueued) the queue grew
until every enqueue write failed with `OOM command not allowed`, leaving runs
`enqueue_failed`. The bound protects the host; a queued run job carries a TTL,
so it is shed and re-dispatched rather than growing without limit.
`volatile-lru` is deliberate: it evicts **only keys
carrying a TTL**. In the SAQ key space that is the job hashes: queued ones are
TTL'd by the dispatcher (below), completed ones by SAQ, while the queue's
structural keys (`queued` / `active` lists, `incomplete` zset) are persistent
and are never evicted. Do not switch to an `allkeys-*` policy: losing a
structural key drops queued work with no job hash for `dispatcher_reconcile` to
detect and repair.

*Code side.* `core.dispatch` applies a 3600s TTL (`SAQ_QUEUED_JOB_TTL`) to a
still-`queued` job hash **only where a lost hash is recoverable**, because a TTL on a
job nothing re-creates would silently drop work. The TTL is applied only while
the stored job status is `queued` (atomic, status-gated); the worker's dequeue
transition to `active` clears it, so an in-flight job is never expired. The
paths and their repair guarantee:

| Enqueue path | Queued TTL | What happens if the hash is shed |
|---|---|---|
| Run dispatch (`dispatch._enqueue_saq`) | yes | `dispatcher_reconcile` sees `q.job()` absent on its `pending` + `dispatcher='saq'` leg and re-enqueues the run after `SAQ_REENQUEUE_WINDOW` (600s default). |
| Cron fire and cron catch-up fire jobs (`cron_helpers._enqueue_fire_job_async`) | yes, **only** for a cadence in `37.5 min ≤ cadence ≤ 46.75 h` | The catch-up marker lives for `_CATCHUP_MARKER_TTL = SAQ_QUEUED_JOB_TTL + FIRE_JOB_TIMEOUT × (FIRE_JOB_RETRIES + 1)`. With the current defaults that is `3600 + 300 × (2 + 1) = 4500s` (75 minutes): the marker outlives the maximum queued-job lifetime plus the full fire-job retry window. This means the marker cannot expire while a queued fire can still start, so `_fire_missed_cron_epochs` does not re-fire that epoch and create a duplicate. It re-fires the consumed epoch only after the marker expires and while the catch-up window is still open. The derived repairable cadence interval is `max(_CATCHUP_MARKER_TTL, SAQ_QUEUED_JOB_TTL) // 2 ≤ cadence ≤ CATCHUP_BOUND_SECONDS − max(_CATCHUP_MARKER_TTL, SAQ_QUEUED_JOB_TTL)`, currently `2250s` (37.5 minutes) through `168300s` (46.75 hours). Below the lower threshold or above the upper bound, the hash stays unbounded while queued because catch-up could not repair it before the marker or 48-hour window expired. A trigger that has **never** fired is the remaining exception: the scan measures staleness from `last_fired_at`, which is NULL, so a shed first-fire hash is not re-fired and the trigger resumes at its next cadence. |
| Polling and ongoing fire jobs, and their `suite_run` variants | yes | Continuous scans: the next interval enqueues an equivalent job, so a shed hash delays one scan rather than losing a slot. |
| Scheduled-report fires (`fire_report_trigger`) | **no** | `next_send_at` is advanced *before* the enqueue and there is no rollback and no missed-report scan, so a TTL here would silently drop the report slot. The hash stays unbounded while queued; the deployment `maxmemory` bound and the capacity alert below are the backstop. |
| Suite-run execution jobs (`_enqueue_suite_run_execution`) | **no** | Nothing reconciles a stranded `pending` `SuiteRun`, so an expired hash would strand the run forever. The hash stays unbounded while queued; the `maxmemory` bound and the capacity alert are the backstop. |

So for run dispatch the guarantee is: a queued run job whose hash is evicted or
expired is not lost; `dispatcher_reconcile` re-enqueues it. For a polling or
ongoing fire it is the next scan interval, and for a cron fire inside the
`37.5 min .. 46.75 h` cadence range it is the catch-up scan. The un-TTL'd paths
remain bounded once SAQ finishes them (SAQ's finish-origin `ttl`), and are
protected while queued by the deployment bound rather than by silent expiry.

**The bound is alerted, not silent.** The capacity alert sweep
(`core/capacity_alerts.py`, wired into `dispatcher_reconcile`) reads `INFO
memory` once per tick. When a bounded Redis is at or above 85% of its
`maxmemory` and the org has pending work, it raises the admin-scoped
`capacity_redis_pressure` in-app notification (with the used/limit figures and
the configured policy), and `capacity_recovered` when it drops back. If the
`INFO` read fails, an open alert is left open (unknown is not clear).

---

## SAQ (task queue / workers)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SAQ_RUNS_QUEUE` | No | `runs` | Runs-queue name (`staging-runs` on staging for isolation) |
| `SAQ_HARD_GATE` | No | `true` | Healthz/ready 503-gates when the DEPLOYMENT has no live SAQ worker on the runs queue (confirmed-empty after the boot/probe grace; deployment-scoped after FAR-1158/ADR 043: not "this machine"). An unreadable store is undeterminable: `degraded` and never advancing the confirmed-empty counter, escalating to `unavailable` only once the store outage has been sustained for 300s (FAR-3491); an empty reading inside the 240s Redis store-restart grace is `degraded` rather than confirmed-empty. The system queue and the `fire_due_triggers` system-cron heartbeat are degraded-advisory and never 503 (FAR-3507). Set `false` to relax the confirmed-empty gate to alert-only: the condition is logged and alerted but never 503s readiness. The cutover deploy-hold was retired 2026-08-05 – this readiness gate is the only gate left |
| `SAQ_AUTH_PASSWORD` | Yes (system worker) | – | Fail-closed web UI auth password; refuse to boot without it |
| `SAQ_AUTH_USERNAME` | Yes (system worker) | – | Fail-closed web UI auth user; maps to the `AUTH_USER` env SAQ's web reads |
| `SAQ_RUN_RETRIES` | No | `5` | SAQ retries per run job – `N` is N total attempts (N-1 retries) |
| `SAQ_RETRY_DELAY` | No | `60` | Fixed retry delay in seconds (`retry_backoff=False`) |
| `SAQ_RUN_TIMEOUT` | No | `7200` | Per-run execution ceiling; the job must reach a terminal state within this budget (seconds) |
| `SAQ_ZERO_PROGRESS_MAX_AGE_MINUTES` | No | unset (derived: `max(SAQ_RUN_TIMEOUT // 60, 120) + 15`, i.e. 135 at the shipped 7200s) | Age bound (minutes) past `runs.started_at` at which a `dispatcher='saq'` run with ZERO node progress is terminalized `executor_stalled` - shared by `dispatcher_reconcile`'s age-bound nodeless router / mid-graph gate and the independent `stale_run_recovery` zero-progress branch (FAR-1715). Unset keeps the historical derivation (default behavior unchanged). An explicit pin is validated at Settings load against the worst-case legitimate window of every consumer (the `SAQ_SETUP_GRACE_SECONDS` + max-node-timeout pre-node window, and the mid-graph gate's max-legitimate-run-duration floor) and is refused at load if too low |
| `SAQ_RUN_CLAIM_CAP` | No | `20` | Per-claim cap on SAQ claim attempts for `dispatcher='saq'` runs |
| `SAQ_SETUP_GRACE_SECONDS` | No | `600` | Zombie-run protection: a run must dispatch at least one node within this window or the watchdog fails it |
| `NODELESS_IN_FLIGHT_FLOOR_SECONDS` | No | unset (derived: `SAQ_SETUP_GRACE_SECONDS + 3300`, i.e. 3900s at the shipped defaults) | How long a LIVE `sandbox_dispatch_state` marker shields a run from the nodeless backstop, measured from the per-attempt anchor `max(runs.started_at, runs.dispatched_at)`. Unset keeps the derivation, so raising `SAQ_SETUP_GRACE_SECONDS` widens the floor with it. An explicit value (min 60) must still cover grace + the max node timeout or Settings refuses to load - a shorter floor would let the backstop claim a live attempt |
| `NODE_STARTED_STALE_SECONDS` | No | `7200` | Marker-age bound for reclaiming a node-STARTED (`dispatch_phase='first_node_dispatched'`) `running` run: once its dispatch marker is older than this AND its `heartbeat_at` has gone stale, the run is terminalized `failed` / `worker_lost` and never re-dispatched, freeing the leaked runner slot. Both conditions are required, so a live long-running node is never reclaimed. Min 1, max 604800, and a pin below `SAQ_SETUP_GRACE_SECONDS` + 3300 is refused at load because it would kill a live node mid-execution |
| `SAQ_CLAIMED_NODELESS_MINUTES` | No | `35` | Secondary zombie net: a run still `running` with a fresh heartbeat but zero checkpoints after this many minutes is failed. Reduced from `45` by FAR-199 (bounds wedged-fleet accumulation). This value is the **floor** only: each pipeline's effective window is derived from its longest node `timeout_seconds` as `ceil(max_node_timeout / 60) + 5` minutes, clamped to `[SAQ_CLAIMED_NODELESS_MINUTES, 1440]` (FAR-1740), so a pipeline whose max node timeout is 3300s gets a 60-minute window and a slow-but-healthy first node is never false-failed |
| `SAQ_NODELESS_EARLY_DETECT_MINUTES` | No | `15` | Early re-dispatch window (minutes) for a claimed-but-nodeless run whose heartbeat is still fresh: catches a wedged executor before the full nodeless window elapses (min 5, max 120). Effective only when it is **below** the effective nodeless window (see `SAQ_CLAIMED_NODELESS_MINUTES`); at or above that value the early-detect branch is disabled with a load-time warning and the run waits the full window. FAR-1740: the branch is also disabled for any pipeline whose derived window was widened above the `SAQ_CLAIMED_NODELESS_MINUTES` floor, since a node may still be legitimately running inside the early window. Zero nodes have executed, so nothing double-executes |
| `SAQ_JOB_HEARTBEAT` | No | `300` | SAQ job heartbeat knob (per-job `heartbeat`) |
| `SAQ_REENQUEUE_WINDOW` | No | `600` | Re-enqueue staleness window for `dispatcher_reconcile` |
| `SAQ_NEVER_DISPATCHED_WINDOW` | No | `300` | Legacy never-dispatched sweep window (non-SAQ rows only) |
| `SAQ_WORKER_LOST_WINDOW` | No | `600` | Legacy worker-lost sweep window (non-SAQ rows only) |
| `SAQ_WORKER_DB_POOL_SIZE` | No | `65` in Settings; `20` in the shipped native launcher (every SAQ worker) and Compose files (every SAQ worker) | SAQ worker Postgres pool size (per worker). The effective pool is floored at `SAQ_WORKER_CONCURRENCY * 3 + 5` (max() in `saq_worker._effective_db_pool_size`; each concurrent run draws multiple DB connections, +5 reserve for the watchdog terminalize writes and shared system-cron connections). Settings defaults to 65 (sized for Fly's 300-connection Postgres); the native launcher defaults EVERY native SAQ worker (the two runs workers plus the `saq-system` worker) to 20, and the root, local, prod and coexistence Compose files set every SAQ worker to 20 (the concurrency-5 floor). Both the native and the Compose/all-in-one stacks therefore give two runs workers + one system worker (3 × 20 = 60) plus the API's 30-connection pool ceiling (20 + 10 overflow) = 90 <= the bundled Postgres `max_connections=100`, leaving headroom for the system cron engine pool (30-connection ceiling, ~1 real connection). An operator value in `config.env` (native) or the environment overrides the native default. Operators on a small Postgres tier may lower it further; raise only with a matching `max_connections` override. |
| `SAQ_RUNS_WORKER_COUNT` | No | `2` | Number of SAQ `runs` worker processes the native launcher starts (range 1-4; each child gets `SAQ_RUNS_WORKER_INDEX` 0..count-1). Root and local Compose read the same variable for the `saq-runner` replica count (`deploy.replicas: ${SAQ_RUNS_WORKER_COUNT:-2}`) and pass it to the worker; the all-in-one image's supervisord sets `SAQ_RUNS_WORKER_COUNT="2"` per `saq-runs`/`saq-runs-2` program. Not read by the Helm chart (`saqRunner.replicaCount` is the explicit Helm knob and defaults to 1; the Helm runner-replica harness `scripts/helm-runner-replicas-test.sh` exercises two runner pods in kind behind one filtered Docker socket proxy or a TLS-only remote Docker engine, and its `--mode distinct-engines` exercises two releases sharing Postgres/Redis/the runs queue/machine id on two distinct kind nodes — deferred topology design evidence (PKG-10), not a Beta or v1 supported topology; its `--mode separate-hosts` harness and unit tests exist for two explicit Linux SSH hosts at the same clean checkout revision and tree but have not been run live because no second independent Docker host is available, and distinct engines inside one release remain unsupported) or Fly (one machine). Raising it to 4 requires higher Postgres `max_connections` / pool sizing. |
| `SAQ_RUNS_WORKER_INDEX` | No | `0` | Per-worker index (0-based) the native launcher sets on each `runs` worker child and the all-in-one supervisord sets on `saq-runs` (0) and `saq-runs-2` (1). Together with `SAQ_RUNS_WORKER_COUNT` it splits the deployment-wide `FARNA_CONTROL_MAX_LOCAL_CONCURRENCY` total across runs workers instead of multiplying it. Not an operator setting. |
| `DB_POOL_RECYCLE_SECONDS` | No | `1500` | Recycle age (seconds) for pooled connections on the app's long-lived Postgres engines (the shared engine plus the system-role, reports, SAQ-hook and break-glass engines). MUST stay strictly below the HAProxy session window in front of Postgres (`timeout client/server 30m` = 1800 s in Fly's `/fly/haproxy.cfg`) - the field rejects values ≥ 1800 at load (fail-fast), so a pooled connection is always recycled by SQLAlchemy before the proxy can silently close it (FAR-1524; `pool_pre_ping` remains on as the checkout-time safety net). The 60 s floor exists because recycling more often than that buys nothing - connections already recirculate constantly under normal load - while adding needless reconnect churn; below ~60 s the churn cost dominates any benefit. |
| `SAQ_REDIS_POOL_SIZE` | No | `20` | SAQ Redis client pool size (Upstash connection budget). The effective pool is floored at `SAQ_WORKER_CONCURRENCY + 5` (max() in `saq_worker._effective_redis_pool_size`; blocking dequeue holds one connection per concurrent slot, +5 reserve for upkeep ops). Prod pins `50` in `fly.toml`; staging pins `10` in `deploy/fly/fly.staging.toml` (2026-09 Redis-usage audit right-size). Operators on a small Redis tier may lower it further. |
| `SAQ_WORKER_CONCURRENCY` | No | `5` | SAQ worker job concurrency, decoupled from Redis pool size. Design target 20/worker x up to 5 machines = up to 100 concurrent runs – verified-safe against the prod Postgres 300-connection cap (SAQ is asyncio single-engine, so concurrency does not multiply the DB pool). Prod pins `20` in `fly.toml` (ADR 017 design target); staging pins `2` in `deploy/fly/fly.staging.toml` (2026-09 Redis-usage audit right-size). |
| `RUN_CLAIM_STALE_SECONDS` | No | `450` | Staleness gate for re-claiming a SAQ run whose heartbeat is stale |
| `RUN_HEARTBEAT_SECONDS` | No | `30` | DB heartbeat cadence (keep below the 300s SAQ sweep threshold) |
| `SAQ_TEST_PAUSE` | TEST-ONLY | `false` | Test-only pause flag; refused outside test/staging (`DEBUG=true`) |
| `SAQ_NODE_DEFAULT_TIMEOUT_SECONDS` | No | `1200` | Default node execution timeout when graph node has no explicit timeout |
| `SAQ_NODELESS_REDISPATCH_BUDGET` | No | `4` | Max re-dispatch cycles for claimed-but-nodeless SAQ zombies (raised 2 → 4 by FAR-812 so a zero-node run survives a transient dispatch wobble) |
| `SAQ_CAPACITY_RETRY_BUDGET` | No | `3` | **Retired no-op (FAR-1883).** Controls nothing: the instance-wide `capacity_timeout` TTL it governed was removed (capacity-queued runs wait indefinitely unless a pipeline sets `queue_timeout_seconds`). Retained only so an existing deployment's env value is accepted; local overrides have no effect |
| `HITL_REVIEW_CANCEL_GRACE_SECONDS` | No | `3600` | Instance layer of the three-level HITL review window (per-pipeline override > org default > instance default, FAR-1257): seconds after an open HITL gate expires unanswered before the gate is auto-cancelled, `cancelled` / `hitl_review_expired`, releasing the org concurrency slot (min 60, max 604800). The effective window is resolved once at gate fire time (pipeline override > org default > `HITL_CLAIM_TTL_SECONDS` (900) + this value, clamped to 60..604800) and stamped as the absolute `hitl_claims.terminalize_at`: org default via `GET/PUT /api/v1/admin/org/hitl-review-window` on `/admin/org` (reachable on every plan tier, FAR-1269), per-pipeline override in the pipeline editor. Stamped rows ignore this knob (the stamp is the deadline); it applies verbatim only to legacy unstamped rows. The deprecated name `HITL_GATE_CANCEL_GRACE_SECONDS` is still read when the new name is unset, with a rename warning logged at boot |
| `SLOT_RECONCILE_STALE_SECONDS` | No | `1800` | Stale heartbeat window for slot reconciliation sweep (force-releases leaked slots) |
| `HEARTBEAT_STALE_RETRY_BUDGET` | No | `3` | Heartbeat-stale auto-retry budget for the slot-reconcile sweep: a `running` run swept as heartbeat-stale is reset to `pending` for re-dispatch while its `claim_count` is ≤ this budget; only a claim beyond it terminal-fails (raised 1 → 3 by FAR-812 to absorb a transient dispatch wobble in a zero-node run) |
| `TRIGGER_BACKPRESSURE_MAX_AGE_SECONDS` | No | `3600` | Max age (seconds) for pending runs before trigger backpressure kicks in |
| `DISPATCHER_RECONCILE_BUDGET_SECONDS` | No | `95` | Per-tick time budget (seconds) for the dispatcher reconcile loop (min 10, max 119) |
| `DISPATCHER_RECONCILE_ORG_BUDGET_SECONDS` | No | `30` | Per-organization time bound (seconds) inside the dispatcher reconcile loop (min 1, max 119): each org's reconcile pass is bounded by this many seconds, clamped to the tick's remaining budget minus a 15s tail reserve for facts/sweeps. There are two distinct expiry paths. **Row-loop deferral** (FAR-1643, the expected path): once less than an adaptive margin - `min(5s, max(0.25s, slice/2))`, so a 1s slice still leaves room for a row - remains, the per-row loop stops STARTING rows, counts the unstarted rows in the distinct `row_loop_time_deferred` tick counter, and returns normally; the rows and terminalizers already repaired COMMIT, the remainder drains on the next 60s tick, and the tick stays `ok`. **Hard backstop**: the caller's `asyncio.timeout` still fires when a SINGLE row overruns the slice on its own - the org's transaction rolls back, a truthful `status='timeout'` / `org_timeouts` marker names the org, and the tick continues with the remaining orgs |
| `DISPATCHER_RECONCILE_TERMINALIZE_MAX_PER_TICK` | No | `25` | Per-tick row cap on the dispatcher reconcile terminalizer SQL (min 1, max 1000) |
| `DISPATCHER_RECONCILE_FACTS_MAX_PER_TICK` | No | `25` | Per-tick row cap on the dispatcher reconcile daily-facts compensator SQL (min 1, max 1000) |
| `DISPATCHER_RECONCILE_MAX_ROWS_PER_TICK` | No | `500` | Cross-org row budget per reconcile tick (min 50, max 10000): the TOTAL rows processed across all orgs (terminalizers + the reconcile scan) so one tick always finishes inside `DISPATCHER_RECONCILE_BUDGET_SECONDS`; overflow drains on subsequent ticks |
| `DISPATCHER_RECONCILE_NODE_OUTPUT_PROGRESS_SECONDS` | No | `900` | Recency window (min 60, max 86400) in which a `run_node_outputs` write counts as live progress for the mid-graph age gate (FAR-2122): a node output inside this window is durable evidence the executor is still advancing, so the age gate does not stamp the run `no_progress`. Bound as a parameter into the age-gate SQL, not a literal, and threaded through the reconcile tuning |
| `HITL_PARK_GRACE_SECONDS` | No | `86400` | Park-on-expiry grace (min 60, max 604800): seconds after the HITL review deadline before the run moves `awaiting_human` → `hitl_parked` (non-terminal, releases pipeline capacity; the gate stays open and claimable, park is not decide). Since FAR-1257 the park sweep anchors on the review deadline (`hitl_claims.terminalize_at`) plus one full park-grace window, floored at a 300s margin, so the terminalizing (cancel) sweep always acts first; legacy unstamped rows keep the `expires_at + grace` arithmetic |

`SAQ_HARD_GATE` replaces the removed `SAQ_ENABLED` flag: post-cutover SAQ is the
only dispatch path, so the readiness gate is always active. The deploy-time
`SAQ_HOLD` gate (deploy.yml `hold-check` job) was retired 2026-08-05 – no
deploy hold remains; `SAQ_HARD_GATE` is the only gate.

---

## Runner Capacity Gate

Controls runner-slot reservation for sandbox-agent dispatches (FAR-594 D8).

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `RUNNER_CAPACITY_GATE_ENABLED` | No | `false` | Enable the runner capacity gate. When ON, sandbox-agent dispatches reserve a runner slot through an atomic transaction. Tier-scoped default: when the org key is absent, the Docker-tier default gates host-resource dispatches (Docker+Local+Kubernetes) only (E2B carries its own platform-side quota). When OFF (the default), an explicit `sandbox_concurrency_limit` still enforces on every tier and an absent key means NO gate (see the `sandbox_concurrency_limit` row below). |
| `RUNNER_CAPACITY_LOCK_TIMEOUT_MS` | No | `2000` | Lock timeout in milliseconds for the runner capacity gate transaction. SQLSTATE 55P03 degrades to a retryable capacity denial. Min 100, max 30000. |
| `RUNNER_MARKER_STALE_SECONDS` | No | `90000` | Stale threshold for runner dispatch markers (marker `written_at`, legacy tier-less fall back to `runs.updated_at`). Markers older than this are cleared by the reconciliation sweep. Min 3600, max 604800. |
| `RUNNER_MARKER_SWEEP_LOCK_TIMEOUT_SECONDS` | No | `5` | Lock timeout in seconds for the runner marker sweep transaction. Min 1, max 30. |
| `RUNNER_RECONCILER_DESTROY_ENABLED` | No | `false` | Enable the runner workspace orphan reconciler destroy path. When OFF (default), the reconciler runs in log-only soak mode and does not destroy orphaned workspace containers. The Helm runner-replica rehearsal enables it in test values and observes the deployed `saq-system` reconciler destroying a shared-machine-id orphan while a foreign-machine-id container survives. |
| `FARNA_CONTROL_RUNNER_MACHINE_ID` | No | `""` | Deployment-identity label for the runner workspace reconciler. When empty, falls back to the machine hostname. Used to scope container orphan sweeps to a single deployment. On Helm with more than one `saq-runner` replica and a Docker engine, set the same value on the `backend`, `saqRunner` and `saqSystem` env maps so the orphan sweep sees workspaces created by every pod. |

**Observed runner concurrency on a native Linux install (FAR-3494).** The native
launcher starts TWO `saq-runs` workers by default (`SAQ_RUNS_WORKER_COUNT`
unset, Settings default 2; child names `saq-runs` and `saq-runs-2`). The
deployment-wide local-agent concurrency total
(`FARNA_CONTROL_MAX_LOCAL_CONCURRENCY`, default 2) is split across them by
`effective_local_concurrency`: with count 2 and total 2 each worker's effective
limit is 1, so the host total is 2 (the sum across the workers), not one
process-wide semaphore of 2. The test asserts the topology and the split from
runtime product evidence: `farna-control status --json` reports both runs
workers alive with distinct pids; each worker's `/proc/<pid>/environ` carries
`SAQ_RUNS_WORKER_COUNT=2`, its own `SAQ_RUNS_WORKER_INDEX` (0/1) and no
`FARNA_CONTROL_MAX_LOCAL_CONCURRENCY` override; and the shipped split resolves
to an effective per-worker limit of 1 for each, host total 2. The matrix pins
`SAQ_WORKER_CONCURRENCY=3` (an operator setting; default 5) so the two workers
offer 6 SAQ job slots: all five runs in the cap-absent scenario are claimed at
once (live markers reach 5), while no single worker can hold more than 3, so by
pigeonhole BOTH workers provably take work and the two per-worker semaphores of
1 give a deterministic host execution peak of 2. The proof separates
deterministic assertions (from the product's own database/engine records) from
sampled observations:

- **Org cap 2, two local MXC profiles, four `sandbox_agent` nodes:** the runs are
  triggered in two stages so the cap binds deterministically. An admission batch
  of exactly `cap` (2) runs is triggered concurrently first - it cannot all-park,
  because each claim-time admission snapshot excludes its own row and can count
  at most `cap - 1` other claimed runs, which is below the cap. The test waits
  until the admission batch's live dispatch markers are read from the database
  holding the cap (a sustained state for the node's hold window), then triggers
  the remaining runs while the cap is held and waits each into its parked state.
  - *Sampled maxima (0.2s DB poll, 0.2s `/proc` poll):* the live dispatch-marker
    population reached 2 and was never sampled above 2; at most 2 real bundled
    MXC executor processes (`<install_root>/mxc/lxc-exec`) were observed
    overlapping, and no single worker parent pid ever overlapped more than its
    effective per-worker limit of 1. These are samples, not a zero-tolerance
    claim. Both admission runs may land on the same worker (whose per-worker
    semaphore of 1 then serialises them), so this scenario asserts the org-cap
    UPPER bound only; the exact host total of 2 is proved by the cap-absent
    scenario below, where both workers are forced to hold work.
  - *Read from product records (deterministic):* the overflow runs were waited
    into `runs.status='pending'` with `runs.error_code='org_capacity_limited'`
    (the claim-time admission demotion). That state persists for the re-dispatch
    TTL (the hard-coded 300s `SAQ_RUN_TTL` in `dispatch.py`), so the wait reads a sustained record, not a timed
    sample. After completion, every parked run had `claim_count >= 2` and the
    admission batch had `claim_count == 1`, so the parked set is exactly the
    re-claimed set; every run recorded exactly one execution-attempt row (the
    completed one), so a denied claim opened no execution attempt (no run
    started while the cap was full); all four runs completed, each executed once
    in its own workspace, both profiles were used, and no dispatch marker
    survived the terminal transition.
  - *Marker sweep:* a deliberately-seeded stale terminal dispatch marker was
    cleared within 180s on the installed app without operator action. The
    shipped `reconcile_runner_dispatch_markers` sweep runs in both the 60s
    `dispatcher_reconcile` cron and the 5-minute `runner_marker_sweep` cron, so
    either can clear it; the test asserts the clearance, not the cron
    invocation itself.
  - *Recovery attribution:* the capacity-parked runs completed after roughly
    300s. The fast re-dispatch path is the shipped `dispatcher_reconcile` cron
    (60s tick), whose per-row `q.job()` gate skips a run while the denied
    attempt's finished SAQ job record still exists (the hard-coded 300s
    `SAQ_RUN_TTL` in `dispatch.py`,
    finish-origin), matching the ~300s wait; `stale_run_recovery_sweep` is a
    slower backstop (5-minute sweep, 12-minute stranded-redispatch TTL, so up
    to ~17 minutes). The test asserts the parked and re-claimed records and the
    completed end state; it does not observe the cron invocation.
- **Org cap absent (key removed, flag off) - the two-worker host-total proof:**
  the org gate is OFF - the sampled live dispatch-marker population reached 5
  (above the absent-key default of 4, so a flag-on default cap would have parked
  one run), no capacity denial or park was recorded, and no run recorded a
  `capacity.org` reset. Every run's `claim_count` stayed 1 (product record: no
  run was re-claimed). With `SAQ_WORKER_CONCURRENCY=3` and five runs, the five
  runs were claimed by the two distinct runs-worker identities (runs'
  `claimed_by` records match the two runs-worker pids; the status-reported
  runs-worker pids are the supervisor shim PIDs whose child is the worker
  PID), so both workers were
  working; each worker's effective local semaphore of 1 bounded its overlapping
  bundled executor processes at 1 (parent-pid attribution), and the host
  sampled `/proc` peak reached exactly 2 with the two distinct worker parent
  pids - the sum of the two per-worker limits. The semaphore contract itself
  (shared per event loop and configured limit, abort-aware queue wait, no slot
  leak) is pinned deterministically by the local-provider unit tests.
- **Docker runner on the native install:** the launcher discovered the local
  Docker engine at boot and set `FARNA_CONTROL_DOCKER_HOST`; Runners status
  reported `engine_configured`, `local_runner_proven` and
  `execution_path='local_sandboxed'`, and the seeded Bundled Runner (Docker)
  profile dispatched a `sandbox_agent` node through the runtime hub (with
  `DOCKER_HOST`/`FARNA_CONTROL_DOCKER_HOST` scrubbed from the environment,
  proving the launcher-established endpoint reached the hub). The engine event
  stream recorded create, start and in-container exec, the node output proved
  the in-container command ran, and the container was gone after teardown. One
  local MXC node and one Docker node ran under the same org cap 2 (both claimed
  once), and under cap 1 the local run was admitted first, the Docker run was
  triggered while the local live marker held the cap, waited into the parked
  state (`pending` + `org_capacity_limited`), re-claimed after the TTL
  (`claim_count >= 2`), and the two executions never overlapped - the shared cap
  counts both `local` and `runner_docker` dispatches. The launcher log line is
  the only direct signal naming the discovery step (no structured status field
  distinguishes launcher-established from socket-discovered), so it is asserted
  too.
- **Atomic dispatch gate (provider-agnostic):** the matrix's cap-2 contention is
  enforced at claim-time admission parking; the atomic
  `acquire_runner_dispatch_slot` gate is asserted separately by
  `backend/tests/integration/test_runner_capacity_gate.py::test_gate_denies_over_cap_dispatch_for_local_provider`
  (an explicit cap of 1 denies an over-cap `local` dispatch with the retryable
  denial and commits no marker; once a slot frees the dispatch acquires).

The proof runs in `.github/workflows/native-runner-matrix.yml` against a bundle
built from the protected ref. It runs **post-merge only**: on push to `main`
touching the workflow, proof scripts/tests or product inputs the matrix
exercises; on the weekly schedule; and on manual `workflow_dispatch` on `main`.
It never runs on `pull_request`, and the `bundle` job that receives the signing
secret is gated to `refs/heads/main`. A manual `workflow_dispatch` from any
other ref is rejected by a standalone `dispatch-guard` job, so the run fails
instead of concluding success with the bundle and matrix jobs skipped. The
smoke installs through the trusted checked-out `scripts/install.sh --from-file`
(never an installer extracted from the tarball), so the signed manifest is
verified against the repo's trusted key.

---

## Pipeline Mutation Lock Timeout

Bounds the row-lock wait of a pipeline-MUTATION transaction (FAR-1279) - not a
runner knob: it is deliberately its own field so API PATCH contention stays
decoupled from runner-capacity tuning. The bound is applied transaction-scoped
(`SET LOCAL` semantics) before the lock is taken, so it covers the whole
mutation transaction, including the clone's separate-connection step-(a)
`FOR SHARE` read of the source row.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `MUTATION_ROW_LOCK_TIMEOUT_MS` | No | `5000` | Lock timeout in milliseconds bounding row-lock waits, applied transaction-scoped (`SET LOCAL lock_timeout`) inside each transaction before its first lock - so it also bounds every SUBSEQUENT lock wait that transaction takes. Two consumers. **Pipeline mutation (REST)**: the whole pipeline-mutation transaction (graph save, update, delete, clone, folder move, node conversion), not only the mutation row lock - including the edge/index and FK locks of the graph write itself, and the per-organization `audit_chain_heads` row lock taken by `append_audit_event` (contended by any concurrent audit append in the same org, not just by another pipeline mutation). Any of those waits expiring raises SQLSTATE 55P03, which degrades to HTTP 409 `Timed out waiting for a lock on this resource; another change is in progress. Re-issue the request once the other change completes.` - the mutation did NOT apply and is safe to re-issue - rather than an unbounded pooled-connection wait. **Dispatch path (FAR-1584)**: every write the dispatcher makes on the hot `runs` row (`dispatched_at`, `dispatcher='saq'` + `saq_job_id`, `enqueue_failed_at`, and the admission transaction's organization-capacity demote) waits at most this long instead of silently past the Fly HAProxy 30-minute session window (FAR-1524). Each 55P03 is logged as a warning - never an error response - and the outcome is the one its row state makes truthful: the `dispatched_at` write and the admission transaction roll back to `pending` + `dispatched_at IS NULL`, outcome `deferred`, so `dispatcher_reconcile` re-dispatches the run on its next tick; the `dispatcher='saq'` + `saq_job_id` record fires only AFTER the job is already on the queue, so the bookkeeping is skipped, outcome stays `enqueued`, and reconcile's zombie branch re-covers the row (the atomic claim keeps execution at-most-once); the `enqueue_failed_at` marker reports an enqueue that really did fail, so outcome stays `enqueue_failed` with or without the marker (an unmarked row matches the zombie branch, a marked one the heartbeat-gated branch - re-dispatched either way). Postgres only: the bound is dialect-gated and a no-op on SQLite (the test-only backend). Min 100, max 30000 (30 s - still 60x below the HAProxy window). |

---

## Observability

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_TELEMETRY_ENABLED` | No | `false` | Enable OpenTelemetry instrumentation (stdout span exporter; still exports nothing off-box on its own) |
| `FARNA_CONTROL_OTLP_TRACES_ENDPOINT` | No | – | **OTLP/HTTP** collector endpoint (e.g. `http://otel-collector:4318/v1/traces`, port **4318**). When set it installs a real `TracerProvider` AND `MeterProvider` in both the API and the SAQ worker; empty installs neither. Honors `.env` (read through the Pydantic setting, not only `os.environ`). |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | – | Standard OTel spelling of the same **OTLP/HTTP** endpoint, used as a fallback. Do NOT point this at a gRPC endpoint (`:4317`): the shipped exporters are the HTTP/protobuf ones. |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | No | – | Metrics-only override; falls back to `FARNA_CONTROL_OTLP_TRACES_ENDPOINT` (one collector port serves both signals) |
| `FARNA_CONTROL_OTEL_SERVICE_NAME` | No | `modulo` | OTel service name attribute |
| `FARNA_CONTROL_SLOW_CALLBACK_WARN_MS` | No | `0` | When greater than `0` (milliseconds), process startup arms asyncio's slow-callback warning at this threshold and starts a low-frequency sampler that records the loop thread's stack, so the readiness stall log can name the blocking callback (`file:line`) - the FAR-1439 class where a synchronous call freezes the event loop and starves every async DB op at once. `0` (the default) is a zero-cost no-op. |

Telemetry is opt-in. With default settings, Farna Control makes **zero** external network calls. See [`docs/operations/network-egress.md`](./operations/network-egress.md).

---

## Rate Limiting

Rate limits are hardcoded in `RateLimitMiddleware` (see [`backend/src/farna/api/middleware/rate_limiter.py`](../backend/src/farna/api/middleware/rate_limiter.py)):

| Path | Limit | Window |
|------|-------|--------|
| POST `/api/v1/runs` | 60 | 60s |
| POST `/api/v1/runs/{run_id}/tool-events` | 600 per IP (or verified JWT identity), shared across runs (middleware), plus a route-level 120/min per-run in-process guard (FAR-3795) | 60s |
| POST `/api/v1/triggers` | 100 | 60s |
| POST `/api/v1/errors/ingest` | 10 | 60s |
| `/mcp` (all POST/PUT/PATCH) | 200 | 60s |
| POST `/api/v1/auth/demo` | 10 | 3600s |
| POST `/api/v1/runs/{run_id}/hitl/{review_id}/{action}` and POST `/api/v1/runs/{run_id}/manual/{review_id}/submit` (review actions, both surfaces share one aggregate budget) | 20 per user, aggregate across runs/gates/actions (FAR-611) | 60s |

Additionally, the `AuthRateLimitMiddleware` enforces a separate per-IP login lockout:

| Path | Limit | Window |
|------|-------|--------|
| Auth endpoints (all POST/PUT/PATCH) | `FARNA_CONTROL_AUTH_MAX_ATTEMPTS` (default 10) | `FARNA_CONTROL_AUTH_WINDOW_SECONDS` (default 60s) |

Password login also has a durable **per-account lockout** stored in PostgreSQL (`login_lockouts`), independent of the per-IP dimension:

| Scope | Limit | Window | Cool-down |
|-------|-------|--------|-----------|
| Per normalised email address | `FARNA_CONTROL_AUTH_ACCOUNT_MAX_ATTEMPTS` (default 5) | `FARNA_CONTROL_AUTH_ACCOUNT_WINDOW_SECONDS` (default 900s) | `FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_SECONDS` (default 900s), doubling per repeat lockout up to `FARNA_CONTROL_AUTH_ACCOUNT_MAX_LOCKOUT_SECONDS` (default 3600s) |

A locked account answers `429` with `Retry-After`; the key is a hash of the email address, so existing and non-existing addresses receive the same response. Each attempt is counted atomically under a row lock before password verification, so parallel guesses cannot exceed the threshold; a successful login resets the counter and strike count, and the lockout expires on its own. Live break-glass accounts are exempt from the per-account lockout (still subject to the per-IP dimension).

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_AUTH_MAX_ATTEMPTS` | No | `10` | Login attempts per sliding window (per-IP) |
| `FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED` | No | `true` | Enable the per-IP auth rate limiter |
| `FARNA_CONTROL_AUTH_WINDOW_SECONDS` | No | `60` | Per-IP auth rate limit window in seconds |
| `FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_ENABLED` | No | `true` | Enable the durable per-account login lockout |
| `FARNA_CONTROL_AUTH_ACCOUNT_MAX_ATTEMPTS` | No | `5` | Failed login attempts per account before cool-down |
| `FARNA_CONTROL_AUTH_ACCOUNT_WINDOW_SECONDS` | No | `900` | Per-account failure window in seconds |
| `FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_SECONDS` | No | `900` | Base per-account cool-down in seconds (doubles per strike) |
| `FARNA_CONTROL_AUTH_ACCOUNT_MAX_LOCKOUT_SECONDS` | No | `3600` | Maximum per-account cool-down in seconds (must be ≥ the base) |
| `FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN` | No | – | Shared secret to bypass rate limiting (for CI/CD) |

Route-level rate limiting uses a Redis sliding window (ZADD + ZREMRANGEBYSCORE) and falls back to an in-memory no-op without Redis; the per-IP auth limiter requires Redis and is disabled without it. The per-account login lockout is stored in PostgreSQL, so it survives a restart and continues to apply without Redis.

---

## Tool-Event Ingest

Runtime tool-event ingest (`POST /api/v1/runs/{run_id}/tool-events`) accepts reported events from a run-scoped runner credential under the dedicated `tool_event.ingest` permission (runner floor). Its request body is bounded to 256 KiB (413) and `subject` to 16,384 characters; per-run rate limits are documented under [Rate Limiting](#rate-limiting). Unauthenticated or invalid-credential rejections are recorded through the unattributed pre-auth error path (throttled, system-level, never in the target run's organisation).

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `TOOL_EVENT_STREAM_ABSENCE_WINDOW_SECONDS` | No | `1800` | Seconds a per-run tool-event stream may stay silent before the absence sweep marks it `unavailable` (`absence_window`); a later accepted event recovers it. Bounds are 1 (positive) through 604800. |

---

## Runtime & Sandbox

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_DOCKER_HOST` | No | unset (provider does not register) | Docker daemon endpoint for the `runner_docker` runtime provider (`docker` / `local_docker` aliases), the bundled-runner reconciler and its health probe. Setting it (or `DOCKER_HOST`) registers the provider; an unrelated `FARNA_CONTROL_RUNNER_*` variable does NOT (FAR-996). An explicitly constructed provider falls back to the local socket when unset. On a native launcher install the launcher sets this at boot from a discovered LOCAL endpoint (unix socket, loopback TCP, Windows named pipe, or a local Docker context) so the install itself is the opt-in and the API and SAQ children share one endpoint; a REMOTE endpoint or remote Docker context is never auto-established and still requires setting this explicitly with TLS (FAR-3070). A DigitalOcean Droplet is a supported remote-Docker host; see `docs/operations/digitalocean.md`. |
| `DOCKER_HOST` | No | unset | Fallback Docker endpoint consulted after `FARNA_CONTROL_DOCKER_HOST`; setting it also registers the `runner_docker` provider. |
| `DOCKER_TLS_VERIFY` | No | unset | Set to `1` to use TLS for the Docker endpoint. A non-loopback `tcp://` endpoint is rejected at provider registration unless `DOCKER_TLS_VERIFY` or `DOCKER_CERT_PATH` is truthy, or the insecure escape hatch below is set (FAR-1038). The Helm kind TLS proof exercises this path against a mutually-authenticated TLS-only Docker engine with no escape hatch (observed 2026-12-23). |
| `DOCKER_CERT_PATH` | No | unset | Directory holding `ca.pem` (server TLS) and optionally `cert.pem` / `key.pem` (mutual TLS). A truthy value also satisfies the remote-endpoint TLS gate. The Helm chart can mount these files read-only from an operator-managed Secret with `docker.tls.enabled=true` and `docker.tls.existingSecret`; the live kind TLS proof verified chart delivery of all three files into `backend`, both `saq-runner` pods and `saq-system` and rejected a client without the mounted client certificate, an untrusted CA and cleartext HTTP (observed 2026-12-23). |
| `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT` | No | unset | Escape hatch: set to a non-empty, non-false value to allow a remote `tcp://` Docker endpoint without TLS. Logs a prominent warning at provider construction; not for a public-IP endpoint. |
| `FARNA_CONTROL_E2B_API_KEY` | For E2B | – | E2B sandbox API key for runtime provider (read directly from env, not via Settings, through the runtime-config bridge). Provider registration and `E2BRuntimeProvider` construction require this variable (or a runtime override); the upstream `E2B_API_KEY` spelling is honoured only as a fallback in the log-tail probe and node-runner enforcement, not for registration. |
| `FARNA_CONTROL_KUBERNETES_ENABLED` | For Kubernetes | – | Registers the `kubernetes`/`k8s` runtime provider when set to any value except an explicit negative (`0`, `false`, `no`, `off`); unset/falsy leaves it unregistered. In-cluster auth is used when `KUBERNETES_SERVICE_HOST` is set, otherwise the standard kubeconfig chain (`KUBECONFIG` / default path). Works on any Kubernetes cluster (for example DOKS, EKS, AKS, GKE; see `docs/operations/digitalocean.md`). |
| `FARNA_CONTROL_KUBERNETES_NAMESPACE` | No | `modulo` | Namespace the provider creates workspace pods in. |
| `FARNA_CONTROL_KUBERNETES_SERVICE_ACCOUNT` | No | `default` | ServiceAccount the workspace pods run under. |
| `FARNA_CONTROL_MAX_LOCAL_CONCURRENCY` | No | `2` | Max concurrent local sandbox executions (LocalRuntimeProvider). This is the deployment-wide total: runs workers split it across `SAQ_RUNS_WORKER_COUNT` workers. With `SAQ_RUNS_WORKER_INDEX` set, each worker gets `total // count` plus one for the first `total % count` workers; with no index (identical Compose replicas share one environment) each worker gets the floor `total // count`, so replicas do not exceed the total while the total is at least the worker count. Every worker is clamped to at least 1, so a total below the worker count yields one per worker; lower `SAQ_RUNS_WORKER_COUNT` to reduce it. An invalid value at a resolution rung is skipped in favour of the next source (runtime override, environment, Settings, default 2); the admin runtime-config route rejects non-integers and values below 1. Each worker's bound is an `asyncio.Semaphore` keyed per event loop and per-worker configured limit; production workers run one event loop, so it bounds the worker process as a whole across every provider instance dispatch constructs (each dispatch builds its own provider), not one dispatch. A changed limit gets a fresh semaphore for new executions while executions already holding the old one finish under the old bound, so old and new limits can overlap briefly during a change. Queue wait is not counted against the command timeout (the timeout starts when a slot is acquired), and a queued command can be aborted (`ExecProcess.kill()`) promptly without running or consuming a slot. Every local command runs through the OS sandbox (MXC); there is no unsandboxed fallback. |
| `FARNA_CONTROL_LOCAL_WORKSPACE_DIR` | No | `~/.farna-control/workspace` (native) / `/var/lib/farna/workspace` (Compose) | Default host run directory for the built-in local runner. Created idempotently by the native installers and mounted by Compose; auto-added to the organisation's run directory allowlist on first read. A selected run directory must be allowlisted; see `docs/operations/runner-workspace-allowlist.md`. The path resolver reads this environment variable directly (the matching `Settings.local_workspace_dir` field exists for env-contract validation). The native installers persist the resolved value into the data dir's `config.env` and the launcher exports it to the API and SAQ child processes, so a service-managed install (systemd unit / macOS LaunchAgent) uses the same folder the installer created. |
| `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR` | No | empty (native) / `${PWD}/local/workspace` (Compose) | Docker-daemon-visible host path of the default run directory when it differs from the app-visible path (containerised app). Compose sets it to the same host path the default folder is mounted from; the Docker runner bind-mounts that path while the local runner uses `FARNA_CONTROL_LOCAL_WORKSPACE_DIR`. The default allowlist entry and custom folders under the app-visible default root are translated to this host root (a custom folder outside it is refused with `workspace_host_mapping_unavailable`). Validated syntactically (mirrored by `Settings.local_workspace_host_dir` for env-contract validation; the path resolver reads the environment variable directly). |
| `E2B_SANDBOX_USD_PER_HOUR` | No | `0.13` | Hourly USD rate for an E2B sandbox, used to estimate per-run agent runtime cost from wall-clock time; default reflects the opencode template (2 vCPU / 2 GiB) rate; set to your E2B sandbox rate. |
| `RUN_API_KEY_DEFAULT_TTL_SECONDS` | No | `900` | Per-run agent runtime API key TTL floor (min 300, max 86400) |
| `SANDBOX_PROVISIONING_TIMEOUT_SECONDS` | No | `90` | Timeout for sandbox workspace provisioning (min 15, max 600) |
| `SANDBOX_BINDING_RESOLVE_TIMEOUT_SECONDS` | No | `30` | Timeout for resolving runner bindings (decrypting referenced model-backend credentials) during dispatch (min 5, max 120) |
| `MODEL_CLASS_REGISTRY_PATH` | No | unset | Path to the `model-management.json` registry that the `sandbox_agent` node's `model_class` seam resolves through at snapshot mint and in the graph validator. Its `classes` entries declare the classes the gateway serves (`model` = concrete served identity) plus any class-declared fallback (`fallback`); a class the gateway does not serve and that has no declared fallback refuses the mint with the named `model_endpoint.model_class_not_served` error and no substitution, while a declared fallback records its distinct served identity and `declared_fallback` origin in the binding snapshot. Unset means no registry: a node without `model_class` resolves nothing (existing pipelines unchanged), while a node that DECLARES `model_class` fails closed before dispatch with `ModelClassResolutionError`. When set, the file must stay readable - a configured-but-broken registry rejects sandbox runs loudly instead of silently dispatching them on the wrong model |

---

## Cost Tracking

Anti-abuse knobs for self-reported model cost. A violating value fails at
Settings load (fail-fast) – a bad env value blocks boot with a recovery message.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_MAX_REPORTABLE_USD_MIN` | No | `0.000001` | The floor: a self-reported `model_cost_usd` below this is NOT a report (closes the spend-evasion hole), except an EXACT `0` that the producer proves is genuine (all-zero `token_usage`, FAR-653), which IS a real report rendering `$0.00` with no warning. Sub-floor non-zero values stay rejected. `ge=0.000001` – a sub-floor knob is rejected. |
| `FARNA_CONTROL_MAX_SELF_REPORTED_USD` | No | `10000.0` | The per-node clamp for an absurd single-node report. The write-path effective value is min-capped at `99999999.999999` (the run column cap), so a `1e9` env value cannot silently disable the clamp. `ge=0.000001`. |
| `FARNA_CONTROL_MAX_REPORTABLE_BAND_USD` | No | `50.0` | The band ceiling – the trust boundary for self-reported model cost at the backend extraction boundary. Any producer is clamped here; a value above the band carries the `model_cost_out_of_band_high` marker. Must be `<= FARNA_CONTROL_MAX_SELF_REPORTED_USD` (else boot-fatal). |
| `FARNA_CONTROL_MAX_RATE_USD` | No | `100000.0` | Dynamic upper bound for a component's `rate_usd` on writes. The write-path effective value is min-capped at `999999999999.999999` (the rate column cap). Lowering it does NOT affect existing components – the knob moves the write-path boundary only; existing rows are still evaluated at finalization at their stored rate. |

The knobs are Decimal-typed; all comparisons are Decimal (a float/Decimal
`min()` mismatch is a bug). The ordering invariant
(`FARNA_CONTROL_MAX_REPORTABLE_USD_MIN < FARNA_CONTROL_MAX_SELF_REPORTED_USD`), the
floor-vs-band guard, and the knob-below-band guard are enforced at Settings
LOAD.

---

## Work-Item Refs

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_WORK_ITEM_REFS_CAP` | No | `100` | Unified cap (clamped to `[1, 100000]`) on work-item references carried through the refs pipeline: self-report normalization, the finalize merge, and node-input injection all read this one value. A caller-provenanced supply over the cap is refused at admission: HTTP 422 on the REST create-run and rerun routes, and a structured `work_item_refs_cap_exceeded` error on MCP `trigger_pipeline`. When more refs are supplied on the merge paths, drops drain lowest-provenance first (agent → derived → caller, then array position) and are counted. The legacy `reported` source is accepted on read/intake paths and normalised to `agent`. A pipeline declaring `work_item_refs_required: true` in its `run_context_defaults` refuses a delivery that supplied no refs: HTTP 422 with a `work_item_refs_required` error on the MCP and webhook paths, and a 422 with a prose detail (`This pipeline requires work_item_refs but none were supplied`) on the REST path. |
| `FARNA_CONTROL_AGENT_MINT_BUDGET_LIMIT` | No | `500` | Maximum agent-sourced work items that may mint journey rows per organization in one rolling budget window. Read per call, so a change applies without a restart. Only consulted when the org setting `work_item_agent_minting_enabled` is on. Malformed or out-of-range values fall back to the default; the budget guard itself fails open (an error allows the mint and logs) so a cost cap never blocks run finalization. |
| `FARNA_CONTROL_AGENT_MINT_BUDGET_WINDOW_MINUTES` | No | `60` | Length in minutes of the rolling agent-mint budget window. Read per call alongside `FARNA_CONTROL_AGENT_MINT_BUDGET_LIMIT`; malformed or out-of-range values fall back to the default. |
| `FARNA_CONTROL_RUN_BUDGET_RESERVATION_USD` | No | `1.000000` | Estimated USD reserved atomically at run admission against the org and team daily spend limits. Read per call, quantized to 6 decimal places. Accepted values are finite decimals `>= 0`; an absent or blank value falls back silently to the default, while malformed, non-finite or negative values log a warning and fall back to the default. Admission enforces `spent + reserved + estimate <= limit + tolerance` per scope; actual run spend can still exceed the estimate and is settled at terminal state. |
| `FARNA_CONTROL_RUN_BUDGET_OVERSHOOT_TOLERANCE_USD` | No | `0.000000` | Extra USD added to each daily spend limit for the admission check. Read per call, quantized to 6 decimal places; accepted values are finite decimals `>= 0`; an absent or blank value falls back silently to the default, while malformed, non-finite or negative values log a warning and fall back to the default. The default `0.000000` admits no overshoot; actual run spend can still exceed the reserved estimate. |

---

## Feature Flags

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_PLUGIN_DISCOVERY` | No | `true` | Enable automatic plugin discovery |
| `FARNA_CONTROL_AGENT_FAILURE_ELEVATION_ENABLED` | No | `true` | When a sandbox node reports agent_status=failed, terminalize the run as failed |
| `FARNA_CONTROL_IDEMPOTENCY_GATE_ENABLED` | No | `true` | Enable sandbox idempotency gate (per-node delivery-sentinel re-run skip) |
| `FARNA_CONTROL_CONNECTOR_WRITE_GATE_ENABLED` | No | `false` | Enable connector-write idempotency gate (skip byte-identical re-executed writes) |
| `FARNA_CONTROL_SEED_DEMO_ORGS` | No | `false` | Seed demo organizations with signed licenses on boot (gated framework) |
| `FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL` | No | `""` | Endpoint URL for opt-in aggregate product analytics. Empty disables. |
| `FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET` | No | `""` | Instance secret for HMAC signing product analytics. Empty disables delivery, except on a native single-install: the launcher mints a 32-byte hex secret on first boot and persists it whenever an endpoint is configured, so an empty value here means no endpoint was configured. |
| `FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED` | No | unset | Explicit instance-level product-analytics switch (`1`/`true`/`yes` = ON; `false`/`0`/`no` = OFF; a set-but-blank value reads OFF). `core/product_analytics/consent.resolve_instance_analytics_switch` resolves it in this order, first match wins: (1) the stored `system_config.product_analytics_enabled` value, written or cleared by a system admin via `PUT /api/v1/product-analytics/instance-switch` (or the switch on `/admin/product-analytics`); (2) this variable, honored only when no stored value exists; (3) the installed license's `product_analytics_required` claim, which sets the default ON; (4) otherwise OFF. An explicit operator value always wins – including OFF over a license that requires analytics – because the license claim is a partner expectation (a contractual default), never a control. `GET /api/v1/product-analytics/transparency` reports the effective switch and its source (`operator` / `environment` / `licence` / `default`), so an operator can always see why analytics is on and turn it off. Analytics never changes an organization's plan or tier. `FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL` and `FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET` are the transport settings alongside this switch: either being empty disables delivery; on a native single-install with an endpoint configured, the launcher mints the secret on first boot. The bundled installers (`scripts/install.sh`, `scripts/macos/install.sh`, `deploy/windows/`) offer this opt-in **once**, during first-run setup, default **OFF**: on Linux and macOS, accepting writes all three values to the native launcher's `config.env` (owner-only mode 600 - never commit it); on Windows, accepting writes the endpoint and the ON switch, and the launcher adds the instance secret on first boot, minting one when absent. Declining writes none of them. The switch is never written as `false`, because an absent value is the correct off state. The compose stack reads the same three names from its `.env` (see `.env.prod.example`). |
| `FARNA_CONTROL_MONITOR_DOMAINS` | No | `""` | Space-separated CSP connect-src expressions (e.g. custom Grafana Faro collectors) |
| `FARNA_CONTROL_ARTIFACTS_ENABLED` | No | `true` | Enable pipeline artifact storage |
| `FARNA_CONTROL_ARTIFACTS_DIR` | No | `""` | Base directory for artifact files. Empty defaults to `<backend>/.data/artifacts` resolved by the store factory. |
| `FARNA_CONTROL_WORKSPACE_INPUTS_ENABLED` | No | `false` | Managed workspace inputs (MWI) kill-switch. When OFF (default), a `sandbox_agent` node that declares `workspace_inputs` short-circuits with `sandbox.workspace_inputs_disabled` and provisions nothing; existing sandbox behavior is unchanged. Operators enable it explicitly once MWI is ready for production use |
| `FARNA_CONTROL_REPOSITORY_PROBE_ROOT` | No | unset | Optional containment root for the named-stack repository probe (`POST /api/v1/onboarding/repository-probe`, STACK-03). When set, the probe declines with `repository_path_not_allowed` for any repository path that resolves outside this directory; when unset, an operator-supplied path is probed as given. The probe reads only fixed root-level configuration file names and returns discovered commands and named decline reasons, never file contents |
| `FARNA_CONTROL_MULTI_ORG_ENABLED` | No | `false` | Multi-organization mode. OFF (the single-org default for self-hosted, ADR 005) blocks org creation, rejects org-slug login and makes the login-context endpoint always report single-org. ON enables multi-org behavior and the org-slug login path. A multi-org deployment also refuses a globally scoped secrets backend (e.g. Vault or AWS Secrets Manager) for credential references rather than risk a cross-org read; the `openbao` backend is org-scoped by path prefix |
| `FARNA_CONTROL_SCHEMA_VALIDATOR_MODE` | No | `lenient` | Schema-validator strictness, one of `lenient` or `strict`; any other value resolves to `lenient`. Read directly from the environment as a **first-boot seed only**: once the effective setting exists in the DB (per-org `settings_json`, then the instance-wide `system_config` row) that value wins. See [`docs/configuration-precedence.md`](./configuration-precedence.md) |

> Minting a licence key that carries `product_analytics_required`, and why it only sets a default an operator can override (including OFF), is documented in [`docs/operations/product-analytics-licensing.md`](./operations/product-analytics-licensing.md).

---

## Trigger Streak Detection

Ongoing and cron triggers track consecutive no-delivery terminal runs. These
variables are read directly from the environment by
`core/trigger_streak.py` (not part of the Settings class) and sit **below**
per-trigger `config_json` values (`max_no_delivery_streak`,
`no_delivery_min_window_hours`), which always win.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_STREAK_DEACTIVATE_KILL_SWITCH` | No | `true` | Gates only the deactivate + notify side-effect of the streak sweep; classification always persists. Any of `0`, `false`, `off`, `no` disables the side-effect, any other value leaves it enabled |
| `FARNA_CONTROL_ONGOING_STREAK_MIN_WINDOW_HOURS` | No | `24` | Deployment default minimum wall-clock window (hours) before an `ongoing` trigger's no-delivery streak may fire; `0` removes the window so a fast-moving repo's quiet stretch still deactivates the pool. Invalid values fall back to the default |
| `FARNA_CONTROL_CRON_STREAK_MIN_WINDOW_HOURS` | No | `48` | Same window for `cron` triggers, kept separate from the ongoing default: two full daily periods, so a single missed day never trips while a broken intraday cron still surfaces within two days. `0` removes the window. Invalid values fall back to the default |

---

## Pipeline Health Alerts (pipeline decay)

Readiness checks answer "is the app up". They do not answer "is a pipeline still
doing its job": a webhook-triggered pipeline can run constantly, fail most of
the time, and never make the instance unhealthy (observed: a pipeline at a 35%
success rate for five days while every readiness probe stayed green).

The pipeline-decay sweep (`core/pipeline_decay_alerts.py`, wired into the same
60-second `dispatcher_reconcile` tick as the capacity sweep) measures every
**webhook-triggered** pipeline over a rolling **2-hour** window and raises a
`pipeline_decay` in-app notification / webhook event when either condition
holds:

| Condition | Threshold | Notes |
|-----------|-----------|-------|
| Rolling success rate | **below 80%** of terminal runs, with at least **5** terminal runs in the window | The rate counts `cancelled` in the denominator (the same numerator/denominator shape `/analytics` publishes). A single failed run is exactly 80% of five and never alerts |
| Node-deadline watchdog firings | **5 or more** firings in the 2-hour window | `runs.node_deadline_watchdog_fired_count` summed over the window's runs – repeated killing of nodes that blew their per-attempt deadline |

Noise control: **one alert per pipeline per incident**. The open state is kept
in Redis (7-day TTL backstop) so a sustained degradation notifies once; a
`pipeline_decay_recovered` event closes it when the rate recovers to 90% or
above (80–90% holds the alert rather than flapping it), when the watchdog
count drops to 2 or fewer, or when the pipeline leaves the window. Deduplication
state is the noise guard, so if Redis is unavailable the sweep **skips**
dispatch rather than risk a storm, and reports `state_unavailable` plus a
WARNING.

Both events are subscribable on the admin notification endpoints (see
`GET /api/v1/admin/notifications/available-events`), so a pager can be wired to
them. Nothing here gates or refuses admission – it is signal, not enforcement.

The sweep's aggregate is served by the partial index
`ix_runs_webhook_decay_sweep` (baseline migration `0350_baseline_schema.py`): only webhook-triggered terminal
runs enter it, keyed on `completed_at`, so the per-minute window read is a
bounded index scan rather than a scan of `runs`.

---

## Organization Settings (`settings_json`)

Per-organization configuration is stored in the `settings_json` column of the
`organisations` table (not environment variables). Configured by an org admin
via the admin API. Unknown/absent keys default to safe values.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `sandbox_concurrency_limit` | `int` (0–100) or `null` | absent; reads as `4` with `is_default=true` when the key is absent | Max concurrently `running` sandbox-agent runs for the org across all pipelines. An explicit integer gates every provider tier (`runner_docker`, `local`, `kubernetes`, `e2b`) whether the flag is on or off; `0` is meaningful (deny-all), so the clamp range is `[0, 100]`. An explicit `null` means no gate. An ABSENT key always reads as the Docker-tier default of `4` with `is_default=true` (the admin GET reports 4 in both flag states); the flag only decides whether that default is enforced: with the default flag OFF an absent key means NO gate, with the flag ON it gates host-resource providers only. A run claimed while the org is over the cap is demoted to `pending` with `error_code='org_capacity_limited'` and re-dispatched by the shipped reconciliation sweeps (`dispatcher_reconcile` is the fast path) when capacity frees; the node-dispatch gate independently denies any sandbox dispatch that still exceeds the cap with the retryable `capacity.org` failure. Managed via `GET`/`PUT /api/v1/admin/org/sandbox-concurrency`. |
| `run_concurrency_limit` | `int` (1–100) or `null` | `null` (unlimited) | Max concurrently executing/claimed runs for the org across ALL pipelines (sandbox-agent and otherwise). Runs dispatched while the org is at this cap are deferred back to `pending` with `error_code='org_capacity_limited'` and retried by the background accelerator. Independent of `sandbox_concurrency_limit` – both are org-wide caps, and both produce the same `org_capacity_limited` marker on deferred runs. Managed via `GET`/`PUT /api/v1/admin/org/run-concurrency`. |
| `work_item_agent_minting_enabled` | `bool` | `false` (fail-closed) | Allow agent-sourced work-item refs to mint journey rows at run finalize. When off, agent refs are only confirmed against existing journey rows and never mint; a missing row is counted as a suppressed mint. When on, a missing row mints with `provenance='agent'` while the per-org budget (`FARNA_CONTROL_AGENT_MINT_BUDGET_LIMIT` / `FARNA_CONTROL_AGENT_MINT_BUDGET_WINDOW_MINUTES`) allows it. Any read error resolves to off. Managed via `GET`/`PUT /api/v1/admin/org/work-item-agent-minting`. |
| `hitl_review_window_seconds` | `int` (60–604800) or `null` | `null` (instance default) | Org default HITL review window: how long a fired review may sit unclaimed/undecided before the run is terminalized `cancelled` / `hitl_review_expired`. A pipeline-level `hitl_review_window_seconds` wins over this; `null` clears the key and inherits the instance default. The terminalizer itself has no per-org opt-out and no "0 = disabled". Managed via `GET`/`PUT /api/v1/admin/org/hitl-review-window`, where an omitted field is a 422 and only an explicit `null` clears the org default |

---

## Backup & Recovery

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_BACKUP_PASSPHRASE` | For encryption | – | AES-256-CBC backup encryption passphrase (32+ chars recommended; the CLI does not enforce a length). `FARNA_CONTROL_BACKUP_PASSPHRASE` is the only spelling read; there is no legacy alias. |

See [`docs/operations/backup.md`](./operations/backup.md) for backup configuration.

---

## SMTP (Email)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SMTP_HOST` | For email | – | SMTP server hostname. When empty, email dispatch is disabled. |
| `SMTP_PORT` | No | `587` | SMTP server port |
| `SMTP_USERNAME` | No | – | SMTP authentication username |
| `SMTP_PASSWORD` | No | – | SMTP authentication password |
| `EMAIL_FROM` | No | – | From-address for outgoing emails |
| `SMTP_TIMEOUT` | No | `30` | SMTP connection/send timeout in seconds |

The same variables also drive the Docker Compose **health watchdog**'s email
alerts (`watchdog` service in the root `docker-compose.yml`) – one SMTP setup
serves both. Watchdog alerting stays off until `SMTP_HOST`, `SMTP_PORT`,
`EMAIL_FROM` and `ALERT_EMAIL_TO` are all set; leaving them unset is a
supported state where monitoring still runs and only the emails are skipped.
See [`deployment.md` §Health watchdog](./deployment.md#health-watchdog-docker-compose).

The same SMTP setup also sends the **error-tracking**, **readiness** and **worker-liveness watchdog** alert emails, which identify the deployment environment and may carry operator-supplied context:

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_ENV` | No | `development` | Deployment environment name. Applied to error-tracking events and structured logs, and shown as `Environment: <value>` on error-tracking alert emails (an empty value renders as `N/A`) and on [readiness health](#readiness-health-alerts) / [worker-liveness watchdog](#worker-liveness-watchdog) alerts (an empty value renders as `unknown`). The Compose deployment sets it to `production` (`deploy/compose/docker-compose.prod.yml`) and the Helm chart defaults it to `production` (`deploy/helm/farna-control/templates/configmap.yaml`). `FARNA_CONTROL_ENV` is the only spelling read; there is no legacy alias. |
| `ALERT_CONTEXT` | No | – | Operator-supplied free text appended verbatim to every readiness and [worker-liveness watchdog](#worker-liveness-watchdog) alert – runbook links, escalation notes, ticket pointers. One item per line; blank lines are dropped and the rendering is bounded (at most 20 lines, 300 chars each, the environment line always first). Carried on email, generic webhook and Teams channels alike. Never written to logs (the setting is `repr=False`). |
| `ALERT_ENVIRONMENTS` | No | – (alerts in every environment) | Comma-separated allowlist of deployment environments allowed to SEND operator alerts. Matched case-insensitively and trimmed against `FARNA_CONTROL_ENV` (`"production"`, `" production "` and `"Production"` are the same entry). Unset or blank (the default) = alerts fire in **every** environment, so a self-hosted install that never sets it keeps alerting out of the box – the allowlist is opt-in noise control, not a new default-off. When set, the [readiness health](#readiness-health-alerts) alert and the [worker-liveness watchdog](#worker-liveness-watchdog) send on **no channel at all** – email, generic webhook and Teams alike; the name is channel-neutral precisely because the gate suppresses the whole fan-out – unless this deployment's `FARNA_CONTROL_ENV` is listed. Health is still evaluated and the watchdog still ticks; only the send is skipped, and **each channel logs the suppression with its own message**: there is no single shared suppression log line. The watchdog logs `watchdog.alert_suppressed_environment conditions=<list> (ALERT_ENVIRONMENTS does not include environment=<env>)`, at most once per hour and only while a condition is active (healthy ticks log nothing); the readiness cron logs `health_alerts.disabled: readiness alerting is off for this environment - set ALERT_ENVIRONMENTS to include it …`, at most once per hour. Both also clear (never strand) their incident state while excluded, so a later re-inclusion can alert again. Example: the Fly staging deployment sets `ALERT_ENVIRONMENTS=production` (`deploy/fly/fly.staging.toml`, same value as `fly.toml`) so staging – a CI-only E2E environment with no live workload – stops paging the operator while `control.farna.dev` keeps alerting. The single parse lives in `core.alert_context.alerting_enabled_for_environment`, shared by both alert paths so they can never disagree. |

The readiness and [worker-liveness watchdog](#worker-liveness-watchdog) emails, webhooks and Teams messages carry the environment line and `ALERT_CONTEXT`; the out-of-process Gatus sentinel and the error-tracking pipeline do not use `ALERT_CONTEXT`. The `ALERT_ENVIRONMENTS` allowlist gates the readiness and worker-liveness watchdog alerts on **every** channel (it is not an email-only switch) and does not apply to the Gatus sentinel or the error-tracking pipeline.

### Readiness health alerts

The same SMTP configuration also drives the system worker's in-app readiness alerting: when **both** `SMTP_HOST` and `ALERT_EMAIL_TO` are set, the `health_readiness_alert` cron (every 5 minutes) evaluates health through the same checks as `/healthz/ready` and emails `ALERT_EMAIL_TO`:

- **One alert email** when readiness *confirmedly* transitions into `degraded` or `unavailable` – the email lists each failing sub-check with its detail.
- **One recovery email** when readiness returns to `ok`, so an incident has a visible end.

Notifications are edge-triggered and deduplicated: a new state must hold for 2 consecutive ticks (a ~10-minute worst-case notification latency, a single-probe blip never emails), and the dedup state is persisted in Redis so there is **one email per incident, never one per tick**. With no SMTP configuration (the compose deployment default), the cron still runs and evaluates health, never errors, and logs at most once per hour that alerting is disabled – quiet, not silent.

The alerting also covers the **advisory** sweeps whose failure is real breakage (FAR-1571). The readiness aggregate deliberately excludes the advisory checks, so `REAL_FAILURE_ADVISORY_CHECKS` names the nine ones that *are* alert-worthy: a sustained non-`ok` on `stale_run_recovery`, `slot_reconciliation`, `hitl_park_sweep`, `runner_workspace_reconcile`, `runner_marker_sweep`, `runner_health_probe`, `dispatcher_reconcile`, `decision_record_reconcile` or `legacy_agent_return_sweep` at its `degraded` tier emails the same incident/recovery pair even while the aggregate still reads `ok` (the email reports `degraded`, never the misleading `ok`). Benign or other-channel advisories: `break_glass` and a not-measured `db_hygiene` probe - stay quiet, and the 2-tick hysteresis is unchanged, so a single transient advisory blip still never emails. `event_loop_lag` is the exception, gated by magnitude rather than silenced outright (FAR-1771): under 250 ms (`_LOOP_LAG_DEGRADED_MS`, `core/health.py`) it reads `ok` and stays quiet; from 250 ms to 1 s it reads `degraded` - visible in the readiness payload, but it never pages; at 1 s or above (`SEVERE_EVENT_LOOP_STALL_MS`, `core/health_alerts.py`) it reads `degraded`, flips `HealthObservation.observed_state` and is listed as a failing check, so it emails like a real failure (same 2-tick hysteresis). All three bands stay out of the readiness aggregate, so `event_loop_lag` never gates bluegreen.

This covers degradation *while the app is up*. A **full outage** is covered separately by the compose deployment's external [Gatus health watchdog](./deployment.md#health-watchdog-docker-compose), which does not depend on Farna Control itself running.

---

## Worker Liveness Watchdog

An in-process asyncio task running in the web-process FastAPI lifespan that reads SAQ worker liveness from Redis every tick and fires alerts when all workers are dead. No alert is sent until at least one alert channel is configured.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `WATCHDOG_ENABLED` | No | `true` | Enable the watchdog tick |
| `WATCHDOG_TICK_SECONDS` | No | `30` | Tick interval in seconds |
| `WATCHDOG_WORKER_STALE_SECONDS` | No | `180` | Sustained window before an alert fires - applies to BOTH the SAQ-worker liveness condition AND the system-cron (`fire_due_triggers`) heartbeat condition, each of which must look bad continuously for this many seconds |
| `WATCHDOG_ALERT_STATE_TTL_SECONDS` | No | `604800` | Edge-triggered alert state TTL (default 7 days) |
| `ALERT_WEBHOOK_URL` | No | – | Slack-compatible webhook URL for watchdog alerts |
| `ALERT_TEAMS_WEBHOOK_URL` | No | – | Microsoft Teams incoming webhook URL |
| `ALERT_EMAIL_TO` | No | – | Comma-separated email recipients for watchdog alerts and readiness-degradation alerts (see [Readiness health alerts](#readiness-health-alerts)) |

---

## SSE Event Stream

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_SSE_MAX_CONNECTIONS_PER_ORG` | No | `100` | Max concurrent SSE connections per org |
| `FARNA_CONTROL_SSE_MAX_CONNECTIONS_PER_USER` | No | `10` | Max concurrent SSE connections per user |
| `FARNA_CONTROL_SSE_ZOMBIE_TIMEOUT_SECONDS` | No | `2.0` | Zombie connection timeout in seconds |

---

## CSRF Protection

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_CSRF_ENABLED` | No | `true` | Enable CSRF protection middleware |
| `FARNA_CONTROL_CSRF_EXEMPT_PATHS` | No | `/api/v1/health,/api/v1/triggers,/api/v1/auth,/api/v1/setup,/api/v1/webhooks` | Comma-separated paths exempt from CSRF |

---

## SCIM Provisioning (disabled by default, planned for Beta)

The SCIM 2.0 provisioning surface is built into the codebase but switched OFF by
default. While off, its router is not mounted: the `/scim/v2/...` routes do not
exist and the paths are absent from `/openapi.json`. Every shipped front door
(this bundle's nginx, the Fly and Helm front doors, and the Caddy configuration)
now routes both the bare `/scim` path and the `/scim/` subtree to the backend,
with a dedicated SCIM rate-limit zone and a 2 MB body cap (both paths proxy to
the backend and answer SCIM JSON, never a redirect or the SPA), but the
router stays unmounted until `FARNA_CONTROL_SCIM_ENABLED=true`, so the feature is
still not offered in a normal deployment. On the native single-port installer
the SPA fallback also excludes the `/scim` path space (a first path segment
equal to `scim`, not lookalikes such as `/scimfoo`), so an unmatched `/scim`
path answers `404` JSON/SCIM error rather than `index.html` whether SCIM is
enabled or disabled. It is planned for Beta; turning it on before then is an
explicit opt-in for development and validation only. The `scim` feature flag is
granted by the Team-tier `identity` entitlement; a plan without it answers HTTP
`402` with the SCIM error envelope.

Identity providers may instead use
[OAuth 2.0 client credentials](./scim/oauth-client-credentials.md) (not yet
verified against a real Okta or Entra tenant).

The surface is self-hosted and single-organisation only: the shared bearer token
or an OAuth client targets one explicitly configured organisation, there is no multi-tenant or
shared deployment, and per-tenant tokens are not built. See the DRAFT
[SCIM operator guide](./scim/provisioning.md) and
[conformance matrix](./scim/conformance-matrix.md) for the operator guide,
capability status and deliberate non-goals.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_SCIM_ENABLED` | No | `false` | Mount the SCIM 2.0 router. Explicit opt-in; when false the `/scim/v2/...` routes and OpenAPI paths do not exist. |
| `FARNA_CONTROL_SCIM_TOKEN` | No | – | SCIM bearer token for identity provider provisioning. **Hot-reloadable and durable:** an admin runtime-config override is validated against the same entropy bar, encrypted at rest and persisted in the deployment-wide `system_config` store, so it rotates the token for every process/replica within a short in-process refresh window (at most 5 seconds, single-flight, one store read per window per process) without a restart (new token accepted, old refused) and survives a restart; clearing the override reverts to the boot-time value. The persisted override participates in Fernet key rotation (`system_config`) and decrypts with `FERNET_KEY_OLD` during the rotation window. The token value is never logged or included in audit payloads. At least 32 characters, with a basic entropy bar (no all-identical, repeated-block or long sequential value). An enabled surface behind a weak token fails at startup. |
| `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` | When SCIM is enabled | – | The organisation SCIM provisions into. **Required when `FARNA_CONTROL_SCIM_ENABLED=true`:** there is no first-org fallback, and an enabled request with this unset fails closed with `SCIM is enabled but no target organisation is configured — set FARNA_CONTROL_SCIM_DEFAULT_ORG_ID to the organisation SCIM should provision into`. |
| `FARNA_CONTROL_SCIM_RATE_LIMIT_ENABLED` | No | `true` | Enable the dedicated `/scim` rate limit and failed-auth lockout. |
| `FARNA_CONTROL_SCIM_RATE_LIMIT_REQUESTS` | No | `60` | Request ceiling per bucket per window. Each request consumes a bucket per presented bearer credential: a static bearer token is keyed by a hash of the credential (never the raw value), an OAuth access token by its client id and secret generation (another token for the same secret shares the bucket; a rotation starts a new generation's bucket, and older generations share one `:stale` bucket). A request with no bearer credential is keyed by its source IP instead. Exceeding the bucket returns `429` with `Retry-After` and the SCIM error envelope. |
| `FARNA_CONTROL_SCIM_RATE_LIMIT_WINDOW_SECONDS` | No | `60` | Sliding window, in seconds, for the request ceiling. |
| `FARNA_CONTROL_SCIM_AUTH_MAX_FAILURES` | No | `10` | Failed authentications per identity within the failure window before a lockout starts. The identity is the presented token and the source IP, tracked separately. A global ceiling (see below) also applies across every identity. |
| `FARNA_CONTROL_SCIM_AUTH_FAILURE_WINDOW_SECONDS` | No | `60` | Window over which failures are counted for the lockout. |

### Rotating the SCIM token

The SCIM bearer is hot-reloadable, durable secret material. It is seeded from
the process environment and a runtime-config override set through the admin API
or UI is validated against the same strength bar as startup, encrypted with the
instance Fernet key and persisted in the deployment-wide `system_config` store.
Each API process refreshes that stored override through a bounded in-process
cache: at most one store read per 5-second refresh window per process
(single-flight, shared by concurrent callers), attempted only for a
bearer-bearing SCIM API request (`/scim/v2/...`). A rotation is therefore
adopted within at most 5 seconds without a restart across processes and replicas,
and survives a restart; the new token is accepted and the previous token is
refused. Missing-bearer 401s, locked-out or throttled requests and the bare
`/scim` / `/scim/` paths never drive a store transaction per request. If the
store cannot be read the request fails closed with the SCIM `503` envelope only
after the SCIM failed-auth lockout and request ceiling have been enforced, so
throttling still applies during a store outage. The stored override is
re-encrypted by Fernet key rotation (the `system_config` rotation step), and
reads fall back to `FERNET_KEY_OLD` during the rotation window. The admin route
never echoes a rejected candidate secret. To rotate it — for example after a
leak — set a strong `FARNA_CONTROL_SCIM_TOKEN` override (and update the
environment value for a permanent change); clearing the override deletes the
persisted value and reverts to the boot-time token, so a rotated-away token is
only permanently retired once the environment no longer holds it. The token
value is never logged or written into an audit payload.

The value must be at least 32 characters and pass a basic entropy check (not a
single repeated character, a short repeated block, or a long sequential run).
Generate one with `openssl rand -base64 32`. An enabled SCIM surface that is
configured with a weak token fails at startup with a clear message naming the
variable; the token itself is never logged.

### SCIM rate limiting and lockout

`RateLimitMiddleware` covers `/api/v1` and `/mcp`, and the auth limiter covers
`/api/v1/auth`; neither previously matched `/scim`, which left the shared bearer
as an unthrottled online guessing oracle. The SCIM surface now has its own
bucket:

- a request ceiling keyed by the presented bearer credential: a static bearer
  token by a hash of the credential (so the raw token never appears in a cache
  key or log), an OAuth access token by its client id and secret generation
  (so minting another token for the same secret shares the bucket, a rotation
  starts a new generation's bucket, and older generations share one `:stale`
  bucket). A request with no bearer credential is keyed by its source IP
  instead. The ceiling is **not** also
  keyed by source IP when a token is presented: behind the shipped nginx / Helm
  frontend every client collapses to the proxy IP, and a shared IP bucket would
  let one caller exhaust the valid identity provider's budget;
- a failed-authentication lockout per identity (the presented token and the
  source IP, tracked separately) with escalating backoff: 60 seconds the first
  time an identity is locked, then 120, 240 and so on, doubling per strike and
  capped at one hour. The strike count survives the failure window, so re-arming
  the lockout escalates instead of resetting; a successful authenticated
  request clears that identity's ladder;
- a global failed-attempt ceiling of 100 failed authentications per minute
  across **all** identities. The per-identity lockout alone can be evaded by
  presenting a fresh token from a fresh source IP on every guess; the global
  ceiling bounds the whole surface however the attempts are distributed. It is
  high enough that an ordinary mistyped credential cannot make ten requests deny
  the surface.

A request presenting the configured SCIM token bypasses the failed-auth lockout
(including the global ceiling), so another token's guesses cannot lock the valid
identity provider out; it still consumes the request ceiling. The bypass grants
nothing new: an attacker who knows the valid token already has the credential.

An exhausted bucket or an active lockout returns HTTP `429` with a `Retry-After`
header and the SCIM error envelope (`Content-Type: application/scim+json`,
`scimType: tooMany`), not an application Problem Details body. The request
ceiling uses the shared Redis registry, like the auth limiter. When Redis is
**not configured**, the ceiling is disabled and a warning is logged as the
middleware is constructed; when Redis is configured but unreachable at request
time, each check fails open with its own per-request warning rather than
returning a 500. The failed-auth lockout stays active per process and does not
need Redis (a multi-machine deployment keeps one counter per process).

### SCIM endpoints, media type and errors

The router lives under `/scim/v2`: `ServiceProviderConfig`, `Schemas` and
`Schemas/{schema_id}`, `ResourceTypes` and `ResourceTypes/{resource_type_id}`,
`Users` and `Users/{user_id}` (GET, POST, PUT, PATCH, DELETE), and `Groups` and
`Groups/{group_id}` (GET, POST, PUT, PATCH, DELETE). Discovery is not anonymous:
every endpoint requires the bearer token.

Successful responses and every error use `Content-Type: application/scim+json`.
Request bodies sent as `application/scim+json` or `application/json` are
accepted; a non-JSON body is rejected. Errors use the RFC 7644 error document
`schemas: ["urn:ietf:params:scim:api:messages:2.0:Error"]`, a string `status`, a
`detail`, and `scimType` where a keyword applies (`invalidFilter`,
`invalidPath`, `invalidSyntax`, `invalidValue`, `mutability`, `noTarget`,
`tooMany`, `uniqueness`). `401` carries `WWW-Authenticate: Bearer` and `429`
carries `Retry-After`. `ServiceProviderConfig` advertises `patch` and `filter`
supported (`maxResults` `100`) and `bulk`, `sort`, `etag` and `changePassword`
unsupported.

Authentication and plan gates are SCIM errors: missing or invalid token `401`;
`FARNA_CONTROL_SCIM_TOKEN` unset `501`; missing or malformed
`FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` `500`; a plan without the `scim` feature
`402`. Every authenticated SCIM response with status `400` or above is audited
with the request's `request_id` (also returned as `X-Request-ID`), including an
authenticated `429` from the SCIM request ceiling: an existing resource-specific
event is reused, otherwise one `scim_request_rejected` event records the status
for an unknown path, wrong method, malformed body or refusal with no resource
target. Requests refused before authentication succeeds (missing or invalid
bearer, invalid-token lockout, or a fail-closed `503` when the configuration
store cannot be read) have no authenticated organisation and are not audited by
this path.

### SCIM lifecycle, `externalId` and supported attributes

`externalId` is persisted per organisation on the org membership (Users) and the
team (Groups), echoed when present, omitted when null, writable through POST, PUT
and PATCH, and filterable. A POST carrying an existing visible `externalId`
returns `200` with the existing resource unchanged; a POST whose `externalId`
matches a SCIM-deleted user membership revives that membership (clearing both
lifecycle markers) and returns `201`; a new `externalId` creates a distinct
resource (`201`). A duplicate visible `userName` or `displayName` is `409` with
`scimType: uniqueness`.

A SCIM User resource is the org membership. Deactivation (`PATCH` or `PUT` with
`active=false`) sets `deactivated_at` only: the resource stays readable with
`active=false` (`GET` `200`, listed, matching `active eq false`) and is not
deleted. `DELETE /scim/v2/Users/{id}` sets both `deactivated_at` and
`scim_deleted_at` and returns `204`; a repeat DELETE on the still-deactivated
membership is an idempotent `204`, and a SCIM-deleted user (both markers set)
returns `404` (`noTarget`) on GET and is excluded from lists and filters. A
membership is SCIM-deleted only while both markers are set: a non-SCIM
reactivation clearing `deactivated_at` makes the membership live and
SCIM-visible again, and a later DELETE re-runs the guarded deactivation. While
SCIM is operating for the organisation the SCIM-managed lock below refuses that
reactivation by hand, by SSO sign-in and by invitation, so it is reachable only
while SCIM is not operating (or for a membership SCIM never wrote). `active=true`
reactivates a deactivated membership; a POST with the same `externalId` or
`userName` revives a SCIM-deleted one. The rendered `active` is the
account-global `accounts.active` flag AND a live membership: deactivation,
deletion and reactivation never write `accounts.active` and never lift an
operator ban. Break-glass accounts are excluded from SCIM reads and lists (`404`)
and cannot be modified. `DELETE /scim/v2/Groups/{id}` removes the group (team).

#### SCIM-managed records and the hand-edit lock

SCIM marks an organisation membership or team when SCIM writes it. While SCIM
is operating for the organisation (`FARNA_CONTROL_SCIM_ENABLED=true`, the
organisation named by `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`, a plan that includes
the `scim` feature, and either `FARNA_CONTROL_SCIM_TOKEN` is configured or a
live non-revoked OAuth client exists whose minter is currently authorised), the
marked records are locked against hand edits of the fields the identity
provider owns:

- A SCIM-managed organisation membership: `PUT /api/v1/admin/users/{user_id}`
  refuses a changed `is_active`; `POST /api/v1/admin/users/{user_id}/deactivate`
  and `POST /api/v1/admin/users/{user_id}/reactivate` are refused; inviting a
  deactivated SCIM-managed user back is refused; `POST
  /api/v1/admin/users/{user_id}/reset-password` is refused when the account is
  SCIM-managed in any SCIM-enforced organisation, without touching the stored
  password; and the system-admin
  `DELETE /api/v1/admin/orgs/{org_id}/members/{account_id}` and
  `POST /api/v1/admin/orgs/{org_id}/members/{account_id}/restore` routes are
  refused. Deactivation checks every organisation where the caller is a live
  admin (the organisations the deactivation definer applies to), not only the
  caller's current organisation. Adopting a SCIM-managed account into another
  organisation (setting a local password through `POST /api/v1/admin/users` or
  `POST /api/v1/admin/orgs/{org_id}/users`) is refused in the same way,
  whichever organisation's SCIM is enforcing the lock. Each refusal is `409`
  with a `scim_managed:` detail. SSO sign-in and invitation acceptance cannot
  reactivate a deactivated SCIM-managed membership, and invitation acceptance
  cannot set a local password on a SCIM-managed account. The organisation role
  stays editable.
- A SCIM-managed team: renaming it (a changed `name` on
  `PATCH /api/v1/teams/{team_id}` or `PUT /api/v1/admin/teams/{team_id}`),
  deleting it, and adding or removing a member are refused with `409` (a
  `scim_managed:` detail), and SSO group mappings do not add members to it. Its
  description and its members' team roles stay editable.
- A non-exempt member of a SCIM-managed team: `PUT
  /api/v1/admin/users/{user_id}` with `is_active=false`, `POST
  /api/v1/admin/users/{user_id}/deactivate` (across every organisation the
  caller administers), and `DELETE
  /api/v1/admin/orgs/{org_id}/members/{account_id}` are refused with `409` (a
  `scim_managed:` team-membership detail). System-admin and break-glass accounts
  are exempt from these team-membership guards. `POST
  /api/v1/admin/users/{user_id}/deactivate` and `DELETE
  /api/v1/admin/orgs/{org_id}/members/{account_id}` preserve their SCIM-managed
  team memberships and remove their other team memberships; a permitted `PUT
  /api/v1/admin/users/{user_id}` with `is_active=false` only tombstones the org
  membership and leaves all team memberships unchanged. Service account
  decommission still runs and preserves the SCIM-managed team memberships,
  recording the preserved count `team_memberships_preserved_scim_managed` in its
  audit payload.

Team rename, delete and member add/remove mutations (hand edits and SCIM
writes) take the team row lock before checking the lock or writing, and SSO
group mappings take the team row lock before adding a member.
Existing-membership writes on the hand admin user and system-admin member
routes, existing-membership invitation acceptance and SSO provisioning, and SCIM
user membership writes take the membership row lock before checking SCIM state
or writing, and `account_is_scim_managed_anywhere` locks every membership row
for the account. Locks are acquired in one order: membership rows by ascending
organisation id, then team rows by ascending team id, then the last-admin
advisory lock. SCIM user deactivation and deletion, and admin user deactivation,
lock every target membership row in ascending organisation-id order inside the
bootstrap read before the last-admin guard and definer, and SSO group mappings
process their matched mappings in ascending team-id order.
Removal locks the target's current-organisation team rows before the last-admin
advisory lock and takes no new team row lock after it; it removes only
memberships whose team was in that pre-advisory locked set, re-checking
`scim_managed` under the existing row lock, and leaves a concurrently added
membership in another team untouched. It rolls back with `409` if a pre-locked
team is SCIM-managed (an exempt account instead keeps that SCIM-managed team
membership and removes the other pre-locked team memberships).

The admin user list, team reads (`GET /api/v1/teams`, `GET /api/v1/teams/{id}`,
`GET /api/v1/admin/teams`) and the system-admin org member list report
`scim_managed` on those records while the lock applies; the admin user list also
reports `scim_managed_anywhere` when the account is SCIM-managed in the enforced
target organisation, so the frontend can disable reset-password for a
cross-organisation managed account. The admin UI shows a Managed by SCIM badge
and hint and disables the matching controls. SCIM operates while it is enabled
for the configured target organisation with a plan that includes `scim`, and
either `FARNA_CONTROL_SCIM_TOKEN` is configured or a live non-revoked OAuth
client exists whose minter is currently authorised (an active system
administrator with live admin membership of the organisation, never
break-glass). The lock lifts when SCIM is disabled, neither credential is live
(token removed with no live OAuth client), another organisation is the target,
or the plan lacks `scim`; the stored marker is kept, so the lock and the marking
return when SCIM operates again. There is no override. System-admin and
break-glass accounts are never locked, including by the team-membership guards,
and their SCIM-managed team memberships are preserved when they are deactivated
or removed.

Filters accept `eq`, `ne`, `co`, `sw`, `ew` and `pr` combined with `and`, `or`,
`not` and parentheses, case-insensitively. Filterable User attributes are
`userName`, `displayName`, `emails.value`, `active`, `externalId` and `id`;
Group attributes are `displayName`, `externalId` and `id`. `emails.value`
matches every stored SCIM email value (case-insensitively), falls back to the
account `userName` email only when no email list is stored, and matches nothing
when emails is explicitly unassigned. Malformed or unsupported filters return
`400` with `scimType: invalidFilter`. PATCH accepts `add`, `replace` and
`remove` case-insensitively, including sub-attribute paths and value filters,
and rejects unknown or read-only paths with `400` (`invalidPath` or
`mutability`) and unsupported verbs with `invalidSyntax`. Attribute names are
case-insensitive on writes (RFC 7643 section 2.1): create, replace and PATCH
accept mixed-case attribute keys — including nested `name` and `emails` entry
keys, extension objects and their attributes, and `members` entry keys — and
persist and render canonical attribute-name case while attribute values keep
their supplied case. Pagination uses 1-based `startIndex` (values below 1 are
normalized to 1) and `count` clamped to 0 through 100 (default 20; zero or
negative returns an empty page), with exact `totalResults`. Supplying `sortBy`
or `sortOrder` is rejected `400 invalidValue`; `If-Match` or `If-None-Match` is
rejected `412`.

Supported User attributes: `userName`, `name` (`formatted`, `givenName`,
`middleName`, `familyName`), `displayName`, `active`, `emails` (`value`, `type`,
`primary`), read-only `groups`, `id`, `externalId`, and `meta` (`resourceType`,
`created`, `lastModified`, `location`; no `version`). Enterprise extension
attributes: `department`, `division`, `organization`, `employeeNumber` and
`manager` (`value`, its echoed `$ref` URI of the manager User resource whenever
a manager value is stored, and a resolved `displayName` only when the manager is
an organisation member with a display name of its own (not merely the userName
fallback); `manager.$ref` is also accepted on write).
Group attributes: `displayName`, `members` (`value`, `$ref`, `type`),
`externalId` and `meta`. A group's `meta.lastModified` advances when its
`displayName` changes and when a member is added or removed. Group member
references must be live human users in the target organisation (never
break-glass or service accounts); a new team membership is created with the role
`viewer`.

### SCIM non-goals and supported-subset boundary

Not supported and advertised as such in `ServiceProviderConfig`: bulk
(`/Bulk`), sorting (supplied sorting parameters return `400 invalidValue`), ETag
and conditional requests (`If-Match`/`If-None-Match` return `412`, no
`meta.version`), `/Me`, `POST /.search`, password change, and per-tenant tokens.

The four supported-subset gaps previously recorded for SCIM are closed:
`emails.value` filters every stored SCIM email value, `manager.$ref` is echoed
as the URI of the manager User resource (and accepted on write), mixed-case
write attribute keys are persisted and rendered in canonical attribute-name
case, and the native single-port SPA fallback excludes `/scim` whether SCIM is
enabled or disabled. The surface remains a supported subset, not full RFC 7643
or RFC 7644 coverage; unimplemented RFC 7643 attributes and the non-goals above
stay outside it.

---

## TLS / Connection Security

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `OPENBAO_ADDR` | For OpenBao | – | OpenBao server address (Vault-API compatible). Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_TOKEN` | For OpenBao | – | OpenBao token authentication. Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_ROLE_ID` | For OpenBao | – | OpenBao AppRole role ID. Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_SECRET_ID` | For OpenBao | – | OpenBao AppRole secret ID. Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_MOUNT_POINT` | No | `secret` | KV v2 mount path the OpenBao backend reads and writes under. Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_PATH_PREFIX` | No | `farna-control/secrets` | Path prefix inside the KV mount; a stored key resolves as `<prefix>/<organisation_id>/<key>`. Read directly by `OpenBaoSecretsBackend` |
| `OPENBAO_NAMESPACE` | No | – | Optional base OpenBao namespace (`X-Vault-Namespace`). Read directly by `OpenBaoSecretsBackend` |
| `VAULT_ADDR` | For Vault | – | HashiCorp Vault server address |
| `VAULT_TOKEN` | For Vault | – | Vault authentication token |
| `VAULT_ROLE_ID` | For Vault | – | Vault AppRole role ID |
| `VAULT_SECRET_ID` | For Vault | – | Vault AppRole secret ID |
| `VAULT_MOUNT_POINT` | No | `secret` | KV v2 mount path the Vault backend reads and writes under. Read directly by `VaultSecretsBackend`, not part of the Settings class |
| `VAULT_PATH_PREFIX` | No | `modulo/secrets` | Path prefix inside the KV mount; a stored key resolves as `<prefix>/<key>`. Read directly by `VaultSecretsBackend`, not part of the Settings class |
| `AWS_ACCESS_KEY_ID` | For AWS Secrets Manager | – | AWS access key for the Secrets Manager backend |
| `AWS_SECRET_ACCESS_KEY` | For AWS Secrets Manager | – | AWS secret access key |
| `AWS_REGION` | No | `us-east-1` | AWS region for Secrets Manager |
| `AWS_PROFILE` | No | – | AWS profile name for Secrets Manager |

See [`docs/security/secret-management.md`](./security/secret-management.md) for OpenBao, Vault and AWS Secrets Manager configuration and the OpenBao/Vault licensing note.

Secrets backend selection: `FARNA_CONTROL_SECRETS_BACKEND` (default: `fernet`, options: `fernet`, `openbao`, `vault`, `aws`).

---

## Outbound Egress Guard (SSRF)

Every outbound URL Farna Control is given by a user or an organization is validated
before a request is made: notification webhooks, SSO test connections,
observability and error-forwarder tests, all `base_url`-bearing connectors, and
the OpenAI-compatible model backends. Private, loopback, link-local,
cloud-metadata and CGNAT destinations are refused by default.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SSRF_ALLOW_PRIVATE_RANGES` | No | – | Operator-managed, comma-separated CIDRs to permit as outbound targets, e.g. `127.0.0.0/8,::1/128,10.0.0.0/8`; empty means private/internal targets remain blocked |
| `SSRF_DNS_TIMEOUT` | No | `10` | DNS resolution timeout in seconds; a hung resolver fails closed |
| `SSRF_RESOLVE_TTL` | No | `300` | Seconds before the pinned transport re-resolves a host, so a decommissioned or changed IP self-heals |
| `SSRF_TRUST_PROXY` | No | `false` | Honor `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` in the pinned transport. Only enable when the proxy is the trusted egress boundary: the proxy re-resolves the target server-side, which defeats IP pinning |

Link-local (`169.254.0.0/16`, `fe80::/10`), multicast, IPv6 site-local and the
cloud-metadata ranges are a **non-negotiable floor**: no allowlist entry can
make them reachable.

### Self-hosted targets on localhost

Reaching a service on the host (a local Ollama / vLLM / LM Studio model backend,
or a connector left on its localhost default) requires an explicit opt-in:

```bash
SSRF_ALLOW_PRIVATE_RANGES=127.0.0.0/8,::1/128
```

**Both entries are required.** `localhost` resolves to `127.0.0.1` *and* `::1` on
a dual-stack host, and validation fails closed if any resolved address is
blocked, allowlisting only `127.0.0.0/8` leaves `http://localhost:11434`
unreachable. Alternatively, use a literal `http://127.0.0.1:11434` URL, which
skips DNS resolution entirely and needs only `127.0.0.0/8`.

These connectors ship a localhost default `base_url`, so they need the opt-in
above (or an explicit non-loopback `base_url`) before they will connect:

| Connector | Default `base_url` |
|-----------|--------------------|
| SonarQube | `http://localhost:9000` |
| 1Password Connect | `http://localhost:8080` |
| TeamCity | `http://localhost:8111` |
| Jenkins | `http://localhost:8080` |
| n8n | `http://localhost:5678` |
| Grafana | `http://localhost:3000` |

Without the opt-in, these fail with a `ValueError` naming the blocked address and
the exact variable to set; connector health checks surface the same text as an
unhealthy detail rather than raising.

### Scope

`SSRF_ALLOW_PRIVATE_RANGES` is **cluster-wide**: it is read by every validation
call site. Allowlisting loopback for a local model backend also permits a
tenant-supplied connector `base_url` to target loopback on the same deployment.
Grant the narrowest CIDRs that work, and prefer a dedicated deployment when
untrusted tenants share a cluster with localhost services. Model-backend save
validation rejects private literal targets unless this operator policy allows
them; hostname resolution is intentionally deferred to the runtime pinned
transport, which applies the same policy immediately before connecting. Connector
`allowed_hosts` remains a separate hostname restriction and does not authorise
private IP ranges.

---

## Health Checks

Per-check timeout limits for `/healthz/ready` dependency probes. The global
value (`FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS`) applies to every check unless a
per-check override is set to a positive value.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS` | No | `5` | Global timeout for each readiness dependency check (seconds) |
| `FARNA_CONTROL_HEALTH_DB_TIMEOUT_SECONDS` | No | `0` | Database check timeout; `0` = use global |
| `FARNA_CONTROL_HEALTH_REDIS_TIMEOUT_SECONDS` | No | `0` | Redis check timeout; `0` = use global |
| `FARNA_CONTROL_HEALTH_CHECKPOINTER_TIMEOUT_SECONDS` | No | `0` | Checkpointer schema check timeout; `0` = use global |
| `FARNA_CONTROL_HEALTH_MIGRATIONS_TIMEOUT_SECONDS` | No | `0` | Alembic migration check timeout; `0` = use global |
| `FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS` | No | `1` | Database-hygiene check timeout (seconds); `0` = use global |
| `FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES` | No | `10000` | Database-hygiene: absolute dead-tuple floor - a table's dead-tuple ratio is only acted on once it carries at least this many dead rows (minimum `0`; `0` considers every table, including zero-size relations) |
| `FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO` | No | `0.60` | Database-hygiene: worst-table dead-tuple ratio at/above which a table over the floor grades `degraded` (`0`–`1`) |

A check that exceeds its limit reports `degraded` (redis/checkpointer/migrations) or
`unavailable` (database) with a "timed out after Ns" detail message instead of blocking
readiness indefinitely.

The database-hygiene probe is the exception to that wording (FAR-1510). When it does not
complete within `FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS` it reports `degraded` with the
detail "database-hygiene probe did not complete within Ns (likely an event-loop stall; see
event_loop_lag) – hygiene not measured", and that result is ADVISORY: it stays visible in
the readiness body but is excluded from the aggregate gate, so on its own it neither flips
`/healthz/ready` to `degraded` nor fires the `health_readiness_alert` email. Nothing was
measured, so there is no hygiene verdict to act on – the stall itself is what the advisory
`event_loop_lag` check reports.

The database-hygiene sub-check's two thresholds (`FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES`,
`FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO`) are grading settings, not timeouts: the check
reports the worst table from `pg_stat_user_tables` plus this database's freeze age
against `autovacuum_freeze_max_age`, and grades `degraded` (never `unavailable`, so it
never 503s readiness on its own) when either threshold is breached. A completed reading
that grades `degraded` DOES gate the aggregate – only a probe that never finished is
advisory.

### Deploy-run correlation

When the migrations check reports repo-vs-DB divergence, its detail links the most recent
run of the configured deploy workflow so an operator can jump straight to it. The lookup
is best-effort and never gates readiness: it is skipped when no `GITHUB_TOKEN` /
`GITHUB_REVIEWBOT_PAT` is set or when `FARNA_CONTROL_DEPLOY_RUN_REPO` is empty.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_DEPLOY_RUN_REPO` | No | `farnalabs/farna-control` | `owner/repo` whose deploy workflow run is linked; empty disables the lookup |
| `FARNA_CONTROL_DEPLOY_RUN_WORKFLOW` | No | `deploy.yml` | Workflow file name (or numeric id) whose latest run is linked |
| `FARNA_CONTROL_DEPLOY_RUN_API_BASE` | No | `https://api.github.com` | GitHub API base URL; a GitHub Enterprise Server deployment sets `https://<host>/api/v3` |

---

## Migration CLI

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_ADMIN_SECRET` | For CLI | – | Shared secret for `farna-control migrate` CLI tool. `FARNA_CONTROL_ADMIN_SECRET` is the only spelling read; there is no legacy alias. |
| `FARNA_CONTROL_ADMIN_TOKEN` | For CLI | – | Admin JWT for `farna-control migrate` CLI tool |

---

## Break-glass Admin Recovery

Operator-controlled emergency admin recovery for orgs whose only admin is
locked out (see
`docs/operations/break-glass-admin-recovery-runbook.md`). The CLI connects to
the database as the dedicated `farna_control_breakglass` role via
`FARNA_CONTROL_BREAK_GLASS_DATABASE_URL` – never the application `DATABASE_URL`.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FARNA_CONTROL_BREAK_GLASS_ENABLED` | No | from secret presence | Enable CLI `activate` + login-hook consumption. Deactivate/force/status stay operable while secrets + URL are present even when false |
| `FARNA_CONTROL_BREAK_GLASS_SECRET` | Yes (when ENABLED) | – | Primary operator secret; must differ from `_STANDBY_SECRET`, minimum length |
| `FARNA_CONTROL_BREAK_GLASS_STANDBY_SECRET` | Yes (when ENABLED) | – | Standby operator secret for rotation |
| `FARNA_CONTROL_BREAK_GLASS_TTL_MINUTES` | No | `1440` | Default credential TTL in minutes (min 1, ≤ `FARNA_CONTROL_BREAK_GLASS_MAX_TTL_MINUTES`) |
| `FARNA_CONTROL_BREAK_GLASS_MAX_TTL_MINUTES` | No | `4320` | Hard TTL cap (72h) |
| `FARNA_CONTROL_BREAK_GLASS_DATABASE_URL` | Yes (when ENABLED) | – | Dedicated `farna_control_breakglass` role connection string (BYPASSRLS; never the app `DATABASE_URL`) |
| `FARNA_CONTROL_BREAK_GLASS_BOOT_FAILURE_MODE` | No | `warn` | `warn` or `fail` for URL/secret-presence checks; the allow-list/role assertions are FATAL in both modes |

Operational procedure: `docs/operations/break-glass-admin-recovery-runbook.md`.

---

## Native Windows launcher environment passthrough

The native Windows launcher (`build_clean_environment` in the Windows C
launcher source) builds the Python child environment instead of inheriting the
launching process's environment. Alongside its fixed Windows identity/service
allowlist and bundle bindings, it forwards this explicit operator-safe set of
`FARNA_CONTROL_*` settings from the launching process when present (a value
unset or empty keeps the Settings default):

- Logging and diagnostics: `FARNA_CONTROL_LOG_LEVEL`,
  `FARNA_CONTROL_SLOW_CALLBACK_WARN_MS`, `FARNA_CONTROL_ENV`
- Readiness health timeouts and hygiene grading:
  `FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_REDIS_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_CHECKPOINTER_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_MIGRATIONS_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO`
- Token/session and stream timeouts: `FARNA_CONTROL_WS_TOKEN_TTL_SECONDS`,
  `FARNA_CONTROL_ACCESS_TOKEN_MINUTES`,
  `FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS`,
  `FARNA_CONTROL_SSE_ZOMBIE_TIMEOUT_SECONDS`
- Auth throttling: `FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED`,
  `FARNA_CONTROL_AUTH_MAX_ATTEMPTS`, `FARNA_CONTROL_AUTH_WINDOW_SECONDS`
- Observability: `FARNA_CONTROL_TELEMETRY_ENABLED`,
  `FARNA_CONTROL_OTLP_TRACES_ENDPOINT`, `FARNA_CONTROL_OTEL_SERVICE_NAME`

Every other inherited variable is dropped: the clean environment is intentional
(interpreter/certificate controls and all credentials/secrets are never
forwarded, and `FARNA_CONTROL_FIRST_RUN_SETUP` comes from `config.env`). See
`deploy/windows/BUNDLE-BUILD.md` for the full allowlist and its contract tests.

---

## Full Example (.env)

```env
# Required
DATABASE_URL=postgresql+asyncpg://farna_control:farna_control@localhost:5434/farna_control
SECRET_KEY=<random-64-char-string>
FERNET_KEY=<random-44-char-base64>

# Server
FARNA_CONTROL_PUBLIC_URL=https://farna-control.example.com
CORS_ORIGINS=https://app.farna-control.example.com,https://admin.farna-control.example.com
CORS_MAX_AGE=3600
FARNA_CONTROL_LOG_LEVEL=INFO

# Redis (required for run dispatch and cron firing)
REDIS_URL=redis://redis:6379/0

# Observability (optional)
FARNA_CONTROL_TELEMETRY_ENABLED=false
```

---

## Cross-Reference

| Topic | Document |
|-------|----------|
| System requirements | [`docs/system-requirements.md`](./system-requirements.md) |
| Deployment guide | [`docs/deployment.md`](./deployment.md) |
| Deployment security | [`docs/deployment-security.md`](./deployment-security.md) |
| Secret management | [`docs/security/secret-management.md`](./security/secret-management.md) |
| Backup & restore | [`docs/operations/backup.md`](./operations/backup.md) |
| Startup troubleshooting | [`docs/troubleshooting.md`](./troubleshooting.md) §1 |
