from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish-images.yml"
SYSTEM_REQUIREMENTS = REPO_ROOT / "docs" / "system-requirements.md"

_IMAGES = ("all-in-one", "backend", "frontend")
_EXPECTED_RUNNERS = {"amd64": "ubicloud-standard-2", "arm64": "ubuntu-24.04-arm"}
_BOOT_SMOKE_STEP = "Smoke check — boot all-in-one stack"


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps") or []
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def _step_by_name(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {name!r} step, found {len(matches)}"
    return matches[0]


def test_every_image_builds_natively_for_amd64_and_arm64() -> None:
    build = _workflow()["jobs"]["build"]
    assert build["runs-on"] == "${{ matrix.runner }}"
    matrix = build["strategy"]["matrix"]["include"]
    entries = {(entry["image"], entry["arch"]): entry for entry in matrix}
    assert len(entries) == len(matrix)
    for image in _IMAGES:
        for arch in ("amd64", "arm64"):
            entry = entries[(image, arch)]
            assert entry["platform"] == f"linux/{arch}"
            assert entry["runner"] == _EXPECTED_RUNNERS[arch]
            suffix = "" if image == "all-in-one" else f"/{image}"
            assert entry["image_suffix"] == suffix


def test_builds_do_not_use_qemu_or_a_single_emulated_multi_platform_build() -> None:
    wf = _workflow()
    build_steps = _steps(wf["jobs"]["build"])
    build_step = next(step for step in build_steps if str(step.get("uses", "")).startswith("docker/build-push-action@"))
    assert build_step["with"]["platforms"] == "${{ matrix.platform }}"
    assert "docker/setup-qemu-action" not in WORKFLOW.read_text(encoding="utf-8")
    for job in wf["jobs"].values():
        for step in _steps(job):
            assert "qemu" not in str(step.get("run") or "").lower()


def test_build_job_refuses_to_run_under_emulation() -> None:
    guard = _step_by_name(_steps(_workflow()["jobs"]["build"]), "Verify native build runner architecture")
    assert guard["env"] == {"EXPECTED_ARCH": "${{ matrix.arch }}"}
    run = str(guard["run"])
    assert "uname -m" in run
    assert "arm64:aarch64|arm64:arm64" in run
    assert "exit 1" in run


def test_assemble_jobs_publish_multi_arch_manifest_with_imagetools_create() -> None:
    assemble = _workflow()["jobs"]["assemble"]
    assert set(assemble["needs"]) == {"release_gate", "build"}
    assert assemble["runs-on"] == "ubicloud-standard-2"
    images = {entry["image"] for entry in assemble["strategy"]["matrix"]["include"]}
    assert images == set(_IMAGES)
    steps = _steps(assemble)
    meta = next(step for step in steps if str(step.get("uses", "")).startswith("docker/metadata-action@"))
    tags = str(meta["with"]["tags"])
    assert "type=sha,prefix=" in tags
    assert "type=raw,value=latest,enable=${{ github.ref == 'refs/heads/main' && needs.release_gate.outputs.allow_latest == 'true' }}" in tags
    publish = _step_by_name(steps, "Create and verify multi-arch manifest index")
    run = str(publish["run"])
    assert "docker buildx imagetools create" in run
    assert "for ARCH in amd64 arm64" in run
    assert "does not contain both linux/amd64 and linux/arm64" in run


def test_release_freeze_and_hold_still_gate_latest() -> None:
    gate = _workflow()["jobs"]["release_gate"]
    assert gate["outputs"]["allow_latest"] == "${{ steps.gate.outputs.allow_latest }}"
    run = str(_step_by_name(_steps(gate), "Check release freeze marker")["run"])
    assert "git/ref/heads/release-freeze" in run
    assert "git/ref/heads/release-publication-hold" in run
    assert "refusing stable publication" in run


def test_smoke_checks_run_against_each_native_arch_image() -> None:
    steps = _steps(_workflow()["jobs"]["build"])
    import_farna = _step_by_name(steps, "Smoke check — import farna")
    nginx_all_in_one = _step_by_name(steps, "Smoke check — nginx -t (all-in-one)")
    nginx_frontend = _step_by_name(steps, "Smoke check — nginx -t (frontend)")
    assert import_farna["if"] == "matrix.image != 'frontend'"
    assert nginx_all_in_one["if"] == "matrix.image == 'all-in-one'"
    assert nginx_frontend["if"] == "matrix.image == 'frontend'"
    assert "docker run --rm --entrypoint python" in str(import_farna["run"])
    assert "docker run --rm --entrypoint nginx" in str(nginx_all_in_one["run"])
    assert "docker run --rm --add-host backend:127.0.0.1 --entrypoint nginx" in str(nginx_frontend["run"])
    for step in (import_farna, nginx_all_in_one, nginx_frontend):
        assert step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        assert "|| true" not in str(step["run"])


def test_all_in_one_boot_smoke_uses_the_normal_entrypoint_and_bounded_cleanup() -> None:
    """The all-in-one image must be proven to BOOT through /entrypoint.sh.

    The import and `nginx -t` smoke checks override the image entrypoint, so
    they prove binaries exist rather than that the image starts. The all-in-one
    entrypoint runs Alembic migrations, mints the evidence signing key, then
    hands off to supervisord (uvicorn + nginx + both SAQ workers). This smoke
    starts the built digest detached with NO `--entrypoint` override, against
    disposable Postgres and Redis on an isolated network, polls the bundled
    nginx `/healthz` endpoint in a bounded loop, verifies the entrypoint's
    migration and supervisord markers, and always tears everything down from an
    EXIT trap.
    """
    build = _workflow()["jobs"]["build"]
    steps = _steps(build)
    boot = _step_by_name(steps, _BOOT_SMOKE_STEP)
    violations: list[str] = []
    if boot.get("if") != "matrix.image == 'all-in-one'":
        violations.append(f"  boot smoke gate is {boot.get('if')!r}; it must run for every all-in-one matrix leg (amd64 and arm64)")
    matrix_arches = {entry["arch"] for entry in build["strategy"]["matrix"]["include"] if entry["image"] == "all-in-one"}
    if matrix_arches != {"amd64", "arm64"}:
        violations.append(f"  all-in-one matrix legs are {sorted(matrix_arches)!r}; the boot smoke must cover both amd64 and arm64")
    env = boot.get("env") or {}
    if env.get("DIGEST") != "${{ steps.build.outputs.digest }}":
        violations.append("  boot smoke does not use the freshly built digest")
    if env.get("SMOKE_ARCH") != "${{ matrix.arch }}":
        violations.append("  boot smoke does not identify the matrix architecture")
    run = str(boot.get("run") or "")
    commands = "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))
    if "--entrypoint" in commands:
        violations.append("  boot smoke overrides the image entrypoint; it must boot the normal /entrypoint.sh")
    if "docker run -d" not in commands:
        violations.append("  boot smoke does not start the all-in-one image detached")
    if "GITHUB_RUN_ID" not in run or "GITHUB_RUN_ATTEMPT" not in run:
        violations.append("  boot smoke container/network names are not scoped by GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT")
    if "trap cleanup EXIT" not in run:
        violations.append("  boot smoke has no EXIT trap; containers and network would leak on failure")
    if "docker rm -f" not in run:
        violations.append("  boot smoke cleanup does not remove its containers with docker rm -f")
    if "docker network rm" not in run:
        violations.append("  boot smoke cleanup does not remove its temporary network")
    if not re.search(r"for attempt in \$\(seq 1 [0-9]+\)", run):
        violations.append("  boot smoke has no bounded attempt loop")
    if "while true" in run:
        violations.append("  boot smoke uses an unbounded polling loop")
    if not re.search(r"sleep [0-9]+", run):
        violations.append("  boot smoke readiness poll has no bounded sleep interval")
    if "http://127.0.0.1:${HOST_PORT}/healthz" not in run:
        violations.append("  boot smoke does not poll the bundled nginx /healthz endpoint")
    if "postgres:16-alpine" not in run or "redis:8-alpine" not in run:
        violations.append("  boot smoke does not provide disposable Postgres and Redis for the all-in-one stack")
    if "Migrations complete." not in run or "Starting supervisord..." not in run:
        violations.append("  boot smoke does not verify the entrypoint completed migrations and started supervisord")
    if "exit 1" not in run:
        violations.append("  boot smoke never fails on an unhealthy boot")
    assert not violations, "all-in-one boot smoke is missing or regressed:\n" + "\n".join(violations)


def test_system_requirements_marks_linux_arm64_containers_active() -> None:
    text = SYSTEM_REQUIREMENTS.read_text(encoding="utf-8")
    assert "### Container image architectures" in text
    assert "`linux/amd64` and `linux/arm64`" in text
    assert "No QEMU emulation is used" in text
    assert "not installable as a native bundle yet" in text
    assert "Versioned container release tags" in text
