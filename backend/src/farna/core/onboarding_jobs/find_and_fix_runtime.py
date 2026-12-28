from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from langchain_core.messages import HumanMessage
from sqlalchemy import select

from farna.connectors.code_source import (
    CodeSourceAdapter,
    CodeSourceList,
    CodeSourceProvider,
)
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.library_service.onboarding_find_fix import FIND_FIX_INPUT_SCHEMA, FIND_FIX_PROMPT
from farna.core.onboarding_jobs.branch_safety import BranchSafetyError, assert_valid_ref_name
from farna.core.onboarding_jobs.find_and_fix import (
    CommandObservation,
    CommitObservation,
    FindFixContext,
    FindFixError,
    FindFixInput,
    FindFixInputError,
    FindFixOutcome,
    FindFixValidationError,
    _is_repo_relative_path,
    execute_find_and_fix_job,
    parse_find_fix_input,
)
from farna.core.onboarding_jobs.policy import OnboardingJobPolicy
from farna.core.workspace_paths import WorkspacePathValidationError, validate_host_workspace_path, validate_path_within_root
from farna.db.models.agent import Agent
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.model_backend import ModelBackend
from farna.db.rls import set_rls_org

_INPUT_SCHEMA_FIELDS = frozenset(FIND_FIX_INPUT_SCHEMA["properties"]) | {"run_id"}
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_GIT_TIMEOUT_SECONDS = 60.0
_MAX_COMMAND_OUTPUT_BYTES = 4096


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
        del ref, repository, owner, cursor
        base = validate_path_within_root(self._root / subfolder, self._root) if subfolder else self._root
        items: list[dict[str, Any]] = []
        for path in sorted(base.rglob("*")):
            if len(items) >= limit:
                break
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(self._root).as_posix()
            if ".git" in relative.split("/"):
                continue
            items.append({"path": relative})
        return CodeSourceList(provider=CodeSourceProvider.LOCAL, items=items, limit=limit)

    async def read_file(
        self,
        path: str,
        *,
        ref: str | None = None,
        repository: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        del ref, repository, owner
        target = validate_path_within_root(self._root / path, self._root)
        return {"path": path, "content": target.read_text(encoding="utf-8", errors="replace")}


class _LocalGitSandbox:
    def __init__(self, root: Path, *, timeout_seconds: int) -> None:
        self._root = root
        self._timeout = max(1, timeout_seconds)
        self._branch = ""

    @property
    def worktree_path(self) -> str:
        return str(self._root)

    async def _git(self, *args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(self._root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=wait_seconds or _GIT_TIMEOUT_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise FindFixError("git operation timed out", error_code="find_fix_git_timeout") from None
        return process.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

    async def is_clean(self) -> bool:
        code, stdout, _stderr = await self._git("status", "--porcelain")
        if code != 0:
            raise FindFixError("could not inspect workspace status", error_code="find_fix_git_failed")
        return not stdout.strip()

    async def prepare(self, *, branch: str, base_ref: str) -> None:
        try:
            assert_valid_ref_name(branch)
            assert_valid_ref_name(base_ref)
        except BranchSafetyError as exc:
            raise FindFixError(str(exc), error_code="find_fix_invalid_branch") from exc
        code, _stdout, stderr = await self._git("checkout", "--quiet", "-B", branch, base_ref)
        if code != 0:
            raise FindFixError(f"could not prepare branch: {stderr.strip()}", error_code="find_fix_prepare_failed")
        self._branch = branch

    def _safe_target(self, path: str) -> Path:
        if not _is_repo_relative_path(path):
            raise FindFixValidationError(f"path must be repository-relative: {path!r}")
        target = self._root.joinpath(*path.split("/"))
        resolved = target.resolve()
        if resolved != self._root and self._root not in resolved.parents:
            raise FindFixValidationError(f"path escapes the workspace: {path!r}")
        return target

    async def write_file(self, path: str, content: str) -> None:
        target = self._safe_target(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    async def run_command(self, command: str) -> CommandObservation:
        tokens = shlex.split(command)
        if not tokens:
            raise FindFixValidationError("command must not be empty")
        env = os.environ.copy()
        index = 0
        while index < len(tokens) and _ENV_ASSIGNMENT_RE.fullmatch(tokens[index]):
            key, value = tokens[index].split("=", 1)
            env[key] = value
            index += 1
        if index >= len(tokens):
            raise FindFixValidationError("command has no executable")
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *tokens[index:],
            cwd=str(self._root),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self._timeout)
            exit_code = int(process.returncode or 0)
            output = (stdout + stderr).decode("utf-8", errors="replace")
        except TimeoutError:
            process.kill()
            await process.wait()
            exit_code = 124
            output = "command timed out"
        return CommandObservation(
            exit_code=exit_code,
            output=output[-_MAX_COMMAND_OUTPUT_BYTES:],
            elapsed_seconds=time.monotonic() - started,
            cost_usd=0.0,
        )

    async def changed_files(self) -> Sequence[str]:
        code, stdout, _stderr = await self._git("status", "--porcelain", "--untracked-files=all")
        if code != 0:
            raise FindFixError("could not list changed files", error_code="find_fix_git_failed")
        paths: list[str] = []
        for line in stdout.splitlines():
            if len(line) < 4:
                continue
            raw = line[3:]
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1]
            raw = raw.strip().strip('"')
            if _is_repo_relative_path(raw) and raw not in paths:
                paths.append(raw)
        return paths

    async def commit(self, message: str) -> CommitObservation:
        changed = list(await self.changed_files())
        if not changed:
            raise FindFixError("no changed files to commit", error_code="find_fix_nothing_to_commit")
        code, _stdout, stderr = await self._git("add", "--", *changed)
        if code != 0:
            raise FindFixError(f"could not stage changed files: {stderr.strip()}", error_code="find_fix_commit_failed")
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
            raise FindFixError(f"could not commit changed files: {stderr.strip()}", error_code="find_fix_commit_failed")
        code, stdout, stderr = await self._git("rev-parse", "HEAD")
        if code != 0 or not stdout.strip():
            raise FindFixError(f"could not read the commit SHA: {stderr.strip()}", error_code="find_fix_commit_failed")
        return CommitObservation(commit_sha=stdout.strip(), branch=self._branch)


def _apply_policy_scopes(payload: dict[str, Any], policy: OnboardingJobPolicy) -> None:
    raw_scopes = payload.get("credential_scopes")
    if raw_scopes is None:
        payload["credential_scopes"] = sorted(policy.credential_scopes)
        return
    if isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, str):
        excess = {str(scope).strip() for scope in raw_scopes if isinstance(scope, str)} - set(policy.credential_scopes)
        if excess:
            raise FindFixInputError(f"credential_scopes exceed the onboarding policy: {sorted(excess)}")


def _apply_policy_open_pr(payload: dict[str, Any], policy: OnboardingJobPolicy) -> None:
    raw_open_pr = payload.get("open_pr")
    if raw_open_pr is True and not policy.open_pr:
        raise FindFixInputError("open_pr is not permitted by the onboarding policy")
    payload.setdefault("open_pr", policy.open_pr)
    payload.setdefault("default_branch", policy.default_branch)


def _apply_policy_paths(payload: dict[str, Any], policy: OnboardingJobPolicy) -> None:
    raw_allowed = payload.get("allowed_paths")
    if raw_allowed is None:
        if policy.changed_path_scope:
            payload["allowed_paths"] = list(policy.changed_path_scope)
        return
    if not policy.changed_path_scope or not isinstance(raw_allowed, Sequence) or isinstance(raw_allowed, str):
        return
    prefixes = tuple(prefix.rstrip("/") for prefix in policy.changed_path_scope)
    for item in raw_allowed:
        normalized = str(item).strip().replace("\\", "/").rstrip("/") if isinstance(item, str) else ""
        if not normalized or not any(normalized == prefix or normalized.startswith(prefix + "/") for prefix in prefixes):
            raise FindFixInputError(f"allowed_paths exceed the onboarding policy scope: {item!r}")


def build_find_fix_input(*, run_id: str, input_payload: Mapping[str, Any], policy: OnboardingJobPolicy) -> FindFixInput:
    payload: dict[str, Any] = {key: value for key, value in input_payload.items() if key in _INPUT_SCHEMA_FIELDS and key != "run_id"}
    payload["run_id"] = str(run_id)
    _apply_policy_scopes(payload, policy)
    _apply_policy_open_pr(payload, policy)
    _apply_policy_paths(payload, policy)
    return parse_find_fix_input(payload)


async def _resolve_workspace_root(request: FindFixInput, *, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> Path:
    workspace = request.source.workspace
    if not workspace:
        raise FindFixError("a local checkout workspace is required to run the find-and-fix job", error_code="find_fix_workspace_unavailable")
    try:
        candidate = validate_host_workspace_path(workspace)
    except WorkspacePathValidationError as exc:
        raise FindFixError(str(exc), error_code="find_fix_workspace_invalid") from exc
    from farna.core.workspace_allowlist import list_runner_workspace_folders

    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        folders = await list_runner_workspace_folders(session, org_id)
    for folder in folders:
        try:
            validate_path_within_root(candidate, folder.path)
        except WorkspacePathValidationError:
            continue
        return candidate
    raise FindFixError("workspace is not in the organisation allowlist", error_code="find_fix_workspace_not_allowed")


async def resolve_code_source_adapter(
    request: FindFixInput,
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    connector_hub: Any | None,
) -> Any:
    if request.source.provider is CodeSourceProvider.LOCAL:
        root = await _resolve_workspace_root(request, org_id=org_id, session_factory=session_factory)
        return _LocalCodeSourceAdapter(root)
    if connector_hub is None:
        raise FindFixError("no connector hub is available for the selected forge", error_code="find_fix_connector_unavailable")
    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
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
    for row in rows:
        try:
            connector = connector_hub.get(row.id)
        except ConnectorNotFoundError:
            continue
        return CodeSourceAdapter(
            connector,
            request.source.provider,
            owner=request.source.owner,
            repository=request.source.repository,
            workspace=request.source.workspace,
        )
    raise FindFixError(f"no active {request.source.provider.value} connector is available", error_code="find_fix_connector_unavailable")


async def resolve_find_fix_sandbox(request: FindFixInput, *, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> _LocalGitSandbox:
    root = await _resolve_workspace_root(request, org_id=org_id, session_factory=session_factory)
    return _LocalGitSandbox(root, timeout_seconds=request.max_seconds)


def _response_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = [line for line in cleaned.splitlines() if not line.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        raise FindFixValidationError("agent reply did not contain a JSON object")
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise FindFixValidationError(f"agent reply was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise FindFixValidationError("agent reply must be a JSON object")
    return parsed


async def _resolve_backend_id(*, org_id: uuid.UUID, session_factory: Callable[[], Any], graph_json: Mapping[str, Any]) -> uuid.UUID:
    agent_id: uuid.UUID | None = None
    for node in graph_json.get("nodes", []) or []:
        if not isinstance(node, Mapping):
            continue
        raw_agent = node.get("agent_id")
        if isinstance(raw_agent, str):
            try:
                agent_id = uuid.UUID(raw_agent)
            except ValueError:
                agent_id = None
            if agent_id is not None:
                break
    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        if agent_id is not None:
            agent = (await session.execute(select(Agent).where(Agent.organisation_id == org_id, Agent.id == agent_id))).scalar_one_or_none()
            if agent is not None and agent.model_backend_id is not None:
                return cast(uuid.UUID, agent.model_backend_id)
        backend = (await session.execute(select(ModelBackend).where(ModelBackend.organisation_id == org_id, ModelBackend.status == "active").limit(1))).scalars().first()
    if backend is None:
        raise FindFixError("no active model backend is configured for the find-and-fix agent", error_code="find_fix_model_backend_unavailable")
    return cast(uuid.UUID, backend.id)


async def resolve_find_fix_agent(
    request: FindFixInput,
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    model_backend_hub: Any | None,
    graph_json: Mapping[str, Any],
) -> Callable[[FindFixContext], Any]:
    del request
    if model_backend_hub is None:
        raise FindFixError("no model backend hub is available for the find-and-fix agent", error_code="find_fix_model_backend_unavailable")
    backend_id = await _resolve_backend_id(org_id=org_id, session_factory=session_factory, graph_json=graph_json)
    backend = await model_backend_hub.get(backend_id)

    async def _run(context: FindFixContext) -> dict[str, Any]:
        rendered = FIND_FIX_PROMPT.replace("{{ input }}", context.prompt_input)
        reply = await backend.invoke([HumanMessage(content=rendered)])
        return _extract_json_object(_response_text(reply))

    return _run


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
    records: Sequence[Any] = (),
) -> FindFixOutcome:
    request = build_find_fix_input(run_id=run_id, input_payload=input_payload, policy=policy)
    adapter = await resolve_code_source_adapter(request, org_id=org_id, session_factory=session_factory, connector_hub=connector_hub)
    sandbox = await resolve_find_fix_sandbox(request, org_id=org_id, session_factory=session_factory)
    run_agent = await resolve_find_fix_agent(
        request,
        org_id=org_id,
        session_factory=session_factory,
        model_backend_hub=model_backend_hub,
        graph_json=graph_json,
    )
    return await execute_find_and_fix_job(adapter, sandbox, request=request, run_agent=run_agent, records=records)


__all__ = [
    "build_find_fix_input",
    "resolve_code_source_adapter",
    "resolve_find_fix_agent",
    "resolve_find_fix_sandbox",
    "run_find_and_fix_onboarding_job",
]
