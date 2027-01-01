# Farna Control

<p align="center">
  <img src="docs/assets/farna-control-lockup-card-light.svg" width="360" alt="Farna Control logo">
</p>

<p align="center">
  <a href="https://github.com/farnalabs/farna-control/actions"><img src="https://img.shields.io/github/actions/workflow/status/farnalabs/farna-control/ci.yml?branch=main&amp;label=CI&amp;logo=github" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-BSL%201.1-blue" alt="License"/></a>
  <a href="https://farna.dev/control/docs"><img src="https://img.shields.io/badge/docs-farna.dev-blue" alt="Docs"/></a>
  <a href="https://farna.dev/control/"><img src="https://img.shields.io/badge/website-farna.dev-blue" alt="Website"/></a>
  <a href="https://control.farna.dev"><img src="https://img.shields.io/badge/app-control.farna.dev-blue" alt="App"/></a>
</p>

<p align="center">
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=coverage" alt="Coverage"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=alert_status" alt="Quality Gate"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=software_quality_reliability_issues" alt="Reliability Issues"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=software_quality_security_issues" alt="Security Issues"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=code_smells" alt="Code Smells"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=sqale_rating" alt="Maintainability"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=reliability_rating" alt="Reliability"/></a>
  <a href="https://sonarcloud.io/dashboard?id=farnalabs_farna-control"><img src="https://sonarcloud.io/api/project_badges/measure?project=farnalabs_farna-control&amp;metric=security_rating" alt="Security"/></a>
</p>

<p align="center">
  <img src="docs/assets/dashboard-screenshot.png" width="960" alt="Farna Control dashboard showing pipelines, runs, and spend overview"/>
</p>

> [!WARNING]
> **Alpha software (pre-1.0).** Farna Control is in alpha and under active
> development. Dependable today: PostgreSQL 16, 17 or 18 as the only supported
> runtime database, an immutable run snapshot, an append-only hash-chained audit
> log, and self-hosted with no telemetry by default. Still changing: the HTTP API
> (no stability contract yet), database migrations, configuration keys and
> deployment procedures. Keep current backups.

