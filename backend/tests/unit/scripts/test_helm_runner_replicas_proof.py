from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import verify_helm_runner_replicas as proof
import yaml
from helm_runner_replicas_driver import EvidenceError, validate_evidence, wait_for_workspace_cleanup
from verify_helm_runner_replicas import (
    APP_NAMESPACE,
    DIND_NAMESPACE,
    WORKSPACE_NETWORK,
    HarnessError,
    RunnerReplicaHarness,
    preflight_cluster_name,
    render_chart_values,
    render_dependencies_manifest,
    render_dind_manifest,
    resolve_cluster_name,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "helm-runner-replicas.yml"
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
        assert env["FARNA_CONTROL_RUNNER_MACHINE_ID"] == EXPECTED_MACHINE_ID
        assert env["RUNNER_CAPACITY_GATE_ENABLED"] == "true"
    assert values["saqRunner"]["env"]["SAQ_WORKER_CONCURRENCY"] == "3"
    assert "SAQ_WORKER_CONCURRENCY" not in values["backend"]["env"]
    assert values["saqRunner"]["image"]["pullPolicy"] == "Never"
    assert values["migration"]["image"]["repository"] == "farna-helm-runner-proof/backend"


def test_chart_values_support_non_default_ports() -> None:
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
        postgres_port=5544,
        redis_port=6380,
    )
    values = yaml.safe_load(rendered)
    assert values["postgres"]["host"] == "postgres.alpha.svc.cluster.local"
    assert values["postgres"]["port"] == 5544
    assert values["redis"]["host"] == "redis.alpha.svc.cluster.local"
    assert values["redis"]["port"] == 6380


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


def test_successful_create_owns_cluster_and_creates_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = RunnerReplicaHarness(cluster="new-cluster", context="kind-new-cluster")
    calls: list[tuple[str, list[str]]] = []

    def fake_command(name: str, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((name, argv))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(harness, "command", fake_command)
    harness.create_cluster()
    assert harness.cluster_owned is True
    assert [name for name, _ in calls] == [
        "kind-create-cluster",
        f"create-namespace-{APP_NAMESPACE}",
        f"create-namespace-{DIND_NAMESPACE}",
        "wait-coredns",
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
        assert "frontend/Dockerfile.prod" in paths
        assert ".github/workflows/helm-runner-replicas.yml" in paths
    assert workflow["env"]["KIND_VERSION"] == "v0.33.0"
    assert workflow["env"]["KUBECTL_VERSION"] == "v1.36.0"
    assert workflow["env"]["HELM_VERSION"] == "v3.21.4"
    job = workflow["jobs"]["runner-replicas"]
    assert job["timeout-minutes"] == 75
    steps = job["steps"]
    names = [step.get("name", "") for step in steps]
    assert "Run the Helm runner replica proof" in names
    render = next(step for step in steps if step.get("name") == "Verify two-replica chart render")
    assert "saqRunner.replicaCount=2" in render["run"]
    assert "grep -q '^  replicas: 2$'" in render["run"]
    proof_step = next(step for step in steps if step.get("name") == "Run the Helm runner replica proof")
    assert "deploy/kind/verify_helm_runner_replicas.py --evidence-dir evidence" in proof_step["run"]
    assert proof_step["timeout-minutes"] == 65
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload.get("if") == "always()"
    assert "continue-on-error" not in raw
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
