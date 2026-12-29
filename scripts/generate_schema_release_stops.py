#!/usr/bin/env python3
"""Generate the released-version upgrade-stop record (FAR-3154).

For every consecutive pair of published ``bundle-vX.Y.Z`` release tags, this
script runs the migration gate core (:mod:`farna.migration_gate`) over the
migration files that pair *adds*. A migration the gate rejects for a genuine
non-additive reason is recorded against the release that introduced it.

The annotation-only false-positive class is deliberately excluded: an
unannotated raw ``op.execute`` with no contraction token and no non-concurrent
``CREATE INDEX`` on an existing table is additive DDL/DML the gate cannot
classify (for example the role-guarded ``GRANT`` blocks in 0373 and 0374), so it
does not make a release an upgrade stop. A raw SQL statement that *does* contain
a contraction token (a ``DO`` block with ``RENAME``, a ``DROP TABLE``, ...) is
always genuine and recorded; a non-concurrent index build on an existing table
is also recorded unless the migration's revision carries a declared acceptance.

The classification and the release-pair resolution are imported from the
shipped package, not re-implemented here: the incremental gate CLI, this
generator and the upgrade preflight share one implementation. Tags are resolved
from git, never from a hard-coded list. The script needs a clone with the
``bundle-vX.Y.Z`` tags (``git fetch --tags``) and the backend environment (the
gate imports Alembic and SQLAlchemy); it never uses the network itself.

Usage::

    python scripts/generate_schema_release_stops.py            # check
    python scripts/generate_schema_release_stops.py --write    # regenerate
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
RECORD_PATH = BACKEND_SRC / "farna" / "schema_release" / "record.py"
DOCS_PATH = REPO_ROOT / "docs" / "upgrade-process.md"
DOCS_BEGIN = "<!-- schema-release-stops:begin -->"
DOCS_END = "<!-- schema-release-stops:end -->"

# Import the record data model with the same module identity the committed
# record uses, so generated entries compare equal to the committed dataclass.
sys.path.insert(0, str(BACKEND_SRC))
from farna import migration_gate
from farna.migration_gate import StopImpact
from farna.schema_release.model import ReleaseStop

GATE = migration_gate


def _impact_for_file(head: str, relative_path: str) -> StopImpact | None:
    """Classify one migration added by a release pair; ``None`` means additive."""
    with tempfile.TemporaryDirectory(prefix="schema-release-stops-") as tmp:
        staged = GATE.materialise_from_ref(head, relative_path, Path(tmp) / Path(relative_path).name)
        return GATE.classify_stop(staged)


def release_tags() -> list[str]:
    """Every published ``bundle-vX.Y.Z`` tag, oldest first (from the package core)."""
    return GATE.release_tags()


def release_versions() -> tuple[str, ...]:
    """The tagged release versions in order, without the ``bundle-v`` prefix."""
    return GATE.release_versions()


def _version(tag: str) -> str:
    return tag[len("bundle-v") :]


def _tag_key(tag: str) -> tuple[int, int, int]:
    match = GATE._BUNDLE_TAG_RE.match(tag)
    if match is None:
        raise SystemExit(f"not a published release tag: {tag}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def build_stops() -> tuple[ReleaseStop, ...]:
    """Rebuild the stop entries from the git release pairs."""
    tags = release_tags()
    stops: list[ReleaseStop] = []
    for base, head in itertools.pairwise(tags):
        release = _version(head)
        minimum_upgrade_from = _version(base)
        for relative_path in GATE.added_migration_files(base, head):
            impact = _impact_for_file(head, relative_path)
            if impact is None:
                continue
            stops.append(
                ReleaseStop(
                    version=release,
                    migration=Path(relative_path).stem,
                    path=relative_path,
                    kind=impact.kind,
                    summary=impact.summary,
                    minimum_upgrade_from=minimum_upgrade_from,
                )
            )
    return tuple(sorted(stops, key=lambda stop: (_tag_key("bundle-v" + stop.version), stop.migration)))


def migration_files_at(ref: str) -> list[str]:
    """Repo-relative migration paths present at *ref*, sorted.

    Seeds the total revision→release map: files already present at the earliest
    release are not "added" by any later pair, so they must still map to a
    release. Lives here (not in the shipped gate core) because only this
    generator needs it.
    """
    argv = ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", ref, "--", GATE.MIGRATIONS_DIR]
    result = subprocess.run(argv, capture_output=True, text=True, check=False)  # NOSONAR S8705 - fixed argv, git resolved from PATH
    if result.returncode != 0:
        raise SystemExit(f"git ls-tree {ref} failed: {result.stderr.strip()}")
    return sorted(line for line in result.stdout.splitlines() if line.endswith(".py"))


def build_revision_releases() -> tuple[tuple[str, str], ...]:
    """Map every revision on the tagged chain to the release that first carried it.

    The upgrade-stop record lists only the migrations that make a release a
    stop, so a database revision that is not a stop cannot be mapped to a
    release from :data:`RELEASE_STOPS` alone. This map is total for
    the tagged chain: every migration present at a published release is mapped
    to the release that introduced it (or, for files already present at the
    earliest tag, to that tag). A revision only on an untagged branch is
    deliberately absent, so a reader reports "unknown" instead of guessing.
    """
    tags = release_tags()
    mapping: dict[str, str] = {}
    for relative_path in migration_files_at(tags[0]):
        mapping.setdefault(Path(relative_path).stem, _version(tags[0]))
    for base, head in itertools.pairwise(tags):
        release = _version(head)
        for relative_path in GATE.added_migration_files(base, head):
            mapping.setdefault(Path(relative_path).stem, release)
    return tuple(sorted(mapping.items()))


def _identifier_slug(text: str) -> str:
    """A stable, valid Python-identifier fragment for a literal's constant name."""
    slug = re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_").upper()
    return slug[:48].rstrip("_") or "VALUE"


