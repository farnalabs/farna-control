"""Real-session route coverage for the SCIM ``emails.value`` filter (FAR-3554).

Runs the REAL ``GET /scim/v2/Users`` route over a real SQLite session so the
stored-email JSON expansion, the fallback and the unassigned guard are executed
through the route, not asserted against a mock. A separate real-Postgres suite
covers the production JSONB branch.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.settings import get_settings
from tests.unit.scim.helpers import AUTH_HEADERS, ORG_ID, make_settings

_ALICE = uuid.UUID("00000000-0000-0000-0000-000000000010")
_BOB = uuid.UUID("00000000-0000-0000-0000-000000000011")
_CAROL = uuid.UUID("00000000-0000-0000-0000-000000000012")
_DANA = uuid.UUID("00000000-0000-0000-0000-000000000013")

_TABLES = [Organisation.__table__, Account.__table__, OrgMembership.__table__, Team.__table__, TeamMembership.__table__]


def _account(account_id: uuid.UUID, email: str, display_name: str) -> Account:
    return Account(
        id=account_id,
        email=email,
        display_name=display_name,
        kind="human",
        auth_provider="local",
        active=True,
        is_break_glass=False,
        preferences={},
    )


def _membership(
    account_id: uuid.UUID,
    *,
    scim_emails: list[dict[str, object]] | None = None,
    scim_unassigned: list[str] | None = None,
) -> OrgMembership:
    return OrgMembership(
        organisation_id=ORG_ID,
        account_id=account_id,
        role="runner",
        scim_emails=scim_emails,
        scim_unassigned=scim_unassigned,
    )


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="SCIM Email Filter Org", slug="scim-email-filter-org"))
        session.add(_account(_ALICE, "alice@example.com", "Alice"))
        session.add(_account(_BOB, "bob@example.com", "Bob"))
        session.add(_account(_CAROL, "carol@example.com", "Carol"))
        session.add(_account(_DANA, "dana@example.com", "Dana"))
        session.add(
            _membership(
                _ALICE,
                scim_emails=[
                    {"value": "alice@example.com", "type": "work", "primary": True},
                    {"value": "alice.home@example.com", "type": "home", "primary": False},
                ],
            )
        )
        session.add(_membership(_BOB, scim_emails=[{"value": "bob.stored@example.com", "type": "work", "primary": True}]))
        session.add(_membership(_CAROL))
        session.add(
            _membership(
                _DANA,
                scim_emails=[{"value": "dana.stored@example.com", "type": "work", "primary": True}],
                scim_unassigned=["emails"],
            )
        )


@pytest.fixture
def email_filter_client(tmp_path: Path) -> Generator[TestClient, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-email-filter.db'}", echo=False)
    seeded = False

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        nonlocal seeded
        if not seeded:
            await _seed(engine)
            seeded = True
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with maker() as session:
            yield session

    overrides = {
        get_settings: lambda: make_settings(),
        get_db_session: override_session,
        _get_engine: lambda: None,
        get_scim_principal: lambda: ScimPrincipal(organisation_id=ORG_ID),
        get_scim_plan_context: lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team")),
    }
    for dependency, provider in overrides.items():
        app.dependency_overrides[dependency] = provider
    try:
        with patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()):
            yield TestClient(app)
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)


def _matched_user_names(client: TestClient, filter_text: str) -> set[str]:
    response = client.get("/scim/v2/Users", params={"filter": filter_text, "count": 100}, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    names = {resource["userName"] for resource in body["Resources"]}
    assert body["totalResults"] == len(names)
    return names


def test_emails_value_filter_matches_stored_secondary_and_primary(email_filter_client: TestClient) -> None:
    assert _matched_user_names(email_filter_client, 'emails.value eq "alice.home@example.com"') == {"alice@example.com"}
    assert _matched_user_names(email_filter_client, 'emails.value eq "ALICE.HOME@EXAMPLE.COM"') == {"alice@example.com"}
    assert _matched_user_names(email_filter_client, 'emails.value eq "alice@example.com"') == {"alice@example.com"}
    assert _matched_user_names(email_filter_client, 'emails.value co "stored@"') == {"bob@example.com"}


def test_emails_value_filter_presence_and_negation(email_filter_client: TestClient) -> None:
    assert _matched_user_names(email_filter_client, "emails.value pr") == {"alice@example.com", "bob@example.com", "carol@example.com"}
    assert _matched_user_names(email_filter_client, 'emails.value ne "alice@example.com"') == {
        "alice@example.com",
        "bob@example.com",
        "carol@example.com",
    }
    assert _matched_user_names(email_filter_client, 'emails.value ne "carol@example.com"') == {
        "alice@example.com",
        "bob@example.com",
    }


def test_emails_value_filter_respects_stored_list_fallback_and_unassigned(email_filter_client: TestClient) -> None:
    # Bob has a stored list, so the account email is not a rendered value.
    assert not _matched_user_names(email_filter_client, 'emails.value eq "bob@example.com"')
    # Carol never stored emails, so the account email is the fallback value.
    assert _matched_user_names(email_filter_client, 'emails.value eq "carol@example.com"') == {"carol@example.com"}
    # Dana's stored emails are explicitly unassigned, so nothing matches.
    assert not _matched_user_names(email_filter_client, 'emails.value eq "dana.stored@example.com"')
    assert _matched_user_names(email_filter_client, "emails.value pr") == {"alice@example.com", "bob@example.com", "carol@example.com"}
