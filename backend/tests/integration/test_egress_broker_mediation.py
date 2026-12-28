"""Integration evidence for mediated egress and observed model-call metadata.

These tests exercise the real HTTP route, the real egress mediator socket and
real Postgres. The only test doubles are the outbound provider endpoint (so no
external network call is made) and the Docker engine surface (so no container
is spawned).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.api.main import app
from farna.api.routes import egress_broker as egress_route
from farna.core import model_call_capture
from farna.core.audit_coverage import audit_session
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_MODEL,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressTokenBroker,
    SealedEgressPolicy,
    default_egress_broker,
    reset_default_egress_broker,
)
from farna.core.egress_mediation import (
    EgressMediatorUnavailableError,
    EgressUnmediatedPathError,
    EgressWorkspaceNetworkRefusedError,
    MediatedEgress,
)
from farna.core.egress_mediator import (
    ERROR_CODE_DESTINATION_DENIED,
    EgressMediator,
)
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.db.background import background_session
from farna.db.models.account import Account
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

pytestmark = pytest.mark.integration

_PROVIDER_SECRET = "sk-live-provider-secret"
_PROMPT_MARKER = "PROMPT-MARKER"
_BASE_TIME = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)


async def _seed_run(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organisation(id=org_id, name="Egress Integration Org", slug=f"egint-{org_id.hex[:8]}"))
        session.add(Account(id=account_id, email=f"egint-{account_id.hex[:8]}@example.com", display_name="Egress User"))
        await session.flush()
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Egress Integration Pipeline", account_id=account_id))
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


def _closed_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _mediated(port: int) -> MediatedEgress:
    url = f"http://127.0.0.1:{port}"
    return MediatedEgress(
        policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        network="farna-runner-mediated",
        mediator_url=url,
        probe_url=url,
    )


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


def _basic_header(run_id: str, token: str) -> str:
    encoded = base64.b64encode(f"{run_id}:{token}".encode()).decode("ascii")
    return f"Basic {encoded}"


async def _exchange(port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=5)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def test_disallowed_destination_is_denied_with_destination_denied_code() -> None:
    broker = EgressTokenBroker(signing_key="integration-mediator-signing-key")
    run_id = str(uuid.uuid4())
    token = broker.mint_token(
        run_id=run_id,
        audience="general-egress",
        org_id=uuid.uuid4(),
        node_id="node-7",
        ttl_seconds=300,
        egress_policy=SealedEgressPolicy(
            mode=SEALED_EGRESS_SELECTED,
            allowlist=("allowed.test:443",),
        ),
    ).token
    mediator = EgressMediator(broker=broker, broker_origin="http://control.test:8000")
    server = await mediator.serve("127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        raw = await _exchange(
            port,
            (f"CONNECT denied.test:443 HTTP/1.1\r\nProxy-Authorization: {_basic_header(run_id, token)}\r\n\r\n").encode("ascii"),
        )
    finally:
        server.close()
        await server.wait_closed()

    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    assert lines[0].startswith("HTTP/1.1 403")
    assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_DENIED
    assert json.loads(body)["error_code"] == ERROR_CODE_DESTINATION_DENIED


async def test_unmediated_path_is_refused_with_named_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        image_ref="alpine:3.20",
        egress_policy="outbound",
        workspace_network="custom-workspace-net",
        egress_broker_enabled=True,
    )
    with pytest.raises(EgressWorkspaceNetworkRefusedError) as refused:
        await provider.create_workspace(spec)
    assert refused.value.error_code == "egress.workspace_network_unmediated"
    assert provider._client is None
    assert not provider._workspaces

    mediated = _mediated(3128)
    destroy = AsyncMock()
    monkeypatch.setattr(provider, "destroy_workspace", destroy)
    container = SimpleNamespace(
        show=AsyncMock(
            return_value={"NetworkSettings": {"Networks": {"bridge": {}}}},
        )
    )
    with pytest.raises(EgressUnmediatedPathError) as unmediated:
        await provider._verify_mediated_attachment("ref-1", container, mediated)
    assert unmediated.value.error_code == "egress.unmediated_path"
    destroy.assert_awaited_once_with("ref-1")


async def test_mediator_removal_fails_closed_at_mint_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import farna.core.bundled_runner.runner_dispatch as runner_dispatch
    import farna.core.pipeline_engine.node_runner as nrm

    closed_port = _closed_loopback_port()
    url = f"http://127.0.0.1:{closed_port}"
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_URL", url)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL", url)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")

    mint = AsyncMock()
    monkeypatch.setattr(nrm, "_build_sandbox_envs", mint)
    request = runner_dispatch._SandboxEnvSetupRequest(
        node_def={"node_id": "node-7", "capability_scope": {}},
        run_id=str(uuid.uuid4()),
        pipeline_id="pipe-1",
        org_id=str(uuid.uuid4()),
        sandbox_mode="script",
        state={},
        session_factory=None,
        wallclock_budget_seconds=None,
        start_time=0.0,
        attempt_key="attempt-key",
        sandbox_timeout=60,
        input_json="{}",
        provider="runner_docker",
        runner_bindings={},
        mediated_egress=_mediated(closed_port),
    )
    with pytest.raises(EgressMediatorUnavailableError) as mint_error:
        await runner_dispatch._resolve_sandbox_envs_with_script_setup(request)
    assert mint_error.value.error_code == "egress.mediator_unavailable"
    mint.assert_not_called()

    provider = DockerRuntimeProvider()
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        image_ref="alpine:3.20",
        egress_policy="outbound",
        egress_broker_enabled=True,
    )
    with pytest.raises(EgressMediatorUnavailableError) as dispatch_error:
        await provider.create_workspace(spec)
    assert dispatch_error.value.error_code == "egress.mediator_unavailable"
    assert provider._client is None
    assert not provider._workspaces
