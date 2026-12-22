"""Repository probe for named supported stack tuples (STACK-03).

The probe answers one question for a named stack tuple: does this repository
match the tuple, and if so which toolchain, lint and test commands can be
discovered from its own configuration files? It never guesses and never claims
support for a repository outside the named stack tuples:

* Only stack tuple ids declared in the pinned version manifest are accepted. An
  unknown id declines with the ``unknown_stack`` reason.
* A declared tuple with no probe implementation declines with the
  ``stack_not_supported`` reason; there is no generic fallback probe.
* The Beta proof tuple ``python-uv-pytest`` inspects only its fixed root-level
  configuration files. A repository missing any required marker declines with a
  named reason instead of inventing a command.

Every discovered command is recorded with a derived provenance record naming the
probe method, plus the observed repository facts that back the derivation. A
command is never recorded as observed, and an unavailable command is never
zero-filled: a missing tool is a decline, not an empty or estimated command.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.version_manifest import StackTuple, VersionManifest, load_manifest

PYTHON_UV_PYTEST_STACK_ID: Final[str] = "python-uv-pytest"
PYTHON_UV_PYTEST_PROBE_METHOD: Final[str] = "repository_probe.python-uv-pytest.v1"
MAX_CONFIG_FILE_BYTES: Final[int] = 1_048_576
_PYPROJECT_TOML: Final[str] = "pyproject.toml"
_UV_LOCK: Final[str] = "uv.lock"
_PYTEST_INI: Final[str] = "pytest.ini"
_RUFF_TOML: Final[str] = "ruff.toml"
_RUFF_DOT_TOML: Final[str] = ".ruff.toml"
PROBE_RELEVANT_FILES: Final[tuple[str, ...]] = (
    _PYPROJECT_TOML,
    _UV_LOCK,
    _PYTEST_INI,
    _RUFF_TOML,
    _RUFF_DOT_TOML,
)

_REQUIREMENT_SPLIT = re.compile(r"[<>=!~;\[\s@]")


class ProbeOutcome(StrEnum):
    """Closed set of repository probe outcomes."""

    PASS = "pass"
    DECLINE = "decline"


class DeclineReason(StrEnum):
    """Stable named reasons a repository probe can decline."""

    UNKNOWN_STACK = "unknown_stack"
    STACK_NOT_SUPPORTED = "stack_not_supported"
    REPOSITORY_NOT_FOUND = "repository_not_found"
    REPOSITORY_PATH_NOT_ALLOWED = "repository_path_not_allowed"
    REPOSITORY_UNRECOGNISED = "repository_unrecognised"
    PYPROJECT_INVALID = "pyproject_invalid"
    TOOLCHAIN_NOT_UV = "toolchain_not_uv"
    TEST_TOOLING_NOT_PYTEST = "test_tooling_not_pytest"
    LINT_TOOLING_NOT_FOUND = "lint_tooling_not_found"


class CommandRole(StrEnum):
    """The three commands a passing probe discovers."""

    TOOLCHAIN = "toolchain"
    LINT = "lint"
    TEST = "test"


class DiscoveredCommand(BaseModel):
    """One discovered command with its derived provenance and observed evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: CommandRole
    command: str = Field(min_length=1)
    provenance: ProvenanceRecord
    evidence: tuple[ProvenanceRecord, ...]

    @model_validator(mode="after")
    def _validate_command(self) -> DiscoveredCommand:
        if self.provenance.provenance_class is not ProvenanceClass.DERIVED:
            raise ValueError("a discovered command must carry derived provenance, never observed or estimated provenance")
        if self.provenance.value != self.command:
            raise ValueError("a discovered command's provenance value must equal the command")
        if not self.evidence:
            raise ValueError("a discovered command must record the observed evidence that backs it")
        for record in self.evidence:
            if record.provenance_class is not ProvenanceClass.OBSERVED:
                raise ValueError("command evidence must carry observed provenance")
        return self


