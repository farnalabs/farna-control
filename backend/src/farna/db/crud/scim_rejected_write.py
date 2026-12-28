"""CRUD for rejected SCIM writes.

Every function runs inside the caller's transaction with the organisation RLS
context already set, and also filters on ``organisation_id``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.scim_rejected_write import ScimRejectedWrite
from farna.db.models.team import Team

#: Surface-wide refusals: one row each per organisation, outside the row cap.
SURFACE_RESOURCE_TYPE: Final[str] = "Directory"
SURFACE_METHOD: Final[str] = "ANY"
THROTTLED_KEY: Final[str] = "throttled"
REFUSED_KEY: Final[str] = "refused"
UNIDENTIFIED_PREFIX: Final[str] = "unidentified:"
#: Distinct open-or-recent rows kept per organisation before further new
#: targets are folded into one overflow row per resource type and method.
MAX_ROWS_PER_ORG: Final[int] = 500
#: Acknowledged rows are purged this long after acknowledgement. Unacknowledged
#: rows never expire: nobody has checked them yet.
ACKNOWLEDGED_RETENTION: Final[timedelta] = timedelta(days=90)
OVERFLOW_KEY: Final[str] = "overflow"
OVERFLOW_DETAIL: Final[str] = "Too many different rejected changes to list one by one. Check all memberships against your identity provider."


@dataclass(frozen=True, slots=True)
class RejectedWrite:
    """What is known about one rejected SCIM write."""

    resource_type: str
    resource_key: str
    resource_id: uuid.UUID | None
    user_name: str | None
    external_id: str | None
    display_name: str | None
    method: str
    status_code: int
    scim_type: str | None
    detail: str


async def _find(session: AsyncSession, org_id: uuid.UUID, write: RejectedWrite) -> ScimRejectedWrite | None:
    result = await session.execute(
        select(ScimRejectedWrite).where(
            ScimRejectedWrite.organisation_id == org_id,
            ScimRejectedWrite.resource_type == write.resource_type,
            ScimRejectedWrite.resource_key == write.resource_key,
            ScimRejectedWrite.method == write.method,
        )
    )
    return result.scalar_one_or_none()


async def _has_room(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Whether a new row fits, evicting the oldest acknowledged row if needed."""
    count = await session.scalar(select(func.count()).select_from(ScimRejectedWrite).where(ScimRejectedWrite.organisation_id == org_id, ScimRejectedWrite.resource_type != SURFACE_RESOURCE_TYPE))
    if (count or 0) < MAX_ROWS_PER_ORG:
        return True
    oldest = await session.scalar(select(ScimRejectedWrite.id).where(ScimRejectedWrite.organisation_id == org_id, ScimRejectedWrite.acknowledged_at.is_not(None)).order_by(ScimRejectedWrite.acknowledged_at).limit(1))
    if oldest is None:
        return False
    await session.execute(delete(ScimRejectedWrite).where(ScimRejectedWrite.id == oldest))
    return True


def _overflow(write: RejectedWrite) -> RejectedWrite:
    return RejectedWrite(
        resource_type=write.resource_type,
        resource_key=OVERFLOW_KEY,
        resource_id=None,
        user_name=None,
        external_id=None,
        display_name=None,
        method=write.method,
        status_code=write.status_code,
        scim_type=write.scim_type,
        detail=OVERFLOW_DETAIL,
    )


def kind_of(resource_key: str) -> str:
    """What a row stands for: one resource, or a group of rejections."""
    if resource_key in (OVERFLOW_KEY, THROTTLED_KEY, REFUSED_KEY):
        return resource_key
    return "unidentified" if resource_key.startswith(UNIDENTIFIED_PREFIX) else "resource"


