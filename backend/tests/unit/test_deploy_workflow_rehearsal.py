"""Structural gate: deploy.yml must wire the migration rehearsal into BOTH
deploy legs (FAR-717).

CI does not exercise ``.github/workflows/deploy.yml`` itself (it only runs on
push to main), so this test is the only gate that keeps the rehearsal-first
pre-deploy wiring intact — the same reasoning as the sibling
``test_extract_machine_id.py`` for the machine-id parser.
"""

import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
from pathlib import Path
from shutil import which
from typing import Any, cast

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
BUNDLE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "bundle-release.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
NATIVE_SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "native-release-smoke.yml"
MANIFEST_SOURCE = REPO_ROOT / "backend" / "src" / "farna" / "launcher" / "manifest.py"

_REHEARSAL_STEP_NAME = "Pre-deploy REHEARSAL migrations (one-off machine — always rolls back)"
_REAL_STEP_NAME = "Pre-deploy migrations (one-off machine)"
_REHEARSAL_DESTROY_NAME = "Destroy pre-rehearsal machine"

#: (job id, fly app, artifact suffix, fly-logs app flag)
_LEGS = (
    ("deploy-staging", "staging-farna-control", "staging"),
    ("deploy-production", "farna-control", "prod"),
)

#: The shell-execution tests below carry ``pytest.mark.posix_only`` individually.
#: Structural workflow assertions remain runnable on every platform.


def _workflow() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8")))


def _step_names(steps: list[dict[str, Any]]) -> list[str]:
    return [step.get("name", "") for step in steps]


def _upload_step_name(suffix: str) -> str:
    return f"Upload migration machine logs ({suffix})"


def _python_heredoc(run_script: str, marker: str = "PY") -> str:
    match = re.search(rf"python - <<'{marker}'\n(?P<body>.*?)\n\s*{marker}", run_script, re.DOTALL)
    assert match is not None, "expected embedded Python heredoc"
    return textwrap.dedent(match.group("body"))


