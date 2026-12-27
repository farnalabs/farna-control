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

from farna.auth import key_lifecycle as key_lifecycle_module
from farna.auth.api_key import (
    MAX_ROTATION_INTERVAL_DAYS,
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
    run_key_lifecycle_sweep,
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
    session.add(Organisation(id=org_id, name=f"Org {label}", slug=f"org-{label}-{org_id.hex[:8]}", status="active"))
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


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _make_expiry_aware(row: OrgApiKey) -> OrgApiKey:
    if row.expires_at is not None and row.expires_at.tzinfo is None:
        row.expires_at = row.expires_at.replace(tzinfo=UTC)
    return row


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


@pytest.mark.parametrize("bad_interval", [0, -1, True, "7", MAX_ROTATION_INTERVAL_DAYS + 1, 10**10])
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


async def test_update_api_key_unchanged_rotation_interval_preserves_due_at(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="policy-rotation-echo")
    now = datetime.now(UTC)
    key, _raw = await _mint(session, org_id=org_id, account_id=owner, name="rotation-echo", rotation_interval_days=7)
    due_at = now - timedelta(days=1)
    key.rotation_due_at = due_at
    await session.flush()

    echoed = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        name="renamed",
        rotation_interval_days=7,
    )

    assert echoed is key
    assert echoed.rotation_interval_days == 7
    assert _aware(echoed.rotation_due_at) == due_at

    changed = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        rotation_interval_days=14,
    )
    assert changed is key
    assert _aware(changed.rotation_due_at) > now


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


async def test_update_api_key_unchanged_expiry_keeps_notice_stamp_and_change_resets(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="policy-expiry-echo")
    now = datetime.now(UTC)
    expiring_at = now + timedelta(days=3)
    key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="expiry-echo-key",
        expires_at=expiring_at,
    )
    stamp = now - timedelta(hours=1)
    key.expiry_notice_sent_at = stamp
    await session.flush()

    # An echo update (rename carrying the stored expiry back) must not reset
    # the notice stamp, so the next sweep does not send a duplicate notice.
    echoed = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        name="renamed-key",
        expires_at=expiring_at,
    )
    assert echoed is key
    assert key.name == "renamed-key"
    assert _aware(key.expiry_notice_sent_at) == stamp
    await session.refresh(key)
    unchanged = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        expires_at=expiring_at,
    )
    assert unchanged is key
    assert _aware(key.expiry_notice_sent_at) == stamp
    duplicate_check = await send_expiry_notices(session, org_id=org_id, now=now)
    assert duplicate_check.count == 0

    # A real expiry change is a new notice window: the stamp resets and the
    # sweep emits one fresh notice.
    moved_expiry = now + timedelta(days=4)
    changed = await update_api_key(
        session,
        key.id,
        org_id,
        actor_account_id=owner,
        actor_role="admin",
        expires_at=moved_expiry,
    )
    assert changed is key
    assert key.expiry_notice_sent_at is None
    assert key.expires_at is not None
    assert key.expires_at.replace(tzinfo=UTC) == moved_expiry
    fresh_notice = await send_expiry_notices(session, org_id=org_id, now=now)
    assert fresh_notice.count == 1
    assert fresh_notice.notices[0].key_id == key.id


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
    fake_session.get = AsyncMock(return_value=None)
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


async def test_run_scheduled_rotation_preserves_long_lifetime_for_human_owner(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation-human-long")
    now = datetime.now(UTC)
    created_at = now - timedelta(days=1)
    expires_at = created_at + timedelta(days=400)
    key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="human-long-key",
        expires_at=expires_at,
        rotation_interval_days=7,
    )
    key.created_at = created_at
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()

    result = await run_scheduled_rotation(session, org_id=org_id, now=now)

    assert result.count == 1
    rotated = result.rotated[0].key
    assert _aware(rotated.expires_at) == now + timedelta(days=400)


