"""Unit tests for the native matrix's Docker evidence helpers (FAR-3494).

A Docker engine/client error must never look like "container absent" or an
empty live-container sample: teardown and liveness assertions would pass on a
broken engine.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path

import pytest
from aiodocker.exceptions import DockerError

from tests.native._native_matrix import (
    DockerEngineObserver,
    DockerEventRecord,
    NativeMatrixApi,
    NativeMatrixConfig,
    container_absent,
)


class _FailingContainers:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.calls = 0
        self.called = asyncio.Event()

    async def get(self, container_id: str) -> object:
        self.calls += 1
        raise self._exc

    async def list(self, *, filters: str = "") -> list[object]:
        self.calls += 1
        self.called.set()
        raise self._exc


class _FakeDocker:
    def __init__(self, exc: BaseException) -> None:
        self.containers = _FailingContainers(exc)


class _NeverSubscriber:
    async def get(self) -> None:
        await asyncio.Event().wait()


class _FakeEvents:
    def __init__(self) -> None:
        # JSON stream already open: start() need not poll.
        self.json_stream: object | None = object()
        self.subscriber = _NeverSubscriber()
        self.stopped = False

    def subscribe(self, *, filters: str) -> _NeverSubscriber:
        return self.subscriber

    async def stop(self) -> None:
        self.stopped = True


class _FakeEngineDocker:
    def __init__(self, exc: BaseException) -> None:
        self.containers = _FailingContainers(exc)
        self.events = _FakeEvents()


async def test_container_absent_returns_true_only_for_docker_404() -> None:
    absent = _FakeDocker(DockerError(404, "No such container"))
    assert await container_absent(absent, "cid", deadline_seconds=1.0) is True
    assert absent.containers.calls == 1

    with pytest.raises(DockerError):
        await container_absent(_FakeDocker(DockerError(500, "engine error")), "cid", deadline_seconds=1.0)

    with pytest.raises(ConnectionError):
        await container_absent(_FakeDocker(ConnectionError("engine gone")), "cid", deadline_seconds=1.0)


async def test_docker_observer_surfaces_a_container_list_failure_from_stop() -> None:
    docker = _FakeEngineDocker(DockerError(500, "engine error"))
    observer = DockerEngineObserver(docker, poll_seconds=0.01)
    await observer.start()
    await asyncio.wait_for(docker.containers.called.wait(), timeout=5.0)
    with pytest.raises(DockerError):
        await observer.stop()


def test_docker_observer_never_fabricates_an_interval_end() -> None:
    docker = _FakeDocker(DockerError(404, "No such container"))
    observer = DockerEngineObserver(docker)
    run_id = uuid.uuid4()
    observer.events.append(DockerEventRecord(action="create", container_id="cid", run_id=str(run_id), ts=100.25))
    assert observer.activity_interval(run_id) is None, "an unobserved die/destroy must not be fabricated from the clock"
    observer.events.append(DockerEventRecord(action="destroy", container_id="cid", run_id=str(run_id), ts=130.75))
    assert observer.activity_interval(run_id) == (100.25, 130.75)


async def test_api_reauthenticates_before_the_access_token_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The matrix outlives one access token (a park waits ~300s): refresh it."""
    config = NativeMatrixConfig(
        base_url="http://127.0.0.1:1",
        data_dir=tmp_path / "data",
        install_root=tmp_path / "root",
        admin_email="matrix@example.test",
        admin_password="secret",
    )
    api = NativeMatrixApi(config)
    logins = 0

    async def _fake_login() -> None:
        nonlocal logins
        logins += 1
        api._token_issued_at = time.monotonic()

    monkeypatch.setattr(api, "login", _fake_login)
    try:
        await api._ensure_fresh_token()
        assert logins == 1
        await api._ensure_fresh_token()
        assert logins == 1, "a fresh token must not trigger another login"
        api._token_issued_at = time.monotonic() - (api._TOKEN_REFRESH_SECONDS + 1.0)
        await api._ensure_fresh_token()
        assert logins == 2, "a token past the refresh window must be renewed"
    finally:
        await api.close()
