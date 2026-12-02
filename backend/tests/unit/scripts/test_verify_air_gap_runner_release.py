"""Unit tests for ``scripts/verify_air_gap_runner_release.py`` (FAR-1770).

The verification step exists because publishing a runner image is not the same
as proving it: ``v0.3.332-rc1`` shipped an image whose ENTRYPOINT embedded the
keep-alive ``sleep``, so every workspace container exited 1. These tests drive
the REAL module - digest parsing, the contract check, the acceptance invocation
and the evidence record - through a fake command runner, so they need no Docker
engine and no network.

The two cases that matter most are pinned explicitly: the contract passes for
the fixed Dockerfile's shape, and it fails loudly for the exact
``v0.3.332-rc1`` entrypoint.
"""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "verify_air_gap_runner_release.py"
    if _script_path.exists():
        break
else:  # pragma: no cover - the repository always ships the script
    raise RuntimeError("Could not locate scripts/verify_air_gap_runner_release.py")

_loader = SourceFileLoader("verify_air_gap_runner_release", str(_script_path))
_module = module_from_spec(spec_from_loader(_loader.name, _loader))
assert _module is not None, "could not build the verify_air_gap_runner_release module spec"
sys.modules[_loader.name] = _module
_loader.exec_module(_module)

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_REPO = _module.DEFAULT_IMAGE_REPO
_IMAGE_A = f"{_REPO}@{_DIGEST_A}"

#: The fixed Dockerfile's declared contract (deploy/docker/runner-opencode.Dockerfile).
_GOOD_CONFIG: dict[str, Any] = {"Entrypoint": ["/usr/bin/tini", "--"], "Cmd": ["sleep", "infinity"]}

#: The exact v0.3.332-rc1 defect: the keep-alive embedded in ENTRYPOINT, no Cmd.
_DEFECTIVE_RC1_CONFIG: dict[str, Any] = {"Entrypoint": ["/usr/bin/tini", "--", "sleep", "infinity"]}

_ACCEPTANCE_CLASS = "tests.docker.test_air_gap_acceptance"


def _junit_xml(tests: int, *, failures: int = 0, errors: int = 0, skipped: int = 0) -> str:
    """A minimal pytest JUnit report with the requested outcome counts."""
    cases: list[str] = []
    for index in range(tests):
        name = f"test_case_{index}"
        if index < failures:
            cases.append(f'<testcase classname="{_ACCEPTANCE_CLASS}" name="{name}"><failure message="failed"/></testcase>')
        elif index < failures + errors:
            cases.append(f'<testcase classname="{_ACCEPTANCE_CLASS}" name="{name}"><error message="error"/></testcase>')
        elif index < failures + errors + skipped:
            cases.append(f'<testcase classname="{_ACCEPTANCE_CLASS}" name="{name}"><skipped/></testcase>')
        else:
            cases.append(f'<testcase classname="{_ACCEPTANCE_CLASS}" name="{name}"/>')
    body = "\n".join(cases)
    return f'<?xml version="1.0" encoding="utf-8"?>\n<testsuite name="pytest" tests="{tests}" failures="{failures}" errors="{errors}" skipped="{skipped}">\n{body}\n</testsuite>\n'


#: A clean six-test pass, the acceptance rigs' expected outcome.
_JUNIT_SIX_PASSING = _junit_xml(6)


def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
    return _module.CommandResult(argv=("fake",), returncode=returncode, stdout=stdout, stderr=stderr)


