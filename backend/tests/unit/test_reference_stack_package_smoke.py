"""Package smoke test: install the pinned reference stack and list every bound port.

Run from the backend environment, ``python -m farna.reference_stack`` installs
the version manifest's reference stack (resolving each port's adapter manifest
and conformance proof) and prints one line per bound port. This test exercises
the installed package entry point in a child interpreter, so a broken packaging
or import path fails here rather than only in a direct unit call.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from farna.port_contracts import registered_ports

_SMOKE_TIMEOUT_SECONDS = 120
_PROOF_LINE_RE = re.compile(r"\(adapter \S+, contract \S+, manifest sha256:[0-9a-f]{64}, proof conformance_kit:\S+:sha256:[0-9a-f]{64}:passed\)$")


def test_package_smoke_installs_reference_stack_and_lists_each_bound_port(tmp_path: Path) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "farna.reference_stack"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=_SMOKE_TIMEOUT_SECONDS,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    lines = completed.stdout.splitlines()
    assert lines[0] == "Beta reference stack (beta-reference-stack) version 1.0.0; stack tuple python-uv-pytest"
    listed_ports = [line.split(" -> ", maxsplit=1)[0] for line in lines[1:]]
    assert listed_ports == [port.value for port in registered_ports()]
    assert all(line.startswith(f"{port.value} -> contract-reference:{port.value} ") for port, line in zip(registered_ports(), lines[1:], strict=True))
    assert all(_PROOF_LINE_RE.search(line) for line in lines[1:])
