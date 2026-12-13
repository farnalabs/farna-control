"""FAR-3279: the local (unsandboxed) provider dispatches a sandbox workspace end to end.

This proves the always-registered ``local`` RuntimeProvider can be selected through
the REAL dispatch seam a ``sandbox_agent`` node uses
(``node_provider_seams._build_dispatch_provider``), with Docker deliberately
unconfigured, and that it then provisions a workspace, executes a command,
collects structured output and tears the workspace down — the provision / exec /
structured-output / teardown contract the ticket requires.

How "Docker-less" is simulated: ``FARNA_CONTROL_DOCKER_HOST`` and ``DOCKER_HOST``
are cleared for the process. ``build_hub`` registers the Docker provider ONLY when
an explicit endpoint (those env vars) is present, so clearing them is exactly the
no-engine state a native install is in (the launcher establishes the endpoint at
boot; a test process without it is genuinely Docker-less). We assert the hub holds
no Docker provider, so nothing can fall back to Docker.

What this does NOT prove: the full node-runner path writes and reads
``/home/user/prompt.md`` / ``/home/user/output.json`` through the ABC file-I/O
defaults, which shell out to POSIX ``sh``/``base64`` (a container/E2B layout).
That path cannot execute on a Windows host and is exercised on Linux CI. This test
drives the SAME dispatch seam and the REAL provider across platforms, and reads the
structured output the command writes into the provider's real per-run workspace
directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

# Minimal settings env so importing the pipeline-engine seam is safe without a .env
# (setdefault so explicit CI values win) — the same shape tests/unit/pipeline_engine
# /conftest.py uses.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")

from farna.core.pipeline_engine.node_provider_seams import _build_dispatch_provider
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.local import LocalRuntimeProvider


def _clear_docker_env(monkeypatch) -> None:
    """Put the process in the 'no Docker engine' state (no explicit endpoint)."""
    for var in ("FARNA_CONTROL_DOCKER_HOST", "DOCKER_HOST", "DOCKER_CONTEXT"):
        monkeypatch.delenv(var, raising=False)


def _spec() -> WorkspaceSpec:
    return WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="",
        capabilities=["shell", "python>=3.12"],
        timeout_seconds=60,
        labels={"profile_name": "Local (unsandboxed)"},
    )


async def test_dispatch_seam_resolves_the_local_provider_not_docker(monkeypatch) -> None:
    """The dispatch seam resolves ``local`` to LocalRuntimeProvider with no Docker."""
    _clear_docker_env(monkeypatch)

    from farna.core.runtime_provider import build_hub

    # The consent gate: with no explicit endpoint, Docker is NEVER registered, so
    # there is no path in which the dispatch can silently fall back to it.
    assert build_hub().get("runner_docker") is None

    provider = await _build_dispatch_provider("local")

    assert isinstance(provider, LocalRuntimeProvider)
    assert provider.provider_id == "local"
    assert type(provider).__name__ != "DockerRuntimeProvider"


async def test_local_provider_runs_sandbox_workspace_end_to_end(monkeypatch) -> None:
    """Provision -> exec -> structured output -> teardown via the real provider."""
    _clear_docker_env(monkeypatch)

    provider = await _build_dispatch_provider("local")
    assert isinstance(provider, LocalRuntimeProvider)

    ref = await provider.create_workspace(_spec())
    workspace_dir = Path(provider._workspaces[ref])
    try:
        # Provision: a real per-run directory on the host.
        assert await asyncio.to_thread(workspace_dir.is_dir)

        # Exec + structured output: the command runs in the workspace, writes
        # output.json there, and echoes the same JSON on stdout.
        script = "import json, pathlib; payload = {'summary': 'local node ran', 'changed_files': ['a.txt'], 'pr_url': ''}; pathlib.Path('output.json').write_text(json.dumps(payload), encoding='utf-8'); print(json.dumps(payload))"
        result = await provider.exec_command(ref, [sys.executable, "-c", script], cmd_timeout=60)

        assert result.exit_code == 0, result.stderr
        stdout_payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert stdout_payload["summary"] == "local node ran"

        # The structured output landed in the REAL workspace directory.
        raw = await asyncio.to_thread(lambda: (workspace_dir / "output.json").read_text(encoding="utf-8"))
        on_disk = json.loads(raw)
        assert on_disk == stdout_payload
    finally:
        await provider.destroy_workspace(ref)

    # Teardown: the provider forgot the workspace and the temp dir is gone.
    assert ref not in provider._workspaces
    assert not await asyncio.to_thread(workspace_dir.exists)
