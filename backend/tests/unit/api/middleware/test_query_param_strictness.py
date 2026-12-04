"""Undeclared query parameters are refused with a typed 422 naming them (FAR-2957).

The document is the contract, so these tests derive the allowed set from
``app.openapi()`` and cover three things:

* the rule itself (declared accepted, unknown rejected, path-item parameters
  merged, HEAD matched through GET, non-matching paths left to the router);
* the ordering contract from FAR-2952 (an unauthenticated caller gets 401, not
  this 422);
* every query parameter set the shipped frontend and CLI actually send, applied
  to the REAL contract, so a caller that would now break is caught here rather
  than in production.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import get_db_session
from farna.api.main import app
from farna.api.middleware.query_param_strictness import (
    StrictQueryParameterMiddleware,
    build_query_contracts,
    undeclared_query_parameters,
)
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import CLIENT_KIND_BROWSER, TenantPrincipal, create_access_token
from farna.settings import get_settings

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _scope(path: str, method: str, query: str) -> dict[str, object]:
    return {
        "type": "http",
        "path": path,
        "method": method,
        "query_string": query.encode("latin-1"),
    }


def _problem_type(problem_type: ProblemType) -> str:
    """The wire ``type`` the API emits for *problem_type* (never hardcoded)."""
    return ProblemDetail.from_type(problem_type=problem_type, detail="probe").type


def _bearer() -> dict[str, str]:
    """A real access token, signed with the key the auth-ordering ASGI layer uses.

    The authentication-ordering middleware decodes the Bearer token with
    ``get_settings().secret_key`` and is not bypassable by a dependency override,
    so the token must be minted with that key rather than a test constant.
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
    """A client whose authenticated path reaches this middleware without a DB."""

    async def _session() -> AsyncGenerator[MagicMock, None]:
        yield MagicMock()

    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="admin@example.test",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_db_session] = _session
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", AsyncMock())
    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_current_tenant_user_or_api_key, None)
        app.dependency_overrides.pop(get_db_session, None)


# ---------------------------------------------------------------------------
# The rule itself
# ---------------------------------------------------------------------------


def test_contract_is_built_from_the_document() -> None:
    contracts = build_query_contracts(app.openapi())

    get_paths = {(contract.pattern.pattern, contract.allowed) for contract in contracts["GET"]}
    assert any("/api/v1/pipelines" in pattern and "page_size" in allowed for pattern, allowed in get_paths)
    # POST /api/v1/pipelines has no query parameters of its own, so an unknown
    # name on the POST is rejected while the GET accepts it.
    post_allowed = {name for contract in contracts["POST"] for name in contract.allowed if "pipelines" in contract.pattern.pattern}
    assert "page_size" not in post_allowed


def test_declared_parameter_is_accepted() -> None:
    assert not undeclared_query_parameters(_scope("/api/v1/pipelines", "GET", "page_size=20&page=1"), app)


def test_unknown_parameter_is_reported_by_name() -> None:
    assert undeclared_query_parameters(_scope("/api/v1/pipelines", "GET", "page_size=20&nonsense=1"), app) == ("nonsense",)


def test_head_is_matched_through_the_get_operation() -> None:
    assert undeclared_query_parameters(_scope("/api/v1/pipelines", "HEAD", "page_size=20&nonsense=1"), app) == ("nonsense",)


def test_unmatched_path_and_non_api_path_are_not_judged() -> None:
    assert not undeclared_query_parameters(_scope("/api/v1/no-such-route", "GET", "nonsense=1"), app)
    assert not undeclared_query_parameters(_scope("/healthz", "GET", "cache_buster=1"), app)


def test_idp_controlled_callback_query_is_not_judged() -> None:
    """The OIDC callback's query string is composed by the IdP, not our client.

    Success carries ``code``/``state``; failure carries ``error`` and friends.
    The authorisation server owns that set (RFC 6749), so the closed-parameter
    contract cannot apply - refusing an undeclared name here would 422 the
    browser mid-SSO instead of completing or redirecting the flow.
    """
    assert not undeclared_query_parameters(_scope("/api/v1/auth/oidc/google/callback", "GET", "code=authcode123&state=signed"), app)
    assert not undeclared_query_parameters(_scope("/api/v1/auth/oidc/google/callback", "GET", "error=access_denied&error_description=no"), app)


def test_path_item_level_parameters_are_merged() -> None:
    schema = {
        "paths": {
            "/api/v1/thing": {
                "parameters": [{"name": "shared", "in": "query"}],
                "get": {"parameters": [{"name": "own", "in": "query"}]},
            }
        }
    }
    contracts = build_query_contracts(schema)

    assert contracts["GET"][0].allowed == frozenset({"shared", "own"})


