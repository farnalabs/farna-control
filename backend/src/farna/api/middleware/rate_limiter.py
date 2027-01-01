"""Rate limiting middleware — Redis-backed sliding window with in-memory fallback.

NOTE: This middleware accepts an optional `Settings` object and an optional
`RateLimiterRegistry` in the constructor. When running inside a FastAPI app
that overrides `get_settings` (e.g. in tests), tests should pass settings
explicitly rather than relying on the module-level `get_settings()` call.
"""

import asyncio
import hashlib
import hmac
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, Final

import jwt
from fastapi import FastAPI, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from farna.api.constants import RETRY_AFTER_HEADER
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.auth.scim_oauth import (
    CLIENT_BUDGET_ATTRIBUTE,
    TOKEN_PATH,
    InvalidScimTokenError,
    ScimTokenClaims,
    decode_access_token,
)
from farna.core.rate_limiter import (
    AUTH_RATELIMIT_UNAVAILABLE_ERRORS,
    RateLimiterRegistry,
    RateLimitRule,
    TokenBucket,
    auth_ratelimit_unavailable,
)
from farna.core.rate_limiter import AuthRateLimiter as AuthRateLimiterCls
from farna.core.runtime_config.key_bridge import override_or
from farna.scim.schema import SCIM_PATH_PREFIX as SCIM_API_PATH_PREFIX
from farna.settings import Settings, get_settings

RATELIMIT_BYPASS_HEADER = "FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN"

# FAR-535: process-local floor for the demo auto-login path. The demo
# endpoint mints real sessions with zero user input, so its 10/hour cap must
# survive EVERY degraded registry state:
#   * Redis configured and healthy — the shared registry enforces the rule.
#   * Redis unconfigured (or sqlite mode) — the registry is _NoopRateLimiter,
#     which allows everything; the floor enforces 10/hour per-process.
#   * Redis configured but failing at request time — the registry check
#     raises and the middleware would normally fail open; for the demo rule
#     the floor engages instead. Other routes keep failing open.
DEMO_RULE_PREFIX = "/api/v1/auth/demo"
_DEMO_FLOOR_RATE_PER_HOUR = 10
_DEMO_FLOOR_BURST = 10
_DEMO_FLOOR_MAX_KEYS = 1024  # trivial bound: drop-oldest on overflow, no background cleanup
_demo_floor_buckets: dict[str, TokenBucket] = {}


async def _consume_demo_floor(key: str) -> bool:
    """Consume one token from the per-key process-local demo bucket.

    Keys are RateLimitMiddleware client keys (per-IP for anonymous demo
    traffic, whose path segment is constant). Bounded: when the dict exceeds
    ``_DEMO_FLOOR_MAX_KEYS`` the oldest entry is dropped — a deliberate
    simplest-possible bound, no background sweeper.
    """
    bucket = _demo_floor_buckets.get(key)
    if bucket is None:
        if len(_demo_floor_buckets) >= _DEMO_FLOOR_MAX_KEYS:
            oldest = next(iter(_demo_floor_buckets))
            del _demo_floor_buckets[oldest]
        bucket = TokenBucket(rate=_DEMO_FLOOR_RATE_PER_HOUR / 3600, burst=_DEMO_FLOOR_BURST)
        _demo_floor_buckets[key] = bucket
    return await bucket.consume()


redis_available: bool = False


# Tracked Redis clients for graceful shutdown.
_log = logging.getLogger(__name__)

_redis_clients: set[Any] = set()

# FAR-611: HITL paths are /api/v1/runs/{run_id}/hitl/{review_id}/{action}.
# The run id is a UUID, but the gate id is an arbitrary node id (gate ids look
# like "hitl_review_<source>_<target>") and the trailing segment is the review
# action (claim / approve / reject / deliver-manual / approve-with-modification).
# The pre-FAR-611 normalizer only stripped hex-UUID gate segments, so real gate
# ids kept the raw gate id AND action in the bucket key: one bucket per gate per
# action. A bulk approve sweep spread its requests across those buckets and never
# exceeded 20/min on any single one. The tail is now normalized as a whole, so
# the 20/min HITL budget is AGGREGATE per identity across runs, gates, and
# actions (PRD §7.18: 20 HITL review actions per minute per user).
_RE_VARIABLE_SEGMENT = re.compile(
    r"/runs/[^/]+/hitl/[^/]+(?:/[^/]+)?",
)

# FAR-611 review fix: POST /api/v1/runs/{run_id}/manual/{review_id}/submit is a
# full HITL approve-capability route (it drives HITLManager.approve and resumes
# the run) but its path carries no "/hitl/" segment, so the HITL rule never
# matched it and it rode the 60/min runs rule with per-gate bucketing — a
# sweep through this endpoint sidestepped the aggregate 20/min budget. It is
# budgeted by the SAME aggregate rule, and both surfaces normalize to the SAME
# placeholder tail so a sweep alternating /hitl/ review actions and
# /manual/ submit exhausts ONE bucket.
_RE_MANUAL_SUBMIT_SEGMENT = re.compile(
    r"/runs/[^/]+/manual/[^/]+/submit",
)

# The single placeholder tail shared by BOTH budgeted HITL surfaces.
_HITL_BUCKET_TAIL = "/runs/<run_id>/hitl/<review_id>"
_TOOL_EVENT_PATH_MARKER = "/tool-events"
_TOOL_EVENT_BUCKET_PATH = "/api/v1/runs/<run_id>/tool-events"
_TOOL_EVENT_RULE = RateLimitRule(path_prefix="/tool-events", max_requests=600, window_s=60)


def _is_tool_event_path(path: str) -> bool:
    return path.startswith("/api/v1/runs/") and path.endswith(_TOOL_EVENT_PATH_MARKER)


def _is_hitl_budget_path(path: str) -> bool:
    """Whether *path* is a HITL action under the aggregate 20/min budget.

    Covers both surfaces: the /hitl/ review-action routes (substring marker —
    the run/gate ids are variable so no static prefix can match them) and the
    manual-output submit route (regex — same variable shape, no /hitl/
    segment).
    """
    return "/hitl/" in path or _RE_MANUAL_SUBMIT_SEGMENT.search(path) is not None


class _NoopRateLimiter:
    """No-op rate limiter used when Redis is unavailable — allows all requests."""

    async def check(  # NOSONAR S7503 - async interface seam for registry callers
        self, _key: str, _max_requests: int, _window_s: int = 60
    ) -> bool:
        """Interface-compatible ``check`` (mirrors ``RateLimiterRegistry.check``).

        ``_key`` / ``_max_requests`` / ``_window_s`` are intentionally unused:
        the noop limiter is the degraded-mode registry that allows every
        request, but it must still present the registry's awaited signature
        because ``RateLimitMiddleware.dispatch`` awaits ``self._registry.check``
        over the ``RateLimiterRegistry | _NoopRateLimiter`` union.
        """
        return True


