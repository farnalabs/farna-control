"""Workspace CRUD and the shared workspace access/creation helpers (ADR 077 §1, FAR-3678).

A workspace is the org-visible grouping container in Phase 1. Access uses the
ADR 038 predicate shared with pipelines:

    visibility == 'org' OR is_member_of(owner_team) OR org_role == 'admin'

No grants or membership table exists. Every pipeline belongs to a workspace;
the org's ``Default`` workspace is seeded at migration time and on organisation
creation / boot.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult, apply_updates
from farna.db.models.pipeline import Pipeline
from farna.db.models.team_membership import TeamMembership
from farna.db.models.workspace import Workspace

_log = logging.getLogger(__name__)

DEFAULT_WORKSPACE_NAME = "Default"
DEFAULT_WORKSPACE_DESCRIPTION = "Default workspace"

WORKSPACE_NOT_FOUND_CODE = "workspace_not_found"
WORKSPACE_ACCESS_DENIED_CODE = "workspace_access_denied"
WORKSPACE_REQUIRED_CODE = "workspace_required"


class WorkspaceHasPipelinesError(Exception):
    """Soft-deleting a workspace is refused while live pipelines reference it."""

    def __init__(self, pipeline_count: int) -> None:
        self.pipeline_count = pipeline_count
        super().__init__(f"{pipeline_count} pipeline(s) still reference this workspace")


def _workspace_not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"error": WORKSPACE_NOT_FOUND_CODE, "detail": "Workspace not found"},
    )


def _workspace_access_denied() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error": WORKSPACE_ACCESS_DENIED_CODE, "detail": "Workspace is not open to this caller"},
    )


async def ensure_default_workspace(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    created_by: uuid.UUID | None = None,
) -> Workspace:
    """Return the live org-visible Default workspace, creating it when absent.

    Idempotent under concurrent callers: the insert runs inside a SAVEPOINT and
    a unique-index collision re-reads the winner. The ``uq_workspaces_org_name``
    partial unique index is the database backstop.
    """
    existing = (await session.execute(select(Workspace).where(Workspace.organisation_id == org_id, func.lower(Workspace.name) == DEFAULT_WORKSPACE_NAME.lower(), Workspace.deleted_at.is_(None)).order_by(Workspace.created_at).limit(1))).scalar_one_or_none()
    if existing is not None:
        return existing
    workspace = Workspace(
        id=uuid.uuid4(),
        organisation_id=org_id,
        name=DEFAULT_WORKSPACE_NAME,
        description=DEFAULT_WORKSPACE_DESCRIPTION,
        visibility="org",
        created_by=created_by,
    )
    try:
        if isinstance(session, AsyncSession):
            async with session.begin_nested():
                session.add(workspace)
                await session.flush()
        else:  # lightweight mock sessions in unit tests expose no savepoint
            session.add(workspace)
            await session.flush()
    except IntegrityError:
        winner = (await session.execute(select(Workspace).where(Workspace.organisation_id == org_id, func.lower(Workspace.name) == DEFAULT_WORKSPACE_NAME.lower(), Workspace.deleted_at.is_(None)).order_by(Workspace.created_at).limit(1))).scalar_one_or_none()
        if winner is None:
            raise
        return winner
    return workspace


def new_default_workspace(org_id: uuid.UUID, created_by: uuid.UUID | None = None) -> Workspace:
    """Build an unsaved Default workspace row (used by new-organisation paths)."""
    return Workspace(
        id=uuid.uuid4(),
        organisation_id=org_id,
        name=DEFAULT_WORKSPACE_NAME,
        description=DEFAULT_WORKSPACE_DESCRIPTION,
        visibility="org",
        created_by=created_by,
    )


async def workspace_is_open(
    session: AsyncSession,
    workspace: Workspace,
    *,
    account_id: uuid.UUID,
    org_role: str | None,
) -> bool:
    """ADR 077 §1 access predicate: org-visible, owner-team member, or org admin."""
    if workspace.visibility == "org" or workspace.owner_team_id is None:
        return True
    if org_role == "admin":
        return True
    exists = (
        await session.execute(
            select(TeamMembership.id).where(
                TeamMembership.account_id == account_id,
                TeamMembership.team_id == workspace.owner_team_id,
            )
        )
    ).first()
    return exists is not None


async def get_workspace(session: AsyncSession, workspace_id: uuid.UUID, *, org_id: uuid.UUID) -> Workspace | None:
    result = await session.execute(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.organisation_id == org_id,
            Workspace.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def require_workspace_open(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    org_role: str | None,
) -> Workspace:
    """Resolve a live workspace the caller may open, or raise 404/403."""
    workspace = await get_workspace(session, workspace_id, org_id=org_id)
    if workspace is None:
        raise _workspace_not_found()
    if not await workspace_is_open(session, workspace, account_id=account_id, org_role=org_role):
        raise _workspace_access_denied()
    return workspace


async def list_workspaces(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    org_role: str | None,
    page: int = 1,
    page_size: int = 20,
) -> PageResult[Workspace]:
    """List live workspaces open to the caller (newest names first)."""
    base = select(Workspace).where(Workspace.organisation_id == org_id, Workspace.deleted_at.is_(None))
    count_base = select(func.count()).select_from(Workspace).where(Workspace.organisation_id == org_id, Workspace.deleted_at.is_(None))
    if org_role != "admin":
        member_teams = select(TeamMembership.team_id).where(TeamMembership.account_id == account_id)
        predicate = (Workspace.visibility == "org") | (Workspace.owner_team_id.is_(None)) | (Workspace.owner_team_id.in_(member_teams))
        base = base.where(predicate)
        count_base = count_base.where(predicate)
    total = int((await session.execute(count_base)).scalar_one() or 0)
    offset = (page - 1) * page_size
    items = list((await session.execute(base.order_by(func.lower(Workspace.name), Workspace.id).offset(offset).limit(page_size))).scalars())
    return PageResult(items=items, total=total, page=page, page_size=page_size, has_more=offset + len(items) < total)


async def workspace_name_taken(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    stmt = select(Workspace.id).where(
        Workspace.organisation_id == org_id,
        func.lower(Workspace.name) == name.lower(),
        Workspace.deleted_at.is_(None),
    )
    if exclude_id is not None:
        stmt = stmt.where(Workspace.id != exclude_id)
    return (await session.execute(stmt)).first() is not None


async def create_workspace(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    description: str | None = None,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
    created_by: uuid.UUID | None = None,
) -> Workspace:
    workspace = Workspace(
        id=uuid.uuid4(),
        organisation_id=org_id,
        name=name,
        description=description,
        visibility=visibility,
        owner_team_id=owner_team_id,
        created_by=created_by,
    )
    session.add(workspace)
    await session.flush()
    return workspace


async def update_workspace_loaded(session: AsyncSession, workspace: Workspace, updates: dict[str, Any]) -> Workspace:
    """Apply validated updates to a workspace already resolved under RLS."""
    apply_updates(workspace, updates)
    await session.flush()
    # ``updated_at`` is an onupdate server-side timestamp; flush expires the
    # attribute, so reload it here while the async session is still live.
    await session.refresh(workspace)
    return workspace


async def count_workspace_pipelines(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Count live pipelines that still reference *workspace_id*."""
    result = await session.execute(
        select(func.count())
        .select_from(Pipeline)
        .where(
            Pipeline.workspace_id == workspace_id,
            Pipeline.deleted_at.is_(None),
        )
    )
    return int(result.scalar_one() or 0)


async def soft_delete_workspace(session: AsyncSession, workspace: Workspace) -> None:
    """Refuse while live pipelines reference the workspace; else stamp deleted_at."""
    count = await count_workspace_pipelines(session, workspace.id)
    if count > 0:
        raise WorkspaceHasPipelinesError(count)
    workspace.deleted_at = datetime.now(UTC)
    await session.flush()
    _log.info("workspace.soft_deleted", extra={"workspace_id": str(workspace.id)})
