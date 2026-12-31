"""WIZ-03/WIZ-04 stop-state contract for the first-run reference stack wizard.

Each unmet dispatch requirement maps to exactly one failure code, one sentence
and a named remedy, and the same stop state drives the preflight response and
the run refusal. A declined repository probe refuses the run with the named
decline reason before any requirement resolution or run creation happens.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from farna.core.first_run.readiness import RunnerReadiness
from farna.core.first_run.reference_stack_wizard import (
    ConnectionsFacts,
    ExecutionEnvironmentFacts,
    ModelRoutingFacts,
    ReferenceStackRunRefusedError,
    ReferenceStackRunRequirements,
    ResolvedConnector,
    WorkspaceRulesFacts,
    build_reference_stack_preflight,
    check_reference_stack_run_requirements,
    require_reference_stack_repository_probe,
)

_FIXTURE_REPOSITORY = Path(__file__).resolve().parents[2] / "fixtures" / "python_uv_pytest_repository"
_ADVISORY = "python-workspace-rules"
_DIGEST = "sha256:" + "b" * 64
_DOCKER_PROFILE = "Bundled Runner (Docker)"


def _connector(kind: str) -> ResolvedConnector:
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


def _ready_runner() -> RunnerReadiness:
    return RunnerReadiness(state="ready", runner=_DOCKER_PROFILE, reason=None, fix=None)


def _default_connections(connections: ConnectionsFacts | None = None) -> ConnectionsFacts:
    if connections is not None:
        return connections
    return ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=("github",))


def _ready_facts(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "connections": _default_connections(overrides.get("connections")),
        "model_routing": overrides.get("model_routing", ModelRoutingFacts(active_backends=("Primary",), inactive_backends=())),
        "workspace_rules": WorkspaceRulesFacts(
            source_file_count=2,
            drift_state="in_sync",
            drift_detail="digests match",
            compiled_digest=_DIGEST,
            author=_ADVISORY,
        ),
        "execution_environment": overrides.get(
            "execution_environment",
            ExecutionEnvironmentFacts(profile_name=_DOCKER_PROFILE, readiness=_ready_runner()),
        ),
    }
    return values


@dataclass(frozen=True)
class RequirementCase:
    case_id: str
    requirement_overrides: dict[str, Any]
    facts_overrides: dict[str, Any]
    expected_code: str
    expected_sentence: str
    expected_remedy: str


_DEFAULT_ENV_REMEDY = "Open Runners and configure a usable execution environment, then run the wizard again."
_TRACKER_MISSING = RequirementCase(
    case_id="tracker-missing",
    requirement_overrides={"tracker": None},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=(), source_host_connectors=("github",))},
    expected_code="first_run.reference_stack.tracker_connection_missing",
    expected_sentence="No active ticket tracker connection is configured.",
    expected_remedy="Open Connections and add a ticket tracker connection, then run the wizard again.",
)
_TRACKER_TEAM_PRIVATE = RequirementCase(
    case_id="tracker-team-private",
    requirement_overrides={"tracker": None, "tracker_team_private": True},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=(), source_host_connectors=("github",), tracker_team_private=True)},
    expected_code="first_run.reference_stack.tracker_connection_team_private",
    expected_sentence="The only active ticket tracker connection is team-private and cannot be used by the organisation-wide wizard.",
    expected_remedy="Open Connections and add an organisation-wide ticket tracker connection, then run the wizard again.",
)
_TRACKER_CAPABILITY = RequirementCase(
    case_id="tracker-capability-missing",
    requirement_overrides={"tracker": None, "tracker_capability_missing": True},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=(), source_host_connectors=("github",), tracker_capability_missing=True)},
    expected_code="first_run.reference_stack.connection_capability_missing",
    expected_sentence="The connected ticket tracker does not provide the required capabilities.",
    expected_remedy="Reconnect a supported ticket tracker on the Connections page, then run the wizard again.",
)
_SOURCE_HOST_MISSING = RequirementCase(
    case_id="source-host-missing",
    requirement_overrides={"source_host": None},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=())},
    expected_code="first_run.reference_stack.source_host_connection_missing",
    expected_sentence="No active source host connection is configured.",
    expected_remedy="Open Connections and add a source host connection, then run the wizard again.",
)
_SOURCE_HOST_TEAM_PRIVATE = RequirementCase(
    case_id="source-host-team-private",
    requirement_overrides={"source_host": None, "source_host_team_private": True},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=(), source_host_team_private=True)},
    expected_code="first_run.reference_stack.source_host_connection_team_private",
    expected_sentence="The only active source host connection is team-private and cannot be used by the organisation-wide wizard.",
    expected_remedy="Open Connections and add an organisation-wide source host connection, then run the wizard again.",
)
_SOURCE_HOST_CAPABILITY = RequirementCase(
    case_id="source-host-capability-missing",
    requirement_overrides={"source_host": None, "source_host_capability_missing": True},
    facts_overrides={"connections": ConnectionsFacts(tracker_connectors=("linear",), source_host_connectors=(), source_host_capability_missing=True)},
    expected_code="first_run.reference_stack.connection_capability_missing",
    expected_sentence="The connected source host does not provide the required capabilities.",
    expected_remedy="Reconnect a supported source host on the Connections page, then run the wizard again.",
)
_MODEL_ROUTING_MISSING = RequirementCase(
    case_id="model-routing-missing",
    requirement_overrides={"active_model_backends": ()},
    facts_overrides={"model_routing": ModelRoutingFacts(active_backends=(), inactive_backends=())},
    expected_code="first_run.reference_stack.model_routing_missing",
    expected_sentence="No active model backend is configured.",
    expected_remedy="Open Model routing and activate a model backend, then run the wizard again.",
)
_ENVIRONMENT_MISSING = RequirementCase(
    case_id="environment-profile-missing",
    requirement_overrides={"environment_profile_id": None},
    facts_overrides={
        "execution_environment": ExecutionEnvironmentFacts(
            profile_name=None,
            readiness=RunnerReadiness(state="not_ready", runner=None, reason=None, fix=None),
        ),
    },
    expected_code="first_run.reference_stack.execution_environment_missing",
    expected_sentence="No runner environment profile is configured.",
    expected_remedy="Open Runners and create or enable a runner environment profile, then run the wizard again.",
)
_ENVIRONMENT_TEAM_PRIVATE = RequirementCase(
    case_id="environment-profile-team-private",
    requirement_overrides={"environment_profile_id": None, "environment_profile_team_private": True},
    facts_overrides={
        "execution_environment": ExecutionEnvironmentFacts(
            profile_name=None,
            readiness=RunnerReadiness(state="not_ready", runner=None, reason=None, fix=None),
            team_private=True,
        ),
    },
    expected_code="first_run.reference_stack.execution_environment_team_private",
    expected_sentence="The only active runner environment profile is team-private and cannot be used by the organisation-wide wizard.",
    expected_remedy="Open Runners and create or enable an organisation-wide runner environment profile, then run the wizard again.",
)
_ENVIRONMENT_NOT_READY = RequirementCase(
    case_id="environment-not-ready",
    requirement_overrides={"environment_ready": False},
    facts_overrides={
        "execution_environment": ExecutionEnvironmentFacts(
            profile_name=_DOCKER_PROFILE,
            readiness=RunnerReadiness(state="not_ready", runner=None, reason=None, fix=None),
        ),
    },
    expected_code="first_run.reference_stack.execution_environment_not_ready",
    expected_sentence="The configured runner environment is not ready to accept a run.",
    expected_remedy=_DEFAULT_ENV_REMEDY,
)
_ENVIRONMENT_NOT_READY_REASON = RequirementCase(
    case_id="environment-not-ready-with-reason",
    requirement_overrides={
        "environment_ready": False,
        "environment_not_ready_reason": "The Docker engine is configured but unreachable.",
        "environment_not_ready_remedy": "Start the Docker engine (or fix its endpoint), then re-check the Runners page.",
    },
    facts_overrides={
        "execution_environment": ExecutionEnvironmentFacts(
            profile_name=_DOCKER_PROFILE,
            readiness=RunnerReadiness(
                state="not_ready",
                runner=_DOCKER_PROFILE,
                reason="The Docker engine is configured but unreachable.",
                fix="Start the Docker engine (or fix its endpoint), then re-check the Runners page.",
            ),
        ),
    },
    expected_code="first_run.reference_stack.execution_environment_not_ready",
    expected_sentence="The configured runner environment is not ready to accept a run: The Docker engine is configured but unreachable.",
    expected_remedy="Start the Docker engine (or fix its endpoint), then re-check the Runners page.",
)

_REQUIREMENT_CASES = (
    _TRACKER_MISSING,
    _TRACKER_TEAM_PRIVATE,
    _TRACKER_CAPABILITY,
    _SOURCE_HOST_MISSING,
    _SOURCE_HOST_TEAM_PRIVATE,
    _SOURCE_HOST_CAPABILITY,
    _MODEL_ROUTING_MISSING,
    _ENVIRONMENT_MISSING,
    _ENVIRONMENT_TEAM_PRIVATE,
    _ENVIRONMENT_NOT_READY,
    _ENVIRONMENT_NOT_READY_REASON,
)


@pytest.mark.parametrize("case", _REQUIREMENT_CASES, ids=lambda case: case.case_id)
def test_each_unmet_dispatch_requirement_yields_one_code_sentence_and_named_remedy(case: RequirementCase) -> None:
    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        check_reference_stack_run_requirements(_ready_requirements(**case.requirement_overrides))

    assert excinfo.value.code == case.expected_code
    assert excinfo.value.message == case.expected_sentence
    assert excinfo.value.remedy == case.expected_remedy
    assert case.expected_sentence.endswith(".")
    assert case.expected_sentence.count(".") == 1
    assert case.expected_remedy

    preflight = build_reference_stack_preflight(**_ready_facts(**case.facts_overrides))

    assert preflight.ready_to_run is False
    assert preflight.stop_state is not None
    assert preflight.stop_state.code == case.expected_code
    assert preflight.stop_state.sentence == case.expected_sentence
    assert preflight.stop_state.remedy == case.expected_remedy


def test_met_requirements_leave_no_stop_state_and_allow_the_run() -> None:
    preflight = build_reference_stack_preflight(**_ready_facts())

    assert preflight.ready_to_run is True
    assert preflight.stop_state is None
    tracker, source_host, profile_id = check_reference_stack_run_requirements(_ready_requirements())
    assert tracker.connector_type_id == "linear"
    assert source_host.connector_type_id == "github"
    assert profile_id is not None


def test_repository_probe_passes_for_a_matching_repository() -> None:
    result = require_reference_stack_repository_probe(str(_FIXTURE_REPOSITORY))

    assert result.outcome.value == "pass"
    assert result.stack_id == "python-uv-pytest"


def test_repository_probe_declines_loudly_for_an_unsupported_repository(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# unrecognised repository", encoding="utf-8")

    with pytest.raises(ReferenceStackRunRefusedError) as excinfo:
        require_reference_stack_repository_probe(str(tmp_path))

    assert excinfo.value.code == "first_run.reference_stack.repository_probe_declined"
    assert "no pyproject.toml" in excinfo.value.message
    assert "Python with uv and pytest" in excinfo.value.remedy
    assert excinfo.value.message.endswith(".")
