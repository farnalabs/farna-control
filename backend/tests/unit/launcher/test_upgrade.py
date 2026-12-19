"""FAR-672 — launcher/upgrade.py: the installer-enforced pre-upgrade pg_dump.

Locks the upgrade-helper contract the installer depends on: the dump failure
aborts with an actionable UpgradeError, a zero-byte dump is refused, an
empty/non-bootstrapped data dir is refused, the snapshot path (with a
manifest) is reported, the snapshot is owner-only on POSIX, and the
swap-phase lock refusal names a LIVE holder PID while tolerating a stale
record.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from farna.launcher.state import LauncherState, load_state, save_state
from farna.launcher.upgrade import (
    SNAPSHOT_MANIFEST_NAME,
    SNAPSHOT_PREFIX,
    UpgradeError,
    assert_not_held,
    main,
    pre_upgrade_dump,
)
from tests.unit.launcher.test_launcher_shared import clock_steps

#: This module EXECUTES the shipped installer under a real POSIX shell (and
#: asserts on Linux-host behaviour), so it needs a POSIX shell rather than the
#: Windows WSL launcher stub. The platform requirement is declared once, as a
#: marker; the gate that skips it on Windows lives in ``backend/tests/conftest.py``
#: (``POSIX_ONLY_MARKER``) and Linux CI executes this suite for real.
pytestmark = pytest.mark.posix_only

_RESTORE_MANIFEST_NAME = "backup-info.json"

_HMAC_KEY = bytes(range(32))

#: This module runs the shipped Linux installer/upgrade shell scripts under a
#: real POSIX shell, so it needs executable-bit semantics, a POSIX PATH and
#: ``jq``, none of which a Windows host provides (the installer refuses to run
#: on a non-Linux host at all). The platform requirement is declared once, as a
#: marker; the gate that skips it on Windows lives in ``backend/tests/conftest.py``
#: (``POSIX_ONLY_MARKER``) and Linux CI executes this suite for real.
pytestmark = pytest.mark.posix_only

#: The dump-orchestration tests execute the REAL ``pg_dump`` resolution before
#: their injected fake runner can take over: ``plain_dump.dump_plain_sql``
#: re-resolves the bare ``pg_dump`` name on PATH, so the dump aborts with
#: ``DumpError: Required system tool 'pg_dump' not found`` on a host without the
#: PostgreSQL client tools. CI installs them and must keep running these for
#: real, so the skip is conditional on the binary actually being absent; every
#: assertion below is unchanged. Tests that refuse before reaching the dump (or
#: that reach it only through an injected fake) are deliberately NOT marked.
_PG_DUMP_MISSING = shutil.which("pg_dump") is None
requires_pg_dump = pytest.mark.skipif(
    _PG_DUMP_MISSING,
    reason=("PostgreSQL client tools are not installed (pg_dump not found on PATH); these tests execute the real pg_dump resolution and are CI-only assertions"),
)


def _seed_data_dir(tmp_path: Path) -> Path:
    """A bootstrapped-looking data dir (state.json + secrets + pgdata)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "secrets.json").write_text(
        json.dumps({"postgres_password": "pw", "redis_password": "rw", "state_hmac_key": _HMAC_KEY.hex()}),
        encoding="utf-8",
    )
    save_state(LauncherState(postgres_port=15432, redis_port=16379, api_port=18000), data_dir / "state.json", _HMAC_KEY)
    pgdata = data_dir / "pgdata"
    pgdata.mkdir()
    (pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")
    return data_dir


def _allow_windows_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The secrets-file platform gate is P3-gated; the helper's own Linux
    contract must stay testable on every developer platform (TODO(P3))."""
    from farna.launcher import secrets_file

    monkeypatch.setattr(secrets_file, "assert_supported_platform", lambda: None)


#: FAR-2667: a PLAIN pg_dump ends with this trailer. Every fake dump the
#: launcher snapshot path accepts must carry it, because an incomplete dump is
#: now refused at dump time instead of being discovered during a recovery.
_PG_DUMP_PAYLOAD = b"-- pg_dump output\n-- PostgreSQL database dump complete\n"


def _fake_run(returncode: int = 0, payload: bytes = _PG_DUMP_PAYLOAD) -> Callable[..., Any]:
    def _run(argv: list[str], stdout: Any = None, **kwargs: Any) -> MagicMock:
        if stdout is not None and returncode == 0:
            stdout.write(payload)
        return MagicMock(returncode=returncode, stderr=b"connection refused" if returncode else b"")

    return _run


@pytest.fixture(autouse=True)
def _pinned_snapshot_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the two seams that would otherwise need a live machine.

    * the snapshot disk guard's ``pg_database_size`` probe (exercised for real
      in test_upgrade_snapshot.py; here the dump orchestration is under test);
    * the pg_dump resolution, so a CI runner without PostgreSQL client tools
      still exercises the dump argv and completeness gate.
    """
    from farna.launcher import upgrade as upgrade_module

    monkeypatch.setattr(upgrade_module, "_database_size_bytes", lambda _url, **_kwargs: 1024)
    monkeypatch.setattr(upgrade_module, "_resolve_pg_dump", lambda _bin_dir: "pg_dump")
    # The dump compatibility rewrite asks the target server for its GUC names.
    from farna.db import plain_dump

    monkeypatch.setattr(plain_dump, "server_guc_names", lambda _url, **_kwargs: {"statement_timeout"})


def _enter_fake_run(stack: contextlib.ExitStack, **kwargs: Any) -> MagicMock:
    runner = patch("farna.launcher.upgrade.subprocess.run", new=_fake_run(**kwargs))
    return stack.enter_context(runner)


def _settings_env_ready() -> bool:
    """The restore e2e imports ``farna.cli.backup``; the ``farna.cli`` package
    transitively imports ``farna.db.session``, which builds its module-global
    engine from ``Settings`` at import time. ``Settings`` requires
    ``DATABASE_URL`` / ``SECRET_KEY`` / ``FERNET_KEY`` — the CI test jobs export
    them, but a bare developer checkout may not — so probe the env instead of
    letting the in-test import crash."""
    return all(os.environ.get(name) for name in ("DATABASE_URL", "SECRET_KEY", "FERNET_KEY"))


@requires_pg_dump
def test_pre_upgrade_dump_reports_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)
    assert snapshot.directory.parent == data_dir
    assert snapshot.directory.name.startswith(SNAPSHOT_PREFIX)
    assert snapshot.dump_path.exists()
    assert snapshot.bytes == len(_PG_DUMP_PAYLOAD)
    manifest = json.loads((snapshot.directory / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["snapshot_for_upgrade"] is True
    assert manifest["dump_bytes"] == snapshot.bytes


def test_dump_failure_aborts_and_sweeps_the_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack, returncode=1)
        with pytest.raises(UpgradeError, match="dump FAILED"):
            pre_upgrade_dump(data_dir)
    leftovers = [entry for entry in data_dir.iterdir() if entry.name.startswith(SNAPSHOT_PREFIX)]
    assert not leftovers


@requires_pg_dump
def test_empty_dump_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack, payload=b"")
        with pytest.raises(UpgradeError, match="EMPTY"):
            pre_upgrade_dump(data_dir)
    leftovers = [entry for entry in data_dir.iterdir() if entry.name.startswith(SNAPSHOT_PREFIX)]
    assert not leftovers


def test_unbootstrapped_data_dir_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    empty = tmp_path / "empty-data"
    empty.mkdir()
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        with pytest.raises(UpgradeError, match="not bootstrapped"):
            pre_upgrade_dump(empty)


def test_missing_cluster_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = tmp_path / "no-cluster"
    data_dir.mkdir()
    (data_dir / "state.json").write_text(json.dumps({"payload": {}, "mac": "x"}), encoding="utf-8")
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        with pytest.raises(UpgradeError, match="initialised bundled cluster"):
            pre_upgrade_dump(data_dir)


@requires_pg_dump
def test_dump_carries_the_bundled_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    seen: dict[str, Any] = {}

    def _capture(argv: list[str], stdout: Any = None, **kwargs: Any) -> MagicMock:
        seen["argv"] = argv
        if stdout is not None:
            stdout.write(_PG_DUMP_PAYLOAD)
        return MagicMock(returncode=0)

    with patch("farna.launcher.upgrade.subprocess.run", new=_capture):
        pre_upgrade_dump(data_dir)
    argv = seen["argv"]
    assert argv[0].endswith("pg_dump") or argv[0].endswith("pg_dump.exe")
    argv_str = " ".join(argv)
    assert "--clean" in argv_str
    assert "--format=plain" in argv_str
    assert "15432" in argv_str


@pytest.mark.skipif(os.name != "posix", reason="/proc-only liveness check (Linux-first, P1a)")
def test_assert_not_held_refuses_a_live_holder(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps({"pid": os.getpid(), "mode": "serve", "acquired_at": 0.0}), encoding="utf-8")
    with pytest.raises(UpgradeError, match=f"holder PID {os.getpid()}"):
        assert_not_held(data_dir)


@pytest.mark.skipif(os.name != "posix", reason="/proc-only liveness check (Linux-first, P1a)")
def test_assert_not_held_tolerates_a_stale_record(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps({"pid": 999_999_999, "mode": "serve", "acquired_at": 0.0}), encoding="utf-8")
    assert_not_held(data_dir)  # dead holder: the kernel released the flock


def test_assert_not_held_clean_slate(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    assert_not_held(data_dir)  # no lock file: nothing to refuse


@requires_pg_dump
def test_main_prints_the_snapshot_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        code = main(["--data-dir", str(data_dir), "--bin-dir", str(tmp_path / "bin")])
    assert code == 0
    captured = capsys.readouterr()
    printed = captured.out.strip().splitlines()[-1]
    assert Path(printed).is_absolute()
    assert Path(printed).exists()
    state = load_state(data_dir / "state.json", _HMAC_KEY)
    assert state.postgres_port == 15432


@requires_pg_dump
def test_snapshot_carries_the_restore_compatible_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`farna-control restore` hard-requires backup-info.json: the snapshot carries
    BOTH manifests so the installer's printed command works verbatim."""
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)
    restore_manifest = json.loads((snapshot.directory / _RESTORE_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert SNAPSHOT_MANIFEST_NAME in {entry.name for entry in snapshot.directory.iterdir()}
    assert "file_checksums" in restore_manifest
    checksum = restore_manifest["file_checksums"]["database.sql"]
    assert len(checksum) == 64
    assert isinstance(restore_manifest["schema_versions"], list)


def test_missing_secrets_file_refuses_and_generates_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dump helper is load-ONLY: a missing secrets file refuses — it must
    never GENERATE one (an orphan secrets.json bricks the next boot)."""
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    (data_dir / "secrets.json").unlink()
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        with pytest.raises(UpgradeError, match="must never generate credentials"):
            pre_upgrade_dump(data_dir)
    assert not (data_dir / "secrets.json").exists(), "a generated orphan must never be left behind"


@pytest.mark.skipif(os.name != "posix", reason="directory modes are POSIX-only")
@requires_pg_dump
def test_snapshot_directory_gets_the_search_bit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The snapshot DIR is 0700 (0600 strips the directory search bit and
    makes the dump inside unresolvable)."""
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)
    assert (snapshot.directory.stat().st_mode & 0o777) == 0o700
    assert (snapshot.dump_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="creation-mode guarantee is POSIX-only")
@requires_pg_dump
def test_dump_file_is_born_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dump file is CREATED 0600 — a mid-dump SIGKILL never leaves it at
    umask mode."""
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)
    assert (snapshot.dump_path.stat().st_mode & 0o777) == 0o600


@requires_pg_dump
def test_dump_password_is_never_in_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The postgres password travels ONLY as child-env PGPASSWORD — never in
    the world-readable /proc/<pid>/cmdline argv."""
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    seen: dict[str, Any] = {}

    def _capture(argv: list[str], stdout: Any = None, **kwargs: Any) -> MagicMock:
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        if stdout is not None:
            stdout.write(_PG_DUMP_PAYLOAD)
        return MagicMock(returncode=0)

    with patch("farna.launcher.upgrade.subprocess.run", new=_capture):
        pre_upgrade_dump(data_dir)
    joined = " ".join(str(a) for a in seen["argv"])
    assert "pw" not in joined
    # FAR-2570: the dump runs as the cluster OWNER role, never the
    # NOBYPASSRLS application role (an RLS-filtered dump is silently partial).
    assert seen["argv"][-1] == "postgresql://farna_control@127.0.0.1:15432/farna_control"
    assert seen["env"]["PGPASSWORD"] == "pw"


@requires_pg_dump
def test_pre_upgrade_dump_adopts_a_legacy_owner_role_before_dumping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Upgrade path: a pre-FAR-2570 cluster still owns itself via ``modulo``.

    The dump must adopt (rename) that owner before connecting as the canonical
    role, otherwise pg_dump runs as a role that does not exist yet.
    """
    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    calls: list[dict[str, object]] = []

    async def _fake_adopt(**kwargs: object) -> bool:
        calls.append(kwargs)
        return True

    with patch("farna.launcher.initdb.adopt_legacy_owner_role", new=_fake_adopt), contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)

    assert snapshot.dump_path.exists()
    assert calls == [{"host": "127.0.0.1", "port": 15432, "password": "pw"}]


def test_pre_upgrade_dump_surfaces_an_owner_role_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An adoption REFUSAL aborts the dump with its own diagnosis.

    When neither owner role accepts the credential, the adoption already knows
    exactly why. Logging that as a warning and letting pg_dump fail with a
    generic authentication error would hide the only actionable cause, so the
    upgrade aborts with it instead.
    """
    from farna.launcher.initdb import InitdbError

    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)

    async def _refuse(**kwargs: object) -> bool:
        raise InitdbError("Neither the canonical owner role nor the legacy bundle owner role accepted")

    with (
        patch("farna.launcher.initdb.adopt_legacy_owner_role", new=_refuse),
        pytest.raises(UpgradeError, match="owner role cannot be resolved"),
    ):
        pre_upgrade_dump(data_dir)

    assert not list(data_dir.glob("pre-upgrade-dump-*"))


def test_state_with_last_backup_stamps_v2(tmp_path: Path) -> None:
    """FAR-672 forward-compat: the optional field stamps v2 so an OLD
    launcher refuses via the DESIGNED version gate (a clear "written by a
    NEWER launcher" refusal) — not an "unknown field(s)" integrity error."""
    from farna.launcher.state import (
        SCHEMA_VERSION,
        SCHEMA_VERSION_WITH_LAST_BACKUP,
        StateVersionError,
        _mac_for,
        load_state,
        save_state,
    )

    marked = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000, last_backup_at="t")
    payload = marked.to_payload()
    assert payload["schema_version"] == SCHEMA_VERSION_WITH_LAST_BACKUP

    # The v2-shaped file still loads on THIS reader (the field is optional).
    state_path = tmp_path / "state.json"
    save_state(marked, state_path, bytes(range(32)))
    assert load_state(state_path, bytes(range(32))).last_backup_at == "t"

    # A file stamped by an EVEN NEWER writer refuses with the clean version message.
    newer_payload = payload | {"schema_version": SCHEMA_VERSION + 999}
    envelope = {"payload": newer_payload, "mac": _mac_for(newer_payload, bytes(range(32)))}
    newer_path = tmp_path / "newer.json"
    newer_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(StateVersionError, match="NEWER launcher"):
        load_state(newer_path, bytes(range(32)))

    # A v1 payload WITHOUT the field loads unchanged (byte-level compat).
    v1_payload = {"schema_version": SCHEMA_VERSION, "postgres_port": 15432, "redis_port": 16379, "api_port": 18000}
    v1_envelope = {"payload": v1_payload, "mac": _mac_for(v1_payload, bytes(range(32)))}
    v1_path = tmp_path / "v1.json"
    v1_path.write_text(json.dumps(v1_envelope), encoding="utf-8")
    loaded = load_state(v1_path, bytes(range(32)))
    assert loaded.postgres_port == 15432
    assert loaded.last_backup_at is None


@pytest.mark.skipif(
    not _settings_env_ready(),
    reason="farna.cli import chain builds Settings (DATABASE_URL/SECRET_KEY/FERNET_KEY) at import — exported by CI",
)
@requires_pg_dump
def test_dumped_snapshot_restores_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """E2E: pre_upgrade_dump -> `farna-control restore <snapshot> --yes` succeeds,
    exactly as the installer's printed hint advertises."""
    from click.testing import CliRunner

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://modulo:pw@127.0.0.1:15432/farna_control")
    monkeypatch.setenv("SECRET_KEY", "dev-secret-key-not-a-real-production-value-0001")
    monkeypatch.setenv("FERNET_KEY", "MrqQRrGCmUJ8YjA1OZ0mu23deGU0ZgGLT9oFyVAmA_k=")

    from farna.cli.backup import cli as backup_cli

    _allow_windows_secrets(monkeypatch)
    data_dir = _seed_data_dir(tmp_path)
    with contextlib.ExitStack() as stack:
        _enter_fake_run(stack)
        snapshot = pre_upgrade_dump(data_dir)
    restore_manifest = json.loads((snapshot.directory / "backup-info.json").read_text(encoding="utf-8"))

    # The real _take_safety_dump creates `./pre-restore-dump-*` (CWD-relative);
    # chdir into tmp_path so it never litters the repo working tree.
    monkeypatch.chdir(tmp_path)

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch(
                "farna.cli.backup.get_settings",
                **{
                    "return_value.fernet_key": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    # The restore resolves the APPLICATION role from
                    # DATABASE_URL (never from --db-url), so the patched
                    # settings must carry a real string — a bare MagicMock
                    # attribute is rejected and fails the restore.
                    "return_value.database_url": "postgresql+asyncpg://modulo:pw@127.0.0.1:15432/farna_control",
                },
            )
        )
        stack.enter_context(patch("farna.cli.backup._get_schema_versions", return_value=restore_manifest["schema_versions"]))
        stack.enter_context(patch("farna.cli.backup.shutil.which", return_value="/usr/bin/pg_dump"))
        stack.enter_context(
            patch(
                "farna.cli.backup._run_pg_dump",
                side_effect=lambda _url, output, timeout=300: Path(output).write_text("-- safety dump", encoding="utf-8"),
            )
        )
        stack.enter_context(patch("farna.cli.backup._run_psql"))
        stack.enter_context(patch("farna.cli.backup._ensure_restore_posture"))
        stack.enter_context(patch("farna.cli.backup._check_collation_versions_sync"))
        result = CliRunner().invoke(backup_cli, ["restore", str(snapshot.directory), "--yes"])
    assert result.exit_code == 0, result.output
    assert "Restore complete" in result.output
    assert "Database restored from SQL dump" in result.output


# ---------------------------------------------------------------------------
# FAR-675 - the full `farna-control upgrade` flow walkthrough tests.
# Shared helpers (release fixture, fetch/dump seams, seeds) live in
# test_launcher_shared and are imported below; boot seams stay local.
# ---------------------------------------------------------------------------

from farna.launcher import upgrade as upgrade_module  # noqa: E402 (appended flow tests)
from tests.unit.launcher.test_launcher_shared import (  # noqa: E402 (appended flow tests)
    _UPGRADE_SIGNING_KEY_HEX,
    _upgrade_dump_seam,
    _upgrade_fetch_seam,
    _upgrade_release_fixture,
    _upgrade_seed_data_dir,
    _upgrade_seed_install_root,
)


def _upgrade_boot_seam(record):

    default_timeout = upgrade_module._DEFAULT_BOOT_TIMEOUT
    default_poll = upgrade_module._BOOT_POLL_INTERVAL

    def _boot(boot_argv, *, api_port, timeout=default_timeout, poll_interval=default_poll):
        record.append((boot_argv, api_port))
        return 0

    return _boot


