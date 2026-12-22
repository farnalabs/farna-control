#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
CHART_DIR = REPO_ROOT / "deploy/helm/farna-control"
DRIVER_SCRIPT = SCRIPTS_DIR / "helm_runner_replicas_driver.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from helm_runner_replicas_driver import EVIDENCE_PREFIX, EvidenceError, validate_evidence

POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:8-alpine"
BASH_IMAGE = "bash:5.2"
DIND_PULL_REF = "docker:28-dind@sha256:2a232a42256f70d78e3cc5d2b5d6b3276710a0de0596c145f627ecfae90282ac"
DIND_LOCAL_REF = "farna-helm-runner-proof/dind:28-dind"
WORKSPACE_NETWORK = "farna-runner-proof-workspace"
MACHINE_ID = "helm-replica-proof"
RELEASE = "farna-control"
APP_NAMESPACE = "farna-helm-runners"
DIND_NAMESPACE = "farna-helm-runners-dind"
DB_NAME = "farna_proof"
DB_USER = "farna_proof"
_CLUSTER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PLATFORM = "linux/amd64"
_VALUES_REPLICA_COUNT_ONE = "  replicaCount: 1"
_VALUES_IMAGE = "  image:"
_VALUES_PULL_POLICY_NEVER = "    pullPolicy: Never"
_VALUES_ENV = "  env:"
_ROLLOUT_TIMEOUT_240S = "--timeout=240s"


class HarnessError(RuntimeError):
    pass


def render_dind_manifest(namespace: str, image: str = DIND_LOCAL_REF) -> str:
    return f"""\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: docker-engine
  namespace: {namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: docker-engine
  template:
    metadata:
      labels:
        app: docker-engine
    spec:
      containers:
        - name: dind
          image: {image}
          imagePullPolicy: Never
          securityContext:
            privileged: true
          env:
            - name: DOCKER_TLS_CERTDIR
              value: ""
          args:
            - --host=unix:///var/run/docker.sock
            - --host=tcp://0.0.0.0:2375
          ports:
            - name: docker
              containerPort: 2375
          readinessProbe:
            exec:
              command: ["docker", "info"]
            periodSeconds: 2
            timeoutSeconds: 5
            failureThreshold: 90
---
apiVersion: v1
kind: Service
metadata:
  name: docker-engine
  namespace: {namespace}
spec:
  selector:
    app: docker-engine
  ports:
    - name: docker
      port: 2375
      targetPort: 2375
"""


def render_dependencies_manifest(namespace: str, *, db_password: str) -> str:
    return f"""\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: postgres
  namespace: {namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: postgres
  template:
    metadata:
      labels:
        app: postgres
    spec:
      containers:
        - name: postgres
          image: {POSTGRES_IMAGE}
          imagePullPolicy: IfNotPresent
          env:
            - name: POSTGRES_DB
              value: {json.dumps(DB_NAME)}
            - name: POSTGRES_USER
              value: {json.dumps(DB_USER)}
            - name: POSTGRES_PASSWORD
              value: {json.dumps(db_password)}
          ports:
            - containerPort: 5432
          readinessProbe:
            exec:
              command: ["pg_isready", "-U", {json.dumps(DB_USER)}, "-d", {json.dumps(DB_NAME)}]
            periodSeconds: 2
            timeoutSeconds: 3
            failureThreshold: 90
---
apiVersion: v1
kind: Service
metadata:
  name: postgres
  namespace: {namespace}
spec:
  selector:
    app: postgres
  ports:
    - name: postgres
      port: 5432
      targetPort: 5432
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: redis
  namespace: {namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: redis
  template:
    metadata:
      labels:
        app: redis
    spec:
      containers:
        - name: redis
          image: {REDIS_IMAGE}
          imagePullPolicy: IfNotPresent
          args: ["redis-server", "--save", ""]
          ports:
            - containerPort: 6379
          readinessProbe:
            exec:
              command: ["redis-cli", "ping"]
            periodSeconds: 2
            timeoutSeconds: 3
            failureThreshold: 90
---
apiVersion: v1
kind: Service
metadata:
  name: redis
  namespace: {namespace}
spec:
  selector:
    app: redis
  ports:
    - name: redis
      port: 6379
      targetPort: 6379
"""


