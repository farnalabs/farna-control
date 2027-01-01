"""Typed-judge confidence cascade, cost estimation and question-set hashing.

ADR 066 D7/D14/D15: the cascade lives inside the judge call and returns ONE
verdict. It thresholds on the verdict's derived pass-confidence (never a
max-level probability), runs at most one escalation rung, records every rung it
executed on the verdict, and turns a failed escalation into ``outcome=error``
instead of silently falling back to the primary rung.

Cost is an estimate, never an observation: each rung carries a ``cost_basis``
and an optional nominal ``estimated_cost_usd``. An absent usage figure is
``unpriced`` with ``estimated_cost_usd=None`` ("cost unavailable"), never $0.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from time import perf_counter
from typing import Any

from farna.core.check_engine.typed_judge.envelope import (
    CascadeRung,
    CostBasis,
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeOutcome,
    JudgeVerdict,
    error_verdict,
)

#: Nominal per-call reservation (USD) used for an estimate and the suite ledger.
#: Production token pricing does not exist yet (ADR 066 D14).
NOMINAL_RUNG_COST_USD = Decimal("0.001")

#: Primary plus at most one escalation rung.
MAX_CASCADE_RUNGS = 2


class CascadeReservationRejectedError(Exception):
    """Raised when an escalation reservation would exceed the suite budget.

    The suite orchestration subclasses this marker so judge layers can
    propagate a rejected reservation untouched instead of wrapping it into a
    per-case ``JudgeExecutionError`` verdict.
    """


#: The suite runner installs an async reserver for the escalation rung so the
#: extra nominal reservation is claimed BEFORE the rung runs, bounding overshoot.
_ESCALATION_RESERVER: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "typed_judge_escalation_reserver",
    default=None,
)


def set_escalation_reserver(
    reserver: Callable[[], Awaitable[None]] | None,
) -> Any:
    """Install the async escalation-rung reserver for the current context."""
    return _ESCALATION_RESERVER.set(reserver)


def reset_escalation_reserver(token: Any) -> None:
    """Restore the previous escalation-rung reserver."""
    _ESCALATION_RESERVER.reset(token)


async def reserve_escalation_rung() -> None:
    """Claim the escalation rung's nominal reservation before it runs."""
    reserver = _ESCALATION_RESERVER.get()
    if reserver is not None:
        await reserver()


def question_set_hash_from_parts(
    questions: list[dict[str, Any]],
    pass_rule: dict[str, Any] | None,
    verdict_kind: str = "assessment",
) -> str:
    """Stable sha256 over the question set (questions + pass rule + kind)."""
    payload = {
        "questions": questions,
        "pass_rule": pass_rule,
        "verdict_kind": verdict_kind,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def question_set_hash(config: Mapping[str, Any]) -> str:
    """Stable sha256 over a typed judge config's question-set identity."""
    raw_questions = config.get("questions")
    questions = [dict(q) for q in raw_questions if isinstance(q, Mapping)] if isinstance(raw_questions, list) else []
    raw_pass_rule = config.get("pass_rule")
    pass_rule = dict(raw_pass_rule) if isinstance(raw_pass_rule, Mapping) else None
    raw_kind = config.get("verdict_kind")
    verdict_kind = raw_kind if isinstance(raw_kind, str) and raw_kind else "assessment"
    return question_set_hash_from_parts(questions, pass_rule, verdict_kind)


@dataclass(frozen=True)
class CascadeSettings:
    """Effective cascade settings for one execution."""

    threshold: float
    escalate_to_backend_id: str


def _primary_kind_from_config(config: Mapping[str, Any]) -> JudgeConfidenceKind:
    backing = config.get("backing")
    if isinstance(backing, Mapping) and backing.get("kind") == "decision_model":
        return JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
    return JudgeConfidenceKind.MODEL_SELF_REPORTED


def cascade_settings(
    config: Mapping[str, Any],
    primary_kind: JudgeConfidenceKind,
) -> CascadeSettings | None:
    """Resolve the effective cascade settings for this execution.

    Defaults ON only for a vendor-claimed-calibrated primary (D7). For a
    model-self-reported primary it is opt-in: the stored config must say
    ``enabled: true``. An explicit ``enabled: false`` always disables it.
    """
    raw = config.get("cascade")
    if not isinstance(raw, Mapping):
        return None
    enabled = raw.get("enabled") is True if "enabled" in raw else primary_kind is JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
    if not enabled:
        return None
    raw_threshold = raw.get("threshold", 0.9)
    if isinstance(raw_threshold, bool) or not isinstance(raw_threshold, (int, float)):
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "cascade.threshold must be a number in [0, 1]",
        )
    threshold = float(raw_threshold)
    if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"cascade.threshold must be a finite number in [0, 1] (got {threshold})",
        )
    escalate_to = raw.get("escalate_to")
    if not isinstance(escalate_to, Mapping) or escalate_to.get("kind") != "model_backend":
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "cascade.escalate_to must name a model_backend backing",
        )
    backend_id = escalate_to.get("model_backend_id")
    if not isinstance(backend_id, str) or not backend_id.strip():
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "cascade.escalate_to.model_backend_id is required",
        )
    return CascadeSettings(threshold=threshold, escalate_to_backend_id=backend_id.strip())


