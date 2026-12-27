from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish-images.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
SYSTEM_REQUIREMENTS = REPO_ROOT / "docs" / "system-requirements.md"
RELEASE_PROCESS = REPO_ROOT / "docs" / "release-process.md"
CONTINUITY_AND_ESCROW = REPO_ROOT / "docs" / "continuity-and-escrow.md"
NATIVE_SINGLE_INSTALL = REPO_ROOT / "docs" / "product-map" / "infra" / "native-single-install.md"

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
    if "--network-alias postgres" not in commands or "--network-alias redis" not in commands:
        violations.append("  boot smoke does not alias its disposable dependencies as postgres and redis; the all-in-one URLs cannot resolve")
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


def _release_workflow() -> dict[str, Any]:
    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _normalised(text: str) -> str:
    return " ".join(text.split())


def test_release_builds_every_image_natively_for_amd64_and_arm64() -> None:
    workflow = _release_workflow()
    app_job = workflow["jobs"]["build-release-images"]
    assert app_job["runs-on"] == "${{ matrix.runner }}"
    entries = {(entry["image"], entry["arch"]): entry for entry in app_job["strategy"]["matrix"]["include"]}
    assert len(entries) == len(app_job["strategy"]["matrix"]["include"])
    for image in _IMAGES:
        for arch in ("amd64", "arm64"):
            entry = entries[(image, arch)]
            assert entry["platform"] == f"linux/{arch}"
            assert entry["runner"] == _EXPECTED_RUNNERS[arch]
            suffix = "" if image == "all-in-one" else f"/{image}"
            assert entry["image_suffix"] == suffix
    runner_job = workflow["jobs"]["build-runner-image"]
    assert runner_job["runs-on"] == "${{ matrix.runner }}"
    runner_entries = {entry["arch"]: entry for entry in runner_job["strategy"]["matrix"]["include"]}
    assert set(runner_entries) == {"amd64", "arm64"}
    for arch, opencode_arch in (("amd64", "x64"), ("arm64", "arm64")):
        entry = runner_entries[arch]
        assert entry["platform"] == f"linux/{arch}"
        assert entry["runner"] == _EXPECTED_RUNNERS[arch]
        assert entry["opencode_arch"] == opencode_arch
    runner_build = next(step for step in _steps(runner_job) if str(step.get("uses", "")).startswith("docker/build-push-action@"))
    # The runner Dockerfile defaults OPENCODE_ARCH=x64 and downloads the Node
    # tarball for that arch; the arm64 leg must pass its own architecture.
    assert runner_build["with"]["build-args"] == "OPENCODE_ARCH=${{ matrix.opencode_arch }}"


def test_release_builds_push_per_arch_digests_without_qemu() -> None:
    workflow = _release_workflow()
    assert "docker/setup-qemu-action" not in RELEASE_WORKFLOW.read_text(encoding="utf-8")
    for job_id in ("build-runner-image", "build-release-images"):
        steps = _steps(workflow["jobs"][job_id])
        guard = _step_by_name(steps, "Verify native build runner architecture")
        guard_run = str(guard["run"])
        assert "uname -m" in guard_run
        assert "refusing to build under emulation" in guard_run
        assert "exit 1" in guard_run
        build = next(step for step in steps if str(step.get("uses", "")).startswith("docker/build-push-action@"))
        with_ = build["with"]
        assert with_["platforms"] == "${{ matrix.platform }}"
        outputs = str(with_["outputs"])
        assert "push-by-digest=true" in outputs
        assert "name-canonical=true" in outputs
        assert "push=true" in outputs
        digest = _step_by_name(steps, "Export digest")
        assert "sha256:[0-9a-f]{64}" in str(digest["run"])
        for step in steps:
            assert "qemu" not in str(step.get("run") or "").lower()


