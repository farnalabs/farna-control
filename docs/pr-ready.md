# PR readiness

`scripts/pr_ready.py` checks what can be decided before a PR exists. The default
mode is static: it reads git and the working tree only. It runs no tests, no
pytest, no xdist workers and no subprocess-based scanner, and it triggers no git
hooks. With the default `--pr-base main` it makes no network calls; a non-main
`--pr-base` verifies the base branch against GitHub's open pull requests through
`scripts/run_check_pr_base.py` using the `gh` CLI. The changed-test style scan
runs a bounded subset of the repository scanner's pure-AST lenses in-process
against the changed files only. The default text output and `--json` both
include an explicit `checks` list with clear status names and a `reason` field
when a check is deferred or skipped.

The static preflight runs these cheap checks whenever their inputs changed:
migration chain/head/cycle integrity using `scripts/run_check_migration_heads.py`
and expand-only migration classification using the real
`scripts/migration_gate.py` / `farna.migration_gate` core; the shrink-only ratchet
guard (`scripts/run_check_ratchet_baseline.py --base <merge-base>`); changed workflow
YAML/action/script contracts; cheap architecture-contract scripts for nav
config, translations, graph schema, workflow characters and ticket-id comments;
and a bounded in-process AST-only subset of the changed-test style lenses.

Coverage measurement and the slow backend/frontend suites are deliberately
**not** run locally by this tool. They are always reported as deferred with a
reason: CI owns changed-lines coverage and the merge-train unit, integration,
BDD, E2E, mutation and Docker suites. A static tool that needs an unavailable
interpreter dependency is reported as deferred with the reason, never as a pass.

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

# Check a non-main PR base against open pull request heads
python scripts/pr_ready.py --pr-base deliver/far-2-base --pr-head deliver/far-3-child --pr-repository farnalabs/farna-control