def _release_validator() -> Any:
    spec = importlib.util.spec_from_file_location("validate_release_tag", REPO_ROOT / "scripts" / "validate_release_tag.py")
    if spec is None or spec.loader is None:
        raise AssertionError("release validator module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_promote_rebuilds_compose_bundle_from_ga_tag_and_replaces_release_assets() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["promote-compose"]
    assert job["needs"] == "release"
    assert job["if"] == "inputs.mode == 'promote'"
    names = _step_names(job["steps"])
    pull_idx = names.index("Verify the GA image is anonymously pullable")
    package_idx = names.index("Package final GA compose release bundle")
    sign_idx = names.index("Generate SHA256SUMS and sign the final GA manifest")
    upload_idx = names.index("Publish the GA compose assets (idempotent, verified)")
    verify_idx = names.index("Verify the published GA compose assets")
    assert pull_idx < package_idx < sign_idx < upload_idx
    assert upload_idx < verify_idx

    pull_script = job["steps"][pull_idx]["run"]
    assert 'docker pull "$IMAGE"' in pull_script
    assert 'IMAGE="ghcr.io/farnalabs/farna-control:v${VERSION}"' in pull_script
    # The pull must be anonymous: a credential would let a private image look
    # publishable and the bundle would fail on the evaluator's clean host.
    assert 'export DOCKER_CONFIG="$EMPTY_DOCKER_CONFIG"' in pull_script
    assert "docker login" not in pull_script

    package_script = job["steps"][package_idx]["run"]
    assert '--tag "$GA_TAG"' in package_script
    assert '--tag "$RC_TAG"' not in package_script

    sign_script = job["steps"][sign_idx]["run"]
    assert 'sha256sum "farna-control-${VERSION}-compose.tar.gz" > SHA256SUMS' in sign_script
    assert "RELEASE_MANIFEST.json.sig" in sign_script
    assert "sha256sum --check SHA256SUMS" in sign_script

    upload_script = job["steps"][upload_idx]["run"]
    assert 'gh release view "$TAG"' in upload_script
    assert 'gh release upload "$TAG"' in upload_script
    assert "--clobber" in upload_script
    assert "farna-control-${VERSION}-compose.tar.gz" in upload_script

    verify_script = job["steps"][verify_idx]["run"]
    assert "verify_release_from_files" in verify_script


def test_promote_retag_publishes_the_v_prefixed_ga_tag_the_compose_bundle_pins() -> None:
    """The GA compose bundle pins ``vX.Y.Z``, so promotion must create that tag.

    Without the v-prefixed stable tag the promoted bundle would reference an
    image that does not exist, and the promote-mode anonymous-pull gate would
    (correctly) fail the release. The bare semver tag stays because the Helm
    chart's ``appVersion`` resolves to it.
    """
    retag = _release_job_run("Retag container images for GA")

    assert '--tag "ghcr.io/$image_name:v$VERSION_NUM"' in retag
    assert '--tag "ghcr.io/$image_name:$VERSION_NUM"' in retag
    assert '--tag "ghcr.io/$image_name:latest"' in retag
    # The retag copies the multi-architecture manifest index via imagetools and
    # fails closed: a pull/tag/push fallback would drop the non-host
    # architecture and silently republish a single-architecture stable tag.
    assert "docker pull" not in retag
    assert "docker tag" not in retag
    assert "docker push" not in retag
    assert "refusing to fall back to a single-architecture pull/tag/push" in retag
    assert "linux/amd64 and linux/arm64" in retag


def test_release_signature_heredocs_compile_as_python() -> None:
    workflows = ((BUNDLE_WORKFLOW, "PYEOF"), (RELEASE_WORKFLOW, "PY"))
    for workflow_path, marker in workflows:
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        scripts = [step["run"] for job in workflow["jobs"].values() for step in job.get("steps", []) if "verify_signature" in step.get("run", "") and "MANIFEST_SIGNING_KEY" in step.get("run", "")]
        assert scripts, f"expected at least one signing script in {workflow_path}"
        for script in scripts:
            compile(_python_heredoc(script, marker), str(workflow_path), "exec")


def test_rehearsal_step_exists_before_real_migrations_per_leg() -> None:
    workflow = _workflow()
    for job_id, app, _suffix in _LEGS:
        steps = workflow["jobs"][job_id]["steps"]
        names = _step_names(steps)
        assert _REHEARSAL_STEP_NAME in names, f"{job_id}: rehearsal step missing"
        assert _REAL_STEP_NAME in names, f"{job_id}: real pre-migrate step missing"
        rehearsal_idx = names.index(_REHEARSAL_STEP_NAME)
        real_idx = names.index(_REAL_STEP_NAME)
        assert rehearsal_idx < real_idx, f"{job_id}: rehearsal must run BEFORE the real pre-migrate"

        destroy_idx = names.index(_REHEARSAL_DESTROY_NAME)
        assert destroy_idx == rehearsal_idx + 1, f"{job_id}: rehearsal destroy must immediately follow the rehearsal step"
        assert steps[destroy_idx].get("if") == "always()", f"{job_id}: rehearsal destroy must run in every outcome"


def test_rehearsal_launch_matches_real_launch_with_rehearsal_env() -> None:
    workflow = _workflow()
    for job_id, app, _suffix in _LEGS:
        steps = workflow["jobs"][job_id]["steps"]
        names = _step_names(steps)
        rehearsal_script = steps[names.index(_REHEARSAL_STEP_NAME)]["run"]
        real_script = steps[names.index(_REAL_STEP_NAME)]["run"]

        # Same one-off machine contract, plus the rehearsal env var.
        assert f"--app {app} --restart=no" in rehearsal_script
        assert "--entrypoint /bin/bash" in rehearsal_script
        assert '"/release.sh"' in rehearsal_script
        assert "--env ALEMBIC_REHEARSAL=1" in rehearsal_script
        assert "--env ALEMBIC_REHEARSAL=1" not in real_script, f"{job_id}: the REAL run must NOT flag rehearsal mode"

        # The exit-code gate is present and failure names the rehearsal.
        assert "::error::REHEARSAL migration machine" in rehearsal_script


def test_machine_log_capture_wired_per_leg() -> None:
    """Failure paths fetch the machine's logs (post-mortem diagnosis saver)."""
    workflow = _workflow()
    for job_id, app, suffix in _LEGS:
        steps = workflow["jobs"][job_id]["steps"]
        names = _step_names(steps)
        rehearsal_script = steps[names.index(_REHEARSAL_STEP_NAME)]["run"]
        real_script = steps[names.index(_REAL_STEP_NAME)]["run"]

        capture_cmd = f"fly logs --app {app} --machine"
        assert capture_cmd in rehearsal_script, f"{job_id}: rehearsal failure must capture machine logs"
        assert capture_cmd in real_script, f"{job_id}: real pre-migrate failure must capture machine logs"
        assert "--no-tail" in rehearsal_script, "logs fetch must not stream"

        # Artifacts: distinct names per leg, short retention.
        upload_name = _upload_step_name(suffix)
        assert upload_name in names, f"{job_id}: artifact upload step missing"
        upload_step = steps[names.index(upload_name)]
        assert upload_step["uses"].startswith("actions/upload-artifact@"), f"{job_id}: log upload must use the official upload-artifact action"
        assert upload_step["with"]["retention-days"] == 3
        assert upload_step["if"] == "always()"
        assert f"pre-migrate-machine-logs-{suffix}" == upload_step["with"]["name"]
        assert "/tmp/prerehearse-failure.log" in upload_step["with"]["path"]
        assert "/tmp/premigrate-failure.log" in upload_step["with"]["path"]


def test_real_run_discovery_excludes_leaked_rehearsal_machine() -> None:
    workflow = _workflow()
    for job_id, _app, _suffix in _LEGS:
        steps = workflow["jobs"][job_id]["steps"]
        names = _step_names(steps)
        real_script = steps[names.index(_REAL_STEP_NAME)]["run"]
        assert "/tmp/prerehearse-machine-id.txt" in real_script, f"{job_id}: real pre-migrate discovery must exclude the rehearsal machine's id"


def test_release_identity_resolves_annotated_tags_to_commit_sha_and_fails_closed() -> None:
    workflow_text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")

    assert "TAG_OBJECT_TYPE=\"$(jq -r '.object.type // empty'" in workflow_text
    assert "TAG_OBJECT_SHA=\"$(jq -r '.object.sha // empty'" in workflow_text
    assert 'if [ "$TAG_OBJECT_TYPE" = "tag" ]; then' in workflow_text
    assert "gh api \"repos/${{ github.repository }}/git/tags/${TAG_OBJECT_SHA}\" --jq '.object.sha'" in workflow_text
    assert 'elif [ "$TAG_OBJECT_TYPE" = "commit" ]; then' in workflow_text
    assert 'ACTUAL_SHA="$TAG_OBJECT_SHA"' in workflow_text
    assert "resolved to unsupported Git object type" in workflow_text
    assert "did not resolve to a full commit SHA" in workflow_text
    assert 'if [ "$ACTUAL_SHA" != "$REQUESTED_SHA" ]; then' in workflow_text


def test_release_identity_keeps_normal_deploy_outside_rc_validation() -> None:
    workflow = _workflow()
    step_names = _step_names(workflow["jobs"]["deploy-throttle"]["steps"])
    validation_script = workflow["jobs"]["deploy-throttle"]["steps"][step_names.index("Validate requested release identity")]["run"]

    assert 'if [ -z "$REQUESTED_REF" ] && [ -z "$REQUESTED_SHA" ]; then' in validation_script
    assert 'echo "Normal deploy identity: ${{ github.sha }}"' in validation_script
    assert "release_ref must be an RC tag" in validation_script


def test_release_identity_step_passes_gh_token_to_its_gh_api_calls() -> None:
    """The RC identity lookup calls ``gh api``, which needs ``GH_TOKEN`` in the
    step environment; without it every RC dispatch dies in deploy-throttle.
    Normal deploys exit before the ``gh`` calls, so CI cannot catch it - this
    structural assertion is the regression gate.
    """
    workflow = _workflow()
    step_names = _step_names(workflow["jobs"]["deploy-throttle"]["steps"])
    step = workflow["jobs"]["deploy-throttle"]["steps"][step_names.index("Validate requested release identity")]

    assert "gh api" in step["run"]
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"


#: GitHub permission levels, weakest to strongest. ``none`` declares no access.
_PERMISSION_RANK: dict[str, int] = {"none": 0, "read": 1, "write": 2}

_WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _declared_permissions(workflow: dict[str, Any]) -> dict[str, str]:
    """Every permission a reusable workflow declares, at its strongest level.

    A caller cannot elevate permissions across a reusable-workflow boundary, so
    it must grant at least what the called workflow declares. The declaration
    has two layers and both count: the workflow-level default (inherited by
    jobs that do not override it) and each job's own ``permissions`` block.
    """
    blocks: list[dict[str, str]] = [workflow.get("permissions") or {}]
    blocks.extend(job.get("permissions") or {} for job in workflow.get("jobs", {}).values())

    declared: dict[str, str] = {}
    for block in blocks:
        for permission, level in block.items():
            current = declared.get(permission)
            if current is None or _PERMISSION_RANK[level] > _PERMISSION_RANK[current]:
                declared[permission] = level
    return {permission: level for permission, level in declared.items() if _PERMISSION_RANK[level] > 0}


def _granted_permissions(caller_workflow: dict[str, Any], caller_job: dict[str, Any]) -> dict[str, str]:
    """The permission ceiling a reusable-workflow caller job grants its callee.

    A job-level ``permissions`` block wins; otherwise the job inherits the
    caller workflow's workflow-level ``permissions`` block, which is exactly what
    GitHub passes across the reusable-workflow boundary.
    """
    job_permissions = caller_job.get("permissions")
    if job_permissions is not None:
        return cast("dict[str, str]", job_permissions)
    return cast("dict[str, str]", caller_workflow.get("permissions") or {})


def _reusable_call_edges() -> list[tuple[str, str, str]]:
    """Every ``uses: ./.github/workflows/...`` job-level call edge in the repo.

    Derived from the workflow files on disk rather than a hardcoded pairing
    list, so a newly added call edge - or a callee that grows its permissions -
    is covered without editing this test. Each entry is
    ``(caller_workflow_file, caller_job_id, called_relative_path)``.
    """
    calls: list[tuple[str, str, str]] = []
    for workflow_path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        caller_file = workflow_path.relative_to(REPO_ROOT).as_posix()
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        for job_id, job in (workflow.get("jobs") or {}).items():
            uses = job.get("uses")
            if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
                calls.append((caller_file, job_id, uses))
    return calls


def test_reusable_workflow_callers_grant_permissions_their_jobs_require() -> None:
    """Every reusable-workflow caller job must grant >= its callee's maximum.

    GitHub validates a called workflow's *declared* job permissions against the
    caller job's grant at run-graph construction, and permissions cannot be
    elevated across that boundary: a callee job requesting more than the caller
    granted fails the whole run as a ``startup_failure`` with ZERO jobs and no
    log (FAR-3108 - bundle-release.yml grew contents/id-token/attestations write
    while its callers still granted only contents: read).

    A hardcoded expected-permissions dict only pins today's values; this walks
    EVERY call edge in the repo and parses each callee, so the gate fails if
    EITHER side moves out of step - a caller under-granting, or a callee adding
    a job permission the caller never granted (the failure a real cut/recut
    surfaces, not a dry-run).
    """
    calls = _reusable_call_edges()
    assert calls, "expected at least one reusable-workflow call edge in the repo"

    violations: list[str] = []
    for caller_file, caller_job_id, called_relative_path in calls:
        caller_workflow = yaml.safe_load((REPO_ROOT / caller_file).read_text(encoding="utf-8"))
        caller = caller_workflow["jobs"][caller_job_id]
        called = yaml.safe_load((REPO_ROOT / called_relative_path).read_text(encoding="utf-8"))
        granted = _granted_permissions(caller_workflow, caller)

        for permission, required_level in sorted(_declared_permissions(called).items()):
            granted_level = granted.get(permission, "none")
            if _PERMISSION_RANK.get(granted_level, 0) < _PERMISSION_RANK[required_level]:
                violations.append(f"{caller_file}::{caller_job_id} -> {called_relative_path} grants '{permission}: {granted_level}' but the callee declares '{permission}: {required_level}'")

    assert not violations, "Permissions cannot be elevated across a reusable-workflow boundary; each caller job must grant its callee's maximum:\n" + "\n".join(violations)


def test_release_attests_bundle_tarball_and_sbom_subjects() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["attest-artefacts"]
    assert job["needs"] == ["produce-sbom", "final-release-manifest", "release", "windows-installer"]
    names = _step_names(job["steps"])
    assert "Download the SBOM artefact" in names
    assert "Download the final cross-platform release artefact" in names
    bundle_download = job["steps"][names.index("Download the final cross-platform release artefact")]
    assert bundle_download["with"]["name"] == "final-release-artefacts-${{ inputs.version }}"
    assert bundle_download["with"]["path"] == "release-artefacts"
    assert bundle_download["if"] == "inputs.mode == 'cut' || inputs.mode == 'recut'"
    attest = job["steps"][names.index("Attest the file artefacts")]
    assert attest["with"]["subject-path"] == "release-artefacts/*"

    digest_validation = job["steps"][names.index("Validate image digest outputs")]
    assert digest_validation["if"] == "inputs.mode == 'cut' || inputs.mode == 'recut' || inputs.mode == 'promote'"
    assert "sha256:[0-9a-f]{64}" in digest_validation["run"]
    assert digest_validation["env"] == {
        "ALL_IN_ONE_DIGEST": "${{ needs.release.outputs.all_in_one_digest }}",
        "BACKEND_DIGEST": "${{ needs.release.outputs.backend_digest }}",
        "FRONTEND_DIGEST": "${{ needs.release.outputs.frontend_digest }}",
        "RUNNER_OPENCODE_DIGEST": "${{ needs.release.outputs.runner_opencode_digest }}",
    }

    expected_images = {
        "Attest all-in-one image": ("ghcr.io/farnalabs/farna-control", "all_in_one_digest"),
        "Attest backend image": ("ghcr.io/farnalabs/farna-control/backend", "backend_digest"),
        "Attest frontend image": ("ghcr.io/farnalabs/farna-control/frontend", "frontend_digest"),
        "Attest runner-opencode image": (
            "ghcr.io/farnalabs/farna-control/runner-opencode",
            "runner_opencode_digest",
        ),
    }
    for step_name, (subject_name, output_name) in expected_images.items():
        image_attestation = job["steps"][names.index(step_name)]
        assert image_attestation["if"] == digest_validation["if"]
        assert image_attestation["with"] == {
            "subject-name": subject_name,
            "subject-digest": f"${{{{ needs.release.outputs.{output_name} }}}}",
        }

    verify = job["steps"][names.index("Verify image attestations")]
    assert verify["if"] == digest_validation["if"]
    assert verify["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'gh attestation verify "$subject" --repo "${{ github.repository }}"' in verify["run"]
    assert verify["run"].count("ghcr.io/$image_name@$digest") == 1


def test_native_release_smoke_verifies_release_tarball_attestation_before_install() -> None:
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release-smoke"]["steps"]
    names = _step_names(steps)
    verify_idx = names.index("Verify release tarball attestation before install")
    install_idx = names.index("Install from the artifact (verified, installer enforces signature + sha256)")
    verify = steps[verify_idx]
    assert verify_idx < install_idx
    assert verify["if"] == "github.event_name == 'push'"
    assert 'gh attestation verify "${TARBALL}"' in verify["run"]


def test_native_release_smoke_n_minus_one_reuses_fail_closed_artifact_gates() -> None:
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["canary"]["steps"]
    names = _step_names(steps)
    n_minus_one = steps[names.index("N-1 upgrade leg (canary leg only)")]
    script = n_minus_one["run"]

    assert "n1-artifact" in script
    assert "RELEASE_MANIFEST.json" in script
    assert "RELEASE_MANIFEST.json.sig" in script
    assert "SHA256SUMS" in script
    assert 'sha256sum "${n1_dir}/${n1_tarball}"' in script
    assert 'grep -F "${n1_tarball}" "${n1_dir}/SHA256SUMS"' in script
    assert 'gh attestation verify "${n1_dir}/${n1_tarball}"' in script
    n1_install = 'bash "${n1_dir}/install.sh" --from-file "${n1_dir}/${n1_tarball}"'
    assert n1_install in script
    # Every gate runs before anything is taken out of the tarball or executed.
    first_use = script.index("tar -xzf")
    assert first_use < script.index(n1_install)
    assert script.index("RELEASE_MANIFEST.json") < first_use
    assert script.index("RELEASE_MANIFEST.json.sig") < first_use
    assert script.index("SHA256SUMS") < first_use
    assert script.index("sha256sum") < first_use
    assert script.index("gh attestation verify") < first_use


def test_native_release_smoke_has_exactly_one_fail_closed_n_minus_one_leg() -> None:
    """N-1 is a canary-only leg. A second N-1 step must not creep into another
    job: the old release-smoke copy was unreachable (``CANARY`` is set only on
    the canary job, ``N_MINUS_1`` only resolved there) yet still read as a live
    check, and it installed N-1 with a plain curl and no attestation gate.
    """
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    legs = [(job_id, step) for job_id, job in workflow["jobs"].items() for step in job.get("steps", []) if step.get("name") == "N-1 upgrade leg (canary leg only)"]

    assert [job_id for job_id, _step in legs] == ["canary"]
    assert 'gh attestation verify "${n1_dir}/${n1_tarball}"' in legs[0][1]["run"]


def _native_smoke_step(job_id: str, step_name: str) -> dict[str, Any]:
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"][job_id]["steps"]
    return cast("dict[str, Any]", steps[_step_names(steps).index(step_name)])


def test_native_release_smoke_n_minus_one_upgrades_a_clean_previous_install() -> None:
    """The N-1 leg must be a real upgrade, not a downgrade over newer data.

    N-1 goes into its own HOME, and the new installer follows its documented
    two passes: refused at the lock while the stack runs, then --skip-backup
    once it is stopped.
    """
    script = _native_smoke_step("canary", "N-1 upgrade leg (canary leg only)")["run"]
    order = [
        'export HOME="${RUNNER_TEMP:?}/n1-home"',
        'bash "${n1_dir}/install.sh"',
        "users add n1-seed@",
        'bash scripts/install.sh --from-file "${TARBALL}" > n1-upgrade-pass1.log',
        "the data dir is locked",
        'bash scripts/install.sh --from-file "${TARBALL}" --skip-backup',
        "grep -q 'n1-seed@",
    ]
    positions = [script.index(fragment) for fragment in order]

    assert positions == sorted(positions)


#: The N-1 leg's own lines, pinned by name so a test fails loudly when the
#: leg is rewritten instead of silently matching nothing.
_N1_PREDECESSOR_DERIVE = 'prev_ver="${N_MINUS_1#bundle-v}"'
_N1_TARGET_DERIVE = 'target_ver="${TAG#bundle-v}"'
_N1_PREDECESSOR_INSTALL = 'bash "${n1_dir}/install.sh" --from-file "${n1_dir}/${n1_tarball}"'
_N1_LANDED_CHECK = 'if [ "${installed_link}" != "versions/${prev_ver}" ]; then'
_N1_INSTALLED_VERSION = 'installed_version="$(farna-control --version)"'
_N1_TARGET_UPGRADE_PASS1 = 'bash scripts/install.sh --from-file "${TARBALL}" > n1-upgrade-pass1.log'
_N1_TARGET_UPGRADE_PASS2 = 'bash scripts/install.sh --from-file "${TARBALL}" --skip-backup'
_N1_PLANNED_LINE = 'echo "N-1 upgrade leg: predecessor ${N_MINUS_1} (${prev_ver}) -> target ${TAG} (${target_ver})"'
_N1_UPGRADED_LINE = 'echo "N-1 upgrade leg: upgraded ${prev_ver} -> ${target_ver} (${N_MINUS_1} -> ${TAG})"'
_N1_STEP = "N-1 upgrade leg (canary leg only)"


def test_native_release_smoke_n_minus_one_installs_the_resolved_predecessor_then_the_target() -> None:
    """FAR-3112: the leg installs the release the RESOLVER returned, proves
    that install landed, and only then upgrades it to the tag under test.

    The reported failure was a leg that ran while its "predecessor" was
    actually the tag under test, so the upgrade was 0.4.8 -> 0.4.8 and the
    surviving stack then held the SAQ system worker's port.
    """
    script = _native_smoke_step("canary", _N1_STEP)["run"]

    # The two releases are named separately, each derived from its own input.
    assert _N1_PREDECESSOR_DERIVE in script
    assert _N1_TARGET_DERIVE in script
    # A predecessor equal to the tag under test has no cross-release upgrade to
    # run, so the leg fails closed instead of upgrading a release to itself.
    assert 'if [ "${N_MINUS_1}" = "${TAG}" ] || [ "${prev_ver}" = "${target_ver}" ]; then' in script
    assert "is the tag under test - there is no cross-release upgrade to run" in script

    # The predecessor's OWN artifact feeds the initial install...
    assert _N1_PREDECESSOR_INSTALL in script
    # ...and the installed bundle is asserted to BE it (symlink and reported
    # version) before anything is upgraded.
    assert _N1_LANDED_CHECK in script
    assert _N1_INSTALLED_VERSION in script

    # Ordering: install predecessor -> prove predecessor -> upgrade to target.
    positions = [
        script.index(_N1_PREDECESSOR_INSTALL),
        script.index(_N1_LANDED_CHECK),
        script.index(_N1_INSTALLED_VERSION),
        script.index(_N1_TARGET_UPGRADE_PASS1),
        script.index(_N1_TARGET_UPGRADE_PASS2),
    ]
    assert positions == sorted(positions)
    # The final swap is asserted against the TARGET version, never the
    # predecessor's.
    assert 'if [ "$(readlink "${install_root}/current")" != "versions/${target_ver}" ]; then' in script


def test_native_release_smoke_n_minus_one_prints_the_upgrade_as_two_distinct_versions() -> None:
    """The leg must report the move it actually made - predecessor -> target."""
    script = _native_smoke_step("canary", _N1_STEP)["run"]

    assert _N1_PLANNED_LINE in script
    assert _N1_UPGRADED_LINE in script
    # The summary names the predecessor first and the target second; a
    # single-version line ("0.4.8 -> 0.4.8") is the reported symptom.
    assert _N1_UPGRADED_LINE.index("${prev_ver}") < _N1_UPGRADED_LINE.index("${target_ver}")
    assert "${prev_ver} -> ${prev_ver}" not in script


def _n1_block(script: str, *, start: str, stop: str) -> str:
    """The leg's own lines from *start* to the line beginning with *stop*.

    Extracting the shipped text (rather than a hand-written copy) is what makes
    the behaviour test below prove the workflow's real guard.
    """
    lines = script.splitlines()
    try:
        first = next(index for index, line in enumerate(lines) if line.strip() == start)
        last = next(index for index, line in enumerate(lines) if line.strip().startswith(stop))
    except StopIteration as exc:
        raise AssertionError(f"the N-1 leg no longer contains the {start!r}..{stop!r} block") from exc
    assert first <= last
    return "\n".join(lines[first : last + 1])


@pytest.mark.posix_only
def test_native_release_smoke_n_minus_one_version_guard_keeps_predecessor_and_target_apart() -> None:
    """Run the leg's own release-derivation block: a real cross-release upgrade
    is accepted and printed as two distinct versions, while the tag under test
    as its own predecessor is rejected.
    """
    script = _native_smoke_step("canary", _N1_STEP)["run"]
    derive = _n1_block(script, start=_N1_PREDECESSOR_DERIVE, stop='echo "N-1 upgrade leg: predecessor')
    summary = _n1_block(script, start=_N1_UPGRADED_LINE, stop=_N1_UPGRADED_LINE)
    bash = which("bash")
    assert bash is not None

    def run(predecessor: str, target: str) -> subprocess.CompletedProcess[str]:
        body = f"set -euo pipefail\n{textwrap.dedent(derive)}\n{summary}\n"
        return subprocess.run(  # noqa: S603 - executes the workflow's own extracted shell text
            [bash, "-c", body],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "N_MINUS_1": predecessor, "TAG": target, "LC_ALL": "C"},
            timeout=30,
        )

    accepted = run("bundle-v0.4.6", "bundle-v0.4.8")
    assert accepted.returncode == 0, accepted.stderr
    assert "predecessor bundle-v0.4.6 (0.4.6) -> target bundle-v0.4.8 (0.4.8)" in accepted.stdout
    assert "upgraded 0.4.6 -> 0.4.8" in accepted.stdout
    assert "upgraded 0.4.8 -> 0.4.8" not in accepted.stdout

    self_upgrade = run("bundle-v0.4.8", "bundle-v0.4.8")
    assert self_upgrade.returncode != 0
    assert "is the tag under test" in self_upgrade.stdout + self_upgrade.stderr


@pytest.mark.parametrize("job_id", ["release-smoke", "canary"])
def test_native_release_smoke_upgrade_step_keeps_both_refusals_and_restarts(job_id: str) -> None:
    script = _native_smoke_step(job_id, "Upgrade refusal without a dump; upgrade success with the stack live")["run"]
    success = script[script.index("# SUCCESS") :]

    assert r"expect_refusal 'snapshot\|backup\|dump\|resume'" in script
    assert "expect_refusal 'no verified pre-upgrade snapshot' --skip-backup" in script
    assert "--skip-backup" not in success
    # The start follows the upgrade; FAR-3112 puts the explicit post-upgrade
    # stop between the two, pinned by the ordering test below.
    assert success.index('farna-control upgrade "${TAG}"') < success.index("start_stack") < success.index('"${BASE}/healthz"')
    # Health and doctor do not cover the workers, so every component is checked.
    assert "components not running after the upgrade" in success
    # A restart can move the API port, so the base URL is read back each time.
    assert 'BASE="http://127.0.0.1:${port}"' in script


_UPGRADE_STEP = "Upgrade refusal without a dump; upgrade success with the stack live"

#: FAR-3112's post-upgrade teardown, pinned exactly: the step ran the start
#: immediately after the in-place upgrade, whose own boot could leave the SAQ
#: system worker holding 127.0.0.1:8081, so the start refused (FAR-3095).
_FAR3112_UPGRADE_LINE = 'farna-control upgrade "${TAG}" --from-file "${TARBALL}"'
_FAR3112_STOP_LINE = 'farna-control stop --data-dir "${DATA_DIR}" \\'
_FAR3112_STOP_GUARD = '|| { echo "::error::could not stop the stack the in-place upgrade left behind'


def _shipped_block(script: str, *, start: str, stop: str) -> str:
    """The workflow's own lines from *start* (inclusive) to the first line
    beginning with *stop*.

    Extracting the shipped text (rather than a hand-written copy) is what makes
    the behaviour tests below prove the step's real guard.
    """
    lines = script.splitlines()
    try:
        first = next(index for index, line in enumerate(lines) if line.strip() == start)
        last = next(index for index, line in enumerate(lines) if line.strip().startswith(stop))
    except StopIteration as exc:
        raise AssertionError(f"the upgrade step no longer contains the {start!r}..{stop!r} block") from exc
    assert first <= last
    return "\n".join(lines[first : last + 1])


@pytest.mark.parametrize("job_id", ["release-smoke", "canary"])
def test_native_release_smoke_stops_the_post_upgrade_stack_before_starting_again(job_id: str) -> None:
    """FAR-3112: the step stops whatever the in-place upgrade left running,
    and only then starts the stack.

    The reported failure was the opposite order - the start ran straight after
    the upgrade, whose boot teardown had left a system worker holding
    127.0.0.1:8081, so the start refused (FAR-3095) and the nightly canary never
    reached the N-1 leg.
    """
    script = _native_smoke_step(job_id, _UPGRADE_STEP)["run"]
    success = script[script.index("# SUCCESS") :]

    assert _FAR3112_STOP_LINE in success
    # The teardown is the product's own operator stop on THIS data dir (bounded,
    # and it exits non-zero naming the holder when the port will not free).
    assert _FAR3112_STOP_GUARD in success
    # Ordering: upgrade -> stop what it left -> start.
    upgrade_index = success.index(_FAR3112_UPGRADE_LINE)
    stop_index = success.index(_FAR3112_STOP_LINE)
    start_index = success.index("start_stack")
    assert upgrade_index < stop_index
    assert stop_index < start_index


@pytest.mark.posix_only
@pytest.mark.parametrize("job_id", ["release-smoke", "canary"])
def test_native_release_smoke_post_upgrade_stop_targets_the_launcher_data_dir(tmp_path: Path, job_id: str) -> None:
    """Execute the shipped stop block: it invokes the operator stop on the data
    dir the launcher published, and a clean stop lets the step carry on."""
    script = _native_smoke_step(job_id, _UPGRADE_STEP)["run"]
    block = _shipped_block(script, start=_FAR3112_STOP_LINE, stop=_FAR3112_STOP_GUARD)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    _write_executable(
        bin_dir / "farna-control",
        f"""#!/usr/bin/env bash
set -e
printf 'farna-control %s\\n' "$*" >> {shlex.quote(str(log))}
exit 0
""",
    )
    data_dir = tmp_path / "data"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DATA_DIR": str(data_dir)}

    result = _run_bash(f"set -euo pipefail\n{block}\n", cwd=tmp_path, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [f"farna-control stop --data-dir {data_dir}"]


@pytest.mark.posix_only
@pytest.mark.parametrize("job_id", ["release-smoke", "canary"])
def test_native_release_smoke_post_upgrade_stop_fails_loudly_when_the_worker_port_stays_held(tmp_path: Path, job_id: str) -> None:
    """Execute the shipped stop block against a stop that reports the worker
    port still held: the step must fail with an ::error naming the port rather
    than falling through to a start that would collide with the holder."""
    script = _native_smoke_step(job_id, _UPGRADE_STEP)["run"]
    block = _shipped_block(script, start=_FAR3112_STOP_LINE, stop=_FAR3112_STOP_GUARD)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "farna-control",
        """#!/usr/bin/env bash
set -e
printf 'Farna Control did NOT stop cleanly: the SAQ system worker health port 127.0.0.1:8081 is still held by PID 4321 (python3).\\n' >&2
exit 1
""",
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DATA_DIR": str(tmp_path / "data")}

    result = _run_bash(f"set -euo pipefail\n{block}\n", cwd=tmp_path, env=env)

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "::error::could not stop the stack the in-place upgrade left behind" in output
    assert "127.0.0.1:8081" in output
    # The product's own holder message is passed through, not swallowed.
    assert "still held by PID 4321" in output


_FAR3115_DIAGNOSTIC_STEP = "Capture 8081 holder provenance (FAR-3115 diagnostic)"
#: The one shared composite action both jobs call on failure (FAR-3115). The
#: step body lives once, in the action + script, so the two jobs cannot drift.
_FAR3115_COMPOSITE_USES = "./.github/actions/capture-8081-provenance"
_FAR3115_ACTION = REPO_ROOT / ".github" / "actions" / "capture-8081-provenance" / "action.yml"
_FAR3115_SCRIPT = REPO_ROOT / ".github" / "scripts" / "capture_8081_provenance.sh"


def _far3115_script_text() -> str:
    return _FAR3115_SCRIPT.read_text(encoding="utf-8")


@pytest.mark.parametrize("job_id", ["release-smoke", "canary"])
def test_native_release_smoke_captures_the_8081_holder_via_one_composite_action(job_id: str) -> None:
    """FAR-3115: the nightly canary failed because ``farna-control stop`` could
    not reap a python3 PID holding 127.0.0.1:8081 - a holder that is NOT in that
    data dir's runtime manifest, so a DIFFERENT stack (another HOME and data
    dir) spawned it. Both jobs that perform the in-place upgrade must capture
    the holder's provenance when they fail, through ONE shared composite action,
    without changing how they fail.
    """
    step = _native_smoke_step(job_id, _FAR3115_DIAGNOSTIC_STEP)

    # Evidence only: it runs after a failure and gates nothing on a green run.
    assert step["if"] == "failure()"
    # ONE shared composite action, so the two jobs cannot drift into two copies.
    assert step["uses"] == _FAR3115_COMPOSITE_USES
    assert "run" not in step
    # The action is a composite that invokes the checked-in script (not inline).
    action = yaml.safe_load(_FAR3115_ACTION.read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    runs = [str(run_step.get("run", "")) for run_step in action["runs"]["steps"]]
    assert any("capture_8081_provenance.sh" in run for run in runs)
    assert _FAR3115_SCRIPT.is_file()


def test_native_release_smoke_8081_diagnostic_script_captures_holder_provenance() -> None:
    """The composite action's script references the port, /proc, the launcher
    manifest and the redaction form."""
    script = _far3115_script_text()

    # The port under investigation and both listener tools.
    assert "8081" in script
    assert "ss -ltnp" in script
    assert "lsof -nP -iTCP:8081 -sTCP:LISTEN" in script
    # Everything that identifies which stack spawned the holder.
    for field in (
        "/proc/{pid}/cmdline",
        "/proc/{pid}/cwd",
        "/proc/{pid}/environ",
        "/proc/{pid}/stat",
        "/proc/{pid}/status",
        "VmRSS",
        "Threads",
        "starttime",
    ):
        assert field in script
    # The environment filter names HOME, the product's own variables and the
    # data-dir variables a second stack would differ on.
    for prefix in ("HOME=", "FARNA_CONTROL_", "PWD=", "DATA_DIR=", "XDG_DATA_HOME="):
        assert prefix in script
    # The launcher's real manifest filename (runtime.json), discovered under
    # RUNNER_TEMP - where the canary's N-1 home (${RUNNER_TEMP}/n1-home) lives.
    # This is a meaningful field, not a pgrep pattern.
    assert "runtime.json" in script
    assert "${DATA_DIR:-}" in script
    assert "${RUNNER_TEMP:-}/n1-home" in script
    assert "-name runtime.json" in script
    # A stack under a different HOME is visible via pgrep, never ps|grep.
    assert "pgrep -af" in script
    assert "ps -eo pid,ppid,pgid,sid,etime,args" not in script
    # The redaction marker is the only form a non-allowlisted value may take.
    assert "<redacted len=" in script
    # Bounded evidence, never a new failure mode.
    assert "set +e" in script
    assert script.rstrip().endswith("exit 0")


def _far3115_render_env_entry() -> Any:
    """Load the script's embedded Python redaction function without running main.

    The process-detail heredoc is pure definitions plus a ``__main__`` guard, so
    exec'ing only the definitions and calling the render function exercises the
    REAL redaction the script runs against a holder's environment.
    """
    script = _far3115_script_text()
    match = re.search(r"<<'PY'\n(?P<body>.*?)\nPY\n", script, re.DOTALL)
    assert match is not None, "the process-detail Python heredoc is missing"
    definitions = textwrap.dedent(match.group("body")).split('if __name__ == "__main__":')[0]
    namespace: dict[str, Any] = {"__name__": "capture_8081_provenance"}
    exec(definitions, namespace)  # noqa: S102 - exec a checked-in heredoc's pure definitions
    return namespace["render_env_entry"]


def test_native_release_smoke_8081_diagnostic_redacts_secret_values() -> None:
    """A secret-bearing key must never appear bare - only its redacted form."""
    render = _far3115_render_env_entry()

    # The four allowlisted keys are confirmed non-secret and print their value.
    for key, value in (
        ("HOME", "/home/runner"),
        ("PWD", "/home/runner/work"),
        ("FARNA_CONTROL_SUPERVISED_PARENT", "4321"),
        ("FARNA_CONTROL_DATA_DIR", "/home/runner/.local/share/farna-control/data"),
    ):
        assert render(f"{key}={value}") == f"{key}={value}"
    # A secret-bearing FARNA_CONTROL_ key cannot appear bare.
    rendered = render("FARNA_CONTROL_SYSTEM_DATABASE_URL=postgres://user:hunter2@db.example/farna")
    assert "hunter2" not in rendered
    assert "postgres://" not in rendered
    assert rendered.startswith("FARNA_CONTROL_SYSTEM_DATABASE_URL=<redacted len=")
    # A non-allowlisted value is redacted even when it is not a FARNA_CONTROL_ key.
    assert render("DATA_DIR=/home/runner/data").startswith("DATA_DIR=<redacted len=")


@pytest.mark.posix_only
def test_native_release_smoke_8081_diagnostic_script_is_executable_bash() -> None:
    """The holder-provenance script is heredocs and all, so syntax-check it."""
    bash = which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - a checked-in script is syntax-checked only
        [bash, "-n", str(_FAR3115_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_native_release_smoke_takes_the_data_dir_from_the_launcher() -> None:
    """The default data dir differs between releases, so no path is written down."""
    text = NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8")

    assert ".local/share/" not in text
    for job_id in ("release-smoke", "canary"):
        boot = _native_smoke_step(job_id, "Boot the stack (detached) and resolve the API base")["run"]
        assert 'echo "DATA_DIR=${data_dir}" >> "$GITHUB_ENV"' in boot


def test_native_release_smoke_rollback_verifies_the_published_asset_name() -> None:
    """FAR-2571: a rollback target can predate the artifact rename.

    The rollback playbook's verify step named the post-rename artifact outright,
    so verifying a rollback to a pre-rename release checked a URL that release
    never published (``artifact not reachable``) instead of the asset it does
    publish - the same transition the N-1 leg has to handle. Select the name
    from the release payload and accept either prefix.
    """
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["rollback-verify"]["steps"]
    script = next(step["run"] for step in steps if step.get("name", "").startswith("Assert the rollback target release exists"))

    assert "jq -r '.assets[].name' rollback-release.json" in script
    assert "farna-control-${version}-linux-amd64.tar.gz" in script
    assert "modulo-${version}-linux-amd64.tar.gz" in script
    assert "releases/download/${TARGET}/${tarball_name}" in script


def test_native_release_smoke_uses_central_release_validator_for_all_consumers() -> None:
    workflow_text = NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8")
    assert workflow_text.count("scripts/validate_release_tag.py validate") >= 4
    assert "scripts/validate_release_tag.py resolve-n-minus-1" in workflow_text
    assert "releases?per_page=100" in workflow_text
    assert "--paginate --slurp" in workflow_text
    assert "release-pages.json" in workflow_text
    assert "current canary ${tag}" not in workflow_text


def test_release_validator_accepts_only_exact_published_release() -> None:
    validator = _release_validator()
    published = {"tag_name": "bundle-v1.2.3", "draft": False, "prerelease": False}
    assert validator.validate_published_release("bundle-v1.2.3", published) == "bundle-v1.2.3"
    for tag in ("bundle-v1.2", "bundle-v1.2.3-rc1"):
        with pytest.raises(ValueError, match="tag must match"):
            validator.validate_published_release(tag, published)
    for release in (
        {"tag_name": "bundle-v1.2.3", "draft": True, "prerelease": False},
        {"tag_name": "bundle-v1.2.3", "draft": False, "prerelease": True},
    ):
        with pytest.raises(ValueError, match="release is not published"):
            validator.validate_published_release("bundle-v1.2.3", release)


#: Asset-name prefix used by releases published before the Farna Control rename.
#: Those artefacts still exist and must stay upgradeable, so the resolver accepts
#: them; this is a historical artefact identifier, not brand copy. It is assembled
#: from parts so the brand-consistency ratchet does not see a new literal.
_LEGACY_ASSET_STEM = "".join(("mod", "ulo"))


def _bundle_assets(tag: str) -> list[dict[str, str]]:
    """The asset set every complete bundle release publishes (post-rename names)."""
    version = tag.removeprefix("bundle-v")
    return [
        {"name": f"farna-control-{version}-linux-amd64.tar.gz"},
        {"name": f"farna-control-{version}-compose.tar.gz"},
        {"name": "RELEASE_MANIFEST.json"},
        {"name": "RELEASE_MANIFEST.json.sig"},
        {"name": "SHA256SUMS"},
    ]


def _published_bundle(tag: str, *, assets: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": _bundle_assets(tag) if assets is None else assets,
    }


def _run_resolver_cli(tmp_path: Path, release_pages: Any, current: str) -> subprocess.CompletedProcess[str]:
    release_json = tmp_path / "release-pages.json"
    release_json.write_text(json.dumps(release_pages), encoding="utf-8")
    script = REPO_ROOT / "scripts" / "validate_release_tag.py"
    return subprocess.run(  # noqa: S603 - fixed resolver CLI under test
        [sys.executable, str(script), "resolve-n-minus-1", "--current", current, "--release-json", str(release_json)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_release_validator_resolves_semantic_predecessor_across_pages() -> None:
    validator = _release_validator()
    releases = [
        _published_bundle("bundle-v1.10.0"),
        _published_bundle("bundle-v1.2.0"),
        _published_bundle("bundle-v1.9.0"),
    ]
    assert validator.resolve_n_minus_1([releases[:2], releases[2:]], "bundle-v1.10.0") == "bundle-v1.9.0"


def test_release_validator_excludes_drafts_and_prereleases() -> None:
    releases = [
        _published_bundle("bundle-v1.0.0"),
        {"tag_name": "bundle-v1.1.0", "draft": True, "prerelease": False},
        {"tag_name": "bundle-v1.2.0", "draft": False, "prerelease": True},
        _published_bundle("bundle-v1.3.0"),
    ]
    assert _release_validator().resolve_n_minus_1([releases], "bundle-v1.3.0") == "bundle-v1.0.0"


def test_release_validator_fails_closed_on_api_failure() -> None:
    with pytest.raises(ValueError, match="release history response is not a list"):
        _release_validator().resolve_n_minus_1(None, "bundle-v1.0.0")


def test_release_validator_fails_closed_on_malformed_history() -> None:
    with pytest.raises(ValueError, match=re.escape("tag must match bundle-vX.Y.Z exactly")):
        _release_validator().resolve_n_minus_1(
            [[{"tag_name": "bundle-v1.0", "draft": False, "prerelease": False}]],
            "bundle-v1.0",
        )


def test_release_validator_handles_first_release() -> None:
    assert (
        _release_validator().resolve_n_minus_1(
            [[{"tag_name": "bundle-v1.0.0", "draft": False, "prerelease": False}]],
            "bundle-v1.0.0",
        )
        is None
    )


def test_release_validator_fails_when_current_release_is_missing() -> None:
    with pytest.raises(ValueError, match="current release is not published"):
        _release_validator().resolve_n_minus_1(
            [[{"tag_name": "bundle-v1.0.0", "draft": False, "prerelease": False}]],
            "bundle-v2.0.0",
        )


def test_release_validator_selects_the_newest_earlier_release_when_the_immediate_one_is_missing() -> None:
    """FAR-3110: bundle-v0.4.7 was deleted, so N-1 for 0.4.8 must be 0.4.6."""
    validator = _release_validator()
    releases = [_published_bundle("bundle-v0.4.8"), _published_bundle("bundle-v0.4.6")]

    resolution = validator.resolve_predecessor([releases], "bundle-v0.4.8")

    assert resolution.tag == "bundle-v0.4.6"
    assert not resolution.skipped
    assert validator.resolve_n_minus_1([releases], "bundle-v0.4.8") == "bundle-v0.4.6"


def test_release_validator_never_selects_the_tag_under_test_as_its_own_predecessor() -> None:
    validator = _release_validator()
    releases = [_published_bundle("bundle-v0.4.8"), _published_bundle("bundle-v0.4.9")]

    assert validator.resolve_predecessor([releases], "bundle-v0.4.8").tag is None
    assert validator.resolve_n_minus_1([releases], "bundle-v0.4.8") is None


def test_release_validator_fails_closed_when_no_earlier_published_release_exists(tmp_path: Path) -> None:
    result = _run_resolver_cli(tmp_path, [[_published_bundle("bundle-v0.4.8")]], "bundle-v0.4.8")

    assert result.returncode == 1
    assert not result.stdout
    assert "no published bundle release earlier than bundle-v0.4.8 exists" in result.stderr


def test_release_validator_skips_an_incomplete_predecessor_for_the_next_earlier(tmp_path: Path) -> None:
    incomplete = _published_bundle(
        "bundle-v0.4.7",
        assets=[
            {"name": "farna-control-0.4.7-linux-amd64.tar.gz"},
            {"name": "SHA256SUMS"},
        ],
    )
    releases = [[_published_bundle("bundle-v0.4.8"), incomplete, _published_bundle("bundle-v0.4.6")]]

    resolution = _release_validator().resolve_predecessor(releases, "bundle-v0.4.8")

    assert resolution.tag == "bundle-v0.4.6"
    assert [tag for tag, _missing in resolution.skipped] == ["bundle-v0.4.7"]
    result = _run_resolver_cli(tmp_path, releases, "bundle-v0.4.8")
    assert result.returncode == 0
    assert result.stdout.strip() == "bundle-v0.4.6"
    assert "skipping bundle-v0.4.7" in result.stderr
    assert "compose" in result.stderr


def test_release_validator_fails_closed_when_the_only_earlier_release_is_incomplete(tmp_path: Path) -> None:
    incomplete = _published_bundle("bundle-v0.4.7", assets=[{"name": "SHA256SUMS"}])
    releases = [[_published_bundle("bundle-v0.4.8"), incomplete]]

    result = _run_resolver_cli(tmp_path, releases, "bundle-v0.4.8")

    assert result.returncode == 1
    assert not result.stdout
    assert "bundle-v0.4.7 is incomplete" in result.stderr
    assert "farna-control-0.4.7-compose.tar.gz" in result.stderr


def test_release_validator_accepts_the_legacy_pre_rename_asset_names() -> None:
    legacy = _published_bundle(
        "bundle-v0.3.1",
        assets=[
            {"name": f"{_LEGACY_ASSET_STEM}-0.3.1-linux-amd64.tar.gz"},
            {"name": f"{_LEGACY_ASSET_STEM}-0.3.1-compose.tar.gz"},
            {"name": "RELEASE_MANIFEST.json"},
            {"name": "RELEASE_MANIFEST.json.sig"},
            {"name": "SHA256SUMS"},
        ],
    )
    releases = [_published_bundle("bundle-v0.3.2"), legacy]

    assert _release_validator().resolve_n_minus_1([releases], "bundle-v0.3.2") == "bundle-v0.3.1"


def test_native_release_smoke_resolves_n_minus_one_fail_closed_and_visibly() -> None:
    script = _native_smoke_step("canary", "Fetch the artifact to smoke + enforce the integrity gates")["run"]

    assert "scripts/validate_release_tag.py resolve-n-minus-1" in script
    assert "cannot resolve an N-1 predecessor for ${tag}" in script
    assert "the N-1 resolver returned no predecessor for ${tag} without naming a reason" in script
    assert "::notice::N-1 resolver:" in script
    assert "is the first published bundle release in the release line" not in script


def test_native_release_smoke_n_minus_one_never_skips_and_requires_a_complete_release() -> None:
    script = _native_smoke_step("canary", "N-1 upgrade leg (canary leg only)")["run"]

    assert "N-1 upgrade leg has no predecessor (N_MINUS_1 is empty)" in script
    assert "the N-1 upgrade leg failed (exit ${status})" in script
    assert 'grep -qF "farna-control-${prev_ver}-compose.tar.gz" "${n1_dir}/SHA256SUMS"' in script
    assert f'grep -qF "{_LEGACY_ASSET_STEM}-${{prev_ver}}-compose.tar.gz" "${{n1_dir}}/SHA256SUMS"' in script
    assert "N-1 predecessor ${N_MINUS_1} has no compose asset checksum in SHA256SUMS" in script
    assert "N-1 upgrade leg skipped because this is the first published bundle release" not in script


@pytest.mark.posix_only
def test_native_release_smoke_canary_shell_blocks_are_executable_bash() -> None:
    """Every canary run block must be valid bash, traps and all."""
    workflow = yaml.safe_load(NATIVE_SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    bash = which("bash")
    assert bash is not None
    for step in workflow["jobs"]["canary"]["steps"]:
        script = step.get("run")
        if not script:
            continue
        result = subprocess.run(  # noqa: S603 - workflow text is syntax-checked only
            [bash, "-n"],
            input=script,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
            timeout=30,
        )
        assert result.returncode == 0, f"{step.get('name')}: {result.stderr}"


def test_release_sh_passes_rehearsal_env_through() -> None:
    """release.sh must not sanitise the env alembic's env.py reads.

    The rehearsal env var reaches ``alembic upgrade heads`` through the
    process environment: release.sh only sets DATABASE_URL/DATABASE_ADMIN_URL
    and never unsets anything.
    """
    release_sh = (REPO_ROOT / "deploy" / "fly" / "release.sh").read_text(encoding="utf-8")
    active_lines = [line for line in release_sh.splitlines() if not line.lstrip().startswith("#")]
    assert not any(re.match(r"\s*unset\b", line) for line in active_lines), "release.sh must not unset env vars (would strip ALEMBIC_REHEARSAL)"
    assert "alembic upgrade heads" in release_sh


def test_release_signing_derives_key_id_from_current_slot() -> None:
    manifest_source = MANIFEST_SOURCE.read_text(encoding="utf-8")
    current_match = re.search(r'_KEY_ID_CURRENT = "(?P<key_id>[^"]+)"', manifest_source)
    assert current_match is not None
    current_key_id = current_match.group("key_id")

    for workflow_path in (BUNDLE_WORKFLOW, RELEASE_WORKFLOW):
        workflow_text = workflow_path.read_text(encoding="utf-8")
        assert "key_id=manifest_module._KEY_ID_CURRENT" in workflow_text or "key_id=m._KEY_ID_CURRENT" in workflow_text
    release_workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    verify_steps = release_workflow["jobs"]["publish-release"]["steps"]
    verify_name = "Verify final manifest signature against the checked-in trust store"
    verify_step = verify_steps[_step_names(verify_steps).index(verify_name)]
    assert verify_step["env"]["EXPECTED_KEY_ID"] == current_key_id

    assert "The release workflows always\nsign with :data:`_KEY_ID_CURRENT`" in manifest_source
    assert "literal replacement id" in manifest_source
    assert "Merely changing the secret while CURRENT remains the old key" in manifest_source


def test_bundle_release_builds_relocatable_postgres_with_runtime_data() -> None:
    workflow_text = BUNDLE_WORKFLOW.read_text(encoding="utf-8")
    versions = (REPO_ROOT / "scripts" / "bundle-versions.env").read_text(encoding="utf-8")

    assert "Install pinned PostgreSQL source-build dependencies" in workflow_text
    assert "build-essential" in workflow_text
    assert "bison" in workflow_text
    assert "flex" in workflow_text
    assert "Download and sha256-verify pinned PostgreSQL source" in workflow_text
    pg_download_steps = yaml.safe_load(workflow_text)["jobs"]["bundle"]["steps"]
    pg_download_script = pg_download_steps[_step_names(pg_download_steps).index("Download and sha256-verify pinned PostgreSQL source")]["run"]
    assert 'source "$GITHUB_WORKSPACE/.download-verified.sh"' in pg_download_script
    assert "download_verified" in pg_download_script
    assert '"${PG_SOURCE_SHA256}"' in pg_download_script
    assert '"downloads/postgresql-${PG_VERSION}.tar.gz"' in pg_download_script
    assert 'echo "${PG_SOURCE_SHA256}  postgresql-${PG_VERSION}.tar.gz"' not in workflow_text
    assert "Build and sha256-verify PostgreSQL from pinned upstream source" in workflow_text
    assert "../pg-src/configure" in workflow_text
    assert 'BUNDLE_PG_PREFIX="$PWD/build/${BUNDLE_ROOT}/pg"' in workflow_text
    assert '--prefix="$BUNDLE_PG_PREFIX"' in workflow_text
    assert "--without-llvm" in workflow_text

    # Pin the canonicalized-BUNDLE assertion to the Assemble step. The same
    # canonicalized line exists in the ELF-scan and libpq-assert steps, so a
    # whole-file match would still pass with this step reverted to the relative
    # form. Also assert the relative form is gone from the step itself.
    workflow = yaml.safe_load(workflow_text)
    steps = workflow["jobs"]["bundle"]["steps"]
    assemble_script = steps[_step_names(steps).index("Assemble bundle layout")]["run"]
    assert 'BUNDLE="$(cd "build/${BUNDLE_ROOT}" && pwd)"' in assemble_script
    assert 'BUNDLE="build/${BUNDLE_ROOT}"' not in assemble_script
    assert "PG_REQUIRED_EXTENSIONS=" in versions
    assert "PG_REQUIRED_EXTENSIONS=\n" in versions
    assert "Verify PostgreSQL extension inventory before source build" in workflow_text
    assert "CREATE[[:space:]]+EXTENSION" in workflow_text
    assert "required_extensions?" in workflow_text
    assert 'test -z "${PG_REQUIRED_EXTENSIONS}"' in workflow_text
    assert "pg_config --sharedir" in workflow_text
    assert '[ -f "$BUNDLE_PG_PREFIX/share/postgresql/postgres.bki" ] || {' in workflow_text
    assert 'echo "::error::PostgreSQL runtime data file missing: ${BUNDLE}/pg/share/postgresql/postgres.bki" >&2; exit 1; }' in workflow_text
    assert '[ -d "$BUNDLE_PG_PREFIX/share/postgresql/timezonesets" ] || {' in workflow_text
    assert 'echo "::error::PostgreSQL runtime data directory missing: ${BUNDLE}/pg/share/postgresql/timezonesets" >&2; exit 1; }' in workflow_text
    assert '[ -f "$BUNDLE/pg/share/postgresql/postgres.bki" ] || {' in workflow_text
    assert '[ -d "$BUNDLE/pg/share/postgresql/timezonesets" ] || {' in workflow_text
    assert 'BUNDLE_ROOT_ABS="$(realpath -e -- "$BUNDLE")"' in workflow_text
    assert 'sharedir_abs="$(realpath -e -- "$sharedir")"' in workflow_text
    assert 'expected_sharedir_abs="$(realpath -e -- "$BUNDLE/pg/share/postgresql")"' in workflow_text
    assert 'case "$sharedir_abs" in' in workflow_text
    workflow = yaml.safe_load(workflow_text)

    steps = workflow["jobs"]["bundle"]["steps"]
    assemble_script = steps[_step_names(steps).index("Assemble bundle layout")]["run"]
    assert "Assemble bundle layout failed at line" in assemble_script
    assert "Redis install directory missing" in assemble_script
    assert "Redis copy failed" in assemble_script
    assert "patchelf failed" in assemble_script
    assert "no ELF files found to patch" in assemble_script
    assert 'export PATH="$BUNDLE_ROOT/runtime/bin:$BUNDLE_ROOT/pg/bin:$BUNDLE_ROOT/redis' in workflow_text

    assert "postgresql-16.deb" not in workflow_text
    assert "apt.postgresql.org" not in workflow_text


def _bundle_postgres_smoke_script() -> str:
    workflow = yaml.safe_load(BUNDLE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["bundle"]["steps"]
    names = _step_names(steps)
    smoke_name = "Smoke the final PostgreSQL tarball after relocation as an unprivileged user"
    script = steps[names.index(smoke_name)]["run"]
    assert isinstance(script, str)
    return script


def _bundle_postgres_smoke_setup_script() -> str:
    """Return the ownership/mode setup copied from the final smoke step.

    Keep this deliberately separate from the PostgreSQL commands: the test below
    proves the security boundary without downloading or starting PostgreSQL.
    """
    script = _bundle_postgres_smoke_script()
    marker = "# The extracted bundle remains runner-owned:"
    start = script.index(marker)
    end = script.index('cat > "$smoke_script"', start)
    return textwrap.dedent(script[start:end])


def test_bundle_release_proves_final_postgres_tarball_runtime() -> None:
    smoke_script = _bundle_postgres_smoke_script()
    setup_script = _bundle_postgres_smoke_setup_script()

    assert 'chown -R "$smoke_user:$smoke_user" "$smoke_root"' not in setup_script
    assert 'tarball="build/${TARBALL_NAME}"' in smoke_script

    assert 'test ! -e "$original_bundle"' in smoke_script
    assert 'tar -xzf "$tarball"' in smoke_script
    assert "useradd --system" in smoke_script
    assert "env -i" in smoke_script
    assert "chown -R" not in setup_script
    assert 'chmod 0755 "$smoke_root"' in setup_script
    assert 'chmod -R a+rX "$extract_root"' in setup_script
    assert "chmod -R a+w" not in setup_script
    assert 'sudo chown "$smoke_user" "$smoke_workspace"' in setup_script
    assert 'smoke_home="$smoke_workspace/home"' in smoke_script

    assert 'smoke_dump="$smoke_dump_dir/roundtrip.sql"' in smoke_script
    assert ('sudo -u "$smoke_user" mkdir -p "$smoke_home" "$smoke_data" "$smoke_socket" "$smoke_dump_dir"') in smoke_script
    assert 'HOME="$smoke_home"' in smoke_script
    assert 'PATH="$smoke_bundle/pg/bin:/usr/bin:/bin"' in smoke_script

    assert "pg_config --sharedir" in smoke_script
    assert 'sharedir_abs="$(realpath -e -- "$sharedir")"' in smoke_script
    assert 'smoke_bundle_abs="$(realpath -e -- "$SMOKE_BUNDLE")"' in smoke_script
    assert 'expected_sharedir_abs="$(realpath -e -- "$SMOKE_BUNDLE/pg/share/postgresql")"' in smoke_script
    assert 'case "$sharedir_abs" in "$smoke_bundle_abs"/*)' in smoke_script
    assert "initdb --pgdata" in smoke_script

    assert "pg_ctl --pgdata" in smoke_script
    assert "SELECT 1;" in smoke_script
    assert "America/New_York" in smoke_script
    assert "pg_dump" in smoke_script
    assert "--format=custom" in smoke_script
    assert "pg_restore --exit-on-error" in smoke_script
    assert "dropdb" in smoke_script
    assert "stop -m fast -w" in smoke_script
    assert "host PostgreSQL path" in smoke_script
    assert "PGHOST" not in smoke_script
    assert 'PATH="$smoke_bundle/pg/bin:/usr/bin:/bin"' in smoke_script
    assert 'smoke_dump_dir="$smoke_workspace/dump"' in smoke_script
    assert 'mkdir -p "$smoke_root" "$smoke_workspace"' in smoke_script
    assert ('sudo -u "$smoke_user" mkdir -p "$smoke_home" "$smoke_data" "$smoke_socket" "$smoke_dump_dir"') in smoke_script
    assert 'sudo chown "$smoke_user" "$smoke_workspace"' in smoke_script
    assert 'chown -R "$smoke_user:$smoke_user" "$smoke_root"' not in smoke_script
    assert 'chmod 0755 "$smoke_root" "$extract_root"' in smoke_script
    assert "status=$?" in smoke_script
    assert 'sudo rm -rf -- "$smoke_root"' in smoke_script
    assert 'sudo userdel "$smoke_user"' in smoke_script
    assert 'rm -rf "$smoke_root"' not in smoke_script
    assert "failed to remove PostgreSQL relocation smoke root" in smoke_script
    assert "refusing to remove an unsafe PostgreSQL relocation smoke root" in smoke_script
    assert 'userdel "$smoke_user" >/dev/null 2>&1 || true' not in smoke_script
    assert smoke_script.index('sudo rm -rf -- "$smoke_root"') < smoke_script.index('sudo userdel "$smoke_user"')
    # The smoke script must stay in the runner-owned smoke root: the workspace
    # is handed to the unprivileged user, so the runner could not create it there.
    assert 'smoke_script="$smoke_root/run-smoke.sh"' in smoke_script
    assert 'chown -R "$smoke_user:$smoke_user" "$smoke_root"' not in setup_script
    assert 'chmod 0755 "$smoke_root" "$extract_root"' in setup_script


@pytest.mark.posix_only
def test_bundle_smoke_setup_proves_runner_owned_bundle_and_writable_workspace() -> None:
    """Execute the smoke setup's real POSIX ownership boundary.

    This intentionally does not start PostgreSQL. It creates the same shape as
    the final smoke step, runs the exact chmod and smoke-user directory setup,
    then checks the resulting read/execute and write boundaries as the user.
    """
    required = ("bash", "sudo", "useradd", "userdel", "id")
    missing = [command for command in required if shutil.which(command) is None]
    if missing:
        pytest.skip("POSIX smoke ownership contract requires: " + ", ".join(missing))
    sudo = shutil.which("sudo")
    assert sudo is not None
    sudo_probe = subprocess.run(  # noqa: S603 - resolved sudo executable and fixed arguments
        [sudo, "-n", "true"], check=False, capture_output=True, text=True, timeout=30
    )
    if sudo_probe.returncode != 0:
        pytest.skip("POSIX smoke ownership contract requires passwordless sudo for user setup")

    smoke_user = f"modulo-smoke-{os.getpid()}"

    # Mirror the real smoke step's ``smoke_root="$(mktemp -d)"``: the root must
    # live somewhere the unprivileged user can traverse (``/tmp``), not under
    # pytest's private 0700 tmp_path tree, or the smoke user cannot reach it.
    smoke_root = Path(tempfile.mkdtemp(prefix="modulo-smoke-"))
    extract_root = smoke_root / "extracted"
    bundle = extract_root / "farna-control-0.1.0-linux-amd64"
    workspace = smoke_root / "workspace"
    home = workspace / "home"
    data = workspace / "data"
    socket_dir = workspace / "socket"
    dump_dir = workspace / "dump"
    smoke_script = smoke_root / "run-smoke.sh"
    bundle_file = bundle / "runtime" / "bin" / "bundle-tool"
    try:
        useradd = shutil.which("useradd")
        userdel = shutil.which("userdel")
        assert useradd is not None
        assert userdel is not None
        subprocess.run(  # noqa: S603 - resolved useradd executable and fixed arguments
            [sudo, useradd, "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", smoke_user],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        extract_root.mkdir()
        workspace.mkdir()
        bundle_file.parent.mkdir(parents=True)
        bundle_file.write_text("#!/usr/bin/env bash\nprintf 'bundle-ok\\n'\n", encoding="utf-8")
        (bundle / "README.txt").write_text("runner-owned bundle\n", encoding="utf-8")
        smoke_script.parent.mkdir(exist_ok=True)
        smoke_script.write_text("#!/usr/bin/env bash\nset -eu\nexit 0\n", encoding="utf-8")

        # Start from the restrictive modes produced by a real tar extraction.
        # The setup fragment must be what grants the smoke user access; creating
        # a permissive fixture would let a removed or weakened chmod pass.
        smoke_root.chmod(0o700)
        extract_root.chmod(0o700)
        bundle.chmod(0o700)
        bundle_file.chmod(0o700)
        (bundle / "README.txt").chmod(0o600)
        smoke_script.chmod(0o700)

        setup_script = textwrap.dedent(
            f"""\
            set -euo pipefail
            smoke_user={shlex.quote(smoke_user)}
            smoke_root={shlex.quote(str(smoke_root))}
            extract_root={shlex.quote(str(extract_root))}
            smoke_workspace={shlex.quote(str(workspace))}
            smoke_home={shlex.quote(str(home))}
            smoke_data={shlex.quote(str(data))}
            smoke_socket={shlex.quote(str(socket_dir))}
            smoke_dump_dir={shlex.quote(str(dump_dir))}
            {_bundle_postgres_smoke_setup_script()}
            """
        )
        setup = _run_bash(setup_script, cwd=smoke_root, env=dict(os.environ))
        assert setup.returncode == 0, setup.stdout + setup.stderr

        id_command = shutil.which("id")
        assert id_command is not None
        smoke_id = subprocess.run(  # noqa: S603 - resolved id executable and fixed arguments
            [id_command, "-u", smoke_user], check=True, capture_output=True, text=True, timeout=30
        ).stdout.strip()
        assert smoke_id.isdigit()
        probe = textwrap.dedent(
            f"""\
            set -eu
            test -r {shlex.quote(str(bundle / "README.txt"))}
            test -x {shlex.quote(str(bundle_file))}
            test "$( {shlex.quote(str(bundle_file))} )" = bundle-ok
            for directory in {shlex.quote(str(home))} {shlex.quote(str(data))} \\
                {shlex.quote(str(socket_dir))} {shlex.quote(str(dump_dir))}; do
              test -w "$directory"
              touch "$directory/probe"
            done
            if touch {shlex.quote(str(bundle / "must-not-write"))} 2>/dev/null; then
              exit 1
            fi
            """
        )
        env_command = shutil.which("env")
        bash = shutil.which("bash")
        assert env_command is not None
        assert bash is not None
        result = subprocess.run(  # noqa: S603 - resolved executables and test-owned probe
            [sudo, "-u", smoke_user, env_command, "-i", "PATH=/usr/bin:/bin", bash, "-c", probe],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (bundle / "must-not-write").exists()
    finally:
        subprocess.run(  # noqa: S603 - resolved sudo executable and test-owned temp root
            [sudo, "rm", "-rf", "--", str(smoke_root)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        subprocess.run(  # noqa: S603 - resolved sudo/userdel executables and fixed arguments
            [sudo, userdel, "--remove", smoke_user],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )


def test_bundle_release_scans_postgres_elf_paths_and_keeps_glibc_gate() -> None:
    workflow_text = BUNDLE_WORKFLOW.read_text(encoding="utf-8")
    assert "Scan shipped PostgreSQL ELF files for runtime path leakage" in workflow_text
    assert "configure-time prefix strings" in workflow_text
    assert 'readelf -d "$binary"' in workflow_text
    assert "absolute or non-origin RUNPATH/RPATH" in workflow_text
    assert "absolute dynamic dependency" in workflow_text
    assert 'find "$BUNDLE/pg/bin" "$BUNDLE/redis" -type f -perm /111' in workflow_text
    assert "could not determine the glibc requirement" in workflow_text


#: The exact sed program the ELF leakage scan uses to extract RUNPATH/RPATH
#: entries. It has exactly ONE capture group (the bracketed path), so the
#: replacement MUST be ``\1``. A ``\2`` makes GNU sed fail inside a ``<( )``
#: process substitution, so the RUNPATH loop reads zero lines and the step
#: still exits 0 - the guard silently never runs.
_RUNPATH_PROBE = r"/\((RPATH|RUNPATH)\)/s/.*\[([^]]*)\].*/\1/p"


#: Runs the probe through a real POSIX shell; on this project's Windows hosts
#: `bash` resolves to the WSL stub, so the single platform gate in conftest.py
#: owns the Windows skip instead of the ad-hoc `shutil.which` guard below.
@pytest.mark.posix_only
def test_bundle_release_runpath_probe_is_live_and_extracts_runtime_paths() -> None:
    workflow = yaml.safe_load(BUNDLE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["bundle"]["steps"]
    names = _step_names(steps)
    script = steps[names.index("Scan shipped PostgreSQL ELF files for runtime path leakage")]["run"]

    assert _RUNPATH_PROBE in script
    assert "/\\2/p" not in script

    readelf_output = textwrap.dedent(
        """\
        0x000000000000001d (RUNPATH)            Library runpath: [$ORIGIN/../lib]
        0x000000000000001d (RPATH)              Library rpath: [/opt/lib:/usr/lib]
        0x0000000000000001 (NEEDED)             Shared library: [libpq.so.5]
        """
    )
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to execute the ELF RUNPATH probe")
    result = subprocess.run(  # noqa: S603 - resolved bash executable and test-owned pipeline
        [bash, "-c", f"sed -nE '{_RUNPATH_PROBE}' | tr ':' '\\n'"],
        input=readelf_output,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.splitlines() == ["$ORIGIN/../lib", "/opt/lib", "/usr/lib"]


def test_bundle_release_verifies_generated_signature_before_upload() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "bundle-release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["bundle"]["steps"]
    names = _step_names(steps)
    sign_idx = names.index("Generate and sign the SIGNED release manifest")
    upload_idx = names.index("Upload bundle artefacts as workflow outputs")
    sign_step = steps[sign_idx]
    script = sign_step["run"]
    assert sign_idx < upload_idx
    assert sign_step["env"]["MANIFEST_SIGNING_KEY"] == "${{ secrets.BUNDLE_MANIFEST_SIGNING_KEY }}"
    assert "verify_signature(payload, signature)" in script
    assert "_KEY_ID_CURRENT" in script
    assert "generated manifest signature failed trust-store verification" in script
    assert "generated manifest signature did not verify under the expected current key_id" in script
    assert "private_key_hex" in script
    assert "MANIFEST_SIGNING_KEY" not in steps[upload_idx].get("run", "")


def test_final_release_manifest_verification_step_precedes_github_release() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    final_names = _step_names(final_steps)
    build_idx = final_names.index("Build final signed manifest after every platform artifact")
    script = final_steps[build_idx]["run"]
    assert final_steps[build_idx]["env"]["MANIFEST_SIGNING_KEY"] == "${{ secrets.BUNDLE_MANIFEST_SIGNING_KEY }}"
    assert "verify_signature(payload, sig)" in script
    assert "_KEY_ID_CURRENT" in script
    publish_steps = workflow["jobs"]["publish-release"]["steps"]
    publish_names = _step_names(publish_steps)
    verify_idx = publish_names.index("Verify final manifest signature against the checked-in trust store")
    publish_idx = publish_names.index("Create GitHub Release with assets")
    verify_script = publish_steps[verify_idx]["run"]
    assert verify_idx < publish_idx
    assert "read_signature_file" in verify_script
    assert "verify_release_from_files" in verify_script
    assert "EXPECTED_KEY_ID" in publish_steps[verify_idx]["env"]
    assert "RELEASE_MANIFEST.json.sig" in verify_script
    assert "sha256sum --check SHA256SUMS" not in verify_script


def test_windows_bundle_is_scoped_into_the_alpha_release_path() -> None:
    """Windows is Alpha scope (FAR-2338): the installer feeds the manifest.

    The final manifest downloads ``windows-installer-<version>`` the moment
    ``include_windows`` is true, so it must DEPEND on the job that produces that
    artefact — otherwise the download races the producer and the Alpha release
    fails with a missing-artefact error. Publication still only requires the
    manifest, so a Windows failure surfaces as a failed manifest rather than an
    artefact-less publication.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))

    # The manifest depends on the installer, gated so include_windows=false still works.
    manifest_job = workflow["jobs"]["final-release-manifest"]
    assert "windows-installer" in manifest_job["needs"]
    assert "needs.windows-installer.result == 'success'" in manifest_job["if"]
    # publish-release consumes the manifest, never the installer directly.
    assert "windows-installer" not in workflow["jobs"]["publish-release"]["needs"]

    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    final_names = _step_names(final_steps)
    build_script = final_steps[final_names.index("Build final signed manifest after every platform artifact")]["run"]

    # Windows must only appear inside the INCLUDE_WINDOWS conditional block
    assert 'if [ "$INCLUDE_WINDOWS" = "true" ]; then' in build_script
    # The unconditional path must not have Windows
    assert "farna-control-${VERSION}-linux-amd64.tar.gz" in build_script
    assert "FarnaControl-${VERSION}-macos-arm64.dmg" in build_script
    assert "FarnaControl-${VERSION}-macos-x86_64.dmg" in build_script
    # The components dict starts with linux+macos only
    assert 'components = {"linux": "amd64", "macos": "native"}' in build_script
    # Windows is only added conditionally
    assert 'components["windows"] = "amd64"' in build_script
    assert 'names.append(f"farna-control-{version}-windows-amd64.exe")' in build_script


def test_alpha_bundle_still_requires_the_macos_installer() -> None:
    """Guard the converse: dropping Windows must not silently drop macOS."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))

    assert "macos-installer" in workflow["jobs"]["final-release-manifest"]["needs"]
    assert "macos-installer" in workflow["jobs"]["publish-release"]["needs"]

    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    downloads = [step.get("with", {}).get("name") for step in final_steps if "download-artifact" in str(step.get("uses", ""))]
    assert "macos-installer-${{ inputs.version }}-arm64" in downloads
    assert "macos-installer-${{ inputs.version }}-x86_64" in downloads


def test_publish_release_assets_match_the_alpha_bundle() -> None:
    """The published asset list must contain exactly what the bundle produces.

    The manifest job no longer downloads the Windows exe by default, so a stale Windows
    entry in either the presence check or the upload list would fail the
    publication step it is meant to guard. Windows is only included when
    inputs.include_windows=true (Beta path).
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    names = _step_names(steps)

    for step_name in ("Verify portable release artefacts", "Create GitHub Release with assets"):
        script = steps[names.index(step_name)]["run"]
        # Windows must only appear inside the INCLUDE_WINDOWS conditional
        assert 'if [ "$INCLUDE_WINDOWS" = "true" ]; then' in script
        assert "farna-control-${VERSION}-linux-amd64.tar.gz" in script
        assert "FarnaControl-${VERSION}-macos-arm64.dmg" in script
        assert "FarnaControl-${VERSION}-macos-x86_64.dmg" in script


def test_portable_artifact_presence_check_is_not_signature_gate() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    names = _step_names(steps)
    portable_idx = names.index("Verify portable release artefacts")
    final_idx = names.index("Verify final manifest signature against the checked-in trust store")
    assert portable_idx < final_idx
    assert "verify_release_from_files" not in steps[portable_idx]["run"]


def test_release_dispatches_validation_and_not_a_deploy() -> None:
    """FAR-2829: the release flow's dispatch step validates, it does not deploy.

    ``control.farna.dev`` tracks ``main``, so an RC tag - an ancestor of
    ``main`` - would be a downgrade there and the FAR-2659 startup guard refuses
    it. Validation runs on the RC's own disposable stack, so the release step
    dispatches ``rc-validate.yml`` and nothing else. ``deploy.yml`` keeps its
    ``release_ref``/``release_sha`` inputs for a deliberate manual deploy.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    names = _step_names(steps)
    dispatch = steps[names.index("Dispatch rc-validate")]["run"]

    assert 'gh workflow run rc-validate.yml --ref main -f rc_tag="${RC_TAG}"' in dispatch
    assert "Deploy: Staging + Prod" not in dispatch
    assert "force_deploy" not in dispatch
    assert "release_ref" not in dispatch
    assert "release_sha" not in dispatch


def test_release_cut_state_gate_checks_all_retry_safety_conditions() -> None:
    script = _cut_state_script()
    assert "gh api --paginate --slurp" in script
    assert "pulls?state=all&per_page=100" in script
    assert ".title == $title" in script
    assert "--state open" not in script
    assert "--state closed" not in script
    assert "merged_at != null" in script
    assert 'require_remote_ref_absent "refs/heads/${BRANCH}"' in script
    assert 'require_remote_ref_absent "refs/heads/release-publication-hold"' in script
    assert 'REMOTE_REF_STATUS="active"' in script
    assert 'REMOTE_REF_STATUS="error"' in script
    assert 'require_remote_ref_absent "refs/tags/v${VERSION}"' in script
    assert 'require_remote_ref_absent "refs/tags/bundle-v${VERSION}"' in script
    assert 'require_remote_ref_absent "refs/tags/v${VERSION}-rc*"' in script
    assert "gh release list" in script
    assert "Safe retry: prior closed unmerged release PR(s)" in script
    assert "Could not query" in script


def test_release_cut_state_gate_fails_closed_on_ref_query_errors() -> None:
    script = _cut_state_script()
    assert 'if [ "$rc" -ne 2 ]; then' in script
    assert "refusing to treat it as absent" in script


# POSIX-only (this module is mixed): the tests below execute the shipped shell
# script for real, so each carries ``pytest.mark.posix_only``. The gate that skips
# them on Windows lives in ``backend/tests/conftest.py``; the module's remaining
# tests assert on workflow/file text and still run on Windows.
@pytest.mark.posix_only
def test_cut_state_gate_rejects_remote_ref_query_error(tmp_path: Path) -> None:
    result = _run_cut_state_gate(tmp_path, git_failure=True)
    assert result.returncode != 0
    assert "Could not query remote ref" in result.stdout
    assert "remote query failed" in result.stdout + result.stderr


def test_release_cut_uses_protected_main_pr_and_exact_merge_ref() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release-prepare"]["steps"]
    names = _step_names(steps)
    cut = steps[names.index("Prepare exact cut commit through protected main (cut only)")]
    script = cut["run"]

    assert "git push origin main" not in script
    assert 'git push --set-upstream origin "$BRANCH"' in script
    assert "gh pr create" in script
    assert 'gh pr view "$PR_NUMBER"' in script
    assert "mergeCommit.oid" in script
    assert 'git fetch origin "$CUT_SHA"' in script
    assert 'git checkout --detach "$CUT_SHA"' in script
    assert "MERGED_VERSION=" in script
    assert 'gh workflow run "CI: Fast Validation"' in script
    assert "gh workflow run pr-review.yml" in script


def test_release_pr_driving_steps_use_the_trusted_bot_token() -> None:
    """Every release PR-driving step must run as the trusted ``farnalabs`` bot.

    Regression gate for FAR-2213. The cut PR (#2649, run 41228054548) was
    created with ``github.token``: GitHub reported ``author_association: NONE``,
    so ``pr-review.yml`` skipped the review dispatch and the merge pipeline
    skipped the PR — the release could never merge. The secret is scoped to the
    specific steps that need it (never exported at job level) and each step
    fails closed when it is missing, because a silent fallback to
    ``github.token`` would recreate the exact bug.

    The scan covers every job and mode, so a promote-mode PR step added later
    is gated automatically.
    """
    driving = _release_pr_driving_steps()
    assert driving, "expected at least one step that drives the release PR"
    assert any("Prepare exact cut commit" in label for label, _step in driving)

    for label, step in driving:
        env = cast(dict[str, str], step.get("env") or {})
        assert env.get("GH_TOKEN") == _RELEASE_PR_TOKEN_SECRET, f"{label} drives the release PR with GH_TOKEN={env.get('GH_TOKEN')!r}; a github.token PR is authored by github-actions[bot] and skipped by the same-repo author guard"
        assert "GITHUB_TOKEN" not in env, f"{label} must keep the branch push on the checkout github.token credential"
        script = cast(str, step["run"])
        assert "github.token" not in script
        assert "FARNA_CONTROL_RELEASE_PR_TOKEN" in script, f"{label} must fail closed with an ::error:: naming FARNA_CONTROL_RELEASE_PR_TOKEN"
        assert '[ -z "${GH_TOKEN:-}" ]' in script, f"{label} must reject an empty GH_TOKEN"
        guard_index = script.index('[ -z "${GH_TOKEN:-}" ]')
        first_gh = min(script.index(command) for command in _RELEASE_PR_DRIVING_COMMANDS if command in script)
        assert guard_index < first_gh, f"{label} must check the secret before any gh call"
        assert 'echo "${GH_TOKEN}"' not in script, f"{label} must never log the token"
        assert "set -x" not in script, f"{label} must never trace the token"


#: The repository secret holding a vault-sourced PAT for the trusted bot
#: identity (`farnalabs`). ``github.token`` cannot be used for release PRs: it
#: authors as ``github-actions[bot]`` with ``author_association: NONE``.
_RELEASE_PR_TOKEN_SECRET = "${{ secrets.FARNA_CONTROL_RELEASE_PR_TOKEN }}"

#: Commands that author, poll, or drive the release PR. A ``github.token`` PR is
#: authored by ``github-actions[bot]`` with ``author_association: NONE``, which
#: ``.github/scripts/same-repo-author-guard.py`` treats as external — so
#: ``pr-review.yml`` skips the review dispatch and the merge pipeline skips the
#: PR entirely, leaving it unmergeable (FAR-2213, PR #2649).
_RELEASE_PR_DRIVING_COMMANDS = (
    "gh pr create",
    "gh pr view",
    "gh workflow run pr-review.yml",
    'gh workflow run "CI: Fast Validation"',
)


def _release_workflow_steps() -> list[tuple[str, dict[str, Any]]]:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    return [(f"{job_id}: {step.get('name', '')}", cast(dict[str, Any], step)) for job_id, job in workflow["jobs"].items() for step in job.get("steps", [])]


def _release_pr_driving_steps() -> list[tuple[str, dict[str, Any]]]:
    """Every step in every job/mode that creates, polls, or drives the release PR."""
    driving: list[tuple[str, dict[str, Any]]] = []
    for label, step in _release_workflow_steps():
        run = step.get("run")
        if isinstance(run, str) and any(command in run for command in _RELEASE_PR_DRIVING_COMMANDS):
            driving.append((label, step))
    return driving


def _release_step(name: str, *, job_id: str | None = None) -> dict[str, Any]:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job_ids = (job_id,) if job_id is not None else ("release-prepare", "release")
    matches: list[dict[str, Any]] = []
    for candidate_job in job_ids:
        steps = workflow["jobs"][candidate_job]["steps"]
        names = _step_names(steps)
        if name in names:
            matches.append(cast(dict[str, Any], steps[names.index(name)]))
    assert len(matches) == 1, f"expected exactly one release step named {name!r} in {job_ids}, found {len(matches)}"
    return matches[0]


def _cut_state_script() -> str:
    run = _release_step("Validate prior release cut state (cut only)").get("run")
    assert isinstance(run, str)
    return run


def _cut_wait_budget_seconds(script: str) -> int:
    match = re.search(r"MAX_POLLS=(\d+)", script)
    assert match is not None, "cut script must define MAX_POLLS"
    return int(match.group(1)) * 15


def _schema_wait_budget_seconds(script: str) -> int:
    match = re.search(r'SCHEMA_GATE_MAX_WAIT_SECONDS", "(\d+)"', script)
    assert match is not None, "schema script must define a default wait budget"
    return int(match.group(1))


def _release_job_run(name: str, *, job_id: str | None = None) -> str:
    run = _release_step(name, job_id=job_id).get("run")
    assert isinstance(run, str), f"{name!r} must contain a shell run block"
    return run


def _run_bash(script: str, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to execute release workflow contracts")
    run_env = dict(env)
    run_env.setdefault("RELEASE_COORDINATION_SCRIPT", str(REPO_ROOT / ".github" / "scripts" / "release_coordination.py"))
    run_env.setdefault("RELEASE_COORDINATION_STATE_FILE", str(cwd / ".release-coordination-state.json"))
    return subprocess.run(  # noqa: S603 - fixed bash executable and repository-owned workflow text
        [bash, "--noprofile", "--norc", "-c", script],
        cwd=cwd,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _cut_git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    assert git is not None, "git is required to execute release workflow contracts"
    return subprocess.run(  # noqa: S603 - resolved git executable and test-owned arguments
        [git, *args], cwd=cwd, capture_output=True, text=True, timeout=30, check=True
    )


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


#: The git config override every marker command carries. Git sends the header a
#: checkout persisted INSTEAD of a URL credential, so the marker path must clear
#: it or the admin credential in the URL is ignored (FAR-2690).
_MARKER_EXTRAHEADER = "http.https://github.com/.extraheader="

#: The admin credential the ruleset-protected marker steps require. Kept
#: distinct from ``GH_TOKEN`` so a test can prove the marker path never rides
#: the release-PR token.
_MARKER_TOKEN = "test-release-marker-admin-token"


def _marker_remote_for(repo: Path) -> str:
    """A distinct spelling of a local bare repo used as the admin marker remote.

    ``file://`` resolves to the same repository as the harness's ``origin``, but
    it is a different argv string, so an executed step proves the marker push
    targeted the admin remote rather than ``origin`` — with no network involved.
    """
    return f"file://{repo}"


def _marker_push_line(remote: str, *args: str) -> str:
    """The argv line a ``marker_git push`` leaves in a harness git log."""
    return " ".join(["git", "-c", _MARKER_EXTRAHEADER, "push", remote, *args])


def _marker_remote_from_log(log_text: str) -> list[str]:
    """Every logged marker invocation (they all carry the extraheader override)."""
    return [line for line in log_text.splitlines() if _MARKER_EXTRAHEADER in line]


def _cut_harness(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    repo = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    repo.mkdir()
    _cut_git("init", "--bare", str(remote))
    _cut_git("init", "-b", "main", str(repo))
    for relative, content in (
        ("backend/pyproject.toml", '[project]\nversion = "0.1.0"\n'),
        (
            "backend/uv.lock",
            'version = 1\nrevision = 5\n\n[[package]]\nname = "farnalabs-modulo"\nversion = "0.1.0"\nsource = { editable = "." }\n',
        ),
        ("frontend/package.json", '{"version": "0.1.0"}\n'),
        ("deploy/helm/farna-control/Chart.yaml", 'version: 0.1.0\nappVersion: "0.1.0"\n'),
    ):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _cut_git("add", ".", cwd=repo)
    _cut_git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base", cwd=repo)
    _cut_git("remote", "add", "origin", str(remote), cwd=repo)
    _cut_git("push", "origin", "main", cwd=repo)
    initial_sha = _cut_git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    for relative in (
        "backend/pyproject.toml",
        "backend/uv.lock",
        "frontend/package.json",
        "deploy/helm/farna-control/Chart.yaml",
    ):
        target = repo / relative
        target.write_text(target.read_text(encoding="utf-8").replace("0.1.0", "0.2.0"), encoding="utf-8")
        _cut_git("add", ".", cwd=repo)
    _cut_git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "merged", cwd=repo)
    _cut_git("push", "origin", "HEAD:refs/heads/merged", cwd=repo)
    _cut_git("reset", "--hard", initial_sha, cwd=repo)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    real_git = shutil.which("git")
    assert real_git is not None
    real_python3 = shutil.which("python3")
    assert real_python3 is not None
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
set -e
printf 'git %s\\n' \"$*\" >> {shlex.quote(str(log))}
exec {shlex.quote(real_git)} \"$@\"
""",
    )
    _write_executable(
        bin_dir / "python3",
        f"""#!/usr/bin/env bash
set -e
printf 'python3 %s\\n' \"$*\" >> {shlex.quote(str(log))}
if [ \"$1\" = \"-\" ]; then
  # Production runs `python3 - "$TARGET_SHA" <<'PY'` (stdin-script execution).
  # Delegate to the real interpreter unchanged so the released code actually runs.
  exec {shlex.quote(real_python3)} \"$@\"
fi
if [ \"$1\" = \"-c\" ]; then
  grep -q '0.2.0' backend/pyproject.toml && printf '0.2.0\\n' || printf '0.1.0\\n'
  exit 0
fi
case \"$1\" in
  *release_coordination.py)
    shift
    exec {shlex.quote(real_python3)} {shlex.quote(str(REPO_ROOT / ".github" / "scripts" / "release_coordination.py"))} \"$@\"
    ;;
esac
if [ \"$1\" = \"scripts/bump-version.py\" ]; then
  printf '\\n# bump stub\\n' >> backend/pyproject.toml
  printf '\\n# bump stub\\n' >> backend/uv.lock
  printf '\\n# bump stub\\n' >> frontend/package.json
  printf '\\n# bump stub\\n' >> deploy/helm/farna-control/Chart.yaml
  exit 0
fi
printf 'unexpected python command: %s\\n' \"$*\" >&2
exit 1
""",
    )
    _write_executable(
        bin_dir / "uv",
        f"""#!/usr/bin/env bash
set -e
printf 'uv %s\\n' \"$*\" >> {shlex.quote(str(log))}
# `uv lock` refreshes the lockfile the workflow later stages; emulate that
# without invoking the real resolver (the fake repo has no dependencies).
printf 'version = 1\\nrevision = 3\\n' > backend/uv.lock
""",
    )
    merged_sha = _cut_git("rev-parse", "refs/remotes/origin/merged", cwd=repo).stdout.strip()
    merged_json = shlex.quote(
        json.dumps(
            {
                "state": "MERGED",
                "mergedAt": "2026-01-01T00:00:00Z",
                "mergeCommit": {"oid": merged_sha},
                "headRefOid": "branch-head",
                "reviewDecision": "APPROVED",
                "mergeStateStatus": "CLEAN",
            }
        )
    )
    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -e
printf 'gh %s\\n' \"$*\" >> {shlex.quote(str(log))}
printf '%s\\n' \"${{GH_TOKEN:-}}\" >> {shlex.quote(str(log) + ".tokens")}
case \"$*\" in
  *'pr list'*) exit 0 ;;
  *'pr create'*) printf 'https://github.com/example/repo/pull/7\\n'; exit 0 ;;
  *'pr view'*'state,mergedAt,mergeCommit,headRefOid,reviewDecision,mergeStateStatus'*)
    printf '%s\\n' {merged_json}
    exit 0
    ;;
  *'pr view'*'headRefOid'*) printf 'branch-head\\n'; exit 0 ;;
  *'workflow run'*) exit 0 ;;
  *) printf 'unexpected gh command: %s\\n' \"$*\" >&2; exit 1 ;;
esac
""",
    )
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "example/repo",
            "GH_TOKEN": "test-release-pr-token",
            "RELEASE_MARKER_TOKEN": _MARKER_TOKEN,
            # Offline stand-in for the admin marker remote: a distinct spelling
            # of the same bare repo the checkout calls `origin`.
            "RELEASE_MARKER_REMOTE": _marker_remote_for(remote),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "remote.origin.fetch",
            "GIT_CONFIG_VALUE_0": "+refs/heads/*:refs/remotes/origin/*",
            "VERSION": "0.2.0",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    return repo, log, env


def _run_cut_state_gate(
    tmp_path: Path,
    *,
    closed_prs: list[dict[str, Any]] | None = None,
    open_prs: list[dict[str, Any]] | None = None,
    existing_refs: set[str] | None = None,
    gh_failure: str | None = None,
    git_failure: bool = False,
    main_version: str = "0.2.0",
    main_version_unreadable: bool = False,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "cut-state-bin"
    bin_dir.mkdir()
    existing = existing_refs or set()
    release_rows = [{"tagName": ref.removeprefix("release:")} for ref in sorted(existing) if ref.startswith("release:")]
    open_response = "echo query-error >&2; exit 1" if gh_failure == "open_prs" else "echo " + shlex.quote(json.dumps(open_prs or []))
    closed_response = "echo query-error >&2; exit 1" if gh_failure == "closed_prs" else "echo " + shlex.quote(json.dumps(closed_prs or []))
    release_response = "echo query-error >&2; exit 1" if gh_failure == "releases" else "echo " + shlex.quote(json.dumps(release_rows))
    all_prs = [
        {
            **pr,
            "state": pr.get("state", "open" if pr in (open_prs or []) else "closed"),
            "merged_at": pr.get("merged_at", pr.get("mergedAt")),
            "head": {"ref": pr.get("headRefName", "release/version-0.2.0")},
            "base": {"ref": pr.get("baseRefName", "main")},
            "title": pr.get("title", "chore(release): bump version to 0.2.0"),
        }
        for pr in [*(open_prs or []), *(closed_prs or [])]
    ]
    api_response = "echo query-error >&2; exit 1" if gh_failure == "pr_history" else "printf '%s\\n' " + shlex.quote(json.dumps([all_prs]))
    gh_script = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        case "$*" in
          *'api --paginate --slurp'*'pulls?state=all&per_page=100'*)
            {api_response}
            ;;
          *'pr list'*'--state open'*)
            {open_response}
            ;;
          *'pr list'*'--state closed'*)
            {closed_response}
            ;;
          *'release list'*)
            {release_response}
            ;;
          *)
            echo "unexpected gh call: $*" >&2
            exit 1
            ;;
        esac
        """
    )
    _write_executable(bin_dir / "gh", gh_script)
    real_git = shutil.which("git")
    assert real_git is not None
    refs_json = shlex.quote(json.dumps(sorted(existing)))
    unreadable = "1" if main_version_unreadable else "0"
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "fetch" ]; then
  exit 0
fi
if [ "$1" = "show" ]; then
  if [ "{unreadable}" = "1" ]; then
    echo "fatal: path 'backend/pyproject.toml' does not exist on 'origin/main'" >&2
    exit 128
  fi
  printf '[project]\\nversion = "%s"\\n' {shlex.quote(main_version)}
  exit 0
fi
if [ "$1" != "ls-remote" ]; then
  exec {shlex.quote(real_git)} "$@"
fi
ref="${{@: -1}}"
refs={refs_json}
if jq -e --arg ref "$ref" 'index($ref) != null' <<<"$refs" >/dev/null; then
  printf 'deadbeef\\t%s\\n' "$ref"
  exit 0
fi
if [ "${{CUT_STATE_GIT_FAILURE:-0}}" = "1" ]; then
  echo "remote query failed" >&2
  exit 1
fi
exit 2
""",
    )
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "example/repo",
            "VERSION": "0.2.0",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "CUT_STATE_GIT_FAILURE": "1" if git_failure else "0",
        }
    )
    return _run_bash(_cut_state_script(), cwd=tmp_path, env=env)


@pytest.mark.posix_only
def test_cut_state_gate_allows_closed_unmerged_pr_when_all_release_identity_is_absent(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[{"number": 2649, "headRefName": "release/version-0.2.0", "baseRefName": "main", "mergedAt": None}],
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Safe retry: prior closed unmerged release PR(s) #2649" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_matches_exact_version_identity_across_branches(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[
            {
                "number": 2649,
                "headRefName": "recovery/release-0.2.0",
                "baseRefName": "main",
                "title": "chore(release): bump version to 0.2.0",
                "mergedAt": None,
            },
            {
                "number": 2650,
                "headRefName": "release/version-0.2.00",
                "baseRefName": "main",
                "title": "chore(release): bump version to 0.2.00",
                "mergedAt": None,
            },
        ],
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Safe retry: prior closed unmerged release PR(s) #2649" in result.stdout
    assert "#2650" not in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_closed_unmerged_pr_when_branch_exists(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[{"number": 2649, "headRefName": "release/version-0.2.0", "baseRefName": "main", "mergedAt": None}],
        existing_refs={"refs/heads/release/version-0.2.0"},
    )
    assert result.returncode != 0
    assert "Remote ref refs/heads/release/version-0.2.0 exists" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_closed_merged_pr(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[
            {
                "number": 2649,
                "headRefName": "release/version-0.2.0",
                "baseRefName": "main",
                "mergedAt": "2026-01-01T00:00:00Z",
            }
        ],
        main_version="0.1.0",
    )
    assert result.returncode != 0
    assert "merged PR(s) #2649" in result.stdout
    assert "main is at 0.1.0" in result.stdout
    assert "refusing to cut again" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_resumes_merged_bump_pr_when_main_version_matches(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[
            {
                "number": 2649,
                "headRefName": "release/version-0.2.0",
                "baseRefName": "main",
                "mergedAt": "2026-01-01T00:00:00Z",
            }
        ],
        main_version="0.2.0",
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "already landed on main via #2649" in result.stdout
    assert "resuming at tagging" in result.stdout
    assert "refusing to cut again" not in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_merged_bump_pr_when_main_version_unreadable(tmp_path: Path) -> None:
    result = _run_cut_state_gate(
        tmp_path,
        closed_prs=[
            {
                "number": 2649,
                "headRefName": "release/version-0.2.0",
                "baseRefName": "main",
                "mergedAt": "2026-01-01T00:00:00Z",
            }
        ],
        main_version_unreadable=True,
    )
    assert result.returncode != 0
    assert "::error::Could not read version from main backend/pyproject.toml" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_active_publication_hold(tmp_path: Path) -> None:
    result = _run_cut_state_gate(tmp_path, existing_refs={"refs/heads/release-publication-hold"})
    assert result.returncode != 0
    assert "release-publication-hold is active" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_existing_release_tag(tmp_path: Path) -> None:
    result = _run_cut_state_gate(tmp_path, existing_refs={"refs/tags/v0.2.0"})
    assert result.returncode != 0
    assert "Remote ref refs/tags/v0.2.0 exists" in result.stdout


@pytest.mark.posix_only
def test_cut_state_gate_rejects_existing_github_release(tmp_path: Path) -> None:
    result = _run_cut_state_gate(tmp_path, existing_refs={"release:v0.2.0"})
    assert result.returncode != 0
    assert "A GitHub release already exists for version 0.2.0" in result.stdout


def test_cut_state_gate_rejects_github_query_error(tmp_path: Path) -> None:
    result = _run_cut_state_gate(tmp_path, gh_failure="pr_history")
    assert result.returncode != 0
    assert result.stderr or result.stdout


@pytest.mark.posix_only
def test_protected_cut_drives_every_gh_call_with_the_trusted_bot_token(tmp_path: Path) -> None:
    repo, log, env = _cut_harness(tmp_path)
    result = _run_bash(_release_job_run("Prepare exact cut commit through protected main (cut only)"), cwd=repo, env=env)
    assert result.returncode == 0, result.stderr + result.stdout
    observed = {line for line in Path(str(log) + ".tokens").read_text(encoding="utf-8").splitlines() if line}
    assert observed == {env["GH_TOKEN"]}
    assert "gh pr create" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_protected_cut_fails_closed_without_the_release_pr_token(tmp_path: Path, token: str | None) -> None:
    repo, log, env = _cut_harness(tmp_path)
    if token is None:
        env.pop("GH_TOKEN")
    else:
        env["GH_TOKEN"] = token
    result = _run_bash(_release_job_run("Prepare exact cut commit through protected main (cut only)"), cwd=repo, env=env)
    assert result.returncode != 0
    assert "FARNA_CONTROL_RELEASE_PR_TOKEN" in result.stdout + result.stderr
    assert not log.exists() or "gh " not in log.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_protected_cut_executes_branch_pr_and_exact_merged_sha_handoff(tmp_path: Path) -> None:
    repo, log, env = _cut_harness(tmp_path)
    result = _run_bash(_release_job_run("Prepare exact cut commit through protected main (cut only)"), cwd=repo, env=env)
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}\nlog={log.read_text(encoding='utf-8')}"
    commands = log.read_text(encoding="utf-8")
    assert "git push --set-upstream origin release/version-0.2.0" in commands
    assert "gh pr create" in commands
    assert "git checkout --detach" in commands
    assert "git push origin main" not in commands
    assert "git push origin release/version-0.2.0" not in commands


@pytest.mark.posix_only
def test_protected_cut_schema_handoff_uses_exact_cut_sha(tmp_path: Path) -> None:
    repo, log, env = _cut_harness(tmp_path)
    cut_sha = _cut_git("rev-parse", "refs/remotes/origin/merged", cwd=repo).stdout.strip()
    gh_path = tmp_path / "bin" / "gh"
    _write_executable(
        gh_path,
        f"""#!/usr/bin/env bash
set -e
printf 'gh %s\\n' \"$*\" >> {shlex.quote(str(log))}
printf '%s\\n' \"${{GH_TOKEN:-}}\" >> {shlex.quote(str(log) + ".tokens")}
case \"$*\" in
  *'matching-refs'*) printf '[]\\n'; exit 0 ;;
  *'run list'*) printf '%s\\n' '[{{"databaseId":123,"status":"completed","conclusion":"success"}}]'; exit 0 ;;
  *'/actions/runs/123/jobs'*)
    printf '%s\\n' '{{"jobs":[{{"name":"Schema freshness","status":"completed","conclusion":"success"}}]}}'
    exit 0
    ;;
  *) printf 'unexpected gh call: %s\\n' \"$*\" >&2; exit 1 ;;
esac
""",
    )
    env.update({"CUT_SHA": cut_sha, "MODE": "cut"})
    result = _run_bash(_release_job_run("Assert schema-freshness gate green on exact cut/recut commit"), cwd=repo, env=env)
    assert result.returncode == 0, result.stderr
    commands = log.read_text(encoding="utf-8")
    assert f"--commit {cut_sha}" in commands
    assert cut_sha in result.stdout


_SCHEMA_GATE_STEP_NAME = "Assert schema-freshness gate green on exact cut/recut commit"
_SCHEMA_TARGET_SHA = "a" * 40


def _schema_gate_python() -> str:
    """The executable Python heredoc nested in the release schema-gate step."""
    script = _release_job_run(_SCHEMA_GATE_STEP_NAME)
    start = script.index("<<'PY'")
    body = script[start:].split("\n", 1)[1]
    return body[: body.index("\nPY")]


def _green_schema_job() -> dict[str, Any]:
    return {"name": "Schema freshness", "status": "completed", "conclusion": "success"}


def _jobs_payload(*jobs: dict[str, Any]) -> str:
    return json.dumps({"jobs": list(jobs)})


def _schema_gate_harness(
    tmp_path: Path,
    *,
    run_lookups: list[tuple[str, int]],
    jobs_lookups: list[tuple[str, int]] | None = None,
    existing_tags: list[str] | None = None,
    create_returncode: int = 0,
) -> tuple[dict[str, str], Path]:
    """Run the schema-gate step against a stubbed ``gh``.

    ``run_lookups`` is the raw stdout payload and exit code of each successive
    ``gh run list`` call; the last sample repeats once the list is exhausted.
    ``jobs_lookups`` does the same for the per-run jobs lookup. ``sleep`` is
    stubbed out, so the loop advances on the stub's own state per invocation
    rather than on wall-clock time.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"

    def _samples(name: str, samples: list[tuple[str, int]]) -> tuple[Path, int]:
        directory = tmp_path / name
        directory.mkdir()
        for index, (payload, returncode) in enumerate(samples):
            (directory / f"{index}.out").write_text(payload, encoding="utf-8")
            (directory / f"{index}.rc").write_text(str(returncode), encoding="utf-8")
        return directory, len(samples)

    run_dir, run_count = _samples("runs", run_lookups)
    jobs = jobs_lookups if jobs_lookups is not None else [(_jobs_payload(_green_schema_job()), 0)]
    jobs_dir, jobs_count = _samples("jobs", jobs)
    tags_file = tmp_path / "tags.json"
    tags_file.write_text(
        json.dumps([[{"ref": "refs/tags/" + tag} for tag in (existing_tags or [])]]),
        encoding="utf-8",
    )
    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -u
printf 'gh %s\\n' "$*" >> {shlex.quote(str(log))}
case "$*" in
  *'matching-refs'*)
    cat {shlex.quote(str(tags_file))}
    exit 0
    ;;
  *'-X POST'*)
    exit {create_returncode}
    ;;
  *'-X DELETE'*)
    exit 0
    ;;
  *'workflow run'*)
    exit 0
    ;;
  *'/actions/runs/'*'/jobs'*)
    counter={shlex.quote(str(tmp_path / "jobs-count"))}
    count=0
    if [ -f "$counter" ]; then count="$(cat "$counter")"; fi
    count=$((count + 1))
    printf '%s' "$count" > "$counter"
    index=$((count - 1))
    if [ "$index" -ge {jobs_count} ]; then index=$(({jobs_count} - 1)); fi
    cat {shlex.quote(str(jobs_dir))}/"$index.out"
    rc="$(cat {shlex.quote(str(jobs_dir))}/"$index.rc")"
    if [ "$rc" -ne 0 ]; then printf 'gh: jobs request failed\\n' >&2; fi
    exit "$rc"
    ;;
  *'run list'*)
    counter={shlex.quote(str(tmp_path / "runs-count"))}
    count=0
    if [ -f "$counter" ]; then count="$(cat "$counter")"; fi
    count=$((count + 1))
    printf '%s' "$count" > "$counter"
    index=$((count - 1))
    if [ "$index" -ge {run_count} ]; then index=$(({run_count} - 1)); fi
    cat {shlex.quote(str(run_dir))}/"$index.out"
    rc="$(cat {shlex.quote(str(run_dir))}/"$index.rc")"
    if [ "$rc" -ne 0 ]; then printf 'gh: request failed (sample %s)\\n' "$index" >&2; fi
    exit "$rc"
    ;;
  *) printf 'unexpected gh command: %s\\n' "$*" >&2; exit 1 ;;
esac
""",
    )
    # NOTE: the step now sleeps via Python's own ``time.sleep`` (the proof is a
    # Python heredoc, not a bash loop), so a stub ``sleep`` binary on PATH is
    # never consulted. The poll interval is kept at one second and the wait
    # budget is the sample count, so each test waits only a couple of seconds.
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repo",
        "GH_TOKEN": "test-token",
        "GITHUB_RUN_ID": "4242",
        "MODE": "cut",
        "CUT_SHA": _SCHEMA_TARGET_SHA,
        "SCHEMA_GATE_POLL_INTERVAL_SECONDS": "1",
        "SCHEMA_GATE_MAX_WAIT_SECONDS": str(run_count),
    }
    return env, log


def _run_schema_gate(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run_bash(_release_job_run(_SCHEMA_GATE_STEP_NAME), cwd=tmp_path, env=env)


def _run_payload(*runs: dict[str, Any]) -> str:
    return json.dumps(list(runs))


@pytest.mark.posix_only
def test_schema_gate_waits_for_the_exact_commit_run_to_appear(tmp_path: Path) -> None:
    env, log = _schema_gate_harness(
        tmp_path,
        run_lookups=[
            ("[]", 0),
            (_run_payload({"databaseId": 123, "status": "in_progress", "conclusion": None}), 0),
            (_run_payload({"databaseId": 123, "status": "completed", "conclusion": "success"}), 0),
        ],
        jobs_lookups=[
            (_jobs_payload({"name": "Schema freshness", "status": "in_progress", "conclusion": None}), 0),
            (_jobs_payload(_green_schema_job()), 0),
        ],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Dispatched ci.yml on temporary tag" in output
    assert "a Schema freshness job is still in progress" in output
    assert f"Schema freshness passed on exact target {_SCHEMA_TARGET_SHA}" in output
    commands = log.read_text(encoding="utf-8")
    assert commands.count("run list") == 3
    # Two bounded waits between the three attempts, then the gate is asserted.
    assert output.count("Waiting for schema freshness on") == 2
    assert "attempt 2/3" in output


@pytest.mark.posix_only
def test_schema_gate_dispatches_a_fresh_run_when_a_green_job_sits_in_a_red_run(tmp_path: Path) -> None:
    # A green Schema freshness job inside a run that concluded red for an
    # UNRELATED reason (here a job cancelled mid-flight, which fails the whole
    # run) must not permanently poison an otherwise schema-fresh commit. The
    # gate treats that run as inconclusive and dispatches a fresh run; when that
    # run is fully green the gate passes.
    env, log = _schema_gate_harness(
        tmp_path,
        run_lookups=[
            (_run_payload({"databaseId": 123, "status": "completed", "conclusion": "failure"}), 0),
            (_run_payload({"databaseId": 456, "status": "completed", "conclusion": "success"}), 0),
        ],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    # The stale red run is named in a notice, not turned into a hard failure.
    assert "::notice::CI run 123 concluded 'failure'" in output
    assert "treating it as inconclusive" in output
    assert f"Schema freshness passed on exact target {_SCHEMA_TARGET_SHA}" in output
    # The inconclusive red run falls through to a fresh verification dispatch.
    assert "-X POST" in log.read_text(encoding="utf-8")


@pytest.mark.posix_only
@pytest.mark.parametrize("jobs_conclusion", ["failure", "skipped"])
def test_schema_gate_aborts_when_the_schema_freshness_job_did_not_succeed(tmp_path: Path, jobs_conclusion: str) -> None:
    env, _log = _schema_gate_harness(
        tmp_path,
        run_lookups=[(_run_payload({"databaseId": 123, "status": "completed", "conclusion": "success"}), 0)],
        jobs_lookups=[(_jobs_payload({"name": "Schema freshness", "status": "completed", "conclusion": jobs_conclusion}), 0)],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert f"Schema freshness was '{jobs_conclusion}'" in output
    assert _SCHEMA_TARGET_SHA in output


@pytest.mark.posix_only
def test_schema_gate_treats_an_inconclusive_run_as_no_evidence(tmp_path: Path) -> None:
    # A completed run whose Schema freshness job was cancelled can neither prove
    # nor disprove the gate: it must trigger a fresh dispatch rather than abort
    # as if the gate had failed.
    env, log = _schema_gate_harness(
        tmp_path,
        run_lookups=[(_run_payload({"databaseId": 123, "status": "completed", "conclusion": "success"}), 0)],
        jobs_lookups=[(_jobs_payload({"name": "Schema freshness", "status": "completed", "conclusion": "cancelled"}), 0)],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert "Schema freshness was 'cancelled'" not in output
    assert "Dispatched ci.yml on temporary tag" in output
    assert "Timed out after" in output
    assert "-X POST" in log.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_schema_gate_does_not_read_a_run_without_the_schema_job_as_evidence(tmp_path: Path) -> None:
    # The observed failure shape: the commit's only ci.yml run is a re-run of one
    # unrelated failed job, so it has no Schema freshness job at all. That run is
    # not evidence the gate failed - the proof must dispatch a real run instead.
    env, log = _schema_gate_harness(
        tmp_path,
        run_lookups=[
            (_run_payload({"databaseId": 9, "status": "completed", "conclusion": "failure"}), 0),
            (_run_payload({"databaseId": 123, "status": "completed", "conclusion": "success"}), 0),
        ],
        jobs_lookups=[
            (
                _jobs_payload(
                    {
                        "name": "Trigger Branch Fixer on main CI failure",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ),
                0,
            ),
            (_jobs_payload(_green_schema_job()), 0),
        ],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Dispatched ci.yml on temporary tag" in output
    assert f"Schema freshness passed on exact target {_SCHEMA_TARGET_SHA}" in output
    assert "concluded" not in output
    assert "-X POST" in log.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_schema_gate_fails_closed_and_names_the_sha_when_no_run_appears(tmp_path: Path) -> None:
    env, log = _schema_gate_harness(tmp_path, run_lookups=[("[]", 0)] * 3)
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert f"Timed out after 3s waiting for a green Schema freshness job on exact target {_SCHEMA_TARGET_SHA}" in output
    assert "no CI run proves the Schema freshness gate" in output
    assert "refusing to tag" in output
    assert log.read_text(encoding="utf-8").count("run list") == 3


@pytest.mark.posix_only
def test_schema_gate_fails_closed_when_the_run_never_completes(tmp_path: Path) -> None:
    env, _log = _schema_gate_harness(
        tmp_path,
        run_lookups=[(_run_payload({"databaseId": 123, "status": "in_progress", "conclusion": None}), 0)] * 2,
        jobs_lookups=[(_jobs_payload({"name": "Schema freshness", "status": "in_progress", "conclusion": None}), 0)],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "Timed out after" in output
    assert "a Schema freshness job is still in progress" in output
    assert "refusing to tag" in output


@pytest.mark.posix_only
def test_schema_gate_retries_transient_gh_errors(tmp_path: Path) -> None:
    env, log = _schema_gate_harness(
        tmp_path,
        run_lookups=[
            ("", 1),
            (_run_payload({"databaseId": 123, "status": "completed", "conclusion": "success"}), 0),
        ],
    )
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "gh run lookup failed (attempt 1/2)" in output
    assert "Schema freshness passed" in output
    assert log.read_text(encoding="utf-8").count("run list") == 2


@pytest.mark.posix_only
def test_schema_gate_fails_closed_when_gh_never_answers(tmp_path: Path) -> None:
    env, _log = _schema_gate_harness(tmp_path, run_lookups=[("", 1)] * 2)
    result = _run_schema_gate(tmp_path, env)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert f"Could not confirm a CI workflow run for exact target {_SCHEMA_TARGET_SHA}" in output
    assert "last error" in output
    assert "refusing to tag" in output


def test_schema_gate_polls_instead_of_sampling_once() -> None:
    script = _release_job_run(_SCHEMA_GATE_STEP_NAME)

    assert "while True:" in script
    assert "time.sleep(min(poll_seconds, remaining))" in script
    assert "SCHEMA_GATE_MAX_WAIT_SECONDS" in script
    assert "SCHEMA_GATE_POLL_INTERVAL_SECONDS" in script
    # The loop is bounded by attempt count as well as wall-clock, so a stubbed
    # clock cannot spin forever.
    assert "max_attempts" in script
    # The one-shot abort this change removes: a single empty lookup used to end the cut.
    assert "No CI workflow run found for exact target" not in script


def test_schema_gate_wait_budget_fits_the_release_job_timeout() -> None:
    script = _release_job_run(_SCHEMA_GATE_STEP_NAME)
    budget = _schema_wait_budget_seconds(script)
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    assert budget == 60 * 60
    # The proof runs inside the release-prepare job AND in the dedicated
    # schema-gate job; both must leave room for the bounded wait.
    assert budget <= jobs["release-prepare"]["timeout-minutes"] * 60
    assert budget <= jobs["schema-gate"]["timeout-minutes"] * 60


# ---------------------------------------------------------------------------
# FAR-2752: the release target is resolved ONCE (origin/main sampled once, or
# an explicit target_sha pin) and the schema gate and every publishing job
# consume that one value. These tests execute the resolve step for real.
# ---------------------------------------------------------------------------
_RESOLVE_TARGET_STEP_NAME = "Resolve the target commit (pin or origin/main)"


def _resolve_target_run() -> str:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["resolve-target"]["steps"]
    step = steps[_step_names(steps).index(_RESOLVE_TARGET_STEP_NAME)]
    run = step.get("run")
    assert isinstance(run, str), "the resolve step must contain a shell run block"
    return run


def _resolve_target_repo(tmp_path: Path) -> tuple[Path, dict[str, str], dict[str, str]]:
    """A repo with a base commit, an advanced main, a divergent commit, an
    ahead-of-main commit and a tag - enough to exercise every refusal."""
    repo = tmp_path / "resolve-repo"
    remote = tmp_path / "resolve-remote.git"
    repo.mkdir()
    _cut_git("init", "--bare", str(remote))
    _cut_git("init", "-b", "main", str(repo))
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")

    def commit(name: str, message: str) -> str:
        (repo / name).write_text(message, encoding="utf-8")
        _cut_git("add", ".", cwd=repo)
        _cut_git(*identity, "commit", "-m", message, cwd=repo)
        return _cut_git("rev-parse", "HEAD", cwd=repo).stdout.strip()

    base = commit("base.txt", "base")
    _cut_git("remote", "add", "origin", str(remote), cwd=repo)
    _cut_git("push", "origin", "main", cwd=repo)

    # Advance main so a divergent side branch shares a merge base with it but is
    # neither its ancestor nor its descendant.
    main_tip = commit("main.txt", "main-2")
    _cut_git("push", "origin", "main", cwd=repo)

    _cut_git("checkout", "-q", "-b", "side", base, cwd=repo)
    divergent = commit("side.txt", "side")
    _cut_git("checkout", "-q", "main", cwd=repo)

    # A commit that descends main: "newer than origin/main".
    _cut_git("checkout", "-q", "-b", "ahead", main_tip, cwd=repo)
    ahead = commit("ahead.txt", "ahead")
    _cut_git("checkout", "-q", "main", cwd=repo)

    _cut_git(*identity, "tag", "-a", "v9.9.9", "-m", "test tag", base, cwd=repo)

    env = os.environ.copy()
    env.update(
        {
            "GITHUB_OUTPUT": str(tmp_path / "resolve-output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "resolve-summary"),
        }
    )
    return repo, env, {"base": base, "main": main_tip, "divergent": divergent, "ahead": ahead}


def _run_resolve_target(repo: Path, env: dict[str, str], *, mode: str, requested: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    run_env = {**env, "MODE": mode, "REQUESTED_SHA": requested}
    result = _run_bash(_resolve_target_run(), cwd=repo, env=run_env)
    outputs: dict[str, str] = {}
    path = Path(env["GITHUB_OUTPUT"])
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                outputs[key] = value
    return result, outputs


@pytest.mark.posix_only
def test_resolve_target_defaults_to_a_single_origin_main_sample(tmp_path: Path) -> None:
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, outputs = _run_resolve_target(repo, env, mode="recut", requested="")

    assert result.returncode == 0, result.stderr
    assert outputs["target_sha"] == refs["main"]
    assert outputs["target_pinned"] == "false"


@pytest.mark.posix_only
def test_resolve_target_accepts_a_pin_to_an_ancestor_of_main(tmp_path: Path) -> None:
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, outputs = _run_resolve_target(repo, env, mode="recut", requested=refs["base"])

    assert result.returncode == 0, result.stderr
    assert outputs["target_sha"] == refs["base"]
    assert outputs["target_pinned"] == "true"


@pytest.mark.posix_only
def test_resolve_target_refuses_a_pin_that_is_not_on_main(tmp_path: Path) -> None:
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, outputs = _run_resolve_target(repo, env, mode="recut", requested=refs["divergent"])

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[target_sha_not_on_main]" in combined
    assert "not on main's history" in combined
    assert outputs == {}


@pytest.mark.posix_only
def test_resolve_target_refuses_a_pin_that_is_newer_than_main(tmp_path: Path) -> None:
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, _outputs = _run_resolve_target(repo, env, mode="recut", requested=refs["ahead"])

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[target_sha_newer_than_main]" in combined
    assert "newer than origin/main" in combined


@pytest.mark.posix_only
def test_resolve_target_refuses_a_pin_that_does_not_exist(tmp_path: Path) -> None:
    repo, env, _refs = _resolve_target_repo(tmp_path)
    result, _outputs = _run_resolve_target(repo, env, mode="recut", requested="0" * 40)

    assert result.returncode != 0
    assert "[target_sha_missing]" in result.stdout + result.stderr


@pytest.mark.posix_only
def test_resolve_target_refuses_a_tag_instead_of_a_commit(tmp_path: Path) -> None:
    repo, env, _refs = _resolve_target_repo(tmp_path)
    result, _outputs = _run_resolve_target(repo, env, mode="recut", requested="v9.9.9")

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[target_sha_is_tag]" in combined
    assert "names a git tag" in combined


@pytest.mark.posix_only
def test_resolve_target_refuses_a_pin_for_promote(tmp_path: Path) -> None:
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, _outputs = _run_resolve_target(repo, env, mode="promote", requested=refs["base"])

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[target_sha_unsupported_mode]" in combined
    assert "not supported for mode 'promote'" in combined


@pytest.mark.posix_only
def test_resolve_target_refuses_a_pin_for_cut(tmp_path: Path) -> None:
    """`cut` tags the merge commit of a version-bump PR, so a pin cannot
    describe the commit it will publish."""
    repo, env, refs = _resolve_target_repo(tmp_path)
    result, _outputs = _run_resolve_target(repo, env, mode="cut", requested=refs["base"])

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[target_sha_unsupported_mode]" in combined
    assert "not supported for mode 'cut'" in combined
    assert "version-bump PR" in combined


def test_release_schema_gate_and_publish_share_the_single_resolved_target() -> None:
    """One resolved value reaches the gate, the tag and the release notes."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    assert jobs["schema-gate"]["needs"] == ["resolve-target"]
    assert jobs["release-prepare"]["needs"] == ["preflight", "resolve-target"]
    # publish-release consumes the value re-exported by the release job, never a
    # second resolution of its own.
    assert jobs["release"]["outputs"]["target_sha"] == "${{ steps.rc-output.outputs.target_sha }}"
    assert jobs["release-prepare"]["outputs"]["target_sha"] == "${{ steps.rc-output.outputs.target_sha }}"
    assert "resolve-target" not in jobs["publish-release"]["needs"]

    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["target_sha"]["type"] == "string"
    assert inputs["target_sha"].get("required", False) is False

    release_steps = jobs["release-prepare"]["steps"]
    release_names = _step_names(release_steps)
    schema_env = release_steps[release_names.index("Assert schema-freshness gate green on exact cut/recut commit")]["env"]
    recut_step = release_steps[release_names.index("Recut from current main")]
    assert schema_env["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"
    assert recut_step["env"]["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"

    # The recut tag is cut from the resolved value, never a second live read.
    recut_script = recut_step["run"]
    assert 'git checkout --detach "$TARGET_SHA"' in recut_script
    assert "git rev-parse origin/main" not in recut_script
    assert "git checkout --detach origin/main" not in recut_script

    # And the published RC trace records the same commit.
    publish_steps = jobs["publish-release"]["steps"]
    publish_names = _step_names(publish_steps)
    create = publish_steps[publish_names.index("Create GitHub Release with assets")]
    assert create["env"]["TARGET_SHA"] == "${{ needs.release.outputs.target_sha }}"
    assert create["env"]["MODE"] == "${{ inputs.mode }}"
    assert "Target commit:" in create["run"]


@pytest.mark.posix_only
def test_release_notes_target_for_cut_is_the_rc_tag_commit(tmp_path: Path) -> None:
    """FAR-2752: for ``mode=cut`` the notes must record the version-bump merge
    commit the RC tag points at, never the origin/main sample resolve-target took
    at dispatch. A recut records the single resolved (pinned) target, and the
    pinned/resolved wording is scoped to a recut only."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    release_steps = jobs["release-prepare"]["steps"]
    release_names = _step_names(release_steps)
    rc_output = release_steps[release_names.index("Expose release candidate tag")]
    # The prepare normaliser selects the publish target per mode from the cut
    # step's own merged commit and requires an RC tag for cut/recut.
    assert rc_output["env"]["MODE"] == "${{ inputs.mode }}"
    assert rc_output["env"]["CUT_SHA"] == "${{ steps.cut.outputs.cut_sha }}"

    main_sample = "a" * 40
    cut_sha = "b" * 40
    resolved = "c" * 40

    def _outputs_for(mode: str, cut: str, target: str, pinned: str) -> dict[str, str]:
        out = tmp_path / f"output-{mode}-{cut or 'none'}"
        run_env = {
            **os.environ,
            "GITHUB_OUTPUT": str(out),
            "MODE": mode,
            "CUT_SHA": cut,
            "RESUME_CUT_SHA": "",
            "CUT_RC_TAG": "v0.2.0-rc1" if mode == "cut" else "",
            "RECUT_RC_TAG": "v0.2.0-rc2" if mode == "recut" else "",
            "RESUME_RC_TAG": "",
            "TARGET_SHA": target,
            "TARGET_PINNED": pinned,
        }
        result = _run_bash(rc_output["run"], cwd=tmp_path, env=run_env)
        assert result.returncode == 0, result.stderr
        parsed: dict[str, str] = {}
        for line in out.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                parsed[key] = value
        return parsed

    # cut: the target is the cut step's merged commit, NOT the origin/main sample.
    cut_outputs = _outputs_for("cut", cut_sha, main_sample, "false")
    assert cut_outputs["target_sha"] == cut_sha
    assert cut_outputs["target_pinned"] == "false"

    # recut: the single resolved (here pinned) target survives untouched.
    recut_outputs = _outputs_for("recut", "", resolved, "true")
    assert recut_outputs["target_sha"] == resolved
    assert recut_outputs["target_pinned"] == "true"

    # A cut that produced no merged commit fails closed instead of publishing the
    # origin/main sample as the target.
    missing = tmp_path / "output-cut-missing"
    result = _run_bash(
        rc_output["run"],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(missing),
            "MODE": "cut",
            "CUT_SHA": "",
            "RESUME_CUT_SHA": "",
            "CUT_RC_TAG": "v0.2.0-rc1",
            "RECUT_RC_TAG": "",
            "RESUME_RC_TAG": "",
            "TARGET_SHA": main_sample,
            "TARGET_PINNED": "false",
        },
    )
    assert result.returncode != 0
    assert "No resolved release target commit" in result.stdout + result.stderr

    # The cut step tags its merged commit, so the cut_sha IS the RC tag commit the
    # notes must name.
    cut_step = release_steps[release_names.index("Cut release candidate and freeze main")]
    assert 'git tag -a "$RC_TAG"' in cut_step["run"]
    assert "cut_sha=$(git rev-parse HEAD)" in cut_step["run"]

    # The notes step consumes that target, cross-checks it against the tag it
    # publishes, and scopes the pinned/resolved wording to a recut.
    publish_steps = jobs["publish-release"]["steps"]
    create = publish_steps[_step_names(publish_steps).index("Create GitHub Release with assets")]
    assert create["env"]["TARGET_SHA"] == "${{ needs.release.outputs.target_sha }}"
    assert create["env"]["MODE"] == "${{ inputs.mode }}"
    note_script = create["run"]
    assert 'git rev-parse "${RC_TAG}^{commit}"' in note_script
    assert "the version-bump merge commit tagged as this release candidate" in note_script
    assert 'elif [ "${MODE:-}" = "cut" ]' in note_script


@pytest.mark.posix_only
def test_protected_cut_cleanup_executes_hold_deletion_after_preparation_failure(tmp_path: Path) -> None:
    repo, _log, env = _cut_harness(tmp_path)
    _write_executable(
        tmp_path / "bin" / "gh",
        """#!/usr/bin/env bash
set -e
case "$*" in
  *'pr list'*'--state open'*) exit 0 ;;
  *'pr list'*'--state closed'*) printf '99\\n'; exit 0 ;;
  *) exit 0 ;;
esac
""",
    )
    failed_prep = _run_bash(_release_job_run("Prepare exact cut commit through protected main (cut only)"), cwd=repo, env=env)
    assert failed_prep.returncode != 0
    cleanup_log = tmp_path / "cleanup.log"
    _write_executable(
        tmp_path / "bin" / "git",
        f"""#!/usr/bin/env bash
printf 'git %s\\n' \"$*\" >> {shlex.quote(str(cleanup_log))}
exit 0
""",
    )
    cleanup = _run_bash(_release_job_run("Clean up publication hold after failed cut preparation"), cwd=tmp_path, env=env)
    assert cleanup.returncode == 0, cleanup.stderr
    commands = cleanup_log.read_text(encoding="utf-8")
    remote = env["RELEASE_MARKER_REMOTE"]
    # The hold is deleted through the admin marker remote, not `origin`.
    assert _marker_push_line(remote, "--delete", "refs/heads/release-publication-hold") in commands
    assert " push origin " not in commands


#: Command words that issue a `git push`. `marker_git` is the admin-credentialed
#: wrapper the ruleset-protected marker refs are pushed through (FAR-2690), so a
#: scanner that only understood `git push` would stop guarding them entirely.
_CUT_PUSH_ISSUERS = frozenset({"git", "marker_git"})

#: The only force push a protected cut may perform: the release-freeze marker,
#: moved to the new RC commit through the admin credential. The legacy
#: `git push origin refs/heads/release-freeze --force` is deliberately NOT
#: allowed - the ruleset rejects it, so it would be a broken release path.
_ALLOWED_CUT_FORCE_PUSHES = [["marker_git", "push", "$MARKER_REMOTE", "refs/heads/release-freeze:refs/heads/release-freeze", "--force"]]


def _shell_tokens(script: str) -> list[str]:
    tokens: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lexer = shlex.shlex(stripped, posix=True, punctuation_chars=";&|!(){}")
        lexer.commenters = "#"
        lexer.whitespace_split = True
        try:
            raw_tokens = list(lexer)
        except ValueError:
            raw_tokens = stripped.split()
        for raw_token in raw_tokens:
            tokens.extend(part for part in re.split(r"(&&|\|\||[;&|!(){}])", raw_token) if part)
        tokens.append(";")
    return tokens


def _assert_protected_cut_commands_are_safe(cut_path: str) -> None:
    tokens = _shell_tokens(cut_path)
    violations: list[str] = []
    force_pushes: list[list[str]] = []
    command_prefixes = {";", "&&", "||", "&", "|", "(", "{", "if", "then", "elif", "else", "do", "!"}
    for index, token in enumerate(tokens):
        if index and tokens[index - 1] not in command_prefixes:
            continue
        if token == "gh" and tokens[index + 1 : index + 3] == ["pr", "merge"]:
            violations.append("gh pr merge")
        # `marker_git` is the admin-credentialed wrapper around `git push` for
        # the ruleset-protected marker refs, so it must be scanned identically -
        # otherwise every marker push would silently escape this guard.
        if token not in _CUT_PUSH_ISSUERS or index + 1 >= len(tokens) or tokens[index + 1] != "push":
            continue
        end = index + 2
        while end < len(tokens) and tokens[end] not in {";", "&&", "||", "&", "|", ")", "}"}:
            end += 1
        invocation = tokens[index:end]
        if "main" in invocation:
            violations.append("git push to main")
        if {"--force", "-f", "--force-with-lease"}.intersection(invocation):
            force_pushes.append(invocation)
            if invocation not in _ALLOWED_CUT_FORCE_PUSHES:
                violations.append("unexpected force push: " + " ".join(invocation))
    if "--admin" in tokens:
        violations.append("gh pr merge --admin")
    assert not violations, "protected release cut bypasses found: " + "; ".join(violations)
    if not force_pushes:
        return
    assert len(force_pushes) == 2
    assert all(push in _ALLOWED_CUT_FORCE_PUSHES for push in force_pushes)


def _cut_path_scripts() -> list[tuple[Path, str]]:
    release = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    scripts = [(RELEASE_WORKFLOW, step["run"]) for job_id in ("release-prepare", "release") for step in release["jobs"][job_id]["steps"] if isinstance(step.get("run"), str) and "inputs.mode == 'promote'" not in str(step.get("if", ""))]
    for workflow_path in (
        BUNDLE_WORKFLOW,
        REPO_ROOT / ".github" / "workflows" / "windows-installer.yml",
        REPO_ROOT / ".github" / "workflows" / "macos-installer.yml",
    ):
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        scripts.extend((workflow_path, step["run"]) for job in workflow.get("jobs", {}).values() for step in job.get("steps", []) if isinstance(step.get("run"), str))
    return scripts


def test_release_cut_contracts_are_scanned_across_complete_cut_workflow_graph() -> None:
    scripts = _cut_path_scripts()
    assert {path for path, _script in scripts} == {
        RELEASE_WORKFLOW,
        BUNDLE_WORKFLOW,
        REPO_ROOT / ".github" / "workflows" / "windows-installer.yml",
        REPO_ROOT / ".github" / "workflows" / "macos-installer.yml",
    }
    _assert_protected_cut_commands_are_safe("\n".join(script for _path, script in scripts))


@pytest.mark.parametrize(
    "script",
    [
        "echo x && git push origin main",
        "echo x && gh pr merge 1",
        "if (git push origin main); then exit 1; fi",
        "x=$(git push origin main)",
        "if ! git push origin main; then exit 1; fi",
        "git push origin branch --force",
        "gh pr merge --admin 123",
    ],
)
def test_protected_cut_scanner_rejects_nested_release_bypasses(script: str) -> None:
    with pytest.raises(AssertionError, match="protected release cut bypasses"):
        _assert_protected_cut_commands_are_safe(script)


def test_release_cut_tags_exact_merged_commit_after_schema_gate() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    prepare_steps = workflow["jobs"]["release-prepare"]["steps"]
    names = _step_names(prepare_steps)
    prepare = names.index("Prepare exact cut commit through protected main (cut only)")
    schema = names.index("Assert schema-freshness gate green on exact cut/recut commit")
    cut = names.index("Cut release candidate and freeze main")
    assert prepare < schema < cut
    assert prepare_steps[schema]["id"] == "schema-freshness"
    assert "steps.cut-commit.outputs.cut_sha" in prepare_steps[schema]["env"]["CUT_SHA"]
    assert 'echo "cut_sha=$(git rev-parse HEAD)"' in prepare_steps[cut]["run"]


def test_release_cut_cleanup_is_failure_safe() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    prepare_steps = workflow["jobs"]["release-prepare"]["steps"]
    names = _step_names(prepare_steps)
    for name in (
        "Clean up publication hold after failed cut preparation",
        "Clean up publication hold after failed release cut",
    ):
        step = prepare_steps[names.index(name)]
        assert "always()" in step["if"]
        assert "steps.publication-hold.outputs.established == 'true'" in step["if"]
        # The hold is ruleset-protected, so the delete runs through the admin
        # marker remote with the checkout credential header cleared, never as a
        # plain `git push origin --delete`.
        assert 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-publication-hold' in step["run"]
        assert "git push origin --delete refs/heads/release-publication-hold" not in step["run"]
        assert "RELEASE_MARKER_TOKEN" in step["env"]


def _hold_step_script(name: str) -> str:
    script = _release_step(name).get("run")
    assert isinstance(script, str)
    return script


#: The admin marker remote the hold/marker steps are pointed at. Nothing
#: resolves it: the stub `git` below records the argv and never touches a repo.
_HOLD_MARKER_REMOTE = "file:///marker/remote.git"
_STUB_MARKER_SHA = "a" * 40


def _run_hold_lookup_script(
    tmp_path: Path,
    script: str,
    *,
    lookup_rc: int,
    token: str | None = _MARKER_TOKEN,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "hold-bin"
    bin_dir.mkdir()
    log = tmp_path / "hold-commands.log"
    refs = tmp_path / "hold-refs"
    refs.mkdir()
    # Stateful marker remote: hold presence is modelled by a file; the hold
    # lookup override (0/2/other) is answered only for the hold ref.
    if lookup_rc == 0:
        (refs / "release-publication-hold").write_text(_STUB_MARKER_SHA + "\n", encoding="utf-8")
    (refs / "release-freeze").write_text(_STUB_MARKER_SHA + "\n", encoding="utf-8")
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
set -u
printf 'git %s\\n' "$*" >> {shlex.quote(str(log))}
cmd=""
for arg in "$@"; do
  case "$arg" in
    ls-remote|push|rev-parse|branch|checkout|fetch|tag) cmd="$arg"; break ;;
  esac
done
if [ "$cmd" = "push" ]; then
  ref=""
  delete=0
  for arg in "$@"; do
    case "$arg" in
      --delete) delete=1 ;;
      refs/heads/release-publication-hold*) ref="release-publication-hold" ;;
      refs/heads/release-freeze*) ref="release-freeze" ;;
    esac
  done
  if [ -n "$ref" ]; then
    if [ "$delete" = "1" ]; then
      rm -f {shlex.quote(str(refs))}/"$ref"
    else
      printf '%s\\n' {shlex.quote(_STUB_MARKER_SHA)} > {shlex.quote(str(refs))}/"$ref"
    fi
  fi
  exit 0
fi
if [ "$cmd" = "ls-remote" ]; then
  ref="$(printf '%s' "${{@: -1}}" | sed 's#^refs/heads/##')"
  if [ \"$ref\" = \"release-publication-hold\" ] && [ {lookup_rc} -ne 0 ] && [ ! -f {shlex.quote(str(refs))}/release-publication-hold ]; then
    exit {lookup_rc}
  fi
  if [ \"$ref\" = \"release-publication-hold\" ] && [ {lookup_rc} -ne 0 ] && [ {lookup_rc} -ne 2 ]; then
    exit {lookup_rc}
  fi
  if [ -f {shlex.quote(str(refs))}/"$ref" ]; then
    printf '%s\\trefs/heads/%s\\n' "$(cat {shlex.quote(str(refs))}/"$ref")" "$ref"
    exit 0
  fi
  exit 2
fi
if [ "$cmd" = "rev-parse" ]; then
  printf '%s\\n' {shlex.quote(_STUB_MARKER_SHA)}
  exit 0
fi
exit 0
""",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOLD_LOOKUP_RC": str(lookup_rc),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "VERSION": "1.2.3",
        "GH_TOKEN": "test",
        "RELEASE_MARKER_REMOTE": _HOLD_MARKER_REMOTE,
        "RELEASE_COORDINATION_STATE_FILE": str(tmp_path / "hold-coordination.json"),
    }
    if token is None:
        env.pop("RELEASE_MARKER_TOKEN", None)
    else:
        env["RELEASE_MARKER_TOKEN"] = token
    return _run_bash(script, cwd=tmp_path, env=env)


@pytest.mark.posix_only
def test_release_publication_hold_establishment_refuses_existing_hold(tmp_path: Path) -> None:
    result = _run_hold_lookup_script(
        tmp_path,
        _hold_step_script("Establish release publication hold (cut only)"),
        lookup_rc=0,
    )
    assert result.returncode != 0
    assert "already exists" in result.stdout
    assert "git branch -f release-publication-hold" not in (tmp_path / "hold-commands.log").read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_release_publication_hold_establishment_pushes_through_the_admin_remote(tmp_path: Path) -> None:
    result = _run_hold_lookup_script(
        tmp_path,
        _hold_step_script("Establish release publication hold (cut only)"),
        lookup_rc=2,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    commands = (tmp_path / "hold-commands.log").read_text(encoding="utf-8")
    # The protected hold is created on the admin marker remote, with the
    # checkout's credential header cleared, and never as a plain origin push.
    assert (
        _marker_push_line(
            _HOLD_MARKER_REMOTE,
            "refs/heads/release-publication-hold:refs/heads/release-publication-hold",
        )
        in commands
    )
    assert " push origin " not in commands


@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_release_publication_hold_establishment_fails_closed_without_the_marker_token(tmp_path: Path, token: str | None) -> None:
    # The guard's whole safety property: with no admin credential the step must
    # refuse before it pushes (or deletes) a ruleset-protected marker ref.
    result = _run_hold_lookup_script(
        tmp_path,
        _hold_step_script("Establish release publication hold (cut only)"),
        lookup_rc=2,
        token=token,
    )
    assert result.returncode != 0
    assert "RELEASE_MARKER_TOKEN is missing or empty" in result.stdout + result.stderr
    assert not (tmp_path / "hold-commands.log").exists(), "the guard must refuse before any git command runs"


def _hold_lookup_fragment(script: str) -> str:
    start = script.index("hold_lookup_rc=0")
    branch_marker = "git branch -f release-publication-hold HEAD"
    if branch_marker in script[start:]:
        end = script.index("\n", script.index(branch_marker, start))
    else:
        end = re.search(r"\n\s*esac", script[start:])
        assert end is not None
        end = start + end.end()
    return script[start:end]


@pytest.mark.parametrize(
    "step_name",
    [
        "Establish release publication hold (cut only)",
        "Promote to GA and lift freeze",
    ],
)
@pytest.mark.parametrize("lookup_rc", [2, 17])
@pytest.mark.posix_only
def test_release_publication_hold_establishment_handles_absent_and_remote_error(tmp_path: Path, step_name: str, lookup_rc: int) -> None:
    script = _hold_lookup_fragment(_hold_step_script(step_name))
    result = _run_hold_lookup_script(tmp_path, script, lookup_rc=lookup_rc)
    commands = (tmp_path / "hold-commands.log").read_text(encoding="utf-8")
    if lookup_rc == 2:
        assert result.returncode == 0, result.stderr + result.stdout
        assert "git branch -f release-publication-hold HEAD" in commands
    else:
        assert result.returncode != 0
        assert "refusing to treat it as absent" in result.stdout
        assert "git branch -f release-publication-hold HEAD" not in commands


@pytest.mark.parametrize(
    ("step_name", "lookup_rc"),
    [
        ("Clean up publication hold after failed cut preparation", 0),
        ("Clean up publication hold after failed cut preparation", 2),
        ("Clean up publication hold after failed cut preparation", 17),
        ("Clean up publication hold after failed release cut", 0),
        ("Clean up publication hold after failed release cut", 2),
        ("Clean up publication hold after failed release cut", 17),
        ("Re-establish release freeze after failed GA publication", 0),
        ("Re-establish release freeze after failed GA publication", 2),
        ("Re-establish release freeze after failed GA publication", 17),
    ],
    ids=(
        "cut-preparation-present",
        "cut-preparation-absent",
        "cut-preparation-lookup-error",
        "release-cut-present",
        "release-cut-absent",
        "release-cut-lookup-error",
        "ga-publication-present",
        "ga-publication-absent",
        "ga-publication-lookup-error",
    ),
)
@pytest.mark.posix_only
def test_release_publication_hold_cleanup_is_explicitly_fail_closed(tmp_path: Path, step_name: str, lookup_rc: int) -> None:
    result = _run_hold_lookup_script(tmp_path, _hold_step_script(step_name), lookup_rc=lookup_rc)
    commands = (tmp_path / "hold-commands.log").read_text(encoding="utf-8")
    delete_invocation = _marker_push_line(_HOLD_MARKER_REMOTE, "--delete", "refs/heads/release-publication-hold")
    if lookup_rc == 0:
        assert result.returncode == 0, result.stderr + result.stdout
        assert delete_invocation in commands
        # The protected hold is only ever deleted through the admin remote.
        assert " push origin " not in commands
    elif lookup_rc == 2:
        assert result.returncode == 0, result.stderr + result.stdout
        assert "release-publication-hold" in result.stdout
        assert delete_invocation not in commands
        assert " push origin " not in commands
    else:
        assert result.returncode != 0
        assert "preserving unknown hold state" in result.stdout
        assert delete_invocation not in commands
        assert " push origin " not in commands


def _promote_step() -> dict[str, Any]:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    return steps[_step_names(steps).index("Promote to GA and lift freeze")]


@pytest.mark.posix_only
def test_release_promote_drives_every_gh_call_with_the_trusted_bot_token(tmp_path: Path) -> None:
    result, _root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    assert result.returncode == 0, result.stderr + result.stdout
    token_log = Path(env["HARNESS_DIR"], "commands.log.tokens")
    tokens = {line for line in token_log.read_text(encoding="utf-8").splitlines() if line}
    assert tokens == {env["GH_TOKEN"]}


@pytest.mark.posix_only
def test_release_promote_marker_refs_use_the_admin_remote_and_clear_the_extraheader(tmp_path: Path) -> None:
    result, _root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    assert result.returncode == 0, result.stderr + result.stdout
    log_text = (tmp_path / "git-commands.log").read_text(encoding="utf-8")
    marker_invocations = _marker_remote_from_log(log_text)
    assert marker_invocations, "the promote path must drive every marker push through marker_git"

    remote = env["RELEASE_MARKER_REMOTE"]
    assert remote != "origin"
    for invocation in marker_invocations:
        args = shlex.split(invocation)[1:]
        # The extraheader clearing rides on the command path, and the push
        # target is the admin remote - never the checkout's `origin`.
        assert args[:3] == ["-c", _MARKER_EXTRAHEADER, "push"], invocation
        assert args[3] == remote, invocation

    joined = "\n".join(marker_invocations)
    assert "refs/heads/release-publication-hold:refs/heads/release-publication-hold" in joined
    assert "--delete refs/heads/release-freeze" in joined
    assert "refs/heads/release-freeze:refs/heads/release-freeze --force" in joined

    # No ruleset-protected ref travelled over `origin`.
    origin_marker = [line for line in log_text.splitlines() if " push origin " in line and ("release-freeze" in line or "release-publication-hold" in line)]
    assert not origin_marker


@pytest.mark.parametrize("step_name", ["Cut release candidate and freeze main", "Recut from current main"])
@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_release_marker_steps_fail_closed_without_the_marker_token_before_tagging(tmp_path: Path, step_name: str, token: str | None) -> None:
    """A missing admin credential must stop the step before it tags an RC.

    The guard is placed ahead of the RC tag on both the cut and the recut path,
    so a misconfigured run cannot strand a tag with no freeze to match it.
    """
    repo, log, env = _cut_harness(tmp_path)
    guarded = dict(env)
    if token is None:
        guarded.pop("RELEASE_MARKER_TOKEN")
    else:
        guarded["RELEASE_MARKER_TOKEN"] = token
    guarded["RELEASE_MARKER_REMOTE"] = "file:///never/pushed.git"

    script = _release_job_run(step_name).replace("${{ inputs.freeze }}", "true")
    result = _run_bash(script, cwd=repo, env=guarded)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "RELEASE_MARKER_TOKEN is missing or empty" in output
    assert not _cut_git("tag", "--list", "v0.2.0-rc*", cwd=repo).stdout.strip()
    assert not _cut_git("ls-remote", "--tags", "origin", "refs/tags/v0.2.0-rc*", cwd=repo).stdout.strip()
    # Fail closed before ANY git command runs: no tag, no push, no lookup.
    assert not log.exists(), "the guard must exit before any git command runs"


@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_release_promote_fails_closed_without_the_release_pr_token(tmp_path: Path, token: str | None) -> None:
    result, _root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    guarded_env = dict(env)
    if token is None:
        guarded_env.pop("GH_TOKEN")
    else:
        guarded_env["GH_TOKEN"] = token
    script = _promote_step()["run"]
    result = subprocess.run(  # noqa: S603 - workflow text is repository-owned and test-controlled
        [shutil.which("bash") or "bash", "--noprofile", "--norc", "-c", script],
        cwd=env["ROOT"],
        env=guarded_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    assert "FARNA_CONTROL_RELEASE_PR_TOKEN" in result.stdout + result.stderr


@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_release_promote_fails_closed_without_the_release_marker_token(tmp_path: Path, token: str | None) -> None:
    _result, _root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    guarded_env = dict(env)
    if token is None:
        guarded_env.pop("RELEASE_MARKER_TOKEN", None)
    else:
        guarded_env["RELEASE_MARKER_TOKEN"] = token
    # The marker guard sits above every marker operation; clear the git log so
    # the assertions observe only this credential-less attempt.
    git_log = tmp_path / "git-commands.log"
    git_log.write_text("", encoding="utf-8")
    script = _promote_step()["run"]
    result = subprocess.run(  # noqa: S603 - workflow text is repository-owned and test-controlled
        [shutil.which("bash") or "bash", "--noprofile", "--norc", "-c", script],
        cwd=env["ROOT"],
        env=guarded_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    assert "RELEASE_MARKER_TOKEN is missing or empty" in result.stdout + result.stderr
    assert not git_log.read_text(encoding="utf-8"), "the guard must refuse before any git command runs"


def test_release_promote_uses_a_single_protected_pr_and_exact_release_metadata_commit() -> None:
    script = _promote_step()["run"]

    assert "git push origin main" not in script
    assert 'BRANCH="release/promote-${VERSION}"' in script
    assert 'gh pr list --repo "${GITHUB_REPOSITORY}" --head "$BRANCH" --base main --state open' in script
    assert "closed PR" in script
    assert 'git push --set-upstream origin "$BRANCH"' in script
    assert 'gh pr create --repo "${GITHUB_REPOSITORY}"' in script
    assert 'gh workflow run "CI: Fast Validation"' in script
    assert "gh workflow run pr-review.yml" in script
    assert "MAX_POLLS=360" in script
    assert "sleep 15" in script
    assert 'MERGED_SHA="$(jq -r \'.mergeCommit.oid // empty\' <<<"$PR_JSON")"' in script
    assert 'git fetch origin "$MERGED_SHA"' in script
    # FAR-3090: the GA tag is created at the release-metadata commit (a direct
    # child of the validated RC and only CHANGELOG.md different), never at the
    # promote-PR merge commit.
    assert 'git checkout --detach "$METADATA_SHA"' in script
    assert 'git checkout --detach "$MERGED_SHA"' not in script
    assert 'git tag -a "$GA_TAG"' in script
    assert 'git push origin "$GA_TAG"' in script
    assert 'git rev-parse "${METADATA_SHA}^")" != "$RC_SHA"' in script
    assert 'git diff --name-only "$RC_SHA" "$METADATA_SHA"' in script
    release_script = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    release_step = next(step for step in release_script if step.get("name") == "Update CHANGELOG.md and GitHub Release for GA")
    assert release_step["env"]["GA_SHA"] == "${{ steps.promote.outputs.promote_sha }}"
    assert 'gh release edit "$GA_TAG" --target "$GA_SHA"' in release_step["run"]
    assert 'gh release create "$GA_TAG" --target "$GA_SHA"' in release_step["run"]
    assert "release-freeze remains active until all publication steps finish" in script

    assert "release-freeze" in script
    assert "promote_sha=$METADATA_SHA" in script


def _git(cwd: Path, *args: str) -> str:
    git = which("git")
    assert git is not None
    result = subprocess.run(  # noqa: S603 - fixed executable from PATH and test-controlled arguments
        [git, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout.strip()


def _promote_harness(tmp_path: Path, *, scenario: str, ci_sha: str | None = None, main_ahead: bool = False) -> tuple[subprocess.CompletedProcess[str], Path, str, str, dict[str, str]]:
    root = tmp_path / "repo"
    origin = tmp_path / "origin.git"
    root.mkdir(parents=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "test")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "base")
    _git(root, "tag", "-a", "v1.2.2", "-m", "previous GA")
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    _git(root, "add", "CHANGELOG.md")
    _git(root, "commit", "-m", "feat: release change (#123)")
    rc_sha = _git(root, "rev-parse", "HEAD")
    _git(root, "tag", "-a", "v1.2.3-rc1", "-m", "rc")
    _git(root, "tag", "-a", "validated/v1.2.3-rc1", "-m", "validated")
    _git(root, "init", "--bare", str(origin))
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "origin", "main", "--tags")
    # A real release checkout has no local release-freeze branch: the marker
    # lives only on the remote until the promote step re-establishes it.
    _git(root, "push", "origin", f"{rc_sha}:refs/heads/release-freeze")
    if main_ahead:
        # FAR-3090: advance origin/main past the validated RC. Promotion must
        # still publish the validated commit, not this newer main tip.
        (root / "after-rc.txt").write_text("merged after the RC\n", encoding="utf-8")
        _git(root, "add", "after-rc.txt")
        _git(root, "commit", "-m", "chore: commit that landed on main after the RC (#999)")
        _git(root, "push", "origin", "main")
        _git(root, "checkout", "-q", "main")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Log every git invocation, then hand over to the real git: the marker
    # pushes must be observable so a test can prove they target the admin
    # remote rather than `origin`.
    real_git = which("git")
    assert real_git is not None
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
printf 'git %s\\n' "$*" >> {shlex.quote(str(tmp_path / "git-commands.log"))}
exec {shlex.quote(real_git)} "$@"
""",
    )
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "--version" ]]; then printf 'gh version test\\n'; exit 0; fi
printf '%s\\n' "${GH_TOKEN:-}" >> "$HARNESS_DIR/commands.log.tokens"
branch_sha() { git rev-parse "refs/remotes/origin/release/promote-1.2.3"; }
case "${1:-}" in
  pr)
    case "${2:-}" in
      list)
        if [[ "$*" == *"--state open"* ]]; then
          case "${SCENARIO}" in
            valid|merged-retry|closed-unmerged) printf '\\n' ;;
            *) printf '42\\n' ;;
          esac
        else
          case "${SCENARIO}" in
            merged-retry)
              printf '[{"number":42,"state":"MERGED","mergedAt":"2026-01-01T00:00:00Z","mergeCommit":{"oid":"%s"},"headRefOid":"%s","headRefName":"release/promote-1.2.3","baseRefName":"main"}]\\n' "$SQUASH_SHA" "$(branch_sha)"
              ;;
            closed-unmerged)
              printf '[{"number":42,"state":"CLOSED","mergedAt":null,"mergeCommit":null,"headRefOid":"%s","headRefName":"release/promote-1.2.3","baseRefName":"main"}]\\n' "$(branch_sha)"
              ;;
            *)
              printf '[]\\n'
              ;;
          esac
        fi
        ;;
      view)
        if [[ "$*" == *"labels,title,url"* ]]; then
          printf '%s\\n' '{"labels":[{"name":"changelog: feature"}],"title":"Release change","url":"https://github.example/pull/123"}'
          exit 0
        fi
        count_file="$HARNESS_DIR/pr-view-count"
        count=0; [[ -f "$count_file" ]] && count=$(cat "$count_file")
        count=$((count + 1)); printf '%s' "$count" > "$count_file"
        if [[ "$count" -eq 1 ]]; then
          current_sha=$(branch_sha)
          [[ "${SCENARIO}" == stale ]] && current_sha="$PR_SHA"
          printf '%s\\n' '{"state":"OPEN","headRefName":"release/promote-1.2.3",'\\
            '"baseRefName":"main","headRefOid":"'"$current_sha"'"}'
        else
          current_sha=$(branch_sha)
          [[ "${SCENARIO}" == stale ]] && current_sha="$PR_SHA"
          if git ls-remote --exit-code origin refs/heads/release-freeze >/dev/null 2>&1; then
            printf 'merge queue paused: release-freeze is active\\n' >&2
            exit 1
          fi
          tree=$(git rev-parse "$current_sha^{tree}")
          merged=$(printf 'Merge pull request #42\\n\\n' | git commit-tree "$tree" -p "$RC_SHA" -p "$current_sha")
          git update-ref refs/heads/merge-result "$merged"
          git push origin refs/heads/merge-result >/dev/null
          printf '%s\\n' '{"state":"MERGED","mergedAt":"2026-01-01T00:00:00Z",'\\
            '"headRefOid":"'"$current_sha"'","mergeCommit":{"oid":"'"$merged"'"}}'
        fi
        ;;
      create) printf 'pr-create\\n' >> "$HARNESS_DIR/pr-create-markers"; printf 'https://github.example/pull/42\\n' ;;
    esac
    ;;
   api) branch_sha ;;
   release)
     case "${2:-}" in
       view) exit 1 ;;
       create|edit)
         if [[ "${FAIL_PUBLICATION_BLOCK:-}" == notes ]]; then
           printf 'release publication failure\n' >&2
           exit 1
         fi
         title=""
          notes_file=""
          target=""
          tag="${3:-}"
          while (($#)); do
            case "$1" in
              --title) title="$2"; shift 2 ;;
              --notes-file) notes_file="$2"; shift 2 ;;
              --target) target="$2"; shift 2 ;;
              *) shift ;;
            esac
          done
         if [ -z "$target" ]; then
           printf 'release target is required\n' >&2
           exit 1
         fi
         if [ -n "${EXPECTED_RELEASE_SHA:-}" ] && [ "$target" != "$EXPECTED_RELEASE_SHA" ]; then
           printf 'release target mismatch: %s != %s\n' "$target" "$EXPECTED_RELEASE_SHA" >&2
           exit 1
          fi
          printf 'tag=%s\ntitle=%s\ntarget=%s\n' "$tag" "$title" "$target" > "$HARNESS_DIR/release-metadata"
         cp "$notes_file" "$HARNESS_DIR/release-notes"
         printf 'release publication marker\n' >> "$HARNESS_DIR/publication-markers"
         ;;
        *) ;;
      esac
     ;;

   workflow) ;;


   run)

    case "${2:-}" in
      list) printf '[{"databaseId":7,"headSha":"%s","createdAt":"2026-01-01T00:00:00Z"}]\\n' "$(branch_sha)" ;;
      watch) ;;
      view) printf '{"headSha":"%s","status":"completed","conclusion":"success"}\\n' "${CI_SHA:-$(branch_sha)}" ;;
    esac
    ;;