@dataclass
class FakeRunner:
    """Returns canned results by exact argv and records every invocation."""

    responses: Mapping[tuple[str, ...], Any]
    default: Any
    calls: list[dict[str, Any]] = field(default_factory=list)
    junit_xml: str | None = None
    acceptance: Any = None

    def __call__(
        self,
        argv: list[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        timeout: int | None = None,
        capture: bool = True,
    ) -> Any:
        key = tuple(str(part) for part in argv)
        self.calls.append({"argv": key, "env": env, "cwd": cwd, "timeout": timeout, "capture": capture})
        junit_arg = next((part for part in key if part.startswith("--junitxml=")), None)
        if junit_arg is not None and self.junit_xml is not None:
            Path(junit_arg.split("=", 1)[1]).write_text(self.junit_xml, encoding="utf-8")
        if key in self.responses:
            return self.responses[key]
        if self.acceptance is not None and any(test in key for test in _module.ACCEPTANCE_TESTS):
            return self.acceptance
        return self.default

    @property
    def commands(self) -> list[tuple[str, ...]]:
        return [call["argv"] for call in self.calls]


def _argv(command: list[str]) -> tuple[str, ...]:
    return tuple(command)


def _is_acceptance_command(argv: tuple[str, ...]) -> bool:
    """Whether ``argv`` is the acceptance pytest invocation (either rig)."""
    return any(test in argv for test in _module.ACCEPTANCE_TESTS)


def _happy_runner(
    *,
    tag: str | None = None,
    image_repo: str = _REPO,
    config: Mapping[str, Any] | None = None,
    acceptance_returncode: int = 0,
    git_commit: str = "c0ffee1",
    junit_xml: str | None = _JUNIT_SIX_PASSING,
    image_content_result: Any = None,
) -> FakeRunner:
    """A fake runner for a complete, passing verification of ``_DIGEST_A``."""
    declared = dict(_GOOD_CONFIG if config is None else config)
    image_ref = f"{image_repo}@{_DIGEST_A}"
    responses: dict[tuple[str, ...], Any] = {
        _argv(_module.image_present_command(image_ref)): _result(0, stdout="sha256:local\n"),
        _argv(_module.image_config_command(image_ref)): _result(0, stdout=json.dumps(declared)),
        _argv(_module.image_content_command(image_ref)): (image_content_result if image_content_result is not None else _result(0, stdout="ABSENT\n")),
        _argv(_module.git_commit_command()): _result(0, stdout=f"{git_commit}\n"),
    }
    if tag is not None:
        responses[_argv(_module.manifest_digest_command(image_repo, tag))] = _result(0, stdout=json.dumps(_DIGEST_A))
    return FakeRunner(
        responses=responses,
        default=_result(127, stderr="unexpected command"),
        acceptance=_result(acceptance_returncode),
        junit_xml=junit_xml,
    )


# --------------------------------------------------------------------------- #
# Digest parsing and validation
# --------------------------------------------------------------------------- #
def test_validate_digest_accepts_lowercase_sha256() -> None:
    assert _module.validate_digest(_DIGEST_A) == _DIGEST_A


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("sha256:" + "a" * 63, id="too-short"),
        pytest.param("sha256:" + "a" * 65, id="too-long"),
        pytest.param("sha256:" + "A" * 64, id="uppercase-hex"),
        pytest.param("sha256:abc", id="abbreviated"),
        pytest.param(_DIGEST_A.removeprefix("sha256:"), id="missing-algorithm"),
        pytest.param("md5:" + "a" * 64, id="wrong-algorithm"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace-only"),
    ],
)
def test_validate_digest_rejects_malformed_values(value: str) -> None:
    with pytest.raises(_module.VerificationError) as excinfo:
        _module.validate_digest(value)
    assert "invalid image digest" in str(excinfo.value)


def test_parse_manifest_digest_decodes_the_json_quoted_string() -> None:
    assert _module.parse_manifest_digest(json.dumps(_DIGEST_A) + "\n") == _DIGEST_A


def test_parse_manifest_digest_reports_empty_output() -> None:
    with pytest.raises(_module.VerificationError) as excinfo:
        _module.parse_manifest_digest("  \n")
    assert "no manifest digest" in str(excinfo.value)


@pytest.mark.parametrize(
    ("output", "fragment"),
    [
        pytest.param("not-json", "not JSON", id="non-json"),
        pytest.param('{"digest": "x"}', "expected a JSON string", id="object-instead-of-string"),
        pytest.param(json.dumps("sha256:broken"), "invalid image digest", id="quoted-but-malformed"),
    ],
)
def test_parse_manifest_digest_rejects_bad_payloads(output: str, fragment: str) -> None:
    with pytest.raises(_module.VerificationError) as excinfo:
        _module.parse_manifest_digest(output)
    assert fragment in str(excinfo.value)


