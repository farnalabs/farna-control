# PR readiness

`scripts/pr_ready.py` checks what can be decided before a PR exists. The default
mode is static: it reads git and the working tree only. It runs no tests, makes
no network calls and triggers no git hooks.

## Usage

```bash
# Static report against origin/main
python scripts/pr_ready.py

# Machine-readable report
python scripts/pr_ready.py --json

# Delegate the Proves: marker to the real checker
python scripts/pr_ready.py --pr-body /tmp/pr-body.md

# Advisory test recommendations from recorded associations
python scripts/pr_ready.py --history /tmp/test-history.json

# Explicit, bounded, serial run of whole selected test files
python scripts/pr_ready.py --verify --max-files 40 --time-budget-seconds 600
```

Useful flags: `--base REF` (default `origin/main`), `--repo PATH`,
`--allow-dirty` (downgrade the dirty-worktree blocker to advice),
`--max-files N`, `--time-budget-seconds SECONDS` (all files) and
`--per-file-timeout SECONDS` (each pytest test).

## What is checked

**Blockers** are determinable now and would be rejected by CI or review:

- **scope**: uncommitted work is a blocker unless `--allow-dirty`; a scope that
  cannot be resolved is reported as `unknown` and exits 2. It never guesses and
  never falls back to the full suite.
- **proof**: when product source (`backend/src/**`, `frontend/src/**`) changes,
  `--pr-body` is required and is passed to
  `scripts/run_check_prove_the_fix.py` verbatim. This tool does not re-implement
  the marker rules.
- **locale**: literal `$t('a.b')` keys in changed frontend files must exist in
  `frontend/src/locales/en-US.js`; a changed locale file must parse.
- **testids**: static `data-testid` literals in changed whole-page views must be
  registered in `frontend/src/manifest.yaml` (`backend/tests/architecture/test_product_map_consistency.py`
  enforces the same rule).
- **migration**: changed migrations must not duplicate a revision id or numeric
  prefix, and each `down_revision` must exist and not already have another
  child.
- **workflow**: changed workflows must parse, declare jobs and steps, and only
  reference local scripts that exist.
- **shared-state**: module-scope `os.environ` writes or `os.chdir` calls in
  changed unit tests (including `conftest.py`) are blockers; later tests in the
  same worker would inherit the value. In architecture/BDD/integration suites,
  which may run as their own process, the same shape is advice. The finding
  names the writer and the cleanup.
- **history**: malformed `--history` input is a blocker.
- **verify**: a selected whole test file that fails is a blocker.

**Advice** covers what static reading cannot decide: a changed API surface
without `frontend/src/lib/api/schema.ts`, a function-scope environment write or
`chdir` without a `try/finally`, module-scope `sys.path` edits, and missing
`FAR-###` in a supplied PR body.

**Deferred** items are reported, never silently skipped: Docker/browser suites
under `--verify`, PR title/changelog metadata applied at creation time, schema
freshness (CI owns the generated diff), and component-level testid review when a
shared component changes.

### Shared state

The scan reads changed test files only and fixes nothing outside the diff. For
`FeatureFlagRegistry._overrides`, central per-test isolation lands in PR #4362;
do not duplicate that fixture in individual files. Other leaks are reported with
the specific writer so they can be fixed where the state is written, not masked
in a later test.

### Selected tests

Test selection combines the existing discovery in
`scripts/run_affected_tests.py`, changed test files, backend tests that import a
changed module, and test modules that pin a changed workflow/locale script.
`--verify` runs only those whole files, one at a time, with a file cap, a wall
budget and a per-test timeout. Integration, BDD, E2E, load and conformance
suites are deferred with their reason. Frontend suites are deferred to CI.

### History format

```json
{
  "associations": [
    {
      "file": "backend/src/farna/widget.py",
      "test": "backend/tests/unit/test_widget.py",
      "count": 4,
      "confidence": "confirmed"
    }
  ]
}
```

`confidence` is `confirmed` or `cooccurrence` and `count` is a positive integer.
Paths must be repo-relative and the test must live under `backend/tests/`,
`frontend/src/` or `frontend/tests/`. History is advisory only: it never narrows
the static selection and `--verify` never executes a history-only path.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | No blockers (advice and deferred items may still be present) |
| 1 | At least one blocker |
| 2 | Usage error, missing repository, missing `--pr-body` file, or unknown scope |

## Re-run what the tool reports

```bash
python scripts/pr_ready.py --json
python scripts/pr_ready.py --pr-body /tmp/pr-body.md
python scripts/pr_ready.py --verify
cd backend && uv run --no-sync --frozen pytest --tb=short -q --timeout=120 <selected-test-file-without-backend-prefix>
```
