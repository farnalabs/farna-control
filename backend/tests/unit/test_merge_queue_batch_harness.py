"""Behavioural harness for the merge queue's multi-PR batch (FAR-2906).

Two properties matter once a pass carries more than one PR:

* the batch cap counts PRs accepted onto the queue branch, so a PR that is
  skipped (conflict, not APPROVED) never takes a slot from a later one;
* a failed ``merge-gate/verified`` post after an earlier PR already landed must
  not abort the step, or the landed PR gets no ticket close and no CI/deploy.

This runs the REAL ``run:`` blocks of the ``merge`` and ``ghmerge`` steps (read
out of the workflow YAML, never copied) under
``bash --noprofile --norc -eo pipefail`` with stubbed ``git`` and ``gh``. Only
the GitHub expressions and the steps' ``/tmp/`` paths are substituted.

The harness skips when the box has no ``bash`` with ``jq``; CI's Linux runners
have both.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"
REPO = "farnalabs/farna-control"


def _bash_probe() -> str | None:
    """The bash that can run the steps, or None."""
    bash = shutil.which("bash")
    if bash is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv; the interpreter is what shutil.which found
            [bash, "--noprofile", "--norc", "-c", "command -v jq >/dev/null 2>&1"],
            capture_output=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - environment dependent
        return None
    return bash if completed.returncode == 0 else None


_BASH = _bash_probe()

pytestmark = pytest.mark.skipif(_BASH is None, reason="FAR-2906 harness needs bash with jq")


_GIT_STUB = """#!/usr/bin/env bash
# Stub `git`: PRs listed in $CONFLICTING fail the squash-merge.
case "$1" in
  merge)
    if [ "$2" = "--squash" ]; then
      case " $CONFLICTING " in *" ${3#pr-} "*) exit 1 ;; esac
    fi
    ;;
  diff)
    # `diff --cached --quiet` exits 1: something is staged.
    if [ "$2" = "--cached" ]; then exit 1; fi
    ;;
  rev-parse) echo "abc123" ;;
esac
exit 0
"""

_GH_STUB = """#!/usr/bin/env bash
# Stub `gh`: every PR is approved unless listed in $UNAPPROVED; the status post
# fails for the PRs listed in $STATUS_FAILS.
case "$1 $2" in
  "pr view")
    case "$*" in
      *"--json state,closed"*) echo '{"state":"OPEN","closed":false}' ;;
      *"--json reviewDecision"*)
        case " $UNAPPROVED " in *" $3 "*) echo "CHANGES_REQUESTED" ;; *) echo "APPROVED" ;; esac ;;
      *"--json headRefOid"*) echo "head$3" ;;
    esac
    ;;
  "pr merge") echo "$4" >> landed.txt ;;
  "pr list") echo "0" ;;
  "api --method")
    num="${4##*/head}"
    case " $STATUS_FAILS " in *" $num "*) exit 1 ;; esac
    ;;
  "api --paginate")
    case "$3" in
      */reviews*) echo '[{"state":"APPROVED","submitted_at":"2026-11-28T08:00:00Z"}]' ;;
      *) echo '[]' ;;
    esac
    ;;
  "api "*)
    case "$2" in
      */files*) echo "0" ;;
      *) cat pull.json ;;
    esac
    ;;
esac
exit 0
"""


def _run_block(step_id: str) -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["queue"]["steps"]:
        if isinstance(step, dict) and step.get("id") == step_id:
            return str(step["run"])
    raise AssertionError(f"merge-queue.yml has no '{step_id}' step")


def _batch_limit() -> int:
    match = re.search(r"^\s*BATCH_LIMIT=(\d+)$", _run_block("merge"), re.MULTILINE)
    assert match is not None, "the merge step no longer sets BATCH_LIMIT"
    return int(match.group(1))


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8", newline="\n")


def _run_step(work: Path, step_id: str, **stub_env: str) -> tuple[int, str]:
    _write(work / "bin" / "git", _GIT_STUB)
    _write(work / "bin" / "gh", _GH_STUB)
    # `python3` is not on PATH everywhere (Windows): point it at this interpreter.
    _write(work / "bin" / "python3", f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n')
    for stub in (work / "bin").iterdir():
        stub.chmod(0o755)
    same_repo = {"head": {"repo": {"full_name": REPO}}, "author_association": "MEMBER", "user": {"login": "farnalabs"}}
    _write(work / "pull.json", json.dumps(same_repo))
    shutil.copytree(REPO_ROOT / ".github" / "scripts", work / ".github" / "scripts", dirs_exist_ok=True)
    (work / "tmp").mkdir(exist_ok=True)
    fragment = _run_block(step_id).replace("${{ github.repository }}", REPO)
    fragment = re.sub(r"\$\{\{[^}]*\}\}", "x", fragment).replace("/tmp/", "tmp/")
    _write(work / "step.sh", 'export PATH="$PWD/bin:$PATH"\n' + fragment)
    env = {
        **os.environ,
        "CONFLICTING": "",
        "UNAPPROVED": "",
        "STATUS_FAILS": "",
        "GH_TOKEN": "x",
        "WORKFLOW_PAT": "",
        "MERGE_STEP_PRS": "",
        "GITHUB_OUTPUT": "output.txt",
        "GITHUB_STEP_SUMMARY": "summary.txt",
        **stub_env,
    }
    completed = subprocess.run(  # noqa: S603 - fixed argv; the interpreter is what shutil.which found
        [_BASH or "bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=100,
        check=False,
    )
    return completed.returncode, completed.stdout + completed.stderr


def _outputs(work: Path) -> dict[str, str]:
    lines = (work / "output.txt").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines)


def test_the_batch_takes_several_prs() -> None:
    assert _batch_limit() == 6


def test_a_skipped_pr_does_not_use_a_batch_slot(tmp_path: Path) -> None:
    limit = _batch_limit()
    numbers = list(range(1, limit + 4))
    _write(tmp_path / "tmp" / "prs.json", json.dumps([{"number": n, "title": f"PR {n}"} for n in numbers]))

    code, log = _run_step(tmp_path, "merge", CONFLICTING="1", UNAPPROVED="2")

    assert code == 0, log
    outputs = _outputs(tmp_path)
    assert outputs["merged_prs"].split() == [str(n) for n in numbers[2 : limit + 2]]
    assert outputs["conflict_prs"] == "1"
    assert "Batch is full" in log


def test_a_failed_status_post_after_a_landing_keeps_the_step_going(tmp_path: Path) -> None:
    _write(tmp_path / "tmp" / "merged_prs.txt", "1 2 3\n")

    code, log = _run_step(tmp_path, "ghmerge", STATUS_FAILS="2")

    assert code == 0, log
    outputs = _outputs(tmp_path)
    assert outputs["gh_merged_pr_nums"] == "1 3"
    assert outputs["failed_gh_merge"] == "2"


def test_a_failed_status_post_with_nothing_landed_fails_the_step(tmp_path: Path) -> None:
    _write(tmp_path / "tmp" / "merged_prs.txt", "1 2\n")

    code, log = _run_step(tmp_path, "ghmerge", STATUS_FAILS="1")

    assert code == 1, log
    assert not (tmp_path / "landed.txt").exists()
