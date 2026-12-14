#!/usr/bin/env python3
"""Publish (or verify) the single-install bundle for a promoted version (FAR-3105).

The ``bundle-v<version>`` GitHub Release is the native single-install artefact.
Normally the cut path publishes it. When a cut was cancelled before publication
(or a promote ran before this recovery existed), the version is already promoted
but has no bundle release, and the nightly canary has nothing to verify.

This CLI is the documented, executable recovery. It resolves the version's
validated RC tag and GA tag from origin, resolves the pinned runner-opencode
digest the bundle must bake in, and then:

* if ``bundle-v<version>`` already exists - verifies the published tarball,
  SHA256SUMS, signed manifest, the optional standalone evidence verifier when
  the signed manifest declares it, and the tarball's build-provenance
  attestation, then exits 0 WITHOUT rebuilding or overwriting the release.
  This is asset-set parity with the cut path; the attestation checked here
  covers the tarball only, exactly as the workflow's published-release
  verification does;
* otherwise - dispatches ``bundle-release.yml`` with the resolved inputs. The
  workflow builds the bundle once and publishes it.

The IDEMPOTENT path is the point: a second run of this command never rebuilds a
published bundle and never overwrites it.

Run from a clone of the repository with ``gh`` authenticated, under the
backend environment (the verify path needs the checked-in trust store,
``farna.launcher.manifest``, whose ed25519 check uses ``cryptography``)::

    uv run --project backend python scripts/publish_bundle_release.py --version 0.4.7

Add ``--dry-run`` to print the resolved refs and the dispatch command without
touching GitHub.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# The trust-store implementation lives in the backend package. Add its source
# root so the verify path can import it from an uninstalled clone; the dispatch
# and dry-run paths never need it.
_BACKEND_SRC = _REPO_ROOT / "backend" / "src"
if _BACKEND_SRC.is_dir() and str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from scripts.bundle_release_state import (
    RUNNER_IMAGE_REPOSITORY,
    BundleStateError,
    ReleaseRefs,
    detect_release,
    parse_imagetools_digest,
    parse_remote_tags,
    resolve_release_refs,
    validate_runner_image_ref,
    validate_version,
)

_BUNDLE_TARBALL = "farna-control-{version}-linux-amd64.tar.gz"
_BUNDLE_WORKFLOW = "bundle-release.yml"
_MANIFEST_ASSETS = ("SHA256SUMS", "RELEASE_MANIFEST.json", "RELEASE_MANIFEST.json.sig")
# FAR-3258: the standalone evidence verifier is an OPTIONAL release asset, and
# the SIGNED manifest is the authority for whether a release carries it. It is
# NOT part of the required initial download: it is fetched only when the manifest
# declares it, and a published verifier the manifest does not declare is refused
# rather than accepted unverified.
_VERIFIER_ASSET = "verify_evidence_pack.py"
RunCommand = Callable[..., subprocess.CompletedProcess[str]]


def _default_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, **kwargs)


def ls_remote_tags(run: RunCommand) -> dict[str, str]:
    """Return the tag -> SHA map from origin."""
    result = run(["git", "ls-remote", "--tags", "origin"], capture_output=True, text=True)
    if result.returncode != 0:
        raise BundleStateError(f"could not list origin tags (git ls-remote exit {result.returncode}): {result.stderr.strip()}")
    return parse_remote_tags(result.stdout)


def resolve_runner_image_ref(version: str, explicit: str | None, run: RunCommand) -> str:
    """Return the pinned runner-opencode digest reference to bake in."""
    if explicit:
        return validate_runner_image_ref(explicit)
    # The promote path retags runner-opencode with the GA version; its digest is
    # the same image the RC bundle pinned.
    image = f"{RUNNER_IMAGE_REPOSITORY}:v{version}"
    result = run(
        ["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest.Digest}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise BundleStateError(f"could not resolve the runner image digest for {image} (docker exit {result.returncode}): {result.stderr.strip()}. Pass --runner-image-ref explicitly.")
    return parse_imagetools_digest(result.stdout)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_manifest_module() -> Any:
    """Import the ONE trust-store implementation (``farna.launcher.manifest``).

    Imported lazily so the dispatch/dry-run paths, which need only ``gh``, still
    run under a plain interpreter. The verify path needs the backend environment
    (ed25519 is not in the standard library); if it is unavailable, fail with the
    exact command that supplies it rather than a bare ImportError.
    """
    try:
        from farna.launcher import manifest as manifest_module
    except ImportError as exc:  # pragma: no cover - exercised only outside the backend env
        raise BundleStateError("the verify path needs the backend environment (ed25519 via cryptography). Run it under the project venv, e.g. `uv run --project backend python scripts/publish_bundle_release.py --version <X.Y.Z>`.") from exc
    return manifest_module


def _download_published_assets(repo: str, tag: str, dest: Path, tarball_name: str, run: RunCommand) -> None:
    """Download the release's bundle assets into ``dest``, failing closed."""
    patterns: list[str] = []
    for pattern in (tarball_name, *_MANIFEST_ASSETS):
        patterns.extend(["--pattern", pattern])
    download = run(
        ["gh", "release", "download", tag, "--repo", repo, "--dir", str(dest), "--clobber", *patterns],
        capture_output=True,
        text=True,
    )
    if download.returncode != 0:
        raise BundleStateError(f"could not download {tag} assets: {download.stderr.strip()}")


