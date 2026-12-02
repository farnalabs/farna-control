"""Unit tests for ModelBackendHub lifecycle, lookup errors, health checks.

Requires no DB — uses StubModelBackend and AsyncMock-backed doubles.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.air_gap import AIR_GAP_MODE_KEY
from farna.core.model_backend_hub import (
    AirGapModelBackendRefusedError,
    BackendDecryptError,
    BackendNotFoundError,
    BackendUnavailableError,
    ModelBackendHub,
)
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.model_backends.base import HealthResult
from farna.model_backends.stub import StubModelBackend


@pytest.fixture
async def hub() -> AsyncGenerator[ModelBackendHub, None]:
    async with ModelBackendHub() as h:
        yield h


@pytest.fixture
def backend() -> StubModelBackend:
    return StubModelBackend()


# ---------------------------------------------------------------------------
# Exception constructors — messages carry the backend id
# ---------------------------------------------------------------------------


def test_backend_not_found_error_message() -> None:
    bid = uuid.uuid4()
    err = BackendNotFoundError(bid)
    assert str(err) == f"Backend {bid} not found"
    assert err.backend_id == bid


def test_backend_unavailable_error_message() -> None:
    bid = uuid.uuid4()
    err = BackendUnavailableError(bid)
    assert str(err) == f"No healthy backend available; requested {bid}"
    assert err.backend_id == bid


def test_backend_decrypt_error_message() -> None:
    bid = uuid.uuid4()
    err = BackendDecryptError(bid)
    assert str(err) == f"Failed to decrypt credentials for model backend {bid}"
    assert err.backend_id == bid


# ---------------------------------------------------------------------------
# Context manager lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_aexit_clears_all_backend_state(
    hub: ModelBackendHub,
    backend: StubModelBackend,
) -> None:
    bid = uuid.uuid4()
    hub.register(bid, backend)
    hub._fallbacks[bid] = [uuid.uuid4()]
    await hub.__aexit__(None, None, None)
    assert not hub._backends
    assert not hub._healthy
    assert not hub._fallbacks


@pytest.mark.anyio
async def test_aexit_with_exception_logs_and_clears(
    caplog: pytest.LogCaptureFixture,
    backend: StubModelBackend,
) -> None:
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, backend)
    with pytest.raises(RuntimeError, match="boom"):
        async with hub:
            raise RuntimeError("boom")
    assert not hub._backends
    assert "ModelBackendHub exiting due to error" in caplog.text


def test_register_overwrite_warns_and_replaces(
    backend: StubModelBackend,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    replacement = StubModelBackend()
    hub.register(bid, backend)
    hub.register(bid, replacement)
    assert hub._backends[bid] is replacement
    assert "Overwriting already registered backend" in caplog.text


def test_backend_ids_property(hub: ModelBackendHub, backend: StubModelBackend) -> None:
    bid = uuid.uuid4()
    assert not hub.backend_ids
    hub.register(bid, backend)
    assert hub.backend_ids == frozenset({bid})


# ---------------------------------------------------------------------------
# get() / get_with_rotation() — unknown backend
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_unknown_backend_raises_not_found(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    with pytest.raises(BackendNotFoundError):
        await hub.get(bid)


@pytest.mark.anyio
async def test_get_with_rotation_unknown_backend_raises_unavailable(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    with pytest.raises(BackendUnavailableError):
        await hub.get_with_rotation(bid)


@pytest.mark.anyio
async def test_get_with_rotation_no_healthy_backend_anywhere(
    hub: ModelBackendHub,
    backend: StubModelBackend,
) -> None:
    bid = uuid.uuid4()
    other = uuid.uuid4()
    hub.register(bid, backend)
    hub.register(other, StubModelBackend())
    hub.mark_unhealthy(bid)
    hub.mark_unhealthy(other)
    with pytest.raises(BackendUnavailableError):
        await hub.get_with_rotation(bid)


# ---------------------------------------------------------------------------
# mark_unhealthy()
# ---------------------------------------------------------------------------


def test_mark_unhealthy_unknown_backend_raises(hub: ModelBackendHub) -> None:
    with pytest.raises(BackendNotFoundError):
        hub.mark_unhealthy(uuid.uuid4())


@pytest.mark.anyio
async def test_mark_unhealthy_then_get_uses_fallback(
    hub: ModelBackendHub,
    backend: StubModelBackend,
) -> None:
    primary, fallback = uuid.uuid4(), uuid.uuid4()
    hub.register(primary, backend)
    hub.register(fallback, StubModelBackend())
    hub.mark_unhealthy(primary)
    hub._fallbacks[primary] = [fallback]
    result = await hub.get(primary)
    assert result is hub._backends[fallback]


# ---------------------------------------------------------------------------
# health_check()
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_health_check_unknown_backend_returns_not_ok(hub: ModelBackendHub) -> None:
    result = await hub.health_check(uuid.uuid4())
    assert result == HealthResult(ok=False, detail="Backend not registered")


@pytest.mark.anyio
async def test_health_check_marks_backend_healthy(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    fake = AsyncMock()
    fake.health_check = AsyncMock(return_value=HealthResult(ok=True, detail="ok"))
    hub.register(bid, fake)
    result = await hub.health_check(bid)
    assert result.ok is True
    assert hub._healthy[bid] is True


@pytest.mark.anyio
async def test_health_check_marks_backend_unhealthy_on_failure(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    fake = AsyncMock()
    fake.health_check = AsyncMock(side_effect=RuntimeError("backend on fire"))
    hub.register(bid, fake)
    result = await hub.health_check(bid)
    assert result.ok is False
    assert result.detail == "backend on fire"
    assert hub._healthy[bid] is False


@pytest.mark.anyio
async def test_health_check_truncates_long_error_detail(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    fake = AsyncMock()
    fake.health_check = AsyncMock(side_effect=RuntimeError("x" * 2000))
    hub.register(bid, fake)
    result = await hub.health_check(bid)
    assert result.ok is False
    assert len(result.detail) == 500
    assert hub._healthy[bid] is False


@pytest.mark.anyio
async def test_health_check_timeout_marks_unhealthy(
    hub: ModelBackendHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bid = uuid.uuid4()
    fake = AsyncMock()

    async def _slow() -> HealthResult:
        await asyncio.sleep(5)
        return HealthResult(ok=True, detail="late")

    fake.health_check = _slow
    hub.register(bid, fake)
    monkeypatch.setattr("farna.core.model_backend_hub._HEALTH_CHECK_TIMEOUT", 0.05)
    result = await hub.health_check(bid)
    assert result == HealthResult(ok=False, detail="Health check timed out")
    assert hub._healthy[bid] is False


@pytest.mark.anyio
async def test_health_check_propagates_cancellation(hub: ModelBackendHub) -> None:
    bid = uuid.uuid4()
    fake = AsyncMock()
    fake.health_check = AsyncMock(side_effect=asyncio.CancelledError())
    hub.register(bid, fake)
    with pytest.raises(asyncio.CancelledError):
        await hub.health_check(bid)


# ---------------------------------------------------------------------------
# Failover audit event cancellation propagation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_propagates_audit_logger_cancellation(
    hub: ModelBackendHub,
    backend: StubModelBackend,
) -> None:
    primary, fallback = uuid.uuid4(), uuid.uuid4()
    hub.register(primary, backend)
    hub.register(fallback, StubModelBackend())
    hub.mark_unhealthy(primary)
    hub._fallbacks[primary] = [fallback]

    async def _cancel(_event: dict) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await hub.get(primary, audit_logger=_cancel)


# ---------------------------------------------------------------------------
# FAR-2978: air-gap execution-time refusal of retained model backends
# ---------------------------------------------------------------------------


@pytest.fixture
def enable_air_gap() -> Generator[None, None, None]:
    """Turn air-gap mode ON for one test, then restore the default."""
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    yield
    RuntimeConfigStore.reset()


@pytest.fixture
def disable_air_gap() -> Generator[None, None, None]:
    """Guarantee air-gap mode is OFF for one test (the default)."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


