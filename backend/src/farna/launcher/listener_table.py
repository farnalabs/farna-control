"""Single source of truth for the kernel TCP listener tables (FAR-3069).

Two launcher surfaces read the same two sources: the port-holder lookup
(:mod:`farna.launcher.port_holder`) and the doctor's port-owner audit
(:mod:`farna.launcher.doctor`). Linux reads ``/proc/net/tcp{,6}``; macOS reads
the system ``lsof`` LISTEN table. The FORMAT knowledge lives here once — how a
/proc row's columns are laid out, how an lsof row names its address, and the one
lsof invocation whose output this parser reads — so the two callers cannot
drift on a format detail. Each caller keeps its own policy for what a listener
means to it (the port-holder names a colliding PID; the doctor reports hosts).
"""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "LISTEN_STATE",
    "LsofListener",
    "LsofRun",
    "ProcListenRow",
    "decode_proc_address",
    "lsof_listen_argv",
    "parse_lsof_listen_row",
    "parse_proc_listen_text",
    "read_proc_listen_rows",
    "run_lsof_listeners",
]

# ``0A`` is TCP_LISTEN in the /proc/net/tcp{,6} state column.
LISTEN_STATE = "0A"

# The lsof flags whose row layout ``parse_lsof_listen_row`` reads: numeric ports,
# no host-name lookups, and only sockets in the LISTEN state.
_LSOF_FLAGS = ("-nP",)


@dataclass(frozen=True)
class ProcListenRow:
    """One LISTEN row on a port, as a ``/proc/net/tcp{,6}`` table describes it."""

    family: int
    address_hex: str
    inode: str | None


@dataclass(frozen=True)
class LsofListener:
    """One row of ``lsof -nP -iTCP:<port> -sTCP:LISTEN`` (default table format)."""

    host: str
    pid: int | None
    command: str | None


@dataclass(frozen=True)
class LsofRun:
    """The exit status and stdout of the shared lsof invocation."""

    returncode: int
    stdout: str


def decode_proc_address(host_hex: str, family: int) -> str:
    """Decode a /proc hex address into its textual form for *family*."""
    if family == socket.AF_INET:
        raw = struct.pack("<I", int(host_hex, 16))
        return socket.inet_ntop(socket.AF_INET, raw)
    words = [int(host_hex[i : i + 8], 16) for i in range(0, 32, 8)]
    raw = struct.pack("<4I", *words)
    return socket.inet_ntop(socket.AF_INET6, raw)


def parse_proc_listen_text(text: str, port: int, *, family: int) -> list[ProcListenRow]:
    """Every LISTEN row on *port* in one /proc net table's *text*.

    A malformed row (too few columns, no ``addr:port`` split, a non-hex port) is
    skipped: one corrupt line must not abort the whole table.
    """
    rows: list[ProcListenRow] = []
    for line in text.splitlines()[1:]:
        row = _parse_proc_listen_line(line, port, family)
        if row is not None:
            rows.append(row)
    return rows


def _parse_proc_listen_line(line: str, port: int, family: int) -> ProcListenRow | None:
    fields = line.split()
    if len(fields) < 4 or fields[3] != LISTEN_STATE:
        return None
    split = _split_local_address(fields[1])
    if split is None:
        return None
    host_hex, port_hex = split
    try:
        if int(port_hex, 16) != port:
            return None
    except ValueError:
        return None
    inode = fields[9] if len(fields) > 9 and fields[9].isdigit() else None
    return ProcListenRow(family=family, address_hex=host_hex, inode=inode)


def _split_local_address(local_address: str) -> tuple[str, str] | None:
    host_hex, sep, port_hex = local_address.partition(":")
    if not sep or not host_hex or not port_hex:
        return None
    return host_hex, port_hex


def read_proc_listen_rows(table: Path, port: int, *, family: int) -> list[ProcListenRow]:
    """LISTEN rows on *port* from one /proc net table file (empty when unreadable)."""
    try:
        text = table.read_text(encoding="ascii")
    except (OSError, ValueError):
        return []
    return parse_proc_listen_text(text, port, family=family)


def lsof_listen_argv(lsof: str, port: int) -> list[str]:
    """The one lsof argument vector whose output ``parse_lsof_listen_row`` reads."""
    return [lsof, *_LSOF_FLAGS, f"-iTCP:{port}", "-sTCP:LISTEN"]


def run_lsof_listeners(port: int, *, timeout: float) -> LsofRun | None:
    """Run the shared lsof query; ``None`` when lsof is absent or cannot run."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603  # argv pinned by lsof_listen_argv; no shell
            lsof_listen_argv(lsof, port),
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return LsofRun(returncode=result.returncode, stdout=result.stdout)


def parse_lsof_listen_row(line: str, port: int) -> LsofListener | None:
    """One default-format lsof row, or ``None`` when it is not a LISTEN on *port*.

    ``lsof -nP`` prints the bound address in its trailing NAME column, optionally
    followed by a ``(LISTEN)`` marker: ``127.0.0.1:15433``, ``[::1]:15433`` or
    ``*:15433`` (a wildcard bind). The header row and any non-matching row parse
    to ``None``.
    """
    fields = line.split()
    if len(fields) < 2:
        return None
    name = fields[-1]
    if name.startswith("("):
        name = fields[-2]
    host, sep, port_text = name.rpartition(":")
    if not sep or not host or not port_text.isdigit() or int(port_text) != port:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return LsofListener(host=host, pid=int(fields[1]) if fields[1].isdigit() else None, command=fields[0])
