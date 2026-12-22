"""Behavioural tests for ``pr-review.yml``'s ``Set PR details`` step (FAR-2111/FAR-3067).

``Set PR details`` is the single place that decides whether a review is
dispatched at all: it resolves the PR for whichever event fired and applies the
gates (draft, ``manual-delivery`` label) before every later step can act.

FAR-2111 added an early dispatch so a review starts with product CI instead of
behind it. FAR-3067 replaced that dispatch's ``pull_request_target`` trigger —
which never started (every PR got a zero-second ``startup_failure`` on it) —
with a ``workflow_run`` on ``in_progress``. Both automatic paths (the early
``in_progress`` and the post-CI ``completed``) are ``workflow_run`` events, so
they share ONE resolution block, and the gates are load-bearing on both: a
``manual-delivery`` PR must not be auto-reviewed, and a draft must not be
reviewed early (the ``completed`` dispatch still reviews it).

These tests run the step's REAL ``run:`` block under ``bash -eo pipefail`` with a
stubbed ``gh``, so a gate that is bypassed, duplicated or wedged inside one event
branch fails here rather than in production.

The structural companion
(``tests/architecture/test_workflow_structure.py``) pins the trigger and the
shape of the gates; this module pins their behaviour.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

#: This module executes the step's real ``run:`` block under a POSIX shell with a
#: stubbed ``gh`` placed first on PATH — it needs executable-bit semantics and a
#: PATH the shell can read. The platform gate lives in ``backend/tests/conftest.py``
#: (``POSIX_ONLY_MARKER``); Linux CI executes this suite for real.
pytestmark = pytest.mark.posix_only

PR_REVIEW_WORKFLOW = Path(".github") / "workflows" / "pr-review.yml"
JOB_NAME = "Trigger Farna Control PR Review"
STEP_NAME = "Set PR details"

_EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")

#: Every GitHub expression this step interpolates, with the value used when a
#: case does not override it. An unmapped expression is a deliberate failure: the
#: test must never silently run a half-rendered script when the step changes.
_DEFAULT_EXPRESSIONS = {
    "github.token": "ghs_test_token",
    "github.repository": "farnalabs/modulo",
    "github.event_name": "workflow_dispatch",
    # The ``workflow_run`` activity type: ``in_progress`` (early) or
    # ``completed`` (post-CI). Empty for a manual dispatch, which never reads it.
    "github.event.action": "",
    "inputs.pr_number": "",
    "inputs.head_sha": "",
    "inputs.head_branch": "",
    "github.event.client_payload.pr_number": "",
    "github.event.client_payload.head_sha": "",
    "github.event.client_payload.head_branch": "",
    "github.event.workflow_run.head_sha": "",
    "github.event.workflow_run.head_branch": "",
}

#: The stub answers the step's ``gh api`` reads from its environment, keyed by
#: the ``--jq`` program or the API path in the call, so one stub serves every API
#: surface the step uses (PR lookup by commit, the combined PR read, labels).
#: The combined PR read returns a JSON object because the step pipes it through
#: ``jq``; the stub composes it from the same values the case describes.
_GH_STUB = """#!/usr/bin/env bash
set -u
{
  for arg in "$@"; do printf '%s\\n' "$arg"; done
  printf '%s\\n' "====="
} >> "${STUB_DIR}/gh_args.log"
joined=" $* "
if printf '%s' "$joined" | grep -q 'labels\\[\\]\\.name'; then printf '%s' "${STUB_LABELS:-}"; exit 0; fi
if printf '%s' "$joined" | grep -q '/commits/.*/pulls'; then printf '%s' "${STUB_PR_FOR_SHA:-}"; exit 0; fi
if printf '%s' "$joined" | grep -q '\\.draft'; then
  printf '{"head_sha":"%s","head_ref":"%s","draft":%s}' "${STUB_PR_HEAD_SHA:-}" "${STUB_PR_HEAD_REF:-}" "${STUB_PR_DRAFT:-false}"
  exit 0
fi
if printf '%s' "$joined" | grep -q '\\.head_branch'; then
  printf '{"head_sha":"%s","head_branch":"%s"}' "${STUB_PR_HEAD_SHA:-}" "${STUB_PR_HEAD_REF:-}"
  exit 0
