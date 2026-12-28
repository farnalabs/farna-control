from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "confirmed_push.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/confirmed_push.py)")

_loader = SourceFileLoader("confirmed_push", str(script_path))
mod = module_from_spec(spec_from_loader("confirmed_push", _loader))
_loader.exec_module(mod)

_REPO_ROOT = script_path.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from scripts.git_hook_env import (  # noqa: E402 - import follows sys.path setup
    PIPELINE_EXEMPTION_ENV,
    PIPELINE_EXEMPTIONS,
    PREPUSH_CONFIRM_ENV,
    PREPUSH_CONFIRM_FLAGS,
)

ENV_TESTS = PREPUSH_CONFIRM_ENV["tests"]
ENV_COVERAGE = PREPUSH_CONFIRM_ENV["coverage"]
ENV_REVIEWED = PREPUSH_CONFIRM_ENV["reviewed"]
EXEMPTION_ENV = PIPELINE_EXEMPTION_ENV

FLAG_BY_ENV = {env_var: flag for flag, env_var in PREPUSH_CONFIRM_FLAGS.items()}
FLAG_TESTS = FLAG_BY_ENV[ENV_TESTS]
FLAG_COVERAGE = FLAG_BY_ENV[ENV_COVERAGE]
FLAG_REVIEWED = FLAG_BY_ENV[ENV_REVIEWED]


class _FakePush:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], env: dict[str, str], check: bool) -> SimpleNamespace:
        self.calls.append({"cmd": list(cmd), "env": dict(env), "check": check})
        return SimpleNamespace(returncode=self.returncode)


def _install(monkeypatch: pytest.MonkeyPatch, returncode: int = 0) -> _FakePush:
    fake = _FakePush(returncode=returncode)
    monkeypatch.setattr(mod.subprocess, "run", fake)
    return fake


def test_shared_confirm_flag_mapping_matches_env_constants() -> None:
    assert set(PREPUSH_CONFIRM_FLAGS.values()) == set(PREPUSH_CONFIRM_ENV.values())
    assert len(PREPUSH_CONFIRM_FLAGS) == len(PREPUSH_CONFIRM_ENV)


def test_help_prints_usage_and_does_not_run_git(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["--help"], environ={})

    captured = capsys.readouterr()
    assert rc == 0
    assert "Usage:" in captured.out
    assert FLAG_TESTS in captured.out
    assert "--no-verify" in captured.out
    assert not fake.calls


def test_help_short_flag_also_exits_without_push(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["-h"], environ={})

    assert rc == 0
    assert not fake.calls


def test_confirmation_flags_are_stripped_and_git_args_forwarded_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    inherited = {
        "PATH": "/usr/bin",
        ENV_COVERAGE: "1",
        ENV_TESTS: "0",
    }
    argv = [
        FLAG_TESTS,
        "origin",
        "g-prepush-checklist",
        "--force-with-lease=g-prepush-checklist:abc123",
        FLAG_REVIEWED,
        "--",
        "refs/heads/a:refs/heads/b",
    ]

    rc = mod.main(argv, environ=inherited)

    assert rc == 0
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["cmd"] == [
        "git",
        "push",
        "origin",
        "g-prepush-checklist",
        "--force-with-lease=g-prepush-checklist:abc123",
        "--",
        "refs/heads/a:refs/heads/b",
    ]
    assert call["env"][ENV_TESTS] == "1"
    assert call["env"][ENV_REVIEWED] == "1"
    assert ENV_COVERAGE not in call["env"]
    assert call["env"]["PATH"] == "/usr/bin"


def test_confirmation_flags_are_accepted_after_git_args(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["origin", "main", FLAG_COVERAGE], environ={})

    assert rc == 0
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main"]
    assert call["env"][ENV_COVERAGE] == "1"
    assert ENV_TESTS not in call["env"]
    assert ENV_REVIEWED not in call["env"]


def test_arguments_after_double_dash_are_forwarded_without_flag_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["origin", "main", "--", FLAG_TESTS, "--no-verify"], environ={})

    assert rc == 0
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main", "--", FLAG_TESTS, "--no-verify"]
    assert ENV_TESTS not in call["env"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--no-verify", "origin", "main"],
        ["--no-veri", "origin", "main"],
        ["--no-verif", "origin", "main"],
        [FLAG_TESTS, "--no-veri", "origin", "main"],
        ["origin", "main", "--no-verif"],
    ],
)
def test_no_verify_and_git_accepted_abbreviations_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(argv, environ={})

    captured = capsys.readouterr()
    assert rc != 0
    assert "--no-verify" in captured.err
    assert "refusing" in captured.err
    assert not fake.calls


