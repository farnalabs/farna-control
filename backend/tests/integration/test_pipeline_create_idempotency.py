"""FAR-3291: pipeline-create idempotency keys - real Postgres endpoint tests.

The unit route tests prove the orchestration against a mocked session. This
module proves the real end-to-end contract against the migrated testcontainers
schema and the real FastAPI routes:

* two ``POST /api/v1/pipelines`` with the same ``Idempotency-Key`` return the
  same pipeline id and create only ONE row;
* two different keys create two pipelines;
* an entry older than the 24h TTL does not replay - the old key is cleared and
  the new create succeeds;
* soft-deleting the keyed pipeline releases the key so a retry with the same
  key and name succeeds (no permanent 409);
* the same key in a second organisation is independent (lookup is org-scoped).

The primitive tests at the bottom pin the database half directly: the partial
unique index ``uq_pipelines_idempotency`` rejects a duplicate live keyed row,
NULL keys are excluded from it, and the lookup/TTL helpers behave as documented.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.auth.jwt import create_access_token
from farna.db.crud.pipeline import (
    PIPELINE_CREATE_IDEMPOTENCY_TTL,
    clear_pipeline_idempotency_key,
    create_pipeline,
    get_pipeline_by_idempotency_key,
    pipeline_idempotency_entry_expired,
)
from tests.integration._workspace import default_workspace_id

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def workspace_id(db_engine: AsyncEngine, test_org: uuid.UUID) -> uuid.UUID:
    """Explicit Default workspace for direct CRUD pipeline creation in tests."""
    return await default_workspace_id(db_engine, test_org)


_VALID_32 = "a" * 32


def _auth_headers(org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> dict[str, str]:
    token = create_access_token(
        subject=f"user-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        client_kind="browser",
    )
    return {"Authorization": f"Bearer {token}"}


async def _seed_org_and_admin(db_engine: AsyncEngine, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": label, "slug": f"{label}-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"{label}-{account_id.hex[:12]}@example.com", "name": label},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return org_id, account_id


async def _cleanup_pipelines(db_engine: AsyncEngine, *pipeline_ids: uuid.UUID) -> None:
    if not pipeline_ids:
        return
    async with db_engine.begin() as conn:
        for pipeline_id in pipeline_ids:
            await conn.execute(
                text("DELETE FROM pipeline_snapshots WHERE pipeline_id = :pid"),
                {"pid": str(pipeline_id)},
            )
            await conn.execute(
                text("DELETE FROM runs WHERE pipeline_id = :pid"),
                {"pid": str(pipeline_id)},
            )
            await conn.execute(
                text("DELETE FROM pipeline_edges WHERE pipeline_id = :pid"),
                {"pid": str(pipeline_id)},
            )
            await conn.execute(
                text("DELETE FROM pipelines WHERE id = :pid"),
                {"pid": str(pipeline_id)},
            )


async def _count_live_pipelines_named(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    name: str,
) -> int:
    async with db_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT count(*) FROM pipelines WHERE organisation_id = :oid AND name = :name AND deleted_at IS NULL"),
            {"oid": str(org_id), "name": name},
        )
        return int(result.scalar_one())


async def _pipeline_key_row(
    db_engine: AsyncEngine,
    pipeline_id: uuid.UUID,
) -> tuple[str | None, datetime | None]:
    async with db_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT idempotency_key, deleted_at FROM pipelines WHERE id = :pid"),
            {"pid": str(pipeline_id)},
        )
        row = result.one()
        return row[0], row[1]


# ---------------------------------------------------------------------------
# Endpoint-level acceptance tests (real Postgres + real routes)
# ---------------------------------------------------------------------------


async def test_endpoint_same_key_replays_and_creates_one_row(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    name = f"idem-same-{uuid.uuid4().hex[:8]}"
    key = f"key-{uuid.uuid4().hex}"
    headers = {**_auth_headers(test_org, test_user), "Idempotency-Key": key}
    cleanup: list[uuid.UUID] = []
    try:
        first = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name},
            headers=headers,
        )
        assert first.status_code == 201, first.text
        first_id = uuid.UUID(first.json()["id"])
        cleanup.append(first_id)

        second = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name},
            headers=headers,
        )
        assert second.status_code == 201, second.text
        assert second.json()["id"] == str(first_id)
        assert await _count_live_pipelines_named(db_engine, test_org, name) == 1
        stored_key, _deleted_at = await _pipeline_key_row(db_engine, first_id)
        assert stored_key == key
    finally:
        await _cleanup_pipelines(db_engine, *cleanup)


async def test_endpoint_different_keys_create_two_pipelines(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    name_a = f"idem-a-{uuid.uuid4().hex[:8]}"
    name_b = f"idem-b-{uuid.uuid4().hex[:8]}"
    auth = _auth_headers(test_org, test_user)
    cleanup: list[uuid.UUID] = []
    try:
        first = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name_a},
            headers={**auth, "Idempotency-Key": f"key-a-{uuid.uuid4().hex}"},
        )
        assert first.status_code == 201, first.text
        first_id = uuid.UUID(first.json()["id"])
        cleanup.append(first_id)

        second = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name_b},
            headers={**auth, "Idempotency-Key": f"key-b-{uuid.uuid4().hex}"},
        )
        assert second.status_code == 201, second.text
        second_id = uuid.UUID(second.json()["id"])
        cleanup.append(second_id)

        assert first_id != second_id
        assert await _count_live_pipelines_named(db_engine, test_org, name_a) == 1
        assert await _count_live_pipelines_named(db_engine, test_org, name_b) == 1
    finally:
        await _cleanup_pipelines(db_engine, *cleanup)


async def test_endpoint_expired_entry_does_not_replay_and_releases_key(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    key = f"key-{uuid.uuid4().hex}"
    name_a = f"idem-expired-a-{uuid.uuid4().hex[:8]}"
    name_b = f"idem-expired-b-{uuid.uuid4().hex[:8]}"
    headers = {**_auth_headers(test_org, test_user), "Idempotency-Key": key}
    cleanup: list[uuid.UUID] = []
    try:
        first = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name_a},
            headers=headers,
        )
        assert first.status_code == 201, first.text
        first_id = uuid.UUID(first.json()["id"])
        cleanup.append(first_id)

        backdated = datetime.now(UTC) - PIPELINE_CREATE_IDEMPOTENCY_TTL - timedelta(seconds=5)
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE pipelines SET created_at = :old WHERE id = :pid"),
                {"old": backdated, "pid": str(first_id)},
            )

        second = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name_b},
            headers=headers,
        )
        assert second.status_code == 201, second.text
        second_id = uuid.UUID(second.json()["id"])
        cleanup.append(second_id)

        assert second_id != first_id
        old_key, _old_deleted = await _pipeline_key_row(db_engine, first_id)
        assert old_key is None
        new_key, _new_deleted = await _pipeline_key_row(db_engine, second_id)
        assert new_key == key
    finally:
        await _cleanup_pipelines(db_engine, *cleanup)


async def test_endpoint_soft_delete_then_replay_with_same_key_succeeds(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    key = f"key-{uuid.uuid4().hex}"
    name = f"idem-delete-{uuid.uuid4().hex[:8]}"
    auth = _auth_headers(test_org, test_user)
    headers = {**auth, "Idempotency-Key": key}
    cleanup: list[uuid.UUID] = []
    try:
        first = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name},
            headers=headers,
        )
        assert first.status_code == 201, first.text
        first_id = uuid.UUID(first.json()["id"])
        cleanup.append(first_id)

        deleted = await integration_client.delete(
            f"/api/v1/pipelines/{first_id}",
            headers=auth,
        )
        assert deleted.status_code == 204, deleted.text
        old_key, old_deleted_at = await _pipeline_key_row(db_engine, first_id)
        assert old_key is None
        assert old_deleted_at is not None

        second = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name},
            headers=headers,
        )
        assert second.status_code == 201, second.text
        second_id = uuid.UUID(second.json()["id"])
        cleanup.append(second_id)

        assert second_id != first_id
        assert await _count_live_pipelines_named(db_engine, test_org, name) == 1
    finally:
        await _cleanup_pipelines(db_engine, *cleanup)


async def test_endpoint_same_key_in_second_org_is_independent(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    org_b, user_b = await _seed_org_and_admin(db_engine, "idem-org-b")
    key = f"key-{uuid.uuid4().hex}"
    name_a = f"idem-org-a-{uuid.uuid4().hex[:8]}"
    name_b = f"idem-org-b-{uuid.uuid4().hex[:8]}"
    headers_a = {**_auth_headers(test_org, test_user), "Idempotency-Key": key}
    headers_b = {**_auth_headers(org_b, user_b), "Idempotency-Key": key}
    cleanup: list[uuid.UUID] = []
    try:
        resp_a = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, test_org)), "name": name_a},
            headers=headers_a,
        )
        assert resp_a.status_code == 201, resp_a.text
        id_a = uuid.UUID(resp_a.json()["id"])
        cleanup.append(id_a)

        resp_b = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, org_b)), "name": name_b},
            headers=headers_b,
        )
        assert resp_b.status_code == 201, resp_b.text
        id_b = uuid.UUID(resp_b.json()["id"])
        cleanup.append(id_b)

        assert id_a != id_b
        replay_b = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, org_b)), "name": name_b},
            headers=headers_b,
        )
        assert replay_b.status_code == 201, replay_b.text
        assert replay_b.json()["id"] == str(id_b)
    finally:
        await _cleanup_pipelines(db_engine, *cleanup)


# ---------------------------------------------------------------------------
# Primitive constraint / helper tests
# ---------------------------------------------------------------------------


async def test_partial_unique_index_rejects_duplicate_key_in_same_org(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    workspace_id: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    await create_pipeline(
        rls_session,
        org_id=test_org,
        workspace_id=workspace_id,
        name=f"Dup A {key}",
        account_id=test_user,
        idempotency_key=key,
    )

    with pytest.raises(IntegrityError):
        async with rls_session.begin_nested():
            await create_pipeline(
                rls_session,
                org_id=test_org,
                workspace_id=workspace_id,
                name=f"Dup B {key}",
                account_id=test_user,
                idempotency_key=key,
            )


async def test_null_idempotency_keys_are_excluded_from_partial_index(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    workspace_id: uuid.UUID,
) -> None:
    first = await create_pipeline(
        rls_session,
        org_id=test_org,
        workspace_id=workspace_id,
        name=f"No Key A {uuid.uuid4().hex}",
        account_id=test_user,
        idempotency_key=None,
    )
    second = await create_pipeline(
        rls_session,
        org_id=test_org,
        workspace_id=workspace_id,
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
    workspace_id: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    created = await create_pipeline(
        rls_session,
        org_id=test_org,
        workspace_id=workspace_id,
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
        workspace_id=workspace_id,
        name=f"Replacement {key}",
        account_id=test_user,
        idempotency_key=key,
    )
    assert replacement.id != created.id
    assert replacement.idempotency_key == key


async def test_expired_predicate_flags_backdated_row(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    workspace_id: uuid.UUID,
) -> None:
    key = f"idem-{uuid.uuid4().hex}"
    created = await create_pipeline(
        rls_session,
        org_id=test_org,
        workspace_id=workspace_id,
        name=f"Expired {key}",
        account_id=test_user,
        idempotency_key=key,
    )
    await rls_session.refresh(created)
    created.created_at = datetime.now(UTC) - PIPELINE_CREATE_IDEMPOTENCY_TTL - timedelta(seconds=1)

    assert pipeline_idempotency_entry_expired(created)
