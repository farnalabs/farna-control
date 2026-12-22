"""Contracts for the Helm two-runner replica proof scripts and workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from helm_runner_replicas_driver import EvidenceError, validate_evidence
from verify_helm_runner_replicas import (
    APP_NAMESPACE,
    DIND_NAMESPACE,
    WORKSPACE_NETWORK,
    HarnessError,
    render_chart_values,
    render_dependencies_manifest,
    render_dind_manifest,
    resolve_cluster_name,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "helm-runner-replicas.yml"
RUN_IDS = ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "33333333-3333-3333-3333-333333333333", "44444444-4444-4444-4444-444444444444")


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
        "workspace_machine_ids": ["helm-replica-proof"],
        "workspace_images": ["bash:5.2"],
        "initial_worker_ids": ["worker-a", "worker-b"],
        "initial_worker_stats_members": ["runs:a:worker-a", "runs:b:worker-b"],
        "registered_worker_ids": ["worker-a", "worker-b"],
        "registered_worker_stats_members": ["runs:a:worker-a", "runs:b:worker-b"],
        "job_worker_ids": ["worker-a", "worker-b"],
        "job_attributed_runs": list(RUN_IDS),
        "attribution_samples": 20,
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
        ("workspace_networks_by_run", {run_id: ["bridge"] for run_id in RUN_IDS}),
        ("workspace_networks_by_run", {RUN_IDS[0]: [WORKSPACE_NETWORK]}),
        ("workspace_machine_ids", ["helm-replica-proof", "other-pod"]),
        ("remaining_workspace_containers", 1),
    ],
    ids=(
        "statuses-not-complete",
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
        "workspace-default-network",
        "workspace-network-unobserved-for-run",
        "workspace-machine-ids-multiple",
        "workspace-containers-remain",
    ),
)
def test_broken_contract_dimension_is_rejected(key: str, value: Any) -> None:
    broken = _mutate(_valid_evidence(), key, value)
    with pytest.raises(EvidenceError):
        validate_evidence(broken)


def test_chart_values_request_two_runners_and_only_the_test_fixture_allows_cleartext() -> None:
    rendered = render_chart_values(
        namespace=APP_NAMESPACE,
        dind_namespace=DIND_NAMESPACE,
        backend_repository="farna-helm-runner-proof/backend",
        backend_tag="proof",
        frontend_repository="farna-helm-runner-proof/frontend",
        frontend_tag="proof",
        db_password="db-password",
        secret_key="s" * 40,
        fernet_key="f" * 44,
        saq_password="saq-password",
        admin_users="admin@proof.test:proof-password",
    )
    values = yaml.safe_load(rendered)
    assert values["saqRunner"]["replicaCount"] == 2
    assert values["backend"]["replicaCount"] == 1
    assert values["frontend"]["replicaCount"] == 1
    assert values["saqSystem"]["replicaCount"] == 1
    expected_host = f"tcp://docker-engine.{DIND_NAMESPACE}.svc.cluster.local:2375"
    for section in ("backend", "saqRunner", "saqSystem"):
        env = values[section]["env"]
        assert env["FARNA_CONTROL_DOCKER_HOST"] == expected_host
        assert env["FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT"] == "1"
        assert env["FARNA_CONTROL_RUNNER_MACHINE_ID"] == "helm-replica-proof"
        assert env["RUNNER_CAPACITY_GATE_ENABLED"] == "true"
    assert values["saqRunner"]["image"]["pullPolicy"] == "Never"
    assert values["migration"]["image"]["repository"] == "farna-helm-runner-proof/backend"


def test_chart_values_are_valid_yaml_for_defaults_and_non_default_port() -> None:
    rendered = render_chart_values(
        namespace="alpha",
        dind_namespace="beta",
        backend_repository="example/backend",
        backend_tag="t1",
        frontend_repository="example/frontend",
        frontend_tag="t1",
        db_password="p",
        secret_key="s",
        fernet_key="f",
        saq_password="q",
        admin_users="a@example.com:p",
    )
    values = yaml.safe_load(rendered)
    assert values["postgres"]["host"] == "postgres.alpha.svc.cluster.local"
    assert values["redis"]["host"] == "redis.alpha.svc.cluster.local"
    assert values["redis"]["port"] == 6379


def test_dind_manifest_is_a_privileged_kind_only_engine_with_a_service() -> None:
    docs = [doc for doc in yaml.safe_load_all(render_dind_manifest(DIND_NAMESPACE)) if isinstance(doc, dict)]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    services = [doc for doc in docs if doc.get("kind") == "Service"]
    assert len(deployments) == 1
    assert len(services) == 1
    container = deployments[0]["spec"]["template"]["spec"]["containers"][0]
    assert container["securityContext"]["privileged"] is True
    env = {entry["name"]: entry["value"] for entry in container["env"]}
    assert not env["DOCKER_TLS_CERTDIR"]
    assert "--host=tcp://0.0.0.0:2375" in container["args"]
    assert services[0]["spec"]["ports"][0]["port"] == 2375
    assert "hostNetwork" not in deployments[0]["spec"]["template"]["spec"]
    assert "hostPort" not in container["ports"][0]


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
        assert ".github/workflows/helm-runner-replicas.yml" in paths
    assert workflow["env"]["KIND_VERSION"] == "v0.33.0"
    assert workflow["env"]["KUBECTL_VERSION"] == "v1.36.0"
    assert workflow["env"]["HELM_VERSION"] == "v3.21.4"
    job = workflow["jobs"]["runner-replicas"]
    assert job["timeout-minutes"] == 75
    steps = job["steps"]
    names = [step.get("name", "") for step in steps]
    assert "Run the Helm runner replica proof" in names
    proof = next(step for step in steps if step.get("name") == "Run the Helm runner replica proof")
    assert "deploy/kind/verify_helm_runner_replicas.py --evidence-dir evidence" in proof["run"]
    assert proof["timeout-minutes"] == 65
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload.get("if") == "always()"
    workflow_text = raw
    assert "continue-on-error" not in workflow_text
    for step in steps:
        uses = step.get("uses")
        if uses is not None:
            _, _, ref = uses.partition("@")
            assert len(ref) == 40
            int(ref, 16)


def test_shell_entrypoint_dispatches_the_python_entrypoint() -> None:
    wrapper = (REPO_ROOT / "scripts" / "helm-runner-replicas-test.sh").read_text(encoding="utf-8")
    assert "deploy/kind/verify_helm_runner_replicas.py" in wrapper
    assert (REPO_ROOT / "deploy" / "kind" / "verify_helm_runner_replicas.py").is_file()
