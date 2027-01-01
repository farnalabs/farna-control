"""First-run wizard preflight and governed run over the Beta reference stack."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.binding_snapshot.historical import load_run_binding_snapshot_in_session
from farna.binding_snapshot_identity import SNAPSHOT_DIGEST_METHOD
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.capability_manifest import ProvenanceRecord
from farna.core.capability_manifest.provenance import ProvenanceClass
from farna.core.first_run.readiness import RunnerReadiness, resolve_runner_readiness
from farna.core.repository_probe import ProbeOutcome, RepositoryProbeResult, probe_repository_path
from farna.core.runtime_provider import configured_runner_providers
from farna.core.team_visibility import (
    connector_team_mismatch,
    environment_profile_team_mismatch,
    model_backend_team_mismatch,
)
from farna.core.ticket_to_pr.evidence import (
    DEDUPE_OUTCOME_EVIDENCE_KEY,
    DEDUPE_OUTCOME_PENDING,
    METHOD_BRANCH_NAME,
    METHOD_DEDUPE_LOOKUP,
)
from farna.core.ticket_to_pr.policy import TicketToPrPolicyGate
from farna.core.ticket_to_pr.service import (
    TicketToPrInputError,
    branch_name_for_ticket,
    execute_governed_ticket_to_pr,
    read_ticket_to_pr_evidence,
)
from farna.db.background import background_session
from farna.db.crud.pipeline import create_pipeline
from farna.db.crud.run import create_run, update_run_status
from farna.db.crud.runner_probe import list_runner_probe_cache
from farna.db.crud.workspace import ensure_default_workspace
from farna.db.crud.workspace_rules import load_workspace_rules
from farna.db.lifecycle_refs import canonicalise_ref
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.runner_probe_cache import RunnerProbeCache
from farna.db.models.ticket_to_pr import DELIVERY_STATUS_COMPLETED, TicketToPrDelivery
from farna.ports import BindingRefusedError, UnboundSlotError
from farna.ports.source_host import SourceHostPort
from farna.ports.tracker import TrackerPort
from farna.reference_bindings import SOURCE_HOST_BINDING_IDENTIFIERS, TRACKER_BINDING_IDENTIFIERS
from farna.tracker_source_host_bindings import (
    build_configured_source_host_binding,
    build_configured_tracker_binding,
)
from farna.version_manifest import VersionManifest, load_manifest

StepState = Literal["ready", "needs_setup", "unavailable"]

_log = logging.getLogger(__name__)

WorkspaceRulesViewBuilder = Callable[..., Mapping[str, Any]]

STEP_CONNECTIONS = "connections"
STEP_MODEL_ROUTING = "model_routing"
STEP_WORKSPACE_RULES = "workspace_rules"
STEP_EXECUTION_ENVIRONMENT = "execution_environment"
STEP_COMPONENTS = "components"

STEP_LABELS: dict[str, str] = {
    STEP_CONNECTIONS: "Connections",
    STEP_MODEL_ROUTING: "Model routing",
    STEP_WORKSPACE_RULES: "Workspace rules",
    STEP_EXECUTION_ENVIRONMENT: "Execution environment",
    STEP_COMPONENTS: "Components",
}

WIZARD_PIPELINE_NAME = "First-run governed ticket to PR"
METHOD_DELIVERY_STATUS = "ticket_to_pr.delivery_status"
METHOD_SNAPSHOT_DIGEST = SNAPSHOT_DIGEST_METHOD.split("_", 1)[1]
_WIZARD_RUN_FAILED_ERROR_CODE = "harness.executor_failed"
_WIZARD_INPUT_PAYLOAD_STACK_TUPLE_KEY = "first_run_stack_tuple"
_TRACKER_UNKNOWN_AUTHOR = "ticket tracker"
_FIELD_MODEL_ACTIVE_BACKENDS = "model_routing.active_backend_names"
_FIELD_EXECUTION_PROFILE = "execution_environment.profile"
_CODE_RECEIPT_UNAVAILABLE = "first_run.reference_stack.receipt_unavailable"
_CODE_INVALID_INPUT = "first_run.reference_stack.invalid_input"
_CODE_REPOSITORY_PROBE_DECLINED = "first_run.reference_stack.repository_probe_declined"

ConnectorBindingBuilder = Callable[[str, Mapping[str, Any] | None], object | None]

_CONNECTOR_DISPLAY_LABELS: dict[str, str] = {
    "linear": "Linear",
    "jira": "Jira",
    "github": "GitHub",
    "gitlab": "GitLab",
}

_PROFILE_PROVIDER_PREFERENCE: tuple[str, ...] = (
    "runner_docker",
    "kubernetes",
    "e2b",
    "local",
)

_REASON_LOCAL_DOCKER_NOT_DISPATCHABLE = "The local_docker runner provider is not dispatch-capable, so a run cannot be dispatched to it."
_FIX_LOCAL_DOCKER_NOT_DISPATCHABLE = "Open Runners and switch to an organisation-wide dispatch-capable runner profile such as the Bundled Runner (Docker), E2B or Kubernetes, then run the wizard again."

_DRIFT_REMEDIES: dict[str, str] = {
    "source_changed": "Open Workspace rules and recompile the artefact after the repository source changed.",
    "compiled_stale": "Open Workspace rules and recompile the stale rule artefact.",
    "source_missing": "Open Workspace rules, restore the repository rule source, then recompile.",
}


def _connector_label(connector_type_id: str) -> str:
    return _CONNECTOR_DISPLAY_LABELS.get(connector_type_id.strip().lower(), connector_type_id)


@dataclass(frozen=True, slots=True)
class ConnectionsFacts:
    """The organisation's active tracker and source-host connector types."""

    tracker_connectors: tuple[str, ...]
    source_host_connectors: tuple[str, ...]
    tracker_team_private: bool = False
    source_host_team_private: bool = False
    tracker_capability_missing: bool = False
    source_host_capability_missing: bool = False


@dataclass(frozen=True, slots=True)
class ModelRoutingFacts:
    """The organisation's configured model backend names, active and inactive."""

    active_backends: tuple[str, ...]
    inactive_backends: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkspaceRulesFacts:
    """The workspace-rules view facts the wizard reports read-only."""

    source_file_count: int
    drift_state: str | None
    drift_detail: str | None
    compiled_digest: str | None
    author: str


@dataclass(frozen=True, slots=True)
class ExecutionEnvironmentFacts:
    """The runner readiness answer, the configured environment profile name and team visibility."""

    profile_name: str | None
    readiness: RunnerReadiness
    team_private: bool = False


class ReferenceStackStopState(BaseModel):
    """One unmet dispatch requirement: its failure code, one sentence and named remedy."""

    code: str
    sentence: str
    remedy: str


class ReferenceStackStep(BaseModel):
    """One guided setup step with its honest state, remedy and provenance."""

    key: str
    label: str
    state: StepState
    summary: str
    remedy: str | None = None
    provenance: list[ProvenanceRecord] = Field(default_factory=list)


class ReferenceStackPreflight(BaseModel):
    """The five guided setup steps and whether the governed run can start."""

    stack_tuple: str
    stack_status: str
    packaging_shape: str
    ready_to_run: bool
    steps: list[ReferenceStackStep]
    stop_state: ReferenceStackStopState | None = None


class ReferenceStackSnapshotIdentity(BaseModel):
    """The minted run snapshot identity carried on the receipt."""

    run_id: str | None = None
    minted_at: str | None = None
    snapshot_digest: str


class ReferenceStackPolicyDecision(BaseModel):
    """One persisted governance policy decision read for the receipt."""

    decision_id: str
    action: str
    outcome: str
    reason: str
    policy_bundle_id: str
    policy_bundle_version: str
    policy_bundle_digest: str


class ReferenceStackReceipt(BaseModel):
    """The provenance-labelled receipt of the one governed wizard run."""

    outcome: str
    ticket_ref: str
    repository: str
    stack_tuple: str
    snapshot_identity: ReferenceStackSnapshotIdentity
    policy_decisions: list[ReferenceStackPolicyDecision] = Field(default_factory=list)
    per_field_provenance: list[ProvenanceRecord] = Field(default_factory=list)


class ReferenceStackRunRefusedError(RuntimeError):
    """Named fail-closed refusal for the wizard's governed run."""

    def __init__(self, *, code: str, message: str, remedy: str) -> None:
        self.code = code
        self.message = message
        self.remedy = remedy
        super().__init__(f"{message} {remedy}")


@dataclass(frozen=True, slots=True)
class ResolvedConnector:
    """One chosen active connector for the wizard's governed run."""

    instance_id: uuid.UUID
    connector_type_id: str
    allowed_operations: tuple[str, ...]
    visibility: str

    def surface(self) -> dict[str, Any]:
        return {
            "connector_instance_id": str(self.instance_id),
            "present": True,
            "status": "active",
            "connector_type_id": self.connector_type_id,
            "allowed_operations": list(self.allowed_operations),
            "visibility": self.visibility,
        }


