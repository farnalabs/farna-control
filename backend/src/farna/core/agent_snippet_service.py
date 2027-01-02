"""Business service for snippet library writes, validation and audit events."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.agent_composition import AgentCompositionError, normalise_snippet_version, validate_identifier
from farna.core.audit_logger import append_audit_event
from farna.core.secret_use import SecretUseActor, enforce_snippet_secret_use
from farna.db.crud.agent_errors import AgentNotFoundError, AgentValidationError
from farna.db.crud.snippet import (
    create_snippet,
    create_snippet_version,
    delete_snippet,
    get_snippet,
    update_snippet,
)
from farna.db.crud.snippet_folder import (
    create_snippet_folder,
    delete_snippet_folder,
    get_snippet_folder,
    update_snippet_folder,
)
from farna.db.crud.tag import create_tag, delete_tag, set_snippet_tags
from farna.db.models.snippet import Snippet, SnippetFolder, SnippetVersion, Tag

_SNIPPET_NOT_FOUND = "Snippet not found"


def _validated_slug(slug: str) -> str:
    try:
        return validate_identifier(slug, "snippet slug")
    except AgentCompositionError as exc:
        raise AgentValidationError(str(exc)) from None


def _normalise_version_inputs(
    *,
    kind: str,
    slug: str,
    body: Any,
    config_json: Mapping[str, Any] | None,
) -> tuple[str, str, dict[str, Any]]:
    try:
        normalised_body, digest, normalised_config, _name = normalise_snippet_version(
            kind=kind,
            slug=slug,
            body=body,
            config_json=config_json,
        )
    except AgentCompositionError as exc:
        raise AgentValidationError(str(exc)) from None
    return normalised_body, digest, normalised_config


async def _audit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    event_type: str,
    resource_type: str,
    resource_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        resource_id=resource_id,
        payload_json=payload,
    )


async def _validate_folder(
    session: AsyncSession,
    folder_id: uuid.UUID | None,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
) -> None:
    if folder_id is None:
        return
    folder = await get_snippet_folder(session, folder_id, org_id=org_id)
    if folder is None:
        raise AgentValidationError("Snippet folder does not exist in this organisation")
    if folder.workspace_id != workspace_id:
        raise AgentValidationError("Snippet folder belongs to a different workspace")


async def create_snippet_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID | None,
    name: str,
    slug: str,
    kind: str,
    folder_id: uuid.UUID | None,
    body: Any | None,
    config_json: Mapping[str, Any] | None,
    tags: list[str] | None,
    secret_use_actor: SecretUseActor | None = None,
) -> tuple[Snippet, SnippetVersion | None, list[Tag]]:
    """Create a snippet identity and optionally its first immutable version."""
    validated_slug = _validated_slug(slug)
    await _validate_folder(session, folder_id, org_id=org_id, workspace_id=workspace_id)
    if body is not None:
        await enforce_snippet_secret_use(
            session,
            actor=secret_use_actor,
            body=body,
            operation="snippet.create",
            resource_type="snippet",
        )
    snippet = await create_snippet(
        session,
        org_id=org_id,
        workspace_id=workspace_id,
        name=name,
        slug=validated_slug,
        kind=kind,
        folder_id=folder_id,
    )
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_created",
        resource_type="snippet",
        resource_id=snippet.id,
        payload={"snippet_id": str(snippet.id), "slug": snippet.slug, "kind": snippet.kind, "folder_id": str(folder_id) if folder_id else None},
    )
    version: SnippetVersion | None = None
    if body is not None:
        version = await create_snippet_version_service(
            session,
            org_id=org_id,
            account_id=account_id,
            snippet=snippet,
            body=body,
            config_json=config_json,
            secret_use_actor=secret_use_actor,
        )
    tags_result: list[Tag] = []
    if tags is not None:
        tags_result = await set_snippet_tags_service(
            session,
            org_id=org_id,
            account_id=account_id,
            snippet=snippet,
            names=tags,
        )
    return snippet, version, tags_result


async def create_snippet_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    snippet: Snippet,
    body: Any,
    config_json: Mapping[str, Any] | None,
    secret_use_actor: SecretUseActor | None = None,
) -> SnippetVersion:
    """Validate, normalise and persist the next immutable version of a snippet."""
    normalised_body, digest, normalised_config = _normalise_version_inputs(
        kind=snippet.kind,
        slug=snippet.slug,
        body=body,
        config_json=config_json,
    )
    await enforce_snippet_secret_use(
        session,
        actor=secret_use_actor,
        body=normalised_body,
        operation="snippet.version.create",
        resource_type="snippet_version",
    )
    version = await create_snippet_version(
        session,
        org_id=org_id,
        snippet_id=snippet.id,
        body=normalised_body,
        body_sha256=digest,
        config_json=normalised_config,
        created_by=account_id,
    )
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_version_created",
        resource_type="snippet",
        resource_id=snippet.id,
        payload={
            "snippet_id": str(snippet.id),
            "snippet_version_id": str(version.id),
            "version_no": version.version_no,
            "body_sha256": version.body_sha256,
        },
    )
    return version


async def get_snippet_or_404(session: AsyncSession, snippet_id: uuid.UUID, *, org_id: uuid.UUID) -> Snippet:
    """Load a live snippet or raise the domain not-found error."""
    snippet = await get_snippet(session, snippet_id, org_id=org_id)
    if snippet is None:
        raise AgentNotFoundError(_SNIPPET_NOT_FOUND)
    return snippet


async def update_snippet_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    snippet: Snippet,
    updates: dict[str, Any],
) -> Snippet:
    """Update a snippet's metadata and audit the change."""
    if "folder_id" in updates:
        await _validate_folder(session, updates["folder_id"], org_id=org_id, workspace_id=snippet.workspace_id)
    updated = await update_snippet(session, snippet.id, updates, org_id=org_id)
    if updated is None:
        raise AgentNotFoundError(_SNIPPET_NOT_FOUND)
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_updated",
        resource_type="snippet",
        resource_id=updated.id,
        payload={"snippet_id": str(updated.id), "fields": sorted(updates)},
    )
    return updated