async def purge_expired(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Delete acknowledged rows, and the personal data in them, past retention."""
    await session.execute(
        delete(ScimRejectedWrite).where(
            ScimRejectedWrite.organisation_id == org_id,
            ScimRejectedWrite.acknowledged_at < datetime.now(UTC) - ACKNOWLEDGED_RETENTION,
        )
    )


async def record_rejected_write(session: AsyncSession, org_id: uuid.UUID, write: RejectedWrite) -> bool:
    """Insert or coalesce one rejected write.

    Returns ``True`` only when the organisation had no open warning before this
    write, so administrators are notified once while warnings are open rather
    than once per resource or per provider retry.
    """
    now = datetime.now(UTC)
    if session.get_bind().dialect.name == "postgresql":
        # Serialise writers per organisation until commit, so concurrent first
        # failures cannot each notify, and the row cap holds.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"scim_rejected_writes:{org_id}"})
    await purge_expired(session, org_id)
    open_before = await session.scalar(select(ScimRejectedWrite.id).where(ScimRejectedWrite.organisation_id == org_id, ScimRejectedWrite.acknowledged_at.is_(None)).limit(1))
    if write.resource_type != SURFACE_RESOURCE_TYPE and await _find(session, org_id, write) is None and not await _has_room(session, org_id):
        write = _overflow(write)

    table = ScimRejectedWrite.__table__
    insert: Any = postgresql.insert if session.get_bind().dialect.name == "postgresql" else sqlite.insert
    statement = insert(table).values(
        id=uuid.uuid4(),
        organisation_id=org_id,
        resource_type=write.resource_type,
        resource_key=write.resource_key,
        resource_id=write.resource_id,
        user_name=write.user_name,
        external_id=write.external_id,
        display_name=write.display_name,
        method=write.method,
        status_code=write.status_code,
        scim_type=write.scim_type,
        detail=write.detail,
        failure_count=1,
        revision=1,
        first_failed_at=now,
        last_failed_at=now,
    )
    reopened = table.c.acknowledged_at.is_not(None)
    excluded = statement.excluded
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["organisation_id", "resource_type", "resource_key", "method"],
            set_={
                "status_code": excluded.status_code,
                "scim_type": excluded.scim_type,
                "detail": excluded.detail,
                "user_name": func.coalesce(excluded.user_name, table.c.user_name),
                "external_id": func.coalesce(excluded.external_id, table.c.external_id),
                "display_name": func.coalesce(excluded.display_name, table.c.display_name),
                "failure_count": case((reopened, 1), else_=table.c.failure_count + 1),
                "first_failed_at": case((reopened, excluded.first_failed_at), else_=table.c.first_failed_at),
                "last_failed_at": excluded.last_failed_at,
                "revision": table.c.revision + 1,
                "acknowledged_at": None,
                "acknowledged_by": None,
                "updated_at": now,
            },
        )
    )
    return open_before is None


async def list_rejected_writes(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    include_acknowledged: bool,
    limit: int,
    offset: int,
) -> tuple[list[ScimRejectedWrite], int, int]:
    """Return ``(page, total matching the view, total unacknowledged)``, newest first."""
    in_org = ScimRejectedWrite.organisation_id == org_id
    unacknowledged = ScimRejectedWrite.acknowledged_at.is_(None)
    filters = [in_org] if include_acknowledged else [in_org, unacknowledged]
    total = await session.scalar(select(func.count()).select_from(ScimRejectedWrite).where(*filters))
    open_count = await session.scalar(select(func.count()).select_from(ScimRejectedWrite).where(in_org, unacknowledged))
    result = await session.execute(select(ScimRejectedWrite).where(*filters).order_by(ScimRejectedWrite.last_failed_at.desc(), ScimRejectedWrite.id).limit(limit).offset(offset))
    return list(result.scalars().all()), int(total or 0), int(open_count or 0)


async def count_acknowledged(session: AsyncSession, org_id: uuid.UUID) -> int:
    count = await session.scalar(select(func.count()).select_from(ScimRejectedWrite).where(ScimRejectedWrite.organisation_id == org_id, ScimRejectedWrite.acknowledged_at.is_not(None)))
    return int(count or 0)


async def resolve_resource_names(session: AsyncSession, org_id: uuid.UUID, rows: Sequence[ScimRejectedWrite]) -> dict[uuid.UUID, str]:
    """Current names of the targeted users and teams that exist in this organisation."""
    user_ids = {row.resource_id for row in rows if row.resource_type == "User" and row.resource_id is not None}
    group_ids = {row.resource_id for row in rows if row.resource_type == "Group" and row.resource_id is not None}
    names: dict[uuid.UUID, str] = {}
    if user_ids:
        users = await session.execute(select(Account.id, Account.email).join(OrgMembership, OrgMembership.account_id == Account.id).where(OrgMembership.organisation_id == org_id, Account.id.in_(user_ids)))
        names.update({user.id: user.email for user in users if user.email})
    if group_ids:
        teams = await session.execute(select(Team.id, Team.name).where(Team.organisation_id == org_id, Team.id.in_(group_ids)))
        names.update({team.id: team.name for team in teams})
    return names


async def acknowledge_rejected_write(
    session: AsyncSession,
    org_id: uuid.UUID,
    write_id: uuid.UUID,
    *,
    revision: int,
    account_id: uuid.UUID,
) -> ScimRejectedWrite | None:
    """Acknowledge the row the administrator saw.

    Returns ``None`` when no unacknowledged row matches both the id and the
    revision; the caller then tells "gone" from "changed since you looked".
    """
    result = await session.execute(
        update(ScimRejectedWrite)
        .where(
            ScimRejectedWrite.organisation_id == org_id,
            ScimRejectedWrite.id == write_id,
            ScimRejectedWrite.revision == revision,
            ScimRejectedWrite.acknowledged_at.is_(None),
        )
        .values(acknowledged_at=datetime.now(UTC), acknowledged_by=account_id)
        .returning(ScimRejectedWrite)
    )
    return result.scalar_one_or_none()


async def rejected_write_exists(session: AsyncSession, org_id: uuid.UUID, write_id: uuid.UUID) -> bool:
    found = await session.scalar(select(ScimRejectedWrite.id).where(ScimRejectedWrite.organisation_id == org_id, ScimRejectedWrite.id == write_id))
    return found is not None
