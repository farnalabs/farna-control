#!/usr/bin/env python3
"""Validate published bundle releases and resolve their semantic predecessor.

The native release smoke workflow uses this helper for every release-consuming
path.  GitHub API JSON is deliberately passed in from the workflow so the
predicate and history selection are executable and unit-testable in one place.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple


def _print_stdout(msg: str) -> None:
    sys.stdout.write(msg + "\n")


def _print_stderr(msg: str) -> None:
    sys.stderr.write(msg + "\n")


_TAG_RE = re.compile(
    r"bundle-v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)",
    re.ASCII,
)


class ReleaseValidationError(ValueError):
    """The supplied release JSON or tag is not a published bundle release."""


def _version(tag: str) -> tuple[int, int, int]:
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise ReleaseValidationError(f"tag must match bundle-vX.Y.Z exactly: {tag}")
    return tuple(int(match.group(part)) for part in ("major", "minor", "patch"))


def _load_json(path: Path) -> Any:
    # ``path`` is a CLI argument supplied by the calling workflow
    # (.github/workflows/native-release-smoke.yml writes the ``gh api``
    # response to fixed paths such as release.json / release-pages.json); it is
    # never user- or model-supplied, so this S8707 taint flow is a false
    # positive.
    try:
        return json.loads(path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseValidationError(f"cannot read GitHub API JSON from {path}: {exc}") from exc


def validate_published_release(tag: str, release: Any) -> str:
    """Return *tag* only when it is an exact, existing published release."""
    _version(tag)
    if not isinstance(release, dict):
        raise ReleaseValidationError(f"release response for {tag} is not an object")
    if release.get("tag_name") != tag:
        raise ReleaseValidationError(f"release response does not identify requested tag: {tag}")
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise ReleaseValidationError(f"release is not published: {tag}")
    return tag


def _history_pages(payload: Any) -> list[list[dict[str, Any]]]:
    if not isinstance(payload, list):
        raise ReleaseValidationError("release history response is not a list of pages")
    pages: list[list[dict[str, Any]]] = []
    for page in payload:
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise ReleaseValidationError("release history contains an invalid page")
        pages.append(page)
    return pages


def _published_bundle_releases(release_pages: Any) -> dict[str, dict[str, Any]]:
    """Return tag -> release for every published bundle entry, validating all pages."""
    pages = _history_pages(release_pages)
    releases: dict[str, dict[str, Any]] = {}
    for page in pages:
        for release in page:
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not tag.startswith("bundle-v"):
                continue
            # Validate EVERY bundle history entry, drafts and prereleases
            # included, so malformed history fails closed instead of being
            # silently skipped.
            _version(tag)
            if release.get("draft") is not False or release.get("prerelease") is not False:
                continue
            releases[tag] = release
    return releases


def published_tags(release_pages: Any) -> list[str]:
    """Return all published bundle tags, validating every bundle history entry."""
    return sorted(_published_bundle_releases(release_pages), key=_version)


class PredecessorResolution(NamedTuple):
    """A resolved N-1 predecessor plus the earlier releases skipped as incomplete."""

    tag: str | None
    skipped: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _predecessor_asset_slots(version: str) -> tuple[tuple[str, ...], ...]:
    """Asset-name groups the N-1 upgrade path consumes, one group per requirement.

    A release is upgradeable only when every group is satisfied; names within a
    group are alternatives because bundle releases predating the
    farna-control/modulo rename legitimately carry the legacy prefix.
    """
    return (
        (f"farna-control-{version}-linux-amd64.tar.gz", f"modulo-{version}-linux-amd64.tar.gz"),
        (f"farna-control-{version}-compose.tar.gz", f"modulo-{version}-compose.tar.gz"),
        ("RELEASE_MANIFEST.json",),
        ("RELEASE_MANIFEST.json.sig",),
        ("SHA256SUMS",),
    )


def missing_predecessor_assets(release: dict[str, Any], tag: str) -> tuple[str, ...]:
    """Return the asset groups *release* lacks that the N-1 upgrade leg needs."""
    assets = {asset.get("name") for asset in release.get("assets") or [] if isinstance(asset, dict) and isinstance(asset.get("name"), str)}
    version = tag.removeprefix("bundle-v")
    missing = [" or ".join(slot) for slot in _predecessor_asset_slots(version) if not assets.intersection(slot)]
    return tuple(missing)


def resolve_predecessor(release_pages: Any, current: str) -> PredecessorResolution:
    """Resolve the nearest EARLIER published bundle release complete enough to upgrade from.

    Candidates are ordered by semantic version, never by release-feed order, and
    only releases strictly below *current* are eligible: the tag under test can
    never be selected as its own predecessor. A release that is present but
    missing one of the assets the upgrade path consumes is skipped in favour of
    the next earlier candidate and reported in ``skipped`` so the caller can say
    so; when no earlier release is complete the resolution's tag is ``None`` and
    ``skipped`` names what was wrong with each candidate.
    """
    current_version = _version(current)
    releases = _published_bundle_releases(release_pages)
    if current not in releases:
        raise ReleaseValidationError(f"current release is not published: {current}")
    earlier = sorted(
        (tag for tag in releases if _version(tag) < current_version),
        key=_version,
        reverse=True,
    )
    skipped: list[tuple[str, tuple[str, ...]]] = []
    for candidate in earlier:
        missing = missing_predecessor_assets(releases[candidate], candidate)
        if missing:
            skipped.append((candidate, missing))
            continue
        return PredecessorResolution(tag=candidate, skipped=tuple(skipped))
    return PredecessorResolution(tag=None, skipped=tuple(skipped))


def no_predecessor_message(current: str, skipped: tuple[tuple[str, tuple[str, ...]], ...]) -> str:
    """Name what is missing when no earlier published release can be upgraded from."""
    if not skipped:
        return f"no published bundle release earlier than {current} exists in the release history - there is no N-1 predecessor to upgrade from"
    detail = "; ".join(f"{tag} is incomplete (missing {', '.join(missing)})" for tag, missing in skipped)
    return f"no published bundle release earlier than {current} is complete enough to upgrade from: {detail}"


def resolve_n_minus_1(release_pages: Any, current: str) -> str | None:
    """Resolve the published semantic predecessor of *current* across all pages."""
    return resolve_predecessor(release_pages, current).tag


def resolve_previous_release(release_pages: Any, current: str) -> str | None:
    """Resolve the greatest published bundle tag strictly below *current*.

    Unlike :func:`resolve_n_minus_1`, *current* need not be published.  The RC
    validation gate resolves its rollback target when the RC is cut, before
    ``release-unified.yml`` publishes the current ``bundle-v*`` release, so the
    current version is excluded from the candidate set rather than required in
    the release history.
    """
    current_version = _version(current)
    predecessors = [tag for tag in published_tags(release_pages) if _version(tag) < current_version]
    return predecessors[-1] if predecessors else None


_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_PINNED_IMAGE = "ghcr.io/farnalabs/farna-control"


def _subject_digests(subject: Any) -> set[str]:
    """Extract valid SHA-256 digests from an attestation's image subjects."""
    if not isinstance(subject, list):
        return set()
    digests: set[str] = set()
    for entry in subject:
        if not isinstance(entry, dict):
            continue
        digest = entry.get("digest")
        if not isinstance(digest, dict):
            continue
        value = digest.get("sha256")
        if isinstance(value, str) and _DIGEST_RE.fullmatch(f"sha256:{value}"):
            digests.add(f"sha256:{value}")
    return digests


