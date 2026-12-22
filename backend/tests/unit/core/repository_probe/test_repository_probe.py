"""Unit tests for the named-stack repository probe (STACK-03)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.repository_probe import (
    PYTHON_UV_PYTEST_PROBE_METHOD,
    PYTHON_UV_PYTEST_STACK_ID,
    CommandRole,
    DeclineReason,
    DiscoveredCommand,
    ProbeOutcome,
    RepositoryProbeResult,
    probe_repository,
    probe_repository_path,
)
from farna.core.repository_probe import probe as probe_module

_STACK = PYTHON_UV_PYTEST_STACK_ID

_PYPROJECT_FULL = """\
[project]
name = "demo"
version = "0.1.0"
dependencies = ["pytest>=8.0"]

[dependency-groups]
dev = ["ruff>=0.5"]

[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.ruff]
line-length = 120
"""


def _observed(field: str, value: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.OBSERVED, value=value)


def _derived(field: str, value: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.DERIVED, value=value, method="test.method")


def _command(role: CommandRole, command: str) -> DiscoveredCommand:
    return DiscoveredCommand(
        role=role,
        command=command,
        provenance=ProvenanceRecord(
            field=f"{role.value}_command",
            provenance_class=ProvenanceClass.DERIVED,
            value=command,
            method=PYTHON_UV_PYTEST_PROBE_METHOD,
        ),
        evidence=(_observed(f"evidence.{role.value}", f"{role.value} observed"),),
    )


def _three_commands() -> tuple[DiscoveredCommand, DiscoveredCommand, DiscoveredCommand]:
    return (
        _command(CommandRole.TOOLCHAIN, "uv sync --frozen"),
        _command(CommandRole.TEST, "uv run pytest"),
        _command(CommandRole.LINT, "uv run ruff check ."),
    )


def _write_passing_repository(root: Path) -> None:
    (root / "pyproject.toml").write_text(_PYPROJECT_FULL, encoding="utf-8")
    (root / "uv.lock").write_text("", encoding="utf-8")


def test_probe_passes_and_records_discovered_commands_with_provenance() -> None:
    result = probe_repository(_STACK, {"pyproject.toml": _PYPROJECT_FULL, "uv.lock": ""})

    assert result.outcome is ProbeOutcome.PASS
    assert result.stack_id == _STACK
    assert result.stack_name == "Python with uv and pytest"
    assert result.reason_code is None
    assert result.reason is None
    by_role = {command.role: command for command in result.commands}
    assert set(by_role) == set(CommandRole)
    assert by_role[CommandRole.TOOLCHAIN].command == "uv sync --frozen"
    assert by_role[CommandRole.TEST].command == "uv run pytest"
    assert by_role[CommandRole.LINT].command == "uv run ruff check ."
    for command in result.commands:
        assert command.provenance.provenance_class is ProvenanceClass.DERIVED
        assert command.provenance.method == PYTHON_UV_PYTEST_PROBE_METHOD
        assert command.provenance.value == command.command
        assert command.evidence
        for record in command.evidence:
            assert record.provenance_class is ProvenanceClass.OBSERVED
    assert result.evidence
    for record in result.evidence:
        assert record.provenance_class is ProvenanceClass.OBSERVED


def test_probe_discovers_commands_from_tool_uv_pytest_ini_and_ruff_toml() -> None:
    result = probe_repository(
        _STACK,
        {
            "pyproject.toml": "[tool.uv]\npackage = true\n",
            "pytest.ini": "",
            "ruff.toml": "",
        },
    )

    assert result.outcome is ProbeOutcome.PASS
    by_role = {command.role: command for command in result.commands}
    assert by_role[CommandRole.TOOLCHAIN].command == "uv sync"
    evidence_fields = {record.field for record in result.evidence}
    assert "toolchain.uv.pyproject" in evidence_fields
    assert "test.pytest.ini" in evidence_fields
    assert "lint.ruff.toml" in evidence_fields


def test_probe_discovers_dot_ruff_and_optional_and_dev_dependency_groups() -> None:
    pyproject = """\
[project]
name = "demo"
version = "0.1.0"
optional-dependencies = { test = ["pytest>=8"] }

[tool.uv]
dev-dependencies = ["ruff>=0.5"]
"""
    result = probe_repository(_STACK, {"pyproject.toml": pyproject, "uv.lock": "", ".ruff.toml": ""})

    assert result.outcome is ProbeOutcome.PASS
    fields = {record.field for record in result.evidence}
    assert "test.pytest.dependency" in fields
    assert "lint.ruff.dependency" in fields
    assert "lint.ruff.dotfile" in fields


def test_probe_ignores_non_list_dependency_shapes() -> None:
    pyproject = """\
[project]
name = "demo"
dependencies = "pytest"
optional-dependencies = { test = "pytest" }

[dependency-groups]
dev = "ruff"