async def test_run_scheduled_rotation_clamps_long_lifetime_for_service_owner(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    service = await _seed_account(session, label="rotation-service-long", kind="service")
    await _seed_membership(session, org_id=org_id, account_id=service)
    now = datetime.now(UTC)
    created_at = now - timedelta(days=1)
    key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=service,
        name="service-long-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    key.created_at = created_at
    key.expires_at = created_at + timedelta(days=400)
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()

    result = await run_scheduled_rotation(session, org_id=org_id, now=now)

    assert result.count == 1
    rotated = result.rotated[0].key
    assert _aware(rotated.expires_at) == now + timedelta(days=365)


async def test_run_scheduled_rotation_sweep_delivery_failure_compensates_committed_rotation(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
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
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)

    observed: dict[str, object] = {}

    async def failing_deliver(replacement: OrgApiKey, full_key: str) -> bool:
        # Delivery runs AFTER the rotation commit: a separate session must see
        # the old key revoked and the replacement row durably present.
        async with maker() as check_session, check_session.begin():
            old_row = await check_session.get(OrgApiKey, key.id)
            replacement_row = await check_session.get(OrgApiKey, replacement.id)
            old_revoked = old_row is not None and old_row.revoked_at is not None
            replacement_present = replacement_row is not None
            observed["old_revoked"] = old_revoked
            observed["replacement_present"] = replacement_present
            observed["secret_not_persisted"] = replacement_present and full_key not in str(replacement_row.__dict__)
            observed["secret_shape"] = full_key.startswith("mk_")
        return False

    failed = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=failing_deliver)

    assert failed.rotation.count == 0
    assert observed == {
        "old_revoked": True,
        "replacement_present": True,
        "secret_not_persisted": True,
        "secret_shape": True,
    }
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is None
        assert old_row.revocation_reason is None
        remaining = list((await check_session.execute(select(OrgApiKey).where(OrgApiKey.organisation_id == org_id))).scalars().all())
        assert [row.id for row in remaining] == [key.id]
        _make_expiry_aware(old_row)
        assert await validate_api_key(check_session, raw, org_id) is old_row

    async def succeeding_deliver(replacement: OrgApiKey, full_key: str) -> bool:
        return True

    succeeded = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=succeeding_deliver)

    assert succeeded.rotation.count == 1
    assert succeeded.rotation.rotated[0].key.name == "delivery-key"
    async with maker() as check_session, check_session.begin():
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(check_session, raw, org_id)
        succeeded_row = await check_session.get(OrgApiKey, succeeded.rotation.rotated[0].key.id)
        assert succeeded_row is not None
        _make_expiry_aware(succeeded_row)
        assert (await validate_api_key(check_session, succeeded.rotation.rotated[0].full_key, org_id)) is succeeded_row


async def test_run_key_lifecycle_sweep_later_key_failure_keeps_earlier_rotation(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="rotation-later-failure")
    now = datetime.now(UTC)
    first_key, first_raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="first-due-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    second_key, second_raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="second-due-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    first_key.rotation_due_at = now - timedelta(days=2)
    second_key.rotation_due_at = now - timedelta(days=1)
    await session.flush()
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)
    real_create = key_lifecycle_module.create_api_key
    calls = {"count": 0}

    async def flaky_create(db_session: AsyncSession, **kwargs: object) -> tuple[OrgApiKey, str]:
        calls["count"] += 1
        if calls["count"] == 1:
            return await real_create(db_session, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("second key rotation failed")

    async def deliver_ok(replacement: OrgApiKey, full_key: str) -> bool:
        return True

    with patch.object(key_lifecycle_module, "create_api_key", new=flaky_create):
        result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_ok)

    assert calls["count"] == 2
    assert result.rotation.count == 1
    rotated = result.rotation.rotated[0]
    async with maker() as check_session, check_session.begin():
        rotated_old = await check_session.get(OrgApiKey, rotated.old_key_id)
        assert rotated_old is not None
        assert rotated_old.revoked_at is not None
        assert rotated_old.revocation_reason == REVOCATION_REASON_KEY_ROTATION
        remaining_old = second_key if rotated.old_key_id == first_key.id else first_key
        remaining_raw = second_raw if rotated.old_key_id == first_key.id else first_raw
        failed_old = await check_session.get(OrgApiKey, remaining_old.id)
        assert failed_old is not None
        assert failed_old.revoked_at is None
        _make_expiry_aware(failed_old)
        assert await validate_api_key(check_session, remaining_raw, org_id) is failed_old
        rotated_replacement = await check_session.get(OrgApiKey, rotated.key.id)
        assert rotated_replacement is not None
        _make_expiry_aware(rotated_replacement)
        assert (await validate_api_key(check_session, rotated.full_key, org_id)) is rotated_replacement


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


