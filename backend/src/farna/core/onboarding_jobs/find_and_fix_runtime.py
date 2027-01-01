from __future__ import annotations

import asyncio
import configparser
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from langchain_core.messages import HumanMessage
from sqlalchemy import or_, select

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.code_source import (
    CodeSourceAdapter,
    CodeSourceList,
    CodeSourceProvider,
)
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.cost_controller.breakdown.params import INPUT_TOKEN_RATE, OUTPUT_TOKEN_RATE
from farna.core.library_service.onboarding_find_fix import FIND_FIX_INPUT_SCHEMA, FIND_FIX_PROMPT
from farna.core.model_backend_hub import BackendDecryptError, BackendNotFoundError, BackendUnavailableError
from farna.core.onboarding_jobs.agent_reply import GIT_QUIET as _GIT_QUIET
from farna.core.onboarding_jobs.agent_reply import extract_json_object as _extract_json_object_impl
from farna.core.onboarding_jobs.agent_reply import response_text as _response_text
from farna.core.onboarding_jobs.audit import AuditEvent, build_audit_event
from farna.core.onboarding_jobs.branch_safety import BranchSafetyError, assert_valid_ref_name
from farna.core.onboarding_jobs.contracts import JobKind, allowed_scopes_for
from farna.core.onboarding_jobs.find_and_fix import (
    MAX_FILE_BYTES,
    STATUS_BRANCH_READY,
    STATUS_FAILED,
    STATUS_PR_OPENED,
    CommandObservation,
    CommitObservation,
    DefectReport,
    FileChange,
    FindFixContext,
    FindFixError,
    FindFixInput,
    FindFixInputError,
    FindFixOutcome,
    FindFixProposal,
    FindFixValidationError,
    execute_find_and_fix_job,
    is_generated_artifact,
    is_repo_relative_path,
    parse_find_fix_input,
    target_label,
    validate_command,
)
from farna.core.onboarding_jobs.idempotency import OPERATIONS, OperationRecord, operation_key
from farna.core.onboarding_jobs.policy import OnboardingJobPolicy
from farna.core.pricing import get_pricing
from farna.core.runtime_provider import RuntimeProviderError
from farna.core.runtime_provider.process_sandbox import (
    ProcessSandbox,
    SandboxExecutorUnavailableError,
    SandboxPolicy,
)
from farna.core.team_visibility import connector_team_mismatch, model_backend_team_mismatch
from farna.core.workspace_paths import WorkspacePathValidationError, validate_host_workspace_path, validate_path_within_root
from farna.db.background import background_session
from farna.db.crud.run_node_outputs import read_run_outputs
from farna.db.models.agent import Agent
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.model_backend import ModelBackend

_INPUT_SCHEMA_FIELDS = frozenset(FIND_FIX_INPUT_SCHEMA["properties"]) | {"run_id"}
_CODE_SANDBOX_VIOLATION = "find_fix.sandbox_violation"
_CODE_GIT_FAILED = "find_fix.git_failed"
_CODE_INVALID_BRANCH = "find_fix.invalid_branch"
_CODE_VALIDATION_FAILED = "find_fix.validation_failed"
_CODE_WORKSPACE_INVALID = "find_fix.workspace_invalid"
_CODE_GIT_TIMEOUT = "find_fix.git_timeout"
_CODE_PREPARE_FAILED = "find_fix.prepare_failed"
_CODE_COMMIT_FAILED = "find_fix.commit_failed"
_CODE_MODEL_BACKEND_UNAVAILABLE = "find_fix.model_backend_unavailable"
_GIT_QUOTEPATH_OFF = "core.quotepath=false"
_GITATTRIBUTES = ".gitattributes"
_GIT_LS_FILES = "ls-files"
_GIT_REV_PARSE = "rev-parse"
_GIT_LITERAL_PATHSPECS = "--literal-pathspecs"
_MSG_TOO_MANY_METADATA = "too many git metadata files to snapshot"
_MSG_MODEL_BACKEND_UNAVAILABLE = "the selected model backend is unavailable"
_GIT_TIMEOUT_SECONDS = 60.0
_MAX_GIT_CONFIG_BYTES = 1024 * 1024
_MAX_METADATA_PATHS = 10000
_MAX_METADATA_FILE_BYTES = 64 * 1024 * 1024
_MAX_IGNORED_HASH_BYTES = 1024 * 1024
_MAX_COMMAND_OUTPUT_BYTES = 4096
_IGNORED_PRUNED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
        ".hypothesis",
        ".turbo",
        ".parcel-cache",
        ".angular",
        ".nyc_output",
        ".gradle",
        ".kotlin",
        ".bundle",
        "bin",
        "TestResults",
        "dist",
        "build",
        "coverage",
        "htmlcov",
        "target",
        ".next",
        "vendor",
        "out",
        "obj",
    }
)
_SNAPSHOT_PRUNED_DIRS = _IGNORED_PRUNED_DIRS
_SOURCE_PRUNED_DIRS = _IGNORED_PRUNED_DIRS
_IGNORED_PRUNED_FILES = frozenset({".eslintcache", ".coverage", ".rspec_status", "tsconfig.tsbuildinfo"})
_MAX_IGNORED_HASH_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_WORKSPACE_WALK_ENTRIES = 50_000
_SCRUBBED_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TMP",
    "TEMP",
    "VIRTUAL_ENV",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
)


def _scrubbed_command_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _SCRUBBED_ENV_KEYS if key in os.environ}
    env["HOME"] = tempfile.gettempdir()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


async def _reap_process(process: Any) -> None:
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()


def _git_command_env() -> dict[str, str]:
    env = _scrubbed_command_env()
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return env