@dataclass(frozen=True, slots=True)
class ReferenceStackRunRequirements:
    """What the wizard's governed run needs from the organisation's configuration."""

    tracker: ResolvedConnector | None
    source_host: ResolvedConnector | None
    environment_profile_id: uuid.UUID | None
    active_model_backends: tuple[str, ...] = ()
    tracker_team_private: bool = False
    source_host_team_private: bool = False
    tracker_capability_missing: bool = False
    source_host_capability_missing: bool = False
    environment_profile_team_private: bool = False
    environment_ready: bool = False
    environment_not_ready_reason: str | None = None
    environment_not_ready_remedy: str | None = None


@dataclass(frozen=True, slots=True)
class ReferenceStackRequirementStatus:
    """The dispatch requirements as booleans, shared by preflight and run refusal."""

    tracker_present: bool
    source_host_present: bool
    model_routing_present: bool
    environment_profile_present: bool
    environment_ready: bool
    tracker_team_private: bool = False
    tracker_capability_missing: bool = False
    source_host_team_private: bool = False
    source_host_capability_missing: bool = False
    environment_profile_team_private: bool = False
    environment_not_ready_reason: str | None = None
    environment_not_ready_remedy: str | None = None


def _tracker_requirement_stop(status: ReferenceStackRequirementStatus) -> ReferenceStackStopState:
    if status.tracker_team_private:
        return ReferenceStackStopState(
            code="first_run.reference_stack.tracker_connection_team_private",
            sentence="The only active ticket tracker connection is team-private and cannot be used by the organisation-wide wizard.",
            remedy="Open Connections and add an organisation-wide ticket tracker connection, then run the wizard again.",
        )
    if status.tracker_capability_missing:
        return ReferenceStackStopState(
            code="first_run.reference_stack.connection_capability_missing",
            sentence="The connected ticket tracker does not provide the required capabilities.",
            remedy="Reconnect a supported ticket tracker on the Connections page, then run the wizard again.",
        )
    return ReferenceStackStopState(
        code="first_run.reference_stack.tracker_connection_missing",
        sentence="No active ticket tracker connection is configured.",
        remedy="Open Connections and add a ticket tracker connection, then run the wizard again.",
    )


def _source_host_requirement_stop(status: ReferenceStackRequirementStatus) -> ReferenceStackStopState:
    if status.source_host_team_private:
        return ReferenceStackStopState(
            code="first_run.reference_stack.source_host_connection_team_private",
            sentence="The only active source host connection is team-private and cannot be used by the organisation-wide wizard.",
            remedy="Open Connections and add an organisation-wide source host connection, then run the wizard again.",
        )
    if status.source_host_capability_missing:
        return ReferenceStackStopState(
            code="first_run.reference_stack.connection_capability_missing",
            sentence="The connected source host does not provide the required capabilities.",
            remedy="Reconnect a supported source host on the Connections page, then run the wizard again.",
        )
    return ReferenceStackStopState(
        code="first_run.reference_stack.source_host_connection_missing",
        sentence="No active source host connection is configured.",
        remedy="Open Connections and add a source host connection, then run the wizard again.",
    )


def _model_routing_requirement_stop(_status: ReferenceStackRequirementStatus) -> ReferenceStackStopState:
    return ReferenceStackStopState(
        code="first_run.reference_stack.model_routing_missing",
        sentence="No active model backend is configured.",
        remedy="Open Model routing and activate a model backend, then run the wizard again.",
    )


def _environment_profile_requirement_stop(status: ReferenceStackRequirementStatus) -> ReferenceStackStopState:
    if status.environment_profile_team_private:
        return ReferenceStackStopState(
            code="first_run.reference_stack.execution_environment_team_private",
            sentence="The only active runner environment profile is team-private and cannot be used by the organisation-wide wizard.",
            remedy="Open Runners and create or enable an organisation-wide runner environment profile, then run the wizard again.",
        )
    return ReferenceStackStopState(
        code="first_run.reference_stack.execution_environment_missing",
        sentence="No runner environment profile is configured.",
        remedy="Open Runners and create or enable a runner environment profile, then run the wizard again.",
    )


def _environment_ready_requirement_stop(status: ReferenceStackRequirementStatus) -> ReferenceStackStopState:
    sentence = "The configured runner environment is not ready to accept a run."
    reason = status.environment_not_ready_reason
    if reason:
        sentence = f"{sentence[:-1]}: {reason.rstrip('.')}."
    remedy = status.environment_not_ready_remedy or "Open Runners and configure a usable execution environment, then run the wizard again."
    return ReferenceStackStopState(
        code="first_run.reference_stack.execution_environment_not_ready",
        sentence=sentence,
        remedy=remedy,
    )


def reference_stack_requirement_stop(status: ReferenceStackRequirementStatus) -> ReferenceStackStopState | None:
    """The single stop state for the first unmet dispatch requirement, or None."""
    if not status.tracker_present:
        return _tracker_requirement_stop(status)
    if not status.source_host_present:
        return _source_host_requirement_stop(status)
    if not status.model_routing_present:
        return _model_routing_requirement_stop(status)
    if not status.environment_profile_present:
        return _environment_profile_requirement_stop(status)
    if not status.environment_ready:
        return _environment_ready_requirement_stop(status)
    return None


def reference_stack_requirements_status(requirements: ReferenceStackRunRequirements) -> ReferenceStackRequirementStatus:
    """Project the resolved run requirements onto the shared requirement status."""
    tracker_present = requirements.tracker is not None
    source_host_present = requirements.source_host is not None
    profile_present = requirements.environment_profile_id is not None
    return ReferenceStackRequirementStatus(
        tracker_present=tracker_present,
        source_host_present=source_host_present,
        model_routing_present=bool(requirements.active_model_backends),
        environment_profile_present=profile_present,
        environment_ready=profile_present and requirements.environment_ready,
        tracker_team_private=not tracker_present and requirements.tracker_team_private,
        tracker_capability_missing=not tracker_present and requirements.tracker_capability_missing,
        source_host_team_private=not source_host_present and requirements.source_host_team_private,
        source_host_capability_missing=not source_host_present and requirements.source_host_capability_missing,
        environment_profile_team_private=not profile_present and requirements.environment_profile_team_private,
        environment_not_ready_reason=requirements.environment_not_ready_reason,
        environment_not_ready_remedy=requirements.environment_not_ready_remedy,
    )


def _stop_refused_error(stop: ReferenceStackStopState) -> ReferenceStackRunRefusedError:
    return ReferenceStackRunRefusedError(code=stop.code, message=stop.sentence, remedy=stop.remedy)


def _step_provenance(records: Sequence[ProvenanceRecord]) -> list[ProvenanceRecord]:
    return list(records)


def _observed_record(field: str, value: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.OBSERVED, value=value)


def _derived_record(field: str, value: str, *, method: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.DERIVED, value=value, method=method)


def _reported_record(field: str, value: str, *, author: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.REPORTED, value=value, author=author)


def _unavailable_record(field: str, *, reason: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.UNAVAILABLE, reason=reason)


def _connection_issue_clause(role: str, *, team_private: bool, capability_missing: bool) -> str:
    if team_private:
        return f"the only active {role} connection is team-private and cannot be used by the organisation-wide wizard"
    if capability_missing:
        return f"the connected {role} does not provide the required capabilities"
    return f"no active {role} connection is configured in this organisation"


def _connection_remedy_action(role: str, *, team_private: bool, capability_missing: bool) -> str:
    if team_private:
        return f"add an organisation-wide {role} connection"
    if capability_missing:
        return f"reconnect a supported {role}"
    return f"add a {role} connection"


