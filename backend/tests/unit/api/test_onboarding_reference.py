from __future__ import annotations

import threading
import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import farna.core.first_run.reference_stack_wizard as reference_stack
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import onboarding_reference
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import PIPELINE_CREATE_PERMISSION
from farna.core.audit_coverage import audit_session
from farna.core.capability_manifest import ProvenanceRecord
from farna.core.capability_manifest.errors import CollapsedProvenanceError
from farna.core.first_run.readiness import RunnerReadiness
from farna.core.first_run.reference_stack_wizard import (
    METHOD_DELIVERY_STATUS,
    STEP_COMPONENTS,
    STEP_CONNECTIONS,
    STEP_EXECUTION_ENVIRONMENT,
    STEP_MODEL_ROUTING,
    STEP_WORKSPACE_RULES,
    ConnectionsFacts,
    ExecutionEnvironmentFacts,
    ModelRoutingFacts,
    ReferenceStackPolicyDecision,
    ReferenceStackPreflight,
    ReferenceStackReceipt,
    ReferenceStackRunRefusedError,
    ReferenceStackRunRequirements,
    ReferenceStackSnapshotIdentity,
    ResolvedConnector,
    WorkspaceRulesFacts,
    build_receipt_provenance,
    build_reference_stack_preflight,
    check_reference_stack_run_requirements,
)
from farna.settings import Settings, get_settings
from farna.version_manifest import load_manifest
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_GET_PATH = "/api/v1/onboarding/reference-stack"
_RUN_PATH = "/api/v1/onboarding/reference-stack/run"
_REPOSITORY_PATH = str(Path(__file__).resolve().parents[2] / "fixtures" / "python_uv_pytest_repository")


def _run_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ticket_ref": "FAR-3388",
        "repository": "acme/repo",
        "base_branch": "main",
        "repository_path": _REPOSITORY_PATH,
    }
    body.update(overrides)
    return body


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _principal(role: str) -> TenantPrincipal:
    return TenantPrincipal(username="tester", organisation_id=_ORG_ID, account_id=_USER_ID, org_role=role)


def _ready_runner() -> RunnerReadiness:
    return RunnerReadiness(state="ready", runner="Bundled Runner (Docker)", reason=None, fix=None)


def _not_ready_runner() -> RunnerReadiness:
    return RunnerReadiness(state="not_ready", runner=None, reason="No runner profile exists.", fix="Create a profile on the Runners page.")


def _unknown_runner() -> RunnerReadiness:
    return RunnerReadiness(state="unknown", runner="bundled-runner", reason="probe stale", fix="Wait for the next probe.")


def _ready_facts() -> dict[str, Any]:
    return {
        "connections": ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=("github",)),
        "model_routing": ModelRoutingFacts(active_backends=("Primary",), inactive_backends=()),
        "workspace_rules": WorkspaceRulesFacts(
            source_file_count=2,
            drift_state="in_sync",
            drift_detail="digests match",
            compiled_digest="sha256:" + "b" * 64,
            author="python-workspace-rules",
        ),
        "execution_environment": ExecutionEnvironmentFacts(profile_name="Bundled Runner (Docker)", readiness=_ready_runner()),
    }


def _step(preflight: ReferenceStackPreflight, key: str) -> Any:
    return next(step for step in preflight.steps if step.key == key)


def test_preflight_ready_facts_produce_five_ready_steps_and_allow_the_run() -> None:
    preflight = build_reference_stack_preflight(**_ready_facts())
    assert [step.key for step in preflight.steps] == [
        STEP_CONNECTIONS,
        STEP_MODEL_ROUTING,
        STEP_WORKSPACE_RULES,
        STEP_EXECUTION_ENVIRONMENT,
        STEP_COMPONENTS,
    ]
    assert [step.label for step in preflight.steps] == [
        "Connections",
        "Model routing",
        "Workspace rules",
        "Execution environment",
        "Components",
    ]
    assert preflight.stack_tuple == "python-uv-pytest"
    assert preflight.stack_status == "not_yet_supported"
    assert preflight.ready_to_run is True
    for key in (STEP_CONNECTIONS, STEP_MODEL_ROUTING, STEP_WORKSPACE_RULES, STEP_EXECUTION_ENVIRONMENT):
        step = _step(preflight, key)
        assert step.state == "ready"
        assert step.remedy is None
        assert step.summary
        assert step.provenance


def test_needs_setup_facts_name_a_remedy_for_every_incomplete_step() -> None:
    preflight = build_reference_stack_preflight(
        connections=ConnectionsFacts(tracker_connectors=(), source_host_connectors=()),
        model_routing=ModelRoutingFacts(active_backends=(), inactive_backends=()),
        workspace_rules=WorkspaceRulesFacts(
            source_file_count=0,
            drift_state="source_missing",
            drift_detail=None,
            compiled_digest=None,
            author="python-workspace-rules",
        ),
        execution_environment=ExecutionEnvironmentFacts(profile_name=None, readiness=_not_ready_runner()),
    )
    assert preflight.ready_to_run is False
    for key in (STEP_CONNECTIONS, STEP_MODEL_ROUTING, STEP_WORKSPACE_RULES, STEP_EXECUTION_ENVIRONMENT, STEP_COMPONENTS):
        step = _step(preflight, key)
        assert step.state == "needs_setup"
        assert step.remedy
        assert step.summary
    connections_provenance = {record.field: record for record in _step(preflight, STEP_CONNECTIONS).provenance}
    assert connections_provenance["connections.tracker_configured"].provenance_class == "unavailable"
    assert connections_provenance["connections.tracker_configured"].reason
    assert connections_provenance["connections.state"].provenance_class == "derived"
    assert connections_provenance["connections.state"].method == "first_run.reference_stack.connections_state"
    workspace_provenance = {record.field: record for record in _step(preflight, STEP_WORKSPACE_RULES).provenance}
    assert workspace_provenance["workspace_rules.compiled_artefact_digest"].provenance_class == "unavailable"
    assert workspace_provenance["workspace_rules.compiled_artefact_digest"].reason
    components_provenance = {record.field: record for record in _step(preflight, STEP_COMPONENTS).provenance}
    assert components_provenance["components.stack_tuple_status"].provenance_class == "reported"
    assert components_provenance["components.stack_tuple_status"].author == "version-manifest"
    assert components_provenance["components.farna_router_digest"].provenance_class == "unavailable"
    assert components_provenance["components.farna_router_digest"].reason


def test_partial_connections_and_inactive_model_backend_stay_actionable() -> None:
    preflight = build_reference_stack_preflight(
        connections=ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=()),
        model_routing=ModelRoutingFacts(active_backends=(), inactive_backends=("Paused",)),
        workspace_rules=WorkspaceRulesFacts(
            source_file_count=1,
            drift_state="source_changed",
            drift_detail="source digest changed",
            compiled_digest="sha256:" + "c" * 64,
            author="python-workspace-rules",
        ),
        execution_environment=ExecutionEnvironmentFacts(profile_name="Profile", readiness=_unknown_runner()),
    )
    connections = _step(preflight, STEP_CONNECTIONS)
    assert connections.state == "needs_setup"
    assert connections.remedy is not None
    assert "source host" in connections.remedy.lower()
    model = _step(preflight, STEP_MODEL_ROUTING)
    assert model.state == "needs_setup"
    assert "activate" in (model.remedy or "").lower()
    workspace = _step(preflight, STEP_WORKSPACE_RULES)
    assert workspace.state == "needs_setup"
    assert workspace.remedy is not None
    assert "recompile" in workspace.remedy.lower()
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state == "unavailable"
    assert environment.remedy == "Wait for the next probe."


@pytest.mark.parametrize(
    ("connections", "expected_summary", "expected_remedy"),
    [
        (
            ConnectionsFacts(tracker_connectors=(), source_host_connectors=("github",), tracker_team_private=True),
            "the only active ticket tracker connection is team-private",
            "add an organisation-wide ticket tracker connection",
        ),
        (
            ConnectionsFacts(tracker_connectors=(), source_host_connectors=("github",), tracker_capability_missing=True),
            "the connected ticket tracker does not provide the required capabilities",
            "reconnect a supported ticket tracker",
        ),
        (
            ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=(), source_host_team_private=True),
            "the only active source host connection is team-private",
            "add an organisation-wide source host connection",
        ),
        (
            ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=(), source_host_capability_missing=True),
            "the connected source host does not provide the required capabilities",
            "reconnect a supported source host",
        ),
        (
            ConnectionsFacts(tracker_connectors=(), source_host_connectors=(), tracker_team_private=True, source_host_capability_missing=True),
            "Neither a ticket tracker nor a source host is usable yet",
            "add an organisation-wide ticket tracker connection and reconnect a supported source host",
        ),
        (
            ConnectionsFacts(tracker_connectors=(), source_host_connectors=(), tracker_capability_missing=True, source_host_team_private=True),
            "the connected ticket tracker does not provide the required capabilities",
            "reconnect a supported ticket tracker and add an organisation-wide source host connection",
        ),
    ],
)
def test_connections_step_distinguishes_team_private_and_capability_missing(
    connections: ConnectionsFacts,
    expected_summary: str,
    expected_remedy: str,
) -> None:
    preflight = build_reference_stack_preflight(
        connections=connections,
        model_routing=_ready_facts()["model_routing"],
        workspace_rules=_ready_facts()["workspace_rules"],
        execution_environment=_ready_facts()["execution_environment"],
    )
    step = _step(preflight, STEP_CONNECTIONS)
    assert step.state == "needs_setup"
    assert expected_summary in step.summary
    assert expected_remedy in (step.remedy or "")
    unavailable = [record for record in step.provenance if record.provenance_class == "unavailable"]
    assert unavailable
    assert any("team-private" in (record.reason or "") or "does not provide the required capabilities" in (record.reason or "") for record in unavailable)
    assert preflight.ready_to_run is False


def test_source_host_only_connection_and_unknown_connector_label_are_handled() -> None:
    preflight = build_reference_stack_preflight(
        connections=ConnectionsFacts(tracker_connectors=(), source_host_connectors=("custom-host",)),
        model_routing=ModelRoutingFacts(active_backends=("Only",), inactive_backends=()),
        workspace_rules=WorkspaceRulesFacts(
            source_file_count=1,
            drift_state=None,
            drift_detail=None,
            compiled_digest="sha256:" + "d" * 64,
            author="python-workspace-rules",
        ),
        execution_environment=ExecutionEnvironmentFacts(profile_name="Profile", readiness=_ready_runner()),
    )
    connections = _step(preflight, STEP_CONNECTIONS)
    assert connections.state == "needs_setup"
    assert "custom-host" in connections.summary
    assert "ticket tracker" in (connections.remedy or "").lower()
    workspace = _step(preflight, STEP_WORKSPACE_RULES)
    assert workspace.state == "needs_setup"
    assert workspace.remedy is not None
    assert "recompile" in workspace.remedy.lower()


