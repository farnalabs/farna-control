"""Scheduling boundary probes that are correct — pinned so they stay correct.

Each test here is one candidate inspected during a scheduling/dispatch defect
hunt that turned out to behave correctly. Pinning them costs nothing (all pure
functions, no DB, no clock dependency) and turns "looked right when I read it"
into an executable statement, so a later refactor of the cadence / catch-up /
coalescing arithmetic cannot silently move a boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import farna.core.cron_helpers as ch

_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _trigger_row(**overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "id": 1,
        "cron_expression": "0 * * * *",
        "cron_timezone": "UTC",
        "next_fire_at": _NOW + timedelta(hours=1),
        "last_fired_at": _NOW - timedelta(hours=2),
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestCronCadence:
    """``_cron_cadence_seconds`` — the measure the catch-up and alert probes use."""

    @pytest.mark.parametrize(
        ("expression", "timezone", "expected"),
        [
            ("0 9 * * *", "UTC", 86_400),
            ("0 9 * * *", "Europe/London", 86_400),
            ("*/5 * * * *", "UTC", 300),
            ("0 9 * * 1", "UTC", 604_800),
            ("0 0 1 * *", "UTC", 2_592_000),
        ],
    )
    def test_cadence_matches_the_expression(self, expression: str, timezone: str, expected: int) -> None:
        assert ch._cron_cadence_seconds(expression, timezone, _NOW) == expected

    def test_cadence_is_dst_aware_for_a_local_daily_trigger(self) -> None:
        """The day London springs forward is 23h long, not 24h."""
        spring_day = datetime(2026, 3, 28, 12, tzinfo=UTC)
        ordinary_day = datetime(2026, 3, 30, 12, tzinfo=UTC)

        assert ch._cron_cadence_seconds("0 9 * * *", "Europe/London", spring_day) == 82_800
        assert ch._cron_cadence_seconds("0 9 * * *", "Europe/London", ordinary_day) == 86_400


class TestMissedFireCatchupBounds:
    """``_is_catchup_eligible`` — the repair window for a consumed-but-unfired epoch."""

    def test_a_genuinely_missed_hourly_epoch_is_eligible(self) -> None:
        row = _trigger_row(last_fired_at=_NOW - timedelta(hours=2), next_fire_at=_NOW + timedelta(hours=1))

        assert ch._is_catchup_eligible(row, set(), _NOW) is True

    def test_a_fresh_fire_is_never_caught_up(self) -> None:
        """A trigger that fired 30 minutes ago is on schedule, not missed."""
        row = _trigger_row(last_fired_at=_NOW - timedelta(minutes=30), next_fire_at=_NOW + timedelta(minutes=30))

        assert ch._is_catchup_eligible(row, set(), _NOW) is False

    def test_a_row_this_tick_already_advanced_is_excluded(self) -> None:
        row = _trigger_row(last_fired_at=_NOW - timedelta(hours=2))

        assert ch._is_catchup_eligible(row, {row.id}, _NOW) is False

    def test_an_ancient_stale_row_is_outside_the_bounded_window(self) -> None:
        """A trigger disabled for a month and re-enabled is not re-fired."""
        row = _trigger_row(last_fired_at=_NOW - timedelta(days=30), next_fire_at=_NOW + timedelta(hours=1))

        assert ch._is_catchup_eligible(row, set(), _NOW) is False

    def test_a_weekly_cadence_falls_outside_the_bound(self) -> None:
        """``CATCHUP_BOUND_SECONDS`` (48h) cannot reach a 7-day epoch.

        This is the documented limit that makes ``_cron_fire_ttl_is_repairable``
        refuse a bounded queued TTL for long-cadence triggers: nothing would
        re-create a shed hash. Pinned so the two stay consistent.
        """
        row = _trigger_row(
            cron_expression="0 9 * * 1",
            last_fired_at=_NOW - timedelta(days=8),
            next_fire_at=_NOW + timedelta(hours=1),
        )

        assert ch._is_catchup_eligible(row, set(), _NOW) is False
        assert ch.CATCHUP_BOUND_SECONDS < 7 * 86_400

    @pytest.mark.parametrize(
        ("expression", "repairable"),
        [
            ("0 * * * *", True),  # 1h: inside 37.5min..46.75h
            ("0 9 * * *", True),  # 24h: inside
            ("*/5 * * * *", False),  # 5min: hash outlives the window
            ("0 9 * * 1", False),  # 7d: beyond the 48h bound
        ],
    )
    def test_queued_ttl_repairability_tracks_the_catchup_window(self, expression: str, repairable: bool) -> None:
        row = _trigger_row(cron_expression=expression)

        assert ch._cron_fire_ttl_is_repairable(row, _NOW) is repairable

    def test_a_naive_next_fire_at_is_not_mistaken_for_the_epoch(self) -> None:
        """The catch-up marker key is derived from ``next_fire_at``; a NULL row never reaches it."""
        row = _trigger_row(next_fire_at=None)

        assert ch._is_catchup_eligible(row, set(), _NOW) is False
        assert ch._missed_epoch_of(row, _NOW) is None
