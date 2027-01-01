"""Unit tests for SCIM 2.0 provisioning endpoints (/scim/v2/Users, /scim/v2/Groups)."""

import uuid
from collections.abc import Callable, Generator
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import ValidationError

from farna.api.main import app
from farna.api.routes.scim import (
    _MSG_COULD_NOT_VERIFY_LAST,
    _MSG_NO_ACTIVE_ADMIN_EXISTS,
    ScimEmail,
    ScimGroupRequest,
    ScimMemberRef,
    ScimName,
    ScimPatchOperation,
    ScimPatchRequest,
    ScimUserRequest,
    _resolve_group_member_ids,
    get_scim_audit_principal,
)
from farna.api.scim.patch import parse_member_uuid
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context
from farna.core.feature_flags import CommunityTier, DbPlanContext, FeatureFlagRegistry
from farna.core.principals import KIND_MACHINE
from farna.db.crud.last_admin_guard import LastAdminLockoutError, LastAdminLockoutUnavailableError
from farna.scim.schema import ENTERPRISE_USER_SCHEMA_URN, GROUP_SCHEMA_URN, SCIM_STRING_MAX_LENGTH, USER_SCHEMA_URN
from farna.settings import get_settings
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    GROUP_CREATE_BODY,
    ORG_ID,
    PATCH_GROUP_ADD_MEMBER,
    PATCH_USER_ACTIVATE_BODY,
    PATCH_USER_BODY,
    PATCH_USER_RENAME_BODY,
    TEAM_ID,
    USER_CREATE_BODY,
    USER_ID,
    assert_scim_error,
    make_membership,
    make_mock_session,
    make_settings,
    make_team,
    make_user,
    only_org_owns,
)


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client(scim_client: Callable[..., TestClient]) -> TestClient:
    return scim_client()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    # A zero-arg wrapper: ``make_settings`` takes ``**overrides``, which FastAPI
    # would otherwise expose as a required query parameter on the routes.
    app.dependency_overrides[get_settings] = lambda: make_settings()
    yield TestClient(app)
    app.dependency_overrides.clear()


_MOCK_USER = make_user()

_MOCK_USER_LIST = ([_MOCK_USER], 1)

_MOCK_TEAM = make_team()

_MOCK_TEAM_LIST = ([_MOCK_TEAM], 1)

_MOCK_MEMBERSHIP = make_membership()

_MOCK_MEMBERSHIPS = [_MOCK_MEMBERSHIP]


# ── Auth Edge Cases ──────────────────────────────────────────────────


