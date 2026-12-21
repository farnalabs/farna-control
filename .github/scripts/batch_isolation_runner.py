#!/usr/bin/env python3
"""Execute ONE bounded targeted split request for FAR-3476 failure isolation.

``batch_isolation.py run --runner-cmd`` invokes this script once per split. It
reads the request JSON from stdin, composes ONLY the requested source subset on
the recorded batch base in a temporary git worktree (cherry-picking the recorded
squash commits in source order), symlinks the prepared dependency directories,
and runs ONLY the bounded targeted test commands from the request's plan -
never a full backend/frontend suite.

It prints one JSON outcome object (``passed`` / ``failed`` / ``indeterminate``)
and exits 0. Infrastructure/composition problems are ``indeterminate`` so the
isolation engine parks the unresolved combination instead of blaming a PR.

Standard library only. It never pushes, commits, comments, labels or merges.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_DETAIL = 500
_OUTSIDE_BOUNDED_SUITES = "targeted plan command is outside the bounded suites"
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_TEST_FILE_RE = re.compile(
    r"^(?:backend/tests/[A-Za-z0-9_./-]+\.py|"
    r"frontend/(?:src|tests)/[A-Za-z0-9_./-]+\.(?:ts|tsx|js|jsx))$"
)
_GIT_BASE_ENV = {
    "GIT_AUTHOR_NAME": "merge-train-isolation",
    "GIT_AUTHOR_EMAIL": "merge-train-isolation@farna.dev",
    "GIT_COMMITTER_NAME": "merge-train-isolation",
    "GIT_COMMITTER_EMAIL": "merge-train-isolation@farna.dev",
}
_BACKEND_COMMAND_HEAD = ("uv", "run", "--no-build", "--no-sync")
_BACKEND_COMMAND_TAIL = (
    "-q",
    "--tb=short",
    "--timeout=120",
    "--maxfail=20",
    "-W",
    "error::pytest.PytestUnraisableExceptionWarning",
    "--disable-warnings",
)
_FRONTEND_COMMAND_HEAD = ("pnpm", "exec", "vitest", "run")
_FRONTEND_COMMAND_TAIL = ("--pool=threads", "--maxWorkers=2", "--bail=20", "--reporter=default")


class _RunnerInputError(ValueError):
    """A split request carried malformed or unsafe values (fail closed)."""


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise _RunnerInputError(f"{field} must be a lowercase 40 or 64 character hex commit SHA")
    return value


def _validate_test_file(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or ".." in value.split("/"):
        raise _RunnerInputError("targeted plan file is not a safe repo-relative test path")
    if not _TEST_FILE_RE.fullmatch(value):
        raise _RunnerInputError("targeted plan file is outside the bounded test directories")
    return value


def _indeterminate(detail: str) -> dict[str, Any]:
    return {"outcome": "indeterminate", "detail": detail[:MAX_DETAIL], "failed_tests": []}


def _run(argv: Sequence[str], *, cwd: str | Path, timeout: int) -> subprocess.CompletedProcess[str]:
    if not argv or not all(isinstance(part, str) and part for part in argv):
        raise _RunnerInputError("isolation command must be a non-empty list of strings")
    env = dict(os.environ)
    for key, value in _GIT_BASE_ENV.items():
        env.setdefault(key, value)
    return subprocess.run(list(argv), cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout, check=False, shell=False)


def _compose_subset(worktree: Path, sources: list[dict[str, Any]]) -> str | None:
    for source in sources:
        if not isinstance(source, Mapping):
            return "subset source record is malformed"
        raw_commit = source.get("squash_commit")
        if not raw_commit:
            return f"source PR #{source.get('number')} has no recorded squash commit; cannot compose subset"
        try:
            commit = _validate_sha(raw_commit, "squash_commit")
        except _RunnerInputError as exc:
            return f"subset composition failed at source PR #{source.get('number')}: {exc}"
        proc = _run(["git", "cherry-pick", "--no-commit", commit], cwd=worktree, timeout=120)
        if proc.returncode != 0:
            _run(["git", "cherry-pick", "--abort"], cwd=worktree, timeout=60)
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return f"subset composition failed at source PR #{source.get('number')}: {detail[-1] if detail else 'cherry-pick failed'}"[:MAX_DETAIL]
    return None


def _link_dependency(target: Path, source: Path) -> None:
    if not source.exists() or target.exists() or target.is_symlink():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(source, target_is_directory=True)
    except OSError:
        return


def _expected_command_argv(cwd_rel: str, files: Sequence[str]) -> list[str] | None:
    if cwd_rel == "backend":
        backend_files = [name.removeprefix("backend/") for name in files if name.startswith("backend/")]
        if not backend_files:
            return None
        return [*_BACKEND_COMMAND_HEAD, "pytest", *backend_files, *_BACKEND_COMMAND_TAIL]
    frontend_files = [name.removeprefix("frontend/") for name in files if name.startswith("frontend/")]
    if not frontend_files:
        return None
    return [*_FRONTEND_COMMAND_HEAD, *frontend_files, *_FRONTEND_COMMAND_TAIL]


def _plan_files(plan: Mapping[str, Any]) -> list[str]:
    raw_files = plan.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise _RunnerInputError(_OUTSIDE_BOUNDED_SUITES)
    return [_validate_test_file(item) for item in raw_files]


def _validate_plan_command(command: object, files: Sequence[str]) -> tuple[str, list[str]]:
    if not isinstance(command, Mapping):
        raise _RunnerInputError("targeted plan command is malformed")
    cwd_rel = command.get("cwd")
    argv = command.get("argv")
    if cwd_rel not in {"backend", "frontend"} or not isinstance(argv, list) or not all(isinstance(part, str) and part for part in argv):
        raise _RunnerInputError(_OUTSIDE_BOUNDED_SUITES)
    expected = _expected_command_argv(str(cwd_rel), files)
    if expected is None or list(argv) != expected:
        raise _RunnerInputError(_OUTSIDE_BOUNDED_SUITES)
    return str(cwd_rel), expected


def _validated_plan(plan: Mapping[str, Any]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    commands = plan.get("commands")
    if not isinstance(commands, list) or not commands:
        raise _RunnerInputError("targeted plan carries no runnable command")
    files = _plan_files(plan)
    return files, [_validate_plan_command(command, files) for command in commands]


def _backend_pythonpath(backend_root: Path, existing: str | None) -> str:
    """Prepend the composed worktree's ``backend/src`` to ``PYTHONPATH``.

    A reused workspace ``.venv`` carries an editable install whose ``.pth``
    points at the main checkout's ``backend/src``. Its path lands in
    ``sys.path`` after ``PYTHONPATH``, so prepending the temporary worktree's
    ``src`` makes the targeted tests import the composed subset rather than the
    untouched workspace checkout.
    """
    paths: list[str] = [str((backend_root / "src").resolve())]
    if existing:
        for entry in existing.split(os.pathsep):
            if entry and entry not in paths:
                paths.append(entry)
    return os.pathsep.join(paths)


def _command_env(cwd_rel: str, cwd: Path, repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    if cwd_rel == "backend":
        env["PYTHONPATH"] = _backend_pythonpath(cwd, env.get("PYTHONPATH"))
        backend_env = Path(os.environ.get("ISOLATION_BACKEND_ENV") or (repo_root / "backend" / ".venv"))
        if backend_env.exists():
            env["UV_PROJECT_ENVIRONMENT"] = str(backend_env)
            _link_dependency(cwd / ".venv", backend_env)
    else:
        node_modules = Path(os.environ.get("ISOLATION_FRONTEND_NODE_MODULES") or (repo_root / "frontend" / "node_modules"))
        if node_modules.exists():
            _link_dependency(cwd / "node_modules", node_modules)
    return env


def _execute_bounded_command(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: int,
    cwd_rel: str,
    files: list[str],
) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(argv, cwd=str(cwd), env=dict(env), capture_output=True, text=True, timeout=timeout, check=False, shell=False)
    except FileNotFoundError as exc:
        return _indeterminate(f"targeted test command unavailable: {exc}")
    except subprocess.TimeoutExpired:
        return _indeterminate(f"targeted test command timed out after {timeout}s")
    except OSError as exc:
        return _indeterminate(f"targeted test command could not start: {exc}")
    if proc.returncode in (126, 127):
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return _indeterminate(f"targeted test command unavailable (exit {proc.returncode}): {tail[-1] if tail else ''}")
    if proc.returncode != 0:
        return {
            "outcome": "failed",
            "detail": f"targeted {cwd_rel} failing subset reproduced (exit {proc.returncode})",
            "failed_tests": list(files),
        }
    return None


def _run_plan(worktree: Path, plan: dict[str, Any], *, repo_root: Path, timeout: int) -> dict[str, Any]:
    try:
        files, commands = _validated_plan(plan)
    except _RunnerInputError as exc:
        return _indeterminate(str(exc))
    for cwd_rel, argv in commands:
        cwd = worktree / cwd_rel
        if not cwd.is_dir():
            return _indeterminate(f"targeted suite directory {cwd_rel!r} is missing from the composed subset")
        env = _command_env(cwd_rel, cwd, repo_root)
        failure = _execute_bounded_command(argv, cwd=cwd, env=env, timeout=timeout, cwd_rel=cwd_rel, files=files)
        if failure is not None:
            return failure
    return {"outcome": "passed", "detail": "targeted failing subset passed", "failed_tests": []}


def execute_request(request: dict[str, Any], *, repo_root: Path, timeout: int = 1800) -> dict[str, Any]:
    base_sha_raw = request.get("base_sha")
    sources = request.get("sources")
    plan = request.get("plan")
    if not base_sha_raw or not isinstance(sources, list) or not sources or not isinstance(plan, dict):
        return {"outcome": "indeterminate", "detail": "split request is incomplete", "failed_tests": []}
    try:
        base_sha = _validate_sha(base_sha_raw, "base_sha")
    except _RunnerInputError as exc:
        return _indeterminate(f"invalid split request: {exc}")
    tmp_root = Path(tempfile.mkdtemp(prefix="farna-isolation-"))
    worktree = tmp_root / "worktree"
    added = False
    try:
        add = _run(["git", "worktree", "add", "--detach", str(worktree), base_sha], cwd=repo_root, timeout=120)
        if add.returncode != 0:
            detail = (add.stderr or add.stdout or "").strip().splitlines()
            return {"outcome": "indeterminate", "detail": f"could not create subset worktree: {detail[-1] if detail else 'git worktree add failed'}"[:MAX_DETAIL], "failed_tests": []}
        added = True
        compose_error = _compose_subset(worktree, sources)
        if compose_error is not None:
            return {"outcome": "indeterminate", "detail": compose_error, "failed_tests": []}
        result = _run_plan(worktree, plan, repo_root=repo_root, timeout=timeout)
        return {"failed_tests": [], **result}
    finally:
        if added:
            _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo_root, timeout=120)
            _run(["git", "worktree", "prune"], cwd=repo_root, timeout=60)
        shutil.rmtree(tmp_root, ignore_errors=True)


def main() -> int:
    try:
        raw = sys.stdin.read()
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("request is not a JSON object")
    except (OSError, ValueError) as exc:
        print(json.dumps({"outcome": "indeterminate", "detail": f"invalid split request: {exc}", "failed_tests": []}))
        return 0
    repo_root = Path(os.environ.get("ISOLATION_REPO_ROOT") or ".").resolve()
    try:
        timeout = int(os.environ.get("ISOLATION_SUBSET_TIMEOUT_SECONDS", "1800") or "1800")
    except ValueError:
        timeout = 1800
    try:
        result = execute_request(request, repo_root=repo_root, timeout=max(60, timeout))
    except Exception as exc:
        result = {"outcome": "indeterminate", "detail": f"isolation runner failed: {exc}"[:MAX_DETAIL], "failed_tests": []}
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
