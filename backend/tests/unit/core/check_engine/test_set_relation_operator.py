from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.core.check_engine import CheckBlockedError, CheckDefinition, CheckEngine, CheckType
from farna.core.check_engine.builtin_operators import (
    SET_RELATION_FUNCTION,
    BuiltinOperatorConfigError,
    evaluate_set_relation,
    is_dotted_path,
    resolve_output_field,
    validate_set_relation_config,
)
from farna.core.check_engine.check_definition_write import (
    create_or_update_check,
    validate_builtin_operator_request,
)
from farna.core.check_engine.typed_judge import JudgeErrorCode, JudgeOutcome
from farna.core.check_engine.typed_judge.errors import JUDGE_CONFIGURATION_CODE
from farna.db.models import Base
from farna.db.models.check import Check

_SUBSET_CONFIG = {"left_field": "expected", "right_field": "actual", "relation": "subset"}


def _make_check_def(
    function_config: Any,
    *,
    failure_behaviour: str = "warn",
) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="set-relation-check",
        check_type=CheckType.CUSTOM_FUNCTION,
        config={
            "function": SET_RELATION_FUNCTION,
            "function_config": function_config,
        },
        failure_behaviour=failure_behaviour,
    )


class TestSetRelationCheckEngine:
    def test_set_relation_subset_passes_through_custom_function_check(self) -> None:
        result = CheckEngine().evaluate(
            {"expected": ["a", "b"], "actual": ["b", "a", "c"]},
            _make_check_def(_SUBSET_CONFIG),
        )

        assert result.passed is True
        assert result.outcome is JudgeOutcome.PASS
        assert result.score == 1.0
        assert "subset" in result.detail
        assert "satisfied" in result.detail

    def test_set_relation_subset_fails_when_an_element_is_missing(self) -> None:
        result = CheckEngine().evaluate(
            {"expected": ["a", "b"], "actual": ["a"]},
            _make_check_def(_SUBSET_CONFIG),
        )

        assert result.passed is False
        assert result.outcome is JudgeOutcome.FAIL
        assert result.score == 0.0
        assert "1 missing" in result.detail

    def test_set_relation_equal_passes_and_rejects_a_difference(self) -> None:
        engine = CheckEngine()
        config = {"left_field": "expected", "right_field": "actual", "relation": "equal"}

        passed = engine.evaluate({"expected": ["a", "b"], "actual": ["b", "a"]}, _make_check_def(config))
        failed = engine.evaluate({"expected": ["a"], "actual": ["a", "b"]}, _make_check_def(config))
        failed_left = engine.evaluate({"expected": ["a", "b"], "actual": ["a"]}, _make_check_def(config))

        assert passed.passed is True
        assert "satisfied" in passed.detail
        assert failed.passed is False
        assert "left_only=0" in failed.detail
        assert "right_only=1" in failed.detail
        assert failed_left.passed is False
        assert "left_only=1" in failed_left.detail
        assert "right_only=0" in failed_left.detail

    def test_set_relation_disjoint_passes_and_rejects_an_overlap(self) -> None:
        engine = CheckEngine()
        config = {"left_field": "expected", "right_field": "actual", "relation": "disjoint"}

        passed = engine.evaluate({"expected": ["a"], "actual": ["b"]}, _make_check_def(config))
        failed = engine.evaluate({"expected": ["a"], "actual": ["a", "b"]}, _make_check_def(config))

        assert passed.passed is True
        assert "satisfied" in passed.detail
        assert failed.passed is False
        assert "shared=1" in failed.detail

    def test_set_relation_resolves_nested_dotted_paths(self) -> None:
        config = {"left_field": "nested.expected.items", "right_field": "actual.items", "relation": "subset"}
        result = CheckEngine().evaluate(
            {"nested": {"expected": {"items": [1, 2]}}, "actual": {"items": [1, 2, 3]}},
            _make_check_def(config),
        )

        assert result.passed is True

    def test_set_relation_ignores_order_and_duplicates(self) -> None:
        result = CheckEngine().evaluate(
            {"expected": ["b", "a", "a"], "actual": ["a", "b", "b"]},
            _make_check_def(_SUBSET_CONFIG),
        )

        assert result.passed is True
        assert "2 distinct" in result.detail

    def test_set_relation_evaluates_empty_lists_as_valid_sets(self) -> None:
        engine = CheckEngine()
        equal_config = {"left_field": "expected", "right_field": "actual", "relation": "equal"}
        disjoint_config = {"left_field": "expected", "right_field": "actual", "relation": "disjoint"}

        empty_left_subset = engine.evaluate({"expected": [], "actual": ["a"]}, _make_check_def(_SUBSET_CONFIG))
        empty_right_subset = engine.evaluate({"expected": ["a"], "actual": []}, _make_check_def(_SUBSET_CONFIG))
        both_empty_equal = engine.evaluate({"expected": [], "actual": []}, _make_check_def(equal_config))
        one_empty_equal = engine.evaluate({"expected": [], "actual": ["a"]}, _make_check_def(equal_config))
        empty_disjoint = engine.evaluate({"expected": [], "actual": ["a"]}, _make_check_def(disjoint_config))
        overlap_disjoint = engine.evaluate({"expected": ["a"], "actual": ["a"]}, _make_check_def(disjoint_config))

        assert empty_left_subset.outcome is JudgeOutcome.PASS
        assert empty_right_subset.outcome is JudgeOutcome.FAIL
        assert both_empty_equal.outcome is JudgeOutcome.PASS
        assert one_empty_equal.outcome is JudgeOutcome.FAIL
        assert empty_disjoint.outcome is JudgeOutcome.PASS
        assert overlap_disjoint.outcome is JudgeOutcome.FAIL

    def test_set_relation_compares_canonical_json_values(self) -> None:
        engine = CheckEngine()
        unsupported = engine.evaluate({"expected": [True], "actual": [1]}, _make_check_def(_SUBSET_CONFIG))
        int_vs_float = engine.evaluate({"expected": [1], "actual": [1.0]}, _make_check_def(_SUBSET_CONFIG))
        non_json_number = engine.evaluate({"expected": [float("nan")], "actual": [float("nan")]}, _make_check_def(_SUBSET_CONFIG))
        reordered_object = engine.evaluate(
            {"expected": [{"a": 1, "b": 2}], "actual": [{"b": 2, "a": 1}]},
            _make_check_def(_SUBSET_CONFIG),
        )
        nested_array = engine.evaluate(
            {"expected": [[1, "a"], {"k": [True]}], "actual": [[1, "a"], {"k": [True]}]},
            _make_check_def(_SUBSET_CONFIG),
        )

        assert unsupported.outcome is JudgeOutcome.FAIL
        assert unsupported.score == 0.0
        assert int_vs_float.outcome is JudgeOutcome.FAIL
        assert int_vs_float.score == 0.0
        assert non_json_number.outcome is JudgeOutcome.ERROR
        assert "non-JSON element" in non_json_number.detail
        assert reordered_object.outcome is JudgeOutcome.PASS
        assert nested_array.outcome is JudgeOutcome.PASS

    def test_set_relation_block_gate_blocks_a_failing_relation(self) -> None:
        with pytest.raises(CheckBlockedError) as exc_info:
            CheckEngine().evaluate(
                {"expected": ["a", "b"], "actual": ["a"]},
                _make_check_def(_SUBSET_CONFIG, failure_behaviour="block"),
            )

        assert "not satisfied" in exc_info.value.detail

    def test_set_relation_block_gate_blocks_a_missing_field_error(self) -> None:
        with pytest.raises(CheckBlockedError) as exc_info:
            CheckEngine().evaluate(
                {"expected": ["a"]},
                _make_check_def(_SUBSET_CONFIG, failure_behaviour="block"),
            )

        assert "was not found" in exc_info.value.detail

    def test_explicit_registry_callable_named_set_relation_wins(self) -> None:
        def override(output: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
            return {"passed": True, "score": 1.0, "detail": "registry override"}

        check_def = CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="override",
            check_type=CheckType.CUSTOM_FUNCTION,
            config={
                "function": SET_RELATION_FUNCTION,
                "function_config": _SUBSET_CONFIG,
                "functions": {SET_RELATION_FUNCTION: override},
            },
        )
        result = CheckEngine().evaluate({"expected": ["a"], "actual": ["a"]}, check_def)

        assert result.detail == "registry override"


