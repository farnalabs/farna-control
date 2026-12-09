#!/usr/bin/env python3
"""Shared release-identity resolver for the single-install bundle (FAR-3105).

The ``bundle-v<version>`` GitHub Release is normally created by the cut path.
The promote path and the documented post-hoc recovery need two answers that
must not drift between the workflow, the recovery CLI and the tests:

* which validated RC tag and ref a published version resolves to; and
* whether ``bundle-v<version>`` already exists (so a rerun verifies it instead
  of rebuilding or overwriting it).

Only the standard library is used, because the lightweight detection job runs
this before any project environment is available.

CLI (used by the ``existing-release`` job in ``bundle-release.yml``)::

    python3 scripts/bundle_release_state.py detect --repo <owner/repo> --version 0.4.7

It prints ``exists=true`` or ``exists=false`` and exits 0 for either. An
UNKNOWN release state (an API failure that is not a 404) exits non-zero so a
lookup error is never read as absence.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.check_released_runner_image_ref import (
    RUNNER_OPENCODE_REPOSITORY,
    released_runner_image_ref_error,
)

#: The runner image whose digest the bundle bakes in.
RUNNER_IMAGE_REPOSITORY = RUNNER_OPENCODE_REPOSITORY

_VERSION = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")
_RC_TAG = re.compile(r"^v(?P<version>\d+\.\d+\.\d+)-rc(?P<number>\d+)$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


class BundleStateError(RuntimeError):
    """A release-identity query failed closed."""


@dataclass(frozen=True)
class ReleaseRefs:
    """The validated identity a published (promoted) version resolves to."""

    version: str
    ga_tag: str
    rc_tag: str
    ref: str
    ref_sha: str


def validate_version(version: str) -> str:
    """Return ``version`` when it is strict ``X.Y.Z``, else raise."""
    if not _VERSION.fullmatch(version):
        raise BundleStateError(f"version {version!r} is not strict X.Y.Z")
    return version


def parse_remote_tags(ls_remote_output: str) -> dict[str, str]:
    """Map tag name -> commit SHA from ``git ls-remote --tags`` output.

    Peeled ``^{}`` entries are ignored: the tag's own ref is the identity the
    resolver compares.
    """
    tags: dict[str, str] = {}
    for raw in ls_remote_output.splitlines():
        line = raw.strip()
        if not line:
            continue
        sha, separator, ref = line.partition("\t")
        if not separator or not ref.startswith("refs/tags/"):
            continue
        tag = ref[len("refs/tags/") :]
        if tag.endswith("^{}"):
            continue
        tags[tag] = sha
    return tags


def _rc_tags_for(version: str, tags: dict[str, str]) -> list[tuple[int, str]]:
    candidates: list[tuple[int, str]] = []
    for tag in tags:
        match = _RC_TAG.fullmatch(tag)
        if match is not None and match.group("version") == version:
            candidates.append((int(match.group("number")), tag))
    candidates.sort()
    return candidates


def resolve_release_refs(
    version: str,
    tags: dict[str, str],
    rc_tag: str | None = None,
    ref: str | None = None,
) -> ReleaseRefs:
    """Resolve the GA tag, validated RC tag and build ref for ``version``.

    The version must already be promoted (its ``v<version>`` GA tag exists) and
    have at least one ``v<version>-rcN`` tag. The highest RC number wins unless
    an explicit ``rc_tag`` is supplied. ``ref`` defaults to the resolved RC tag
    (the validated tree) and may be overridden with any existing tag or a full
    commit SHA.
    """
    validate_version(version)
    ga_tag = f"v{version}"
    if ga_tag not in tags:
        raise BundleStateError(f"the GA tag {ga_tag} does not exist on origin; {version} has not been promoted. The post-hoc recovery is only for an already-promoted version.")

    candidates = _rc_tags_for(version, tags)
    if not candidates:
        raise BundleStateError(f"no v{version}-rcN tag exists on origin; there is no validated RC ref to build the bundle from.")

    if rc_tag is None:
        rc_tag = candidates[-1][1]
    elif rc_tag not in tags:
        raise BundleStateError(f"the requested RC tag {rc_tag} does not exist on origin")
    else:
        match = _RC_TAG.fullmatch(rc_tag)
        if match is None or match.group("version") != version:
            raise BundleStateError(f"the requested RC tag {rc_tag} does not belong to version {version}")

    selected_ref = ref or rc_tag
    if selected_ref in tags:
        ref_sha = tags[selected_ref]
    elif _COMMIT_SHA.fullmatch(selected_ref):
        ref_sha = selected_ref
    else:
        raise BundleStateError(f"the build ref {selected_ref!r} is neither an existing tag nor a full commit SHA")

    return ReleaseRefs(version=version, ga_tag=ga_tag, rc_tag=rc_tag, ref=selected_ref, ref_sha=ref_sha)


def classify_release_lookup(returncode: int, stderr: str) -> bool:
    """Return True when ``bundle-v<version>`` exists, False when proven absent.

    A 404 is the ONLY absence signal. Any other non-zero result is an unknown
    state and raises, so a transient API failure can never be misread as "not
    published" and silently trigger a rebuild.
    """
    if returncode == 0:
        return True
    if re.search(r"not found \(http 404\)|release not found", stderr, re.IGNORECASE):
        return False
    raise BundleStateError(f"could not determine the bundle release state (gh exit {returncode}): {stderr.strip()}")


def parse_imagetools_digest(stdout: str) -> str:
    """Turn ``docker buildx imagetools inspect`` JSON output into a pinned ref."""
    digest = stdout.strip().strip('"')
    if not _DIGEST.fullmatch(digest):
        raise BundleStateError(f"image digest {digest!r} is not a sha256:<64 hex> manifest digest")
    return f"{RUNNER_IMAGE_REPOSITORY}@{digest}"


def validate_runner_image_ref(image_ref: str) -> str:
    """Reuse the release gate so a bad pin can never reach a real build."""
    error = released_runner_image_ref_error(image_ref)
    if error is not None:
        raise BundleStateError(error)
    return image_ref


def detect_release(repo: str, version: str, *, run=subprocess.run) -> bool:
    """Return True when ``bundle-v<version>`` exists, False when absent."""
    validate_version(version)
    tag = f"bundle-v{version}"
    result = run(
        ["gh", "api", f"repos/{repo}/releases/tags/{tag}"],
        capture_output=True,
        text=True,
    )
    return classify_release_lookup(result.returncode, result.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve/gate single-install bundle release state (FAR-3105).")
    subparsers = parser.add_subparsers(dest="command", required=True)

    detect = subparsers.add_parser("detect", help="print exists=true|false for bundle-v<version>")
    detect.add_argument("--repo", required=True, help="owner/repo")
    detect.add_argument("--version", required=True, help="X.Y.Z")

    args = parser.parse_args(argv)
    try:
        if args.command == "detect":
            exists = detect_release(args.repo, args.version)
            print(f"exists={'true' if exists else 'false'}")
            return 0
    except BundleStateError as exc:
        print(f"bundle-release-state: error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
