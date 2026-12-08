"""FAR-3069: the shared listener-table parsers.

One source of truth for the ``/proc/net/tcp{,6}`` row format and the lsof LISTEN
row format, consumed by both the port-holder lookup and the doctor. These tests
drive the real parsers with synthetic table text — no ``/proc`` and no real
``lsof`` — so every format branch is pinned without depending on the host.
"""

from __future__ import annotations

import socket
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from farna.launcher import listener_table as lt

_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"


def _proc_line(local: str, *, state: str = "0A", inode: str = "12345") -> str:
    """One /proc/net/tcp{,6} data row (10 columns; ``inode`` is column 10)."""
    return f"   0: {local} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 1000 0 {inode}"


def _table(*lines: str) -> str:
    return "\n".join([_HEADER, *lines]) + "\n"


# ---------------------------------------------------------------------------
# /proc parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("local", "family", "expected_hex"),
    [
        ("0100007F:1F90", socket.AF_INET, "0100007F"),  # 127.0.0.1:8080
        ("00000000:1F90", socket.AF_INET, "00000000"),  # 0.0.0.0 wildcard
        (
            "00000000000000000000000001000000:1F90",
            socket.AF_INET6,
            "00000000000000000000000001000000",  # ::1
        ),
        ("00000000000000000000000000000000:1F90", socket.AF_INET6, "00000000000000000000000000000000"),  # :: wildcard
    ],
)
def test_parse_proc_listen_text_reads_a_listen_row(local: str, family: int, expected_hex: str) -> None:
    rows = lt.parse_proc_listen_text(_table(_proc_line(local, inode="999")), 8080, family=family)

    assert len(rows) == 1
    assert rows[0].address_hex == expected_hex
    assert rows[0].family == family
    assert rows[0].inode == "999"


@pytest.mark.parametrize(
    "local",
    [
        "0100007F:1F90",
        "00000000:1F90",
    ],
)
def test_parse_proc_listen_text_skips_non_listen_and_other_ports(local: str) -> None:
    text = _table(
        _proc_line(local, state="01"),  # ESTABLISHED, not LISTEN
        _proc_line("0100007F:0001"),  # LISTEN, but a different port
    )

    assert not lt.parse_proc_listen_text(text, 8080, family=socket.AF_INET)


@pytest.mark.parametrize(
    "bad_row",
    [
        "   0: 0100007F:1F90 00000000:0000",  # too few columns
        "   0: 0100007F 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1",  # no addr:port split
        "   0: 0100007F: 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1",  # empty port
        "   0: 0100007F:ZZZZ 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1",  # non-hex port
    ],
)
def test_parse_proc_listen_text_skips_malformed_rows(bad_row: str) -> None:
    text = _table(bad_row, _proc_line("0100007F:1F90", inode="42"))

    rows = lt.parse_proc_listen_text(text, 8080, family=socket.AF_INET)

    assert [row.inode for row in rows] == ["42"]


def test_parse_proc_listen_text_missing_inode_column_is_none() -> None:
    # A short row (4 columns) is a LISTEN on the port but carries no inode.
    text = _table("   0: 0100007F:1F90 00000000:0000 0A")

    rows = lt.parse_proc_listen_text(text, 8080, family=socket.AF_INET)

    assert len(rows) == 1
    assert rows[0].inode is None


def test_parse_proc_listen_text_non_numeric_inode_is_none() -> None:
    text = _table(_proc_line("0100007F:1F90", inode="not-a-digit"))

    rows = lt.parse_proc_listen_text(text, 8080, family=socket.AF_INET)

    assert rows[0].inode is None


def test_read_proc_listen_rows_reads_a_file(tmp_path: Path) -> None:
    table = tmp_path / "tcp"
    table.write_text(_table(_proc_line("0100007F:1F90")), encoding="ascii")

    rows = lt.read_proc_listen_rows(table, 8080, family=socket.AF_INET)

    assert [row.address_hex for row in rows] == ["0100007F"]


