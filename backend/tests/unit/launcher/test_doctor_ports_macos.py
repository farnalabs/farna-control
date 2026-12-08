"""FAR-3051: the ``ports`` check must inspect macOS listeners.

Before the fix, ``_probe_listening_on`` returned ``[]`` on every non-Linux host
(it only parsed ``/proc/net/tcp``), so ``check_ports`` reported a healthy macOS
install as "postgres/redis/api is NOT listening" and exited 1. These tests
drive the darwin ``lsof`` branch deterministically — ``shutil.which`` and
``subprocess.run`` are mocked, so no real lsof, and no network — and pin the
three-state contract:

* inspected, listeners found on loopback -> pass;
* inspected, listeners found outside loopback -> fail (foreign host named);
* inspected, nothing found -> FAIL, exactly as Linux does;
* this platform cannot be inspected -> an honest "not checked" that never
  claims the ports are fine.

The discriminating cases (they fail with the fix reverted, because the reverted
probe returns ``[]`` on darwin) are the pass-with-listeners case, the
honest-skip-without-lsof case, the wildcard-foreign case and every direct
``_probe_listening_on`` assertion below.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.launcher import doctor as doctor_module
from farna.launcher.doctor import check_ports
from farna.launcher.state import LauncherState

from .test_launcher_shared import all_pass_probes

_STATE = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)
_FAILING_PORTS = (("postgres", 15432), ("redis", 16379), ("api", 18000))


def _lsof_row(port: int, *, host: str) -> str:
    return f"postgres 1234 dunca 7u IPv4 0x0 0t0 TCP {host}:{port} (LISTEN)"


def _lsof_output(port: int, *, host: str) -> str:
    header = "COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME"
    return f"{header}\n{_lsof_row(port, host=host)}\n"


def _fake_run(*, host: str = "127.0.0.1", returncode: int = 0) -> Callable[..., SimpleNamespace]:
    """A ``subprocess.run`` stand-in answering per requested port.

    ``check_ports`` calls the probe once per configured port, and the argv
    carries ``-iTCP:<port>``; the fake reads that port so a single fake serves
    all three probes.
    """

    def _run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        port_arg = next(arg for arg in argv if arg.startswith("-iTCP:"))
        port = int(port_arg.split(":", 1)[1])
        if returncode != 0:
            return SimpleNamespace(returncode=returncode, stdout="")
        return SimpleNamespace(returncode=0, stdout=_lsof_output(port, host=host))

    return _run


def _force_darwin(monkeypatch: pytest.MonkeyPatch, *, lsof_present: bool = True) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(doctor_module.shutil, "which", lambda _name: "/usr/sbin/lsof" if lsof_present else None)


def _real_lsof_probes() -> doctor_module.DoctorProbes:
    return all_pass_probes(listening_on=doctor_module._probe_listening_on)


# ---------------------------------------------------------------------------
# check_ports over the real darwin probe
# ---------------------------------------------------------------------------


def test_darwin_lsof_listeners_make_ports_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _force_darwin(monkeypatch)
    monkeypatch.setattr(doctor_module.subprocess, "run", _fake_run(host="127.0.0.1"))

    result = check_ports(tmp_path, _STATE, _real_lsof_probes())

    assert result.ok is True
    assert "as configured" in result.detail


def test_darwin_lsof_no_listeners_makes_ports_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # lsof exit status 1 is its "nothing found" answer: a genuine empty result.
    _force_darwin(monkeypatch)
    monkeypatch.setattr(doctor_module.subprocess, "run", _fake_run(returncode=1))

    result = check_ports(tmp_path, _STATE, _real_lsof_probes())

    assert result.ok is False
    for name, port in _FAILING_PORTS:
        assert f"{name} is NOT listening on configured port {port}" in result.detail


def test_darwin_wildcard_bind_is_foreign_and_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _force_darwin(monkeypatch)
    monkeypatch.setattr(doctor_module.subprocess, "run", _fake_run(host="*"))

    result = check_ports(tmp_path, _STATE, _real_lsof_probes())

    assert result.ok is False
    assert "bound outside loopback on *" in result.detail


def test_darwin_without_lsof_is_an_honest_skip_never_a_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _force_darwin(monkeypatch, lsof_present=False)
    monkeypatch.setattr(doctor_module.subprocess, "run", _fake_run())

    probes = _real_lsof_probes()
    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None

    result = check_ports(tmp_path, _STATE, probes)

    assert result.ok is True
    assert "unavailable on this platform" in result.detail
    assert "not confirmed listening" in result.detail
    assert "as configured" not in result.detail


# ---------------------------------------------------------------------------
# _probe_listening_on — every failure mode is "unknown", never a crash or a pass
# ---------------------------------------------------------------------------


def test_darwin_lsof_other_nonzero_status_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_darwin(monkeypatch)
    monkeypatch.setattr(doctor_module.subprocess, "run", _fake_run(returncode=2))

    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None


def test_darwin_lsof_permission_error_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_darwin(monkeypatch)

    def _denied(_argv: list[str], **_kwargs: object) -> SimpleNamespace:
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(doctor_module.subprocess, "run", _denied)

    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None


def test_darwin_lsof_timeout_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_darwin(monkeypatch)

    def _timeout(_argv: list[str], **_kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd="lsof", timeout=10)

    monkeypatch.setattr(doctor_module.subprocess, "run", _timeout)

    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None


def test_other_platform_probe_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    # No listener-table probe is wired on Windows: honest unknown, never a
    # silent "nothing is listening" that would fail every port.
    monkeypatch.setattr(sys, "platform", "win32")

    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None


def test_darwin_lsof_unparseable_rows_are_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    # lsof matched something (exit 0) but no row is readable: do not claim
    # "nothing is bound".
    _force_darwin(monkeypatch)

    def _garbage(_argv: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="COMMAND PID USER\nnot-a-socket-row\n")

    monkeypatch.setattr(doctor_module.subprocess, "run", _garbage)

    assert doctor_module._probe_listening_on(_STATE.postgres_port) is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("postgres 1 u IPv4 0x0 0t0 TCP 127.0.0.1:15432 (LISTEN)", "127.0.0.1"),
        ("postgres 1 u IPv6 0x0 0t0 TCP [::1]:15432 (LISTEN)", "::1"),
        ("postgres 1 u IPv4 0x0 0t0 TCP *:15432 (LISTEN)", "*"),
        ("postgres 1 u IPv4 0x0 0t0 TCP 127.0.0.1:15432", "127.0.0.1"),
        ("COMMAND PID USER", None),
        ("postgres 1 u IPv4 0x0 0t0 TCP 127.0.0.1:9999 (LISTEN)", None),
    ],
)
def test_lsof_listen_host_parsing(line: str, expected: str | None) -> None:
    assert doctor_module._lsof_listen_host(line, 15432) == expected


# ---------------------------------------------------------------------------
# Linux path is untouched: it still reads /proc and empty still FAILS
# ---------------------------------------------------------------------------


def test_linux_branch_still_reads_proc_and_never_shells_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    invocations: list[list[str]] = []

    def _record(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        invocations.append(list(argv))
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(doctor_module.subprocess, "run", _record)
    monkeypatch.setattr(doctor_module, "_parse_listeners_from_proc", lambda port: [f"127.0.0.1:{port}"])

    assert doctor_module._probe_listening_on(_STATE.postgres_port) == ["127.0.0.1:15432"]
    assert not invocations  # no lsof on the Linux path


def test_linux_empty_proc_result_still_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(doctor_module, "_parse_listeners_from_proc", lambda _port: [])

    result = check_ports(tmp_path, _STATE, _real_lsof_probes())

    assert result.ok is False
    assert "postgres is NOT listening on configured port 15432" in result.detail
