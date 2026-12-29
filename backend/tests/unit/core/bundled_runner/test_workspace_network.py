"""Unit tests for the Bundled Runner workspace-network ensure (FAR-3050).

The bug this pins: a native launcher install seeded the "Bundled Runner
(Docker)" profile pointing at ``modulo-runner-workspace``, but nothing ever
created that bridge, so the first ``sandbox_agent`` run died at container
create with ``network modulo-runner-workspace not found``. Compose installs
declare the network in the overlay; the launcher now ensures it.

Every test drives the REAL ensure/inspect code against a fake engine boundary,
so deleting the create-when-absent logic (or the present-is-a-no-op branch)
fails them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import aiodocker
import pytest

from farna.core.bundled_runner import runner_reconciler
from farna.core.bundled_runner import workspace_network as workspace_network_module
from farna.core.bundled_runner.workspace_network import (
    WorkspaceNetworkReport,
    _EngineNetworkBoundary,
    ensure_workspace_network,
    ensure_workspace_network_at_boot,
    inspect_workspace_network,
)
from farna.db.bundled_runner_template import (
    BUNDLED_RUNNER_WORKSPACE_NETWORK,
    TEMPLATE_CONFIG_JSON,
    build_bundled_runner_profile_values,
)

_NETWORK = BUNDLED_RUNNER_WORKSPACE_NETWORK


@pytest.fixture(autouse=True)
def _engine_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default to a configured engine so results never depend on the host.

    ``docker_endpoint_skip_reason`` reads the real environment / local socket
    list; without this a laptop with Docker Desktop running and a CI runner
    without it would take different branches. The no-engine tests override it.
    """
    monkeypatch.setattr(runner_reconciler, "docker_endpoint_skip_reason", lambda: None)


@dataclass
class _FakeNetworkEngine:
    """A fake Docker engine boundary recording the typed calls it receives."""

    exists: bool = False
    internal: bool = True
    gateway: str = ""
    inspect_error: BaseException | None = None
    create_error: BaseException | None = None
    inspect_error_after_create: BaseException | None = None
    #: What the engine reports on a re-inspect after a create conflict.
    exists_after_conflict: bool | None = None
    #: When True, a successful create flips ``exists`` to True (real behaviour).
    create_materialises: bool = True
    inspect_calls: list[str] = field(default_factory=list)
    create_calls: list[str] = field(default_factory=list)
    create_internal_calls: list[bool] = field(default_factory=list)
    closed: bool = False

    async def network_inspect(self, name: str) -> dict[str, Any] | None:
        self.inspect_calls.append(name)
        if self.inspect_error is not None:
            raise self.inspect_error
        if self.inspect_error_after_create is not None and self.create_calls:
            raise self.inspect_error_after_create
        exists = self.exists_after_conflict if self.exists_after_conflict is not None and self.create_calls else self.exists
        if not exists:
            return None
        payload: dict[str, Any] = {"Name": name, "Internal": self.internal}
        if self.gateway:
            payload["IPAM"] = {"Config": [{"Gateway": self.gateway}]}
        return payload

    async def network_exists(self, name: str) -> bool:
        return await self.network_inspect(name) is not None

    async def create_network(self, name: str, *, internal: bool = False) -> None:
        self.create_calls.append(name)
        self.create_internal_calls.append(internal)
        if self.create_error is not None:
            raise self.create_error
        if self.create_materialises:
            self.exists = True
            self.internal = internal

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# The single source of truth for the network name
# ---------------------------------------------------------------------------


def test_network_name_is_the_one_the_seeded_profile_carries() -> None:
    """The ensure and the seeded profile can never drift apart."""
    assert _NETWORK == "modulo-runner-workspace"
    assert TEMPLATE_CONFIG_JSON["workspace_network"] == _NETWORK
    assert build_bundled_runner_profile_values()["config_json"]["workspace_network"] == _NETWORK


# ---------------------------------------------------------------------------
# ensure: create when absent, no-op when present
# ---------------------------------------------------------------------------


