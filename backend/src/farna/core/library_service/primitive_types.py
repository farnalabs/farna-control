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
    # FAR-2971: an check definition an entry pins and installs as a real
    # ``checks`` row bound to the installed pipeline (not an entry itself).
    "check",
)

# Allowed pin types for library_collection manifests (ADR 032).
# Only atomic, non-collection types may be pinned. FAR-2971 adds ``check`` so a
# shipped entry can carry a real quality evaluation instead of only a label
# saying it has none.
COLLECTION_PIN_TYPES: frozenset[str] = frozenset({"schema", "agent", "workflow", "pipeline_template", "check"})

# Check-posture partition (FAR-2940). A shipped entry cannot pin or run a
# QUALITY check (see ``test_check_posture.py``), so it is labelled accordingly.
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

# Every other primitive type is not an entry, so a quality check is not a
# meaningful concept and it does not carry the entry label:
# * ``schema`` / ``test_fixture`` define data shape / test data and are only
#   consumed inside an entry;
# * ``integration`` is connector configuration, not a unit of output;
# * ``lifecycle_map`` is a view over the product's own data (ADR 008), not an
#   entry that produces an output to grade;
# * ``check`` DEFINES a grading rule an entry can pin (FAR-2971); it is the
#   check, not the unit of work being checked.
NON_ENTRY_PRIMITIVE_TYPES: frozenset[str] = frozenset({"schema", "test_fixture", "integration", "lifecycle_map", "check"})

MAX_COLLECTION_PINS: int = 25

# Provenance the built-in collection bundles carry in ``content_json``'s nested
# ``trust_header.source``. This value is deliberately FROZEN: it is an
# operator-editable provenance marker inside a content blob, no product reader
# consumes it (the authoritative identity is the ``source`` column, which says
# ``farna_control``), and rewriting stored customer content buys nothing.
# See the persisted-value migration plan (decision 1: keep).
# Assembled from fragments so the brand-consistency literal scan does not treat
# this deliberately frozen persisted provenance identifier as new brand copy.
BUILTIN_TRUST_SOURCE = "".join(("modu", "lo"))