def test_parse_image_config_requires_a_json_object() -> None:
    with pytest.raises(_module.VerificationError) as excinfo:
        _module.parse_image_config("[]")
    assert "expected a JSON object" in str(excinfo.value)


def test_parse_image_config_rejects_empty_output() -> None:
    with pytest.raises(_module.VerificationError) as excinfo:
        _module.parse_image_config("\n")
    assert "empty config" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Image contract
# --------------------------------------------------------------------------- #
def test_contract_accepts_the_fixed_dockerfile_shape() -> None:
    assert not _module.contract_failures(_GOOD_CONFIG)


def test_contract_rejects_the_v03332_rc1_entrypoint_defect() -> None:
    failures = _module.contract_failures(_DEFECTIVE_RC1_CONFIG)
    assert failures
    assert any("v0.3.332-rc1" in failure for failure in failures)
    assert any("ENTRYPOINT embeds a keep-alive 'sleep'" in failure for failure in failures)
    assert any("ENTRYPOINT mismatch" in failure for failure in failures)
    assert any("CMD is not a string array" in failure for failure in failures)


@pytest.mark.parametrize(
    ("config", "fragment"),
    [
        pytest.param(
            {"Entrypoint": ["/usr/bin/tini", "--", "sleep", "infinity"], "Cmd": ["sleep", "infinity"]},
            "ENTRYPOINT embeds a keep-alive 'sleep'",
            id="sleep-inside-entrypoint",
        ),
        pytest.param(
            {"Entrypoint": ["/usr/bin/tini", "--", "sleep infinity"], "Cmd": ["sleep", "infinity"]},
            "ENTRYPOINT embeds a keep-alive 'sleep'",
            id="single-arg-sleep-in-entrypoint",
        ),
        pytest.param(
            {"Entrypoint": ["sleep", "infinity"], "Cmd": ["sleep", "infinity"]},
            "ENTRYPOINT mismatch",
            id="tini-missing",
        ),
        pytest.param({"Entrypoint": ["/usr/bin/tini", "--"]}, "CMD is not a string array", id="cmd-absent"),
        pytest.param(
            {"Entrypoint": ["/usr/bin/tini", "--"], "Cmd": ["infinity", "sleep"]},
            "CMD mismatch",
            id="cmd-arg-order-wrong",
        ),
        pytest.param(
            {"Entrypoint": "/usr/bin/tini --", "Cmd": ["sleep", "infinity"]},
            "ENTRYPOINT is not a string array",
            id="entrypoint-not-an-array",
        ),
        pytest.param(
            {"Entrypoint": ["/usr/bin/tini", "--"], "Cmd": "sleep infinity"},
            "CMD is not a string array",
            id="cmd-not-an-array",
        ),
    ],
)
def test_contract_rejects_each_deviation(config: Mapping[str, Any], fragment: str) -> None:
    failures = _module.contract_failures(config)
    assert failures
    assert any(fragment in failure for failure in failures)


# --------------------------------------------------------------------------- #
# Acceptance invocation and environment
# --------------------------------------------------------------------------- #
def test_acceptance_command_matches_the_documented_rig_invocation() -> None:
    assert _module.build_acceptance_command() == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/docker/test_air_gap_acceptance.py",
        "tests/docker/test_air_gap_llm_mode.py",
        "-m",
        "docker",
        "-q",
        "--tb=short",
        "--timeout=900",
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "--disable-warnings",
    ]


def test_acceptance_command_records_the_junit_report_when_requested() -> None:
    base = _module.build_acceptance_command()
    command = _module.build_acceptance_command(Path("/tmp/acceptance-junit.xml"))
    assert command[:-1] == base
    assert command[-1] == "--junitxml=/tmp/acceptance-junit.xml"


def test_parse_junit_summary_counts_outcomes(tmp_path: Path) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(_junit_xml(5, failures=1, errors=1, skipped=1), encoding="utf-8")
    assert _module.parse_junit_summary(report) == {
        "total": 5,
        "passed": 2,
        "failed": 1,
        "errors": 1,
        "skipped": 1,
    }


def test_parse_junit_summary_returns_none_for_a_missing_file(tmp_path: Path) -> None:
    assert _module.parse_junit_summary(tmp_path / "absent.xml") is None