async def test_ensure_creates_the_network_when_absent() -> None:
    engine = _FakeNetworkEngine(exists=False)

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "created"
    assert report.network == _NETWORK
    assert report.available is True
    assert engine.create_calls == [_NETWORK]
    assert f"created network '{_NETWORK}'" in report.detail


async def test_ensure_is_a_noop_when_the_network_already_exists() -> None:
    """The compose-install / every-later-boot shape: present, nothing created."""
    engine = _FakeNetworkEngine(exists=True)

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "present"
    assert report.available is True
    assert not engine.create_calls
    assert engine.inspect_calls == [_NETWORK]


async def test_ensure_does_not_close_an_injected_boundary() -> None:
    """The caller owns an injected engine; the ensure must not close it."""
    engine = _FakeNetworkEngine(exists=True)

    await ensure_workspace_network(boundary=engine)

    assert engine.closed is False


# ---------------------------------------------------------------------------
# ensure: failures are reported, never silently swallowed or misclassified
# ---------------------------------------------------------------------------


async def test_inspect_failure_is_unreachable_and_never_triggers_a_create() -> None:
    """A 403 (the filtered socket proxy denies /networks/*) is NOT 'absent'.

    Treating "cannot tell" as missing would drive a create the same endpoint
    also refuses — and on a compose install the network exists anyway.
    """
    engine = _FakeNetworkEngine(inspect_error=aiodocker.exceptions.DockerError(403, "Forbidden"))

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "unreachable"
    assert report.available is False
    assert not engine.create_calls
    assert "403" in report.detail


async def test_create_rejection_is_reported_as_failed() -> None:
    engine = _FakeNetworkEngine(create_error=aiodocker.exceptions.DockerError(500, "engine exploded"))

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "failed"
    assert report.available is False
    assert "could not create network" in report.detail
    assert "500" in report.detail


async def test_create_conflict_with_the_network_now_present_is_success() -> None:
    """Lost the create race to another launcher/operator: the network exists."""
    engine = _FakeNetworkEngine(
        exists=False,
        create_error=aiodocker.exceptions.DockerError(409, "network with name already exists"),
        exists_after_conflict=True,
    )

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "present"
    assert "concurrently" in report.detail


async def test_create_conflict_without_the_network_is_still_a_failure() -> None:
    """A 409 whose re-inspect says 'still absent' must not be reported as success."""
    engine = _FakeNetworkEngine(
        exists=False,
        create_error=aiodocker.exceptions.DockerError(409, "conflict"),
        exists_after_conflict=False,
    )

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "failed"
    assert "409" in report.detail


async def test_ensure_creates_an_internal_bridge_for_the_mediated_network() -> None:
    engine = _FakeNetworkEngine(exists=False, internal=False)

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "created"
    assert engine.create_calls == ["farna-runner-mediated"]
    assert engine.create_internal_calls == [True]
    assert engine.internal is True


async def test_ensure_accepts_an_existing_internal_mediated_network() -> None:
    engine = _FakeNetworkEngine(exists=True, internal=True)

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "present"
    assert not engine.create_calls


async def test_ensure_refuses_an_existing_non_internal_mediated_network() -> None:
    engine = _FakeNetworkEngine(exists=True, internal=False)

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "misconfigured"
    assert "NOT internal" in report.detail
    assert not engine.create_calls


async def test_ensure_conflict_on_non_internal_network_is_not_success() -> None:
    engine = _FakeNetworkEngine(
        exists=False,
        internal=False,
        create_error=aiodocker.exceptions.DockerError(409, "conflict"),
        exists_after_conflict=True,
    )

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "misconfigured"
    assert "NOT internal" in report.detail


async def test_inspect_reports_non_internal_mediated_network_as_misconfigured() -> None:
    engine = _FakeNetworkEngine(exists=True, internal=False)

    report = await inspect_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "misconfigured"
    assert "NOT internal" in report.detail


async def test_inspect_reports_internal_mediated_network_present() -> None:
    engine = _FakeNetworkEngine(exists=True, internal=True)

    report = await inspect_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "present"


