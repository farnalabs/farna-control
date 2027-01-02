"""Doctor check: the Bundled Runner workspace network exists (FAR-3050).

The check is the operator-facing verdict for the same fact the launcher's boot
ensure acts on. These tests pin that it is never a silent pass: a reachable
engine with no such network FAILS, an engine that cannot be inspected or is
not configured WARNs with the reason, and only an unwired probe skips.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from farna.launcher import doctor as doctor_module
from farna.launcher.doctor import (
    DoctorProbes,
    check_runner_workspace_network,
    run_doctor,
)
from farna.launcher.state import LauncherState
from tests.unit.launcher.test_launcher_shared import all_pass_probes


def _report(state: str, detail: str = "detail text", gateway: str = "") -> Any:
    from farna.core.bundled_runner.workspace_network import WorkspaceNetworkReport

    return WorkspaceNetworkReport(network="modulo-runner-workspace", state=state, detail=detail, gateway=gateway)


def _probes(**overrides: Any) -> DoctorProbes:
    return all_pass_probes(**overrides)


def test_present_network_passes(tmp_path: Path) -> None:
    probes = _probes(runner_workspace_network=lambda: _report("present", "network 'modulo-runner-workspace' present on the Docker engine"))

    result = check_runner_workspace_network(tmp_path, LauncherState(postgres_port=1, redis_port=2, api_port=3), probes)

    assert result.ok is True
    assert result.warning is False
    assert result.name == "runner-network"
    assert "present" in result.detail


def test_missing_network_fails_with_an_actionable_detail(tmp_path: Path) -> None:
    """The exact state in which every sandbox_agent run dies at container create."""
    probes = _probes(runner_workspace_network=lambda: _report("missing", "network 'modulo-runner-workspace' is MISSING on the Docker engine"))

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert result.name == "runner-network"
    assert "MISSING" in result.detail


def test_not_applicable_warns_rather_than_passing_silently(tmp_path: Path) -> None:
    probes = _probes(runner_workspace_network=lambda: _report("not_applicable", "no Docker endpoint configured"))

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert result.warning is True
    assert "no Docker engine configured" in result.detail


def test_unreachable_engine_warns_with_the_reason(tmp_path: Path) -> None:
    probes = _probes(runner_workspace_network=lambda: _report("unreachable", "could not inspect the Docker engine: DockerError"))

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert result.warning is True
    assert "could not verify" in result.detail
    assert "DockerError" in result.detail


def test_failed_create_report_fails(tmp_path: Path) -> None:
    probes = _probes(runner_workspace_network=lambda: _report("failed", "could not create network 'modulo-runner-workspace': DockerError"))

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False


def test_created_report_passes(tmp_path: Path) -> None:
    probes = _probes(runner_workspace_network=lambda: _report("created", "created network 'modulo-runner-workspace'"))

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert result.name == "runner-network"


def test_unwired_probe_reports_an_honest_skip(tmp_path: Path) -> None:
    result = check_runner_workspace_network(tmp_path, None, _probes())

    assert result.ok is True
    assert "not wired" in result.detail


def test_probe_crash_fails_with_the_exception_type_only(tmp_path: Path) -> None:
    def _explode() -> Any:
        raise RuntimeError("engine blew up with tcp://user:pass@host")

    result = check_runner_workspace_network(tmp_path, None, _probes(runner_workspace_network=_explode))

    assert result.ok is False
    assert "RuntimeError" in result.detail
    # The exception text can carry endpoint credentials; only the type is echoed.
    assert "user:pass" not in result.detail


def test_native_running_mediator_health_is_checked_on_the_mediated_gateway(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=lambda gateway: gateway == "172.29.0.1",
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert "egress mediator healthy on 172.29.0.1:3128" in result.detail


def test_native_running_unhealthy_mediator_fails_the_runner_network_check(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=lambda _gateway: False,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "not healthy on 172.29.0.1:3128" in result.detail


def test_mediator_health_probe_rejects_an_invalid_gateway() -> None:
    assert doctor_module._runner_mediator_health_probe("not-an-ip") is False


def test_mediator_health_probe_checks_service_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client

    class _Response:
        def __init__(self, payload: Any, status_code: int = 200) -> None:
            self.status = status_code
            self._body = payload

        def read(self) -> bytes:
            return self._body

    class _Connection:
        def __init__(self, payload: Any, status_code: int = 200, error: BaseException | None = None) -> None:
            self._response = _Response(payload, status_code)
            self._error = error
            self.closed = False

        def request(self, _method: str, _path: str) -> None:
            if self._error is not None:
                raise self._error

        def getresponse(self) -> _Response:
            return self._response

        def close(self) -> None:
            self.closed = True

    healthy = b'{"service": "farna-egress-mediator", "status": "ok"}'
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *_args, **_kwargs: _Connection(healthy))
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is True

    monkeypatch.setattr(http.client, "HTTPConnection", lambda *_args, **_kwargs: _Connection(b'{"service": "other", "status": "ok"}'))
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is False

    monkeypatch.setattr(http.client, "HTTPConnection", lambda *_args, **_kwargs: _Connection(b"{}", error=OSError("refused")))
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is False

    monkeypatch.setattr(http.client, "HTTPConnection", lambda *_args, **_kwargs: _Connection(b"not-json"))
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is False


def test_mediator_health_probe_uses_configured_probe_url(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client

    calls: list[tuple[str, int, str]] = []

    class _Connection:
        def __init__(self) -> None:
            self._status = 200

        def request(self, _method: str, path: str) -> None:
            calls[-1] = (*calls[-1][:2], path)

        def getresponse(self) -> Any:
            return type("_Response", (), {"status": self._status, "read": lambda self: b'{"service": "farna-egress-mediator", "status": "ok"}'})()

        def close(self) -> None:
            return None

    def _connect(host: str, port: int, timeout: float) -> _Connection:
        calls.append((host, port, ""))
        return _Connection()

    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL", "http://mediator.remote:4128/base")
    monkeypatch.setattr(http.client, "HTTPConnection", _connect)
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is True
    assert calls == [("mediator.remote", 4128, "/base/health")]

    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL", "ftp://mediator.remote")
    assert doctor_module._runner_mediator_health_probe("172.29.0.1") is False


def test_mediator_health_probe_exception_is_reported_as_unhealthy(tmp_path: Path) -> None:
    def _explode(_gateway: str) -> bool:
        raise RuntimeError("probe socket failed")

    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=_explode,
        launcher_running=lambda: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "not healthy" in result.detail


def test_native_running_without_health_probe_does_not_add_a_failing_mediator_row(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=None,
        launcher_running=lambda: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert "mediator" not in result.detail


def test_native_running_mediator_without_gateway_fails_the_runner_network_check(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present"),
        runner_mediator_health=lambda _gateway: True,
        launcher_running=lambda: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "no bridge gateway" in result.detail


def test_unmediated_mode_does_not_require_a_gateway_or_mediator_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present"),
        runner_mediator_health=lambda _gateway: False,
        launcher_running=lambda: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert "mediator" not in result.detail


def test_malformed_mediation_mode_fails_closed_to_requiring_the_mediator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import egress_mediation

    def _misconfigured() -> Any:
        raise egress_mediation.EgressMediationMisconfiguredError("malformed mode")

    monkeypatch.setattr(egress_mediation, "egress_mediation_mode", _misconfigured)
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=lambda _gateway: False,
        launcher_running=lambda: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "not healthy" in result.detail


def test_mediator_health_is_not_probed_while_the_native_launcher_is_stopped(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=lambda _gateway: False,
        launcher_running=lambda: False,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert "not healthy" not in result.detail


def test_check_is_registered_and_has_a_crash_name() -> None:
    """A crash in this check must be reported under its own row name."""
    assert check_runner_workspace_network in doctor_module._CHECKS
    assert doctor_module._CRASH_NAMES["check_runner_workspace_network"] == "runner-network"


def test_default_probes_wires_the_inspect_probe(tmp_path: Path) -> None:
    probes = doctor_module.default_probes(tmp_path, LauncherState(postgres_port=1, redis_port=2, api_port=3))

    assert probes.runner_workspace_network is not None
    assert probes.runner_mediated_network is not None
    assert probes.runner_mediator_health is not None


def test_both_networks_present_pass_the_runner_network_check(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("present", "mediated present", gateway="172.29.0.1"),
        runner_mediator_health=lambda _gateway: True,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert result.warning is False
    assert "workspace present" in result.detail
    assert "mediated present" in result.detail


def test_mediated_network_probe_wrapper_calls_the_read_only_inspector(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.bundled_runner import workspace_network as workspace_network_module

    monkeypatch.setattr(workspace_network_module, "inspect_mediated_network", lambda: _report("present", "mediated present"))

    result = doctor_module._runner_mediated_network_probe()

    assert result.state == "present"
    assert result.detail == "mediated present"


def test_missing_mediated_network_fails_even_when_workspace_network_is_present(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("missing", "mediated MISSING"),
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert result.warning is False
    assert "mediated" in result.detail
    assert "MISSING" in result.detail


def test_non_internal_mediated_network_fails(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("misconfigured", "mediated is NOT internal"),
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "NOT internal" in result.detail


def test_mediated_network_unreachable_keeps_the_warning_posture(tmp_path: Path) -> None:
    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=lambda: _report("unreachable", "engine unreachable"),
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is True
    assert result.warning is True
    assert "could not verify" in result.detail


def test_mediated_network_probe_crash_fails_without_echoing_endpoint(tmp_path: Path) -> None:
    def _explode() -> Any:
        raise RuntimeError("engine blew up with tcp://user:pass@host")

    probes = _probes(
        runner_workspace_network=lambda: _report("present", "workspace present"),
        runner_mediated_network=_explode,
    )

    result = check_runner_workspace_network(tmp_path, None, probes)

    assert result.ok is False
    assert "RuntimeError" in result.detail
    assert "user:pass" not in result.detail


def test_run_doctor_reports_a_missing_network_as_unhealthy(tmp_path: Path) -> None:
    """End to end through run_doctor: the row appears and drives the exit code."""
    _write_state_secrets(tmp_path)
    emitted: list[str] = []
    probes = _probes(runner_workspace_network=lambda: _report("missing", "network 'modulo-runner-workspace' is MISSING"))

    code = run_doctor(tmp_path, probes=probes, sink=emitted.append)

    assert code == 1
    assert any("runner-network" in line and "FAIL" in line for line in emitted)


def _write_state_secrets(tmp_path: Path) -> None:
    """A readable, initialized data dir so the doctor's exit code is about the check."""
    from farna.launcher.secrets_file import LauncherSecrets
    from farna.launcher.state import save_state

    secrets = LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))
    (tmp_path / "secrets.json").write_text(
        f'{{"postgres_password": "pg-pw", "redis_password": "redis-pw", "state_hmac_key": "{secrets.state_hmac_key_hex}"}}',
        encoding="utf-8",
    )
    save_state(LauncherState(postgres_port=15432, redis_port=16379, api_port=18000), tmp_path / "state.json", secrets.state_hmac_key)


