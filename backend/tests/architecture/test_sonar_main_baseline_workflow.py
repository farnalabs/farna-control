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
SCRIPTS = REPO / ".github" / "scripts"
BASELINE_YML = WORKFLOWS / "sonar-main-baseline.yml"
CI_YML = WORKFLOWS / "ci.yml"
MERGE_VALIDATE_YML = WORKFLOWS / "merge-validate.yml"
INSTALL_SCANNER_SCRIPT = SCRIPTS / "install-sonar-scanner.sh"
RUN_SONAR_SCAN_SCRIPT = SCRIPTS / "run-sonar-scan.sh"
INSTALL_SCANNER_CALL = "bash .github/scripts/install-sonar-scanner.sh"
RUN_SONAR_SCAN_CALL = 'bash .github/scripts/run-sonar-scan.sh "${SCAN_ARGS[@]}"'

#: The only action this workflow needs, pinned to a full commit SHA.
CHECKOUT_USES = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"

#: Every ``uses:`` in the workflow must pin ``owner/repo@<40-hex-sha>``.
_SHA_PINNED_USES = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}")

#: Commands the post-merge baseline job must never run: no tests, no builds.
_BANNED_COMMAND_RE = re.compile(r"\b(?:pytest|pnpm|docker|npm)\b|\buv\s+run\b")

#: Any SCAN_ARGS declaration or in-place element assignment in the scan script.
_SCAN_ARGS_ASSIGN_RE = re.compile(r"(?m)^\s*SCAN_ARGS(?:\[[^\]]*\])?\+?=")

#: A literal shell statement that exits non-zero, not the text "exit 1".
_EXIT_ONE_RE = re.compile(r"(?m)^\s*exit 1\s*$")

