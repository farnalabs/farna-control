"""Regression tests for BDD conftest dependency-override isolation (FAR-3660)."""

from __future__ import annotations

import os
from collections.abc import Generator
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _restore_environment() -> Generator[None, None, None]:
    """Importing the BDD conftest sets suite environment defaults; restore them."""
    baseline = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(baseline)


def test_unauth_client_restores_only_snapshotted_overrides() -> None:
    from farna.api.dependencies import get_db_session
    from farna.api.main import app
    from farna.auth.dependencies import get_current_user_or_api_key
    from farna.settings import get_settings
    from tests.bdd import conftest

    prior_db_session = object()
    unrelated = object()
    app.dependency_overrides[get_db_session] = prior_db_session
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    try:
        gen = conftest.unauth_client.__wrapped__(conftest.make_mock_session())
        try:
            next(gen)
            assert app.dependency_overrides[get_db_session] is not prior_db_session
        finally:
            gen.close()
        assert app.dependency_overrides[get_db_session] is prior_db_session
        assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
        assert get_settings not in app.dependency_overrides
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_make_test_client_restores_only_snapshotted_overrides() -> None:
    from farna.api.dependencies import get_db_session, get_plan_context
    from farna.api.main import app
    from farna.auth.dependencies import get_current_user_or_api_key
    from farna.settings import get_settings
    from tests.bdd import conftest

    prior_plan = object()
    unrelated = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    try:
        gen = conftest._make_test_client(
            conftest.make_mock_session(),
            username="testuser",
            organisation_id=conftest.ORG_ID,
            account_id=conftest.USER_ID,
            org_role="admin",
        )
        try:
            next(gen)
            assert app.dependency_overrides[get_plan_context] is not prior_plan
        finally:
            gen.close()
        assert app.dependency_overrides[get_plan_context] is prior_plan
        assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
        assert get_db_session not in app.dependency_overrides
        assert get_settings not in app.dependency_overrides
    finally:
        app.dependency_overrides.pop(get_plan_context, None)
        app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_shared_teams_client_closes_generator_and_restores_overrides() -> None:
    from farna.api.dependencies import get_db_session, get_plan_context
    from farna.api.main import app
    from farna.auth.dependencies import get_current_user_or_api_key
    from farna.settings import get_settings
    from tests.bdd import conftest

    prior_plan = object()
    unrelated = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    state: dict[str, object] = {"org_role": "admin"}
    try:
        with conftest._shared_teams_client(state, conftest.make_mock_session()) as client:
            assert isinstance(client, TestClient)
            assert app.dependency_overrides[get_plan_context] is not prior_plan
        assert app.dependency_overrides[get_plan_context] is prior_plan
        assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
        assert get_db_session not in app.dependency_overrides
        assert get_settings not in app.dependency_overrides
        assert "_client_generators" not in state
    finally:
        app.dependency_overrides.pop(get_plan_context, None)
        app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_shared_get_teams_scopes_plan_override_to_the_request() -> None:
    from farna.api.dependencies import get_plan_context
    from farna.api.main import app
    from tests.bdd import conftest

    prior_plan = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    plan = MagicMock()
    request = SimpleNamespace(node=SimpleNamespace(_plan_context=plan))
    client = MagicMock()
    client.get.return_value = MagicMock(status_code=200, json=lambda: {"items": [], "total": 0})
    try:
        conftest._shared_get_teams(request, client)
        assert app.dependency_overrides[get_plan_context] is prior_plan
    finally:
        app.dependency_overrides.pop(get_plan_context, None)
