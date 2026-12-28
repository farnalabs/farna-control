from __future__ import annotations

import argparse
import asyncio
import base64
import importlib.util
import json
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import helm_runner_replicas_host as host_helpers
import helm_runner_separate_hosts_ci as ci_helper
import pytest
import verify_helm_runner_replicas as proof
import verify_helm_runner_replicas_distinct_engines as distinct
import verify_helm_runner_replicas_separate_hosts as separate
import yaml
from helm_runner_replicas_driver import (
    CRASH_EVIDENCE_PREFIX,
    CREATED_AT_LABEL,
    DISTINCT_ENDPOINT_MODE,
    ENFORCEMENT_SIDECAR_ROLE,
    ENFORCEMENT_SIDECAR_ROLE_LABEL,
    ENGINE_PROBE_EVIDENCE_PREFIX,
    EVIDENCE_PREFIX,
    FOREIGN_MACHINE_ID,
    MACHINE_LABEL,
    ORPHAN_AGE_SECONDS,
    ORPHAN_EVIDENCE_PREFIX,
    ORPHAN_GRACE_SECONDS,
    PEER_ORPHAN_EVIDENCE_PREFIX,
    PROXY_DENIED_EXPECTED_STATUS,
    PROXY_DENIED_PROBE_PATH,
    RECONCILER_STATS_KEY,
    RUN_LABEL,
    SANDBOX_IMAGE,
    EvidenceError,
    WorkspaceObserver,
    cleanup_injected_containers,
    inject_orphan_containers,
    observe_and_cleanup_orphans,
    observe_peer_orphans_and_cleanup,
    probe_denied_proxy_path,
    probe_engine_identity,
    validate_crash_evidence,
    validate_distinct_engines_evidence,
    validate_evidence,
    validate_orphan_evidence,
    validate_peer_orphan_evidence,
    validate_tls_evidence,
    wait_for_crash_workspace,
    wait_for_workspace_cleanup,
)
from verify_helm_runner_replicas import (
    APP_NAMESPACE,
    DIND_NAMESPACE,
    DOCKER_HOST_ENDPOINT,
    DOCKER_TLS_ENDPOINT,
    DOCKER_TLS_MOUNT_PATH,
    DOCKER_TLS_SECRET,
    DOCKER_TLS_SERVICE,
    MACHINE_ID,
    WORKSPACE_NETWORK,
    ChartImages,
    ChartSecrets,
    HarnessError,
    RunnerChartOptions,
    RunnerReplicaHarness,
    parse_args,
    preflight_cluster_name,
    render_chart_values,
    render_dependencies_manifest,
    render_dind_manifest,
    render_dind_tls_manifest,
    render_kind_config,
    render_tls_extensions,
    resolve_cluster_name,
    tls_cert_commands,
    validate_tls_pod_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "helm-runner-replicas.yml"
SEPARATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "helm-runner-separate-hosts.yml"
RUNNER_COMPOSE = REPO_ROOT / "deploy" / "compose" / "runner.yml"
RUN_IDS = (
    "11111111-1111-1111-1111-111111111111",
    "22222222-2222-2222-2222-222222222222",
    "33333333-3333-3333-3333-333333333333",
    "44444444-4444-4444-4444-444444444444",
)
EXPECTED_MACHINE_ID = "helm-replica-proof"


def _valid_evidence() -> dict[str, Any]:
    return {
        "cap": 2,
        "run_ids": list(RUN_IDS),
        "statuses": dict.fromkeys(RUN_IDS, "complete"),
        "peak_live_markers": 2,
        "peak_live_marker_run_ids": list(RUN_IDS[:2]),
        "marker_samples": 20,
        "creates_per_run": dict.fromkeys(RUN_IDS, 1),
        "peak_concurrent_workspace_containers": 2,
        "peak_concurrent_run_ids": list(RUN_IDS[:2]),
        "container_samples": 20,
        "reset_capacity_attempts": 2,
        "reset_error_codes": ["capacity.org"],
        "runs_with_completed_attempt": 4,
        "completed_attempt_rows": 4,
        "runs_claimed_more_than_once": 2,
        "claim_counts": {RUN_IDS[0]: 1, RUN_IDS[1]: 1, RUN_IDS[2]: 2, RUN_IDS[3]: 2},
        "attempt_rows": [],
        "terminal_markers_initial": 0,
        "terminal_markers_final": 0,
        "remaining_workspace_containers": 0,
        "workspace_network": WORKSPACE_NETWORK,
        "workspace_networks_by_run": {run_id: [WORKSPACE_NETWORK] for run_id in RUN_IDS},
        "expected_machine_id": EXPECTED_MACHINE_ID,
        "workspace_machine_ids_by_run": {run_id: [EXPECTED_MACHINE_ID] for run_id in RUN_IDS},
        "workspace_machine_ids": [EXPECTED_MACHINE_ID],
        "workspace_sampling_list_errors": [],
        "workspace_inspection_errors": [],
        "workspace_images": [SANDBOX_IMAGE],
        "initial_worker_ids": ["worker-a", "worker-b"],
        "initial_worker_stats_members": ["runs:a:worker-a", "runs:b:worker-b"],
        "registered_worker_ids": ["worker-a", "worker-b"],
        "registered_worker_stats_members": ["runs:a:worker-a", "runs:b:worker-b"],
        "job_worker_ids": ["worker-a", "worker-b"],
        "job_attributed_runs": list(RUN_IDS),
        "attribution_samples": 20,
        "socket_proxy_denied_path": PROXY_DENIED_PROBE_PATH,
        "socket_proxy_denied_status": PROXY_DENIED_EXPECTED_STATUS,
    }


def _mutate(evidence: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    copied = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in evidence.items()}
    copied[key] = value
    return copied


def test_valid_two_runner_evidence_passes() -> None:
    assert validate_evidence(_valid_evidence()) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("statuses", {RUN_IDS[0]: "failed", RUN_IDS[1]: "complete", RUN_IDS[2]: "complete", RUN_IDS[3]: "complete"}),
        ("run_ids", list(RUN_IDS[:3])),
        ("peak_live_markers", 3),
        ("peak_live_markers", 1),
        ("creates_per_run", {RUN_IDS[0]: 2, RUN_IDS[1]: 1, RUN_IDS[2]: 1, RUN_IDS[3]: 1}),
        ("creates_per_run", {RUN_IDS[0]: 1, RUN_IDS[1]: 1, RUN_IDS[2]: 1}),
        ("peak_concurrent_workspace_containers", 3),
        ("peak_concurrent_workspace_containers", 1),
        ("reset_capacity_attempts", 0),
        ("reset_error_codes", ["capacity.host"]),
        ("runs_with_completed_attempt", 3),
        ("completed_attempt_rows", 5),
        ("runs_claimed_more_than_once", 0),
        ("terminal_markers_final", 1),
        ("initial_worker_ids", ["worker-a"]),
        ("job_worker_ids", ["worker-a"]),
        ("job_attributed_runs", list(RUN_IDS[:3])),
        ("registered_worker_ids", ["worker-a", "worker-c"]),
        ("workspace_network", "other-network"),
        ("workspace_networks_by_run", {run_id: ["bridge"] for run_id in RUN_IDS}),
        ("workspace_networks_by_run", {RUN_IDS[0]: [WORKSPACE_NETWORK]}),
        ("expected_machine_id", ""),
        ("workspace_machine_ids", [EXPECTED_MACHINE_ID, "other-pod"]),
        ("workspace_sampling_list_errors", ["container list failed"]),
        ("workspace_inspection_errors", ["container inspect failed"]),
        ("remaining_workspace_containers", 1),
        ("socket_proxy_denied_status", 200),
        ("socket_proxy_denied_status", "403"),
        ("socket_proxy_denied_path", "/volumes"),
    ],
    ids=(
        "statuses-not-complete",
        "run-ids-wrong-length",
        "peak-markers-above-cap",
        "peak-markers-never-reached-cap",
        "workspace-created-twice",
        "workspace-creates-missing-run",
        "workspace-concurrency-above-cap",
        "workspace-concurrency-never-reached-cap",
        "no-capacity-reset",
        "unexpected-reset-error-code",
        "completed-attempt-runs-missing",
        "completed-attempt-rows-extra",
        "no-reclaimed-parked-run",
        "terminal-markers-remain",
        "initial-worker-count-wrong",
        "single-job-worker-identity",
        "job-attribution-missing-run",
        "registered-worker-set-mismatch",
        "workspace-network-field-mismatch",
        "workspace-default-network",
        "workspace-network-unobserved-for-run",
        "empty-expected-machine-id",
        "workspace-machine-ids-multiple",
        "workspace-container-list-errors",
        "workspace-container-inspect-errors",
        "workspace-containers-remain",
        "proxy-denied-status-not-403",
        "proxy-denied-status-wrong-type",
        "proxy-denied-path-mismatch",
    ),
)
def test_broken_contract_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_evidence(broken)


def test_evidence_cap_must_match_the_proof_cap() -> None:
    evidence = _valid_evidence()
    evidence["cap"] = 3
    evidence["peak_live_markers"] = 3
    evidence["peak_concurrent_workspace_containers"] = 3
    with pytest.raises(EvidenceError, match="proof cap"):
        validate_evidence(evidence)


def test_missing_workspace_machine_id_label_is_rejected() -> None:
    evidence = _valid_evidence()
    evidence["workspace_machine_ids_by_run"][RUN_IDS[0]] = [None]
    with pytest.raises(EvidenceError, match="workspace label"):
        validate_evidence(evidence)


def test_wrong_workspace_machine_id_label_is_rejected() -> None:
    evidence = _valid_evidence()
    evidence["workspace_machine_ids_by_run"][RUN_IDS[0]] = ["other-pod"]
    with pytest.raises(EvidenceError, match="workspace label"):
        validate_evidence(evidence)


def test_mixed_workspace_machine_id_labels_are_rejected() -> None:
    evidence = _valid_evidence()
    evidence["workspace_machine_ids_by_run"][RUN_IDS[0]] = [EXPECTED_MACHINE_ID, "other-pod"]
    with pytest.raises(EvidenceError, match="machine-id labels"):
        validate_evidence(evidence)


def test_missing_workspace_machine_id_label_run_entry_is_rejected() -> None:
    evidence = _valid_evidence()
    del evidence["workspace_machine_ids_by_run"][RUN_IDS[0]]
    with pytest.raises(EvidenceError, match="machine-id labels"):
        validate_evidence(evidence)


class _FailingContainers:
    async def list(self, filters: str) -> list[Any]:
        raise RuntimeError("docker API unavailable")


class _FailingDocker:
    def __init__(self) -> None:
        self.containers = _FailingContainers()


def test_wait_for_workspace_cleanup_api_error_raises_instead_of_passing() -> None:
    with pytest.raises(EvidenceError, match="Docker container list failed"):
        asyncio.run(wait_for_workspace_cleanup(_FailingDocker(), (RUN_IDS[0],), deadline_seconds=0.0))


def test_chart_values_request_two_antiaffine_runners_and_filtered_proxy_endpoint() -> None:
    rendered = render_chart_values(
        namespace=APP_NAMESPACE,
        images=ChartImages(
            backend_repository="farna-helm-runner-proof/backend",
            backend_tag="proof",
            frontend_repository="farna-helm-runner-proof/frontend",
            frontend_tag="proof",
        ),
        secrets=ChartSecrets(
            db_password="db-password",
            secret_key="s" * 40,
            fernet_key="f" * 44,
            saq_password="saq-password",
        ),
        admin_users="admin@proof.test:proof-password",
    )
    values = yaml.safe_load(rendered)
    assert values["saqRunner"]["replicaCount"] == 2
    assert values["backend"]["replicaCount"] == 1
    assert values["frontend"]["replicaCount"] == 1
    assert values["saqSystem"]["replicaCount"] == 1
    anti_affinity = values["saqRunner"]["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert anti_affinity[0]["topologyKey"] == "kubernetes.io/hostname"
    assert anti_affinity[0]["labelSelector"]["matchExpressions"][0]["key"] == "app.kubernetes.io/component"
    assert anti_affinity[0]["labelSelector"]["matchExpressions"][0]["values"] == ["saq-runner"]
    for section in ("backend", "saqRunner", "saqSystem"):
        env = values[section]["env"]
        assert env["FARNA_CONTROL_DOCKER_HOST"] == DOCKER_HOST_ENDPOINT
        assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in env
        assert env["FARNA_CONTROL_RUNNER_MACHINE_ID"] == EXPECTED_MACHINE_ID
        assert env["RUNNER_CAPACITY_GATE_ENABLED"] == "true"
        assert env["RUNNER_RECONCILER_DESTROY_ENABLED"] == "true"
    assert values["saqRunner"]["env"]["SAQ_WORKER_CONCURRENCY"] == "3"
    assert "SAQ_WORKER_CONCURRENCY" not in values["backend"]["env"]
    assert values["saqRunner"]["image"]["pullPolicy"] == "Never"
    assert values["migration"]["image"]["repository"] == "farna-helm-runner-proof/backend"


def test_chart_values_keep_tls_disabled_by_default() -> None:
    rendered = render_chart_values(
        namespace=APP_NAMESPACE,
        images=ChartImages(
            backend_repository="example/backend",
            backend_tag="proof",
            frontend_repository="example/frontend",
            frontend_tag="proof",
        ),
        secrets=ChartSecrets(
            db_password="db-password",
            secret_key="s" * 40,
            fernet_key="f" * 44,
            saq_password="saq-password",
        ),
        admin_users="admin@proof.test:proof-password",
    )
    values = yaml.safe_load(rendered)
    assert values.get("docker", {}).get("tls", {}).get("enabled", False) is False


def _render_helm_chart(*settings: str) -> tuple[int, list[dict[str, Any]]]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")
    chart = REPO_ROOT / "deploy" / "helm" / "farna-control"
    command = [
        helm,
        "template",
        "farna-control",
        str(chart),
        "--set",
        "postgres.host=db",
        "--set",
        "postgres.password=p",
        "--set",
        "backend.env.SECRET_KEY=" + "s" * 40,
        "--set",
        "backend.env.FERNET_KEY=" + "f" * 40,
        "--set",
        "backend.admin.users=admin@example.com:password",
        "--set",
        "backend.env.SAQ_AUTH_USERNAME=user",
        "--set",
        "backend.env.SAQ_AUTH_PASSWORD=pass",
        *settings,
    ]
    result = subprocess.run(command, capture_output=True, check=False, text=True, timeout=60)  # noqa: S603 - fixed Helm argv against the checked-in chart
    documents = [document for document in yaml.safe_load_all(result.stdout) if isinstance(document, dict)]
    return result.returncode, documents


def _deployment_documents(documents: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {(document.get("metadata") or {}).get("labels", {}).get("app.kubernetes.io/component"): document for document in documents if document.get("kind") == "Deployment" and (document.get("metadata") or {}).get("labels", {}).get("app.kubernetes.io/component")}


def _pod_container(deployment: dict[str, Any]) -> dict[str, Any]:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return containers[0]


def test_chart_tls_values_render_complete_security_contract_for_docker_workloads() -> None:
    returncode, documents = _render_helm_chart(
        "--set",
        "docker.tls.enabled=true",
        "--set",
        "docker.tls.existingSecret=custom-docker-secret",
        "--set",
        "docker.tls.mountPath=/custom/docker/certs",
        "--set",
        "docker.tls.caKey=custom-ca",
        "--set",
        "docker.tls.certKey=custom-cert",
        "--set",
        "docker.tls.keyKey=custom-key",
    )
    assert returncode == 0
    deployments = _deployment_documents(documents)
    assert set(deployments) == {"backend", "frontend", "saq-runner", "saq-system"}

    expected_workloads = ("backend", "saq-runner", "saq-system")
    for component in expected_workloads:
        pod_spec = deployments[component]["spec"]["template"]["spec"]
        container = _pod_container(deployments[component])
        environment = {entry["name"]: entry.get("value") for entry in container["env"]}
        assert environment["DOCKER_TLS_VERIFY"] == "1"
        assert environment["DOCKER_CERT_PATH"] == "/custom/docker/certs"
        mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
        assert mounts["docker-tls"] == {
            "name": "docker-tls",
            "mountPath": "/custom/docker/certs",
            "readOnly": True,
        }
        volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
        assert volumes["docker-tls"] == {
            "name": "docker-tls",
            "secret": {
                "secretName": "custom-docker-secret",
                "defaultMode": 0o440,
                "items": [
                    {"key": "custom-ca", "path": "ca.pem"},
                    {"key": "custom-cert", "path": "cert.pem"},
                    {"key": "custom-key", "path": "key.pem"},
                ],
            },
        }

    frontend = _pod_container(deployments["frontend"])
    frontend_environment = {entry["name"] for entry in frontend.get("env", [])}
    frontend_mounts = {mount["name"] for mount in frontend.get("volumeMounts", [])}
    frontend_volumes = {volume["name"] for volume in deployments["frontend"]["spec"]["template"]["spec"].get("volumes", [])}
    assert not {"DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"} & frontend_environment
    assert "docker-tls" not in frontend_mounts
    assert "docker-tls" not in frontend_volumes
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in {entry["name"] for component in expected_workloads for entry in _pod_container(deployments[component])["env"]}


def test_chart_tls_values_stay_absent_when_disabled() -> None:
    returncode, documents = _render_helm_chart()
    assert returncode == 0
    deployments = _deployment_documents(documents)
    for deployment in deployments.values():
        container = _pod_container(deployment)
        environment = {entry["name"] for entry in container.get("env", [])}
        mounts = {mount["name"] for mount in container.get("volumeMounts", [])}
        volumes = {volume["name"] for volume in deployment["spec"]["template"]["spec"].get("volumes", [])}
        assert "DOCKER_TLS_VERIFY" not in environment
        assert "DOCKER_CERT_PATH" not in environment
        assert "docker-tls" not in mounts
        assert "docker-tls" not in volumes


def test_chart_tls_values_require_existing_secret_when_enabled() -> None:
    returncode, documents = _render_helm_chart("--set", "docker.tls.enabled=true")
    assert returncode != 0
    assert not documents


def test_chart_values_support_non_default_ports() -> None:
    rendered = render_chart_values(
        namespace="alpha",
        images=ChartImages(
            backend_repository="example/backend",
            backend_tag="t1",
            frontend_repository="example/frontend",
            frontend_tag="t1",
        ),
        secrets=ChartSecrets(
            db_password="p",
            secret_key="s",
            fernet_key="f",
            saq_password="q",
        ),
        admin_users="a@example.com:p",
        postgres_port=5544,
        redis_port=6380,
    )
    values = yaml.safe_load(rendered)
    assert values["postgres"]["host"] == "postgres.alpha.svc.cluster.local"
    assert values["postgres"]["port"] == 5544
    assert values["redis"]["host"] == "redis.alpha.svc.cluster.local"
    assert values["redis"]["port"] == 6380


def test_dind_manifest_runs_a_privileged_engine_behind_a_filtered_socket_proxy() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dind_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE)) if isinstance(doc, dict)]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    services = [doc for doc in docs if doc.get("kind") == "Service"]
    assert len(deployments) == 1
    assert len(services) == 2
    pod_spec = deployments[0]["spec"]["template"]["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    containers = {container["name"]: container for container in pod_spec["containers"]}
    assert set(containers) == {"dind", "socket-proxy"}
    dind = containers["dind"]
    assert dind["securityContext"]["privileged"] is True
    assert dind["command"] == ["dockerd"]
    dind_env = {entry["name"]: entry["value"] for entry in dind["env"]}
    assert dind_env["DOCKER_HOST"] == "unix:///shared/docker.sock"
    assert dind["args"] == ["--host=unix:///shared/docker.sock"]
    assert "ports" not in dind
    proxy = containers["socket-proxy"]
    proxy_env = {entry["name"]: entry["value"] for entry in proxy["env"]}
    assert proxy_env["SOCKET_PATH"] == "/shared/docker.sock"
    for key in ("CONTAINERS", "EXEC", "IMAGES", "PING", "VERSION", "INFO", "POST", "EVENTS"):
        assert proxy_env[key] == "1"
    for key in ("ALLOW_ARCHIVE", "ALLOW_CHANGES", "ALLOW_EXPORT", "ALLOW_LOGS", "ALLOW_TOP"):
        assert proxy_env[key] == "0"
    assert "DISABLE_IPV6" not in proxy_env
    assert proxy["ports"][0]["containerPort"] == 2375
    proxy_mounts = {mount["name"]: mount for mount in proxy["volumeMounts"]}
    assert proxy_mounts["docker-socket"]["readOnly"] is True
    assert proxy_mounts["docker-socket"]["mountPath"] == "/shared"
    dind_mounts = {mount["name"]: mount for mount in dind["volumeMounts"]}
    assert dind_mounts["docker-socket"]["mountPath"] == "/shared"
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert set(volumes) == {"docker-socket"}
    real_service = next(service for service in services if service["metadata"]["namespace"] == DIND_NAMESPACE)
    alias_service = next(service for service in services if service["metadata"]["namespace"] == APP_NAMESPACE)
    assert real_service["metadata"]["name"] == "docker-socket-proxy"
    assert real_service["spec"]["ports"][0]["port"] == 2375
    assert alias_service["spec"]["type"] == "ExternalName"
    assert alias_service["spec"]["externalName"] == f"docker-socket-proxy.{DIND_NAMESPACE}.svc.cluster.local"
    assert "hostNetwork" not in pod_spec
    assert "hostPort" not in proxy["ports"][0]


def _compose_proxy_env() -> dict[str, str]:
    compose = yaml.safe_load(RUNNER_COMPOSE.read_text(encoding="utf-8"))
    env = compose["services"]["docker-socket-proxy"]["environment"]
    return {str(key): str(value) for key, value in env.items()}


def _proof_proxy_env() -> dict[str, str]:
    docs = [doc for doc in yaml.safe_load_all(render_dind_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE)) if isinstance(doc, dict)]
    deployment = next(doc for doc in docs if doc.get("kind") == "Deployment")
    containers = {container["name"]: container for container in deployment["spec"]["template"]["spec"]["containers"]}
    return {entry["name"]: entry["value"] for entry in containers["socket-proxy"]["env"]}


