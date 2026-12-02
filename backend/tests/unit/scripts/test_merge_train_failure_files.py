"""Unit tests for .github/scripts/merge_train_failure_files.py.

The parser turns a failing CI log into the repo-relative file paths it names, so
the merge-train triage can decide which admitted PRs a failed batch implicates.
One case per recognised shape, plus normalisation and the empty case.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path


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


failure_files = _load("merge_train_failure_files.py")


def test_compiler_error_line() -> None:
    """ "path:line: error:" (the real mypy shape) yields the path."""
    log = "src/farna/api/routes/library.py:3642: error: Name 'x' is not defined  [name-defined]\n"
    assert failure_files.extract_paths(log) == {"src/farna/api/routes/library.py"}


def test_linter_line_and_column() -> None:
    """ "path:line:col:" yields the path, and a leading backend/ is stripped."""
    log = "backend/src/farna/core/thing.py:12:5: F841 local variable is unused\n"
    assert failure_files.extract_paths(log) == {"src/farna/core/thing.py"}


def test_traceback_frame() -> None:
    """A Python traceback frame (absolute runner path) normalises to repo-relative."""
    log = '  File "/home/runner/work/farna-control/farna-control/backend/src/farna/x/y.py", line 42, in run\n'
    assert failure_files.extract_paths(log) == {"src/farna/x/y.py"}


def test_pytest_node_id() -> None:
    """A pytest node id (path::test) yields the file."""
    log = "backend/tests/unit/test_thing.py::test_does_it FAILED\n"
    assert failure_files.extract_paths(log) == {"tests/unit/test_thing.py"}


def test_assertion_line() -> None:
    """ "path:NNN  asserts ..." yields the path."""
    log = "backend/tests/unit/test_thing.py:123: asserts failed\n"
    assert failure_files.extract_paths(log) == {"tests/unit/test_thing.py"}


def test_bare_file_count_line() -> None:
    """The real brand-style line "path (N)" yields the path."""
    log = "A file backend/tests/unit/api/middleware/test_query_guard.py (1) has issues\n"
    assert failure_files.extract_paths(log) == {"tests/unit/api/middleware/test_query_guard.py"}


def test_normalises_a_leading_backend_and_dot_slash() -> None:
    """`backend/` is stripped from both spellings; `./` is dropped."""
    log = "backend/src/a.py:1: error: one\n./src/a.py:2: error: two\n"
    assert failure_files.extract_paths(log) == {"src/a.py"}


def test_deduplicates_repeated_paths() -> None:
    log = 'src/a.py:1: error: one\nsrc/a.py:2: error: two\nFile "src/a.py", line 9\n'
    assert failure_files.extract_paths(log) == {"src/a.py"}


def test_empty_log_returns_nothing() -> None:
    assert not failure_files.extract_paths("")


def test_no_path_lines_return_nothing() -> None:
    """Timestamps, URLs and prose must not be mistaken for file paths."""
    log = "2026-01-01T12:00:00Z  Starting job\nSee https://example.com/thing.py\nno files here\n"
    assert not failure_files.extract_paths(log)
