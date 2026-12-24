"""Contract checks for the digest-pinned verifier container image workflow (FAR-3266).

The verifier container is published by ``.github/workflows/verifier-container.yml``
from ``packaging/farna-verifier/Dockerfile``. The workflow is the security
boundary: it must resolve the ``verifier-v*`` release tag to a commit, read that
commit's ``TOOL_VERSION`` as text without executing tag code, refuse a mismatch,
prove the commit is reachable from ``origin/main``, assert the verified release
checkout's own ``TOOL_VERSION`` matches, install the immutable published
``farna-verifier`` distribution for that version, pin the published artefact by
its digest, attest that digest with build provenance
(``actions/attest-build-provenance`` - there is no cosign signature) and prove
both the image and the attestation before the job ends. These tests pin each of
those properties in the parsed YAML and execute the publish assertion against a
release checkout whose version differs from the workflow tree, so a removal or
wrong-tree lookup fails here instead of reaching a release.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-container.yml"
VERIFIER_RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-release.yml"
DOCKERFILE = REPO_ROOT / "packaging" / "farna-verifier" / "Dockerfile"
VERIFIER_SOURCE = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_verifier_binary.py"
IMAGE = "ghcr.io/farnalabs/farna-verifier"
SIGNER_WORKFLOW = "farnalabs/farna-control/.github/workflows/verifier-container.yml"
SOURCE_CHECKOUT_STEP = "Check out the verified release commit to assert its TOOL_VERSION"
ASSERT_STEP = "Assert the release checkout is the verified commit and matches TOOL_VERSION"


def _load_workflow() -> dict[str, Any]:
    parsed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def _triggers() -> dict[Any, Any]:
    workflow = _load_workflow()
    # PyYAML resolves the unquoted `on` key to boolean True (YAML 1.1).
    raw = workflow.get("on", workflow.get(True))
    assert isinstance(raw, dict)
    return raw


def _job(job_id: str) -> dict[str, Any]:
    job = _load_workflow()["jobs"][job_id]
    assert isinstance(job, dict)
    return job


def _step(job_id: str, name: str) -> dict[str, Any]:
    steps = _job(job_id)["steps"]
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r} in {job_id}, found {len(matches)}"
    return dict(matches[0])


def _step_names(job_id: str) -> list[str]:
    return [str(step.get("name", "")) for step in _job(job_id)["steps"]]


def _run_script(job_id: str, name: str) -> str:
    script = _step(job_id, name).get("run")
    assert isinstance(script, str)
    return script


def _verifier_tool_version() -> str:
    match = re.search(r'^TOOL_VERSION = "([^"]+)"', VERIFIER_SOURCE.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None, "scripts/verify_evidence_pack.py must declare TOOL_VERSION"
    return match.group(1)


def _workflow_strings(node: Any) -> list[str]:
    strings: list[str] = []
    if isinstance(node, str):
        strings.append(node)
    elif isinstance(node, dict):
        for key, value in node.items():
            strings.extend(_workflow_strings(key))
            strings.extend(_workflow_strings(value))
    elif isinstance(node, list):
        for value in node:
            strings.extend(_workflow_strings(value))
    return strings


def test_workflow_is_dispatch_only_with_required_version_and_no_dead_release_trigger() -> None:
    triggers = _triggers()
    assert set(triggers) == {"workflow_dispatch"}
    # A `release: published` trigger is dead for verifier releases: the release
    # is created with github.token, and GitHub suppresses release events from
    # GITHUB_TOKEN. It would also race publish-pypi (the wheel the Dockerfile
    # pip-installs). The dispatch job in verifier-release.yml replaces it.
    assert "release" not in triggers

    dispatch = triggers["workflow_dispatch"]
    assert isinstance(dispatch, dict)
    assert set(dispatch["inputs"]) == {"version"}
    version = dispatch["inputs"]["version"]
    assert version["required"] is True
    assert version["type"] == "string"
    assert str(version["description"]).strip()


def test_verifier_release_dispatches_the_container_workflow_after_publish_pypi() -> None:
    """FAR-3266: the release workflow explicitly dispatches the container workflow.

    The container workflow's Dockerfile pip-installs the published wheel, so the
    dispatch must run only after publish-pypi has succeeded (and verified the
    published file set and digests). A dispatch via `gh workflow run` on
    refs/heads/main is exempt from GitHub's GITHUB_TOKEN trigger suppression and
    runs main's reviewed workflow definition.
    """
    release_workflow = yaml.safe_load(VERIFIER_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = release_workflow["jobs"]["dispatch-container"]
    needs = job["needs"]
    needs_list = [needs] if isinstance(needs, str) else list(needs)
    assert "publish-pypi" in needs_list, "dispatch-container must wait for publish-pypi so the wheel exists on PyPI"
    assert "verify-version" in needs_list
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert "environment" not in job, "the container dispatch must not pause on the pypi approval-gated environment"
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])

    steps = [step for step in job["steps"] if "gh workflow run verifier-container.yml" in str(step.get("run", ""))]
    assert len(steps) == 1, "expected exactly one verifier-container dispatch step"
    dispatch_step = steps[0]
    assert dispatch_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert dispatch_step["env"]["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    script = dispatch_step["run"]
    assert 'gh workflow run verifier-container.yml --repo "$REPO" --ref main -f "version=${VERSION}"' in script
    assert "exit 1" in script
    assert "::error::" in script

    # Ordering: publish-pypi's verification step is what proves the wheel exists;
    # dispatch-container needs publish-pypi, so it cannot run before that step.
    pypi_steps = [step.get("name") for step in release_workflow["jobs"]["publish-pypi"]["steps"]]
    assert "Verify the PyPI publication against this build" in pypi_steps


def test_the_request_step_requires_workflow_dispatch_from_main_and_normalises_the_version() -> None:
    step = _step("verify-version", "Validate the event, the ref and the requested version")
    assert step["id"] == "request"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["env"]["REF"] == "${{ github.ref }}"
    assert step["env"]["REQUESTED_VERSION"] == "${{ inputs.version }}"
    assert "RELEASE_TAG" not in step["env"], "the dead release-event path must not be wired into the request step"
    script = step["run"]
    assert 'if [ "${EVENT_NAME:?an event name is required}" != "workflow_dispatch" ]; then' in script
    assert 'if [ "${REF:?a dispatch ref is required}" != "refs/heads/main" ]; then' in script
    assert "refusing event" in script
    assert 'raw="${REQUESTED_VERSION:-}"' in script
    assert 'version="${requested#verifier-v}"' in script
    assert 'echo "version=${version}"' in script
    assert 'echo "tag=verifier-v${version}"' in script
    assert '} >> "$GITHUB_OUTPUT"' in script


def _run_request_step(tmp_path: Path, *, event_name: str, ref: str, requested_version: str) -> subprocess.CompletedProcess[str]:
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the request step")
    script_path = tmp_path / "request.sh"
    script_path.write_text(_run_script("verify-version", "Validate the event, the ref and the requested version"), encoding="utf-8", newline="\n")
    outputs = tmp_path / "github-output.txt"
    outputs.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(outputs),
        "EVENT_NAME": event_name,
        "REF": ref,
        "REQUESTED_VERSION": requested_version,
    }
    return subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_request_step_refuses_a_release_event_and_a_non_main_ref(tmp_path: Path) -> None:
    release = _run_request_step(tmp_path, event_name="release", ref="refs/tags/verifier-v1.2.0", requested_version="")
    assert release.returncode != 0
    assert "runs only on a workflow_dispatch" in release.stdout + release.stderr

    wrong_ref = _run_request_step(tmp_path, event_name="workflow_dispatch", ref="refs/heads/deliver/far-3266-container", requested_version="1.2.0")
    assert wrong_ref.returncode != 0
    assert "refs/heads/main" in wrong_ref.stdout + wrong_ref.stderr

    accepted = _run_request_step(tmp_path, event_name="workflow_dispatch", ref="refs/heads/main", requested_version="verifier-v1.2.0")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    outputs = (tmp_path / "github-output.txt").read_text(encoding="utf-8")
    assert "version=1.2.0" in outputs
    assert "tag=verifier-v1.2.0" in outputs


def test_the_embedded_semver_filter_accepts_the_verifier_version_and_rejects_malformed_values() -> None:
    script = _run_script("verify-version", "Validate the event, the ref and the requested version")
    match = re.search(r"grep -Eq '([^']+)'", script)
    assert match is not None, "the request step must validate the version with a grep -Eq pattern"
    pattern = match.group(1)

    version = _verifier_tool_version()
    assert re.fullmatch(pattern, version) is not None
    assert re.fullmatch(pattern, f"{version}-rc1") is not None
    wrong = "0.0.0" if version != "0.0.0" else "9.9.9"
    assert wrong != version
    assert re.fullmatch(pattern, wrong) is not None

    for malformed in ("not-a-version", "1.2", "verifier-v1.2.0", ""):
        assert re.fullmatch(pattern, malformed) is None, f"{malformed!r} must be refused by the version filter"


def test_tool_version_is_read_from_the_tag_blob_with_git_show_and_a_mismatch_fails() -> None:
    resolve = _run_script("verify-version", "Resolve the tag commit and read its TOOL_VERSION without running tag code")
    assert 'git ls-remote origin "refs/tags/${tag}^{}"' in resolve
    assert 'git ls-remote origin "refs/tags/${tag}"' in resolve
    assert 'git show "${sha}:scripts/verify_evidence_pack.py"' in resolve
    assert "scripts/build_verifier_binary.py --print-version-from-stdin" in resolve
    assert 'if [ "$tag_version" != "$version" ]; then' in resolve
    assert "refusing to publish a verifier container image whose tag disagrees with the verifier it ships" in resolve
    assert 'echo "sha=${sha}" >> "$GITHUB_OUTPUT"' in resolve
    assert _job("verify-version")["outputs"]["sha"] == "${{ steps.resolve.outputs.sha }}"
    assert _job("verify-version")["outputs"]["version"] == "${{ steps.request.outputs.version }}"


def test_the_tag_commit_is_never_checked_out_before_the_tool_version_check() -> None:
    verify_job = _job("verify-version")
    checkouts = [step for step in verify_job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    trusted = checkouts[0]
    assert trusted["with"]["ref"] == "refs/heads/main"
    assert trusted["with"]["persist-credentials"] is False
    assert trusted["with"]["fetch-depth"] == 0

    names = _step_names("verify-version")
    resolve_index = names.index("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    assert names.index("Check out the trusted default-branch tree") < resolve_index
    assert resolve_index < names.index("Prove the tag commit is reachable from origin/main")


def test_every_checkout_uses_the_trusted_main_tree_or_the_verified_sha() -> None:
    workflow = _load_workflow()
    refs = [str(step.get("with", {}).get("ref")) for job in workflow["jobs"].values() for step in job.get("steps", []) if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert refs == [
        "refs/heads/main",
        "refs/heads/main",
        "${{ needs.verify-version.outputs.sha }}",
    ]


def test_the_tag_commit_must_be_reachable_from_origin_main() -> None:
    script = _run_script("verify-version", "Prove the tag commit is reachable from origin/main")
    assert "git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main" in script
    assert 'git merge-base --is-ancestor "$sha" refs/remotes/origin/main' in script
    assert "not reachable from origin/main" in script


def test_publish_job_permissions_and_per_version_non_cancellable_concurrency() -> None:
    publish = _job("publish")
    assert publish["needs"] == "verify-version"
    assert publish["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    concurrency = publish["concurrency"]
    assert isinstance(concurrency, dict)
    assert concurrency["cancel-in-progress"] is False
    assert str(concurrency["group"]) == "verifier-container-${{ needs.verify-version.outputs.version }}"

    workflow = _load_workflow()
    assert "permissions" not in workflow
    assert "concurrency" not in workflow
    assert _job("verify-version")["permissions"] == {"contents": "read"}


def test_build_pushes_to_ghcr_with_both_version_tags_from_the_verified_commit() -> None:
    login = _step("publish", "Log in to GHCR")
    assert login["uses"].startswith("docker/login-action@")
    assert login["with"] == {
        "registry": "ghcr.io",
        "username": "${{ github.actor }}",
        "password": "${{ secrets.GITHUB_TOKEN }}",
    }

    source_checkout = _step("publish", SOURCE_CHECKOUT_STEP)
    assert source_checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert source_checkout["with"]["path"] == "source"
    assert source_checkout["with"]["persist-credentials"] is False
    trusted_checkout = _step("publish", "Check out the trusted default-branch tree for the build definition")
    assert trusted_checkout["with"]["ref"] == "refs/heads/main"
    assert trusted_checkout["with"]["path"] == "workflow-tree"
    assert trusted_checkout["with"]["persist-credentials"] is False

    build = _step("publish", "Build and push the verifier image")
    assert build["uses"].startswith("docker/build-push-action@")
    with_values = build["with"]
    assert with_values["context"] == "workflow-tree/packaging/farna-verifier"
    assert with_values["file"] == "workflow-tree/packaging/farna-verifier/Dockerfile"
    assert with_values["push"] is True
    tags = [line.strip() for line in str(with_values["tags"]).splitlines() if line.strip()]
    assert tags == [
        "${{ env.IMAGE }}:${{ env.TAG }}",
        "${{ env.IMAGE }}:${{ env.VERSION }}",
    ]
    build_args = [line.strip() for line in str(with_values["build-args"]).splitlines() if line.strip()]
    assert build_args == [
        "VERIFIER_VERSION=${{ env.VERSION }}",
        "REVISION=${{ env.RELEASE_SHA }}",
    ]

    publish_env = _job("publish")["env"]
    assert publish_env["IMAGE"] == IMAGE
    assert publish_env["TAG"] == "verifier-v${{ needs.verify-version.outputs.version }}"
    assert publish_env["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    assert publish_env["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"

    assert_script = _run_script("publish", ASSERT_STEP)
    assert "git -C source rev-parse HEAD" in assert_script
    assert 'if [ "$head_sha" != "${RELEASE_SHA}" ]; then' in assert_script
    # TOOL_VERSION is read from the verified release commit's OWN committed
    # blob with git show (main's workflow-tree copy may have moved on) and
    # parsed as text by the trusted workflow-tree helper.
    assert "git -C source show HEAD:scripts/verify_evidence_pack.py" in assert_script
    assert "workflow-tree/scripts/build_verifier_binary.py --print-version-from-stdin" in assert_script
    assert 'if [ "$release_version" != "${VERSION}" ]; then' in assert_script
    assert "--check-release-version" not in assert_script
    assert "from the published farna-verifier==${release_version} distribution" in assert_script


def test_digest_is_validated_and_used_by_the_attestation_and_the_smoke() -> None:
    names = _step_names("publish")
    digest_step = _step("publish", "Capture and validate the pushed image digest")
    assert digest_step["id"] == "digest"
    assert digest_step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    digest_script = digest_step["run"]
    assert "^sha256:[0-9a-f]{64}$" in digest_script
    assert 'echo "digest=${DIGEST}" >> "$GITHUB_OUTPUT"' in digest_script
    assert 'echo "image=${IMAGE}@${DIGEST}" >> "$GITHUB_OUTPUT"' in digest_script

    validate_index = names.index("Capture and validate the pushed image digest")
    attest_index = names.index("Attest the pushed image digest with build provenance")
    smoke_index = names.index("Prove the published digest with docker run --network none")
    verify_index = names.index("Verify the build-provenance attestation for the published digest")
    assert validate_index < attest_index
    assert attest_index < smoke_index
    assert smoke_index < verify_index

    attest = _step("publish", "Attest the pushed image digest with build provenance")
    assert attest["uses"].startswith("actions/attest-build-provenance@")
    assert attest["with"]["subject-name"] == IMAGE
    assert attest["with"]["subject-digest"] == "${{ steps.digest.outputs.digest }}"
    assert attest["with"]["push-to-registry"] is True

    smoke = _step("publish", "Prove the published digest with docker run --network none")
    assert smoke["env"]["IMAGE_REF"] == "${{ steps.digest.outputs.image }}"
    smoke_script = smoke["run"]
    assert 'docker pull "${IMAGE_REF}"' in smoke_script
    assert 'docker run --rm --network none "${IMAGE_REF}" --help' in smoke_script
    assert 'docker run --rm --network none "${IMAGE_REF}" --self-check' in smoke_script
    assert 'if [ "$self_check_rc" -ne 6 ]; then' in smoke_script
    assert "/packs/valid/evidence-pack.json" in smoke_script
    assert "/packs/tampered/evidence-pack.json" in smoke_script
    assert 'if [ "$valid_rc" -ne 0 ]; then' in smoke_script
    assert 'if [ "$tampered_rc" -ne 1 ]; then' in smoke_script
    # The smoke runs only against the digest-pinned reference, never a tag.
    assert f"{IMAGE}:" not in smoke_script


def test_attestation_verify_pins_the_image_repo_and_signer_workflow() -> None:
    step = _step("publish", "Verify the build-provenance attestation for the published digest")
    assert step["env"]["IMAGE_REF"] == "${{ steps.digest.outputs.image }}"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    script = step["run"]
    assert 'gh attestation verify "oci://${IMAGE_REF}"' in script
    assert "--repo farnalabs/farna-control" in script
    assert f"--signer-workflow {SIGNER_WORKFLOW}" in script
    digest_script = _run_script("publish", "Capture and validate the pushed image digest")
    assert 'echo "image=${IMAGE}@${DIGEST}" >> "$GITHUB_OUTPUT"' in digest_script
    # The anchor is build-provenance attestation only; no cosign step is wired in.
    loaded_strings = " ".join(_workflow_strings(_load_workflow())).lower()
    assert "cosign" not in loaded_strings


def test_dockerfile_builds_from_pinned_slim_python_installs_the_pinned_wheel_and_runs_non_root() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]
    assert re.fullmatch(r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}", lines[0]), lines[0]
    assert text.count("FROM ") == 1
    assert "COPY " not in text
    assert "ARG VERIFIER_VERSION" in lines
    assert "ARG REVISION" in lines
    assert "ARG VERIFIER_VERSION=" not in text
    assert 'org.opencontainers.image.source="https://github.com/farnalabs/farna-control"' in text
    assert 'org.opencontainers.image.version="${VERIFIER_VERSION}"' in text
    assert 'org.opencontainers.image.revision="${REVISION}"' in text
    assert '"farna-verifier==${VERIFIER_VERSION}"' in text
    assert "useradd" in text
    assert "--uid 10001" in text
    assert lines[-1] == 'ENTRYPOINT ["farna-verifier"]'
    install_index = lines.index('"farna-verifier==${VERIFIER_VERSION}"')
    user_index = lines.index("USER verifier")
    assert install_index < user_index


def _working_bash() -> str | None:
    candidates: list[str] = []
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    for path in (
        "C:/Program Files/Git/bin/bash.exe",
        "C:/Program Files/Git/usr/bin/bash.exe",
    ):
        if Path(path).is_file() and path not in candidates:
            candidates.append(path)
    for candidate in candidates:
        try:
            probe = subprocess.run(  # noqa: S603 - fixed interpreter under test
                [candidate, "-c", "echo bash-ok"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except OSError:
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "bash-ok":
            return candidate
    return None


def _git_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    empty_config = tmp_path / "empty.gitconfig"
    empty_config.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": str(empty_config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Verifier Container Contract Test",
        "GIT_AUTHOR_EMAIL": "verifier-container-test@example.invalid",
        "GIT_COMMITTER_NAME": "Verifier Container Contract Test",
        "GIT_COMMITTER_EMAIL": "verifier-container-test@example.invalid",
    }
    if extra is not None:
        env.update(extra)
    return env


def _git(cwd: Path, tmp_path: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None, "git must be on PATH to build the release fixture repository"
    result = subprocess.run(  # noqa: S603 - resolved git executable driving a throwaway test repository
        [git, *args],
        cwd=str(cwd),
        env=_git_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"git {' '.join(args)} in {cwd}: {result.stderr}"
    return result.stdout.strip()


def _verifier_source_text(version: str) -> str:
    return f'"""Synthetic verifier source for contract tests."""\nTOOL_VERSION = "{version}"\n'


def _make_publish_workspace(tmp_path: Path, *, workflow_tree_version: str, release_version: str) -> tuple[Path, str]:
    workspace = tmp_path / "workspace"
    workflow_tree = workspace / "workflow-tree"
    (workflow_tree / "scripts").mkdir(parents=True)
    (workflow_tree / "scripts" / "verify_evidence_pack.py").write_text(_verifier_source_text(workflow_tree_version), encoding="utf-8", newline="\n")
    shutil.copy2(BUILD_SCRIPT, workflow_tree / "scripts" / "build_verifier_binary.py")

    source = workspace / "source"
    (source / "scripts").mkdir(parents=True)
    (source / "scripts" / "verify_evidence_pack.py").write_text(_verifier_source_text(release_version), encoding="utf-8", newline="\n")
    _git(source, tmp_path, "init", "--initial-branch=main")
    _git(source, tmp_path, "add", "--", "scripts/verify_evidence_pack.py")
    _git(source, tmp_path, "commit", "-m", f"verified release {release_version}")
    return workspace, _git(source, tmp_path, "rev-parse", "HEAD")


def _python3_shim_dir(tmp_path: Path) -> Path:
    shim_dir = tmp_path / "python3-bin"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "python3"
    shim.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
    return shim_dir


def _run_assert_step(tmp_path: Path, *, workspace: Path, release_sha: str, version: str) -> subprocess.CompletedProcess[str]:
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the publish assertion step")
    script_path = tmp_path / "assert-release-checkout.sh"
    script_path.write_text(_run_script("publish", ASSERT_STEP), encoding="utf-8", newline="\n")
    shim_dir = _python3_shim_dir(tmp_path)
    path = str(shim_dir) + os.pathsep + os.environ.get("PATH", "")
    env = _git_env(tmp_path, {"PATH": path, "VERSION": version, "RELEASE_SHA": release_sha})
    return subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_the_publish_assertion_reads_tool_version_from_the_release_checkout_not_the_workflow_tree(tmp_path: Path) -> None:
    workspace, release_sha = _make_publish_workspace(tmp_path, workflow_tree_version="1.3.0", release_version="1.2.0")
    result = _run_assert_step(tmp_path, workspace=workspace, release_sha=release_sha, version="1.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "farna-verifier==1.2.0" in result.stdout
    assert release_sha in result.stdout


def test_the_publish_assertion_rejects_a_mismatch_in_the_release_checkout_even_when_the_workflow_tree_matches(tmp_path: Path) -> None:
    workspace, release_sha = _make_publish_workspace(tmp_path, workflow_tree_version="1.2.0", release_version="1.3.0")
    result = _run_assert_step(tmp_path, workspace=workspace, release_sha=release_sha, version="1.2.0")
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "ships TOOL_VERSION 1.3.0, not the requested 1.2.0" in combined


def test_the_publish_assertion_rejects_a_checkout_that_is_not_the_verified_commit(tmp_path: Path) -> None:
    workspace, _release_sha = _make_publish_workspace(tmp_path, workflow_tree_version="1.2.0", release_version="1.2.0")
    result = _run_assert_step(tmp_path, workspace=workspace, release_sha="0" * 40, version="1.2.0")
    assert result.returncode != 0
    assert "not the verified release commit" in result.stdout + result.stderr
