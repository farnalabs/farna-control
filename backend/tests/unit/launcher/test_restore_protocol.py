"""D4 restore protocol tests: marker transitions and idempotent resume state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from farna.launcher import restore

_MARKER_ID = "a" * 32


def _begin(tmp_path: Path, *, previous_key: str | None = "old-key") -> Path:
    return restore.begin_restore(
        tmp_path,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=previous_key,
        db_url="postgresql://owner@localhost/db",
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
    status = restore.restore_status(tmp_path)
    assert status is not None
    assert status["credentials_reencrypted"] is True
    assert status["mixed_key_pending"] is False
    assert "previous_fernet_key" not in status
    assert "db_url" not in status
    assert "app_url" not in status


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


def test_pending_restore_is_completed_before_secrets_and_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """D4: the next ``start`` completes a pending restore before loading state."""
    from farna.launcher.entry import run_start
    from tests.unit.launcher.test_entry import _install_boot_mocks

    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    restore.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id="d" * 32,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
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

    payload["restore"] = {"state": "corrupt", "problem": "bad json"}
    corrupt = CliRunner().invoke(cli, ["status"])
    assert corrupt.exit_code == 0, corrupt.output
    assert "restore: marker unreadable (bad json)" in corrupt.output
