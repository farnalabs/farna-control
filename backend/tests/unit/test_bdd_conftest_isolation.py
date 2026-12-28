"""Regression tests for BDD conftest dependency-override isolation (FAR-3660)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

_ISOLATION_SCRIPT = textwrap.dedent(
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from tests.bdd import conftest

    from fastapi.testclient import TestClient
    from farna.api.dependencies import get_db_session, get_plan_context
    from farna.api.main import app
    from farna.auth.dependencies import get_current_user_or_api_key
    from farna.settings import get_settings

    prior_db_session = object()
    unrelated = object()
    app.dependency_overrides[get_db_session] = prior_db_session
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    unauth_gen = conftest.unauth_client.__wrapped__(conftest.make_mock_session())
    try:
        next(unauth_gen)
        assert app.dependency_overrides[get_db_session] is not prior_db_session
    finally:
        unauth_gen.close()
    assert app.dependency_overrides[get_db_session] is prior_db_session
    assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
    assert get_settings not in app.dependency_overrides
    app.dependency_overrides.clear()

    prior_plan = object()
    unrelated = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    client_gen = conftest._make_test_client(
        conftest.make_mock_session(),
        username="testuser",
        organisation_id=conftest.ORG_ID,
        account_id=conftest.USER_ID,
        org_role="admin",
    )
    try:
        next(client_gen)
        assert app.dependency_overrides[get_plan_context] is not prior_plan
    finally:
        client_gen.close()
    assert app.dependency_overrides[get_plan_context] is prior_plan
    assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
    assert get_db_session not in app.dependency_overrides
    assert get_settings not in app.dependency_overrides
    app.dependency_overrides.clear()

    prior_plan = object()
    unrelated = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    app.dependency_overrides[get_current_user_or_api_key] = unrelated
    state = {"org_role": "admin"}
    with conftest._shared_teams_client(state, conftest.make_mock_session()) as teams_client:
        assert isinstance(teams_client, TestClient)
        assert app.dependency_overrides[get_plan_context] is not prior_plan
    assert app.dependency_overrides[get_plan_context] is prior_plan
    assert app.dependency_overrides[get_current_user_or_api_key] is unrelated
    assert get_db_session not in app.dependency_overrides
    assert get_settings not in app.dependency_overrides
    assert "_client_generators" not in state
    app.dependency_overrides.clear()

    prior_plan = object()
    app.dependency_overrides[get_plan_context] = prior_plan
    plan = MagicMock()
    request = SimpleNamespace(node=SimpleNamespace(_plan_context=plan))
    client = MagicMock()
    client.get.return_value = MagicMock(status_code=200, json=lambda: {"items": [], "total": 0})
    conftest._shared_get_teams(request, client)
    assert app.dependency_overrides[get_plan_context] is prior_plan
    app.dependency_overrides.clear()

    print("4 isolation checks passed")
    """
)


def test_bdd_conftest_isolation_and_team_client_closure() -> None:
    """The BDD clients scope and restore only the overrides they install."""
    result = subprocess.run(  # noqa: S603 - fixed probe script, no untrusted input
        [sys.executable, "-c", _ISOLATION_SCRIPT],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    assert result.returncode == 0, result.stderr
    assert "4 isolation checks passed" in result.stdout