async def test_deliver_rotated_key_email_live_break_glass_owner_gets_own_secret(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    live_break_glass = await _seed_account(
        session,
        label="delivery-live-break-glass",
        is_break_glass=True,
        break_glass_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    await _seed_membership(session, org_id=org_id, account_id=live_break_glass)
    key, full_key = await _mint(session, org_id=org_id, account_id=live_break_glass, name="live-break-glass-key")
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
    account = await session.get(Account, live_break_glass)
    assert account is not None
    assert sender.call_args.args[1] == [account.email]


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


async def test_send_expiry_notices_routes_denied_break_glass_owner_to_admin(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    denied_break_glass = await _seed_account(
        session,
        label="expiry-denied-break-glass-owner",
        is_break_glass=True,
        break_glass_expires_at=now - timedelta(hours=1),
    )
    await _seed_membership(session, org_id=org_id, account_id=denied_break_glass)
    denied_key, _ = await _mint(
        session,
        org_id=org_id,
        account_id=denied_break_glass,
        name="denied-break-glass-owner-key",
        expires_at=now + timedelta(days=1),
    )

    result = await send_expiry_notices(session, org_id=org_id, now=now)

    assert result.count == 1
    assert result.notices[0].key_id == denied_key.id
    assert result.notices[0].scope == "admin"
    assert result.notices[0].target_user_id is None


def test_is_live_human_owner_rejects_decommissioned_and_denied_break_glass() -> None:
    now = datetime.now(UTC)
    membership = SimpleNamespace(deactivated_at=None)
    base_account = {
        "kind": "human",
        "decommissioned_at": None,
        "active": True,
        "is_break_glass": False,
        "break_glass_expires_at": None,
        "break_glass_deactivated_at": None,
    }
    assert key_lifecycle_module._is_live_human_owner(SimpleNamespace(**base_account), membership, now=now) is True
    decommissioned = {**base_account, "decommissioned_at": now - timedelta(days=1)}
    assert key_lifecycle_module._is_live_human_owner(SimpleNamespace(**decommissioned), membership, now=now) is False
    denied_break_glass = {
        **base_account,
        "is_break_glass": True,
        "break_glass_expires_at": now - timedelta(hours=1),
    }
    assert key_lifecycle_module._is_live_human_owner(SimpleNamespace(**denied_break_glass), membership, now=now) is False
    live_break_glass = {
        **base_account,
        "is_break_glass": True,
        "break_glass_expires_at": now + timedelta(hours=1),
    }
    assert key_lifecycle_module._is_live_human_owner(SimpleNamespace(**live_break_glass), membership, now=now) is True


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


async def test_orphaned_key_report_per_field_provenance_matches_emitted_fields(session: AsyncSession) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    active_owner = await _seed_owner(session, org_id, label="provenance-active")
    deactivated_owner = await _seed_owner(
        session,
        org_id,
        label="provenance-deactivated",
        membership_deactivated_at=now - timedelta(days=1),
    )
    deactivated_account = await session.get(Account, deactivated_owner)
    assert deactivated_account is not None
    deactivated_account.last_login = now - timedelta(days=2)
    await _mint(session, org_id=org_id, account_id=active_owner, name="provenance-active-key", expires_at=now + timedelta(days=30))
    orphan_key, _orphan_raw = await _mint(
        session,
        org_id=org_id,
        account_id=deactivated_owner,
        name="provenance-orphan-key",
        expires_at=now + timedelta(days=30),
    )
    orphan_key.last_used_at = now - timedelta(hours=3)
    missing_account_key, _missing_raw = await _mint(
        session,
        org_id=org_id,
        account_id=uuid.uuid4(),
        name="provenance-missing-account-key",
        expires_at=now + timedelta(days=30),
    )
    await session.flush()

    report = await build_orphaned_key_report(session, org_id=org_id, now=now)

    expected_report_classes = {
        "organisation_id": "observed",
        "generated_at": "observed",
        "keys_evaluated": "observed",
        "active_identities": "observed",
        "orphaned_keys": "derived",
        "reconciled_active_keys": "derived",
    }
    report_by_field = {record.field: record for record in report.provenance}
    assert {field: record.provenance_class.value for field, record in report_by_field.items()} == expected_report_classes
    assert report_by_field["orphaned_keys"].method == "reconcile_key_owners_against_active_identities"
    assert report_by_field["reconciled_active_keys"].method == "reconcile_key_owners_against_active_identities"
    assert set(report.to_dict()) - {"provenance"} == set(report_by_field)

    by_name = {entry.name: entry for entry in report.orphaned_keys}
    expected_entry_classes = {
        "key_id": "observed",
        "name": "observed",
        "role": "observed",
        "scope": "observed",
        "lookup_prefix": "derived",
        "owner_account_id": "observed",
        "owner_display_name": "observed",
        "owner_kind": "observed",
        "identity_state": "derived",
        "expires_at": "observed",
        "last_used_at": "observed",
    }
    observed_entry = by_name["provenance-orphan-key"]
    observed_records = {record.field: record for record in observed_entry.field_provenance}
    assert {field: record.provenance_class.value for field, record in observed_records.items()} == expected_entry_classes
    assert observed_records["lookup_prefix"].method == "mask_api_key_lookup_prefix"
    assert observed_records["identity_state"].method == "reconcile_key_owner_against_account_and_org_membership"
    assert set(observed_entry.to_dict()) - {"field_provenance"} == set(observed_records)

    missing_entry = by_name["provenance-missing-account-key"]
    missing_records = {record.field: record for record in missing_entry.field_provenance}
    expected_missing_classes = dict(expected_entry_classes)
    expected_missing_classes["owner_display_name"] = "unavailable"
    expected_missing_classes["owner_kind"] = "unavailable"
    expected_missing_classes["last_used_at"] = "unavailable"
    assert {field: record.provenance_class.value for field, record in missing_records.items()} == expected_missing_classes
    for unavailable_field in ("owner_display_name", "owner_kind", "last_used_at"):
        assert missing_records[unavailable_field].reason
        assert missing_records[unavailable_field].value is None
    assert set(missing_entry.to_dict()) - {"field_provenance"} == set(missing_records)

    all_fields = set(report_by_field) | set(observed_records) | set(missing_records)
    assert "last_login" not in all_fields
    assert "owner.last_login" not in all_fields
    assert missing_entry.key_id == missing_account_key.id


def test_entry_provenance_marks_missing_expiry_unavailable() -> None:
    key = SimpleNamespace(
        id=uuid.uuid4(),
        name="no-expiry",
        role="operator",
        scope="org",
        lookup_prefix="abcd1234",
        account_id=uuid.uuid4(),
        expires_at=None,
        last_used_at=None,
    )
    records = {record.field: record for record in key_lifecycle_module._entry_provenance(key, None, "missing_account")}
    assert records["expires_at"].provenance_class.value == "unavailable"
    assert records["expires_at"].reason
    assert records["last_used_at"].provenance_class.value == "unavailable"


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


async def test_run_key_lifecycle_sweep_orders_orphan_rotation_and_notices(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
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
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def deliver_ok(replacement: OrgApiKey, full_key: str) -> bool:
        return True

    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_ok)

    assert result.orphan_reconciliation.revoked_count == 1
    async with maker() as check_session, check_session.begin():
        orphan_row = await check_session.get(OrgApiKey, orphan_key.id)
        assert orphan_row is not None
        assert orphan_row.revoked_at is not None
        assert orphan_row.revocation_reason == REVOCATION_REASON_ACCOUNT_DECOMMISSIONED
    assert result.rotation.count == 1
    assert result.rotation.rotated[0].key.name == "active-rotating"
    assert result.expiry_notices.count == 0
    assert result.has_actions is True
    summary = result.summary()
    assert summary["rotated"] == 1
    assert summary["orphaned_keys_revoked"] == 1
    assert "full_key" not in summary


async def test_run_key_lifecycle_sweep_empty_org_has_no_actions(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id = await _seed_org(session)
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)
    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=datetime.now(UTC))
    assert result.has_actions is False
    assert result.summary()["rotated"] == 0


async def test_run_key_lifecycle_sweep_delivers_rotated_keys_after_commit(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="automation-delivery")
    owner_account = await session.get(Account, owner)
    assert owner_account is not None
    owner_email = owner_account.email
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
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings = SimpleNamespace(smtp_host="smtp.example")

    with (
        patch("farna.settings.get_settings", return_value=settings),
        patch("farna.core.email_service.send_email", return_value=True) as send_email,
    ):
        result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now)

    assert result.rotation.count == 1
    assert send_email.call_count == 1
    assert send_email.call_args.args[1] == [owner_email]
    assert result.rotation.rotated[0].key.rotation_due_at == now + timedelta(days=7)
    replacement_id = result.rotation.rotated[0].key.id
    async with maker() as check_session, check_session.begin():
        persisted = await check_session.get(OrgApiKey, replacement_id)
        assert persisted is not None
        assert persisted.rotation_due_at is not None
        assert _aware(persisted.rotation_due_at) == now + timedelta(days=7)
    second = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now + timedelta(minutes=1))
    assert second.rotation.count == 0
    assert send_email.call_count == 1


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
        patch("farna.auth.key_lifecycle.run_key_lifecycle_sweep", new=AsyncMock(return_value=result)) as run,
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
    assert run.await_args.kwargs["org_id"] == org_b


