"""Contract checks for idempotent bundle publication on a recut (FAR-2789).

A bundle release is keyed on the version alone (``bundle-v<X.Y.Z>``), so a
recut of a version that already published must REPLACE the release assets
rather than refuse. These checks pin that contract against the workflow's own
construction: the upload order is read from the arrays the script builds, not
from a hand-copied expectation, so a reordering that drops the
manifest/signature-last guarantee fails here.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "publish_bundle_release.py"
AUDITOR_SCRIPT = REPO_ROOT / "scripts" / "verify_release_checksums.sh"
# The committed trust anchor the recovery (and every CI verification) compares the
# published minisign.pub against.
COMMITTED_MINISIGN_KEY = REPO_ROOT / "release" / "minisign.pub"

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


def _array_items_in_order(script: str, name: str) -> list[str]:
    """Every string literal ever added to ``name``: its base literal, then each ``+=``.

    A conditional asset (the FAR-3268 checksum signature) is appended with
    ``name+=(...)`` inside an ``if`` rather than declared in the base literal, so
    the order a signed release actually uploads is the base items followed by each
    append, in textual order.
    """
    items: list[str] = []
    for match in re.finditer(rf"(?<![A-Za-z0-9_]){re.escape(name)}\+?=\(", script):
        start = match.end() - 1
        end = script.index(")", start)
        items.extend(re.findall(r'"([^"]+)"', script[start:end]))
    return items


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
    assets = _array_items_in_order(script, "ASSETS")
    manifest_assets = _array_items_in_order(script, "MANIFEST_ASSETS")

    # Four, and in this exact order. FAR-3268 added the detached minisign
    # signature over SHA256SUMS (appended only when the release is signed), which
    # must follow the list it signs (so the signature is never written before the
    # bytes it covers) and must still precede the manifest pair, so the manifest
    # and its signature remain the completeness markers a reader looks for last.
    assert len(manifest_assets) == 4, f"the manifest quartet must resolve to exactly four assets, got {manifest_assets}"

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

# Every workflow whose build-provenance attestation a reader may pin with
# ``--signer-workflow``: the three release file-artefact signers plus the verifier
# release and the verifier container. Every one must be named as a
# ``--signer-workflow`` value in the doc, or a reader cannot pin an attestation to
# the run that produced it.
SIGNING_WORKFLOWS = (
    "release-unified.yml",
    "macos-staple-retry.yml",
    "bundle-release.yml",
    "verifier-release.yml",
    "verifier-container.yml",
)


def test_the_docs_name_every_signing_workflow_as_a_signer_workflow() -> None:
    """The prose and the commands must not drift apart (FAR-3268).

    Five workflows produce signed artefacts whose attestation a reader verifies: the
    three release file-artefact signers the doc names in prose, plus the verifier
    release that attests the verifier binaries and the verifier container that
    attests the container image. ``gh attestation verify`` only reaches one of them
    when the reader passes its ``--signer-workflow``, so each of the five must appear
    as such a value. Pinning the full value (repository and path, not only the
    filename) also catches a typo that would silently verify nothing, and the
    exact-set comparison refuses a sixth, undocumented signer.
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


# ---------------------------------------------------------------------------
# FAR-3268: the idempotent recovery, EXECUTED.
#
# The first version of this path downloaded only the manifest set (tarball,
# SHA256SUMS, signed manifest) and then ran the auditor over the directory. A
# signed bundle release's SHA256SUMS covers FIVE files - the tarball, both
# macOS DMGs, the compose tarball and the .deb - so ``sha256sum --check
# --strict`` failed on the four it never fetched, and a perfectly good release
# was reported as unverifiable. Nothing caught it because the tests asserted the
# script's TEXT: a text pin cannot see which assets a run downloads.
#
# These tests drive the real ``publish()`` entry point with a faithful fake
# ``gh``, and the stand-in for ``bash <auditor>`` enforces the REAL auditor's
# precondition (every file SHA256SUMS names is present and matches), so a
# partial download fails here. The auditor script itself is executed for real in
# tests/unit/scripts/test_verify_release_checksums.py.
# ---------------------------------------------------------------------------

