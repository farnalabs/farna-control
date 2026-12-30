"""Boot-time runner network wiring (FAR-3369).

The existing boot-order test records ``entry._ensure_runner_workspace_network``
as a seam; this pins that the seam now ensures BOTH the workspace bridge and
the internal mediated job network.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from farna.core.bundled_runner.workspace_network import WorkspaceNetworkReport
from farna.core.egress_broker import derive_egress_token_key
from farna.launcher import entry as entry_module


def test_host_gateway_bind_probe_accepts_loopback_and_rejects_unusable_addresses() -> None:
    assert entry_module._host_can_bind_mediator_gateway("127.0.0.1") is True
    assert entry_module._host_can_bind_mediator_gateway("not-an-address") is False


def test_supervisor_start_and_start_monitor_are_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import supervisor as supervisor_module

    started: list[Any] = []

    class _Thread:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            started.append(self)

    class _Supervisor:
        _monitor_thread: Any = None
        _installed_bundle_pg_version: Any = None

        def tick(self) -> None:
            pass

        def monitor_loop(self) -> None:
            pass

        def _console_ctrl_event(self, _ctrl_type: int) -> bool:
            return False

        def start_monitor(self) -> None:
            supervisor_module.Supervisor.start_monitor(self)

    monkeypatch.setattr(supervisor_module, "_install_console_ctrl_handler", lambda _callback: None)
    monkeypatch.setattr(supervisor_module, "_resolve_bundled_postgres_version", lambda: "16")
    monkeypatch.setattr(supervisor_module.threading, "Thread", _Thread)
    supervisor = _Supervisor()

    supervisor_module.Supervisor.start(supervisor, start_monitor=True)
    assert len(started) == 1

    supervisor_module.Supervisor.start_monitor(supervisor)
    assert len(started) == 1


def test_boot_ensure_delegates_to_both_runner_network_ensures(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.bundled_runner.workspace_network as workspace_network_module

    calls: list[str] = []
    monkeypatch.setattr(
        workspace_network_module,
        "ensure_workspace_network_at_boot",
        lambda: calls.append("ensure"),
    )
    monkeypatch.setattr(
        workspace_network_module,
        "ensure_mediated_network_at_boot",
        lambda: calls.append("ensure-mediated"),
    )

    entry_module._ensure_runner_workspace_network()

    assert calls == ["ensure", "ensure-mediated"]


def test_native_boot_registers_host_mediator_on_the_bridge_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry_module, "_host_can_bind_mediator_gateway", lambda _gateway: True)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_URL", "")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL", "")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(
        network="farna-runner-mediated",
        state="present",
        detail="mediated present",
        gateway="172.29.0.1",
    )

    entry_module._add_egress_mediator_child(
        supervisor,
        {"FERNET_KEY": "fernet-key-value"},
        SimpleNamespace(api_port=18000),
        report,
    )

    spec = supervisor.add.call_args.args[0]
    assert spec.name == "egress-mediator"
    assert spec.argv_builder() == [entry_module.sys.executable, "-B", "-m", "farna.core.egress_mediator"]
    env = spec.env_builder({"BASE": "secret-base", "PATH": "/usr/bin", "DATABASE_ADMIN_URL": "postgres://secret"})
    assert "BASE" not in env
    assert "DATABASE_ADMIN_URL" not in env
    assert env["PATH"] == "/usr/bin"
    assert "FERNET_KEY" not in env
    assert env["FARNA_CONTROL_EGRESS_TOKEN_KEY"] == derive_egress_token_key("fernet-key-value")
    assert env["FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST"] == "172.29.0.1"
    assert env["FARNA_CONTROL_EGRESS_BROKER_URL"] == "http://host.docker.internal:18000"
    assert env["FARNA_CONTROL_EGRESS_BROKER_CONNECT_HOST"] == "127.0.0.1"
    assert entry_module.os.environ["FARNA_CONTROL_EGRESS_MEDIATOR_URL"] == "http://172.29.0.1:3128"
    assert entry_module.os.environ["FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER"] == "http://host.docker.internal:18000"


def test_native_boot_brackets_ipv6_bridge_gateway_in_mediator_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry_module, "_host_can_bind_mediator_gateway", lambda _gateway: True)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER", "")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_URL", "")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL", "")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(
        network="farna-runner-mediated",
        state="present",
        detail="mediated present",
        gateway="fd00::1",
    )

    entry_module._add_egress_mediator_child(
        supervisor,
        {"FERNET_KEY": "fernet-key-value"},
        SimpleNamespace(api_port=18000),
        report,
    )

    assert entry_module.os.environ["FARNA_CONTROL_EGRESS_MEDIATOR_URL"] == "http://[fd00::1]:3128"
    assert entry_module.os.environ["FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL"] == "http://[fd00::1]:3128"
    spec = supervisor.add.call_args.args[0]
    env = spec.env_builder({"BASE": "secret-base", "PATH": "/usr/bin"})
    assert env["FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST"] == "fd00::1"


def test_native_boot_skips_mediator_when_network_probe_has_no_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(network="farna-runner-mediated", state="unreachable", detail="engine down")

    entry_module._add_egress_mediator_child(supervisor, {}, SimpleNamespace(api_port=18000), report)

    supervisor.add.assert_not_called()


def test_native_boot_refuses_a_bridge_gateway_this_host_cannot_bind(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(entry_module, "_host_can_bind_mediator_gateway", lambda _gateway: False)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(
        network="farna-runner-mediated",
        state="present",
        detail="mediated present",
        gateway="172.17.0.1",
    )

    with caplog.at_level("ERROR", logger="farna.launcher.entry"):
        entry_module._add_egress_mediator_child(supervisor, {}, SimpleNamespace(api_port=18000), report)

    supervisor.add.assert_not_called()
    assert any("entry.egress_mediator_gateway_not_local" in record.getMessage() for record in caplog.records)


def test_native_boot_skips_mediator_when_the_probe_returned_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    supervisor = MagicMock()

    entry_module._add_egress_mediator_child(supervisor, {}, SimpleNamespace(api_port=18000), None)

    supervisor.add.assert_not_called()


def test_native_boot_skips_mediator_when_mediation_is_explicitly_unmediated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(
        network="farna-runner-mediated",
        state="present",
        detail="mediated present",
        gateway="172.29.0.1",
    )

    entry_module._add_egress_mediator_child(supervisor, {}, SimpleNamespace(api_port=18000), report)

    supervisor.add.assert_not_called()


def test_native_boot_skips_mediator_when_mediation_config_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "sometimes")
    supervisor = MagicMock()
    report = WorkspaceNetworkReport(
        network="farna-runner-mediated",
        state="present",
        detail="mediated present",
        gateway="172.29.0.1",
    )

    with caplog.at_level("ERROR", logger="farna.launcher.entry"):
        entry_module._add_egress_mediator_child(supervisor, {}, SimpleNamespace(api_port=18000), report)

    supervisor.add.assert_not_called()
    assert any("entry.egress_mediator_config_invalid" in record.getMessage() for record in caplog.records)
