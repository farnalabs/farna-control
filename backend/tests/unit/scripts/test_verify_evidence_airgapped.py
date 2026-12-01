"""Exercise ``scripts/verify-evidence-airgapped.sh``'s own network-absence proof (FAR-2966).

The script's central claim is that it *observes* the absence of a network before
verifying a pack. A previous version enumerated ``/sys/class/net``, which on an
unprivileged user namespace with an inherited ``/sys`` mount can still list the
host's interfaces, so the proof hard-failed on any normal host and the script
never reached the verify step. These tests pin the per-namespace ``/proc/net/dev``
reader and run the proof's decision logic for real:

* a valid pack (stub CLI prints ``VALID``, exits 0) verifies;
* a pack whose first line is ``INVALID`` is rejected even when the stub exits 0
  (``INVALID`` contains the substring ``VALID`` - the trap the script guards);
* a non-zero verify exit is rejected even when the first line reads ``VALID``;
* a reachable network is detected and the run fails;
* a non-loopback interface in the reported interface list is detected and fails.

Most cases drive ``--inner`` with an injected net-dev file and probe target, so
they are deterministic on any host and need no namespace. One end-to-end case
additionally runs the real ``unshare --map-root-user --net`` path when the kernel
allows it, so the isolation wiring itself is executed rather than asserted.
"""

from __future__ import annotations

import functools
import os
import socket
import subprocess
from pathlib import Path

import pytest

# Runs the shipped script under a real POSIX shell with a stub CLI first on
# FARNA_CONTROL_BIN; the single platform gate skips it on Windows.
pytestmark = pytest.mark.posix_only

#: Stub CLI that reports a valid pack and exits 0 - the happy path.
VALID_STUB = """\
#!/usr/bin/env bash
set -eu
printf 'VALID\\n  authorship:  ok\\n  files:       ok\\n  audit chain: ok\\n  manifest:    ok\\n'
exit 0
"""

#: Stub CLI that prints ``INVALID`` as its first line but still exits 0: the
#: substring trap a naive ``*VALID*`` match would fall for.
INVALID_ZERO_EXIT_STUB = """\
#!/usr/bin/env bash
set -eu
printf 'INVALID\\n  authorship:  FAILED\\n'
exit 0
"""

#: Stub CLI that reports ``VALID`` but exits non-zero: the exit status must
#: reject the run even though the first line looks acceptable.
NONZERO_EXIT_STUB = """\
#!/usr/bin/env bash
set -eu
printf 'VALID\\n  authorship:  ok\\n'
exit 1
"""


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "verify-evidence-airgapped.sh").is_file():
            return parent
    raise RuntimeError("Could not find repo root (scripts/verify-evidence-airgapped.sh)")


REPO_ROOT = _repo_root()
SCRIPT = REPO_ROOT / "scripts" / "verify-evidence-airgapped.sh"


def _write_stub(tmp_path: Path, body: str) -> Path:
    stub = tmp_path / "farna-control"
    # LF regardless of host: the shebang is the first thing the shell reads.
    stub.write_text(body, encoding="utf-8", newline="\n")
    stub.chmod(0o755)
    return stub


def _net_dev(tmp_path: Path, interfaces: list[str]) -> Path:
    """A ``/proc/net/dev`` document listing exactly ``interfaces``."""
    path = tmp_path / "net-dev"
    lines = [
        "Inter-|   Receive                                                |  Transmit",
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed",
    ]
    lines.extend(f"  {name}: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0" for name in interfaces)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _inputs(tmp_path: Path) -> tuple[Path, Path]:
    pack = tmp_path / "pack.json"
    pack.write_text("{}", encoding="utf-8")
    key = tmp_path / "verification-key.pem"
    key.write_text("-----BEGIN PUBLIC KEY-----\nstub\n-----END PUBLIC KEY-----\n", encoding="utf-8")
    return pack, key


