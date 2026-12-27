"""Retry-policy gate: Branch Fixer retries are bounded by a rolling 24h commit
window AND a progress-aware per-failure-signature budget (FAR-3601, FAR-3603,
FAR-3609).

CI never executes ``.github/workflows/ci.yml``'s ``notify-pr-failure`` job
logic in a test, so these tests pin the "Check retry limit" step's policy. The
step counts committed fixer work by the canonical committer identity plus its
transitional legacy aliases inside a rolling 24-hour window (cap 8) - the
OUTER bound - and counts dispatched attempts per stable failure signature
(cap 3), pausing the fixer with a deduped PR notice instead of permanently
disabling it. The attempt counters live in hidden PR comment markers written by
the dispatch step, so a changed failure signature resets the count and the
24-hour window ages both counters out.

The behavioural tests execute the steps' real ``run:`` blocks under ``bash -e``
with a stubbed ``gh`` that pipes the workflow's own ``--jq`` filters through
real ``jq`` over fixture commits/check-runs/comments, so the date-window,
signature and dedupe logic is exercised rather than matched as source text.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

pytestmark = pytest.mark.posix_only

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PR_JOB = "notify-pr-failure"
RETRY_STEP_NAME = "Check retry limit"
DISPATCH_STEP_NAME = "Trigger Farna Control Branch Fixer"
PAUSE_MARKER = "<!-- branch-fixer:retry-window -->"
SIGNATURE_PAUSE_MARKER = "<!-- branch-fixer:signature-pause -->"
RETRY_CAP = 8
SIGNATURE_ATTEMPT_CAP = 3
HEAD_SHA = "abc123headsha"
FAILING_CHECK_RUN_NAME = "Lint (Backend)"
TRUSTED_COMMENT_AUTHOR = "farna-reviewbot"

_EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")
_EXPRESSION_VALUES = {
    "github.repository": "farnalabs/farna-control",
    "github.event.pull_request.number": "42",
    "github.event.pull_request.head.ref": "fix/test-branch",
    "github.event.pull_request.head.sha": HEAD_SHA,
    "github.server_url": "https://github.com",
    "github.run_id": "987654321",
    "secrets.FARNA_CONTROL_REVIEWBOT_TOKEN || github.token": "ghs_test_token",
    "secrets.FARNA_CONTROL_BRANCH_FIXER_WEBHOOK_URL": "https://example.invalid/webhook",
    "secrets.FARNA_CONTROL_BRANCH_FIXER_HMAC_SECRET": "test-hmac-secret",
}

_GH_STUB = """#!/usr/bin/env bash
set -u
{
  for arg in "$@"; do printf '%s\\n' "$arg"; done
  printf '%s\\n' "====="
} >> "${STUB_DIR}/gh_args.log"
if [ -n "${STUB_GH_FAIL_MATCH:-}" ]; then
  joined=" $* "
  case "$joined" in
    *"${STUB_GH_FAIL_MATCH}"*)
      if [ -n "${STUB_GH_FAIL_ONCE:-}" ]; then
        if [ ! -f "${STUB_DIR}/failed_once" ]; then
          : > "${STUB_DIR}/failed_once"
          echo "simulated gh failure" >&2
          exit 1
        fi
      else
        echo "simulated gh failure" >&2
        exit 1
      fi
      ;;
  esac
fi

_jq_filter() {
  local filter=""
  local prev=""
  local arg
  for arg in "$@"; do
    if [ "$prev" = "--jq" ]; then
      filter="$arg"
    fi
    prev="$arg"
  done
  printf '%s' "$filter"
}

if [ "$1" = "api" ] && [[ "$*" == *"/check-runs"* ]]; then
  if [ -n "${STUB_FAIL_CHECK_RUNS:-}" ]; then
    echo "check-runs API failure" >&2
    exit 1
  fi
  filter=$(_jq_filter "$@")
  jq -r "$filter" "${STUB_DIR}/check_runs.json"
  exit $?
fi

if [ "$1" = "api" ] && [[ "$*" == *"/commits"* ]]; then
  if [ -n "${STUB_FAIL_COMMITS:-}" ]; then
    echo "commits API failure" >&2
    exit 1
  fi
  printf '['
  cat "${STUB_DIR}/commits.json"
  printf ']'
  exit 0
fi

if [ "$1" = "api" ] && [[ "$*" == *"/comments"* ]]; then
  if [ -n "${STUB_FAIL_COMMENTS:-}" ]; then
    echo "comments API failure" >&2
    exit 1
  fi
  printf '['
  cat "${STUB_DIR}/comments.json"
  printf ']'
  exit 0
