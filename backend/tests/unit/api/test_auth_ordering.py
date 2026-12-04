"""Authentication answers before request validation on the API surface (FAR-2952).

The contract under test: an unauthenticated caller always gets 401, whatever the
request's shape; an authenticated caller keeps the typed 422 with the offending
field named. These tests cover both sides of that contract and the deliberate
pre-auth allowlist that keeps login, health and the shared-secret channels
reachable (the lockout risk the allowlist exists for).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import get_db_session
from farna.api.main import app
from farna.api.middleware.auth_ordering import API_PATH_PREFIX, is_pre_auth_route
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import CLIENT_KIND_BROWSER, TenantPrincipal, create_access_token
from farna.settings import get_settings
from tests.unit.api.route_introspection import get_all_apiroutes

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")

#: The list routes named in FAR-2952 (minus /api/v1/registry/primitives, which
#: is deliberately public and has no authentication to answer with - see
#: PRE_AUTH_API_ROUTES and the coverage test).
_PROTECTED_LIST_ROUTES: tuple[str, ...] = (
    "/api/v1/pipelines",
    "/api/v1/runs",
    "/api/v1/schemas",
    "/api/v1/templates",
    "/api/v1/triggers",
    "/api/v1/agents",
    "/api/v1/model-backends",
)

#: Malformed query shapes: an out-of-range integer, a non-integer, and a
#: request-shape guard's input (a NUL byte, which the NUL-byte middleware answers
#: with 422 when it runs before authentication - the FAR-2952 defect).
_INVALID_QUERIES: tuple[str, ...] = ("page=0", "page=not-an-integer", "cursor=%00")


def _principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="admin@example.test",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
    )


def _problem_type(problem_type: ProblemType) -> str:
    """The wire ``type`` the API emits for *problem_type* (never hardcoded)."""
    return ProblemDetail.from_type(problem_type=problem_type, detail="probe").type


def _bearer() -> dict[str, str]:
    """A real access token, signed with the SAME key the middleware verifies.

    The authentication-ordering middleware is an ASGI layer, not a dependency, so
    a dependency override cannot bypass it: it decodes the Bearer token with
    ``get_settings().secret_key``. The token must therefore be minted with that
    key, not a test constant.
    """
    token = create_access_token(
        "admin@example.test",
        get_settings().secret_key,
        organisation_id=str(_ORG_ID),
        account_id=str(_ACCOUNT_ID),
        org_role="admin",
        client_kind=CLIENT_KIND_BROWSER,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def authenticated_app(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A client whose authenticated path resolves without a database.

    ``get_current_tenant_user_or_api_key`` and the tenant permission assertion
    are overridden, so an authenticated request reaches request validation (the
    point of these tests) without dialling Postgres. The middleware still sees
    and decodes the real Bearer token: it is registered on the app, not in the
    dependency graph, so overriding a dependency cannot bypass it.
    """

    async def _session() -> AsyncGenerator[MagicMock, None]:
        yield MagicMock()

    app.dependency_overrides[get_current_tenant_user_or_api_key] = _principal
    app.dependency_overrides[get_db_session] = _session
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", AsyncMock())
    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_current_tenant_user_or_api_key, None)
        app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.parametrize("query", _INVALID_QUERIES)
@pytest.mark.parametrize("route", _PROTECTED_LIST_ROUTES)
def test_unauthenticated_invalid_input_is_refused_with_401(route: str, query: str) -> None:
    """No credential + invalid input is 401, never a validation answer."""
    response = TestClient(app).get(f"{route}?{query}")

    assert response.status_code == 401, response.text
    assert response.json()["type"] == _problem_type(ProblemType.UNAUTHORIZED)
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("route", _PROTECTED_LIST_ROUTES)
def test_unauthenticated_valid_input_is_refused_with_401(route: str) -> None:
    response = TestClient(app).get(f"{route}?page=1&page_size=20")

    assert response.status_code == 401, response.text


def test_unauthenticated_undecodable_bearer_is_refused_with_401() -> None:
    """A credential that does not decode is 401 before any validation."""
    response = TestClient(app).get(
        "/api/v1/pipelines?page=0",
        headers={"Authorization": "Bearer not-a-jwt"},
    )

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Invalid or expired token"


def test_a_shape_refusal_with_an_undecodable_bearer_is_401_from_the_guard() -> None:
    """With a pre-routing shape refusal present, the guard decodes the Bearer itself.

    ``page=0`` alone is answered by the route dependency, but a NUL query makes
    the authentication-ordering guard the responder, so an undecodable Bearer is
    refused here with the same ``Invalid or expired token`` wording.
    """
    response = TestClient(app).get(
        "/api/v1/pipelines?cursor=%00",
        headers={"Authorization": "Bearer not-a-jwt"},
    )

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Invalid or expired token"


