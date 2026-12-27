"""Unit tests for the named-stack repository probe (STACK-03)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.repository_probe import (
    PYTHON_UV_PYTEST_PROBE_METHOD,
    PYTHON_UV_PYTEST_STACK_ID,
    TYPESCRIPT_PNPM_VITEST_PROBE_METHOD,
    TYPESCRIPT_PNPM_VITEST_STACK_ID,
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
_TYPESCRIPT_STACK = TYPESCRIPT_PNPM_VITEST_STACK_ID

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


def test_declared_stack_without_a_probe_declines_with_named_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(probe_module._PROBE_IMPLEMENTATIONS, _TYPESCRIPT_STACK)
    result = probe_repository(_TYPESCRIPT_STACK, {})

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

    result = probe_repository_path(_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.PASS
    assert result.stack_id == _STACK


def test_probe_repository_path_declines_missing_directory(tmp_path: Path) -> None:
    result = probe_repository_path(_STACK, tmp_path / "absent")

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_NOT_FOUND
    assert result.reason


def test_probe_repository_path_declines_empty_path() -> None:
    result = probe_repository_path(_STACK, "   ")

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
) -> None:
    original_resolve = Path.resolve

    def failing_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if str(self).endswith("bad-repository-path"):
            raise error
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", failing_resolve)

    result = probe_repository_path(_STACK, "bad-repository-path")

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

    result = probe_repository_path(_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.PYPROJECT_INVALID
    assert result.reason


def test_probe_repository_path_declines_oversized_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT_FULL, encoding="utf-8")
    monkeypatch.setattr(probe_module, "MAX_CONFIG_FILE_BYTES", 4)

    result = probe_repository_path(_STACK, tmp_path)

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

    result = probe_repository_path(_STACK, tmp_path)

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

    result = probe_repository_path(_STACK, tmp_path)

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

    result = probe_repository_path(_STACK, repo)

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


_TYPESCRIPT_PACKAGE_JSON = json.dumps(
    {
        "name": "demo",
        "packageManager": "pnpm@12.30.1",
        "devDependencies": {
            "eslint": "^10.10.0",
            "typescript": "npm:@typescript/typescript6@^6.0.2",
            "vitest": "^5.0.0",
        },
    },
)


def test_typescript_probe_passes_and_records_discovered_commands_with_provenance() -> None:
    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": _TYPESCRIPT_PACKAGE_JSON, "pnpm-lock.yaml": ""})

    assert result.outcome is ProbeOutcome.PASS
    assert result.stack_id == _TYPESCRIPT_STACK
    assert result.stack_name == "TypeScript with pnpm and vitest"
    assert result.reason_code is None
    assert result.reason is None
    by_role = {command.role: command for command in result.commands}
    assert set(by_role) == set(CommandRole)
    assert by_role[CommandRole.TOOLCHAIN].command == "pnpm install --frozen-lockfile"
    assert by_role[CommandRole.TEST].command == "pnpm exec vitest run"
    assert by_role[CommandRole.LINT].command == "pnpm exec eslint ."
    for command in result.commands:
        assert command.provenance.provenance_class is ProvenanceClass.DERIVED
        assert command.provenance.method == TYPESCRIPT_PNPM_VITEST_PROBE_METHOD
        assert command.provenance.value == command.command
        assert command.evidence
        for record in command.evidence:
            assert record.provenance_class is ProvenanceClass.OBSERVED
    assert result.evidence
    for record in result.evidence:
        assert record.provenance_class is ProvenanceClass.OBSERVED


def test_typescript_probe_discovers_commands_from_config_files_without_lockfile() -> None:
    package = json.dumps({"name": "demo", "packageManager": "pnpm@12.30.1"})

    result = probe_repository(
        _TYPESCRIPT_STACK,
        {
            "package.json": package,
            "tsconfig.json": "",
            "vitest.config.ts": "",
            "eslint.config.mjs": "",
        },
    )

    assert result.outcome is ProbeOutcome.PASS
    by_role = {command.role: command for command in result.commands}
    assert by_role[CommandRole.TOOLCHAIN].command == "pnpm install"
    evidence_fields = {record.field for record in result.evidence}
    assert "toolchain.pnpm.package_manager" in evidence_fields
    assert "language.typescript.config" in evidence_fields
    assert "test.vitest.config" in evidence_fields
    assert "lint.eslint.config" in evidence_fields


def test_typescript_probe_discovers_dependency_evidence_from_package_dependency_sections() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "dependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2"},
            "peerDependencies": {"vitest": "^5.0.0"},
            "optionalDependencies": {"eslint": "^10.10.0"},
            "packageManager": "pnpm@12.30.1",
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "pnpm-lock.yaml": ""})

    assert result.outcome is ProbeOutcome.PASS
    fields = {record.field for record in result.evidence}
    assert "language.typescript.dependency" in fields
    assert "test.vitest.dependency" in fields
    assert "lint.eslint.dependency" in fields


def test_typescript_probe_accepts_a_tsconfig_without_a_typescript_dependency() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "devDependencies": {"eslint": "^10.10.0", "vitest": "^5.0.0"},
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "pnpm-lock.yaml": "", "tsconfig.json": ""})

    assert result.outcome is ProbeOutcome.PASS
    fields = {record.field for record in result.evidence}
    assert "language.typescript.config" in fields
    assert "language.typescript.dependency" not in fields


def test_typescript_probe_declines_with_named_reason_when_typescript_is_missing() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "devDependencies": {"eslint": "^10.10.0", "vitest": "^5.0.0"},
        },
    )

    result = probe_repository(
        _TYPESCRIPT_STACK,
        {
            "package.json": package,
            "pnpm-lock.yaml": "",
            "vitest.config.ts": "",
            "eslint.config.mjs": "",
        },
    )

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "typescript" in result.reason
    assert "tsconfig.json" in result.reason
    assert not result.commands
    fields = {record.field for record in result.evidence}
    assert fields == {"language.typescript"}


@pytest.mark.parametrize(
    ("files", "expected_reason"),
    [
        ({}, "no package.json"),
        ({"package.json": "not-json"}, "not valid JSON"),
        ({"package.json": "[]"}, "not a JSON object"),
    ],
)
def test_typescript_probe_declines_unrecognised_package_json(files: dict[str, str], expected_reason: str) -> None:
    result = probe_repository(_TYPESCRIPT_STACK, files)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert expected_reason in result.reason
    assert not result.commands


def test_typescript_probe_declines_with_named_reason_when_pnpm_toolchain_is_missing() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "devDependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2", "vitest": "^5.0.0", "eslint": "^10.10.0"},
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "vitest.config.ts": "", "eslint.config.mjs": ""})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "pnpm" in result.reason
    assert not result.commands


def test_typescript_probe_declines_with_named_reason_when_vitest_is_missing() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "devDependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2", "eslint": "^10.10.0"},
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "pnpm-lock.yaml": "", "eslint.config.mjs": ""})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "vitest" in result.reason
    assert not result.commands


def test_typescript_probe_declines_when_only_a_plain_vite_config_is_present() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "devDependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2", "eslint": "^10.10.0"},
        },
    )

    result = probe_repository(
        _TYPESCRIPT_STACK,
        {"package.json": package, "pnpm-lock.yaml": "", "vite.config.ts": "", "eslint.config.mjs": ""},
    )

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "vitest" in result.reason
    assert not result.commands


def test_typescript_probe_declines_with_named_reason_when_eslint_is_missing() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "devDependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2", "vitest": "^5.0.0"},
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "pnpm-lock.yaml": "", "vitest.config.ts": ""})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.LINT_TOOLING_NOT_FOUND
    assert result.reason
    assert "eslint" in result.reason
    assert not result.commands


def test_typescript_probe_ignores_non_object_dependency_shapes() -> None:
    package = json.dumps(
        {
            "name": "demo",
            "packageManager": "pnpm@12.30.1",
            "peerDependencies": {"typescript": "npm:@typescript/typescript6@^6.0.2"},
            "dependencies": "vitest",
            "devDependencies": ["eslint"],
        },
    )

    result = probe_repository(_TYPESCRIPT_STACK, {"package.json": package, "pnpm-lock.yaml": ""})

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "vitest" in result.reason


def test_probe_repository_path_probes_a_real_typescript_directory(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(_TYPESCRIPT_PACKAGE_JSON, encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("", encoding="utf-8")
    (tmp_path / "eslint.config.mjs").write_text("", encoding="utf-8")

    result = probe_repository_path(_TYPESCRIPT_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.PASS
    assert result.stack_id == _TYPESCRIPT_STACK
    by_role = {command.role: command for command in result.commands}
    assert by_role[CommandRole.TOOLCHAIN].command == "pnpm install --frozen-lockfile"
    assert by_role[CommandRole.LINT].command == "pnpm exec eslint ."
    fields = {record.field for record in result.evidence}
    assert "language.typescript.dependency" in fields
    assert "language.typescript.config" in fields


def test_probe_repository_path_declines_a_javascript_directory_without_typescript(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "packageManager": "pnpm@12.30.1",
                "devDependencies": {"eslint": "^10.10.0", "vitest": "^5.0.0"},
            },
        ),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (tmp_path / "vitest.config.ts").write_text("", encoding="utf-8")
    (tmp_path / "eslint.config.mjs").write_text("", encoding="utf-8")

    result = probe_repository_path(_TYPESCRIPT_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "typescript" in result.reason
    assert not result.commands


def test_probe_repository_path_declines_unreadable_typescript_package_json(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_bytes(b"\xff\xfe")

    result = probe_repository_path(_TYPESCRIPT_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "package.json" in result.reason


def test_probe_repository_path_declines_oversized_typescript_package_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "package.json").write_text(_TYPESCRIPT_PACKAGE_JSON, encoding="utf-8")
    monkeypatch.setattr(probe_module, "MAX_CONFIG_FILE_BYTES", 4)

    result = probe_repository_path(_TYPESCRIPT_STACK, tmp_path)

    assert result.outcome is ProbeOutcome.DECLINE
    assert result.reason_code is DeclineReason.REPOSITORY_UNRECOGNISED
    assert result.reason
    assert "package.json" in result.reason