def _connections_step(facts: ConnectionsFacts) -> ReferenceStackStep:
    has_tracker = bool(facts.tracker_connectors)
    has_source_host = bool(facts.source_host_connectors)
    tracker_label = ", ".join(_connector_label(kind) for kind in facts.tracker_connectors)
    source_host_label = ", ".join(_connector_label(kind) for kind in facts.source_host_connectors)
    tracker_clause = _connection_issue_clause(
        _TRACKER_UNKNOWN_AUTHOR,
        team_private=facts.tracker_team_private,
        capability_missing=facts.tracker_capability_missing,
    )
    source_host_clause = _connection_issue_clause(
        "source host",
        team_private=facts.source_host_team_private,
        capability_missing=facts.source_host_capability_missing,
    )
    tracker_action = _connection_remedy_action(
        _TRACKER_UNKNOWN_AUTHOR,
        team_private=facts.tracker_team_private,
        capability_missing=facts.tracker_capability_missing,
    )
    source_host_action = _connection_remedy_action(
        "source host",
        team_private=facts.source_host_team_private,
        capability_missing=facts.source_host_capability_missing,
    )
    if has_tracker and has_source_host:
        state: StepState = "ready"
        summary = f"A ticket tracker ({tracker_label}) and a source host ({source_host_label}) are connected."
        remedy = None
    elif has_tracker:
        state = "needs_setup"
        summary = f"A ticket tracker ({tracker_label}) is connected, but {source_host_clause}."
        remedy = f"Open Connections and {source_host_action}, then run the wizard again."
    elif has_source_host:
        state = "needs_setup"
        summary = f"A source host ({source_host_label}) is connected, but {tracker_clause}."
        remedy = f"Open Connections and {tracker_action}, then run the wizard again."
    else:
        state = "needs_setup"
        summary = f"Neither a ticket tracker nor a source host is usable yet: {tracker_clause}, and {source_host_clause}."
        remedy = f"Open Connections, {tracker_action} and {source_host_action}, then run the wizard again."
    provenance = [
        _observed_record("connections.tracker_configured", tracker_label) if has_tracker else _unavailable_record("connections.tracker_configured", reason=f"{tracker_clause[0].upper()}{tracker_clause[1:]}."),
        _observed_record("connections.source_host_configured", source_host_label) if has_source_host else _unavailable_record("connections.source_host_configured", reason=f"{source_host_clause[0].upper()}{source_host_clause[1:]}."),
        _derived_record("connections.state", state, method="first_run.reference_stack.connections_state"),
    ]
    return ReferenceStackStep(
        key=STEP_CONNECTIONS,
        label=STEP_LABELS[STEP_CONNECTIONS],
        state=state,
        summary=summary,
        remedy=remedy,
        provenance=_step_provenance(provenance),
    )


def _model_routing_step(facts: ModelRoutingFacts) -> ReferenceStackStep:
    if facts.active_backends:
        state: StepState = "ready"
        names = ", ".join(facts.active_backends)
        summary = f"Active model backends: {names}."
        remedy = None
        backend_provenance = _observed_record(_FIELD_MODEL_ACTIVE_BACKENDS, names)
    elif facts.inactive_backends:
        state = "needs_setup"
        summary = "A model backend exists, but none is active."
        remedy = "Open Model routing and activate a model backend, then run the wizard again."
        backend_provenance = _unavailable_record(_FIELD_MODEL_ACTIVE_BACKENDS, reason="No active model backend is configured in this organisation.")
    else:
        state = "needs_setup"
        summary = "No model backend is configured yet."
        remedy = "Open Model routing and add a model backend, then run the wizard again."
        backend_provenance = _unavailable_record(_FIELD_MODEL_ACTIVE_BACKENDS, reason="No active model backend is configured in this organisation.")
    provenance = [
        _observed_record("model_routing.active_backend_count", str(len(facts.active_backends))),
        backend_provenance,
        _derived_record("model_routing.state", state, method="first_run.reference_stack.model_routing_state"),
    ]
    return ReferenceStackStep(
        key=STEP_MODEL_ROUTING,
        label=STEP_LABELS[STEP_MODEL_ROUTING],
        state=state,
        summary=summary,
        remedy=remedy,
        provenance=_step_provenance(provenance),
    )


def _workspace_rules_step(facts: WorkspaceRulesFacts) -> ReferenceStackStep:
    if facts.drift_state == "in_sync" and facts.compiled_digest:
        state: StepState = "ready"
        summary = "The compiled rule artefact is in sync with the repository source."
        remedy = None
    elif facts.compiled_digest is None:
        state = "needs_setup"
        summary = "No compiled rule artefact is recorded for this organisation."
        remedy = "Open Workspace rules and compile the repository rule source into a read-only artefact, then run the wizard again."
    else:
        state = "needs_setup"
        label = (facts.drift_state or "compiled_stale").replace("_", " ")
        detail = f" ({facts.drift_detail})" if facts.drift_detail else ""
        summary = f"The compiled rule artefact is not in sync with the repository source: {label}{detail}."
        remedy = _DRIFT_REMEDIES.get(facts.drift_state or "", "Open Workspace rules and recompile the rule artefact, then run the wizard again.")
    provenance = [
        _observed_record("workspace_rules.repository_source_files", str(facts.source_file_count)),
        _reported_record("workspace_rules.compiled_artefact_digest", facts.compiled_digest, author=facts.author) if facts.compiled_digest else _unavailable_record("workspace_rules.compiled_artefact_digest", reason="No compiled rule artefact is recorded for this organisation."),
        _derived_record("workspace_rules.drift_state", facts.drift_state or "not_evaluated", method="rules_projection.detect_drift"),
    ]
    return ReferenceStackStep(
        key=STEP_WORKSPACE_RULES,
        label=STEP_LABELS[STEP_WORKSPACE_RULES],
        state=state,
        summary=summary,
        remedy=remedy,
        provenance=_step_provenance(provenance),
    )


def _execution_environment_step(facts: ExecutionEnvironmentFacts) -> ReferenceStackStep:
    readiness = facts.readiness
    if facts.profile_name is None:
        state: StepState = "needs_setup"
        summary = "No runner environment profile is recorded in this organisation."
        remedy = readiness.fix or "Open Runners and create a runner environment profile, then run the wizard again."
        profile_provenance = _unavailable_record(_FIELD_EXECUTION_PROFILE, reason="No runner environment profile is recorded in this organisation.")
    elif readiness.state == "ready":
        state = "ready"
        summary = f"Runner environment profile {facts.profile_name} is ready."
        remedy = None
        profile_provenance = _observed_record(_FIELD_EXECUTION_PROFILE, facts.profile_name)
    elif readiness.state == "not_ready":
        state = "needs_setup"
        summary = f"Runner environment profile {facts.profile_name} is not ready: {readiness.reason or 'not configured'}."
        remedy = readiness.fix
        profile_provenance = _observed_record(_FIELD_EXECUTION_PROFILE, facts.profile_name)
    else:
        state = "unavailable"
        summary = f"Runner environment profile {facts.profile_name} readiness is not verified yet: {readiness.reason or 'no fresh probe'}."
        remedy = readiness.fix
        profile_provenance = _observed_record(_FIELD_EXECUTION_PROFILE, facts.profile_name)
    runner_provenance = _observed_record("execution_environment.runner", readiness.runner) if readiness.runner else _unavailable_record("execution_environment.runner", reason=readiness.reason or "Runner readiness did not name a runner.")
    provenance = [
        profile_provenance,
        runner_provenance,
        _derived_record("execution_environment.readiness_state", readiness.state, method="first_run.resolve_runner_readiness"),
    ]
    return ReferenceStackStep(
        key=STEP_EXECUTION_ENVIRONMENT,
        label=STEP_LABELS[STEP_EXECUTION_ENVIRONMENT],
        state=state,
        summary=summary,
        remedy=remedy,
        provenance=_step_provenance(provenance),
    )


def _components_step(manifest: VersionManifest) -> ReferenceStackStep:
    present = [component.name for component in manifest.components if component.status == "present"]
    pending = [component.name for component in manifest.components if component.status != "present"]
    stack = next((entry for entry in manifest.supported_stacks if entry.id == manifest.reference_stack.stack_tuple), None)
    stack_status = stack.status if stack is not None else "not_yet_supported"
    router = manifest.farna_router
    if present and not pending and router.status == "present":
        state: StepState = "ready"
    else:
        state = "needs_setup"
    pending_names = [*pending]
    if router.status != "present":
        pending_names.append(router.name)
    tuple_name = stack.name if stack is not None else manifest.reference_stack.stack_tuple
    if pending_names:
        summary = f"{len(present)} components are present, {len(pending_names)} are pending, and the {tuple_name} stack tuple is recorded as {stack_status.replace('_', ' ')}."
        remedy = "Review the pending components on the Components page."
    else:
        summary = f"All {len(present)} components are present and the {tuple_name} stack tuple is recorded as {stack_status.replace('_', ' ')}."
        remedy = None
    router_digest_provenance = _observed_record("components.farna_router_digest", router.digest) if router.digest else _unavailable_record("components.farna_router_digest", reason="The bundled router component is not yet pinned by digest in the pinned version manifest.")
    provenance = [
        _observed_record("components.present_count", str(len(present))),
        _reported_record("components.stack_tuple_status", stack_status, author="version-manifest"),
        router_digest_provenance,
        _derived_record("components.state", state, method="first_run.reference_stack.components_state"),
    ]
    return ReferenceStackStep(
        key=STEP_COMPONENTS,
        label=STEP_LABELS[STEP_COMPONENTS],
        state=state,
        summary=summary,
        remedy=remedy,
        provenance=_step_provenance(provenance),
    )


