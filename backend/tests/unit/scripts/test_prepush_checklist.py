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

_REPO_ROOT = script_path.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from scripts.git_hook_env import (  # noqa: E402 - import follows sys.path setup
    PIPELINE_EXEMPTION_ENV,
    PIPELINE_EXEMPTIONS,
    PREPUSH_CONFIRM_ENV,
    strip_git_hook_context_vars,
)

ENV_BY_KEY = PREPUSH_CONFIRM_ENV
ENV_VARS = tuple(PREPUSH_CONFIRM_ENV.values())
SANDBOX_HOME = "/home/user"
SETUP_DEV_SCRIPT = script_path.parent / "setup-dev.sh"


def _clean_env(**overrides: str) -> dict[str, str]:
    env = strip_git_hook_context_vars(os.environ)
    for var in ENV_VARS:
        env.pop(var, None)
    env.pop(PIPELINE_EXEMPTION_ENV, None)
    if env.get("HOME") == SANDBOX_HOME:
        env["HOME"] = "/home/not-e2b"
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
        env=strip_git_hook_context_vars(os.environ),
    )


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _setup_dev_stubs(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("uv", "pnpm", "node"):
        _write_executable(bin_dir / name, "#!/bin/sh\nexit 0\n")
    return _clean_env(PATH=f"{bin_dir}:/usr/bin:/bin")


def test_marker_absent_exits_zero_with_skip_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = mod.main(environ={}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 0
    assert mod.SKIP_NOTE in captured.err
    assert not captured.out


def test_local_marker_absent_skips_with_non_sandbox_home(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = mod.main(environ={"HOME": "/home/dev"}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 0
    assert mod.SKIP_NOTE in captured.err
    assert not captured.out


def test_sandbox_without_marker_enforces_checklist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = mod.main(environ={"HOME": SANDBOX_HOME}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert mod.SKIP_NOTE not in captured.err
    assert "[ ] tests:" in captured.out
    assert "[ ] coverage:" in captured.out
    assert "[ ] reviewed:" in captured.out
    assert "push rejected - unconfirmed item(s): tests, coverage, reviewed" in captured.err


def test_sandbox_without_marker_accepts_all_three_confirmations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = {"HOME": SANDBOX_HOME}
    env.update(dict.fromkeys(ENV_VARS, "1"))

    rc = mod.main(environ=env, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 0
    assert "[x] tests:" in captured.out
    assert "[x] coverage:" in captured.out
    assert "[x] reviewed:" in captured.out
    assert "push rejected" not in captured.err
    assert mod.SKIP_NOTE not in captured.err


def test_sandbox_enforces_through_real_git_repo_without_marker(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")

    completed = _run_script(tmp_path, _clean_env(HOME=SANDBOX_HOME))

    assert completed.returncode == 1
    assert mod.SKIP_NOTE not in completed.stderr
    assert "[ ] tests:" in completed.stdout
    assert "push rejected - unconfirmed item(s): tests, coverage, reviewed" in completed.stderr


@pytest.mark.parametrize("reason", PIPELINE_EXEMPTIONS)
def test_sandbox_exemption_accepted_for_each_documented_reason(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    rc = mod.main(environ={"HOME": SANDBOX_HOME, PIPELINE_EXEMPTION_ENV: reason}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 0
    assert f"ACCEPTED documented pipeline exemption: {reason}" in captured.out
    assert "confirmations not evaluated" in captured.out
    assert "[ ] tests:" not in captured.out
    assert mod.SKIP_NOTE not in captured.err


@pytest.mark.parametrize("reason", ["", "made-up", "MERGE-CONFLICT", "merge-conflict "])
def test_invalid_exemption_reason_rejected_in_sandbox(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    rc = mod.main(environ={"HOME": SANDBOX_HOME, PIPELINE_EXEMPTION_ENV: reason}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "rejected pipeline exemption" in captured.err
    assert "allowed values are merge-conflict, deadline-safeguard" in captured.err
    assert not captured.out
    assert "[ ] tests:" not in captured.out
    assert mod.SKIP_NOTE not in captured.err


@pytest.mark.parametrize(
    ("home", "marker_present"),
    [(None, False), ("/home/dev", False), ("/home/dev", True)],
)
def test_exemption_rejected_outside_sandbox(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    home: str | None,
    marker_present: bool,
) -> None:
    if marker_present:
        _write_marker(tmp_path)
    env = {PIPELINE_EXEMPTION_ENV: "merge-conflict"}
    if home is not None:
        env["HOME"] = home

    rc = mod.main(environ=env, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "rejected pipeline exemption 'merge-conflict'" in captured.err
    assert "only in an E2B sandbox" in captured.err
    assert "ACCEPTED" not in captured.out
    assert mod.SKIP_NOTE not in captured.err


def test_marker_absent_in_real_git_repo_skips_via_git_common_dir(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")

    completed = _run_script(tmp_path, _clean_env())

    assert completed.returncode == 0
    assert mod.SKIP_NOTE in completed.stderr
    assert not completed.stdout


def test_unresolved_git_common_dir_skips_with_note(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "git_common_dir", lambda: None)

    rc = mod.main(environ={})

    captured = capsys.readouterr()
    assert rc == 0
    assert "could not resolve the git common dir" in captured.err
    assert not captured.out


def test_marker_present_and_missing_env_rejects_with_full_checklist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_marker(tmp_path)

    rc = mod.main(environ={}, common_dir=tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "[ ] tests:" in captured.out
    assert "[ ] coverage:" in captured.out
    assert "[ ] reviewed:" in captured.out
    assert "[x]" not in captured.out
    assert mod.WRAPPER_COMMAND in captured.out
    assert "98% line AND 98% branch" in captured.out
    assert "python3 scripts/check_changed_coverage.py --modules <changed-module>[,<more>] [--tests <affected-test-path>]" in captured.out
    assert "uv run --project backend --no-sync --frozen python scripts/run_affected_tests.py --base origin/main --prepush" in captured.out
    assert "frontend changes (from frontend/): pnpm exec vitest run <affected-spec-path> - only the affected Vitest specs, not the full suite when a targeted selection suffices." in captured.out
    assert "do NOT run `pytest tests/unit` at pre-push" in captured.out
    assert "do NOT run the full backend `tests/unit` suite (35-40 min) at pre-push" in captured.out
    assert "docs-only diff or a diff with no executable lines: run `python3 scripts/run_coverage_gate.py --compare-branch origin/main` directly (it reports the exemption)." in captured.out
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

    rc = mod.main(environ=env, common_dir=tmp_path)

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

    rc = mod.main(environ=env, common_dir=tmp_path)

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


@pytest.mark.posix_only
def test_setup_dev_creates_marker_in_common_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "backend").mkdir()
    (repo / "frontend").mkdir()
    (repo / "scripts" / "setup-dev.sh").write_text(SETUP_DEV_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init")
    env = _setup_dev_stubs(tmp_path)

    for _ in range(2):
        completed = subprocess.run(  # noqa: S603 - fixed argv against a temp repo
            ["sh", str(repo / "scripts" / "setup-dev.sh")],  # noqa: S607 - sh from PATH in test
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert completed.returncode == 0
        marker = repo / ".git" / "info" / "prepush-checklist-enabled"
        assert marker.is_file()
        assert marker.read_text(encoding="utf-8") == "prepush-checklist enabled\n"
        assert "prepush-checklist-enabled" in completed.stdout


@pytest.mark.posix_only
def test_setup_dev_creates_marker_in_common_dir_from_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "setup-dev.sh").write_text(SETUP_DEV_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init")
    worktree = tmp_path / "linked-wt"
    _git(repo, "worktree", "add", "-q", "-b", "linked-setup-branch", str(worktree))
    (worktree / "backend").mkdir()
    (worktree / "frontend").mkdir()
    env = _setup_dev_stubs(tmp_path)

    completed = subprocess.run(  # noqa: S603 - fixed argv against a temp repo
        ["sh", str(worktree / "scripts" / "setup-dev.sh")],  # noqa: S607 - sh from PATH in test
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert completed.returncode == 0
    marker = repo / ".git" / "info" / "prepush-checklist-enabled"
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8") == "prepush-checklist enabled\n"
    assert ".git" in completed.stdout
