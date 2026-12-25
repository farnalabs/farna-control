"""Mutation-gate coverage for the onboarding-job policy check in GraphValidator.

The policy contract tests live in ``tests/unit/core/onboarding_jobs``; these
tests sit in the ``tests/unit/graph_validator`` selection so the diff-mutation
gate sees the check itself and the ``validate_definition``, ``validate`` and
``validate_for_run`` call sites that forward the pipeline config into it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from farna.core.graph_validator import GraphValidator, ValidationResult
from tests.unit.graph_validator._helpers import codes_of, session_returning, snapshot

_VALID_GRAPH: dict[str, Any] = {"nodes": [{"id": "A"}], "edges": []}
_INVALID_POLICY: dict[str, Any] = {
    "onboarding_job": {
        "job": "review-a-pr",
        "credential_scopes": ["pr.review", "push"],
    }
}


def _snapshot_with_config(config: Any) -> Any:
    snap = snapshot(_VALID_GRAPH, created_at=datetime(2026, 12, 1, tzinfo=UTC))
    snap.config_json = config
    return snap


def test_policy_check_reports_error_code_and_reason() -> None:
    result = ValidationResult()
    GraphValidator._check_onboarding_job_policy(_INVALID_POLICY, result)
    assert result.is_valid is False
    assert len(result.issues) == 1
    issue = result.issues[0]
    assert issue.code == "ONBOARDING_JOB_POLICY_INVALID"
    assert "credential_scope_exceeded" in issue.message


async def test_validate_definition_rejects_invalid_onboarding_policy() -> None:
    result = await GraphValidator().validate_definition(
        _VALID_GRAPH,
        session_returning([]),
        pipeline_config=_INVALID_POLICY,
    )
    assert not result.is_valid
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)


async def test_validate_rejects_invalid_onboarding_policy_from_snapshot() -> None:
    result = await GraphValidator().validate(
        _snapshot_with_config(_INVALID_POLICY),
        session_returning([]),
    )
    assert not result.is_valid
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)


async def test_validate_for_run_rejects_invalid_onboarding_policy_from_snapshot() -> None:
    result = await GraphValidator().validate_for_run(
        _snapshot_with_config(_INVALID_POLICY),
        {},
        session_returning([]),
    )
    assert not result.is_valid
    assert "ONBOARDING_JOB_POLICY_INVALID" in codes_of(result)