def _preflight_requirement_status(
    connections: ConnectionsFacts,
    model_routing: ModelRoutingFacts,
    execution_environment: ExecutionEnvironmentFacts,
) -> ReferenceStackRequirementStatus:
    tracker_present = bool(connections.tracker_connectors)
    source_host_present = bool(connections.source_host_connectors)
    profile_present = execution_environment.profile_name is not None
    return ReferenceStackRequirementStatus(
        tracker_present=tracker_present,
        source_host_present=source_host_present,
        model_routing_present=bool(model_routing.active_backends),
        environment_profile_present=profile_present,
        environment_ready=profile_present and execution_environment.readiness.state == "ready",
        tracker_team_private=connections.tracker_team_private and not tracker_present,
        tracker_capability_missing=connections.tracker_capability_missing and not tracker_present,
        source_host_team_private=connections.source_host_team_private and not source_host_present,
        source_host_capability_missing=connections.source_host_capability_missing and not source_host_present,
        environment_profile_team_private=execution_environment.team_private and not profile_present,
        environment_not_ready_reason=execution_environment.readiness.reason,
        environment_not_ready_remedy=execution_environment.readiness.fix,
    )


def build_reference_stack_preflight(
    *,
    connections: ConnectionsFacts,
    model_routing: ModelRoutingFacts,
    workspace_rules: WorkspaceRulesFacts,
    execution_environment: ExecutionEnvironmentFacts,
    manifest: VersionManifest | None = None,
) -> ReferenceStackPreflight:
    """Compose the five guided setup steps from the already-read organisation facts."""
    resolved_manifest = manifest if manifest is not None else load_manifest()
    steps = [
        _connections_step(connections),
        _model_routing_step(model_routing),
        _workspace_rules_step(workspace_rules),
        _execution_environment_step(execution_environment),
        _components_step(resolved_manifest),
    ]
    stack = next((entry for entry in resolved_manifest.supported_stacks if entry.id == resolved_manifest.reference_stack.stack_tuple), None)
    stack_status = stack.status if stack is not None else "not_yet_supported"
    stop_state = reference_stack_requirement_stop(_preflight_requirement_status(connections, model_routing, execution_environment))
    return ReferenceStackPreflight(
        stack_tuple=resolved_manifest.reference_stack.stack_tuple,
        stack_status=stack_status,
        packaging_shape=resolved_manifest.ci_matrix.base_cell.packaging_shape,
        ready_to_run=stop_state is None,
        steps=steps,
        stop_state=stop_state,
    )


async def _connector_rows(session: AsyncSession, organisation_id: uuid.UUID) -> list[ConnectorInstance]:
    result = await session.execute(
        select(ConnectorInstance)
        .where(
            ConnectorInstance.organisation_id == organisation_id,
            ConnectorInstance.status == "active",
            ConnectorInstance.deleted_at.is_(None),
        )
        .order_by(ConnectorInstance.created_at.asc(), ConnectorInstance.id.asc())
    )
    return list(result.scalars().all())


def _connector_type_of(row: ConnectorInstance) -> str:
    raw = row.connector_type_id
    return raw.strip().lower() if isinstance(raw, str) else ""


def _connector_usable_by_wizard(row: ConnectorInstance) -> bool:
    return not connector_team_mismatch(
        str(getattr(row, "visibility", "org") or "org"),
        getattr(row, "owner_team_id", None),
        None,
    )


def _profile_usable_by_wizard(profile: EnvironmentProfile) -> bool:
    return not environment_profile_team_mismatch(
        str(getattr(profile, "visibility", "org") or "org"),
        getattr(profile, "owner_team_id", None),
        None,
    )


def _model_backend_usable_by_wizard(row: ModelBackend) -> bool:
    return not model_backend_team_mismatch(
        str(getattr(row, "visibility", "org") or "org"),
        getattr(row, "owner_team_id", None),
        None,
    )


def _usable_model_backend_rows(rows: Sequence[ModelBackend]) -> list[ModelBackend]:
    return [row for row in rows if _model_backend_usable_by_wizard(row)]


def _wizard_usable_profiles(profiles: Sequence[EnvironmentProfile]) -> list[EnvironmentProfile]:
    return [profile for profile in profiles if _profile_usable_by_wizard(profile)]


def _resolved_connector(row: ConnectorInstance, allowed_type: str) -> ResolvedConnector:
    raw_ops = getattr(row, "allowed_operations", None)
    operations = tuple(str(item) for item in raw_ops) if isinstance(raw_ops, list | tuple) else ()
    return ResolvedConnector(
        instance_id=row.id,
        connector_type_id=allowed_type,
        allowed_operations=operations,
        visibility=str(getattr(row, "visibility", "org") or "org"),
    )


def _connector_survey(
    rows: Sequence[ConnectorInstance],
    allowed_types: tuple[str, ...],
    *,
    binding_builder: ConnectorBindingBuilder,
) -> tuple[tuple[str, ...], bool, bool]:
    allowed = {kind.lower() for kind in allowed_types}
    found: set[str] = set()
    team_private = False
    capability_missing = False
    for row in rows:
        kind = _connector_type_of(row)
        if kind not in allowed:
            continue
        if not _connector_usable_by_wizard(row):
            team_private = True
            continue
        resolved = _resolved_connector(row, kind)
        if binding_builder(kind, resolved.surface()) is None:
            capability_missing = True
            continue
        found.add(kind)
    return tuple(sorted(found)), team_private, capability_missing


async def _model_backend_rows(session: AsyncSession, organisation_id: uuid.UUID) -> list[ModelBackend]:
    result = await session.execute(select(ModelBackend).where(ModelBackend.organisation_id == organisation_id).order_by(ModelBackend.name.asc(), ModelBackend.id.asc()))
    return list(result.scalars().all())


async def _active_environment_profiles(session: AsyncSession, organisation_id: uuid.UUID) -> list[EnvironmentProfile]:
    result = await session.execute(
        select(EnvironmentProfile)
        .where(
            EnvironmentProfile.organisation_id == organisation_id,
            EnvironmentProfile.deleted_at.is_(None),
            EnvironmentProfile.status == "active",
        )
        .order_by(EnvironmentProfile.name.asc(), EnvironmentProfile.id.asc())
    )
    return list(result.scalars().all())


async def _workspace_rules_facts(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    view_builder: WorkspaceRulesViewBuilder,
) -> WorkspaceRulesFacts:
    row = await load_workspace_rules(session, organisation_id=organisation_id)
    view = view_builder(
        repository_url=getattr(row, "repository_url", None),
        repository_ref=getattr(row, "repository_ref", None),
        source_files=getattr(row, "source_files", None),
        compiled_artefact=getattr(row, "compiled_artefact", None),
        compiled_artefact_digest=getattr(row, "compiled_artefact_digest", None),
        pinned_digest=getattr(row, "pinned_digest", None),
        compiled_at=getattr(row, "compiled_at", None),
    )
    drift = view.get("drift") if isinstance(view, Mapping) else None
    drift_mapping = drift if isinstance(drift, Mapping) else {}
    compiled = view.get("compiled_artefact") if isinstance(view, Mapping) else None
    compiled_mapping = compiled if isinstance(compiled, Mapping) else None
    provenance = view.get("provenance") if isinstance(view, Mapping) else None
    author = str(provenance.get("author")) if isinstance(provenance, Mapping) and provenance.get("author") else "rules-projection"
    source_files = getattr(row, "source_files", None)
    source_count = len(source_files) if isinstance(source_files, Mapping) else 0
    return WorkspaceRulesFacts(
        source_file_count=source_count,
        drift_state=str(drift_mapping.get("state")) if drift_mapping.get("state") is not None else None,
        drift_detail=str(drift_mapping.get("detail")) if drift_mapping.get("detail") else None,
        compiled_digest=str(compiled_mapping.get("digest")) if compiled_mapping is not None and compiled_mapping.get("digest") else None,
        author=author,
    )


