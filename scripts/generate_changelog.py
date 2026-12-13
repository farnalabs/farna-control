#!/usr/bin/env python3
"""Generate a label-driven changelog section from merged pull requests.

Used by Release: Unified Pipeline (``.github/workflows/release-unified.yml``,
the ``promote`` action) to build the ``CHANGELOG.md`` section and the GitHub
Release notes for a GA tag. Classification is driven entirely by
``changelog:*`` labels:

* ``changelog: breaking``  -> **Breaking Changes**
* ``changelog: feature``   -> **Features**
* ``changelog: fix``       -> **Fixes**
* ``changelog: none``      -> excluded from the listing
* no ``changelog:*`` label -> counted in the trailing "Other" line only

Sections render in the fixed order Breaking Changes, Features, Fixes.
PRs that are excluded or unlabelled are never listed individually; they are
summarised in a single italic "Other" line.

Data collection walks ``git log <from>..<to>`` subjects for PR numbers
(``(#1234)`` suffix and ``Merge pull request #N`` subjects), falling back to
``gh pr list --state merged`` when the range yields none. Per-PR metadata
(labels/title/url) comes from ``gh pr view``. When ``gh`` is unavailable or a
lookup fails the PR is included as unlabelled and a warning is printed to
stderr — a notes failure must never crash the release job.

The start ref can be derived from the previous GA release with
``--from-previous <X.Y.Z>``: the previous ``vX.Y.Z`` tag is selected by VERSION
ORDER (not by ``git describe`` ancestry) and the base is its parent commit —
the validated RC commit the GA release was built on. A GA tag points at a
release-metadata commit that is not an ancestor of ``main``, so ancestry-based
resolution silently skips GA releases and re-lists their pull requests.

A duplication guard (``--guard-against <CHANGELOG.md>``, and always against
``--output``) refuses to render a section whose PR numbers already appear in an
earlier published section: that overlap is the observable symptom of a wrong
changelog base, and it must fail loudly rather than publish the duplicate.

Dependency-free (stdlib only; ``subprocess`` drives ``git`` / ``gh``).

Unit tests: backend/tests/unit/tools/test_generate_changelog.py.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

# Label vocabulary (these four labels already exist in the repo).
LABEL_BREAKING = "changelog: breaking"
LABEL_FEATURE = "changelog: feature"
LABEL_FIX = "changelog: fix"
LABEL_NONE = "changelog: none"

# Rendered section headings, in render order.
SECTION_BREAKING = "Breaking Changes"
SECTION_FEATURES = "Features"
SECTION_FIXES = "Fixes"
SECTION_ORDER: tuple[str, ...] = (SECTION_BREAKING, SECTION_FEATURES, SECTION_FIXES)

_LABEL_TO_SECTION: dict[str, str] = {
    LABEL_BREAKING: SECTION_BREAKING,
    LABEL_FEATURE: SECTION_FEATURES,
    LABEL_FIX: SECTION_FIXES,
}

# PR-number extraction from commit subjects: squash-merge suffix "(#1234)"
# at end of subject, and GitHub's own "Merge pull request #1234 from ..." subject.
_PR_SUFFIX_RE = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_SUBJECT_RE = re.compile(r"\bMerge pull request #(\d+)\b")

# A GA release tag, strictly vX.Y.Z. This deliberately matches neither an RC tag
# (vX.Y.Z-rcN), nor a helper tag (ci-verify-*), nor a namespaced tag such as
# validated/vX.Y.Z-rcN — none of which may ever be the changelog base.
_GA_TAG_RE = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")
_VERSION_RE = re.compile(r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")

# One rendered PR line: "- [#123](url) — title" or "- #123 — title".
_CHANGELOG_PR_LINE_RE = re.compile(r"^-\s+\[?#(?P<number>\d+)\]?")

_UNRELEASED_HEADING_RE = re.compile(r"^## \[Unreleased\]")
_SECTION_HEADING_PREFIX = "## ["


class ChangelogBaseError(RuntimeError):
    """The changelog base could not be resolved safely."""


@dataclass(frozen=True)
class PrInfo:
    """Metadata for one merged pull request."""

    number: int
    title: str
    url: str
    labels: tuple[str, ...]


def _warn(msg: str) -> None:
    print(f"generate_changelog: {msg}", file=sys.stderr)


def _run(cmd: Sequence[str]) -> tuple[int, str, str]:
    """Run a subprocess, returning (returncode, stdout, stderr).

    A missing executable degrades to returncode 127 instead of raising, so
    callers can fall back gracefully when ``git``/``gh`` is unavailable.
    """
    try:
        proc = subprocess.run(
            list(cmd),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


# ---------------------------------------------------------------------------
# Pure helpers (no git/gh — unit-tested directly)
# ---------------------------------------------------------------------------


def extract_pr_numbers(subjects: Sequence[str]) -> list[int]:
    """Extract PR numbers from commit subjects, preserving order, deduped."""
    seen: set[int] = set()
    numbers: list[int] = []
    for subject in subjects:
        match = _PR_SUFFIX_RE.search(subject) or _MERGE_SUBJECT_RE.search(subject)
        if match is None:
            continue
        number = int(match.group(1))
        if number in seen:
            continue
        seen.add(number)
        numbers.append(number)
    return numbers


def _parse_version_tuple(version: str) -> tuple[int, int, int]:
    """Parse ``X.Y.Z`` (or ``vX.Y.Z``) into a comparable tuple."""
    match = _VERSION_RE.match(version.strip())
    if match is None:
        raise ChangelogBaseError(f"'{version}' is not an X.Y.Z release version")
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))


def select_previous_ga_tag(tags: Sequence[str], version: str) -> str | None:
    """Return the highest ``vX.Y.Z`` tag strictly below *version*, by version order.

    RC tags (``vX.Y.Z-rcN``), helper tags (``ci-verify-*``) and namespaced tags
    (``validated/vX.Y.Z-rcN``) never match, so they can never become the base.
    ``None`` means this is the first GA release.
    """
    target = _parse_version_tuple(version)
    best_tag: str | None = None
    best_version: tuple[int, int, int] | None = None
    for raw in tags:
        tag = raw.strip()
        match = _GA_TAG_RE.match(tag)
        if match is None:
            continue
        candidate = (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))
        if candidate >= target:
            continue
        if best_version is None or candidate > best_version:
            best_tag, best_version = tag, candidate
    return best_tag


def extract_changelog_pr_numbers(text: str) -> set[int]:
    """Return every PR number rendered as a changelog entry line in *text*."""
    numbers: set[int] = set()
    for line in text.splitlines():
        match = _CHANGELOG_PR_LINE_RE.match(line)
        if match is not None:
            numbers.add(int(match.group("number")))
    return numbers


def extract_section(doc: str, version: str) -> str:
    """Return the ``## [version]`` section of *doc*, or an empty string."""
    heading = f"{_SECTION_HEADING_PREFIX}{version}]"
    collected: list[str] = []
    inside = False
    for line in doc.splitlines():
        if line.startswith(_SECTION_HEADING_PREFIX):
            if line.startswith(heading):
                inside = True
                continue
            if inside:
                break
            continue
        if inside:
            collected.append(line)
    return "\n".join(collected)


