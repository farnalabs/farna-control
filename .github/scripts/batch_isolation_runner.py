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
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

MAX_DETAIL = 500


def _run(argv: list[str], *, cwd: str | Path, timeout: int) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "merge-train-isolation")
    env.setdefault("GIT_AUTHOR_EMAIL", "merge-train-isolation@farna.dev")
    env.setdefault("GIT_COMMITTER_NAME", "merge-train-isolation")
    env.setdefault("GIT_COMMITTER_EMAIL", "merge-train-isolation@farna.dev")
    return subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout, check=False)


def _compose_subset(worktree: Path, sources: list[dict[str, Any]]) -> str | None:
    for source in sources:
        commit = str(source.get("squash_commit") or "")
        if not commit:
            return f"source PR #{source.get('number')} has no recorded squash commit; cannot compose subset"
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


def _run_plan(worktree: Path, plan: dict[str, Any], *, repo_root: Path, timeout: int) -> dict[str, Any]:
    commands = plan.get("commands") or []
    if not isinstance(commands, list) or not commands:
        return {"outcome": "indeterminate", "detail": "targeted plan carries no runnable command"}
    for command in commands:
        if not isinstance(command, dict):
            return {"outcome": "indeterminate", "detail": "targeted plan command is malformed"}
        cwd_rel = str(command.get("cwd") or "")
        argv = command.get("argv")
        if cwd_rel not in {"backend", "frontend"} or not isinstance(argv, list) or not all(isinstance(part, str) for part in argv):
            return {"outcome": "indeterminate", "detail": "targeted plan command is outside the bounded suites"}
        cwd = worktree / cwd_rel
        if not cwd.is_dir():
            return {"outcome": "indeterminate", "detail": f"targeted suite directory {cwd_rel!r} is missing from the composed subset"}
        env = dict(os.environ)
        if cwd_rel == "backend":
            backend_env = Path(os.environ.get("ISOLATION_BACKEND_ENV") or (repo_root / "backend" / ".venv"))
            if backend_env.exists():
                env["UV_PROJECT_ENVIRONMENT"] = str(backend_env)
                _link_dependency(cwd / ".venv", backend_env)
        if cwd_rel == "frontend":
            node_modules = Path(os.environ.get("ISOLATION_FRONTEND_NODE_MODULES") or (repo_root / "frontend" / "node_modules"))
            if node_modules.exists():
                _link_dependency(cwd / "node_modules", node_modules)
        try:
            proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError as exc:
            return {"outcome": "indeterminate", "detail": f"targeted test command unavailable: {exc}"[:MAX_DETAIL]}
        except subprocess.TimeoutExpired:
            return {"outcome": "indeterminate", "detail": f"targeted test command timed out after {timeout}s"}
        except OSError as exc:
            return {"outcome": "indeterminate", "detail": f"targeted test command could not start: {exc}"[:MAX_DETAIL]}
        if proc.returncode in (126, 127):
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return {"outcome": "indeterminate", "detail": f"targeted test command unavailable (exit {proc.returncode}): {tail[-1] if tail else ''}"[:MAX_DETAIL]}
        if proc.returncode != 0:
            return {
                "outcome": "failed",
                "detail": f"targeted {cwd_rel} failing subset reproduced (exit {proc.returncode})",
                "failed_tests": list(plan.get("files") or []),
            }
    return {"outcome": "passed", "detail": "targeted failing subset passed", "failed_tests": []}


def execute_request(request: dict[str, Any], *, repo_root: Path, timeout: int = 1800) -> dict[str, Any]:
    base_sha = str(request.get("base_sha") or "")
    sources = request.get("sources")
    plan = request.get("plan")
    if not base_sha or not isinstance(sources, list) or not sources or not isinstance(plan, dict):
        return {"outcome": "indeterminate", "detail": "split request is incomplete", "failed_tests": []}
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