@pytest.mark.parametrize("flag", ["--no-verify=1", "--no-ver", "--dry-run", "--no-verify-other"])
def test_other_flags_are_forwarded_not_refused(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    fake = _install(monkeypatch)

    rc = mod.main([flag, "origin", "main"], environ={})

    assert rc == 0
    assert fake.calls[0]["cmd"] == ["git", "push", flag, "origin", "main"]


@pytest.mark.parametrize("exit_code", [0, 1, 7, 128])
def test_git_push_exit_code_is_propagated(monkeypatch: pytest.MonkeyPatch, exit_code: int) -> None:
    _install(monkeypatch, returncode=exit_code)

    rc = mod.main([FLAG_TESTS, "origin", "main"], environ={})

    assert rc == exit_code


def test_all_three_confirmed_vars_set_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main([FLAG_TESTS, FLAG_COVERAGE, FLAG_REVIEWED, "origin", "main"], environ={})

    assert rc == 0
    call = fake.calls[0]
    assert call["env"][ENV_TESTS] == "1"
    assert call["env"][ENV_COVERAGE] == "1"
    assert call["env"][ENV_REVIEWED] == "1"


def test_pipeline_exemption_constants_are_the_documented_reasons() -> None:
    assert set(PIPELINE_EXEMPTIONS) == {"merge-conflict", "deadline-safeguard"}
    assert EXEMPTION_ENV == "FARNA_PUSH_PIPELINE_EXEMPTION"


def test_help_documents_exemption_flag_and_sandbox_only_scope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["--help"], environ={})

    captured = capsys.readouterr()
    assert rc == 0
    assert "--exempt" in captured.out
    assert EXEMPTION_ENV in captured.out
    assert "merge-conflict" in captured.out
    assert "deadline-safeguard" in captured.out
    assert "E2B sandbox" in captured.out
    assert not fake.calls


@pytest.mark.parametrize("reason", PIPELINE_EXEMPTIONS)
@pytest.mark.parametrize("style", ["separate", "equals"])
def test_exempt_flag_is_consumed_and_sets_env(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    style: str,
) -> None:
    fake = _install(monkeypatch)
    exemption_args = ["--exempt", reason] if style == "separate" else [f"--exempt={reason}"]
    inherited = {"PATH": "/usr/bin", EXEMPTION_ENV: "merge-conflict" if reason != "merge-conflict" else "deadline-safeguard"}

    rc = mod.main([*exemption_args, "origin", "main"], environ=inherited)

    assert rc == 0
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main"]
    assert call["env"][EXEMPTION_ENV] == reason
    assert call["env"]["PATH"] == "/usr/bin"


def test_exempt_flag_after_git_args_is_consumed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(["origin", "main", "--exempt=deadline-safeguard"], environ={})

    assert rc == 0
    assert fake.calls[0]["cmd"] == ["git", "push", "origin", "main"]
    assert fake.calls[0]["env"][EXEMPTION_ENV] == "deadline-safeguard"


def test_inherited_exemption_cleared_when_not_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    inherited = {"PATH": "/usr/bin", EXEMPTION_ENV: "merge-conflict", ENV_TESTS: "1"}

    rc = mod.main(["origin", "main"], environ=inherited)

    assert rc == 0
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main"]
    assert EXEMPTION_ENV not in call["env"]
    assert ENV_TESTS not in call["env"]
    assert call["env"]["PATH"] == "/usr/bin"


def test_exempt_and_confirmation_flags_are_both_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    rc = mod.main([FLAG_TESTS, "--exempt", "merge-conflict", "origin", "main"], environ={})

    assert rc == 0
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main"]
    assert call["env"][ENV_TESTS] == "1"
    assert call["env"][EXEMPTION_ENV] == "merge-conflict"


@pytest.mark.parametrize(
    "argv",
    [
        ["--exempt"],
        ["origin", "main", "--exempt"],
        ["--exempt="],
        ["--exempt", "bogus", "origin", "main"],
        ["--exempt=bogus", "origin", "main"],
        ["origin", "main", "--exempt", "merge-conflict "],
    ],
)
def test_invalid_or_missing_exemption_errors_without_calling_git(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    fake = _install(monkeypatch)

    rc = mod.main(argv, environ={})

    captured = capsys.readouterr()
    assert rc == 2
    assert "--exempt" in captured.err
    assert not fake.calls


def test_exempt_flag_after_double_dash_is_forwarded_to_git(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    inherited = {EXEMPTION_ENV: "merge-conflict"}

    rc = mod.main(["origin", "main", "--", "--exempt", "deadline-safeguard"], environ=inherited)

    assert rc == 0
    call = fake.calls[0]
    assert call["cmd"] == ["git", "push", "origin", "main", "--", "--exempt", "deadline-safeguard"]
    assert EXEMPTION_ENV not in call["env"]
