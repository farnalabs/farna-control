"""GET /api/v1/runs/{run_id}/detection-only-outputs (FLOOR-03).

The route serves recorded in-harness hook and projected rule-file outputs with
reported provenance naming the author and the canonical detection-only label on
every item and on the envelope. It resolves the run through the shared
org-scoped run loader (missing or out-of-scope run -> 404, never an empty list)
and fails the response when a stored record carries a prevention claim.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.detection_only import DetectionOnlyOutputsResponse
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import resolve_required
from farna.detection_only import (
    DETECTION_ONLY_LABEL,
    check_detection_only_evidence,
    find_prevention_claims,
)
from farna.provenance_classes import ProvenanceClass
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_rls_preamble

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")

_PATH = f"/api/v1/runs/{_RUN_ID}/detection-only-outputs"
_MODULE = "farna.api.routes.detection_only"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",  # nosec - test-only value
    )


def _make_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    authz_result = MagicMock()
    authz_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=authz_result)
    return session


def _make_run() -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.organisation_id = _ORG_ID
    return run


def _row(
    *,
    source_kind: str = "in_harness_hook",
    source_name: str = "pre-commit",
    output: dict[str, Any] | None = None,
    summary: str | None = "Hook reported one finding.",
    author: str = "harness-runner",
    provenance_class: str = ProvenanceClass.REPORTED,
    detection_only: bool = True,
    label: str = DETECTION_ONLY_LABEL,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-0000000000b1"),
        run_id=_RUN_ID,
        source_kind=source_kind,
        source_name=source_name,
        output={"violations": 1} if output is None else output,
        summary=summary,
        author=author,
        provenance_class=provenance_class,
        detection_only=detection_only,
        label=label,
        recorded_at=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )


def _build_client(role: str = "viewer") -> TestClient:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[_get_session_factory] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    return TestClient(app)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    test_client = _build_client("viewer")
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()


def test_returns_recorded_outputs_labelled_detection_only_and_reported(
    client: TestClient,
) -> None:
    rows = [
        _row(),
        _row(
            source_kind="projected_rule_file",
            source_name="AGENTS.md",
            output={"bytes": 128},
            summary="Projected the repository rules file.",
            author="rule-projector",
        ),
    ]
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_detection_only_outputs", new=AsyncMock(return_value=rows)),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == str(_RUN_ID)
    assert body["label"] == "detection-only"
    assert body["provenance_class"] == "reported"
    assert body["detection_only"] is True
    assert body["disclosure"]
    assert len(body["outputs"]) == 2
    first = body["outputs"][0]
    assert first["label"] == "detection-only"
    assert first["provenance_class"] == "reported"
    assert first["detection_only"] is True
    assert first["author"] == "harness-runner"
    assert first["source_kind"] == "in_harness_hook"
    assert first["source_name"] == "pre-commit"
    assert first["output"] == {"violations": 1}
    assert first["recorded_at"].startswith("2026-12-19T12:00:00")
    second = body["outputs"][1]
    assert second["source_kind"] == "projected_rule_file"
    assert second["label"] == "detection-only"
    assert second["provenance_class"] == "reported"
    assert second["author"] == "rule-projector"
    # The response round-trips through its own contract model and the evidence
    # check, and the wire body carries no prevention claim.
    validated = DetectionOnlyOutputsResponse.model_validate(body)
    assert validated.label == "detection-only"
    assert validated.provenance_class == "reported"
    assert not check_detection_only_evidence(body["outputs"])
    assert not find_prevention_claims(json.dumps(body))


def test_empty_outputs_still_returns_the_detection_only_envelope(client: TestClient) -> None:
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_detection_only_outputs", new=AsyncMock(return_value=[])),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["label"] == "detection-only"
    assert body["provenance_class"] == "reported"
    assert body["detection_only"] is True
    assert not body["outputs"]


def test_missing_or_out_of_scope_run_returns_404_and_never_lists_outputs(client: TestClient) -> None:
    list_mock = AsyncMock(return_value=[])
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.list_detection_only_outputs", new=list_mock),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Run not found"
    list_mock.assert_not_awaited()


def test_stored_prevention_claim_fails_the_response(client: TestClient) -> None:
    """The evidence check runs on the read path, so a claim-bearing row is never served."""
    rows = [_row(output={"message": "hook prevents secret commits"}, summary="The hook prevents secret commits.")]
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_detection_only_outputs", new=AsyncMock(return_value=rows)),
    ):
        resp = client.get(_PATH)

    assert resp.status_code == 500


def _get_with_rows(client: TestClient, rows: list[SimpleNamespace]) -> Any:
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=_make_run())),
        patch(f"{_MODULE}.list_detection_only_outputs", new=AsyncMock(return_value=rows)),
    ):
        return client.get(_PATH)


def test_author_metadata_with_prevention_word_is_served(client: TestClient) -> None:
    resp = _get_with_rows(client, [_row(author="security-bot")])

    assert resp.status_code == 200
    assert resp.json()["outputs"][0]["author"] == "security-bot"


def test_stored_invalid_label_alone_fails_the_response(client: TestClient) -> None:
    resp = _get_with_rows(client, [_row(label="prevention")])

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Detection-only output contract violated"


def test_stored_collapsed_provenance_class_alone_fails_the_response(client: TestClient) -> None:
    resp = _get_with_rows(client, [_row(provenance_class="observed")])

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Detection-only output contract violated"


def test_stored_false_detection_only_alone_fails_the_response(client: TestClient) -> None:
    resp = _get_with_rows(client, [_row(detection_only=False)])

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Detection-only output contract violated"


def test_permission_is_run_status_and_resolves_to_viewer() -> None:
    assert resolve_required("run.status") == "viewer"
