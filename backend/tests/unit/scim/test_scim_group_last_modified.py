"""A SCIM Group's ``meta.lastModified`` follows its membership (FAR-3658).

Real routes against a real SQLite session. The team row is seeded with an old
timestamp, so any advance is unambiguous despite SQLite's one-second clock.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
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
from tests.unit.scim.helpers import AUTH_HEADERS, ORG_ID, TEAM_ID, make_settings

_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-000000000011")
_OTHER_ID = uuid.UUID("00000000-0000-0000-0000-000000000012")
_SEEDED = datetime(2020, 1, 1, tzinfo=UTC)
_GROUP_URL = f"/scim/v2/Groups/{TEAM_ID}"
_TABLES = [Organisation.__table__, Account.__table__, OrgMembership.__table__, Team.__table__, TeamMembership.__table__]


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="SCIM Group Org", slug="scim-group-org"))
        for account_id, email in ((_MEMBER_ID, "member@example.com"), (_OTHER_ID, "other@example.com")):
            session.add(
                Account(
                    id=account_id,
                    email=email,
                    display_name=email,
                    kind="human",
                    auth_provider="local",
                    active=True,
                    is_break_glass=False,
                    is_system_admin=False,
                    preferences={},
                )
            )
            session.add(OrgMembership(organisation_id=ORG_ID, account_id=account_id, role="runner"))
        session.add(Team(id=TEAM_ID, organisation_id=ORG_ID, name="Engineering", account_id=_MEMBER_ID, created_at=_SEEDED, updated_at=_SEEDED))
        session.add(TeamMembership(organisation_id=ORG_ID, team_id=TEAM_ID, account_id=_MEMBER_ID, role="operator"))


@pytest.fixture
def client(tmp_path: Path) -> Generator[TestClient, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-group.db'}", echo=False)
    asyncio.run(_seed(engine))

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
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
    app.dependency_overrides.update(overrides)
    try:
        with patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()):
            yield TestClient(app)
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)
        asyncio.run(engine.dispose())


def _patch_body(op: str, path: str, value: object = None) -> dict[str, object]:
    operation: dict[str, object] = {"op": op, "path": path}
    if value is not None:
        operation["value"] = value
    return {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"], "Operations": [operation]}


def _put_body(*member_ids: uuid.UUID) -> dict[str, object]:
    return {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "displayName": "Engineering",
        "members": [{"value": str(member_id)} for member_id in member_ids],
    }


def _last_modified(client: TestClient) -> str:
    resp = client.get(_GROUP_URL, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()["meta"]["lastModified"]


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PATCH", _patch_body("add", "members", [{"value": str(_OTHER_ID)}])),
        ("PATCH", _patch_body("remove", f'members[value eq "{_MEMBER_ID}"]')),
        ("PUT", _put_body(_MEMBER_ID, _OTHER_ID)),
        ("PUT", _put_body()),
    ],
    ids=["patch-add", "patch-remove", "put-add", "put-remove"],
)
def test_membership_change_advances_last_modified(client: TestClient, method: str, body: dict[str, object]) -> None:
    before = _last_modified(client)

    resp = client.request(method, _GROUP_URL, json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    echoed = resp.json()["meta"]["lastModified"]
    assert echoed > before
    assert _last_modified(client) == echoed


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PATCH", _patch_body("add", "members", [{"value": str(_MEMBER_ID)}])),
        ("PATCH", _patch_body("remove", f'members[value eq "{_OTHER_ID}"]')),
        ("PATCH", _patch_body("replace", "members", [{"value": str(_MEMBER_ID)}])),
        ("PUT", _put_body(_MEMBER_ID)),
    ],
    ids=["patch-add-existing", "patch-remove-absent", "patch-replace-same", "put-same"],
)
def test_no_op_membership_write_keeps_last_modified(client: TestClient, method: str, body: dict[str, object]) -> None:
    before = _last_modified(client)

    resp = client.request(method, _GROUP_URL, json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    assert _last_modified(client) == before
