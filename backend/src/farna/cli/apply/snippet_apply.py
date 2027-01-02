"""Snippet entity planning and execution for ``farna-control apply``.

Snippets are applied additively by slug: missing identities, versions, and
managed metadata (name, folder, tags) converge; immutable versions with the
same number and a different canonical content digest block the entity instead
of overwriting. No snippet, version, folder, or tag is ever deleted or pruned.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from farna.cli.apply.executor import (
    ApplyHttpError,
    _find,
    _record_entity_failure,
    resolve_entity_workspace_id,
    resolve_workspace_declaration,
)
from farna.cli.apply.models import ApplyEntityResolutionError, SnippetEntity
from farna.cli.apply.plan import KIND_SNIPPET, canonical_hash

if TYPE_CHECKING:
    from farna.cli.apply.executor import ApplyExecutor
    from farna.cli.apply.models import EntitySet


def snippet_version_digest(view: dict[str, Any]) -> str:
    """Canonical digest over one snippet version's normalised content."""
    return canonical_hash({"body": view["body"], "config_json": view["config_json"]})


def _resolve_folder_id(entity: SnippetEntity, current_entities: dict[str, Any]) -> tuple[str | None, str | None]:
    if not entity.manages_folder or entity.folder is None:
        return None, None
    folder_error = current_entities.get("snippet_folders_error")
    if folder_error:
        return None, f"cannot resolve snippet folder {entity.folder!r}: {folder_error}"
    try:
        workspace_id = resolve_workspace_declaration(entity.workspace, current_entities)
    except ApplyEntityResolutionError as exc:
        return None, f"cannot resolve snippet workspace: {exc}"
    folders: dict[str, list[dict[str, Any]]] = current_entities.get("snippet_folders") or {}
    entries = folders.get(entity.folder.lower()) or []
    matches = [str(entry["id"]) for entry in entries if entry.get("workspace_id") == workspace_id]
    if not matches:
        return None, f"snippet folder {entity.folder!r} not found in this workspace (apply never auto-creates snippet folders)"
    if len(matches) > 1:
        return None, f"snippet folder {entity.folder!r} is ambiguous ({len(matches)} matches)"
    return matches[0], None


def _snippet_block_reason(entity: SnippetEntity, current: dict[str, Any] | None) -> str | None:
    live_versions: dict[int, dict[str, Any]] = {} if current is None else current.get("versions") or {}
    if current is not None and current.get("kind") != entity.kind:
        return f"snippet {entity.slug!r} exists with kind {current.get('kind')!r}; snippet kind is immutable via apply"
    for declared in entity.versions:
        live = live_versions.get(declared.version)
        if live is None:
            continue
        if snippet_version_digest(declared.managed_view()) != snippet_version_digest(live["view"]):
            return f"snippet version {declared.version} exists with different content - snippet versions are immutable via apply"
    live_max = max(live_versions, default=0)
    missing = sorted(declared.version for declared in entity.versions if declared.version not in live_versions)
    expected = list(range(live_max + 1, live_max + 1 + len(missing)))
    if missing != expected:
        return f"snippet versions must be contiguous from {live_max + 1}; missing declared versions are {missing}"
    return None


def build_desired_views(
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    desired: dict[str, list[tuple[str, dict[str, Any]]]],
    blocked: list[tuple[str, str, str]],
    blocked_keys: set[tuple[str, str]],
) -> tuple[dict[str, list[tuple[str, dict[str, Any]]]], list[tuple[str, str, str]]]:
    """Plan-phase resolution for snippet entities."""
    current_snippets: dict[str, dict[str, Any]] = current_entities.get(KIND_SNIPPET) or {}
    for entity in entity_set.snippets:
        if (KIND_SNIPPET, entity.slug) in blocked_keys:
            continue
        folder_id, folder_reason = _resolve_folder_id(entity, current_entities)
        if folder_reason is not None:
            blocked.append((KIND_SNIPPET, entity.slug, folder_reason))
            continue
        current = current_snippets.get(entity.slug)
        reason = _snippet_block_reason(entity, current)
        if reason is not None:
            blocked.append((KIND_SNIPPET, entity.slug, reason))
            continue
        desired[KIND_SNIPPET].append((entity.slug, entity.managed_view(folder_id=folder_id, include_folder=entity.manages_folder)))
    return desired, blocked


