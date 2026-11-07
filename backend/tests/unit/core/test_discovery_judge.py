"""Regression coverage for the shared System Maps model-judge callable."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from modulo.core.eval_engine.discovery_judge import build_model_judge_callable
from modulo.core.eval_engine.typed_judge import JudgeErrorCode, JudgeExecutionError
from modulo.core.pipeline_engine import llm_judge


class _HangingHub:
    async def get(self, _backend_id: uuid.UUID) -> object:
        await asyncio.sleep(3600)
        raise AssertionError("hub resolution should be cancelled by the timeout")


class _EvalDefinition:
    def __init__(self) -> None:
        self.config: dict[str, Any] = {
            "answer_contract": "typed_questions",
            "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        }


def test_discovery_uses_the_shared_model_judge_builder() -> None:
    """Discovery must not carry a second judge transport implementation."""
    assert build_model_judge_callable is llm_judge.build_model_judge_callable


@pytest.mark.asyncio
async def test_shared_judge_bounds_hung_backend_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hung ``hub.get`` becomes the shared coded timeout error."""
    monkeypatch.setattr(llm_judge, "BACKEND_INVOKE_TIMEOUT_SECONDS", 0.01)
    judge = build_model_judge_callable(_HangingHub(), str(uuid.uuid4()))

    with pytest.raises(JudgeExecutionError) as exc_info:
        await judge.ajudge({"candidate": "value"}, _EvalDefinition())  # type: ignore[arg-type]

    assert exc_info.value.code is JudgeErrorCode.JUDGE_TIMEOUT
    assert "timed out" in exc_info.value.detail