def _matches_bypass_token(token: str, bypass_token: str) -> bool:
    """Return whether ``token`` matches the bypass secret using a constant-time comparison.

    The bypass token is a shared secret that disables rate limiting (including the
    auth lockout), so it must not be compared with ``==`` which short-circuits on the
    first mismatching byte and leaks a timing oracle.
    """
    if not token or not bypass_token:
        return False
    # Compare as UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on str
    # operands containing non-ASCII characters. ``token`` is the attacker-controlled
    # bypass header (Starlette decodes header bytes as latin-1), so a high byte must
    # fail closed with False instead of escaping as an uncaught 500 from middleware.
    return hmac.compare_digest(token.encode("utf-8"), bypass_token.encode("utf-8"))


def _create_registry(settings: Settings) -> RateLimiterRegistry | _NoopRateLimiter:
    """Create a rate limiter registry, connecting to Redis if configured."""
    global redis_available

    if settings.db.lower() == "sqlite":
        _log.info("ratelimit.sqlite_disabled")
        redis_available = False
        return _NoopRateLimiter()

    if settings.redis_url:
        try:
            from redis.asyncio import Redis

            client: Any = Redis.from_url(settings.redis_url, decode_responses=False, socket_connect_timeout=5, socket_timeout=10)
            _redis_clients.add(client)
            registry = RateLimiterRegistry(redis_client=client)
            redis_available = True
            _log.info("ratelimit.redis_enabled")
            return registry
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("ratelimit.redis_fallback", extra={"error": str(exc)})

    redis_available = False
    _log.warning("ratelimit.in_memory_mode")
    return _NoopRateLimiter()


def _principal_client_key(principal: Any, path: str) -> str | None:
    """Rate-limit key from an outer-middleware principal, or ``None`` if unknown.

    API keys bucket by ``org:prefix``; users by ``org:user``. An unrecognised
    principal type falls through (``None``) so the caller tries the next source.
    """
    if principal["type"] == "api_key":
        return f"ak:{principal['org_id']}:{principal['prefix']}:{path}"
    if principal["type"] == "user":
        return f"user:{principal['org_id']}:{principal['user_id']}:{path}"
    return None


def _authorization_client_key(auth_header: str, secret_key: str, path: str) -> str | None:
    """Rate-limit key from the ``Authorization`` header, or ``None``.

    ``mk_`` API keys bucket by their prefix; a JWT is signature-verified before
    its claims are trusted (unverified claims can be forged to rotate buckets).
    A malformed/absent/undecodable value falls through (``None``).
    """
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[len("Bearer ") :].strip()
    if token.startswith("mk_"):
        prefix = token[3:11]
        return f"ak:none:{prefix}:{path}"
    try:
        claims = jwt.decode(token, secret_key, algorithms=["HS256"])
        org_id = claims.get("org_id", "")
        user_id = claims.get("user_id", "") or claims.get("account_id", "")
        if org_id and user_id:
            return f"user:{org_id}:{user_id}:{path}"
    except Exception as exc:
        _log.debug("ratelimit.jwt_decode_failed", extra={"error": str(exc)})
    return None


def _ip_client_key(request: Request, path: str) -> str:
    """Fallback IP-based rate-limit key.

    Uses ``request.client.host`` (the actual peer IP) instead of the first
    ``X-Forwarded-For`` value, which is attacker-controlled when the proxy does
    not strip it.
    """
    ip = "unknown"
    if request.client is not None and request.client.host:
        ip = request.client.host
    elif forwarded := request.headers.get("X-Forwarded-For", ""):
        ip = forwarded.split(",")[0].strip()
    return f"ip:{ip}:{path}"