def test_execution_environment_not_ready_state_keeps_reason_and_fix() -> None:
    preflight = build_reference_stack_preflight(
        connections=_ready_facts()["connections"],
        model_routing=_ready_facts()["model_routing"],
        workspace_rules=_ready_facts()["workspace_rules"],
        execution_environment=ExecutionEnvironmentFacts(profile_name="Profile", readiness=_not_ready_runner()),
    )
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state == "needs_setup"
    assert "No runner profile exists." in environment.summary
    assert environment.remedy == "Create a profile on the Runners page."


def test_execution_environment_without_profile_is_needs_setup_and_blocks_run() -> None:
    preflight = build_reference_stack_preflight(
        connections=_ready_facts()["connections"],
        model_routing=_ready_facts()["model_routing"],
        workspace_rules=_ready_facts()["workspace_rules"],
        execution_environment=ExecutionEnvironmentFacts(profile_name=None, readiness=_ready_runner()),
    )
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state == "needs_setup"
    assert preflight.ready_to_run is False


def test_all_present_manifest_marks_components_ready() -> None:
    manifest = load_manifest()
    present_components = tuple(component.model_copy(update={"status": "present", "version": component.version or "1.0.0"}) for component in manifest.components)
    present_router = manifest.farna_router.model_copy(update={"status": "present", "digest": "sha256:" + "e" * 64, "version": "1.0.0"})
    updated_manifest = manifest.model_copy(update={"components": present_components, "farna_router": present_router})
    preflight = build_reference_stack_preflight(**_ready_facts(), manifest=updated_manifest)
    components = _step(preflight, STEP_COMPONENTS)
    assert components.state == "ready"
    assert components.remedy is None


def test_receipt_provenance_carries_all_four_classes_with_qualifiers() -> None:
    snapshot_identity = ReferenceStackSnapshotIdentity(
        run_id="run-1",
        minted_at="2026-12-28T10:00:00+00:00",
        snapshot_digest="sha256:" + "f" * 64,
    )
    decisions = [
        ReferenceStackPolicyDecision(
            decision_id="decision-1",
            action="source_host.branch.create",
            outcome="allow",
            reason="matched_policy_rule:allow-source-host-branch-create",
            policy_bundle_id="farna-control-ticket-to-pr-writes",
            policy_bundle_version="2026.12.1",
            policy_bundle_digest="sha256:" + "a" * 64,
        ),
    ]
    records = build_receipt_provenance(
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
        ticket_ref="FAR-3388",
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        outcome="created",
        outcome_method="ticket_to_pr.dedupe_lookup",
        branch_name="farna/ticket/far-3388",
        pull_request_url="https://github.com/acme/repo/pull/17",
        ticket_title="Governed ticket-to-PR integration proof",
        tracker_author="linear",
        snapshot_identity=snapshot_identity,
        policy_decisions=decisions,
    )
    by_field = {record.field: record for record in records}
    assert by_field["run_id"].provenance_class == "observed"
    assert by_field["repository"].provenance_class == "observed"
    assert by_field["repository"].value == "acme/repo"
    assert by_field["stack_tuple"].provenance_class == "reported"
    assert by_field["stack_tuple"].author == "version-manifest"
    assert by_field["stack_tuple"].value == "python-uv-pytest"
    assert by_field["outcome"].provenance_class == "derived"
    assert by_field["outcome"].method == "ticket_to_pr.dedupe_lookup"
    assert by_field["snapshot_identity.snapshot_digest"].provenance_class == "derived"
    assert by_field["snapshot_identity.snapshot_digest"].method == "snapshot.canonical_digest"
    assert by_field["ticket_title"].provenance_class == "reported"
    assert by_field["ticket_title"].author == "linear"
    assert by_field["model_served_identity"].provenance_class == "unavailable"
    assert by_field["model_served_identity"].reason
    assert {record.provenance_class for record in records} == {"observed", "derived", "reported", "unavailable"}
    reparsed = [ProvenanceRecord.model_validate(record.model_dump(exclude_none=True)) for record in records]
    assert [record.field for record in reparsed] == [record.field for record in records]


def test_receipt_provenance_degrades_missing_facts_to_unavailable() -> None:
    snapshot_identity = ReferenceStackSnapshotIdentity(run_id=None, minted_at=None, snapshot_digest="sha256:" + "f" * 64)
    records = build_receipt_provenance(
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000011"),
        ticket_ref="FAR-3388",
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        outcome="created",
        outcome_method="ticket_to_pr.dedupe_lookup",
        branch_name="farna/ticket/far-3388",
        pull_request_url=None,
        ticket_title=None,
        tracker_author="linear",
        snapshot_identity=snapshot_identity,
        policy_decisions=[],
    )
    by_field = {record.field: record for record in records}
    for field in ("pull_request_url", "ticket_title", "snapshot_identity.run_id", "snapshot_identity.minted_at", "policy_decisions"):
        assert by_field[field].provenance_class == "unavailable"
        assert by_field[field].reason
    assert by_field["pull_request_url"].value is None


def test_receipt_provenance_rejects_collapsed_or_incomplete_records() -> None:
    collapsed_derived = {"field": "outcome", "provenance_class": "derived", "value": "created"}
    collapsed_reported = {"field": "ticket_title", "provenance_class": "reported", "value": "Title"}
    collapsed_unavailable = {"field": "pull_request_url", "provenance_class": "unavailable"}
    with pytest.raises(CollapsedProvenanceError):
        ProvenanceRecord.model_validate(collapsed_derived)
    with pytest.raises(CollapsedProvenanceError):
        ProvenanceRecord.model_validate(collapsed_reported)
    with pytest.raises(CollapsedProvenanceError):
        ProvenanceRecord.model_validate(collapsed_unavailable)


def _connector(kind: str = "linear") -> ResolvedConnector:
    return ResolvedConnector(
        instance_id=uuid.uuid4(),
        connector_type_id=kind,
        allowed_operations=("read", "write"),
        visibility="org",
    )


def _ready_requirements(**overrides: Any) -> ReferenceStackRunRequirements:
    values: dict[str, Any] = {
        "tracker": _connector("linear"),
        "source_host": _connector("github"),
        "environment_profile_id": uuid.uuid4(),
        "active_model_backends": ("Primary",),
        "environment_ready": True,
    }
    values.update(overrides)
    return ReferenceStackRunRequirements(**values)


def test_check_requirements_names_missing_connections_and_environment_profile() -> None:
    connector = _connector()
    with pytest.raises(ReferenceStackRunRefusedError) as no_tracker:
        check_reference_stack_run_requirements(_ready_requirements(tracker=None, source_host=connector))
    assert no_tracker.value.code == "first_run.reference_stack.tracker_connection_missing"
    assert no_tracker.value.remedy
    with pytest.raises(ReferenceStackRunRefusedError) as no_source_host:
        check_reference_stack_run_requirements(_ready_requirements(tracker=connector, source_host=None))
    assert no_source_host.value.code == "first_run.reference_stack.source_host_connection_missing"
    with pytest.raises(ReferenceStackRunRefusedError) as no_profile:
        check_reference_stack_run_requirements(_ready_requirements(tracker=connector, source_host=connector, environment_profile_id=None))
    assert no_profile.value.code == "first_run.reference_stack.execution_environment_missing"
    profile_id = uuid.uuid4()
    tracker, source_host, resolved_profile_id = check_reference_stack_run_requirements(
        _ready_requirements(tracker=connector, source_host=connector, environment_profile_id=profile_id),
    )
    assert tracker is connector
    assert source_host is connector
    assert resolved_profile_id == profile_id


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"tracker": None, "tracker_team_private": True}, "first_run.reference_stack.tracker_connection_team_private"),
        ({"tracker": None, "tracker_capability_missing": True}, "first_run.reference_stack.connection_capability_missing"),
        ({"source_host": None, "source_host_team_private": True}, "first_run.reference_stack.source_host_connection_team_private"),
        ({"source_host": None, "source_host_capability_missing": True}, "first_run.reference_stack.connection_capability_missing"),
        ({"active_model_backends": ()}, "first_run.reference_stack.model_routing_missing"),
        ({"environment_profile_id": None, "environment_profile_team_private": True}, "first_run.reference_stack.execution_environment_team_private"),
        ({"environment_ready": False}, "first_run.reference_stack.execution_environment_not_ready"),
        (
            {
                "environment_ready": False,
                "environment_not_ready_reason": "Docker Engine is not running.",
                "environment_not_ready_remedy": "Start Docker Engine and run the wizard again.",
            },
            "first_run.reference_stack.execution_environment_not_ready",
        ),
    ],
    ids=[
        "tracker-team-private",
        "tracker-capability-missing",
        "source-host-team-private",
        "source-host-capability-missing",
        "model-routing-missing",
        "environment-profile-team-private",
        "environment-not-ready-no-reason",
        "environment-not-ready-with-reason",
    ],
)
def test_check_requirements_names_every_refusal_branch(overrides: dict[str, Any], expected_code: str) -> None:
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        check_reference_stack_run_requirements(_ready_requirements(**overrides))
    assert excinfo.value.code == expected_code
    assert excinfo.value.message
    assert excinfo.value.remedy


def _receipt() -> ReferenceStackReceipt:
    identity = ReferenceStackSnapshotIdentity(
        run_id="00000000-0000-0000-0000-000000000020",
        minted_at="2026-12-28T10:00:00+00:00",
        snapshot_digest="sha256:" + "f" * 64,
    )
    decision = ReferenceStackPolicyDecision(
        decision_id="00000000-0000-0000-0000-000000000021",
        action="source_host.branch.create",
        outcome="allow",
        reason="matched_policy_rule:allow-source-host-branch-create",
        policy_bundle_id="farna-control-ticket-to-pr-writes",
        policy_bundle_version="2026.12.1",
        policy_bundle_digest="sha256:" + "a" * 64,
    )
    records = build_receipt_provenance(
        run_id=uuid.UUID(identity.run_id or "00000000-0000-0000-0000-000000000020"),
        ticket_ref="FAR-3388",
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        outcome="created",
        outcome_method="ticket_to_pr.dedupe_lookup",
        branch_name="farna/ticket/far-3388",
        pull_request_url="https://github.com/acme/repo/pull/17",
        ticket_title="Governed ticket-to-PR integration proof",
        tracker_author="linear",
        snapshot_identity=identity,
        policy_decisions=[decision],
    )
    return ReferenceStackReceipt(
        outcome="created",
        ticket_ref="FAR-3388",
        repository="acme/repo",
        stack_tuple="python-uv-pytest",
        snapshot_identity=identity,
        policy_decisions=[decision],
        per_field_provenance=records,
    )


