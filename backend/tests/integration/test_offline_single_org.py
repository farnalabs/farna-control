"""Single-organisation offline run proof for PKG-07.

Drives the real ``PipelineExecutor`` against testcontainers Postgres with a
one-agent pipeline backed by the in-process ``StubModelBackend``, while a
socket-level guard refuses every non-loopback DNS resolution or connection.
The run must reach ``complete`` and attempt no Farnalabs/Internet egress; only
the local database on loopback is reachable.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any, NoReturn

import pytest
from langchain_core.messages import BaseMessage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import farna.core.pipeline_execution as pe
from farna.core.model_backend_hub import ModelBackendHub
from farna.core.pipeline_engine.decorator import set_model_backend_hub
from farna.core.runtime_config.store import RuntimeConfigStore
from farna.model_backends.base import ModelBackendBase
from farna.model_backends.stub.backend import StubModelBackend
from farna.settings import get_settings

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

_ENV_KEYS_TO_CLEAR: tuple[str, ...] = (
    "FARNA_CONTROL_MULTI_ORG_ENABLED",
    "FARNA_CONTROL_TELEMETRY_ENABLED",
    "FARNA_CONTROL_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED",
    "FARNA_CONTROL_UPDATE_CHECK_ENABLED",
    "FARNA_CONTROL_UPDATE_CHECK_FEED_URL",
    "FARNA_CONTROL_LICENSE_KEY",
)


class ExternalEgressError(AssertionError):
    """Raised when the offline guard refuses a non-loopback destination."""


class _LoopbackOnlyNetwork:
    """Allow loopback (the Postgres testcontainer), record and refuse the rest."""

    def __init__(self) -> None:
        self.external_attempts: list[str] = []

    def _is_loopback(self, host: object) -> bool:
        if host is None:
            return True
        text = host.decode("utf-8", errors="replace") if isinstance(host, bytes) else str(host)
        if text in {"", "localhost", "127.0.0.1", "::1"}:
            return True
        try:
            return ipaddress.ip_address(text.split("%")[0]).is_loopback
        except ValueError:
            return False

    def block(self, destination: str) -> NoReturn:
        self.external_attempts.append(destination)
        raise ExternalEgressError(f"offline run attempted external egress: {destination}")


@contextmanager
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[_LoopbackOnlyNetwork]:
    """Patch DNS and socket connects to refuse every non-loopback destination."""
    observer = _LoopbackOnlyNetwork()
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if observer._is_loopback(host):
            return real_getaddrinfo(host, port, *args, **kwargs)
        return observer.block(f"getaddrinfo {host}:{port}")

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        if isinstance(address, (str, bytes)):
            return real_connect(sock, address)
        host = address[0] if isinstance(address, tuple) and address else None
        if observer._is_loopback(host):
            return real_connect(sock, address)
        return observer.block(f"connect {address!r}")

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        if isinstance(address, (str, bytes)):
            return real_connect_ex(sock, address)
        host = address[0] if isinstance(address, tuple) and address else None
        if observer._is_loopback(host):
            return real_connect_ex(sock, address)
        return observer.block(f"connect_ex {address!r}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield observer


async def _seed_org(engine: AsyncEngine, name: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": name, "slug": f"{name}-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_account(engine: AsyncEngine, email: str) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": email, "name": f"Admin {email}"},
        )
    return account_id


async def _seed_pipeline(engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, "
                "max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, "
                "run_context_defaults, graph_nodes_json, default_autonomy_level, visibility) "
                "VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org')"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "name": f"Offline Single Org {pipeline_id.hex[:8]}", "uid": str(account_id)},
        )
    return pipeline_id


async def _seed_snapshot(engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, graph: dict[str, Any]) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults, config_json) VALUES (:id, :pid, :oid, 1, CAST(:graph AS json), "
                "'[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id), "graph": json.dumps(graph)},
        )
    return snapshot_id


async def _seed_run(engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, snapshot_id: uuid.UUID) -> uuid.UUID:
    run_id = uuid.uuid4()
    run_number = int(run_id.int % 10**9) + 1
    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, input_hash, input_payload, langgraph_thread_id, run_number, status) VALUES (:id, :oid, :pid, :sid, 'manual', :ih, '{}'::json, :thread, :rn, 'pending')"),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "ih": uuid.uuid4().hex,
                "thread": f"{org_id}:{run_id}",
                "rn": run_number,
            },
        )
    return run_id


class _StubAdapter(ModelBackendBase):
    """Adapts StubModelBackend (BaseChatModel) to ModelBackendBase async invoke."""

    def __init__(self, fixture_map: dict[str, str]) -> None:
        self._inner = StubModelBackend(fixture_map)

    async def invoke(self, messages: list[BaseMessage], **kwargs: Any) -> BaseMessage:
        return await self._inner.ainvoke(messages, **kwargs)

    def stream(
        self,
        messages: list[BaseMessage],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[BaseMessage]:
        return self._inner.astream(messages, tools=tools, **kwargs)

    @property
    def backend_id(self) -> str:
        return "stub"


def _one_agent_graph(node_id: str, backend_id: str) -> dict[str, Any]:
    return {
        "nodes": [
            {
                "id": node_id,
                "agent_id": str(uuid.uuid4()),
                "role": "agent",
                "prompt_template": "Hello {{ state.run_context.input.name }}",
                "model_backend_id": backend_id,
            },
        ],
        "edges": [],
    }


async def test_single_organisation_run_completes_offline_from_farnalabs_services(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-org run completes with every non-loopback destination blocked."""
    from farna.core.pipeline_engine.executor import PipelineExecutor

    for key in _ENV_KEYS_TO_CLEAR:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    RuntimeConfigStore.reset()

    settings = get_settings()
    assert settings.multi_org_enabled is False

    org_id = await _seed_org(db_engine, "OfflineSingleOrg")
    account_id = await _seed_account(db_engine, f"offline-single-org-{org_id.hex[:8]}@example.test")
    pipeline_id = await _seed_pipeline(db_engine, org_id, account_id)
    node_id = str(uuid.uuid4())
    backend_id = str(uuid.uuid4())
    snapshot_id = await _seed_snapshot(db_engine, org_id, pipeline_id, _one_agent_graph(node_id, backend_id))
    run_id = await _seed_run(db_engine, org_id, pipeline_id, snapshot_id)

    claim_token = await pe.claim_run_async(app_engine, str(run_id), str(org_id))
    assert claim_token is not None

    hub = ModelBackendHub()
    await hub.__aenter__()
    hub.register(uuid.UUID(backend_id), _StubAdapter({"Hello World": json.dumps({"greeting": "Hello, World!"})}))
    set_model_backend_hub(hub)
    conn_string = str(settings.database_url).replace("+asyncpg", "").replace("+psycopg", "")
    executor = PipelineExecutor(db_engine, checkpointer_conn_string=conn_string)
    try:
        with _block_external_network(monkeypatch) as observer:
            final = await executor.execute(
                run_id=run_id,
                org_id=org_id,
                input_payload={"name": "World"},
                claim_token=claim_token,
            )
    finally:
        set_model_backend_hub(None)
        await hub.__aexit__(None, None, None)
        RuntimeConfigStore.reset()
        # Drop the env-stripped Settings cached for this test so the next test
        # in the process rebuilds from its own environment.
        get_settings.cache_clear()

    assert final.status == "complete"
    assert not observer.external_attempts

    async with db_engine.connect() as conn:
        stored_status = (await conn.execute(text("SELECT status FROM runs WHERE id = :rid"), {"rid": str(run_id)})).scalar_one()
    assert stored_status == "complete"