## Table of Contents
- [What it is](#what-it-is)
- [Core concepts](#core-concepts)
  - [How this works with existing agents in practice](#how-this-works-with-existing-agents-in-practice)
- [Key features](#key-features)
- [Quick start](#quick-start)
- [Documentation](#documentation)
- [Architecture](#architecture)
- [Development and testing](#development-and-testing)
- [Assurance](#assurance)
- [Contributing](#contributing)
- [Security](#security)
- [License](#license)

## What it is

[Farna Control](https://farna.dev/control/) is a Delivery Governance Platform you run on your own infrastructure. It records, evaluates, controls, and improves the automated work in your software delivery lifecycle: code, dependencies and licensing, security, release, documentation, evidence, and remediation. Execution, approvals, audit data, and credentials stay under your control.

Every governed workflow follows one loop. Record what the automated work did. Evaluate the result and its evidence. Apply gates and human decisions. Use the results to improve the system. Issue to pull request is one workflow in that system, not the whole product.

Today you wire your AI agents into your tools as a visual pipeline. Every run is audited and budgeted, and can pause at a gate for a human decision, so AI-assisted delivery becomes repeatable and auditable rather than a one-off experiment.

The detailed product intent and delivery status live in the product roadmap.
Items described there may be planned or partially delivered; check the relevant
documentation and tests before relying on a capability.

## Core concepts

**Pipelines.** Farna Control is a visual, composable pipeline of atomic AI
agents: agent, manual, and approval (human-in-the-loop gate) nodes, with
conditional routing and parallel fan-out. It automates work between your
existing tools. Runs are executed, evaluated, and audited.

**Bring your own agent runtime.** Agents run in an agentic sandbox platform of
your choice (for example E2B, a cloud sandbox platform for AI agents, or local
Docker). Farna Control dispatches work to the sandbox, collects the structured
output, and owns the governance around it: auth, audit, cost tracking, and
evaluation gates.

**Schemas everywhere.** Each stage you configure can declare typed JSON
Schemas for its input and output. Schemas define the contracts between
stages, can be inferred from your connected tools, are checked at run time
where set, and migrate between versions.

**Everything is versioned.** Pipelines are snapshotted at run time, schemas and
agent prompts are versioned, and every action is written to an audit trail, so
you can see exactly what ran and with what inputs.

**Triggers and approvals.** Manual, webhook, and scheduled triggers start
runs; approval nodes pause a run at a gate until a human approves or rejects
it.

### How this works with existing agents in practice

Farna Control connects to existing agents without requiring any agent rewrite:

- **No agent rewrites:** You do not import our SDK or wrap your agents in our framework classes.
- **Two execution shapes:**
  1. **Container or CLI execution (Docker, Kubernetes pod, E2B sandbox):** Farna Control provisions the environment, passes parameters/context via CLI args or environment variables, runs the command, and monitors stdout, exit code, and output artifacts.
  2. **CI/CD dispatch (GitHub Actions, GitLab CI, CircleCI, webhooks):** Farna Control triggers the existing job, passes the payload, and waits for completion.
- **Standard unix I/O contract:** Inputs in via CLI arguments, environment variables, or JSON payload; output out via exit code (0 = success) and structured output / artifacts (diff, PR, or JSON). If an agent can run in a terminal or a CI pipeline, Farna Control can govern it.

## Key features

- A visual pipeline editor and reusable pipeline templates
- Agent, manual, and approval nodes, with conditional routing and parallel fan-out
- Run history, evaluation, cost controls, and observability integrations
- Role-based access controls, audit trails, single sign-on (SSO), and feature licensing
- Extensible model backends, connectors, Model Context Protocol (MCP) tools, and runtime providers
- PostgreSQL 16, 17 or 18 as the supported runtime and production database; SQLite is used only by the automated test suite

## Quick start

The shortest local evaluation uses Docker Desktop and Docker Compose.

macOS and Linux:

```bash
git clone https://github.com/farnalabs/farna-control.git
cd farna-control
# Generate the credential-encryption key ONCE, before the first start.
printf 'FERNET_KEY=%s\n' "$(openssl rand -base64 32)" > .env
docker compose up -d
```

<details>
<summary>Windows (PowerShell)</summary>

```powershell
git clone https://github.com/farnalabs/farna-control.git
cd farna-control
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# write FERNET_KEY=<the value> to .env at the repo root
docker compose up -d
```

</details>

`FERNET_KEY` encrypts every stored credential (model backends, connectors). It
must be a real Fernet key, url-safe base64 of exactly 32 bytes, so it can
never be a fixed value in the Compose file. Compose refuses to start without
it and prints the generation command, rather than starting a stack that boots,
lets you sign in, and then fails the first time you save a credential.

Keep `.env`: it is gitignored, and a different key on a later start makes the
credentials already stored in the database unreadable.

The first run builds the backend and frontend images, and that build is the slow
part of a cold start. On the host recorded in
[docs/compose-cold-build-performance.md](docs/compose-cold-build-performance.md),
building the backend image with no image layer cached took 2024 s (about 34
minutes); with the image layers already cached, `docker compose up -d --build`
reached a ready stack in 308.8 s. Budget for the build on a first run.

The stack runs the code baked into the image. To live-edit backend code without
rebuilding, add the dev override (see
[docs/dev-setup.md](docs/dev-setup.md#running-the-containerised-stack-and-live-editing)):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

After the services become healthy, open <http://localhost:5173> and sign in
with the local demo credentials `admin` / `admin`. These credentials and the
Compose secrets are for local evaluation only.

To prove the stack can actually store a credential and initialize the
checkpointer, the two things a healthy-looking stack can still be broken at,
run the smoke check:

```bash
./scripts/smoke-compose.sh
```

The Compose stack includes PostgreSQL and Redis. Redis is required for pipeline
execution and scheduled triggers: it is started automatically by
`docker compose up -d`.

For a development setup with the API and frontend running outside containers,
follow the [quick-start guide](docs/quickstart.md). The full setup requires
Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js 20+, and Docker Desktop.

**Next steps.** The [quick-start guide](docs/quickstart.md) covers local setup
and login. To run a first pipeline you will need to:

- connect a model backend,
- bring an agentic sandbox platform (for example E2B) or use a local runtime,
- define the schemas for your stages,
- trigger a run.

The [configuration reference](docs/configuration-reference.md) documents the
server-side environment variables, and [agent-config.md](docs/agent-config.md)
covers pipeline graph and node configuration.

## Native install (macOS and Linux)

The native single-install path is for workstation and evaluation use.

On macOS, signed and notarized `.dmg` artifacts are published by release when
available. The current release ships both an Apple Silicon (`macos-arm64`) and
an Intel (`macos-x86_64`) artifact. Rosetta is not required for the published
Apple Silicon artifact. For any given release, the release assets are the
authority on which platforms it covers.

macOS is also installable from the Homebrew cask: `brew install --cask farnalabs/tap/farna-control`.

The first launch shows a macOS permission prompt because Homebrew quarantines
the download, and the app does not run until you click Open. Homebrew normally
carries that approval across `brew upgrade --cask`, so the prompt does not
reappear; if it cannot carry the approval, it warns during the upgrade and macOS
may ask again.

On Linux, use the published `scripts/install.sh` bundle path.

Check the public [installation
documentation](https://farna.dev/control/docs/installation) and the release assets for
current platform availability, requirements, and installation steps.

Docker Compose remains the supported path for a single self-hosted server and
for evaluation. For a Kubernetes cluster, use the [Helm chart](#kubernetes-helm).
Start with the [system requirements](docs/system-requirements.md), then
follow the [deployment guide](docs/deployment.md). A native Windows installer is
coming. Until it ships, use Docker Desktop on Windows; see the installation
documentation for current availability.

## Kubernetes (Helm)

The Helm chart at `deploy/helm/farna-control` deploys the API, background
workers and web application to a Kubernetes cluster (Kubernetes 1.25+, Helm
3.10+), against an external PostgreSQL 16 database; the chart expects a
PostgreSQL superuser admin role (CREATEROLE + CREATEDB alone is insufficient)
and creates the app and system roles on startup.
Install it by following the
[chart README](deploy/helm/farna-control/README.md). Validated end to end on an
EKS cluster on 2026-11-26 (chart and app version 0.3.330). The pre-install and
pre-upgrade migration Job takes a verified pre-upgrade database snapshot on a
separate retained PVC (`migration.snapshot.*`, default `<fullname>-snapshots`)
before Alembic when a migration is pending, and skips the dump for a pristine
database. Recovery is controller-managed: stop the release's writers, restore
that snapshot with a one-off `farna-control restore` pod, then run `helm
rollback`; `helm rollback` reverts Kubernetes objects only and never restores
data. The chart README carries the
[recovery procedure](deploy/helm/farna-control/README.md#recovering-from-a-failed-migration-kubernetes)
and its limits, and the kind restore rehearsal is recorded in
[Validation Status](deploy/helm/farna-control/README.md#validation-status).

## Documentation

- [Quick start](docs/quickstart.md)
- [Architecture](docs/architecture.md)
- [Configuration reference](docs/configuration-reference.md)
- [Agent configuration](docs/agent-config.md)
- [Deployment guide](docs/deployment.md)
- [Continuity and escrow](docs/continuity-and-escrow.md)
- [System requirements](docs/system-requirements.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Get support](docs/support.md)
- [Upgrade process](docs/upgrade-process.md)
- [API versioning](docs/api-versioning.md)

## Architecture

| Area | Technology |
|---|---|
| API | Python 3.12, FastAPI, SQLAlchemy, Alembic |
| Agent orchestration | LangGraph and provider-specific LangChain packages |
| Web application | Vue 3, TypeScript, Pinia, Vite |
| Data services | PostgreSQL 16 and Redis 8 |
| Local deployment | Docker Compose |
| Kubernetes deployment | Helm chart (`deploy/helm/farna-control`) |
| Quality tooling | pytest, Vitest, Ruff, mypy, ESLint, Semgrep, Bandit |

## Development and testing

Install and check each application from its own directory:

```bash
cd backend
uv sync --frozen
uv run pytest tests/unit tests/architecture
uv run ruff check .

cd ../frontend
pnpm install --frozen-lockfile
pnpm run lint
pnpm run type-check
pnpm run test:unit
```

The repository also contains integration, multi-database, browser, security,
and container suites. Some require local services or deployment credentials
and therefore do not run on every pull request. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the current test suite inventory and
prerequisites.

## Assurance

Each property below is checked mechanically in CI.

- **Run lifecycle.** A test imports the production transition table and explores every
  reachable configuration of a finite model, so the properties hold over every reachable
  configuration, not a sample: concurrent runs stay within pipeline capacity, a
  human-review gate is claimed at most once, no terminal run holds an open gate, and every
  reachable configuration can still make forward progress to completion. A transition
  added without a matching model effect fails the test. See the
  [run-lifecycle model](docs/architecture/run-lifecycle-model.md).
- **Evidence pack.** A signed canonical manifest pins the SHA-256 and size of every
  exported file, so any change to the exported bytes fails verification. Property-based
  tests feed malformed and hostile packs and assert the verifier reports the failing check
  instead of raising.
- **Tenant isolation.** PostgreSQL row-level security is the production boundary. An
  architecture test derives every organisation-scoped model and repository write path from
  the live code and fails when a new model or write path omits the tenant scope; a property
  test checks the filter over every organisation-scoped model in the registry. On the
  non-PostgreSQL test backend, the ORM tenant filter provides the scoping.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request. Farna
Control is alpha software, so focused changes with tests and documentation are
easiest to review. Use GitHub issues for reproducible bugs and scoped feature
proposals.

## Security

Do not report vulnerabilities in a public issue. Use GitHub's private **Report a vulnerability** flow or email `security@farna.dev` with reproduction details. See [SECURITY.md](SECURITY.md).

## License

Farna Control is licensed under the [Business Source License 1.1](LICENSE).
Production use of Farna Control is permitted, including personal, internal and
commercial use, for Farna Control itself and for any modified version or
derivative work you create, except offering Farna Control or such a version to
third parties as a paid hosted or managed service that provides substantially
the same functionality as Farna Control. Each release converts to the Apache
License 2.0 on its stated Change Date, three years after release.
