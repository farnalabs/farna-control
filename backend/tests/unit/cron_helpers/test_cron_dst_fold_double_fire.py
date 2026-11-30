"""Cron scheduling: a DST fall-back must not serve one wall time twice.

``compute_next_fire`` is the single advance primitive the cron scheduler uses
(``_advance_cron_next_fire`` and ``_advance_catchup_epoch`` both call it with
``after=now``): every tick selects the rows whose ``next_fire_at`` is due,
consumes the epoch, and computes the NEXT fire from the instant it just fired.

In a timezone with a fall-back transition, a wall time inside the repeated hour
occurs TWICE. ``croniter`` returns the FIRST occurrence when the base is before
the transition, but the SECOND occurrence when the base already lies inside the
repeated hour — which is exactly the scheduler's position one tick after it
fired the first occurrence. The scheduler therefore fired the same wall time
twice, contradicting both ``compute_next_fire``'s documented contract
("ambiguous local times use the first occurrence") and Unix-cron behaviour
(a repeated hour never re-runs a job).

These tests drive the real primitive in the real order; ``static`` regression
here means a customer's nightly 01:30 job runs twice, once a year.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from farna.core.cron_helpers import compute_next_fire

#: Europe/London falls back at 02:00 BST on 2026-10-25 (01:00Z): the local hour
#: 01:00-01:59 happens twice.
_LONDON_TZ = "Europe/London"
_LONDON_FALL_BACK_DAY = datetime(2026, 10, 25, tzinfo=UTC).date()

#: America/New_York falls back at 02:00 EDT on 2026-11-01 (06:00Z): the local
#: hour 01:00-01:59 happens twice.
_NY_TZ = "America/New_York"
_NY_FALL_BACK_DAY = datetime(2026, 11, 1, tzinfo=UTC).date()


def _local(moment: datetime, tz_name: str) -> datetime:
    return moment.astimezone(ZoneInfo(tz_name))


def _fire_sequence(expression: str, tz_name: str, start: datetime, count: int) -> list[datetime]:
    """The scheduler's advance loop, exactly as the tick performs it."""
    fires: list[datetime] = []
    next_fire = compute_next_fire(expression, after=start, timezone=tz_name)
    for _ in range(count):
        fires.append(next_fire)
        next_fire = compute_next_fire(expression, after=next_fire, timezone=tz_name)
    return fires


class TestAmbiguousHourIsServedOnce:
    """A wall time inside the repeated hour must fire once, not twice."""

    def test_advance_from_just_after_the_first_occurrence_skips_the_second(self) -> None:
        """The scheduler's advance step, verbatim.

        The first occurrence of local 01:30 on 2026-11-01 in New York is
        05:30Z. One tick later the scheduler advances from ``first + 12s`` —
        which must land on the NEXT day's 01:30, never on the second
        occurrence an hour later.
        """
        first = compute_next_fire(
            "30 1 * * *",
            after=datetime(2026, 10, 31, 12, tzinfo=UTC),
            timezone=_NY_TZ,
        )
        assert first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)  # 01:30 EDT (fold=0)
        assert _local(first, _NY_TZ).fold == 0

        advanced = compute_next_fire("30 1 * * *", after=first + timedelta(seconds=12), timezone=_NY_TZ)

        assert advanced == datetime(2026, 11, 2, 6, 30, tzinfo=UTC), "the advance re-served the 01:30 wall time (second occurrence 06:30Z on 2026-11-01) instead of skipping to the next day"

    def test_daily_trigger_fires_once_per_wall_clock_day_across_fall_back(self) -> None:
        """A full loop across the transition: one fire per local date."""
        fires = _fire_sequence("30 1 * * *", _LONDON_TZ, datetime(2026, 10, 23, 12, tzinfo=UTC), count=5)
        local_dates = [_local(f, _LONDON_TZ).date() for f in fires]

        assert len(local_dates) == len(set(local_dates)), f"a wall date fired twice: {local_dates}"
        assert _LONDON_FALL_BACK_DAY in local_dates

    def test_hourly_trigger_does_not_repeat_the_fold_hour(self) -> None:
        """An hourly schedule must not fire twice for local 01:00 either."""
        fires = _fire_sequence("0 * * * *", _LONDON_TZ, datetime(2026, 10, 24, 22, 30, tzinfo=UTC), count=6)
        local = [_local(f, _LONDON_TZ) for f in fires]

        # 01:00 local is the only wall time that occurs twice that day.
        assert sum(1 for moment in local if (moment.hour, moment.minute) == (1, 0) and moment.date() == _LONDON_FALL_BACK_DAY) == 1, f"the fold hour fired twice: {[m.isoformat() for m in local]}"
        assert list(fires) == sorted(fires)

    def test_sub_hourly_cadence_does_not_repeat_the_fold_wall_minutes(self) -> None:
        """``*/30`` is finer than the base tick: a one-minute fix missed it.

        From 01:30+01:00 the next ``croniter`` candidate is 01:00+00:00 (the
        repeated hour's second pass), then 01:30+00:00 — so a single skip that
        only compared the base's own wall minute left both duplicated. The
        whole fold hour must be skipped and the cadence land straight on
        02:00+00:00, each wall minute served once at its first occurrence.
        """
        fires = _fire_sequence("*/30 * * * *", _LONDON_TZ, datetime(2026, 10, 24, 23, 30, tzinfo=UTC), count=4)

        assert fires == [
            datetime(2026, 10, 25, 0, 0, tzinfo=UTC),  # 01:00 BST (first occurrence)
            datetime(2026, 10, 25, 0, 30, tzinfo=UTC),  # 01:30 BST (first occurrence)
            datetime(2026, 10, 25, 2, 0, tzinfo=UTC),  # 02:00 GMT — the fold hour is not re-served
            datetime(2026, 10, 25, 2, 30, tzinfo=UTC),
        ]
        assert all(_local(f, _LONDON_TZ).fold == 0 for f in fires), "a fold=1 (second occurrence) wall time was served"


