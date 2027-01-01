"""Structural gate: pr-conflict-reconcile.yml must wire the Branch Fixer
dispatch for conflicted PRs (FAR-805), run on push to main with the hourly
cron kept only as a fallback (FAR-3606), and share one canonical Branch Fixer
committer identity with ci.yml (FAR-3603).

FAR-3825 scopes the dispatch: a conflicting PR is deferred to the Batch Merge
conflict stage ONLY when it is APPROVED, based directly on main and carries no
manual-delivery label (Batch Merge skips hold-labelled PRs and conflicting
stack members). Approved conflicts that Batch Merge cannot own, and all
not-yet-approved conflicts, are dispatched or notified under a bounded per-PR
cooldown recorded as an idempotent marker comment. The detect and dispatch
steps are EXECUTED here against a fake `gh` and a fake dispatch script, so the
jq filters, the API field request and the cooldown marker logic are proven by
running them rather than by matching source substrings.

CI does not exercise ``.github/workflows/pr-conflict-reconcile.yml`` itself
(it only runs on push/schedule/manual dispatch), so this test is the only gate
that keeps the detection, dispatch, and notify wiring intact — the same
reasoning as ``test_deploy_workflow_rehearsal.py`` for deploy.yml.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-conflict-reconcile.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _raw() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _workflow() -> dict:
    return yaml.safe_load(_raw())


def _trigger_block(wf: dict) -> dict:
    # PyYAML parses `on` as the boolean True — both are valid keys
    return wf.get("on", wf.get(True, {}))


# --- existence and parse ---


def test_workflow_file_exists_and_parses() -> None:
    assert WORKFLOW.exists(), f"Workflow file missing: {WORKFLOW}"
    wf = _workflow()
    assert isinstance(wf, dict), "YAML root is not a mapping"
    # PyYAML parses `on` as the boolean True — both are valid keys
    assert "on" in wf or True in wf, "Top-level 'on' key missing"


# --- trigger wiring ---


def test_has_cron_schedule_and_workflow_dispatch() -> None:
    wf = _workflow()
    on = _trigger_block(wf)
    assert "schedule" in on, "Missing cron schedule fallback trigger"
    schedules = on["schedule"]
    assert isinstance(schedules, list), "schedule must be a list"
    crons = [s.get("cron") for s in schedules]
    assert any(c and c.split() == ["17", "*", "*", "*", "*"] for c in crons), "Missing hourly (17 * * * *) cron schedule"
    assert "workflow_dispatch" in on, "Missing workflow_dispatch trigger"


def test_has_push_to_main_trigger() -> None:
    """FAR-3606: a batch landing on main is what creates conflicts on other
    open PRs, so the reconciler must run immediately on push to main."""
    on = _trigger_block(_workflow())
    assert "push" in on, "Missing push trigger (FAR-3606): conflicts are created when a batch lands on main"
    push = on["push"]
    assert isinstance(push, dict), "push trigger must scope its branches"
    assert push.get("branches") == ["main"], "push trigger must be scoped to the main branch"


def test_hourly_cron_fallback_coexists_with_the_push_trigger() -> None:
    """FAR-3606: the hourly cron stays as the fallback poller alongside the
    push trigger for conflicts the push path cannot see."""
    on = _trigger_block(_workflow())
    schedules = on.get("schedule")
    assert isinstance(schedules, list), "hourly cron fallback must remain alongside the push trigger"
    crons = [entry.get("cron") for entry in schedules]
    assert any(cron and cron.split() == ["17", "*", "*", "*", "*"] for cron in crons), "hourly fallback cron must keep its :17 cadence"
    assert "push" in on, "push trigger must coexist with the cron fallback"


def test_keeps_concurrency_and_permissions() -> None:
    """FAR-3606 adds a trigger; it must not drop the existing concurrency
    group or the token permissions the dispatch/comment steps rely on."""
    wf = _workflow()
    concurrency = wf.get("concurrency") or {}
    assert concurrency.get("group") == "pr-conflict-reconcile", "concurrency group lost"
    assert concurrency.get("cancel-in-progress") is True, "cancel-in-progress lost"
    permissions = wf.get("permissions") or {}
    assert permissions.get("actions") == "write", "actions: write permission missing"
    assert permissions.get("pull-requests") == "write", "pull-requests: write permission missing"
    assert permissions.get("contents") == "read", "contents: read permission missing"


# --- permissions ---


def test_has_actions_write_permission() -> None:
    raw = _raw()
    assert "actions: write" in raw, "actions: write permission missing"


# --- CONFLICTING filter ---


def test_filters_on_conflicting() -> None:
    raw = _raw()
    assert "CONFLICTING" in raw, "Does not filter on mergeable=CONFLICTING"


# --- Branch Fixer dispatch wiring ---


def test_dispatches_branch_fixer_by_name() -> None:
    """After FAR-807, the exact workflow name 'Fix: Farna Control Branch Fixer' is no
    longer referenced (the old gh run list dedup that cited it was removed).
    The dispatch step must still exist and reference 'Branch Fixer'."""
    raw = _raw()
    assert "Branch Fixer" in raw, "Does not reference Branch Fixer anywhere"


# --- Dispatch step must carry GH_TOKEN so the in-flight dedup `gh run list` auths ---
# (raw-string containment checks alone would not catch the dead-dedup runtime bug
#  flagged in review: a dispatch step without GH_TOKEN makes the dedup dead code)


def test_dispatch_step_sets_github_token() -> None:
    wf = _workflow()
    jobs = wf.get("jobs", {})
    dispatch_step = None
    for job in jobs.values():
        for step in job.get("steps", []):
            if step.get("name") == "Dispatch the Branch Fixer":
                dispatch_step = step
                break
        if dispatch_step is not None:
            break
    assert dispatch_step is not None, "Dispatch the Branch Fixer step missing"
    env = dispatch_step.get("env", {})
    assert "GH_TOKEN" in env, "Dispatch step env must set GH_TOKEN so the in-flight dedup `gh run list` can auth (FAR-805 review)"


# --- manual-delivery label honour ---


def test_mentions_manual_delivery_label() -> None:
    raw = _raw()
    assert "manual-delivery" in raw, "Does not reference manual-delivery label"


# --- cant-autofix label honour ---


def test_mentions_cant_autofix_label() -> None:
    raw = _raw()
    assert "cant-autofix" in raw, "Does not reference cant-autofix label"


# --- fail-open ::warning:: path ---


def test_fail_open_warning_path_exists() -> None:
    raw = _raw()
    assert "::warning::" in raw, "No fail-open ::warning:: path found"


# --- FAR-807: inert dedup replaced with fixer-commit recency signal ---


def test_no_inert_gh_run_list_dedup() -> None:
    """The old dedup used `gh run list --workflow "Fix: Farna Control Branch Fixer"` which
    never matched because the Branch Fixer is triggered via webhook, not GitHub
    Actions. This guard must be absent after FAR-807."""
    raw = _raw()
    assert "gh run list --workflow" not in raw, "Inert gh run list --workflow dedup still present (FAR-807)"


def _fixer_date_lookup_block() -> str:
    """Raw text of the fixer-commit lookup (from the identity env to the
    recency comparison)."""
    raw = _raw()
    marker = "FIXER_NAMES_JSON="
    start = raw.index(marker)
    rest = raw[start:]
    end = rest.index('if [ -n "$FIXER_DATE" ]')
    return rest[:end]


def _workflow_env(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")).get("env") or {}


def test_references_fixer_commit_signal() -> None:
    """FAR-3603: the dedup lookup must match the canonical Branch Fixer
    committer and its transitional legacy aliases, built from the shared
    workflow env rather than one hard-coded name."""
    block = _fixer_date_lookup_block()
    raw = _raw()
    assert "BRANCH_FIXER_CANONICAL_COMMITTER" in raw, "Workflow env must define the canonical committer identity"
    assert "BRANCH_FIXER_LEGACY_COMMITTERS" in raw, "Workflow env must define the transitional legacy aliases"
    assert "$BRANCH_FIXER_CANONICAL_COMMITTER" in raw, "The dedup lookup must read the canonical committer from env"
    assert "$BRANCH_FIXER_LEGACY_COMMITTERS" in raw, "The dedup lookup must read the legacy aliases from env"
    assert "select(${FIXER_MATCH})" in block, "Dedup query must match on the committer-name filter built from the identity env"
    assert "committer.date" in block, "Dedup query must still read the fixer commit's committer date"
    assert "--paginate --slurp" in block, "Dedup query must page the commit list so recent fixer commits are not hidden"
    assert "Could not read commits for PR #" in block, "A commit-list read failure must warn rather than fail silently"
    assert "skipping this PR this cycle" in block, "A commit-list read failure must skip the PR this cycle (fail-safe), not dispatch without the recency guard"
    assert "continue" in block, "the fail-safe path must skip the remaining dispatch for this PR"


def test_branch_fixer_committer_identity_matches_ci_workflow() -> None:
    """FAR-3603 contract: ci.yml and pr-conflict-reconcile.yml must agree on the
    canonical Branch Fixer committer and on the transitional legacy alias set,
    so the two workflows cannot count different commit populations."""
    ci_env = _workflow_env(CI_WORKFLOW)
    reconcile_env = _workflow_env(WORKFLOW)
    assert ci_env.get("BRANCH_FIXER_CANONICAL_COMMITTER") == "Branch Fixer Bot", "Canonical committer must be 'Branch Fixer Bot'"
    assert reconcile_env.get("BRANCH_FIXER_CANONICAL_COMMITTER") == ci_env.get("BRANCH_FIXER_CANONICAL_COMMITTER"), "Both workflows must use the same canonical committer"
    assert reconcile_env.get("BRANCH_FIXER_LEGACY_COMMITTERS") == ci_env.get("BRANCH_FIXER_LEGACY_COMMITTERS"), "Both workflows must carry the same legacy alias list"
    aliases = {part for part in str(ci_env.get("BRANCH_FIXER_LEGACY_COMMITTERS", "")).split(",") if part}
    assert aliases == {"modulo-branch-fixer", "Branch Fixer"}, "Legacy alias set drifted"
    assert ci_env.get("BRANCH_FIXER_CANONICAL_COMMITTER") not in aliases


def test_legacy_aliases_are_labelled_transitional() -> None:
    """FAR-3603: the aliases are transitional - kept only so commits authored
    under an old Branch Fixer name are still recognised until they age out of
    the recent commit history each workflow reads; both workflows must say so."""
    for path in (CI_WORKFLOW, WORKFLOW):
        raw = path.read_text(encoding="utf-8")
        assert "TRANSITIONAL" in raw, f"{path.name}: legacy aliases must be labelled transitional"
        assert "aged out" in raw, f"{path.name}: the removal condition (aged out of the 24h window) must be documented"


@pytest.mark.posix_only
def test_fixer_match_filter_covers_canonical_and_legacy_committers() -> None:
    """FAR-3603: execute the workflow's own FIXER_MATCH construction and prove
    the generated jq filter matches the canonical committer and both aliases
    while excluding an unrelated author."""
    lines = [line.strip() for line in _raw().splitlines() if line.strip().startswith(("FIXER_NAMES_JSON=", "FIXER_MATCH="))]
    assert len(lines) == 2, "expected the FIXER_NAMES_JSON and FIXER_MATCH lines in the lookup step"
    env = dict(os.environ)
    env.update({key: str(value) for key, value in _workflow_env(WORKFLOW).items()})
    script = "\n".join(lines) + '\nprintf "%s" "$FIXER_MATCH"\n'
    bash = shutil.which("bash") or "/bin/bash"
    built = subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a workflow-derived assert script
        [bash, "-c", script], env=env, capture_output=True, text=True, check=True, timeout=60
    )
    match = built.stdout.strip()
    assert match, "FIXER_MATCH must build a non-empty jq filter"
    commits = json.dumps(
        [
            {"commit": {"committer": {"name": "Branch Fixer Bot"}}},
            {"commit": {"committer": {"name": "modulo-branch-fixer"}}},
            {"commit": {"committer": {"name": "Branch Fixer"}}},
            {"commit": {"committer": {"name": "A Human"}}},
        ]
    )
    jq = shutil.which("jq") or "jq"
    counts = subprocess.run(  # noqa: S603 — fixed argv: jq with a filter built from this workflow
        [jq, f"[.[] | select({match})] | length"], input=commits, capture_output=True, text=True, check=True, timeout=60
    )
    assert counts.stdout.strip() == "3", f"FIXER_MATCH must match the canonical committer and both aliases, got {counts.stdout.strip()}"


def test_recency_window_constant_present() -> None:
    """The 30-minute recency window must be documented as a constant or comment
    so the guard's limits are honest."""
    raw = _raw()
    assert "30" in raw, "30-minute recency window constant/comment missing"


