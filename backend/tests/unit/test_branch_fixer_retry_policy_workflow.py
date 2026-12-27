"""Retry-policy gate: the Branch Fixer is rate-limited over a rolling 24h window.

CI never executes ``.github/workflows/ci.yml``'s ``notify-pr-failure`` job
logic in a test, so these tests pin the "Check retry limit" step's policy. The
step counts committed fixer work by canonical committer names inside a rolling
24-hour window (cap 8), and when the cap is hit it pauses automation with a
deduped PR notice instead of permanently disabling the fixer.

The behavioural tests execute the step's real ``run:`` block under ``bash -e``
with a stubbed ``gh`` that pipes the workflow's own ``--jq`` filters through
real ``jq`` over fixture commits/comments, so the date-window and dedupe logic
is exercised rather than matched as source text.
"""

from __future__ import annotations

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
CANONICAL_COMMITTERS = ("Branch Fixer Bot", "modulo-branch-fixer", "Branch Fixer")
PAUSE_MARKER = "<!-- branch-fixer:retry-window -->"
RETRY_CAP = 8

_EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")
_EXPRESSION_VALUES = {
    "github.repository": "farnalabs/farna-control",
    "github.event.pull_request.number": "42",
    "github.event.pull_request.head.ref": "fix/test-branch",
    "secrets.FARNA_CONTROL_REVIEWBOT_TOKEN || github.token": "ghs_test_token",
}

_GH_STUB = """#!/usr/bin/env bash
set -u
{
  for arg in "$@"; do printf '%s\\n' "$arg"; done
  printf '%s\\n' "====="
} >> "${STUB_DIR}/gh_args.log"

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

if [ "$1" = "api" ] && [[ "$2" == *"/commits"* ]]; then
  filter=$(_jq_filter "$@")
  jq -r "$filter" "${STUB_DIR}/commits.json"
  exit $?
fi

if [ "$1" = "pr" ] && [ "$2" = "view" ]; then
  if [ -n "${STUB_FAIL_COMMENTS:-}" ]; then
    exit 1
  fi
  filter=$(_jq_filter "$@")
  jq -r "$filter" "${STUB_DIR}/comments.json"
  exit $?
fi

exit 0
"""


class RetryRun(NamedTuple):
    exit_code: int
    output: str
    fixer_attempts: str | None
    exhausted: str | None
    comments: list[str]


def _render(value: str) -> str:
    def substitute(match: re.Match[str]) -> str:
        expression = match.group(1)
        if expression not in _EXPRESSION_VALUES:
            raise AssertionError(f"Unmapped GitHub expression {expression!r} in the retry-check step — add it to _EXPRESSION_VALUES")
        return _EXPRESSION_VALUES[expression]

    return _EXPRESSION.sub(substitute, value)


def _retry_step() -> dict:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"][PR_JOB]["steps"]
    matches = [step for step in steps if isinstance(step, dict) and step.get("name") == RETRY_STEP_NAME]
    assert len(matches) == 1, f"expected exactly one {RETRY_STEP_NAME!r} step in {PR_JOB!r}, found {len(matches)}"
    return matches[0]


def _run_block() -> str:
    return str(_retry_step().get("run") or "")


def _code_only(run: str) -> str:
    """The run block with full-line shell comments stripped, so an explanatory
    comment naming a forbidden action does not read as the action itself."""
    return "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))


def _iso(hours_ago: float) -> str:
    moment = datetime.now(UTC) - timedelta(hours=hours_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit(committer: str, hours_ago: float) -> dict:
    return {"commit": {"committer": {"name": committer, "date": _iso(hours_ago)}}}


def _comment(body: str, hours_ago: float) -> dict:
    return {"body": body, "createdAt": _iso(hours_ago)}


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


def _run_retry_check(
    tmp_path: Path,
    commits: list[dict],
    comments: list[dict],
    fail_comments_lookup: bool = False,
) -> RetryRun:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_stub(bin_dir, "gh", _GH_STUB)
    (stub_dir / "commits.json").write_text(json.dumps(commits), encoding="utf-8")
    (stub_dir / "comments.json").write_text(json.dumps({"comments": comments}), encoding="utf-8")

    step = _retry_step()
    script = tmp_path / "retry.sh"
    script.write_text(_render(str(step["run"])), encoding="utf-8")
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")

    env = dict(os.environ)
    env.update({key: _render(str(value)) for key, value in (step.get("env") or {}).items()})
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["STUB_DIR"] = str(stub_dir)
    env["GITHUB_OUTPUT"] = str(github_output)
    if fail_comments_lookup:
        env["STUB_FAIL_COMMENTS"] = "1"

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
        comments=_posted_comments(stub_dir / "gh_args.log"),
    )


# ---------------------------------------------------------------------------
# Static policy shape
# ---------------------------------------------------------------------------


def test_counts_all_three_canonical_committer_names() -> None:
    run = _run_block()
    for name in CANONICAL_COMMITTERS:
        assert f'.commit.committer.name == "{name}"' in run, f"retry count must match canonical committer name {name!r}"


