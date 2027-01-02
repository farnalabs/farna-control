"""Gate for the Batch Merge validation completion callback (FAR-3845).

FAR-3835 turned the Batch Merge Validate stage into a one-shot status check, so
a batch awaiting GitHub validation is resumed by the next */30 cron tick (about
15 minutes of mean added latency per validation round). ``merge-validate-
callback.yml`` restores ~1 minute latency by POSTing the existing continuation
contract (``POST https://control.farna.dev/api/v1/runs`` with
``{"pipeline_id": ..., "input_payload": {"resume_batch": true}}``) when a BATCH
validation run completes, keeping the cron as the fallback.

CI does not exercise this workflow itself (it only runs on ``workflow_run``
completion), so this module is the gate. It pins the structure (a SEPARATE
workflow from merge-validate.yml, so a callback failure can never change the
validation workflow's own conclusion; the workflow_run filter names the live
merge-validate.yml workflow exactly) AND executes the callback step against a
fake ``curl`` on PATH, proving the request URL/headers/body, the trigger
predicate, the bounded retry with backoff, the loud-but-non-fatal final failure
and that the secret never appears in the logs.

The continuation contract mirrors ``_trigger_continuation_run`` in
``devtools/dogfood/pipeline-scripts/batch-merge-pipeline.py``
(``TRIGGER_RUNS_PATH = "/api/v1/runs"``), and the branch predicate mirrors that
script's batch branch naming (``batch/<epoch>-<hex>``) and its
``workflow_dispatch`` dispatch of ``merge-validate.yml``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-validate-callback.yml"
MERGE_VALIDATE = REPO_ROOT / ".github" / "workflows" / "merge-validate.yml"

PIPELINE_ID = "639638ba-7450-4c06-a969-b33ff09c8dac"
TRIGGER_URL = "https://control.farna.dev/api/v1/runs"
SECRET_NAME = "BATCH_MERGE_TRIGGER_API_KEY"
STEP_NAME = "Request the idempotent Batch Merge resume"
BATCH_BRANCH = "batch/1798825712-fcbfee28"
DUMMY_KEY = "mk_dummy_callback_secret_value_1234567890"


def _raw() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _workflow() -> dict:
    return yaml.safe_load(_raw())


def _trigger_block(wf: dict) -> dict:
    # PyYAML parses a bare `on` key as the boolean True.
    on = wf.get("on", wf.get(True))
    assert isinstance(on, dict), "top-level 'on' block is not a mapping"
    return on


def _resume_step() -> dict:
    wf = _workflow()
    for job in (wf.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict) and step.get("name") == STEP_NAME:
                return step
    raise AssertionError(f"step {STEP_NAME!r} not found in {WORKFLOW.name}")


def _step_run() -> str:
    return str(_resume_step().get("run", ""))


# --- structure --------------------------------------------------------------


def test_workflow_file_exists_and_parses() -> None:
    assert WORKFLOW.exists(), f"Workflow file missing: {WORKFLOW}"
    wf = _workflow()
    assert isinstance(wf, dict), "YAML root is not a mapping"
    assert list(wf.get("jobs") or {}), "workflow defines no jobs"


def test_trigger_is_workflow_run_on_the_live_validation_workflow() -> None:
    """The callback fires on completion of merge-validate.yml by its exact
    display name. Pin the literal to the live merge-validate.yml `name:` so a
    rename of that workflow cannot silently disarm the callback."""
    live_name = yaml.safe_load(MERGE_VALIDATE.read_text(encoding="utf-8"))["name"]
    assert live_name == "Validation: validate composed branch", "merge-validate.yml was renamed; update this test and the callback's workflow_run.workflows entry together"
    on = _trigger_block(_workflow())
    assert set(on.keys()) == {"workflow_run"}, f"the callback must trigger ONLY on workflow_run (got {sorted(on.keys())})"
    workflow_run = on["workflow_run"]
    assert workflow_run.get("workflows") == [live_name], "workflow_run.workflows must name the live merge-validate.yml workflow name exactly"
    assert workflow_run.get("types") == ["completed"], "must fire when the validation run completes"
    assert workflow_run.get("branches") == ["batch/**"], "the trigger must be narrowed to the batch branch namespace the Batch Merge pipeline uses"


def test_job_gate_requires_a_batch_workflow_dispatch() -> None:
    """GitHub cannot express the event or branch-shape predicate in the
    workflow_run filter, so the job `if:` must carry both halves: the run was a
    workflow_dispatch AND its head branch starts with `batch/`."""
    wf = _workflow()
    jobs = list((wf.get("jobs") or {}).values())
    assert len(jobs) == 1, "expected exactly one callback job"
    gate = str(jobs[0].get("if", ""))
    assert "github.event.workflow_run.event == 'workflow_dispatch'" in gate, "the job gate must require a workflow_dispatch validation run"
    assert "startsWith(github.event.workflow_run.head_branch, 'batch/')" in gate, "the job gate must require a batch/ head branch"


def test_step_branch_predicate_matches_the_batch_merge_pipeline_naming() -> None:
    """The batch-merge pipeline names its branches `batch/<epoch>-<hex>`
    (_allocate_batch) and dispatches merge-validate.yml against that branch."""
    run = _step_run()
    assert r"^batch/[0-9]+-[0-9a-fA-F]+$" in run, "the step must re-check the exact batch branch shape the Batch Merge pipeline produces"


def test_callback_never_alters_the_validation_workflow() -> None:
    """The callback must stay a SEPARATE workflow file: no part of it may be
    added to merge-validate.yml, so its failure can never change the validation
    run's own conclusion."""
    validation_raw = MERGE_VALIDATE.read_text(encoding="utf-8")
    assert SECRET_NAME not in validation_raw, "the callback secret must not appear in merge-validate.yml"
    assert "/api/v1/runs" not in validation_raw, "the callback API call must not appear in merge-validate.yml"