# ---------------------------------------------------------------------------
# Ordering: FAR-2952 still holds
# ---------------------------------------------------------------------------


def test_unauthenticated_undeclared_parameter_is_401_not_422() -> None:
    """Authentication answers first; the strictness check never sees this request."""
    response = TestClient(app).get("/api/v1/pipelines?nonsense=1")

    assert response.status_code == 401, response.text


def test_authenticated_undeclared_parameter_is_the_typed_422(authenticated_app: TestClient) -> None:
    response = authenticated_app.get("/api/v1/pipelines?page_size=20&nonsense=1", headers=_bearer())

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["type"] == _problem_type(ProblemType.VALIDATION_ERROR)
    assert body["detail"] == "query.nonsense: Extra inputs are not permitted"


def test_public_operation_rejects_an_undeclared_parameter_without_a_credential() -> None:
    """A public operation has no authentication to answer first; the rule applies."""
    response = TestClient(app).get("/api/v1/registry/primitives?limit=200")

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "query.limit: Extra inputs are not permitted"


# ---------------------------------------------------------------------------
# Shipped callers: the enumeration derived from the frontend and the CLI
# ---------------------------------------------------------------------------
#
# Every query parameter set a shipped caller sends, operation by operation.
# Frontend rows come from the ``api.GET(..., { params: { query: ... } })`` call
# sites and the raw ``useApi().get(...?...)`` URLs in ``frontend/src``; CLI rows
# come from ``backend/src/farna/cli/apply/executor.py`` (``_get_paginated`` sends
# page/page_size on every paginated read). Any row failing here means this change
# would break a shipped caller, not merely a hypothetical one.
_SHIPPED_CALLER_QUERIES: tuple[tuple[str, str, str], ...] = (
    # --- Frontend ---------------------------------------------------------
    ("GET", "/api/v1/pipelines", "page_size=100&folder_id=11111111-1111-1111-1111-111111111111"),
    ("GET", "/api/v1/pipelines", "page_size=1"),
    ("GET", "/api/v1/pipelines", "page_size=100"),
    ("GET", "/api/v1/runs", "status=running&trigger_type=webhook&search=x&page=1&page_size=20&cursor=abc"),
    ("GET", "/api/v1/schemas", ""),
    ("GET", "/api/v1/templates", ""),
    ("GET", "/api/v1/triggers", "pipeline_id=11111111-1111-1111-1111-111111111111&page_size=100"),
    ("GET", "/api/v1/agents", ""),
    ("GET", "/api/v1/model-backends", "page=1&page_size=100"),
    ("GET", "/api/v1/evals", "page=1&page_size=100&eval_type=model_judge"),
    ("GET", "/api/v1/registry/primitives", "primitive_type=workflow&page_size=100"),
    (
        "GET",
        "/api/v1/analytics/query",
        "group_by=day&date_from=2026-11-01&date_to=2026-11-30&limit=1000&dimension=status&trigger_type=webhook&status=completed&pipeline_id=x&folder_id=y&error_code=z",
    ),
    ("GET", "/api/v1/analytics/capacity", "window_minutes=60&interval_seconds=300&stall_intervals=3&pipeline_id=x"),
    ("GET", "/api/v1/analytics/export", "date_from=2026-11-01&date_to=2026-11-30&format=csv&limit=100&offset=0&pipeline_id=x"),
    ("GET", "/api/v1/errors", "status=open&level=error&source=backend&environment=production&search=x&limit=50&offset=0"),
    ("GET", "/api/v1/errors/instance", "status=open&level=error&source=backend&environment=production&search=x&limit=50&offset=0"),
    ("GET", "/api/v1/errors/11111111-1111-1111-1111-111111111111/events", "limit=50&offset=0"),
    ("GET", "/api/v1/errors/instance/11111111-1111-1111-1111-111111111111/events", "limit=50&offset=0"),
    ("GET", "/api/v1/notifications/in-app", "page=1&page_size=20&level=info&scope=org&category=run&status=unread"),
    ("GET", "/api/v1/notifications/in-app/dashboard", "limit=5"),
    ("GET", "/api/v1/admin/users", "page=1&page_size=100"),
    ("GET", "/api/v1/admin/users/invitations", "page=1&page_size=100"),
    (
        "GET",
        "/api/v1/admin/notifications/deliveries",
        "limit=50&cursor=abc&status=failed&event_type=run.failed&from=2026-11-01&to=2026-11-30",
    ),
    ("GET", "/api/v1/metrics/web-vitals/summary", "days=7"),
    ("GET", "/api/v1/metrics/web-vitals/timeseries", "metric_name=lcp&days=7"),
    ("GET", "/api/v1/mcp/oauth/consent/context", "state=abc"),
    ("GET", "/api/v1/runs/11111111-1111-1111-1111-111111111111/events", "since_seq=12"),
    (
        "GET",
        "/api/v1/lifecycle-maps/11111111-1111-1111-1111-111111111111/journeys",
        "limit=50&updated_since=2026-11-01&status=running&cursor=abc",
    ),
    (
        "GET",
        "/api/v1/pipelines/11111111-1111-1111-1111-111111111111/snapshots",
        "page_size=2&exclude_created_kind=agent&exclude_created_kind=trigger&exclude_drafts=true&page=1",
    ),
    ("GET", "/api/v1/evidence/risk-assessment", "key_prefix=x&pipeline_id=y&days=7&action=block&limit=100"),
    ("GET", "/api/v1/dashboard/summary", "days=7"),
    ("GET", "/api/v1/composite-templates", "page=1&page_size=100"),
    # PipelineListView's "Last Run" column: GET /api/v1/runs declares no
    # sort_by/sort_order, so the caller now sends page_size only (the list is
    # always created_at DESC server-side).
    ("GET", "/api/v1/runs", "page_size=100"),
    # AdminAuditView: the events page and the export pager.
    ("GET", "/api/v1/admin/audit", "limit=50&cursor=abc&event_type=run.failed&user_id=x&entity_type=run&from_date=a&to_date=b"),
    (
        "GET",
        "/api/v1/admin/audit/export",
        "page=1&page_size=1000&event_type=run.failed&user_id=x&entity_type=run&from_date=a&to_date=b",
    ),
    ("GET", "/api/v1/admin/system-audit", "page=1&page_size=100&event_type=run.failed&org_id=x&from_date=a&to_date=b"),
    # AdminRunRetentionView / FeedbackInboxView / SettingsTriggerEventLogView
    # build their query objects in a helper rather than inline.
    ("GET", "/api/v1/admin/run-retention/candidates", "limit=500&date_from=a&date_to=b&pipeline_id=x&status=completed"),
    ("GET", "/api/v1/feedback/inbox", "status=open&pipeline_id=x&date_from=a&date_to=b"),
    ("GET", "/api/v1/admin/trigger-events", "limit=50&cursor=abc&trigger_type=webhook&validation_result=accepted"),
    # --- CLI (`farna-control apply`) --------------------------------------
    ("GET", "/api/v1/schemas", "page=1&page_size=100"),
    ("GET", "/api/v1/model-backends", "page=1&page_size=100&include_in_dev=true"),
    ("GET", "/api/v1/system-maps", "page=1&page_size=100"),
    ("GET", "/api/v1/schemas/11111111-1111-1111-1111-111111111111/versions", "page=1&page_size=100"),
    ("GET", "/api/v1/pipelines", "page=1&page_size=100"),
    ("GET", "/api/v1/triggers", "page=1&page_size=100"),
    ("GET", "/api/v1/agents", "page=1&page_size=100"),
    ("GET", "/api/v1/admin/users", "page=1&page_size=100"),
    ("GET", "/api/v1/evals", "page=1&page_size=100"),
    ("GET", "/api/v1/pipelines/11111111-1111-1111-1111-111111111111/graph", ""),
    # --- Deploy-time E2E harness, CI workflows and documented examples ----
    # These run against a real deployment (deploy.yml), so an undeclared
    # parameter here would fail the release gate, not just a unit test.
    ("GET", "/api/v1/connectors", "page_size=100"),
    ("GET", "/api/v1/parameter-schemas", "page=1&page_size=100"),
    ("GET", "/api/v1/admin/teams", "page_size=1000"),
    ("GET", "/api/v1/admin/users/invitations", "page=1&page_size=100"),
    ("GET", "/api/v1/notifications/in-app", "category=hitl.awaiting&page_size=50"),
    ("GET", "/api/v1/lifecycle-maps", "page_size=100"),
    ("GET", "/api/v1/pipelines/11111111-1111-1111-1111-111111111111/snapshots", "page_size=50"),
    ("DELETE", "/api/v1/schemas/11111111-1111-1111-1111-111111111111", "force=true"),
    ("POST", "/api/v1/deployment/drain", "active=true"),
    ("GET", "/api/v1/admin/audit", "limit=1"),
    ("GET", "/api/v1/libraries", "primitive_type=agent&search=review&page=1&page_size=10"),
    ("POST", "/api/v1/library/export/11111111-1111-1111-1111-111111111111", "format=v1"),
    ("GET", "/api/v1/pipelines/11111111-1111-1111-1111-111111111111/graph", "include_schema_warnings=true"),
    ("GET", "/api/v1/admin/audit/evidence-pack", "run_id=11111111-1111-1111-1111-111111111111"),
    ("GET", "/api/v1/dashboard/trends", "days=7"),
    ("GET", "/api/v1/admin/costs", "group_by=team&period=month"),
    ("GET", "/api/v1/registry/verify/abc", "public_key_hex=deadbeef"),
    ("GET", "/api/v1/evals/leaderboard", "group_by=pipeline"),
    (
        "GET",
        "/api/v1/eval-coverage-gap",
        "variant_group_id=x&batch_id=y&min_runs=3&threshold=0.15",
    ),
)


