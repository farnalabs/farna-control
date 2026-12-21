"""Unit tests for scripts/prepush_checklist.py (local pre-push checklist hook).

Covers the opt-in marker gate (absent = skip + exit 0), the checklist output
and remedies, every confirmation combination, and marker resolution through a
linked git worktree. No real repository is mutated: git fixtures live in
``tmp_path``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "prepush_checklist.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/prepush_checklist.py)")

_loader = SourceFileLoader("prepush_checklist", str(script_path))
mod = module_from_spec(spec_from_loader("prepush_checklist", _loader))
_loader.exec_module(mod)

ENV_BY_KEY = {
    "tests": "FARNA_PUSH_CONFIRM_TESTS",
    "coverage": "FARNA_PUSH_CONFIRM_COVERAGE",
    "reviewed": "FARNA_PUSH_CONFIRM_REVIEWED",
}
ENV_VARS = tuple(ENV_BY_KEY.values())


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in ENV_VARS}
    env.update(overrides)
    return env


def _write_marker(common_dir: Path) -> Path:
    marker = common_dir / "info" / "prepush-checklist-enabled"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    return marker


def _run_script(cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [sys.executable, str(script_path)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "-C", str(repo), *args],  # noqa: S607 - git from PATH in test
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


def test_marker_absent_exits_zero_with_skip_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = mod.main([], environ={}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 0
    assert mod.SKIP_NOTE in captured.err
    assert not captured.out


def test_marker_absent_in_real_git_repo_skips_via_git_common_dir(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")

    completed = _run_script(tmp_path, _clean_env())

    assert completed.returncode == 0
    assert mod.SKIP_NOTE in completed.stderr
    assert not completed.stdout


def test_marker_present_and_missing_env_rejects_with_full_checklist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_marker(tmp_path)

    rc = mod.main([], environ={}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "[ ] tests:" in captured.out
    assert "[ ] coverage:" in captured.out
    assert "[ ] reviewed:" in captured.out
    assert "[x]" not in captured.out
    assert mod.WRAPPER_COMMAND in captured.out
    assert "98% line AND 98% branch" in captured.out
    assert "python3 scripts/check_changed_coverage.py --modules <changed-module>[,<more>] [--tests <affected-test-path>]" in captured.out
    assert "uv run --project backend --no-sync --frozen python scripts/run_affected_tests.py --base origin/main" in captured.out
    assert "do NOT run `pytest tests/unit` at pre-push" in captured.out
    assert "do NOT run the full backend `tests/unit` suite (35-40 min) at pre-push" in captured.out
    assert "docs-only diff" in captured.out
    assert "/pre-pr-review --worktree <this worktree>" in captured.out
    assert "Critical: 0 / Major: 0" in captured.out
    assert "git push itself rejects custom --confirm-* flags" in captured.out
    assert "delivery-contract breach" in captured.out
    assert "unconfirmed item(s): tests, coverage, reviewed" in captured.err


@pytest.mark.parametrize(
    ("confirmed_keys", "expected_rc"),
    [
        ((), 1),
        (("tests",), 1),
        (("coverage",), 1),
        (("reviewed",), 1),
        (("tests", "coverage"), 1),
        (("tests", "reviewed"), 1),
        (("coverage", "reviewed"), 1),
        (("tests", "coverage", "reviewed"), 0),
    ],
    ids=[
        "none",
        "tests-only",
        "coverage-only",
        "reviewed-only",
        "tests-and-coverage",
        "tests-and-reviewed",
        "coverage-and-reviewed",
        "all-three",
    ],
)
def test_each_confirmation_combination_marks_and_lists_the_right_items(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    confirmed_keys: tuple[str, ...],
    expected_rc: int,
) -> None:
    _write_marker(tmp_path)
    env = {ENV_BY_KEY[key]: "1" for key in confirmed_keys}

    rc = mod.main([], environ=env, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == expected_rc
    for key in ("tests", "coverage", "reviewed"):
        expected_box = "[x]" if key in confirmed_keys else "[ ]"
        assert f"{expected_box} {key}:" in captured.out
    unconfirmed = [key for key in ("tests", "coverage", "reviewed") if key not in confirmed_keys]
    if unconfirmed:
        assert "push rejected - unconfirmed item(s): " + ", ".join(unconfirmed) in captured.err
    else:
        assert "push rejected" not in captured.err


def test_env_var_value_other_than_one_is_not_confirmed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_marker(tmp_path)
    env = dict.fromkeys(ENV_VARS, "true")
    env[ENV_BY_KEY["tests"]] = "1"

    rc = mod.main([], environ=env, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "[x] tests:" in captured.out
    assert "[ ] coverage:" in captured.out
    assert "[ ] reviewed:" in captured.out


def test_marker_resolves_through_a_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "linked-wt"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-q", "-m", "init")
    _git(repo, "worktree", "add", "-q", "-b", "linked-branch", str(worktree))
    _write_marker(repo / ".git")

    completed = _run_script(worktree, _clean_env())

    assert completed.returncode == 1
    assert mod.SKIP_NOTE not in completed.stderr
    assert "[ ] tests:" in completed.stdout
    assert "push rejected - unconfirmed item(s): tests, coverage, reviewed" in completed.stderr
