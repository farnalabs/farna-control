"""Unit tests for the ``diff_policy`` check type in the CheckEngine.

Covers pass/fail policy arms, executable-risk surfacing, fail-closed missing
inputs (no resolved changed set, malformed config), observed-over-reported
evaluation, and both the sync and async engine entry points.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from farna.core.check_engine import (
    CheckBlockedError,
    CheckDefinition,
    CheckEngine,
    CheckType,
)
from farna.core.check_engine.changed_sets import (
    ChangedSet,
    resolve_changed_set,
)
from farna.core.check_engine.typed_judge.envelope import JudgeOutcome


def _def(config: dict[str, Any] | None = None, *, failure_behaviour: str = "warn") -> CheckDefinition:
    return CheckDefinition(
        id=uuid4(),
        org_id=uuid4(),
        name="diff-policy",
        check_type=CheckType.DIFF_POLICY,
        config=config if config is not None else {},
        failure_behaviour=failure_behaviour,  # type: ignore[arg-type]
        node_id="node-1",
    )


def _resolved_observed(*files: str):
    return resolve_changed_set(observed=ChangedSet.observed(list(files)))


def _resolved_reported(*files: str):
    return resolve_changed_set(reported=ChangedSet.reported(list(files)))


class TestDiffPolicyEvaluationArms:
    def test_clean_set_passes_and_surfaces_counts(self) -> None:
        result = CheckEngine().evaluate(
            {"changed_files": ["src/a.py"]},
            _def({"allow": ["src/**"]}),
            changed_set=_resolved_observed("src/a.py", "src/b.py"),
        )
        assert result.passed is True
        assert result.outcome is JudgeOutcome.PASS
        assert result.score == 1.0
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.evaluated_provenance == "observed"
        assert "provenance=observed" in result.detail
        assert "evaluated=2" in result.detail

    def test_forbidden_path_fails(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({"forbidden": ["infra/**"]}),
            changed_set=_resolved_observed("src/a.py", "infra/db.py"),
        )
        assert result.passed is False
        assert result.outcome is JudgeOutcome.FAIL
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.forbidden_matches == ("infra/db.py",)
        assert "forbidden=1" in result.detail

    def test_deny_glob_fails(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({"deny": ["**/*.secret"]}),
            changed_set=_resolved_observed("creds.secret"),
        )
        assert result.passed is False
        assert "denied=1" in result.detail

    def test_allow_list_rejects_path_outside_it(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({"allow": ["src/**"]}),
            changed_set=_resolved_observed("docs/readme.md"),
        )
        assert result.passed is False
        assert "disallowed=1" in result.detail

    def test_risk_input_is_surfaced_but_passes_by_default(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({}),
            changed_set=_resolved_observed(".github/workflows/ci.yml"),
        )
        assert result.passed is True
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.risk_inputs == (".github/workflows/ci.yml",)
        assert "risk_inputs=['.github/workflows/ci.yml']" in result.detail

    def test_risk_input_fails_when_agent_config_is_violation(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({"agent_config_is_violation": True}),
            changed_set=_resolved_observed("CLAUDE.md"),
        )
        assert result.passed is False
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.risk_inputs == ("CLAUDE.md",)

    def test_observed_set_is_evaluated_over_reported(self) -> None:
        resolved = resolve_changed_set(
            observed=ChangedSet.observed(["infra/secret.py"]),
            reported=ChangedSet.reported(["src/a.py"]),
        )
        result = CheckEngine().evaluate(
            {"changed_files": ["src/a.py"]},
            _def({"forbidden": ["infra/**"]}),
            changed_set=resolved,
        )
        assert result.passed is False
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.evaluated_provenance == "observed"

    def test_reported_fallback_records_reported_provenance(self) -> None:
        result = CheckEngine().evaluate(
            {},
            _def({"allow": ["src/**"]}),
            changed_set=_resolved_reported("src/a.py"),
        )
        assert result.passed is True
        assert "provenance=reported" in result.detail


class TestDiffPolicyFailsClosed:
    def test_no_resolved_changed_set_fails_closed_as_error(self) -> None:
        result = CheckEngine().evaluate_result({}, _def({}))
        assert result.passed is False
        assert result.outcome is JudgeOutcome.ERROR
        assert result.score is None
        assert "no resolved changed set" in result.detail

    def test_malformed_config_fails_closed_as_error(self) -> None:
        result = CheckEngine().evaluate_result({}, _def({"deny": "**/*.secret"}), changed_set=_resolved_observed("src/a.py"))
        assert result.passed is False
        assert result.outcome is JudgeOutcome.ERROR
        assert result.score is None
        assert "malformed" in result.detail

    def test_block_behaviour_raises_when_policy_fails(self) -> None:
        with pytest.raises(CheckBlockedError):
            CheckEngine().evaluate(
                {},
                _def({"forbidden": ["infra/**"]}, failure_behaviour="block"),
                changed_set=_resolved_observed("infra/db.py"),
            )


class TestDiffPolicyAsyncPath:
    async def test_async_entry_point_delegates_with_changed_set(self) -> None:
        result = await CheckEngine().evaluate_result_async(
            {},
            _def({"forbidden": ["infra/**"]}),
            changed_set=_resolved_observed("infra/db.py"),
        )
        assert result.passed is False
        assert result.diff_policy_outcome is not None
        assert result.diff_policy_outcome.forbidden_matches == ("infra/db.py",)


class TestDiffPolicyWriteValidation:
    def test_valid_diff_policy_config_is_accepted(self) -> None:
        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        assert validate_diff_policy_request(check_type="diff_policy", config_json={"allow": ["src/**"]}) is None

    def test_malformed_diff_policy_config_is_rejected_with_422(self) -> None:
        from fastapi import HTTPException

        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        with pytest.raises(HTTPException) as exc_info:
            validate_diff_policy_request(check_type="diff_policy", config_json={"deny": "**/*.secret"})
        assert exc_info.value.status_code == 422
        assert "diff_policy" in str(exc_info.value.detail)

    def test_other_check_types_are_not_validated_as_diff_policy(self) -> None:
        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        assert validate_diff_policy_request(check_type="regex", config_json={"deny": "not-a-list-is-fine-here"}) is None

    def test_none_config_is_treated_as_empty_policy(self) -> None:
        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        assert validate_diff_policy_request(check_type="diff_policy", config_json=None) is None

    def test_unknown_config_keys_are_rejected_with_422(self) -> None:
        from fastapi import HTTPException

        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        with pytest.raises(HTTPException) as exc_info:
            validate_diff_policy_request(check_type="diff_policy", config_json={"forbiden": ["infra/**"]})
        assert exc_info.value.status_code == 422
        assert "unknown key" in str(exc_info.value.detail)

    def test_non_object_config_is_rejected_with_422(self) -> None:
        from fastapi import HTTPException

        from farna.core.check_engine.check_definition_write import validate_diff_policy_request

        with pytest.raises(HTTPException) as exc_info:
            validate_diff_policy_request(check_type="diff_policy", config_json=["allow"])
        assert exc_info.value.status_code == 422
        assert "must be an object" in str(exc_info.value.detail)
