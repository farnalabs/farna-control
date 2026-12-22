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

A duplication guard (``--guard-against <CHANGELOG.md>``, and always against
``--output``) refuses to render a section whose PR numbers already appear in an
earlier published section: that overlap is the observable symptom of a wrong
changelog base, and it must fail loudly rather than publish the duplicate. The
section for the version being written is excluded, so regenerating or replacing
the same version stays idempotent. A ``--guard-against`` file that does not
exist fails closed — skipping the guard would defeat the safety net.

Data collection walks ``git log <from>..<to>`` subjects for PR numbers
(``(#1234)`` suffix and ``Merge pull request #N`` subjects), falling back to
``gh pr list --state merged`` when the range yields none. Per-PR metadata
(labels/title/url) comes from ``gh pr view``. When ``gh`` is unavailable or a
lookup fails the PR is included as unlabelled and a warning is printed to
stderr - a notes failure must never crash the release job.

Merge-train deliveries (FAR-3473) land as one batch PR commit while the
reviewed source PRs are closed (not merged) with the ``landed-via-batch``
label. The durable delivery manifest (``merge-train-state:batch_state.json``)
maps each landed batch's batch PR and landing commit to its reviewed source
PRs, so those source PR numbers replace the batch PR number when collecting
changelog entries. Without the manifest the previous behaviour is preserved.

Dependency-free (stdlib only; ``subprocess`` drives ``git`` / ``gh``).

Unit tests: backend/tests/unit/tools/test_generate_changelog.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection, Mapping, Sequence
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

_UNRELEASED_HEADING_RE = re.compile(r"^## \[Unreleased\]")
_SECTION_HEADING_PREFIX = "## ["

# One rendered PR line: "- [#123](url) — title" or "- #123 — title".
_CHANGELOG_PR_LINE_RE = re.compile(r"^-\s+\[?#(?P<number>\d+)\]?")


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


def _gh_available() -> bool:
    rc, _, _ = _run(["gh", "--version"])
    return rc == 0


def _git_range_commits(from_ref: str, to_ref: str) -> list[str]:
    """Return commit SHAs in the range, or empty when git cannot compute it."""
    rc, out, _err = _run(["git", "rev-list", f"{from_ref}..{to_ref}"])
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _delivered_source_numbers(
    delivery: Mapping[str, object],
    commits_in_range: Collection[str],
) -> tuple[int, list[int]] | None:
    """Return ``(batch_pr_number, source_pr_numbers)`` for a landing in range."""
    landing = delivery.get("landing_commit")
    if not isinstance(landing, str) or landing not in commits_in_range:
        return None
    batch_pr = delivery.get("batch_pr_number")
    sources = delivery.get("source_prs")
    if not isinstance(batch_pr, int) or isinstance(batch_pr, bool) or not isinstance(sources, list):
        return None
    numbers = [item["number"] for item in sources if isinstance(item, Mapping) and isinstance(item.get("number"), int) and not isinstance(item.get("number"), bool)]
    if not numbers:
        return None
    return batch_pr, numbers


def manifest_delivered_prs(manifest: object, commits_in_range: Collection[str]) -> dict[int, list[int]]:
    """Map batch PR number -> delivered source PR numbers for landings in range."""
    if not isinstance(manifest, Mapping):
        return {}
    batches = manifest.get("batches")
    if not isinstance(batches, Mapping):
        return {}
    delivery_map: dict[int, list[int]] = {}
    for batch in batches.values():
        if not isinstance(batch, Mapping):
            continue
        delivery = batch.get("delivery")
        if not isinstance(delivery, Mapping):
            continue
        entry = _delivered_source_numbers(delivery, commits_in_range)
        if entry is not None:
            batch_pr, numbers = entry
            delivery_map[batch_pr] = numbers
    return delivery_map


def resolve_delivery_pr_numbers(
    numbers: Sequence[int],
    manifest: object,
    commits_in_range: Collection[str],
) -> list[int]:
    """Replace batch PR numbers with delivered source PRs for landings in range."""
    delivery_map = manifest_delivered_prs(manifest, commits_in_range)
    if not delivery_map:
        return list(numbers)
    resolved: list[int] = []
    seen: set[int] = set()

    def add(number: int) -> None:
        if number not in seen:
            seen.add(number)
            resolved.append(number)

    for number in numbers:
        for candidate in delivery_map.get(number, [number]):
            add(candidate)
    for batch_pr, sources in sorted(delivery_map.items()):
        if batch_pr in numbers:
            continue
        for source in sources:
            add(source)
    return resolved


def _load_delivery_manifest() -> object | None:
    """Best-effort load of the durable batch-state delivery manifest."""
    configured = os.environ.get("BATCH_STATE_PATH", "")
    if configured:
        try:
            parsed_configured: object = json.loads(Path(configured).read_text(encoding="utf-8"))
            return parsed_configured
        except (OSError, json.JSONDecodeError) as exc:
            _warn(f"could not read BATCH_STATE_PATH {configured} ({exc}); trying the state branch")
    rc, out, _err = _run(["git", "show", "refs/remotes/origin/merge-train-state:batch_state.json"])
    if rc == 0:
        try:
            parsed_branch: object = json.loads(out)
            return parsed_branch
        except json.JSONDecodeError:
            _warn("origin/merge-train-state batch_state.json is not valid JSON; ignoring delivery manifest")
            return None
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        rc, slug, _err = _run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"])
        repo = slug.strip() if rc == 0 else ""
    if repo:
        rc, out, _err = _run(
            [
                "gh",
                "api",
                f"repos/{repo}/contents/batch_state.json?ref=merge-train-state",
                "-H",
                "Accept: application/vnd.github.raw",
            ]
        )
        if rc == 0:
            try:
                parsed_api: object = json.loads(out)
                return parsed_api
            except json.JSONDecodeError:
                _warn("gh api batch_state.json is not valid JSON; ignoring delivery manifest")
                return None
    return None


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
        labels.extend(entry["name"] for entry in raw_labels if isinstance(entry, dict) and isinstance(entry.get("name"), str))
    raw_title = data.get("title")
    title = raw_title if isinstance(raw_title, str) else f"#{number}"
    raw_url = data.get("url")
    url = raw_url if isinstance(raw_url, str) else ""
    return PrInfo(number=number, title=title, url=url, labels=tuple(labels))


def collect_prs(from_ref: str, to_ref: str, pr_limit: int) -> list[PrInfo]:
    """Collect PR metadata for the range, degrading gracefully throughout."""
    subjects = _git_log_subjects(from_ref, to_ref)
    numbers = extract_pr_numbers(subjects)
    manifest = _load_delivery_manifest()
    if manifest is not None:
        commits_in_range = _git_range_commits(from_ref, to_ref)
        numbers = resolve_delivery_pr_numbers(numbers, manifest, commits_in_range)
    if not numbers:
        _warn(f"no PR numbers found in git subjects for {from_ref}..{to_ref}; falling back to 'gh pr list --state merged'")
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
    parser.add_argument("--from", dest="from_ref", required=True, metavar="<ref>", help="start ref (exclusive)")
    parser.add_argument("--to", dest="to_ref", default="HEAD", metavar="<ref>", help="end ref (inclusive)")
    parser.add_argument("--version", required=True, metavar="<X.Y.Z>", help="release version being written")
    parser.add_argument("--output", type=Path, metavar="<path>", help="CHANGELOG.md to prepend/replace into")
    parser.add_argument("--summary", default="", metavar="<prose>", help="high-level narrative for the version section")
    parser.add_argument("--body-only", action="store_true", help="print markdown only; do not touch any file")
    parser.add_argument(
        "--guard-against",
        type=Path,
        metavar="<path>",
        help=("existing CHANGELOG.md to check the generated section against for PR numbers already published in an earlier section; refuses to render on any overlap"),
    )
    parser.add_argument(
        "--pr-limit",
        type=int,
        default=200,
        metavar="<n>",
        help="maximum PRs to inspect (also the gh fallback limit)",
    )
    return parser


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
    args = _build_parser().parse_args(argv)
    prs = collect_prs(args.from_ref, args.to_ref, args.pr_limit)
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
            _warn(f"refusing to render {args.version}: the generated section re-lists PR(s) {listed} already published in an earlier CHANGELOG section. The changelog base is probably wrong.")
            raise SystemExit(1)

    sys.stdout.write(section)
    if args.body_only or args.output is None:
        return
    updated = upsert_section(existing, section, args.version)
    with args.output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(updated)


if __name__ == "__main__":
    main()
