"""FAR-3232: SCIM mutation audit — atomic, machine-principal, resource-scoped."""

from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    GROUP_CREATE_BODY,
    PATCH_USER_BODY,
    TEAM_ID,
    USER_CREATE_BODY,
    USER_ID,
    make_mock_session,
    make_team,
    make_user,
)

_EVENT_TARGET = "farna.api.routes.scim.append_machine_audit_event"
_MOCK_USER = make_user()
_MOCK_TEAM = make_team()
_GROUP_RENAME_BODY = {
    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
    "Operations": [{"op": "replace", "path": "displayName", "value": "Platform"}],
}


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> "Generator[None, None, None]":

    from farna.api.main import app
    from farna.auth.scim_auth import get_scim_plan_context
    from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry

    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


class TestSuccessfulMutationWritesOneMachineEvent:
    def test_create_user(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_user_created"
        assert kwargs["resource_type"] == "scim_user"
        assert kwargs["resource_id"] == USER_ID
        assert kwargs["channel"] == "scim"

    def test_patch_user(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.assert_not_last_admin", new=AsyncMock()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_user_updated"
        assert kwargs["resource_id"] == USER_ID

    def test_delete_user(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.assert_not_last_admin", new=AsyncMock()),
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 204
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_user_deleted"
        assert kwargs["resource_id"] == USER_ID

    def test_create_group(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.get_team_by_name", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.list_memberships_for_org", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.scim_create_group", new=AsyncMock(return_value=_MOCK_TEAM)),
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=GROUP_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_group_created"
        assert kwargs["resource_id"] == TEAM_ID

    def test_put_user(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_update_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_user_updated"
        assert kwargs["resource_type"] == "scim_user"
        assert kwargs["resource_id"] == USER_ID
        assert kwargs["channel"] == "scim"

    def test_replace_group(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        body = {**GROUP_CREATE_BODY, "members": []}
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_get_group", new=AsyncMock(return_value=_MOCK_TEAM)),
            patch("farna.api.routes.scim.scim_update_group", new=AsyncMock()),
            patch("farna.api.routes.scim.scim_list_group_members", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_group_updated"
        assert kwargs["resource_type"] == "scim_group"
        assert kwargs["resource_id"] == TEAM_ID
        assert kwargs["channel"] == "scim"

    def test_patch_group(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_get_group", new=AsyncMock(return_value=_MOCK_TEAM)),
            patch("farna.api.routes.scim.scim_update_group", new=AsyncMock()),
            patch("farna.api.routes.scim.scim_list_group_members", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=_GROUP_RENAME_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_group_updated"
        assert kwargs["resource_type"] == "scim_group"
        assert kwargs["resource_id"] == TEAM_ID
        assert kwargs["channel"] == "scim"

    def test_delete_group(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client()
        with (
            patch(_EVENT_TARGET, new=AsyncMock()) as emit,
            patch("farna.api.routes.scim.scim_delete_group_by_id", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.delete(f"/scim/v2/Groups/{TEAM_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 204
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_group_deleted"
        assert kwargs["resource_type"] == "scim_group"
        assert kwargs["resource_id"] == TEAM_ID
        assert kwargs["channel"] == "scim"


class TestAuditFailureRollsBackTheMutation:
    def test_forced_append_failure_aborts_the_transaction(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3232: the success append is inside the mutation transaction."""
        session = make_mock_session()
        client = scim_client(session=session)
        with (
            patch(_EVENT_TARGET, new=AsyncMock(side_effect=SQLAlchemyError("audit store down", None, Exception("boom")))),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)

        assert resp.status_code == 503
        begin_cm = session.begin.return_value
        begin_cm.__aexit__.assert_awaited_once()
        # A non-None exception at __aexit__ is what makes SQLAlchemy ROLL BACK.
        exit_args = begin_cm.__aexit__.call_args.args
        assert exit_args[0] is not None
        assert isinstance(exit_args[1], SQLAlchemyError)
