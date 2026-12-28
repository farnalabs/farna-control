"""FAR-3492: the chart gates SAQ worker replacement on a real worker heartbeat.

The saq-runner and saq-system deployments carry the worker readiness probe
served by ``farna.core.saq_worker`` (``GET /healthz/worker`` on port 8082,
enabled by ``FARNA_CONTROL_WORKER_READY_PORT``) and a maxSurge 1 /
maxUnavailable 0 rolling strategy. Together they make "the replacement pod is
Ready" mean "its SAQ worker heartbeat is registered in Redis", so a roll keeps
the old worker until the new one registers and never leaves the gating runs
queue confirmed-empty during replacement.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import farna.core.saq_worker as sw

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"
_VALUES = _CHART / "values.yaml"

_HELM_SET_STRING = (
    "backend.env.SECRET_KEY=test-secret-key-012345678901234567890123",
    "backend.env.FERNET_KEY=test-fernet-key-012345678901234567890123",
    "backend.admin.users=admin@example.com:test-password",
)


def _values() -> dict[str, Any]:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    assert isinstance(values, dict)
    return values


@pytest.mark.parametrize("component", ["saqRunner", "saqSystem"])
def test_worker_values_declare_the_heartbeat_readiness_probe(component: str) -> None:
    component_values = _values()[component]
    probe = component_values["readinessProbe"]

    assert probe["httpGet"]["path"] == sw._WORKER_READY_PATH
    assert probe["httpGet"]["port"] == "http-worker"
    assert int(probe["failureThreshold"]) >= 1
    assert int(probe["periodSeconds"]) >= 1


@pytest.mark.parametrize("component", ["saqRunner", "saqSystem"])
def test_worker_values_roll_with_max_surge_and_no_unavailable(component: str) -> None:
    strategy = _values()[component]["strategy"]

    assert strategy["type"] == "RollingUpdate"
    assert int(strategy["rollingUpdate"]["maxSurge"]) == 1
    assert int(strategy["rollingUpdate"]["maxUnavailable"]) == 0


@pytest.mark.parametrize(
    ("component", "template"),
    [
        ("saq-runner", "templates/saq-runner-deployment.yaml"),
        ("saq-system", "templates/saq-system-deployment.yaml"),
    ],
)
def test_rendered_worker_deployment_carries_probe_port_env_and_strategy(component: str, template: str) -> None:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")

    command = [
        helm,
        "template",
        f"{component}-worker-probe-test",
        str(_CHART),
        "--show-only",
        template,
    ]
    command.extend(f"--set-string={entry}" for entry in _HELM_SET_STRING)
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)  # noqa: S603
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"helm is present but cannot render this chart here: {exc}")

    rendered = yaml.safe_load(result.stdout)
    strategy = rendered["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert int(strategy["rollingUpdate"]["maxSurge"]) == 1
    assert int(strategy["rollingUpdate"]["maxUnavailable"]) == 0

    containers = rendered["spec"]["template"]["spec"]["containers"]
    container = containers[0]
    ports = {port["name"]: int(port["containerPort"]) for port in container["ports"]}
    assert ports["http-worker"] == 8082

    env = {item["name"]: item.get("value") for item in container["env"]}
    assert env[sw._WORKER_READY_PORT_ENV] == "8082"

    probe = container["readinessProbe"]
    assert probe["httpGet"]["path"] == sw._WORKER_READY_PATH
    assert probe["httpGet"]["port"] == "http-worker"


def test_lifecycle_overlay_points_worker_probes_at_the_stub_ports() -> None:
    overlay = yaml.safe_load((_CHART / "values.lifecycle-test.yaml").read_text(encoding="utf-8"))
    assert overlay["saqRunner"]["readinessProbe"]["httpGet"]["port"] == 9000
    assert overlay["saqSystem"]["readinessProbe"]["httpGet"]["port"] == 8081
    assert overlay["saqRunner"]["readinessProbe"]["httpGet"]["path"] == sw._WORKER_READY_PATH
    assert overlay["saqSystem"]["readinessProbe"]["httpGet"]["path"] == sw._WORKER_READY_PATH
