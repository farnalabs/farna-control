"""GET /api/v1/workspace-rules and run snapshot reads (RULES-01/02/03).

Covers the read-only compiled artefact and repository source, all four named
drift states, rejected edit attempts, reported provenance and detection-only
labels, and the historical read resolved from the frozen run snapshot.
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

from farna.adapters.rules_projection import compiled_artefact_to_dict
from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import resolve_required
from farna.composition_root import build_rules_projection_adapter
from farna.detection_only import DETECTION_ONLY_DISCLOSURE, DETECTION_ONLY_LABEL, find_prevention_claims
from farna.provenance_classes import ProvenanceClass
from farna.settings import Settings
from tests.unit.api.mock_session import configure_rls_preamble
from tests.unit.core.conformance_kit._rules_projection_conformance import clean_reference_source

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_MODULE = "farna.api.routes.workspace_rules"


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


def _build_client(role: str = "viewer") -> TestClient:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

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


def _compiled() -> tuple[dict[str, str], dict[str, Any]]:
    adapter = build_rules_projection_adapter()
    source = clean_reference_source()
    compiled = compiled_artefact_to_dict(adapter.compile_rules(source))
    return source, compiled


def _state(
    *,
    source_files: Any,
    compiled: Any,
    pinned_digest: str | None = None,
    compiled_artefact_digest: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        repository_url="https://github.com/farnalabs/farna-control",
        repository_ref="main",
        source_files=source_files,
        compiled_artefact=compiled,
        compiled_artefact_digest=compiled_artefact_digest,
        pinned_digest=pinned_digest,
        compiled_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )


def _get(client: TestClient, row: SimpleNamespace | None) -> Any:
    with patch(f"{_MODULE}.load_workspace_rules", new=AsyncMock(return_value=row)):
        return client.get("/api/v1/workspace-rules")


def test_get_workspace_rules_renders_read_only_artefact_and_repository_source(client: TestClient) -> None:
    source, compiled = _compiled()
    row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    resp = _get(client, row)

    assert resp.status_code == 200
    body = resp.json()
    assert body["label"] == DETECTION_ONLY_LABEL
    assert body["provenance_class"] == ProvenanceClass.REPORTED
    assert body["detection_only"] is True
    assert body["disclosure"] == DETECTION_ONLY_DISCLOSURE
    assert body["provenance"]["author"] == "python-workspace-rules"
    assert body["drift"]["state"] == "in_sync"
    assert body["drift"]["label"] == "In sync"
    assert body["repository_source"]["url"] == "https://github.com/farnalabs/farna-control"
    assert body["repository_source"]["ref"] == "main"
    assert sorted(item["path"] for item in body["repository_source"]["files"]) == sorted(source)
    artefact = body["compiled_artefact"]
    assert artefact["read_only"] is True
    assert artefact["digest"] == compiled["digest"]
    assert artefact["provenance_class"] == "reported"
    assert artefact["detection_only"] is True
    assert artefact["label"] == DETECTION_ONLY_LABEL
    assert artefact["documents"]
    assert body["projected_files"]
    assert body["detection_only_outputs"]
    assert not find_prevention_claims(json.dumps(body))


@pytest.mark.parametrize(
    ("case", "expected_state", "expected_label"),
    [
        ("in_sync", "in_sync", "In sync"),
        ("source_changed", "source_changed", "Source changed"),
        ("compiled_stale", "compiled_stale", "Compiled stale"),
        ("source_missing", "source_missing", "Source missing"),
    ],
)
def test_each_named_drift_state_is_reported(client: TestClient, case: str, expected_state: str, expected_label: str) -> None:
    source, compiled = _compiled()
    if case == "in_sync":
        row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    elif case == "source_changed":
        changed = dict(source)
        first_path = min(changed)
        changed[first_path] = changed[first_path] + "\nAdditional repository rule changed after compilation.\n"
        row = _state(source_files=changed, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    elif case == "compiled_stale":
        row = _state(
            source_files=source,
            compiled=compiled,
            pinned_digest="sha256:" + "0" * 64,
            compiled_artefact_digest=compiled["digest"],
        )
    else:
        row = _state(source_files={}, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])

    resp = _get(client, row)

    assert resp.status_code == 200
    drift = resp.json()["drift"]
    assert drift["state"] == expected_state
    assert drift["label"] == expected_label
    assert drift["detail"]


def test_missing_rule_state_reports_source_missing_and_no_artefact(client: TestClient) -> None:
    resp = _get(client, None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["drift"]["state"] == "source_missing"
    assert body["compiled_artefact"] is None
    assert body["repository_source"] is None
    assert not body["projected_files"]


def test_invalid_rule_source_reports_compiled_stale_without_leaking_credentials(client: TestClient) -> None:
    _source, compiled = _compiled()
    credential = "ghp_" + "A" * 36
    row = _state(
        source_files={".farna/resources/rules/bad.md": f"---\nkind: rule\nid: bad\napi_key: {credential}\n---\n\nBody.\n"},
        compiled=compiled,
        pinned_digest=compiled["digest"],
        compiled_artefact_digest=compiled["digest"],
    )
    resp = _get(client, row)

    assert resp.status_code == 200
    body = resp.json()
    assert body["drift"]["state"] == "compiled_stale"
    assert "RulesProjectionCredentialError" in body["drift"]["detail"]
    assert credential not in json.dumps(body)
    assert body["repository_source"]["files"] == []


def test_invalid_compiled_artefact_reports_compiled_stale_and_missing_artefact(client: TestClient) -> None:
    source, _ = _compiled()
    row = _state(source_files=source, compiled={"not": "a compiled artefact"}, pinned_digest=None, compiled_artefact_digest=None)
    resp = _get(client, row)

    assert resp.status_code == 200
    body = resp.json()
    assert body["drift"]["state"] == "compiled_stale"
    assert body["compiled_artefact"] is None
    assert not body["projected_files"]


def test_source_without_compiled_artefact_reports_the_stored_digest(client: TestClient) -> None:
    source, _ = _compiled()
    stored_digest = "sha256:" + "f" * 64
    row = _state(source_files=source, compiled=None, pinned_digest=None, compiled_artefact_digest=stored_digest)
    resp = _get(client, row)

    assert resp.status_code == 200
    body = resp.json()
    assert body["drift"]["state"] == "compiled_stale"
    assert body["drift"]["compiled_digest"] == stored_digest


def test_unsafe_compiled_target_path_is_not_projected(client: TestClient) -> None:
    source, compiled = _compiled()
    compiled["documents"][0]["target_path"] = "../escape.md"
    row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    resp = _get(client, row)

    assert resp.status_code == 200
    body = resp.json()
    assert body["compiled_artefact"] is not None
    assert not body["projected_files"]


def test_non_mapping_rule_state_reports_source_missing() -> None:
    from farna.composition_root.workspace_rules import build_workspace_rules_view

    view = build_workspace_rules_view(
        repository_url=None,
        repository_ref=None,
        source_files="not-a-mapping",
        compiled_artefact="not-a-mapping",
        compiled_artefact_digest=None,
        pinned_digest=None,
        compiled_at=None,
    )
    assert view["drift"]["state"] == "source_missing"
    assert view["repository_source"] is None
    assert view["compiled_artefact"] is None

    empty_source = build_workspace_rules_view(
        repository_url="https://github.com/farnalabs/farna-control",
        repository_ref=None,
        source_files={"only-non-string": 7},
        compiled_artefact=None,
        compiled_artefact_digest=None,
        pinned_digest=None,
        compiled_at=None,
    )
    assert empty_source["drift"]["state"] == "source_missing"
    assert empty_source["repository_source"]["files"] == []


def test_edit_attempts_to_the_compiled_artefact_are_rejected(client: TestClient) -> None:
    source, compiled = _compiled()
    row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    load_mock = AsyncMock(return_value=row)
    with patch(f"{_MODULE}.load_workspace_rules", new=load_mock):
        for method in (client.put, client.patch, client.delete, client.post):
            resp = method("/api/v1/workspace-rules")
            assert resp.status_code == 405, f"{method.__name__} edit attempt was not rejected"
    load_mock.assert_not_awaited()
    unchanged = _get(client, row).json()
    assert unchanged["compiled_artefact"]["digest"] == compiled["digest"]
    assert unchanged["compiled_artefact"]["read_only"] is True


def test_api_labels_projected_files_as_reported_detection_only(client: TestClient) -> None:
    source, compiled = _compiled()
    row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    body = _get(client, row).json()

    projected = body["projected_files"]
    assert projected
    assert all(file["provenance_class"] == "reported" for file in projected)
    assert all(file["detection_only"] is True for file in projected)
    assert all(file["label"] == DETECTION_ONLY_LABEL for file in projected)
    assert all(file["author"] == "python-workspace-rules" for file in projected)
    outputs = body["detection_only_outputs"]
    assert all(output["provenance_class"] == "reported" for output in outputs)
    assert all(output["detection_only"] is True for output in outputs)
    assert all(output["label"] == DETECTION_ONLY_LABEL for output in outputs)
    assert all(output["author"] == "python-workspace-rules" for output in outputs)


def test_prevention_claim_in_projected_output_fails_the_response(client: TestClient) -> None:
    source, compiled = _compiled()
    row = _state(source_files=source, compiled=compiled, pinned_digest=compiled["digest"], compiled_artefact_digest=compiled["digest"])
    bad_outputs = [
        {
            "source_kind": "projected_rule_file",
            "source_name": "projected-rule:abc",
            "output": {"message": "the projected rule prevents secret commits"},
            "summary": "Reported output.",
            "author": "python-workspace-rules",
            "provenance_class": "reported",
            "detection_only": True,
            "label": DETECTION_ONLY_LABEL,
        }
    ]
    with (
        patch(f"{_MODULE}.load_workspace_rules", new=AsyncMock(return_value=row)),
        patch(f"{_MODULE}.build_workspace_rules_view", return_value={**_view_from_row(row), "detection_only_outputs": bad_outputs}),
    ):
        resp = client.get("/api/v1/workspace-rules")

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Detection-only output contract violated"


def _view_from_row(row: SimpleNamespace) -> dict[str, Any]:
    from farna.composition_root.workspace_rules import build_workspace_rules_view

    return build_workspace_rules_view(
        repository_url=row.repository_url,
        repository_ref=row.repository_ref,
        source_files=row.source_files,
        compiled_artefact=row.compiled_artefact,
        compiled_artefact_digest=row.compiled_artefact_digest,
        pinned_digest=row.pinned_digest,
        compiled_at=row.compiled_at,
    )


def test_run_workspace_rules_resolves_digest_from_snapshot_after_live_change(client: TestClient) -> None:
    frozen_digest = "sha256:" + "a" * 64
    snapshot = SimpleNamespace(slot="rules_projection", binding_config={"compiled_artefact_digest": frozen_digest})
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=SimpleNamespace(id=_RUN_ID))),
        patch(f"{_MODULE}.load_run_binding_snapshot_in_session", new=AsyncMock(return_value=(snapshot,))),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/workspace-rules")

    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == str(_RUN_ID)
    assert body["compiled_artefact_digest"] == frozen_digest
    assert body["resolved_from"] == "run_snapshot"
    assert body["snapshot_available"] is True
    assert body["digest_provenance"] == "derived"
    assert body["provenance_class"] == "reported"
    assert body["detection_only"] is True
    assert body["label"] == DETECTION_ONLY_LABEL
    assert body["disclosure"] == DETECTION_ONLY_DISCLOSURE


def test_run_workspace_rules_skips_other_slots_and_handles_missing_digest(client: TestClient) -> None:
    other_slot = SimpleNamespace(slot="model_endpoint", binding_config={"compiled_artefact_digest": "ignored"})
    rules_slot = SimpleNamespace(slot="rules_projection", binding_config={})
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=SimpleNamespace(id=_RUN_ID))),
        patch(f"{_MODULE}.load_run_binding_snapshot_in_session", new=AsyncMock(return_value=(other_slot, rules_slot))),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/workspace-rules")

    assert resp.status_code == 200
    body = resp.json()
    assert body["compiled_artefact_digest"] is None
    assert body["digest_provenance"] == "unavailable"


def test_run_workspace_rules_empty_snapshot_set_reports_no_digest(client: TestClient) -> None:
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=SimpleNamespace(id=_RUN_ID))),
        patch(f"{_MODULE}.load_run_binding_snapshot_in_session", new=AsyncMock(return_value=())),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/workspace-rules")

    assert resp.status_code == 200
    body = resp.json()
    assert body["snapshot_available"] is True
    assert body["compiled_artefact_digest"] is None
    assert body["digest_provenance"] == "unavailable"


def test_run_workspace_rules_missing_snapshot_never_falls_back_to_live_state(client: TestClient) -> None:
    with (
        patch(f"{_MODULE}.load_run_in_scope", new=AsyncMock(return_value=SimpleNamespace(id=_RUN_ID))),
        patch(f"{_MODULE}.load_run_binding_snapshot_in_session", new=AsyncMock(return_value=None)),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/workspace-rules")

    assert resp.status_code == 200
    body = resp.json()
    assert body["compiled_artefact_digest"] is None
    assert body["snapshot_available"] is False
    assert body["digest_provenance"] == "unavailable"


def test_run_workspace_rules_missing_or_out_of_scope_run_returns_404(client: TestClient) -> None:
    loader = AsyncMock(return_value=None)
    with patch(f"{_MODULE}.load_run_in_scope", new=loader):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/workspace-rules")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Run not found"
    loader.assert_awaited_once()


def test_workspace_rules_read_permission_resolves_to_viewer() -> None:
    assert resolve_required("workspace_rules.read") == "viewer"
