"""FAR-3455: the D4 restore protocol, crash-between-every-step matrix, real PostgreSQL.

The restore protocol is a sequence of idempotent post-commit steps recorded in a
data-dir marker (``farna.launcher.restore``). A crash between any two steps must
leave the marker pending, and the NEXT START (``farna.cli.backup
.complete_pending_restore``) must complete the remaining steps and land the
database and data dir in the same state a clean restore would.

What is REAL here
=================

* a real PostgreSQL 16 server (``postgres:16-alpine``) in Docker, reached over
  psycopg/asyncpg;
* the real ``_run_restore`` CLI body: manifest validation, marker writes before
  and after the replay commit, the checkpoint JSON re-insertion, the credential
  re-encryption (real Fernet keys, a changed FERNET_KEY), the promoted
  ``bootstrap_roles`` posture ceremony and the launcher-artefact adoption;
* the real ``complete_pending_restore`` next-start entry point, with the step
  functions unpatched;
* the replay commit's commit sentinel: the replay itself is a single ``psql
  -1`` transaction, which needs a ``psql`` client this runner does not ship, so
  the replay is simulated by committing the SENTINEL SQL the real psql command
  would run (inside one transaction) — detection, marker recovery and every
  post-commit step then run for real.

What is SIMULATED (and why)
===========================

* ``_run_psql``: executes the commit sentinel in a real transaction instead of
  shelling out to a missing psql binary (the SQL text is the production
  function's output);
* the launcher stop/lock/window seams (``_stop_launcher_writers``,
  ``_acquire_data_lock``, ``_bundled_cluster_for_restore``): no native launcher
  or bundled postgres exists in a test checkout; a no-op context keeps the
  restore point at the shared Docker server;
* the pre-restore safety dump (``--no-safety-dump``): it needs pg_dump on the
  host, and is not part of the post-commit protocol.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import socket
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import click
import psycopg
import pytest
from cryptography.fernet import Fernet
from testcontainers.community.postgres import PostgresContainer

from farna.cli import backup as backup_mod
from farna.launcher import restore as restore_protocol
from farna.launcher import secrets_file as secrets_file_module
from farna.launcher.state import LauncherState, save_state

pytestmark = pytest.mark.integration

_OWNER_ROLE = "farna_control"
_OWNER_PASSWORD = "ownerpw"
_APP_ROLE = "farna_control_app"
_APP_PASSWORD = "apppw"
_DB_NAME = "farna_control"
_OLD_KEY = base64.urlsafe_b64encode(b"o" * 32).decode("ascii")
_NEW_KEY = base64.urlsafe_b64encode(b"n" * 32).decode("ascii")
_ARCHIVE_KEY = base64.urlsafe_b64encode(b"x" * 32).decode("ascii")
_DUMP = b"-- SQL dump\n-- PostgreSQL database dump complete\n"
_RESTORED_REVISION = "0394_restored_revision"
_ARCHIVE_CHECKPOINTS = [
    {
        "organisation_id": None,
        "thread_id": "far-3455-thread",
        "checkpoint_ns": "",
        "checkpoint_id": "cp-restored",
        "parent_checkpoint_id": None,
        "type": "json",
        "checkpoint": {"v": 1},
        "metadata": {"source": "far-3455"},
    }
]
_ARCHIVE_BLOBS = [
    {
        "organisation_id": None,
        "thread_id": "far-3455-thread",
        "checkpoint_ns": "",
        "channel": "channel",
        "version": "1",
        "type": "msgpack",
        "blob": "beef",
    }
]
_ARCHIVE_WRITES = [
    {
        "organisation_id": None,
        "thread_id": "far-3455-thread",
        "checkpoint_ns": "",
        "checkpoint_id": "cp-restored",
        "task_id": "task-1",
        "idx": 1,
        "channel": "channel",
        "type": "msgpack",
        "blob": "cafe",
    }
]
_CREDENTIAL_ROWS = {
    "connector_instances": {
        "id": "10000000-0000-0000-0000-000000000001",
        "organisation_id": None,
        "name": "connector-one",
        "plaintext": b"connector-secret",
    },
    "model_backends": {
        "id": "20000000-0000-0000-0000-000000000002",
        "organisation_id": None,
        "name": "backend-one",
        "plaintext": b"backend-secret",
    },
}


def _free_host_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


class _InjectedCrashError(RuntimeError):
    """A simulated crash after one protocol step completed."""


def _pg_url(host: str, port: int, role: str = _OWNER_ROLE, password: str = _OWNER_PASSWORD, *, scheme: str = "postgresql") -> str:
    return f"{scheme}://{role}:{password}@{host}:{port}/{_DB_NAME}"


@pytest.fixture(scope="module")
def pg_server() -> Iterator[tuple[str, int]]:
    port = _free_host_port()
    container = PostgresContainer(
        "postgres:16-alpine",
        username=_OWNER_ROLE,
        password=_OWNER_PASSWORD,
        dbname=_DB_NAME,
    ).with_bind_ports(5432, port)
    container.start()
    try:
        host = container.get_container_host_ip()
        yield host, port
    finally:
        container.stop()


def _reset_database(host: str, port: int) -> None:
    """Empty the shared server: fresh public schema, no leftover sentinel table."""
    with psycopg.connect(_pg_url(host, port), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
        cur.execute("CREATE SCHEMA public AUTHORIZATION pg_database_owner")
        cur.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
        cur.execute("CREATE TABLE checkpoint_blobs (organisation_id uuid, thread_id text, checkpoint_ns text, channel text, version text, type text, blob bytea)")
        cur.execute("CREATE TABLE checkpoints (organisation_id uuid, thread_id text, checkpoint_ns text, checkpoint_id text, parent_checkpoint_id text, type text, checkpoint jsonb, metadata jsonb)")
        cur.execute("CREATE TABLE checkpoint_writes (organisation_id uuid, thread_id text, checkpoint_ns text, checkpoint_id text, task_id text, idx integer, channel text, type text, blob bytea)")
        cur.execute("CREATE TABLE connector_instances (id uuid PRIMARY KEY, organisation_id uuid, name text, credentials_ciphertext bytea)")
        cur.execute("CREATE TABLE model_backends (id uuid PRIMARY KEY, organisation_id uuid, name text, credentials_ciphertext bytea)")
        cur.execute("CREATE TABLE alembic_version (version_num varchar(255) PRIMARY KEY)")
        cur.execute("INSERT INTO alembic_version (version_num) VALUES (%s)", (_RESTORED_REVISION,))
        cur.execute("INSERT INTO checkpoints (thread_id, checkpoint_id) VALUES ('stale-thread', 'stale-checkpoint')")
    _seed_credentials(host, port)


def _seed_credentials(host: str, port: int) -> None:
    old_fernet = Fernet(_OLD_KEY.encode())
    with psycopg.connect(_pg_url(host, port)) as conn, conn.cursor() as cur:
        for table, row in _CREDENTIAL_ROWS.items():
            cur.execute(
                f"INSERT INTO {table} (id, organisation_id, name, credentials_ciphertext) VALUES (%s, %s, %s, %s)",  # noqa: S608 - fixed table names in this test
                (uuid.UUID(row["id"]), None, row["name"], old_fernet.encrypt(row["plaintext"])),
            )


def _build_data_dir(tmp_path: Path, host: str, port: int) -> tuple[Path, str]:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = secrets_file_module.load_or_create(data_dir / secrets_file_module.SECRETS_FILENAME)
    save_state(LauncherState(postgres_port=port, redis_port=16379, api_port=18000), data_dir / "state.json", secrets.state_hmac_key)
    (data_dir / "config.env").write_text(
        "\n".join(
            [
                f"DATABASE_ADMIN_URL={_pg_url(host, port, scheme='postgresql+asyncpg')}",
                f"DATABASE_URL={_pg_url(host, port, _APP_ROLE, _APP_PASSWORD, scheme='postgresql+asyncpg')}",
                f"FERNET_KEY={_NEW_KEY}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    state_mac = json.loads((data_dir / "state.json").read_text(encoding="utf-8"))["mac"]
    return data_dir, state_mac


def _build_archive(tmp_path: Path, data_dir: Path, state_mac: str) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "database.sql").write_bytes(_DUMP)
    exports = {
        "checkpoint_blobs.json": json.dumps(_ARCHIVE_BLOBS).encode("utf-8"),
        "checkpoints.json": json.dumps(_ARCHIVE_CHECKPOINTS).encode("utf-8"),
        "checkpoint_writes.json": json.dumps(_ARCHIVE_WRITES).encode("utf-8"),
    }
    old_fernet = Fernet(_OLD_KEY.encode())
    creds = {
        table: [
            {
                "id": row["id"],
                "organisation_id": None,
                "name": row["name"],
                "credentials_ciphertext": old_fernet.encrypt(row["plaintext"]).hex(),
            }
        ]
        for table, row in _CREDENTIAL_ROWS.items()
    }
    exports["credentials_references.json"] = json.dumps(creds).encode("utf-8")
    for name, payload in exports.items():
        (archive / name).write_bytes(payload)
    for name in ("state.json", "secrets.json"):
        (archive / name).write_bytes((data_dir / name).read_bytes())
    checksums = {"database.sql": hashlib.sha256(_DUMP).hexdigest(), "state.json": hashlib.sha256((archive / "state.json").read_bytes()).hexdigest(), "secrets.json": hashlib.sha256((archive / "secrets.json").read_bytes()).hexdigest()}
    checksums.update({name: hashlib.sha256(payload).hexdigest() for name, payload in exports.items()})
    manifest = {
        "timestamp": "2024-01-01T00:00:00+00:00",
        "manifest_version": backup_mod.MANIFEST_VERSION,
        "backup_type": "full",
        "db_version": "PostgreSQL 16.0",
        "schema_versions": backup_mod._get_schema_versions(),
        "fernet_key_hash": backup_mod._fernet_key_hash(_OLD_KEY),
        "file_checksums": checksums,
        "launcher_snapshot": {
            "state_json_included": True,
            "state_mac": state_mac,
            "secrets_file": {"included": True},
            "conf_profile": {"included": False},
            "tls_files": [],
        },
        "dump_complete": True,
    }
    (archive / "backup-info.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


def _options(archive: Path, data_dir: Path) -> backup_mod._RestoreOptions:
    return backup_mod._RestoreOptions(
        backup_dir=archive,
        db_url=None,
        app_db_url=None,
        yes=True,
        previous_fernet_key=_OLD_KEY,
        dry_run=False,
        data_dir=data_dir,
        replace_cluster=False,
        no_safety_dump=True,
    )


def _fake_psql(url: str, _input: Path, *, commit_marker_id: str | None = None) -> None:
    """Commit the replay's sentinel the way the real psql -1 transaction does."""
    if commit_marker_id is None:
        return
    if url.startswith("postgresql+asyncpg://"):
        url = "postgresql://" + url.split("://", 1)[1]
    with psycopg.connect(url) as conn:
        for statement in restore_protocol.restore_commit_sentinel_sql(commit_marker_id).split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.commit()


