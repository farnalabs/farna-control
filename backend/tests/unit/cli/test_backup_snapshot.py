"""FAR-2949: the whole backup archive must read one exported PostgreSQL snapshot.

``database.sql`` is a consistent pg_dump, but the three checkpoint JSON exports
run afterwards on their own connections. Without a shared exported snapshot a
concurrent writer between the dump and an export leaves the archive mixing two
moments, and restore then reloads checkpoint rows that never coexisted with the
dumped data. These tests pin the orchestration: the exporting transaction's
isolation level, the snapshot import on every export, close-on-success and
close-on-failure, and the fail-closed path when no snapshot can be exported.

The real-Postgres acceptance test (``tests/integration/
test_backup_snapshot_consistency.py``) proves the mixing is actually prevented;
these unit tests only prove the plumbing cannot silently lose the snapshot.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Self

import pytest
from click.testing import CliRunner

from farna.cli import backup as backup_mod

_SNAPSHOT_ID = "00000003-0000001B-1"


class _Result:
    def __init__(self, row: tuple[Any, ...] | None = None) -> None:
        self._row = row

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row

    def __iter__(self) -> Any:
        return iter(())


class _RecordingCursor:
    def __init__(self, owner: _RecordingConn) -> None:
        self._owner = owner

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def execute(self, statement: str, _params: Any = None) -> _Result:
        self._owner.statements.append(("cursor", statement))
        return _Result()

    def __iter__(self) -> Any:
        return iter(self._owner.rows)


class _RecordingConn:
    """A psycopg-shaped recorder: enough to assert the SQL sequence and cleanup."""

    def __init__(
        self,
        *,
        snapshot_id: str | None = _SNAPSHOT_ID,
        rows: list[dict[str, Any]] | None = None,
        fail_on: str | None = None,
    ) -> None:
        self.autocommit = False
        self.statements: list[tuple[str, str]] = []
        self.closed = False
        self.rolled_back = False
        self.rows = rows or []
        self._snapshot_id = snapshot_id
        self._fail_on = fail_on

    def execute(self, statement: str, _params: Any = None) -> _Result:
        self.statements.append(("conn", statement))
        if self._fail_on is not None and self._fail_on in statement:
            raise RuntimeError("permission denied for function pg_export_snapshot")
        if statement == "ROLLBACK":
            self.rolled_back = True
        if "pg_export_snapshot" in statement:
            return _Result((self._snapshot_id,))
        return _Result()

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


def _install_connection(monkeypatch: pytest.MonkeyPatch, conn: _RecordingConn) -> None:
    def _fake_connect(_url: str, **kwargs: Any) -> _RecordingConn:
        conn.autocommit = bool(kwargs.get("autocommit", conn.autocommit))
        return conn

    monkeypatch.setattr(backup_mod, "_connect", _fake_connect)


class TestExportSnapshotTransaction:
    def test_opens_repeatable_read_read_only_and_exports_a_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn()
        _install_connection(monkeypatch, conn)

        with backup_mod._export_snapshot_txn("postgresql://db/x") as snapshot_id:
            assert snapshot_id == _SNAPSHOT_ID
            assert conn.closed is False, "the exporting transaction must stay open for the whole archive build"

        assert conn.autocommit is True
        assert conn.statements[0] == ("conn", "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert conn.statements[1] == ("conn", "SELECT pg_export_snapshot()")
        assert conn.rolled_back is True
        assert conn.closed is True

    def test_a_missing_snapshot_id_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn(snapshot_id=None)
        _install_connection(monkeypatch, conn)

        with pytest.raises(RuntimeError, match="consistent backup"), backup_mod._export_snapshot_txn("postgresql://db/x"):
            pytest.fail("the context must not yield without a snapshot id")

        assert conn.closed is True

    def test_a_permission_failure_fails_closed_and_closes_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn(fail_on="pg_export_snapshot")
        _install_connection(monkeypatch, conn)

        with pytest.raises(RuntimeError, match="Could not export a PostgreSQL snapshot"), backup_mod._export_snapshot_txn("postgresql://db/x"):
            pytest.fail("the context must not yield when pg_export_snapshot() is refused")

        assert conn.rolled_back is True
        assert conn.closed is True, "a failed export must not leave an idle-in-transaction session"

    def test_a_failure_while_the_archive_is_built_still_rolls_back_and_closes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn()
        _install_connection(monkeypatch, conn)

        with pytest.raises(RuntimeError, match="archive writer blew up"), backup_mod._export_snapshot_txn("postgresql://db/x"):
            raise RuntimeError("archive writer blew up")

        assert conn.rolled_back is True
        assert conn.closed is True


class TestEveryExportImportsTheSnapshot:
    @pytest.mark.parametrize(
        "export_fn",
        [
            backup_mod._export_checkpoint_blobs_sync,
            backup_mod._export_checkpoints_sync,
            backup_mod._export_checkpoint_writes_sync,
            backup_mod._export_credentials_references_sync,
        ],
    )
    def test_export_sets_the_snapshot_before_its_first_query(self, monkeypatch: pytest.MonkeyPatch, export_fn: Any) -> None:
        conn = _RecordingConn()
        _install_connection(monkeypatch, conn)

        export_fn("postgresql://db/x", snapshot_id=_SNAPSHOT_ID)

        assert conn.statements[0] == ("conn", "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert conn.statements[1] == ("conn", f"SET TRANSACTION SNAPSHOT '{_SNAPSHOT_ID}'")
        assert conn.rolled_back is True
        assert conn.closed is True

    def test_export_without_a_snapshot_keeps_the_legacy_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn()
        _install_connection(monkeypatch, conn)

        backup_mod._export_checkpoints_sync("postgresql://db/x")

        preamble = [statement for scope, statement in conn.statements if scope == "conn"]
        assert preamble == [], "no transaction preamble when no snapshot is supplied"
        assert conn.closed is False, "the legacy `with _connect(...)` path owns the close"

    def test_an_unexpected_snapshot_id_is_refused_before_sql(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _RecordingConn()
        _install_connection(monkeypatch, conn)

        with pytest.raises(RuntimeError, match="unexpected pg_export_snapshot id"):
            backup_mod._export_checkpoints_sync("postgresql://db/x", snapshot_id="x'; DROP TABLE checkpoints; --")

        assert conn.closed is True


class TestDumpThreadsTheSnapshot:
    def test_run_pg_dump_passes_the_snapshot_to_the_shared_pipeline(self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.db import plain_dump

        captured: dict[str, Any] = {}
        monkeypatch.setattr(backup_mod, "_assert_pg_dump_supports_server", lambda _url: "/usr/bin/pg_dump")

        def _dump(_url: str, _output: Any, **kwargs: Any) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(plain_dump, "dump_plain_sql", _dump)
        backup_mod._run_pg_dump("postgresql://db/x", tmp_path / "database.sql", snapshot_id=_SNAPSHOT_ID)

        assert captured["snapshot_id"] == _SNAPSHOT_ID

    def test_run_pg_dump_defaults_to_no_snapshot(self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.db import plain_dump

        captured: dict[str, Any] = {}
        monkeypatch.setattr(backup_mod, "_assert_pg_dump_supports_server", lambda _url: "/usr/bin/pg_dump")

        def _dump(_url: str, _output: Any, **kwargs: Any) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(plain_dump, "dump_plain_sql", _dump)
        backup_mod._run_pg_dump("postgresql://db/x", tmp_path / "database.sql")

        assert captured["snapshot_id"] is None


class TestBackupThreadsOneSnapshotThroughTheWholeArchive:
    def test_the_dump_and_every_export_receive_the_same_snapshot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {"exports": {}}

        @contextlib.contextmanager
        def _fake_txn(_url: str) -> Any:
            yield _SNAPSHOT_ID

        def _dump(_url: str, output: Path, **_kwargs: Any) -> None:
            seen["dump_snapshot"] = _kwargs.get("snapshot_id")
            output.write_bytes(b"-- SQL dump\n-- PostgreSQL database dump complete\n")

        def _export(name: str, rows: Any) -> Any:
            def _inner(_url: str, snapshot_id: str | None = None) -> Any:
                seen["exports"][name] = snapshot_id
                return rows

            return _inner

        monkeypatch.setattr(backup_mod, "_export_snapshot_txn", _fake_txn)
        monkeypatch.setattr(backup_mod, "_resolve_url", lambda *_a, **_k: "postgresql://db/x")
        monkeypatch.setattr(backup_mod, "_resolve_fernet_key", lambda *_a, **_k: "a" * 32)
        monkeypatch.setattr(backup_mod, "_get_db_version", lambda *_a, **_k: "PostgreSQL 16")
        monkeypatch.setattr(backup_mod, "_get_schema_versions", lambda: ["rev1"])
        monkeypatch.setattr(backup_mod, "_print_size", lambda *_a, **_k: None)
        monkeypatch.setattr(backup_mod, "_lock_artifact_mode", lambda *_a, **_k: None)
        monkeypatch.setattr(backup_mod, "_run_pg_dump", _dump)
        monkeypatch.setattr(backup_mod, "_export_checkpoint_blobs_sync", _export("blobs", []))
        monkeypatch.setattr(backup_mod, "_export_checkpoints_sync", _export("checkpoints", []))
        monkeypatch.setattr(backup_mod, "_export_checkpoint_writes_sync", _export("writes", []))
        monkeypatch.setattr(backup_mod, "_export_credentials_references_sync", _export("credentials", {}))

        result = CliRunner().invoke(backup_mod.cli, ["backup", "--output-dir", str(tmp_path / "archive")])

        assert result.exit_code == 0, result.output
        assert seen["dump_snapshot"] == _SNAPSHOT_ID
        assert seen["exports"] == {
            "blobs": _SNAPSHOT_ID,
            "checkpoints": _SNAPSHOT_ID,
            "writes": _SNAPSHOT_ID,
            "credentials": _SNAPSHOT_ID,
        }