def test_proof_socket_proxy_env_matches_compose_allowlist_plus_events_observer() -> None:
    compose_env = _compose_proxy_env()
    proof_env = _proof_proxy_env()
    expected_compose_keys = {
        "CONTAINERS",
        "EXEC",
        "IMAGES",
        "PING",
        "VERSION",
        "INFO",
        "POST",
        "ALLOW_ARCHIVE",
        "ALLOW_EXPORT",
        "ALLOW_LOGS",
        "ALLOW_TOP",
        "ALLOW_CHANGES",
        "LOG_LEVEL",
    }
    assert set(compose_env) == expected_compose_keys
    assert "EVENTS" not in compose_env
    assert "SOCKET_PATH" not in compose_env
    assert set(proof_env) == expected_compose_keys | {"EVENTS", "SOCKET_PATH"}
    assert {key: proof_env[key] for key in compose_env} == compose_env
    assert proof_env["EVENTS"] == "1"
    assert proof_env["SOCKET_PATH"] == "/shared/docker.sock"
    assert "ALLOW_CHANGE" not in proof_env
    assert "DISABLE_IPV6" not in proof_env


async def _start_status_server(status_line: str, seen: list[str]) -> tuple[asyncio.Server, int]:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line = await reader.readline()
        seen.append(request_line.decode("utf-8", errors="replace").split(" ")[1])
        while True:
            line = await reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
        writer.write(f"HTTP/1.1 {status_line}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    assert server.sockets is not None
    port = int(server.sockets[0].getsockname()[1])
    return server, port


def test_probe_denied_proxy_path_reports_the_observed_status() -> None:
    async def run() -> tuple[int, int, list[str]]:
        seen: list[str] = []
        denied_server, denied_port = await _start_status_server("403 Forbidden", seen)
        try:
            denied_status = await probe_denied_proxy_path(f"tcp://127.0.0.1:{denied_port}", PROXY_DENIED_PROBE_PATH)
        finally:
            denied_server.close()
            await denied_server.wait_closed()
        ok_server, ok_port = await _start_status_server("200 OK", [])
        try:
            ok_status = await probe_denied_proxy_path(f"tcp://127.0.0.1:{ok_port}", PROXY_DENIED_PROBE_PATH)
        finally:
            ok_server.close()
            await ok_server.wait_closed()
        return denied_status, ok_status, seen

    denied_status, ok_status, seen = asyncio.run(run())
    assert denied_status == PROXY_DENIED_EXPECTED_STATUS
    assert ok_status == 200
    assert seen == [PROXY_DENIED_PROBE_PATH]


def test_probe_denied_proxy_path_rejects_non_tcp_endpoint() -> None:
    with pytest.raises(EvidenceError, match="tcp://"):
        asyncio.run(probe_denied_proxy_path("unix:///var/run/docker.sock"))


def test_dependency_manifest_runs_postgres_and_redis_without_host_ports() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dependencies_manifest(APP_NAMESPACE, db_password="secret")) if isinstance(doc, dict)]
    deployments = {doc["metadata"]["name"]: doc for doc in docs if doc.get("kind") == "Deployment"}
    services = {doc["metadata"]["name"]: doc for doc in docs if doc.get("kind") == "Service"}
    assert set(deployments) == {"postgres", "redis"}
    assert set(services) == {"postgres", "redis"}
    assert deployments["postgres"]["spec"]["template"]["spec"]["containers"][0]["image"] == "postgres:16-alpine"
    assert deployments["redis"]["spec"]["template"]["spec"]["containers"][0]["image"] == "redis:8-alpine"
    for service in services.values():
        port = service["spec"]["ports"][0]
        assert "nodePort" not in port


def test_cluster_name_defaults_are_valid_and_explicit_invalid_names_are_refused() -> None:
    generated = resolve_cluster_name("")
    assert generated.startswith("farna-helm-runners-")
    assert resolve_cluster_name("custom-name") == "custom-name"
    with pytest.raises(HarnessError, match="valid kind cluster name"):
        resolve_cluster_name("Invalid_Name")


def test_preflight_refuses_existing_cluster_and_allows_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: {"existing-cluster"})
    with pytest.raises(HarnessError, match="already exists"):
        preflight_cluster_name("existing-cluster")
    assert preflight_cluster_name("new-cluster") is None


def _docker_command_fake(
    calls: list[tuple[str, list[str]]],
    *,
    container_ids: list[str] | None = None,
    created: list[str] | None = None,
    ps_error: bool = False,
    inspect_error: bool = False,
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    def fake_command(name: str, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, argv))
        if name == "kind-create-cluster":
            raise HarnessError("kind create timed out")
        if argv[:2] == ["docker", "ps"]:
            if ps_error:
                raise HarnessError("docker ps failed")
            output = "".join(f"{line}\n" for line in container_ids or [])
            return subprocess.CompletedProcess(argv, 0, output.encode("utf-8"), b"")
        if argv[:2] == ["docker", "inspect"]:
            if inspect_error:
                raise HarnessError("docker inspect failed")
            output = "".join(f"{line}\n" for line in created or [])
            return subprocess.CompletedProcess(argv, 0, output.encode("utf-8"), b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    return fake_command


def test_kind_config_declares_a_control_plane_and_two_workers() -> None:
    config = yaml.safe_load(render_kind_config())
    nodes = config["nodes"]
    assert len(nodes) == 3
    assert nodes[0]["role"] == "control-plane"
    assert [node["role"] for node in nodes[1:]] == ["worker", "worker"]
    with pytest.raises(HarnessError, match="at least one worker"):
        render_kind_config(0)


def test_successful_create_owns_cluster_creates_namespaces_waits_nodes_and_uses_the_kind_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RunnerReplicaHarness(cluster="new-cluster", context="kind-new-cluster")
    calls: list[tuple[str, list[str]]] = []
    config_contents: list[str] = []

    def fake_command(name: str, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, argv))
        if name == "kind-create-cluster":
            config_path = Path(argv[argv.index("--config") + 1])
            config_contents.append(config_path.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(harness, "command", fake_command)
    harness.create_cluster()
    assert harness.cluster_owned is True
    assert [name for name, _ in calls] == [
        "kind-create-cluster",
        f"create-namespace-{APP_NAMESPACE}",
        f"create-namespace-{DIND_NAMESPACE}",
        "wait-nodes",
        "wait-coredns",
    ]
    assert config_contents == [render_kind_config()]
    create_argv = calls[0][1]
    assert create_argv[:5] == ["kind", "create", "cluster", "--name", "new-cluster"]
    assert "--config" in create_argv
    assert "--wait" in create_argv


def test_runner_pods_require_running_ready_pods_on_distinct_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="placement-cluster", context="kind-placement-cluster")

    def pod(name: str, node: str) -> dict[str, Any]:
        return {
            "metadata": {"name": name},
            "spec": {"nodeName": node},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
        }

    monkeypatch.setattr(harness, "kube_text", lambda *args, **kwargs: json.dumps({"items": [pod("runner-a", "worker"), pod("runner-b", "worker")]}))
    with pytest.raises(HarnessError, match="distinct nodes"):
        harness.runner_pods()
    monkeypatch.setattr(harness, "kube_text", lambda *args, **kwargs: json.dumps({"items": [pod("runner-a", "worker"), pod("runner-b", "worker2")]}))
    assert harness.runner_pods() == [
        {"name": "runner-a", "node": "worker"},
        {"name": "runner-b", "node": "worker2"},
    ]


def test_failed_create_without_node_containers_does_not_own_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="absent-cluster", context="kind-absent-cluster")
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(harness, "command", _docker_command_fake(calls))
    with pytest.raises(HarnessError, match="kind create timed out"):
        harness.create_cluster()
    assert harness.cluster_owned is False
    assert harness.teardown() == "not-created"
    assert not any(name == "kind-delete-cluster" for name, _ in calls)


def test_failed_create_with_new_node_containers_owns_cluster_and_teardown_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="owned-cluster", context="kind-owned-cluster")
    calls: list[tuple[str, list[str]]] = []
    fake = _docker_command_fake(calls, container_ids=["new-node"], created=["2999-01-01T00:00:00Z"])
    monkeypatch.setattr(harness, "command", fake)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: set())
    with pytest.raises(HarnessError, match="kind create timed out"):
        harness.create_cluster()
    assert harness.cluster_owned is True
    assert harness.teardown() == "deleted"
    assert calls[-1][0] == "kind-delete-cluster"
    assert "owned-cluster" in calls[-1][1]


def test_failed_create_with_equal_node_timestamp_refuses_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="equal-cluster", context="kind-equal-cluster")
    calls: list[tuple[str, list[str]]] = []
    equal_timestamp = "2000-01-01T00:00:00Z"
    fake = _docker_command_fake(calls, container_ids=["equal-node"], created=[equal_timestamp])
    monkeypatch.setattr(harness, "command", fake)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: set())
    fixed = datetime.fromisoformat(equal_timestamp).astimezone(UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, _tz: Any = None) -> datetime:
            return fixed

        @classmethod
        def fromisoformat(cls, value: str) -> datetime:
            return datetime.fromisoformat(value)

    monkeypatch.setattr(proof, "datetime", _FixedDatetime)
    with pytest.raises(HarnessError, match="refusing to delete") as exc_info:
        harness.create_cluster()
    assert "equal-cluster" in str(exc_info.value)
    assert harness.cluster_owned is False
    assert harness.teardown() == "not-created"
    assert not any(name == "kind-delete-cluster" for name, _ in calls)


def test_failed_create_with_foreign_node_containers_refuses_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="foreign-cluster", context="kind-foreign-cluster")
    calls: list[tuple[str, list[str]]] = []
    fake = _docker_command_fake(calls, container_ids=["old-node"], created=["2000-01-01T00:00:00Z"])
    monkeypatch.setattr(harness, "command", fake)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: set())
    with pytest.raises(HarnessError, match="refusing to delete") as exc_info:
        harness.create_cluster()
    assert "foreign-cluster" in str(exc_info.value)
    assert harness.cluster_owned is False
    assert harness.teardown() == "not-created"
    assert not any(name == "kind-delete-cluster" for name, _ in calls)
    list_call = next(argv for name, argv in calls if name == "docker-list-kind-cluster-containers")
    assert "label=io.x-k8s.kind.cluster=foreign-cluster" in list_call
    inspect_call = next(argv for name, argv in calls if name == "docker-inspect-kind-cluster-containers")
    assert inspect_call[:4] == ["docker", "inspect", "--format", "{{.Created}}"]
    assert inspect_call[4:] == ["old-node"]


@pytest.mark.parametrize("failure", ["ps", "inspect"])
def test_failed_create_with_docker_inspection_error_refuses_delete(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    harness = RunnerReplicaHarness(cluster="unverified-cluster", context="kind-unverified-cluster")
    calls: list[tuple[str, list[str]]] = []
    fake = _docker_command_fake(
        calls,
        container_ids=["node"],
        created=["2999-01-01T00:00:00Z"],
        ps_error=failure == "ps",
        inspect_error=failure == "inspect",
    )
    monkeypatch.setattr(harness, "command", fake)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: set())
    with pytest.raises(HarnessError, match="refusing to delete") as exc_info:
        harness.create_cluster()
    assert "unverified-cluster" in str(exc_info.value)
    assert harness.cluster_owned is False
    assert harness.teardown() == "not-created"
    assert not any(name == "kind-delete-cluster" for name, _ in calls)


def test_failed_create_with_invalid_container_timestamp_refuses_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="bad-time-cluster", context="kind-bad-time-cluster")
    calls: list[tuple[str, list[str]]] = []
    fake = _docker_command_fake(calls, container_ids=["node"], created=["not-a-timestamp"])
    monkeypatch.setattr(harness, "command", fake)
    with pytest.raises(HarnessError, match="refusing to delete") as exc_info:
        harness.create_cluster()
    assert "bad-time-cluster" in str(exc_info.value)
    assert harness.cluster_owned is False
    assert not any(name == "kind-delete-cluster" for name, _ in calls)


def test_timed_out_create_with_new_node_containers_attempts_delete_and_raises_on_survivor(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="owned-survivor", context="kind-owned-survivor")
    calls: list[tuple[str, list[str]]] = []
    fake = _docker_command_fake(calls, container_ids=["new-node"], created=["2999-01-01T00:00:00Z"])
    monkeypatch.setattr(harness, "command", fake)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: {"owned-survivor"})
    with pytest.raises(HarnessError, match="kind create timed out"):
        harness.create_cluster()
    assert harness.cluster_owned is True
    with pytest.raises(HarnessError, match="still exists"):
        harness.teardown()
    assert calls[-1][0] == "kind-delete-cluster"


def test_teardown_raises_loudly_when_cluster_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="survivor", context="kind-survivor")
    harness.cluster_owned = True
    calls: list[tuple[str, list[str]]] = []

    def fake_command(name: str, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, argv))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(harness, "command", fake_command)
    monkeypatch.setattr(proof, "_list_kind_clusters", lambda: {"survivor"})
    with pytest.raises(HarnessError, match="still exists"):
        harness.teardown()
    assert calls[0][0] == "kind-delete-cluster"


def test_teardown_does_not_delete_unowned_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="foreign", context="kind-foreign")
    calls: list[str] = []
    monkeypatch.setattr(harness, "command", lambda name, argv, **_: calls.append(name))
    assert harness.teardown() == "not-created"
    assert not calls


def test_run_preserves_create_error_when_teardown_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail_create(self: RunnerReplicaHarness) -> None:
        self.cluster_owned = True
        raise HarnessError("create failed")

    def fail_teardown(self: RunnerReplicaHarness) -> str:
        raise HarnessError("cluster survivor")

    monkeypatch.setattr(proof.RunnerReplicaHarness, "create_cluster", fail_create)
    monkeypatch.setattr(proof.RunnerReplicaHarness, "teardown", fail_teardown)
    monkeypatch.setattr(proof.RunnerReplicaHarness, "collect_diagnostics", lambda self: "diagnostics")
    monkeypatch.setattr(proof, "preflight_cluster_name", lambda cluster: None)
    args = argparse.Namespace(cluster_name="owned", evidence_dir=tmp_path, timeout=5, keep=False)
    assert proof._run(args) == 1
    matrix = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    assert "create failed" in matrix["error"]
    assert "cluster survivor" in matrix["error"]
    assert matrix["teardown"] == "failed"


def test_write_evidence_redacts_error_secrets(tmp_path: Path) -> None:
    harness = RunnerReplicaHarness(cluster="redact-cluster", context="kind-redact-cluster")
    harness._redactions.add("top-secret")
    matrix = {"passed": False, "error": "failed with top-secret", "teardown": "failed", "elapsed_seconds": 1.0}
    proof._write_evidence(tmp_path, matrix, harness)
    written = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    assert "top-secret" not in written["error"]
    assert "***" in written["error"]
    report = (tmp_path / "report.txt").read_text(encoding="utf-8")
    assert "top-secret" not in report


def test_workflow_declares_pinned_tools_schedule_dispatch_paths_and_artifacts() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw)
    triggers = workflow.get("on", workflow.get(True))
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert "deploy/helm/**" in paths
        assert "scripts/**" in paths
        assert "deploy/kind/**" in paths
        assert "backend/Dockerfile" in paths
        assert "backend/pyproject.toml" in paths
        assert "backend/uv.lock" in paths
        assert "backend/src/farna/core/saq_worker.py" in paths
        assert "backend/src/farna/core/bundled_runner/**" in paths
        assert "backend/src/farna/core/workspace_labels.py" in paths
        assert "backend/src/farna/core/runtime_provider/**" in paths
        assert "frontend/Dockerfile.prod" in paths
        assert ".github/workflows/helm-runner-replicas.yml" in paths
    assert workflow["env"]["KIND_VERSION"] == "v0.33.0"
    assert workflow["env"]["KUBECTL_VERSION"] == "v1.36.0"
    assert workflow["env"]["HELM_VERSION"] == "v3.21.4"
    job = workflow["jobs"]["runner-replicas"]
    assert job["timeout-minutes"] == 75
    steps = job["steps"]
    names = [step.get("name", "") for step in steps]
    assert "Run the Helm runner-replica rehearsal" in names
    render = next(step for step in steps if step.get("name") == "Verify two-replica chart render")
    assert "saqRunner.replicaCount=2" in render["run"]
    assert "docker-socket-proxy:2375" in render["run"]
    assert "grep -q '^  replicas: 2$'" in render["run"]
    proof_step = next(step for step in steps if step.get("name") == "Run the Helm runner-replica rehearsal")
    assert "deploy/kind/verify_helm_runner_replicas.py --evidence-dir evidence --cluster-name helm-runner-replicas-proof" in proof_step["run"]
    assert proof_step["timeout-minutes"] == 65
    cleanup = next(step for step in steps if step.get("name") == "Delete the kind cluster")
    assert cleanup.get("if") == "always()"
    assert "kind delete cluster --name helm-runner-replicas-proof" in cleanup["run"]
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload.get("if") == "always()"
    assert "continue-on-error" not in raw
    tls_job = workflow["jobs"]["runner-tls"]
    assert tls_job["timeout-minutes"] == 75
    tls_steps = tls_job["steps"]
    tls_names = [step.get("name", "") for step in tls_steps]
    assert "Run the TLS Helm runner-replica rehearsal" in tls_names
    tls_render = next(step for step in tls_steps if step.get("name") == "Verify TLS chart render")
    assert "docker.tls.enabled=true" in tls_render["run"]
    assert "docker.tls.existingSecret=docker-tls-client" in tls_render["run"]
    assert "secretName: docker-tls-client" in tls_render["run"]
    assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" in tls_render["run"]
    tls_proof = next(step for step in tls_steps if step.get("name") == "Run the TLS Helm runner-replica rehearsal")
    assert "--mode tls --evidence-dir evidence-tls --cluster-name helm-runner-tls-proof" in tls_proof["run"]
    assert tls_proof["timeout-minutes"] == 65
    tls_cleanup = next(step for step in tls_steps if step.get("name") == "Delete the TLS kind cluster")
    assert tls_cleanup.get("if") == "always()"
    assert "kind delete cluster --name helm-runner-tls-proof" in tls_cleanup["run"]
    tls_upload = next(step for step in tls_steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert tls_upload.get("if") == "always()"
    assert tls_upload["with"]["name"] == "helm-runner-tls-evidence"
    distinct_job = workflow["jobs"]["runner-distinct-engines"]
    assert distinct_job["timeout-minutes"] == 90
    distinct_steps = distinct_job["steps"]
    distinct_render = next(step for step in distinct_steps if step.get("name") == "Verify distinct-engine chart renders")
    assert "saqRunnerOnly=true" in distinct_render["run"]
    assert "tcp://docker-socket-proxy:2375" in distinct_render["run"]
    assert "docker-socket-proxy-a" not in distinct_render["run"]
    distinct_proof = next(step for step in distinct_steps if step.get("name") == "Run the distinct-engine Helm runner-replica rehearsal")
    assert distinct_proof["timeout-minutes"] == 80
    assert "--mode distinct-engines --evidence-dir evidence-distinct-engines --cluster-name helm-runner-distinct-engines-proof" in distinct_proof["run"]
    distinct_cleanup = next(step for step in distinct_steps if step.get("name") == "Delete the distinct-engine kind cluster")
    assert distinct_cleanup.get("if") == "always()"
    assert "kind delete cluster --name helm-runner-distinct-engines-proof" in distinct_cleanup["run"]
    distinct_upload = next(step for step in distinct_steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert distinct_upload.get("if") == "always()"
    assert distinct_upload["with"]["name"] == "helm-runner-distinct-engines-evidence"
    for job_definition in workflow["jobs"].values():
        for step in job_definition["steps"]:
            uses = step.get("uses")
            if uses is not None:
                _, _, ref = uses.partition("@")
                assert len(ref) == 40
                int(ref, 16)


def test_shell_entrypoint_dispatches_the_python_entrypoint() -> None:
    wrapper = (REPO_ROOT / "scripts" / "helm-runner-replicas-test.sh").read_text(encoding="utf-8")
    assert "deploy/kind/verify_helm_runner_replicas.py" in wrapper
    assert (REPO_ROOT / "deploy" / "kind" / "verify_helm_runner_replicas.py").is_file()


def _valid_orphan_evidence() -> dict[str, Any]:
    return {
        "orphan_container_id": "cid-orphan",
        "foreign_container_id": "cid-foreign",
        "orphan_run_id": "orphan-run",
        "foreign_run_id": "foreign-run",
        "orphan_initial_exists": True,
        "foreign_initial_exists": True,
        "expected_machine_id": EXPECTED_MACHINE_ID,
        "orphan_machine_id": EXPECTED_MACHINE_ID,
        "foreign_machine_id": FOREIGN_MACHINE_ID,
        "orphan_destroyed": True,
        "orphan_destroy_elapsed_seconds": 12.0,
        "foreign_survived": True,
        "reconciler_stats": {
            "last_run_at": "2026-12-22T00:00:00+00:00",
            "scanned": 1,
            "orphans_destroyed": 1,
        },
        "reconciler_stats_after_injection": True,
        "injected_remaining_after_cleanup": 0,
        "cleanup_errors": [],
    }


def test_valid_orphan_evidence_passes() -> None:
    assert validate_orphan_evidence(_valid_orphan_evidence()) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("orphan_container_id", ""),
        ("foreign_container_id", ""),
        ("orphan_run_id", ""),
        ("foreign_run_id", ""),
        ("orphan_initial_exists", False),
        ("foreign_initial_exists", False),
        ("expected_machine_id", ""),
        ("orphan_machine_id", "other-machine"),
        ("foreign_machine_id", ""),
        ("foreign_machine_id", EXPECTED_MACHINE_ID),
        ("orphan_destroyed", False),
        ("foreign_survived", False),
        ("reconciler_stats", None),
        ("reconciler_stats", {"last_run_at": "2026-12-22T00:00:00+00:00", "scanned": 1, "orphans_destroyed": 0}),
        ("reconciler_stats", {"last_run_at": "2026-12-22T00:00:00+00:00", "scanned": 0, "orphans_destroyed": 1}),
        ("reconciler_stats_after_injection", False),
        ("cleanup_errors", ["delete failed"]),
        ("injected_remaining_after_cleanup", 1),
        ("injected_remaining_after_cleanup", True),
    ],
    ids=(
        "missing-orphan-container-id",
        "missing-foreign-container-id",
        "missing-orphan-run-id",
        "missing-foreign-run-id",
        "orphan-not-initial",
        "foreign-not-initial",
        "missing-expected-machine-id",
        "orphan-machine-id-mismatch",
        "missing-foreign-machine-id",
        "foreign-machine-id-equals-deployment",
        "orphan-not-destroyed",
        "foreign-destroyed",
        "missing-reconciler-stats",
        "no-destroyed-orphan-in-stats",
        "no-scanned-workspace-in-stats",
        "stats-not-after-injection",
        "cleanup-errors",
        "injected-container-remains",
        "remaining-not-an-int",
    ),
)
def test_broken_orphan_evidence_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_orphan_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_orphan_evidence(broken)