def _preflight() -> ReferenceStackPreflight:
    return build_reference_stack_preflight(**_ready_facts())


@contextmanager
def _client(principal: TenantPrincipal, *, role: str = "admin") -> Generator[TestClient, None, None]:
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

    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[audit_session] = override_audit_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        with patch.object(onboarding_reference, "docker_engine_configured", return_value=False):
            yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_route_preflight_returns_the_five_step_contract() -> None:
    with (
        patch.object(onboarding_reference, "load_reference_stack_preflight", AsyncMock(return_value=_preflight())),
        _client(_principal("admin")) as client,
    ):
        response = client.get(_GET_PATH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stack_tuple"] == "python-uv-pytest"
    assert body["ready_to_run"] is True
    assert [step["key"] for step in body["steps"]] == [
        STEP_CONNECTIONS,
        STEP_MODEL_ROUTING,
        STEP_WORKSPACE_RULES,
        STEP_EXECUTION_ENVIRONMENT,
        STEP_COMPONENTS,
    ]
    for step in body["steps"]:
        assert step["label"]
        assert step["state"] in {"ready", "needs_setup", "unavailable"}
        assert step["summary"]
        assert "remedy" in step
        assert step["provenance"]
    derived = body["steps"][0]["provenance"][-1]
    assert derived["provenance_class"] == "derived"
    assert derived["method"] == "first_run.reference_stack.connections_state"


def test_route_preflight_requires_authentication() -> None:
    app.dependency_overrides[get_settings] = _settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        response = TestClient(app).get(_GET_PATH)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 401


def _requirements(profile_id: uuid.UUID | None = None) -> ReferenceStackRunRequirements:
    connector_kwargs = {
        "allowed_operations": ("read", "write"),
        "visibility": "org",
        "instance_id": uuid.UUID("00000000-0000-0000-0000-000000000030"),
    }
    return ReferenceStackRunRequirements(
        tracker=ResolvedConnector(connector_type_id="linear", **connector_kwargs),
        source_host=ResolvedConnector(connector_type_id="github", **connector_kwargs),
        environment_profile_id=profile_id or uuid.UUID("00000000-0000-0000-0000-000000000031"),
        active_model_backends=("Primary",),
        environment_ready=True,
    )


def _ports_context() -> Any:
    @asynccontextmanager
    async def _cm(**_kwargs: Any) -> AsyncGenerator[tuple[Any, Any], None]:
        yield object(), object()

    return _cm


def test_route_run_round_trips_the_receipt_contract() -> None:
    requirements = _requirements()
    receipt = _receipt()
    execute = AsyncMock(return_value=receipt)
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", AsyncMock(return_value=requirements)),
        patch.object(onboarding_reference, "resolve_ticket_to_pr_ports", _ports_context()),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(
            _RUN_PATH,
            json=_run_body(),
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == "created"
    assert body["snapshot_identity"]["snapshot_digest"] == "sha256:" + "f" * 64
    assert body["snapshot_identity"]["run_id"] == "00000000-0000-0000-0000-000000000020"
    assert body["policy_decisions"][0]["action"] == "source_host.branch.create"
    assert body["policy_decisions"][0]["policy_bundle_version"] == "2026.12.1"
    classes = {record["provenance_class"] for record in body["per_field_provenance"]}
    assert classes == {"observed", "derived", "reported", "unavailable"}
    assert execute.await_count == 1
    await_kwargs = execute.await_args.kwargs
    assert await_kwargs["ticket_ref"] == "FAR-3388"
    assert await_kwargs["ticket_kind"] == "linear"
    assert await_kwargs["tracker_author"] == "linear"
    assert await_kwargs["repository"] == "acme/repo"
    assert await_kwargs["base_branch"] == "main"


def test_route_run_refuses_a_missing_connection_with_a_named_error_and_remedy() -> None:
    requirements = ReferenceStackRunRequirements(tracker=None, source_host=None, environment_profile_id=None)
    execute = AsyncMock()
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", AsyncMock(return_value=requirements)),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(
            _RUN_PATH,
            json=_run_body(),
        )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "first_run.reference_stack.tracker_connection_missing"
    assert body["detail"] == "No active ticket tracker connection is configured."
    assert "Open Connections" in body["remedy"]
    assert execute.await_count == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"ticket_ref": "", "repository": ""},
        {"ticket_ref": "   ", "repository": "acme/repo"},
        {"ticket_ref": "FAR-3388", "repository": "   "},
        {"ticket_ref": "FAR-3388", "repository": "acme/repo", "base_branch": "   "},
        {"ticket_ref": "FAR-3388", "repository": "acme repo"},
        {"ticket_ref": "FAR-3388", "repository": "acme/repo", "base_branch": "ma in"},
        {"ticket_ref": "a/../b", "repository": "acme/repo"},
        {"ticket_ref": "FAR-3388", "repository": "acme/repo", "repository_path": "   "},
    ],
    ids=[
        "blank-ticket-and-repository",
        "blank-ticket",
        "blank-repository",
        "blank-base-branch",
        "repository-with-whitespace",
        "base-branch-with-whitespace",
        "ticket-path-traversal",
        "blank-repository-path",
    ],
)
def test_route_run_validates_the_request_body(payload: dict[str, str]) -> None:
    body = _run_body()
    body.update(payload)
    with _client(_principal("admin")) as client:
        response = client.post(_RUN_PATH, json=body)
    assert response.status_code == 422


def test_route_run_requires_a_repository_path() -> None:
    body = _run_body()
    del body["repository_path"]
    with _client(_principal("admin")) as client:
        response = client.post(_RUN_PATH, json=body)
    assert response.status_code == 422


def test_route_run_refuses_a_declined_repository_probe_before_resolving_or_creating_a_run(tmp_path: Any) -> None:
    (tmp_path / "README.md").write_text("# unsupported repository", encoding="utf-8")
    resolve = AsyncMock()
    execute = AsyncMock()
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", resolve),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(_RUN_PATH, json=_run_body(repository_path=str(tmp_path)))
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "first_run.reference_stack.repository_probe_declined"
    assert "pyproject.toml" in body["detail"]
    assert "Python with uv and pytest" in body["remedy"]
    assert resolve.await_count == 0
    assert execute.await_count == 0


@pytest.mark.asyncio
async def test_route_run_offloads_the_repository_probe_off_the_event_loop(tmp_path: Any) -> None:
    """The sync repository probe must run in a worker thread, not the event loop."""
    probe_threads: list[int] = []

    def _decline_probe(*_args: Any, **_kwargs: Any) -> Any:
        probe_threads.append(threading.get_ident())
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.repository_probe_declined",
            message="The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.",
            remedy="Point the wizard at a repository that matches the Python with uv and pytest stack, then run the wizard again.",
        )

    loop_thread = threading.get_ident()
    with (
        patch.object(onboarding_reference, "docker_engine_configured", return_value=False),
        patch.object(onboarding_reference, "require_reference_stack_repository_probe", side_effect=_decline_probe),
        pytest.raises(HTTPException) as excinfo,
    ):
        await onboarding_reference.run_reference_stack_endpoint(
            request=onboarding_reference.ReferenceStackRunRequest(
                ticket_ref="FAR-3388",
                repository="acme/repo",
                base_branch="main",
                repository_path=str(tmp_path),
            ),
            session=AsyncMock(),
            engine=MagicMock(),
            settings=_settings(),
            principal=_principal("admin"),
        )

    assert excinfo.value.status_code == 409
    assert probe_threads, "the repository probe never ran"
    assert probe_threads[0] != loop_thread, "the repository probe ran on the event-loop thread instead of asyncio.to_thread"


def test_route_run_refuses_a_viewer() -> None:
    with _client(_principal("viewer")) as client:
        response = client.post(_RUN_PATH, json=_run_body())
    assert response.status_code == 403


def test_route_run_maps_an_invalid_input_refusal_to_422() -> None:
    requirements = _requirements()
    execute = AsyncMock(
        side_effect=ReferenceStackRunRefusedError(
            code="first_run.reference_stack.invalid_input",
            message="The ticket reference cannot be used for a governed run.",
            remedy="Enter a ticket reference such as FAR-123, then run the wizard again.",
        )
    )
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", AsyncMock(return_value=requirements)),
        patch.object(onboarding_reference, "resolve_ticket_to_pr_ports", _ports_context()),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(_RUN_PATH, json=_run_body())
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "first_run.reference_stack.invalid_input"


def test_build_tracker_and_source_host_ports_cover_supported_and_unsupported_types() -> None:
    class _Row:
        def __init__(self, connector_type_id: str) -> None:
            self.connector_type_id = connector_type_id
            self.allowed_operations = ["read", "write"]
            self.visibility = "org"

    for connector_type in ("linear", "jira"):
        port = onboarding_reference._build_tracker_port(_Row(connector_type), object())
        assert port is not None
    with pytest.raises(ReferenceStackRunRefusedError) as unsupported_tracker:
        onboarding_reference._build_tracker_port(_Row("not-a-tracker"), object())
    assert unsupported_tracker.value.code == "first_run.reference_stack.tracker_connection_unsupported"
    for connector_type in ("github", "gitlab"):
        port = onboarding_reference._build_source_host_port(_Row(connector_type), object())
        assert port is not None
    with pytest.raises(ReferenceStackRunRefusedError) as unsupported_source_host:
        onboarding_reference._build_source_host_port(_Row("not-a-host"), object())
    assert unsupported_source_host.value.code == "first_run.reference_stack.source_host_connection_unsupported"


class _FakeSession:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _statement: object) -> Any:
        result = MagicMock()
        result.scalars.return_value.all.return_value = list(self._rows)
        return result


class _FakeHub:
    def __init__(self, *, skipped: dict[Any, str] | None = None) -> None:
        self.skipped = skipped or {}
        self._connector = object()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def initialise(self, _rows: list[Any]) -> None:
        return None

    def get(self, _row_id: Any) -> Any:
        return self._connector