def _upgrade_poisoned_boot_seam(record):

    default_timeout = upgrade_module._DEFAULT_BOOT_TIMEOUT
    default_poll = upgrade_module._BOOT_POLL_INTERVAL

    def _boot(boot_argv, *, api_port, timeout=default_timeout, poll_interval=default_poll):
        record.append((boot_argv, api_port))
        raise upgrade_module.UpgradeError("bootstrap poisoned: stubbed backend exits at boot")

    return _boot


def _upgrade_restore_head(text):
    """The 'Exact manual restore command:' line's full payload."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("Exact manual restore command:"):
            for subsequent in lines[i + 1 :]:
                if subsequent.strip():
                    return subsequent.strip()
    raise ValueError("no restore command found in refusal text")


@pytest.fixture
def upgrade_plant(tmp_path, monkeypatch):
    from types import SimpleNamespace

    """The FULL upgrade plant: staged release + data dir + install root."""
    if os.name != "posix":
        pytest.skip("posix symlinks only (TODO(P3) windows seam)")
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda root: None)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(tmp_path / "data"))
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    data_dir = tmp_path / "data"
    _upgrade_seed_data_dir(data_dir)
    install_root = tmp_path / "install-root"
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    boot_record = []
    return SimpleNamespace(
        data_dir=data_dir,
        install_root=install_root,
        release=release_fixture,
        fetch=None,
        boot=None,
        boot_record=boot_record,
    )


def test_perform_upgrade_full_flow(upgrade_plant, patched_trust_store):
    """Fetch -> verify -> pre-flight -> dump -> marker -> stop -> swap -> boot."""
    boot_record = []

    default_timeout = upgrade_module._DEFAULT_BOOT_TIMEOUT
    default_poll = upgrade_module._BOOT_POLL_INTERVAL

    def _boot(boot_argv, *, api_port, timeout=default_timeout, poll_interval=default_poll):
        boot_record.append((boot_argv, api_port))
        return 0

    result = upgrade_module.perform_upgrade(
        upgrade_plant.data_dir,
        install_root=upgrade_plant.install_root,
        target_version="bundle-v1.2.0",
        fetch=_upgrade_fetch_seam(upgrade_plant.release),
        boot=_boot,
    )
    assert result.previous_version == "1.1.0"
    assert result.version == "1.2.0"
    assert result.snapshot is not None
    assert result.snapshot.is_dir()
    current_link = upgrade_plant.install_root / "current"
    assert current_link.is_symlink()
    assert current_link.resolve(strict=True) == (upgrade_plant.install_root / "versions" / "1.2.0").resolve(strict=True)
    marker_path = upgrade_plant.data_dir / upgrade_module.UPGRADE_MARKER_FILENAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["schema_version"] == upgrade_module.UPGRADE_MARKER_SCHEMA_VERSION
    assert marker["previous_version"] == "1.1.0"
    assert marker["target_version"] == "1.2.0"
    assert marker["pre_upgrade_snapshot"] == str(result.snapshot)
    assert marker["state"] == upgrade_module.UPGRADE_MARKER_COMMITTED
    assert marker["fallback_used"] is False
    assert len(boot_record) == 1
    boot_argv, boot_api_port = boot_record[0]
    assert boot_argv[0].endswith("launcher")
    assert boot_argv[1:] == ["start", "--data-dir", str(upgrade_plant.data_dir), "--upgrade-boot"]
    assert boot_api_port == 18000


def _seed_gate_capable_release(version_dir: Path) -> None:
    """Mark a synthetic release dir as shipping the upgrade-marker gate."""
    source_root = version_dir / "backend" / "src" / "farna"
    (source_root / "launcher").mkdir(parents=True, exist_ok=True)
    (source_root / "cli").mkdir(parents=True, exist_ok=True)
    capability = upgrade_module.UPGRADE_MARKER_GATE_CAPABILITY
    (source_root / "launcher" / "upgrade.py").write_text(f'UPGRADE_MARKER_GATE_CAPABILITY = "{capability}"\n', encoding="utf-8")
    (source_root / "launcher" / "entry.py").write_text("def _assert_upgrade_marker_allows_start(data_dir):\n    return None\n", encoding="utf-8")
    (source_root / "cli" / "main.py").write_text('COMMANDS = ("acknowledge-upgrade-failure",)\n', encoding="utf-8")


@pytest.mark.parametrize("previous_gated", [True, False])
def test_perform_upgrade_in_flight_boot_passes_real_entry_gate(upgrade_plant, patched_trust_store, monkeypatch, previous_gated):
    """The upgrade's health-gated target boot passes the real marker gate.

    Driving the real entry gate from the boot seam proves an ``intent`` marker
    does not make the in-flight boot treat the swap as uncommitted: neither a
    gated nor an ungated previous release triggers a fallback swap back.
    """
    from farna.launcher import entry as entry_module

    if previous_gated:
        _seed_gate_capable_release(upgrade_plant.install_root / "versions" / "1.1.0")
    target_entry = upgrade_plant.install_root / "versions" / "1.2.0" / "backend" / "src" / "farna" / "launcher" / "entry.py"
    marker_path = upgrade_plant.data_dir / upgrade_module.UPGRADE_MARKER_FILENAME
    seen: list[list[str]] = []

    def _boot(boot_argv, *, api_port):
        seen.append(boot_argv)
        assert "--upgrade-boot" in boot_argv
        monkeypatch.setattr(entry_module, "__file__", str(target_entry))
        assert entry_module._assert_upgrade_marker_allows_start(upgrade_plant.data_dir, upgrade_boot="--upgrade-boot" in boot_argv) is None
        assert json.loads(marker_path.read_text(encoding="utf-8"))["state"] == upgrade_module.UPGRADE_MARKER_INTENT
        assert (upgrade_plant.install_root / "current").resolve() == (upgrade_plant.install_root / "versions" / "1.2.0").resolve()
        return 0

    result = upgrade_module.perform_upgrade(
        upgrade_plant.data_dir,
        install_root=upgrade_plant.install_root,
        target_version="bundle-v1.2.0",
        fetch=_upgrade_fetch_seam(upgrade_plant.release),
        boot=_boot,
    )
    assert result.version == "1.2.0"
    assert seen == [[str(upgrade_plant.install_root / "current" / "launcher"), "start", "--data-dir", str(upgrade_plant.data_dir), "--upgrade-boot"]]
    assert (upgrade_plant.install_root / "current").resolve() == (upgrade_plant.install_root / "versions" / "1.2.0").resolve()
    final = json.loads(marker_path.read_text(encoding="utf-8"))
    assert final["state"] == upgrade_module.UPGRADE_MARKER_COMMITTED
    assert final["fallback_used"] is False


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_a_second_upgrade_refuses_after_a_fallback_until_acknowledged(upgrade_plant, patched_trust_store):
    """D2: a native fallback blocks the next upgrade until the failure is acknowledged."""
    upgrade_module.write_upgrade_marker(
        upgrade_plant.data_dir,
        previous_version="1.1.0",
        version="1.1.0",
        pre_upgrade_snapshot=None,
        upgraded_at=1.0,
        state=upgrade_module.UPGRADE_MARKER_FALLBACK,
        fallback_used=True,
        install_root=upgrade_plant.install_root,
    )
    with pytest.raises(UpgradeError, match="acknowledge-upgrade-failure"):
        upgrade_module.perform_upgrade(
            upgrade_plant.data_dir,
            install_root=upgrade_plant.install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(upgrade_plant.release),
            boot=lambda boot_argv, *, api_port: 0,
        )
    marker_path = upgrade_plant.data_dir / upgrade_module.UPGRADE_MARKER_FILENAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["state"] == upgrade_module.UPGRADE_MARKER_FALLBACK
    assert marker["fallback_used"] is True

    upgrade_module.acknowledge_upgrade_failure(upgrade_plant.data_dir)
    result = upgrade_module.perform_upgrade(
        upgrade_plant.data_dir,
        install_root=upgrade_plant.install_root,
        target_version="bundle-v1.2.0",
        fetch=_upgrade_fetch_seam(upgrade_plant.release),
        boot=lambda boot_argv, *, api_port: 0,
    )
    assert result.version == "1.2.0"
    committed = json.loads(marker_path.read_text(encoding="utf-8"))
    assert committed["state"] == upgrade_module.UPGRADE_MARKER_COMMITTED
    assert committed["fallback_used"] is False


def test_upgrade_guard_allows_absent_legacy_committed_and_acknowledged_markers(tmp_path: Path) -> None:
    assert upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path) is None
    marker = tmp_path / upgrade_module.UPGRADE_MARKER_FILENAME
    marker.write_text(json.dumps({"upgraded_at": 1.0}), encoding="utf-8")
    assert upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path) is None
    marker.write_text(json.dumps({"state": "committed", "fallback_used": False}), encoding="utf-8")
    assert upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path) is None
    marker.write_text(json.dumps({"state": "acknowledged", "fallback_used": True}), encoding="utf-8")
    assert upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path) is None


def test_upgrade_guard_refuses_corrupt_and_unacknowledged_markers(tmp_path: Path) -> None:
    marker = tmp_path / upgrade_module.UPGRADE_MARKER_FILENAME
    marker.write_text("{not json", encoding="utf-8")
    with pytest.raises(UpgradeError, match="unreadable"):
        upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path)
    for payload in (
        {"state": "intent", "fallback_used": False},
        {"state": "fallback", "fallback_used": True},
        {"state": "committed", "fallback_used": True},
    ):
        marker.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(UpgradeError, match="acknowledge-upgrade-failure"):
            upgrade_module._refuse_upgrade_after_unacknowledged_failure(tmp_path)


def test_marker_recovery_predicate_is_single_source_for_committed_fallback() -> None:
    """Both readers use one predicate; committed+fallback_used is unresolved."""
    assert upgrade_module._upgrade_marker_recovery_resolved("acknowledged", True)
    assert upgrade_module._upgrade_marker_recovery_resolved("acknowledged", False)
    assert upgrade_module._upgrade_marker_recovery_resolved("committed", False)
    assert not upgrade_module._upgrade_marker_recovery_resolved("committed", True)
    assert not upgrade_module._upgrade_marker_recovery_resolved("intent", False)
    assert not upgrade_module._upgrade_marker_recovery_resolved("fallback", True)


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_from_file_flow(upgrade_plant, patched_trust_store):
    """The offline escape hatch: no fetch — manifest+sig read from beside the tarball."""
    boot_record = []

    default_timeout = upgrade_module._DEFAULT_BOOT_TIMEOUT
    default_poll = upgrade_module._BOOT_POLL_INTERVAL

    def _boot(boot_argv, *, api_port, timeout=default_timeout, poll_interval=default_poll):
        boot_record.append((boot_argv, api_port))
        return 0

    release = upgrade_plant.release
    # The from-file contract: the SIGNED manifest sits BESIDE the tarball.
    assert release.manifest.parent == release.tarball.parent
    result = upgrade_module.perform_upgrade(
        upgrade_plant.data_dir,
        install_root=upgrade_plant.install_root,
        from_file=release.tarball,
        boot=_boot,
    )
    # The version came FROM the tarball name, not from a target_version arg.
    assert result.version == "1.2.0"
    assert result.previous_version == "1.1.0"
    current_link = upgrade_plant.install_root / "current"
    assert (current_link.parent).is_dir()
    assert current_link.resolve(strict=True) == (upgrade_plant.install_root / "versions" / "1.2.0").resolve(strict=True)
    assert result.snapshot is not None
    assert result.snapshot.is_dir()
    marker = json.loads((upgrade_plant.data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["target_version"] == "1.2.0"
    assert len(boot_record) == 1


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_pg_major_mismatch_refuses(tmp_path, monkeypatch, patched_trust_store):
    """PG major (17 target) vs the data dir's PG_VERSION (16): HARD refusal."""
    from farna.launcher import upgrade as upgrade_module

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    from farna.launcher import manifest as manifest_module

    manifest_body = json.loads(release_fixture.manifest.read_text(encoding="utf-8"))
    manifest_body["components"]["postgres"] = "17"
    new_payload = json.dumps(manifest_body, indent=2, sort_keys=True).encode("utf-8")
    release_fixture.manifest.write_bytes(new_payload)
    _new_signature = manifest_module.sign_release_bytes(new_payload, key_id=manifest_module._KEY_ID_CURRENT, private_key_hex=_UPGRADE_SIGNING_KEY_HEX)
    release_fixture.signature.write_text(json.dumps(_new_signature), encoding="utf-8")
    with pytest.raises(upgrade_module.UpgradeError, match="major mismatch"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=lambda boot_argv, *, api_port: 0,
        )
    assert not (data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).exists()


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_reports_skew_without_refusing(tmp_path, monkeypatch, patched_trust_store, caplog):
    """ADR 072 Decision 1: a readable database ahead of the target is reported
    with the release distance and the upgrade is NOT refused."""
    from farna.launcher import upgrade as upgrade_module

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)

    def _dump(data_dir, *, bin_dir=None, output_dir=None, release=None, target_heads=None, target_bundle=None):
        return _upgrade_dump_seam(data_dir, recorded_heads=["head-the-target-never-shipped"])(data_dir)

    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump)
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"head-the-target-ships"})
    with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
        result = upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=lambda boot_argv, *, api_port: 0,
        )
    assert result.version == "1.2.0"
    assert any("upgrade.skew_reported" in record.getMessage() for record in caplog.records)


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_disk_preflight_refuses(tmp_path, monkeypatch, patched_trust_store):
    from types import SimpleNamespace

    from farna.launcher import upgrade as upgrade_module

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})

    def _disk_usage(_path):
        return SimpleNamespace(free=0)

    monkeypatch.setattr(upgrade_module.shutil, "disk_usage", _disk_usage)
    with pytest.raises(upgrade_module.UpgradeError, match="Insufficient disk"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=lambda boot_argv, *, api_port: 0,
        )
    assert not (data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).exists()


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_live_process_aborts(tmp_path, monkeypatch, patched_trust_store):
    from farna.launcher import upgrade as upgrade_module

    def _no_live_refusing(_root):
        raise upgrade_module.UpgradeError("Refusing: still-running processes live inside the target - pid 4242")

    monkeypatch.setattr(upgrade_module, "no_live_process_inside", _no_live_refusing)
    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    with pytest.raises(upgrade_module.UpgradeError, match="pid 4242"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=lambda boot_argv, *, api_port: 0,
        )
    marker = json.loads((data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["state"] == upgrade_module.UPGRADE_MARKER_INTENT
    assert marker["previous_version"] == "1.1.0"
    assert marker["target_version"] == "1.2.0"
    assert marker["fallback_used"] is False
    assert (install_root / "current").resolve(strict=True) == (install_root / "versions" / "1.1.0").resolve(strict=True)


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks + sh (the verbatim-restore E2E)")
def test_perform_upgrade_boot_failure_prints_snapshot_and_restore(tmp_path, monkeypatch, patched_trust_store):
    """The refusal names the snapshot + the exact restore; the EMITTED command
    executes VERBATIM end-to-end (the PATH shim's `farna-control` records its argv)."""
    import subprocess

    from farna.launcher import upgrade as upgrade_module

    # The restore subprocess constructs Settings from the inherited environment.
    # Keep its SAQ timing inputs explicitly inside the documented relationship so
    # this test exercises the boot-failure restore guidance rather than a settings
    # validation failure.
    monkeypatch.setenv("SAQ_SETUP_GRACE_SECONDS", "300")
    monkeypatch.setenv("RUN_CLAIM_STALE_SECONDS", "450")
    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)

    def _dump(data_dir, *, bin_dir=None, output_dir=None, release=None, target_heads=None, target_bundle=None):
        return _upgrade_dump_seam(data_dir)(data_dir)

    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump)
    boot_record = []

    def _poisoned(boot_argv, *, api_port):
        boot_record.append((boot_argv, api_port))
        raise upgrade_module.UpgradeError("the new bundle boot FAILED before reaching a healthy /healthz (exit 1)")

    with pytest.raises(upgrade_module.UpgradeError) as caught_exc:
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=_poisoned,
        )
    refusal_text = str(caught_exc.value)
    assert "pre-upgrade-dump-fake-1" in refusal_text
    failed_marker = json.loads((data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert failed_marker["state"] == upgrade_module.UPGRADE_MARKER_INTENT
    assert failed_marker["fallback_used"] is False
    restore_line = _upgrade_restore_head(refusal_text)
    assert restore_line.startswith("ln -sfn versions/1.1.0")
    assert f"farna-control restore {data_dir / 'pre-upgrade-dump-fake-1'}" in restore_line
    # The EMITTED restore command executes VERBATIM (the shim records argv).
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim_file = shim_dir / "farna-control"
    shim_file.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\"\n", encoding="utf-8")
    shim_file.chmod(0o755)
    run_env = dict(os.environ, PATH=f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    captured = subprocess.run(  # noqa: S603 - the emitted line, the test-controlled shim path
        ["/bin/sh", "-c", restore_line],
        capture_output=True,
        text=True,
        env=run_env,
        timeout=30,
        check=False,
    )
    assert captured.returncode == 0, captured.stderr
    captured_output = captured.stdout.strip()
    expected_restore_args = f"restore {data_dir / 'pre-upgrade-dump-fake-1'} --data-dir {data_dir} --yes"
    assert captured_output, "the restore command produced no recorded argv"
    assert "restore" in captured_output
    assert str(data_dir / "pre-upgrade-dump-fake-1") in captured_output
    assert expected_restore_args in captured_output
    # A native operator's shell has no DATABASE_ADMIN_URL, so the emitted
    # command must never name --db-url (restore --data-dir resolves the
    # bundled cluster from the data dir's own config.env).
    assert "--db-url" not in captured_output


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_upgrade_marker_written_before_boot(tmp_path, monkeypatch, patched_trust_store):
    from farna.launcher import upgrade as upgrade_module

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)

    def _dump(data_dir, *, bin_dir=None, output_dir=None, release=None, target_heads=None, target_bundle=None):
        return _upgrade_dump_seam(data_dir)(data_dir)

    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump)
    with pytest.raises(upgrade_module.UpgradeError):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=_upgrade_poisoned_boot_seam([]),
        )
    marker = json.loads((data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["pre_upgrade_snapshot"] is not None
    assert marker["state"] == upgrade_module.UPGRADE_MARKER_INTENT
    assert marker["fallback_used"] is False


def test_prune_versions_keeps_last_two_and_never_the_referenced(tmp_path):
    from farna.launcher import upgrade as upgrade_module

    install_root = tmp_path
    versions = install_root / "versions"
    versions.mkdir()
    for name in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
        (versions / name).mkdir()
    referenced = versions / "1.2.0"
    pruned = upgrade_module.prune_versions(install_root, current_target=referenced)
    assert pruned == ["1.0.0"]
    assert (versions / "1.1.0").is_dir()
    assert (versions / "1.2.0").is_dir()
    assert (versions / "1.3.0").is_dir()
    assert referenced.is_dir()
    assert not (versions / "1.0.0").exists()


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_repair_current_symlink_repairs_a_dangling_link(tmp_path):
    from farna.launcher import upgrade as upgrade_module

    install_root = tmp_path
    versions = install_root / "versions"
    versions.mkdir()
    (versions / "1.0.0").mkdir()
    (versions / "1.1.0").mkdir()
    current_link = install_root / "current"
    current_link.symlink_to("versions/0.9.9")
    repaired = upgrade_module.repair_current_symlink(install_root)
    assert repaired == "1.1.0"
    assert current_link.resolve(strict=True) == (versions / "1.1.0").resolve(strict=True)


# ---------------------------------------------------------------------------
# FAR-675 QA-gate additions - the blocking findings, locked. Unit-level tests
# run on ANY platform; /proc-buffer/symlink subjects keep their own skipif.
# ---------------------------------------------------------------------------


def _manifest_triple(staging, target_version="1.2.0", *, manifest_release=None):
    """A tarball + SIGNED manifest + .sig triple for the verify-stage seam."""
    import hashlib
    import json as json_module
    import tarfile as tarfile_module
    from types import SimpleNamespace

    from farna.launcher import manifest as manifest_module

    bundle_root = staging / f"farna-control-{target_version}-linux-amd64"
    bundle_root.mkdir(parents=True, exist_ok=True)
    (bundle_root / "SHA256SUMS").write_text("", encoding="utf-8")
    tarball_path = staging / f"farna-control-{target_version}-linux-amd64.tar.gz"
    with tarfile_module.open(tarball_path, "w:gz") as archive:
        archive.add(str(bundle_root), arcname=bundle_root.name)
    manifest_body = {
        "manifest_version": 1,
        "release": manifest_release if manifest_release is not None else f"bundle-v{target_version}",
        "platform": "linux-amd64",
        "generated_at": "2026-09-10T00:00:00Z",
        "components": {"postgres": "16.10.1"},
        "artifacts": [
            {
                "name": tarball_path.name,
                "sha256": hashlib.sha256(tarball_path.read_bytes()).hexdigest(),
                "version": target_version,
            }
        ],
    }
    manifest_payload = json_module.dumps(manifest_body, indent=2, sort_keys=True).encode("utf-8")
    manifest_path = staging / "RELEASE_MANIFEST.json"
    manifest_path.write_bytes(manifest_payload)
    signature = manifest_module.sign_release_bytes(manifest_payload, key_id=manifest_module._KEY_ID_CURRENT, private_key_hex=_UPGRADE_SIGNING_KEY_HEX)
    signature_path = staging / (manifest_module.MANIFEST_NAME + manifest_module.SIGNATURE_SUFFIX)
    signature_path.write_text(json_module.dumps(signature), encoding="utf-8")
    return SimpleNamespace(tarball=tarball_path, manifest=manifest_path, signature=signature_path)


def test_from_file_rejects_archive_for_other_host_os(tmp_path, monkeypatch):
    archive = tmp_path / "farna-control-1.2.0-darwin-arm64.tar.gz"
    archive.write_bytes(b"archive")
    monkeypatch.setattr(upgrade_module, "_host_os", lambda: "linux")
    with pytest.raises(UpgradeError, match="OS does not match"):
        upgrade_module._resolve_upgrade_assets(
            from_file=archive,
            target_version=None,
            staging_dir=tmp_path / "stage",
            fetch=None,
        )


def test_extract_rejects_mismatched_top_level_identity(tmp_path):
    import tarfile

    wrong_dir = tmp_path / "farna-control-1.2.0-linux-amd64"
    wrong_dir.mkdir()
    (wrong_dir / "SHA256SUMS").write_text("", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-arm64.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(wrong_dir, arcname=wrong_dir.name)
    with pytest.raises(UpgradeError, match="top-level directory"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


def test_verify_release_stage_happy(tmp_path, patched_trust_store):
    release = _manifest_triple(tmp_path)
    manifest = upgrade_module._verify_release_stage(release.manifest, release.signature, release.tarball, "1.2.0")
    assert manifest.release == "bundle-v1.2.0"


def test_verify_release_stage_refuses_a_cross_version_manifest(tmp_path, patched_trust_store):
    """15j: a manifest whose release field names another bundle never runs."""
    release = _manifest_triple(tmp_path, target_version="1.2.0", manifest_release="bundle-v9.9.9")
    with pytest.raises(upgrade_module.UpgradeError, match="cross-version mismatch"):
        upgrade_module._verify_release_stage(release.manifest, release.signature, release.tarball, "1.2.0")


def test_verify_release_stage_tampered_manifest_is_a_clean_upgrade_error(tmp_path, patched_trust_store):
    """Finding 7: a tampered manifest NEVER escapes as ManifestSecurityError -
    the CLI's error handling turns UpgradeError into a clean ClickException."""
    from farna.launcher.manifest import ManifestSecurityError

    release = _manifest_triple(tmp_path)
    original = release.manifest.read_bytes()
    release.manifest.write_bytes(original.replace(b"1.2.0-l", b"9.9.9-l", 1))
    with pytest.raises(upgrade_module.UpgradeError) as caught:
        upgrade_module._verify_release_stage(release.manifest, release.signature, release.tarball, "1.2.0")
    assert "release manifest verification FAILED" in str(caught.value)
    assert not isinstance(caught.value, ManifestSecurityError)


def test_verify_release_stage_refuses_a_tampered_tarball(tmp_path, patched_trust_store):
    """The tarball sha256 is checked against the SIGNED manifest's entry."""
    release = _manifest_triple(tmp_path)
    release.tarball.write_bytes(release.tarball.read_bytes() + b"tampered tail bytes")
    with pytest.raises(upgrade_module.UpgradeError, match="sha256 MISMATCH"):
        upgrade_module._verify_release_stage(release.manifest, release.signature, release.tarball, "1.2.0")


def test_check_no_downgrade_never_passes_unknown_through(tmp_path, monkeypatch):
    """Finding 6: "unknown" db heads are NEVER pass-through - a blind check
    refuses (no silent 'unknown == known' downgrade race)."""
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    with pytest.raises(upgrade_module.UpgradeError, match="cannot verify the database"):
        upgrade_module.check_no_downgrade(["unknown"], None, bundle_dir)


def test_check_no_downgrade_falls_back_to_the_snapshot_when_live_unknown(tmp_path, monkeypatch):
    """The snapshot's recorded schema_versions answer when the live probe
    reads "unknown"; with no snapshot at ALL the check refuses blind."""
    import json as json_module

    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    snapshot_dir = tmp_path / "pre-upgrade-dump-1"
    snapshot_dir.mkdir()
    (snapshot_dir / "backup-info.json").write_text(json_module.dumps({"schema_versions": ["3ab2c1d"]}), encoding="utf-8")
    upgrade_module.check_no_downgrade(["unknown"], snapshot_dir, bundle_dir)  # falls back: no refusal
    with pytest.raises(upgrade_module.UpgradeError, match="cannot verify the database"):
        upgrade_module.check_no_downgrade(["unknown"], None, bundle_dir)


@pytest.mark.skipif(
    not _settings_env_ready(),
    reason="farna.cli import chain builds Settings (DATABASE_URL/SECRET_KEY/FERNET_KEY) at import — exported by CI",
)
def test_cli_upgrade_surfaces_a_clean_click_exception(monkeypatch, tmp_path):
    """Finding 7 (CLI level): a verification security error (even one
    leaked past the internal conversion) is reported as `Error: ...` - never
    a raw traceback."""
    from click.testing import CliRunner

    from farna.cli.main import cli
    from farna.launcher import manifest as manifest_module

    def _raise(_data_dir, **_kwargs):
        raise manifest_module.ManifestSecurityError("signature FAILED to verify - tampered manifest")

    monkeypatch.setattr(upgrade_module, "perform_upgrade", _raise)
    monkeypatch.setattr(upgrade_module, "default_install_root", lambda: tmp_path / "install-root")
    monkeypatch.setattr("farna.cli.main._resolve_data_dir", lambda _override: tmp_path / "data")
    result = CliRunner().invoke(cli, ["upgrade", "bundle-v1.2.0"])
    assert result.exit_code == 1
    assert "Error" in result.output
    assert "tampered manifest" in result.output


@pytest.mark.skipif(os.name != "posix", reason="/proc-based liveness scan (Linux-first, P1a)")
def test_no_live_process_excludes_the_upgrading_process_itself(tmp_path, monkeypatch):
    """Finding 3 (NO monkeypatching of the check). The upgrading CLI's own
    cwd sits inside the scanned incumbent dir on every self-upgrade: without
    the self-exclusion the flow aborts on ITSELF. A real child process with
    cwd inside the scanned dir STILL refuses."""
    import shutil
    import signal
    import subprocess as subprocess_module
    import time

    inside = tmp_path / "incumbent"
    inside.mkdir()

    # The self-exclusion first: the UPGRADING process's own cwd inside the dir
    # is NOT an offender (would abort on its own cwd pre-fix). Asserting it
    # before spawning the child keeps this half free of any child-teardown race.
    monkeypatch.chdir(inside)
    upgrade_module.no_live_process_inside(inside)

    # A real child process with cwd inside the scanned dir STILL refuses.
    # Spawn the sleep binary directly rather than via `sh -c`: the shell forks
    # a grandchild that can still be dying in the fork->exec window after the
    # direct child has been reaped, which made the follow-up scan flaky under
    # xdist. A direct binary has no child of its own, so killpg + wait is a
    # complete cleanup.
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    live_child = subprocess_module.Popen(  # noqa: S603 - fixed argv, trusted test driver
        [sleep_bin, "5"],
        cwd=str(inside),
        stdout=subprocess_module.DEVNULL,
        stderr=subprocess_module.DEVNULL,
        start_new_session=True,
    )
    try:
        # Poll briefly: between fork and exec the child's exe still matches the
        # pytest process and is skipped by the self-exclusion, so a single scan
        # can land in that window.
        deadline = time.monotonic() + 5.0
        refusal: upgrade_module.UpgradeError | None = None
        while True:
            try:
                upgrade_module.no_live_process_inside(inside)
            except upgrade_module.UpgradeError as exc:
                refusal = exc
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert refusal is not None, "live child process inside the target dir was never detected"
        assert "live processes remain inside" in str(refusal)
    finally:
        try:
            subprocess_module.os.killpg(live_child.pid, signal.SIGKILL)
        except (ProcessLookupError, subprocess_module.OSError):
            live_child.kill()
        live_child.wait(timeout=10)


def _seed_verified_snapshot(data_dir: Path, *, schema_heads: list[str] | None = None) -> Path:
    """A structurally-and-checksum VERIFIED pre-upgrade snapshot (FAR-2667).

    Mirrors what ``pre_upgrade_dump`` writes: a trailer-complete dump plus the
    two manifests ``snapshot_is_intact`` verifies. ``schema_heads=None``
    records no ``schema_versions`` (the "snapshot cannot answer either" case
    the skip-backup blind refusal must treat as unknown).
    """
    snapshot = data_dir / f"{SNAPSHOT_PREFIX}seeded"
    snapshot.mkdir()
    payload = b"-- the enforced dump\n-- PostgreSQL database dump complete\n"
    (snapshot / "database.sql").write_bytes(payload)
    checksum = hashlib.sha256(payload).hexdigest()
    (snapshot / SNAPSHOT_MANIFEST_NAME).write_text(
        json.dumps({"snapshot_for_upgrade": True, "dump_name": "database.sql", "dump_bytes": len(payload), "dump_sha256": checksum}),
        encoding="utf-8",
    )
    restore_manifest: dict[str, Any] = {"dump_bytes": len(payload), "file_checksums": {"database.sql": checksum}}
    if schema_heads is not None:
        restore_manifest["schema_versions"] = schema_heads
    (snapshot / _RESTORE_MANIFEST_NAME).write_text(json.dumps(restore_manifest), encoding="utf-8")
    return snapshot


def test_perform_upgrade_skip_backup_runs_no_dump(tmp_path, monkeypatch, patched_trust_store):
    """Finding 6: --skip-backup requires an ALREADY-VERIFIED snapshot and NEVER
    runs the dump again (a stopped stack cannot be dumped)."""
    if os.name != "posix":
        pytest.skip("posix symlinks only (TODO(P3) windows seam)")
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda _root: None)
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    monkeypatch.setattr(upgrade_module, "live_database_revisions", lambda _data_dir: ["3ab2c1d"])

    def _dump_must_not_run(_data_dir, **_kwargs):
        raise AssertionError("skip_backup must NEVER call pre_upgrade_dump")

    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump_must_not_run)

    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    snapshot_dir = _seed_verified_snapshot(data_dir, schema_heads=["3ab2c1d"])
    _upgrade_seed_install_root(install_root, previous_version="1.2.0")
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    result = upgrade_module.perform_upgrade(
        data_dir,
        install_root=install_root,
        target_version="bundle-v1.2.0",
        skip_backup=True,
        fetch=_upgrade_fetch_seam(release_fixture),
        boot=lambda boot_argv, *, api_port: 0,
    )
    assert result.snapshot == snapshot_dir
    marker = json.loads((data_dir / upgrade_module.UPGRADE_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["pre_upgrade_snapshot"] == str(snapshot_dir)


def test_skip_backup_with_unresolvable_heads_refuses_blind(tmp_path, monkeypatch, patched_trust_store):
    """Finding 6: a skip-backup run whose live probe AND the snapshot read
    "unknown" REFUSES - never a silent 'unknown == known' pass-through.

    The refusal now comes from the STRICTER recovery-point guard: with the live
    heads unreadable and a snapshot that records none, ``--skip-backup`` has no
    snapshot of the CURRENT schema and is refused before the downgrade check
    runs at all. The blind downgrade refusal itself is pinned directly by
    ``test_check_no_downgrade_never_passes_unknown_through``.
    """
    if os.name != "posix":
        pytest.skip("posix symlinks only (TODO(P3) windows seam)")
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda _root: None)
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    monkeypatch.setattr(upgrade_module, "live_database_revisions", lambda _data_dir: ["unknown"])
    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _seed_verified_snapshot(data_dir)  # no schema_heads -> the snapshot cannot answer either
    _upgrade_seed_install_root(install_root, previous_version="1.2.0")
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)
    with pytest.raises(upgrade_module.UpgradeError, match="Refusing --skip-backup: no verified pre-upgrade snapshot"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            skip_backup=True,
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=lambda boot_argv, *, api_port: 0,
        )


def test_prune_versions_never_deletes_the_resolved_current_after_swap(tmp_path):
    """Finding 9: post-swap, `current` is RE-RESOLVED at prune time and its
    (new) target never deleted - even when the pre-swap bookkeeping names a
    different dir AND the new target is old enough to fall outside retention."""
    if os.name != "posix":
        pytest.skip("posix symlinks only (TODO(P3) windows seam)")
    install_root = tmp_path
    versions = install_root / "versions"
    versions.mkdir()
    for name in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "0.9.9"):
        (versions / name).mkdir()
    stale_bookkeeping = versions / "1.0.0"  # PRE-swap incumbent (state.json heir)
    current_link = install_root / "current"
    current_link.symlink_to("versions/1.0.0")
    # ...then the swap re-points it (exactly as perform_upgrade does) - the
    # re-run/older-version dir sorts BELOW the retention bound:
    current_link.unlink()
    current_link.symlink_to("versions/0.9.9")
    pruned = upgrade_module.prune_versions(install_root, current_target=stale_bookkeeping)
    assert current_link.resolve(strict=True) == (versions / "0.9.9").resolve(strict=True)
    assert (versions / "0.9.9").is_dir(), "retention must never delete the dir `current` now serves (post-swap resolution)"
    assert "0.9.9" not in pruned
    assert "1.0.0" not in pruned


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_reupgrade_of_the_same_version_keeps_the_prior_bytes_for_restore(tmp_path, monkeypatch, patched_trust_store):
    """Finding 13: a re-run over the SAME version keeps the old binary at
    versions/<v>.prev-<ts>; the printed restore command then points at the
    SURVIVING dir, never at the fresh copy."""
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda _root: None)
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})

    def _dump(data_dir, *, bin_dir=None, output_dir=None, release=None, target_heads=None, target_bundle=None):
        return _upgrade_dump_seam(data_dir)(data_dir)

    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump)
    data_dir = tmp_path / "data"
    install_root = tmp_path / "install-root"
    _upgrade_seed_data_dir(data_dir)
    _upgrade_seed_install_root(install_root, previous_version="1.2.0")
    staging = tmp_path / "releases"
    staging.mkdir()
    release_fixture = _upgrade_release_fixture(staging)

    def _poisoned(boot_argv, *, api_port):
        raise upgrade_module.UpgradeError("the re-run boot FAILED at the health gate")

    with pytest.raises(upgrade_module.UpgradeError) as caught:
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=_poisoned,
        )
    refusal = str(caught.value)
    survivors = [entry.name for entry in (install_root / "versions").iterdir() if ".prev-" in entry.name]
    assert survivors, "the prior same-version bytes must survive the re-run"
    restore_line = _upgrade_restore_head(refusal)
    assert restore_line.startswith(f"ln -sfn versions/{survivors[0]}")
    assert not restore_line.startswith("ln -sfn versions/1.2.0 ")


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_run_boot_timeout_kills_the_whole_process_group():
    """Finding 11 (teardown half): a timed-out boot child is terminated
    WITH its group - the bundled service children are never orphaned."""
    import time as time_module

    child_argv = ["/bin/sh", "-c", "sleep 1 & wait; exec sleep 30"]
    started = time_module.monotonic()
    with pytest.raises(upgrade_module.UpgradeError, match="health"):
        upgrade_module.run_boot(child_argv, api_port=1, timeout=1.0, poll_interval=0.1)
    elapsed = time_module.monotonic() - started
    assert elapsed < 30, "the teardown must never hang on an undrained child"


