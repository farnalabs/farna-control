import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

import farna.core.pipeline_engine.node_runner as nr
from farna.core.model_backend_hub import BackendInitialisationError, ModelBackendHub
from farna.core.pipeline_engine.executor import PipelineExecutor

_CANARY = "sk-CANARY-VALUE-3744"


class _Row:
    def __init__(self, id_: uuid.UUID) -> None:
        self.id = id_
        self.provider = "custom"
        self.model_id = "stub"
        self.name = "Stub Model (Demo)"
        self.credentials_ciphertext = Fernet(Fernet.generate_key()).encrypt(_CANARY.encode())
        self.default_params: dict[str, object] = {}
        self.fallback_backend_ids: tuple[uuid.UUID, ...] = ()


async def _hub_with_failed_backend(row: _Row) -> ModelBackendHub:
    hub = ModelBackendHub()
    secrets = AsyncMock()
    secrets.get_secret = AsyncMock(side_effect=KeyError("missing"))
    settings = SimpleNamespace(fernet_key=Fernet.generate_key().decode(), fernet_key_old="")
    with patch("farna.settings.get_settings", return_value=settings):
        await hub.initialise([row], secrets_backend=secrets)
    return hub


async def _raised_init_error(row: _Row) -> BackendInitialisationError:
    hub = await _hub_with_failed_backend(row)
    with patch("farna.core.pipeline_engine.decorator.get_model_backend_hub", return_value=hub), pytest.raises(BackendInitialisationError) as exc_info:
        await nr._invoke_node_model("hello", str(row.id), "n-agent")
    return exc_info.value


def _mock_compiled_raising(exc: Exception) -> MagicMock:
    async def _astream(state: object, config: object, *, version: str = "v1") -> object:
        raise exc
        yield

    compiled = MagicMock()
    compiled.astream_events = _astream
    return compiled


async def test_invoke_node_model_surfaces_credential_init_failure_cause() -> None:
    row = _Row(uuid.uuid4())

    err = await _raised_init_error(row)

    message = str(err)
    assert str(row.id) in message
    assert "Stub Model (Demo)" in message
    assert "credentials could not be resolved or decrypted" in message
    assert _CANARY not in message


async def test_stream_graph_error_detail_reports_backend_init_failure_cause() -> None:
    row = _Row(uuid.uuid4())
    exc = await _raised_init_error(row)

    broker = MagicMock()
    broker.publish = MagicMock()
    broker.is_closed = False
    executor = PipelineExecutor(MagicMock())
    executor._otel_bridge = MagicMock()

    status, error_code, error_detail, _usage = await executor._stream_graph(
        _mock_compiled_raising(exc),
        None,
        {"configurable": {"thread_id": "org:run"}},
        {"n-agent"},
        broker,
        uuid.uuid4(),
    )

    assert status == "failed"
    assert error_code == "harness.executor_failed"
    assert error_detail is not None
    assert "BackendInitialisationError" in error_detail
    assert str(row.id) in error_detail
    assert "Stub Model (Demo)" in error_detail
    assert "credentials could not be resolved or decrypted" in error_detail
    assert "not found" not in error_detail
    assert _CANARY not in error_detail