fi

exit 0
"""

_FAKE_DISPATCH_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
cat > "${DISPATCH_RESULT_FILE}" <<RESULT
DISPATCH_LAST_HTTP=202
DISPATCH_LAST_CLASS=
DISPATCH_LAST_DETAIL=accepted
DISPATCH_ATTEMPTS=1
DISPATCH_BUDGET_ELAPSED=0
RESULT
exit 0
"""


class RetryRun(NamedTuple):
    exit_code: int
    output: str
    fixer_attempts: str | None
    exhausted: str | None
    signature: str | None
    signature_attempts: str | None
    signature_next_attempt: str | None
    comments: list[str]


class DispatchRun(NamedTuple):
    exit_code: int
    output: str
    comments: list[str]


def _workflow() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def _committers() -> tuple[str, ...]:
    """Canonical committer plus the transitional legacy aliases, read from the
    workflow env so the test never carries a second copy of the identity list."""
    env = _workflow().get("env") or {}
    canonical = str(env["BRANCH_FIXER_CANONICAL_COMMITTER"])
    aliases = [part for part in str(env["BRANCH_FIXER_LEGACY_COMMITTERS"]).split(",") if part]
    return (canonical, *aliases)


def _step(name: str) -> dict:
    steps = _workflow()["jobs"][PR_JOB]["steps"]
    matches = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {name!r} step in {PR_JOB!r}, found {len(matches)}"
    return matches[0]


def _run_block(name: str) -> str:
    return str(_step(name).get("run") or "")


def _retry_run_block() -> str:
    return _run_block(RETRY_STEP_NAME)


def _code_only(run: str) -> str:
    """The run block with full-line shell comments stripped, so an explanatory
    comment naming a forbidden action does not read as the action itself."""
    return "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))


def _render(value: str, extra_values: dict[str, str] | None = None) -> str:
    values = dict(_EXPRESSION_VALUES)
    if extra_values:
        values.update(extra_values)

    def substitute(match: re.Match[str]) -> str:
        expression = match.group(1)
        if expression not in values:
            raise AssertionError(f"Unmapped GitHub expression {expression!r} in the step — add it to _EXPRESSION_VALUES")
        return values[expression]

    return _EXPRESSION.sub(substitute, value)


