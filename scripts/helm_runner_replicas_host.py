#!/usr/bin/env python3

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from typing import Any, Protocol

from helm_runner_replicas_common import APP_NAMESPACE, MACHINE_ID, HarnessError
from helm_runner_replicas_driver import (
    ENGINE_PROBE_EVIDENCE_PREFIX,
    FOREIGN_MACHINE_ID,
    ORPHAN_AGE_SECONDS,
    ORPHAN_EVIDENCE_PREFIX,
    PEER_ORPHAN_EVIDENCE_PREFIX,
    validate_orphan_evidence,
    validate_peer_orphan_evidence,
)

DIND_ENGINE_NAME = "docker-engine"
ORPHAN_OBSERVE_DEADLINE_SECONDS = 420.0


class KubeHost(Protocol):
    def kube(
        self,
        name: str,
        *args: str,
        timeout: int | None = None,
        input_bytes: bytes | None = None,
        expected: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[bytes]: ...

    def kube_text(
        self,
        name: str,
        *args: str,
        timeout: int | None = None,
        input_bytes: bytes | None = None,
        expected: tuple[int, ...] = (0,),
    ) -> str: ...

    def run_in_pod(
        self,
        name: str,
        pod: str,
        container: str,
        args: list[str],
        *,
        namespace: str,
        timeout: int,
        expected: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[bytes]: ...

    def redact(self, text: str) -> str: ...


def evidence_from_stdout(proc: subprocess.CompletedProcess[bytes], prefix: str, label: str) -> dict[str, Any]:
    stdout = proc.stdout.decode("utf-8", errors="replace")
    for line in reversed(stdout.splitlines()):
        if line.startswith(prefix):
            payload = json.loads(line[len(prefix) :])
            if not isinstance(payload, dict):
                raise HarnessError(f"{label} produced a non-object evidence payload")
            if payload.get("error"):
                raise HarnessError(f"{label} failed: {payload['error']}")
            return payload
    raise HarnessError(f"{label} produced no evidence line\nstdout:\n{stdout[-4000:]}\nstderr:\n{proc.stderr.decode('utf-8', errors='replace')[-4000:]}")


def pods_by_label(host: KubeHost, namespace: str, selector: str, step: str) -> list[dict[str, Any]]:
    raw = host.kube_text(step, "-n", namespace, "get", "pods", "-l", selector, "-o", "json", timeout=60)
    payload = json.loads(raw)
    items = payload.get("items")
    if not isinstance(items, list):
        raise HarnessError(f"pods query {selector!r} returned no items list")
    return items


def pod_summary(item: dict[str, Any], component: str, namespace: str) -> dict[str, Any]:
    metadata = item.get("metadata") or {}
    labels = metadata.get("labels") or {}
    status = item.get("status") or {}
    spec = item.get("spec") or {}
    conditions = {condition.get("type"): condition.get("status") for condition in (status.get("conditions") or [])}
    name = str(metadata.get("name") or "")
    if status.get("phase") != "Running":
        raise HarnessError(f"{component} pod {name} is not Running: {status.get('phase')!r}")
    if conditions.get("Ready") != "True":
        raise HarnessError(f"{component} pod {name} is not Ready: {conditions}")
    node = str(spec.get("nodeName") or "")
    if not node:
        raise HarnessError(f"{component} pod {name} has no nodeName")
    containers = spec.get("containers") or []
    container = next((entry for entry in containers if entry.get("name") == component), containers[0] if containers else {})
    env = {str(entry.get("name")): str(entry.get("value", "")) for entry in (container.get("env") or []) if "name" in entry}
    return {
        "name": name,
        "component": component,
        "release": str(labels.get("app.kubernetes.io/instance") or ""),
        "namespace": namespace,
        "node": node,
        "docker_host": env.get("FARNA_CONTROL_DOCKER_HOST", ""),
        "machine_id": env.get("FARNA_CONTROL_RUNNER_MACHINE_ID", ""),
    }


def deployment_items(host: KubeHost, namespace: str, release: str, step: str) -> list[dict[str, Any]]:
    raw = host.kube_text(
        step,
        "-n",
        namespace,
        "get",
        "deployments",
        "-l",
        f"app.kubernetes.io/instance={release}",
        "-o",
        "json",
        timeout=60,
    )
    return list(json.loads(raw).get("items", []))


def deployment_names(items: list[dict[str, Any]]) -> list[str]:
    return sorted(str((item.get("metadata") or {}).get("name") or "") for item in items)


def deployment_components(items: list[dict[str, Any]]) -> list[str]:
    return sorted(str(((item.get("metadata") or {}).get("labels") or {}).get("app.kubernetes.io/component") or "") for item in items)


def dind_pod(host: KubeHost, dind_namespace: str, suffix: str) -> str:
    raw = host.kube_text(
        f"dind-pod-{suffix}",
        "-n",
        dind_namespace,
        "get",
        "pod",
        "-l",
        f"app={DIND_ENGINE_NAME}",
        "-o",
        "jsonpath={.items[0].metadata.name}",
        timeout=60,
    ).strip()
    if not raw:
        raise HarnessError(f"could not resolve the {DIND_ENGINE_NAME} pod in {dind_namespace}")
    return raw


def engine_id(host: KubeHost, dind_namespace: str, dind_pod_name: str) -> str:
    raw = host.kube_text(
        "engine-id",
        "-n",
        dind_namespace,
        "exec",
        dind_pod_name,
        "-c",
        "dind",
        "--",
        "docker",
        "info",
        "--format",
        "{{.ID}}",
        timeout=60,
    ).strip()
    if not raw:
        raise HarnessError(f"docker info returned no engine ID for pod {dind_pod_name}")
    return raw


def engine_probe(
    host: KubeHost,
    pod: str,
    *,
    namespace: str,
    expected_host: str,
    expected_engine_id: str,
    suffix: str,
) -> dict[str, Any]:
    proc = host.run_in_pod(f"engine-probe-{suffix}", pod, "saq-runner", ["engine-probe", "{}"], timeout=120, namespace=namespace)
    evidence = evidence_from_stdout(proc, ENGINE_PROBE_EVIDENCE_PREFIX, f"engine probe {suffix}")
    if evidence.get("docker_host") != expected_host:
        raise HarnessError(f"engine probe {suffix} reported docker_host {evidence.get('docker_host')!r}, expected {expected_host!r}")
    if evidence.get("engine_id") != expected_engine_id:
        raise HarnessError(f"engine probe {suffix} reported engine_id {evidence.get('engine_id')!r}, expected {expected_engine_id!r}")
    return evidence


def inject_orphan(host: KubeHost, runner_pod: str, *, namespace: str, suffix: str) -> dict[str, Any]:
    payload = {
        "orphan_run_id": str(uuid.uuid4()),
        "foreign_run_id": str(uuid.uuid4()),
        "foreign_machine_id": FOREIGN_MACHINE_ID,
        "created_at_epoch": int(time.time()) - ORPHAN_AGE_SECONDS,
    }
    proc = host.run_in_pod(f"inject-orphan-{suffix}", runner_pod, "saq-runner", ["orphan-inject", json.dumps(payload)], timeout=180, namespace=namespace)
    return evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, f"{suffix} orphan injection")


def observe_orphan(host: KubeHost, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "orphan_container_id": injected["orphan_container_id"],
        "foreign_container_id": injected["foreign_container_id"],
        "orphan_run_id": injected["orphan_run_id"],
        "foreign_run_id": injected["foreign_run_id"],
        "not_before_epoch": float(injected["injected_at_epoch"]),
        "deadline_seconds": ORPHAN_OBSERVE_DEADLINE_SECONDS,
    }
    proc = host.run_in_pod(
        "observe-orphan-recovery",
        backend_pod,
        "backend",
        ["orphan-observe", json.dumps(payload)],
        namespace=APP_NAMESPACE,
        timeout=int(ORPHAN_OBSERVE_DEADLINE_SECONDS) + 60,
        expected=(0, 1),
    )
    observed = evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, "orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_orphan_evidence(evidence)
    return evidence


def observe_peer_orphans(host: KubeHost, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "peer_orphan_container_id": injected["orphan_container_id"],
        "peer_foreign_container_id": injected["foreign_container_id"],
        "peer_orphan_run_id": injected["orphan_run_id"],
        "peer_foreign_run_id": injected["foreign_run_id"],
    }
    proc = host.run_in_pod(
        "observe-peer-orphans",
        backend_pod,
        "backend",
        ["peer-observe", json.dumps(payload)],
        namespace=APP_NAMESPACE,
        timeout=180,
        expected=(0, 1),
    )
    observed = evidence_from_stdout(proc, PEER_ORPHAN_EVIDENCE_PREFIX, "peer orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_peer_orphan_evidence(evidence)
    return evidence


def cleanup_engine_containers(host: KubeHost, namespace: str, pod: str, container_ids: Sequence[str]) -> str | None:
    ids = [container_id for container_id in container_ids if container_id]
    if not ids or not pod:
        return None
    try:
        host.kube(
            "cleanup-engine-containers",
            "-n",
            namespace,
            "exec",
            pod,
            "-c",
            "dind",
            "--",
            "docker",
            "rm",
            "-f",
            *ids,
            timeout=60,
            expected=(0, 1),
        )
    except Exception as exc:
        message = host.redact(f"cleanup engine containers on {namespace}/{pod} failed: {type(exc).__name__}: {exc}")
        print(f"warning: {message}", file=sys.stderr)
        return message
    return None
