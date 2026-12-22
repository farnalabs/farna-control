#!/usr/bin/env python3
"""Resolve the previous published release and candidate tag for the coexistence rehearsal.

FAR-3151 wires the FAR-3129 coexistence rehearsal into the release-candidate
validation path (``rc-validate.yml``): the pair under test is the previous
published stable release and the RC candidate being validated. This helper is
the one readable, testable resolution both the weekly drift-detection run and
the release-boundary gate call, so the two never disagree about which release
is the predecessor.

Resolution rules:

* ``to_tag`` empty or ``head`` -> weekly shape: next target is the current
  checkout, predecessor is the newest stable ``vX.Y.Z`` tag.
* ``to_tag`` is an RC (``vX.Y.Z-rcN``) or stable tag -> release-boundary shape:
  predecessor is the greatest published stable ``vX.Y.Z`` tag strictly below
  the candidate's ``vX.Y.Z`` base version (so a cut ``v0.4.11-rc1`` rehearses
  from ``v0.4.10`` and a recut of ``v0.4.10-rc2`` rehearses from ``v0.4.9``).
* ``from_tag`` supplied -> used verbatim (still verified to exist as a git tag).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

_TAG_RE = re.compile(
    r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)(?:-rc(?P<rc>0|[1-9]\d*))?$",
    re.ASCII,
)
_STABLE_RE = re.compile(
    r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$",
    re.ASCII,
)
_HEAD = "head"


class TagResolutionError(ValueError):
    """The release pair cannot be resolved from the available git tags."""


def _version(tag: str) -> tuple[int, int, int]:
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise TagResolutionError(f"tag {tag!r} is not a vX.Y.Z or vX.Y.Z-rcN release tag")
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def _stable_version(tag: str) -> tuple[int, int, int] | None:
    match = _STABLE_RE.fullmatch(tag)
    if match is None:
        return None
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def resolve_previous_release(tags: list[str] | set[str], to_tag: str) -> str:
    """Return the stable predecessor tag for *to_tag* from *tags*.

    ``to_tag`` empty or ``head`` selects the newest stable tag; an explicit
    candidate selects the greatest stable tag strictly below its base version.
    Never returns the candidate itself, so an RC never rehearses against itself.
    """
    stable = [(version, tag) for tag in tags if (version := _stable_version(tag)) is not None]
    if not stable:
        raise TagResolutionError("no published stable vX.Y.Z release tag exists")
    if to_tag in ("", _HEAD):
        return max(stable)[1]
    candidate_version = _version(to_tag)
    earlier = [(version, tag) for version, tag in stable if version < candidate_version]
    if not earlier:
        raise TagResolutionError(f"no stable vX.Y.Z release tag exists strictly below {to_tag}")
    return max(earlier)[1]


def resolve_release_pair(
    tags: list[str] | set[str],
    from_tag: str = "",
    to_tag: str = "",
    *,
    allow_missing_candidate: bool = False,
) -> tuple[str, str]:
    """Resolve the ``(from_tag, effective_to_tag)`` pair from *tags*.

    ``to_tag`` blank or ``head`` selects the weekly shape: predecessor is the
    newest stable tag unless ``from_tag`` names one. An explicit
    ``vX.Y.Z``/``vX.Y.Z-rcN`` candidate selects the greatest stable tag strictly
    below its base version unless ``from_tag`` names one, and must exist in
    *tags* unless *allow_missing_candidate* is set (dry runs only). A
    non-release explicit candidate (for example a published short-SHA image
    tag) is accepted only alongside an explicit ``from_tag``, because there is
    no semver base from which to select a predecessor. Every explicit
    ``from_tag`` must exist in *tags*.
    """
    explicit_from = from_tag.strip()
    explicit_to = to_tag.strip()
    if explicit_from and explicit_from not in tags:
        raise TagResolutionError(f"from_tag {explicit_from!r} does not exist in the checkout")
    if explicit_to in ("", _HEAD):
        selected_from = explicit_from or resolve_previous_release(tags, _HEAD)
        return selected_from, _HEAD
    try:
        _version(explicit_to)
    except TagResolutionError:
        if not explicit_from:
            raise
    else:
        if not allow_missing_candidate and explicit_to not in tags:
            raise TagResolutionError(f"candidate tag {explicit_to!r} does not exist in the checkout")
    selected_from = explicit_from or resolve_previous_release(tags, explicit_to)
    return selected_from, explicit_to


def list_git_tags(repo: Path) -> set[str]:
    resolved_repo = repo.resolve()
    if not resolved_repo.is_dir():
        raise TagResolutionError(f"repository path {repo} is not a directory")
    try:
        completed = subprocess.run(
            ["git", "tag", "--list"],
            cwd=resolved_repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TagResolutionError(f"could not list git tags in {repo}: {exc}") from exc
    if completed.returncode != 0:
        raise TagResolutionError(f"git tag --list failed in {repo}: {(completed.stderr or completed.stdout).strip()}")
    return {line.strip() for line in completed.stdout.splitlines() if line.strip()}


def _write_github_output(path: Path, *, from_tag: str, to_tag: str) -> None:
    with path.open("a", encoding="utf-8") as handle:  # NOSONAR pythonsecurity:S8707 - --github-output is the workflow-provided $GITHUB_OUTPUT path
        handle.write(f"from_tag={from_tag}\n")
        handle.write(f"to_tag={to_tag}\n")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-tag", default="", help="explicit previous published release tag (blank = resolve from --to-tag)")
    parser.add_argument("--to-tag", default="", help="candidate release tag, or blank/head to build the current checkout")
    parser.add_argument("--repo", type=Path, default=default_repo, help="git checkout to read tags from (default: %(default)s)")
    parser.add_argument("--github-output", type=Path, help="append from_tag/to_tag key=value lines to this file")
    parser.add_argument("--allow-missing-candidate", action="store_true", help="do not require --to-tag to exist in the checkout (dry runs only)")
    parser.add_argument("--require-candidate", action="store_true", help="refuse blank/head --to-tag (release-boundary callers must name the RC tag)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        tags = list_git_tags(args.repo)
        to_tag = args.to_tag.strip()
        if args.require_candidate and (not to_tag or to_tag == _HEAD):
            raise TagResolutionError("a release-boundary caller must supply the immutable candidate tag via --to-tag")
        from_tag, effective_to = resolve_release_pair(
            tags,
            args.from_tag,
            to_tag,
            allow_missing_candidate=args.allow_missing_candidate,
        )
    except TagResolutionError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    if args.github_output:
        _write_github_output(args.github_output, from_tag=from_tag, to_tag=effective_to)
    print(f"previous published release: {from_tag}")
    print(f"release candidate / next target: {effective_to}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