def _shared_kind_constants(stops: tuple[ReleaseStop, ...]) -> dict[str, str]:
    """Constants for ``kind``/``summary`` literals repeated across stops.

    SonarCloud S1192 flags a string literal used three or more times. A generated
    record repeats a composite kind (and its summary) whenever several releases
    carry the same shape of non-additive migration, so each repeated kind/summary
    is emitted once as a module constant and referenced from its entries.
    """
    counts = Counter(stop.kind for stop in stops)
    summaries: dict[str, set[str]] = {}
    for stop in stops:
        summaries.setdefault(stop.kind, set()).add(stop.summary)
    repeated = [kind for kind, count in counts.items() if count > 1 and len(summaries[kind]) == 1]
    names: dict[str, str] = {}
    used: set[str] = set()
    for kind in repeated:
        base = f"KIND_{_identifier_slug(kind)}"
        name, suffix = base, 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        names[kind] = name
    return names


def render_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...], revision_releases: tuple[tuple[str, str], ...]) -> str:
    """Render the generated ``record.py`` module."""
    constant_names = _shared_kind_constants(stops)
    summaries: dict[str, str] = {}
    for stop in stops:
        summaries.setdefault(stop.kind, stop.summary)

    lines = [
        '"""Released-version upgrade-stop record (FAR-3154).',
        "",
        "GENERATED by scripts/generate_schema_release_stops.py from the published",
        "bundle-vX.Y.Z git tags and the migration gate. Do not edit by hand: run",
        "`python scripts/generate_schema_release_stops.py --write` instead.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from farna.schema_release.model import ReleaseStop",
        "",
        "RELEASE_VERSIONS: tuple[str, ...] = (",
    ]
    lines.extend(f"    {json.dumps(version)}," for version in versions)
    lines.extend(
        [
            ")",
            "",
            "#: Every revision on the tagged chain mapped to the release that first",
            "#: carried it. Total for the published chain, so a database",
            "#: revision maps to a release even when it is not an upgrade stop. A",
            "#: revision that exists only on an untagged branch is deliberately",
            "#: absent: a reader reports unknown rather than guessing.",
            "REVISION_RELEASES: tuple[tuple[str, str], ...] = (",
        ]
    )
    lines.extend(f"    ({json.dumps(revision)}, {json.dumps(release)})," for revision, release in revision_releases)
    lines.extend([")", ""])
    for kind, name in constant_names.items():
        lines.append(f"{name}: str = {json.dumps(kind)}")
        lines.append(f"{name}_SUMMARY: str = {json.dumps(summaries[kind])}")
    if constant_names:
        lines.append("")
    lines.extend(
        [
            "RELEASE_STOPS: tuple[ReleaseStop, ...] = (",
        ]
    )
    for stop in stops:
        const_name = constant_names.get(stop.kind)
        kind_expr = const_name if const_name is not None else json.dumps(stop.kind)
        summary_expr = f"{const_name}_SUMMARY" if const_name is not None else json.dumps(stop.summary)
        lines.extend(
            [
                "    ReleaseStop(",
                f"        version={json.dumps(stop.version)},",
                f"        migration={json.dumps(stop.migration)},",
                f"        path={json.dumps(stop.path)},",
                f"        kind={kind_expr},",
                f"        summary={summary_expr},",
                f"        minimum_upgrade_from={json.dumps(stop.minimum_upgrade_from)},",
                "    ),",
            ]
        )
    lines.extend([")", ""])
    return "\n".join(lines)