class TestSetRelationFailClosed:
    @pytest.mark.parametrize(
        ("function_config", "expected_fragment"),
        [
            (None, "configuration must be an object"),
            ({"left_field": "a", "relation": "subset"}, "right_field"),
            ({"left_field": " ", "right_field": "b", "relation": "subset"}, "left_field"),
            ({"left_field": "a..b", "right_field": "b", "relation": "subset"}, "left_field"),
            ({"left_field": "a", "right_field": ".b", "relation": "subset"}, "right_field"),
            ({"left_field": "a", "right_field": "b.", "relation": "subset"}, "right_field"),
            ({"left_field": "a", "right_field": "b", "relation": "superset"}, "relation"),
            ({"left_field": "a", "right_field": "b", "relation": 1}, "relation"),
            ({"left_field": "a", "right_field": "b", "relation": "subset", "extra": True}, "unknown key"),
        ],
        ids=[
            "none-config",
            "missing-right-field",
            "blank-left-field",
            "malformed-left-path",
            "leading-dot-right-path",
            "trailing-dot-right-path",
            "bad-relation",
            "non-string-relation",
            "unknown-key",
        ],
    )
    def test_malformed_config_fails_closed(self, function_config: Any, expected_fragment: str) -> None:
        result = CheckEngine().evaluate(
            {"a": ["x"], "b": ["x"]},
            _make_check_def(function_config),
        )

        assert result.passed is False
        assert result.outcome is JudgeOutcome.ERROR
        assert result.score is None
        assert expected_fragment in result.detail

    @pytest.mark.parametrize(
        ("output", "expected_fragment"),
        [
            ({}, "left_field 'expected' was not found"),
            ({"expected": ["a"]}, "right_field 'actual' was not found"),
            ({"expected": "a", "actual": ["a"]}, "must resolve to a list (got str)"),
            ({"expected": ["a"], "actual": {"a": True}}, "must resolve to a list (got dict)"),
            ({"expected": [object()], "actual": ["a"]}, "non-JSON element"),
            ({"expected": [(1, 2)], "actual": [[1, 2]]}, "non-JSON element"),
            ({"expected": [{1: "a"}], "actual": [{"1": "a"}]}, "non-JSON element"),
            ({"expected": [{"k": (1, 2)}], "actual": [{"k": (1, 2)}]}, "non-JSON element"),
            ({"expected": [[(1, 2)]], "actual": [[(1, 2)]]}, "non-JSON element"),
        ],
        ids=[
            "missing-left-field",
            "missing-right-field",
            "non-list-left",
            "non-list-right",
            "opaque-object",
            "python-tuple",
            "non-string-dict-key",
            "nested-tuple-in-dict",
            "nested-tuple-in-list",
        ],
    )
    def test_bad_runtime_values_fail_closed(self, output: dict[str, Any], expected_fragment: str) -> None:
        result = CheckEngine().evaluate(output, _make_check_def(_SUBSET_CONFIG))

        assert result.passed is False
        assert result.outcome is JudgeOutcome.ERROR
        assert result.score is None
        assert expected_fragment in result.detail

    def test_error_payload_uses_shared_judge_configuration_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert JudgeErrorCode.JUDGE_CONFIGURATION == JUDGE_CONFIGURATION_CODE
        monkeypatch.setattr(
            "farna.core.check_engine.typed_judge.errors.JUDGE_CONFIGURATION_CODE",
            "judge.configuration.sentinel",
        )
        payload = evaluate_set_relation({"expected": [object()], "actual": ["a"]}, _SUBSET_CONFIG)

        assert payload["error_code"] == "judge.configuration.sentinel"

    def test_deeply_nested_element_fails_closed_as_an_error(self) -> None:
        nested: list[Any] = []
        current = nested
        for _ in range(20000):
            child: list[Any] = []
            current.append(child)
            current = child
        result = CheckEngine().evaluate({"expected": [nested], "actual": ["a"]}, _make_check_def(_SUBSET_CONFIG))

        assert result.passed is False
        assert result.outcome is JudgeOutcome.ERROR
        assert "non-JSON element" in result.detail