async def test_mediated_network_report_carries_bridge_gateway() -> None:
    engine = _FakeNetworkEngine(exists=True, internal=True, gateway="172.29.0.1")

    report = await inspect_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "present"
    assert report.gateway == "172.29.0.1"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "not-a-mapping",
        {"IPAM": "not-a-mapping"},
        {"IPAM": {"Config": "not-a-list"}},
        {"IPAM": {"Config": ["not-a-mapping", {"Gateway": 7}, {"Gateway": "   "}]}},
    ],
    ids=["none", "not-mapping", "bad-ipam", "bad-config", "bad-entries"],
)
def test_network_gateway_ignores_unusable_inspect_shapes(payload: Any) -> None:
    assert workspace_network_module._network_gateway(payload) == ""


async def test_created_mediated_network_reports_gateway_from_reinspect() -> None:
    engine = _FakeNetworkEngine(exists=False, internal=False, gateway="172.29.0.1")

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "created"
    assert report.gateway == "172.29.0.1"


async def test_created_mediated_network_tolerates_a_failed_reinspect() -> None:
    engine = _FakeNetworkEngine(
        exists=False,
        internal=False,
        inspect_error_after_create=RuntimeError("inspect failed after create"),
    )

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "created"
    assert report.gateway == ""


async def test_create_conflict_tolerates_a_failed_reinspect() -> None:
    engine = _FakeNetworkEngine(
        exists=False,
        create_error=aiodocker.exceptions.DockerError(409, "conflict"),
        inspect_error_after_create=RuntimeError("inspect failed after conflict"),
    )

    report = await ensure_workspace_network("farna-runner-mediated", boundary=engine, internal=True)

    assert report.state == "failed"
    assert "409" in report.detail


def test_mediated_network_boot_helper_creates_internal_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.delenv("FARNA_CONTROL_EGRESS_MEDIATED_NETWORK", raising=False)
    engine = _FakeNetworkEngine(exists=False, internal=False)

    report = workspace_network_module.ensure_mediated_network_at_boot(boundary=engine)

    assert report.state == "created"
    assert engine.create_calls == ["farna-runner-mediated"]
    assert engine.create_internal_calls == [True]


def test_mediated_network_helpers_surface_a_misconfigured_mediation_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "sometimes")
    engine = _FakeNetworkEngine(exists=False)

    inspected = workspace_network_module.inspect_mediated_network(boundary=engine)
    ensured = workspace_network_module.ensure_mediated_network_at_boot(boundary=engine)

    assert inspected.state == "misconfigured"
    assert ensured.state == "misconfigured"
    assert "FARNA_CONTROL_EGRESS_MEDIATION" in inspected.detail
    assert not engine.inspect_calls


async def test_internal_check_refuses_a_boundary_that_cannot_report_the_plausible_shape() -> None:
    class _ExistsOnlyEngine:
        async def network_exists(self, _name: str) -> bool:
            return True

        async def create_network(self, _name: str, *, internal: bool = False) -> None:
            pass

    report = await inspect_workspace_network("farna-runner-mediated", boundary=_ExistsOnlyEngine(), internal=True)

    assert report.state == "unreachable"
    assert "cannot verify whether a network is internal" in report.detail


