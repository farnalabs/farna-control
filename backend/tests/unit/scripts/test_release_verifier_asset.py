"""Release-contract test for the standalone evidence verifier (FAR-3216).

``scripts/verify_evidence_pack.py`` lets an outside auditor verify a run's
evidence pack with nothing but Python and ``cryptography``. Shipping the script
in the repository proves nothing to that auditor unless the copy they download
is the canonical one, so it is published as a first-class release asset: hashed
into ``SHA256SUMS``, covered by the signed ``RELEASE_MANIFEST.json``, uploaded
with the other assets, and re-verified after upload on both native smoke legs.

These are structural checks over the workflow YAML and script text. They are
deliberately substring/structure based rather than whitespace-exact, so a
reindent does not masquerade as a contract change, while dropping the verifier
from any half of the canonical set fails loudly.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
VERIFIER = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "native-release-smoke.yml"
STAPLE_RETRY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "macos-staple-retry.yml"

#: The bare asset name, as it appears in SHA256SUMS and the signed manifest.
ASSET = "verify_evidence_pack.py"
#: The path within the release-artefacts staging directory.
STAGED_ASSET = f"release-artefacts/{ASSET}"
STAGE_STEP = "Stage the standalone evidence verifier"
MANIFEST_STEP = "Build final signed manifest after every platform artifact"
PUBLISH_STEP = "Create GitHub Release with assets"
ATTEST_STAGE_STEP = "Stage the immutable final artefact set for the resume cache"
STAGE_COMMAND = f"install -m 0755 scripts/{ASSET} {STAGED_ASSET}"
FETCH_STEP = "Fetch the artifact to smoke + enforce the integrity gates"
CONSISTENCY_STEP = "Detect whether the release metadata matches its artefacts"
REGENERATE_STEP = "Regenerate SHA256SUMS and the signed release manifest"
STAPLE_PUBLISH_STEP = "Publish the stapled DMG(s) and refreshed manifest"


def _workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _steps(job: dict) -> list[dict]:
    return list(job.get("steps") or [])


def _step_named(job: dict, name: str) -> dict:
    matching = [step for step in _steps(job) if step.get("name") == name]
    assert len(matching) == 1, f"expected exactly one step named {name!r}, found {len(matching)}"
    return matching[0]


def _run(step: dict) -> str:
    return str(step.get("run") or "")


def test_the_verifier_is_an_executable_regular_file() -> None:
    """The shipped script is a real file and git tracks it as mode 100755."""
    assert VERIFIER.is_file(), f"{VERIFIER} is missing from the repository"
    mode = VERIFIER.stat().st_mode
    assert stat.S_ISREG(mode), f"{VERIFIER} must be a regular file"
    git = shutil.which("git")
    assert git is not None, "this contract check requires git to read the tracked file mode"
    tracked = subprocess.run(  # noqa: S603 - fixed argv, repository-owned path
        [git, "ls-files", "-s", "--", f"scripts/{ASSET}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert tracked.stdout.split()[0] == "100755", f"git must track scripts/{ASSET} as an executable (100755)"
    if os.name != "nt":
        # Git does not apply the mode bit on a Windows checkout, where the index
        # check above is the authority instead.
        assert mode & 0o111, f"{VERIFIER} must be executable in the checkout"


def test_the_manifest_job_stages_the_verifier_before_building_the_manifest() -> None:
    """The verifier is staged into the release set before SHA256SUMS is written."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    names = [str(step.get("name")) for step in _steps(job)]
    assert STAGE_STEP in names, "final-release-manifest no longer stages the standalone evidence verifier"
    assert MANIFEST_STEP in names, "final-release-manifest no longer builds the signed manifest"
    assert names.index(STAGE_STEP) < names.index(MANIFEST_STEP), "the verifier must be staged before the manifest hashes it"
    run = _run(_step_named(job, STAGE_STEP))
    assert STAGE_COMMAND in run, "the verifier must be staged from the checked-out RC tag with its exec bit preserved"
    assert f"test -s {STAGED_ASSET}" in run, "the staged verifier must be proved non-empty before it is hashed"


def test_both_sha256sum_lists_cover_the_verifier() -> None:
    """Every SHA256SUMS variant (with and without Windows) hashes the verifier."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    sums_lines = [line for line in _run(_step_named(job, MANIFEST_STEP)).splitlines() if line.rstrip().endswith("> SHA256SUMS")]
    assert len(sums_lines) == 2, f"expected the two include_windows/non-windows SHA256SUMS lines, found {len(sums_lines)}"
    for line in sums_lines:
        assert f'"{ASSET}"' in line, f"SHA256SUMS variant does not hash the verifier: {line.strip()}"


def test_the_signed_manifest_covers_the_verifier() -> None:
    """The manifest builder appends the verifier after the .deb, so it is signed."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    run = _run(_step_named(job, MANIFEST_STEP))
    deb_append = 'names.append(f"farna-control_{version}_amd64.deb")'
    verifier_append = f'names.append("{ASSET}")'
    assert verifier_append in run, "the signed manifest builder no longer covers the standalone evidence verifier"
    assert run.index(deb_append) < run.index(verifier_append), "the verifier must be appended where the manifest names list is built"


