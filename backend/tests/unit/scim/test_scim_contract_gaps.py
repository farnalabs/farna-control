"""FAR-3661: unsupported features, paging adjustment, ``/scim`` errors and audit."""

from collections.abc import Callable, Generator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.scim import refusal_audit
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    ORG_ID,
    USER_CREATE_BODY,
    USER_ID,
    assert_scim_error,
    make_settings,
)

_ROUTE = "farna.api.routes.scim"
_REFUSAL_APPEND = "farna.api.scim.refusal_audit.append_audit_event"
_ROUTE_APPEND = "farna.core.audit_coverage.append_audit_event"


@pytest.fixture(autouse=True)
def scim_environment() -> Generator[None, None, None]:
    from farna.api.main import app
    from farna.auth.scim_auth import get_scim_plan_context
    from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry

    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    refusal_audit.authenticated_budget.reset()
    refusal_audit.anonymous_budget.reset()
    with patch("farna.api.scim.refusal_audit.set_rls_org", new=AsyncMock()), patch(f"{_ROUTE}.set_rls_org"):
        yield
    refusal_audit.authenticated_budget.reset()
    refusal_audit.anonymous_budget.reset()
    app.dependency_overrides.pop(get_scim_plan_context, None)


def _settings() -> object:
    return make_settings(scim_enabled=True, scim_default_org_id=str(ORG_ID))


@pytest.fixture
def client(scim_client: Callable[..., TestClient]) -> TestClient:
    return scim_client(settings=_settings)


class TestUnsupportedFeaturesAreRefused:
    @pytest.mark.parametrize("path", ["/scim/v2/Users?sortBy=userName", "/scim/v2/Groups?SortBy=displayName"])
    def test_sort_by_is_400(self, client: TestClient, path: str) -> None:
        resp = client.get(path, headers=AUTH_HEADERS)
        assert_scim_error(resp, 400, scim_type="invalidValue")

    @pytest.mark.parametrize("method", ["get", "delete"])
    def test_entity_tag_in_if_match_is_412(self, client: TestClient, method: str) -> None:
        headers = {**AUTH_HEADERS, "If-Match": 'W/"wrong"'}
        resp = getattr(client, method)(f"/scim/v2/Users/{USER_ID}", headers=headers)
        assert_scim_error(resp, 412)

    def test_if_match_star_is_accepted(self, client: TestClient) -> None:
        resp = client.get("/scim/v2/ServiceProviderConfig", headers={**AUTH_HEADERS, "If-Match": "*"})
        assert resp.status_code == 200

    def test_anonymous_caller_still_gets_401(self, scim_client: Callable[..., TestClient]) -> None:
        anonymous = scim_client(settings=_settings, principal=False)
        resp = anonymous.get("/scim/v2/Users?sortBy=userName")
        assert_scim_error(resp, 401)