async def test_cancellation_is_never_swallowed() -> None:
    engine = _FakeNetworkEngine(exists=False, create_error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await ensure_workspace_network(boundary=engine)


# ---------------------------------------------------------------------------
# inspect (the doctor's read-only probe)
# ---------------------------------------------------------------------------


async def test_inspect_reports_missing_without_creating_anything() -> None:
    engine = _FakeNetworkEngine(exists=False)

    report = await inspect_workspace_network(boundary=engine)

    assert report.state == "missing"
    assert report.available is False
    assert "MISSING" in report.detail
    assert not engine.create_calls


async def test_inspect_reports_present() -> None:
    engine = _FakeNetworkEngine(exists=True)

    report = await inspect_workspace_network(boundary=engine)

    assert report.state == "present"
    assert report.available is True


async def test_inspect_reports_unreachable_on_an_engine_error() -> None:
    engine = _FakeNetworkEngine(inspect_error=ConnectionRefusedError("connection refused"))

    report = await inspect_workspace_network(boundary=engine)

    assert report.state == "unreachable"
    assert "ConnectionRefusedError" in report.detail


# ---------------------------------------------------------------------------
# No engine configured at all: nothing to do, and nothing attempted
# ---------------------------------------------------------------------------


async def test_ensure_is_not_applicable_without_a_docker_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_reconciler, "docker_endpoint_skip_reason", lambda: "no Docker endpoint configured")
    engine = _FakeNetworkEngine(exists=False)

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "not_applicable"
    assert "no Docker endpoint configured" in report.detail
    # The injected engine was never consulted — there is no engine.
    assert not engine.inspect_calls


async def test_inspect_is_not_applicable_without_a_docker_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_reconciler, "docker_endpoint_skip_reason", lambda: "no Docker endpoint configured")

    report = await inspect_workspace_network(boundary=_FakeNetworkEngine(exists=True))

    assert report.state == "not_applicable"


# ---------------------------------------------------------------------------
# The synchronous boot wrapper never raises
# ---------------------------------------------------------------------------


def test_boot_wrapper_reports_a_failed_ensure_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _exploding(_network: str, *, boundary: Any = None) -> WorkspaceNetworkReport:
        raise RuntimeError("docker client blew up")

    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _exploding)

    report = ensure_workspace_network_at_boot()

    assert report.state == "failed"
    assert "RuntimeError" in report.detail


def test_boot_wrapper_logs_created_and_present(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _reporting("created"))
    with caplog.at_level(logging.INFO, logger="farna.core.bundled_runner.workspace_network"):
        assert ensure_workspace_network_at_boot().state == "created"
    assert any("runner.workspace_network.created" in record.message for record in caplog.records)

    caplog.clear()
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _reporting("present"))
    with caplog.at_level(logging.DEBUG, logger="farna.core.bundled_runner.workspace_network"):
        assert ensure_workspace_network_at_boot().state == "present"
    assert any("runner.workspace_network.present" in record.message for record in caplog.records)


def test_boot_wrapper_logs_unreachable_as_a_warning(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _reporting("unreachable"))
    with caplog.at_level(logging.WARNING, logger="farna.core.bundled_runner.workspace_network"):
        report = ensure_workspace_network_at_boot()
    assert report.state == "unreachable"
    assert any(record.levelno == logging.WARNING and "runner.workspace_network.unreachable" in record.message for record in caplog.records)


def test_boot_wrapper_logs_failed_as_an_error(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _reporting("failed"))
    with caplog.at_level(logging.ERROR, logger="farna.core.bundled_runner.workspace_network"):
        report = ensure_workspace_network_at_boot()
    assert report.state == "failed"
    assert any(record.levelno == logging.ERROR and "runner.workspace_network.failed" in record.message for record in caplog.records)


def test_boot_wrapper_logs_not_applicable_as_info(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _reporting("not_applicable"))
    with caplog.at_level(logging.INFO, logger="farna.core.bundled_runner.workspace_network"):
        report = ensure_workspace_network_at_boot()
    assert report.state == "not_applicable"
    assert any("runner.workspace_network.not_applicable" in record.message for record in caplog.records)


def _reporting(state: Any) -> Any:
    """An ensure stand-in that returns a fixed-state report."""

    async def _ensure(network: str, *, boundary: Any = None) -> WorkspaceNetworkReport:
        return WorkspaceNetworkReport(network=network, state=state, detail="stub detail")

    return _ensure


# ---------------------------------------------------------------------------
# The real aiodocker boundary: typed calls, 404 means absent
# ---------------------------------------------------------------------------


class _FakeNetwork:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self._payload = payload or {}

    async def show(self) -> dict[str, Any]:
        return self._payload


