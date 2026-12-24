"""Production policy hook: GraphValidator accepts an optional onboarding policy."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from tests.unit.graph_validator._helpers import codes_of, session_returning

from farna.core.graph_validator import GraphValidator, ValidationResult

_VALID_GRAPH: dict[str, Any] = {"nodes": [{"id": "A"}], "edges": []}
_VALID_POLICY = {
    "onboarding_job": {
        "job": "review-a-pr",
        "credential_scopes": ["pr.review"],
    }
}
_INVALID_POLICY = {
    "onboarding_job": {
        "job": "review-a-pr",
        "credential_scopes": ["pr.review", "push"],
    }
}


async def test_pipeline_without_onboarding_policy_has_no_onboarding_issue() -> None:
    result = await GraphValidator().validate_definition(_VALID_GRAPH, session_returning([]))
    assert "ONBOARDING_JOB_POLICY_INVALID" not in codes_of(result)
    assert result.is_valid


async def test_pipeline_with_valid_onboarding_policy_passes() -> None:
    result = await GraphValidator().validate_definition(
        _VALID_GRAPH,
        session_returning([]),
        pipeline_config=_VALID_POLICY,
    )
    assert "ONBOARDING_JOB_POLICY_INVALID" not in codes_of(result)


async def test_pipeline_with_over_scoped_onboarding_policy_is_rejected() -> None:
    result = await GraphValidator().validate_definition(
        _VALID_GRAPH,
        session_returning([]),
        pipeline_config=_INVALID_POLICY,
    )
    assert not result.is_valid
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)
    issue = next(item for item in result.issues if item.code == "ONBOARDING_JOB_POLICY_INVALID")
    assert "credential_scope_exceeded" in issue.message


def test_direct_policy_check_reports_invalid_policy() -> None:
    result = ValidationResult()
    GraphValidator._check_onboarding_job_policy(_INVALID_POLICY, result)
    assert result.is_valid is False
    assert result.issues[0].code == "ONBOARDING_JOB_POLICY_INVALID"


def test_non_mapping_pipeline_config_fails_closed() -> None:
    result = ValidationResult()
    GraphValidator._check_onboarding_job_policy(None, result)
    assert result.is_valid
    rejected = ValidationResult()
    GraphValidator._check_onboarding_job_policy("not-a-mapping", rejected)
    assert not rejected.is_valid
    assert rejected.issues[0].code == "ONBOARDING_JOB_POLICY_INVALID"
    assert "invalid_shape" in rejected.issues[0].message
    snapshot = MagicMock()
    snapshot.graph_json = _VALID_GRAPH
    snapshot.connector_bindings_json = []
    snapshot.model_backend_pins_json = []
    snapshot.environment_profile_id = None
    snapshot.config_json = MagicMock()
    snapshot.created_at = None
    snapshot.pipeline_id = "pipeline"
    snapshot.id = "snapshot"
    import asyncio

    run_result = asyncio.run(GraphValidator().validate_for_run(snapshot, {}, session_returning([])))
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(run_result)


def test_explicit_null_onboarding_job_is_rejected() -> None:
    result = ValidationResult()
    GraphValidator._check_onboarding_job_policy({"onboarding_job": None}, result)
    assert not result.is_valid
    assert result.issues[0].code == "ONBOARDING_JOB_POLICY_INVALID"
    assert "invalid_shape" in result.issues[0].message


async def test_validate_for_run_reads_snapshot_config_json() -> None:
    snapshot = MagicMock()
    snapshot.graph_json = _VALID_GRAPH
    snapshot.connector_bindings_json = []
    snapshot.model_backend_pins_json = []
    snapshot.environment_profile_id = None
    snapshot.config_json = _INVALID_POLICY
    snapshot.created_at = None
    snapshot.pipeline_id = "pipeline"
    snapshot.id = "snapshot"
    result = await GraphValidator().validate_for_run(snapshot, {}, session_returning([]))
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)


async def test_validate_for_run_without_declaration_behaves_as_before() -> None:
    snapshot = MagicMock()
    snapshot.graph_json = _VALID_GRAPH
    snapshot.connector_bindings_json = []
    snapshot.model_backend_pins_json = []
    snapshot.environment_profile_id = None
    snapshot.config_json = {}
    snapshot.created_at = None
    snapshot.pipeline_id = "pipeline"
    snapshot.id = "snapshot"
    result = await GraphValidator().validate_for_run(snapshot, {}, session_returning([]))
    assert "ONBOARDING_JOB_POLICY_INVALID" not in codes_of(result)
    assert result.is_valid


async def test_validate_snapshot_passes_config_json_through_validate_definition() -> None:
    snapshot = MagicMock()
    snapshot.graph_json = _VALID_GRAPH
    snapshot.connector_bindings_json = []
    snapshot.model_backend_pins_json = []
    snapshot.environment_profile_id = None
    snapshot.config_json = _INVALID_POLICY
    result = await GraphValidator().validate(snapshot, session_returning([]))
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)