def _request_client_ip(request: Request) -> str:
    """The request's source IP, preferring the peer address over a proxy header.

    ``request.client.host`` is the actual peer; the first ``X-Forwarded-For``
    value is only a fallback because it is attacker-controlled when the proxy
    does not strip it. Shared by the auth and SCIM lockouts so both key the
    same way.
    """
    if request.client is not None and request.client.host:
        return request.client.host
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Rate limits per-route based on pre-defined rules.

    Uses Redis sliding window (ZADD + ZREMRANGEBYSCORE) when Redis is
    configured and reachable. In the two degraded states — Redis unconfigured
    (the registry is _NoopRateLimiter) and Redis configured but failing at
    request time (the registry check raises) — requests normally fail open,
    except the demo auto-login rule, which falls back to the process-local
    token-bucket floor (see ``_consume_demo_floor``).

    Accepts optional ``settings`` and ``registry`` constructor params.
    When provided, these are used instead of calling ``get_settings()``
    and ``_create_registry()`` — this allows tests to inject overrides.
    """

    RULES: ClassVar[list[RateLimitRule]] = [
        # FAR-535: demo auto-login — 10/hour per IP. Strict: the endpoint mints
        # a real session with zero user input, so it must be expensive to abuse.
        # Enforced by the Redis registry when it can enforce (healthy Redis),
        # and by the process-local token-bucket floor (see _consume_demo_floor)
        # whenever the registry cannot — noop registry (Redis unconfigured /
        # sqlite mode) or a runtime check failure (Redis configured but
        # failing). Declared FIRST: _rule_for returns the first matching
        # prefix and no other rule overlaps /api/v1/auth/demo, but leading
        # specificity keeps future prefix additions from silently overriding
        # this limit.
        RateLimitRule(path_prefix="/api/v1/auth/demo", max_requests=10, window_s=3600),
        # FAR-3325: the read-only invite-token probe. Pre-auth and anonymous, and
        # its per-token verdict means a caller can hammer it with a VALID token
        # without ever recording a failure, so it needs a hard request ceiling of
        # its own: 60/min/IP, the same budget as the login page's pre-auth reads.
        # This is the request ceiling only — the failure/lockout budget for
        # unusable tokens is a SEPARATE namespace
        # (``get_invite_validate_rate_limiter``), so probing can never consume
        # the login lockout.
        RateLimitRule(path_prefix="/api/v1/auth/accept-invite/validate", max_requests=60, window_s=60),
        # PRD §7.18: POST /api/v1/runs — 60/min
        RateLimitRule(path_prefix="/api/v1/runs", max_requests=60, window_s=60),
        # PRD §7.18: webhook POST — 100/min
        RateLimitRule(path_prefix="/api/v1/triggers", max_requests=100, window_s=60),
        # PRD §7.18: error ingest — 10/min per session
        RateLimitRule(path_prefix="/api/v1/errors/ingest", max_requests=10, window_s=60),
        # FAR-3365: pre-auth egress broker proxy — 60/min/IP. The route is
        # unauthenticated (the broker token travels in the proxied credential
        # header), so forged-token requests must not reach Fernet decryption,
        # warning logs, the denied-token metric and the denial ledger unthrottled.
        RateLimitRule(path_prefix="/api/v1/egress/broker", max_requests=60, window_s=60),
        # PRD §7.18: general MCP tools — 200/min
        RateLimitRule(path_prefix="/mcp", max_requests=200, window_s=60),
        # NOTE: MCP trigger_pipeline tool has a separate 60/min limit enforced
        # in mcp_server.py at the application level since all MCP tools share
        # the same HTTP path.
    ]

    # FAR-856: GET-specific rate limits for pre-auth anonymous endpoints.
    # These endpoints are anonymous (no JWT), so the normal POST/PUT/PATCH
    # rate-limit gate does not fire.  Enumeration defence: 60/min per IP.
    GET_RULES: ClassVar[list[RateLimitRule]] = [
        RateLimitRule(path_prefix="/api/v1/auth/login-context", max_requests=60, window_s=60),
        RateLimitRule(path_prefix="/api/v1/auth/org-login/", max_requests=60, window_s=60),
        # FAR-1978: legacy single-org SSO provider discovery. Pre-auth and
        # anonymous, so the POST/PUT/PATCH gate never fires for it; without
        # this rule an anonymous caller could enumerate the discovery surface
        # unthrottled. The budget matches its two siblings above (60/min/IP) —
        # no reason to differ: all three answer the same login-page question.
        RateLimitRule(path_prefix="/api/v1/auth/sso/providers", max_requests=60, window_s=60),
        # FAR-2059: the SSO login legs are also anonymous GETs. Each one now
        # resolves the tenant + licence before a button click, so an
        # unauthenticated caller could otherwise amplify that work unthrottled
        # (two per discovery call, one per login leg). Same 60/min/IP budget:
        # a real browser starts at most a handful of these per login.
        RateLimitRule(path_prefix="/api/v1/auth/oidc/", max_requests=60, window_s=60),
        RateLimitRule(path_prefix="/api/v1/auth/saml/", max_requests=60, window_s=60),
        # FAR-3038: first-run setup status is anonymous and reads the account
        # table on every call. Same 60/min/IP enumeration budget as the login
        # page's pre-auth reads.
        RateLimitRule(path_prefix="/api/v1/setup/status", max_requests=60, window_s=60),
    ]

    # PRD §7.18: HITL review actions — 20/min per user, AGGREGATE across
    # runs, gates, and actions (FAR-611). The review endpoints live under
    # /api/v1/runs/{run_id}/hitl/{review_id}/{action} where the run/gate ids are
    # variable, so a static prefix cannot match them; the "/hitl/" marker and
    # the /manual/{review_id}/submit route (an approve-capability surface that
    # lacks the /hitl/ segment — FAR-611 review fix) are matched as path
    # segments by _rule_for / _should_rate_limit, and _client_key normalizes
    # the whole variable tail (see _RE_VARIABLE_SEGMENT /
    # _RE_MANUAL_SUBMIT_SEGMENT) so the budget cannot be dodged by rotating
    # gates, runs, or actions — or by alternating the two surfaces. This is
    # more restrictive than the /api/v1/runs rule (60/min) that would
    # otherwise apply to these paths.
    HITL_RULE: ClassVar[RateLimitRule] = RateLimitRule(path_prefix="/hitl/", max_requests=20, window_s=60)

    @classmethod
    def set_rules(cls, rules: list[RateLimitRule]) -> None:
        cls.RULES = rules

    def __init__(
        self,
        app: FastAPI,
        settings: Settings | None = None,
        registry: RateLimiterRegistry | None = None,
    ) -> None:
        super().__init__(app)
        resolved = settings or get_settings()
        self._bypass_token = resolved.ratelimit_bypass_token
        self._secret_key = resolved.secret_key
        self._registry = registry or _create_registry(resolved)

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if self._should_rate_limit(request):
            client_key = self._client_key(request)
            rule = self._rule_for(request)

            allowed, retry_after, registry_failed = await self._check_registry(client_key, rule)
            if rule.path_prefix == DEMO_RULE_PREFIX and (registry_failed or isinstance(self._registry, _NoopRateLimiter)):
                # FAR-535 demo floor: engaged whenever the shared registry
                # cannot enforce the demo cap — either it degrades to the noop
                # limiter (Redis unconfigured / sqlite mode) or its runtime
                # check raises (Redis configured but failing). The bucket's
                # verdict is honoured (429 with Retry-After on exhaustion);
                # a failing registry must NOT bypass the cap. Other routes
                # keep the existing fail-open behaviour (allowed stays True).
                allowed = await _consume_demo_floor(client_key)
                retry_after = rule.window_s
            if not allowed:
                _log.warning("ratelimit.exceeded", extra={"client_key": client_key})
                return ProblemDetail.from_type(
                    ProblemType.RATE_LIMITED,
                    detail="Rate limit exceeded. Try again later.",
                ).to_response(headers={RETRY_AFTER_HEADER: str(retry_after)})
        response: Response = await call_next(request)
        return response

    async def _check_registry(self, client_key: str, rule: RateLimitRule) -> tuple[bool, int, bool]:
        """Evaluate the registry, returning ``(allowed, retry_after, registry_failed)``.

        The Redis-backed registry exposes ``check_with_retry_after`` so the 429
        can report the remaining window; every other registry (the noop
        limiter, test doubles) keeps the bool ``check`` interface, and a tuple
        return is accepted for callers that already carry a retry-after. A
        failing registry degrades to fail-open (``allowed=True``) and reports
        ``registry_failed=True`` so the demo rule can engage its local floor.
        """
        try:
            if type(self._registry) is RateLimiterRegistry:
                allowed, retry_after = await self._registry.check_with_retry_after(
                    client_key,
                    rule.max_requests,
                    rule.window_s,
                )
                return allowed, retry_after, False
            result = await self._registry.check(
                client_key,
                rule.max_requests,
                rule.window_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning(
                "ratelimit.check_failed",
                extra={"client_key": client_key},
                exc_info=True,
            )
            return True, rule.window_s, True
        if isinstance(result, tuple):
            return result[0], result[1], False
        return result, rule.window_s, False

    def _should_rate_limit(self, request: Request) -> bool:
        if request.method not in ("POST", "PUT", "PATCH", "GET"):
            return False
        token = request.headers.get(RATELIMIT_BYPASS_HEADER, "")
        # FAR-1135: bypass token is hot-reloadable — resolve the override
        # per-request so an admin rotation takes effect without a restart.
        bypass = override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", self._bypass_token or "")
        if _matches_bypass_token(token, bypass):
            return False
        path = request.url.path
        # FAR-856: GET-specific rate limiting for pre-auth anonymous endpoints.
        # GET /hitl/ reads are exempt from the HITL action budget (PRD §7.18
        # budgets review ACTIONS, which are POST/PUT/PATCH — not GET reads),
        # so the GET branch must be resolved before the HITL marker check.
        if request.method == "GET":
            if _is_hitl_budget_path(path):
                return False
            return any(path.startswith(rule.path_prefix) for rule in self.GET_RULES)
        if _is_tool_event_path(path):
            return True
        if _is_hitl_budget_path(path):
            return True
        return any(path.startswith(rule.path_prefix) for rule in self.RULES)

    def _rule_for(self, request: Request) -> RateLimitRule:
        path = request.url.path
        if _is_tool_event_path(path):
            return _TOOL_EVENT_RULE
        if _is_hitl_budget_path(path):
            return self.HITL_RULE
        # FAR-856: GET-specific rules take precedence for GET requests.
        if request.method == "GET":
            for rule in self.GET_RULES:
                if path.startswith(rule.path_prefix):
                    return rule
        for rule in self.RULES:
            if path.startswith(rule.path_prefix):
                return rule
        return RateLimitRule(path_prefix="", max_requests=0, window_s=0)

    def _client_key(self, request: Request) -> str:
        raw_path = request.url.path
        is_tool_event = _is_tool_event_path(raw_path)
        path = raw_path

        # Normalize budgeted HITL paths to a single placeholder tail (FAR-611):
        # the run/gate ids and the trailing action are all variable, and
        # bucketing per variable value would let a bulk sweep spread requests
        # across buckets. One aggregate bucket per identity for all HITL
        # actions — and BOTH surfaces (/hitl/ review actions and the
        # /manual/ submit route) share the SAME placeholder so a sweep
        # alternating them exhausts one budget (FAR-611 review fix).
        if _is_hitl_budget_path(path):
            path = _RE_VARIABLE_SEGMENT.sub(_HITL_BUCKET_TAIL, path)
            path = _RE_MANUAL_SUBMIT_SEGMENT.sub(_HITL_BUCKET_TAIL, path)
        if is_tool_event:
            path = _TOOL_EVENT_BUCKET_PATH

        # 1. Auth principal set by outer middleware (MCP sub-app)
        principal = request.scope.get("auth_principal")
        if principal:
            principal_key = _principal_client_key(principal, path)
            if principal_key is not None:
                return principal_key

        # 2. Parse Authorization header — verify JWT before trusting claims
        auth_header = request.headers.get("Authorization", "")
        auth_key = _authorization_client_key(auth_header, self._secret_key, path)
        if is_tool_event:
            if auth_key is not None and not auth_key.startswith("ak:none:"):
                return auth_key
            return _ip_client_key(request, path)
        if auth_key is not None:
            return auth_key

        # 3. Fallback to IP-based keying
        return _ip_client_key(request, path)


# ---------------------------------------------------------------------------
# Auth-specific rate limiter
# ---------------------------------------------------------------------------

_auth_rate_limiter: AuthRateLimiterCls | None = None

#: Key namespace of the login / accept-invite budget. It is the
#: ``AuthRateLimiter`` default (``auth_ratelimit:<ip>``), kept explicit because
#: ``AuthRateLimitMiddleware`` enforces THIS namespace for every
#: ``/api/v1/auth/`` request: anything written here can lock an IP out of signing
#: in.
_AUTH_RATE_LIMIT_PREFIX: Final = "auth_ratelimit:"

#: Key namespace of the read-only invite-token probe. Deliberately a
#: SEPARATE namespace: the probe records a failure for every unusable token, and
#: the accept page now probes on every mount, so sharing the login namespace let
#: a handful of reloaded expired links (or several of them behind one NAT IP)
#: exhaust the login budget and 429 a real sign-in. A separate namespace makes
#: that impossible while still bounding the probe.
_INVITE_VALIDATE_RATE_LIMIT_PREFIX: Final = "invite_validate_ratelimit:"

_invite_validate_rate_limiter: AuthRateLimiterCls | None = None


def _build_auth_rate_limiter(
    resolved: Settings,
    *,
    prefix: str,
    log_namespace: str,
) -> AuthRateLimiterCls | None:
    """Build one ``AuthRateLimiter`` on its own Redis client and key namespace.

    Returns None when auth rate limiting is disabled or Redis is unconfigured
    (or cannot be reached) — callers then skip rate limiting entirely, exactly
    like the login budget. ``log_namespace`` names the log events so a probe
    bucket failure is not reported as a login-bucket failure.
    """
    if not resolved.auth_rate_limit_enabled:
        return None

    if not resolved.redis_url:
        _log.warning(f"{log_namespace}.no_redis_url")
        return None

    try:
        from redis.asyncio import Redis

        client: Any = Redis.from_url(resolved.redis_url, decode_responses=False, socket_connect_timeout=5, socket_timeout=10)
        _redis_clients.add(client)
        return AuthRateLimiterCls(
            redis_client=client,
            prefix=prefix,
            max_attempts=resolved.auth_max_attempts,
            window_s=resolved.auth_window_seconds,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(f"{log_namespace}.redis_connect_failed", exc_info=True)
        return None


def get_auth_rate_limiter(settings: Settings | None = None) -> AuthRateLimiterCls | None:
    """Return the singleton auth rate limiter, creating it if necessary.

    Returns None when ``auth_rate_limit_enabled`` is False —
    callers should skip rate limiting entirely.
    """
    global _auth_rate_limiter
    if _auth_rate_limiter is not None:
        return _auth_rate_limiter

    resolved = settings or get_settings()
    _auth_rate_limiter = _build_auth_rate_limiter(resolved, prefix=_AUTH_RATE_LIMIT_PREFIX, log_namespace="auth_ratelimit")
    return _auth_rate_limiter


def get_invite_validate_rate_limiter(settings: Settings | None = None) -> AuthRateLimiterCls | None:
    """Return the singleton budget for the read-only invite-token probe.

    This bucket is SEPARATE from the login / accept-invite budget
    (``get_auth_rate_limiter``) on purpose: the probe records a failure for
    every unusable token and the accept page runs it on every mount, so sharing
    the login namespace let repeated reloads of expired links push an IP into
    the LOGIN lockout. Keeping its own namespace bounds the probe as an oracle
    guard (the same attempt budget, at its own key) without ever letting it
    consume the login budget — a burst of probes cannot lock anyone out of
    signing in.

    Returns None when auth rate limiting is disabled (or Redis is unconfigured),
    in which case the probe is not bound here — same degradation as the login
    budget and the ``RateLimitMiddleware`` rules that still apply to the route.
    """
    global _invite_validate_rate_limiter
    if _invite_validate_rate_limiter is not None:
        return _invite_validate_rate_limiter

    resolved = settings or get_settings()
    _invite_validate_rate_limiter = _build_auth_rate_limiter(
        resolved,
        prefix=_INVITE_VALIDATE_RATE_LIMIT_PREFIX,
        log_namespace="invite_validate_ratelimit",
    )
    return _invite_validate_rate_limiter


class AuthRateLimitMiddleware(BaseHTTPMiddleware):
    """Rate-limits auth endpoints by IP with exponential backoff.

    Returns 429 with ``Retry-After`` header when the IP has exceeded
    the allowed number of failed attempts within the sliding window.
    FAR-535: the demo auto-login path (/api/v1/auth/demo) is exempt —
    the demo path never touches the shared AuthRateLimiter at any layer.
    """

    def __init__(
        self,
        app: FastAPI,
        settings: Settings | None = None,
        rate_limiter: AuthRateLimiterCls | None = None,
    ) -> None:
        super().__init__(app)
        resolved = settings or get_settings()
        self._bypass_token = resolved.ratelimit_bypass_token
        self._rate_limiter = rate_limiter or get_auth_rate_limiter(resolved)

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if not self._should_rate_limit(request):
            return await call_next(request)

        if self._rate_limiter is None:
            return await call_next(request)

        ip = self._client_ip(request)
        try:
            allowed, retry_after = await self._rate_limiter.check_login(ip)
        except AUTH_RATELIMIT_UNAVAILABLE_ERRORS:
            detail, retry_after_value = auth_ratelimit_unavailable("Authentication is temporarily unavailable", ip)
            return ProblemDetail.from_type(
                ProblemType.SERVICE_UNAVAILABLE,
                detail=detail,
            ).to_response(headers={RETRY_AFTER_HEADER: retry_after_value})
        if not allowed:
            _log.warning("auth_ratelimit.exceeded", extra={"ip": ip, "retry_after": retry_after})
            return ProblemDetail.from_type(
                ProblemType.RATE_LIMITED,
                detail="Too many login attempts. Try again later.",
            ).to_response(headers={RETRY_AFTER_HEADER: str(retry_after)})

        return await call_next(request)

    def _should_rate_limit(self, request: Request) -> bool:
        if request.method not in ("POST", "PUT", "PATCH"):
            return False
        token = request.headers.get(RATELIMIT_BYPASS_HEADER, "")
        # FAR-1135: bypass token is hot-reloadable — resolve the override
        # per-request so an admin rotation takes effect without a restart.
        bypass = override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", self._bypass_token or "")
        if _matches_bypass_token(token, bypass):
            return False
        path = request.url.path
        # FAR-535: the demo auto-login path NEVER touches the shared
        # AuthRateLimiter — at ANY layer, handler AND middleware. Exempting it
        # here (mirroring the /hitl/ special-case in RateLimitMiddleware) means
        # demo requests can neither inherit /login lockouts (429) nor re-arm
        # lockout keys (setex). Its abuse cap is the RateLimitMiddleware demo
        # rule (10/hour, with the process-local floor when Redis is absent).
        if path.startswith(DEMO_RULE_PREFIX):
            return False
        return path.startswith("/api/v1/auth/")

    @staticmethod
    def _client_ip(request: Request) -> str:
        return _request_client_ip(request)


# ---------------------------------------------------------------------------
# SCIM surface rate limiter
# ---------------------------------------------------------------------------

SCIM_PATH_PREFIX = "/scim"

#: Process-local bound on tracked failure identities. On overflow the oldest
#: entry is dropped (a simplest-possible bound, like the demo floor).
_SCIM_FAILURE_MAX_KEYS = 4096

#: Global failed-auth ceiling across ALL identities (every source IP and every
#: presented token). The per-identity lockout alone can be evaded by presenting
#: a fresh token from a fresh source IP on every guess, so this bounds the whole
#: surface: at most this many failed attempts are tolerated in the window
#: regardless of how they are distributed. It is deliberately high enough that
#: an ordinary mistyped credential cannot let ten requests deny the surface.
_SCIM_GLOBAL_MAX_FAILURES = 100
_SCIM_GLOBAL_FAILURE_WINDOW_S = 60
#: Hard bound on the retained global failure log. It is pruned to the window on
#: every check, so this only caps a pathological burst between checks.
_SCIM_GLOBAL_FAILURE_MAX_ENTRIES = 10_000


def _is_scim_path(path: str) -> bool:
    """Whether *path* belongs to the SCIM surface (``/scim`` or ``/scim/...``)."""
    return path == SCIM_PATH_PREFIX or path.startswith(f"{SCIM_PATH_PREFIX}/")


def _bearer_token(request: Request) -> str | None:
    """Return the bearer credential from the ``Authorization`` header, if any.

    The scheme is matched case-insensitively (RFC 7235 makes it
    case-insensitive), so a request sent with ``bearer`` cannot dodge the
    per-token bucket that ``Bearer`` would be charged. A non-bearer scheme, a
    missing header or an empty credential returns ``None``.
    """
    header = request.headers.get("Authorization", "")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = credential.strip()
    return token or None


def _scim_token_key(request: Request) -> str | None:
    """Return a non-reversible bucket key for the presented bearer token.

    The raw token is a credential, so it is hashed before it ever reaches a
    Redis key, a log line or an exception. Returns ``None`` when no usable
    bearer credential is presented — such a request is keyed by source IP only.
    """
    token = _bearer_token(request)
    if token is None:
        return None
    return f"tok:{hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]}"


def _is_scim_api_path(path: str) -> bool:
    """Whether *path* is on the SCIM 2.0 API router (``/scim/v2...``).

    The bare ``/scim`` and ``/scim/`` paths are the front-door/unknown-path
    surface: they are not SCIM routes, resolve no authentication dependency and
    therefore never need the durable bearer-override store read.
    """
    return path == SCIM_API_PATH_PREFIX or path.startswith(f"{SCIM_API_PATH_PREFIX}/")


async def _refresh_scim_token_override(request: Request, settings: Settings) -> None:
    """Refresh the durable SCIM bearer override into this process's store.

    The session comes from the ``audit_session`` dependency seam so a test can
    substitute a double exactly as the other isolated SCIM writes do. The read
    is TTL-cached and single-flight (``durable.refresh_persisted_overrides``),
    so concurrent callers share one database transaction.
    """
    from farna.core.audit_coverage import audit_session
    from farna.core.runtime_config.durable import refresh_persisted_overrides

    app = request.scope.get("app")
    overrides = getattr(app, "dependency_overrides", {})
    provider = overrides.get(audit_session, audit_session)
    await refresh_persisted_overrides(provider, settings)


class ScimTokenOverrideMiddleware(BaseHTTPMiddleware):
    """Adopt a durable SCIM token rotation before SCIM authentication runs.

    The durable override (persisted encrypted in ``system_config`` so a rotation
    is shared across processes and survives a restart) is refreshed into this
    process's runtime-config store through the TTL-cached, single-flight helper
    — at most one database transaction per
    :data:`~farna.core.runtime_config.durable.DURABLE_OVERRIDE_REFRESH_TTL_SECONDS`
    window per process, regardless of request volume. The refresh is attempted
    only for a SCIM API path (``/scim/v2...``) that presents a bearer
    credential: missing-bearer requests, the bare ``/scim`` / ``/scim/`` paths
    and a disabled surface never touch the store. It sits outside the
    rejected-write recorder and the SCIM limiter so both see the refreshed
    value.

    This middleware never decides the response. A failed refresh is logged and
    recorded on ``request.state.scim_token_override_unavailable``; the SCIM
    limiter enforces its lockout and request ceiling first and only then fails
    closed with ``503`` for the request that needed the store, so throttled
    traffic is still throttled and unauthenticated or unknown-path traffic is
    not turned into a 503.
    """

    def __init__(self, app: FastAPI, settings: Settings | None = None) -> None:
        super().__init__(app)
        resolved = settings or get_settings()
        self._scim_enabled = resolved.scim_enabled
        self._settings = resolved

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if self._needs_token_override(request):
            try:
                await _refresh_scim_token_override(request, self._settings)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning(
                    "scim.token_override_load_failed",
                    extra={"path": request.url.path},
                    exc_info=True,
                )
                request.state.scim_token_override_unavailable = True
        return await call_next(request)

    def _needs_token_override(self, request: Request) -> bool:
        return self._scim_enabled and _is_scim_api_path(request.url.path) and _bearer_token(request) is not None


class _ScimFailureTracker:
    """Process-local failed-SCIM-auth counter with escalating backoff.

    Mirrors ``core.rate_limiter.AuthRateLimiter`` in memory, so the lockout
    still works when Redis is absent — unlike the shared request ceiling, which
    needs Redis (the auth limiter degrades the same way).

    Two bounds are enforced, because neither alone is sufficient:

    * a per-identity lockout (the presented token and the source IP, tracked
      separately) that locks an identity out after ``max_attempts`` failures;
    * a global failed-attempt ceiling across every identity, so an attacker who
      rotates tokens and source IPs on each guess cannot evade the per-identity
      counters and guess without limit.

    The backoff escalates (60s, 120s, 240s, ... capped at one hour) by keeping a
    per-identity *strike* count that survives the failure window: every time a
    lockout is set the strike increments, and the delay is derived from the
    strike rather than from the (transient) failure count. A successful
    authenticated request clears the identity's ladder.

    It is per-process: a multi-machine deployment keeps one counter per process.
    """

    def __init__(
        self,
        max_attempts: int = 10,
        window_s: int = 60,
        clock: Callable[[], float] = time.monotonic,
        global_max_failures: int = _SCIM_GLOBAL_MAX_FAILURES,
        global_window_s: int = _SCIM_GLOBAL_FAILURE_WINDOW_S,
    ) -> None:
        self._max_attempts = max(1, max_attempts)
        self._window_s = window_s
        self._clock = clock
        self._failures: dict[str, list[float]] = {}
        self._lockouts: dict[str, float] = {}
        self._strikes: dict[str, int] = {}
        self._global_max_failures = max(1, global_max_failures)
        self._global_window_s = global_window_s
        self._global_failures: list[float] = []

    async def check(self, key: str) -> tuple[bool, int]:  # NOSONAR S7503 - async interface seam
        """Return ``(allowed, retry_after)`` for *key*.

        Reads the current combination of failures and lockout state. When the
        failure window is already at the threshold this method DOES record state
        before refusing: it takes one more strike (escalating the backoff) and
        arms the lockout, then returns ``(False, backoff)``. Every other path
        records nothing.
        """
        now = self._clock()
        locked_until = self._lockouts.get(key)
        if locked_until is not None:
            if locked_until > now:
                return False, max(1, math.ceil(locked_until - now))
            del self._lockouts[key]
        failures = self._recent_failures(key, now)
        if len(failures) >= self._max_attempts:
            strike = self._strikes.get(key, 0) + 1
            self._remember_strike(key, strike)
            backoff = self._compute_backoff(strike)
            self._remember_lockout(key, now + backoff)
            return False, backoff
        return True, 0

    async def check_global(self) -> tuple[bool, int]:  # NOSONAR S7503 - async interface seam
        """Return ``(allowed, retry_after)`` for the whole surface.

        The ceiling counts failed attempts across every identity in the global
        window, so rotating tokens and source IPs cannot defeat it. The
        ``retry_after`` is the time until the oldest counted failure leaves the
        window (at least one second).
        """
        now = self._clock()
        self._prune_global(now)
        if len(self._global_failures) >= self._global_max_failures:
            oldest = self._global_failures[0]
            return False, max(1, math.ceil(oldest + self._global_window_s - now))
        return True, 0

    async def record_failure(self, key: str) -> None:  # NOSONAR S7503 - async interface seam
        """Record one failed authentication for *key*'s per-identity counter."""
        now = self._clock()
        if key not in self._failures and len(self._failures) >= _SCIM_FAILURE_MAX_KEYS:
            del self._failures[next(iter(self._failures))]
        self._failures.setdefault(key, []).append(now)

    async def record_global_failure(self) -> None:  # NOSONAR S7503 - async interface seam
        """Record one failed authentication against the surface-wide ceiling.

        Called ONCE per failed request, not once per identity key: the ceiling
        counts attempts, not identities, so a single guess that fails on both
        the source-IP and token counters must not spend two of the budget.
        """
        self._global_failures.append(self._clock())
        if len(self._global_failures) > _SCIM_GLOBAL_FAILURE_MAX_ENTRIES:
            del self._global_failures[: len(self._global_failures) - _SCIM_GLOBAL_FAILURE_MAX_ENTRIES]

    async def record_success(self, key: str) -> None:  # NOSONAR S7503 - async interface seam
        """Clear all failure and escalation state for *key* after a success."""
        self._failures.pop(key, None)
        self._lockouts.pop(key, None)
        self._strikes.pop(key, None)

    def _recent_failures(self, key: str, now: float) -> list[float]:
        cutoff = now - self._window_s
        recent = [stamp for stamp in self._failures.get(key, []) if stamp > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def _prune_global(self, now: float) -> None:
        cutoff = now - self._global_window_s
        self._global_failures = [stamp for stamp in self._global_failures if stamp > cutoff]

    def _remember_strike(self, key: str, strike: int) -> None:
        if key not in self._strikes and len(self._strikes) >= _SCIM_FAILURE_MAX_KEYS:
            del self._strikes[next(iter(self._strikes))]
        self._strikes[key] = strike

    def _remember_lockout(self, key: str, until: float) -> None:
        if key not in self._lockouts and len(self._lockouts) >= _SCIM_FAILURE_MAX_KEYS:
            del self._lockouts[next(iter(self._lockouts))]
        self._lockouts[key] = until

    def _compute_backoff(self, strike: int) -> int:
        """Delay for the given strike count: 60s, doubling per strike, capped at 1h."""
        return min(int(pow(2, strike - 1) * 60), 3600)


class ScimRateLimitMiddleware(BaseHTTPMiddleware):
    """Dedicated rate limiting and failed-auth lockout for ``/scim``.

    ``RateLimitMiddleware`` covers ``/api/v1`` and ``/mcp`` and
    ``AuthRateLimitMiddleware`` is scoped to ``/api/v1/auth``; nothing matched
    ``/scim``, so the shared bearer was an unthrottled online guessing oracle.
    This middleware adds:

    * a request ceiling per presented bearer credential (a static bearer token
      keyed by a digest of the credential, never the credential; an OAuth access
      token keyed by client id and secret generation), falling back to a
      per-source-IP bucket only when no bearer credential is presented;
    * a per-identity failed-authentication lockout with escalating backoff;
    * a global failed-attempt ceiling across every identity, which bounds an
      attacker who rotates tokens and source IPs on each guess.

    The request ceiling is deliberately NOT also keyed by source IP when a
    token is presented: behind the shipped nginx / Helm frontend the peer
    address collapses to the proxy IP, so a shared IP bucket would let one
    caller's traffic exhaust the valid identity provider's budget. The global
    failure ceiling absorbs what the per-IP bucket used to bound.

    A signature-valid, unexpired OAuth access token counts as a
    valid credential too, and is bucketed by its client id and secret generation
    rather than by the token itself, so minting another token for the same secret
    generation never buys a fresh request budget. A rotation starts the new
    generation's bucket, so a token outliving a rotation cannot spend the new
    secret's budget: once a newer generation has been seen, all older ones share
    one ``:stale`` bucket.

    The token endpoint is throttled on its refusals only (see
    :meth:`_dispatch_token_request`): behind a shared proxy IP, anything that
    refused a request before its client secret was checked would let an
    anonymous caller stop the real identity provider from getting tokens.

    A request presenting the configured SCIM token bypasses the failed-auth
    lockout (including the global one) so another token's guesses cannot lock
    the valid identity provider out. It still consumes the request ceiling, so
    a leaked token cannot be used to flood the surface. An attacker who already
    knows the valid token has the credential regardless, so the bypass grants
    them nothing they did not already have.
    """

    def __init__(
        self,
        app: FastAPI,
        settings: Settings | None = None,
        registry: RateLimiterRegistry | None = None,
        failure_tracker: _ScimFailureTracker | None = None,
    ) -> None:
        super().__init__(app)
        resolved = settings or get_settings()
        self._enabled = resolved.scim_rate_limit_enabled
        self._max_requests = resolved.scim_rate_limit_requests
        self._window_s = resolved.scim_rate_limit_window_seconds
        self._bypass_token = resolved.ratelimit_bypass_token
        self._boot_scim_token = resolved.scim_token
        self._secret_key = resolved.secret_key
        self._registry = registry or _create_registry(resolved)
        #: Newest secret generation this process has seen per OAuth client.
        self._latest_generation: dict[str, int] = {}
        if isinstance(self._registry, _NoopRateLimiter):
            # The shared request ceiling needs Redis, exactly like the auth
            # limiter. Without it the failed-auth lockout below is the only
            # control, so the deployment is told once at construction rather
            # than failing silently per request. (If Redis is configured but
            # unavailable at request time the registry is real and each check
            # fails open with its own warning.)
            _log.warning("scim_ratelimit.request_ceiling_disabled_no_redis")
        self._failures = failure_tracker or _ScimFailureTracker(
            max_attempts=resolved.scim_auth_max_failures,
            window_s=resolved.scim_auth_failure_window_seconds,
        )

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        override_unavailable = getattr(request.state, "scim_token_override_unavailable", False) is True
        if not self._is_limited_request(request):
            if override_unavailable:
                return self._authentication_configuration_unavailable()
            return await call_next(request)
        if request.url.path == TOKEN_PATH:
            return await self._dispatch_token_request(request, call_next)

        valid_token, token_key = self._credential_identity(request)
        # A failed durable-override refresh must not trust the possibly stale
        # in-memory token: fail closed on the valid-token bypass so the lockout
        # and request-ceiling checks below are still enforced first.
        if override_unavailable:
            valid_token = False
        ip_key = f"ip:{_request_client_ip(request)}"
        failure_keys = [ip_key] if token_key is None else [ip_key, token_key]

        # The failed-auth lockout is checked before the route runs, so a locked
        # identity cannot keep exercising the token comparison. A request that
        # presents the configured token skips it: behind a shared proxy IP,
        # another token's failures (or guesses) must not lock the valid IdP out.
        if not valid_token:
            blocked = await self._lockout_response(failure_keys)
            if blocked is not None:
                return blocked

        exhausted_retry_after = await self._consume_requests(ip_key, token_key)
        if exhausted_retry_after is not None:
            _log.warning("scim_ratelimit.exceeded", extra={"identity": token_key or ip_key})
            return self._too_many(exhausted_retry_after, "SCIM rate limit exceeded. Try again later.")

        if override_unavailable:
            return self._authentication_configuration_unavailable()

        response: Response = await call_next(request)
        await self._record_outcome(response, valid_token, failure_keys)
        return response

    def _credential_identity(self, request: Request) -> tuple[bool, str | None]:
        """The presented credential's validity and its bucket key."""
        presented_token = _bearer_token(request)
        oauth_claims = self._oauth_claims(presented_token)
        if oauth_claims is not None:
            return True, self._client_bucket_key(oauth_claims)
        return self._presented_token_is_valid(presented_token), _scim_token_key(request)

    def _client_bucket_key(self, claims: ScimTokenClaims) -> str:
        """The bucket identity of a verified access token's client and generation."""
        client_id, generation = claims.client_id, claims.generation
        latest = self._latest_generation.get(client_id)
        if latest is not None and generation < latest:
            return f"client:{client_id}:stale"
        if latest is None and len(self._latest_generation) >= _SCIM_FAILURE_MAX_KEYS:
            del self._latest_generation[next(iter(self._latest_generation))]
        self._latest_generation[client_id] = generation
        return f"client:{client_id}:{generation}"

    async def _record_outcome(self, response: Response, valid_token: bool, failure_keys: list[str]) -> None:
        """Feed the failed-auth counters from the upstream route's response."""
        if response.status_code == 401 and not valid_token:
            for key in failure_keys:
                await self._failures.record_failure(key)
            await self._failures.record_global_failure()
        elif response.status_code < 300:
            for key in failure_keys:
                await self._failures.record_success(key)

    async def _dispatch_token_request(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Let the route check the secret first, then throttle what it refused.

        A proven client spends its own budget, which only holders of its secret
        can consume. Refusals share the source-IP budget and lockout. Guessing a
        256-bit secret is not made feasible by checking it before the lockout.
        """
        setattr(request.state, CLIENT_BUDGET_ATTRIBUTE, self._consume_client_budget)
        response = await call_next(request)
        # A 429 from the route is a proven client over its own budget.
        if response.status_code < 400 or response.status_code == 429:
            return response

        ip_key = f"ip:{_request_client_ip(request)}"
        blocked = await self._lockout_response([ip_key])
        if blocked is not None:
            return blocked
        retry_after = await self._consume_requests(ip_key, None)
        if retry_after is not None:
            return self._too_many(retry_after, "SCIM rate limit exceeded. Try again later.")
        if response.status_code == 401:
            await self._failures.record_failure(ip_key)
            await self._failures.record_global_failure()
        return response

    async def _consume_client_budget(self, client_id: str) -> int | None:
        """Spend one token request of a proven client; retry-after when exhausted."""
        allowed, retry_after = await self._consume_request_key(f"scim:issue:{client_id}")
        return None if allowed else retry_after

    async def _lockout_response(self, failure_keys: list[str]) -> Response | None:
        """Return a 429 when a failed-auth lockout is active, else ``None``.

        Checks each of the request's failure identities and then the global
        ceiling, so a locked identity is refused before the route runs.
        """
        for key in failure_keys:
            allowed, retry_after = await self._failures.check(key)
            if not allowed:
                _log.warning("scim_ratelimit.locked_out", extra={"identity": key})
                return self._too_many(retry_after, "Too many failed SCIM authentication attempts. Try again later.")
        allowed, retry_after = await self._failures.check_global()
        if not allowed:
            _log.warning("scim_ratelimit.globally_locked_out", extra={"retry_after": retry_after})
            return self._too_many(retry_after, "Too many failed SCIM authentication attempts. Try again later.")
        return None

    def _presented_token_is_valid(self, presented_token: str | None) -> bool:
        """Whether *presented_token* is the configured SCIM bearer, in constant time.

        The effective token is resolved per request from the runtime-config store
        (refreshed from the durable persisted override by
        ``ScimTokenOverrideMiddleware`` before this limiter runs); the boot
        token is the fallback.
        """
        valid_token = override_or("FARNA_CONTROL_SCIM_TOKEN", self._boot_scim_token)
        if not presented_token or not valid_token:
            return False
        return hmac.compare_digest(presented_token.encode("utf-8"), valid_token.encode("utf-8"))

    def _oauth_claims(self, presented_token: str | None) -> ScimTokenClaims | None:
        """The verified claims of a presented OAuth access token, else ``None``.

        Signature and expiry only: revocation is enforced by the route, so a
        revoked token is refused there and still consumes this request budget.
        """
        if not presented_token:
            return None
        try:
            return decode_access_token(presented_token, self._secret_key)
        except InvalidScimTokenError:
            return None

    def _is_limited_request(self, request: Request) -> bool:
        if not self._enabled or not _is_scim_path(request.url.path):
            return False
        bypass = override_or("FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN", self._bypass_token or "")
        return not _matches_bypass_token(request.headers.get(RATELIMIT_BYPASS_HEADER, ""), bypass)

    async def _consume_requests(self, ip_key: str, token_key: str | None) -> int | None:
        """Consume one request from the identity's shared bucket.

        The bucket is keyed by the presented token when there is one, and by the
        source IP only when there is not. It is deliberately not keyed by BOTH:
        behind a shared proxy every client collapses to the proxy IP, so a
        per-IP bucket would let one caller exhaust the valid IdP's budget.

        Returns the retry-after in seconds when the bucket is exhausted, or
        ``None`` when the request may proceed.
        """
        key = f"scim:{token_key if token_key is not None else ip_key}"
        allowed, retry_after = await self._consume_request_key(key)
        return None if allowed else retry_after

    async def _consume_request_key(self, key: str) -> tuple[bool, int]:
        """Consume one request from a single key's shared bucket.

        The ceiling needs the Redis registry, exactly like the auth limiter: with
        no Redis the registry is the noop limiter and the ceiling is disabled
        (the failed-auth lockout still applies); a registry error fails open
        with a warning, never as a 500. Both are logged rather than silent.
        """
        if isinstance(self._registry, _NoopRateLimiter):
            return True, 0
        try:
            if type(self._registry) is RateLimiterRegistry:
                return await self._registry.check_with_retry_after(key, self._max_requests, self._window_s)
            result = await self._registry.check(key, self._max_requests, self._window_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("scim_ratelimit.check_failed", extra={"key": key}, exc_info=True)
            return True, 0
        if isinstance(result, tuple):
            return result[0], result[1]
        if not result:
            return False, self._window_s
        return True, 0

    @staticmethod
    def _authentication_configuration_unavailable() -> Response:
        """Render the fail-closed SCIM 503 when the durable override store is unreadable."""
        from farna.api.scim.errors import scim_error_response

        return scim_error_response(503, "SCIM authentication configuration is temporarily unavailable")

    @staticmethod
    def _too_many(retry_after: int, detail: str) -> Response:
        """Render a SCIM 429 as the RFC 7644 error envelope.

        The limiter sits outside the SCIM router, so it must render the same
        ``application/scim+json`` error document the router's error rendering
        produces rather than the application-wide RFC 9457 Problem Details body.
        The import is local: ``farna.api.scim.errors`` pulls in the SCIM schema
        registry, and keeping it inside this branch avoids any chance of a
        module-import cycle between the middleware and the SCIM surface.
        """
        from farna.api.scim.errors import SCIM_TYPE_TOO_MANY, scim_error_response

        return scim_error_response(
            429,
            detail,
            scim_type=SCIM_TYPE_TOO_MANY,
            headers={RETRY_AFTER_HEADER: str(max(1, retry_after))},
        )


async def shutdown_rate_limiters() -> None:
    """Close all Redis clients created by the rate limiter middleware.

    Call during application shutdown to release Redis connections.
    Safe to call multiple times — subsequent calls are no-ops once
    the set is empty.
    """
    for client in _redis_clients:
        try:
            await client.aclose()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to close rate limiter Redis client")
    _redis_clients.clear()
    _log.info("Rate limiter Redis clients closed")