def test_driver_orphan_label_vocabulary_matches_the_product_reconciler() -> None:
    from farna.core import workspace_labels as labels
    from farna.core.saq_worker import RUNNER_WORKSPACE_RECONCILE_STATS_KEY

    assert RUN_LABEL == labels.RUN_ID
    assert MACHINE_LABEL == labels.MACHINE_ID
    assert CREATED_AT_LABEL == labels.CREATED_AT
    assert RECONCILER_STATS_KEY == RUNNER_WORKSPACE_RECONCILE_STATS_KEY
    assert 300 < ORPHAN_AGE_SECONDS < 86400


def test_driver_enforcement_sidecar_vocabulary_and_image_pin_match_the_harness() -> None:
    from farna.core.runtime_provider.enforcement_sidecar import ENFORCEMENT_SIDECAR_ROLE as PRODUCT_ROLE
    from farna.core.runtime_provider.enforcement_sidecar import ENFORCEMENT_SIDECAR_ROLE_LABEL as PRODUCT_LABEL

    assert ENFORCEMENT_SIDECAR_ROLE_LABEL == PRODUCT_LABEL
    assert ENFORCEMENT_SIDECAR_ROLE == PRODUCT_ROLE
    assert SANDBOX_IMAGE == proof.BASH_IMAGE
    repo, _, digest = SANDBOX_IMAGE.partition("@sha256:")
    assert repo
    assert len(digest) == 64
    assert all(char in "0123456789abcdef" for char in digest)


class _FakeEventSubscriber:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = list(events)

    async def get(self) -> dict[str, Any] | None:
        if not self._events:
            return None
        return self._events.pop(0)


def test_workspace_observer_ignores_enforcement_sidecar_create_events() -> None:
    run_id = str(RUN_IDS[0])
    events = [
        {
            "Type": "container",
            "Action": "create",
            "Actor": {
                "Attributes": {
                    RUN_LABEL: run_id,
                    MACHINE_LABEL: EXPECTED_MACHINE_ID,
                    ENFORCEMENT_SIDECAR_ROLE_LABEL: ENFORCEMENT_SIDECAR_ROLE,
                }
            },
        },
        {
            "Type": "container",
            "Action": "create",
            "Actor": {"Attributes": {RUN_LABEL: run_id, MACHINE_LABEL: EXPECTED_MACHINE_ID}},
        },
    ]
    observer = WorkspaceObserver(docker=None, run_ids=(run_id,))  # type: ignore[arg-type]
    observer._subscriber = _FakeEventSubscriber(events)
    asyncio.run(observer._consume_events())
    assert observer.creates == {run_id: 1}
    assert observer.machine_ids_by_run == {run_id: [EXPECTED_MACHINE_ID]}


def test_wait_for_crash_workspace_skips_enforcement_sidecar() -> None:
    run_id = str(RUN_IDS[0])
    sidecar = SimpleNamespace(
        id="sidecar-id",
        _container={
            "Labels": {
                RUN_LABEL: run_id,
                MACHINE_LABEL: EXPECTED_MACHINE_ID,
                CREATED_AT_LABEL: "123456",
                ENFORCEMENT_SIDECAR_ROLE_LABEL: ENFORCEMENT_SIDECAR_ROLE,
            }
        },
    )
    workspace = SimpleNamespace(
        id="workspace-id",
        _container={
            "Labels": {
                RUN_LABEL: run_id,
                MACHINE_LABEL: EXPECTED_MACHINE_ID,
                CREATED_AT_LABEL: "123456",
            }
        },
    )

    class _ListingContainers:
        async def list(self, filters: str | None = None) -> list[Any]:
            return [sidecar, workspace]

    docker = SimpleNamespace(containers=_ListingContainers())
    container_id, labels, _ = asyncio.run(wait_for_crash_workspace(docker, run_id=run_id, expected_machine_id=EXPECTED_MACHINE_ID))
    assert container_id == "workspace-id"
    assert labels[RUN_LABEL] == run_id


class _FakeDockerError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"docker error {status}")
        self.status = status


class _FakeContainer:
    def __init__(self, containers: _FakeContainers, container_id: str, config: dict[str, Any], name: str) -> None:
        self._containers = containers
        self.id = container_id
        self.config = config
        self.name = name

    async def start(self) -> None:
        self._containers.running.add(self.id)

    async def delete(self, force: bool = False) -> None:
        self._containers.deleted.append(self.id)
        self._containers.by_id.pop(self.id, None)
        self._containers.running.discard(self.id)


class _FakeContainers:
    def __init__(self) -> None:
        self.by_id: dict[str, _FakeContainer] = {}
        self.running: set[str] = set()
        self.created: list[tuple[str, dict[str, Any], str | None]] = []
        self.deleted: list[str] = []
        self.fail_on_create_number: int | None = None
        self.list_error: Exception | None = None
        self._counter = 0

    async def create(self, config: dict[str, Any], *, name: str | None = None) -> _FakeContainer:
        self._counter += 1
        if self.fail_on_create_number == self._counter:
            raise RuntimeError("create failed")
        container_id = f"cid-{self._counter}"
        container = _FakeContainer(self, container_id, config, name or container_id)
        self.by_id[container_id] = container
        self.created.append((container_id, config, name))
        return container

    async def get(self, container_id: str) -> _FakeContainer:
        container = self.by_id.get(container_id)
        if container is None:
            raise _FakeDockerError(404)
        return container

    async def list(self, filters: str | None = None) -> list[_FakeContainer]:
        if self.list_error is not None:
            raise self.list_error
        parsed = json.loads(filters or "{}")
        label_filters = parsed.get("label") or []
        matches: list[_FakeContainer] = []
        for container_id in self.running:
            container = self.by_id[container_id]
            container_labels = container.config.get("Labels") or {}
            if all(str(container_labels.get(key, "")) == value for key, _, value in (item.partition("=") for item in label_filters)):
                matches.append(container)
        return matches


class _FakeDocker:
    def __init__(self) -> None:
        self.containers = _FakeContainers()


class _FakeRedis:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    async def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        if value is None:
            return None
        return value.encode("utf-8")


def test_inject_orphan_containers_creates_machine_scoped_and_foreign_containers() -> None:
    docker = _FakeDocker()
    evidence = asyncio.run(
        inject_orphan_containers(
            docker,
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
            machine_id=EXPECTED_MACHINE_ID,
            foreign_machine_id=FOREIGN_MACHINE_ID,
            created_at_epoch=123456,
            image="bash:5.2",
        )
    )
    assert evidence["orphan_initial_exists"] is True
    assert evidence["foreign_initial_exists"] is True
    assert evidence["orphan_machine_id"] == EXPECTED_MACHINE_ID
    assert evidence["foreign_machine_id"] == FOREIGN_MACHINE_ID
    assert len(docker.containers.created) == 2
    orphan_config = docker.containers.created[0][1]
    foreign_config = docker.containers.created[1][1]
    assert orphan_config["Image"] == "bash:5.2"
    assert orphan_config["Labels"] == {
        RUN_LABEL: "orphan-run",
        MACHINE_LABEL: EXPECTED_MACHINE_ID,
        CREATED_AT_LABEL: "123456",
    }
    assert foreign_config["Labels"] == {
        RUN_LABEL: "foreign-run",
        MACHINE_LABEL: FOREIGN_MACHINE_ID,
        CREATED_AT_LABEL: "123456",
    }
    assert set(docker.containers.running) == {
        evidence["orphan_container_id"],
        evidence["foreign_container_id"],
    }


def test_inject_orphan_containers_cleans_up_when_foreign_create_fails() -> None:
    docker = _FakeDocker()
    docker.containers.fail_on_create_number = 2
    with pytest.raises(RuntimeError, match="create failed"):
        asyncio.run(
            inject_orphan_containers(
                docker,
                orphan_run_id="orphan-run",
                foreign_run_id="foreign-run",
                machine_id=EXPECTED_MACHINE_ID,
                foreign_machine_id=FOREIGN_MACHINE_ID,
                created_at_epoch=123456,
                image="bash:5.2",
            )
        )
    assert docker.containers.deleted == ["cid-1"]
    assert not docker.containers.by_id


def _injected_fake() -> tuple[_FakeDocker, dict[str, Any]]:
    docker = _FakeDocker()
    injected = asyncio.run(
        inject_orphan_containers(
            docker,
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
            machine_id=EXPECTED_MACHINE_ID,
            foreign_machine_id=FOREIGN_MACHINE_ID,
            created_at_epoch=123456,
            image="bash:5.2",
        )
    )
    return docker, injected


def test_orphan_observation_records_destruction_foreign_survival_and_cleanup() -> None:
    docker, injected = _injected_fake()
    orphan_id = str(injected["orphan_container_id"])
    foreign_id = str(injected["foreign_container_id"])
    docker.containers.by_id.pop(orphan_id)
    docker.containers.running.discard(orphan_id)
    stats = {
        "last_run_at": "2999-01-01T00:00:00+00:00",
        "scanned": 1,
        "orphans_destroyed": 1,
    }
    redis = _FakeRedis({RECONCILER_STATS_KEY: json.dumps(stats)})
    observed = asyncio.run(
        observe_and_cleanup_orphans(
            docker,
            redis,
            orphan_id=orphan_id,
            foreign_id=foreign_id,
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
            not_before_epoch=0.0,
            deadline_seconds=0.0,
        )
    )
    assert observed["orphan_destroyed"] is True
    assert observed["foreign_survived"] is True
    assert observed["reconciler_stats_after_injection"] is True
    assert observed["reconciler_stats"] == stats
    assert observed["injected_remaining_after_cleanup"] == 0
    assert not observed["cleanup_errors"]
    assert docker.containers.deleted == [foreign_id]
    merged = {**injected, **observed, "expected_machine_id": EXPECTED_MACHINE_ID}
    assert validate_orphan_evidence(merged) is None


def test_orphan_observation_reports_undestroyed_orphan_and_still_cleans_up() -> None:
    docker, injected = _injected_fake()
    orphan_id = str(injected["orphan_container_id"])
    foreign_id = str(injected["foreign_container_id"])
    redis = _FakeRedis({})
    observed = asyncio.run(
        observe_and_cleanup_orphans(
            docker,
            redis,
            orphan_id=orphan_id,
            foreign_id=foreign_id,
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
            not_before_epoch=0.0,
            deadline_seconds=0.0,
        )
    )
    assert observed["orphan_destroyed"] is False
    assert observed["foreign_survived"] is True
    assert observed["injected_remaining_after_cleanup"] == 0
    assert set(docker.containers.deleted) == {orphan_id, foreign_id}
    merged = {**injected, **observed, "expected_machine_id": EXPECTED_MACHINE_ID}
    with pytest.raises(EvidenceError, match="did not destroy"):
        validate_orphan_evidence(merged)


def test_cleanup_injected_containers_reports_remaining_containers_when_list_fails() -> None:
    docker, injected = _injected_fake()
    docker.containers.list_error = RuntimeError("list failed")
    cleanup = asyncio.run(
        cleanup_injected_containers(
            docker,
            container_ids=[],
            run_ids=[str(injected["orphan_run_id"]), str(injected["foreign_run_id"])],
        )
    )
    assert cleanup["injected_remaining_after_cleanup"] == -1
    assert cleanup["cleanup_errors"] == ["list remaining: RuntimeError: list failed"]


def _valid_tls_evidence() -> dict[str, Any]:
    evidence = _valid_evidence()
    evidence["endpoint_mode"] = "tls"
    evidence["socket_proxy_denied_path"] = PROXY_DENIED_PROBE_PATH
    evidence["socket_proxy_denied_status"] = PROXY_DENIED_EXPECTED_STATUS
    evidence["tls"] = {
        "endpoint_mode": "mtls",
        "docker_host": DOCKER_TLS_ENDPOINT,
        "server_host": DOCKER_TLS_SERVICE,
        "server_port": 2376,
        "tls_verify_env": "1",
        "cert_path": DOCKER_TLS_MOUNT_PATH,
        "cert_files": {"ca.pem": True, "cert.pem": True, "key.pem": True},
        "verified_status": 200,
        "verified_version": "29.9.0",
        "no_client_cert_rejected": True,
        "no_client_cert_reason": "ClientOSError: [SSL: TLSV13_ALERT_CERTIFICATE_REQUIRED] tlsv13 alert certificate required",
        "untrusted_ca_rejected": True,
        "untrusted_ca_reason": "ClientConnectorCertificateError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
        "cleartext_rejected": True,
        "cleartext_reason": "status 400",
        "insecure_endpoint_escape_hatch_set": False,
    }
    return evidence


def test_valid_tls_evidence_passes() -> None:
    assert validate_tls_evidence(_valid_tls_evidence()) is None


def test_tls_evidence_requires_tls_endpoint_mode() -> None:
    broken = _mutate(_valid_tls_evidence(), "endpoint_mode", "socket_proxy")
    with pytest.raises(EvidenceError, match="endpoint_mode"):
        validate_tls_evidence(broken)


def test_tls_evidence_rejects_unverified_endpoint_or_cleartext() -> None:
    unverified = _valid_tls_evidence()
    unverified["tls"] = {**unverified["tls"], "verified_status": 500}
    with pytest.raises(EvidenceError, match="verified TLS"):
        validate_tls_evidence(unverified)
    cleartext = _valid_tls_evidence()
    cleartext["tls"] = {**cleartext["tls"], "cleartext_rejected": False}
    with pytest.raises(EvidenceError, match="cleartext"):
        validate_tls_evidence(cleartext)


def test_tls_evidence_rejects_missing_client_cert_or_insecure_escape_hatch() -> None:
    no_client = _valid_tls_evidence()
    no_client["tls"] = {**no_client["tls"], "no_client_cert_rejected": False}
    with pytest.raises(EvidenceError, match="without the chart-mounted client certificate"):
        validate_tls_evidence(no_client)
    insecure = _valid_tls_evidence()
    insecure["tls"] = {**insecure["tls"], "insecure_endpoint_escape_hatch_set": True}
    with pytest.raises(EvidenceError, match="ALLOW_INSECURE_ENDPOINT"):
        validate_tls_evidence(insecure)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("no_client_cert_reason", None, "not a string"),
        ("no_client_cert_reason", "client certificate required", "TLSV13_ALERT_CERTIFICATE_REQUIRED"),
        ("untrusted_ca_reason", None, "not a string"),
        ("untrusted_ca_reason", "certificate verify failed", "CERTIFICATE_VERIFY_FAILED"),
        ("cleartext_reason", None, "not a string"),
        ("cleartext_reason", "status 200", "status 400"),
        ("cleartext_reason", "status 401", "status 400"),
    ],
)
def test_tls_evidence_rejects_wrong_failure_reasons(field: str, value: Any, match: str) -> None:
    broken = _valid_tls_evidence()
    broken["tls"] = {**broken["tls"], field: value}
    with pytest.raises(EvidenceError, match=match):
        validate_tls_evidence(broken)


def test_render_dind_tls_manifest_is_tls_only_and_mounts_the_server_secret() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dind_tls_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE)) if isinstance(doc, dict)]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    services = [doc for doc in docs if doc.get("kind") == "Service"]
    assert len(deployments) == 1
    assert len(services) == 2
    pod_spec = deployments[0]["spec"]["template"]["spec"]
    containers = {container["name"]: container for container in pod_spec["containers"]}
    assert set(containers) == {"dind"}
    dind = containers["dind"]
    assert "--tlsverify" in dind["args"]
    assert "--host=tcp://0.0.0.0:2376" in dind["args"]
    assert "--host=unix:///shared/docker.sock" in dind["args"]
    assert not any("2375" in str(arg) for arg in dind["args"])
    ports = dind["ports"]
    assert [port["containerPort"] for port in ports] == [2376]
    mounts = {mount["name"]: mount for mount in dind["volumeMounts"]}
    assert mounts["docker-tls-server"]["mountPath"] == "/certs"
    assert mounts["docker-tls-server"]["readOnly"] is True
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes["docker-tls-server"]["secret"]["secretName"] == "docker-tls-server"
    dind_service = next(service for service in services if service["metadata"]["namespace"] == DIND_NAMESPACE)
    alias_service = next(service for service in services if service["metadata"]["namespace"] == APP_NAMESPACE)
    assert dind_service["spec"]["ports"][0]["port"] == 2376
    assert alias_service["spec"]["externalName"] == f"{DOCKER_TLS_SERVICE}.{DIND_NAMESPACE}.svc.cluster.local"


def test_tls_extensions_and_commands_use_server_sans_and_client_auth(tmp_path: Path) -> None:
    server_ext = render_tls_extensions(DOCKER_TLS_SERVICE, DIND_NAMESPACE, usage="server")
    client_ext = render_tls_extensions(DOCKER_TLS_SERVICE, DIND_NAMESPACE, usage="client")
    assert "extendedKeyUsage = serverAuth" in server_ext
    assert f"DNS:{DOCKER_TLS_SERVICE}.{DIND_NAMESPACE}.svc.cluster.local" in server_ext
    assert "IP:127.0.0.1" in server_ext
    assert "extendedKeyUsage = clientAuth" in client_ext
    assert "serverAuth" not in client_ext
    commands = tls_cert_commands(tmp_path)
    assert len(commands) == 5
    assert all(command[0] == "openssl" for command in commands)
    assert sum(1 for command in commands if "-x509" in command) == 1
    assert sum(1 for command in commands if "x509" in command and "-req" in command) == 2
    ca_command = next(command for command in commands if "-x509" in command)
    assert "basicConstraints=critical,CA:TRUE" in ca_command
    assert "keyUsage=critical,keyCertSign,cRLSign" in ca_command
    with pytest.raises(HarnessError, match="unsupported TLS certificate usage"):
        render_tls_extensions(DOCKER_TLS_SERVICE, DIND_NAMESPACE, usage="bogus")


def _tls_pod(component: str, *, env_override: dict[str, str] | None = None, secret_name: str = DOCKER_TLS_SECRET) -> dict[str, Any]:
    env = {
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": DOCKER_TLS_MOUNT_PATH,
    }
    if env_override:
        env.update(env_override)
    return {
        "metadata": {"name": f"farna-control-{component}-pod"},
        "spec": {
            "nodeName": "worker-1",
            "containers": [
                {
                    "name": component,
                    "env": [{"name": name, "value": value} for name, value in env.items()],
                    "volumeMounts": [{"name": "docker-tls", "mountPath": DOCKER_TLS_MOUNT_PATH, "readOnly": True}],
                }
            ],
            "volumes": [
                {
                    "name": "docker-tls",
                    "secret": {
                        "secretName": secret_name,
                        "items": [
                            {"key": "ca.pem", "path": "ca.pem"},
                            {"key": "cert.pem", "path": "cert.pem"},
                            {"key": "key.pem", "path": "key.pem"},
                        ],
                    },
                }
            ],
        },
    }


def test_validate_tls_pod_spec_accepts_chart_tls_contract() -> None:
    evidence = validate_tls_pod_spec("saq-runner", _tls_pod("saq-runner"))
    assert evidence["component"] == "saq-runner"
    assert evidence["docker_tls_verify"] == "1"
    assert evidence["docker_cert_path"] == DOCKER_TLS_MOUNT_PATH
    assert evidence["secret_name"] == DOCKER_TLS_SECRET
    assert evidence["read_only"] is True
    assert evidence["secret_items"] == {"ca.pem": "ca.pem", "cert.pem": "cert.pem", "key.pem": "key.pem"}


@pytest.mark.parametrize(
    ("pod", "match"),
    [
        (_tls_pod("backend", env_override={"DOCKER_TLS_VERIFY": "0"}), "DOCKER_TLS_VERIFY"),
        (_tls_pod("backend", env_override={"DOCKER_CERT_PATH": "/wrong"}), "DOCKER_CERT_PATH"),
        (_tls_pod("backend", env_override={"FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT": "true"}), "ALLOW_INSECURE_ENDPOINT"),
        (_tls_pod("backend", secret_name="wrong-secret"), "docker-tls secret"),
    ],
)
def test_validate_tls_pod_spec_rejects_broken_chart_delivery(pod: dict[str, Any], match: str) -> None:
    with pytest.raises(HarnessError, match=match):
        validate_tls_pod_spec("backend", pod)


