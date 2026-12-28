"""Unit tests for the per-field run provenance table (PROV-04)."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.capability_manifest import ProvenanceClass, ProvenanceRecord
from farna.core.run_field_provenance import (
    AUTHOR_AGENT,
    FIELD_DELIVERED_PR_URLS,
    FIELD_RUN_CLASSIFICATION_VALUE,
    FIELD_STATUS,
    FIELD_TOTAL_COST_USD,
    METHOD_RUN_CLASSIFICATION,
    METHOD_TOTAL_COST_USD,
    build_run_field_provenance,
    serialize_run_field_provenance,
)


def _run(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "status": "complete",
        "total_cost_usd": None,
        "run_classification": {
            "value": "delivered",
            "delivered_pr_urls": ["https://github.com/farnalabs/farna-control/pull/1"],
        },
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _by_field(run: Any) -> dict[str, ProvenanceRecord]:
    return {record.field: record for record in build_run_field_provenance(run)}


def test_table_carries_every_class_with_its_qualifier() -> None:
    records = _by_field(_run())

    assert records[FIELD_STATUS].provenance_class is ProvenanceClass.OBSERVED
    assert records[FIELD_STATUS].value == "complete"
    assert records[FIELD_STATUS].method is None
    assert records[FIELD_STATUS].author is None
    assert records[FIELD_STATUS].reason is None

    classification = records[FIELD_RUN_CLASSIFICATION_VALUE]
    assert classification.provenance_class is ProvenanceClass.DERIVED
    assert classification.value == "delivered"
    assert classification.method == METHOD_RUN_CLASSIFICATION
    assert classification.author is None
    assert classification.reason is None

    delivered = records[FIELD_DELIVERED_PR_URLS]
    assert delivered.provenance_class is ProvenanceClass.REPORTED
    assert delivered.value == ["https://github.com/farnalabs/farna-control/pull/1"]
    assert delivered.author == AUTHOR_AGENT
    assert delivered.method is None
    assert delivered.reason is None

    cost = records[FIELD_TOTAL_COST_USD]
    assert cost.provenance_class is ProvenanceClass.UNAVAILABLE
    assert cost.value is None
    assert cost.reason == "Total cost has not been reported for this run."
    assert cost.method is None
    assert cost.author is None


def test_serialized_table_round_trips_without_collapsing_a_class() -> None:
    run = _run(total_cost_usd=Decimal("0.012345"))

    serialized = serialize_run_field_provenance(run)
    parsed = [ProvenanceRecord.model_validate(entry) for entry in serialized]

    assert parsed == build_run_field_provenance(run)
    assert [entry["provenance_class"] for entry in serialized] == [
        "observed",
        "derived",
        "reported",
        "derived",
    ]
    assert serialized[1]["method"] == METHOD_RUN_CLASSIFICATION
    assert serialized[2]["author"] == AUTHOR_AGENT
    assert serialized[3]["method"] == METHOD_TOTAL_COST_USD
    assert serialized[3]["value"] == "0.012345"


@pytest.mark.parametrize(
    ("raw_cost", "expected"),
    [
        (Decimal("1.5"), "1.5"),
        (7, "7"),
        (2.25, "2.25"),
        (" 3.00 ", "3.00"),
    ],
    ids=["decimal", "int", "float", "str"],
)
def test_total_cost_is_derived_with_the_named_method(raw_cost: Any, expected: str) -> None:
    record = _by_field(_run(total_cost_usd=raw_cost))[FIELD_TOTAL_COST_USD]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.method == METHOD_TOTAL_COST_USD
    assert record.value == expected


@pytest.mark.parametrize(
    "raw_cost",
    [None, True, False, "", "   ", object()],
    ids=["none", "true", "false", "blank", "space", "other"],
)
def test_missing_cost_is_unavailable_with_reason(raw_cost: Any) -> None:
    record = _by_field(_run(total_cost_usd=raw_cost))[FIELD_TOTAL_COST_USD]

    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "Total cost has not been reported for this run."


@pytest.mark.parametrize("raw_status", [None, "", "   ", 7], ids=["none", "blank", "space", "int"])
def test_missing_status_is_unavailable_with_reason(raw_status: Any) -> None:
    record = _by_field(_run(status=raw_status))[FIELD_STATUS]

    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "Run status has not been recorded."


@pytest.mark.parametrize(
    "classification",
    [None, [], "not-a-mapping"],
    ids=["none", "list", "str"],
)
def test_absent_classification_marks_both_fields_unavailable(classification: Any) -> None:
    records = _by_field(_run(run_classification=classification))

    value_record = records[FIELD_RUN_CLASSIFICATION_VALUE]
    assert value_record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert value_record.reason == "Run classification has not been recorded."

    urls_record = records[FIELD_DELIVERED_PR_URLS]
    assert urls_record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert urls_record.reason == "Delivered PR URLs have not been recorded for this run."


@pytest.mark.parametrize("raw_value", [None, "", "   ", 3], ids=["none", "blank", "space", "int"])
def test_blank_classification_value_is_unavailable(raw_value: Any) -> None:
    records = _by_field(_run(run_classification={"value": raw_value, "delivered_pr_urls": []}))

    record = records[FIELD_RUN_CLASSIFICATION_VALUE]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "Run classification has not been recorded."


@pytest.mark.parametrize(
    "raw_urls",
    [None, "https://github.com/farnalabs/farna-control/pull/1", ["ok", 7]],
    ids=["missing", "str", "non-string-entry"],
)
def test_non_list_delivered_pr_urls_is_unavailable(raw_urls: Any) -> None:
    records = _by_field(_run(run_classification={"value": "delivered", "delivered_pr_urls": raw_urls}))

    record = records[FIELD_DELIVERED_PR_URLS]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "Delivered PR URLs have not been recorded for this run."


def test_empty_delivered_pr_url_list_is_a_reported_value() -> None:
    records = _by_field(_run(run_classification={"value": "no_delivery", "delivered_pr_urls": []}))

    record = records[FIELD_DELIVERED_PR_URLS]
    assert record.provenance_class is ProvenanceClass.REPORTED
    assert record.author == AUTHOR_AGENT
    assert record.value is not None
    assert not record.value