def _closed_loopback_port() -> int:
    """A loopback port nothing is listening on, so a connect is refused at once."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _run_inner(
    tmp_path: Path,
    net_dev: Path,
    *,
    stub: Path,
    probe_address: str,
    probe_port: int,
) -> subprocess.CompletedProcess[str]:
    pack, key = _inputs(tmp_path)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_BIN": str(stub),
        "FARNA_AIRGAP_TEST_NET_DEV": str(net_dev),
        "FARNA_AIRGAP_TEST_PROBE_ADDRESS": probe_address,
        "FARNA_AIRGAP_TEST_PROBE_PORT": str(probe_port),
        "FARNA_AIRGAP_TEST_PROBE_TIMEOUT": "2",
    }
    return subprocess.run(  # noqa: S603 - fixed argv, repo script under test
        ["bash", str(SCRIPT), "--inner", str(pack), str(key)],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_valid_pack_verifies_using_proc_net_dev(tmp_path: Path) -> None:
    """A lone ``lo`` interface plus an unreachable probe lets a valid pack verify."""
    stub = _write_stub(tmp_path, VALID_STUB)
    result = _run_inner(
        tmp_path,
        _net_dev(tmp_path, ["lo"]),
        stub=stub,
        probe_address="127.0.0.1",
        probe_port=_closed_loopback_port(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "interfaces: lo" in result.stdout
    assert "network proof: TCP connect to 127.0.0.1:" in result.stdout
    assert "OK: the pack verified against the pre-published key with no network." in result.stdout


def test_exit_zero_invalid_is_still_rejected(tmp_path: Path) -> None:
    """``INVALID`` on the first line fails even though the CLI exited 0."""
    stub = _write_stub(tmp_path, INVALID_ZERO_EXIT_STUB)
    result = _run_inner(
        tmp_path,
        _net_dev(tmp_path, ["lo"]),
        stub=stub,
        probe_address="127.0.0.1",
        probe_port=_closed_loopback_port(),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "did not report VALID" in result.stdout + result.stderr


def test_nonzero_verify_exit_is_rejected(tmp_path: Path) -> None:
    """A non-zero CLI exit fails the run even when the first line says ``VALID``."""
    stub = _write_stub(tmp_path, NONZERO_EXIT_STUB)
    result = _run_inner(
        tmp_path,
        _net_dev(tmp_path, ["lo"]),
        stub=stub,
        probe_address="127.0.0.1",
        probe_port=_closed_loopback_port(),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "verification exited 1" in result.stdout + result.stderr


def test_reachable_network_is_detected(tmp_path: Path) -> None:
    """A successful TCP connect means the network is present, so the run fails."""
    stub = _write_stub(tmp_path, VALID_STUB)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = int(server.getsockname()[1])
        # net-dev claims only ``lo`` so the interface check passes and the TCP
        # probe is the thing that notices the live network.
        result = _run_inner(
            tmp_path,
            _net_dev(tmp_path, ["lo"]),
            stub=stub,
            probe_address="127.0.0.1",
            probe_port=port,
        )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "SUCCEEDED" in result.stdout + result.stderr


def test_non_loopback_interface_is_detected(tmp_path: Path) -> None:
    """A non-loopback interface in the reported list fails before any probe."""
    stub = _write_stub(tmp_path, VALID_STUB)
    result = _run_inner(
        tmp_path,
        _net_dev(tmp_path, ["lo", "eth0"]),
        stub=stub,
        probe_address="127.0.0.1",
        probe_port=_closed_loopback_port(),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "non-loopback interface" in result.stdout + result.stderr


def test_script_reads_proc_net_dev_not_sys_class_net_glob() -> None:
    """Pin the fix: interfaces come from the per-namespace /proc/net/dev.

    The defect was the ``/sys/class/net/*`` glob, which is not namespace-aware
    under an inherited ``/sys`` mount. Comments may still name it to explain why
    it is not used; the enumeration glob itself must be gone.
    """
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'NET_DEV_FILE="${FARNA_AIRGAP_TEST_NET_DEV:-/proc/net/dev}"' in text
    assert "/sys/class/net/*" not in text


@functools.lru_cache(maxsize=1)
def _unshare_available() -> bool:
    try:
        result = subprocess.run(
            ["unshare", "--map-root-user", "--net", "--", "true"],  # noqa: S607
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


@pytest.mark.skipif(not _unshare_available(), reason="unprivileged user namespaces unavailable on this host")
def test_end_to_end_inside_a_real_network_namespace(tmp_path: Path) -> None:
    """The real ``unshare`` path verifies end-to-end with the shipped script."""
    stub = _write_stub(tmp_path, VALID_STUB)
    pack, key = _inputs(tmp_path)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_BIN": str(stub),
        "FARNA_AIRGAP_TEST_PROBE_TIMEOUT": "5",
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, repo script under test
        ["bash", str(SCRIPT), str(pack), str(key)],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "interfaces: lo" in result.stdout
    assert "network proof: TCP connect to 1.1.1.1:443 FAILED" in result.stdout
    assert "RESULT: valid, unmodified, and verified with no network." in result.stdout
