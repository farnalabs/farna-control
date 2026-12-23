from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"
_VALUES = _CHART / "values.yaml"
_REQUIRED = (
    "backend.env.SECRET_KEY=test-secret-key-012345678901234567890123",
    "backend.env.FERNET_KEY=test-fernet-key-012345678901234567890123",
    "backend.admin.users=admin@example.com:test-password",
)


def _values() -> dict[str, Any]:
    data = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_chart_default_keeps_one_saq_runner_replica() -> None:
    values = _values()
    runner = values["saqRunner"]
    assert runner["replicaCount"] == 1
    assert not runner["env"]
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in values["backend"]["env"]
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in values["saqSystem"]["env"]


def test_runner_template_renders_the_saq_runner_replica_count_value() -> None:
    template = (_CHART / "templates" / "saq-runner-deployment.yaml").read_text(encoding="utf-8")
    assert "replicas: {{ .Values.saqRunner.replicaCount }}" in template


def _render(*extra: str) -> list[dict[str, Any]]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")
    command = [helm, "template", "runner-replica-test", str(_CHART)]
    command.extend(f"--set-string={entry}" for entry in _REQUIRED)
    command.extend(extra)
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)  # noqa: S603 - fixed helm command list, no shell
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


def _runner_deployment(docs: list[dict[str, Any]]) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = (doc.get("metadata") or {}).get("labels") or {}
        if labels.get("app.kubernetes.io/component") == "saq-runner":
            return doc
    raise AssertionError("rendered chart has no saq-runner Deployment")


def _runner_env(deployment: dict[str, Any]) -> dict[str, str]:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return {entry["name"]: str(entry.get("value", "")) for entry in containers[0]["env"]}


def test_default_render_keeps_one_saq_runner_replica() -> None:
    deployment = _runner_deployment(_render())
    assert deployment["spec"]["replicas"] == 1


def test_render_propagates_two_replicas_and_supported_runner_environment() -> None:
    docs = _render(
        "--set",
        "saqRunner.replicaCount=2",
        "--set",
        "saqRunner.env.FARNA_CONTROL_DOCKER_HOST=tcp://docker-engine.dind.svc.cluster.local:2375",
        "--set",
        "saqRunner.env.FARNA_CONTROL_RUNNER_MACHINE_ID=helm-replica-proof",
    )
    deployment = _runner_deployment(docs)
    env = _runner_env(deployment)
    assert deployment["spec"]["replicas"] == 2
    assert env["FARNA_CONTROL_DOCKER_HOST"] == "tcp://docker-engine.dind.svc.cluster.local:2375"
    assert env["FARNA_CONTROL_RUNNER_MACHINE_ID"] == "helm-replica-proof"
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in env


def test_render_propagates_supported_runner_affinity_and_reconciler_flag() -> None:
    affinity = json.dumps(
        {
            "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "topologyKey": "kubernetes.io/hostname",
                        "labelSelector": {
                            "matchExpressions": [
                                {
                                    "key": "app.kubernetes.io/component",
                                    "operator": "In",
                                    "values": ["saq-runner"],
                                }
                            ]
                        },
                    }
                ]
            }
        }
    )
    docs = _render(
        "--set",
        "saqRunner.replicaCount=2",
        "--set-json",
        f"saqRunner.affinity={affinity}",
        "--set",
        "saqRunner.env.RUNNER_RECONCILER_DESTROY_ENABLED=true",
        "--set",
        "saqRunner.env.FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375",
    )
    deployment = _runner_deployment(docs)
    spec = deployment["spec"]["template"]["spec"]
    anti_affinity = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert anti_affinity[0]["topologyKey"] == "kubernetes.io/hostname"
    assert anti_affinity[0]["labelSelector"]["matchExpressions"][0]["values"] == ["saq-runner"]
    env = _runner_env(deployment)
    assert env["RUNNER_RECONCILER_DESTROY_ENABLED"] == "true"
    assert env["FARNA_CONTROL_DOCKER_HOST"] == "tcp://docker-socket-proxy:2375"
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in env


def test_default_render_has_no_insecure_docker_endpoint_env() -> None:
    docs = _render()
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        containers = doc["spec"]["template"]["spec"]["containers"]
        for container in containers:
            names = {entry["name"] for entry in container.get("env", [])}
            assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in names