def test_render_chart_values_tls_mode_uses_tls_endpoint_without_insecure_escape_hatch() -> None:
    rendered = render_chart_values(
        namespace=APP_NAMESPACE,
        images=ChartImages(
            backend_repository="example/backend",
            backend_tag="proof",
            frontend_repository="example/frontend",
            frontend_tag="proof",
        ),
        secrets=ChartSecrets(
            db_password="db-password",
            secret_key="s" * 40,
            fernet_key="f" * 44,
            saq_password="saq-password",
        ),
        admin_users="admin@proof.test:proof-password",
        docker_tls=True,
    )
    values = yaml.safe_load(rendered)
    assert values["docker"]["tls"]["enabled"] is True
    assert values["docker"]["tls"]["existingSecret"] == DOCKER_TLS_SECRET
    assert values["docker"]["tls"]["mountPath"] == DOCKER_TLS_MOUNT_PATH
    for section in ("backend", "saqRunner", "saqSystem"):
        env = values[section]["env"]
        assert env["FARNA_CONTROL_DOCKER_HOST"] == DOCKER_TLS_ENDPOINT
        assert "FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT" not in env


def _valid_crash_evidence() -> dict[str, Any]:
    return {
        "crash_run_id": "crash-run",
        "crash_org_id": "crash-org",
        "crash_workspace_container_id": "cid-crash",
        "crash_machine_id": EXPECTED_MACHINE_ID,
        "crash_expected_machine_id": EXPECTED_MACHINE_ID,
        "crash_foreign_container_id": "cid-foreign",
        "crash_foreign_run_id": "foreign-run",
        "crash_foreign_machine_id": FOREIGN_MACHINE_ID,
        "crash_worker_id": "worker-a",
        "crash_worker_hostname": "farna-control-saq-runner-a",
        "crash_killed_pod": "farna-control-saq-runner-a",
        "crash_pod_deleted": True,
        "crash_orphan_initial_exists": True,
        "crash_abandoned_after_kill": True,
        "crash_foreign_initial_exists": True,
        "crash_orphan_destroyed": True,
        "crash_foreign_survived": True,
        "crash_reconciler_stats_after_terminalize": True,
        "crash_run_api_keys_revoked_by_harness": 1,
        "crash_reconciler_stats": {
            "last_run_at": "2026-12-23T00:00:00+00:00",
            "scanned": 2,
            "orphans_destroyed": 1,
        },
        "crash_orphan_age_at_reclamation_seconds": float(ORPHAN_GRACE_SECONDS + 5),
        "crash_cleanup_errors": [],
        "crash_injected_remaining_after_cleanup": 0,
    }


def test_valid_crash_evidence_passes() -> None:
    assert validate_crash_evidence(_valid_crash_evidence()) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("crash_run_id", ""),
        ("crash_org_id", ""),
        ("crash_workspace_container_id", ""),
        ("crash_machine_id", "other-machine"),
        ("crash_foreign_machine_id", EXPECTED_MACHINE_ID),
        ("crash_worker_hostname", "other-pod"),
        ("crash_pod_deleted", False),
        ("crash_orphan_initial_exists", False),
        ("crash_abandoned_after_kill", False),
        ("crash_foreign_initial_exists", False),
        ("crash_orphan_destroyed", False),
        ("crash_foreign_survived", False),
        ("crash_reconciler_stats_after_terminalize", False),
        ("crash_reconciler_stats", None),
        ("crash_reconciler_stats", {"last_run_at": "2026-12-23T00:00:00+00:00", "scanned": 1, "orphans_destroyed": 0}),
        ("crash_orphan_age_at_reclamation_seconds", float(ORPHAN_GRACE_SECONDS - 1)),
        ("crash_orphan_age_at_reclamation_seconds", "305"),
        ("crash_run_api_keys_revoked_by_harness", -1),
        ("crash_run_api_keys_revoked_by_harness", True),
        ("crash_cleanup_errors", ["delete failed"]),
        ("crash_injected_remaining_after_cleanup", 1),
    ],
    ids=(
        "missing-run-id",
        "missing-org-id",
        "missing-container-id",
        "machine-id-mismatch",
        "foreign-machine-id-is-deployment-id",
        "hostname-differs-from-killed-pod",
        "pod-not-deleted",
        "workspace-not-observed",
        "workspace-not-abandoned",
        "foreign-not-observed",
        "orphan-not-destroyed",
        "foreign-destroyed",
        "stats-not-after-terminalize",
        "missing-stats",
        "no-destroyed-orphan-in-stats",
        "reclaimed-before-grace-age",
        "non-numeric-reclamation-age",
        "negative-revoked-api-key-count",
        "boolean-revoked-api-key-count",
        "cleanup-errors",
        "crash-containers-remain",
    ),
)
def test_broken_crash_evidence_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_crash_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_crash_evidence(broken)


def test_crash_evidence_rejects_zero_revoked_api_keys() -> None:
    broken = _mutate(_valid_crash_evidence(), "crash_run_api_keys_revoked_by_harness", 0)
    with pytest.raises(EvidenceError, match="at least 1"):
        validate_crash_evidence(broken)


def test_parse_args_supports_socket_proxy_default_and_tls_mode() -> None:
    default = parse_args([])
    assert default.mode == "socket-proxy"
    tls = parse_args(["--mode", "tls"])
    assert tls.mode == "tls"
    distinct_mode = parse_args(["--mode", "distinct-engines"])
    assert distinct_mode.mode == "distinct-engines"
    assert CRASH_EVIDENCE_PREFIX.startswith("HELM_RUNNER_CRASH_")


def _valid_distinct_evidence() -> dict[str, Any]:
    evidence = _valid_evidence()
    evidence.update(
        {
            "endpoint_mode": DISTINCT_ENDPOINT_MODE,
            "engine_endpoints": {
                "a": "tcp://docker-socket-proxy-a:2375",
                "b": "tcp://docker-socket-proxy-b:2375",
            },
            "engine_creates": {
                "a": {RUN_IDS[0]: 1, RUN_IDS[1]: 1, RUN_IDS[2]: 0, RUN_IDS[3]: 0},
                "b": {RUN_IDS[0]: 0, RUN_IDS[1]: 0, RUN_IDS[2]: 1, RUN_IDS[3]: 1},
            },
            "engine_runs": {"a": [RUN_IDS[0], RUN_IDS[1]], "b": [RUN_IDS[2], RUN_IDS[3]]},
            "workspace_engine_by_run": {
                RUN_IDS[0]: ["a"],
                RUN_IDS[1]: ["a"],
                RUN_IDS[2]: ["b"],
                RUN_IDS[3]: ["b"],
            },
            "engine_machine_ids": {"a": [EXPECTED_MACHINE_ID], "b": [EXPECTED_MACHINE_ID]},
            "remaining_workspace_containers_by_engine": {"a": 0, "b": 0},
            "socket_proxy_denied_path_b": PROXY_DENIED_PROBE_PATH,
            "socket_proxy_denied_status_b": PROXY_DENIED_EXPECTED_STATUS,
            "reset_capacity_attempts": 0,
            "reset_error_codes": [],
            "runs_claimed_more_than_once": 0,
            "claim_counts": dict.fromkeys(RUN_IDS, 1),
        }
    )
    return evidence


def test_valid_distinct_engines_evidence_passes() -> None:
    assert validate_distinct_engines_evidence(_valid_distinct_evidence()) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("endpoint_mode", "socket_proxy"),
        ("socket_proxy_denied_status", 200),
        ("socket_proxy_denied_status_b", 200),
        ("socket_proxy_denied_status_b", "403"),
        ("socket_proxy_denied_path_b", "/volumes"),
        ("engine_endpoints", {"a": "tcp://docker-socket-proxy-a:2375"}),
        ("engine_endpoints", {"a": "tcp://same:2375", "b": "tcp://same:2375"}),
        ("engine_endpoints", {"a": "", "b": "tcp://docker-socket-proxy-b:2375"}),
        ("engine_creates", {"a": {RUN_IDS[0]: 1, RUN_IDS[1]: 1, RUN_IDS[2]: 0}, "b": {RUN_IDS[0]: 0, RUN_IDS[1]: 0, RUN_IDS[2]: 1, RUN_IDS[3]: 1}}),
        ("engine_creates", {"a": {RUN_IDS[0]: 2, RUN_IDS[1]: 1, RUN_IDS[2]: 0, RUN_IDS[3]: 0}, "b": {RUN_IDS[0]: 0, RUN_IDS[1]: 0, RUN_IDS[2]: 1, RUN_IDS[3]: 1}}),
        ("engine_creates", {"a": {RUN_IDS[0]: 1, RUN_IDS[1]: 1, RUN_IDS[2]: 0, RUN_IDS[3]: 0}, "b": {RUN_IDS[0]: 1, RUN_IDS[1]: 0, RUN_IDS[2]: 1, RUN_IDS[3]: 1}}),
        ("engine_runs", {"a": [RUN_IDS[0], RUN_IDS[1]], "b": [RUN_IDS[0], RUN_IDS[2], RUN_IDS[3]]}),
        ("engine_runs", {"a": [RUN_IDS[0], RUN_IDS[1], RUN_IDS[2], RUN_IDS[3]], "b": []}),
        ("engine_runs", {"a": [RUN_IDS[0], RUN_IDS[1], RUN_IDS[2]], "b": [RUN_IDS[3]]}),
        ("workspace_engine_by_run", {RUN_IDS[0]: ["a", "b"], RUN_IDS[1]: ["a"], RUN_IDS[2]: ["b"], RUN_IDS[3]: ["b"]}),
        ("workspace_engine_by_run", {RUN_IDS[0]: ["a"], RUN_IDS[1]: ["a"], RUN_IDS[2]: ["b"]}),
        ("engine_machine_ids", {"a": [EXPECTED_MACHINE_ID], "b": ["other-engine"]}),
        ("remaining_workspace_containers_by_engine", {"a": 0, "b": 1}),
        ("remaining_workspace_containers_by_engine", {"a": 0}),
    ],
    ids=(
        "endpoint-mode-not-distinct",
        "primary-proxy-denied-status-not-403",
        "peer-proxy-denied-status-not-403",
        "peer-proxy-denied-status-wrong-type",
        "peer-proxy-denied-path-mismatch",
        "engine-endpoints-missing-peer",
        "engine-endpoints-identical",
        "engine-endpoints-empty-primary",
        "engine-creates-missing-run",
        "engine-creates-multiple-primary",
        "engine-creates-shared-run",
        "engine-runs-overlap",
        "engine-runs-peer-empty",
        "engine-runs-uneven-split",
        "workspace-engine-by-run-multiple-owners",
        "workspace-engine-by-run-missing-run",
        "engine-machine-ids-mismatch",
        "remaining-containers-on-peer",
        "remaining-containers-missing-engine",
    ),
)
def test_broken_distinct_engines_evidence_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_distinct_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_distinct_engines_evidence(broken)


def _valid_peer_orphan_evidence() -> dict[str, Any]:
    return {
        "orphan_container_id": "peer-orphan",
        "foreign_container_id": "peer-foreign",
        "orphan_run_id": "peer-orphan-run",
        "foreign_run_id": "peer-foreign-run",
        "orphan_initial_exists": True,
        "foreign_initial_exists": True,
        "expected_machine_id": EXPECTED_MACHINE_ID,
        "orphan_machine_id": EXPECTED_MACHINE_ID,
        "foreign_machine_id": FOREIGN_MACHINE_ID,
        "peer_orphan_survived": True,
        "peer_foreign_survived": True,
        "peer_remaining_after_cleanup": 0,
        "peer_cleanup_errors": [],
    }


def test_valid_peer_orphan_evidence_passes() -> None:
    assert validate_peer_orphan_evidence(_valid_peer_orphan_evidence()) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("orphan_container_id", ""),
        ("foreign_container_id", ""),
        ("orphan_run_id", ""),
        ("foreign_run_id", ""),
        ("expected_machine_id", ""),
        ("orphan_machine_id", "other-machine"),
        ("foreign_machine_id", EXPECTED_MACHINE_ID),
        ("orphan_initial_exists", False),
        ("foreign_initial_exists", False),
        ("peer_orphan_survived", False),
        ("peer_foreign_survived", False),
        ("peer_remaining_after_cleanup", 1),
        ("peer_remaining_after_cleanup", True),
        ("peer_cleanup_errors", ["delete failed"]),
    ],
    ids=(
        "missing-orphan-container-id",
        "missing-foreign-container-id",
        "missing-orphan-run-id",
        "missing-foreign-run-id",
        "missing-expected-machine-id",
        "orphan-machine-id-mismatch",
        "foreign-machine-id-equals-deployment",
        "orphan-not-initial",
        "foreign-not-initial",
        "peer-orphan-not-survived",
        "peer-foreign-not-survived",
        "peer-container-remains",
        "peer-remaining-not-int",
        "peer-cleanup-errors",
    ),
)
def test_broken_peer_orphan_evidence_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_peer_orphan_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_peer_orphan_evidence(broken)


def test_peer_orphan_observation_reports_survival_and_cleans_up() -> None:
    docker, injected = _injected_fake()
    evidence = asyncio.run(
        observe_peer_orphans_and_cleanup(
            docker,
            orphan_id=str(injected["orphan_container_id"]),
            foreign_id=str(injected["foreign_container_id"]),
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
        )
    )
    assert evidence["peer_orphan_survived"] is True
    assert evidence["peer_foreign_survived"] is True
    assert evidence["peer_remaining_after_cleanup"] == 0
    assert not evidence["peer_cleanup_errors"]
    assert not docker.containers.by_id


def test_peer_orphan_observation_reports_deleted_peer_orphan() -> None:
    docker, injected = _injected_fake()
    orphan_id = str(injected["orphan_container_id"])
    foreign_id = str(injected["foreign_container_id"])

    async def delete_orphan() -> None:
        container = await docker.containers.get(orphan_id)
        await container.delete(force=True)

    asyncio.run(delete_orphan())
    evidence = asyncio.run(
        observe_peer_orphans_and_cleanup(
            docker,
            orphan_id=orphan_id,
            foreign_id=foreign_id,
            orphan_run_id="orphan-run",
            foreign_run_id="foreign-run",
        )
    )
    assert evidence["peer_orphan_survived"] is False
    assert evidence["peer_foreign_survived"] is True
    assert evidence["peer_remaining_after_cleanup"] == 0
    assert not evidence["peer_cleanup_errors"]


def test_render_dind_manifest_supports_distinct_engine_and_service_names() -> None:
    docs = [
        doc
        for doc in yaml.safe_load_all(
            render_dind_manifest(
                DIND_NAMESPACE,
                app_namespace=APP_NAMESPACE,
                engine_name="docker-engine-a",
                service_name="docker-socket-proxy-a",
            )
        )
        if isinstance(doc, dict)
    ]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    services = [doc for doc in docs if doc.get("kind") == "Service"]
    assert len(deployments) == 1
    assert deployments[0]["metadata"]["name"] == "docker-engine-a"
    assert deployments[0]["spec"]["template"]["metadata"]["labels"]["app"] == "docker-engine-a"
    assert len(services) == 2
    dind_service = next(doc for doc in services if doc["metadata"]["namespace"] == DIND_NAMESPACE)
    alias_service = next(doc for doc in services if doc["metadata"]["namespace"] == APP_NAMESPACE)
    assert dind_service["metadata"]["name"] == "docker-socket-proxy-a"
    assert dind_service["spec"]["selector"]["app"] == "docker-engine-a"
    assert alias_service["metadata"]["name"] == "docker-socket-proxy-a"
    assert alias_service["spec"]["type"] == "ExternalName"
    assert alias_service["spec"]["externalName"] == f"docker-socket-proxy-a.{DIND_NAMESPACE}.svc.cluster.local"


def test_chart_values_render_distinct_engines_primary_and_runner_only_secondary() -> None:
    primary = yaml.safe_load(
        render_chart_values(
            namespace=APP_NAMESPACE,
            images=ChartImages(
                backend_repository="farna-helm-runner-proof/backend",
                backend_tag="proof",
                frontend_repository="farna-helm-runner-proof/frontend",
                frontend_tag="proof",
            ),
            secrets=ChartSecrets(
                db_password="db-password",
                secret_key="s" * 40,
                fernet_key="f" * 44,
                saq_password="saq-password",
            ),
            admin_users="admin@proof.test:proof-password",
            runner=RunnerChartOptions(
                replica_count=1,
                machine_id=MACHINE_ID,
                docker_host_override=distinct.DOCKER_HOST_PROXY,
                extra_backend_env={distinct.PEER_DOCKER_HOST_ENV: distinct.PEER_ENGINE_ENDPOINT},
                worker_concurrency="1",
                node_selector={"kubernetes.io/hostname": "worker1"},
            ),
        )
    )
    secondary = yaml.safe_load(
        render_chart_values(
            namespace=APP_NAMESPACE,
            images=ChartImages(
                backend_repository="farna-helm-runner-proof/backend",
                backend_tag="proof",
                frontend_repository="farna-helm-runner-proof/frontend",
                frontend_tag="proof",
            ),
            secrets=ChartSecrets(
                db_password="db-password",
                secret_key="s" * 40,
                fernet_key="f" * 44,
                saq_password="saq-password",
            ),
            admin_users="",
            runner=RunnerChartOptions(
                replica_count=1,
                machine_id=MACHINE_ID,
                docker_host_override=distinct.DOCKER_HOST_PROXY,
                saq_runner_only=True,
                worker_concurrency="1",
                node_selector={"kubernetes.io/hostname": "worker2"},
            ),
        )
    )
    assert "saqRunnerOnly" not in primary
    assert primary["saqRunner"]["replicaCount"] == 1
    assert primary["saqRunner"]["env"]["FARNA_CONTROL_DOCKER_HOST"] == distinct.DOCKER_HOST_PROXY
    assert primary["saqRunner"]["env"]["FARNA_CONTROL_RUNNER_MACHINE_ID"] == MACHINE_ID
    assert primary["saqRunner"]["env"]["SAQ_WORKER_CONCURRENCY"] == "1"
    assert primary["saqRunner"]["nodeSelector"] == {"kubernetes.io/hostname": "worker1"}
    assert primary["backend"]["env"][distinct.PEER_DOCKER_HOST_ENV] == distinct.PEER_ENGINE_ENDPOINT
    assert secondary["saqRunnerOnly"] is True
    assert secondary["saqRunner"]["replicaCount"] == 1
    assert secondary["saqRunner"]["env"]["FARNA_CONTROL_DOCKER_HOST"] == distinct.DOCKER_HOST_PROXY
    assert secondary["saqRunner"]["env"]["FARNA_CONTROL_RUNNER_MACHINE_ID"] == MACHINE_ID
    assert secondary["saqRunner"]["env"]["SAQ_WORKER_CONCURRENCY"] == "1"
    assert secondary["saqRunner"]["nodeSelector"] == {"kubernetes.io/hostname": "worker2"}
    assert secondary["migration"]["enabled"] is False


async def _start_json_server(body: str, seen: list[str]) -> tuple[asyncio.Server, int]:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line = await reader.readline()
        seen.append(request_line.decode("utf-8", errors="replace").split(" ")[1])
        while True:
            line = await reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
        payload = body.encode("utf-8")
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    assert server.sockets is not None
    port = int(server.sockets[0].getsockname()[1])
    return server, port


def test_probe_engine_identity_reads_engine_id_from_info() -> None:
    async def run() -> tuple[dict[str, Any], list[str]]:
        seen: list[str] = []
        server, port = await _start_json_server(json.dumps({"ID": "engine-a-id", "ServerVersion": "28.5.2", "Name": "engine-a"}), seen)
        try:
            evidence = await probe_engine_identity(f"tcp://127.0.0.1:{port}")
        finally:
            server.close()
            await server.wait_closed()
        return evidence, seen

    evidence, seen = asyncio.run(run())
    assert evidence["engine_id"] == "engine-a-id"
    assert evidence["server_version"] == "28.5.2"
    assert evidence["name"] == "engine-a"
    assert seen == ["/info"]


def test_probe_engine_identity_rejects_non_tcp_endpoint() -> None:
    with pytest.raises(EvidenceError, match="tcp://"):
        asyncio.run(probe_engine_identity("unix:///var/run/docker.sock"))


def test_distinct_cleanup_runs_docker_rm_on_the_engine_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="cleanup-cluster", context="kind-cleanup-cluster")
    calls: list[tuple[str, list[str]]] = []

    def fake_kube(name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, list(args)))
        return subprocess.CompletedProcess(["kubectl", *args], 0, b"", b"")

    monkeypatch.setattr(harness, "kube", fake_kube)
    error = host_helpers.cleanup_engine_containers(harness, distinct.DIND_NAMESPACE_B, "engine-b-pod", ["cid-1", "", "cid-2"])
    assert error is None
    assert len(calls) == 1
    assert calls[0][0] == "cleanup-engine-containers"
    assert calls[0][1][1] == distinct.DIND_NAMESPACE_B
    assert "engine-b-pod" in calls[0][1]
    assert calls[0][1][-5:] == ["docker", "rm", "-f", "cid-1", "cid-2"]
    assert "cid-2" in calls[0][1]