def test_acceptance_env_sets_the_opt_in_flag_and_the_digest_pinned_image() -> None:
    environment = _module.build_acceptance_env(_IMAGE_A, base_env={"PATH": "/usr/bin", "KEEP": "1"})
    assert environment["KEEP"] == "1"
    assert environment[_module.ACCEPTANCE_FLAG] == "1"
    assert environment[_module.ACCEPTANCE_IMAGE_ENV] == _IMAGE_A
    assert environment[_module.ACCEPTANCE_IMAGE_ENV].endswith(f"@{_DIGEST_A}")


# --------------------------------------------------------------------------- #
# End-to-end verification with a fake runner
# --------------------------------------------------------------------------- #
def test_verification_passes_and_records_full_evidence() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2")
    result = _module.perform_verification(
        tag="v0.3.332-rc2",
        digest=_DIGEST_A,
        runner=runner,
        repo_root=Path("/repo"),
    )
    assert result.ok
    evidence = result.evidence
    assert evidence["tag"] == "v0.3.332-rc2"
    assert evidence["digest"] == _DIGEST_A
    assert evidence["tag_digest"] == _DIGEST_A
    assert evidence["image_ref"] == _IMAGE_A
    assert evidence["git_commit"] == "c0ffee1"
    assert evidence["contract"]["observed"] == {
        "entrypoint": ["/usr/bin/tini", "--"],
        "cmd": ["sleep", "infinity"],
    }
    assert evidence["contract"]["ok"] is True
    assert evidence["image_content"]["ran"] is True
    assert evidence["image_content"]["absent"] is True
    assert evidence["image_content"]["exit_code"] == 0
    assert evidence["acceptance"]["ran"] is True
    assert evidence["acceptance"]["exit_code"] == 0
    assert evidence["acceptance"]["summary"]["passed"] == 6
    assert not evidence["failures"]