async def test_key_lifecycle_automation_cron_audit_failure_does_not_undo_delivered_rotation(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    import farna.core.saq_worker as sw

    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label="cron-audit-failure")
    now = datetime.now(UTC)
    key, raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name="audit-failure-key",
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)

    with (
        patch.object(sw, "_make_system_session_factory", return_value=maker),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(smtp_host="smtp.example")),
        patch("farna.auth.key_lifecycle._send_rotated_key_email", new=AsyncMock(return_value=True)) as deliver,
        patch(
            "farna.core.system_audit_logger.append_system_audit_event",
            new=AsyncMock(side_effect=RuntimeError("audit down")),
        ) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert totals["rotated"] == 1
    assert totals["errors"] == 1
    assert deliver.await_count == 1
    assert audit.await_count == 1
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None
        assert old_row.revocation_reason == REVOCATION_REASON_KEY_ROTATION
        live_rows = list(
            (
                await check_session.execute(
                    select(OrgApiKey).where(
                        OrgApiKey.organisation_id == org_id,
                        OrgApiKey.revoked_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(live_rows) == 1
        assert live_rows[0].name == "audit-failure-key"
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(check_session, raw, org_id)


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
        patch("farna.auth.key_lifecycle.run_key_lifecycle_sweep", new=run),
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
        patch("farna.auth.key_lifecycle.run_key_lifecycle_sweep", new=AsyncMock(return_value=result)),
        patch("farna.core.system_audit_logger.append_system_audit_event", new=AsyncMock()) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert audit.await_count == 0
    assert totals["rotated"] == 0
    assert totals["organisations"] == 1


# ---------------------------------------------------------------------------
# Sweep failure-path coverage (commit/delivery/compensation/finalize edge cases)
# ---------------------------------------------------------------------------


class _ScalarRowsResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarRowsResult:
        return self

    def all(self) -> list[object]:
        return self._rows


class _SingleRowSession:
    def __init__(self, row: object) -> None:
        self._row = row

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def begin(self) -> _SingleRowSession:
        return self

    async def execute(self, _stmt: object) -> _ScalarRowsResult:
        return _ScalarRowsResult([self._row])


class _SingleRowFactory:
    def __init__(self, row: object) -> None:
        self._row = row

    def __call__(self) -> _SingleRowSession:
        return _SingleRowSession(self._row)


class _RaisingSessionFactory:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def __call__(self) -> object:
        raise self._exc


async def _seed_due_key(
    session: AsyncSession,
    *,
    label: str,
    name: str = "sweep-edge-key",
) -> tuple[uuid.UUID, OrgApiKey, str]:
    org_id = await _seed_org(session)
    owner = await _seed_owner(session, org_id, label=label)
    now = datetime.now(UTC)
    key, raw = await _mint(
        session,
        org_id=org_id,
        account_id=owner,
        name=name,
        expires_at=now + timedelta(days=30),
        rotation_interval_days=7,
    )
    key.rotation_due_at = now - timedelta(days=1)
    await session.flush()
    await session.commit()
    return org_id, key, raw


async def test_sweep_commit_rotation_returns_none_for_missing_or_malformed_key(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, _key, _raw = await _seed_due_key(session, label="missing-row")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    missing = await key_lifecycle_module._commit_rotation_for_key(
        maker,
        org_id=org_id,
        key_id=uuid.uuid4(),
        moment=now,
    )
    assert missing is None
    skipped = await key_lifecycle_module._rotate_one_due_key(
        maker,
        org_id=org_id,
        key_id=uuid.uuid4(),
        moment=now,
        deliver=AsyncMock(return_value=True),
    )
    assert skipped is None

    malformed_row = SimpleNamespace(id=uuid.uuid4(), rotation_interval_days=None, rotation_due_at=None, created_at=now)
    malformed = await key_lifecycle_module._commit_rotation_for_key(
        _SingleRowFactory(malformed_row),
        org_id=org_id,
        key_id=uuid.uuid4(),
        moment=now,
    )
    assert malformed is None


async def test_sweep_compensation_skipped_when_old_key_state_changed(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, raw = await _seed_due_key(session, label="comp-skip", name="comp-skip-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    async def deliver_after_foreign_revocation(replacement: OrgApiKey, full_key: str) -> bool:
        async with maker() as foreign_session, foreign_session.begin():
            old_row = await foreign_session.get(OrgApiKey, key.id)
            assert old_row is not None
            old_row.revocation_reason = "operator"
        return False

    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_after_foreign_revocation)

    assert result.rotation.count == 0
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None
        assert old_row.revocation_reason == "operator"
        keys = list((await check_session.execute(select(OrgApiKey).where(OrgApiKey.organisation_id == org_id))).scalars().all())
        assert len(keys) == 2
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(check_session, raw, org_id)


async def test_sweep_compensation_keeps_already_revoked_replacement(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, raw = await _seed_due_key(session, label="comp-revoked-replacement", name="comp-revoked-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    async def deliver_after_replacement_revoked(replacement: OrgApiKey, full_key: str) -> bool:
        async with maker() as foreign_session, foreign_session.begin():
            replacement_row = await foreign_session.get(OrgApiKey, replacement.id)
            assert replacement_row is not None
            replacement_row.revoked_at = datetime.now(UTC)
            replacement_row.revocation_reason = "operator"
        return False

    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_after_replacement_revoked)

    assert result.rotation.count == 0
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is None
        kept = list((await check_session.execute(select(OrgApiKey).where(OrgApiKey.organisation_id == org_id))).scalars().all())
        assert len(kept) == 2
        revoked_replacement = next(row for row in kept if row.id != key.id)
        assert revoked_replacement.revoked_at is not None
        _make_expiry_aware(old_row)
        assert await validate_api_key(check_session, raw, org_id) is old_row


async def test_compensation_failure_paths_log_and_propagate_cancel() -> None:
    now = datetime.now(UTC)
    await key_lifecycle_module._compensate_failed_delivery(
        _RaisingSessionFactory(RuntimeError("db down")),
        org_id=uuid.uuid4(),
        old_key_id=uuid.uuid4(),
        replacement_id=uuid.uuid4(),
        moment=now,
    )
    with pytest.raises(asyncio.CancelledError):
        await key_lifecycle_module._compensate_failed_delivery(
            _RaisingSessionFactory(asyncio.CancelledError()),
            org_id=uuid.uuid4(),
            old_key_id=uuid.uuid4(),
            replacement_id=uuid.uuid4(),
            moment=now,
        )


async def test_sweep_delivery_exception_compensates(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, raw = await _seed_due_key(session, label="delivery-exception", name="delivery-exception-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    async def deliver_raises(replacement: OrgApiKey, full_key: str) -> bool:
        raise RuntimeError("delivery blew up")

    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_raises)

    assert result.rotation.count == 0
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is None
        keys = list((await check_session.execute(select(OrgApiKey).where(OrgApiKey.organisation_id == org_id))).scalars().all())
        assert [row.id for row in keys] == [key.id]
        _make_expiry_aware(old_row)
        assert await validate_api_key(check_session, raw, org_id) is old_row


async def test_sweep_delivery_cancellation_leaves_rotation_pending_and_propagates(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, raw = await _seed_due_key(session, label="delivery-cancel", name="delivery-cancel-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    replacement_ids: list[uuid.UUID] = []

    async def deliver_cancelled(replacement: OrgApiKey, full_key: str) -> bool:
        replacement_ids.append(replacement.id)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_cancelled)

    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None
        assert old_row.revocation_reason == REVOCATION_REASON_KEY_ROTATION
        keys = list((await check_session.execute(select(OrgApiKey).where(OrgApiKey.organisation_id == org_id))).scalars().all())
        assert len(keys) == 2
        replacement_row = next(row for row in keys if row.id != key.id)
        assert replacement_row.revoked_at is None
        assert replacement_row.id in replacement_ids
        assert replacement_row.rotation_due_at is not None
        assert _aware(replacement_row.rotation_due_at) == now
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(check_session, raw, org_id)


async def test_rotate_one_due_key_propagates_commit_cancellation(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    with (
        patch.object(
            key_lifecycle_module,
            "_commit_rotation_for_key",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await key_lifecycle_module._rotate_one_due_key(
            maker,
            org_id=uuid.uuid4(),
            key_id=uuid.uuid4(),
            moment=datetime.now(UTC),
            deliver=AsyncMock(return_value=True),
        )


async def test_sweep_finalize_failure_leaves_rotation_committed_and_logged(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, _raw = await _seed_due_key(session, label="finalize-failure", name="finalize-failure-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    async def deliver_then_revoke_replacement(replacement: OrgApiKey, full_key: str) -> bool:
        async with maker() as change_session, change_session.begin():
            replacement_row = await change_session.get(OrgApiKey, replacement.id)
            assert replacement_row is not None
            replacement_row.revoked_at = datetime.now(UTC)
            replacement_row.revocation_reason = "operator"
        return True

    result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_then_revoke_replacement)

    assert result.rotation.count == 1
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None
        replacement_row = await check_session.get(OrgApiKey, result.rotation.rotated[0].key.id)
        assert replacement_row is not None
        assert replacement_row.revoked_at is not None


async def test_sweep_finalize_cancellation_propagates(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, _raw = await _seed_due_key(session, label="finalize-cancel", name="finalize-cancel-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    async def deliver_ok(replacement: OrgApiKey, full_key: str) -> bool:
        return True

    with (
        patch.object(
            key_lifecycle_module,
            "_finalize_delivered_rotation",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await run_key_lifecycle_sweep(maker, org_id=org_id, now=now, deliver=deliver_ok)

    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None


async def test_make_email_delivery_rejects_missing_or_foreign_replacement(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, _raw = await _seed_due_key(session, label="email-delivery-guard", name="email-guard-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    delivery = key_lifecycle_module._make_email_delivery(maker, org_id=org_id)

    missing_target = SimpleNamespace(id=uuid.uuid4())
    assert await delivery(missing_target, "mk_never_sent") is False  # type: ignore[arg-type]

    foreign_org_delivery = key_lifecycle_module._make_email_delivery(maker, org_id=uuid.uuid4())
    assert await foreign_org_delivery(key, "mk_never_sent") is False


async def test_key_lifecycle_sweep_notice_failure_preserves_committed_rotation_and_cron_audit(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    import farna.core.saq_worker as sw

    org_id, key, raw = await _seed_due_key(session, label="notice-stage-fail", name="notice-stage-fail-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    with (
        patch.object(sw, "_make_system_session_factory", return_value=maker),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(smtp_host="smtp.example")),
        patch("farna.auth.key_lifecycle._send_rotated_key_email", new=AsyncMock(return_value=True)),
        patch("farna.auth.key_lifecycle.send_expiry_notices", new=AsyncMock(side_effect=RuntimeError("notices down"))),
        patch("farna.core.system_audit_logger.append_system_audit_event", new=AsyncMock()) as audit,
    ):
        totals = await sw.key_lifecycle_automation({})

    assert totals["rotated"] == 1
    assert totals["errors"] == 1
    assert audit.await_count == 1
    assert audit.await_args.kwargs["payload_json"]["failed_stages"] == ["expiry_notices"]
    async with maker() as check_session, check_session.begin():
        old_row = await check_session.get(OrgApiKey, key.id)
        assert old_row is not None
        assert old_row.revoked_at is not None
        with pytest.raises(ApiKeyInvalidError):
            await validate_api_key(check_session, raw, org_id)


async def test_key_lifecycle_sweep_rotation_stage_failure_preserves_orphan_revocation(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id = await _seed_org(session)
    now = datetime.now(UTC)
    orphan_owner = await _seed_owner(
        session,
        org_id,
        label="rotation-stage-orphan",
        membership_deactivated_at=now - timedelta(days=1),
    )
    orphan_key, _raw = await _mint(
        session,
        org_id=org_id,
        account_id=orphan_owner,
        name="rotation-stage-orphan-key",
        expires_at=now + timedelta(days=30),
    )
    await session.flush()
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)

    with patch.object(
        key_lifecycle_module,
        "_sweep_scheduled_rotation",
        new=AsyncMock(side_effect=RuntimeError("rotation stage down")),
    ):
        result = await run_key_lifecycle_sweep(maker, org_id=org_id, now=now)

    assert result.orphan_reconciliation.revoked_count == 1
    assert result.rotation.count == 0
    assert result.failed_stages == ("rotation",)
    assert result.summary()["failed_stages"] == ["rotation"]
    async with maker() as check_session, check_session.begin():
        orphan_row = await check_session.get(OrgApiKey, orphan_key.id)
        assert orphan_row is not None
        assert orphan_row.revoked_at is not None


async def test_key_lifecycle_sweep_propagates_stage_cancellations(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id = await _seed_org(session)
    await session.commit()
    maker = async_sessionmaker(engine, expire_on_commit=False)

    with (
        patch.object(
            key_lifecycle_module,
            "_sweep_scheduled_rotation",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await run_key_lifecycle_sweep(maker, org_id=org_id, now=datetime.now(UTC))

    with (
        patch.object(
            key_lifecycle_module,
            "send_expiry_notices",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await run_key_lifecycle_sweep(maker, org_id=org_id, now=datetime.now(UTC))


async def test_make_email_delivery_handles_disabled_smtp_and_no_recipients(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    org_id, key, _raw = await _seed_due_key(session, label="email-delivery-disabled", name="email-disabled-key")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    delivery = key_lifecycle_module._make_email_delivery(maker, org_id=org_id)

    with patch("farna.settings.get_settings", return_value=SimpleNamespace(smtp_host="")):
        disabled = await delivery(key, "mk_never_sent")
    assert disabled is False

    enabled = SimpleNamespace(smtp_host="smtp.example")
    with (
        patch("farna.settings.get_settings", return_value=enabled),
        patch.object(key_lifecycle_module, "_rotation_recipients", new=AsyncMock(return_value=[])),
    ):
        no_recipients = await delivery(key, "mk_never_sent")
    assert no_recipients is False


async def test_key_lifecycle_automation_cron_propagates_sweep_cancellation() -> None:
    import farna.core.saq_worker as sw

    org_a = uuid.uuid4()
    with patch.object(sw, "_make_system_session_factory", return_value=_FakeFactory([org_a])), patch("farna.auth.key_lifecycle.run_key_lifecycle_sweep", new=AsyncMock(side_effect=asyncio.CancelledError())), pytest.raises(asyncio.CancelledError):
        await sw.key_lifecycle_automation({})


async def test_key_lifecycle_automation_cron_propagates_audit_cancellation() -> None:
    import farna.core.saq_worker as sw

    org_a = uuid.uuid4()
    result = MagicMock()
    result.has_actions = True
    result.summary.return_value = {
        "rotated": 0,
        "expiry_notices": 0,
        "orphaned_keys_found": 0,
        "orphaned_keys_revoked": 0,
    }
    with (
        patch.object(sw, "_make_system_session_factory", return_value=_FakeFactory([org_a])),
        patch("farna.auth.key_lifecycle.run_key_lifecycle_sweep", new=AsyncMock(return_value=result)),
        patch(
            "farna.core.system_audit_logger.append_system_audit_event",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await sw.key_lifecycle_automation({})
