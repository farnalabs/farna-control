"""D4 restore protocol tests: marker transitions and idempotent resume state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from farna.launcher import restore

_MARKER_ID = "a" * 32


def _valid_payload(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": restore.RESTORE_MARKER_SCHEMA_VERSION,
        "phase": restore.RESTORE_PHASE_REPLAYING,
        "marker_id": _MARKER_ID,
        "backup_dir": str(tmp_path / "archive"),
        "started_at": 1.0,
        "committed_at": None,
        "completed_at": None,
        "steps_completed": [],
        "reencryption_required": False,
        "target_fernet_key_hash": "h",
        "previous_fernet_key": None,
        "db_url": "postgresql://x/y",
        "admin_url": "postgresql://owner@localhost/db",
        "app_url": "postgresql://a/b",
    }
    payload.update(overrides)
    return payload


def _write_raw(tmp_path: Path, payload: object) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / restore.RESTORE_MARKER_FILENAME).write_text(json.dumps(payload), encoding="utf-8")
    return data_dir


def _begin(tmp_path: Path, *, previous_key: str | None = "old-key") -> Path:
    return restore.begin_restore(
        tmp_path,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=previous_key,
        db_url="postgresql://owner@localhost/db",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app@localhost/db",
        reencryption_required=previous_key is not None,
        target_fernet_key_hash="target-hash",
        started_at=1.0,
    )


def test_restore_marker_is_replaying_before_replay_and_post_commit_after(tmp_path: Path) -> None:
    path = _begin(tmp_path)
    marker = restore.load_restore_marker(tmp_path)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_REPLAYING
    assert not marker["steps_completed"]
    restore.mark_replay_committed(tmp_path, committed_at=2.0)
    marker = restore.load_restore_marker(tmp_path)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_POST_COMMIT
    assert marker["committed_at"] == 2.0
    assert path.read_text(encoding="utf-8")


def test_every_post_commit_step_is_idempotent_and_clears_sensitive_marker_data(tmp_path: Path) -> None:
    _begin(tmp_path)
    restore.mark_replay_committed(tmp_path, committed_at=2.0)
    for index, step in enumerate(restore.POST_COMMIT_STEPS, start=1):
        restore.mark_post_commit_step_completed(tmp_path, step, completed_at=2.0 + index)
        before = (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes()
        restore.mark_post_commit_step_completed(tmp_path, step, completed_at=99.0)
        after = (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes()
        assert after == before
    marker = restore.load_restore_marker(tmp_path)
    assert marker is not None
    assert marker["phase"] == restore.RESTORE_PHASE_COMPLETED
    assert marker["previous_fernet_key"] is None
    assert marker["db_url"] is None
    assert marker["app_url"] is None
    assert marker["admin_url"] is None
    status = restore.restore_status(tmp_path)
    assert status is not None
    assert status["credentials_reencrypted"] is True
    assert status["mixed_key_pending"] is False
    assert "previous_fernet_key" not in status
    assert "db_url" not in status
    assert "app_url" not in status
    assert "admin_url" not in status


def test_restore_marker_rejects_out_of_order_post_commit_step(tmp_path: Path) -> None:
    _begin(tmp_path)
    restore.mark_replay_committed(tmp_path)
    with pytest.raises(restore.RestoreProtocolError, match="out of order"):
        restore.mark_post_commit_step_completed(tmp_path, "posture_rerun")


def test_restore_status_flags_mixed_key_state_without_exposing_keys(tmp_path: Path) -> None:
    _begin(tmp_path, previous_key="old-secret-key")
    restore.mark_replay_committed(tmp_path)
    restore.mark_post_commit_step_completed(tmp_path, "checkpoint_reinsertion")
    status = restore.restore_status(tmp_path)
    assert status is not None
    assert status["state"] == restore.RESTORE_PHASE_POST_COMMIT
    assert status["mixed_key_pending"] is True
    assert status["steps_pending"] == ["credential_reencryption", "posture_rerun", "data_dir_adoption"]
    assert "old-secret-key" not in json.dumps(status)


def test_restore_is_pending_handles_absent_completed_and_corrupt_markers(tmp_path: Path) -> None:
    assert restore.restore_is_pending(tmp_path) is False
    _begin(tmp_path, previous_key=None)
    assert restore.restore_is_pending(tmp_path) is True
    restore.mark_replay_committed(tmp_path)
    for step in restore.POST_COMMIT_STEPS:
        restore.mark_post_commit_step_completed(tmp_path, step)
    assert restore.restore_is_pending(tmp_path) is False
    (tmp_path / restore.RESTORE_MARKER_FILENAME).write_text("not-json", encoding="utf-8")
    assert restore.restore_is_pending(tmp_path) is True
    status = restore.restore_status(tmp_path)
    assert status is not None
    assert status["state"] == "corrupt"


def test_replay_commit_sentinel_is_validated_and_contains_the_marker_id() -> None:
    sql = restore.restore_commit_sentinel_sql(_MARKER_ID)
    assert restore.RESTORE_COMMIT_SENTINEL_TABLE in sql
    assert _MARKER_ID in sql
    with pytest.raises(restore.RestoreProtocolError, match="invalid restore marker id"):
        restore.restore_commit_sentinel_sql("not-safe")


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"schema_version": 2}, "unsupported schema_version"),
        ({"schema_version": True}, "unsupported schema_version"),
        ({"marker_id": "short"}, "invalid marker_id"),
        ({"backup_dir": ""}, "has no backup_dir"),
        ({"started_at": "soon"}, "non-numeric started_at"),
        ({"started_at": True}, "non-numeric started_at"),
        ({"reencryption_required": "yes"}, "non-boolean reencryption_required"),
        ({"target_fernet_key_hash": 7}, "non-string target_fernet_key_hash"),
        ({"phase": "bogus"}, "invalid phase"),
        ({"steps_completed": "checkpoint_reinsertion"}, "not a list of step names"),
        ({"steps_completed": [1]}, "not a list of step names"),
        ({"steps_completed": ["posture_rerun"]}, "not a leading prefix"),
        ({"committed_at": 1.0}, "a replaying marker cannot carry commit state"),
        ({"completed_at": 1.0}, "a replaying marker cannot carry commit state"),
        ({"committed_at": "later"}, "committed_at is not a number"),
        ({"completed_at": "later"}, "completed_at is not a number"),
        ({"db_url": 5}, "non-string db_url"),
        ({"db_url": ""}, "an incomplete restore needs db_url"),
        ({"app_url": ""}, "an incomplete restore needs app_url"),
        ({"admin_url": 5}, "non-string admin_url"),
        ({"admin_url": ""}, "an incomplete restore needs admin_url"),
    ],
    ids=[
        "schema-2",
        "schema-bool",
        "marker-short",
        "backup-empty",
        "started-str",
        "started-bool",
        "reencryption-str",
        "hash-int",
        "phase-bogus",
        "steps-str",
        "steps-int",
        "steps-not-prefix",
        "replaying-committed",
        "replaying-completed",
        "committed-str",
        "completed-str",
        "db-url-int",
        "db-url-empty",
        "app-url-empty",
        "admin-url-int",
        "admin-url-empty",
    ],
)
def test_invalid_restore_markers_fail_closed(tmp_path: Path, overrides: dict[str, Any], match: str) -> None:
    data_dir = _write_raw(tmp_path, _valid_payload(tmp_path, **overrides))
    with pytest.raises(restore.RestoreProtocolError, match=match):
        restore.load_restore_marker(data_dir)


def test_invalid_phase_shapes_fail_closed(tmp_path: Path) -> None:
    post_without_commit = _write_raw(tmp_path / "a", _valid_payload(tmp_path / "a", phase=restore.RESTORE_PHASE_POST_COMMIT))
    with pytest.raises(restore.RestoreProtocolError, match="a post-commit marker needs committed_at"):
        restore.load_restore_marker(post_without_commit)
    post_done = _write_raw(
        tmp_path / "b",
        _valid_payload(tmp_path / "b", phase=restore.RESTORE_PHASE_POST_COMMIT, committed_at=1.0, steps_completed=list(restore.POST_COMMIT_STEPS)),
    )
    with pytest.raises(restore.RestoreProtocolError, match="at least one pending step"):
        restore.load_restore_marker(post_done)
    complete_no_time = _write_raw(
        tmp_path / "c",
        _valid_payload(tmp_path / "c", phase=restore.RESTORE_PHASE_COMPLETED, committed_at=1.0, steps_completed=list(restore.POST_COMMIT_STEPS)),
    )
    with pytest.raises(restore.RestoreProtocolError, match="a completed marker needs"):
        restore.load_restore_marker(complete_no_time)


def test_incomplete_restore_with_pending_reencryption_needs_the_previous_key(tmp_path: Path) -> None:
    data_dir = _write_raw(
        tmp_path,
        _valid_payload(tmp_path, phase=restore.RESTORE_PHASE_POST_COMMIT, committed_at=1.0, reencryption_required=True, previous_fernet_key=None),
    )
    with pytest.raises(restore.RestoreProtocolError, match="previous FERNET_KEY is missing"):
        restore.load_restore_marker(data_dir)


def test_non_object_and_unreadable_markers_fail_closed(tmp_path: Path) -> None:
    data_dir = _write_raw(tmp_path, ["not", "an", "object"])
    with pytest.raises(restore.RestoreProtocolError, match="is not a JSON object"):
        restore.load_restore_marker(data_dir)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / restore.RESTORE_MARKER_FILENAME).mkdir()
    with pytest.raises(restore.RestoreProtocolError, match="is unreadable"):
        restore.load_restore_marker(broken)


def test_load_restore_marker_returns_none_when_absent(tmp_path: Path) -> None:
    assert restore.load_restore_marker(tmp_path / "missing") is None


def test_restore_is_pending_branches(tmp_path: Path) -> None:
    assert restore.restore_is_pending(tmp_path / "missing") is False
    non_object = _write_raw(tmp_path / "a", ["list"])
    assert restore.restore_is_pending(non_object) is True
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / restore.RESTORE_MARKER_FILENAME).write_text("{", encoding="utf-8")
    assert restore.restore_is_pending(broken) is True
    unreadable = tmp_path / "dir"
    unreadable.mkdir()
    (unreadable / restore.RESTORE_MARKER_FILENAME).mkdir()
    assert restore.restore_is_pending(unreadable) is True


def test_begin_restore_requires_the_previous_key_for_reencryption(tmp_path: Path) -> None:
    with pytest.raises(restore.RestoreProtocolError, match="without the previous FERNET_KEY"):
        restore.begin_restore(
            tmp_path,
            backup_dir=tmp_path,
            marker_id=_MARKER_ID,
            previous_fernet_key=None,
            db_url="postgresql://x/y",
            admin_url="postgresql://owner@localhost/db",
            app_url="postgresql://a/b",
            reencryption_required=True,
            target_fernet_key_hash="h",
        )


def test_mark_replay_committed_is_idempotent(tmp_path: Path) -> None:
    _begin(tmp_path)
    restore.mark_replay_committed(tmp_path, committed_at=2.0)
    before = (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes()
    restore.mark_replay_committed(tmp_path, committed_at=99.0)
    assert (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes() == before


def test_mark_post_commit_step_rejects_a_step_after_completion(tmp_path: Path) -> None:
    _begin(tmp_path, previous_key=None)
    restore.mark_replay_committed(tmp_path)
    for step in restore.POST_COMMIT_STEPS:
        restore.mark_post_commit_step_completed(tmp_path, step)
    with pytest.raises(restore.RestoreProtocolError, match="already complete"):
        restore.mark_post_commit_step_completed(tmp_path, "bogus")


def test_discard_restore_marker_reports_whether_removed(tmp_path: Path) -> None:
    assert restore.discard_restore_marker(tmp_path) is False
    _begin(tmp_path)
    assert restore.discard_restore_marker(tmp_path) is True
    assert restore.load_restore_marker(tmp_path) is None


def test_pending_restore_is_completed_before_secrets_and_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """D4: the next ``start`` completes a pending restore before loading state."""
    from farna.launcher.entry import run_start
    from tests.unit.launcher.test_entry import _install_boot_mocks

    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    from farna.launcher.entry import _complete_pending_restore_before_boot

    assert _complete_pending_restore_before_boot(data_dir, tmp_path) is False, "no marker: nothing to complete"
    restore.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id="d" * 32,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash="hash",
    )
    restore.mark_replay_committed(data_dir)
    import farna.cli.backup as backup_mod

    calls: list[tuple[Path, Path | None]] = []

    def _resume(data_dir_arg: Path, *, bin_dir: Path | None = None) -> bool:
        calls.append((data_dir_arg, bin_dir))
        order.append("restore-resume")
        return True

    monkeypatch.setattr(backup_mod, "complete_pending_restore", _resume)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    code = run_start(data_dir, serve=lambda *a, **k: order.append("serve"))
    assert code == 0
    assert len(calls) == 1
    assert order.index("restore-resume") < order.index("secrets")


def test_collect_status_includes_the_credential_free_restore_readout(tmp_path: Path) -> None:
    from farna.launcher.supervisor import collect_status

    data_dir = tmp_path / "data"
    assert "restore" not in collect_status(data_dir)
    _begin(data_dir, previous_key="old-secret-key")
    restore.mark_replay_committed(data_dir)
    status = collect_status(data_dir)
    restore_view = status["restore"]
    assert restore_view["state"] == restore.RESTORE_PHASE_POST_COMMIT
    assert restore_view["mixed_key_pending"] is True
    assert "old-secret-key" not in json.dumps(status)


def test_status_cli_prints_the_restore_readout(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from farna.cli.main import cli

    payload: dict[str, object] = {
        "data_dir": "d",
        "initialized": False,
        "components": {},
        "restore": {
            "state": restore.RESTORE_PHASE_POST_COMMIT,
            "steps_completed": ["checkpoint_reinsertion"],
            "steps_pending": ["credential_reencryption", "posture_rerun", "data_dir_adoption"],
            "mixed_key_pending": True,
            "backup_dir": "/backups/pre-upgrade",
        },
    }
    monkeypatch.setattr("farna.launcher.supervisor.collect_status", lambda _d: payload)
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 0, result.output
    assert "restore: INCOMPLETE state=post_commit" in result.output
    assert "MIXED KEY" in result.output

    payload["restore"] = {
        "state": restore.RESTORE_PHASE_COMPLETED,
        "steps_completed": list(restore.POST_COMMIT_STEPS),
        "steps_pending": [],
        "mixed_key_pending": False,
        "credentials_reencrypted": True,
        "backup_dir": "/backups/pre-upgrade",
    }
    completed = CliRunner().invoke(cli, ["status"])
    assert completed.exit_code == 0, completed.output
    assert "restore: completed from /backups/pre-upgrade (credentials re-encrypted)" in completed.output
    assert "MIXED KEY" not in completed.output

    payload["restore"] = {
        "state": restore.RESTORE_PHASE_POST_COMMIT,
        "steps_completed": [],
        "steps_pending": "not-a-list",
        "mixed_key_pending": False,
    }
    odd = CliRunner().invoke(cli, ["status"])
    assert odd.exit_code == 0, odd.output
    assert "pending=not-a-list" in odd.output

    payload["restore"] = {"state": "corrupt", "problem": "bad json"}
    corrupt = CliRunner().invoke(cli, ["status"])
    assert corrupt.exit_code == 0, corrupt.output
    assert "restore: marker unreadable (bad json)" in corrupt.output


def test_a_pending_restore_that_turns_out_rolled_back_lets_the_boot_continue(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.launcher.entry import _complete_pending_restore_before_boot

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    restore.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://x/y",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://a/b",
        reencryption_required=False,
        target_fernet_key_hash="h",
    )
    import farna.cli.backup as backup_mod

    monkeypatch.setattr(backup_mod, "complete_pending_restore", lambda *_a, **_k: False)
    assert _complete_pending_restore_before_boot(data_dir, tmp_path) is False


def test_restore_marker_records_admin_url_and_clears_it_on_completion(tmp_path: Path) -> None:
    _begin(tmp_path, previous_key=None)
    marker = restore.load_restore_marker(tmp_path)
    assert marker is not None
    assert marker["admin_url"] == "postgresql://owner@localhost/db"
    restore.mark_replay_committed(tmp_path)
    for step in restore.POST_COMMIT_STEPS:
        restore.mark_post_commit_step_completed(tmp_path, step)
    completed = restore.load_restore_marker(tmp_path)
    assert completed is not None
    assert completed["admin_url"] is None


def test_restore_marker_applies_and_verifies_owner_only_windows_acl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.win_acl as win_acl
    from farna.launcher.win_acl import ACCESS_ALLOWED_ACE_TYPE, DaclEntry, SecurityInfo
    from tests.unit.launcher.test_win_acl import install_fake_win_acl

    monkeypatch.setattr(restore, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)
    _begin(tmp_path, previous_key=None)

    path = tmp_path / restore.RESTORE_MARKER_FILENAME
    assert len(fake.set_calls) == 1
    staged_path, staged_sid = fake.set_calls[0]
    assert Path(staged_path).name.startswith(f".{restore.RESTORE_MARKER_FILENAME}.")
    assert staged_path.endswith(".tmp")
    assert staged_sid == fake.sid
    assert path.exists()
    # A rename preserves the security descriptor on Windows; mirror that in the fake.
    fake.security[str(path)] = fake.security[staged_path]
    assert restore.load_restore_marker(tmp_path) is not None

    fake.seed(
        path,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(
                DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
                DaclEntry(sid="S-1-1-0", access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
            ),
        ),
    )
    with pytest.raises(restore.RestoreProtocolError, match="unsafe Windows ACL"):
        restore.load_restore_marker(tmp_path)


def test_restore_marker_hardening_failure_fails_closed_and_removes_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.win_acl as win_acl
    from tests.unit.launcher.test_win_acl import install_fake_win_acl

    monkeypatch.setattr(restore, "is_windows", lambda: True)
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("denied")

    with pytest.raises(restore.RestoreProtocolError, match="could not enforce an owner-only Windows ACL"):
        _begin(tmp_path, previous_key=None)
    assert not (tmp_path / restore.RESTORE_MARKER_FILENAME).exists()

    # An update that fails hardening keeps the previously written marker intact.
    fake.set_raises = None
    _begin(tmp_path, previous_key=None)
    staged_path, _ = fake.set_calls[-1]
    fake.security[str(tmp_path / restore.RESTORE_MARKER_FILENAME)] = fake.security[staged_path]
    before = (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes()
    fake.set_raises = win_acl.WindowsAclError("denied")
    with pytest.raises(restore.RestoreProtocolError, match="could not enforce an owner-only Windows ACL"):
        restore.mark_replay_committed(tmp_path)
    assert (tmp_path / restore.RESTORE_MARKER_FILENAME).read_bytes() == before
