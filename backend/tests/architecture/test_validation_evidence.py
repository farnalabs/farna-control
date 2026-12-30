"""Architecture pins for structured validation evidence, bounded retry and the
read-only diagnostic workflow.

These are static workflow checks (CI never executes `.github/workflows/`
itself), so a future edit cannot silently drop the evidence uploads, retry an
assertion into green, or give the diagnostic workflow a privilege or a passing
verdict.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MERGE_VALIDATE = WORKFLOWS / "merge-validate.yml"
MERGE_DIAGNOSE = WORKFLOWS / "merge-diagnose.yml"

EVIDENCE_UPLOAD_JOBS = (
    ("backend-unit", "train-evidence-backend-unit-shard-"),
    ("backend-non-unit", "train-evidence-backend-non-unit"),
    ("integration", "train-evidence-integration-shard-"),
    ("tier1b", "train-evidence-tier1b"),
    ("frontend", "train-evidence-frontend"),
    ("frontend-unit-parity", "train-evidence-frontend-unit-parity"),
    ("bdd", "train-evidence-bdd"),
)


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _iter_uploads(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in _steps(job) if str(step.get("uses") or "").startswith("actions/upload-artifact@")]


def test_every_test_job_always_uploads_sanitized_evidence() -> None:
    """Each pytest/vitest shard job uploads train-evidence-* with if: always()."""
    validate = _load(MERGE_VALIDATE)
    violations: list[str] = []
    for job_name, artifact_prefix in EVIDENCE_UPLOAD_JOBS:
        job = validate.get("jobs", {}).get(job_name)
        if not isinstance(job, dict):
            violations.append(f"  merge-validate.yml: job {job_name!r} is missing")
            continue
        uploads = [step for step in _iter_uploads(job) if str((step.get("with") or {}).get("name") or "").startswith(artifact_prefix)]
        if not uploads:
            violations.append(f"  merge-validate.yml/{job_name}: no train-evidence upload ({artifact_prefix}*)")
            continue
        upload = uploads[0]
        if upload.get("if") != "always()":
            violations.append(f"  merge-validate.yml/{job_name}: evidence upload is not if: always() (got {upload.get('if')!r})")
        if (upload.get("with") or {}).get("if-no-files-found") != "error":
            violations.append(f"  merge-validate.yml/{job_name}: evidence upload must fail when its JSON is missing")
        collects = [step for step in _steps(job) if "train_evidence.py collect" in (step.get("run") or "")]
        if not collects:
            violations.append(f"  merge-validate.yml/{job_name}: never calls train_evidence.py collect")
            continue
        if collects[0].get("if") != "always()":
            violations.append(f"  merge-validate.yml/{job_name}: evidence collection is not if: always()")
    assert not violations, "merge-validate.yml lost always-upload sanitized test evidence:\n" + "\n".join(violations)


def test_unit_shard_junit_path_is_its_own_artifact() -> None:
    """The unit shard must write its junit XML to the unit-shard path it reads."""
    validate = _load(MERGE_VALIDATE)
    job = validate.get("jobs", {}).get("backend-unit", {})
    run = "\n".join(str(step.get("run") or "") for step in _steps(job))
    violations: list[str] = []
    if '--junitxml="${RUNNER_TEMP}/junit/unit-shard-${{ matrix.shard }}-attempt${attempt}.xml"' not in run:
        violations.append("  merge-validate.yml/backend-unit: unit shard does not write --junitxml to the unit-shard path")
    if "integration-shard-" in run:
        violations.append("  merge-validate.yml/backend-unit: unit shard references the integration-shard junit path")
    assert not violations, "the unit shard junit path is wrong (evidence/retry classification would be empty):\n" + "\n".join(violations)


def test_retries_are_gated_on_proven_transient_infra_only() -> None:
    """Both retrying shard jobs consult classify-retry; no unconditional retry."""
    validate = _load(MERGE_VALIDATE)
    violations: list[str] = []
    for job_name in ("backend-unit", "integration"):
        job = validate.get("jobs", {}).get(job_name)
        if not isinstance(job, dict):
            violations.append(f"  merge-validate.yml: job {job_name!r} is missing")
            continue
        run = "\n".join(str(step.get("run") or "") for step in _steps(job))
        if "train_evidence.py classify-retry" not in run:
            violations.append(f"  merge-validate.yml/{job_name}: retries without consulting train_evidence.py classify-retry")
        if 'DECISION" = "retry"' not in run:
            violations.append(f"  merge-validate.yml/{job_name}: does not gate the retry on the classify-retry decision")
    assert not violations, "a merge-validate shard retries unconditionally (an assertion could be retried into green):\n" + "\n".join(violations)


def test_diagnose_workflow_is_read_only_bounded_and_never_a_verdict() -> None:
    """Diagnostics hold contents: read only, are bounded, and upload evidence."""
    diagnose = _load(MERGE_DIAGNOSE)
    violations: list[str] = []
    workflow_perms = diagnose.get("permissions") or {}
    if workflow_perms != {"contents": "read"}:
        violations.append(f"  merge-diagnose.yml: workflow permissions must be contents: read only, got {workflow_perms!r}")
    job = diagnose.get("jobs", {}).get("diagnose", {})
    job_perms = job.get("permissions") or {}
    if job_perms != {"contents": "read"}:
        violations.append(f"  merge-diagnose.yml: diagnose job permissions must be contents: read only, got {job_perms!r}")
    steps = _steps(job)
    uploads = [step for step in _iter_uploads(job) if str((step.get("with") or {}).get("name") or "").startswith("train-evidence-diagnose-")]
    if not uploads:
        violations.append("  merge-diagnose.yml: no train-evidence-diagnose-* upload")
    elif uploads[0].get("if") != "always()":
        violations.append("  merge-diagnose.yml: diagnostic evidence upload is not if: always()")
    run_text = "\n".join(str(step.get("run") or "") for step in steps)
    diagnose_raw = MERGE_DIAGNOSE.read_text(encoding="utf-8")
    for forbidden in ("gh pr merge", "gh pr comment", "gh issue", "statuses/", "pull-requests: write", "issues: write", "contents: write"):
        if forbidden in diagnose_raw:
            violations.append(f"  merge-diagnose.yml: carries forbidden write/verdict surface {forbidden!r}")
    if "--maxfail=20" not in run_text and "--bail=20" not in run_text:
        violations.append("  merge-diagnose.yml: no bounded maxfail/bail on the diagnostic reproduction")
    if "Diagnostic" not in run_text:
        violations.append("  merge-diagnose.yml: no diagnostic notice recorded")
    diagnose_raw_check = MERGE_DIAGNOSE.read_text(encoding="utf-8")
    if 'removeprefix("backend/")' not in diagnose_raw_check or 'removeprefix("frontend/")' not in diagnose_raw_check:
        violations.append("  merge-diagnose.yml: does not strip the repo-root prefix before running from the package working directory")
    if "always() && steps.select.outputs.frontend_count" not in diagnose_raw_check:
        violations.append("  merge-diagnose.yml: frontend diagnostic steps are skipped after a failing backend reproduction")
    if "candidate_sha" not in diagnose_raw_check or 'payload["subset"]' not in diagnose_raw_check:
        violations.append("  merge-diagnose.yml: does not resolve the candidate by exact SHA or identify the reproduced subset")
    assert not violations, "merge-diagnose.yml violated the read-only/bounded diagnostic contract:\n" + "\n".join(violations)


def test_merge_diagnose_preserves_context_and_stays_read_only() -> None:
    diagnose = _load(MERGE_DIAGNOSE)
    on = diagnose.get("on") or diagnose.get(True) or {}
    dispatch_inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    expected_inputs = (
        "batch_id",
        "batch_prs",
        "base_sha",
        "composition_fingerprint",
        "validation_result",
        "triage_reliable",
        "triage_conclusive",
        "triage_reason",
        "failed_jobs",
        "triage_failing_files",
        "source_run_url",
        "revalidation_blocked",
    )
    violations: list[str] = []
    for name in expected_inputs:
        if name not in dispatch_inputs:
            violations.append(f"  merge-diagnose.yml: missing repair-context input {name!r}")
    raw = MERGE_DIAGNOSE.read_text(encoding="utf-8")
    if '"repair_context"' not in raw:
        violations.append("  merge-diagnose.yml: diagnostic subset does not record repair_context")
    if "composition_fingerprint" not in raw:
        violations.append("  merge-diagnose.yml: diagnostic subset does not bind the composition fingerprint")
    if (diagnose.get("permissions") or {}) != {"contents": "read"}:
        violations.append("  merge-diagnose.yml: must stay contents: read only")
    for forbidden in ("contents: write", "pull-requests: write", "issues: write", "gh pr merge", "gh pr comment"):
        if forbidden in raw:
            violations.append(f"  merge-diagnose.yml: gained a write surface {forbidden!r}")
    assert not violations, "merge-diagnose.yml no longer carries the bounded repair context:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# FAR-3672: cut failed-validation runner waste
# FAR-3779: report every failure in one validation pass. This supersedes the
# fail-fast and lint-preflight-gate halves of FAR-3672; the brand-consistency
# scan stays in backend-lint.
# ---------------------------------------------------------------------------

EXPENSIVE_VALIDATION_JOBS = (
    "backend-unit",
    "backend-non-unit",
    "integration",
    "tier1b",
    "frontend",
    "frontend-checks",
    "frontend-e2e",
    "frontend-unit-parity",
    "runner-ci-harness",
    "docker-build",
    "bdd",
)


def test_validation_shard_matrices_report_every_failure_in_one_pass() -> None:
    """Every shard runs to completion and a unit shard reports all of its failures."""
    validate = _load(MERGE_VALIDATE)
    jobs = validate.get("jobs") or {}
    expected = {
        "backend-unit": [1, 2, 3, 4, 5, 6],
        "integration": [1, 2, 3, 4],
        "frontend": [1, 2],
    }
    violations: list[str] = []
    for job_name, shards in expected.items():
        job = jobs.get(job_name)
        if not isinstance(job, dict):
            violations.append(f"  merge-validate.yml: job {job_name!r} is missing")
            continue
        strategy = job.get("strategy") or {}
        # GitHub defaults strategy.fail-fast to true when the key is absent, so
        # the workflow must set it explicitly to false.
        if strategy.get("fail-fast") is not False:
            violations.append(f"  merge-validate.yml/{job_name}: strategy.fail-fast is {strategy.get('fail-fast')!r}, expected false so every shard runs and reports its failures in one pass (FAR-3779)")
        matrix = strategy.get("matrix") or {}
        if matrix.get("shard") != shards:
            violations.append(f"  merge-validate.yml/{job_name}: shard matrix changed to {matrix.get('shard')!r}, expected {shards!r}")

    backend_unit = jobs.get("backend-unit") or {}
    command_lines: list[str] = []
    for step in _steps(backend_unit):
        run_lines = str(step.get("run") or "").splitlines()
        for index, line in enumerate(run_lines):
            if "pytest tests/unit/" not in line:
                continue
            parts = [line]
            while parts[-1].rstrip().endswith("\\") and index + len(parts) < len(run_lines):
                parts.append(run_lines[index + len(parts)])
            command_lines = parts
            break
        if command_lines:
            break
    if not command_lines:
        violations.append("  merge-validate.yml/backend-unit: no pytest tests/unit/ invocation found")
    else:
        for token in " ".join(command_lines).split():
            cluster_exit_first = token.startswith("-") and not token.startswith("--") and "x" in token[1:]
            if token in ("-x", "--exitfirst", "--maxfail") or token.startswith("--maxfail=") or cluster_exit_first:
                violations.append(f"  merge-validate.yml/backend-unit: pytest run passes {token!r}, so a shard stops at its first failure instead of reporting every failure in one pass (FAR-3779)")
    assert not violations, "merge-validate.yml shard matrices no longer report every failure in one pass:\n" + "\n".join(violations)


def test_expensive_validation_jobs_are_not_gated_on_the_lint_preflight() -> None:
    """A lint failure must not skip the suites: one run reports lint and every suite together."""
    validate = _load(MERGE_VALIDATE)
    jobs = validate.get("jobs") or {}
    violations: list[str] = []
    for job_name in EXPENSIVE_VALIDATION_JOBS:
        job = jobs.get(job_name)
        if not isinstance(job, dict):
            violations.append(f"  merge-validate.yml: job {job_name!r} is missing")
            continue
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        if "backend-lint" in needs:
            violations.append(f"  merge-validate.yml/{job_name}: needs includes backend-lint, so a lint failure skips this suite and hides its failures from the same validation pass (FAR-3779)")
    assert not violations, "merge-validate.yml still gates its expensive jobs on the lint preflight:\n" + "\n".join(violations)


def test_validation_lint_preflight_runs_the_whole_tree_brand_scan() -> None:
    """The cheap preflight includes the documented dominant brand-drift check."""
    validate = _load(MERGE_VALIDATE)
    jobs = validate.get("jobs") or {}
    job = jobs.get("backend-lint")
    assert isinstance(job, dict), "merge-validate.yml: `backend-lint` job missing"
    steps = _steps(job)
    brand_steps = [step for step in steps if "test_brand_consistency.py" in str(step.get("run") or "")]
    assert len(brand_steps) == 1, "merge-validate.yml/backend-lint: expected exactly one brand-consistency preflight step"
    run = str(brand_steps[0].get("run") or "")
    assert "error::pytest.PytestUnraisableExceptionWarning" in run
    assert "--disable-warnings" in run
    assert "-k" not in run.split()
