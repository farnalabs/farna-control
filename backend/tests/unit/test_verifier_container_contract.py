"""Contract checks for the digest-pinned verifier container image workflow (FAR-3266).

The verifier container is published by ``.github/workflows/verifier-container.yml``
from ``packaging/farna-verifier/Dockerfile``. The workflow is the security
boundary: it must resolve the ``verifier-v*`` release tag to a commit, read that
commit's ``TOOL_VERSION`` as text without executing tag code, refuse a mismatch,
prove the commit is reachable from ``origin/main``, build from the verified SHA
(never the mutable tag), pin the published artefact by its digest, attest that
digest with build provenance (``actions/attest-build-provenance`` - there is no
cosign signature) and prove both the image and the attestation before the job
ends. These tests pin each of those properties in the parsed YAML so a removal
fails here instead of reaching a release.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-container.yml"
DOCKERFILE = REPO_ROOT / "packaging" / "farna-verifier" / "Dockerfile"
VERIFIER_SOURCE = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
IMAGE = "ghcr.io/farnalabs/farna-verifier"
SIGNER_WORKFLOW = "farnalabs/farna-control/.github/workflows/verifier-container.yml"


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


def test_workflow_triggers_on_published_release_and_manual_dispatch_with_required_version() -> None:
    triggers = _triggers()
    assert set(triggers) == {"release", "workflow_dispatch"}

    release = triggers["release"]
    assert isinstance(release, dict)
    assert release["types"] == ["published"]

    dispatch = triggers["workflow_dispatch"]
    assert isinstance(dispatch, dict)
    assert set(dispatch["inputs"]) == {"version"}
    version = dispatch["inputs"]["version"]
    assert version["required"] is True
    assert version["type"] == "string"
    assert str(version["description"]).strip()


def test_release_events_for_non_verifier_tags_are_gated_out() -> None:
    condition = str(_job("verify-version").get("if", ""))
    assert "github.event_name != 'release'" in condition
    assert "startsWith(github.event.release.tag_name, 'verifier-v')" in condition


def test_the_request_step_normalises_the_tag_version_and_requires_main_for_dispatch() -> None:
    step = _step("verify-version", "Validate the event, the ref and the requested version")
    assert step["id"] == "request"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["env"]["REF"] == "${{ github.ref }}"
    assert step["env"]["RELEASE_TAG"] == "${{ github.event.release.tag_name }}"
    assert step["env"]["REQUESTED_VERSION"] == "${{ inputs.version }}"
    script = step["run"]
    assert "verifier-v*)" in script
    assert 'raw="${tag_name#verifier-v}"' in script
    assert 'if [ "${REF:?a dispatch ref is required}" != "refs/heads/main" ]; then' in script
    assert "is not a verifier-v* tag" in script
    assert 'echo "version=${version}"' in script
    assert 'echo "tag=verifier-v${version}"' in script
    assert '} >> "$GITHUB_OUTPUT"' in script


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

    source_checkout = _step("publish", "Check out the verified release commit for the build source")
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
    assert with_values["context"] == "source/packaging/farna-verifier"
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

    assert_script = _run_script("publish", "Assert the release checkout is the verified commit and matches TOOL_VERSION")
    assert "git -C source rev-parse HEAD" in assert_script
    assert "scripts/build_verifier_binary.py --check-release-version" in assert_script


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


def test_dockerfile_builds_from_slim_python_installs_the_pinned_wheel_and_runs_non_root() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]
    assert lines[0] == "FROM python:3.12-slim"
    assert text.count("FROM ") == 1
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
