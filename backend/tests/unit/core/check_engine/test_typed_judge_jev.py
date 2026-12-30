"""Lazy Jev decision-model adapter (ADR 066 S3).

The optional SDK is never imported at module load: every probe and judge path
loads it lazily, and a missing extra is a coded configuration failure. The
recorded oracle fixture mirrors the pinned typesafe-sdk 0.7.6 response shape
(``model``/``usage``/``answers`` keyed by question name) so conversion,
aggregation and confidence provenance are proven against the real wire shape
without network access or an installed SDK.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import sys
import types
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

import farna.core.check_engine.typed_judge_jev as jev_module
from farna.core.check_engine.typed_judge import (
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeOutcome,
)
from farna.core.check_engine.typed_judge_jev import (
    JEV_CONFIDENCE_KIND,
    JEV_DEFAULT_BASE_URL,
    JEV_MODEL_CLASS,
    JEV_SDK_VERSION,
    JEV_VENDOR,
    JevProbeResult,
    answers_from_jev_response,
    build_jev_questions,
    judge_questions_with_jev,
    probe_jev_backend,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "typed_judge_jev_response.json"
_PASS_RULE = {"kind": "weighted_score_at_least", "threshold": 0.7}
_SECRET_KEY = "sk-jev-secret-do-not-leak"


# --- Fake typesafe_sdk 0.7.6 surface ----------------------------------------


class TypeSafeError(Exception):
    def __init__(self, message: str = "sdk failure", status: int | None = None) -> None:
        super().__init__(message)
        if status is not None:
            self.status = status


class TypeSafeAPIError(TypeSafeError):
    default_status = 500

    def __init__(self, message: str = "sdk failure", status: int | None = None) -> None:
        resolved = self.default_status if status is None else status
        super().__init__(message, status=resolved)


class TypeSafeAuthenticationError(TypeSafeAPIError):
    default_status = 401


class TypeSafePermissionDeniedError(TypeSafeAPIError):
    default_status = 403


class TypeSafeBadRequestError(TypeSafeAPIError):
    default_status = 400


class TypeSafeUnprocessableEntityError(TypeSafeAPIError):
    default_status = 422


class TypeSafeNotFoundError(TypeSafeAPIError):
    default_status = 404


class TypeSafeRateLimitError(TypeSafeAPIError):
    default_status = 429


class TypeSafeInternalServerError(TypeSafeAPIError):
    default_status = 503


class TypeSafeAPIConnectionError(TypeSafeError):
    pass


class TypeSafeAPITimeoutError(TimeoutError):
    pass


class TypeSafeAPIResponseValidationError(TypeSafeAPIError):
    default_status = 200


class _StatusCodeError(Exception):
    status_code = 503


class _BoolStatusError(Exception):
    status = True


class FakeNoul:
    def __init__(self, *, instructions: Any = None, criteria: Any = None) -> None:
        self.instructions = instructions
        self.criteria = criteria


class FakeChoice:
    def __init__(self, *, instructions: Any = None, criteria: Any = None) -> None:
        self.instructions = instructions
        self.criteria = dict(criteria or {})


class FakeScore:
    def __init__(self, *, instructions: Any = None, criteria: Any = None) -> None:
        self.instructions = instructions
        self.criteria = list(criteria or [])


class FakeRetryPolicy:
    def __init__(self, *, max_retries: int = 0) -> None:
        self.max_retries = max_retries


def _install_fake_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    list_error: BaseException | None = None,
    constructor_error: BaseException | None = None,
    system_one_result: Any = None,
    system_one_error: BaseException | None = None,
    system_one_handler: Callable[..., Any] | None = None,
) -> tuple[types.ModuleType, dict[str, Any]]:
    transport_sentinel = object()
    captured: dict[str, Any] = {
        "clients": [],
        "list_calls": 0,
        "system_one_calls": [],
        "transport": transport_sentinel,
        "transport_builds": [],
    }

    def _fake_build_egress_transport(effective_base_url: str) -> Any:
        captured["transport_builds"].append({"base_url": effective_base_url, "transport": transport_sentinel})
        return transport_sentinel

    monkeypatch.setattr(jev_module, "_build_egress_transport", _fake_build_egress_transport)

    class FakeAsyncTypeSafeClient:
        def __init__(
            self,
            *,
            api_key: str,
            base_url: str | None = None,
            timeout: float | None = None,
            retry: Any = None,
            transport: Any = None,
        ) -> None:
            self.api_key = api_key
            self.base_url = base_url
            self.timeout = timeout
            self.retry = retry
            self.transport = transport
            self.closed = False
            self.models = self
            captured["clients"].append(self)
            if constructor_error is not None:
                raise constructor_error

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: types.TracebackType | None) -> None:
            self.closed = True

        async def list(self) -> Any:
            captured["list_calls"] += 1
            if list_error is not None:
                raise list_error
            return {"models": []}

        async def system_one(self, state: Any, questions: Any, *, model: Any = None) -> Any:
            captured["system_one_calls"].append(
                {
                    "state": state,
                    "questions": questions,
                    "model": model,
                    "client": self,
                }
            )
            if system_one_handler is not None:
                return await system_one_handler(state, questions, model)
            if system_one_error is not None:
                raise system_one_error
            return system_one_result

    module = types.ModuleType("typesafe_sdk")
    module.Noul = FakeNoul
    module.Choice = FakeChoice
    module.Score = FakeScore
    module.RetryPolicy = FakeRetryPolicy
    module.AsyncTypeSafeClient = FakeAsyncTypeSafeClient
    module.TypeSafeError = TypeSafeError
    module.TypeSafeAPIError = TypeSafeAPIError
    module.TypeSafeAuthenticationError = TypeSafeAuthenticationError
    module.TypeSafePermissionDeniedError = TypeSafePermissionDeniedError
    module.TypeSafeBadRequestError = TypeSafeBadRequestError
    module.TypeSafeUnprocessableEntityError = TypeSafeUnprocessableEntityError
    module.TypeSafeNotFoundError = TypeSafeNotFoundError
    module.TypeSafeRateLimitError = TypeSafeRateLimitError
    module.TypeSafeInternalServerError = TypeSafeInternalServerError
    module.TypeSafeAPIConnectionError = TypeSafeAPIConnectionError
    module.TypeSafeAPITimeoutError = TypeSafeAPITimeoutError
    module.TypeSafeAPIResponseValidationError = TypeSafeAPIResponseValidationError
    monkeypatch.setitem(sys.modules, "typesafe_sdk", module)
    return module, captured


def _block_sdk_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = importlib.import_module

    def _import(name: str, package: str | None = None) -> Any:
        if name == "typesafe_sdk":
            raise ModuleNotFoundError("No module named 'typesafe_sdk'", name="typesafe_sdk")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _import)


# --- Fixtures and shared question sets --------------------------------------


def _fixture_response() -> dict[str, Any]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _identity() -> JudgeIdentity:
    return JudgeIdentity(mechanism="decision_model", vendor="jev", model="jev-latest")


def _questions() -> list[dict[str, Any]]:
    return [
        {
            "id": "grounded",
            "type": "noul",
            "instructions": "Is the output grounded?",
            "criteria": ["No unsupported claims"],
            "weight": 1.0,
            "required": False,
            "min_pass_confidence": 0.5,
        },
        {
            "id": "tone",
            "type": "choice",
            "instructions": "What is the tone?",
            "criteria": [],
            "options": [
                {"key": "neutral", "description": "Professional"},
                {"key": "informal", "description": ""},
            ],
            "passing_keys": ["neutral"],
            "weight": 1.0,
            "required": False,
            "min_pass_confidence": 0.5,
        },
        {
            "id": "quality",
            "type": "score",
            "instructions": "Rate quality",
            "criteria": [],
            "levels": [
                {"score": 1, "description": "poor"},
                {"score": 3, "description": "fair"},
                {"score": 5, "description": ""},
            ],
            "pass_from": 3,
            "weight": 1.0,
            "required": False,
            "min_pass_confidence": 0.5,
        },
    ]


def _question(qid: str) -> dict[str, Any]:
    return next(question for question in _questions() if question["id"] == qid)


class TestConstants:
    def test_backing_constants_pin_the_decision_model_contract(self) -> None:
        assert JEV_VENDOR == "jev"
        assert JEV_MODEL_CLASS == "system_one"
        assert JEV_SDK_VERSION == "0.7.6"
        assert JEV_DEFAULT_BASE_URL == "https://api.typesafe.ai"
        assert JEV_CONFIDENCE_KIND is JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED


class TestEgressTransportSeam:
    def test_build_egress_transport_delegates_to_the_pinned_httpx2_builder(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sentinel = object()
        seen: list[str] = []

        def _fake_build(base_url: str) -> Any:
            seen.append(base_url)
            return sentinel

        monkeypatch.setattr(jev_module, "build_pinned_httpx2_transport", _fake_build)

        result = jev_module._build_egress_transport("https://jev.example.test")

        assert result is sentinel
        assert seen == ["https://jev.example.test"]


# --- Probe ------------------------------------------------------------------


class TestProbe:
    async def test_missing_extra_returns_actionable_safe_detail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block_sdk_import(monkeypatch)

        result = await probe_jev_backend(_SECRET_KEY)

        assert result.ok is False
        assert result.error_code == JudgeErrorCode.JUDGE_CONFIGURATION.value
        assert "farna-control[jev]" in result.detail
        assert result.detail.startswith("The optional 'jev' extra is not installed; install it with farna-control[jev]")
        assert "typesafe-sdk==0.7.6" in result.detail
        assert _SECRET_KEY not in result.detail

    async def test_probe_success_lists_models_and_closes_the_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, captured = _install_fake_sdk(monkeypatch)

        result = await probe_jev_backend(_SECRET_KEY, base_url="https://jev.example.test", timeout_seconds=3.5)

        assert result == JevProbeResult(
            ok=True,
            detail="Jev backend reachable: credentials accepted and the models endpoint responded",
            error_code=None,
        )
        assert captured["list_calls"] == 1
        client = captured["clients"][0]
        assert client.base_url == "https://jev.example.test"
        assert client.timeout == pytest.approx(3.5)
        assert client.retry.max_retries == 0
        assert client.transport is captured["transport"]
        assert client.transport is not None
        assert captured["transport_builds"] == [{"base_url": "https://jev.example.test", "transport": captured["transport"]}]
        assert client.closed is True

    async def test_probe_defaults_an_empty_base_url_to_the_sdk_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, captured = _install_fake_sdk(monkeypatch)

        result = await probe_jev_backend(_SECRET_KEY, base_url="")

        assert result.ok is True
        client = captured["clients"][0]
        assert client.base_url == JEV_DEFAULT_BASE_URL
        assert client.transport is captured["transport"]
        assert captured["transport_builds"][0]["base_url"] == JEV_DEFAULT_BASE_URL

    async def test_probe_defaults_whitespace_base_url_to_the_sdk_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, captured = _install_fake_sdk(monkeypatch)

        result = await probe_jev_backend(_SECRET_KEY, base_url="   ")

        assert result.ok is True
        assert captured["clients"][0].base_url == JEV_DEFAULT_BASE_URL

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://jev.example.test",
            "https://169.254.169.254/latest/meta-data",
            "https://127.0.0.1",
            "https://user:pass@jev.example.test",
            "https://jev.example.test/path?q=1",
        ],
        ids=["insecure-http", "metadata", "private", "userinfo", "query"],
    )
    async def test_probe_rejects_an_invalid_base_url_before_any_sdk_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        base_url: str,
    ) -> None:
        _module, captured = _install_fake_sdk(monkeypatch)

        result = await probe_jev_backend(_SECRET_KEY, base_url=base_url)

        assert result.ok is False
        assert result.error_code == JudgeErrorCode.JUDGE_CONFIGURATION.value
        assert "base URL is invalid" in result.detail
        assert _SECRET_KEY not in result.detail
        assert "/path" not in result.detail
        assert "/latest" not in result.detail
        assert not captured["clients"]
        assert not captured["transport_builds"]

    @pytest.mark.parametrize(
        ("factory", "expected_code"),
        [
            (TypeSafeAuthenticationError, "provider.authentication"),
            (TypeSafePermissionDeniedError, "provider.authentication"),
            (TypeSafeAPIConnectionError, "provider.unavailable"),
            (TypeSafeAPITimeoutError, "judge.timeout"),
            (TypeSafeRateLimitError, "judge.unavailable"),
            (TypeSafeInternalServerError, "provider.unavailable"),
            (TypeSafeAPIResponseValidationError, "judge.malformed_response"),
            (TypeSafeBadRequestError, "judge.malformed_response"),
            (TypeSafeUnprocessableEntityError, "judge.malformed_response"),
            (TypeSafeNotFoundError, "judge.unavailable"),
            (TypeSafeError, "judge.configuration"),
            (RuntimeError, "judge.unavailable"),
        ],
        ids=["auth", "permission", "connection", "timeout", "rate-limit", "server", "validation", "bad-request", "unprocessable", "not-found", "sdk-error", "unexpected"],
    )
    async def test_probe_maps_failures_to_safe_coded_results(
        self,
        monkeypatch: pytest.MonkeyPatch,
        factory: Callable[..., BaseException],
        expected_code: str,
    ) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, list_error=factory("boom"))

        result = await probe_jev_backend(_SECRET_KEY)

        assert result.ok is False
        assert result.error_code == expected_code
        assert _SECRET_KEY not in result.detail
        assert "boom" not in result.detail

    async def test_probe_maps_status_code_and_ignores_a_boolean_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, list_error=_StatusCodeError("down"))
        status_code_result = await probe_jev_backend(_SECRET_KEY)

        _module, _captured = _install_fake_sdk(monkeypatch, list_error=_BoolStatusError("odd"))
        bool_status_result = await probe_jev_backend(_SECRET_KEY)

        assert status_code_result.error_code == "provider.unavailable"
        assert bool_status_result.error_code == "judge.unavailable"

    async def test_probe_maps_a_constructor_configuration_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, constructor_error=TypeSafeError("bad key"))
        result = await probe_jev_backend(_SECRET_KEY)

        assert result.ok is False
        assert result.error_code == "judge.configuration"

    async def test_probe_rewraises_cancellation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, list_error=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await probe_jev_backend(_SECRET_KEY)


# --- Question building ------------------------------------------------------


class TestBuildQuestions:
    def test_builds_all_three_question_types_keyed_by_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)

        built = build_jev_questions(sdk, _questions())

        assert set(built) == {"grounded", "tone", "quality"}
        assert built["grounded"].instructions == "Is the output grounded?\nCriteria:\n- No unsupported claims"
        assert built["tone"].instructions == "What is the tone?"
        assert built["tone"].criteria == {"neutral": "Professional", "informal": None}
        assert built["quality"].instructions == "Rate quality"
        assert built["quality"].criteria == ["poor", "fair", "score 5"]

    def test_empty_instructions_use_a_non_empty_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)
        question = {"id": "fallback", "type": "noul", "instructions": "  ", "criteria": []}

        built = build_jev_questions(sdk, [question])

        assert built["fallback"].instructions == "Answer question 'fallback'."

    def test_noul_criteria_alone_become_instructions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)
        question = {"id": "criteria_only", "type": "noul", "instructions": "", "criteria": ["a", "", "  ", 4, "b"]}

        built = build_jev_questions(sdk, [question])

        assert built["criteria_only"].instructions == "Criteria:\n- a\n- b"

    def test_score_levels_are_ordered_and_blank_descriptions_fall_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)
        question = {
            "id": "quality",
            "type": "score",
            "instructions": "Rate it",
            "levels": [
                {"score": 5, "description": "  "},
                {"score": 1, "description": "low"},
            ],
        }

        built = build_jev_questions(sdk, [question])

        assert built["quality"].criteria == ["low", "score 5"]

    @pytest.mark.parametrize(
        ("question", "expected_match"),
        [
            ({"type": "noul"}, "has no id"),
            ({"id": "q", "type": "box"}, "unsupported type"),
            ({"id": "q", "type": "choice", "instructions": "pick"}, "has no options"),
            ({"id": "q", "type": "choice", "options": "neutral"}, "has no options"),
            ({"id": "q", "type": "choice", "options": ["neutral"]}, "invalid option"),
            ({"id": "q", "type": "choice", "options": [{"key": ""}]}, "without a key"),
            (
                {"id": "q", "type": "choice", "options": [{"key": "a"}, {"key": "a"}]},
                "duplicate option keys",
            ),
            ({"id": "q", "type": "score", "instructions": "rate"}, "declares no levels"),
            ({"id": "q", "type": "score", "levels": "bad"}, "declares no levels"),
            ({"id": "q", "type": "score", "levels": ["bad"]}, "invalid level"),
            ({"id": "q", "type": "score", "levels": [{"score": True}]}, "non-numeric level score"),
            ({"id": "q", "type": "score", "levels": [{"score": "1"}]}, "non-numeric level score"),
            ({"id": "q", "type": "score", "levels": [{"score": float("nan")}]}, "non-finite level score"),
            (
                {"id": "q", "type": "score", "levels": [{"score": 1}, {"score": 1}]},
                "duplicate level scores",
            ),
        ],
        ids=["no-id", "unsupported-type", "choice-no-options", "choice-options-not-list", "choice-option-not-object", "choice-empty-key", "choice-duplicate-key", "score-no-levels", "score-levels-not-list", "score-level-not-object", "score-bool", "score-nonnumeric", "score-nan", "score-duplicate"],
    )
    def test_invalid_questions_are_configuration_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
        question: dict[str, Any],
        expected_match: str,
    ) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)

        with pytest.raises(JudgeExecutionError, match=expected_match) as exc_info:
            build_jev_questions(sdk, [question])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_an_empty_question_set_is_a_configuration_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)

        with pytest.raises(JudgeExecutionError, match="no questions") as exc_info:
            build_jev_questions(sdk, [])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_duplicate_question_ids_are_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk, _captured = _install_fake_sdk(monkeypatch)
        question = {"id": "dup", "type": "noul", "instructions": "Is it ok?"}

        with pytest.raises(JudgeExecutionError, match="duplicate question id") as exc_info:
            build_jev_questions(sdk, [question, dict(question)])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION


# --- Response conversion ----------------------------------------------------


class TestAnswersFromResponse:
    def test_converts_the_recorded_oracle_fixture(self) -> None:
        answers = answers_from_jev_response(_fixture_response(), _questions())

        grounded = answers["grounded"]
        assert grounded["answer"] is True
        assert grounded["probabilities"]["yes"] == pytest.approx(0.92)
        assert grounded["probabilities"]["no"] == pytest.approx(0.08)
        tone = answers["tone"]
        assert tone["answer"] == "neutral"
        assert tone["probabilities"] == {"neutral": 0.8, "informal": 0.2}
        quality = answers["quality"]
        assert quality["answer"] == pytest.approx(4.2)
        assert quality["probabilities"] == {"1": 0.1, "3": 0.2, "5": 0.7}

    def test_accepts_typed_answer_maps_on_a_duck_typed_response(self) -> None:
        response = SimpleNamespace(
            nouls={"grounded": SimpleNamespace(type="noul", noul=0.4)},
            choices={
                "tone": SimpleNamespace(
                    type="choice",
                    choice="informal",
                    probabilities={"neutral": 0.3, "informal": 0.7},
                )
            },
            scores={
                "quality": SimpleNamespace(
                    type="score",
                    probabilities={0: 0.5, 1: 0.25, 2: 0.25},
                )
            },
        )

        answers = answers_from_jev_response(response, _questions())

        assert answers["grounded"]["answer"] is False
        assert answers["tone"]["answer"] == "informal"
        assert answers["quality"]["answer"] == pytest.approx(2.5)
        assert answers["quality"]["probabilities"] == {"1": 0.5, "3": 0.25, "5": 0.25}

    def test_accepts_an_answer_object_without_a_type_field(self) -> None:
        response = {"answers": {"grounded": {"noul": 0.5}, "tone": {"choice": "neutral", "probabilities": {"neutral": 1.0, "informal": 0.0}}, "quality": {"probabilities": {"0": 0.0, "1": 0.0, "2": 1.0}}}}

        answers = answers_from_jev_response(response, _questions())

        assert answers["grounded"]["answer"] is True
        assert answers["grounded"]["probabilities"]["yes"] == pytest.approx(0.5)
        assert answers["quality"]["answer"] == pytest.approx(5.0)

    def test_a_missing_answer_is_malformed(self) -> None:
        response = SimpleNamespace()

        with pytest.raises(JudgeExecutionError, match="missing an answer") as exc_info:
            answers_from_jev_response(response, _questions())

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    def test_a_none_answer_is_malformed(self) -> None:
        response = {"answers": {"grounded": None}}

        with pytest.raises(JudgeExecutionError, match="missing an answer") as exc_info:
            answers_from_jev_response(response, _questions())

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    def test_an_answer_type_mismatch_is_malformed(self) -> None:
        response = {"answers": {"grounded": {"type": "choice", "noul": 0.9}}}

        with pytest.raises(JudgeExecutionError, match="expected a 'noul' answer") as exc_info:
            answers_from_jev_response(response, _questions())

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    def test_an_unsupported_question_type_is_a_configuration_error(self) -> None:
        question = {"id": "x", "type": "box"}
        response = {"answers": {"x": {"type": "box"}}}

        with pytest.raises(JudgeExecutionError, match="unsupported type") as exc_info:
            answers_from_jev_response(response, [question])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_a_noul_answer_without_a_probability_is_malformed(self) -> None:
        for payload in ({"type": "noul"}, {"type": "noul", "noul": None}):
            with pytest.raises(JudgeExecutionError, match="no noul probability") as exc_info:
                answers_from_jev_response({"answers": {"grounded": payload}}, [_question("grounded")])
            assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    @pytest.mark.parametrize(
        ("raw_probability", "expected_match"),
        [
            (True, "must be a number"),
            ("0.8", "must be a number"),
            (-0.1, "finite probability"),
            (1.1, "finite probability"),
            (float("nan"), "finite probability"),
        ],
    )
    def test_invalid_noul_probabilities_are_malformed(self, raw_probability: Any, expected_match: str) -> None:
        response = {"answers": {"grounded": {"type": "noul", "noul": raw_probability}}}

        with pytest.raises(JudgeExecutionError, match=expected_match) as exc_info:
            answers_from_jev_response(response, [_question("grounded")])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "choice"},
            {"type": "choice", "choice": ""},
            {"type": "choice", "choice": 3},
        ],
    )
    def test_choice_without_a_usable_choice_is_malformed(self, payload: dict[str, Any]) -> None:
        with pytest.raises(JudgeExecutionError, match="returned no choice") as exc_info:
            answers_from_jev_response({"answers": {"tone": payload}}, [_question("tone")])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "choice", "choice": "neutral"},
            {"type": "choice", "choice": "neutral", "probabilities": []},
            {"type": "choice", "choice": "neutral", "probabilities": {}},
        ],
    )
    def test_choice_without_probabilities_is_malformed(self, payload: dict[str, Any]) -> None:
        with pytest.raises(JudgeExecutionError, match="no choice probabilities") as exc_info:
            answers_from_jev_response({"answers": {"tone": payload}}, [_question("tone")])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    @pytest.mark.parametrize(
        ("probabilities", "expected_match"),
        [
            ({"0": 1.0}, "do not cover its declared levels"),
            ({"0": 1.0, "1": 0.0, "2": 0.0, "3": 0.0}, "do not cover its declared levels"),
            ({"0": 0.5, 0: 0.5, "1": 0.0, "2": 0.0}, "duplicate score level"),
            ({"x": 1.0}, "is not a level index"),
            ({"-1": 1.0}, "is not a level index"),
            ({True: 1.0}, "is not a level index"),
            ({"0": "0.5", "1": 0.25, "2": 0.25}, "must be a number"),
            ({"0": 1.5, "1": 0.25, "2": 0.25}, "finite probability"),
        ],
        ids=["missing-level", "extra-level", "duplicate-index", "non-numeric-key", "negative-key", "bool-key", "string-probability", "out-of-range-probability"],
    )
    def test_invalid_score_probabilities_are_malformed(
        self,
        probabilities: dict[Any, Any],
        expected_match: str,
    ) -> None:
        response = {"answers": {"quality": {"type": "score", "probabilities": probabilities}}}

        with pytest.raises(JudgeExecutionError, match=expected_match) as exc_info:
            answers_from_jev_response(response, [_question("quality")])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "score"},
            {"type": "score", "probabilities": []},
            {"type": "score", "probabilities": {}},
        ],
    )
    def test_score_without_probabilities_is_malformed(self, payload: dict[str, Any]) -> None:
        with pytest.raises(JudgeExecutionError, match="no score probabilities") as exc_info:
            answers_from_jev_response({"answers": {"quality": payload}}, [_question("quality")])

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE


# --- Judge execution --------------------------------------------------------


def _assert_passing_fixture_verdict(verdict: Any, identity: JudgeIdentity) -> None:
    assert verdict.outcome is JudgeOutcome.PASS
    assert verdict.score == pytest.approx(2.8 / 3, abs=1e-9)
    assert not verdict.detail
    assert verdict.confidence == pytest.approx(2.62 / 3, abs=1e-9)
    assert verdict.confidence_kind is JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
    assert verdict.judge == identity
    assert verdict.usage == {"input_tokens": 120, "output_tokens": 12}
    by_id = {item.question_id: item for item in verdict.questions}
    assert by_id["grounded"].answer is True
    assert by_id["grounded"].passed is True
    assert by_id["grounded"].pass_confidence == pytest.approx(0.92)
    assert by_id["tone"].answer == "neutral"
    assert by_id["tone"].passed is True
    assert by_id["tone"].pass_confidence == pytest.approx(0.8)
    assert by_id["quality"].answer == pytest.approx(4.2)
    assert by_id["quality"].passed is True
    assert by_id["quality"].confidence == pytest.approx(0.8)
    assert by_id["quality"].pass_confidence == pytest.approx(0.9)
    assert _SECRET_KEY not in verdict.detail


class TestJudgeQuestionsWithJev:
    async def test_missing_extra_raises_a_configuration_error_loudly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block_sdk_import(monkeypatch)
        identity = _identity()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
            )

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert error.judge == identity
        assert "farna-control[jev]" in error.detail
        assert error.detail.startswith("The optional 'jev' extra is not installed; install it with farna-control[jev]")
        assert "typesafe-sdk==0.7.6" in error.detail
        assert _SECRET_KEY not in error.detail

    async def test_one_call_aggregates_the_recorded_oracle_fixture(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
            base_url="https://jev.example.test",
            per_definition_seconds=12.5,
            model="jev-latest",
        )

        assert len(captured["system_one_calls"]) == 1
        call = captured["system_one_calls"][0]
        assert call["state"] == "agent output"
        assert set(call["questions"]) == {"grounded", "tone", "quality"}
        assert call["model"] == "jev-latest"
        client = call["client"]
        assert client.base_url == "https://jev.example.test"
        assert client.timeout == pytest.approx(12.5)
        assert client.retry.max_retries == 0
        assert client.transport is captured["transport"]
        assert client.transport is not None
        assert captured["transport_builds"] == [{"base_url": "https://jev.example.test", "transport": captured["transport"]}]
        assert client.closed is True
        _assert_passing_fixture_verdict(verdict, identity)

    async def test_judge_defaults_to_the_sdk_base_url_and_pins_egress(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _module, captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
            base_url=None,
        )

        client = captured["system_one_calls"][0]["client"]
        assert client.base_url == JEV_DEFAULT_BASE_URL
        assert client.transport is captured["transport"]
        assert captured["transport_builds"][0] == {
            "base_url": JEV_DEFAULT_BASE_URL,
            "transport": captured["transport"],
        }

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://jev.example.test",
            "https://169.254.169.254/latest/meta-data",
            "https://127.0.0.1",
            "https://user:pass@jev.example.test",
            "https://jev.example.test/path?q=1",
        ],
        ids=["insecure-http", "metadata", "private", "userinfo", "query"],
    )
    async def test_judge_rejects_an_invalid_base_url_before_any_sdk_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        base_url: str,
    ) -> None:
        _module, captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
                base_url=base_url,
            )

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert error.judge == identity
        assert "base URL is invalid" in error.detail
        assert _SECRET_KEY not in error.detail
        assert "/path" not in error.detail
        assert "/latest" not in error.detail
        assert not captured["system_one_calls"]
        assert not captured["transport_builds"]

    async def test_judge_records_the_response_model_on_the_verdict_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = JudgeIdentity(mechanism="decision_model", judge_backend_id="backend-1", vendor="jev", model=None)

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
        )

        assert verdict.judge.mechanism == "decision_model"
        assert verdict.judge.judge_backend_id == "backend-1"
        assert verdict.judge.vendor == "jev"
        assert verdict.judge.model == "jev-latest"

    async def test_judge_keeps_the_identity_model_when_the_response_has_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        response = copy.deepcopy(_fixture_response())
        response.pop("model")
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=response)
        identity = JudgeIdentity(mechanism="decision_model", judge_backend_id="backend-1", vendor="jev", model="configured-model")

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
        )

        assert verdict.judge == identity

    async def test_judge_ignores_a_blank_response_model(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        response = copy.deepcopy(_fixture_response())
        response["model"] = "   "
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=response)
        identity = JudgeIdentity(mechanism="decision_model", judge_backend_id="backend-1", vendor="jev", model=None)

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
        )

        assert verdict.judge == identity

    async def test_a_low_answer_and_missing_usage_produce_a_fail_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = copy.deepcopy(_fixture_response())
        response["answers"]["grounded"]["noul"] = 0.2
        del response["usage"]
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=response)
        identity = _identity()

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=identity,
        )

        assert verdict.outcome is JudgeOutcome.FAIL
        assert verdict.score == pytest.approx(0.6)
        assert verdict.confidence == pytest.approx(1.9 / 3)
        assert verdict.usage is None
        by_id = {item.question_id: item for item in verdict.questions}
        assert by_id["grounded"].answer is False
        assert by_id["grounded"].passed is False

    async def test_a_redacted_usage_object_keeps_only_token_counts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = copy.deepcopy(_fixture_response())
        response["usage"] = SimpleNamespace(input_tokens=7, output_tokens=3, total_tokens=True, model="jev-latest")
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=response)

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=_identity(),
        )

        assert verdict.usage == {"input_tokens": 7, "output_tokens": 3}

    async def test_an_usage_object_with_only_non_token_fields_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = copy.deepcopy(_fixture_response())
        response["usage"] = {"input_tokens": True, "output_tokens": "many"}
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=response)

        verdict = await judge_questions_with_jev(
            api_key=_SECRET_KEY,
            questions=_questions(),
            content="agent output",
            pass_rule=_PASS_RULE,
            identity=_identity(),
        )

        assert verdict.usage is None

    async def test_envelope_configuration_errors_preserve_code_and_attach_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=None,
                identity=identity,
            )

        error = exc_info.value
        assert error.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert error.judge == identity
        assert "pass_rule.threshold" in error.detail

    async def test_envelope_malformed_errors_preserve_code_and_attach_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        questions = _questions()
        questions[1]["options"] = [{"key": "angry", "description": ""}, {"key": "happy", "description": ""}]
        questions[1]["passing_keys"] = ["happy"]
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        with pytest.raises(JudgeExecutionError, match="not one of its declared options") as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=questions,
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
            )

        assert exc_info.value.code is JudgeErrorCode.JUDGE_MALFORMED_RESPONSE
        assert exc_info.value.judge == identity

    async def test_build_errors_attach_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_result=_fixture_response())
        identity = _identity()

        with pytest.raises(JudgeExecutionError, match="unsupported type") as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=[{"id": "x", "type": "box"}],
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
            )

        assert exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert exc_info.value.judge == identity

    @pytest.mark.parametrize(
        ("factory", "expected_code"),
        [
            (TypeSafeAuthenticationError, "provider.authentication"),
            (TypeSafePermissionDeniedError, "provider.authentication"),
            (TypeSafeAPIConnectionError, "provider.unavailable"),
            (TypeSafeAPITimeoutError, "judge.timeout"),
            (TypeSafeRateLimitError, "judge.unavailable"),
            (TypeSafeInternalServerError, "provider.unavailable"),
            (TypeSafeAPIResponseValidationError, "judge.malformed_response"),
            (TypeSafeBadRequestError, "judge.malformed_response"),
            (TypeSafeUnprocessableEntityError, "judge.malformed_response"),
            (TypeSafeError, "judge.configuration"),
            (RuntimeError, "judge.unavailable"),
            (_StatusCodeError, "provider.unavailable"),
            (_BoolStatusError, "judge.unavailable"),
        ],
        ids=["auth", "permission", "connection", "timeout", "rate-limit", "server", "validation", "bad-request", "unprocessable", "sdk-error", "unexpected", "status-code", "bool-status"],
    )
    async def test_sdk_failures_map_to_coded_judge_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
        factory: Callable[..., BaseException],
        expected_code: str,
    ) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_error=factory("boom"))
        identity = _identity()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
            )

        error = exc_info.value
        assert error.code.value == expected_code
        assert error.judge == identity
        assert _SECRET_KEY not in error.detail
        assert "boom" not in error.detail

    @pytest.mark.parametrize(
        ("status", "expected_code"),
        [
            (401, "provider.authentication"),
            (403, "provider.authentication"),
            (408, "judge.timeout"),
            (429, "judge.unavailable"),
            (400, "judge.malformed_response"),
            (422, "judge.malformed_response"),
            (503, "provider.unavailable"),
            (404, "judge.unavailable"),
        ],
        ids=["401", "403", "408", "429", "400", "422", "503", "404"],
    )
    async def test_generic_api_error_statuses_map_by_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        expected_code: str,
    ) -> None:
        _module, _captured = _install_fake_sdk(monkeypatch, system_one_error=TypeSafeAPIError("boom", status=status))

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=_identity(),
            )

        assert exc_info.value.code.value == expected_code

    async def test_outer_deadline_maps_to_a_timeout_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        never = asyncio.Event()

        async def _hang(state: Any, questions: Any, model: Any) -> Any:
            await never.wait()
            return _fixture_response()

        _module, captured = _install_fake_sdk(monkeypatch, system_one_handler=_hang)
        identity = _identity()

        with pytest.raises(JudgeExecutionError) as exc_info:
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=identity,
                per_definition_seconds=0.01,
            )

        assert exc_info.value.code is JudgeErrorCode.JUDGE_TIMEOUT
        assert exc_info.value.judge == identity
        assert captured["clients"][0].closed is True

    async def test_cancellation_is_never_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _cancelled(state: Any, questions: Any, model: Any) -> Any:
            raise asyncio.CancelledError

        _module, _captured = _install_fake_sdk(monkeypatch, system_one_handler=_cancelled)

        with pytest.raises(asyncio.CancelledError):
            await judge_questions_with_jev(
                api_key=_SECRET_KEY,
                questions=_questions(),
                content="agent output",
                pass_rule=_PASS_RULE,
                identity=_identity(),
            )
