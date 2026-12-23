"""FAR-2812: the first-class NOT PROVEN list for a run.

The composer reads the run's persisted seam coverage and per-field provenance
so the run-detail API and the signed evidence-pack run record list the same
uncovered or unverified facts. A missing (legacy) coverage record is reported
honestly rather than collapsed into full coverage; an empty list is the
explicit contract when nothing is reported as not proven.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.guardrails.coverage import (
    RUNTIME_LOOP_UNAVAILABLE_REASON,
    SEAM_INGESTION_EDGE,
    SEAM_NODE_OUTPUT_EDGE,
    SEAM_RUNTIME_LOOP,
    SeamCoverageProvenance,
    SeamCoverageState,
    SeamCoverageStatement,
)
from farna.core.run_not_proven import (
    LEGACY_SEAM_COVERAGE_NOT_PROVEN,
    build_run_not_proven,
    compose_not_proven,
)


def _seam(
    seam: str,
    state: SeamCoverageState,
    reason: str,
) -> SeamCoverageStatement:
    return SeamCoverageStatement(
        seam=seam,
        state=state,
        provenance=SeamCoverageProvenance.ATTESTED if state is SeamCoverageState.ENFORCED else SeamCoverageProvenance.DERIVED,
        reason=reason,
    )


def _reported_urls() -> ProvenanceRecord:
    return ProvenanceRecord(
        field="run_classification.delivered_pr_urls",
        provenance_class=ProvenanceClass.REPORTED,
        value=["https://github.com/farnalabs/farna-control/pull/1"],
        author="agent",
    )


def _unavailable_cost() -> ProvenanceRecord:
    return ProvenanceRecord(
        field="total_cost_usd",
        provenance_class=ProvenanceClass.UNAVAILABLE,
        reason="Total cost has not been reported for this run.",
    )


def _observed_status() -> ProvenanceRecord:
    return ProvenanceRecord(
        field="status",
        provenance_class=ProvenanceClass.OBSERVED,
        value="complete",
    )


def _derived_classification() -> ProvenanceRecord:
    return ProvenanceRecord(
        field="run_classification.value",
        provenance_class=ProvenanceClass.DERIVED,
        value="delivered",
        method="pipeline_engine.classify_run",
    )


def test_compose_not_proven_lists_non_enforced_seams_in_order() -> None:
    statements = [
        _seam(SEAM_INGESTION_EDGE, SeamCoverageState.ENFORCED, "2 ingestion-edge guardrail(s) evaluated at run creation"),
        _seam(SEAM_NODE_OUTPUT_EDGE, SeamCoverageState.DEGRADED, "1 node-output guardrail bound but none evaluated"),
        _seam(SEAM_RUNTIME_LOOP, SeamCoverageState.NOT_APPLICABLE, RUNTIME_LOOP_UNAVAILABLE_REASON),
    ]

    result = compose_not_proven(statements, [])

    assert result == [
        "node_output_edge: 1 node-output guardrail bound but none evaluated",
        f"runtime_loop: {RUNTIME_LOOP_UNAVAILABLE_REASON}",
    ]


def test_compose_not_proven_is_empty_when_all_seams_enforced_and_provenance_verified() -> None:
    statements = [
        _seam(SEAM_INGESTION_EDGE, SeamCoverageState.ENFORCED, "ingestion edge enforced"),
        _seam(SEAM_NODE_OUTPUT_EDGE, SeamCoverageState.ENFORCED, "node output edge enforced"),
        _seam(SEAM_RUNTIME_LOOP, SeamCoverageState.ENFORCED, "runtime loop enforced"),
    ]

    result = compose_not_proven(statements, [_observed_status(), _derived_classification()])

    assert not result


def test_compose_not_proven_reports_legacy_coverage_and_unverified_fields() -> None:
    result = compose_not_proven(None, [_observed_status(), _reported_urls(), _unavailable_cost()])

    assert result == [
        LEGACY_SEAM_COVERAGE_NOT_PROVEN,
        "run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control",
        "total_cost_usd: Total cost has not been reported for this run.",
    ]


def test_build_run_not_proven_reads_persisted_coverage_and_provenance() -> None:
    run = SimpleNamespace(
        seam_coverage_json=[
            {
                "seam": SEAM_INGESTION_EDGE,
                "state": "enforced",
                "provenance": "attested",
                "reason": "2 ingestion-edge guardrail(s) evaluated at run creation",
            },
            {
                "seam": SEAM_NODE_OUTPUT_EDGE,
                "state": "degraded",
                "provenance": "attested",
                "reason": "1 node-output guardrail failed to evaluate",
            },
            {
                "seam": SEAM_RUNTIME_LOOP,
                "state": "not_applicable",
                "provenance": "derived",
                "reason": RUNTIME_LOOP_UNAVAILABLE_REASON,
            },
        ],
        status="complete",
        run_classification={"value": "delivered", "delivered_pr_urls": ["https://github.com/farnalabs/farna-control/pull/1"]},
        total_cost_usd=Decimal("1.25"),
    )

    result = build_run_not_proven(run)

    assert result == [
        "node_output_edge: 1 node-output guardrail failed to evaluate",
        f"runtime_loop: {RUNTIME_LOOP_UNAVAILABLE_REASON}",
        "run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control",
    ]


def test_build_run_not_proven_reports_missing_coverage_on_legacy_row() -> None:
    run = SimpleNamespace(
        seam_coverage_json=None,
        status="complete",
        run_classification=None,
        total_cost_usd=None,
    )

    result = build_run_not_proven(run)

    assert result == [
        LEGACY_SEAM_COVERAGE_NOT_PROVEN,
        "run_classification.value: Run classification has not been recorded.",
        "run_classification.delivered_pr_urls: Delivered PR URLs have not been recorded for this run.",
        "total_cost_usd: Total cost has not been reported for this run.",
    ]