# --- FAR-1935: deterministic conflict fingerprint so duplicate dispatches
# --- dedupe in the Branch Fixer instead of launching a second run.


def test_dispatch_payload_includes_fingerprint() -> None:
    """FAR-1935: the dispatch payload MUST carry a ``fingerprint``, mirroring
    ci.yml's notify-pr-failure payload. Without it the Branch Fixer cannot
    dedupe repeat dispatches for the same conflict (observed on #1937, which
    was dispatched twice ~2h apart while the first run was still live)."""
    raw = _raw()
    assert "--arg fingerprint" in raw, "Dispatch payload omits --arg fingerprint (FAR-1935)"
    assert "fingerprint: $fingerprint" in raw, "Dispatch jq object omits the fingerprint key (FAR-1935)"


def test_fingerprint_is_keyed_on_pr_and_main_sha() -> None:
    """FAR-1935: the fingerprint must key on the conflicting state — the PR
    number and the tip of main. Same PR + same main = the SAME merge to
    reconcile = dedupe; main moved = a genuinely different merge = different
    fingerprint = allowed through."""
    raw = _raw()
    expected = 'FINGERPRINT="conflict|pr:${PR_NUM}|main:${MAIN_SHA}"'
    assert expected in raw, "Fingerprint shape is not conflict|pr:<n>|main:<sha> (FAR-1935)"


