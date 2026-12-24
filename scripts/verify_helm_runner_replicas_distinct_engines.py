#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from helm_runner_replicas_driver import (
    ENGINE_PROBE_EVIDENCE_PREFIX,
    EVIDENCE_PREFIX,
    FOREIGN_MACHINE_ID,
    ORPHAN_AGE_SECONDS,
    ORPHAN_EVIDENCE_PREFIX,
    PEER_ORPHAN_EVIDENCE_PREFIX,
    EvidenceError,
    validate_distinct_engines_evidence,
    validate_orphan_evidence,
    validate_peer_orphan_evidence,
)
from verify_helm_runner_replicas import (
    APP_NAMESPACE,
    CHART_DIR,
    MACHINE_ID,
    WORKSPACE_NETWORK,
    ChartImages,
    ChartSecrets,
    HarnessError,
    RunnerChartOptions,
    RunnerReplicaHarness,
    _prefixed_uuid,
    preflight_cluster_name,
    render_chart_values,
    render_dependencies_manifest,
    render_dind_manifest,
    resolve_cluster_name,
)

PRIMARY_RELEASE = "farna-control"
SECONDARY_RELEASE = "farna-control-runner-b"
SECONDARY_NAMESPACE = "farna-helm-runners-b"
DIND_NAMESPACE_A = "farna-helm-runners-dind-a"
DIND_NAMESPACE_B = "farna-helm-runners-dind-b"
ENGINE_NAME = "docker-engine"
DOCKER_HOST_PROXY = "tcp://docker-socket-proxy:2375"
PEER_ENGINE_ENDPOINT = f"tcp://docker-socket-proxy.{DIND_NAMESPACE_B}.svc.cluster.local:2375"
ORPHAN_OBSERVE_DEADLINE_SECONDS = 420.0
PEER_DOCKER_HOST_ENV = "HELM_RUNNER_PEER_DOCKER_HOST"
SECONDARY_DEPLOYMENT = f"{SECONDARY_RELEASE}-saq-runner"
PRIMARY_DEPLOYMENT_COMPONENTS = ["backend", "frontend", "saq-runner", "saq-system"]
ROLLOUT_TIMEOUT_ARG = "--timeout=240s"


