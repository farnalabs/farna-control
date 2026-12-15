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

FAR-3258 extends the contract to ``bundle-release.yml``'s promote/recovery
publication path, which publishes the same asset conditionally from a
release-side copy beside the tarball.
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
BUNDLE_MANIFEST_STEP = "Generate and sign the SIGNED release manifest"
BUNDLE_UPLOAD_STEP = "Upload bundle artefacts as workflow outputs"
BUNDLE_CREATE_RELEASE_STEP = "Create the bundle release and push its tag"
BUNDLE_VERIFY_RELEASE_STEP = "Verify the published bundle release"
PUBLISHED_DOWNLOAD_STEP = "Download the published bundle assets"
PUBLISHED_VERIFY_STEP = "Verify the published tarball, checksums and signed manifest"
#: The release-side copy of the verifier, staged beside the tarball in ``build``.
RELEASE_SIDE_VERIFIER = f"build/{ASSET}"
#: The same copy once ``publish-release`` unpacks the build artefact.
STAGED_RELEASE_ASSET = f"release-artefacts/{ASSET}"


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


def _shell_block(script: str, header: str, *, occurrence: int = 0) -> str:
    """Return the lines indented under the ``header`` line (a shell block body).

    Block membership is decided by indentation, not string position, so an
    assertion that a command "sits inside its guard" cannot be satisfied by a
    same-line mention elsewhere in the step.
    """
    lines = script.splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() == header]
    assert len(starts) > occurrence, f"expected a line {header!r} (occurrence {occurrence}), found {len(starts)}"
    start = starts[occurrence]
    base_indent = len(lines[start]) - len(lines[start].lstrip())
    body: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            body.append(line)
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= base_indent:
            break
        body.append(line)
    return "\n".join(body)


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