def test_resolves_main_sha_for_the_fingerprint() -> None:
    """FAR-1935: the main SHA the fingerprint keys on must be resolved by the
    workflow through the explicit GitHub API path, which does not depend on the
    checkout's state."""
    raw = _raw()
    assert "repos/farnalabs/farna-control/commits/main" in raw, "Workflow does not resolve the tip of main (FAR-1935)"
    assert "MAIN_SHA=" in raw, "Workflow never assigns MAIN_SHA (FAR-1935)"


# --- FAR-1956: conflict dispatches carry a structural taskKind marker so the
# --- Branch Fixer can select the conflict task profile (a single long attempt)
# --- rather than the CI-failure retry ladder. The distinction must be
# --- structural — never a prose match on failureDescription.


def test_dispatch_payload_includes_task_kind() -> None:
    """FAR-1956: the dispatch payload MUST carry ``taskKind: conflict``. The
    Branch Fixer reads it to branch its retry loop — a conflict task gets ONE
    long attempt (the observed conflicts need ~2800s, which the CI-failure
    ladder cannot give attempt 1), while a missing marker keeps the existing
    budget-aware ladder so older dispatches still work."""
    raw = _raw()
    assert '--arg taskKind "conflict"' in raw, "Dispatch payload omits --arg taskKind (FAR-1956)"
    assert "taskKind: $taskKind" in raw, "Dispatch jq object omits the taskKind key (FAR-1956)"


# --- FAR-1949: an undelivered Branch Fixer dispatch must leave a durable,
# --- PR-attributable signal on the PR. The "never SILENT" requirement is
# --- FAR-1939, but its legacy queue fallback only emitted ::error:: + exit 1;
# --- the durable-comment + marker pattern mirrors this workflow's own
# --- manual-delivery note ("Surface manual-delivery conflicts").


