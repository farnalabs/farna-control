"""Unit tests for the read-only upgrade preflight core (FAR-3138).

The behaviour that depends on data is asserted against the REAL release-stop
record (``farna.schema_release.record``), never a hand-copied string, so a
regenerated record moves these tests with it.

ADR 072 (rewritten 2026-12-12) makes distance a reported fact, not a refusal:
the preflight warns and exits 0 by default, and ``--strict`` is what gates.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from farna.schema_release import preflight, query
from farna.schema_release.migration_classifier import MigrationImpact
from farna.schema_release.model import UpgradeAnswer
from farna.schema_release.preflight import (
    EXIT_BEYOND_SUPPORTED,
    EXIT_NEEDS_STEP_THROUGH,
    EXIT_SUPPORTED,
    EXIT_UNKNOWN,
    SOURCE_HEAD,
    SOURCE_OVERRIDE,
    SOURCE_RECORD,
    SOURCE_UNRECORDED,
    VERDICT_BEYOND_SUPPORTED,
    VERDICT_NEEDS_STEP_THROUGH,
    VERDICT_SUPPORTED,
    VERDICT_UNKNOWN,
    BackupStatus,
    PreflightReport,
    derive_current_release,
    discover_pre_upgrade_backup,
    evaluate_preflight,
    skew_status,
)
from farna.schema_release.query import check_upgrade
from farna.schema_release.record import RELEASE_STOPS, RELEASE_VERSIONS

_NO_BACKUP = BackupStatus(path=None, age_seconds=None, fresh=None, detail="none found")


def _report(
    *,
    current: str | None,
    target: str,
    migrations: tuple[MigrationImpact, ...] = (),
    source: str = SOURCE_RECORD,
    backup: BackupStatus = _NO_BACKUP,
    migrations_note: str = "",
    strict: bool = False,
    current_revision: str | None = "0372_collection_install_owner_team",
) -> PreflightReport:
    return evaluate_preflight(
        target_release=target,
        current_revision=current_revision,
        current_release=current,
        current_release_source=source,
        migrations=migrations,
        migrations_note=migrations_note,
        backup=backup,
        strict=strict,
    )


def _additive(revision: str = "0376_run_events") -> MigrationImpact:
    return MigrationImpact(revision=revision, path=revision + ".py", additive=True, reason="")


def _non_additive(revision: str = "0375_check_collection_pins") -> MigrationImpact:
    return MigrationImpact(revision=revision, path=revision + ".py", additive=False, reason="blocking-index: creates a non-concurrent index")


# ---------------------------------------------------------------------------
# Verdicts: supported, warned, and unknown
# ---------------------------------------------------------------------------


def test_adjacent_upgrade_is_supported() -> None:
    report = _report(current="0.3.335", target="0.4.0")
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert report.skew.direction == "behind"
    assert report.skew.releases_apart == 1
    assert report.skew.supported is True


def test_database_beyond_supported_ahead_warns_and_exits_zero_by_default() -> None:
    report = _report(current="0.3.335", target="0.3.330")
    assert report.verdict == VERDICT_BEYOND_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert report.strict is False
    assert report.skew.direction == "ahead"
    assert report.skew.releases_apart == 5
    assert report.skew.supported is False
    text = report.render()
    assert "beyond the supported adjacent-release rollover (best effort)" in text
    assert "Gating:            advisory" in text
    assert "must not serve" not in text
    assert "REFUSED" not in text


def test_database_beyond_supported_ahead_gates_under_strict() -> None:
    report = _report(current="0.3.335", target="0.3.330", strict=True)
    assert report.verdict == VERDICT_BEYOND_SUPPORTED
    assert report.exit_code == EXIT_BEYOND_SUPPORTED
    assert "Gating:            advisory" not in report.render()


def test_database_ahead_by_exactly_one_is_supported() -> None:
    report = _report(current="0.4.1", target="0.4.0")
    assert report.skew.direction == "ahead"
    assert report.skew.releases_apart == 1
    assert report.skew.supported is True
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED


def test_multi_digit_patch_version_direction_uses_release_order_not_string_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    """A behind database is not misreported as ahead when a patch reaches two digits.

    ``"0.4.9" > "0.4.10"`` is ``True`` under a plain string compare, which would
    flip a one-release lag into a one-release lead - serving the database without
    running the migration it is owed. The verdict must follow the real release
    order (``RELEASE_VERSIONS``), so 0.4.9 -> 0.4.10 stays "behind" and supported.
    """
    extended = (*RELEASE_VERSIONS, "0.4.10")
    monkeypatch.setattr(preflight, "RELEASE_VERSIONS", extended)
    monkeypatch.setattr(query, "RELEASE_VERSIONS", extended)

    report = _report(current="0.4.9", target="0.4.10")
    assert report.skew.direction == "behind"
    assert report.skew.releases_apart == 1
    assert report.skew.supported is True
    assert report.verdict == VERDICT_SUPPORTED
    assert "one release ahead" not in report.verdict_detail
    assert "a direct upgrade from 0.4.9 to 0.4.10 is supported" in report.verdict_detail


def test_a_jump_crossing_a_stop_warns_and_exits_zero_by_default() -> None:
    report = _report(current="0.3.328", target="0.4.0")
    answer = check_upgrade("0.3.328", "0.4.0")
    assert report.verdict == VERDICT_NEEDS_STEP_THROUGH
    assert report.exit_code == EXIT_SUPPORTED
    assert isinstance(report.answer, UpgradeAnswer)
    assert report.answer.steps == answer.steps
    for version in report.answer.steps:
        assert version in RELEASE_VERSIONS
    assert "crosses an upgrade stop" in report.verdict_detail
    assert "Gating:            advisory" in report.render()


def test_a_jump_crossing_a_stop_gates_under_strict() -> None:
    report = _report(current="0.3.328", target="0.4.0", strict=True)
    assert report.verdict == VERDICT_NEEDS_STEP_THROUGH
    assert report.exit_code == EXIT_NEEDS_STEP_THROUGH


def test_database_behind_beyond_one_release_warns_and_is_not_refused() -> None:
    report = _report(current="0.4.1", target="0.4.4")
    assert report.skew.releases_apart == 3
    assert report.verdict == VERDICT_BEYOND_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert "migration chain runs forward" in report.verdict_detail
    assert report.skew.direction == "behind"


def test_unknown_target_release_is_unknown() -> None:
    report = _report(current="0.3.335", target="9.9.9")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN


def test_unknown_current_release_is_unknown() -> None:
    report = _report(current="9.9.9", target="0.4.0")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN


def test_unidentified_current_release_is_unknown_with_distance_unknown() -> None:
    report = _report(current=None, target="0.4.0", source=SOURCE_UNRECORDED, current_revision="0000_unmapped")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN
    assert report.skew.direction == "unknown"
    assert report.skew.releases_apart is None
    text = report.render()
    assert "distance in releases is unknown" in text
    assert "carries no readable release identity" in text


def test_already_at_target_is_supported() -> None:
    report = _report(current="0.4.0", target="0.4.0")
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert report.skew.direction == "aligned"
    assert report.skew.releases_apart == 0


# ---------------------------------------------------------------------------
# Distance is reported in releases, never enforced (ADR 072 Decision 2)
# ---------------------------------------------------------------------------


def test_distance_zero_one_and_several_are_reported_in_releases() -> None:
    assert skew_status("0.4.0", "0.4.0").releases_apart == 0
    behind = skew_status("0.3.335", "0.4.0")
    assert behind.direction == "behind"
    assert behind.releases_apart == 1
    assert behind.supported is True
    several = skew_status("0.4.1", "0.4.4")
    assert several.direction == "behind"
    assert several.releases_apart == 3
    assert several.supported is False
    ahead = skew_status("0.4.1", "0.4.0")
    assert ahead.direction == "ahead"
    assert ahead.releases_apart == 1


def test_several_releases_ahead_is_beyond_supported_not_refused() -> None:
    skew = skew_status("0.3.335", "0.3.332")
    assert skew.direction == "ahead"
    assert skew.releases_apart is not None
    assert skew.supported is False


# ---------------------------------------------------------------------------
# Deriving the database release from its revision (real record)
# ---------------------------------------------------------------------------


def test_stop_revision_derives_its_release_from_the_record() -> None:
    stop = RELEASE_STOPS[0]
    release, source = derive_current_release(stop.migration, "0.4.0", None)
    assert release == stop.version
    assert source == SOURCE_RECORD


def test_unmapped_head_revision_derives_this_release() -> None:
    """A forward revision only on this image (not yet tagged) is this release."""
    release, source = derive_current_release("0379_schema_release_identity", "0.4.11", "0379_schema_release_identity")
    assert release == "0.4.11"
    assert source == SOURCE_HEAD


def test_non_stop_revision_derives_its_release_from_the_total_map() -> None:
    """A revision that is not an upgrade stop still maps to a release (FAR-3204)."""
    release, source = derive_current_release("0376_run_events", "0.4.11", "0379_schema_release_identity")
    assert release == "0.4.10"
    assert source == SOURCE_RECORD


def test_unrecorded_revision_is_not_invented() -> None:
    release, source = derive_current_release("0000_not_a_release", "0.4.0", "0377_hitl_claims_expiry_evidence_recorded")
    assert release is None
    assert source == SOURCE_UNRECORDED


# ---------------------------------------------------------------------------
# Rendering: the rolling-versus-stop-start distinction, and additive labels
# ---------------------------------------------------------------------------


def test_non_additive_migration_is_surfaced_with_reason_and_rolling_is_not_safe() -> None:
    report = _report(current="0.3.335", target="0.4.0", migrations=(_additive(), _non_additive()), migrations_note="range")
    text = report.render()
    assert "Rolling upgrade:   NOT safe across this boundary" in text
    assert "Stop-start:        may still be attempted" in text
    assert "This does not mean the direct upgrade fails." in text
    assert "non-additive  0375_check_collection_pins: blocking-index" in text
    # The additive migration is listed as additive, never with a reason.
    assert "additive      0376_run_events" in text


def test_all_additive_migrations_report_a_safe_rolling_upgrade() -> None:
    report = _report(current="0.3.335", target="0.4.0", migrations=(_additive(),), migrations_note="range")
    assert "Rolling upgrade:   safe - every migration this release would run is additive." in report.render()


def test_step_through_renders_the_ordered_steps() -> None:
    report = _report(current="0.3.328", target="0.4.0")
    text = report.render()
    assert "step-through order:" in text
    assert "crosses an upgrade stop" in text


def test_target_stop_line_comes_from_the_record() -> None:
    report = _report(current="0.3.335", target="0.4.0")
    stop_migrations = {stop.migration for stop in RELEASE_STOPS if stop.version == "0.4.0"}
    assert stop_migrations
    for migration in stop_migrations:
        assert migration in report.render()


# ---------------------------------------------------------------------------
# Backup: absent, fresh, old - honest, and never changes the verdict alone
# ---------------------------------------------------------------------------


def _snapshot(directory: Path, name: str, age: timedelta, now: datetime) -> Path:
    path = directory / f"pre-upgrade-dump-{name}"
    path.mkdir()
    stamp = (now - age).timestamp()
    path.touch()
    os.utime(path, (stamp, stamp))
    return path


def test_backup_absent(tmp_path: Path) -> None:
    status = discover_pre_upgrade_backup(tmp_path)
    assert status.path is None
    assert "none found" in status.detail


def test_backup_present_and_fresh(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    _snapshot(tmp_path, "fresh", timedelta(hours=2), now)
    status = discover_pre_upgrade_backup(tmp_path, now=now)
    assert status.path is not None
    assert status.fresh is True
    assert "newer than the 24h advisory threshold" in status.detail


def test_backup_present_and_old(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    _snapshot(tmp_path, "old", timedelta(days=3), now)
    status = discover_pre_upgrade_backup(tmp_path, now=now)
    assert status.path is not None
    assert status.fresh is False
    assert "older than the 24h advisory threshold" in status.detail


@pytest.mark.parametrize(
    "backup",
    [
        BackupStatus(path=None, age_seconds=None, fresh=None, detail="none found"),
        BackupStatus(path="/x", age_seconds=10.0, fresh=True, detail="present at /x (fresh)"),
        BackupStatus(path="/x", age_seconds=1_000_000.0, fresh=False, detail="present at /x (old)"),
    ],
    ids=["absent", "fresh", "old"],
)
def test_backup_status_does_not_change_the_verdict(backup: BackupStatus) -> None:
    report = evaluate_preflight(
        target_release="0.4.0",
        current_revision="0372_collection_install_owner_team",
        current_release="0.3.335",
        current_release_source=SOURCE_OVERRIDE,
        migrations=(),
        migrations_note="",
        backup=backup,
    )
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED


def test_render_reports_backup_and_never_promises_restorability(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    _snapshot(tmp_path, "fresh", timedelta(hours=1), now)
    backup = discover_pre_upgrade_backup(tmp_path, now=now)
    report = evaluate_preflight(
        target_release="0.4.0",
        current_revision="0372_collection_install_owner_team",
        current_release="0.3.335",
        current_release_source=SOURCE_OVERRIDE,
        migrations=(),
        migrations_note="",
        backup=backup,
    )
    text = report.render()
    assert "present at" in text
    assert "restore from that backup; never downgrade the schema" in text
    assert "does not verify restorability" in text


def test_derive_with_no_revision_is_unrecorded() -> None:
    release, source = derive_current_release(None, "0.4.0", "0377_head")
    assert release is None
    assert source == SOURCE_UNRECORDED


def test_backup_directory_missing_is_reported(tmp_path: Path) -> None:
    status = discover_pre_upgrade_backup(tmp_path / "missing")
    assert status.path is None
    assert "does not exist" in status.detail


def test_backup_age_in_minutes_is_rendered(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    _snapshot(tmp_path, "minutes", timedelta(minutes=20), now)
    status = discover_pre_upgrade_backup(tmp_path, now=now)
    assert status.age_seconds is not None
    assert "m old" in status.detail


def _unclassified_report(**kwargs: object) -> PreflightReport:
    return evaluate_preflight(
        target_release="0.4.0",
        current_revision="0372_collection_install_owner_team",
        current_release="0.3.335",
        current_release_source=SOURCE_OVERRIDE,
        migrations=(),
        migrations_note="range",
        backup=_NO_BACKUP,
        **kwargs,  # type: ignore[arg-type]
    )


def test_unclassified_migrations_are_listed_and_make_rolling_undetermined() -> None:
    report = _unclassified_report(unclassified=("0376_run_events", "0377_head"), classifier_note="classifier unavailable")
    text = report.render()
    assert "unclassified  0376_run_events" in text
    assert "2 unclassified" in text
    assert "Rolling upgrade:   undetermined - classifier unavailable" in text


def test_classifier_note_without_unclassified_is_still_undetermined() -> None:
    report = _unclassified_report(classifier_note="classifier unavailable")
    assert "Rolling upgrade:   undetermined - classifier unavailable" in report.render()


# ---------------------------------------------------------------------------
# Release floor and the total revision→release map (FAR-3204)
# ---------------------------------------------------------------------------


def test_a_stop_release_publishes_its_oldest_supported_starting_point() -> None:
    floor = query.release_floor("0.4.0")
    stops = [stop for stop in RELEASE_STOPS if stop.version == "0.4.0"]
    assert stops
    assert floor == "0.3.335"
    assert floor == stops[0].minimum_upgrade_from
    # The manifest floor and the preflight agree on this historical case.
    assert check_upgrade(floor, "0.4.0").supported is True


def test_a_stop_release_with_several_stops_uses_the_latest_floor() -> None:
    assert query.release_floor("0.3.330") == "0.3.329"


def test_a_release_without_a_stop_publishes_its_predecessor() -> None:
    """An additive release keeps the floor at its predecessor (ADR 072 Decision 5).

    Publishing its own version would make ``minimum_upgrade_from`` equal
    ``latest_version`` - the empty default FAR-3204 removed.
    """
    assert not [stop for stop in RELEASE_STOPS if stop.version == "0.4.3"]
    assert query.release_floor("0.4.3") == "0.4.2"
    assert query.release_floor("0.4.10") == "0.4.9"


def test_an_unreleased_target_publishes_the_newest_published_predecessor() -> None:
    """The version being cut is not a tagged stop yet, so its floor is the newest release."""
    assert "0.4.11" not in RELEASE_VERSIONS
    assert query.release_floor("0.4.11") == RELEASE_VERSIONS[-1]
    assert query.release_floor("0.4.11") == "0.4.10"


def test_every_released_target_floor_can_directly_enter_it() -> None:
    """A published release's floor must be a supported direct upgrade into it."""
    for version in RELEASE_VERSIONS[1:]:
        assert check_upgrade(query.release_floor(version), version).supported is True, version


