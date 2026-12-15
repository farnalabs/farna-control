# CI efficiency metrics, audit, and local exports

`scripts/ci_efficiency.py` is a read-only CI analysis command. It measures CI
runner efficiency from GitHub Actions history, audits duplicate checks and
dependency installs in the workflow files and in observed job metadata, and
exports two local JSON artefacts for downstream use (the `pr_ready` affected-test
association history and historical per-file test durations).

The command never mutates GitHub: every remote call is a read-only `gh api`
GET, plus a read-only `gh repo view --json nameWithOwner` lookup only when
`--repo` and `GITHUB_REPOSITORY` both leave the repository unspecified. It
writes files only to the explicit output paths (`--json-out`, `--summary-file`,
`--history-out`, `--durations-out`). Every caller-supplied local path
(`--workflows-dir`, `--history-in`, `--json-out`, `--summary-file`,
`--history-out`, `--artifacts-root`, `--durations-out`) must resolve inside the
repository checkout or the system temp directory; a traversal or absolute escape
fails closed with exit 2 and an error naming the flag. The workflow files
themselves are not changed by this work; `--artifacts-root` reads whatever
`train-evidence-*` artifacts are supplied locally.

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

- **First PR CI attempt (genuine)**: for `pull_request` runs of `ci.yml`, the
  conclusion of attempt 1 (fetched from `/actions/runs/{id}/attempts/1` when a
  run was re-run). The genuine rate denominator is `success + failure`
  (`pr_ci.first_attempt.decided`); other conclusions (`neutral`, `stale`, and
  similar) are counted as `other`, unreadable attempt-1 evidence as
  `unavailable`, and cancelled runs, no-op runs (all jobs skipped), and
  in-progress first attempts are excluded and counted separately. An in-progress
  run is never labelled a no-op; an in-progress re-run still uses its final
  attempt-1 outcome.
- **Merge train first attempt (genuine) and merge-job proxy**: a train run is
  *active* when attempt 1 has an executed `Merge train: build` job (a candidate
  was admitted). `train.genuine_first_attempt` reports attempt 1's run
  conclusion (success/failure) over the active-train denominator. Separately,
  `train.merge_proxy` reports whether the `Merge train: merge` job succeeded on
  attempt 1. That is a **proxy only** - a validation job can fail while the
  merge job still runs - and is never presented as genuine validation success.
  `train.unknown.attempt1_unavailable` counts active evidence that could not be
  read.
- **Runner minutes**: sum of job wall-clock minutes (`completed_at - started_at`)
  for jobs that actually ran. Skipped jobs contribute zero and are counted.
  Buckets: `pr_ci_first_attempt`, `train_first_attempt`, `rerun` (attempt > 1),
  `cancelled` (an attempt that concluded cancelled), `train_noop_overhead`
  (train runs with no admitted candidate), and `uncategorised` (for example a
  non-PR `ci.yml` dispatch). `per_merged_pr` and `per_day` are ratios.
- **Throughput**: merged PRs per day and active trains per day over the window
  length. The merged-PR count comes from the GitHub search API
  (`is:pr is:merged merged:FROM..TO`), which is date-granular (whole UTC days)
  with the upper date aligned to the window's end boundary and a `total_count`
  cap of 1000 per query.
- **Repeated spend**: `rerun_minutes + cancelled_minutes`, with its share of
  total measured minutes, retried-run count, and cancelled-run count.
- **Ratios and data quality**: the report carries a `quality` block
  (`capped`, `partial`, `error` flags plus reasons) and a `ratios` block where
  each ratio is `{value, numerator, denominator, denominator_label,
  suppressed, sample_flags}`. Unmatched/population ratios (minutes per merged
  PR, minutes per day, merged PRs per day, active trains per day) are
  suppressed (`value: null` and a `suppressed` reason) when the data is capped
  (listing/run caps or the merged-PR search cap), partial (in-progress runs,
  missing-timing jobs, or window bounds that are not whole UTC days for the
  date-granular merged count) or has errors (fetch errors, unmeasured attempts,
  unavailable first attempts). Matched sample rates (PR CI first attempt, train
  genuine first attempt, merge-job proxy) are suppressed on `error` data and
  always carry their `denominator_label` plus `sample_flags`
  (`capped`/`partial`); a zero denominator also suppresses the value. The
  scalar ratio fields mirror `ratios[...].value` and are `null` whenever it is
  suppressed.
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

