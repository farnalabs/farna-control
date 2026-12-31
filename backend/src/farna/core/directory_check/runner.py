"""Run one directory check: load, read the directory, compare, record.

The provider is called outside any database transaction. Every failure records
a fixed error code and leaves the run ``failed`` with no findings, so a failed
read can never look like "in sync".
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Final

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.secret_storage import SecretStorageError, decode_stored_secret_scoped
from farna.core.directory_check.base import (
    PROVIDER_OKTA,
    ClientFactory,
    DirectoryError,
    DirectoryProvider,
    default_client_factory,
)
from farna.core.directory_check.compare import Comparison, LinkedTeam, LocalAccount, compare
from farna.core.directory_check.entra import EntraDirectory
from farna.core.directory_check.okta import OktaDirectory
from farna.db.crud import directory_check as crud
from farna.db.models.account import KIND_HUMAN, Account
from farna.db.models.directory_check import DirectoryConnection
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import set_rls_org
from farna.settings import get_settings

_log = logging.getLogger(__name__)

JOB_FUNCTION: Final[str] = "farna.core.saq_worker.execute_directory_check"
JOB_TIMEOUT_SECONDS: Final[int] = 600
#: Shorter than the job timeout, so an over-long read is recorded as a failure.
READ_DEADLINE_SECONDS: Final[float] = 540.0


@dataclass(frozen=True, slots=True)
class _Inputs:
    provider: DirectoryProvider
    match_attribute: str
    accounts: list[LocalAccount]
    teams: list[LinkedTeam]


def build_provider(connection: DirectoryConnection, credential: str, client_factory: ClientFactory) -> DirectoryProvider:
    if connection.provider == PROVIDER_OKTA:
        return OktaDirectory(domain=connection.domain or "", client_id=connection.client_id, private_key=credential, key_id=connection.key_id, client_factory=client_factory)
    return EntraDirectory(tenant_id=connection.tenant_id or "", client_id=connection.client_id, client_secret=credential, client_factory=client_factory)


async def _load_teams(session: AsyncSession, org_id: uuid.UUID) -> list[LinkedTeam]:
    groups: dict[uuid.UUID, list[str]] = {}
    for link in await crud.list_group_links(session, org_id):
        groups.setdefault(link.team_id, []).append(link.group_id)
    teams = (await session.execute(select(Team.id, Team.name).where(Team.organisation_id == org_id, Team.id.in_(groups), Team.deleted_at.is_(None)))).all()
    members: dict[uuid.UUID, set[uuid.UUID]] = {}
    rows = await session.execute(select(TeamMembership.team_id, TeamMembership.account_id).where(TeamMembership.organisation_id == org_id, TeamMembership.team_id.in_(groups)))
    for team_id, account_id in rows.all():
        members.setdefault(team_id, set()).add(account_id)
    return [LinkedTeam(team_id=team_id, name=name, group_ids=tuple(groups[team_id]), member_ids=frozenset(members.get(team_id, ()))) for team_id, name in teams]


async def _load_accounts(session: AsyncSession, org_id: uuid.UUID) -> list[LocalAccount]:
    """Active human members. Break-glass accounts are local by design and left out."""
    rows = await session.execute(
        select(Account.id, Account.email, Account.display_name, OrgMembership.scim_external_id)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.organisation_id == org_id,
            OrgMembership.deactivated_at.is_(None),
            Account.active.is_(True),
            Account.kind == KIND_HUMAN,
            Account.is_break_glass.is_(False),
        )
    )
    return [LocalAccount(account_id=a, email=e, display_name=n, scim_external_id=x) for a, e, n, x in rows.all()]


async def _load(session: AsyncSession, run_id: uuid.UUID, org_id: uuid.UUID, fernet_key: str, client_factory: ClientFactory) -> _Inputs | None:
    """Everything the check needs, or ``None`` when the run is no longer running."""
    if not await crud.is_running(session, org_id, run_id):
        return None
    connection = await crud.get_connection(session, org_id)
    if connection is None:
        raise DirectoryError("not_configured")
    teams = await _load_teams(session, org_id)
    if not teams:
        raise DirectoryError("no_group_links")
    try:
        credential = await decode_stored_secret_scoped(session, connection.credential_ciphertext, fernet_key, org_id=org_id)
    except SecretStorageError as exc:
        raise DirectoryError("credential_unreadable") from exc
    provider = build_provider(connection, credential, client_factory)
    return _Inputs(provider=provider, match_attribute=connection.match_attribute, accounts=await _load_accounts(session, org_id), teams=teams)


async def _read_and_compare(inputs: _Inputs) -> Comparison:
    group_ids = sorted({group_id for team in inputs.teams for group_id in team.group_ids})
    try:
        snapshot = await asyncio.wait_for(inputs.provider.fetch(group_ids), READ_DEADLINE_SECONDS)
    except TimeoutError as exc:
        raise DirectoryError("timeout") from exc
    return compare(inputs.accounts, inputs.teams, snapshot, inputs.match_attribute)


async def execute_check(
    factory: Any,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    *,
    fernet_key: str,
    client_factory: ClientFactory = default_client_factory,
) -> str:
    """Run the check to a terminal state and return it (or ``skipped``)."""
    try:
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            inputs = await _load(session, run_id, org_id, fernet_key, client_factory)
        if inputs is None:
            return "skipped"
        result = await _read_and_compare(inputs)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_id)
            updated = await crud.succeed_run(session, org_id, run_id, counts=result.counts, findings=result.findings, truncated=result.truncated)
        if not updated:
            _log.warning("directory_check.skipped_stale", extra={"run_id": str(run_id)})
            return "skipped"
        return "succeeded"
    except DirectoryError as exc:
        _log.warning("directory_check.failed", extra={"run_id": str(run_id), "error_code": exc.code})
        await record_failure(factory, run_id, org_id, exc.code)
    except Exception as exc:
        _log.error(  # NOSONAR python:S8572 - exception text may carry credential material; error_type is recorded instead
            "directory_check.internal_error", extra={"run_id": str(run_id), "error_type": type(exc).__name__}
        )
        await record_failure(factory, run_id, org_id, "internal_error")
    return "failed"


async def record_failure(factory: Any, run_id: uuid.UUID, org_id: uuid.UUID, error_code: str) -> None:
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await crud.fail_run(session, org_id, run_id, error_code)


async def enqueue_check(run_id: uuid.UUID, org_id: uuid.UUID) -> None:
    """Put the check on the runs queue. Raises when it could not be queued."""
    from saq.queue.redis import RedisQueue

    settings = get_settings()
    redis_client = aioredis.from_url(settings.redis_url, socket_connect_timeout=10, socket_timeout=10)
    try:
        await RedisQueue(redis_client, name=settings.saq_runs_queue).enqueue(
            JOB_FUNCTION,
            key=f"directory_check:{run_id}",
            timeout=JOB_TIMEOUT_SECONDS,
            retries=1,
            ttl=300,
            run_id=str(run_id),
            org_id=str(org_id),
        )
    finally:
        with contextlib.suppress(Exception):
            await redis_client.aclose()