def _secret_env_block(docker_host: str) -> list[str]:
    return [
        f"    FARNA_CONTROL_DOCKER_HOST: {json.dumps(docker_host)}",
        '    FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT: "1"',
        f"    FARNA_CONTROL_RUNNER_MACHINE_ID: {json.dumps(MACHINE_ID)}",
        '    RUNNER_CAPACITY_GATE_ENABLED: "true"',
        '    SAQ_RUN_RETRIES: "20"',
        '    SAQ_REENQUEUE_WINDOW: "2"',
        '    SAQ_RUN_TIMEOUT: "600"',
        '    SAQ_RUNS_QUEUE: "runs"',
    ]


def render_chart_values(
    *,
    namespace: str,
    dind_namespace: str,
    backend_repository: str,
    backend_tag: str,
    frontend_repository: str,
    frontend_tag: str,
    db_password: str,
    secret_key: str,
    fernet_key: str,
    saq_password: str,
    admin_users: str,
    postgres_port: int = 5432,
    redis_port: int = 6379,
) -> str:
    docker_host = f"tcp://docker-engine.{dind_namespace}.svc.cluster.local:2375"
    lines = [
        "namespace:",
        "  create: false",
        "resourceQuota:",
        "  enabled: false",
        "limitRange:",
        "  enabled: false",
        "podSecurity:",
        "  enforce: privileged",
        "  audit: privileged",
        "  warn: privileged",
        "postgres:",
        f"  host: {json.dumps(f'postgres.{namespace}.svc.cluster.local')}",
        f"  port: {postgres_port}",
        f"  database: {json.dumps(DB_NAME)}",
        "  username: farna_control_app",
        f"  adminUsername: {json.dumps(DB_USER)}",
        "  systemUsername: farna_control_system",
        f"  password: {json.dumps(db_password)}",
        "redis:",
        f"  host: {json.dumps(f'redis.{namespace}.svc.cluster.local')}",
        f"  port: {redis_port}",
        "  db: 0",
        "backend:",
        _VALUES_REPLICA_COUNT_ONE,
        _VALUES_IMAGE,
        f"    repository: {json.dumps(backend_repository)}",
        f"    tag: {json.dumps(backend_tag)}",
        _VALUES_PULL_POLICY_NEVER,
        "  admin:",
        f"    users: {json.dumps(admin_users)}",
        _VALUES_ENV,
        f"    SECRET_KEY: {json.dumps(secret_key)}",
        f"    FERNET_KEY: {json.dumps(fernet_key)}",
        '    SAQ_AUTH_USERNAME: "proof"',
        f"    SAQ_AUTH_PASSWORD: {json.dumps(saq_password)}",
        *_secret_env_block(docker_host),
        "saqRunner:",
        "  replicaCount: 2",
        _VALUES_IMAGE,
        f"    repository: {json.dumps(backend_repository)}",
        f"    tag: {json.dumps(backend_tag)}",
        _VALUES_PULL_POLICY_NEVER,
        _VALUES_ENV,
        *_secret_env_block(docker_host),
        '    SAQ_WORKER_CONCURRENCY: "3"',
        "saqSystem:",
        _VALUES_REPLICA_COUNT_ONE,
        _VALUES_IMAGE,
        f"    repository: {json.dumps(backend_repository)}",
        f"    tag: {json.dumps(backend_tag)}",
        _VALUES_PULL_POLICY_NEVER,
        _VALUES_ENV,
        *_secret_env_block(docker_host),
        "frontend:",
        _VALUES_REPLICA_COUNT_ONE,
        _VALUES_IMAGE,
        f"    repository: {json.dumps(frontend_repository)}",
        f"    tag: {json.dumps(frontend_tag)}",
        _VALUES_PULL_POLICY_NEVER,
        "migration:",
        "  enabled: true",
        _VALUES_IMAGE,
        f"    repository: {json.dumps(backend_repository)}",
        f"    tag: {json.dumps(backend_tag)}",
        _VALUES_PULL_POLICY_NEVER,
    ]
    return "\n".join(lines) + "\n"


