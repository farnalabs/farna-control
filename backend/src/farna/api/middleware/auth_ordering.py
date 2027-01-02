"""Authentication answers before request-shape validation on the API surface (FAR-2952).

WHY THIS EXISTS
---------------
The contract is: an unauthenticated caller is answered ``401`` whatever the
request's shape, so it can never probe request validation on a surface it is not
authorised to read.

FastAPI already resolves a route's dependency tree before it validates the
route's own path/query parameters, so for a route whose authentication is a
``Depends`` dependency an invalid query answers ``401`` today (locked by
``tests/unit/api/test_auth_ordering.py``). That is NOT true for anything that
runs BEFORE routing. The live example is the NUL-byte query guard
(:class:`farna.api.middleware.query_guard.RejectNullByteQueryMiddleware`):
``GET /api/v1/pipelines?cursor=%00`` with no credential answered ``422`` on
v0.3.335, because a request-shape middleware ran first (measured for FAR-2952).

So this middleware closes exactly that slice: when a PRE-ROUTING request-shape
guard would answer the request itself, this guard authenticates first and lets
the shape guard see only an authenticated request. When no pre-routing guard
would fire, the request is passed through untouched and the route's own
dependency answers authentication - which FastAPI resolves before the route's
parameter validation. The two halves together are the contract; neither alone
is.

Which guards count is deliberately an explicit pair, both imported rather than
re-derived so the rules cannot drift:

* :func:`farna.api.middleware.query_guard.query_guard_would_reject` - the
  NUL-byte query guard;
* :func:`farna.api.middleware.query_param_strictness.undeclared_query_parameters`
  - the strict undeclared-query-parameter guard (FAR-2957), which must also see
  only an authenticated request or it would answer 422 before FAR-2952's 401.

A future pre-routing guard must be added here in the same change; the
behavioural test that walks every guarded API route with both a NUL query and an
undeclared parameter is what makes a silently unregistered guard visible as a
422 where a 401 is required.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
It is an AUTHENTICATION gate only. It proves a Bearer JWT is well formed,
unexpired and of the access-token class, using the SAME
:func:`farna.auth.jwt.decode_principal` the route dependency uses. It does not
resolve a principal, does not read the database and does not authorise: the
route's own dependency still resolves the tenant principal and re-verifies the
account, organisation and live role.

Two credential shapes are passed through rather than judged:

* ``mk_`` organisation API keys. Validating one needs a database lookup and its
  own failure contract (401 invalid key, 503 unreadable grants), so
  :func:`farna.auth.dependencies.get_current_tenant_user_or_api_key` stays the
  only place a key is judged. Residual, stated rather than hidden: an
  ``mk_``-shaped token plus invalid request input still answers ``422`` instead
  of ``401``. Closing it would duplicate the tenancy-critical key resolver in
  middleware. The unauthenticated fuzz pass presents no credential at all, so
  this residual does not affect the FAR-2952 contract for that pass.
* A non-Bearer Authorization scheme. ``HTTPBearer`` is the only scheme this API
  accepts, so such a request is unauthenticated; answering ``401`` here is the
  same answer the route would give, only earlier.

THE PRE-AUTH ALLOWLIST
----------------------
Some API routes are deliberately reachable without a session: the login / SSO /
invite entry points (no principal exists yet), the public catalogue and
deployment-metadata reads, and the shared-secret channels (webhooks, Slack,
Stripe, the deploy drain). Those are enumerated in :data:`PRE_AUTH_API_ROUTES`,
each with the reason it is public, derived from the existing authorisation
inventories (``tests/unit/api/test_route_introspection.py``'s ``EXEMPT`` /
``READ_EXEMPT``) and from the route modules' own documented auth. Getting this
list wrong locks people out, so it is asserted against the live route graph by
``tests/architecture/test_auth_ordering_coverage.py``: every ``/api/v1`` route
that carries no principal dependency and no permission tag must appear here, and
no route that DOES carry one may appear here. A route that is neither
allowlisted nor gated would serve an unauthenticated caller a valid-shape
request, which is the hole that test closes.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Final

from fastapi.security.utils import get_authorization_scheme_param
from jwt import InvalidTokenError as JWTError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from farna.api.constants import API_PATH_PREFIX
from farna.api.middleware.deprecation_headers import DeprecationHeaderMiddleware
from farna.api.middleware.query_guard import query_guard_would_reject
from farna.api.middleware.query_param_strictness import (
    _compile_path_template,
    _request_id,
    undeclared_query_parameters,
)
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.auth.jwt import decode_principal
from farna.settings import get_settings

__all__ = [
    "API_PATH_PREFIX",
    "PRE_AUTH_API_ROUTES",
    "AuthenticationOrderMiddleware",
    "PreAuthRoute",
    "is_pre_auth_route",
]

_log = logging.getLogger(__name__)

#: Machine-readable 401 detail for a request that presented no credential. The
#: wording matches ``HTTPBearer(auto_error=True)``'s own answer so the contract
#: a client already handles is unchanged.
_NO_CREDENTIAL_DETAIL: Final = "Not authenticated"
#: The detail ``farna.auth.dependencies.InvalidToken`` uses for a credential that
#: was presented but does not decode, so both 401 shapes keep their wording.
_INVALID_CREDENTIAL_DETAIL: Final = "Invalid or expired token"

#: The only credential scheme this API accepts (``HTTPBearer``).
_BEARER_SCHEME: Final = "bearer"
#: Org API keys are resolved by the route dependency (it needs the database).
_API_KEY_PREFIX: Final = "mk_"


@dataclass(frozen=True, slots=True)
class PreAuthRoute:
    """One API route that is reachable without a session, and why.

    ``path`` is the OpenAPI template (the same string the route registers), so
    the coverage test can compare it to ``APIRoute.path`` exactly. ``method`` is
    upper-case; a ``HEAD`` request is matched through its ``GET`` entry.
    """

    method: str
    path: str
    reason: str


#: The pre-auth allowlist. Each entry mirrors a route that carries NO principal
#: dependency and NO permission tag (both verified by the coverage test) because
#: it is public by design or authenticates its caller a different way.
PRE_AUTH_API_ROUTES: Final[tuple[PreAuthRoute, ...]] = (
    # -- Auth entry points: no principal exists yet (these routes mint or
    #    resolve one). Source: routes/auth.py + READ_EXEMPT/EXEMPT.
    PreAuthRoute("GET", "/api/v1/auth/login-context", "pre-auth login page context (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/org-login/{slug}", "pre-auth org login (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/oidc/{provider}/login", "pre-auth OIDC login navigation (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/oidc/{provider}/callback", "pre-auth OIDC callback navigation (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/saml/login", "pre-auth SAML login navigation (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/saml/metadata", "pre-auth SAML service-provider metadata (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/saml/{provider_id}/login", "pre-auth SAML login navigation (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/saml/{provider_id}/metadata", "pre-auth SAML service-provider metadata (no principal yet)"),
    PreAuthRoute("GET", "/api/v1/auth/sso/providers", "pre-auth SSO discovery for the login page"),
    PreAuthRoute("POST", "/api/v1/auth/login", "password login (mints the principal)"),
    PreAuthRoute("POST", "/api/v1/auth/demo", "demo auto-login (mints the principal; kill switch + demo scoping are the gates)"),
    PreAuthRoute("POST", "/api/v1/auth/accept-invite", "pre-enrollment invite token consumption (the token IS the credential)"),
    # FAR-3325: the accept page's READ-ONLY liveness probe. It redeems nothing,
    # and no principal can exist before enrollment, so the invite token in the
    # body is the only credential — exactly like ``accept-invite`` above.
    PreAuthRoute(
        "POST",
        "/api/v1/auth/accept-invite/validate",
        "pre-enrollment read-only invite token probe (the token IS the credential; never answers 401)",
    ),
    PreAuthRoute("POST", "/api/v1/auth/refresh", "refresh-token rotation (httpOnly refresh cookie is the credential)"),
    PreAuthRoute("GET", "/api/v1/agent-versions/{version_id}/bundle", "runner bundle fetch (a dedicated per-attempt agent bundle-fetch grant IS the credential; broad API keys and JWTs are refused)"),
    PreAuthRoute("POST", "/api/v1/auth/logout", "logout (httpOnly refresh cookie is the credential; nothing to authorise)"),
    PreAuthRoute("POST", "/api/v1/auth/saml/acs", "SAML assertion consumer service (IdP-authenticated via the assertion)"),
    PreAuthRoute("POST", "/api/v1/auth/saml/acs/{provider_id}", "SAML assertion consumer service (IdP-authenticated via the assertion)"),
    # -- First-run setup (FAR-3038): no principal exists until the first admin
    #    is created. The loopback + human-account-count guards are enforced in
    #    the handlers, and the POST is rate-limited like login.
    PreAuthRoute("GET", "/api/v1/setup/status", "first-run setup status (no principal yet)"),
    PreAuthRoute("POST", "/api/v1/setup/admin", "first-run admin creation (no principal yet; loopback-only)"),
    # -- Public, tenant-free reads. Source: READ_EXEMPT + route docstrings.
    PreAuthRoute("GET", "/api/v1/connectors/types", "static connector-type catalogue (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/deployment", "deploy-pipeline build verification (public by design; public-safe build ids only)"),
    PreAuthRoute("GET", "/api/v1/libraries/ping", "public liveness ping (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/license", "deployment-level licence view (unauthenticated + org-less by design, FAR-1720)"),
    PreAuthRoute("GET", "/api/v1/manifest", "public product-map manifest (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/registry/primitives", "public community registry (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/registry/primitives/{slug:path}", "public community registry entry (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/registry/publishers", "public community registry publishers (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/registry/pull/{slug:path}", "public community registry pull (no tenant data)"),
    PreAuthRoute("GET", "/api/v1/mcp/oauth/consent/context", "anonymous OAuth consent display context (the caller has not authenticated yet)"),
    # -- Shared-secret channels: the credential is a signature/token in the
    #    request, not a session. Source: EXEMPT + each route module's docstring.
    PreAuthRoute("POST", "/api/v1/deployment/drain", "deploy drain control (shared-secret Bearer token, FARNA_CONTROL_DEPLOY_DRAIN_TOKEN)"),
    PreAuthRoute("POST", "/api/v1/egress/broker/{run_id}/proxy/{credential_env}/{upstream_path:path}", "egress broker model proxy (per-run broker token is the credential)"),
    PreAuthRoute("POST", "/api/v1/errors/ingest/public", "public frontend error ingestion (no credential by design; IP rate-limited, orphan-org partition)"),
    PreAuthRoute("POST", "/api/v1/triggers/{trigger_id}/webhook", "trigger webhook (per-trigger HMAC / shared secret; HMAC-less triggers accept by design)"),
    PreAuthRoute("POST", "/api/v1/triggers/{trigger_id}/webhook/replay/{event_id}", "trigger webhook replay (runner-or-HMAC in handler)"),
    PreAuthRoute("POST", "/api/v1/triggers/{trigger_id}/slack", "Slack events (X-Slack-Signature HMAC with the trigger signing secret)"),
    PreAuthRoute("POST", "/api/v1/triggers/{trigger_id}/tracker/{provider}", "tracker intake (provider HMAC / shared secret)"),
    PreAuthRoute("POST", "/api/v1/webhooks/stripe", "Stripe webhook (Stripe-Signature HMAC of the raw body)"),
)

#: ``(method, regex)`` pairs, compiled once at import. A HEAD request is matched
#: through its GET entry because Starlette serves HEAD from a GET route.
_PRE_AUTH_MATCHERS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple((route.method, _compile_path_template(route.path)) for route in PRE_AUTH_API_ROUTES)


def is_pre_auth_route(method: str, path: str) -> bool:
    """Whether ``method path`` is one of the deliberately session-free API routes."""
    looked_up = "GET" if method.upper() == "HEAD" else method.upper()
    return any(looked_up == candidate and pattern.match(path) for candidate, pattern in _PRE_AUTH_MATCHERS)


def pre_routing_shape_guard_would_reject(scope: Scope) -> bool:
    """Whether a pre-routing middleware would answer this request itself.

    The single place that names the pre-routing answers the authentication
    order protects: the request-shape guards and a past-sunset deprecation
    410. The guard predicates are imported from their modules so the auth
    guard and the refusing middleware cannot disagree about what would fire.
    """
    if query_guard_would_reject(scope):
        return True
    if undeclared_query_parameters(scope, scope.get("app")):
        return True
    return DeprecationHeaderMiddleware.would_return_gone(str(scope.get("path", "")))


def _problem_response(scope: Scope, detail: str) -> Any:
    return ProblemDetail.from_type(
        problem_type=ProblemType.UNAUTHORIZED,
        detail=detail,
        instance=str(scope.get("path", "")),
        request_id=_request_id(scope),
    ).to_response(headers={"WWW-Authenticate": "Bearer"})


def _authentication_failure(scope: Scope) -> str | None:
    """The 401 detail for this request, or ``None`` when it may proceed.

    A missing or empty credential and an undecodable Bearer access token are
    failures; an ``mk_`` key and a non-Bearer scheme are left to the route's own
    dependency (see the module docstring).
    """
    authorization = Headers(scope=scope).get("authorization")
    scheme, credentials = get_authorization_scheme_param(authorization)
    if not authorization or not scheme:
        return _NO_CREDENTIAL_DETAIL
    if scheme.lower() != _BEARER_SCHEME or not credentials:
        return _NO_CREDENTIAL_DETAIL
    if credentials.startswith(_API_KEY_PREFIX):
        return None
    try:
        decode_principal(credentials, get_settings().secret_key)
    except JWTError:
        return _INVALID_CREDENTIAL_DETAIL
    return None


class AuthenticationOrderMiddleware:
    """Answer 401 before a PRE-ROUTING request-shape guard would answer 422.

    A plain ASGI middleware (not ``BaseHTTPMiddleware``): it never buffers the
    request or the response, so streaming routes (SSE) are unaffected. It is
    registered INSIDE ``CorrelationIdMiddleware`` (so a refusal carries the same
    ``request_id`` / ``X-Request-ID`` as every other error) and OUTSIDE
    ``RejectNullByteQueryMiddleware`` (so an unauthenticated malformed query is
    refused on authentication, not on shape). Non-HTTP scopes (the WebSocket
    handshake), CORS preflight ``OPTIONS``, deliberately session-free routes and
    requests no pre-routing guard would reject all pass straight through to the
    route, whose auth dependency still answers before parameter validation.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not pre_routing_shape_guard_would_reject(scope):
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "")
        if method == "OPTIONS" or not (path == API_PATH_PREFIX or path.startswith(API_PATH_PREFIX + "/")):
            await self.app(scope, receive, send)
            return
        if is_pre_auth_route(method, path):
            await self.app(scope, receive, send)
            return
        detail = _authentication_failure(scope)
        if detail is None:
            await self.app(scope, receive, send)
            return
        _log.info(
            "auth.pre_validation_refused",
            extra={"path": path, "method": method, "reason": detail},
        )
        response = _problem_response(scope, detail)
        await response(scope, receive, send)
