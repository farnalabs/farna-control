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
BUNDLE_RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "bundle-release.yml"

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
BUNDLE_STAGE_STEP = "Stage the standalone evidence verifier into the bundle"
BUNDLE_SUMS_STEP = "Generate SHA256SUMS over every shipped file"
BUNDLE_TARBALL_STEP = "Create tar.gz and its release checksum"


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
    assert tracked.stdout.strip(), f"git ls-files returned no entry for scripts/{ASSET}"
    assert tracked.stdout.split()[0] == "100755", f"git must track scripts/{ASSET} as an executable (100755)"
    if os.name != "nt":
        # Git does not apply the mode bit on a Windows checkout, where the index
        # check above is the authority instead.
        assert mode & 0o111, f"{VERIFIER} must be executable in the checkout"


def test_the_manifest_job_stages_the_verifier_before_building_the_manifest() -> None:
    """The verifier is staged only when the SHIPPED bundle actually carries it.

    FAR-3214: a recut/resume of an RC tag cut before the verifier existed must
    still build a release, so the stage warns instead of hard-failing. The
    harder case is a resumed PRE-BRANCH cache: the checked-out tag has the
    script while the restored tarball has no member, so declaring the asset
    would break an older binary's upgrade.
    """
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    names = [str(step.get("name")) for step in _steps(job)]
    assert STAGE_STEP in names, "final-release-manifest no longer stages the standalone evidence verifier"
    assert MANIFEST_STEP in names, "final-release-manifest no longer builds the signed manifest"
    assert names.index(STAGE_STEP) < names.index(MANIFEST_STEP), "the verifier must be staged before the manifest hashes it"

    stage = _step_named(job, STAGE_STEP)
    assert stage["env"]["VERSION"] == "${{ inputs.version }}", "the stage step must receive VERSION (the job has no job-level env; without it set -u aborts every cut)"
    run = _run(stage)
    assert 'TARBALL="release-artefacts/farna-control-${VERSION}-linux-amd64.tar.gz"' in run, "the stage must target the shipped bundle tarball"
    script_guard = f"[ -f scripts/{ASSET} ]"
    tarball_guard = '[ -f "$TARBALL" ]'
    assert script_guard in run, "the stage must be guarded on the tag script"
    assert tarball_guard in run, "the stage must be guarded on the shipped tarball"
    assert 'tar -tzf "$TARBALL" > "$MEMBERS"' in run, "the stage must list the shipped tarball's members"
    member_check = r"grep -qE '(^|/)verify_evidence_pack\.py$'"
    assert member_check in run, "the stage must check for the verifier MEMBER, not just the tag script"
    assert run.index(member_check) < run.index(STAGE_COMMAND), "the install must run only after the member check"
    assert run.index(script_guard) < run.index(STAGE_COMMAND), "the install must run only inside the presence guards"
    assert f"test -s {STAGED_ASSET}" in run, "the staged verifier must be proved non-empty before it is hashed"
    assert "the shipped bundle does not carry the standalone evidence verifier (pre-change RC or restored cache); the release will not declare it" in run, "a tarball without the member must warn, never declare the asset"
    assert "this RC predates the standalone evidence verifier (FAR-3214); the release will not carry it" in run, "an absent tag script must warn loudly"


