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
  SHA256SUMS, its detached minisign signature, the signed manifest and the
  build-provenance attestation (running the shipped auditor script on the
  published bytes) and exits 0, WITHOUT rebuilding or overwriting the release;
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
# The four manifest assets every signed bundle release publishes, mirroring the
# workflow's own MANIFEST_ASSETS: the checksum list, its detached minisign
# signature, the signed manifest and its signature (FAR-3268).
_MANIFEST_ASSETS = ("SHA256SUMS", "SHA256SUMS.minisig", "RELEASE_MANIFEST.json", "RELEASE_MANIFEST.json.sig")
# The detached checksum signature and the public key it verifies under are
# ABSENT from a pre-FAR-3268 (unsigned) release, so they are downloaded
# best-effort and the auditor only runs when both are present.
_SIGNED_ONLY_ASSETS = ("SHA256SUMS.minisig", "minisign.pub")
# The manifest assets that are always present (an unsigned release still ships
# these), so a missing one is a hard failure.
_ALWAYS_PRESENT_ASSETS = tuple(asset for asset in _MANIFEST_ASSETS if asset not in _SIGNED_ONLY_ASSETS)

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


def _gh_release_download(repo: str, tag: str, dest: Path, patterns: list[str], run: RunCommand, *, required: bool) -> None:
    """Download release assets matching ``patterns`` into ``dest``.

    ``required`` downloads fail closed; a best-effort download (the signed-only
    set) tolerates a real release that predates the minisign key, so a missing
    pattern does not fail an unsigned recovery.
    """
    argv: list[str] = ["gh", "release", "download", tag, "--repo", repo, "--dir", str(dest), "--clobber"]
    for pattern in patterns:
        argv.extend(["--pattern", pattern])
    download = run(argv, capture_output=True, text=True)
    if required and download.returncode != 0:
        raise BundleStateError(f"could not download {tag} assets: {download.stderr.strip()}")


def _download_published_assets(repo: str, tag: str, dest: Path, tarball_name: str, run: RunCommand) -> None:
    """Download the release's bundle assets into ``dest``, failing closed."""
    # The tarball and the always-present manifest assets must be there.
    _gh_release_download(repo, tag, dest, [tarball_name, *_ALWAYS_PRESENT_ASSETS], run, required=True)
    # FAR-3268: the detached checksum signature and the key it verifies under,
    # best-effort. A pre-FAR-3268 release is unsigned and has neither.
    _gh_release_download(repo, tag, dest, list(_SIGNED_ONLY_ASSETS), run, required=False)


def _require_published_assets(tag: str, *assets: Path) -> None:
    """Fail closed unless every required published asset is present."""
    for required in assets:
        if not required.is_file():
            raise BundleStateError(f"{tag} is missing required asset {required.name}")


def _expected_tarball_digest(sums: Path, tarball_name: str) -> str | None:
    """Return the tarball's digest from SHA256SUMS, or None when it is not covered."""
    for line in sums.read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if name.strip() == tarball_name:
            return digest
    return None


def _verify_manifest_body(body: dict[str, Any], tag: str, tarball_name: str, actual: str) -> None:
    """Fail closed unless the already signature-verified body covers the tarball."""
    if body.get("release") != tag:
        raise BundleStateError(f"published manifest release is {body.get('release')!r}, not {tag}")
    entry = next((item for item in body.get("artifacts", []) if item.get("name") == tarball_name), None)
    if entry is None or entry.get("sha256") != actual:
        raise BundleStateError(f"published signed manifest does not cover {tarball_name} with its published digest")


def _verify_attestation(repo: str, tarball: Path, tarball_name: str, run: RunCommand) -> None:
    """Fail closed unless the published tarball has a verifiable provenance attestation."""
    attestation = run(
        ["gh", "attestation", "verify", str(tarball), "--repo", repo],
        capture_output=True,
        text=True,
    )
    if attestation.returncode != 0:
        raise BundleStateError(f"no verifiable build-provenance attestation for {tarball_name}: {attestation.stderr.strip()}")


def _run_auditor(verify_dir: Path, run: RunCommand) -> None:
    """Run the shipped auditor script over the downloaded bytes, fail closed.

    This is the SAME script an offline auditor runs (the signature over
    SHA256SUMS first, then every checksum), so the recovery proves the published
    bytes verifiable exactly as the workflow's ``mode: verify`` does. It needs
    ``minisign`` (>= 2.0.0) on PATH, which that script reads and reports itself
    (its exit 3 names a too-old/missing minisign rather than misreporting a
    valid release as tampered).
    """
    auditor = _REPO_ROOT / "scripts" / "verify_release_checksums.sh"
    result = run(["bash", str(auditor), str(verify_dir)], capture_output=True, text=True)
    if result.returncode != 0:
        raise BundleStateError(f"the shipped auditor script rejected {verify_dir.name} (exit {result.returncode}): {result.stderr.strip()}")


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

    expected = _expected_tarball_digest(sums, tarball_name)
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
    _verify_attestation(repo, tarball, tarball_name, run)

    # FAR-3268: when the release carries the detached checksum signature and the
    # key it verifies under, run the shipped auditor over the published bytes, so
    # a signed bundle is proven exactly as the workflow's mode: verify proves it.
    # A pre-FAR-3268 release is unsigned (neither file is present) and is skipped;
    # one of the pair without the other is an inconsistent, half-signed release.
    sums_sig = dest / "SHA256SUMS.minisig"
    minisign_pub = dest / "minisign.pub"
    if sums_sig.is_file() != minisign_pub.is_file():
        raise BundleStateError(f"{tag} carries only one of SHA256SUMS.minisig and minisign.pub; refusing a half-signed release")
    if sums_sig.is_file() and minisign_pub.is_file():
        _run_auditor(dest, run)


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
