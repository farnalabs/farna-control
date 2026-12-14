"""End-to-end tests for ``farna-control upgrade preflight`` (FAR-3138).

A real SQLite database and the real release-stop record drive the verdict; the
real migration gate classifies the real migration files. No mocks.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from farna.cli.main import cli
from farna.schema_release.query import check_upgrade
from farna.schema_release.record import RELEASE_STOPS

_CLEAN_REVISION = "0372_collection_install_owner_team"  # release 0.3.335 (a recorded stop)
_STOP_REVISION = "0355_drop_library_sync_state"  # release 0.3.328


def _make_db(path: Path, revision: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    connection.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
    connection.commit()
    connection.close()


def _release_for_revision(revision: str) -> str:
    for stop in RELEASE_STOPS:
        if stop.migration == revision:
            return stop.version
    raise AssertionError(f"{revision} is not a recorded stop revision")


def _run(db: Path, *args: str) -> object:
    return CliRunner().invoke(cli, ["upgrade", "preflight", "--db-url", f"sqlite:///{db}", *args])


def test_adjacent_upgrade_is_supported(tmp_path: Path) -> None:
    db = tmp_path / "clean.db"
    _make_db(db, _CLEAN_REVISION)
    result = _run(db, "--target-release", "0.4.0")
    assert result.exit_code == 0
    assert "Verdict:           SUPPORTED" in result.output
    assert f"release {_release_for_revision(_CLEAN_REVISION)}" in result.output
    assert "0375_check_collection_pins" in result.output
    assert "non-additive" in result.output


def test_database_beyond_supported_warns_and_exits_zero_by_default(tmp_path: Path) -> None:
    db = tmp_path / "ahead.db"
    _make_db(db, _CLEAN_REVISION)
    result = _run(db, "--target-release", "0.3.330")
    assert result.exit_code == 0
    assert "Verdict:           BEYOND SUPPORTED" in result.output
    assert "beyond the supported adjacent-release rollover (best effort)" in result.output
    assert "Gating:            advisory" in result.output
    assert "must not serve" not in result.output


def test_database_beyond_supported_gates_under_strict(tmp_path: Path) -> None:
    db = tmp_path / "ahead-strict.db"
    _make_db(db, _CLEAN_REVISION)
    result = _run(db, "--target-release", "0.3.330", "--strict")
    assert result.exit_code == 3
    assert "Verdict:           BEYOND SUPPORTED" in result.output
    assert "Gating:            advisory" not in result.output


def test_a_jump_crossing_a_stop_warns_and_reports_steps_by_default(tmp_path: Path) -> None:
    db = tmp_path / "stop.db"
    _make_db(db, _STOP_REVISION)
    result = _run(db, "--target-release", "0.4.0")
    assert result.exit_code == 0
    assert "Verdict:           NEEDS STEP-THROUGH" in result.output
    assert "Gating:            advisory" in result.output
    expected_steps = check_upgrade(_release_for_revision(_STOP_REVISION), "0.4.0").steps
    assert expected_steps
    assert " -> ".join(expected_steps) in result.output


def test_a_jump_crossing_a_stop_gates_under_strict(tmp_path: Path) -> None:
    db = tmp_path / "stop-strict.db"
    _make_db(db, _STOP_REVISION)
    result = _run(db, "--target-release", "0.4.0", "--strict")
    assert result.exit_code == 4
    assert "Verdict:           NEEDS STEP-THROUGH" in result.output


def test_unknown_target_release_exits_unknown(tmp_path: Path) -> None:
    db = tmp_path / "unknown.db"
    _make_db(db, _CLEAN_REVISION)
    result = _run(db, "--target-release", "9.9.9")
    assert result.exit_code == 5
    assert "Verdict:           UNKNOWN" in result.output


def test_missing_database_url_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    result = CliRunner().invoke(cli, ["upgrade", "preflight"])
    assert result.exit_code == 2
    assert "no database URL" in result.output


def test_unreadable_database_is_a_usage_error(tmp_path: Path) -> None:
    # A path that is a DIRECTORY cannot be opened as a SQLite database, so this
    # is a genuine connectivity fault rather than an empty (fresh) database.
    target = tmp_path / "not-a-database"
    target.mkdir()
    result = _run(target)
    assert result.exit_code == 2
    assert "could not read the database" in result.output


def _snapshot(root: Path, name: str, age: timedelta) -> Path:
    path = root / f"pre-upgrade-dump-{name}"
    path.mkdir()
    path.touch()
    stamp = (datetime.now(UTC) - age).timestamp()
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize(
    ("age", "phrase"),
    [(timedelta(hours=1), "newer than the 24h advisory threshold"), (timedelta(days=5), "older than the 24h advisory threshold")],
    ids=["fresh", "old"],
)
def test_backup_present_is_reported_honestly_and_does_not_change_the_verdict(tmp_path: Path, age: timedelta, phrase: str) -> None:
    db = tmp_path / "backup.db"
    _make_db(db, _CLEAN_REVISION)
    backup_dir = tmp_path / "snapshots"
    backup_dir.mkdir()
    _snapshot(backup_dir, "x", age)
    result = _run(db, "--target-release", "0.4.0", "--backup-dir", str(backup_dir))
    assert result.exit_code == 0
    assert "present at" in result.output
    assert phrase in result.output
    assert "does not verify restorability" in result.output


def test_backup_absent_is_reported_and_does_not_change_the_verdict(tmp_path: Path) -> None:
    db = tmp_path / "nobackup.db"
    _make_db(db, _CLEAN_REVISION)
    backup_dir = tmp_path / "empty"
    backup_dir.mkdir()
    result = _run(db, "--target-release", "0.4.0", "--backup-dir", str(backup_dir))
    assert result.exit_code == 0
    assert "none found" in result.output


def test_json_output_is_stable(tmp_path: Path) -> None:
    db = tmp_path / "json.db"
    _make_db(db, _CLEAN_REVISION)
    result = _run(db, "--target-release", "0.4.0", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["verdict"] == "supported"
    assert payload["exit_code"] == 0
    assert payload["target_release"] == "0.4.0"
    assert payload["current_release"] == _release_for_revision(_CLEAN_REVISION)
    assert payload["skew"]["supported"] is True
    assert payload["skew"]["direction"] == "behind"
    assert payload["skew"]["releases_apart"] == 1
    assert payload["strict"] is False
    assert payload["gating_advisory"] is False
    for migration in payload["migrations"]:
        assert set(migration) == {"revision", "additive", "reason"}


def test_the_command_is_read_only_end_to_end(tmp_path: Path) -> None:
    db = tmp_path / "readonly.db"
    _make_db(db, _CLEAN_REVISION)
    before = _schema_snapshot(db)
    result = _run(db, "--target-release", "0.4.0")
    assert result.exit_code == 0
    after = _schema_snapshot(db)
    assert after == before


def _schema_snapshot(db: Path) -> dict[str, object]:
    connection = sqlite3.connect(db)
    try:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        revisions = [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
    finally:
        connection.close()
    return {"tables": tables, "revisions": revisions}


def test_real_historical_case_is_asserted_against_the_record(tmp_path: Path) -> None:
    db = tmp_path / "historical.db"
    _make_db(db, _STOP_REVISION)
    result = _run(db, "--target-release", "0.4.0", "--strict")
    assert result.exit_code == 4
    # The stop migrations named for the target come from the record, not a literal.
    for stop in RELEASE_STOPS:
        if stop.version == "0.4.0":
            assert stop.migration in result.output
    # The ordered steps equal the record's own answer.
    answer = check_upgrade(_release_for_revision(_STOP_REVISION), "0.4.0")
    assert answer.steps
    assert "step-through order: " + " -> ".join(answer.steps) in result.output