@pytest.mark.parametrize(("method", "path", "query"), _SHIPPED_CALLER_QUERIES)
def test_every_shipped_caller_query_set_is_declared(method: str, path: str, query: str) -> None:
    assert not undeclared_query_parameters(_scope(path, method, query), app), f"{method} {path}?{query} sends an undeclared query parameter"


def test_the_parameters_removed_from_shipped_callers_are_undeclared() -> None:
    """The enumeration's finding, pinned: these names are NOT in the document.

    Each row is a parameter a shipped caller used to send and that the caller no
    longer sends (it was silently ignored before this change):

    * ``limit`` on ``GET /api/v1/pipelines`` - the lifecycle-map callers asked
      for 200 pipelines; the route declares ``page_size`` (cap 100) and ignored
      ``limit``, so they were always getting the default page.
    * ``sort_by`` / ``sort_order`` on ``GET /api/v1/runs`` - the pipeline list's
      Last-Run fetch asked for a sort the route never accepted; the list is
      always ``created_at DESC``.
    """
    assert undeclared_query_parameters(_scope("/api/v1/pipelines", "GET", "limit=200"), app) == ("limit",)
    assert undeclared_query_parameters(_scope("/api/v1/runs", "GET", "sort_by=created_at&sort_order=desc"), app) == (
        "sort_by",
        "sort_order",
    )


