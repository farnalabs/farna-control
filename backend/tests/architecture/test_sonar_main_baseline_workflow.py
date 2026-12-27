"""Architecture pins for the SonarCloud main-baseline refresh workflow.

Merges to main never refreshed the SonarCloud main-branch baseline: the
validation run analyses the temporary validation PR in pull-request mode, and
SonarCloud exposes no API to promote a pull-request analysis to ``main``. The
post-merge ``.github/workflows/sonar-main-baseline.yml`` workflow closes the gap
by running ONLY the scanner on the landed commit and reusing the successful
``merge-validate.yml`` run's coverage artifacts for that exact SHA.

These tests pin the load-bearing properties of that workflow, because nothing
else exercises ``.github/workflows/``:

- push-to-main trigger only, read-only ``contents`` and ``actions``
  permissions, and non-cancelling concurrency;
- exactly one job whose run blocks execute no test or build command;
- a SHA-pinned checkout with full history and no persisted credentials, and
  every ``uses:`` pinned to a full 40-hex commit SHA;
- the validation-run lookup filters ``merge-validate.yml`` runs by
  ``event=workflow_dispatch`` and the pushed SHA, requires ``conclusion ==
  "success"``, and fails closed with ``::error::`` and ``exit 1`` when nothing
  matches;
- both coverage artifacts (``coverage-report`` and ``frontend-coverage``) must
  exist and be downloaded to the exact paths ``sonar-project.properties``
  declares, and those files must be non-empty;
- the scan pins ``-Dsonar.branch.name=main``, passes no ``sonar.pullrequest.*``
  property, and never disables the quality gate wait.

Every test reports actionable violations instead of a bare failure.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
WORKFLOWS = REPO / ".github" / "workflows"
BASELINE_YML = WORKFLOWS / "sonar-main-baseline.yml"

#: The only action this workflow needs, pinned to a full commit SHA.
CHECKOUT_USES = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"

#: Every ``uses:`` in the workflow must pin ``owner/repo@<40-hex-sha>``.
_SHA_PINNED_USES = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}")

#: Commands the post-merge baseline job must never run: no tests, no builds.
_BANNED_COMMAND_RE = re.compile(r"\b(?:pytest|pnpm|docker|npm)\b|\buv\s+run\b")


def _load() -> dict:
    assert BASELINE_YML.exists(), f"workflow missing: {BASELINE_YML}"
    data = yaml.safe_load(BASELINE_YML.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "sonar-main-baseline.yml: YAML root is not a mapping"
    return data


def _on_block(workflow: dict) -> dict:
    # PyYAML parses the bare key ``on`` as True.
    on = workflow.get("on", workflow.get(True))
    assert isinstance(on, dict), "sonar-main-baseline.yml: top-level 'on' block is not a mapping"
    return on


def _jobs() -> dict:
    jobs = _load().get("jobs") or {}
    assert isinstance(jobs, dict), "sonar-main-baseline.yml: jobs is not a mapping"
    return jobs


def _only_job() -> dict:
    jobs = _jobs()
    assert len(jobs) == 1, f"sonar-main-baseline.yml: expected one job, found {sorted(jobs)}"
    job = next(iter(jobs.values()))
    assert isinstance(job, dict), "sonar-main-baseline.yml: job is not a mapping"
    return job


def _steps() -> list[dict]:
    steps = _only_job().get("steps") or []
    return [step for step in steps if isinstance(step, dict)]


def _step(step_id: str) -> dict:
    matches = [step for step in _steps() if step.get("id") == step_id]
    assert len(matches) == 1, f"sonar-main-baseline.yml: expected exactly one step id {step_id!r}, found {len(matches)}"
    return matches[0]


def _run(step: dict) -> str:
    run = step.get("run")
    assert isinstance(run, str), f"sonar-main-baseline.yml: step {step.get('name')!r} has no run script"
    return run


def _code(step: dict) -> str:
    """The step's run script with full-line comments stripped.

    Structure assertions key on live shell content, never on a comment that
    happens to name the guard after it has been commented out.
    """
    return "\n".join(line for line in _run(step).splitlines() if not line.lstrip().startswith("#"))


def _block(script: str, opener: str, closer: str) -> str:
    """Return the shell block starting at *opener* and ending at *closer*.

    Returns an empty string when *opener* is absent, so a missing guard becomes
    a named violation rather than an IndexError.
    """
    start = script.find(opener)
    if start == -1:
        return ""
    rest = script[start:]
    end = rest.find(closer)
    if end == -1:
        return rest
    return rest[: end + len(closer)]


def test_workflow_triggers_only_on_push_to_main() -> None:
    """The baseline refresh must be triggered by a push to main and nothing else."""
    on = _on_block(_load())
    violations: list[str] = []
    if set(on) != {"push"}:
        violations.append(f"  expected only the push trigger, found {sorted(on)}")
    push = on.get("push")
    if not isinstance(push, dict):
        violations.append("  push trigger is not a mapping")
    else:
        branches = push.get("branches") or []
        if branches != ["main"]:
            violations.append(f"  push.branches is {branches!r}, expected exactly ['main']")
        if sorted(push) != ["branches"]:
            violations.append(f"  push trigger has unexpected filters: {sorted(push)}")
    assert not violations, "sonar-main-baseline.yml is not a push-to-main-only trigger:\n" + "\n".join(violations)


def test_workflow_permissions_are_read_only_contents_and_actions() -> None:
    """The workflow reads the repo and the Actions API; it needs nothing else."""
    permissions = _load().get("permissions") or {}
    assert isinstance(permissions, dict), "sonar-main-baseline.yml: permissions is not a mapping"
    violations: list[str] = []
    for scope in ("contents", "actions"):
        if permissions.get(scope) != "read":
            violations.append(f"  permissions.{scope} is {permissions.get(scope)!r}, expected 'read'")
    unexpected = sorted(set(permissions) - {"contents", "actions"})
    if unexpected:
        violations.append(f"  unexpected permission scope(s): {unexpected}")
    if _only_job().get("permissions") is not None:
        violations.append("  job-level permissions override the top-level read-only grant")
    assert not violations, "sonar-main-baseline.yml permissions are wrong:\n" + "\n".join(violations)


def test_workflow_does_not_cancel_in_progress_baseline_runs() -> None:
    """A newer push must not cancel an in-flight baseline refresh for the prior one."""
    concurrency = _load().get("concurrency")
    assert isinstance(concurrency, dict), "sonar-main-baseline.yml: concurrency is not a mapping"
    violations: list[str] = []
    group = str(concurrency.get("group") or "")
    if not group.startswith("sonar-main-baseline-"):
        violations.append(f"  concurrency.group is {group!r}, expected the sonar-main-baseline-* group")
    if concurrency.get("cancel-in-progress") is not False:
        violations.append(f"  concurrency.cancel-in-progress is {concurrency.get('cancel-in-progress')!r}, expected false")
    assert not violations, "sonar-main-baseline.yml concurrency is wrong:\n" + "\n".join(violations)


def test_single_baseline_job_runs_on_expected_runner() -> None:
    """One job on the hosted runner with the 30-minute budget."""
    job = _only_job()
    violations: list[str] = []
    if job.get("name") != "SonarCloud main baseline":
        violations.append(f"  job name is {job.get('name')!r}")
    if job.get("runs-on") != "ubicloud-standard-2":
        violations.append(f"  runs-on is {job.get('runs-on')!r}")
    if job.get("timeout-minutes") != 30:
        violations.append(f"  timeout-minutes is {job.get('timeout-minutes')!r}")
    assert not violations, "sonar-main-baseline.yml job definition drifted:\n" + "\n".join(violations)


def test_run_blocks_execute_no_test_or_build_command() -> None:
    """The workflow reuses validation coverage artifacts and must not re-run tests or builds."""
    violations: list[str] = []
    for step in _steps():
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for token in sorted(set(_BANNED_COMMAND_RE.findall(run))):
            violations.append(f"  step {step.get('name')!r} run block invokes banned command token {token!r}")
    assert not violations, "sonar-main-baseline.yml re-runs tests or builds; it must only scan the landed commit:\n" + "\n".join(violations)


def test_checkout_is_sha_pinned_with_full_history_and_no_credentials() -> None:
    """Full history for SCM/new-code detection, no persisted git credentials."""
    checkouts = [step for step in _steps() if str(step.get("uses") or "").startswith("actions/checkout@")]
    assert len(checkouts) == 1, f"sonar-main-baseline.yml: expected one checkout step, found {len(checkouts)}"
    checkout = checkouts[0]
    with_ = checkout.get("with") or {}
    violations: list[str] = []
    if checkout.get("uses") != CHECKOUT_USES:
        violations.append(f"  checkout uses {checkout.get('uses')!r}, expected the pinned {CHECKOUT_USES!r}")
    if with_.get("fetch-depth") != 0:
        violations.append(f"  fetch-depth is {with_.get('fetch-depth')!r}, expected 0 (full history for SCM/new-code detection)")
    if with_.get("persist-credentials") is not False:
        violations.append(f"  persist-credentials is {with_.get('persist-credentials')!r}, expected false")
    assert not violations, "sonar-main-baseline.yml checkout is not pinned/full-history/credential-free:\n" + "\n".join(violations)


def test_every_uses_reference_is_pinned_to_a_full_commit_sha() -> None:
    """No floating tag or branch: every action reference must be a 40-hex SHA."""
    uses_refs = [step["uses"] for step in _steps() if isinstance(step.get("uses"), str)]
    assert uses_refs, "sonar-main-baseline.yml: no uses: references found to pin"
    violations: list[str] = []
    for ref in uses_refs:
        if not _SHA_PINNED_USES.fullmatch(ref):
            violations.append(f"  uses: {ref!r} is not pinned to a 40-hex commit SHA")
    assert not violations, "sonar-main-baseline.yml has an unpinned action reference:\n" + "\n".join(violations)


def test_resolves_the_successful_validation_run_for_the_landed_sha() -> None:
    """The lookup must select the successful workflow_dispatch validation run for the pushed SHA."""
    step = _step("resolve_run")
    env = step.get("env") or {}
    run = _code(step)
    violations: list[str] = []
    expected_env = {
        "GH_TOKEN": "${{ github.token }}",
        "REPO": "${{ github.repository }}",
        "SHA": "${{ github.sha }}",
    }
    for key, value in expected_env.items():
        if env.get(key) != value:
            violations.append(f"  env {key} is {env.get(key)!r}, expected {value!r}")
    for fragment in (
        "merge-validate.yml/runs?event=workflow_dispatch",
        "head_sha=${SHA}",
        'select(.head_sha == $sha and .event == "workflow_dispatch" and .conclusion == "success")',
        "sort_by(.created_at) | reverse",
        "(.[0].id // empty)",
        'echo "run_id=${RUN_ID}" >> "$GITHUB_OUTPUT"',
    ):
        if fragment not in run:
            violations.append(f"  resolve step is missing the run-lookup fragment {fragment!r}")
    guard = 'if [ -z "$RUN_ID" ]; then'
    guard_block = _block(run, guard, "\nfi\n")
    if not guard_block:
        violations.append("  no missing-run guard for an empty resolved RUN_ID")
    else:
        if "::error::" not in guard_block:
            violations.append("  the missing-run guard does not emit a ::error:: annotation")
        if "exit 1" not in guard_block:
            violations.append("  the missing-run guard does not exit 1")
    artifact_guard = _block(run, "for ARTIFACT in coverage-report frontend-coverage; do", "\ndone\n")
    if not artifact_guard:
        violations.append("  no loop requiring both coverage-report and frontend-coverage artifacts")
    else:
        if ".expired == false" not in artifact_guard:
            violations.append("  the artifact check no longer rejects an expired artifact")
        if "::error::" not in artifact_guard:
            violations.append("  the artifact check does not emit a ::error:: annotation")
        if "exit 1" not in artifact_guard:
            violations.append("  the artifact check does not exit 1")
    assert not violations, "sonar-main-baseline.yml no longer fails closed on a missing validation run or artifact:\n" + "\n".join(violations)


def test_requires_and_downloads_both_coverage_artifacts() -> None:
    """Both artifacts must exist on the validation run and land at the sonar-project.properties paths."""
    download_step = _step("download_coverage")
    download_run = _code(download_step)
    download_env = download_step.get("env") or {}
    violations: list[str] = []
    expected_downloads = (
        'gh run download "$RUN_ID" --repo "$REPO" --name coverage-report --dir backend',
        'gh run download "$RUN_ID" --repo "$REPO" --name frontend-coverage --dir frontend/coverage',
    )
    for command in expected_downloads:
        if command not in download_run:
            violations.append(f"  download step is missing: {command}")
        opener = f"if ! {command}; then"
        guard_block = _block(download_run, opener, "\nfi\n")
        if not guard_block:
            violations.append(f"  download failure is not guarded (fail closed): {command}")
        else:
            if "::error::" not in guard_block:
                violations.append(f"  download failure guard has no ::error:: annotation: {command}")
            if "exit 1" not in guard_block:
                violations.append(f"  download failure guard does not exit 1: {command}")
    if download_env.get("RUN_ID") != "${{ steps.resolve_run.outputs.run_id }}":
        violations.append(f"  download step RUN_ID is {download_env.get('RUN_ID')!r}, expected the resolve_run output")
    if download_env.get("GH_TOKEN") != "${{ github.token }}":
        violations.append(f"  download step GH_TOKEN is {download_env.get('GH_TOKEN')!r}, expected github.token")
    for path in ("backend/coverage.xml", "frontend/coverage/lcov.info"):
        opener = f"if ! test -s {path}; then"
        guard_block = _block(download_run, opener, "\nfi\n")
        if not guard_block:
            violations.append(f"  download step does not verify {path} exists and is non-empty (test -s guard)")
        else:
            if "::error::" not in guard_block:
                violations.append(f"  {path} guard has no ::error:: annotation")
            if "exit 1" not in guard_block:
                violations.append(f"  {path} guard does not exit 1")
    assert not violations, "sonar-main-baseline.yml coverage artifact handling drifted:\n" + "\n".join(violations)


def test_scanner_install_is_gpg_verified_pinned_and_exported() -> None:
    """The scanner install must stay the pinned, GPG-verified flow."""
    step = _step("install_scanner")
    env = step.get("env") or {}
    run = _code(step)
    violations: list[str] = []
    if env.get("SONAR_SCANNER_VERSION") != "8.1.0.6389":
        violations.append(f"  SONAR_SCANNER_VERSION is {env.get('SONAR_SCANNER_VERSION')!r}, expected '8.1.0.6389'")
    for fragment in (
        "679F1EE92B19609DE816FDE81DB198F93525EC1A",
        "gpg --batch --verify /tmp/sonar-cli.zip.asc /tmp/sonar-cli.zip",
        'test -x "$SCANNER"',
        'echo "SCANNER=$SCANNER" >> "$GITHUB_ENV"',
        "failing closed (no unverified fallback)",
    ):
        if fragment not in run:
            violations.append(f"  install step is missing {fragment!r}")
    assert not violations, "sonar-main-baseline.yml SonarScanner install drifted from the pinned GPG-verified flow:\n" + "\n".join(violations)


def test_scan_pins_main_branch_without_pr_mode_or_gate_override() -> None:
    """The scan is main-only, keeps the quality gate wait, and retains the bounded transient handling."""
    step = _step("scan")
    env = step.get("env") or {}
    run = _code(step)
    violations: list[str] = []
    expected_env = {
        "SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}",
        "SONAR_HOST_URL": "https://sonarcloud.io",
        "SONAR_SCANNER_JAVA_OPTS": "-Xmx4g",
    }
    for key, value in expected_env.items():
        if env.get(key) != value:
            violations.append(f"  env {key} is {env.get(key)!r}, expected {value!r}")
    if "SCAN_ARGS=(-Dsonar.projectBaseDir=. -Dsonar.branch.name=main)" not in run:
        violations.append("  scan does not define SCAN_ARGS containing -Dsonar.branch.name=main")
    if run.count("-Dsonar.branch.name=") != 1:
        violations.append(f"  expected exactly one -Dsonar.branch.name pin, found {run.count('-Dsonar.branch.name=')}")
    if '"$SCANNER" "${SCAN_ARGS[@]}"' not in run:
        violations.append("  scan does not invoke the scanner with SCAN_ARGS")
    if "sonar.pullrequest." in run:
        violations.append("  scan passes a sonar.pullrequest.* property; the main baseline must not run in PR mode")
    if "sonar.qualitygate.wait=false" in run:
        violations.append("  scan disables the SonarCloud quality gate wait (sonar.qualitygate.wait=false)")
    if "-Dsonar.qualitygate.wait=" in run:
        violations.append("  scan overrides sonar.qualitygate.wait on the command line instead of inheriting sonar-project.properties")
    for fragment in (
        "NoSuchFileException: .*\\.git/\\.probe-",
        "attempted duplicate abstract class definition",
        "CE Task finished abnormally with status: FAILED",
        "for attempt in 1 2 3; do",
    ):
        if fragment not in run:
            violations.append(f"  scan lost the bounded transient-failure handling fragment {fragment!r}")
    assert not violations, "sonar-main-baseline.yml scan step drifted:\n" + "\n".join(violations)
