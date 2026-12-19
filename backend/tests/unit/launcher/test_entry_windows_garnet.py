"""Windows Garnet adapter tests for the bundled Redis-compatible server (FAR-2323).

The Windows bundle ships GarnetServer (Microsoft, MIT, native .NET) instead of
the MSYS2-built Valkey. These tests pin the launcher side of the contract:

- the Windows required-binary tuple is PostgreSQL + GarnetServer (no
  redis-server/redis-cli), while POSIX keeps the existing Redis/Valkey tuple;
- the Windows server argv launches GarnetServer with an ABSOLUTE ``--config-import-path``
  and never carries the password on argv;
- the per-boot Garnet JSON config pins Port, loopback Address, Password auth,
  Lua, no persistence (EnableAOF=false) and a data-dir-confined CheckpointDir;
- the Windows readiness probe is a raw RESP AUTH + PING over a socket, while
  POSIX keeps the redis-cli probe unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Self

import pytest

import farna.launcher.entry as entry_module
import farna.launcher.win_acl as win_acl
from farna.launcher import platform as platform_module
from farna.launcher.supervisor import ProbeOutcome
from tests.unit.launcher.test_win_acl import install_fake_win_acl


def _write_windows_binaries(bin_dir: Path) -> None:
    for name in ("initdb", "postgres", "pg_isready", "GarnetServer"):
        (bin_dir / f"{name}.exe").write_text("", encoding="utf-8")


# ---------------------------------------------------------------------------
# Required bundled binaries
# ---------------------------------------------------------------------------


def test_windows_required_binaries_use_garnet_and_drop_redis() -> None:
    assert entry_module.WINDOWS_REQUIRED_BUNDLED_BINARIES == ("initdb", "postgres", "pg_isready", "GarnetServer")
    assert "redis-server" not in entry_module.WINDOWS_REQUIRED_BUNDLED_BINARIES
    assert "redis-cli" not in entry_module.WINDOWS_REQUIRED_BUNDLED_BINARIES


def test_posix_required_binaries_are_unchanged() -> None:
    assert entry_module.POSIX_REQUIRED_BUNDLED_BINARIES == ("initdb", "postgres", "pg_isready", "redis-server", "redis-cli")


def test_required_bundled_binaries_resolves_per_platform() -> None:
    import sys

    expected = entry_module.WINDOWS_REQUIRED_BUNDLED_BINARIES if sys.platform == "win32" else entry_module.POSIX_REQUIRED_BUNDLED_BINARIES
    assert expected == entry_module.REQUIRED_BUNDLED_BINARIES


def test_verify_bundled_binaries_on_windows_accepts_garnet_without_redis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    _write_windows_binaries(tmp_path)

    assert entry_module._verify_bundled_binaries(tmp_path) is None


def test_verify_bundled_binaries_on_windows_refuses_missing_garnet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher.entry import BootError

    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    for name in ("initdb", "postgres", "pg_isready", "redis-server", "redis-cli"):
        (tmp_path / f"{name}.exe").write_text("", encoding="utf-8")

    with pytest.raises(BootError, match=r"GarnetServer"):
        entry_module._verify_bundled_binaries(tmp_path)


# ---------------------------------------------------------------------------
# Garnet argv + config
# ---------------------------------------------------------------------------


def test_windows_server_argv_runs_garnet_with_absolute_config_and_no_password_on_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    install_fake_win_acl(monkeypatch)
    password = "sekrit-garnet-pw"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.chdir(tmp_path)

    argv = entry_module._redis_server_argv(bin_dir, 16379, password, Path("data"))

    assert Path(argv[0]) == bin_dir / "GarnetServer.exe"
    assert argv[1:3] == ["--config-import-path", argv[2]]
    assert argv[3:5] == ["--config-import-format", "GarnetConf"]
    config_path = Path(argv[2])
    assert config_path.is_absolute()
    assert config_path.parent == (tmp_path / "data").resolve()
    assert password not in " ".join(argv)
    assert all("redis-server" not in part and "redis-cli" not in part for part in argv)


def test_windows_garnet_config_pins_loopback_password_lua_and_no_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    fake = install_fake_win_acl(monkeypatch)
    password = "sekrit-garnet-pw"

    conf_path = entry_module._write_garnet_conf(tmp_path, 16379, password)

    assert (str(conf_path), fake.sid) in fake.set_calls
    assert conf_path == tmp_path / entry_module.GARNET_CONF_FILENAME
    config: dict[str, Any] = json.loads(conf_path.read_text(encoding="utf-8"))
    assert config["Port"] == 16379
    assert config["Address"] == "127.0.0.1"
    assert config["AuthenticationMode"] == "Password"
    assert config["Password"] == password
    assert config["EnableLua"] is True
    assert config["EnableAOF"] is False
    checkpoint_dir = Path(config["CheckpointDir"])
    assert checkpoint_dir.is_absolute()
    assert checkpoint_dir == (tmp_path / entry_module.GARNET_CHECKPOINT_DIR_NAME).resolve()
    assert checkpoint_dir.is_dir()
    # LogDir is rejected by Garnet without tiered storage, so it must be absent.
    assert "LogDir" not in config


def test_windows_garnet_config_dacl_failure_fails_the_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("denied")

    with pytest.raises(win_acl.WindowsAclError, match="denied"):
        entry_module._write_garnet_conf(tmp_path, 16379, "secret-pass")

    assert not (tmp_path / entry_module.GARNET_CONF_FILENAME).exists()


# ---------------------------------------------------------------------------
# Probe: Windows RESP PING vs POSIX redis-cli
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, replies: list[bytes]) -> None:
        self._replies = iter(replies)
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        return None

    def readline(self) -> bytes:
        return next(self._replies)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _ErrorStream:
    """A fake RESP stream whose first readline raises the given error."""

    def __init__(self, error: BaseException, replies: list[bytes] | None = None) -> None:
        self._error = error
        self._replies = list(replies) if replies else []
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        return None

    def readline(self) -> bytes:
        if self._replies:
            return self._replies.pop(0)
        raise self._error

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeSocket:
    def __init__(self, stream: _FakeStream | _ErrorStream) -> None:
        self._stream = stream
        self.timeout: float | None = None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def makefile(self, mode: str) -> _FakeStream | _ErrorStream:
        assert mode == "rwb"
        return self._stream

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def test_resp_ping_authenticates_and_returns_true_on_pong(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _FakeStream([b"+OK\r\n", b"+PONG\r\n"])
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is True

    assert b"*2\r\n$4\r\nAUTH\r\n$2\r\npw\r\n" in stream.written
    assert b"*1\r\n$4\r\nPING\r\n" in stream.written


def test_resp_ping_returns_false_when_auth_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _FakeStream([b"-WRONGPASS invalid password\r\n"])
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "wrong") is False
    # Only AUTH was sent - PING is never issued on a failed auth.
    assert all(b"PING" not in chunk for chunk in stream.written)


def test_resp_ping_returns_false_when_ping_is_not_pong(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _FakeStream([b"+OK\r\n", b"-ERR something\r\n"])
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is False


def test_resp_ping_returns_false_when_the_server_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr("socket.create_connection", refuse)

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is False


def test_resp_ping_returns_false_on_plain_oserror_econnrefused(monkeypatch: pytest.MonkeyPatch) -> None:
    import errno

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ECONNREFUSED, "refused")

    monkeypatch.setattr("socket.create_connection", refuse)

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is False


def test_resp_ping_maps_connect_timeout_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def time_out(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("timed out")

    monkeypatch.setattr("socket.create_connection", time_out)

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_resp_ping_maps_read_timeout_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _ErrorStream(TimeoutError("timed out"))
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_resp_ping_maps_read_timeout_during_ping_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _ErrorStream(TimeoutError("timed out"), replies=[b"+OK\r\n"])
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_resp_ping_maps_connection_reset_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def reset(*_args: object, **_kwargs: object) -> None:
        raise ConnectionResetError("reset")

    monkeypatch.setattr("socket.create_connection", reset)

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_resp_ping_maps_connection_reset_on_read_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _ErrorStream(ConnectionResetError("reset"))
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: _FakeSocket(stream))

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_resp_ping_maps_other_socket_oserror_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise OSError("unexpected socket failure")

    monkeypatch.setattr("socket.create_connection", broken)

    assert entry_module._resp_ping("127.0.0.1", 16379, "pw") is ProbeOutcome.UNAVAILABLE


def test_windows_ping_probe_uses_resp_ping_not_redis_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    calls: list[tuple[str, int, str]] = []

    def fake_resp_ping(host: str, port: int, password: str) -> bool | ProbeOutcome:
        calls.append((host, port, password))
        return True

    monkeypatch.setattr(entry_module, "_resp_ping", fake_resp_ping)

    probe = entry_module._redis_ping_probe(tmp_path, 16379, "pw")

    assert probe() is True
    assert calls == [("127.0.0.1", 16379, "pw")]


def test_windows_ping_probe_passes_unavailable_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    monkeypatch.setattr(entry_module, "_resp_ping", lambda *_args, **_kwargs: ProbeOutcome.UNAVAILABLE)

    probe = entry_module._redis_ping_probe(tmp_path, 16379, "pw")

    assert probe() is ProbeOutcome.UNAVAILABLE


def test_posix_ping_probe_keeps_redis_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    recorded: dict[str, object] = {}

    def fake_run(argv: list[str], *, env: dict[str, str] | None = None, expect: str | None = None) -> ProbeOutcome:
        recorded["argv"] = argv
        recorded["env"] = env
        recorded["expect"] = expect
        return ProbeOutcome.HEALTHY

    monkeypatch.setattr(entry_module, "_run_probe_command", fake_run)

    probe = entry_module._redis_ping_probe(tmp_path, 16379, "pw")

    assert probe() is ProbeOutcome.HEALTHY
    assert recorded["argv"] == [str(tmp_path / "redis-cli"), "-h", "127.0.0.1", "-p", "16379", "PING"]
    assert recorded["env"] == {"REDISCLI_AUTH": "pw"}
    assert recorded["expect"] == "PONG"


def test_posix_server_argv_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)

    argv = entry_module._redis_server_argv(tmp_path, 16379, "pw", tmp_path)

    assert Path(argv[0]) == tmp_path / "redis-server"
    assert Path(argv[1]).parent == tmp_path
    content = Path(argv[1]).read_text(encoding="utf-8")
    assert "requirepass pw" in content
    assert f"dir {entry_module._redis_quote(str(tmp_path / entry_module.REDIS_DIR_NAME))}" in content


# ---------------------------------------------------------------------------
# Bundled-service environment allowlist on Windows (FAR-2346)
# ---------------------------------------------------------------------------


_WINDOWS_SYSTEM_ENV = {
    "SystemRoot": r"C:\Windows",
    "WinDir": r"C:\Windows",
    "SystemDrive": "C:",
    "userprofile": r"C:\Users\dev",
    "APPDATA": r"C:\Users\dev\AppData\Roaming",
    "LocalAppData": r"C:\Users\dev\AppData\Local",
    "Temp": r"C:\Users\dev\AppData\Local\Temp",
    "TMP": r"C:\Temp",
    "PathExt": ".COM;.EXE;.BAT;.CMD",
    "Path": r"C:\bundle\bin",
}

_EXCLUDED_OPERATOR_ENV = {
    "http_proxy": "http://proxy:3128",
    "HTTPS_PROXY": "http://proxy:3128",
    "NO_PROXY": "localhost,127.0.0.1",
    "SOME_SECRET_TOKEN": "operator-secret",
    "FARNA_CONTROL_DATABASE_URL": "postgresql://user:secret@host/db",
}


def test_windows_bundled_service_env_delivers_system_vars_case_insensitively(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows system variables are matched case-insensitively; proxy and secret vars stay out."""
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)

    env = entry_module._bundled_service_env({**_WINDOWS_SYSTEM_ENV, **_EXCLUDED_OPERATOR_ENV})

    assert env == {
        "PATH": r"C:\bundle\bin",
        "SYSTEMROOT": r"C:\Windows",
        "SYSTEMDRIVE": "C:",
        "WINDIR": r"C:\Windows",
        "TEMP": r"C:\Users\dev\AppData\Local\Temp",
        "TMP": r"C:\Temp",
        "USERPROFILE": r"C:\Users\dev",
        "APPDATA": r"C:\Users\dev\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\dev\AppData\Local",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
    assert "NO_PROXY" not in env
    assert "SOME_SECRET_TOKEN" not in env
    assert "FARNA_CONTROL_DATABASE_URL" not in env


class _LauncherState:
    postgres_port = 15432
    redis_port = 16379


class _SupervisorKnobs:
    pg_fast_shutdown_timeout = 15.0


class _Secrets:
    redis_password = "pw"


def test_windows_postgres_and_garnet_children_receive_system_env_and_drop_proxy_and_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    pg_child = entry_module._postgres_child(_LauncherState(), Path("pgdata"), Path("bin"), _SupervisorKnobs())
    redis_child = entry_module._redis_child(_LauncherState(), _Secrets(), Path("bin"), Path("data"))
    base = {**_WINDOWS_SYSTEM_ENV, **_EXCLUDED_OPERATOR_ENV}

    for builder in (pg_child.env_builder, redis_child.env_builder):
        env = builder(base)
        assert env["SYSTEMROOT"] == r"C:\Windows"
        assert env["USERPROFILE"] == r"C:\Users\dev"
        assert env["APPDATA"] == r"C:\Users\dev\AppData\Roaming"
        assert env["LOCALAPPDATA"] == r"C:\Users\dev\AppData\Local"
        assert env["TEMP"] == r"C:\Users\dev\AppData\Local\Temp"
        assert env["TMP"] == r"C:\Temp"
        assert env["WINDIR"] == r"C:\Windows"
        assert env["SYSTEMDRIVE"] == "C:"
        assert env["PATHEXT"] == ".COM;.EXE;.BAT;.CMD"
        assert "HTTP_PROXY" not in env
        assert "HTTPS_PROXY" not in env
        assert "NO_PROXY" not in env
        assert "SOME_SECRET_TOKEN" not in env


def test_posix_bundled_service_env_still_excludes_windows_system_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    base = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": "/tmp",
        "SYSTEMROOT": r"C:\Windows",
        "USERPROFILE": r"C:\Users\dev",
        "APPDATA": r"C:\Users\dev\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\dev\AppData\Local",
        "TEMP": r"C:\Temp",
        "TMP": r"C:\Temp",
        "WINDIR": r"C:\Windows",
        "SYSTEMDRIVE": "C:",
        "PATHEXT": ".EXE",
        **_EXCLUDED_OPERATOR_ENV,
    }

    env = entry_module._bundled_service_env(base)

    assert env == {"PATH": "/usr/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TMPDIR": "/tmp"}