def find_duplicate_pr_numbers(new_section: str, existing_doc: str, version: str) -> list[int]:
    """Return PR numbers the new section shares with an EARLIER published section.

    The section for *version* itself is excluded, so regenerating or replacing
    the same version is idempotent. Any overlap with another version's section
    means the changelog base reached back past a release that was already
    published — the defect this guard exists to catch.
    """
    new_numbers = extract_changelog_pr_numbers(new_section)
    own_numbers = extract_changelog_pr_numbers(extract_section(existing_doc, version))
    prior_numbers = extract_changelog_pr_numbers(existing_doc) - own_numbers
    return sorted(new_numbers & prior_numbers)


def classify_prs(prs: Sequence[PrInfo]) -> tuple[dict[str, list[PrInfo]], int]:
    """Group PRs into changelog sections and count the 'Other' remainder.

    Returns ``(groups, other_count)`` where *groups* has exactly the
    ``SECTION_ORDER`` keys (possibly empty lists) and *other_count* is the
    number of PRs with ``changelog: none`` or no ``changelog:*`` label —
    i.e. every PR NOT listed in any section. Section labels win over
    ``changelog: none`` if somehow both are applied; between section labels
    the ``SECTION_ORDER`` precedence applies (breaking first).
    """
    groups: dict[str, list[PrInfo]] = {name: [] for name in SECTION_ORDER}
    other_count = 0
    for pr in prs:
        label_set = set(pr.labels)
        placed = False
        for section_name in SECTION_ORDER:
            if any(_LABEL_TO_SECTION.get(label) == section_name for label in label_set):
                groups[section_name].append(pr)
                placed = True
                break
        if not placed:
            # Either explicitly 'changelog: none' or unlabelled — both are
            # counted in the Other line and never listed individually.
            other_count += 1
    return groups, other_count