def _iso(hours_ago: float) -> str:
    moment = datetime.now(UTC) - timedelta(hours=hours_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit(committer: str, hours_ago: float) -> dict:
    return {"commit": {"committer": {"name": committer, "date": _iso(hours_ago)}}}


def _comment(body: str, hours_ago: float, author: str = TRUSTED_COMMENT_AUTHOR) -> dict:
    return {"body": body, "created_at": _iso(hours_ago), "user": {"login": author}}


def _check_run(name: str, conclusion: str) -> dict:
    return {"name": name, "conclusion": conclusion}


def _attempt_marker_comment(signature: str, attempt: int, hours_ago: float, author: str = TRUSTED_COMMENT_AUTHOR) -> dict:
    return _comment(f"<!-- branch-fixer:attempt signature={signature} attempt={attempt} -->", hours_ago, author)


def _expected_signature(names: list[str]) -> str:
    """The signature the workflow step computes: sha256 of the sorted unique
    failing check names, one per line with a trailing newline (empty when no
    check name failed)."""
    payload = "".join(f"{name}\n" for name in sorted(set(names)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _posted_comments(gh_args_path: Path) -> list[str]:
    if not gh_args_path.exists():
        return []
    bodies: list[str] = []
    for section in gh_args_path.read_text(encoding="utf-8").split("\n=====\n"):
        args = section.splitlines()
        if len(args) >= 2 and args[0] == "pr" and args[1] == "comment" and "--body" in args:
            bodies.append("\n".join(args[args.index("--body") + 1 :]))
    return bodies


def _workflow_identity_env() -> dict[str, str]:
    env = _workflow().get("env") or {}
    return {key: str(value) for key, value in env.items() if key.startswith("BRANCH_FIXER_")}


def _run_retry_check(
    tmp_path: Path,
    commits: list[dict] | None = None,
    comments: list[dict] | None = None,
    check_runs: list[dict] | None = None,
    fail_check_runs: bool = False,
    fail_comments: bool = False,
    fail_commits: bool = False,
) -> RetryRun:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_stub(bin_dir, "gh", _GH_STUB)
    (stub_dir / "commits.json").write_text(json.dumps(commits or []), encoding="utf-8")
    (stub_dir / "comments.json").write_text(json.dumps(comments or []), encoding="utf-8")
    (stub_dir / "check_runs.json").write_text(json.dumps({"check_runs": check_runs or []}), encoding="utf-8")

    step = _step(RETRY_STEP_NAME)
    script = tmp_path / "retry.sh"
    script.write_text(_render(str(step["run"])), encoding="utf-8")
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")

    env = dict(os.environ)
    env.update({key: _render(str(value)) for key, value in (step.get("env") or {}).items()})
    env.update(_workflow_identity_env())
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["STUB_DIR"] = str(stub_dir)
    env["GITHUB_OUTPUT"] = str(github_output)
    if fail_check_runs:
        env["STUB_FAIL_CHECK_RUNS"] = "1"
    if fail_comments:
        env["STUB_FAIL_COMMENTS"] = "1"
    if fail_commits:
        env["STUB_FAIL_COMMITS"] = "1"

    bash = shutil.which("bash") or "/bin/bash"
    completed = subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a test-written script path
        [bash, "-e", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )

    outputs: dict[str, str] = {}
    for line in github_output.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value

    return RetryRun(
        exit_code=completed.returncode,
        output=completed.stdout + completed.stderr,
        fixer_attempts=outputs.get("fixer_attempts"),
        exhausted=outputs.get("exhausted"),
        signature=outputs.get("signature"),
        signature_attempts=outputs.get("signature_attempts"),
        signature_next_attempt=outputs.get("signature_next_attempt"),
        comments=_posted_comments(stub_dir / "gh_args.log"),
    )


def _run_dispatch_step(
    tmp_path: Path,
    signature: str,
    signature_next_attempt: str,
    fail_attempt_marker: bool = False,
    fail_attempt_marker_once: bool = False,
) -> DispatchRun:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_stub(bin_dir, "gh", _GH_STUB)

    project_root = tmp_path / "project"
    (project_root / "scripts").mkdir(parents=True)
    dispatch_script = project_root / "scripts" / "dispatch_with_retry.sh"
    dispatch_script.write_text(_FAKE_DISPATCH_SCRIPT, encoding="utf-8")

    step = _step(DISPATCH_STEP_NAME)
    extra_values = {
        "steps.retry-check.outputs.signature": signature,
        "steps.retry-check.outputs.signature_next_attempt": signature_next_attempt,
    }
    script = tmp_path / "dispatch.sh"
    script.write_text(_render(str(step["run"]), extra_values), encoding="utf-8")

    env = dict(os.environ)
    env.update({key: _render(str(value), extra_values) for key, value in (step.get("env") or {}).items()})
    env.update(_workflow_identity_env())
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["STUB_DIR"] = str(stub_dir)
    if fail_attempt_marker:
        env["STUB_GH_FAIL_MATCH"] = "branch-fixer:attempt"
    if fail_attempt_marker_once:
        env["STUB_GH_FAIL_MATCH"] = "branch-fixer:attempt"
        env["STUB_GH_FAIL_ONCE"] = "1"

    bash = shutil.which("bash") or "/bin/bash"
    completed = subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a test-written script path
        [bash, "-e", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=project_root,
        timeout=120,
        check=False,
    )

    return DispatchRun(
        exit_code=completed.returncode,
        output=completed.stdout + completed.stderr,
        comments=_posted_comments(stub_dir / "gh_args.log"),
    )


# ---------------------------------------------------------------------------
# Static policy shape - rolling 24h commit window (outer bound)
# ---------------------------------------------------------------------------


def test_counts_canonical_committer_and_legacy_aliases_from_workflow_env() -> None:
    run = _retry_run_block()
    assert "$BRANCH_FIXER_CANONICAL_COMMITTER" in run, "retry count must read the canonical committer from the shared workflow env"
    assert "$BRANCH_FIXER_LEGACY_COMMITTERS" in run, "retry count must read the transitional legacy aliases from the shared workflow env"
    assert ".commit.committer.name" in run, "retry count must match on the commit committer name"
    assert "FIXER_MATCH" in run, "retry count must use the committer-name match built from the identity env"


def test_counts_only_commits_inside_rolling_24h_window() -> None:
    run = _retry_run_block()
    assert "committer.date" in run, "retry count must read the committer date"
    assert "fromdateiso8601" in run, "retry count must parse committer dates as ISO-8601"
    assert re.search(r"now\s*-\s*86400", run), "retry count must filter to commits within the last 24 hours"


def test_commit_list_is_paged_beyond_the_first_page() -> None:
    run = _retry_run_block()
    commits_fetch = run.split("/pulls/${PR_NUM}/commits?per_page=100", 1)[0]
    assert "--paginate --slurp" in commits_fetch.rsplit("gh api", 1)[1], "commit list must be paged beyond the first page (oldest-first endpoint hides recent fixer commits past page one)"


def test_exhausted_defaults_to_true_before_any_api_read() -> None:
    run = _retry_run_block()
    assert 'EXHAUSTED_TRUE="exhausted=true"' in run, "the fail-safe exhausted=true literal must be defined once"
    default_index = run.index('echo "$EXHAUSTED_TRUE" >> "$GITHUB_OUTPUT"')
    first_api_index = run.index("gh api")
    assert default_index < first_api_index, "the step must default exhausted=true before any API read so an unexpected error cannot fail open"


def test_cap_is_eight_and_not_the_old_three_ever() -> None:
    run = _retry_run_block()
    assert re.search(r'\[ "\$FIX_COUNT" -ge 8 \]', run), "exhaustion cap must be 8 fixer commits in the rolling window"
    assert '[ "$FIX_COUNT" -ge 3 ]' not in run, "the old permanent 3-commit cap must be gone"


def test_exports_fixer_attempts_and_exhausted() -> None:
    run = _retry_run_block()
    assert 'echo "fixer_attempts=$FIX_COUNT" >> "$GITHUB_OUTPUT"' in run, "step must export fixer_attempts"
    assert 'echo "$EXHAUSTED_TRUE" >> "$GITHUB_OUTPUT"' in run, "step must export exhausted=true when a cap is hit"
    assert 'echo "$EXHAUSTED_FALSE" >> "$GITHUB_OUTPUT"' in run, "step must export exhausted=false below the caps"


def test_no_permanent_exhaustion_wording() -> None:
    run = _retry_run_block()
    assert "will not retry again" not in run, "the pause must not claim a permanent stop"
    assert "Manual intervention is required" not in run, "a rolling-window pause needs no human action"


def test_pause_comment_is_marked_and_deduped_over_twelve_hours() -> None:
    run = _retry_run_block()
    assert PAUSE_MARKER in run, "pause comment must carry the dedup marker"
    assert "/issues/${PR_NUM}/comments?per_page=100" in run, "step must read the existing PR comments before posting"
    assert "--paginate --slurp" in run, "the comment read must page beyond the first page so markers on a busy PR are seen"
    assert re.search(r"now\s*-\s*43200", run), "dedup must ignore pause markers older than 12 hours"
    assert 'gh pr comment "$PR_NUM" --repo "$REPO"' in run, "step must post the pause comment with an explicit --repo"


def test_pause_does_not_label_cant_autofix() -> None:
    code = _code_only(_retry_run_block())
    assert "cant-autofix" not in code, "a rolling-window or signature pause must never apply the permanent cant-autofix label"
    assert "gh pr edit" not in code, "the retry step must not edit the PR's labels"


# ---------------------------------------------------------------------------
# Static policy shape - progress-aware failure-signature budget
# ---------------------------------------------------------------------------


def test_failure_signature_uses_sorted_failing_check_runs_with_cancellation() -> None:
    run = _retry_run_block()
    assert "/check-runs" in run, "signature must come from the head commit's check runs"
    assert "commits/${HEAD_SHA}/check-runs" in run, "check runs must be queried for the PR head SHA"
    assert 'select(.name != "Trigger Branch Fixer")' in run, "this job's own check run must be excluded from the signature"
    for conclusion in ("failure", "timed_out", "cancelled", "action_required", "startup_failure"):
        assert f'.conclusion == "{conclusion}"' in run, f"a {conclusion!r} check run must count as a failure component"
    assert "sort -u" in run, "failing check names must be sorted and deduplicated for a deterministic signature"
    assert "sha256sum" in run, "signature must be a deterministic hash of the failing check names"


def test_exports_signature_and_signature_attempts() -> None:
    run = _retry_run_block()
    assert 'echo "signature=$SIGNATURE"' in run, "step must export the failure signature"
    assert 'echo "signature_attempts=$SIGNATURE_ATTEMPTS"' in run, "step must export the in-window attempts for this signature"
    assert 'echo "signature_next_attempt=$SIGNATURE_NEXT_ATTEMPT"' in run, "step must export the next attempt number"
    exports = run.split('echo "signature=$SIGNATURE"', 1)[1].split('echo "PR #', 1)[0]
    assert '} >> "$GITHUB_OUTPUT"' in exports, "the signature outputs must be written to GITHUB_OUTPUT"


def test_markers_are_restricted_to_trusted_automation_authors() -> None:
    run = _retry_run_block()
    assert "TRUSTED_COMMENT_AUTHORS=" in run, "attempt/pause marker parsing must restrict authors"
    assert "author" in run, "comment normalization must carry the comment author"
    assert run.count("$trusted | index($a)") >= 4, "every marker parse (attempts, next attempt, both pause dedupes) must apply the trusted-author filter"
    assert 'capture("attempt=(?<n>[0-9]+) -->")? | .n | tonumber?' in run, "an unparseable marker must be ignored, not fail the step"


def test_signature_attempt_cap_is_three() -> None:
    run = _retry_run_block()
    assert re.search(r'\[ "\$SIGNATURE_ATTEMPTS" -ge 3 \]', run), "per-signature attempt cap must be 3"


def test_attempt_markers_and_signature_pause_marker_are_present() -> None:
    run = _retry_run_block()
    assert "<!-- branch-fixer:attempt signature=" in run, "attempt markers must carry the signature"
    assert "attempt=(?<n>[0-9]+)" in run, "attempt markers must carry the attempt number"
    assert SIGNATURE_PAUSE_MARKER in run, "signature pause comment must carry the dedup marker"
    assert "<!-- branch-fixer:signature: " in run, "signature pause comment must record which signature it paused"
    assert "RECENT_SIGNATURE_PAUSE" in run, "signature pause comment must be deduped"


def test_signature_attempts_are_windowed_to_24h() -> None:
    run = _retry_run_block()
    attempt_filter = run.split("SIGNATURE_ATTEMPTS=$(printf", 1)[1].split("SIGNATURE_NEXT_ATTEMPT=", 1)[0]
    assert "ATTEMPT_MARKER_PREFIX" in attempt_filter, "attempt count must filter markers by the current signature prefix"
    assert re.search(r"now\s*-\s*86400", attempt_filter), "attempt markers must expire after the 24h window"
    assert "unique | length" in attempt_filter, "attempt count must be the number of distinct in-window attempts, not the max attempt number"


def test_dispatch_step_records_attempt_marker_from_retry_outputs() -> None:
    step = _step(DISPATCH_STEP_NAME)
    env = step.get("env") or {}
    assert env.get("SIGNATURE") == "${{ steps.retry-check.outputs.signature }}", "dispatch step must receive the signature"
    assert env.get("SIGNATURE_NEXT_ATTEMPT") == "${{ steps.retry-check.outputs.signature_next_attempt }}", "dispatch step must receive the next attempt number"
    run = str(step.get("run") or "")
    assert "<!-- branch-fixer:attempt signature=" in run, "dispatch step must record the attempt marker when the fixer was dispatched"
    assert 'NEXT_ATTEMPT="${SIGNATURE_NEXT_ATTEMPT:-1}"' in run, "dispatch step must use the next attempt number computed by retry-check"


def test_dispatch_steps_require_the_retry_check_to_succeed() -> None:
    steps = _workflow()["jobs"][PR_JOB]["steps"]
    for name in ("Check out the dispatch script", DISPATCH_STEP_NAME):
        matches = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
        assert len(matches) == 1, f"expected one {name!r} step in {PR_JOB!r}"
        condition = str(matches[0].get("if") or "")
        assert "steps.retry-check.outcome == 'success'" in condition, f"{name!r} must not run after an errored retry-check (its job `if` includes cancelled(), which disables the implicit success guard)"


def test_fail_safe_guards_present_for_api_read_failures() -> None:
    run = _retry_run_block()
    assert "Could not read PR #${PR_NUM} fixer commits" in run, "an unreadable commit list must warn loudly"
    assert "Could not read PR #${PR_NUM} comments" in run, "an unreadable comment list must warn loudly"
    assert "Could not read the check runs for ${HEAD_SHA}" in run, "an unreadable check-runs list must warn loudly"
    assert "skipping Branch Fixer dispatch" in run, "an API read failure must skip the dispatch rather than run unbudgeted"


# ---------------------------------------------------------------------------
# Executed step behaviour - rolling 24h window
# ---------------------------------------------------------------------------


def test_counts_canonical_and_legacy_fixer_commits_inside_the_window(tmp_path: Path) -> None:
    canonical, alias_one, alias_two = _committers()
    commits = [
        _commit(canonical, 1),
        _commit(canonical, 2),
        _commit(alias_one, 3),
        _commit(alias_two, 4),
        _commit(canonical, 25),
        _commit("dependabot[bot]", 1),
        _commit("A Human", 1),
    ]

    run = _run_retry_check(tmp_path, commits=commits)

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "4", f"expected the 4 recent fixer commits, got {run.fixer_attempts!r}\n{run.output}"
    assert run.exhausted == "false", run.output
    assert not run.comments, "below the cap the step must not post a pause comment"


def test_seven_recent_fixer_commits_do_not_exhaust(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 1) for index in range(7)]

    run = _run_retry_check(tmp_path, commits=commits)

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "7"
    assert run.exhausted == "false", "seven fixer commits are under the cap of 8"
    assert not run.comments


def test_eight_recent_fixer_commits_pause_and_post_one_comment(tmp_path: Path) -> None:
    committers = _committers()
    commits = [_commit(committers[index % len(committers)], index + 1) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits=commits)

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "8"
    assert run.exhausted == "true", "eight fixer commits inside 24h must exhaust the window"
    assert len(run.comments) == 1, f"expected one pause comment, got {len(run.comments)}"
    body = run.comments[0]
    assert PAUSE_MARKER in body, "pause comment must carry the dedup marker"
    assert "8 fixer commits" in body, "pause comment must explain the 8-commit rolling cap"
    assert "24" in body, "pause comment must name the 24-hour window"
    assert "age out" in body, "pause comment must say automation resumes as commits leave the window"
    assert "No human action is required" in body
    assert "will not retry again" not in body, "pause must not claim a permanent stop"
    assert "cant-autofix" not in body, "pause must not apply the cant-autofix label"


def test_old_fixer_commits_age_out_of_the_window(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 25) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits=commits)

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "0", "commits older than 24h must not count toward the cap"
    assert run.exhausted == "false", "the rolling window must allow automation to resume"
    assert not run.comments


def test_pause_comment_deduped_when_recent_marker_exists(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 1) for index in range(RETRY_CAP)]
    comments = [_comment(f"## Branch Fixer Paused\n\n{PAUSE_MARKER}", 1)]

    run = _run_retry_check(tmp_path, commits=commits, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert not run.comments, "a pause marker newer than 12h must suppress a repeat comment"


def test_pause_comment_reposted_after_the_twelve_hour_dedupe_window(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 1) for index in range(RETRY_CAP)]
    comments = [_comment(f"## Branch Fixer Paused\n\n{PAUSE_MARKER}", 13)]

    run = _run_retry_check(tmp_path, commits=commits, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert len(run.comments) == 1, "a pause marker older than 12h must not suppress the new comment"


def test_pause_comment_skipped_with_warning_when_lookup_fails(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 1) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits=commits, fail_comments=True)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true", "an unreadable comment list must still suppress the dispatch (fail-safe)"
    assert not run.comments, "an unreadable comment list must not risk a repeat post"
    assert "::warning::Could not read PR #" in run.output, "a failed lookup must be logged loudly"


