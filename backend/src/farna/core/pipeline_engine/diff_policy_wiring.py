from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select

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
    resolved: ResolvedChangedSet
    owner_team_id: UUID | None = None
    skip_evidence: bool = False


def extract_reported_changed_files(output: Any) -> ChangedSet | None:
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
        previous_path = record.get("previous_path")
        if previous_path is not None:
            if not isinstance(previous_path, str) or not previous_path.strip():
                return None
            if previous_path != path:
                paths.append(previous_path)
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
        return ChangedSet.observed(paths, source="vcs_connector", commit_sha=commit_sha, repo=repo)
    return None


async def build_diff_policy_check_context(
    *,
    output: Any,
    observation_payload: Any = None,
    owner_team_id: UUID | None,
    hub: Any,
    skip_evidence: bool = False,
) -> DiffPolicyCheckContext | None:
    reported = extract_reported_changed_files(output)
    target = extract_github_observation_target(observation_payload)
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
    return DiffPolicyCheckContext(resolved=resolved, owner_team_id=owner_team_id, skip_evidence=skip_evidence)


def _row_field(row: Any, name: str, index: int) -> Any:
    if hasattr(row, name):
        return getattr(row, name)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return None


def _uuid_or_none(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if value is None:
        return None
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _webhook_trigger_origin_matches(row: Any, trigger_id: UUID) -> bool:
    if _row_field(row, "stored_trigger_type", 3) != "webhook" or _row_field(row, "alert_provider", 4) is not None:
        return False
    if _uuid_or_none(_row_field(row, "trigger_id_check", 5)) != trigger_id:
        return False
    if _row_field(row, "trigger_stored_trigger_type", 6) != "webhook" or _row_field(row, "trigger_alert_provider", 7) is not None:
        return False
    trigger_config = _row_field(row, "trigger_config_json", 8)
    if isinstance(trigger_config, Mapping):
        provider = trigger_config.get("tracker_provider")
        if provider is not None and str(provider).strip().lower() != "github":
            return False
    return True


def _accepted_trigger_event_matches(row: Any, *, trigger_id: UUID, run_id: UUID) -> bool:
    if _row_field(row, "trigger_event_id", 9) is None:
        return False
    if _uuid_or_none(_row_field(row, "trigger_event_run_id", 10)) != run_id:
        return False
    if _uuid_or_none(_row_field(row, "trigger_event_trigger_id", 11)) != trigger_id:
        return False
    if _row_field(row, "trigger_event_stored_trigger_type", 12) != "webhook" or _row_field(row, "trigger_event_alert_provider", 13) is not None:
        return False
    validation_result = _row_field(row, "trigger_event_validation_result", 14)
    return isinstance(validation_result, str) and validation_result == "accepted"


def _verified_webhook_observation_payload(row: Any, *, run_id: UUID) -> Any:
    trigger_id = _uuid_or_none(_row_field(row, "trigger_id", 2))
    if trigger_id is None:
        return None
    if not _webhook_trigger_origin_matches(row, trigger_id):
        return None
    if not _accepted_trigger_event_matches(row, trigger_id=trigger_id, run_id=run_id):
        return None
    raw_payload = _row_field(row, "webhook_raw_payload", 15)
    if isinstance(raw_payload, Mapping):
        return raw_payload
    input_payload = _row_field(row, "input_payload", 0)
    return input_payload if isinstance(input_payload, Mapping) else None


def _run_owner_and_webhook_probe(row: Any) -> tuple[UUID | None, bool]:
    owner_team_id = _uuid_or_none(_row_field(row, "owner_team_id", 1))
    stored_trigger_type = _row_field(row, "stored_trigger_type", 3)
    alert_provider = _row_field(row, "alert_provider", 4)
    trigger_id = _uuid_or_none(_row_field(row, "trigger_id", 2))
    should_probe_webhook = stored_trigger_type == "webhook" and alert_provider is None and trigger_id is not None
    return owner_team_id, bool(should_probe_webhook)


async def _load_webhook_anchor_row(session: Any, *, run_id: UUID, org_id: UUID) -> Any:
    from farna.db.models.run import Run
    from farna.db.models.trigger import Trigger
    from farna.db.models.trigger_event import TriggerEvent
    from farna.db.models.webhook import WebhookPayload

    webhook_statement = (
        select(
            Run.input_payload,
            Run.owner_team_id,
            Run.trigger_id,
            Run.stored_trigger_type,
            Run.alert_provider,
            Trigger.id.label("trigger_id_check"),
            Trigger.stored_trigger_type.label("trigger_stored_trigger_type"),
            Trigger.alert_provider.label("trigger_alert_provider"),
            Trigger.config_json.label("trigger_config_json"),
            TriggerEvent.id.label("trigger_event_id"),
            TriggerEvent.run_id.label("trigger_event_run_id"),
            TriggerEvent.trigger_id.label("trigger_event_trigger_id"),
            TriggerEvent.stored_trigger_type.label("trigger_event_stored_trigger_type"),
            TriggerEvent.alert_provider.label("trigger_event_alert_provider"),
            TriggerEvent.validation_result.label("trigger_event_validation_result"),
            WebhookPayload.raw_payload.label("webhook_raw_payload"),
            WebhookPayload.id.label("webhook_payload_id"),
        )
        .join(Trigger, Trigger.id == Run.trigger_id)
        .join(
            TriggerEvent,
            and_(
                TriggerEvent.organisation_id == Run.organisation_id,
                TriggerEvent.trigger_id == Run.trigger_id,
                TriggerEvent.run_id == Run.id,
            ),
        )
        .outerjoin(
            WebhookPayload,
            and_(
                WebhookPayload.organisation_id == TriggerEvent.organisation_id,
                WebhookPayload.trigger_event_id == TriggerEvent.id,
            ),
        )
        .where(
            Run.id == run_id,
            Run.organisation_id == org_id,
            Run.stored_trigger_type == "webhook",
            Run.alert_provider.is_(None),
            Trigger.organisation_id == org_id,
            Trigger.stored_trigger_type == "webhook",
            Trigger.alert_provider.is_(None),
            TriggerEvent.organisation_id == org_id,
            TriggerEvent.stored_trigger_type == "webhook",
            TriggerEvent.alert_provider.is_(None),
            TriggerEvent.validation_result == "accepted",
        )
        .order_by(
            TriggerEvent.received_at.desc(),
            TriggerEvent.id.desc(),
            WebhookPayload.id.desc(),
        )
        .limit(1)
    )
    return (await session.execute(webhook_statement)).first()


async def _load_run_context(
    *,
    run_id: UUID | None,
    org_id: UUID | None,
    session_factory: Any,
) -> tuple[Any, UUID | None, bool]:
    if run_id is None or org_id is None or session_factory is None:
        return None, None, False
    from farna.db.models.run import Run

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            run_statement = select(
                Run.input_payload,
                Run.owner_team_id,
                Run.trigger_id,
                Run.stored_trigger_type,
                Run.alert_provider,
                Run.id,
                Run.organisation_id,
            ).where(Run.id == run_id, Run.organisation_id == org_id)
            run_row = (await session.execute(run_statement)).first()
            if run_row is None:
                _log.warning("diff_policy.run_context_missing", extra={"run_id": str(run_id)})
                return None, None, True
            owner_team_id, should_probe_webhook = _run_owner_and_webhook_probe(run_row)
            if not should_probe_webhook:
                return None, owner_team_id, False
            try:
                webhook_row = await _load_webhook_anchor_row(session, run_id=run_id, org_id=org_id)
            except Exception as exc:
                _log.warning(
                    "diff_policy.webhook_anchor_read_failed",
                    extra={"run_id": str(run_id), "error_type": type(exc).__name__},
                )
                return None, owner_team_id, False
            if webhook_row is None:
                return None, owner_team_id, False
            observation_payload = _verified_webhook_observation_payload(webhook_row, run_id=run_id)
            return observation_payload, owner_team_id, False
    except Exception as exc:
        _log.warning("diff_policy.run_context_read_failed", extra={"run_id": str(run_id), "error_type": type(exc).__name__})
        return None, None, True


async def resolve_run_diff_policy_changed_set(
    *,
    output: Any,
    run_id: UUID | None,
    org_id: UUID | None,
    session_factory: Any,
) -> DiffPolicyCheckContext | None:
    observation_payload, owner_team_id, skip_evidence = await _load_run_context(
        run_id=run_id,
        org_id=org_id,
        session_factory=session_factory,
    )
    from farna.core.pipeline_engine.decorator import get_connector_hub

    return await build_diff_policy_check_context(
        output=output,
        observation_payload=observation_payload,
        owner_team_id=owner_team_id,
        hub=get_connector_hub(),
        skip_evidence=skip_evidence,
    )