class _FakeRow:
    def __init__(self, connector_type_id: str, *, visibility: str = "org", owner_team_id: uuid.UUID | None = None) -> None:
        self.id = uuid.uuid4()
        self.connector_type_id = connector_type_id
        self.allowed_operations = ["read", "write"]
        self.visibility = visibility
        self.owner_team_id = owner_team_id


def _hub_result(hub: _FakeHub) -> AsyncMock:
    return AsyncMock(return_value=(hub, hub.skipped))


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_fails_closed_when_a_connection_is_missing() -> None:
    with patch.object(onboarding_reference, "load_active_connector_rows", AsyncMock(return_value=[])), pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        async with onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=uuid.uuid4(),
            source_host_connector_id=uuid.uuid4(),
        ):
            pass
    assert excinfo.value.code == "first_run.reference_stack.connection_missing"


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_fails_closed_when_credentials_cannot_open() -> None:
    tracker_row = _FakeRow("linear")
    source_host_row = _FakeRow("github")
    hub = _FakeHub(skipped={tracker_row.id: "invalid credentials"})
    with (
        patch.object(onboarding_reference, "load_active_connector_rows", AsyncMock(return_value=[tracker_row, source_host_row])),
        patch.object(onboarding_reference, "initialise_connector_hub", _hub_result(hub)),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        async with onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=tracker_row.id,
            source_host_connector_id=source_host_row.id,
        ):
            pass
    assert excinfo.value.code == "first_run.reference_stack.connection_credentials_invalid"


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_keeps_the_hub_open_for_the_execution() -> None:
    tracker_row = _FakeRow("linear")
    source_host_row = _FakeRow("github")
    hub = _FakeHub()
    with (
        patch.object(onboarding_reference, "load_active_connector_rows", AsyncMock(return_value=[tracker_row, source_host_row])),
        patch.object(onboarding_reference, "initialise_connector_hub", _hub_result(hub)),
    ):
        async with onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=tracker_row.id,
            source_host_connector_id=source_host_row.id,
        ) as (tracker_port, source_host_port):
            assert tracker_port is not None
            assert source_host_port is not None
    assert tracker_port is not None
    assert source_host_port is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("private_slot", "expected_code"),
    [
        ("tracker", "first_run.reference_stack.tracker_connection_team_private"),
        ("source_host", "first_run.reference_stack.source_host_connection_team_private"),
    ],
)
async def test_resolve_ticket_to_pr_ports_refuses_a_team_private_connection(private_slot: str, expected_code: str) -> None:
    owner_team_id = uuid.uuid4()
    tracker_row = _FakeRow("linear", visibility="team" if private_slot == "tracker" else "org", owner_team_id=owner_team_id if private_slot == "tracker" else None)
    source_host_row = _FakeRow("github", visibility="team" if private_slot == "source_host" else "org", owner_team_id=owner_team_id if private_slot == "source_host" else None)
    hub = _FakeHub()
    initialise = _hub_result(hub)
    with (
        patch.object(onboarding_reference, "load_active_connector_rows", AsyncMock(return_value=[tracker_row, source_host_row])),
        patch.object(onboarding_reference, "initialise_connector_hub", initialise),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        async with onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=tracker_row.id,
            source_host_connector_id=source_host_row.id,
        ):
            pass
    assert excinfo.value.code == expected_code
    assert excinfo.value.remedy
    assert initialise.await_count == 0


def _rows_result(rows: list[Any]) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    return result


def _scalar_result(value: Any) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class _QueueSession:
    def __init__(self, *results: Any) -> None:
        self._results = list(results)
        self.statements: list[Any] = []
        self.added: list[Any] = []
        self.flushed = 0

    async def execute(self, statement: object) -> Any:
        self.statements.append(statement)
        if not self._results:
            raise AssertionError("unexpected execute call")
        return self._results.pop(0)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1


def _background_factory() -> Any:
    @asynccontextmanager
    async def _session(_org_id: uuid.UUID, **_kwargs: Any) -> AsyncGenerator[_QueueSession, None]:
        yield _QueueSession()

    return _session


def _connector_row(
    connector_type_id: Any,
    *,
    connector_id: uuid.UUID | None = None,
    allowed_operations: Any = ("read", "write"),
    visibility: Any = "org",
    owner_team_id: uuid.UUID | None = None,
    include_operations: bool = True,
) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": connector_id or uuid.uuid4(),
        "connector_type_id": connector_type_id,
        "visibility": visibility,
        "owner_team_id": owner_team_id,
    }
    if include_operations:
        values["allowed_operations"] = allowed_operations
    return SimpleNamespace(**values)


def _profile_row(
    provider_type: str,
    name: str,
    *,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
    image_ref: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        provider_type=provider_type,
        name=name,
        visibility=visibility,
        owner_team_id=owner_team_id,
        image_ref=image_ref,
    )


def _loader_manifest() -> Any:
    return load_manifest()


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_reads_rows_and_builds_all_steps() -> None:
    connectors = [
        _connector_row(None, include_operations=False),
        _connector_row("slack"),
        _connector_row("Linear", allowed_operations=["read", "write"]),
        _connector_row("GitHub", allowed_operations=None),
    ]
    models = [
        SimpleNamespace(name="Primary", status="active"),
        SimpleNamespace(name="Legacy", status="inactive"),
    ]
    profiles = [
        _profile_row("e2b", "E2B Runner"),
        _profile_row("kubernetes", "Kubernetes Runner"),
    ]
    session = _QueueSession(_rows_result(connectors), _rows_result(models), _rows_result(profiles))
    workspace_row = SimpleNamespace(
        repository_url="https://github.com/acme/repo",
        repository_ref="main",
        source_files={"AGENTS.md": "rules"},
        compiled_artefact={"digest": "sha256:compiled"},
        compiled_artefact_digest="sha256:compiled",
        pinned_digest=None,
        compiled_at=None,
    )
    view = {
        "drift": {"state": "in_sync", "detail": "digests match"},
        "compiled_artefact": {"digest": "sha256:compiled"},
        "provenance": {"author": "rules-projector"},
    }
    builder = MagicMock(return_value=view)
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("e2b",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=workspace_row)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=True,
            workspace_rules_view_builder=builder,
            manifest=_loader_manifest(),
        )

    assert [step.key for step in preflight.steps] == [
        STEP_CONNECTIONS,
        STEP_MODEL_ROUTING,
        STEP_WORKSPACE_RULES,
        STEP_EXECUTION_ENVIRONMENT,
        STEP_COMPONENTS,
    ]
    assert _step(preflight, STEP_CONNECTIONS).state == "ready"
    assert _step(preflight, STEP_MODEL_ROUTING).state == "ready"
    assert _step(preflight, STEP_WORKSPACE_RULES).state == "ready"
    assert _step(preflight, STEP_EXECUTION_ENVIRONMENT).summary
    assert preflight.stack_tuple == "python-uv-pytest"
    assert preflight.stack_status == "not_yet_supported"
    assert preflight.ready_to_run is True
    assert builder.call_args.kwargs["source_files"] == {"AGENTS.md": "rules"}
    assert builder.call_args.kwargs["repository_url"] == "https://github.com/acme/repo"


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_marks_team_private_and_incapable_rows_not_ready() -> None:
    owner_team_id = uuid.uuid4()
    connectors = [
        _connector_row("linear", visibility="team", owner_team_id=owner_team_id),
        _connector_row("github", allowed_operations=("read",)),
    ]
    profiles = [_profile_row("runner_docker", "Bundled Runner (Docker)", visibility="team", owner_team_id=owner_team_id)]
    session = _QueueSession(_rows_result(connectors), _rows_result([SimpleNamespace(name="Primary", status="active")]), _rows_result(profiles))
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("e2b",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=False,
            workspace_rules_view_builder=MagicMock(return_value=None),
            manifest=_loader_manifest(),
        )
    assert _step(preflight, STEP_CONNECTIONS).state == "needs_setup"
    assert _step(preflight, STEP_EXECUTION_ENVIRONMENT).state == "needs_setup"
    assert preflight.ready_to_run is False


def test_execution_environment_readiness_agrees_with_ready_to_run() -> None:
    assets = _ready_facts()
    not_ready = build_reference_stack_preflight(
        **{**assets, "execution_environment": ExecutionEnvironmentFacts(profile_name="Bundled Runner (Docker)", readiness=_not_ready_runner())},
    )
    assert _step(not_ready, STEP_EXECUTION_ENVIRONMENT).state == "needs_setup"
    assert not_ready.ready_to_run is False

    unknown = build_reference_stack_preflight(
        **{**assets, "execution_environment": ExecutionEnvironmentFacts(profile_name="Bundled Runner (Docker)", readiness=_unknown_runner())},
    )
    assert _step(unknown, STEP_EXECUTION_ENVIRONMENT).state == "unavailable"
    assert unknown.ready_to_run is False

    ready = build_reference_stack_preflight(**assets)
    assert _step(ready, STEP_EXECUTION_ENVIRONMENT).state == "ready"
    assert ready.ready_to_run is True


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_handles_empty_rows_and_missing_profile() -> None:
    session = _QueueSession(_rows_result([]), _rows_result([]), _rows_result([]))
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=[]),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=False,
            workspace_rules_view_builder=MagicMock(return_value=None),
        )

    assert _step(preflight, STEP_CONNECTIONS).state == "needs_setup"
    assert _step(preflight, STEP_MODEL_ROUTING).state == "needs_setup"
    assert _step(preflight, STEP_WORKSPACE_RULES).state == "needs_setup"
    assert _step(preflight, STEP_EXECUTION_ENVIRONMENT).summary
    assert preflight.ready_to_run is False
    assert len(session.statements) == 3


@pytest.mark.asyncio
async def test_workspace_rules_facts_defaults_and_non_mapping_view() -> None:
    with patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)):
        facts = await reference_stack._workspace_rules_facts(
            MagicMock(),
            _ORG_ID,
            view_builder=MagicMock(return_value="not-a-mapping"),
        )
    assert facts.source_file_count == 0
    assert facts.drift_state is None
    assert facts.drift_detail is None
    assert facts.compiled_digest is None
    assert facts.author == "rules-projection"

    row = SimpleNamespace(source_files="not-a-mapping")
    view = {"drift": "bad", "compiled_artefact": "bad", "provenance": {}}
    with patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=row)):
        facts = await reference_stack._workspace_rules_facts(
            MagicMock(),
            _ORG_ID,
            view_builder=MagicMock(return_value=view),
        )
    assert facts.source_file_count == 0
    assert facts.drift_state is None
    assert facts.compiled_digest is None
    assert facts.author == "rules-projection"


