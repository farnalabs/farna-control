"""Post-restore schema pin (Decision D5): record, refuse, clear.

A data-dir restore records the restored database's recorded revision as a
durable migration ceiling (``schema-pin.json``). A boot of a release whose
migration head is above the pin refuses legibly; a plain boot never clears it;
only an explicit forward upgrade clears it and lets the boot migrate forward.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

import farna.cli.main as cli_main
from farna.db import alignment
from farna.launcher import entry, restore, upgrade

_MARKER_ID = "e" * 32


def _older_revision_and_head() -> tuple[str, str]:
    head = alignment.release_head()
    assert head is not None
    revisions = alignment.release_revision_ids()
    older = next(revision for revision in sorted(revisions) if revision != head)
    return older, head


def _record_pin(
    data_dir: Path,
    revision: str,
    *,
    marker_id: str = _MARKER_ID,
    backup_dir: Path | None = None,
) -> Path:
    return restore.record_schema_pin(
        data_dir,
        pinned_revision=revision,
        restore_marker_id=marker_id,
        backup_dir=str(backup_dir if backup_dir is not None else data_dir.parent / "archive"),
        pinned_at=100.0,
    )


def _valid_pin_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": restore.SCHEMA_PIN_SCHEMA_VERSION,
        "state": restore.SCHEMA_PIN_STATE_PINNED,
        "pinned_revision": "0394_rev",
        "pinned_at": 1.0,
        "restore_marker_id": _MARKER_ID,
        "backup_dir": "/backups/archive",
    }
    payload.update(overrides)
    return payload


def _write_pin_raw(data_dir: Path, payload: object) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = restore.schema_pin_path(data_dir)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _archive_with_dump(root: Path, *, with_dump: bool = True) -> Path:
    archive = root / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    if with_dump:
        (archive / "database.sql").write_bytes(b"-- dump\n")
    return archive


def _begin_protocol(tmp_path: Path, archive: Path) -> Path:
    data_dir = tmp_path / "data"
    restore.begin_restore(
        data_dir,
        backup_dir=archive,
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner@localhost/db",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app@localhost/db",
        reencryption_required=False,
        target_fernet_key_hash="target-hash",
    )
    return data_dir


@pytest.fixture
def _reset_launcher_settings() -> Iterator[None]:
    from tests.unit.launcher.test_launcher_shared import launcher_state_reset

    yield from launcher_state_reset()


# ---------------------------------------------------------------------------
# The three behaviour requirements: refuse, clear, never cleared by a boot.
# ---------------------------------------------------------------------------


def test_boot_of_a_newer_release_refuses_above_the_pin_and_reports_the_reason(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    older, head = _older_revision_and_head()
    assert older != head
    data_dir = tmp_path / "data"
    pin_path = _record_pin(data_dir, older)
    before = pin_path.read_bytes()

    with caplog.at_level("ERROR", logger="farna.launcher.entry"), pytest.raises(entry.SchemaPinRefusedError) as raised:
        entry.run_start(data_dir)

    message = str(raised.value)
    assert "SCHEMA PIN REFUSED" in message
    assert older in message
    assert head in message
    assert alignment.FORWARD_UPGRADE_COMMAND in message
    assert str(pin_path) in message
    assert "entry.schema_pin_refused" in caplog.text
    assert "state=pinned" in caplog.text
    assert pin_path.exists()
    assert pin_path.read_bytes() == before


def test_a_plain_boot_cannot_clear_the_pin(tmp_path: Path) -> None:
    older, head = _older_revision_and_head()
    data_dir = tmp_path / "data"
    pin_path = _record_pin(data_dir, older)
    before = pin_path.read_bytes()

    with pytest.raises(entry.SchemaPinRefusedError):
        entry.run_start(data_dir)
    assert pin_path.exists()
    assert pin_path.read_bytes() == before
    assert restore.load_schema_pin(data_dir) == json.loads(before.decode("utf-8"))

    allowed_dir = tmp_path / "allowed"
    allowed_pin = _record_pin(allowed_dir, head)
    allowed_bytes = allowed_pin.read_bytes()
    entry._assert_schema_pin_allows_start(allowed_dir)
    assert allowed_pin.exists()
    assert allowed_pin.read_bytes() == allowed_bytes


def test_explicit_forward_upgrade_clears_the_pin_and_migrates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, _head = _older_revision_and_head()
    data_dir = tmp_path / "data"
    _record_pin(data_dir, older)
    with pytest.raises(entry.SchemaPinRefusedError):
        entry._assert_schema_pin_allows_start(data_dir)

    booted: list[Path] = []

    def _fake_run_start(resolved: Path, *, detach: bool = False, **_kwargs: Any) -> int:
        assert restore.load_schema_pin(resolved) is None
        entry._assert_schema_pin_allows_start(resolved)
        booted.append(resolved)
        return 0

    monkeypatch.setattr(entry, "run_start", _fake_run_start)

    result = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert "schema pin cleared" in result.output
    assert restore.load_schema_pin(data_dir) is None
    cleared = json.loads(restore.schema_pin_path(data_dir).read_text(encoding="utf-8"))
    assert cleared["state"] == restore.SCHEMA_PIN_STATE_CLEARED
    assert booted == [data_dir]


# ---------------------------------------------------------------------------
# Recording: the restore protocol writes the pin from the restored revision.
# ---------------------------------------------------------------------------


def test_restore_records_the_restored_database_revision_as_the_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    monkeypatch.setattr(restore, "restored_database_revision", lambda _url: "0394_restored")

    restore.mark_replay_committed(data_dir)

    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["schema_version"] == restore.SCHEMA_PIN_SCHEMA_VERSION
    assert pin["state"] == restore.SCHEMA_PIN_STATE_PINNED
    assert pin["pinned_revision"] == "0394_restored"
    assert pin["restore_marker_id"] == _MARKER_ID
    assert pin["backup_dir"] == str(archive)
    marker = restore.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_POST_COMMIT


def test_a_restore_without_a_database_dump_records_no_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _archive_with_dump(tmp_path, with_dump=False)
    data_dir = _begin_protocol(tmp_path, archive)

    def _unexpected(_url: str) -> str:
        raise AssertionError("an export-only restore must not read a restored revision")

    monkeypatch.setattr(restore, "restored_database_revision", _unexpected)

    restore.mark_replay_committed(data_dir)

    assert restore.load_schema_pin(data_dir) is None
    marker = restore.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_POST_COMMIT


def test_pin_recording_failure_keeps_the_marker_replaying_and_writes_no_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)

    def _broken(_url: str) -> str:
        raise restore.SchemaPinError("revision unreadable")

    monkeypatch.setattr(restore, "restored_database_revision", _broken)

    with pytest.raises(restore.SchemaPinError, match="revision unreadable"):
        restore.mark_replay_committed(data_dir)

    marker = restore.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_REPLAYING
    assert restore.load_schema_pin(data_dir) is None


# ---------------------------------------------------------------------------
# Pin record validation, idempotency and clearing.
# ---------------------------------------------------------------------------


def test_clear_schema_pin_handles_a_vanished_corrupt_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _corrupt(_data_dir: Path) -> dict[str, Any]:
        raise restore.SchemaPinError("corrupt")

    monkeypatch.setattr(restore, "_read_schema_pin", _corrupt)
    assert restore.clear_schema_pin(tmp_path / "data") is False


def test_clear_restore_schema_pin_wraps_an_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(_data_dir: Path) -> bool:
        raise OSError("permission denied")

    monkeypatch.setattr(restore, "clear_schema_pin", _refuse)
    with pytest.raises(upgrade.UpgradeError, match="could not clear the post-restore schema pin"):
        upgrade.clear_restore_schema_pin(tmp_path, reason="explicit forward upgrade")


def test_record_schema_pin_is_idempotent_and_supersedes_a_different_pin(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    path = _record_pin(data_dir, "rev-1")
    first = path.read_bytes()
    _record_pin(data_dir, "rev-1")
    assert path.read_bytes() == first

    _record_pin(data_dir, "rev-2")
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == "rev-2"

    _record_pin(data_dir, "rev-2", marker_id="f" * 32)
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["restore_marker_id"] == "f" * 32

    _record_pin(data_dir, "rev-2", marker_id="f" * 32, backup_dir=tmp_path / "other")
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["backup_dir"] == str(tmp_path / "other")

    _write_pin_raw(data_dir, {"corrupt": True})
    _record_pin(data_dir, "rev-3")
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == "rev-3"


def test_record_schema_pin_rejects_invalid_inputs(tmp_path: Path) -> None:
    with pytest.raises(restore.SchemaPinError, match="non-empty restored revision"):
        _record_pin(tmp_path / "data", "")
    with pytest.raises(restore.RestoreProtocolError, match="invalid restore marker id"):
        restore.record_schema_pin(
            tmp_path / "data",
            pinned_revision="rev-1",
            restore_marker_id="short",
            backup_dir="/backups",
        )


def test_clear_schema_pin_reports_whether_a_pin_was_removed(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    assert restore.clear_schema_pin(data_dir) is False
    _record_pin(data_dir, "rev-1")
    assert restore.clear_schema_pin(data_dir) is True
    assert restore.load_schema_pin(data_dir) is None
    assert restore.clear_schema_pin(data_dir) is False
    _record_pin(data_dir, "rev-2", marker_id="b" * 32)
    active = restore.load_schema_pin(data_dir)
    assert active is not None
    assert active["state"] == restore.SCHEMA_PIN_STATE_PINNED
    assert active["pinned_revision"] == "rev-2"
    _write_pin_raw(data_dir, {"bad": True})
    assert restore.clear_schema_pin(data_dir) is True
    assert not restore.schema_pin_path(data_dir).exists()


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"schema_version": 2}, "unsupported schema_version"),
        ({"schema_version": True}, "unsupported schema_version"),
        ({"state": "bogus"}, "invalid state"),
        ({"pinned_revision": ""}, "no pinned_revision"),
        ({"pinned_revision": 5}, "no pinned_revision"),
        ({"pinned_at": "now"}, "non-numeric pinned_at"),
        ({"pinned_at": True}, "non-numeric pinned_at"),
        ({"pinned_at": float("nan")}, "non-finite pinned_at"),
        ({"restore_marker_id": "short"}, "invalid restore_marker_id"),
        ({"backup_dir": ""}, "no backup_dir"),
    ],
    ids=[
        "schema-2",
        "schema-bool",
        "state",
        "revision-empty",
        "revision-int",
        "pinned-at-str",
        "pinned-at-bool",
        "pinned-at-nan",
        "marker-id",
        "backup-dir",
    ],
)
def test_invalid_schema_pin_records_fail_closed(tmp_path: Path, overrides: dict[str, Any], match: str) -> None:
    data_dir = tmp_path / "data"
    _write_pin_raw(data_dir, _valid_pin_payload(**overrides))
    with pytest.raises(restore.SchemaPinError, match=match):
        restore.load_schema_pin(data_dir)


def test_schema_pin_record_validation_fails_closed_other_shapes(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_pin_raw(data_dir, ["not", "an", "object"])
    with pytest.raises(restore.SchemaPinError, match="not a JSON object"):
        restore.load_schema_pin(data_dir)

    bad_json = tmp_path / "bad_json"
    bad_json.mkdir()
    restore.schema_pin_path(bad_json).write_text("{", encoding="utf-8")
    with pytest.raises(restore.SchemaPinError, match="not valid JSON"):
        restore.load_schema_pin(bad_json)

    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    restore.schema_pin_path(unreadable).mkdir()
    with pytest.raises(restore.SchemaPinError, match="unreadable"):
        restore.load_schema_pin(unreadable)

    assert restore.load_schema_pin(tmp_path / "absent") is None


def test_a_huge_pinned_at_fails_closed_and_clear_removes_the_record(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_pin_raw(data_dir, _valid_pin_payload(pinned_at=10**400))
    with pytest.raises(restore.SchemaPinError, match="outside the finite numeric range"):
        restore.load_schema_pin(data_dir)
    assert restore.clear_schema_pin(data_dir) is True
    assert not restore.schema_pin_path(data_dir).exists()


def test_container_entrypoints_do_not_reference_the_schema_pin() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    entrypoints = (
        repo_root / "backend" / "entrypoint.sh",
        repo_root / "deploy" / "supervisor" / "entrypoint.sh",
        repo_root / "deploy" / "fly" / "entrypoint.sh",
        repo_root / "deploy" / "fly" / "release.sh",
    )
    for path in entrypoints:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        assert "farna.db.alignment --report" in text
        assert "schema-pin.json" not in text
        assert "load_schema_pin" not in text
        assert "clear_schema_pin" not in text


# ---------------------------------------------------------------------------
# The mirror of the alignment guard: release head vs restored pin.
# ---------------------------------------------------------------------------


def test_evaluate_schema_pin_refuses_a_release_head_above_the_pin() -> None:
    older, head = _older_revision_and_head()
    refused = alignment.evaluate_schema_pin(older)
    assert refused.state == alignment.STATE_PIN_REFUSED
    assert refused.release_head == head
    assert older in (refused.message or "")
    assert alignment.FORWARD_UPGRADE_COMMAND in (refused.message or "")
    assert "state=pinned" in (refused.message or "")

    at_head = alignment.evaluate_schema_pin(head)
    assert at_head.state == alignment.STATE_OK
    assert at_head.message is None


def test_evaluate_schema_pin_allows_a_release_that_does_not_ship_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unshipped = alignment.evaluate_schema_pin("a_revision_this_release_does_not_ship")
    assert unshipped.state == alignment.STATE_OK
    assert unshipped.message is None

    with pytest.raises(alignment.AlignmentCheckError, match="no restored revision"):
        alignment.evaluate_schema_pin("   ")

    monkeypatch.setattr(alignment, "release_revision_ids", lambda: frozenset({"only_rev"}))
    monkeypatch.setattr(alignment, "release_head", lambda: None)
    with pytest.raises(alignment.AlignmentCheckError, match="could not read this release's migration head"):
        alignment.evaluate_schema_pin("only_rev")
    with pytest.raises(alignment.AlignmentCheckError, match="could not read this release's migration head"):
        alignment.evaluate_schema_pin("an_unshipped_revision")

    def _unreadable() -> frozenset[str]:
        raise alignment.AlignmentCheckError("tree unreadable")

    monkeypatch.setattr(alignment, "release_revision_ids", _unreadable)
    with pytest.raises(alignment.AlignmentCheckError, match="tree unreadable"):
        alignment.evaluate_schema_pin("only_rev")


def test_evaluate_schema_pin_allows_an_older_release_to_serve_a_newer_restored_schema() -> None:
    newer_restored_revision = "a_revision_from_a_newer_release_this_one_does_not_ship"
    report = alignment.evaluate_schema_pin(newer_restored_revision)
    assert report.state == alignment.STATE_OK
    assert report.message is None
    result = alignment.check_alignment([newer_restored_revision], alignment.release_revision_ids())
    assert not result.aligned


# ---------------------------------------------------------------------------
# Restored revision reader (fail closed) and the pin gate's error branches.
# ---------------------------------------------------------------------------


def _patch_recorded_revisions(monkeypatch: pytest.MonkeyPatch, revisions: list[str] | Exception) -> None:
    def _reader(_url: str, *, strict: bool = False) -> list[str]:
        if isinstance(revisions, Exception):
            raise revisions
        return revisions

    monkeypatch.setattr(upgrade, "_database_revisions", _reader)


def test_restored_database_revision_reads_the_single_recorded_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_recorded_revisions(monkeypatch, ["0394_restored"])
    assert restore.restored_database_revision("postgresql://owner:pw@localhost/db") == "0394_restored"


def test_restored_database_revision_fails_closed_on_missing_or_ambiguous_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_recorded_revisions(monkeypatch, [])
    with pytest.raises(restore.SchemaPinError, match="no alembic revision"):
        restore.restored_database_revision("postgresql://owner@localhost/db")

    _patch_recorded_revisions(monkeypatch, ["rev-a", "rev-b"])
    with pytest.raises(restore.SchemaPinError, match="2 alembic revisions"):
        restore.restored_database_revision("postgresql://owner@localhost/db")


def test_restored_database_revision_fails_closed_on_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_recorded_revisions(monkeypatch, upgrade.UpgradeError("connection refused"))
    with pytest.raises(restore.SchemaPinError, match="could not read the restored database"):
        restore.restored_database_revision("postgresql://owner@localhost/db")


def test_restored_database_revision_fails_closed_through_the_shared_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(psycopg, "connect", _refuse)
    with pytest.raises(restore.SchemaPinError, match="could not read the restored database"):
        restore.restored_database_revision("postgresql://owner@localhost/db")
    assert upgrade._database_revisions("postgresql://owner@localhost/db") == ["unknown"]


@pytest.mark.usefixtures("_reset_launcher_settings")
def test_a_resumed_restore_that_records_the_pin_refuses_in_the_same_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.cli import backup as backup_mod
    from tests.unit.launcher.test_entry import _install_boot_mocks

    older, _head = _older_revision_and_head()
    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    monkeypatch.setattr(restore, "restored_database_revision", lambda _url: older)

    def _resume(data_dir_arg: Path, *, bin_dir: Path | None = None) -> bool:
        order.append("restore-resume")
        restore.mark_replay_committed(data_dir_arg)
        return True

    monkeypatch.setattr(backup_mod, "complete_pending_restore", _resume)

    with pytest.raises(entry.SchemaPinRefusedError, match="SCHEMA PIN REFUSED"):
        entry.run_start(data_dir)

    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == older
    assert "restore-resume" in order
    assert "secrets" not in order


@pytest.mark.usefixtures("_reset_launcher_settings")
def test_a_pending_restore_completes_before_a_preexisting_pin_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.cli import backup as backup_mod
    from tests.unit.launcher.test_entry import _install_boot_mocks

    older, _head = _older_revision_and_head()
    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    _record_pin(data_dir, older)
    monkeypatch.setattr(restore, "restored_database_revision", lambda _url: older)

    def _resume(data_dir_arg: Path, *, bin_dir: Path | None = None) -> bool:
        order.append("restore-resume")
        restore.mark_replay_committed(data_dir_arg)
        return True

    monkeypatch.setattr(backup_mod, "complete_pending_restore", _resume)

    with pytest.raises(entry.SchemaPinRefusedError, match="SCHEMA PIN REFUSED"):
        entry.run_start(data_dir)

    marker = restore.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_POST_COMMIT
    assert "restore-resume" in order
    assert "secrets" not in order
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == older


@pytest.mark.usefixtures("_reset_launcher_settings")
def test_a_pending_post_commit_restore_completes_before_the_pin_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.cli import backup as backup_mod
    from tests.unit.launcher.test_entry import _install_boot_mocks

    older, _head = _older_revision_and_head()
    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    monkeypatch.setattr(restore, "restored_database_revision", lambda _url: older)
    restore.mark_replay_committed(data_dir)

    def _resume(_data_dir_arg: Path, *, bin_dir: Path | None = None) -> bool:
        order.append("restore-resume")
        return True

    monkeypatch.setattr(backup_mod, "complete_pending_restore", _resume)

    with pytest.raises(entry.SchemaPinRefusedError, match="SCHEMA PIN REFUSED"):
        entry.run_start(data_dir)

    assert "restore-resume" in order
    assert "secrets" not in order
    pin = restore.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == older


def test_clearing_the_pin_before_a_resumed_commit_is_not_undone_by_the_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, _head = _older_revision_and_head()
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    _record_pin(data_dir, older)
    assert upgrade.clear_restore_schema_pin(data_dir, reason="explicit forward upgrade") is True
    assert restore.load_schema_pin(data_dir) is None
    monkeypatch.setattr(restore, "restored_database_revision", lambda _url: older)

    restore.mark_replay_committed(data_dir)

    marker = restore.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_POST_COMMIT
    assert restore.load_schema_pin(data_dir) is None
    assert entry._assert_schema_pin_allows_start(data_dir) is None


def test_assert_schema_pin_allows_start_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert entry._assert_schema_pin_allows_start(tmp_path / "absent") is None

    corrupt_dir = tmp_path / "corrupt"
    _write_pin_raw(corrupt_dir, {"state": "bogus"})
    with caplog.at_level("ERROR", logger="farna.launcher.entry"), pytest.raises(entry.SchemaPinRefusedError, match="unreadable"):
        entry._assert_schema_pin_allows_start(corrupt_dir)
    assert "state=corrupt" in caplog.text

    unreadable_dir = tmp_path / "unreadable"
    _record_pin(unreadable_dir, "rev-old")

    def _unreadable(_revision: str) -> alignment.SchemaPinReport:
        raise alignment.AlignmentCheckError("tree unreadable")

    monkeypatch.setattr(alignment, "evaluate_schema_pin", _unreadable)
    with caplog.at_level("ERROR", logger="farna.launcher.entry"), pytest.raises(entry.SchemaPinRefusedError, match="cannot be checked"):
        entry._assert_schema_pin_allows_start(unreadable_dir)
    assert "state=pinned" in caplog.text


def test_schema_pin_gate_precedes_the_upgrade_marker_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, _head = _older_revision_and_head()
    data_dir = tmp_path / "data"
    _record_pin(data_dir, older)
    (data_dir / "upgrade.json").write_text(
        json.dumps(
            {
                "state": "fallback",
                "previous_version": "1.0.0",
                "target_version": "2.0.0",
                "fallback_used": True,
                "fallback_boot_consumed": False,
            }
        ),
        encoding="utf-8",
    )

    def _must_not_reexec(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the pin refusal must precede the upgrade-marker fallback re-exec")

    monkeypatch.setattr(entry, "_assert_upgrade_marker_allows_start", _must_not_reexec)
    with pytest.raises(entry.SchemaPinRefusedError):
        entry.run_start(data_dir)


# ---------------------------------------------------------------------------
# CLI legibility: non-zero exit with the state named.
# ---------------------------------------------------------------------------


def test_start_cli_refuses_the_pin_with_a_distinct_non_zero_exit(tmp_path: Path) -> None:
    older, _head = _older_revision_and_head()
    data_dir = tmp_path / "data"
    pin_path = _record_pin(data_dir, older)
    before = pin_path.read_bytes()

    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(data_dir)])

    assert result.exit_code == alignment.EXIT_SCHEMA_PIN_REFUSED
    assert "SCHEMA PIN REFUSED" in result.output
    assert "upgrade forward" in result.output
    assert "Traceback" not in result.output
    assert pin_path.read_bytes() == before

    precheck = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])
    assert precheck.exit_code == alignment.EXIT_SCHEMA_PIN_REFUSED
    assert "SCHEMA PIN REFUSED" in precheck.output


def test_check_upgrade_marker_skips_the_pin_gate_while_a_restore_is_pending(tmp_path: Path) -> None:
    older, _head = _older_revision_and_head()
    archive = _archive_with_dump(tmp_path)
    data_dir = _begin_protocol(tmp_path, archive)
    pin_path = _record_pin(data_dir, older)
    before = pin_path.read_bytes()

    result = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert pin_path.read_bytes() == before


def test_upgrade_forward_without_a_pin_still_boots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    calls: list[Path] = []

    def _fake_run_start(resolved: Path, *, detach: bool = False) -> int:
        calls.append(resolved)
        return 0

    monkeypatch.setattr(entry, "run_start", _fake_run_start)
    result = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert "no post-restore schema pin" in result.output
    assert calls == [data_dir]


def test_upgrade_forward_reports_failures_legibly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    def _pin_refused(resolved: Path, *, detach: bool = False) -> int:
        raise entry.SchemaPinRefusedError("SCHEMA PIN REFUSED: still pinned")

    monkeypatch.setattr(entry, "run_start", _pin_refused)
    refused = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])
    assert refused.exit_code == alignment.EXIT_SCHEMA_PIN_REFUSED
    assert "SCHEMA PIN REFUSED" in refused.output

    def _interrupted(resolved: Path, *, detach: bool = False) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(entry, "run_start", _interrupted)
    interrupted = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])
    assert interrupted.exit_code == 0

    def _boot_failed(resolved: Path, *, detach: bool = False) -> int:
        raise OSError("port in use")

    monkeypatch.setattr(entry, "run_start", _boot_failed)
    failed = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])
    assert failed.exit_code == 1
    assert "port in use" in failed.output

    def _clear_failed(_data_dir: Path, *, reason: str) -> bool:
        raise OSError("permission denied")

    monkeypatch.setattr(upgrade, "clear_restore_schema_pin", _clear_failed)
    clear_failed = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])
    assert clear_failed.exit_code == 1
    assert "could not clear the post-restore schema pin" in clear_failed.output


# ---------------------------------------------------------------------------
# The native explicit upgrade clears the pin after the snapshot, before boot.
# ---------------------------------------------------------------------------


def test_explicit_native_upgrade_clears_the_pin_after_preflight_before_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    _record_pin(data_dir, "0394_restored")
    events: list[str] = []

    class _StopUpgradeError(Exception):
        pass

    monkeypatch.setattr(upgrade, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade, "_refuse_upgrade_after_unacknowledged_failure", lambda _d: None)
    monkeypatch.setattr(upgrade, "_resolve_current_target", lambda _root: tmp_path / "versions" / "1.1.0")
    monkeypatch.setattr(upgrade, "scrub_os_environment", lambda: None)
    monkeypatch.setattr(
        upgrade,
        "_resolve_upgrade_assets",
        lambda **_kwargs: (tmp_path / "release.tgz", "1.2.0", tmp_path / "manifest.json", tmp_path / "manifest.sig"),
    )
    monkeypatch.setattr(upgrade, "_verify_release_stage", lambda *_args, **_kwargs: SimpleNamespace(release="bundle-v1.2.0"))
    monkeypatch.setattr(upgrade, "extract_and_verify_bundle", lambda *_args, **_kwargs: tmp_path / "bundle")
    monkeypatch.setattr(upgrade, "_verify_extracted_bundle_artifacts", lambda *_args, **_kwargs: None)

    def _preflight(**_kwargs: Any) -> None:
        events.append("preflight")
        assert restore.load_schema_pin(data_dir) is not None

    monkeypatch.setattr(upgrade, "_run_upgrade_preflight", _preflight)

    def _write_marker(*_args: Any, **_kwargs: Any) -> Path:
        events.append("marker")
        assert restore.load_schema_pin(data_dir) is None
        raise _StopUpgradeError

    monkeypatch.setattr(upgrade, "write_upgrade_marker", _write_marker)

    with pytest.raises(_StopUpgradeError):
        upgrade.perform_upgrade(data_dir, install_root=tmp_path / "install")

    assert events == ["preflight", "marker"]
    assert restore.load_schema_pin(data_dir) is None


class _DetachExitError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def test_detached_handshake_marks_a_pin_refusal_for_exit_77() -> None:
    assert entry._parse_detached_handshake_line("ready") is None
    failed = entry._parse_detached_handshake_line("failed: boom")
    assert failed is not None
    assert "boom" in failed
    assert entry._detached_outcome_exit_code(failed) == 1
    refused = entry._parse_detached_handshake_line("refused: SCHEMA PIN REFUSED: pinned")
    assert refused is not None
    assert "SCHEMA PIN REFUSED: pinned" in refused
    assert entry._detached_outcome_exit_code(refused) == alignment.EXIT_SCHEMA_PIN_REFUSED


def test_await_detached_handshake_maps_a_refusal_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry.select, "select", lambda r, w, x, timeout: (r, [], []))
    chunks = iter([b"refused: SCHEMA PIN REFUSED: pinned\n"])
    monkeypatch.setattr(os, "read", lambda fd, size: next(chunks))
    outcome = entry._await_detached_handshake(0)
    assert outcome is not None
    assert "SCHEMA PIN REFUSED: pinned" in outcome
    assert entry._detached_outcome_exit_code(outcome) == alignment.EXIT_SCHEMA_PIN_REFUSED


def test_detach_grandchild_signals_a_pin_refusal_and_returns_77(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "fork", lambda: 0, raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    written: list[tuple[int, bytes]] = []

    def _write(fd: int, data: bytes) -> int:
        written.append((fd, data))
        return len(data)

    monkeypatch.setattr(os, "write", _write)
    monkeypatch.setattr(entry, "_redirect_stdio", lambda log: None)

    def _refuse(*_args: Any, **_kwargs: Any) -> int:
        raise entry.SchemaPinRefusedError("SCHEMA PIN REFUSED: pinned above this release")

    monkeypatch.setattr(entry, "_run_foreground", _refuse)

    code = entry.run_start(tmp_path / "data", detach=True)

    assert code == alignment.EXIT_SCHEMA_PIN_REFUSED
    assert written == [(102, b"refused: SCHEMA PIN REFUSED: pinned above this release\n")]
    assert "SCHEMA PIN REFUSED" in capsys.readouterr().err

    pipe_bytes = written[0][1]
    monkeypatch.setattr(entry.select, "select", lambda r, w, x, timeout: (r, [], []))
    chunks = iter([pipe_bytes])
    monkeypatch.setattr(os, "read", lambda fd, size: next(chunks))
    outcome = entry._await_detached_handshake(0)

    assert outcome is not None
    assert "SCHEMA PIN REFUSED: pinned above this release" in outcome
    assert entry._detached_outcome_exit_code(outcome) == alignment.EXIT_SCHEMA_PIN_REFUSED


def test_detach_grandchild_generic_failure_speaks_the_failed_handshake(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "fork", lambda: 0, raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    written: list[tuple[int, bytes]] = []
    monkeypatch.setattr(os, "write", lambda fd, data: written.append((fd, data)) or len(data))
    monkeypatch.setattr(entry, "_redirect_stdio", lambda log: None)

    def _fail(*_args: Any, **_kwargs: Any) -> int:
        raise entry.BootError("boom")

    monkeypatch.setattr(entry, "_run_foreground", _fail)

    code = entry.run_start(tmp_path / "data", detach=True)

    assert code == 1
    assert written == [(102, b"failed: boom\n")]
    assert "boom" in capsys.readouterr().err


def test_detach_grandchild_system_exit_speaks_the_failed_handshake(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "fork", lambda: 0, raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    written: list[tuple[int, bytes]] = []
    monkeypatch.setattr(os, "write", lambda fd, data: written.append((fd, data)) or len(data))
    monkeypatch.setattr(entry, "_redirect_stdio", lambda log: None)

    def _exit(*_args: Any, **_kwargs: Any) -> int:
        raise SystemExit(3)

    monkeypatch.setattr(entry, "_run_foreground", _exit)

    with pytest.raises(SystemExit) as exc_info:
        entry.run_start(tmp_path / "data", detach=True)

    assert exc_info.value.code == 3
    assert written == [(102, b"failed: 3\n")]


def test_detach_intermediate_parent_exits_77_on_a_pin_refusal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    forks = iter([0, 4242])
    monkeypatch.setattr(os, "fork", lambda: next(forks), raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    refused = entry._parse_detached_handshake_line("refused: SCHEMA PIN REFUSED: pinned")
    monkeypatch.setattr(entry, "_await_detached_handshake", lambda read_fd: refused)
    exits: list[int] = []

    def _fake_exit(code: int) -> None:
        exits.append(code)
        raise _DetachExitError(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)

    with pytest.raises(_DetachExitError) as exc_info:
        entry.run_start(tmp_path / "data", detach=True)

    assert exc_info.value.code == alignment.EXIT_SCHEMA_PIN_REFUSED
    assert exits == [alignment.EXIT_SCHEMA_PIN_REFUSED]
    assert "SCHEMA PIN REFUSED" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("decoded_status", "expected"),
    [(77, 77), (-9, 1)],
    ids=["clean-exit-code", "signal-terminated"],
)
def test_detach_original_parent_propagates_the_child_exit_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    decoded_status: int,
    expected: int,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "fork", lambda: 1234, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    monkeypatch.setattr(os, "waitpid", lambda pid, options: (pid, 0))
    monkeypatch.setattr(os, "waitstatus_to_exitcode", lambda status: decoded_status)
    exits: list[int] = []

    def _fake_exit(code: int) -> None:
        exits.append(code)
        raise _DetachExitError(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)

    with pytest.raises(_DetachExitError) as exc_info:
        entry.run_start(tmp_path / "data", detach=True)

    assert exc_info.value.code == expected
    assert exits == [expected]


def test_upgrade_forward_clears_pin_before_a_failed_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, _head = _older_revision_and_head()
    data_dir = tmp_path / "data"
    _record_pin(data_dir, older)

    def _boot_fails(resolved: Path, *, detach: bool = False) -> int:
        assert restore.load_schema_pin(resolved) is None
        raise entry.BootError("boot failed after the pin was cleared")

    monkeypatch.setattr(entry, "run_start", _boot_fails)

    result = CliRunner().invoke(cli_main.cli, ["upgrade", "forward", "--data-dir", str(data_dir)])

    assert result.exit_code == 1
    assert restore.load_schema_pin(data_dir) is None
    cleared = json.loads(restore.schema_pin_path(data_dir).read_text(encoding="utf-8"))
    assert cleared["state"] == restore.SCHEMA_PIN_STATE_CLEARED


@pytest.mark.skipif(os.name != "posix", reason="posix symlink swap only (TODO(P3) windows seam)")
def test_a_failed_forward_boot_leaves_the_pin_cleared_with_the_snapshot_as_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patched_trust_store: Any,
) -> None:
    from tests.unit.launcher.test_launcher_shared import (
        _upgrade_dump_seam,
        _upgrade_fetch_seam,
        _upgrade_release_fixture,
        _upgrade_seed_data_dir,
        _upgrade_seed_install_root,
    )

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    _record_pin(data_dir, "0394_restored")
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)

    monkeypatch.setattr(upgrade, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade, "no_live_process_inside", lambda root: None)
    monkeypatch.setattr(upgrade, "scrub_os_environment", lambda: None)
    monkeypatch.setattr(upgrade, "live_database_revisions", lambda _data_dir: ["unknown"])
    monkeypatch.setattr(upgrade, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    monkeypatch.setattr(upgrade, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})

    def _boot(boot_argv: Any, *, api_port: int) -> int:
        assert restore.load_schema_pin(data_dir) is None
        raise upgrade.UpgradeError("the new bundle boot FAILED")

    with pytest.raises(upgrade.UpgradeError) as caught:
        upgrade.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=_boot,
        )

    refusal_text = str(caught.value)
    assert "Exact manual restore command:" in refusal_text
    assert "pre-upgrade-dump-fake-1" in refusal_text
    assert restore.load_schema_pin(data_dir) is None
    cleared = json.loads(restore.schema_pin_path(data_dir).read_text(encoding="utf-8"))
    assert cleared["state"] == restore.SCHEMA_PIN_STATE_CLEARED