@pytest.mark.anyio
async def test_get_refuses_non_capable_provider_when_air_gap_on(enable_air_gap) -> None:
    """A retained cloud backend is refused at use, not silently returned."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, StubModelBackend(), provider="openai", backend_name="gpt-4")

    # The record is retained and stays visible while its use is blocked.
    assert bid in hub.backend_ids
    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await hub.get(bid)

    err = exc_info.value
    assert err.backend_id == bid
    assert err.provider == "openai"
    assert err.backend_name == "gpt-4"
    assert "gpt-4" in str(err)
    assert "openai" in str(err)
    assert "air-gap mode" in str(err)


@pytest.mark.anyio
async def test_get_returns_non_capable_provider_when_air_gap_off(disable_air_gap) -> None:
    """OFF mode is unchanged: the same retained cloud backend resolves normally."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    backend = StubModelBackend()
    hub.register(bid, backend, provider="openai", backend_name="gpt-4")

    assert await hub.get(bid) is backend


@pytest.mark.anyio
async def test_get_returns_capable_provider_when_air_gap_on(enable_air_gap) -> None:
    """An in-perimeter provider is still usable while the mode is ON."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    backend = StubModelBackend()
    hub.register(bid, backend, provider="ollama", backend_name="local-llama")

    assert await hub.get(bid) is backend


@pytest.mark.anyio
async def test_get_refuses_cloud_fallback_when_air_gap_on(enable_air_gap) -> None:
    """A cloud fallback must not be handed out when the primary is unhealthy."""
    hub = ModelBackendHub()
    primary, fallback = uuid.uuid4(), uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-llama")
    hub.register(fallback, StubModelBackend(), provider="openai", backend_name="gpt-4")
    hub.mark_unhealthy(primary)
    hub._fallbacks[primary] = [fallback]

    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await hub.get(primary)

    assert exc_info.value.provider == "openai"
    assert exc_info.value.backend_id == fallback


@pytest.mark.anyio
async def test_get_with_rotation_refuses_non_capable_primary_when_air_gap_on(enable_air_gap) -> None:
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, StubModelBackend(), provider="openai", backend_name="gpt-4")

    with pytest.raises(AirGapModelBackendRefusedError):
        await hub.get_with_rotation(bid)


@pytest.mark.anyio
async def test_get_with_rotation_refuses_cloud_scan_fallback_when_air_gap_on(enable_air_gap) -> None:
    """The scan-all rotation path must not return a cloud backend either."""
    hub = ModelBackendHub()
    primary = uuid.uuid4()
    cloud = uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-llama")
    hub.register(cloud, StubModelBackend(), provider="openai", backend_name="gpt-4")
    hub.mark_unhealthy(primary)

    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await hub.get_with_rotation(primary)

    assert exc_info.value.backend_id == cloud


@pytest.mark.anyio
async def test_get_with_rotation_returns_capable_fallback_when_air_gap_on(enable_air_gap) -> None:
    """Rotation still works between two in-perimeter backends."""
    hub = ModelBackendHub()
    primary, fallback = uuid.uuid4(), uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-llama")
    fallback_backend = StubModelBackend()
    hub.register(fallback, fallback_backend, provider="vllm", backend_name="local-vllm")
    hub.mark_unhealthy(primary)
    hub._fallbacks[primary] = [fallback]

    result = await hub.get_with_rotation(primary)

    assert result.rotated is True
    assert result.backend is fallback_backend


@pytest.mark.anyio
async def test_get_refuses_unknown_provider_when_air_gap_on(enable_air_gap) -> None:
    """An unverifiable provider is refused (fail closed), never assumed capable."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    # StubModelBackend exposes no backend_id, so no provider can be derived.
    hub.register(bid, StubModelBackend())

    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await hub.get(bid)

    assert exc_info.value.provider == "unknown"