def render_docs_block(stops: tuple[ReleaseStop, ...]) -> str:
    """Render the documentation table between its machine-checked markers."""
    lines = [
        DOCS_BEGIN,
        "| Target release | Migration | Kind | Minimum upgrade from |",
        "|---|---|---|---|",
    ]
    lines.extend(f"| v{stop.version} | `{stop.migration}` | {stop.kind} | v{stop.minimum_upgrade_from} |" for stop in stops)
    lines.append(DOCS_END)
    return "\n".join(lines)


def _replace_docs_block(text: str, block: str) -> str:
    start = text.index(DOCS_BEGIN)
    end = text.index(DOCS_END) + len(DOCS_END)
    return text[:start] + block + text[end:]


def check_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...], revision_releases: tuple[tuple[str, str], ...]) -> list[str]:
    problems: list[str] = []
    expected = render_record(versions, stops, revision_releases)
    actual = RECORD_PATH.read_text(encoding="utf-8")
    if actual != expected:
        problems.append(f"{RECORD_PATH.relative_to(REPO_ROOT)} is stale; run --write")
    docs = DOCS_PATH.read_text(encoding="utf-8")
    if DOCS_BEGIN not in docs or DOCS_END not in docs:
        problems.append(f"{DOCS_PATH.relative_to(REPO_ROOT)} has no {DOCS_BEGIN} block; run --write")
    elif render_docs_block(stops) not in docs:
        problems.append(f"{DOCS_PATH.relative_to(REPO_ROOT)} upgrade-stop table is stale; run --write")
    return problems


def write_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...], revision_releases: tuple[tuple[str, str], ...]) -> None:
    RECORD_PATH.write_text(render_record(versions, stops, revision_releases), encoding="utf-8")
    docs = DOCS_PATH.read_text(encoding="utf-8")
    DOCS_PATH.write_text(_replace_docs_block(docs, render_docs_block(stops)), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild or check the released-version upgrade-stop record.")
    parser.add_argument("--write", action="store_true", help="regenerate record.py and the docs table")
    args = parser.parse_args(argv)

    versions = release_versions()
    stops = build_stops()
    revision_releases = build_revision_releases()
    if args.write:
        write_record(versions, stops, revision_releases)
        print(f"wrote {RECORD_PATH.relative_to(REPO_ROOT)} ({len(stops)} stop migration(s), {len(revision_releases)} revision(s) mapped)")
        print(f"updated the upgrade-stop table in {DOCS_PATH.relative_to(REPO_ROOT)}")
        return 0

    problems = check_record(versions, stops, revision_releases)
    if problems:
        print("schema-release-stops: record is stale", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"schema-release-stops: up to date ({len(stops)} stop migration(s) across {len(versions)} releases; {len(revision_releases)} revision(s) mapped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