[tool.uv]
dev-dependencies = "pytest"
"""
    result = probe_repository(
        _STACK,
        {
            "pyproject.toml": pyproject,
            "uv.lock": "",
            "pytest.ini": "",
            "ruff.toml": "",
        },
    )

    assert result.outcome is ProbeOutcome.PASS
    fields = {record.field for record in result.evidence}
    assert "test.pytest.dependency" not in fields
    assert "lint.ruff.dependency" not in fields


def test_probe_handles_a_non_table_tool_section() -> None:
    result = probe_repository(
        _STACK,
        {
            "pyproject.toml": 'tool = "not-a-table"\n',
            "uv.lock": "",
            "pytest.ini": "",
            "ruff.toml": "",
        },
    )

    assert result.outcome is ProbeOutcome.PASS
    fields = {record.field for record in result.evidence}
    assert "test.pytest.ini" in fields
    assert "lint.ruff.toml" in fields


def test_probe_declines_with_named_reason_when_uv_toolchain_is_missing() -> None:
    pyproject = """\
[project]
dependencies = ["pytest>=8"]

[tool.ruff]
"""
    result = probe_repository(_STACK, {"pyproject.toml": pyproject})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.TOOLCHAIN_NOT_UV
    assert result.reason
    assert not result.commands
    assert result.evidence


def test_probe_declines_with_named_reason_when_pytest_is_missing() -> None:
    pyproject = """\
[tool.uv]

[tool.ruff]
"""
    result = probe_repository(_STACK, {"pyproject.toml": pyproject})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.TEST_TOOLING_NOT_PYTEST
    assert result.reason
    assert not result.commands


def test_probe_declines_with_named_reason_when_ruff_is_missing() -> None:
    pyproject = """\
[tool.uv]

