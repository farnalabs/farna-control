"""Unit tests for the human_set check type and human-authored check sets.

Covers engine dispatch, the demo_classification v1 set, missing-set handling,
and that a broken assertion fails loudly (never silently passes).
"""

import json
from uuid import uuid4

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.check_engine.human_check_sets import (
    DEMO_CLASSIFICATION_V1,
    get_human_check_set,
    register_human_check_set,
    run_human_check_set,
)


def _make_human_check_def(config: dict | None = None) -> CheckDefinition:
    return CheckDefinition(
        id=uuid4(),
        org_id=uuid4(),
        name="human-set-check",
        check_type=CheckType.HUMAN_SET,
        config=config or {"set_name": "demo_classification", "field": "output"},
    )


class TestHumanSetEngineDispatch:
    def test_missing_set_name_fails(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def({"field": "output"})
        result = engine.evaluate({"output": "anything"}, check_def)
        assert result.passed is False
        assert "set_name" in result.detail

    def test_unknown_set_name_fails(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def({"set_name": "does_not_exist", "field": "output"})
        result = engine.evaluate({"output": "anything"}, check_def)
        assert result.passed is False
        assert "not registered" in result.detail

    def test_valid_classification_passes(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def()
        output = {"output": json.dumps({"category": "technical", "priority": "high", "confidence": 0.9})}
        result = engine.evaluate(output, check_def)
        assert result.passed is True
        assert result.score == 1.0
        assert "demo_classification@v1" in result.detail

    def test_consistency_rule_fails_billing_low(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def()
        output = {"output": json.dumps({"category": "billing", "priority": "low"})}
        result = engine.evaluate(output, check_def)
        assert result.passed is False
        assert "consistency" in result.detail

    def test_invalid_json_fails(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def()
        result = engine.evaluate({"output": "not json"}, check_def)
        assert result.passed is False
        assert "valid_json" in result.detail

    def test_non_object_json_fails(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def()
        result = engine.evaluate({"output": json.dumps([1, 2, 3])}, check_def)
        assert result.passed is False

    def test_missing_required_key_fails(self) -> None:
        engine = CheckEngine()
        check_def = _make_human_check_def()
        result = engine.evaluate({"output": json.dumps({"category": "general"})}, check_def)
        assert result.passed is False
        assert "required_keys" in result.detail

    def test_block_behaviour_raises(self) -> None:
        from farna.core.check_engine import CheckBlockedError

        engine = CheckEngine()
        check_def = _make_human_check_def()
        check_def.failure_behaviour = "block"
        with pytest.raises(CheckBlockedError):
            engine.evaluate({"output": json.dumps({"category": "billing", "priority": "low"})}, check_def)


class TestHumanCheckSetRegistry:
    def test_demo_set_registered(self) -> None:
        assert get_human_check_set("demo_classification") is DEMO_CLASSIFICATION_V1
        assert DEMO_CLASSIFICATION_V1.version == "v1"
        assert len(DEMO_CLASSIFICATION_V1.assertions) >= 6

    def test_duplicate_registration_raises(self) -> None:
        from dataclasses import replace

        # Registration is process-local and deferred to first use, so this test
        # must register the built-in itself rather than rely on the sibling
        # test having run first in the SAME process (pytest-xdist distributes
        # individual tests, so the sibling may run on another worker).
        get_human_check_set("demo_classification")
        with pytest.raises(ValueError, match="already registered"):
            register_human_check_set(replace(DEMO_CLASSIFICATION_V1, version="v2"))

    def test_run_human_check_set_missing_set(self) -> None:
        check_def = _make_human_check_def({"set_name": "nope"})
        result = run_human_check_set("nope", {"output": "x"}, check_def=check_def)
        assert result.passed is False

    def test_broken_assertion_fails_loudly(self) -> None:
        """A broken assertion must fail, never silently pass."""

        def _boom(output, config):
            raise RuntimeError("assertion exploded")

        from farna.core.check_engine.human_check_sets import HumanAssertion, HumanCheckSet

        broken = HumanCheckSet(
            name="broken_set_tmp",
            version="v1",
            description="test",
            assertions=[HumanAssertion("boom", _boom)],
        )
        register_human_check_set(broken)
        try:
            check_def = _make_human_check_def({"set_name": "broken_set_tmp"})
            result = run_human_check_set("broken_set_tmp", {"output": "x"}, check_def=check_def)
            assert result.passed is False
            assert "boom" in result.detail
        finally:
            from farna.core.check_engine.human_check_sets import HUMAN_CHECK_SETS

            HUMAN_CHECK_SETS.pop("broken_set_tmp", None)

    def test_assertion_none_detail_renders_empty_string(self) -> None:
        """gh-1802: an explicit ``None`` assertion detail renders "" (never the
        string "None") in the failure message."""

        def _none_detail(output, config):
            return {"passed": False, "detail": None}

        from farna.core.check_engine.human_check_sets import HumanAssertion, HumanCheckSet

        none_detail_set = HumanCheckSet(
            name="none_detail_tmp",
            version="v1",
            description="test",
            assertions=[HumanAssertion("none_detail", _none_detail)],
        )
        register_human_check_set(none_detail_set)
        try:
            check_def = _make_human_check_def({"set_name": "none_detail_tmp"})
            result = run_human_check_set("none_detail_tmp", {"output": "x"}, check_def=check_def)
            assert result.passed is False
            assert "None" not in result.detail
        finally:
            from farna.core.check_engine.human_check_sets import HUMAN_CHECK_SETS

            HUMAN_CHECK_SETS.pop("none_detail_tmp", None)
