"""Architecture guard: GHCR images are built natively and published multi-arch.

FAR-2343: publish-images.yml builds each image natively on an amd64 runner and
an arm64 runner, pushes each architecture by digest, and assembles the
multi-architecture manifest index with ``docker buildx imagetools create``.
This guard rejects a regression to amd64-only publication, QEMU emulation, a
single-architecture manifest, unguarded ``latest`` publication, or smoke checks
that stop running per architecture.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish-images.yml"
SYSTEM_REQUIREMENTS = REPO_ROOT / "docs" / "system-requirements.md"

_IMAGES = ("all-in-one", "backend", "frontend")
_EXPECTED_RUNNERS = {"amd64": "ubicloud-standard-2", "arm64": "ubuntu-24.04-arm"}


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


def test_system_requirements_marks_linux_arm64_containers_active() -> None:
    text = SYSTEM_REQUIREMENTS.read_text(encoding="utf-8")
    assert "### Container image architectures" in text
    assert "`linux/amd64` and `linux/arm64`" in text
    assert "No QEMU emulation is used" in text
    assert "not installable as a native bundle yet" in text