class TestAuthEdgeCases:
    def test_missing_token_returns_501(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(settings=lambda: make_settings(scim_token=""), principal=False)
        resp = client.get(
            "/scim/v2/ServiceProviderConfig",
            headers={"Authorization": "Bearer some-token"},
        )
        assert resp.status_code == 501

    def test_invalid_token_returns_401(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(principal=False)
        resp = client.get(
            "/scim/v2/ServiceProviderConfig",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert resp.status_code == 401

    def test_invalid_default_org_uuid_returns_500(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(settings=lambda: make_settings(scim_default_org_id="not-a-uuid"), principal=False)
        resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 500

    def test_no_org_in_db_returns_500(self, scim_client: Callable[..., TestClient]) -> None:
        session = make_mock_session()
        session.execute = AsyncMock(return_value=AsyncMock(scalar_one_or_none=MagicMock(return_value=None)))

        client = scim_client(session=session, principal=False)
        resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 500


# ── Pagination / Filter Edge Cases ───────────────────────────────────


class TestPaginationEdgeCases:
    def test_count_above_max_is_clamped_to_max_results(self, client: TestClient) -> None:
        """RFC 7644 section 3.4.2.4: count above maxResults is adjusted, not refused."""
        list_users = AsyncMock(return_value=([], 3))
        with (
            patch("farna.api.routes.scim.scim_list_users", new=list_users),
            patch("farna.api.routes.scim._load_page_projection", new=AsyncMock(return_value=({}, {}))),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Users?count=200",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert list_users.await_args.kwargs["count"] == 100
        assert resp.json()["totalResults"] == 3

    @pytest.mark.parametrize("raw_count", ["0", "-5"])
    def test_non_positive_count_returns_no_resources_and_the_total(self, client: TestClient, raw_count: str) -> None:
        """count=0 (and a negative count, interpreted as 0) returns no resources."""
        list_users = AsyncMock(return_value=([], 4))
        with (
            patch("farna.api.routes.scim.scim_list_users", new=list_users),
            patch("farna.api.routes.scim._load_page_projection", new=AsyncMock(return_value=({}, {}))),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Users?count={raw_count}",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert list_users.await_args.kwargs["count"] == 0
        data = resp.json()
        assert data["totalResults"] == 4
        assert data["itemsPerPage"] == 0
        assert not data["Resources"]

    def test_start_index_zero_is_treated_as_one(self, client: TestClient) -> None:
        """RFC 7644 section 3.4.2.4: startIndex below 1 is interpreted as 1."""
        list_users = AsyncMock(return_value=([], 1))
        with (
            patch("farna.api.routes.scim.scim_list_users", new=list_users),
            patch("farna.api.routes.scim._load_page_projection", new=AsyncMock(return_value=({}, {}))),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Users?startIndex=0",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert list_users.await_args.kwargs["start_index"] == 1
        assert resp.json()["startIndex"] == 1

    def test_groups_count_above_max_is_clamped_to_max_results(self, client: TestClient) -> None:
        list_groups = AsyncMock(return_value=([], 2))
        with (
            patch("farna.api.routes.scim.scim_list_groups", new=list_groups),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get("/scim/v2/Groups?count=101", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert list_groups.await_args.kwargs["count"] == 100
        assert resp.json()["totalResults"] == 2

    def test_groups_count_zero_is_accepted(self, client: TestClient) -> None:
        list_groups = AsyncMock(return_value=([], 2))
        with (
            patch("farna.api.routes.scim.scim_list_groups", new=list_groups),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get("/scim/v2/Groups?count=0&startIndex=0", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert list_groups.await_args.kwargs["count"] == 0
        assert list_groups.await_args.kwargs["start_index"] == 1
        data = resp.json()
        assert data["startIndex"] == 1
        assert data["totalResults"] == 2
        assert not data["Resources"]

    def test_filter_by_email_returns_matching(self, client: TestClient) -> None:
        user_a = make_user(id=uuid.uuid4(), email="alice@example.com", display_name="Alice")

        with (
            patch(
                "farna.api.routes.scim.scim_list_users",
                return_value=([user_a], 1),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                '/scim/v2/Users?filter=userName eq "alice@example.com"',
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 1
        assert data["Resources"][0]["userName"] == "alice@example.com"

    def test_filter_no_match_returns_empty(self, client: TestClient) -> None:
        with (
            patch(
                "farna.api.routes.scim.scim_list_users",
                return_value=([], 0),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                '/scim/v2/Users?filter=userName eq "zzzzzzzzz"',
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 0
        assert not data["Resources"]

    def test_second_page_returns_empty(self, client: TestClient) -> None:
        with (
            patch(
                "farna.api.routes.scim.scim_list_users",
                return_value=([], 1),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Users?startIndex=2&count=20",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 1
        assert not data["Resources"]

    def test_groups_filter_no_match(self, client: TestClient) -> None:
        with (
            patch(
                "farna.api.routes.scim.scim_list_groups",
                return_value=([], 0),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
            patch(
                "farna.api.routes.scim.scim_list_group_members",
                return_value=[],
            ),
        ):
            resp = client.get(
                '/scim/v2/Groups?filter=displayName eq "nonexistent"',
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 0


# ── RFC 7644 filter validation ───────────────────────────────────────


class TestFilterValidation:
    """FAR-3219: a malformed or unsupported filter is a 400 invalidFilter.

    Before FAR-3219 the parameter was a substring search; these assert the new
    grammar is enforced at the route boundary, never silently returning an
    empty page or a 500.
    """

    @pytest.mark.parametrize(
        "filter_query",
        [
            "filter=userName%20gt%20%22x%22",  # unsupported operator
            "filter=nope%20eq%20%22x%22",  # unknown attribute
            "filter=%28userName%20eq%20%22a%22",  # unbalanced parenthesis
            "filter=",  # present but empty
            "filter=userName",  # missing operator
        ],
    )
    def test_bad_user_filter_is_invalid_filter(self, client: TestClient, filter_query: str) -> None:
        resp = client.get(f"/scim/v2/Users?{filter_query}", headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidFilter")

    def test_external_id_filter_is_accepted(self, client: TestClient) -> None:
        """FAR-3226: externalId is persisted, so filtering on it is not invalidFilter."""
        user = make_user(id=USER_ID, external_id="idp-1")
        with (
            patch("farna.api.routes.scim.scim_list_users", return_value=([user], 1)),
            patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={USER_ID: True})),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get('/scim/v2/Users?filter=externalId eq "idp-1"', headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["Resources"][0]["externalId"] == "idp-1"

    def test_bad_group_filter_is_invalid_filter(self, client: TestClient) -> None:
        resp = client.get(
            '/scim/v2/Groups?filter=userName eq "x"',
            headers=AUTH_HEADERS,
        )
        assert_scim_error(resp, 400, scim_type="invalidFilter")

    def test_over_long_filter_is_invalid_filter(self, client: TestClient) -> None:
        overlong = 'userName eq "' + ("a" * 2000) + '"'
        resp = client.get("/scim/v2/Users", params={"filter": overlong}, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidFilter")


# ── Input Validation Edge Cases ──────────────────────────────────────


class TestInputValidation:
    USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
    GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
    ENTERPRISE_USER_EXTENSION = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"

    def _create_user(self, client: TestClient, body: dict[str, object]) -> Response:
        with (
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
            patch("farna.api.routes.scim.scim_create_user", new_callable=AsyncMock, return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
        ):
            return client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)

    def test_create_user_missing_username_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {"schemas": [self.USER_SCHEMA]}
        resp = client.post(
            "/scim/v2/Users",
            json=body,
            headers=AUTH_HEADERS,
        )
        assert_scim_error(resp, 400, scim_type="invalidValue")

    @pytest.mark.parametrize("user_name", ["", "   "], ids=["empty", "whitespace"])
    def test_create_user_blank_username_returns_400_invalid_value(self, client: TestClient, user_name: str) -> None:
        body = {**USER_CREATE_BODY, "userName": user_name}
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_user_missing_schemas_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {key: value for key, value in USER_CREATE_BODY.items() if key != "schemas"}
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_user_group_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "schemas": [self.GROUP_SCHEMA]}
        resp = client.post(
            "/scim/v2/Users",
            json=body,
            headers=AUTH_HEADERS,
        )
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_user_unknown_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "schemas": [self.USER_SCHEMA, "urn:example:unknown"]}
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_user_allows_enterprise_extension_schema(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "schemas": [self.USER_SCHEMA, self.ENTERPRISE_USER_EXTENSION]}
        resp = self._create_user(client, body)
        assert resp.status_code == 201

    @pytest.mark.parametrize(
        ("attribute", "value"),
        [
            pytest.param("groups", [{"value": str(USER_ID)}], id="groups"),
            pytest.param("id", str(USER_ID), id="id"),
            pytest.param("meta", {"resourceType": "User"}, id="meta"),
        ],
    )
    def test_create_user_read_only_attribute_is_ignored(
        self,
        client: TestClient,
        attribute: str,
        value: object,
    ) -> None:
        body = {**USER_CREATE_BODY, attribute: value}
        resp = self._create_user(client, body)
        assert resp.status_code == 201

    def test_create_user_case_insensitive_username_is_accepted(self, client: TestClient) -> None:
        body = {key: value for key, value in USER_CREATE_BODY.items() if key != "userName"}
        body["USERNAME"] = "jane@example.com"
        with (
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
            patch("farna.api.routes.scim.scim_create_user", new_callable=AsyncMock, return_value=_MOCK_USER) as create,
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create.await_args.kwargs["email"] == "jane@example.com"

    def test_create_user_unknown_or_unimplemented_attribute_is_ignored(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "nickName": "janie", "unknownAttribute": "value"}
        resp = self._create_user(client, body)
        assert resp.status_code == 201

    def test_create_group_missing_displayname_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {"schemas": [self.GROUP_SCHEMA]}
        resp = client.post(
            "/scim/v2/Groups",
            json=body,
            headers=AUTH_HEADERS,
        )
        assert_scim_error(resp, 400, scim_type="invalidValue")

    @pytest.mark.parametrize("display_name", ["", "   "], ids=["empty", "whitespace"])
    def test_create_group_blank_displayname_returns_400_invalid_value(self, client: TestClient, display_name: str) -> None:
        body = {**GROUP_CREATE_BODY, "displayName": display_name}
        resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_group_user_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "schemas": [self.USER_SCHEMA]}
        resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_group_read_only_member_display_is_ignored(self, client: TestClient) -> None:
        body = {
            **GROUP_CREATE_BODY,
            "members": [{"value": str(USER_ID), "display": "Jane"}],
        }
        with (
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201

    def test_create_group_blank_member_value_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "members": [{"value": "   ", "type": "User"}]}
        resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_group_invalid_member_ref_is_rejected(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "members": [{"value": "not-a-uuid", "type": "User"}]}
        with (
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM) as create_group,
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post(
                "/scim/v2/Groups",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert "not-a-uuid" in resp.json()["detail"]
        create_group.assert_not_called()
        add_member.assert_not_awaited()


class TestReplaceValidation:
    USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
    GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"

    def test_replace_user_group_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "schemas": [self.GROUP_SCHEMA]}
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_user_missing_username_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {key: value for key, value in USER_CREATE_BODY.items() if key != "userName"}
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_user_read_only_attribute_is_ignored(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "groups": [{"value": str(USER_ID)}]}
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_update_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200

    def test_replace_group_user_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "schemas": [self.USER_SCHEMA]}
        resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_group_missing_displayname_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {key: value for key, value in GROUP_CREATE_BODY.items() if key != "displayName"}
        resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_group_blank_member_value_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "members": [{"value": "", "type": "User"}]}
        resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_group_read_only_attribute_is_ignored(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "id": str(TEAM_ID), "meta": {"resourceType": "Group"}}
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_update_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200


# ── PATCH Edge Cases ─────────────────────────────────────────────────


class TestPatchValidation:
    USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
    GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"

    def test_patch_user_group_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {
            "schemas": [self.GROUP_SCHEMA],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        }
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_user_missing_schemas_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {"Operations": [{"op": "replace", "path": "active", "value": False}]}
        resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_group_user_schema_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {
            "schemas": [self.USER_SCHEMA],
            "Operations": [{"op": "replace", "path": "displayName", "value": "Renamed"}],
        }
        resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_user_read_only_path_returns_400_mutability(self, client: TestClient) -> None:
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "id", "value": str(USER_ID)}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="mutability")

    def test_patch_user_overlong_display_name_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "displayName", "value": "x" * (SCIM_STRING_MAX_LENGTH + 1)}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_user_combined_name_parts_over_bound_returns_400_invalid_value(self, client: TestClient) -> None:
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "replace",
                    "path": "name",
                    "value": {
                        "givenName": "x" * SCIM_STRING_MAX_LENGTH,
                        "familyName": "y" * SCIM_STRING_MAX_LENGTH,
                    },
                }
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_user_sequential_name_parts_over_bound_return_400_invalid_value(self, client: TestClient) -> None:
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {"op": "replace", "path": "name.givenName", "value": "x" * SCIM_STRING_MAX_LENGTH},
                {"op": "replace", "path": "name.familyName", "value": "y" * SCIM_STRING_MAX_LENGTH},
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")


class TestPatchEdgeCases:
    def test_patch_user_remove_active(self, client: TestClient) -> None:
        mock_user = make_user()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "remove", "path": "active"}],
        }
        with (
            patch(
                "farna.api.routes.scim.scim_get_user",
                return_value=mock_user,
            ),
            patch(
                "farna.api.routes.scim.scim_deactivate_user",
                new_callable=AsyncMock,
                return_value=mock_user,
            ) as deactivate,
            patch(
                "farna.api.routes.scim.scim_set_user_attributes",
                new=AsyncMock(return_value=make_membership()),
            ),
            patch("farna.api.routes.scim.assert_not_last_admin", new_callable=AsyncMock),
            patch(
                "farna.api.routes.scim._resolve_scim_admin_caller",
                new_callable=AsyncMock,
                return_value=USER_ID,
            ),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Users/{USER_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200, resp.text
        assert "active" not in resp.json()
        assert mock_user.scim_unassigned == ["active"]
        deactivate.assert_not_awaited()
        # FAR-3229: PATCH must not flip accounts.active on the ORM row.
        assert mock_user.active is True

    @pytest.mark.parametrize(
        ("op", "expected_body_check"),
        [
            pytest.param("doesNotExist", None, id="unsupported_op_returns_400"),
            pytest.param("invalidOp", "detail", id="invalid_op_returns_400"),
        ],
    )
    def test_patch_user_invalid_ops(self, client: TestClient, op: str, expected_body_check: str | None) -> None:
        mock_user = make_user()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": op}],
        }
        if op == "doesNotExist":
            body["Operations"][0]["path"] = "active"
            body["Operations"][0]["value"] = False
        with (
            patch(
                "farna.api.routes.scim.scim_get_user",
                return_value=mock_user,
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Users/{USER_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 400
        if expected_body_check:
            assert expected_body_check in resp.json()

    def test_patch_user_add_username(self, client: TestClient) -> None:
        mock_user = make_user()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "add", "value": {"userName": "new-jane@example.com"}}],
        }
        with (
            patch(
                "farna.api.routes.scim.scim_get_user",
                return_value=mock_user,
            ),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Users/{USER_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert mock_user.email == "new-jane@example.com"

    @pytest.mark.parametrize(
        "member_value",
        [
            pytest.param({"value": str(USER_ID)}, id="single_member_dict"),
            pytest.param([{"value": str(USER_ID)}], id="member_list"),
        ],
    )
    def test_patch_group_remove_member_accepts_both_value_shapes(self, client: TestClient, member_value: dict[str, object] | list[dict[str, str]]) -> None:
        mock_team = make_team()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "remove", "path": "members", "value": member_value}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True) as remove_member,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        remove_member.assert_awaited_once()
        assert remove_member.call_args.args[2] == USER_ID

    @pytest.mark.parametrize(
        ("op", "expected_body_check"),
        [
            pytest.param("doesNotExist", None, id="unsupported_op_returns_400"),
            pytest.param("invalidOp", "detail", id="invalid_op_returns_400"),
        ],
    )
    def test_patch_group_invalid_ops(self, client: TestClient, op: str, expected_body_check: str | None) -> None:
        mock_team = make_team()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": op}],
        }
        if op == "doesNotExist":
            body["Operations"][0]["value"] = False
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch(
                "farna.api.routes.scim.scim_list_group_members",
                return_value=_MOCK_MEMBERSHIPS if op == "invalidOp" else [],
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 400
        if expected_body_check:
            assert expected_body_check in resp.json()

    def test_replace_group_clear_members(self, client: TestClient) -> None:
        mock_team = make_team()
        put_body = {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
            "displayName": "Engineering",
            "members": [],
        }
        mock_membership = make_membership()

        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_update_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[mock_membership]),
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=put_body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["displayName"] == "Engineering"

    def test_patch_group_replace_members(self, client: TestClient) -> None:
        mock_team = make_team()
        new_user_id = uuid.uuid4()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "replace",
                    "value": {
                        "displayName": "Engineering Renamed",
                        "members": [{"value": str(new_user_id)}],
                    },
                }
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_update_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[_MOCK_MEMBERSHIP]),
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200


UUID_FOR_NON_HUMAN = uuid.UUID("00000000-0000-0000-0000-0000000000f1")


def _tombstoned_membership() -> MagicMock:
    membership = MagicMock()
    membership.deactivated_at = object()
    membership.scim_deleted_at = None
    return membership


def _deleted_membership() -> MagicMock:
    membership = MagicMock()
    membership.deactivated_at = object()
    membership.scim_deleted_at = object()
    return membership


def _live_membership() -> MagicMock:
    membership = MagicMock()
    membership.deactivated_at = None
    membership.scim_deleted_at = None
    return membership


class TestGroupMemberResolution:
    """FAR-3230: the one strict member resolver shared by create/replace/patch add.

    It accepts only a valid UUID for a live human account with a live
    (non-tombstoned) org membership, excluding service principals and
    break-glass accounts. Every refusal is a generic 400 ``invalidValue`` naming
    only the client-supplied value, so the category is never disclosed.
    """

    @staticmethod
    async def _resolve_with(
        values: list[str],
        *,
        account: object,
        membership: object,
    ) -> list[uuid.UUID]:
        with (
            patch("farna.db.crud.scim.get_account_by_id", new=AsyncMock(return_value=account)),
            patch("farna.db.crud.scim.get_membership_by_account_and_org", new=AsyncMock(return_value=membership)),
        ):
            return await _resolve_group_member_ids(make_mock_session(), ORG_ID, values)

    async def test_valid_live_human_member_resolves(self) -> None:
        resolved = await self._resolve_with(
            [str(USER_ID)],
            account=make_user(),
            membership=_live_membership(),
        )
        assert resolved == [USER_ID]

    async def test_duplicate_refs_collapse_to_one_member(self) -> None:
        resolved = await self._resolve_with(
            [str(USER_ID), str(USER_ID).upper()],
            account=make_user(),
            membership=_live_membership(),
        )
        assert resolved == [USER_ID]

    async def test_non_uuid_is_rejected_without_a_lookup(self) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock()) as lookup,
            pytest.raises(HTTPException) as exc_info,
        ):
            await _resolve_group_member_ids(make_mock_session(), ORG_ID, ["not-a-uuid"])
        detail = exc_info.value.detail
        assert exc_info.value.status_code == 400
        assert detail["scimType"] == "invalidValue"
        assert "not-a-uuid" in detail["detail"]
        lookup.assert_not_awaited()

    @pytest.mark.parametrize(
        ("account_factory", "membership_factory", "label"),
        [
            pytest.param(lambda: None, _live_membership, "unknown", id="unknown-account"),
            pytest.param(make_user, lambda: None, "out-of-org", id="out-of-org"),
            pytest.param(make_user, lambda: _tombstoned_membership(), "tombstoned", id="deactivated-membership"),
            pytest.param(make_user, lambda: _deleted_membership(), "deleted", id="scim-deleted-membership"),
        ],
    )
    async def test_missing_or_tombstoned_membership_is_rejected(
        self,
        account_factory: Callable[[], object],
        membership_factory: Callable[[], object],
        label: str,
    ) -> None:
        value = str(uuid.uuid4())
        with pytest.raises(HTTPException) as exc_info:
            await self._resolve_with(
                [value],
                account=account_factory(),
                membership=membership_factory(),
            )
        detail = exc_info.value.detail
        assert exc_info.value.status_code == 400
        assert detail["scimType"] == "invalidValue"
        assert value in detail["detail"]
        assert label not in detail["detail"].lower()
        assert "break" not in detail["detail"].lower()

    async def test_service_principal_is_rejected_generically(self) -> None:
        value = str(UUID_FOR_NON_HUMAN)
        with pytest.raises(HTTPException) as exc_info:
            await self._resolve_with(
                [value],
                account=make_user(id=UUID_FOR_NON_HUMAN, kind="service"),
                membership=_live_membership(),
            )
        detail = exc_info.value.detail
        assert exc_info.value.status_code == 400
        assert detail["scimType"] == "invalidValue"
        assert value in detail["detail"]
        assert "service" not in detail["detail"].lower()
        assert "break" not in detail["detail"].lower()

    async def test_break_glass_account_is_rejected_generically(self) -> None:
        value = str(USER_ID)
        with pytest.raises(HTTPException) as exc_info:
            await self._resolve_with(
                [value],
                account=make_user(is_break_glass=True),
                membership=_live_membership(),
            )
        detail = exc_info.value.detail
        assert exc_info.value.status_code == 400
        assert detail["scimType"] == "invalidValue"
        assert value in detail["detail"]
        assert "break" not in detail["detail"].lower()

    async def test_mixed_valid_and_invalid_refs_are_rejected_as_a_whole(self) -> None:
        invalid = str(uuid.uuid4())

        async def _resolve_user(_session: object, _org_id: uuid.UUID, user_id: uuid.UUID, **_kwargs: object) -> MagicMock | None:
            return make_user(id=user_id) if user_id == USER_ID else None

        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(side_effect=_resolve_user)),
            pytest.raises(HTTPException) as exc_info,
        ):
            await _resolve_group_member_ids(make_mock_session(), ORG_ID, [str(USER_ID), invalid])
        assert exc_info.value.status_code == 400
        assert invalid in exc_info.value.detail["detail"]


class TestParseMemberUuid:
    """Direct coverage for the member-id parser extracted from ``patch_group`` (FAR-310).

    The PATCH helpers skip a member whose ``value`` does not parse as a UUID
    (invalid string, ``None``, non-str value) — this pins the parser contract
    so a malformed SCIM member reference is never turned into a DB call.
    """

    def test_valid_uuid_string_returns_uuid(self) -> None:
        assert parse_member_uuid(str(USER_ID)) == USER_ID

    def test_valid_uuid_object_returns_uuid(self) -> None:
        assert parse_member_uuid(USER_ID) == USER_ID

    def test_invalid_string_returns_none(self) -> None:
        assert parse_member_uuid("not-a-uuid") is None
        assert parse_member_uuid("") is None

    def test_non_str_value_returns_none(self) -> None:
        assert parse_member_uuid(12345) is None
        assert parse_member_uuid(None) is None
        assert parse_member_uuid(3.14) is None

    def test_value_is_never_typed_coerced(self) -> None:
        # str(value) must be a valid UUID hex — a bare uuid-like fragment is rejected.
        assert parse_member_uuid("00000000-0000-0000-0000-00000000000X") is None


# ── ServiceProviderConfig ────────────────────────────────────────────


class TestServiceProviderConfig:
    def test_service_provider_config_returns_patch_supported(self, client: TestClient) -> None:
        resp = client.get(
            "/scim/v2/ServiceProviderConfig",
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"]
        assert data["patch"]["supported"] is True

    def test_capability_document_declares_unsupported_features(self, scim_client: Callable[..., TestClient]) -> None:
        # SCIM clients probe this document before discovery, so it must publish
        # the full capability set even when FARNA_CONTROL_PUBLIC_URL is unset (that is
        # only needed by the resource routes' entity locations).
        client = scim_client(settings=lambda: make_settings(public_url=""))
        resp = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["bulk"]["supported"] is False
        assert data["filter"] == {"supported": True, "maxResults": 100}
        assert data["changePassword"]["supported"] is False
        assert data["sort"]["supported"] is False
        assert data["etag"]["supported"] is False
        assert data["authenticationSchemes"][0]["type"] == "bearer"
        assert data["authenticationSchemes"][0]["primary"] is True


# ── CRUD endpoints (parametrized) ──────────────────────────────────


class TestCrudNotFound:
    """Parametrized: 6 CRUD endpoints that return 404 when entity is not found."""

    @pytest.mark.parametrize(
        ("name", "method", "url", "mock_target", "body"),
        [
            pytest.param("get_user", "GET", "/scim/v2/Users/{id}", "farna.api.routes.scim.scim_get_user", None, id="get_user"),
            pytest.param(
                "replace_user",
                "PUT",
                "/scim/v2/Users/{id}",
                "farna.api.routes.scim.scim_get_user",
                USER_CREATE_BODY,
                id="replace_user",
            ),
            pytest.param(
                "patch_user",
                "PATCH",
                "/scim/v2/Users/{id}",
                "farna.api.routes.scim.scim_get_user",
                PATCH_USER_BODY,
                id="patch_user",
            ),
            pytest.param(
                "get_group",
                "GET",
                "/scim/v2/Groups/{id}",
                "farna.api.routes.scim.scim_get_group",
                None,
                id="get_group",
            ),
            pytest.param(
                "replace_group",
                "PUT",
                "/scim/v2/Groups/{id}",
                "farna.api.routes.scim.scim_get_group",
                GROUP_CREATE_BODY,
                id="replace_group",
            ),
            pytest.param(
                "patch_group",
                "PATCH",
                "/scim/v2/Groups/{id}",
                "farna.api.routes.scim.scim_get_group",
                PATCH_GROUP_ADD_MEMBER,
                id="patch_group",
            ),
        ],
    )
    def test_not_found_returns_404(self, client: TestClient, name: str, method: str, url: str, mock_target: str, body: dict | None) -> None:
        entity_id = USER_ID if "user" in name else TEAM_ID
        formatted_url = url.format(id=entity_id)
        with (
            patch(mock_target, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
            patch("farna.api.routes.scim.assert_not_last_admin", new_callable=AsyncMock),
            patch(
                "farna.api.routes.scim._resolve_scim_admin_caller",
                new_callable=AsyncMock,
                return_value=USER_ID,
            ),
        ):
            headers = AUTH_HEADERS
            if method == "GET":
                resp = client.get(formatted_url, headers=headers)
            elif method == "PUT":
                resp = client.put(formatted_url, json=body, headers=headers)
            elif method == "PATCH":
                resp = client.patch(formatted_url, json=body, headers=headers)
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        ("name", "method", "url", "mock_target", "body", "expected_status"),
        [
            pytest.param(
                "delete_user_204",
                "DELETE",
                "/scim/v2/Users/{id}",
                "farna.api.routes.scim.scim_delete_user_by_id",
                None,
                204,
                id="delete_user_204",
            ),
            pytest.param(
                "delete_group_204",
                "DELETE",
                "/scim/v2/Groups/{id}",
                "farna.api.routes.scim.scim_delete_group_by_id",
                None,
                204,
                id="delete_group_204",
            ),
            pytest.param(
                "delete_user_404",
                "DELETE",
                "/scim/v2/Users/{id}",
                "farna.api.routes.scim.scim_delete_user_by_id",
                None,
                404,
                id="delete_user_404",
            ),
            pytest.param(
                "delete_group_404",
                "DELETE",
                "/scim/v2/Groups/{id}",
                "farna.api.routes.scim.scim_delete_group_by_id",
                None,
                404,
                id="delete_group_404",
            ),
        ],
    )
    def test_delete(
        self,
        client: TestClient,
        name: str,
        method: str,
        url: str,
        mock_target: str,
        body: dict | None,
        expected_status: int,
    ) -> None:
        entity_id = USER_ID if "user" in name else TEAM_ID
        formatted_url = url.format(id=entity_id)
        mock_return = expected_status == 204
        # FAR-3228: the user DELETE looks up the tombstone-capable membership
        # first; supply a live human account so the guarded delete path runs.
        with (
            patch(mock_target, return_value=mock_return),
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim.set_rls_org"),
            patch("farna.api.routes.scim.assert_not_last_admin", new_callable=AsyncMock),
            patch(
                "farna.api.routes.scim._resolve_scim_admin_caller",
                new_callable=AsyncMock,
                return_value=USER_ID,
            ),
        ):
            resp = client.delete(formatted_url, headers=AUTH_HEADERS)
        assert resp.status_code == expected_status


class TestCrudCreate:
    """Parametrized: create endpoints — duplicate = 409, success = 201."""

    @pytest.mark.parametrize(
        ("name", "url", "body", "mock_duplicate_target", "duplicate_return"),
        [
            pytest.param(
                "user_duplicate",
                "/scim/v2/Users",
                USER_CREATE_BODY,
                "farna.api.routes.scim.get_account_by_email",
                _MOCK_USER,
                id="duplicate_user_409",
            ),
            pytest.param(
                "group_duplicate",
                "/scim/v2/Groups",
                GROUP_CREATE_BODY,
                "farna.api.routes.scim.get_team_by_name",
                _MOCK_TEAM,
                id="duplicate_group_409",
            ),
        ],
    )
    def test_duplicate_returns_409(self, client: TestClient, name: str, url: str, body: dict, mock_duplicate_target: str, duplicate_return: object) -> None:
        if "group" in name:
            with (
                patch(mock_duplicate_target, return_value=duplicate_return),
                patch("farna.api.routes.scim.set_rls_org"),
            ):
                resp = client.post(url, json=body, headers=AUTH_HEADERS)
            assert resp.status_code == 409
            return

        mock_membership = MagicMock()
        mock_membership.deactivated_at = None
        mock_membership.scim_deleted_at = None
        patch_kwargs = {"new_callable": AsyncMock} if "get_account_by_email" in mock_duplicate_target else {}
        with (
            patch(mock_duplicate_target, return_value=duplicate_return, **patch_kwargs),
            patch(
                "farna.api.routes.scim.get_membership_by_account_and_org",
                new_callable=AsyncMock,
                return_value=mock_membership,
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post(url, json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 409

    @pytest.mark.parametrize(
        ("membership", "case"),
        [
            pytest.param(None, "no membership in this org", id="account_without_membership"),
            pytest.param("deleted", "SCIM-deleted membership", id="scim_deleted_membership"),
        ],
    )
    def test_create_over_a_non_live_membership_proceeds(
        self,
        client: TestClient,
        membership: object,
        case: str,
    ) -> None:
        """Only a SCIM-deleted (or absent) membership is re-creatable; a visible one collides.

        FAR-3549: a deactivated (active=false) membership is visible and still
        collides (409), while a SCIM-deleted membership is absent and may be
        revived/recreated by POST.
        """
        existing = make_user()
        if membership == "deleted":
            mock_membership: MagicMock | None = MagicMock()
            mock_membership.deactivated_at = "tombstoned"
            mock_membership.scim_deleted_at = "deleted"
        else:
            mock_membership = None
        with (
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=existing),
            patch("farna.api.routes.scim.get_membership_by_account_and_org", new_callable=AsyncMock, return_value=mock_membership),
            patch("farna.api.routes.scim.scim_create_user", new_callable=AsyncMock, return_value=existing),
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201, f"{case}: {resp.text}"

    def test_create_over_a_deactivated_visible_membership_collides(self, client: TestClient) -> None:
        """FAR-3549: a deactivated (active=false) membership is still a visible resource."""
        existing = make_user()
        mock_membership = MagicMock()
        mock_membership.deactivated_at = "deactivated"
        mock_membership.scim_deleted_at = None
        with (
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=existing),
            patch("farna.api.routes.scim.get_membership_by_account_and_org", new_callable=AsyncMock, return_value=mock_membership),
            patch("farna.api.routes.scim.scim_create_user", new_callable=AsyncMock, return_value=existing) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 409
        create_mock.assert_not_awaited()


class TestCrudUnauthorized:
    """Parametrized: list endpoints return 401 without auth header."""

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("/scim/v2/Users", id="list_users"),
            pytest.param("/scim/v2/Groups", id="list_groups"),
        ],
    )
    def test_unauthorized_returns_401(self, unauth_client: TestClient, url: str) -> None:
        resp = unauth_client.get(url)
        assert resp.status_code == 401


# ── User endpoints (unique tests) ────────────────────────────────────


class TestListUsers:
    def test_list_users_returns_scim_list_response(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_list_users", return_value=_MOCK_USER_LIST),
            patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={USER_ID: True})),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Users",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 1
        assert data["itemsPerPage"] == 1
        assert data["startIndex"] == 1
        assert len(data["Resources"]) == 1
        assert data["Resources"][0]["userName"] == "jane@example.com"

    def test_echoes_stored_external_id(self, client: TestClient) -> None:
        user = make_user(id=USER_ID, external_id="idp-list-1")
        with (
            patch("farna.api.routes.scim.scim_list_users", return_value=([user], 1)),
            patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={USER_ID: True})),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["Resources"][0]["externalId"] == "idp-list-1"

    def test_reports_membership_scoped_active(self, client: TestClient) -> None:
        """FAR-3228/FAR-3229/FAR-3549: the list projects the effective active map.

        The active projection in the route reads the effective-active map
        (global account flag AND live membership) instead of the raw
        account-global flag.
        """
        with (
            patch(
                "farna.api.routes.scim.scim_list_users",
                return_value=([make_user(active=False)], 1),
            ),
            patch(
                "farna.api.routes.scim.scim_user_active_map",
                new=AsyncMock(return_value={USER_ID: True}),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Users",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["Resources"][0]["active"] is True


class TestCreateUser:
    def test_returns_201(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post(
                "/scim/v2/Users",
                json=USER_CREATE_BODY,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 201
        data = resp.json()
        assert data["userName"] == "jane@example.com"
        assert data["active"] is True

    def test_create_with_active_false_echoes_active_false(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3229: a create with active=false must NOT report the global flag.

        The account row is globally active (SCIM never writes ``accounts.active``)
        and the deactivation is the membership tombstone, so the response must
        derive ``active`` from the membership state.
        """
        session = make_mock_session()
        result = MagicMock()
        result.first.return_value = (True, "tombstoned")
        session.execute = AsyncMock(return_value=result)
        client = scim_client(session=session)
        body = {**USER_CREATE_BODY, "active": False}
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=make_user(active=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["active"] is False

    def test_create_user_uses_the_formatted_name(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "name": {"formatted": "Formatted Name"}}
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["display_name"] == "Formatted Name"

    def test_create_user_without_a_name_uses_the_user_name(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY}
        body.pop("name")
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["display_name"] == USER_CREATE_BODY["userName"]

    def test_create_user_with_external_id_persists_and_echoes_it(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "externalId": "idp-user-1"}
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["externalId"] == "idp-user-1"
        assert create_mock.await_args.kwargs["external_id"] == "idp-user-1"

    def test_create_user_with_existing_external_id_returns_existing_resource(self, client: TestClient) -> None:
        existing = make_user(id=uuid.uuid4(), email="existing@example.com")
        body = {**USER_CREATE_BODY, "userName": "duplicate@example.com", "externalId": "dup-ext"}
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["id"] == str(existing.id)
        assert resp.json()["externalId"] == "dup-ext"
        create_mock.assert_not_awaited()

    def test_create_user_with_new_external_id_creates_a_distinct_resource(self, client: TestClient) -> None:
        created = make_user(id=uuid.uuid4())
        body = {**USER_CREATE_BODY, "externalId": "fresh-ext"}
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["id"] == str(created.id)
        assert create_mock.await_args.kwargs["external_id"] == "fresh-ext"

    @pytest.mark.parametrize(
        "existing",
        [
            pytest.param(make_user(is_break_glass=True), id="break_glass"),
            pytest.param(make_user(kind="service"), id="service_principal"),
        ],
    )
    def test_create_user_with_external_id_of_undisclosable_account_is_conflict(
        self,
        client: TestClient,
        existing: object,
    ) -> None:
        body = {**USER_CREATE_BODY, "externalId": "protected-ext"}
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["detail"] == f"User with userName {USER_CREATE_BODY['userName']} already exists"
        create_mock.assert_not_awaited()

    def test_create_user_with_external_id_on_a_tombstoned_membership_revives_it(self, client: TestClient) -> None:
        """A tombstoned membership owning externalId is revived in place, even under a new userName."""
        existing = make_user(email="old@example.com")
        existing.scim_membership_scim_deleted = True
        existing.scim_membership_deactivated = True

        async def _deactivated_membership(*_args: object, **_kwargs: object) -> MagicMock:
            membership = MagicMock()
            membership.deactivated_at = "tombstoned"
            return membership

        async def _revive(*_args: object, **kwargs: object) -> MagicMock:
            existing.email = str(kwargs["email"])
            existing.display_name = str(kwargs["display_name"])
            return existing

        body = {
            **USER_CREATE_BODY,
            "userName": "new@example.com",
            "name": {"formatted": "New Person"},
            "externalId": "reused-ext",
        }
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(side_effect=[False, True])),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_revive_user", new=AsyncMock(side_effect=_revive)) as revive_mock,
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["id"] == str(existing.id)
        assert resp.json()["userName"] == "new@example.com"
        assert resp.json()["externalId"] == "reused-ext"
        revive_kwargs = revive_mock.await_args.kwargs
        assert revive_kwargs["email"] == "new@example.com"
        assert revive_kwargs["display_name"] == "New Person"
        assert revive_kwargs["external_id"] == "reused-ext"
        create_mock.assert_not_awaited()

    def test_create_user_with_external_id_on_a_tombstoned_membership_revives_same_user_name(self, client: TestClient) -> None:
        """Same-userName re-create still revives the membership owning externalId (no duplicate insert)."""
        existing = make_user(email=USER_CREATE_BODY["userName"])
        existing.scim_membership_scim_deleted = True
        existing.scim_membership_deactivated = True

        async def _deactivated_membership(*_args: object, **_kwargs: object) -> MagicMock:
            membership = MagicMock()
            membership.deactivated_at = "tombstoned"
            return membership

        body = {**USER_CREATE_BODY, "externalId": "reused-ext"}
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(side_effect=[False, True])),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.get_membership_by_account_and_org", new=AsyncMock(side_effect=_deactivated_membership)),
            patch("farna.api.routes.scim.scim_revive_user", new=AsyncMock(return_value=existing)) as revive_mock,
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock()) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["id"] == str(existing.id)
        assert resp.json()["externalId"] == "reused-ext"
        revive_mock.assert_awaited_once()
        create_mock.assert_not_awaited()

    def test_create_user_uses_given_name_only(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "name": {"givenName": "Jane"}}
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["display_name"] == "Jane"

    def test_rejects_external_id_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "externalId": "x" * 256}
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_rejects_display_name_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "displayName": "x" * (SCIM_STRING_MAX_LENGTH + 1)}
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_rejects_combined_name_parts_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {
            **USER_CREATE_BODY,
            "name": {"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": "y" * SCIM_STRING_MAX_LENGTH},
        }
        resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_accepts_combined_name_parts_at_the_column_bound(self, client: TestClient) -> None:
        body = {
            **USER_CREATE_BODY,
            "name": {"givenName": "x" * 127, "familyName": "y" * 127},
        }
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["display_name"] == "x" * 127 + " " + "y" * 127

    def test_long_user_name_fallback_uses_a_bounded_display_name(self, client: TestClient) -> None:
        user_name = "u" * 320
        body = {**USER_CREATE_BODY, "userName": user_name}
        body.pop("name")
        with (
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["display_name"] == "u" * SCIM_STRING_MAX_LENGTH


class TestGetUser:
    def test_returns_200(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Users/{USER_ID}",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["id"] == str(USER_ID)

    def test_deactivated_membership_get_is_200_with_active_false(self, client: TestClient) -> None:
        """FAR-3549: active=false stays readable; GET reports active=false."""
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user(active=True)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Users/{USER_ID}",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["active"] is False

    def test_scim_deleted_membership_get_is_404_no_target(self, client: TestClient) -> None:
        """FAR-3549: a SCIM-deleted membership resolves to None -> 404 noTarget."""
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Users/{USER_ID}",
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 404, scim_type="noTarget")

    def test_live_get_reports_membership_scoped_active(self, client: TestClient) -> None:
        """FAR-3228/FAR-3229/FAR-3549: GET projects the effective active resolver, not the raw account row."""
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user(active=False)),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Users/{USER_ID}",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["active"] is True

    def test_echoes_stored_external_id(self, client: TestClient) -> None:
        user = make_user(id=USER_ID, external_id="idp-get-1")
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=user),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["externalId"] == "idp-get-1"

    def test_unknown_user_omits_external_id(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 404


class TestReplaceUser:
    def test_returns_200(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_update_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(
                f"/scim/v2/Users/{USER_ID}",
                json=USER_CREATE_BODY,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["id"] == str(USER_ID)

    def test_replace_rejects_external_id_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "externalId": "x" * 256}
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_rejects_combined_name_parts_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {
            **USER_CREATE_BODY,
            "name": {"givenName": "x" * SCIM_STRING_MAX_LENGTH, "familyName": "y" * SCIM_STRING_MAX_LENGTH},
        }
        resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_active_true_revives_via_membership_update(self, client: TestClient) -> None:
        """FAR-3229: PUT active=true re-enables a suspended user.

        The membership revive flows through ``scim_update_user(active=True)``;
        without it the PUT would return 200 with ``active=false`` and silently
        fail to re-enable the account.
        """
        mock_user = make_user(active=True)
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=mock_user),
            patch("farna.api.routes.scim.scim_update_user", new_callable=AsyncMock, return_value=mock_user) as update,
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["active"] is True
        assert update.await_args.kwargs["active"] is True

    def test_replace_persists_and_echoes_external_id(self, client: TestClient) -> None:
        body = {**USER_CREATE_BODY, "externalId": "idp-put-1"}
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_update_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()) as set_external,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["externalId"] == "idp-put-1"
        assert set_external.await_args.kwargs["external_id"] == "idp-put-1"

    def test_replace_without_external_id_clears_it(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_update_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()) as set_external,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert "externalId" not in resp.json()
        assert set_external.await_args.kwargs["external_id"] is None


class TestPatchUser:
    def test_returns_200(self, client: TestClient) -> None:
        mock_user = make_user()
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=mock_user),
            patch(
                "farna.api.routes.scim.scim_deactivate_user",
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch("farna.api.routes.scim.assert_not_last_admin", new_callable=AsyncMock),
            patch(
                "farna.api.routes.scim._resolve_scim_admin_caller",
                new_callable=AsyncMock,
                return_value=USER_ID,
            ),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Users/{USER_ID}",
                json=PATCH_USER_BODY,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        # FAR-3229: the PATCH path never writes accounts.active.
        assert mock_user.active is True

    def test_patch_active_false_echoes_active_false(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3229: a deactivating PATCH reports active=false, not the global flag.

        ``accounts.active`` stays true (SCIM writes the membership tombstone);
        the response must derive ``active`` from the membership state.

        This is the fast unit-level echo check. It does NOT prove the
        identity-map path: a mocked ``session.execute`` can be pre-shaped to
        return a tombstoned membership, which is exactly the stale-read the real
        bug produced. The real-session route coverage lives in
        ``tests/unit/scim/test_scim_active_real_session.py``
        (``test_deactivation_echo_and_a_following_get_both_report_inactive``).
        """
        session = make_mock_session()
        result = MagicMock()
        result.first.return_value = (True, "tombstoned")
        session.execute = AsyncMock(return_value=result)
        client = scim_client(session=session)
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user(active=True)),
            patch("farna.api.routes.scim.scim_deactivate_user", new_callable=AsyncMock, return_value=make_user(active=True)),
            patch("farna.api.routes.scim.assert_not_last_admin", new_callable=AsyncMock),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new_callable=AsyncMock, return_value=USER_ID),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["active"] is False

    def test_patch_active_true_revives_tombstoned_membership(self, client: TestClient) -> None:
        """FAR-3229: an explicit ``active=true`` re-enables a suspended user.

        The membership revive is applied through ``scim_update_user(active=True)``
        (the membership tombstone is cleared); otherwise the PATCH would return
        200 with ``active=false`` and the re-enable would be a silent no-op.
        """
        mock_user = make_user(active=True)
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=mock_user),
            patch("farna.api.routes.scim.scim_update_user", new_callable=AsyncMock, return_value=mock_user) as update,
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_ACTIVATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["active"] is True
        update.assert_awaited_once()
        assert update.await_args.kwargs["active"] is True

    def test_patch_without_active_does_not_touch_membership(self, client: TestClient) -> None:
        """A PATCH that names no active attribute only applies identity fields.

        It must not call the revive/tombstone seams; it just flushes the session.
        """
        mock_user = make_user(active=True)
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=mock_user),
            patch("farna.api.routes.scim.scim_update_user", new_callable=AsyncMock) as update,
            patch("farna.api.routes.scim.scim_deactivate_user", new_callable=AsyncMock) as deactivate,
            patch("farna.api.routes.scim.scim_user_active", new_callable=AsyncMock, return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_RENAME_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        update.assert_not_awaited()
        deactivate.assert_not_awaited()
        assert mock_user.email == "renamed@example.com"

    @pytest.mark.parametrize(
        ("operation", "expected_external_id"),
        [
            pytest.param({"op": "replace", "path": "externalId", "value": "idp-patched"}, "idp-patched", id="replace"),
            pytest.param({"op": "remove", "path": "externalId"}, None, id="remove"),
        ],
    )
    def test_patch_external_id_persists_and_echoes_it(
        self,
        client: TestClient,
        operation: dict[str, object],
        expected_external_id: str | None,
    ) -> None:
        body = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"], "Operations": [operation]}
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user(active=True)),
            patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()) as set_external,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert set_external.await_args.kwargs["external_id"] == expected_external_id
        if expected_external_id is None:
            assert "externalId" not in resp.json()
        else:
            assert resp.json()["externalId"] == expected_external_id


class TestNoActiveAdminGuard:
    """The inline deactivation guard: no active non-break-glass admin -> 409.

    SCIM deactivation resolves a real caller for the SECURITY DEFINER. With no
    eligible admin in the org the operation must fail closed (FAR-3231) rather
    than reach ``deactivate_break_glass`` with an absent caller.
    """

    def test_delete_without_an_active_admin_returns_409(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 409
        assert _MSG_NO_ACTIVE_ADMIN_EXISTS in resp.text

    def test_replace_deactivate_without_an_active_admin_returns_409(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            body = {**USER_CREATE_BODY, "active": False}
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 409
        assert _MSG_NO_ACTIVE_ADMIN_EXISTS in resp.text

    def test_patch_deactivate_without_an_active_admin_returns_409(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 409
        assert _MSG_NO_ACTIVE_ADMIN_EXISTS in resp.text


class TestLastAdminGuardErrorMapping:
    """SCIM maps the shared last-admin guard's failures to honest statuses.

    ``LastAdminLockoutError`` is a 409 carrying the guard's reason, and an
    unverifiable guard (advisory lock unavailable) is a 503 rather than a
    silent deactivation that could lock the org out.
    """

    _REASON = "Cannot remove the last admin. Promote another user to admin first."
    _DEACTIVATION_REQUESTS = (
        pytest.param("delete", None, id="delete"),
        pytest.param("put", {**USER_CREATE_BODY, "active": False}, id="replace-deactivate"),
        pytest.param("patch", PATCH_USER_BODY, id="patch-deactivate"),
    )

    @staticmethod
    def _send_deactivation(client: TestClient, method: str, body: dict[str, object] | None):
        url = f"/scim/v2/Users/{USER_ID}"
        if method == "delete":
            return client.delete(url, headers=AUTH_HEADERS)
        return getattr(client, method)(url, json=body, headers=AUTH_HEADERS)

    @pytest.mark.parametrize(("method", "body"), _DEACTIVATION_REQUESTS)
    def test_last_admin_lockout_returns_409_with_guard_reason(
        self,
        client: TestClient,
        method: str,
        body: dict[str, object] | None,
    ) -> None:
        guard = AsyncMock(side_effect=LastAdminLockoutError(org_id=ORG_ID, reason=self._REASON))
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.assert_not_last_admin", new=guard),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock()) as deactivate,
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock()) as delete_user,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = self._send_deactivation(client, method, body)
        assert resp.status_code == 409
        assert_scim_error(resp, 409, scim_type="uniqueness")
        assert self._REASON in resp.json()["detail"]
        guard.assert_awaited_once()
        deactivate.assert_not_awaited()
        delete_user.assert_not_awaited()

    @pytest.mark.parametrize(("method", "body"), _DEACTIVATION_REQUESTS)
    def test_unverifiable_last_admin_guard_returns_503(
        self,
        client: TestClient,
        method: str,
        body: dict[str, object] | None,
    ) -> None:
        guard = AsyncMock(side_effect=LastAdminLockoutUnavailableError(org_id=ORG_ID))
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.assert_not_last_admin", new=guard),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock()) as deactivate,
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock()) as delete_user,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = self._send_deactivation(client, method, body)
        assert resp.status_code == 503
        assert_scim_error(resp, 503)
        assert _MSG_COULD_NOT_VERIFY_LAST in resp.json()["detail"]
        guard.assert_awaited_once()
        deactivate.assert_not_awaited()
        delete_user.assert_not_awaited()

    def test_scim_user_deactivation_locks_memberships_before_last_admin_guard(self, client: TestClient) -> None:
        calls: list[str] = []

        async def _lock(*_args: object, **_kwargs: object) -> list[object]:
            calls.append("memberships")
            return []

        async def _guard(*_args: object, **_kwargs: object) -> None:
            calls.append("advisory")

        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.lock_scim_target_memberships", new=_lock),
            patch("farna.api.routes.scim.assert_not_last_admin", new=_guard),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=PATCH_USER_BODY, headers=AUTH_HEADERS)

        assert resp.status_code == 200, resp.text
        assert calls == ["memberships", "advisory"]

    def test_scim_user_delete_locks_memberships_before_last_admin_guard(self, client: TestClient) -> None:
        calls: list[str] = []

        async def _lock(*_args: object, **_kwargs: object) -> list[object]:
            calls.append("memberships")
            return []

        async def _guard(*_args: object, **_kwargs: object) -> None:
            calls.append("advisory")

        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=make_user()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.lock_scim_target_memberships", new=_lock),
            patch("farna.api.routes.scim.assert_not_last_admin", new=_guard),
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)

        assert resp.status_code == 204
        assert calls == ["memberships", "advisory"]


class TestNoScimRouteSetsOrgRole:
    """ADR 047: SCIM is exempt via FARNA_CONTROL_SCIM_TOKEN, but no route may set an
    org role. ``scim_update_user`` has a *functional* role-UPDATE that must
    stay unwired — prove no SCIM route passes ``org_role``."""

    def test_put_user_with_org_role_field_is_ignored(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_update_user", return_value=_MOCK_USER) as update_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            body = {**USER_CREATE_BODY, "org_role": "admin"}
            resp = client.put(
                f"/scim/v2/Users/{USER_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        update_mock.assert_awaited_once()
        kwargs = update_mock.call_args.kwargs
        assert "org_role" not in kwargs
        assert kwargs.get("role") is None

    def test_patch_user_org_role_path_is_not_applied(self, client: TestClient) -> None:
        mock_user = make_user(org_role="runner")
        with (
            patch("farna.api.routes.scim.scim_get_user", return_value=mock_user),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            body = {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": "org_role", "value": "admin"}],
            }
            resp = client.patch(
                f"/scim/v2/Users/{USER_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidPath")
        assert mock_user.org_role == "runner"

    def test_create_user_org_role_field_is_ignored(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.get_account_by_email", new_callable=AsyncMock, return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
            patch("farna.api.routes.scim.scim_create_user", return_value=_MOCK_USER) as create_mock,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
        ):
            body = {**USER_CREATE_BODY, "org_role": "admin"}
            resp = client.post(
                "/scim/v2/Users",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 201
        create_mock.assert_awaited_once()
        kwargs = create_mock.call_args.kwargs
        assert "org_role" not in kwargs


# ── Group endpoints (unique tests) ──────────────────────────────────


class TestListGroups:
    def test_list_groups_projection_honours_attributes_and_excluded_attributes(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_list_groups", return_value=_MOCK_TEAM_LIST),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            included = client.get(
                "/scim/v2/Groups",
                params={"attributes": "displayName,members.value"},
                headers=AUTH_HEADERS,
            )
            excluded = client.get(
                "/scim/v2/Groups",
                params={"excludedAttributes": "displayName,members"},
                headers=AUTH_HEADERS,
            )
        assert included.status_code == 200, included.text
        included_resource = included.json()["Resources"][0]
        assert set(included_resource) == {"schemas", "id", "meta", "displayName", "members"}
        assert included_resource["members"] == [{"value": str(USER_ID)}]
        assert excluded.status_code == 200, excluded.text
        excluded_body = excluded.json()
        assert excluded_body["totalResults"] == 1
        assert excluded_body["itemsPerPage"] == 1
        assert set(excluded_body["Resources"][0]) == {"schemas", "id", "meta"}

    def test_list_groups_returns_scim_list_response(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_list_groups", return_value=_MOCK_TEAM_LIST),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                "/scim/v2/Groups",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totalResults"] == 1
        assert data["itemsPerPage"] == 1
        assert data["startIndex"] == 1
        assert data["Resources"][0]["displayName"] == "Engineering"

    def test_echoes_stored_external_id(self, client: TestClient) -> None:
        team = make_team(scim_external_id="idp-group-list")
        with (
            patch("farna.api.routes.scim.scim_list_groups", return_value=([team], 1)),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get("/scim/v2/Groups", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["Resources"][0]["externalId"] == "idp-group-list"


class TestCreateGroup:
    def test_returns_201(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post(
                "/scim/v2/Groups",
                json=GROUP_CREATE_BODY,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 201
        data = resp.json()
        assert data["displayName"] == "Engineering"

    def test_create_group_rejects_external_id_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "externalId": "x" * 256}
        resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_group_uses_an_org_member_as_creator(self, client: TestClient) -> None:
        first_membership = make_membership(account_id=USER_ID)
        with (
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[first_membership]),
            patch("farna.api.routes.scim.get_account_by_id", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM) as create_mock,
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=GROUP_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["account_id"] == USER_ID

    def test_create_group_without_a_resolvable_creator_uses_no_creator(self, client: TestClient) -> None:
        first_membership = make_membership(account_id=USER_ID)
        with (
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[first_membership]),
            patch("farna.api.routes.scim.get_account_by_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM) as create_mock,
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=GROUP_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert create_mock.await_args.kwargs["account_id"] is None

    def test_create_group_with_external_id_persists_and_echoes_it(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "externalId": "idp-group-1"}
        with (
            patch("farna.api.routes.scim.scim_get_group_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM) as create_mock,
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["externalId"] == "idp-group-1"
        assert create_mock.await_args.kwargs["external_id"] == "idp-group-1"

    def test_create_group_with_existing_external_id_returns_existing_resource(self, client: TestClient) -> None:
        existing = make_team(id=uuid.uuid4(), scim_external_id="dup-group-ext")
        body = {**GROUP_CREATE_BODY, "externalId": "dup-group-ext"}
        with (
            patch(
                "farna.api.routes.scim.scim_get_group_by_external_id",
                new=AsyncMock(return_value=existing),
            ),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.scim_create_group", new=AsyncMock()) as create_mock,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["id"] == str(existing.id)
        assert resp.json()["externalId"] == "dup-group-ext"
        create_mock.assert_not_awaited()

    def test_create_group_with_new_external_id_creates_a_distinct_resource(self, client: TestClient) -> None:
        created = make_team(id=uuid.uuid4())
        body = {**GROUP_CREATE_BODY, "externalId": "fresh-group-ext"}
        with (
            patch("farna.api.routes.scim.scim_get_group_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_create_group", return_value=created) as create_mock,
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert resp.json()["id"] == str(created.id)
        assert create_mock.await_args.kwargs["external_id"] == "fresh-group-ext"

    def test_create_group_with_unknown_member_rejects_every_member(self, client: TestClient) -> None:
        """FAR-3230: validate every requested member before creating/adding any.

        A request mixing an unknown member and a valid one adds none: the whole
        request is a 400 ``invalidValue`` naming the offending value.
        """
        unknown = "00000000-0000-0000-0000-0000000000ab"
        body = {**GROUP_CREATE_BODY, "members": [{"value": unknown}, {"value": str(USER_ID)}]}
        with (
            patch("farna.api.routes.scim.scim_create_group", return_value=_MOCK_TEAM) as create_group,
            patch("farna.api.routes.scim.get_team_by_name", return_value=None),
            patch("farna.api.routes.scim.list_memberships_for_org", return_value=[]),
            patch("farna.api.routes.scim.scim_get_user", side_effect=only_org_owns(USER_ID)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert unknown in resp.json()["detail"]
        create_group.assert_not_called()
        add_member.assert_not_awaited()


class TestGetGroup:
    def test_projection_honours_attributes_and_excluded_attributes(self, client: TestClient) -> None:
        team = make_team(scim_external_id="idp-group-projection")
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=team),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            included = client.get(
                f"/scim/v2/Groups/{TEAM_ID}",
                params={"attributes": "displayName,members.value"},
                headers=AUTH_HEADERS,
            )
            excluded = client.get(
                f"/scim/v2/Groups/{TEAM_ID}",
                params={"excludedAttributes": "displayName,members,externalId"},
                headers=AUTH_HEADERS,
            )
        assert included.status_code == 200, included.text
        included_body = included.json()
        assert set(included_body) == {"schemas", "id", "meta", "displayName", "members"}
        assert included_body["displayName"] == "Engineering"
        assert included_body["members"] == [{"value": str(USER_ID)}]
        assert "externalId" not in included_body
        assert excluded.status_code == 200, excluded.text
        excluded_body = excluded.json()
        assert set(excluded_body) == {"schemas", "id", "meta"}
        assert excluded_body["meta"]["resourceType"] == "Group"

    @pytest.mark.parametrize("endpoint", ["/scim/v2/Groups", f"/scim/v2/Groups/{TEAM_ID}"])
    @pytest.mark.parametrize("parameter", ["attributes", "excludedAttributes"])
    def test_group_read_endpoints_reject_unknown_projection_path_with_invalid_path(
        self,
        client: TestClient,
        endpoint: str,
        parameter: str,
    ) -> None:
        resp = client.get(endpoint, params={parameter: "userName"}, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidPath")

    def test_returns_200(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(
                f"/scim/v2/Groups/{TEAM_ID}",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["displayName"] == "Engineering"

    def test_echoes_stored_external_id(self, client: TestClient) -> None:
        team = make_team(scim_external_id="idp-group-get")
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=team),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.get(f"/scim/v2/Groups/{TEAM_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["externalId"] == "idp-group-get"


class TestReplaceGroup:
    def test_returns_200(self, client: TestClient) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_update_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=GROUP_CREATE_BODY,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["displayName"] == "Engineering"

    def test_replace_group_rejects_external_id_longer_than_the_column_bound(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "externalId": "x" * 256}
        resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_persists_and_echoes_external_id(self, client: TestClient) -> None:
        body = {**GROUP_CREATE_BODY, "members": [], "externalId": "idp-group-put"}
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=make_team()),
            patch("farna.api.routes.scim.scim_update_group", new=AsyncMock(return_value=make_team())) as update,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["externalId"] == "idp-group-put"
        assert update.await_args.kwargs["external_id"] == "idp-group-put"

    def test_replace_group_with_unknown_member_rejects_without_mutating(self, client: TestClient) -> None:
        """FAR-3230: replace validates all members before renaming/removing/adding."""
        unknown = "00000000-0000-0000-0000-0000000000ac"
        body = {**GROUP_CREATE_BODY, "members": [{"value": unknown}, {"value": str(USER_ID)}]}
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=_MOCK_TEAM),
            patch("farna.api.routes.scim.scim_update_group", return_value=_MOCK_TEAM) as update_group,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]) as list_members,
            patch("farna.api.routes.scim.scim_get_user", side_effect=only_org_owns(USER_ID)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True) as remove_member,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert unknown in resp.json()["detail"]
        update_group.assert_not_called()
        list_members.assert_not_called()
        add_member.assert_not_awaited()
        remove_member.assert_not_called()


class TestPatchGroup:
    def test_add_member_returns_200(self, client: TestClient) -> None:
        mock_team = make_team()
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", return_value=_MOCK_USER),
            patch("farna.api.routes.scim.scim_add_group_member", return_value=None),
            patch("farna.api.routes.scim.scim_list_group_members", return_value=_MOCK_MEMBERSHIPS),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=PATCH_GROUP_ADD_MEMBER,
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["displayName"] == "Engineering"

    def test_add_member_foreign_org_user_is_rejected(self, client: TestClient) -> None:
        """FAR-3230: PATCH add uses the same strict org-scoped member resolution."""
        mock_team = make_team()
        foreign_user_id = uuid.uuid4()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": str(foreign_user_id)}]}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", return_value=None) as mock_get_user,
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as mock_add,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert str(foreign_user_id) in resp.json()["detail"]
        mock_add.assert_not_awaited()
        # The lookup must run against the caller's org, never the client-supplied payload.
        mock_get_user.assert_any_call(ANY, ORG_ID, foreign_user_id, live_only=True)

    def test_add_member_mixed_foreign_and_same_org_adds_none(self, client: TestClient) -> None:
        """FAR-3230: a mixed PATCH add validates every member before adding any."""
        mock_team = make_team()
        foreign_user_id = uuid.uuid4()

        _fake_get_user = only_org_owns(USER_ID)

        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "add",
                    "path": "members",
                    "value": [{"value": str(foreign_user_id)}, {"value": str(USER_ID)}],
                }
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", side_effect=_fake_get_user) as mock_get_user,
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as mock_add,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert str(foreign_user_id) in resp.json()["detail"]
        mock_add.assert_not_awaited()
        mock_get_user.assert_any_call(ANY, ORG_ID, foreign_user_id, live_only=True)

    def test_replace_members_foreign_org_user_is_rejected(self, client: TestClient) -> None:
        """FAR-3230: a PATCH replace with an invalid member mutates nothing."""
        mock_team = make_team()
        foreign_user_id = uuid.uuid4()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "replace",
                    "value": {"displayName": "Engineering", "members": [{"value": str(foreign_user_id)}]},
                }
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_update_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", return_value=None),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as mock_add,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[_MOCK_MEMBERSHIP]) as list_members,
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True) as remove_member,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert str(foreign_user_id) in resp.json()["detail"]
        mock_add.assert_not_awaited()
        list_members.assert_not_called()
        remove_member.assert_not_called()

    def test_replace_members_mixed_foreign_and_same_org_adds_none(self, client: TestClient) -> None:
        """FAR-3230: a mixed PATCH replace validates every member before mutating."""
        mock_team = make_team()
        foreign_user_id = uuid.uuid4()
        existing_member = make_membership(account_id=uuid.uuid4())

        _fake_get_user = only_org_owns(USER_ID)

        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "replace",
                    "value": {
                        "displayName": "Engineering",
                        "members": [{"value": str(foreign_user_id)}, {"value": str(USER_ID)}],
                    },
                }
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_update_group", return_value=mock_team),
            patch("farna.api.routes.scim.scim_get_user", side_effect=_fake_get_user),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as mock_add,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[existing_member]) as list_members,
            patch("farna.api.routes.scim.scim_remove_group_member", return_value=True) as remove_member,
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(
                f"/scim/v2/Groups/{TEAM_ID}",
                json=body,
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert str(foreign_user_id) in resp.json()["detail"]
        mock_add.assert_not_awaited()
        list_members.assert_not_called()
        remove_member.assert_not_called()

    def test_patch_group_external_id_persists_and_echoes_it(self, client: TestClient) -> None:
        team = make_team()
        body = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "externalId", "value": "idp-group-patch"}],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", return_value=team),
            patch("farna.api.routes.scim.scim_update_group", new=AsyncMock(return_value=team)) as update,
            patch("farna.api.routes.scim.scim_list_group_members", return_value=[]),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["externalId"] == "idp-group-patch"
        assert update.await_args.kwargs["external_id"] == "idp-group-patch"


# ── License gate ─────────────────────────────────────────────────────


class TestLicenseGate:
    def test_no_license_returns_402(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(
            settings=lambda: make_settings(license_key=""),
            plan_context=CommunityTier,
        )
        resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 402


# ── SCIM audit actor (FAR-1472) ──────────────────────────────────────


class TestScimAuditPrincipal:
    """``get_scim_audit_principal`` — the FAILURE-path principal (FAR-3232).

    SCIM has no human identity. The resolver must be a MACHINE principal (never
    the org's first admin, which would fabricate a human who did not act), and
    must not need a database session.
    """

    def test_resolves_a_machine_principal_without_a_database(self) -> None:
        principal = get_scim_audit_principal(scim=ScimPrincipal(organisation_id=ORG_ID))
        assert isinstance(principal, TenantPrincipal)
        assert principal.organisation_id == ORG_ID
        assert principal.principal_kind == KIND_MACHINE
        assert principal.client_kind == "scim"
        # The sentinel id is never persisted as the actor (append writes NULL).
        assert principal.account_id == uuid.UUID(int=0)

    def test_does_not_fabricate_the_admin_caller(self) -> None:
        tenant = get_scim_audit_principal(scim=ScimPrincipal(organisation_id=ORG_ID))
        assert tenant.account_id != USER_ID
        assert tenant.principal_kind != "human"


@pytest.mark.parametrize(
    "model",
    [ScimName, ScimEmail, ScimMemberRef, ScimUserRequest, ScimGroupRequest, ScimPatchOperation, ScimPatchRequest],
    ids=["name", "email", "member-ref", "user-request", "group-request", "patch-operation", "patch-request"],
)
def test_request_models_reject_a_non_mapping_body(model: type) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(["not", "a", "mapping"])


@pytest.mark.parametrize("manager_ref", ["/", "https://control.example/scim/v2/Users/"])
@pytest.mark.parametrize(("method", "url"), [("POST", "/scim/v2/Users"), ("PUT", f"/scim/v2/Users/{USER_ID}")])
def test_user_write_rejects_malformed_manager_ref(client: TestClient, method: str, url: str, manager_ref: str) -> None:
    body = {
        "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
        "userName": "jane@example.com",
        ENTERPRISE_USER_SCHEMA_URN: {"manager": {"$ref": manager_ref}},
    }
    resp = client.request(method, url, json=body, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="invalidValue")


def test_user_write_rejects_overlong_manager_ref(client: TestClient) -> None:
    body = {
        "schemas": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
        "userName": "jane@example.com",
        ENTERPRISE_USER_SCHEMA_URN: {"manager": {"$ref": "https://control.example/scim/v2/Users/" + "x" * (SCIM_STRING_MAX_LENGTH + 1)}},
    }
    resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
    assert_scim_error(resp, 400, scim_type="invalidValue")


class TestMixedCaseWritePayloads:
    def test_create_user_mixed_case_payload_persists_canonical_attributes(self, client: TestClient) -> None:
        created = make_user(email="Mixed@Example.com", display_name="Mixed Case")
        membership = make_membership()
        body = {
            "SCHEMAS": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
            "USERNAME": "Mixed@Example.com",
            "DisplayName": "Mixed Case",
            "NAME": {"GIVENNAME": "Mixed", "FamilyName": "Case"},
            "EMAILS": [
                {"VALUE": "Mixed@Example.com", "TYPE": "work", "PRIMARY": True},
                {"value": "mixed.home@example.com", "Type": "home", "Primary": False},
            ],
            "ACTIVE": False,
            "EXTERNALID": "Mixed-Ext-1",
            ENTERPRISE_USER_SCHEMA_URN.upper(): {
                "DEPARTMENT": "Platform",
                "MANAGER": {"VALUE": str(USER_ID)},
            },
        }
        with (
            patch("farna.api.routes.scim.scim_get_user_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=created)) as create_mock,
            patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=False)),
            patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={str(USER_ID): "Manager"})),
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201, resp.text
        response = resp.json()
        assert response["userName"] == "Mixed@Example.com"
        assert response["displayName"] == "Mixed Case"
        assert response["name"]["givenName"] == "Mixed"
        assert response["name"]["familyName"] == "Case"
        assert response["emails"] == [
            {"value": "Mixed@Example.com", "type": "work", "primary": True},
            {"value": "mixed.home@example.com", "type": "home", "primary": False},
        ]
        assert response["active"] is False
        assert response["externalId"] == "Mixed-Ext-1"
        assert response[ENTERPRISE_USER_SCHEMA_URN]["department"] == "Platform"
        assert response[ENTERPRISE_USER_SCHEMA_URN]["manager"] == {
            "value": str(USER_ID),
            "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}",
            "displayName": "Manager",
        }
        assert response["schemas"] == [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN]
        assert create_mock.await_args.kwargs["email"] == "Mixed@Example.com"
        assert create_mock.await_args.kwargs["display_name"] == "Mixed Case"
        assert create_mock.await_args.kwargs["active"] is False
        assert create_mock.await_args.kwargs["external_id"] == "Mixed-Ext-1"
        written = set_attrs.await_args.kwargs["attributes"]
        assert written.display_name == "Mixed Case"
        assert written.name_given == "Mixed"
        assert written.name_family == "Case"
        assert written.emails == [
            {"value": "Mixed@Example.com", "type": "work", "primary": True},
            {"value": "mixed.home@example.com", "type": "home", "primary": False},
        ]
        assert written.department == "Platform"
        assert written.manager_value == str(USER_ID)

    def test_replace_user_mixed_case_payload_persists_canonical_attributes(self, client: TestClient) -> None:
        existing = make_user()
        updated = make_user(email="replaced@example.com", display_name="Replaced Display")
        membership = make_membership()
        body = {
            "SCHEMAS": [USER_SCHEMA_URN, ENTERPRISE_USER_SCHEMA_URN],
            "USERNAME": "replaced@example.com",
            "DISPLAYNAME": "Replaced Display",
            "NAME": {"givenname": "Replaced", "FAMILYNAME": "Name"},
            "EMAILS": [{"Value": "replaced@example.com", "Type": "work", "Primary": True}],
            "externalid": "Replaced-Ext",
            ENTERPRISE_USER_SCHEMA_URN.lower(): {"Division": "Engineering", "MANAGER": {"value": str(USER_ID)}},
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_update_user", new=AsyncMock(return_value=updated)) as update_mock,
            patch("farna.api.routes.scim.scim_set_user_external_id", new=AsyncMock()) as set_external,
            patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200, resp.text
        response = resp.json()
        assert response["displayName"] == "Replaced Display"
        assert response["name"]["givenName"] == "Replaced"
        assert response["name"]["familyName"] == "Name"
        assert response["emails"] == [{"value": "replaced@example.com", "type": "work", "primary": True}]
        assert response["externalId"] == "Replaced-Ext"
        assert response[ENTERPRISE_USER_SCHEMA_URN]["division"] == "Engineering"
        assert update_mock.await_args.kwargs["email"] == "replaced@example.com"
        assert update_mock.await_args.kwargs["display_name"] == "Replaced Display"
        assert set_external.await_args.kwargs["external_id"] == "Replaced-Ext"
        written = set_attrs.await_args.kwargs["attributes"]
        assert written.name_given == "Replaced"
        assert written.emails == [{"value": "replaced@example.com", "type": "work", "primary": True}]
        assert written.division == "Engineering"
        assert written.manager_value == str(USER_ID)

    def test_patch_user_mixed_case_envelope_and_value_objects_persist_canonical_attributes(self, client: TestClient) -> None:
        existing = make_user()
        membership = make_membership()
        body = {
            "SCHEMAS": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "OPERATIONS": [
                {"OP": "REPLACE", "PATH": "DISPLAYNAME", "VALUE": "Patched Display"},
                {"op": "replace", "path": "NAME", "value": {"GivenName": "Patched", "FAMILYNAME": "Name"}},
                {
                    "op": "replace",
                    "path": "EMAILS",
                    "value": [{"VALUE": "patched@example.com", "TYPE": "work", "PRIMARY": True}],
                },
                {"op": "replace", "path": "MANAGER", "value": {"VALUE": str(USER_ID)}},
                {"op": "replace", "path": f"{ENTERPRISE_USER_SCHEMA_URN}:DEPARTMENT", "value": "Platform"},
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=existing)),
            patch("farna.api.routes.scim.scim_set_user_attributes", new=AsyncMock(return_value=membership)) as set_attrs,
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.scim_user_groups_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.scim_user_manager_display_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200, resp.text
        response = resp.json()
        assert response["displayName"] == "Patched Display"
        assert response["name"]["givenName"] == "Patched"
        assert response["name"]["familyName"] == "Name"
        assert response["emails"] == [{"value": "patched@example.com", "type": "work", "primary": True}]
        assert response[ENTERPRISE_USER_SCHEMA_URN]["department"] == "Platform"
        assert response[ENTERPRISE_USER_SCHEMA_URN]["manager"] == {
            "value": str(USER_ID),
            "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}",
        }
        written = set_attrs.await_args.kwargs["attributes"]
        assert written.display_name == "Patched Display"
        assert written.name_given == "Patched"
        assert written.emails == [{"value": "patched@example.com", "type": "work", "primary": True}]
        assert written.department == "Platform"
        assert written.manager_value == str(USER_ID)

    def test_create_group_mixed_case_payload_persists_canonical_values(self, client: TestClient) -> None:
        created = make_team(name="Mixed Group", scim_external_id="Mixed-Group-Ext")
        body = {
            "SCHEMAS": [GROUP_SCHEMA_URN],
            "DISPLAYNAME": "Mixed Group",
            "MEMBERS": [{"VALUE": str(USER_ID), "TYPE": "User", "$REF": f"http://localhost:8000/scim/v2/Users/{USER_ID}"}],
            "EXTERNALID": "Mixed-Group-Ext",
        }
        with (
            patch("farna.api.routes.scim.scim_get_group_by_external_id", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.get_team_by_name", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.list_memberships_for_org", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.scim_create_group", new=AsyncMock(return_value=created)) as create_mock,
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 201, resp.text
        response = resp.json()
        assert response["displayName"] == "Mixed Group"
        assert response["externalId"] == "Mixed-Group-Ext"
        assert response["members"] == [{"value": str(USER_ID), "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}", "type": "User"}]
        assert create_mock.await_args.kwargs["display_name"] == "Mixed Group"
        assert create_mock.await_args.kwargs["external_id"] == "Mixed-Group-Ext"
        assert add_member.await_args.kwargs["user_id"] == USER_ID

    def test_replace_group_mixed_case_payload_updates_canonical_values(self, client: TestClient) -> None:
        group = make_team(name="Replaced Group", scim_external_id="Replaced-Group-Ext")
        body = {
            "SCHEMAS": [GROUP_SCHEMA_URN],
            "DISPLAYNAME": "Replaced Group",
            "MEMBERS": [{"Value": str(USER_ID), "Type": "User"}],
            "externalid": "Replaced-Group-Ext",
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", new=AsyncMock(return_value=group)),
            patch("farna.api.routes.scim.scim_update_group", new=AsyncMock(return_value=group)) as update_mock,
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_list_group_members", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.scim_remove_group_member", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200, resp.text
        response = resp.json()
        assert response["displayName"] == "Replaced Group"
        assert response["externalId"] == "Replaced-Group-Ext"
        assert response["members"] == [{"value": str(USER_ID), "$ref": f"http://localhost:8000/scim/v2/Users/{USER_ID}", "type": "User"}]
        assert update_mock.await_args.kwargs["name"] == "Replaced Group"
        assert update_mock.await_args.kwargs["external_id"] == "Replaced-Group-Ext"
        assert add_member.await_args.kwargs["user_id"] == USER_ID

    def test_patch_group_mixed_case_envelope_and_member_value_objects(self, client: TestClient) -> None:
        group = make_team(name="Mixed Group")
        body = {
            "SCHEMAS": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "OPERATIONS": [
                {"OP": "add", "PATH": "MEMBERS", "VALUE": [{"VALUE": str(USER_ID), "TYPE": "User"}]},
            ],
        }
        with (
            patch("farna.api.routes.scim.scim_get_group", new=AsyncMock(return_value=group)),
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=_MOCK_USER)),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()) as add_member,
            patch("farna.api.routes.scim.scim_list_group_members", new=AsyncMock(return_value=_MOCK_MEMBERSHIPS)),
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
        ):
            resp = client.patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["displayName"] == "Mixed Group"
        assert add_member.await_args.kwargs["user_id"] == USER_ID
