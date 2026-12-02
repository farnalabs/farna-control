"""Unit tests for the local changed-lines coverage helper (scripts/check_changed_coverage.py).

Only the pure parts are exercised: argument parsing defaults, fast-mode test
selection, command construction, the uncovered-line parser, and the failure
message. No coverage run or subprocess is executed.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest.mock import patch

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "check_changed_coverage.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/check_changed_coverage.py)")

_loader = SourceFileLoader("check_changed_coverage", str(script_path))
mod = module_from_spec(spec_from_loader("check_changed_coverage", _loader))
sys.modules[mod.__name__] = mod  # register before exec so @dataclass works
_loader.exec_module(mod)


def test_parse_args_defaults_to_full_mode_against_origin_main() -> None:
    args = mod.parse_args([])

    assert args.base == "origin/main"
    assert not args.modules
    assert not args.tests
    assert args.fast is False


def test_parse_args_splits_modules_and_tests_for_fast_mode() -> None:
    args = mod.parse_args(
        [
            "--base",
            "origin/develop",
            "--modules",
            "core/license,farna.api.routes.runs",
            "--tests",
            "tests/unit/core/test_license.py,tests/unit/api/test_runs.py",
        ]
    )

    assert args.base == "origin/develop"
    assert args.modules == ("core/license", "farna.api.routes.runs")
    assert args.tests == (
        "tests/unit/core/test_license.py",
        "tests/unit/api/test_runs.py",
    )
    assert args.fast is True


def test_module_to_test_candidates_accepts_dotted_and_source_paths() -> None:
    dotted = mod.module_to_test_candidates("farna.core.license")
    source_path = mod.module_to_test_candidates("backend/src/farna/core/license.py")

    assert "tests/unit/core/test_license*.py" in dotted
    assert "tests/unit/core/license" in dotted
    assert source_path == dotted


def test_select_fast_targets_merges_explicit_tests_and_resolved_modules() -> None:
    def resolver(module: str) -> list[str]:
        if module == "core/license":
            return ["tests/unit/core/test_license.py"]
        return []

    targets, unresolved = mod.select_fast_targets(
        ["core/license", "missing/module"],
        ["tests/unit/core/test_license.py"],
        resolver=resolver,
    )

    assert targets == ["tests/unit/core/test_license.py"]
    assert unresolved == ["missing/module"]


def test_build_command_full_mode_uses_the_whole_unit_suite() -> None:
    command = mod.build_command(mod.parse_args([]))

    assert "tests/unit" in command
    assert "pytest" in command
    assert "-n" in command
    assert "--cov=src/farna" in command
    assert "--cov-branch" in command
    assert "--cov-report=xml:coverage.xml" in command


def test_build_command_fast_mode_uses_only_selected_targets() -> None:
    args = mod.parse_args(["--modules", "core/license", "--tests", "tests/unit/core/test_license.py"])

    target = "tests/unit/core/test_license.py"
    with patch.object(
        mod,
        "select_fast_targets",
        return_value=([target], []),
    ):
        command = mod.build_command(args)

    selected = command[command.index("pytest") + 1 : command.index("-n")]
    assert selected == [target]


def test_build_command_fast_mode_rejects_unresolved_modules() -> None:
    args = mod.parse_args(["--modules", "core/nope"])

    with (
        patch.object(mod, "select_fast_targets", return_value=([], ["core/nope"])),
        pytest.raises(ValueError, match="core/nope"),
    ):
        mod.build_command(args)


def test_format_failure_lists_every_uncovered_line_and_the_rule() -> None:
    message = mod.format_failure(
        [
            ("backend/src/farna/core/license.py", 42, "not covered"),
            ("backend/src/farna/core/license.py", 77, "branch 50%"),
        ]
    )

    assert "Changed-lines coverage gate FAILED" in message
    assert "backend/src/farna/core/license.py:42 (not covered)" in message
    assert "backend/src/farna/core/license.py:77 (branch 50%)" in message
    assert "Add tests for those lines or branches" in message
    assert "do NOT lower the gate or add # pragma: no cover" in message


def test_format_failure_says_when_no_line_data_was_readable() -> None:
    message = mod.format_failure([])

    assert "no uncovered line data could be read" in message
    assert "do NOT lower the gate" in message


def test_uncovered_changed_lines_reports_uncovered_and_partial_branch(
    tmp_path: Path,
) -> None:
    report = tmp_path / "coverage.xml"
    report.write_text(
        """<?xml version="1.0" ?>
<coverage>
  <packages>
    <package name="farna.core">
      <classes>
        <class filename="src/farna/core/license.py">
          <lines>
            <line number="10" hits="0" branch="false" />
            <line number="20" hits="1" branch="true" condition-coverage="50% (1/2)" />
            <line number="30" hits="2" branch="true" condition-coverage="100% (2/2)" />
            <line number="40" hits="0" branch="false" />
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
""",
        encoding="utf-8",
    )

    uncovered = mod.uncovered_changed_lines(
        report,
        {"backend/src/farna/core/license.py": {10, 20, 30, 99}},
    )

    assert uncovered == [
        ("backend/src/farna/core/license.py", 10, "not covered"),
        ("backend/src/farna/core/license.py", 20, "branch 50%"),
    ]


def test_changed_lines_are_parsed_from_a_three_dot_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diff = "diff --git a/backend/src/farna/core/license.py b/backend/src/farna/core/license.py\n--- a/backend/src/farna/core/license.py\n+++ b/backend/src/farna/core/license.py\n@@ -1,0 +10,2 @@\n+added one\n+added two\n@@ -20 +30,0 @@\n-removed\n"

    class _Result:
        returncode = 0
        stderr = ""
        stdout = diff

    def fake_run(command, **kwargs):
        if command[1] == "merge-base":
            return _ResultWithStdout("abc123\n")
        assert command[-2:] == ["--", "backend/src"]
        return _Result()

    class _ResultWithStdout(_Result):
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    assert mod.changed_lines("origin/main") == {"backend/src/farna/core/license.py": {10, 11}}
