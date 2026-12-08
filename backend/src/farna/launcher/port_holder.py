"""Identify the process holding a TCP listener (best effort, FAR-3069).

The SAQ system worker binds its health endpoint to ``127.0.0.1:8081``. When
another process already holds that port the worker cannot start, and before
FAR-3069 it simply crashed and was retried until the supervisor's crash cap
turned a one-off bind collision into TERMINAL degraded state. Naming the
process that holds the port is what turns that dead end into an actionable
message, so this module answers exactly one question: which PID is listening
on this port?

Two mechanisms, one per supported platform:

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
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "PortHolder",
    "describe_port_holder",
    "find_port_holder",
    "port_holder_lookup_available",
]

# `lsof` is a short-lived query; a hung one must never block the failing
# worker's own error path.
_LSOF_TIMEOUT_SECONDS = 5.0
_SOCKET_INODE_PATTERN = re.compile(r"^socket:\[(\d+)\]$")
_LISTEN_STATE = "0A"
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


def find_port_holder(host: str, port: int, *, timeout: float = _LSOF_TIMEOUT_SECONDS) -> PortHolder | None:
    """The process listening on *host*:*port*, or None when undeterminable.

    Only a listener that would actually collide with a bind on *host* counts:
    a wildcard listener (``0.0.0.0`` / ``::``) and a loopback listener both do,
    while a process listening on some other interface does not. Answering
    None is always safe; naming the wrong process is not.
    """
    if sys.platform == "linux":
        return _linux_port_holder(port)
    if sys.platform == "darwin":
        return _lsof_port_holder(port, timeout=timeout)
    return None


# ---------------------------------------------------------------------------
# Linux: /proc/net/tcp inode -> the owning /proc/<pid>/fd
# ---------------------------------------------------------------------------


def _linux_port_holder(port: int) -> PortHolder | None:
    inodes = _linux_listen_inodes(port)
    if not inodes:
        return None
    for entry in _proc_entries():
        pid = int(entry.name)
        inode = _pid_socket_inode(pid, inodes)
        if inode is None:
            continue
        return PortHolder(pid=pid, command=_proc_command(pid))
    return None


def _proc_entries() -> list[Path]:
    try:
        return [entry for entry in Path("/proc").iterdir() if entry.name.isdigit()]
    except OSError:
        return []


def _linux_listen_inodes(port: int) -> set[str]:
    """Socket inodes of every LISTEN entry on *port* (v4 + v6 tables)."""
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        ipv6 = table.endswith("tcp6")
        for fields in _parse_proc_net_table(table):
            inode = _listen_inode_for_row(fields, port, ipv6=ipv6)
            if inode is not None:
                inodes.add(inode)
    return inodes


def _listen_inode_for_row(fields: list[str], port: int, *, ipv6: bool) -> str | None:
    """The socket inode when *fields* is a matching LISTEN row, else ``None``.

    A row matches only when it has enough columns, sits in the LISTEN state,
    binds *port*, is on an address a ``127.0.0.1`` bind would collide with, and
    carries a numeric inode. Each guard returns early, so this is a flat
    sequence of checks and the caller's loop stays a plain ``for`` with one
    ``if``.
    """
    if len(fields) < 10:
        return None
    local_address, state, inode = fields[1], fields[3], fields[9]
    if state != _LISTEN_STATE:
        return None
    if _local_port(local_address) != port:
        return None
    if not _address_collides_with_loopback_bind(local_address, ipv6=ipv6):
        return None
    if not inode.isdigit():
        return None
    return inode


def _parse_proc_net_table(table: str) -> list[list[str]]:
    try:
        text = Path(table).read_text(encoding="ascii")
    except (OSError, ValueError):
        return []
    rows: list[list[str]] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if fields:
            rows.append(fields)
    return rows


def _local_port(local_address: str) -> int | None:
    _, _, hex_port = local_address.partition(":")
    try:
        return int(hex_port, 16)
    except ValueError:
        return None


def _address_collides_with_loopback_bind(local_address: str, *, ipv6: bool) -> bool:
    """True when a listener on this address blocks binding 127.0.0.1.

    A wildcard (all-zero) address does, and so does a loopback address. A
    listener bound only to an external interface does not, so naming its
    process would be a wrong answer.
    """
    hex_address, _, _ = local_address.partition(":")
    if not hex_address:
        return False
    padded = hex_address.upper()
    if set(padded) == {"0"}:
        return True
    if ipv6:
        return padded == _IPV6_LOOPBACK_HEX
    return padded == _IPV4_LOOPBACK_HEX


def _pid_socket_inode(pid: int, inodes: set[str]) -> str | None:
    fd_dir = Path("/proc") / str(pid) / "fd"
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
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip() or None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# macOS: lsof (libproc has no socket-ownership query)
# ---------------------------------------------------------------------------


def _lsof_port_holder(port: int, *, timeout: float) -> PortHolder | None:
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    argv = [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpcn"]
    try:
        result = subprocess.run(  # noqa: S603 — argv fully pinned, no shell
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_lsof_holder(result.stdout, port)


def _parse_lsof_holder(output: str, port: int) -> PortHolder | None:
    """Find the first process whose LISTEN socket is on a colliding address."""
    pid: int | None = None
    command: str | None = None
    for line in output.splitlines():
        if not line:
            continue
        kind, value = line[0], line[1:]
        if kind == "p":
            pid = int(value) if value.isdigit() else None
            command = None
        elif kind == "c":
            command = value or None
        elif kind == "n" and pid is not None and _lsof_name_collides(value, port):
            return PortHolder(pid=pid, command=command)
    return None


def _lsof_name_collides(name: str, port: int) -> bool:
    """True when an lsof NAME (``*:8081`` / ``127.0.0.1:8081``) collides."""
    host, _, port_text = name.rpartition(":")
    try:
        if int(port_text) != port:
            return False
    except ValueError:
        return False
    return host in {"*", "127.0.0.1", "[::1]", "[::]", "::1", "::"}
