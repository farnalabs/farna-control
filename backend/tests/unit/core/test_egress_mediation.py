"""Unit tests for job egress mediation (FAR-3369, EGRESS-02 / EGRESS-04)."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from typing import Any, Self
from urllib.parse import unquote, urlsplit

import httpx
import pytest

from farna.core import egress_mediation
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_GENERAL,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressBrokerError,
    EgressTokenBroker,
    SealedEgressPolicy,
)
from farna.core.egress_mediation import (
    DEFAULT_MEDIATED_NETWORK,
    DEFAULT_MEDIATOR_URL,
    EGRESS_MEDIATED_NETWORK_ENV,
    EGRESS_MEDIATION_ENV,
    EGRESS_MEDIATOR_PROBE_URL_ENV,
    EGRESS_MEDIATOR_URL_ENV,
    EgressMediationMisconfiguredError,
    EgressMediationMode,
    EgressMediatorUnavailableError,
    EgressUnmediatedPathError,
    EgressWorkspaceNetworkRefusedError,
    MediatedEgress,
    assert_container_only_on_mediated_network,
    assert_mediator_available,
    build_mediated_proxy_env,
    destination_key,
    docker_tier_is_mediated,
    egress_mediation_mode,
    mediated_egress_for_workspace,
    mediated_network_name,
)
from farna.db.bundled_runner_template import BUNDLED_RUNNER_WORKSPACE_NETWORK

_MEDIATION_ENV_VARS = (
    EGRESS_MEDIATION_ENV,
    EGRESS_MEDIATED_NETWORK_ENV,
    EGRESS_MEDIATOR_URL_ENV,
    EGRESS_MEDIATOR_PROBE_URL_ENV,
)


@pytest.fixture(autouse=True)
def _clean_mediation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _MEDIATION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _mediated(**overrides: Any) -> MediatedEgress:
    fields: dict[str, Any] = {
        "policy": SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        "network": DEFAULT_MEDIATED_NETWORK,
        "mediator_url": "http://mediator.internal:3128",
        "probe_url": "http://mediator.internal:9000",
    }
    fields.update(overrides)
    return MediatedEgress(**fields)


class _FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = None, json_error: Exception | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self._json_error = json_error

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._body


class _FakeClient:
    def __init__(self, responses: list[Any], kwargs: dict[str, Any]) -> None:
        self._responses = responses
        self.kwargs = kwargs
        self.urls: list[str] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, url: str) -> _FakeResponse:
        self.urls.append(url)
        outcome = self._responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _install_fake_httpx(monkeypatch: pytest.MonkeyPatch, responses: list[Any]) -> list[_FakeClient]:
    created: list[_FakeClient] = []

    async def _factory(url: str, **kwargs: Any) -> _FakeClient:
        client = _FakeClient(responses, {"url": url, **kwargs})
        created.append(client)
        return client

    async def _allow_networks(url: str) -> tuple[str, ...]:
        return ("192.0.2.10/32",)

    monkeypatch.setattr(egress_mediation, "pinned_async_client", _factory)
    monkeypatch.setattr(egress_mediation, "_probe_allow_networks", _allow_networks)
    return created


# ---------------------------------------------------------------------------
# Mode, network name and mediator URL configuration
# ---------------------------------------------------------------------------


def test_egress_mediation_mode_defaults_to_required() -> None:
    assert egress_mediation_mode() is EgressMediationMode.REQUIRED


def test_egress_mediation_mode_ignores_blank_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "   ")
    assert egress_mediation_mode() is EgressMediationMode.REQUIRED


def test_egress_mediation_mode_parses_required_and_unmediated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "required")
    assert egress_mediation_mode() is EgressMediationMode.REQUIRED
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, " UnMediated ")
    assert egress_mediation_mode() is EgressMediationMode.UNMEDIATED


def test_egress_mediation_mode_refuses_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "off")
    with pytest.raises(EgressMediationMisconfiguredError) as exc_info:
        egress_mediation_mode()
    assert exc_info.value.error_code == "egress.mediation_misconfigured"
    assert EGRESS_MEDIATION_ENV in str(exc_info.value)


def test_docker_tier_is_mediated_only_for_docker_under_required_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    assert docker_tier_is_mediated("docker") is True
    assert docker_tier_is_mediated("kubernetes") is False
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "unmediated")
    assert docker_tier_is_mediated("docker") is False


def test_docker_tier_check_reads_mode_only_for_docker_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "bogus")
    assert docker_tier_is_mediated("kubernetes") is False
    with pytest.raises(EgressMediationMisconfiguredError):
        docker_tier_is_mediated("docker")


def test_mediated_network_name_defaults_validates_and_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mediated_network_name() == DEFAULT_MEDIATED_NETWORK
    monkeypatch.setenv(EGRESS_MEDIATED_NETWORK_ENV, "  custom-mediated  ")
    assert mediated_network_name() == "custom-mediated"
    monkeypatch.setenv(EGRESS_MEDIATED_NETWORK_ENV, "host")
    with pytest.raises(EgressMediationMisconfiguredError) as exc_info:
        mediated_network_name()
    assert EGRESS_MEDIATED_NETWORK_ENV in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_value",
    [
        "ftp://mediator:3128",
        "http://mediator",
        "http://mediator:3128/path",
        "http://user@mediator:3128",
        "http://mediator:3128?x=1",
        "http://mediator:3128#fragment",
        "HTTP://mediator:3128",
        "http://mediator:notaport",
        "http://[broken",
    ],
    ids=[
        "wrong-scheme",
        "missing-port",
        "path",
        "userinfo",
        "query",
        "fragment",
        "uppercase-scheme",
        "non-numeric-port",
        "malformed-ipv6",
    ],
)
def test_mediator_base_url_refuses_malformed_values(monkeypatch: pytest.MonkeyPatch, bad_value: str) -> None:
    monkeypatch.setenv(EGRESS_MEDIATOR_URL_ENV, bad_value)
    with pytest.raises(EgressMediationMisconfiguredError) as exc_info:
        mediated_egress_for_workspace(
            broker_enabled=True,
            egress_policy="outbound",
            allowlist_json=None,
            workspace_network=None,
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
    assert exc_info.value.error_code == "egress.mediation_misconfigured"


def test_mediator_base_url_default_trims_slash_and_probe_override(monkeypatch: pytest.MonkeyPatch) -> None:
    default = mediated_egress_for_workspace(
        broker_enabled=True,
        egress_policy="outbound",
        allowlist_json=None,
        workspace_network=None,
        default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
    )
    assert default is not None
    assert default.mediator_url == DEFAULT_MEDIATOR_URL
    assert default.probe_url == DEFAULT_MEDIATOR_URL

    monkeypatch.setenv(EGRESS_MEDIATOR_URL_ENV, "http://mediator.internal:9999/")
    monkeypatch.setenv(EGRESS_MEDIATOR_PROBE_URL_ENV, "http://probe.internal:8000/")
    custom = mediated_egress_for_workspace(
        broker_enabled=True,
        egress_policy="outbound",
        allowlist_json=None,
        workspace_network=None,
        default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
    )
    assert custom is not None
    assert custom.mediator_url == "http://mediator.internal:9999"
    assert custom.probe_url == "http://probe.internal:8000"


# ---------------------------------------------------------------------------
# Destination keys and sealed policies
# ---------------------------------------------------------------------------


def test_destination_key_canonicalises_hosts_and_addresses() -> None:
    assert destination_key("  API.Example.COM. ", 443) == "api.example.com:443"
    assert destination_key("93.184.216.34", 80) == "93.184.216.34:80"
    assert destination_key("2001:0db8::1", 443) == "[2001:db8::1]:443"
    assert destination_key("[::1]", 8443) == "[::1]:8443"


def _selected_workspace(allowlist_json: str | None, **kwargs: Any) -> Any:
    defaults: dict[str, Any] = {
        "broker_enabled": True,
        "egress_policy": "selected",
        "allowlist_json": allowlist_json,
        "workspace_network": None,
        "default_workspace_network": BUNDLED_RUNNER_WORKSPACE_NETWORK,
    }
    defaults.update(kwargs)
    return mediated_egress_for_workspace(**defaults)


def test_selected_policy_seals_sorted_unique_destination_keys() -> None:
    raw = '[{"host": "B.example.com", "port": 443}, {"host": "a.example.com", "port": 80}, {"host": "b.example.com.", "port": 443}]'
    mediated = _selected_workspace(raw)
    assert mediated is not None
    assert mediated.policy == SealedEgressPolicy(
        mode=SEALED_EGRESS_SELECTED,
        allowlist=("a.example.com:80", "b.example.com:443"),
    )


def test_outbound_policy_seals_without_allowlist() -> None:
    mediated = mediated_egress_for_workspace(
        broker_enabled=True,
        egress_policy="outbound",
        allowlist_json=None,
        workspace_network=None,
        default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
    )
    assert mediated is not None
    assert mediated.policy == SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND)


@pytest.mark.parametrize(
    "allowlist_json",
    [
        None,
        "[]",
        "not-json",
        '{"host": "api.example.com", "port": 443}',
        '[{"host": "api.example.com"}]',
        '[{"port": 443}]',
        '[{"host": "api.example.com", "port": "not-a-port"}]',
        '["not-an-object"]',
    ],
    ids=[
        "none",
        "empty-list",
        "invalid-json",
        "object-not-array",
        "missing-port",
        "missing-host",
        "port-not-int",
        "entry-not-object",
    ],
)
def test_selected_policy_without_usable_allowlist_is_refused(allowlist_json: str | None) -> None:
    with pytest.raises(EgressUnmediatedPathError) as exc_info:
        _selected_workspace(allowlist_json)
    assert exc_info.value.error_code == "egress.unmediated_path"


def test_unknown_egress_policy_is_refused() -> None:
    with pytest.raises(EgressUnmediatedPathError):
        _selected_workspace("[]", egress_policy="allow_all")


# ---------------------------------------------------------------------------
# Workspace mediation decision branches
# ---------------------------------------------------------------------------


def test_policy_none_returns_unmediated() -> None:
    assert (
        mediated_egress_for_workspace(
            broker_enabled=True,
            egress_policy="none",
            allowlist_json=None,
            workspace_network=None,
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
        is None
    )


def test_broker_disabled_returns_unmediated_for_outbound() -> None:
    assert (
        mediated_egress_for_workspace(
            broker_enabled=False,
            egress_policy="outbound",
            allowlist_json=None,
            workspace_network=None,
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
        is None
    )


def test_broker_disabled_refuses_selected_policy() -> None:
    with pytest.raises(EgressUnmediatedPathError):
        _selected_workspace('[{"host": "api.example.com", "port": 443}]', broker_enabled=False)


def test_unmediated_mode_returns_none_for_outbound_and_refuses_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATION_ENV, "unmediated")
    assert (
        mediated_egress_for_workspace(
            broker_enabled=True,
            egress_policy="outbound",
            allowlist_json=None,
            workspace_network=None,
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
        is None
    )
    with pytest.raises(EgressUnmediatedPathError):
        _selected_workspace('[{"host": "api.example.com", "port": 443}]')


@pytest.mark.parametrize(
    "workspace_network",
    [None, "", BUNDLED_RUNNER_WORKSPACE_NETWORK, DEFAULT_MEDIATED_NETWORK],
    ids=["none", "blank", "tier-default", "mediated-network"],
)
def test_mediated_workspace_accepts_default_and_mediated_network_names(workspace_network: str | None) -> None:
    mediated = mediated_egress_for_workspace(
        broker_enabled=True,
        egress_policy="outbound",
        allowlist_json=None,
        workspace_network=workspace_network,
        default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
    )
    assert mediated is not None
    assert mediated.network == DEFAULT_MEDIATED_NETWORK


def test_mediated_workspace_refuses_custom_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EGRESS_MEDIATED_NETWORK_ENV, "custom-mediated")
    mediated = mediated_egress_for_workspace(
        broker_enabled=True,
        egress_policy="outbound",
        allowlist_json=None,
        workspace_network="custom-mediated",
        default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
    )
    assert mediated is not None
    assert mediated.network == "custom-mediated"
    with pytest.raises(EgressWorkspaceNetworkRefusedError) as exc_info:
        mediated_egress_for_workspace(
            broker_enabled=True,
            egress_policy="outbound",
            allowlist_json=None,
            workspace_network="some-other-network",
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
    assert exc_info.value.error_code == "egress.workspace_network_unmediated"


# ---------------------------------------------------------------------------
# Mediator health probe
# ---------------------------------------------------------------------------


async def test_probe_once_reports_healthy_mediator(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _install_fake_httpx(
        monkeypatch,
        [_FakeResponse(200, {"service": "farna-egress-mediator", "status": "ok"})],
    )
    assert await egress_mediation._probe_once("http://mediator:3128/health") is None
    assert created[0].urls == ["http://mediator:3128/health"]
    assert created[0].kwargs["allow_networks"] == ["192.0.2.10/32"]
    assert created[0].kwargs["trust_env"] is False
    assert created[0].kwargs["follow_redirects"] is False


async def test_probe_once_refuses_unresolved_mediator_host(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_networks(url: str) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(egress_mediation, "_probe_allow_networks", _no_networks)
    assert await egress_mediation._probe_once("http://mediator:3128/health") == ("the mediator host could not be resolved")


async def test_probe_once_reports_pinned_client_construction_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _allow_networks(url: str) -> tuple[str, ...]:
        return ("192.0.2.10/32",)

    async def _factory(url: str, **kwargs: Any) -> _FakeClient:
        raise ValueError("address refused")

    monkeypatch.setattr(egress_mediation, "_probe_allow_networks", _allow_networks)
    monkeypatch.setattr(egress_mediation, "pinned_async_client", _factory)
    assert await egress_mediation._probe_once("http://mediator:3128/health") == "ValueError"


async def test_probe_allow_networks_literal_ipv4_and_ipv6() -> None:
    assert await egress_mediation._probe_allow_networks("http://192.0.2.10:3128/health") == ("192.0.2.10/32",)
    assert await egress_mediation._probe_allow_networks("https://[2001:db8::1]/health") == ("2001:db8::1/128",)


async def test_probe_allow_networks_resolves_hostname_and_filters_bad_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.5", 3128)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.5", 3128)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("not-an-ip", 3128)),
    ]
    monkeypatch.setattr(egress_mediation.socket, "getaddrinfo", lambda *args, **kwargs: infos)
    assert await egress_mediation._probe_allow_networks("http://mediator:3128/health") == ("192.0.2.5/32",)


async def test_probe_allow_networks_returns_empty_when_resolution_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(*args: object, **kwargs: object) -> list[object]:
        raise OSError("name resolution failed")

    monkeypatch.setattr(egress_mediation.socket, "getaddrinfo", _fail)
    assert not await egress_mediation._probe_allow_networks("http://mediator:3128/health")


async def test_probe_allow_networks_returns_empty_without_host() -> None:
    assert not await egress_mediation._probe_allow_networks("http://:3128/health")


async def test_probe_allow_networks_bounds_hung_dns_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def _slow(*args: object, **kwargs: object) -> list[object]:
        release.wait()
        return []

    monkeypatch.setattr(egress_mediation, "_PROBE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(egress_mediation.socket, "getaddrinfo", _slow)
    try:
        result = await asyncio.wait_for(egress_mediation._probe_allow_networks("http://mediator:3128/health"), timeout=2)
    finally:
        release.set()
    assert not result


async def test_probe_once_reports_each_unusable_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    cases: list[tuple[Any, str]] = [
        (_FakeResponse(200, {"service": "other", "status": "ok"}), "another service answered"),
        (_FakeResponse(200, ["not", "a", "dict"]), "another service answered"),
        (_FakeResponse(503, {"service": "farna-egress-mediator", "status": "unhealthy", "reason": "signing key"}), "unhealthy: signing key"),
        (_FakeResponse(503, {"service": "farna-egress-mediator", "status": "unhealthy"}), "unhealthy: 503"),
        (_FakeResponse(200, None, json_error=ValueError("not json")), "unrecognised health response"),
        (httpx.ConnectError("refused"), "ConnectError"),
    ]
    for response, expected in cases:
        _install_fake_httpx(monkeypatch, [response])
        assert await egress_mediation._probe_once("http://mediator:3128/health") == expected


async def test_assert_mediator_available_accepts_healthy_mediator(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _install_fake_httpx(
        monkeypatch,
        [_FakeResponse(200, {"service": "farna-egress-mediator", "status": "ok"})],
    )
    await assert_mediator_available(_mediated())
    assert created[0].urls == ["http://mediator.internal:9000/health"]


async def test_assert_mediator_available_retries_then_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = _install_fake_httpx(
        monkeypatch,
        [
            httpx.ConnectError("first refused"),
            httpx.ConnectError("second refused"),
        ],
    )
    with (
        caplog.at_level(logging.ERROR, logger="farna.core.egress_mediation"),
        pytest.raises(EgressMediatorUnavailableError) as exc_info,
    ):
        await assert_mediator_available(_mediated())
    assert len(created) == 2
    assert exc_info.value.error_code == "egress.mediator_unavailable"
    assert "ConnectError" in str(exc_info.value)
    assert "egress_mediation.mediator_unavailable" in caplog.text


async def test_assert_mediator_available_succeeds_on_second_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _install_fake_httpx(
        monkeypatch,
        [
            _FakeResponse(503, {"service": "farna-egress-mediator", "status": "unhealthy"}),
            _FakeResponse(200, {"service": "farna-egress-mediator", "status": "ok"}),
        ],
    )
    await assert_mediator_available(_mediated())
    assert len(created) == 2


# ---------------------------------------------------------------------------
# Container attachment verification
# ---------------------------------------------------------------------------


def _inspected(networks: Any, *, include_settings: bool = True) -> dict[str, Any]:
    if not include_settings:
        return {}
    return {"NetworkSettings": {"Networks": networks}}


def test_container_only_on_internal_mediated_network_is_accepted() -> None:
    mediated = _mediated()
    assert_container_only_on_mediated_network(
        _inspected({mediated.network: {"Gateway": "", "IPv6Gateway": ""}}),
        mediated,
    )


@pytest.mark.parametrize(
    "inspected",
    [
        _inspected(None, include_settings=False),
        _inspected("not-a-mapping"),
        _inspected({}),
        _inspected({"other-network": {"Gateway": ""}}),
        _inspected({"farna-runner-mediated": {"Gateway": ""}, "other": {"Gateway": ""}}),
        _inspected({"farna-runner-mediated": "not-a-mapping"}),
        _inspected({"farna-runner-mediated": {"Gateway": "172.18.0.1"}}),
        _inspected({"farna-runner-mediated": {"Gateway": "", "IPv6Gateway": "fd00::1"}}),
    ],
    ids=[
        "missing-settings",
        "networks-not-mapping",
        "no-network",
        "wrong-network",
        "extra-network",
        "endpoint-not-mapping",
        "bridge-gateway",
        "ipv6-gateway",
    ],
)
def test_container_with_any_other_network_path_is_refused(inspected: dict[str, Any]) -> None:
    with pytest.raises(EgressUnmediatedPathError) as exc_info:
        assert_container_only_on_mediated_network(inspected, _mediated())
    assert exc_info.value.error_code == "egress.unmediated_path"


# ---------------------------------------------------------------------------
# Proxy environment minting
# ---------------------------------------------------------------------------


def _broker() -> EgressTokenBroker:
    return EgressTokenBroker(signing_key="mediation-unit-test-key")


def test_build_mediated_proxy_env_mints_general_token_in_proxy_url() -> None:
    broker = _broker()
    mediated = _mediated(policy=SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=("api.example.com:443",)))
    env = build_mediated_proxy_env(
        mediated,
        run_id="22222222-2222-2222-2222-222222222222",
        org_id="11111111-1111-1111-1111-111111111111",
        node_id="node-4",
        ttl_seconds=600,
        broker=broker,
    )

    assert set(env) == {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"}
    proxy_url = env["HTTP_PROXY"]
    assert env["HTTPS_PROXY"] == proxy_url
    assert env["http_proxy"] == proxy_url
    assert env["https_proxy"] == proxy_url
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert env["no_proxy"] == "localhost,127.0.0.1,::1"

    parsed = urlsplit(proxy_url)
    assert parsed.scheme == "http"
    assert parsed.hostname == "mediator.internal"
    assert parsed.port == 3128
    run_id = unquote(parsed.username or "")
    token = unquote(parsed.password or "")
    assert run_id == "22222222-2222-2222-2222-222222222222"
    claims = broker.verify_token(token, run_id=run_id, audience=EGRESS_AUDIENCE_GENERAL)
    assert claims.org_id == "11111111-1111-1111-1111-111111111111"
    assert claims.node_id == "node-4"
    assert claims.egress_policy == mediated.policy


def test_build_mediated_proxy_env_uses_default_broker_when_none_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(egress_mediation, "default_egress_broker", lambda: broker)
    env = build_mediated_proxy_env(
        _mediated(),
        run_id="22222222-2222-2222-2222-222222222222",
        org_id=None,
        node_id=None,
        ttl_seconds=300,
    )
    token = unquote(urlsplit(env["HTTP_PROXY"]).password or "")
    claims = broker.verify_token(token, run_id="22222222-2222-2222-2222-222222222222", audience=EGRESS_AUDIENCE_GENERAL)
    assert claims.egress_policy == SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND)
    assert claims.node_id is None


def test_mediation_error_hierarchy_uses_broker_base() -> None:
    assert isinstance(EgressMediationMisconfiguredError("x"), EgressBrokerError)
    assert isinstance(EgressMediatorUnavailableError("x"), EgressBrokerError)
    assert isinstance(EgressWorkspaceNetworkRefusedError("x"), EgressBrokerError)
    assert isinstance(EgressUnmediatedPathError("x"), EgressBrokerError)
    assert EgressMediationMisconfiguredError("x").error_code == "egress.mediation_misconfigured"