def _published_asset_names(repo: str, tag: str, run: RunCommand) -> set[str]:
    """Return the release's published asset names, failing closed on a lookup error."""
    result = run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "assets", "--jq", ".assets[].name"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise BundleStateError(f"could not read {tag} asset list: {result.stderr.strip()}")
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _download_optional_asset(repo: str, tag: str, dest: Path, name: str, run: RunCommand) -> None:
    """Download one optional asset, failing closed when gh will not supply it."""
    download = run(
        ["gh", "release", "download", tag, "--repo", repo, "--dir", str(dest), "--clobber", "--pattern", name],
        capture_output=True,
        text=True,
    )
    if download.returncode != 0:
        raise BundleStateError(f"could not download {name} from {tag}: {download.stderr.strip()}")


def _require_published_assets(tag: str, *assets: Path) -> None:
    """Fail closed unless every required published asset is present."""
    for required in assets:
        if not required.is_file():
            raise BundleStateError(f"{tag} is missing required asset {required.name}")


def _expected_asset_digest(sums: Path, name: str) -> str | None:
    """Return an asset's digest from SHA256SUMS, or None when it is not covered."""
    for line in sums.read_text(encoding="utf-8").splitlines():
        digest, _, covered = line.partition("  ")
        if covered.strip() == name:
            return digest
    return None


def _verify_manifest_body(body: dict[str, Any], tag: str, tarball_name: str, actual: str) -> None:
    """Fail closed unless the already signature-verified body covers the tarball."""
    if body.get("release") != tag:
        raise BundleStateError(f"published manifest release is {body.get('release')!r}, not {tag}")
    entry = next((item for item in body.get("artifacts", []) if item.get("name") == tarball_name), None)
    if entry is None or entry.get("sha256") != actual:
        raise BundleStateError(f"published signed manifest does not cover {tarball_name} with its published digest")


def _verify_declared_verifier(
    dest: Path,
    tag: str,
    sums: Path,
    body: dict[str, Any],
    published: set[str],
    repo: str,
    run: RunCommand,
) -> None:
    """Fail closed on the OPTIONAL release-side verifier, keyed on the SIGNED manifest.

    This mirrors the workflow's ``verify-published-release`` job in both
    directions, so the two verifiers of a published release can never disagree:
    a manifest-declared verifier must be published and must match its manifest
    digest and SHA256SUMS entry, and a published verifier the manifest does not
    declare is refused rather than accepted unverified. A release whose manifest
    predates the asset (and which does not publish it) has nothing to check here
    and still verifies.
    """
    entry = next((item for item in body.get("artifacts", []) if item.get("name") == _VERIFIER_ASSET), None)
    verifier = dest / _VERIFIER_ASSET
    if entry is None:
        if _VERIFIER_ASSET in published or verifier.is_file():
            raise BundleStateError(f"{tag} publishes {_VERIFIER_ASSET} but its signed manifest does not declare it")
        return
    if _VERIFIER_ASSET not in published:
        raise BundleStateError(f"{tag} signed manifest declares {_VERIFIER_ASSET} but the release does not publish it")
    _download_optional_asset(repo, tag, dest, _VERIFIER_ASSET, run)
    if not verifier.is_file():
        raise BundleStateError(f"{tag} signed manifest declares {_VERIFIER_ASSET} but the download did not produce it")
    actual = _sha256(verifier)
    if entry.get("sha256") != actual:
        raise BundleStateError(f"{tag} published {_VERIFIER_ASSET} sha256 {actual} does not match the signed manifest entry {entry.get('sha256')}")
    expected = _expected_asset_digest(sums, _VERIFIER_ASSET)
    if expected is None:
        raise BundleStateError(f"{tag} SHA256SUMS does not cover {_VERIFIER_ASSET} although the signed manifest declares it")
    if expected != actual:
        raise BundleStateError(f"{tag} published {_VERIFIER_ASSET} sha256 {actual} does not match its SHA256SUMS entry {expected}")