_VERSION = "0.4.7"
_TAG = f"bundle-v{_VERSION}"
_TARBALL = f"farna-control-{_VERSION}-linux-amd64.tar.gz"
# The asset set a real signed bundle release publishes, in SHA256SUMS order.
_RELEASE_FILES = (
    _TARBALL,
    f"FarnaControl-{_VERSION}-macos-arm64.dmg",
    f"FarnaControl-{_VERSION}-macos-x86_64.dmg",
    f"farna-control-{_VERSION}-compose.tar.gz",
    f"farna-control_{_VERSION}_amd64.deb",
)


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _publish_module() -> Any:
    spec = importlib.util.spec_from_file_location("publish_bundle_release_under_test", PUBLISH_SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError("scripts/publish_bundle_release.py could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_release(directory: Path, files: tuple[str, ...] = _RELEASE_FILES) -> dict[str, bytes]:
    """A signed bundle release: the listed files plus the manifest set."""
    written: dict[str, bytes] = {name: f"{name} payload\n".encode() for name in files}
    for name, payload in written.items():
        (directory / name).write_bytes(payload)
    sums = "".join(f"{hashlib.sha256(payload).hexdigest()}  {name}\n" for name, payload in written.items())
    written["SHA256SUMS"] = sums.encode()
    (directory / "SHA256SUMS").write_bytes(written["SHA256SUMS"])

    body = {
        "release": _TAG,
        "artifacts": [{"name": _TARBALL, "sha256": hashlib.sha256(written[_TARBALL]).hexdigest()}],
    }
    payload = json.dumps(body, indent=2, sort_keys=True).encode()
    written["RELEASE_MANIFEST.json"] = payload
    (directory / "RELEASE_MANIFEST.json").write_bytes(payload)
    return written


def _test_keypair() -> tuple[str, dict[str, Any]]:
    """An ed25519 key + trust store under the CURRENT key id the script expects."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    manifest = _publish_module()._load_manifest_module()
    private = Ed25519PrivateKey.generate()
    private_hex = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()).hex()
    return private_hex, {manifest._KEY_ID_CURRENT: private.public_key()}


class _FakeGh:
    """A faithful stand-in for the ``gh`` / ``git`` calls the recovery makes.

    Every asset is served from a dict, so a download that the code does not ask
    for is visibly absent and a download it asks for and fails on is reproduced
    exactly. An unhandled command raises, so a new external dependency in the
    recovery fails this test instead of slipping through.
    """

    def __init__(self, assets: dict[str, bytes], *, failing: frozenset[str] = frozenset()) -> None:
        self.assets = assets
        self.failing = failing
        self.downloads: list[str] = []
        self.auditor_calls: list[Path] = []

    def __call__(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["git", "ls-remote", "--tags"]:
            return _completed(0, f"aaa\trefs/tags/v{_VERSION}\nbbb\trefs/tags/v{_VERSION}-rc1\n")
        if command[:2] == ["gh", "api"]:
            return _completed(0, "{}")
        if command[:3] == ["gh", "release", "view"]:
            return _completed(0, json.dumps({"assets": [{"name": name} for name in sorted(self.assets)]}))
        if command[:3] == ["gh", "release", "download"]:
            name = command[command.index("--pattern") + 1]
            self.downloads.append(name)
            if name in self.failing:
                return _completed(1, "", f"stream error for {name}")
            (Path(command[command.index("--dir") + 1]) / name).write_bytes(self.assets[name])
            return _completed(0)
        if command[:2] == ["gh", "attestation"]:
            return _completed(0)
        if command[0] == "bash":
            return self._auditor(command)
        raise AssertionError(f"the recovery ran an unexpected command: {command}")

    def _auditor(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        """The shipped auditor's precondition, enforced on the directory handed in.

        The real script verifies the signature and then requires every file the
        list names to be present and matching, so a directory missing any of
        them is exactly the failure this stand-in reproduces.
        """
        script = Path(command[1])
        if script.name != AUDITOR_SCRIPT.name:
            raise AssertionError(f"the recovery must run the shipped auditor, not {script}")
        directory = Path(command[2])
        self.auditor_calls.append(directory)
        for required in ("SHA256SUMS", "SHA256SUMS.minisig", "minisign.pub"):
            if not (directory / required).is_file():
                return _completed(2, "", f"missing required file {required}")
        for line in (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest, separator, rest = line.partition(" ")
            name = rest.strip().removeprefix("*")
            if not separator or not name:
                continue
            entry = directory / name
            if not entry.is_file():
                return _completed(1, "", f"{name}: No such file or directory")
            if hashlib.sha256(entry.read_bytes()).hexdigest() != digest:
                return _completed(1, "", f"{name}: FAILED")
        return _completed(0, "Signature and comment signature verified\nall files OK")


def _signed_release(
    tmp_path: Path,
    *,
    files: tuple[str, ...] = _RELEASE_FILES,
    failing: frozenset[str] = frozenset(),
) -> tuple[dict[str, bytes], _FakeGh, dict[str, Any]]:
    """A signed release fixture, its fake ``gh``, and the trust store it verifies under.

    ``minisign.pub`` is the COMMITTED key by default, because the recovery now
    proves the published key is that committed key before it runs the auditor.
    """
    assets = _write_release(tmp_path, files)
    private_hex, trust_store = _test_keypair()
    manifest = _publish_module()._load_manifest_module()
    signature = manifest.sign_release_bytes(assets["RELEASE_MANIFEST.json"], key_id=manifest._KEY_ID_CURRENT, private_key_hex=private_hex)
    assets["RELEASE_MANIFEST.json.sig"] = json.dumps(signature).encode()
    assets["SHA256SUMS.minisig"] = b"untrusted comment: signature\nFAKE-SIGNATURE\n"
    assets["minisign.pub"] = COMMITTED_MINISIGN_KEY.read_bytes()
    return assets, _FakeGh(assets, failing=failing), trust_store


def _drive_recovery(run: _FakeGh, trust_store: dict[str, Any], *, committed_key_root: Path | None = None) -> int:
    """Run the real ``publish()`` down its idempotent (already published) path."""
    module = _publish_module()
    if committed_key_root is not None:
        # Simulate a checkout that predates the committed key, which is what makes
        # a release expected-unsigned.
        module._REPO_ROOT = committed_key_root
    return module.publish(
        _VERSION,
        repo="farnalabs/farna-control",
        workflow_ref="main",
        rc_tag=None,
        ref=None,
        runner_image_ref=None,
        dry_run=False,
        wait=False,
        run=run,
        trust_store=trust_store,
    )


def test_the_recovery_downloads_every_asset_the_checksum_list_covers(tmp_path: Path) -> None:
    """A signed release verifies the WHOLE list, not just the manifest set.

    The pre-fix code downloaded the tarball and the three manifest files and then
    handed the directory to the auditor, whose ``sha256sum --check --strict``
    rejected the four listed-but-absent files. Proving the run reaches exit 0 with
    the auditor actually invoked (and enforcing the real precondition) is what
    makes this a proof rather than a text pin.
    """
    assets, run, trust_store = _signed_release(tmp_path)

    assert _drive_recovery(run, trust_store) == 0

    assert run.auditor_calls, "a signed release must be verified by the shipped auditor"
    for name in _RELEASE_FILES:
        assert name in run.downloads, f"the recovery never downloaded {name}, which SHA256SUMS covers"
    assert "SHA256SUMS.minisig" in run.downloads
    assert "minisign.pub" in run.downloads
    # Every published asset was fetched, so nothing the auditor checks is missing
    # from the directory it was handed.
    assert sorted(run.downloads) == sorted(assets)


def test_the_recovery_fails_when_a_listed_asset_cannot_be_downloaded(tmp_path: Path) -> None:
    """A listed asset the release publishes must land, or the recovery fails."""
    missing = _RELEASE_FILES[1]
    _assets, run, trust_store = _signed_release(tmp_path, failing=frozenset({missing}))
    module = _publish_module()

    with pytest.raises(module.BundleStateError, match=re.escape(missing)):
        _drive_recovery(run, trust_store)

    assert not run.auditor_calls, "the auditor must not run over a directory a failed download left incomplete"


def test_the_recovery_refuses_a_half_signed_release(tmp_path: Path) -> None:
    """A signature without the key it verifies under is an inconsistent release."""
    assets, run, trust_store = _signed_release(tmp_path)
    del assets["minisign.pub"]
    module = _publish_module()

    with pytest.raises(module.BundleStateError, match="half-signed"):
        _drive_recovery(run, trust_store)


def test_the_recovery_still_verifies_a_pre_far_3268_unsigned_release(tmp_path: Path) -> None:
    """An unsigned ref has no committed key, no signature and no auditor run.

    Every release published before FAR-3268 is in this state, so the recovery must
    keep working for it: the tarball digest, the signed manifest and the
    attestation are the whole proof, and the unsigned verdict is reported, never
    assumed from a missing file. The checkout is checked out BEFORE the committed
    key, which is what makes the release expected-unsigned.
    """
    assets, run, trust_store = _signed_release(tmp_path)
    for name in ("SHA256SUMS.minisig", "minisign.pub"):
        del assets[name]
    # An unsigned release's list covers only what it shipped; keep it honest.
    assets["SHA256SUMS"] = f"{hashlib.sha256(assets[_TARBALL]).hexdigest()}  {_TARBALL}\n".encode()
    keyless = tmp_path / "pre-far-3268-checkout"
    keyless.mkdir()

    assert _drive_recovery(run, trust_store, committed_key_root=keyless) == 0

    assert not run.auditor_calls, "an unsigned release has no checksum signature for the auditor to verify"
    assert "SHA256SUMS.minisig" not in run.downloads
    assert "minisign.pub" not in run.downloads


def test_the_recovery_fails_when_a_signed_release_lost_its_signature_pair(tmp_path: Path) -> None:
    """The committed key defines signedness: a deleted pair FAILS, it never skips.

    The asset inventory can never decide this: deleting SHA256SUMS.minisig and
    minisign.pub from a signed release removes them from the inventory too, so an
    inventory-driven check read it as pre-FAR-3268 and skipped, failing open. The
    committed release/minisign.pub in the checkout is the definition, so the
    disagreement is a hard failure.
    """
    assets, run, trust_store = _signed_release(tmp_path)
    for name in ("SHA256SUMS.minisig", "minisign.pub"):
        del assets[name]
    module = _publish_module()

    with pytest.raises(module.BundleStateError, match="disagrees with the committed"):
        _drive_recovery(run, trust_store)

    assert not run.auditor_calls, "the auditor must never run over a signed release that lost its signature"


def test_the_recovery_verifies_a_signed_release_covering_only_the_tarball(tmp_path: Path) -> None:
    """The one-file signed shape bundle-release.yml publishes must verify.

    A recovery-built release's SHA256SUMS covers only the tarball (it does not
    build the DMGs, the compose bundle or the .deb), so the recovery must pass for
    a signed release whose list names one file, not only the five-file cut shape.
    """
    assets, run, trust_store = _signed_release(tmp_path, files=(_TARBALL,))
    # One listed file plus the manifest set and the signature/key pair.
    assert set(assets) == {_TARBALL, "SHA256SUMS", "RELEASE_MANIFEST.json", "RELEASE_MANIFEST.json.sig", "SHA256SUMS.minisig", "minisign.pub"}

    assert _drive_recovery(run, trust_store) == 0

    assert run.auditor_calls, "a signed one-file release must still be proven by the shipped auditor"
    assert _TARBALL in run.downloads
    for name in ("FarnaControl-{v}-macos-arm64.dmg", "farna-control_{v}_amd64.deb"):
        assert name.format(v=_VERSION) not in run.downloads


def test_the_recovery_refuses_a_release_signed_under_a_swapped_key(tmp_path: Path) -> None:
    """A re-signed-with-a-throwaway-key release must fail, exactly as CI rejects it.

    The shipped auditor trusts ``<dir>/minisign.pub``, so a release that carries
    its own key and re-signs everything under it passes the auditor. CI anchors on
    the committed ``release/minisign.pub`` and rejects it, so the recovery must
    compare the published key with the committed one BEFORE it runs the auditor.
    """
    assets, run, trust_store = _signed_release(tmp_path)
    swapped_key = b"untrusted comment: minisign2 public key DEADBEEFDEADBEEF\nAAAA-swapped-key-material\n"
    assert swapped_key != COMMITTED_MINISIGN_KEY.read_bytes()
    assets["minisign.pub"] = swapped_key
    module = _publish_module()

    with pytest.raises(module.BundleStateError, match="swapped-key"):
        _drive_recovery(run, trust_store)

    assert not run.auditor_calls, "the auditor must never run before the published key is proven to be the committed one"


def test_the_recovery_sums_parser_handles_binary_mode_separators(tmp_path: Path) -> None:
    """GNU writes ``<digest>  <name>``; Git-for-Windows writes ``<digest> *<name>``."""
    sums = tmp_path / "SHA256SUMS"
    text_digest = "a" * 64
    binary_digest = "b" * 64
    sums.write_text(f"{text_digest}  text-mode.bin\n{binary_digest} *binary-mode.bin\n", encoding="utf-8")
    module = _publish_module()

    assert module._listed_assets(sums) == ["text-mode.bin", "binary-mode.bin"]
    assert module._expected_tarball_digest(sums, "binary-mode.bin") == binary_digest
    assert module._expected_tarball_digest(sums, "text-mode.bin") == text_digest


def test_the_recovery_sums_parser_fails_closed_when_it_names_no_files(tmp_path: Path) -> None:
    """An empty list would make the auditor check nothing and pass, so it is refused."""
    sums = tmp_path / "SHA256SUMS"
    sums.write_text("\n\n", encoding="utf-8")
    module = _publish_module()

    with pytest.raises(module.BundleStateError, match="names no files"):
        module._listed_assets(sums)
