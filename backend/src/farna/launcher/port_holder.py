"""Identify the process holding a TCP listener (best effort, FAR-3069).

The SAQ system worker binds its health endpoint to ``127.0.0.1:8081``. When
another process already holds that port the worker cannot start, and before
FAR-3069 it simply crashed and was retried until the supervisor's crash cap
turned a one-off bind collision into TERMINAL degraded state. Naming the
process that holds the port is what turns that dead end into an actionable
message, so this module answers exactly one question: which PID is listening
on this loopback port?

The lookup is loopback-only by design: the worker binds ``127.0.0.1``, so only a
listener that would actually collide with that bind — a wildcard (``0.0.0.0`` /
``::``) or a loopback listener — is named. A process listening on some other
interface does not collide and is never named.

Two mechanisms, one per supported platform, both reading the shared listener
table in :mod:`farna.launcher.listener_table`:

* Linux reads ``/proc/net/tcp`` / ``/proc/net/tcp6`` for the socket inode of a
  matching LISTEN entry, then scans ``/proc/<pid>/fd`` for the ``socket:[inode]``
  link that owns it. This is pure stdlib and needs no external tool.
* macOS asks ``lsof`` (shipped with the OS) for the LISTEN entry, because
  libproc has no "who owns this socket" API.

Every failure mode answers ``None`` — no backend for the platform, an
unreadable table, a raced-away process, a missing or failing ``lsof``. ``None``
means "the holder could not be determined", never "nobody holds it": the
callers' messages distinguish those two cases, because a wrong PID is worse
than naming no PID.
"""

from __future__ import annotations

import re
import shutil
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

from farna.launcher.listener_table import (
    ProcListenRow,
    parse_lsof_listen_row,
    read_proc_listen_rows,
    run_lsof_listeners,
)

__all__ = [
    "PortHolder",
    "describe_port_holder",
    "find_port_holder",
    "loopback_port_is_free",
    "port_holder_lookup_available",
]

# `lsof` is a short-lived query; a hung one must never block the failing
# worker's own error path.
_LSOF_TIMEOUT_SECONDS = 5.0
_SOCKET_INODE_PATTERN = re.compile(r"^socket:\[(\d+)\]$")
_PROC_ROOT = Path("/proc")
# The /proc tables to read, each with the address family its rows use.
_PROC_TABLES: tuple[tuple[Path, int], ...] = (
    (Path("/proc/net/tcp"), socket.AF_INET),
    (Path("/proc/net/tcp6"), socket.AF_INET6),
)
# Addresses an lsof NAME can carry that a 127.0.0.1 bind would collide with.
_LOOPBACK_BIND_COLLISION_HOSTS = frozenset({"*", "127.0.0.1", "::1", "::"})
_IPV4_LOOPBACK_HEX = "0100007F"
_IPV6_LOOPBACK_HEX = "00000000000000000000000001000000"


@dataclass(frozen=True)
class PortHolder:
    """The process listening on a port (``command`` is best effort)."""

    pid: int
    command: str | None = None


def describe_port_holder(holder: PortHolder) -> str:
    """Render a holder for an operator message ("PID 4242 (python3.12)")."""
    if holder.command:
        return f"PID {holder.pid} ({holder.command})"
    return f"PID {holder.pid}"


def port_holder_lookup_available() -> bool:
    """True when this platform has a mechanism to name a port holder."""
    if sys.platform == "linux":
        return True
    if sys.platform == "darwin":
        return shutil.which("lsof") is not None
    return False


def find_port_holder(port: int, *, timeout: float = _LSOF_TIMEOUT_SECONDS) -> PortHolder | None:
    """The process holding the loopback port *port*, or None when undeterminable.

    The lookup is loopback-only: the worker binds ``127.0.0.1``, so only a
    wildcard (``0.0.0.0`` / ``::``) or loopback listener can collide with it.
    Answering None is always safe; naming the wrong process is not.
    """
    if sys.platform == "linux":
        return _linux_port_holder(port)
    if sys.platform == "darwin":
        return _lsof_port_holder(port, timeout=timeout)
    return None