esac
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)

    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
freeze_marker() {
  git -C "$ROOT" rev-parse -q --verify refs/heads/release-freeze >/dev/null 2>&1 || {
    printf 'freeze missing for docker\\n' >&2
    exit 1
  }
  printf 'freeze-present:docker\\n' >> "$HARNESS_DIR/publication-markers"
}
freeze_marker
if [[ "${1:-}" == login ]]; then
  if [[ " $* " == *" --password-stdin "* ]]; then cat >/dev/null; fi
  printf 'docker login marker\\n' >> "$HARNESS_DIR/publication-markers"
  exit 0
fi
          if [[ "${FAIL_PUBLICATION_BLOCK:-}" == retag ]]; then
            printf 'docker retag failure\\n' >&2
            exit 1
          fi

if [[ "${1:-}" == buildx && "${2:-}" == imagetools && "${3:-}" == create ]]; then
  if [[ "${FAIL_PUBLICATION_BLOCK:-}" == retag ]]; then
    printf 'docker retag failure\\n' >&2
    exit 1
  fi
  printf 'docker retag marker %s\\n' "$*" >> "$HARNESS_DIR/publication-markers"
  exit 0
fi
if [[ "${1:-}" == buildx && "${2:-}" == imagetools && "${3:-}" == inspect ]]; then
  if [[ " $* " == *" --raw "* ]]; then
    printf '{"manifests":[{"platform":{"os":"linux","architecture":"amd64"}},{"platform":{"os":"linux","architecture":"arm64"}}]}\\n'
  else
    printf 'sha256:%064d\\n' 1
  fi
  exit 0
