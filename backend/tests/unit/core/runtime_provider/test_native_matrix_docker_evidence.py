"""Unit tests for the native matrix's Docker evidence helpers (FAR-3494).

A Docker engine/client error must never look like "container absent" or an
empty live-container sample: teardown and liveness assertions would pass on a
broken engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiodocker.exceptions import DockerError

from tests.native import _native_matrix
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


def test_mxc_probe_prefix_matches_the_ci_probe_helper() -> None:
    from farna.core.runtime_provider.process_sandbox import MXC_PROBE_CONTAINER_PREFIX

    source = (Path(__file__).resolve().parents[5] / "scripts" / "mxc_request.py").read_text(encoding="utf-8")
    assert f'prefix="{MXC_PROBE_CONTAINER_PREFIX}"' in source
    assert f'container_id=f"{MXC_PROBE_CONTAINER_PREFIX}{{uuid.uuid4().hex[:8]}}"' in source


def test_read_composed_env_parses_dotenv_and_normalises_the_admin_url(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.env").write_text(
        '# comment\nDATABASE_ADMIN_URL="postgresql://owner:secret@localhost:5432/farna_control"\nUNQUOTED=value\n',
        encoding="utf-8",
    )
    config = NativeMatrixConfig(
        base_url="http://127.0.0.1:1",
        data_dir=data_dir,
        install_root=tmp_path / "root",
        admin_email="matrix@example.test",
        admin_password="secret",
    )
    assert config.database_admin_url == "postgresql+asyncpg://owner:secret@localhost:5432/farna_control"
    assert _native_matrix.read_composed_env(data_dir)["UNQUOTED"] == "value"


def test_read_composed_env_raises_when_config_is_missing(tmp_path: Path) -> None:
    data_dir = tmp_path / "missing"
    with pytest.raises(_native_matrix.NativeMatrixError, match="cannot read the install's composed config"):
        _native_matrix.read_composed_env(data_dir)


async def test_container_absent_returns_true_only_for_docker_404() -> None:
    absent = _FakeDocker(DockerError(404, "No such container"))
    assert await container_absent(absent, "cid", deadline_seconds=1.0) is True
    assert absent.containers.calls == 1

    with pytest.raises(DockerError):
        await container_absent(_FakeDocker(DockerError(500, "engine error")), "cid", deadline_seconds=1.0)

    with pytest.raises(ConnectionError):
        await container_absent(_FakeDocker(ConnectionError("engine gone")), "cid", deadline_seconds=1.0)


async def test_docker_observer_parses_live_containers_with_the_reconciler_label_reader() -> None:
    run_id = uuid.uuid4()
    container = SimpleNamespace(_container={"Labels": {_native_matrix.RUN_LABEL_KEY: str(run_id)}})
    listed = asyncio.Event()

    class _Containers:
        async def list(self, *, filters: str = "") -> list[object]:
            listed.set()
            return [container]

    docker = SimpleNamespace(containers=_Containers())
    observer = DockerEngineObserver(docker, poll_seconds=30.0)
    task = asyncio.create_task(observer._sample_containers())
    try:
        await asyncio.wait_for(listed.wait(), timeout=5.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert observer.samples == [frozenset({str(run_id)})]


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


class _PinnedClock:
    """Stand-in for the ``time`` module with a pinned ``monotonic`` clock.

    Replaces only the module under test's ``time`` reference: patching the
    stdlib ``time.monotonic`` directly would also pin asyncio's event-loop clock.
    """

    def __init__(self, now: float) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


async def test_api_reauthenticates_before_the_access_token_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh client logs in on first use; the token refreshes only after the window.

    The pinned clock starts 120s after boot: a ``0.0`` issued-at sentinel would
    read that as "issued 120s ago" and skip the first login on a freshly booted
    host. The first call goes through a real API method (``get_concurrency``), so
    deleting its ``_ensure_fresh_token()`` call leaves it unauthenticated.
    """
    config = NativeMatrixConfig(
        base_url="http://127.0.0.1:1",
        data_dir=tmp_path / "data",
        install_root=tmp_path / "root",
        admin_email="matrix@example.test",
        admin_password="secret",
    )
    clock = _PinnedClock(120.0)
    monkeypatch.setattr(_native_matrix, "time", clock)
    requests: list[tuple[str, str, str | None]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "matrix-token"})
        return httpx.Response(200, json={"sandbox_concurrency_limit": 2})

    api = NativeMatrixApi(config)
    await api._client.aclose()
    api._client = httpx.AsyncClient(
        base_url=config.base_url,
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    )
    window = api._TOKEN_REFRESH_SECONDS
    try:
        payload = await api.get_concurrency()
        assert payload == {"sandbox_concurrency_limit": 2}
        assert requests == [
            ("POST", "/api/v1/auth/login", None),
            ("GET", "/api/v1/admin/org/sandbox-concurrency", "Bearer matrix-token"),
        ]

        clock.now = 120.0 + window - 1.0
        await api.get_concurrency()
        assert len(requests) == 3, "a call inside the refresh window must not log in again"
        assert requests[-1] == ("GET", "/api/v1/admin/org/sandbox-concurrency", "Bearer matrix-token")

        clock.now = 120.0 + window + 1.0
        await api.get_concurrency()
        assert len(requests) == 5, "a call past the refresh window must re-authenticate before the API call"
        assert requests[-2][0:2] == ("POST", "/api/v1/auth/login")
        assert requests[-1] == ("GET", "/api/v1/admin/org/sandbox-concurrency", "Bearer matrix-token")
    finally:
        await api.close()
