"""KEYS-05 unit coverage for key lifecycle automation and orphan reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.auth.api_key import (
    ApiKeyInvalidError,
    ApiKeyLifecyclePolicyError,
    create_api_key,
    update_api_key,
    validate_api_key,
)
from farna.auth.key_lifecycle import (
    EXPIRY_NOTICE_CATEGORY,
    EXPIRY_NOTICE_WINDOW_DAYS,
    OrphanedKeyReport,
    build_orphaned_key_report,
    deliver_rotated_key_email,
    reconcile_orphaned_keys,
    run_key_lifecycle_automation,
    run_scheduled_rotation,
    send_expiry_notices,
)
from farna.db.crud.api_key import revoke_keys_for_deprovisioned_identity
from farna.db.models.account import Account
from farna.db.models.api_key import (
    REVOCATION_REASON_ACCOUNT_DECOMMISSIONED,
    REVOCATION_REASON_KEY_ROTATION,
    OrgApiKey,
)
from farna.db.models.base import Base
from farna.db.models.notification import Notification
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    OrgApiKey.__table__,
    Notification.__table__,
]


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'key-lifecycle.db'}", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed_org(session: AsyncSession, label: str = "lifecycle") -> uuid.UUID:
    org_id = uuid.uuid4()
    session.add(Organisation(id=org_id, name=f"Org {label}", slug=f"org-{label}-{org_id.hex[:8]}"))
    await session.flush()
    return org_id


async def _seed_account(
    session: AsyncSession,
    *,
    label: str,
    kind: str = "human",
    active: bool = True,
    decommissioned_at: datetime | None = None,
    is_break_glass: bool = False,
    break_glass_expires_at: datetime | None = None,
) -> uuid.UUID:
    account_id = uuid.uuid4()
    human = kind == "human"
    account = Account(
        id=account_id,
        email=f"{label}-{account_id.hex[:8]}@example.com" if human else None,
        display_name=f"Account {label}",
        kind=kind,
        auth_provider="local" if human else None,
        password_hash="hash" if human else None,
        sso_subject=None,
        active=active,
        must_change_password=False,
        is_system_admin=False,
        is_break_glass=is_break_glass,
        break_glass_expires_at=break_glass_expires_at,
        decommissioned_at=decommissioned_at,
        preferences={},
    )
    session.add(account)
    await session.flush()
    return account_id


async def _seed_membership(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    role: str = "operator",
    deactivated_at: datetime | None = None,
) -> None:
    session.add(
        OrgMembership(
            organisation_id=org_id,
            account_id=account_id,
            role=role,
            deactivated_at=deactivated_at,
        )
    )
    await session.flush()


async def _seed_owner(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    label: str,
    active: bool = True,
    membership_deactivated_at: datetime | None = None,
) -> uuid.UUID:
    account_id = await _seed_account(session, label=label, active=active)
    await _seed_membership(session, org_id=org_id, account_id=account_id, deactivated_at=membership_deactivated_at)
    return account_id


async def _mint(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    name: str,
    expires_at: datetime | None = None,
    rotation_interval_days: int | None = None,
    grants: list[str] | None = None,
    scope: str = "org",
) -> tuple[OrgApiKey, str]:
    return await create_api_key(
        session,
        org_id=org_id,
        name=name,
        role="operator",
        account_id=account_id,
        expires_at=expires_at,
        scope=scope,
        grants=grants,
        rotation_interval_days=rotation_interval_days,
    )


# ---------------------------------------------------------------------------
# Policy fields on create/update
# ---------------------------------------------------------------------------


async def test_create_api_key_sets_rotation_policy_and_due_at(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="policy-create")
    before = datetime.now(UTC)

    key, full_key = await _mint(session, org_id=org_id, account_id=owner, name="rotating", rotation_interval_days=30)

    assert key.rotation_interval_days == 30
    assert key.rotation_due_at is not None
    due = key.rotation_due_at.replace(tzinfo=UTC) if key.rotation_due_at.tzinfo is None else key.rotation_due_at
    assert due >= before + timedelta(days=30)
    assert await validate_api_key(session, full_key, org_id) is key


@pytest.mark.parametrize("bad_interval", [0, -1, True, "7"])
async def test_create_api_key_rejects_invalid_rotation_interval(session: AsyncSession, bad_interval: object) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="policy-bad")
    with pytest.raises(ApiKeyLifecyclePolicyError):
        await create_api_key(
            session,
            org_id=org_id,
            name="bad-policy",
            role="operator",
            account_id=owner,
            rotation_interval_days=bad_interval,  # type: ignore[arg-type]
        )


async def test_update_api_key_sets_clears_policy_and_resets_expiry_notice(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="policy-update")
    key, _full_key = await _mint(session, org_id=org_id, account_id=owner, name="policy-update")
    key.expiry_notice_sent_at = datetime.now(UTC)
    new_expiry = datetime.now(UTC) + timedelta(days=20)

    updated = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        expires_at=new_expiry,
        rotation_interval_days=14,
    )

    assert updated is key
    assert updated.rotation_interval_days == 14
    assert updated.rotation_due_at is not None
    assert updated.expiry_notice_sent_at is None

    cleared = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        rotation_interval_days=None,
    )
    assert cleared is key
    assert cleared.rotation_interval_days is None
    assert cleared.rotation_due_at is None

    with pytest.raises(ApiKeyLifecyclePolicyError):
        await update_api_key(
            session,
            key.id,
            org_id,
            actor_account_id=owner,
            actor_role="admin",
            rotation_interval_days=0,
        )
    assert key.rotation_interval_days is None


# ---------------------------------------------------------------------------
# Scheduled rotation
# ---------------------------------------------------------------------------


async def test_run_scheduled_rotation_rotates_due_key_only(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation")
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=30)
    due_key, due_raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="due-key",
        expires_at=expires_at,
        rotation_interval_days=7,
        grants=["pipeline.list"],
    )
    due_key.rotation_due_at = now - timedelta(days=1)
    future_key, _future_raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="future-key",
        expires_at=expires_at,
        rotation_interval_days=7,
    )
    future_key.rotation_due_at = now + timedelta(days=1)
    no_policy, _no_policy_raw = await _mint(session, org_id=org_id, account_id=owner, name="no-policy", expires_at=expires_at)
    await session.flush()

    result = await run_scheduled_rotation(session, org_id=org_id, now=now)

    assert result.count == 1
    rotated = result.rotated[0]
    assert rotated.old_key_id == due_key.id
    assert rotated.key.id != due_key.id
    assert rotated.key.name == "due-key"
    assert rotated.key.role == "operator"
    assert rotated.key.account_id == owner
    assert rotated.key.rotation_interval_days == 7
    assert rotated.key.grants == "pipeline.list"
    assert rotated.key.rotation_due_at is not None
    assert await validate_api_key(session, rotated.full_key, org_id) is rotated.key
    with pytest.raises(ApiKeyInvalidError):
        await validate_api_key(session, due_raw, org_id)
    assert due_key.revoked_at is not None
    assert due_key.revocation_reason == REVOCATION_REASON_KEY_ROTATION
    assert future_key.revoked_at is None
    assert no_policy.revoked_at is None

    second = await run_scheduled_rotation(session, org_id=org_id, now=now)
    assert second.count == 0


async def test_run_scheduled_rotation_skips_internal_run_key_names(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation-run-key")
    now = datetime.now(UTC)
    run_key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name=f"run:{uuid.uuid4()}:node:n1",
        expires_at=now + timedelta(hours=1),
        rotation_interval_days=1,
    )
    run_key.rotation_due_at = now - timedelta(days=1)
    await session.flush()

    result = await run_scheduled_rotation(session, org_id=org_id, now=now)

    assert result.count == 0
    assert run_key.revoked_at is None


async def test_run_scheduled_rotation_handles_defensive_rows_and_null_due_at(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    replacement = SimpleNamespace(id=uuid.uuid4(), lookup_prefix="newprefix")
    fake_session = MagicMock()
    fake_session.execute = AsyncMock()
    malformed = SimpleNamespace(
        id=uuid.uuid4(),
        name="malformed",
        role="operator",
        account_id=uuid.uuid4(),
        team_id=None,
        scope="org",
        grants=None,
        rotation_interval_days=None,
        rotation_due_at=None,
        created_at=now,
        expires_at=now + timedelta(days=30),
    )
    no_due = SimpleNamespace(
        id=uuid.uuid4(),
        name="no-due",
        role="operator",
        account_id=uuid.uuid4(),
        team_id=None,
        scope="org",
        grants=None,
        rotation_interval_days=7,
        rotation_due_at=None,
        created_at=now - timedelta(days=10),
        expires_at=now + timedelta(days=30),
        revoked_at=None,
        revocation_reason=None,
    )
    future = SimpleNamespace(
        id=uuid.uuid4(),
        name="future",
        role="operator",
        account_id=uuid.uuid4(),
        team_id=None,
        scope="org",
        grants=None,
        rotation_interval_days=7,
        rotation_due_at=now + timedelta(days=2),
        created_at=now,
        expires_at=now + timedelta(days=30),
        revoked_at=None,
    )
    result_obj = MagicMock()
    result_obj.scalars.return_value.all.return_value = [malformed, no_due, future]
    fake_session.execute = AsyncMock(return_value=result_obj)
    fake_session.flush = AsyncMock()
    fake_session.begin_nested = MagicMock(return_value=_NoopAsyncCM())

    with patch("farna.auth.key_lifecycle.create_api_key", new=AsyncMock(return_value=(replacement, "mk_new_secret"))) as create:
        result = await run_scheduled_rotation(fake_session, org_id=org_id, now=now)

    assert result.count == 1
    assert create.await_count == 1
    assert create.await_args.kwargs["rotation_interval_days"] == 7
    assert no_due.revoked_at == now
    assert no_due.revocation_reason == REVOCATION_REASON_KEY_ROTATION
    assert future.revoked_at is None


async def test_run_scheduled_rotation_skips_expired_key(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation-expired")
    now = datetime.now(UTC)
    expired_key, expired_raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="expired-due-key",
        expires_at=now - timedelta(days=1),
        rotation_interval_days=7,
    )
    expired_key.rotation_due_at = now - timedelta(days=2)
    await session.flush()

    result = await run_scheduled_rotation(session, org_id=org_id, now=now)

    assert result.count == 0
    await session.refresh(expired_key)
    assert expired_key.revoked_at is None
    assert expired_raw.startswith("mk_")


async def test_run_scheduled_rotation_rolls_back_when_delivery_fails(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation-delivery")
    now = datetime.now(UTC)
    key, raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="delivery-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()
    deliver = AsyncMock(return_value=False)

    failed = await run_scheduled_rotation(session, org_id=org_id, now=now, deliver=deliver)

    assert failed.count == 0
    assert deliver.await_count == 1
    await session.refresh(key)
    assert key.revoked_at is None
    if key.expires_at is not None and key.expires_at.tzinfo is None:
        key.expires_at = key.expires_at.replace(tzinfo=UTC)
    assert await validate_api_key(session, raw, org_id) is key

    deliver.return_value = True
    succeeded = await run_scheduled_rotation(session, org_id=org_id, now=now, deliver=deliver)

    assert succeeded.count == 1
    assert succeeded.rotated[0].key.name == "delivery-key"
    with pytest.raises(ApiKeyInvalidError):
        await validate_api_key(session, raw, org_id)


async def test_deliver_rotated_key_email_checks_smtp_and_handles_sends(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="delivery-owner")
    key, full_key = await _mint(session, org_id=org_id, account_id=owner, name="email-key")
    disabled = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=SimpleNamespace(smtp_host=""),
    )
    assert disabled is False

    settings = SimpleNamespace(smtp_host="smtp.example")
    sender = MagicMock(return_value=True)
    sent = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=settings,
        sender=sender,
    )
    assert sent is True
    sender.assert_called_once()
    call_args = sender.call_args.args
    assert len(call_args[1]) == 1
    assert "delivery-owner" in call_args[1][0]
    assert full_key not in call_args[2]
    assert full_key in call_args[4]

    rejected = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=settings,
        sender=MagicMock(return_value=False),
    )
    assert rejected is False
    failed = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=settings,
        sender=MagicMock(side_effect=RuntimeError("smtp down")),
    )
    assert failed is False


async def test_deliver_rotated_key_email_uses_default_settings_sender_and_propagates_cancel(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="delivery-default")
    key, full_key = await _mint(session, org_id=org_id, account_id=owner, name="default-sender-key")
    settings = SimpleNamespace(smtp_host="smtp.example")
    with (
        patch("farna.settings.get_settings", return_value=settings),
        patch("farna.core.email_service.send_email", return_value=True) as email_sender,
    ):
        sent = await deliver_rotated_key_email(session, org_id=org_id, key=key, full_key=full_key)
    assert sent is True
    email_sender.assert_called_once()

    with pytest.raises(asyncio.CancelledError):
        await deliver_rotated_key_email(
            session,
            org_id=org_id,
            key=key,
            full_key=full_key,
            settings=settings,
            sender=MagicMock(side_effect=asyncio.CancelledError()),
        )


async def test_deliver_rotated_key_email_routes_service_key_to_non_break_glass_admins(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    service = await _seed_account(session, label="delivery-service", kind="service")
    await _seed_membership(session, org_id=org_id, account_id=service)
    key, full_key = await _mint(session, org_id=org_id, account_id=service, name="service-email-key")
    settings = SimpleNamespace(smtp_host="smtp.example")

    no_admin = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=settings,
        sender=MagicMock(return_value=True),
    )
    assert no_admin is False

    break_glass = await _seed_account(
        session,
        label="delivery-break-glass",
        is_break_glass=True,
        break_glass_expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    await _seed_membership(session, org_id=org_id, account_id=break_glass, role="admin")
    admin = await _seed_account(session, label="delivery-admin")
    await _seed_membership(session, org_id=org_id, account_id=admin, role="admin")
    sender = MagicMock(return_value=True)
    sent = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=settings,
        sender=sender,
    )
    assert sent is True
    admin_account = await session.get(Account, admin)
    assert admin_account is not None
    assert sender.call_args.args[1] == [admin_account.email]
    break_glass_account = await session.get(Account, break_glass)
    assert break_glass_account is not None
    assert break_glass_account.email not in sender.call_args.args[1]


async def test_deliver_rotated_key_email_falls_back_to_admin_for_inactive_membership(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    deactivated = await _seed_owner(
        session,
        org_id,
        label="delivery-inactive-owner",
        membership_deactivated_at=datetime.now(UTC),
    )
    admin = await _seed_account(session, label="delivery-fallback-admin")
    await _seed_membership(session, org_id=org_id, account_id=admin, role="admin")
    key, full_key = await _mint(
        session,
        org_id=org_id,
        account_id=deactivated,
        name="inactive-owner-key",
    )
    sender = MagicMock(return_value=True)
    sent = await deliver_rotated_key_email(
        session,
        org_id=org_id,
        key=key,
        full_key=full_key,
        settings=SimpleNamespace(smtp_host="smtp.example"),
        sender=sender,
    )
    assert sent is True
    admin_account = await session.get(Account, admin)
    assert admin_account is not None
    assert sender.call_args.args[1] == [admin_account.email]


# ---------------------------------------------------------------------------
# Expiry notices
# ---------------------------------------------------------------------------


async def test_send_expiry_notices_routes_owner_and_admin_once(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    human = await _seed_owner(session, org_id, label="expiry-human")
    service = await _seed_account(session, label="expiry-service", kind="service")
    await _seed_membership(session, org_id=org_id, account_id=service)
    now = datetime.now(UTC)
    human_key, human_raw = await _mint(
        session,
        org_id=org_id,
        account_id=human,
        name="human-expiring",
        expires_at=now + timedelta(days=3),
    )
    service_key, _service_raw = await _mint(
        session,
        org_id=org_id,
        account_id=service,
        name="service-expiring",
        expires_at=now + timedelta(days=2),
    )
    later_key, _later_raw = await _mint(
        session,
        org_id=org_id,
        account_id=human,
        name="later",
        expires_at=now + timedelta(days=EXPIRY_NOTICE_WINDOW_DAYS + 5),
    )

    result = await send_expiry_notices(session, org_id=org_id, now=now)

    assert result.count == 2
    assert {notice.key_id for notice in result.notices} == {human_key.id, service_key.id}
    notices = list((await session.execute(select(Notification).order_by(Notification.category))).scalars().all())
    assert len(notices) == 2
    by_title = {notice.title: notice for notice in notices}
    human_notice = by_title["API key expiring soon — human-expiring"]
    service_notice = by_title["API key expiring soon — service-expiring"]
    assert human_notice.category == EXPIRY_NOTICE_CATEGORY
    assert human_notice.scope == "user"
    assert human_notice.target_user_id == human
    assert human_notice.action_url == "/settings/mcp"
    assert service_notice.scope == "admin"
    assert service_notice.target_user_id is None
    for notice in notices:
        assert human_raw not in notice.title
        assert human_raw not in notice.body
        assert "mk_" in notice.body
    assert human_key.expiry_notice_sent_at is not None
    assert service_key.expiry_notice_sent_at is not None
    assert later_key.expiry_notice_sent_at is None

    again = await send_expiry_notices(session, org_id=org_id, now=now)
    assert again.count == 0


async def test_send_expiry_notices_routes_inactive_human_owner_to_admin(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    human = await _seed_owner(session, org_id, label="expiry-deactivated", membership_deactivated_at=datetime.now(UTC))
    now = datetime.now(UTC)
    key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=human,
        name="deactivated-owner-key",
        expires_at=now + timedelta(days=2),
    )

    result = await send_expiry_notices(session, org_id=org_id, now=now)

    assert result.count == 1
    assert result.notices[0].scope == "admin"
    assert result.notices[0].target_user_id is None
    assert key.expiry_notice_sent_at is not None


async def test_send_expiry_notices_rejects_non_positive_window(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    with pytest.raises(ApiKeyLifecyclePolicyError):
        await send_expiry_notices(session, org_id=org_id, window_days=0)


# ---------------------------------------------------------------------------
# Orphaned-key report and reconciliation
# ---------------------------------------------------------------------------


async def test_build_orphaned_key_report_reconciles_owners_with_negative_case(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    active_owner = await _seed_owner(session, org_id, label="active")
    deactivated_member = await _seed_owner(
        session,
        org_id,
        label="deactivated-membership",
        membership_deactivated_at=now - timedelta(days=1),
    )
    inactive_account = await _seed_account(session, label="inactive", active=False)
    await _seed_membership(session, org_id=org_id, account_id=inactive_account)
    service = await _seed_account(session, label="decommissioned", kind="service", active=False, decommissioned_at=now)
    await _seed_membership(session, org_id=org_id, account_id=service)
    missing_membership = await _seed_account(session, label="no-membership")
    break_glass = await _seed_account(
        session,
        label="break-glass",
        is_break_glass=True,
        break_glass_expires_at=now - timedelta(hours=1),
    )
    await _seed_membership(session, org_id=org_id, account_id=break_glass)

    active_key, _active_raw = await _mint(session, org_id=org_id, account_id=active_owner, name="active-key", expires_at=now + timedelta(days=30))
    deactivated_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=deactivated_member,
        name="deactivated-key",
        expires_at=now + timedelta(days=30),
    )
    inactive_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=inactive_account,
        name="inactive-key",
        expires_at=now + timedelta(days=30),
    )
    service_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=service,
        name="service-key",
        expires_at=now + timedelta(days=30),
    )
    missing_membership_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=missing_membership,
        name="missing-membership-key",
        expires_at=now + timedelta(days=30),
    )
    break_glass_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=break_glass,
        name="break-glass-key",
        expires_at=now + timedelta(days=30),
    )
    missing_account_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=uuid.uuid4(),
        name="missing-account-key",
        expires_at=now + timedelta(days=30),
    )
    deactivated_account = await session.get(Account, deactivated_member)
    assert deactivated_account is not None
    deactivated_account.last_login = now - timedelta(days=2)
    revoked_key, _ = await _mint(session, org_id=org_id, account_id=deactivated_member, name="revoked-key")
    revoked_key.revoked_at = now
    await session.flush()

    report = await build_orphaned_key_report(session, org_id=org_id, now=now)

    assert isinstance(report, OrphanedKeyReport)
    orphan_states = {entry.name: entry.identity_state for entry in report.orphaned_keys}
    active_name = active_key.name
    assert active_name not in orphan_states
    assert orphan_states[deactivated_key.name] == "membership_deactivated"
    assert orphan_states[inactive_key.name] == "account_inactive"
    assert orphan_states[service_key.name] == "account_decommissioned"
    assert orphan_states[missing_membership_key.name] == "missing_membership"
    assert orphan_states[break_glass_key.name] == "break_glass_denied"
    assert orphan_states[missing_account_key.name] == "missing_account"
    assert revoked_key.name not in orphan_states
    assert report.keys_evaluated == 7
    assert report.reconciled_active_keys == 1
    assert report.active_identities == 1
    assert any(record.provenance_class.value == "observed" for record in report.provenance)
    assert any(record.provenance_class.value == "derived" for record in report.provenance)
    missing_entry = next(entry for entry in report.orphaned_keys if entry.name == "missing-account-key")
    assert missing_entry.owner_display_name is None
    assert any(record.provenance_class.value == "unavailable" for record in missing_entry.field_provenance)
    serialized = report.to_dict()
    serialized_text = str(serialized)
    assert "hashed_secret" not in serialized_text
    assert _active_raw not in serialized_text
    assert active_key.id not in {entry.key_id for entry in report.orphaned_keys}


async def test_reconcile_orphaned_keys_revokes_only_orphans(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    active_owner = await _seed_owner(session, org_id, label="reconcile-active")
    inactive_owner = await _seed_owner(
        session,
        org_id,
        label="reconcile-inactive",
        membership_deactivated_at=now - timedelta(days=1),
    )
    active_key, active_raw = await _mint(session, org_id=org_id, account_id=active_owner, name="keep-key")
    orphan_key, orphan_raw = await _mint(session, org_id=org_id, account_id=inactive_owner, name="orphan-key")
    await session.flush()

    result = await reconcile_orphaned_keys(session, org_id=org_id, now=now)

    assert result.revoked_count == 1
    assert result.revoked_key_ids == (orphan_key.id,)
    await session.refresh(orphan_key)
    assert orphan_key.revoked_at is not None
    assert orphan_key.revocation_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    assert active_key.revoked_at is None
    with pytest.raises(ApiKeyInvalidError):
        await validate_api_key(session, orphan_raw, org_id)
    assert await validate_api_key(session, active_raw, org_id) is active_key

    second = await reconcile_orphaned_keys(session, org_id=org_id, now=now)
    assert second.revoked_count == 0
    assert not second.revoked_key_ids


async def test_reconcile_orphaned_keys_reports_zero_when_update_matches_nothing(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    stale_entry = SimpleNamespace(key_id=uuid.uuid4())
    stale_report = SimpleNamespace(orphaned_keys=(stale_entry,))
    with patch(
        "farna.auth.key_lifecycle.build_orphaned_key_report",
        new=AsyncMock(return_value=stale_report),
    ):
        result = await reconcile_orphaned_keys(session, org_id=org_id, now=now)
    assert result.revoked_count == 0
    assert not result.revoked_key_ids


async def test_run_key_lifecycle_automation_orders_orphan_rotation_and_notices(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    active_owner = await _seed_owner(session, org_id, label="automation-active")
    orphan_owner = await _seed_owner(
        session,
        org_id,
        label="automation-orphan",
        membership_deactivated_at=now - timedelta(days=1),
    )
    active_key, _active_raw = await _mint(
        session,
        org_id=org_id,
        account_id=active_owner,
        name="active-rotating",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    active_key.rotation_due_at = now - timedelta(days=1)
    orphan_key, _orphan_raw = await _mint(
        session,
        org_id=org_id,
        account_id=orphan_owner,
        name="orphan-rotating",
        expires_at=now + timedelta(days=2),
        rotation_interval_days=7,
    )
    orphan_key.rotation_due_at = now - timedelta(days=1)
    await session.flush()

    result = await run_key_lifecycle_automation(session, org_id=org_id, now=now)

    assert result.orphan_reconciliation.revoked_count == 1
    await session.refresh(orphan_key)
    assert orphan_key.revoked_at is not None
    assert orphan_key.revocation_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    assert result.rotation.count == 1
    assert result.rotation.rotated[0].key.name == "active-rotating"
    assert result.expiry_notices.count == 0
    assert result.has_actions is True
    summary = result.summary()
    assert summary["rotated"] == 1
    assert summary["orphaned_keys_revoked"] == 1
    assert "full_key" not in summary


async def test_run_key_lifecycle_automation_empty_org_has_no_actions(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    result = await run_key_lifecycle_automation(session, org_id=org_id, now=datetime.now(UTC))
    assert result.has_actions is False
    assert result.summary()["rotated"] == 0


async def test_run_key_lifecycle_automation_delivers_rotated_keys_when_requested(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="automation-delivery")
    now = datetime.now(UTC)
    key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="delivered-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()

    with patch(
        "farna.auth.key_lifecycle.deliver_rotated_key_email",
        new=AsyncMock(return_value=True),
    ) as deliver:
        result = await run_key_lifecycle_automation(session, org_id=org_id, now=now, deliver_rotated_keys=True)

    assert result.rotation.count == 1
    assert deliver.await_count == 1
    assert deliver.await_args.kwargs["org_id"] == org_id


# ---------------------------------------------------------------------------
# SCIM deprovisioning revocation primitive
# ---------------------------------------------------------------------------


async def test_revoke_keys_for_deprovisioned_identity_is_scoped_and_idempotent(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    other_org = await _seed_org(session, label="other")
    owner = await _seed_owner(session, org_id, label="deprovision")
    other_owner = await _seed_owner(session, other_org, label="deprovision-other")
    first, first_raw = await _mint(session, org_id=org_id, account_id=owner, name="deprovision-1")
    second, _second_raw = await _mint(session, org_id=org_id, account_id=owner, name="deprovision-2")
    other_key, other_raw = await _mint(session, org_id=other_org, account_id=other_owner, name="deprovision-other-key")
    second.revoked_at = datetime.now(UTC)
    await session.flush()

    revoked = await revoke_keys_for_deprovisioned_identity(session, org_id=org_id, account_id=owner)

    assert revoked == 1
    await session.refresh(first)
    assert first.revoked_at is not None
    assert first.revocation_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    assert other_key.revoked_at is None
    with pytest.raises(ApiKeyInvalidError):
        await validate_api_key(session, first_raw, org_id)
    assert await validate_api_key(session, other_raw, other_org) is other_key

    again = await revoke_keys_for_deprovisioned_identity(session, org_id=org_id, account_id=owner)
    assert again == 0


# ---------------------------------------------------------------------------
# SAQ system cron wrapper
# ---------------------------------------------------------------------------


class _NoopAsyncCM:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


class _ScalarsResult:
    def __init__(self, values: list[object]) -> None:
        self._values = values

    def scalars(self) -> _ScalarsResult:
        return self

    def all(self) -> list[object]:
        return self._values

    def __iter__(self):
        return iter(self._values)


class _FakeSession:
    def __init__(self, org_ids: list[uuid.UUID]) -> None:
        self._org_ids = org_ids
        self.begin_calls = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute(self, _stmt: object) -> _ScalarsResult:
        return _ScalarsResult(list(self._org_ids))

    def begin(self) -> _FakeSession:
        self.begin_calls += 1
        return self


class _FakeFactory:
    def __init__(self, org_ids: list[uuid.UUID]) -> None:
        self._org_ids = org_ids

    def __call__(self) -> _FakeSession:
        return _FakeSession(self._org_ids)


async def test_key_lifecycle_automation_cron_aggregates_org_results() -> None:
    import farna.core.saq_worker as sw

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    summary = {
        "rotated": 1,
        "expiry_notices": 2,
        "orphaned_keys_found": 1,
        "orphaned_keys_revoked": 1,
    }
    result = MagicMock()
    result.has_actions = True
    result.summary.return_value = summary

    with (
        patch.object(sw, "_make_system_session_factory", return_value=_FakeFactory([org_a, org_b])),
        patch("farna.auth.key_lifecycle.run_key_lifecycle_automation", new=AsyncMock(return_value=result)) as run,
        patch("farna.core.system_audit_logger.append_system_audit_event", new=AsyncMock()) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert run.await_count == 2
    assert audit.await_count == 2
    assert totals["organisations"] == 2
    assert totals["rotated"] == 2
    assert totals["expiry_notices"] == 4
    assert totals["orphaned_keys_revoked"] == 2
    assert audit.await_args.kwargs["event_type"] == "api_key_lifecycle_run"
    assert run.await_args.kwargs["deliver_rotated_keys"] is True


async def test_key_lifecycle_automation_cron_isolates_org_failures() -> None:
    import farna.core.saq_worker as sw

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    result = MagicMock()
    result.has_actions = False
    result.summary.return_value = {
        "rotated": 0,
        "expiry_notices": 0,
        "orphaned_keys_found": 0,
        "orphaned_keys_revoked": 0,
    }
    run = AsyncMock(side_effect=[RuntimeError("boom"), result])

    with (
        patch.object(sw, "_make_system_session_factory", return_value=_FakeFactory([org_a, org_b])),
        patch("farna.auth.key_lifecycle.run_key_lifecycle_automation", new=run),
        patch("farna.core.system_audit_logger.append_system_audit_event", new=AsyncMock()) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert run.await_count == 2
    assert audit.await_count == 0
    assert totals["errors"] == 1
    assert totals["organisations"] == 2


async def test_key_lifecycle_automation_cron_skips_audit_when_no_actions() -> None:
    import farna.core.saq_worker as sw

    org_a = uuid.uuid4()
    result = MagicMock()
    result.has_actions = False
    result.summary.return_value = {
        "rotated": 0,
        "expiry_notices": 0,
        "orphaned_keys_found": 0,
        "orphaned_keys_revoked": 0,
    }

    with (
        patch.object(sw, "_make_system_session_factory", return_value=_FakeFactory([org_a])),
        patch("farna.auth.key_lifecycle.run_key_lifecycle_automation", new=AsyncMock(return_value=result)),
        patch("farna.core.system_audit_logger.append_system_audit_event", new=AsyncMock()) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert audit.await_count == 0
    assert totals["rotated"] == 0
    assert totals["organisations"] == 1
