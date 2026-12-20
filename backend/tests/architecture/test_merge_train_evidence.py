"""Architecture pins for structured merge-train evidence, bounded retry,
fingerprint-guarded revalidation and the read-only diagnostic workflow.

These are static workflow checks (CI never executes `.github/workflows/`
itself), so a future edit cannot silently drop the evidence uploads, retry an
assertion into green, dispatch a blanket repair on unknown attribution, or give
the diagnostic workflow a privilege or a passing verdict.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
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


def _fingerprint_module() -> Any:
    fp_path = REPO_ROOT / ".github" / "scripts" / "merge_train_fingerprint.py"
    spec = importlib.util.spec_from_file_location("merge_train_fingerprint_arch", fp_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def test_attribution_unknown_for_any_non_test_failing_job() -> None:
    """A failing job with no test evidence keeps attribution unknown."""
    queue = _load(MERGE_QUEUE)
    triage = next(
        (step for step in _steps(queue.get("jobs", {}).get("merge", {})) if step.get("name") == "Triage build/validation failure"),
        None,
    )
    assert triage is not None, "merge-queue.yml: triage step missing"
    run = str(triage.get("run") or "")
    triage_helper = (REPO_ROOT / ".github" / "scripts" / "merge_train_triage.py").read_text(encoding="utf-8")
    violations: list[str] = []
    if ".github/scripts/merge_train_triage.py" not in run:
        violations.append("  merge-queue.yml/triage: does not call the executable triage helper")
    if "--failed-jobs" not in run or "--blocked" not in run:
        violations.append("  merge-queue.yml/triage: does not pass the failed jobs and blocked state to the triage helper")
    if "failing job(s) without test-level evidence" not in triage_helper:
        violations.append("  merge_train_triage.py: does not mark non-test failing jobs inconclusive")
    if "missing train-evidence report" not in triage_helper or "parse error" not in triage_helper:
        violations.append("  merge_train_triage.py: missing reports or parse errors are not inconclusive")
    if "empty or unavailable" not in triage_helper:
        violations.append("  merge_train_triage.py: an empty failed job list is not inconclusive")
    if "JOB_SHARDS" not in triage_helper:
        violations.append("  merge_train_triage.py: does not map failed jobs to their expected report shards")
    if "VALIDATE_RESULT" not in str(triage.get("env") or {}):
        violations.append("  merge-queue.yml/triage: fingerprint recording is not gated on a real validation failure result")
    if 'VALIDATE_RESULT:-}" = "failure"' not in run:
        violations.append("  merge-queue.yml/triage: does not gate fingerprint recording on VALIDATE_RESULT == failure")
    if 'FAILURE_RELIABLE" = "true" ] && [ "${VALIDATE_RESULT:-}" = "failure"' not in run:
        violations.append("  merge-queue.yml/triage: does not record a failure fingerprint for every reliable test-evidence failure")
    if 'ATTRIBUTION_CONCLUSIVE" = "true" ] && [ "${VALIDATE_RESULT:-}" = "failure"' in run:
        violations.append("  merge-queue.yml/triage: still requires conclusive PR attribution before recording the composition failure (FAR-3468)")
    if ".reliable // false" not in run:
        violations.append("  merge-queue.yml/triage: does not read the triage helper's reliability verdict")
    assert not violations, "merge-queue.yml can dispatch on unknown attribution or record a fingerprint without a validation:\n" + "\n".join(violations)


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


def test_merge_queue_consumes_evidence_and_never_scrapes_the_run_log() -> None:
    """The merge job downloads train-evidence-*; triage does not scrape logs."""
    queue = _load(MERGE_QUEUE)
    merge_job = queue.get("jobs", {}).get("merge", {})
    steps = _steps(merge_job)
    violations: list[str] = []
    downloads = [step for step in steps if "run download" in (step.get("run") or "") and "train-evidence-*" in (step.get("run") or "")]
    if not downloads:
        violations.append("  merge-queue.yml/merge: never downloads the train-evidence-* artifacts")
    elif downloads[0].get("if") != "always()":
        violations.append("  merge-queue.yml/merge: the train-evidence download is not if: always()")
    merged_runs = "\n".join(str(step.get("run") or "") for step in steps)
    if "--log-failed" in merged_runs:
        violations.append("  merge-queue.yml/merge: still scrapes a run console log (consumes structured evidence instead)")
    if re.search(r"gh run view[^\n]*--log", merged_runs):
        violations.append("  merge-queue.yml/merge: still scrapes a run console log via gh run view --log")
    triage = [step for step in steps if step.get("name") == "Triage build/validation failure"]
    if not triage:
        violations.append("  merge-queue.yml/merge: the build/validation triage step is missing")
    else:
        triage_run = str(triage[0].get("run") or "")
        train_evidence_source = (REPO_ROOT / "scripts" / "train_evidence.py").read_text(encoding="utf-8")
        if "train_evidence.py failure-record" not in triage_run:
            violations.append("  merge-queue.yml/merge: triage never renders the durable failure record comment")
        if "merge-train-failure-fingerprint:" not in train_evidence_source:
            violations.append("  train_evidence.py: the durable failure fingerprint marker is missing")
        if "merge-train-failing-files:" not in train_evidence_source:
            violations.append("  train_evidence.py: the failing-test selection marker is missing from the failure record")
    assert not violations, "merge-queue.yml no longer consumes sanitized evidence:\n" + "\n".join(violations)


def test_revalidation_is_fingerprint_guarded_with_bounded_escape() -> None:
    """Build guards revalidation on the exact fingerprint; validate skips only when blocked."""
    queue = _load(MERGE_QUEUE)
    build_job = queue.get("jobs", {}).get("build", {})
    build_steps = _steps(build_job)
    validate_job = queue.get("jobs", {}).get("validate", {})
    triage = next(
        (step for step in _steps(queue.get("jobs", {}).get("merge", {})) if step.get("name") == "Triage build/validation failure"),
        None,
    )
    violations: list[str] = []
    fingerprint_helper = (REPO_ROOT / ".github" / "scripts" / "merge_train_fingerprint.py").read_text(encoding="utf-8")
    guard = next((step for step in build_steps if step.get("id") == "fingerprint_guard"), None)
    if guard is None:
        violations.append("  merge-queue.yml/build: no fingerprint_guard step")
    else:
        guard_run = str(guard.get("run") or "")
        if "merge_train_fingerprint.py guard" not in guard_run:
            violations.append("  merge-queue.yml/build: guard does not call merge_train_fingerprint.py guard")
        if "TTL_MINUTES" not in str(guard.get("env") or {}):
            violations.append("  merge-queue.yml/build: guard has no bounded TTL escape")
    fingerprint = next((step for step in build_steps if step.get("id") == "fingerprint"), None)
    if fingerprint is None:
        violations.append("  merge-queue.yml/build: no fingerprint step")
    else:
        fingerprint_run = str(fingerprint.get("run") or "")
        for fragment in ("merge_train_fingerprint.py compute", "--state", "--branch", "merge-queue.yml", "merge-validate.yml", "merge-diagnose.yml"):
            if fragment not in fingerprint_run:
                violations.append(f"  merge-queue.yml/build: fingerprint step does not cover {fragment!r}")
        if "RUNNER_OS" not in fingerprint_helper or "ImageVersion" not in fingerprint_helper:
            violations.append("  merge_train_fingerprint.py: observe_environment does not record the actual runner environment")
        if "ubicloud-standard-2" in fingerprint_run or "--env" in fingerprint_run:
            violations.append("  merge-queue.yml/build: fingerprint step hardcodes or overrides the observed runner environment")
    for fragment in ("base_sha", "tree_sha", "ordered_heads"):
        if fragment not in fingerprint_helper:
            violations.append(f"  merge_train_fingerprint.py: compute does not cover {fragment!r}")
    validate_if = str(validate_job.get("if") or "")
    if "needs.build.outputs.revalidation_blocked != 'true'" not in validate_if:
        violations.append(f"  merge-queue.yml/validate: not gated on the revalidation guard ({validate_if!r})")
    if triage is None:
        violations.append("  merge-queue.yml/merge: triage step missing")
    else:
        triage_if = str(triage.get("if") or "")
        if "needs.build.outputs.revalidation_blocked == 'true'" not in triage_if:
            violations.append("  merge-queue.yml/merge: triage does not handle the revalidation-blocked path")
    assert not violations, "merge-queue.yml revalidation is not fingerprint-guarded with a bounded escape:\n" + "\n".join(violations)


def test_known_failing_composition_is_consulted_and_parked_by_admission() -> None:
    """FAR-3468: admission consults the known-failing record before full validation.

    The composition key is the existing fingerprint key (base SHA, ordered
    pinned source heads, asset hashes, environment); admission parks an
    unchanged recorded failure with no hold label and no penalty, and the TTL is
    the same bounded variable the build guard uses. The triage records the
    composition failure on a reliable failure regardless of name-based
    attribution.
    """
    queue = _load(MERGE_QUEUE)
    admit_source = (REPO_ROOT / ".github" / "scripts" / "merge_train_admit.py").read_text(encoding="utf-8")
    triage_source = (REPO_ROOT / ".github" / "scripts" / "merge_train_triage.py").read_text(encoding="utf-8")
    fp_module = _fingerprint_module()
    admit_steps = _steps(queue.get("jobs", {}).get("admit", {}))
    collect = next((step for step in admit_steps if step.get("id") == "collect"), None)
    build_steps = _steps(queue.get("jobs", {}).get("build", {}))
    fingerprint = next((step for step in build_steps if step.get("id") == "fingerprint"), None)
    violations: list[str] = []
    if collect is None:
        violations.append("  merge-queue.yml/admit: the collect step is missing")
    else:
        env = collect.get("env") or {}
        if "TRAIN_FINGERPRINT_TTL_MINUTES" not in env:
            violations.append("  merge-queue.yml/admit: does not pass the bounded known-failing TTL into admission")
    if fingerprint is not None:
        fp_run = str(fingerprint.get("run") or "")
        workflow_assets = tuple(re.findall(r"--asset\s+(\S+)", fp_run))
        if workflow_assets != tuple(fp_module.FINGERPRINT_ASSETS):
            violations.append("  merge_train_fingerprint.py: FINGERPRINT_ASSETS drifted from the workflow build fingerprint --asset list")
    if "check_known_failing_guard" not in admit_source:
        violations.append("  merge_train_admit.py: does not consult the recorded known-failing guard")
    if "def park_known_failing_composition" not in admit_source:
        violations.append("  merge_train_admit.py: has no known-failing park step")
    if admit_source.count("park_known_failing_composition(") < 2:
        violations.append("  merge_train_admit.py: the known-failing park step is never called from admission")
    if "parked_known_failing" not in admit_source:
        violations.append("  merge_train_admit.py: does not record the parked composition in the manifest")
    park_body = admit_source.split("def _post_park_comments", 1)[1].split("\ndef ", 1)[0] if "def _post_park_comments" in admit_source else ""
    if "labels" in park_body:
        violations.append("  merge_train_admit.py: the park notice touches labels (no hold label / no penalty is allowed)")
    if "known-failing" not in park_body:
        violations.append("  merge_train_admit.py: the park notice does not explain the known-failing park")
    if '"reliable"' not in triage_source:
        violations.append("  merge_train_triage.py: does not expose the failure-reliability verdict")
    assert not violations, "merge-queue.yml does not record and honour known-failing compositions (FAR-3468):\n" + "\n".join(violations)


def test_admit_and_build_fingerprint_environments_are_identical() -> None:
    """Admission observes the same environment the build fingerprint records.

    Both jobs run the same setup-uv Python and pass no per-step --env
    overrides, so both feed the fingerprint from the single shared
    observe_environment() source rather than divergent shell-derived values.
    """
    queue = _load(MERGE_QUEUE)
    jobs = queue.get("jobs", {})
    admit_job = jobs.get("admit", {})
    build_job = jobs.get("build", {})
    violations: list[str] = []
    if admit_job.get("runs-on") != build_job.get("runs-on"):
        violations.append(f"  merge-queue.yml: admit runs-on {admit_job.get('runs-on')!r} differs from build {build_job.get('runs-on')!r}")

    def _setup_uv_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
        return [step for step in _steps(job) if str(step.get("uses") or "").startswith("astral-sh/setup-uv@")]

    admit_steps = _steps(admit_job)
    build_steps = _steps(build_job)
    admit_uv = _setup_uv_steps(admit_job)
    build_uv = _setup_uv_steps(build_job)
    if len(admit_uv) != 1:
        violations.append(f"  merge-queue.yml/admit: expected one astral-sh/setup-uv step, found {len(admit_uv)}")
    elif len(build_uv) != 1 or admit_uv[0].get("with") != build_uv[0].get("with"):
        violations.append("  merge-queue.yml/admit: setup-uv configuration differs from the build job's fingerprint environment")

    collect = next((step for step in admit_steps if step.get("id") == "collect"), None)
    if collect is None or "python3 .github/scripts/merge_train_admit.py" not in str(collect.get("run") or ""):
        violations.append("  merge-queue.yml/admit: does not run admission with the shared python3 interpreter")
    elif admit_uv and admit_steps.index(admit_uv[0]) > admit_steps.index(collect):
        violations.append("  merge-queue.yml/admit: setup-uv must precede the collect step")
    if "--env" in str((collect or {}).get("run") or ""):
        violations.append("  merge-queue.yml/admit: collect overrides the shared observed environment with --env")

    fingerprint = next((step for step in build_steps if step.get("id") == "fingerprint"), None)
    if fingerprint is None:
        violations.append("  merge-queue.yml/build: no fingerprint step")
    else:
        fp_run = str(fingerprint.get("run") or "")
        if 'python3 "$TRUSTED_SCRIPTS_ROOT"/.github/scripts/merge_train_fingerprint.py compute' not in fp_run:
            violations.append("  merge-queue.yml/build: fingerprint step does not run with the shared python3 interpreter from the trusted main script capture")
        if "--env" in fp_run:
            violations.append("  merge-queue.yml/build: fingerprint overrides the shared observed environment with --env")
        if build_uv and build_steps.index(build_uv[0]) > build_steps.index(fingerprint):
            violations.append("  merge-queue.yml/build: setup-uv must precede the fingerprint step")
    runner_keys = ("RUNNER_OS", "RUNNER_ARCH", "ImageOS", "ImageVersion")
    collect_env = {k: v for k, v in ((collect or {}).get("env") or {}).items() if k in runner_keys}
    fingerprint_env = {k: v for k, v in ((fingerprint or {}).get("env") or {}).items() if k in runner_keys}
    if collect_env != fingerprint_env:
        violations.append(f"  merge-queue.yml: admit and build disagree on runner environment overrides ({collect_env!r} vs {fingerprint_env!r})")
    assert not violations, "admit and build observe different fingerprint environments:\n" + "\n".join(violations)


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
    queue_raw = MERGE_QUEUE.read_text(encoding="utf-8")
    if "merge-diagnose.yml" not in queue_raw:
        violations.append("  merge-queue.yml: never requests the bounded diagnostic reproduction")
    # The diagnostic dispatch must be its own advisory step, never a needs: gate.
    queue = _load(MERGE_QUEUE)
    for job_obj in (queue.get("jobs") or {}).values():
        if isinstance(job_obj, dict):
            needs = job_obj.get("needs") or []
            if "diagnose" in needs:
                violations.append("  merge-queue.yml: a job needs the diagnostic workflow - diagnostics must never gate")
    assert not violations, "merge-diagnose.yml violated the read-only/bounded diagnostic contract:\n" + "\n".join(violations)