def render_release_section(
    version: str,
    groups: dict[str, list[PrInfo]],
    other_count: int,
    summary: str,
    when: date,
) -> str:
    """Render the ``## [version]`` markdown section.

    The optional *summary* (hand-written narrative) sits directly below the
    version heading, above the sections. Empty sections are omitted. The
    'Other' line is emitted only when at least one PR falls outside the
    listed sections.
    """
    lines: list[str] = [f"## [{version}] — {when.isoformat()}", ""]
    stripped_summary = summary.strip()
    if stripped_summary:
        lines.extend([stripped_summary, ""])
    for section_name in SECTION_ORDER:
        entries = groups.get(section_name, [])
        if not entries:
            continue
        lines.append(f"### {section_name}")
        for pr in entries:
            if pr.url:
                lines.append(f"- [#{pr.number}]({pr.url}) — {pr.title}")
            else:
                lines.append(f"- #{pr.number} — {pr.title}")
        lines.append("")
    if other_count > 0:
        lines.append(f"_Plus {other_count} internal changes and fixes._")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def upsert_section(doc: str, section: str, version: str) -> str:
    """Insert *section* into *doc*, or replace an existing ``## [version]``.

    Insertion point: directly below the file header and any leading
    ``## [Unreleased]`` section, so the newest release sits at the top of the
    released history. All pre-existing content outside the replaced/inserted
    section is left intact. Running twice with the same *section* is a no-op
    (idempotent — never duplicates).
    """
    lines = doc.splitlines()
    heading_re = re.compile(rf"^{re.escape(_SECTION_HEADING_PREFIX)}{re.escape(version)}\]")

    body = section.splitlines()
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()

    # Replace an existing section for this version, if present.
    for idx, line in enumerate(lines):
        if heading_re.match(line):
            end = next(
                (i for i in range(idx + 1, len(lines)) if lines[i].startswith(_SECTION_HEADING_PREFIX)),
                len(lines),
            )
            return _concat(lines[:idx], body, lines[end:])

    # Insertion point: after the header, skipping any leading Unreleased section.
    starts = [i for i, line in enumerate(lines) if line.startswith(_SECTION_HEADING_PREFIX)]
    if starts:
        insert_at = starts[0]
        while insert_at < len(lines) and _UNRELEASED_HEADING_RE.match(lines[insert_at]):
            insert_at = next(
                (i for i in range(insert_at + 1, len(lines)) if lines[i].startswith(_SECTION_HEADING_PREFIX)),
                len(lines),
            )
    else:
        insert_at = len(lines)
    return _concat(lines[:insert_at], body, lines[insert_at:])


def _concat(*chunks: list[str]) -> str:
    """Join line chunks, inserting a single blank line between non-blank
    boundaries and normalising to exactly one trailing newline."""
    out: list[str] = []
    for chunk in chunks:
        if not chunk:
            continue
        if out and out[-1].strip() and chunk[0].strip():
            out.append("")
        out.extend(chunk)
    while out and not out[-1].strip():
        out.pop()
    if not out:
        return ""
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# git / gh collection (graceful degradation — never fatal)
# ---------------------------------------------------------------------------


def _git_log_subjects(from_ref: str, to_ref: str) -> list[str]:
    rc, out, err = _run(["git", "log", f"{from_ref}..{to_ref}", "--pretty=%s"])
    if rc != 0:
        _warn(f"git log {from_ref}..{to_ref} failed ({err.strip() or f'exit {rc}'}); falling back to gh")
        return []
    return [line for line in out.splitlines() if line.strip()]


def _git_root_commit(ref: str) -> str:
    """Return the newest root commit reachable from *ref* (first release base)."""
    rc, out, err = _run(["git", "rev-list", "--max-parents=0", ref])
    roots = [line.strip() for line in out.splitlines() if line.strip()]
    if rc != 0 or not roots:
        raise ChangelogBaseError(
            f"could not resolve a root commit for {ref} ({err.strip() or f'exit {rc}'}); refusing to guess a changelog base"
        )
    return roots[-1]


