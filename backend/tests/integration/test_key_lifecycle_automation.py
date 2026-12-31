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
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.auth.api_key import ApiKeyInvalidError, create_api_key, validate_api_key
from farna.auth.key_lifecycle import (
    EXPIRY_NOTICE_CATEGORY,
    build_orphaned_key_report,
    reconcile_orphaned_keys,
    run_key_lifecycle_sweep,
)
from farna.db.background import background_session
from farna.db.models.api_key import (
    REVOCATION_REASON_ACCOUNT_DECOMMISSIONED,
    REVOCATION_REASON_KEY_ROTATION,
    OrgApiKey,
)
from farna.db.models.notification import Notification

pytestmark = pytest.mark.integration


def _factory(db_engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)


@pytest.fixture
async def production_system_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """The production cross-org system session factory (farna_control_system BYPASSRLS)."""
    import farna.core.saq_worker as sw

    previous = sw._SYSTEM_ASYNC_ENGINE
    if previous is not None:
        await previous.dispose()
    sw._SYSTEM_ASYNC_ENGINE = None
    factory = sw._make_system_session_factory()
    try:
        yield factory
    finally:
        engine = sw._SYSTEM_ASYNC_ENGINE
        sw._SYSTEM_ASYNC_ENGINE = None
        if engine is not None:
            await engine.dispose()
        sw._SYSTEM_ASYNC_ENGINE = previous


async def _seed_org_with_factory(factory: async_sessionmaker[AsyncSession], label: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with factory() as session, session.begin():
        await session.execute(
            text("INSERT INTO organisations (id, name, slug, status, settings_json) VALUES (:id, :name, :slug, 'active', '{}'::json)"),
            {"id": str(org_id), "name": f"Lifecycle {label}", "slug": f"lifecycle-{label}-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_account_with_factory(factory: async_sessionmaker[AsyncSession], label: str) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with factory() as session, session.begin():
        await session.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {
                "id": str(account_id),
                "email": f"lifecycle-{label}-{account_id.hex[:10]}@example.com",
                "name": f"Lifecycle {label}",
            },
        )
    return account_id


async def _seed_membership_with_factory(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    role: str = "operator",
    deactivated: bool = False,
) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role, deactivated_at) VALUES (:id, :aid, :oid, :role, :deactivated_at)"),
            {
                "id": str(uuid.uuid4()),
                "aid": str(account_id),
                "oid": str(org_id),
                "role": role,
                "deactivated_at": datetime.now(UTC) if deactivated else None,
            },
        )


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

    async def deliver_ok(replacement: OrgApiKey, full_key: str) -> bool:
        return True

    result = await run_key_lifecycle_sweep(factory, org_id=org_id, now=now, deliver=deliver_ok)
    rotated = result.rotation.rotated[0]
    rotation_replacement_raw = rotated.full_key
    rotation_replacement_id = rotated.key.id
    assert result.rotation.count == 1
    assert result.expiry_notices.count == 1
    assert result.expiry_notices.notices[0].key_id == expiry_key.id
    assert result.orphan_reconciliation.revoked_count == 0
    async with background_session(org_id, session_factory=factory) as session:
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


async def _mint_key_with_factory(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    name: str,
    expires_at: datetime,
    rotation_interval_days: int | None = None,
    rotation_due_at: datetime | None = None,
) -> tuple[OrgApiKey, str]:
    async with factory() as session, session.begin():
        key, full_key = await create_api_key(
            session,
            org_id=org_id,
            name=name,
            role="operator",
            account_id=account_id,
            expires_at=expires_at,
            rotation_interval_days=rotation_interval_days,
        )
        if rotation_due_at is not None:
            key.rotation_due_at = rotation_due_at
        await session.flush()
        return key, full_key


