"""Lazy Jev decision-model adapter for typed judges (ADR 066 S3).

The adapter is the only place that translates our stored typed-question
definitions into the decision-model vendor's question objects and back into our
verdict envelope. The vendor SDK is an OPTIONAL extra: it is imported lazily
inside functions so a default install never imports it, and every probe or
judge call fails with a coded, safe error naming the extra when it is absent.

One call asks the whole question set in a single non-autoregressive pass. There
is no per-question loop, no corrective retry and no client-side retry policy:
the vendor's answer is either converted and validated through the shared
envelope aggregation or it is a coded ``JudgeExecutionError``.

The decision-model class phrase lives in
:mod:`farna.core.check_engine.typed_judge.naming` only; this module never spells
it in code, comments or errors.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.check_engine.typed_judge.cascade import (
    question_set_hash_from_parts,
    stamp_verdict_cost,
)
from farna.core.check_engine.typed_judge.envelope import (
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeOutcome,
    JudgeVerdict,
    aggregate_typed_answers,
    derived_pass_confidence,
)
from farna.core.model_backend_endpoints import BaseUrlValidationError, validate_base_url
from farna.core.ssrf_httpx2 import build_pinned_httpx2_transport_async as build_pinned_httpx2_transport

_log = logging.getLogger(__name__)

#: Stored vendor identifier for the decision-model backing.
JEV_VENDOR = "jev"
#: Stored model class identifier for the decision-model backing.
JEV_MODEL_CLASS = "system_one"
#: Provenance of the confidence value a decision model reports.
JEV_CONFIDENCE_KIND = JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
#: Exact SDK release whose wire shapes this adapter is verified against.
JEV_SDK_VERSION = "0.7.6"
#: SDK default base URL, passed explicitly so TYPESAFE_BASE_URL cannot redirect egress.
JEV_DEFAULT_BASE_URL = "https://api.typesafe.ai"

_MISSING = object()

#: Token-count fields copied from the SDK response usage, matching the typed
#: transport's provenance-only capture (never money, never fabricated).
_TOKEN_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
)


@dataclass(frozen=True)
class JevProbeResult:
    """Outcome of a Jev backend connectivity/credential probe."""

    ok: bool
    detail: str
    error_code: str | None = None


def _missing_extra_detail() -> str:
    """Actionable message naming the optional extra and its exact SDK pin."""
    return f"The optional 'jev' extra is not installed; install it with farna-control[jev], which provides typesafe-sdk=={JEV_SDK_VERSION}."


def _load_sdk() -> Any:
    """Import the optional SDK lazily; raise ImportError with the extra hint."""
    try:
        return importlib.import_module("typesafe_sdk")
    except ImportError as exc:
        raise ImportError(_missing_extra_detail()) from exc


def _require_sdk(identity: JudgeIdentity | None = None) -> Any:
    """Load the SDK for a judge call or raise a coded configuration error."""
    try:
        return _load_sdk()
    except ImportError as exc:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            str(exc),
            judge=identity,
        ) from exc


def _read_field(obj: Any, name: str) -> Any:
    """Read a field from either a mapping (fixtures) or an attribute (SDK)."""
    if isinstance(obj, Mapping):
        return obj.get(name, _MISSING)
    return getattr(obj, name, _MISSING)


def _class_named(sdk: Any, exc: BaseException, name: str) -> bool:
    """True when the exception is (or is named like) an SDK error class."""
    cls = getattr(sdk, name, None)
    if isinstance(cls, type) and isinstance(exc, cls):
        return True
    return type(exc).__name__ == name


def _status_of(exc: BaseException) -> int | None:
    for attr in ("status", "status_code"):
        raw = getattr(exc, attr, None)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


#: SDK exception class names mapped to a code in precedence order. Each entry
#: groups names that share one classification so the mapping stays a table.
_SDK_CLASS_FAILURE_CODES: tuple[tuple[tuple[str, ...], JudgeErrorCode], ...] = (
    (("TypeSafeAPITimeoutError",), JudgeErrorCode.JUDGE_TIMEOUT),
    (
        ("TypeSafeAuthenticationError", "TypeSafePermissionDeniedError"),
        JudgeErrorCode.PROVIDER_AUTHENTICATION,
    ),
    (
        (
            "TypeSafeAPIResponseValidationError",
            "TypeSafeBadRequestError",
            "TypeSafeUnprocessableEntityError",
        ),
        JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
    ),
    (("TypeSafeRateLimitError",), JudgeErrorCode.JUDGE_UNAVAILABLE),
    (
        ("TypeSafeInternalServerError", "TypeSafeAPIConnectionError"),
        JudgeErrorCode.PROVIDER_UNAVAILABLE,
    ),
)


def _classify_http_status(status: int) -> JudgeErrorCode:
    """Map an HTTP status carried by a generic SDK error onto a judge code."""
    if status in (401, 403):
        return JudgeErrorCode.PROVIDER_AUTHENTICATION
    if status == 408:
        return JudgeErrorCode.JUDGE_TIMEOUT
    if status == 429:
        return JudgeErrorCode.JUDGE_UNAVAILABLE
    if status in (400, 422):
        return JudgeErrorCode.JUDGE_MALFORMED_RESPONSE
    if status >= 500:
        return JudgeErrorCode.PROVIDER_UNAVAILABLE
    return JudgeErrorCode.JUDGE_UNAVAILABLE


def _classify_jev_failure(sdk: Any, exc: BaseException) -> JudgeErrorCode:
    """Map an SDK or transport failure onto the judge error vocabulary."""
    if isinstance(exc, TimeoutError):
        return JudgeErrorCode.JUDGE_TIMEOUT
    for class_names, code in _SDK_CLASS_FAILURE_CODES:
        if any(_class_named(sdk, exc, name) for name in class_names):
            return code
    status = _status_of(exc)
    if status is not None:
        return _classify_http_status(status)
    if _class_named(sdk, exc, "TypeSafeError"):
        # Base SDK error: client-side configuration/validation (bad key shape,
        # invalid timeout), not an upstream outage.
        return JudgeErrorCode.JUDGE_CONFIGURATION
    return JudgeErrorCode.JUDGE_UNAVAILABLE


def _failure_detail(code: JudgeErrorCode, action: str) -> str:
    """Safe failure detail: never includes the API key, headers or raw body."""
    if action == "probe":
        return f"Jev backend probe failed ({code.value})"
    return f"Jev decision-model request failed ({code.value}); no verdict was produced"


def _judge_failure(sdk: Any, identity: JudgeIdentity, exc: BaseException) -> JudgeExecutionError:
    code = _classify_jev_failure(sdk, exc)
    _log.error(
        "judge.jev_failure",
        extra={"error_code": code.value, "exception_type": type(exc).__name__},
    )
    return JudgeExecutionError(code, _failure_detail(code, "request"), judge=identity)


def _retry_policy(sdk: Any) -> Any:
    """Disable SDK internal retries: the adapter makes exactly one call."""
    return sdk.RetryPolicy(max_retries=0)


def _effective_base_url(base_url: str | None) -> str:
    """Return the stored base URL, falling back to the SDK default explicitly."""
    if isinstance(base_url, str):
        stripped = base_url.strip()
        if stripped:
            return stripped
    return JEV_DEFAULT_BASE_URL


def _validated_base_url(base_url: str | None) -> str:
    """Validate the effective base URL; raise a safe configuration error."""
    effective = _effective_base_url(base_url)
    try:
        return validate_base_url(effective)
    except BaseUrlValidationError as exc:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"judge backend base URL is invalid: {exc}",
        ) from None


def _build_egress_transport(effective_base_url: str) -> Any:
    """Return the awaitable building the SSRF-pinned httpx2 transport.

    The async builder resolves DNS off the event loop through the shared async
    SSRF resolver; callers await the result so a probe and a judge call are
    both bounded by their deadlines.
    """
    return build_pinned_httpx2_transport(effective_base_url)


async def _awaited_transport(candidate: Any) -> Any:
    """Await the transport seam; accept an already-resolved value from a test fake."""
    if inspect.isawaitable(candidate):
        return await candidate
    return candidate


def _response_model(response: Any) -> str | None:
    raw = _read_field(response, "model")
    if not isinstance(raw, str):
        return None
    model = raw.strip()
    return model or None


def _identity_with_model(identity: JudgeIdentity, response: Any) -> JudgeIdentity:
    """Record the model the vendor reports on the success verdict identity."""
    model = _response_model(response)
    if model is None:
        return identity
    return JudgeIdentity(
        mechanism=identity.mechanism,
        judge_backend_id=identity.judge_backend_id,
        vendor=identity.vendor,
        model=model,
    )


def _question_instructions(qid: str, question: dict[str, Any]) -> str:
    """Combine authored instructions and criteria into non-empty instructions."""
    raw_instructions = question.get("instructions")
    base = raw_instructions.strip() if isinstance(raw_instructions, str) else ""
    criteria_lines: list[str] = []
    raw_criteria = question.get("criteria")
    if isinstance(raw_criteria, list):
        criteria_lines = [item.strip() for item in raw_criteria if isinstance(item, str) and item.strip()]
    if criteria_lines:
        block = "Criteria:\n" + "\n".join(f"- {line}" for line in criteria_lines)
        return f"{base}\n{block}" if base else block
    return base or f"Answer question {qid!r}."


def _question_id(question: dict[str, Any]) -> str:
    raw = question.get("id")
    qid = str(raw) if raw is not None else ""
    if not qid:
        raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, "a typed question has no id")
    return qid


def _ordered_score_levels(question: dict[str, Any], qid: str) -> list[tuple[float, str]]:
    """Return ``(score, description)`` pairs in ascending score order."""
    raw_levels = question.get("levels")
    if not isinstance(raw_levels, list) or not raw_levels:
        raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"score question {qid!r} declares no levels")
    entries: list[tuple[float, str]] = []
    seen: set[float] = set()
    for level in raw_levels:
        if not isinstance(level, Mapping):
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"score question {qid!r} has an invalid level")
        raw_score = level.get("score")
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"score question {qid!r} has a non-numeric level score")
        score = float(raw_score)
        if not math.isfinite(score):
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"score question {qid!r} has a non-finite level score")
        if score in seen:
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"score question {qid!r} has duplicate level scores")
        seen.add(score)
        raw_description = level.get("description")
        description = raw_description.strip() if isinstance(raw_description, str) else ""
        entries.append((score, description))
    entries.sort(key=lambda entry: entry[0])
    return entries


def _choice_criteria(question: dict[str, Any], qid: str) -> dict[str, str | None]:
    raw_options = question.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"choice question {qid!r} has no options")
    criteria: dict[str, str | None] = {}
    for option in raw_options:
        if not isinstance(option, Mapping):
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"choice question {qid!r} has an invalid option")
        raw_key = option.get("key")
        if not isinstance(raw_key, str) or not raw_key:
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"choice question {qid!r} has an option without a key")
        if raw_key in criteria:
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"choice question {qid!r} has duplicate option keys")
        raw_description = option.get("description")
        description = raw_description.strip() if isinstance(raw_description, str) else ""
        criteria[raw_key] = description or None
    return criteria


def build_jev_questions(sdk: Any, questions: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the SDK question mapping keyed by our question ids."""
    if not questions:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "typed judge definition has no questions; no verdict was produced",
        )
    built: dict[str, Any] = {}
    for question in questions:
        qid = _question_id(question)
        if qid in built:
            raise JudgeExecutionError(JudgeErrorCode.JUDGE_CONFIGURATION, f"duplicate question id {qid!r}")
        qtype = question.get("type")
        instructions = _question_instructions(qid, question)
        if qtype == "noul":
            built[qid] = sdk.Noul(instructions=instructions)
        elif qtype == "choice":
            built[qid] = sdk.Choice(instructions=instructions, criteria=_choice_criteria(question, qid))
        elif qtype == "score":
            levels = _ordered_score_levels(question, qid)
            criteria = [description or f"score {score:g}" for score, description in levels]
            built[qid] = sdk.Score(instructions=instructions, criteria=criteria)
        else:
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                f"question {qid!r} has an unsupported type {qtype!r}",
            )
    return built