def cascade_reservation_units(config: Mapping[str, Any]) -> int:
    """How many extra escalation reservations a definition may need (0 or 1).

    Used by the synchronous suite path, which cannot await a per-rung claim
    mid-call: it claims the worst-case extra reservation BEFORE the call.
    """
    raw = config.get("cascade")
    if not isinstance(raw, Mapping):
        return 0
    enabled = raw.get("enabled") is True if "enabled" in raw else _primary_kind_from_config(config) is JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
    if not enabled:
        return 0
    escalate_to = raw.get("escalate_to")
    backend_id = escalate_to.get("model_backend_id") if isinstance(escalate_to, Mapping) else None
    if not isinstance(backend_id, str) or not backend_id.strip():
        return 0
    return MAX_CASCADE_RUNGS - 1


def should_escalate(verdict: JudgeVerdict, threshold: float) -> bool:
    """Escalate when a produced verdict's derived pass-confidence is below cut."""
    if verdict.outcome is JudgeOutcome.ERROR:
        return False
    if verdict.confidence is None:
        return False
    return verdict.confidence < threshold


def _cost_for_verdict(verdict: JudgeVerdict) -> tuple[CostBasis, float | None]:
    """Derive a rung's cost provenance and nominal estimate from reported usage."""
    if verdict.usage is None:
        return CostBasis.UNPRICED, None
    if verdict.judge.mechanism == "decision_model":
        return CostBasis.VENDOR_REPORTED, float(NOMINAL_RUNG_COST_USD)
    return CostBasis.PROVIDER_REPORTED, float(NOMINAL_RUNG_COST_USD)


def stamp_verdict_cost(verdict: JudgeVerdict) -> JudgeVerdict:
    """Attach cost provenance/estimate to a single-rung verdict."""
    basis, estimated = _cost_for_verdict(verdict)
    return verdict.model_copy(update={"cost_basis": basis, "estimated_cost_usd": estimated})


def _rung_from_verdict(verdict: JudgeVerdict, rung: int, latency_ms: float | None) -> CascadeRung:
    return CascadeRung(
        rung=rung,
        judge=verdict.judge,
        outcome=verdict.outcome,
        score=verdict.score,
        confidence=verdict.confidence,
        confidence_kind=verdict.confidence_kind,
        latency_ms=latency_ms,
        usage=verdict.usage,
        cost_basis=verdict.cost_basis,
        estimated_cost_usd=verdict.estimated_cost_usd,
        vetoed=verdict.vetoed,
        error_code=verdict.error_code,
    )


