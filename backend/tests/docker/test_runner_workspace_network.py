"""Docker-marked: the workspace-network ensure against a real engine (FAR-3050).

Run explicitly: ``uv run pytest tests/docker -m docker`` from ``backend/``.

The unit suite drives the ensure against a fake boundary; this suite drives the
REAL ``aiodocker`` boundary, so the typed calls are proven, not asserted:

- ``networks.get`` -> 404 means genuinely absent (the ensure's "missing" read),
- ``networks.create({"Name", "Driver": "bridge", "CheckDuplicate"})`` creates a
  bridge the engine can then resolve by name, and
- a second ensure is a no-op ``present`` (the state every later boot and every
  compose install lands in).

Each test uses a UNIQUE throwaway network name and deletes it again, so it can
never touch the deployment's own ``modulo-runner-workspace`` bridge or another
test's network.
"""

from __future__ import annotations

import contextlib
import uuid

import aiodocker
import pytest

from farna.core.bundled_runner.workspace_network import (
    ensure_workspace_network,
    inspect_workspace_network,
)

pytestmark = [pytest.mark.docker]

_PREFIX = "farna-control-test-workspace-net-"


def _unique_name() -> str:
    return f"{_PREFIX}{uuid.uuid4().hex[:12]}"


async def _delete_network(name: str) -> None:
    """Remove the throwaway network (best-effort; it is ours alone)."""
    async with aiodocker.Docker() as docker:
        with contextlib.suppress(aiodocker.exceptions.DockerError):
            network = await docker.networks.get(name)
            await network.delete()


async def test_ensure_creates_an_absent_network_then_tolerates_it() -> None:
    name = _unique_name()
    try:
        first = await ensure_workspace_network(name)
        assert first.state == "created"
        assert first.available is True

        # The engine now resolves it by name, and the second ensure creates
        # nothing (a no-op "present" is the compose-install / later-boot state).
        assert (await inspect_workspace_network(name)).state == "present"
        second = await ensure_workspace_network(name)
        assert second.state == "present"
    finally:
        await _delete_network(name)


async def test_inspect_reports_missing_for_a_name_the_engine_does_not_have() -> None:
    name = _unique_name()

    report = await inspect_workspace_network(name)

    assert report.state == "missing"
    assert (await ensure_workspace_network(name)).state == "created"
    await _delete_network(name)


async def test_ensure_is_a_noop_when_the_network_already_exists_via_the_engine() -> None:
    """A compose-declared/operator-created bridge is found, never re-created."""
    name = _unique_name()

    async with aiodocker.Docker() as docker:
        await docker.networks.create({"Name": name, "Driver": "bridge", "CheckDuplicate": True})
    try:
        report = await ensure_workspace_network(name)
        assert report.state == "present"
    finally:
        await _delete_network(name)
