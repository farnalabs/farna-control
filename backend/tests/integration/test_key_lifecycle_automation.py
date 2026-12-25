"""KEYS-05 integration proof: scheduled rotation, expiry notice, deprovisioning.

Runs against real Postgres (migrations + RLS + the SCIM SECURITY DEFINER):

* a key whose scheduled rotation is due is rotated (old key stops validating,
  replacement validates, old key records ``key_rotation``);
* a live key inside the expiry-notice window gets exactly one in-app notice;
* identity-provider deprovisioning (SCIM deactivation) revokes the person's
  live keys with ``account_decommissioned``;
* the orphaned-key report reconciles active key owners against active
  identities, excludes the actively-owned key (negative case), reports the
  deactivated/inactive-owner keys with per-field provenance, carries no
  credential material, and the reconciliation revokes only the orphans.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.auth.api_key import ApiKeyInvalidError, create_api_key, validate_api_key
from farna.auth.key_lifecycle import (
    EXPIRY_NOTICE_CATEGORY,
    build_orphaned_key_report,
    reconcile_orphaned_keys,
    run_key_lifecycle_automation,
)
from farna.db.background import background_session
from farna.db.models.api_key import (
    REVOCATION_REASON_ACCOUNT_DECOMMISSIONED,
    REVOCATION_REASON_KEY_ROTATION,
)
from farna.db.models.notification import Notification

pytestmark = pytest.mark.integration


def _factory(db_engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)


async def _seed_org(db_engine: AsyncEngine, label: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Lifecycle {label}", "slug": f"lifecycle-{label}-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_account(db_engine: AsyncEngine, label: str, *, active: bool = True) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', :active)"),
            {
                "id": str(account_id),
                "email": f"lifecycle-{label}-{account_id.hex[:10]}@example.com",
                "name": f"Lifecycle {label}",
                "active": active,
            },
        )
    return account_id


async def _seed_membership(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    role: str = "operator",
    deactivated: bool = False,
) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role, deactivated_at) VALUES (:id, :aid, :oid, :role, :deactivated_at)"),
            {
                "id": str(uuid.uuid4()),
                "aid": str(account_id),
                "oid": str(org_id),
                "role": role,
                "deactivated_at": datetime.now(UTC) if deactivated else None,
            },
        )


async def _read_key_revocation(db_engine: AsyncEngine, key_id: uuid.UUID) -> tuple[bool, str | None]:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT revoked_at IS NOT NULL, revocation_reason FROM org_api_keys WHERE id = :id"),
                {"id": str(key_id)},
            )
        ).one()
    return bool(row[0]), row[1]


async def test_key_lifecycle_rotates_expiry_notices_and_scim_deprovisioning_revokes_keys(
    db_engine: AsyncEngine,
) -> None:
    org_id = await _seed_org(db_engine, "automation")
    owner = await _seed_account(db_engine, "owner")
    admin = await _seed_account(db_engine, "admin")
    target = await _seed_account(db_engine, "deprovision-target")
    await _seed_membership(db_engine, org_id=org_id, account_id=owner, role="operator")
    await _seed_membership(db_engine, org_id=org_id, account_id=admin, role="admin")
    await _seed_membership(db_engine, org_id=org_id, account_id=target, role="runner")
    factory = _factory(db_engine)
    now = datetime.now(UTC)

    async with background_session(org_id, session_factory=factory) as session:
        rotation_key, rotation_raw = await create_api_key(
            session,
            org_id=org_id,
            name="scheduled-rotation-key",
            role="operator",
            account_id=owner,
            expires_at=now + timedelta(days=30),
            rotation_interval_days=7,
        )
        rotation_key.rotation_due_at = now - timedelta(days=1)
        expiry_key, _expiry_raw = await create_api_key(
            session,
            org_id=org_id,
            name="expiring-key",
            role="operator",
            account_id=owner,
            expires_at=now + timedelta(days=3),
        )
        deprov_key, deprov_raw = await create_api_key(
            session,
            org_id=org_id,
            name="deprovision-target-key",
            role="operator",
            account_id=target,
            expires_at=now + timedelta(days=30),
        )
        await session.flush()

    async with background_session(org_id, session_factory=factory) as session:
        result = await run_key_lifecycle_automation(session, org_id=org_id, now=now)
        rotated = result.rotation.rotated[0]
        rotation_replacement_raw = rotated.full_key
        rotation_replacement_id = rotated.key.id
        assert result.rotation.count == 1
        assert result.expiry_notices.count == 1
        assert result.expiry_notices.notices[0].key_id == expiry_key.id
        assert result.orphan_reconciliation.revoked_count == 0
        notifications = list((await session.execute(select(Notification).where(Notification.organisation_id == org_id))).scalars().all())
        assert len(notifications) == 1
        assert notifications[0].category == EXPIRY_NOTICE_CATEGORY
        assert notifications[0].scope == "user"
        assert notifications[0].target_user_id == owner

    async with background_session(org_id, session_factory=factory) as session:
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, rotation_raw, org_id)
        assert (await validate_api_key(session, rotation_replacement_raw, org_id)).id == rotation_replacement_id
        assert (await validate_api_key(session, deprov_raw, org_id)).id == deprov_key.id
    old_revoked, old_reason = await _read_key_revocation(db_engine, rotation_key.id)
    assert old_revoked is True
    assert old_reason == REVOCATION_REASON_KEY_ROTATION

    from farna.db.crud.scim import scim_deactivate_user

    async with background_session(org_id, session_factory=factory) as session:
        deactivated = await scim_deactivate_user(session, org_id, target, caller_account_id=admin)
        assert deactivated is not None

    deprov_revoked, deprov_reason = await _read_key_revocation(db_engine, deprov_key.id)
    assert deprov_revoked is True
    assert deprov_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    async with background_session(org_id, session_factory=factory) as session:
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, deprov_raw, org_id)


async def test_orphaned_key_report_reconciles_owners_and_revokes_only_orphans(db_engine: AsyncEngine) -> None:
    org_id = await _seed_org(db_engine, "orphans")
    active_owner = await _seed_account(db_engine, "active-owner")
    deactivated_owner = await _seed_account(db_engine, "deactivated-owner")
    inactive_owner = await _seed_account(db_engine, "inactive-owner", active=False)
    await _seed_membership(db_engine, org_id=org_id, account_id=active_owner, role="operator")
    await _seed_membership(db_engine, org_id=org_id, account_id=deactivated_owner, role="operator", deactivated=True)
    await _seed_membership(db_engine, org_id=org_id, account_id=inactive_owner, role="operator")
    factory = _factory(db_engine)
    now = datetime.now(UTC)

    async with background_session(org_id, session_factory=factory) as session:
        active_key, active_raw = await create_api_key(
            session,
            org_id=org_id,
            name="active-owner-key",
            role="operator",
            account_id=active_owner,
            expires_at=now + timedelta(days=30),
        )
        deactivated_key, deactivated_raw = await create_api_key(
            session,
            org_id=org_id,
            name="deactivated-owner-key",
            role="operator",
            account_id=deactivated_owner,
            expires_at=now + timedelta(days=30),
        )
        inactive_key, inactive_raw = await create_api_key(
            session,
            org_id=org_id,
            name="inactive-owner-key",
            role="operator",
            account_id=inactive_owner,
            expires_at=now + timedelta(days=30),
        )
        await session.flush()

    async with background_session(org_id, session_factory=factory) as session:
        report = await build_orphaned_key_report(session, org_id=org_id, now=now)
        assert report.keys_evaluated == 3
        assert report.active_identities == 1
        assert report.reconciled_active_keys == 1
        orphan_names = {entry.name for entry in report.orphaned_keys}
        assert active_key.name not in orphan_names
        assert orphan_names == {deactivated_key.name, inactive_key.name}
        by_name = {entry.name: entry for entry in report.orphaned_keys}
        assert by_name[deactivated_key.name].identity_state == "membership_deactivated"
        assert by_name[inactive_key.name].identity_state == "account_inactive"
        serialized_text = str(report.to_dict())
        assert "hashed_secret" not in serialized_text
        assert active_raw not in serialized_text
        assert deactivated_raw not in serialized_text
        assert inactive_raw not in serialized_text
        provenance_classes = {record.provenance_class.value for record in report.provenance}
        assert {"observed", "derived"} <= provenance_classes
        entry_classes = {record.provenance_class.value for record in by_name[deactivated_key.name].field_provenance}
        assert {"observed", "derived"} <= entry_classes

    async with background_session(org_id, session_factory=factory) as session:
        reconciled = await reconcile_orphaned_keys(session, org_id=org_id, now=now)
        assert reconciled.revoked_count == 2
        assert set(reconciled.revoked_key_ids) == {deactivated_key.id, inactive_key.id}
        assert active_key.revoked_at is None
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, deactivated_raw, org_id)
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, inactive_raw, org_id)
        assert await validate_api_key(session, active_raw, org_id) is not None

    for key_id in (deactivated_key.id, inactive_key.id):
        revoked, reason = await _read_key_revocation(db_engine, key_id)
        assert revoked is True
        assert reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED


async def test_scim_delete_revokes_key_with_deprovisioning_reason(db_engine: AsyncEngine) -> None:
    org_id = await _seed_org(db_engine, "scim-delete")
    admin = await _seed_account(db_engine, "delete-admin")
    target = await _seed_account(db_engine, "delete-target")
    await _seed_membership(db_engine, org_id=org_id, account_id=admin, role="admin")
    await _seed_membership(db_engine, org_id=org_id, account_id=target, role="runner")
    factory = _factory(db_engine)
    now = datetime.now(UTC)

    async with background_session(org_id, session_factory=factory) as session:
        key, raw = await create_api_key(
            session,
            org_id=org_id,
            name="delete-target-key",
            role="operator",
            account_id=target,
            expires_at=now + timedelta(days=30),
        )
        await session.flush()

    from farna.db.crud.scim import scim_delete_user_by_id

    async with background_session(org_id, session_factory=factory) as session:
        deleted = await scim_delete_user_by_id(session, org_id, target, caller_account_id=admin)
        assert deleted is True

    revoked, reason = await _read_key_revocation(db_engine, key.id)
    assert revoked is True
    assert reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    async with background_session(org_id, session_factory=factory) as session:
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, raw, org_id)