def _aggregate_cost(rungs: list[CascadeRung]) -> tuple[CostBasis, float | None]:
    """Total estimated cost; unavailable when any rung has no figure."""
    if not rungs:
        return CostBasis.UNPRICED, None
    if any(rung.estimated_cost_usd is None or rung.cost_basis is CostBasis.UNPRICED for rung in rungs):
        return CostBasis.UNPRICED, None
    estimates = [rung.estimated_cost_usd for rung in rungs if rung.estimated_cost_usd is not None]
    bases = {rung.cost_basis for rung in rungs}
    if len(bases) != 1:
        # Mixed provenance has no single truthful basis class; report the
        # aggregate as unavailable rather than mislabelling it as one basis.
        return CostBasis.UNPRICED, None
    return next(iter(bases)), round(sum(estimates), 6)


async def _run_escalation_rung(
    escalation: Callable[[], Awaitable[JudgeVerdict]],
) -> tuple[JudgeVerdict, float | None]:
    """Run the escalation rung; a failure is an error verdict, never a fallback."""
    started = perf_counter()
    try:
        verdict = await escalation()
    except CascadeReservationRejectedError:
        # A suite-budget reservation rejection is an orchestration outcome, not
        # a judge-rung failure; never convert it into an error verdict row.
        raise
    except JudgeExecutionError as exc:
        verdict = error_verdict(exc.code, exc.detail, judge=exc.judge)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:
        verdict = error_verdict(
            JudgeErrorCode.JUDGE_UNAVAILABLE,
            "escalated judge rung failed unexpectedly; no verdict was produced",
        )
    latency_ms = round((perf_counter() - started) * 1000.0, 3)
    return stamp_verdict_cost(verdict), latency_ms


async def run_typed_cascade(
    config: Mapping[str, Any],
    *,
    primary_kind: JudgeConfidenceKind,
    primary: Callable[[], Awaitable[JudgeVerdict]],
    escalation: Callable[[], Awaitable[JudgeVerdict]],
) -> JudgeVerdict:
    """Execute the primary rung and, when needed, one escalation rung.

    Returns one verdict. A failed escalation is ``outcome=error`` with both
    rungs recorded; it never falls back to the primary rung.
    """
    qhash = question_set_hash(config)
    settings = cascade_settings(config, primary_kind)
    heuristic = settings is not None and primary_kind is JudgeConfidenceKind.MODEL_SELF_REPORTED
    started = perf_counter()
    first = stamp_verdict_cost(await primary()).model_copy(update={"question_set_hash": qhash, "cascade_heuristic": heuristic})
    first_latency_ms = round((perf_counter() - started) * 1000.0, 3)
    if settings is None or not should_escalate(first, settings.threshold):
        return first

    primary_rung = _rung_from_verdict(first, 0, first_latency_ms)
    await reserve_escalation_rung()
    second, second_latency_ms = await _run_escalation_rung(escalation)
    second = second.model_copy(update={"question_set_hash": qhash})
    second_rung = _rung_from_verdict(second, 1, second_latency_ms)
    rungs = [primary_rung, second_rung]
    cost_basis, estimated_cost = _aggregate_cost(rungs)
    return second.model_copy(
        update={
            "escalated": True,
            "cascade_heuristic": heuristic,
            "rungs": rungs,
            "cost_basis": cost_basis,
            "estimated_cost_usd": estimated_cost,
            "question_set_hash": qhash,
        }
    )


__all__ = [
    "MAX_CASCADE_RUNGS",
    "NOMINAL_RUNG_COST_USD",
    "CascadeReservationRejectedError",
    "CascadeSettings",
    "cascade_reservation_units",
    "cascade_settings",
    "question_set_hash",
    "question_set_hash_from_parts",
    "reserve_escalation_rung",
    "reset_escalation_reserver",
    "run_typed_cascade",
    "set_escalation_reserver",
    "should_escalate",
    "stamp_verdict_cost",
]