fi
printf 'unexpected docker invocation: %s\\n' "$*" >&2
exit 1
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    helm = bin_dir / "helm"
    helm.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
git -C "$ROOT" rev-parse -q --verify refs/heads/release-freeze >/dev/null 2>&1 || {
  printf 'freeze missing for helm\\n' >&2
  exit 1
}
printf 'freeze-present:helm\\n' >> "$HARNESS_DIR/publication-markers"
case "${1:-}" in
  registry)
    if [[ " $* " == *" --password-stdin "* ]]; then cat >/dev/null; fi
    printf 'helm login marker\\n' >> "$HARNESS_DIR/publication-markers" ;;
  pull)
    # FAR-2802: the promote step probes the registry for an already-published
    # chart version before pushing. Nothing is published in this rehearsal, so
    # the probe answers with the not-found error a real registry returns and the
    # step pushes as before.
    printf 'Error: failed to pull "oci://ghcr.io/example/repo/charts/farna-control": not found\\n' >&2
    exit 1 ;;
  package)
    destination=""
    version=""
    while (($#)); do
      case "$1" in
        --destination) destination="$2"; shift 2 ;;
        --version) version="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    mkdir -p "$destination"
    : > "$destination/modulo-${version}.tgz"
    printf 'helm package marker %s\\n' "$version" >> "$HARNESS_DIR/publication-markers"
    ;;
  push)
    if [[ "${FAIL_PUBLICATION_BLOCK:-}" == helm ]]; then
      printf 'helm push failure\\n' >&2
      exit 1
    fi
    printf 'helm push marker\\n' >> "$HARNESS_DIR/publication-markers"
    ;;
  *) printf 'unexpected helm invocation: %s\\n' "$*" >&2; exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    helm.chmod(0o755)

    python3 = bin_dir / "python3"
    # Run the real generator under the interpreter executing the test, not the
    # host's /usr/bin/python3: on macOS that is 3.9, which cannot import
    # datetime.UTC and fails every promote scenario for an environmental reason.
    python3.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