[tool.pytest.ini_options]
"""
    result = probe_repository(_STACK, {"pyproject.toml": pyproject})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.LINT_TOOLING_NOT_FOUND
    assert result.reason
    assert not result.commands


def test_unrecognised_repository_declines_with_named_reason() -> None:
    result = probe_repository(_STACK, {"README.md": "# demo", "package.json": "{}"})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert not result.commands
    assert result.evidence


def test_invalid_pyproject_declines_with_named_reason() -> None:
    result = probe_repository(_STACK, {"pyproject.toml": "not = [valid"})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.PYPROJECT_INVALID
    assert result.reason
    assert not result.commands


def test_unknown_stack_declines_with_named_reason() -> None:
    result = probe_repository("rust-cargo", {})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.UNKNOWN_STACK
    assert result.stack_id == "rust-cargo"
    assert result.stack_name is None
    assert result.reason
    assert "rust-cargo" in result.reason
    assert not result.commands


def test_declared_stack_without_a_probe_declines_with_named_reason() -> None:
    result = probe_repository("typescript-pnpm-vitest", {})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.STACK_NOT_SUPPORTED
    assert result.stack_name == "TypeScript with pnpm and vitest"
    assert result.reason
    assert not result.commands


def test_probe_repository_path_declines_unknown_stack_before_reading_files(tmp_path: Path) -> None:
    result = probe_repository_path("rust-cargo", tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.UNKNOWN_STACK
    assert result.reason


def test_probe_repository_path_probes_a_real_directory(tmp_path: Path) -> None:
    _write_passing_repository(tmp_path)
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")

    result = probe_repository_path(_STACK, tmp_path, base_root=tmp_path)

    assert result.outcome is ProbeOutcome.PASS
    assert result.stack_id == _STACK


@pytest.mark.parametrize("base_root", [None, "   "])
def test_probe_repository_path_declines_when_no_base_root_is_configured(base_root: str | None, tmp_path: Path) -> None:
    _write_passing_repository(tmp_path)

    result = probe_repository_path(_STACK, tmp_path, base_root=base_root)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_PATH_NOT_ALLOWED
    assert result.reason
    assert "FARNA_CONTROL_REPOSITORY_PROBE_ROOT" in result.reason
    assert not result.commands


def test_resolve_stack_reuses_the_cached_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    probe_module._manifest.cache_clear()
    calls = 0
    real_load_manifest = probe_module.load_manifest

    def counting_load_manifest():
        nonlocal calls
        calls += 1
        return real_load_manifest()

    monkeypatch.setattr(probe_module, "load_manifest", counting_load_manifest)
    try:
        probe_repository(_STACK, {"pyproject.toml": _PYPROJECT_FULL, "uv.lock": ""})
        probe_repository(_STACK, {"pyproject.toml": _PYPROJECT_FULL, "uv.lock": ""})

        assert calls == 1
    finally:
        probe_module._manifest.cache_clear()


def test_probe_repository_path_declines_missing_directory(tmp_path: Path) -> None:
    result = probe_repository_path(_STACK, tmp_path / "absent", base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_NOT_FOUND
    assert result.reason


def test_probe_repository_path_declines_empty_path(tmp_path: Path) -> None:
    result = probe_repository_path(_STACK, "   ", base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_NOT_FOUND
    assert result.reason


@pytest.mark.parametrize(
    "error",
    [
        OSError("path too long"),
        RuntimeError("could not determine home directory"),
        ValueError("embedded null character in path"),
    ],
)
def test_probe_repository_path_declines_a_path_that_cannot_be_resolved(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    tmp_path: Path,
) -> None:
    original_resolve = Path.resolve

    def failing_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if str(self).endswith("bad-repository-path"):
            raise error
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", failing_resolve)

    result = probe_repository_path(_STACK, "bad-repository-path", base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_NOT_FOUND
    assert result.reason


def test_probe_repository_path_declines_an_unresolvable_configured_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_resolve = Path.resolve

    def failing_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if str(self) == "bad-root":
            raise OSError("bad root")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", failing_resolve)

    result = probe_repository_path(_STACK, tmp_path, base_root="bad-root")

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_PATH_NOT_ALLOWED
    assert result.reason


def test_probe_repository_path_enforces_configured_base_root(tmp_path: Path) -> None:
    root = tmp_path / "repos"
    repo = root / "demo"
    repo.mkdir(parents=True)
    _write_passing_repository(repo)
    _write_passing_repository(tmp_path)

    allowed = probe_repository_path(_STACK, repo, base_root=root)
    outside = probe_repository_path(_STACK, tmp_path, base_root=root)

    assert allowed.outcome is ProbeOutcome.PASS
    assert outside.outcome is ProbeOutcome.DECLINE
    assert outside.reason_code is DeclineReason.REPOSITORY_PATH_NOT_ALLOWED
    assert outside.reason


def test_probe_repository_path_declines_unreadable_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_bytes(b"\xff\xfe")

    result = probe_repository_path(_STACK, tmp_path, base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.PYPROJECT_INVALID
    assert result.reason


def test_probe_repository_path_declines_oversized_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT_FULL, encoding="utf-8")
    monkeypatch.setattr(probe_module, "MAX_CONFIG_FILE_BYTES", 4)

    result = probe_repository_path(_STACK, tmp_path, base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.PYPROJECT_INVALID
    assert result.reason


def test_probe_repository_path_ignores_a_probe_file_whose_resolve_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT_FULL, encoding="utf-8")
    original_resolve = Path.resolve

    def flaky_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if self.name == "pyproject.toml":
            raise OSError("unreadable")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)

    result = probe_repository_path(_STACK, tmp_path, base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason


def test_probe_repository_path_ignores_a_probe_file_resolving_outside_the_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT_FULL, encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.toml"
    outside.write_text(_PYPROJECT_FULL, encoding="utf-8")
    original_resolve = Path.resolve

    def escaping_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if self.name == "pyproject.toml":
            return outside
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", escaping_resolve)

    result = probe_repository_path(_STACK, tmp_path, base_root=tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason


def test_probe_repository_path_ignores_a_symlinked_probe_file_pointing_outside_the_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "uv.lock").write_text("", encoding="utf-8")
    outside = tmp_path / "outside-pyproject.toml"
    outside.write_text(_PYPROJECT_FULL, encoding="utf-8")
    try:
        (repo / "pyproject.toml").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create file symlinks")

    result = probe_repository_path(_STACK, repo, base_root=repo)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "role": CommandRole.TEST,
            "command": "uv run pytest",
            "provenance": ProvenanceRecord(field="test_command", provenance_class=ProvenanceClass.OBSERVED, value="uv run pytest"),
            "evidence": (_observed("evidence.test", "test observed"),),
        },
        {
            "role": CommandRole.TEST,
            "command": "uv run pytest",
            "provenance": _derived("test_command", "other command"),
            "evidence": (_observed("evidence.test", "test observed"),),
        },
        {
            "role": CommandRole.TEST,
            "command": "uv run pytest",
            "provenance": _derived("test_command", "uv run pytest"),
            "evidence": (),
        },
        {
            "role": CommandRole.TEST,
            "command": "uv run pytest",
            "provenance": _derived("test_command", "uv run pytest"),
            "evidence": (_derived("evidence.test", "not observed"),),
        },
    ],
)
def test_discovered_command_rejects_inconsistent_provenance(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DiscoveredCommand(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"reason_code": DeclineReason.UNKNOWN_STACK},
        {"reason": "not allowed on a pass"},
        {"commands": ()},
        {"commands": _three_commands()[:2]},
        {"evidence": (_derived("probe.evidence", "not observed"),)},
    ],
)
def test_pass_result_rejects_inconsistent_fields(overrides: dict[str, Any]) -> None:
    payload: dict[str, Any] = {
        "outcome": ProbeOutcome.PASS,
        "stack_id": _STACK,
        "commands": _three_commands(),
    }
    payload.update(overrides)

    with pytest.raises(ValidationError):
        RepositoryProbeResult(**payload)


@pytest.mark.parametrize(
    "overrides",
    [
        {"reason_code": None},
        {"reason": None},
        {"reason": "   "},
        {"commands": _three_commands()},
        {"evidence": (_derived("probe.evidence", "not observed"),)},
    ],
)
def test_decline_result_rejects_inconsistent_fields(overrides: dict[str, Any]) -> None:
    payload: dict[str, Any] = {
        "outcome": ProbeOutcome.DECLINE,
        "stack_id": _STACK,
        "reason_code": DeclineReason.REPOSITORY_UNRECOGNISED,
        "reason": "The repository is not recognised.",
    }
    payload.update(overrides)

    with pytest.raises(ValidationError):
        RepositoryProbeResult(**payload)