def test_run_boot_failing_child_reports_clean_upgrade_error(tmp_path):
    """A child that exits immediately produces a clean UpgradeError (and
    the group teardown tolerates an already-dead child)."""
    if os.name != "posix":
        pytest.skip("POSIX-only boot argv")
    failing = tmp_path / "failing-launcher"
    failing.write_text("#!/bin/sh\necho boom >&2\nexit 1\n", encoding="utf-8")
    failing.chmod(0o755)
    with pytest.raises(upgrade_module.UpgradeError, match="did not reach a healthy /healthz"):
        upgrade_module.run_boot([str(failing), "start"], api_port=1, timeout=1.0, poll_interval=0.05)


# ---------------------------------------------------------------------------
# Coverage-raising additions — pure-function / platform-independent branches
# ---------------------------------------------------------------------------


class TestDecredentialUrl:
    def test_no_password_returns_original(self):
        url = "postgresql://user@host:5432/farna_control"
        result, pwd = upgrade_module._decredential_url(url)
        assert result == url
        assert pwd is None

    def test_with_password_strips_from_url(self):
        url = "postgresql://modulo:secret123@host:5432/farna_control"
        result, pwd = upgrade_module._decredential_url(url)
        assert "secret123" not in result
        assert pwd == "secret123"
        assert "modulo@" in result

    def test_with_password_and_port(self):
        url = "postgresql://modulo:p%40ss@host:15432/farna_control"
        result, pwd = upgrade_module._decredential_url(url)
        assert pwd == "p@ss"
        assert ":15432" in result

    def test_no_username_with_password(self):
        url = "postgresql://:secret@127.0.0.1:5432/farna_control"
        result, pwd = upgrade_module._decredential_url(url)
        assert pwd == "secret"
        assert "127.0.0.1" in result


class TestStripBundlePrefix:
    def test_bundle_v_prefix(self):
        assert upgrade_module._strip_bundle_prefix("bundle-v1.2.0") == "1.2.0"

    def test_v_prefix(self):
        assert upgrade_module._strip_bundle_prefix("v1.2.0") == "1.2.0"

    def test_bare_version(self):
        assert upgrade_module._strip_bundle_prefix("1.2.0") == "1.2.0"


class TestVersionSortKey:
    def test_non_numeric_chunks(self):
        result = upgrade_module._version_sort_key("abc.def.ghi")
        assert result == (-1, -1, -1)

    def test_partial_numeric(self):
        result = upgrade_module._version_sort_key("1.beta.3")
        assert result == (1, -1, 3)

    def test_two_parts(self):
        result = upgrade_module._version_sort_key("1.2")
        assert result == (1, 2, 0)