# ---------------------------------------------------------------------------
# Executed step behaviour - progress-aware failure-signature budget
# ---------------------------------------------------------------------------


def test_signature_is_hash_of_sorted_failing_check_run_names(tmp_path: Path) -> None:
    check_runs = [
        _check_run("Test (Backend) affected", "failure"),
        _check_run(FAILING_CHECK_RUN_NAME, "failure"),
        _check_run("Schema freshness", "success"),
        _check_run("Trigger Branch Fixer", "failure"),
        _check_run(FAILING_CHECK_RUN_NAME, "failure"),
    ]

    run = _run_retry_check(tmp_path, check_runs=check_runs)

    assert run.exit_code == 0, run.output
    expected = _expected_signature(["Test (Backend) affected", FAILING_CHECK_RUN_NAME])
    assert run.signature == expected, f"signature must hash the sorted unique failing check names, got {run.signature!r}"
    assert run.signature_attempts == "0"
    assert run.exhausted == "false"
    assert not run.comments


def test_cancelled_check_run_is_a_failure_signature_component(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "cancelled"), _check_run("Schema freshness", "success")]

    run = _run_retry_check(tmp_path, check_runs=check_runs)

    assert run.exit_code == 0, run.output
    assert run.signature == _expected_signature([FAILING_CHECK_RUN_NAME]), "a cancelled check run must contribute to the signature"