def test_counts_only_commits_inside_rolling_24h_window() -> None:
    run = _run_block()
    assert "committer.date" in run, "retry count must read the committer date"
    assert "fromdateiso8601" in run, "retry count must parse committer dates as ISO-8601"
    assert re.search(r"now\s*-\s*86400", run), "retry count must filter to commits within the last 24 hours"


def test_cap_is_eight_and_not_the_old_three_ever() -> None:
    run = _run_block()
    assert re.search(r'\[ "\$FIX_COUNT" -ge 8 \]', run), "exhaustion cap must be 8 fixer commits in the rolling window"
    assert "-ge 3" not in run, "the old permanent 3-commit cap must be gone"


def test_exports_fixer_attempts_and_exhausted() -> None:
    run = _run_block()
    assert 'echo "fixer_attempts=$FIX_COUNT" >> "$GITHUB_OUTPUT"' in run, "step must export fixer_attempts"
    assert "exhausted=true" in run, "step must export exhausted=true when the cap is hit"
    assert "exhausted=false" in run, "step must export exhausted=false below the cap"


def test_no_permanent_exhaustion_wording() -> None:
    run = _run_block()
    assert "will not retry again" not in run, "the pause must not claim a permanent stop"
    assert "Manual intervention is required" not in run, "a rolling-window pause needs no human action"


def test_pause_comment_is_marked_and_deduped_over_twelve_hours() -> None:
    run = _run_block()
    assert PAUSE_MARKER in run, "pause comment must carry the dedup marker"
    assert 'gh pr view "$PR_NUM"' in run, "step must read existing PR comments before posting"
    assert "--json comments" in run, "dedup must inspect PR comments"
    assert re.search(r"now\s*-\s*43200", run), "dedup must ignore pause markers older than 12 hours"
    assert 'gh pr comment "$PR_NUM" --repo "$REPO"' in run, "step must post the pause comment with an explicit --repo"


def test_pause_does_not_label_cant_autofix() -> None:
    code = _code_only(_run_block())
    assert "cant-autofix" not in code, "a rolling-window pause must never apply the permanent cant-autofix label"
    assert "gh pr edit" not in code, "the retry step must not edit the PR's labels"


# ---------------------------------------------------------------------------
# Executed step behaviour
# ---------------------------------------------------------------------------


def test_counts_canonical_fixer_commits_inside_the_window(tmp_path: Path) -> None:
    commits = [
        _commit("Branch Fixer Bot", 1),
        _commit("Branch Fixer Bot", 2),
        _commit("modulo-branch-fixer", 3),
        _commit("Branch Fixer", 4),
        _commit("Branch Fixer Bot", 25),
        _commit("dependabot[bot]", 1),
        _commit("A Human", 1),
    ]

    run = _run_retry_check(tmp_path, commits, [])

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "4", f"expected the 4 recent fixer commits, got {run.fixer_attempts!r}\n{run.output}"
    assert run.exhausted == "false", run.output
    assert not run.comments, "below the cap the step must not post a pause comment"


def test_seven_recent_fixer_commits_do_not_exhaust(tmp_path: Path) -> None:
    commits = [_commit("Branch Fixer Bot", index + 1) for index in range(7)]

    run = _run_retry_check(tmp_path, commits, [])

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "7"
    assert run.exhausted == "false", "seven fixer commits are under the cap of 8"
    assert not run.comments


def test_eight_recent_fixer_commits_pause_and_post_one_comment(tmp_path: Path) -> None:
    commits = [_commit(CANONICAL_COMMITTERS[index % 3], index + 1) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits, [])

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
    commits = [_commit("Branch Fixer Bot", index + 25) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits, [])

    assert run.exit_code == 0, run.output
    assert run.fixer_attempts == "0", "commits older than 24h must not count toward the cap"
    assert run.exhausted == "false", "the rolling window must allow automation to resume"
    assert not run.comments


def test_pause_comment_deduped_when_recent_marker_exists(tmp_path: Path) -> None:
    commits = [_commit("Branch Fixer Bot", index + 1) for index in range(RETRY_CAP)]
    comments = [_comment(f"## Branch Fixer Paused\n\n{PAUSE_MARKER}", 1)]

    run = _run_retry_check(tmp_path, commits, comments)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert not run.comments, "a pause marker newer than 12h must suppress a repeat comment"


def test_pause_comment_reposted_after_the_twelve_hour_dedupe_window(tmp_path: Path) -> None:
    commits = [_commit("Branch Fixer Bot", index + 1) for index in range(RETRY_CAP)]
    comments = [_comment(f"## Branch Fixer Paused\n\n{PAUSE_MARKER}", 13)]

    run = _run_retry_check(tmp_path, commits, comments)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert len(run.comments) == 1, "a pause marker older than 12h must not suppress the new comment"


def test_pause_comment_skipped_with_warning_when_lookup_fails(tmp_path: Path) -> None:
    commits = [_commit("Branch Fixer Bot", index + 1) for index in range(RETRY_CAP)]

    run = _run_retry_check(tmp_path, commits, [], fail_comments_lookup=True)

    assert run.exit_code == 0, run.output
    assert run.exhausted == "true"
    assert not run.comments, "an unreadable comment list must not risk a repeat post"
    assert "::warning::Could not read PR #" in run.output, "a failed dedupe lookup must be logged loudly"