def test_release_smoke_and_boot_checks_run_per_native_architecture() -> None:
    workflow = _release_workflow()
    steps = _steps(workflow["jobs"]["build-release-images"])
    import_farna = _step_by_name(steps, "Smoke check — import farna")
    assert import_farna["if"] == "matrix.image != 'frontend'"
    assert "docker run --rm --entrypoint python" in str(import_farna["run"])
    nginx_all_in_one = _step_by_name(steps, "Smoke check — nginx -t (all-in-one)")
    assert nginx_all_in_one["if"] == "matrix.image == 'all-in-one'"
    assert "docker run --rm --entrypoint nginx" in str(nginx_all_in_one["run"])
    nginx_frontend = _step_by_name(steps, "Smoke check — nginx -t (frontend)")
    assert nginx_frontend["if"] == "matrix.image == 'frontend'"
    assert "docker run --rm --add-host backend:127.0.0.1 --entrypoint nginx" in str(nginx_frontend["run"])
    for step in (import_farna, nginx_all_in_one, nginx_frontend):
        assert step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        assert "|| true" not in str(step["run"])
    boot = _step_by_name(steps, _BOOT_SMOKE_STEP)
    assert boot["if"] == "matrix.image == 'all-in-one'"
    assert boot["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert boot["env"]["SMOKE_ARCH"] == "${{ matrix.arch }}"
    run = str(boot["run"])
    commands = "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))
    assert "--entrypoint" not in commands
    assert "docker run -d" in commands
    assert "GITHUB_RUN_ID" in run
    assert "GITHUB_RUN_ATTEMPT" in run
    assert "trap cleanup EXIT" in run
    assert "docker rm -f" in commands
    assert "docker network rm" in commands
    assert re.search(r"for attempt in \$\(seq 1 [0-9]+\)", run)
    assert "while true" not in run
    assert re.search(r"sleep [0-9]+", run)
    assert "http://127.0.0.1:${HOST_PORT}/healthz" in run
    assert "postgres:16-alpine" in run
    assert "redis:8-alpine" in run
    assert "--network-alias postgres" in commands
    assert "--network-alias redis" in commands
    assert "Migrations complete." in run
    assert "Starting supervisord..." in run
    assert "exit 1" in run
    runner_steps = _steps(workflow["jobs"]["build-runner-image"])
    runner_smoke = _step_by_name(runner_steps, "Smoke check — opencode --version")
    assert "if" not in runner_smoke
    assert runner_smoke["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert "docker run --rm --entrypoint opencode" in str(runner_smoke["run"])
    assert "|| true" not in str(runner_smoke["run"])


def test_release_assembles_verified_multi_arch_manifest_indexes() -> None:
    workflow = _release_workflow()
    runner_assemble = _steps(workflow["jobs"]["assemble-runner-image"])
    runner_publish = _step_by_name(runner_assemble, "Create and verify runner-opencode multi-arch manifest index")
    runner_run = str(runner_publish["run"])
    assert "docker buildx imagetools create" in runner_run
    assert "does not contain both linux/amd64 and linux/arm64" in runner_run
    assert "refusing to publish a partial manifest index" in runner_run
    assert "runner_image_ref" in runner_run
    app_assemble = _steps(workflow["jobs"]["assemble-release-images"])
    app_publish = _step_by_name(app_assemble, "Create and verify multi-arch release manifest indexes")
    app_run = str(app_publish["run"])
    assert "docker buildx imagetools create" in app_run
    assert "for ARCH in amd64 arm64" in app_run
    assert "does not contain both linux/amd64 and linux/arm64" in app_run
    assert "refusing to publish a partial manifest index" in app_run
    assert workflow["jobs"]["assemble-runner-image"]["needs"] == ["release-prepare", "build-runner-image"]
    assert workflow["jobs"]["build-release-images"]["needs"] == ["release-prepare", "assemble-runner-image"]
    assert workflow["jobs"]["assemble-release-images"]["needs"] == ["release-prepare", "build-release-images"]


def test_release_consumes_assembled_indexes_and_resume_promote_stay_fail_closed() -> None:
    workflow = _release_workflow()
    release_job = workflow["jobs"]["release"]
    assert "assemble-runner-image" in release_job["needs"]
    assert "assemble-release-images" in release_job["needs"]
    release_steps = _steps(release_job)
    release_if = str(release_job["if"])
    assert "needs.release-prepare.result == 'success'" in release_if
    assert "needs.assemble-runner-image.result == 'success'" in release_if
    assert "needs.assemble-release-images.result == 'success'" in release_if
    assert "inputs.resume == true" in release_if
    verify_runner = _step_by_name(release_steps, "Verify assembled runner-opencode manifest and export digest")
    verify_images = _step_by_name(release_steps, "Verify assembled container image manifests and export digests")
    assert verify_runner["id"] == "publish_runner_image"
    assert verify_images["id"] == "publish_images"
    assert "inputs.resume != true" in str(verify_runner["if"])
    assert "inputs.resume != true" in str(verify_images["if"])
    assert "does not contain both linux/amd64 and linux/arm64" in str(verify_runner["run"])
    assert "does not contain both linux/amd64 and linux/arm64" in str(verify_images["run"])
    for job_id in ("build-runner-image", "assemble-runner-image", "build-release-images", "assemble-release-images"):
        condition = str(workflow["jobs"][job_id]["if"])
        assert "inputs.mode == 'cut'" in condition
        assert "inputs.mode == 'recut'" in condition
        assert "inputs.resume != true" in condition
        assert "needs.release-prepare.result == 'success'" in condition
    assert "needs.build-runner-image.result == 'success'" in str(workflow["jobs"]["assemble-runner-image"]["if"])
    assert "needs.assemble-runner-image.result == 'success'" in str(workflow["jobs"]["build-release-images"]["if"])
    assert "needs.build-release-images.result == 'success'" in str(workflow["jobs"]["assemble-release-images"]["if"])
    resume = _step_by_name(release_steps, "Reuse the existing RC images after proving them (resume only)")
    resume_run = str(resume["run"])
    assert 'docker buildx imagetools inspect "$reference" --raw' in resume_run
    assert "without both linux/amd64 and linux/arm64" in resume_run
    assert resume_run.index("without both linux/amd64 and linux/arm64") < resume_run.index("gh attestation verify")
    retag = _step_by_name(release_steps, "Retag container images for GA")
    retag_run = str(retag["run"])
    assert "docker buildx imagetools create" in retag_run
    assert "does not contain both linux/amd64 and linux/arm64" in retag_run
    # The source RC index is verified for both architectures before any stable
    # tag is created, so a single-architecture RC cannot repoint latest first.
    assert 'docker buildx imagetools inspect "ghcr.io/$image_name:$RC_TAG" --raw' in retag_run
    assert "refusing to retag GA tags" in retag_run
    preflight_error = retag_run.index("refusing to retag GA tags")
    preflight_loop_end = retag_run.index("done", preflight_error)
    assert preflight_loop_end < retag_run.index("docker buildx imagetools create")
    assert "docker pull" not in retag_run
    assert "docker tag" not in retag_run
    assert "docker push" not in retag_run
    assert "refusing to fall back to a single-architecture pull/tag/push" in retag_run


def test_release_image_jobs_declare_least_privilege_permissions() -> None:
    workflow = _release_workflow()
    for job_id in ("build-runner-image", "assemble-runner-image", "build-release-images", "assemble-release-images"):
        assert workflow["jobs"][job_id]["permissions"] == {"contents": "read", "packages": "write"}
    assert workflow["jobs"]["release-prepare"]["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "actions": "write",
    }
    assert workflow["jobs"]["release"]["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "actions": "write",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }


def test_release_prepare_tags_before_the_native_builds_consume_the_target() -> None:
    workflow = _release_workflow()
    prepare = workflow["jobs"]["release-prepare"]
    assert prepare["needs"] == ["preflight", "resolve-target"]
    assert prepare["if"] == "inputs.mode == 'cut' || inputs.mode == 'recut'"
    assert prepare["outputs"] == {
        "rc_tag": "${{ steps.rc-output.outputs.rc_tag }}",
        "early_freeze_sha": "${{ steps.early-freeze.outputs.freeze_sha }}",
        "target_sha": "${{ steps.rc-output.outputs.target_sha }}",
        "target_pinned": "${{ steps.rc-output.outputs.target_pinned }}",
        "publish_sha": "${{ steps.rc-output.outputs.publish_sha }}",
    }
    steps = _steps(prepare)
    ids = [step.get("id") for step in steps]
    freeze_index = ids.index("early-freeze")
    schema_index = ids.index("schema-freshness")
    cut_index = ids.index("cut")
    assert freeze_index < schema_index
    assert schema_index < cut_index
    assert "refs/heads/release-freeze:refs/heads/release-freeze" in str(steps[freeze_index]["run"])
    for job_id in ("build-runner-image", "assemble-runner-image", "build-release-images", "assemble-release-images"):
        assert "release-prepare" in workflow["jobs"][job_id]["needs"]
    for job_id in ("build-runner-image", "build-release-images"):
        checkout = _steps(workflow["jobs"][job_id])[0]
        assert checkout["with"]["ref"] == "${{ needs.release-prepare.outputs.publish_sha }}"


def test_multi_arch_docs_remove_amd64_only_versioned_release_claims() -> None:
    system_requirements = _normalised(SYSTEM_REQUIREMENTS.read_text(encoding="utf-8"))
    release_process = _normalised(RELEASE_PROCESS.read_text(encoding="utf-8"))
    continuity = _normalised(CONTINUITY_AND_ESCROW.read_text(encoding="utf-8"))
    native_install = _normalised(NATIVE_SINGLE_INSTALL.read_text(encoding="utf-8"))

    assert "published as the same multi-architecture manifest indexes covering `linux/amd64` and `linux/arm64` for all four images" in system_requirements
    assert "No QEMU emulation is used" in system_requirements
    assert "main-branch and versioned release container images are published for both `linux/amd64` and `linux/arm64`" in system_requirements
    assert "linux/amd64` only" not in system_requirements
    assert "amd64-only manifest" not in system_requirements

    assert "are multi-architecture manifest indexes covering `linux/amd64` and `linux/arm64` for all four images" in release_process
    assert "Each architecture is built on its matching native runner" in release_process
    assert "no QEMU emulation" in release_process
    assert "an all-in-one boot check for each architecture" in release_process
    assert "preflight-verifies every source RC manifest contains both architectures before moving any stable tag" in release_process
    assert "fails closed if a source or retagged index is incomplete" in release_process
    assert "its manifest index must contain both `linux/amd64` and `linux/arm64`" in release_process
    assert "the native image build and manifest-assembly jobs (`build-runner-image`, `assemble-runner-image`, `build-release-images`, `assemble-release-images`) carry `contents: read` and `packages: write`" in release_process
    assert "The `dry-run` rehearsal job carries only `contents: read`" in release_process
    assert "jobs that only read add at most the specific read scope they need" in release_process
    assert "are `linux/amd64` **only**" not in release_process
    assert "falling back to pull/tag/push" not in release_process

    assert "Main-branch and versioned release container images are published as multi-architecture manifest indexes covering `linux/amd64` and `linux/arm64`" in continuity
    assert "no QEMU emulation is used" in continuity
    assert "remain `linux/amd64` only" not in continuity

    assert "Main-branch and versioned container images are published as multi-architecture indexes for `linux/amd64` and `linux/arm64`, built natively without QEMU" in native_install
    assert "versioned container release tags remain `linux/amd64` only" not in native_install