def test_untrusted_authors_cannot_forge_attempt_markers(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [_attempt_marker_comment(signature, attempt, attempt, author="mallory") for attempt in range(1, SIGNATURE_ATTEMPT_CAP + 1)]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "0", "markers authored by an untrusted account must not count"
    assert run.signature_next_attempt == "1"
    assert run.exhausted == "false", "a forged marker set must not pause the Branch Fixer"
    assert not run.comments


def test_malformed_trusted_marker_is_ignored_not_fatal(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [_comment(f"<!-- branch-fixer:attempt signature={signature} attempt=abc -->", 1)]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "0"
    assert run.exhausted == "false"


def test_attempts_for_same_signature_are_counted_within_24h(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [
        _attempt_marker_comment(signature, 1, 1),
        _attempt_marker_comment(signature, 2, 2),
    ]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature == signature
    assert run.signature_attempts == "2", f"expected 2 recorded attempts for this signature, got {run.signature_attempts!r}"
    assert run.exhausted == "false", "two attempts on the same signature are under the cap of 3"
    assert not run.comments


def test_three_attempts_on_same_signature_pause_with_marker(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [_attempt_marker_comment(signature, attempt, attempt) for attempt in range(1, SIGNATURE_ATTEMPT_CAP + 1)]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "3"
    assert run.exhausted == "true", "three dispatch attempts against the same failure signature must pause"
    assert len(run.comments) == 1, f"expected one signature-pause comment, got {len(run.comments)}"
    body = run.comments[0]
    assert SIGNATURE_PAUSE_MARKER in body, "signature pause comment must carry the dedup marker"
    assert f"<!-- branch-fixer:signature: {signature} -->" in body, "signature pause comment must record the signature it paused"
    assert "resumes automatically" in body, "signature pause comment must say automation resumes on a changed signature or the rolling window"
    assert "signature" in body.lower(), "signature pause comment must explain the repeated identical failure"
    assert "will not retry again" not in body, "signature pause must not claim a permanent stop"
    assert "cant-autofix" not in body, "signature pause must not apply the cant-autofix label"


def test_signature_change_resets_attempts(tmp_path: Path) -> None:
    old_signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    new_names = ["Test (Backend) affected"]
    new_signature = _expected_signature(new_names)
    check_runs = [_check_run(new_names[0], "failure")]
    comments = [_attempt_marker_comment(old_signature, attempt, attempt) for attempt in range(1, SIGNATURE_ATTEMPT_CAP + 1)]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature == new_signature
    assert run.signature_attempts == "0", "a changed failure signature must reset the attempt count"
    assert run.exhausted == "false", "attempts recorded for an old signature must not pause the new one"
    assert not run.comments


def test_signature_attempts_older_than_24h_age_out(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [_attempt_marker_comment(signature, attempt, 25) for attempt in range(1, SIGNATURE_ATTEMPT_CAP + 1)]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "0", "attempt markers older than 24h must not count"
    assert run.signature_next_attempt == "4", "the next attempt number must still avoid reusing an aged-out attempt number"
    assert run.exhausted == "false", "the 24h window rolling past the attempts must let automation resume"
    assert not run.comments


def test_aged_out_attempts_do_not_keep_the_pause(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    comments = [
        _attempt_marker_comment(signature, 1, 25),
        _attempt_marker_comment(signature, 2, 25),
        _attempt_marker_comment(signature, 3, 1),
    ]

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "1", "only the attempt whose marker is inside the 24h window may count"
    assert run.signature_next_attempt == "4", "the next attempt number must exceed the highest recorded attempt"
    assert run.exhausted == "false", "one in-window attempt must not pause even though attempt 3 was once recorded"
    assert not run.comments


def test_signature_pause_comment_is_deduped_for_the_same_signature(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])
    pause_body = f"## Branch Fixer Paused (repeated identical failure)\n\n{SIGNATURE_PAUSE_MARKER}\n<!-- branch-fixer:signature: {signature} -->"
    comments = [_attempt_marker_comment(signature, attempt, attempt) for attempt in range(1, SIGNATURE_ATTEMPT_CAP + 1)]
    comments.append(_comment(pause_body, 1))

    run = _run_retry_check(tmp_path, check_runs=check_runs, comments=comments)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert not run.comments, "an existing signature-pause comment for this signature must suppress a repeat post"


def test_fail_safe_skips_dispatch_when_fixer_commits_are_unreadable(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, 1)]

    run = _run_retry_check(tmp_path, commits=commits, fail_commits=True)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true", "an unreadable commit list must skip the dispatch (fail-safe)"
    assert not run.comments
    assert "::warning::Could not read PR #" in run.output
    assert "fixer commits" in run.output


def test_fail_safe_skips_dispatch_when_check_runs_are_unreadable(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]

    run = _run_retry_check(tmp_path, check_runs=check_runs, fail_check_runs=True)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true", "an unreadable check-runs list must skip the dispatch (fail-safe)"
    assert not run.comments
    assert "::warning::Could not read the check runs for" in run.output, "a failed check-runs read must be logged loudly"


def test_fail_safe_skips_dispatch_when_comments_are_unreadable(tmp_path: Path) -> None:
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]

    run = _run_retry_check(tmp_path, check_runs=check_runs, fail_comments=True)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true", "an unreadable comment list must skip the dispatch (fail-safe)"
    assert not run.comments
    assert "::warning::Could not read PR #" in run.output


def test_rolling_window_remains_the_outer_bound_when_signature_attempts_are_low(tmp_path: Path) -> None:
    canonical = _committers()[0]
    commits = [_commit(canonical, index + 1) for index in range(RETRY_CAP)]
    check_runs = [_check_run(FAILING_CHECK_RUN_NAME, "failure")]

    run = _run_retry_check(tmp_path, commits=commits, check_runs=check_runs)

    assert run.exit_code == 0, run.output
    assert run.signature_attempts == "0"
    assert run.exhausted == "true", "the rolling 24h commit cap must remain the outer bound"
    assert len(run.comments) == 1
    assert PAUSE_MARKER in run.comments[0], "the outer-bound pause must post the rolling-window pause comment"


# ---------------------------------------------------------------------------
# Executed step behaviour - dispatch records the attempt marker
# ---------------------------------------------------------------------------


def test_dispatch_records_attempt_marker_with_next_attempt(tmp_path: Path) -> None:
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])

    result = _run_dispatch_step(tmp_path, signature=signature, signature_next_attempt="3")

    assert result.exit_code == 0, result.output
    assert len(result.comments) == 1, f"expected exactly one attempt marker comment, got {len(result.comments)}"
    expected = f"<!-- branch-fixer:attempt signature={signature} attempt=3 -->"
    assert result.comments[0] == expected, f"attempt marker must record signature and the incremented attempt, got {result.comments[0]!r}"


def test_dispatch_records_first_attempt_when_none_recorded(tmp_path: Path) -> None:
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])

    result = _run_dispatch_step(tmp_path, signature=signature, signature_next_attempt="1")

    assert result.exit_code == 0, result.output
    assert len(result.comments) == 1
    expected = f"<!-- branch-fixer:attempt signature={signature} attempt=1 -->"
    assert result.comments[0] == expected, f"first attempt must be recorded as attempt=1, got {result.comments[0]!r}"