def test_distinct_cleanup_failure_is_logged_and_returned(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    harness = RunnerReplicaHarness(cluster="cleanup-fail-cluster", context="kind-cleanup-fail-cluster")
    harness._redactions.add("top-secret")

    def failing_kube(name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise HarnessError(f"docker rm failed for top-secret on {name}")

    monkeypatch.setattr(harness, "kube", failing_kube)
    error = host_helpers.cleanup_engine_containers(harness, distinct.DIND_NAMESPACE_B, "engine-b-pod", ["cid-1"])
    assert error is not None
    assert "docker rm failed" in error
    assert "top-secret" not in error
    assert "docker rm failed" in capsys.readouterr().err


def test_distinct_finalize_records_cleanup_failure_and_fails_proof(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    harness = RunnerReplicaHarness(cluster="cleanup-finalize-cluster", context="kind-cleanup-finalize-cluster")

    def failing_kube(name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise HarnessError("docker rm failed")

    monkeypatch.setattr(harness, "kube", failing_kube)
    matrix: dict[str, Any] = {"passed": True}
    distinct._finalize_distinct(
        harness,
        matrix,
        tmp_path / "evidence",
        temp_dir=tmp_path / "temp",
        cleanup_targets=[(distinct.DIND_NAMESPACE_B, "engine-b-pod", ["cid-1"])],
        started=0.0,
    )
    assert matrix["passed"] is False
    assert "docker rm failed" in matrix["error"]
    assert len(matrix["cleanup_errors"]) == 1
    written = json.loads((tmp_path / "evidence" / "matrix.json").read_text(encoding="utf-8"))
    assert written["passed"] is False
    assert len(written["cleanup_errors"]) == 1


def _placement_harness(monkeypatch: pytest.MonkeyPatch, primary_components: list[str] | None = None) -> RunnerReplicaHarness:
    harness = RunnerReplicaHarness(cluster="placement-distinct", context="kind-placement-distinct")
    components = primary_components or list(distinct.PRIMARY_DEPLOYMENT_COMPONENTS)

    def pod(name: str, node: str, release: str, component: str = "saq-runner") -> dict[str, Any]:
        env = (
            [
                {"name": "FARNA_CONTROL_DOCKER_HOST", "value": distinct.DOCKER_HOST_PROXY},
                {"name": "FARNA_CONTROL_RUNNER_MACHINE_ID", "value": MACHINE_ID},
            ]
            if component == "saq-runner"
            else []
        )
        return {
            "metadata": {
                "name": name,
                "labels": {
                    "app.kubernetes.io/instance": release,
                    "app.kubernetes.io/component": component,
                },
            },
            "spec": {"nodeName": node, "containers": [{"name": component, "env": env}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
        }

    def fake_kube_text(name: str, *args: str, **kwargs: Any) -> str:
        namespace = args[args.index("-n") + 1]
        resource = args[args.index("get") + 1]
        selector = args[args.index("-l") + 1] if "-l" in args else ""
        if resource == "pods":
            if namespace == APP_NAMESPACE and "component=saq-runner" in selector:
                return json.dumps({"items": [pod("primary-runner", "worker", distinct.PRIMARY_RELEASE)]})
            if namespace == APP_NAMESPACE and "component=saq-system" in selector:
                return json.dumps({"items": [pod("primary-system", "worker", distinct.PRIMARY_RELEASE, "saq-system")]})
            if namespace == distinct.SECONDARY_NAMESPACE and "component=saq-runner" in selector:
                return json.dumps({"items": [pod("secondary-runner", "worker2", distinct.SECONDARY_RELEASE)]})
            if namespace == distinct.SECONDARY_NAMESPACE and "component=saq-system" in selector:
                return json.dumps({"items": []})
            if namespace == distinct.SECONDARY_NAMESPACE:
                return json.dumps({"items": [pod("secondary-runner", "worker2", distinct.SECONDARY_RELEASE)]})
        if resource == "deployments":
            if namespace == distinct.SECONDARY_NAMESPACE:
                return json.dumps({"items": [{"metadata": {"name": distinct.SECONDARY_DEPLOYMENT}}]})
            if namespace == APP_NAMESPACE:
                return json.dumps({"items": [{"metadata": {"labels": {"app.kubernetes.io/component": component}}} for component in components]})
        raise AssertionError(f"unexpected kube query {args}")

    monkeypatch.setattr(harness, "kube_text", fake_kube_text)
    return harness


def test_distinct_placement_asserts_primary_release_components(monkeypatch: pytest.MonkeyPatch) -> None:
    placement = distinct._placement(_placement_harness(monkeypatch))
    assert placement["primary_release_components"] == distinct.PRIMARY_DEPLOYMENT_COMPONENTS
    assert placement["secondary_release_deployments"] == [distinct.SECONDARY_DEPLOYMENT]


def test_distinct_placement_rejects_unexpected_primary_components(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(HarnessError, match="primary release deployments were"):
        distinct._placement(_placement_harness(monkeypatch, ["backend", "frontend", "saq-runner"]))


def _separate_host_a() -> separate.HostEndpoint:
    return separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=2222, address="10.0.0.10", repo_root="/home/dev/Farna")


def _separate_host_b() -> separate.HostEndpoint:
    return separate.build_host_endpoint("b", "dev@host-b.example", ssh_port=22, address="10.0.0.11", repo_root="/home/dev/Farna")


def _separate_plan() -> separate.SeparateHostsPlan:
    return separate.build_separate_hosts_plan(_separate_host_a(), _separate_host_b(), "helm-runner-separate-proof")


def _separate_identity(label: str, *, machine_id: str, docker_daemon_id: str) -> separate.HostIdentity:
    return separate.HostIdentity(label=label, address="10.0.0.10" if label == "a" else "10.0.0.11", hostname=f"host-{label}", machine_id=machine_id, docker_daemon_id=docker_daemon_id)


def _valid_separate_hosts_matrix() -> dict[str, Any]:
    plan = _separate_plan()
    driver = _valid_distinct_evidence()
    driver["engine_endpoints"] = {"a": separate.DOCKER_HOST_PROXY, "b": plan.peer_docker_endpoint()}
    return {
        "shape": separate.SHAPE,
        "mode": separate.MODE,
        "passed": True,
        "cluster_a": plan.cluster_a,
        "cluster_b": plan.cluster_b,
        "hosts": {
            "a": {
                "label": "a",
                "address": plan.host_a.address,
                "endpoint": plan.host_a.target,
                "hostname": "host-a",
                "machine_id": "mid-a",
                "docker_daemon_id": "docker-a",
                "cluster": plan.cluster_a,
                "repo_root": plan.host_a.repo_root,
            },
            "b": {
                "label": "b",
                "address": plan.host_b.address,
                "endpoint": plan.host_b.target,
                "hostname": "host-b",
                "machine_id": "mid-b",
                "docker_daemon_id": "docker-b",
                "cluster": plan.cluster_b,
                "repo_root": plan.host_b.repo_root,
            },
        },
        "host_identities_distinct": True,
        "engine_ids": {"a": "engine-a", "b": "engine-b"},
        "engine_placement": {
            "a": {"host": "a", "cluster": plan.cluster_a, "engine_id": "engine-a", "proxy_endpoint": separate.DOCKER_HOST_PROXY},
            "b": {"host": "b", "cluster": plan.cluster_b, "engine_id": "engine-b", "proxy_endpoint": separate.DOCKER_HOST_PROXY},
        },
        "runner_engine_probes": {
            "a": {"docker_host": separate.DOCKER_HOST_PROXY, "engine_id": "engine-a"},
            "b": {"docker_host": separate.DOCKER_HOST_PROXY, "engine_id": "engine-b"},
        },
        "runner_hosts_by_release": {separate.PRIMARY_RELEASE: "a", separate.SECONDARY_RELEASE: "b"},
        "runner_machine_ids": {separate.PRIMARY_RELEASE: EXPECTED_MACHINE_ID, separate.SECONDARY_RELEASE: EXPECTED_MACHINE_ID},
        "runner_docker_hosts": {separate.PRIMARY_RELEASE: separate.DOCKER_HOST_PROXY, separate.SECONDARY_RELEASE: separate.DOCKER_HOST_PROXY},
        "runner_pods": {separate.PRIMARY_RELEASE: "primary-runner-pod", separate.SECONDARY_RELEASE: "secondary-runner-pod"},
        "secondary_release_pods": ["saq-runner"],
        "secondary_release_deployments": [separate.SECONDARY_DEPLOYMENT],
        "primary_release_components": list(separate.PRIMARY_DEPLOYMENT_COMPONENTS),
        "peer_docker_endpoint": plan.peer_docker_endpoint(),
        "shared_dependency_endpoints": {"postgres": plan.postgres_endpoint(), "redis": plan.redis_endpoint()},
        "cluster_nodes": {
            "a": sorted([f"{plan.cluster_a}-control-plane", f"{plan.cluster_a}-worker"]),
            "b": sorted([f"{plan.cluster_b}-control-plane", f"{plan.cluster_b}-worker"]),
        },
        "worker_nodes": {"a": [f"{plan.cluster_a}-worker"], "b": [f"{plan.cluster_b}-worker"]},
        "runner_pod_nodes": {"a": f"{plan.cluster_a}-worker", "b": f"{plan.cluster_b}-worker"},
        "git_revisions": {"a": "1" * 40, "b": "1" * 40},
        "git_trees": {"a": "2" * 40, "b": "2" * 40},
        "git_dirty": {"a": False, "b": False},
        "image_ids": {
            "a": {"backend": "sha256:" + "3" * 64, "frontend": "sha256:" + "4" * 64},
            "b": {"backend": "sha256:" + "5" * 64, "frontend": "sha256:" + "6" * 64},
        },
        "keep": False,
        "evidence": driver,
        "orphan_recovery": {"engine_a": _valid_orphan_evidence(), "peer_engine_b": _valid_peer_orphan_evidence()},
        "teardown": {"a": "deleted", "b": "deleted"},
    }


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("dev@host-a", ("dev", "host-a")),
        ("host-a.example", ("", "host-a.example")),
        ("dev@10.0.0.10", ("dev", "10.0.0.10")),
    ],
)
def test_parse_ssh_target_accepts_distinct_non_loopback_hosts(target: str, expected: tuple[str, str]) -> None:
    assert separate.parse_ssh_target(target) == expected


@pytest.mark.parametrize(
    "target",
    [
        "",
        "   ",
        "localhost",
        "dev@localhost",
        "dev@localhost.",
        "127.0.0.1",
        "dev@127.1.2.3",
        "dev@127.1",
        "dev@0",
        "dev@2130706433",
        "::1",
        "dev@0.0.0.0",
        "dev@::ffff:127.0.0.1",
        "dev@::ffff:7f00:1",
        "dev@::ffff:0.0.0.0",
        "dev@foo.localhost",
        "dev@010.0.0.10",
        "bad;host",
        "dev@-host",
        "user@@host",
        "-oProxyCommand=id",
        "--host=evil",
    ],
    ids=(
        "empty",
        "whitespace",
        "localhost",
        "user-at-localhost",
        "localhost-trailing-dot",
        "ipv4-loopback",
        "dev-ipv4-loopback",
        "shorthand-loopback",
        "shorthand-zero",
        "integer-loopback",
        "ipv6-loopback",
        "unspecified",
        "mapped-ipv4-loopback",
        "mapped-hex-loopback",
        "mapped-unspecified",
        "localhost-suffix",
        "leading-zero-ipv4",
        "shell-metachar",
        "host-dash",
        "double-at",
        "option-injection",
        "option-host",
    ),
)
def test_parse_ssh_target_refuses_loopback_and_unsafe_endpoints(target: str) -> None:
    with pytest.raises(HarnessError):
        separate.parse_ssh_target(target)


@pytest.mark.parametrize(
    "address",
    ["", "localhost", "localhost.", "127.0.0.1", "127.1", "0", "2130706433", "::1", "0.0.0.0", "::ffff:127.0.0.1", "::ffff:0.0.0.0", "bad host", "bad;host", "-address", "010.0.0.10", "host-a.example"],  # noqa: S104 - test data proving wildcard bind addresses are refused
    ids=("empty", "localhost", "localhost-dot", "loopback", "shorthand-loopback", "shorthand-zero", "integer-loopback", "ipv6-loopback", "wildcard-ipv4", "mapped-loopback", "mapped-wildcard", "space", "semicolon", "leading-dash", "leading-zero-ipv4", "hostname"),
)
def test_validate_advertised_address_refuses_loopback_and_unsafe_values(address: str) -> None:
    with pytest.raises(HarnessError):
        separate.validate_advertised_address(address, "a")


def test_build_host_endpoint_defaults_address_to_host_and_rejects_bad_repo() -> None:
    endpoint = separate.build_host_endpoint("a", "dev@10.0.0.10", ssh_port=22, address="", repo_root="/home/dev/Farna")
    assert endpoint.address == "10.0.0.10"
    assert endpoint.user == "dev"
    with pytest.raises(HarnessError, match="IP literal"):
        separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=22, address="", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="repo path"):
        separate.build_host_endpoint("a", "dev@10.0.0.10", ssh_port=22, address="", repo_root="relative/path")
    with pytest.raises(HarnessError, match="SSH port"):
        separate.build_host_endpoint("a", "dev@10.0.0.10", ssh_port=0, address="", repo_root="/home/dev/Farna")


def test_build_host_endpoint_canonicalizes_shorthand_ip_addresses() -> None:
    plan = separate.build_separate_hosts_plan(
        separate.build_host_endpoint("a", "dev@10.1", ssh_port=22, address="", repo_root="/home/dev/Farna"),
        separate.build_host_endpoint("b", "dev@10.11", ssh_port=22, address="", repo_root="/home/dev/Farna"),
        "helm-runner-separate-proof",
    )
    assert plan.host_a.address == "10.0.0.1"
    assert plan.host_b.address == "10.0.0.11"
    assert plan.postgres_endpoint() == "10.0.0.1:15432"
    assert plan.peer_docker_endpoint() == "tcp://10.0.0.11:22375"
    assert plan.host_a_extra_ports()[0]["listen_address"] == "10.0.0.1"
    explicit = separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=22, address="10.1", repo_root="/home/dev/Farna")
    assert explicit.address == "10.0.0.1"


@pytest.mark.parametrize("address", ["010.0.0.10", "10.00.0.10", "10.0.0.010"])
def test_build_host_endpoint_rejects_leading_zero_ambiguous_address(address: str) -> None:
    with pytest.raises(HarnessError, match="IP literal"):
        separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=22, address=address, repo_root="/home/dev/Farna")


def test_validate_distinct_host_endpoints_refuses_shorthand_alias_of_same_address() -> None:
    first = separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=22, address="10.1", repo_root="/home/dev/Farna")
    second = separate.build_host_endpoint("b", "dev@host-b.example", ssh_port=22, address="10.0.0.1", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="same advertised address"):
        separate.validate_distinct_host_endpoints(first, second)


def test_validate_distinct_host_endpoints_refuses_same_host_target_or_address() -> None:
    same_host = separate.build_host_endpoint("b", "ops@host-a.example", ssh_port=22, address="10.0.0.11", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="same SSH host"):
        separate.validate_distinct_host_endpoints(_separate_host_a(), same_host)
    same_target = separate.HostEndpoint(label="b", target="dev@host-a.example", user="dev", host="host-c.example", ssh_port=2222, address="10.0.0.11", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="identical SSH targets"):
        separate.validate_distinct_host_endpoints(_separate_host_a(), same_target)
    same_address = separate.build_host_endpoint("b", "dev@host-b.example", ssh_port=22, address="10.0.0.10", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="same advertised address"):
        separate.validate_distinct_host_endpoints(_separate_host_a(), same_address)
    assert separate.validate_distinct_host_endpoints(_separate_host_a(), _separate_host_b()) is None


def test_build_separate_hosts_plan_names_clusters_and_endpoints() -> None:
    plan = _separate_plan()
    assert plan.cluster_a == "helm-runner-separate-proof-a"
    assert plan.cluster_b == "helm-runner-separate-proof-b"
    assert plan.postgres_endpoint() == "10.0.0.10:15432"
    assert plan.redis_endpoint() == "10.0.0.10:16379"
    assert plan.peer_docker_endpoint() == "tcp://10.0.0.11:22375"
    assert plan.host_a_extra_ports() == [
        {"container_port": 30432, "host_port": 15432, "listen_address": "10.0.0.10"},
        {"container_port": 30379, "host_port": 16379, "listen_address": "10.0.0.10"},
    ]
    assert plan.host_b_extra_ports() == [{"container_port": 30375, "host_port": 22375, "listen_address": "10.0.0.11"}]


def test_build_separate_hosts_plan_refuses_non_ip_advertised_address() -> None:
    with pytest.raises(HarnessError, match="IP literal"):
        separate.build_host_endpoint("a", "dev@host-a.example", ssh_port=22, address="host-a.example", repo_root="/home/dev/Farna")
    hostname_endpoint = separate.HostEndpoint(label="a", target="dev@host-a.example", user="dev", host="host-a.example", ssh_port=22, address="host-a.example", repo_root="/home/dev/Farna")
    with pytest.raises(HarnessError, match="IP literal"):
        separate.build_separate_hosts_plan(hostname_endpoint, _separate_host_b(), "helm-runner-separate-proof")


@pytest.mark.parametrize("cluster_name", ["Bad_Name", "a" * 62, "cluster-", "-cluster", "cluster name", "cluster';id"])
def test_build_separate_hosts_plan_refuses_invalid_cluster_name(cluster_name: str) -> None:
    with pytest.raises(HarnessError):
        separate.build_separate_hosts_plan(_separate_host_a(), _separate_host_b(), cluster_name)


def test_parse_host_identity_reads_hostname_machine_id_and_docker_daemon_id() -> None:
    identity = separate.parse_host_identity("OS=Linux\nHOSTNAME=host-a\nMACHINE_ID=mid-a\nDOCKER_ID=daemon-a\n", label="a", address="10.0.0.10")
    assert identity.hostname == "host-a"
    assert identity.machine_id == "mid-a"
    assert identity.docker_daemon_id == "daemon-a"
    with pytest.raises(HarnessError, match="DOCKER_ID"):
        separate.parse_host_identity("OS=Linux\nHOSTNAME=host-a\nMACHINE_ID=mid-a\n", label="a", address="10.0.0.10")
    with pytest.raises(HarnessError, match="requires Linux"):
        separate.parse_host_identity("OS=Darwin\nHOSTNAME=host-a\nMACHINE_ID=mid-a\nDOCKER_ID=daemon-a\n", label="a", address="10.0.0.10")
    with pytest.raises(HarnessError, match="requires Linux"):
        separate.parse_host_identity("HOSTNAME=host-a\nMACHINE_ID=mid-a\nDOCKER_ID=daemon-a\n", label="a", address="10.0.0.10")


def test_validate_distinct_host_identities_refuses_same_machine_or_daemon() -> None:
    identity_a = _separate_identity("a", machine_id="mid-a", docker_daemon_id="daemon-a")
    identity_b = _separate_identity("b", machine_id="mid-b", docker_daemon_id="daemon-b")
    assert separate.validate_distinct_host_identities(identity_a, identity_b) is None
    with pytest.raises(HarnessError, match="same machine-id"):
        separate.validate_distinct_host_identities(identity_a, _separate_identity("b", machine_id="mid-a", docker_daemon_id="daemon-b"))
    with pytest.raises(HarnessError, match="same Docker daemon"):
        separate.validate_distinct_host_identities(identity_a, _separate_identity("b", machine_id="mid-b", docker_daemon_id="daemon-a"))


def test_ssh_argv_and_remote_shell_command_quote_targets_and_cwds() -> None:
    endpoint = _separate_host_a()
    argv = separate.build_ssh_argv(endpoint, "echo ok")
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=15" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "StrictHostKeyChecking=no" not in argv
    assert "IdentitiesOnly=yes" in argv
    assert argv[argv.index("-p") + 1] == "2222"
    assert endpoint.target in argv
    assert argv[-1] == "echo ok"
    command = separate.remote_shell_command(["kubectl", "get", "pods"], cwd="/home/dev/My Repo")
    assert command == "cd '/home/dev/My Repo' && kubectl get pods"
    assert separate.remote_shell_command(["sh", "-c", "echo a b"]) == "sh -c 'echo a b'"


def test_remote_host_run_wraps_ssh_forwards_input_and_redacts_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append({"argv": argv, **kwargs})
        if kwargs.get("input") == b"fail":
            return subprocess.CompletedProcess(argv, 3, b"", b"token secret-value leaked")
        return subprocess.CompletedProcess(argv, 0, b"hello", b"")

    monkeypatch.setattr(separate.subprocess, "run", fake_run)
    host = separate.RemoteHost(endpoint=_separate_host_a(), context="kind-proof-a", timeout=5)
    host.redactions.add("secret-value")
    proc = host.run("sample", ["echo", "hi"], input_bytes=b"ok", timeout=4)
    assert proc.stdout == b"hello"
    assert captured[0]["argv"][0] == "ssh"
    assert captured[0]["input"] == b"ok"
    assert captured[0]["timeout"] == 4
    assert host.steps[0]["name"] == "sample"
    assert host.steps[0]["exit_code"] == 0
    with pytest.raises(HarnessError, match="sample-fail exited 3") as excinfo:
        host.run("sample-fail", ["echo", "hi"], input_bytes=b"fail", timeout=4)
    message = str(excinfo.value)
    assert "secret-value" not in message
    assert "***" in message