def test_callback_is_non_blocking_and_minimally_permissioned() -> None:
    wf = _workflow()
    assert "continue-on-error" not in _raw(), "the callback must not rely on continue-on-error (see the repo gate on it)"
    job = next(iter((wf.get("jobs") or {}).values()))
    assert job.get("timeout-minutes"), "the callback job needs a timeout-minutes bound"
    permissions = wf.get("permissions") or {}
    assert permissions == {"contents": "read"}, f"the callback needs only contents: read (got {permissions!r})"
    # A structural tripwire only; the behavioural tests below prove every API/network failure path exits 0.
    assert "exit 1" not in _step_run(), "the step script must not exit 1 on a callback failure (the cron is the fallback)"


def test_contract_constants_match_the_continuation_contract() -> None:
    env = _resume_step().get("env") or {}
    assert env.get("TRIGGER_URL") == TRIGGER_URL, "callback must POST the runs API route"
    assert env.get("PIPELINE_ID") == PIPELINE_ID, "callback must target the Batch Merge pipeline"
    assert env.get("TRIGGER_API_KEY") == "${{ secrets.BATCH_MERGE_TRIGGER_API_KEY }}", "the key must come from the BATCH_MERGE_TRIGGER_API_KEY repository secret"


# --- behavioural: execute the callback step against a fake curl ------------

#: A fake `curl` that logs every invocation and its parsed URL/headers/body,
#: and answers with the per-attempt HTTP code / exit code from env.
_FAKE_CURL = """#!/usr/bin/env bash
log="${FAKE_CURL_LOG:?}"
count_file="${log}.count"
attempt=$(( $(cat "$count_file" 2>/dev/null || echo 0) + 1 ))
printf '%s' "$attempt" > "$count_file"
printf '%s\\n' "$*" >> "$log"

out=""
writefmt=""
url=""
data=""
headers=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -H) headers="${headers}${2}"$'\\n'; shift 2 ;;
    --data|-d) data="$2"; shift 2 ;;
    -o) out="$2"; shift 2 ;;
    -w) writefmt="$2"; shift 2 ;;
    --max-time|-X) shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
printf '%s' "$headers" > "${log}.${attempt}.headers"
printf '%s' "$data" > "${log}.${attempt}.body"
printf '%s' "$url" > "${log}.${attempt}.url"

codes="${FAKE_CURL_CODES:-200}"
rcs="${FAKE_CURL_RCS:-0}"
code="$(printf '%s' "$codes" | cut -d, -f"$attempt")"
rc="$(printf '%s' "$rcs" | cut -d, -f"$attempt")"
if [ -z "$code" ]; then code=200; fi
if [ -z "$rc" ]; then rc=0; fi
if [ -n "$out" ] && [ "$out" != "/dev/null" ]; then
  printf '{"run_id":"fake-continuation-run"}' > "$out"
fi
case "$writefmt" in
  *http_code*) printf '%s' "$code" ;;
esac
exit "$rc"
"""


