"""The pre-auth allowlist must equal the live set of ungated API routes (FAR-2952).

``AuthenticationOrderMiddleware`` treats every ``/api/v1`` route that is not on
``PRE_AUTH_API_ROUTES`` as one whose authentication must answer first (a
pre-routing shape guard is pre-empted with 401 for a caller with no credential).
That makes the list load-bearing in both directions:

* a route that is public by design and MISSING from it is answered 401 for a
  malformed request, where the shipped client expects the route's own answer
  (login, health checks, webhooks all break);
* a route that carries authentication and is PRESENT on it skips the
  pre-auth guard entirely, so a malformed request reaches the shape guard before
  the route's auth dependency - the FAR-2952 hole, for that route.

This test derives the set mechanically from the live route graph - a route is
"gated" when it carries a permission tag or a principal dependency - and
requires an exact match. Adding a new API route without a principal therefore
fails here until it is either given authentication or deliberately allowlisted
with a reason, which is the review the contract needs.
"""

from __future__ import annotations

import os

# The app import constructs the database engine during module import; keep this
# architecture test runnable standalone like the sibling route-coverage tests.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

from farna.api.main import app
from farna.api.middleware.auth_ordering import API_PATH_PREFIX, PRE_AUTH_API_ROUTES
from tests.unit.api.route_introspection import (
    PRINCIPAL_DEPENDENCIES,
    get_all_apiroutes,
    get_applied_dependency_names,
    get_permission_tag,
)

_SUPPORTED_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


def _api_route_keys() -> dict[tuple[str, str], bool]:
    """``(method, path) -> gated`` for every live ``/api/v1`` route (HEAD excluded)."""
    keys: dict[tuple[str, str], bool] = {}
    for route in get_all_apiroutes(app):
        if not route.path.startswith(API_PATH_PREFIX + "/"):
            continue
        methods = (route.methods or set()) - {"HEAD", "OPTIONS"}
        unsupported = methods - _SUPPORTED_HTTP_METHODS
        assert not unsupported, f"unsupported HTTP methods on {route.path}: {sorted(unsupported)}"
        gated = get_permission_tag(route) is not None or bool(get_applied_dependency_names(route) & PRINCIPAL_DEPENDENCIES)
        for method in methods:
            keys[(method, route.path)] = gated
    return keys


def test_pre_auth_allowlist_equals_the_live_ungated_api_routes() -> None:
    live_ungated = {key for key, gated in _api_route_keys().items() if not gated}
    declared = {(entry.method, entry.path) for entry in PRE_AUTH_API_ROUTES}

    missing = sorted(live_ungated - declared)
    stale = sorted(declared - live_ungated)

    assert not missing, "Ungated /api/v1 routes missing from PRE_AUTH_API_ROUTES. A route with no principal dependency is either public by design (add it here with a reason) or an authentication hole:\n" + "\n".join(f"{method} {path}" for method, path in missing)
    assert not stale, "PRE_AUTH_API_ROUTES entries that are not a live ungated route (stale entry, or the route now carries authentication and must not skip the pre-auth guard):\n" + "\n".join(f"{method} {path}" for method, path in stale)


def test_pre_auth_allowlist_entries_are_complete_and_unique() -> None:
    """Every entry names a real method and carries a non-blank reason."""
    seen: set[tuple[str, str]] = set()
    for entry in PRE_AUTH_API_ROUTES:
        assert entry.method in _SUPPORTED_HTTP_METHODS, f"bad method on {entry.path}: {entry.method}"
        assert entry.path.startswith(API_PATH_PREFIX + "/"), f"entry outside the API surface: {entry.path}"
        assert entry.reason.strip(), f"entry without a reason: {entry.method} {entry.path}"
        key = (entry.method, entry.path)
        assert key not in seen, f"duplicate allowlist entry: {entry.method} {entry.path}"
        seen.add(key)