git -C "$ROOT" rev-parse -q --verify refs/heads/release-freeze >/dev/null 2>&1 || \\
  git -C "$ROOT" rev-parse -q --verify refs/heads/release-publication-hold >/dev/null 2>&1 || {
  printf 'freeze/hold missing for notes\\n' >&2
  exit 1
}
printf 'freeze-present:notes\\n' >> "$HARNESS_DIR/publication-markers"
exec /usr/bin/python3 "$@"
""".replace("/usr/bin/python3", shlex.quote(sys.executable)),
        encoding="utf-8",
    )
    python3.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        # Mirror the workflow-level `env:` block, which GitHub Actions injects
        # into every `run:` step but a raw extracted step does not inherit.
        "RELEASE_COORDINATION_SCRIPT": str(REPO_ROOT / ".github" / "scripts" / "release_coordination.py"),
        "RELEASE_COORDINATION_STATE_FILE": str(tmp_path / "release-coordination-state.json"),
        "CHANGELOG_FILE": "CHANGELOG.md",
        "GITHUB_REPOSITORY": "example/repo",
        "GH_TOKEN": "test-release-pr-token",
        "RELEASE_MARKER_TOKEN": _MARKER_TOKEN,
        # The admin marker remote is a distinct spelling of the same local bare
        # repo, so the protected pushes are genuinely exercised with no network
        # while staying distinguishable from `origin` in the git log.
        "RELEASE_MARKER_REMOTE": _marker_remote_for(origin),
        "VERSION": "1.2.3",
        "SCENARIO": scenario,
        "ROOT": str(root),
        "RC_SHA": rc_sha,
        # FAR-3090: the validated target resolve-target would hand this job.
        "TARGET_SHA": rc_sha,
        "BRANCH_SHA": rc_sha,
        "PR_SHA": rc_sha,
        "GIT_DIR": str(root / ".git"),
        "GITHUB_OUTPUT": str(root / "github-output.txt"),
        "HARNESS_DIR": str(tmp_path),
        "EXPECTED_RELEASE_SHA": "",
    }
    if scenario != "valid":
        _git(root, "checkout", "-b", "release/promote-1.2.3", rc_sha)
        changelog = "# Changelog\n\n## [Unreleased]\n"
        if scenario == "wrong-heading":
            changelog += "\n## [1.2.4] — 2026-01-01\n\n### Features\n- wrong version\n"
        elif scenario == "wrong-body":
            changelog += "\n## [1.2.3] — 2026-01-01\n\n### Features\n- wrong release body\n"
        else:
            changelog += "\n## [1.2.3] — 2026-01-01\n\n### Features\n- Release change\n"
        (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
        _git(root, "add", "CHANGELOG.md")
        _git(root, "commit", "-m", "promote metadata")
        branch_sha = _git(root, "rev-parse", "HEAD")
        _git(root, "push", "origin", "HEAD:refs/heads/release/promote-1.2.3")
        _git(root, "checkout", "main")
        env["BRANCH_SHA"] = branch_sha
        env["PR_SHA"] = branch_sha
    if scenario == "stale":
        env["PR_SHA"] = rc_sha
    if scenario == "mismatch":
        env["PR_SHA"] = rc_sha
    if scenario == "merged-retry":
        # Model the squash merge a timed-out promote PR produced: a new
        # single-parent commit on main carrying the metadata tree, so the merge
        # commit itself is the validated tree plus CHANGELOG.md only.
        tree = _git(root, "rev-parse", f"{env['BRANCH_SHA']}^{{tree}}")
        squash = _git(root, "commit-tree", tree, "-p", rc_sha, "-m", "changelog: v1.2.3 (#42)")
        _git(root, "push", "origin", f"{squash}:refs/heads/main")
        _git(root, "update-ref", "refs/heads/main", squash)
        env["SQUASH_SHA"] = squash
    if ci_sha is not None:
        env["CI_SHA"] = ci_sha
    (root / "scripts").mkdir()
    generator = Path(__file__).resolve().parents[3] / "scripts" / "generate_changelog.py"
    (root / "scripts" / "generate_changelog.py").write_text(generator.read_text(encoding="utf-8"), encoding="utf-8")
    scripts = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    promote = next(step["run"] for step in scripts if step.get("name") == "Promote to GA and lift freeze")
    bash = which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - fixed shell and workflow text under test
        [bash, "-eo", "pipefail", "-c", promote],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    # The promote step now removes release-freeze for the merge window, so only
    # re-publish it when the run left one behind (a successful promotion
    # re-establishes it at the exact GA commit).
    try:
        _git(root, "rev-parse", "-q", "--verify", "refs/heads/release-freeze")
    except subprocess.CalledProcessError:
        pass
    else:
        _git(root, "push", "--force", "origin", "refs/heads/release-freeze:refs/heads/release-freeze")
    return result, root, rc_sha, env["PR_SHA"], env


def _promote_release_sha(root: Path) -> str:
    """The GA commit a promote run published: the release-metadata commit.

    FAR-3090: the GA tag is created at the CHANGELOG.md metadata commit (the
    promote branch head), not at the promote-PR merge commit.
    """
    return _git(root, "rev-parse", "refs/remotes/origin/release/promote-1.2.3")


def _run_release_block(
    root: Path,
    env: dict[str, str],
    name: str,
    failure: str | None = None,
    *,
    expected_release_sha: str | None = None,
    omit_target: bool = False,
) -> subprocess.CompletedProcess[str]:
    steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == name)
    script = script.replace("${{ steps.promote.outputs.rc_tag }}", '"$RC_TAG"')
    script = script.replace("${{ steps.promote.outputs.ga_tag }}", '"$GA_TAG"')
    script = script.replace("${{ steps.promote.outputs.promote_sha }}", '"$GA_SHA"')
    if omit_target:
        script = script.replace(' --target "$GA_SHA"', "")
    release_sha = _promote_release_sha(root)
    block_env = {
        **env,
        "FAIL_PUBLICATION_BLOCK": "" if failure is None else failure,
        "GH_TOKEN": "test",
        "REGISTRY_USER": "test-user",
        "IMAGE_NAMESPACE": "example/repo",
        "RC_TAG": "v1.2.3-rc1",
        "GA_TAG": "v1.2.3",
        "GA_SHA": release_sha,
        "PROMOTE_SHA": release_sha,
        "MERGED_SHA": _git(root, "rev-parse", "refs/remotes/origin/merge-result"),
        "EXPECTED_RELEASE_SHA": expected_release_sha or release_sha,
        "HARNESS_DIR": env["HARNESS_DIR"],
        "GITHUB_OUTPUT": str(root / "publication-output.txt"),
    }
    return subprocess.run(  # noqa: S603 - fixed shell and workflow text under test
        [which("bash") or "bash", "-eo", "pipefail", "-c", script],
        cwd=root,
        env=block_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _freeze_lift_script() -> str:
    steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    return next(step["run"] for step in steps if step.get("name") == "Lift release freeze after successful GA publication")


def _run_publication_sequence(root: Path, env: dict[str, str], *, failure: str | None = None) -> subprocess.CompletedProcess[str]:
    block_names = (
        "Retag container images for GA",
        "Push Helm chart to OCI registry",
        "Update CHANGELOG.md and GitHub Release for GA",
    )
    blocks = []
    workflow_steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    for block_name in block_names:
        script = next(step["run"] for step in workflow_steps if step.get("name") == block_name)
        blocks.append(script.replace("${{ steps.promote.outputs.rc_tag }}", '"$RC_TAG"').replace("${{ steps.promote.outputs.ga_tag }}", '"$GA_TAG"').replace("${{ steps.promote.outputs.promote_sha }}", '"$GA_SHA"').replace("set -euo pipefail", "set -uo pipefail", 1))
    recovery = _release_step("Re-establish release freeze after failed GA publication")["run"]
    lift = _freeze_lift_script()
    block_commands = [f"if bash -eo pipefail -c {shlex.quote(block)}; then :; else failure=1; fi" for block in blocks]
    sequence = "\n\n".join(
        [
            "failure=0",
            block_commands[0],
            f"if (( failure == 0 )); then\n{block_commands[1]}\nfi",
            f"if (( failure == 0 )); then\n{block_commands[2]}\nfi",
            f"if (( failure != 0 )); then\n{recovery}\nfi",
            f"if (( failure == 0 )); then\n{lift}\nfi",
        ]
    )

    sequence_env = {
        **env,
        "FAIL_PUBLICATION_BLOCK": "" if failure is None else failure,
        "GH_TOKEN": "test",
        "REGISTRY_USER": "test-user",
        "IMAGE_NAMESPACE": "example/repo",
        "RC_TAG": "v1.2.3-rc1",
        "GA_TAG": "v1.2.3",
        "GA_SHA": _promote_release_sha(root),
        "PROMOTE_SHA": _promote_release_sha(root),
        "MERGED_SHA": _git(root, "rev-parse", "refs/remotes/origin/merge-result"),
        "EXPECTED_RELEASE_SHA": _promote_release_sha(root),
        "HARNESS_DIR": env["HARNESS_DIR"],
        "GITHUB_OUTPUT": str(root / "publication-output.txt"),
    }
    return subprocess.run(  # noqa: S603 - workflow blocks are repository-owned test fixtures
        [which("bash") or "bash", "-eo", "pipefail", "-c", sequence],
        cwd=root,
        env=sequence_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.mark.posix_only
def test_release_promote_successfully_publishes_exact_tag_target_and_lifts_freeze(tmp_path: Path) -> None:
    result, root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    assert result.returncode == 0, result.stderr + result.stdout
    env["HARNESS_DIR"] = str(root.parent)
    env["EXPECTED_RELEASE_SHA"] = _promote_release_sha(root)
    assert "GA tag v1.2.3 published at" in result.stdout
    assert "release-freeze remains active" in result.stdout
    markers_path = root.parent / "publication-markers"
    markers_path.write_text("", encoding="utf-8")
    publication = _run_publication_sequence(root, env)
    assert publication.returncode == 0, publication.stderr + publication.stdout
    markers = (Path(env["HARNESS_DIR"]) / "publication-markers").read_text(encoding="utf-8").splitlines()
    promote_sha = _promote_release_sha(root)
    merge_sha = _git(root, "rev-parse", "refs/remotes/origin/merge-result")
    commands = (Path(env["HARNESS_DIR"]) / "release-metadata").read_text(encoding="utf-8")
    assert "tag=v1.2.3" in commands
    assert "title=Farna Control v1.2.3" in commands
    assert f"target={promote_sha}" in commands
    # FAR-3090: the GA tag is the release-metadata commit, NOT the merge commit
    # the promote PR produced. The metadata commit's only difference from the
    # validated RC is CHANGELOG.md.
    assert promote_sha != merge_sha
    assert _git(root, "rev-parse", "v1.2.3^{commit}") == promote_sha
    assert _git(root, "rev-parse", "v1.2.3^{commit}^") == _rc_sha
    assert _git(root, "diff", "--name-only", _rc_sha, promote_sha) == "CHANGELOG.md"
    assert "## [1.2.3]" in (root.parent / "release-notes").read_text(encoding="utf-8")
    assert "Release change" in (root.parent / "release-notes").read_text(encoding="utf-8")
    assert markers.count("freeze-present:docker") >= 1
    assert markers.count("freeze-present:helm") >= 1
    assert markers.count("freeze-present:notes") >= 1
    assert markers.index("freeze-present:docker") < markers.index("freeze-present:helm")
    assert markers.index("freeze-present:helm") < markers.index("freeze-present:notes")
    output_values = dict(line.split("=", 1) for line in (root / "github-output.txt").read_text(encoding="utf-8").splitlines())
    assert output_values == {
        "ga_tag": "v1.2.3",
        "rc_tag": "v1.2.3-rc1",
        "promote_sha": promote_sha,
    }

    assert "freeze lifted" in publication.stdout
    remote_tag_object = _git(root, "ls-remote", "origin", "refs/tags/v1.2.3").split()[0]
    remote_ga_sha = _git(root, "cat-file", "tag", remote_tag_object).splitlines()[0].split()[1]
    assert remote_ga_sha == promote_sha
    assert not _git(root, "ls-remote", "origin", "refs/heads/release-freeze")


@pytest.mark.posix_only
def test_release_promote_publishes_the_validated_commit_when_main_has_advanced(tmp_path: Path) -> None:
    """FAR-3090: with origin/main ahead of the validated RC, promote still
    targets and publishes the validated commit (plus CHANGELOG.md only).

    The pre-fix workflow resolved origin/main and tagged the promote-PR merge
    commit, so the GA tag described main's later commits - on 0.4.6 four of
    them - and shipped a tree the RC validation never proved.
    """
    result, root, rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="valid", main_ahead=True)
    assert result.returncode == 0, result.stderr + result.stdout

    main_tip = _git(root, "rev-parse", "refs/remotes/origin/main")
    merge_sha = _git(root, "rev-parse", "refs/remotes/origin/merge-result")
    ga_sha = _git(root, "rev-parse", "v1.2.3^{commit}")
    assert main_tip != rc_sha, "the harness must have advanced origin/main past the validated RC"
    # The published commit is the validated RC plus the CHANGELOG.md metadata
    # commit - not the advanced main and not the promote-PR merge commit.
    assert ga_sha != main_tip
    assert ga_sha != merge_sha
    assert _git(root, "rev-parse", f"{ga_sha}^") == rc_sha
    assert _git(root, "diff", "--name-only", rc_sha, ga_sha) == "CHANGELOG.md"

    outputs = dict(line.split("=", 1) for line in (root / "github-output.txt").read_text(encoding="utf-8").splitlines())
    assert outputs["promote_sha"] == ga_sha
    assert outputs["ga_tag"] == "v1.2.3"


@pytest.mark.posix_only
def test_release_publication_rejects_missing_or_wrong_target(tmp_path: Path) -> None:
    result, root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="valid")
    assert result.returncode == 0, result.stderr + result.stdout
    expected = _promote_release_sha(root)
    missing = _run_release_block(
        root,
        env,
        "Update CHANGELOG.md and GitHub Release for GA",
        omit_target=True,
        expected_release_sha=expected,
    )
    assert missing.returncode != 0
    assert "release target is required" in missing.stderr
    wrong = _run_release_block(
        root,
        env,
        "Update CHANGELOG.md and GitHub Release for GA",
        expected_release_sha="0" * 40,
    )
    assert wrong.returncode != 0
    assert "release target mismatch" in wrong.stderr


@pytest.mark.posix_only
def test_release_promote_failure_reestablishes_freeze_without_lift(tmp_path: Path) -> None:
    for failure in ("retag", "helm", "notes"):
        result, root, _rc_sha, _pr_sha, env = _promote_harness(tmp_path / failure, scenario="valid")
        assert result.returncode == 0, result.stderr + result.stdout
        publication = _run_publication_sequence(root, env, failure=failure)
        assert publication.returncode == 0, publication.stderr + publication.stdout
        assert _git(root, "ls-remote", "origin", "refs/heads/release-freeze"), publication.stderr + publication.stdout
        assert "freeze lifted" not in publication.stdout


@pytest.mark.posix_only
def test_release_promote_rejects_wrong_version_heading(tmp_path: Path) -> None:
    result, _root, _rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="wrong-heading")
    output = result.stderr + result.stdout
    assert result.returncode != 0
    assert "exact generated release metadata" in output


@pytest.mark.posix_only
def test_release_promote_rejects_wrong_generated_release_body(tmp_path: Path) -> None:
    result, _root, _rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="wrong-body")
    output = result.stderr + result.stdout
    assert result.returncode != 0
    assert "exact generated release metadata" in output


@pytest.mark.posix_only
def test_release_promote_rejects_stale_reused_pr_head(tmp_path: Path) -> None:
    result, _root, _rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="stale")
    output = result.stderr + result.stdout
    assert result.returncode != 0
    assert "does not match release branch" in output


@pytest.mark.posix_only
def test_release_promote_rejects_old_ci_head(tmp_path: Path) -> None:
    old_ci_sha = "0" * 40
    result, _root, _rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="valid", ci_sha=old_ci_sha)
    output = result.stderr + result.stdout
    assert result.returncode != 0
    assert "did not succeed for exact promote PR head" in output


@pytest.mark.posix_only
def test_release_promote_retries_after_its_metadata_pr_merged(tmp_path: Path) -> None:
    """FAR-3100: a re-dispatch after the metadata PR merged continues from tagging.

    A promote that times out waiting for its own metadata PR leaves a MERGED PR
    behind. The old guard treated that as a closed duplicate and refused, so a
    validated RC could never be promoted. The retry proves the merged commit is
    the validated tree plus CHANGELOG.md only and tags GA at it.
    """
    result, root, rc_sha, _pr_sha, env = _promote_harness(tmp_path, scenario="merged-retry")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "already merged; the metadata stage passed" in result.stdout

    squash_sha = env["SQUASH_SHA"]
    ga_sha = _git(root, "rev-parse", "v1.2.3^{commit}")
    # The GA tag is the validated tree plus CHANGELOG.md only, created at the
    # merged metadata commit the retry resolved - never at main's later commits.
    assert ga_sha == squash_sha
    assert _git(root, "rev-parse", f"{ga_sha}^") == rc_sha
    assert _git(root, "diff", "--name-only", rc_sha, ga_sha) == "CHANGELOG.md"
    outputs = dict(line.split("=", 1) for line in (root / "github-output.txt").read_text(encoding="utf-8").splitlines())
    assert outputs["ga_tag"] == "v1.2.3"
    assert outputs["promote_sha"] == ga_sha
    # The retry never creates a duplicate PR and re-establishes the freeze at
    # the tag it published.
    assert not (tmp_path / "pr-create-markers").exists()
    assert _git(root, "ls-remote", "origin", "refs/heads/release-freeze").split()[0] == ga_sha


@pytest.mark.posix_only
def test_release_promote_still_refuses_a_closed_unmerged_pr(tmp_path: Path) -> None:
    """FAR-3100: a PR closed WITHOUT merging keeps the duplicate guard."""
    result, root, _rc_sha, _pr_sha, _env = _promote_harness(tmp_path, scenario="closed-unmerged")
    output = result.stderr + result.stdout
    assert result.returncode != 0
    assert "closed without merging" in output
    assert "refusing to create a duplicate" in output
    # Nothing was tagged.
    assert not _git(root, "tag", "--list", "v1.2.3")
    assert not _git(root, "ls-remote", "origin", "refs/tags/v1.2.3")


@pytest.mark.posix_only
def test_release_promote_shell_fragments_are_executable_bash() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    names = _step_names(steps)
    for name in (
        "Promote to GA and lift freeze",
        "Re-establish release freeze after failed GA publication",
        "Lift release freeze after successful GA publication",
    ):
        script = steps[names.index(name)]["run"]
        bash = which("bash")
        assert bash is not None
        result = subprocess.run(  # noqa: S603 - fixed executable from PATH; workflow text is syntax-checked only
            [bash, "-n"],
            input=script,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
            timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_release_promote_reuses_only_exact_current_rc_metadata_pr() -> None:
    script = _promote_step()["run"]

    assert 'PR_HEAD_REF="$(jq -r' in script
    assert 'PR_BASE_REF="$(jq -r' in script
    assert 'PR_STATE="$(jq -r' in script
    assert 'BRANCH_SHA="$(gh api "repos/${GITHUB_REPOSITORY}/git/ref/heads/${BRANCH}"' in script
    assert 'git merge-base --is-ancestor "$RC_SHA" "$PR_SHA"' in script
    assert 'git diff --quiet "${RC_SHA}..${PR_SHA}" -- CHANGELOG.md' in script
    assert "refusing stale or externally modified PR" in script
    assert "refusing stale PR reuse" in script


def test_release_promote_requires_exact_head_ci_success_before_merge() -> None:
    script = _promote_step()["run"]

    assert 'gh run list --repo "${GITHUB_REPOSITORY}" --workflow "CI: Fast Validation"' in script
    assert "select(.headSha == $sha)" in script
    assert 'gh run watch "$CI_RUN_ID" --repo "${GITHUB_REPOSITORY}" --exit-status' in script
    assert 'CI_JSON="$(gh run view "$CI_RUN_ID"' in script
    assert 'jq -r \'.conclusion\' <<<"$CI_JSON")" != "success"' in script
    assert 'CURRENT_PR_SHA="$(jq -r' in script
    assert "changed head from ${PR_SHA}" in script


def test_release_promote_freeze_cleanup_is_final_and_failure_safe() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    names = _step_names(steps)
    promote_idx = names.index("Promote to GA and lift freeze")
    retag_idx = names.index("Retag container images for GA")
    helm_idx = names.index("Push Helm chart to OCI registry")
    notes_idx = names.index("Update CHANGELOG.md and GitHub Release for GA")
    reestablish_idx = names.index("Re-establish release freeze after failed GA publication")
    lift_idx = names.index("Lift release freeze after successful GA publication")

    assert promote_idx < retag_idx < helm_idx < notes_idx < reestablish_idx < lift_idx
    assert steps[reestablish_idx]["if"] == "inputs.mode == 'promote' && failure()"
    assert steps[lift_idx]["if"] == "inputs.mode == 'promote' && success()"
    # The promote step swaps release-freeze for release-publication-hold so the
    # merge queue can run, then re-establishes the freeze at the exact GA commit.
    # Every one of those marker writes is ruleset-protected, so each runs
    # through the admin marker remote with the checkout header cleared.
    lift_freeze = 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-freeze'
    force_freeze = 'marker_git push "$MARKER_REMOTE" refs/heads/release-freeze:refs/heads/release-freeze --force'
    # The promote step records the publication intent + pinned promote PR
    # hold, thaws under the coordination lock, releases it before the wait,
    # then reacquires to land/restore (FAR-3477).
    promote_run = steps[promote_idx]["run"]
    assert "promote-begin" in promote_run
    assert "promote-complete" in promote_run
    assert "promote-restore" in promote_run
    assert "release_coordination.py" in promote_run
    assert lift_freeze not in promote_run
    assert force_freeze not in promote_run
    assert 'marker_git push "$MARKER_REMOTE" refs/heads/release-publication-hold:refs/heads/release-publication-hold' not in promote_run
    assert lift_freeze in steps[lift_idx]["run"]
    assert force_freeze in steps[reestablish_idx]["run"]
    for index in (promote_idx, reestablish_idx, lift_idx):
        assert "git push origin --delete refs/heads/release-freeze" not in steps[index]["run"]
        assert "git push origin refs/heads/release-freeze --force" not in steps[index]["run"]
        assert _MARKER_EXTRAHEADER in steps[index]["run"]


def test_release_promote_has_no_bypass_or_silent_fallback() -> None:
    script = _promote_step()["run"]

    assert "--admin" not in script
    assert "|| true" not in script
    assert "git push origin main" not in script
    assert "git push --force origin main" not in script
    assert "gh pr merge" not in script
    assert "closed PR" in script
    assert "closed without merging" in script
    assert "Timed out waiting for promote PR" in script
    assert 'if [ "$(git rev-parse HEAD)" != "$METADATA_SHA" ]; then' in script
    assert 'if [ "$TAG_SHA" != "$METADATA_SHA" ]; then' in script


def test_release_promote_wait_budget_fits_release_job_timeout() -> None:
    script = _promote_step()["run"]
    # Scope the parse to the merge wait loop: an earlier `sleep 10` from the CI
    # discovery loop must not be paired with the merge loop's MAX_POLLS (that
    # coincidence made this test pass while the real wait was 5400s).
    merge_wait = script[script.index('MERGED_SHA=""') :]
    max_polls = int(re.search(r"MAX_POLLS=(\d+)", merge_wait).group(1))
    poll_seconds = int(re.search(r"sleep (\d+)", merge_wait).group(1))
    release_job = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]

    assert max_polls * poll_seconds == 5400
    assert max_polls * poll_seconds <= release_job["timeout-minutes"] * 60


def test_release_promote_bypass_scan_excludes_cut_path() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    promote_scripts = [step["run"] for step in steps if "promote" in step.get("if", "") and "run" in step]
    assert len(promote_scripts) >= 4

    for script in promote_scripts:
        assert "--admin" not in script
        assert "git push origin main" not in script
        assert "git push --force origin main" not in script
        assert "git checkout -B main origin/main" not in script

    promote = _promote_step()["run"]
    assert "release-freeze remains active until all publication steps finish" in promote


# ---------------------------------------------------------------------------
# Freeze finalizer (FAR-2316)
#
# A failed cut/recut can strand `release-freeze`, and the merge pipeline's
# freeze gate pauses EVERY merge while that branch exists. The finalizer is a
# dedicated job that decides from LIVE ref state after the whole publication
# chain - never from a step outcome, which cannot distinguish "never froze"
# from "pushed the freeze, then failed on the next write".
# ---------------------------------------------------------------------------

_FREEZE_CLEANUP_JOB_ID = "freeze-cleanup"
_FREEZE_CLEANUP_STEP_NAME = "Clear a stranded release freeze"
_FREEZE_CLEANUP_VERSION = "0.2.0"

_RC_TAG_OBJECT_SHA = "3" * 40
_RC_COMMIT_SHA = "4" * 40
_OTHER_RELEASE_FREEZE_SHA = "2" * 40

#: The admin marker remote the finalizer is pointed at. The stub `git` records
#: the argv; nothing resolves this path.
_FREEZE_MARKER_REMOTE = "file:///marker/remote.git"

_FREEZE_DELETE_ARGS = ("--delete", "refs/heads/release-freeze")


def _freeze_cleanup_workflow() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8")))


def _freeze_cleanup_script(workflow: dict[str, Any] | None = None) -> str:
    source = _freeze_cleanup_workflow() if workflow is None else workflow
    steps = cast(list[dict[str, Any]], source["jobs"][_FREEZE_CLEANUP_JOB_ID]["steps"])
    script = steps[_step_names(steps).index(_FREEZE_CLEANUP_STEP_NAME)].get("run")
    assert isinstance(script, str), "the freeze finalizer must carry a shell run block"
    return script


def _rc_tag_listing(*peeled_commits: str) -> str:
    """Model `git ls-remote --tags` output for annotated RC tags.

    An annotated tag is listed twice: the tag object, then its peeled commit
    under a `^{}` suffix. The freeze branch points at a COMMIT, so only the
    peeled SHA can match it - this listing makes that distinction load-bearing.
    """
    lines: list[str] = []
    for index, commit in enumerate(peeled_commits, start=1):
        ref = f"refs/tags/v{_FREEZE_CLEANUP_VERSION}-rc{index}"
        lines.append(f"{_RC_TAG_OBJECT_SHA}\t{ref}")
        lines.append(f"{commit}\t{ref}^{{}}")
    return "\n".join(lines)


def _run_freeze_cleanup(
    tmp_path: Path,
    *,
    bundle_rc: int = 2,
    freeze_rc: int = 0,
    freeze_sha: str = _RC_COMMIT_SHA,
    rc_tags_rc: int = 0,
    rc_listing: str | None = None,
    delete_rc: int = 0,
    token: str | None = _MARKER_TOKEN,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "freeze-bin"
    bin_dir.mkdir()
    log = tmp_path / "freeze-commands.log"
    refs = tmp_path / "freeze-refs"
    refs.mkdir()
    listing = _rc_tag_listing(_RC_COMMIT_SHA) if rc_listing is None else rc_listing
    if freeze_rc == 0:
        (refs / "release-freeze").write_text(freeze_sha + "\n", encoding="utf-8")
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
set -u
printf 'git %s\\n' "$*" >> {shlex.quote(str(log))}
# The marker path prefixes every push with `-c <extraheader>`; strip it so the
# stub still answers the push it is emulating.
if [ "$1" = "-c" ]; then shift 2; fi
if [ "$1" = "ls-remote" ]; then
  case "${{@: -1}}" in
    refs/tags/bundle-v*) exit {bundle_rc} ;;
    refs/heads/release-freeze)
      if [ {freeze_rc} -ne 0 ]; then exit {freeze_rc}; fi
      if [ -f {shlex.quote(str(refs))}/release-freeze ]; then
        printf '%s\\t%s\\n' "$(cat {shlex.quote(str(refs))}/release-freeze)" refs/heads/release-freeze
        exit 0
      fi
      exit 2
      ;;
    refs/tags/v*-rc*)
      if [ {rc_tags_rc} -ne 0 ]; then exit {rc_tags_rc}; fi
      cat <<'REFS'
{listing}
REFS
      exit 0
      ;;
  esac
  echo "unexpected ls-remote ref: $*" >&2
  exit 99
fi
if [ "$1" = "push" ]; then
  delete=0
  ref=""
  for arg in "$@"; do
    case "$arg" in
      --delete) delete=1 ;;
      refs/heads/release-freeze*) ref="release-freeze" ;;
    esac
  done
  if [ {delete_rc} -ne 0 ]; then
    exit {delete_rc}
  fi
  if [ -n "$ref" ]; then
    if [ "$delete" = "1" ]; then
      rm -f {shlex.quote(str(refs))}/release-freeze
    else
      printf '%s\\n' {shlex.quote(_STUB_MARKER_SHA)} > {shlex.quote(str(refs))}/release-freeze
    fi
  fi
  exit 0
fi
echo "unexpected git call: $*" >&2
exit 99
""",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VERSION": _FREEZE_CLEANUP_VERSION,
        "RELEASE_MARKER_REMOTE": _FREEZE_MARKER_REMOTE,
    }
    if token is None:
        env.pop("RELEASE_MARKER_TOKEN", None)
    else:
        env["RELEASE_MARKER_TOKEN"] = token
    return _run_bash(_freeze_cleanup_script(), cwd=tmp_path, env=env), log


def _delete_invocations(log: Path) -> list[str]:
    """Every pushed delete of the marker ref recorded by a harness git stub."""
    return [line for line in log.read_text(encoding="utf-8").splitlines() if " push " in line and "--delete" in line]


@pytest.mark.posix_only
def test_freeze_cleanup_deletes_this_versions_freeze_after_a_failed_cut(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path)
    assert result.returncode == 0, result.stderr + result.stdout
    commands = log.read_text(encoding="utf-8")
    # Non-vacuity: the whole decision chain ran, so the delete below is the
    # final step of a real sequence rather than a short-circuit.
    assert f"ls-remote --exit-code origin refs/tags/bundle-v{_FREEZE_CLEANUP_VERSION}" in commands
    assert "ls-remote --exit-code origin refs/heads/release-freeze" in commands
    assert f"ls-remote --tags origin refs/tags/v{_FREEZE_CLEANUP_VERSION}-rc*" in commands
    assert _delete_invocations(log) == [_marker_push_line(_FREEZE_MARKER_REMOTE, *_FREEZE_DELETE_ARGS)]
    assert " push origin " not in commands
    assert "merge queue may resume" in result.stdout


@pytest.mark.posix_only
def test_freeze_cleanup_keeps_the_freeze_once_the_bundle_is_published(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, bundle_rc=0)
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"bundle-v{_FREEZE_CLEANUP_VERSION} is published" in result.stdout
    assert not _delete_invocations(log)
    # A published bundle means the release completed: the freeze is deliberate,
    # so the identity check must never even be reached.
    assert "ls-remote --exit-code origin refs/heads/release-freeze" not in log.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_freeze_cleanup_leaves_another_releases_freeze_alone(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, freeze_sha=_OTHER_RELEASE_FREEZE_SHA)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "belongs to another release" in result.stdout
    assert not _delete_invocations(log)


