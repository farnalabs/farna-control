"""Canonical set of library-primitive types. Single source of truth for the
DB CHECK constraint, the community-service validation, and the route-layer
Pydantic filters. Every site that enumerates valid types MUST import from here.
"""

from __future__ import annotations

PRIMITIVE_TYPES: tuple[str, ...] = (
    "schema",
    "agent",
    "workflow",
    "pipeline_template",
    "test_fixture",
    "composite",
    "integration",
    "lifecycle_map",
    "library_collection",
    # FAR-2971: an eval definition an entry pins and installs as a real
    # ``evals`` row bound to the installed pipeline (not an entry itself).
    "eval",
)

# Allowed pin types for library_collection manifests (ADR 032).
# Only atomic, non-collection types may be pinned. FAR-2971 adds ``eval`` so a
# shipped entry can carry a real quality evaluation instead of only a label
# saying it has none.
COLLECTION_PIN_TYPES: frozenset[str] = frozenset({"schema", "agent", "workflow", "pipeline_template", "eval"})

# Eval-posture partition (FAR-2940). A shipped entry cannot pin or run a
# QUALITY eval (see ``test_eval_posture.py``), so it is labelled accordingly.
# This split classifies every primitive type as an entry or not, so a new type
# cannot ship unclassified (the exhaustive-partition test guards drift).

# Primitive types offered to a customer as a unit of work ("entries"): each one
# runs something and produces an output that could, in principle, be graded.
ENTRY_PRIMITIVE_TYPES: frozenset[str] = frozenset(
    {
        "library_collection",
        "pipeline_template",
        "workflow",
        "composite",
        "agent",
    }
)

# Every other primitive type is not an entry, so a quality eval is not a
# meaningful concept and it does not carry the entry label:
# * ``schema`` / ``test_fixture`` define data shape / test data and are only
#   consumed inside an entry;
# * ``integration`` is connector configuration, not a unit of output;
# * ``lifecycle_map`` is a view over the product's own data (ADR 008), not an
#   entry that produces an output to grade;
# * ``eval`` DEFINES a grading rule an entry can pin (FAR-2971); it is the
#   check, not the unit of work being checked.
NON_ENTRY_PRIMITIVE_TYPES: frozenset[str] = frozenset({"schema", "test_fixture", "integration", "lifecycle_map", "eval"})

MAX_COLLECTION_PINS: int = 25
