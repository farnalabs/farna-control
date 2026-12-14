"""Contract checks for idempotent bundle publication on a recut (FAR-2789).

A bundle release is keyed on the version alone (``bundle-v<X.Y.Z>``), so a
recut of a version that already published must REPLACE the release assets
rather than refuse. These checks pin that contract against the workflow's own
construction: the upload order is read from the arrays the script builds, not
from a hand-copied expectation, so a reordering that drops the
manifest/signature-last guarantee fails here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"

PUBLISH_JOB = "publish-release"
UPLOAD_STEP = "Create GitHub Release with assets"
VERIFY_STEP = "Verify the published release assets and manifest signature"
TAG_STEP = "Push the bundle tag"

MANIFEST_NAME = "release-artefacts/RELEASE_MANIFEST.json"
SIGNATURE_NAME = "release-artefacts/RELEASE_MANIFEST.json.sig"
SUMS_NAME = "release-artefacts/SHA256SUMS"
SUMS_SIGNATURE_NAME = "release-artefacts/SHA256SUMS.minisig"

_EXPECTED_TAG_ENV = "bundle-v${{ inputs.version }}"


def _workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "release-unified.yml did not parse as a mapping"
    return loaded


def _step_names() -> list[str]:
    return [str(step.get("name")) for step in _workflow()["jobs"][PUBLISH_JOB]["steps"]]


def _single_step(step_name: str) -> dict[str, Any]:
    steps = [step for step in _workflow()["jobs"][PUBLISH_JOB]["steps"] if step.get("name") == step_name]
    assert len(steps) == 1, f"expected exactly one {step_name!r} step, found {len(steps)}"
    return dict(steps[0])


def _publication_arms(script: str) -> tuple[str, str]:
    """Split the publication script into its existing-release and create arms.

    The YAML block scalar is de-indented when it is parsed, so the ``else`` of
    the ``if gh release view`` is at column 0. Slicing from the guard keeps this
    off the unrelated ``newest_version`` decision earlier in the same step.
    """
    start = script.index('if gh release view "$TAG"')
    existing, create = script[start:].split("\nelse\n", maxsplit=1)
    return existing, create


def _logical_lines(script: str) -> list[str]:
    """One entry per shell command, with backslash continuations joined."""
    return [line.strip() for line in script.replace("\\\n", " ").splitlines() if line.strip()]


def _upload_commands(script: str) -> list[str]:
    return [line for line in _logical_lines(script) if line.startswith("gh release upload")]


def _array_items(script: str, name: str) -> list[str]:
    """The string literals of the bash array ``name`` as the script declares it."""
    start = script.index(f"{name}=(")
    end = script.index(")", start)
    return re.findall(r'"([^"]+)"', script[start:end])


def test_existing_release_replaces_assets_with_clobber() -> None:
    script = _single_step(UPLOAD_STEP)["run"]
    existing, create = _publication_arms(script)

    uploads = _upload_commands(existing)
    assert uploads, "the recut arm must re-upload the assets"
    for command in uploads:
        assert "--clobber" in command.split(), f"every recut upload must clobber the existing asset: {command!r}"

    assert not _upload_commands(create), "a first publish must go through the atomic gh release create, never a separate upload"
    assert "--clobber" not in create


def test_manifest_and_signature_are_written_last() -> None:
    script = _single_step(UPLOAD_STEP)["run"]
    assets = _array_items(script, "ASSETS")
    manifest_assets = _array_items(script, "MANIFEST_ASSETS")

    # Four, and in this exact order. FAR-3268 added the detached minisign
    # signature over SHA256SUMS, which must follow the list it signs (so the
    # signature is never written before the bytes it covers) and must still
    # precede the manifest pair, so the manifest and its signature remain the
    # completeness markers a reader looks for last.
    assert len(manifest_assets) == 4, f"the manifest quartet must stay exactly four assets, got {manifest_assets}"

    # The split IS the replacement order: the manifest quartet never rides in the
    # binary/portable group that is uploaded first.
    for name in manifest_assets:
        assert name not in assets, f"{name} must be uploaded after the binary/portable assets, not with them"

    # The checksum list, its signature, then the manifest second-last and its
    # signature last, so the completeness marker and its signature are the final
    # writes.
    assert manifest_assets[0] == SUMS_NAME
    assert manifest_assets[1] == SUMS_SIGNATURE_NAME
    assert manifest_assets[2] == MANIFEST_NAME
    assert manifest_assets[3] == SIGNATURE_NAME

    # openapi.json is not a manifest artefact: it belongs to the first group.
    assert "release-artefacts/openapi.json" in assets

    # And the recut arm writes the groups in that order: the portable set first,
    # then a loop over the manifest quartet (whose iteration order is the array
    # above), so the signature is the final asset write.
    existing, _ = _publication_arms(script)
    logical = _logical_lines(existing)
    uploads = _upload_commands(existing)
    assert "${ASSETS[@]}" in uploads[0], "the portable/binary assets must be replaced first"

    quartet_loop = next(line for line in logical if line.startswith("for ") and "${MANIFEST_ASSETS[@]}" in line)
    quartet_loop_index = logical.index(quartet_loop)
    assert quartet_loop_index > logical.index(uploads[0]), "the manifest quartet must be uploaded after the portable set"
    loop_var = quartet_loop.split()[1]
    loop_body = logical[quartet_loop_index + 1]
    assert loop_body.startswith("gh release upload")
    assert f'"${loop_var}"' in loop_body
    assert "--clobber" in loop_body.split()


def test_post_upload_verification_proves_the_published_bytes() -> None:
    names = _step_names()
    assert VERIFY_STEP in names, "publication must be followed by a post-upload verification step"
    assert names.index(VERIFY_STEP) == names.index(UPLOAD_STEP) + 1, "verification must run straight after the upload"

    verify = _single_step(VERIFY_STEP)
    assert verify["if"] == "steps.ticket-gate.outputs.publish == 'true'"

    script = verify["run"]
    # The expected set is the inventory the upload step recorded, so the proof
    # covers exactly what this run published.
    assert "expected-release-assets.txt" in script
    assert "expected-release-assets.txt" in _single_step(UPLOAD_STEP)["run"]
    # Every published asset must exist at the local byte size.
    assert 'gh release view "$TAG"' in script
    assert "--json assets" in script
    assert "stat -c %s" in script
    # And the PUBLISHED manifest/signature pair must verify under the checked-in
    # trust store, the same helper the pre-publish check uses.
    assert "verify_release_from_files" in script
    assert "RELEASE_MANIFEST.json.sig" in script
    # Any failure is loud.
    assert "::error::" in script


def test_bundle_tag_remains_keyed_on_the_version_alone() -> None:
    upload = _single_step(UPLOAD_STEP)
    tag = upload["env"]["TAG"]
    assert tag == _EXPECTED_TAG_ENV
    assert "rc" not in tag.lower(), "the bundle tag must never carry an RC qualifier"

    bundle = _single_step(TAG_STEP)["run"]
    assert 'BUNDLE_TAG="bundle-v${VERSION}"' in bundle
    assert "bundle-v${RC_TAG}" not in bundle


def test_latest_decision_is_unchanged() -> None:
    script = _single_step(UPLOAD_STEP)["run"]
    logical = "\n".join(_logical_lines(script))

    assert 'gh release list --repo "$GITHUB_REPOSITORY" --limit 1000 --json tagName' in logical
    # Only a plain X.Y.Z bundle is a candidate for Latest: an RC-qualified tag
    # must not match this filter.
    assert r"""sed -n 's/^bundle-v\([0-9][0-9.]*\)$/\1/p'""" in logical
    assert 'if [ "$newest_version" = "$VERSION" ]; then' in logical
    assert "PUBLISH_ARGS=(--prerelease=false --latest)" in script
    assert "PUBLISH_ARGS=(--prerelease=false --latest=false)" in script


def test_recut_never_deletes_the_published_release() -> None:
    script = _single_step(UPLOAD_STEP)["run"]
    # ``gh release delete <tag>`` (the release itself) is never used; only the
    # ``delete-asset`` subcommand removes a dropped asset from it.
    assert "gh release delete " not in script
    assert "gh release delete-asset" in script


def test_recut_reconciles_a_dropped_windows_asset_before_replacing() -> None:
    """A recut that shrinks the inventory must not strand on the stale asset.

    The Windows installer is the only conditional asset. A recut with
    ``include_windows`` false of a version first published with it must remove
    it from the release before the replacement upload, or the post-upload
    "unexpected asset" check would fail with no documented recovery.
    """
    script = _single_step(UPLOAD_STEP)["run"]
    existing, _ = _publication_arms(script)
    logical = _logical_lines(existing)

    windows_line = next(line for line in logical if "windows-amd64.exe" in line)
    assert 'WINDOWS_ASSET="farna-control-${VERSION}-windows-amd64.exe"' in windows_line

    guard_line = next(line for line in logical if '"$INCLUDE_WINDOWS" != "true"' in line)
    assert guard_line.startswith("if ")
    assert "gh release view" in guard_line
    assert 'grep -qxF "$WINDOWS_ASSET"' in guard_line

    delete_index = next(i for i, line in enumerate(logical) if line.startswith("gh release delete-asset"))
    upload_index = next(i for i, line in enumerate(logical) if line.startswith("gh release upload"))
    assert delete_index < upload_index, "the dropped Windows asset must be removed before the replacement upload"


def test_the_pre_fix_refusal_is_gone_and_replacement_is_used() -> None:
    """Prove-the-fix: fails against the pre-FAR-2789 workflow text.

    The old step warned ``uploading assets without clobbering`` and never passed
    ``--clobber``, so both assertions below are false on that version.
    """
    script = _single_step(UPLOAD_STEP)["run"]
    existing, _ = _publication_arms(script)

    assert "without clobbering" not in script
    assert "--clobber" in existing.split()
    assert 'gh release upload "$TAG" "${ASSETS[@]}"' in existing


AUX_STAPLE_MARKER = "MACOS_STAPLED.json"


def test_the_staple_marker_is_the_one_permitted_unexpected_asset() -> None:
    """Prove-the-fix: the pre-fix verification compared exact counts and named
    no auxiliary asset, so it fails the first assertion below.

    ``MACOS_STAPLED.json`` is written by macos-staple-retry.yml, never by this
    publish step, so a recut always sees it on the release. It is permitted by
    exact basename; any other unexpected asset is a hard error.
    """
    script = _single_step(VERIFY_STEP)["run"]

    assert AUX_STAPLE_MARKER in script
    # Exact-basename match, never a substring one.
    assert '[ "$published_name" = "$STAPLE_MARKER" ]' in script
    assert "*MACOS_STAPLED*" not in script
    assert "MACOS_STAPLED*" not in script
    # The marker is explained, not silently tolerated.
    assert "macos-staple-retry.yml" in script
    assert "re-validated by DMG digest" in script
    # Any other unexpected asset is named in a hard error.
    assert "unexpected asset ${published_name}" in script
    assert "::error::release ${TAG} publishes unexpected asset" in script
    # The old exact-count equality is gone.
    assert "published_count" not in script
    assert "expected_count" not in script


def test_tag_step_refuses_a_recut_once_the_ga_tag_exists() -> None:
    """Prove-the-fix: the pre-fix step never queried the GA tag."""
    script = _single_step(TAG_STEP)["run"]

    assert 'git ls-remote --exit-code origin "refs/tags/v${VERSION}"' in script
    assert "version ${VERSION} is already promoted (tag v${VERSION} exists); refusing to republish its bundle" in script
    # Exit 0 means promoted, exit 2 means absent; anything else is UNKNOWN.
    assert "state UNKNOWN, refusing to republish" in script


def test_tag_step_refuses_when_the_compare_is_behind_or_diverged() -> None:
    """Prove-the-fix: the pre-fix step made no ancestry query at all."""
    script = _single_step(TAG_STEP)["run"]

    assert "/compare/${remote_tag_sha}...${RELEASE_SHA}" in script
    assert "--jq '.status'" in script
    assert "ahead|identical" in script
    assert "behind|diverged" in script
    assert "bundle tag points at a commit unrelated to this release target" in script


def test_tag_step_converges_on_the_protected_bundle_tag_without_moving_it() -> None:
    """Prove-the-fix: the pre-fix step had no converge path or notice."""
    script = _single_step(TAG_STEP)["run"]

    assert "release-tag-protection" in script
    assert "::notice::${BUNDLE_TAG} stays at ${remote_tag_sha}" in script
    assert "first published commit for this version" in script
    # It never moves or deletes the immutable tag.
    assert "--force" not in script
    assert "--delete" not in script
    pushes = [line for line in _logical_lines(script) if line.startswith("git push")]
    assert pushes == ['git push origin "$BUNDLE_TAG"']


def test_tag_step_verifies_the_expected_sha_for_the_branch_it_took() -> None:
    """Prove-the-fix: the pre-fix step always required ``RELEASE_SHA``."""
    script = _single_step(TAG_STEP)["run"]

    # Each branch records its own expected SHA: a push converges on the release
    # checkout, an existing/converged tag on the immutable remote tag SHA.
    assert 'expected_tag_sha="$RELEASE_SHA"' in script
    assert 'expected_tag_sha="$remote_tag_sha"' in script
    assert 'if [ "$verified_sha" != "$expected_tag_sha" ]; then' in script
    assert 'if [ "$verified_sha" != "$RELEASE_SHA" ]; then' not in script


DOC = REPO_ROOT / "docs" / "offline-verifiable-evidence.md"
RELEASE_PROCESS_DOC = REPO_ROOT / "docs" / "release-process.md"

# The three workflows that sign and publish the release file artefacts. Every one
# of them must be named as a ``--signer-workflow`` value in the doc, or a reader
# cannot pin an attestation to the run that produced it.
SIGNING_WORKFLOWS = (
    "release-unified.yml",
    "macos-staple-retry.yml",
    "bundle-release.yml",
)


def test_the_docs_name_every_signing_workflow_as_a_signer_workflow() -> None:
    """The prose and the commands must not drift apart (FAR-3268).

    Three workflows sign and publish the release file artefacts, and the doc says
    so in prose. ``gh attestation verify`` only reaches one of them when the reader
    passes its ``--signer-workflow``, so each of the three must appear as such a
    value. Pinning the full value (repository and path, not only the filename)
    also catches a typo that would silently verify nothing, and the exact-set
    comparison refuses a fourth, undocumented signer.
    """
    doc = DOC.read_text(encoding="utf-8")
    referenced = set(re.findall(r"--signer-workflow\s+(\S+)", doc))
    expected = {f"farnalabs/farna-control/.github/workflows/{name}" for name in SIGNING_WORKFLOWS}

    assert referenced == expected, f"the doc's --signer-workflow values must be exactly the signing workflows: missing={sorted(expected - referenced)}, unexpected={sorted(referenced - expected)}"


def test_the_docs_describe_the_container_attestation_that_exists() -> None:
    """Prove-the-fix: the pre-fix doc called cosign the container mechanism.

    Container images are attested with ``actions/attest-build-provenance`` and
    verified with ``gh attestation verify oci://...``, which
    ``test_deploy_workflow_rehearsal.py`` pins. Cosign keyless signing is out of
    scope, so the doc must name the mechanism that actually runs and must not
    resurrect the cosign claim for the images.
    """
    doc = DOC.read_text(encoding="utf-8")

    assert "gh attestation verify oci://" in doc
    assert "attest-build-provenance" in doc
    assert "cosign keyless signatures and attestations bound to the image digest" not in doc

    # FAR-3268: release-process.md used to claim the SBOM was the ONLY attested
    # subject and that image attestation remained FAR-1869 work, which the
    # workflow contradicts (all four images are attested and verified). It must
    # not deny image attestation, and it must name the real mechanism.
    release_process = RELEASE_PROCESS_DOC.read_text(encoding="utf-8")
    assert "the SBOM is the only attested subject" not in release_process
    assert "container-image and release-bundle attestation remain FAR-1869" not in release_process
    assert "gh attestation verify oci://" in release_process
    assert "attest-build-provenance" in release_process