class TestBuiltinOperatorHelpers:
    def test_resolve_output_field_edges(self) -> None:
        assert resolve_output_field({"a": 1}, "") == (False, None)
        assert resolve_output_field({"a": 1}, "missing") == (False, None)
        assert resolve_output_field({"a": {"b": 2}}, "a.b") == (True, 2)
        assert resolve_output_field({"a": {"b": 2}}, "a..b") == (False, None)
        assert resolve_output_field({"a": "scalar"}, "a.b") == (False, None)

    def test_is_dotted_path_edges(self) -> None:
        assert is_dotted_path("") is False
        assert is_dotted_path("a.b") is True
        assert is_dotted_path("a..b") is False
        assert is_dotted_path(".a") is False
        assert is_dotted_path("a.") is False

    def test_validate_set_relation_config_accepts_a_valid_config(self) -> None:
        assert validate_set_relation_config(_SUBSET_CONFIG) is None

    def test_validate_set_relation_config_raises_on_invalid_config(self) -> None:
        with pytest.raises(BuiltinOperatorConfigError, match="relation"):
            validate_set_relation_config({"left_field": "a", "right_field": "b", "relation": "nope"})

    def test_evaluate_set_relation_directly_reports_a_verdict(self) -> None:
        payload = evaluate_set_relation({"expected": ["a"], "actual": ["a"]}, _SUBSET_CONFIG)

        assert payload["passed"] is True
        assert payload["score"] == 1.0


