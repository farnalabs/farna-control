"""Workflow-contract tests for the ci.yml ``workflow-contract`` job (FAR-3157).

The job runs two static gates on every PR so they fail the PR instead of the
merge train 40-70 minutes later, landing nothing:

* the shrink-only ratchet guard (``scripts/run_check_ratchet_baseline.py``),
  which is the only defence against a PR loosening its own baseline, and
* the scheduled-workflow manifest test
  (``tests/unit/scripts/test_check_pipeline_heartbeat.py``), which asserts
  every scheduled workflow is declared in ``.github/pipeline-heartbeat.json``.

Like ``test_run_sonar_issue_ratchet.py`` and
``test_run_check_ratchet_baseline.py`` pin their sibling ratchet steps, these
tests pin the new wiring (job presence, an explicit ``--base``, fail-closed base
resolution and the manifest step gate) so it cannot silently drift away from
what the train depends on. The manifest step deliberately runs the whole
network-free file rather than a ``-k`` subset: a subset drops the checker
decision tests and the window-cadence band when only the checker changes, and
``run_affected_tests`` selects nothing for ``.github/`` paths, so those
regressions would otherwise surface only on the train.
"""

from __future__ import annotations

from pathlib import Path

import yaml

for parent in Path(__file__).resolve().parents:
    ci_path = parent / ".github" / "workflows" / "ci.yml"
    if ci_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (.github/workflows/ci.yml)")

CI_YML = ci_path
JOB_ID = "workflow-contract"
JOB_NAME = "Workflow and baseline contract"
RATCHET_SCRIPT = "scripts/run_check_ratchet_baseline.py"
MANIFEST_TEST = "tests/unit/scripts/test_check_pipeline_heartbeat.py"


def _job() -> dict:
    workflow = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    jobs = workflow.get("jobs") or {}
    assert JOB_ID in jobs, f"ci.yml no longer declares the {JOB_ID!r} job"
    return jobs[JOB_ID]


def _step_running(token: str) -> dict:
    matching = [step for step in _job().get("steps") or [] if token in (step.get("run") or "")]
    assert len(matching) == 1, f"expected exactly one {JOB_ID} step running {token!r}, found {len(matching)}"
    return matching[0]


def test_ci_declares_the_workflow_contract_job_on_every_pr() -> None:
    """The job exists, is named for the checks feed, and always runs on a PR."""
    job = _job()
    assert job.get("name") == JOB_NAME
    needs = set(job.get("needs") or [])
    assert {"current-head-gate", "changes"} <= needs, f"{JOB_ID!r} must depend on the head gate and the path detector, got {sorted(needs)}"
    assert job.get("if") == "needs.current-head-gate.outputs.current == 'true'", "the job must run for the current head only"


def test_the_ratchet_step_feeds_an_explicit_base_and_fails_closed() -> None:
    """The ratchet guard runs every PR with a resolvable, explicit base or fails closed."""
    step = _step_running(RATCHET_SCRIPT)
    assert "if" not in step, "the ratchet guard must run on every PR, not be path-gated"
    run = step["run"]
    assert '--base "$BASE"' in run, "the ratchet guard must be fed an explicit base, never the branch's HEAD^"
    assert 'git rev-parse --verify --quiet "$BASE"' in run, "the base must be proved resolvable before the guard runs"
    assert "refusing to report a pass" in run, "an unresolvable base must fail closed, never pass silently"
    assert "exit 1" in run, "the fail-closed guard must exit non-zero"


def test_the_manifest_step_is_gated_on_workflow_contract_paths() -> None:
    """The manifest test runs only when a workflow, the manifest or its checker changes."""
    step = _step_running(MANIFEST_TEST)
    assert step.get("if") == "needs.changes.outputs.workflow_contract == 'true'", "the manifest step must be gated on the workflow_contract path output"
    assert step.get("working-directory") == "backend"


def test_the_manifest_step_runs_the_whole_network_free_file() -> None:
    """No ``-k`` subset: the checker decision tests and cadence band must run too."""
    run = _step_running(MANIFEST_TEST)["run"]
    args = run.split()
    assert MANIFEST_TEST in args, f"the manifest step must run {MANIFEST_TEST}"
    assert "-k" not in args, "a -k subset drops the checker decision tests and the window-cadence band when only the checker changes"