#: A fake `sleep` that records its argument instead of waiting, so the backoff
#: test observes the delay values without spending real seconds.
_FAKE_SLEEP = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "${FAKE_SLEEP_LOG:?}"
exit 0
"""


def _install_fakes(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("curl", _FAKE_CURL), ("sleep", _FAKE_SLEEP)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _materialize_step_script(tmp_path: Path) -> Path:
    # The step's run block carries no ${{ }} expression today; substitute any
    # future one so it cannot reach bash as a syntax error.
    script = re.sub(r"\$\{\{[^}]*\}\}", "github-expression", _step_run())
    path = tmp_path / "step.sh"
    path.write_text(script, encoding="utf-8")
    return path


def _step_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    step_env = _resume_step().get("env") or {}
    for key, value in step_env.items():
        text = str(value)
        if "${{" in text:
            # Expressions are the runner's substitution; the test supplies the
            # resolved values below.
            continue
        env[key] = text
    env.update(
        {
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "github_summary.md"),
            "GITHUB_OUTPUT": str(tmp_path / "github_output.txt"),
            "FAKE_CURL_LOG": str(tmp_path / "curl_calls.log"),
            "FAKE_SLEEP_LOG": str(tmp_path / "sleep_calls.log"),
            "WORKFLOW_EVENT": "workflow_dispatch",
            "HEAD_BRANCH": BATCH_BRANCH,
            "TRIGGER_API_KEY": DUMMY_KEY,
            "RETRY_SLEEP_SECONDS": "0",
        }
    )
    env.update(overrides)
    return env


def _run_callback(tmp_path: Path, **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    _install_fakes(tmp_path)
    script_path = _materialize_step_script(tmp_path)
    bash = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(  # noqa: S603 — fixed argv: an interpreter and a workflow-derived script
        [bash, str(script_path)],
        cwd=tmp_path,
        env=_step_env(tmp_path, **overrides),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    log = tmp_path / "curl_calls.log"
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def _attempt_body(tmp_path: Path, attempt: int) -> dict:
    return json.loads((tmp_path / f"curl_calls.log.{attempt}.body").read_text(encoding="utf-8"))


def _attempt_headers(tmp_path: Path, attempt: int) -> str:
    return (tmp_path / f"curl_calls.log.{attempt}.headers").read_text(encoding="utf-8")


def _attempt_url(tmp_path: Path, attempt: int) -> str:
    return (tmp_path / f"curl_calls.log.{attempt}.url").read_text(encoding="utf-8")


def _all_output(tmp_path: Path, result: subprocess.CompletedProcess[str]) -> str:
    summary_path = tmp_path / "github_summary.md"
    summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    return "\n".join((result.stdout, result.stderr, summary))


@pytest.mark.posix_only
def test_successful_callback_posts_one_resume_request(tmp_path: Path) -> None:
    result, calls = _run_callback(tmp_path, FAKE_CURL_CODES="200")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1, f"expected exactly one POST, got {calls!r}"
    assert _attempt_url(tmp_path, 1) == TRIGGER_URL, "callback must POST the documented runs API URL"
    assert _attempt_body(tmp_path, 1) == {
        "pipeline_id": PIPELINE_ID,
        "input_payload": {"resume_batch": True},
    }, "callback body must be the documented continuation contract"
    headers = _attempt_headers(tmp_path, 1)
    assert f"Authorization: Bearer {DUMMY_KEY}" in headers, "callback must send the Bearer trigger key"
    assert "Content-Type: application/json" in headers, "callback must send a JSON content type"
    assert " -X POST " in f" {calls[0]} ", "callback must use POST"
    assert "::warning::" not in result.stdout, "a 200 response must not emit a warning"
    assert DUMMY_KEY not in _all_output(tmp_path, result), "the secret must never appear in the logs"


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("event", "branch"),
    [
        ("push", BATCH_BRANCH),
        ("pull_request", BATCH_BRANCH),
        ("workflow_dispatch", "main"),
        ("workflow_dispatch", "feature/not-a-batch"),
        ("workflow_dispatch", "batch/not-a-batch-id"),
        ("workflow_dispatch", "batch/1798825712--not-hex"),
        ("workflow_dispatch", "release/batch/1798825712-fcbfee28"),
    ],
)
def test_non_batch_workflow_run_never_calls_the_api(tmp_path: Path, event: str, branch: str) -> None:
    result, calls = _run_callback(tmp_path, WORKFLOW_EVENT=event, HEAD_BRANCH=branch)

    assert result.returncode == 0, result.stderr
    assert not calls, f"unrelated completion ({event}, {branch}) must not POST the resume API"
    assert "Not a Batch Merge validation dispatch" in result.stdout


@pytest.mark.posix_only
def test_retry_succeeds_after_transient_failures(tmp_path: Path) -> None:
    result, calls = _run_callback(tmp_path, FAKE_CURL_CODES="503,502,200")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 3, f"expected three attempts, got {len(calls)}"
    assert "::warning::" not in result.stdout, "a recovered callback must not warn"
    assert "attempt 1 did not succeed (HTTP 503" in result.stdout
    assert "attempt 2 did not succeed (HTTP 502" in result.stdout
    assert "attempt 3, HTTP 200" in result.stdout


@pytest.mark.posix_only
def test_retry_backoff_doubles_between_attempts(tmp_path: Path) -> None:
    result, calls = _run_callback(tmp_path, FAKE_CURL_CODES="500,500,200", RETRY_SLEEP_SECONDS="1")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 3, f"expected three attempts, got {len(calls)}"
    sleep_log = tmp_path / "sleep_calls.log"
    delays = sleep_log.read_text(encoding="utf-8").splitlines() if sleep_log.exists() else []
    assert delays == ["1", "2"], f"backoff must be the base delay then double (got {delays!r})"


@pytest.mark.posix_only
def test_network_error_is_retried_and_can_succeed(tmp_path: Path) -> None:
    result, calls = _run_callback(tmp_path, FAKE_CURL_CODES="000,000,200", FAKE_CURL_RCS="7,7,0")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 3, f"a curl exit code must be retried, got {len(calls)} attempts"
    assert "curl exit 7" in result.stdout
    assert "::warning::" not in result.stdout


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("codes", "rcs"),
    [
        ("500,500,500", "0,0,0"),
        ("000,000,000", "7,7,7"),
    ],
    ids=["http-error", "network-error"],
)
def test_final_failure_is_loud_but_leaves_the_job_green(tmp_path: Path, codes: str, rcs: str) -> None:
    result, calls = _run_callback(tmp_path, FAKE_CURL_CODES=codes, FAKE_CURL_RCS=rcs)

    assert result.returncode == 0, "the callback must never fail the job (cron is the fallback)"
    assert len(calls) == 3, f"the retry must be bounded at three attempts, got {len(calls)}"
    assert "::warning::Batch Merge resume callback failed after 3 attempts" in result.stdout
    assert "30-minute cron fallback" in result.stdout
    summary = (tmp_path / "github_summary.md").read_text(encoding="utf-8")
    assert "cron fallback" in summary, "the failure must be recorded in the step summary"
    assert DUMMY_KEY not in _all_output(tmp_path, result), "the secret must never appear in the logs"


@pytest.mark.posix_only
def test_missing_secret_warns_and_skips_without_calling_the_api(tmp_path: Path) -> None:
    result, calls = _run_callback(tmp_path, TRIGGER_API_KEY="")

    assert result.returncode == 0, result.stderr
    assert not calls, "a missing secret must not attempt the API call"
    assert f"::warning::{SECRET_NAME} is not configured" in result.stdout
    assert DUMMY_KEY not in _all_output(tmp_path, result)
