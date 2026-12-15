# CI efficiency metrics, audit, and local exports

`scripts/ci_efficiency.py` is a read-only CI analysis command. It measures CI
runner efficiency from GitHub Actions history, audits duplicate checks and
dependency installs in the workflow files and in observed job metadata, and
exports two local JSON artefacts for downstream use (the `pr_ready` affected-test
association history and historical per-file test durations).

The command never mutates GitHub: every remote call is a `gh api` GET. It
writes files only to the explicit output paths (`--json-out`, `--summary-file`,
`--history-out`, `--durations-out`). The workflow files themselves are not
changed by this work; `--artifacts-root` reads whatever `train-evidence-*`
artifacts are supplied locally.

The backend project supplies PyYAML, so run the command through the locked
backend environment:

```text
uv run --project backend --no-sync python scripts/ci_efficiency.py
uv run --project backend --no-sync python scripts/ci_efficiency.py --measure --repo OWNER/REPO --days 7
uv run --project backend --no-sync python scripts/ci_efficiency.py --history-in history.json --history-out associations.json
uv run --project backend --no-sync python scripts/ci_efficiency.py --artifacts-root artifacts --durations-out durations.json
```

With no flags the command prints the static workflow audit only. Any of
`--measure`, `--repo`, `--since`, `--until`, or `--days` triggers the GitHub
measurement. A pure local export skips both the network and the workflow audit.

## Bounded, paginated reads

`--measure` reads two workflows only:

- `.github/workflows/ci.yml` (`CI: Fast Validation`, keyed as `pr_ci`)
- `.github/workflows/merge-queue.yml` (`Merge: Queue`, keyed as `train`)

The window is bounded to 90 days. `--days` (default 7) ends at `--until`
(default now, UTC); `--since` overrides the start. A bare `YYYY-MM-DD` means the
start of that UTC day for `--since` and the end of that day for `--until`. The
listing call passes the server-side date range
`created=<from-YYYY-MM-DD>..<to-YYYY-MM-DD>` (so a past `--until` window is not
starved by newer runs on a capped, newest-first listing) and paginates with
`per_page=100` until a short page or `--max-pages` (default 10, max 50). The
exact datetime bounds are still enforced client-side.

Sampling is capped: `--max-runs` (default 80, max 500) selects the newest runs
after the window filter; `--max-attempt-fetches` (default 40, max 400) caps the
extra `/actions/runs/{id}/attempts/{n}` lookups for retried runs. The report
records `runs_listed`, `runs_in_window`, `runs_selected`, `runs_truncated`, and
`listing_truncated` for each workflow, so a capped sample is always visible.

## Metric definitions

- **First PR CI attempt**: for `pull_request` runs of `ci.yml`, the conclusion
  of attempt 1. When a run has been re-run, attempt 1 is fetched from
  `/actions/runs/{id}/attempts/1`. The rate is `success / (success + failure)`;
  other conclusions (`neutral`, `stale`, and similar) are reported as
  `first_attempt_other`, and cancelled runs, runs whose jobs were all skipped
  (no-ops), in-progress first attempts, and runs whose first attempt could not
  be read are all excluded from the denominator and reported in their own
  counters. A re-run in progress still uses its immutable attempt-1 outcome.
- **Train first candidate success**: a train run is *active* when attempt 1 has
  an executed `Merge train: build` job (a candidate was admitted). It succeeds
  on the first attempt when that same attempt's `Merge train: merge` job
  concluded `success`. The rate is `merged_first_attempt / active_first_attempts`.
  This is a merge-outcome proxy, not a claim that every validation job passed: a
  validation job can fail while the merge job still runs.
- **Runner minutes**: sum of job wall-clock minutes (`completed_at - started_at`)
  for jobs that actually ran. Skipped jobs contribute zero and are counted.
  Buckets: `pr_ci_first_attempt`, `train_first_attempt`, `rerun` (attempt > 1),
  `cancelled` (an attempt that concluded cancelled), `train_noop_overhead`
  (train runs with no admitted candidate), and `uncategorised` (for example a
  non-PR `ci.yml` dispatch). `per_merged_pr` divides total measured minutes by
  the merged-PR count in the window.
