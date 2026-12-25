"""Contract checks for the verifier reusable-workflow secret probe (FAR-3586).

The probe reproduces the verifier release's secret plumbing without releasing
anything. It has two shapes, mirroring the two ways verifier-release.yml reads
its signing secrets:

* a reusable-workflow call: the outer ``probe`` job has NO environment and
  passes the SAME explicit ``secrets:`` mapping as verifier-release.yml's build
  job; the inner job declares ``environment: verifier-release`` and reports
  only NAME=OK / NAME=EMPTY for each of the EIGHT build-call secrets, never a
  value or a length;
* a direct job: the outer ``probe-direct`` job declares
  ``environment: verifier-release`` and maps ALL NINE signing secrets (the
  eight build-call names plus MINISIGN_SECRET_KEY) straight into its step env,
  the shape verifier-release.yml's release job and the signing canary use.

The expected signing-secret names are DERIVED from verifier-release.yml: the
build job's explicit mapping (the names the reusable call passes) and, for the
direct job, that set plus MINISIGN_SECRET_KEY, which the release job reads
directly from the same ``verifier-release`` environment. The probe cannot drift
from the real release workflow without failing here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
VERIFIER_RELEASE = WORKFLOWS / "verifier-release.yml"
VERIFIER_BINARIES = WORKFLOWS / "verifier-binaries.yml"
PROBE_OUTER = WORKFLOWS / "verifier-secret-probe-outer.yml"
PROBE_INNER = WORKFLOWS / "verifier-secret-probe-inner.yml"

PROBE_ENVIRONMENT = "verifier-release"
MINISIGN_SECRET_KEY = "MINISIGN_SECRET_KEY"
CALL_TARGET = "./.github/workflows/verifier-secret-probe-inner.yml"
OUTER_PROBE_JOB = "probe"
OUTER_DIRECT_JOB = "probe-direct"
_SECRET_EXPR = re.compile(r"\$\{\{[^{}]*\bsecrets\s*[.\[]")


def _load(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"workflow file missing: {path}"
    parsed: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), f"{path.name}: workflow root is not a mapping"
    return parsed


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML resolves an unquoted `on` key to boolean True (YAML 1.1).
    raw: Any = workflow.get("on", workflow.get(True))
    assert isinstance(raw, dict), "workflow must declare at least one trigger as a mapping"
    return raw


def _single_job(workflow: dict[str, Any], workflow_name: str) -> tuple[str, dict[str, Any]]:
    jobs: Any = workflow.get("jobs")
    assert isinstance(jobs, dict), f"{workflow_name}: jobs must be a mapping"
    assert len(jobs) == 1, f"{workflow_name}: expected exactly one job, found {sorted(jobs)}"
    job_id, job = next(iter(jobs.items()))
    assert isinstance(job, dict), f"{workflow_name}: job {job_id!r} is not a mapping"
    return str(job_id), job


def _outer_jobs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs: Any = workflow.get("jobs")
    assert isinstance(jobs, dict), f"{PROBE_OUTER.name}: jobs must be a mapping"
    assert set(jobs) == {OUTER_PROBE_JOB, OUTER_DIRECT_JOB}, f"{PROBE_OUTER.name}: expected the two probe jobs, found {sorted(jobs)}"
    for job_id, job in jobs.items():
        assert isinstance(job, dict), f"{PROBE_OUTER.name}: job {job_id!r} is not a mapping"
    return {str(job_id): job for job_id, job in jobs.items()}


def _release_build_secret_mapping() -> dict[str, str]:
    jobs: Any = _load(VERIFIER_RELEASE).get("jobs")
    assert isinstance(jobs, dict), "verifier-release.yml: jobs must be a mapping"
    build = jobs.get("build")
    assert isinstance(build, dict), "verifier-release.yml: build job missing"
    secrets: Any = build.get("secrets")
    assert isinstance(secrets, dict), "verifier-release.yml: build job has no explicit secrets mapping"
    assert secrets, "verifier-release.yml: build job secrets mapping is empty"
    return {str(name): str(value) for name, value in secrets.items()}


def _verifier_release_text() -> str:
    assert VERIFIER_RELEASE.is_file(), f"workflow file missing: {VERIFIER_RELEASE}"
    return VERIFIER_RELEASE.read_text(encoding="utf-8")


def _build_secret_names() -> set[str]:
    return set(_release_build_secret_mapping())


def _signing_secret_names() -> set[str]:
    return _build_secret_names() | {MINISIGN_SECRET_KEY}


def _verifier_binaries_call_secret_names() -> set[str]:
    triggers = _triggers(_load(VERIFIER_BINARIES))
    call: Any = triggers.get("workflow_call")
    assert isinstance(call, dict), "verifier-binaries.yml: workflow_call trigger missing"
    secrets: Any = call.get("secrets")
    assert isinstance(secrets, dict), "verifier-binaries.yml: workflow_call secrets missing"
    return {str(name) for name in secrets}


def _secret_expression_paths(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every path whose scalar value carries a ``${{ secrets... }}`` expression."""
    if isinstance(node, str):
        return [path] if _SECRET_EXPR.search(node) else []
    if isinstance(node, dict):
        found: list[tuple[Any, ...]] = []
        for key, value in node.items():
            found.extend(_secret_expression_paths(value, (*path, key)))
        return found
    if isinstance(node, list):
        found = []
        for index, item in enumerate(node):
            found.extend(_secret_expression_paths(item, (*path, index)))
        return found
    return []


