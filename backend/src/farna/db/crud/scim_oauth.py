"""CRUD for SCIM OAuth client-credentials clients.

Every function takes the organisation explicitly and filters on it in addition
to row level security.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.scim_oauth import generate_client_id, generate_client_secret, hash_client_secret
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.scim_oauth_client import ScimOAuthClient


async def create_scim_client(session: AsyncSession, *, org_id: uuid.UUID, name: str, created_by: uuid.UUID) -> tuple[ScimOAuthClient, str]:
    """Create a client; return it with the raw secret, which is never stored."""
    secret = generate_client_secret()
    client = ScimOAuthClient(
        organisation_id=org_id,
        client_id=generate_client_id(),
        client_secret_hash=hash_client_secret(secret),
        name=name,
        generation=1,
        account_id=created_by,
    )
    session.add(client)
    await session.flush()
    await session.refresh(client)
    return client, secret


async def list_scim_clients(session: AsyncSession, org_id: uuid.UUID) -> list[ScimOAuthClient]:
    result = await session.execute(select(ScimOAuthClient).where(ScimOAuthClient.organisation_id == org_id).order_by(ScimOAuthClient.created_at.desc()))
    return list(result.scalars())


async def get_scim_client_by_client_id(session: AsyncSession, org_id: uuid.UUID, client_id: str) -> ScimOAuthClient | None:
    result = await session.execute(select(ScimOAuthClient).where(ScimOAuthClient.organisation_id == org_id, ScimOAuthClient.client_id == client_id))
    return result.scalar_one_or_none()


async def _get_for_update(session: AsyncSession, org_id: uuid.UUID, row_id: uuid.UUID) -> ScimOAuthClient | None:
    result = await session.execute(select(ScimOAuthClient).where(ScimOAuthClient.organisation_id == org_id, ScimOAuthClient.id == row_id).with_for_update())
    return result.scalar_one_or_none()


async def get_accounts(session: AsyncSession, account_ids: set[uuid.UUID]) -> dict[uuid.UUID, Account]:
    result = await session.execute(select(Account).where(Account.id.in_(account_ids)))
    return {account.id: account for account in result.scalars()}


async def minting_authorised(session: AsyncSession, org_id: uuid.UUID, account_ids: set[uuid.UUID]) -> set[uuid.UUID]:
    """Which of *account_ids* may hold SCIM client credentials of *org_id* right now.

    SCIM writes accounts across the whole install, so only an active system
    administrator may, never a break-glass account, and only while they hold a
    live admin membership of the client's organisation: ordinary offboarding
    tombstones that membership and leaves the account itself untouched. Read
    live every time, because authority can be withdrawn at any moment. The
    caller sets the organisation RLS context.
    """
    result = await session.execute(
        select(Account.id)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            Account.id.in_(account_ids),
            Account.active.is_(True),
            Account.is_system_admin.is_(True),
            Account.is_break_glass.is_(False),
            OrgMembership.organisation_id == org_id,
            OrgMembership.role == "admin",
            OrgMembership.deactivated_at.is_(None),
        )
    )
    return set(result.scalars())


async def has_minting_authority(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID | None) -> bool:
    if account_id is None:
        return False
    return account_id in await minting_authorised(session, org_id, {account_id})


async def rotate_scim_client(session: AsyncSession, *, org_id: uuid.UUID, row_id: uuid.UUID, rotated_by: uuid.UUID) -> tuple[ScimOAuthClient, str] | None:
    """Replace the secret and bump the generation. ``None`` if absent or revoked.

    Whoever rotates now holds the secret, so the client is backed by their
    authority from here on.
    """
    client = await _get_for_update(session, org_id, row_id)
    if client is None or client.revoked_at is not None:
        return None
    secret = generate_client_secret()
    client.client_secret_hash = hash_client_secret(secret)
    client.generation += 1
    client.account_id = rotated_by
    client.secret_rotated_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(client)
    return client, secret


async def has_live_scim_client(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Whether *org_id* has a non-revoked client backed by an authorised minter.

    Mirrors the token endpoint's bar: a revoked client issues nothing, and a
    client whose minter lost minting authority cannot issue either, so neither
    constitutes SCIM operating for the organisation.
    """
    result = await session.execute(
        select(ScimOAuthClient.account_id).where(
            ScimOAuthClient.organisation_id == org_id,
            ScimOAuthClient.revoked_at.is_(None),
            ScimOAuthClient.account_id.is_not(None),
        )
    )
    account_ids = {account_id for account_id in result.scalars() if account_id is not None}
    if not account_ids:
        return False
    return bool(await minting_authorised(session, org_id, account_ids))


async def revoke_scim_client(session: AsyncSession, *, org_id: uuid.UUID, row_id: uuid.UUID) -> ScimOAuthClient | None:
    """Revoke a client. ``None`` if absent; an already-revoked one is unchanged."""
    client = await _get_for_update(session, org_id, row_id)
    if client is None:
        return None
    if client.revoked_at is None:
        client.revoked_at = datetime.now(UTC)
        await session.flush()
        await session.refresh(client)
    return client
