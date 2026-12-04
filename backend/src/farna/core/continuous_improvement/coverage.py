"""Coverage records for the continuous-improvement entries.

A run that finds nothing must still prove it ran. The coverage record is that
negative evidence: the deterministic list of scopes the run checked, how many
findings it produced, and how many were suppressed as duplicates. It is built
from what the run *observed* (the executed scopes), never from a model's claim
that it looked.

The module is pure. The runtime persists the record; this module only defines
and validates its shape.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

COVERAGE_OUTCOME_FOUND = "found"
COVERAGE_OUTCOME_NOTHING_FOUND = "nothing_found"
COVERAGE_OUTCOME_DUPLICATE = "duplicate_suppressed"

#: The closed outcome vocabulary (mirrored by the DB CHECK constraint).
COVERAGE_OUTCOMES: frozenset[str] = frozenset({COVERAGE_OUTCOME_FOUND, COVERAGE_OUTCOME_NOTHING_FOUND, COVERAGE_OUTCOME_DUPLICATE})


def _normalise_checked(checked: tuple[str, ...]) -> tuple[str, ...]:
    """Return the scopes in document order, stripped, de-duplicated and non-empty.

    An empty or whitespace-only scope is dropped. If nothing remains the caller
    supplied no evidence of what it checked, which is a programming error rather
    than an idle run: a run that found nothing still checked something.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for scope in checked:
        text = (scope or "").strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    if not ordered:
        raise ValueError("a coverage record must name at least one checked scope")
    return tuple(ordered)


def coverage_outcome(*, findings_found: int, emitted: int, suppressed: int) -> str:
    """Return the outcome for a run's finding counts."""
    if suppressed > 0 and emitted == 0:
        return COVERAGE_OUTCOME_DUPLICATE
    if findings_found > 0:
        return COVERAGE_OUTCOME_FOUND
    return COVERAGE_OUTCOME_NOTHING_FOUND


@dataclass(frozen=True)
class CoverageReport:
    """What a run checked and what it produced."""

    checked: tuple[str, ...]
    findings_found: int
    emitted: int
    suppressed: int
    outcome: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation for the node output and row."""
        return {
            "checked": list(self.checked),
            "findings_found": self.findings_found,
            "emitted": self.emitted,
            "suppressed": self.suppressed,
            "outcome": self.outcome,
        }


def build_coverage_report(
    *,
    checked: tuple[str, ...],
    findings_found: int,
    emitted: int,
    suppressed: int,
) -> CoverageReport:
    """Build a validated coverage report.

    ``emitted`` plus ``suppressed`` must equal ``findings_found`` — every finding
    is either emitted or suppressed, never silently dropped between them.
    """
    if findings_found < 0 or emitted < 0 or suppressed < 0:
        raise ValueError("coverage counts must not be negative")
    if emitted + suppressed != findings_found:
        raise ValueError("emitted + suppressed must equal findings_found")
    scopes = _normalise_checked(checked)
    return CoverageReport(
        checked=scopes,
        findings_found=findings_found,
        emitted=emitted,
        suppressed=suppressed,
        outcome=coverage_outcome(findings_found=findings_found, emitted=emitted, suppressed=suppressed),
    )
