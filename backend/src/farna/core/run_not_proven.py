"""Compose the facts a run does not prove.

A green run summary must not read as though the run verified everything it
touched. This module composes the first-class NOT PROVEN list from the two
stored run records that state what Farna Control itself established:

* persisted seam coverage (``SeamCoverageStatement``), where every seam that is
  not ``enforced`` is a gap the run did not cover, and a missing (legacy)
  record is reported as unavailable rather than treated as full coverage;
* the run's per-field provenance table, where a ``reported`` fact arrived from
  an agent without independent verification and an ``unavailable`` fact was not
  recorded at all.

Only stored run columns are read, so the run-detail API and the signed
evidence-pack run record compose the same deterministic list for the same row.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.guardrails.coverage import SeamCoverageState, SeamCoverageStatement, parse_seam_coverage
from farna.core.run_field_provenance import build_run_field_provenance

__all__ = [
    "build_run_not_proven",
    "compose_not_proven",
]

_NOT_PROVEN_FIELD_CLASSES = frozenset({ProvenanceClass.REPORTED, ProvenanceClass.UNAVAILABLE})

LEGACY_SEAM_COVERAGE_NOT_PROVEN = "seam_coverage: guardrail seam coverage was not recorded for this run"


def compose_not_proven(
    seam_statements: Sequence[SeamCoverageStatement] | None,
    field_provenance: Sequence[ProvenanceRecord],
) -> list[str]:
    """Compose the NOT PROVEN list from parsed seam coverage and provenance.

    *seam_statements* is ``None`` when the run has no persisted seam coverage
    (a legacy row) — that unknown is reported, never collapsed into an empty
    list. An enforced seam is proven and produces no entry. A ``reported`` or
    ``unavailable`` field provenance record is an unverified or missing fact.
    """
    items: list[str] = []
    if seam_statements is None:
        items.append(LEGACY_SEAM_COVERAGE_NOT_PROVEN)
    else:
        for statement in seam_statements:
            if statement.state is SeamCoverageState.ENFORCED:
                continue
            items.append(f"{statement.seam}: {statement.reason}")
    for record in field_provenance:
        if record.provenance_class not in _NOT_PROVEN_FIELD_CLASSES:
            continue
        if record.provenance_class is ProvenanceClass.REPORTED:
            items.append(f"{record.field}: reported by {record.author}; not independently verified by Farna Control")
        else:
            items.append(f"{record.field}: {record.reason}")
    return items


def build_run_not_proven(run: Any) -> list[str]:
    """Compose the NOT PROVEN list from a run row's stored facts.

    Reads only the persisted ``seam_coverage_json`` column and the run's stored
    field-provenance inputs, never live configuration.
    """
    statements = parse_seam_coverage(getattr(run, "seam_coverage_json", None))
    return compose_not_proven(statements, build_run_field_provenance(run))
