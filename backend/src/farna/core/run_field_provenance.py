"""Per-field provenance table carried on every run surface (PROV-04).

A run record's facts do not all arrive the same way. This module builds the
run's per-field provenance table with the closed Beta reference-stack
vocabulary — ``observed``, ``derived with method``, ``reported with author``
and ``unavailable with reason`` — so the API response, the run record
interface, the first-run receipt and the signed evidence-pack run record carry
the SAME records without collapsing a class or dropping its qualifier.

The builder reads only stored run columns (never live configuration or a
credential) and is deterministic: the API detail response and the evidence
export compose the same table for the same row.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord

__all__ = [
    "build_run_field_provenance",
    "serialize_run_field_provenance",
]

#: Field identifiers carried by the provenance table. They mirror the run
#: record fields the table describes.
FIELD_STATUS = "status"
FIELD_TOTAL_COST_USD = "total_cost_usd"
FIELD_RUN_CLASSIFICATION_VALUE = "run_classification.value"
FIELD_DELIVERED_PR_URLS = "run_classification.delivered_pr_urls"

#: Named methods/author stamped on derived and reported records.
METHOD_TOTAL_COST_USD = "cost_components_sum"
METHOD_RUN_CLASSIFICATION = "pipeline_engine.classify_run"
AUTHOR_AGENT = "agent"

#: Reasons stamped on unavailable records. Each names WHY the fact is absent.
REASON_STATUS_UNAVAILABLE = "Run status has not been recorded."
REASON_TOTAL_COST_UNAVAILABLE = "Total cost has not been reported for this run."
REASON_CLASSIFICATION_UNAVAILABLE = "Run classification has not been recorded."
REASON_DELIVERED_PRS_UNAVAILABLE = "Delivered PR URLs have not been recorded for this run."


def _classification(run: Any) -> Mapping[str, Any] | None:
    raw = getattr(run, "run_classification", None)
    return raw if isinstance(raw, Mapping) else None


def _status_record(run: Any) -> ProvenanceRecord:
    raw_status = getattr(run, "status", None)
    if isinstance(raw_status, str) and raw_status.strip():
        return ProvenanceRecord(
            field=FIELD_STATUS,
            provenance_class=ProvenanceClass.OBSERVED,
            value=raw_status,
        )
    return ProvenanceRecord(
        field=FIELD_STATUS,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_STATUS_UNAVAILABLE,
    )


def _classification_value_record(classification: Mapping[str, Any] | None) -> ProvenanceRecord:
    raw_value = classification.get("value") if classification is not None else None
    if isinstance(raw_value, str) and raw_value.strip():
        return ProvenanceRecord(
            field=FIELD_RUN_CLASSIFICATION_VALUE,
            provenance_class=ProvenanceClass.DERIVED,
            value=raw_value,
            method=METHOD_RUN_CLASSIFICATION,
        )
    return ProvenanceRecord(
        field=FIELD_RUN_CLASSIFICATION_VALUE,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_CLASSIFICATION_UNAVAILABLE,
    )


def _delivered_pr_urls_record(classification: Mapping[str, Any] | None) -> ProvenanceRecord:
    raw_urls = classification.get("delivered_pr_urls") if classification is not None else None
    if isinstance(raw_urls, list) and not any(not isinstance(url, str) for url in raw_urls):
        return ProvenanceRecord(
            field=FIELD_DELIVERED_PR_URLS,
            provenance_class=ProvenanceClass.REPORTED,
            value=list(raw_urls),
            author=AUTHOR_AGENT,
        )
    return ProvenanceRecord(
        field=FIELD_DELIVERED_PR_URLS,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_DELIVERED_PRS_UNAVAILABLE,
    )


def _cost_display(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (Decimal, int, float)):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _total_cost_record(run: Any) -> ProvenanceRecord:
    cost = _cost_display(getattr(run, "total_cost_usd", None))
    if cost is not None:
        return ProvenanceRecord(
            field=FIELD_TOTAL_COST_USD,
            provenance_class=ProvenanceClass.DERIVED,
            value=cost,
            method=METHOD_TOTAL_COST_USD,
        )
    return ProvenanceRecord(
        field=FIELD_TOTAL_COST_USD,
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason=REASON_TOTAL_COST_UNAVAILABLE,
    )


def build_run_field_provenance(run: Any) -> list[ProvenanceRecord]:
    """Return the run's per-field provenance table in a stable order.

    Each record's class is never inferred from another: observed facts carry a
    value only, derived facts carry their method, reported facts carry their
    author and unavailable facts carry only their reason.
    """
    classification = _classification(run)
    return [
        _status_record(run),
        _classification_value_record(classification),
        _delivered_pr_urls_record(classification),
        _total_cost_record(run),
    ]


def serialize_run_field_provenance(run: Any) -> list[dict[str, Any]]:
    """Serialise the per-field table to JSON-safe records for signed artefacts."""
    return [record.model_dump(mode="json") for record in build_run_field_provenance(run)]