def _attested_digests(payload: Any) -> set[str]:
    """Collect digests only from verified in-toto statement subject fields.

    ``gh attestation verify --format json`` emits one object per verified
    attestation shaped ``{"attestation": ..., "verificationResult": {...}}``,
    and the in-toto statement carrying the ``subject`` array lives at
    ``verificationResult.statement``.  The unverified bundle under
    ``attestation`` is deliberately never read: its contents are
    workflow-controlled metadata, not the verified statement.  A bare in-toto
    statement is also accepted at the top level.
    """
    if isinstance(payload, list):
        digests: set[str] = set()
        for item in payload:
            digests.update(_attested_digests(item))
        return digests
    if not isinstance(payload, dict):
        return set()

    digests = _subject_digests(payload.get("subject"))
    verification_result = payload.get("verificationResult")
    if isinstance(verification_result, dict):
        statement = verification_result.get("statement")
        if isinstance(statement, dict):
            digests.update(_subject_digests(statement.get("subject")))
    return digests


def verify_image_digest(image: str, resolved_digest: str, attestation: Any) -> str:
    """Return the digest only when it is covered by published provenance."""
    pinned_references = (f"{_PINNED_IMAGE}:", f"{_PINNED_IMAGE}@")
    if image != _PINNED_IMAGE and not image.startswith(pinned_references):
        raise ReleaseValidationError(f"image must be this project's GHCR reference ({_PINNED_IMAGE}): {image}")
    if _DIGEST_RE.fullmatch(resolved_digest) is None:
        raise ReleaseValidationError(f"resolved image digest is invalid: {resolved_digest}")
    attested = _attested_digests(attestation)
    if resolved_digest not in attested:
        raise ReleaseValidationError(f"published provenance for {image} does not contain resolved digest {resolved_digest}")
    return resolved_digest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate one release API response")
    validate.add_argument("--tag", required=True)
    validate.add_argument("--release-json", type=Path, required=True)

    published = subparsers.add_parser("published-tags", help="list published bundle tags")
    published.add_argument("--release-json", type=Path, required=True)

    predecessor = subparsers.add_parser("resolve-n-minus-1", help="resolve a release predecessor")
    predecessor.add_argument("--current", required=True)
    predecessor.add_argument("--release-json", type=Path, required=True)

    previous = subparsers.add_parser(
        "resolve-previous",
        help="resolve the published predecessor of a not-yet-published release",
    )
    previous.add_argument("--current", required=True)
    previous.add_argument("--release-json", type=Path, required=True)

    image = subparsers.add_parser("verify-image-digest", help="verify an image digest against provenance")
    image.add_argument("--image", required=True)
    image.add_argument("--digest", required=True)
    image.add_argument("--attestation-json", type=Path, required=True)
    return parser