def test_teardown_refuses_unowned_cluster_and_raises_when_cluster_survives() -> None:
    class _Host:
        def __init__(self, *, owned: bool, clusters: set[str] | None = None) -> None:
            self.endpoint = SimpleNamespace(label="a")
            self.cluster_owned = owned
            self.clusters = clusters or set()
            self.commands: list[list[str]] = []

        def redact(self, text: str) -> str:
            return text

        def run(self, name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            self.commands.append(argv)
            if name == "kind-get-clusters":
                listing = "\n".join(sorted(self.clusters))
                return subprocess.CompletedProcess(argv, 0, listing.encode("utf-8"), b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

    unowned = _Host(owned=False, clusters={"proof-a"})
    assert separate.teardown_remote_cluster(unowned, "proof-a") == "not-created"
    assert not unowned.commands
    survivor = _Host(owned=True, clusters={"proof-a"})
    with pytest.raises(HarnessError, match="still exists after deletion"):
        separate.teardown_remote_cluster(survivor, "proof-a")
    deleted = _Host(owned=True, clusters=set())
    assert separate.teardown_remote_cluster(deleted, "proof-a") == "deleted"
    assert ["kind", "delete", "cluster", "--name", "proof-a"] in deleted.commands


def test_teardown_hosts_attempts_both_and_records_the_failed_host() -> None:
    class _Host:
        def __init__(self, label: str, *, fail_delete: bool) -> None:
            self.endpoint = SimpleNamespace(label=label)
            self.cluster_owned = True
            self.fail_delete = fail_delete
            self.deleted: list[str] = []

        def redact(self, text: str) -> str:
            return text

        def run(self, name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if name == "kind-delete-cluster":
                if self.fail_delete:
                    raise HarnessError("delete failed")
                self.deleted.append(argv[argv.index("--name") + 1])
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

    host_a = _Host("a", fail_delete=True)
    host_b = _Host("b", fail_delete=False)
    statuses, errors = separate.teardown_hosts({"a": host_a, "b": host_b}, {"a": "proof-a", "b": "proof-b"})
    assert statuses == {"a": "failed", "b": "deleted"}
    assert host_b.deleted == ["proof-b"]
    assert len(errors) == 1
    assert "teardown a failed" in errors[0]


def test_claim_failed_create_uses_created_timestamps_and_refuses_foreign_clusters() -> None:
    attempt_started = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

    class _Host:
        def __init__(self, outputs: list[str]) -> None:
            self.endpoint = SimpleNamespace(label="a")
            self.outputs = list(outputs)

        def run(self, name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, 0, self.outputs.pop(0).encode("utf-8"), b"")

    assert separate._claim_failed_create(_Host([""]), "proof-a", attempt_started) is False
    assert separate._claim_failed_create(_Host(["cid-1", "2026-12-24T12:05:00Z"]), "proof-a", attempt_started) is True
    with pytest.raises(HarnessError, match="refusing to delete a foreign cluster"):
        separate._claim_failed_create(_Host(["cid-1", "2026-12-24T11:59:00Z"]), "proof-a", attempt_started)
    with pytest.raises(HarnessError, match="has no timezone"):
        separate._claim_failed_create(_Host(["cid-1", "2026-12-24T12:05:00"]), "proof-a", attempt_started)
    with pytest.raises(HarnessError, match="invalid container creation timestamp"):
        separate._claim_failed_create(_Host(["cid-1", "not-a-timestamp"]), "proof-a", attempt_started)


def test_render_kind_config_adds_host_port_mappings_for_cross_host_services() -> None:
    plan = _separate_plan()
    config = yaml.safe_load(render_kind_config(separate.HOST_WORKER_NODES, extra_port_mappings=plan.host_a_extra_ports()))
    nodes = config["nodes"]
    assert [node["role"] for node in nodes] == ["control-plane", "worker"]
    mappings = nodes[0]["extraPortMappings"]
    assert mappings == [
        {"containerPort": 30432, "hostPort": 15432, "listenAddress": "10.0.0.10", "protocol": "TCP"},
        {"containerPort": 30379, "hostPort": 16379, "listenAddress": "10.0.0.10", "protocol": "TCP"},
    ]
    default_config = yaml.safe_load(render_kind_config())
    assert "extraPortMappings" not in default_config["nodes"][0]
    with pytest.raises(HarnessError, match="port mapping out of range"):
        render_kind_config(1, extra_port_mappings=[{"container_port": 70000, "host_port": 15432, "listen_address": "10.0.0.10"}])


@pytest.mark.parametrize(
    "listen_address",
    [None, "", "0.0.0.0", "::", "127.0.0.1", "localhost", "::ffff:0.0.0.0", "::ffff:127.0.0.1", "not-an-ip"],  # noqa: S104 - test data proving wildcard listen addresses are refused
    ids=("missing", "empty", "wildcard-ipv4", "wildcard-ipv6", "loopback", "localhost", "mapped-unspecified", "mapped-loopback", "non-ip"),
)
def test_render_kind_config_refuses_wildcard_or_missing_listen_address(listen_address: str | None) -> None:
    mapping: dict[str, Any] = {"container_port": 30432, "host_port": 15432}
    if listen_address is not None:
        mapping["listen_address"] = listen_address
    with pytest.raises(HarnessError, match="listen_address"):
        render_kind_config(1, extra_port_mappings=[mapping])


def test_render_dind_manifest_exposes_proxy_node_port_only_when_requested() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dind_manifest(separate.DIND_NAMESPACE_B, app_namespace=separate.SECONDARY_NAMESPACE, node_port=separate.PEER_PROXY_NODE_PORT)) if isinstance(doc, dict)]
    services = [doc for doc in docs if doc.get("kind") == "Service"]
    dind_service = next(doc for doc in services if doc["metadata"]["namespace"] == separate.DIND_NAMESPACE_B)
    alias_service = next(doc for doc in services if doc["metadata"]["namespace"] == separate.SECONDARY_NAMESPACE)
    assert dind_service["spec"]["type"] == "NodePort"
    assert dind_service["spec"]["ports"][0]["nodePort"] == 30375
    assert alias_service["spec"]["type"] == "ExternalName"
    default_docs = [doc for doc in yaml.safe_load_all(render_dind_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE)) if isinstance(doc, dict)]
    default_service = next(doc for doc in default_docs if doc.get("kind") == "Service" and doc["metadata"]["namespace"] == DIND_NAMESPACE)
    assert "type" not in default_service["spec"]
    with pytest.raises(HarnessError, match="node port out of range"):
        render_dind_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE, node_port=29999)


def test_render_dependencies_manifest_exposes_shared_postgres_and_redis_node_ports() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dependencies_manifest(APP_NAMESPACE, db_password="db-password", node_ports={"postgres": separate.POSTGRES_NODE_PORT, "redis": separate.REDIS_NODE_PORT})) if isinstance(doc, dict)]
    services = {doc["metadata"]["name"]: doc for doc in docs if doc.get("kind") == "Service"}
    assert services["postgres"]["spec"]["type"] == "NodePort"
    assert services["postgres"]["spec"]["ports"][0]["nodePort"] == 30432
    assert services["redis"]["spec"]["type"] == "NodePort"
    assert services["redis"]["spec"]["ports"][0]["nodePort"] == 30379
    default_docs = [doc for doc in yaml.safe_load_all(render_dependencies_manifest(APP_NAMESPACE, db_password="db-password")) if isinstance(doc, dict)]
    default_services = {doc["metadata"]["name"]: doc for doc in default_docs if doc.get("kind") == "Service"}
    assert "type" not in default_services["postgres"]["spec"]
    with pytest.raises(HarnessError, match="postgres node port out of range"):
        render_dependencies_manifest(APP_NAMESPACE, db_password="db-password", node_ports={"postgres": 29999})


def test_render_separate_hosts_values_wire_shared_dependencies_and_peer_endpoint() -> None:
    plan = _separate_plan()
    images = separate.build_chart_images("farna-helm-runner-proof/backend", "farna-helm-runner-proof/frontend", "proof")
    tokens = separate.ProofTokens(db_password="db", secret_key="s" * 40, fernet_key="f" * 44, saq_password="saq", admin_password="Admin-1")
    secrets = separate.build_chart_secrets(tokens)
    primary = yaml.safe_load(separate.render_primary_values(plan, images=images, secrets=secrets, admin_users="admin@proof.test:Admin-1", worker_node="cluster-a-worker"))
    secondary = yaml.safe_load(separate.render_secondary_values(plan, images=images, secrets=secrets, worker_node="cluster-b-worker"))
    assert primary["postgres"]["host"] == f"postgres.{APP_NAMESPACE}.svc.cluster.local"
    assert primary["backend"]["env"]["HELM_RUNNER_PEER_DOCKER_HOST"] == "tcp://10.0.0.11:22375"
    assert primary["saqRunner"]["nodeSelector"] == {"kubernetes.io/hostname": "cluster-a-worker"}
    assert "saqRunnerOnly" not in primary
    assert secondary["saqRunnerOnly"] is True
    assert secondary["postgres"]["host"] == "10.0.0.10"
    assert secondary["postgres"]["port"] == 15432
    assert secondary["redis"]["host"] == "10.0.0.10"
    assert secondary["redis"]["port"] == 16379
    assert secondary["migration"]["enabled"] is False
    assert secondary["saqRunner"]["replicaCount"] == 1
    assert secondary["saqRunner"]["nodeSelector"] == {"kubernetes.io/hostname": "cluster-b-worker"}
    assert secondary["saqRunner"]["env"]["FARNA_CONTROL_DOCKER_HOST"] == separate.DOCKER_HOST_PROXY
    assert secondary["saqRunner"]["env"]["FARNA_CONTROL_RUNNER_MACHINE_ID"] == EXPECTED_MACHINE_ID
    assert "HELM_RUNNER_PEER_DOCKER_HOST" not in secondary["backend"]["env"]


def test_render_secondary_values_template_points_at_shared_host_a_services(tmp_path: Path) -> None:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")
    plan = _separate_plan()
    images = separate.build_chart_images("farna-helm-runner-proof/backend", "farna-helm-runner-proof/frontend", "proof")
    tokens = separate.ProofTokens(db_password="db", secret_key="s" * 40, fernet_key="f" * 44, saq_password="saq", admin_password="Admin-1")
    values_path = tmp_path / "secondary-values.yaml"
    values_path.write_text(separate.render_secondary_values(plan, images=images, secrets=separate.build_chart_secrets(tokens), worker_node="cluster-b-worker"), encoding="utf-8")
    command = [helm, "template", "farna-control-runner-b", str(REPO_ROOT / "deploy" / "helm" / "farna-control"), "--namespace", separate.SECONDARY_NAMESPACE, "--values", str(values_path)]
    result = subprocess.run(command, capture_output=True, check=False, text=True, timeout=120)  # noqa: S603 - fixed Helm argv against the checked-in chart
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    assert [doc["metadata"]["name"] for doc in deployments] == ["farna-control-runner-b-saq-runner"]
    assert deployments[0]["spec"]["replicas"] == 1
    secret = next(doc for doc in docs if doc.get("kind") == "Secret" and doc["metadata"]["name"] == "farna-control-runner-b-secrets")
    assert base64.b64decode(secret["data"]["DATABASE_URL"]).decode("utf-8").endswith("@10.0.0.10:15432/farna_proof")
    assert base64.b64decode(secret["data"]["REDIS_URL"]).decode("utf-8") == "redis://10.0.0.10:16379/0"
    assert "DATABASE_ADMIN_URL" not in secret["data"]
    for doc in docs:
        if doc.get("kind") == "Deployment":
            labels = (doc.get("metadata") or {}).get("labels") or {}
            assert labels.get("app.kubernetes.io/component") != "backend"


def test_valid_separate_hosts_evidence_passes() -> None:
    matrix = _valid_separate_hosts_matrix()
    assert matrix["image_ids"]["a"] != matrix["image_ids"]["b"]
    assert separate.validate_separate_hosts_evidence(matrix) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("shape", "helm-runner-replicas-distinct-engines"),
        ("mode", "distinct-engines"),
        ("passed", False),
        ("host_identities_distinct", False),
        ("cluster_a", ""),
        ("engine_ids", {"a": "engine-a"}),
        ("engine_ids", {"a": "engine-a", "b": "engine-a"}),
        ("engine_ids", {"a": "", "b": "engine-b"}),
        ("runner_hosts_by_release", {separate.PRIMARY_RELEASE: "b", separate.SECONDARY_RELEASE: "a"}),
        ("runner_machine_ids", {separate.PRIMARY_RELEASE: EXPECTED_MACHINE_ID, separate.SECONDARY_RELEASE: "other-machine"}),
        ("runner_docker_hosts", {separate.PRIMARY_RELEASE: separate.DOCKER_HOST_PROXY, separate.SECONDARY_RELEASE: "tcp://other:2375"}),
        ("secondary_release_pods", ["saq-runner", "saq-system"]),
        ("secondary_release_deployments", ["farna-control-runner-b-saq-runner", "farna-control-runner-b-backend"]),
        ("primary_release_components", ["backend", "frontend", "saq-runner"]),
        ("runner_pods", {separate.PRIMARY_RELEASE: "pod-a"}),
        ("runner_pods", {separate.PRIMARY_RELEASE: "", separate.SECONDARY_RELEASE: "pod-b"}),
        ("peer_docker_endpoint", "tcp://10.0.0.11:2375"),
        ("peer_docker_endpoint", "tcp://127.0.0.1:22375"),
        ("shared_dependency_endpoints", {"postgres": "10.0.0.10:15432"}),
        ("shared_dependency_endpoints", {"postgres": "10.0.0.10:5432", "redis": "10.0.0.10:16379"}),
        ("cluster_nodes", {"a": ["wrong-control-plane", "wrong-worker"], "b": ["wrong-control-plane", "wrong-worker"]}),
        ("worker_nodes", {"a": ["helm-runner-separate-proof-a-worker"], "b": ["wrong-worker"]}),
        ("runner_pod_nodes", {"a": "helm-runner-separate-proof-a-worker", "b": "wrong-worker"}),
        ("git_revisions", {"a": "1" * 40, "b": "2" * 40}),
        ("git_revisions", {"a": "", "b": "1" * 40}),
        ("git_revisions", {"a": "not-a-sha", "b": "not-a-sha"}),
        ("git_trees", {"a": "2" * 40, "b": "3" * 40}),
        ("git_trees", {"a": "", "b": "2" * 40}),
        ("git_trees", {"a": "not-a-sha", "b": "not-a-sha"}),
        ("git_dirty", {"a": True, "b": False}),
        ("git_dirty", {"a": "no", "b": False}),
        ("git_dirty", {"a": False}),
        ("image_ids", {"a": {"backend": "", "frontend": "sha256:" + "4" * 64}, "b": {"backend": "", "frontend": "sha256:" + "6" * 64}}),
        ("image_ids", {"a": {"backend": "not-a-digest", "frontend": "sha256:" + "4" * 64}, "b": {"backend": "sha256:" + "5" * 64, "frontend": "sha256:" + "6" * 64}}),
        ("image_ids", {"a": {"backend": "sha256:" + "3" * 64, "frontend": "sha256:" + "4" * 64}, "b": {"backend": "sha256:" + "5" * 64}}),
        ("keep", "yes"),
        ("teardown", {"a": "deleted", "b": "failed"}),
        ("teardown", {"a": "not-created", "b": "deleted"}),
        ("teardown", {"a": "kept", "b": "kept"}),
    ],
    ids=(
        "wrong-shape",
        "wrong-mode",
        "not-passed",
        "identities-not-distinct-flag",
        "missing-cluster",
        "engine-ids-missing-host",
        "engine-ids-identical",
        "engine-id-empty",
        "runner-hosts-swapped",
        "runner-machine-id-mismatch",
        "runner-docker-host-mismatch",
        "secondary-pods-include-system",
        "secondary-deployments-include-backend",
        "primary-components-missing",
        "runner-pods-missing-host",
        "runner-pod-empty",
        "peer-endpoint-mismatch",
        "peer-endpoint-loopback",
        "shared-endpoints-missing-key",
        "shared-endpoint-wrong-port",
        "cluster-nodes-wrong",
        "worker-nodes-wrong",
        "runner-pod-nodes-wrong",
        "git-revisions-mismatch",
        "git-revision-empty",
        "git-revision-invalid",
        "git-trees-mismatch",
        "git-tree-empty",
        "git-tree-invalid",
        "git-dirty-true",
        "git-dirty-not-bool",
        "git-dirty-missing-host",
        "image-ids-empty",
        "image-ids-invalid-digest",
        "image-ids-missing-component",
        "keep-not-boolean",
        "teardown-not-deleted",
        "teardown-not-created",
        "teardown-kept-without-keep",
    ),
)
def test_broken_separate_hosts_evidence_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_separate_hosts_matrix(), key, value)
    with pytest.raises(EvidenceError):
        separate.validate_separate_hosts_evidence(broken)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda matrix: matrix["hosts"]["a"].update({"endpoint": matrix["hosts"]["b"]["endpoint"]}),
        lambda matrix: matrix["hosts"]["b"].update({"endpoint": "ops@host-a.example"}),
        lambda matrix: matrix["hosts"]["a"].update({"address": "127.0.0.1"}),
        lambda matrix: matrix["hosts"]["a"].update({"address": "10.1"}),
        lambda matrix: matrix["hosts"]["b"].update({"address": matrix["hosts"]["a"]["address"]}),
        lambda matrix: matrix["hosts"]["b"].update({"machine_id": matrix["hosts"]["a"]["machine_id"]}),
        lambda matrix: matrix["hosts"]["b"].update({"docker_daemon_id": matrix["hosts"]["a"]["docker_daemon_id"]}),
        lambda matrix: matrix["hosts"]["b"].pop("hostname"),
        lambda matrix: matrix["hosts"]["a"].update({"label": "b"}),
        lambda matrix: matrix["hosts"]["b"].update({"cluster": matrix["cluster_a"]}),
        lambda matrix: matrix["hosts"]["a"].update({"address": "host-a.example"}),
        lambda matrix: matrix["hosts"]["a"].update({"address": "::ffff:127.0.0.1"}),
        lambda matrix: matrix["engine_placement"]["a"].update({"host": "b"}),
        lambda matrix: matrix["engine_placement"]["a"].update({"cluster": "wrong-cluster"}),
        lambda matrix: matrix["engine_placement"]["b"].update({"engine_id": "wrong-engine"}),
        lambda matrix: matrix["engine_placement"]["b"].update({"proxy_endpoint": "tcp://other-proxy:2375"}),
        lambda matrix: matrix["runner_engine_probes"]["a"].update({"docker_host": "tcp://other-proxy:2375"}),
        lambda matrix: matrix["runner_engine_probes"]["b"].update({"engine_id": "engine-a"}),
        lambda matrix: matrix["evidence"].update({"engine_endpoints": {"a": "tcp://other-a:2375", "b": matrix["peer_docker_endpoint"]}}),
        lambda matrix: matrix["orphan_recovery"]["engine_a"].update({"orphan_destroyed": False}),
        lambda matrix: matrix["orphan_recovery"]["peer_engine_b"].update({"peer_orphan_survived": False}),
    ],
    ids=(
        "same-endpoint",
        "same-ssh-host-different-user",
        "loopback-address",
        "non-canonical-address",
        "same-address",
        "same-machine-id",
        "same-docker-daemon-id",
        "missing-hostname",
        "wrong-host-label",
        "wrong-host-cluster",
        "host-address-not-ip",
        "host-address-mapped-loopback",
        "engine-placement-wrong-host",
        "engine-placement-wrong-cluster",
        "engine-placement-wrong-engine",
        "engine-placement-wrong-proxy",
        "probe-wrong-docker-host",
        "probe-wrong-engine",
        "driver-endpoint-mismatch",
        "orphan-not-destroyed",
        "peer-orphan-not-survived",
    ),
)
def test_broken_nested_separate_hosts_evidence_is_rejected(mutator: Callable[[dict[str, Any]], Any]) -> None:
    broken = _valid_separate_hosts_matrix()
    mutator(broken)
    with pytest.raises(EvidenceError):
        separate.validate_separate_hosts_evidence(broken)


def test_valid_separate_hosts_evidence_rejects_invalid_driver_evidence() -> None:
    broken = _valid_separate_hosts_matrix()
    broken["evidence"] = _mutate(_valid_distinct_evidence(), "cap", 3)
    with pytest.raises(EvidenceError, match="cap"):
        separate.validate_separate_hosts_evidence(broken)


@pytest.mark.parametrize(
    "endpoint",
    ["dev@host-a@evil", "dev@", "@host-a.example", " ", 123],
    ids=("multiple-at", "empty-host", "empty-user", "blank-endpoint", "non-string-endpoint"),
)
def test_separate_hosts_evidence_rejects_malformed_recorded_endpoint(endpoint: Any) -> None:
    broken = _valid_separate_hosts_matrix()
    broken["hosts"]["b"]["endpoint"] = endpoint
    with pytest.raises(EvidenceError):
        separate.validate_separate_hosts_evidence(broken)