def test_a_non_bearer_scheme_is_refused_as_unauthenticated() -> None:
    """HTTPBearer is the only accepted scheme, so Basic is unauthenticated."""
    response = TestClient(app).get(
        "/api/v1/pipelines?cursor=%00",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Not authenticated"


def test_an_empty_bearer_credential_is_refused_as_unauthenticated() -> None:
    """A Bearer scheme with no token presents no credential."""
    response = TestClient(app).get(
        "/api/v1/pipelines?cursor=%00",
        headers={"Authorization": "Bearer "},
    )

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Not authenticated"


def test_an_api_key_credential_is_left_to_the_route_dependency(authenticated_app: TestClient) -> None:
    """An ``mk_`` key needs the database, so the guard passes it to the route."""
    response = authenticated_app.get(
        "/api/v1/pipelines?nonsense=1",
        headers={"Authorization": "Bearer mk_livekey"},
    )

    assert response.status_code == 422, response.text
    assert "query.nonsense" in response.json()["detail"]


def test_a_non_api_path_is_not_answered_by_the_auth_guard() -> None:
    """A shape refusal on a non-API path belongs to the shape guard, not auth."""
    response = TestClient(app).get("/healthz?cursor=%00")

    assert response.status_code != 401, response.text


def test_an_options_request_is_not_answered_by_the_auth_guard() -> None:
    """CORS preflight is not an authenticated request; the guard passes it on."""
    response = TestClient(app).request("OPTIONS", "/api/v1/pipelines?cursor=%00")

    assert response.status_code != 401, response.text


def test_unauthenticated_request_carries_the_correlation_id() -> None:
    """The refusal is rendered inside CorrelationIdMiddleware, like every error."""
    response = TestClient(app).get("/api/v1/pipelines?cursor=%00")

    assert response.status_code == 401
    assert response.headers.get("x-request-id")


def test_authenticated_invalid_input_still_returns_the_typed_422(authenticated_app: TestClient) -> None:
    """The authenticated contract is unchanged: a typed 422 naming the field."""
    response = authenticated_app.get("/api/v1/pipelines?page=0", headers=_bearer())

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["type"] == _problem_type(ProblemType.VALIDATION_ERROR)
    assert body["status"] == 422
    assert body["detail"].startswith("query.page:")


def test_authenticated_nul_byte_query_still_returns_422(authenticated_app: TestClient) -> None:
    """The request-shape guard still answers an AUTHENTICATED malformed request."""
    response = authenticated_app.get("/api/v1/pipelines?cursor=%00", headers=_bearer())

    assert response.status_code == 422, response.text
    assert response.json()["type"] == _problem_type(ProblemType.VALIDATION_ERROR)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/healthz", 200),
        ("GET", "/api/v1/license", 200),
        ("GET", "/api/v1/manifest", 200),
        ("GET", "/api/v1/registry/primitives", 200),
        ("GET", "/api/v1/deployment", 500),  # passes auth, fails on the absent database
        ("GET", "/api/v1/auth/login-context", 500),  # passes auth, fails on the absent database
    ],
)
def test_pre_auth_routes_are_not_locked_out(method: str, path: str, expected: int) -> None:
    """A deliberately session-free route must never be answered 401 by the guard.

    The 500 cases prove the REQUEST REACHED THE ROUTE: this environment has no
    database, so the route fails while resolving it. A 401 here would mean the
    allowlist is wrong and the shipped client is locked out.
    """
    response = TestClient(app).request(method, path)

    assert response.status_code == expected, response.text


def _concrete_path(template: str) -> str:
    """Replace every path parameter with a value short of the route's handler."""
    out: list[str] = []
    depth = 0
    for char in template:
        if char == "{":
            depth += 1
            if depth == 1:
                out.append("probe")
        elif char == "}":
            depth -= 1
        elif depth == 0:
            out.append(char)
    return "".join(out)


def test_every_guarded_api_route_refuses_an_unauthenticated_request() -> None:
    """The guard covers every pre-routing shape refusal on every API route.

    Exercises EVERY live ``/api/v1`` route that is not on the pre-auth allowlist
    with an unauthenticated request shaped to trip both pre-routing request-shape
    guards: a NUL byte in the query (the FAR-2952 defect this file exists for)
    and an undeclared query parameter (the FAR-2957 guard, which must never
    answer 422 before authentication). Pre-fix, both shapes answered 422 on
    every one of these routes; post-fix every one answers 401.
    """
    client = TestClient(app)
    checked = 0
    violations: list[str] = []
    for route in get_all_apiroutes(app):
        if not route.path.startswith(API_PATH_PREFIX + "/"):
            continue
        for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"}):
            if is_pre_auth_route(method, route.path):
                continue
            for shape, query in (("nul", "probe=%00"), ("undeclared", "probe=1")):
                checked += 1
                response = client.request(method, f"{_concrete_path(route.path)}?{query}")
                if response.status_code != 401:
                    violations.append(f"{method} {route.path} ({shape}) -> {response.status_code}")

    assert checked > 800, f"expected the whole guarded API surface twice, saw {checked} checks"
    assert not violations, "API routes that did not refuse an unauthenticated request:\n" + "\n".join(violations)