def _run_blocks(workflow: dict[str, Any]) -> list[str]:
    blocks: list[str] = []
    for job in (workflow.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                blocks.append(step["run"])
    return blocks


def _run_steps(job: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    steps: Any = job.get("steps")
    assert isinstance(steps, list), f"{job_name} must have a steps list"
    run_steps = [step for step in steps if isinstance(step, dict) and isinstance(step.get("run"), str)]
    assert len(run_steps) == 1, f"{job_name} must have exactly one run step"
    return run_steps


def _assert_presence_probe_step(step: dict[str, Any], expected: set[str]) -> None:
    assert step.get("shell") == "bash", "the probe step must run under bash"
    env: Any = step.get("env")
    assert isinstance(env, dict), "the probe step must pass each secret into env"
    assert set(env) == expected, "probe step env names must equal the expected signing-secret names"
    for name in expected:
        assert env[name] == "${{ secrets." + name + " }}", f"{name} must be mapped into env from secrets.{name}"

    script: str = step["run"]
    assert "${{" not in script, "the run body must reference secrets only via shell variables, never a ${{ }} expression"
    assert "secrets." not in script, "the run body must never read the secrets context"
    assert 'value="${!name:-}"' in script
    assert 'if [ -n "$value" ]; then' in script
    assert 'echo "${name}=OK"' in script
    assert 'echo "${name}=EMPTY"' in script
    assert "missing=1" in script
    assert 'if [ "$missing" -ne 0 ]' in script
    assert "exit 1" in script
    for name in expected:
        assert name in script, f"the probe must report {name}"
    # No value or length may be echoed: no printing line may interpolate the
    # value, and no length/byte-count operator may appear anywhere.
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith(("echo ", "printf ")):
            assert "$value" not in stripped, f"a printing line interpolates the secret value: {stripped!r}"
            assert "${#" not in stripped, f"a printing line measures the secret length: {stripped!r}"
    assert "${#" not in script, "the probe must not measure a secret's length"
    assert "wc -" not in script, "the probe must not measure a secret's byte/word/char count"


def test_outer_caller_mapping_matches_the_verifier_release_build_mapping() -> None:
    expected = _release_build_secret_mapping()
    outer = _load(PROBE_OUTER)
    caller = _outer_jobs(outer)[OUTER_PROBE_JOB]

    assert caller.get("uses") == CALL_TARGET
    mapping: Any = caller.get("secrets")
    assert isinstance(mapping, dict), "outer caller job must carry an explicit secrets mapping"
    assert mapping == expected, f"outer mapping != verifier-release build mapping: extra={sorted(set(mapping) - set(expected))} missing={sorted(set(expected) - set(mapping))}"
    for name in expected:
        assert mapping[name] == "${{ secrets." + name + " }}", f"{name} must pass through secrets.{name}"
    assert MINISIGN_SECRET_KEY not in mapping, "the build call does not pass MINISIGN_SECRET_KEY; the direct job checks it"

    # The caller job must have NO environment, matching verifier-release's build
    # call, so the probe tests the called job's environment resolution, not the
    # caller's.
    assert "environment" not in caller, "outer caller job must have no environment"
    assert "environment" not in outer, "outer workflow must declare no workflow-level environment"
    assert "steps" not in caller, "a reusable-workflow caller job cannot carry steps"
    assert "runs-on" not in caller, "a reusable-workflow caller job cannot carry runs-on"


def test_outer_is_dispatch_only_and_grants_only_contents_read() -> None:
    outer = _load(PROBE_OUTER)
    triggers = _triggers(outer)
    assert set(triggers) == {"workflow_dispatch"}, "outer workflow must be manually dispatchable only"

    for job_id, job in _outer_jobs(outer).items():
        permissions: Any = job.get("permissions")
        assert isinstance(permissions, dict), f"{job_id}: outer job must declare permissions"
        assert permissions == {"contents": "read"}, f"{job_id}: outer job must grant contents: read only"
        assert "id-token" not in permissions, f"{job_id}: the probe has no Azure login, so it must not request id-token"
    workflow_permissions: Any = outer.get("permissions") or {}
    assert isinstance(workflow_permissions, dict)
    assert "id-token" not in workflow_permissions, "outer workflow must not request id-token"


def test_outer_direct_job_maps_all_signing_secrets_from_the_verifier_release_environment() -> None:
    expected = _signing_secret_names()
    assert len(expected) == 9, "the verifier release has nine signing secrets: the eight build-call secrets plus MINISIGN_SECRET_KEY"
    assert MINISIGN_SECRET_KEY in expected

    outer = _load(PROBE_OUTER)
    direct = _outer_jobs(outer)[OUTER_DIRECT_JOB]

    assert direct.get("environment") == PROBE_ENVIRONMENT, "direct job must declare environment: verifier-release"
    assert direct.get("runs-on"), "direct job must name a runner"
    run_steps = _run_steps(direct, f"{PROBE_OUTER.name}: {OUTER_DIRECT_JOB}")
    _assert_presence_probe_step(run_steps[0], expected)


def test_inner_declares_the_build_call_secrets_and_the_verifier_release_environment() -> None:
    expected = _build_secret_names()
    assert len(expected) == 8, "the build call passes eight signing secrets (AZURE_* and MACOS_*)"
    assert MINISIGN_SECRET_KEY not in expected, "MINISIGN_SECRET_KEY is read directly by the release job, not passed through the build call"
    inner = _load(PROBE_INNER)

    assert "secrets." + MINISIGN_SECRET_KEY in _verifier_release_text(), "MINISIGN_SECRET_KEY must be a verifier-release secret"
    assert expected == _verifier_binaries_call_secret_names(), "the verifier-release build mapping must equal the reusable workflow's declared secret names"

    triggers = _triggers(inner)
    assert set(triggers) == {"workflow_call"}, "inner workflow must be reusable via workflow_call only"
    call: Any = triggers["workflow_call"]
    call_secrets: Any = call.get("secrets")
    assert isinstance(call_secrets, dict), "inner workflow_call must declare its secrets"
    assert set(call_secrets) == expected, "inner workflow_call secrets must be the eight build-call signing-secret names"
    for name, spec in call_secrets.items():
        assert isinstance(spec, dict), f"{name}: workflow_call secret must be a mapping"
        assert spec.get("required") is False, f"{name}: workflow_call secret must be optional"

    _inner_job_id, inner_job = _single_job(inner, PROBE_INNER.name)
    assert inner_job.get("environment") == PROBE_ENVIRONMENT, "called job must declare environment: verifier-release"
    assert inner_job.get("runs-on"), "inner job must name a runner"


def test_inner_env_mapping_and_reporting_never_expose_a_secret_value() -> None:
    expected = _build_secret_names()
    inner = _load(PROBE_INNER)
    _inner_job_id, inner_job = _single_job(inner, PROBE_INNER.name)

    run_steps = _run_steps(inner_job, f"{PROBE_INNER.name}: {_inner_job_id}")
    _assert_presence_probe_step(run_steps[0], expected)
    assert MINISIGN_SECRET_KEY not in str(run_steps[0]), "the inner probe must not mention MINISIGN_SECRET_KEY, which the build call does not pass"


def test_no_secret_expression_appears_outside_the_two_mappings() -> None:
    outer = _load(PROBE_OUTER)
    inner = _load(PROBE_INNER)
    inner_job_id, _inner_job = _single_job(inner, PROBE_INNER.name)

    outer_paths = _secret_expression_paths(outer)
    assert outer_paths, "the outer mappings must carry secret expressions"
    for path in outer_paths:
        job_id = path[1]
        if job_id == OUTER_PROBE_JOB:
            assert path[:3] == ("jobs", OUTER_PROBE_JOB, "secrets"), f"outer caller secret expression outside the caller secrets mapping: {path}"
            assert len(path) == 4, f"unexpected outer caller secret expression path: {path}"
        else:
            assert job_id == OUTER_DIRECT_JOB, f"outer secret expression on an unknown job: {path}"
            assert path[:3] == ("jobs", OUTER_DIRECT_JOB, "steps"), f"direct-job secret expression outside a step: {path}"
            assert len(path) == 6, f"unexpected direct-job secret expression path: {path}"
            assert path[4] == "env", f"direct-job secret expression must live in a step's env mapping, not {path}"

    inner_paths = _secret_expression_paths(inner)
    assert inner_paths, "the inner env mapping must carry secret expressions"
    for path in inner_paths:
        assert path[:3] == ("jobs", inner_job_id, "steps"), f"inner secret expression outside a step: {path}"
        assert len(path) == 6, f"unexpected inner secret expression path: {path}"
        assert path[4] == "env", f"inner secret expression must live in a step's env mapping, not {path}"

    for block in _run_blocks(outer) + _run_blocks(inner):
        assert "${{" not in block, "a run block must never carry a ${{ }} secret expression"
        assert "secrets." not in block, "a run block must never reference the secrets context"