def _dispatch_step_block() -> str:
    """Raw text of the 'Dispatch the Branch Fixer' step, up to the next step.

    Scoping the containment checks below to this one step matters: the
    manual-delivery step already calls ``gh pr comment``, so a file-wide
    ``"gh pr comment" in raw`` check would pass even while the dispatch-failure
    arm posts nothing — exactly the FAR-1949 defect."""
    raw = _raw()
    marker = "- name: Dispatch the Branch Fixer"
    start = raw.index(marker)
    rest = raw[start + len(marker) :]
    end = rest.find("- name: ")
    return rest if end == -1 else rest[:end]


def test_dispatch_failure_posts_a_pr_comment() -> None:
    """FAR-1949: after the retries are exhausted the step must leave a durable
    comment on the affected PR. On 2026-10-17 the dispatch was refused (HTTP
    429, concurrent-run limit) and the conflicted PR carried nothing saying
    reconciliation had been attempted and refused."""
    block = _dispatch_step_block()
    assert 'gh pr comment "$PR_NUM"' in block, "Dispatch-failure arm must post a `gh pr comment` on the affected PR (FAR-1949)"


def test_dispatch_failure_comment_says_why_and_links_the_run() -> None:
    """FAR-1949: the comment must record why the fixer was never asked (the
    HTTP status / error detail) and link the run, so a conflicted PR is
    visibly stuck rather than silently stuck."""
    block = _dispatch_step_block()
    # "all 5 webhook attempts" was the hardcoded cap of the inline ladder this
    # workflow used before the shared scripts/dispatch_with_retry.sh took over
    # (FAR-2120 follow-up, PR #2133). The cap is now configurable
    # (DISPATCH_MAX_ATTEMPTS, default 8), so the message must not pin a number
    # — it states why by reporting the last HTTP status/detail instead.
    why = "could NOT dispatch the Branch Fixer for this PR: every webhook attempt failed (last HTTP ${LAST_HTTP}: ${DETAIL})"
    assert why in block, "Undelivered-notification body must state why (HTTP status) (FAR-1949)"
    assert "actions/runs/${{ github.run_id }}" in block, "Undelivered-notification body must carry the run URL (FAR-1949)"


def test_dispatch_failure_error_names_the_pr() -> None:
    """FAR-1949: the ::error:: must name the affected PR so the line is
    attributable rather than an anonymous count."""
    block = _dispatch_step_block()
    assert ("::error::Branch Fixer dispatch failed for PR #$PR_NUM (HTTP ${LAST_HTTP}: ${DETAIL}) after retries — this PR was never handed to the fixer.") in block, "Dispatch-failure ::error:: must name the affected PR (FAR-1949)"


def test_dispatch_failure_escalates_when_the_comment_fails() -> None:
    """FAR-1949: if the durable comment itself cannot be posted, that gap must
    not be silent — an escalated ::error:: names the PR."""
    block = _dispatch_step_block()
    assert "::error::PR #$PR_NUM: could not post the undelivered-notification comment either" in block, "Missing escalated ::error:: for a failed undelivered-notification comment (FAR-1949)"


def test_dispatch_failure_keeps_the_loud_failure_and_can_comment() -> None:
    """FAR-1949: the durable comment is the fix, but the loud failure and the
    credentials that make the comment possible must both survive. The retry
    count/backoff are unchanged; the step must still exit 1, the step env must
    still carry GH_TOKEN, and the token must still be granted
    ``pull-requests: write``. The first assertion is new (it fails before the
    change); the rest are retained invariants pinned alongside it."""
    block = _dispatch_step_block()
    assert "this PR was never handed to the fixer." in block
    assert "exit 1" in block, "Dispatch-failure arm must still exit 1 (FAR-1949)"
    assert "GH_TOKEN" in block, "Dispatch step env must keep GH_TOKEN for the comment (FAR-1949)"
    assert "pull-requests: write" in _raw(), "pull-requests: write permission missing (FAR-1949)"


def test_dispatch_failure_comment_is_idempotent_via_marker() -> None:
    """FAR-1949 review: this reconciler fires hourly, so a
    persistently failing webhook (e.g. a sustained 429) must not post a fresh
    undelivered-dispatch comment on every cycle. The note must carry an HTML
    marker and be skipped when that marker already exists — the same
    idempotency the manual-delivery note in this workflow uses."""
    block = _dispatch_step_block()
    assert "<!-- pr-conflict-reconciler:undelivered-dispatch -->" in block, "Undelivered-dispatch comment must carry a dedup marker (FAR-1949 review)"
    assert 'gh pr view "$PR_NUM" --repo farnalabs/farna-control --json comments' in block, "Undelivered-dispatch arm must check for an existing marker comment (FAR-1949 review)"
    assert "UNDELIVERED_MARKER" in block, "Marker must be used in the jq existence check (FAR-1949 review)"
    assert "already carries an undelivered-dispatch note" in block, "Undelivered-dispatch arm must skip reposting when the marker exists (FAR-1949 review)"


def test_dispatch_failure_escalation_names_the_comment_failure_separately() -> None:
    """FAR-1949 review: the escalated ::error:: must distinguish the COMMENT
    failure from the webhook failure. Appending the webhook's HTTP status next
    to the comment failure made a reader misattribute it as the reason the
    comment could not be posted."""
    block = _dispatch_step_block()
    assert "comment post failed" in block, "Escalated ::error:: must name the comment failure (FAR-1949 review)"
    assert "the dispatch failure was webhook HTTP" in block, "Escalated ::error:: must label the webhook status as the dispatch failure (FAR-1949 review)"