def _answer_for_question(response: Any, qid: str, qtype: str) -> Any:
    """Find one question's answer object from ``answers`` or a typed map."""
    answers = _read_field(response, "answers")
    if isinstance(answers, Mapping) and qid in answers:
        return answers[qid]
    typed_map_name = {"noul": "nouls", "choice": "choices", "score": "scores"}.get(qtype)
    if typed_map_name is not None:
        typed_map = _read_field(response, typed_map_name)
        if isinstance(typed_map, Mapping) and qid in typed_map:
            return typed_map[qid]
    return _MISSING


def _probability_value(raw: Any, qid: str, field: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} {field} must be a number",
        )
    value = float(raw)
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} {field} must be a finite probability in [0, 1]",
        )
    return value


def _sdk_level_index(key: Any, qid: str) -> int:
    if isinstance(key, bool):
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} score probability key {key!r} is not a level index",
        )
    if isinstance(key, int):
        return key
    if isinstance(key, str) and key.strip().isdigit():
        return int(key.strip())
    raise JudgeExecutionError(
        JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
        f"question {qid!r} score probability key {key!r} is not a level index",
    )


def _noul_answer_payload(qid: str, raw: Any) -> dict[str, Any]:
    raw_yes = _read_field(raw, "noul")
    if raw_yes is _MISSING or raw_yes is None:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} returned no noul probability",
        )
    p_yes = _probability_value(raw_yes, qid, "noul probability")
    return {
        "answer": p_yes >= 0.5,
        "probabilities": {"yes": p_yes, "no": 1.0 - p_yes},
    }