# Explicit, bounded, serial run of whole selected test files
python scripts/pr_ready.py --verify --max-files 40 --time-budget-seconds 600
```

Useful flags: `--base REF` (default `origin/main`), `--repo PATH`,
`--allow-dirty` (downgrade the dirty-worktree blocker to advice),
`--max-files N`, `--time-budget-seconds SECONDS` (all files),
`--per-file-timeout SECONDS` (each pytest test), and the PR base-branch flags
`--pr-base BRANCH` (default `main`), `--pr-head BRANCH` (default: the current
git branch) and `--pr-repository OWNER/NAME` (default: `$GITHUB_REPOSITORY`,
then a github.com `origin` remote).

Agents must pass the PR's real base branch with `--pr-base` (and `--pr-head` or
`--pr-repository` when they differ from the defaults). A PR must target `main`
or the head branch of an open PR (a stacked PR). Never open or retarget a PR at
a synthetic integration branch with no backing open PR. The same rule is
enforced for PRs created with any tool by `.github/workflows/pr-base-guard.yml`.

## What is checked

**Blockers** are determinable now and would be rejected by CI or review:

- **scope**: uncommitted work is a blocker unless `--allow-dirty`; a scope that
  cannot be resolved is reported as `unknown` and exits 2. It never guesses and
  never falls back to the full suite.
- **pr-base**: the PR's base branch (`--pr-base`, default `main`) must be
  `main` or the head branch of an open pull request. `main` passes with no
  network call. Any other base is checked by `scripts/run_check_pr_base.py`
  against open pull requests in `--pr-repository` (`$GITHUB_REPOSITORY`, or a
  github.com `origin` remote): a synthetic integration branch with no backing
  open PR, a stale branch whose PR already merged, a base equal to the PR's own
  head branch, an unresolvable repository, a missing guard script and a failed
  GitHub lookup are all blockers (the check fails closed and never reports a
  pass without verifying the base). The blocker names the fix: retarget the PR
  at `main` or stack it on the head branch of an open PR.
- **proof**: when product source (`backend/src/**`, `frontend/src/**`) changes,
  `--pr-body` is required. Its contents are copied to a tempfile before the real
  `scripts/run_check_prove_the_fix.py` runs, so a path with spaces or under macOS
  `/tmp` still works. This tool does not re-implement the marker rules.
- **locale**: literal `$t('a.b')` (and bare `t('a.b')`, not method calls such
  as `this.t(...)`) keys in changed frontend files must exist in
  `frontend/src/locales/en-US.js`, including in existing namespaces; a missing
  locale file or an unknown namespace is a blocker. Dynamic concatenations are
  skipped. A changed locale file must parse.
- **testids**: static testids in changed views and changed owning
  components must be registered under their route's `elements` inventory in
  `frontend/src/manifest.yaml`, using the owning-view map from
  `backend/tests/architecture/test_product_map_consistency.py` and the shared
  `scripts/testid_scanner.py` extraction used by the architecture gate.
  Extraction covers plain/bound string/bound template `data-testid` plus
  testid-valued props such as `row-testid` and literal-only ternaries; only
  testids new since the merge base are required.
- **migration / migration-gate**: changed migrations must not duplicate a
  revision id or numeric prefix, leave more than one head, create a cycle, or
  declare a missing/already-used `down_revision`. Collision detection delegates
  to `scripts/run_check_migration_heads.py` (including its intentional-fork
  exemption for revisions listed as merge-migration parents). Expand-only
  classification delegates to the shipped `farna.migration_gate` core
  (`scripts/migration_gate.py` / `classify_file`) on changed migrations that
  define `upgrade()`; unavailable backend dependencies are reported as deferred
  with a reason, never as a pass. If the classifier fails on one migration,
  that file is deferred while violations already collected from other migrations
  are still reported as blockers.
- **workflow**: changed workflows must parse, declare jobs, and declare steps for
  each job that is not a reusable-workflow call, and only reference local scripts
  and local actions/workflows that exist. A step cannot declare both `uses` and
  `run`; remote `uses` references must carry `@ref`. Script references are
  anchored at a path boundary, shell comment lines are ignored, and relative
  paths resolve against the workflow/job/step `working-directory`.
- **ratchet-baselines**: the real shrink-only ratchet guard runs against the
  resolved merge-base of `--base` and HEAD
  (`scripts/run_check_ratchet_baseline.py --base <merge-base>`). Only
  actionable loosening/fail-closed lines are reported as blockers; benign
  per-ratchet OK/skip warnings are not surfaced. A missing script, unavailable
  interpreter dependency or bounded timeout is deferred with its reason.
- **architecture contracts**: when the relevant changed files are present, the
  cheap existing scripts run as separate static checks: `nav-config`
  (`run_validate_nav_config.py`), `translations`
  (`run_validate_translations.py`), `graph-schema`
  (`run_validate_graph_schema.py` on existing changed frontend files; deleted
  paths are filtered out), `workflow-ascii`
  (`run_check_c1_chars.py`), `ticket-id-comments`
  (`run_check_ticket_id_comments.py`), `semgrep-rules`
  (`run_validate_semgrep_rules.py`) and `e2e-route-methods`
  (`run_check_e2e_route_methods.py`). Checks whose trigger files did not change
  are reported as skipped; unavailable scripts or dependencies are deferred.
- **test-style**: changed backend test files are scanned in-process by a
  bounded subset of the repository scanner's pure-AST lenses. No pytest, xdist
  worker or subprocess is started and no tests are run. The diff filter is ACMR,
  so deleted test files are excluded from the scanned count and a deletion-only
  change reports `0 changed test file(s) scanned`. Untracked test files are
  explicitly deferred rather than reported clean; a missing scanner or a lens
  error is deferred, never a pass.
- **shared-state**: `os.environ` writes or `os.chdir` calls at module scope
  (including inside nested top-level `if`/`try`/`with`/`for` blocks) in changed
  unit tests (including `conftest.py`) are blockers; later tests in the same
  worker would inherit the value. In architecture/BDD/integration suites,
  which may run as their own process, the same shape is advice. The finding
  names the writer and the cleanup.
- **history**: malformed `--history` input is a blocker.
- **verify**: a selected whole test file that fails is a blocker.

**Advice** covers what static reading cannot decide: a changed API surface
without `frontend/src/lib/api/schema.ts`, a function-scope environment write or
`chdir` without a `try/finally`, module-scope `sys.path` edits, and missing
`FAR-###` in a supplied PR body.

**Deferred** items are reported, never silently skipped: changed-lines coverage
measurement and the slow backend/frontend unit, integration, BDD, E2E, mutation
and Docker suites (with explicit `reason` fields showing they are intentionally
not run locally), Docker/browser and frontend suites under `--verify`, PR
title/changelog metadata applied at creation time, schema freshness (CI owns the
generated diff),
conftest/support-module changes (pytest collects no tests from them directly and
auto-loads them into selected suites), unmapped views/components, changed
backend or frontend source with no mapped test (reported explicitly for that
side even when the other side has selected tests or a backend verify pass), and
zero-runnable verify results that keep each individual deferral reason.

### Shared state

The scan reads changed test files only and fixes nothing outside the diff. For
`FeatureFlagRegistry._overrides`, central per-test isolation lands in PR #4362;
do not duplicate that fixture in individual files. Other leaks are reported with
the specific writer so they can be fixed where the state is written, not masked
in a later test.

### Selected tests

Test selection combines the existing backend discovery in
`scripts/run_affected_tests.py`, changed backend test files, backend tests that
import a changed module, and test modules that pin a changed workflow/locale
script. It also selects changed frontend specs (Vitest specs under
`frontend/src/` and Playwright specs under `frontend/tests/e2e/`) and, for a
changed frontend source file under `frontend/src/`, related Vitest specs where
the mapping is reliably discoverable: the spec filename stem matches the source
stem (optionally followed by `-`, `.` or `_`), or the spec imports the source
through a relative or `@/` module specifier. An unmapped frontend source change
gets an explicit frontend deferral rather than being silently ignored; the same
explicit deferral applies to an unmapped backend source change, including when
the other side has tests selected.

`--verify` runs only the selected whole backend files, one at a time, with a
file cap, a wall budget and a per-test timeout. Integration, BDD, E2E, load and
conformance suites are deferred with their reason. Frontend Vitest and
Playwright specs are deferred to CI with their reason, and an unmapped
frontend change is also recorded as a verify deferral so a backend-only pass is
never presented as full verification.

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
`frontend/src/` or `frontend/tests/` with a `.py`, `.ts`, `.js`, `.tsx` or `.jsx`
suffix. History is advisory only: it never narrows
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
cd frontend && pnpm exec vitest run <selected-vitest-spec>
```