class TestWritePrivateJson:
    def test_writes_fsynced_json(self, tmp_path):
        path = tmp_path / "test.json"
        payload = {"key": "value", "number": 42}
        upgrade_module._write_private_json(path, payload)
        assert path.exists()
        import json

        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert loaded == payload
        if os.name == "posix":
            assert (path.stat().st_mode & 0o777) == 0o600
        assert list(tmp_path.iterdir()) == [path]

    def test_a_failed_write_leaves_the_existing_marker_intact_and_no_temp_file(self, tmp_path):
        path = tmp_path / "test.json"
        path.write_text('{"old": true}', encoding="utf-8")
        with pytest.raises(TypeError):
            upgrade_module._write_private_json(path, {"bad": object()})
        assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
        assert list(tmp_path.iterdir()) == [path]

    def test_fsyncs_the_parent_directory_after_the_rename_on_posix(self, tmp_path, monkeypatch):
        opened: list[tuple[int, str]] = []
        synced: list[int] = []
        real_open = os.open
        real_fsync = os.fsync

        def _tracking_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            fd = real_open(path, flags, *args, **kwargs)
            opened.append((fd, str(path)))
            return fd

        def _tracking_fsync(fd: int) -> None:
            synced.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(upgrade_module.os, "open", _tracking_open)
        monkeypatch.setattr(upgrade_module.os, "fsync", _tracking_fsync)
        path = tmp_path / "marker.json"
        upgrade_module._write_private_json(path, {"state": "intent"})
        directory_fds = {fd for fd, opened_path in opened if opened_path == str(tmp_path)}
        assert directory_fds
        assert directory_fds <= set(synced)

    def test_skips_the_parent_directory_fsync_off_posix(self, tmp_path, monkeypatch):
        opened: list[str] = []
        real_open = os.open

        class _WindowsOs:
            name = "nt"

            def __getattr__(self, attr: str) -> Any:
                return getattr(os, attr)

            def open(self, path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                opened.append(str(path))
                return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(upgrade_module, "os", _WindowsOs())
        path = tmp_path / "marker.json"
        upgrade_module._write_private_json(path, {"state": "intent"})
        assert json.loads(path.read_text(encoding="utf-8")) == {"state": "intent"}
        assert str(tmp_path) not in opened
        assert list(tmp_path.iterdir()) == [path]


class TestHostArch:
    def test_returns_amd64_for_x86_64(self):
        with patch("platform.machine", return_value="x86_64"):
            assert upgrade_module._host_arch() == "amd64"

    def test_returns_arm64_for_aarch64(self):
        with patch("platform.machine", return_value="aarch64"):
            assert upgrade_module._host_arch() == "arm64"

    def test_returns_arm64_for_arm64(self):
        with patch("platform.machine", return_value="arm64"):
            assert upgrade_module._host_arch() == "arm64"

    @pytest.mark.parametrize("machine", ["unknown", "riscv64", "mips64"])
    def test_rejects_unknown_architecture(self, machine):
        with (
            patch("platform.machine", return_value=machine),
            pytest.raises(UpgradeError, match=f"unsupported host architecture '{machine}'"),
        ):
            upgrade_module._host_arch()


class TestTempOwnerPid:
    def test_no_match(self):
        assert upgrade_module._temp_owner_pid("some-file") is None

    def test_with_pid_suffix(self):
        assert upgrade_module._temp_owner_pid(".current.new.12345") == 12345


class TestDefaultInstallRoot:
    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", "/custom/path")
        assert upgrade_module.default_install_root() == Path("/custom/path")

    def test_env_expands_user(self, monkeypatch):
        monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", "~/my-modulo")
        result = upgrade_module.default_install_root()
        assert str(result).endswith("my-modulo")

    def test_defaults_to_the_install_sh_root(self, monkeypatch, tmp_path):
        """The Python default must stay equal to install.sh's own default.

        FAR-2571 renamed the native install root; a mismatch here made
        `farna-control upgrade` resolve the pre-rebrand root and fail with
        "no native install to upgrade" on every fresh or migrated install.
        """
        monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
        monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        assert upgrade_module.default_install_root() == home / ".local" / "opt" / "farna-control"

        install_sh = Path(__file__).resolve().parents[4] / "scripts" / "install.sh"
        assert "${HOME}/.local/opt/farna-control" in install_sh.read_text(encoding="utf-8")


class TestResolvePgBinDir:
    def test_explicit_bin_dir(self):
        explicit = Path("/explicit/bin")
        assert upgrade_module._resolve_pg_bin_dir(explicit) == explicit

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("FARNA_CONTROL_BUNDLED_BIN_DIR", "/env/bin")
        assert upgrade_module._resolve_pg_bin_dir(None) == Path("/env/bin")

    def test_default_prefix(self, monkeypatch):
        monkeypatch.delenv("FARNA_CONTROL_BUNDLED_BIN_DIR", raising=False)
        result = upgrade_module._resolve_pg_bin_dir(None)
        assert result == Path(sys.prefix) / "bundled" / "bin"


class TestWriteUpgradeMarker:
    def test_writes_marker_with_snapshot(self, tmp_path):
        snapshot = tmp_path / "snapshot-dir"
        path = upgrade_module.write_upgrade_marker(
            tmp_path,
            previous_version="1.0.0",
            version="1.1.0",
            pre_upgrade_snapshot=snapshot,
            upgraded_at=1234567890.0,
        )
        assert path.exists()
        marker = json.loads(path.read_text(encoding="utf-8"))
        assert marker["schema_version"] == upgrade_module.UPGRADE_MARKER_SCHEMA_VERSION
        assert marker["previous_version"] == "1.0.0"
        assert marker["target_version"] == "1.1.0"
        assert marker["pre_upgrade_snapshot"] == str(snapshot)

    def test_writes_marker_without_snapshot(self, tmp_path):
        path = upgrade_module.write_upgrade_marker(
            tmp_path,
            previous_version="1.0.0",
            version="1.1.0",
            pre_upgrade_snapshot=None,
            upgraded_at=1234567890.0,
        )
        marker = json.loads(path.read_text(encoding="utf-8"))
        assert marker["pre_upgrade_snapshot"] is None


class TestRestoreGuidance:
    def test_no_snapshot(self, tmp_path):
        result = upgrade_module.restore_guidance(
            snapshot=None,
            previous_version="1.0.0",
            install_root=tmp_path,
            data_dir=tmp_path / "data",
        )
        assert "NO automatic restore" in result
        assert "ln -sfn versions/1.0.0" in result

    def test_with_snapshot(self, tmp_path):
        snapshot = tmp_path / "snapshot"
        result = upgrade_module.restore_guidance(
            snapshot=snapshot,
            previous_version="1.0.0",
            install_root=tmp_path,
            data_dir=tmp_path / "data",
        )
        assert str(snapshot) in result
        assert "farna-control restore" in result

    def test_with_prior_link_target(self, tmp_path):
        result = upgrade_module.restore_guidance(
            snapshot=None,
            previous_version="1.1.0",
            install_root=tmp_path,
            data_dir=tmp_path / "data",
            prior_link_target="1.0.0",
        )
        assert "ln -sfn versions/1.0.0" in result
        assert "1.1.0" not in result.split("ln -sfn")[1]

    def test_the_emitted_restore_command_is_copy_pasteable_on_a_native_install(self, tmp_path):
        """FAR-2667: a native operator's shell has no DATABASE_ADMIN_URL.

        The command must name the data dir only — the restore resolves the
        bundled cluster from that dir's own config.env — and must never carry a
        shell variable the native shell cannot expand.
        """
        data_dir = tmp_path / "data"
        result = upgrade_module.restore_guidance(
            snapshot=tmp_path / "snapshot",
            previous_version="1.0.0",
            install_root=tmp_path,
            data_dir=data_dir,
        )
        restore_line = result.split("Exact manual restore command:")[1].strip()
        assert f"farna-control restore {tmp_path / 'snapshot'} --data-dir {data_dir} --yes" in restore_line
        assert "--db-url" not in restore_line
        assert "$" not in restore_line


class TestAssertNotHeldWindows:
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows branch only")
    def test_windows_refuses_with_holder(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        lock_path = data_dir.parent / (data_dir.name + ".lock")
        lock_path.write_text(json.dumps({"pid": 12345, "mode": "serve", "acquired_at": 0.0}), encoding="utf-8")
        with pytest.raises(UpgradeError, match=r"TODO\(P3\)"):
            upgrade_module.assert_not_held(data_dir)


class TestAtomicSymlinkSwapWindows:
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows branch only")
    def test_windows_raises(self):
        with pytest.raises(UpgradeError, match="POSIX-only"):
            upgrade_module.atomic_symlink_swap(Path("/fake/link"), "target")


class TestCheckPgMajor:
    def test_empty_version_refuses(self, tmp_path):
        with pytest.raises(UpgradeError, match="no USABLE postgres version"):
            upgrade_module._check_pg_major({"postgres": ""}, tmp_path)

    def test_invalid_version_refuses(self, tmp_path):
        with pytest.raises(UpgradeError, match="no USABLE postgres version"):
            upgrade_module._check_pg_major({"postgres": "not-a-version"}, tmp_path)

    def test_no_pg_version_file_refuses(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        with pytest.raises(UpgradeError, match="no initialised bundled cluster"):
            upgrade_module._check_pg_major({"postgres": "16.1"}, data_dir)

    def test_major_mismatch_refuses(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")
        with pytest.raises(UpgradeError, match="major mismatch"):
            upgrade_module._check_pg_major({"postgres": "17.0"}, data_dir)

    def test_major_match_passes(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")
        assert upgrade_module._check_pg_major({"postgres": "16.10"}, data_dir) is None

    def test_pg_version_read_error(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        version_file = pgdata / "PG_VERSION"
        version_file.write_text("16\n", encoding="utf-8")
        with (
            patch.object(Path, "read_text", side_effect=OSError("permission denied")),
            pytest.raises(UpgradeError, match="cannot read"),
        ):
            upgrade_module._check_pg_major({"postgres": "16.1"}, data_dir)


class TestCheckNoDowngradeExtended:
    def test_readable_ahead_reports_skew_without_refusing(self, tmp_path, monkeypatch, caplog):
        """ADR 072 Decision 1: readable skew is reported, never refused."""
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"abc123"})
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        snapshot_dir = tmp_path / "snap"
        snapshot_dir.mkdir()
        (snapshot_dir / "backup-info.json").write_text(json.dumps({"schema_versions": ["abc123", "future_head"]}), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
            assert upgrade_module.check_no_downgrade(["unknown"], snapshot_dir, bundle_dir) is None
        assert any("upgrade.skew_reported" in record.getMessage() for record in caplog.records)

    def test_matching_heads_passes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"abc123"})
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        assert upgrade_module.check_no_downgrade(["abc123"], None, bundle_dir) is None

    def test_empty_db_heads_with_snapshot_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"abc123"})
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        snapshot_dir = tmp_path / "snap"
        snapshot_dir.mkdir()
        (snapshot_dir / "backup-info.json").write_text(json.dumps({"schema_versions": ["abc123"]}), encoding="utf-8")
        assert upgrade_module.check_no_downgrade([], snapshot_dir, bundle_dir) is None

    def test_an_unreadable_target_tree_is_undecidable_not_a_downgrade(self, tmp_path, caplog):
        """MAJOR: no target revisions must not fabricate a DOWNGRADE refusal.

        With an empty target set every live revision compares as "ahead", so the
        pre-fix code refused a LEGITIMATE install with the DOWNGRADE message and
        never reached the snapshot. `_pending_for_target` already treats the same
        unreadable bundle as undecidable and takes the snapshot; the guard must
        agree - undecidable means proceed, logged.

        The bundle here has no migrations tree at all, which is also the shape
        when `walk_revisions` throws on a migration the old runtime cannot parse
        (`_bundle_alembic_revisions` returns an empty set for both).
        """
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
            assert upgrade_module.check_no_downgrade(["abc123"], None, bundle_dir) is None
            # The pre-snapshot report shares the decision, so it must agree.
            assert upgrade_module._report_live_skew(["abc123"], bundle_dir) is None

        undecidable = [record.getMessage() for record in caplog.records if "downgrade_check_undecidable" in record.getMessage()]
        assert undecidable

    def test_report_skew_logs_a_real_release_distance(self, tmp_path, monkeypatch, caplog):
        """The launcher preflight reports distance through the shared function."""
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"0378_hitl_claims_pending_expiry_redrive"})
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
            upgrade_module.check_no_downgrade(["0378_hitl_claims_pending_expiry_redrive"], None, bundle_dir, target_release="0.4.9")
        messages = "\n".join(record.getMessage() for record in caplog.records)
        assert "direction=ahead" in messages
        assert "releases_apart=1" in messages


class TestSnapshotSchemaVersions:
    def test_no_file_returns_empty(self, tmp_path):
        result = upgrade_module._snapshot_schema_versions(tmp_path / "nonexistent")
        assert result == []

    def test_bad_json_raises(self, tmp_path):
        snap_dir = tmp_path / "snap"
        snap_dir.mkdir()
        (snap_dir / "backup-info.json").write_text("not-json", encoding="utf-8")
        with pytest.raises(UpgradeError, match="cannot read"):
            upgrade_module._snapshot_schema_versions(snap_dir)

    def test_non_list_versions_returns_empty(self, tmp_path):
        snap_dir = tmp_path / "snap"
        snap_dir.mkdir()
        (snap_dir / "backup-info.json").write_text(json.dumps({"schema_versions": "not-a-list"}), encoding="utf-8")
        assert not upgrade_module._snapshot_schema_versions(snap_dir)

    def test_valid_versions(self, tmp_path):
        snap_dir = tmp_path / "snap"
        snap_dir.mkdir()
        (snap_dir / "backup-info.json").write_text(json.dumps({"schema_versions": ["head1", "head2"]}), encoding="utf-8")
        assert upgrade_module._snapshot_schema_versions(snap_dir) == ["head1", "head2"]


class TestPriorPgBin:
    def test_missing_raises(self, tmp_path):
        version_dir = tmp_path / "version"
        version_dir.mkdir()
        with pytest.raises(UpgradeError, match="no pg/ binaries"):
            upgrade_module._prior_pg_bin(version_dir)

    def test_existing_returns_path(self, tmp_path):
        version_dir = tmp_path / "version"
        pg_bin = version_dir / "pg" / "bin"
        pg_bin.mkdir(parents=True)
        assert upgrade_module._prior_pg_bin(version_dir) == pg_bin


class TestBundledBootArgv:
    def test_missing_launcher_raises(self, tmp_path):
        install_root = tmp_path / "install"
        version_dir = install_root / "versions" / "1.0.0"
        version_dir.mkdir(parents=True)
        (install_root / "current").symlink_to("versions/1.0.0") if os.name == "posix" else None
        with pytest.raises(UpgradeError, match="no launcher hook"):
            upgrade_module._bundled_boot_argv(install_root, tmp_path / "data")


class TestQuantifiedDiskPreflight:
    def test_sufficient_disk_passes(self, tmp_path):
        tarball = tmp_path / "bundle.tar.gz"
        tarball.write_bytes(b"x" * 100)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        (pgdata / "file.bin").write_bytes(b"y" * 50)
        assert upgrade_module._quantified_disk_preflight(tarball, data_dir) is None

    def test_insufficient_disk_refuses(self, tmp_path):
        tarball = tmp_path / "bundle.tar.gz"
        tarball.write_bytes(b"x" * 100)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        with (
            patch.object(upgrade_module.shutil, "disk_usage", return_value=type("DU", (), {"free": 0})()),
            pytest.raises(UpgradeError, match="Insufficient disk"),
        ):
            upgrade_module._quantified_disk_preflight(tarball, data_dir)

    def test_pgdata_measure_error_refuses(self, tmp_path):
        tarball = tmp_path / "bundle.tar.gz"
        tarball.write_bytes(b"x" * 100)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        pgdata = data_dir / "pgdata"
        pgdata.mkdir()
        with (
            patch.object(Path, "rglob", side_effect=OSError("denied")),
            pytest.raises(UpgradeError, match="cannot measure"),
        ):
            upgrade_module._quantified_disk_preflight(tarball, data_dir)


class TestMoveIntoPlace:
    def test_replaces_existing_version(self, tmp_path):
        install_root = tmp_path / "install"
        versions = install_root / "versions"
        versions.mkdir(parents=True)
        old_dir = versions / "1.0.0"
        old_dir.mkdir()
        (old_dir / "old.txt").write_text("old", encoding="utf-8")
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        (bundle_dir / "new.txt").write_text("new", encoding="utf-8")
        target, prior = upgrade_module._move_into_place(bundle_dir, install_root, "1.0.0")
        assert target.is_dir()
        assert (target / "new.txt").read_text(encoding="utf-8") == "new"
        assert prior is not None
        assert ".prev-" in prior.name

    def test_fresh_install(self, tmp_path):
        install_root = tmp_path / "install"
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        (bundle_dir / "file.txt").write_text("data", encoding="utf-8")
        target, prior = upgrade_module._move_into_place(bundle_dir, install_root, "1.0.0")
        assert target.is_dir()
        assert (target / "file.txt").read_text(encoding="utf-8") == "data"
        assert prior is None


class TestResolveCurrentTarget:
    def test_no_symlink_raises(self, tmp_path):
        install_root = tmp_path / "install"
        install_root.mkdir()
        with pytest.raises(UpgradeError, match="no native install"):
            upgrade_module._resolve_current_target(install_root)

    def test_resolves_to_non_dir_raises(self, tmp_path):
        install_root = tmp_path / "install"
        install_root.mkdir()
        file_target = install_root / "versions" / "1.0.0.txt"
        file_target.parent.mkdir(parents=True)
        file_target.write_text("not a dir", encoding="utf-8")
        current = install_root / "current"
        if os.name == "posix":
            current.symlink_to(str(file_target))
            with pytest.raises(UpgradeError, match="non-directory"):
                upgrade_module._resolve_current_target(install_root)