class TestBuiltinOperatorWriteValidation:
    def test_non_custom_function_check_is_untouched(self) -> None:
        assert validate_builtin_operator_request(check_type="regex", config_json={"function": "set_relation"}) is None

    def test_missing_config_and_non_string_function_are_untouched(self) -> None:
        assert validate_builtin_operator_request(check_type="custom_function", config_json=None) is None
        assert validate_builtin_operator_request(check_type="custom_function", config_json={"function": 1}) is None

    def test_unknown_function_name_is_untouched(self) -> None:
        assert validate_builtin_operator_request(check_type="custom_function", config_json={"function": "my_fn"}) is None

    def test_valid_set_relation_config_passes(self) -> None:
        assert (
            validate_builtin_operator_request(
                check_type="custom_function",
                config_json={"function": SET_RELATION_FUNCTION, "function_config": _SUBSET_CONFIG},
            )
            is None
        )

    def test_invalid_set_relation_config_raises_422(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            validate_builtin_operator_request(
                check_type="custom_function",
                config_json={"function": SET_RELATION_FUNCTION, "function_config": {"left_field": "a"}},
            )

        assert exc_info.value.status_code == 422
        assert "right_field" in str(exc_info.value.detail)


class TestBuiltinOperatorChokepoint:
    @pytest.fixture
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Check.__table__])
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as s:
            yield s
        await engine.dispose()

    async def test_create_with_invalid_set_relation_config_is_rejected(self, session) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await create_or_update_check(
                session,
                org_id=uuid.uuid4(),
                account_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                node_id=None,
                name="bad set relation",
                check_type="custom_function",
                config_json={"function": SET_RELATION_FUNCTION, "function_config": {"relation": "subset"}},
                failure_behaviour="warn",
                pass_threshold=None,
                suite_id=None,
            )

        assert exc_info.value.status_code == 422

    async def test_create_with_valid_set_relation_config_persists(self, session) -> None:
        row = await create_or_update_check(
            session,
            org_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            node_id=None,
            name="valid set relation",
            check_type="custom_function",
            config_json={"function": SET_RELATION_FUNCTION, "function_config": _SUBSET_CONFIG},
            failure_behaviour="warn",
            pass_threshold=None,
            suite_id=None,
        )

        assert row.check_type == CheckType.CUSTOM_FUNCTION.value
        assert row.config_json["function_config"] == _SUBSET_CONFIG