def test_both_sha256sum_lists_cover_the_verifier_when_it_is_staged() -> None:
    """Every SHA256SUMS variant hashes the verifier through the conditional array."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    run = _run(_step_named(job, MANIFEST_STEP))
    assert "verifier_asset=()" in run, "the manifest step must build a conditional verifier array"
    assert f'verifier_asset=("{ASSET}")' in run, "the array must carry the verifier when it is staged"
    assert f'if [ -f "{ASSET}" ]; then' in run, "the array must be conditional on the staged file"
    sums_lines = [line for line in run.splitlines() if line.rstrip().endswith("> SHA256SUMS")]
    assert len(sums_lines) == 2, f"expected the two include_windows/non-windows SHA256SUMS lines, found {len(sums_lines)}"
    for line in sums_lines:
        assert '"${verifier_asset[@]}"' in line, f"SHA256SUMS variant does not hash the verifier: {line.strip()}"


def test_the_signed_manifest_covers_the_verifier_when_it_is_staged() -> None:
    """The manifest builder appends the verifier conditionally, after the .deb."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["final-release-manifest"]
    run = _run(_step_named(job, MANIFEST_STEP))
    deb_append = 'names.append(f"farna-control_{version}_amd64.deb")'
    verifier_append = f'names.append("{ASSET}")'
    guard = f'if (root / "{ASSET}").is_file():'
    assert guard in run, "the manifest must cover the verifier only when the staged set carries it"
    assert verifier_append in run, "the signed manifest builder no longer covers the standalone evidence verifier"
    assert run.index(guard) < run.index(verifier_append), "the append must sit inside its presence guard"
    assert run.index(deb_append) < run.index(verifier_append), "the verifier must be appended where the manifest names list is built"


def test_the_publish_job_attaches_the_verifier_only_when_present() -> None:
    """The verifier joins the upload inventory conditionally, and the expected set follows it."""
    job = _workflow(RELEASE_WORKFLOW)["jobs"]["publish-release"]
    run = _run(_step_named(job, PUBLISH_STEP))
    assets_start = run.index("ASSETS=(")
    assets_block = run[assets_start : run.index(")", assets_start)]
    assert f'"{STAGED_ASSET}"' not in assets_block, "a pre-change release has no verifier, so it cannot be an unconditional asset"
    conditional_guard = f'if [ -f "{STAGED_ASSET}" ]; then'
    conditional_append = f'ASSETS+=("{STAGED_ASSET}")'
    assert conditional_guard in run, "the verifier must be appended to ASSETS only when it was staged"
    assert conditional_append in run, "the staged verifier must join the upload inventory"
    assert run.index(conditional_guard) < run.index(conditional_append), "the append must sit inside its presence guard"
    # The post-upload verification reads the expected set this step records, so
    # a conditional asset above is required exactly when it was uploaded.
    assert 'for asset in "${ASSETS[@]}" "${MANIFEST_ASSETS[@]}"; do' in run, "the upload inventory no longer feeds the expected asset set"
    assert 'basename "$asset" >> "$EXPECTED_ASSETS_FILE"' in run, "the expected asset set is no longer derived from the upload inventory"


def test_the_resume_cache_and_attestation_cover_the_verifier_when_present() -> None:
    """The cached/restored set carries the verifier only for a post-change release."""
    workflow = _workflow(RELEASE_WORKFLOW)["jobs"]
    staging = _run(_step_named(workflow["attest-artefacts"], ATTEST_STAGE_STEP))
    fixed_loop = staging[staging.index("for artefact in \\") : staging.index("done", staging.index("for artefact in \\"))]
    assert f'"{ASSET}"' not in fixed_loop, "a pre-change cache has no verifier, so the fixed loop cannot demand it"
    assert f'if [ -f "release-artefacts/{ASSET}" ]; then' in staging, "the cache staging must copy the verifier only when present"
    assert f'cp -- "release-artefacts/{ASSET}" "release-final-artefacts/{ASSET}"' in staging

    attest = _run(_step_named(workflow["resume-artefacts"], "Verify a build provenance attestation for every restored artefact"))
    assert f'if [ -f "release-final-artefacts/{ASSET}" ]; then' in attest, "the resumed verifier must be attested when present"
    assert f'gh attestation verify "release-final-artefacts/{ASSET}"' in attest

    complete = _run(_step_named(workflow["resume-artefacts"], "Prove the restored artefact set is complete"))
    assert f'if [ -f "release-final-artefacts/{ASSET}" ]; then' in complete, "completeness must accept an older cache without the verifier"
    assert f'test -s "release-final-artefacts/{ASSET}"' in complete


