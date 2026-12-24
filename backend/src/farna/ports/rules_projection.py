"""Capability names and required sets for the rules-projection port contract."""

from __future__ import annotations

CAPABILITY_RULES_COMPILE = "rules.compile"
CAPABILITY_RULES_DIGEST_PIN = "rules.digest.pin"
CAPABILITY_RULES_DRIFT_DETECT = "rules.drift.detect"
CAPABILITY_RULES_PROJECT = "rules.project"

RULES_PROJECTION_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_RULES_COMPILE,
        CAPABILITY_RULES_DIGEST_PIN,
        CAPABILITY_RULES_DRIFT_DETECT,
        CAPABILITY_RULES_PROJECT,
    }
)

RULES_PROJECTION_OPTIONAL_CAPABILITIES: frozenset[str] = frozenset()

__all__ = [
    "CAPABILITY_RULES_COMPILE",
    "CAPABILITY_RULES_DIGEST_PIN",
    "CAPABILITY_RULES_DRIFT_DETECT",
    "CAPABILITY_RULES_PROJECT",
    "RULES_PROJECTION_OPTIONAL_CAPABILITIES",
    "RULES_PROJECTION_REQUIRED_CAPABILITIES",
]
