# Deployment Journeys – Three Paths to Running Farna Control

Farna Control supports three distinct deployment scenarios. Every user starts on one
path and can graduate to the next as their needs grow – all three use the same
codebase, same Docker images, same RuntimeProvider ABC.

---

## 1. Entirely Local – Dev & Solo Evaluation

**Who it's for:** solo developers, evaluation, local testing before staging.

**Goal:** minimal friction, no cloud services, works offline.

### Options

| Approach | What you need | How to run | RuntimeProvider |
|---|---|---|---|
| Docker Compose (recommended) | Docker Desktop | `docker compose -f docker-compose.local.yml up -d` then `uv run uvicorn ...` | `LocalRuntimeProvider` (default, max 2 concurrent agents) |
| Native install (Linux) | Linux workstation, no Docker | `scripts/install.sh` (or on Ubuntu 22.04/24.04 `sudo apt install farna-control`) then `farna-control start` - see [system-requirements.md](./system-requirements.md#native-single-install-bundle-linux) | `LocalRuntimeProvider` (default, max 2 concurrent agents) |
| Full stack with Docker | Docker Compose | `docker compose -f docker-compose.local.yml --profile observability up -d` | `LocalRuntimeProvider` |

Every option runs on PostgreSQL, the only supported runtime database engine; the
tested server versions are 16, 17 and 18, and the bundled stacks ship PostgreSQL
16. SQLite
is used only by the automated test suite and is not a deployment backend. Redis
is still required: start Redis and the SAQ workers (two `saq-runs` workers by
default plus the system worker) before running pipelines or
cron and polling triggers; the API refuses to boot when `REDIS_URL` is empty.

Both compose rows need a valid `FERNET_KEY` in `.env` at the repo root before
the first `up` – compose refuses to start without one (FAR-2181):
`printf 'FERNET_KEY=%s\n' "$(uv run --with cryptography --no-project python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")" > .env`.

For a full walkthrough, see `docs/quickstart.md`.

### Limits
- `LocalRuntimeProvider` executes every command through the OS process sandbox (MXC); not a VM boundary (the host kernel is shared). The native bundle ships the MXC executor, and the Linux host must provide `bwrap` (bubblewrap 0.5.0+) with unprivileged user namespaces; a container deployment must supply `bwrap` and `FARNA_CONTROL_MXC_EXECUTOR` (or an executor on `PATH`). There is no unsandboxed fallback
- Concurrency capped at `FARNA_CONTROL_MAX_LOCAL_CONCURRENCY` (default 2, split across the two default `saq-runs` workers)
- No horizontal scaling (single machine; the native launcher runs two `saq-runs` workers and one `saq-system` worker)

### When to outgrow this
You want to share the instance with a team, deploy it somewhere always-on,
or run more than 2 agents in parallel.

---

## 2. New Cloud Deployment – No Existing Infrastructure

**Who it's for:** solo devs or small teams who want a production-like instance
without managing servers or databases.

**Goal:** one service, minimal setup, gets you live in minutes.

### The pattern

```
┌──────────────────────────────────────────────────┐
│  Fly.io / Railway                                │
│                                                  │
│  ┌──────────┐  ┌──────────┐  ┌─────────────────┐ │
│  │ Postgres │  │  Redis   │  │ Farna Control   │ │
│  │(managed) │  │(managed) │  │ App (Docker)    │ │
│  └──────────┘  └──────────┘  └────────┬────────┘ │
│                                       │          │
│                  LocalRuntimeProvider │(MXC)     │
│                   max_concurrency = 2 │          │
└───────────────────────────────────────┴──────────┘
```

### Option A: Fly.io (recommended)

```bash
# One-time
fly launch --image ghcr.io/farnalabs/farna-control
fly postgres create --name modulo-db
fly redis create --name modulo-redis
fly secrets set \
  SECRET_KEY="$(openssl rand -base64 32)" \
  FERNET_KEY="$(python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")" \
  DATABASE_URL="postgresql+asyncpg://..." \
  REDIS_URL="redis://..." \
  FARNA_CONTROL_PUBLIC_URL="https://control.farna.dev" \
  FARNA_CONTROL_USERS="admin:your-password"
fly deploy
```

`SECRET_KEY` needs 32+ random bytes. `FERNET_KEY` must decode to exactly 32
bytes: generate it with `Fernet` itself as above, or with
`openssl rand -base64 32`. Both work, including the `+` and `/` that the
standard base64 alphabet can produce: Farna Control canonicalises any key that
decodes to 32 bytes into urlsafe base64 before constructing a `Fernet`, so a
standard-alphabet key keeps working after the strict validation in
`cryptography` 51 (the version this repo locks, 51.0.1). A hex key does not
work: `openssl rand -hex 32` decodes to 48 bytes and Fernet refuses it. Because
the startup check only enforces length, such a key passes it and the stack still
boots, but the checkpointer init fails and `/healthz/ready` reports the
checkpointer degraded. The hard failure then recurs on the first credential
write.

The production `fly.toml` is at the repository root; `deploy/fly/` holds `fly.staging.toml` plus the bootstrap and entrypoint scripts. The `fly launch --image ghcr.io/farnalabs/farna-control` example uses the all-in-one image (`deploy/supervisor/entrypoint.sh`), which applies the same backup acknowledgement gate when `FARNA_CONTROL_SNAPSHOT_DIR` is unset; Fly's managed deployment runs the `[release]` gate described in the upgrade runbook.

### Option B: Railway

Same pattern – Docker image + managed Postgres + Redis via Railway's dashboard.
Set the same env vars in the Railway dashboard.

Two images are published: the all-in-one image (`ghcr.io/farnalabs/farna-control`,
entrypoint `deploy/supervisor/entrypoint.sh`) and the backend image
(`ghcr.io/farnalabs/farna-control/backend`, entrypoint `backend/entrypoint.sh`).
A schema-changing deploy on `backend/entrypoint.sh` with
`FARNA_CONTROL_SNAPSHOT_DIR` unset requires a fresh
`FARNA_CONTROL_UPGRADE_BACKUP_ACK` (bound to the target release and to a backup
taken within the last 24 hours) before it migrates (see the upgrade runbook).
A provider-managed backup is a valid recovery point (Fly Postgres WAL backups
listed by `fly postgres backup list`, Fly Managed Postgres, Railway Postgres);
record the newest DONE backup's id as the backup reference and its completion
time in UTC as `backed_up_at`. The all-in-one supervisor entrypoint applies the
same gate when the snapshot directory is unset. Compose production sets
`FARNA_CONTROL_SNAPSHOT_DIR` and takes the automatic snapshot.

### How agents run

By default, agents run via `LocalRuntimeProvider` on the app host, capped at
2 concurrent with no scaling. `LocalRuntimeProvider` executes each command
through the OS process sandbox (MXC; not a VM boundary) and fails closed when
its executor or bubblewrap is missing: the native bundle ships the executor,
but the host still needs `bwrap` (bubblewrap 0.5.0+) with unprivileged user
namespaces, and the Fly/Railway container image ships neither — supply
`bwrap` and `FARNA_CONTROL_MXC_EXECUTOR` (or an executor on `PATH`), or use the
Docker runner overlay or E2B for sandboxed agents.

**To add sandboxed agents:** set `FARNA_CONTROL_E2B_API_KEY` as an env var and restart.
The `RuntimeProviderHub` auto-detects the key and makes E2B available for
profiles that request it. Existing pipelines continue to work unchanged –
the ABC (abstract base class) hides the backend.

### Limits

| Resource | Free tier | Paid tier |
|---|---|---|
| Postgres | 1 GB (Fly downsize) | Scale as needed |
| Redis | 30 MB (Upstash free) | Scale as needed |
| Concurrency | 2 local sandboxed agents (executor + bwrap required) | 2 local sandboxed agents + N E2B sandboxes |
| Uptime | Always-on | Always-on |

### When to outgrow this
You need more than 2 concurrent agents, stronger isolation (a container or VM
boundary), or want to deploy on your own infrastructure (Docker Compose / VM).

---

## 3. Existing Infrastructure – Integrate With What You Have

**Who it's for:** teams that run their own infrastructure (Docker Compose,
Podman, VMs), have a VPC (Virtual Private Cloud), use AWS/GCP, have compliance requirements (SOC 2,
data residency, air-gapped).

