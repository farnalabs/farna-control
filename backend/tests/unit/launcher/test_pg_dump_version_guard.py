"""FAR-2867 M4: the pg_dump client/server version guard.

The bundled client is PostgreSQL 16; a 17 or 18 server needs a client at least
as new, otherwise pg_dump refuses part-way through the dump. These tests pin the
guard that runs before BOTH dump producers (``farna-control backup`` and the
pre-upgrade snapshot), including its fallback to a matching versioned client on
the host and its "unknown version never blocks" degradation.
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.launcher import upgrade as upgrade_module

_URL = "postgresql://owner:secret@127.0.0.1:15432/farna_control"


def _pin(
    monkeypatch: pytest.MonkeyPatch,
    *,
    client: int | None,
    server: int | None,
    replacement: str | None = None,
) -> None:
    monkeypatch.setattr(upgrade_module, "pg_dump_client_major", lambda _executable: client)
    monkeypatch.setattr(upgrade_module, "server_major_version", lambda _url, **_kwargs: server)
    monkeypatch.setattr(upgrade_module, "_find_matching_pg_dump", lambda _major: replacement)


class _FakeProcess:
    def __init__(self, stdout: Any) -> None:
        self._stdout = stdout

    def communicate(self, timeout: int | None = None) -> tuple[Any, str]:
        return self._stdout, ""

    def kill(self) -> None:
        return None


def _pin_version_output(monkeypatch: pytest.MonkeyPatch, stdout: Any) -> None:
    monkeypatch.setattr(upgrade_module.shutil, "which", lambda _name: "/usr/bin/pg_dump")
    monkeypatch.setattr(upgrade_module.subprocess, "Popen", lambda *_args, **_kwargs: _FakeProcess(stdout))


class TestParsePgDumpMajor:
    def test_parses_postgresql_16(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin_version_output(monkeypatch, "pg_dump (PostgreSQL) 16.4 (Debian 16.4-1)\n")
        assert upgrade_module.pg_dump_client_major("pg_dump") == 16

    def test_parses_postgresql_17_with_a_distro_suffix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin_version_output(monkeypatch, "pg_dump (PostgreSQL) 17.2\n")
        assert upgrade_module.pg_dump_client_major("pg_dump") == 17

    def test_unrecognised_output_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin_version_output(monkeypatch, "not a pg_dump version line\n")
        assert upgrade_module.pg_dump_client_major("pg_dump") is None

    def test_non_text_output_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin_version_output(monkeypatch, None)
        assert upgrade_module.pg_dump_client_major("pg_dump") is None

    def test_probe_failure_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(upgrade_module.shutil, "which", lambda _name: "/usr/bin/pg_dump")

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("cannot execute pg_dump")

        monkeypatch.setattr(upgrade_module.subprocess, "Popen", _boom)
        assert upgrade_module.pg_dump_client_major("pg_dump") is None


class TestPgDumpSupportsServer:
    def test_client_equal_to_server_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=17, server=17)
        assert upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump") == "/usr/bin/pg_dump"

    def test_client_newer_than_server_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=18, server=16)
        assert upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump") == "/usr/bin/pg_dump"

    def test_older_client_fails_with_the_install_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=16, server=18)
        with pytest.raises(RuntimeError, match="OLDER than the PostgreSQL 18 server"):
            upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump")
        with pytest.raises(RuntimeError, match="postgresql-client-18"):
            upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump")

    def test_older_client_uses_a_matching_system_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=16, server=18, replacement="/usr/lib/postgresql/18/bin/pg_dump")
        assert upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump") == "/usr/lib/postgresql/18/bin/pg_dump"

    def test_unknown_client_version_does_not_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=None, server=18)
        assert upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump") == "/usr/bin/pg_dump"

    def test_unknown_server_version_does_not_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin(monkeypatch, client=16, server=None)
        assert upgrade_module.assert_pg_dump_supports_server(_URL, "/usr/bin/pg_dump") == "/usr/bin/pg_dump"