def _choice_answer_payload(qid: str, raw: Any) -> dict[str, Any]:
    choice = _read_field(raw, "choice")
    if not isinstance(choice, str) or not choice:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} returned no choice",
        )
    probabilities = _read_field(raw, "probabilities")
    if not isinstance(probabilities, Mapping) or not probabilities:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} returned no choice probabilities",
        )
    return {"answer": choice, "probabilities": {str(key): value for key, value in probabilities.items()}}


def _score_answer_payload(question: dict[str, Any], qid: str, raw: Any) -> dict[str, Any]:
    levels = _ordered_score_levels(question, qid)
    probabilities = _read_field(raw, "probabilities")
    if not isinstance(probabilities, Mapping) or not probabilities:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} returned no score probabilities",
        )
    by_index: dict[int, float] = {}
    for key, value in probabilities.items():
        index = _sdk_level_index(key, qid)
        if index in by_index:
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
                f"question {qid!r} returned duplicate score level {index}",
            )
        by_index[index] = _probability_value(value, qid, f"score probability for level {index}")
    if set(by_index) != set(range(len(levels))):
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} score probabilities do not cover its declared levels",
        )
    mapped = {f"{levels[index][0]:g}": by_index[index] for index in range(len(levels))}
    expected_score = sum(by_index[index] * levels[index][0] for index in range(len(levels)))
    return {"answer": expected_score, "probabilities": mapped}


