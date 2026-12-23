"""Resumable restore protocol (D4) at the CLI/resume seam â€” DB mocked.

The marker state machine is covered in ``tests/unit/launcher/test_restore_protocol.py``;
the crash-between-every-step matrix against a REAL PostgreSQL lives in
``tests/integration/test_restore_resume_protocol.py``. These tests pin the CLI
wiring (marker written BEFORE the replay commit, completed after) and the
resume entry point the launcher start calls, including every fail-closed exit.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from farna.cli import backup as backup_mod
from farna.cli.backup import _RestoreOptions, cli
from farna.launcher import restore as restore_protocol

_FERNET_KEY = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_APP_DB_URL = "postgresql://farna_control_app:pw@127.0.0.1:5432/farna_control"
_DUMP = b"-- dump\n-- PostgreSQL database dump complete\n"
_MARKER_ID = "c" * 32


def _archive(tmp_path: Path) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "database.sql").write_bytes(_DUMP)
    (archive / "checkpoints.json").write_text("[]", encoding="utf-8")
    manifest = {
        "timestamp": "2024-01-01T00:00:00+00:00",
        "backup_type": "full",
        "db_version": "PostgreSQL 16.0",
        "schema_versions": ["rev1"],
        "fernet_key_hash": backup_mod._fernet_key_hash(_FERNET_KEY),
        "file_checksums": {
            "database.sql": hashlib.sha256(_DUMP).hexdigest(),
            "checkpoints.json": hashlib.sha256(b"[]").hexdigest(),
        },
    }
    (archive / "backup-info.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


def _options(archive: Path, data_dir: Path | None) -> _RestoreOptions:
    return _RestoreOptions(
        backup_dir=archive,
        db_url=None,
        app_db_url=None,
        yes=True,
        previous_fernet_key=None,
        dry_run=False,
        data_dir=data_dir,
        replace_cluster=False,
        no_safety_dump=False,
    )


def _patch_restore_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    """The database seams: every one mocked, the protocol and filesystem REAL."""
    settings = type("S", (), {"fernet_key": _FERNET_KEY, "database_url": _APP_DB_URL})()
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(backup_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(backup_mod, "_get_schema_versions", lambda: ["rev1"])
    monkeypatch.setattr(backup_mod, "_known_revisions", lambda: ["rev1"])
    monkeypatch.setattr(backup_mod, "_db_has_modulo_tables", lambda _url: False)
    monkeypatch.setattr(backup_mod, "_acquire_data_lock", lambda *_a, **_k: MagicMock())
    monkeypatch.setattr(backup_mod, "_safety_dump", lambda *_a, **_k: None)
    monkeypatch.setattr(backup_mod, "_restore_checkpoint_blobs_sync", lambda *_a, **_k: 0)
    monkeypatch.setattr(backup_mod, "_restore_checkpoints_sync", lambda *_a, **_k: 0)
    monkeypatch.setattr(backup_mod, "_restore_checkpoint_writes_sync", lambda *_a, **_k: 0)
    monkeypatch.setattr(backup_mod, "_ensure_restore_posture", lambda *_a, **_k: None)
    monkeypatch.setattr(backup_mod, "_check_collation_versions_sync", lambda *_a, **_k: None)


def test_run_restore_writes_replaying_before_psql_and_completes_the_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    data_dir = tmp_path / "data"
    _patch_restore_phases(monkeypatch)
    seen: dict[str, Any] = {}

    def _psql(_url: str, _input: Path, *, commit_marker_id: str | None = None) -> None:
        marker = restore_protocol.load_restore_marker(data_dir)
        seen["phase_at_replay"] = None if marker is None else marker["phase"]
        seen["marker_id"] = commit_marker_id

    monkeypatch.setattr(backup_mod, "_run_psql", _psql)

    backup_mod._run_restore(_options(archive, data_dir))

    assert seen["phase_at_replay"] == restore_protocol.RESTORE_PHASE_REPLAYING
    assert seen["marker_id"] is not None
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    assert marker["previous_fernet_key"] is None
    assert marker["db_url"] is None
    assert marker["app_url"] is None


def test_run_restore_without_a_data_dir_writes_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    _patch_restore_phases(monkeypatch)
    monkeypatch.setattr(backup_mod, "_run_psql", lambda *_a, **_k: None)

    assert (
        backup_mod._begin_restore_protocol(
            _options(archive, None),
            {"fernet_key_hash": backup_mod._fernet_key_hash(_FERNET_KEY)},
            raw_url="postgresql://owner@localhost/db",
            app_url="postgresql://app@localhost/db",
            keys=backup_mod._RestoreKeys(fernet_key=_FERNET_KEY),
        )
        is None
    )
    backup_mod._run_restore(_options(archive, None))


def _pending_marker(tmp_path: Path, *, completed: list[str], previous_key: str | None = "old-fernet-key") -> Path:
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=previous_key,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=previous_key is not None,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    restore_protocol.mark_replay_committed(data_dir)
    for step in completed:
        restore_protocol.mark_post_commit_step_completed(data_dir, step)
    return data_dir


def _resume_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, archive_key: str = "archive-key") -> list[str]:
    """A pending archive + mocked DB steps; returns the recorded step order."""
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "backup-info.json").write_text(json.dumps({"schema_versions": [], "file_checksums": {}}), encoding="utf-8")
    order: list[str] = []
    monkeypatch.setattr(backup_mod, "_read_and_validate_manifest", lambda _d: {"schema_versions": [], "fernet_key_hash": backup_mod._fernet_key_hash(archive_key)})
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: False)
    monkeypatch.setattr(backup_mod, "_restore_checkpoint_json_exports", lambda *_a, **_k: order.append("checkpoint_reinsertion"))
    monkeypatch.setattr(backup_mod, "_re_encrypt_credentials_sync", lambda *_a, **_k: (order.append("credential_reencryption"), {})[1])
    monkeypatch.setattr(backup_mod, "_ensure_restore_posture", lambda *_a, **_k: order.append("posture_rerun"))
    monkeypatch.setattr(backup_mod, "_adopt_launcher_files", lambda *_a, **_k: order.append("data_dir_adoption") or [])
    monkeypatch.setattr(backup_mod, "_resolve_fernet_key", lambda _d: _FERNET_KEY)
    (archive / "credentials_references.json").write_text(json.dumps({"connector_instances": []}), encoding="utf-8")
    return order


def test_complete_pending_restore_runs_only_the_pending_steps_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order = _resume_env(tmp_path, monkeypatch)
    data_dir = _pending_marker(tmp_path, completed=["checkpoint_reinsertion"])

    assert backup_mod.complete_pending_restore(data_dir) is True

    assert order == ["credential_reencryption", "posture_rerun", "data_dir_adoption"]
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    assert backup_mod.complete_pending_restore(data_dir) is False
    assert order == ["credential_reencryption", "posture_rerun", "data_dir_adoption"], "a completed restore is not re-run"


def test_complete_pending_restore_discards_a_replay_that_never_committed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order = _resume_env(tmp_path, monkeypatch, archive_key=_FERNET_KEY)
    archive = tmp_path / "archive"
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=archive,
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    monkeypatch.setattr(backup_mod, "_restore_commit_recorded", lambda *_a, **_k: False)

    assert backup_mod.complete_pending_restore(data_dir) is False

    assert not (data_dir / restore_protocol.RESTORE_MARKER_FILENAME).exists()
    assert order == [], "a rolled-back replay must not run any post-commit step"


def test_complete_pending_restore_recovers_a_committed_replay_from_the_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order = _resume_env(tmp_path, monkeypatch, archive_key=_FERNET_KEY)
    archive = tmp_path / "archive"
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=archive,
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(backup_mod, "_restore_commit_recorded", lambda url, marker_id: calls.append((url, marker_id)) or True)

    assert backup_mod.complete_pending_restore(data_dir) is True

    assert calls == [("postgresql://owner:pw@127.0.0.1:5432/farna_control", _MARKER_ID)]
    # The key is unchanged, so the credential step records without re-encrypting.
    assert order == ["checkpoint_reinsertion", "posture_rerun", "data_dir_adoption"]
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED


def test_complete_pending_restore_refuses_a_corrupt_marker(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / restore_protocol.RESTORE_MARKER_FILENAME).write_text("{not-json", encoding="utf-8")
    with pytest.raises(click.ClickException, match="not valid JSON"):
        backup_mod.complete_pending_restore(data_dir)


def test_complete_pending_restore_refuses_when_the_archive_is_missing(tmp_path: Path) -> None:
    data_dir = _pending_marker(tmp_path, completed=[])
    with pytest.raises(click.ClickException, match="archive directory"):
        backup_mod.complete_pending_restore(data_dir)


def test_resume_reencryption_refuses_a_changed_target_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resume_env(tmp_path, monkeypatch)
    data_dir = _pending_marker(tmp_path, completed=["checkpoint_reinsertion"])
    monkeypatch.setattr(backup_mod, "_resolve_fernet_key", lambda _d: "different-key")
    with pytest.raises(click.ClickException, match="FERNET_KEY for"):
        backup_mod.complete_pending_restore(data_dir)


def test_restore_protocol_step_rejects_an_unknown_step(tmp_path: Path) -> None:
    with pytest.raises(click.ClickException, match="unknown restore protocol step"):
        backup_mod._run_restore_protocol_step(
            "bogus",
            data_dir=tmp_path,
            backup_dir=tmp_path,
            manifest={},
            raw_url="postgresql://x",
            app_url="postgresql://y",
            marker={"phase": restore_protocol.RESTORE_PHASE_POST_COMMIT, "steps_completed": []},
        )


def test_restore_requires_previous_fernet_key_before_the_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    data_dir = tmp_path / "data"
    _patch_restore_phases(monkeypatch)
    (archive / "credentials_references.json").write_text(json.dumps({"connector_instances": []}), encoding="utf-8")
    manifest_path = archive / "backup-info.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["fernet_key_hash"] = backup_mod._fernet_key_hash("old-key")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    psql = MagicMock()
    monkeypatch.setattr(backup_mod, "_run_psql", psql)
    monkeypatch.setattr(backup_mod, "get_settings", lambda: type("S", (), {"fernet_key": _FERNET_KEY, "database_url": _APP_DB_URL})())

    options = _options(archive, data_dir)
    with pytest.raises(click.ClickException, match="--previous-fernet-key"):
        backup_mod._run_restore(options)

    psql.assert_not_called()
    assert not (data_dir / restore_protocol.RESTORE_MARKER_FILENAME).exists()


def test_cli_restore_still_reports_missing_previous_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    _patch_restore_phases(monkeypatch)
    (archive / "credentials_references.json").write_text(json.dumps({"connector_instances": []}), encoding="utf-8")
    manifest_path = archive / "backup-info.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["fernet_key_hash"] = backup_mod._fernet_key_hash("old-key")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with patch.object(backup_mod, "_run_psql") as psql:
        result = CliRunner().invoke(cli, ["restore", str(archive), "--yes"])
    assert result.exit_code != 0
    assert "--previous-fernet-key" in result.output
    psql.assert_not_called()
