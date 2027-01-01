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


def test_ratchet_step_does_not_supply_a_read_credential_approval_override() -> None:
    """The PR path must rely on the trusted event payload, never an inline approval."""
    step = _step_running(RATCHET_SCRIPT)
    env = step.get("env") or {}
    assert "RATCHET_READ_CREDENTIAL_ADDITIONS_APPROVED" not in env
    run = step.get("run") or ""
    assert "RATCHET_READ_CREDENTIAL_ADDITIONS_APPROVED" not in run


def test_workflow_contract_documents_the_read_credential_addition_rule() -> None:
    """The workflow contract comment block names the label, owner rule and train input."""
    text = CI_YML.read_text(encoding="utf-8")
    assert "read-credential-addition-approved" in text
    assert "approved_read_credential_additions" in text


def test_the_manifest_step_runs_the_whole_network_free_file() -> None:
    """No ``-k`` subset: the checker decision tests and cadence band must run too."""
    run = _step_running(MANIFEST_TEST)["run"]
    args = run.split()
    assert MANIFEST_TEST in args, f"the manifest step must run {MANIFEST_TEST}"
    assert "-k" not in args, "a -k subset drops the checker decision tests and the window-cadence band when only the checker changes"


# ---------------------------------------------------------------------------
# FAR-3672: cheap per-PR waste reductions in ci.yml
# ---------------------------------------------------------------------------


def _jobs() -> dict:
    return (yaml.safe_load(CI_YML.read_text(encoding="utf-8")).get("jobs")) or {}


def _checkout_step(job: dict) -> dict:
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    matches = [step for step in steps if str(step.get("uses") or "").startswith("actions/checkout@")]
    assert len(matches) == 1, f"expected exactly one actions/checkout step, found {len(matches)}"
    return matches[0]


def test_changes_detector_publishes_a_fail_open_contract_roundtrip_output() -> None:
    """The path detector publishes contract_roundtrip and defaults it true off-PR."""
    jobs = _jobs()
    outputs = jobs["changes"].get("outputs") or {}
    assert outputs.get("contract_roundtrip") == "${{ steps.detect.outputs.contract_roundtrip }}"
    steps = jobs["changes"].get("steps") or []
    assert len(steps) == 1
    run = str(steps[0].get("run") or "")
    assert 'echo "contract_roundtrip=true"' in run, "the non-PR / fail-open path must set contract_roundtrip=true"
    assert 'echo "contract_roundtrip=${CONTRACT_ROUNDTRIP}"' in run
    assert "backend/src/farna/api/" in run
    assert "contract_roundtrip_baseline" in run


def test_contract_roundtrip_setup_is_gated_on_the_changes_output() -> None:
    """Unrelated PRs skip the full-history checkout, venv sync and diff; the job stays green."""
    job = _jobs()["contract-roundtrip"]
    needs = job.get("needs") or []
    assert "changes" in needs, "contract-roundtrip must depend on the changes detector"
    assert "current-head-gate" in needs
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    gate = "needs.changes.outputs.contract_roundtrip == 'true'"
    checkout = _checkout_step(job)
    assert checkout.get("if") == gate, "the full-history checkout must be gated on contract_roundtrip"
    sync = next(step for step in steps if "uv_sync_with_retry.sh" in str(step.get("run") or ""))
    assert sync.get("if") == gate, "the venv sync must be gated on contract_roundtrip"
    detect = next(step for step in steps if step.get("name") == "Detect changed API route / schema files")
    assert detect.get("if") == gate, "the changed-API diff must be gated on contract_roundtrip"
    run_step = next(step for step in steps if step.get("name") == "Run contract round-trip")
    assert run_step.get("if") == "steps.changed.outputs.run == 'true'", "the round-trip itself must keep its own diff-based gate"


def test_backend_affected_tests_skips_its_full_history_checkout_on_non_backend_prs() -> None:
    """A frontend/docs-only PR must not pay for the full-history backend checkout."""
    job = _jobs()["backend-affected-tests"]
    checkout = _checkout_step(job)
    assert checkout.get("if") == "needs.changes.outputs.backend != 'false'"


def test_superseded_pr_runs_skip_the_remaining_unconditional_jobs() -> None:
    """Superseded PR runs must not start jobs that never consulted the current-head gate."""
    jobs = _jobs()
    for job_id in (
        "uv-lock-check",
        "gitleaks",
        "copy-consistency",
        "scim-frontdoor-parity",
        "migration-heads-check",
        "renovate-config",
    ):
        job = jobs.get(job_id)
        assert isinstance(job, dict), f"ci.yml: job {job_id!r} is missing"
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        assert "current-head-gate" in needs, f"ci.yml/{job_id}: needs must include current-head-gate"
        assert job.get("if") == "needs.current-head-gate.outputs.current == 'true'", f"ci.yml/{job_id}: must be gated on the current-head output"
