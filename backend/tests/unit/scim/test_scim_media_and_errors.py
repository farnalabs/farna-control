"""FAR-3224: the SCIM media type and the one SCIM error envelope.

Every success and every failure on the ``/scim`` surface must be served as
``application/scim+json``, and every failure must be the RFC 7644 error
document - never FastAPI's ``{"detail": ...}`` and never the application's
RFC 9457 Problem Details body. These tests exercise the success responses, the
request content types the surface accepts, and the failure paths that originate
outside the route body (authentication, the plan gate, request validation) as
well as inside it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from farna.api.main import app
from farna.api.routes.scim import _scim_error
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    GROUP_CREATE_BODY,
    ORG_ID,
    SCIM_MEDIA_TYPE,
    TEAM_ID,
    USER_CREATE_BODY,
    USER_ID,
    assert_scim_error,
    assert_scim_media_type,
    make_settings,
    make_team,
    make_user,
)

_ERROR_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:Error"


def _team_plan() -> DbPlanContext:
    """A plan context whose tier enables everything the ``team`` licence grants."""
    return DbPlanContext(FeatureFlagRegistry(current_tier="team"))


class _NoScimPlan:
    """A plan context with SCIM switched off, to exercise the 402 gate."""

    def feature_enabled(self, name: str) -> bool:
        return False

    def list_enabled_features(self) -> list[str]:
        return []

    def tier(self) -> str:
        return "community"

    def has_license_key(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    """Default every test to a plan that enables SCIM (tests override to disable)."""
    app.dependency_overrides[get_scim_plan_context] = _team_plan
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


# ── Success responses ────────────────────────────────────────────────


class TestSuccessfulResponsesUseTheScimMediaType:
    def test_discovery_200(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client().get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        assert resp.json()["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"]

    def test_list_200(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(return_value=([make_user()], 1))),
            patch("farna.api.routes.scim.scim_user_active_map", new=AsyncMock(return_value={})),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert_scim_media_type(resp)
        assert resp.json()["totalResults"] == 1

    def test_create_201(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert_scim_media_type(resp)
        assert resp.json()["userName"] == USER_CREATE_BODY["userName"]

    def test_delete_204(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch("farna.api.routes.scim.assert_not_last_admin", new=AsyncMock()),
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 204
        assert_scim_media_type(resp)
        assert not resp.content

    def test_group_create_201(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.get_team_by_name", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.list_memberships_for_org", new=AsyncMock(return_value=[])),
            patch("farna.api.routes.scim.scim_create_group", new=AsyncMock(return_value=make_team())),
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.scim_add_group_member", new=AsyncMock()),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().post("/scim/v2/Groups", json=GROUP_CREATE_BODY, headers=AUTH_HEADERS)
        assert resp.status_code == 201
        assert_scim_media_type(resp)
        assert resp.json()["displayName"] == GROUP_CREATE_BODY["displayName"]


class TestRequestContentTypesAccepted:
    def _post_user(self, client: TestClient, content_type: str):
        headers = {**AUTH_HEADERS, "Content-Type": content_type}
        with (
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.scim_create_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.scim_user_active", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            return client.post("/scim/v2/Users", content=json.dumps(USER_CREATE_BODY), headers=headers)

    def test_accepts_scim_json_body(self, scim_client: Callable[..., TestClient]) -> None:
        resp = self._post_user(scim_client(), "application/scim+json")
        assert resp.status_code == 201
        assert_scim_media_type(resp)

    def test_accepts_application_json_body(self, scim_client: Callable[..., TestClient]) -> None:
        resp = self._post_user(scim_client(), "application/json")
        assert resp.status_code == 201
        assert_scim_media_type(resp)


# ── Error responses ──────────────────────────────────────────────────


class TestAuthenticationErrors:
    def test_missing_token_is_a_scim_error_with_challenge(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client(principal=False).get("/scim/v2/Users")
        assert_scim_error(resp, 401)
        assert resp.headers["www-authenticate"] == "Bearer"

    def test_invalid_token_is_a_scim_error_with_challenge(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client(principal=False).get("/scim/v2/Users", headers={"Authorization": "Bearer wrong-token"})
        assert_scim_error(resp, 401)
        assert resp.headers["www-authenticate"] == "Bearer"

    def test_unconfigured_token_is_a_scim_error(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(settings=lambda: make_settings(scim_token=""), principal=False)
        resp = client.get("/scim/v2/Users", headers={"Authorization": "Bearer any-token"})
        assert_scim_error(resp, 501)


class TestPlanGate:
    def test_plan_gate_is_a_scim_error_not_a_problem_body(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client(plan_context=lambda: _NoScimPlan()).get("/scim/v2/Users", headers=AUTH_HEADERS)
        body = assert_scim_error(resp, 402)
        assert body["detail"] == "scim is not available on your plan"
        assert "title" not in body


class TestRouteFailures:
    def test_unknown_user_is_404_no_target(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=None)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")

    def test_duplicate_user_is_409_uniqueness(self, scim_client: Callable[..., TestClient]) -> None:
        membership = MagicMock()
        membership.deactivated_at = None
        membership.scim_deleted_at = None
        with (
            patch("farna.api.routes.scim.get_account_by_email", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.get_membership_by_account_and_org", new=AsyncMock(return_value=membership)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert_scim_error(resp, 409, scim_type="uniqueness")

    def test_unsupported_patch_operation_is_400_invalid_syntax(self, scim_client: Callable[..., TestClient]) -> None:
        body = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"], "Operations": [{"op": "merge"}]}
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(return_value=make_user())),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidSyntax")

    def test_unsupported_patch_operation_on_group_is_400_invalid_syntax(self, scim_client: Callable[..., TestClient]) -> None:
        body = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"], "Operations": [{"op": "merge"}]}
        with (
            patch("farna.api.routes.scim.scim_get_group", new=AsyncMock(return_value=make_team())),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidSyntax")

    def test_problem_exception_carries_the_status_scim_type(self, scim_client: Callable[..., TestClient]) -> None:
        from farna.api.models.problem import ProblemException, ProblemType

        error = ProblemException(ProblemType.BAD_REQUEST, "invalid group membership")
        with (
            patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(side_effect=error)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get("/scim/v2/Users", headers=AUTH_HEADERS)
        body = assert_scim_error(resp, 400, scim_type="invalidValue")
        assert body["detail"] == "invalid group membership"

    def test_400_on_a_filter_request_is_invalid_filter(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch(
                "farna.api.routes.scim.scim_list_users",
                new=AsyncMock(side_effect=HTTPException(status_code=400, detail="Unsupported filter")),
            ),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get("/scim/v2/Users?filter=userName%20co%20%22a%22", headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidFilter")

    def test_explicit_scim_type_is_carried(self, scim_client: Callable[..., TestClient]) -> None:
        error = _scim_error(400, "Invalid attribute path 'nickName'", "invalidPath")
        with (
            patch("farna.api.routes.scim.scim_get_user", new=AsyncMock(side_effect=error)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().put(f"/scim/v2/Users/{USER_ID}", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidPath")

    def test_unexpected_error_is_500_scim(self, scim_client: Callable[..., TestClient]) -> None:
        with (
            patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(side_effect=ValueError("boom"))),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert_scim_error(resp, 500)

    def test_database_failure_is_503_scim(self, scim_client: Callable[..., TestClient]) -> None:
        error = SQLAlchemyError("mock", "connection error", Exception("mock connection failure"))
        with (
            patch("farna.api.routes.scim.scim_list_users", new=AsyncMock(side_effect=error)),
            patch("farna.api.routes.scim.set_rls_org"),
        ):
            resp = scim_client().get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert_scim_error(resp, 503)


class TestRequestValidationMapsTo400:
    """A FastAPI request-validation failure is 400 invalidValue on the SCIM surface."""

    PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            pytest.param("post", "/scim/v2/Users", id="create-user"),
            pytest.param("put", f"/scim/v2/Users/{USER_ID}", id="replace-user"),
            pytest.param("post", "/scim/v2/Groups", id="create-group"),
            pytest.param("put", f"/scim/v2/Groups/{TEAM_ID}", id="replace-group"),
        ],
    )
    def test_malformed_json_is_400_invalid_syntax(
        self,
        method: str,
        path: str,
        scim_client: Callable[..., TestClient],
    ) -> None:
        response = getattr(scim_client(), method)(path, content=b"{", headers={**AUTH_HEADERS, "Content-Type": "application/scim+json"})
        assert_scim_error(response, 400, scim_type="invalidSyntax")

    def test_create_user_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {**USER_CREATE_BODY, "schemas": "urn:ietf:params:scim:schemas:core:2.0:User"}
        resp = scim_client().post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_user_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {**USER_CREATE_BODY, "schemas": "urn:ietf:params:scim:schemas:core:2.0:User"}
        resp = scim_client().put(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_create_group_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {**GROUP_CREATE_BODY, "schemas": "urn:ietf:params:scim:schemas:core:2.0:Group"}
        resp = scim_client().post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_replace_group_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {**GROUP_CREATE_BODY, "schemas": "urn:ietf:params:scim:schemas:core:2.0:Group"}
        resp = scim_client().put(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_user_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {"schemas": [self.PATCH_SCHEMA], "Operations": "not-a-list"}
        resp = scim_client().patch(f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    def test_patch_group_validation_error_is_400_invalid_value(self, scim_client: Callable[..., TestClient]) -> None:
        body = {"schemas": [self.PATCH_SCHEMA], "Operations": "not-a-list"}
        resp = scim_client().patch(f"/scim/v2/Groups/{TEAM_ID}", json=body, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")


class TestSurfaceLevelErrors:
    def test_search_requires_authentication(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client(principal=False).post("/scim/v2/.search")
        assert_scim_error(resp, 401)

    def test_search_is_a_scim_501_when_authenticated(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client().post("/scim/v2/.search", headers=AUTH_HEADERS)
        assert_scim_error(resp, 501)
        assert "not implemented" in resp.json()["detail"]

    def test_unknown_scim_path_is_a_scim_404(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client().get("/scim/v2/NoSuchThing", headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")

    @pytest.mark.parametrize("path", ["/scim", "/scim/"])
    def test_bare_scim_paths_are_scim_errors_not_redirects_or_problem_bodies(self, scim_client: Callable[..., TestClient], path: str) -> None:
        """FAR-3661 (AC12): /scim and /scim/ answer a SCIM 404, never HTML or problem+json."""
        resp = scim_client().get(path, headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")

    def test_wrong_method_is_a_scim_405_with_allow(self, scim_client: Callable[..., TestClient]) -> None:
        resp = scim_client().put("/scim/v2/ServiceProviderConfig", json={}, headers=AUTH_HEADERS)
        assert_scim_error(resp, 405)
        assert "GET" in resp.headers["allow"]

    def test_unknown_scim_path_is_problem_details_when_feature_off(
        self,
        scim_client: Callable[..., TestClient],
    ) -> None:
        from types import SimpleNamespace

        with patch("farna.api.exception_handlers.get_settings", return_value=SimpleNamespace(scim_enabled=False)):
            resp = scim_client().get("/scim/v2/NoSuchThing", headers=AUTH_HEADERS)
        assert resp.status_code == 404
        assert resp.json()["type"].startswith("urn:problem:modulo:")


class TestRateLimitMapping:
    def test_a_429_carries_retry_after_and_the_scim_envelope(self, scim_client: Callable[..., TestClient]) -> None:
        def _over_the_limit() -> object:
            raise HTTPException(
                status_code=429,
                detail="Too many SCIM requests",
                headers={"Retry-After": "60"},
            )

        resp = scim_client(plan_context=_over_the_limit).get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert_scim_error(resp, 429, scim_type="tooMany")
        assert resp.headers["retry-after"] == "60"


# ── The renderer itself ──────────────────────────────────────────────


class TestErrorRenderer:
    def test_scim_path_matches_the_whole_scim_surface(self) -> None:
        """FAR-3661: /scim and /scim/ are the SCIM surface too, never lookalikes."""
        from farna.api.scim.errors import is_scim_path

        assert is_scim_path("/scim")
        assert is_scim_path("/scim/")
        assert is_scim_path("/scim/v2")
        assert is_scim_path("/scim/v2/Users")
        assert is_scim_path("/scim/v20")
        assert not is_scim_path("/scimfoo")
        assert not is_scim_path("/api/v1/scim/v2")

    def test_status_is_a_string_and_the_schema_is_the_error_urn(self) -> None:
        from farna.api.scim.errors import scim_error_body

        body = scim_error_body(409, "conflict", "uniqueness")
        assert body == {
            "schemas": [_ERROR_SCHEMA_URN],
            "detail": "conflict",
            "status": "409",
            "scimType": "uniqueness",
        }

    def test_scim_type_is_omitted_when_none(self) -> None:
        from farna.api.scim.errors import scim_error_body

        assert "scimType" not in scim_error_body(503, "unavailable")

    def test_response_carries_the_media_type(self) -> None:
        from farna.api.scim.errors import scim_error_response

        response = scim_error_response(400, "bad", scim_type="invalidValue")
        assert response.media_type == SCIM_MEDIA_TYPE
        assert response.status_code == 400


class TestDetailReduction:
    """FastAPI's detail shapes all reduce to the one SCIM ``detail`` string."""

    def test_plain_string(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text("boom") == "boom"

    def test_mapping_uses_its_detail_key(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text({"detail": "nested", "error": "code"}) == "nested"

    def test_mapping_falls_through_to_its_error_key(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text({"detail": 1, "error": "code"}) == "code"

    def test_mapping_without_a_string_value_joins_scalars(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text({"first": "a", "second": "b"}) == "a; b"

    def test_sequence_joins_scalars(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text(["a", 2]) == "a; 2"

    def test_bytes_are_not_treated_as_a_sequence(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text(b"x") == "b'x'"

    def test_none_names_the_failure(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text(None) == "The SCIM request failed"

    def test_scalar_is_stringified(self) -> None:
        from farna.api.scim.errors import _detail_text

        assert _detail_text(7) == "7"

    def test_join_with_nothing_usable_is_a_generic_message(self) -> None:
        from farna.api.scim.errors import _join_values

        assert _join_values([None, object()]) == "The SCIM request is invalid"

    def test_validation_error_with_no_entries_is_generic(self) -> None:
        from farna.api.scim.errors import _validation_detail

        assert _validation_detail(RequestValidationError([])) == "The request is invalid"

    def test_validation_error_names_the_offending_field(self) -> None:
        from farna.api.scim.errors import _validation_detail

        error = RequestValidationError([{"type": "missing", "loc": ("body", "userName"), "msg": "Field required", "input": {}}])
        assert _validation_detail(error) == "userName: Field required"

    def test_validation_error_without_a_location_is_the_message(self) -> None:
        from farna.api.scim.errors import _validation_detail

        error = RequestValidationError([{"type": "value_error", "loc": (), "msg": "Bad value", "input": {}}])
        assert _validation_detail(error) == "Bad value"


class TestErrorRenderingInstallation:
    """The route handler wrapper swaps the scope handler map only for its request."""

    @staticmethod
    def _run(scope: dict[str, object], handle) -> None:
        from farna.api.scim.errors import _handle_with_scim_errors

        asyncio.run(_handle_with_scim_errors(handle, scope, AsyncMock(), AsyncMock()))

    def test_absent_handler_map_is_installed_then_removed(self) -> None:
        seen: dict[str, object] = {}

        async def _handle(scope: dict[str, object], receive: object, send: object) -> None:
            seen["present"] = "starlette.exception_handlers" in scope

        scope: dict[str, object] = {"type": "http", "method": "GET"}
        self._run(scope, _handle)
        assert seen["present"] is True
        assert "starlette.exception_handlers" not in scope

    def test_installed_handler_map_is_restored(self) -> None:
        original = ({}, {})

        async def _handle(scope: dict[str, object], receive: object, send: object) -> None:
            pass

        scope: dict[str, object] = {"type": "http", "method": "GET", "starlette.exception_handlers": original}
        self._run(scope, _handle)
        assert scope["starlette.exception_handlers"] is original

    def test_non_http_scope_passes_through_untouched(self) -> None:
        seen: dict[str, object] = {}

        async def _handle(scope: dict[str, object], receive: object, send: object) -> None:
            seen["present"] = "starlette.exception_handlers" in scope

        scope: dict[str, object] = {"type": "lifespan"}
        self._run(scope, _handle)
        assert seen["present"] is False

    def test_install_wraps_an_apiroute_and_ignores_other_routes(self) -> None:
        from fastapi.routing import APIRoute

        from farna.api.scim.errors import install_scim_error_rendering

        async def _endpoint() -> dict[str, object]:
            return {}

        route = APIRoute("/scim-test", _endpoint)
        original = route.handle
        install_scim_error_rendering([route, object()])
        assert route.handle is not original


class TestRefusedRequestAudit:
    """FAR-3661: refusals/unknown SCIM requests are audited with the request id."""

    def _client(self, scim_client: Callable[..., TestClient]) -> TestClient:
        return scim_client(settings=lambda: make_settings(scim_default_org_id=str(ORG_ID)))

    def test_unknown_bulk_path_writes_a_machine_refusal_event(self, scim_client: Callable[..., TestClient]) -> None:
        client = self._client(scim_client)
        with patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as emit:
            resp = client.post(
                "/scim/v2/Bulk",
                json={"schemas": ["urn:ietf:params:scim:api:messages:2.0:BulkRequest"], "Operations": []},
                headers=AUTH_HEADERS,
            )
        assert_scim_error(resp, 404, scim_type="noTarget")
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_request_rejected"
        assert kwargs["outcome"] == "error"
        assert kwargs["extra_payload"] == {"status": "404"}
        assert kwargs["request"].state.request_id == resp.headers["X-Request-ID"]
        assert isinstance(kwargs["request"].state.request_id, str)

    def test_wrong_method_writes_a_machine_refusal_event(self, scim_client: Callable[..., TestClient]) -> None:
        client = self._client(scim_client)
        with patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as emit:
            resp = client.put("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)
        assert_scim_error(resp, 405)
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_request_rejected"
        assert kwargs["outcome"] == "error"
        assert kwargs["extra_payload"] == {"status": "405"}

    def test_malformed_json_is_audited_once(self, scim_client: Callable[..., TestClient]) -> None:
        client = self._client(scim_client)
        with (
            patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as refusal_emit,
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append,
        ):
            resp = client.post(
                "/scim/v2/Users",
                content=b'{"schemas": [',
                headers={**AUTH_HEADERS, "Content-Type": SCIM_MEDIA_TYPE},
            )
        assert_scim_error(resp, 400, scim_type="invalidSyntax")
        assert append.await_count + refusal_emit.await_count == 1
        if append.await_count:
            assert append.call_args.kwargs["event_type"] == "scim_user_created"

    def test_create_without_username_uses_the_route_audit_once(self, scim_client: Callable[..., TestClient]) -> None:
        client = self._client(scim_client)
        with (
            patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as refusal_emit,
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append,
        ):
            resp = client.post("/scim/v2/Users", json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"]}, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["event_type"] == "scim_user_created"
        assert kwargs["payload_json"]["outcome"] == "error"
        assert kwargs["request_id"] == resp.headers["X-Request-ID"]
        refusal_emit.assert_not_called()

    def test_route_append_failure_falls_back_to_one_refusal_event(self, scim_client: Callable[..., TestClient]) -> None:
        """FAR-3661: a failed route-level append must not suppress the refusal fallback."""
        client = self._client(scim_client)
        attempts = AsyncMock(side_effect=[RuntimeError("db down"), None])
        with patch("farna.core.audit_coverage.append_audit_event", new=attempts):
            resp = client.post("/scim/v2/Users", json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"]}, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")
        assert attempts.await_count == 2
        route_call, refusal_call = attempts.call_args_list
        assert route_call.kwargs["event_type"] == "scim_user_created"
        assert route_call.kwargs["payload_json"]["outcome"] == "error"
        assert refusal_call.kwargs["event_type"] == "scim_request_rejected"
        assert refusal_call.kwargs["payload_json"]["outcome"] == "error"
        assert refusal_call.kwargs["request_id"] == resp.headers["X-Request-ID"]
        successful_events = [call for call in attempts.call_args_list if call.kwargs["event_type"] == "scim_request_rejected"]
        assert len(successful_events) == 1

    def test_unauthenticated_scim_error_is_not_audited(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(settings=lambda: make_settings(scim_default_org_id=str(ORG_ID)), principal=False)
        with patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as emit:
            resp = client.get("/scim/v2/Users")
        assert_scim_error(resp, 401)
        emit.assert_not_called()

    def test_refusal_audit_skips_when_scim_is_disabled(self) -> None:
        from types import SimpleNamespace

        from farna.api.scim.refusal_audit import _authenticated_org
        from farna.settings import get_settings

        app = SimpleNamespace(dependency_overrides={get_settings: lambda: make_settings(scim_enabled=False)})
        assert _authenticated_org({"type": "http", "app": app}) is None

    async def test_refusal_audit_persist_failure_is_logged_not_raised(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.api.scim.refusal_audit import _record_refusal

        request = MagicMock()
        with (
            patch("farna.api.scim.refusal_audit._persist_refusal", new=AsyncMock(side_effect=RuntimeError("db down"))),
            caplog.at_level(logging.WARNING, logger="farna.api.scim.refusal_audit"),
        ):
            await _record_refusal(request, ORG_ID, 404)
        assert any(record.message == "scim.refusal_audit_failed" for record in caplog.records)

    async def test_refusal_audit_cancellation_propagates(self) -> None:
        from farna.api.scim.refusal_audit import _record_refusal

        request = MagicMock()
        with (
            patch("farna.api.scim.refusal_audit._persist_refusal", new=AsyncMock(side_effect=asyncio.CancelledError())),
            pytest.raises(asyncio.CancelledError),
        ):
            await _record_refusal(request, ORG_ID, 404)


class TestAuthenticatedThrottleRefusalAudit:
    """FAR-3661: an authenticated 429 from the SCIM limiter is audited once."""

    def test_authenticated_429_through_refusal_audit_and_limiter_records_one_event(self) -> None:
        from collections.abc import AsyncGenerator
        from unittest.mock import AsyncMock

        from fastapi import FastAPI

        from farna.api.middleware.correlation_id import CorrelationIdMiddleware
        from farna.api.middleware.rate_limiter import ScimRateLimitMiddleware
        from farna.api.scim.refusal_audit import ScimRefusalAuditMiddleware
        from farna.core.audit_coverage import audit_session
        from farna.settings import get_settings
        from tests.unit.api.mock_session import configure_mock_session
        from tests.unit.scim.helpers import SCIM_TOKEN, make_settings

        class _ExhaustedRegistry:
            async def check(self, _key: str, _max_requests: int, _window_seconds: int) -> tuple[bool, int]:
                return False, 30

        settings = make_settings(scim_enabled=True, scim_default_org_id=str(ORG_ID))
        app = FastAPI()
        calls: list[str] = []

        @app.get("/scim/v2/Users")
        async def _route() -> dict[str, str]:  # pragma: no cover - the limiter refuses first
            calls.append("route")
            return {"ok": "true"}

        app.add_middleware(ScimRateLimitMiddleware, settings=settings, registry=_ExhaustedRegistry())
        app.add_middleware(ScimRefusalAuditMiddleware)
        app.add_middleware(CorrelationIdMiddleware)
        app.dependency_overrides[get_settings] = lambda: settings

        async def _audit_session() -> AsyncGenerator[AsyncMock, None]:
            yield configure_mock_session(AsyncMock(), allow_empty_execute=True)

        app.dependency_overrides[audit_session] = _audit_session

        with patch("farna.api.scim.refusal_audit.append_machine_audit_event", new=AsyncMock()) as emit:
            resp = TestClient(app).get("/scim/v2/Users", headers={"Authorization": f"Bearer {SCIM_TOKEN}"})

        assert_scim_error(resp, 429, scim_type="tooMany")
        assert resp.headers["retry-after"] == "30"
        assert not calls
        emit.assert_awaited_once()
        kwargs = emit.call_args.kwargs
        assert kwargs["event_type"] == "scim_request_rejected"
        assert kwargs["outcome"] == "error"
        assert kwargs["extra_payload"] == {"status": "429"}
        assert kwargs["request"].state.request_id == resp.headers["X-Request-ID"]
        assert isinstance(kwargs["request"].state.request_id, str)

    def test_unreadable_token_override_fails_closed_with_scim_503(self) -> None:
        """FAR-3661: a persistence read failure is a 503, never a fallback to a stale token."""
        from unittest.mock import AsyncMock

        from fastapi import FastAPI

        from farna.api.middleware.rate_limiter import (
            ScimRateLimitMiddleware,
            ScimTokenOverrideMiddleware,
            _NoopRateLimiter,
        )
        from farna.core.runtime_config.durable import DurableOverrideError
        from farna.settings import get_settings
        from tests.unit.scim.helpers import AUTH_HEADERS, make_settings

        settings = make_settings(scim_enabled=True)
        app = FastAPI()

        @app.get("/scim/v2/Users")
        async def _route() -> dict[str, str]:  # pragma: no cover - refresh refuses first
            return {"ok": "true"}

        app.add_middleware(ScimRateLimitMiddleware, settings=settings, registry=_NoopRateLimiter())
        app.add_middleware(ScimTokenOverrideMiddleware, settings=settings)
        app.dependency_overrides[get_settings] = lambda: settings
        with patch(
            "farna.api.middleware.rate_limiter._refresh_scim_token_override",
            new=AsyncMock(side_effect=DurableOverrideError("corrupt persisted override")),
        ):
            resp = TestClient(app).get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert_scim_error(resp, 503)


def test_unhandled_dependency_exception_is_logged_and_rendered_as_scim(
    caplog: pytest.LogCaptureFixture,
    scim_client: Callable[..., TestClient],
) -> None:
    """An exception escaping a dependency (outside the route body) is still SCIM.

    This is the wrapper's server-side backstop: the route's own ``except
    Exception`` arm cannot see a dependency failure, so without this branch the
    response would be a Problem Details 500.
    """

    def _boom() -> object:
        raise ValueError("boom")

    with caplog.at_level(logging.ERROR, logger="farna.api.scim.errors"):
        resp = scim_client(plan_context=_boom).get("/scim/v2/Users", headers=AUTH_HEADERS)
    assert_scim_error(resp, 500)
    assert any(record.message == "scim.unhandled_error" for record in caplog.records)