**Goal:** deploy Farna Control into existing infra with maximum control.

### The pattern

```
┌──────────┐  ┌──────────┐  ┌───────────────────────┐
│Postgres  │  │  Redis   │  │ Farna Control Backend │
│(existing)│  │(existing)│  │  (Docker/Podman)      │
└──────────┘  └──────────┘  └───────────┬───────────┘
                                        │
                                        ▼
                            ┌──────────────────────┐
                            │    E2B Runtime       │
                            │    (sandboxed)       │
                            └──────────────────────┘
```

### Deployment options

| Approach | Docs | RuntimeProvider |
|---|---|---|
| Docker Compose (prod) | `docs/deployment.md` | Local or E2B |
| Raw Docker | `docker compose up` with prod config | Local or E2B |

### RuntimeProvider options for this tier

| Provider | When to use | Concurrency | Isolation |
|---|---|---|---|
| `LocalRuntimeProvider` | Default; single-host | Capped (default 2) | OS process sandbox (MXC) when an executor and `bwrap` + unprivileged user namespaces are available (fails closed otherwise); not a VM boundary |
| `E2BRuntimeProvider` | Add sandboxed execution with E2B | Unlimited (E2B's capacity) | Full sandbox |
| `DockerRuntimeProvider` | Run each agent in a separate container | Host capacity | Container-level |
| `KubernetesRuntimeProvider` | Run each agent in a long-lived pod on your own Kubernetes cluster | Cluster capacity | Container-level (pod) |

All providers share the same `RuntimeProvider` ABC. Switching between them
is a config change, not a code change.

### Team features already available

These are not future plans – they are built and tested today:

- **SSO (single sign-on)**: OIDC (Google, GitHub, Okta, any IdP) + SAML 2.0
- **Team RBAC (role-based access control)**: team-scoped resources, operator/runner/viewer roles,
  privilege cap at org role
- **Audit**: append-only audit log with cryptographic chaining,
  auditor viewer UI, JSONL/CSV export
- **Spend limits**: per-org and per-team run and token budgets
- **License enforcement**: Ed25519-signed license keys with feature gates
- **Checkpoint encryption**: Fernet-encrypted agent state at rest
- **Tenant isolation**: Row-Level Security on Postgres, organisation_id
  on all tables including LangGraph checkpoints
- **Observability**: OpenTelemetry-native, pre-built Grafana dashboards
- **Backup/DR**: `farna-control backup` / `farna-control restore` CLI, full DR procedure
- **Secrets backends**: Fernet (default), OpenBao, Vault, AWS Secrets Manager

### When you need a hosted SaaS (modulo-cloud)

A hosted SaaS wrapping Farna Control core, adding multi-org billing, subdomain
routing. Only needed if/when
you want to offer Farna Control as a service to external teams.

---

## Journey Map

```
                        ┌──────────────────────┐
                        │  Local Development    │
                        │  (Docker Compose /    │
                        │   native install)     │
                        │  ~2 concurrent agents │
                        └──────────┬───────────┘
                                   │
                                   ▼
                        ┌──────────────────────┐
                        │  Cloud – New Infra    │
                        │  (Fly.io / Railway)   │
                        │  ~2 local agents     │
                        │  + opt-in E2B for     │
                        │  sandboxed scaling    │
                        └──────────┬───────────┘
                                   │
                                   ▼
                        ┌──────────────────────┐
                        │  Existing Infra       │
                        │  (Docker Compose/VPC) │
                        │  Any RuntimeProvider  │
                        │  Full team           │
                        └──────────────────────┘
```

Every user starts at the top. Most will be well served by the middle tier
(Fly.io + optional E2B). Only regulated enterprises with existing infra
need the bottom tier. The code and config are identical across all three.

### Supporting resources

- [System Requirements](./system-requirements.md) – minimum resources, supported databases
- [Configuration Reference](./configuration-reference.md) – all environment variables
- [Upgrade Process](./upgrade-process.md) – upgrading existing deployments
- [Public Launch Checklist](./public-launch-checklist.md) – production readiness verification
