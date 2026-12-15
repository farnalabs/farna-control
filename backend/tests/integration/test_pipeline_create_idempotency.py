"""FAR-3291: pipeline-create idempotency keys - real Postgres constraint checks.

The unit route tests prove the replay/race orchestration against a mocked
session. This module proves the database half against the migrated testcontainers
schema:

* the partial unique index ``uq_pipelines_idempotency`` rejects a second
  pipeline with the same ``(organisation_id, idempotency_key)`` pair;
* NULL keys are excluded from that index, so callers that send no
  ``Idempotency-Key`` can still create many pipelines;
* ``get_pipeline_by_idempotency_key`` finds the stored row (scoped to the
  organisation), and ``clear_pipeline_idempotency_key`` releases it for reuse;
* the TTL predicate treats a fresh row as live and a backdated row as expired.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.pipeline import (
    PIPELINE_CREATE_IDEMPOTENCY_TTL,
    clear_pipeline_idempotency_key,
    create_pipeline,
    get_pipeline_by_idempotency_key,
    pipeline_idempotency_entry_expired,
)

pytestmark = pytest.mark.integration


async def test_partial_unique_index_rejects_duplicate_key_in_same_org(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"Dup A {key}",
        account_id=test_user,
        idempotency_key=key,
    )

    with pytest.raises(IntegrityError):
        async with rls_session.begin_nested():
            await create_pipeline(
                rls_session,
                org_id=test_org,
                name=f"Dup B {key}",
                account_id=test_user,
                idempotency_key=key,
            )


async def test_null_idempotency_keys_are_excluded_from_partial_index(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    first = await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"No Key A {uuid.uuid4().hex}",
        account_id=test_user,
        idempotency_key=None,
    )
    second = await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"No Key B {uuid.uuid4().hex}",
        account_id=test_user,
        idempotency_key=None,
    )

    assert first.idempotency_key is None
    assert second.idempotency_key is None
    assert first.id != second.id


async def test_lookup_and_clear_idempotency_key(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    created = await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"Keyed {key}",
        account_id=test_user,
        idempotency_key=key,
    )

    found = await get_pipeline_by_idempotency_key(
        rls_session,
        org_id=test_org,
        idempotency_key=key,
    )
    assert found is not None
    assert found.id == created.id
    assert not pipeline_idempotency_entry_expired(found)
    assert (
        await get_pipeline_by_idempotency_key(
            rls_session,
            org_id=uuid.uuid4(),
            idempotency_key=key,
        )
        is None
    )

    await clear_pipeline_idempotency_key(rls_session, found)
    assert (
        await get_pipeline_by_idempotency_key(
            rls_session,
            org_id=test_org,
            idempotency_key=key,
        )
        is None
    )

    replacement = await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"Replacement {key}",
        account_id=test_user,
        idempotency_key=key,
    )
    assert replacement.id != created.id
    assert replacement.idempotency_key == key


async def test_expired_entry_is_not_replayed(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    created = await create_pipeline(
        rls_session,
        org_id=test_org,
        name=f"Expired {key}",
        account_id=test_user,
        idempotency_key=key,
    )
    await rls_session.refresh(created)
    created.created_at = datetime.now(UTC) - PIPELINE_CREATE_IDEMPOTENCY_TTL - timedelta(seconds=1)

    assert pipeline_idempotency_entry_expired(created)