def _verify_attestation(repo: str, tarball: Path, tarball_name: str, run: RunCommand) -> None:
    """Fail closed unless the published tarball has a verifiable provenance attestation."""
    attestation = run(
        ["gh", "attestation", "verify", str(tarball), "--repo", repo],
        capture_output=True,
        text=True,
    )
    if attestation.returncode != 0:
        raise BundleStateError(f"no verifiable build-provenance attestation for {tarball_name}: {attestation.stderr.strip()}")


def verify_published_bundle(
    repo: str,
    version: str,
    run: RunCommand,
    *,
    workdir: Path,
    trust_store: dict[str, Any] | None = None,
) -> None:
    """Verify the published bundle-v<version> release without rebuilding it."""
    validate_version(version)
    tag = f"bundle-v{version}"
    tarball_name = _BUNDLE_TARBALL.format(version=version)
    dest = workdir / "published-bundle"
    dest.mkdir(parents=True, exist_ok=True)

    _download_published_assets(repo, tag, dest, tarball_name, run)

    tarball = dest / tarball_name
    sums = dest / "SHA256SUMS"
    manifest_path = dest / "RELEASE_MANIFEST.json"
    signature_path = dest / "RELEASE_MANIFEST.json.sig"
    _require_published_assets(tag, tarball, sums, manifest_path, signature_path)

    expected = _expected_asset_digest(sums, tarball_name)
    actual = _sha256(tarball)
    if expected is None or expected != actual:
        raise BundleStateError(f"{tarball_name} on {tag} does not match its SHA256SUMS entry")

    # The SIGNED manifest verifies under the checked-in trust store. This is the
    # SAME verification the workflow's verify-published-release job runs
    # (farna.launcher.manifest), never a second implementation: the published
    # signature is verified against the provisioned public key and the key-id is
    # the current one. The signature is checked BEFORE the manifest body is
    # trusted, exactly as on the cut path.
    manifest = _load_manifest_module()
    payload = manifest_path.read_bytes()
    try:
        signature = manifest.read_signature_file(signature_path)
        key_id = manifest.verify_signature(payload, signature, trust_store=trust_store)
    except manifest.ManifestSecurityError as exc:
        raise BundleStateError(f"{tag} signed manifest does not verify: {exc}") from exc
    if key_id != manifest._KEY_ID_CURRENT:
        raise BundleStateError(f"{tag} signed manifest is under {key_id!r}, expected {manifest._KEY_ID_CURRENT!r}")

    body = json.loads(payload)
    _verify_manifest_body(body, tag, tarball_name, actual)
    published = _published_asset_names(repo, tag, run)
    _verify_declared_verifier(dest, tag, sums, body, published, repo, run)
    _verify_attestation(repo, tarball, tarball_name, run)


def build_dispatch_command(repo: str, workflow_ref: str, refs: ReleaseRefs, runner_image_ref: str) -> list[str]:
    """The exact ``gh workflow run`` argv the recovery dispatches."""
    return [
        "gh",
        "workflow",
        "run",
        _BUNDLE_WORKFLOW,
        "--repo",
        repo,
        "--ref",
        workflow_ref,
        "-f",
        f"version={refs.version}",
        "-f",
        f"rc_tag={refs.rc_tag}",
        "-f",
        f"ref={refs.ref}",
        "-f",
        f"runner_image_ref={runner_image_ref}",
        "-f",
        "require_runner_image_pin=true",
        "-f",
        "publish_release=true",
    ]


