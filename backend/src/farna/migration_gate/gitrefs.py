"""Git release/ref resolution for the migration gate.

Published releases are the immutable ``bundle-vX.Y.Z`` tags. These helpers
resolve the last release reachable from a ref, the migrations a release pair
adds, and the head blob for one migration. They are git-only (no Alembic, no
database) and are used by the gate CLI and the stop-record generator.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .model import GateError

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = "backend/src/farna/db/migrations/versions"

#: A published release is identified by its immutable ``bundle-vX.Y.Z`` tag
#: (docs/release-process.md). RC, ``validated/`` and ``ci-verify-*`` tags are
#: not releases and are deliberately not matched.
_BUNDLE_TAG_RE = re.compile(r"^bundle-v(\d+)\.(\d+)\.(\d+)$")


# ---------------------------------------------------------------------------
# Git: resolve the release pair and the added file set
# ---------------------------------------------------------------------------
def _git(*args: str) -> subprocess.CompletedProcess[str]:
    # Arguments are git subcommand/flag literals plus refs and repo-relative
    # paths that git itself validates, passed as an argv list and never through
    # a shell, so no argument-injection sink exists here.
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False)  # noqa: S603, S607  # NOSONAR S8705 - fixed argv, git resolved from PATH


def _tag_version(tag: str) -> tuple[int, int, int]:
    match = _BUNDLE_TAG_RE.match(tag)
    if match is None:
        raise GateError(f"not a release tag: {tag}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def resolve_base_ref(head: str) -> str:
    """Resolve the last published release tag reachable from *head*.

    Published releases are the immutable ``bundle-vX.Y.Z`` tags. The newest one
    that is an ancestor of *head* is the release this change is being cut
    against. Never hard-coded: a release is whatever the tags say it is.
    """
    listing = _git("tag", "--list", "bundle-v*")
    if listing.returncode != 0:
        raise GateError(f"git tag failed: {listing.stderr.strip()}")
    candidates = sorted((tag for tag in listing.stdout.splitlines() if _BUNDLE_TAG_RE.match(tag)), key=_tag_version, reverse=True)
    if not candidates:
        raise GateError("no published release tag (bundle-vX.Y.Z) exists in this clone; fetch tags or pass --base explicitly")
    for tag in candidates:
        if _git("merge-base", "--is-ancestor", tag, head).returncode == 0:
            return tag
    raise GateError(f"no published release tag is an ancestor of {head!r}; pass --base explicitly")


def added_migration_files(base: str, head: str) -> list[str]:
    """Repo-relative paths ADDED to the migrations directory between *base* and *head*."""
    result = _git("diff", "--name-status", "--diff-filter=A", f"{base}...{head}", "--", MIGRATIONS_DIR)
    if result.returncode != 0:
        raise GateError(f"git diff {base}...{head} failed: {result.stderr.strip()}")
    paths: list[str] = []
    for line in result.stdout.splitlines():
        status, _, raw_path = line.partition("\t")
        if status.startswith("A") and raw_path:
            paths.append(raw_path)
    return paths


def migration_files_at(ref: str) -> list[str]:
    """Repo-relative migration paths present at *ref*, sorted.

    Used to seed the total revision→release map: files already present at the
    earliest release are not "added" by any later pair, so they must still map
    to a release.
    """
    result = _git("ls-tree", "-r", "--name-only", ref, "--", MIGRATIONS_DIR)
    if result.returncode != 0:
        raise GateError(f"git ls-tree {ref} failed: {result.stderr.strip()}")
    return sorted(line for line in result.stdout.splitlines() if line.endswith(".py"))


def materialise_from_ref(head: str, relative_path: str, destination: Path) -> Path:
    """Write the *head* blob for *relative_path* to *destination*.

    The classifier must see the migration as it exists at *head*, not as it
    exists in the working tree. For the normal run they are the same, but a
    ``--base/--head`` historical pair would otherwise classify today's file
    under yesterday's ref.
    """
    result = _git("show", f"{head}:{relative_path}")
    if result.returncode != 0:
        raise GateError(f"git show {head}:{relative_path} failed: {result.stderr.strip()}")
    destination.write_text(result.stdout, encoding="utf-8")
    return destination


def verify_ref(ref: str) -> str:
    result = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if result.returncode != 0:
        raise GateError(f"cannot resolve {ref!r} to a commit")
    return result.stdout.strip()


def _tag_key(tag: str) -> tuple[int, int, int]:
    match = _BUNDLE_TAG_RE.match(tag)
    if match is None:
        raise SystemExit(f"not a published release tag: {tag}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _version(tag: str) -> str:
    return tag[len("bundle-v") :]


def release_tags() -> list[str]:
    """Every published ``bundle-vX.Y.Z`` tag, oldest first, resolved from git."""
    argv = ["git", "-C", str(REPO_ROOT), "tag", "--list", "bundle-v*"]
    result = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603  # NOSONAR S8705 - fixed argv, git resolved from PATH
    if result.returncode != 0:
        raise SystemExit(f"git tag failed: {result.stderr.strip()}")
    tags = sorted(
        (tag for tag in result.stdout.splitlines() if _BUNDLE_TAG_RE.match(tag)),
        key=_tag_key,
    )
    if not tags:
        raise SystemExit("no bundle-vX.Y.Z release tags in this clone; run `git fetch --tags` first")
    return tags


def release_versions() -> tuple[str, ...]:
    """The tagged release versions in order, without the ``bundle-v`` prefix."""
    return tuple(_version(tag) for tag in release_tags())