def _run_git_bounded(args: list[str], *, root: Path, env: dict[str, str], max_bytes: int, timeout_seconds: float) -> tuple[int, bytes, str, bool, bool]:
    try:
        process = subprocess.Popen(  # noqa: S603  # fixed read-only git argv, git resolved from PATH
            args,
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise FindFixError(f"could not start git: {exc}", error_code=_CODE_GIT_FAILED) from exc
    timed_out = threading.Event()

    def _kill_for_timeout() -> None:
        timed_out.set()
        with contextlib.suppress(OSError):
            process.kill()

    timer = threading.Timer(timeout_seconds, _kill_for_timeout)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    total = 0
    truncated = False
    stdout_pipe = cast(Any, process.stdout)
    stderr_pipe = cast(Any, process.stderr)
    try:
        while total < max_bytes:
            chunk = stdout_pipe.read(min(65536, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        truncated = total >= max_bytes
        if truncated and process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()
        try:
            returncode = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            truncated = True
            with contextlib.suppress(OSError):
                process.kill()
            returncode = process.wait()
        stderr = stderr_pipe.read(4096).decode("utf-8", errors="replace")
        return returncode, b"".join(chunks), stderr, truncated, timed_out.is_set()
    finally:
        timer.cancel()
        with contextlib.suppress(Exception):
            stdout_pipe.close()
        with contextlib.suppress(Exception):
            stderr_pipe.close()


def _parse_ref_listing(text: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    found_subfolder_path = False
    for raw in text.split("\0"):
        if not raw or not is_repo_relative_path(raw):
            continue
        found_subfolder_path = True
        if any(part in _SOURCE_PRUNED_DIRS for part in raw.split("/")):
            continue
        items.append({"path": raw})
        if len(items) >= limit:
            break
    return items, found_subfolder_path


class _LocalCodeSourceAdapter:
    provider = CodeSourceProvider.LOCAL

    def __init__(self, root: Path) -> None:
        self._root = root

    async def list_files(
        self,
        *,
        ref: str | None = None,
        subfolder: str | None = None,
        repository: str | None = None,
        owner: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> CodeSourceList:
        del repository, owner, cursor
        try:
            return await asyncio.to_thread(self._list_files_sync, subfolder, limit, ref)
        except WorkspacePathValidationError as exc:
            raise FindFixError(f"workspace subfolder is invalid: {exc.code}", error_code=_CODE_VALIDATION_FAILED) from exc

    def _list_ref_files(self, ref: str, subfolder_rel: str, limit: int) -> CodeSourceList:
        try:
            assert_valid_ref_name(ref)
        except BranchSafetyError as exc:
            raise FindFixError(str(exc), error_code=_CODE_INVALID_BRANCH) from exc
        args = ["git", _GIT_LITERAL_PATHSPECS, "-c", _GIT_QUOTEPATH_OFF, "ls-tree", "-r", "--name-only", "-z", ref]
        if subfolder_rel:
            args.extend(["--", subfolder_rel])
        returncode, stdout, _stderr, truncated, timed_out = _run_git_bounded(
            args,
            root=self._root,
            env=_git_command_env(),
            max_bytes=16 * 1024 * 1024,
            timeout_seconds=_GIT_TIMEOUT_SECONDS,
        )
        if timed_out:
            raise FindFixError("timed out listing files at the selected ref", error_code=_CODE_GIT_TIMEOUT)
        if returncode != 0 and not truncated:
            raise FindFixError("could not list files at the selected ref", error_code=_CODE_GIT_FAILED)
        text = stdout.decode("utf-8", errors="replace")
        if truncated and not text.endswith("\0"):
            text = text.rsplit("\0", 1)[0]
        items, found_subfolder_path = _parse_ref_listing(text, limit)
        if truncated and len(items) < limit:
            raise FindFixError("repository file listing is too large to inspect safely", error_code=_CODE_GIT_FAILED)
        if subfolder_rel and not found_subfolder_path:
            raise FindFixError("workspace subfolder does not exist at the selected ref", error_code=_CODE_VALIDATION_FAILED)
        return CodeSourceList(provider=CodeSourceProvider.LOCAL, items=items, limit=limit)

    @staticmethod
    def _pruned_walk_dirs(current: Path, dirnames: list[str]) -> list[str]:
        return [name for name in sorted(dirnames) if name not in _SOURCE_PRUNED_DIRS and not (current / name).is_symlink()]

    def _local_file_entry(self, current: Path, filename: str) -> dict[str, Any] | None:
        path = current / filename
        if path.is_symlink() or not path.is_file():
            return None
        relative = path.relative_to(self._root).as_posix()
        if any(part.lower() == ".git" for part in relative.split("/")):
            return None
        return {"path": relative}

    def _list_files_sync(self, subfolder: str | None, limit: int, ref: str | None = None) -> CodeSourceList:
        if ref is not None:
            subfolder_rel = (subfolder or "").strip()
            if subfolder_rel and not is_repo_relative_path(subfolder_rel):
                raise FindFixError("workspace subfolder is invalid", error_code=_CODE_VALIDATION_FAILED)
            return self._list_ref_files(ref, subfolder_rel, limit)
        base = validate_path_within_root(self._root / subfolder, self._root) if subfolder else self._root
        items: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = self._pruned_walk_dirs(current, dirnames)
            for filename in sorted(filenames):
                entry = self._local_file_entry(current, filename)
                if entry is None:
                    continue
                items.append(entry)
                if len(items) >= limit:
                    return CodeSourceList(provider=CodeSourceProvider.LOCAL, items=items, limit=limit)
        return CodeSourceList(provider=CodeSourceProvider.LOCAL, items=items, limit=limit)

    async def read_file(
        self,
        path: str,
        *,
        ref: str | None = None,
        repository: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        del repository, owner
        return await asyncio.to_thread(self._read_file_sync, path, ref)

    def _read_file_sync(self, path: str, ref: str | None = None) -> dict[str, Any]:
        if not is_repo_relative_path(path):
            raise FindFixError("path must be repository-relative", error_code=_CODE_VALIDATION_FAILED)
        if ref is not None:
            try:
                assert_valid_ref_name(ref)
            except BranchSafetyError as exc:
                raise FindFixError(str(exc), error_code=_CODE_INVALID_BRANCH) from exc
            returncode, stdout, _stderr, truncated, timed_out = _run_git_bounded(
                ["git", "-c", _GIT_QUOTEPATH_OFF, "show", f"{ref}:{path}"],
                root=self._root,
                env=_git_command_env(),
                max_bytes=MAX_FILE_BYTES * 4,
                timeout_seconds=_GIT_TIMEOUT_SECONDS,
            )
            if timed_out:
                raise FindFixError("timed out reading a file at the selected ref", error_code=_CODE_GIT_TIMEOUT)
            if returncode != 0 and not truncated:
                raise FindFixError(f"file is not present at the selected ref: {path}", error_code=_CODE_VALIDATION_FAILED)
            return {"path": path, "content": stdout.decode("utf-8", errors="replace")}
        target = validate_path_within_root(self._root / path, self._root)
        with target.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES * 4)
        return {"path": path, "content": data.decode("utf-8", errors="replace")}


class _LocalGitSandbox:
    def __init__(
        self,
        root: Path,
        *,
        timeout_seconds: int,
        sandbox: ProcessSandbox | None = None,
    ) -> None:
        self._root = root
        self._timeout = max(1, timeout_seconds)
        self._branch = ""
        self._reused_existing_branch = False
        self._written_paths: set[str] = set()
        self._sandbox = sandbox or ProcessSandbox()

    @property
    def worktree_path(self) -> str:
        return str(self._root)

    def _validate_linked_gitdir(self, marker: Path, target: Path) -> Path:
        if target.is_symlink():
            raise FindFixError("workspace gitdir must not be a symbolic link", error_code=_CODE_SANDBOX_VIOLATION)
        resolved = target.resolve()
        root_resolved = self._root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
        backref = resolved / "gitdir"
        if backref.is_symlink() or not backref.is_file():
            raise FindFixError("workspace gitdir points outside the workspace root", error_code=_CODE_SANDBOX_VIOLATION)
        try:
            raw_backref = backref.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise FindFixError(f"could not inspect linked worktree gitdir: {exc}", error_code=_CODE_SANDBOX_VIOLATION) from exc
        backref_target = Path(raw_backref)
        if not backref_target.is_absolute():
            backref_target = resolved / backref_target
        if backref_target.resolve() != marker.resolve():
            raise FindFixError("workspace gitdir points to another repository", error_code=_CODE_SANDBOX_VIOLATION)
        return resolved

    def _git_dir(self) -> Path | None:
        marker = self._root / ".git"
        if marker.is_symlink():
            raise FindFixError("workspace .git must not be a symbolic link", error_code=_CODE_SANDBOX_VIOLATION)
        if marker.is_dir():
            return marker
        if not marker.is_file():
            return None
        try:
            first_line = marker.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError, UnicodeDecodeError):
            return None
        if not first_line.startswith("gitdir:"):
            return None
        raw_target = first_line.split(":", 1)[1].strip()
        if not raw_target:
            return None
        target = Path(raw_target)
        if not target.is_absolute():
            target = self._root / target
        return self._validate_linked_gitdir(marker, target)

    def _git_common_dir(self, git_dir: Path) -> Path:
        commondir = git_dir / "commondir"
        if commondir.is_symlink():
            raise FindFixError("git common directory pointer is a symbolic link", error_code=_CODE_SANDBOX_VIOLATION)
        if not commondir.is_file():
            return git_dir
        try:
            raw_target = commondir.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise FindFixError(f"could not inspect git common directory: {exc}", error_code=_CODE_SANDBOX_VIOLATION) from exc
        if not raw_target:
            raise FindFixError("git common directory pointer is empty", error_code=_CODE_SANDBOX_VIOLATION)
        target = Path(raw_target)
        resolved = target.resolve() if target.is_absolute() else (git_dir / target).resolve()
        if resolved != git_dir and resolved not in git_dir.parents:
            raise FindFixError("git common directory escapes the repository metadata", error_code=_CODE_SANDBOX_VIOLATION)
        return resolved

    def _git_config_paths(self, git_dir: Path) -> list[Path]:
        common_dir = self._git_common_dir(git_dir)
        paths: list[Path] = []
        for directory in (git_dir, common_dir):
            for name in ("config", "config.worktree"):
                candidate = directory / name
                if candidate not in paths:
                    paths.append(candidate)
        return paths

    def _load_git_config(self, git_dir: Path) -> configparser.RawConfigParser:
        parser = configparser.RawConfigParser(strict=False, interpolation=None, allow_no_value=True)
        for config_path in self._git_config_paths(git_dir):
            if config_path.is_symlink():
                raise FindFixError("repository git config must not be a symbolic link", error_code=_CODE_SANDBOX_VIOLATION)
            if not config_path.is_file():
                continue
            try:
                if config_path.stat().st_size > _MAX_GIT_CONFIG_BYTES:
                    raise FindFixError("repository git config is too large to inspect safely", error_code=_CODE_SANDBOX_VIOLATION)
                parser.read(config_path, encoding="utf-8")
            except FindFixError:
                raise
            except (OSError, UnicodeDecodeError, configparser.Error) as exc:
                raise FindFixError(f"could not inspect repository git config: {exc}", error_code=_CODE_SANDBOX_VIOLATION) from exc
        return parser

    @staticmethod
    def _filter_driver_name(normalized: str, lowered: str) -> str | None:
        match = re.match(r'^filter\s+"([^"]+)"$', normalized, re.IGNORECASE) or re.match(r"^filter\s+(\S+)$", normalized, re.IGNORECASE)
        if match is not None:
            return match.group(1)
        if lowered.startswith("filter.") and len(normalized) > len("filter."):
            return normalized.split(".", 1)[1]
        return None

    def _filter_driver_safety_args(self, parser: configparser.RawConfigParser, section: str, normalized: str, lowered: str) -> list[str]:
        driver = self._filter_driver_name(normalized, lowered)
        if driver is None:
            return []
        if not re.fullmatch(r"[A-Za-z0-9_-]+", driver):
            raise FindFixError("repository git config uses an unsupported filter driver name", error_code=_CODE_SANDBOX_VIOLATION)
        args = ["-c", f"filter.{driver}.required=false"]
        for option in parser.options(section):
            if option.lower() in {"clean", "smudge", "process"}:
                args.extend(["-c", f"filter.{driver}.{option.lower()}="])
        return args

    def _git_config_safety_args(self, parser: configparser.RawConfigParser) -> list[str]:
        args: list[str] = []
        for section in parser.sections():
            normalized = section.strip()
            lowered = normalized.lower()
            if lowered == "include" or lowered.startswith(("include ", "includeif")):
                raise FindFixError("repository git config includes another config file", error_code=_CODE_SANDBOX_VIOLATION)
            if lowered == "core" and parser.has_option(section, "worktree"):
                raise FindFixError("repository git config sets core.worktree", error_code=_CODE_SANDBOX_VIOLATION)
            args.extend(self._filter_driver_safety_args(parser, section, normalized, lowered))
        return args

    def _git_safety_args(self) -> list[str]:
        args = [
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
        ]
        git_dir = self._git_dir()
        if git_dir is None:
            return args
        return args + self._git_config_safety_args(self._load_git_config(git_dir))

    def _snapshot_file(self, path: Path) -> str | None:
        if path.is_symlink():
            raise FindFixError(f"git metadata path must not be a symbolic link: {path}", error_code=_CODE_SANDBOX_VIOLATION)
        try:
            if not path.is_file():
                return None
            if path.stat().st_size > _MAX_METADATA_FILE_BYTES:
                raise FindFixError(f"git metadata file is too large to snapshot: {path}", error_code=_CODE_SANDBOX_VIOLATION)
            digest = hashlib.sha256()
            size = 0
            with path.open("rb") as handle:
                while chunk := handle.read(65536):
                    size += len(chunk)
                    digest.update(chunk)
            return f"{size}:{digest.hexdigest()}"
        except FindFixError:
            raise
        except OSError:
            return "unreadable"

    @staticmethod
    def _validated_tree_subdirs(current: Path, dirnames: list[str]) -> list[str]:
        kept: list[str] = []
        for name in sorted(dirnames):
            candidate = current / name
            if candidate.is_symlink():
                raise FindFixError(f"git metadata path must not be a symbolic link: {candidate}", error_code=_CODE_SANDBOX_VIOLATION)
            kept.append(name)
        return kept

    @staticmethod
    def _append_bounded_metadata_file(path: Path, paths: list[Path], counter: list[int]) -> None:
        if path.is_symlink():
            raise FindFixError(f"git metadata path must not be a symbolic link: {path}", error_code=_CODE_SANDBOX_VIOLATION)
        if not path.is_file():
            return
        counter[0] += 1
        if counter[0] > _MAX_METADATA_PATHS:
            raise FindFixError(_MSG_TOO_MANY_METADATA, error_code=_CODE_SANDBOX_VIOLATION)
        paths.append(path)

    def _bounded_tree_files(self, root_dir: Path, paths: list[Path], *, counter: list[int]) -> None:
        if root_dir.is_symlink():
            raise FindFixError(f"git metadata path must not be a symbolic link: {root_dir}", error_code=_CODE_SANDBOX_VIOLATION)
        for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = self._validated_tree_subdirs(current, dirnames)
            for name in sorted(filenames):
                self._append_bounded_metadata_file(current / name, paths, counter)

    def _snapshot_ignored_file(self, path: Path, hashed_bytes: list[int]) -> str | None:
        try:
            if path.is_symlink():
                return f"symlink:{path.readlink()}"
            if not path.is_file():
                return None
            stat_result = path.stat()
            if stat_result.st_size <= _MAX_IGNORED_HASH_BYTES and hashed_bytes[0] + stat_result.st_size <= _MAX_IGNORED_HASH_TOTAL_BYTES:
                hashed_bytes[0] += stat_result.st_size
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as handle:
                    while chunk := handle.read(65536):
                        size += len(chunk)
                        digest.update(chunk)
                return f"{size}:{digest.hexdigest()}"
            sample_bytes = 65536 * 5
            if stat_result.st_size <= _MAX_IGNORED_HASH_BYTES:
                return f"stamp:{stat_result.st_size}:{stat_result.st_mtime_ns}:{stat_result.st_ctime_ns}"
            if hashed_bytes[0] + sample_bytes > _MAX_IGNORED_HASH_TOTAL_BYTES:
                return f"stamp:{stat_result.st_size}:{stat_result.st_mtime_ns}:{stat_result.st_ctime_ns}"
            hashed_bytes[0] += sample_bytes
            with path.open("rb") as handle:
                head = handle.read(65536)
                middle = b""
                if stat_result.st_size > 131072:
                    for fraction in (0.25, 0.5, 0.75):
                        handle.seek(min(stat_result.st_size - 1, int(stat_result.st_size * fraction)))
                        middle += handle.read(65536)
                handle.seek(max(0, stat_result.st_size - 65536))
                tail = handle.read(65536)
            digest_hex = hashlib.sha256(head + middle + tail).hexdigest()
            return f"large:{stat_result.st_size}:{stat_result.st_mtime_ns}:{stat_result.st_ctime_ns}:{digest_hex}"
        except OSError:
            return "unreadable"

    def _ignored_workspace_snapshot(self) -> dict[str, str | None]:
        if self._git_dir() is None:
            return {}
        excludes = [f":(exclude,glob)**/{name}/**" for name in sorted(_IGNORED_PRUNED_DIRS)]
        args = ["git", "-c", _GIT_QUOTEPATH_OFF, _GIT_LS_FILES, "--others", "--ignored", "--exclude-standard", "-z", "--", ".", *excludes]
        returncode, stdout, _stderr, truncated, timed_out = _run_git_bounded(
            args,
            root=self._root,
            env=_git_command_env(),
            max_bytes=16 * 1024 * 1024,
            timeout_seconds=_GIT_TIMEOUT_SECONDS,
        )
        if timed_out:
            raise FindFixError("timed out listing ignored workspace files", error_code=_CODE_GIT_TIMEOUT)
        if truncated:
            raise FindFixError("too many ignored workspace files to snapshot", error_code=_CODE_SANDBOX_VIOLATION)
        if returncode != 0:
            raise FindFixError("could not inspect ignored workspace files or git metadata is invalid", error_code=_CODE_SANDBOX_VIOLATION)
        snapshot: dict[str, str | None] = {}
        count = 0
        hashed_bytes = [0]
        for raw in stdout.decode("utf-8", errors="replace").split("\0"):
            if not raw:
                continue
            parts = raw.split("/")
            if any(part in _IGNORED_PRUNED_DIRS for part in parts) or parts[-1] in _IGNORED_PRUNED_FILES or is_generated_artifact(raw):
                continue
            count += 1
            if count > _MAX_METADATA_PATHS:
                raise FindFixError("too many ignored workspace files to snapshot", error_code=_CODE_SANDBOX_VIOLATION)
            snapshot[f"ignored:{raw}"] = self._snapshot_ignored_file(self._root / raw, hashed_bytes)
        return snapshot

    def _assert_tree_has_no_symlinks(self, root_dir: Path) -> None:
        if root_dir.is_symlink():
            raise FindFixError(f"git metadata path must not be a symbolic link: {root_dir}", error_code=_CODE_SANDBOX_VIOLATION)
        if not root_dir.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
            current = Path(dirpath)
            for name in list(dirnames) + filenames:
                candidate = current / name
                if candidate.is_symlink():
                    raise FindFixError(f"git metadata path must not be a symbolic link: {candidate}", error_code=_CODE_SANDBOX_VIOLATION)

    def _add_git_dir_metadata(self, directory: Path, paths: list[Path], counter: list[int], *, worktree: bool) -> None:
        for name in ("info", "hooks", "refs", "objects", "logs"):
            subdir = directory / name
            if subdir.is_symlink():
                raise FindFixError(f"git metadata path must not be a symbolic link: {subdir}", error_code=_CODE_SANDBOX_VIOLATION)
        for tree in ("info", "hooks", "refs", "objects", "logs"):
            self._assert_tree_has_no_symlinks(directory / tree)
        paths.extend(self._git_config_paths(directory))
        paths.extend(
            [
                directory / "info" / "attributes",
                directory / "info" / "exclude",
                directory / "info" / "grafts",
                directory / "info" / "sparse-checkout",
                directory / "packed-refs",
            ]
        )
        if worktree:
            paths.extend([directory / "index", directory / "HEAD", directory / "MERGE_HEAD", directory / "ORIG_HEAD", directory / "COMMIT_EDITMSG", directory / "commondir", directory / "gitdir"])
        hooks_dir = directory / "hooks"
        if hooks_dir.is_dir():
            self._bounded_tree_files(hooks_dir, paths, counter=counter)
        refs_dir = directory / "refs"
        if refs_dir.is_dir():
            self._bounded_tree_files(refs_dir, paths, counter=counter)

    def _git_metadata_root_paths(self, git_dir: Path, paths: list[Path], counter: list[int]) -> None:
        common_dir = self._git_common_dir(git_dir)
        self._add_git_dir_metadata(git_dir, paths, counter, worktree=True)
        if common_dir != git_dir:
            self._add_git_dir_metadata(common_dir, paths, counter, worktree=False)

    @classmethod
    def _record_pruned_dir_gitattributes(cls, dirpath: str, name: str, paths: list[Path], counter: list[int]) -> None:
        pruned_dir = Path(dirpath) / name
        if pruned_dir.is_symlink():
            return
        candidate = pruned_dir / _GITATTRIBUTES
        if candidate.is_symlink():
            raise FindFixError(f"git metadata path must not be a symbolic link: {candidate}", error_code=_CODE_SANDBOX_VIOLATION)
        if candidate.is_file():
            counter[0] += 1
            if counter[0] > _MAX_METADATA_PATHS:
                raise FindFixError(_MSG_TOO_MANY_METADATA, error_code=_CODE_SANDBOX_VIOLATION)
            paths.append(candidate)

    @classmethod
    def _pruned_snapshot_dirs(cls, dirpath: str, dirnames: list[str], paths: list[Path], counter: list[int]) -> list[str]:
        kept: list[str] = []
        for name in sorted(dirnames):
            if name.lower() == ".git":
                continue
            if name in _SNAPSHOT_PRUNED_DIRS:
                cls._record_pruned_dir_gitattributes(dirpath, name, paths, counter)
            else:
                kept.append(name)
        return kept

    @classmethod
    def _record_dir_gitattributes(cls, dirpath: str, filenames: list[str], paths: list[Path], counter: list[int]) -> None:
        if _GITATTRIBUTES not in filenames:
            return
        counter[0] += 1
        if counter[0] > _MAX_METADATA_PATHS:
            raise FindFixError(_MSG_TOO_MANY_METADATA, error_code=_CODE_SANDBOX_VIOLATION)
        paths.append(Path(dirpath) / _GITATTRIBUTES)

    def _git_metadata_snapshot(self) -> dict[str, str | None]:
        paths: list[Path] = [self._root / ".git", self._root / _GITATTRIBUTES]
        counter = [0]
        git_dir = self._git_dir()
        if git_dir is not None:
            self._git_metadata_root_paths(git_dir, paths, counter)
        walked = 0
        for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
            walked += len(dirnames) + len(filenames)
            if walked > _MAX_WORKSPACE_WALK_ENTRIES:
                raise FindFixError("workspace is too large to snapshot safely", error_code=_CODE_SANDBOX_VIOLATION)
            dirnames[:] = self._pruned_snapshot_dirs(dirpath, dirnames, paths, counter)
            self._record_dir_gitattributes(dirpath, filenames, paths, counter)
        snapshot: dict[str, str | None] = {}
        for path in paths:
            key = str(path)
            if key not in snapshot:
                snapshot[key] = self._snapshot_file(path)
        snapshot.update(self._ignored_workspace_snapshot())
        return snapshot

    async def _git(self, *args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        if self._git_dir() is None:
            raise FindFixError("workspace root is not a git repository root", error_code=_CODE_SANDBOX_VIOLATION)
        safety_args = await asyncio.to_thread(self._git_safety_args)
        env = _scrubbed_command_env()
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_PAGER": "cat",
                "GIT_EDITOR": "true",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                *safety_args,
                *args,
                cwd=str(self._root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise FindFixError(f"could not start git: {exc}", error_code=_CODE_GIT_FAILED) from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=wait_seconds or _GIT_TIMEOUT_SECONDS)
        except TimeoutError:
            await _reap_process(process)
            raise FindFixError("git operation timed out", error_code=_CODE_GIT_TIMEOUT) from None
        except asyncio.CancelledError:
            await _reap_process(process)
            raise
        return process.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

    async def is_clean(self) -> bool:
        return not await self.changed_files()

    async def prepare(self, *, branch: str, base_ref: str) -> None:
        try:
            assert_valid_ref_name(branch)
            assert_valid_ref_name(base_ref)
        except BranchSafetyError as exc:
            raise FindFixError(str(exc), error_code=_CODE_INVALID_BRANCH) from exc
        exists_code, _exists_out, exists_err = await self._git("show-ref", "--verify", _GIT_QUIET, f"refs/heads/{branch}")
        self._reused_existing_branch = exists_code == 0
        if exists_code == 0:
            code, _stdout, stderr = await self._git("checkout", _GIT_QUIET, branch)
        elif exists_code == 1:
            code, _stdout, stderr = await self._git("checkout", _GIT_QUIET, "-b", branch, base_ref)
        else:
            raise FindFixError(f"could not prepare branch: {exists_err.strip()}", error_code=_CODE_PREPARE_FAILED)
        if code != 0:
            raise FindFixError(f"could not prepare branch: {stderr.strip()}", error_code=_CODE_PREPARE_FAILED)
        self._branch = branch

    async def reset_reused_branch_to(self, base_ref: str) -> None:
        if not self._reused_existing_branch:
            return
        head_code, head_sha, head_err = await self._git(_GIT_REV_PARSE, "HEAD")
        previous_sha = head_sha.strip()
        if head_code != 0 or not previous_sha:
            raise FindFixError(f"could not read the reused branch head: {head_err.strip()}", error_code=_CODE_PREPARE_FAILED)
        update_code, _update_out, update_err = await self._git("update-ref", f"refs/farna-control/attempts/{previous_sha}", previous_sha)
        if update_code != 0:
            raise FindFixError(
                f"could not preserve the previous branch attempt: {update_err.strip()}",
                error_code=_CODE_PREPARE_FAILED,
            )
        reset_code, _reset_out, reset_err = await self._git("reset", "--hard", base_ref)
        if reset_code != 0:
            raise FindFixError(f"could not reset the reused dedicated branch: {reset_err.strip()}", error_code=_CODE_PREPARE_FAILED)
        self._reused_existing_branch = False

    def _safe_target(self, path: str) -> Path:
        if not is_repo_relative_path(path):
            raise FindFixValidationError(f"path must be repository-relative: {path!r}")
        current = self._root
        for part in path.split("/"):
            current = current / part
            if current.is_symlink():
                raise FindFixValidationError(f"path must not traverse a symbolic link: {path!r}")
        resolved = current.resolve()
        if resolved != self._root and self._root not in resolved.parents:
            raise FindFixValidationError(f"path escapes the workspace: {path!r}")
        return current

    async def write_file(self, path: str, content: str) -> None:
        target = self._safe_target(path)
        if path not in self._written_paths:
            if await asyncio.to_thread(target.exists):
                code, _stdout, _stderr = await self._git(_GIT_LITERAL_PATHSPECS, _GIT_LS_FILES, "--error-unmatch", "--", path)
                if code != 0:
                    raise FindFixError(f"refusing to overwrite untracked workspace file: {path!r}", error_code=_CODE_SANDBOX_VIOLATION)
            else:
                code, _stdout, _stderr = await self._git("check-ignore", _GIT_QUIET, "--", path)
                if code == 0:
                    raise FindFixError(f"refusing to write gitignored workspace path: {path!r}", error_code=_CODE_SANDBOX_VIOLATION)
                if code != 1:
                    raise FindFixError("could not verify the workspace path ignore state", error_code=_CODE_GIT_FAILED)
        await asyncio.to_thread(self._write_file_sync, path, content)
        self._written_paths.add(path)

    async def revert_unexpected_changes(self, allowed_paths: Sequence[str]) -> None:
        allowed = set(allowed_paths)
        for path in await self.changed_files():
            if path in allowed:
                continue
            code, _stdout, _stderr = await self._git(_GIT_LITERAL_PATHSPECS, _GIT_LS_FILES, "--error-unmatch", "--", path)
            if code == 0:
                await self._git(_GIT_LITERAL_PATHSPECS, "checkout", "--", path)
            else:
                target = self._safe_target(path)
                await asyncio.to_thread(target.unlink, missing_ok=True)

    def _write_file_sync(self, path: str, content: str) -> None:
        target = self._safe_target(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
        except OSError as exc:
            raise FindFixValidationError(f"could not write workspace file {path!r}: {exc}") from exc

    async def run_command(self, command: str, *, timeout_seconds: float | None = None) -> CommandObservation:
        validate_command(command, "sandbox command")
        tokens = shlex.split(command)
        timeout = float(self._timeout)
        if timeout_seconds is not None:
            timeout = max(0.001, min(float(timeout_seconds), timeout))
        started = time.monotonic()
        metadata_before = await asyncio.to_thread(self._git_metadata_snapshot)
        # Canonicalize the scratch directory: the sandbox request resolves the
        # allow-listed readwrite paths (temp_dir), so HOME/TMPDIR must match the
        # resolved path (on macOS /var is a symlink to /private/var).
        scratch_root = await asyncio.to_thread(tempfile.mkdtemp, prefix="farna-control-find-fix-tmp-")
        scratch_dir = await asyncio.to_thread(os.path.realpath, scratch_root)
        policy = SandboxPolicy(
            workspace_dir=str(self._root.resolve()),
            temp_dir=scratch_dir,
            allow_network=False,
            command_timeout_seconds=timeout,
            extra_env=(
                ("HOME", scratch_dir),
                ("TMPDIR", scratch_dir),
                ("TEMP", scratch_dir),
                ("TMP", scratch_dir),
                ("PYTHONDONTWRITEBYTECODE", "1"),
                ("GIT_OPTIONAL_LOCKS", "0"),
            ),
        )
        container_id = f"farna-control-find-fix-{uuid.uuid4().hex[:16]}"
        try:
            try:
                result = await self._sandbox.run(policy, tokens, container_id=container_id)
            except SandboxExecutorUnavailableError as exc:
                raise FindFixError(
                    f"the OS sandbox for find-and-fix commands is unavailable: {exc}",
                    error_code="find_fix.sandbox_unavailable",
                ) from exc
            except RuntimeProviderError as exc:
                raise FindFixError(
                    f"the OS sandbox for find-and-fix commands failed: {exc}",
                    error_code="find_fix.sandbox_unavailable",
                ) from exc
            if await asyncio.to_thread(self._git_metadata_snapshot) != metadata_before:
                raise FindFixError(
                    "the sandboxed command modified git metadata; refusing to continue",
                    error_code=_CODE_SANDBOX_VIOLATION,
                )
            stderr = result.stderr or ""
            if result.timed_out:
                exit_code = 124
                output = "command timed out"
            else:
                exit_code = int(result.exit_code)
                output = (result.stdout or "") + stderr
        finally:
            await asyncio.to_thread(shutil.rmtree, scratch_dir, True)
        return CommandObservation(
            exit_code=exit_code,
            output=output[-_MAX_COMMAND_OUTPUT_BYTES:],
            elapsed_seconds=time.monotonic() - started,
            cost_usd=0.0,
        )

    async def changed_files(self) -> Sequence[str]:
        code, stdout, _stderr = await self._git("-c", "core.quotePath=false", "status", "--porcelain", "--untracked-files=all")
        if code != 0:
            raise FindFixError("could not list changed files", error_code=_CODE_GIT_FAILED)
        paths: list[str] = []
        for line in stdout.splitlines():
            if len(line) < 4:
                continue
            raw = line[3:]
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1]
            raw = raw.strip().strip('"')
            if is_repo_relative_path(raw) and not is_generated_artifact(raw) and raw not in paths:
                paths.append(raw)
        return paths

    async def commit(self, message: str) -> CommitObservation:
        code, stdout, stderr = await self._git(_GIT_REV_PARSE, "--abbrev-ref", "HEAD")
        if code != 0 or stdout.strip() != self._branch:
            raise FindFixError("workspace HEAD is not on the prepared dedicated branch", error_code="find_fix.wrong_branch")
        changed = list(await self.changed_files())
        if not changed:
            raise FindFixError("no changed files to commit", error_code="find_fix.nothing_to_commit")
        code, _stdout, stderr = await self._git(_GIT_LITERAL_PATHSPECS, "add", "--", *changed)
        if code != 0:
            raise FindFixError(f"could not stage changed files: {stderr.strip()}", error_code=_CODE_COMMIT_FAILED)
        code, _stdout, stderr = await self._git(
            "-c",
            "user.name=Farna Control",
            "-c",
            "user.email=onboarding@farna.local",
            "commit",
            "-m",
            message,
        )
        if code != 0:
            raise FindFixError(f"could not commit changed files: {stderr.strip()}", error_code=_CODE_COMMIT_FAILED)
        code, stdout, stderr = await self._git(_GIT_REV_PARSE, "HEAD")
        if code != 0 or not stdout.strip():
            raise FindFixError(f"could not read the commit SHA: {stderr.strip()}", error_code=_CODE_COMMIT_FAILED)
        return CommitObservation(commit_sha=stdout.strip(), branch=self._branch)


def _resolve_open_pr(payload: dict[str, Any], policy: OnboardingJobPolicy) -> bool:
    if "open_pr" not in payload:
        return policy.open_pr
    raw_open_pr = payload["open_pr"]
    if not isinstance(raw_open_pr, bool):
        raise FindFixInputError("open_pr must be a boolean")
    if raw_open_pr and not policy.open_pr:
        raise FindFixInputError("open_pr is not permitted by the onboarding policy")
    return raw_open_pr


def _apply_policy_scopes(payload: dict[str, Any], policy: OnboardingJobPolicy, *, effective_open_pr: bool) -> None:
    if "credential_scopes" not in payload:
        allowed = allowed_scopes_for(JobKind.FIND_AND_FIX, open_pr=effective_open_pr)
        payload["credential_scopes"] = sorted(set(policy.credential_scopes) & allowed)
        return
    raw_scopes = payload["credential_scopes"]
    if isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, str):
        excess = {str(scope).strip() for scope in raw_scopes if isinstance(scope, str)} - set(policy.credential_scopes)
        if excess:
            raise FindFixInputError(f"credential_scopes exceed the onboarding policy: {sorted(excess)}")


def _apply_policy_open_pr(payload: dict[str, Any], policy: OnboardingJobPolicy) -> bool:
    effective_open_pr = _resolve_open_pr(payload, policy)
    payload["open_pr"] = effective_open_pr
    if "default_branch" in payload:
        raw_branch = payload["default_branch"]
        if not isinstance(raw_branch, str) or raw_branch.strip() != policy.default_branch:
            raise FindFixInputError("default_branch must match the onboarding policy default branch")
    payload["default_branch"] = policy.default_branch
    return effective_open_pr


def _apply_policy_paths(payload: dict[str, Any], policy: OnboardingJobPolicy) -> None:
    if "allowed_paths" not in payload:
        if policy.changed_path_scope:
            payload["allowed_paths"] = list(policy.changed_path_scope)
        return
    raw_allowed = payload["allowed_paths"]
    if not policy.changed_path_scope or not isinstance(raw_allowed, Sequence) or isinstance(raw_allowed, str):
        return
    if len(raw_allowed) == 0:
        raise FindFixInputError("allowed_paths cannot be empty when the onboarding policy sets a changed_path_scope")
    prefixes = tuple(prefix.rstrip("/") for prefix in policy.changed_path_scope)
    for item in raw_allowed:
        normalized = str(item).strip().replace("\\", "/").rstrip("/") if isinstance(item, str) else ""
        if not normalized or not any(normalized == prefix or normalized.startswith(prefix + "/") for prefix in prefixes):
            raise FindFixInputError(f"allowed_paths exceed the onboarding policy scope: {item!r}")


def build_find_fix_input(*, run_id: str, input_payload: Mapping[str, Any], policy: OnboardingJobPolicy) -> FindFixInput:
    payload: dict[str, Any] = {key: value for key, value in input_payload.items() if key in _INPUT_SCHEMA_FIELDS and key != "run_id"}
    payload["run_id"] = str(run_id)
    effective_open_pr = _apply_policy_open_pr(payload, policy)
    _apply_policy_scopes(payload, policy, effective_open_pr=effective_open_pr)
    _apply_policy_paths(payload, policy)
    return parse_find_fix_input(payload)


async def _resolve_workspace_root(request: FindFixInput, *, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> Path:
    workspace = request.source.workspace
    if not workspace:
        raise FindFixError("a local checkout workspace is required to run the find-and-fix job", error_code="find_fix.workspace_unavailable")
    try:
        candidate = validate_host_workspace_path(workspace)
    except WorkspacePathValidationError as exc:
        raise FindFixError(f"workspace path is invalid ({exc.code})", error_code=_CODE_WORKSPACE_INVALID) from exc
    from farna.core.workspace_allowlist import list_runner_workspace_folders, revalidate_selected_folder

    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        folders = await list_runner_workspace_folders(session, org_id)
    requested_path = workspace.strip().rstrip("/")
    candidate_path = str(candidate)
    matched = next((folder for folder in folders if folder.path == requested_path), None)
    if matched is None:
        matched = next((folder for folder in folders if folder.path == candidate_path), None)
    if matched is None:
        raise FindFixError("workspace is not in the organisation allowlist", error_code="find_fix.workspace_not_allowed")
    try:
        revalidate_selected_folder(matched)
    except WorkspacePathValidationError as exc:
        message = "allowlisted workspace folder no longer resolves to its stored path (workspace_path_changed); re-add it after reviewing the change" if exc.code == "workspace_path_changed" else f"allowlisted workspace folder is invalid ({exc.code}); re-add it after reviewing the folder"
        raise FindFixError(message, error_code=_CODE_WORKSPACE_INVALID) from exc
    if getattr(matched, "read_only", False):
        raise FindFixError("the selected workspace folder is read-only", error_code="find_fix.workspace_read_only")
    return candidate


def _connector_read_permitted(connector_hub: Any, connector_id: Any) -> bool:
    acl_getter = getattr(connector_hub, "acl", None)
    if not callable(acl_getter):
        return True
    try:
        acl_getter(connector_id).check("read")
    except ConnectorPermissionError:
        return False
    return True


async def resolve_code_source_adapter(
    request: FindFixInput,
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    connector_hub: Any | None,
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> Any:
    if request.source.provider is CodeSourceProvider.LOCAL:
        root = await _resolve_workspace_root(request, org_id=org_id, session_factory=session_factory)
        return _LocalCodeSourceAdapter(root)
    if connector_hub is None:
        raise FindFixError("no connector hub is available for the selected forge", error_code="find_fix.connector_unavailable")
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        rows = (
            (
                await session.execute(
                    select(ConnectorInstance).where(
                        ConnectorInstance.organisation_id == org_id,
                        ConnectorInstance.status == "active",
                        ConnectorInstance.connector_type_id == request.source.provider.value,
                    )
                )
            )
            .scalars()
            .all()
        )
    usable = [row for row in rows if not connector_team_mismatch(getattr(row, "visibility", "org"), getattr(row, "owner_team_id", None), pipeline_owner_team_id)]
    permission_denied = False
    for row in usable:
        try:
            connector = connector_hub.get(row.id)
        except ConnectorNotFoundError:
            continue
        if not _connector_read_permitted(connector_hub, row.id):
            permission_denied = True
            continue
        return CodeSourceAdapter(
            connector,
            request.source.provider,
            owner=request.source.owner,
            repository=request.source.repository,
            workspace=request.source.workspace,
        )
    if rows and not usable:
        raise FindFixError(f"no connector usable by this pipeline is available for {request.source.provider.value}", error_code="find_fix.connector_forbidden")
    if permission_denied:
        raise FindFixError(f"no connector permits reading the selected {request.source.provider.value} repository", error_code="find_fix.connector_forbidden")
    raise FindFixError(f"no active {request.source.provider.value} connector is available", error_code="find_fix.connector_unavailable")


async def resolve_find_fix_sandbox(request: FindFixInput, *, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> _LocalGitSandbox:
    root = await _resolve_workspace_root(request, org_id=org_id, session_factory=session_factory)
    sandbox = _LocalGitSandbox(root, timeout_seconds=request.max_seconds)
    if sandbox._git_dir() is None:
        raise FindFixError("workspace is not a git repository root", error_code=_CODE_WORKSPACE_INVALID)
    return sandbox


_extract_json_object = partial(_extract_json_object_impl, error_type=FindFixValidationError)


def _first_graph_agent_id(graph_json: Mapping[str, Any]) -> uuid.UUID | None:
    for node in graph_json.get("nodes", []) or []:
        if not isinstance(node, Mapping):
            continue
        raw_agent = node.get("agent_id")
        if not isinstance(raw_agent, str):
            continue
        try:
            return uuid.UUID(raw_agent)
        except ValueError:
            continue
    return None


async def _resolve_agent_bound_backend(
    session: Any,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    pipeline_owner_team_id: uuid.UUID | None,
) -> uuid.UUID | None:
    agent = (await session.execute(select(Agent).where(Agent.organisation_id == org_id, Agent.id == agent_id))).scalar_one_or_none()
    if agent is None or agent.model_backend_id is None:
        return None
    backend_row = (await session.execute(select(ModelBackend).where(ModelBackend.organisation_id == org_id, ModelBackend.id == agent.model_backend_id))).scalar_one_or_none()
    if backend_row is not None and model_backend_team_mismatch(getattr(backend_row, "visibility", "org"), getattr(backend_row, "owner_team_id", None), pipeline_owner_team_id):
        raise FindFixError("the selected model backend is private to another team", error_code="find_fix.model_backend_forbidden")
    if backend_row is None or not _model_backend_usable(backend_row):
        raise FindFixError(_MSG_MODEL_BACKEND_UNAVAILABLE, error_code=_CODE_MODEL_BACKEND_UNAVAILABLE)
    return cast(uuid.UUID, agent.model_backend_id)


async def _resolve_fallback_backend(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_owner_team_id: uuid.UUID | None,
) -> uuid.UUID | None:
    visibility_filter = ModelBackend.visibility != "team"
    if pipeline_owner_team_id is not None:
        visibility_filter = or_(visibility_filter, ModelBackend.owner_team_id == pipeline_owner_team_id)
    backend = (
        (
            await session.execute(
                select(ModelBackend)
                .where(
                    ModelBackend.organisation_id == org_id,
                    ModelBackend.status == "active",
                    ModelBackend.tier != "in_dev",
                    ModelBackend.credentials_ciphertext.is_not(None),
                    visibility_filter,
                )
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if backend is None or not _model_backend_usable(backend):
        return None
    return cast(uuid.UUID, backend.id)


async def _resolve_backend_id(
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    graph_json: Mapping[str, Any],
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    agent_id = _first_graph_agent_id(graph_json)
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        selected = await _resolve_agent_bound_backend(session, org_id=org_id, agent_id=agent_id, pipeline_owner_team_id=pipeline_owner_team_id) if agent_id is not None else None
        if selected is None:
            selected = await _resolve_fallback_backend(session, org_id=org_id, pipeline_owner_team_id=pipeline_owner_team_id)
    if selected is None:
        raise FindFixError("no active model backend is configured for the find-and-fix agent", error_code=_CODE_MODEL_BACKEND_UNAVAILABLE)
    return selected


def _model_backend_usable(backend: Any) -> bool:
    return getattr(backend, "status", None) == "active" and getattr(backend, "tier", None) != "in_dev" and bool(getattr(backend, "credentials_ciphertext", None))


def _coerce_token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value < 0:
        return None
    return int(value)


def _reply_token_usage(reply: Any) -> dict[str, int] | None:
    usage = getattr(reply, "usage_metadata", None)
    if not isinstance(usage, Mapping):
        metadata = getattr(reply, "response_metadata", None)
        usage = (metadata.get("token_usage") or metadata.get("usage")) if isinstance(metadata, Mapping) else None
    if not isinstance(usage, Mapping):
        return None
    raw_input = usage.get("input_tokens")
    raw_output = usage.get("output_tokens")
    input_tokens = _coerce_token_count(raw_input if raw_input is not None else usage.get("prompt_tokens"))
    output_tokens = _coerce_token_count(raw_output if raw_output is not None else usage.get("completion_tokens"))
    if input_tokens is None and output_tokens is None:
        return None
    total_tokens = _coerce_token_count(usage.get("total_tokens"))
    resolved_input = input_tokens or 0
    resolved_output = output_tokens or 0
    if total_tokens is None:
        total_tokens = resolved_input + resolved_output
    return {"input_tokens": resolved_input, "output_tokens": resolved_output, "total_tokens": total_tokens}


def _backend_provider_model(backend: Any) -> tuple[str, str]:
    identifier = getattr(backend, "backend_id", "")
    if isinstance(identifier, str) and "/" in identifier:
        provider, model_id = identifier.split("/", 1)
        return provider, model_id
    return "", ""


def _estimate_model_cost(provider: str, model_id: str, usage: Mapping[str, int] | None) -> float:
    if not usage:
        return 0.0
    input_tokens = int(usage.get("input_tokens", 0))
    output_tokens = int(usage.get("output_tokens", 0))
    pricing = get_pricing(provider, model_id)
    if pricing is not None:
        return (input_tokens / 1000.0) * pricing.input_price_per_1k + (output_tokens / 1000.0) * pricing.output_price_per_1k
    return float(Decimal(input_tokens) * INPUT_TOKEN_RATE + Decimal(output_tokens) * OUTPUT_TOKEN_RATE)


async def resolve_find_fix_agent(
    request: FindFixInput,
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    model_backend_hub: Any | None,
    graph_json: Mapping[str, Any],
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> Callable[[FindFixContext], Any]:
    del request
    if model_backend_hub is None:
        raise FindFixError("no model backend hub is available for the find-and-fix agent", error_code=_CODE_MODEL_BACKEND_UNAVAILABLE)
    backend_id = await _resolve_backend_id(
        org_id=org_id,
        session_factory=session_factory,
        graph_json=graph_json,
        pipeline_owner_team_id=pipeline_owner_team_id,
    )
    try:
        backend = await model_backend_hub.get(backend_id)
    except (BackendNotFoundError, BackendUnavailableError, BackendDecryptError) as exc:
        raise FindFixError(_MSG_MODEL_BACKEND_UNAVAILABLE, error_code=_CODE_MODEL_BACKEND_UNAVAILABLE) from exc
    provider, model_id = _backend_provider_model(backend)

    async def _run(context: FindFixContext) -> tuple[dict[str, Any], float, dict[str, int] | None]:
        rendered = FIND_FIX_PROMPT.replace("{{ input }}", context.prompt_input)
        reply = await backend.invoke([HumanMessage(content=rendered)])
        usage = _reply_token_usage(reply)
        cost = _estimate_model_cost(provider, model_id, usage)
        return _extract_json_object(_response_text(reply)), cost, usage

    return _run


def _operation_record_from_item(item: Any) -> OperationRecord | None:
    if not isinstance(item, Mapping):
        return None
    key = item.get("key")
    operation = item.get("operation")
    identifier = item.get("identifier")
    if not isinstance(key, str) or not key or not isinstance(operation, str) or operation not in OPERATIONS:
        return None
    if identifier is not None and not isinstance(identifier, str):
        return None
    return OperationRecord(key=key, operation=operation, identifier=identifier)


def _operation_records_from_output(output: Any) -> tuple[OperationRecord, ...]:
    if not isinstance(output, Mapping):
        return ()
    evidence = output.get("evidence")
    if not isinstance(evidence, Mapping):
        return ()
    raw_records = evidence.get("operation_records")
    if isinstance(raw_records, str) or not isinstance(raw_records, Sequence):
        return ()
    records: list[OperationRecord] = []
    for item in raw_records:
        record = _operation_record_from_item(item)
        if record is not None:
            records.append(record)
    return tuple(records)


def operation_records_from_stored_outputs(outputs: Mapping[str, Any] | None) -> tuple[OperationRecord, ...]:
    if not isinstance(outputs, Mapping):
        return ()
    records: dict[str, OperationRecord] = {}
    for output in outputs.values():
        for record in _operation_records_from_output(output):
            records.setdefault(record.key, record)
    return tuple(records.values())


@dataclass(frozen=True, slots=True)
class StoredFindFixOutcome:
    input_sha256: str | None = None
    agent_reported: dict[str, str] = field(default_factory=dict)
    observed: dict[str, Any] = field(default_factory=dict)
    audit_events: tuple[dict[str, Any], ...] = ()


def _stored_claims(output: Mapping[str, Any]) -> dict[str, str]:
    raw_claims = output.get("agent_reported")
    if not isinstance(raw_claims, Mapping):
        return {}
    return {key: value for key, value in raw_claims.items() if isinstance(key, str) and isinstance(value, str)}


def _stored_events(evidence: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    raw_events = evidence.get("audit_events")
    if not isinstance(raw_events, Sequence) or isinstance(raw_events, (str, bytes)):
        return ()
    return tuple(dict(item) for item in raw_events if isinstance(item, Mapping))


def _stored_outcome_from_output(output: Any) -> StoredFindFixOutcome | None:
    if not isinstance(output, Mapping):
        return None
    evidence = output.get("evidence")
    if not isinstance(evidence, Mapping):
        return None
    raw_hash = evidence.get("input_sha256")
    input_sha256 = raw_hash if isinstance(raw_hash, str) and raw_hash else None
    claims = _stored_claims(output)
    raw_observed = output.get("observed")
    observed = dict(raw_observed) if isinstance(raw_observed, Mapping) else {}
    events = _stored_events(evidence)
    if input_sha256 is None and not claims and not observed and not events:
        return None
    return StoredFindFixOutcome(input_sha256=input_sha256, agent_reported=claims, observed=observed, audit_events=events)


def stored_outcome_from_outputs(outputs: Mapping[str, Any] | None) -> StoredFindFixOutcome:
    if not isinstance(outputs, Mapping):
        return StoredFindFixOutcome()
    for output in outputs.values():
        stored = _stored_outcome_from_output(output)
        if stored is not None:
            return stored
    return StoredFindFixOutcome()


async def _load_find_fix_persisted_state(
    *,
    run_id: str,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
) -> tuple[tuple[OperationRecord, ...], StoredFindFixOutcome]:
    try:
        parsed_run_id = uuid.UUID(str(run_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise FindFixError("run_id must be a UUID to load persisted operation records", error_code="find_fix.invalid_run_id") from exc
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        outputs = await read_run_outputs(session, run_id=parsed_run_id, organisation_id=org_id)
    return operation_records_from_stored_outputs(outputs), stored_outcome_from_outputs(outputs)


async def load_find_fix_operation_records(*, run_id: str, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> tuple[OperationRecord, ...]:
    records, _stored = await _load_find_fix_persisted_state(run_id=run_id, org_id=org_id, session_factory=session_factory)
    return records


def _restored_audit_events(raw_events: Sequence[Mapping[str, Any]]) -> list[AuditEvent]:
    restored: list[AuditEvent] = []
    for raw in raw_events:
        event_type = raw.get("event_type")
        job = raw.get("job")
        details = raw.get("details")
        occurred_at = raw.get("occurred_at")
        if not isinstance(event_type, str) or not isinstance(job, str) or not isinstance(details, Mapping) or not isinstance(occurred_at, str):
            continue
        try:
            timestamp = datetime.fromisoformat(occurred_at)
            restored.append(build_audit_event(event_type, job=job, details=details, occurred_at=timestamp))
        except ValueError:
            continue
    return restored


def _merge_stored_audits(current: Sequence[AuditEvent], stored_events: Sequence[Mapping[str, Any]]) -> tuple[AuditEvent, ...]:
    restored = _restored_audit_events(stored_events)
    if not restored:
        return tuple(current)
    seen = {(event.event_type, event.details) for event in restored}
    merged = list(restored)
    for event in current:
        key = (event.event_type, event.details)
        if key not in seen:
            merged.append(event)
            seen.add(key)
    return tuple(merged)


def _merge_replay_pull_request(stored_pr: Any, current_pr: Any) -> dict[str, Any] | None:
    if not isinstance(stored_pr, Mapping) or not isinstance(current_pr, Mapping):
        return None
    merged_pr = dict(stored_pr)
    id_only_current = current_pr.get("id") is not None and current_pr.get("id") == current_pr.get("number")
    for key, value in current_pr.items():
        if value is None and key in merged_pr:
            continue
        if id_only_current and key in {"id", "number"} and stored_pr.get(key) is not None:
            continue
        merged_pr[key] = value
    return merged_pr


def _merge_replay_observed(current: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    if not stored:
        return dict(current)
    merged = dict(current)
    merged.update({key: value for key, value in stored.items() if key != "failure_code"})
    merged_pr = _merge_replay_pull_request(stored.get("pull_request"), current.get("pull_request"))
    if merged_pr is not None:
        merged["pull_request"] = merged_pr
    for key in ("branch", "commit_sha", "existing_branch", "provider", "target", "base_branch"):
        value = current.get(key)
        if value not in (None, [], {}):
            merged[key] = value
    merged["failure_code"] = current.get("failure_code")
    return merged


def _merge_branch_retry_observed(current: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(current)
    for key in ("test_runs", "checks", "changed_files", "inspected_files", "model_usage", "worktree_path", "commit_sha", "branch"):
        value = stored.get(key)
        if value in (None, [], {}):
            continue
        if key not in merged or merged[key] in (None, [], {}):
            merged[key] = value
    merged["failure_code"] = current.get("failure_code")
    return merged


def _stored_changed_files(stored: StoredFindFixOutcome) -> tuple[str, ...] | None:
    raw_paths = stored.observed.get("changed_files")
    if not isinstance(raw_paths, Sequence) or isinstance(raw_paths, (str, bytes)):
        return None
    return tuple(str(path) for path in raw_paths if isinstance(path, str))


def _proposal_from_stored_outcome(stored: StoredFindFixOutcome) -> FindFixProposal | None:
    paths = _stored_changed_files(stored)
    if not paths:
        return None
    valid_paths = tuple(path for path in paths if is_repo_relative_path(path))
    if not valid_paths:
        return None
    claims = stored.agent_reported
    summary = claims.get("summary") or "Find and fix a bug"
    defect_summary = claims.get("defect")
    defect: DefectReport | None = None
    if isinstance(defect_summary, str) and defect_summary:
        defect_file = claims.get("defect_file")
        defect_line_raw = claims.get("defect_line")
        defect_evidence = claims.get("defect_evidence")
        defect_line = int(defect_line_raw) if isinstance(defect_line_raw, str) and defect_line_raw.isdigit() else None
        defect = DefectReport(
            summary=defect_summary,
            file=defect_file if isinstance(defect_file, str) and defect_file else None,
            line=defect_line,
            evidence=defect_evidence if isinstance(defect_evidence, str) and defect_evidence else None,
        )
    extras = {key[len("reported_") :]: value for key, value in claims.items() if key.startswith("reported_") and len(key) > len("reported_")}
    changes = tuple(FileChange(path=path, content="") for path in valid_paths)
    return FindFixProposal(
        found=True,
        summary=summary,
        defect=defect,
        test_command="pytest -q",
        test_files=(),
        checks=(),
        changes=changes,
        agent_reported=extras,
    )


def _with_stored_outcome_evidence(outcome: FindFixOutcome, stored: StoredFindFixOutcome, *, branch_retry: bool = False) -> FindFixOutcome:
    if stored.input_sha256 is None and not stored.agent_reported and not stored.observed and not stored.audit_events:
        return outcome
    if branch_retry:
        return FindFixOutcome(
            status=outcome.status,
            summary=outcome.summary,
            observed=_merge_branch_retry_observed(outcome.observed, stored.observed),
            agent_reported=outcome.agent_reported,
            input_sha256=outcome.input_sha256,
            operation_key=outcome.operation_key,
            operation_records=outcome.operation_records,
            audits=_merge_stored_audits(outcome.audits, stored.audit_events),
            failure_code=outcome.failure_code,
        )
    return FindFixOutcome(
        status=outcome.status,
        summary=outcome.summary,
        observed=_merge_replay_observed(outcome.observed, stored.observed),
        agent_reported=stored.agent_reported or outcome.agent_reported,
        input_sha256=stored.input_sha256 or outcome.input_sha256,
        operation_key=outcome.operation_key,
        operation_records=outcome.operation_records,
        audits=_merge_stored_audits(outcome.audits, stored.audit_events),
        failure_code=outcome.failure_code,
    )


async def _replay_recorded_outcome(
    request: FindFixInput,
    records: tuple[OperationRecord, ...],
    stored: StoredFindFixOutcome,
) -> FindFixOutcome:
    adapter = cast(Any, SimpleNamespace(provider=request.source.provider))
    sandbox = cast(Any, SimpleNamespace(worktree_path=None))

    async def _unexpected_agent(_context: FindFixContext) -> dict[str, Any]:
        raise FindFixError("recorded recovery unexpectedly invoked the agent", error_code="find_fix.recovery_error")

    outcome = await execute_find_and_fix_job(
        adapter,
        sandbox,
        request=request,
        run_agent=_unexpected_agent,
        records=records,
        stored_input_sha256=stored.input_sha256,
        stored_agent_reported=stored.agent_reported,
    )
    return _with_stored_outcome_evidence(outcome, stored)


async def run_find_and_fix_onboarding_job(
    *,
    run_id: str,
    org_id: uuid.UUID,
    input_payload: Mapping[str, Any],
    policy: OnboardingJobPolicy,
    session_factory: Callable[[], Any],
    connector_hub: Any | None,
    model_backend_hub: Any | None,
    graph_json: Mapping[str, Any],
    records: Sequence[OperationRecord] | None = None,
    pipeline_owner_team_id: uuid.UUID | None = None,
    max_duration_seconds: int | None = None,
    token_budget: int | None = None,
) -> FindFixOutcome:
    request = build_find_fix_input(run_id=run_id, input_payload=input_payload, policy=policy)
    if isinstance(max_duration_seconds, int) and not isinstance(max_duration_seconds, bool) and max_duration_seconds > 0 and max_duration_seconds < request.max_seconds:
        request = replace(request, max_seconds=max_duration_seconds)
    stored_outcome = StoredFindFixOutcome()
    if records is not None:
        effective_records = tuple(records)
    else:
        effective_records, stored_outcome = await _load_find_fix_persisted_state(
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
        )
    pr_key = operation_key(job=JobKind.FIND_AND_FIX, target=target_label(request.source), operation="pr.create", run_id=request.run_id)
    if any(record.key == pr_key and record.operation == "pr.create" for record in effective_records):
        return await _replay_recorded_outcome(request, effective_records, stored_outcome)
    branch_key = operation_key(job=JobKind.FIND_AND_FIX, target=target_label(request.source), operation="branch.push", run_id=request.run_id)
    branch_retry = request.source.provider is not CodeSourceProvider.LOCAL and any(record.key == branch_key and record.operation == "branch.push" for record in effective_records)
    adapter = await resolve_code_source_adapter(
        request,
        org_id=org_id,
        session_factory=session_factory,
        connector_hub=connector_hub,
        pipeline_owner_team_id=pipeline_owner_team_id,
    )
    sandbox = await resolve_find_fix_sandbox(request, org_id=org_id, session_factory=session_factory)
    stored_proposal = _proposal_from_stored_outcome(stored_outcome) if branch_retry else None
    if stored_proposal is not None:

        def _stored_agent(_context: FindFixContext) -> FindFixProposal:
            return stored_proposal

        run_agent: Callable[[FindFixContext], Any] = _stored_agent
    else:
        run_agent = await resolve_find_fix_agent(
            request,
            org_id=org_id,
            session_factory=session_factory,
            model_backend_hub=model_backend_hub,
            graph_json=graph_json,
            pipeline_owner_team_id=pipeline_owner_team_id,
        )
    outcome = await execute_find_and_fix_job(
        adapter,
        sandbox,
        request=request,
        run_agent=run_agent,
        records=effective_records,
        stored_input_sha256=stored_outcome.input_sha256,
        stored_agent_reported=stored_outcome.agent_reported,
        stored_changed_files=_stored_changed_files(stored_outcome),
        stored_observed=stored_outcome.observed,
        max_tokens=token_budget,
    )
    if branch_retry and outcome.status in {STATUS_PR_OPENED, STATUS_BRANCH_READY, STATUS_FAILED}:
        return _with_stored_outcome_evidence(outcome, stored_outcome, branch_retry=True)
    return outcome


__all__ = [
    "StoredFindFixOutcome",
    "build_find_fix_input",
    "load_find_fix_operation_records",
    "operation_records_from_stored_outputs",
    "resolve_code_source_adapter",
    "resolve_find_fix_agent",
    "resolve_find_fix_sandbox",
    "run_find_and_fix_onboarding_job",
    "stored_outcome_from_outputs",
]