def _profile_readiness(
    profile: EnvironmentProfile,
    *,
    engine_configured: bool,
    probe_rows: Sequence[RunnerProbeCache],
    now: datetime,
    configured_providers: Sequence[str],
) -> RunnerReadiness:
    provider_type = (profile.provider_type or "").strip().lower()
    configured = {name.strip().lower() for name in configured_providers}
    if provider_type == "local_docker":
        return RunnerReadiness(
            state="not_ready",
            runner=profile.name,
            reason=_REASON_LOCAL_DOCKER_NOT_DISPATCHABLE,
            fix=_FIX_LOCAL_DOCKER_NOT_DISPATCHABLE,
        )
    if provider_type == "runner_docker":
        docker_configured = engine_configured and "runner_docker" in configured
        return resolve_runner_readiness(
            engine_configured=docker_configured,
            runner_profiles=[profile],
            probe_rows=probe_rows,
            now=now,
            configured_providers=(),
        )
    if provider_type == "e2b":
        selected_providers: tuple[str, ...] = ("e2b",) if "e2b" in configured else ()
        return resolve_runner_readiness(
            engine_configured=False,
            runner_profiles=[profile],
            probe_rows=probe_rows,
            now=now,
            configured_providers=selected_providers,
        )
    if provider_type == "kubernetes":
        selected_providers = ("kubernetes",) if "kubernetes" in configured else ()
        return resolve_runner_readiness(
            engine_configured=False,
            runner_profiles=[profile],
            probe_rows=probe_rows,
            now=now,
            configured_providers=selected_providers,
        )
    return resolve_runner_readiness(
        engine_configured=False,
        runner_profiles=[profile],
        probe_rows=probe_rows,
        now=now,
        configured_providers=(),
    )


def _select_execution_environment(
    profiles: Sequence[EnvironmentProfile],
    *,
    engine_configured: bool,
    probe_rows: Sequence[RunnerProbeCache],
    now: datetime,
    configured_providers: Sequence[str],
) -> tuple[EnvironmentProfile | None, RunnerReadiness]:
    if not profiles:
        readiness = resolve_runner_readiness(
            engine_configured=engine_configured,
            runner_profiles=[],
            probe_rows=probe_rows,
            now=now,
            configured_providers=configured_providers,
        )
        return None, readiness
    preference = {provider: index for index, provider in enumerate(_PROFILE_PROVIDER_PREFERENCE)}
    ordered = sorted(profiles, key=lambda profile: (preference.get(profile.provider_type, len(preference)), profile.name or "", str(profile.id)))
    candidates = [
        (
            profile,
            _profile_readiness(
                profile,
                engine_configured=engine_configured,
                probe_rows=probe_rows,
                now=now,
                configured_providers=configured_providers,
            ),
        )
        for profile in ordered
    ]
    for profile, readiness in candidates:
        if readiness.state == "ready":
            return profile, readiness
    return candidates[0]


async def load_reference_stack_preflight(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    engine_configured: bool,
    workspace_rules_view_builder: WorkspaceRulesViewBuilder,
    now: datetime | None = None,
    manifest: VersionManifest | None = None,
) -> ReferenceStackPreflight:
    """Read the organisation facts and build the five-step wizard preflight."""
    observed_at = now or datetime.now(UTC)
    resolved_manifest = manifest if manifest is not None else load_manifest()
    connector_rows = await _connector_rows(session, organisation_id)
    model_rows = await _model_backend_rows(session, organisation_id)
    all_profiles = await _active_environment_profiles(session, organisation_id)
    profiles = _wizard_usable_profiles(all_profiles)
    probe_rows = await list_runner_probe_cache(session, org_id=organisation_id)
    preferred_profile, readiness = _select_execution_environment(
        profiles,
        engine_configured=engine_configured,
        probe_rows=probe_rows,
        now=observed_at,
        configured_providers=configured_runner_providers(),
    )
    usable_model_rows = _usable_model_backend_rows(model_rows)
    active_backend_names = tuple(row.name for row in usable_model_rows if row.status == "active")
    inactive_backend_names = tuple(row.name for row in usable_model_rows if row.status != "active")
    tracker_connectors, tracker_team_private, tracker_capability_missing = _connector_survey(
        connector_rows,
        TRACKER_BINDING_IDENTIFIERS,
        binding_builder=build_configured_tracker_binding,
    )
    source_host_connectors, source_host_team_private, source_host_capability_missing = _connector_survey(
        connector_rows,
        SOURCE_HOST_BINDING_IDENTIFIERS,
        binding_builder=build_configured_source_host_binding,
    )
    return build_reference_stack_preflight(
        connections=ConnectionsFacts(
            tracker_connectors=tracker_connectors,
            source_host_connectors=source_host_connectors,
            tracker_team_private=tracker_team_private,
            source_host_team_private=source_host_team_private,
            tracker_capability_missing=tracker_capability_missing,
            source_host_capability_missing=source_host_capability_missing,
        ),
        model_routing=ModelRoutingFacts(
            active_backends=active_backend_names,
            inactive_backends=inactive_backend_names,
        ),
        workspace_rules=await _workspace_rules_facts(session, organisation_id, view_builder=workspace_rules_view_builder),
        execution_environment=ExecutionEnvironmentFacts(
            profile_name=preferred_profile.name if preferred_profile is not None else None,
            readiness=readiness,
            team_private=preferred_profile is None and any(not _profile_usable_by_wizard(profile) for profile in all_profiles),
        ),
        manifest=resolved_manifest,
    )


def _select_connector(
    rows: Sequence[ConnectorInstance],
    allowed_types: tuple[str, ...],
    *,
    binding_builder: ConnectorBindingBuilder,
) -> tuple[ResolvedConnector | None, bool]:
    capability_missing = False
    for allowed in allowed_types:
        for row in rows:
            if _connector_type_of(row) != allowed:
                continue
            if not _connector_usable_by_wizard(row):
                continue
            resolved = _resolved_connector(row, allowed)
            if binding_builder(allowed, resolved.surface()) is None:
                capability_missing = True
                continue
            return resolved, False
    return None, capability_missing


async def resolve_reference_stack_run_requirements(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    engine_configured: bool = False,
    configured_providers: Sequence[str] | None = None,
    now: datetime | None = None,
) -> ReferenceStackRunRequirements:
    """Resolve the configured connectors, model routing and environment profile."""
    observed_at = now or datetime.now(UTC)
    providers = tuple(configured_providers) if configured_providers is not None else configured_runner_providers()
    rows = await _connector_rows(session, organisation_id)
    profiles = await _active_environment_profiles(session, organisation_id)
    model_rows = await _model_backend_rows(session, organisation_id)
    usable_profiles = _wizard_usable_profiles(profiles)
    probe_rows = await list_runner_probe_cache(session, org_id=organisation_id)
    preferred_profile, readiness = _select_execution_environment(
        usable_profiles,
        engine_configured=engine_configured,
        probe_rows=probe_rows,
        now=observed_at,
        configured_providers=providers,
    )
    tracker, tracker_capability_missing = _select_connector(
        rows,
        TRACKER_BINDING_IDENTIFIERS,
        binding_builder=build_configured_tracker_binding,
    )
    source_host, source_host_capability_missing = _select_connector(
        rows,
        SOURCE_HOST_BINDING_IDENTIFIERS,
        binding_builder=build_configured_source_host_binding,
    )
    tracker_team_private = tracker is None and any(_connector_type_of(row) in TRACKER_BINDING_IDENTIFIERS and not _connector_usable_by_wizard(row) for row in rows)
    source_host_team_private = source_host is None and any(_connector_type_of(row) in SOURCE_HOST_BINDING_IDENTIFIERS and not _connector_usable_by_wizard(row) for row in rows)
    environment_profile_team_private = preferred_profile is None and any(not _profile_usable_by_wizard(profile) for profile in profiles)
    environment_ready = preferred_profile is not None and readiness.state == "ready"
    active_backends = tuple(row.name for row in _usable_model_backend_rows(model_rows) if row.status == "active")
    return ReferenceStackRunRequirements(
        tracker=tracker,
        source_host=source_host,
        environment_profile_id=preferred_profile.id if preferred_profile is not None else None,
        active_model_backends=active_backends,
        tracker_team_private=tracker_team_private,
        source_host_team_private=source_host_team_private,
        tracker_capability_missing=tracker_capability_missing,
        source_host_capability_missing=source_host_capability_missing,
        environment_profile_team_private=environment_profile_team_private,
        environment_ready=environment_ready,
        environment_not_ready_reason=None if environment_ready else readiness.reason,
        environment_not_ready_remedy=None if environment_ready else readiness.fix,
    )


def _require_tracker_connection(requirements: ReferenceStackRunRequirements) -> ResolvedConnector:
    if requirements.tracker is not None:
        return requirements.tracker
    stop = _tracker_requirement_stop(reference_stack_requirements_status(requirements))
    raise _stop_refused_error(stop)


def _require_source_host_connection(requirements: ReferenceStackRunRequirements) -> ResolvedConnector:
    if requirements.source_host is not None:
        return requirements.source_host
    stop = _source_host_requirement_stop(reference_stack_requirements_status(requirements))
    raise _stop_refused_error(stop)


def _require_model_routing(requirements: ReferenceStackRunRequirements) -> None:
    if requirements.active_model_backends:
        return
    stop = _model_routing_requirement_stop(reference_stack_requirements_status(requirements))
    raise _stop_refused_error(stop)