class TestPagingIsAdjustedNotRefused:
    @pytest.mark.parametrize(
        ("query", "start_index", "count"),
        [
            ("count=200", 1, 100),
            ("count=0", 1, 0),
            ("count=-3", 1, 0),
            ("startIndex=0", 1, 20),
            ("startIndex=-5&count=101", 1, 100),
        ],
    )
    @pytest.mark.parametrize(("collection", "crud"), [("Users", "scim_list_users"), ("Groups", "scim_list_groups")])
    def test_values_are_adjusted(self, client: TestClient, collection: str, crud: str, query: str, start_index: int, count: int) -> None:
        with (
            patch(f"{_ROUTE}.{crud}", new=AsyncMock(return_value=([], 7))) as listing,
            patch(f"{_ROUTE}.scim_user_active_map", new=AsyncMock(return_value={})),
            patch(f"{_ROUTE}._load_page_projection", new=AsyncMock(return_value=({}, {}))),
        ):
            resp = client.get(f"/scim/v2/{collection}?{query}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["startIndex"] == start_index
        assert resp.json()["totalResults"] == 7
        assert listing.await_args.kwargs["start_index"] == start_index
        assert listing.await_args.kwargs["count"] == count


class TestEveryScimPathAnswersInScim:
    @pytest.mark.parametrize("path", ["/scim", "/scim/", "/scim/v1/Users"])
    def test_unversioned_path_is_a_scim_404(self, path: str) -> None:
        from farna.api.main import app

        with patch("farna.api.exception_handlers.get_settings", return_value=SimpleNamespace(scim_enabled=True)):
            resp = TestClient(app).get(path, follow_redirects=False)
        assert_scim_error(resp, 404, scim_type="noTarget")


class TestAuditRowsCarryTheRequestId:
    def test_success_event(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTE}.append_machine_audit_event", new=_real_machine_append()),
            patch(_ROUTE_APPEND, new=AsyncMock()) as append,
            patch(f"{_ROUTE}.scim_delete_user_by_id", new=AsyncMock(return_value=True)),
            patch(f"{_ROUTE}.scim_get_user", new=AsyncMock(return_value=_human())),
            patch(f"{_ROUTE}.assert_not_last_admin", new=AsyncMock()),
            patch(f"{_ROUTE}._resolve_scim_admin_caller", new=AsyncMock(return_value=USER_ID)),
            patch(f"{_ROUTE}.scim_membership_is_deleted", new=AsyncMock(return_value=False)),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 204
        assert append.await_args.kwargs["request_id"] == resp.headers["X-Request-ID"]

    def test_refused_attempt(self, client: TestClient) -> None:
        with (
            patch(_ROUTE_APPEND, new=AsyncMock()) as append,
            patch(_REFUSAL_APPEND, new=AsyncMock()) as refusal,
            patch(f"{_ROUTE}.scim_get_user", new=AsyncMock(return_value=None)),
        ):
            resp = client.delete(f"/scim/v2/Users/{USER_ID}", headers=AUTH_HEADERS)
        assert resp.status_code == 404
        assert append.await_args.kwargs["request_id"] == resp.headers["X-Request-ID"]
        refusal.assert_not_awaited()


def _real_machine_append() -> object:
    """The unpatched helper: the autouse stub replaces only the route's name."""
    from farna.core.audit_coverage import append_machine_audit_event

    return append_machine_audit_event


def _human() -> object:
    from tests.unit.scim.helpers import make_user

    return make_user()


class TestRefusalsAreAudited:
    @pytest.mark.parametrize(
        ("method", "path", "status_code"),
        [
            ("post", "/scim/v2/Bulk", 404),
            ("put", "/scim/v2/Users", 405),
            ("get", "/scim/v2/Users?sortBy=userName", 400),
            ("get", "/scim/", 404),
        ],
    )
    def test_unrecorded_refusal_writes_one_event(self, client: TestClient, method: str, path: str, status_code: int) -> None:
        with (
            patch("farna.api.exception_handlers.get_settings", return_value=SimpleNamespace(scim_enabled=True)),
            patch(_REFUSAL_APPEND, new=AsyncMock()) as append,
        ):
            resp = getattr(client, method)(path, headers=AUTH_HEADERS)
        assert resp.status_code == status_code
        append.assert_awaited_once()
        kwargs = append.await_args.kwargs
        assert kwargs["org_id"] == ORG_ID
        assert kwargs["event_type"] == "scim_request_refused"
        assert kwargs["request_id"] == resp.headers["X-Request-ID"]
        assert kwargs["payload_json"]["status_code"] == status_code
        assert kwargs["payload_json"]["authenticated"] is True
        assert kwargs["payload_json"]["principal_kind"] == "machine"
        assert kwargs["payload_json"]["http_method"] == method.upper()
        assert kwargs["payload_json"]["path"] == path.split("?", 1)[0]

    def test_create_without_user_name_writes_exactly_one_event(self, client: TestClient) -> None:
        body = {key: value for key, value in USER_CREATE_BODY.items() if key != "userName"}
        with patch(_ROUTE_APPEND, new=AsyncMock()) as route, patch(_REFUSAL_APPEND, new=AsyncMock()) as refusal:
            resp = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 400
        assert route.await_count + refusal.await_count == 1

    def test_success_writes_nothing(self, client: TestClient) -> None:
        with patch(_REFUSAL_APPEND, new=AsyncMock()) as append:
            resp = client.get("/scim/v2/ServiceProviderConfig", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        append.assert_not_awaited()

    def test_server_fault_is_not_a_refusal(self, client: TestClient) -> None:
        with (
            patch(_REFUSAL_APPEND, new=AsyncMock()) as append,
            patch(f"{_ROUTE}.scim_list_users", new=AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            resp = client.get("/scim/v2/Users", headers=AUTH_HEADERS)
        assert resp.status_code == 500
        append.assert_not_awaited()

    def test_anonymous_traffic_is_bounded(self, scim_client: Callable[..., TestClient]) -> None:
        client = scim_client(settings=_settings, principal=False)
        with patch(_REFUSAL_APPEND, new=AsyncMock()) as append:
            statuses = [client.get("/scim/v2/nope").status_code for _ in range(3)]
            statuses += [client.get("/scim/v2/Users", headers={"Authorization": "Bearer wrong"}).status_code]
        assert statuses == [404, 404, 404, 401]
        append.assert_awaited_once()
        assert append.await_args.kwargs["payload_json"]["authenticated"] is False
        assert "principal_kind" not in append.await_args.kwargs["payload_json"]

    def test_authenticated_traffic_is_bounded_and_drops_are_counted(self, client: TestClient) -> None:
        limit, window = refusal_audit.AUTHENTICATED_BUDGET
        now = [1000.0]
        with (
            patch("farna.api.scim.refusal_audit.time", SimpleNamespace(monotonic=lambda: now[0])),
            patch(_REFUSAL_APPEND, new=AsyncMock()) as append,
        ):
            for _ in range(limit + 3):
                client.get("/scim/v2/nope", headers=AUTH_HEADERS)
            assert append.await_count == limit
            now[0] += window
            client.get("/scim/v2/nope", headers=AUTH_HEADERS)
        assert append.await_count == limit + 1
        assert append.await_args.kwargs["payload_json"]["refusals_not_recorded"] == 3

    def test_failed_write_leaves_the_answer_alone_and_is_logged(self, client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
        with patch(_REFUSAL_APPEND, new=AsyncMock(side_effect=RuntimeError("secret detail"))):
            resp = client.get("/scim/v2/nope", headers=AUTH_HEADERS)
        assert_scim_error(resp, 404, scim_type="noTarget")
        assert "scim.refusal_audit.record_failed" in caplog.text
        assert "secret detail" not in caplog.text

    @pytest.mark.parametrize(
        "overrides",
        [{"scim_enabled": False}, {"scim_enabled": True, "scim_default_org_id": "not-a-uuid"}],
    )
    def test_nothing_is_written_without_an_enabled_surface_and_target(self, scim_client: Callable[..., TestClient], overrides: dict[str, object]) -> None:
        anonymous = scim_client(settings=lambda: make_settings(**overrides), principal=False)
        with patch(_REFUSAL_APPEND, new=AsyncMock()) as append:
            resp = anonymous.get("/scim/v2/nope")
        assert resp.status_code == 404
        append.assert_not_awaited()

    def test_unknown_oauth_path_is_audited(self, client: TestClient) -> None:
        with (
            patch("farna.api.exception_handlers.get_settings", return_value=SimpleNamespace(scim_enabled=True)),
            patch(_REFUSAL_APPEND, new=AsyncMock()) as append,
        ):
            resp = client.post("/scim/oauth/token", headers=AUTH_HEADERS)
        assert resp.status_code == 404
        append.assert_awaited_once()
        kwargs = append.await_args.kwargs
        assert kwargs["event_type"] == "scim_request_refused"
        assert kwargs["payload_json"]["status_code"] == 404
        assert kwargs["payload_json"]["http_method"] == "POST"
        assert kwargs["payload_json"]["path"] == "/scim/oauth/token"