def test_the_publish_job_attaches_and_requires_the_verifier() -> None:
    """The verifier is uploaded, and the post-upload check derives its expected set from ASSETS."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["publish-release"]
    run = _run(_step_named(job, PUBLISH_STEP))
    assets_start = run.index("ASSETS=(")
    assets_block = run[assets_start : run.index(")", assets_start)]
    assert f'"{STAGED_ASSET}"' in assets_block, "the verifier is missing from the publish ASSETS inventory"
    # The post-upload verification reads the expected set this step records, so
    # the asset above is required to be present on the published release.
    assert 'for asset in "${ASSETS[@]}" "${MANIFEST_ASSETS[@]}"; do' in run, "the upload inventory no longer feeds the expected asset set"
    assert 'basename "$asset" >> "$EXPECTED_ASSETS_FILE"' in run, "the expected asset set is no longer derived from the upload inventory"


def test_the_resume_cache_carries_every_manifest_artefact_including_the_verifier() -> None:
    """A resume proves the cached set against the manifest, so the cache must hold it."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["attest-artefacts"]
    staging = _run(_step_named(job, ATTEST_STAGE_STEP))
    assert f'"{ASSET}"' in staging, "the cached final artefact set must include the verifier the signed manifest covers"


def test_both_smoke_legs_verify_the_verifier_asset() -> None:
    """Each release leg checks the asset against SHA256SUMS, and warns loudly when absent."""
    jobs = _workflow(SMOKE_WORKFLOW)["jobs"]
    release_smoke = _run(_step_named(jobs["release-smoke"], FETCH_STEP))
    canary = _run(_step_named(jobs["canary"], FETCH_STEP))
    for run in (release_smoke, canary):
        assert ASSET in run, "a smoke leg no longer mentions the verifier asset"
        assert f'grep -qF "{ASSET}"' in run, "the check must be conditional on SHA256SUMS listing the verifier"
        assert "predates the standalone evidence verifier asset" in run, "an absent asset must warn loudly, never skip silently"
        assert f"{ASSET} does not match SHA256SUMS" in run, "a present-but-tampered verifier must fail the leg"
    assert f'--pattern "{ASSET}"' in release_smoke, "the tag leg must download the verifier asset"
    assert f"releases/download/${{tag}}/{ASSET}" in canary, "the canary leg must download the verifier from the release URL it already uses"


def test_the_staple_retry_republish_keeps_the_verifier_covered() -> None:
    """A held-notarization republish must not drop the verifier from the metadata.

    ``macos-staple-retry.yml`` publishes a release whose first publication was
    HELD for notarization, and repairs SHA256SUMS/the signed manifest whenever
    they disagree with the assets. Left alone it would see a post-change
    release's verifier as an unknown extra, regenerate metadata without it, and
    silently publish an uncovered asset.
    """
    job = _workflow(STAPLE_RETRY_WORKFLOW)["jobs"]["publish-stapled"]
    conditional = f'if (root / "{ASSET}").is_file():'

    consistency = _run(_step_named(job, CONSISTENCY_STEP))
    assert conditional in consistency, "the consistency check must accept the verifier a post-change release carries"
    assert f'required.append("{ASSET}")' in consistency, "the verifier must be a required asset once it is present"

    regenerate = _run(_step_named(job, REGENERATE_STEP))
    assert "verifier_asset=()" in regenerate, "the regenerate step must build a conditional verifier array"
    assert f'verifier_asset=("{ASSET}")' in regenerate
    sums_lines = [line for line in regenerate.splitlines() if line.rstrip().endswith("> SHA256SUMS")]
    assert len(sums_lines) == 2, f"expected the two windows/non-windows SHA256SUMS lines, found {len(sums_lines)}"
    for line in sums_lines:
        assert '"${verifier_asset[@]}"' in line, f"SHA256SUMS variant does not cover the verifier: {line.strip()}"
    assert conditional in regenerate, "the regenerated manifest must cover the verifier only when the release carries it"
    assert f'names.append("{ASSET}")' in regenerate, "the regenerated signed manifest must cover the verifier"

    publish = _run(_step_named(job, STAPLE_PUBLISH_STEP))
    assert f'if [[ -f "release-assets/{ASSET}" ]]; then' in publish, "the held publication must include the verifier only when present"
    assert f'ASSETS+=("release-assets/{ASSET}")' in publish, "the held publication must upload the verifier asset"
