"""Integration coverage of mediated egress and observed model-call metadata."""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.api.main import app
from farna.api.routes import egress_broker as egress_route
from farna.core import model_call_capture
from farna.core.audit_coverage import audit_session
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_MODEL,
    EGRESS_TOKEN_KEY_ENV,
    EGRESS_TOKEN_KEY_PURPOSE_GENERAL,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressTokenBroker,
    SealedEgressPolicy,
    default_egress_broker,
    derive_egress_token_key,
    reset_default_egress_broker,
)
from farna.core.egress_mediation import (
    ERROR_CODE_MEDIATOR_UNAVAILABLE,
    ERROR_CODE_UNMEDIATED_PATH,
    EgressMediatorUnavailableError,
    EgressUnmediatedPathError,
    MediatedEgress,
    assert_container_only_on_mediated_network,
    assert_mediator_available,
    build_mediated_proxy_env,
)
from farna.core.egress_mediator import ERROR_CODE_DESTINATION_DENIED, EgressMediator
from farna.db.background import background_session
from farna.db.models.account import Account
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.workspace import Workspace
from farna.settings import get_settings

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _reset_broker() -> Iterator[None]:
    reset_default_egress_broker()
    yield
    reset_default_egress_broker()


_PROVIDER_SECRET = "sk-live-provider-secret"
_PROMPT_MARKER = "PROMPT-MARKER"
_BASE_TIME = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)


async def _seed_run(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Egress Integration Org", slug=f"egint-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"egint-{account_id.hex[:8]}@example.com", display_name="Egress User"))
        await session.flush()
        session.add(
            Workspace(
                id=workspace_id,
                organisation_id=org_id,
                name=f"Egress Integration Workspace {workspace_id.hex[:8]}",
                visibility="org",
            )
        )
        session.add(
            Pipeline(
                id=pipeline_id,
                organisation_id=org_id,
                workspace_id=workspace_id,
                name="Egress Integration Pipeline",
                account_id=account_id,
            )
        )
        await session.flush()
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_version=1,
                graph_json={"nodes": []},
                connector_bindings_json=[],
                schema_pins_json=[],
                prompt_pins_json=[],
                model_backend_pins_json=[],
                config_json={},
                run_context_defaults={},
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                snapshot_id=snapshot_id,
                trigger_type="manual",
                status="complete",
                run_number=1,
                input_hash="e" * 64,
                langgraph_thread_id=str(uuid.uuid4()),
                created_at=_BASE_TIME,
                started_at=_BASE_TIME,
                completed_at=_BASE_TIME,
            )
        )
        await session.commit()
    return org_id, run_id