def _require_environment_profile(requirements: ReferenceStackRunRequirements) -> uuid.UUID:
    if requirements.environment_profile_id is not None:
        return requirements.environment_profile_id
    stop = _environment_profile_requirement_stop(reference_stack_requirements_status(requirements))
    raise _stop_refused_error(stop)


def _require_environment_ready(requirements: ReferenceStackRunRequirements) -> None:
    if requirements.environment_ready:
        return
    stop = _environment_ready_requirement_stop(reference_stack_requirements_status(requirements))
    raise _stop_refused_error(stop)


def check_reference_stack_run_requirements(
    requirements: ReferenceStackRunRequirements,
) -> tuple[ResolvedConnector, ResolvedConnector, uuid.UUID]:
    """Fail closed with a named error and remedy when a required input is missing."""
    tracker = _require_tracker_connection(requirements)
    source_host = _require_source_host_connection(requirements)
    _require_model_routing(requirements)
    environment_profile_id = _require_environment_profile(requirements)
    _require_environment_ready(requirements)
    return tracker, source_host, environment_profile_id


def build_receipt_provenance(
    *,
    run_id: uuid.UUID,
    ticket_ref: str,
    repository: str,
    stack_tuple: str,
    outcome: str,
    outcome_method: str,
    branch_name: str,
    pull_request_url: str | None,
    ticket_title: str | None,
    tracker_author: str,
    snapshot_identity: ReferenceStackSnapshotIdentity,
    policy_decisions: Sequence[ReferenceStackPolicyDecision],
) -> list[ProvenanceRecord]:
    """Build the receipt's per-field provenance; every class stays distinct."""
    records: list[ProvenanceRecord] = [
        _observed_record("run_id", str(run_id)),
        _observed_record("ticket_ref", ticket_ref),
        _observed_record("repository", repository),
        _reported_record("stack_tuple", stack_tuple, author="version-manifest"),
        _observed_record("pull_request_url", pull_request_url) if pull_request_url else _unavailable_record("pull_request_url", reason="The source host did not record a pull request URL for this run."),
        _derived_record("branch_name", branch_name, method=METHOD_BRANCH_NAME),
        _derived_record("outcome", outcome, method=outcome_method),
        _observed_record("snapshot_identity.run_id", snapshot_identity.run_id) if snapshot_identity.run_id else _unavailable_record("snapshot_identity.run_id", reason="The run snapshot record carries no owning run id."),
        _observed_record("snapshot_identity.minted_at", snapshot_identity.minted_at) if snapshot_identity.minted_at else _unavailable_record("snapshot_identity.minted_at", reason="The run snapshot record carries no mint timestamp."),
        _derived_record("snapshot_identity.snapshot_digest", snapshot_identity.snapshot_digest, method=METHOD_SNAPSHOT_DIGEST),
        _observed_record(
            "policy_decisions",
            ", ".join(f"{decision.action}:{decision.outcome}" for decision in policy_decisions),
        )
        if policy_decisions
        else _unavailable_record("policy_decisions", reason="No policy decision was recorded for this run."),
        _reported_record("ticket_title", ticket_title, author=tracker_author.strip() or _TRACKER_UNKNOWN_AUTHOR) if ticket_title else _unavailable_record("ticket_title", reason="The ticket tracker returned no ticket title."),
        _unavailable_record("model_served_identity", reason="This governed ticket-to-PR run makes no model call, so no served model identity is observed."),
    ]
    return records


async def _load_delivery(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    ticket_ref: str,
    repository: str,
) -> TicketToPrDelivery | None:
    result = await session.execute(
        select(TicketToPrDelivery).where(
            TicketToPrDelivery.organisation_id == organisation_id,
            TicketToPrDelivery.ticket_ref == ticket_ref,
            TicketToPrDelivery.repository == repository,
        )
    )
    return result.scalar_one_or_none()


async def _load_run_stack_tuple(session: AsyncSession, *, organisation_id: uuid.UUID, run_id: uuid.UUID) -> str:
    result = await session.execute(
        select(Run).where(
            Run.organisation_id == organisation_id,
            Run.id == run_id,
        )
    )
    run = result.scalar_one_or_none()
    payload = getattr(run, "input_payload", None)
    stack_tuple = payload.get(_WIZARD_INPUT_PAYLOAD_STACK_TUPLE_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(stack_tuple, str) or not stack_tuple.strip():
        raise ReferenceStackRunRefusedError(
            code=_CODE_RECEIPT_UNAVAILABLE,
            message="The governed run record does not carry the reference stack tuple it was minted with.",
            remedy="Re-run the wizard to mint a new governed run, then read its receipt.",
        )
    return stack_tuple


async def _load_receipt(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    organisation_id: uuid.UUID,
    tracker_author: str,
) -> ReferenceStackReceipt:
    delivery_result = await session.execute(
        select(TicketToPrDelivery).where(
            TicketToPrDelivery.organisation_id == organisation_id,
            TicketToPrDelivery.first_run_id == run_id,
        )
    )
    delivery = delivery_result.scalar_one_or_none()
    if delivery is None:
        raise ReferenceStackRunRefusedError(
            code=_CODE_RECEIPT_UNAVAILABLE,
            message="The governed run has no recorded delivery yet.",
            remedy="Wait for the run to finish, then run the wizard again to read its receipt.",
        )
    stack_tuple = await _load_run_stack_tuple(session, organisation_id=organisation_id, run_id=run_id)
    snapshots = await load_run_binding_snapshot_in_session(session, org_id=organisation_id, run_id=run_id)
    if snapshots is None:
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.snapshot_missing",
            message="The governed run has no pinned snapshot record.",
            remedy="Re-run the wizard to mint a new governed run with its snapshot.",
        )
    rendered = render_binding_snapshot_payload(snapshots) or {}
    raw_identity = rendered.get("snapshot_identity")
    identity_mapping = raw_identity if isinstance(raw_identity, Mapping) else {}
    run_id_value = identity_mapping.get("run_id")
    minted_at_value = identity_mapping.get("minted_at")
    snapshot_identity = ReferenceStackSnapshotIdentity(
        run_id=str(run_id_value) if run_id_value else None,
        minted_at=str(minted_at_value) if minted_at_value else None,
        snapshot_digest=str(identity_mapping.get("snapshot_digest") or ""),
    )
    decision_rows = (
        (
            await session.execute(
                select(PolicyDecisionRecord)
                .where(
                    PolicyDecisionRecord.organisation_id == organisation_id,
                    PolicyDecisionRecord.subject == f"run:{run_id}",
                )
                .order_by(PolicyDecisionRecord.created_at.asc(), PolicyDecisionRecord.action.asc())
            )
        )
        .scalars()
        .all()
    )
    policy_decisions = [
        ReferenceStackPolicyDecision(
            decision_id=str(row.id),
            action=row.action,
            outcome=row.outcome,
            reason=row.reason,
            policy_bundle_id=row.policy_bundle_id,
            policy_bundle_version=row.policy_bundle_version,
            policy_bundle_digest=row.policy_bundle_digest,
        )
        for row in decision_rows
    ]
    evidence = await read_ticket_to_pr_evidence(session, organisation_id=organisation_id, run_id=run_id)
    dedupe_evidence = evidence.get(DEDUPE_OUTCOME_EVIDENCE_KEY)
    raw_outcome = dedupe_evidence.get("outcome") if isinstance(dedupe_evidence, Mapping) else None
    if isinstance(raw_outcome, str) and raw_outcome:
        outcome = raw_outcome
        outcome_method = METHOD_DEDUPE_LOOKUP
    else:
        outcome = delivery.status
        outcome_method = METHOD_DELIVERY_STATUS
    ticket_title = _ticket_title_from_linkage(delivery.ticket_linkage_evidence)
    provenance = build_receipt_provenance(
        run_id=run_id,
        ticket_ref=delivery.ticket_ref,
        repository=delivery.repository,
        stack_tuple=stack_tuple,
        outcome=outcome,
        outcome_method=outcome_method,
        branch_name=delivery.branch_name,
        pull_request_url=delivery.pull_request_url,
        ticket_title=ticket_title,
        tracker_author=tracker_author,
        snapshot_identity=snapshot_identity,
        policy_decisions=policy_decisions,
    )
    return ReferenceStackReceipt(
        outcome=outcome,
        ticket_ref=delivery.ticket_ref,
        repository=delivery.repository,
        stack_tuple=stack_tuple,
        snapshot_identity=snapshot_identity,
        policy_decisions=policy_decisions,
        per_field_provenance=provenance,
    )