def resolve_previous_ga_base(version: str, to_ref: str = "HEAD") -> str:
    """Resolve the changelog base from the previous GA release, by version order.

    The previous ``vX.Y.Z`` tag is selected by version order, never by ``git
    describe`` ancestry: a GA tag points at a release-metadata commit that is
    not an ancestor of ``main``, so ancestry resolution silently skips it and
    re-lists the PRs of every GA release since the last one it can reach.

    The base is the parent of that tag's release-metadata commit — the
    validated RC commit on ``main``. This fails loudly (never falls back to a
    wrong range) when the tag has no parent or the parent is not reachable from
    *to_ref*. With no earlier GA tag the root commit is the base (first
    release), as before.
    """
    rc, out, err = _run(["git", "tag", "--list", "v*"])
    if rc != 0:
        raise ChangelogBaseError(
            f"could not list release tags ({err.strip() or f'exit {rc}'}); refusing to guess a changelog base"
        )
    previous_tag = select_previous_ga_tag(out.splitlines(), version)
    if previous_tag is None:
        root = _git_root_commit(to_ref)
        _warn(f"no GA tag below v{version.lstrip('v')}; using the root commit {root} as the changelog base")
        return root
    rc, out, err = _run(["git", "rev-parse", "--verify", f"{previous_tag}^{{commit}}^"])
    base = out.strip()
    if rc != 0 or not base:
        raise ChangelogBaseError(
            f"the previous GA tag {previous_tag} has no parent commit "
            f"({err.strip() or f'exit {rc}'}); refusing to guess a changelog base"
        )
    rc, _, _ = _run(["git", "merge-base", "--is-ancestor", base, to_ref])
    if rc != 0:
        raise ChangelogBaseError(
            f"the changelog base {base} (parent of the {previous_tag} release-metadata commit) "
            f"is not reachable from {to_ref}; refusing to generate a section from a wrong range"
        )
    _warn(f"changelog base {base} resolved from the previous GA tag {previous_tag}")
    return base


def _gh_available() -> bool:
    rc, _, _ = _run(["gh", "--version"])
    return rc == 0


def _gh_merged_pr_numbers(limit: int) -> list[int]:
    rc, out, err = _run(["gh", "pr", "list", "--state", "merged", "--limit", str(limit), "--json", "number"])
    if rc != 0:
        _warn(f"gh pr list failed ({err.strip() or f'exit {rc}'}); changelog will be empty")
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        _warn("gh pr list returned non-JSON output; changelog will be empty")
        return []
    if not isinstance(data, list):
        _warn("gh pr list returned unexpected JSON shape; changelog will be empty")
        return []
    return [item["number"] for item in data if isinstance(item, dict) and isinstance(item.get("number"), int)]


def _unlabelled_pr(number: int) -> PrInfo:
    return PrInfo(number=number, title=f"#{number}", url="", labels=())


def _fetch_pr_info(number: int) -> PrInfo:
    """Fetch labels/title/url for one PR; degrade to unlabelled on any failure."""
    rc, out, err = _run(["gh", "pr", "view", str(number), "--json", "labels,title,url"])
    if rc != 0:
        _warn(f"could not fetch PR #{number} ({err.strip() or f'exit {rc}'}); including it as unlabelled")
        return _unlabelled_pr(number)
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        _warn(f"gh pr view #{number} returned non-JSON; including it as unlabelled")
        return _unlabelled_pr(number)
    if not isinstance(data, dict):
        _warn(f"gh pr view #{number} returned unexpected JSON shape; including it as unlabelled")
        return _unlabelled_pr(number)
    raw_labels = data.get("labels")
    labels: list[str] = []
    if isinstance(raw_labels, list):
        labels.extend(
            entry["name"] for entry in raw_labels if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        )
    raw_title = data.get("title")
    title = raw_title if isinstance(raw_title, str) else f"#{number}"
    raw_url = data.get("url")
    url = raw_url if isinstance(raw_url, str) else ""
    return PrInfo(number=number, title=title, url=url, labels=tuple(labels))


