"""FAR-3088: resolve the backup/restore database URL from the data dir alone.

The nightly native canary's N-1 upgrade leg installs the previous release, and
the new installer then takes its enforced pre-upgrade snapshot through
``farna-control backup --data-dir``. A previous release's data dir does not
have to carry ``DATABASE_ADMIN_URL`` (or even ``DATABASE_URL``) in
``config.env``: an installer-written config.env holds only the runtime keys
until the launcher's first compose, and the endpoints themselves live in
``state.json`` (ports) + ``secrets.json`` (the generated password).

``_resolve_url`` used to fall through such a data dir to ``get_settings()``,
which constructs ``Settings`` from an empty environment and raises a
three-field pydantic ``ValidationError`` — a traceback instead of a dump, and
the upgrade fail-closes. These tests pin the data-dir-first resolution and the
one actionable refusal for a data dir that genuinely cannot name its endpoint.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from farna.cli.backup import _derive_owner_url, _external_endpoint_host, _resolve_restore_app_url, _resolve_url, _settings_database_url, cli
from farna.launcher.state import LauncherState, save_state

_REQUIRES_POSIX_LOCK = pytest.mark.skipif(os.name != "posix", reason="the data-dir lock is POSIX-only")

#: An N-1 data dir's ports: the bundled cluster on its non-default high port.
_N1_STATE = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)
_N1_PASSWORD = "n1-owner-pw"
_N1_HMAC_KEY = bytes(range(32))
_N1_FERNET_KEY = "ZmDfcTF7_60GrrY167zsiPd67pEvs0ouEkuFwJtqE1g="

_COMPLETE_DUMP = b"-- SQL dump\n-- PostgreSQL database dump complete\n"


@contextlib.contextmanager
def _snapshot_txn(_url: str) -> Any:
    """A stand-in for the real exported-snapshot transaction (no psycopg)."""
    yield "00000003-0000001B-1"


@pytest.fixture(autouse=True)
def _stub_exported_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.cli.backup._export_snapshot_txn", _snapshot_txn)


def _native_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No DATABASE_* exported, no CWD .env: exactly an operator's shell.

    ``get_settings`` is replaced by a call that FAILS the test if it runs: every
    case here supplies a ``--data-dir`` that can resolve its own endpoint, so
    Settings must never be constructed merely to guess one.
    """
    for name in ("DATABASE_URL", "DATABASE_ADMIN_URL", "SECRET_KEY", "FERNET_KEY", "REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)

    def _settings_must_not_construct(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("get_settings() must not be consulted for a data dir that names its own endpoint")

    monkeypatch.setattr("farna.cli.backup.get_settings", _settings_must_not_construct)


def _write_n1_state_and_secrets(data_dir: Path) -> None:
    """The launcher's bootstrapped facts: ports (state.json) + password (secrets.json)."""
    (data_dir / "state.json").parent.mkdir(parents=True, exist_ok=True)
    save_state(_N1_STATE, data_dir / "state.json", _N1_HMAC_KEY)
    secrets = {
        "postgres_password": _N1_PASSWORD,
        "redis_password": "n1-redis-pw",
        "state_hmac_key": _N1_HMAC_KEY.hex(),
    }
    secrets_path = data_dir / "secrets.json"
    secrets_path.write_text(json.dumps(secrets), encoding="utf-8")
    if os.name == "posix":
        secrets_path.chmod(0o600)
    else:
        # The launcher's secrets reader verifies an owner-only DACL on Windows;
        # a test-written file inherits the temp dir's DACL unless it is hardened
        # the way the launcher's own writer does.
        from farna.launcher import win_acl

        win_acl.harden_owner_only(secrets_path)


def _n1_data_dir(tmp_path: Path) -> Path:
    """An N-1 data dir: a real cluster and launcher state, but NO endpoint config.

    This is the shape ``install.sh`` leaves before the launcher's first compose
    (``config.env`` carrying only ``SECRET_KEY``/``FERNET_KEY``) combined with
    the endpoints that only ``state.json`` + ``secrets.json`` can supply.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "pgdata").mkdir()
    (data_dir / "pgdata" / "PG_VERSION").write_text("16\n", encoding="utf-8")
    _write_n1_state_and_secrets(data_dir)
    (data_dir / "config.env").write_text(
        "\n".join(
            [
                "SECRET_KEY=" + "a" * 32,
                f"FERNET_KEY={_N1_FERNET_KEY}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return data_dir


class TestDataDirFirstResolution:
    def test_n1_data_dir_resolves_the_owner_url_from_state_and_secrets(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The canary's shape: config.env names no endpoint; state/secrets do."""
        _native_shell(monkeypatch, tmp_path)
        data_dir = _n1_data_dir(tmp_path)

        resolved = _resolve_url(None, data_dir=data_dir)

        assert resolved == f"postgresql://farna_control:{_N1_PASSWORD}@127.0.0.1:15432/farna_control"

    def test_a_config_env_app_url_only_derives_the_owner_endpoint(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An older config.env naming only the application URL still resolves."""
        _native_shell(monkeypatch, tmp_path)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "config.env").write_text(
            "DATABASE_URL=postgresql+asyncpg://farna_control_app:p%40ss@127.0.0.1:15432/farna_control\n",
            encoding="utf-8",
        )

        assert _resolve_url(None, data_dir=data_dir) == "postgresql://farna_control:p%40ss@127.0.0.1:15432/farna_control"

    def test_an_explicit_exported_url_still_outranks_the_data_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Requirement: keep the explicit precedence."""
        _native_shell(monkeypatch, tmp_path)
        monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://owner:pw@db.example.com:5432/farna_control")
        data_dir = _n1_data_dir(tmp_path)

        assert _resolve_url(None, data_dir=data_dir) == "postgresql://owner:pw@db.example.com:5432/farna_control"

    def test_a_fresh_data_dir_still_falls_through_to_the_process_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A dir with NO database is a fresh target: a process default may apply."""
        for name in ("DATABASE_URL", "DATABASE_ADMIN_URL"):
            monkeypatch.delenv(name, raising=False)
        data_dir = tmp_path / "fresh"
        data_dir.mkdir()
        settings = MagicMock()
        settings.database_url = "postgresql+asyncpg://fallback/db"
        monkeypatch.setattr("farna.cli.backup.get_settings", lambda: settings)

        assert _resolve_url(None, data_dir=data_dir) == "postgresql://fallback/db"


class TestUnresolvableDataDir:
    def test_a_database_with_no_endpoint_names_how_to_supply_the_url(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """One actionable line, never a pydantic traceback, never a guess."""
        _native_shell(monkeypatch, tmp_path)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "pgdata").mkdir()
        (data_dir / "pgdata" / "PG_VERSION").write_text("16\n", encoding="utf-8")

        with pytest.raises(click.ClickException) as excinfo:
            _resolve_url(None, data_dir=data_dir)

        message = str(excinfo.value)
        assert "Cannot resolve the database admin URL" in message
        assert "--db-url" in message
        assert "DATABASE_ADMIN_URL" in message
        assert "no state.json" in message  # names what the data dir is missing
        assert "ValidationError" not in message
        assert "database_url" not in message  # not a pydantic field dump

    def test_a_non_loopback_config_app_url_is_refused_not_derived(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A data dir pointing at another server must not hop to the bundled one."""
        _native_shell(monkeypatch, tmp_path)
        data_dir = _n1_data_dir(tmp_path)
        (data_dir / "config.env").write_text(
            "DATABASE_URL=postgresql+asyncpg://farna_control_app:pw@db.example.com:5432/farna_control\n",
            encoding="utf-8",
        )

        with pytest.raises(click.ClickException, match="Cannot resolve the database admin URL"):
            _resolve_url(None, data_dir=data_dir)


@_REQUIRES_POSIX_LOCK
@patch("farna.cli.backup._print_size")
@patch("farna.cli.backup._export_checkpoint_writes_sync")
@patch("farna.cli.backup._export_checkpoints_sync")
@patch("farna.cli.backup._export_credentials_references_sync")
@patch("farna.cli.backup._export_checkpoint_blobs_sync")
@patch("farna.cli.backup._run_pg_dump")
@patch("farna.cli.backup._get_schema_versions")
@patch("farna.cli.backup._get_db_version")
@patch("farna.cli.backup._acquire_data_lock")
def test_backup_of_an_n1_data_dir_takes_its_dump_from_the_data_dir_alone(
    mock_acquire_lock: MagicMock,
    mock_get_db_version: MagicMock,
    mock_get_schema_versions: MagicMock,
    mock_pg_dump: MagicMock,
    mock_export_blobs: MagicMock,
    mock_export_creds: MagicMock,
    mock_export_cp: MagicMock,
    mock_export_cw: MagicMock,
    mock_print_size: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The installer's pre-upgrade invocation, end to end on an N-1 data dir.

    ``scripts/macos/install.sh`` and the canary leg run exactly
    ``backup --data-dir <n-1 dir> --output-dir <snapshot>`` with nothing
    exported. The dump target must be the owner role composed from the data
    dir's own state/secrets, and Settings must never be constructed.
    """
    _native_shell(monkeypatch, tmp_path)
    data_dir = _n1_data_dir(tmp_path)

    mock_acquire_lock.return_value = MagicMock()
    mock_get_db_version.return_value = "PostgreSQL 16.0"
    mock_get_schema_versions.return_value = ["rev123"]
    mock_export_blobs.return_value = []
    mock_export_creds.return_value = {"connector_instances": [], "model_backends": []}
    mock_export_cp.return_value = []
    mock_export_cw.return_value = []

    def _fake_pg_dump(raw_url: str, output: Path, **kwargs: Any) -> None:
        output.write_bytes(_COMPLETE_DUMP)

    mock_pg_dump.side_effect = _fake_pg_dump

    backup_dir = tmp_path / "snapshot"
    result = CliRunner().invoke(cli, ["backup", "--data-dir", str(data_dir), "--output-dir", str(backup_dir)])

    assert result.exit_code == 0, f"backup of an N-1 data dir failed: {result.output}\n{result.exception!r}"
    assert mock_pg_dump.call_args[0][0] == f"postgresql://farna_control:{_N1_PASSWORD}@127.0.0.1:15432/farna_control"
    manifest = json.loads((backup_dir / "backup-info.json").read_text(encoding="utf-8"))
    assert manifest["schema_versions"] == ["rev123"]


class TestUrlHelpers:
    """The small predicates the resolution is built from, edge by edge."""

    @pytest.mark.parametrize(
        "app_url",
        [
            None,
            "",
            "postgresql+asyncpg:///farna_control",  # no host
            "postgresql+asyncpg://app:pw@127.0.0.1:15432/farna_control",  # bundled loopback
            "postgresql+asyncpg://app@db.example.com:5432/farna_control",  # no password
            "postgresql+asyncpg://[bad",  # unparseable (invalid IPv6 literal)
        ],
    )
    def test_external_endpoint_host_is_none_for_anything_that_is_not_a_deliberate_external_target(self, app_url: str | None) -> None:
        assert _external_endpoint_host(app_url) is None

    def test_external_endpoint_host_names_a_deliberate_external_target(self) -> None:
        assert _external_endpoint_host("postgresql+asyncpg://app:pw@db.example.com:5432/farna_control") == "db.example.com"

    @pytest.mark.parametrize(
        "app_url",
        [
            None,
            "",
            "postgresql+asyncpg://127.0.0.1:15432/farna_control",  # no userinfo
            "postgresql+asyncpg://app@127.0.0.1:15432/farna_control",  # no password
            "postgresql+asyncpg://app:pw@db.example.com:5432/farna_control",  # not loopback
            "postgresql+asyncpg://[bad",  # unparseable (invalid IPv6 literal)
        ],
    )
    def test_owner_derivation_returns_none_when_it_cannot(self, app_url: str | None) -> None:
        assert _derive_owner_url(app_url) is None

    def test_settings_fallback_refuses_legibly_instead_of_raising_pydantic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The no-data-dir path must not surface a three-field traceback either."""
        from pydantic import ValidationError

        def _raise_validation_error() -> Any:
            raise ValidationError.from_exception_data("Settings", [{"type": "missing", "loc": ("database_url",), "input": None}])

        monkeypatch.setattr("farna.cli.backup.get_settings", _raise_validation_error)

        with pytest.raises(click.ClickException, match="Cannot resolve a database URL"):
            _settings_database_url()


class TestRestoreAppUrl:
    """Restore's application-role URL resolves from the same data-dir sources."""

    def test_the_app_url_is_composed_from_state_and_secrets_when_config_env_has_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _native_shell(monkeypatch, tmp_path)
        data_dir = _n1_data_dir(tmp_path)

        resolved = _resolve_restore_app_url(None, None, data_dir=data_dir)

        assert resolved == f"postgresql+asyncpg://farna_control_app:{_N1_PASSWORD}@127.0.0.1:15432/farna_control"

    def test_a_database_with_no_app_url_names_how_to_supply_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _native_shell(monkeypatch, tmp_path)
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "pgdata").mkdir()
        (data_dir / "pgdata" / "PG_VERSION").write_text("16\n", encoding="utf-8")

        with pytest.raises(click.ClickException, match="Cannot resolve the application role URL"):
            _resolve_restore_app_url(None, None, data_dir=data_dir)

    def test_the_no_data_dir_path_refuses_legibly_instead_of_raising_pydantic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pydantic import ValidationError

        def _raise_validation_error() -> Any:
            raise ValidationError.from_exception_data("Settings", [{"type": "missing", "loc": ("database_url",), "input": None}])

        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setattr("farna.cli.backup.get_settings", _raise_validation_error)

        with pytest.raises(click.ClickException, match="Cannot resolve the application role"):
            _resolve_restore_app_url(None, None)


def _restore_archive(root: Path) -> Path:
    """A minimal restorable archive: manifest + checksummed complete dump."""
    archive = root / "archive"
    archive.mkdir(exist_ok=True)
    (archive / "database.sql").write_bytes(_COMPLETE_DUMP)
    manifest = {
        "timestamp": "2024-01-01T00:00:00+00:00",
        "backup_type": "full",
        "db_version": "PostgreSQL 16.0",
        "schema_versions": ["rev1"],
        "file_checksums": {"database.sql": hashlib.sha256(_COMPLETE_DUMP).hexdigest()},
    }
    (archive / "backup-info.json").write_text(json.dumps(manifest), encoding="utf-8")
    (archive / "checkpoints.json").write_text("[]", encoding="utf-8")
    return archive


def _restore_options(archive: Path, data_dir: Path) -> Any:
    from farna.cli import backup as backup_mod

    return backup_mod._RestoreOptions(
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


class TestBundledTargetDetectionSources:
    """Bundled-target detection reads the SAME endpoint sources as the URL.

    A detection that read only ``config.env``'s ``DATABASE_ADMIN_URL`` would
    report a state/secrets-only (or derived-owner) data dir as external.
    """

    def test_no_data_dir_is_never_the_bundled_cluster(self) -> None:
        from farna.cli import backup as backup_mod

        assert backup_mod._launcher_admin_url_for_detection(None) is None

    def test_a_state_and_secrets_only_data_dir_supplies_the_bundled_admin_url(self, tmp_path: Path) -> None:
        from farna.cli import backup as backup_mod

        data_dir = _n1_data_dir(tmp_path)

        assert backup_mod._launcher_admin_url_for_detection(data_dir) == f"postgresql+asyncpg://farna_control:{_N1_PASSWORD}@127.0.0.1:15432/farna_control"

    def test_a_config_app_url_only_data_dir_derives_the_owner_url(self, tmp_path: Path) -> None:
        from farna.cli import backup as backup_mod

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "config.env").write_text(
            "DATABASE_URL=postgresql+asyncpg://farna_control_app:pw@127.0.0.1:15432/farna_control\n",
            encoding="utf-8",
        )

        assert backup_mod._launcher_admin_url_for_detection(data_dir) == "postgresql+asyncpg://farna_control:pw@127.0.0.1:15432/farna_control"

    def test_a_data_dir_that_cannot_name_an_endpoint_is_not_bundled(self, tmp_path: Path) -> None:
        """The resolver's refusal is suppressed here; it is not detection's to make."""
        from farna.cli import backup as backup_mod

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "pgdata").mkdir()
        (data_dir / "pgdata" / "PG_VERSION").write_text("16\n", encoding="utf-8")

        assert backup_mod._launcher_admin_url_for_detection(data_dir) is None


class TestStateOnlyRestoreEntersTheBundledWindow:
    """FAR-3088 review: detection must use the SAME resolution sources as the URL.

    The launcher stop takes the bundled PostgreSQL down with it, so the dump and
    the replay need it back. Detection that read only ``config.env``'s
    ``DATABASE_ADMIN_URL`` left a state/secrets-only data dir looking external:
    the restore stopped the stack, never opened the window, and then dumped and
    replayed against a stopped server.
    """

    def test_a_state_and_secrets_only_data_dir_enters_the_bundled_window(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        from farna.cli import backup as backup_mod

        _native_shell(monkeypatch, tmp_path)
        data_dir = _n1_data_dir(tmp_path)
        archive = _restore_archive(tmp_path)
        order: list[str] = []

        @contextlib.contextmanager
        def _window(cluster_data_dir: Path, _raw_url: str) -> Any:
            assert cluster_data_dir == data_dir, "the window must serve the data dir the stop tore down"
            order.append("window_up")
            try:
                yield
            finally:
                order.append("window_down")

        monkeypatch.setattr(backup_mod, "_validate_targets", lambda *_a, **_k: True)
        monkeypatch.setattr(backup_mod, "_acquire_data_lock", lambda *_a, **_k: MagicMock())
        monkeypatch.setattr(backup_mod, "_stop_launcher_writers", lambda _d: order.append("stop") or True)
        monkeypatch.setattr(backup_mod, "_bundled_cluster_for_restore", _window)
        monkeypatch.setattr(backup_mod, "_safety_dump", lambda *_a, **_k: order.append("safety_dump"))
        monkeypatch.setattr(backup_mod, "_restore_cluster", lambda *_a, **_k: order.append("replay"))
        monkeypatch.setattr(backup_mod, "_ensure_restore_posture", lambda *_a, **_k: order.append("posture"))
        monkeypatch.setattr(backup_mod, "_restore_data_dir", lambda *_a, **_k: order.append("adopt"))
        monkeypatch.setattr(backup_mod, "_begin_restore_protocol", lambda *_a, **_k: None)
        monkeypatch.setattr(backup_mod, "_mark_restore_committed", lambda *_a, **_k: None)
        monkeypatch.setattr(backup_mod, "_mark_restore_step", lambda *_a, **_k: None)

        backup_mod._run_restore(_restore_options(archive, data_dir))

        # The window is up for the dump and the replay, and closed before the
        # launcher artefacts are adopted; the writers stay stopped.
        assert order == ["stop", "window_up", "safety_dump", "replay", "posture", "window_down", "adopt"], order
        assert f"farna-control start --data-dir {data_dir}" in capsys.readouterr().out


class TestIdentityRefusalPrecedesResolution:
    """Manifest/instance-identity refusal must happen before any connection is resolved."""

    def test_an_instance_identity_mismatch_is_refused_before_the_url_is_resolved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.cli import backup as backup_mod

        _native_shell(monkeypatch, tmp_path)
        archive = _restore_archive(tmp_path)
        manifest_path = archive / "backup-info.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["launcher_snapshot"] = {"state_mac": "archive-instance"}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "state.json").write_text(json.dumps({"mac": "target-instance"}), encoding="utf-8")

        resolved: list[str] = []

        def _resolver(*_args: Any, **_kwargs: Any) -> str:
            resolved.append("resolved")
            raise AssertionError("the identity refusal must precede connection resolution")

        monkeypatch.setattr(backup_mod, "_resolve_url", _resolver)

        with pytest.raises(click.ClickException, match="Instance identity MISMATCH"):
            backup_mod._run_restore(_restore_options(archive, data_dir))

        assert not resolved, "the resolver must not run before the identity check refuses"
