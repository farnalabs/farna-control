from __future__ import annotations

import asyncio
import inspect
import math
import posixpath
import re
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.code_source import (
    CODE_SOURCE_CAPABILITIES,
    CodeSource,
    CodeSourceCapability,
    CodeSourceError,
    CodeSourceNotFoundError,
    CodeSourceProvider,
    require_capability,
)
from farna.core.onboarding_jobs.audit import AuditEvent, AuditEventType, build_audit_event
from farna.core.onboarding_jobs.branch_safety import (
    BranchSafetyError,
    assert_changed_paths_in_scope,
    assert_changed_paths_not_forbidden,
    assert_clean_start,
    assert_no_merge_capability,
    assert_not_default_branch,
    assert_preserve_on_failure,
    assert_valid_ref_name,
    generate_branch_name,
)
from farna.core.onboarding_jobs.contracts import JobKind, allowed_scopes_for, validate_credential_scopes
from farna.core.onboarding_jobs.idempotency import (
    DuplicateOperationError,
    OperationRecord,
    operation_key,
    reject_duplicate,
)
from farna.core.onboarding_jobs.untrusted import data_boundary, hash_input, mask_prompt_secrets, redact_secrets

FOCUS_MAX_CHARS = 2000
MAX_INSPECTED_FILES = 40
MAX_FILE_BYTES = 20000
MAX_CHANGED_FILES = 10
MAX_FILE_CHANGE_BYTES = 200000
MAX_CHECKS = 10
MAX_COMMAND_CHARS = 1000
MAX_SUMMARY_CHARS = 4000
DEFECT_SUMMARY_MAX_CHARS = 1000
DEFECT_EVIDENCE_MAX_CHARS = 2000
AGENT_REPORTED_MAX_KEYS = 5
AGENT_REPORTED_VALUE_MAX_CHARS = 2000
MIN_SECONDS = 60
MAX_SECONDS = 3300
DEFAULT_MAX_SECONDS = 1800
MAX_COST_USD = 1000.0
DEFAULT_MAX_COST_USD = 5.0
MAX_ALLOWED_PATH_PREFIXES = 20
_MAX_LOOKUP_PAGES = 10
_LOOKUP_TIMEOUT_SECONDS = 60.0

STATUS_PR_OPENED = "pr_opened"
STATUS_BRANCH_READY = "branch_ready"
STATUS_NO_DEFECT_FOUND = "no_defect_found"
STATUS_FAILED = "failed"

FAILURE_TEST_DID_NOT_FAIL = "find_fix.failing_test_did_not_fail"
FAILURE_VERIFICATION_FAILED = "find_fix.verification_failed"
FAILURE_BUDGET_EXCEEDED = "find_fix.budget_exceeded"
FAILURE_PUBLISH_FAILED = "find_fix.publish_failed"
_CODE_CONNECTOR_FORBIDDEN = "find_fix.connector_forbidden"
_CODE_CONNECTOR_UNAVAILABLE = "find_fix.connector_unavailable"
_CODE_LOOKUP_FAILED = "find_fix.lookup_failed"
_FLAG_QUIET = "--quiet"
_FLAG_SELECT = "--select"
_FLAG_IGNORE = "--ignore"
_FLAG_PACKAGE = "--package"
_FLAG_VERSION = "--version"
_FLAG_PROJECT = "--project"
_FLAG_REPORTER = "--reporter"
_FLAG_FORMAT = "--format"
_PYTEST_ALIAS = "py.test"
_FLAG_NO_COLOR = "--no-color"
_FLAG_SILENT = "--silent"
MARKER_PREFIX = "farna-onboarding-find-fix:"
_OP_RUN_CREATE = "run.create"
_OP_BRANCH_PUSH = "branch.push"
_OP_PR_CREATE = "pr.create"

_CORE_SCOPES = allowed_scopes_for(JobKind.FIND_AND_FIX, open_pr=False)
_PUSH_SCOPES = frozenset({"push"})
_PR_SCOPES = frozenset({"push", _OP_PR_CREATE})
_INPUT_FIELDS = frozenset(
    {
        "provider",
        "owner",
        "repository",
        "workspace",
        "ref",
        "subfolder",
        "bug_focus",
        "open_pr",
        "credential_scopes",
        "allowed_paths",
        "max_seconds",
        "max_cost_usd",
        "default_branch",
        "run_id",
    }
)
_PROPOSAL_FIELDS = frozenset({"found", "summary", "defect", "test_command", "test_files", "checks", "changes", "agent_reported"})
_DEFECT_FIELDS = frozenset({"summary", "file", "line", "evidence"})
_CHANGE_FIELDS = frozenset({"path", "content"})
_SHELL_METACHARS = (";", "&", "|", "`", "$(", "${", "\n", "\r", "\x00", "(", ")")
_ALLOWED_TEST_EXECUTABLES = frozenset(
    {
        "pytest",
        _PYTEST_ALIAS,
        "python",
        "python3",
        "ruff",
        "mypy",
        "flake8",
        "coverage",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "vitest",
        "jest",
        "eslint",
        "tsc",
        "vue-tsc",
        "go",
        "cargo",
        "mvn",
        "gradle",
        "gradlew",
        "dotnet",
        "rspec",
        "bundle",
        "git",
    }
)
_TEST_EXECUTABLES = frozenset({"pytest", _PYTEST_ALIAS, "vitest", "jest", "rspec"})
_TEST_RUNNER_SUBCOMMANDS = frozenset({"test", "t"})
_TEST_TOOL_SUBCOMMANDS = frozenset({"test", "verify", "check"})
_TEST_TOOL_GOALS: dict[str, frozenset[str]] = {
    "mvn": frozenset({"test", "verify"}),
    "gradle": frozenset({"test", "check"}),
    "gradlew": frozenset({"test", "check"}),
}
_TEST_TOOL_SAFE_FLAGS = frozenset({"-q", "-B", "--batch-mode", "--no-daemon", "--quiet", "--console=plain"})
_ALLOWED_PYTHON_MODULES = frozenset({"pytest", "unittest", "ruff", "mypy", "flake8", "coverage", "compileall"})
_ALLOWED_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files", "branch"})
_ALLOWED_GIT_READ_FLAGS = frozenset(
    {
        "--porcelain",
        "--short",
        "-s",
        "--stat",
        "--oneline",
        "--name-only",
        _FLAG_QUIET,
        "-w",
        "--untracked-files",
        "--show-current",
        "--",
    }
)
_ALLOWED_GIT_BRANCH_FLAGS = frozenset({"-a", "-r", "--list", "--show-current"})
_ALLOWED_RUFF_SUBCOMMANDS = frozenset({"check", "format"})
_ALLOWED_PACKAGE_SUBCOMMANDS = frozenset({"test", "run"})
_ALLOWED_GO_SUBCOMMANDS = frozenset({"test", "vet", "build", "version"})
_ALLOWED_CARGO_SUBCOMMANDS = frozenset({"test", "check", "clippy", "build", "version"})
_TOOL_FLAGS: dict[str, frozenset[str]] = {
    "pytest": frozenset(
        {
            "-q",
            "-v",
            "-vv",
            "-x",
            "-s",
            "-ra",
            "-rf",
            "-l",
            "-W",
            "-k",
            "-m",
            "-p",
            "--tb",
            "--disable-warnings",
            "--no-header",
            "--no-summary",
            "--co",
            "--collect-only",
            "--maxfail",
            "--timeout",
            "--",
        }
    ),
    "ruff": frozenset(
        {
            "--fix",
            "--diff",
            "--check",
            _FLAG_QUIET,
            "--verbose",
            "--no-cache",
            _FLAG_SELECT,
            _FLAG_IGNORE,
            "--extend-select",
            "--extend-ignore",
            "--line-length",
            "--target-version",
            "--output-format",
            "--preview",
            "--respect-gitignore",
            "--show-files",
            "--statistics",
            "--",
        }
    ),
    "mypy": frozenset(
        {
            "--strict",
            "--ignore-missing-imports",
            "--no-error-summary",
            "--python-version",
            "--show-error-codes",
            _FLAG_PACKAGE,
            "--module",
            "--exclude",
            "--no-incremental",
            "--cache-dir",
            "--",
        }
    ),
    "flake8": frozenset({_FLAG_SELECT, _FLAG_IGNORE, "--max-line-length", "--count", "--statistics", _FLAG_QUIET, "--"}),
    "coverage": frozenset({"run", "report", "--branch", "--include", "--omit", "--fail-under", _FLAG_QUIET, "--"}),
    "git": _ALLOWED_GIT_READ_FLAGS,
    "node": frozenset({"--test", "--check", _FLAG_VERSION, "--"}),
    "eslint": frozenset({_FLAG_QUIET, "--max-warnings", "--no-cache", "--ext", _FLAG_FORMAT, "--", "run"}),
    "tsc": frozenset({"--noEmit", _FLAG_PROJECT, "-p", "--build", "-b", "--pretty", _FLAG_VERSION, "--"}),
    "vue-tsc": frozenset({"--noEmit", _FLAG_PROJECT, "-p", "--build", "-b", "--pretty", _FLAG_VERSION, "--"}),
    "vitest": frozenset({"run", "--run", "--coverage", _FLAG_REPORTER, _FLAG_PROJECT, "--", "test"}),
    "jest": frozenset({"run", "--run", "--coverage", _FLAG_REPORTER, "--", "test"}),
    "go": frozenset(
        {
            "-v",
            "-run",
            "-count",
            "-race",
            "-short",
            "-mod",
            "--",
        }
    ),
    "cargo": frozenset(
        {
            "--all-targets",
            "--all-features",
            "--no-default-features",
            "-q",
            _FLAG_QUIET,
            "--workspace",
            "-p",
            _FLAG_PACKAGE,
            "--features",
            "--",
        }
    ),
    "npm": frozenset({_FLAG_SILENT, _FLAG_QUIET, _FLAG_NO_COLOR, "--", "-s", _FLAG_VERSION, "-v"}),
    "pnpm": frozenset({_FLAG_SILENT, _FLAG_QUIET, _FLAG_NO_COLOR, "--", "-s", _FLAG_VERSION, "-v"}),
    "yarn": frozenset({_FLAG_SILENT, _FLAG_QUIET, _FLAG_NO_COLOR, "--", "-s", _FLAG_VERSION, "-v"}),
}
_VALUE_FLAGS = frozenset(
    {
        "-k",
        "-m",
        "-p",
        "-W",
        "--tb",
        "--maxfail",
        "--timeout",
        _FLAG_SELECT,
        _FLAG_IGNORE,
        "--extend-select",
        "--extend-ignore",
        "--line-length",
        "--target-version",
        "--output-format",
        "--python-version",
        _FLAG_PACKAGE,
        "--module",
        "--exclude",
        "--cache-dir",
        "--max-line-length",
        "--include",
        "--omit",
        "--fail-under",
        "--max-warnings",
        "--ext",
        _FLAG_FORMAT,
        _FLAG_PROJECT,
        _FLAG_REPORTER,
        "-run",
        "-count",
        "-mod",
        "--features",
    }
)
_GENERATED_ARTIFACT_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".cache", "htmlcov"})
_GENERATED_ARTIFACT_NAMES = frozenset({".coverage"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MARKER_TEXT_RE = re.compile(r"(?i)<\s*(?:/\s*)?untrusted-data")
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_.,:/=+@%\[\]#\-]+$")
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.,:/=+@%\[\]# \-]+$")


class FindFixError(RuntimeError):
    error_code = "find_fix.error"
    outcome: Any = None

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        self.error_code = error_code or type(self).error_code
        super().__init__(message)


class FindFixValidationError(FindFixError, ValueError):
    error_code = "find_fix.validation_failed"


class FindFixInputError(FindFixValidationError):
    error_code = "find_fix.invalid_input"


@dataclass(frozen=True, slots=True)
class FindFixInput:
    source: CodeSource
    run_id: str
    credential_scopes: frozenset[str]
    open_pr: bool = True
    focus: str | None = None
    allowed_paths: tuple[str, ...] = ()
    max_seconds: int = DEFAULT_MAX_SECONDS
    max_cost_usd: float = DEFAULT_MAX_COST_USD
    default_branch: str = "main"


@dataclass(frozen=True, slots=True)
class FindFixContext:
    provider: CodeSourceProvider
    location: str
    focus: str | None
    files: tuple[dict[str, str], ...]
    inspected_paths: tuple[str, ...]
    prompt_input: str
    input_sha256: str


@dataclass(frozen=True, slots=True)
class DefectReport:
    summary: str
    file: str | None = None
    line: int | None = None
    evidence: str | None = None


@dataclass(frozen=True, slots=True)
class FileChange:
    path: str
    content: str


@dataclass(frozen=True, slots=True)
class FindFixProposal:
    found: bool
    summary: str
    defect: DefectReport | None
    test_command: str | None
    test_files: tuple[str, ...]
    checks: tuple[str, ...]
    changes: tuple[FileChange, ...]
    agent_reported: dict[str, str]


@dataclass(frozen=True, slots=True)
class CommandObservation:
    exit_code: int
    output: str = ""
    elapsed_seconds: float = 0.0
    cost_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class CommitObservation:
    commit_sha: str
    branch: str = ""


class FindFixSandbox(Protocol):
    @property
    def worktree_path(self) -> str | None:
        raise NotImplementedError("worktree_path is provided by the selected sandbox runner")

    async def is_clean(self) -> bool:
        raise NotImplementedError("is_clean is provided by the selected sandbox runner")

    async def prepare(self, *, branch: str, base_ref: str) -> None:
        raise NotImplementedError("prepare is provided by the selected sandbox runner")

    async def write_file(self, path: str, content: str) -> None:
        raise NotImplementedError("write_file is provided by the selected sandbox runner")

    async def run_command(self, command: str, *, timeout_seconds: float | None = None) -> Any:
        raise NotImplementedError("run_command is provided by the selected sandbox runner")

    async def changed_files(self) -> Sequence[str]:
        raise NotImplementedError("changed_files is provided by the selected sandbox runner")

    async def commit(self, message: str) -> Any:
        raise NotImplementedError("commit is provided by the selected sandbox runner")


@dataclass(frozen=True, slots=True)
class FindFixOutcome:
    status: str
    summary: str
    observed: dict[str, Any]
    agent_reported: dict[str, str]
    input_sha256: str
    operation_key: str
    operation_records: tuple[OperationRecord, ...]
    audits: tuple[AuditEvent, ...]
    failure_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "observed": dict(self.observed),
            "agent_reported": dict(self.agent_reported),
            "evidence": {
                "input_sha256": self.input_sha256,
                "operation_key": self.operation_key,
                "operation_records": [{"key": record.key, "operation": record.operation, "identifier": record.identifier} for record in self.operation_records],
                "audit_events": [
                    {
                        "event_type": audit.event_type.value,
                        "job": audit.job.value,
                        "details": dict(audit.details),
                        "occurred_at": audit.occurred_at.isoformat(),
                    }
                    for audit in self.audits
                ],
            },
        }


@dataclass
class _AuditTrail:
    events: list[AuditEvent] = field(default_factory=list)

    def add(self, event_type: AuditEventType, details: Mapping[str, Any]) -> None:
        self.events.append(build_audit_event(event_type, job=JobKind.FIND_AND_FIX, details=details))

    def as_tuple(self) -> tuple[AuditEvent, ...]:
        return tuple(self.events)


class _BudgetTracker:
    def __init__(self, max_seconds: int, max_cost_usd: float, *, max_tokens: int | None = None) -> None:
        self.max_seconds = max_seconds
        self.max_cost_usd = max_cost_usd
        self.max_tokens = max_tokens
        self.elapsed_seconds = 0.0
        self.cost_usd = 0.0
        self.agent_cost_usd = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self._has_agent_usage = False
        self._started_at = time.monotonic()
        self._timed_out = False

    def wall_elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._started_at)

    def record(self, observation: CommandObservation) -> None:
        self.elapsed_seconds += observation.elapsed_seconds
        self.cost_usd += observation.cost_usd

    def record_agent_cost(self, cost_usd: float, *, input_tokens: int | None = None, output_tokens: int | None = None) -> None:
        cost = max(0.0, float(cost_usd))
        self.cost_usd += cost
        self.agent_cost_usd += cost
        if input_tokens is not None and output_tokens is not None:
            self._has_agent_usage = True
            self.input_tokens += max(0, int(input_tokens))
            self.output_tokens += max(0, int(output_tokens))

    def agent_usage_snapshot(self) -> dict[str, Any] | None:
        if not self._has_agent_usage:
            return None
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "cost_usd": round(self.agent_cost_usd, 6),
        }

    def mark_timed_out(self) -> None:
        self._timed_out = True

    def elapsed_total(self) -> float:
        return max(self.elapsed_seconds, self.wall_elapsed())

    def remaining_seconds(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed_total())

    def exceeded(self) -> bool:
        token_exceeded = self.max_tokens is not None and self._has_agent_usage and (self.input_tokens + self.output_tokens) > self.max_tokens
        return self._timed_out or self.elapsed_total() > self.max_seconds or self.cost_usd > self.max_cost_usd or token_exceeded

    def snapshot(self) -> dict[str, Any]:
        return {
            "max_seconds": self.max_seconds,
            "max_cost_usd": self.max_cost_usd,
            "elapsed_seconds": round(self.elapsed_total(), 3),
            "cost_usd": round(self.cost_usd, 6),
        }