@pytest.mark.asyncio
async def test_workspace_rules_facts_extracts_drift_compiled_digest_and_author() -> None:
    row = SimpleNamespace(source_files={"one": "two", "three": "four"})
    view = {
        "drift": {"state": "source_changed", "detail": "repository source changed"},
        "compiled_artefact": {"digest": "sha256:abc"},
        "provenance": {"author": "workspace-author"},
    }
    with patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=row)):
        facts = await reference_stack._workspace_rules_facts(
            MagicMock(),
            _ORG_ID,
            view_builder=MagicMock(return_value=view),
        )
    assert facts.source_file_count == 2
    assert facts.drift_state == "source_changed"
    assert facts.drift_detail == "repository source changed"
    assert facts.compiled_digest == "sha256:abc"
    assert facts.author == "workspace-author"


def test_select_execution_environment_prefers_known_provider_order() -> None:
    empty_profile, empty_readiness = reference_stack._select_execution_environment(
        [],
        engine_configured=False,
        probe_rows=[],
        now=datetime.now(UTC),
        configured_providers=(),
    )
    assert empty_profile is None
    assert empty_readiness.state == "not_ready"

    docker = _profile_row("runner_docker", "Bundled Runner (Docker)")
    kubernetes = _profile_row("kubernetes", "Kubernetes Runner")
    unknown = _profile_row("teleport", "Custom")
    selected, readiness = reference_stack._select_execution_environment(
        [kubernetes, unknown, docker],
        engine_configured=False,
        probe_rows=[],
        now=datetime.now(UTC),
        configured_providers=(),
    )
    assert selected is docker
    assert readiness.state == "not_ready"


def test_profile_readiness_handles_docker_local_docker_and_unknown_providers() -> None:
    now = datetime.now(UTC)
    docker = _profile_row("runner_docker", "Bundled Runner (Docker)")
    docker_readiness = reference_stack._profile_readiness(
        docker,
        engine_configured=True,
        probe_rows=[],
        now=now,
        configured_providers=("runner_docker",),
    )
    assert docker_readiness.state == "unknown"

    local_docker = _profile_row("local_docker", "Local Docker Runner")
    healthy_probe = SimpleNamespace(engine_reachable=True, images_present=True, probed_at=now)
    local_readiness = reference_stack._profile_readiness(
        local_docker,
        engine_configured=True,
        probe_rows=[healthy_probe],
        now=now,
        configured_providers=("runner_docker",),
    )
    assert local_readiness.state == "not_ready"
    assert local_readiness.runner == "Local Docker Runner"
    assert local_readiness.reason
    assert local_readiness.fix
    assert "dispatch-capable" in local_readiness.fix

    custom = _profile_row("teleport", "Custom Runner")
    custom_readiness = reference_stack._profile_readiness(
        custom,
        engine_configured=False,
        probe_rows=[],
        now=now,
        configured_providers=(),
    )
    assert custom_readiness.state == "not_ready"
    assert "No execution engine" in (custom_readiness.reason or "")


@pytest.mark.asyncio
async def test_resolve_reference_stack_run_requirements_selects_connectors_and_profile() -> None:
    tracker = _connector_row("linear", allowed_operations=("read", "write"))
    source_host = _connector_row("github", visibility=None, include_operations=False)
    rows = [
        _connector_row(None, include_operations=False),
        _connector_row("slack"),
        tracker,
        source_host,
    ]
    profile = _profile_row("e2b", "E2B Runner")
    session = _QueueSession(
        _rows_result(rows),
        _rows_result([profile]),
        _rows_result([SimpleNamespace(name="Primary", status="active")]),
        _rows_result([]),
    )

    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        session,
        organisation_id=_ORG_ID,
        configured_providers=("e2b",),
    )

    assert requirements.tracker is not None
    assert requirements.source_host is not None
    assert requirements.tracker.instance_id == tracker.id
    assert requirements.tracker.allowed_operations == ("read", "write")
    assert requirements.tracker.visibility == "org"
    assert requirements.source_host.instance_id == source_host.id
    assert not requirements.source_host.allowed_operations
    assert requirements.source_host.visibility == "org"
    assert requirements.environment_profile_id == profile.id
    assert requirements.active_model_backends == ("Primary",)
    assert requirements.environment_ready is True


@pytest.mark.asyncio
async def test_resolve_reference_stack_run_requirements_refuses_team_private_rows() -> None:
    owner_team_id = uuid.uuid4()
    rows = [
        _connector_row("linear", visibility="team", owner_team_id=owner_team_id),
        _connector_row("github", visibility="team", owner_team_id=owner_team_id),
    ]
    profiles = [_profile_row("runner_docker", "Bundled Runner (Docker)", visibility="team", owner_team_id=owner_team_id)]
    session = _QueueSession(
        _rows_result(rows),
        _rows_result(profiles),
        _rows_result([SimpleNamespace(name="Primary", status="active")]),
        _rows_result([]),
    )
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        session,
        organisation_id=_ORG_ID,
        configured_providers=("e2b",),
    )
    assert requirements.tracker is None
    assert requirements.source_host is None
    assert requirements.environment_profile_id is None
    assert requirements.tracker_team_private is True
    assert requirements.source_host_team_private is True
    assert requirements.environment_profile_team_private is True


@pytest.mark.asyncio
async def test_resolve_reference_stack_run_requirements_falls_through_and_reports_capability_gaps() -> None:
    restricted = _connector_row("linear", allowed_operations=("read",))
    usable = _connector_row("linear", allowed_operations=("read", "write"))
    rows = [restricted, usable, _connector_row("github", allowed_operations=("read",))]
    session = _QueueSession(
        _rows_result(rows),
        _rows_result([]),
        _rows_result([SimpleNamespace(name="Primary", status="active")]),
        _rows_result([]),
    )
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        session,
        organisation_id=_ORG_ID,
        configured_providers=("e2b",),
    )
    assert requirements.tracker is not None
    assert requirements.tracker.instance_id == usable.id
    assert requirements.source_host is None
    assert requirements.source_host_capability_missing is True

    only_restricted = _QueueSession(
        _rows_result([restricted]),
        _rows_result([]),
        _rows_result([SimpleNamespace(name="Primary", status="active")]),
        _rows_result([]),
    )
    missing = await reference_stack.resolve_reference_stack_run_requirements(
        only_restricted,
        organisation_id=_ORG_ID,
        configured_providers=("e2b",),
    )
    assert missing.tracker is None
    assert missing.tracker_capability_missing is True


@pytest.mark.asyncio
async def test_resolve_reference_stack_run_requirements_returns_empty_targets_when_nothing_configured() -> None:
    session = _QueueSession(_rows_result([]), _rows_result([]), _rows_result([]), _rows_result([]))
    requirements = await reference_stack.resolve_reference_stack_run_requirements(session, organisation_id=_ORG_ID)
    assert requirements.tracker is None
    assert requirements.source_host is None
    assert requirements.environment_profile_id is None
    assert requirements.environment_ready is False


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_falls_through_to_a_ready_profile_and_run_uses_it() -> None:
    kubernetes = _profile_row("kubernetes", "Kubernetes Runner")
    e2b = _profile_row("e2b", "E2B Runner")
    connectors = [_connector_row("linear", allowed_operations=("read", "write")), _connector_row("github", allowed_operations=("read", "write"))]
    models = [SimpleNamespace(name="Primary", status="active")]
    workspace_row = SimpleNamespace(
        repository_url="https://github.com/acme/repo",
        repository_ref="main",
        source_files={"AGENTS.md": "rules"},
        compiled_artefact={"digest": "sha256:compiled"},
        compiled_artefact_digest="sha256:compiled",
        pinned_digest=None,
        compiled_at=None,
    )
    view = {
        "drift": {"state": "in_sync", "detail": "digests match"},
        "compiled_artefact": {"digest": "sha256:compiled"},
        "provenance": {"author": "rules-projector"},
    }
    session = _QueueSession(_rows_result(connectors), _rows_result(models), _rows_result([kubernetes, e2b]))
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("e2b",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=workspace_row)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=False,
            workspace_rules_view_builder=MagicMock(return_value=view),
            manifest=_loader_manifest(),
        )
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state == "ready"
    assert "E2B Runner" in environment.summary
    assert "Kubernetes Runner" not in environment.summary
    assert preflight.ready_to_run is True

    requirements_session = _QueueSession(_rows_result(connectors), _rows_result([kubernetes, e2b]), _rows_result(models), _rows_result([]))
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        requirements_session,
        organisation_id=_ORG_ID,
        engine_configured=False,
        configured_providers=("e2b",),
    )
    assert requirements.environment_profile_id == e2b.id
    assert requirements.environment_ready is True


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_never_claims_an_unready_profile_is_ready() -> None:
    kubernetes = _profile_row("kubernetes", "Kubernetes Runner")
    connectors = [_connector_row("linear", allowed_operations=("read", "write")), _connector_row("github", allowed_operations=("read", "write"))]
    models = [SimpleNamespace(name="Primary", status="active")]
    session = _QueueSession(_rows_result(connectors), _rows_result(models), _rows_result([kubernetes]))
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("e2b",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=False,
            workspace_rules_view_builder=MagicMock(return_value=None),
            manifest=_loader_manifest(),
        )
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state != "ready"
    assert "is not ready" in environment.summary or "not verified" in environment.summary
    assert preflight.ready_to_run is False

    requirements_session = _QueueSession(_rows_result(connectors), _rows_result([kubernetes]), _rows_result(models), _rows_result([]))
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        requirements_session,
        organisation_id=_ORG_ID,
        engine_configured=False,
        configured_providers=("e2b",),
    )
    assert requirements.environment_profile_id == kubernetes.id
    assert requirements.environment_ready is False


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_does_not_report_local_docker_as_ready() -> None:
    now = datetime.now(UTC)
    connectors = [_connector_row("linear", allowed_operations=("read", "write")), _connector_row("github", allowed_operations=("read", "write"))]
    models = [SimpleNamespace(name="Primary", status="active", visibility="org", owner_team_id=None)]
    profiles = [_profile_row("local_docker", "Local Docker Runner")]
    session = _QueueSession(_rows_result(connectors), _rows_result(models), _rows_result(profiles))
    probe = SimpleNamespace(engine_reachable=True, images_present=True, probed_at=now)
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[probe])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("runner_docker",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=True,
            workspace_rules_view_builder=MagicMock(return_value=None),
            now=now,
        )
    environment = _step(preflight, STEP_EXECUTION_ENVIRONMENT)
    assert environment.state == "needs_setup"
    assert "Local Docker Runner" in environment.summary
    assert "is not ready" in environment.summary
    assert environment.remedy == reference_stack._FIX_LOCAL_DOCKER_NOT_DISPATCHABLE
    assert preflight.ready_to_run is False

    requirements_session = _QueueSession(_rows_result(connectors), _rows_result(profiles), _rows_result(models), _rows_result([probe]))
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        requirements_session,
        organisation_id=_ORG_ID,
        engine_configured=True,
        configured_providers=("runner_docker",),
        now=now,
    )
    assert requirements.environment_profile_id == profiles[0].id
    assert requirements.environment_ready is False
    assert requirements.environment_not_ready_reason
    assert requirements.environment_not_ready_remedy == reference_stack._FIX_LOCAL_DOCKER_NOT_DISPATCHABLE
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        check_reference_stack_run_requirements(requirements)
    assert excinfo.value.code == "first_run.reference_stack.execution_environment_not_ready"
    assert "local_docker" in excinfo.value.message
    assert excinfo.value.remedy == reference_stack._FIX_LOCAL_DOCKER_NOT_DISPATCHABLE


