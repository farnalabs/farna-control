"""Unit tests for .github/scripts/merge_train_coverage_culprits.py.

The pure function decides which admitted PRs a changed-lines coverage failure
implicates, so the merge train can hold only the culprit(s) and re-admit the
rest (FAR-2949). One case per required outcome: a single culprit, two culprits,
no match (the whole-batch fallback), a ``backend/`` prefix mismatch, and a
branch-kind uncovered line.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest


def _load(script_name: str):
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    module = module_from_spec(spec_from_loader(module_name, loader))
    loader.exec_module(module)
    return module


culprits = _load("merge_train_coverage_culprits.py")


def _uncovered(file: str, line: int, kind: str = "line") -> dict[str, object]:
    return {"file": file, "line": line, "kind": kind}


def test_single_culprit_is_held() -> None:
    """A PR whose added range holds the uncovered line is the only culprit."""
    result = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 10)],
        {
            101: {"src/farna/x.py": [[8, 12]]},
            102: {"src/farna/other.py": [[1, 4]]},
        },
    )
    assert result["matched"] is True
    assert list(result["culprits"]) == ["101"]
    assert result["culprits"]["101"] == [_uncovered("src/farna/x.py", 10)]
    assert result["innocent"] == ["102"]


def test_two_culprits_are_both_held() -> None:
    """Two PRs that each add an uncovered line are both culprits."""
    result = culprits.find_culprits(
        [_uncovered("src/farna/a.py", 3), _uncovered("src/farna/b.py", 7)],
        {
            201: {"src/farna/a.py": [[1, 3]]},
            202: {"src/farna/b.py": [[7, 9]]},
            203: {"src/farna/c.py": [[1, 2]]},
        },
    )
    assert result["matched"] is True
    assert sorted(result["culprits"]) == ["201", "202"]
    assert result["innocent"] == ["203"]


def test_no_match_falls_back_to_the_whole_batch() -> None:
    """When no uncovered line sits in any added range, the caller must hold the batch.

    The line is outside every added range (or on a file no PR touched), so the
    result carries no culprit and ``matched`` is False - the signal the workflow
    uses to fall back to the existing whole-batch behaviour.
    """
    result = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 99)],
        {
            301: {"src/farna/x.py": [[1, 10]]},
            302: {"src/farna/other.py": [[1, 10]]},
        },
    )
    assert result["matched"] is False
    assert not result["culprits"]
    assert result["innocent"] == ["301", "302"]


def test_backend_prefix_mismatch_still_matches() -> None:
    """The artifact may say ``src/x.py`` while the PR diff says ``backend/src/x.py``."""
    result = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 4)],
        {401: {"backend/src/farna/x.py": [[4, 4]]}},
    )
    assert result["matched"] is True
    assert list(result["culprits"]) == ["401"]


def test_branch_kind_uncovered_line_is_matched() -> None:
    """A branch-kind uncovered line is matched exactly like a line-kind one."""
    result = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 6, kind="branch")],
        {501: {"src/farna/x.py": [[6, 6]]}},
    )
    assert result["matched"] is True
    assert result["culprits"]["501"] == [_uncovered("src/farna/x.py", 6, kind="branch")]


def test_parse_added_ranges_walks_the_hunk_body() -> None:
    """Only lines the diff adds are recorded; context, deletions and the
    ``\\ No newline`` marker are not."""
    patch = "@@ -1,3 +1,4 @@\n context 1\n context 2\n+added 3\n context 4\n@@ -10,2 +11,1 @@\n-removed\n+kept\n\\ No newline at end of file\n"
    assert culprits.parse_added_ranges(patch) == [(3, 3), (11, 11)]


def test_context_line_in_a_hunk_does_not_implicate_the_pr() -> None:
    """Regression: an uncovered CONTEXT line must not be attributed to the PR.

    The hunk adds only line 3 and has context at lines 1, 2 and 4. The old
    header-span parser returned ``(1, 4)``, so an uncovered line at 1, 2 or 4
    wrongly held the PR that owns the hunk.
    """
    patch = "@@ -1,3 +1,4 @@\n context 1\n context 2\n+added 3\n context 4\n"
    assert culprits.parse_added_ranges(patch) == [(3, 3)]
    result = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 4)],
        {801: {"backend/src/farna/x.py": culprits.parse_added_ranges(patch)}},
    )
    assert result["matched"] is False
    assert result["innocent"] == ["801"]
    context_hit = culprits.find_culprits(
        [_uncovered("src/farna/x.py", 3)],
        {801: {"backend/src/farna/x.py": culprits.parse_added_ranges(patch)}},
    )
    assert context_hit["matched"] is True
    assert list(context_hit["culprits"]) == ["801"]


def test_added_ranges_from_files_skips_missing_patch() -> None:
    """A files entry without a patch contributes no range."""
    files = [
        {"filename": "backend/src/farna/x.py", "patch": "@@ -1 +1,2 @@\n a\n+b\n"},
        {"filename": "backend/src/farna/binary.png"},
    ]
    assert culprits.added_ranges_from_files(files) == {"src/farna/x.py": [(2, 2)]}


def test_pair_input_is_accepted() -> None:
    """An ``(file, line)`` pair is accepted alongside the dict shape."""
    result = culprits.find_culprits(
        [("src/farna/x.py", 2)],
        {601: {"src/farna/x.py": [[1, 2]]}},
    )
    assert result["matched"] is True
    assert result["culprits"]["601"] == [_uncovered("src/farna/x.py", 2)]


@pytest.mark.parametrize("payload", [[], ["not-a-dict"], [{"line": 1}], [{"file": "x.py"}]])
def test_unparseable_entries_are_ignored(payload: list[object]) -> None:
    """Entries without a usable file and line are skipped, never crash."""
    result = culprits.find_culprits(payload, {701: {"src/farna/x.py": [[1, 5]]}})
    assert result["matched"] is False