def _answer_payload(question: dict[str, Any], qid: str, raw: Any) -> dict[str, Any]:
    qtype = question.get("type")
    raw_type = _read_field(raw, "type")
    if raw_type is not _MISSING and raw_type is not None and raw_type != qtype:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
            f"question {qid!r} expected a {qtype!r} answer, got {raw_type!r}",
        )
    if qtype == "noul":
        return _noul_answer_payload(qid, raw)
    if qtype == "choice":
        return _choice_answer_payload(qid, raw)
    if qtype == "score":
        return _score_answer_payload(question, qid, raw)
    raise JudgeExecutionError(
        JudgeErrorCode.JUDGE_CONFIGURATION,
        f"question {qid!r} has an unsupported type {qtype!r}",
    )


def answers_from_jev_response(response: Any, questions: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert an SDK response into our ``{qid: {answer, probabilities}}`` map.

    Accepts SDK response objects as well as duck-typed fixture dictionaries.
    Missing or structurally invalid answers are coded malformed responses.
    """
    answer_map: dict[str, Any] = {}
    for question in questions:
        qid = _question_id(question)
        qtype = str(question.get("type"))
        raw = _answer_for_question(response, qid, qtype)
        if raw is _MISSING or raw is None:
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_MALFORMED_RESPONSE,
                f"judge response is missing an answer for question {qid!r}",
            )
        answer_map[qid] = _answer_payload(question, qid, raw)
    return answer_map


def _usage_from_jev_response(response: Any) -> dict[str, Any] | None:
    usage = _read_field(response, "usage")
    if usage is _MISSING or usage is None:
        return None
    cleaned: dict[str, Any] = {}
    for key in _TOKEN_USAGE_KEYS:
        value = _read_field(usage, key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            cleaned[key] = int(value)
    return cleaned or None


def _with_identity(exc: JudgeExecutionError, identity: JudgeIdentity) -> JudgeExecutionError:
    """Preserve an error code while ensuring the resolved judge identity is set."""
    return JudgeExecutionError(exc.code, exc.detail, judge=identity)


async def probe_jev_backend(
    api_key: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = 10.0,
) -> JevProbeResult:
    """Probe the Jev backend: credentials valid and models endpoint reachable."""
    try:
        effective_base_url = _validated_base_url(base_url)
    except JudgeExecutionError as exc:
        return JevProbeResult(
            ok=False,
            detail=exc.detail,
            error_code=exc.code.value,
        )
    try:
        sdk = _load_sdk()
    except ImportError as exc:
        return JevProbeResult(
            ok=False,
            detail=str(exc),
            error_code=JudgeErrorCode.JUDGE_CONFIGURATION.value,
        )
    try:
        transport = await _awaited_transport(_build_egress_transport(effective_base_url))
        async with sdk.AsyncTypeSafeClient(
            api_key=api_key,
            base_url=effective_base_url,
            timeout=timeout_seconds,
            retry=_retry_policy(sdk),
            transport=transport,
        ) as client:
            await asyncio.wait_for(client.models.list(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        code = _classify_jev_failure(sdk, exc)
        _log.warning(
            "judge.jev_probe_failed",
            extra={"error_code": code.value, "exception_type": type(exc).__name__},
        )
        return JevProbeResult(
            ok=False,
            detail=_failure_detail(code, "probe"),
            error_code=code.value,
        )
    return JevProbeResult(
        ok=True,
        detail="Jev backend reachable: credentials accepted and the models endpoint responded",
        error_code=None,
    )


async def judge_questions_with_jev(
    *,
    api_key: str,
    questions: list[dict[str, Any]],
    content: str,
    pass_rule: dict[str, Any] | None,
    identity: JudgeIdentity,
    base_url: str | None = None,
    per_definition_seconds: float = 45.0,
    model: str | None = None,
) -> JudgeVerdict:
    """Judge a whole typed question set in one decision-model pass."""
    sdk = _require_sdk(identity)
    try:
        effective_base_url = _validated_base_url(base_url)
        sdk_questions = build_jev_questions(sdk, questions)

        async def _call() -> Any:
            transport = await _awaited_transport(_build_egress_transport(effective_base_url))
            async with sdk.AsyncTypeSafeClient(
                api_key=api_key,
                base_url=effective_base_url,
                timeout=per_definition_seconds,
                retry=_retry_policy(sdk),
                transport=transport,
            ) as client:
                return await client.system_one(state=content, questions=sdk_questions, model=model)

        response = await asyncio.wait_for(_call(), timeout=per_definition_seconds)
        answer_map = answers_from_jev_response(response, questions)
        verdicts, aggregate, passed = aggregate_typed_answers(questions, answer_map, pass_rule)
        confidence = derived_pass_confidence(verdicts, questions)
        verdict_identity = _identity_with_model(identity, response)
    except asyncio.CancelledError:
        raise
    except JudgeExecutionError as exc:
        raise _with_identity(exc, identity) from exc
    except Exception as exc:
        raise _judge_failure(sdk, identity, exc) from exc
    return stamp_verdict_cost(
        JudgeVerdict(
            outcome=JudgeOutcome.PASS if passed else JudgeOutcome.FAIL,
            score=aggregate,
            detail="",
            questions=verdicts,
            confidence=confidence,
            confidence_kind=JEV_CONFIDENCE_KIND,
            judge=verdict_identity,
            usage=_usage_from_jev_response(response),
            vetoed=any(item.vetoed for item in verdicts),
            question_set_hash=question_set_hash_from_parts(questions, pass_rule),
        )
    )


__all__ = [
    "JEV_CONFIDENCE_KIND",
    "JEV_DEFAULT_BASE_URL",
    "JEV_MODEL_CLASS",
    "JEV_SDK_VERSION",
    "JEV_VENDOR",
    "JevProbeResult",
    "answers_from_jev_response",
    "build_jev_questions",
    "judge_questions_with_jev",
    "probe_jev_backend",
]