def collect_prs(from_ref: str, to_ref: str, pr_limit: int) -> list[PrInfo]:
    """Collect PR metadata for the range, degrading gracefully throughout."""
    subjects = _git_log_subjects(from_ref, to_ref)
    numbers = extract_pr_numbers(subjects)
    if not numbers:
        _warn(
            f"no PR numbers found in git subjects for {from_ref}..{to_ref}; falling back to 'gh pr list --state merged'"
        )
        numbers = _gh_merged_pr_numbers(pr_limit)
    numbers = numbers[:pr_limit]
    if not numbers:
        return []
    if not _gh_available():
        _warn("gh CLI unavailable; including all PRs as unlabelled")
        return [_unlabelled_pr(number) for number in numbers]
    return [_fetch_pr_info(number) for number in numbers]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate a label-driven changelog section from merged PRs.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from", dest="from_ref", metavar="<ref>", help="start ref (exclusive)")
    source.add_argument(
        "--from-previous",
        dest="from_previous",
        metavar="<X.Y.Z>",
        help=(
            "derive the start ref from the previous GA release: the highest vX.Y.Z tag strictly below "
            "this version, by version order, and its parent commit"
        ),
    )
    parser.add_argument("--to", dest="to_ref", default="HEAD", metavar="<ref>", help="end ref (inclusive)")
    parser.add_argument("--version", metavar="<X.Y.Z>", help="release version being written")
    parser.add_argument("--output", type=Path, metavar="<path>", help="CHANGELOG.md to prepend/replace into")
    parser.add_argument("--summary", default="", metavar="<prose>", help="high-level narrative for the version section")
    parser.add_argument("--body-only", action="store_true", help="print markdown only; do not touch any file")
    parser.add_argument(
        "--print-base",
        action="store_true",
        help="print the resolved start ref and exit (requires --from-previous)",
    )
    parser.add_argument(
        "--guard-against",
        type=Path,
        metavar="<path>",
        help=(
            "existing CHANGELOG.md to check the generated section against for PR numbers already "
            "published in an earlier section; refuses to render on any overlap"
        ),
    )
    parser.add_argument(
        "--pr-limit",
        type=int,
        default=200,
        metavar="<n>",
        help="maximum PRs to inspect (also the gh fallback limit)",
    )
    return parser


def _resolve_from_ref(args: argparse.Namespace) -> str:
    """Return the start ref, resolving ``--from-previous`` when asked."""
    if args.from_previous is None:
        return str(args.from_ref)
    try:
        base = resolve_previous_ga_base(args.from_previous, args.to_ref)
    except ChangelogBaseError as exc:
        _warn(str(exc))
        raise SystemExit(1) from exc
    if args.print_base:
        sys.stdout.write(base + "\n")
        raise SystemExit(0)
    return base


def _guard_document(args: argparse.Namespace, existing: str) -> str | None:
    """Pick the CHANGELOG.md the generated section is checked against.

    ``--guard-against`` wins when given; otherwise the ``--output`` file itself
    is the guard, so writing a changelog can never publish a duplicated section.
    A named guard file that does not exist fails closed: silently skipping the
    guard would defeat the one safety net that catches a wrong base.
    """
    if args.guard_against is not None:
        if not args.guard_against.exists():
            _warn(f"--guard-against file {args.guard_against} does not exist; refusing to skip the duplication guard")
            raise SystemExit(1)
        return args.guard_against.read_text(encoding="utf-8")
    if args.output is not None:
        return existing
    return None


def main(argv: Sequence[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.print_base and not args.version:
        parser.error("--version is required unless --print-base is used")
    if args.print_base and args.from_previous is None:
        parser.error("--print-base requires --from-previous")

    from_ref = _resolve_from_ref(args)
    prs = collect_prs(from_ref, args.to_ref, args.pr_limit)
    groups, other_count = classify_prs(prs)
    section = render_release_section(args.version, groups, other_count, args.summary, datetime.now(UTC).date())

    existing = ""
    if args.output is not None and args.output.exists():
        existing = args.output.read_text(encoding="utf-8")
    guard_doc = _guard_document(args, existing)
    if guard_doc is not None:
        duplicates = find_duplicate_pr_numbers(section, guard_doc, args.version)
        if duplicates:
            listed = ", ".join(f"#{number}" for number in duplicates)
            _warn(
                f"refusing to render {args.version}: the generated section re-lists PR(s) {listed} "
                "already published in an earlier CHANGELOG section. The changelog base is probably wrong."
            )
            raise SystemExit(1)

    sys.stdout.write(section)
    if args.body_only or args.output is None:
        return
    updated = upsert_section(existing, section, args.version)
    with args.output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(updated)


if __name__ == "__main__":
    main()
