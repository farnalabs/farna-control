"""Structural gate: the ADR 070 RLS policy gate runs on the PR tier (FAR-3670).

``backend/tests/integration/test_rls_policy_gate.py`` (the ADR 070 boundary
gate) and ``backend/tests/integration/test_tenant_scope_registry.py`` (the
declared-versus-live tenant-scope agreement gate) are integration-tier: they
assert against a real Postgres RLS engine through the shared Testcontainers
fixtures. The PR-tier affected-tests selector (``scripts/run_affected_tests.py
--prepush``) defers the whole ``integration`` suite, so before this job the two
files ran only in ``merge-validate.yml``'s integration shards - a regression in
the tenancy boundary surfaced in the merge train rather than on the PR that
introduced it.

These tests pin the PR-tier job that closes that gap:

* the job exists on every PR (current-head gate) and runs on every
  backend-touching PR through the broad fail-open ``backend`` change output,
  never a filter narrowed to the files it guards (a migration, model or RLS
  helper edit can break the boundary without touching either gate file);
* its pytest step names BOTH gate files, runs them with the integration
  selection and the exact CI timeout/warning-gate flags, and enables the
  Testcontainers Postgres the fixtures start;
* the merge-train job in ``merge-validate.yml`` still selects the whole
  ``tests/integration/`` tree (both gate files included) - this change adds a
  PR tier, it does not move the gate off the train.

Prove-it-fails: removing the job, dropping either gate file from the command,
narrowing the path gate to a Phase 1B file, or excluding either file from the
train's integration selection fails one of these tests.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

import yaml

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
MERGE_VALIDATE_YML = REPO / ".github" / "workflows" / "merge-validate.yml"

JOB_ID = "backend-rls-policy-gate"
JOB_NAME = "Test (Backend) RLS policy gate"
GATE_FILES = (
    "tests/integration/test_rls_policy_gate.py",
    "tests/integration/test_tenant_scope_registry.py",
)
BROAD_BACKEND_GATE = "needs.changes.outputs.backend != 'false'"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} is not a YAML mapping"
    return data


def _job() -> dict[str, Any]:
    jobs = _load(CI_YML).get("jobs") or {}
    assert JOB_ID in jobs, f"ci.yml no longer declares the {JOB_ID!r} job"
    job = jobs[JOB_ID]
    assert isinstance(job, dict)
    return job


def _pytest_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in job.get("steps") or [] if "pytest" in (step.get("run") or "")]


def test_ci_declares_the_rls_policy_gate_job_on_every_pr() -> None:
    job = _job()
    assert job.get("name") == JOB_NAME
    needs = set(job.get("needs") or [])
    assert {"current-head-gate", "changes"} <= needs
    assert job.get("if") == "needs.current-head-gate.outputs.current == 'true'"
    runs_on = job.get("runs-on")
    assert isinstance(runs_on, str)
    assert runs_on.startswith("ubicloud-")
    timeout = job.get("timeout-minutes")
    assert isinstance(timeout, int)
    assert timeout >= 20, "the RLS policy gate needs headroom for testcontainer boot and migrations"
    assert timeout <= 60


def test_the_rls_gate_runs_both_integration_files_against_real_postgres() -> None:
    job = _job()
    steps = _pytest_steps(job)
    assert len(steps) == 1, "expected exactly one pytest step in the RLS policy gate job"
    step = steps[0]
    run = step.get("run")
    assert isinstance(run, str)
    args = shlex.split(run)
    assert args[:5] == ["uv", "run", "--no-build", "--no-sync", "pytest"], "the gate must run against the synced backend venv"
    for gate_file in GATE_FILES:
        assert gate_file in args, f"the RLS policy gate command must run {gate_file}"
    assert "-m" in args
    marker_index = args.index("-m")
    assert args[marker_index : marker_index + 2] == ["-m", "integration"]
    assert "--timeout=300" in args
    assert "--timeout-method=thread" in args
    assert "-W" in args
    assert "error::pytest.PytestUnraisableExceptionWarning" in args
    assert "--disable-warnings" in args
    assert step.get("working-directory") == "backend"
    env = step.get("env") or {}
    assert env.get("TESTCONTAINERS_RYUK_DISABLED") == "true"
    # The shared integration conftest starts its own Postgres container; a
    # workflow service container would be dead weight the fixtures never use.
    assert "services" not in job


def test_the_rls_gate_is_not_narrowed_to_a_phase_1b_path_filter() -> None:
    job = _job()
    gated_steps = [step for step in job.get("steps") or [] if step.get("if") is not None]
    assert gated_steps, "expected the install/sync/pytest steps to be gated on the backend change output"
    for step in gated_steps:
        assert step.get("if") == BROAD_BACKEND_GATE, f"step {step.get('name') or step.get('uses')!r} must use the broad backend change gate, got {step.get('if')!r}"
    pytest_steps = _pytest_steps(job)
    assert len(pytest_steps) == 1
    assert pytest_steps[0].get("if") == BROAD_BACKEND_GATE


def test_merge_validate_integration_job_still_selects_the_whole_integration_tree() -> None:
    workflow = _load(MERGE_VALIDATE_YML)
    jobs = workflow.get("jobs") or {}
    assert "integration" in jobs, "merge-validate.yml no longer declares the integration job"
    integration = jobs["integration"]
    assert isinstance(integration, dict)
    run_blocks = [str(step.get("run") or "") for step in integration.get("steps") or []]
    combined = "\n".join(run_blocks)
    selection = "find tests/integration -type f -name 'test_*.py' ! -name 'test_tier1b_*.py'"
    assert selection in combined, "the train integration selection no longer enumerates the whole integration tree with only the tier1b exclusion"
    assert "pytest tests/integration/ -m integration" in combined, "the train integration job no longer runs the integration suite"
    for gate_file in GATE_FILES:
        assert gate_file not in combined, f"the train integration job excludes {gate_file}"
    assert "test_rls_" not in combined, "the train integration job excludes the RLS policy gate by glob"
    assert "tenant_scope_registry" not in combined, "the train integration job excludes the tenant-scope registry gate by glob"