async def test_mediation_model_call_traverses_broker_with_observed_metadata(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, run_id = await _seed_run(db_engine)
    reset_default_egress_broker()
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    monkeypatch.setattr(model_call_capture, "background_session", lambda org: background_session(org, engine=db_engine))

    async def override_audit_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    app.dependency_overrides[audit_session] = override_audit_session
    issued = default_egress_broker().mint_token(
        run_id=run_id,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=org_id,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        node_id="node-7",
    )
    seen_requests: list[httpx.Request] = []

    class _BodyStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    async def upstream(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        body = json.dumps(
            {
                "id": "chatcmpl-1",
                "model": "served-model-x",
                "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
            }
        ).encode("utf-8")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_BodyStream([body]),
        )

    async def fake_pinned_client(url: str, **kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["timeout"] == egress_route._UPSTREAM_TIMEOUT_SECONDS
        return httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    monkeypatch.setattr(egress_route, "pinned_async_client", fake_pinned_client)
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://control.test", timeout=30.0) as client:
            response = await client.post(
                f"/api/v1/egress/broker/{run_id}/proxy/OPENCODE_API_KEY/v1/chat/completions",
                headers={"Authorization": f"Bearer {issued.token}"},
                content=json.dumps({"model": "opencode-go/demo", "messages": [{"role": "user", "content": _PROMPT_MARKER}]}).encode("utf-8"),
            )
    finally:
        app.dependency_overrides.pop(audit_session, None)

    assert response.status_code == 200
    assert response.json()["model"] == "served-model-x"
    assert len(seen_requests) == 1
    forwarded = seen_requests[0]
    assert forwarded.headers["authorization"] == f"Bearer {_PROVIDER_SECRET}"
    assert issued.token not in str(forwarded.headers)
    assert _PROVIDER_SECRET not in response.text

    await model_call_capture.drain_model_call_captures()
    async with factory() as session, session.begin():
        rows = (await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.capture_class == "model_call_metadata"
    payload = row.payload
    assert payload["provenance"] == "observed"
    assert payload["model_identity_provenance"] == "observed"
    assert payload["served_model_id"] == "served-model-x"
    assert payload["input_tokens"] == 9
    assert payload["output_tokens"] == 4
    assert payload["total_tokens"] == 13
    assert payload["status"] == "succeeded"
    assert payload["node_id"] == "node-7"
    assert payload["run_id"] == str(run_id)
    serialized = json.dumps(payload)
    assert _PROVIDER_SECRET not in serialized
    assert issued.token not in serialized
    assert _PROMPT_MARKER not in serialized
    reset_default_egress_broker()


@pytest.mark.transport_allow_live_http
async def test_model_call_traverses_real_mediator_into_broker_and_postgres(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, run_id = await _seed_run(db_engine)
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autobegin=False)
    monkeypatch.setattr(model_call_capture, "background_session", lambda org: background_session(org, engine=db_engine))

    async def override_audit_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    app.dependency_overrides[audit_session] = override_audit_session
    settings = get_settings()
    monkeypatch.setenv(
        EGRESS_TOKEN_KEY_ENV,
        derive_egress_token_key(settings.fernet_key, purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL),
    )
    monkeypatch.delenv("FARNA_CONTROL_EGRESS_TOKEN_KEY_OLD", raising=False)
    mediator_broker = EgressTokenBroker()
    mediator_broker.assert_signing_key_available()
    monkeypatch.delenv(EGRESS_TOKEN_KEY_ENV, raising=False)
    model_broker = default_egress_broker()
    model_token = model_broker.mint_token(
        run_id=run_id,
        audience=EGRESS_AUDIENCE_MODEL,
        org_id=org_id,
        host_credentials={"OPENCODE_API_KEY": _PROVIDER_SECRET},
        node_id="node-7",
    )
    seen_requests: list[httpx.Request] = []

    class _BodyStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    async def upstream(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        body = json.dumps(
            {
                "id": "chatcmpl-2",
                "model": "served-model-through-mediator",
                "usage": {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9},
            }
        ).encode("utf-8")
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_BodyStream([body]))

    async def fake_pinned_client(_url: str, **_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    monkeypatch.setattr(egress_route, "pinned_async_client", fake_pinned_client)
    broker_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    broker_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    broker_sock.bind(("127.0.0.1", 0))
    broker_sock.listen(128)
    broker_port = int(broker_sock.getsockname()[1])
    uvicorn_server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    uvicorn_task = asyncio.create_task(uvicorn_server.serve(sockets=[broker_sock]))
    mediator_server: asyncio.Server | None = None
    try:
        async with asyncio.timeout(10):
            for _ in range(1000):
                if uvicorn_server.started:
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("uvicorn server did not start")
        mediator = EgressMediator(broker=mediator_broker, broker_origin=f"http://127.0.0.1:{broker_port}")
        mediator_server = await mediator.serve("127.0.0.1", 0)
        mediator_port = int(mediator_server.sockets[0].getsockname()[1])
        mediator_url = f"http://127.0.0.1:{mediator_port}"
        mediated = MediatedEgress(
            policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
            network="farna-runner-mediated",
            mediator_url=mediator_url,
            probe_url=mediator_url,
        )
        proxy_env = build_mediated_proxy_env(
            mediated,
            run_id=run_id,
            org_id=org_id,
            node_id="node-7",
            ttl_seconds=300,
            broker=model_broker,
        )
        parsed_proxy = urlsplit(proxy_env["HTTP_PROXY"])
        general_token = unquote(parsed_proxy.password or "")
        async with httpx.AsyncClient(proxy=proxy_env["HTTP_PROXY"], trust_env=False, timeout=30.0) as job_client:
            response = await job_client.post(
                f"http://127.0.0.1:{broker_port}/api/v1/egress/broker/{run_id}/proxy/OPENCODE_API_KEY/v1/chat/completions",
                headers={"Authorization": f"Bearer {model_token.token}"},
                content=json.dumps({"model": "opencode-go/demo", "messages": [{"role": "user", "content": _PROMPT_MARKER}]}).encode("utf-8"),
            )
    finally:
        if mediator_server is not None:
            mediator_server.close()
            await mediator_server.wait_closed()
        uvicorn_server.should_exit = True
        await asyncio.wait_for(uvicorn_task, timeout=10)
        broker_sock.close()
        app.dependency_overrides.pop(audit_session, None)

    assert response.status_code == 200
    assert response.json()["model"] == "served-model-through-mediator"
    assert len(seen_requests) == 1
    forwarded = seen_requests[0]
    assert forwarded.headers["authorization"] == f"Bearer {_PROVIDER_SECRET}"
    forwarded_headers = str(forwarded.headers).lower()
    assert model_token.token not in forwarded_headers
    assert general_token not in forwarded_headers
    assert "proxy-authorization" not in forwarded_headers
    assert _PROVIDER_SECRET not in response.text

    await model_call_capture.drain_model_call_captures()
    async with factory() as session, session.begin():
        rows = (await session.execute(select(ObservationCapture).where(ObservationCapture.run_id == run_id))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.capture_class == "model_call_metadata"
    payload = row.payload
    assert payload["provenance"] == "observed"
    assert payload["model_identity_provenance"] == "observed"
    assert payload["served_model_id"] == "served-model-through-mediator"
    assert payload["input_tokens"] == 6
    assert payload["output_tokens"] == 3
    assert payload["total_tokens"] == 9
    assert payload["status"] == "succeeded"
    assert payload["node_id"] == "node-7"
    assert payload["run_id"] == str(run_id)
    serialized = json.dumps(payload)
    assert _PROVIDER_SECRET not in serialized
    assert model_token.token not in serialized
    assert general_token not in serialized
    assert _PROMPT_MARKER not in serialized


@pytest.mark.transport_allow_live_http
async def test_disallowed_destination_is_denied_by_real_mediator() -> None:
    broker = EgressTokenBroker(signing_key="integration-general-egress-key")
    mediator = EgressMediator(broker=broker, broker_origin="http://127.0.0.1:1")
    server = await mediator.serve("127.0.0.1", 0)
    try:
        port = int(server.sockets[0].getsockname()[1])
        mediator_url = f"http://127.0.0.1:{port}"
        mediated = MediatedEgress(
            policy=SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=("allowed.example:443",)),
            network="farna-runner-mediated",
            mediator_url=mediator_url,
            probe_url=mediator_url,
        )
        proxy_env = build_mediated_proxy_env(
            mediated,
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            node_id="node-7",
            ttl_seconds=300,
            broker=broker,
        )
        async with httpx.AsyncClient(proxy=proxy_env["HTTP_PROXY"], trust_env=False, timeout=10.0) as job_client:
            response = await job_client.get("http://disallowed.example/")
    finally:
        server.close()
        await server.wait_closed()

    assert response.status_code == 403
    assert response.json()["error_code"] == ERROR_CODE_DESTINATION_DENIED


def test_unmediated_workspace_path_is_refused_with_named_code() -> None:
    mediated = MediatedEgress(
        policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        network="farna-runner-mediated",
        mediator_url="http://egress-mediator:3128",
        probe_url="http://egress-mediator:3128",
    )
    inspected = {
        "NetworkSettings": {
            "Networks": {
                "farna-runner-mediated": {},
                "bridge": {"Gateway": "172.17.0.1"},
            }
        }
    }
    with pytest.raises(EgressUnmediatedPathError) as exc_info:
        assert_container_only_on_mediated_network(inspected, mediated)
    assert exc_info.value.error_code == ERROR_CODE_UNMEDIATED_PATH


@pytest.mark.transport_allow_live_http
async def test_missing_mediator_is_refused_with_named_code() -> None:
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_socket.bind(("127.0.0.1", 0))
    closed_port = int(probe_socket.getsockname()[1])
    probe_socket.close()
    mediated = MediatedEgress(
        policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        network="farna-runner-mediated",
        mediator_url=f"http://127.0.0.1:{closed_port}",
        probe_url=f"http://127.0.0.1:{closed_port}",
    )
    with pytest.raises(EgressMediatorUnavailableError) as exc_info:
        await assert_mediator_available(mediated)
    assert exc_info.value.error_code == ERROR_CODE_MEDIATOR_UNAVAILABLE