def loopback_port_is_free(port: int, *, host: str = "127.0.0.1") -> bool:
    """True when a listener bind on ``host:port`` would succeed right now.

    This is the AUTHORITATIVE "is the port free" probe: it asks the kernel the
    same question the system worker's own bind asks, so it sees a wildcard or
    loopback listener (the only listeners that collide), and it deliberately
    omits ``SO_REUSEADDR`` — with it, a live listener would not be detected.
    :func:`find_port_holder` only NAMES the culprit; its ``None`` cannot
    distinguish "free" from "holder undeterminable", so it is never the probe.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


# ---------------------------------------------------------------------------
# Linux: /proc/net/tcp inode -> the owning /proc/<pid>/fd
# ---------------------------------------------------------------------------


def _linux_port_holder(port: int) -> PortHolder | None:
    inodes = _linux_listen_inodes(port)
    if not inodes:
        return None
    for entry in _proc_entries():
        pid = int(entry.name)
        if _pid_socket_inode(pid, inodes) is None:
            continue
        return PortHolder(pid=pid, command=_proc_command(pid))
    return None


def _linux_listen_inodes(port: int) -> set[str]:
    """Socket inodes of every colliding LISTEN entry on *port* (v4 + v6 tables)."""
    inodes: set[str] = set()
    for table, family in _PROC_TABLES:
        rows = read_proc_listen_rows(table, port, family=family)
        inodes.update(_colliding_inodes(rows, ipv6=family == socket.AF_INET6))
    return inodes


def _colliding_inodes(rows: list[ProcListenRow], *, ipv6: bool) -> set[str]:
    """Inodes of the rows a loopback bind would collide with."""
    inodes: set[str] = set()
    for row in rows:
        if row.inode is None:
            continue
        if not _address_collides_with_loopback_bind(row.address_hex, ipv6=ipv6):
            continue
        inodes.add(row.inode)
    return inodes


def _address_collides_with_loopback_bind(host_hex: str, *, ipv6: bool) -> bool:
    """True when a listener on this address blocks binding 127.0.0.1.

    A wildcard (all-zero) address does, and so does a loopback address. A
    listener bound only to an external interface does not, so naming its
    process would be a wrong answer.
    """
    if not host_hex:
        return False
    padded = host_hex.upper()
    if set(padded) == {"0"}:
        return True
    if ipv6:
        return padded == _IPV6_LOOPBACK_HEX
    return padded == _IPV4_LOOPBACK_HEX


def _proc_entries() -> list[Path]:
    try:
        return [entry for entry in _PROC_ROOT.iterdir() if entry.name.isdigit()]
    except OSError:
        return []


def _pid_socket_inode(pid: int, inodes: set[str]) -> str | None:
    fd_dir = _PROC_ROOT / str(pid) / "fd"
    try:
        descriptors = list(fd_dir.iterdir())
    except OSError:
        return None
    for descriptor in descriptors:
        try:
            target = descriptor.readlink().as_posix()
        except OSError:
            continue
        match = _SOCKET_INODE_PATTERN.match(target)
        if match is not None and match.group(1) in inodes:
            return match.group(1)
    return None


def _proc_command(pid: int) -> str | None:
    try:
        return (_PROC_ROOT / str(pid) / "comm").read_text(encoding="utf-8", errors="replace").strip() or None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# macOS: lsof (libproc has no socket-ownership query)
# ---------------------------------------------------------------------------


def _lsof_port_holder(port: int, *, timeout: float) -> PortHolder | None:
    run = run_lsof_listeners(port, timeout=timeout)
    if run is None or run.returncode != 0:
        return None
    return _first_colliding_holder(run.stdout, port)


def _first_colliding_holder(output: str, port: int) -> PortHolder | None:
    """The first process whose LISTEN socket is on a colliding address."""
    for line in output.splitlines():
        listener = parse_lsof_listen_row(line, port)
        if listener is None or listener.pid is None:
            continue
        if listener.host in _LOOPBACK_BIND_COLLISION_HOSTS:
            return PortHolder(pid=listener.pid, command=listener.command)
    return None