class _FakeNetworks:
    def __init__(self, *, get_error: BaseException | None = None, inspect_payload: dict[str, Any] | None = None) -> None:
        self._get_error = get_error
        self._inspect_payload = inspect_payload if inspect_payload is not None else {"Name": _NETWORK, "Internal": True}
        self.created: list[dict[str, Any]] = []

    async def get(self, _name: str) -> Any:
        if self._get_error is not None:
            raise self._get_error
        return _FakeNetwork(self._inspect_payload)

    async def create(self, config: dict[str, Any]) -> Any:
        self.created.append(config)
        return object()


class _FakeAiodockerClient:
    def __init__(self, networks: _FakeNetworks) -> None:
        self.networks = networks
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _boundary_with(networks: _FakeNetworks) -> tuple[_EngineNetworkBoundary, _FakeAiodockerClient]:
    boundary = _EngineNetworkBoundary(None)
    client = _FakeAiodockerClient(networks)
    boundary._client = client  # inject; never touch a real engine
    return boundary, client


async def test_real_boundary_maps_404_to_absent() -> None:
    boundary, _client = _boundary_with(_FakeNetworks(get_error=aiodocker.exceptions.DockerError(404, "network not found")))

    assert await boundary.network_exists(_NETWORK) is False


async def test_real_boundary_reports_present_when_get_succeeds() -> None:
    boundary, _client = _boundary_with(_FakeNetworks())

    assert await boundary.network_exists(_NETWORK) is True


async def test_real_boundary_does_not_treat_a_forbidden_inspect_as_absent() -> None:
    boundary, _client = _boundary_with(_FakeNetworks(get_error=aiodocker.exceptions.DockerError(403, "Forbidden")))

    with pytest.raises(aiodocker.exceptions.DockerError):
        await boundary.network_exists(_NETWORK)


async def test_real_boundary_creates_a_bridge_network_by_name() -> None:
    networks = _FakeNetworks()
    boundary, _client = _boundary_with(networks)

    await boundary.create_network(_NETWORK)

    assert networks.created == [{"Name": _NETWORK, "Driver": "bridge", "CheckDuplicate": True}]


async def test_real_boundary_creates_an_internal_bridge_network() -> None:
    networks = _FakeNetworks()
    boundary, _client = _boundary_with(networks)

    await boundary.create_network(_NETWORK, internal=True)

    assert networks.created == [{"Name": _NETWORK, "Driver": "bridge", "CheckDuplicate": True, "Internal": True}]


async def test_real_boundary_network_inspect_returns_none_on_404_and_mapping_on_success() -> None:
    missing, _client = _boundary_with(_FakeNetworks(get_error=aiodocker.exceptions.DockerError(404, "missing")))
    present, _client2 = _boundary_with(_FakeNetworks())

    assert await missing.network_inspect(_NETWORK) is None
    inspected = await present.network_inspect(_NETWORK)
    assert inspected == {"Name": _NETWORK, "Internal": True}


async def test_real_boundary_tolerates_an_inspect_object_without_show() -> None:
    class _NetworksWithoutShow:
        async def get(self, _name: str) -> Any:
            return object()

    class _Client:
        networks = _NetworksWithoutShow()

    boundary = _EngineNetworkBoundary(None)
    boundary._client = _Client()

    assert await boundary.network_inspect(_NETWORK) == {}


async def test_real_boundary_accepts_a_mapping_inspect_payload() -> None:
    payload = {"Name": _NETWORK, "Internal": True}

    class _NetworksWithMapping:
        async def get(self, _name: str) -> Any:
            return payload

    class _Client:
        networks = _NetworksWithMapping()

    boundary = _EngineNetworkBoundary(None)
    boundary._client = _Client()

    assert await boundary.network_inspect(_NETWORK) == payload


async def test_real_boundary_ignores_a_non_mapping_show_payload() -> None:
    class _NetworkWithBadShow:
        async def show(self) -> Any:
            return ["not-a-mapping"]

    class _NetworksWithBadShow:
        async def get(self, _name: str) -> Any:
            return _NetworkWithBadShow()

    class _Client:
        networks = _NetworksWithBadShow()

    boundary = _EngineNetworkBoundary(None)
    boundary._client = _Client()

    assert await boundary.network_inspect(_NETWORK) == {}