- `within-workflow-guard` (classification `intentional-parity`): a known guard
  re-runs in a second job for an explicitly documented reason (the merge job's
  `merge_train_build.py --verify-composed-tree` and release-freeze re-check,
  and the BDD job's frontend build). The rationale is recorded on the entry.
- `multiple-workflow-occurrences`: a check appears in more than one workflow.
  This is **not** automatically classified intentional parity; it is listed for
  review until an explicit rationale is recorded.
- `per-job-isolation`: a dependency install repeated across jobs. Each job runs
  on its own runner, so a repeat is required; the audit reports how many jobs
  have a dependency cache enabled.
- `duplicate-within-workflow`: the same check runs in more than one job of one
  workflow and is not an explained repeat; reported for review.
- `duplicate: repeated within one job`: the same install command appears twice
  in one job.

The observed audit reads the job metadata fetched during `--measure`: it counts
steps whose names look like dependency installs (excluding lockfile "in sync"
checks), sums their timed seconds, and lists repeated job names within one run.
Steps and jobs with conclusion `skipped` are ignored. Because each job
downloads its own dependencies on a fresh runner, repeated install steps across
jobs are expected; the measured seconds quantify that spend.

## Local export: `--history-out` (pr_ready associations)

Input (`--history-in`) is a JSON object with a `runs` list:

```json
{"runs": [{"changed_paths": ["backend/src/farna/x.py"],
           "failures": [{"file": "backend/tests/unit/test_x.py", "test": "backend/tests/unit/test_x.py::test_a"}]}]}
```

A failure entry may be a dict with `file` (and optional `test`) or a
`path::test` string. Paths are normalised to repo-relative POSIX paths; absolute
paths, drive letters, URLs, NUL bytes and `..` segments are dropped. Each
(file, test) pair is counted once per run. A test path is exported only when it
matches the `pr_ready` history contract (validated against
`git show origin/dist/pr-ready-v2:scripts/pr_ready.py`, and by the cross-script
roundtrip test): it must start with `backend/tests/`, `frontend/src/`, or
`frontend/tests/` and end with `.py`, `.ts`, `.tsx`, `.js`, or `.jsx` -
`pr_ready` rejects the whole file on one out-of-contract entry, so incompatible
test paths are dropped here. The accepted roots and suffixes are exported as
`SUPPORTED_TEST_ROOTS` and `SUPPORTED_TEST_SUFFIXES`.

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

The evidence contract matches the train-evidence script on branch
`dist/train-evidence` (validated via
`git show origin/dist/train-evidence:scripts/train_evidence.py`): the accepted
outcomes are exactly `passed`, `failed`, `error`, `skipped`; `seconds` is
bounded to `[0, 86400]`; `schema_version` may be omitted or must be the integer
`1`; and a full payload with `schema_version`, `shard`, `suite`, `summarised`
and `tests` is read. Any other `schema_version` (including the string `"1"`) is
unreadable.

Untrusted or missing input is skipped and tallied, never trusted: a missing
artifact directory, malformed JSON, a non-list `tests`, an oversized JSON file,
an unsafe file path, a boolean/negative/non-finite/over-24h `seconds` value, an
outcome outside `passed`, `failed`, `error`, `skipped`, or a symlink resolving
outside the artifacts root. A missing `--artifacts-root` exits 2; an empty root
writes `{}` and reports zero artifacts.

## Measured findings

Measured on 2026-12-15 (UTC) against the checked-in workflows and the live
repository.

### Static workflow audit

- Jobs: `ci.yml` 21, `merge-validate.yml` 14, `merge-queue.yml` 7. Jobs with a
  dependency cache enabled: 12, 9, and 1 respectively.
- Multiple-workflow occurrences (not assumed intentional): 6 -- `alembic`,
  `frontend-lint`, `frontend-type-check`,
  `pytest-suite:tests/architecture`, `script:run_check_ratchet_baseline.py`,
  and `script:run_coverage_gate.py`. Each is reported as
  `multiple-workflow-occurrences` for review, not as automatic intentional
  parity.
- Within-workflow intentional guards (explicit rationale): 5 -- `frontend-build`
  (the frontend job builds for coverage, the BDD job builds the app the live
  suite serves), `frontend-unit-tests` (the frontend job runs vitest with
  coverage, `frontend-unit-parity` re-runs the exact 4-worker merge-queue
  invocation against the merged tree), the train build script
  (`--verify-composed-tree` in the merge job), the release-freeze check
  (re-checked in the merge job), and `script:train_evidence.py` (each
  validation job collects its own sanitized shard evidence artifact). These are
  reported as `within_workflow_guards`.
- Unexplained within-workflow duplicate checks: 0.
- Dependency installs: `uv-sync` in 16 jobs (`ci.yml` 10, `merge-validate.yml`
  6), `pnpm-install` in 6 jobs (2 and 4), `playwright-install` in 2,
  `pip-install` in 1. All 25 job occurrences are classified `per-job-isolation`
  (each job runs on its own runner); none repeats an install inside one job.
  The repeated install count is therefore a consequence of job isolation
  (mitigated by cache enablement), not an unexplained duplicate.

### Live short sample

Command (read-only; one listing page, newest 8 runs per workflow):

```text
uv run --project backend --no-sync python scripts/ci_efficiency.py --measure \
  --repo farnalabs/farna-control --since 2026-12-14 --until 2026-12-15 \
  --max-runs 8 --max-pages 1 --max-attempt-fetches 4
```

- Sample: 16 runs examined; 100 `ci.yml` runs listed (listing truncated, 92
  beyond the 8-run cap) and 61 train runs in window (53 beyond the cap). Data
  quality flags: `capped`, `partial` (1 in-progress run, 14 jobs with missing
  timing).
- First-attempt outcomes: PR CI genuine rate 100.0% over 4 decided (4 success,
  0 failure; denominator: decided PR CI first attempts); 5 runs (1 cancelled,
  no no-ops). Merge train genuine rate 50.0% over 6 decided active trains
  (3 success, 3 failure); 6 active trains, 0 unknown attempt-1. The separate
  merge-job proxy shows 6/6 merge jobs succeeded (100.0%) - the proxy differs
  from the genuine 50.0% first-attempt run conclusion.
- Runner minutes: 1257.317 total; first-attempt 1113.033 (PR CI 121.817, train
  991.217); rerun 0; cancelled 30.45; train no-op overhead 0; uncategorised
  113.833 (3 non-PR CI runs, 57 jobs). Per merged PR and per day are suppressed
  (capped/partial): 1257.317 minutes over 76 merged PRs in window is shown for
  transparency but not published as a ratio. Skipped jobs 26; missing-timing
  jobs 14.
- Throughput: merged PRs/day and active trains/day are suppressed
  (capped/partial); the underlying counts are 76 merged PRs and 6 active trains
  over 2.0 days. Repeated spend: 30.45 min, 2.4% of measured minutes, across 2
  cancelled runs; no retried runs. Missing data: 0 fetch errors, 0 unavailable
  first attempts.
- Observed install audit: 181 install-marked steps (skipped steps excluded),
  1491 s in 181 timed steps. Most frequent step names: "Install the pinned
  minisign verifier" (43), "Sync backend dependencies" (36), "Sync deps" (28),
  "Run pnpm install --frozen-lockfile --ignore-scripts" (27), "Install backend
  deps" (15), "Install Playwright browsers" (14). No repeated job names within
  a single run.

Because the live sample is capped to 8 runs per workflow, the unmatched ratios
are suppressed and the remaining rates are a short-sample reading, not a
population estimate; rerun without the small caps for a wider window when a
representative figure is needed.

## Tests

Unit tests live in `backend/tests/unit/scripts/test_ci_efficiency.py` and
`backend/tests/unit/scripts/test_ci_efficiency_exports.py`. They run offline:
the `gh` runner is faked at the `GhClient` seam and the workflow audit runs
against temporary YAML fixtures.
