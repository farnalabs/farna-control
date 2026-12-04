"""Deterministic regression pin for auth-dependency isolation between unit tests.

The merge train's full backend unit run once answered authenticated route
requests with ``401 Not authenticated`` when an earlier test on the same xdist
worker left the process-global ``app.dependency_overrides`` in a state that did
not authenticate. The guard is the autouse
``_restore_app_dependency_overrides`` fixture in ``tests/unit/conftest.py``: it
snapshots the override mapping before each test and restores that baseline
after, discarding anything the test (or its fixtures) left behind.

This pin drives that fixture's generator directly - run setup, install a leaked
override, advance to teardown - rather than relying on two separate tests
running in sequence. That distinction matters because CI runs unit tests with
``-n 2 --dist worksteal``, which can place two sibling tests on different
workers; an ordered pair would then start the "second" test from a clean
per-worker baseline and pass even with the restore removed. Driving the
generator keeps the pin on a single worker and fails without the restore: the
leaked override survives teardown and replaces the baseline.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator

from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from tests.unit.conftest import _restore_app_dependency_overrides

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _principal(username: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username=username,
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )


def _raw_fixture() -> Callable[[], Generator[None, None, None]]:
    """Return the fixture's underlying generator function.

    ``@pytest.fixture`` returns a ``FixtureFunctionDefinition`` wrapper that
    refuses direct calls; the raw generator is exposed as ``__wrapped__`` (or is
    the object itself on pytest versions that return the function unchanged).
    """
    return getattr(  # type: ignore[no-any-return]
        _restore_app_dependency_overrides,
        "__wrapped__",
        _restore_app_dependency_overrides,
    )


def test_teardown_discards_a_leaked_override_and_restores_the_baseline() -> None:
    """A leaked override must not survive the restore fixture's teardown."""
    baseline_principal = _principal("baseline")

    def _baseline_override() -> AuthenticatedPrincipal:
        return baseline_principal

    # Baseline auth state the fixture must restore. Only this key is touched.
    app.dependency_overrides[get_current_user] = _baseline_override
    try:
        fixture = _raw_fixture()()
        try:
            next(fixture)  # setup: snapshot the baseline (including _baseline_override)
            # Simulate a leaking sibling test: replace the override, never clean up.
            app.dependency_overrides[get_current_user] = lambda: _principal("leaked")
            assert app.dependency_overrides[get_current_user] is not _baseline_override
        finally:
            next(fixture, None)  # teardown: discard the leaked override, restore baseline

        # The baseline callable is back - the leaked override did not survive.
        assert app.dependency_overrides[get_current_user] is _baseline_override
        assert app.dependency_overrides[get_current_user]() is baseline_principal
    finally:
        # Remove ONLY the key this test installed (never clear the global map).
        app.dependency_overrides.pop(get_current_user, None)