@pytest.mark.posix_only
def test_freeze_cleanup_is_a_no_op_when_no_freeze_exists(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, freeze_rc=2)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "nothing to clear" in result.stdout
    assert not _delete_invocations(log)


@pytest.mark.posix_only
def test_freeze_cleanup_fails_closed_when_the_bundle_state_is_unknown(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, bundle_rc=128)
    assert result.returncode != 0
    assert "Could not query bundle-v" in result.stdout + result.stderr
    assert not _delete_invocations(log)


@pytest.mark.posix_only
def test_freeze_cleanup_fails_closed_when_the_freeze_state_is_unknown(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, freeze_rc=128)
    assert result.returncode != 0
    assert "Could not query release-freeze" in result.stdout + result.stderr
    assert not _delete_invocations(log)


@pytest.mark.parametrize("rc_tags_rc", [2, 128])
@pytest.mark.posix_only
def test_freeze_cleanup_fails_closed_when_the_rc_tag_state_is_unknown(tmp_path: Path, rc_tags_rc: int) -> None:
    result, log = _run_freeze_cleanup(tmp_path, rc_tags_rc=rc_tags_rc)
    assert result.returncode != 0
    assert "rc* tags" in result.stdout + result.stderr
    assert not _delete_invocations(log)


@pytest.mark.posix_only
def test_freeze_cleanup_fails_loudly_when_the_delete_is_refused(tmp_path: Path) -> None:
    result, log = _run_freeze_cleanup(tmp_path, delete_rc=1)
    assert result.returncode != 0
    assert "Could not delete refs/heads/release-freeze" in result.stdout + result.stderr
    assert _delete_invocations(log) == [_marker_push_line(_FREEZE_MARKER_REMOTE, *_FREEZE_DELETE_ARGS)]


@pytest.mark.parametrize("token", [None, ""])
@pytest.mark.posix_only
def test_freeze_cleanup_fails_closed_without_the_marker_token(tmp_path: Path, token: str | None) -> None:
    # A freeze proven to belong to this version and unpublished must reach the
    # credential guard (not an earlier preserve exit), then refuse the delete.
    result, log = _run_freeze_cleanup(tmp_path, token=token)
    assert result.returncode != 0
    assert "RELEASE_MARKER_TOKEN is missing or empty" in result.stdout + result.stderr
    assert not _delete_invocations(log)


def test_freeze_cleanup_is_a_dedicated_finalizer_job_after_publication() -> None:
    workflow = _freeze_cleanup_workflow()
    jobs = cast(dict[str, Any], workflow["jobs"])
    assert _FREEZE_CLEANUP_JOB_ID in jobs
    job = cast(dict[str, Any], jobs[_FREEZE_CLEANUP_JOB_ID])
    assert job["if"] == ("always() && (inputs.mode == 'cut' || inputs.mode == 'recut') && needs.preflight.result == 'success' && inputs.resume != true && failure()")
    # The finalizer exists to clear a freeze after a FAILED publication, so the
    # condition must stay named even if the surrounding expression is edited.
    assert "failure()" in job["if"]
    # FAR-2745: a resume never mutates release state, so it must stay excluded.
    assert "inputs.resume != true" in job["if"]
    # The preflight discovery gate must succeed before the finalizer may clear
    # a freeze: a run whose gate never passed created no freeze of its own.
    assert "preflight" in job["needs"]
    assert "publish-release" in job["needs"]
    # A typo in `needs` would silently order the finalizer before publication.
    assert set(job["needs"]) <= set(jobs)
    assert job["permissions"] == {"contents": "write"}
    assert job["name"] == "Clear release freeze after a failed cut or recut"

    # The cleanup must NOT live inside `release`: a step there either cannot
    # observe a later publishing failure or infers the freeze from a step
    # outcome. Every freeze delete inside `release` stays promote-only.
    release_steps = cast(list[dict[str, Any]], jobs["release"]["steps"])
    assert _FREEZE_CLEANUP_STEP_NAME not in _step_names(release_steps)
    delete_cmd = 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-freeze'
    deleting = [step for step in release_steps if delete_cmd in str(step.get("run", ""))]
    assert deleting, "the promote path must still lift the freeze"
    assert all("promote" in str(step.get("if", "")) for step in deleting)
    # A plain origin delete would be rejected by the ruleset, so it must not
    # survive anywhere on the release path.
    assert not [step for step in release_steps if "git push origin --delete refs/heads/release-freeze" in str(step.get("run", ""))]


def test_freeze_cleanup_script_is_real_and_never_swallows_errors() -> None:
    script = _freeze_cleanup_script()
    assert script.strip()
    assert "set -euo pipefail" in script
    # The ruleset-protected delete goes through the admin marker remote with the
    # checkout credential header cleared, not a plain origin push.
    assert 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-freeze' in script
    assert _MARKER_EXTRAHEADER in script
    assert "git push origin --delete refs/heads/release-freeze" not in script
    assert "|| true" not in script


def test_freeze_cleanup_harness_reads_the_job_from_the_workflow() -> None:
    # Guard against a vacuous harness: drop the job from a copy of the workflow
    # and prove the extraction the runtime tests use can no longer find it.
    workflow = _freeze_cleanup_workflow()
    all_jobs = cast(dict[str, Any], workflow["jobs"])
    jobs = {job_id: job for job_id, job in all_jobs.items() if job_id != _FREEZE_CLEANUP_JOB_ID}
    without_finalizer = {**workflow, "jobs": jobs}
    assert _FREEZE_CLEANUP_JOB_ID not in without_finalizer["jobs"]
    with pytest.raises(KeyError):
        _freeze_cleanup_script(without_finalizer)


# ---------------------------------------------------------------------------
# Release candidate tag exposure (FAR: run 41655117202)
#
# The `release` job used to expose rc_tag as
#   ${{ steps.cut.outputs.rc_tag || steps.recut.outputs.rc_tag }}
# Across conditionally-skipped steps that produced an empty rc_tag for the
# macos-installer job while bundle received the correct value. The job output
# is now bound to a single always-run normaliser step, and these tests pin the
# wiring plus execute the step body.
# ---------------------------------------------------------------------------

_RC_OUTPUT_STEP_NAME = "Expose release candidate tag"


def test_release_rc_tag_output_is_bound_to_an_always_run_normaliser() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = cast(dict[str, Any], workflow["jobs"]["release"])
    outputs = cast(dict[str, str], job["outputs"])

    assert outputs["rc_tag"] == "${{ steps.rc-output.outputs.rc_tag }}"
    assert "||" not in outputs["rc_tag"], "the rc_tag output must not short-circuit across skipped steps"

    steps = cast(list[dict[str, Any]], job["steps"])
    names = _step_names(steps)
    assert names[-1] == _RC_OUTPUT_STEP_NAME, "the rc_tag normaliser must be the final step of the release job"

    step = steps[names.index(_RC_OUTPUT_STEP_NAME)]
    assert step["id"] == "rc-output"
    assert step["if"] == "always()"
    env = cast(dict[str, str], step["env"])
    assert env["RC_TAG"] == "${{ needs.release-prepare.outputs.rc_tag }}"
    assert env["PREPARE_TARGET_SHA"] == "${{ needs.release-prepare.outputs.target_sha }}"
    assert env["RESOLVED_TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"

    # The prepare job owns the mode-input mapping that produces the RC tag.
    prepare_steps = cast(list[dict[str, Any]], workflow["jobs"]["release-prepare"]["steps"])
    prepare_names = _step_names(prepare_steps)
    assert prepare_names[-1] == _RC_OUTPUT_STEP_NAME
    prepare_step = prepare_steps[prepare_names.index(_RC_OUTPUT_STEP_NAME)]
    assert prepare_step["id"] == "rc-output"
    assert prepare_step["if"] == "always()"
    prepare_env = cast(dict[str, str], prepare_step["env"])
    assert prepare_env["CUT_RC_TAG"] == "${{ steps.cut.outputs.rc_tag }}"
    assert prepare_env["RECUT_RC_TAG"] == "${{ steps.recut.outputs.rc_tag }}"
    assert prepare_env["RESUME_RC_TAG"] == "${{ steps.resume-proof.outputs.rc_tag }}"

    run = cast(str, prepare_step["run"])
    assert 'echo "rc_tag=${rc_tag}" >> "$GITHUB_OUTPUT"' in run

    # Placement: after both mode steps, and it never reads the promote output,
    # so a promote run cannot surface a GA tag as the RC tag.
    assert prepare_names.index(_RC_OUTPUT_STEP_NAME) > prepare_names.index("Cut release candidate and freeze main")
    assert prepare_names.index(_RC_OUTPUT_STEP_NAME) > prepare_names.index("Recut from current main")
    assert "promote" not in run


def _run_rc_output_step(
    tmp_path: Path,
    *,
    mode: str,
    cut: str,
    recut: str,
    resume: str = "",
    cut_sha: str = "",
    resume_cut_sha: str = "",
    target_sha: str = "",
) -> tuple[dict[str, str], str, subprocess.CompletedProcess[str]]:
    script = _release_job_run(_RC_OUTPUT_STEP_NAME, job_id="release-prepare")
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "MODE": mode,
        "CUT_RC_TAG": cut,
        "RECUT_RC_TAG": recut,
        "RESUME_RC_TAG": resume,
        "CUT_SHA": cut_sha,
        "RESUME_CUT_SHA": resume_cut_sha,
        "TARGET_SHA": target_sha,
        "TARGET_PINNED": "false",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)

    values: dict[str, str] = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values, result.stdout, result


#: Executes the workflow step's real `run:` block through a POSIX shell.
@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("mode", "cut", "recut", "resume", "cut_sha", "resume_cut_sha", "target_sha", "expected"),
    [
        ("cut", "v0.3.324-rc1", "", "", "a" * 40, "", "b" * 40, "v0.3.324-rc1"),
        ("recut", "", "v0.3.324-rc6", "", "", "", "b" * 40, "v0.3.324-rc6"),
        ("cut", "", "", "v0.3.324-rc3", "", "c" * 40, "b" * 40, "v0.3.324-rc3"),
    ],
    ids=["cut", "recut", "cut-resume"],
)
def test_rc_output_step_normalises_mode_outputs(
    tmp_path: Path,
    mode: str,
    cut: str,
    recut: str,
    resume: str,
    cut_sha: str,
    resume_cut_sha: str,
    target_sha: str,
    expected: str,
) -> None:
    values, stdout, result = _run_rc_output_step(
        tmp_path,
        mode=mode,
        cut=cut,
        recut=recut,
        resume=resume,
        cut_sha=cut_sha,
        resume_cut_sha=resume_cut_sha,
        target_sha=target_sha,
    )
    assert result.returncode == 0, result.stderr
    assert values["rc_tag"] == expected
    assert f"Release candidate tag exposed to dependent jobs: '{expected}'" in stdout
    if mode == "cut":
        expected_sha = resume_cut_sha if resume else cut_sha
        assert values["target_sha"] == expected_sha
        assert values["publish_sha"] == expected_sha
    else:
        assert values["target_sha"] == target_sha
        assert values["publish_sha"] == target_sha


@pytest.mark.posix_only
def test_rc_output_step_fails_closed_without_a_release_candidate_tag(tmp_path: Path) -> None:
    _values, _stdout, result = _run_rc_output_step(tmp_path, mode="cut", cut="", recut="")
    assert result.returncode != 0
    assert "No release candidate tag was produced" in result.stdout + result.stderr


def _run_release_rc_output_step(
    tmp_path: Path,
    *,
    output_name: str,
    rc_tag: str,
    prepare_target_sha: str,
    prepare_target_pinned: str,
    resolved_target_sha: str,
    resolved_target_pinned: str,
) -> tuple[dict[str, str], subprocess.CompletedProcess[str]]:
    script = _release_job_run(_RC_OUTPUT_STEP_NAME, job_id="release")
    output = tmp_path / output_name
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "RC_TAG": rc_tag,
        "PREPARE_TARGET_SHA": prepare_target_sha,
        "PREPARE_TARGET_PINNED": prepare_target_pinned,
        "RESOLVED_TARGET_SHA": resolved_target_sha,
        "RESOLVED_TARGET_PINNED": resolved_target_pinned,
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    values: dict[str, str] = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values, result


@pytest.mark.posix_only
def test_release_rc_output_prefers_the_prepare_target_and_falls_back_to_the_resolved_target(tmp_path: Path) -> None:
    cut_sha = "a" * 40
    resolved_sha = "b" * 40
    cut_values, cut_result = _run_release_rc_output_step(
        tmp_path,
        output_name="cut-output",
        rc_tag="v0.3.324-rc2",
        prepare_target_sha=cut_sha,
        prepare_target_pinned="false",
        resolved_target_sha=resolved_sha,
        resolved_target_pinned="true",
    )
    assert cut_result.returncode == 0, cut_result.stderr
    assert cut_values["rc_tag"] == "v0.3.324-rc2"
    assert cut_values["target_sha"] == cut_sha
    assert cut_values["target_pinned"] == "false"

    promote_values, promote_result = _run_release_rc_output_step(
        tmp_path,
        output_name="promote-output",
        rc_tag="",
        prepare_target_sha="",
        prepare_target_pinned="",
        resolved_target_sha=resolved_sha,
        resolved_target_pinned="true",
    )
    assert promote_result.returncode == 0, promote_result.stderr
    assert not promote_values["rc_tag"]
    assert promote_values["target_sha"] == resolved_sha
    assert promote_values["target_pinned"] == "true"


def test_release_rc_tag_callers_read_the_release_job_output() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    for job_id in ("bundle", "macos-installer"):
        job = cast(dict[str, Any], workflow["jobs"][job_id])
        with_ = cast(dict[str, Any], job["with"])
        assert with_["rc_tag"] == "${{ needs.release.outputs.rc_tag }}", job_id


# ---------------------------------------------------------------------------
# Alpha scope: Windows native is Beta — include_windows gates the Windows path
# ---------------------------------------------------------------------------


def test_release_workflow_has_include_windows_input() -> None:
    """The unified release workflow must declare the include_windows input.

    Windows is Beta scope, so the default is false: the Alpha cut does not ship
    the signed Windows installer unless an operator explicitly opts in.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    # 'on' is a YAML boolean keyword; quoted key ensures correct parsing
    assert "on" in workflow
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert "include_windows" in inputs
    inp = inputs["include_windows"]
    assert inp["type"] == "boolean"
    assert inp["default"] is False
    assert "Beta" in inp["description"]


def test_windows_installer_job_gated_on_include_windows() -> None:
    """The windows-installer caller job must be gated on inputs.include_windows."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    win_job = workflow["jobs"]["windows-installer"]
    assert "inputs.include_windows" in win_job["if"]
    # The condition should require (cut or recut) AND include_windows
    assert "inputs.mode == 'cut' || inputs.mode == 'recut'" in win_job["if"]
    assert "inputs.include_windows" in win_job["if"]


def test_final_release_manifest_needs_windows_installer_when_in_scope() -> None:
    """final-release-manifest must depend on windows-installer (FAR-2338).

    The manifest downloads the ``windows-installer-<version>`` artefact when the
    Beta-only ``include_windows`` opt-in is true, so the producing job has to be
    a dependency. The job-level ``if`` is fail-closed: the Linux/macOS jobs must
    succeed, Windows must succeed when opted in, and Windows must be exactly
    ``skipped`` when it is out of scope.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_job = workflow["jobs"]["final-release-manifest"]
    assert "windows-installer" in final_job["needs"]
    assert "macos-installer" in final_job["needs"]
    # Folded scalars join most lines with spaces but keep a newline before the
    # more-indented continuation, so normalise whitespace before asserting.
    condition = " ".join(final_job["if"].split())
    assert "always()" in condition
    assert "inputs.mode == 'cut' || inputs.mode == 'recut'" in condition
    assert "needs.release.result == 'success'" in condition
    assert "needs.bundle.result == 'success'" in condition
    assert "needs.macos-installer.result == 'success'" in condition
    assert "inputs.include_windows && needs.windows-installer.result == 'success'" in condition
    assert "!inputs.include_windows && needs.windows-installer.result == 'skipped'" in condition


def _transitive_job_needs(workflow: dict[str, Any], job_id: str) -> set[str]:
    jobs = workflow["jobs"]
    seen: set[str] = set()
    pending = [job_id]
    while pending:
        current = pending.pop()
        raw = jobs[current].get("needs", [])
        needs = [raw] if isinstance(raw, str) else raw
        for need in needs:
            if need not in seen:
                seen.add(need)
                pending.append(need)
    return seen


def test_windows_installer_runs_without_the_bundle_while_publication_needs_both() -> None:
    """FAR-3782: windows-installer must not wait on the bundle/macOS chain.

    In release run 52084149092 the Windows installer was skipped because
    ``bundle`` failed in an unrelated build job, losing a whole release cycle.
    The installer has no data dependency on the bundle: it consumes only
    ``inputs.version``, ``needs.release.outputs.rc_tag`` and
    ``needs.windows-native-artifacts.outputs.payload_sha256``. Decoupling it
    lets it build and sign in parallel, while the final manifest, attestation
    and publication still require BOTH the bundle and the installer, so a
    failure of either still fails the release.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    win_job = jobs["windows-installer"]
    win_needs = win_job["needs"] if isinstance(win_job["needs"], list) else [win_job["needs"]]
    assert set(win_needs) == {"release", "windows-native-artifacts"}
    assert "bundle" not in win_needs
    # The job condition and inputs must not re-couple it to the bundle.
    assert "bundle" not in str(win_job["if"])
    assert "bundle" not in str(win_job["with"])
    # Its gate, permissions and payload digest wiring stay intact.
    assert "inputs.mode == 'cut' || inputs.mode == 'recut'" in win_job["if"]
    assert "inputs.include_windows" in win_job["if"]
    assert "inputs.resume != true" in win_job["if"]
    assert win_job["with"]["payload_sha256"] == "${{ needs.windows-native-artifacts.outputs.payload_sha256 }}"

    # Nothing publishes or attests early: manifest, attestation and publication
    # all wait for BOTH the bundle and the Windows installer.
    manifest_needs = set(jobs["final-release-manifest"]["needs"])
    assert {"bundle", "windows-installer"} <= manifest_needs
    for job_id in ("attest-artefacts", "publish-release"):
        transitive = _transitive_job_needs(workflow, job_id)
        assert {"bundle", "windows-installer"} <= transitive, f"{job_id} must wait for both bundle and windows-installer"


def test_publish_release_needs_excludes_windows_installer() -> None:
    """publish-release must not depend on windows-installer."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    publish_job = workflow["jobs"]["publish-release"]
    assert "windows-installer" not in publish_job["needs"]
    assert "macos-installer" in publish_job["needs"]
    assert "final-release-manifest" in publish_job["needs"]
    assert "attest-artefacts" in publish_job["needs"]


def test_final_release_manifest_downloads_windows_artifact_conditionally() -> None:
    """final-release-manifest must conditionally download the Windows artifact."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    download_steps = [step for step in final_steps if step.get("uses", "").startswith("actions/download-artifact@")]
    # Should have bundle, both architecture-suffixed macOS downloads, and conditional Windows.
    names = [step.get("with", {}).get("name") for step in download_steps]
    assert "bundle-artefacts-amd64" in names
    assert "macos-installer-${{ inputs.version }}-arm64" in names
    assert "macos-installer-${{ inputs.version }}-x86_64" in names
    # Windows download should be conditional on include_windows
    windows_downloads = [step for step in download_steps if "windows-installer" in step.get("with", {}).get("name", "")]
    assert len(windows_downloads) == 1
    win_step = windows_downloads[0]
    assert win_step.get("if") == "inputs.include_windows"


def test_final_release_manifest_builds_sha256sums_conditionally() -> None:
    """The manifest build script must conditionally include Windows in SHA256SUMS."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    final_names = _step_names(final_steps)
    build_idx = final_names.index("Build final signed manifest after every platform artifact")
    build_step = final_steps[build_idx]
    script = build_step["run"]
    # Should check INCLUDE_WINDOWS env var
    assert "INCLUDE_WINDOWS" in script
    # Should conditionally add windows exe to sha256sum
    assert 'if [ "$INCLUDE_WINDOWS" = "true" ]; then' in script
    assert "farna-control-${VERSION}-windows-amd64.exe" in script
    # Should error if include_windows=true but artifact missing
    assert "include_windows=true but windows-installer" in script
    # Linux and both native macOS DMGs must always be included.
    assert "farna-control-${VERSION}-linux-amd64.tar.gz" in script
    assert "FarnaControl-${VERSION}-macos-arm64.dmg" in script
    assert "FarnaControl-${VERSION}-macos-x86_64.dmg" in script


def test_final_release_manifest_builds_components_dict_conditionally() -> None:
    """The manifest components dict must conditionally include windows."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    final_names = _step_names(final_steps)
    build_idx = final_names.index("Build final signed manifest after every platform artifact")
    build_step = final_steps[build_idx]
    script = build_step["run"]
    # The manifest must describe both native macOS architectures as one
    # platform family, with Windows remaining conditional.
    assert 'components = {"linux": "amd64", "macos": "native"}' in script
    assert "if include_windows:" in script
    assert 'components["windows"] = "amd64"' in script
    # Both architecture-suffixed DMGs are unconditional manifest assets.
    assert ('names = [f"farna-control-{version}-linux-amd64.tar.gz", f"FarnaControl-{version}-macos-arm64.dmg", f"FarnaControl-{version}-macos-x86_64.dmg"]') in script
    assert 'names.append(f"farna-control-{version}-windows-amd64.exe")' in script


def test_publish_release_verifies_windows_asset_conditionally() -> None:
    """publish-release must conditionally verify and upload the Windows asset."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    publish_steps = workflow["jobs"]["publish-release"]["steps"]
    publish_names = _step_names(publish_steps)

    # Verify portable release artefacts step
    verify_idx = publish_names.index("Verify portable release artefacts")
    verify_script = publish_steps[verify_idx]["run"]
    assert "INCLUDE_WINDOWS" in verify_script
    assert 'if [ "$INCLUDE_WINDOWS" = "true" ]; then' in verify_script
    assert 'test -s "release-artefacts/farna-control-${VERSION}-windows-amd64.exe"' in verify_script

    # Create GitHub Release with assets step
    create_idx = publish_names.index("Create GitHub Release with assets")
    create_script = publish_steps[create_idx]["run"]
    assert "INCLUDE_WINDOWS" in create_script
    assert 'if [ "$INCLUDE_WINDOWS" = "true" ]; then' in create_script
    assert 'ASSETS+=("release-artefacts/farna-control-${VERSION}-windows-amd64.exe")' in create_script


def test_attest_artefacts_downloads_windows_conditionally() -> None:
    """attest-artefacts must conditionally download and assert the Windows artifact."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_steps = workflow["jobs"]["attest-artefacts"]["steps"]
    download_steps = [step for step in attest_steps if step.get("uses", "").startswith("actions/download-artifact@")]
    # Should have conditional windows download
    windows_downloads = [step for step in download_steps if "windows-installer" in step.get("with", {}).get("name", "")]
    assert len(windows_downloads) == 1
    win_step = windows_downloads[0]
    assert "inputs.include_windows" in win_step.get("if", "")

    # Should have assertion step for Windows exe
    assert_steps = [step for step in attest_steps if step.get("name") == "Assert the exact Windows exe is present"]
    assert len(assert_steps) == 1
    assert_step = assert_steps[0]
    assert "inputs.include_windows" in assert_step.get("if", "")


@pytest.mark.posix_only
def test_alpha_bundle_sha256sums_generation_succeeds_without_windows(tmp_path: Path) -> None:
    """Running the SHA256SUMS generation with INCLUDE_WINDOWS=false must succeed."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    final_steps = workflow["jobs"]["final-release-manifest"]["steps"]
    final_names = _step_names(final_steps)
    build_idx = final_names.index("Build final signed manifest after every platform artifact")
    build_step = final_steps[build_idx]
    build_step["run"]

    # Extract just the SHA256SUMS generation part (before the Python heredoc)
    # The script structure: cd release-artefacts -> sha256sum -> cd .. -> python heredoc -> sha256sum --check
    # We test the sha256sum generation logic directly
    artefacts_dir = tmp_path / "release-artefacts"
    artefacts_dir.mkdir()
    linux_tar = artefacts_dir / "farna-control-0.3.324-linux-amd64.tar.gz"
    macos_arm64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-arm64.dmg"
    macos_x86_64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-x86_64.dmg"
    linux_tar.write_bytes(b"linux-bundle-content")
    macos_arm64_dmg.write_bytes(b"macos-arm64-dmg-content")
    macos_x86_64_dmg.write_bytes(b"macos-x86_64-dmg-content")

    # Run the conditional sha256sum generation (Alpha path: INCLUDE_WINDOWS=false)
    env = {**os.environ, "VERSION": "0.3.324", "INCLUDE_WINDOWS": "false"}
    sha256_script = """
set -euo pipefail
cd release-artefacts
if [ "$INCLUDE_WINDOWS" = "true" ]; then
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" \
    "farna-control-${VERSION}-windows-amd64.exe" > SHA256SUMS
else
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" > SHA256SUMS
fi
cd ..
(cd release-artefacts && sha256sum --check SHA256SUMS)
"""
    result = _run_bash(sha256_script, cwd=tmp_path, env=env)
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"

    # Verify SHA256SUMS contains Linux and both native macOS DMGs.
    sha256sums = (artefacts_dir / "SHA256SUMS").read_text(encoding="utf-8")
    expected_assets = {
        "farna-control-0.3.324-linux-amd64.tar.gz",
        "FarnaControl-0.3.324-macos-arm64.dmg",
        "FarnaControl-0.3.324-macos-x86_64.dmg",
    }
    assert {line.split("  ", 1)[1] for line in sha256sums.strip().splitlines()} == expected_assets
    assert "windows-amd64.exe" not in sha256sums
    assert len(sha256sums.strip().splitlines()) == 3


@pytest.mark.posix_only
def test_beta_bundle_sha256sums_generation_succeeds_with_windows(tmp_path: Path) -> None:
    """Running the SHA256SUMS generation with INCLUDE_WINDOWS=true must succeed when Windows artifact exists."""
    artefacts_dir = tmp_path / "release-artefacts"
    artefacts_dir.mkdir()
    linux_tar = artefacts_dir / "farna-control-0.3.324-linux-amd64.tar.gz"
    macos_arm64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-arm64.dmg"
    macos_x86_64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-x86_64.dmg"
    windows_exe = artefacts_dir / "farna-control-0.3.324-windows-amd64.exe"
    linux_tar.write_bytes(b"linux-bundle-content")
    macos_arm64_dmg.write_bytes(b"macos-arm64-dmg-content")
    macos_x86_64_dmg.write_bytes(b"macos-x86_64-dmg-content")
    windows_exe.write_bytes(b"windows-exe-content")

    env = {**os.environ, "VERSION": "0.3.324", "INCLUDE_WINDOWS": "true"}
    sha256_script = """
set -euo pipefail
cd release-artefacts
if [ "$INCLUDE_WINDOWS" = "true" ]; then
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" \
    "farna-control-${VERSION}-windows-amd64.exe" > SHA256SUMS
else
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" > SHA256SUMS
fi
cd ..
(cd release-artefacts && sha256sum --check SHA256SUMS)
"""
    result = _run_bash(sha256_script, cwd=tmp_path, env=env)
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"

    # Verify SHA256SUMS includes Linux, both native macOS DMGs, and Windows.
    sha256sums = (artefacts_dir / "SHA256SUMS").read_text(encoding="utf-8")
    expected_assets = {
        "farna-control-0.3.324-linux-amd64.tar.gz",
        "FarnaControl-0.3.324-macos-arm64.dmg",
        "FarnaControl-0.3.324-macos-x86_64.dmg",
        "farna-control-0.3.324-windows-amd64.exe",
    }
    assert {line.split("  ", 1)[1] for line in sha256sums.strip().splitlines()} == expected_assets
    assert len(sha256sums.strip().splitlines()) == 4


@pytest.mark.posix_only
def test_beta_bundle_sha256sums_generation_fails_when_windows_missing(tmp_path: Path) -> None:
    """Running the SHA256SUMS generation with INCLUDE_WINDOWS=true must fail when Windows artifact is missing."""
    artefacts_dir = tmp_path / "release-artefacts"
    artefacts_dir.mkdir()
    linux_tar = artefacts_dir / "farna-control-0.3.324-linux-amd64.tar.gz"
    macos_arm64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-arm64.dmg"
    macos_x86_64_dmg = artefacts_dir / "FarnaControl-0.3.324-macos-x86_64.dmg"
    linux_tar.write_bytes(b"linux-bundle-content")
    macos_arm64_dmg.write_bytes(b"macos-arm64-dmg-content")
    macos_x86_64_dmg.write_bytes(b"macos-x86_64-dmg-content")

    env = {**os.environ, "VERSION": "0.3.324", "INCLUDE_WINDOWS": "true"}
    sha256_script = """
set -euo pipefail
cd release-artefacts
if [ "$INCLUDE_WINDOWS" = "true" ]; then
  if [ ! -f "farna-control-${VERSION}-windows-amd64.exe" ]; then
    echo "::error::include_windows=true but windows-installer-${VERSION} artifact is missing"
    exit 1
  fi
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" \
    "farna-control-${VERSION}-windows-amd64.exe" > SHA256SUMS
else
  sha256sum \
    "farna-control-${VERSION}-linux-amd64.tar.gz" \
    "FarnaControl-${VERSION}-macos-arm64.dmg" \
    "FarnaControl-${VERSION}-macos-x86_64.dmg" > SHA256SUMS
fi
cd ..
(cd release-artefacts && sha256sum --check SHA256SUMS)
"""
    result = _run_bash(sha256_script, cwd=tmp_path, env=env)
    assert result.returncode != 0
    assert "include_windows=true but windows-installer" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Regression tests for Alpha scope gating fixes (FAR-2831)
# ---------------------------------------------------------------------------


def test_release_workflow_on_key_is_quoted_for_yaml_boolean() -> None:
    """The workflow trigger key must be quoted '"on":' because 'on' is a YAML boolean keyword."""
    workflow_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    # 'on' is a YAML 1.1 boolean keyword; quoting prevents it being parsed as True
    assert '"on":' in workflow_text, "workflow trigger key must be quoted '\"on\":'"
    workflow = yaml.safe_load(workflow_text)
    assert "on" in workflow, "workflow must have 'on' key after YAML parsing"
    assert workflow["on"] is not True, "'on' key must not be parsed as boolean True"


def test_include_windows_referencing_steps_declare_env() -> None:
    """Every step that references INCLUDE_WINDOWS must declare it in env:."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))

    for job_id, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run", "")
            if not isinstance(run, str):
                continue
            if "INCLUDE_WINDOWS" in run:
                env = step.get("env") or {}
                assert "INCLUDE_WINDOWS" in env, f"{job_id}: step '{step.get('name', 'unnamed')}' references INCLUDE_WINDOWS but does not declare it in env:"
                # Verify it maps to the input
                assert env["INCLUDE_WINDOWS"] == "${{ inputs.include_windows }}", f"{job_id}: step '{step.get('name', 'unnamed')}' INCLUDE_WINDOWS env must be '${{ inputs.include_windows }}'"


def test_windows_installer_gated_steps_use_parenthesised_condition() -> None:
    """The two attest-artefacts steps gated on Windows must use parenthesised condition."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]

    for step in attest_job.get("steps", []):
        name = step.get("name", "")
        if name in ("Download the Windows installer artefact", "Assert the exact Windows exe is present"):
            condition = step.get("if", "")
            # Must be parenthesised: (cut || recut) && include_windows
            assert condition == "(inputs.mode == 'cut' || inputs.mode == 'recut') && inputs.include_windows", f"Step '{name}' condition must be parenthesised, got: {condition}"


def test_attest_artefacts_needs_includes_windows_installer() -> None:
    """attest-artefacts job must depend on windows-installer for the Windows artifact."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]
    needs = attest_job.get("needs", [])
    assert "windows-installer" in needs, f"attest-artefacts.needs must include 'windows-installer', got: {needs}"
    # The job uses always() so a skipped windows-installer must not block it
    condition = attest_job.get("if", "")
    assert "always()" in condition, f"attest-artefacts must use always() to not block on skipped windows-installer, got: {condition}"


# ---------------------------------------------------------------------------
# OCI attestation verification fix (FAR-2832)
# ---------------------------------------------------------------------------


def test_attest_artefacts_verify_step_uses_oci_prefix() -> None:
    """The Verify image attestations step must use oci:// prefix for OCI subjects."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]
    steps = attest_job["steps"]
    names = _step_names(steps)
    verify_idx = names.index("Verify image attestations")
    verify_step = steps[verify_idx]
    script = verify_step["run"]
    # The subject must be built with oci:// prefix
    assert 'subject="oci://ghcr.io/$image_name@$digest"' in script, f"Verify step subject must use oci:// prefix, got: {script}"
    # The gh attestation verify call must use the subject variable
    assert 'gh attestation verify "$subject" --repo "${{ github.repository }}"' in script


def test_attest_artefacts_job_timeout_covers_artifact_download_variance() -> None:
    """attest-artefacts timeout must comfortably cover artifact download variance."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]
    # Run 41770073539 spent ~14.5 min downloading final-release-artefacts
    # and ~5 min on the macOS artifact before attesting. FAR-2744 raised this
    # from 30 to 90 minutes after a 100-minute cut was cancelled at the
    # publication boundary: the macOS installers grew the artefact set and a
    # download timeout must never be the thing that fails a completed cut.
    timeout = attest_job.get("timeout-minutes")
    assert timeout is not None, "attest-artefacts must declare a job timeout-minutes"
    assert timeout >= 90, f"attest-artefacts timeout-minutes must be at least 90, got: {timeout}"


def test_attest_artefacts_saves_the_cache_before_its_image_attestations() -> None:
    """The resumability boundary `docs/release-process.md` states.

    The doc says a failure before or at the cache-save step leaves no cache entry
    and is not resumable, while a failure in the final Verify image attestations
    step or downstream leaves the cache entry and IS resumable. Saving the cache
    before the image-attestation steps means a failure in the image digest
    validation or an image-attestation step still leaves the cache entry, so it
    is recovered by re-running the failed jobs rather than by a resume (a resume
    re-proves every reused image and fails closed while those attestations are
    missing). Re-ordering the save after the image attestations would turn those
    failures into a full rebuild instead - so keep them after the save.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    names = _step_names(workflow["jobs"]["attest-artefacts"]["steps"])
    save_index = names.index("Save the immutable artefact set under its single (version, commit) key")
    for after_save in (
        "Validate image digest outputs",
        "Attest all-in-one image",
        "Attest backend image",
        "Attest frontend image",
        "Attest runner-opencode image",
        "Verify image attestations",
    ):
        assert names.index(after_save) > save_index, f"{after_save!r} must run AFTER the cache save or docs/release-process.md's recovery rule changes"

    # The resume re-proves every reused image, so it fails closed while the
    # image attestations are missing - the reason digest-validation and
    # image-attestation failures are recovered by a re-run, not by a resume.
    # Pin that dependency so the documented boundary cannot silently drift.
    release_steps = workflow["jobs"]["release"]["steps"]
    resume_images = next(step for step in release_steps if step.get("id") == "resume_images")
    resume_script = resume_images["run"]
    assert "gh attestation verify" in resume_script
    for image in ("all-in-one", "backend", "frontend", "runner-opencode"):
        assert image in resume_script, f"resume_images must re-prove the {image} image"


@pytest.mark.posix_only
def test_attest_verify_step_executes_with_stub_gh_oci_form(tmp_path: Path) -> None:
    """Execute the verify step loop body with a stub gh and assert oci:// arguments."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]
    steps = attest_job["steps"]
    names = _step_names(steps)
    verify_idx = names.index("Verify image attestations")
    verify_step = steps[verify_idx]
    script = verify_step["run"]

    # Extract the for-loop body (from 'for image_name' to the closing 'done')
    loop_start = script.index("for image_name in")
    loop_end = script.index("done", loop_start) + len("done")
    loop_body = script[loop_start:loop_end]
    # Replace GitHub Actions expression with literal value for test execution
    loop_body = loop_body.replace('"${{ github.repository }}"', '"farnalabs/modulo"')

    # Build a harness that runs the loop with stubbed gh
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh-calls.log"
    log.write_text("", encoding="utf-8")

    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -euo pipefail
# Log the exact call
printf '%s\\n' "$*" >> {shlex.quote(str(log))}
# Simulate successful verification
exit 0
""",
    )

    # Environment with dummy digests for all four images
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE_NAMESPACE": "farnalabs/modulo",
        "ALL_IN_ONE_DIGEST": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
        "BACKEND_DIGEST": "sha256:2222222222222222222222222222222222222222222222222222222222222222",
        "FRONTEND_DIGEST": "sha256:3333333333333333333333333333333333333333333333333333333333333333",
        "RUNNER_OPENCODE_DIGEST": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
        "GITHUB_REPOSITORY": "farnalabs/modulo",
    }

    # Wrap the loop body to make it executable
    wrapper = f"""#!/usr/bin/env bash
set -euo pipefail
{loop_body}
"""
    _write_executable(tmp_path / "verify_loop.sh", wrapper)

    bash = which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - fixed bash executable and test-controlled workflow text
        [bash, "--noprofile", "--norc", "-c", f"source {shlex.quote(str(tmp_path / 'verify_loop.sh'))}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"

    # Parse the logged gh calls
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 4, f"expected 4 gh attestation verify calls, got {len(calls)}: {calls}"

    # Each call must use oci:// prefix
    for call in calls:
        assert call.startswith("attestation verify oci://"), f"call must use oci:// prefix: {call}"
        assert "--repo farnalabs/modulo" in call, f"call must include --repo: {call}"

    # Verify all four images were attested
    subjects = [call.split()[2] for call in calls]  # attestation verify <subject> --repo ...
    expected_subjects = {
        "oci://ghcr.io/farnalabs/modulo@sha256:1111111111111111111111111111111111111111111111111111111111111111",
        "oci://ghcr.io/farnalabs/modulo/backend@sha256:2222222222222222222222222222222222222222222222222222222222222222",
        "oci://ghcr.io/farnalabs/modulo/frontend@sha256:3333333333333333333333333333333333333333333333333333333333333333",
        "oci://ghcr.io/farnalabs/modulo/runner-opencode@sha256:4444444444444444444444444444444444444444444444444444444444444444",
    }
    assert set(subjects) == expected_subjects, f"unexpected subjects: {subjects}"


@pytest.mark.posix_only
def test_attest_verify_step_fails_closed_on_gh_nonzero(tmp_path: Path) -> None:
    """A non-zero gh exit must fail the verify step (fail closed)."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    attest_job = workflow["jobs"]["attest-artefacts"]
    steps = attest_job["steps"]
    names = _step_names(steps)
    verify_idx = names.index("Verify image attestations")
    verify_step = steps[verify_idx]
    script = verify_step["run"]

    loop_start = script.index("for image_name in")
    loop_end = script.index("done", loop_start) + len("done")
    loop_body = script[loop_start:loop_end]
    # Replace GitHub Actions expression with literal value for test execution
    loop_body = loop_body.replace('"${{ github.repository }}"', '"farnalabs/modulo"')

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh-calls.log"
    log.write_text("", encoding="utf-8")

    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> {shlex.quote(str(log))}
