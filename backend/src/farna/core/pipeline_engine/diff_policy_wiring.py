"""Runtime wiring for the ``diff_policy`` check: build the resolved changed set.

The pure resolution and policy evaluation live in
``farna.core.check_engine.changed_sets``. This module supplies the runtime
inputs the check loop needs for one ``diff_policy`` check:

* the **reported** set - the agent-emitted ``changed_files`` list on the node's
  contract output;
* the **observed** set - the platform's read of changed files from the
  organisation's GitHub connector at pinned commit SHAs taken from the run's
  GitHub payload (base-to-head compare when a base SHA is present, otherwise
  the pinned commit's own diff). A moving branch tip is never used as observed;
* the Evidence owner - the run's ``owner_team_id``.

Everything is best-effort for OBSERVATION only: a missing hub, connector error
or truncated response is logged and the check falls back to the reported set
with its provenance recorded honestly. When neither set is available the
resolver returns ``None`` and the engine fails the check closed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from farna.connectors.base import ConnectorQuery
from farna.core.check_engine.changed_sets import (
    ChangedSet,
    ChangedSetResolutionError,
    ResolvedChangedSet,
    resolve_changed_set,
)
from farna.db.rls import set_rls_execution_context, set_rls_org

_log = logging.getLogger(__name__)

_PINNED_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_PAYLOAD_DEPTH = 6
_MAX_PAYLOAD_ITEMS = 50
_OBSERVED_PAGE_LIMIT = 3000
_MAX_OBSERVED_PAGES = 100


@dataclass(frozen=True)
class DiffPolicyCheckContext:
    """Runtime inputs for one ``diff_policy`` check.

    ``resolved`` is what the engine evaluates; ``owner_team_id`` is the parent
    run's team, recorded on the changed-set Evidence rows.
    """

    resolved: ResolvedChangedSet
    owner_team_id: UUID | None = None


def extract_reported_changed_files(output: Any) -> ChangedSet | None:
    """Build the ``reported`` changed set from the node output's ``changed_files``.

    Returns ``None`` when the output carries no ``changed_files`` list or the
    list is malformed (a non-string entry, or a bare string) - a malformed
    self-report is not silently coerced into an empty changed set. An explicit
    empty list is a valid (empty) reported set.
    """
    if not isinstance(output, Mapping):
        return None
    raw = output.get("changed_files")
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        _log.warning("diff_policy.reported_changed_files_malformed", extra={"shape": type(raw).__name__})
        return None
    paths: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            _log.warning("diff_policy.reported_changed_files_malformed", extra={"entry_type": type(entry).__name__})
            return None
        if entry.strip():
            paths.append(entry)
    return ChangedSet.reported(paths, source="agent_output")


def _github_target_in_mapping(payload: Mapping[str, Any]) -> tuple[str, str | None, str] | None:
    repository = payload.get("repository")
    pull_request = payload.get("pull_request")
    full_name = repository.get("full_name") if isinstance(repository, Mapping) else None
    head = pull_request.get("head") if isinstance(pull_request, Mapping) else None
    sha = head.get("sha") if isinstance(head, Mapping) else None
    if not isinstance(full_name, str) or not isinstance(sha, str):
        return None
    normalized_sha = sha.strip().lower()
    if _REPO_FULL_NAME_RE.fullmatch(full_name) is None:
        return None
    if _PINNED_SHA_RE.fullmatch(normalized_sha) is None:
        return None
    base = pull_request.get("base") if isinstance(pull_request, Mapping) else None
    base_sha: str | None = None
    if base is not None:
        base_raw = base.get("sha") if isinstance(base, Mapping) else None
        if not isinstance(base_raw, str):
            return None
        normalized_base = base_raw.strip().lower()
        if _PINNED_SHA_RE.fullmatch(normalized_base) is None:
            return None
        base_sha = normalized_base
    return full_name, base_sha, normalized_sha


def _find_github_target(payload: Any, *, depth: int = 0) -> tuple[str, str | None, str] | None:
    if depth > _MAX_PAYLOAD_DEPTH:
        return None
    if isinstance(payload, Mapping):
        direct = _github_target_in_mapping(payload)
        if direct is not None:
            return direct
        for value in payload.values():
            found = _find_github_target(value, depth=depth + 1)
            if found is not None:
                return found
        return None
    if isinstance(payload, (list, tuple)):
        for item in payload[:_MAX_PAYLOAD_ITEMS]:
            found = _find_github_target(item, depth=depth + 1)
            if found is not None:
                return found
    return None


def extract_github_observation_target(*payloads: Any) -> tuple[str, str | None, str] | None:
    """Find the first GitHub ``(repo_full_name, base_sha, head_sha)`` in *payloads*.

    Only the run's recorded GitHub payload is inspected by the runtime caller;
    node output is never an observation anchor. Both SHAs, when present, must
    be pinned 40-hex commits, so a branch name is never accepted.
    """
    for payload in payloads:
        found = _find_github_target(payload)
        if found is not None:
            return found
    return None


def _paths_from_commit_file_records(records: Any) -> list[str] | None:
    if not isinstance(records, list):
        return None
    paths: list[str] = []
    for record in records:
        if not isinstance(record, Mapping):
            return None
        path = record.get("path")
        if not isinstance(path, str) or not path.strip():
            return None
        paths.append(path)
    return paths


async def _query_all_changed_paths(connector: Any, resource: str, filters: dict[str, str]) -> list[str] | None:
    paths: list[str] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    while True:
        result = await connector.query(
            ConnectorQuery(resource=resource, filters=filters, cursor=cursor, limit=_OBSERVED_PAGE_LIMIT),
        )
        metadata = getattr(result, "metadata", None)
        if isinstance(metadata, Mapping) and metadata.get("files_truncated") is True:
            _log.warning("diff_policy.changed_set_truncated", extra={"resource": resource})
            return None
        page_paths = _paths_from_commit_file_records(getattr(result, "records", None))
        if page_paths is None:
            _log.warning("diff_policy.changed_set_malformed", extra={"resource": resource})
            return None
        paths.extend(page_paths)
        next_cursor = getattr(result, "next_cursor", None)
        if not isinstance(next_cursor, str) or not next_cursor:
            return paths
        pages += 1
        if next_cursor in seen_cursors or pages >= _MAX_OBSERVED_PAGES:
            _log.warning("diff_policy.changed_set_pagination_incomplete", extra={"resource": resource})
            return None
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def fetch_observed_changed_set(
    *,
    repo: str,
    commit_sha: str,
    hub: Any,
    base_sha: str | None = None,
) -> ChangedSet | None:
    """Read the observed changed set for *repo* at pinned commit SHA(s) from GitHub.

    Uses ``compare_files`` with both pinned SHAs when a base SHA is available,
    otherwise the pinned commit's own ``commit_files`` diff. Walks the
    organisation's initialised GitHub connectors through the run's
    ``ConnectorHub`` (``operation="read"`` enforces the connector ACL and
    air-gap refusal via :meth:`ConnectorHub.get`). A connector that fails,
    returns malformed data, or reports a truncated result is logged and
    skipped; ``None`` means the platform could not observe a trustworthy set.
    """
    if hub is None:
        _log.info("diff_policy.observed_unavailable_no_connector_hub")
        return None
    try:
        connector_ids = hub.connector_ids_of_type("github")
    except Exception as exc:
        _log.warning("diff_policy.connector_lookup_failed", extra={"error_type": type(exc).__name__})
        return None
    if base_sha is not None:
        resource = "compare_files"
        filters = {"repo": repo, "base": base_sha, "head": commit_sha}
    else:
        resource = "commit_files"
        filters = {"repo": repo, "ref": commit_sha}
    for connector_id in connector_ids:
        try:
            connector = hub.get(connector_id, operation="read")
        except Exception as exc:
            _log.warning(
                "diff_policy.connector_unavailable",
                extra={"connector_id": str(connector_id), "error_type": type(exc).__name__},
            )
            continue
        try:
            paths = await _query_all_changed_paths(connector, resource, filters)
        except Exception as exc:
            _log.warning(
                "diff_policy.commit_files_failed",
                extra={"connector_id": str(connector_id), "repo": repo, "error_type": type(exc).__name__},
            )
            continue
        if paths is None:
            _log.warning("diff_policy.observed_set_rejected", extra={"connector_id": str(connector_id), "repo": repo})
            continue
        return ChangedSet.observed(paths, source="vcs_connector", commit_sha=commit_sha)
    return None


async def build_diff_policy_check_context(
    *,
    output: Any,
    input_payload: Any,
    owner_team_id: UUID | None,
    hub: Any,
) -> DiffPolicyCheckContext | None:
    """Resolve observed-over-reported for one check and return the context.

    Returns ``None`` when neither a reported nor an observed set is available -
    the engine fails such a check closed.
    """
    reported = extract_reported_changed_files(output)
    target = extract_github_observation_target(input_payload)
    observed: ChangedSet | None = None
    if target is not None:
        repo, base_sha, commit_sha = target
        observed = await fetch_observed_changed_set(
            repo=repo,
            commit_sha=commit_sha,
            base_sha=base_sha,
            hub=hub,
        )
    if observed is None and reported is None:
        _log.warning("diff_policy.no_changed_set_available", extra={"has_github_target": target is not None})
        return None
    try:
        resolved = resolve_changed_set(observed=observed, reported=reported)
    except ChangedSetResolutionError as exc:
        _log.warning("diff_policy.changed_set_resolution_failed", extra={"error_type": type(exc).__name__})
        return None
    return DiffPolicyCheckContext(resolved=resolved, owner_team_id=owner_team_id)


async def _load_run_context(
    *,
    run_id: UUID | None,
    org_id: UUID | None,
    session_factory: Any,
) -> tuple[Any, UUID | None]:
    if run_id is None or org_id is None or session_factory is None:
        return None, None
    from farna.db.models.run import Run

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            row = (
                await session.execute(
                    select(Run.input_payload, Run.owner_team_id).where(
                        Run.id == run_id,
                        Run.organisation_id == org_id,
                    )
                )
            ).first()
    except Exception as exc:
        _log.warning("diff_policy.run_context_read_failed", extra={"run_id": str(run_id), "error_type": type(exc).__name__})
        return None, None
    if row is None:
        return None, None
    input_payload = row[0] if not hasattr(row, "input_payload") else row.input_payload
    owner_team_id = row[1] if not hasattr(row, "owner_team_id") else row.owner_team_id
    if not isinstance(owner_team_id, UUID) and owner_team_id is not None:
        try:
            owner_team_id = UUID(str(owner_team_id))
        except ValueError:
            owner_team_id = None
    return input_payload, owner_team_id


async def resolve_run_diff_policy_changed_set(
    *,
    output: Any,
    run_id: UUID | None,
    org_id: UUID | None,
    session_factory: Any,
) -> DiffPolicyCheckContext | None:
    """Default production resolver for a run's ``diff_policy`` changed set."""
    run_input, owner_team_id = await _load_run_context(run_id=run_id, org_id=org_id, session_factory=session_factory)
    from farna.core.pipeline_engine.decorator import get_connector_hub

    return await build_diff_policy_check_context(
        output=output,
        input_payload=run_input,
        owner_team_id=owner_team_id,
        hub=get_connector_hub(),
    )
