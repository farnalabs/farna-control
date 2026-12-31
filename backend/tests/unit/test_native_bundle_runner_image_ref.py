"""FAR-3045: the cut hands the real pinned runner image to every native bundle.

The native bundles are built from a tag/ref, so the release job's in-checkout
rewrite of ``BUNDLED_RUNNER_IMAGE_REF`` never reaches them. These contract tests
pin the wiring that closes that gap: the cut resolves and exports the full
``ghcr.io/...@sha256:<digest>`` reference, both native bundle call sites receive
it, and the dry-run rehearsal (which publishes no runner image) explicitly opts
out of the fail-closed pin gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
RELEASE_WORKFLOW = WORKFLOWS_DIR / "release-unified.yml"
_RESUME_IMAGES_STEP = "Reuse the existing RC images after proving them (resume only)"


def _release_workflow() -> dict[str, Any]:
    parsed = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def _local_call_sites(callee: str) -> list[tuple[str, str, dict[str, Any]]]:
    """Every local ``uses:`` of ``callee``: (caller file, job id, with inputs)."""
    sites: list[tuple[str, str, dict[str, Any]]] = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            continue
        jobs = parsed.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if isinstance(job, dict) and job.get("uses") == f"./.github/workflows/{callee}":
                with_inputs = job.get("with")
                sites.append((path.name, str(job_id), with_inputs if isinstance(with_inputs, dict) else {}))
    return sites


def _step(workflow: dict[str, Any], job_name: str, step_name: str) -> dict[str, Any]:
    steps = workflow["jobs"][job_name]["steps"]
    matches = [step for step in steps if step.get("name") == step_name]
    assert len(matches) == 1, f"expected exactly one {step_name!r} step in {job_name}"
    return dict(matches[0])


def test_release_exports_the_full_runner_image_ref_for_native_bundles() -> None:
    workflow = _release_workflow()
    release = workflow["jobs"]["release"]
    assert release["outputs"]["runner_image_ref"] == ("${{ steps.publish_runner_image.outputs.runner_image_ref || steps.resume_images.outputs.runner_image_ref || steps.retag_images.outputs.runner_image_ref }}")

    # The runner-opencode manifest is assembled by assemble-runner-image from
    # two native architecture digests; the release job re-verifies that index
    # and exports its full reference.
    publish_runner = _step(workflow, "release", "Verify assembled runner-opencode manifest and export digest")
    assert 'echo "runner_image_ref=${RUNNER_IMAGE_REF}" >> "$GITHUB_OUTPUT"' in publish_runner["run"]
    assert publish_runner["env"]["RUNNER_IMAGE_REF"] == "${{ needs.assemble-runner-image.outputs.runner_image_ref }}"
    # Every all-in-one and backend native build bakes and gates the pinned
    # reference before it builds the image.
    build_steps = workflow["jobs"]["build-release-images"]["steps"]
    bake = _step(workflow, "build-release-images", "Bake and verify the released runner image reference")
    assert bake["if"] == "matrix.image != 'frontend'"
    assert "scripts/inject_bundled_runner_image_ref.py" in bake["run"]
    assert "scripts/check_released_runner_image_ref.py" in bake["run"]
    bake_index = next(index for index, step in enumerate(build_steps) if step.get("name") == "Bake and verify the released runner image reference")
    build_index = next(index for index, step in enumerate(build_steps) if str(step.get("uses", "")).startswith("docker/build-push-action@"))
    assert bake_index < build_index

    # A resume never rebuilds the runner image, so it must export the ref it
    # proved instead.
    reuse = _step(workflow, "release", _RESUME_IMAGES_STEP)
    assert 'echo "runner_image_ref=ghcr.io/$image_name@$digest" >> "$GITHUB_OUTPUT"' in reuse["run"]


def test_native_bundle_callers_pass_the_pinned_runner_image_ref() -> None:
    workflow = _release_workflow()

    bundle = workflow["jobs"]["bundle"]
    assert bundle["with"]["runner_image_ref"] == "${{ needs.release.outputs.runner_image_ref }}"
    # The release path keeps the fail-closed pin gate (the default true).
    assert "require_runner_image_pin" not in bundle["with"]

    macos = workflow["jobs"]["macos-installer"]
    assert macos["with"]["runner_image_ref"] == "${{ needs.release.outputs.runner_image_ref }}"
    assert "require_runner_image_pin" not in macos["with"]


def test_dry_run_bundle_explicitly_opts_out_of_the_runner_pin_gate() -> None:
    workflow = _release_workflow()
    job = workflow["jobs"]["dry-run-bundle"]
    assert job["with"]["require_runner_image_pin"] is False
    assert "runner_image_ref" not in job["with"]


def test_every_native_bundle_call_site_is_pinned_or_explicitly_unpinned() -> None:
    """A caller that publishes no runner image must not hit the placeholder gate.

    Every local call to ``bundle-release.yml`` or ``macos-installer.yml`` either
    threads the real ``runner_image_ref`` from the cut or explicitly passes
    ``require_runner_image_pin: false`` for a documented manual/dry-run path.
    Adding a new call site without one of those fails here.
    """
    problems: list[str] = []
    checked = 0
    for callee in ("bundle-release.yml", "macos-installer.yml"):
        sites = _local_call_sites(callee)
        assert sites, f"no local call site found for {callee}"
        for caller, job_id, with_inputs in sites:
            checked += 1
            pinned = bool(with_inputs.get("runner_image_ref"))
            opted_out = with_inputs.get("require_runner_image_pin") is False
            if not (pinned or opted_out):
                problems.append(f"{caller} job '{job_id}' calls {callee} with neither runner_image_ref nor require_runner_image_pin: false")
    assert checked >= 4, f"expected the known call sites, found {checked}"
    assert not problems, "\n".join(problems)


def test_linux_deb_manual_ref_build_opts_out_of_the_runner_pin_gate() -> None:
    workflow = yaml.safe_load((WORKFLOWS_DIR / "linux-deb.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["build-bundle"]
    assert job["uses"] == "./.github/workflows/bundle-release.yml"
    assert job["with"]["require_runner_image_pin"] is False
    assert "runner_image_ref" not in job["with"]
