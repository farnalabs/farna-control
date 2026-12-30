"""ADR 070 §5: the credential-scope GUC is transaction-local and isolated.

Runs against the real Postgres testcontainer as a NON-superuser role. Proves
``set_rls_credential_scope`` uses ``is_local=true`` (the value is gone after
COMMIT) and that the bootstrap grant/clear path never sets it.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.db.rls import (
    CREDENTIAL_SCOPE_GUC,
    CREDENTIAL_SCOPE_ORG,
    clear_rls_bootstrap_context,
    set_rls_bootstrap_context,
    set_rls_credential_scope,
    set_rls_org,
)

pytestmark = pytest.mark.integration

_ORG_ID = uuid.uuid4()


async def _current_setting(session: AsyncSession, name: str) -> object:
    result = await session.execute(text("SELECT current_setting(:name, true)"), {"name": name})
    return result.scalar()


async def test_credential_scope_is_transaction_local(app_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session:
        async with session.begin():
            await set_rls_org(session, _ORG_ID)
            await set_rls_credential_scope(session, CREDENTIAL_SCOPE_ORG)
            inside = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        assert inside == CREDENTIAL_SCOPE_ORG

        async with session.begin():
            after_commit = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        assert after_commit in ("", None)


async def test_bootstrap_clear_path_never_sets_the_credential_scope(app_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        await set_rls_bootstrap_context(session)
        bootstrap_set = await _current_setting(session, "app.bootstrap_context")
        await clear_rls_bootstrap_context(session)
        credential_scope = await _current_setting(session, CREDENTIAL_SCOPE_GUC)
        bootstrap_cleared = await _current_setting(session, "app.bootstrap_context")

    assert bootstrap_set == "true"
    assert credential_scope in ("", None)
    assert bootstrap_cleared == "false"
