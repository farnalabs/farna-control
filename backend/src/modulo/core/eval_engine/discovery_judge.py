"""Compatibility wrapper for the shared System Maps model-judge callable."""

from __future__ import annotations

import uuid
from typing import Any

from modulo.core.eval_engine import ModelJudgeCallable
from modulo.core.pipeline_engine.llm_judge import build_model_judge_callable


def build_discovery_model_judge_callable(hub: Any, backend_id: uuid.UUID) -> ModelJudgeCallable:
    """Return the shared judge callable without duplicating judge transport."""
    return build_model_judge_callable(hub, str(backend_id))


__all__ = ["build_discovery_model_judge_callable", "build_model_judge_callable"]