def test_the_earliest_release_has_no_smaller_floor() -> None:
    assert query.release_floor(RELEASE_VERSIONS[0]) == RELEASE_VERSIONS[0]


def test_release_floor_normalises_a_prefixed_version() -> None:
    assert query.release_floor("bundle-v0.4.0") == "0.3.335"


def test_the_revision_map_is_total_over_the_shipped_chain() -> None:
    for stop in RELEASE_STOPS:
        assert query.release_for_revision(stop.migration) == stop.version


@pytest.mark.parametrize(
    ("revision", "release"),
    [
        ("0350_baseline_schema", "0.3.328"),
        ("0376_run_events", "0.4.10"),
        ("0378_hitl_claims_pending_expiry_redrive", "0.4.10"),
    ],
    ids=["baseline", "run-events", "current-head"],
)
def test_non_stop_revisions_map_to_a_release(revision: str, release: str) -> None:
    assert query.release_for_revision(revision) == release


def test_an_untagged_revision_does_not_map() -> None:
    assert query.release_for_revision("0379_schema_release_identity") is None


def test_distance_from_the_revision_map_for_zero_one_and_several() -> None:
    zero = query.release_for_revision("0378_hitl_claims_pending_expiry_redrive")
    assert zero == "0.4.10"
    assert skew_status(zero, "0.4.10").releases_apart == 0
    one = query.release_for_revision("0372_collection_install_owner_team")
    assert one == "0.3.335"
    assert skew_status(one, "0.4.0").releases_apart == 1
    several = query.release_for_revision("0350_baseline_schema")
    assert several == "0.3.328"
    apart = skew_status(several, "0.4.10").releases_apart
    assert apart is not None
    assert apart > 1


def test_an_unmapped_revision_reports_unknown_distance_not_a_guess() -> None:
    release, source = derive_current_release("9999_unknown_revision", "0.4.10", "0379_schema_release_identity")
    assert release is None
    assert source == SOURCE_UNRECORDED
    report = _report(current=None, target="0.4.10", source=SOURCE_UNRECORDED, current_revision="9999_unknown_revision")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.skew.releases_apart is None