def test_read_proc_listen_rows_missing_file_is_empty(tmp_path: Path) -> None:
    assert not lt.read_proc_listen_rows(tmp_path / "absent", 8080, family=socket.AF_INET)


def test_read_proc_listen_rows_undecodable_file_is_empty(tmp_path: Path) -> None:
    table = tmp_path / "tcp"
    table.write_bytes(b"\xff\xfe not ascii")

    assert not lt.read_proc_listen_rows(table, 8080, family=socket.AF_INET)


def test_decode_proc_address_ipv4_and_ipv6() -> None:
    assert lt.decode_proc_address("0100007F", socket.AF_INET) == "127.0.0.1"
    expected_ipv6 = socket.inet_ntop(socket.AF_INET6, struct.pack("<4I", 0, 0, 0, 1))
    assert lt.decode_proc_address("00000000000000000000000000000001", socket.AF_INET6) == expected_ipv6


# ---------------------------------------------------------------------------
# lsof parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1:8081 (LISTEN)",
            lt.LsofListener(host="127.0.0.1", pid=1234, command="postgres"),
        ),
        (
            "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1:8081",
            lt.LsofListener(host="127.0.0.1", pid=1234, command="postgres"),
        ),
        (
            "python3 4242 user 5u IPv6 0x0 0t0 TCP [::1]:8081 (LISTEN)",
            lt.LsofListener(host="::1", pid=4242, command="python3"),
        ),
        (
            "python3 4242 user 5u IPv6 0x0 0t0 TCP [::]:8081 (LISTEN)",
            lt.LsofListener(host="::", pid=4242, command="python3"),
        ),
        (
            "python3 4242 user 4u IPv4 0x0 0t0 TCP *:8081 (LISTEN)",
            lt.LsofListener(host="*", pid=4242, command="python3"),
        ),
        (
            "postgres xx dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1:8081 (LISTEN)",
            lt.LsofListener(host="127.0.0.1", pid=None, command="postgres"),
        ),
    ],
)
def test_parse_lsof_listen_row_reads_a_listener(line: str, expected: lt.LsofListener) -> None:
    assert lt.parse_lsof_listen_row(line, 8081) == expected


@pytest.mark.parametrize(
    "line",
    [
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",  # header
        "single",  # one column
        "",  # blank
        "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1:9999 (LISTEN)",  # other port
        "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1:abc (LISTEN)",  # non-numeric port
        "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP 127.0.0.1 (LISTEN)",  # no port separator
        "postgres 1234 dunca 7u IPv4 0x0 0t0 TCP :8081 (LISTEN)",  # empty host
    ],
)
def test_parse_lsof_listen_row_rejects_non_listeners(line: str) -> None:
    assert lt.parse_lsof_listen_row(line, 8081) is None


def test_lsof_listen_argv_pins_the_supported_invocation() -> None:
    assert lt.lsof_listen_argv("/usr/sbin/lsof", 8081) == ["/usr/sbin/lsof", "-nP", "-iTCP:8081", "-sTCP:LISTEN"]


def test_run_lsof_listeners_without_lsof_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lt.shutil, "which", lambda _name: None)

    assert lt.run_lsof_listeners(8081, timeout=1.0) is None


def test_run_lsof_listeners_spawn_failure_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lt.shutil, "which", lambda _name: "/usr/sbin/lsof")

    def _timeout(_argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd="lsof", timeout=1.0)

    monkeypatch.setattr(lt.subprocess, "run", _timeout)

    assert lt.run_lsof_listeners(8081, timeout=1.0) is None


def test_run_lsof_listeners_returns_the_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lt.shutil, "which", lambda _name: "/usr/sbin/lsof")
    monkeypatch.setattr(
        lt.subprocess,
        "run",
        lambda _argv, **_kwargs: SimpleNamespace(returncode=0, stdout="rows"),
    )

    assert lt.run_lsof_listeners(8081, timeout=1.0) == lt.LsofRun(returncode=0, stdout="rows")