def _fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _prefixed_uuid(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex}"


def _list_kind_clusters() -> set[str]:
    proc = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    if proc.returncode != 0:
        raise HarnessError(f"kind get clusters failed with exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def resolve_cluster_name(raw: str) -> str:
    cluster = raw.strip() or f"farna-helm-runners-{uuid.uuid4().hex[:8]}"
    if not _CLUSTER_NAME_RE.fullmatch(cluster):
        raise HarnessError(f"--cluster-name must be a valid kind cluster name (lowercase letters, digits, hyphens): {cluster!r}")
    return cluster


def preflight_cluster_name(cluster: str) -> None:
    if cluster in _list_kind_clusters():
        raise HarnessError(f"kind cluster {cluster!r} already exists; refusing to reuse or delete a pre-existing cluster")


def require_tools() -> None:
    for tool in ("kind", "kubectl", "helm", "docker"):
        if shutil.which(tool) is None:
            raise HarnessError(f"required tool '{tool}' is not on PATH")


@dataclass
class RunnerReplicaHarness:
    cluster: str
    context: str
    timeout: int = 300
    keep: bool = False
    cluster_owned: bool = False
    phases: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    _redactions: set[str] = field(default_factory=set)

    def _redact(self, text: str) -> str:
        value = text
        for secret in self._redactions:
            if secret:
                value = value.replace(secret, "***")
        return value

    def command(
        self,
        name: str,
        argv: list[str],
        *,
        timeout: int | None = None,
        input_bytes: bytes | None = None,
        expected: tuple[int, ...] = (0,),
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                input=input_bytes,
                capture_output=True,
                timeout=timeout or self.timeout,
                cwd=str(cwd) if cwd is not None else None,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = round(time.monotonic() - started, 3)
            self.steps.append({"name": name, "argv": [self._redact(part) for part in argv], "elapsed_seconds": elapsed, "exit_code": 124})
            raise HarnessError(f"{name} timed out after {timeout or self.timeout}s") from exc
        elapsed = round(time.monotonic() - started, 3)
        self.steps.append({"name": name, "argv": [self._redact(part) for part in argv], "elapsed_seconds": elapsed, "exit_code": proc.returncode})
        if proc.returncode not in expected:
            stderr = self._redact(proc.stderr.decode("utf-8", errors="replace")[-4000:])
            stdout = self._redact(proc.stdout.decode("utf-8", errors="replace")[-2000:])
            raise HarnessError(f"{name} exited {proc.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}")
        return proc

    def kube(self, name: str, *args: str, timeout: int | None = None, input_bytes: bytes | None = None, expected: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        return self.command(name, ["kubectl", "--context", self.context, *args], timeout=timeout, input_bytes=input_bytes, expected=expected)

    def kube_text(self, name: str, *args: str, timeout: int | None = None, input_bytes: bytes | None = None, expected: tuple[int, ...] = (0,)) -> str:
        return self.kube(name, *args, timeout=timeout, input_bytes=input_bytes, expected=expected).stdout.decode("utf-8", errors="replace")

    def helm(self, name: str, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess[bytes]:
        return self.command(name, ["helm", "--kube-context", self.context, *args], timeout=timeout)

    @contextlib.contextmanager
    def phase(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            elapsed = round(time.monotonic() - started, 3)
            self.phases.append({"phase": name, "elapsed_seconds": elapsed})
            print(f"phase: {name} ({elapsed:.1f}s)", flush=True)

    def _kind_node_container_ids(self) -> list[str]:
        proc = self.command(
            "docker-list-kind-cluster-containers",
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=io.x-k8s.kind.cluster={self.cluster}",
                "--format",
                "{{.ID}}",
            ],
            timeout=60,
        )
        return [line.strip() for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]

    def _kind_node_created_at(self, container_ids: list[str]) -> list[datetime]:
        proc = self.command(
            "docker-inspect-kind-cluster-containers",
            ["docker", "inspect", "--format", "{{.Created}}", *container_ids],
            timeout=60,
        )
        lines = [line.strip() for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
        if len(lines) != len(container_ids):
            raise HarnessError(f"docker inspect returned {len(lines)} creation timestamps for {len(container_ids)} kind cluster {self.cluster!r} containers")
        created: list[datetime] = []
        for line in lines:
            try:
                timestamp = datetime.fromisoformat(line)
            except ValueError as exc:
                raise HarnessError(f"invalid container creation timestamp {line!r} for kind cluster {self.cluster!r}") from exc
            if timestamp.tzinfo is None:
                raise HarnessError(f"container creation timestamp {line!r} for kind cluster {self.cluster!r} has no timezone")
            created.append(timestamp)
        return created

    def _claim_failed_create(self, attempt_started: datetime) -> bool:
        container_ids = self._kind_node_container_ids()
        if not container_ids:
            return False
        created = self._kind_node_created_at(container_ids)
        if any(created_at <= attempt_started for created_at in created):
            raise HarnessError(f"kind cluster {self.cluster!r} has node containers at or before this create attempt; refusing to delete a foreign cluster")
        return True

    def create_cluster(self) -> None:
        attempt_started = datetime.now(UTC)
        with self.phase("cluster-create"):
            try:
                self.command("kind-create-cluster", ["kind", "create", "cluster", "--name", self.cluster, "--wait", "180s"], timeout=300)
            except (HarnessError, OSError) as exc:
                try:
                    owns_cluster = self._claim_failed_create(attempt_started)
                except (HarnessError, OSError) as ownership_exc:
                    raise HarnessError(f"kind cluster {self.cluster!r} ownership could not be proven after create failure; refusing to delete it: {ownership_exc}; create error: {exc}") from ownership_exc
                if owns_cluster:
                    self.cluster_owned = True
                raise
            self.cluster_owned = True
            for namespace in (APP_NAMESPACE, DIND_NAMESPACE):
                self.kube(f"create-namespace-{namespace}", "create", "namespace", namespace, timeout=60)
            self.kube("wait-coredns", "-n", "kube-system", "rollout", "status", "deployment/coredns", "--timeout=120s", timeout=180)

    def prepare_images(self, image_tag: str) -> tuple[str, str]:
        backend_repo = "farna-helm-runner-proof/backend"
        frontend_repo = "farna-helm-runner-proof/frontend"
        backend_ref = f"{backend_repo}:{image_tag}"
        frontend_ref = f"{frontend_repo}:{image_tag}"
        with self.phase("images"):
            self.command(
                "docker-build-backend",
                [
                    "docker",
                    "build",
                    "--platform",
                    _PLATFORM,
                    "--provenance=false",
                    "--sbom=false",
                    "-f",
                    str(REPO_ROOT / "backend/Dockerfile"),
                    "-t",
                    backend_ref,
                    str(REPO_ROOT / "backend"),
                ],
                timeout=1800,
            )
            self.command(
                "docker-build-frontend",
                [
                    "docker",
                    "build",
                    "--platform",
                    _PLATFORM,
                    "--provenance=false",
                    "--sbom=false",
                    "-f",
                    str(REPO_ROOT / "frontend/Dockerfile.prod"),
                    "-t",
                    frontend_ref,
                    str(REPO_ROOT / "frontend"),
                ],
                timeout=1200,
            )
            self.command("kind-load-backend", ["kind", "load", "docker-image", backend_ref, "--name", self.cluster], timeout=600)
            self.command("kind-load-frontend", ["kind", "load", "docker-image", frontend_ref, "--name", self.cluster], timeout=600)
            self.command("docker-pull-postgres", ["docker", "pull", POSTGRES_IMAGE], timeout=600)
            self.command("docker-pull-redis", ["docker", "pull", REDIS_IMAGE], timeout=600)
            self.command("docker-pull-dind", ["docker", "pull", DIND_PULL_REF], timeout=900)
            self.command("docker-pull-bash", ["docker", "pull", BASH_IMAGE], timeout=300)
            self.command("docker-tag-dind", ["docker", "tag", DIND_PULL_REF, DIND_LOCAL_REF], timeout=60)
            archive = Path(tempfile.gettempdir()) / f"farna-helm-runners-deps-{uuid.uuid4().hex[:8]}.tar"
            self._redactions.add(str(archive))
            try:
                self.command(
                    "docker-save-deps",
                    ["docker", "image", "save", "--platform", _PLATFORM, "-o", str(archive), POSTGRES_IMAGE, REDIS_IMAGE, DIND_LOCAL_REF],
                    timeout=900,
                )
                self.command("kind-load-deps", ["kind", "load", "image-archive", str(archive), "--name", self.cluster], timeout=900)
            finally:
                with contextlib.suppress(OSError):
                    archive.unlink()
        return backend_repo, frontend_repo

    def load_workspace_image_into_dind(self, dind_pod: str, bash_archive: Path) -> None:
        archive_bytes = bash_archive.read_bytes()
        self.kube(
            "dind-load-workspace-image",
            "-n",
            DIND_NAMESPACE,
            "exec",
            "-i",
            dind_pod,
            "-c",
            "dind",
            "--",
            "docker",
            "load",
            input_bytes=archive_bytes,
            timeout=180,
        )

    def apply_dependencies(self, *, db_password: str, dind_manifest: Path, deps_manifest: Path, bash_archive: Path) -> str:
        dind_manifest.write_text(render_dind_manifest(DIND_NAMESPACE), encoding="utf-8")
        deps_manifest.write_text(render_dependencies_manifest(APP_NAMESPACE, db_password=db_password), encoding="utf-8")
        self._redactions.add(db_password)
        with self.phase("dependencies"):
            self.command("docker-save-workspace-image", ["docker", "save", BASH_IMAGE, "-o", str(bash_archive)], timeout=180)
            self.kube("apply-dind", "apply", "-f", str(dind_manifest), timeout=120)
            self.kube("apply-deps", "apply", "-f", str(deps_manifest), timeout=120)
            self.kube("wait-dind", "-n", DIND_NAMESPACE, "rollout", "status", "deployment/docker-engine", _ROLLOUT_TIMEOUT_240S, timeout=300)
            self.kube("wait-postgres", "-n", APP_NAMESPACE, "rollout", "status", "deployment/postgres", _ROLLOUT_TIMEOUT_240S, timeout=300)
            self.kube("wait-redis", "-n", APP_NAMESPACE, "rollout", "status", "deployment/redis", _ROLLOUT_TIMEOUT_240S, timeout=300)
            dind_pod = self.kube_text("dind-pod", "-n", DIND_NAMESPACE, "get", "pod", "-l", "app=docker-engine", "-o", "jsonpath={.items[0].metadata.name}", timeout=60).strip()
            if not dind_pod:
                raise HarnessError("could not resolve the docker-engine pod")
            self.load_workspace_image_into_dind(dind_pod, bash_archive)
            self.kube("dind-create-workspace-network", "-n", DIND_NAMESPACE, "exec", dind_pod, "-c", "dind", "--", "docker", "network", "create", WORKSPACE_NETWORK, timeout=120)
        return dind_pod

    def install_chart(self, values_path: Path) -> None:
        with self.phase("helm-install"):
            self.command("helm-lint", ["helm", "lint", str(CHART_DIR), "--values", str(values_path)], timeout=120)
            self.helm(
                "helm-install",
                "upgrade",
                "--install",
                RELEASE,
                str(CHART_DIR),
                "--namespace",
                APP_NAMESPACE,
                "--values",
                str(values_path),
                "--wait",
                "--timeout",
                "15m",
                timeout=1000,
            )
            self.kube("wait-runner-rollout", "-n", APP_NAMESPACE, "rollout", "status", "deployment/farna-control-saq-runner", "--timeout=180s", timeout=240)

    def runner_pods(self) -> list[str]:
        raw = self.kube_text(
            "get-runner-pods",
            "-n",
            APP_NAMESPACE,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/instance=farna-control,app.kubernetes.io/component=saq-runner",
            "-o",
            "json",
            timeout=60,
        )
        payload = json.loads(raw)
        names: list[str] = []
        for item in payload.get("items", []):
            status = item.get("status", {})
            if status.get("phase") != "Running":
                raise HarnessError(f"runner pod {item.get('metadata', {}).get('name')} is not Running: {status.get('phase')}")
            conditions = {condition.get("type"): condition.get("status") for condition in status.get("conditions", [])}
            if conditions.get("Ready") != "True":
                raise HarnessError(f"runner pod {item.get('metadata', {}).get('name')} is not Ready: {conditions}")
            names.append(str(item.get("metadata", {}).get("name")))
        if len(names) != 2:
            raise HarnessError(f"expected two Running Ready saq-runner pods, found {names}")
        return sorted(names)

    def run_driver(self) -> dict[str, Any]:
        backend_pod = self.kube_text(
            "get-backend-pod",
            "-n",
            APP_NAMESPACE,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/instance=farna-control,app.kubernetes.io/component=backend",
            "-o",
            "jsonpath={.items[0].metadata.name}",
            timeout=60,
        ).strip()
        if not backend_pod:
            raise HarnessError("could not resolve the backend pod")
        script_bytes = DRIVER_SCRIPT.read_bytes()
        proc = self.kube(
            "run-evidence-driver",
            "-n",
            APP_NAMESPACE,
            "exec",
            "-i",
            backend_pod,
            "-c",
            "backend",
            "--",
            "python",
            "-",
            input_bytes=script_bytes,
            timeout=600,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace")
        for line in reversed(stdout.splitlines()):
            if line.startswith(EVIDENCE_PREFIX):
                return json.loads(line[len(EVIDENCE_PREFIX) :])
        raise HarnessError(f"driver produced no evidence line\nstdout:\n{stdout[-4000:]}\nstderr:\n{proc.stderr.decode('utf-8', errors='replace')[-4000:]}")

    def collect_diagnostics(self) -> str:
        commands = [
            ("pods", ["-n", APP_NAMESPACE, "get", "pods", "-o", "wide"]),
            ("pods-dind", ["-n", DIND_NAMESPACE, "get", "pods", "-o", "wide"]),
            ("events", ["get", "events", "-A", "--sort-by=.lastTimestamp"]),
            ("saq-runner-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=saq-runner", "--tail=200", "--prefix"]),
            ("saq-system-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=saq-system", "--tail=100", "--prefix"]),
            ("backend-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=backend", "--tail=100", "--prefix"]),
        ]
        parts: list[str] = []
        for name, args in commands:
            try:
                output = self.kube_text(f"diagnostic-{name}", *args, timeout=30).strip()
            except Exception as exc:
                output = f"<diagnostic {name} failed: {exc}>"
                print(output, file=sys.stderr)
            parts.append(f"=== {name} ===\n{output}")
        return self._redact("\n\n".join(parts))

    def teardown(self) -> str:
        if self.keep:
            return "kept"
        if not self.cluster_owned:
            return "not-created"
        with self.phase("teardown"):
            result = self.command("kind-delete-cluster", ["kind", "delete", "cluster", "--name", self.cluster], timeout=240, expected=(0, 1))
            if self.cluster in _list_kind_clusters():
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                raise HarnessError(f"kind cluster {self.cluster} still exists after deletion (exit {result.returncode}): {stderr}")
        return "deleted"


def _write_evidence(evidence_dir: Path, matrix: dict[str, Any], harness: RunnerReplicaHarness) -> None:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    if matrix.get("error"):
        matrix = {**matrix, "error": harness._redact(str(matrix["error"]))}
    (evidence_dir / "matrix.json").write_text(json.dumps(matrix, indent=2, sort_keys=True), encoding="utf-8")
    (evidence_dir / "commands.jsonl").write_text("\n".join(json.dumps(step, sort_keys=True) for step in harness.steps) + "\n", encoding="utf-8")
    lines = [
        f"cluster: {harness.cluster}",
        f"passed: {matrix.get('passed', False)}",
        f"elapsed_seconds: {matrix.get('elapsed_seconds')}",
        f"teardown: {matrix.get('teardown')}",
    ]
    evidence = matrix.get("evidence") or {}
    keys = (
        "initial_worker_ids",
        "job_worker_ids",
        "peak_live_markers",
        "peak_concurrent_workspace_containers",
        "creates_per_run",
        "reset_capacity_attempts",
        "terminal_markers_final",
        "remaining_workspace_containers",
        "workspace_networks_by_run",
        "expected_machine_id",
        "workspace_machine_ids_by_run",
    )
    lines.extend(f"{key}: {json.dumps(evidence[key], sort_keys=True)}" for key in keys if key in evidence)
    if matrix.get("error"):
        lines.append(f"error: {matrix['error']}")
    (evidence_dir / "report.txt").write_text(harness._redact("\n".join(lines)) + "\n", encoding="utf-8")


def _run(args: argparse.Namespace) -> int:
    cluster = resolve_cluster_name(args.cluster_name)
    preflight_cluster_name(cluster)
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    harness = RunnerReplicaHarness(cluster=cluster, context=f"kind-{cluster}", timeout=args.timeout, keep=args.keep)
    started = time.monotonic()
    matrix: dict[str, Any] = {"shape": "helm-runner-replicas", "cluster": cluster, "chart": str(CHART_DIR)}
    temp_dir = Path(tempfile.mkdtemp(prefix="helm-runner-replicas-values-"))
    try:
        image_tag = f"proof-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        db_password = _prefixed_uuid("proof-db-")
        secret_key = uuid.uuid4().hex + uuid.uuid4().hex
        fernet_key = _fernet_key()
        saq_password = uuid.uuid4().hex
        admin_password = _prefixed_uuid("Proof-")
        harness._redactions.update({db_password, secret_key, fernet_key, saq_password, admin_password})
        harness.create_cluster()
        backend_repo, frontend_repo = harness.prepare_images(image_tag)
        dind_manifest = temp_dir / "dind.yaml"
        deps_manifest = temp_dir / "deps.yaml"
        bash_archive = temp_dir / "bash52.tar"
        harness.apply_dependencies(db_password=db_password, dind_manifest=dind_manifest, deps_manifest=deps_manifest, bash_archive=bash_archive)
        values_path = temp_dir / "values.yaml"
        values_path.write_text(
            render_chart_values(
                namespace=APP_NAMESPACE,
                dind_namespace=DIND_NAMESPACE,
                backend_repository=backend_repo,
                backend_tag=image_tag,
                frontend_repository=frontend_repo,
                frontend_tag=image_tag,
                db_password=db_password,
                secret_key=secret_key,
                fernet_key=fernet_key,
                saq_password=saq_password,
                admin_users=f"admin@proof.test:{admin_password}",
            ),
            encoding="utf-8",
        )
        harness.install_chart(values_path)
        runner_pods = harness.runner_pods()
        evidence = harness.run_driver()
        validate_evidence(evidence)
        matrix.update(
            {
                "runner_pods": runner_pods,
                "runner_replica_count": len(runner_pods),
                "backend_image": f"{backend_repo}:{image_tag}",
                "frontend_image": f"{frontend_repo}:{image_tag}",
                "evidence": evidence,
                "passed": True,
            }
        )
    except (HarnessError, EvidenceError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        matrix["passed"] = False
        matrix["error"] = harness._redact(f"{type(exc).__name__}: {exc}")
        if harness.cluster_owned:
            try:
                (evidence_dir / "diagnostics.txt").write_text(harness.collect_diagnostics(), encoding="utf-8")
            except OSError as diag_exc:
                print(f"could not write diagnostics: {diag_exc}", file=sys.stderr)
    finally:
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
        _write_evidence(evidence_dir, matrix, harness)
        print((evidence_dir / "report.txt").read_text(encoding="utf-8"), flush=True)
        if matrix.get("error"):
            print(f"helm runner replica proof failed: {harness._redact(str(matrix['error']))}", file=sys.stderr)
    return 0 if matrix.get("passed") else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live kind proof for two Helm saq-runner replicas on one shared runs queue.")
    parser.add_argument("--cluster-name", default="", help="kind cluster name (blank = unique generated name)")
    parser.add_argument("--evidence-dir", type=Path, default=Path(tempfile.gettempdir()) / "helm-runner-replicas-evidence")
    parser.add_argument("--timeout", type=int, default=300, help="default per-command timeout in seconds")
    parser.add_argument("--keep", action="store_true", help="leave the kind cluster in place for debugging")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        require_tools()
        return _run(args)
    except (HarnessError, OSError) as exc:
        print(f"helm runner replica proof could not start: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
