# Farna Control

Product-specific agent guidance for the `farnalabs/farna-control` repository.

## What this repo is

Self-hosted Agentic Delivery Governance for agentic SDLC pipelines. Backend:
Python 3.12 FastAPI. Frontend: Vue 3 + Vite SPA on the PrimeVue component
library. Runs on Postgres + Redis.
Product requirements and behaviour spec live in `docs/` and the product map
`frontend/src/manifest.yaml` (ADR 008). The PRD is retired.

## Repository structure

```
farna-control/
  backend/                   # Python 3.12, uv, FastAPI
    src/farna/
      api/                   # FastAPI routes, WebSocket, MCP server
      core/                  # pipeline_engine, schema_registry, trigger_engine, hitl_manager, ...
      db/                    # SQLAlchemy models, Alembic migrations, rls.py, models/
      connectors/            # ConnectorType ABC + connectors/{filesystem,github}
      model_backends/        # BaseChatModel ABC + {anthropic,openai,stub}
      auth/                  # JWT, Basic Auth, API key validation
      otel_bridge/           # LangGraph -> OTel callback handler
    tests/unit/              # No DB, StubModelBackend, fast
    tests/integration/       # Testcontainers Postgres, real migrations
    tests/bdd/               # pytest-bdd steps + Gherkin features
  frontend/                  # Vue 3 (Composition API), Vite, Pinia, pnpm
    src/{stores,components,views,composables}
    src/manifest.yaml        # product map (ADR 008)
    tests/e2e/               # Playwright
  docs/                      # architecture.md, core-principles.md, security/ (ADRs moved out — see below)
  scripts/                   # dev helper scripts
  deploy/                    # Fly/Caddy/nginx/supervisor configs; deploy/compose/ + deploy/docker/ hold non-default compose files and Dockerfiles
  configs/                   # grafana dashboards, otel-collector config
  .semgrep/                  # custom lint rules (rls, credentials, jinja2, yaml, asyncdb)
  .github/workflows/         # CI, Deploy, merge-queue (autonomous PR lifecycle)
```

## Where to look first

- **Product requirements / behaviour:** `docs/architecture.md`, `docs/core-principles.md`
- **Architecture decisions:** ADRs (migrated out of this repo 2026-09-02, FAR-434; previously in `docs/adr/`)
- **Product map:** `frontend/src/manifest.yaml`

## Working-directory rules (non-negotiable)

- **All Python tooling** (`uv run pytest` / `mypy` / `ruff`) runs from `backend/` - never the repo root.
- **All Node tooling** (`pnpm run lint` / `test:unit` / `vue-tsc`) runs from `frontend/` - never the repo root.
- Reproduce the exact command and working directory CI uses when diagnosing a failure - do not add or drop flags.

## Changed-lines coverage gate (before every backend PR)

CI's merge train enforces 98% line and 98% branch coverage on changed production lines. Measure it locally before opening the PR - from the repo root after `uv sync --frozen` in `backend/`:

```
python3 scripts/check_changed_coverage.py
```

Full mode runs `tests/unit` with branch coverage and then the same `scripts/run_coverage_gate.py` CI uses, so exit 0 means the gate would pass. Fast iteration check: `--modules core/license --tests tests/unit/core/test_license.py` (only the selected tests run; unselected changed files are unmeasured). Never lower the gate or add `# pragma: no cover`; add tests for the reported uncovered lines or branches.