- **Throughput**: merged PRs per day and active trains per day over the window
  length. The merged-PR count comes from the GitHub search API
  (`is:pr is:merged merged:FROM..TO`), which is date-granular (whole UTC days),
  so a partial first/last day is included, and the search API caps
  `total_count` at 1000 per query; both limits are documented rather than
  hidden.
- **Repeated spend**: `rerun_minutes + cancelled_minutes`, with its share of
  total measured minutes, retried-run count, and cancelled-run count.
- **Uncategorised**: runs/jobs/minutes that cannot be attributed to PR CI or an
  active train (for example `workflow_dispatch` runs of `ci.yml`).
- **Missing data**: `fetch_errors` (a jobs/attempt read failed),
  `attempts_unmeasured` (attempt lookups skipped by the fetch budget or failed),
  `first_attempt_unavailable`, `missing_timing_jobs` (a job with a missing or
  unusable `started_at`/`completed_at` contributes no minutes and is counted),
  and `runs_without_created_at`. No gap is silently treated as zero.

Metric limitations: runner minutes are wall-clock job time, not GitHub's
billable-minute rounding; the window is a capped newest-first sample unless the
caps are raised; and the merged-PR search count is date-granular.

## Duplicate checks and dependency-install audit

The static audit parses `.github/workflows/ci.yml`,
`.github/workflows/merge-validate.yml`, and `.github/workflows/merge-queue.yml`
with `yaml.safe_load`, extracts each job's logical `run` commands, and
classifies repeat occurrences:

- `intentional-parity`: the same check runs in PR CI and the merge-train
  validation workflow (the train re-validates the combined tree before merge),
  or a known guard re-runs at the merge step or in a distinct job for a
  documented reason (for example `merge_train_build.py --verify-composed-tree`
  in the merge job).
- `intentional-parity: per-job isolation`: a dependency install repeated across
  jobs. Each job runs on its own runner, so a repeat is required; the audit
  reports how many jobs have a dependency cache enabled.
- `duplicate-within-workflow`: the same check runs in more than one job of one
  workflow and is not an explained repeat; reported for review.
- `duplicate: repeated within one job`: the same install command appears twice
  in one job.

The observed audit reads the job metadata fetched during `--measure`: it counts
steps whose names look like dependency installs (excluding lockfile "in sync"
checks), sums their timed seconds, and lists repeated job names within one run.
Because each job downloads its own dependencies on a fresh runner, repeated
install steps across jobs are expected; the measured seconds quantify that
spend.

## Local export: `--history-out` (pr_ready associations)

Input (`--history-in`) is a JSON object with a `runs` list:

```json
{"runs": [{"changed_paths": ["backend/src/farna/x.py"],
           "failures": [{"file": "backend/tests/unit/test_x.py", "test": "backend/tests/unit/test_x.py::test_a"}]}]}
```

A failure entry may be a dict with `file` (and optional `test`) or a
`path::test` string. Paths are normalised to repo-relative POSIX paths; absolute
paths, drive letters, URLs, NUL bytes and `..` segments are dropped. Each
(file, test) pair is counted once per run.

Output (`--history-out`) is exactly:

```json
{"associations": [{"file": "repo-relative", "test": "repo-relative", "count": 1, "confidence": "confirmed"}]}
```

`confidence` is `confirmed` only when a deterministic repo-convention link
exists between the changed file and the test file: the same path, a Python
`test_<stem>.py` / `test_<stem>_*.py` name for a `.py` file, or a frontend
`<stem>.spec.ts` / `<stem>.test.ts` (and JS/TSX) name for a `.ts`/`.tsx`/`.js`/
`.jsx`/`.vue` file. Any other overlap is `cooccurrence`: a test failed in a run
where the file also changed, with no convention link. A cooccurrence is never
reported as causation; even a confirmed pair records only observation count, not
proof that the file caused the failure.

## Local export: `--durations-out` (historical per-file times)

`--artifacts-root` is a directory containing `train-evidence-*` artifacts. Each
artifact may be a directory (all `*.json` files under it are read) or a
top-level `train-evidence-*.json` file. Each JSON file is expected to be:

```json
{"tests": [{"file": "backend/tests/unit/test_x.py", "seconds": 12.5, "outcome": "passed"}]}
```

The output (`--durations-out`) is a JSON object mapping each repo-relative file
to the mean of its observed `seconds` across the supplied artifacts.