def test_separate_hosts_cleanup_engine_containers_runs_docker_rm_and_reports_failures() -> None:
    class _Host:
        def __init__(self, *, fail: bool) -> None:
            self.fail = fail
            self.calls: list[tuple[str, tuple[str, ...], dict[str, Any]]] = []

        def redact(self, text: str) -> str:
            return text

        def kube(self, name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            self.calls.append((name, args, kwargs))
            if self.fail:
                raise HarnessError("boom")
            return subprocess.CompletedProcess(["kubectl"], 0, b"", b"")

    ok_host = _Host(fail=False)
    assert host_helpers.cleanup_engine_containers(ok_host, "dind", "dind-pod", ("cid-1", "cid-2")) is None
    args = ok_host.calls[0][1]
    assert args == ("-n", "dind", "exec", "dind-pod", "-c", "dind", "--", "docker", "rm", "-f", "cid-1", "cid-2")
    failing_host = _Host(fail=True)
    error = host_helpers.cleanup_engine_containers(failing_host, "dind", "dind-pod", ("cid-1",))
    assert error is not None
    assert "cleanup engine containers" in error
    assert host_helpers.cleanup_engine_containers(failing_host, "dind", "dind-pod", ()) is None


def test_parse_args_and_cli_refuse_loopback_and_same_host_separate_hosts_proofs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parsed = parse_args(
        [
            "--mode",
            "separate-hosts",
            "--host-a",
            "dev@host-a.example",
            "--host-b",
            "dev@host-b.example",
            "--host-a-address",
            "10.0.0.10",
            "--host-b-address",
            "10.0.0.11",
            "--host-a-ssh-port",
            "2222",
            "--host-b-ssh-port",
            "22",
            "--host-a-repo",
            "/home/dev/Farna",
            "--host-b-repo",
            "/home/dev/Farna",
        ]
    )
    assert parsed.mode == "separate-hosts"
    assert parsed.host_a == "dev@host-a.example"
    assert parsed.host_b_repo == "/home/dev/Farna"
    assert parsed.host_a_ssh_port == 2222
    base = ["--mode", "separate-hosts", "--host-a-repo", "/home/dev/Farna", "--host-b-repo", "/home/dev/Farna", "--evidence-dir", str(tmp_path)]
    loopback_code = proof.main([*base, "--host-a", "dev@localhost", "--host-b", "dev@host-b.example"])
    assert loopback_code == 1
    assert "refusing loopback" in capsys.readouterr().err
    same_host_code = proof.main([*base, "--host-a", "dev@host-a.example", "--host-b", "ops@host-a.example", "--host-a-address", "10.0.0.10", "--host-b-address", "10.0.0.11"])
    assert same_host_code == 1
    assert "same SSH host" in capsys.readouterr().err
    same_address_code = proof.main([*base, "--host-a", "dev@host-a.example", "--host-b", "dev@host-b.example", "--host-a-address", "10.0.0.10", "--host-b-address", "10.0.0.10"])
    assert same_address_code == 1
    assert "same advertised address" in capsys.readouterr().err
    assert not (tmp_path / "matrix.json").exists()


def test_workflow_declares_separate_hosts_dispatch_job_with_refusal_and_evidence() -> None:
    replicas = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    replicas_triggers = replicas.get("on", replicas.get(True))
    assert "runner-separate-hosts" not in replicas["jobs"]
    replicas_dispatch = replicas_triggers.get("workflow_dispatch")
    if isinstance(replicas_dispatch, dict):
        assert not replicas_dispatch.get("inputs")
    for job in replicas["jobs"].values():
        for step in job.get("steps", []):
            assert "separate-hosts" not in str(step.get("run", ""))
    workflow = yaml.safe_load(SEPARATE_WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    for name in ("host_a", "host_b", "host_a_address", "host_b_address", "host_a_repo", "host_b_repo", "host_a_ssh_port", "host_b_ssh_port", "cluster_name"):
        assert name in inputs
    for required in ("host_a", "host_b", "host_a_repo", "host_b_repo", "cluster_name"):
        assert inputs[required]["required"] is True
    for address_input in ("host_a_address", "host_b_address"):
        assert inputs[address_input]["required"] is False
        assert "blank uses the SSH host only when it is an IP literal" in inputs[address_input]["description"]
    assert workflow["concurrency"] == {"group": "helm-runner-separate-hosts", "cancel-in-progress": False}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["runner-separate-hosts"]
    assert job["timeout-minutes"] == 120
    assert "if" not in job
    steps = job["steps"]
    names = [step.get("name", "") for step in steps]
    assert "Validate separate-hosts inputs" in names
    assert "Install pinned SSH key and known_hosts" in names
    assert "Run the separate-hosts Helm runner proof" in names
    assert "Upload separate-hosts evidence" in names
    assert "Summarise the separate-hosts proof" in names
    for name in names:
        assert "Delete" not in name
        assert "Cleanup" not in name
    for step in steps:
        assert step.get("continue-on-error") in (None, False)
        assert "timeout-minutes" in step or str(step.get("uses", "")).startswith("actions/checkout@")
        run = step.get("run")
        if run is not None:
            assert "${{" not in str(run)
        uses = step.get("uses")
        if uses is not None:
            _, _, ref = uses.partition("@")
            assert len(ref) == 40
            int(ref, 16)
    validation = next(step for step in steps if step.get("name") == "Validate separate-hosts inputs")
    assert validation["env"]["HOST_A"] == "${{ inputs.host_a }}"
    assert validation["env"]["HOST_A_SSH_PORT"] == "${{ inputs.host_a_ssh_port }}"
    assert "helm_runner_separate_hosts_ci.py validate-inputs" in validation["run"]
    key_step = next(step for step in steps if step.get("name") == "Install pinned SSH key and known_hosts")
    assert key_step["env"]["SSH_PRIVATE_KEY"] == "${{ secrets.SEPARATE_HOSTS_SSH_KEY }}"
    assert key_step["env"]["KNOWN_HOSTS"] == "${{ secrets.SEPARATE_HOSTS_KNOWN_HOSTS }}"
    assert "helm_runner_separate_hosts_ci.py install-ssh" in key_step["run"]
    proof_step = next(step for step in steps if step.get("name") == "Run the separate-hosts Helm runner proof")
    assert proof_step["timeout-minutes"] == 110
    assert "deploy/kind/verify_helm_runner_replicas.py --mode separate-hosts" in proof_step["run"]
    for var in ("HOST_A", "HOST_B", "HOST_A_ADDRESS", "HOST_B_ADDRESS", "HOST_A_REPO", "HOST_B_REPO", "HOST_A_SSH_PORT", "HOST_B_SSH_PORT", "CLUSTER_NAME"):
        assert f'"${var}"' in proof_step["run"]
    assert "--evidence-dir evidence-separate-hosts" in proof_step["run"]
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload.get("if") == "always()"
    assert upload["with"]["name"] == "helm-runner-separate-hosts-evidence"
    summary = next(step for step in steps if step.get("name") == "Summarise the separate-hosts proof")
    assert summary.get("if") == "always()"
    assert "evidence-separate-hosts/report.txt" in summary["run"]
    assert "SEPARATE_HOSTS_KNOWN_HOSTS" in SEPARATE_WORKFLOW.read_text(encoding="utf-8")


def test_separate_hosts_docs_state_unproven_status_and_documented_flags() -> None:
    readme = (REPO_ROOT / "deploy" / "helm" / "farna-control" / "README.md").read_text(encoding="utf-8")
    deployment_doc = (REPO_ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    for token in (
        "--mode separate-hosts",
        "--host-a",
        "--host-b",
        "--host-a-repo",
        "--host-b-repo",
        "SEPARATE_HOSTS_SSH_KEY",
        "SEPARATE_HOSTS_KNOWN_HOSTS",
        ".github/workflows/helm-runner-separate-hosts.yml",
        "same clean checkout revision",
        "Linux",
        "--keep",
    ):
        assert token in readme
    assert "same clean checkout revision" in deployment_doc
    assert "image IDs match" not in readme
    assert "image IDs match" not in deployment_doc
    assert "Docker image IDs are recorded as observations" in readme
    assert "four modes:" in readme
    assert "three modes:" not in readme
    assert "has **not yet been run live**" in readme
    assert "Observed blocker for the live separate-host proof" in deployment_doc
    assert "--mode separate-hosts" in deployment_doc
    assert "same checkout revision" not in deployment_doc


def test_finalize_separate_hosts_marks_invalid_evidence_as_failed(tmp_path: Path) -> None:
    class _FinalizeHost:
        def __init__(self, label: str) -> None:
            self.endpoint = SimpleNamespace(label=label)
            self.cluster_owned = True
            self.steps: list[dict[str, Any]] = []
            self.temp_files: list[str] = []

        def redact(self, text: str) -> str:
            return text

        def remove_temp_files(self) -> str | None:
            return None

        def run(self, name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if name == "kind-get-clusters":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

    hosts = {"a": _FinalizeHost("a"), "b": _FinalizeHost("b")}
    matrix = _valid_separate_hosts_matrix()
    matrix["engine_ids"] = {"a": "same-engine", "b": "same-engine"}
    separate._finalize_separate_hosts(hosts, {"a": "proof-a", "b": "proof-b"}, matrix, tmp_path, cleanup_targets=[], started=separate.time.monotonic())
    written = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    assert written["passed"] is False
    assert "evidence validation failed" in written["error"]
    assert written["teardown"] == {"a": "deleted", "b": "deleted"}


def _valid_ci_env(home: Path | None = None) -> dict[str, str]:
    env = {
        "HOST_A": "dev@host-a.example",
        "HOST_B": "ops@host-b.example",
        "HOST_A_ADDRESS": "10.0.0.10",
        "HOST_B_ADDRESS": "10.0.0.11",
        "HOST_A_REPO": "/srv/farna-control",
        "HOST_B_REPO": "/srv/farna-control",
        "HOST_A_SSH_PORT": "2222",
        "HOST_B_SSH_PORT": "22",
        "CLUSTER_NAME": "helm-runner-separate-hosts-proof",
    }
    if home is not None:
        env["HOME"] = str(home)
    return env


def test_helm_runner_separate_hosts_ci_validate_inputs_accepts_valid_and_rejects_invalid() -> None:
    plan = ci_helper.validate_inputs(_valid_ci_env())
    assert plan.cluster_a == "helm-runner-separate-hosts-proof-a"
    assert plan.cluster_b == "helm-runner-separate-hosts-proof-b"
    assert plan.host_a.address == "10.0.0.10"
    assert plan.host_b.address == "10.0.0.11"
    assert plan.host_a.ssh_port == 2222
    cases = [
        ("HOST_A", ""),
        ("HOST_B", ""),
        ("HOST_A", "-oProxyCommand=id"),
        ("HOST_B", "dev@-host"),
        ("HOST_A", "dev@host;id"),
        ("HOST_A", "dev@localhost"),
        ("HOST_A_ADDRESS", "127.0.0.1"),
        ("HOST_B_ADDRESS", "::ffff:127.0.0.1"),
        ("HOST_A_ADDRESS", "host-a.example"),
        ("HOST_A_REPO", "relative/path"),
        ("HOST_A_REPO", "/srv/../etc"),
        ("HOST_B_REPO", ""),
        ("HOST_A_SSH_PORT", "abc"),
        ("HOST_B_SSH_PORT", "70000"),
        ("CLUSTER_NAME", "Bad_Name"),
        ("CLUSTER_NAME", "a" * 62),
        ("CLUSTER_NAME", "cluster-"),
        ("HOST_B", "ops@host-a.example"),
    ]
    for key, value in cases:
        env = _valid_ci_env()
        env[key] = value
        with pytest.raises(HarnessError):
            ci_helper.validate_inputs(env)


def _known_hosts_material() -> str:
    key_data = base64.b64encode(b"fake-host-key-material").decode("ascii")
    return f"# pinned test hosts\n[host-a.example]:2222 ssh-ed25519 {key_data}\nhost-b.example ssh-ed25519 {key_data}\n"


def test_helm_runner_separate_hosts_ci_install_ssh_writes_private_files(tmp_path: Path) -> None:
    env = _valid_ci_env(tmp_path)
    env["SSH_PRIVATE_KEY"] = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    env["KNOWN_HOSTS"] = _known_hosts_material()
    key_path, known_path = ci_helper.install_ssh(env, home=tmp_path)
    ssh_dir = tmp_path / ".ssh"
    assert key_path == ssh_dir / "id_ed25519"
    assert known_path == ssh_dir / "known_hosts"
    assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(known_path.stat().st_mode) == 0o600
    assert key_path.read_text(encoding="utf-8").endswith("\n")
    assert "PRIVATE KEY" in key_path.read_text(encoding="utf-8")
    assert known_path.read_text(encoding="utf-8") == _known_hosts_material()


@pytest.mark.parametrize(
    "mutation",
    [
        {"SSH_PRIVATE_KEY": ""},
        {"KNOWN_HOSTS": ""},
        {"SSH_PRIVATE_KEY": "not-a-private-key"},
        {"KNOWN_HOSTS": "host-b.example ssh-ed25519 " + base64.b64encode(b"k").decode("ascii")},
        {"KNOWN_HOSTS": "[host-a.example]:2222 ssh-ed25519 " + base64.b64encode(b"k").decode("ascii")},
        {"KNOWN_HOSTS": "host-a.example ssh-rsa not-base64!"},
        {"KNOWN_HOSTS": "host-a.example ssh-rsa !!!"},
        {"KNOWN_HOSTS": "# only a comment\n"},
        {"KNOWN_HOSTS": "|1|hashedsalt=|hashedvalue= ssh-ed25519 " + base64.b64encode(b"k").decode("ascii")},
    ],
    ids=(
        "missing-key",
        "missing-known-hosts",
        "key-not-pem",
        "known-hosts-missing-host-a",
        "known-hosts-missing-host-b",
        "known-hosts-bad-base64",
        "known-hosts-empty-key",
        "known-hosts-comment-only",
        "known-hosts-hashed-only",
    ),
)
def test_helm_runner_separate_hosts_ci_install_ssh_refuses_missing_or_unpinned_material(tmp_path: Path, mutation: dict[str, str]) -> None:
    env = _valid_ci_env(tmp_path)
    env["SSH_PRIVATE_KEY"] = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    env["KNOWN_HOSTS"] = _known_hosts_material()
    env.update(mutation)
    with pytest.raises(HarnessError):
        ci_helper.install_ssh(env, home=tmp_path)
    assert not (tmp_path / ".ssh").exists()


@pytest.mark.parametrize("marker", ["@cert-authority", "@revoked"])
def test_helm_runner_separate_hosts_ci_rejects_known_hosts_marker_lines(tmp_path: Path, marker: str) -> None:
    key_data = base64.b64encode(b"fake-host-key-material").decode("ascii")
    env = _valid_ci_env(tmp_path)
    env["SSH_PRIVATE_KEY"] = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    env["KNOWN_HOSTS"] = f"{marker} [host-a.example]:2222 ssh-ed25519 {key_data}\n{_known_hosts_material()}"
    with pytest.raises(HarnessError, match="marker"):
        ci_helper.install_ssh(env, home=tmp_path)
    assert not (tmp_path / ".ssh").exists()


def test_helm_runner_separate_hosts_ci_main_returns_nonzero_without_writing_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for key in ("SSH_PRIVATE_KEY", "KNOWN_HOSTS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in _valid_ci_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    assert ci_helper.main(["install-ssh"]) == 1
    assert "::error::" in capsys.readouterr().err
    assert not (tmp_path / ".ssh").exists()
    for key, value in _valid_ci_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    assert ci_helper.main(["validate-inputs"]) == 0
    monkeypatch.setenv("CLUSTER_NAME", "Bad_Name")
    assert ci_helper.main(["validate-inputs"]) == 1


def test_create_remote_cluster_marks_ownership_and_refuses_foreign_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = _separate_host_a()

    def _exercise(*, fail_create: bool, container_id: str, created_at: str) -> tuple[separate.RemoteHost, list[tuple[str, list[str]]], Exception | None]:
        host = separate.RemoteHost(endpoint=endpoint, context="kind-proof-a")
        calls: list[tuple[str, list[str]]] = []

        def fake_run(name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append((name, list(argv)))
            if name == "mktemp-kind-config.yaml":
                return subprocess.CompletedProcess(argv, 0, b"/tmp/kind-config-a.yaml\n", b"")
            if name == "write-kind-config.yaml":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if name == "kind-create-cluster":
                if fail_create:
                    raise HarnessError("create failed")
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if name == "docker-list-kind-cluster-containers":
                return subprocess.CompletedProcess(argv, 0, f"{container_id}\n".encode() if container_id else b"", b"")
            if name == "docker-inspect-kind-cluster-containers":
                return subprocess.CompletedProcess(argv, 0, f"{created_at}\n".encode(), b"")
            if name == "wait-nodes":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            raise AssertionError(f"unexpected remote command {name}")

        monkeypatch.setattr(host, "run", fake_run)
        raised: Exception | None = None
        try:
            separate.create_remote_cluster(host, "proof-a", _separate_plan().host_a_extra_ports())
        except Exception as exc:
            raised = exc
        return host, calls, raised

    ok_host, ok_calls, ok_error = _exercise(fail_create=False, container_id="", created_at="")
    assert ok_error is None
    assert ok_host.cluster_owned is True
    assert any(name == "kind-create-cluster" for name, _ in ok_calls)
    assert any(name == "wait-nodes" for name, _ in ok_calls)
    create_argv = next(argv for name, argv in ok_calls if name == "kind-create-cluster")
    assert "--name" in create_argv
    assert create_argv[create_argv.index("--name") + 1] == "proof-a"

    owned_host, _, owned_error = _exercise(fail_create=True, container_id="cid-1", created_at="2099-01-01T00:00:00+00:00")
    assert isinstance(owned_error, HarnessError)
    assert "create failed" in str(owned_error)
    assert owned_host.cluster_owned is True

    foreign_host, foreign_calls, foreign_error = _exercise(fail_create=True, container_id="cid-1", created_at="2000-01-01T00:00:00+00:00")
    assert isinstance(foreign_error, HarnessError)
    assert "foreign cluster" in str(foreign_error)
    assert foreign_host.cluster_owned is False
    assert not any(name == "kind-delete-cluster" for name, _ in foreign_calls)

    unknown_host, _, unknown_error = _exercise(fail_create=True, container_id="", created_at="")
    assert isinstance(unknown_error, HarnessError)
    assert "create failed" in str(unknown_error)
    assert unknown_host.cluster_owned is False


def test_preflight_remote_cluster_refuses_existing_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    host = separate.RemoteHost(endpoint=_separate_host_a(), context="kind-proof-a")
    calls: list[tuple[str, list[str]]] = []

    def fake_run(name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, list(argv)))
        if getattr(host, "_existing", False):
            return subprocess.CompletedProcess(argv, 0, b"other\nproof-a\n", b"")
        return subprocess.CompletedProcess(argv, 0, b"other\n", b"")

    monkeypatch.setattr(host, "run", fake_run)
    host._existing = False
    assert separate.preflight_remote_cluster(host, "proof-a") is None
    assert calls[-1] == ("kind-get-clusters", ["kind", "get", "clusters"])
    host._existing = True
    with pytest.raises(HarnessError, match="already exists"):
        separate.preflight_remote_cluster(host, "proof-a")


def test_probe_host_identity_and_distinctness_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_host(label: str, *, machine_id: str, docker_id: str) -> separate.RemoteHost:
        host = separate.RemoteHost(endpoint=_separate_host_a() if label == "a" else _separate_host_b(), context=f"kind-proof-{label}")
        output = f"OS=Linux\nHOSTNAME=host-{label}\nMACHINE_ID={machine_id}\nDOCKER_ID={docker_id}\n".encode()
        monkeypatch.setattr(host, "run", lambda name, argv, **kwargs: subprocess.CompletedProcess(argv, 0, output, b""))
        return host

    host_a = fake_host("a", machine_id="mid-a", docker_id="daemon-a")
    host_b = fake_host("b", machine_id="mid-b", docker_id="daemon-b")
    identity_a = separate.probe_host_identity(host_a)
    identity_b = separate.probe_host_identity(host_b)
    assert identity_a.machine_id == "mid-a"
    assert identity_a.docker_daemon_id == "daemon-a"
    assert separate.validate_distinct_host_identities(identity_a, identity_b) is None
    same_machine_b = separate.probe_host_identity(fake_host("b", machine_id="mid-a", docker_id="daemon-b"))
    with pytest.raises(HarnessError, match="same machine-id"):
        separate.validate_distinct_host_identities(identity_a, same_machine_b)
    same_daemon_b = separate.probe_host_identity(fake_host("b", machine_id="mid-b", docker_id="daemon-a"))
    with pytest.raises(HarnessError, match="same Docker daemon"):
        separate.validate_distinct_host_identities(identity_a, same_daemon_b)


class _FakeSeparateRemoteRouter:
    def __init__(self, plan: separate.SeparateHostsPlan) -> None:
        self.plan = plan
        self.calls: list[tuple[str, str, list[str]]] = []
        self.deleted: dict[str, list[str]] = {"a": [], "b": []}
        self.fail_on: set[tuple[str, str]] = set()
        self.identity_machine_ids: dict[str, str] | None = None
        self.identity_daemon_ids: dict[str, str] | None = None
        self.revisions: dict[str, str] | None = None
        self.trees: dict[str, str] | None = None
        self.dirty: dict[str, bool] | None = None
        self.image_ids: dict[str, dict[str, str]] | None = None

    def _pod(self, name: str, release: str, component: str, node: str, env: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "metadata": {"name": name, "labels": {"app.kubernetes.io/instance": release, "app.kubernetes.io/component": component}},
            "spec": {"nodeName": node, "containers": [{"name": component, "env": env}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
        }

    def handle(self, host: separate.RemoteHost, name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        label = host.endpoint.label
        self.calls.append((label, name, list(argv)))
        if (label, name) in self.fail_on or ("*", name) in self.fail_on:
            raise HarnessError(f"{label} {name} injected failure")
        if name == "probe-host-identity":
            machine_id = self.identity_machine_ids[label] if self.identity_machine_ids else f"mid-{label}"
            docker_id = self.identity_daemon_ids[label] if self.identity_daemon_ids else f"daemon-{label}"
            output = f"OS=Linux\nHOSTNAME=host-{label}\nMACHINE_ID={machine_id}\nDOCKER_ID={docker_id}\n"
            return subprocess.CompletedProcess(argv, 0, output.encode(), b"")
        if name == "git-rev-parse-HEAD":
            revision = self.revisions[label] if self.revisions else "a" * 40
            return subprocess.CompletedProcess(argv, 0, f"{revision}\n".encode(), b"")
        if name == "git-rev-parse-tree":
            tree = self.trees[label] if self.trees else "b" * 40
            return subprocess.CompletedProcess(argv, 0, f"{tree}\n".encode(), b"")
        if name == "git-status-porcelain":
            dirty = self.dirty[label] if self.dirty else False
            output = " M backend/changed.py\n" if dirty else ""
            return subprocess.CompletedProcess(argv, 0, output.encode(), b"")
        if name.startswith("mktemp-"):
            return subprocess.CompletedProcess(argv, 0, f"/tmp/{label}-{len(self.calls)}.tmp\n".encode(), b"")
        if name == "docker-image-inspect":
            ref = argv[-1]
            component = "backend" if "/backend:" in ref else "frontend" if "/frontend:" in ref else ""
            if component:
                if self.image_ids:
                    digest = self.image_ids[label][component]
                else:
                    default_char = ("b" if component == "backend" else "c") if label == "a" else ("d" if component == "backend" else "e")
                    digest = "sha256:" + default_char * 64
                return subprocess.CompletedProcess(argv, 0, f"{digest}\n".encode(), b"")
        if name in {"dind-pod-a", "dind-pod-b"}:
            return subprocess.CompletedProcess(argv, 0, f"{name}\n".encode(), b"")
        if name == "engine-id":
            return subprocess.CompletedProcess(argv, 0, f"engine-{label}\n".encode(), b"")
        if name == "get-cluster-nodes":
            cluster = host.context.removeprefix("kind-")
            return subprocess.CompletedProcess(argv, 0, f"{cluster}-worker {cluster}-control-plane\n".encode(), b"")
        worker_a = f"{self.plan.cluster_a}-worker"
        worker_b = f"{self.plan.cluster_b}-worker"
        runner_env = [
            {"name": "FARNA_CONTROL_DOCKER_HOST", "value": separate.DOCKER_HOST_PROXY},
            {"name": "FARNA_CONTROL_RUNNER_MACHINE_ID", "value": separate.MACHINE_ID},
        ]
        if name == "get-primary-runner-pods":
            item = self._pod("primary-runner-pod", separate.PRIMARY_RELEASE, "saq-runner", worker_a, runner_env)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": [item]}).encode(), b"")
        if name == "get-secondary-runner-pods":
            item = self._pod("secondary-runner-pod", separate.SECONDARY_RELEASE, "saq-runner", worker_b, runner_env)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": [item]}).encode(), b"")
        if name == "get-system-pods":
            item = self._pod("system-pod", separate.PRIMARY_RELEASE, "saq-system", worker_a, [])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": [item]}).encode(), b"")
        if name == "get-secondary-system-pods":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": []}).encode(), b"")
        if name == "get-secondary-pods":
            item = self._pod("secondary-runner-pod", separate.SECONDARY_RELEASE, "saq-runner", worker_b, runner_env)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": [item]}).encode(), b"")
        if name == "get-secondary-deployments":
            item = {"metadata": {"name": separate.SECONDARY_DEPLOYMENT}}
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": [item]}).encode(), b"")
        if name == "get-primary-deployments":
            items = [{"metadata": {"labels": {"app.kubernetes.io/component": component}}} for component in separate.PRIMARY_DEPLOYMENT_COMPONENTS]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"items": items}).encode(), b"")
        if name == "get-backend-pod":
            return subprocess.CompletedProcess(argv, 0, b"backend-pod\n", b"")
        if name in {"engine-probe-a", "engine-probe-b"}:
            probe = {"docker_host": separate.DOCKER_HOST_PROXY, "engine_id": f"engine-{label}"}
            line = f"{ENGINE_PROBE_EVIDENCE_PREFIX}{json.dumps(probe)}\n"
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        if name == "run-separate-hosts-driver":
            evidence = _valid_distinct_evidence()
            evidence["engine_endpoints"] = {"a": separate.DOCKER_HOST_PROXY, "b": self.plan.peer_docker_endpoint()}
            line = f"{EVIDENCE_PREFIX}{json.dumps(evidence)}\n"
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        if name in {"inject-orphan-peer", "inject-orphan-engine-a"}:
            payload = json.loads(argv[-1])
            prefix = "peer" if name.endswith("peer") else "engine"
            injected = {
                "orphan_container_id": f"{prefix}-orphan-cid",
                "foreign_container_id": f"{prefix}-foreign-cid",
                "orphan_run_id": payload["orphan_run_id"],
                "foreign_run_id": payload["foreign_run_id"],
                "injected_at_epoch": 100.0,
            }
            line = f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps(injected)}\n"
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        if name == "observe-orphan-recovery":
            observed = {
                "orphan_initial_exists": True,
                "foreign_initial_exists": True,
                "orphan_machine_id": separate.MACHINE_ID,
                "foreign_machine_id": FOREIGN_MACHINE_ID,
                "orphan_destroyed": True,
                "orphan_destroy_elapsed_seconds": 12.0,
                "foreign_survived": True,
                "reconciler_stats": {"last_run_at": "2026-12-22T00:00:00+00:00", "scanned": 1, "orphans_destroyed": 1},
                "reconciler_stats_after_injection": True,
                "injected_remaining_after_cleanup": 0,
                "cleanup_errors": [],
            }
            line = f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps(observed)}\n"
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        if name == "observe-peer-orphans":
            observed = {
                "orphan_initial_exists": True,
                "foreign_initial_exists": True,
                "orphan_machine_id": separate.MACHINE_ID,
                "foreign_machine_id": FOREIGN_MACHINE_ID,
                "peer_orphan_survived": True,
                "peer_foreign_survived": True,
                "peer_remaining_after_cleanup": 0,
                "peer_cleanup_errors": [],
            }
            line = f"{PEER_ORPHAN_EVIDENCE_PREFIX}{json.dumps(observed)}\n"
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        if name == "kind-delete-cluster":
            cluster = argv[argv.index("--name") + 1]
            self.deleted[label].append(cluster)
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def _patch_separate_router(monkeypatch: pytest.MonkeyPatch, plan: separate.SeparateHostsPlan) -> _FakeSeparateRemoteRouter:
    router = _FakeSeparateRemoteRouter(plan)
    monkeypatch.setattr(separate.RemoteHost, "run", lambda self, name, argv, **kwargs: router.handle(self, name, argv, **kwargs))
    return router


def _separate_hosts_args(tmp_path: Path, *, keep: bool = False) -> argparse.Namespace:
    argv = [
        "--mode",
        "separate-hosts",
        "--host-a",
        "dev@host-a.example",
        "--host-b",
        "ops@host-b.example",
        "--host-a-address",
        "10.0.0.10",
        "--host-b-address",
        "10.0.0.11",
        "--host-a-repo",
        "/srv/farna-control",
        "--host-b-repo",
        "/srv/farna-control",
        "--host-a-ssh-port",
        "2222",
        "--host-b-ssh-port",
        "22",
        "--cluster-name",
        "helm-runner-separate-proof",
        "--evidence-dir",
        str(tmp_path / "evidence-separate-hosts"),
    ]
    if keep:
        argv.append("--keep")
    return parse_args(argv)


def test_probe_repo_revision_and_image_id_validate_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    host = separate.RemoteHost(endpoint=_separate_host_a(), context="kind-proof-a")
    responses: dict[str, bytes] = {}

    def fake_run(name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 0, responses.get(name, b""), b"")

    monkeypatch.setattr(host, "run", fake_run)
    responses["git-rev-parse-HEAD"] = f"{'d' * 40}\n".encode()
    responses["git-rev-parse-tree"] = f"{'e' * 40}\n".encode()
    responses["git-status-porcelain"] = b""
    identity = separate.probe_repo_source_identity(host, "/srv/farna")
    assert identity.revision == "d" * 40
    assert identity.tree == "e" * 40
    assert identity.dirty is False
    assert separate.probe_repo_revision(host, "/srv/farna") == "d" * 40
    assert separate.probe_repo_tree(host, "/srv/farna") == "e" * 40
    assert separate.probe_repo_dirty(host, "/srv/farna") is False

    responses["git-rev-parse-HEAD"] = b"not-a-sha\n"
    with pytest.raises(HarnessError, match="commit SHA"):
        separate.probe_repo_revision(host, "/srv/farna")
    responses["git-rev-parse-HEAD"] = f"{'d' * 40}\n".encode()
    responses["git-rev-parse-tree"] = b"not-a-sha\n"
    with pytest.raises(HarnessError, match="tree SHA"):
        separate.probe_repo_tree(host, "/srv/farna")
    responses["git-rev-parse-tree"] = f"{'e' * 40}\n".encode()
    responses["git-status-porcelain"] = b" M backend/app.py\n"
    assert separate.probe_repo_dirty(host, "/srv/farna") is True
    with pytest.raises(HarnessError, match="checkout is dirty"):
        separate.probe_repo_source_identity(host, "/srv/farna")
    responses["git-status-porcelain"] = b""

    responses["docker-image-inspect"] = ("sha256:" + "f" * 64 + "\n").encode()
    assert separate.probe_image_id(host, "repo/backend:tag") == "sha256:" + "f" * 64
    responses["docker-image-inspect"] = b"sha256:short\n"
    with pytest.raises(HarnessError, match="sha256 digest"):
        separate.probe_image_id(host, "repo/backend:tag")


@pytest.mark.parametrize("kind", ["revision", "tree", "dirty"], ids=("revision-mismatch", "tree-mismatch", "dirty-checkout"))
def test_run_proof_phases_refuses_cross_host_identity_mismatch(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    plan = _separate_plan()
    router = _patch_separate_router(monkeypatch, plan)
    if kind == "revision":
        router.revisions = {"a": "1" * 40, "b": "2" * 40}
        message = "different revisions"
    elif kind == "tree":
        router.trees = {"a": "1" * 40, "b": "2" * 40}
        message = "different tree digests"
    else:
        router.dirty = {"a": True, "b": False}
        message = "checkout is dirty"
    hosts = {
        "a": separate.RemoteHost(endpoint=plan.host_a, context=f"kind-{plan.cluster_a}"),
        "b": separate.RemoteHost(endpoint=plan.host_b, context=f"kind-{plan.cluster_b}"),
    }
    matrix: dict[str, Any] = {"shape": separate.SHAPE, "mode": separate.MODE, "keep": False}
    with pytest.raises(HarnessError, match=message):
        separate._run_proof_phases(hosts, plan, matrix, [])


def test_run_proof_phases_with_fake_remote_runners(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _separate_plan()
    router = _patch_separate_router(monkeypatch, plan)
    hosts = {
        "a": separate.RemoteHost(endpoint=plan.host_a, context=f"kind-{plan.cluster_a}"),
        "b": separate.RemoteHost(endpoint=plan.host_b, context=f"kind-{plan.cluster_b}"),
    }
    matrix: dict[str, Any] = {"shape": separate.SHAPE, "mode": separate.MODE, "keep": False}
    cleanup_targets: list[separate.CleanupTarget] = []
    separate._run_proof_phases(hosts, plan, matrix, cleanup_targets)
    assert matrix["passed"] is True
    assert matrix["git_revisions"] == {"a": "a" * 40, "b": "a" * 40}
    assert matrix["git_trees"] == {"a": "b" * 40, "b": "b" * 40}
    assert matrix["git_dirty"] == {"a": False, "b": False}
    assert matrix["image_ids"]["a"]["backend"] == "sha256:" + "b" * 64
    assert matrix["image_ids"]["a"]["frontend"] == "sha256:" + "c" * 64
    assert matrix["image_ids"]["b"]["backend"] == "sha256:" + "d" * 64
    assert matrix["image_ids"]["b"]["frontend"] == "sha256:" + "e" * 64
    assert matrix["image_ids"]["b"]["backend"] != matrix["image_ids"]["a"]["backend"]
    assert matrix["image_ids"]["b"]["frontend"] != matrix["image_ids"]["a"]["frontend"]
    assert matrix["engine_ids"] == {"a": "engine-a", "b": "engine-b"}
    assert matrix["peer_docker_endpoint"] == plan.peer_docker_endpoint()
    assert matrix["shared_dependency_endpoints"] == {"postgres": plan.postgres_endpoint(), "redis": plan.redis_endpoint()}
    assert matrix["cluster_nodes"]["a"] == sorted([f"{plan.cluster_a}-control-plane", f"{plan.cluster_a}-worker"])
    assert matrix["worker_nodes"] == {"a": [f"{plan.cluster_a}-worker"], "b": [f"{plan.cluster_b}-worker"]}
    assert matrix["runner_pod_nodes"] == {"a": f"{plan.cluster_a}-worker", "b": f"{plan.cluster_b}-worker"}
    assert len(cleanup_targets) == 2
    assert any(label == "a" and name == "kind-create-cluster" for label, name, _ in router.calls)
    assert any(label == "b" and name == "kind-create-cluster" for label, name, _ in router.calls)
    assert any(label == "a" and name == "docker-image-inspect" for label, name, _ in router.calls)
    assert any(label == "b" and name == "docker-image-inspect" for label, name, _ in router.calls)
    matrix["teardown"] = {"a": "deleted", "b": "deleted"}
    assert separate.validate_separate_hosts_evidence(matrix) is None


def test_run_separate_hosts_success_orchestration_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    args = _separate_hosts_args(tmp_path)
    plan = separate.build_separate_hosts_plan(
        separate.build_host_endpoint("a", args.host_a, ssh_port=args.host_a_ssh_port, address=args.host_a_address, repo_root=args.host_a_repo),
        separate.build_host_endpoint("b", args.host_b, ssh_port=args.host_b_ssh_port, address=args.host_b_address, repo_root=args.host_b_repo),
        args.cluster_name,
    )
    router = _patch_separate_router(monkeypatch, plan)
    assert separate.run_separate_hosts(args) == 0
    evidence_dir = tmp_path / "evidence-separate-hosts"
    matrix = json.loads((evidence_dir / "matrix.json").read_text(encoding="utf-8"))
    report = (evidence_dir / "report.txt").read_text(encoding="utf-8")
    assert matrix["passed"] is True
    assert matrix["teardown"] == {"a": "deleted", "b": "deleted"}
    assert matrix["keep"] is False
    assert matrix["git_revisions"]["a"] == matrix["git_revisions"]["b"]
    assert matrix["git_trees"]["a"] == matrix["git_trees"]["b"]
    assert matrix["git_dirty"] == {"a": False, "b": False}
    assert matrix["image_ids"]["a"] != matrix["image_ids"]["b"]
    assert router.deleted == {"a": [plan.cluster_a], "b": [plan.cluster_b]}
    assert matrix["cluster_a"] in report
    assert "git_trees" in report
    assert sum(1 for label, name, _ in router.calls if name == "remove-temp-files") == 2
    cleanup_labels = sorted(label for label, name, _ in router.calls if name == "cleanup-engine-containers")
    assert cleanup_labels == ["a", "b"]


def test_run_separate_hosts_honors_keep_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    args = _separate_hosts_args(tmp_path, keep=True)
    plan = separate.build_separate_hosts_plan(
        separate.build_host_endpoint("a", args.host_a, ssh_port=args.host_a_ssh_port, address=args.host_a_address, repo_root=args.host_a_repo),
        separate.build_host_endpoint("b", args.host_b, ssh_port=args.host_b_ssh_port, address=args.host_b_address, repo_root=args.host_b_repo),
        args.cluster_name,
    )
    router = _patch_separate_router(monkeypatch, plan)
    assert separate.run_separate_hosts(args) == 0
    matrix = json.loads((tmp_path / "evidence-separate-hosts" / "matrix.json").read_text(encoding="utf-8"))
    assert matrix["passed"] is True
    assert matrix["keep"] is True
    assert matrix["teardown"] == {"a": "kept", "b": "kept"}
    assert router.deleted == {"a": [], "b": []}


def test_run_separate_hosts_phase_failure_tears_down_both_owned_hosts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    args = _separate_hosts_args(tmp_path)
    plan = separate.build_separate_hosts_plan(
        separate.build_host_endpoint("a", args.host_a, ssh_port=args.host_a_ssh_port, address=args.host_a_address, repo_root=args.host_a_repo),
        separate.build_host_endpoint("b", args.host_b, ssh_port=args.host_b_ssh_port, address=args.host_b_address, repo_root=args.host_b_repo),
        args.cluster_name,
    )
    router = _patch_separate_router(monkeypatch, plan)
    router.fail_on.add(("b", "docker-build-frontend"))
    assert separate.run_separate_hosts(args) == 1
    matrix = json.loads((tmp_path / "evidence-separate-hosts" / "matrix.json").read_text(encoding="utf-8"))
    assert matrix["passed"] is False
    assert "docker-build-frontend injected failure" in matrix["error"]
    assert matrix["teardown"] == {"a": "deleted", "b": "deleted"}
    assert router.deleted == {"a": [plan.cluster_a], "b": [plan.cluster_b]}
    assert sum(1 for label, name, _ in router.calls if name == "remove-temp-files") == 2
    assert sum(1 for _, name, _ in router.calls if name == "kind-delete-cluster") == 2


def test_harness_error_identity_survives_script_main_style_load(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Path(proof.__file__)
    spec = importlib.util.spec_from_file_location("verify_helm_runner_replicas_main_style", script)
    assert spec is not None
    assert spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, loaded)
    spec.loader.exec_module(loaded)
    assert loaded.HarnessError is host_helpers.HarnessError is proof.HarnessError
    proc = subprocess.CompletedProcess(["kubectl"], 0, b"garbage\n", b"")
    with pytest.raises(loaded.HarnessError):
        loaded.RunnerReplicaHarness._evidence_from_stdout(proc, EVIDENCE_PREFIX, "driver")


def test_run_separate_hosts_records_unexpected_payload_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    args = _separate_hosts_args(tmp_path)

    def malformed_phases(*_args: Any, **_kwargs: Any) -> None:
        raise KeyError("missing-payload-field")

    monkeypatch.setattr(separate, "_run_proof_phases", malformed_phases)
    assert separate.run_separate_hosts(args) == 1
    matrix = json.loads((tmp_path / "evidence-separate-hosts" / "matrix.json").read_text(encoding="utf-8"))
    assert matrix["passed"] is False
    assert "KeyError" in matrix["error"]
    assert "missing-payload-field" in matrix["error"]
    assert matrix["teardown"] == {"a": "not-created", "b": "not-created"}


def test_finalize_separate_hosts_cleans_engine_containers_and_temp_files_on_both_hosts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plan = _separate_plan()
    calls: list[tuple[str, str, list[str]]] = []
    deleted: dict[str, list[str]] = {"a": [], "b": []}

    def make_host(label: str) -> separate.RemoteHost:
        endpoint = plan.host_a if label == "a" else plan.host_b
        host = separate.RemoteHost(endpoint=endpoint, context=f"kind-{plan.cluster_a if label == 'a' else plan.cluster_b}", cluster_owned=True)
        host.temp_files = [f"/tmp/{label}-temp.yaml"]

        def fake_run(name: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append((label, name, list(argv)))
            if name == "kind-delete-cluster":
                deleted[label].append(argv[argv.index("--name") + 1])
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(host, "run", fake_run)
        return host

    hosts = {"a": make_host("a"), "b": make_host("b")}
    matrix = _valid_separate_hosts_matrix()
    targets = [
        separate.CleanupTarget("a", separate.DIND_NAMESPACE_A, "dind-pod-a", ("cid-a1", "cid-a2")),
        separate.CleanupTarget("b", separate.DIND_NAMESPACE_B, "dind-pod-b", ("cid-b1",)),
    ]
    separate._finalize_separate_hosts(hosts, {"a": plan.cluster_a, "b": plan.cluster_b}, matrix, tmp_path, cleanup_targets=targets, started=separate.time.monotonic())
    written = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    assert written["passed"] is True
    assert written["teardown"] == {"a": "deleted", "b": "deleted"}
    assert deleted == {"a": [plan.cluster_a], "b": [plan.cluster_b]}
    cleanup_calls = [(label, argv) for label, name, argv in calls if name == "cleanup-engine-containers"]
    assert [label for label, _ in cleanup_calls] == ["a", "b"]
    assert cleanup_calls[0][1][-2:] == ["cid-a1", "cid-a2"]
    assert cleanup_calls[1][1][-1:] == ["cid-b1"]
    assert sum(1 for _, name, _ in calls if name == "remove-temp-files") == 2


def test_run_separate_hosts_refuses_loopback_without_remote_commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def fail_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise AssertionError("remote command must not run for a refused endpoint")

    monkeypatch.setattr(separate.RemoteHost, "run", fail_run)
    args = _separate_hosts_args(tmp_path)
    args.host_a = "dev@localhost"
    assert separate.run_separate_hosts(args) == 1
    assert "refusing loopback" in capsys.readouterr().err
    assert not (tmp_path / "evidence-separate-hosts").exists()


@pytest.mark.parametrize(
    ("machine_ids", "daemon_ids", "message"),
    [
        ({"a": "mid-shared", "b": "mid-shared"}, {"a": "daemon-a", "b": "daemon-b"}, "same machine-id"),
        ({"a": "mid-a", "b": "mid-b"}, {"a": "daemon-shared", "b": "daemon-shared"}, "same Docker daemon"),
    ],
    ids=("same-machine-id", "same-docker-daemon"),
)
def test_run_separate_hosts_refuses_same_machine_or_daemon_without_cluster_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    machine_ids: dict[str, str],
    daemon_ids: dict[str, str],
    message: str,
) -> None:
    args = _separate_hosts_args(tmp_path)
    plan = separate.build_separate_hosts_plan(
        separate.build_host_endpoint("a", args.host_a, ssh_port=args.host_a_ssh_port, address=args.host_a_address, repo_root=args.host_a_repo),
        separate.build_host_endpoint("b", args.host_b, ssh_port=args.host_b_ssh_port, address=args.host_b_address, repo_root=args.host_b_repo),
        args.cluster_name,
    )
    router = _patch_separate_router(monkeypatch, plan)
    router.identity_machine_ids = machine_ids
    router.identity_daemon_ids = daemon_ids
    assert separate.run_separate_hosts(args) == 1
    matrix = json.loads((tmp_path / "evidence-separate-hosts" / "matrix.json").read_text(encoding="utf-8"))
    assert matrix["passed"] is False
    assert message in matrix["error"]
    assert matrix["teardown"] == {"a": "not-created", "b": "not-created"}
    assert not any(name == "kind-create-cluster" for _, name, _ in router.calls)
    assert not any(name == "kind-delete-cluster" for _, name, _ in router.calls)