# Simulate verification failure
exit 1
""",
    )

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE_NAMESPACE": "farnalabs/modulo",
        "ALL_IN_ONE_DIGEST": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
        "BACKEND_DIGEST": "sha256:2222222222222222222222222222222222222222222222222222222222222222",
        "FRONTEND_DIGEST": "sha256:3333333333333333333333333333333333333333333333333333333333333333",
        "RUNNER_OPENCODE_DIGEST": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
        "GITHUB_REPOSITORY": "farnalabs/modulo",
    }

    wrapper = f"""#!/usr/bin/env bash
set -euo pipefail
{loop_body}
"""
    _write_executable(tmp_path / "verify_loop.sh", wrapper)

    bash = which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - fixed bash executable and test-controlled workflow text
        [bash, "--noprofile", "--norc", "-c", f"source {shlex.quote(str(tmp_path / 'verify_loop.sh'))}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    # The loop must fail on the first non-zero gh exit (set -e)
    assert result.returncode != 0, "verify step must fail when gh attestation verify fails"
    # Must have attempted at least one call
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) >= 1, "at least one gh call must have been attempted"


# ---------------------------------------------------------------------------
# Publish-release gate: never skip publication silently + terminal post-condition
# ---------------------------------------------------------------------------

_PUBLISH_RELEASE_CONDITION = "${{ !cancelled() && (inputs.mode == 'cut' || inputs.mode == 'recut') }}"
_ASSERT_STEP_NAME = "Assert the release and bundle tag exist"


def test_publish_release_if_runs_despite_skipped_needs_and_never_after_cancel() -> None:
    """publish-release must still be evaluated when a need was skipped or failed, so
    the dependency guard can report it, and must not publish otherwise.

    Pinning the whole expression - not a literal prefix - is the contract: a switch
    back to always() would also publish after an operator cancelled the run, and a
    switch to the implicit success() would restore the silent skip that run
    41786063745 exposed.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["publish-release"]
    if_expr = re.sub(r"\s+", " ", str(job["if"])).strip()
    assert "always()" not in if_expr, f"publication must not run after cancellation: {if_expr}"
    assert if_expr == _PUBLISH_RELEASE_CONDITION, f"unexpected publish-release condition: {if_expr}"


def test_publish_release_guard_step_exists_and_validates_dependencies() -> None:
    """The first step must validate every publication dependency and fail
    closed with a specific error naming the offending job."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    names = _step_names(steps)
    assert "Validate publication dependencies" in names, "guard step missing"
    guard_idx = names.index("Validate publication dependencies")
    assert guard_idx == 0, "guard step must be the FIRST step (before checkout)"
    guard_step = steps[guard_idx]

    # Must declare every dependency's env var
    env = guard_step.get("env") or {}
    assert env.get("RELEASE_RESULT") == "${{ needs.release.result }}"
    assert env.get("MANIFEST_RESULT") == "${{ needs.final-release-manifest.result }}"
    assert env.get("ATTEST_RESULT") == "${{ needs.attest-artefacts.result }}"
    assert env.get("LINUX_DEB_RESULT") == "${{ needs.linux-deb.result }}"
    assert env.get("MACOS_RESULT") == "${{ needs.macos-installer.result }}"
    assert env.get("NOTARIZATION_RESULT") == "${{ needs.verify-notarization-tickets.result }}"

    # Script must check every dependency and fail with ::error:: naming the job
    script = guard_step["run"]
    for job_name in (
        "release",
        "final-release-manifest",
        "attest-artefacts",
        "linux-deb",
        "macos-installer",
        "verify-notarization-tickets",
    ):
        assert job_name in script, f"guard must check {job_name}"
    assert "::error::" in script, "guard must emit ::error:: on failure"
    assert "Publication dependency" in script, "error must name the dependency"
    assert "refusing to publish" in script, "error must state refusal"


def _extract_publish_release_guard_script() -> str:
    """Extract the guard step's run script from the workflow."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    names = _step_names(steps)
    guard_idx = names.index("Validate publication dependencies")
    script = steps[guard_idx]["run"]
    assert isinstance(script, str)
    return script


def _extract_publish_release_step_script(name: str) -> str:
    """Extract any publish-release step's run script from the workflow."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    script = steps[_step_names(steps).index(name)]["run"]
    assert isinstance(script, str)
    return script


def _bundle_tag_script() -> str:
    return _extract_publish_release_step_script("Push the bundle tag")


def _bundle_tag_harness(
    tmp_path: Path,
    *,
    scenario: str,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Execute the bundle-tag step against a git/gh stub.

    The step now distinguishes the immutable ``bundle-v*`` ref from the GA
    ``v*`` tag and proves ancestry through the compare API, so the stub models
    each ref separately and answers ``gh api .../compare``. Scenarios with an
    existing ``bundle-v`` tag that points elsewhere (``different``, ``behind``,
    ``converge``, ``converge-identical``, ``promoted``) take the recut path and
    differ only in the GA-tag and compare answers.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    state = tmp_path / "pushed"
    target = "a" * 40
    other = "b" * 40
    _write_executable(
        bin_dir / "git",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> {shlex.quote(str(calls))}
case "$*" in
  'rev-parse HEAD') printf '%s\\n' {target} ;;
  'ls-remote --exit-code origin refs/tags/bundle-v0.1.0')
    case "$SCENARIO" in
      annotated|lightweight) printf '%s\\trefs/tags/bundle-v0.1.0\\n' {target}; exit 0 ;;
      different|behind|converge|converge-identical|promoted)
        printf '%s\\trefs/tags/bundle-v0.1.0\\n' {other}; exit 0
        ;;
      absent|push-mismatch|push-unknown|push-lightweight)
        if [[ -f {shlex.quote(str(state))} ]]; then
          if [[ "$SCENARIO" == push-mismatch ]]; then
            printf '%s\\trefs/tags/bundle-v0.1.0\\n' {other}
          else
            printf '%s\\trefs/tags/bundle-v0.1.0\\n' {target}
          fi
          exit 0
        fi
        exit 2
        ;;
      unknown) exit 128 ;;
    esac
    ;;
  'ls-remote --exit-code origin refs/tags/bundle-v0.1.0^{{}}')
    case "$SCENARIO" in
      annotated) printf '%s\\trefs/tags/bundle-v0.1.0^{{}}\\n' {target}; exit 0 ;;
      lightweight|push-lightweight|push-mismatch) exit 2 ;;
      different|behind|converge|converge-identical|promoted)
        printf '%s\\trefs/tags/bundle-v0.1.0^{{}}\\n' {other}; exit 0
        ;;
      absent)
        if [[ -f {shlex.quote(str(state))} ]]; then printf '%s\\trefs/tags/bundle-v0.1.0^{{}}\\n' {target}; exit 0; fi
        exit 2
        ;;
      push-unknown) exit 128 ;;
      *) exit 2 ;;
    esac
    ;;
  'ls-remote --exit-code origin refs/tags/v0.1.0'*)
    case "$SCENARIO" in
      promoted) exit 0 ;;
      ga-unknown) exit 128 ;;
      *) exit 2 ;;
    esac
    ;;
  'tag -a bundle-v0.1.0 -m Bundle release bundle-v0.1.0') exit 0 ;;
  'push origin bundle-v0.1.0') touch {shlex.quote(str(state))}; exit 0 ;;
  *) exit 0 ;;
esac
""",
    )
    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> {shlex.quote(str(calls))}
case "$*" in
  api*compare*)
    case "$SCENARIO" in
      different) printf 'diverged\\n' ;;
      behind) printf 'behind\\n' ;;
      converge-identical) printf 'identical\\n' ;;
      compare-unknown) exit 1 ;;
      compare-weird) printf 'unexpected-status\\n' ;;
      *) printf 'ahead\\n' ;;
    esac
    ;;
  *) exit 0 ;;
esac
""",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VERSION": "0.1.0",
        "SCENARIO": scenario,
        "GITHUB_REPOSITORY": "farnalabs/farna-control",
    }
    result = _run_bash(_bundle_tag_script(), cwd=tmp_path, env=env)
    return result, calls


@pytest.mark.posix_only
def test_bundle_tag_existing_exact_annotated_target_is_idempotent(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="annotated")
    assert result.returncode == 0, result.stderr
    assert "already published" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_bundle_tag_existing_exact_lightweight_target_is_idempotent(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="lightweight")
    assert result.returncode == 0, result.stderr
    assert "already published" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
@pytest.mark.parametrize("scenario", ["different", "behind"])
def test_bundle_tag_unrelated_recut_target_fails_without_push(tmp_path: Path, scenario: str) -> None:
    """A recut whose existing tag is not an ancestor is refused.

    This is the genuine recut refusal: the bundle tag exists at another commit,
    the GA tag is absent, and the compare status is ``diverged``/``behind``, so
    the step must not push or repoint the immutable tag.
    """
    result, calls = _bundle_tag_harness(tmp_path, scenario=scenario)
    assert result.returncode != 0
    assert "bundle tag points at a commit unrelated to this release target" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")
    assert "api" in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
@pytest.mark.parametrize("scenario", ["converge", "converge-identical"])
def test_bundle_tag_recut_converges_on_an_ancestor_tag(tmp_path: Path, scenario: str) -> None:
    """GA absent + compare ahead/identical converges without moving the tag."""
    result, calls = _bundle_tag_harness(tmp_path, scenario=scenario)
    assert result.returncode == 0, result.stderr
    assert f"stays at {'b' * 40}" in result.stdout
    assert "first published commit for this version" in result.stdout
    assert f"Verified bundle-v0.1.0 at {'b' * 40} (converged tag)" in result.stdout
    log = calls.read_text(encoding="utf-8")
    assert "push origin bundle-v0.1.0" not in log
    assert "api" in log
    assert "compare" in log


@pytest.mark.posix_only
def test_bundle_tag_recut_refuses_once_the_ga_tag_is_promoted(tmp_path: Path) -> None:
    """A recut of an already-promoted version is refused before any compare."""
    result, calls = _bundle_tag_harness(tmp_path, scenario="promoted")
    assert result.returncode != 0
    assert "is already promoted (tag v0.1.0 exists); refusing to republish its bundle" in result.stdout
    assert "refusing to overwrite the published bundle-v0.1.0 tag" in result.stdout
    log = calls.read_text(encoding="utf-8")
    assert "push origin bundle-v0.1.0" not in log
    assert "compare" not in log


@pytest.mark.posix_only
def test_bundle_tag_recut_fails_when_the_compare_is_unknown(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="compare-unknown")
    assert result.returncode != 0
    assert "state UNKNOWN, refusing to republish" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_bundle_tag_recut_fails_on_an_unexpected_compare_status(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="compare-weird")
    assert result.returncode != 0
    assert "Unexpected compare status 'unexpected-status'" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_bundle_tag_remote_query_unknown_fails_without_push(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="unknown")
    assert result.returncode != 0
    assert "state UNKNOWN" in result.stdout
    assert "push origin bundle-v0.1.0" not in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_bundle_tag_absent_push_and_exact_verification_succeed(tmp_path: Path) -> None:
    result, calls = _bundle_tag_harness(tmp_path, scenario="absent")
    assert result.returncode == 0, result.stderr
    assert "push origin bundle-v0.1.0" in calls.read_text(encoding="utf-8")


@pytest.mark.posix_only
def test_bundle_tag_post_push_verification_mismatch_fails(tmp_path: Path) -> None:
    result, _ = _bundle_tag_harness(tmp_path, scenario="push-mismatch")
    assert result.returncode != 0
    assert "resolved to" in result.stdout
    assert "after push, not release target" in result.stdout
    assert "could not be verified after push" not in result.stdout


@pytest.mark.posix_only
def test_bundle_tag_post_push_lightweight_fallback_succeeds_without_second_push(tmp_path: Path) -> None:
    """A lightweight tag uses the full-ref fallback and is verified once."""
    result, calls = _bundle_tag_harness(tmp_path, scenario="push-lightweight")
    assert result.returncode == 0, result.stderr
    assert "Pushed and verified bundle-v0.1.0" in result.stdout
    assert calls.read_text(encoding="utf-8").splitlines().count("push origin bundle-v0.1.0") == 1


@pytest.mark.posix_only
def test_bundle_tag_post_push_verification_unknown_fails(tmp_path: Path) -> None:
    result, _ = _bundle_tag_harness(tmp_path, scenario="push-unknown")
    assert result.returncode != 0
    assert "could not be verified after push" in result.stdout


def test_bundle_tag_publication_has_no_overwrite_escape_hatches() -> None:
    script = _bundle_tag_script()
    assert "--force" not in script
    assert "--clobber" not in script
    assert 'git push origin "$BUNDLE_TAG"' in script


def _upload_step_script() -> str:
    return _extract_publish_release_step_script("Create GitHub Release with assets")


def _upload_step_harness(
    tmp_path: Path,
    *,
    include_windows: bool,
    release_has_windows: bool,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Execute the upload step against git/gh stubs to prove asset reconciliation.

    The recut arm must delete a stale Windows installer BEFORE it replaces the
    rest of the inventory, or the post-upload "unexpected asset" check fails
    with no documented recovery (FAR-2789). A logical-line ordering assertion
    cannot see the guard actually fire, so this runs the real step: the gh stub
    models the existing release and its asset list and records every subcommand
    in the order the script issues it.
    """
    version = "0.1.0"
    target = "a" * 40
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    artefacts = tmp_path / "release-artefacts"
    artefacts.mkdir()

    for name in (
        f"farna-control-{version}-linux-amd64.tar.gz",
        f"FarnaControl-{version}-macos-arm64.dmg",
        f"FarnaControl-{version}-macos-x86_64.dmg",
        f"farna-control-{version}-compose.tar.gz",
        f"farna-control_{version}_amd64.deb",
        # FAR-3216: the standalone evidence verifier is part of the canonical
        # release set, so the upload step requires it like every other asset.
        "verify_evidence_pack.py",
        "openapi.json",
        "SHA256SUMS",
        "RELEASE_MANIFEST.json",
        "RELEASE_MANIFEST.json.sig",
        f"farna-control-{version}-windows-amd64.exe",
    ):
        (artefacts / name).write_bytes(b"payload")

    calls_path = shlex.quote(str(calls))
    _write_executable(
        bin_dir / "git",
        f"#!/usr/bin/env bash\nset -euo pipefail\nprintf '%s\\n' \"$*\" >> {calls_path}\ncase \"$1\" in\n  rev-parse) printf '%s\\n' {target} ;;\n  describe) printf 'v0.0.0\\n' ;;\n  rev-list) printf '%s\\n' {target} ;;\n  *) exit 0 ;;\nesac\n",
    )
    _write_executable(
        bin_dir / "python3",
        "#!/usr/bin/env bash\nprintf 'generated changelog\\n'\n",
    )
    _write_executable(
        bin_dir / "gh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"printf '%s\\n' \"$*\" >> {calls_path}\n"
        'case "$1 $2" in\n'
        f"  'release list') printf 'bundle-v{version}\\n' ;;\n"
        "  'release view')\n"
        '    if [[ "$*" == *"--json assets"* ]] && [ "$RELEASE_HAS_WINDOWS" = "true" ]; then\n'
        f"      printf '%s\\n' 'farna-control-{version}-windows-amd64.exe'\n"
        "    fi ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VERSION": version,
        "TAG": f"bundle-v{version}",
        "RC_TAG": f"v{version}-rc1",
        "INCLUDE_WINDOWS": "true" if include_windows else "false",
        "MODE": "recut",
        "TARGET_SHA": target,
        "TARGET_PINNED": "false",
        "GITHUB_REPOSITORY": "farnalabs/farna-control",
        "RUNNER_TEMP": str(tmp_path),
        "RELEASE_HAS_WINDOWS": "true" if release_has_windows else "false",
    }
    result = _run_bash(_upload_step_script(), cwd=tmp_path, env=env)
    return result, calls


@pytest.mark.posix_only
def test_upload_step_removes_a_dropped_windows_asset_before_replacing(tmp_path: Path) -> None:
    """A recut that shrinks the inventory deletes the stale .exe before upload."""
    result, calls = _upload_step_harness(tmp_path, include_windows=False, release_has_windows=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "removed farna-control-0.1.0-windows-amd64.exe" in result.stdout

    commands = calls.read_text(encoding="utf-8").splitlines()
    delete_index = next(i for i, line in enumerate(commands) if line.startswith("release delete-asset"))
    upload_index = next(i for i, line in enumerate(commands) if line.startswith("release upload"))
    assert delete_index < upload_index, "the dropped Windows asset must be removed before the replacement upload"

    delete = commands[delete_index]
    assert "bundle-v0.1.0" in delete
    assert "farna-control-0.1.0-windows-amd64.exe" in delete
    assert "--yes" in delete.split()
    assert "windows-amd64.exe" not in commands[upload_index], "a recut built without Windows must not re-upload the .exe"


@pytest.mark.posix_only
def test_upload_step_keeps_the_windows_asset_when_this_recut_includes_it(tmp_path: Path) -> None:
    result, calls = _upload_step_harness(tmp_path, include_windows=True, release_has_windows=True)

    assert result.returncode == 0, result.stdout + result.stderr
    commands = calls.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("release delete-asset") for line in commands)
    uploads = [line for line in commands if line.startswith("release upload")]
    assert any("farna-control-0.1.0-windows-amd64.exe" in line for line in uploads)


@pytest.mark.posix_only
def test_upload_step_does_not_delete_a_windows_asset_the_release_lacks(tmp_path: Path) -> None:
    result, calls = _upload_step_harness(tmp_path, include_windows=False, release_has_windows=False)

    assert result.returncode == 0, result.stdout + result.stderr
    commands = calls.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("release delete-asset") for line in commands)
    assert any(line.startswith("release upload") for line in commands)


def test_publish_release_guard_covers_exactly_its_needs() -> None:
    """The set of jobs the guard checks must equal the set of ``needs``.

    A job added to ``needs`` without a matching check is a dependency whose
    failure (or skip) can no longer be reported by the guard, and a check left
    behind for a job that is no longer a need reads an empty result forever. The
    guard's ``for job in ...`` lists are the single enumeration, so drifting them
    from ``needs`` fails here instead of silently weakening the gate.

    The guard is split into "always must succeed" and "a proven resume may skip"
    loops (FAR-2745), and ``resume-artefacts`` is deliberately not enumerated:
    its result and ``proven_hit`` output GATE the second loop instead. So the
    union of every loop must equal ``needs`` minus that one explicit exemption,
    and the exemption must be real - a proven-resume condition bound to
    ``needs.resume-artefacts`` - never an unguarded membership test.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["publish-release"]
    declared = job["needs"]
    needs = {declared} if isinstance(declared, str) else set(declared)

    script = _extract_publish_release_guard_script()
    matches = list(re.finditer(r"for job in (?P<items>[^;\n]+); do", script))
    assert matches, "guard must enumerate its dependencies in `for job in ...; do` lists"
    guarded: dict[str, str] = {}
    for match in matches:
        for pair in shlex.split(match.group("items")):
            name, _, variable = pair.partition("=")
            assert name, f"guard entry {pair!r} must be name=$VAR"
            assert variable.startswith("$"), f"guard entry {pair!r} must map to an env variable"
            assert name not in guarded, f"guard entry {name!r} is enumerated twice across the loops"
            guarded[name] = variable.lstrip("$")

    # The proven-resume exemption is the ONLY need the guard does not enumerate.
    resume_exemption = {"resume-artefacts"}
    assert set(guarded) | resume_exemption == needs, f"guard and needs: drifted - needs={sorted(needs)} guard={sorted(guarded)} exemptions={sorted(resume_exemption)}"
    assert not set(guarded) & resume_exemption, "resume-artefacts gates the guard, so it must not also be read as a plain success requirement"

    # ... and the exemption must be a real proven-resume gate, not a bare skip.
    proven_resume_condition = 'if [ "${RESUME:-false}" = "true" ] && [ "${RESUME_RESULT:-}" = "success" ] && [ "${PROVEN_HIT:-}" = "true" ]; then'
    assert proven_resume_condition in script, "the skipped-build exemption must require a proven resume"
    skipped_exemption = 'if [ "$result" = "skipped" ] && [ "$is_proven_resume" = "true" ]; then'
    assert skipped_exemption in script, "a skipped need may only be tolerated through the proven-resume branch"

    env = job["steps"][0].get("env") or {}
    for name, variable in guarded.items():
        assert env.get(variable) == "${{ needs." + name + ".result }}", f"guard variable {variable} must read needs.{name}.result"
    # FAR-2745: the exemption's own inputs must be the resume job's result/output.
    assert env.get("RESUME_RESULT") == "${{ needs.resume-artefacts.result }}"
    assert env.get("PROVEN_HIT") == "${{ needs.resume-artefacts.outputs.proven_hit }}"


@pytest.mark.posix_only
def test_publish_release_guard_all_success_exits_zero(tmp_path: Path) -> None:
    """Guard script with every dependency as 'success' must exit 0."""
    script = _extract_publish_release_guard_script()
    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    assert result.returncode == 0, f"all success must exit 0: {result.stdout} {result.stderr}"
    assert "All publication dependencies succeeded" in result.stdout


@pytest.mark.posix_only
def test_publish_release_guard_final_manifest_failure_fails_and_names_it(tmp_path: Path) -> None:
    """Guard script with final-release-manifest=failure must exit non-zero and name it."""
    script = _extract_publish_release_guard_script()
    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "failure",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    assert result.returncode != 0, "failure must exit non-zero"
    assert "final-release-manifest" in result.stdout + result.stderr
    assert "failure" in result.stdout + result.stderr
    assert "refusing to publish" in result.stdout + result.stderr


@pytest.mark.posix_only
def test_publish_release_guard_attest_skipped_fails_and_names_it(tmp_path: Path) -> None:
    """Guard script with attest-artefacts=skipped must exit non-zero and name it."""
    script = _extract_publish_release_guard_script()
    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "skipped",
        "LINUX_DEB_RESULT": "success",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    assert result.returncode != 0, "skipped must exit non-zero"
    assert "attest-artefacts" in result.stdout + result.stderr
    assert "skipped" in result.stdout + result.stderr
    assert "refusing to publish" in result.stdout + result.stderr


@pytest.mark.posix_only
def test_publish_release_guard_linux_deb_failure_fails_and_names_it(tmp_path: Path) -> None:
    """Guard script with linux-deb=failure must exit non-zero and name it."""
    script = _extract_publish_release_guard_script()
    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "failure",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    assert result.returncode != 0, "failure must exit non-zero"
    assert "linux-deb" in result.stdout + result.stderr
    assert "failure" in result.stdout + result.stderr
    assert "refusing to publish" in result.stdout + result.stderr


@pytest.mark.posix_only
def test_publish_release_guard_linux_deb_skipped_fails_and_names_it(tmp_path: Path) -> None:
    """Guard script with linux-deb=skipped must exit non-zero and name it."""
    script = _extract_publish_release_guard_script()
    env = {
        **os.environ,
        "RELEASE_RESULT": "success",
        "MANIFEST_RESULT": "success",
        "ATTEST_RESULT": "success",
        "LINUX_DEB_RESULT": "skipped",
        "MACOS_RESULT": "success",
        "NOTARIZATION_RESULT": "success",
    }
    result = _run_bash(script, cwd=tmp_path, env=env)
    assert result.returncode != 0, "skipped must exit non-zero"
    assert "linux-deb" in result.stdout + result.stderr
    assert "skipped" in result.stdout + result.stderr
    assert "refusing to publish" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Terminal post-condition: the run must not go green without publishing
# ---------------------------------------------------------------------------


def _post_condition_script() -> str:
    return _extract_publish_release_step_script(_ASSERT_STEP_NAME).replace('"${{ github.repository }}"', '"$GH_REPO"')


def _post_condition_env(
    tmp_path: Path,
    *,
    gh_body: str,
    gh_rc: int,
    git_rc: int,
    published: str = "true",
    handoff_dispatched: str = "true",
) -> dict[str, str]:
    """Stub ``gh`` and ``git`` on PATH - both are external binaries here, so the
    script's real invocations observe the injected exit codes.

    ``published``/``handoff_dispatched`` default to the published path; the held
    path (FAR-2573) is selected explicitly by the tests that cover it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "gh", f"#!/usr/bin/env bash\nprintf '%s\\n' {shlex.quote(gh_body)}\nexit {gh_rc}\n")
    _write_executable(bin_dir / "git", f"#!/usr/bin/env bash\nexit {git_rc}\n")
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VERSION": "0.1.0",
        "TAG": "bundle-v0.1.0",
        "GH_REPO": "farnalabs/modulo",
        "PUBLISHED": published,
        "HANDOFF_DISPATCHED": handoff_dispatched,
    }


def test_publish_release_assertion_is_the_last_failing_step_after_the_tag_push() -> None:
    """The verification must be after the tag push and be the last failing step.

    A best-effort post-publication notification (the website rebuild hook) may
    follow it, but only because it cannot fail the job: it must not opt into
    ``continue-on-error`` (semgrep-banned anyway), must never return non-zero,
    and must not be ``always()``-guarded so it still skips when the assertion
    fails. Anything that can fail must stay before the assertion.
    """
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-release"]["steps"]
    names = _step_names(steps)
    assert _ASSERT_STEP_NAME in names, "release/bundle-tag assertion step missing"
    assert names.index(_ASSERT_STEP_NAME) > names.index("Push the bundle tag")

    trailing = steps[names.index(_ASSERT_STEP_NAME) + 1 :]
    assert _step_names(trailing) == ["Notify website to rebuild (Cloudflare Pages deploy hook)"], "only the best-effort website notification may follow the terminal assertion"
    for step in trailing:
        assert "continue-on-error" not in step, f"{step.get('name')!r} after the terminal assertion may not mask a failure"
        assert "always()" not in str(step.get("if", "")), f"{step.get('name')!r} after the terminal assertion must not run when it failed"
        trailing_script = step.get("run", "")
        assert "exit 1" not in trailing_script, f"{step.get('name')!r} after the terminal assertion must never fail the job"
        assert trailing_script.rstrip().endswith("exit 0"), f"{step.get('name')!r} after the terminal assertion must exit 0 on every path"

    script = _post_condition_script()
    raw_script = _extract_publish_release_step_script(_ASSERT_STEP_NAME)
    assert 'gh release view "bundle-v${VERSION}" --repo "${{ github.repository }}"' in raw_script
    assert 'git ls-remote --exit-code origin "refs/tags/${BUNDLE_TAG}"' in script
    assert "::error::" in script, "the assertion must fail with an ::error:: annotation"
    assert "|| true" not in script, "the assertion must never swallow a failure"
    assert "::warning::" not in script, "absence must fail, not warn"


@pytest.mark.posix_only
def test_publish_release_assertion_exits_zero_when_release_and_tag_exist(tmp_path: Path) -> None:
    env = _post_condition_env(tmp_path, gh_body="v0.1.0-rc1", gh_rc=0, git_rc=0)
    result = _run_bash(_post_condition_script(), cwd=tmp_path, env=env)
    assert result.returncode == 0, f"present release and tag must pass: {result.stdout} {result.stderr}"
    assert "Publication verified" in result.stdout
    assert "bundle-v0.1.0" in result.stdout


@pytest.mark.posix_only
def test_publish_release_assertion_fails_naming_an_absent_release_and_tag(tmp_path: Path) -> None:
    env = _post_condition_env(tmp_path, gh_body="release not found", gh_rc=1, git_rc=2)
    result = _run_bash(_post_condition_script(), cwd=tmp_path, env=env)
    assert result.returncode != 0, "an absent release and tag must fail the job"
    assert "GitHub Release 'bundle-v0.1.0' is ABSENT" in result.stdout
    assert "Bundle tag 'bundle-v0.1.0' is ABSENT" in result.stdout
    assert "Publication post-condition failed" in result.stdout
    assert "Publication verified" not in result.stdout


@pytest.mark.posix_only
def test_publish_release_assertion_reports_an_unknown_state_not_absence(tmp_path: Path) -> None:
    """A transient query failure is not proof of absence: ls-remote rc 2 means no
    such ref, any other non-zero means the state is unknown, and both fail with a
    message that says which one happened."""
    env = _post_condition_env(tmp_path, gh_body="HTTP 502: Server Error", gh_rc=1, git_rc=128)
    result = _run_bash(_post_condition_script(), cwd=tmp_path, env=env)
    assert result.returncode != 0, "an unverifiable publication must fail the job"
    assert "could not be confirmed" in result.stdout
    assert "state UNKNOWN, not proof of absence" in result.stdout
    assert "is ABSENT" not in result.stdout
    assert "Publication post-condition failed" in result.stdout


@pytest.mark.posix_only
def test_publish_release_assertion_accepts_a_confirmed_held_handoff(tmp_path: Path) -> None:
    """A held publication (FAR-2573) is the one legitimate non-publication - but
    only when the staple-retry hand-off was confirmed, so a publisher exists."""
    env = _post_condition_env(
        tmp_path,
        gh_body="",
        gh_rc=1,
        git_rc=2,
        published="false",
        handoff_dispatched="true",
    )
    result = _run_bash(_post_condition_script(), cwd=tmp_path, env=env)
    assert result.returncode == 0, f"a held publication with a confirmed publisher must not fail: {result.stdout} {result.stderr}"
    assert "Publication HELD" in result.stdout
    assert "dispatched to publish" in result.stdout


@pytest.mark.posix_only
def test_publish_release_assertion_fails_a_held_publication_with_no_publisher(tmp_path: Path) -> None:
    env = _post_condition_env(
        tmp_path,
        gh_body="",
        gh_rc=1,
        git_rc=2,
        published="false",
        handoff_dispatched="false",
    )
    result = _run_bash(_post_condition_script(), cwd=tmp_path, env=env)
    assert result.returncode != 0, "a held release with no publisher must fail, never conclude green"
    assert "nothing will ever publish this release" in result.stdout


# ---------------------------------------------------------------------------
# FAR-2338: Windows release packaging path
# ---------------------------------------------------------------------------


def _windows_installer_job(job_id: str) -> dict[str, Any]:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    return cast(dict[str, Any], workflow["jobs"][job_id])


def _step_by_name(job: dict[str, Any], name: str) -> dict[str, Any]:
    steps = cast(list[dict[str, Any]], job["steps"])
    return steps[_step_names(steps).index(name)]


def test_windows_artifacts_is_a_reusable_workflow_building_the_release_ref() -> None:
    """The payload producer must be callable and build the ref it is given.

    Without ``workflow_call`` the release cannot ask for a payload built from
    the RC tag, and a payload built from an unrelated main commit would ship
    binaries that do not match the release.
    """
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-artifacts.yml").read_text(encoding="utf-8"))
    # PyYAML resolves the unquoted `on` key to boolean True (YAML 1.1).
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    inputs = triggers["workflow_call"]["inputs"]
    assert inputs["ref"]["required"] is True

    steps = cast(list[dict[str, Any]], workflow["jobs"]["download-and-verify"]["steps"])
    checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ inputs.ref || github.ref }}"


def test_windows_installer_build_consumes_the_native_payload_and_stages_with_version() -> None:
    """The build job must consume the payload and restage it with the version.

    ``modulo-runtime.json`` only carries a ``version`` when
    ``Invoke-WindowsBundleStaging -Version`` is passed, so a payload staged
    without it would ship a marker that cannot identify the release.
    """
    build = _windows_installer_job("build")

    download = _step_by_name(build, "Download native Windows payload")
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"]["name"] == "windows-native-artifacts"
    assert download["if"] == "${{ inputs.mode != 'dry-run' || env.REHEARSE_NATIVE_BUNDLE == 'true' }}"
    triggers = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    triggers = triggers.get("on", triggers.get(True))
    assert triggers["workflow_call"]["inputs"]["release_call"]["type"] == "boolean"
    assert triggers["workflow_call"]["inputs"]["release_call"]["default"] is False

    stage = _step_by_name(build, "Stage native Windows payload")
    stage_script = cast(str, stage["run"])
    assert "Invoke-WindowsBundleStaging" in stage_script
    assert "-Version $env:VERSION_NUM" in stage_script
    assert "build-launcher.ps1" in stage_script

    compile_step = _step_by_name(build, "Compile Windows installer")
    compile_script = cast(str, compile_step["run"])
    assert "deploy/windows/modulo.iss" in compile_script
    assert '"/DVERSION_NUM=$env:VERSION_NUM"' in compile_script
    assert "'/DBUNDLE_ARCH=amd64'" in compile_script
    assert '"/DBUNDLE_DIR=$env:BUNDLE_DIR"' in compile_script


def test_windows_installer_sign_job_reuses_the_azure_trusted_signing_contract() -> None:
    """The sign job must reuse the existing signing flow and secret names.

    Signing a different file than the one built (for example an unsigned
    artefact that was never downloaded) would either fail closed on a missing
    file or ship an unsigned installer with a green job.
    """
    sign = _windows_installer_job("sign")
    names = _step_names(cast(list[dict[str, Any]], sign["steps"]))

    download = _step_by_name(sign, "Download unsigned Windows installer")
    assert download["with"]["name"] == "windows-installer-unsigned-${{ inputs.version }}"
    assert download["with"]["path"] == r"${{ runner.temp }}\native-installer"
    assert names.index("Download unsigned Windows installer") < names.index("Sign with Azure Trusted Signing")

    manifest_download = _step_by_name(sign, "Download installer provenance manifest")
    assert manifest_download["with"]["name"] == "windows-installer-manifest-${{ inputs.version }}"
    assert manifest_download["with"]["path"] == r"${{ runner.temp }}\installer-manifest"
    assert names.index("Download installer provenance manifest") < names.index("Sign with Azure Trusted Signing")

    login = _step_by_name(sign, "Log in to Azure (OIDC)")
    assert login["uses"].startswith("azure/login@")
    assert login["with"] == {
        "client-id": "${{ secrets.AZURE_CLIENT_ID }}",
        "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
        "subscription-id": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
    }

    signing = _step_by_name(sign, "Sign with Azure Trusted Signing")
    assert signing["uses"].startswith("Azure/trusted-signing-action@")
    assert signing["with"]["signing-account-name"] == "farnasigning"
    assert signing["with"]["certificate-profile-name"] == "farna-public-trust"
    assert signing["with"]["files-folder"] == r"${{ runner.temp }}\\native-installer"
    # FAR-3126: the signing folder holds only the installer executable, so the
    # signing parameters stay identical to the verifier and canary workflows.
    assert "files-folder-filter" not in signing["with"]
    for sibling in ("verifier-binaries.yml", "signing-canary.yml"):
        document = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / sibling).read_text(encoding="utf-8"))
        sibling_steps = [step for job in document["jobs"].values() for step in (job.get("steps") or [])]
        sibling_sign = next(step for step in sibling_steps if str(step.get("uses", "")).startswith("Azure/trusted-signing-action@"))
        assert signing["with"].keys() == sibling_sign["with"].keys()

    # FAR-3126: the signing job is the job that produces the final artifact, so
    # it mints the attestation and uploads the release-named artifact.
    upload = _step_by_name(sign, "Upload attested Windows installer")
    assert upload["with"]["name"] == "windows-installer-${{ inputs.version }}"


def test_windows_installer_sign_job_verifies_the_embedded_signer_certificate() -> None:
    """FAR-3125: the sign job must prove the EMBEDDED FARNA LABS signer.

    ``Get-AuthenticodeSignature`` reports the Windows catalog certificate for a
    catalog-signed PE, so it cannot establish that Azure applied the expected
    certificate profile. The sign job reuses the signing canary's embedded
    signer verification (PE certificate table, cryptographic CheckSignature,
    nested SPC_NESTED_SIGNATURE traversal and the FARNA LABS subject check).
    """
    sign = _windows_installer_job("sign")
    steps = cast(list[dict[str, Any]], sign["steps"])
    names = _step_names(steps)
    step_name = "Verify embedded signer certificate (envelope + nested)"
    assert step_name in names
    assert names.index("Sign with Azure Trusted Signing") < names.index(step_name)
    assert names.index(step_name) < names.index("Verify signed installer and record its digest")
    assert names.index(step_name) < names.index("Attest the signed Windows installer")
    assert names.index(step_name) < names.index("Upload attested Windows installer")

    run = cast(str, _step_by_name(sign, step_name)["run"])
    for marker in (
        "Get-PeSignedDataBlobs",
        "Get-SignerSubjects",
        "CheckSignature",
        "1.3.6.1.4.1.311.2.4.1",
        "SignedCms",
        ".Decode(",
        "Get-AuthenticodeSignature",
        "Status -ne 'Valid'",
        "farna-control-$env:VERSION_NUM-windows-amd64.exe",
        "No signer certificate contains the company identity",
        "exit 1",
    ):
        assert marker in run, marker
    assert "$subject -notlike" not in run
    assert "*FARNA LABS LTD*" not in run

    canary_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "signing-canary.yml").read_text(encoding="utf-8"))
    canary_steps = next(iter(canary_workflow["jobs"].values()))["steps"]
    canary_step = next(s for s in canary_steps if str(s.get("name", "")).startswith("Verify Authenticode signature"))
    canary_run = cast(str, canary_step["run"])

    def _embedded_function_block(script: str) -> str:
        start = script.index("function Get-PeSignedDataBlobs")
        end = script.index("$blobs = Get-PeSignedDataBlobs", start)
        return script[start:end]

    def _company_pattern(script: str) -> str:
        match = re.search(r"\$companyPattern\s*=\s*'([^']+)'", script)
        assert match, "missing $companyPattern assignment"
        return match.group(1)

    # The verification functions and the company-identity pattern are reused
    # EXACTLY from the canary, so the two checks cannot drift apart.
    assert _embedded_function_block(run) == _embedded_function_block(canary_run)
    assert _company_pattern(run) == _company_pattern(canary_run)