@pytest.mark.asyncio
async def test_load_reference_stack_preflight_excludes_team_private_model_backends() -> None:
    owner_team_id = uuid.uuid4()
    connectors = [_connector_row("linear", allowed_operations=("read", "write")), _connector_row("github", allowed_operations=("read", "write"))]
    models = [SimpleNamespace(name="Team Backend", status="active", visibility="team", owner_team_id=owner_team_id)]
    profiles = [_profile_row("e2b", "E2B Runner")]
    session = _QueueSession(_rows_result(connectors), _rows_result(models), _rows_result(profiles))
    with (
        patch.object(reference_stack, "list_runner_probe_cache", AsyncMock(return_value=[])),
        patch.object(reference_stack, "configured_runner_providers", return_value=("e2b",)),
        patch.object(reference_stack, "load_workspace_rules", AsyncMock(return_value=None)),
    ):
        preflight = await reference_stack.load_reference_stack_preflight(
            session,
            organisation_id=_ORG_ID,
            engine_configured=False,
            workspace_rules_view_builder=MagicMock(return_value=None),
            manifest=_loader_manifest(),
        )
    assert _step(preflight, STEP_MODEL_ROUTING).state == "needs_setup"
    assert preflight.ready_to_run is False

    requirements_session = _QueueSession(_rows_result(connectors), _rows_result(profiles), _rows_result(models), _rows_result([]))
    requirements = await reference_stack.resolve_reference_stack_run_requirements(
        requirements_session,
        organisation_id=_ORG_ID,
        engine_configured=False,
        configured_providers=("e2b",),
    )
    assert not requirements.active_model_backends
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        check_reference_stack_run_requirements(requirements)
    assert excinfo.value.code == "first_run.reference_stack.model_routing_missing"


def test_ticket_title_from_linkage_handles_missing_and_invalid_shapes() -> None:
    assert reference_stack._ticket_title_from_linkage(None) is None
    assert reference_stack._ticket_title_from_linkage({"provenance": "not-a-list"}) is None
    assert reference_stack._ticket_title_from_linkage({"provenance": [None, {"field": "other", "value": "X"}]}) is None
    assert reference_stack._ticket_title_from_linkage({"provenance": [{"field": "ticket_title", "value": 5}]}) is None
    assert reference_stack._ticket_title_from_linkage({"provenance": [{"field": "ticket_title", "value": "   "}]}) is None
    title = reference_stack._ticket_title_from_linkage({"provenance": [{"field": "other"}, {"field": "ticket_title", "value": "  Add tests  "}]})
    assert title == "Add tests"


def _wizard_pipeline_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "visibility": "org",
        "owner_team_id": None,
        "archived_at": None,
        "run_enabled": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_get_or_create_wizard_pipeline_returns_existing_or_creates() -> None:
    existing = _wizard_pipeline_row()
    session = _QueueSession(_scalar_result(existing))
    found = await reference_stack._get_or_create_wizard_pipeline(session, organisation_id=_ORG_ID, account_id=_USER_ID)
    assert found is existing
    query_text = str(session.statements[0])
    assert "pipelines.name" in query_text
    assert "pipelines.deleted_at IS NULL" in query_text

    created = SimpleNamespace(id=uuid.uuid4())
    workspace = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    session = _QueueSession(_scalar_result(None), _scalar_result(workspace))
    create = AsyncMock(return_value=created)
    with patch.object(reference_stack, "create_pipeline", create):
        found = await reference_stack._get_or_create_wizard_pipeline(session, organisation_id=_ORG_ID, account_id=_USER_ID)
    assert found is created
    assert create.await_args.kwargs["org_id"] == _ORG_ID
    assert create.await_args.kwargs["name"] == reference_stack.WIZARD_PIPELINE_NAME
    assert create.await_args.kwargs["account_id"] == _USER_ID
    assert create.await_args.kwargs["workspace_id"] == workspace.id


@pytest.mark.asyncio
async def test_get_or_create_wizard_pipeline_creates_with_resolved_default_workspace() -> None:
    """FAR-3746: the wizard passes a real workspace_id into the real create_pipeline."""
    workspace = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    session = _QueueSession(_scalar_result(None), _scalar_result(workspace), _scalar_result(workspace))
    with patch("farna.core.guardrails.materialise.seed_org_guardrail_rows_for_pipeline", new=AsyncMock()):
        pipeline = await reference_stack._get_or_create_wizard_pipeline(session, organisation_id=_ORG_ID, account_id=_USER_ID)
    assert pipeline.workspace_id == workspace.id
    assert pipeline.name == reference_stack.WIZARD_PIPELINE_NAME
    assert session.added == [pipeline]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row_overrides", "expected_code"),
    [
        ({"visibility": "team", "owner_team_id": uuid.uuid4()}, "first_run.reference_stack.wizard_pipeline_conflict"),
        ({"archived_at": datetime.now(UTC)}, "first_run.reference_stack.wizard_pipeline_archived"),
        ({"run_enabled": False}, "first_run.reference_stack.wizard_pipeline_paused"),
    ],
)
async def test_get_or_create_wizard_pipeline_refuses_unusable_same_name_rows(
    row_overrides: dict[str, Any],
    expected_code: str,
) -> None:
    session = _QueueSession(_scalar_result(_wizard_pipeline_row(**row_overrides)))
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        await reference_stack._get_or_create_wizard_pipeline(session, organisation_id=_ORG_ID, account_id=_USER_ID)
    assert excinfo.value.code == expected_code
    assert excinfo.value.remedy


@pytest.mark.asyncio
async def test_get_or_create_wizard_pipeline_translates_name_collision_integrity_error() -> None:
    workspace = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    session = _QueueSession(_scalar_result(None), _scalar_result(workspace))
    create = AsyncMock(side_effect=reference_stack.IntegrityError("insert", {}, Exception("duplicate key")))
    with patch.object(reference_stack, "create_pipeline", create), pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        await reference_stack._get_or_create_wizard_pipeline(session, organisation_id=_ORG_ID, account_id=_USER_ID)
    assert excinfo.value.code == "first_run.reference_stack.wizard_pipeline_conflict"
    assert excinfo.value.remedy


@pytest.mark.asyncio
async def test_create_wizard_snapshot_increments_version_and_flushes() -> None:
    pipeline_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    session = _QueueSession(_scalar_result(None))
    snapshot = await reference_stack._create_wizard_snapshot(
        session,
        organisation_id=_ORG_ID,
        pipeline_id=pipeline_id,
        account_id=_USER_ID,
        environment_profile_id=profile_id,
    )
    assert snapshot.snapshot_version == 1
    assert snapshot.pipeline_id == pipeline_id
    assert snapshot.environment_profile_id == profile_id
    assert snapshot.graph_json == {"nodes": [], "edges": []}
    assert snapshot.version_kind == "run"
    assert session.added == [snapshot]
    assert session.flushed == 1

    session = _QueueSession(_scalar_result(4))
    snapshot = await reference_stack._create_wizard_snapshot(
        session,
        organisation_id=_ORG_ID,
        pipeline_id=pipeline_id,
        account_id=_USER_ID,
        environment_profile_id=profile_id,
    )
    assert snapshot.snapshot_version == 5


@pytest.mark.asyncio
async def test_create_wizard_run_resolves_bindings_and_returns_run_id() -> None:
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    tracker_binding = object()
    source_host_binding = object()
    create_run = AsyncMock(return_value=SimpleNamespace(id=run_id))
    update_status = AsyncMock(return_value=None)
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(
            reference_stack,
            "_get_or_create_wizard_pipeline",
            AsyncMock(return_value=SimpleNamespace(id=pipeline_id)),
        ),
        patch.object(
            reference_stack,
            "_create_wizard_snapshot",
            AsyncMock(return_value=SimpleNamespace(id=snapshot_id)),
        ),
        patch.object(reference_stack, "create_run", create_run),
        patch.object(reference_stack, "update_run_status", update_status),
    ):
        result = await reference_stack._create_wizard_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            stack_tuple="python-uv-pytest",
            environment_profile_id=profile_id,
            tracker_binding=tracker_binding,
            source_host_binding=source_host_binding,
        )

    assert result == run_id
    assert update_status.await_args.args[1] == run_id
    assert update_status.await_args.args[2] == "running"
    assert create_run.await_args.kwargs["snapshot_id"] == snapshot_id
    assert create_run.await_args.kwargs["input_payload"] == {
        "ticket_ref": "FAR-3388",
        "repository": "acme/repo",
        "first_run_wizard": True,
        "first_run_stack_tuple": "python-uv-pytest",
    }
    assert create_run.await_args.kwargs["work_item_refs"] == [{"kind": "linear", "ref": "FAR-3388"}]
    resolver = create_run.await_args.kwargs["connector_binding_resolver"]
    assert resolver(()) == (tracker_binding, source_host_binding)


