"""Packaging network-egress proof for PKG-07 (no relay or phone-home).

A default self-hosted install is single-organisation and must not contact a
Farnalabs-operated service. The shipped egress paths are opt-in and disabled by
default:

* OpenTelemetry export requires ``FARNA_CONTROL_TELEMETRY_ENABLED=true`` plus an
  explicit collector endpoint; both default off / empty.
* The opt-in update check requires ``FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED=true``
  plus a configured feed URL; both default off / empty.
* Product analytics requires an explicit endpoint URL, an instance secret, the
  instance switch (operator / env / partner-licence default) and per-org consent;
  the shipped defaults leave the endpoint empty, the consent level ``off`` and
  the instance switch ``off``.

These tests observe the default run at the socket boundary (any non-local DNS or
connect attempt is recorded and blocked), pin the default settings values, and
include a negative control proving the observer catches a real outbound attempt.
The single-organisation offline run is proven separately by
``backend/tests/integration/test_offline_single_org.py``.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, NoReturn, Self
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from farna.core.product_analytics.consent import (
    default_consent_state,
    is_egress_allowed,
    resolve_instance_analytics_switch,
)
from farna.core.product_analytics.constants import LEVEL_OFF, SWITCH_SOURCE_DEFAULT
from farna.core.product_analytics.metrics_dump import metrics_dump
from farna.core.runtime_config.store import RuntimeConfigStore
from farna.core.runtime_config.telemetry_bridge import is_telemetry_enabled
from farna.core.update_check.models import STATUS_DISABLED, UpdateCheckConfig
from farna.core.update_check.service import UpdateCheckEgressDisabledError, UpdateCheckService
from farna.otel_bridge.export import setup_otel, shutdown_otel
from farna.settings import Settings
from tests.unit.core.update_check.helpers import DictStore
from tests.unit.otel_bridge.conftest import reset_global_provider, span_processors

#: Every ambient setting that could turn a default install's egress on. Cleared
#: so the tests measure the SHIPPED defaults, not this workstation's shell.
_ENV_KEYS_TO_CLEAR: tuple[str, ...] = (
    "FARNA_CONTROL_MULTI_ORG_ENABLED",
    "FARNA_CONTROL_TELEMETRY_ENABLED",
    "FARNA_CONTROL_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET",
    "FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED",
    "FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED",
    "FARNA_CONTROL_UPDATE_CHECK_FEED_URL",
    "FARNA_CONTROL_LICENSE_KEY",
)


def _build_default_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Build a Settings instance with every ambient egress-affecting env key cleared."""
    for key in _ENV_KEYS_TO_CLEAR:
        monkeypatch.delenv(key, raising=False)
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        _env_file=None,
    )


class OutboundEgressError(AssertionError):
    """Raised by the test observer when a default run attempts network egress."""


class _NetworkObserver:
    """Records and blocks every outbound destination not explicitly allowed."""

    def __init__(self, *, allow_loopback: bool) -> None:
        self.allow_loopback = allow_loopback
        self.attempts: list[str] = []

    def is_allowed(self, host: object) -> bool:
        if not self.allow_loopback:
            return False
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
        self.attempts.append(destination)
        raise OutboundEgressError(f"outbound network attempt observed: {destination}")