# --- FAR-3825: approved conflicts belong to the Batch Merge conflict stage; ---
# --- not-yet-approved conflicts are dispatched under a bounded per-PR      ---
# --- cooldown recorded as an idempotent marker comment.                   ---
#
# These tests EXECUTE the workflow's own detect and dispatch step scripts
# against a fake `gh` on PATH and a fake scripts/dispatch_with_retry.sh, so
# the jq filters, the API field request and the cooldown logic are observed
# running rather than matched as source substrings.

_HEAD_SHA = "a" * 40
_OTHER_HEAD_SHA = "b" * 40
_COOLDOWN_MARKER_TEMPLATE = "<!-- pr-conflict-reconciler:dispatch-cooldown head:{head} at:{at} -->"


def _step_run(step_name: str) -> str:
    wf = _workflow()
    for job in (wf.get("jobs") or {}).values():
        for step in job.get("steps", []):
            if step.get("name") == step_name:
                return str(step.get("run", ""))
    raise AssertionError(f"step {step_name!r} not found in pr-conflict-reconcile.yml")


def _materialize_step_script(tmp_path: Path, step_name: str) -> Path:
    """Write one step's bash into tmp_path the way the runner hands it to bash:
    `${{ ... }}` expressions substituted, and the /tmp scratch paths rebased into
    tmp_path so a test run cannot collide with another process."""
    script = re.sub(r"\$\{\{[^}]*\}\}", "github-expression", _step_run(step_name))
    script = script.replace("/tmp/", f"{tmp_path}/")
    path = tmp_path / "step.sh"
    path.write_text(script, encoding="utf-8")
    return path


