"""Unit tests for .github/scripts/merge_train_attribute.py (FAR-2915).

The helper decides which admitted PRs a composed merge-train validation failure
can be blamed on. These tests pin the four recognised failure shapes, the
``backend/`` path normalisation, the "nothing attributable" case (the workflow
must fall back to the safe whole-batch behaviour) and the CLI contract.
"""

from __future__ import annotations

import json
import subprocess
import sys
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
    # dataclasses resolves type annotations through sys.modules; register the
    # module before executing it or the @dataclass decorator raises.
    sys.modules[module_name] = module
    loader.exec_module(module)
    return module


attribute = _load("merge_train_attribute.py")

LIBRARY_PR = 3707
README_PR = 3704
PR_FILES = {
    LIBRARY_PR: ["backend/src/farna/api/routes/library.py", "backend/src/farna/api/routes/__init__.py"],
    README_PR: ["README.md"],
}


def test_mypy_file_line_error_attributes_only_the_owning_pr() -> None:
    """The real 2026 FAR-2915 incident log line."""
    log = 'merge-train\tRun mypy\t2026-11-29T08:00:00.0000000Z backend/src/farna/api/routes/library.py:3642: error: Name "_require_library_collection_flag" is not defined  [name-defined]\n'
    result = attribute.attribute_failure(log, PR_FILES)

    assert result.attributed_prs == (LIBRARY_PR,)
    assert result.attributed is True
    assert result.mode == "attributed"
    assert "file-line-error" in result.shapes
    assert result.matched[LIBRARY_PR] == ("src/farna/api/routes/library.py",)


def test_pytest_node_id_attributes_the_owning_pr() -> None:
    log = "FAILED backend/src/farna/api/routes/library.py::TestLibrary::test_collections - AssertionError\n"
    result = attribute.attribute_failure(log, PR_FILES)

    assert result.attributed_prs == (LIBRARY_PR,)
    assert "pytest-node-id" in result.shapes
    assert result.mode == "attributed"


def test_python_traceback_file_line_attributes_the_owning_pr() -> None:
    log = '  File "/home/runner/work/farna-control/farna-control/backend/src/farna/api/routes/library.py", line 3642, in list_collections\n'
    result = attribute.attribute_failure(log, PR_FILES)

    assert result.attributed_prs == (LIBRARY_PR,)
    assert "python-traceback" in result.shapes
    assert result.mode == "attributed"


def test_file_line_col_shape_attributes_the_owning_pr() -> None:
    log = "backend/src/farna/api/routes/library.py:12:5: F401 imported but unused\n"
    result = attribute.attribute_failure(log, PR_FILES)

    assert result.attributed_prs == (LIBRARY_PR,)
    assert "file-line-col" in result.shapes
    assert result.mode == "attributed"


def test_no_recognised_failure_shape_attributes_nothing() -> None:
    log = "Validation: backend unit (unsharded)\tfailure\nProcess completed with exit code 1.\n"
    result = attribute.attribute_failure(log, PR_FILES)

    assert not result.attributed_prs
    assert result.attributed is False
    assert not result.failure_paths
    assert not result.shapes
    # Nothing was parsed: this is the "could not locate it" case, NOT main-red.
    assert result.mode == "unattributed"


def test_failure_path_that_belongs_to_no_admitted_pr_attributes_nothing() -> None:
    """A failure on main (or an untouched file) must not blame a PR."""
    log = "backend/src/farna/core/trigger_engine.py:88: error: Incompatible return value type\n"
    result = attribute.attribute_failure(log, PR_FILES)

    assert not result.attributed_prs
    assert result.attributed is False
    assert result.failure_paths == ("backend/src/farna/core/trigger_engine.py",)
    # Paths parsed but none touched by an admitted PR -> the failure is main's.
    assert result.mode == "main-red"


def test_real_main_red_incident_shape_is_not_attributed_to_unrelated_prs() -> None:
    """The 2026-11-30 incident: main was red in a file no admitted PR touches.

    The log names ``src/farna/api/routes/library.py:3642``; the admitted PRs only
    change unrelated files. Nothing may be blamed, and the mode must be
    ``main-red`` (not ``unattributed``, which would hold the whole batch).
    """
    log = 'src/farna/api/routes/library.py:3642: error: Name "_require_library_collection_flag" is not defined  [name-defined]\n'
    unrelated = {
        3720: ["frontend/src/views/DashboardView.vue"],
        3721: ["backend/src/farna/core/trigger_engine.py"],
    }
    result = attribute.attribute_failure(log, unrelated)

    assert not result.attributed_prs
    assert result.failure_paths == ("src/farna/api/routes/library.py",)
    assert result.mode == "main-red"


def test_empty_pr_files_map_is_unattributed_not_main_red() -> None:
    """No PR evidence at all cannot mean main is red.

    The triage step writes ``{}`` when it could not gather any admitted PR's
    files; an unmatched failure path must then keep the whole-batch fallback
    (``unattributed``), never blame-main (``main-red``) and fail the job.
    """
    log = "backend/src/farna/api/routes/library.py:3642: error: Name is not defined\n"
    result = attribute.attribute_failure(log, {})

    assert not result.attributed_prs
    assert result.failure_paths == ("backend/src/farna/api/routes/library.py",)
    assert result.evidence_complete is False
    assert result.mode == "unattributed"


