"""Resumable restore protocol (D4) at the CLI/resume seam — DB mocked.

The marker state machine is covered in ``tests/unit/launcher/test_restore_protocol.py``;
the crash-between-every-step matrix against a REAL PostgreSQL lives in
``tests/integration/test_restore_resume_protocol.py``. These tests pin the CLI
wiring (marker written BEFORE the replay commit, completed after) and the
resume entry point the launcher start calls, including every fail-closed exit.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Self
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
    monkeypatch.setattr(restore_protocol, "restored_database_revision", lambda _url: "rev1")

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
    assert marker["admin_url"] is None
    pin = restore_protocol.load_schema_pin(data_dir)
    assert pin is not None
    assert pin["pinned_revision"] == "rev1"


def test_run_restore_without_a_data_dir_writes_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    _patch_restore_phases(monkeypatch)
    monkeypatch.setattr(backup_mod, "_run_psql", lambda *_a, **_k: None)

    assert (
        backup_mod._begin_restore_protocol(
            _options(archive, None),
            {"fernet_key_hash": backup_mod._fernet_key_hash(_FERNET_KEY)},
            raw_url="postgresql://owner@localhost/db",
            admin_url="postgresql://owner@localhost/db",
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
        admin_url="postgresql://owner@localhost/db",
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
    monkeypatch.setattr(backup_mod, "_restore_commit_recorded", lambda *_a, **_k: True)
    monkeypatch.setattr(backup_mod, "_restore_checkpoint_json_exports", lambda *_a, **_k: order.append("checkpoint_reinsertion"))
    monkeypatch.setattr(backup_mod, "_re_encrypt_credentials_sync", lambda *_a, **_k: (order.append("credential_reencryption"), {"connector_instances": 1})[1])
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
        admin_url="postgresql://owner@localhost/db",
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
        admin_url="postgresql://owner@localhost/db",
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
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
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
            admin_url="postgresql://owner@x",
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


class _FakeCursor:
    def __init__(self, fetched: list[object]) -> None:
        self.fetched = list(fetched)
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.executed.append((sql, params))

    def fetchone(self) -> object:
        return self.fetched.pop(0) if self.fetched else None


class _FakeConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def commit(self) -> None:
        return None


def _fake_connect(monkeypatch: pytest.MonkeyPatch, cursor: _FakeCursor) -> None:
    monkeypatch.setattr(backup_mod, "_connect", lambda *_a, **_k: _FakeConn(cursor))


def test_run_psql_with_marker_id_appends_the_commit_sentinel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(backup_mod.shutil, "which", lambda _name: "psql")
    seen: list[list[str]] = []
    monkeypatch.setattr(backup_mod.subprocess, "run", lambda cmd, **_k: (seen.append(list(cmd)), type("R", (), {"returncode": 0, "stderr": b""})())[1])
    dump = tmp_path / "dump.sql"
    dump.write_bytes(_DUMP)

    backup_mod._run_psql("postgresql://user:pw@localhost/db", dump, commit_marker_id="e" * 32)

    cmd = seen[0]
    assert cmd.count("-c") == 2
    reset_index = cmd.index("-c")
    dump_index = cmd.index("-f")
    sentinel_sql = cmd[cmd.index("-c", reset_index + 1) + 1]
    assert reset_index < dump_index < cmd.index("-c", reset_index + 1)
    assert restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE in sentinel_sql
    assert "'" + "e" * 32 + "'" in sentinel_sql
    with pytest.raises(restore_protocol.RestoreProtocolError, match="invalid restore marker id"):
        backup_mod._run_psql("postgresql://user:pw@localhost/db", dump, commit_marker_id="bad")


def test_restore_commit_recorded_checks_the_sentinel_table_and_row(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _FakeCursor([(False,)])
    _fake_connect(monkeypatch, cursor)
    assert backup_mod._restore_commit_recorded("postgresql://x", _MARKER_ID) is False

    cursor = _FakeCursor([(True,), None])
    _fake_connect(monkeypatch, cursor)
    assert backup_mod._restore_commit_recorded("postgresql://x", _MARKER_ID) is False

    cursor = _FakeCursor([(True,), (1,)])
    _fake_connect(monkeypatch, cursor)
    assert backup_mod._restore_commit_recorded("postgresql://x", _MARKER_ID) is True
    assert "SELECT 1 FROM" in cursor.executed[1][0]
    assert cursor.executed[1][1] == (_MARKER_ID,)

    with pytest.raises(restore_protocol.RestoreProtocolError, match="invalid restore marker id"):
        backup_mod._restore_commit_recorded("postgresql://x", "nope")


def test_restore_commit_recorded_requires_psycopg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_mod, "psycopg", None)
    with pytest.raises(RuntimeError, match="psycopg library is not available"):
        backup_mod._restore_commit_recorded("postgresql://x", _MARKER_ID)


def test_drop_restore_commit_sentinel_is_idempotent_and_psycopg_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _FakeCursor([])
    _fake_connect(monkeypatch, cursor)
    backup_mod._drop_restore_commit_sentinel("postgresql://x")
    assert "DROP TABLE IF EXISTS" in cursor.executed[0][0]
    assert restore_protocol.RESTORE_COMMIT_SENTINEL_TABLE in cursor.executed[0][0]

    monkeypatch.setattr(backup_mod, "psycopg", None)
    backup_mod._drop_restore_commit_sentinel("postgresql://x")  # no-op, no raise


def test_ensure_restore_posture_drops_the_sentinel_before_bootstrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    drops: list[str] = []
    monkeypatch.setattr(backup_mod, "_drop_restore_commit_sentinel", lambda url: drops.append(url))
    import farna.db.bootstrap_role as bootstrap_role

    bootstrap = AsyncMock()
    monkeypatch.setattr(bootstrap_role, "bootstrap_roles", bootstrap)

    backup_mod._ensure_restore_posture("postgresql://owner@localhost/db", "postgresql://app@localhost/db")

    assert drops == ["postgresql://owner@localhost/db"]
    bootstrap.assert_awaited_once()


def test_ensure_restore_posture_drops_sentinel_from_the_raw_restore_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    drops: list[str] = []
    monkeypatch.setattr(backup_mod, "_drop_restore_commit_sentinel", lambda url: drops.append(url))
    import farna.db.bootstrap_role as bootstrap_role

    bootstrap = AsyncMock()
    monkeypatch.setattr(bootstrap_role, "bootstrap_roles", bootstrap)

    backup_mod._ensure_restore_posture(
        "postgresql://owner@localhost/db",
        "postgresql://app@localhost/db",
        restore_url="postgresql://restore@localhost/db",
    )

    assert drops == ["postgresql://restore@localhost/db"]
    bootstrap.assert_awaited_once_with("postgresql://owner@localhost/db", "postgresql://app@localhost/db")


def test_ensure_restore_posture_maps_sentinel_drop_failure_to_restore_posture_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    import farna.db.bootstrap_role as bootstrap_role

    bootstrap = AsyncMock()
    monkeypatch.setattr(bootstrap_role, "bootstrap_roles", bootstrap)
    monkeypatch.setattr(
        backup_mod,
        "_drop_restore_commit_sentinel",
        lambda _url: (_ for _ in ()).throw(RuntimeError("drop failed")),
    )

    with pytest.raises(backup_mod.RestorePostureError, match="RuntimeError: drop failed"):
        backup_mod._ensure_restore_posture("postgresql://owner@localhost/db", "postgresql://app@localhost/db")

    bootstrap.assert_not_awaited()


def test_protocol_marker_write_failures_surface_as_click_exceptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    data_dir = tmp_path / "data"
    options = _options(archive, data_dir)
    monkeypatch.setattr(
        restore_protocol,
        "begin_restore",
        lambda *_a, **_k: (_ for _ in ()).throw(restore_protocol.RestoreProtocolError("bad marker")),
    )
    with pytest.raises(click.ClickException, match="bad marker"):
        backup_mod._begin_restore_protocol(
            options,
            {"fernet_key_hash": backup_mod._fernet_key_hash(_FERNET_KEY)},
            raw_url="postgresql://x",
            admin_url="postgresql://owner@x",
            app_url="postgresql://y",
            keys=backup_mod._RestoreKeys(fernet_key=_FERNET_KEY),
        )

    monkeypatch.setattr(
        restore_protocol,
        "mark_replay_committed",
        lambda *_a, **_k: (_ for _ in ()).throw(restore_protocol.RestoreProtocolError("no commit")),
    )
    with pytest.raises(click.ClickException, match="no commit"):
        backup_mod._mark_restore_committed(data_dir)

    monkeypatch.setattr(
        restore_protocol,
        "mark_post_commit_step_completed",
        lambda *_a, **_k: (_ for _ in ()).throw(restore_protocol.RestoreProtocolError("out of order")),
    )
    with pytest.raises(click.ClickException, match="out of order"):
        backup_mod._mark_restore_step(data_dir, "posture_rerun")


def test_resume_reencryption_refuses_when_previous_key_was_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resume_env(tmp_path, monkeypatch, archive_key="archive-key")
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    restore_protocol.mark_replay_committed(data_dir)
    with pytest.raises(click.ClickException, match="previous FERNET_KEY was not recorded"):
        backup_mod.complete_pending_restore(data_dir)


def test_complete_pending_restore_uses_the_bundled_window_and_adoption_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    order = _resume_env(tmp_path, monkeypatch, archive_key=_FERNET_KEY)
    data_dir = _pending_marker(tmp_path, completed=list(restore_protocol.POST_COMMIT_STEPS[:3]), previous_key=None)
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: True)

    @contextlib.contextmanager
    def _window(_data_dir: Path, _raw_url: str, *, bin_dir: Path | None = None) -> Any:
        order.append("window")
        yield

    monkeypatch.setattr(backup_mod, "_bundled_cluster_for_restore", _window)

    assert backup_mod.complete_pending_restore(data_dir) is True
    assert order == ["data_dir_adoption"], "only the pending adoption step runs; no DB window is needed"

    # Adoption pending AND database steps pending -> the bundled window opens.
    order.clear()
    data_dir2 = tmp_path / "second"
    restore_protocol.begin_restore(
        data_dir2,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    restore_protocol.mark_replay_committed(data_dir2)
    assert backup_mod.complete_pending_restore(data_dir2) is True
    assert order[0] == "window"


def test_re_encrypt_sync_skips_a_row_absent_from_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _FakeCursor([None])
    _fake_connect(monkeypatch, cursor)
    creds = {"connector_instances": [{"id": "30000000-0000-0000-0000-000000000003", "credentials_ciphertext": "cafe"}]}

    counts = backup_mod._re_encrypt_credentials_sync(
        "postgresql://x",
        creds,
        "ZmDfcTF7_60GrrY167zsiPd67pEvs0ouEkuFwJtqE1g=",
        "ZmDfcTF7_60GrrY167zsiPd67pEvs0ouEkuFwJtqE1g=",
    )

    assert counts == {"connector_instances": 0}
    assert len(cursor.executed) == 1, "only the SELECT runs for a missing row"


def test_adopt_launcher_files_echoes_the_adopted_names(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "state.json").write_text("{}", encoding="utf-8")
    (archive / "secrets.json").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    adopted = backup_mod._adopt_launcher_files(archive, data_dir, {})

    assert adopted == ["state.json", "secrets.json"]
    assert "Adopted launcher artefacts into" in capsys.readouterr().out


def test_complete_pending_restore_wraps_a_commit_marker_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resume_env(tmp_path, monkeypatch, archive_key=_FERNET_KEY)
    data_dir = _pending_marker(tmp_path, completed=[], previous_key=None)
    monkeypatch.setattr(
        restore_protocol,
        "mark_replay_committed",
        lambda *_a, **_k: (_ for _ in ()).throw(restore_protocol.RestoreProtocolError("cannot commit marker")),
    )

    # A replaying marker whose replay committed (sentinel recorded) tries to
    # move to post_commit first; a marker-write failure surfaces as ClickException.
    restore_protocol.discard_restore_marker(data_dir)
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    with pytest.raises(click.ClickException, match="cannot commit marker"):
        backup_mod.complete_pending_restore(data_dir)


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


def test_begin_restore_protocol_records_the_admin_url_for_resume(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    data_dir = tmp_path / "data"

    backup_mod._begin_restore_protocol(
        _options(archive, data_dir),
        {"fernet_key_hash": backup_mod._fernet_key_hash(_FERNET_KEY)},
        raw_url="postgresql://restore@localhost/db",
        admin_url="postgresql://admin@localhost/db",
        app_url="postgresql://app@localhost/db",
        keys=backup_mod._RestoreKeys(fernet_key=_FERNET_KEY),
    )

    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["db_url"] == "postgresql://restore@localhost/db"
    assert marker["admin_url"] == "postgresql://admin@localhost/db"


def test_resume_posture_uses_the_recorded_admin_url_and_raw_restore_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    monkeypatch.setattr(backup_mod, "_ensure_restore_posture", lambda *args, **kwargs: calls.append((args, kwargs)))

    backup_mod._run_restore_protocol_step(
        "posture_rerun",
        data_dir=tmp_path,
        backup_dir=tmp_path,
        manifest={},
        raw_url="postgresql://restore@localhost/db",
        admin_url="postgresql://admin@localhost/db",
        app_url="postgresql://app@localhost/db",
        marker={"phase": restore_protocol.RESTORE_PHASE_POST_COMMIT, "steps_completed": []},
    )

    assert calls == [(("postgresql://admin@localhost/db", "postgresql://app@localhost/db"), {"restore_url": "postgresql://restore@localhost/db"})]


def test_collation_refusal_leaves_the_credential_step_pending_on_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive(tmp_path)
    data_dir = tmp_path / "data"
    _patch_restore_phases(monkeypatch)
    monkeypatch.setattr(backup_mod, "_run_psql", lambda *_a, **_k: None)
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: False)
    monkeypatch.setattr(backup_mod, "_resolve_fernet_key", lambda _d: _FERNET_KEY)
    monkeypatch.setattr(restore_protocol, "restored_database_revision", lambda _url: "rev1")

    def _refuse(_url: str) -> None:
        raise click.ClickException("COLLATION VERSION INCOMPATIBLE on collation 'C'")

    monkeypatch.setattr(backup_mod, "_check_collation_versions_sync", _refuse)

    with pytest.raises(click.ClickException, match="COLLATION VERSION INCOMPATIBLE"):
        backup_mod._run_restore(_options(archive, data_dir))
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["steps_completed"] == ["checkpoint_reinsertion"]

    with pytest.raises(click.ClickException, match="COLLATION VERSION INCOMPATIBLE"):
        backup_mod.complete_pending_restore(data_dir)
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["steps_completed"] == ["checkpoint_reinsertion"]
    assert "credential_reencryption" in restore_protocol.pending_steps(marker)


def test_complete_pending_restore_opens_bundled_window_before_sentinel_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    order = _resume_env(tmp_path, monkeypatch, archive_key=_FERNET_KEY)
    archive = tmp_path / "archive"
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=archive,
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://admin:pw@127.0.0.1:5432/farna_control",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: True)

    @contextlib.contextmanager
    def _window(_data_dir: Path, _raw_url: str, *, bin_dir: Path | None = None) -> Any:
        order.append("window")
        yield

    monkeypatch.setattr(backup_mod, "_bundled_cluster_for_restore", _window)
    monkeypatch.setattr(backup_mod, "_restore_commit_recorded", lambda *_a, **_k: order.append("sentinel") or True)

    assert backup_mod.complete_pending_restore(data_dir) is True
    assert order[0] == "window"
    assert order[1] == "sentinel"


# ── Adopted config.env FERNET_KEY vs the restore marker's target key ─────────

_ADOPTED_KEY = base64.urlsafe_b64encode(b"b" * 32).decode("ascii")


def _archive_with_config_env(tmp_path: Path, fernet_key: str) -> Path:
    archive = _archive(tmp_path)
    (archive / "config.env").write_text(f"FERNET_KEY={fernet_key}\n", encoding="utf-8")
    return archive


def _resume_archive_with_config_env(tmp_path: Path, fernet_key: str) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "backup-info.json").write_text(json.dumps({"schema_versions": [], "file_checksums": {}}), encoding="utf-8")
    (archive / "config.env").write_text(f"FERNET_KEY={fernet_key}\n", encoding="utf-8")
    return archive


def _pending_adoption_marker(tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    restore_protocol.begin_restore(
        data_dir,
        backup_dir=tmp_path / "archive",
        marker_id=_MARKER_ID,
        previous_fernet_key=None,
        db_url="postgresql://owner:pw@127.0.0.1:5432/farna_control",
        admin_url="postgresql://owner@localhost/db",
        app_url="postgresql://app:pw@127.0.0.1:5432/farna_control",
        reencryption_required=False,
        target_fernet_key_hash=backup_mod._fernet_key_hash(_FERNET_KEY),
    )
    restore_protocol.mark_replay_committed(data_dir)
    for step in restore_protocol.POST_COMMIT_STEPS[:-1]:
        restore_protocol.mark_post_commit_step_completed(data_dir, step)
    return data_dir


def _settings_must_not_construct() -> Any:
    raise AssertionError("the post-adoption key check must read the adopted config.env, not Settings")


def test_restore_refuses_to_complete_when_the_adopted_config_env_key_differs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive_with_config_env(tmp_path, _ADOPTED_KEY)
    data_dir = tmp_path / "data"
    _patch_restore_phases(monkeypatch)
    monkeypatch.setattr(backup_mod, "_run_psql", lambda *_a, **_k: None)
    monkeypatch.setattr(restore_protocol, "restored_database_revision", lambda _url: "rev1")

    with pytest.raises(click.ClickException) as excinfo:
        backup_mod._run_restore(_options(archive, data_dir))

    message = str(excinfo.value)
    assert "adopted launcher config.env" in message
    assert "data_dir_adoption" in message
    assert _FERNET_KEY not in message
    assert _ADOPTED_KEY not in message
    assert backup_mod._fernet_key_hash(_FERNET_KEY) not in message
    assert backup_mod._fernet_key_hash(_ADOPTED_KEY) not in message
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_ADOPTED_KEY}\n"
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS[:-1])
    assert marker["completed_at"] is None
    status_json = json.dumps(restore_protocol.restore_status(data_dir))
    assert _FERNET_KEY not in status_json
    assert _ADOPTED_KEY not in status_json
    assert backup_mod._fernet_key_hash(_FERNET_KEY) not in status_json
    assert backup_mod._fernet_key_hash(_ADOPTED_KEY) not in status_json


def test_restore_completes_when_the_adopted_config_env_key_matches_the_marker_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _archive_with_config_env(tmp_path, _FERNET_KEY)
    data_dir = tmp_path / "data"
    _patch_restore_phases(monkeypatch)
    monkeypatch.setattr(backup_mod, "_run_psql", lambda *_a, **_k: None)
    monkeypatch.setattr(restore_protocol, "restored_database_revision", lambda _url: "rev1")

    backup_mod._run_restore(_options(archive, data_dir))

    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    assert marker["completed_at"] is not None
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_FERNET_KEY}\n"


def test_resume_refuses_to_complete_when_the_adopted_config_env_key_differs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resume_archive_with_config_env(tmp_path, _ADOPTED_KEY)
    data_dir = _pending_adoption_marker(tmp_path)
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: False)
    monkeypatch.setattr(backup_mod, "_ensure_restore_posture", lambda *_a, **_k: None)
    monkeypatch.setattr(backup_mod, "get_settings", _settings_must_not_construct)

    with pytest.raises(click.ClickException, match=r"adopted launcher config\.env"):
        backup_mod.complete_pending_restore(data_dir)

    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS[:-1])
    assert restore_protocol.pending_steps(marker) == ("data_dir_adoption",)
    assert restore_protocol.restore_is_pending(data_dir) is True
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_ADOPTED_KEY}\n"
    with pytest.raises(click.ClickException, match=r"adopted launcher config\.env"):
        backup_mod.complete_pending_restore(data_dir)


def test_resume_completes_when_the_adopted_config_env_key_matches_the_marker_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _resume_archive_with_config_env(tmp_path, _FERNET_KEY)
    data_dir = _pending_adoption_marker(tmp_path)
    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: False)
    monkeypatch.setattr(backup_mod, "get_settings", _settings_must_not_construct)

    assert backup_mod.complete_pending_restore(data_dir) is True

    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    assert marker["completed_at"] is not None
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_FERNET_KEY}\n"


def test_verify_adopted_key_skips_without_a_marker_id_and_refuses_a_missing_or_corrupt_marker(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backup_mod._verify_adopted_key_matches_marker(None, _MARKER_ID)
    backup_mod._verify_adopted_key_matches_marker(data_dir, None)
    with pytest.raises(click.ClickException, match=r"restore marker .* is missing"):
        backup_mod._verify_adopted_key_matches_marker(data_dir, _MARKER_ID)
    (data_dir / restore_protocol.RESTORE_MARKER_FILENAME).write_text("{not-json", encoding="utf-8")
    with pytest.raises(click.ClickException):
        backup_mod._verify_adopted_key_matches_marker(data_dir, _MARKER_ID)