@pytest.mark.anyio
async def test_creds_for_refuses_non_capable_provider_when_air_gap_on(enable_air_gap) -> None:
    """A provision-time credential read is a USE: the cloud key must be withheld."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, StubModelBackend(), provider="openai", backend_name="gpt-4")
    hub._creds[bid] = {"api_key": "sk-cloud"}

    # The record and its credentials are retained; only the read is refused.
    assert bid in hub.backend_ids
    # ``creds_for`` is synchronous and is called off-loop exactly as the async
    # dispatch path does (see ``runner_bindings._resolve_binding_values``).
    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await asyncio.to_thread(hub.creds_for, bid)

    assert exc_info.value.backend_id == bid
    assert exc_info.value.provider == "openai"
    assert "gpt-4" in str(exc_info.value)


@pytest.mark.anyio
async def test_creds_for_returns_credentials_when_air_gap_off(disable_air_gap) -> None:
    """OFF mode is unchanged: the credentials resolve normally."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, StubModelBackend(), provider="openai", backend_name="gpt-4")
    hub._creds[bid] = {"api_key": "sk-cloud"}

    assert await asyncio.to_thread(hub.creds_for, bid) == {"api_key": "sk-cloud"}


@pytest.mark.anyio
async def test_creds_for_returns_credentials_for_capable_provider_when_air_gap_on(enable_air_gap) -> None:
    """An in-perimeter backend's credentials remain readable while ON."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    hub.register(bid, StubModelBackend(), provider="ollama", backend_name="local-llama")
    hub._creds[bid] = {"api_key": ""}

    assert await asyncio.to_thread(hub.creds_for, bid) == {"api_key": ""}


def test_creds_for_unregistered_backend_returns_none() -> None:
    """An unknown id has nothing to refuse: the historical ``None`` is kept."""
    assert ModelBackendHub().creds_for(uuid.uuid4()) is None


@pytest.mark.anyio
async def test_health_check_reports_refusal_without_probing_when_air_gap_on(enable_air_gap) -> None:
    """A cloud backend is never probed (a network use) — it reports the refusal."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    backend = MagicMock()
    backend.health_check = AsyncMock(return_value=HealthResult(ok=True, detail="probed"))
    hub.register(bid, backend, provider="openai", backend_name="gpt-4")

    result = await hub.health_check(bid)

    assert result.ok is False
    assert "gpt-4" in result.detail
    assert "air-gap mode" in result.detail
    # Not probed at all, and marked unhealthy so a later rotation skips it.
    backend.health_check.assert_not_awaited()
    assert hub._healthy[bid] is False


