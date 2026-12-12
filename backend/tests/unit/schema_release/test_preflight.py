"""Unit tests for the read-only upgrade preflight core (FAR-3138).

The behaviour that depends on data is asserted against the REAL release-stop
record (``farna.schema_release.record``), never a hand-copied string, so a
regenerated record moves these tests with it.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from farna.schema_release.migration_classifier import MigrationImpact
from farna.schema_release.model import UpgradeAnswer
from farna.schema_release.preflight import (
    EXIT_NEEDS_STEP_THROUGH,
    EXIT_OUTSIDE_WINDOW,
    EXIT_SUPPORTED,
    EXIT_UNKNOWN,
    SOURCE_HEAD,
    SOURCE_OVERRIDE,
    SOURCE_RECORD,
    SOURCE_UNRECORDED,
    VERDICT_NEEDS_STEP_THROUGH,
    VERDICT_OUTSIDE_WINDOW,
    VERDICT_SUPPORTED,
    VERDICT_UNKNOWN,
    BackupStatus,
    PreflightReport,
    derive_current_release,
    discover_pre_upgrade_backup,
    evaluate_preflight,
    window_status,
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
) -> PreflightReport:
    return evaluate_preflight(
        target_release=target,
        current_revision="0372_collection_install_owner_team",
        current_release=current,
        current_release_source=source,
        migrations=migrations,
        migrations_note=migrations_note,
        backup=backup,
    )


def _additive(revision: str = "0376_run_events") -> MigrationImpact:
    return MigrationImpact(revision=revision, path=revision + ".py", additive=True, reason="")


def _non_additive(revision: str = "0375_eval_collection_pins") -> MigrationImpact:
    return MigrationImpact(revision=revision, path=revision + ".py", additive=False, reason="blocking-index: creates a non-concurrent index")


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------


def test_clean_upgrade_inside_the_window_is_supported() -> None:
    report = _report(current="0.3.335", target="0.4.0")
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert report.window.inside is True
    assert "supported" in report.verdict_detail


def test_database_ahead_beyond_the_window_is_refused_with_its_own_code() -> None:
    report = _report(current="0.3.335", target="0.3.330")
    assert report.verdict == VERDICT_OUTSIDE_WINDOW
    assert report.exit_code == EXIT_OUTSIDE_WINDOW
    assert report.window.inside is False
    assert report.window.direction == "ahead"


def test_database_ahead_by_exactly_one_is_inside_the_window() -> None:
    report = _report(current="0.4.1", target="0.4.0")
    assert report.window.inside is True
    assert report.window.direction == "ahead"
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED


def test_a_jump_crossing_a_stop_needs_step_through_from_the_real_record() -> None:
    report = _report(current="0.3.328", target="0.4.0")
    answer = check_upgrade("0.3.328", "0.4.0")
    assert report.verdict == VERDICT_NEEDS_STEP_THROUGH
    assert report.exit_code == EXIT_NEEDS_STEP_THROUGH
    assert isinstance(report.answer, UpgradeAnswer)
    assert report.answer.steps == answer.steps
    # Every step-through version must be a real record version.
    for version in report.answer.steps:
        assert version in RELEASE_VERSIONS


def test_database_behind_beyond_one_release_without_a_stop_is_supported() -> None:
    report = _report(current="0.4.1", target="0.4.4")
    assert report.window.releases_apart == 3
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert "additive" in report.verdict_detail


def test_unknown_target_release_is_unknown() -> None:
    report = _report(current="0.3.335", target="9.9.9")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN


def test_unknown_current_release_is_unknown() -> None:
    report = _report(current="9.9.9", target="0.4.0")
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN


def test_unidentified_current_release_is_unknown() -> None:
    report = _report(current=None, target="0.4.0", source=SOURCE_UNRECORDED)
    assert report.verdict == VERDICT_UNKNOWN
    assert report.exit_code == EXIT_UNKNOWN


def test_already_at_target_is_supported() -> None:
    report = _report(current="0.4.0", target="0.4.0")
    assert report.verdict == VERDICT_SUPPORTED
    assert report.exit_code == EXIT_SUPPORTED
    assert report.window.direction == "aligned"


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------


def test_window_behind_is_inside_the_supported_window() -> None:
    window = window_status("0.3.331", "0.4.0")
    assert window.inside is True
    assert window.direction == "behind"


def test_window_ahead_by_two_is_outside() -> None:
    window = window_status("0.3.335", "0.3.332")
    assert window.inside is False
    assert window.direction == "ahead"
    assert window.releases_apart is not None


# ---------------------------------------------------------------------------
# Deriving the database release from its revision (real record)
# ---------------------------------------------------------------------------


def test_stop_revision_derives_its_release_from_the_record() -> None:
    stop = RELEASE_STOPS[0]
    release, source = derive_current_release(stop.migration, "0.4.0", None)
    assert release == stop.version
    assert source == SOURCE_RECORD


def test_head_revision_derives_this_release() -> None:
    release, source = derive_current_release("0377_hitl_claims_expiry_evidence_recorded", "0.4.0", "0377_hitl_claims_expiry_evidence_recorded")
    assert release == "0.4.0"
    assert source == SOURCE_HEAD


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
    assert "non-additive  0375_eval_collection_pins: blocking-index" in text
    # The additive migration is listed as additive, never with a reason.
    assert "additive      0376_run_events" in text


def test_all_additive_migrations_report_a_safe_rolling_upgrade() -> None:
    report = _report(current="0.3.335", target="0.4.0", migrations=(_additive(),), migrations_note="range")
    assert "Rolling upgrade:   safe - every migration this release would run is additive." in report.render()


def test_step_through_renders_the_ordered_steps_and_stop_start_is_not_supported() -> None:
    report = _report(current="0.3.328", target="0.4.0")
    text = report.render()
    assert "step-through order:" in text
    assert "a direct stop-start jump is not supported either" in text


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
