"""Test support: a fake MXC executor for cross-platform, network-free contract tests.

The fake executor mimics the ``wxc-exec`` CLI closely enough to exercise
``ProcessSandbox``:

* ``--probe`` -> a JSON capability document on stdout;
* ``--config <path>`` -> read the request, execute ``process.commandLine`` with
  **exactly** ``process.env`` and ``process.cwd``, forward stdout/stderr, and
  exit with the child's code.

It deliberately uses ``shell=True`` so a caller can assert the built request
(env allowlist, filesystem grants, capability posture) rather than the OS
sandbox itself. The REAL executor proofs live in ``test_process_sandbox.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from farna.core.runtime_provider.process_sandbox import ProcessSandbox

_FAKE_EXECUTOR_SOURCE = r"""
import json
import subprocess
import sys

argv = sys.argv[1:]
if "--probe" in argv:
    print(json.dumps({"tier": "fake", "needsDaclAugmentation": False, "warnings": [], "probes": {}}))
    sys.exit(0)

config_path = None
for index, arg in enumerate(argv):
    if arg == "--config" and index + 1 < len(argv):
        config_path = argv[index + 1]
if config_path is None:
    sys.stderr.write("fake-executor: no --config\n")
    sys.exit(2)

with open(config_path, encoding="utf-8") as handle:
    request = json.load(handle)

process = request["process"]
env = {}
for entry in process.get("env") or []:
    key, sep, value = entry.partition("=")
    if sep:
        env[key] = value

child = subprocess.run(
    process["commandLine"],
    shell=True,
    cwd=process.get("cwd"),
    env=env,
    capture_output=True,
)
sys.stdout.buffer.write(child.stdout)
sys.stderr.buffer.write(child.stderr)
sys.exit(child.returncode)
"""


def make_fake_sandbox(tmp_path: Path) -> ProcessSandbox:
    """Write the fake executor to *tmp_path* and return a ProcessSandbox using it."""
    script = tmp_path / "fake_wxc_exec.py"
    script.write_text(_FAKE_EXECUTOR_SOURCE, encoding="utf-8")
    return ProcessSandbox(executor_argv=[sys.executable, str(script)])