def _ticket_title_from_linkage(linkage_evidence: Mapping[str, Any] | None) -> str | None:
    if not isinstance(linkage_evidence, Mapping):
        return None
    raw_records = linkage_evidence.get("provenance")
    if not isinstance(raw_records, list):
        return None
    for record in raw_records:
        if isinstance(record, Mapping) and record.get("field") == "ticket_title":
            value = record.get("value")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


async def _get_or_create_wizard_pipeline(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    account_id: uuid.UUID,
) -> Pipeline:
    result = await session.execute(
        select(Pipeline).where(
            Pipeline.organisation_id == organisation_id,
            Pipeline.name == WIZARD_PIPELINE_NAME,
            Pipeline.deleted_at.is_(None),
        )
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        if existing.visibility != "org" or existing.owner_team_id is not None:
            raise ReferenceStackRunRefusedError(
                code="first_run.reference_stack.wizard_pipeline_conflict",
                message="A pipeline named First-run governed ticket to PR already exists and is not organisation-wide.",
                remedy="Rename or delete the existing pipeline, then run the wizard again.",
            )
        if existing.archived_at is not None:
            raise ReferenceStackRunRefusedError(
                code="first_run.reference_stack.wizard_pipeline_archived",
                message="The First-run governed ticket to PR pipeline is archived.",
                remedy="Restore or rename the archived pipeline, then run the wizard again.",
            )
        if not existing.run_enabled:
            raise ReferenceStackRunRefusedError(
                code="first_run.reference_stack.wizard_pipeline_paused",
                message="The First-run governed ticket to PR pipeline is paused.",
                remedy="Re-enable the pipeline on the Pipelines page, then run the wizard again.",
            )
        return existing
    # ADR 077 §10: pipeline create requires an explicit workspace. The wizard
    # is org-scoped, so resolve the org's Default workspace explicitly instead
    # of relying on a hidden CRUD fallback.
    workspace = await ensure_default_workspace(session, org_id=organisation_id, created_by=account_id)
    try:
        return await create_pipeline(
            session,
            org_id=organisation_id,
            name=WIZARD_PIPELINE_NAME,
            account_id=account_id,
            visibility="org",
            workspace_id=workspace.id,
            description="Pipeline that records the first-run wizard's governed ticket-to-PR run.",
        )
    except IntegrityError as exc:
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.wizard_pipeline_conflict",
            message="A pipeline named First-run governed ticket to PR already exists and cannot be used by the wizard.",
            remedy="Rename or delete the existing pipeline, then run the wizard again.",
        ) from exc


async def _create_wizard_snapshot(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    account_id: uuid.UUID,
    environment_profile_id: uuid.UUID,
) -> PipelineSnapshot:
    version_result = await session.execute(
        select(func.max(PipelineSnapshot.snapshot_version)).where(
            PipelineSnapshot.organisation_id == organisation_id,
            PipelineSnapshot.pipeline_id == pipeline_id,
        )
    )
    next_version = int(version_result.scalar_one_or_none() or 0) + 1
    snapshot = PipelineSnapshot(
        organisation_id=organisation_id,
        pipeline_id=pipeline_id,
        snapshot_version=next_version,
        account_id=account_id,
        environment_profile_id=environment_profile_id,
        graph_json={"nodes": [], "edges": []},
        connector_bindings_json=[],
        schema_pins_json=[],
        prompt_pins_json=[],
        model_backend_pins_json=[],
        config_json={},
        run_context_defaults={},
        version_kind="run",
        created_kind="run",
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


async def _create_wizard_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    account_id: uuid.UUID,
    ticket_ref: str,
    ticket_kind: str,
    repository: str,
    stack_tuple: str,
    environment_profile_id: uuid.UUID,
    tracker_binding: Any,
    source_host_binding: Any,
) -> uuid.UUID:
    def _resolver(_connectors: tuple[dict[str, Any], ...]) -> tuple[Any, Any]:
        return tracker_binding, source_host_binding

    async with _serialise_wizard_setup(session_factory, organisation_id=organisation_id), background_session(organisation_id, session_factory=session_factory) as session:
        pipeline = await _get_or_create_wizard_pipeline(session, organisation_id=organisation_id, account_id=account_id)
        snapshot = await _create_wizard_snapshot(
            session,
            organisation_id=organisation_id,
            pipeline_id=pipeline.id,
            account_id=account_id,
            environment_profile_id=environment_profile_id,
        )
        try:
            run = await create_run(
                session,
                org_id=organisation_id,
                pipeline_id=pipeline.id,
                snapshot_id=snapshot.id,
                trigger_type="manual",
                input_payload={
                    "ticket_ref": ticket_ref,
                    "repository": repository,
                    "first_run_wizard": True,
                    _WIZARD_INPUT_PAYLOAD_STACK_TUPLE_KEY: stack_tuple,
                },
                account_id=account_id,
                work_item_refs=[{"kind": ticket_kind, "ref": ticket_ref}],
                connector_binding_resolver=_resolver,
            )
        except (UnboundSlotError, BindingRefusedError) as exc:
            raise ReferenceStackRunRefusedError(
                code="first_run.reference_stack.execution_environment_unavailable",
                message="The configured execution environment cannot accept this run.",
                remedy="Open Runners and configure a usable execution environment, then run the wizard again.",
            ) from exc
        await update_run_status(session, run.id, "running")
        return run.id


def repository_probe_declined_error(result: RepositoryProbeResult) -> ReferenceStackRunRefusedError:
    """The named refusal for a repository the stack probe declines."""
    assert result.reason is not None
    stack_label = result.stack_name or result.stack_id
    return ReferenceStackRunRefusedError(
        code=_CODE_REPOSITORY_PROBE_DECLINED,
        message=result.reason,
        remedy=f"Point the wizard at a repository that matches the {stack_label} stack, then run the wizard again.",
    )


def require_reference_stack_repository_probe(
    repository_path: str,
    *,
    base_root: str | None = None,
    manifest: VersionManifest | None = None,
) -> RepositoryProbeResult:
    """Probe the repository for the reference stack; a decline stops setup before any run."""
    resolved_manifest = manifest if manifest is not None else load_manifest()
    result = probe_repository_path(
        resolved_manifest.reference_stack.stack_tuple,
        repository_path,
        base_root=base_root,
    )
    if result.outcome is not ProbeOutcome.PASS:
        raise repository_probe_declined_error(result)
    return result


def _normalise_reference_stack_run_inputs(
    *,
    ticket_ref: str,
    ticket_kind: str,
    repository: str,
    base_branch: str,
) -> tuple[str, str, str]:
    normalised_ticket = ticket_ref.strip()
    normalised_repository = repository.strip()
    normalised_base = base_branch.strip()
    if not normalised_ticket:
        raise ReferenceStackRunRefusedError(
            code=_CODE_INVALID_INPUT,
            message="A ticket reference is required.",
            remedy="Enter a ticket reference such as FAR-123, then run the wizard again.",
        )
    try:
        canonical_ticket = canonicalise_ref(ticket_kind, normalised_ticket)
        branch_name_for_ticket(canonical_ticket)
    except (TicketToPrInputError, ValueError) as exc:
        raise ReferenceStackRunRefusedError(
            code=_CODE_INVALID_INPUT,
            message="The ticket reference cannot be used for a governed run.",
            remedy="Enter a ticket reference such as FAR-123, then run the wizard again.",
        ) from exc
    normalised_ticket = canonical_ticket
    if not normalised_repository:
        raise ReferenceStackRunRefusedError(
            code=_CODE_INVALID_INPUT,
            message="A repository is required.",
            remedy="Enter a repository such as owner/repo, then run the wizard again.",
        )
    if not normalised_base:
        raise ReferenceStackRunRefusedError(
            code=_CODE_INVALID_INPUT,
            message="A base branch is required.",
            remedy="Enter a base branch such as main, then run the wizard again.",
        )
    return normalised_ticket, normalised_repository, normalised_base


def _reference_stack_lock_keys(*, organisation_id: uuid.UUID, ticket_ref: str, repository: str) -> tuple[int, int]:
    digest = hashlib.md5(
        f"{organisation_id}:{ticket_ref}:{repository}".encode(),
        usedforsecurity=False,
    ).digest()
    return int.from_bytes(digest[:4], "big", signed=True), int.from_bytes(digest[4:8], "big", signed=True)


def _wizard_setup_lock_keys(*, organisation_id: uuid.UUID) -> tuple[int, int]:
    digest = hashlib.md5(
        f"{organisation_id}:first_run_wizard_setup".encode(),
        usedforsecurity=False,
    ).digest()
    return int.from_bytes(digest[:4], "big", signed=True), int.from_bytes(digest[4:8], "big", signed=True)


def _postgres_lock_bind(session_factory: async_sessionmaker[AsyncSession]) -> Any | None:
    kw = getattr(session_factory, "kw", None)
    if not isinstance(kw, Mapping):
        return None
    bind = kw.get("bind")
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return None
    return bind


