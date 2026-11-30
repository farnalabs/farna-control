"""Contract pins for the release-side dispatch and the deployed image identity.

Three independent properties this module keeps true:

* **The release flow dispatches validation, never a deploy.** A cut/recut
  dispatches ``rc-validate.yml`` and nothing else. FAR-2800 retargeted
  validation at the RC's own disposable stack, so the dispatch hands it nothing
  but the tag - and it is dispatched from ``main`` so the current validation
  definition runs (every job checks out ``inputs.rc_tag`` for the artefact under
  test). A dispatch from the RC tag would run the tag's own, older workflow copy
  and could never pick up a validation-only fix.
* **Nothing in the release flow claims the RC is live in production.** An RC tag
  is an ancestor of ``main``, so deploying it onto a main-tracking host is a
  downgrade that the FAR-2659 alignment guard refuses (``main`` has already
  migrated the database past the RC's head). FAR-2829 removed the forced
  ``Deploy: Staging + Prod`` dispatch, the RC tag/SHA resolution that only fed
  it, and every "the RC is soaked/deployed" claim around it. The release
  workflow and its documentation must not grow one back.
* **``deploy.yml`` still deploys a release ref on purpose.** A human may want to
  stand an RC up as a deliberate preview, so the workflow keeps its
  ``release_ref`` / ``release_sha`` inputs and the identity validation that
  refuses a partial or mismatched pair. Stopping the release flow from invoking
  them automatically must not remove them.
* **The deployed image's ``git_sha``.** ``/api/v1/deployment`` reports the sha
  baked at image-build time, so that field only answers "which commit runs here"
  while deploys check out the requested release identity and pass THAT
  checkout's sha into the build.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
RELEASE_WORKFLOW = WORKFLOWS / "release-unified.yml"
RC_VALIDATE_WORKFLOW = WORKFLOWS / "rc-validate.yml"
DEPLOY_WORKFLOW = WORKFLOWS / "deploy.yml"
RELEASE_PROCESS_DOC = REPO_ROOT / "docs" / "release-process.md"
FREEZE_CHECK_SCRIPT = REPO_ROOT / ".github" / "scripts" / "release-freeze-check.py"

_DISPATCH_STEP = "Dispatch rc-validate"

#: The identity deploy.yml checks out for the run it is deploying. A manual RC
#: deploy passes release_ref/release_sha and this expression resolves to them,
#: so the tree (and therefore the baked GIT_SHA) is the RC commit.
_CANONICAL_DEPLOY_REF = "${{ needs.deploy-throttle.outputs.requested_ref || needs.deploy-throttle.outputs.run_sha }}"

#: Phrases that only appear when the release flow believes the RC is (or should
#: be) running in production. Kept narrow: a general word like "soak" is
#: legitimate elsewhere in the repo (the runner reconciler's log-only soak mode),
#: so each entry is a release-soak claim, not a bare keyword.
_FORBIDDEN_LIVE_CLAIMS = (
    "production soak",
    "into the soak",
    "the soak deployment",
    "soak host",
    "forced deploy",
    "force_deploy",
)


def _load(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), f"{path} must parse to a mapping"
    return loaded


def _step(workflow: dict[str, Any], job_id: str, step_name: str) -> dict[str, Any]:
    steps = workflow["jobs"][job_id]["steps"]
    matches = [step for step in steps if step.get("name") == step_name]
    assert len(matches) == 1, f"expected exactly one {step_name!r} step, found {len(matches)}"
    return dict(matches[0])


def _workflow_triggers(workflow: Mapping[Any, Any]) -> dict[str, Any]:
    """The parsed ``on:`` mapping.

    PyYAML resolves a bare ``on:`` key to the boolean ``True``, so the key can
    be either spelling depending on the loader version.
    """
    for key, value in workflow.items():
        if key is True or key == "on":
            assert isinstance(value, dict), "the on: block must be a mapping"
            return value
    raise AssertionError("workflow has no on: block")


def _dispatch_script() -> str:
    return str(_step(_load(RELEASE_WORKFLOW), "release", _DISPATCH_STEP)["run"])


def _all_run_scripts(workflow: dict[str, Any]) -> list[str]:
    scripts: list[str] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if "run" in step:
                scripts.append(str(step["run"]))
    return scripts


# ---------------------------------------------------------------------------
# Release dispatch: rc-validate only, with nothing but the tag
# ---------------------------------------------------------------------------


def test_the_release_flow_dispatches_no_deploy_workflow() -> None:
    """FAR-2829: no step in the release flow may invoke the deploy workflow."""
    workflow = _load(RELEASE_WORKFLOW)

    for script in _all_run_scripts(workflow):
        assert 'gh workflow run "Deploy: Staging + Prod"' not in script
        assert "gh workflow run deploy.yml" not in script


def test_the_release_flow_never_passes_force_deploy() -> None:
    """``force_deploy`` is an operator override, never a release-flow input."""
    workflow = _load(RELEASE_WORKFLOW)

    for script in _all_run_scripts(workflow):
        assert "force_deploy" not in script
        assert "-f release_ref=" not in script
        assert "-f release_sha=" not in script


def test_release_dispatches_validation_from_main_with_only_the_rc_tag() -> None:
    dispatch = _dispatch_script()
    rc_dispatch_lines = [line.strip() for line in dispatch.splitlines() if "gh workflow run rc-validate.yml" in line]

    # Exactly one dispatch site in the step, and it is the validation.
    assert len(rc_dispatch_lines) == 1
    assert rc_dispatch_lines[0] == 'gh workflow run rc-validate.yml --ref main -f rc_tag="${RC_TAG}"'
    # The tag ref would run the RC's own older workflow copy.
    assert '--ref "${RC_TAG}"' not in rc_dispatch_lines[0]
    # The only input is the tag: validation boots its own stack, so it observes
    # no deploy run and needs no release identity beyond the tag.
    assert dispatch.count("-f ") == 1
    assert "deploy_run_id" not in dispatch
    assert "gh run list --workflow deploy.yml" not in dispatch


# ---------------------------------------------------------------------------
# No release-flow text may claim the RC is live in production
# ---------------------------------------------------------------------------


def test_no_release_flow_artifact_claims_the_rc_is_live() -> None:
    """A release-soak claim is the assumption FAR-2829 removed; keep it out."""
    for path in (RELEASE_WORKFLOW, RC_VALIDATE_WORKFLOW, RELEASE_PROCESS_DOC, FREEZE_CHECK_SCRIPT):
        text = path.read_text(encoding="utf-8").lower()
        for phrase in _FORBIDDEN_LIVE_CLAIMS:
            assert phrase not in text, f"{path.name} still claims the RC is live: {phrase!r}"


# ---------------------------------------------------------------------------
# deploy.yml keeps its release-ref inputs for a deliberate manual deploy
# ---------------------------------------------------------------------------


def test_deploy_workflow_still_accepts_a_release_ref_for_manual_use() -> None:
    workflow = _load(DEPLOY_WORKFLOW)
    inputs = _workflow_triggers(workflow)["workflow_dispatch"]["inputs"]

    assert inputs["release_ref"]["type"] == "string"
    assert inputs["release_sha"]["type"] == "string"


def test_deploy_workflow_still_validates_a_manual_release_identity() -> None:
    """The manual path must keep refusing a partial or mismatched pair."""
    workflow = _load(DEPLOY_WORKFLOW)
    script = str(_step(workflow, "deploy-throttle", "Validate requested release identity")["run"])

    assert "release_ref and release_sha must be supplied together" in script
    assert "requested release identity mismatch" in script
    assert "v[0-9]*-rc[0-9]*" in script


# ---------------------------------------------------------------------------
# Regression guard: the deployment field is trustworthy
# ---------------------------------------------------------------------------


def test_deploy_workflow_bakes_git_sha_from_the_checked_out_release_commit() -> None:
    """``/api/v1/deployment`` reports ``git_sha`` baked at image-build time.

    That field only answers "which commit is live" while deploy.yml (a) checks
    out the requested release identity and (b) passes the sha of THAT checkout
    into the build. A future change to a rebuild-sensitive field (the deploy
    run's own ``github.sha``, the dispatch ref) would make every deploy-identity
    read compare the wrong value while still looking green.
    """
    workflow = _load(DEPLOY_WORKFLOW)
    checkouts = {job_id: [step for step in job.get("steps", []) if str(step.get("uses", "")).startswith("actions/checkout")] for job_id, job in workflow["jobs"].items()}

    for leg in ("deploy-staging", "deploy-production"):
        leg_checkouts = checkouts[leg]
        assert len(leg_checkouts) == 1
        assert leg_checkouts[0]["with"]["ref"] == _CANONICAL_DEPLOY_REF

    # No checkout anywhere may pin a different commit: an explicit ref that is
    # not the run's requested identity would build the wrong tree. Jobs that
    # carry no explicit ref (the failure notifiers) are left alone.
    for job_id, job_checkouts in checkouts.items():
        for checkout in job_checkouts:
            pinned = checkout.get("with", {}).get("ref")
            if pinned is None:
                continue
            assert pinned == _CANONICAL_DEPLOY_REF, f"{job_id} checks out {pinned}"


def test_deploy_workflow_passes_that_checkouts_sha_into_the_image_build() -> None:
    workflow = _load(DEPLOY_WORKFLOW)

    for leg in ("deploy-staging", "deploy-production"):
        steps = workflow["jobs"][leg]["steps"]
        captured = [step for step in steps if step.get("uses") == "./.github/actions/capture-git-metadata"]
        assert len(captured) == 1
        assert captured[0]["id"] == "git"

        builds = [str(step.get("run", "")) for step in steps if "--build-only" in str(step.get("run", ""))]
        assert len(builds) == 1
        assert '--build-arg "GIT_SHA=${{ steps.git.outputs.git-sha }}"' in builds[0]
