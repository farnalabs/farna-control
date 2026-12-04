"""Shared plan-context test double.

A minimal :class:`~farna.core.feature_flags.PlanContext` implementation that
reports every feature enabled. Used by BDD and unit tests that exercise a
route gated behind a default-OFF plan flag (the Assistant, FAR-2993) without
weakening the production default.

Kept here rather than in a suite-specific ``conftest`` so both the BDD shared
client fixture and standalone unit tests can reuse the one shape instead of
each defining their own copy.
"""

from __future__ import annotations

from typing import Any


class AllFeaturesPlanContext:
    """Plan context standing in for a plan that enables every feature."""

    def feature_enabled(self, name: str) -> bool:
        return True

    def list_enabled_features(self) -> list[Any]:
        return []

    def tier(self) -> str:
        return "team"

    def has_license_key(self) -> bool:
        return True


async def all_features_plan_context() -> AllFeaturesPlanContext:
    return AllFeaturesPlanContext()
