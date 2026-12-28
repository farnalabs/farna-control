# Full BDD suite in CI (FAR-265)

The behavioural pytest-bdd suite under `backend/tests/bdd/` runs as a full
suite in CI, not only as the per-module subsets in `merge-validate.yml`'s
`backend-non-unit` job (`test_email_settings.py`, `test_auth.py`,
`test_check.py` and others). This page records what runs, where, and how to
reproduce it.

## Where it runs

| Trigger | Workflow job | Notes |
| --- | --- | --- |
| Pull request, push to `main`, manual dispatch | `bdd.yml` job `bdd` (`BDD (full suite)`) | Runs the whole `tests/bdd/` suite. On pull requests a step-level path gate skips the expensive steps (the job still reports success) when the change touches only `frontend/`, `docs/` or `.md`/`.mdx` files; `docs/api/examples/` code samples count as source. Push to `main` and manual dispatch always run the suite. |
| Batch merge validation | `merge-validate.yml` job `bdd` (`Validation: bdd (full suite)`) | Runs the same full suite on the composed branch when `full` is true (the train's setting), with no path gate. Adds `--junitxml` for the train evidence artifact. |

Both jobs provision the same runtime:

- PostgreSQL 16 (`postgres:16-alpine`) and Redis 7 (`redis:7-alpine`) containers.
- `bash ../scripts/uv_sync_with_retry.sh --frozen` in `backend/`, a pre-created
  `alembic_version` table, then `alembic upgrade heads` against the fresh
  database.
- Playwright Chromium installed via `playwright install --with-deps chromium`.
- A production frontend build (`pnpm run build`) served by `pnpm run preview`
  on port 4173, and the backend served by `uvicorn farna.api.main:app` on port
  8000.
- The suite command from `backend/`:
  `uv run --no-build --no-sync pytest tests/bdd/ -q --base-url http://localhost:4173 --timeout=120 -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings`.

The `error::pytest.PytestUnraisableExceptionWarning` escalation flag is pinned
by `backend/tests/architecture/test_unit_unraisable_warning_gate.py` and
`backend/tests/architecture/test_ci_pytest_commands_carry_the_warning_gate.py`.

## What is selected

`backend/pyproject.toml` sets addopts
`-q -m 'not awaiting-implementation and not runtime_provider_conformance'`.
Scenarios tagged `@awaiting-implementation` describe behaviour that is not
implemented yet and are deliberately deselected; the exact set is pinned by
`test_awaiting_implementation_set_is_pinned` in
`backend/tests/architecture/test_test_suite_safety_nets.py`, so tagging or
untagging one is a reviewed change. The remaining scenarios execute. Under
`backend/tests/bdd/features/` there are 2027 executing scenario headings: 2023
belong to the `pytest tests/bdd/` job and 4 are the
`features/hitl/reject.feature` scenarios hosted by
`backend/tests/integration/test_hitl_reject_bdd.py`, which that job does not
collect. Of the 2023 collected headings, 6 are `Scenario Outline` headings that
expand to 26 example rows, so pytest collects 2043 scenario items
(2023 - 6 + 26), or 2045 test items including the two guards here.

Two guards in `backend/tests/bdd/steps/test_bdd_suite_inventory.py` keep the
run set honest:

- every `scenarios(...)` registration in `backend/tests/bdd/` (string
  literals, module-level constants and directory targets resolved statically)
  must point at an existing `.feature` file or a directory containing at least
  one (a missing file behind `contextlib.suppress` would silently run zero
  scenarios), with one pinned pre-existing missing target: the Google Docs
  feature, for which no connector exists under
  `backend/src/farna/connectors`;
- the number of executing scenario headings collected by `pytest tests/bdd/`
  must stay at or above the restored count of 2023 (the 4 integration-hosted
  `features/hitl/reject.feature` scenarios are excluded; 22
  `@awaiting-implementation` scenarios are deselected).

`backend/tests/architecture/test_product_map_feature_gaps.py` separately
fails on any `.feature` file under `backend/tests/bdd/features/` that no step
module registers, so an orphaned feature file cannot ship unnoticed.

## Running locally

From `backend/`:

```text
uv sync --frozen
uv run --no-build --no-sync pytest tests/bdd/ -q --timeout=120 -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings
```

With `DATABASE_URL` and `REDIS_URL` unset, `backend/tests/bdd/conftest.py`
defaults to the SQLite test backend (`FARNA_CONTROL_ALLOW_SQLITE=1`) so the
suite runs without containers. To match CI, start PostgreSQL 16 and Redis,
pre-create the `alembic_version` table, set `DATABASE_URL`, `REDIS_URL`,
`SECRET_KEY`, `FERNET_KEY`, `FARNA_CONTROL_PUBLIC_URL`,
`FARNA_CONTROL_USERS`, `CORS_ORIGINS`, `FARNA_CONTROL_PLUGIN_DISCOVERY=false`,
`FARNA_CONTROL_CSRF_ENABLED=false`, `FARNA_CONTROL_DEV_MODE=true`,
`FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED=false` (the values in `bdd.yml`), run
`alembic upgrade heads`, then run the command above with
`--base-url http://localhost:4173`.

`--base-url` feeds the `base_url` fixture in `backend/tests/bdd/conftest.py`
(default `http://localhost:5173`); CI points it at the frontend preview on port
4173.

## Demo mode flag

The retired legacy demo-mode environment variable `FARNA_CONTROL_DEMO_MODE`
is rejected in documentation by `scripts/check_doc_validity.py`, which matches
the contiguous legacy spelling and points readers at the
`FARNA_CONTROL_DEMO_*` flags. Demo configuration uses the
`FARNA_CONTROL_DEMO_*` variables
(`FARNA_CONTROL_DEMO_ENABLED`, `FARNA_CONTROL_DEMO_USER`,
`FARNA_CONTROL_DEMO_PASSWORD`, `FARNA_CONTROL_DEMO_TOKEN_MINUTES`) and the
`FARNA_CONTROL_SEED_DEMO_ORGS` toggle documented in
`docs/configuration-reference.md`; the demo data is seeded by
`python -m farna.db.seed_demo` (`backend/src/farna/db/seed_demo.py`).