def test_dispatch_skips_attempt_marker_without_a_signature(tmp_path: Path) -> None:
    result = _run_dispatch_step(tmp_path, signature="", signature_next_attempt="1")

    assert result.exit_code == 0, result.output
    assert not result.comments, "no attempt marker may be posted when no signature was computed"


def test_dispatch_retries_attempt_marker_once_then_succeeds(tmp_path: Path) -> None:
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])

    result = _run_dispatch_step(tmp_path, signature=signature, signature_next_attempt="1", fail_attempt_marker_once=True)

    assert result.exit_code == 0, result.output
    assert "::warning::Branch Fixer was dispatched, but the attempt marker post failed; retrying once" in result.output
    assert "Branch Fixer dispatch delivered" in result.output, "a recovered marker retry must let the dispatch report success"
    assert result.comments, "the retry must post the attempt marker"


def test_dispatch_fails_closed_when_attempt_marker_cannot_be_recorded(tmp_path: Path) -> None:
    signature = _expected_signature([FAILING_CHECK_RUN_NAME])

    result = _run_dispatch_step(tmp_path, signature=signature, signature_next_attempt="1", fail_attempt_marker=True)

    assert result.exit_code == 1, "an unrecorded attempt marker must fail the job loudly, never report a green dispatch"
    assert "::warning::Branch Fixer was dispatched, but the attempt marker post failed; retrying once" in result.output
    assert "::error::Branch Fixer was dispatched but its attempt marker could not be durably recorded" in result.output
    assert "simulated gh failure" in result.output, "the failed post's error detail must be surfaced"
    assert "Branch Fixer dispatch delivered" not in result.output
