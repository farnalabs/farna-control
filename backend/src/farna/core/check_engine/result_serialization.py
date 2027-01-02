"""Server-side display composition for persisted check results (ADR 066 D19).

The results UI renders the display text this module supplies verbatim: it never
composes a confidence label or a judge label itself. Every label is built
through :mod:`farna.core.check_engine.typed_judge.naming`, the single naming
owner (ADR 066 §0).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from farna.core.check_engine.typed_judge.envelope import CostBasis, JudgeConfidenceKind
from farna.core.check_engine.typed_judge.naming import (
    HEURISTIC_CASCADE_LABEL,
    backing_display,
    confidence_label,
    result_cost_label,
    suite_cost_label,
)


def _confidence_label(kind: Any) -> str | None:
    if not isinstance(kind, str) or not kind:
        return None
    try:
        return confidence_label(kind)
    except ValueError:
        return None


def _judge_display(judge: Any, confidence_kind: Any) -> str | None:
    if not isinstance(judge, dict):
        return None
    mechanism = judge.get("mechanism")
    if mechanism not in ("decision_model", "model_backend"):
        return None
    kind = confidence_kind if isinstance(confidence_kind, str) and confidence_kind else JudgeConfidenceKind.UNAVAILABLE.value
    vendor = judge.get("vendor") if isinstance(judge.get("vendor"), str) else None
    model = judge.get("model") if isinstance(judge.get("model"), str) else None
    try:
        return backing_display(kind=mechanism, vendor=vendor, model=model, confidence_kind=kind)
    except ValueError:
        return None


def _rung_payload(rung: Any) -> dict[str, Any] | None:
    if not isinstance(rung, dict):
        return None
    kind = rung.get("confidence_kind")
    return {
        "rung": rung.get("rung"),
        "judge": rung.get("judge"),
        "judge_display": _judge_display(rung.get("judge"), kind),
        "outcome": rung.get("outcome"),
        "score": rung.get("score"),
        "confidence": rung.get("confidence"),
        "confidence_kind": kind,
        "confidence_label": _confidence_label(kind),
        "latency_ms": rung.get("latency_ms"),
        "usage": rung.get("usage"),
        "cost_basis": rung.get("cost_basis") or CostBasis.UNPRICED.value,
        "estimated_cost_usd": rung.get("estimated_cost_usd"),
        "vetoed": bool(rung.get("vetoed", False)),
        "error_code": rung.get("error_code"),
    }


def _question_payload(question: Any) -> dict[str, Any] | None:
    if not isinstance(question, dict):
        return None
    return {
        "question_id": question.get("question_id"),
        "answer": question.get("answer"),
        "passed": question.get("passed"),
        "confidence": question.get("confidence"),
        "pass_confidence": question.get("pass_confidence"),
        "probabilities": question.get("probabilities"),
        "vetoed": bool(question.get("vetoed", False)),
        "detail": question.get("detail") or "",
    }


def _result_verdict_dict(er: Any) -> dict[str, Any]:
    raw = getattr(er, "judge_result_json", None)
    return raw if isinstance(raw, dict) else {}


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    return float(value)


def _confidence_kind(er: Any, verdict: dict[str, Any]) -> Any:
    row_kind = getattr(er, "judge_confidence_kind", None)
    return row_kind if isinstance(row_kind, str) and row_kind else verdict.get("confidence_kind")


def _collect_items(raw: Any, builder: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for item in raw:
        payload = builder(item)
        if payload is not None:
            items.append(payload)
    return items


def _cost_fields(er: Any, verdict: dict[str, Any]) -> tuple[str, float | None, bool]:
    row_basis = getattr(er, "cost_basis", None)
    cost_basis = row_basis if isinstance(row_basis, str) and row_basis else verdict.get("cost_basis")
    if not isinstance(cost_basis, str) or not cost_basis:
        cost_basis = CostBasis.UNPRICED.value
    estimated_cost = _numeric(getattr(er, "estimated_cost_usd", None))
    if estimated_cost is None:
        estimated_cost = _numeric(verdict.get("estimated_cost_usd"))
    cost_available = cost_basis != CostBasis.UNPRICED.value and estimated_cost is not None
    return cost_basis, estimated_cost, cost_available


def _cost_applicable(verdict: dict[str, Any]) -> bool:
    """Whether cost labelling applies to this result (a judge result, not a deterministic check)."""
    return bool(verdict.get("judge") or verdict.get("rungs") or verdict.get("cost_basis") or verdict.get("estimated_cost_usd") is not None)


def _question_set_hash(er: Any, verdict: dict[str, Any]) -> str | None:
    row_hash = getattr(er, "question_set_hash", None)
    value = row_hash if isinstance(row_hash, str) and row_hash else verdict.get("question_set_hash")
    return value if isinstance(value, str) else None


def summarize_suite_costs(displays: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compose a suite/run-level estimated-cost total and its server label.

    A total is unavailable when any cost-applicable check result is unpriced:
    a partial sum is never presented as the suite's total.
    """
    applicable = [d for d in displays if d.get("cost_applicable")]
    if not applicable:
        return {
            "suite_estimated_cost_usd": None,
            "suite_cost_label": suite_cost_label(available=False, has_results=False),
        }
    if any(not d.get("cost_available") for d in applicable):
        return {
            "suite_estimated_cost_usd": None,
            "suite_cost_label": suite_cost_label(available=False, has_results=True),
        }
    total = round(sum(float(d["estimated_cost_usd"]) for d in applicable if d.get("estimated_cost_usd") is not None), 6)
    return {
        "suite_estimated_cost_usd": total,
        "suite_cost_label": suite_cost_label(available=True, has_results=True),
    }


def serialize_result_display(er: Any) -> dict[str, Any]:
    """Serialise the display/provenance fields for one persisted check result."""
    verdict = _result_verdict_dict(er)
    confidence_kind = _confidence_kind(er, verdict)
    judge = verdict.get("judge")
    questions = _collect_items(verdict.get("questions"), _question_payload)
    rungs = _collect_items(verdict.get("rungs"), _rung_payload)
    cost_basis, estimated_cost, cost_available = _cost_fields(er, verdict)
    cost_applicable = _cost_applicable(verdict)
    question_set_hash = _question_set_hash(er, verdict)
    row_outcome = getattr(er, "outcome", None)
    outcome = row_outcome if isinstance(row_outcome, str) else verdict.get("outcome")
    heuristic = verdict.get("cascade_heuristic") is True
    return {
        "outcome": outcome,
        "escalated": getattr(er, "escalated", False) is True,
        "cascade_heuristic": heuristic,
        "cascade_heuristic_label": HEURISTIC_CASCADE_LABEL if heuristic else None,
        "vetoed": verdict.get("vetoed") is True,
        "confidence": verdict.get("confidence"),
        "confidence_kind": confidence_kind,
        "confidence_label": _confidence_label(confidence_kind),
        "judge_display": _judge_display(judge, confidence_kind),
        "questions": questions,
        "rungs": rungs,
        "question_set_hash": question_set_hash,
        "cost_basis": cost_basis,
        "estimated_cost_usd": estimated_cost,
        "cost_available": cost_available,
        "cost_applicable": cost_applicable,
        "cost_label": result_cost_label(cost_available=cost_available, cost_basis=cost_basis) if cost_applicable else None,
    }


__all__ = ["serialize_result_display", "summarize_suite_costs"]