def snippet_version_record(response: dict[str, Any]) -> dict[str, Any]:
    version_no = int(response["version_no"])
    body = str(response["body"])
    config_json = dict(response.get("config_json") or {})
    return {
        "id": str(response["id"]),
        "version_no": version_no,
        "body": body,
        "body_sha256": str(response.get("body_sha256") or ""),
        "config_json": config_json,
        "view": {"version": version_no, "body": body, "config_json": config_json},
    }


def _apply_one_snippet(  # NOSONAR S3776 - one snippet apply step over create, update and version arms
    executor: ApplyExecutor,
    entity: SnippetEntity,
    status: str,
    current_entities: dict[str, Any],
) -> str:
    folder_id, reason = _resolve_folder_id(entity, current_entities)
    if reason is not None:
        raise ValueError(reason)
    snippets: dict[str, dict[str, Any]] = current_entities.setdefault(KIND_SNIPPET, {})
    if status == "created":
        response = executor._post(
            "/snippets",
            {
                "name": entity.name,
                "slug": entity.slug,
                "kind": entity.kind,
                "workspace_id": resolve_entity_workspace_id(entity, current_entities),
                "folder_id": folder_id,
                "tags": entity.tags,
            },
        )
        snippet_id = str(response["id"])
        record: dict[str, Any] = {
            "id": snippet_id,
            "slug": entity.slug,
            "name": response.get("name", entity.name),
            "kind": response.get("kind", entity.kind),
            "folder_id": response.get("folder_id", folder_id),
            "tags": list(response.get("tags") or entity.tags),
            "versions": {},
        }
        snippets[entity.slug] = record
    else:
        current = snippets.get(entity.slug)
        if current is None:
            msg = f"snippet {entity.slug!r} is missing from the fetched state"
            raise KeyError(msg)
        snippet_id = str(current["id"])
        patch_payload: dict[str, Any] = {}
        if current.get("name") != entity.name:
            patch_payload["name"] = entity.name
        if entity.manages_folder and current.get("folder_id") != folder_id:
            patch_payload["folder_id"] = folder_id
        if patch_payload:
            response = executor._patch(f"/snippets/{snippet_id}", patch_payload)
            current["name"] = response.get("name", entity.name)
            current["folder_id"] = response.get("folder_id", folder_id)
        live_tags = list(current.get("tags") or [])
        live_by_lower = {str(tag).lower(): str(tag) for tag in live_tags}
        missing_tags = [tag for tag in entity.tags if tag.lower() not in live_by_lower]
        if missing_tags:
            merged_tags = [*live_tags, *missing_tags]
            tags_response = executor._put(f"/snippets/{snippet_id}/tags", {"tags": merged_tags})
            current["tags"] = list(tags_response.get("tags") or merged_tags)
        record = current
    for version in sorted(entity.versions, key=lambda item: item.version):
        if version.version in record["versions"]:
            continue
        response = executor._post(
            f"/snippets/{snippet_id}/versions",
            {"body": version.body, "config_json": version.config_json},
        )
        created = snippet_version_record(response)
        if created["version_no"] != version.version:
            msg = f"snippet version allocation mismatch: declared {version.version}, server allocated {created['version_no']}"
            raise ValueError(msg)
        record["versions"][created["version_no"]] = created
    return snippet_id


def apply_snippets(
    executor: ApplyExecutor,
    entities: dict[str, list[tuple[str, Any]]],
    current_entities: dict[str, Any],
    report: dict[str, list[dict[str, Any]]],
) -> None:
    """Create/update snippets per the plan report, isolating failures per entity."""
    for status in ("created", "updated"):
        for entry in tuple(report[status]):
            if entry["kind"] != KIND_SNIPPET:
                continue
            entity: SnippetEntity | None = None
            try:
                entity = _find(entities[KIND_SNIPPET], entry["name"])
                assert isinstance(entity, SnippetEntity)
                _apply_one_snippet(executor, entity, status, current_entities)
            except (ApplyHttpError, httpx.HTTPError, KeyError, ValueError) as exc:
                _record_entity_failure(
                    report,
                    status,
                    entry,
                    kind=KIND_SNIPPET,
                    displayed_name=entity.slug if entity is not None else entry["name"],
                    exc=exc,
                    entity_label="snippet",
                )


__all__ = ["apply_snippets", "build_desired_views", "snippet_version_digest", "snippet_version_record"]