class TestUnaffectedDstBehaviour:
    """The arms that already behave correctly stay pinned."""

    def test_ambiguous_time_before_the_transition_uses_the_first_occurrence(self) -> None:
        result = compute_next_fire(
            "30 1 * * *",
            after=datetime(2026, 10, 31, 12, tzinfo=UTC),
            timezone=_NY_TZ,
        )
        assert result == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)

    def test_nonexistent_local_time_advances_to_the_first_valid_instant(self) -> None:
        result = compute_next_fire(
            "30 1 * * *",
            after=datetime(2026, 3, 28, 2, tzinfo=UTC),
            timezone=_LONDON_TZ,
        )
        assert result == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)  # 02:00 BST
        assert _local(result, _LONDON_TZ).hour == 2

    def test_utc_trigger_is_unchanged(self) -> None:
        fires = _fire_sequence("30 1 * * *", "UTC", datetime(2026, 10, 31, 0, tzinfo=UTC), count=3)
        assert fires == [
            datetime(2026, 10, 31, 1, 30, tzinfo=UTC),
            datetime(2026, 11, 1, 1, 30, tzinfo=UTC),
            datetime(2026, 11, 2, 1, 30, tzinfo=UTC),
        ]

    def test_daily_local_time_keeps_its_wall_clock_across_both_transitions(self) -> None:
        for after, expected in (
            (datetime(2026, 3, 28, 10, tzinfo=UTC), datetime(2026, 3, 29, 8, tzinfo=UTC)),  # 09:00 BST
            (datetime(2026, 3, 29, 10, tzinfo=UTC), datetime(2026, 3, 30, 8, tzinfo=UTC)),
            (datetime(2026, 10, 24, 10, tzinfo=UTC), datetime(2026, 10, 25, 9, tzinfo=UTC)),  # 09:00 GMT
            (datetime(2026, 10, 25, 10, tzinfo=UTC), datetime(2026, 10, 26, 9, tzinfo=UTC)),
        ):
            result = compute_next_fire("0 9 * * *", after=after, timezone=_LONDON_TZ)
            assert result == expected
            assert _local(result, _LONDON_TZ).hour == 9

    def test_month_end_expression_skips_months_without_that_day(self) -> None:
        """``0 0 31 * *`` is standard cron: February/April have no 31st."""
        result = compute_next_fire("0 0 31 * *", after=datetime(2026, 4, 2, tzinfo=UTC))
        assert result == datetime(2026, 5, 31, tzinfo=UTC)