@pytest.mark.asyncio
async def test_create_wizard_run_translates_binding_refusal_to_named_error() -> None:
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(
            reference_stack,
            "_get_or_create_wizard_pipeline",
            AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
        ),
        patch.object(
            reference_stack,
            "_create_wizard_snapshot",
            AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
        ),
        patch.object(
            reference_stack,
            "create_run",
            AsyncMock(side_effect=reference_stack.UnboundSlotError(MagicMock())),
        ),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        await reference_stack._create_wizard_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            stack_tuple="python-uv-pytest",
            environment_profile_id=uuid.uuid4(),
            tracker_binding=object(),
            source_host_binding=object(),
        )
    assert excinfo.value.code == "first_run.reference_stack.execution_environment_unavailable"


@pytest.mark.asyncio
async def test_load_delivery_returns_the_scalar_row() -> None:
    delivery = SimpleNamespace(first_run_id=uuid.uuid4())
    session = _QueueSession(_scalar_result(delivery))
    result = await reference_stack._load_delivery(
        session,
        organisation_id=_ORG_ID,
        ticket_ref="FAR-3388",
        repository="acme/repo",
    )
    assert result is delivery
    assert len(session.statements) == 1


def _policy_row() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        action="source_host.branch.create",
        outcome="allow",
        reason="allowed by policy",
        policy_bundle_id="bundle-1",
        policy_bundle_version="2026.12.1",
        policy_bundle_digest="sha256:bundle",
    )


def _receipt_delivery(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "ticket_ref": "FAR-3388",
        "repository": "acme/repo",
        "status": "completed",
        "first_run_id": uuid.uuid4(),
        "branch_name": "farna/ticket/far-3388",
        "pull_request_url": "https://github.com/acme/repo/pull/17",
        "ticket_linkage_evidence": {"provenance": [{"field": "ticket_title", "value": "Add tests"}]},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _run_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "input_payload": {
            "ticket_ref": "FAR-3388",
            "repository": "acme/repo",
            "first_run_wizard": True,
            "first_run_stack_tuple": "python-uv-pytest",
        },
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_load_receipt_refuses_missing_delivery_and_missing_snapshot() -> None:
    session = _QueueSession(_scalar_result(None))
    with pytest.raises(ReferenceStackRunRefusedError) as missing_delivery:
        await reference_stack._load_receipt(
            session,
            run_id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )
    assert missing_delivery.value.code == "first_run.reference_stack.receipt_unavailable"

    session = _QueueSession(_scalar_result(_receipt_delivery()), _scalar_result(_run_row()))
    with (
        patch.object(
            reference_stack,
            "load_run_binding_snapshot_in_session",
            AsyncMock(return_value=None),
        ),
        pytest.raises(ReferenceStackRunRefusedError) as missing_snapshot,
    ):
        await reference_stack._load_receipt(
            session,
            run_id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )
    assert missing_snapshot.value.code == "first_run.reference_stack.snapshot_missing"


@pytest.mark.asyncio
async def test_load_receipt_refuses_a_run_without_a_frozen_stack_tuple() -> None:
    session = _QueueSession(_scalar_result(_receipt_delivery()), _scalar_result(_run_row(input_payload={})))
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        await reference_stack._load_receipt(
            session,
            run_id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )
    assert excinfo.value.code == "first_run.reference_stack.receipt_unavailable"
    assert excinfo.value.remedy

    missing_run_session = _QueueSession(_scalar_result(_receipt_delivery()), _scalar_result(None))
    with pytest.raises(ReferenceStackRunRefusedError) as missing_run:
        await reference_stack._load_receipt(
            missing_run_session,
            run_id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )
    assert missing_run.value.code == "first_run.reference_stack.receipt_unavailable"


@pytest.mark.asyncio
async def test_load_receipt_builds_identity_decisions_and_provenance() -> None:
    run_id = uuid.uuid4()
    delivery = _receipt_delivery()
    policy_row = _policy_row()
    session = _QueueSession(_scalar_result(delivery), _scalar_result(_run_row()), _rows_result([policy_row]))
    rendered = {
        "snapshot_identity": {
            "run_id": str(run_id),
            "minted_at": "2026-12-28T10:00:00Z",
            "snapshot_digest": "sha256:abc",
        }
    }
    with (
        patch.object(reference_stack, "load_run_binding_snapshot_in_session", AsyncMock(return_value=("snap",))),
        patch.object(reference_stack, "render_binding_snapshot_payload", return_value=rendered),
        patch.object(
            reference_stack,
            "read_ticket_to_pr_evidence",
            AsyncMock(return_value={reference_stack.DEDUPE_OUTCOME_EVIDENCE_KEY: {"outcome": "deduplicated"}}),
        ),
    ):
        receipt = await reference_stack._load_receipt(
            session,
            run_id=run_id,
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )

    assert receipt.outcome == "deduplicated"
    assert receipt.ticket_ref == "FAR-3388"
    assert receipt.repository == "acme/repo"
    assert receipt.stack_tuple == "python-uv-pytest"
    assert receipt.snapshot_identity.run_id == str(run_id)
    assert receipt.snapshot_identity.minted_at == "2026-12-28T10:00:00Z"
    assert receipt.snapshot_identity.snapshot_digest == "sha256:abc"
    assert len(receipt.policy_decisions) == 1
    assert receipt.policy_decisions[0].decision_id == str(policy_row.id)
    assert receipt.policy_decisions[0].policy_bundle_version == "2026.12.1"
    provenance_by_field = {record.field: record for record in receipt.per_field_provenance}
    assert provenance_by_field["ticket_title"].provenance_class == "reported"
    assert provenance_by_field["ticket_title"].value == "Add tests"
    assert provenance_by_field["ticket_title"].author == "linear"
    assert provenance_by_field["outcome"].method == "ticket_to_pr.dedupe_lookup"
    assert provenance_by_field["repository"].value == "acme/repo"
    assert provenance_by_field["stack_tuple"].value == "python-uv-pytest"
    assert provenance_by_field["stack_tuple"].author == "version-manifest"


@pytest.mark.asyncio
async def test_load_receipt_falls_back_when_identity_and_evidence_are_absent() -> None:
    run_id = uuid.uuid4()
    delivery = _receipt_delivery(status="created", ticket_linkage_evidence=None)
    session = _QueueSession(_scalar_result(delivery), _scalar_result(_run_row()), _rows_result([]))
    with (
        patch.object(reference_stack, "load_run_binding_snapshot_in_session", AsyncMock(return_value=("snap",))),
        patch.object(reference_stack, "render_binding_snapshot_payload", return_value=None),
        patch.object(reference_stack, "read_ticket_to_pr_evidence", AsyncMock(return_value={})),
    ):
        receipt = await reference_stack._load_receipt(
            session,
            run_id=run_id,
            organisation_id=_ORG_ID,
            tracker_author="linear",
        )

    assert receipt.outcome == "created"
    assert receipt.stack_tuple == "python-uv-pytest"
    assert receipt.snapshot_identity.run_id is None
    assert receipt.snapshot_identity.minted_at is None
    assert not receipt.snapshot_identity.snapshot_digest
    assert not receipt.policy_decisions
    provenance_by_field = {record.field: record for record in receipt.per_field_provenance}
    assert provenance_by_field["ticket_title"].provenance_class == "unavailable"
    assert provenance_by_field["outcome"].method == METHOD_DELIVERY_STATUS


@pytest.mark.asyncio
async def test_execute_reference_stack_run_canonicalises_ticket_ref_before_lookup_and_lock() -> None:
    existing_run_id = uuid.uuid4()
    existing = SimpleNamespace(status=reference_stack.DELIVERY_STATUS_COMPLETED, first_run_id=existing_run_id)
    receipt = _receipt()
    recorded: dict[str, Any] = {}

    @asynccontextmanager
    async def _record_serialise(_session_factory: Any, **kwargs: Any) -> AsyncGenerator[None, None]:
        recorded.update(kwargs)
        yield

    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_serialise_reference_stack_run", _record_serialise),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=existing)) as load_delivery,
        patch.object(reference_stack, "_load_receipt", AsyncMock(return_value=receipt)),
    ):
        result = await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="  far 3388  ",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
        )

    assert result is receipt
    assert recorded["ticket_ref"] == "FAR-3388"
    assert recorded["repository"] == "acme/repo"
    assert load_delivery.await_args.kwargs["ticket_ref"] == "FAR-3388"


@pytest.mark.asyncio
async def test_execute_reference_stack_run_replays_a_completed_delivery() -> None:
    existing_run_id = uuid.uuid4()
    existing = SimpleNamespace(status=reference_stack.DELIVERY_STATUS_COMPLETED, first_run_id=existing_run_id)
    receipt = _receipt()
    load_receipt = AsyncMock(return_value=receipt)
    create = AsyncMock()
    execute = AsyncMock()
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=existing)) as load_delivery,
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_load_receipt", load_receipt),
    ):
        result = await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="  FAR-3388  ",
            ticket_kind="linear",
            repository="  acme/repo  ",
            base_branch="develop",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )

    assert result is receipt
    assert load_delivery.await_args.kwargs["ticket_ref"] == "FAR-3388"
    assert load_delivery.await_args.kwargs["repository"] == "acme/repo"
    assert create.await_count == 0
    assert execute.await_count == 0
    assert load_receipt.await_args.kwargs["run_id"] == existing_run_id
    assert load_receipt.await_args.kwargs["tracker_author"] == "linear"


@pytest.mark.asyncio
async def test_execute_reference_stack_run_resumes_a_pending_delivery() -> None:
    existing_run_id = uuid.uuid4()
    existing = SimpleNamespace(status="pending", first_run_id=existing_run_id)
    receipt = _receipt()
    create = AsyncMock()
    execute = AsyncMock(return_value=SimpleNamespace(dedupe_outcome="created"))
    terminalise = AsyncMock()
    load_receipt = AsyncMock(return_value=receipt)
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=existing)),
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        patch.object(reference_stack, "_load_receipt", load_receipt),
    ):
        result = await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )

    assert result is receipt
    assert create.await_count == 0
    assert execute.await_args.kwargs["run_id"] == existing_run_id
    assert execute.await_args.kwargs["policy_gate"] is not None
    assert terminalise.await_args.kwargs["run_id"] == existing_run_id
    assert terminalise.await_args.kwargs["status"] == "complete"
    assert load_receipt.await_args.kwargs["run_id"] == existing_run_id