def _cleanup_engine_containers(
    harness: RunnerReplicaHarness,
    dind_namespace: str,
    dind_pod: str,
    container_ids: list[str],
) -> str | None:
    ids = [container_id for container_id in container_ids if container_id]
    if not ids or not dind_pod:
        return None
    try:
        harness.kube(
            "cleanup-engine-containers",
            "-n",
            dind_namespace,
            "exec",
            dind_pod,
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
        message = harness._redact(f"cleanup engine containers on {dind_namespace}/{dind_pod} failed: {type(exc).__name__}: {exc}")
        print(f"warning: {message}", file=sys.stderr)
        return message
    return None


def _dind_pod(harness: RunnerReplicaHarness, dind_namespace: str, suffix: str) -> str:
    raw = harness.kube_text(
        f"dind-pod-{suffix}",
        "-n",
        dind_namespace,
        "get",
        "pod",
        "-l",
        f"app={ENGINE_NAME}",
        "-o",
        "jsonpath={.items[0].metadata.name}",
        timeout=60,
    ).strip()
    if not raw:
        raise HarnessError(f"could not resolve the {ENGINE_NAME} pod in {dind_namespace}")
    return raw


def _engine_id(harness: RunnerReplicaHarness, dind_namespace: str, dind_pod: str) -> str:
    raw = harness.kube_text(
        "engine-id",
        "-n",
        dind_namespace,
        "exec",
        dind_pod,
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
        raise HarnessError(f"docker info returned no engine ID for pod {dind_pod}")
    return raw


def _create_extra_namespaces(harness: RunnerReplicaHarness) -> None:
    for namespace in (SECONDARY_NAMESPACE, DIND_NAMESPACE_A, DIND_NAMESPACE_B):
        harness.kube(f"create-namespace-{namespace}", "create", "namespace", namespace, timeout=60)


def _apply_distinct_engine_dependencies(
    harness: RunnerReplicaHarness,
    temp_dir: Path,
    *,
    db_password: str,
) -> dict[str, dict[str, str]]:
    deps_manifest = temp_dir / "deps.yaml"
    engine_a_manifest = temp_dir / "engine-a.yaml"
    engine_b_manifest = temp_dir / "engine-b.yaml"
    bash_archive = temp_dir / "bash52.tar"
    deps_manifest.write_text(render_dependencies_manifest(APP_NAMESPACE, db_password=db_password), encoding="utf-8")
    engine_a_manifest.write_text(
        render_dind_manifest(DIND_NAMESPACE_A, app_namespace=APP_NAMESPACE),
        encoding="utf-8",
    )
    engine_b_manifest.write_text(
        render_dind_manifest(DIND_NAMESPACE_B, app_namespace=SECONDARY_NAMESPACE),
        encoding="utf-8",
    )
    with harness.phase("dependencies"):
        harness.command("docker-save-workspace-image", ["docker", "save", "bash:5.2", "-o", str(bash_archive)], timeout=180)
        harness.kube("apply-deps", "apply", "-f", str(deps_manifest), timeout=120)
        harness.kube("apply-engine-a", "apply", "-f", str(engine_a_manifest), timeout=120)
        harness.kube("apply-engine-b", "apply", "-f", str(engine_b_manifest), timeout=120)
        harness.kube("wait-postgres", "-n", APP_NAMESPACE, "rollout", "status", "deployment/postgres", ROLLOUT_TIMEOUT_ARG, timeout=300)
        harness.kube("wait-redis", "-n", APP_NAMESPACE, "rollout", "status", "deployment/redis", ROLLOUT_TIMEOUT_ARG, timeout=300)
        harness.kube("wait-engine-a", "-n", DIND_NAMESPACE_A, "rollout", "status", f"deployment/{ENGINE_NAME}", ROLLOUT_TIMEOUT_ARG, timeout=300)
        harness.kube("wait-engine-b", "-n", DIND_NAMESPACE_B, "rollout", "status", f"deployment/{ENGINE_NAME}", ROLLOUT_TIMEOUT_ARG, timeout=300)
        pod_a = _dind_pod(harness, DIND_NAMESPACE_A, "a")
        pod_b = _dind_pod(harness, DIND_NAMESPACE_B, "b")
        harness.load_workspace_image_into_dind(pod_a, bash_archive, namespace=DIND_NAMESPACE_A)
        harness.load_workspace_image_into_dind(pod_b, bash_archive, namespace=DIND_NAMESPACE_B)
        for suffix, namespace, pod in (("a", DIND_NAMESPACE_A, pod_a), ("b", DIND_NAMESPACE_B, pod_b)):
            harness.kube(
                f"dind-create-workspace-network-{suffix}",
                "-n",
                namespace,
                "exec",
                pod,
                "-c",
                "dind",
                "--",
                "docker",
                "network",
                "create",
                WORKSPACE_NETWORK,
                timeout=120,
            )
        id_a = _engine_id(harness, DIND_NAMESPACE_A, pod_a)
        id_b = _engine_id(harness, DIND_NAMESPACE_B, pod_b)
        if id_a == id_b:
            raise HarnessError(f"both configured Docker engines reported the same engine ID {id_a!r}")
    return {
        "a": {"namespace": DIND_NAMESPACE_A, "pod": pod_a, "engine_id": id_a},
        "b": {"namespace": DIND_NAMESPACE_B, "pod": pod_b, "engine_id": id_b},
    }


def _install_release(harness: RunnerReplicaHarness, release: str, namespace: str, values_path: Path) -> None:
    with harness.phase(f"helm-install-{release}"):
        harness.command(f"helm-lint-{release}", ["helm", "lint", str(CHART_DIR), "--values", str(values_path)], timeout=120)
        harness.helm(
            f"helm-install-{release}",
            "upgrade",
            "--install",
            release,
            str(CHART_DIR),
            "--namespace",
            namespace,
            "--values",
            str(values_path),
            "--wait",
            "--timeout",
            "15m",
            timeout=1000,
        )
        harness.kube(
            f"wait-runner-rollout-{release}",
            "-n",
            namespace,
            "rollout",
            "status",
            f"deployment/{release}-saq-runner",
            "--timeout=180s",
            timeout=240,
        )


def _pods_by_label(harness: RunnerReplicaHarness, namespace: str, selector: str, step: str) -> list[dict[str, Any]]:
    raw = harness.kube_text(step, "-n", namespace, "get", "pods", "-l", selector, "-o", "json", timeout=60)
    payload = json.loads(raw)
    items = payload.get("items")
    if not isinstance(items, list):
        raise HarnessError(f"pods query {selector!r} returned no items list")
    return items


def _pod_env(container: dict[str, Any]) -> dict[str, str]:
    return {str(entry.get("name")): str(entry.get("value", "")) for entry in (container.get("env") or []) if "name" in entry}


def _pod_summary(item: dict[str, Any], component: str, namespace: str) -> dict[str, Any]:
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
    env = _pod_env(container)
    return {
        "name": name,
        "component": component,
        "release": str(labels.get("app.kubernetes.io/instance") or ""),
        "namespace": namespace,
        "node": node,
        "docker_host": env.get("FARNA_CONTROL_DOCKER_HOST", ""),
        "machine_id": env.get("FARNA_CONTROL_RUNNER_MACHINE_ID", ""),
    }


def _metadata_label(item: dict[str, Any], label: str) -> str:
    return str((item.get("metadata") or {}).get("labels", {}).get(label) or "")


def _runner_placement_by_release(runners: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if len(runners) != 2:
        raise HarnessError(f"expected two saq-runner pods across both releases, found {runners}")
    by_release = {str(runner["release"]): runner for runner in runners}
    if set(by_release) != {PRIMARY_RELEASE, SECONDARY_RELEASE}:
        raise HarnessError(f"runner pods did not map one-to-one to the two releases: {sorted(by_release)}")
    nodes = [str(runner["node"]) for runner in runners]
    if len(set(nodes)) != 2:
        raise HarnessError(f"expected two saq-runner pods on distinct nodes, got {runners}")
    for release, runner in by_release.items():
        if runner["docker_host"] != DOCKER_HOST_PROXY:
            raise HarnessError(f"runner {release} Docker host was {runner['docker_host']!r}, expected {DOCKER_HOST_PROXY!r}")
        if runner["machine_id"] != MACHINE_ID:
            raise HarnessError(f"runner {release} machine id was {runner['machine_id']!r}, expected {MACHINE_ID!r}")
    return by_release


def _deployment_items(harness: RunnerReplicaHarness, namespace: str, release: str, step: str) -> list[dict[str, Any]]:
    raw_deployments = harness.kube_text(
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
    return list(json.loads(raw_deployments).get("items", []))


def _deployment_names(harness: RunnerReplicaHarness, namespace: str, release: str, step: str) -> list[str]:
    return sorted(str((item.get("metadata") or {}).get("name") or "") for item in _deployment_items(harness, namespace, release, step))


def _deployment_components(harness: RunnerReplicaHarness, namespace: str, release: str, step: str) -> list[str]:
    return sorted(_metadata_label(item, "app.kubernetes.io/component") for item in _deployment_items(harness, namespace, release, step))


def _placement(harness: RunnerReplicaHarness) -> dict[str, Any]:
    primary_items = _pods_by_label(harness, APP_NAMESPACE, f"app.kubernetes.io/instance={PRIMARY_RELEASE},app.kubernetes.io/component=saq-runner", "get-primary-runner-pods")
    secondary_items = _pods_by_label(harness, SECONDARY_NAMESPACE, f"app.kubernetes.io/instance={SECONDARY_RELEASE},app.kubernetes.io/component=saq-runner", "get-secondary-runner-pods")
    runners = [_pod_summary(item, "saq-runner", APP_NAMESPACE) for item in primary_items] + [_pod_summary(item, "saq-runner", SECONDARY_NAMESPACE) for item in secondary_items]
    by_release = _runner_placement_by_release(runners)
    nodes = sorted(str(runner["node"]) for runner in runners)
    system_items = _pods_by_label(harness, APP_NAMESPACE, f"app.kubernetes.io/instance={PRIMARY_RELEASE},app.kubernetes.io/component=saq-system", "get-system-pods")
    systems = [_pod_summary(item, "saq-system", APP_NAMESPACE) for item in system_items]
    if len(systems) != 1:
        raise HarnessError(f"expected exactly one primary saq-system pod, found {systems}")
    secondary_system_items = _pods_by_label(harness, SECONDARY_NAMESPACE, "app.kubernetes.io/component=saq-system", "get-secondary-system-pods")
    if secondary_system_items:
        raise HarnessError(f"expected no secondary saq-system pod, found {len(secondary_system_items)}")
    secondary_items_all = _pods_by_label(harness, SECONDARY_NAMESPACE, f"app.kubernetes.io/instance={SECONDARY_RELEASE}", "get-secondary-pods")
    secondary_components = sorted(_metadata_label(item, "app.kubernetes.io/component") for item in secondary_items_all)
    if secondary_components != ["saq-runner"]:
        raise HarnessError(f"secondary release pods were {secondary_components}, expected only saq-runner")
    secondary_deployments = _deployment_names(harness, SECONDARY_NAMESPACE, SECONDARY_RELEASE, "get-secondary-deployments")
    if secondary_deployments != [SECONDARY_DEPLOYMENT]:
        raise HarnessError(f"secondary release deployments were {secondary_deployments}, expected [{SECONDARY_DEPLOYMENT!r}]")
    primary_components = _deployment_components(harness, APP_NAMESPACE, PRIMARY_RELEASE, "get-primary-deployments")
    if primary_components != PRIMARY_DEPLOYMENT_COMPONENTS:
        raise HarnessError(f"primary release deployments were {primary_components}, expected {PRIMARY_DEPLOYMENT_COMPONENTS}")
    return {
        "runner_pods": sorted(str(runner["name"]) for runner in runners),
        "runner_pod_nodes": {
            release: {
                "pod": runner["name"],
                "namespace": runner["namespace"],
                "node": runner["node"],
                "docker_host": runner["docker_host"],
                "machine_id": runner["machine_id"],
            }
            for release, runner in sorted(by_release.items())
        },
        "runner_nodes": nodes,
        "runner_nodes_distinct": True,
        "runner_pods_by_release": {release: runner["name"] for release, runner in sorted(by_release.items())},
        "runner_namespaces_by_release": {release: runner["namespace"] for release, runner in sorted(by_release.items())},
        "runner_docker_hosts_by_release": {release: runner["docker_host"] for release, runner in sorted(by_release.items())},
        "system_pods": systems,
        "secondary_release_pods": secondary_components,
        "secondary_release_deployments": secondary_deployments,
        "primary_release_components": primary_components,
    }


def _engine_probe_in_pod(
    harness: RunnerReplicaHarness,
    pod: str,
    *,
    namespace: str,
    expected_host: str,
    expected_engine_id: str,
    suffix: str,
) -> dict[str, Any]:
    proc = harness.run_in_pod(f"engine-probe-{suffix}", pod, "saq-runner", ["engine-probe", "{}"], timeout=120, namespace=namespace)
    evidence = harness._evidence_from_stdout(proc, ENGINE_PROBE_EVIDENCE_PREFIX, f"engine probe {suffix}")
    if evidence.get("docker_host") != expected_host:
        raise HarnessError(f"engine probe {suffix} reported docker_host {evidence.get('docker_host')!r}, expected {expected_host!r}")
    if evidence.get("engine_id") != expected_engine_id:
        raise HarnessError(f"engine probe {suffix} reported engine_id {evidence.get('engine_id')!r}, expected {expected_engine_id!r}")
    return evidence


def _inject_orphan_in_runner(harness: RunnerReplicaHarness, runner_pod: str, *, namespace: str, suffix: str) -> dict[str, Any]:
    payload = {
        "orphan_run_id": str(uuid.uuid4()),
        "foreign_run_id": str(uuid.uuid4()),
        "foreign_machine_id": FOREIGN_MACHINE_ID,
        "created_at_epoch": int(time.time()) - ORPHAN_AGE_SECONDS,
    }
    proc = harness.run_in_pod(f"inject-orphan-{suffix}", runner_pod, "saq-runner", ["orphan-inject", json.dumps(payload)], timeout=180, namespace=namespace)
    return harness._evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, f"{suffix} orphan injection")


def _observe_orphan_in_backend(harness: RunnerReplicaHarness, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "orphan_container_id": injected["orphan_container_id"],
        "foreign_container_id": injected["foreign_container_id"],
        "orphan_run_id": injected["orphan_run_id"],
        "foreign_run_id": injected["foreign_run_id"],
        "not_before_epoch": float(injected["injected_at_epoch"]),
        "deadline_seconds": ORPHAN_OBSERVE_DEADLINE_SECONDS,
    }
    proc = harness.run_in_pod("observe-orphan-recovery", backend_pod, "backend", ["orphan-observe", json.dumps(payload)], timeout=int(ORPHAN_OBSERVE_DEADLINE_SECONDS) + 60, expected=(0, 1))
    observed = harness._evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, "orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_orphan_evidence(evidence)
    return evidence


def _observe_peer_orphans_in_backend(harness: RunnerReplicaHarness, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "peer_orphan_container_id": injected["orphan_container_id"],
        "peer_foreign_container_id": injected["foreign_container_id"],
        "peer_orphan_run_id": injected["orphan_run_id"],
        "peer_foreign_run_id": injected["foreign_run_id"],
    }
    proc = harness.run_in_pod("observe-peer-orphans", backend_pod, "backend", ["peer-observe", json.dumps(payload)], timeout=180, expected=(0, 1))
    observed = harness._evidence_from_stdout(proc, PEER_ORPHAN_EVIDENCE_PREFIX, "peer orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_peer_orphan_evidence(evidence)
    return evidence


def _run_orphan_suite(
    harness: RunnerReplicaHarness,
    backend_pod: str,
    runner_a_pod: str,
    runner_b_pod: str,
    dind_pods: dict[str, dict[str, str]],
    cleanup_targets: list[tuple[str, str, list[str]]],
) -> dict[str, Any]:
    peer_injected = _inject_orphan_in_runner(harness, runner_b_pod, namespace=SECONDARY_NAMESPACE, suffix="peer")
    cleanup_targets.append(
        (
            str(dind_pods["b"]["namespace"]),
            str(dind_pods["b"]["pod"]),
            [peer_injected["orphan_container_id"], peer_injected["foreign_container_id"]],
        )
    )
    injected_a = _inject_orphan_in_runner(harness, runner_a_pod, namespace=APP_NAMESPACE, suffix="engine-a")
    cleanup_targets.append(
        (
            str(dind_pods["a"]["namespace"]),
            str(dind_pods["a"]["pod"]),
            [injected_a["orphan_container_id"], injected_a["foreign_container_id"]],
        )
    )
    evidence_a = _observe_orphan_in_backend(harness, backend_pod, injected_a)
    evidence_peer = _observe_peer_orphans_in_backend(harness, backend_pod, peer_injected)
    return {"engine_a": evidence_a, "peer_engine_b": evidence_peer}


def _write_distinct_evidence(evidence_dir: Path, matrix: dict[str, Any], harness: RunnerReplicaHarness) -> None:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    if matrix.get("error"):
        matrix = {**matrix, "error": harness._redact(str(matrix["error"]))}
    (evidence_dir / "matrix.json").write_text(json.dumps(matrix, indent=2, sort_keys=True), encoding="utf-8")
    (evidence_dir / "commands.jsonl").write_text("\n".join(json.dumps(step, sort_keys=True) for step in harness.steps) + "\n", encoding="utf-8")
    lines = [
        f"cluster: {harness.cluster}",
        f"shape: {matrix.get('shape')}",
        f"mode: {matrix.get('mode')}",
        f"passed: {matrix.get('passed', False)}",
        f"elapsed_seconds: {matrix.get('elapsed_seconds')}",
        f"teardown: {matrix.get('teardown')}",
    ]
    evidence = matrix.get("evidence") or {}
    keys = (
        "cap",
        "initial_worker_ids",
        "job_worker_ids",
        "peak_live_markers",
        "peak_concurrent_workspace_containers",
        "creates_per_run",
        "engine_creates",
        "engine_runs",
        "workspace_engine_by_run",
        "remaining_workspace_containers",
        "remaining_workspace_containers_by_engine",
        "workspace_networks_by_run",
        "workspace_machine_ids",
        "engine_machine_ids",
        "engine_endpoints",
        "endpoint_mode",
        "socket_proxy_denied_status",
        "socket_proxy_denied_status_b",
    )
    lines.extend(f"{key}: {json.dumps(evidence[key], sort_keys=True)}" for key in keys if key in evidence)
    matrix_keys = (
        "primary_release",
        "secondary_release",
        "secondary_namespace",
        "cluster_nodes",
        "runner_pod_nodes",
        "runner_nodes_distinct",
        "runner_docker_hosts_by_release",
        "engine_ids",
        "runner_engine_probes",
        "system_pods",
        "secondary_release_pods",
        "secondary_release_deployments",
        "primary_release_components",
        "orphan_recovery",
    )
    lines.extend(f"{key}: {json.dumps(matrix[key], sort_keys=True, default=list)}" for key in matrix_keys if key in matrix)
    if matrix.get("error"):
        lines.append(f"error: {matrix['error']}")
    (evidence_dir / "report.txt").write_text(harness._redact("\n".join(lines)) + "\n", encoding="utf-8")


def _run_distinct_engines_phases(
    harness: RunnerReplicaHarness,
    temp_dir: Path,
    matrix: dict[str, Any],
    cleanup_targets: list[tuple[str, str, list[str]]],
) -> None:
    image_tag = f"distinct-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    db_password = _prefixed_uuid("proof-db-")
    secret_key = uuid.uuid4().hex + uuid.uuid4().hex
    fernet_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    saq_password = uuid.uuid4().hex
    admin_password = _prefixed_uuid("Proof-")
    harness._redactions.update({db_password, secret_key, fernet_key, saq_password, admin_password})
    harness.create_cluster()
    _create_extra_namespaces(harness)
    nodes = harness.cluster_node_names()
    if len(nodes) != 3:
        raise HarnessError(f"expected 3 kind nodes, found {nodes}")
    workers = sorted(node for node in nodes if not node.endswith("-control-plane"))
    if len(workers) != 2:
        raise HarnessError(f"expected 2 kind worker nodes, found {nodes}")
    backend_repo, frontend_repo = harness.prepare_images(image_tag)
    dind_pods = _apply_distinct_engine_dependencies(harness, temp_dir, db_password=db_password)
    primary_values = temp_dir / "primary-values.yaml"
    primary_values.write_text(
        render_chart_values(
            namespace=APP_NAMESPACE,
            images=ChartImages(
                backend_repository=backend_repo,
                backend_tag=image_tag,
                frontend_repository=frontend_repo,
                frontend_tag=image_tag,
            ),
            secrets=ChartSecrets(
                db_password=db_password,
                secret_key=secret_key,
                fernet_key=fernet_key,
                saq_password=saq_password,
            ),
            admin_users=f"admin@proof.test:{admin_password}",
            runner=RunnerChartOptions(
                replica_count=1,
                machine_id=MACHINE_ID,
                docker_host_override=DOCKER_HOST_PROXY,
                extra_backend_env={PEER_DOCKER_HOST_ENV: PEER_ENGINE_ENDPOINT},
                worker_concurrency="1",
                node_selector={"kubernetes.io/hostname": workers[0]},
            ),
        ),
        encoding="utf-8",
    )
    secondary_values = temp_dir / "secondary-values.yaml"
    secondary_values.write_text(
        render_chart_values(
            namespace=APP_NAMESPACE,
            images=ChartImages(
                backend_repository=backend_repo,
                backend_tag=image_tag,
                frontend_repository=frontend_repo,
                frontend_tag=image_tag,
            ),
            secrets=ChartSecrets(
                db_password=db_password,
                secret_key=secret_key,
                fernet_key=fernet_key,
                saq_password=saq_password,
            ),
            admin_users="",
            runner=RunnerChartOptions(
                replica_count=1,
                machine_id=MACHINE_ID,
                docker_host_override=DOCKER_HOST_PROXY,
                saq_runner_only=True,
                worker_concurrency="1",
                node_selector={"kubernetes.io/hostname": workers[1]},
            ),
        ),
        encoding="utf-8",
    )
    _install_release(harness, PRIMARY_RELEASE, APP_NAMESPACE, primary_values)
    _install_release(harness, SECONDARY_RELEASE, SECONDARY_NAMESPACE, secondary_values)
    cluster_nodes = harness.cluster_node_names()
    placement = _placement(harness)
    runner_pods = placement["runner_pods_by_release"]
    runner_namespaces = placement["runner_namespaces_by_release"]
    backend_pod = harness.backend_pod()
    probe_a = _engine_probe_in_pod(
        harness,
        runner_pods[PRIMARY_RELEASE],
        namespace=runner_namespaces[PRIMARY_RELEASE],
        expected_host=DOCKER_HOST_PROXY,
        expected_engine_id=str(dind_pods["a"]["engine_id"]),
        suffix="a",
    )
    probe_b = _engine_probe_in_pod(
        harness,
        runner_pods[SECONDARY_RELEASE],
        namespace=runner_namespaces[SECONDARY_RELEASE],
        expected_host=DOCKER_HOST_PROXY,
        expected_engine_id=str(dind_pods["b"]["engine_id"]),
        suffix="b",
    )
    proc = harness.run_in_pod("run-distinct-engines-driver", backend_pod, "backend", ["distinct-engines"], timeout=600)
    evidence = harness._evidence_from_stdout(proc, EVIDENCE_PREFIX, "distinct-engines driver")
    validate_distinct_engines_evidence(evidence)
    if evidence.get("engine_endpoints") != {"a": DOCKER_HOST_PROXY, "b": PEER_ENGINE_ENDPOINT}:
        raise HarnessError(f"driver engine endpoints were {evidence.get('engine_endpoints')!r}, expected {DOCKER_HOST_PROXY!r} and {PEER_ENGINE_ENDPOINT!r}")
    orphan_recovery = _run_orphan_suite(
        harness,
        backend_pod,
        str(runner_pods[PRIMARY_RELEASE]),
        str(runner_pods[SECONDARY_RELEASE]),
        dind_pods,
        cleanup_targets,
    )
    matrix.update(
        {
            "primary_release": PRIMARY_RELEASE,
            "secondary_release": SECONDARY_RELEASE,
            "secondary_namespace": SECONDARY_NAMESPACE,
            "cluster_nodes": cluster_nodes,
            "engine_ids": {"a": dind_pods["a"]["engine_id"], "b": dind_pods["b"]["engine_id"]},
            "runner_engine_probes": {"a": probe_a, "b": probe_b},
            "backend_image": f"{backend_repo}:{image_tag}",
            "frontend_image": f"{frontend_repo}:{image_tag}",
            "evidence": evidence,
            "orphan_recovery": orphan_recovery,
            "passed": True,
            **placement,
        }
    )


def _finalize_distinct(
    harness: RunnerReplicaHarness,
    matrix: dict[str, Any],
    evidence_dir: Path,
    *,
    temp_dir: Path,
    cleanup_targets: list[tuple[str, str, list[str]]],
    started: float,
) -> None:
    cleanup_errors: list[str] = []
    for dind_namespace, dind_pod, container_ids in cleanup_targets:
        cleanup_error = _cleanup_engine_containers(harness, dind_namespace, dind_pod, container_ids)
        if cleanup_error:
            cleanup_errors.append(cleanup_error)
    if cleanup_errors:
        matrix["cleanup_errors"] = cleanup_errors
        matrix["passed"] = False
        combined_cleanup_error = "; ".join(cleanup_errors)
        existing_cleanup_error = matrix.get("error")
        matrix["error"] = f"{existing_cleanup_error}; {combined_cleanup_error}" if existing_cleanup_error else combined_cleanup_error
    teardown_status = "not-created"
    try:
        teardown_status = harness.teardown()
    except Exception as exc:
        matrix["passed"] = False
        teardown_error = harness._redact(f"teardown failed: {type(exc).__name__}: {exc}")
        existing_error = matrix.get("error")
        matrix["error"] = f"{existing_error}; {teardown_error}" if existing_error else teardown_error
        teardown_status = "failed"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    matrix["teardown"] = teardown_status
    matrix["elapsed_seconds"] = round(time.monotonic() - started, 3)
    matrix["phases"] = harness.phases
    matrix["host"] = f"{platform.node()} ({platform.platform()})"
    _write_distinct_evidence(evidence_dir, matrix, harness)
    print((evidence_dir / "report.txt").read_text(encoding="utf-8"), flush=True)
    if matrix.get("error"):
        print(f"helm runner distinct-engine proof failed: {harness._redact(str(matrix['error']))}", file=sys.stderr)


def run_distinct_engines(args: argparse.Namespace) -> int:
    cluster = resolve_cluster_name(args.cluster_name)
    preflight_cluster_name(cluster)
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    harness = RunnerReplicaHarness(cluster=cluster, context=f"kind-{cluster}", timeout=args.timeout, keep=args.keep)
    started = time.monotonic()
    matrix: dict[str, Any] = {
        "shape": "helm-runner-replicas-distinct-engines",
        "mode": "distinct-engines",
        "cluster": cluster,
        "chart": str(CHART_DIR),
    }
    temp_dir = Path(tempfile.mkdtemp(prefix="helm-runner-distinct-engines-values-"))
    cleanup_targets: list[tuple[str, str, list[str]]] = []
    try:
        _run_distinct_engines_phases(harness, temp_dir, matrix, cleanup_targets)
    except (HarnessError, EvidenceError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        matrix["passed"] = False
        matrix["error"] = harness._redact(f"{type(exc).__name__}: {exc}")
        if harness.cluster_owned:
            try:
                (evidence_dir / "diagnostics.txt").write_text(harness.collect_diagnostics(), encoding="utf-8")
            except OSError as diag_exc:
                print(f"could not write diagnostics: {diag_exc}", file=sys.stderr)
    finally:
        _finalize_distinct(
            harness,
            matrix,
            evidence_dir,
            temp_dir=temp_dir,
            cleanup_targets=cleanup_targets,
            started=started,
        )
    return 0 if matrix.get("passed") else 1
