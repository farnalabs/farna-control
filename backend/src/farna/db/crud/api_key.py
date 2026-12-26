"""API-key CRUD helpers used by identity-lifecycle callers.

The API-key service (``farna.auth.api_key``) owns key lifecycle semantics, but
SCIM deprovisioning lives in the DB CRUD layer and must revoke the affected
keys atomically in the same transaction as the membership tombstone. This
leaf module keeps that write in the DB layer without importing the auth
service (no db -> auth edge) while sharing the single revocation-reason
vocabulary from ``farna.db.models.api_key``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.api_key import REVOCATION_REASON_ACCOUNT_DECOMMISSIONED, OrgApiKey

_log = logging.getLogger(__name__)


async def revoke_keys_for_deprovisioned_identity(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    """Revoke every live key owned by *account_id* in *org_id* for deprovisioning.

    Used by the identity-provider (SCIM) deprovisioning seam so a person's or
    agent's live keys die in the same transaction as the membership tombstone,
    with the explicit ``account_decommissioned`` reason recorded as provenance.
    Idempotent: already-revoked keys are untouched and a second call returns 0.

    Returns the number of rows revoked.
    """
    revoked_at = now or datetime.now(UTC)
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            update(OrgApiKey)
            .where(
                OrgApiKey.organisation_id == org_id,
                OrgApiKey.account_id == account_id,
                OrgApiKey.revoked_at.is_(None),
            )
            .values(
                revoked_at=revoked_at,
                revocation_reason=REVOCATION_REASON_ACCOUNT_DECOMMISSIONED,
            )
            .execution_options(synchronize_session="fetch")
        ),
    )
    revoked = result.rowcount or 0
    if revoked:
        _log.info(
            "api_key.deprovisioning_revoked",
            extra={"org_id": str(org_id), "account_id": str(account_id), "revoked": revoked},
        )
    return revoked