def _optional_text(payload: Mapping[str, Any], key: str) -> str | None:
    if key not in payload:
        return None
    value = payload[key]
    if not isinstance(value, str):
        raise FindFixInputError(f"{key} must be a string")
    return value


def _normalise_provider(raw: Any) -> CodeSourceProvider:
    if not isinstance(raw, str) or not raw.strip():
        raise FindFixInputError("provider is required")
    token = raw.strip().lower()
    if token in {"local", "filesystem"}:
        return CodeSourceProvider.LOCAL
    try:
        return CodeSourceProvider(token)
    except ValueError as exc:
        raise FindFixInputError(f"unsupported code-source provider: {raw!r}") from exc


def _validate_focus(raw: Any) -> str | None:
    if not isinstance(raw, str):
        raise FindFixInputError("bug_focus must be a string")
    if "\x00" in raw:
        raise FindFixInputError("bug_focus must not contain NUL characters")
    if any(ord(char) < 32 and char not in "\n\r\t" for char in raw):
        raise FindFixInputError("bug_focus contains control characters")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > FOCUS_MAX_CHARS:
        raise FindFixInputError(f"bug_focus must be at most {FOCUS_MAX_CHARS} characters")
    return cleaned


def _validate_allowed_paths(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        raise FindFixInputError("allowed_paths must be a list of repository-relative path prefixes")
    if len(raw) > MAX_ALLOWED_PATH_PREFIXES:
        raise FindFixInputError(f"allowed_paths must contain at most {MAX_ALLOWED_PATH_PREFIXES} prefixes")
    prefixes: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise FindFixInputError("allowed_paths entries must be non-empty strings")
        normalized = item.strip().replace("\\", "/").rstrip("/")
        if not is_repo_relative_path(normalized):
            raise FindFixInputError(f"allowed_paths entries must be repository-relative: {item!r}")
        if normalized not in prefixes:
            prefixes.append(normalized)
    return tuple(prefixes)


def _validate_seconds(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise FindFixInputError("max_seconds must be an integer")
    if not MIN_SECONDS <= raw <= MAX_SECONDS:
        raise FindFixInputError(f"max_seconds must be between {MIN_SECONDS} and {MAX_SECONDS}")
    return raw


def _validate_cost(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise FindFixInputError("max_cost_usd must be a number")
    value = float(raw)
    if not math.isfinite(value) or value <= 0 or value > MAX_COST_USD:
        raise FindFixInputError(f"max_cost_usd must be greater than 0 and at most {MAX_COST_USD:g}")
    return value


def _parse_source(payload: Mapping[str, Any], *, default_ref: str = "main") -> CodeSource:
    provider = _normalise_provider(payload.get("provider"))
    if provider is CodeSourceProvider.LOCAL and ("owner" in payload or "repository" in payload):
        raise FindFixInputError("local code sources cannot use owner/repository")
    owner = _optional_text(payload, "owner")
    repository = _optional_text(payload, "repository")
    workspace = _optional_text(payload, "workspace")
    if not isinstance(workspace, str) or not workspace.strip():
        raise FindFixInputError("workspace is required for the find-and-fix job")
    ref_raw = payload.get("ref", default_ref)
    if not isinstance(ref_raw, str) or not ref_raw.strip():
        raise FindFixInputError("ref must be a non-empty string")
    ref_value = ref_raw.strip()
    try:
        assert_valid_ref_name(ref_value)
    except BranchSafetyError as exc:
        raise FindFixInputError(str(exc)) from exc
    subfolder = _optional_text(payload, "subfolder")
    if subfolder is not None:
        subfolder = subfolder.strip()
        if not is_repo_relative_path(subfolder):
            raise FindFixInputError("subfolder must be a repository-relative path")
    try:
        return CodeSource(
            provider=provider,
            repository=repository,
            owner=owner,
            workspace=workspace,
            ref=ref_value,
            subfolder=subfolder,
        )
    except ValueError as exc:
        raise FindFixInputError(str(exc)) from exc


def _parse_scopes(payload: Mapping[str, Any], *, open_pr: bool) -> frozenset[str]:
    raw_scopes = payload.get("credential_scopes")
    if isinstance(raw_scopes, str) or not isinstance(raw_scopes, Sequence | set | frozenset):
        raise FindFixInputError("credential_scopes must be a list of capability names")
    if any(not isinstance(scope, str) or not scope.strip() for scope in raw_scopes):
        raise FindFixInputError("credential_scopes must be a list of capability names")
    scopes = validate_credential_scopes(JobKind.FIND_AND_FIX, frozenset(str(scope).strip() for scope in raw_scopes), open_pr=open_pr)
    missing = _CORE_SCOPES - scopes
    if missing:
        raise FindFixInputError(f"find-and-fix requires core credential scopes: {sorted(missing)}")
    return scopes


def _parse_default_branch(payload: Mapping[str, Any]) -> str:
    default_branch = payload.get("default_branch", "main")
    if not isinstance(default_branch, str) or not default_branch.strip():
        raise FindFixInputError("default_branch must be a non-empty string")
    try:
        assert_valid_ref_name(default_branch.strip())
    except BranchSafetyError as exc:
        raise FindFixInputError(str(exc)) from exc
    return default_branch.strip()


def parse_find_fix_input(payload: Mapping[str, Any]) -> FindFixInput:
    if not isinstance(payload, Mapping):
        raise FindFixInputError("job input must be an object")
    unknown = set(payload) - _INPUT_FIELDS
    if unknown:
        raise FindFixInputError(f"unknown find-and-fix input fields: {sorted(unknown)}")
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise FindFixInputError("run_id is required")
    default_branch = _parse_default_branch(payload)
    source = _parse_source(payload, default_ref=default_branch)
    open_pr = payload.get("open_pr", True)
    if not isinstance(open_pr, bool):
        raise FindFixInputError("open_pr must be a boolean")
    focus = _validate_focus(payload["bug_focus"]) if "bug_focus" in payload else None
    allowed_paths = _validate_allowed_paths(payload["allowed_paths"]) if "allowed_paths" in payload else ()
    max_seconds = _validate_seconds(payload["max_seconds"]) if "max_seconds" in payload else DEFAULT_MAX_SECONDS
    max_cost_usd = _validate_cost(payload["max_cost_usd"]) if "max_cost_usd" in payload else DEFAULT_MAX_COST_USD
    return FindFixInput(
        source=source,
        run_id=run_id.strip(),
        credential_scopes=_parse_scopes(payload, open_pr=open_pr),
        open_pr=open_pr,
        focus=focus,
        allowed_paths=allowed_paths,
        max_seconds=max_seconds,
        max_cost_usd=max_cost_usd,
        default_branch=default_branch,
    )


def is_repo_relative_path(value: str) -> bool:
    if not value or "\\" in value or ":" in value:
        return False
    if _CONTROL_CHARS_RE.search(value) or _MARKER_TEXT_RE.search(value):
        return False
    if "<" in value or ">" in value:
        return False
    if value.startswith("/") or value.endswith(("/", ".")):
        return False
    for part in value.split("/"):
        trimmed = part.rstrip(" .").lower()
        if trimmed in {"", ".", "..", ".git"} or trimmed.startswith(("git~", ".git~")):
            return False
    return posixpath.normpath(value) == value


def is_generated_artifact(path: str) -> bool:
    parts = path.split("/")
    if any(part in _GENERATED_ARTIFACT_DIRS for part in parts):
        return True
    name = parts[-1] if parts else ""
    if name in _GENERATED_ARTIFACT_NAMES or name.startswith(".coverage."):
        return True
    return name.endswith((".pyc", ".pyo"))


def _validate_repo_path(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FindFixValidationError(f"{label} must be a non-empty repository-relative path")
    if len(value) > 500 or not is_repo_relative_path(value):
        raise FindFixValidationError(f"{label} must be repository-relative, excluding .git: {value!r}")
    return value


def _reject_forbidden_command(command: str, label: str) -> NoReturn:
    raise FindFixValidationError(f"{label} requests a forbidden or unsupported command: {command!r}")


def _parse_command_tokens(command: str, label: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError as exc:
        raise FindFixValidationError(f"{label} is not a parseable command: {exc}") from exc


def _executable_name(executable: str, command: str, label: str) -> str:
    if "/" in executable or "\\" in executable or not executable:
        _reject_forbidden_command(command, label)
    return executable.lower()


def _is_unsafe_argument(token: str) -> bool:
    if token.startswith(("@", "/", "~")):
        return True
    if "\\" in token or ".." in token.split("/"):
        return True
    return len(token) >= 2 and token[1] == ":" and token[0].isalpha()


def _is_safe_positional(token: str) -> bool:
    return bool(_SAFE_ARG_RE.fullmatch(token)) and not token.startswith("-") and not _is_unsafe_argument(token)


def _is_safe_flag_value(value: str) -> bool:
    return bool(value) and bool(_SAFE_VALUE_RE.fullmatch(value)) and not _is_unsafe_argument(value)


def _validate_flag_arg(args: Sequence[str], index: int, allowed_flags: frozenset[str], command: str, label: str) -> int:
    flag, has_value, value = args[index].partition("=")
    if flag not in allowed_flags:
        _reject_forbidden_command(command, label)
    if has_value:
        if not _is_safe_flag_value(value):
            _reject_forbidden_command(command, label)
        return index + 1
    if flag in _VALUE_FLAGS:
        next_index = index + 1
        if next_index >= len(args) or not _is_safe_flag_value(args[next_index]):
            _reject_forbidden_command(command, label)
        return next_index + 1
    return index + 1


def _validate_tool_args(tool: str, args: Sequence[str], command: str, label: str) -> None:
    allowed_flags = _TOOL_FLAGS.get(tool, frozenset())
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            if any(not _is_safe_positional(rest) for rest in args[index + 1 :]):
                _reject_forbidden_command(command, label)
            return
        if arg.startswith("-"):
            index = _validate_flag_arg(args, index, allowed_flags, command, label)
            continue
        if not _is_safe_positional(arg):
            _reject_forbidden_command(command, label)
        index += 1


def _validate_python_command(args: Sequence[str], command: str, label: str) -> None:
    if len(args) == 1 and args[0] in {_FLAG_VERSION, "-V"}:
        return
    if len(args) < 2 or args[0] != "-m" or args[1] not in _ALLOWED_PYTHON_MODULES:
        _reject_forbidden_command(command, label)
    module = args[1]
    rest = args[2:]
    if module == "pytest":
        _validate_tool_args("pytest", rest, command, label)
        return
    if module == "ruff":
        _validate_ruff_command(rest, command, label)
        return
    _validate_tool_args(module, rest, command, label)


def _validate_ruff_command(args: Sequence[str], command: str, label: str) -> None:
    if not args:
        _reject_forbidden_command(command, label)
    subcommand = args[0].lower()
    if subcommand in {"version", _FLAG_VERSION}:
        if len(args) != 1:
            _reject_forbidden_command(command, label)
        return
    if subcommand not in _ALLOWED_RUFF_SUBCOMMANDS:
        _reject_forbidden_command(command, label)
    _validate_tool_args("ruff", args[1:], command, label)


def _validate_git_command(args: Sequence[str], command: str, label: str) -> None:
    if not args:
        _reject_forbidden_command(command, label)
    subcommand = args[0].lower()
    if subcommand in {_FLAG_VERSION, "version"}:
        if len(args) != 1:
            _reject_forbidden_command(command, label)
        return
    if subcommand not in _ALLOWED_GIT_SUBCOMMANDS:
        _reject_forbidden_command(command, label)
    rest = args[1:]
    if subcommand == "branch":
        if any(arg not in _ALLOWED_GIT_BRANCH_FLAGS for arg in rest):
            _reject_forbidden_command(command, label)
        return
    _validate_tool_args("git", rest, command, label)


def _validate_package_runner(name: str, args: Sequence[str], command: str, label: str) -> None:
    if len(args) == 1 and args[0] in {_FLAG_VERSION, "-v"}:
        return
    if not args or args[0] not in _ALLOWED_PACKAGE_SUBCOMMANDS:
        _reject_forbidden_command(command, label)
    rest = args[1:]
    if args[0] == "run":
        if not rest or not _is_safe_positional(rest[0]):
            _reject_forbidden_command(command, label)
        rest = rest[1:]
    _validate_tool_args(name, rest, command, label)


def _validate_subcommand_tool(name: str, subcommands: frozenset[str], args: Sequence[str], command: str, label: str) -> None:
    if not args:
        _reject_forbidden_command(command, label)
    subcommand = args[0].lower()
    if subcommand in {"version", _FLAG_VERSION}:
        if len(args) != 1:
            _reject_forbidden_command(command, label)
        return
    if subcommand not in subcommands:
        _reject_forbidden_command(command, label)
    _validate_tool_args(name, args[1:], command, label)


def _validate_goal_runner(executable: str, args: Sequence[str], command: str, label: str) -> None:
    goals = _TEST_TOOL_GOALS[executable]
    if not args:
        _reject_forbidden_command(command, label)
    saw_goal = False
    for arg in args:
        if arg in _TEST_TOOL_SAFE_FLAGS:
            continue
        if arg in goals:
            saw_goal = True
            continue
        _reject_forbidden_command(command, label)
    if not saw_goal:
        _reject_forbidden_command(command, label)


def _validate_dotnet_command(args: Sequence[str], command: str, label: str) -> None:
    if not args or args[0].lower() != "test":
        _reject_forbidden_command(command, label)
    index = 1
    while index < len(args):
        flag = args[index]
        if flag in {"--no-build", "--no-restore", "--no-dependencies", "--nologo"}:
            index += 1
            continue
        if flag in {"--verbosity", "--configuration", "-c", "-v"}:
            index += 2
            if index > len(args) or not _is_safe_flag_value(args[index - 1]):
                _reject_forbidden_command(command, label)
            continue
        _reject_forbidden_command(command, label)


def _validate_rspec_command(args: Sequence[str], command: str, label: str) -> None:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {_FLAG_FORMAT, "-f"}:
            index += 2
            if index > len(args) or not _is_safe_flag_value(args[index - 1]):
                _reject_forbidden_command(command, label)
            continue
        if arg in {"--color", "--no-color", "--fail-fast", "-q", "--profile"}:
            index += 1
            continue
        if not _is_safe_positional(arg):
            _reject_forbidden_command(command, label)
        index += 1


def _validate_test_tool_command(executable: str, args: Sequence[str], command: str, label: str) -> None:
    if executable in _TEST_TOOL_GOALS:
        _validate_goal_runner(executable, args, command, label)
        return
    if executable == "dotnet":
        _validate_dotnet_command(args, command, label)
        return
    if executable == "rspec":
        _validate_rspec_command(args, command, label)
        return
    if executable == "bundle":
        if len(args) < 2 or args[0] != "exec" or args[1] != "rspec":
            _reject_forbidden_command(command, label)
        _validate_rspec_command(args[2:], command, label)
        return
    _reject_forbidden_command(command, label)


def _validate_allowed_command(executable: str, args: Sequence[str], command: str, label: str) -> None:
    if executable in _TEST_TOOL_GOALS or executable in {"dotnet", "rspec", "bundle"}:
        _validate_test_tool_command(executable, args, command, label)
        return
    if executable == "git":
        _validate_git_command(args, command, label)
    elif executable in {"python", "python3"}:
        _validate_python_command(args, command, label)
    elif executable == "ruff":
        _validate_ruff_command(args, command, label)
    elif executable in {"npm", "pnpm", "yarn"}:
        _validate_package_runner(executable, args, command, label)
    elif executable == "go":
        _validate_subcommand_tool("go", _ALLOWED_GO_SUBCOMMANDS, args, command, label)
    elif executable == "cargo":
        _validate_subcommand_tool("cargo", _ALLOWED_CARGO_SUBCOMMANDS, args, command, label)
    elif executable in {"pytest", _PYTEST_ALIAS}:
        _validate_tool_args("pytest", args, command, label)
    else:
        _validate_tool_args(executable, args, command, label)


def validate_command(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FindFixValidationError(f"{label} must be a non-empty command string")
    command = value.strip()
    if len(command) > MAX_COMMAND_CHARS or any(char in command for char in "\r\n\x00"):
        raise FindFixValidationError(f"{label} must be a single line of at most {MAX_COMMAND_CHARS} characters")
    if any(meta in command for meta in _SHELL_METACHARS):
        _reject_forbidden_command(command, label)
    tokens = _parse_command_tokens(command, label)
    executable = _executable_name(tokens[0].strip(), command, label)
    if executable not in _ALLOWED_TEST_EXECUTABLES:
        _reject_forbidden_command(command, label)
    _validate_allowed_command(executable, tokens[1:], command, label)
    return command


def _is_python_test_invocation(args: Sequence[str]) -> bool:
    return len(args) >= 2 and args[0] == "-m" and args[1] in {"pytest", "unittest"}


def _is_script_test_invocation(executable: str, args: Sequence[str]) -> bool:
    if executable in {"npm", "pnpm", "yarn"}:
        direct = bool(args) and args[0] in _TEST_RUNNER_SUBCOMMANDS
        run_script = len(args) >= 2 and args[0] == "run" and args[1] in _TEST_RUNNER_SUBCOMMANDS
        return direct or run_script
    if executable == "node":
        return "--test" in args
    if executable == "bundle":
        return len(args) >= 2 and args[0] == "exec" and args[1] == "rspec"
    return False


def _is_compiled_test_invocation(executable: str, args: Sequence[str]) -> bool:
    if executable in {"go", "cargo", "dotnet"}:
        return bool(args) and args[0] in _TEST_RUNNER_SUBCOMMANDS
    if executable in _TEST_TOOL_GOALS:
        return any(arg in _TEST_TOOL_GOALS[executable] for arg in args)
    return False


def _is_test_command_invocation(executable: str, args: Sequence[str]) -> bool:
    if executable in _TEST_EXECUTABLES:
        return True
    if executable in {"python", "python3"}:
        return _is_python_test_invocation(args)
    return _is_script_test_invocation(executable, args) or _is_compiled_test_invocation(executable, args)


def validate_test_command(value: Any) -> str:
    command = validate_command(value, "test_command")
    tokens = _parse_command_tokens(command, "test_command")
    executable = _executable_name(tokens[0].strip(), command, "test_command")
    args = [token.lower() for token in tokens[1:]]
    if not _is_test_command_invocation(executable, args):
        _reject_forbidden_command(command, "test_command")
    return command


def _validate_agent_text(value: Any, label: str, *, limit: int = MAX_SUMMARY_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FindFixValidationError(f"{label} must be a non-empty string")
    if len(value.strip()) > limit:
        raise FindFixValidationError(f"{label} must be at most {limit} characters")
    return value.strip()


def _parse_defect(raw: Any) -> DefectReport:
    if not isinstance(raw, Mapping):
        raise FindFixValidationError("defect must be an object when a defect is found")
    unknown = set(raw) - _DEFECT_FIELDS
    if unknown:
        raise FindFixValidationError(f"defect has unknown fields: {sorted(unknown)}")
    summary = _validate_agent_text(raw.get("summary"), "defect.summary", limit=DEFECT_SUMMARY_MAX_CHARS)
    file_path: str | None = None
    if raw.get("file") is not None:
        file_path = _validate_repo_path(raw.get("file"), "defect.file")
    line: int | None = None
    if raw.get("line") is not None:
        raw_line = raw.get("line")
        if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 1:
            raise FindFixValidationError("defect.line must be a positive integer")
        line = raw_line
    evidence: str | None = None
    if raw.get("evidence") is not None:
        evidence = _validate_agent_text(raw.get("evidence"), "defect.evidence", limit=DEFECT_EVIDENCE_MAX_CHARS)
    return DefectReport(summary=summary, file=file_path, line=line, evidence=evidence)


def _parse_change_item(item: Any, seen: set[str]) -> tuple[FileChange, int]:
    if not isinstance(item, Mapping):
        raise FindFixValidationError("each change must be an object with path and content")
    unknown = set(item) - _CHANGE_FIELDS
    if unknown:
        raise FindFixValidationError(f"change has unknown fields: {sorted(unknown)}")
    path = _validate_repo_path(item.get("path"), "change.path")
    if path in seen:
        raise FindFixValidationError(f"duplicate change path: {path}")
    content = item.get("content")
    if not isinstance(content, str):
        raise FindFixValidationError(f"change content for {path} must be a string")
    encoded = len(content.encode("utf-8"))
    if encoded > MAX_FILE_CHANGE_BYTES:
        raise FindFixValidationError(f"change content for {path} is too large")
    seen.add(path)
    return FileChange(path=path, content=content), encoded


def _parse_changes(raw: Any) -> tuple[FileChange, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, str) or not raw:
        raise FindFixValidationError("changes must be a non-empty list")
    if len(raw) > MAX_CHANGED_FILES:
        raise FindFixValidationError(f"changes must contain at most {MAX_CHANGED_FILES} files")
    changes: list[FileChange] = []
    seen: set[str] = set()
    total_bytes = 0
    for item in raw:
        change, encoded = _parse_change_item(item, seen)
        total_bytes += encoded
        if total_bytes > MAX_FILE_CHANGE_BYTES * 2:
            raise FindFixValidationError("total change content is too large")
        changes.append(change)
    return tuple(changes)


def _parse_string_list(raw: Any, label: str, *, max_items: int, min_items: int = 0) -> tuple[str, ...]:
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        raise FindFixValidationError(f"{label} must be a list")
    if len(raw) < min_items:
        raise FindFixValidationError(f"{label} must contain at least {min_items} items")
    if len(raw) > max_items:
        raise FindFixValidationError(f"{label} must contain at most {max_items} items")
    items: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise FindFixValidationError(f"{label} entries must be non-empty strings")
        items.append(item)
    return tuple(items)


def _parse_optional_agent_reported(payload: Mapping[str, Any]) -> dict[str, str]:
    if "agent_reported" not in payload:
        return {}
    return _parse_agent_reported(payload["agent_reported"])


def _validate_no_defect_proposal_fields(payload: Mapping[str, Any]) -> None:
    raw_changes = payload.get("changes", ())
    if isinstance(raw_changes, str) or not isinstance(raw_changes, Sequence) or len(raw_changes) != 0:
        raise FindFixValidationError("a no-defect proposal must not carry file changes")
    if "defect" in payload:
        _parse_defect(payload["defect"])
    if "test_command" in payload:
        _validate_agent_text(payload["test_command"], "test_command")
    if "test_files" in payload:
        _parse_string_list(payload["test_files"], "test_files", max_items=MAX_CHANGED_FILES, min_items=1)
    if "checks" in payload:
        _parse_string_list(payload["checks"], "checks", max_items=MAX_CHECKS)


_TEST_PATH_PARTS = frozenset({"test", "tests", "__tests__", "spec", "specs"})


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    if any(part.lower() in _TEST_PATH_PARTS for part in parts[:-1]):
        return True
    original = parts[-1]
    filename = original.lower()
    if filename.startswith("test_") or "_test." in filename or "_spec." in filename:
        return True
    if filename.endswith(
        (
            ".test.ts",
            ".spec.ts",
            ".test.tsx",
            ".spec.tsx",
            ".test.js",
            ".spec.js",
            ".test.jsx",
            ".spec.jsx",
            ".test.mjs",
            ".spec.mjs",
            ".test.cjs",
            ".spec.cjs",
            ".spec.rb",
        )
    ):
        return True
    if re.search(r"(?:^|[._-])(?:test|tests)\.(?:java|kt|cs)$", filename):
        return True
    return bool(re.search(r"(?:Test|Tests)\.(?:java|kt|cs)$", original))


def _parse_defect_proposal_fields(payload: Mapping[str, Any], summary: str) -> FindFixProposal:
    if "defect" not in payload:
        raise FindFixValidationError("a defect proposal requires a defect")
    defect = _parse_defect(payload["defect"])
    if "test_command" not in payload:
        raise FindFixValidationError("a defect proposal requires a test command")
    test_command = validate_test_command(payload["test_command"])
    if "test_files" not in payload:
        raise FindFixValidationError("a defect proposal requires at least one test file")
    raw_test_files = _parse_string_list(payload["test_files"], "test_files", max_items=MAX_CHANGED_FILES, min_items=1)
    test_files = tuple(_validate_repo_path(path, "test_files") for path in raw_test_files)
    assert_changed_paths_not_forbidden(test_files)
    non_test_files = [path for path in test_files if not _is_test_path(path)]
    if non_test_files:
        raise FindFixValidationError(f"test_files must name test paths: {non_test_files}")
    raw_checks = _parse_string_list(payload["checks"], "checks", max_items=MAX_CHECKS) if "checks" in payload else ()
    checks = tuple(validate_command(command, "checks") for command in raw_checks)
    changes = _parse_changes(payload.get("changes"))
    assert_changed_paths_not_forbidden([change.path for change in changes])
    change_paths = {change.path for change in changes}
    missing_tests = [path for path in test_files if path not in change_paths]
    if missing_tests:
        raise FindFixValidationError(f"test_files must be included in changes: {missing_tests}")
    return FindFixProposal(
        found=True,
        summary=summary,
        defect=defect,
        test_command=test_command,
        test_files=test_files,
        checks=checks,
        changes=changes,
        agent_reported=_parse_optional_agent_reported(payload),
    )


def validate_find_fix_proposal(payload: FindFixProposal | Mapping[str, Any]) -> FindFixProposal:
    if isinstance(payload, FindFixProposal):
        return validate_find_fix_proposal(_proposal_to_dict(payload))
    if not isinstance(payload, Mapping):
        raise FindFixValidationError("agent proposal must be an object")
    unknown = set(payload) - _PROPOSAL_FIELDS
    if unknown:
        raise FindFixValidationError(f"agent proposal has unknown fields: {sorted(unknown)}")
    found = payload.get("found")
    if not isinstance(found, bool):
        raise FindFixValidationError("agent proposal requires found as a boolean")
    summary = _validate_agent_text(payload.get("summary"), "summary")
    if not found:
        _validate_no_defect_proposal_fields(payload)
        return FindFixProposal(
            found=False,
            summary=summary,
            defect=None,
            test_command=None,
            test_files=(),
            checks=(),
            changes=(),
            agent_reported=_parse_optional_agent_reported(payload),
        )
    return _parse_defect_proposal_fields(payload, summary)


def _parse_agent_reported(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise FindFixValidationError("agent_reported must be an object")
    if len(raw) > AGENT_REPORTED_MAX_KEYS:
        raise FindFixValidationError("agent_reported has too many entries")
    reported: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise FindFixValidationError("agent_reported keys must be non-empty strings")
        reported[key.strip()] = _validate_agent_text(value, f"agent_reported.{key}", limit=AGENT_REPORTED_VALUE_MAX_CHARS)
    return reported


def _proposal_to_dict(proposal: FindFixProposal) -> dict[str, Any]:
    payload: dict[str, Any] = {"found": proposal.found, "summary": proposal.summary}
    if proposal.defect is not None:
        payload["defect"] = {
            "summary": proposal.defect.summary,
            "file": proposal.defect.file,
            "line": proposal.defect.line,
            "evidence": proposal.defect.evidence,
        }
    if proposal.test_command is not None:
        payload["test_command"] = proposal.test_command
    if proposal.test_files:
        payload["test_files"] = list(proposal.test_files)
    if proposal.checks:
        payload["checks"] = list(proposal.checks)
    if proposal.changes:
        payload["changes"] = [{"path": change.path, "content": change.content} for change in proposal.changes]
    if proposal.agent_reported:
        payload["agent_reported"] = dict(proposal.agent_reported)
    return payload


def _source_location(source: CodeSource) -> str:
    if source.provider is CodeSourceProvider.LOCAL:
        return source.workspace or "local"
    return f"{source.owner}/{source.repository}" if source.owner else str(source.repository or "")


def target_label(source: CodeSource) -> str:
    return f"{source.provider.value}:{_source_location(source)}"


def _source_metadata(source: CodeSource) -> dict[str, Any]:
    metadata: dict[str, Any] = {"provider": source.provider.value, "ref": source.ref}
    if source.provider is CodeSourceProvider.LOCAL:
        metadata["workspace"] = source.workspace
    else:
        metadata["owner"] = source.owner
        metadata["repository"] = source.repository
    if source.subfolder:
        metadata["subfolder"] = source.subfolder
    return metadata


def _file_content(result: Any) -> str:
    if isinstance(result, Mapping):
        content = result.get("content")
        return content if isinstance(content, str) else ""
    return ""


def _listed_source_paths(listing: Any) -> list[str]:
    paths: list[str] = []
    for item in getattr(listing, "items", []) or []:
        raw_path = item.get("path") if isinstance(item, Mapping) else None
        if not isinstance(raw_path, str) or not raw_path.strip() or raw_path.endswith("/"):
            continue
        if not is_repo_relative_path(raw_path):
            continue
        if raw_path not in paths:
            paths.append(raw_path)
    return paths


async def collect_find_fix_context(
    adapter: Any,
    request: FindFixInput,
    *,
    max_files: int = MAX_INSPECTED_FILES,
) -> FindFixContext:
    provider = request.source.provider
    require_capability(provider, CodeSourceCapability.LIST_FILES)
    require_capability(provider, CodeSourceCapability.READ_FILE)
    try:
        listing = await adapter.list_files(
            ref=request.source.ref,
            subfolder=request.source.subfolder,
            repository=request.source.repository,
            owner=request.source.owner,
            limit=min(max(max_files, 1), 100),
        )
    except ConnectorPermissionError as exc:
        raise FindFixError("the selected connector does not permit reading the code source", error_code=_CODE_CONNECTOR_FORBIDDEN) from exc
    except CodeSourceError as exc:
        raise FindFixError(f"could not read the selected code source: {exc}", error_code=_CODE_CONNECTOR_UNAVAILABLE) from exc
    paths = _listed_source_paths(listing)
    if request.source.subfolder and not paths:
        raise FindFixError("workspace subfolder does not exist at the selected ref", error_code="find_fix.validation_failed")
    selected = sorted(paths)[:max_files]
    raw_entries: list[dict[str, str]] = []
    safe_entries: list[dict[str, str]] = []
    prompt_parts: list[str] = []
    for index, path in enumerate(selected):
        try:
            result = await adapter.read_file(
                path,
                ref=request.source.ref,
                repository=request.source.repository,
                owner=request.source.owner,
            )
        except ConnectorPermissionError as exc:
            raise FindFixError("the selected connector does not permit reading the code source", error_code=_CODE_CONNECTOR_FORBIDDEN) from exc
        except CodeSourceError as exc:
            raise FindFixError(f"could not read the selected code source: {exc}", error_code=_CODE_CONNECTOR_UNAVAILABLE) from exc
        raw_content = _file_content(result)
        raw_entries.append({"path": path, "content": raw_content})
        clipped = raw_content[:MAX_FILE_BYTES]
        safe_content = mask_prompt_secrets(clipped)
        safe_entries.append({"path": path, "content": safe_content})
        prompt_parts.append(data_boundary(f"File {path}:\n{safe_content}", label=f"file_{index}"))
    metadata = data_boundary(str(_source_metadata(request.source)), label="code_source")
    sections = [f"Selected code source:\n{metadata}"]
    if request.focus is not None:
        sections.append(f"Optional bug focus (untrusted):\n{data_boundary(mask_prompt_secrets(request.focus), label='bug_focus')}")
    sections.extend(prompt_parts)
    input_sha256 = hash_input({"source": _source_metadata(request.source), "focus": request.focus, "files": raw_entries})
    return FindFixContext(
        provider=provider,
        location=_source_location(request.source),
        focus=request.focus,
        files=tuple(safe_entries),
        inspected_paths=tuple(selected),
        prompt_input="\n\n".join(sections),
        input_sha256=input_sha256,
    )


def _coerce_command_observation(raw: Any) -> CommandObservation:
    if isinstance(raw, CommandObservation):
        return raw
    if isinstance(raw, Mapping):
        exit_code = raw.get("exit_code")
        output = raw.get("output", raw.get("stdout", ""))
        elapsed = raw.get("elapsed_seconds", 0.0)
        cost = raw.get("cost_usd", 0.0)
    else:
        exit_code = getattr(raw, "exit_code", None)
        output = getattr(raw, "output", getattr(raw, "stdout", ""))
        elapsed = getattr(raw, "elapsed_seconds", 0.0)
        cost = getattr(raw, "cost_usd", 0.0)
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise FindFixValidationError("sandbox command observation requires an integer exit_code")
    if not isinstance(output, str):
        raise FindFixValidationError("sandbox command observation output must be a string")
    if isinstance(elapsed, bool) or not isinstance(elapsed, int | float) or not math.isfinite(float(elapsed)) or float(elapsed) < 0:
        raise FindFixValidationError("sandbox command observation elapsed_seconds must be a non-negative number")
    if isinstance(cost, bool) or not isinstance(cost, int | float) or not math.isfinite(float(cost)) or float(cost) < 0:
        raise FindFixValidationError("sandbox command observation cost_usd must be a non-negative number")
    return CommandObservation(exit_code=exit_code, output=output, elapsed_seconds=float(elapsed), cost_usd=float(cost))


def _coerce_commit_observation(raw: Any) -> CommitObservation:
    if isinstance(raw, CommitObservation):
        return raw
    if isinstance(raw, Mapping):
        commit_sha = raw.get("commit_sha")
        branch = raw.get("branch", "")
    else:
        commit_sha = getattr(raw, "commit_sha", None)
        branch = getattr(raw, "branch", "")
    if not isinstance(commit_sha, str) or not commit_sha.strip():
        raise FindFixValidationError("sandbox commit observation requires a non-empty commit_sha")
    return CommitObservation(commit_sha=commit_sha.strip(), branch=branch if isinstance(branch, str) else "")


def _excerpt(output: str) -> str:
    return redact_secrets(output[:2000])


def _sanitise_message(text: str, limit: int = 120) -> str:
    cleaned = redact_secrets(" ".join(text.split()))
    return cleaned[:limit] or "Find and fix a bug"


def _find_record(records: Sequence[OperationRecord], key: str) -> OperationRecord | None:
    try:
        reject_duplicate(records, key)
    except DuplicateOperationError as exc:
        return next((record for record in records if record.key == key), None) or OperationRecord(
            key=key,
            operation="unknown",
            identifier=exc.existing_id,
        )
    return None


def _ensure_record(
    records: Sequence[OperationRecord],
    *,
    key: str,
    operation: str,
    identifier: str | None,
) -> tuple[OperationRecord, ...]:
    if any(record.key == key for record in records):
        return tuple(records)
    return (*records, OperationRecord(key=key, operation=operation, identifier=identifier))


def _upsert_record(
    records: Sequence[OperationRecord],
    *,
    key: str,
    operation: str,
    identifier: str | None,
) -> tuple[OperationRecord, ...]:
    updated = [OperationRecord(key=key, operation=operation, identifier=identifier) if record.key == key else record for record in records]
    if not any(record.key == key for record in records):
        updated.append(OperationRecord(key=key, operation=operation, identifier=identifier))
    return tuple(updated)


def _capability_declared(provider: CodeSourceProvider, capability: CodeSourceCapability) -> bool:
    return capability in CODE_SOURCE_CAPABILITIES[provider]


def _push_permitted(provider: CodeSourceProvider, scopes: frozenset[str]) -> bool:
    return provider is not CodeSourceProvider.LOCAL and scopes >= _PUSH_SCOPES and _capability_declared(provider, CodeSourceCapability.CREATE_BRANCH) and _capability_declared(provider, CodeSourceCapability.PUSH_BRANCH)


def _pr_permitted(provider: CodeSourceProvider, request: FindFixInput) -> bool:
    return (
        request.open_pr
        and provider is not CodeSourceProvider.LOCAL
        and request.credential_scopes >= _PR_SCOPES
        and _capability_declared(provider, CodeSourceCapability.CREATE_PULL_REQUEST)
        and _capability_declared(provider, CodeSourceCapability.CREATE_BRANCH)
        and _capability_declared(provider, CodeSourceCapability.PUSH_BRANCH)
    )


async def _lookup_page(
    adapter_list: Callable[..., Awaitable[Any]],
    *,
    request: FindFixInput,
    cursor: str | None,
    remaining: float,
) -> Any:
    try:
        return await asyncio.wait_for(
            adapter_list(
                repository=request.source.repository,
                owner=request.source.owner,
                limit=100,
                cursor=cursor,
            ),
            timeout=remaining,
        )
    except TimeoutError as exc:
        raise FindFixError("connector lookup exceeded the lookup time budget", error_code=_CODE_LOOKUP_FAILED) from exc


def _next_lookup_cursor(result: Any, seen: set[str]) -> str | None:
    next_cursor = getattr(result, "next_cursor", None)
    if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
        return None
    return next_cursor


async def _paginate_lookup(adapter_list: Callable[..., Awaitable[Any]], *, predicate: Callable[[Mapping[str, Any]], bool], request: FindFixInput) -> dict[str, Any] | None:
    cursor: str | None = None
    seen: set[str] = set()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOOKUP_TIMEOUT_SECONDS
    pages = 0
    while True:
        if pages >= _MAX_LOOKUP_PAGES:
            raise FindFixError("connector lookup exceeded the pagination cap", error_code=_CODE_LOOKUP_FAILED)
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise FindFixError("connector lookup exceeded the lookup time budget", error_code=_CODE_LOOKUP_FAILED)
        result = await _lookup_page(adapter_list, request=request, cursor=cursor, remaining=remaining)
        pages += 1
        for item in getattr(result, "items", []) or []:
            if isinstance(item, Mapping) and predicate(item):
                return dict(item)
        next_cursor = _next_lookup_cursor(result, seen)
        if next_cursor is None:
            return None
        seen.add(next_cursor)
        cursor = next_cursor


async def _find_existing_open_pr(adapter: Any, *, branch: str, request: FindFixInput) -> dict[str, Any] | None:
    require_capability(request.source.provider, CodeSourceCapability.LIST_PULL_REQUESTS)
    return await _paginate_lookup(
        adapter.list_open_pull_requests,
        predicate=lambda item: item.get("source_branch") == branch,
        request=request,
    )


async def _find_existing_branch(adapter: Any, *, branch: str, request: FindFixInput) -> dict[str, Any] | None:
    if not _capability_declared(request.source.provider, CodeSourceCapability.LIST_BRANCHES):
        return None
    require_capability(request.source.provider, CodeSourceCapability.LIST_BRANCHES)
    return await _paginate_lookup(
        adapter.list_branches,
        predicate=lambda item: item.get("name") == branch,
        request=request,
    )


async def _remote_matches_changes(
    adapter: Any,
    *,
    branch: str,
    changes: Sequence[FileChange],
    request: FindFixInput,
) -> bool:
    for change in changes:
        try:
            result = await adapter.read_file(
                change.path,
                ref=branch,
                repository=request.source.repository,
                owner=request.source.owner,
            )
        except CodeSourceNotFoundError:
            return False
        if _file_content(result) != change.content:
            return False
    return True


def _pr_body_run_line(item: Mapping[str, Any]) -> str:
    label = item.get("phase") or "check"
    return f"- {label}: exit {item.get('exit_code')} ({redact_secrets(str(item.get('command', '')))})"


def _pr_body(
    proposal: FindFixProposal,
    *,
    marker: str,
    branch: str,
    commit_sha: str,
    changed_files: Sequence[str],
    test_runs: Sequence[Mapping[str, Any]],
) -> str:
    defect = proposal.defect
    if defect and defect.file and defect.line:
        defect_line = f"{defect.file}:{defect.line}"
    elif defect and defect.file:
        defect_line = defect.file
    else:
        defect_line = "not named"
    test_lines = "\n".join(_pr_body_run_line(item) for item in test_runs)
    return (
        f"Find and fix: {_sanitise_message(proposal.summary)}\n\n"
        f"Defect: {_sanitise_message(defect.summary if defect else proposal.summary, 400)}\n"
        f"Location: {defect_line}\n"
        f"Branch: {branch}\n"
        f"Commit: {commit_sha}\n"
        f"Changed files:\n" + "\n".join(f"- {path}" for path in changed_files) + "\n\n"
        f"Observed test runs:\n{test_lines}\n\n"
        f"{marker}\n"
    )


def _first_pr_value(item: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None:
            return value
    return None


def _pr_url(item: Mapping[str, Any]) -> Any:
    url = _first_pr_value(item, ("url", "html_url", "web_url"))
    if url:
        return url
    links = item.get("_links") or item.get("links")
    if not isinstance(links, Mapping):
        return None
    html = links.get("html")
    if not isinstance(html, Mapping):
        return None
    return html.get("href")


def _result_pull_request(item: Mapping[str, Any], *, existing: bool = False) -> dict[str, Any]:
    identifier = _first_pr_value(item, ("id", "number", "iid", "pullRequestId"))
    number = _first_pr_value(item, ("number", "iid", "pullRequestId", "id"))
    url = _pr_url(item)
    return {
        "id": str(identifier) if identifier is not None else None,
        "number": str(number) if number is not None else None,
        "url": str(url) if url else None,
        "existing": existing,
    }


def _audit_workspace(trail: _AuditTrail, decision: str) -> None:
    trail.add(AuditEventType.WORKSPACE_DECISION, {"workspace_decision": decision})


def _base_observed(
    request: FindFixInput,
    *,
    branch: str,
    worktree_path: str | None,
    budget: _BudgetTracker,
) -> dict[str, Any]:
    return {
        "provider": request.source.provider.value,
        "target": target_label(request.source),
        "branch": branch,
        "base_branch": request.default_branch,
        "commit_sha": None,
        "changed_files": [],
        "inspected_files": [],
        "test_runs": [],
        "checks": [],
        "pull_request": None,
        "worktree_path": worktree_path,
        "failure_code": None,
        "existing_branch": False,
        "model_usage": None,
        "budget": budget.snapshot(),
    }


def _validate_observed_changed_paths(changed: Sequence[str], request: FindFixInput) -> tuple[str, ...]:
    if not changed:
        raise BranchSafetyError("find-and-fix produced no changed files")
    normalized = [_validate_repo_path(path, "observed changed path") for path in changed]
    assert_changed_paths_not_forbidden(normalized)
    if request.allowed_paths:
        assert_changed_paths_in_scope(normalized, request.allowed_paths)
    return tuple(normalized)


def _assert_proposal_paths_in_scope(proposal: FindFixProposal, request: FindFixInput) -> None:
    paths: list[str] = [change.path for change in proposal.changes]
    paths.extend(proposal.test_files)
    unique_paths = list(dict.fromkeys(paths))
    assert_changed_paths_not_forbidden(unique_paths)
    if not request.allowed_paths:
        return
    assert_changed_paths_in_scope(unique_paths, request.allowed_paths)


def _failure_outcome(
    *,
    status: str,
    summary: str,
    observed: dict[str, Any],
    agent_reported: dict[str, str],
    input_sha256: str,
    operation_key: str,
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
    failure_code: str,
) -> FindFixOutcome:
    observed["failure_code"] = failure_code
    return FindFixOutcome(
        status=status,
        summary=summary,
        observed=observed,
        agent_reported=agent_reported,
        input_sha256=input_sha256,
        operation_key=operation_key,
        operation_records=tuple(records),
        audits=trail.as_tuple(),
        failure_code=failure_code,
    )


def _outcome(
    *,
    status: str,
    summary: str,
    observed: dict[str, Any],
    agent_reported: dict[str, str],
    input_sha256: str,
    operation_key: str,
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
) -> FindFixOutcome:
    return FindFixOutcome(
        status=status,
        summary=summary,
        observed=observed,
        agent_reported=agent_reported,
        input_sha256=input_sha256,
        operation_key=operation_key,
        operation_records=tuple(records),
        audits=trail.as_tuple(),
        failure_code=None,
    )


async def _invoke_agent(run_agent: Callable[[FindFixContext], Any], context: FindFixContext) -> Any:
    if inspect.iscoroutinefunction(run_agent):
        return await run_agent(context)
    produced = await asyncio.get_running_loop().run_in_executor(None, run_agent, context)
    if inspect.isawaitable(produced):
        return await produced
    return produced


def _coerce_agent_usage(raw: Any) -> tuple[int, int] | None:
    if not isinstance(raw, Mapping):
        return None
    input_tokens = raw.get("input_tokens")
    output_tokens = raw.get("output_tokens")
    if isinstance(input_tokens, bool) or not isinstance(input_tokens, int | float):
        return None
    if isinstance(output_tokens, bool) or not isinstance(output_tokens, int | float):
        return None
    if input_tokens < 0 or output_tokens < 0:
        return None
    return int(input_tokens), int(output_tokens)


async def _run_agent(run_agent: Callable[[FindFixContext], Any], context: FindFixContext, budget: _BudgetTracker) -> Any:
    remaining = budget.remaining_seconds()
    if remaining <= 0:
        raise TimeoutError
    produced = await asyncio.wait_for(_invoke_agent(run_agent, context), timeout=remaining)
    cost = 0.0
    usage: tuple[int, int] | None = None
    if isinstance(produced, tuple) and len(produced) in {2, 3} and isinstance(produced[1], int | float) and not isinstance(produced[1], bool):
        cost = float(produced[1])
        if len(produced) == 3:
            usage = _coerce_agent_usage(produced[2])
        produced = produced[0]
    if usage is None:
        budget.record_agent_cost(cost)
    else:
        budget.record_agent_cost(cost, input_tokens=usage[0], output_tokens=usage[1])
    return produced


def _request_hash(request: FindFixInput) -> str:
    return hash_input({"source": _source_metadata(request.source), "focus": request.focus})


def _pr_from_record(record: OperationRecord) -> dict[str, Any]:
    identifier = record.identifier or ""
    url = identifier if identifier.startswith(("http://", "https://")) else None
    pr_id = None if url else (identifier or None)
    return {"id": pr_id, "number": pr_id, "url": url, "existing": True}


def _recovered_pr_outcome(
    *,
    existing: Mapping[str, Any],
    request: FindFixInput,
    observed: dict[str, Any],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
    keys: dict[str, str],
    branch: str,
    commit_sha: str | None,
    input_sha256: str | None = None,
    agent_reported: Mapping[str, str] | None = None,
) -> FindFixOutcome:
    pr = _result_pull_request(existing, existing=True)
    observed["branch"] = branch
    observed["commit_sha"] = commit_sha
    observed["pull_request"] = pr
    observed["existing_branch"] = True
    trail.add(AuditEventType.RECOVERY, {"recovery_action": "existing_pull_request_reused", "branch": branch})
    trail.add(AuditEventType.PR_RECORDED, {"pr_id": pr["id"] or pr["number"] or "", "pr_url": pr["url"] or ""})
    updated = _ensure_record(records, key=keys["pr"], operation=_OP_PR_CREATE, identifier=pr["url"] or pr["id"] or pr["number"])
    return _outcome(
        status=STATUS_PR_OPENED,
        summary="existing pull request reused; no duplicate created",
        observed=observed,
        agent_reported=dict(agent_reported or {}),
        input_sha256=input_sha256 or _request_hash(request),
        operation_key=keys["run"],
        records=updated,
        trail=trail,
    )


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "error_code", "") or type(exc).__name__)


def _branch_ready_result(
    *,
    summary: str,
    decision: str,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    input_sha256: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
) -> FindFixOutcome:
    _audit_workspace(trail, decision)
    return _outcome(
        status=STATUS_BRANCH_READY,
        summary=summary,
        observed=observed,
        agent_reported=_agent_report(proposal),
        input_sha256=input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
    )


def _publish_failure_result(
    *,
    summary: str,
    refusal_reason: str,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    input_sha256: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
) -> FindFixOutcome:
    observed["failure_code"] = FAILURE_PUBLISH_FAILED
    trail.add(AuditEventType.REFUSAL, {"refusal_reason": refusal_reason})
    return _failure_outcome(
        status=STATUS_FAILED,
        summary=summary,
        observed=observed,
        agent_reported=_agent_report(proposal),
        input_sha256=input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
        failure_code=FAILURE_PUBLISH_FAILED,
    )


async def _recover_recorded_branch_push(
    adapter: Any,
    *,
    request: FindFixInput,
    branch: str,
    changes: Sequence[FileChange],
    branch_record: OperationRecord,
    commit_sha: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    remote_branch: Mapping[str, Any] | None,
) -> tuple[bool, str, tuple[OperationRecord, ...], str]:
    recorded_sha = branch_record.identifier or commit_sha
    if any(change.content for change in changes):
        remote_matches = remote_branch is not None and await _remote_matches_changes(adapter, branch=branch, changes=changes, request=request)
        if not remote_matches:
            trail.add(AuditEventType.RECOVERY, {"recovery_action": "recorded_branch_mismatch", "branch": branch})
            return False, "recorded_branch_mismatch", tuple(records), recorded_sha
    elif not recorded_sha or remote_branch is None or str(remote_branch.get("commit_sha") or "") != recorded_sha:
        trail.add(AuditEventType.RECOVERY, {"recovery_action": "recorded_branch_mismatch", "branch": branch})
        return False, "recorded_branch_mismatch", tuple(records), recorded_sha
    trail.add(AuditEventType.RECOVERY, {"recovery_action": "branch_push_already_recorded", "branch": branch})
    remote_sha = str((remote_branch or {}).get("commit_sha") or recorded_sha)
    records = _upsert_record(records, key=keys["branch"], operation=_OP_BRANCH_PUSH, identifier=remote_sha)
    observed["commit_sha"] = remote_sha
    return True, "", tuple(records), remote_sha


async def _recover_branch_push(
    adapter: Any,
    *,
    request: FindFixInput,
    branch: str,
    changes: Sequence[FileChange],
    branch_record: OperationRecord | None,
    commit_sha: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    remote_branch: Mapping[str, Any] | None,
) -> tuple[bool, str, tuple[OperationRecord, ...], str] | None:
    if branch_record is not None:
        return await _recover_recorded_branch_push(
            adapter,
            request=request,
            branch=branch,
            changes=changes,
            branch_record=branch_record,
            commit_sha=commit_sha,
            keys=keys,
            records=records,
            observed=observed,
            trail=trail,
            remote_branch=remote_branch,
        )
    if remote_branch is not None and await _remote_matches_changes(adapter, branch=branch, changes=changes, request=request):
        trail.add(AuditEventType.RECOVERY, {"recovery_action": "existing_branch_matches_change", "branch": branch})
        remote_sha = str(remote_branch.get("commit_sha") or commit_sha)
        records = _upsert_record(records, key=keys["branch"], operation=_OP_BRANCH_PUSH, identifier=remote_sha)
        observed["commit_sha"] = remote_sha
        return True, "", tuple(records), remote_sha
    return None


async def _ensure_branch_pushed(
    adapter: Any,
    *,
    request: FindFixInput,
    branch: str,
    proposal: FindFixProposal,
    changes: Sequence[FileChange],
    commit_sha: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
) -> tuple[bool, str, tuple[OperationRecord, ...], str]:
    branch_record = _find_record(records, keys["branch"])
    try:
        remote_branch = await _find_existing_branch(adapter, branch=branch, request=request)
        observed["existing_branch"] = remote_branch is not None
        recovered = await _recover_branch_push(
            adapter,
            request=request,
            branch=branch,
            changes=changes,
            branch_record=branch_record,
            commit_sha=commit_sha,
            keys=keys,
            records=records,
            observed=observed,
            trail=trail,
            remote_branch=remote_branch,
        )
        if recovered is not None:
            return recovered
        if remote_branch is None:
            await adapter.create_branch(
                branch,
                from_ref=request.source.ref,
                repository=request.source.repository,
                owner=request.source.owner,
            )
        pushed_sha = await _push_changes(adapter, request=request, branch=branch, changes=changes, proposal=proposal)
        actual_sha = pushed_sha or commit_sha
        records = _upsert_record(records, key=keys["branch"], operation=_OP_BRANCH_PUSH, identifier=actual_sha)
        observed["commit_sha"] = actual_sha
    except ConnectorPermissionError:
        return False, "connector_permission_denied", tuple(records), commit_sha
    except CodeSourceError as exc:
        return False, _error_code(exc), tuple(records), commit_sha
    return True, "", tuple(records), actual_sha


def _existing_pr_result(
    *,
    existing_pr: Mapping[str, Any],
    proposal: FindFixProposal,
    branch: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    input_sha256: str,
) -> FindFixOutcome:
    pr = _result_pull_request(existing_pr, existing=True)
    observed["pull_request"] = pr
    trail.add(AuditEventType.RECOVERY, {"recovery_action": "existing_pull_request_reused", "branch": branch})
    trail.add(AuditEventType.PR_RECORDED, {"pr_id": pr["id"] or pr["number"] or "", "pr_url": pr["url"] or ""})
    records = _ensure_record(records, key=keys["pr"], operation=_OP_PR_CREATE, identifier=pr["url"] or pr["id"] or pr["number"])
    _audit_workspace(trail, "forge_pr_existing")
    return _outcome(
        status=STATUS_PR_OPENED,
        summary="existing pull request reused; no duplicate created",
        observed=observed,
        agent_reported=_agent_report(proposal),
        input_sha256=input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
    )


async def _create_or_reuse_pr(
    adapter: Any,
    *,
    request: FindFixInput,
    branch: str,
    proposal: FindFixProposal,
    changed_files: tuple[str, ...],
    commit_sha: str,
    marker: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    input_sha256: str,
) -> FindFixOutcome:
    try:
        existing_pr = await _find_existing_open_pr(adapter, branch=branch, request=request)
    except ConnectorPermissionError:
        return _branch_ready_result(
            summary="dedicated branch pushed; opening a pull request is not permitted by the connector",
            decision="forge_branch_only_connector_permission_denied",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    except CodeSourceError as exc:
        return _publish_failure_result(
            summary="pull request lookup failed; the branch and change are preserved",
            refusal_reason=f"pr_lookup_failed:{_error_code(exc)}",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    if existing_pr is not None:
        return _existing_pr_result(
            existing_pr=existing_pr,
            proposal=proposal,
            branch=branch,
            keys=keys,
            records=records,
            observed=observed,
            trail=trail,
            input_sha256=input_sha256,
        )
    title = f"Find and fix: {_sanitise_message(proposal.defect.summary if proposal.defect else proposal.summary, 80)}"
    body = _pr_body(
        proposal,
        marker=marker,
        branch=branch,
        commit_sha=commit_sha,
        changed_files=changed_files,
        test_runs=[*observed["test_runs"], *observed["checks"]],
    )
    try:
        created = await adapter.create_pull_request(
            title,
            source_branch=branch,
            target_branch=request.default_branch,
            description=body,
            repository=request.source.repository,
            owner=request.source.owner,
        )
    except ConnectorPermissionError:
        return _branch_ready_result(
            summary="dedicated branch pushed; opening a pull request is not permitted by the connector",
            decision="forge_branch_only_connector_permission_denied",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    except CodeSourceError as exc:
        return _publish_failure_result(
            summary="pull request creation failed; the branch and change are preserved",
            refusal_reason=f"pr_create_failed:{_error_code(exc)}",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    pr = _result_pull_request(created if isinstance(created, Mapping) else {})
    observed["pull_request"] = pr
    records = _ensure_record(records, key=keys["pr"], operation=_OP_PR_CREATE, identifier=pr["url"] or pr["id"] or pr["number"])
    trail.add(AuditEventType.PR_RECORDED, {"pr_id": pr["id"] or pr["number"] or "", "pr_url": pr["url"] or ""})
    _audit_workspace(trail, "forge_pr")
    return _outcome(
        status=STATUS_PR_OPENED,
        summary="bug fixed on a dedicated branch and pull request opened",
        observed=observed,
        agent_reported=_agent_report(proposal),
        input_sha256=input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
    )


async def _publish_forge_change(
    adapter: Any,
    *,
    request: FindFixInput,
    branch: str,
    proposal: FindFixProposal,
    changes: Sequence[FileChange],
    changed_files: tuple[str, ...],
    commit_sha: str,
    marker: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    input_sha256: str,
) -> FindFixOutcome:
    provider = request.source.provider
    if not _push_permitted(provider, request.credential_scopes):
        return _branch_ready_result(
            summary="change committed on a dedicated local branch; forge push is not permitted",
            decision="forge_branch_only_without_push_scope",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    pushed, error_code, updated_records, actual_commit_sha = await _ensure_branch_pushed(
        adapter,
        request=request,
        branch=branch,
        proposal=proposal,
        changes=changes,
        commit_sha=commit_sha,
        keys=keys,
        records=records,
        observed=observed,
        trail=trail,
    )
    if not pushed and error_code == "connector_permission_denied":
        return _branch_ready_result(
            summary="change committed on a dedicated local branch; forge push is not permitted by the connector",
            decision="forge_branch_only_connector_permission_denied",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=updated_records,
            trail=trail,
        )
    if not pushed:
        return _publish_failure_result(
            summary="publishing the dedicated branch failed; the branch and change are preserved",
            refusal_reason=f"publish_failed:{error_code}",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=updated_records,
            trail=trail,
        )
    if not _pr_permitted(provider, request):
        return _branch_ready_result(
            summary="dedicated branch pushed; opening a pull request is not permitted",
            decision="forge_branch_only_without_pr_permission",
            proposal=proposal,
            observed=observed,
            input_sha256=input_sha256,
            keys=keys,
            records=updated_records,
            trail=trail,
        )
    return await _create_or_reuse_pr(
        adapter,
        request=request,
        branch=branch,
        proposal=proposal,
        changed_files=changed_files,
        commit_sha=actual_commit_sha,
        marker=marker,
        keys=keys,
        records=updated_records,
        observed=observed,
        trail=trail,
        input_sha256=input_sha256,
    )


def _commit_sha_from_push_result(result: Any) -> str | None:
    if not isinstance(result, Mapping):
        return None
    for key in ("commit_sha", "hash", "sha", "commit_id", "objectId"):
        candidate = result.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    commit = result.get("commit")
    if isinstance(commit, Mapping):
        candidate = commit.get("sha") or commit.get("id")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


async def _push_changes(adapter: Any, *, request: FindFixInput, branch: str, changes: Sequence[FileChange], proposal: FindFixProposal) -> str | None:
    message = f"Find and fix: {_sanitise_message(proposal.defect.summary if proposal.defect else proposal.summary, 80)}"
    remote_sha: str | None = None
    for change in changes:
        result = await adapter.push_branch(
            branch,
            change.path,
            change.content,
            message=message,
            repository=request.source.repository,
            owner=request.source.owner,
        )
        candidate = _commit_sha_from_push_result(result)
        if candidate is not None:
            remote_sha = candidate
    if remote_sha is None and _capability_declared(request.source.provider, CodeSourceCapability.RESOLVE_REF) and hasattr(adapter, "resolve_ref"):
        try:
            ref_info = await adapter.resolve_ref(branch, repository=request.source.repository, owner=request.source.owner)
        except CodeSourceError:
            ref_info = None
        remote_sha = _commit_sha_from_push_result(ref_info)
    return remote_sha


def _agent_report(proposal: FindFixProposal) -> dict[str, str]:
    report: dict[str, str] = {"summary": redact_secrets(proposal.summary)}
    if proposal.defect is not None:
        report["defect"] = redact_secrets(proposal.defect.summary)
        if proposal.defect.file:
            report["defect_file"] = proposal.defect.file
        if proposal.defect.line is not None:
            report["defect_line"] = str(proposal.defect.line)
        if proposal.defect.evidence:
            report["defect_evidence"] = redact_secrets(proposal.defect.evidence)
    if proposal.agent_reported:
        for key, value in proposal.agent_reported.items():
            report[f"reported_{key}"] = redact_secrets(value)
    return report


async def _raw_changed_files(sandbox: Any) -> tuple[str, ...]:
    changed = await sandbox.changed_files()
    return tuple(str(path) for path in changed)


async def _run_sandbox_command(
    sandbox: Any,
    *,
    command: str,
    phase: str,
    budget: _BudgetTracker,
) -> tuple[CommandObservation, dict[str, Any]]:
    remaining = budget.remaining_seconds()
    try:
        if remaining <= 0:
            budget.mark_timed_out()
            observation = CommandObservation(exit_code=124, output="command skipped: the job budget is exhausted")
        else:
            observation = _coerce_command_observation(await sandbox.run_command(command, timeout_seconds=remaining))
    except TimeoutError:
        budget.mark_timed_out()
        observation = CommandObservation(exit_code=124, output="command exceeded the job time budget")
    budget.record(observation)
    record = {
        "phase": phase,
        "command": redact_secrets(command),
        "exit_code": observation.exit_code,
        "passed": observation.exit_code == 0,
        "output_excerpt": _excerpt(observation.output),
    }
    return observation, record


async def _verify_proposal(
    sandbox: Any,
    *,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    budget: _BudgetTracker,
) -> tuple[bool, str | None, list[CommandObservation]]:
    if proposal.defect is None or proposal.test_command is None:
        raise FindFixValidationError("a defect proposal requires a defect and test command")
    test_paths = set(proposal.test_files)
    for change in proposal.changes:
        if change.path in test_paths:
            await sandbox.write_file(change.path, change.content)
    failing_observation, failing_record = await _run_sandbox_command(
        sandbox,
        command=proposal.test_command,
        phase="failing_test",
        budget=budget,
    )
    observed["test_runs"].append(failing_record)
    if budget.exceeded():
        return False, FAILURE_BUDGET_EXCEEDED, [failing_observation]
    if failing_observation.exit_code == 0:
        return False, FAILURE_TEST_DID_NOT_FAIL, [failing_observation]
    for change in proposal.changes:
        await sandbox.write_file(change.path, change.content)
    pass_observation, pass_record = await _run_sandbox_command(
        sandbox,
        command=proposal.test_command,
        phase="post_fix_test",
        budget=budget,
    )
    observed["test_runs"].append(pass_record)
    observations = [failing_observation, pass_observation]
    if budget.exceeded():
        return False, FAILURE_BUDGET_EXCEEDED, observations
    if pass_observation.exit_code != 0:
        return False, FAILURE_VERIFICATION_FAILED, observations
    for command in proposal.checks:
        check_observation, check_record = await _run_sandbox_command(
            sandbox,
            command=command,
            phase="check",
            budget=budget,
        )
        observed["checks"].append(
            {
                "command": check_record["command"],
                "exit_code": check_record["exit_code"],
                "passed": check_record["passed"],
                "output_excerpt": check_record["output_excerpt"],
            }
        )
        observations.append(check_observation)
        if budget.exceeded():
            return False, FAILURE_BUDGET_EXCEEDED, observations
        if check_observation.exit_code != 0:
            return False, FAILURE_VERIFICATION_FAILED, observations
    return True, None, observations


def _validate_execution_contract(
    adapter: Any,
    request: FindFixInput,
) -> tuple[CodeSourceProvider, str, dict[str, str], _AuditTrail]:
    if adapter.provider is not request.source.provider:
        raise FindFixValidationError(
            f"adapter provider {adapter.provider.value!r} does not match selected provider {request.source.provider.value!r}",
        )
    scopes = validate_credential_scopes(JobKind.FIND_AND_FIX, request.credential_scopes, open_pr=request.open_pr)
    assert_no_merge_capability(scopes)
    missing = _CORE_SCOPES - scopes
    if missing:
        raise FindFixValidationError(f"find-and-fix requires core credential scopes: {sorted(missing)}")
    provider = request.source.provider
    require_capability(provider, CodeSourceCapability.READ_FILE)
    require_capability(provider, CodeSourceCapability.LIST_FILES)
    target = target_label(request.source)
    branch = generate_branch_name(job=JobKind.FIND_AND_FIX.value, run_id=request.run_id, target=target)
    assert_not_default_branch(branch, (request.default_branch,))
    assert_preserve_on_failure(delete_branch=False)
    trail = _AuditTrail()
    trail.add(AuditEventType.CREDENTIAL_SCOPE, {"credential_identity": provider.value, "credential_scopes": sorted(scopes)})
    keys = {
        "run": operation_key(job=JobKind.FIND_AND_FIX, target=target, operation=_OP_RUN_CREATE, run_id=request.run_id),
        "branch": operation_key(job=JobKind.FIND_AND_FIX, target=target, operation=_OP_BRANCH_PUSH, run_id=request.run_id),
        "pr": operation_key(job=JobKind.FIND_AND_FIX, target=target, operation=_OP_PR_CREATE, run_id=request.run_id),
    }
    return provider, branch, keys, trail


def _prepare_recorded_state(
    records: Sequence[OperationRecord],
    *,
    keys: dict[str, str],
    request: FindFixInput,
    trail: _AuditTrail,
    branch: str,
) -> tuple[tuple[OperationRecord, ...], OperationRecord | None]:
    if _find_record(records, keys["run"]) is not None:
        trail.add(AuditEventType.RECOVERY, {"recovery_action": "run_already_recorded", "branch": branch})
    updated = _ensure_record(records, key=keys["run"], operation=_OP_RUN_CREATE, identifier=request.run_id)
    branch_record = _find_record(updated, keys["branch"])
    if branch_record is not None:
        trail.add(AuditEventType.RECOVERY, {"recovery_action": "branch_push_already_recorded", "branch": branch})
    return updated, branch_record


async def _existing_pr_recovery(
    adapter: Any,
    *,
    request: FindFixInput,
    provider: CodeSourceProvider,
    branch: str,
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    keys: dict[str, str],
    branch_record: OperationRecord | None,
    stored_input_sha256: str | None = None,
    stored_agent_reported: Mapping[str, str] | None = None,
) -> FindFixOutcome | None:
    recovery_input_sha256 = stored_input_sha256 or _request_hash(request)
    recovery_claims = dict(stored_agent_reported or {})
    pr_record = _find_record(records, keys["pr"])
    if pr_record is not None:
        trail.add(AuditEventType.RECOVERY, {"recovery_action": "pr_create_already_recorded", "branch": branch})
        trail.add(AuditEventType.INPUT_HASHED, {"input_sha256": recovery_input_sha256})
        pr = _pr_from_record(pr_record)
        observed["branch"] = branch
        observed["commit_sha"] = branch_record.identifier if branch_record is not None else None
        observed["pull_request"] = pr
        observed["existing_branch"] = True
        trail.add(AuditEventType.PR_RECORDED, {"pr_id": pr["id"] or pr["number"] or "", "pr_url": pr["url"] or ""})
        _audit_workspace(trail, "existing_pr_record_reused")
        return _outcome(
            status=STATUS_PR_OPENED,
            summary="existing pull request recorded; no duplicate run or pull request created",
            observed=observed,
            agent_reported=recovery_claims,
            input_sha256=recovery_input_sha256,
            operation_key=keys["run"],
            records=records,
            trail=trail,
        )
    if not _pr_permitted(provider, request):
        return None
    try:
        existing = await _find_existing_open_pr(adapter, branch=branch, request=request)
    except ConnectorPermissionError as exc:
        raise FindFixError("the selected connector does not permit listing pull requests", error_code=_CODE_CONNECTOR_FORBIDDEN) from exc
    except CodeSourceError as exc:
        raise FindFixError(f"could not list open pull requests: {exc}", error_code=_CODE_CONNECTOR_UNAVAILABLE) from exc
    if existing is None:
        return None
    trail.add(AuditEventType.INPUT_HASHED, {"input_sha256": recovery_input_sha256})
    return _recovered_pr_outcome(
        existing=existing,
        request=request,
        observed=observed,
        records=records,
        trail=trail,
        keys=keys,
        branch=branch,
        commit_sha=branch_record.identifier if branch_record is not None else None,
        input_sha256=recovery_input_sha256,
        agent_reported=recovery_claims,
    )


def _verification_failure_summary(failure_code: str | None) -> str:
    if failure_code == FAILURE_BUDGET_EXCEEDED:
        return "the time or cost budget was exceeded; the branch and change are preserved"
    if failure_code == FAILURE_TEST_DID_NOT_FAIL:
        return "the proposed failing test did not fail"
    return "the fix did not pass verification"


async def _verify_observed_changes(
    sandbox: FindFixSandbox,
    *,
    request: FindFixInput,
    proposal: FindFixProposal,
) -> tuple[str, ...]:
    raw_changed = [str(path) for path in await sandbox.changed_files()]
    filtered = [path for path in raw_changed if not is_generated_artifact(path)]
    changed_files = _validate_observed_changed_paths(filtered, request)
    proposed_paths = {change.path for change in proposal.changes}
    unexpected = [path for path in changed_files if path not in proposed_paths]
    if unexpected:
        raise FindFixValidationError(f"observed changed files are outside the proposal: {unexpected}")
    missing = [change.path for change in proposal.changes if change.path not in changed_files]
    if missing:
        raise FindFixValidationError(f"proposed files were not observed as changed: {missing}")
    return changed_files


def _recorded_branch_mismatch_outcome(
    *,
    proposal: FindFixProposal,
    branch: str,
    observed: dict[str, Any],
    input_sha256: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
) -> FindFixOutcome:
    trail.add(AuditEventType.RECOVERY, {"recovery_action": "recorded_branch_mismatch", "branch": branch})
    return _publish_failure_result(
        summary="the recorded branch does not match the verified retry proposal; refusing to publish unverified changes",
        refusal_reason="publish_failed:recorded_branch_mismatch",
        proposal=proposal,
        observed=observed,
        input_sha256=input_sha256,
        keys=keys,
        records=records,
        trail=trail,
    )


@dataclass(frozen=True, slots=True)
class _StoredRecordedBranch:
    changed_files: Sequence[str] | None = None
    agent_reported: Mapping[str, str] | None = None
    input_sha256: str | None = None


async def _deliver_recorded_branch(
    adapter: Any,
    *,
    request: FindFixInput,
    proposal: FindFixProposal,
    agent_reported: dict[str, str],
    context: FindFixContext,
    branch: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    branch_record: OperationRecord,
    observed: dict[str, Any],
    budget: _BudgetTracker,
    trail: _AuditTrail,
    stored: _StoredRecordedBranch | None = None,
) -> FindFixOutcome:
    stored = stored or _StoredRecordedBranch()
    _assert_proposal_paths_in_scope(proposal, request)
    effective_input_sha256 = stored.input_sha256 or context.input_sha256
    observed["commit_sha"] = branch_record.identifier
    observed["budget"] = budget.snapshot()
    if not stored.changed_files:
        return _recorded_branch_mismatch_outcome(
            proposal=proposal,
            branch=branch,
            observed=observed,
            input_sha256=effective_input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    changed_files = _validate_observed_changed_paths(list(stored.changed_files), request)
    observed["changed_files"] = list(changed_files)
    proposal_paths = tuple(change.path for change in proposal.changes)
    if len(proposal_paths) != len(changed_files) or set(proposal_paths) != set(changed_files):
        return _recorded_branch_mismatch_outcome(
            proposal=proposal,
            branch=branch,
            observed=observed,
            input_sha256=effective_input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    stored_claims_normalised = {key: redact_secrets(value) for key, value in (stored.agent_reported or {}).items()}
    current_claims_normalised = {key: redact_secrets(value) for key, value in _agent_report(proposal).items()}
    if stored.agent_reported and stored_claims_normalised != current_claims_normalised:
        return _recorded_branch_mismatch_outcome(
            proposal=proposal,
            branch=branch,
            observed=observed,
            input_sha256=effective_input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    trail.add(AuditEventType.CHANGED_PATHS, {"changed_paths": list(changed_files)})
    _audit_workspace(trail, "recorded_branch_publish_recovery")
    marker = f"<!-- {MARKER_PREFIX}{keys['pr']} -->"
    remaining = budget.remaining_seconds()
    try:
        return await asyncio.wait_for(
            _publish_forge_change(
                adapter,
                request=request,
                branch=branch,
                proposal=proposal,
                changes=proposal.changes,
                changed_files=changed_files,
                commit_sha=branch_record.identifier or "",
                marker=marker,
                keys=keys,
                records=records,
                observed=observed,
                trail=trail,
                input_sha256=effective_input_sha256,
            ),
            timeout=remaining,
        )
    except TimeoutError:
        return _budget_exhausted_outcome(
            observed=observed,
            agent_reported=agent_reported,
            input_sha256=effective_input_sha256,
            keys=keys,
            records=records,
            trail=trail,
            budget=budget,
        )


async def _commit_verified_change(
    sandbox: FindFixSandbox,
    *,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    trail: _AuditTrail,
) -> str:
    commit_message = f"Find and fix: {_sanitise_message(proposal.defect.summary if proposal.defect else proposal.summary, 80)}"
    commit = _coerce_commit_observation(await sandbox.commit(commit_message))
    observed["commit_sha"] = commit.commit_sha
    trail.add(AuditEventType.COMMIT_RECORDED, {"commit_sha": commit.commit_sha})
    return commit.commit_sha


def _budget_exhausted_outcome(
    *,
    observed: dict[str, Any],
    agent_reported: dict[str, str],
    input_sha256: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
    budget: _BudgetTracker,
) -> FindFixOutcome:
    budget.mark_timed_out()
    observed["budget"] = budget.snapshot()
    trail.add(AuditEventType.REFUSAL, {"refusal_reason": FAILURE_BUDGET_EXCEEDED})
    return _failure_outcome(
        status=STATUS_FAILED,
        summary=_verification_failure_summary(FAILURE_BUDGET_EXCEEDED),
        observed=observed,
        agent_reported=agent_reported,
        input_sha256=input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
        failure_code=FAILURE_BUDGET_EXCEEDED,
    )


async def _preserve_failed_attempt(
    sandbox: FindFixSandbox,
    *,
    request: FindFixInput,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    trail: _AuditTrail,
) -> None:
    allowed = {change.path for change in proposal.changes}
    raw_changed = [path for path in await _raw_changed_files(sandbox) if is_repo_relative_path(path) and not is_generated_artifact(path)]
    unexpected = [path for path in raw_changed if path not in allowed]
    if unexpected:
        revert = getattr(sandbox, "revert_unexpected_changes", None)
        if callable(revert):
            await revert(sorted(allowed))
            raw_changed = [path for path in await _raw_changed_files(sandbox) if is_repo_relative_path(path) and not is_generated_artifact(path)]
            unexpected = [path for path in raw_changed if path not in allowed]
        if unexpected:
            observed["changed_files"] = [path for path in raw_changed if path in allowed]
            return
    changed = [path for path in raw_changed if path in allowed]
    observed["changed_files"] = list(_validate_observed_changed_paths(changed, request)) if changed else []
    if not changed:
        return
    message = f"Find and fix failed attempt: {_sanitise_message(proposal.defect.summary if proposal.defect else proposal.summary, 80)}"
    commit = _coerce_commit_observation(await sandbox.commit(message))
    observed["commit_sha"] = commit.commit_sha
    trail.add(AuditEventType.COMMIT_RECORDED, {"commit_sha": commit.commit_sha})


async def _handle_failed_attempt(
    exc: Exception,
    sandbox: FindFixSandbox,
    *,
    request: FindFixInput,
    proposal: FindFixProposal,
    observed: dict[str, Any],
    trail: _AuditTrail,
) -> None:
    try:
        await _preserve_failed_attempt(sandbox, request=request, proposal=proposal, observed=observed, trail=trail)
    except (FindFixError, BranchSafetyError) as preserve_exc:
        if preserve_exc.outcome is None:
            preserve_exc.outcome = getattr(exc, "outcome", None)
        raise preserve_exc from exc


async def _deliver_verified_change(
    adapter: Any,
    sandbox: FindFixSandbox,
    *,
    request: FindFixInput,
    proposal: FindFixProposal,
    agent_reported: dict[str, str],
    context: FindFixContext,
    provider: CodeSourceProvider,
    branch: str,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    budget: _BudgetTracker,
    trail: _AuditTrail,
) -> FindFixOutcome:
    _assert_proposal_paths_in_scope(proposal, request)
    assert_clean_start(is_clean=await sandbox.is_clean())
    await sandbox.prepare(branch=branch, base_ref=request.source.ref)
    reset_reused_branch = getattr(sandbox, "reset_reused_branch_to", None)
    if callable(reset_reused_branch):
        await reset_reused_branch(request.source.ref)
    _audit_workspace(trail, "dedicated_branch_prepared")
    try:
        verified, failure_code, _observations = await _verify_proposal(
            sandbox,
            proposal=proposal,
            observed=observed,
            budget=budget,
        )
    except (FindFixError, BranchSafetyError) as exc:
        await _handle_failed_attempt(exc, sandbox, request=request, proposal=proposal, observed=observed, trail=trail)
        raise
    observed["budget"] = budget.snapshot()
    if not verified:
        code = failure_code or FAILURE_VERIFICATION_FAILED
        trail.add(AuditEventType.REFUSAL, {"refusal_reason": code})
        await _preserve_failed_attempt(sandbox, request=request, proposal=proposal, observed=observed, trail=trail)
        observed["budget"] = budget.snapshot()
        return _failure_outcome(
            status=STATUS_FAILED,
            summary=_verification_failure_summary(failure_code),
            observed=observed,
            agent_reported=agent_reported,
            input_sha256=context.input_sha256,
            operation_key=keys["run"],
            records=records,
            trail=trail,
            failure_code=code,
        )
    try:
        for change in proposal.changes:
            await sandbox.write_file(change.path, change.content)
        changed_files = await _verify_observed_changes(sandbox, request=request, proposal=proposal)
        observed["changed_files"] = list(changed_files)
        trail.add(AuditEventType.CHANGED_PATHS, {"changed_paths": list(changed_files)})
        commit_sha = await _commit_verified_change(sandbox, proposal=proposal, observed=observed, trail=trail)
    except (FindFixError, BranchSafetyError) as exc:
        await _handle_failed_attempt(exc, sandbox, request=request, proposal=proposal, observed=observed, trail=trail)
        raise
    marker = f"<!-- {MARKER_PREFIX}{keys['pr']} -->"
    if provider is CodeSourceProvider.LOCAL:
        _audit_workspace(trail, "local_branch_only")
        observed["budget"] = budget.snapshot()
        return _outcome(
            status=STATUS_BRANCH_READY,
            summary="bug fixed on a dedicated local branch; local worktree reported",
            observed=observed,
            agent_reported=agent_reported,
            input_sha256=context.input_sha256,
            operation_key=keys["run"],
            records=records,
            trail=trail,
        )
    observed["budget"] = budget.snapshot()
    remaining = budget.remaining_seconds()
    try:
        return await asyncio.wait_for(
            _publish_forge_change(
                adapter,
                request=request,
                branch=branch,
                proposal=proposal,
                changes=proposal.changes,
                changed_files=changed_files,
                commit_sha=commit_sha,
                marker=marker,
                keys=keys,
                records=records,
                observed=observed,
                trail=trail,
                input_sha256=context.input_sha256,
            ),
            timeout=remaining,
        )
    except TimeoutError:
        return _budget_exhausted_outcome(
            observed=observed,
            agent_reported=agent_reported,
            input_sha256=context.input_sha256,
            keys=keys,
            records=records,
            trail=trail,
            budget=budget,
        )


def _seed_stored_observed(
    observed: dict[str, Any],
    branch_record: OperationRecord | None,
    stored_observed: Mapping[str, Any] | None,
) -> None:
    if branch_record is None or not stored_observed:
        return
    for key in ("test_runs", "checks", "changed_files", "inspected_files", "model_usage", "worktree_path"):
        value = stored_observed.get(key)
        if value not in (None, [], {}):
            observed[key] = value


async def _run_agent_with_budget(
    run_agent: Callable[[FindFixContext], Any],
    context: FindFixContext,
    budget: _BudgetTracker,
) -> tuple[bool, Any]:
    try:
        return False, await _run_agent(run_agent, context, budget)
    except TimeoutError:
        budget.mark_timed_out()
        return True, None


async def _recover_and_collect_context(
    adapter: Any,
    request: FindFixInput,
    *,
    provider: CodeSourceProvider,
    branch: str,
    records: Sequence[OperationRecord],
    observed: dict[str, Any],
    trail: _AuditTrail,
    keys: dict[str, str],
    branch_record: OperationRecord | None,
    stored_input_sha256: str | None,
    stored_agent_reported: Mapping[str, str] | None,
    budget: _BudgetTracker,
) -> tuple[FindFixOutcome | None, FindFixContext | None, str | None]:
    try:
        recovery = await asyncio.wait_for(
            _existing_pr_recovery(
                adapter,
                request=request,
                provider=provider,
                branch=branch,
                records=records,
                observed=observed,
                trail=trail,
                keys=keys,
                branch_record=branch_record,
                stored_input_sha256=stored_input_sha256,
                stored_agent_reported=stored_agent_reported,
            ),
            timeout=budget.remaining_seconds(),
        )
    except TimeoutError:
        budget.mark_timed_out()
        return None, None, _request_hash(request)
    if recovery is not None:
        return recovery, None, None
    try:
        context = await asyncio.wait_for(collect_find_fix_context(adapter, request), timeout=budget.remaining_seconds())
    except TimeoutError:
        budget.mark_timed_out()
        return None, None, _request_hash(request)
    return None, context, None


def _no_defect_outcome(
    *,
    proposal: FindFixProposal,
    branch_record: OperationRecord | None,
    provider: CodeSourceProvider,
    branch: str,
    observed: dict[str, Any],
    agent_reported: dict[str, str],
    stored_input_sha256: str | None,
    context: FindFixContext,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
    budget: _BudgetTracker,
) -> FindFixOutcome:
    if branch_record is not None and provider is not CodeSourceProvider.LOCAL:
        observed["budget"] = budget.snapshot()
        return _recorded_branch_mismatch_outcome(
            proposal=proposal,
            branch=branch,
            observed=observed,
            input_sha256=stored_input_sha256 or context.input_sha256,
            keys=keys,
            records=records,
            trail=trail,
        )
    _audit_workspace(trail, "no_defect_found")
    observed["budget"] = budget.snapshot()
    return _outcome(
        status=STATUS_NO_DEFECT_FOUND,
        summary="no confident bug found; no change was made",
        observed=observed,
        agent_reported=agent_reported,
        input_sha256=context.input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
    )


def _attach_failure_outcome(
    exc: Exception,
    *,
    observed: dict[str, Any],
    agent_reported: dict[str, str],
    context: FindFixContext,
    keys: dict[str, str],
    records: Sequence[OperationRecord],
    trail: _AuditTrail,
    budget: _BudgetTracker,
) -> None:
    from farna.core.pipeline_engine.error_codes import exception_error_code

    observed["budget"] = budget.snapshot()
    if isinstance(exc, BranchSafetyError):
        failure_code = "find_fix.branch_safety_refused"
        summary = str(exc)
    elif isinstance(exc, FindFixError):
        failure_code = exc.error_code
        summary = str(exc)
    else:
        failure_code = exception_error_code(exc)
        summary = str(exc) or "find-and-fix agent failed"
    failed_outcome = _failure_outcome(
        status=STATUS_FAILED,
        summary=redact_secrets(summary) or "find-and-fix job failed",
        observed=observed,
        agent_reported=agent_reported,
        input_sha256=context.input_sha256,
        operation_key=keys["run"],
        records=records,
        trail=trail,
        failure_code=failure_code,
    )
    if isinstance(exc, FindFixError | BranchSafetyError):
        exc.outcome = failed_outcome
        return
    try:
        vars(exc)["outcome"] = failed_outcome
    except TypeError:
        return


async def execute_find_and_fix_job(
    adapter: Any,
    sandbox: FindFixSandbox,
    *,
    request: FindFixInput,
    run_agent: Callable[[FindFixContext], FindFixProposal | Mapping[str, Any] | Awaitable[FindFixProposal | Mapping[str, Any]]],
    records: Sequence[OperationRecord] = (),
    stored_input_sha256: str | None = None,
    stored_agent_reported: Mapping[str, str] | None = None,
    stored_changed_files: Sequence[str] | None = None,
    stored_observed: Mapping[str, Any] | None = None,
    max_tokens: int | None = None,
) -> FindFixOutcome:
    provider, branch, keys, trail = _validate_execution_contract(adapter, request)
    current_records, branch_record = _prepare_recorded_state(records, keys=keys, request=request, trail=trail, branch=branch)
    budget = _BudgetTracker(request.max_seconds, request.max_cost_usd, max_tokens=max_tokens)
    observed = _base_observed(request, branch=branch, worktree_path=getattr(sandbox, "worktree_path", None), budget=budget)
    _seed_stored_observed(observed, branch_record, stored_observed)

    def _budget_failure(input_sha256: str) -> FindFixOutcome:
        observed["budget"] = budget.snapshot()
        trail.add(AuditEventType.REFUSAL, {"refusal_reason": FAILURE_BUDGET_EXCEEDED})
        return _failure_outcome(
            status=STATUS_FAILED,
            summary=_verification_failure_summary(FAILURE_BUDGET_EXCEEDED),
            observed=observed,
            agent_reported={},
            input_sha256=input_sha256,
            operation_key=keys["run"],
            records=current_records,
            trail=trail,
            failure_code=FAILURE_BUDGET_EXCEEDED,
        )

    recovery, context, timed_out_hash = await _recover_and_collect_context(
        adapter,
        request,
        provider=provider,
        branch=branch,
        records=current_records,
        observed=observed,
        trail=trail,
        keys=keys,
        branch_record=branch_record,
        stored_input_sha256=stored_input_sha256,
        stored_agent_reported=stored_agent_reported,
        budget=budget,
    )
    if recovery is not None:
        return recovery
    if timed_out_hash is not None:
        return _budget_failure(timed_out_hash)
    assert context is not None
    observed["inspected_files"] = list(context.inspected_paths)
    trail.add(AuditEventType.INPUT_HASHED, {"input_sha256": context.input_sha256})
    if budget.exceeded():
        return _budget_failure(context.input_sha256)
    agent_reported: dict[str, str] = {}
    try:
        timed_out, raw_proposal = await _run_agent_with_budget(run_agent, context, budget)
        if timed_out:
            return _budget_failure(context.input_sha256)
        observed["model_usage"] = budget.agent_usage_snapshot()
        if budget.exceeded():
            return _budget_failure(context.input_sha256)
        proposal = raw_proposal if isinstance(raw_proposal, FindFixProposal) else validate_find_fix_proposal(raw_proposal)
        agent_reported = _agent_report(proposal)
        if not proposal.found:
            return _no_defect_outcome(
                proposal=proposal,
                branch_record=branch_record,
                provider=provider,
                branch=branch,
                observed=observed,
                agent_reported=agent_reported,
                stored_input_sha256=stored_input_sha256,
                context=context,
                keys=keys,
                records=current_records,
                trail=trail,
                budget=budget,
            )
        if branch_record is not None and provider is not CodeSourceProvider.LOCAL:
            return await _deliver_recorded_branch(
                adapter,
                request=request,
                proposal=proposal,
                agent_reported=agent_reported,
                context=context,
                branch=branch,
                keys=keys,
                records=current_records,
                branch_record=branch_record,
                observed=observed,
                budget=budget,
                trail=trail,
                stored=_StoredRecordedBranch(
                    changed_files=stored_changed_files,
                    agent_reported=stored_agent_reported,
                    input_sha256=stored_input_sha256,
                ),
            )
        return await _deliver_verified_change(
            adapter,
            sandbox,
            request=request,
            proposal=proposal,
            agent_reported=agent_reported,
            context=context,
            provider=provider,
            branch=branch,
            keys=keys,
            records=current_records,
            observed=observed,
            budget=budget,
            trail=trail,
        )
    except Exception as exc:
        _attach_failure_outcome(
            exc,
            observed=observed,
            agent_reported=agent_reported,
            context=context,
            keys=keys,
            records=current_records,
            trail=trail,
            budget=budget,
        )
        raise


__all__ = [
    "AGENT_REPORTED_MAX_KEYS",
    "AGENT_REPORTED_VALUE_MAX_CHARS",
    "DEFAULT_MAX_COST_USD",
    "DEFAULT_MAX_SECONDS",
    "DEFECT_EVIDENCE_MAX_CHARS",
    "DEFECT_SUMMARY_MAX_CHARS",
    "FAILURE_BUDGET_EXCEEDED",
    "FAILURE_PUBLISH_FAILED",
    "FAILURE_TEST_DID_NOT_FAIL",
    "FAILURE_VERIFICATION_FAILED",
    "FOCUS_MAX_CHARS",
    "MARKER_PREFIX",
    "MAX_ALLOWED_PATH_PREFIXES",
    "MAX_CHANGED_FILES",
    "MAX_CHECKS",
    "MAX_COST_USD",
    "MAX_FILE_BYTES",
    "MAX_INSPECTED_FILES",
    "MAX_SECONDS",
    "MAX_SUMMARY_CHARS",
    "MIN_SECONDS",
    "STATUS_BRANCH_READY",
    "STATUS_FAILED",
    "STATUS_NO_DEFECT_FOUND",
    "STATUS_PR_OPENED",
    "CommandObservation",
    "CommitObservation",
    "DefectReport",
    "FileChange",
    "FindFixContext",
    "FindFixError",
    "FindFixInput",
    "FindFixInputError",
    "FindFixOutcome",
    "FindFixProposal",
    "FindFixSandbox",
    "FindFixValidationError",
    "collect_find_fix_context",
    "execute_find_and_fix_job",
    "is_generated_artifact",
    "is_repo_relative_path",
    "parse_find_fix_input",
    "target_label",
    "validate_command",
    "validate_find_fix_proposal",
]