#: Shell block openers and closers for the balanced-block check.
_THEN_LINE_RE = re.compile(r"(?m)\bthen\s*$")
_DO_LINE_RE = re.compile(r"(?m)\bdo\s*$")
_FI_LINE_RE = re.compile(r"(?m)^\s*fi\s*$")
_DONE_LINE_RE = re.compile(r"(?m)^\s*done\s*$")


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

    Returns an empty string when *opener* or *closer* is absent, so a missing
    or malformed guard becomes a named violation instead of matching a later
    guard's statements.
    """
    start = script.find(opener)
    if start == -1:
        return ""
    rest = script[start:]
    end = rest.find(closer)
    if end == -1:
        return ""
    return rest[: end + len(closer)]


def _guard_violations(block: str, label: str) -> list[str]:
    """Return violations for one fail-closed guard block.

    The block must carry exactly one error annotation and one non-zero exit, so
    deleting the closer (`fi`/`done`) cannot let the guard borrow the adjacent
    guard's fail-closed statements and still pass.
    """
    if not block:
        return [f"  no fail-closed guard found for {label}"]
    violations: list[str] = []
    if block.count("::error::") != 1:
        violations.append(f"  {label} guard has {block.count('::error::')} ::error:: annotation(s), expected 1")
    exits = _EXIT_ONE_RE.findall(block)
    if len(exits) != 1:
        violations.append(f"  {label} guard has {len(exits)} exit 1 statement(s), expected 1")
    return violations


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
    if group != "sonar-main-baseline-${{ github.ref }}":
        violations.append(f"  concurrency.group is {group!r}, expected 'sonar-main-baseline-${{{{ github.ref }}}}'")
    if concurrency.get("cancel-in-progress") is not False:
        violations.append(f"  concurrency.cancel-in-progress is {concurrency.get('cancel-in-progress')!r}, expected false")
    assert not violations, "sonar-main-baseline.yml concurrency is wrong:\n" + "\n".join(violations)


def test_single_baseline_job_runs_on_expected_runner() -> None:
    """One unconditional, non-advisory job on the hosted runner with the 30-minute budget."""
    job = _only_job()
    violations: list[str] = []
    if job.get("name") != "SonarCloud main baseline":
        violations.append(f"  job name is {job.get('name')!r}")
    if job.get("runs-on") != "ubicloud-standard-2":
        violations.append(f"  runs-on is {job.get('runs-on')!r}")
    if job.get("timeout-minutes") != 30:
        violations.append(f"  timeout-minutes is {job.get('timeout-minutes')!r}")
    if job.get("if") is not None:
        violations.append(f"  job has an `if:` condition ({job.get('if')!r}), so it could be skipped")
    if job.get("continue-on-error") is not None:
        violations.append(f"  job has continue-on-error={job.get('continue-on-error')!r}, making the baseline advisory")
    for step in _steps():
        if step.get("if") is not None:
            violations.append(f"  step {step.get('name')!r} has an `if:` condition ({step.get('if')!r}), so it could be skipped")
        if step.get("continue-on-error") is not None:
            violations.append(f"  step {step.get('name')!r} has continue-on-error={step.get('continue-on-error')!r}, making the step advisory")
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
    violations.extend(_guard_violations(guard_block, "missing validation run"))
    runs_api_guard = _block(run, 'if ! gh api "repos/${REPO}/actions/workflows/merge-validate.yml/runs?event=workflow_dispatch&head_sha=${SHA}&per_page=30" > "$RUNS_JSON"; then', "\nfi\n")
    violations.extend(_guard_violations(runs_api_guard, "runs API failure"))
    artifacts_api_guard = _block(run, 'if ! gh api "repos/${REPO}/actions/runs/${RUN_ID}/artifacts?per_page=100" > "$ARTIFACTS_JSON"; then', "\nfi\n")
    violations.extend(_guard_violations(artifacts_api_guard, "artifacts API failure"))
    artifact_guard = _block(run, "for ARTIFACT in coverage-report frontend-coverage; do", "\ndone\n")
    violations.extend(_guard_violations(artifact_guard, "coverage artifact"))
    jq_condition = '  if ! jq -e --arg name "$ARTIFACT" \'.artifacts | any(.name == $name and .expired == false)\' "$ARTIFACTS_JSON" >/dev/null; then'
    if jq_condition not in run:
        violations.append("  artifact check no longer requires exactly .name == $ARTIFACT and .expired == false through a negated jq -e predicate")
    violations.extend(_guard_violations(_block(run, jq_condition, "\n  fi\n"), "artifact jq predicate"))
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
        violations.extend(_guard_violations(_block(download_run, opener, "\nfi\n"), f"download failure ({command})"))
    if download_env.get("RUN_ID") != "${{ steps.resolve_run.outputs.run_id }}":
        violations.append(f"  download step RUN_ID is {download_env.get('RUN_ID')!r}, expected the resolve_run output")
    if download_env.get("GH_TOKEN") != "${{ github.token }}":
        violations.append(f"  download step GH_TOKEN is {download_env.get('GH_TOKEN')!r}, expected github.token")
    for path in ("backend/coverage.xml", "frontend/coverage/lcov.info"):
        opener = f"if ! test -s {path}; then"
        violations.extend(_guard_violations(_block(download_run, opener, "\nfi\n"), f"{path} test -s guard"))
    assert not violations, "sonar-main-baseline.yml coverage artifact handling drifted:\n" + "\n".join(violations)


def test_scanner_install_is_gpg_verified_pinned_and_exported() -> None:
    """The scanner install must stay the pinned, GPG-verified shared flow."""
    step = _step("install_scanner")
    env = step.get("env") or {}
    run = _code(step)
    assert INSTALL_SCANNER_SCRIPT.exists(), f"shared SonarScanner installer missing: {INSTALL_SCANNER_SCRIPT}"
    script = INSTALL_SCANNER_SCRIPT.read_text(encoding="utf-8")
    violations: list[str] = []
    if env:
        violations.append(f"  install step carries env override(s) {sorted(env)} - the pin lives in the shared installer")
    if INSTALL_SCANNER_CALL not in run:
        violations.append(f"  install step does not call the shared installer ({INSTALL_SCANNER_CALL})")
    if "679F1EE92B19609DE816FDE81DB198F93525EC1A" in run:
        violations.append("  install step inlines the GPG key instead of using the shared installer")
    if "8.1.0.6389" not in script:
        violations.append("  shared installer does not pin the SonarScanner version '8.1.0.6389'")
    for fragment in (
        "679F1EE92B19609DE816FDE81DB198F93525EC1A",
        "gpg --batch --verify /tmp/sonar-cli.zip.asc /tmp/sonar-cli.zip",
        'test -x "$SCANNER"',
        'echo "SCANNER=$SCANNER" >> "$GITHUB_ENV"',
        "failing closed (no unverified fallback)",
    ):
        if fragment not in script:
            violations.append(f"  shared installer is missing {fragment!r}")
    if script.count("$GITHUB_ENV") != 1:
        violations.append(f"  shared installer writes $GITHUB_ENV {script.count('$GITHUB_ENV')} time(s), expected only the SCANNER export")
    assert not violations, "sonar-main-baseline.yml SonarScanner install drifted from the pinned GPG-verified shared flow:\n" + "\n".join(violations)


def test_every_shell_block_is_balanced() -> None:
    """Each run script opens and closes the same number of shell blocks."""
    violations: list[str] = []
    for step in _steps():
        if not isinstance(step.get("run"), str):
            continue
        script = _code(step)
        thens = len(_THEN_LINE_RE.findall(script))
        fis = len(_FI_LINE_RE.findall(script))
        dos = len(_DO_LINE_RE.findall(script))
        dones = len(_DONE_LINE_RE.findall(script))
        if fis != thens:
            violations.append(f"  step {step.get('name')!r} has {thens} `then` line(s) but {fis} `fi` line(s)")
        if dones != dos:
            violations.append(f"  step {step.get('name')!r} has {dos} `do` line(s) but {dones} `done` line(s)")
    assert not violations, "sonar-main-baseline.yml has an unbalanced shell block:\n" + "\n".join(violations)


def test_only_the_scanner_path_is_exported_to_the_environment() -> None:
    """No workflow step writes GITHUB_ENV directly; only the shared installer does, once."""
    allowed = 'echo "SCANNER=$SCANNER" >> "$GITHUB_ENV"'
    env_lines: list[tuple[str, str]] = []
    violations: list[str] = []
    for step in _steps():
        if not isinstance(step.get("run"), str):
            continue
        for line in _code(step).splitlines():
            if "GITHUB_ENV" in line:
                env_lines.append((str(step.get("name") or ""), line.strip()))
    for step_name, line in env_lines:
        violations.append(f"  step {step_name!r} writes GITHUB_ENV directly: {line!r} - the shared installer owns the export")
    script = INSTALL_SCANNER_SCRIPT.read_text(encoding="utf-8")
    if script.count("$GITHUB_ENV") != 1 or allowed not in script:
        violations.append("  shared installer must be the single writer of the SCANNER GITHUB_ENV export")
    assert not violations, "sonar-main-baseline.yml can inject SONAR_* properties into later steps through GITHUB_ENV:\n" + "\n".join(violations)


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
    extra_env = sorted(set(env) - set(expected_env))
    if extra_env:
        violations.append(f"  scan step has unexpected env key(s): {extra_env}")
    if _load().get("env") is not None:
        violations.append("  workflow-level env is set; SONAR_* variables would be mapped onto sonar.* properties")
    if _only_job().get("env") is not None:
        violations.append("  job-level env is set; SONAR_* variables would be mapped onto sonar.* properties")
    for marker in ("SONAR_PULLREQUEST", "SONAR_QUALITYGATE", "SONAR_BRANCH_NAME"):
        if marker in run:
            violations.append(f"  scan run sets {marker}, which SonarScanner maps onto a sonar.* property")
    assignments = _SCAN_ARGS_ASSIGN_RE.findall(run)
    if len(assignments) != 1:
        violations.append(f"  expected exactly one SCAN_ARGS assignment, found {len(assignments)}")
    if "SCAN_ARGS=(-Dsonar.projectBaseDir=. -Dsonar.branch.name=main)" not in run:
        violations.append("  scan does not define SCAN_ARGS containing -Dsonar.branch.name=main")
    assignment = "SCAN_ARGS=(-Dsonar.projectBaseDir=. -Dsonar.branch.name=main)"
    if run.count("-Dsonar.branch.name=") != 1:
        violations.append(f"  expected exactly one -Dsonar.branch.name pin, found {run.count('-Dsonar.branch.name=')}")
    if RUN_SONAR_SCAN_CALL not in run:
        violations.append(f"  scan does not invoke the shared scanner runner ({RUN_SONAR_SCAN_CALL})")
    if assignment in run and RUN_SONAR_SCAN_CALL in run and run.index(assignment) > run.index(RUN_SONAR_SCAN_CALL):
        violations.append("  SCAN_ARGS is assigned after the scanner invocation")
    if "sonar.pullrequest." in run:
        violations.append("  scan passes a sonar.pullrequest.* property; the main baseline must not run in PR mode")
    if "sonar.qualitygate.wait=false" in run:
        violations.append("  scan disables the SonarCloud quality gate wait (sonar.qualitygate.wait=false)")
    if "-Dsonar.qualitygate.wait=" in run:
        violations.append("  scan overrides sonar.qualitygate.wait on the command line instead of inheriting sonar-project.properties")
    assert RUN_SONAR_SCAN_SCRIPT.exists(), f"shared SonarCloud scan runner missing: {RUN_SONAR_SCAN_SCRIPT}"
    scan_script = RUN_SONAR_SCAN_SCRIPT.read_text(encoding="utf-8")
    for fragment in (
        "NoSuchFileException: .*\\.git/\\.probe-",
        "attempted duplicate abstract class definition",
        "CE Task finished abnormally with status: FAILED",
        "for attempt in 1 2 3; do",
    ):
        if fragment not in scan_script:
            violations.append(f"  shared scan runner lost the bounded transient-failure handling fragment {fragment!r}")
    assert not violations, "sonar-main-baseline.yml scan step drifted:\n" + "\n".join(violations)


def test_sonar_workflows_share_one_scanner_install_and_scan_implementation() -> None:
    """ci.yml, merge-validate.yml and sonar-main-baseline.yml call the shared scripts.

    The install flow and the scan + CE-retry loop previously existed as copies in
    each workflow and had already drifted (CE TASK_ID parsing differed). The
    version pin, GPG key and transient-failure classification must live only in
    `.github/scripts/install-sonar-scanner.sh` and
    `.github/scripts/run-sonar-scan.sh`, with every SonarCloud workflow calling
    them instead of carrying its own copy.
    """
    violations: list[str] = []
    workflows = {
        "ci.yml": CI_YML,
        "merge-validate.yml": MERGE_VALIDATE_YML,
        "sonar-main-baseline.yml": BASELINE_YML,
    }
    for name, path in workflows.items():
        raw = path.read_text(encoding="utf-8")
        if INSTALL_SCANNER_CALL not in raw:
            violations.append(f"  {name}: does not call the shared scanner installer ({INSTALL_SCANNER_CALL})")
        if "679F1EE92B19609DE816FDE81DB198F93525EC1A" in raw:
            violations.append(f"  {name}: still inlines the SonarScanner GPG key")
        if "SONAR_SCANNER_VERSION:" in raw:
            violations.append(f"  {name}: still pins SONAR_SCANNER_VERSION inline instead of the shared installer")
    for name, path in workflows.items():
        if name == "ci.yml":
            continue
        raw = path.read_text(encoding="utf-8")
        if RUN_SONAR_SCAN_CALL not in raw:
            violations.append(f"  {name}: does not call the shared scanner runner ({RUN_SONAR_SCAN_CALL})")
        if "for attempt in 1 2 3; do" in raw:
            violations.append(f"  {name}: still carries its own inline scan retry loop")
    ci_raw = CI_YML.read_text(encoding="utf-8")
    if "bash .github/scripts/run-sonar-scan.sh --oneshot" not in ci_raw:
        violations.append("  ci.yml: PR-tier scan does not call the shared runner in --oneshot mode")
    assert not violations, "SonarCloud workflows do not share one scanner implementation:\n" + "\n".join(violations)