def test_probe_maps_an_unwired_state_to_the_skip_detail(tmp_path: Path) -> None:
    """Belt-and-braces: the check never raises for a None probe."""
    probes = DoctorProbes(
        disk_free_bytes=lambda _root: 40 * 1024 * 1024 * 1024,
        assert_writable=lambda _root: None,
        listening_on=lambda _port: ["127.0.0.1"],
        probe_postgres=lambda: None,
        role_violations=list,
        probe_redis=lambda: None,
        migrations_at_head=lambda: True,
        effective_uid=lambda: 1000,
        username_of_uid=lambda _uid: "operator",
        file_owner=lambda _path: "operator",
    )

    assert probes.runner_workspace_network is None
    assert check_runner_workspace_network(tmp_path, None, probes).ok is True


@pytest.mark.parametrize("state", ["present", "missing", "misconfigured", "not_applicable", "unreachable", "failed", "created"])
def test_every_state_maps_to_a_defined_result(state: str) -> None:
    """No report state falls through to an undefined result."""
    result = doctor_module._runner_network_result(_report(state))

    assert result.name == "runner-network"
    if state in {"missing", "misconfigured", "failed"}:
        assert result.ok is False


def test_probe_runs_the_read_only_inspect_never_the_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A doctor run must never mutate the engine: the probe drives ``inspect``."""
    from farna.core.bundled_runner import workspace_network as workspace_network_module

    driven: list[str] = []

    async def _inspect(network: str = "x", *, boundary: Any = None) -> Any:
        return _report("present")

    async def _ensure(network: str = "x", *, boundary: Any = None) -> Any:
        raise AssertionError("the doctor must never create the network")

    def _fake_run(action: Any, network: str = "x", *, boundary: Any = None) -> Any:
        driven.append(action.__name__)
        return _report("present")

    monkeypatch.setattr(workspace_network_module, "inspect_workspace_network", _inspect)
    monkeypatch.setattr(workspace_network_module, "ensure_workspace_network", _ensure)
    monkeypatch.setattr(workspace_network_module, "run_workspace_network", _fake_run)

    report = doctor_module._runner_workspace_network_probe()

    assert report.state == "present"
    assert driven == ["_inspect"]


def test_probe_cancellation_propagates(tmp_path: Path) -> None:
    """A cancelled probe is re-raised, never turned into a check result."""

    def _cancel() -> Any:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        check_runner_workspace_network(tmp_path, None, _probes(runner_workspace_network=_cancel))
