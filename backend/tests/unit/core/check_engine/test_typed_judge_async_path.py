"""Async judge path for the two high-volume call sites (ADR 066 D10).

The pipeline post-node loop and the suite runner both run inside ``asyncio``.
An async-capable judge is awaited on that same loop, so no sync bridge, worker
thread or foreign-loop client is involved.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.check_engine.execute_suite_run import _case_results_async
from farna.core.check_engine.typed_judge import (
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeOutcome,
)
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO, run_checks_persist_before_decide


def _check_def(
    *,
    check_type: CheckType = CheckType.MODEL_JUDGE,
    backend_id: uuid.UUID | None = None,
) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_id="node-1",
        name="judge",
        check_type=check_type,
        config={
            "answer_contract": "typed_questions",
            "field": "output",
            "backing": {"kind": "model_backend", "model_backend_id": str(backend_id or uuid.uuid4())},
            "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        },
        failure_behaviour="warn",
    )


class _AsyncJudge:
    def __init__(self) -> None:
        self.calls = 0

    async def ajudge(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        self.calls += 1
        return {"outcome": "pass", "score": 1.0, "detail": "async verdict"}

    def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        raise AssertionError("the async path must not call the sync judge")


class TestEvaluateResultAsync:
    async def test_the_engine_awaits_the_async_judge(self) -> None:
        judge = _AsyncJudge()

        result = await CheckEngine().evaluate_result_async(
            {"output": "agent output"},
            _check_def(),
            model_judge_callable=judge,
        )

        assert judge.calls == 1
        assert result.passed is True
        assert result.detail == "async verdict"

    async def test_a_non_judge_check_delegates_to_the_sync_path(self) -> None:
        check_def = CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="regex",
            check_type=CheckType.REGEX,
            config={"pattern": "ok", "field": "output"},
            failure_behaviour="warn",
        )

        result = await CheckEngine().evaluate_result_async({"output": "ok"}, check_def)

        assert result.passed is True


class TestPersistOrderUsesTheAsyncPath:
    async def test_an_async_capable_judge_is_awaited_not_bridged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        check_def = CheckDefDTO(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="judge",
            check_type="model_judge",
            config=_check_def().config,
            failure_behaviour="warn",
            node_id="node-1",
        )
        judge = _AsyncJudge()

        def _sync_should_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the sync compute path must not run for an async judge")

        monkeypatch.setattr(CheckEngine, "evaluate_result", _sync_should_not_run)

        results = await run_checks_persist_before_decide(
            check_defs=[check_def],
            resolve_check_target=lambda _def: {"output": "agent output"},
            resolve_model_judge=lambda _def: judge,
        )

        assert judge.calls == 1
        assert results["judge"].passed is True


class TestCheckSuiteRunUsesTheAsyncPath:
    async def test_the_case_runner_awaits_the_async_judge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        judge = _AsyncJudge()
        run = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4())
        case = SimpleNamespace(id=uuid.uuid4(), input_payload={"content": "agent output"})

        def _sync_should_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the sync compute path must not run for an async judge")

        monkeypatch.setattr(CheckEngine, "evaluate_result", _sync_should_not_run)

        results, errored = await _case_results_async(
            run,  # type: ignore[arg-type]
            case,  # type: ignore[arg-type]
            [_check_def()],
            CheckEngine(),
            judge,
            None,
            check_definition_version=1,
        )

        assert judge.calls == 1
        assert errored == 0
        assert len(results) == 1
        assert results[0].outcome == "pass"


class _RaisingHub:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def get(self, backend_id: uuid.UUID, **kwargs: Any) -> Any:
        raise self._exc


class TestTypedAsyncJudgeBackendFailures:
    async def test_an_initialisation_failure_is_a_coded_configuration_error(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from farna.core.model_backend_hub import BackendInitialisationError
        from farna.core.pipeline_engine.llm_judge import build_model_judge_callable

        backend_id = uuid.uuid4()
        exc = BackendInitialisationError(
            backend_id=backend_id,
            backend_name="Stub Model (Demo)",
            reason="BackendDecryptError: Failed to decrypt credentials",
            credentials_failed=True,
        )
        judge = build_model_judge_callable(_RaisingHub(exc), str(backend_id))
        caplog.set_level(logging.ERROR, logger="farna.core.pipeline_engine.llm_judge")

        result = await CheckEngine().evaluate_result_async(
            {"output": "x"},
            _check_def(backend_id=backend_id),
            model_judge_callable=judge,
        )

        assert result.outcome is JudgeOutcome.ERROR
        assert result.judge_verdict is not None
        assert result.judge_verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert str(backend_id) in result.detail
        assert "Stub Model (Demo)" in result.detail
        assert "credentials could not be resolved or decrypted" in result.detail
        assert "not an active model backend" not in result.detail
        assert any(record.getMessage() == "model_judge.backend_initialisation_failed" for record in caplog.records)

    async def test_an_unknown_backend_is_a_coded_configuration_error(self) -> None:
        from farna.core.model_backend_hub import BackendNotFoundError
        from farna.core.pipeline_engine.llm_judge import build_model_judge_callable

        backend_id = uuid.uuid4()
        judge = build_model_judge_callable(_RaisingHub(BackendNotFoundError(backend_id)), str(backend_id))

        result = await CheckEngine().evaluate_result_async(
            {"output": "x"},
            _check_def(backend_id=backend_id),
            model_judge_callable=judge,
        )

        assert result.outcome is JudgeOutcome.ERROR
        assert result.judge_verdict is not None
        assert result.judge_verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert "not an active model backend" in result.detail

    async def test_a_coded_judge_error_from_the_hub_is_not_remapped(self) -> None:
        from farna.core.pipeline_engine.llm_judge import build_model_judge_callable

        backend_id = uuid.uuid4()
        coded = JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, "hub coded failure")
        judge = build_model_judge_callable(_RaisingHub(coded), str(backend_id))

        result = await CheckEngine().evaluate_result_async(
            {"output": "x"},
            _check_def(backend_id=backend_id),
            model_judge_callable=judge,
        )

        assert result.outcome is JudgeOutcome.ERROR
        assert result.judge_verdict is not None
        assert result.judge_verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert result.detail == "hub coded failure"
