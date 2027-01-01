"""Structural contract test for the bundled-runner (opencode) image entrypoint.

Docker concatenates the image ``ENTRYPOINT`` with any ``Cmd`` the runtime
provides. The Docker runtime provider creates workspace containers with
``Cmd: ["sleep", "infinity"]``
(``backend/src/farna/core/runtime_provider/docker.py``), so the image must keep
``ENTRYPOINT`` as tini-only and put the keep-alive command in ``CMD``. When
both carried ``sleep infinity`` the container ran
``tini -- sleep infinity sleep infinity`` and exited 1 with
``sleep: invalid time interval 'sleep'``, failing every workspace (FAR-1770).

The directives are parsed (exec form via JSON) rather than grepped so a
reformatted or re-ordered directive cannot slip past the contract.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOCKERFILE_PATH = _REPO_ROOT / "deploy" / "docker" / "runner-opencode.Dockerfile"

_DIRECTIVE_RE = re.compile(r"^\s*(ENTRYPOINT|CMD)\s+(.+?)\s*$")


def _exec_form_directives(name: str) -> list[list[str]]:
    """Return every exec-form argument list for directive *name*."""
    matches: list[list[str]] = []
    for line in _DOCKERFILE_PATH.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _DIRECTIVE_RE.match(line)
        if match is None or match.group(1) != name:
            continue
        matches.append(json.loads(match.group(2)))
    return matches


def test_runner_image_has_exactly_one_entrypoint():
    entrypoints = _exec_form_directives("ENTRYPOINT")

    assert len(entrypoints) == 1


def test_runner_image_entrypoint_is_tini_only():
    entrypoint = _exec_form_directives("ENTRYPOINT")[0]

    assert entrypoint == ["/usr/bin/tini", "--"]


def test_runner_image_entrypoint_does_not_own_the_keepalive_command():
    entrypoint = _exec_form_directives("ENTRYPOINT")[0]

    assert "sleep" not in entrypoint


def test_runner_image_has_exactly_one_cmd():
    cmds = _exec_form_directives("CMD")

    assert len(cmds) == 1


def test_runner_image_cmd_is_the_keepalive_command():
    cmd = _exec_form_directives("CMD")[0]

    assert cmd == ["sleep", "infinity"]


def test_runner_image_pins_runtime_and_bootstrapper_integrity():
    dockerfile = _DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "ARG NODE_VERSION=22.22.0" in dockerfile
    assert "ARG NODE_TARBALL_SHA256_X64=9aa8e9d2298ab68c600bd6fb86a6c13bce11a4eca1ba9b39d79fa021755d7c37" in dockerfile
    assert "ARG NODE_TARBALL_SHA256_ARM64=1bf1eb9ee63ffc4e5d324c0b9b62cf4a289f44332dfef9607cea1a0d9596ba6f" in dockerfile
    assert "sha256sum -c -" in dockerfile
    assert "ARG BOOTSTRAPPER_VERSION=0.5.1" in dockerfile
    assert "ARG BOOTSTRAPPER_TARBALL_SHA256=817f68b386844b2c1de6d9d3c89d0e69a15aae47d820bb81cfbcaaad1ca1a324" in dockerfile
    assert "farna-bootstrapper/archive/e519f304e8d360e6b9663fbf0cfc105a591e168a.tar.gz" in dockerfile
    assert "npm run build" in dockerfile
    assert "npm ci --ignore-scripts" in dockerfile
    assert "farna-bootstrapper --version" in dockerfile


def test_runner_image_includes_executable_wrapper():
    dockerfile = _DOCKERFILE_PATH.read_text(encoding="utf-8")
    wrapper = _REPO_ROOT / "backend" / "src" / "farna" / "core" / "bundled_runner" / "runner_wrapper.py"

    assert "COPY backend/src/farna/core/bundled_runner/runner_wrapper.py /usr/local/bin/farna-runner-wrapper" in dockerfile
    assert "chmod 0755 /usr/local/bin/farna-runner-wrapper" in dockerfile
    assert wrapper.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3")


def test_runner_image_does_not_install_bootstrapper_at_runtime():
    dockerfile = _DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "npx" not in dockerfile
    assert "BOOTSTRAPPER_TARBALL" in dockerfile
    assert "npm install -g --ignore-scripts" in dockerfile
    assert "npm prune --omit=dev --ignore-scripts" in dockerfile


def test_runner_image_preinstalls_the_pinned_langfuse_trace_plugin():
    dockerfile = _DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "#   - the Langfuse OpenCode observability plugin" in dockerfile
    assert "ARG LANGFUSE_OPENCODE_PLUGIN_VERSION=0.7.0" in dockerfile
    assert "mkdir -p /opt/farna-opencode-plugins" in dockerfile
    assert "npm install --prefix /opt/farna-opencode-plugins --ignore-scripts --no-audit --no-fund --no-save" in dockerfile
    assert '"@langfuse/opencode-observability-plugin@${LANGFUSE_OPENCODE_PLUGIN_VERSION}"' in dockerfile
    assert "/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js" in dockerfile
    assert ("node -p 'require(\"/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/package.json\").version'") in dockerfile
    assert '= "${LANGFUSE_OPENCODE_PLUGIN_VERSION}"' in dockerfile