@pytest.mark.asyncio
async def test_execute_reference_stack_run_refuses_a_completed_delivery_without_a_linked_run() -> None:
    existing = SimpleNamespace(status=reference_stack.DELIVERY_STATUS_COMPLETED, first_run_id=None)
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=existing)),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )
    assert excinfo.value.code == "first_run.reference_stack.receipt_unavailable"


@pytest.mark.asyncio
async def test_execute_reference_stack_run_reports_a_live_lease_pending_delivery() -> None:
    existing_run_id = uuid.uuid4()
    existing = SimpleNamespace(status="pending", first_run_id=existing_run_id)
    execute = AsyncMock(return_value=SimpleNamespace(dedupe_outcome="pending"))
    terminalise = AsyncMock()
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=existing)),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )
    assert excinfo.value.code == "first_run.reference_stack.delivery_pending"
    assert terminalise.await_count == 0


@pytest.mark.asyncio
async def test_execute_reference_stack_run_terminalises_a_new_run_when_delivery_is_pending() -> None:
    created_run_id = uuid.uuid4()
    create = AsyncMock(return_value=created_run_id)
    execute = AsyncMock(return_value=SimpleNamespace(dedupe_outcome="pending"))
    terminalise = AsyncMock()
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=None)),
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )
    assert excinfo.value.code == "first_run.reference_stack.delivery_pending"
    assert terminalise.await_args.kwargs["run_id"] == created_run_id
    assert terminalise.await_args.kwargs["status"] == "failed"
    assert terminalise.await_args.kwargs["error_code"] == "first_run.reference_stack.delivery_pending"


@pytest.mark.asyncio
async def test_execute_reference_stack_run_creates_and_executes_a_new_run() -> None:
    created_run_id = uuid.uuid4()
    receipt = _receipt()
    create = AsyncMock(return_value=created_run_id)
    execute = AsyncMock(return_value=SimpleNamespace(dedupe_outcome="created"))
    terminalise = AsyncMock()
    load_receipt = AsyncMock(return_value=receipt)
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=None)),
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        patch.object(reference_stack, "_load_receipt", load_receipt),
    ):
        result = await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref=" FAR-3388 ",
            ticket_kind="linear",
            repository=" acme/repo ",
            base_branch=" main ",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
        )

    assert result is receipt
    assert create.await_args.kwargs["ticket_ref"] == "FAR-3388"
    assert create.await_args.kwargs["repository"] == "acme/repo"
    assert create.await_args.kwargs["stack_tuple"] == "python-uv-pytest"
    assert execute.await_args.kwargs["run_id"] == created_run_id
    assert execute.await_args.kwargs["repository"] == "acme/repo"
    assert execute.await_args.kwargs["base_branch"] == "main"
    assert execute.await_args.kwargs["policy_gate"] is not None
    assert terminalise.await_args.kwargs["run_id"] == created_run_id
    assert terminalise.await_args.kwargs["status"] == "complete"
    assert load_receipt.await_args.kwargs["run_id"] == created_run_id


@pytest.mark.asyncio
async def test_execute_reference_stack_run_terminalises_a_failed_delivery() -> None:
    created_run_id = uuid.uuid4()
    create = AsyncMock(return_value=created_run_id)
    execute = AsyncMock(side_effect=RuntimeError("provider down"))
    terminalise = AsyncMock()
    load_receipt = AsyncMock()
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=None)),
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        patch.object(reference_stack, "_load_receipt", load_receipt),
        pytest.raises(RuntimeError, match="provider down"),
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
        )
    assert terminalise.await_args.kwargs["run_id"] == created_run_id
    assert terminalise.await_args.kwargs["status"] == "failed"
    assert terminalise.await_args.kwargs["error_code"] == "harness.executor_failed"
    assert load_receipt.await_count == 0


@pytest.mark.asyncio
async def test_terminalise_reference_stack_run_delegates_to_finalize_cost() -> None:
    run_id = uuid.uuid4()
    finalise = AsyncMock()
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch("farna.core.cost_controller.finalize.finalize_cost", finalise),
    ):
        await reference_stack._terminalise_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            run_id=run_id,
            status="failed",
            error_code="harness.executor_failed",
            error_detail="provider down",
        )
    assert finalise.await_args.kwargs["run_id"] == run_id
    assert finalise.await_args.kwargs["org_id"] == _ORG_ID
    assert finalise.await_args.kwargs["status"] == "failed"
    assert finalise.await_args.kwargs["error_code"] == "harness.executor_failed"
    assert finalise.await_args.kwargs["error_detail"] == "provider down"
    assert finalise.await_args.kwargs["is_terminal"] is True


@pytest.mark.asyncio
async def test_execute_reference_stack_run_keeps_original_error_when_terminalise_fails() -> None:
    created_run_id = uuid.uuid4()
    create = AsyncMock(return_value=created_run_id)
    execute = AsyncMock(side_effect=RuntimeError("provider down"))
    terminalise = AsyncMock(side_effect=RuntimeError("terminalise down"))
    with (
        patch.object(reference_stack, "background_session", _background_factory()),
        patch.object(reference_stack, "_load_delivery", AsyncMock(return_value=None)),
        patch.object(reference_stack, "_create_wizard_run", create),
        patch.object(reference_stack, "execute_governed_ticket_to_pr", execute),
        patch.object(reference_stack, "_terminalise_reference_stack_run", terminalise),
        pytest.raises(RuntimeError, match="provider down"),
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref="FAR-3388",
            ticket_kind="linear",
            repository="acme/repo",
            base_branch="main",
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
            manifest=_loader_manifest(),
        )
    assert terminalise.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ticket_ref", "repository", "base_branch"),
    [
        ("   ", "acme/repo", "main"),
        ("FAR-3388", "   ", "main"),
        ("FAR-3388", "acme/repo", "   "),
        ("a/../b", "acme/repo", "main"),
    ],
)
async def test_execute_reference_stack_run_refuses_invalid_input_before_any_write(
    ticket_ref: str,
    repository: str,
    base_branch: str,
) -> None:
    with (
        patch.object(reference_stack, "background_session", MagicMock(side_effect=AssertionError("no database access expected"))),
        pytest.raises(ReferenceStackRunRefusedError) as excinfo,
    ):
        await reference_stack.execute_reference_stack_run(
            MagicMock(),
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            ticket_ref=ticket_ref,
            ticket_kind="linear",
            repository=repository,
            base_branch=base_branch,
            tracker=MagicMock(),
            source_host=MagicMock(),
            tracker_author="linear",
            environment_profile_id=uuid.uuid4(),
            bindings=reference_stack.ReferenceStackBindings(tracker=object(), source_host=object()),
        )
    assert excinfo.value.code == "first_run.reference_stack.invalid_input"
    assert excinfo.value.remedy


class _FakeLockConnection:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.commits = 0

    async def execute(self, statement: Any, _params: Any) -> None:
        self.statements.append(str(statement))

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeLockBind:
    def __init__(self, connection: _FakeLockConnection, dialect_name: str) -> None:
        self.dialect = SimpleNamespace(name=dialect_name)
        self._connection = connection
        self.connected = 0

    def connect(self) -> _FakeLockConnection:
        self.connected += 1
        return self._connection


@pytest.mark.asyncio
async def test_serialise_reference_stack_run_skips_non_postgres_binds() -> None:
    session_factory = SimpleNamespace(kw={"bind": _FakeLockBind(_FakeLockConnection(), "sqlite")})
    async with reference_stack._serialise_reference_stack_run(
        session_factory,
        organisation_id=_ORG_ID,
        ticket_ref="FAR-3388",
        repository="acme/repo",
    ):
        pass
    assert session_factory.kw["bind"].connected == 0
    assert reference_stack._postgres_lock_bind(SimpleNamespace(kw={})) is None
    assert reference_stack._postgres_lock_bind(MagicMock()) is None


@pytest.mark.asyncio
async def test_serialise_reference_stack_run_locks_and_unlocks_on_postgres() -> None:
    connection = _FakeLockConnection()
    bind = _FakeLockBind(connection, "postgresql")
    session_factory = SimpleNamespace(kw={"bind": bind})
    async with reference_stack._serialise_reference_stack_run(
        session_factory,
        organisation_id=_ORG_ID,
        ticket_ref="FAR-3388",
        repository="acme/repo",
    ):
        pass
    assert bind.connected == 1
    assert connection.statements[0].startswith("SELECT pg_advisory_lock")
    assert connection.statements[1].startswith("SELECT pg_advisory_unlock")
    assert connection.commits == 2

    unlocking = _FakeLockConnection()
    failing_bind = _FakeLockBind(unlocking, "postgresql")
    with pytest.raises(RuntimeError, match="boom"):
        async with reference_stack._serialise_reference_stack_run(
            SimpleNamespace(kw={"bind": failing_bind}),
            organisation_id=_ORG_ID,
            ticket_ref="FAR-3388",
            repository="acme/repo",
        ):
            raise RuntimeError("boom")
    assert unlocking.statements[1].startswith("SELECT pg_advisory_unlock")

    setup_connection = _FakeLockConnection()
    setup_bind = _FakeLockBind(setup_connection, "postgresql")
    async with reference_stack._serialise_wizard_setup(
        SimpleNamespace(kw={"bind": setup_bind}),
        organisation_id=_ORG_ID,
    ):
        pass
    assert setup_bind.connected == 1
    assert setup_connection.statements[0].startswith("SELECT pg_advisory_lock")
    assert setup_connection.statements[1].startswith("SELECT pg_advisory_unlock")


@pytest.mark.parametrize("missing_binding", ["tracker", "source_host"])
def test_route_run_refuses_when_required_capability_binding_is_missing(missing_binding: str) -> None:
    requirements = _requirements()
    execute = AsyncMock()
    tracker_binding = None if missing_binding == "tracker" else object()
    source_host_binding = None if missing_binding == "source_host" else object()
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", AsyncMock(return_value=requirements)),
        patch.object(onboarding_reference, "build_configured_tracker_binding", return_value=tracker_binding),
        patch.object(onboarding_reference, "build_configured_source_host_binding", return_value=source_host_binding),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(_RUN_PATH, json=_run_body())

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "first_run.reference_stack.connection_capability_missing"
    assert execute.await_count == 0


def test_reference_stack_routes_use_the_canonical_pipeline_create_permission() -> None:
    assert onboarding_reference.PIPELINE_CREATE_PERMISSION == PIPELINE_CREATE_PERMISSION
    assert PIPELINE_CREATE_PERMISSION == "pipeline.create"
    assert not hasattr(onboarding_reference, "_PIPELINE_CREATE_PERMISSION")