@contextmanager
def _observe_network(monkeypatch: pytest.MonkeyPatch, *, allow_loopback: bool = False) -> Iterator[_NetworkObserver]:
    """Patch DNS resolution and socket connects to observe outbound egress.

    With ``allow_loopback=False`` (the unit default-run test) literally no
    network call can succeed. With ``allow_loopback=True`` (the integration run)
    only loopback destinations (the local Postgres testcontainer) pass through
    and every external destination is recorded and refused.
    """
    observer = _NetworkObserver(allow_loopback=allow_loopback)
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if observer.is_allowed(host):
            return real_getaddrinfo(host, port, *args, **kwargs)
        return observer.block(f"getaddrinfo {host}:{port}")

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        if isinstance(address, (str, bytes)):
            return real_connect(sock, address)
        host = address[0] if isinstance(address, tuple) and address else None
        if observer.is_allowed(host):
            return real_connect(sock, address)
        return observer.block(f"connect {address!r}")

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        if isinstance(address, (str, bytes)):
            return real_connect_ex(sock, address)
        host = address[0] if isinstance(address, tuple) and address else None
        if observer.is_allowed(host):
            return real_connect_ex(sock, address)
        return observer.block(f"connect_ex {address!r}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield observer


@pytest.fixture(autouse=True)
def _isolated_otel_provider() -> Iterator[None]:
    """Keep the global OTel provider isolated and shut down after each test."""
    reset_global_provider()
    yield
    shutdown_otel()
    reset_global_provider()


@pytest.fixture
def default_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """A Settings instance carrying the shipped defaults, with ambient env cleared."""
    return _build_default_settings(monkeypatch)


class _EmptyResult:
    """Result double for the no-row reads on the default analytics path."""

    def scalar_one_or_none(self) -> None:
        return None

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        return iter(())


class _IdleSession:
    """Minimal async session double: no rows, no network."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[_IdleSession]:
        yield self

    async def execute(self, *_args: Any, **_kwargs: Any) -> _EmptyResult:
        return _EmptyResult()


class _IdleSessionFactory:
    """Factory returning the idle session double."""

    def __init__(self) -> None:
        self._session = _IdleSession()

    def __call__(self) -> _IdleSession:
        return self._session


def _refuse_http_client() -> httpx.AsyncClient:
    raise AssertionError("a default run must not construct an HTTP client")


def test_default_configuration_keeps_external_telemetry_off(default_settings: Settings) -> None:
    """Shipped defaults leave OTel, product analytics and the update check off."""
    assert default_settings.telemetry_enabled is False
    assert not default_settings.otlp_traces_endpoint
    assert not default_settings.product_analytics_endpoint_url
    assert not default_settings.product_analytics_instance_secret
    assert default_settings.update_check_egress_allowed is False
    assert not default_settings.update_check_feed_url
    assert default_settings.multi_org_enabled is False
    assert RuntimeConfigStore().get("FARNA_CONTROL_TELEMETRY_ENABLED") == "false"
    consent = default_consent_state()
    assert consent["level"] == LEVEL_OFF
    assert is_egress_allowed(False, str(consent["level"])) is False


#: The Settings fields asserted as off by the shipped-default tests. Their env
#: aliases are derived from the model itself, independently of the cleanup
#: tuple, so a key dropped from ``_ENV_KEYS_TO_CLEAR`` fails this proof.
_ASSERTED_DEFAULT_FIELDS: tuple[str, ...] = (
    "telemetry_enabled",
    "otlp_traces_endpoint",
    "product_analytics_endpoint_url",
    "product_analytics_instance_secret",
    "update_check_egress_allowed",
    "update_check_feed_url",
    "multi_org_enabled",
)


def _asserted_default_env_keys() -> tuple[str, ...]:
    keys: list[str] = []
    for field_name in _ASSERTED_DEFAULT_FIELDS:
        field = Settings.model_fields[field_name]
        alias = field.validation_alias if isinstance(field.validation_alias, str) else field.alias
        assert isinstance(alias, str)
        keys.append(alias)
    return tuple(keys)


def test_default_settings_are_independent_of_ambient_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting every asserted default's env alias truthy cannot leak into the defaults.

    This is the writer-side isolation proof for the default_settings fixture:
    the env aliases come from ``Settings.model_fields`` (not from the cleanup
    tuple), so removing a key from ``_ENV_KEYS_TO_CLEAR`` would leave it set and
    fail the assertions instead of passing vacuously.
    """
    env_keys = _asserted_default_env_keys()
    assert set(env_keys).issubset(_ENV_KEYS_TO_CLEAR)
    for key in env_keys:
        monkeypatch.setenv(key, "true")

    settings = _build_default_settings(monkeypatch)

    assert settings.telemetry_enabled is False
    assert not settings.otlp_traces_endpoint
    assert not settings.product_analytics_endpoint_url
    assert not settings.product_analytics_instance_secret
    assert settings.update_check_egress_allowed is False
    assert not settings.update_check_feed_url
    assert settings.multi_org_enabled is False


@pytest.mark.asyncio
async def test_stored_admin_update_check_config_cannot_override_egress_ceiling(default_settings: Settings) -> None:
    """Stored auto-check config is resolved, but the env ceiling stays the hard gate."""
    stored = UpdateCheckConfig(auto_check_enabled=True, feed_url="https://updates.example.test/feed.json", interval_seconds=7200)
    resolved = await UpdateCheckService(settings=default_settings).resolve_config(DictStore(config=stored))
    assert resolved.auto_check_enabled is True
    assert resolved.feed_url == "https://updates.example.test/feed.json"
    assert resolved.interval_seconds == 7200

    def exploding_factory() -> httpx.AsyncClient:
        raise AssertionError("stored config must not allow egress over the env ceiling")

    service = UpdateCheckService(settings=default_settings, http_client_factory=exploding_factory)
    status = await service.get_status(DictStore(config=stored), running_version="0.0.0")
    assert status.egress_allowed is False
    assert status.auto_check_enabled is True
    assert status.state == STATUS_DISABLED
    with pytest.raises(UpdateCheckEgressDisabledError):
        await service.run_check(DictStore(config=stored), running_version="0.0.0")


@pytest.mark.asyncio
async def test_default_instance_analytics_switch_and_egress_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """No stored switch, no env override and no licence claim resolves OFF."""
    monkeypatch.delenv("FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED", raising=False)
    with (
        patch("farna.core.product_analytics.consent.get_config", new=AsyncMock(return_value=None)),
        patch("farna.core.product_analytics.consent.get_license", return_value=None),
    ):
        state = await resolve_instance_analytics_switch(AsyncMock())
    assert state.enabled is False
    assert state.source == SWITCH_SOURCE_DEFAULT
    assert is_egress_allowed(state.enabled, str(default_consent_state()["level"])) is False


@pytest.mark.asyncio
async def test_default_run_makes_no_outbound_relay_or_telemetry_call(
    default_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default run of every telemetry / relay gate attempts zero network calls."""
    store = RuntimeConfigStore()
    idle_factory = _IdleSessionFactory()

    with (
        _observe_network(monkeypatch) as observer,
        patch("farna.settings.get_settings", return_value=default_settings),
        patch("farna.core.runtime_config.store.get_runtime_config_store", return_value=store),
        patch("farna.core.saq_worker._make_system_session_factory", return_value=idle_factory),
        patch("farna.core.product_analytics.metrics_dump._purge_staging", new=AsyncMock(return_value=0)),
        patch("farna.core.product_analytics.metrics_dump._should_dump_now", new=AsyncMock(return_value=True)),
        patch("farna.core.product_analytics.consent.get_config", new=AsyncMock(return_value=None)),
        patch("farna.core.product_analytics.consent.get_license", return_value=None),
    ):
        telemetry_enabled = is_telemetry_enabled()
        assert telemetry_enabled is False
        setup_otel(service_name=default_settings.otel_service_name, telemetry_enabled=telemetry_enabled)
        provider = trace.get_tracer_provider()
        assert isinstance(provider, TracerProvider)
        assert not span_processors(provider)

        default_update_service = UpdateCheckService(
            settings=default_settings,
            http_client_factory=_refuse_http_client,
        )
        with pytest.raises(UpdateCheckEgressDisabledError):
            await default_update_service.run_check(DictStore(), running_version="0.0.0")
        update_status = await default_update_service.get_status(DictStore(), running_version="0.0.0")
        assert update_status.egress_allowed is False
        assert update_status.auto_check_enabled is False
        assert update_status.state == STATUS_DISABLED
        assert not update_status.feed_url

        dump_result = await metrics_dump({})
        assert dump_result["skipped"] == "instance_switch_off"
        assert "dumped_dates" not in dump_result

    assert not observer.attempts


def test_network_observer_blocks_an_outbound_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the observer records and refuses a real outbound attempt."""
    with _observe_network(monkeypatch) as observer:
        with pytest.raises(OutboundEgressError):
            socket.getaddrinfo("control.farnalabs.invalid", 443)
        with pytest.raises(OutboundEgressError), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.connect(("203.0.113.10", 443))

    assert observer.attempts
    assert observer.attempts[0] == "getaddrinfo control.farnalabs.invalid:443"
    assert observer.attempts[1].startswith("connect ")
