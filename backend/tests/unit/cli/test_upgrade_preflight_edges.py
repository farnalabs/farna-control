"""Edge-path tests for ``farna-control upgrade preflight`` (FAR-3138).

The happy paths and the four acceptance cases live in
``test_upgrade_preflight.py``; these pin the environment/record/tree fault
branches so a broken database read, an unreadable tree, an unknown revision or
an unavailable classifier is handled explicitly rather than silently.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from farna.cli.main import _init_once_register_upgrade_preflight, cli, upgrade_group
from farna.schema_release.db_reader import SchemaReadError
from farna.schema_release.migration_classifier import ClassifierUnavailableError
from farna.schema_release.schema_tree import SchemaTreeError


def _db(path: Path, revisions: list[str], *, system_config: str | None = None, schema_release: str | None = None) -> Path:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    for revision in revisions:
        connection.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
    if system_config is not None:
        connection.execute("CREATE TABLE system_config (key VARCHAR(255) NOT NULL, value TEXT)")
        connection.execute("INSERT INTO system_config VALUES ('update_check.last_result', ?)", (system_config,))
    if schema_release is not None:
        connection.execute("CREATE TABLE schema_release (id SMALLINT PRIMARY KEY, release VARCHAR(32) NOT NULL)")
        connection.execute("INSERT INTO schema_release VALUES (1, ?)", (schema_release,))
    connection.commit()
    connection.close()
    return path


def _invoke(db: Path, *args: str) -> object:
    return CliRunner().invoke(cli, ["upgrade", "preflight", "--db-url", f"sqlite:///{db}", *args])


def test_schema_read_error_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "read-error.db", ["0372_collection_install_owner_team"])

    def _raise(_connection: object) -> None:
        raise SchemaReadError("connection refused")

    monkeypatch.setattr("farna.schema_release.db_reader.read_alembic_revisions", _raise)
    result = _invoke(db)
    assert result.exit_code == 2
    assert "connection refused" in result.output


def test_engine_construction_failure_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "engine-error.db", ["0372_collection_install_owner_team"])

    def _raise(_url: str) -> None:
        raise RuntimeError("bad url")

    monkeypatch.setattr("farna.schema_release.db_reader.open_read_only_engine", _raise)
    result = _invoke(db)
    assert result.exit_code == 2
    assert "could not read the database" in result.output


def test_uninitialised_database_is_unknown_and_lists_all_migrations(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    connection = sqlite3.connect(db)
    connection.close()
    result = _invoke(db, "--target-release", "0.4.0")
    assert result.exit_code == 5
    assert "the database has no recorded revision" in result.output


def test_multiple_recorded_revisions_is_reported_as_unknown(tmp_path: Path) -> None:
    db = _db(tmp_path / "multi.db", ["0372_collection_install_owner_team", "0377_hitl_claims_expiry_evidence_recorded"])
    result = _invoke(db, "--target-release", "0.4.0")
    assert result.exit_code == 5
    assert "Note:" in result.output
    assert "multiple revisions" in result.output


def test_multiple_recorded_revisions_note_is_carried_in_json(tmp_path: Path) -> None:
    db = _db(tmp_path / "multi-json.db", ["0372_collection_install_owner_team", "0377_hitl_claims_expiry_evidence_recorded"])
    result = _invoke(db, "--target-release", "0.4.0", "--json")
    assert result.exit_code == 5
    payload = json.loads(result.output)
    assert "multiple revisions" in payload["revision_note"]


def test_current_release_override_is_honoured(tmp_path: Path) -> None:
    db = _db(tmp_path / "override.db", ["0372_collection_install_owner_team"])
    result = _invoke(db, "--current-release", "0.4.0", "--target-release", "0.4.0")
    assert result.exit_code == 0
    assert "release 0.4.0 (override)" in result.output


def test_stored_running_version_is_a_fallback_for_an_unrecorded_revision(tmp_path: Path) -> None:
    # A revision that is in neither the tagged revision map nor this release's
    # head is "unrecorded", so the update-check echo is the only identity left.
    db = _db(tmp_path / "stored.db", ["0000_unknown_revision"], system_config='{"running_version": "0.4.0"}')
    result = _invoke(db, "--target-release", "0.4.0")
    assert result.exit_code == 0
    assert "release 0.4.0 (system_config)" in result.output


def test_stamped_identity_outside_the_record_remains_authoritative(tmp_path: Path) -> None:
    """A stamped release newer than this image's record is named, not replaced by
    the revision map (which would misreport it as the older mapped release)."""
    db = _db(
        tmp_path / "stamped-newer.db",
        ["0372_collection_install_owner_team"],
        schema_release="0.4.11",
    )
    result = _invoke(db, "--target-release", "0.4.10")
    assert result.exit_code == 5
    assert "release 0.4.11 (schema_release)" in result.output
    assert "release 0.3.335" not in result.output
    assert "Verdict:           UNKNOWN" in result.output


def test_the_revision_map_is_used_for_a_non_stop_revision(tmp_path: Path) -> None:
    db = _db(tmp_path / "mapped.db", ["0376_run_events"])
    result = _invoke(db, "--target-release", "0.4.10")
    assert result.exit_code == 0
    assert "release 0.4.10 (record)" in result.output


def test_an_unreadable_tree_on_a_fresh_database_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    sqlite3.connect(db).close()

    def _raise() -> None:
        raise SchemaTreeError("tree unreadable")

    monkeypatch.setattr("farna.schema_release.schema_tree.all_migrations", _raise)
    result = _invoke(db, "--target-release", "0.4.0")
    assert result.exit_code == 5
    assert "tree could not be read" in result.output


def test_a_revision_outside_this_tree_is_reported(tmp_path: Path) -> None:
    db = _db(tmp_path / "outside.db", ["0000_unknown_revision"])
    result = _invoke(db, "--current-release", "0.3.335", "--target-release", "0.4.0")
    assert "records a revision this release does not ship" in result.output


def test_an_unreadable_tree_on_an_existing_revision_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "unreadable.db", ["0372_collection_install_owner_team"])

    def _raise(_revision: str) -> None:
        raise SchemaTreeError("tree unreadable")

    monkeypatch.setattr("farna.schema_release.schema_tree.migrations_between", _raise)
    result = _invoke(db, "--target-release", "0.4.0")
    assert "tree could not be read" in result.output


def test_an_unavailable_classifier_reports_migrations_as_unclassified(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "noclassifier.db", ["0372_collection_install_owner_team"])

    def _raise(_paths: object) -> None:
        raise ClassifierUnavailableError("scripts absent")

    monkeypatch.setattr("farna.schema_release.migration_classifier.classify_migrations", _raise)
    result = _invoke(db, "--target-release", "0.4.0")
    assert "classification unavailable" in result.output
    assert "unclassified" in result.output


def test_backup_directory_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "envbackup.db", ["0372_collection_install_owner_team"])
    backup_dir = tmp_path / "snaps"
    backup_dir.mkdir()
    (backup_dir / "pre-upgrade-dump-env").mkdir()
    monkeypatch.setenv("FARNA_CONTROL_BACKUP_DIR", str(backup_dir))
    result = _invoke(db, "--target-release", "0.4.0")
    assert "present at" in result.output


def test_backup_directory_can_come_from_the_data_dir(tmp_path: Path) -> None:
    db = _db(tmp_path / "datadirbackup.db", ["0372_collection_install_owner_team"])
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "pre-upgrade-dump-native").mkdir()
    result = _invoke(db, "--target-release", "0.4.0", "--data-dir", str(data_dir))
    assert "present at" in result.output


def test_duplicate_preflight_registration_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import click

    monkeypatch.setitem(upgrade_group.commands, "preflight", click.Command("other"))
    with pytest.raises(RuntimeError):
        _init_once_register_upgrade_preflight()


def test_schema_read_error_on_engine_construction_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "engine-schema-error.db", ["0372_collection_install_owner_team"])

    def _raise(_url: str) -> None:
        raise SchemaReadError("connection refused")

    monkeypatch.setattr("farna.schema_release.db_reader.open_read_only_engine", _raise)
    result = _invoke(db)
    assert result.exit_code == 2
    assert "connection refused" in result.output


def test_unreadable_release_head_tree_falls_back_to_unknown_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _db(tmp_path / "head-tree-error.db", ["0372_collection_install_owner_team"])

    def _raise() -> str:
        raise SchemaTreeError("tree unreadable")

    monkeypatch.setattr("farna.schema_release.schema_tree.release_head", _raise)
    result = _invoke(db, "--target-release", "0.4.0")
    assert result.exit_code == 0
    assert "Verdict:" in result.output


def test_bundled_migration_tree_presents_a_single_head_to_preflight() -> None:
    """Guard the regression where two sibling migrations shared a parent: the
    preflight's ScriptDirectory then raised CommandError on multiple heads
    instead of reporting the unknown-database verdict."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from farna.db.health_checks import resolve_alembic_ini, resolve_migration_script_location

    ini = resolve_alembic_ini()
    config = Config(str(ini))
    config.set_main_option("script_location", str(resolve_migration_script_location(ini)))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, f"expected exactly one migration head, got {heads!r}"