async def delete_snippet_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    snippet: Snippet,
) -> None:
    """Delete a snippet when unreferenced and audit the deletion."""
    deleted = await delete_snippet(session, snippet.id, org_id=org_id)
    if not deleted:
        raise AgentNotFoundError(_SNIPPET_NOT_FOUND)
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_deleted",
        resource_type="snippet",
        resource_id=snippet.id,
        payload={"snippet_id": str(snippet.id), "slug": snippet.slug},
    )


async def set_snippet_tags_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    snippet: Snippet,
    names: list[str],
) -> list[Tag]:
    """Replace a snippet's tags and audit the new set."""
    tags = await set_snippet_tags(session, org_id=org_id, snippet_id=snippet.id, names=names)
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_tags_updated",
        resource_type="snippet",
        resource_id=snippet.id,
        payload={"snippet_id": str(snippet.id), "tags": [tag.name for tag in tags]},
    )
    return tags


async def create_folder_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID | None,
    name: str,
    parent_id: uuid.UUID | None,
) -> SnippetFolder:
    """Create a snippet folder and audit it."""
    folder = await create_snippet_folder(session, org_id=org_id, workspace_id=workspace_id, name=name, parent_id=parent_id)
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_folder_created",
        resource_type="snippet_folder",
        resource_id=folder.id,
        payload={"snippet_folder_id": str(folder.id), "parent_id": str(parent_id) if parent_id else None},
    )
    return folder


async def update_folder_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    folder_id: uuid.UUID,
    updates: dict[str, Any],
) -> SnippetFolder:
    """Update a snippet folder and audit the change."""
    folder = await update_snippet_folder(session, folder_id, updates, org_id=org_id)
    if folder is None:
        raise AgentNotFoundError("Snippet folder not found")
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_folder_updated",
        resource_type="snippet_folder",
        resource_id=folder.id,
        payload={"snippet_folder_id": str(folder.id), "fields": sorted(updates)},
    )
    return folder


async def delete_folder_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    folder_id: uuid.UUID,
) -> None:
    """Delete an unreferenced snippet folder and audit it."""
    deleted = await delete_snippet_folder(session, folder_id, org_id=org_id)
    if not deleted:
        raise AgentNotFoundError("Snippet folder not found")
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_folder_deleted",
        resource_type="snippet_folder",
        resource_id=folder_id,
        payload={"snippet_folder_id": str(folder_id)},
    )


async def create_tag_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    name: str,
) -> Tag:
    """Create a tag and audit it."""
    tag = await create_tag(session, org_id=org_id, name=name)
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_tag_created",
        resource_type="tag",
        resource_id=tag.id,
        payload={"tag_id": str(tag.id), "name": tag.name},
    )
    return tag


async def delete_tag_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    tag_id: uuid.UUID,
) -> None:
    """Delete a tag and audit it."""
    deleted = await delete_tag(session, tag_id, org_id=org_id)
    if not deleted:
        raise AgentNotFoundError("Tag not found")
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="snippet_tag_deleted",
        resource_type="tag",
        resource_id=tag_id,
        payload={"tag_id": str(tag_id)},
    )
