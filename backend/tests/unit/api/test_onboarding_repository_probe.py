"""Route tests for POST /api/v1/onboarding/repository-probe (STACK-03)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audit_session
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PATH = "/api/v1/onboarding/repository-probe"
_STACK = "python-uv-pytest"

_PYPROJECT = """\
[project]
name = "demo"
version = "0.1.0"
dependencies = ["pytest>=8.0"]

[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.ruff]
line-length = 120
"""


def _settings(*, repository_probe_root: str | None = None) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        repository_probe_root=repository_probe_root,
    )


def _principal(role: str) -> TenantPrincipal:
    return TenantPrincipal(username="tester", organisation_id=_ORG_ID, account_id=_USER_ID, org_role=role)


@contextmanager
def _client(principal: TenantPrincipal, settings: Settings | None = None) -> Iterator[TestClient]:
    mock_session = configure_mock_session(AsyncMock())
    audit_mock_session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    audit_begin = AsyncMock()
    audit_begin.__aenter__ = AsyncMock(return_value=None)
    audit_begin.__aexit__ = AsyncMock(return_value=False)
    audit_mock_session.begin = MagicMock(return_value=audit_begin)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    async def override_audit_session() -> AsyncGenerator[AsyncMock, None]:
        yield audit_mock_session

    app.dependency_overrides[get_settings] = lambda: settings or _settings()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[audit_session] = override_audit_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def client(tmp_path: Path) -> Generator[TestClient, None, None]:
    with _client(_principal("admin"), _settings(repository_probe_root=str(tmp_path))) as test_client:
        yield test_client


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = lambda: _settings()
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _write_passing_repository(root: Path) -> None:
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    (root / "uv.lock").write_text("", encoding="utf-8")


def test_repository_probe_returns_pass_for_a_matching_repository(client: TestClient, tmp_path: Path) -> None:
    _write_passing_repository(tmp_path)

    response = client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(tmp_path)})

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "pass"
    assert body["stack_id"] == _STACK
    assert body["stack_name"] == "Python with uv and pytest"
    assert body["reason_code"] is None
    assert body["reason"] is None
    assert len(body["commands"]) == 3
    for command in body["commands"]:
        assert command["command"]
        assert command["provenance"]["provenance_class"] == "derived"
        assert command["provenance"]["method"] == "repository_probe.python-uv-pytest.v1"
        assert command["evidence"]
        for record in command["evidence"]:
            assert record["provenance_class"] == "observed"


def test_repository_probe_returns_named_decline_for_an_unrecognised_repository(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# demo", encoding="utf-8")

    response = client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(tmp_path)})

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "decline"
    assert body["reason_code"] == "repository_unrecognised"
    assert body["reason"]
    assert not body["commands"]


def test_repository_probe_enforces_the_configured_probe_root(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    repo = tmp_path / "outside"
    repo.mkdir()
    _write_passing_repository(repo)

    with _client(_principal("operator"), _settings(repository_probe_root=str(allowed))) as test_client:
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(repo)})

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "decline"
    assert body["reason_code"] == "repository_path_not_allowed"
    assert body["reason"]
    assert not body["commands"]


def test_repository_probe_declines_a_path_that_cannot_be_resolved(client: TestClient) -> None:
    response = client.post(_PATH, json={"stack_id": _STACK, "repository_path": "bad\u0000path"})

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "decline"
    assert body["reason_code"] == "repository_not_found"
    assert body["reason"]
    assert not body["commands"]


def test_repository_probe_requires_a_credential(unauth_client: TestClient, tmp_path: Path) -> None:
    response = unauth_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(tmp_path)})

    assert response.status_code in (401, 403)


def test_repository_probe_refuses_a_viewer(tmp_path: Path) -> None:
    with _client(_principal("viewer")) as test_client:
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(tmp_path)})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "payload",
    [
        {"repository_path": "/tmp/repo"},
        {"stack_id": _STACK},
        {"stack_id": _STACK, "repository_path": ""},
        {"stack_id": "", "repository_path": "/tmp/repo"},
    ],
)
def test_repository_probe_validates_the_request_body(client: TestClient, payload: dict[str, str]) -> None:
    response = client.post(_PATH, json=payload)

    assert response.status_code == 422


@pytest.mark.parametrize("probe_root", [None, "   "])
def test_repository_probe_fails_closed_when_no_probe_root_is_configured(probe_root: str | None, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_passing_repository(repo)

    with _client(_principal("operator"), _settings(repository_probe_root=probe_root)) as test_client:
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(repo)})

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "decline"
    assert body["reason_code"] == "repository_path_not_allowed"
    assert "FARNA_CONTROL_REPOSITORY_PROBE_ROOT" in body["reason"]
    assert not body["commands"]


def _captured_audit_payload(captured: AsyncMock) -> dict[str, Any]:
    captured.assert_awaited_once()
    return captured.call_args.kwargs["payload"]


def test_repository_probe_records_a_success_audit_outcome_for_a_passing_probe(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_passing_repository(repo)
    captured = AsyncMock()

    with (
        patch("farna.core.audit_coverage.append_audit_event_isolated", new=captured),
        _client(_principal("operator"), _settings(repository_probe_root=str(tmp_path))) as test_client,
    ):
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(repo)})

    assert response.status_code == 200
    assert response.json()["outcome"] == "pass"
    payload = _captured_audit_payload(captured)
    assert payload["outcome"] == "success"
    assert "reason" not in payload


def test_repository_probe_records_a_denied_audit_outcome_for_a_containment_refusal(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    repo = tmp_path / "outside"
    repo.mkdir()
    _write_passing_repository(repo)
    captured = AsyncMock()

    with (
        patch("farna.core.audit_coverage.append_audit_event_isolated", new=captured),
        _client(_principal("operator"), _settings(repository_probe_root=str(allowed))) as test_client,
    ):
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(repo)})

    assert response.status_code == 200
    assert response.json()["reason_code"] == "repository_path_not_allowed"
    payload = _captured_audit_payload(captured)
    assert payload["outcome"] == "denied"
    assert payload["reason"] == "repository_path_not_allowed"


def test_repository_probe_records_a_denied_audit_outcome_for_a_declined_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# demo", encoding="utf-8")
    captured = AsyncMock()

    with (
        patch("farna.core.audit_coverage.append_audit_event_isolated", new=captured),
        _client(_principal("operator"), _settings(repository_probe_root=str(tmp_path))) as test_client,
    ):
        response = test_client.post(_PATH, json={"stack_id": _STACK, "repository_path": str(repo)})

    assert response.status_code == 200
    assert response.json()["reason_code"] == "repository_unrecognised"
    payload = _captured_audit_payload(captured)
    assert payload["outcome"] == "denied"
    assert payload["reason"] == "repository_unrecognised"