#: A fake `gh` answering every call the detect and dispatch steps make from
#: environment-supplied fixtures, logging every invocation to FAKE_GH_LOG.
_FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_GH_LOG}"
case "$1" in
  pr)
    case "$2" in
      list) cat "${FAKE_OPEN_PRS_JSON}" ;;
      view)
        if [ "${FAKE_PR_VIEW_RC:-0}" != "0" ]; then
          echo "simulated gh pr view failure" >&2
          exit "${FAKE_PR_VIEW_RC}"
        fi
        cat "${FAKE_COMMENTS_JSON}"
        ;;
      comment)
        shift 2
        while [ "$#" -gt 0 ]; do
          if [ "$1" = "--body" ]; then
            printf '%s' "$2" > "${FAKE_COMMENT_BODY_FILE:-/dev/null}"
            shift 2
          else
            shift
          fi
        done
        exit "${FAKE_COMMENT_RC:-0}"
        ;;
      *) echo "unexpected gh pr invocation: $*" >&2; exit 99 ;;
    esac
    ;;
  api)
    case "$2" in
      repos/farnalabs/farna-control/commits/main) printf '%s\\n' "${FAKE_MAIN_SHA}" ;;
      --paginate) printf '%s\\n' "[[]]" ;;
      /repos/farnalabs/farna-control/pulls/*) printf '%s\\n' "${FAKE_HEAD_SHA}" ;;
      *) echo "unexpected gh api invocation: $*" >&2; exit 99 ;;
    esac
    ;;
  *) echo "unexpected gh invocation: $*" >&2; exit 99 ;;
esac
"""

#: Stands in for scripts/dispatch_with_retry.sh: records the payload and
#: succeeds, so the step's post-dispatch marker logic is what gets exercised.
_FAKE_DISPATCH_SCRIPT = """#!/usr/bin/env bash
printf 'dispatch\\n' >> "${FAKE_DISPATCH_LOG}"
printf '%s' "${DISPATCH_BODY:-}" > "${FAKE_DISPATCH_LOG}.payload"
exit 0
"""


def _install_fake_gh(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)


def _install_stub_dispatch_script(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    (scripts_dir / "dispatch_with_retry.sh").write_text(_FAKE_DISPATCH_SCRIPT, encoding="utf-8")


def _step_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({key: str(value) for key, value in _workflow_env(WORKFLOW).items()})
    env.update(
        {
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "GH_TOKEN": "test-token",
            "DISPATCH_URL": "https://example.invalid/webhook",
            "DISPATCH_SECRET": "test-secret",
            "DISPATCH_LABEL": "Farna Control Branch Fixer",
            "GITHUB_OUTPUT": str(tmp_path / "github_output.txt"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "github_summary.md"),
            "FAKE_GH_LOG": str(tmp_path / "gh_calls.log"),
            "FAKE_DISPATCH_LOG": str(tmp_path / "dispatch_calls.log"),
            "FAKE_COMMENT_BODY_FILE": str(tmp_path / "posted_comment_body.txt"),
            "FAKE_MAIN_SHA": "m" * 40,
            "FAKE_HEAD_SHA": _HEAD_SHA,
            "FAKE_OPEN_PRS_JSON": str(tmp_path / "open_prs_fixture.json"),
            "FAKE_COMMENTS_JSON": str(tmp_path / "comments.json"),
        }
    )
    env.update(overrides)
    return env


def _run_step(tmp_path: Path, step_name: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script_path = _materialize_step_script(tmp_path, step_name)
    bash = shutil.which("bash") or "/bin/bash"
    return subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a workflow-derived script
        [bash, str(script_path)], cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=120
    )


def _open_pr(
    number: int,
    head: str,
    mergeable: str = "CONFLICTING",
    draft: bool = False,
    labels: tuple[str, ...] = (),
    review_decision: str = "",
    base_ref_name: str = "main",
) -> dict:
    return {
        "number": number,
        "headRefName": head,
        "baseRefName": base_ref_name,
        "mergeable": mergeable,
        "isDraft": draft,
        "labels": [{"name": name} for name in labels],
        "reviewDecision": review_decision,
    }


_OPEN_PRS_FIXTURE = [
    _open_pr(501, "feat/approved-conflict", review_decision="APPROVED"),
    _open_pr(502, "feat/changes-requested-conflict", review_decision="CHANGES_REQUESTED"),
    _open_pr(503, "feat/manual-delivery-conflict", labels=("manual-delivery",), review_decision="REVIEW_REQUIRED"),
    _open_pr(504, "feat/approved-manual-delivery-conflict", labels=("manual-delivery",), review_decision="APPROVED"),
    _open_pr(505, "feat/unreviewed-conflict"),
    _open_pr(506, "feat/mergeable", mergeable="MERGEABLE", review_decision="APPROVED"),
    _open_pr(507, "feat/draft-conflict", draft=True, review_decision="CHANGES_REQUESTED"),
    _open_pr(508, "feat/approved-stacked-conflict", review_decision="APPROVED", base_ref_name="feat/stack-parent"),
]


def _run_detect(tmp_path: Path, fixture: list[dict]) -> tuple[subprocess.CompletedProcess[str], list[dict], list[dict], str]:
    _install_fake_gh(tmp_path)
    (tmp_path / "open_prs_fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
    result = _run_step(tmp_path, "Find conflicted open PRs", _step_env(tmp_path))
    assert result.returncode == 0, result.stderr
    dispatch = json.loads((tmp_path / "dispatch_prs.json").read_text(encoding="utf-8"))
    notify = json.loads((tmp_path / "notify_prs.json").read_text(encoding="utf-8"))
    summary = (tmp_path / "github_summary.md").read_text(encoding="utf-8")
    return result, dispatch, notify, summary


@pytest.mark.posix_only
def test_detect_defers_only_matching_approved_conflicts_and_routes_the_rest(tmp_path: Path) -> None:
    """FAR-3825: only an APPROVED, main-based, non-hold-labelled conflicting PR is
    deferred to Batch Merge. An approved manual-delivery conflict goes to the
    human notify path; an approved stacked conflict is dispatched; not-yet-
    approved conflicts are dispatched; the detect step asks the API for
    baseRefName and reviewDecision."""
    _, dispatch, notify, summary = _run_detect(tmp_path, _OPEN_PRS_FIXTURE)

    assert [pr["number"] for pr in dispatch] == [508, 505, 502], "approved stacked #508 and not-yet-approved #505/#502 are dispatched (newest first); only the main-based approved #501 is deferred"
    assert [pr["number"] for pr in notify] == [504, 503], "approved manual-delivery #504 must reach the human notify path, not be silently dropped"

    assert "Batch Merge conflict stage" in summary, "the summary must name the Batch Merge conflict stage as the owner of deferred conflicts"
    assert "| Deferred to Batch Merge | 1 |" in summary, "only the main-based approved #501 is deferred; unapproved conflicts must not be"
    deferred_section = summary.split("### Approved conflicts (owned by the Batch Merge conflict stage", 1)[1].split("### ", 1)[0]
    assert "PR #501" in deferred_section
    assert "PR #502" not in deferred_section
    assert "PR #504" not in deferred_section
    assert "PR #505" not in deferred_section
    assert "PR #508" not in deferred_section
    not_deferrable_section = summary.split("### Approved conflicts NOT deferrable to Batch Merge", 1)[1].split("### ", 1)[0]
    assert "PR #504" in not_deferrable_section
    assert "PR #508" in not_deferrable_section
    assert "PR #502" not in not_deferrable_section

    for header in ("Dispatched to Branch Fixer", "Notified (human", "Deferred to Batch Merge", "not deferrable here"):
        assert header in summary, f"the summary must distinguish {header!r}"

    gh_calls = (tmp_path / "gh_calls.log").read_text(encoding="utf-8")
    assert "--json number,headRefName,baseRefName,mergeable,isDraft,labels,reviewDecision" in gh_calls, "the detect step must request baseRefName and reviewDecision from gh pr list"


@pytest.mark.posix_only
def test_approved_stacked_conflict_is_dispatched_not_deferred(tmp_path: Path) -> None:
    """FAR-3825: Batch Merge excludes a conflicting stack member whole-stack, so
    an APPROVED conflict whose base is another branch must not be deferred."""
    _, dispatch, notify, summary = _run_detect(
        tmp_path,
        [_open_pr(601, "feat/approved-stacked", review_decision="APPROVED", base_ref_name="feat/stack-parent")],
    )
    assert [pr["number"] for pr in dispatch] == [601], "an approved stacked conflict must be dispatched by this workflow"
    assert not notify
    assert "Deferred to Batch Merge" in summary
    assert "| Deferred to Batch Merge | 0 |" in summary, "a stacked conflict must not be counted as deferred"
    assert "### Approved conflicts (owned by the Batch Merge conflict stage" not in summary


@pytest.mark.posix_only
def test_approved_main_based_conflict_is_deferred_and_reported_merge_queue_owned(tmp_path: Path) -> None:
    """FAR-3825: the Batch Merge conflict stage can own an APPROVED main-based
    conflict, so this workflow reports it instead of dispatching or notifying."""
    _, dispatch, notify, summary = _run_detect(
        tmp_path,
        [_open_pr(602, "feat/approved-main", review_decision="APPROVED", base_ref_name="main")],
    )
    assert not dispatch, "a deferred approved conflict must not be dispatched"
    assert not notify, "a deferred approved conflict must not get the manual-delivery note"
    assert "| Deferred to Batch Merge | 1 |" in summary
    deferred_section = summary.split("### Approved conflicts (owned by the Batch Merge conflict stage", 1)[1]
    assert "PR #602" in deferred_section


@pytest.mark.posix_only
def test_approved_main_based_stack_root_conflict_is_dispatched_not_deferred(tmp_path: Path) -> None:
    """FAR-3825: Batch Merge excludes a whole stack, including a main-based root
    another open PR is based on, so such a conflicting root must be dispatched."""
    _, dispatch, notify, summary = _run_detect(
        tmp_path,
        [
            _open_pr(604, "feat/stack-root", review_decision="APPROVED"),
            _open_pr(605, "feat/stack-child", review_decision="CHANGES_REQUESTED", base_ref_name="feat/stack-root"),
        ],
    )
    assert [pr["number"] for pr in dispatch] == [605, 604], "both the stack root and its unapproved child must be dispatched"
    assert not notify
    assert "| Deferred to Batch Merge | 0 |" in summary, "a stack root is not deferrable to Batch Merge"
    not_deferrable_section = summary.split("### Approved conflicts NOT deferrable to Batch Merge", 1)[1]
    assert "PR #604" in not_deferrable_section


@pytest.mark.posix_only
def test_approved_manual_delivery_conflict_is_notified_not_deferred(tmp_path: Path) -> None:
    """FAR-3825: Batch Merge skips hold-labelled PRs, so an APPROVED
    manual-delivery conflict must take this workflow's human notify path."""
    _, dispatch, notify, summary = _run_detect(
        tmp_path,
        [_open_pr(603, "feat/approved-manual-delivery", labels=("manual-delivery",), review_decision="APPROVED")],
    )
    assert not dispatch
    assert [pr["number"] for pr in notify] == [603], "an approved manual-delivery conflict must be notified, never deferred"
    assert "| Deferred to Batch Merge | 0 |" in summary
    assert "| Notified (human — manual-delivery) | 1 |" in summary


def _cooldown_marker(head: str, at_epoch: int) -> str:
    return _COOLDOWN_MARKER_TEMPLATE.format(head=head, at=at_epoch) + "\nBranch Fixer dispatched to reconcile this PR's merge conflict with `origin/main`."


def _prepare_dispatch_step(tmp_path: Path, comments: list[str], pr_numbers: tuple[int, ...] = (700,)) -> None:
    _install_fake_gh(tmp_path)
    _install_stub_dispatch_script(tmp_path)
    (tmp_path / "dispatch_prs.json").write_text(
        json.dumps([{"number": number, "headRefName": f"feat/pr-{number}"} for number in pr_numbers]),
        encoding="utf-8",
    )
    (tmp_path / "comments.json").write_text(
        json.dumps({"comments": [{"body": body} for body in comments]}),
        encoding="utf-8",
    )


def _run_dispatch_step(tmp_path: Path, **env_overrides: str) -> subprocess.CompletedProcess[str]:
    return _run_step(tmp_path, "Dispatch the Branch Fixer", _step_env(tmp_path, **env_overrides))


@pytest.mark.posix_only
def test_cooldown_marker_suppresses_repeat_dispatch_for_the_same_head(tmp_path: Path) -> None:
    """FAR-3825: a fresh cooldown marker naming the PR's current head SHA skips
    that PR, so a PR that stays conflicted is not re-dispatched on every push to
    main."""
    _prepare_dispatch_step(tmp_path, comments=[_cooldown_marker(_HEAD_SHA, int(time.time()) - 60)])
    result = _run_dispatch_step(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "FAR-3825 cooldown" in result.stdout, "the skip must say it was the cooldown"
    assert not (tmp_path / "dispatch_calls.log").exists(), "a fresh cooldown marker must prevent the dispatch"
    assert "skipped=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")
    assert "pr comment" not in (tmp_path / "gh_calls.log").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_cooldown_allows_dispatch_once_the_marker_is_stale_and_records_a_new_marker(tmp_path: Path) -> None:
    """FAR-3825: the cooldown is bounded - a marker older than the window no
    longer suppresses dispatch, and the new dispatch records its own marker."""
    cooldown_seconds = int(_workflow_env(WORKFLOW)["CONFLICT_DISPATCH_COOLDOWN_MINUTES"]) * 60
    stale_at = int(time.time()) - cooldown_seconds - 60
    _prepare_dispatch_step(tmp_path, comments=[_cooldown_marker(_HEAD_SHA, stale_at)])
    result = _run_dispatch_step(tmp_path)
    assert result.returncode == 0, result.stderr
    dispatch_calls = (tmp_path / "dispatch_calls.log").read_text(encoding="utf-8").strip().splitlines()
    assert len(dispatch_calls) == 1, "a stale cooldown marker must not suppress dispatch"
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")
    gh_calls = (tmp_path / "gh_calls.log").read_text(encoding="utf-8")
    assert "pr comment 700 --repo farnalabs/farna-control" in gh_calls, "the dispatch must record a cooldown marker comment"
    assert f"head:{_HEAD_SHA}" in gh_calls, "the new marker must name the dispatched head SHA"


@pytest.mark.posix_only
def test_cooldown_does_not_suppress_a_new_head(tmp_path: Path) -> None:
    """FAR-3825: the marker is keyed on the PR head, so a push (a new head SHA)
    dispatches fresh immediately even inside the window."""
    _prepare_dispatch_step(tmp_path, comments=[_cooldown_marker(_OTHER_HEAD_SHA, int(time.time()) - 60)])
    result = _run_dispatch_step(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dispatch_calls.log").exists(), "a marker for a different head must not suppress dispatch"
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_cooldown_marker_written_by_the_step_suppresses_the_next_cycle(tmp_path: Path) -> None:
    """FAR-3825: the marker the step WRITES is the marker the step READS - a
    second cycle fed the first cycle's posted comment skips the PR."""
    _prepare_dispatch_step(tmp_path, comments=[])
    first = _run_dispatch_step(tmp_path)
    assert first.returncode == 0, first.stderr
    posted_body = (tmp_path / "posted_comment_body.txt").read_text(encoding="utf-8")
    assert f"<!-- pr-conflict-reconciler:dispatch-cooldown head:{_HEAD_SHA}" in posted_body, "the posted marker must carry the dispatched head SHA in the format the cooldown read parses"

    # Second cycle: the comment the first cycle posted is now a comment on the PR.
    (tmp_path / "comments.json").write_text(json.dumps({"comments": [{"body": posted_body}]}), encoding="utf-8")
    (tmp_path / "dispatch_calls.log").unlink()
    (tmp_path / "github_output.txt").unlink()
    second = _run_dispatch_step(tmp_path)
    assert second.returncode == 0, second.stderr
    assert "FAR-3825 cooldown" in second.stdout
    assert not (tmp_path / "dispatch_calls.log").exists(), "the marker written by the first cycle must suppress the second"
    assert "skipped=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_future_dated_cooldown_marker_does_not_suppress_dispatch(tmp_path: Path) -> None:
    """FAR-3825: a marker timestamped in the future (clock skew or a forged
    comment) must never suppress dispatch, and the ignore must be loud."""
    _prepare_dispatch_step(tmp_path, comments=[_cooldown_marker(_HEAD_SHA, int(time.time()) + 3600)])
    result = _run_dispatch_step(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "future-dated FAR-3825 dispatch-cooldown marker" in result.stdout
    assert (tmp_path / "dispatch_calls.log").exists(), "a future-dated marker must not suppress dispatch"
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_cooldown_marker_read_failure_is_loud_and_still_dispatches(tmp_path: Path) -> None:
    """FAR-3825 (FAR-528 fail-open): failing to read the marker comment must not
    block the dispatch, and must be loud rather than silent."""
    _prepare_dispatch_step(tmp_path, comments=[])
    result = _run_dispatch_step(tmp_path, FAKE_PR_VIEW_RC="1")
    assert result.returncode == 0, result.stderr
    assert "::warning::Could not read comments for PR #700" in result.stdout
    assert "dispatching without the cooldown guard" in result.stdout
    assert (tmp_path / "dispatch_calls.log").exists(), "a marker read failure must not block dispatch"
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_cooldown_marker_write_failure_is_loud_and_does_not_undo_the_dispatch(tmp_path: Path) -> None:
    """FAR-3825 (FAR-1949 loudness): the marker comment is written AFTER the
    dispatch, so a comment failure must neither fail the run nor hide itself."""
    _prepare_dispatch_step(tmp_path, comments=[])
    result = _run_dispatch_step(tmp_path, FAKE_COMMENT_RC="1")
    assert result.returncode == 0, result.stderr
    assert "::warning::PR #700: the Branch Fixer was dispatched, but the FAR-3825 dispatch-cooldown marker comment could not be posted" in result.stdout
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_malformed_cooldown_window_is_loud_and_disables_the_cooldown(tmp_path: Path) -> None:
    """FAR-3825: a malformed CONFLICT_DISPATCH_COOLDOWN_MINUTES must not wedge or
    silently disable the cooldown - it warns and proceeds without the cooldown."""
    _prepare_dispatch_step(tmp_path, comments=[])
    result = _run_dispatch_step(tmp_path, CONFLICT_DISPATCH_COOLDOWN_MINUTES="soon")
    assert result.returncode == 0, result.stderr
    assert "::warning::CONFLICT_DISPATCH_COOLDOWN_MINUTES is not a whole number of minutes" in result.stdout
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_leading_zero_cooldown_window_is_loud_and_disables_the_cooldown(tmp_path: Path) -> None:
    """A leading-zero value must not reach bash arithmetic as octal."""
    _prepare_dispatch_step(tmp_path, comments=[])
    result = _run_dispatch_step(tmp_path, CONFLICT_DISPATCH_COOLDOWN_MINUTES="090")
    assert result.returncode == 0, result.stderr
    assert "::warning::CONFLICT_DISPATCH_COOLDOWN_MINUTES is not a whole number of minutes" in result.stdout
    assert "dispatched=1" in (tmp_path / "github_output.txt").read_text(encoding="utf-8")


def test_cooldown_window_is_a_named_workflow_env() -> None:
    """FAR-3825: the cooldown window is a named workflow env rather than a magic
    literal buried in the shell, and the dispatch step uses it."""
    env = _workflow_env(WORKFLOW)
    window = env.get("CONFLICT_DISPATCH_COOLDOWN_MINUTES")
    assert window is not None, "the per-PR conflict-dispatch cooldown window must be a named workflow env"
    assert str(window).isdigit(), "the cooldown window must be a whole number of minutes"
    assert int(str(window)) > 0
    step = _step_run("Dispatch the Branch Fixer")
    assert "CONFLICT_DISPATCH_COOLDOWN_MINUTES" in step
    assert "dispatch-cooldown" in step