def test_incomplete_pr_files_map_is_unattributed_not_main_red() -> None:
    """A failed ``pulls/<n>/files`` fetch is written as an empty file list.

    With one admitted PR's files missing, an unmatched failure cannot be proven
    to belong to main, so the whole-batch fallback (``unattributed``) must win
    over ``main-red``.
    """
    log = "backend/src/farna/api/routes/library.py:3642: error: Name is not defined\n"
    pr_files = {LIBRARY_PR: [], README_PR: ["README.md"]}
    result = attribute.attribute_failure(log, pr_files)

    assert not result.attributed_prs
    assert result.failure_paths == ("backend/src/farna/api/routes/library.py",)
    assert result.evidence_complete is False
    assert result.mode == "unattributed"


def test_a_match_with_incomplete_evidence_still_forces_the_whole_batch_fallback() -> None:
    """Even a matched PR cannot narrow the batch while a sibling is unfetched.

    Attributing only the matched PR would silently leave out the PR whose files
    we never saw, which might share the failing file; hold the whole batch.
    """
    log = "backend/src/farna/api/routes/library.py:3642: error: Name is not defined\n"
    pr_files = {
        LIBRARY_PR: ["backend/src/farna/api/routes/library.py"],
        README_PR: [],
    }
    result = attribute.attribute_failure(log, pr_files)

    assert result.attributed_prs == (LIBRARY_PR,)
    assert result.evidence_complete is False
    assert result.mode == "unattributed"


def test_complete_evidence_with_no_match_is_main_red() -> None:
    """The main-red mode survives only when every PR's files were fetched."""
    log = "backend/src/farna/core/trigger_engine.py:88: error: Incompatible return value type\n"
    result = attribute.attribute_failure(log, PR_FILES)

    assert result.evidence_complete is True
    assert result.mode == "main-red"


def test_relative_backend_prefix_normalises_on_both_sides() -> None:
    """The log says ``src/...``; the PR file list says ``backend/src/...``."""
    log = "src/farna/api/routes/library.py:3642: error: Name is not defined\n"
    result = attribute.attribute_failure(log, {"3707": ["backend/src/farna/api/routes/library.py"]})

    assert result.attributed_prs == (3707,)
    assert result.mode == "attributed"


def test_two_prs_touching_one_failing_file_are_both_attributed() -> None:
    """The FAR-2915 pair: the failure file is shared, so both PRs are named."""
    pr_files = {
        3704: ["backend/src/farna/api/routes/library.py"],
        3707: ["backend/src/farna/api/routes/library.py"],
        3710: ["frontend/src/views/DashboardView.vue"],
    }
    log = "backend/src/farna/api/routes/library.py:3642: error: Name is not defined\n"
    result = attribute.attribute_failure(log, pr_files)

    assert result.attributed_prs == (3704, 3707)
    assert result.file_prs["src/farna/api/routes/library.py"] == (3704, 3707)
    assert result.mode == "attributed"


def test_urls_and_site_packages_are_not_treated_as_repo_paths() -> None:
    log = '  File "/usr/local/lib/python3.12/site-packages/httpx/_client.py", line 12, in send\nsee https://example.com:443/docs for details\n'
    result = attribute.attribute_failure(log, PR_FILES)

    assert not result.failure_paths


def test_cli_returns_json_for_the_failing_train(tmp_path: Path) -> None:
    """The workflow consumes this exact stdout contract."""
    log_file = tmp_path / "log.txt"
    log_file.write_text(
        'backend/src/farna/api/routes/library.py:3642: error: Name "_require_library_collection_flag" is not defined\n',
        encoding="utf-8",
    )
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(json.dumps({str(LIBRARY_PR): PR_FILES[LIBRARY_PR], str(README_PR): PR_FILES[README_PR]}), encoding="utf-8")

    script = Path(attribute.__file__)
    completed = subprocess.run(  # noqa: S603 - fixed argv, the shipped helper under test
        [sys.executable, str(script), "--log-file", str(log_file), "--pr-files", str(pr_files)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert completed.returncode == 0
    payload = json.loads(completed.stdout)
    assert payload["attributed_prs"] == [LIBRARY_PR]
    assert payload["attributed"] is True
    assert payload["mode"] == "attributed"


def test_cli_rejects_a_non_object_pr_files_document(tmp_path: Path) -> None:
    log_file = tmp_path / "log.txt"
    log_file.write_text("", encoding="utf-8")
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    completed = subprocess.run(  # noqa: S603 - fixed argv, the shipped helper under test
        [sys.executable, str(Path(attribute.__file__)), "--log-file", str(log_file), "--pr-files", str(pr_files)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert completed.returncode == 2
    assert "JSON object" in completed.stderr


def test_safe_input_path_accepts_a_permitted_path_and_rejects_an_escape(tmp_path: Path) -> None:
    """S8707: a CLI path is contained to the repo root or the system temp dir.

    A legitimately-placed input resolves and is returned; a ``..`` traversal that
    escapes every permitted root is refused (fail closed) rather than read.
    """
    permitted = tmp_path / "pr_files.json"
    assert attribute._safe_input_path(permitted, "--pr-files") == permitted.resolve()

    escaping = tmp_path.joinpath(*([".."] * 40), "etc", "passwd")
    with pytest.raises(ValueError, match="permitted roots"):
        attribute._safe_input_path(escaping, "--pr-files")