fi
printf ''
exit 0
"""


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / PR_REVIEW_WORKFLOW).exists():
            return parent
    raise RuntimeError(f"Could not locate {PR_REVIEW_WORKFLOW} from the test path")


def _render(value: str, overrides: dict[str, str]) -> str:
    values = {**_DEFAULT_EXPRESSIONS, **overrides}

    def substitute(match: re.Match[str]) -> str:
        expression = match.group(1)
        if expression not in values:
            raise AssertionError(f"Unmapped GitHub expression {expression!r} in pr-review.yml — add it to _DEFAULT_EXPRESSIONS so the step stays executable under test")
        return values[expression]

    return _EXPRESSION.sub(substitute, value)


class StepRun(NamedTuple):
    """The observed result of executing the real step."""

    exit_code: int
    stdout: str
    stderr: str
    outputs: dict[str, str]
    gh_calls: str


def _step() -> dict:
    workflow = yaml.safe_load((_repo_root() / PR_REVIEW_WORKFLOW).read_text(encoding="utf-8"))
    for step in workflow["jobs"]["trigger-modulo-review"]["steps"]:
        if step.get("name") == STEP_NAME:
            return step
    raise AssertionError(f"pr-review.yml job {JOB_NAME!r} has no step named {STEP_NAME!r}")


def _run_step(tmp_path: Path, **expressions: str) -> StepRun:
    """Execute the real ``Set PR details`` step.

    ``expressions`` overrides the GitHub-expression values (see
    ``_DEFAULT_EXPRESSIONS``); ``gh`` is stubbed and answers from the same map,
    so a case describes one event end-to-end.
    """
    step = _step()
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    gh_path = bin_dir / "gh"
    gh_path.write_text(_GH_STUB, encoding="utf-8")
    gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    script = tmp_path / "set-pr-details.sh"
    script.write_text(_render(step["run"], expressions), encoding="utf-8")
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")

    env = dict(os.environ)
    env.update({key: _render(str(value), expressions) for key, value in (step.get("env") or {}).items()})
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["GITHUB_OUTPUT"] = str(output_file)
    env["STUB_DIR"] = str(stub_dir)
    env["STUB_LABELS"] = str(expressions.get("gh_labels", ""))
    env["STUB_PR_FOR_SHA"] = str(expressions.get("gh_pr_for_sha", ""))
    env["STUB_PR_HEAD_SHA"] = str(expressions.get("gh_current_sha", ""))
    env["STUB_PR_HEAD_REF"] = str(expressions.get("gh_head_ref", ""))
    env["STUB_PR_DRAFT"] = str(expressions.get("gh_draft", "false"))

    bash = shutil.which("bash") or "/bin/bash"
    completed = subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a test-written script path
        [bash, "-eo", "pipefail", str(script)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=_repo_root(),
        timeout=120,
    )
    outputs: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            outputs[key] = value
    gh_calls = (stub_dir / "gh_args.log").read_text(encoding="utf-8") if (stub_dir / "gh_args.log").exists() else ""
    return StepRun(completed.returncode, completed.stdout, completed.stderr, outputs, gh_calls)


# --- The early path: product CI started (``in_progress``) --------------------


def test_early_event_resolves_the_pr_from_the_head_sha(tmp_path: Path) -> None:
    """A ready PR's starting product-CI run resolves the PR and dispatches at once.

    This is what lets the review start in minutes instead of after the ~50-minute
    product-CI run: the ``workflow_run`` payload carries the triggering run's
    ``head_sha``, so the open PR for that commit is resolved immediately. The
    payload has no ``pull_request`` object (and so no ``pull_request.draft``
    flag), which is why the draft gate reads ``.draft`` from the resolved PR.
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "in_progress",
            "github.event.workflow_run.head_sha": "a" * 40,
            "github.event.workflow_run.head_branch": "deliver/far-2246",
            "gh_pr_for_sha": "2246",
            "gh_current_sha": "a" * 40,
            "gh_head_ref": "deliver/far-2246",
            "gh_labels": "changelog: feature,agent-generated",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "true"
    assert run.outputs["pr_number"] == "2246"
    assert run.outputs["head_sha"] == "a" * 40
    assert run.outputs["head_branch"] == "deliver/far-2246"
    assert f"/commits/{'a' * 40}/pulls" in run.gh_calls


def test_early_event_does_not_review_a_draft(tmp_path: Path) -> None:
    """An ``in_progress`` run for a draft PR is not reviewed early.

    A draft is work in progress, so no reviewer slot is spent on it; the
    ``completed`` dispatch reviews it once CI finishes, so nothing is stranded.
    ``in_progress`` fires for a draft too — the payload carries no draft flag,
    so the gate reads it from the resolved PR.
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "in_progress",
            "github.event.workflow_run.head_sha": "b" * 40,
            "github.event.workflow_run.head_branch": "wip/thing",
            "gh_pr_for_sha": "2300",
            "gh_current_sha": "b" * 40,
            "gh_head_ref": "wip/thing",
            "gh_draft": "true",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "false"
    assert "draft" in run.stdout


def test_early_event_skips_a_manual_delivery_pr(tmp_path: Path) -> None:
    """A ``manual-delivery`` PR must not be auto-reviewed on the early path.

    The gate is shared by both ``workflow_run`` paths; shipping the early
    dispatch without it is the defect (a PR a human is driving manually would be
    auto-reviewed the moment product CI starts).
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "in_progress",
            "github.event.workflow_run.head_sha": "c" * 40,
            "github.event.workflow_run.head_branch": "fix/manual",
            "gh_pr_for_sha": "2301",
            "gh_current_sha": "c" * 40,
            "gh_head_ref": "fix/manual",
            "gh_labels": "agent-generated,manual-delivery",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "false"
    assert "manual-delivery label" in run.stdout
    assert "labels[].name" in run.gh_calls