# ---------------------------------------------------------------------------
# Contract-building robustness: a malformed document is ignored, never fatal
# ---------------------------------------------------------------------------


def test_schema_without_a_paths_mapping_yields_no_contracts() -> None:
    # A document with no ``paths`` (or a non-mapping one) publishes no
    # parameter sets, so nothing can be enforced.
    assert build_query_contracts({}) == {}
    assert build_query_contracts({"paths": []}) == {}


def test_non_string_template_and_non_mapping_path_item_are_skipped() -> None:
    schema = {
        "paths": {
            "/api/v1/ok": {"get": {"parameters": [{"name": "page", "in": "query"}]}},
            "/api/v1/broken": "not-a-mapping",
            123: {"get": {"parameters": [{"name": "page", "in": "query"}]}},
        }
    }

    contracts = build_query_contracts(schema)

    assert [contract.pattern.pattern for contract in contracts["GET"]] == ["^/api/v1/ok$"]


def test_a_parameter_without_a_usable_name_is_ignored() -> None:
    schema = {
        "paths": {
            "/api/v1/thing": {
                "get": {
                    "parameters": [
                        {"name": "", "in": "query"},
                        {"name": 7, "in": "query"},
                        {"name": "kept", "in": "query"},
                    ]
                }
            }
        }
    }

    contracts = build_query_contracts(schema)

    assert contracts["GET"][0].allowed == frozenset({"kept"})


class _BareApp:
    """An app-like object with no OpenAPI document."""


class _RaisingApp:
    """An app whose ``openapi()`` raises, as a broken schema would."""

    def openapi(self) -> dict[str, object]:
        raise RuntimeError("schema build failed")


def test_an_app_without_openapi_enforces_nothing() -> None:
    # No document means no published parameter set, so nothing is refused.
    assert undeclared_query_parameters(_scope("/api/v1/pipelines", "GET", "nonsense=1"), _BareApp()) == ()


def test_an_openapi_failure_does_not_become_a_request_failure() -> None:
    # A schema that cannot be built must degrade to "no contracts", never 500.
    assert undeclared_query_parameters(_scope("/api/v1/pipelines", "GET", "nonsense=1"), _RaisingApp()) == ()


async def test_a_non_http_scope_is_passed_through_untouched() -> None:
    # Lifespan (and websocket) scopes carry no query string; the middleware
    # must hand them to the wrapped app unchanged rather than inspect them.
    seen: list[dict[str, object]] = []

    async def downstream(scope: dict[str, object], _receive: object, _send: object) -> None:
        seen.append(scope)

    async def _receive() -> dict[str, object]:
        return {}

    async def _send(_message: dict[str, object]) -> None:
        return None

    middleware = StrictQueryParameterMiddleware(downstream)  # type: ignore[arg-type]
    scope: dict[str, object] = {"type": "lifespan"}

    await middleware(scope, _receive, _send)  # type: ignore[arg-type]

    assert seen == [scope]
