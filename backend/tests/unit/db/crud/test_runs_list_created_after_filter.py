"""FAR-3683: the runs-list created_after time-window filter.

Covers the attribute-filter helper directly (no database) so both the branch
that adds the predicate and the naive-timestamp normalisation are pinned.
"""

from __future__ import annotations

from datetime import UTC, datetime

from farna.db.crud.run import _runs_list_attribute_filters


def _filters(created_after: datetime | None):
    return _runs_list_attribute_filters(
        pipeline_id=None,
        status=None,
        trigger_type=None,
        search=None,
        created_after=created_after,
        variant_group_id=None,
        batch_id=None,
    )


def test_created_after_adds_a_created_at_lower_bound() -> None:
    cutoff = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    clauses = _filters(cutoff)

    assert len(clauses) == 1
    compiled = str(clauses[0])
    assert "runs.created_at >=" in compiled
    assert clauses[0].right.value == cutoff


def test_created_after_treats_a_naive_timestamp_as_utc() -> None:
    clauses = _filters(datetime(2026, 1, 2, 3, 4, 5))

    assert len(clauses) == 1
    assert clauses[0].right.value == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_absent_created_after_adds_no_predicate() -> None:
    assert not _filters(None)