def test_the_promote_and_recovery_paths_publish_the_release_side_verifier() -> None:
    """FAR-3258: the promote/recovery publication path carries the verifier too.

    A release created by ``bundle-release.yml`` with ``publish_release: true``
    (promote, or the documented dispatch recovery) publishes the same ASSET SET
    as the cut path: a verifier copy beside the tarball, covered by the release
    ``SHA256SUMS`` and the SIGNED manifest, uploaded, and re-verified after
    publication. This is asset-set parity only - the build-provenance attestation
    on this path still covers the tarball alone. The SIGNED manifest is the
    authority in both directions: declared-but-missing and present-but-undeclared
    both fail closed, so a release built from a pre-verifier RC still publishes
    and still verifies.
    """
    workflow = _workflow(BUNDLE_RELEASE_WORKFLOW)
    build = workflow["jobs"]["bundle"]
    names = [str(step.get("name")) for step in _steps(build)]
    assert BUNDLE_STAGE_STEP in names, "bundle-release.yml no longer stages the verifier"
    assert BUNDLE_MANIFEST_STEP in names, "bundle-release.yml no longer builds the signed manifest"
    assert names.index(BUNDLE_STAGE_STEP) < names.index(BUNDLE_TARBALL_STEP), "the release-side verifier must be staged before the tarball checksum is written"
    assert names.index(BUNDLE_STAGE_STEP) < names.index(BUNDLE_MANIFEST_STEP), "the release-side verifier must be staged before the manifest hashes it"

    # 3a. The stage keeps the bundle-internal copy AND writes the release-side one.
    stage = _run(_step_named(build, BUNDLE_STAGE_STEP))
    guard = f"if [ -f scripts/{ASSET} ]; then"
    bundle_install = f'install -m 0755 scripts/{ASSET} "build/${{BUNDLE_ROOT}}/{ASSET}"'
    release_install = f"install -m 0755 scripts/{ASSET} {RELEASE_SIDE_VERIFIER}"
    assert guard in stage, "the release-side copy must be guarded for a pre-change RC tag"
    assert bundle_install in stage, "the bundle-internal copy must survive the release-side staging"
    assert release_install in stage, "the release-side verifier must be staged beside the tarball"
    assert stage.index(guard) < stage.index(release_install), "the release-side install must run inside the presence guard"
    assert f"test -s {RELEASE_SIDE_VERIFIER}" in stage, "the release-side verifier must be proved non-empty before it is hashed"
    assert "this RC predates the standalone evidence verifier; the release will not carry it" in stage, "an absent verifier must warn about the release too"

    # 3b(i). The release SHA256SUMS covers the verifier when it is staged.
    tarball = _run(_step_named(build, BUNDLE_TARBALL_STEP))
    conditional_sums = f"if [ -f {ASSET} ]; then"
    sums_with_verifier = f'sha256sum "${{TARBALL_NAME}}" {ASSET} > SHA256SUMS'
    sums_without = 'sha256sum "${TARBALL_NAME}" > SHA256SUMS'
    assert conditional_sums in tarball, "the release SHA256SUMS must be conditional on the staged verifier"
    assert sums_with_verifier in tarball, "the release SHA256SUMS no longer covers the verifier"
    assert sums_without in tarball, "a pre-change build must still write a tarball-only SHA256SUMS"
    assert tarball.index(conditional_sums) < tarball.index(sums_with_verifier), "the verifier checksum must sit inside its presence guard"

    # 3b(ii). The SIGNED manifest appends the verifier, after the tarball entry.
    manifest = _run(_step_named(build, BUNDLE_MANIFEST_STEP))
    tarball_entry = '"name": tarball_name'
    verifier_path_line = f'verifier_path = os.path.join(build_root, "{ASSET}")'
    presence = "if os.path.isfile(verifier_path):"
    append = f'artifacts.append({{"name": "{ASSET}", "sha256": digest_for(verifier_path), "version": version}})'
    assert verifier_path_line in manifest, "the manifest builder no longer looks for the release-side verifier"
    assert presence in manifest, "the manifest must cover the verifier only when it was staged"
    assert append in manifest, "the signed manifest no longer covers the release-side verifier"
    assert manifest.index(tarball_entry) < manifest.index(verifier_path_line), "the verifier artifact must be appended after the tarball artifact"
    assert manifest.index(presence) < manifest.index(append), "the verifier append must sit inside its presence guard"

    # 3b(iii). The workflow artefact carries the release-side copy to publish-release.
    upload = _step_named(build, BUNDLE_UPLOAD_STEP)
    uploaded_paths = str(upload["with"]["path"]).split()
    assert f"build/{ASSET}" in uploaded_paths, "the upload artefact no longer carries the release-side verifier"

    # 3c(i). publish-release derives the asset set from the SIGNED manifest and
    # keeps the signature LAST.
    publish = workflow["jobs"]["publish-release"]
    create = _run(_step_named(publish, BUNDLE_CREATE_RELEASE_STEP))
    declaration_guard = 'if [ "$verifier_declared" = "true" ]; then'
    declared_append = f'ASSETS+=("{STAGED_RELEASE_ASSET}")'
    assert '"$(python3 - "release-artefacts/RELEASE_MANIFEST.json"' in create, "the create step must parse the SIGNED manifest, not key on a local file"
    assert 'body.get("artifacts", [])' in create, "the create step must read the manifest's artifacts list"
    assert declaration_guard in create, "the create step must branch on the manifest declaration"
    assert declared_append in create, "a declared verifier must join the published asset set"
    # The create step has two declared branches: the first validates the local
    # bytes against the manifest, the second assembles the upload set.
    declared_validation = _shell_block(create, declaration_guard, occurrence=0)
    assert f'test -s "{STAGED_RELEASE_ASSET}"' in declared_validation, "a declaration with no local bytes must fail the create step"
    declared_assets = _shell_block(create, declaration_guard, occurrence=1)
    assert declared_append in declared_assets, "the verifier append must sit INSIDE the declared branch"
    undeclared_branch = f'elif [ -f "{STAGED_RELEASE_ASSET}" ]; then'
    assert undeclared_branch in create, "local verifier bytes with no manifest declaration must be refused"
    assert "does not declare it" in _shell_block(create, undeclared_branch), "the undeclared branch must fail closed"

    tarball_only = 'ASSETS=("release-artefacts/${TARBALL}")'
    sums_append = "ASSETS+=(release-artefacts/SHA256SUMS)"
    checksum_sig_guard = "if [ -f release-artefacts/SHA256SUMS.minisig ]; then"
    checksum_sig_append = "ASSETS+=(release-artefacts/SHA256SUMS.minisig)"
    pubkey_guard = "if [ -f release-artefacts/minisign.pub ]; then"
    pubkey_append = "ASSETS+=(release-artefacts/minisign.pub)"
    trailing = "ASSETS+=(release-artefacts/RELEASE_MANIFEST.json release-artefacts/RELEASE_MANIFEST.json.sig)"
    assert tarball_only in create, "the asset set must start with the tarball alone"
    assert trailing in create, "the manifest and its signature must be appended after the binary assets"
    assert create.index(tarball_only) < create.index(declared_append), "the conditional verifier must be appended after the tarball"
    assert create.index(declared_append) < create.index(sums_append), "the verifier must precede SHA256SUMS"
    assert create.index(sums_append) < create.index(checksum_sig_guard) < create.index(checksum_sig_append), "the checksum signature must be staged conditionally after SHA256SUMS"
    assert create.index(checksum_sig_append) < create.index(pubkey_guard) < create.index(pubkey_append), "the public key must be staged conditionally after the checksum signature"
    assert create.index(pubkey_append) < create.index(trailing), "the signed manifest pair must follow the checksum signature and key"
    trailing_start = create.index(trailing)
    trailing_line = create[trailing_start : create.index("\n", trailing_start)]
    trailing_assets = trailing_line[len("ASSETS+=(") : -1].split()
    assert trailing_assets == [
        "release-artefacts/RELEASE_MANIFEST.json",
        "release-artefacts/RELEASE_MANIFEST.json.sig",
    ], "the manifest and the signature must be appended in that order, with the signature LAST"
    assert trailing_assets[-1].endswith(".sig"), "the manifest signature must remain the LAST asset"
    assert 'for asset in "${ASSETS[@]}"; do' in create, "the presence check must iterate the assembled asset set"
    release_create = create[create.index('gh release create "$TAG"') :]
    assert '"${ASSETS[@]}"' in release_create, "gh release create must consume the assembled asset set"
    assert '"release-artefacts/${TARBALL}"' not in release_create, "the tarball must not remain a separately-listed literal asset"

    # 3c(ii). The post-publication check keys on the PUBLISHED signed manifest and
    # the published asset list, never on local file presence.
    release_verify = _run(_step_named(publish, BUNDLE_VERIFY_RELEASE_STEP))
    assert "--json assets --jq '.assets[].name'" in release_verify, "the released asset list must be queried"
    first_release_download = release_verify[release_verify.index('gh release download "$TAG"') :]
    first_release_download = first_release_download[: first_release_download.index("for asset in")]
    assert f"--pattern {ASSET}" not in first_release_download, "the required first download must not request the optional verifier"
    assert '"$(python3 - "$DEST/RELEASE_MANIFEST.json"' in release_verify, "the verify step must parse the PUBLISHED signed manifest"
    assert 'body.get("artifacts", [])' in release_verify, "the verify step must read the manifest's artifacts list"
    assert declaration_guard in release_verify, "the verify step must branch on the manifest declaration"
    verified_declared = _shell_block(release_verify, declaration_guard, occurrence=0)
    assert f'grep -qxF "{ASSET}" "$PUBLISHED_ASSETS"' in verified_declared, "a declared verifier must be present in the released asset list"
    assert f"--pattern {ASSET}" in verified_declared, "the declared verifier must be downloaded"
    assert f'cmp --silent "$DEST/{ASSET}" "{STAGED_RELEASE_ASSET}"' in verified_declared, "a published verifier must match the built bytes"
    verified_undeclared = _shell_block(release_verify, f'elif grep -qxF "{ASSET}" "$PUBLISHED_ASSETS"; then')
    assert "does not declare it" in verified_undeclared, "a stray published verifier must fail the verify step"
    sums_branch = _shell_block(release_verify, declaration_guard, occurrence=1)
    assert f'awk -v name="{ASSET}"' in sums_branch, "a published verifier must be checked against its SHA256SUMS entry"
    assert f'sha256sum "$DEST/{ASSET}"' in sums_branch, "the published verifier bytes must be hashed for the checksum check"

    # 3d(i). The already-published path decides from the SIGNED manifest, with a
    # two-phase download (required assets first, verifier only when declared).
    verify_job = workflow["jobs"]["verify-published-release"]
    download = _run(_step_named(verify_job, PUBLISHED_DOWNLOAD_STEP))
    assert 'for asset in "$TARBALL" SHA256SUMS RELEASE_MANIFEST.json RELEASE_MANIFEST.json.sig; do' in download, "the four mandatory assets must stay mandatory"
    initial_download = download[download.index('gh release download "$TAG"') :]
    initial_download = initial_download[: initial_download.index("verifier_declared=")]
    assert f"--pattern {ASSET}" not in initial_download, "the required first download must not request the optional verifier"
    assert '"$(python3 - "$DEST/RELEASE_MANIFEST.json"' in download, "the verifier decision must be parsed from the downloaded signed manifest"
    assert 'body.get("artifacts", [])' in download, "the decision must read the manifest's artifacts list"
    declared_guard = 'if [ "$verifier_declared" = "true" ]; then'
    assert declared_guard in download, "the verifier asset must only be required when the signed manifest declares it"
    declared_download = _shell_block(download, declared_guard)
    assert f'grep -qxF "{ASSET}" "$RUNNER_TEMP/published-assets.txt"' in declared_download, "a declared verifier must be present in the published asset list"
    assert f"--pattern {ASSET}" in declared_download, "the declared verifier must be downloaded in the second phase"
    undeclared_download = _shell_block(download, f'elif grep -qxF "{ASSET}" "$RUNNER_TEMP/published-assets.txt"; then')
    assert "does not declare it" in undeclared_download, "a published verifier the manifest omits must fail closed"
    assert download.index("verifier_declared=") < download.index(declared_guard), "the declaration must be parsed before it is acted on"

    # 3d(ii). The published bytes and their SHA256SUMS entry are verified when
    # covered, and an undeclared verifier file fails closed.
    published = _run(_step_named(verify_job, PUBLISHED_VERIFY_STEP))
    verifier_entry = 'verifier_entry = next((a for a in body.get("artifacts", []) if a.get("name") == "verify_evidence_pack.py"), None)'
    entry_guard = "if verifier_entry is not None:"
    verifier_file = f'verifier_file = root / "{ASSET}"'
    assert verifier_entry in published, "the published verification no longer looks for the verifier in the signed manifest"
    assert entry_guard in published, "an older release without the verifier must still verify"
    assert verifier_file in published, "a covered verifier must be required in the downloaded set"
    declared_verify = _shell_block(published, entry_guard)
    assert "if not verifier_file.is_file():" in declared_verify, "the verifier requirements must sit INSIDE the manifest-declared guard"
    assert "published manifest covers verify_evidence_pack.py but the asset is missing" in declared_verify, "a covered but absent verifier must fail closed"
    assert "published verify_evidence_pack.py digest does not match the signed manifest" in declared_verify, "a tampered verifier must fail closed"
    assert "published SHA256SUMS does not cover verify_evidence_pack.py although the signed manifest does" in declared_verify, "a declared-but-uncovered verifier must fail closed"
    undeclared_present = "elif verifier_file.exists():"
    assert undeclared_present in published, "a present-but-undeclared verifier must be rejected in the verify step"
    assert "is present but the signed manifest does not declare it" in _shell_block(published, undeclared_present)
