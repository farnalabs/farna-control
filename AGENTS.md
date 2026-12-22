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

CI's merge train enforces 98% line and 98% branch coverage on changed production lines. Lead with the fast local check (only the selected tests run) - from the repo root after `uv sync --frozen` in `backend/`:

```
python3 scripts/check_changed_coverage.py --modules <changed-module>[,<more>] [--tests <affected-test-path>]
```

Add changed modules or tests with `--modules` / `--tests` until no unmeasured changed lines remain; the fast mode runs the same `scripts/run_coverage_gate.py` changed-lines gate (98% line AND 98% branch). Frontend changes: run the affected Vitest specs with coverage (or `pnpm run test:unit:coverage` when the change is broad) and the changed-lines gate. A docs-only diff, or a diff with no executable lines, is exempt: run `python3 scripts/run_coverage_gate.py --compare-branch origin/main` directly (it reports the exemption; do not pass `--modules`/`--tests`).

Do NOT run the full backend `tests/unit` suite (35-40 min) at pre-push; CI runs it. Full mode (`python3 scripts/check_changed_coverage.py` with no flags) runs `tests/unit` with branch coverage and then the same CI gate, so exit 0 means the gate would pass. Never lower the gate or add `# pragma: no cover`; add tests for the reported uncovered lines or branches.

## Pre-push confirmation checklist

The local pre-push hook `prepush-checklist` prints this checklist and rejects the push until each completed item is confirmed:

1. **tests** - affected tests were run and pass (only the affected test files, NOT the full backend unit suite).
2. **coverage** - changed-lines coverage passes: 98% line AND 98% branch on changed executable lines (`scripts/run_coverage_gate.py`), or the diff adds no executable lines (the gate reports the exemption).
3. **reviewed** - the local pre-PR Reviewer gate ran on the committed branch tip and passed with a parseable `Critical: 0 / Major: 0` (qa-reviewer local Mode B / `/pre-pr-review`).

`git push` cannot take custom flags, so push through the wrapper, which sets the confirmation environment for that one push:

```
python3 scripts/confirmed_push.py --confirm-tests --confirm-coverage --confirm-reviewed <your normal git push arguments>
```

In local clones the checklist is opt-in: it is enforced only when the marker `.git/info/prepush-checklist-enabled` exists in the clone's common git dir (it resolves through linked worktrees), and prints one skip note (exit 0) when absent. E2B sandbox clones (`HOME=/home/user`) always enforce the checklist without a marker. `bash scripts/setup-dev.sh` creates the marker. For an existing clone, create it from the clone root: `mkdir -p .git/info && printf 'prepush-checklist enabled\n' > .git/info/prepush-checklist-enabled`.

Only pass a confirmation flag for an item you actually completed. Passing a flag without doing the work is a delivery-contract breach and does not make the gate pass. The only accepted exemptions are `merge-conflict` and `deadline-safeguard`, accepted only in an E2B sandbox through `scripts/confirmed_push.py --exempt <reason>`; never set an exemption yourself outside those documented pipeline paths.
