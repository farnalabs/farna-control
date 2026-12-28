"""Unit and route tests for the first-run wizard over the Beta reference stack."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import onboarding_reference
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audit_session
from farna.core.capability_manifest.errors import CollapsedProvenanceError
from farna.core.first_run.readiness import RunnerReadiness
from farna.core.first_run.reference_stack import (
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
    parse_receipt_provenance,
)
from farna.settings import Settings, get_settings
from farna.version_manifest import load_manifest
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_GET_PATH = "/api/v1/onboarding/reference-stack"
_RUN_PATH = "/api/v1/onboarding/reference-stack/run"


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


def test_execution_environment_without_profile_is_needs_setup_but_can_still_run() -> None:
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
        outcome="created",
        branch_name="farna/ticket/far-3388",
        pull_request_url="https://github.com/acme/repo/pull/17",
        ticket_title="Governed ticket-to-PR integration proof",
        tracker_author="linear",
        snapshot_identity=snapshot_identity,
        policy_decisions=decisions,
    )
    by_field = {record.field: record for record in records}
    assert by_field["run_id"].provenance_class == "observed"
    assert by_field["outcome"].provenance_class == "derived"
    assert by_field["outcome"].method == "ticket_to_pr.dedupe_lookup"
    assert by_field["snapshot_identity.snapshot_digest"].provenance_class == "derived"
    assert by_field["snapshot_identity.snapshot_digest"].method == "binding_snapshot.canonical_digest"
    assert by_field["ticket_title"].provenance_class == "reported"
    assert by_field["ticket_title"].author == "linear"
    assert by_field["model_served_identity"].provenance_class == "unavailable"
    assert by_field["model_served_identity"].reason
    assert {record.provenance_class for record in records} == {"observed", "derived", "reported", "unavailable"}
    reparsed = parse_receipt_provenance([record.model_dump(exclude_none=True) for record in records])
    assert [record.field for record in reparsed] == [record.field for record in records]


def test_receipt_provenance_degrades_missing_facts_to_unavailable() -> None:
    snapshot_identity = ReferenceStackSnapshotIdentity(run_id=None, minted_at=None, snapshot_digest="sha256:" + "f" * 64)
    records = build_receipt_provenance(
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000011"),
        ticket_ref="FAR-3388",
        outcome="created",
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
        parse_receipt_provenance([collapsed_derived])
    with pytest.raises(CollapsedProvenanceError):
        parse_receipt_provenance([collapsed_reported])
    with pytest.raises(CollapsedProvenanceError):
        parse_receipt_provenance([collapsed_unavailable])


def test_check_requirements_names_missing_connections_and_environment_profile() -> None:
    connector = ResolvedConnector(
        instance_id=uuid.uuid4(),
        connector_type_id="linear",
        allowed_operations=("read", "write"),
        visibility="org",
    )
    with pytest.raises(ReferenceStackRunRefusedError) as no_tracker:
        check_reference_stack_run_requirements(ReferenceStackRunRequirements(tracker=None, source_host=connector, environment_profile_id=uuid.uuid4()))
    assert no_tracker.value.code == "first_run.reference_stack.tracker_connection_missing"
    assert no_tracker.value.remedy
    with pytest.raises(ReferenceStackRunRefusedError) as no_source_host:
        check_reference_stack_run_requirements(ReferenceStackRunRequirements(tracker=connector, source_host=None, environment_profile_id=uuid.uuid4()))
    assert no_source_host.value.code == "first_run.reference_stack.source_host_connection_missing"
    with pytest.raises(ReferenceStackRunRefusedError) as no_profile:
        check_reference_stack_run_requirements(ReferenceStackRunRequirements(tracker=connector, source_host=connector, environment_profile_id=None))
    assert no_profile.value.code == "first_run.reference_stack.execution_environment_missing"
    resolved = check_reference_stack_run_requirements(ReferenceStackRunRequirements(tracker=connector, source_host=connector, environment_profile_id=uuid.uuid4()))
    assert resolved is connector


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
        outcome="created",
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
    )


def test_route_run_round_trips_the_receipt_contract() -> None:
    requirements = _requirements()
    receipt = _receipt()
    execute = AsyncMock(return_value=receipt)
    with (
        patch.object(onboarding_reference, "resolve_reference_stack_run_requirements", AsyncMock(return_value=requirements)),
        patch.object(onboarding_reference, "resolve_ticket_to_pr_ports", AsyncMock(return_value=(object(), object()))),
        patch.object(onboarding_reference, "execute_reference_stack_run", execute),
        _client(_principal("admin")) as client,
    ):
        response = client.post(
            _RUN_PATH,
            json={"ticket_ref": "FAR-3388", "repository": "acme/repo", "base_branch": "main"},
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
            json={"ticket_ref": "FAR-3388", "repository": "acme/repo"},
        )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "first_run.reference_stack.tracker_connection_missing"
    assert "Open Connections" in body["detail"]
    assert execute.await_count == 0


def test_route_run_refuses_a_viewer() -> None:
    with _client(_principal("viewer")) as client:
        response = client.post(_RUN_PATH, json={"ticket_ref": "FAR-3388", "repository": "acme/repo"})
    assert response.status_code == 403


def test_route_run_validates_the_request_body() -> None:
    with _client(_principal("admin")) as client:
        response = client.post(_RUN_PATH, json={"ticket_ref": "", "repository": ""})
    assert response.status_code == 422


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
    def __init__(self, connector_type_id: str) -> None:
        self.id = uuid.uuid4()
        self.connector_type_id = connector_type_id
        self.allowed_operations = ["read", "write"]
        self.visibility = "org"


def _patch_background(rows: list[Any]) -> Any:
    @asynccontextmanager
    async def _session(_org_id: uuid.UUID, **_kwargs: Any) -> AsyncGenerator[_FakeSession, None]:
        yield _FakeSession(rows)

    return _session


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_fails_closed_when_a_connection_is_missing() -> None:
    with patch.object(onboarding_reference, "background_session", _patch_background([])), pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        await onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=uuid.uuid4(),
            source_host_connector_id=uuid.uuid4(),
        )
    assert excinfo.value.code == "first_run.reference_stack.connection_missing"


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_fails_closed_when_credentials_cannot_open() -> None:
    tracker_row = _FakeRow("linear")
    source_host_row = _FakeRow("github")
    hub = _FakeHub(skipped={tracker_row.id: "invalid credentials"})
    with patch.object(onboarding_reference, "background_session", _patch_background([tracker_row, source_host_row])), patch.object(onboarding_reference, "ConnectorHub", lambda **_kwargs: hub), pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        await onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=tracker_row.id,
            source_host_connector_id=source_host_row.id,
        )
    assert excinfo.value.code == "first_run.reference_stack.connection_credentials_invalid"


@pytest.mark.asyncio
async def test_resolve_ticket_to_pr_ports_returns_adapters_for_active_connections() -> None:
    tracker_row = _FakeRow("linear")
    source_host_row = _FakeRow("github")
    hub = _FakeHub()
    with (
        patch.object(onboarding_reference, "background_session", _patch_background([tracker_row, source_host_row])),
        patch.object(onboarding_reference, "ConnectorHub", lambda **_kwargs: hub),
    ):
        tracker_port, source_host_port = await onboarding_reference.resolve_ticket_to_pr_ports(
            engine=MagicMock(),
            organisation_id=_ORG_ID,
            tracker_connector_id=tracker_row.id,
            source_host_connector_id=source_host_row.id,
        )
    assert tracker_port is not None
    assert source_host_port is not None