class TestAssertUpgradePlatform:
    def test_windows_raises(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(UpgradeError, match="Windows"):
            upgrade_module.assert_upgrade_platform()

    def test_darwin_fails_closed_until_artifact_is_published(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        with pytest.raises(UpgradeError, match="macOS native artifact is not yet published"):
            upgrade_module.assert_upgrade_platform()

    def test_linux_does_not_raise(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        upgrade_module.assert_upgrade_platform()


def test_installer_uses_portable_commands_and_fails_closed_for_darwin():
    install_script = Path(__file__).resolve().parents[4] / "scripts" / "install.sh"
    source = install_script.read_text(encoding="utf-8")
    assert "base64 -D" in source
    assert "base64 -d" in source
    assert 'cp -- "${FROM_FILE}"' not in source
    assert "this Linux installer cannot install the macOS arm64 artifact" in source
    assert "scripts/macos/install.sh" in source


def _usable_bash_or_skip() -> str:
    """Return an executable bash, not Windows' WSL launcher stub."""
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        pytest.skip("bash is required for installer shell-verifier tests")
    try:
        probe = subprocess.run(  # noqa: S603 - resolved bash executable and fixed command
            [bash_bin, "-c", "true"],
            capture_output=True,
            check=False,
            timeout=10,
        )
    except OSError as exc:
        pytest.skip(f"bash is not usable for installer shell-verifier tests: {exc}")
    except subprocess.TimeoutExpired:
        pytest.skip("bash is not usable for installer shell-verifier tests: trivial command timed out")
    if probe.returncode != 0:
        pytest.skip(f"bash is not usable for installer shell-verifier tests: `bash -c true` exited {probe.returncode}")
    return bash_bin


def _usable_tar_or_skip() -> str:
    """Return a tar that can read host-absolute paths.

    The installer is a POSIX shell script, so these probes need a working
    ``tar``. Git for Windows puts its MSYS ``tar`` first on ``PATH`` inside a
    git hook, and that tar reads ``C:\\...`` as ``host:path`` ("Cannot connect
    to C") — so probe the round trip rather than trusting ``shutil.which``.
    """
    tar_bin = shutil.which("tar")
    if tar_bin is None:
        pytest.skip("tar is required for installer shell-verifier tests")
    with tempfile.TemporaryDirectory() as scratch:
        scratch_path = Path(scratch)
        payload = scratch_path / "payload"
        payload.mkdir()
        (payload / "probe.txt").write_text("probe", encoding="utf-8")
        archive = scratch_path / "probe.tar.gz"
        try:
            created = subprocess.run(  # noqa: S603 - resolved tar executable and test-owned paths
                [tar_bin, "-czf", str(archive), "-C", str(scratch_path), "payload"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if created.returncode != 0:
                pytest.skip(f"tar is not usable for installer shell-verifier tests: creating an archive at a host-absolute path failed: {created.stderr.strip()}")
            extract_root = scratch_path / "extract"
            extract_root.mkdir()
            extracted = subprocess.run(  # noqa: S603 - resolved tar executable and test-owned paths
                [tar_bin, "-xzf", str(archive), "-C", str(extract_root)],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            pytest.skip(f"tar is not usable for installer shell-verifier tests: {exc}")
        if extracted.returncode != 0 or not (extract_root / "payload" / "probe.txt").is_file():
            pytest.skip(f"tar is not usable for installer shell-verifier tests: extracting an archive at a host-absolute path failed: {extracted.stderr.strip()}")
    return tar_bin


def _installer_probe(
    tmp_path: Path,
    archive_name: str,
    root_name: str,
    *,
    bypass_manifest: bool = False,
    legacy_shim: Path | None = None,
    extra_top_level: str | None = None,
    symlinked_checksum_parent: bool = False,
) -> subprocess.CompletedProcess[str]:
    install_script = Path(__file__).resolve().parents[4] / "scripts" / "install.sh"
    if bypass_manifest:
        install_script = tmp_path / "install.sh"
        source = Path(__file__).resolve().parents[4] / "scripts" / "install.sh"
        install_script.write_text(
            source.read_text(encoding="utf-8").replace(
                'verify_shipped_manifest "${manifest_file}" "${signature_file}" "${FROM_FILE}" "bundle-v${VERSION_NUM}"',
                ": # test bypass: exercise archive extraction gate",
            ),
            encoding="utf-8",
        )
        install_script.chmod(0o755)
    archive = tmp_path / archive_name
    source_root = tmp_path / root_name
    source_root.mkdir()
    if symlinked_checksum_parent:
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        real_parent = tmp_path / "real-parent"
        real_parent.mkdir()
        artifact = real_parent / "artifact.txt"
        artifact.write_text("artifact", encoding="utf-8")
        (source_root / "nested").symlink_to(real_parent, target_is_directory=True)
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        (source_root / "SHA256SUMS").write_text(f"{digest}  nested/artifact.txt\n", encoding="utf-8")
    else:
        (source_root / "SHA256SUMS").write_text("", encoding="utf-8")
    tar_bin = _usable_tar_or_skip()
    bash_bin = _usable_bash_or_skip()
    archive_entries = [root_name]
    if extra_top_level is not None:
        extra = tmp_path / extra_top_level
        if extra_top_level.startswith("."):
            extra.write_text("unexpected", encoding="utf-8")
        else:
            extra.mkdir()
        archive_entries.append(extra_top_level)
    subprocess.run(  # noqa: S603 - resolved system tar and test-owned paths
        [tar_bin, "-czf", str(archive), "-C", str(tmp_path), *archive_entries], check=True, timeout=30
    )
    env = {**os.environ, "HOME": str(tmp_path / "home"), "FARNA_CONTROL_INSTALL_ROOT": str(tmp_path / "install")}
    if legacy_shim is not None:
        env["FARNA_CONTROL_LEGACY_SHIM_PATH"] = str(legacy_shim)
    if bypass_manifest:
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        (tmp_path / "RELEASE_MANIFEST.json").write_text(
            json.dumps({"release": "bundle-v1.2.3", "artifacts": [{"name": archive.name, "sha256": digest}]}),
            encoding="utf-8",
        )
        (tmp_path / "RELEASE_MANIFEST.json.sig").write_text('{"key_id":"modulo-2026-a","signature":"' + "0" * 128 + '"}', encoding="utf-8")
        stub_bin = tmp_path / "bin"
        stub_bin.mkdir()
        openssl_stub = stub_bin / "openssl"
        openssl_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        openssl_stub.chmod(0o755)
        env.update({"PATH": f"{stub_bin}:{os.environ['PATH']}", "TRUST_KEY_CURRENT_B64": "AA=="})
    return subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [bash_bin, str(install_script), "--from-file", str(archive)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


# POSIX-only (this module is mixed): the tests below execute the shipped shell
# script for real, so each carries ``pytest.mark.posix_only``. The gate that skips
# them on Windows lives in ``backend/tests/conftest.py``; the module's remaining
# tests assert on workflow/file text and still run on Windows.
@pytest.mark.posix_only
def test_installer_rejects_linux_host_with_darwin_archive(tmp_path: Path) -> None:
    result = _installer_probe(tmp_path, "farna-control-1.2.3-darwin-amd64.tar.gz", "farna-control-1.2.3-darwin-amd64")
    assert result.returncode != 0
    assert "archive OS 'darwin' does not match detected host OS 'linux'" in result.stderr


@pytest.mark.posix_only
def test_installer_accepts_linux_archive_shape_before_manifest_gate(tmp_path: Path) -> None:
    result = _installer_probe(tmp_path, "farna-control-1.2.3-linux-amd64.tar.gz", "farna-control-1.2.3-linux-amd64")
    assert result.returncode != 0
    assert "SIGNED release manifest must sit beside the tarball" in result.stderr
    assert "archive OS 'linux' does not match" not in result.stderr
    assert "archive top-level directory" not in result.stderr


@pytest.mark.posix_only
def test_installer_accepts_legacy_modulo_archive_shape(tmp_path: Path) -> None:
    """The N-1 upgrade leg installs a pre-rebrand ``modulo-`` archive."""
    result = _installer_probe(tmp_path, "modulo-1.2.3-linux-amd64.tar.gz", "modulo-1.2.3-linux-amd64")
    assert result.returncode != 0
    assert "SIGNED release manifest must sit beside the tarball" in result.stderr
    assert "cannot parse archive name" not in result.stderr
    assert "archive OS 'linux' does not match" not in result.stderr


@pytest.mark.posix_only
def test_installer_rejects_mismatched_archive_root_before_install_mutation(tmp_path: Path) -> None:
    result = _installer_probe(tmp_path, "farna-control-1.2.3-linux-amd64.tar.gz", "unexpected-root", bypass_manifest=True)
    assert result.returncode != 0
    assert "archive top-level directory 'unexpected-root' does not match archive identity" in result.stderr
    assert not (tmp_path / "install").exists()


@pytest.mark.posix_only
def test_installer_rejects_hidden_top_level_entry_before_install_mutation(tmp_path: Path) -> None:
    result = _installer_probe(
        tmp_path,
        "farna-control-1.2.3-linux-amd64.tar.gz",
        "farna-control-1.2.3-linux-amd64",
        bypass_manifest=True,
        extra_top_level=".hidden",
    )
    assert result.returncode != 0
    assert "unexpected archive layout" in result.stderr
    assert not (tmp_path / "install").exists()


def test_installer_rejects_symlinked_checksum_parent_before_install_mutation(tmp_path: Path) -> None:
    result = _installer_probe(
        tmp_path,
        "farna-control-1.2.3-linux-amd64.tar.gz",
        "farna-control-1.2.3-linux-amd64",
        bypass_manifest=True,
        symlinked_checksum_parent=True,
    )
    assert result.returncode != 0
    assert "unsafe or missing artifact path 'nested/artifact.txt'" in result.stderr
    assert not (tmp_path / "install").exists()


@pytest.mark.parametrize("listed_name", ["foo\\bar", "C:relative/artifact.txt", "C:\\foo", "C:/foo", "\\\\server\\share"])
@pytest.mark.posix_only
def test_shell_checksum_verifier_rejects_windows_manifest_paths_before_filesystem_access(tmp_path: Path, listed_name: str) -> None:
    """The shell verifier must enforce Python's Windows-path policy itself.

    The extracted function is run with a deliberately nonexistent bundle root.
    A rejection mentioning the unsafe manifest path proves validation happens
    before the final ``SHA256SUMS`` redirect or any artifact lookup.
    """
    source = (Path(__file__).resolve().parents[4] / "scripts" / "install.sh").read_text(encoding="utf-8")
    function_start = source.index("verify_sums_in_dir() {")
    function_end = source.index("\n\nvalidate_legacy_shim_collision()", function_start)
    verifier = source[function_start:function_end]
    sums_dir = tmp_path / "bundle"
    sums_dir.mkdir()
    manifest = sums_dir / "SHA256SUMS"
    manifest.write_text(f"{'a' * 64}  {listed_name}\n", encoding="utf-8")
    harness = tmp_path / "verify.sh"
    harness.write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\ndie() {{ printf 'ERROR: %b\\n' \"$*\" >&2; exit 1; }}\nsha256_of() {{ die 'sha256_of must not be reached'; }}\n{verifier}\nverify_sums_in_dir {shlex.quote(str(sums_dir))}\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    bash_bin = _usable_bash_or_skip()
    result = subprocess.run(  # noqa: S603 - resolved bash and test-owned harness
        [bash_bin, str(harness)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode != 0
    assert "unsafe artifact path" in result.stderr
    assert "sha256_of must not be reached" not in result.stderr
    assert "No such file" not in result.stderr


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("listed_name", "relative_path"),
    [("./VERSION", "VERSION"), ("./backend/nested/payload.txt", "backend/nested/payload.txt")],
)
def test_shell_checksum_verifier_accepts_native_bundle_leading_dot_paths(tmp_path: Path, listed_name: str, relative_path: str) -> None:
    """A single leading ``./`` is accepted for root and nested bundle files."""
    source = (Path(__file__).resolve().parents[4] / "scripts" / "install.sh").read_text(encoding="utf-8")
    function_start = source.index("verify_sums_in_dir() {")
    function_end = source.index("\n\nvalidate_legacy_shim_collision()", function_start)
    verifier = source[function_start:function_end]
    sums_dir = tmp_path / "bundle"
    artifact = sums_dir / relative_path
    artifact.parent.mkdir(parents=True)
    artifact.write_text("bundle payload\n", encoding="utf-8")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    (sums_dir / "SHA256SUMS").write_text(f"{digest}  {listed_name}\n", encoding="utf-8")
    harness = tmp_path / "verify.sh"
    harness.write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\ndie() {{ printf 'ERROR: %b\\n' \"$*\" >&2; exit 1; }}\nsha256_of() {{ sha256sum \"$1\" | awk '{{print $1}}'; }}\n{verifier}\nverify_sums_in_dir {shlex.quote(str(sums_dir))}\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    bash_bin = shutil.which("bash")
    assert bash_bin is not None
    result = subprocess.run(  # noqa: S603 - resolved bash and test-owned harness
        [bash_bin, str(harness)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr


def test_installer_rejects_legacy_shim_before_install_root_mutation(tmp_path: Path) -> None:
    legacy_shim = tmp_path / "legacy-modulo"
    legacy_shim.write_text("legacy", encoding="utf-8")
    install_root = tmp_path / "install"
    current = install_root / "current"
    result = _installer_probe(
        tmp_path,
        "farna-control-1.2.3-linux-amd64.tar.gz",
        "farna-control-1.2.3-linux-amd64",
        bypass_manifest=True,
        legacy_shim=legacy_shim,
    )
    # The test seam points the installer at a test-owned legacy path, proving
    # the refusal happens before the bundle is extracted or current is moved.
    assert result.returncode != 0
    assert not install_root.exists()
    assert legacy_shim.read_text(encoding="utf-8") == "legacy"
    assert not current.exists()


def test_host_os(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert upgrade_module._host_os() == "darwin"
    monkeypatch.setattr(sys, "platform", "linux")
    assert upgrade_module._host_os() == "linux"


@pytest.mark.parametrize("machine", ["riscv64", "mips64"])
def test_host_arch_rejects_unknown_architecture(machine):
    with (
        patch("platform.machine", return_value=machine),
        pytest.raises(UpgradeError, match=f"unsupported host architecture '{machine}'"),
    ):
        upgrade_module._host_arch()


def test_extract_rejects_extra_top_level_file(tmp_path):
    import tarfile

    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    (bundle / "SHA256SUMS").write_text("", encoding="utf-8")
    extra = tmp_path / "extra.txt"
    extra.write_text("unexpected", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bundle, arcname=bundle.name)
        handle.add(extra, arcname=extra.name)
    with pytest.raises(UpgradeError, match="exactly one non-symlink top-level directory"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


def test_extract_rejects_symlink_listed_artifact(tmp_path):
    import tarfile

    if os.name != "posix":
        pytest.skip("POSIX symlinks")
    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    target = bundle / "target.txt"
    target.write_text("target", encoding="utf-8")
    (bundle / "artifact.txt").symlink_to("target.txt")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    (bundle / "SHA256SUMS").write_text(f"{digest}  artifact.txt\n", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz", dereference=False) as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)
    with pytest.raises(UpgradeError, match="not a regular file"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


def test_extract_accepts_root_version_and_safe_dot_prefixed_artifact(tmp_path: Path) -> None:
    """A leading ``./`` is safe after canonicalisation when the file exists."""
    import tarfile

    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    version = bundle / "VERSION"
    version.write_text("bundle-v1.2.0\n", encoding="utf-8")
    digest = hashlib.sha256(version.read_bytes()).hexdigest()
    (bundle / "SHA256SUMS").write_text(f"{digest}  ./VERSION\n", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)

    extracted = upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")
    assert (extracted / "VERSION").read_text(encoding="utf-8") == "bundle-v1.2.0\n"

    foo = bundle / "foo"
    foo.write_text("near-match\n", encoding="utf-8")
    foo_digest = hashlib.sha256(foo.read_bytes()).hexdigest()
    (bundle / "SHA256SUMS").write_text(f"{foo_digest}  ./foo\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)
    extracted = upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract-safe")
    assert (extracted / "foo").read_text(encoding="utf-8") == "near-match\n"


def test_extract_rejects_dot_prefixed_malformed_artifact_path(tmp_path: Path) -> None:
    """A genuinely unsafe near-match reaches the path-shape guard."""
    import tarfile

    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    foo = bundle / "foo"
    foo.write_text("near-match\n", encoding="utf-8")
    digest = hashlib.sha256(foo.read_bytes()).hexdigest()
    (bundle / "SHA256SUMS").write_text(f"{digest}  ./.\n", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)

    with pytest.raises(UpgradeError, match="unsafe artifact path"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract-malformed")


def _checksum_archive(tmp_path: Path, listed_name: str, *, symlink_parent: bool = False) -> Path:
    import tarfile

    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    real = bundle / "real"
    real.mkdir()
    payload = real / "payload.txt"
    payload.write_text("payload", encoding="utf-8")
    if symlink_parent:
        (bundle / "linked").symlink_to("real", target_is_directory=True)
    digest = hashlib.sha256(payload.read_bytes()).hexdigest()
    (bundle / "SHA256SUMS").write_text(f"{digest}  {listed_name}\n", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz", dereference=False) as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)
    return archive


def test_extract_rejects_symlinked_checksum_parent(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX symlinks")
    archive = _checksum_archive(tmp_path, "linked/payload.txt", symlink_parent=True)
    with pytest.raises(UpgradeError, match="unsafe artifact path"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


@pytest.mark.parametrize(
    "listed_name",
    ["../VERSION", "./../VERSION", "./VERSION/../VERSION", "./", "./."],
)
def test_extract_rejects_malformed_leading_dot_checksum_paths(tmp_path: Path, listed_name: str) -> None:
    archive = _checksum_archive(tmp_path, listed_name)
    with pytest.raises(UpgradeError, match="unsafe artifact path"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


@pytest.mark.parametrize("listed_name", ["real/../real/payload.txt", "C:relative/payload.txt"])
def test_extract_rejects_explicit_dot_checksum_components(tmp_path: Path, listed_name: str) -> None:
    archive = _checksum_archive(tmp_path, listed_name)
    with pytest.raises(UpgradeError, match="unsafe artifact path"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


def test_resolve_upgrade_assets_rejects_malformed_from_file_name(tmp_path):
    tarball = tmp_path / "farna-control-1.2.0-linux-amd64-extra.tar.gz"
    tarball.write_bytes(b"archive")
    with pytest.raises(UpgradeError, match="name is malformed"):
        upgrade_module._resolve_upgrade_assets(
            from_file=tarball,
            target_version=None,
            staging_dir=tmp_path / "stage",
            fetch=None,
        )


def test_resolve_upgrade_assets_rejects_unsupported_from_file_arch(tmp_path, monkeypatch):
    tarball = tmp_path / "farna-control-1.2.0-linux-arm64.tar.gz"
    tarball.write_bytes(b"archive")
    monkeypatch.setattr(upgrade_module, "_host_arch", lambda: "amd64")
    with pytest.raises(UpgradeError, match="archive architecture 'arm64' does not match"):
        upgrade_module._resolve_upgrade_assets(
            from_file=tarball,
            target_version=None,
            staging_dir=tmp_path / "stage",
            fetch=None,
        )


def test_resolve_upgrade_assets_accepts_legacy_modulo_from_file(tmp_path, monkeypatch):
    """The pre-rebrand ``modulo-`` archive name is accepted for legacy archives."""
    monkeypatch.setattr(upgrade_module, "_host_os", lambda: "linux")
    monkeypatch.setattr(upgrade_module, "_host_arch", lambda: "amd64")
    tarball = tmp_path / "modulo-1.2.3-linux-amd64.tar.gz"
    tarball.write_text("dummy", encoding="utf-8")
    (tmp_path / "RELEASE_MANIFEST.json").write_text("{}", encoding="utf-8")
    (tmp_path / "RELEASE_MANIFEST.json.sig").write_text("dummy", encoding="utf-8")

    _tb, ver, _mf, _sf = upgrade_module._resolve_upgrade_assets(
        from_file=tarball,
        target_version=None,
        staging_dir=tmp_path / "staging",
        fetch=None,
    )
    assert ver == "1.2.3"


def test_resolve_upgrade_assets_darwin_tarball(tmp_path, monkeypatch):
    monkeypatch.setattr(upgrade_module, "_host_os", lambda: "darwin")
    monkeypatch.setattr(upgrade_module, "_host_arch", lambda: "arm64")
    tarball = tmp_path / "farna-control-1.2.3-darwin-arm64.tar.gz"
    tarball.write_text("dummy", encoding="utf-8")
    manifest = tmp_path / "RELEASE_MANIFEST.json"
    manifest.write_text("{}", encoding="utf-8")
    sig = tmp_path / "RELEASE_MANIFEST.json.sig"
    sig.write_text("dummy", encoding="utf-8")

    _tb, ver, _mf, _sf = upgrade_module._resolve_upgrade_assets(
        from_file=tarball,
        target_version=None,
        staging_dir=tmp_path / "staging",
        fetch=None,
    )
    assert ver == "1.2.3"


class TestAlembicHeads:
    def test_missing_ini_returns_unknown(self, monkeypatch, tmp_path, caplog):
        # The install's alembic.ini is located by the SHARED helper
        # (farna.db.health_checks.resolve_alembic_ini) - the resolution that
        # replaced this module's own backend-dir guess. Point that seam at a
        # path that does not exist: the migration tree cannot be resolved, so
        # the placeholder comes back instead of an exception escaping into the
        # upgrade flow.
        from farna.db import health_checks

        monkeypatch.setattr(health_checks, "resolve_alembic_ini", lambda: tmp_path / "missing" / "alembic.ini")
        with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
            result = upgrade_module._alembic_heads()
        assert result == ["unknown"]
        # An unresolvable install is reported, never silently swallowed: the
        # warning names the unresolved heads so a cwd/install fault is visible
        # in the installer log rather than only as an "unknown" snapshot field.
        assert any("alembic_heads_unresolved" in r.getMessage() for r in caplog.records)

    def test_exception_returns_unknown(self):
        with patch("alembic.config.Config", side_effect=RuntimeError("boom")):
            result = upgrade_module._alembic_heads()
            assert result == ["unknown"]


class TestMainErrorPath:
    def test_returns_1_on_error(self, tmp_path, capsys):
        with pytest.raises(UpgradeError):
            upgrade_module.pre_upgrade_dump(tmp_path)
        code = upgrade_module.main(["--data-dir", str(tmp_path)])
        assert code == 1
        captured = capsys.readouterr()
        assert "ERROR" in captured.err


class TestSweepUpgradeCaches:
    def test_nonexistent_dir(self, tmp_path):
        result = upgrade_module.sweep_upgrade_caches(tmp_path / "nonexistent")
        assert result == []

    def test_sweeps_staging_entries(self, tmp_path):
        (tmp_path / ".staging-abc").mkdir()
        (tmp_path / "versions").mkdir()
        (tmp_path / "current").touch()
        pruned = upgrade_module.sweep_upgrade_caches(tmp_path)
        assert ".staging-abc" in pruned
        assert not (tmp_path / ".staging-abc").exists()
        assert (tmp_path / "versions").is_dir()

    def test_sweeps_downloads_entries(self, tmp_path):
        (tmp_path / ".downloads-xyz").mkdir()
        pruned = upgrade_module.sweep_upgrade_caches(tmp_path)
        assert ".downloads-xyz" in pruned

    def test_sweeps_current_new_entries(self, tmp_path):
        (tmp_path / ".current.new.99999").touch()
        pruned = upgrade_module.sweep_upgrade_caches(tmp_path)
        assert ".current.new.99999" in pruned


class TestSweepSymlinkTemps:
    def test_removes_stale_temps(self, tmp_path):
        link = tmp_path / "current"
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        link.symlink_to("versions/1.0.0")
        stale = tmp_path / ".current.new.99999"
        stale.touch()
        upgrade_module.sweep_symlink_temps(link)
        assert not stale.exists()


class TestRestoreGuidanceExtended:
    def test_prior_link_target_overrides(self, tmp_path):
        result = upgrade_module.restore_guidance(
            snapshot=None,
            previous_version="1.1.0",
            install_root=tmp_path,
            data_dir=tmp_path / "data",
            prior_link_target="1.0.0",
        )
        assert "ln -sfn versions/1.0.0" in result


class TestPruneVersionsExtended:
    def test_with_current_symlink(self, tmp_path):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        install_root = tmp_path
        versions = install_root / "versions"
        versions.mkdir()
        for name in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
            (versions / name).mkdir()
        current = install_root / "current"
        current.symlink_to("versions/1.3.0")
        ref = versions / "1.3.0"
        pruned = upgrade_module.prune_versions(install_root, current_target=ref)
        assert "1.0.0" in pruned
        assert (versions / "1.3.0").is_dir()

    def test_no_version_dirs(self, tmp_path):
        install_root = tmp_path
        (install_root / "versions").mkdir()
        pruned = upgrade_module.prune_versions(install_root, current_target=tmp_path / "nonexistent")
        assert pruned == []


class TestRepairCurrentSymlinkExtended:
    def test_no_versions_dir(self, tmp_path):
        install_root = tmp_path
        (install_root / "install").mkdir()
        result = upgrade_module.repair_current_symlink(install_root / "install")
        assert result is None

    def test_empty_versions_dir(self, tmp_path):
        install_root = tmp_path
        (install_root / "versions").mkdir()
        result = upgrade_module.repair_current_symlink(install_root)
        assert result is None

    def test_no_repair_needed(self, tmp_path):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        install_root = tmp_path
        versions = install_root / "versions"
        versions.mkdir()
        (versions / "1.0.0").mkdir()
        current = install_root / "current"
        current.symlink_to("versions/1.0.0")
        result = upgrade_module.repair_current_symlink(install_root)
        assert result is None


class TestBundleAlembicRevisions:
    def test_no_migrations_dir(self, tmp_path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        result = upgrade_module._bundle_alembic_revisions(bundle_dir)
        assert result == set()

    def test_exception_returns_empty(self, tmp_path):
        bundle_dir = tmp_path / "bundle"
        migrations_dir = bundle_dir / "backend" / "src" / "farna" / "db" / "migrations"
        migrations_dir.mkdir(parents=True)
        with patch("alembic.config.Config", side_effect=RuntimeError("boom")):
            result = upgrade_module._bundle_alembic_revisions(bundle_dir)
            assert result == set()


class TestCheckNoDowngradeExtended2:
    def test_all_unknown_refuses(self, tmp_path, monkeypatch):
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"abc"})
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        with pytest.raises(UpgradeError, match="cannot verify"):
            upgrade_module.check_no_downgrade(["unknown", "unknown"], None, bundle_dir)


class TestPerformUpgradeFromFilePath:
    def test_from_file_missing_manifest_refuses(self, tmp_path, monkeypatch, patched_trust_store):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
        monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda d, **kw: None)
        monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda r: None)
        data_dir = tmp_path / "data"
        install_root = tmp_path / "install"
        _upgrade_seed_data_dir(data_dir)
        _upgrade_seed_install_root(install_root)
        fake_tarball = tmp_path / "farna-control-1.0.0-linux-amd64.tar.gz"
        fake_tarball.write_bytes(b"fake")
        with pytest.raises(UpgradeError, match="from-file requires"):
            upgrade_module.perform_upgrade(
                data_dir,
                install_root=install_root,
                from_file=fake_tarball,
                boot=lambda boot_argv, *, api_port: 0,
            )

    def test_from_file_missing_file_refuses(self, tmp_path, monkeypatch, patched_trust_store):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
        data_dir = tmp_path / "data"
        install_root = tmp_path / "install"
        _upgrade_seed_data_dir(data_dir)
        _upgrade_seed_install_root(install_root)
        with pytest.raises(UpgradeError, match="no such file"):
            upgrade_module.perform_upgrade(
                data_dir,
                install_root=install_root,
                from_file=tmp_path / "nonexistent.tar.gz",
                boot=lambda boot_argv, *, api_port: 0,
            )


class TestPreUpgradeDumpExtended:
    def test_secrets_file_error_refuses(self, tmp_path, monkeypatch):
        _allow_windows_secrets(monkeypatch)
        data_dir = _seed_data_dir(tmp_path)
        (data_dir / "secrets.json").write_text("corrupt", encoding="utf-8")
        with pytest.raises(UpgradeError, match="cannot be READ"):
            upgrade_module.pre_upgrade_dump(data_dir)

    def test_state_load_error_refuses(self, tmp_path, monkeypatch):
        _allow_windows_secrets(monkeypatch)
        data_dir = _seed_data_dir(tmp_path)
        state_path = data_dir / "state.json"
        state_path.write_text(json.dumps({"payload": {}, "mac": "bad"}), encoding="utf-8")
        with pytest.raises(UpgradeError, match="cannot be verified"):
            upgrade_module.pre_upgrade_dump(data_dir)


class TestPidAlive:
    def test_nonexistent_pid(self):
        if os.name != "posix":
            pytest.skip("POSIX /proc only")
        assert upgrade_module._pid_alive(999999999) is False


# ---------------------------------------------------------------------------
# Additional coverage-raising tests for remaining uncovered paths
# ---------------------------------------------------------------------------


class TestRunBootHealthy:
    def test_healthy_boot_succeeds(self, tmp_path):
        """Mock Popen + urllib to simulate a healthy /healthz response."""
        launcher = tmp_path / "launcher"
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name == "posix":
            launcher.chmod(0o755)

        mock_process = MagicMock()
        mock_process.poll.return_value = None
        mock_process.pid = 99999
        mock_process.returncode = 0

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = b'{"status": "ok"}'
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        stderr_file = MagicMock()
        stderr_file.read.return_value = b""
        stderr_file.seek = MagicMock()
        stderr_file.close = MagicMock()

        with (
            patch("farna.launcher.upgrade.subprocess.Popen", return_value=mock_process),
            patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=stderr_file),
            patch("urllib.request.urlopen", return_value=mock_response),
            patch("farna.launcher.upgrade._terminate_boot_process_group"),
            patch("farna.launcher.upgrade.time.sleep"),
            patch("farna.launcher.upgrade.time.monotonic", side_effect=clock_steps(0.0, 0.1, 0.2)),
        ):
            result = upgrade_module.run_boot(
                [str(launcher), "start"],
                api_port=8000,
                timeout=5.0,
                poll_interval=0.01,
            )
        assert result == 0

    def test_unhealthy_boot_raises(self, tmp_path):
        """Boot child exits without healthy /healthz -> UpgradeError."""
        launcher = tmp_path / "launcher"
        launcher.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        if os.name == "posix":
            launcher.chmod(0o755)

        mock_process = MagicMock()
        mock_process.poll.return_value = 1
        mock_process.pid = 99999
        mock_process.returncode = 1

        stderr_file = MagicMock()
        stderr_file.read.return_value = b"error output"
        stderr_file.seek = MagicMock()
        stderr_file.close = MagicMock()

        with (
            patch("farna.launcher.upgrade.subprocess.Popen", return_value=mock_process),
            patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=stderr_file),
            patch("farna.launcher.upgrade._terminate_boot_process_group"),
            patch("farna.launcher.upgrade.time.sleep"),
            patch("farna.launcher.upgrade.time.monotonic", side_effect=clock_steps(0.0, 10.0)),
            pytest.raises(UpgradeError, match="did not reach a healthy /healthz"),
        ):
            upgrade_module.run_boot(
                [str(launcher), "start"],
                api_port=8000,
                timeout=5.0,
                poll_interval=0.01,
            )

    def test_non_ok_status_body_skips(self, tmp_path):
        """A 200 with non-ok status body is not healthy."""
        launcher = tmp_path / "launcher"
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name == "posix":
            launcher.chmod(0o755)

        mock_process = MagicMock()
        mock_process.poll.return_value = None
        mock_process.pid = 99999
        mock_process.returncode = 0

        bad_response = MagicMock()
        bad_response.status = 200
        bad_response.read.return_value = b'{"status": "starting"}'
        bad_response.__enter__ = lambda s: s
        bad_response.__exit__ = MagicMock(return_value=False)

        stderr_file = MagicMock()
        stderr_file.read.return_value = b""
        stderr_file.seek = MagicMock()
        stderr_file.close = MagicMock()

        with (
            patch("farna.launcher.upgrade.subprocess.Popen", return_value=mock_process),
            patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=stderr_file),
            patch("urllib.request.urlopen", return_value=bad_response),
            patch("farna.launcher.upgrade._terminate_boot_process_group"),
            patch("farna.launcher.upgrade.time.sleep"),
            patch("farna.launcher.upgrade.time.monotonic", side_effect=clock_steps(0.0, 0.1, 10.0)),
            pytest.raises(UpgradeError, match="did not reach a healthy /healthz"),
        ):
            upgrade_module.run_boot(
                [str(launcher), "start"],
                api_port=8000,
                timeout=5.0,
                poll_interval=0.01,
            )


class TestTerminateBootProcessGroup:
    def test_already_dead_returns(self):
        mock_process = MagicMock()
        mock_process.poll.return_value = 0
        upgrade_module._terminate_boot_process_group(mock_process)
        mock_process.terminate.assert_not_called()
        # An already-dead child short-circuits before ANY teardown act.
        mock_process.wait.assert_not_called()

    def test_living_process_gets_sigterm_then_sigkill(self):
        mock_process = MagicMock()
        mock_process.poll.side_effect = [None, None]
        mock_process.pid = 12345
        # wait(30) succeeding short-circuits BEFORE the escalation, so the
        # stuck child raises on BOTH waits (the exception instance raises on
        # every call - never a finite list that a call-count change exhausts).
        mock_process.wait.side_effect = subprocess.TimeoutExpired("pg", 30)

        # The POSIX path is simulated on every host by patching sys.platform.
        # A Windows interpreter has no `signal.SIGKILL` at all, so there the
        # constant is supplied (and restored) by the patch itself; on POSIX the
        # REAL constant stays in play and nothing is substituted.
        real_sigkill = getattr(upgrade_module.signal, "SIGKILL", None)
        expected_sigkill = real_sigkill if real_sigkill is not None else object()
        patch_sigkill = patch.object(upgrade_module.signal, "SIGKILL", expected_sigkill, create=True) if real_sigkill is None else contextlib.nullcontext()
        with (
            patch.object(upgrade_module.os, "getpgid", return_value=12345, create=True),
            patch.object(upgrade_module.os, "killpg", create=True) as mock_killpg,
            patch.object(upgrade_module.sys, "platform", "linux"),
            patch_sigkill,
        ):
            upgrade_module._terminate_boot_process_group(mock_process)
        # The FULL ordered escalation: SIGTERM -> wait(30) -> SIGKILL -> wait(10).
        assert mock_killpg.call_args_list == [
            call(12345, upgrade_module.signal.SIGTERM),
            call(12345, expected_sigkill),
        ]
        mock_process.wait.assert_any_call(timeout=30)
        mock_process.wait.assert_any_call(timeout=10)
        assert mock_process.wait.call_count == 2

    def test_windows_terminate_path(self):
        mock_process = MagicMock()
        mock_process.poll.side_effect = [None, None]
        mock_process.pid = 12345
        # Same stuck-child contract: terminate first, escalate to kill on the
        # timeout (one exception instance, never an exhaustible list).
        mock_process.wait.side_effect = subprocess.TimeoutExpired("pg", 30)

        with patch.object(upgrade_module.sys, "platform", "win32"):
            upgrade_module._terminate_boot_process_group(mock_process)
        mock_process.terminate.assert_called_once()
        assert mock_process.kill.call_count == 1
        mock_process.wait.assert_any_call(timeout=30)
        mock_process.wait.assert_any_call(timeout=10)

    def test_process_lookup_error_on_killpg(self):
        mock_process = MagicMock()
        mock_process.poll.side_effect = [None, None]
        mock_process.pid = 12345
        mock_process.wait.side_effect = [subprocess.TimeoutExpired("pg", 10), None]

        with (
            patch.object(upgrade_module.os, "getpgid", side_effect=ProcessLookupError, create=True),
            patch.object(upgrade_module.os, "killpg", side_effect=ProcessLookupError, create=True) as mock_killpg,
            patch.object(upgrade_module.sys, "platform", "linux"),
        ):
            assert upgrade_module._terminate_boot_process_group(mock_process) is None
        # Neither killpg act ever fired (both died on getpgid) and the residual
        # failure is LOUD (the fail-closed teardown path logs, never silently).
        mock_killpg.assert_not_called()
        mock_process.wait.assert_any_call(timeout=30)


def test_custom_fetch_seam_records_all_asset_urls(tmp_path):
    fetched_urls = []

    def _fake_fetch(url, target):
        fetched_urls.append(url)
        target.write_text("data", encoding="utf-8")

    with patch.object(upgrade_module, "_host_arch", return_value="amd64"):
        result = upgrade_module.fetch_release_assets(
            "1.0.0",
            tmp_path,
            fetch=_fake_fetch,
        )
    assert result.version == "1.0.0"
    assert len(fetched_urls) == 3
    assert any("farna-control-1.0.0-linux-amd64.tar.gz" in u for u in fetched_urls)


class TestExtractAndVerifyBundle:
    def test_missing_sha256sums_raises(self, tmp_path):
        import tarfile as tarfile_mod

        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        (bundle_dir / "somefile.txt").write_text("data", encoding="utf-8")
        tarball = tmp_path / "farna-control-1.0.0-linux-amd64.tar.gz"
        with tarfile_mod.open(tarball, "w:gz") as archive:
            archive.add(str(bundle_dir), arcname="farna-control-1.0.0-linux-amd64")
        staging = tmp_path / "staging"
        with pytest.raises(UpgradeError, match="SHA256SUMS missing"):
            upgrade_module.extract_and_verify_bundle(tarball, staging)

    def test_corrupt_tarball_raises(self, tmp_path):
        tarball = tmp_path / "corrupt.tar.gz"
        tarball.write_bytes(b"not a tarball")
        staging = tmp_path / "staging"
        with pytest.raises(UpgradeError, match="could not extract"):
            upgrade_module.extract_and_verify_bundle(tarball, staging)

    def test_multiple_top_level_dirs_raises(self, tmp_path):
        import tarfile as tarfile_mod

        tarball = tmp_path / "multi.tar.gz"
        with tarfile_mod.open(tarball, "w:gz") as archive:
            for name in ("dir1", "dir2"):
                d = tmp_path / name
                d.mkdir()
                (d / "file.txt").write_text("x", encoding="utf-8")
                archive.add(str(d), arcname=name)
        staging = tmp_path / "staging"
        with pytest.raises(UpgradeError, match="unexpected archive layout"):
            upgrade_module.extract_and_verify_bundle(tarball, staging)

    def test_malformed_sha256sums_line_raises(self, tmp_path):
        import tarfile as tarfile_mod

        bundle_dir = tmp_path / "bundle-root"
        bundle_dir.mkdir()
        (bundle_dir / "SHA256SUMS").write_text("short  file.txt\n", encoding="utf-8")
        (bundle_dir / "file.txt").write_text("data", encoding="utf-8")
        tarball = tmp_path / "farna-control-1.0.0-linux-amd64.tar.gz"
        with tarfile_mod.open(tarball, "w:gz") as archive:
            archive.add(str(bundle_dir), arcname="farna-control-1.0.0-linux-amd64")
        staging = tmp_path / "staging"
        with pytest.raises(UpgradeError, match="malformed SHA256SUMS"):
            upgrade_module.extract_and_verify_bundle(tarball, staging)

    def test_missing_listed_file_raises(self, tmp_path):
        import tarfile as tarfile_mod

        bundle_dir = tmp_path / "bundle-root"
        bundle_dir.mkdir()
        fake_hash = "a" * 64
        (bundle_dir / "SHA256SUMS").write_text(f"{fake_hash}  missing.txt\n", encoding="utf-8")
        tarball = tmp_path / "farna-control-1.0.0-linux-amd64.tar.gz"
        with tarfile_mod.open(tarball, "w:gz") as archive:
            archive.add(str(bundle_dir), arcname="farna-control-1.0.0-linux-amd64")
        staging = tmp_path / "staging"
        with pytest.raises(UpgradeError, match="is missing"):
            upgrade_module.extract_and_verify_bundle(tarball, staging)

    @staticmethod
    def _archive_with_python_symlink(tmp_path: Path, linkname: str) -> Path:
        """Build an archive shaped like the real bundle: a venv interpreter symlink.

        The link is written as a tar ``SYMTYPE`` member so the archive can be
        built on a host without symlink privileges (the extractor, not the
        builder, is what is under test).
        """
        import io
        import tarfile as tarfile_mod

        bundle_name = "farna-control-1.0.0-linux-amd64"
        version_payload = b"bundle-v1.0.0\n"
        archive_path = tmp_path / f"{bundle_name}.tar.gz"
        with tarfile_mod.open(archive_path, "w:gz") as archive:
            root = tarfile_mod.TarInfo(bundle_name)
            root.type = tarfile_mod.DIRTYPE
            root.mode = 0o755
            archive.addfile(root)

            version = tarfile_mod.TarInfo(f"{bundle_name}/VERSION")
            version.size = len(version_payload)
            archive.addfile(version, io.BytesIO(version_payload))

            sums_payload = f"{hashlib.sha256(version_payload).hexdigest()}  VERSION\n".encode()
            sums = tarfile_mod.TarInfo(f"{bundle_name}/SHA256SUMS")
            sums.size = len(sums_payload)
            archive.addfile(sums, io.BytesIO(sums_payload))

            runtime_python = tarfile_mod.TarInfo(f"{bundle_name}/runtime/bin/python3.12")
            runtime_python.size = 0
            runtime_python.mode = 0o755
            archive.addfile(runtime_python, io.BytesIO(b""))

            link = tarfile_mod.TarInfo(f"{bundle_name}/backend/.venv/bin/python")
            link.type = tarfile_mod.SYMTYPE
            link.linkname = linkname
            archive.addfile(link)
        return archive_path

    def test_extract_refuses_absolute_symlink(self, tmp_path: Path) -> None:
        """FAR-3008: the strict ``data`` filter is the security property - keep it."""
        archive = self._archive_with_python_symlink(
            tmp_path,
            "/home/runner/work/_temp/uv-python-dir/cpython-3.12-linux-x86_64-gnu/bin/python3.12",
        )
        with pytest.raises(UpgradeError, match="is a link to an absolute path"):
            upgrade_module.extract_and_verify_bundle(archive, tmp_path / "staging-absolute")

    def test_extract_accepts_relative_symlink_inside_the_archive(self, tmp_path: Path) -> None:
        """FAR-3008: the shipped bundle's venv link is relative and stays inside."""
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        archive = self._archive_with_python_symlink(tmp_path, "../../../runtime/bin/python3.12")
        extracted = upgrade_module.extract_and_verify_bundle(archive, tmp_path / "staging-relative")
        interpreter = extracted / "backend/.venv/bin/python"
        assert interpreter.is_symlink()
        assert interpreter.resolve() == (extracted / "runtime/bin/python3.12").resolve()


class TestVerifyExtractedBundleArtifacts:
    def test_calls_verify_artifacts(self, tmp_path):
        from farna.launcher.manifest import ReleaseManifest

        manifest = ReleaseManifest(
            release="bundle-v1.0.0",
            platform="linux-amd64",
            generated_at="2026-09-01T00:00:00Z",
            components={},
            artifact_checksums={"bundle.tar.gz": ("abc", "1.0.0"), "pg/bin/postgres": ("def", "1.0.0")},
        )

        with patch.object(upgrade_module.manifest_module, "verify_artifacts") as mock_verify:
            upgrade_module._verify_extracted_bundle_artifacts(tmp_path, manifest, "bundle.tar.gz")
        mock_verify.assert_called_once()
        called_manifest = mock_verify.call_args.kwargs.get("manifest") or mock_verify.call_args.args[1]
        assert "pg/bin/postgres" in called_manifest.artifact_checksums
        assert "bundle.tar.gz" not in called_manifest.artifact_checksums

    def test_manifest_error_wrapped(self, tmp_path):
        from farna.launcher.manifest import ReleaseManifest

        manifest = ReleaseManifest(
            release="bundle-v1.0.0",
            platform="linux-amd64",
            generated_at="2026-09-01T00:00:00Z",
            components={},
            artifact_checksums={},
        )

        with (
            patch.object(
                upgrade_module.manifest_module,
                "verify_artifacts",
                side_effect=upgrade_module.manifest_module.ManifestSecurityError("bad"),
            ),
            pytest.raises(UpgradeError, match="bundle-side manifest verification FAILED"),
        ):
            upgrade_module._verify_extracted_bundle_artifacts(tmp_path, manifest, "tarball")


class TestDarwinServiceLifecycle:
    def test_stop_and_restart_use_launchctl(self, tmp_path, monkeypatch):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        plist_path = tmp_path / "LaunchAgents" / "dev.farna.control.launcher.plist"
        plist_path.parent.mkdir()
        plist_path.write_text("<plist/>", encoding="utf-8")
        calls = []
        monkeypatch.setattr(upgrade_module.sys, "platform", "darwin")

        def run_service(argv, **kwargs):
            calls.append(argv)
            return MagicMock(returncode=0, stderr="", stdout="")

        monkeypatch.setattr(upgrade_module.subprocess, "run", run_service)
        with (
            patch("farna.launcher.supervisor.request_stop"),
            patch("farna.launcher.supervisor._read_lock_holder", return_value=None),
            patch.object(upgrade_module, "_service_unit_path", return_value=plist_path),
        ):
            upgrade_module.stop_running_stack(data_dir, unit_file=plist_path)
            upgrade_module._restart_unit_best_effort(why="regression")
        assert calls == [
            ["launchctl", "unload", "-w", str(plist_path)],
            ["launchctl", "load", "-w", str(plist_path)],
        ]


class TestStopRunningStack:
    def test_no_unit_file_calls_request_stop(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        called = {"stop": False}

        def _fake_stop(d, **kw):
            called["stop"] = True

        unit_file = tmp_path / "no.unit"

        with (
            patch("farna.launcher.service.default_unit_path", return_value=unit_file),
            patch("farna.launcher.service.UNIT_FILENAME", "test.service"),
            patch("farna.launcher.supervisor.request_stop", side_effect=_fake_stop),
            patch("farna.launcher.supervisor._read_lock_holder", return_value=None),
        ):
            upgrade_module.stop_running_stack(data_dir)
        assert called["stop"]

    def test_unit_stop_timeout_falls_through(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        unit_file = tmp_path / "test.service"
        unit_file.write_text("[Unit]\n", encoding="utf-8")

        def _fake_subprocess_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

        with (
            patch("farna.launcher.service.default_unit_path", return_value=unit_file),
            patch("farna.launcher.service.UNIT_FILENAME", "test.service"),
            patch("farna.launcher.upgrade.subprocess.run", side_effect=_fake_subprocess_run),
            patch("farna.launcher.supervisor.request_stop"),
            patch("farna.launcher.supervisor._read_lock_holder", return_value=None),
        ):
            upgrade_module.stop_running_stack(data_dir, unit_file=unit_file)

    def test_live_lock_holder_restarts_unit_and_refuses(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        unit_file = tmp_path / "test.service"
        unit_file.write_text("[Unit]\n", encoding="utf-8")

        holder = MagicMock(pid=4242)

        with (
            patch("farna.launcher.service.default_unit_path", return_value=unit_file),
            patch("farna.launcher.service.UNIT_FILENAME", "test.service"),
            patch("farna.launcher.upgrade.subprocess.run", return_value=MagicMock(returncode=0)),
            patch("farna.launcher.supervisor.request_stop"),
            patch("farna.launcher.upgrade._read_lock_holder", return_value=holder),
            patch("farna.launcher.upgrade._pid_alive", return_value=True),
            patch("farna.launcher.upgrade._restart_unit_best_effort") as mock_restart,
            pytest.raises(UpgradeError, match="STILL locked by a live launcher"),
        ):
            upgrade_module.stop_running_stack(data_dir, unit_file=unit_file)

        mock_restart.assert_called_once_with(why="post-stop abort: restoring the stopped service")


class TestRestartUnitBestEffort:
    def test_no_unit_file_returns_silently(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr("farna.launcher.service.default_unit_path", lambda: tmp_path / "no.unit")
        no_restart = patch("farna.launcher.upgrade.subprocess.run")
        with no_restart as restart_mock, caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
            assert upgrade_module._restart_unit_best_effort(why="test") is None
        # Nothing to restart means NOTHING ran and NOTHING was logged.
        restart_mock.assert_not_called()
        probes = [r for r in caplog.records if r.name == "farna.launcher.upgrade"]
        assert not probes

    def test_unit_restart_success(self, tmp_path, monkeypatch, caplog):
        unit_file = tmp_path / "test.service"
        unit_file.write_text("[Unit]\n", encoding="utf-8")
        monkeypatch.setattr("farna.launcher.service.default_unit_path", lambda: unit_file)
        monkeypatch.setattr("farna.launcher.service.UNIT_FILENAME", "test.service")

        mock_result = MagicMock(returncode=0)
        with (
            caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"),
            patch("farna.launcher.upgrade.subprocess.run", return_value=mock_result),
        ):
            assert upgrade_module._restart_unit_best_effort(why="test") is None

        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any("unit_started_after_abort" in message for message in warnings)

    def test_unit_restart_failure_logs_error(self, tmp_path, monkeypatch, caplog):
        unit_file = tmp_path / "test.service"
        unit_file.write_text("[Unit]\n", encoding="utf-8")
        monkeypatch.setattr("farna.launcher.service.default_unit_path", lambda: unit_file)
        monkeypatch.setattr("farna.launcher.service.UNIT_FILENAME", "test.service")

        mock_result = MagicMock(returncode=1, stderr=b"failed")
        with (
            caplog.at_level(logging.ERROR, logger="farna.launcher.upgrade"),
            patch("farna.launcher.upgrade.subprocess.run", return_value=mock_result),
        ):
            assert upgrade_module._restart_unit_best_effort(why="test") is None

        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert any("unit_restart_after_abort_FAILED" in message for message in errors)

    def test_import_error_caught(self, monkeypatch, caplog):
        """The best-effort guard survives a broken service module - and logs.

        The seam removes the module's ONLY entry point, so the inner import
        is reached and the AttributeError path is exercised (the broad
        `except Exception` fallback that must never mask the primary error).
        """
        monkeypatch.delattr("farna.launcher.service.default_unit_path", raising=False)
        with (
            caplog.at_level(logging.ERROR, logger="farna.launcher.upgrade"),
            patch("farna.launcher.upgrade.subprocess.run"),
        ):
            assert upgrade_module._restart_unit_best_effort(why="test") is None

        fallback_errors = [record.getMessage() for record in caplog.records if record.name == "farna.launcher.upgrade" and record.levelno == logging.ERROR]
        assert any("unit_restart_best_effort_failed" in m for m in fallback_errors)


class TestApiPortOf:
    def test_reads_port(self, tmp_path):
        data_dir = _seed_data_dir(tmp_path)
        port = upgrade_module._api_port_of(data_dir)
        assert port == 18000


class TestResolveCurrentTargetExtended:
    def test_dangling_repaired(self, tmp_path):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        install_root = tmp_path / "install"
        install_root.mkdir()
        versions = install_root / "versions"
        versions.mkdir()
        (versions / "1.0.0").mkdir()
        current = install_root / "current"
        current.symlink_to("versions/0.9.9")
        result = upgrade_module._resolve_current_target(install_root)
        assert result.name == "1.0.0"

    def test_dangling_unrepairable_raises(self, tmp_path):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        install_root = tmp_path / "install"
        install_root.mkdir()
        versions = install_root / "versions"
        versions.mkdir()
        current = install_root / "current"
        current.symlink_to("versions/nonexistent")
        with pytest.raises(UpgradeError, match="DANGLING"):
            upgrade_module._resolve_current_target(install_root)

    def test_symlink_to_file_raises(self, tmp_path):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        install_root = tmp_path / "install"
        install_root.mkdir()
        versions = install_root / "versions"
        versions.mkdir()
        target_file = versions / "1.0.0.txt"
        target_file.write_text("not a dir", encoding="utf-8")
        current = install_root / "current"
        current.symlink_to("versions/1.0.0.txt")
        with pytest.raises(UpgradeError, match="non-directory"):
            upgrade_module._resolve_current_target(install_root)


class TestPerformUpgradeHappyPath:
    def test_full_upgrade(self, tmp_path, monkeypatch, patched_trust_store):
        if os.name != "posix":
            pytest.skip("POSIX symlinks")
        monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
        monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda d, **kw: None)
        monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda r: None)
        monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"3ab2c1d"})

        data_dir = tmp_path / "data"
        install_root = tmp_path / "install"
        _upgrade_seed_data_dir(data_dir)
        _upgrade_seed_install_root(install_root)
        staging = tmp_path / "releases"
        staging.mkdir()
        release_fixture = _upgrade_release_fixture(staging)

        def _dump(data_dir, *, bin_dir=None, output_dir=None, release=None, target_heads=None, target_bundle=None):
            return _upgrade_dump_seam(data_dir)(data_dir)

        monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _dump)

        boot_record = []
        default_timeout = upgrade_module._DEFAULT_BOOT_TIMEOUT
        default_poll = upgrade_module._BOOT_POLL_INTERVAL

        def _boot(boot_argv, *, api_port, timeout=default_timeout, poll_interval=default_poll):
            boot_record.append((boot_argv, api_port))
            return 0

        result = upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release_fixture),
            boot=_boot,
        )
        assert result.previous_version == "1.1.0"
        assert result.version == "1.2.0"
        assert len(boot_record) == 1


@pytest.mark.parametrize(
    "bad_version",
    ["../evil", "a/b", "a\b", "", ".", "..", "1.2.3\n", "1.2.3\nevil", "1 2", "bundle-v../x", "v"],
    ids=[
        "parent-dir-traversal",
        "forward-slash",
        "backspace",
        "empty",
        "dot",
        "dot-dot",
        "trailing-newline",
        "embedded-newline",
        "embedded-space",
        "bundle-prefix-traversal",
        "bare-v",
    ],
)
def test_perform_upgrade_rejects_unsafe_version(tmp_path, bad_version):
    fetched: list[str] = []

    with pytest.raises(upgrade_module.UpgradeError, match="invalid --version"):
        upgrade_module.perform_upgrade(
            tmp_path / "data",
            install_root=tmp_path / "install-root",
            target_version=bad_version,
            fetch=lambda url, dest: fetched.append(url),
        )
    assert not fetched


@pytest.mark.parametrize("bad_version", ["../evil", "a/b", "", "..", "1.0\n"])
def test_fetch_release_assets_rejects_unsafe_version(tmp_path, bad_version):
    fetched: list[str] = []

    with pytest.raises(upgrade_module.UpgradeError, match="invalid --version"):
        upgrade_module.fetch_release_assets(bad_version, tmp_path / "downloads", fetch=lambda url, dest: fetched.append(url))
    assert not fetched
    assert not (tmp_path / "downloads").exists()


def test_fetch_release_assets_rejects_symlinked_tarball_escape(tmp_path):
    """Defense-in-depth: even a well-formed version segment must not let a
    pre-existing symlink at the tarball path resolve outside download_dir, so
    the path-containment guard fires before any fetch (GitHub #1176)."""
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    tarball_name = f"farna-control-1.2.3-linux-{upgrade_module._host_arch()}.tar.gz"
    outside = tmp_path / "outside.tar.gz"
    outside.write_bytes(b"")
    (downloads / tarball_name).symlink_to(outside)
    fetched: list[str] = []

    with pytest.raises(upgrade_module.UpgradeError, match="escapes the download directory"):
        upgrade_module.fetch_release_assets("1.2.3", downloads, fetch=lambda url, dest: fetched.append(url))
    assert not fetched


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1.2.3", "1.2.3"), ("v1.2.3", "1.2.3"), ("bundle-v1.2.3", "1.2.3"), ("1.2.3-rc.1", "1.2.3-rc.1")],
)
def test_validate_version_segment_accepts_normal_versions(raw, expected):
    stripped = upgrade_module._strip_bundle_prefix(raw)
    assert upgrade_module._validate_version_segment(stripped) == expected


def test_extract_rejects_checksum_entry_with_missing_parent_directory(tmp_path: Path) -> None:
    """A SHA256SUMS name whose parent dir is absent refuses (fail closed, never skips)."""
    import tarfile

    bundle = tmp_path / "farna-control-1.2.0-linux-amd64"
    bundle.mkdir()
    (bundle / "SHA256SUMS").write_text(f"{'0' * 64}  absent/payload.txt\n", encoding="utf-8")
    archive = tmp_path / "farna-control-1.2.0-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bundle, arcname=bundle.name, recursive=True)
    with pytest.raises(UpgradeError, match="unsafe artifact path"):
        upgrade_module.extract_and_verify_bundle(archive, tmp_path / "extract")


def test_release_for_revisions_maps_one_release_and_skips_unknown() -> None:
    from farna.launcher import upgrade as upgrade_module

    assert upgrade_module._release_for_revisions(["unknown", "0376_run_events"]) == "0.4.10"
    assert upgrade_module._release_for_revisions(["9999_future_release"]) is None
    assert upgrade_module._release_for_revisions(["0376_run_events", "0372_collection_install_owner_team"]) is None
    assert upgrade_module._release_for_revisions([]) is None


def test_report_skew_logs_a_behind_distance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from farna.launcher import upgrade as upgrade_module

    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"0373_licence_gate"})
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    with caplog.at_level(logging.INFO, logger="farna.launcher.upgrade"):
        upgrade_module.check_no_downgrade(["0373_licence_gate"], None, bundle_dir, target_release="0.4.10")
    assert "direction=behind" in caplog.text
    assert "releases_apart=9" in caplog.text


def test_report_skew_aligned_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from farna.launcher import upgrade as upgrade_module

    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _: {"0378_hitl_claims_pending_expiry_redrive"})
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    with caplog.at_level(logging.INFO, logger="farna.launcher.upgrade"):
        upgrade_module.check_no_downgrade(["0378_hitl_claims_pending_expiry_redrive"], None, bundle_dir, target_release="0.4.10")
    assert "upgrade.skew_reported" not in caplog.text


def _write_realistic_bundle_tree(bundle_dir: Path, release: str) -> None:
    versions_dir = bundle_dir / "backend" / "src" / "farna" / "db" / "migrations" / "versions"
    versions_dir.mkdir(parents=True)
    (bundle_dir / "VERSION").write_text(f"bundle-v{release}\n", encoding="utf-8")
    chain = [
        ("0373_licence_gate", None),
        ("0376_run_events", "0373_licence_gate"),
        ("0378_hitl_claims_pending_expiry_redrive", "0376_run_events"),
        ("0379_schema_release_identity", "0378_hitl_claims_pending_expiry_redrive"),
    ]
    for revision, down_revision in chain:
        down = repr(down_revision) if down_revision is not None else "None"
        (versions_dir / f"{revision}.py").write_text(f"revision = {revision!r}\ndown_revision = {down}\n", encoding="utf-8")


def test_report_skew_resolves_target_release_from_bundle_version_with_a_multi_release_tree(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A bundle ships every revision back to baseline plus an untagged head.

    The installer path passes ``--release``/``--target-bundle``, but a
    direct ``pre_upgrade_dump`` call without an explicit release must still name
    the target from the bundle's VERSION file: a revision-derived release is
    unknowable across the multi-release tree and the unmapped head 0379.
    """
    from farna.launcher import upgrade as upgrade_module

    bundle_dir = tmp_path / "bundle"
    _write_realistic_bundle_tree(bundle_dir, "0.4.9")
    revisions = upgrade_module._bundle_alembic_revisions(bundle_dir)
    assert {"0373_licence_gate", "0378_hitl_claims_pending_expiry_redrive", "0379_schema_release_identity"} <= revisions
    assert upgrade_module._release_for_revisions(sorted(revisions)) is None
    with caplog.at_level(logging.WARNING, logger="farna.launcher.upgrade"):
        upgrade_module.check_no_downgrade(["0378_hitl_claims_pending_expiry_redrive"], None, bundle_dir)
    assert "direction=ahead" in caplog.text
    assert "releases_apart=1" in caplog.text
    assert "target_release=0.4.9" in caplog.text


# ---------------------------------------------------------------------------
# FAR-3318: publishing the pinned MXC executor tree (<install_root>/mxc)
# ---------------------------------------------------------------------------


def _write_mxc_dir(
    mxc_dir: Path,
    *,
    executor_bytes: bytes = b"#!/bin/sh\necho new\n",
    executor: str = "lxc-exec",
    licence_text: str = "MIT License\n",
) -> None:
    mxc_dir.mkdir(parents=True, exist_ok=True)
    (mxc_dir / executor).write_bytes(executor_bytes)
    if os.name == "posix":
        (mxc_dir / executor).chmod(0o755)
    (mxc_dir / "LICENSE").write_text(licence_text, encoding="utf-8")
    (mxc_dir / "build-info.json").write_text(json.dumps({"platform": "linux-x64", "executor": executor}), encoding="utf-8")
    # Like mxc_gates.stage_platform: SHA256SUMS covers the assets and LICENSE,
    # not build-info.json itself.
    names = [executor, "LICENSE"]
    sums = "".join(f"{hashlib.sha256((mxc_dir / name).read_bytes()).hexdigest()}  {name}\n" for name in names)
    (mxc_dir / "SHA256SUMS").write_text(sums, encoding="utf-8")


def _release_with_mxc(
    staging: Path,
    *,
    version: str = "1.2.0",
    executor_bytes: bytes = b"#!/bin/sh\necho new\n",
    tamper_inner_sums: bool = False,
) -> Any:
    """The staged release fixture with a bundle-shipped mxc/ tree."""
    import tarfile as tarfile_module
    from types import SimpleNamespace

    from farna.launcher import manifest as manifest_module

    staging.mkdir(parents=True, exist_ok=True)
    bundle_root = staging / f"farna-control-{version}-linux-amd64"
    (bundle_root / "backend" / "src" / "farna" / "db" / "migrations").mkdir(parents=True)
    (bundle_root / "VERSION").write_text(f"bundle-v{version}\n", encoding="utf-8")
    (bundle_root / "launcher").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for extra in ("pg/bin/postgres", "redis/redis-server"):
        path = bundle_root / extra
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"bundled binary bytes\n")
    _write_mxc_dir(bundle_root / "mxc", executor_bytes=executor_bytes)
    if tamper_inner_sums:
        (bundle_root / "mxc" / "SHA256SUMS").write_text(f"{'0' * 64}  lxc-exec\n", encoding="utf-8")
    files = sorted(path for path in bundle_root.rglob("*") if path.is_file())
    digests = {path.relative_to(bundle_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    (bundle_root / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in digests.items()), encoding="utf-8")
    tarball = staging / f"farna-control-{version}-linux-amd64.tar.gz"
    with tarfile_module.open(tarball, "w:gz") as archive:
        archive.add(str(bundle_root), arcname=bundle_root.name)
    artifacts = [{"name": tarball.name, "sha256": hashlib.sha256(tarball.read_bytes()).hexdigest(), "version": version}]
    for listed in ("pg/bin/postgres", "redis/redis-server"):
        artifacts.append({"name": listed, "sha256": digests[listed], "version": version})
    manifest_body = {
        "manifest_version": 1,
        "release": f"bundle-v{version}",
        "platform": "linux-amd64",
        "generated_at": "2026-09-10T00:00:00Z",
        "components": {"postgres": "16.10.1", "redis": "8.4.0", "python": "3.12.11"},
        "artifacts": artifacts,
    }
    payload = json.dumps(manifest_body, indent=2, sort_keys=True).encode("utf-8")
    manifest_file = staging / "RELEASE_MANIFEST.json"
    manifest_file.write_bytes(payload)
    signature = manifest_module.sign_release_bytes(payload, key_id=manifest_module._KEY_ID_CURRENT, private_key_hex=_UPGRADE_SIGNING_KEY_HEX)
    signature_file = staging / (manifest_module.MANIFEST_NAME + manifest_module.SIGNATURE_SUFFIX)
    signature_file.write_text(json.dumps(signature), encoding="utf-8")
    return SimpleNamespace(tarball=tarball, manifest=manifest_file, signature=signature_file)


def _seed_mxc_upgrade_plant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda root: None)
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})
    data_dir = tmp_path / "data"
    _upgrade_seed_data_dir(data_dir)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    install_root = tmp_path / "install-root"
    _upgrade_seed_install_root(install_root)
    return data_dir, install_root


def test_perform_upgrade_publishes_the_new_mxc_executor_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    """FAR-3318 Critical 1: the in-app upgrade publishes <install_root>/mxc."""
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    release = _release_with_mxc(tmp_path / "releases", executor_bytes=b"#!/bin/sh\necho v2\n")
    result = upgrade_module.perform_upgrade(
        data_dir,
        install_root=install_root,
        target_version="bundle-v1.2.0",
        fetch=_upgrade_fetch_seam(release),
        boot=lambda *args, **kwargs: 0,
    )
    assert result.version == "1.2.0"
    installed = install_root / "mxc"
    assert (installed / "lxc-exec").read_bytes() == b"#!/bin/sh\necho v2\n"
    assert (installed / "LICENSE").read_text(encoding="utf-8") == "MIT License\n"
    assert (installed / "build-info.json").is_file()
    assert not list(install_root.glob(".mxc.*"))


def test_perform_upgrade_replaces_an_existing_mxc_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    _write_mxc_dir(install_root / "mxc", executor_bytes=b"old executor")
    release = _release_with_mxc(tmp_path / "releases", executor_bytes=b"new executor")
    upgrade_module.perform_upgrade(
        data_dir,
        install_root=install_root,
        target_version="bundle-v1.2.0",
        fetch=_upgrade_fetch_seam(release),
        boot=lambda *args, **kwargs: 0,
    )
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"new executor"


def test_perform_upgrade_rolls_back_the_mxc_tree_when_the_current_swap_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    _write_mxc_dir(install_root / "mxc", executor_bytes=b"old executor")
    release = _release_with_mxc(tmp_path / "releases", executor_bytes=b"new executor")

    def _fail_swap(*args: Any, **kwargs: Any) -> None:
        raise UpgradeError("symlink swap failed")

    monkeypatch.setattr(upgrade_module, "atomic_symlink_swap", _fail_swap)
    with pytest.raises(UpgradeError, match="symlink swap failed"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release),
            boot=lambda *args, **kwargs: 0,
        )
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"old executor"
    assert (install_root / "current").readlink() == Path("versions/1.1.0")
    assert not list(install_root.glob(".mxc.*"))


def test_perform_upgrade_failed_swap_removes_a_freshly_published_mxc_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    release = _release_with_mxc(tmp_path / "releases", executor_bytes=b"new executor")

    def _fail_swap(*args: Any, **kwargs: Any) -> None:
        raise UpgradeError("symlink swap failed")

    monkeypatch.setattr(upgrade_module, "atomic_symlink_swap", _fail_swap)
    with pytest.raises(UpgradeError, match="symlink swap failed"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release),
            boot=lambda *args, **kwargs: 0,
        )
    assert not (install_root / "mxc").exists()


def test_perform_upgrade_failed_swap_without_mxc_bundle_leaves_no_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    release = _upgrade_release_fixture(tmp_path / "releases")

    def _fail_swap(*args: Any, **kwargs: Any) -> None:
        raise UpgradeError("symlink swap failed")

    monkeypatch.setattr(upgrade_module, "atomic_symlink_swap", _fail_swap)
    with pytest.raises(UpgradeError, match="symlink swap failed"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release),
            boot=lambda *args, **kwargs: 0,
        )
    assert not (install_root / "mxc").exists()


def test_perform_upgrade_refuses_a_tampered_inner_mxc_manifest_before_any_swap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: Any) -> None:
    del patched_trust_store
    data_dir, install_root = _seed_mxc_upgrade_plant(tmp_path, monkeypatch)
    _write_mxc_dir(install_root / "mxc", executor_bytes=b"old executor")
    release = _release_with_mxc(tmp_path / "releases", tamper_inner_sums=True)
    with pytest.raises(UpgradeError, match="MXC integrity check FAILED"):
        upgrade_module.perform_upgrade(
            data_dir,
            install_root=install_root,
            target_version="bundle-v1.2.0",
            fetch=_upgrade_fetch_seam(release),
            boot=lambda *args, **kwargs: 0,
        )
    assert (install_root / "current").readlink() == Path("versions/1.1.0")
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"old executor"


def test_restore_guidance_restores_the_matching_mxc_tree(tmp_path: Path) -> None:
    install_root = tmp_path / "install-root"
    _write_mxc_dir(install_root / "versions" / "1.0.0" / "mxc", executor_bytes=b"old")
    _write_mxc_dir(install_root / "mxc", executor_bytes=b"new")
    for snapshot in (None, tmp_path / "snapshot"):
        guidance = upgrade_module.restore_guidance(
            snapshot=snapshot,
            previous_version="1.0.0",
            install_root=install_root,
            data_dir=tmp_path / "data",
        )
        command = guidance.split("Exact manual restore command:")[1].strip()
        assert "1.0.0" in command
        assert "mxc" in command
        assert "cp -a" in command
        assert "rm -rf" in command
    # Previous version predates MXC: a newly published tree is removed.
    pre_mxc_root = tmp_path / "pre-mxc-root"
    _write_mxc_dir(pre_mxc_root / "mxc", executor_bytes=b"new")
    (pre_mxc_root / "versions" / "1.0.0").mkdir(parents=True)
    guidance = upgrade_module.restore_guidance(snapshot=None, previous_version="1.0.0", install_root=pre_mxc_root, data_dir=tmp_path / "data")
    assert "rm -rf" in guidance
    assert "cp -a" not in guidance


def test_verify_mxc_tree_rejects_each_malformed_shape(tmp_path: Path) -> None:
    def _verify(directory: Path) -> None:
        upgrade_module._verify_mxc_tree(directory, owner_version="1.2.0")

    missing = tmp_path / "missing"
    with pytest.raises(UpgradeError, match="mxc/ is missing"):
        _verify(missing)

    real = tmp_path / "real-mxc"
    _write_mxc_dir(real)
    link = tmp_path / "link-mxc"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(UpgradeError, match="is a symlink"):
        _verify(link)

    # Blank lines in SHA256SUMS are tolerated.
    valid = tmp_path / "valid-mxc"
    _write_mxc_dir(valid)
    (valid / "SHA256SUMS").write_text((valid / "SHA256SUMS").read_text(encoding="utf-8") + "\n", encoding="utf-8")
    _verify(valid)

    no_sums = tmp_path / "no-sums"
    _write_mxc_dir(no_sums)
    (no_sums / "SHA256SUMS").unlink()
    with pytest.raises(UpgradeError, match="SHA256SUMS is missing"):
        _verify(no_sums)

    malformed = tmp_path / "malformed"
    _write_mxc_dir(malformed)
    (malformed / "SHA256SUMS").write_text("not-a-checksum-line\n", encoding="utf-8")
    with pytest.raises(UpgradeError, match="malformed SHA256SUMS line"):
        _verify(malformed)

    tampered = tmp_path / "tampered"
    _write_mxc_dir(tampered)
    (tampered / "lxc-exec").write_bytes(b"#!/bin/sh\necho tampered\n")
    with pytest.raises(UpgradeError, match="MXC integrity check FAILED"):
        _verify(tampered)

    no_build_info = tmp_path / "no-build-info"
    _write_mxc_dir(no_build_info)
    (no_build_info / "build-info.json").unlink()
    with pytest.raises(UpgradeError, match=r"build-info\.json is missing"):
        _verify(no_build_info)

    bad_json = tmp_path / "bad-json"
    _write_mxc_dir(bad_json)
    (bad_json / "build-info.json").write_text("not json", encoding="utf-8")
    with pytest.raises(UpgradeError, match="unreadable"):
        _verify(bad_json)

    non_object = tmp_path / "non-object"
    _write_mxc_dir(non_object)
    (non_object / "build-info.json").write_text("[]", encoding="utf-8")
    with pytest.raises(UpgradeError, match="records no executor"):
        _verify(non_object)

    no_executor_record = tmp_path / "no-executor-record"
    _write_mxc_dir(no_executor_record)
    (no_executor_record / "build-info.json").write_text("{}", encoding="utf-8")
    with pytest.raises(UpgradeError, match="records no executor"):
        _verify(no_executor_record)

    executor_not_listed = tmp_path / "executor-not-listed"
    _write_mxc_dir(executor_not_listed)
    (executor_not_listed / "build-info.json").write_text(json.dumps({"executor": "other-exec"}), encoding="utf-8")
    with pytest.raises(UpgradeError, match="does not cover the executor"):
        _verify(executor_not_listed)

    licence_not_listed = tmp_path / "licence-not-listed"
    _write_mxc_dir(licence_not_listed)
    lines = [line for line in (licence_not_listed / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if not line.endswith("  LICENSE")]
    (licence_not_listed / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(UpgradeError, match="does not cover mxc/LICENSE"):
        _verify(licence_not_listed)

    not_executable = tmp_path / "not-executable"
    _write_mxc_dir(not_executable)
    (not_executable / "lxc-exec").chmod(0o644)
    with pytest.raises(UpgradeError, match="not executable"):
        _verify(not_executable)

    empty_licence = tmp_path / "empty-licence"
    _write_mxc_dir(empty_licence, licence_text="")
    with pytest.raises(UpgradeError, match="licence mxc/LICENSE is empty"):
        _verify(empty_licence)


def test_verify_mxc_tree_rejects_unlisted_files_and_internal_symlinks(tmp_path: Path) -> None:
    def _verify(directory: Path) -> None:
        upgrade_module._verify_mxc_tree(directory, owner_version="1.2.0")

    unlisted = tmp_path / "unlisted-mxc"
    _write_mxc_dir(unlisted)
    (unlisted / "extra.bin").write_bytes(b"extra")
    with pytest.raises(UpgradeError, match="mxc/ contains unlisted file"):
        _verify(unlisted)

    nested_unlisted = tmp_path / "nested-unlisted-mxc"
    _write_mxc_dir(nested_unlisted)
    (nested_unlisted / "provider-def").mkdir()
    (nested_unlisted / "provider-def" / "extra.rs").write_text("extra", encoding="utf-8")
    with pytest.raises(UpgradeError, match=r"provider-def/extra.rs"):
        _verify(nested_unlisted)

    if os.name != "posix":
        return
    fifo_root = tmp_path / "fifo-mxc"
    _write_mxc_dir(fifo_root)
    os.mkfifo(fifo_root / "pipe")
    with pytest.raises(UpgradeError, match=r"mxc/pipe is not a regular file"):
        _verify(fifo_root)

    internal = tmp_path / "internal-symlink-mxc"
    _write_mxc_dir(internal)
    (internal / "lxc-exec-link").symlink_to("lxc-exec")
    with pytest.raises(UpgradeError, match="mxc/lxc-exec-link is a symlink"):
        _verify(internal)

    nested_link = tmp_path / "nested-symlink-mxc"
    _write_mxc_dir(nested_link)
    (nested_link / "provider-def").mkdir()
    (nested_link / "provider-def" / "link").symlink_to("../lxc-exec")
    with pytest.raises(UpgradeError, match="mxc/provider-def/link is a symlink"):
        _verify(nested_link)


def test_stage_publish_rollback_and_finalize_mxc_tree_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root = tmp_path / "install-root"
    install_root.mkdir()
    version_dir = install_root / "versions" / "1.2.0"
    _write_mxc_dir(version_dir / "mxc", executor_bytes=b"new")

    # Absent mxc/ -> None (pre-MXC bundle).
    empty_version = install_root / "versions" / "1.1.9"
    empty_version.mkdir(parents=True)
    assert upgrade_module._stage_mxc_tree(install_root, empty_version) is None

    # Pre-existing staging leftovers (file and directory) are replaced.
    pid = os.getpid()
    stale_dir = install_root / f".mxc.staging.{pid}"
    stale_dir.mkdir()
    (stale_dir / "leftover").write_text("x", encoding="utf-8")
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    assert (staged / "lxc-exec").read_bytes() == b"new"
    shutil.rmtree(staged)
    stale_file = install_root / f".mxc.staging.{pid}"
    stale_file.write_text("x", encoding="utf-8")
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None

    # Copy failure cleans the staging dir and re-raises.
    def _boom_copytree(*args: Any, **kwargs: Any) -> None:
        raise OSError("copy failed")

    monkeypatch.setattr(upgrade_module.shutil, "copytree", _boom_copytree)
    with pytest.raises(OSError, match="copy failed"):
        upgrade_module._stage_mxc_tree(install_root, version_dir)
    monkeypatch.undo()
    assert not (install_root / f".mxc.staging.{pid}").exists()

    # Publish onto a symlinked destination refuses.
    destination = install_root / "mxc"
    target = tmp_path / "elsewhere"
    target.mkdir()
    destination.symlink_to(target, target_is_directory=True)
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    with pytest.raises(UpgradeError, match="it is a symlink"):
        upgrade_module._publish_mxc_tree(install_root, staged)
    assert not staged.exists()
    destination.unlink()

    # Publish onto a non-directory refuses.
    destination.write_text("not a dir", encoding="utf-8")
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    with pytest.raises(UpgradeError, match="not a directory"):
        upgrade_module._publish_mxc_tree(install_root, staged)
    assert not staged.exists()
    destination.unlink()

    # A stale backup (dir then file) is cleared before the swap.
    backup_path = install_root / f".mxc.previous.{pid}"
    backup_path.mkdir()
    (backup_path / "stale").write_text("x", encoding="utf-8")
    destination.mkdir()
    (destination / "old").write_text("old", encoding="utf-8")
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    published, backup = upgrade_module._publish_mxc_tree(install_root, staged)
    assert published == destination
    assert backup == backup_path
    assert (destination / "lxc-exec").read_bytes() == b"new"
    upgrade_module._finalize_mxc_tree(backup)
    assert not backup_path.exists()
    upgrade_module._finalize_mxc_tree(None)

    # A stale backup FILE is also cleared.
    backup_path.write_text("stale file", encoding="utf-8")
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    published, backup = upgrade_module._publish_mxc_tree(install_root, staged)
    assert backup is not None
    assert backup.is_dir()
    upgrade_module._rollback_mxc_tree(published, backup)
    assert (destination / "lxc-exec").read_bytes() == b"new"  # restored previous tree (same bytes)
    assert not backup.exists()

    # Rename failure with a backup restores the previous tree and raises.
    real_rename = Path.rename

    def _fail_staged_rename(self: Path, target: Any) -> Any:
        if self.name.startswith(".mxc.staging."):
            raise OSError("rename failed")
        return real_rename(self, target)

    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    monkeypatch.setattr(Path, "rename", _fail_staged_rename)
    with pytest.raises(UpgradeError, match="could not install the MXC executor tree"):
        upgrade_module._publish_mxc_tree(install_root, staged)
    monkeypatch.undo()
    assert (destination / "lxc-exec").read_bytes() == b"new"
    assert not staged.exists()

    # Rename failure with no backup cleans staging and raises.
    shutil.rmtree(destination)
    staged = upgrade_module._stage_mxc_tree(install_root, version_dir)
    assert staged is not None
    monkeypatch.setattr(Path, "rename", _fail_staged_rename)
    with pytest.raises(UpgradeError, match="could not install the MXC executor tree"):
        upgrade_module._publish_mxc_tree(install_root, staged)
    monkeypatch.undo()
    assert not staged.exists()
    assert not destination.exists()

    # Rollback branches: destination is a file, then missing, and backup missing.
    destination.write_text("file", encoding="utf-8")
    upgrade_module._rollback_mxc_tree(destination, None)
    assert not destination.exists()
    upgrade_module._rollback_mxc_tree(destination, None)
    upgrade_module._rollback_mxc_tree(destination, install_root / "absent-backup")
