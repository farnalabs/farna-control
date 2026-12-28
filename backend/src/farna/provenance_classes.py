"""Closed provenance-class vocabulary shared by governance and run snapshots."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class ProvenanceClass(StrEnum):
    """Closed provenance classes; a field's class never collapses to another."""

    OBSERVED = "observed"
    DERIVED = "derived"
    REPORTED = "reported"
    UNAVAILABLE = "unavailable"


PROVENANCE_CLASS_LABELS: Final[tuple[str, ...]] = (
    ProvenanceClass.OBSERVED.value,
    ProvenanceClass.DERIVED.value,
    ProvenanceClass.REPORTED.value,
    ProvenanceClass.UNAVAILABLE.value,
)

__all__ = ["PROVENANCE_CLASS_LABELS", "ProvenanceClass"]