@pytest.mark.anyio
async def test_health_check_probes_capable_backend_when_air_gap_on(enable_air_gap) -> None:
    """An in-perimeter backend is still probed normally while ON."""
    hub = ModelBackendHub()
    bid = uuid.uuid4()
    backend = MagicMock()
    backend.health_check = AsyncMock(return_value=HealthResult(ok=True, detail="ok"))
    hub.register(bid, backend, provider="ollama", backend_name="local-llama")

    result = await hub.health_check(bid)

    assert result.ok is True
    backend.health_check.assert_awaited_once()
    assert hub._healthy[bid] is True


@pytest.mark.anyio
async def test_get_prefers_a_capable_fallback_over_an_earlier_cloud_one(enable_air_gap) -> None:
    """A usable local fallback is not lost to an earlier incompatible fallback."""
    hub = ModelBackendHub()
    primary, cloud, local = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-primary")
    hub.register(cloud, StubModelBackend(), provider="openai", backend_name="gpt-4")
    local_backend = StubModelBackend()
    hub.register(local, local_backend, provider="vllm", backend_name="local-vllm")
    hub.mark_unhealthy(primary)
    hub._fallbacks[primary] = [cloud, local]

    assert await hub.get(primary) is local_backend


@pytest.mark.anyio
async def test_get_with_rotation_scan_skips_cloud_for_a_later_capable_backend(enable_air_gap) -> None:
    """The scan-all rotation path continues past an incompatible healthy backend."""
    hub = ModelBackendHub()
    primary, cloud, local = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-primary")
    hub.register(cloud, StubModelBackend(), provider="openai", backend_name="gpt-4")
    local_backend = StubModelBackend()
    hub.register(local, local_backend, provider="vllm", backend_name="local-vllm")
    hub.mark_unhealthy(primary)

    result = await hub.get_with_rotation(primary)

    assert result.rotated is True
    assert result.backend is local_backend
    assert result.used_fallback_id == local


@pytest.mark.anyio
async def test_get_with_rotation_scan_raises_refusal_when_every_healthy_backend_is_cloud(enable_air_gap) -> None:
    """With no capable healthy backend the scan raises the typed refusal (not 'unavailable')."""
    hub = ModelBackendHub()
    primary, cloud_a, cloud_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub.register(primary, StubModelBackend(), provider="ollama", backend_name="local-primary")
    hub.register(cloud_a, StubModelBackend(), provider="openai", backend_name="gpt-4")
    hub.register(cloud_b, StubModelBackend(), provider="anthropic", backend_name="claude")
    hub.mark_unhealthy(primary)

    with pytest.raises(AirGapModelBackendRefusedError) as exc_info:
        await hub.get_with_rotation(primary)

    # The first incompatible healthy backend in scan order names the cause.
    assert exc_info.value.backend_id == cloud_a
