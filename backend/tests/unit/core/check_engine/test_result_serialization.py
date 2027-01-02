"""Server-side result display composition (ADR 066 D19)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from farna.core.check_engine.result_serialization import serialize_result_display, summarize_suite_costs


def _row(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "outcome": "pass",
        "judge_confidence_kind": "vendor_claimed_calibrated",
        "escalated": False,
        "question_set_hash": "abc123",
        "cost_basis": "vendor_reported",
        "estimated_cost_usd": 0.001,
        "judge_result_json": {
            "outcome": "pass",
            "confidence": 0.8,
            "confidence_kind": "vendor_claimed_calibrated",
            "vetoed": False,
            "judge": {"mechanism": "decision_model", "vendor": "jev", "model": None},
            "questions": [
                {
                    "question_id": "grounded",
                    "answer": True,
                    "passed": True,
                    "confidence": 1.0,
                    "pass_confidence": 0.8,
                    "probabilities": {"yes": 0.8, "no": 0.2},
                    "vetoed": False,
                    "detail": "",
                }
            ],
            "rungs": [
                {
                    "rung": 0,
                    "judge": {"mechanism": "decision_model", "vendor": "jev"},
                    "outcome": "fail",
                    "score": 0.4,
                    "confidence": 0.4,
                    "confidence_kind": "vendor_claimed_calibrated",
                    "latency_ms": 12.5,
                    "usage": None,
                    "cost_basis": "unpriced",
                    "estimated_cost_usd": None,
                    "vetoed": False,
                    "error_code": None,
                }
            ],
        },
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_serializes_questions_rungs_and_naming_labels() -> None:
    payload = serialize_result_display(_row())
    assert payload["confidence_label"] == "Vendor-claimed calibrated"
    assert payload["judge_display"] == "Typed questions — Jev (System One model)"
    assert payload["confidence"] == pytest.approx(0.8)
    assert payload["confidence_kind"] == "vendor_claimed_calibrated"
    assert payload["question_set_hash"] == "abc123"
    assert payload["questions"][0]["question_id"] == "grounded"
    assert payload["questions"][0]["probabilities"] == {"yes": 0.8, "no": 0.2}
    assert payload["rungs"][0]["judge_display"] == "Typed questions — Jev (System One model)"
    assert payload["rungs"][0]["confidence_label"] == "Vendor-claimed calibrated"
    assert payload["cost_basis"] == "vendor_reported"
    assert payload["estimated_cost_usd"] == pytest.approx(0.001)
    assert payload["cost_available"] is True
    assert payload["cost_applicable"] is True
    assert payload["cost_label"] == "Vendor-reported estimate"
    assert payload["cascade_heuristic"] is False
    assert payload["cascade_heuristic_label"] is None


def test_model_self_reported_judge_label_uses_the_evidence_phrase() -> None:
    verdict = {
        "confidence_kind": "model_self_reported",
        "judge": {"mechanism": "model_backend", "vendor": "openrouter", "model": "qwen"},
    }
    payload = serialize_result_display(_row(judge_confidence_kind=None, judge_result_json=verdict))
    assert payload["confidence_label"] == "Model self-reported"
    assert payload["judge_display"] == "Typed questions — qwen via openrouter (LLM, self-reported confidence)"


def test_absent_estimate_is_unpriced_and_cost_unavailable() -> None:
    payload = serialize_result_display(
        _row(
            judge_confidence_kind=None,
            cost_basis=None,
            estimated_cost_usd=None,
            judge_result_json={"confidence_kind": "unavailable", "judge": {"mechanism": "unknown"}},
        )
    )
    assert payload["cost_basis"] == "unpriced"
    assert payload["estimated_cost_usd"] is None
    assert payload["cost_available"] is False
    assert payload["cost_applicable"] is True
    assert payload["cost_label"] == "Cost unavailable"
    assert payload["confidence_label"] == "Unavailable"
    assert payload["judge_display"] is None


def test_non_judge_result_has_no_cost_label_or_heuristic_label() -> None:
    payload = serialize_result_display(_row(cost_basis=None, estimated_cost_usd=None, judge_result_json=None))
    assert payload["cost_applicable"] is False
    assert payload["cost_label"] is None
    assert payload["cascade_heuristic"] is False
    assert payload["cascade_heuristic_label"] is None


def test_heuristic_cascade_label_is_server_composed() -> None:
    verdict = {
        "confidence_kind": "model_self_reported",
        "cascade_heuristic": True,
        "judge": {"mechanism": "model_backend"},
    }
    payload = serialize_result_display(_row(judge_confidence_kind=None, judge_result_json=verdict))
    assert payload["cascade_heuristic"] is True
    assert payload["cascade_heuristic_label"] == "Heuristic cascade (model self-reported)"


def test_provider_reported_and_unknown_cost_bases_have_distinct_labels() -> None:
    provider = serialize_result_display(_row(cost_basis="provider_reported"))
    assert provider["cost_label"] == "Provider-reported estimate"
    unknown = serialize_result_display(_row(cost_basis="custom_basis"))
    assert unknown["cost_label"] == "Estimated"


def test_summarize_suite_costs_handles_empty_non_judge_and_priced_results() -> None:
    empty = summarize_suite_costs([])
    assert empty["suite_estimated_cost_usd"] is None
    assert empty["suite_cost_label"] == "Cost unavailable"

    deterministic = summarize_suite_costs([serialize_result_display(_row(cost_basis=None, estimated_cost_usd=None, judge_result_json=None))])
    assert deterministic["suite_estimated_cost_usd"] is None
    assert deterministic["suite_cost_label"] == "Cost unavailable"

    priced = summarize_suite_costs([serialize_result_display(_row())])
    assert priced["suite_estimated_cost_usd"] == pytest.approx(0.001)
    assert priced["suite_cost_label"] == "Estimated suite cost"


def test_summarize_suite_costs_is_unavailable_when_any_judge_result_is_unpriced() -> None:
    priced = serialize_result_display(_row())
    unpriced = serialize_result_display(_row(cost_basis="unpriced", estimated_cost_usd=None))
    summary = summarize_suite_costs([priced, unpriced])
    assert summary["suite_estimated_cost_usd"] is None
    assert summary["suite_cost_label"] == "Suite cost unavailable"


def test_malformed_nested_items_are_skipped_and_mock_rows_are_safe() -> None:
    payload = serialize_result_display(
        _row(
            judge_result_json={
                "questions": ["bad", {"question_id": "q"}],
                "rungs": [None, {"rung": 0, "outcome": "pass", "confidence_kind": "bogus"}],
                "vetoed": True,
                "confidence": 0.2,
            }
        )
    )
    assert [item["question_id"] for item in payload["questions"]] == ["q"]
    assert len(payload["rungs"]) == 1
    assert payload["rungs"][0]["confidence_label"] is None
    assert payload["vetoed"] is True

    mock_payload = serialize_result_display(MagicMock())
    assert mock_payload["escalated"] is False
    assert mock_payload["cost_basis"] == "unpriced"
    assert mock_payload["estimated_cost_usd"] is None
    assert not mock_payload["questions"]
    assert not mock_payload["rungs"]


def test_non_dict_result_json_and_invalid_labels_degrade_to_none() -> None:
    payload = serialize_result_display(_row(judge_result_json="not-a-dict", judge_confidence_kind="unknown_kind", question_set_hash=None))
    assert payload["confidence_kind"] == "unknown_kind"
    assert payload["confidence_label"] is None
    assert payload["judge_display"] is None
    assert payload["question_set_hash"] is None
    assert not payload["questions"]
    assert not payload["rungs"]


def test_unsupported_judge_mechanism_and_invalid_confidence_kind_degrade_to_none() -> None:
    unsupported = serialize_result_display(
        _row(
            judge_result_json={
                "confidence_kind": "vendor_claimed_calibrated",
                "judge": {"mechanism": "legacy_prompt", "vendor": "jev"},
            }
        )
    )
    assert unsupported["judge_display"] is None

    invalid_kind = serialize_result_display(
        _row(
            judge_confidence_kind="not-a-confidence-kind",
            judge_result_json={
                "confidence_kind": "not-a-confidence-kind",
                "judge": {"mechanism": "decision_model", "vendor": "jev"},
            },
        )
    )
    assert invalid_kind["judge_display"] is None


def test_decimal_row_estimate_is_accepted() -> None:
    from decimal import Decimal

    payload = serialize_result_display(
        _row(
            estimated_cost_usd=Decimal("0.002"),
            judge_result_json={"confidence_kind": "unavailable", "judge": {"mechanism": "decision_model"}},
        )
    )

    assert payload["estimated_cost_usd"] == pytest.approx(0.002)
    assert payload["cost_available"] is True


def test_boolean_and_non_numeric_row_estimates_are_rejected() -> None:
    boolean_row = serialize_result_display(_row(estimated_cost_usd=True))
    assert boolean_row["estimated_cost_usd"] is None
    assert boolean_row["cost_available"] is False

    numeric_string_row = serialize_result_display(_row(estimated_cost_usd="0.002"))
    assert numeric_string_row["estimated_cost_usd"] is None
    assert numeric_string_row["cost_available"] is False