Untrusted or missing input is skipped and tallied, never trusted: a missing
artifact directory, malformed JSON, a non-list `tests`, an oversized JSON file,
an unsafe file path, a boolean/negative/non-finite/over-24h `seconds` value, an
outcome outside `passed`, `failed`, `skipped`, `error`, `xfail`, `xpassed`, or a
symlink resolving outside the artifacts root. A missing `--artifacts-root` exits
2; an empty root writes `{}` and reports zero artifacts.

## Measured findings

Measured on 2026-12-15 (UTC) against the checked-in workflows and the live
repository.

### Static workflow audit

- Jobs: `ci.yml` 21, `merge-validate.yml` 14, `merge-queue.yml` 7. Jobs with a
  dependency cache enabled: 12, 9, and 1 respectively.
- Cross-workflow intentional parity checks shared by PR CI and the merge train:
  7 -- `alembic`, `frontend-lint`, `frontend-type-check`,
  `frontend-unit-tests`, `pytest-suite:tests/architecture`,
  `script:run_check_ratchet_baseline.py`, and `script:run_coverage_gate.py`.
- Within-workflow intentional guards: 3 -- `frontend-build` (the frontend job
  builds for coverage, the BDD job builds the app the live suite serves), the
  train build script (`--verify-composed-tree` in the merge job), and the
  release-freeze check (re-checked in the merge job). These are reported as
  `within_workflow_guards`, not as cross-workflow parity or duplicates.
- Unexplained within-workflow duplicate checks: 0.
- Dependency installs: `uv-sync` in 16 jobs (`ci.yml` 10, `merge-validate.yml`
  6), `pnpm-install` in 6 jobs (2 and 4), `playwright-install` in 2,
  `pip-install` in 1. All 25 job occurrences are classified as intentional
  per-job isolation; none repeats an install inside one job. The repeated
  install count is therefore a consequence of job isolation (mitigated by cache
  enablement), not an unexplained duplicate.

### Live short sample

Command (read-only; one listing page, newest 8 runs per workflow):

```text
uv run --project backend --no-sync python scripts/ci_efficiency.py --measure \
  --repo farnalabs/farna-control --since 2026-12-14 --until 2026-12-15 \
  --max-runs 8 --max-pages 1 --max-attempt-fetches 4
```

- Sample: 16 runs examined; 100 `ci.yml` runs listed (listing truncated, 92
  beyond the 8-run cap) and 58 train runs in window (50 beyond the cap).
- First-attempt outcomes: PR CI 6 runs, 4 decided, 4 success, 0 failure (100%;
  1 cancelled, 1 in progress); merge train 7 active trains, 7 merged on
  attempt 1 (100%; 1 cancelled).
- Runner minutes: 1248.933 total (~624.467 min/day); first-attempt 1140.567
  (PR CI 123.317, train 1017.25); rerun 0; cancelled 30.45; train no-op
  overhead 0; uncategorised 77.917 (2 non-PR CI runs, 38 jobs). Per merged PR:
  17.346 min over 72 merged PRs; skipped jobs 28; missing-timing jobs 9 (an
  in-progress run's uncompleted jobs).
- Throughput: 36.0 merged PRs/day and 3.5 active trains/day. Repeated spend:
  30.45 min (2.4% of total) across 2 cancelled runs; no retried runs in this
  sample. Missing data: 0 fetch errors, 0 unavailable first attempts.
- Observed install audit: 183 install-marked steps across the examined runs,
  1234 s in 179 timed steps. Most frequent step names: "Install the pinned
  minisign verifier" (40), "Sync backend dependencies" (39), "Run pnpm install
  --frozen-lockfile --ignore-scripts" (26), "Sync deps" (24), "Install backend
  deps" (14). No repeated job names within a single run.

Because the live sample is capped to 8 runs per workflow, the 100% rates and
per-merged-PR figure are a short-sample reading, not a population estimate;
rerun without the small caps for a wider window when a representative figure is
needed.

## Tests

Unit tests live in `backend/tests/unit/scripts/test_ci_efficiency.py` and
`backend/tests/unit/scripts/test_ci_efficiency_exports.py`. They run offline:
the `gh` runner is faked at the `GhClient` seam and the workflow audit runs
against temporary YAML fixtures.