def test_verification_runs_acceptance_with_the_opt_in_env_and_backend_cwd() -> None:
    runner = _happy_runner()
    _module.perform_verification(tag=None, digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    acceptance_calls = [call for call in runner.calls if _is_acceptance_command(call["argv"])]
    assert len(acceptance_calls) == 1
    call = acceptance_calls[0]
    assert call["env"][_module.ACCEPTANCE_FLAG] == "1"
    assert call["env"][_module.ACCEPTANCE_IMAGE_ENV] == _IMAGE_A
    assert call["cwd"] == Path("/repo/backend")
    assert any(part.startswith("--junitxml=") for part in call["argv"])
    for test in _module.ACCEPTANCE_TESTS:
        assert test in call["argv"]


def test_verification_rejects_a_tag_digest_mismatch_without_touching_the_image() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2")
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=_DIGEST_B, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert any(_DIGEST_A in failure for failure in result.failures)
    assert any(_DIGEST_B in failure for failure in result.failures)
    assert any("does not match" in failure for failure in result.failures)
    image_b_ref = f"{_REPO}@{_DIGEST_B}"
    # The mismatch short-circuits before any image work, so it fails on the
    # conflict itself rather than on a missing fake response for the digest.
    assert _argv(_module.image_present_command(image_b_ref)) not in runner.commands
    assert _argv(_module.image_pull_command(image_b_ref)) not in runner.commands
    assert _argv(_module.image_config_command(image_b_ref)) not in runner.commands
    assert not any(_is_acceptance_command(command) for command in runner.commands)
    assert result.evidence["acceptance"]["ran"] is False
    assert result.evidence["image_content"]["ran"] is False
    assert "mismatch" in result.evidence["acceptance"]["skipped_reason"]


def test_verification_fails_when_the_tag_cannot_be_resolved() -> None:
    responses = {
        _argv(_module.manifest_digest_command(_REPO, "v0.0.0-missing")): _result(1, stderr="manifest unknown"),
    }
    runner = FakeRunner(responses=responses, default=_result(127, stderr="unexpected command"))
    result = _module.perform_verification(tag="v0.0.0-missing", digest=None, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert any("could not resolve" in failure for failure in result.failures)
    assert result.evidence["digest"] is None
    assert result.evidence["image_ref"] is None


def test_contract_only_skips_the_acceptance_rig() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2")
    result = _module.perform_verification(
        tag="v0.3.332-rc2",
        digest=None,
        contract_only=True,
        runner=runner,
        repo_root=Path("/repo"),
    )
    assert result.ok
    assert result.evidence["acceptance"]["ran"] is False
    assert result.evidence["acceptance"]["exit_code"] is None
    assert "--contract-only" in result.evidence["acceptance"]["skipped_reason"]
    assert result.evidence["image_content"]["ran"] is False
    assert "--contract-only" in result.evidence["image_content"]["skipped_reason"]
    assert not any(_is_acceptance_command(command) for command in runner.commands)
    assert _argv(_module.image_content_command(_IMAGE_A)) not in runner.commands


def test_contract_failure_records_observed_values_and_skips_acceptance() -> None:
    runner = _happy_runner(tag="v0.3.332-rc1", config=_DEFECTIVE_RC1_CONFIG)
    result = _module.perform_verification(
        tag="v0.3.332-rc1",
        digest=None,
        runner=runner,
        repo_root=Path("/repo"),
    )
    assert not result.ok
    observed = result.evidence["contract"]["observed"]
    assert observed["entrypoint"] == ["/usr/bin/tini", "--", "sleep", "infinity"]
    assert observed["cmd"] is None
    assert result.evidence["contract"]["ok"] is False
    assert result.evidence["acceptance"]["ran"] is False
    assert "contract" in result.evidence["acceptance"]["skipped_reason"]
    assert result.evidence["image_content"]["ran"] is False
    assert "contract" in result.evidence["image_content"]["skipped_reason"]
    assert not any(_is_acceptance_command(command) for command in runner.commands)


def test_acceptance_failure_propagates_a_non_zero_exit() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2", acceptance_returncode=1)
    result = _module.perform_verification(
        tag="v0.3.332-rc2",
        digest=None,
        runner=runner,
        repo_root=Path("/repo"),
    )
    assert not result.ok
    assert result.evidence["acceptance"]["exit_code"] == 1
    assert any("acceptance rigs failed" in failure for failure in result.failures)


def test_verification_fails_when_fewer_tests_pass_than_expected() -> None:
    # `pytest -m docker -q` exits 0 for a renamed/removed/deselected test, so the
    # count assertion - not the exit code - is what catches a partial collection.
    # Five passing is the OLD script-mode-only count; the LLM-mode test is the
    # sixth, so a dropped LLM rig must fail here.
    runner = _happy_runner(tag="v0.3.332-rc2", junit_xml=_junit_xml(5))
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=None, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert result.evidence["acceptance"]["exit_code"] == 0
    assert result.evidence["acceptance"]["summary"]["passed"] == 5
    assert any("expected exactly 6" in failure for failure in result.failures)


def test_verification_fails_when_a_test_is_skipped() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2", junit_xml=_junit_xml(6, skipped=1))
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=None, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    summary = result.evidence["acceptance"]["summary"]
    assert summary["passed"] == 5
    assert summary["skipped"] == 1
    assert any("expected exactly 6" in failure for failure in result.failures)


def test_verification_fails_when_the_junit_report_is_missing() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2", junit_xml=None)
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=None, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert result.evidence["acceptance"]["summary"] is None
    assert any("no readable JUnit report" in failure for failure in result.failures)


def test_pull_is_used_only_when_the_image_is_absent_locally() -> None:
    image_ref = _IMAGE_A
    responses = {
        _argv(_module.manifest_digest_command(_REPO, "v0.3.332-rc2")): _result(0, stdout=json.dumps(_DIGEST_A)),
        _argv(_module.image_present_command(image_ref)): _result(1, stderr="No such image"),
        _argv(_module.image_pull_command(image_ref)): _result(0),
        _argv(_module.image_config_command(image_ref)): _result(0, stdout=json.dumps(_GOOD_CONFIG)),
        _argv(_module.image_content_command(image_ref)): _result(0, stdout="ABSENT\n"),
        _argv(_module.git_commit_command()): _result(0, stdout="c0ffee1\n"),
    }
    runner = FakeRunner(
        responses=responses,
        default=_result(127, stderr="unexpected command"),
        acceptance=_result(0),
        junit_xml=_JUNIT_SIX_PASSING,
    )
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=None, runner=runner, repo_root=Path("/repo"))
    assert result.ok
    assert _argv(_module.image_pull_command(image_ref)) in runner.commands
    assert not result.evidence["notes"]


def test_pull_failure_is_a_failure_and_the_image_is_not_inspected() -> None:
    image_ref = _IMAGE_A
    responses = {
        _argv(_module.image_present_command(image_ref)): _result(1, stderr="No such image"),
        _argv(_module.image_pull_command(image_ref)): _result(1, stderr="denied: requested access to the resource is denied"),
    }
    runner = FakeRunner(responses=responses, default=_result(127, stderr="unexpected command"))
    result = _module.perform_verification(tag=None, digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert any("could not pull" in failure for failure in result.failures)
    assert _argv(_module.image_config_command(image_ref)) not in runner.commands
    assert _argv(_module.image_content_command(image_ref)) not in runner.commands
    assert result.evidence["image_content"]["ran"] is False


# --------------------------------------------------------------------------- #
# CLI and evidence file
# --------------------------------------------------------------------------- #
def test_resolve_output_path_accepts_a_plain_relative_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    resolved = _module.resolve_output_path("air-gap-runner-verification.json")
    assert resolved == Path.cwd() / "air-gap-runner-verification.json"


def test_resolve_output_path_accepts_a_nested_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    resolved = _module.resolve_output_path("evidence/run.json")
    assert resolved == Path.cwd() / "evidence" / "run.json"


def test_resolve_output_path_stays_under_the_current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    resolved = _module.resolve_output_path("evidence/nested/run.json")
    assert resolved.is_relative_to(Path.cwd())


def test_resolve_output_path_rejects_an_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="must be relative"):
        _module.resolve_output_path(str(tmp_path / "air-gap-runner-verification.json"))


def test_resolve_output_path_rejects_a_parent_component(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match=r"'\.\.'"):
        _module.resolve_output_path("../escape.json")


def test_cli_rejects_an_absolute_output_before_verifying(tmp_path: Path) -> None:
    runner = _happy_runner()
    stderr = io.StringIO()
    exit_code = _module.main(
        ["--digest", _DIGEST_A, "--output", str(tmp_path / "air-gap-runner-verification.json")],
        runner=runner,
        stdout=io.StringIO(),
        stderr=stderr,
    )
    assert exit_code == 1
    assert "must be relative" in stderr.getvalue()
    assert not runner.commands


def test_cli_rejects_a_parent_component_before_verifying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = _happy_runner()
    stderr = io.StringIO()
    exit_code = _module.main(
        ["--digest", _DIGEST_A, "--output", "../escape.json"],
        runner=runner,
        stdout=io.StringIO(),
        stderr=stderr,
    )
    assert exit_code == 1
    assert "'..'" in stderr.getvalue()
    assert not runner.commands


def test_cli_writes_the_evidence_record_and_returns_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = _happy_runner(tag="v0.3.332-rc2")
    output = tmp_path / "evidence" / "air-gap-runner-verification.json"
    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = _module.main(
        ["--tag", "v0.3.332-rc2", "--digest", _DIGEST_A, "--output", "evidence/air-gap-runner-verification.json"],
        runner=runner,
        stdout=stdout,
        stderr=stderr,
    )
    assert exit_code == 0
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["schema"] == _module.EVIDENCE_SCHEMA
    assert record["ok"] is True
    assert record["image_ref"] == _IMAGE_A
    assert record["verified_at"].endswith("Z")
    assert "# Air-gap runner verification" in stdout.getvalue()
    assert "PASS" in stdout.getvalue()


def test_cli_returns_non_zero_and_still_writes_evidence_on_contract_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = _happy_runner(tag="v0.3.332-rc1", config=_DEFECTIVE_RC1_CONFIG)
    output = tmp_path / "air-gap-runner-verification.json"
    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = _module.main(
        ["--tag", "v0.3.332-rc1", "--output", "air-gap-runner-verification.json"],
        runner=runner,
        stdout=stdout,
        stderr=stderr,
    )
    assert exit_code == 1
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["ok"] is False
    assert record["contract"]["observed"]["entrypoint"] == ["/usr/bin/tini", "--", "sleep", "infinity"]
    assert "FAILED" in stderr.getvalue()
    assert "ENTRYPOINT embeds a keep-alive 'sleep'" in stderr.getvalue()


def test_cli_requires_a_tag_or_a_digest() -> None:
    with pytest.raises(SystemExit) as excinfo:
        _module.main([], runner=_happy_runner())
    assert excinfo.value.code == 2


def test_evidence_record_carries_every_required_field() -> None:
    runner = _happy_runner(tag="v0.3.332-rc2")
    result = _module.perform_verification(tag="v0.3.332-rc2", digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    required = {
        "schema",
        "verified_at",
        "ok",
        "tag",
        "digest",
        "image_ref",
        "git_commit",
        "contract",
        "image_content",
        "acceptance",
        "failures",
    }
    assert required.issubset(result.evidence.keys())
    assert {"ok", "expected", "observed", "failures"}.issubset(result.evidence["contract"].keys())
    assert {"ran", "command", "forbidden_paths", "exit_code", "absent"}.issubset(result.evidence["image_content"].keys())
    assert {"ran", "command", "environment", "exit_code", "expected_tests", "summary"}.issubset(result.evidence["acceptance"].keys())
    assert result.evidence["acceptance"]["summary"]["passed"] == _module.ACCEPTANCE_EXPECTED_TESTS


# --------------------------------------------------------------------------- #
# Image content (design section 7: no test-only artefacts baked into the image)
# --------------------------------------------------------------------------- #
def test_image_content_command_probes_the_injected_paths_absent() -> None:
    command = _module.image_content_command(_IMAGE_A)
    assert command[:9] == ["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", _IMAGE_A, "-c"]
    script = command[-1]
    for path in _module.FORBIDDEN_IMAGE_PATHS:
        assert path in script
    assert "ABSENT" in script


def test_image_content_forbidden_paths_cover_the_llm_mode_rig_injections() -> None:
    # These are the exact paths backend/tests/docker/test_air_gap_llm_mode.py
    # injects through context_files (_STUB_PATH, _CONFIG_PATH, _OBSERVER_PATH).
    assert "/home/user/stub/server.js" in _module.FORBIDDEN_IMAGE_PATHS
    assert "/home/user/.config/opencode/opencode.json" in _module.FORBIDDEN_IMAGE_PATHS
    assert "/home/user/observe.js" in _module.FORBIDDEN_IMAGE_PATHS


def test_image_content_pass_is_recorded_in_evidence() -> None:
    runner = _happy_runner()
    result = _module.perform_verification(tag=None, digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    assert result.ok
    image_content = result.evidence["image_content"]
    assert image_content["ran"] is True
    assert image_content["absent"] is True
    assert image_content["exit_code"] == 0
    assert image_content["forbidden_paths"] == list(_module.FORBIDDEN_IMAGE_PATHS)


def test_image_content_failure_fails_loudly_and_skips_acceptance() -> None:
    baked = _result(1, stdout="PRESENT /home/user/stub/server.js\n")
    runner = _happy_runner(image_content_result=baked)
    result = _module.perform_verification(tag=None, digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert result.evidence["image_content"]["absent"] is False
    assert result.evidence["image_content"]["exit_code"] == 1
    assert any("/home/user/stub/server.js" in failure for failure in result.failures)
    assert any("test-only air-gap artefact" in failure for failure in result.failures)
    assert result.evidence["acceptance"]["ran"] is False
    assert "image-content" in result.evidence["acceptance"]["skipped_reason"]


def test_image_content_probe_error_fails_loudly() -> None:
    # A docker run that cannot start the container must not read as "absent".
    broken = _result(125, stderr="docker: Error response from daemon: pull access denied")
    runner = _happy_runner(image_content_result=broken)
    result = _module.perform_verification(tag=None, digest=_DIGEST_A, runner=runner, repo_root=Path("/repo"))
    assert not result.ok
    assert result.evidence["image_content"]["absent"] is False
    assert any("test-only air-gap artefact" in failure for failure in result.failures)
    assert result.evidence["acceptance"]["ran"] is False
