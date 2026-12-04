"""Regression pin for auth-dependency isolation between unit tests.

The merge train's full backend unit run once answered authenticated route
requests with ``401 Not authenticated`` when an earlier test on the same xdist
worker left the process-global ``app.dependency_overrides`` in a state that did
not authenticate. The guard is the autouse
``_restore_app_dependency_overrides`` fixture in ``tests/unit/conftest.py``:
it snapshots the override mapping before each test and restores that baseline
after, discarding anything the test (or its fixtures) left behind.

These two ordered tests pin that contract. The first deliberately installs an
override and does NOT clean it up, standing in for a leaking sibling test. The
second asserts the override is gone AND that the affected System Maps list
request still authenticates and returns 200 - the exact request shape the merge
train saw 401. Without the autouse restore fixture the first assertion in the
second test fails; the second test would then observe the leaked override, not
a clean baseline.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from tests.unit.api.test_system_maps_routes import _Harness, _install_overrides

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_BASE = "/api/v1/system-maps"


def test_leaky_sibling_installs_an_override_without_cleaning_up() -> None:
    """Simulate a leaking test: install an auth override and never remove it."""
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="leaked",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )
    assert get_current_user in app.dependency_overrides


def test_restored_baseline_authenticates_the_affected_request() -> None:
    """The next test must start from the restored baseline, then serve the route."""
    # The override installed by the previous test must NOT survive here.
    assert get_current_user not in app.dependency_overrides

    # The affected request: an authenticated list read must not answer 401 even
    # though the previous test left the process-global app overridden.
    harness = _Harness()
    with harness:
        _install_overrides(harness)
        try:
            harness.stub("list_maps_by_org", AsyncMock(return_value=[]))
            response = TestClient(app).get(_BASE)
            assert response.status_code == 200, response.text
        finally:
            app.dependency_overrides.clear()
