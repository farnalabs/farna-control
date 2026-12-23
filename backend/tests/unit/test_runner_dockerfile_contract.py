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
    assert "ARG BOOTSTRAPPER_VERSION=0.5.1" in dockerfile
    assert "ARG BOOTSTRAPPER_INTEGRITY=sha512-" in dockerfile
    assert "npm install" in dockerfile
    assert "farna-bootstrapper" in dockerfile


def test_runner_image_does_not_install_bootstrapper_at_runtime():
    dockerfile = _DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "npx" not in dockerfile
    assert "BOOTSTRAPPER_TARBALL" in dockerfile