def _print_resolution(refs: ReleaseRefs, runner_image_ref: str, command: list[str]) -> None:
    print(f"version:          {refs.version}")
    print(f"GA tag:           {refs.ga_tag} ({refs.ref_sha})")
    print(f"validated RC tag: {refs.rc_tag}")
    print(f"build ref:        {refs.ref}")
    print(f"runner image:     {runner_image_ref}")
    print("dispatch: " + " ".join(command))


def _wait_for_run(run: RunCommand, repo: str, timeout_seconds: int = 120) -> int:
    """Return the newest bundle-release run id, polling briefly for it to appear."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        result = run(
            ["gh", "run", "list", "--repo", repo, "--workflow", _BUNDLE_WORKFLOW, "--limit", "1", "--json", "databaseId"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            try:
                runs = json.loads(result.stdout)
            except json.JSONDecodeError:
                runs = []
            if runs:
                return int(runs[0]["databaseId"])
        time.sleep(10)
    raise BundleStateError("dispatched the bundle workflow but no run appeared within the wait budget")


def publish(
    version: str,
    *,
    repo: str,
    workflow_ref: str,
    rc_tag: str | None,
    ref: str | None,
    runner_image_ref: str | None,
    dry_run: bool,
    wait: bool,
    run: RunCommand = _default_run,
    trust_store: dict[str, Any] | None = None,
) -> int:
    refs = resolve_release_refs(version, ls_remote_tags(run), rc_tag=rc_tag, ref=ref)

    if dry_run:
        image_ref = resolve_runner_image_ref(version, runner_image_ref, run)
        _print_resolution(refs, image_ref, build_dispatch_command(repo, workflow_ref, refs, image_ref))
        return 0

    if detect_release(repo, version, run=run):
        # The idempotent path verifies only the published release; it never
        # resolves an image digest or rebuilds anything.
        print(f"bundle-v{version} already exists; verifying the published assets instead of rebuilding.", file=sys.stderr)
        with tempfile.TemporaryDirectory(prefix="bundle-recovery-") as tmp:
            verify_published_bundle(repo, version, run, workdir=Path(tmp), trust_store=trust_store)
        print(f"idempotent: bundle-v{version} is published and its assets verify; no rebuild dispatched.")
        return 0

    image_ref = resolve_runner_image_ref(version, runner_image_ref, run)
    command = build_dispatch_command(repo, workflow_ref, refs, image_ref)
    print(f"bundle-v{version} is absent; publishing it from the validated RC {refs.rc_tag}.", file=sys.stderr)
    _print_resolution(refs, image_ref, command)
    dispatched = run(command, capture_output=True, text=True)
    if dispatched.returncode != 0:
        raise BundleStateError(f"gh workflow run failed (exit {dispatched.returncode}): {dispatched.stderr.strip()}")

    if wait:
        run_id = _wait_for_run(run, repo)
        watched = run(["gh", "run", "watch", str(run_id), "--repo", repo, "--exit-status"])
        return int(watched.returncode)

    print(f"dispatched. Watch it with: gh run list --repo {repo} --workflow {_BUNDLE_WORKFLOW} && gh run watch <run-id> --repo {repo}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish/verify the single-install bundle for a promoted version (FAR-3105).")
    parser.add_argument("--version", required=True, help="already-promoted version in X.Y.Z form (e.g. 0.4.7)")
    parser.add_argument("--repo", default="farnalabs/farna-control", help="owner/repo (default: farnalabs/farna-control)")
    parser.add_argument("--workflow-ref", default="main", help="ref the workflow definition is dispatched from (default: main)")
    parser.add_argument("--rc-tag", help="override the validated RC tag (default: highest v<version>-rcN)")
    parser.add_argument("--ref", help="override the build ref (default: the resolved RC tag; may be the GA tag or a full SHA)")
    parser.add_argument("--runner-image-ref", help="explicit pinned runner-opencode ref (default: resolved from the GA image)")
    parser.add_argument("--dry-run", action="store_true", help="print the resolved refs and command; dispatch nothing")
    parser.add_argument("--wait", action="store_true", help="wait for the dispatched run to finish and propagate its exit code")
    args = parser.parse_args(argv)

    try:
        return publish(
            args.version,
            repo=args.repo,
            workflow_ref=args.workflow_ref,
            rc_tag=args.rc_tag,
            ref=args.ref,
            runner_image_ref=args.runner_image_ref,
            dry_run=args.dry_run,
            wait=args.wait,
        )
    except BundleStateError as exc:
        print(f"publish-bundle-release: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