class RepositoryProbeResult(BaseModel):
    """The outcome of probing a repository for a named stack tuple."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: ProbeOutcome
    stack_id: str = Field(min_length=1)
    stack_name: str | None = None
    reason_code: DeclineReason | None = None
    reason: str | None = None
    commands: tuple[DiscoveredCommand, ...] = ()
    evidence: tuple[ProvenanceRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_result(self) -> RepositoryProbeResult:
        if self.outcome is ProbeOutcome.PASS:
            self._validate_pass()
            return self
        self._validate_decline()
        return self

    def _validate_pass(self) -> None:
        if self.reason_code is not None:
            raise ValueError("a passing probe result must not carry a decline reason code")
        if self.reason is not None:
            raise ValueError("a passing probe result must not carry a decline reason")
        if not self.commands:
            raise ValueError("a passing probe result must record discovered commands")
        roles = {command.role for command in self.commands}
        if roles != set(CommandRole):
            raise ValueError("a passing probe result must discover the toolchain, lint and test commands")
        for record in self.evidence:
            if record.provenance_class is not ProvenanceClass.OBSERVED:
                raise ValueError("probe evidence must carry observed provenance")

    def _validate_decline(self) -> None:
        if self.reason_code is None:
            raise ValueError("a declining probe result must carry a named reason code")
        if self.reason is None or not self.reason.strip():
            raise ValueError("a declining probe result must carry a named reason")
        if self.commands:
            raise ValueError("a declining probe result must not record commands")
        for record in self.evidence:
            if record.provenance_class is not ProvenanceClass.OBSERVED:
                raise ValueError("probe evidence must carry observed provenance")


ProbeImplementation = Callable[[StackTuple, Mapping[str, str]], RepositoryProbeResult]


def _observed(field: str, value: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.OBSERVED, value=value)


def _decline(
    stack_id: str,
    stack_name: str | None,
    reason_code: DeclineReason,
    reason: str,
    *,
    evidence: tuple[ProvenanceRecord, ...] = (),
) -> RepositoryProbeResult:
    return RepositoryProbeResult(
        outcome=ProbeOutcome.DECLINE,
        stack_id=stack_id,
        stack_name=stack_name,
        reason_code=reason_code,
        reason=reason,
        commands=(),
        evidence=evidence,
    )


def _discovered(role: CommandRole, command: str, evidence: tuple[ProvenanceRecord, ...]) -> DiscoveredCommand:
    return DiscoveredCommand(
        role=role,
        command=command,
        provenance=ProvenanceRecord(
            field=f"{role.value}_command",
            provenance_class=ProvenanceClass.DERIVED,
            value=command,
            method=PYTHON_UV_PYTEST_PROBE_METHOD,
        ),
        evidence=evidence,
    )


def _passed(stack: StackTuple, commands: tuple[DiscoveredCommand, ...]) -> RepositoryProbeResult:
    evidence = tuple(record for command in commands for record in command.evidence)
    return RepositoryProbeResult(
        outcome=ProbeOutcome.PASS,
        stack_id=stack.id,
        stack_name=stack.name,
        commands=commands,
        evidence=evidence,
    )


def _requirement_name(raw: str) -> str:
    return _REQUIREMENT_SPLIT.split(raw.strip(), maxsplit=1)[0].lower()


def _dependency_entries(entries: object) -> list[object]:
    if isinstance(entries, list):
        return list(entries)
    return []


def _dependency_group_entries(groups: object) -> list[object]:
    if not isinstance(groups, dict):
        return []
    entries: list[object] = []
    for values in groups.values():
        entries.extend(_dependency_entries(values))
    return entries


def _dependency_groups(pyproject: dict[str, Any]) -> list[object]:
    groups: list[object] = []
    project = pyproject.get("project")
    if isinstance(project, dict):
        groups.extend(_dependency_entries(project.get("dependencies")))
        groups.extend(_dependency_group_entries(project.get("optional-dependencies")))
    groups.extend(_dependency_group_entries(pyproject.get("dependency-groups")))
    tool = pyproject.get("tool")
    if isinstance(tool, dict):
        uv = tool.get("uv")
        if isinstance(uv, dict):
            groups.extend(_dependency_entries(uv.get("dev-dependencies")))
    return groups


def _declares_dependency(pyproject: dict[str, Any], name: str) -> bool:
    return any(isinstance(entry, str) and _requirement_name(entry) == name for entry in _dependency_groups(pyproject))


def _uv_evidence(files: Mapping[str, str], tool_table: dict[str, Any]) -> list[ProvenanceRecord]:
    evidence: list[ProvenanceRecord] = []
    if _UV_LOCK in files:
        evidence.append(_observed("toolchain.uv.lock", "uv.lock present"))
    if isinstance(tool_table.get("uv"), dict):
        evidence.append(_observed("toolchain.uv.pyproject", "pyproject.toml declares [tool.uv]"))
    return evidence


def _pytest_evidence(files: Mapping[str, str], pyproject: dict[str, Any], tool_table: dict[str, Any]) -> list[ProvenanceRecord]:
    evidence: list[ProvenanceRecord] = []
    if "pytest" in tool_table:
        evidence.append(_observed("test.pytest.pyproject", "pyproject.toml declares [tool.pytest]"))
    if _PYTEST_INI in files:
        evidence.append(_observed("test.pytest.ini", "pytest.ini present"))
    if _declares_dependency(pyproject, "pytest"):
        evidence.append(_observed("test.pytest.dependency", "pyproject.toml declares the pytest dependency"))
    return evidence


def _ruff_evidence(files: Mapping[str, str], pyproject: dict[str, Any], tool_table: dict[str, Any]) -> list[ProvenanceRecord]:
    evidence: list[ProvenanceRecord] = []
    if "ruff" in tool_table:
        evidence.append(_observed("lint.ruff.pyproject", "pyproject.toml declares [tool.ruff]"))
    if _RUFF_TOML in files:
        evidence.append(_observed("lint.ruff.toml", "ruff.toml present"))
    if _RUFF_DOT_TOML in files:
        evidence.append(_observed("lint.ruff.dotfile", ".ruff.toml present"))
    if _declares_dependency(pyproject, "ruff"):
        evidence.append(_observed("lint.ruff.dependency", "pyproject.toml declares the ruff dependency"))
    return evidence


def _probe_python_uv_pytest(stack: StackTuple, files: Mapping[str, str]) -> RepositoryProbeResult:
    pyproject_text = files.get(_PYPROJECT_TOML)
    if pyproject_text is None:
        evidence = (_observed("repository.pyproject", "pyproject.toml not present"),)
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.REPOSITORY_UNRECOGNISED,
            "The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.",
            evidence=evidence,
        )
    try:
        pyproject = tomllib.loads(pyproject_text)
    except tomllib.TOMLDecodeError:
        evidence = (_observed("repository.pyproject", "pyproject.toml is not valid TOML"),)
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.PYPROJECT_INVALID,
            "The repository's pyproject.toml is not valid TOML, so the stack could not be verified.",
            evidence=evidence,
        )

    tool = pyproject.get("tool")
    tool_table: dict[str, Any] = tool if isinstance(tool, dict) else {}

    uv_evidence = _uv_evidence(files, tool_table)
    if not uv_evidence:
        evidence = (_observed("toolchain.uv", "no uv.lock and no [tool.uv] in pyproject.toml"),)
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.TOOLCHAIN_NOT_UV,
            "The repository does not declare uv (no uv.lock and no [tool.uv] in pyproject.toml), so it does not match the Python with uv and pytest stack.",
            evidence=evidence,
        )
    uv_command = "uv sync --frozen" if _UV_LOCK in files else "uv sync"

    pytest_evidence = _pytest_evidence(files, pyproject, tool_table)
    if not pytest_evidence:
        evidence = (_observed("test.pytest", "no pytest config or dependency in the repository"),)
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.TEST_TOOLING_NOT_PYTEST,
            "The repository does not declare pytest in pyproject.toml or pytest.ini, so it does not match the Python with uv and pytest stack.",
            evidence=evidence,
        )

    ruff_evidence = _ruff_evidence(files, pyproject, tool_table)
    if not ruff_evidence:
        evidence = (_observed("lint.ruff", "no ruff config or dependency in the repository"),)
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.LINT_TOOLING_NOT_FOUND,
            "The repository does not declare the ruff lint tool in pyproject.toml or a ruff config file, so the lint command could not be discovered.",
            evidence=evidence,
        )

    commands = (
        _discovered(CommandRole.TOOLCHAIN, uv_command, tuple(uv_evidence)),
        _discovered(CommandRole.TEST, "uv run pytest", tuple(pytest_evidence)),
        _discovered(CommandRole.LINT, "uv run ruff check .", tuple(ruff_evidence)),
    )
    return _passed(stack, commands)


_PROBE_IMPLEMENTATIONS: Final[dict[str, ProbeImplementation]] = {
    PYTHON_UV_PYTEST_STACK_ID: _probe_python_uv_pytest,
}


def probe_repository(stack_id: str, files: Mapping[str, str]) -> RepositoryProbeResult:
    """Probe an in-memory repository snapshot for the named stack tuple.

    ``files`` maps repository-relative POSIX paths to text content. Only the
    root-level files named in ``PROBE_RELEVANT_FILES`` are inspected, and only
    ``pyproject.toml`` content is parsed; the other entries act as presence
    markers.
    """
    resolved = _resolve_stack(stack_id)
    if isinstance(resolved, RepositoryProbeResult):
        return resolved
    stack, implementation = resolved
    return implementation(stack, files)


@lru_cache(maxsize=1)
def _manifest() -> VersionManifest:
    return load_manifest()


def _resolve_stack(stack_id: str) -> tuple[StackTuple, ProbeImplementation] | RepositoryProbeResult:
    manifest = _manifest()
    stack = next((candidate for candidate in manifest.supported_stacks if candidate.id == stack_id), None)
    if stack is None:
        declared = ", ".join(candidate.id for candidate in manifest.supported_stacks)
        return _decline(
            stack_id,
            None,
            DeclineReason.UNKNOWN_STACK,
            f"Stack {stack_id!r} is not a declared stack tuple; declared stack tuples are: {declared}.",
        )
    implementation = _PROBE_IMPLEMENTATIONS.get(stack.id)
    if implementation is None:
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.STACK_NOT_SUPPORTED,
            f"The {stack.name} stack tuple has no repository probe yet; only the Python with uv and pytest stack tuple can be probed.",
        )
    return stack, implementation


def _contained_file(root: Path, name: str) -> Path | None:
    candidate = root / name
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not resolved.is_relative_to(root):
        return None
    if not resolved.is_file():
        return None
    return resolved


def _read_probe_files(root: Path) -> tuple[dict[str, str], str | None]:
    files: dict[str, str] = {}
    pyproject_path = _contained_file(root, _PYPROJECT_TOML)
    if pyproject_path is not None:
        try:
            if pyproject_path.stat().st_size > MAX_CONFIG_FILE_BYTES:
                return files, "The repository's pyproject.toml exceeds the repository probe size limit, so the stack could not be verified."
            files[_PYPROJECT_TOML] = pyproject_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return files, "The repository's pyproject.toml could not be read as UTF-8 text, so the stack could not be verified."
    for name in (_UV_LOCK, _PYTEST_INI, _RUFF_TOML, _RUFF_DOT_TOML):
        if _contained_file(root, name) is not None:
            files[name] = ""
    return files, None


def probe_repository_path(
    stack_id: str,
    repository_path: str | Path,
    *,
    base_root: str | Path | None = None,
) -> RepositoryProbeResult:
    """Probe a repository directory for the named stack tuple.

    Only the fixed root-level probe files are read. ``base_root`` is required:
    when it is not configured the probe fails closed with
    ``repository_path_not_allowed``, and the resolved repository path must stay
    inside the configured root. A symlinked probe file that resolves outside
    the repository is ignored.
    """
    resolved = _resolve_stack(stack_id)
    if isinstance(resolved, RepositoryProbeResult):
        return resolved
    stack, implementation = resolved
    raw_path = str(repository_path).strip()
    if not raw_path:
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.REPOSITORY_NOT_FOUND,
            "The repository path is empty; provide the path to a repository directory.",
        )
    if base_root is None or not str(base_root).strip():
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.REPOSITORY_PATH_NOT_ALLOWED,
            "No repository probe root is configured; set FARNA_CONTROL_REPOSITORY_PROBE_ROOT to a directory before probing a repository path.",
        )
    try:
        candidate = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.REPOSITORY_NOT_FOUND,
            "The repository path could not be resolved; provide a valid path to a repository directory.",
        )
    if base_root is not None:
        try:
            root = Path(str(base_root)).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return _decline(
                stack.id,
                stack.name,
                DeclineReason.REPOSITORY_PATH_NOT_ALLOWED,
                "The configured repository probe root could not be resolved.",
            )
        if not candidate.is_relative_to(root):
            return _decline(
                stack.id,
                stack.name,
                DeclineReason.REPOSITORY_PATH_NOT_ALLOWED,
                "The repository path is outside the configured repository probe root.",
            )
    if not candidate.is_dir():
        return _decline(
            stack.id,
            stack.name,
            DeclineReason.REPOSITORY_NOT_FOUND,
            "The repository path does not exist or is not a directory.",
        )
    files, problem = _read_probe_files(candidate)
    if problem is not None:
        return _decline(stack.id, stack.name, DeclineReason.PYPROJECT_INVALID, problem)
    return implementation(stack, files)


__all__ = [
    "MAX_CONFIG_FILE_BYTES",
    "PROBE_RELEVANT_FILES",
    "PYTHON_UV_PYTEST_PROBE_METHOD",
    "PYTHON_UV_PYTEST_STACK_ID",
    "CommandRole",
    "DeclineReason",
    "DiscoveredCommand",
    "ProbeOutcome",
    "RepositoryProbeResult",
    "probe_repository",
    "probe_repository_path",
]