# --- The completion path keeps working, gates included ------------------------


def test_completion_event_resolves_the_pr_from_the_head_sha(tmp_path: Path) -> None:
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "completed",
            "github.event.workflow_run.head_sha": "d" * 40,
            "github.event.workflow_run.head_branch": "deliver/far-1",
            "gh_pr_for_sha": "101",
            "gh_current_sha": "d" * 40,
            "gh_head_ref": "deliver/far-1",
            "gh_labels": "agent-generated",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "true"
    assert run.outputs["pr_number"] == "101"
    assert run.outputs["head_sha"] == "d" * 40
    assert run.outputs["head_branch"] == "deliver/far-1"


def test_completion_event_reviews_a_draft_the_early_path_skipped(tmp_path: Path) -> None:
    """A ``completed`` run reviews a draft the early ``in_progress`` path withheld.

    The draft skip is scoped to the early path: a draft must still be reviewed
    once product CI finishes, or a draft CI run is never reviewed at all.
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "completed",
            "github.event.workflow_run.head_sha": "9" * 40,
            "github.event.workflow_run.head_branch": "wip/thing",
            "gh_pr_for_sha": "105",
            "gh_current_sha": "9" * 40,
            "gh_head_ref": "wip/thing",
            "gh_draft": "true",
            "gh_labels": "agent-generated",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "true"
    assert run.outputs["pr_number"] == "105"
    assert run.outputs["head_sha"] == "9" * 40
    assert run.outputs["head_branch"] == "wip/thing"


def test_completion_event_still_skips_a_manual_delivery_pr(tmp_path: Path) -> None:
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "completed",
            "github.event.workflow_run.head_sha": "e" * 40,
            "gh_pr_for_sha": "102",
            "gh_current_sha": "e" * 40,
            "gh_head_ref": "fix/manual",
            "gh_labels": "manual-delivery",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "false"
    assert "manual-delivery label" in run.stdout


def test_completion_event_still_skips_a_superseded_run(tmp_path: Path) -> None:
    """The older CI run's completion must not review a head that has since moved."""
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "completed",
            "github.event.workflow_run.head_sha": "f" * 40,
            "gh_pr_for_sha": "103",
            "gh_current_sha": "1" * 40,
            "gh_head_ref": "fix/moved",
            "gh_labels": "agent-generated",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "false"
    assert "superseded" in run.stdout


def test_completion_event_for_a_non_pr_ci_run_dispatches_nothing(tmp_path: Path) -> None:
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_run",
            "github.event.action": "completed",
            "github.event.workflow_run.head_sha": "2" * 40,
            "github.event.workflow_run.head_branch": "main",
            "gh_pr_for_sha": "",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "false"
    assert "no open PR" in run.stdout


# --- The manual re-trigger keeps its documented bypass ------------------------


def test_manual_dispatch_bypasses_the_manual_delivery_gate(tmp_path: Path) -> None:
    """An explicit operator re-trigger must still review a labelled PR.

    ``/deploy``-style operational dispatches and the PR Housekeeper use
    ``gh workflow run pr-review.yml``; that path has always bypassed the
    ``manual-delivery`` gate, and the shared gate must not silently change that.
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "workflow_dispatch",
            "inputs.pr_number": "104",
            "inputs.head_sha": "3" * 40,
            "inputs.head_branch": "fix/manual",
            "gh_labels": "manual-delivery",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "true"
    assert run.outputs["pr_number"] == "104"
    assert "labels[].name" not in run.gh_calls


# --- The merge-train batch review dispatch (repository_dispatch) --------------


def test_repository_dispatch_resolves_the_batch_pr_from_the_client_payload(tmp_path: Path) -> None:
    """The merge train's explicit batch-review dispatch resolves the batch PR.

    A reserved batch PR is created with GITHUB_TOKEN, so no automatic event
    fires for it; the merge train sends a repository_dispatch (event type
    batch-review) carrying the PR number and exact head. This path must resolve
    the PR from the client payload and be ready to dispatch its review.
    """
    run = _run_step(
        tmp_path,
        **{
            "github.event_name": "repository_dispatch",
            "github.event.client_payload.pr_number": "900",
            "github.event.client_payload.head_sha": "4" * 40,
            "github.event.client_payload.head_branch": "merge-train-123",
            "gh_labels": "merge-train-artefact",
        },
    )
    assert run.exit_code == 0, run.stderr
    assert run.outputs["ready"] == "true"
    assert run.outputs["pr_number"] == "900"
    assert run.outputs["head_sha"] == "4" * 40
    assert run.outputs["head_branch"] == "merge-train-123"
