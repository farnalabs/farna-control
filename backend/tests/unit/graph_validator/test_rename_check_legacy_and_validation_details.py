"""Regression tests for the Eval -> Check rename validation paths.

Covers the read-both legacy fallbacks (``eval_condition`` / ``eval_name`` /
``eval_definitions``) and the exact error messages and ``node_id`` attribution
on the check-definition validation errors. Those details are part of the
validator's observable contract: callers route the error to a node by
``node_id`` and surface the message to the operator.
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.core.graph_validator import GraphValidator, ValidationIssue, ValidationResult
from farna.core.retry_budget import RETRY_POLICY_MAX_RETRIES
from tests.unit.graph_validator._helpers import codes_of as _codes


def _issue(result: ValidationResult, code: str) -> ValidationIssue:
    return next(issue for issue in result.issues if issue.code == code)


def _hitl_edge(source: str, config: dict[str, Any]) -> dict[str, Any]:
    return {"source": source, "target": "target-node", "type": "normal", "hitl_review_config": config}


def _output_validation(check_definitions: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    ov: dict[str, Any] = {"check_definitions": check_definitions}
    ov.update(extra)
    return ov


def _invalid_type_issue(check_def: dict[str, Any]) -> ValidationIssue:
    result = ValidationResult()
    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)
    return _issue(result, "COMPOSITE_VALIDATION_INVALID_TYPE")


# ---------------------------------------------------------------------------
# HITL check_condition (via conditional-edge validation)
# ---------------------------------------------------------------------------


def test_condition_expressions_reports_hitl_condition_issues_in_result() -> None:
    result = ValidationResult()
    edge = _hitl_edge(
        "gate-node",
        {"check_condition": {"check_name": "crit", "threshold": 2.0, "operator": "gte"}},
    )

    GraphValidator()._check_condition_expressions([edge], result)

    issue = _issue(result, "HITL_CHECK_CONDITION_THRESHOLD_RANGE")
    assert issue.node_id == "gate-node"
    assert issue.message == "Edge from 'gate-node': check_condition.threshold must be between 0.0 and 1.0 (got 2.0)"


def test_legacy_eval_condition_key_is_validated() -> None:
    result = ValidationResult()
    edge = _hitl_edge(
        "legacy-gate",
        {"eval_condition": {"check_name": "legacy", "threshold": "not-a-number", "operator": "gte"}},
    )

    GraphValidator._check_hitl_check_condition(edge, result)

    issue = _issue(result, "HITL_CHECK_CONDITION_INVALID_THRESHOLD")
    assert issue.node_id == "legacy-gate"
    assert issue.message == "Edge from 'legacy-gate': check_condition.threshold must be a number"


def test_legacy_eval_name_fallback_supplies_the_check_name() -> None:
    result = ValidationResult()
    edge = _hitl_edge(
        "legacy-name-gate",
        {"check_condition": {"eval_name": "legacy-check", "threshold": 0.5, "operator": "bogus"}},
    )

    GraphValidator._check_hitl_check_condition(edge, result)

    assert "HITL_CHECK_CONDITION_MISSING_NAME" not in _codes(result)
    issue = _issue(result, "HITL_CHECK_CONDITION_INVALID_OPERATOR")
    assert issue.node_id == "legacy-name-gate"
    assert issue.message is not None
    assert issue.message.startswith("Edge from 'legacy-name-gate': check_condition.operator must be one of ")
    assert issue.message.endswith(" (got 'bogus')")


def test_hitl_threshold_range_error_message_and_node() -> None:
    result = ValidationResult()
    edge = _hitl_edge(
        "range-gate",
        {"check_condition": {"check_name": "crit", "threshold": 1.25, "operator": "gte"}},
    )

    GraphValidator._check_hitl_check_condition(edge, result)

    issue = _issue(result, "HITL_CHECK_CONDITION_THRESHOLD_RANGE")
    assert issue.node_id == "range-gate"
    assert issue.message == "Edge from 'range-gate': check_condition.threshold must be between 0.0 and 1.0 (got 1.25)"


# ---------------------------------------------------------------------------
# Output validation: retries boundary, valid vocabularies, legacy fallback
# ---------------------------------------------------------------------------


def test_output_validation_accepts_five_retries() -> None:
    result = ValidationResult()

    GraphValidator()._check_output_validation("validation-node", _output_validation([], max_validation_retries=5), result)

    assert "COMPOSITE_VALIDATION_RETRIES_RANGE" not in _codes(result)


def test_output_validation_retries_error_message_and_node() -> None:
    result = ValidationResult()

    GraphValidator()._check_output_validation("validation-node", _output_validation([], max_validation_retries=6), result)

    issue = _issue(result, "COMPOSITE_VALIDATION_RETRIES_RANGE")
    assert issue.node_id == "validation-node"
    assert issue.message == "Node 'validation-node': max_validation_retries must be an integer between 0 and 5 (got 6)"


@pytest.mark.parametrize(
    ("check_type", "config"),
    [
        ("regex", {"field": "result", "pattern": "^ok$"}),
        ("json_schema", {"schema": {"type": "object"}}),
        ("model_judge", {}),
        ("human_set", {}),
    ],
)
def test_output_validation_accepts_each_valid_check_type(check_type: str, config: dict[str, Any]) -> None:
    result = ValidationResult()
    check_def = {"id": "e1", "name": "e1", "type": check_type, "failure_behaviour": "retry", "config": config}

    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)

    assert "COMPOSITE_VALIDATION_INVALID_TYPE" not in _codes(result)


@pytest.mark.parametrize("behaviour", ["retry", "block", "warn"])
def test_output_validation_accepts_each_valid_failure_behaviour(behaviour: str) -> None:
    result = ValidationResult()
    check_def = {"id": "e1", "name": "e1", "type": "human_set", "failure_behaviour": behaviour, "config": {}}

    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)

    assert "COMPOSITE_VALIDATION_INVALID_BEHAVIOUR" not in _codes(result)


def test_legacy_eval_definitions_key_is_validated() -> None:
    result = ValidationResult()
    output_validation = {"eval_definitions": [{"id": "legacy-1", "name": "legacy-check", "type": "rubber_stamp"}]}

    GraphValidator()._check_output_validation("validation-node", output_validation, result)

    issue = _issue(result, "COMPOSITE_VALIDATION_INVALID_TYPE")
    assert issue.node_id == "validation-node"


# ---------------------------------------------------------------------------
# Output validation: check label (name / id / index) and node attribution
# ---------------------------------------------------------------------------


def test_invalid_type_message_uses_check_name() -> None:
    issue = _invalid_type_issue({"id": "check-id", "name": "check-name", "type": "rubber_stamp"})

    assert issue.node_id == "validation-node"
    assert issue.message is not None
    assert issue.message.startswith("Node 'validation-node', check 'check-name': type must be one of ")
    assert issue.message.endswith(" (got 'rubber_stamp')")


def test_invalid_type_message_falls_back_to_check_id() -> None:
    issue = _invalid_type_issue({"id": "check-id", "type": "rubber_stamp"})

    assert issue.message is not None
    assert issue.message.startswith("Node 'validation-node', check 'check-id': type must be one of ")


def test_invalid_type_message_falls_back_to_index() -> None:
    issue = _invalid_type_issue({"type": "rubber_stamp"})

    assert issue.message is not None
    assert issue.message.startswith("Node 'validation-node', check '#0': type must be one of ")


def test_invalid_failure_behaviour_message_and_node() -> None:
    result = ValidationResult()
    check_def = {"id": "e1", "name": "check-name", "type": "human_set", "failure_behaviour": "explode"}

    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)

    issue = _issue(result, "COMPOSITE_VALIDATION_INVALID_BEHAVIOUR")
    assert issue.node_id == "validation-node"
    assert issue.message is not None
    assert issue.message.startswith("Node 'validation-node', check 'check-name': failure_behaviour must be one of ")
    assert issue.message.endswith(" (got 'explode')")


# ---------------------------------------------------------------------------
# Sub-check delegation carries the node id and check name through
# ---------------------------------------------------------------------------


def test_output_validation_regex_passes_node_id_and_check_name() -> None:
    result = ValidationResult()
    check_def = {"id": "e1", "name": "check-name", "type": "regex", "config": {}}

    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)

    issue = _issue(result, "COMPOSITE_VALIDATION_REGEX_NO_FIELD")
    assert issue.node_id == "validation-node"
    assert issue.message == "Node 'validation-node', check 'check-name': regex check missing 'field' in config"


def test_output_validation_json_schema_passes_node_id_and_check_name() -> None:
    result = ValidationResult()
    check_def = {"id": "e1", "name": "check-name", "type": "json_schema", "config": {}}

    GraphValidator()._check_output_validation("validation-node", _output_validation([check_def]), result)

    issue = _issue(result, "COMPOSITE_VALIDATION_SCHEMA_MISSING")
    assert issue.node_id == "validation-node"
    assert issue.message == "Node 'validation-node', check 'check-name': json_schema check requires 'schema' or 'schema_ref' in config"


# ---------------------------------------------------------------------------
# Regex check errors: exact message, pattern, type and node attribution
# ---------------------------------------------------------------------------


def test_regex_missing_field_message_and_node() -> None:
    result = ValidationResult()

    GraphValidator()._check_regex_check("regex-node", "check-name", {"pattern": "^ok$"}, result)

    issue = _issue(result, "COMPOSITE_VALIDATION_REGEX_NO_FIELD")
    assert issue.node_id == "regex-node"
    assert issue.message == "Node 'regex-node', check 'check-name': regex check missing 'field' in config"


def test_regex_missing_pattern_message_and_node() -> None:
    result = ValidationResult()

    GraphValidator()._check_regex_check("regex-node", "check-name", {"field": "content"}, result)

    issue = _issue(result, "COMPOSITE_VALIDATION_REGEX_NO_PATTERN")
    assert issue.node_id == "regex-node"
    assert issue.message == "Node 'regex-node', check 'check-name': regex check missing 'pattern' in config"


def test_regex_invalid_pattern_message_and_node() -> None:
    result = ValidationResult()

    GraphValidator()._check_regex_check("regex-node", "check-name", {"field": "content", "pattern": "["}, result)

    issue = _issue(result, "COMPOSITE_VALIDATION_REGEX_INVALID")
    assert issue.node_id == "regex-node"
    assert issue.message is not None
    assert issue.message.startswith("Node 'regex-node', check 'check-name': regex pattern '[' failed to compile: ")


def test_regex_non_string_pattern_message_and_node() -> None:
    result = ValidationResult()

    GraphValidator()._check_regex_check("regex-node", "check-name", {"field": "content", "pattern": 123}, result)

    issue = _issue(result, "COMPOSITE_VALIDATION_REGEX_INVALID_TYPE")
    assert issue.node_id == "regex-node"
    assert issue.message == "Node 'regex-node', check 'check-name': regex pattern must be a string, got int"


# ---------------------------------------------------------------------------
# Pipeline retry_policy errors
# ---------------------------------------------------------------------------


def test_retry_policy_non_object_message() -> None:
    result = ValidationResult()

    GraphValidator.check_retry_policy(["stall"], result)

    issue = _issue(result, "RETRY_POLICY_MALFORMED")
    assert issue.message == f"retry_policy must be an object like {{'on': ['stall','timeout','failure','check_failed'], 'max_retries': 0-{RETRY_POLICY_MAX_RETRIES}}}"


def test_retry_policy_events_must_be_list_of_strings_message() -> None:
    result = ValidationResult()

    GraphValidator.check_retry_policy({"on": "stall"}, result)

    issue = _issue(result, "RETRY_POLICY_MALFORMED")
    assert issue.message == "retry_policy 'on' must be a list of strings from ['stall','timeout','failure','check_failed']"


def test_retry_policy_max_retries_message() -> None:
    result = ValidationResult()

    GraphValidator.check_retry_policy({"on": ["stall"], "max_retries": -1}, result)

    issue = _issue(result, "RETRY_POLICY_MALFORMED")
    assert issue.message == f"retry_policy 'max_retries' must be an integer between 0 and {RETRY_POLICY_MAX_RETRIES}"