def _print_predecessor(current: str, payload: Any) -> None:
    """Print the N-1 predecessor, reporting each skipped release on stderr."""
    resolution = resolve_predecessor(payload, current)
    for skipped_tag, missing in resolution.skipped:
        _print_stderr(f"skipping {skipped_tag}: missing {', '.join(missing)}")
    if resolution.tag is None:
        raise ReleaseValidationError(no_predecessor_message(current, resolution.skipped))
    _print_stdout(resolution.tag)


def _run_release_command(args: argparse.Namespace, payload: Any) -> None:
    """Dispatch a command that consumes the release-history JSON payload."""
    if args.command == "validate":
        _print_stdout(validate_published_release(args.tag, payload))
    elif args.command == "published-tags":
        _print_stdout("\n".join(published_tags(payload)))
    elif args.command == "resolve-n-minus-1":
        _print_predecessor(args.current, payload)
    else:
        previous = resolve_previous_release(payload, args.current)
        if previous is not None:
            _print_stdout(previous)


def _run_command(args: argparse.Namespace) -> None:
    """Load the command's input JSON and dispatch to the matching handler."""
    if args.command == "verify-image-digest":
        payload = _load_json(args.attestation_json)
        _print_stdout(verify_image_digest(args.image, args.digest, payload))
        return
    _run_release_command(args, _load_json(args.release_json))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _run_command(args)
        return 0
    except ReleaseValidationError as exc:
        _print_stderr(f"release validation failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
