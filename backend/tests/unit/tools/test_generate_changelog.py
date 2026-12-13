"""Unit tests for scripts/generate_changelog.py (FAR-1155).

Covers the pure classification / rendering / CHANGELOG section-insert logic
with fixture data only — no network, no ``gh``. The base-resolution and
duplication-guard tests use a temporary local git repository (never the
network). The data-collection layer is exercised indirectly through the pure
functions it feeds.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import date
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "generate_changelog.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_changelog.py)")

_loader = SourceFileLoader("generate_changelog", str(script_path))
mod = module_from_spec(spec_from_loader("generate_changelog", _loader))
# Register before exec: @dataclass resolves string annotations via
# sys.modules[cls.__module__].__dict__, and crashes with AttributeError if
# the module is not yet in sys.modules.
sys.modules["generate_changelog"] = mod
_loader.exec_module(mod)

_WHEN = date(2026, 9, 22)


def _pr(number: int, *labels: str, title: str | None = None) -> object:
    return mod.PrInfo(
        number=number,
        title=title if title is not None else f"Change {number}",
        url=f"https://example.test/pull/{number}",
        labels=tuple(labels),
    )


def _fixture_prs() -> list[object]:
    """4 listed PRs (1 breaking, 2 features, 1 fix) + 5 other (1 none, 4 unlabelled)."""
    return [
        _pr(101, "changelog: breaking", title="Drop the legacy API"),
        _pr(102, "changelog: feature", title="Add pipeline templates"),
        _pr(103, "changelog: feature", title="Add output diff view"),
        _pr(104, "changelog: fix", title="Fix trigger retry loop"),
        _pr(105, "changelog: none", title="Internal rename"),
        _pr(106, title="Unlabelled refactor"),
        _pr(107, title="Unlabelled docs"),
        _pr(108, title="Unlabelled test"),
        _pr(109, title="Unlabelled infra"),
    ]


# ---------------------------------------------------------------------------
# extract_pr_numbers
# ---------------------------------------------------------------------------


def test_extract_pr_numbers_from_squash_suffix_and_merge_subjects() -> None:
    subjects = [
        "feat: shiny thing (#123)",
        "fix: quiet thing (#456)",
        "no PR reference here",
        "Merge pull request #789 from owner/branch",
    ]
    assert mod.extract_pr_numbers(subjects) == [123, 456, 789]


def test_extract_pr_numbers_dedupes_preserving_order() -> None:
    subjects = ["first (#2)", "again (#2)", "third (#1)"]
    assert mod.extract_pr_numbers(subjects) == [2, 1]


def test_extract_pr_numbers_requires_suffix_at_end_of_subject() -> None:
    # "(#12) mention mid-subject is not a squash-merge PR suffix."
    subjects = ["chore: mentions (#12) but continues", "clean subject (#34)"]
    assert mod.extract_pr_numbers(subjects) == [34]


# ---------------------------------------------------------------------------
# classify_prs
# ---------------------------------------------------------------------------


def test_classify_groups_by_label_in_section_order() -> None:
    groups, other_count = mod.classify_prs(_fixture_prs())
    assert [pr.number for pr in groups["Breaking Changes"]] == [101]
    assert [pr.number for pr in groups["Features"]] == [102, 103]
    assert [pr.number for pr in groups["Fixes"]] == [104]
    assert other_count == 5


def test_classify_none_label_is_excluded_from_every_section() -> None:
    groups, other_count = mod.classify_prs([_pr(1, "changelog: none"), _pr(2, "changelog: fix")])
    listed = [pr.number for entries in groups.values() for pr in entries]
    assert listed == [2]
    assert other_count == 1


def test_classify_section_label_wins_over_none_and_breaking_wins_over_feature() -> None:
    groups, _ = mod.classify_prs(
        [
            _pr(10, "changelog: none", "changelog: feature"),
            _pr(11, "changelog: feature", "changelog: breaking"),
        ],
    )
    assert [pr.number for pr in groups["Breaking Changes"]] == [11]
    assert [pr.number for pr in groups["Features"]] == [10]


def test_other_count_excludes_prs_already_listed_in_a_section() -> None:
    """The 'Other' line counts ONLY unlisted PRs; listed ones are never double-counted."""
    prs = _fixture_prs()
    groups, other_count = mod.classify_prs(prs)
    listed_total = sum(len(entries) for entries in groups.values())
    assert listed_total == 4
    assert other_count == 5
    assert listed_total + other_count == len(prs)

    markdown = mod.render_release_section("1.0.0", groups, other_count, "", _WHEN)
    assert "_Plus 5 internal changes and fixes._" in markdown
    assert "_Plus 9" not in markdown


# ---------------------------------------------------------------------------
# render_release_section
# ---------------------------------------------------------------------------


def test_render_orders_sections_breaking_then_features_then_fixes() -> None:
    groups, other_count = mod.classify_prs(_fixture_prs())
    markdown = mod.render_release_section("1.0.0", groups, other_count, "", _WHEN)
    idx_breaking = markdown.index("### Breaking Changes")
    idx_features = markdown.index("### Features")
    idx_fixes = markdown.index("### Fixes")
    assert idx_breaking < idx_features < idx_fixes


def test_render_places_summary_between_heading_and_first_section() -> None:
    groups, other_count = mod.classify_prs(_fixture_prs())
    markdown = mod.render_release_section(
        "1.2.3",
        groups,
        other_count,
        "A high-level narrative for release readers.",
        _WHEN,
    )
    assert markdown.startswith(
        "## [1.2.3] — 2026-09-22\n\nA high-level narrative for release readers.\n\n### Breaking Changes",
    )


def test_render_lists_only_labelled_prs_with_links() -> None:
    groups, other_count = mod.classify_prs(_fixture_prs())
    markdown = mod.render_release_section("1.0.0", groups, other_count, "", _WHEN)
    assert "- [#102](https://example.test/pull/102) — Add pipeline templates" in markdown
    assert "- [#101](https://example.test/pull/101) — Drop the legacy API" in markdown
    assert "Internal rename" not in markdown
    assert "Unlabelled refactor" not in markdown


def test_render_omits_empty_sections_and_other_line_when_nothing_to_report() -> None:
    groups = {name: [] for name in mod.SECTION_ORDER}
    markdown = mod.render_release_section("9.9.9", groups, 0, "", _WHEN)
    assert markdown == "## [9.9.9] — 2026-09-22\n"
    assert "### " not in markdown
    assert "Plus" not in markdown


# ---------------------------------------------------------------------------
# upsert_section (--output insert / prepend / replace idempotency)
# ---------------------------------------------------------------------------

_HEADER = "# Changelog\n\nIntro prose stays put.\n"
_UNRELEASED = "## [Unreleased]\n\n### Added\n\n- unreleased entry\n"
_OLD_RELEASE = "## [0.1.0] — 2026-01-01\n\n- old entry\n"


def test_upsert_prepends_below_header_and_unreleased_keeping_existing_content() -> None:
    doc = _HEADER + "\n" + _UNRELEASED + "\n" + _OLD_RELEASE
    section = "## [0.2.0] — 2026-09-22\n\n- new entry\n"
    out = mod.upsert_section(doc, section, "0.2.0")
    assert out.index("## [Unreleased]") < out.index("## [0.2.0]") < out.index("## [0.1.0]")
    assert "Intro prose stays put." in out
    assert "- unreleased entry" in out
    assert "- old entry" in out
    assert out.count("## [0.2.0]") == 1


def test_upsert_appends_to_header_only_doc_when_no_sections_exist() -> None:
    section = "## [0.1.0] — 2026-01-01\n\n- first ever entry\n"
    out = mod.upsert_section(_HEADER, section, "0.1.0")
    assert out.startswith("# Changelog")
    assert "## [0.1.0] — 2026-01-01" in out
    assert "- first ever entry" in out


def test_upsert_replaces_existing_version_section_just_that_section() -> None:
    doc = _HEADER + "\n" + _UNRELEASED + "\n" + "## [0.2.0] — 2026-09-22\n\n- first render\n\n" + _OLD_RELEASE
    replacement = "## [0.2.0] — 2026-09-23\n\n- second render\n"
    out = mod.upsert_section(doc, replacement, "0.2.0")
    assert "- second render" in out
    assert "- first render" not in out
    assert out.count("## [0.2.0]") == 1
    assert "- old entry" in out
    assert "- unreleased entry" in out


def test_upsert_is_idempotent_running_twice_does_not_duplicate() -> None:
    doc = _HEADER + "\n" + _UNRELEASED + "\n" + _OLD_RELEASE
    section = "## [0.2.0] — 2026-09-22\n\n- new entry\n"
    once = mod.upsert_section(doc, section, "0.2.0")
    twice = mod.upsert_section(once, section, "0.2.0")
    assert twice == once
    assert once.count("## [0.2.0]") == 1
    assert once.count("- new entry") == 1


def test_upsert_treats_version_prefix_as_distinct_sections() -> None:
    """0.1 must not match an existing 0.1.0 heading (or vice versa)."""
    doc = _HEADER + "\n" + "## [0.1.0] — 2026-01-01\n\n- old entry\n"
    section = "## [0.1] — 2026-02-01\n\n- different version\n"
    out = mod.upsert_section(doc, section, "0.1")
    assert out.count("## [0.1] —") == 1
    assert "## [0.1.0]" in out
    assert "- old entry" in out


# ---------------------------------------------------------------------------
# FAR-3276: the changelog base is the previous GA release, resolved by VERSION
# ORDER (a GA tag points at a release-metadata commit that is not an ancestor
# of main, so `git describe` ancestry skips it), plus the duplication guard.
# ---------------------------------------------------------------------------

_PRIOR_CHANGELOG = "# Changelog\n\n## [0.4.9] — 2026-12-11\n\n### Features\n- [#4125](https://example.test/pull/4125) — feat: already published\n\n## [0.4.8] — 2026-12-10\n\n- #4120 — fix: also published\n"


def _git(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    if git is None:  # pragma: no cover - git is a hard dependency of this suite
        raise RuntimeError("git is not on PATH")
    result = subprocess.run(  # noqa: S603 - the resolved git binary with a fixed argv
        [git, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-b", "main")
    return path


def _commit(repo: Path, subject: str) -> str:
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "commit",
        "--allow-empty",
        "-m",
        subject,
    )
    return _git(repo, "rev-parse", "HEAD")


def _build_ga_history(tmp_path: Path) -> dict[str, str]:
    """Reproduce the 0.4.10 promote history.

    A..E are on main. v0.4.7 is tagged on a metadata commit that IS an ancestor
    of main, while v0.4.8 and v0.4.9 are tagged on metadata commits whose
    parents are the main commits B and C - so neither tag commit is an ancestor
    of E, exactly like the real GA tags.
    """
    repo = _init_repo(tmp_path / "repo")
    shas: dict[str, str] = {}
    shas["A"] = _commit(repo, "feat: A (#100)")
    shas["M7"] = _commit(repo, "changelog: v0.4.7")
    _git(repo, "tag", "v0.4.7")
    shas["B"] = _commit(repo, "feat: B (#101)")
    shas["C"] = _commit(repo, "fix: C (#102)")
    shas["D"] = _commit(repo, "fix: D (#103)")
    shas["E"] = _commit(repo, "feat: E (#104)")
    for version, parent in (("v0.4.8", "B"), ("v0.4.9", "C")):
        _git(repo, "checkout", "-B", f"metadata-{version}", shas[parent])
        _commit(repo, f"changelog: {version}")
        _git(repo, "tag", version)
    _git(repo, "checkout", "main")
    return shas


def test_select_previous_ga_tag_picks_the_highest_ga_strictly_below_the_target() -> None:
    tags = [
        "v0.4.7",
        "v0.4.8",
        "v0.4.9",
        "v0.4.10",
        "v0.4.10-rc1",
        "v0.4.11",
        "ci-verify-abcdef-4242",
        "validated/v0.4.9-rc2",
    ]

    assert mod.select_previous_ga_tag(tags, "0.4.10") == "v0.4.9"
    assert mod.select_previous_ga_tag(tags, "v0.4.10") == "v0.4.9"
    assert mod.select_previous_ga_tag(tags, "0.4.12") == "v0.4.11"
    # Nothing below the first ever release.
    assert mod.select_previous_ga_tag(tags, "0.4.0") is None


def test_select_previous_ga_tag_ignores_rc_and_helper_tags_even_when_newer() -> None:
    tags = ["v0.4.9-rc3", "ci-verify-deadbeef-1", "validated/v0.4.9-rc3", "v0.4.8"]

    assert mod.select_previous_ga_tag(tags, "0.4.10") == "v0.4.8"


def test_resolve_previous_ga_base_uses_the_previous_ga_tag_not_git_describe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shas = _build_ga_history(tmp_path)
    monkeypatch.chdir(tmp_path / "repo")

    # The defect: ancestry-based resolution can only reach v0.4.7, so the range
    # re-lists the pull requests already published in 0.4.8 and 0.4.9.
    git = shutil.which("git")
    assert git is not None
    described = subprocess.run(  # noqa: S603 - the exact pre-fix resolution command, resolved git binary
        [
            git,
            "describe",
            "--tags",
            "--match",
            "v*",
            "--exclude",
            "v*-rc*",
            "--abbrev=0",
            f"{shas['E']}^",
        ],
        cwd=tmp_path / "repo",
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert described.stdout.strip() == "v0.4.7"
    broken_range = mod.extract_pr_numbers(mod._git_log_subjects("v0.4.7", shas["E"]))
    assert sorted(broken_range) == [101, 102, 103, 104]

    base = mod.resolve_previous_ga_base("0.4.10", shas["E"])

    assert base == shas["C"]
    fixed_range = mod.extract_pr_numbers(mod._git_log_subjects(base, shas["E"]))
    assert sorted(fixed_range) == [103, 104]


def test_resolve_previous_ga_base_uses_the_root_commit_for_the_first_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    root = _commit(repo, "feat: first (#1)")
    tip = _commit(repo, "feat: second (#2)")
    _git(repo, "tag", "v1.0.0-rc1")
    _git(repo, "tag", "v1.0.0")
    monkeypatch.chdir(repo)

    # v1.0.0 is the target itself, never a previous release.
    assert mod.resolve_previous_ga_base("1.0.0", tip) == root


def test_resolve_previous_ga_base_refuses_a_tag_with_no_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "feat: first (#1)")
    _git(repo, "tag", "v0.1.0")
    tip = _commit(repo, "feat: second (#2)")
    monkeypatch.chdir(repo)

    with pytest.raises(mod.ChangelogBaseError, match="has no parent"):
        mod.resolve_previous_ga_base("0.1.1", tip)


def test_resolve_previous_ga_base_refuses_an_unreachable_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "feat: root (#1)")
    tip = _commit(repo, "feat: main tip (#2)")
    _git(repo, "checkout", "--orphan", "side")
    _commit(repo, "feat: side (#99)")
    _commit(repo, "changelog: v0.4.9")
    _git(repo, "tag", "v0.4.9")
    _git(repo, "checkout", "main")
    monkeypatch.chdir(repo)

    with pytest.raises(mod.ChangelogBaseError, match="not reachable"):
        mod.resolve_previous_ga_base("0.4.10", tip)


def test_find_duplicate_pr_numbers_flags_a_pr_from_an_earlier_section() -> None:
    groups, other_count = mod.classify_prs([_pr(4125, "changelog: feature"), _pr(5000, "changelog: fix")])
    section = mod.render_release_section("0.4.10", groups, other_count, "", _WHEN)

    assert mod.find_duplicate_pr_numbers(section, _PRIOR_CHANGELOG, "0.4.10") == [4125]


def test_find_duplicate_pr_numbers_excludes_the_same_version_section() -> None:
    doc = _PRIOR_CHANGELOG + "\n## [0.4.10] — 2026-12-12\n\n- [#5000](https://example.test/pull/5000) — prior render\n"
    groups, other_count = mod.classify_prs([_pr(5000, "changelog: feature")])
    section = mod.render_release_section("0.4.10", groups, other_count, "", _WHEN)

    assert not mod.find_duplicate_pr_numbers(section, doc, "0.4.10")


def test_main_refuses_to_write_a_section_that_duplicates_a_published_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(_PRIOR_CHANGELOG, encoding="utf-8")
    monkeypatch.setattr(mod, "collect_prs", lambda *args, **kwargs: [_pr(4125, "changelog: feature")])

    with pytest.raises(SystemExit) as excinfo:
        mod.main(["--from", "v0.4.9", "--to", "HEAD", "--version", "0.4.10", "--output", str(changelog)])

    assert excinfo.value.code == 1
    assert changelog.read_text(encoding="utf-8") == _PRIOR_CHANGELOG


def test_main_body_only_guard_against_refuses_a_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guard = tmp_path / "CHANGELOG.md"
    guard.write_text(_PRIOR_CHANGELOG, encoding="utf-8")
    monkeypatch.setattr(mod, "collect_prs", lambda *args, **kwargs: [_pr(4120, "changelog: fix")])

    with pytest.raises(SystemExit) as excinfo:
        mod.main(
            [
                "--from",
                "v0.4.9",
                "--to",
                "HEAD",
                "--version",
                "0.4.10",
                "--body-only",
                "--guard-against",
                str(guard),
            ]
        )

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "#4120" in captured.err
    assert not captured.out


def test_main_refuses_a_missing_guard_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mod, "collect_prs", lambda *args, **kwargs: [_pr(5000, "changelog: fix")])

    with pytest.raises(SystemExit) as excinfo:
        mod.main(
            [
                "--from",
                "v0.4.9",
                "--to",
                "HEAD",
                "--version",
                "0.4.10",
                "--body-only",
                "--guard-against",
                str(tmp_path / "missing.md"),
            ]
        )

    assert excinfo.value.code == 1


def test_main_replaces_the_same_version_section_without_a_duplicate_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    doc = _PRIOR_CHANGELOG + "\n## [0.4.10] — 2026-12-12\n\n- [#5000](https://example.test/pull/5000) — old render\n"
    changelog.write_text(doc, encoding="utf-8")
    monkeypatch.setattr(
        mod,
        "collect_prs",
        lambda *args, **kwargs: [_pr(5000, "changelog: feature", title="new render")],
    )

    mod.main(["--from", "v0.4.9", "--to", "HEAD", "--version", "0.4.10", "--output", str(changelog)])

    updated = changelog.read_text(encoding="utf-8")
    assert updated.count("## [0.4.10]") == 1
    assert "new render" in updated
    assert "old render" not in updated


def test_print_base_requires_from_previous() -> None:
    with pytest.raises(SystemExit) as excinfo:
        mod.main(["--from", "v0.4.9", "--print-base"])

    # argparse usage error, not a generation run.
    assert excinfo.value.code == 2