def test_both_smoke_legs_key_the_verifier_check_on_the_signed_manifest() -> None:
    """Each leg decides from the SIGNED manifest, and fails closed when it declares the asset."""
    jobs = _workflow(SMOKE_WORKFLOW)["jobs"]
    release_smoke = _run(_step_named(jobs["release-smoke"], FETCH_STEP))
    canary = _run(_step_named(jobs["canary"], FETCH_STEP))
    for run in (release_smoke, canary):
        assert 'verifier_declared="$(python3 -c' in run, "the decision must be parsed from the signed manifest"
        assert '"artifacts"' in run, "the decision must read the manifest's artifacts list"
        assert 'grep -qF "verify_evidence_pack.py"' not in run, "the decision must not key on the unsigned SHA256SUMS"
        assert "the signed manifest declares verify_evidence_pack.py but SHA256SUMS does not cover it" in run, "a declared-but-uncovered asset must fail closed"
        assert f"{ASSET} does not match SHA256SUMS" in run, "a present-but-tampered verifier must fail the leg"
        assert "signed manifest does not declare verify_evidence_pack.py" in run, "an old release must warn loudly, never skip silently"
        assert "awk '$2 == \"verify_evidence_pack.py\" {print $1}'" in run, "the SHA256SUMS field check must be exact"
    assert "the signed manifest declares verify_evidence_pack.py but the asset is missing" in release_smoke, "the tag leg must fail closed when the asset is absent"
    assert 'json.load(open("smoke/RELEASE_MANIFEST.json"))' in release_smoke, "the tag leg must read the downloaded signed manifest"
    assert 'json.load(open("RELEASE_MANIFEST.json"))' in canary, "the canary leg must read the manifest it downloaded to the cwd"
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
    # FAR-3216: a published signed promise must never be erased by the repair path.
    assert "the release metadata declares verify_evidence_pack.py but the asset is missing; refusing to regenerate metadata that would drop it" in consistency, "a declared-but-missing verifier must fail closed"
    assert f'"{ASSET}" in declared' in consistency, "the fail-closed guard must consult SHA256SUMS"
    assert f'"{ASSET}" in artefacts' in consistency, "the fail-closed guard must consult the signed manifest"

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


def test_the_bundle_ships_the_verifier_inside_the_tarball() -> None:
    """An install predating the exemption has no unversioned-name rule.

    It reads ``verify_evidence_pack.py`` as a bundle member, so the tarball must
    carry it; the bundle's own SHA256SUMS (generated over every shipped file)
    then covers it.
    """
    job = _workflow(BUNDLE_RELEASE_WORKFLOW)["jobs"]["bundle"]
    names = [str(step.get("name")) for step in _steps(job)]
    assert BUNDLE_STAGE_STEP in names, "bundle-release.yml no longer stages the verifier into the bundle"
    assert BUNDLE_SUMS_STEP in names, "bundle-release.yml no longer generates the bundle SHA256SUMS"
    assert BUNDLE_TARBALL_STEP in names, "bundle-release.yml no longer builds the bundle tarball"
    assert names.index(BUNDLE_STAGE_STEP) < names.index(BUNDLE_SUMS_STEP), "the verifier must be staged before the bundle is hashed"
    assert names.index(BUNDLE_STAGE_STEP) < names.index(BUNDLE_TARBALL_STEP), "the verifier must be staged before the tarball is built"

    run = _run(_step_named(job, BUNDLE_STAGE_STEP))
    guard = f"if [ -f scripts/{ASSET} ]; then"
    install = f'install -m 0755 scripts/{ASSET} "build/${{BUNDLE_ROOT}}/{ASSET}"'
    assert guard in run, "the bundle stage must be guarded for a pre-change RC tag"
    assert install in run, "the verifier must be staged into the bundle root"
    assert run.index(guard) < run.index(install), "the install must run only inside the presence guard"
    assert f'test -s "build/${{BUNDLE_ROOT}}/{ASSET}"' in run, "the staged bundle member must be proved non-empty"
    assert "this RC predates the standalone evidence verifier; the bundle will not carry it" in run, "an absent verifier must warn loudly"

    sums = _run(_step_named(job, BUNDLE_SUMS_STEP))
    assert "find . -type f" in sums, "the bundle SHA256SUMS must hash every shipped file, including the verifier"