def test_mediated_network_inspect_without_config_error_drives_inspect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    engine = _FakeNetworkEngine(exists=True, internal=True, gateway="172.29.0.1")

    report = workspace_network_module.inspect_mediated_network(boundary=engine)

    assert report.state == "present"
    assert report.gateway == "172.29.0.1"


async def test_real_boundary_close_releases_the_client() -> None:
    boundary, client = _boundary_with(_FakeNetworks())

    await boundary.close()

    assert client.closed is True
    assert boundary._client is None


# ---------------------------------------------------------------------------
# Boundary ownership + re-inspect edges
# ---------------------------------------------------------------------------


class _NoCloseEngine:
    """A boundary with no ``close`` method (an injected double's shape)."""

    def __init__(self) -> None:
        self.created: list[str] = []

    async def network_exists(self, _name: str) -> bool:
        return False

    async def create_network(self, name: str) -> None:
        self.created.append(name)


class _RaisingCloseEngine(_NoCloseEngine):
    """A boundary whose ``close`` fails: the result must not be masked."""

    async def close(self) -> None:
        raise RuntimeError("close failed")


async def test_owned_boundary_without_a_close_is_fine() -> None:
    engine = _NoCloseEngine()

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "created"
    assert engine.created == [_NETWORK]


async def test_a_failing_close_does_not_mask_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _RaisingCloseEngine()
    monkeypatch.setattr(workspace_network_module, "_EngineNetworkBoundary", lambda _host: engine)

    report = await ensure_workspace_network()

    assert report.state == "created"


async def test_conflict_whose_reinspect_fails_is_not_success() -> None:
    """A 409 plus a re-inspect that raises must not be reported as present."""

    class _ConflictThenBroken(_FakeNetworkEngine):
        async def network_exists(self, name: str) -> bool:
            self.inspect_calls.append(name)
            if self.create_calls:
                raise ConnectionResetError("engine died mid-create")
            return self.exists

    engine = _ConflictThenBroken(
        exists=False,
        create_error=aiodocker.exceptions.DockerError(409, "conflict"),
    )

    report = await ensure_workspace_network(boundary=engine)

    assert report.state == "failed"


def test_sync_wrapper_propagates_cancellation() -> None:
    """A cancelled caller is never turned into a fabricated report."""

    async def _cancel(_network: str, *, boundary: Any = None) -> WorkspaceNetworkReport:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        workspace_network_module.run_workspace_network(_cancel)


def test_engine_client_construction_failure_is_unreachable_not_a_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """No client at all (no resolvable endpoint) must not be read as 'absent'."""

    def _explode(_host: str | None) -> Any:
        raise RuntimeError("Missing valid docker_host")

    monkeypatch.setattr(workspace_network_module, "_EngineNetworkBoundary", _explode)

    report = ensure_workspace_network_at_boot()

    assert report.state == "unreachable"
    assert "Missing valid docker_host" in report.detail


async def test_owned_boundary_without_a_close_is_skipped_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    """An owned engine double with no ``close`` is not an error (nothing to close)."""
    engine = _NoCloseEngine()
    monkeypatch.setattr(workspace_network_module, "_EngineNetworkBoundary", lambda _host: engine)

    report = await ensure_workspace_network()

    assert report.state == "created"


async def test_inspect_construction_failure_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """No client at all is 'cannot tell', never 'missing'."""

    def _explode(_host: str | None) -> Any:
        raise RuntimeError("Missing valid docker_host")

    monkeypatch.setattr(workspace_network_module, "_EngineNetworkBoundary", _explode)

    report = await inspect_workspace_network()

    assert report.state == "unreachable"
    assert "Missing valid docker_host" in report.detail


async def test_real_boundary_close_without_a_client_is_a_noop() -> None:
    """Closing a boundary that never built a client must not raise."""
    boundary = _EngineNetworkBoundary(None)

    await boundary.close()

    assert boundary._client is None
