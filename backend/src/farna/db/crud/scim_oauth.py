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


def account_may_mint(account: Account | None) -> bool:
    """Whether *account* may hold SCIM client credentials right now.

    SCIM writes accounts across the whole install, so only an active system
    administrator may, and a break-glass account never may.
    """
    return account is not None and account.active and account.is_system_admin and not account.is_break_glass


async def get_accounts(session: AsyncSession, account_ids: set[uuid.UUID]) -> dict[uuid.UUID, Account]:
    result = await session.execute(select(Account).where(Account.id.in_(account_ids)))
    return {account.id: account for account in result.scalars()}


async def has_minting_authority(session: AsyncSession, account_id: uuid.UUID | None) -> bool:
    """Re-read the live account row: authority can be withdrawn at any moment."""
    if account_id is None:
        return False
    return account_may_mint((await get_accounts(session, {account_id})).get(account_id))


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