async def test_system_factory_lifecycle_sweep_isolates_orgs_under_bypassrls(
    production_system_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Production BYPASSRLS system factory: rotation/notice/orphan work touches ONLY target org.

    Also proves the environment genuinely bypasses RLS (an unfiltered query on
    the same factory sees both orgs' rows), so the per-org scoping is held up
    by the explicit organisation_id predicates, not by RLS.
    """
    factory = production_system_factory
    async with factory() as session, session.begin():
        role_name, bypasses_rls = (await session.execute(text("SELECT current_user, rolbypassrls FROM pg_roles WHERE rolname = current_user"))).one()
    assert role_name == "farna_control_system"
    assert bypasses_rls is True

    now = datetime.now(UTC)
    org_a = await _seed_org_with_factory(factory, "system-a")
    org_b = await _seed_org_with_factory(factory, "system-b")
    owner_a = await _seed_account_with_factory(factory, "system-owner-a")
    owner_b = await _seed_account_with_factory(factory, "system-owner-b")
    orphan_owner_a = await _seed_account_with_factory(factory, "system-orphan-a")
    orphan_owner_b = await _seed_account_with_factory(factory, "system-orphan-b")
    await _seed_membership_with_factory(factory, org_id=org_a, account_id=owner_a)
    await _seed_membership_with_factory(factory, org_id=org_b, account_id=owner_b)
    await _seed_membership_with_factory(factory, org_id=org_a, account_id=orphan_owner_a)
    await _seed_membership_with_factory(factory, org_id=org_b, account_id=orphan_owner_b)
    # Deactivate the orphan owners' memberships after seeding so their keys are orphaned.
    async with factory() as session, session.begin():
        await session.execute(
            text("UPDATE org_memberships SET deactivated_at = :now WHERE account_id IN (:a, :b)"),
            {"now": now - timedelta(days=1), "a": str(orphan_owner_a), "b": str(orphan_owner_b)},
        )

    rot_a, raw_rot_a = await _mint_key_with_factory(
        factory,
        org_id=org_a,
        account_id=owner_a,
        name="system-rotation-a",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
        rotation_due_at=now - timedelta(days=1),
    )
    rot_b, raw_rot_b = await _mint_key_with_factory(
        factory,
        org_id=org_b,
        account_id=owner_b,
        name="system-rotation-b",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
        rotation_due_at=now - timedelta(days=1),
    )
    expiry_a, _raw_expiry_a = await _mint_key_with_factory(
        factory,
        org_id=org_a,
        account_id=owner_a,
        name="system-expiry-a",
        expires_at=now + timedelta(days=3),
    )
    expiry_b, _raw_expiry_b = await _mint_key_with_factory(
        factory,
        org_id=org_b,
        account_id=owner_b,
        name="system-expiry-b",
        expires_at=now + timedelta(days=3),
    )
    orphan_a, _raw_orphan_a = await _mint_key_with_factory(
        factory,
        org_id=org_a,
        account_id=orphan_owner_a,
        name="system-orphan-a",
        expires_at=now + timedelta(days=30),
    )
    orphan_b, raw_orphan_b = await _mint_key_with_factory(
        factory,
        org_id=org_b,
        account_id=orphan_owner_b,
        name="system-orphan-b",
        expires_at=now + timedelta(days=30),
    )

    # Control: unfiltered read on the BYPASSRLS factory sees BOTH orgs' due keys.
    async with factory() as session, session.begin():
        due_ids = set(
            (
                await session.execute(
                    select(OrgApiKey.id).where(
                        OrgApiKey.revoked_at.is_(None),
                        OrgApiKey.rotation_interval_days.is_not(None),
                        OrgApiKey.rotation_due_at <= now,
                    )
                )
            ).scalars()
        )
    assert {rot_a.id, rot_b.id} <= due_ids

    # Orphan report for org A sees only org A's keys, never org B's.
    async with factory() as session, session.begin():
        report_a = await build_orphaned_key_report(session, org_id=org_a, now=now)
    assert report_a.keys_evaluated == 3
    assert {entry.name for entry in report_a.orphaned_keys} == {orphan_a.name}
    assert orphan_b.name not in {entry.name for entry in report_a.orphaned_keys}

    delivered: list[str] = []

    async def deliver(replacement: OrgApiKey, full_key: str) -> bool:
        async with factory() as check_session, check_session.begin():
            old_row = await check_session.get(OrgApiKey, rot_a.id)
            assert old_row is not None
            assert old_row.revoked_at is not None
            replacement_row = await check_session.get(OrgApiKey, replacement.id)
            assert replacement_row is not None
            unaffected_b = await check_session.get(OrgApiKey, rot_b.id)
            assert unaffected_b is not None
            assert unaffected_b.revoked_at is None
        delivered.append(f"{replacement.name}:{full_key.startswith('mk_')}")
        return True

    result = await run_key_lifecycle_sweep(factory, org_id=org_a, now=now, deliver=deliver)

    assert result.rotation.count == 1
    assert result.expiry_notices.count == 1
    assert result.expiry_notices.notices[0].key_id == expiry_a.id
    assert result.orphan_reconciliation.revoked_count == 1
    assert result.orphan_reconciliation.revoked_key_ids == (orphan_a.id,)
    assert delivered == ["system-rotation-a:True"]

    async with factory() as session, session.begin():
        old_rot_a = await session.get(OrgApiKey, rot_a.id)
        assert old_rot_a is not None
        assert old_rot_a.revoked_at is not None
        assert old_rot_a.revocation_reason == REVOCATION_REASON_KEY_ROTATION
        old_orphan_a = await session.get(OrgApiKey, orphan_a.id)
        assert old_orphan_a is not None
        assert old_orphan_a.revoked_at is not None
        assert old_orphan_a.revocation_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
        expiry_row_a = await session.get(OrgApiKey, expiry_a.id)
        assert expiry_row_a is not None
        assert expiry_row_a.expiry_notice_sent_at is not None
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(session, raw_rot_a, org_a)
        replacement_row = await session.get(OrgApiKey, result.rotation.rotated[0].key.id)
        assert replacement_row is not None
        assert await validate_api_key(session, result.rotation.rotated[0].full_key, org_a) is replacement_row

        rot_b_row = await session.get(OrgApiKey, rot_b.id)
        assert rot_b_row is not None
        assert rot_b_row.revoked_at is None
        assert rot_b_row.rotation_due_at is not None
        assert await validate_api_key(session, raw_rot_b, org_b) is rot_b_row
        expiry_row_b = await session.get(OrgApiKey, expiry_b.id)
        assert expiry_row_b is not None
        assert expiry_row_b.expiry_notice_sent_at is None
        orphan_b_row = await session.get(OrgApiKey, orphan_b.id)
        assert orphan_b_row is not None
        assert orphan_b_row.revoked_at is None
        assert await validate_api_key(session, raw_orphan_b, org_b) is orphan_b_row

        notifications_a = list(
            (
                await session.execute(
                    select(Notification).where(
                        Notification.organisation_id == org_a,
                        Notification.category == EXPIRY_NOTICE_CATEGORY,
                    )
                )
            ).scalars()
        )
        notifications_b = list(
            (
                await session.execute(
                    select(Notification).where(
                        Notification.organisation_id == org_b,
                        Notification.category == EXPIRY_NOTICE_CATEGORY,
                    )
                )
            ).scalars()
        )
        assert len(notifications_a) == 1
        assert not notifications_b

        report_a_after = await build_orphaned_key_report(session, org_id=org_a, now=now)
        report_b_after = await build_orphaned_key_report(session, org_id=org_b, now=now)
        assert not report_a_after.orphaned_keys
        assert report_a_after.keys_evaluated == 2
        assert report_b_after.keys_evaluated == 3
        assert {entry.name for entry in report_b_after.orphaned_keys} == {orphan_b.name}
        assert orphan_a.name not in {entry.name for entry in report_b_after.orphaned_keys}