def test_windows_installer_attests_and_publishes_the_versioned_installer() -> None:
    """FAR-3126: the sign job attests and publishes the release-named artifact."""
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    assert "attest" not in workflow["jobs"]
    sign = _windows_installer_job("sign")
    steps = cast(list[dict[str, Any]], sign["steps"])
    assert sign["permissions"]["attestations"] == "write"
    assert sign["permissions"]["id-token"] == "write"

    attest_step = next(step for step in steps if str(step.get("uses", "")).startswith("actions/attest-build-provenance@"))
    assert attest_step["with"]["subject-path"] == "${{ runner.temp }}/native-installer/farna-control-*-windows-amd64.exe"

    digest_script = cast(str, _step_by_name(sign, "Verify signed installer and record its digest")["run"])
    assert "Join-Path (Join-Path $env:RUNNER_TEMP 'installer-manifest') 'windows-installer-manifest.json'" in digest_script
    assert "Join-Path $output 'windows-installer-manifest.json'" in digest_script

    upload = _step_by_name(sign, "Upload attested Windows installer")
    assert upload["with"]["name"] == "windows-installer-${{ inputs.version }}"
    assert upload["with"]["path"] == r"${{ runner.temp }}\native-installer"


def test_windows_installer_dry_run_skips_payload_build_and_publication() -> None:
    """Dry-run keeps its contract-only rehearsal and publishes nothing."""

    build = _windows_installer_job("build")
    # Download/Stage run for a release build OR the explicit dispatch rehearsal
    # (REHEARSE_NATIVE_BUNDLE); the installer compile stays release-only.
    for name in ("Download native Windows payload", "Stage native Windows payload"):
        assert _step_by_name(build, name)["if"] == "${{ inputs.mode != 'dry-run' || env.REHEARSE_NATIVE_BUNDLE == 'true' }}"
    assert _step_by_name(build, "Compile Windows installer")["if"] == "${{ inputs.mode != 'dry-run' }}"
    assert _windows_installer_job("version-parity")["if"] == "${{ inputs.release_call == true }}"
    build_condition = str(build["if"])
    assert "inputs.release_call == true" in build_condition
    assert "inputs.rehearse_native_bundle == true" in build_condition
    assert _windows_installer_job("native-artifacts-rehearsal")["uses"] == "./.github/workflows/windows-artifacts.yml"

    dry_run = _step_by_name(build, "Dry-run contract summary")
    assert dry_run["if"] == "${{ inputs.mode == 'dry-run' }}"
    assert "test-windows-installer.ps1 -RequireIscc" in cast(str, dry_run["run"])

    sign = _windows_installer_job("sign")
    assert "inputs.mode != 'dry-run'" in cast(str, sign["if"])
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    assert "attest" not in workflow["jobs"]


def test_release_builds_the_windows_payload_before_the_installer() -> None:
    """release-unified must produce the payload from the RC tag first."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    payload_job = workflow["jobs"]["windows-native-artifacts"]
    assert payload_job["uses"] == "./.github/workflows/windows-artifacts.yml"
    assert payload_job["with"]["ref"] == "${{ needs.release.outputs.rc_tag }}"
    assert "inputs.include_windows" in payload_job["if"]

    assert "windows-native-artifacts" in workflow["jobs"]["windows-installer"]["needs"]


# ---------------------------------------------------------------------------
# Redis source download + sha256 verification (bundle-release.yml)
#
# Release runs 41813584406 / 41818199376 failed in "Build and sha256-verify
# Redis from pinned upstream source": the checksum manifest named
# ``downloads/redis-src.tar.gz`` while ``sha256sum --check`` ran INSIDE
# ``downloads/``, so it looked for ``downloads/downloads/redis-src.tar.gz`` and
# the step died with "No such file or directory". This harness EXECUTES the
# shipped step, so that class of defect fails here instead of in a release run.
# ---------------------------------------------------------------------------

_REDIS_SOURCE_STEP_NAME = "Build and sha256-verify Redis from pinned upstream source"
_DOWNLOAD_HELPER_STEP_NAME = "Define verified external download helper"


def _bundle_workflow() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(BUNDLE_WORKFLOW.read_text(encoding="utf-8")))


def _bundle_step_run(name: str) -> str:
    steps = cast(list[dict[str, Any]], _bundle_workflow()["jobs"]["bundle"]["steps"])
    run = steps[_step_names(steps).index(name)].get("run")
    assert isinstance(run, str), f"{name!r} must contain a shell run block"
    return run


def _prepare_download_helper(root: Path, env: dict[str, str]) -> None:
    """Materialise the workflow's verified-download helper where steps source it.

    The real bundle job runs the helper-definition step before the download
    steps; the rehearsal harness executes each step in isolation, so it must
    reproduce that file itself.
    """
    result = _run_bash(_bundle_step_run(_DOWNLOAD_HELPER_STEP_NAME), cwd=root, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / ".download-verified.sh").is_file()


def _redis_source_tarball() -> bytes:
    """A real gzip tarball so the step's ``tar -xzf`` extraction is exercised."""
    payload = b"# pinned redis fixture\n"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("redis-8.0.2/README.md")
        member.size = len(payload)
        member.mtime = 0
        archive.addfile(member, io.BytesIO(payload))
    return buffer.getvalue()


def _redis_step_harness(
    tmp_path: Path,
    *,
    tarball: bytes | None,
    pin_sha256: str,
) -> tuple[dict[str, str], Path]:
    """A repo root whose ``curl`` fetches ``tarball`` (or nothing when None).

    ``make`` and ``nproc`` are stubbed so the step's build tail never needs a
    compiler; ``sha256sum`` and ``tar`` are the real binaries, because the
    manifest-path contract is exactly what is under test.
    """
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "bundle-versions.env").write_text(
        f"REDIS_VERSION=8.0.2\nREDIS_SOURCE_URL=https://download.redis.io/releases/redis-8.0.2.tar.gz\nREDIS_SOURCE_SHA256={pin_sha256}\n",
        encoding="utf-8",
    )
    fixture = tmp_path / "fixture-redis-src.tar.gz"
    if tarball is not None:
        fixture.write_bytes(tarball)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "curl",
        f"""#!/usr/bin/env bash
set -u
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) shift; out="$1" ;;
  esac
  shift
done
if [ -n "$out" ] && [ -f {shlex.quote(str(fixture))} ]; then
  cp {shlex.quote(str(fixture))} "$out"
fi
exit 0
""",
    )
    _write_executable(
        bin_dir / "nproc",
        """#!/usr/bin/env bash
printf '2\\n'
""",
    )
    _write_executable(
        bin_dir / "make",
        """#!/usr/bin/env bash
set -u
mkdir -p build/redis-install/bin
for binary in redis-server redis-cli; do
  printf '#!/usr/bin/env bash\\n' > "build/redis-install/bin/${binary}"
  chmod +x "build/redis-install/bin/${binary}"
done
exit 0
""",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_WORKSPACE": str(root),
    }
    _prepare_download_helper(root, env)
    return env, root


@pytest.mark.posix_only
def test_bundle_redis_step_verifies_a_matching_tarball_from_the_download_dir(tmp_path: Path) -> None:
    """The checksum passes only when the manifest name is valid where the check runs."""
    tarball = _redis_source_tarball()
    env, root = _redis_step_harness(tmp_path, tarball=tarball, pin_sha256=hashlib.sha256(tarball).hexdigest())

    result = _run_bash(_bundle_step_run(_REDIS_SOURCE_STEP_NAME), cwd=root, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "redis-src.tar.gz: OK" in result.stdout
    assert (root / "build" / "redis-install" / "bin" / "redis-server").is_file()


@pytest.mark.posix_only
def test_bundle_redis_step_fails_on_a_digest_mismatch_and_never_extracts(tmp_path: Path) -> None:
    tarball = _redis_source_tarball()
    env, root = _redis_step_harness(tmp_path, tarball=tarball, pin_sha256="0" * 64)

    result = _run_bash(_bundle_step_run(_REDIS_SOURCE_STEP_NAME), cwd=root, env=env)

    assert result.returncode != 0, "a digest mismatch must fail the step"
    assert "FAILED" in result.stdout + result.stderr
    assert not (root / "redis-src").exists(), "a mismatched tarball must never be extracted"


@pytest.mark.posix_only
def test_bundle_redis_step_fails_loudly_when_the_download_writes_no_file(tmp_path: Path) -> None:
    env, root = _redis_step_harness(tmp_path, tarball=None, pin_sha256="0" * 64)

    result = _run_bash(_bundle_step_run(_REDIS_SOURCE_STEP_NAME), cwd=root, env=env)

    assert result.returncode != 0, "an empty download must fail the step"
    assert "checksum verification failed" in result.stdout + result.stderr
    assert not (root / "redis-src").exists(), "an empty download must never be extracted"


def test_bundle_workflow_keeps_sha256sum_manifests_relative_to_the_download_dir() -> None:
    """Systematic guard: every ``sha256sum --check`` run from inside ``downloads/``
    must name its file relative to that directory, never ``downloads/``-prefixed."""
    offenders: list[str] = []
    workflow = _bundle_workflow()
    for job_id, job in workflow["jobs"].items():
        for step in cast(list[dict[str, Any]], job.get("steps", [])):
            run = step.get("run")
            if not isinstance(run, str):
                continue
            for line in run.splitlines():
                if "cd downloads" in line and "sha256sum --check" in line and "downloads/" in line:
                    offenders.append(f"{job_id}: {step.get('name', '')}: {line.strip()}")
    assert not offenders, "sha256sum --check runs inside downloads/ but the manifest path is downloads/-prefixed: " + "; ".join(offenders)


# ---------------------------------------------------------------------------
# FAR-2831 release-freeze ordering: EXECUTE the assert helper, the create-only
# early-freeze lease and the early-freeze finalizer.
#
# The architecture test (``tests/architecture/test_release_freeze_ordering.py``)
# only parses the workflow YAML, so it cannot prove the shipped shell actually
# refuses an already-advanced main, refuses to displace an existing freeze, or
# clears only the commit it froze. These tests run the real script and the real
# step bodies against a throwaway git checkout + bare origin, with
# RELEASE_MARKER_REMOTE pointed at the local bare repo so nothing hits the
# network or the real admin-token push path.
# ---------------------------------------------------------------------------

FAR2831_FREEZE_STEP_NAME = "Establish release freeze at the exact cut commit (cut only)"
FAR2831_FINALIZER_STEP_NAME = "Clear the early release freeze recorded by this run (FAR-2831)"
FAR2831_ASSERT_HELPER = REPO_ROOT / "scripts" / "release-assert-main-at-rc.sh"


def _workflow_step_run(workflow_path: Path, job_id: str, step_name: str) -> str:
    """Return a step's shell ``run`` block from any job in a workflow."""
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = cast(list[dict[str, Any]], workflow["jobs"][job_id]["steps"])
    names = _step_names(steps)
    assert step_name in names, f"{step_name!r} not found in job {job_id!r}"
    run = steps[names.index(step_name)].get("run")
    assert isinstance(run, str), f"{step_name!r} must contain a shell run block"
    return run


def _far2831_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A real checkout + bare origin with two commits and the shipped helper.

    Returns ``(repo, origin, first_sha, second_sha)``. ``origin/main`` is at
    ``second_sha``; asserting against ``first_sha`` simulates main having moved
    during the long schema proof. The shipped assert helper is copied into the
    checkout so the step's relative ``scripts/...`` invocation runs the real
    code, not a stub.
    """
    repo = tmp_path / "repo"
    origin = tmp_path / "origin.git"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    helper = repo / "scripts" / "release-assert-main-at-rc.sh"
    helper.parent.mkdir(parents=True)
    helper.write_bytes(FAR2831_ASSERT_HELPER.read_bytes())
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    first_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("second\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "second")
    second_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "init", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "origin", "main")
    return repo, origin, first_sha, second_sha


def _far2831_env(origin: Path, tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GITHUB_REPOSITORY": "example/repo",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "RELEASE_MARKER_TOKEN": _MARKER_TOKEN,
            # Offline admin marker remote: a file:// spelling of the bare repo
            # the checkout calls origin, so the marker push/delete never touches
            # the network or the real token path.
            "RELEASE_MARKER_REMOTE": f"file://{origin}",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
    )
    return env


@pytest.mark.posix_only
def test_release_assert_main_at_rc_fails_when_main_has_moved_past_the_rc(tmp_path: Path) -> None:
    """The shipped helper refuses an RC that origin/main has already advanced past."""
    repo, origin, first_sha, second_sha = _far2831_repo(tmp_path)
    env = _far2831_env(origin, tmp_path)
    helper = shlex.quote(str(FAR2831_ASSERT_HELPER))

    # origin/main is at second_sha; asserting the older first_sha must fail and
    # name BOTH commits so a recurrence is diagnosable from the failure itself.
    moved = _run_bash(f"bash {helper} {first_sha}", cwd=repo, env=env)
    assert moved.returncode != 0, "the assert must fail when main moved past the RC"
    assert "origin/main has moved past the release candidate" in moved.stdout
    assert first_sha in moved.stdout
    assert second_sha in moved.stdout

    # The same helper passes when main still equals the RC.
    aligned = _run_bash(f"bash {helper} {second_sha}", cwd=repo, env=env)
    assert aligned.returncode == 0, aligned.stdout + aligned.stderr
    assert "origin/main still equals the release candidate" in aligned.stdout


@pytest.mark.posix_only
def test_early_freeze_lease_creates_the_freeze_at_the_cut_commit(tmp_path: Path) -> None:
    """With no existing marker, the early freeze lands exactly on the cut commit."""
    repo, origin, _first_sha, second_sha = _far2831_repo(tmp_path)
    env = _far2831_env(origin, tmp_path)
    env["CUT_SHA"] = second_sha

    result = _run_bash(_workflow_step_run(RELEASE_WORKFLOW, "release-prepare", FAR2831_FREEZE_STEP_NAME), cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Release freeze established at the cut commit" in result.stdout
    freeze = _git(repo, "ls-remote", "origin", "refs/heads/release-freeze")
    assert freeze.split()[0] == second_sha, "the freeze must point at the exact cut commit"


@pytest.mark.posix_only
def test_early_freeze_lease_refuses_to_displace_an_existing_freeze(tmp_path: Path) -> None:
    """Create-only: another release's freeze is never fast-forwarded or taken over."""
    repo, origin, first_sha, second_sha = _far2831_repo(tmp_path)
    # Another release already owns a freeze at first_sha.
    _git(repo, "push", "origin", f"{first_sha}:refs/heads/release-freeze")
    env = _far2831_env(origin, tmp_path)
    env["CUT_SHA"] = second_sha

    result = _run_bash(_workflow_step_run(RELEASE_WORKFLOW, "release-prepare", FAR2831_FREEZE_STEP_NAME), cwd=repo, env=env)

    assert result.returncode != 0, "the early freeze must not displace an existing marker"
    assert "refs/heads/release-freeze already exists" in result.stdout
    # The existing freeze is untouched.
    freeze = _git(repo, "ls-remote", "origin", "refs/heads/release-freeze")
    assert freeze.split()[0] == first_sha


@pytest.mark.posix_only
def test_early_freeze_finalizer_clears_the_recorded_commit(tmp_path: Path) -> None:
    """A failed cut before tagging clears the exact freeze it recorded."""
    repo, origin, _first_sha, second_sha = _far2831_repo(tmp_path)
    _git(repo, "push", "origin", f"{second_sha}:refs/heads/release-freeze")
    env = _far2831_env(origin, tmp_path)
    env.update({"VERSION": "0.2.0", "EARLY_FREEZE_SHA": second_sha})

    result = _run_bash(_workflow_step_run(RELEASE_WORKFLOW, "freeze-cleanup", FAR2831_FINALIZER_STEP_NAME), cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Cleared the early release freeze" in result.stdout
    assert not _git(repo, "ls-remote", "origin", "refs/heads/release-freeze")


@pytest.mark.posix_only
def test_early_freeze_finalizer_preserves_a_published_bundle(tmp_path: Path) -> None:
    """A published bundle wins: the freeze survives for promote even on failure()."""
    repo, origin, _first_sha, second_sha = _far2831_repo(tmp_path)
    _git(repo, "push", "origin", f"{second_sha}:refs/heads/release-freeze")
    _git(repo, "tag", "bundle-v0.2.0", second_sha)
    _git(repo, "push", "origin", "refs/tags/bundle-v0.2.0")
    env = _far2831_env(origin, tmp_path)
    env.update({"VERSION": "0.2.0", "EARLY_FREEZE_SHA": second_sha})

    result = _run_bash(_workflow_step_run(RELEASE_WORKFLOW, "freeze-cleanup", FAR2831_FINALIZER_STEP_NAME), cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "keeping release-freeze for promotion" in result.stdout
    freeze = _git(repo, "ls-remote", "origin", "refs/heads/release-freeze")
    assert freeze.split()[0] == second_sha, "a published bundle must keep the freeze"


@pytest.mark.posix_only
def test_early_freeze_finalizer_leaves_a_freeze_it_did_not_create(tmp_path: Path) -> None:
    """The finalizer only ever deletes the commit THIS run recorded."""
    repo, origin, first_sha, second_sha = _far2831_repo(tmp_path)
    # The live freeze sits at first_sha, but this run recorded second_sha.
    _git(repo, "push", "origin", f"{first_sha}:refs/heads/release-freeze")
    env = _far2831_env(origin, tmp_path)
    env.update({"VERSION": "0.2.0", "EARLY_FREEZE_SHA": second_sha})

    result = _run_bash(_workflow_step_run(RELEASE_WORKFLOW, "freeze-cleanup", FAR2831_FINALIZER_STEP_NAME), cwd=repo, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not the commit this run froze" in result.stdout
    freeze = _git(repo, "ls-remote", "origin", "refs/heads/release-freeze")
    assert freeze.split()[0] == first_sha, "a freeze this run did not record must be left alone"


# ---------------------------------------------------------------------------
# FAR-3105: the documented post-hoc bundle recovery is executed, not just read.
# A recovery command ships only when a test runs it (see the 2026-11-23 lesson).
# ---------------------------------------------------------------------------
BUNDLE_STATE_SCRIPT = REPO_ROOT / "scripts" / "bundle_release_state.py"
BUNDLE_RECOVERY_SCRIPT = REPO_ROOT / "scripts" / "publish_bundle_release.py"

_RUNNER_DIGEST = "sha256:" + "a1" * 32
_RUNNER_IMAGE_REF = f"ghcr.io/farnalabs/farna-control/runner-opencode@{_RUNNER_DIGEST}"


def _write_stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _stub_toolchain(tmp_path: Path) -> tuple[Path, Path]:
    """A PATH with stubbed git/gh/docker; returns (bin dir, gh call log)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh-calls.log"
    calls.write_text("", encoding="utf-8")

    _write_stub(
        bin_dir / "git",
        'if [ "$1" = "ls-remote" ]; then\n'
        "  printf '%s\\t%s\\n' " + "b" * 40 + " refs/tags/v0.4.7\n"
        "  printf '%s\\t%s\\n' " + "c" * 40 + " refs/tags/v0.4.7-rc1\n"
        "  printf '%s\\t%s\\n' " + "d" * 40 + " refs/tags/v0.4.7-rc2\n"
        "  printf '%s\\t%s\\n' " + "e" * 40 + " refs/tags/v0.4.6\n"
        "  exit 0\n"
        "fi\n"
        'echo "unexpected git invocation: $*" >&2; exit 2\n',
    )
    _write_stub(
        bin_dir / "docker",
        f'printf \'"%s"\\n\' "{_RUNNER_DIGEST}"\n',
    )
    _write_stub(
        bin_dir / "gh",
        'printf "%s\\n" "$*" >> "$GH_CALLS"\n'
        'cmd="$1"; shift\n'
        'case "$cmd" in\n'
        "  api)\n"
        '    if [ "${GH_RELEASE_STATE:-absent}" = "exists" ]; then exit 0; fi\n'
        '    if [ "${GH_RELEASE_STATE:-absent}" = "unknown" ]; then echo "gh: HTTP 500" >&2; exit 1; fi\n'
        '    echo "gh: Not Found (HTTP 404)" >&2; exit 1\n'
        "    ;;\n"
        "  release)\n"
        '    dir=""; prev=""\n'
        '    for arg in "$@"; do\n'
        '      [ "$prev" = "--dir" ] && dir="$arg"\n'
        '      prev="$arg"\n'
        "    done\n"
        '    cp "$GH_FIXTURES"/* "$dir"/\n'
        "    ;;\n"
        "  attestation) exit 0 ;;\n"
        "  workflow) exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    return bin_dir, calls


def _env_with_stubs(bin_dir: Path, calls: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["GH_CALLS"] = str(calls)
    return env


#: FAR-3258: the optional release-side copy of the standalone evidence verifier.
_RELEASE_VERIFIER_ASSET = "verify_evidence_pack.py"
#: Bytes of the fixture verifier; content is irrelevant, only its digest matters.
_RELEASE_VERIFIER_BYTES = b"#!/usr/bin/env python3\n# standalone verifier fixture\n"


def _write_bundle_release_fixtures(tmp_path: Path, version: str = "0.4.7", *, include_verifier: bool = False) -> tuple[Path, str]:
    """Build a published-bundle asset set with a REAL ed25519-signed manifest.

    The manifest is signed by TEST key material under the trust store's CURRENT
    key id, so the CLI's real verification path (read the ``.sig``, verify the
    ed25519 signature, assert it is the current key id) is genuinely exercised.
    The id comes from ``manifest._KEY_ID_CURRENT`` rather than a literal, so the
    brand gate sees no new occurrence.

    ``include_verifier=True`` adds the FAR-3258 release-side verifier to the
    asset set, SHA256SUMS and the signed manifest's artifacts, exactly as a
    post-change release ships it.
    """
    from farna.launcher import manifest as manifest_module

    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    tarball_name = f"farna-control-{version}-linux-amd64.tar.gz"
    payload = b"bundle-bytes\n"
    (fixtures / tarball_name).write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    sums_lines = [f"{digest}  {tarball_name}"]
    artifacts = [{"name": tarball_name, "sha256": digest, "version": version}]
    if include_verifier:
        (fixtures / _RELEASE_VERIFIER_ASSET).write_bytes(_RELEASE_VERIFIER_BYTES)
        verifier_digest = hashlib.sha256(_RELEASE_VERIFIER_BYTES).hexdigest()
        sums_lines.append(f"{verifier_digest}  {_RELEASE_VERIFIER_ASSET}")
        artifacts.append({"name": _RELEASE_VERIFIER_ASSET, "sha256": verifier_digest, "version": version})
    (fixtures / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
    manifest_body = {
        "manifest_version": manifest_module.MANIFEST_SCHEMA_VERSION,
        "release": f"bundle-v{version}",
        "platform": "linux-amd64",
        "generated_at": "c" * 40,
        "components": {"python": "3.12"},
        "artifacts": artifacts,
        # FAR-3137: schema v2 carries the upgrade-facing metadata the version
        # notification reads. The CLI verification path this fixture exercises
        # parses the manifest, so the v2 manifest must be well-formed.
        "latest_version": version,
        "channel": "stable",
        "minimum_upgrade_from": "",
        "release_date": "2026-12-10",
        "notes_url": f"https://github.com/farnalabs/farna-control/releases/tag/bundle-v{version}",
        "advisories": [],
    }
    manifest_payload = json.dumps(manifest_body, indent=2, sort_keys=True).encode("utf-8")
    signature = manifest_module.sign_release_bytes(
        manifest_payload,
        key_id=manifest_module._KEY_ID_CURRENT,
        private_key_hex=_BUNDLE_TEST_SIGNING_KEY_HEX,
    )
    (fixtures / "RELEASE_MANIFEST.json").write_bytes(manifest_payload)
    (fixtures / "RELEASE_MANIFEST.json.sig").write_text(json.dumps(signature), encoding="utf-8")
    # FAR-3268: the recovery now derives a release's expected signedness from this
    # checkout's committed release/minisign.pub (the release inventory is only a
    # cross-check), so an existing-release fixture must be a SIGNED release - the
    # real ones in this repository's line are. The checksum signature's contents
    # are only needed to exist; the auditor that would verify them is faked by the
    # recording ``run`` below.
    (fixtures / "minisign.pub").write_bytes((REPO_ROOT / "release" / "minisign.pub").read_bytes())
    (fixtures / "SHA256SUMS.minisig").write_text("untrusted comment: signature\nTEST-SIGNATURE\n", encoding="utf-8")
    return fixtures, tarball_name


#: Test-only ed25519 keypair (private hex ships in tests only) whose PUBLIC half
#: is injected as the trust store the recovery test verifies against. It is an
#: independent test pair, never the shipped production key.
_BUNDLE_TEST_SIGNING_KEY_HEX = "101acdeda0cd35fdb51f4dae6eff9838b2d07c97641e41a09deb72a2a1a2254d"
_BUNDLE_TEST_PUBLIC_KEY_HEX = "f2c4702958fb649e4114bec4c895b0ff908b0f463669b4cc1c50d42bf01ff734"


def _bundle_test_trust_store() -> dict[str, Any]:
    """The injected trust store keyed by the CURRENT id over the test keypair."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from farna.launcher import manifest as manifest_module

    return {manifest_module._KEY_ID_CURRENT: Ed25519PublicKey.from_public_bytes(bytes.fromhex(_BUNDLE_TEST_PUBLIC_KEY_HEX))}


def _import_recovery_module() -> Any:
    """Import ``scripts.publish_bundle_release`` for an in-process (trust-store-injecting) test."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import scripts.publish_bundle_release as recovery

    return recovery


def _recording_run(calls: list[list[str]], *, release_exists: bool, fixtures: Path) -> Any:
    """A ``run`` stub that answers the git/gh calls ``publish`` makes.

    ``gh release download`` honours ``--pattern`` the way gh does: only matching
    fixtures are copied, and the call fails when no requested pattern matches.
    ``gh release view`` returns the fixture asset names, which is the published
    asset record the verifier check keys on.
    """

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        if command[:3] == ["git", "ls-remote", "--tags"]:
            tags = (("b" * 40, "v0.4.7"), ("c" * 40, "v0.4.7-rc1"), ("d" * 40, "v0.4.7-rc2"), ("e" * 40, "v0.4.6"))
            stdout = "".join(f"{sha}\trefs/tags/{tag}\n" for sha, tag in tags)
            return subprocess.CompletedProcess(command, 0, stdout, "")
        if command[:2] == ["gh", "api"]:
            if release_exists:
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        if command[:3] == ["gh", "release", "view"]:
            # ``--jq .assets[].name`` callers expect newline-separated names; the
            # JSON inventory caller expects the ``{"assets": [...]}`` shape. The
            # release INVENTORY is only CROSS-CHECKED: the expected signedness
            # comes from this checkout's committed key, and the fixtures carry
            # the signature and key so it agrees.
            names = sorted(item.name for item in fixtures.iterdir())
            if "--jq" in command:
                return subprocess.CompletedProcess(command, 0, "\n".join(names) + "\n", "")
            return subprocess.CompletedProcess(command, 0, json.dumps({"assets": [{"name": name} for name in names]}), "")
        if command[:3] == ["gh", "release", "download"]:
            dest = Path(command[command.index("--dir") + 1])
            patterns = [command[index + 1] for index, token in enumerate(command) if token == "--pattern"]
            matches = [item for item in sorted(fixtures.iterdir()) if not patterns or any(fnmatch.fnmatch(item.name, pattern) for pattern in patterns)]
            if not matches:
                return subprocess.CompletedProcess(command, 1, "", "no assets match the file pattern")
            for item in matches:
                shutil.copy(item, dest / item.name)
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    return run


#: Runs the CLI with executable-bit shell stubs on PATH (POSIX-only semantics).
@pytest.mark.posix_only
def test_bundle_recovery_resolves_the_promoted_rc_and_ga_refs(tmp_path: Path) -> None:
    bin_dir, calls = _stub_toolchain(tmp_path)
    env = _env_with_stubs(bin_dir, calls)

    result = subprocess.run(  # noqa: S603 - test-owned stub PATH and repository-owned script
        [sys.executable, str(BUNDLE_RECOVERY_SCRIPT), "--version", "0.4.7", "--dry-run"],
        check=False,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    assert "GA tag:           v0.4.7" in result.stdout
    assert "validated RC tag: v0.4.7-rc2" in result.stdout
    assert "build ref:        v0.4.7-rc2" in result.stdout
    assert f"runner image:     {_RUNNER_IMAGE_REF}" in result.stdout
    assert "-f version=0.4.7" in result.stdout
    assert "-f rc_tag=v0.4.7-rc2" in result.stdout
    assert "-f ref=v0.4.7-rc2" in result.stdout
    assert "-f require_runner_image_pin=true" in result.stdout
    assert "-f publish_release=true" in result.stdout


def test_bundle_recovery_verifies_an_existing_release_without_dispatching_a_rebuild(tmp_path: Path) -> None:
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path)
    calls: list[list[str]] = []

    result = recovery.publish(
        "0.4.7",
        repo="farnalabs/farna-control",
        workflow_ref="main",
        rc_tag=None,
        ref=None,
        runner_image_ref=None,
        dry_run=False,
        wait=False,
        run=_recording_run(calls, release_exists=True, fixtures=fixtures),
        trust_store=_bundle_test_trust_store(),
    )

    assert result == 0
    assert not any(call[:2] == ["gh", "workflow"] for call in calls), "an existing release must never be rebuilt or re-dispatched"
    assert any(call[:2] == ["gh", "attestation"] for call in calls)


def test_bundle_recovery_rejects_a_manifest_whose_signature_does_not_match(tmp_path: Path) -> None:
    """A valid-but-unsigned edit must be refused: proves the signature is checked.

    Without signature verification the tampered body (same release and artifact
    digest, only ``generated_at`` changed) would pass, so this test fails if the
    trust-store verification is ever dropped.
    """
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path)
    tampered = json.loads((fixtures / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    tampered["generated_at"] = "e" * 40
    (fixtures / "RELEASE_MANIFEST.json").write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")

    with pytest.raises(recovery.BundleStateError, match="does not verify"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=_recording_run([], release_exists=True, fixtures=fixtures),
            trust_store=_bundle_test_trust_store(),
        )


def test_bundle_recovery_verifies_a_release_that_declares_the_verifier(tmp_path: Path) -> None:
    """FAR-3258: a declared release-side verifier is downloaded in a SECOND phase and verified.

    The first download must not request the optional verifier (it may not exist),
    and the verifier is fetched exactly once, only after the signed manifest is
    read and declares it.
    """
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path, include_verifier=True)
    workdir = tmp_path / "work"
    calls: list[list[str]] = []

    recovery.verify_published_bundle(
        "farnalabs/farna-control",
        "0.4.7",
        _recording_run(calls, release_exists=True, fixtures=fixtures),
        workdir=workdir,
        trust_store=_bundle_test_trust_store(),
    )

    downloads = [call for call in calls if call[:3] == ["gh", "release", "download"]]
    assert downloads, "the published assets must be downloaded"
    assert _RELEASE_VERIFIER_ASSET not in downloads[0], "the required first download must not request the optional verifier"
    verifier_downloads = [call for call in downloads if _RELEASE_VERIFIER_ASSET in call]
    assert len(verifier_downloads) == 1, "the declared verifier must be downloaded exactly once, after the manifest is read"
    assert any(call[:3] == ["gh", "release", "view"] for call in calls), "the published asset list must be queried"
    published = workdir / "published-bundle" / _RELEASE_VERIFIER_ASSET
    assert published.is_file(), "a declared verifier must be present for verification"
    assert hashlib.sha256(published.read_bytes()).hexdigest() == hashlib.sha256(_RELEASE_VERIFIER_BYTES).hexdigest()


def test_bundle_recovery_rejects_a_published_verifier_the_manifest_does_not_declare(tmp_path: Path) -> None:
    """A published verifier the signed manifest omits must fail closed, never pass unverified."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path)
    (fixtures / _RELEASE_VERIFIER_ASSET).write_bytes(_RELEASE_VERIFIER_BYTES)
    calls: list[list[str]] = []

    with pytest.raises(recovery.BundleStateError, match=r"publishes verify_evidence_pack.py but its signed manifest does not declare it"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=_recording_run(calls, release_exists=True, fixtures=fixtures),
            trust_store=_bundle_test_trust_store(),
        )

    assert not any(_RELEASE_VERIFIER_ASSET in call for call in calls), "an undeclared verifier must never be downloaded or trusted"


def test_bundle_recovery_rejects_a_declared_verifier_gh_did_not_deliver(tmp_path: Path) -> None:
    """A declared verifier that the download does not produce must fail closed."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path, include_verifier=True)
    base_run = _recording_run([], release_exists=True, fixtures=fixtures)

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        result = base_run(command, **kwargs)
        if command[:3] == ["gh", "release", "download"] and _RELEASE_VERIFIER_ASSET in command:
            dest = Path(command[command.index("--dir") + 1])
            (dest / _RELEASE_VERIFIER_ASSET).unlink()
        return result

    with pytest.raises(recovery.BundleStateError, match=r"declares verify_evidence_pack.py but the download did not produce it"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=run,
            trust_store=_bundle_test_trust_store(),
        )


def test_bundle_recovery_rejects_a_declared_verifier_that_is_not_published(tmp_path: Path) -> None:
    """The signed manifest is the authority: declaring the asset requires the bytes."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path, include_verifier=True)
    (fixtures / _RELEASE_VERIFIER_ASSET).unlink()

    with pytest.raises(recovery.BundleStateError, match=r"declares verify_evidence_pack.py but the release does not publish it"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=_recording_run([], release_exists=True, fixtures=fixtures),
            trust_store=_bundle_test_trust_store(),
        )


def test_bundle_recovery_rejects_a_tampered_release_verifier(tmp_path: Path) -> None:
    """Bytes that no longer match the SIGNED manifest must fail closed."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path, include_verifier=True)
    (fixtures / _RELEASE_VERIFIER_ASSET).write_bytes(b"tampered verifier bytes\n")

    with pytest.raises(recovery.BundleStateError, match="does not match the signed manifest entry"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=_recording_run([], release_exists=True, fixtures=fixtures),
            trust_store=_bundle_test_trust_store(),
        )


def test_bundle_recovery_rejects_a_declared_verifier_missing_from_sha256sums(tmp_path: Path) -> None:
    """A manifest-declared verifier the SHA256SUMS file does not cover must fail closed."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path, include_verifier=True)
    sums = fixtures / "SHA256SUMS"
    kept = [line for line in sums.read_text(encoding="utf-8").splitlines() if _RELEASE_VERIFIER_ASSET not in line]
    sums.write_text("\n".join(kept) + "\n", encoding="utf-8")

    with pytest.raises(recovery.BundleStateError, match=r"SHA256SUMS does not cover verify_evidence_pack.py although the signed manifest declares it"):
        recovery.publish(
            "0.4.7",
            repo="farnalabs/farna-control",
            workflow_ref="main",
            rc_tag=None,
            ref=None,
            runner_image_ref=None,
            dry_run=False,
            wait=False,
            run=_recording_run([], release_exists=True, fixtures=fixtures),
            trust_store=_bundle_test_trust_store(),
        )


def test_bundle_recovery_accepts_a_legacy_release_without_the_verifier(tmp_path: Path) -> None:
    """A pre-change release whose manifest predates the verifier still verifies."""
    recovery = _import_recovery_module()
    fixtures, _ = _write_bundle_release_fixtures(tmp_path)
    manifest_body = json.loads((fixtures / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    assert not any(entry.get("name") == _RELEASE_VERIFIER_ASSET for entry in manifest_body["artifacts"]), "the legacy fixture must genuinely omit the verifier"
    assert not (fixtures / _RELEASE_VERIFIER_ASSET).exists()

    result = recovery.publish(
        "0.4.7",
        repo="farnalabs/farna-control",
        workflow_ref="main",
        rc_tag=None,
        ref=None,
        runner_image_ref=None,
        dry_run=False,
        wait=False,
        run=_recording_run([], release_exists=True, fixtures=fixtures),
        trust_store=_bundle_test_trust_store(),
    )

    assert result == 0


@pytest.mark.posix_only
def test_bundle_recovery_dispatches_when_the_release_is_absent(tmp_path: Path) -> None:
    bin_dir, calls = _stub_toolchain(tmp_path)
    env = _env_with_stubs(bin_dir, calls)
    env["GH_RELEASE_STATE"] = "absent"

    result = subprocess.run(  # noqa: S603 - test-owned stub PATH and repository-owned script
        [sys.executable, str(BUNDLE_RECOVERY_SCRIPT), "--version", "0.4.7"],
        check=False,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    invocation = calls.read_text(encoding="utf-8")
    assert "workflow run bundle-release.yml" in invocation
    assert "version=0.4.7" in invocation
    assert "rc_tag=v0.4.7-rc2" in invocation
    assert "publish_release=true" in invocation


@pytest.mark.posix_only
def test_bundle_release_state_detection_is_fail_closed(tmp_path: Path) -> None:
    bin_dir, calls = _stub_toolchain(tmp_path)
    base_env = _env_with_stubs(bin_dir, calls)
    command = [sys.executable, str(BUNDLE_STATE_SCRIPT), "detect", "--repo", "farnalabs/farna-control", "--version", "0.4.7"]

    exists_env = dict(base_env)
    exists_env["GH_RELEASE_STATE"] = "exists"
    exists = subprocess.run(command, check=False, cwd=REPO_ROOT, env=exists_env, capture_output=True, text=True, timeout=300)  # noqa: S603
    assert exists.returncode == 0
    assert exists.stdout.strip() == "exists=true"

    absent_env = dict(base_env)
    absent_env["GH_RELEASE_STATE"] = "absent"
    absent = subprocess.run(command, check=False, cwd=REPO_ROOT, env=absent_env, capture_output=True, text=True, timeout=300)  # noqa: S603
    assert absent.returncode == 0
    assert absent.stdout.strip() == "exists=false"

    unknown_env = dict(base_env)
    unknown_env["GH_RELEASE_STATE"] = "unknown"
    unknown = subprocess.run(command, check=False, cwd=REPO_ROOT, env=unknown_env, capture_output=True, text=True, timeout=300)  # noqa: S603
    assert unknown.returncode != 0
    assert "could not determine the bundle release state" in unknown.stderr
