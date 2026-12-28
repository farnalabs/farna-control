"""Guardrail finding resolution logic (FAR-2028).

Re-exports and wraps the check finding resolver for guardrail-specific usage.
Guardrails are check definitions with check_type='guardrail', so they share
the same resolution and mute policy logic.
"""

from farna.core.checks.finding_resolver import (
    RESOLUTION_VALUES,
    FindingResolutionError,
    apply_mute_policy,
    compute_acceptance_rate,
    evaluate_mute_policy,
    resolve_finding,
    unmute_definition,
)

__all__ = [
    "RESOLUTION_VALUES",
    "FindingResolutionError",
    "apply_mute_policy",
    "compute_acceptance_rate",
    "evaluate_mute_policy",
    "resolve_finding",
    "unmute_definition",
]