@asynccontextmanager
async def _advisory_lock(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    key1: int,
    key2: int,
) -> AsyncIterator[None]:
    bind = _postgres_lock_bind(session_factory)
    if bind is None:
        yield
        return
    async with bind.connect() as lock_conn:
        await lock_conn.execute(
            text("SELECT pg_advisory_lock(:key1, :key2)"),
            {"key1": key1, "key2": key2},
        )
        await lock_conn.commit()
        try:
            yield
        finally:
            await lock_conn.execute(
                text("SELECT pg_advisory_unlock(:key1, :key2)"),
                {"key1": key1, "key2": key2},
            )
            await lock_conn.commit()


@asynccontextmanager
async def _serialise_reference_stack_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    ticket_ref: str,
    repository: str,
) -> AsyncIterator[None]:
    key1, key2 = _reference_stack_lock_keys(
        organisation_id=organisation_id,
        ticket_ref=ticket_ref,
        repository=repository,
    )
    async with _advisory_lock(session_factory, key1=key1, key2=key2):
        yield


@asynccontextmanager
async def _serialise_wizard_setup(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
) -> AsyncIterator[None]:
    key1, key2 = _wizard_setup_lock_keys(organisation_id=organisation_id)
    async with _advisory_lock(session_factory, key1=key1, key2=key2):
        yield


async def _terminalise_reference_stack_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    status: str,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> None:
    from farna.core.cost_controller.finalize import finalize_cost

    async with background_session(organisation_id, session_factory=session_factory) as session:
        await finalize_cost(
            session,
            run_id=run_id,
            org_id=organisation_id,
            status=status,
            segment_node_token_usage=None,
            segment_completed_node_outputs=None,
            node_type_map={},
            error_code=error_code,
            error_detail=error_detail,
            is_terminal=True,
        )


async def _load_delivery_identity(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    ticket_ref: str,
    repository: str,
) -> tuple[str | None, uuid.UUID | None]:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        existing = await _load_delivery(
            session,
            organisation_id=organisation_id,
            ticket_ref=ticket_ref,
            repository=repository,
        )
    if existing is None:
        return None, None
    return existing.status, existing.first_run_id


async def _resolve_or_create_wizard_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    account_id: uuid.UUID,
    ticket_ref: str,
    ticket_kind: str,
    repository: str,
    stack_tuple: str,
    environment_profile_id: uuid.UUID,
    tracker_binding: Any,
    source_host_binding: Any,
    existing_status: str | None,
    existing_first_run_id: uuid.UUID | None,
) -> tuple[uuid.UUID, bool]:
    if existing_first_run_id is not None:
        return existing_first_run_id, False
    if existing_status is not None:
        raise ReferenceStackRunRefusedError(
            code=_CODE_RECEIPT_UNAVAILABLE,
            message="The recorded delivery has no linked governed run.",
            remedy="Ask an administrator to check the wizard delivery record, then run the wizard again.",
        )
    run_id = await _create_wizard_run(
        session_factory,
        organisation_id=organisation_id,
        account_id=account_id,
        ticket_ref=ticket_ref,
        ticket_kind=ticket_kind,
        repository=repository,
        stack_tuple=stack_tuple,
        environment_profile_id=environment_profile_id,
        tracker_binding=tracker_binding,
        source_host_binding=source_host_binding,
    )
    return run_id, True


async def _execute_and_terminalise_wizard_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    created_new_run: bool,
    tracker: TrackerPort,
    source_host: SourceHostPort,
    repository: str,
    base_branch: str,
) -> None:
    try:
        outcome = await execute_governed_ticket_to_pr(
            session_factory,
            organisation_id=organisation_id,
            run_id=run_id,
            tracker=tracker,
            source_host=source_host,
            repository=repository,
            base_branch=base_branch,
            policy_gate=TicketToPrPolicyGate.default(),
        )
    except Exception as exc:
        error_code = str(getattr(exc, "error_code", _WIZARD_RUN_FAILED_ERROR_CODE) or _WIZARD_RUN_FAILED_ERROR_CODE)
        try:
            await _terminalise_reference_stack_run(
                session_factory,
                organisation_id=organisation_id,
                run_id=run_id,
                status="failed",
                error_code=error_code,
                error_detail=str(exc),
            )
        except Exception:
            _log.warning("first_run.reference_stack.run_terminalise_failed run=%s", run_id, exc_info=True)
        raise
    if outcome.dedupe_outcome == DEDUPE_OUTCOME_PENDING:
        if created_new_run:
            await _terminalise_reference_stack_run(
                session_factory,
                organisation_id=organisation_id,
                run_id=run_id,
                status="failed",
                error_code="first_run.reference_stack.delivery_pending",
                error_detail="Another execution is completing the delivery for this ticket and repository.",
            )
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.delivery_pending",
            message="The governed run for this ticket and repository is still being completed by another request.",
            remedy="Wait for it to finish, then run the wizard again to read the receipt.",
        )
    await _terminalise_reference_stack_run(
        session_factory,
        organisation_id=organisation_id,
        run_id=run_id,
        status="complete",
    )


@dataclass(frozen=True)
class ReferenceStackBindings:
    """Configured tracker and source-host connections for a wizard run."""

    tracker: Any
    source_host: Any


async def execute_reference_stack_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    account_id: uuid.UUID,
    ticket_ref: str,
    ticket_kind: str,
    repository: str,
    base_branch: str,
    tracker: TrackerPort,
    source_host: SourceHostPort,
    tracker_author: str,
    environment_profile_id: uuid.UUID,
    bindings: ReferenceStackBindings,
    manifest: VersionManifest | None = None,
) -> ReferenceStackReceipt:
    """Execute or replay the one governed ticket-to-PR run for the wizard."""
    resolved_manifest = manifest if manifest is not None else load_manifest()
    normalised_ticket, normalised_repository, normalised_base = _normalise_reference_stack_run_inputs(
        ticket_ref=ticket_ref,
        ticket_kind=ticket_kind,
        repository=repository,
        base_branch=base_branch,
    )
    async with _serialise_reference_stack_run(
        session_factory,
        organisation_id=organisation_id,
        ticket_ref=normalised_ticket,
        repository=normalised_repository,
    ):
        existing_status, existing_first_run_id = await _load_delivery_identity(
            session_factory,
            organisation_id=organisation_id,
            ticket_ref=normalised_ticket,
            repository=normalised_repository,
        )
        resolved_run_id, created_new_run = await _resolve_or_create_wizard_run(
            session_factory,
            organisation_id=organisation_id,
            account_id=account_id,
            ticket_ref=normalised_ticket,
            ticket_kind=ticket_kind,
            repository=normalised_repository,
            stack_tuple=resolved_manifest.reference_stack.stack_tuple,
            environment_profile_id=environment_profile_id,
            tracker_binding=bindings.tracker,
            source_host_binding=bindings.source_host,
            existing_status=existing_status,
            existing_first_run_id=existing_first_run_id,
        )
        if existing_status != DELIVERY_STATUS_COMPLETED:
            await _execute_and_terminalise_wizard_run(
                session_factory,
                organisation_id=organisation_id,
                run_id=resolved_run_id,
                created_new_run=created_new_run,
                tracker=tracker,
                source_host=source_host,
                repository=normalised_repository,
                base_branch=normalised_base,
            )
        async with background_session(organisation_id, session_factory=session_factory) as session:
            return await _load_receipt(
                session,
                run_id=resolved_run_id,
                organisation_id=organisation_id,
                tracker_author=tracker_author,
            )


__all__ = [
    "STEP_COMPONENTS",
    "STEP_CONNECTIONS",
    "STEP_EXECUTION_ENVIRONMENT",
    "STEP_LABELS",
    "STEP_MODEL_ROUTING",
    "STEP_WORKSPACE_RULES",
    "WIZARD_PIPELINE_NAME",
    "ConnectionsFacts",
    "ExecutionEnvironmentFacts",
    "ModelRoutingFacts",
    "ReferenceStackBindings",
    "ReferenceStackPolicyDecision",
    "ReferenceStackPreflight",
    "ReferenceStackReceipt",
    "ReferenceStackRunRefusedError",
    "ReferenceStackRunRequirements",
    "ReferenceStackSnapshotIdentity",
    "ReferenceStackStep",
    "ReferenceStackStopState",
    "ResolvedConnector",
    "WorkspaceRulesFacts",
    "build_receipt_provenance",
    "build_reference_stack_preflight",
    "check_reference_stack_run_requirements",
    "execute_reference_stack_run",
    "load_reference_stack_preflight",
    "reference_stack_requirement_stop",
    "require_reference_stack_repository_probe",
    "resolve_reference_stack_run_requirements",
]