@pytest.fixture
def restore_env(tmp_path: Path, pg_server: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A freshly seeded DB, data dir and archive with the restore seams mocked."""
    host, port = pg_server
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    _reset_database(host, port)
    data_dir, state_mac = _build_data_dir(tmp_path, host, port)
    archive = _build_archive(tmp_path, data_dir, state_mac)
    monkeypatch.setattr(backup_mod, "_acquire_data_lock", lambda *_a, **_k: MagicMock())
    monkeypatch.setattr(backup_mod, "_bundled_cluster_for_restore", lambda *_a, **_k: contextlib.nullcontext())
    monkeypatch.setattr(backup_mod, "_run_psql", _fake_psql)
    return {"host": host, "port": port, "tmp_path": tmp_path, "data_dir": data_dir, "archive": archive}


def _crash_inject(monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    """Make the restore crash immediately after *point* has completed."""

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _InjectedCrashError(point)

    targets = {
        "after_replay_commit_before_post_steps": backup_mod._restore_checkpoint_json_exports,
        "after_checkpoint_reinsertion": backup_mod._re_encrypt_credentials_sync,
        "after_credential_reencryption": backup_mod._ensure_restore_posture,
        "after_posture_rerun": backup_mod._restore_data_dir,
    }
    target = targets[point]
    monkeypatch.setattr(backup_mod, target.__name__, _boom)


_EXPECTED_STEPS_AT_CRASH = {
    "after_replay_commit_before_post_steps": [],
    "after_checkpoint_reinsertion": ["checkpoint_reinsertion"],
    "after_credential_reencryption": ["checkpoint_reinsertion", "credential_reencryption"],
    "after_posture_rerun": ["checkpoint_reinsertion", "credential_reencryption", "posture_rerun"],
}


def _checkpoint_state(host: str, port: int) -> dict[str, Any]:
    with psycopg.connect(_pg_url(host, port)) as conn, conn.cursor() as cur:
        cur.execute("SELECT thread_id, checkpoint_id FROM checkpoints ORDER BY checkpoint_id")
        checkpoints = cur.fetchall()
        cur.execute("SELECT thread_id, channel FROM checkpoint_blobs ORDER BY channel")
        blobs = cur.fetchall()
        cur.execute("SELECT thread_id, checkpoint_id, task_id FROM checkpoint_writes ORDER BY task_id")
        writes = cur.fetchall()
    return {"checkpoints": checkpoints, "blobs": blobs, "writes": writes}


def _assert_restore_complete(env: dict[str, Any]) -> None:
    """Shared end-state assertion: the rest of the steps completed for real."""
    host, port = env["host"], env["port"]
    assert _checkpoint_state(host, port) == {
        "checkpoints": [("far-3455-thread", "cp-restored")],
        "blobs": [("far-3455-thread", "channel")],
        "writes": [("far-3455-thread", "cp-restored", "task-1")],
    }
    new_fernet = Fernet(_NEW_KEY.encode())
    with psycopg.connect(_pg_url(host, port)) as conn, conn.cursor() as cur:
        for table, row in _CREDENTIAL_ROWS.items():
            cur.execute(f"SELECT credentials_ciphertext FROM {table} WHERE id = %s", (uuid.UUID(row["id"]),))  # noqa: S608 - fixed table names in this test
            stored = cur.fetchone()
            assert stored is not None
            assert new_fernet.decrypt(bytes(stored[0])) == row["plaintext"]
        cur.execute("SELECT rolbypassrls FROM pg_roles WHERE rolname = %s", (_APP_ROLE,))
        posture = cur.fetchone()
        assert posture is not None
        assert posture[0] is False
        cur.execute("SELECT to_regclass('public._farna_restore_commit')")
        sentinel = cur.fetchone()
        assert sentinel is not None
        assert sentinel[0] is None, "the replay commit sentinel must be dropped on completion"
    for name in ("state.json", "secrets.json"):
        assert (env["data_dir"] / name).read_bytes() == (env["archive"] / name).read_bytes()
    marker = restore_protocol.load_restore_marker(env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    pin = restore_protocol.load_schema_pin(env["data_dir"])
    assert pin is not None
    assert pin["state"] == restore_protocol.SCHEMA_PIN_STATE_PINNED
    assert pin["pinned_revision"] == _RESTORED_REVISION
    assert pin["restore_marker_id"] == marker["marker_id"]


@pytest.mark.parametrize(
    "crash_point",
    [
        "after_replay_commit_before_post_steps",
        "after_checkpoint_reinsertion",
        "after_credential_reencryption",
        "after_posture_rerun",
    ],
)
def test_crash_between_every_post_commit_step_resumes_to_a_complete_restore(
    restore_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    crash_point: str,
) -> None:
    with monkeypatch.context() as crash:
        _crash_inject(crash, crash_point)
        with pytest.raises(click.ClickException, match=crash_point):
            backup_mod._run_restore(_options(restore_env["archive"], restore_env["data_dir"]))

    marker = restore_protocol.load_restore_marker(restore_env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert marker["steps_completed"] == _EXPECTED_STEPS_AT_CRASH[crash_point]

    assert backup_mod.complete_pending_restore(restore_env["data_dir"]) is True

    _assert_restore_complete(restore_env)
    assert backup_mod.complete_pending_restore(restore_env["data_dir"]) is False


def test_a_committed_replay_whose_marker_update_never_happened_is_recovered(
    restore_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one window a filesystem marker cannot close: commit done, marker stale."""
    with monkeypatch.context() as crash:
        crash.setattr(restore_protocol, "mark_replay_committed", lambda *_a, **_k: (_ for _ in ()).throw(_InjectedCrashError("marker")))
        with pytest.raises(click.ClickException, match="marker"):
            backup_mod._run_restore(_options(restore_env["archive"], restore_env["data_dir"]))

    marker = restore_protocol.load_restore_marker(restore_env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_REPLAYING

    assert backup_mod.complete_pending_restore(restore_env["data_dir"]) is True

    _assert_restore_complete(restore_env)


def test_a_replay_that_never_committed_is_discarded_and_leaves_the_database_unchanged(
    restore_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as crash:
        crash.setattr(backup_mod, "_run_psql", lambda *_a, **_k: (_ for _ in ()).throw(_InjectedCrashError("psql")))
        with pytest.raises(click.ClickException, match="psql"):
            backup_mod._run_restore(_options(restore_env["archive"], restore_env["data_dir"]))

    marker = restore_protocol.load_restore_marker(restore_env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_REPLAYING

    assert backup_mod.complete_pending_restore(restore_env["data_dir"]) is False
    assert not (restore_env["data_dir"] / restore_protocol.RESTORE_MARKER_FILENAME).exists()
    assert _checkpoint_state(restore_env["host"], restore_env["port"]) == {
        "checkpoints": [("stale-thread", "stale-checkpoint")],
        "blobs": [],
        "writes": [],
    }


def test_each_post_commit_step_rerun_twice_is_idempotent(restore_env: dict[str, Any]) -> None:
    """One idempotency proof per post-commit step against the real database."""
    host, port = restore_env["host"], restore_env["port"]
    raw_url = _pg_url(host, port)
    app_url = _pg_url(host, port, _APP_ROLE, _APP_PASSWORD, scheme="postgresql+asyncpg")
    archive, data_dir = restore_env["archive"], restore_env["data_dir"]
    manifest = json.loads((archive / "backup-info.json").read_text(encoding="utf-8"))

    # 1. checkpoint re-insertion.
    backup_mod._restore_checkpoint_json_exports(archive, raw_url)
    first = _checkpoint_state(host, port)
    backup_mod._restore_checkpoint_json_exports(archive, raw_url)
    assert _checkpoint_state(host, port) == first

    # 2. credential re-encryption.
    creds = json.loads((archive / "credentials_references.json").read_text(encoding="utf-8"))
    counts = backup_mod._re_encrypt_credentials_sync(raw_url, creds, _OLD_KEY, _NEW_KEY)
    assert counts == {"connector_instances": 1, "model_backends": 1}
    with psycopg.connect(raw_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, credentials_ciphertext FROM connector_instances")
        after_first = {row[0]: bytes(row[1]) for row in cur.fetchall()}
    again = backup_mod._re_encrypt_credentials_sync(raw_url, creds, _OLD_KEY, _NEW_KEY)
    assert again == {"connector_instances": 0, "model_backends": 0}
    with psycopg.connect(raw_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, credentials_ciphertext FROM connector_instances")
        after_second = {row[0]: bytes(row[1]) for row in cur.fetchall()}
    assert after_second == after_first

    # 3. posture re-run.
    backup_mod._ensure_restore_posture(raw_url, app_url)
    with psycopg.connect(raw_url) as conn, conn.cursor() as cur:
        cur.execute(_POSTURE_SNAPSHOT_SQL)
        posture_first = cur.fetchall()
    backup_mod._ensure_restore_posture(raw_url, app_url)
    with psycopg.connect(raw_url) as conn, conn.cursor() as cur:
        cur.execute(_POSTURE_SNAPSHOT_SQL)
        posture_second = cur.fetchall()
    assert posture_second == posture_first

    # 4. data-directory adoption.
    backup_mod._adopt_launcher_files(archive, data_dir, manifest)
    adopted_first = {name: (data_dir / name).read_bytes() for name in ("state.json", "secrets.json")}
    backup_mod._adopt_launcher_files(archive, data_dir, manifest)
    adopted_second = {name: (data_dir / name).read_bytes() for name in ("state.json", "secrets.json")}
    assert adopted_second == adopted_first


_POSTURE_SNAPSHOT_SQL = "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolbypassrls FROM pg_roles WHERE rolname LIKE 'farna_control%' ORDER BY rolname"


def test_bundled_window_is_opened_before_the_sentinel_resume_check(
    restore_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stopped bundled cluster must be up before the sentinel psycopg query."""
    env = restore_env
    with monkeypatch.context() as crash:
        crash.setattr(restore_protocol, "mark_replay_committed", lambda *_a, **_k: (_ for _ in ()).throw(_InjectedCrashError("marker")))
        with pytest.raises(click.ClickException, match="marker"):
            backup_mod._run_restore(_options(env["archive"], env["data_dir"]))

    marker = restore_protocol.load_restore_marker(env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_REPLAYING

    state = {"up": False}
    events: list[str] = []

    @contextlib.contextmanager
    def _window(_data_dir: Path, _raw_url: str, *, bin_dir: Path | None = None) -> Any:
        state["up"] = True
        events.append("window-open")
        try:
            yield
        finally:
            state["up"] = False
            events.append("window-close")

    real_sentinel = backup_mod._restore_commit_recorded

    def _checked_sentinel(url: str, marker_id: str) -> bool:
        assert state["up"], "the sentinel check ran against a stopped bundled cluster"
        events.append("sentinel")
        return real_sentinel(url, marker_id)

    monkeypatch.setattr(backup_mod, "_target_is_bundled_cluster", lambda *_a, **_k: True)
    monkeypatch.setattr(backup_mod, "_bundled_cluster_for_restore", _window)
    monkeypatch.setattr(backup_mod, "_restore_commit_recorded", _checked_sentinel)

    assert backup_mod.complete_pending_restore(env["data_dir"]) is True
    assert events[0] == "window-open"
    assert "sentinel" in events
    _assert_restore_complete(env)


def test_a_collation_refusal_keeps_the_credential_step_pending_on_resume(
    restore_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = restore_env

    def _refuse(_url: str) -> None:
        raise click.ClickException("COLLATION VERSION INCOMPATIBLE on collation 'C' (provider c)")

    monkeypatch.setattr(backup_mod, "_check_collation_versions_sync", _refuse)

    with pytest.raises(click.ClickException, match="COLLATION VERSION INCOMPATIBLE"):
        backup_mod._run_restore(_options(env["archive"], env["data_dir"]))
    marker = restore_protocol.load_restore_marker(env["data_dir"])
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert marker["steps_completed"] == ["checkpoint_reinsertion"]

    with pytest.raises(click.ClickException, match="COLLATION VERSION INCOMPATIBLE"):
        backup_mod.complete_pending_restore(env["data_dir"])
    marker = restore_protocol.load_restore_marker(env["data_dir"])
    assert marker is not None
    assert marker["steps_completed"] == ["checkpoint_reinsertion"]
    assert "credential_reencryption" in restore_protocol.pending_steps(marker)
    assert restore_protocol.restore_is_pending(env["data_dir"]) is True


def test_adopted_config_env_key_mismatch_refuses_completion(restore_env: dict[str, Any]) -> None:
    """An archive config.env with a different FERNET_KEY must not complete the restore."""
    env = restore_env
    archive, data_dir = env["archive"], env["data_dir"]
    (archive / "config.env").write_text(f"FERNET_KEY={_ARCHIVE_KEY}\n", encoding="utf-8")

    with pytest.raises(click.ClickException, match=r"adopted launcher config\.env"):
        backup_mod._run_restore(_options(archive, data_dir))

    # The credentials were re-encrypted to the target key, not the adopted one.
    new_fernet = Fernet(_NEW_KEY.encode())
    with psycopg.connect(_pg_url(env["host"], env["port"])) as conn, conn.cursor() as cur:
        for table, row in _CREDENTIAL_ROWS.items():
            cur.execute(f"SELECT credentials_ciphertext FROM {table} WHERE id = %s", (uuid.UUID(row["id"]),))  # noqa: S608 - fixed table names in this test
            stored = cur.fetchone()
            assert stored is not None
            assert new_fernet.decrypt(bytes(stored[0])) == row["plaintext"]
    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert list(marker["steps_completed"]) == list(restore_protocol.POST_COMMIT_STEPS[:-1])
    assert marker["completed_at"] is None
    assert restore_protocol.pending_steps(marker) == ("data_dir_adoption",)
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_ARCHIVE_KEY}\n"

    # The next start re-runs the pending adoption and refuses again.
    with pytest.raises(click.ClickException, match=r"adopted launcher config\.env"):
        backup_mod.complete_pending_restore(data_dir)
    marker_after = restore_protocol.load_restore_marker(data_dir)
    assert marker_after is not None
    assert marker_after["phase"] == restore_protocol.RESTORE_PHASE_POST_COMMIT
    assert list(marker_after["steps_completed"]) == list(restore_protocol.POST_COMMIT_STEPS[:-1])


def test_a_matching_adopted_config_env_key_still_completes(restore_env: dict[str, Any]) -> None:
    """An archive config.env naming the restore's target key completes unchanged."""
    env = restore_env
    archive, data_dir = env["archive"], env["data_dir"]
    (archive / "config.env").write_text(f"FERNET_KEY={_NEW_KEY}\n", encoding="utf-8")

    backup_mod._run_restore(_options(archive, data_dir))

    marker = restore_protocol.load_restore_marker(data_dir)
    assert marker is not None
    assert marker["phase"] == restore_protocol.RESTORE_PHASE_COMPLETED
    assert marker["steps_completed"] == list(restore_protocol.POST_COMMIT_STEPS)
    assert (data_dir / "config.env").read_text(encoding="utf-8") == f"FERNET_KEY={_NEW_KEY}\n"
    _assert_restore_complete(env)
