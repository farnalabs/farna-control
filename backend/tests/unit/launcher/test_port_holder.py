"""FAR-3069: port-holder lookup — real parsers, filesystem walk, platform dispatch.

The parsing is proven in ``test_listener_table``; these tests prove the pieces
that sit on top of it: the Linux ``/proc/<pid>/fd`` ownership walk (driven
against a temporary ``/proc`` tree with real symlinks), the lsof collision
filter, and the per-platform dispatch in :func:`find_port_holder`. Nothing here
monkeypatches ``find_port_holder`` itself.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.launcher import listener_table as lt
from farna.launcher import port_holder as ph
from farna.launcher.listener_table import LsofRun, ProcListenRow

_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"


def _proc_line(local: str, *, state: str = "0A", inode: str = "12345") -> str:
    return f"   0: {local} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 1000 0 {inode}"


def _write_table(path: Path, *lines: str) -> None:
    path.write_text("\n".join([_HEADER, *lines]) + "\n", encoding="ascii")


def _fake_proc_tree(tmp_path: Path, *, fd_target: str = "socket:[111]", comm: str | None = "worker") -> Path:
    """Build a miniature ``/proc``: net tables, one pid with a socket fd, comm."""
    net = tmp_path / "net"
    net.mkdir()
    _write_table(net / "tcp", _proc_line("0100007F:1F90", inode="111"))
    _write_table(net / "tcp6")
    pid_dir = tmp_path / "1"
    (pid_dir / "fd").mkdir(parents=True)
    (pid_dir / "fd" / "3").symlink_to(fd_target)
    if comm is not None:
        (pid_dir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    return tmp_path


def _point_at(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)
    monkeypatch.setattr(
        ph,
        "_PROC_TABLES",
        ((tree / "net" / "tcp", socket.AF_INET), (tree / "net" / "tcp6", socket.AF_INET6)),
    )


# ---------------------------------------------------------------------------
# describe / availability
# ---------------------------------------------------------------------------


def test_describe_port_holder_with_and_without_command() -> None:
    assert ph.describe_port_holder(ph.PortHolder(pid=42, command="python3")) == "PID 42 (python3)"
    assert ph.describe_port_holder(ph.PortHolder(pid=42)) == "PID 42"


def test_lookup_available_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    assert ph.port_holder_lookup_available() is True


def test_lookup_available_on_darwin_with_lsof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ph.shutil, "which", lambda _name: "/usr/sbin/lsof")

    assert ph.port_holder_lookup_available() is True


def test_lookup_available_on_darwin_without_lsof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ph.shutil, "which", lambda _name: None)

    assert ph.port_holder_lookup_available() is False


def test_lookup_unavailable_on_other_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    assert ph.port_holder_lookup_available() is False


# ---------------------------------------------------------------------------
# find_port_holder dispatch
# ---------------------------------------------------------------------------


def test_find_port_holder_dispatches_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    holder = ph.PortHolder(pid=7, command="worker")
    monkeypatch.setattr(ph, "_linux_port_holder", lambda _port: holder)

    assert ph.find_port_holder(8081) == holder


def test_find_port_holder_dispatches_darwin_and_passes_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    holder = ph.PortHolder(pid=9)
    seen: dict[str, float] = {}

    def _fake(port: int, *, timeout: float) -> ph.PortHolder:
        seen.update(port=port, timeout=timeout)
        return holder

    monkeypatch.setattr(ph, "_lsof_port_holder", _fake)

    assert ph.find_port_holder(8081, timeout=2.5) == holder
    assert seen == {"port": 8081, "timeout": 2.5}


def test_find_port_holder_unknown_platform_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    assert ph.find_port_holder(8081) is None


# ---------------------------------------------------------------------------
# Linux /proc ownership walk (real files, real symlinks)
# ---------------------------------------------------------------------------


def test_linux_port_holder_finds_the_owning_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _fake_proc_tree(tmp_path)
    _point_at(tree, monkeypatch)

    assert ph._linux_port_holder(8080) == ph.PortHolder(pid=1, command="worker")


def test_linux_port_holder_skips_a_pid_that_does_not_own_the_inode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _fake_proc_tree(tmp_path, fd_target="socket:[222]")
    _point_at(tree, monkeypatch)

    assert ph._linux_port_holder(8080) is None


def test_linux_port_holder_none_when_nothing_listens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _fake_proc_tree(tmp_path)
    _write_table(tree / "net" / "tcp")
    _point_at(tree, monkeypatch)

    assert ph._linux_port_holder(8080) is None


def test_proc_entries_missing_proc_root_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ph, "_PROC_ROOT", tmp_path / "absent")

    assert not ph._proc_entries()


def test_pid_socket_inode_missing_fd_dir_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path
    (tree / "7").mkdir()
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)

    assert ph._pid_socket_inode(7, {"111"}) is None


def test_pid_socket_inode_skips_a_descriptor_that_is_not_a_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path
    fd_dir = tree / "7" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "3").write_text("not a link", encoding="utf-8")
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)

    assert ph._pid_socket_inode(7, {"111"}) is None


def test_pid_socket_inode_returns_the_matching_inode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path
    fd_dir = tree / "7" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "3").symlink_to("socket:[111]")
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)

    assert ph._pid_socket_inode(7, {"111"}) == "111"


def test_proc_command_reads_comm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path
    (tree / "7").mkdir()
    (tree / "7" / "comm").write_text("python3.12\n", encoding="utf-8")
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)

    assert ph._proc_command(7) == "python3.12"


def test_proc_command_blank_comm_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path
    (tree / "7").mkdir()
    (tree / "7" / "comm").write_text("   \n", encoding="utf-8")
    monkeypatch.setattr(ph, "_PROC_ROOT", tree)

    assert ph._proc_command(7) is None


def test_proc_command_missing_comm_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ph, "_PROC_ROOT", tmp_path)

    assert ph._proc_command(7) is None


def test_linux_listen_inodes_keeps_only_colliding_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    net = tmp_path / "net"
    net.mkdir()
    _write_table(
        net / "tcp",
        _proc_line("00000000:1F90", inode="111"),  # wildcard v4 -> collides
        _proc_line("0100007F:1F90", inode="222"),  # loopback v4 -> collides
        _proc_line("0A000001:1F90", inode="333"),  # external v4 -> no
        _proc_line("00000000:1F90", state="01", inode="444"),  # not LISTEN -> no
    )
    _write_table(
        net / "tcp6",
        _proc_line("00000000000000000000000001000000:1F90", inode="555"),  # ::1 -> collides
        _proc_line("00000000000000000000000000000000:1F90", inode="666"),  # :: wildcard -> collides
        _proc_line("0000000000000000000000000000000A:1F90", inode="777"),  # external v6 -> no
    )
    _point_at(tmp_path, monkeypatch)

    assert ph._linux_listen_inodes(8080) == {"111", "222", "555", "666"}


def test_colliding_inodes_skips_missing_inode_and_external_address() -> None:
    rows = [
        ProcListenRow(socket.AF_INET, "0100007F", None),
        ProcListenRow(socket.AF_INET, "0A000001", "333"),
        ProcListenRow(socket.AF_INET, "0100007F", "222"),
    ]

    assert ph._colliding_inodes(rows, ipv6=False) == {"222"}


@pytest.mark.parametrize(
    ("host_hex", "ipv6", "expected"),
    [
        ("", False, False),
        ("00000000", False, True),
        ("0100007F", False, True),
        ("0A000001", False, False),
        ("00000000000000000000000000000000", True, True),
        ("00000000000000000000000001000000", True, True),
        ("0000000000000000000000000000000A", True, False),
    ],
)
def test_address_collides_with_loopback_bind(host_hex: str, ipv6: bool, expected: bool) -> None:
    assert ph._address_collides_with_loopback_bind(host_hex, ipv6=ipv6) is expected


# ---------------------------------------------------------------------------
# macOS lsof holder
# ---------------------------------------------------------------------------


def test_first_colliding_holder_parses_header_ipv6_and_skips_non_colliding() -> None:
    output = "\n".join(
        [
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",
            "sshd 11 root 3u IPv4 0x0 0t0 TCP 10.0.0.5:8081 (LISTEN)",  # external -> skip
            "python3 abcd user 4u IPv6 0x0 0t0 TCP [::1]:8081 (LISTEN)",  # no numeric pid -> skip
            "python3 4242 user 5u IPv6 0x0 0t0 TCP [::1]:8081 (LISTEN)",  # collides -> holder
        ]
    )

    assert ph._first_colliding_holder(output, 8081) == ph.PortHolder(pid=4242, command="python3")


def test_first_colliding_holder_none_when_no_row_collides() -> None:
    output = "\n".join(
        [
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",
            "sshd 11 root 3u IPv4 0x0 0t0 TCP 10.0.0.5:8081 (LISTEN)",
        ]
    )

    assert ph._first_colliding_holder(output, 8081) is None


def test_lsof_port_holder_unavailable_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ph, "run_lsof_listeners", lambda _port, *, timeout: None)

    assert ph._lsof_port_holder(8081, timeout=1.0) is None


def test_lsof_port_holder_nothing_found_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ph, "run_lsof_listeners", lambda _port, *, timeout: LsofRun(returncode=1, stdout=""))

    assert ph._lsof_port_holder(8081, timeout=1.0) is None


def test_lsof_port_holder_returns_the_colliding_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    output = "\n".join(
        [
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",
            "python3 4242 user 5u IPv4 0x0 0t0 TCP 127.0.0.1:8081 (LISTEN)",
        ]
    )
    monkeypatch.setattr(ph, "run_lsof_listeners", lambda _port, *, timeout: LsofRun(returncode=0, stdout=output))

    assert ph._lsof_port_holder(8081, timeout=1.0) == ph.PortHolder(pid=4242, command="python3")


def test_find_port_holder_darwin_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real runner + real parser + real holder filter, only lsof faked."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(lt.shutil, "which", lambda _name: "/usr/sbin/lsof")
    stdout = "\n".join(
        [
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",
            "python3 4242 user 5u IPv4 0x0 0t0 TCP 127.0.0.1:8081 (LISTEN)",
        ]
    )
    monkeypatch.setattr(
        lt.subprocess,
        "run",
        lambda _argv, **_kwargs: SimpleNamespace(returncode=0, stdout=stdout),
    )

    assert ph.find_port_holder(8081) == ph.PortHolder(pid=4242, command="python3")
