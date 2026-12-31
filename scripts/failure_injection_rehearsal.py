#!/usr/bin/env python3
"""Kind failure-injection rehearsal for the Kubernetes reference topology (FAR-3140).

Creates a throwaway two-node kind cluster, installs an in-cluster Postgres 16
and Redis 8 (the chart ships neither; this fixture pins them to one node so a
node drain does not evict the dependencies), installs the Helm chart with its
default values (backend pod count 2, PDB minAvailable 1, maxSurge 1 /
maxUnavailable 0, per-workload grace periods, migration Job — deferred topology
design evidence, PKG-10, not a Beta or v1 supported topology), seeds real state
through the REST API, and injects the FAR-3140 failure cases:

1. backend-pod-kill      - force-delete one backend pod mid-request;
2. worker-graceful-stop  - SIGTERM (pod delete) a runs worker mid-run;
3. worker-hard-kill      - SIGKILL (force delete) a runs worker mid-run;
4. node-drain            - kubectl drain with the PodDisruptionBudget in place;
5. postgres-restart      - restart the single Postgres instance (NOT a failover);
6. redis-restart         - restart the single volatile Redis instance (NOT a failover);
7. migration-db-failure  - kill Postgres repeatedly while a real Helm pre-upgrade
                           migration Job runs `alembic upgrade heads` from the
                           previous published release to the current backend image.

Every case records an in-cluster request loop (`/api/v1/deployment` + `/healthz/ready`),
observed recovery times, error counts, lost/duplicated committed work, RTO/RPO and a
verdict from the pure logic in ``scripts/failure_injection_lib.py``. Evidence
(machine-readable matrix.json, human report.txt, redacted commands.jsonl, client logs)
is written to --evidence-dir. The kind cluster is deleted in a finally block.

This rehearsal is truthful about substitutions:

* The Postgres and Redis failure cases restart a single instance; they do NOT
  perform a primary-to-standby failover. Recovery targets that need a standby
  require customer-operated PostgreSQL and Redis replication — deferred
  topology design evidence (PKG-10), not a Beta or v1 supported topology —
  named in the report.
* The Helm chart takes a pre-upgrade database snapshot from its migration Job on
  a separate PVC (FAR-2675). The migration case records the actual K ->
  rolled-back -> fix-forward behaviour and does not simulate data corruption or
  a restore from that snapshot.
* The real product backend image is used for application pods; the slow in-flight node
  is a real REST connector node bound to an in-cluster slow HTTP service (45s response)
  rather than a model call.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import platform
import secrets
import shutil
import socket
import subprocess  # nosec B404 - fixed argv lists, never a shell
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from failure_injection_lib import (  # noqa: E402
    CASE_TITLES,
    CONTRACT_BOUNDARY,
    GRACEFUL_HANDBACK_CEILING_SECONDS,
    REQUIRED_INFRASTRUCTURE,
    CaseResult,
    Evidence,
    RequestMeasurement,
    count_stub_events,
    derive_stub_executions,
    evaluate_case,
    observed_rpo,
    parse_case_selection,
    parse_request_log,
    parse_worker_stats_zrange,
    redact,
    render_report,
    summarise_redis_timeline,
    utc_now,
)

CHART_DIR = REPO_ROOT / "deploy/helm/farna-control"
DEFAULT_RELEASE_TAG = "v0.4.10"
RELEASE_NAME = "fi"
NAMESPACE = "farna-fi"
DEPS_NAMESPACE = "farna-fi-deps"
MIGRATE_NAMESPACE = "farna-fi-migrate"
MIGRATE_RELEASE = "fim"
POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:8-alpine"
APP_NAME = "farna-control"
DEFAULT_ADMIN_EMAIL = "admin@farna.dev"
SLOW_DELAY_SECONDS = 45
READY_WAIT_SECONDS = 480
GRACEFUL_WORKER_WAIT_SECONDS = 420
HARD_KILL_WORKER_WAIT_SECONDS = 720.0
HARD_KILL_RECOVERY_BOUND_SECONDS = 660.0  # 2 x SAQ_JOB_HEARTBEAT (600) + reconcile tick (60)
HAND_BACK_BOUND_SECONDS = GRACEFUL_HANDBACK_CEILING_SECONDS

BUILD_PLATFORM = "linux/amd64"
APPS_API_VERSION = "apps/v1"
HOSTNAME_LABEL = "kubernetes.io/hostname"
POSTGRES_SELECTOR = "app=fi-postgres"
REDIS_SELECTOR = "app=fi-redis"
KUBECTL_TIMEOUT_180S = "--timeout=180s"
WAIT_FALSE_ARG = "--wait=false"
VALUES_FILENAME = "values.yaml"
VALUES_IMAGE_KEY = "  image:"
VALUES_PULL_POLICY = "    pullPolicy: IfNotPresent"
VALUES_ENV_KEY = "  env:"
VALUES_SSRF_LINE = '    SSRF_ALLOW_PRIVATE_RANGES: "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"'
VALUES_SINGLE_REPLICA = "  replicaCount: 1"
PIPELINES_API_PATH = "/api/v1/pipelines"
SLOW_STUB_SCHEME = "http"

SLOW_STUB_SCRIPT = """\
import http.server, socketserver, sys, time

default_delay = float(sys.argv[1]) if len(sys.argv) > 1 else 45.0


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    def do_PUT(self):
        self._serve()

    def _serve(self):
        path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length:
            self.rfile.read(length)
        delay = 0.0 if path.endswith("/fast") else default_delay
        sys.stdout.write("START %s %.3f\\n" % (path, time.time()))
        sys.stdout.flush()
        if delay > 0:
            time.sleep(delay)
        body = b'{"ok": true}'
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            sys.stdout.write("DONE %s %.3f\\n" % (path, time.time()))
        except (BrokenPipeError, ConnectionResetError, OSError):
            sys.stdout.write("ABORT %s %.3f\\n" % (path, time.time()))
        sys.stdout.flush()

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


Server(("0.0.0.0", 8000), Handler).serve_forever()
"""

CLIENT_SCRIPT = """\
import http.client, sys, time, urllib.parse

primary = sys.argv[1]
ready = sys.argv[2]
duration = float(sys.argv[3])
interval = float(sys.argv[4])
request_timeout = float(sys.argv[5]) if len(sys.argv) > 5 else 5.0


def _emit(line):
    print(line, flush=True)


def _close(conn):
    try:
        conn.close()
    except Exception:
        pass


def probe(url, *, capture_body=False):
    parsed = urllib.parse.urlsplit(url)
    started = time.time()
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=request_timeout)
    try:
        conn.connect()
    except Exception as exc:
        _emit("ERR %.3f %s phase=connect elapsed=%.3f %s: %s" % (time.time(), url, time.time() - started, type(exc).__name__, str(exc)[:160]))
        _close(conn)
        return 0
    try:
        conn.request("GET", parsed.path or "/", headers={"Connection": "close"})
        response = conn.getresponse()
        body = response.read()
        elapsed = time.time() - started
        if elapsed >= 1.0:
            _emit("SLOW %.3f %s %d %.3f" % (time.time(), url, response.status, elapsed))
        if capture_body and response.status != 200:
            snippet = body[:400].decode("utf-8", errors="replace").replace("\\\\n", " ")
            _emit("BODY %.3f %s %d %s" % (time.time(), url, response.status, snippet))
        return response.status
    except Exception as exc:
        _emit("ERR %.3f %s phase=response elapsed=%.3f %s: %s" % (time.time(), url, time.time() - started, type(exc).__name__, str(exc)[:160]))
        return 0
    finally:
        _close(conn)


end = time.time() + duration
while time.time() < end:
    at = time.time()
    code = probe(primary)
    rcode = "-" if ready == "-" else str(probe(ready, capture_body=True))
    _emit("REQ %.3f %d %s" % (at, code, rcode))
    if interval > 0:
        time.sleep(interval)
_emit("SUMMARY done")
"""


class RehearsalError(RuntimeError):
    """A mandatory rehearsal operation failed (not a case verdict)."""


def _tail(text: str, lines: int = 8, limit: int = 1200) -> str:
    kept = [line for line in text.strip().splitlines() if line.strip()][-lines:]
    return "\n".join(kept)[:limit]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _split_image(ref: str) -> tuple[str, str]:
    base = ref.split("@", 1)[0]
    last = base.rsplit("/", 1)[-1]
    if ":" not in last:
        raise RehearsalError(f"image reference must carry an explicit tag: {ref!r}")
    repo, tag = base.rsplit(":", 1)
    return repo, tag


def _fernet_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


class PortForward:
    """One kubectl port-forward process, restartable and always terminated on cleanup."""

    def __init__(self, context: str, namespace: str, service: str) -> None:
        self.context = context
        self.namespace = namespace
        self.service = service
        self.port = _free_port()
        self.process: subprocess.Popen[str] | None = None

    def start(self, timeout: float = 45.0) -> int:
        argv = [
            "kubectl",
            "--context",
            self.context,
            "-n",
            self.namespace,
            "port-forward",
            f"service/{self.service}",
            f"{self.port}:8000",
        ]
        self.process = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)  # noqa: S603
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                stderr = self.process.stderr.read() if self.process.stderr else ""
                raise RehearsalError(f"port-forward {self.namespace}/{self.service} exited early: {stderr.strip()}")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), timeout=0.25):
                return self.port
            time.sleep(0.2)
        self.stop()
        raise RehearsalError(f"port-forward {self.namespace}/{self.service} did not listen on 127.0.0.1:{self.port} within {timeout}s")

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def ensure(self) -> int:
        if not self.alive():
            self.stop()
            self.port = _free_port()
            return self.start()
        return self.port

    def stop(self) -> None:
        proc = self.process
        self.process = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)


def _service_endpoint_name(endpoint: dict[str, Any]) -> str:
    """Name of a ready Service endpoint (targetRef name, else first address)."""
    conditions = endpoint.get("conditions") or {}
    if conditions.get("ready") is False:
        return ""
    target = (endpoint.get("targetRef") or {}).get("name")
    address = (endpoint.get("addresses") or [None])[0]
    return str(target or address or "")


class _RedisTimelineSampler(threading.Thread):
    """Sample Redis, Service endpoints, worker keys and per-replica readiness.

    Runs in a background thread for the duration of the redis-restart case so
    the evidence records not only the request loop's status codes but which
    readiness sub-checks flipped, when the Service lost its endpoints and when
    the SAQ worker stats keys reappeared. Probe reads run directly against the
    pods; like the kubelet and the request-loop client they evaluate readiness
    (the consecutive-probe counters advance per evaluation).
    """

    def __init__(self, rehearsal: Rehearsal, redis_pod: str, backend_pods: list[str], *, interval: float = 1.0) -> None:
        super().__init__(daemon=True)
        self._rehearsal = rehearsal
        self._redis_pod = redis_pod
        self._backend_pods = list(backend_pods)
        self._interval = interval
        self._stop_event = threading.Event()
        self.samples: list[dict[str, Any]] = []

    def stop(self) -> list[dict[str, Any]]:
        self._stop_event.set()
        self.join(timeout=30)
        return list(self.samples)

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                sample = self._rehearsal._sample_redis_timeline(self._redis_pod, self._backend_pods)
            except Exception as exc:
                sample = {"at": time.time(), "error": f"{type(exc).__name__}: {exc}"}
            self.samples.append(sample)
            self._stop_event.wait(self._interval)


class Rehearsal:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.selected_cases: tuple[str, ...] = parse_case_selection(getattr(args, "cases", ""))
        self.evidence_dir = args.evidence_dir.resolve()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        chart_dir = getattr(args, "chart_dir", None)
        self.chart_dir = chart_dir.resolve() if chart_dir is not None else CHART_DIR
        self.cluster = args.cluster_name.strip() or f"farna-fi-{uuid.uuid4().hex[:8]}"
        self.context = f"kind-{self.cluster}"
        self.cluster_created = False
        self.phases: list[dict[str, Any]] = []
        self.started = time.monotonic()
        self.temp_dirs: list[Path] = []
        self.port_forwards: list[PortForward] = []

        # Generated per-run credentials, never written to the evidence directory.
        self.db_password = f"FiDb-{uuid.uuid4().hex}"
        self.secret_key = secrets.token_urlsafe(48)
        self.fernet_key = _fernet_key()
        self.saq_password = secrets.token_urlsafe(24)
        self.admin_password = f"FiAdmin-{uuid.uuid4().hex}"
        self.connector_token = f"FiConnector-{uuid.uuid4().hex}"
        self.evidence = Evidence(
            self.evidence_dir,
            secrets={
                self.db_password,
                self.secret_key,
                self.fernet_key,
                self.saq_password,
                self.admin_password,
                self.connector_token,
            },
        )

        self.release_tag = args.release_tag
        self.app_backend_image = args.app_backend_image or ""
        self.app_frontend_image = args.app_frontend_image or ""
        self.release_backend_image = f"ghcr.io/farnalabs/farna-control/backend:{self.release_tag}"
        self.release_frontend_image = f"ghcr.io/farnalabs/farna-control/frontend:{self.release_tag}"

        self.backend_service = f"{RELEASE_NAME}-{APP_NAME}-backend"
        self.slow_stub_pod = ""
        self.slow_stub_deployment = "slow-stub"
        self.api = PortForward(self.context, NAMESPACE, self.backend_service)

        self.admin_token = ""
        self.pipeline_manual = ""
        self.schema_id = ""
        self.completed_run_id = ""
        self.manual_review_id = ""
        self.connector_id = ""
        self.pipeline_runs: dict[str, str] = {}
        self.seeded: dict[str, Any] = {}
        self.deps_node = ""
        self.backend_image_digest = ""
        self.migration_evidence_key_pem = ""
        self.results: list[CaseResult] = []
        self.client_namespaces: dict[str, str] = {}
        self.client_logs: dict[str, str] = {}
        self._active_samplers: list[dict[str, Any]] = []
        self.phase_error: Exception | None = None
        self._migration_lock_proc: subprocess.Popen[str] | None = None

    # -- process / evidence helpers --------------------------------------

    @contextlib.contextmanager
    def phase(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic() - started
            self.phases.append({"phase": name, "elapsed_seconds": round(elapsed, 3)})
            print(f"phase: {name} ({elapsed:.1f}s)", flush=True)

    def redact(self, text: str) -> str:
        return redact(text, self.evidence.secrets)

    def cmd(
        self,
        name: str,
        argv: list[str],
        *,
        timeout: float = 120.0,
        check: bool = True,
        record: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        try:
            # Fixed argv lists, never a shell.
            proc = subprocess.run(  # noqa: S603
                argv,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                input=input_text,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if record:
                self.evidence.record(name, argv, -9, "", f"TIMEOUT after {timeout}s", outcome="timeout")
            raise RehearsalError(f"{name} timed out after {timeout}s") from exc
        except OSError as exc:
            if record:
                self.evidence.record(name, argv, -1, "", str(exc), outcome="os_error")
            raise RehearsalError(f"{name} could not start: {exc}") from exc
        elapsed = time.monotonic() - started
        if record:
            self.evidence.record(
                name,
                argv,
                proc.returncode,
                proc.stdout or "",
                proc.stderr or "",
                outcome=f"ok ({elapsed:.1f}s)" if proc.returncode == 0 else f"exit:{proc.returncode}",
            )
        if check and proc.returncode != 0:
            cause = self.redact(_tail(proc.stderr or proc.stdout or ""))
            raise RehearsalError(f"{name} failed with exit {proc.returncode}: {cause}")
        return proc

    def kube(self, name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.cmd(name, ["kubectl", "--context", self.context, *args], **kwargs)

    def helm(self, name: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.cmd(name, ["helm", "--kube-context", self.context, *args], **kwargs)

    def apply_json(self, name: str, manifest: dict[str, Any], *, namespace: str | None = None, timeout: float = 60.0) -> None:
        argv = ["kubectl", "--context", self.context, "apply", "-f", "-"]
        if namespace:
            argv[3:3] = ["-n", namespace]
        self.cmd(name, argv, input_text=json.dumps(manifest), timeout=timeout)

    def wait_for(
        self,
        name: str,
        predicate: Callable[[], Any],
        *,
        timeout: float,
        interval: float = 2.0,
        description: str,
    ) -> Any:
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        raise RehearsalError(f"{name}: timed out after {timeout}s waiting for {description}; last={last!r}")

    # -- cluster / image plumbing ---------------------------------------

    def preflight_cluster_name(self) -> None:
        proc = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True, timeout=60, check=False)  # noqa: S607
        if proc.returncode != 0:
            raise RehearsalError(f"kind get clusters failed: {proc.stderr.strip() or proc.stdout.strip()}")
        existing = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        if self.cluster in existing:
            raise RehearsalError(f"kind cluster {self.cluster!r} already exists; refusing to reuse or delete a pre-existing cluster")

    def create_cluster(self) -> None:
        with self.phase("cluster-create"):
            self.preflight_cluster_name()
            config = {
                "kind": "Cluster",
                "apiVersion": "kind.x-k8s.io/v1alpha4",
                "nodes": [{"role": "control-plane"}, {"role": "worker"}],
            }
            config_dir = Path(tempfile.mkdtemp(prefix="fi-kind-"))
            self.temp_dirs.append(config_dir)
            config_file = config_dir / "kind.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")
            self.cmd(
                "kind-create-cluster",
                ["kind", "create", "cluster", "--name", self.cluster, "--config", str(config_file), "--wait", "180s"],
                timeout=360,
            )
            self.cluster_created = True
            self.kube("kubectl-wait-nodes", "wait", "--for=condition=Ready", "nodes", "--all", KUBECTL_TIMEOUT_180S, timeout=200)
            self.kube(
                "kind-untaint-control-plane",
                "taint",
                "nodes",
                "--all",
                "node-role.kubernetes.io/control-plane:NoSchedule-",
                check=False,
                timeout=60,
            )
            for namespace in (NAMESPACE, DEPS_NAMESPACE, MIGRATE_NAMESPACE):
                self.apply_json(
                    f"namespace-create-{namespace}",
                    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
                )

    def nodes(self) -> list[str]:
        proc = self.kube("get-nodes", "get", "nodes", "-o", "json", timeout=60, record=False)
        data = json.loads(proc.stdout)
        return sorted(item["metadata"]["name"] for item in data.get("items", []))

    def ensure_local_image(self, ref: str) -> None:
        inspect = subprocess.run(["docker", "image", "inspect", ref], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603, S607
        if inspect.returncode == 0:
            return
        print(f"image absent locally, pulling {ref}", flush=True)
        self.cmd(f"docker-pull-{ref}", ["docker", "pull", ref], timeout=1200)

    def resolve_images(self) -> None:
        with self.phase("images-resolve-build"):
            if not self.app_backend_image:
                self.app_backend_image = f"farna-fi/backend:head-{uuid.uuid4().hex[:8]}"
                self.cmd(
                    "docker-build-backend-head",
                    [
                        "docker",
                        "build",
                        "--platform",
                        BUILD_PLATFORM,
                        "--provenance=false",
                        "--sbom=false",
                        "-f",
                        str(REPO_ROOT / "backend/Dockerfile"),
                        "-t",
                        self.app_backend_image,
                        str(REPO_ROOT / "backend"),
                    ],
                    timeout=2400,
                )
            if not self.app_frontend_image:
                self.app_frontend_image = f"farna-fi/frontend:head-{uuid.uuid4().hex[:8]}"
                self.cmd(
                    "docker-build-frontend-head",
                    [
                        "docker",
                        "build",
                        "--platform",
                        BUILD_PLATFORM,
                        "--provenance=false",
                        "--sbom=false",
                        "-f",
                        str(REPO_ROOT / "frontend/Dockerfile.prod"),
                        "-t",
                        self.app_frontend_image,
                        str(REPO_ROOT / "frontend"),
                    ],
                    timeout=2400,
                )
            refs = sorted(
                {
                    self.app_backend_image,
                    self.app_frontend_image,
                    self.release_backend_image,
                    self.release_frontend_image,
                    POSTGRES_IMAGE,
                    REDIS_IMAGE,
                }
            )
            for ref in refs:
                self.ensure_local_image(ref)
            inspect = subprocess.run(  # noqa: S603
                ["docker", "image", "inspect", "--format", "{{.Id}}", self.app_backend_image],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.backend_image_digest = inspect.stdout.strip()
        key_dir = Path(tempfile.mkdtemp(prefix="fi-evidence-key-"))
        self.temp_dirs.append(key_dir)
        key_path = key_dir / "evidence-signing-key.pem"
        self.cmd(
            "generate-evidence-signing-key",
            ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key_path)],
            timeout=60,
        )
        self.migration_evidence_key_pem = key_path.read_text(encoding="utf-8")
        self.evidence.add_secret(self.migration_evidence_key_pem)

    def load_images(self) -> None:
        with self.phase("images-load"):
            single = sorted(
                {
                    self.app_backend_image,
                    self.app_frontend_image,
                    self.release_backend_image,
                    self.release_frontend_image,
                }
            )
            for ref in single:
                safe = "".join(ch if ch.isalnum() else "-" for ch in ref.lower())[-60:]
                self.cmd(f"kind-load-{safe}", ["kind", "load", "docker-image", ref, "--name", self.cluster], timeout=1200)
            deps_dir = Path(tempfile.mkdtemp(prefix="fi-deps-"))
            self.temp_dirs.append(deps_dir)
            archive = deps_dir / "deps.tar"
            self.cmd(
                "docker-save-deps",
                ["docker", "image", "save", "--platform", BUILD_PLATFORM, "-o", str(archive), POSTGRES_IMAGE, REDIS_IMAGE],
                timeout=600,
            )
            self.cmd("kind-load-deps", ["kind", "load", "image-archive", str(archive), "--name", self.cluster], timeout=900)

    # -- postgres / redis fixtures --------------------------------------

    def _postgres_manifests(self, namespace: str, *, node: str, password: str, database: str) -> list[dict[str, Any]]:
        labels = {"app": "fi-postgres"}
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "postgres", "namespace": namespace},
            "spec": {"selector": labels, "ports": [{"name": "postgres", "port": 5432, "targetPort": 5432}]},
        }
        deployment = {
            "apiVersion": APPS_API_VERSION,
            "kind": "Deployment",
            "metadata": {"name": "postgres", "namespace": namespace},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "nodeSelector": {HOSTNAME_LABEL: node},
                        "containers": [
                            {
                                "name": "postgres",
                                "image": POSTGRES_IMAGE,
                                "imagePullPolicy": "IfNotPresent",
                                "env": [
                                    {"name": "POSTGRES_DB", "value": database},
                                    {"name": "POSTGRES_USER", "value": "farna_control"},
                                    {"name": "POSTGRES_PASSWORD", "value": password},
                                ],
                                "ports": [{"containerPort": 5432}],
                                "readinessProbe": {
                                    "exec": {"command": ["pg_isready", "-U", "farna_control", "-d", database]},
                                    "periodSeconds": 2,
                                    "timeoutSeconds": 3,
                                    "failureThreshold": 60,
                                },
                                "volumeMounts": [{"name": "data", "mountPath": "/var/lib/postgresql/data"}],
                            }
                        ],
                        "volumes": [{"name": "data", "emptyDir": {}}],
                    },
                },
            },
        }
        return [service, deployment]

    def _redis_manifests(self, namespace: str, *, node: str) -> list[dict[str, Any]]:
        labels = {"app": "fi-redis"}
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "redis", "namespace": namespace},
            "spec": {"selector": labels, "ports": [{"name": "redis", "port": 6379, "targetPort": 6379}]},
        }
        deployment = {
            "apiVersion": APPS_API_VERSION,
            "kind": "Deployment",
            "metadata": {"name": "redis", "namespace": namespace},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "nodeSelector": {HOSTNAME_LABEL: node},
                        "containers": [
                            {
                                "name": "redis",
                                "image": REDIS_IMAGE,
                                "imagePullPolicy": "IfNotPresent",
                                "args": ["redis-server", "--save", "", "--appendonly", "no"],
                                "ports": [{"containerPort": 6379}],
                                "readinessProbe": {
                                    "exec": {"command": ["redis-cli", "ping"]},
                                    "periodSeconds": 2,
                                    "timeoutSeconds": 3,
                                    "failureThreshold": 60,
                                },
                            }
                        ],
                    },
                },
            },
        }
        return [service, deployment]

    def deploy_dependencies(self) -> None:
        with self.phase("dependencies"):
            nodes = self.nodes()
            if len(nodes) < 2:
                raise RehearsalError(f"expected a 2-node kind cluster, got nodes {nodes!r}")
            self.deps_node = nodes[0]
            manifests = [
                *self._postgres_manifests(DEPS_NAMESPACE, node=self.deps_node, password=self.db_password, database="farna_control"),
                *self._redis_manifests(DEPS_NAMESPACE, node=self.deps_node),
            ]
            for item in manifests:
                self.apply_json(f"apply-{item['kind'].lower()}-{item['metadata']['name']}", item)
            for name in ("postgres", "redis"):
                self.kube(f"wait-deps-{name}", "-n", DEPS_NAMESPACE, "rollout", "status", f"deployment/{name}", KUBECTL_TIMEOUT_180S, timeout=200)
            pg_pod = self.pod_name(DEPS_NAMESPACE, POSTGRES_SELECTOR)
            self.psql(DEPS_NAMESPACE, pg_pod, "SELECT 1")
            redis_pod = self.pod_name(DEPS_NAMESPACE, REDIS_SELECTOR)
            pong = self.kube("redis-ping", "-n", DEPS_NAMESPACE, "exec", redis_pod, "--", "redis-cli", "ping", timeout=30).stdout.strip()
            if pong != "PONG":
                raise RehearsalError(f"in-cluster Redis did not answer PING: {pong!r}")

    def pod_name(self, namespace: str, selector: str) -> str:
        proc = self.kube(
            "get-pod-name",
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            selector,
            "-o",
            "jsonpath={.items[0].metadata.name}",
            timeout=60,
            record=False,
        )
        name = proc.stdout.strip()
        if not name:
            raise RehearsalError(f"no pod matched selector {selector!r} in namespace {namespace}")
        return name

    def pods(self, namespace: str, selector: str) -> list[dict[str, Any]]:
        proc = self.kube("get-pods", "-n", namespace, "get", "pods", "-l", selector, "-o", "json", timeout=60, record=False)
        return list(json.loads(proc.stdout).get("items") or [])

    def all_pods(self, namespace: str) -> list[dict[str, Any]]:
        proc = self.kube("get-all-pods", "-n", namespace, "get", "pods", "-o", "json", timeout=60, record=False)
        return list(json.loads(proc.stdout).get("items") or [])

    def get_pod(self, namespace: str, name: str) -> dict[str, Any]:
        proc = self.kube("get-pod", "-n", namespace, "get", "pod", name, "-o", "json", timeout=60, record=False, check=False)
        if proc.returncode != 0:
            return {}
        return json.loads(proc.stdout)

    def pod_ready(self, pod: dict[str, Any]) -> bool:
        return any(condition.get("type") == "Ready" and condition.get("status") == "True" for condition in (pod.get("status") or {}).get("conditions") or [])

    def deployment_ready(self, namespace: str, name: str, replicas: int) -> bool:
        proc = self.kube("get-deploy", "-n", namespace, "get", "deployment", name, "-o", "json", timeout=60, record=False, check=False)
        if proc.returncode != 0:
            return False
        status = json.loads(proc.stdout).get("status") or {}
        return int(status.get("readyReplicas") or 0) >= replicas and int(status.get("availableReplicas") or 0) >= replicas

    def wait_deployment_ready(self, namespace: str, name: str, replicas: int, timeout: float = 300.0) -> None:
        self.wait_for(
            f"wait-{name}",
            lambda: self.deployment_ready(namespace, name, replicas),
            timeout=timeout,
            interval=2.0,
            description=f"deployment/{name} to have {replicas} ready replicas",
        )

    def psql(self, namespace: str, pod: str, statement: str, *, timeout: float = 30.0, record: bool = False) -> str:
        proc = self.kube(
            "psql",
            "-n",
            namespace,
            "exec",
            pod,
            "--",
            "psql",
            "-U",
            "farna_control",
            "-d",
            "farna_control",
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
            "-c",
            statement,
            timeout=timeout,
            record=record,
        )
        return proc.stdout.strip()

    # -- helm values / install ------------------------------------------

    def values_text(
        self,
        *,
        backend_image: str,
        frontend_image: str,
        postgres_host: str,
        database: str,
        backend_replicas: int = 2,
        hook_delete_policy: str = "before-hook-creation,hook-succeeded,hook-failed",
        extra_env: dict[str, str] | None = None,
        redis_host: str | None = None,
        evidence_mint: bool = True,
    ) -> str:
        backend_repo, backend_tag = _split_image(backend_image)
        frontend_repo, frontend_tag = _split_image(frontend_image)
        extra_env = extra_env or {}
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
            f"  host: {postgres_host}",
            "  port: 5432",
            f"  database: {database}",
            "  username: farna_control_app",
            "  adminUsername: farna_control",
            "  systemUsername: farna_control_system",
            f"  password: {json.dumps(self.db_password)}",
            "redis:",
            "  embedded: false",
            f"  host: {redis_host or f'redis.{DEPS_NAMESPACE}.svc.cluster.local'}",
            "  port: 6379",
            "  db: 0",
            '  password: ""',
            "backend:",
            f"  replicaCount: {backend_replicas}",
            VALUES_IMAGE_KEY,
            f"    repository: {backend_repo}",
            f"    tag: {json.dumps(backend_tag)}",
            VALUES_PULL_POLICY,
            "  affinity:",
            "    podAntiAffinity:",
            "      preferredDuringSchedulingIgnoredDuringExecution:",
            "        - weight: 100",
            "          podAffinityTerm:",
            "            topologyKey: kubernetes.io/hostname",
            "            labelSelector:",
            "              matchLabels:",
            "                app.kubernetes.io/component: backend",
            VALUES_ENV_KEY,
            f"    SECRET_KEY: {json.dumps(self.secret_key)}",
            f"    FERNET_KEY: {json.dumps(self.fernet_key)}",
            '    SAQ_AUTH_USERNAME: "fi-admin"',
            f"    SAQ_AUTH_PASSWORD: {json.dumps(self.saq_password)}",
            VALUES_SSRF_LINE,
        ]
        for key, value in extra_env.items():
            lines.append(f"    {key}: {json.dumps(value)}")
        lines += [
            "  admin:",
            f"    users: {json.dumps(f'{DEFAULT_ADMIN_EMAIL}:{self.admin_password}')}",
            "frontend:",
            VALUES_SINGLE_REPLICA,
            VALUES_IMAGE_KEY,
            f"    repository: {frontend_repo}",
            f"    tag: {json.dumps(frontend_tag)}",
            VALUES_PULL_POLICY,
            "saqRunner:",
            VALUES_SINGLE_REPLICA,
            VALUES_IMAGE_KEY,
            f"    repository: {backend_repo}",
            f"    tag: {json.dumps(backend_tag)}",
            VALUES_PULL_POLICY,
            VALUES_ENV_KEY,
            VALUES_SSRF_LINE,
            "saqSystem:",
            VALUES_SINGLE_REPLICA,
            VALUES_IMAGE_KEY,
            f"    repository: {backend_repo}",
            f"    tag: {json.dumps(backend_tag)}",
            VALUES_PULL_POLICY,
            VALUES_ENV_KEY,
            VALUES_SSRF_LINE,
            "migration:",
            "  enabled: true",
            f"  hookDeletePolicy: {json.dumps(hook_delete_policy)}",
            VALUES_IMAGE_KEY,
            f"    repository: {backend_repo}",
            f"    tag: {json.dumps(backend_tag)}",
            VALUES_PULL_POLICY,
            "evidenceSigningKey:",
            f"  mint: {'true' if evidence_mint else 'false'}",
            "",
        ]
        return "\n".join(lines)

    def write_temp_file(self, prefix: str, name: str, content: str) -> Path:
        directory = Path(tempfile.mkdtemp(prefix=prefix))
        directory.chmod(0o700)
        self.temp_dirs.append(directory)
        path = directory / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o600)
        return path

    def install_app(self) -> None:
        with self.phase("helm-install-app"):
            values = self.write_temp_file(
                "fi-values-",
                VALUES_FILENAME,
                self.values_text(
                    backend_image=self.app_backend_image,
                    frontend_image=self.app_frontend_image,
                    postgres_host=f"postgres.{DEPS_NAMESPACE}.svc.cluster.local",
                    database="farna_control",
                    backend_replicas=2,
                ),
            )
            self.helm(
                "helm-install-fi",
                "install",
                RELEASE_NAME,
                str(self.chart_dir),
                "--namespace",
                NAMESPACE,
                "--values",
                str(values),
                "--wait",
                "--timeout",
                "15m",
                timeout=960,
            )

    def deploy_slow_stub(self) -> None:
        with self.phase("slow-stub-deploy"):
            deployment = {
                "apiVersion": APPS_API_VERSION,
                "kind": "Deployment",
                "metadata": {"name": self.slow_stub_deployment, "namespace": NAMESPACE},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "slow-stub"}},
                    "template": {
                        "metadata": {"labels": {"app": "slow-stub"}},
                        "spec": {
                            "nodeSelector": {HOSTNAME_LABEL: self.deps_node},
                            "containers": [
                                {
                                    "name": "slow",
                                    "image": self.app_backend_image,
                                    "imagePullPolicy": "IfNotPresent",
                                    "command": ["python", "-c", SLOW_STUB_SCRIPT, str(SLOW_DELAY_SECONDS)],
                                    "ports": [{"containerPort": 8000}],
                                }
                            ],
                        },
                    },
                },
            }
            service = {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "slow-stub", "namespace": NAMESPACE},
                "spec": {"selector": {"app": "slow-stub"}, "ports": [{"port": 8000, "targetPort": 8000}]},
            }
            self.apply_json("apply-slow-stub-deployment", deployment)
            self.apply_json("apply-slow-stub-service", service)
            self.wait_deployment_ready(NAMESPACE, self.slow_stub_deployment, 1, timeout=240)
            self.slow_stub_pod = self.pod_name(NAMESPACE, "app=slow-stub")

    # -- API / seeding ---------------------------------------------------

    def http(
        self,
        method: str,
        port: int,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                status = response.status
                payload = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = exc.code
            payload = exc.read().decode("utf-8", errors="replace")
        except Exception as exc:
            raise RehearsalError(f"{method} {path} failed at transport: {exc}") from exc
        parsed: Any = None
        if payload.strip():
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                parsed = payload
        return status, parsed

    def api_request(
        self,
        name: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
        expected: tuple[int, ...] = (200, 201, 202),
        timeout: float = 30.0,
        port: int | None = None,
    ) -> Any:
        active_port = self.api.ensure() if port is None else port
        status, parsed = self.http(method, active_port, path, token=token, body=body, timeout=timeout)
        if status == 401 and token is not None and token == self.admin_token:
            # Access tokens expire (15m observed); refresh once and retry the request.
            self.admin_token = self.login(port=port)
            status, parsed = self.http(method, active_port, path, token=self.admin_token, body=body, timeout=timeout)
        if status not in expected:
            detail = parsed if isinstance(parsed, dict) else str(parsed)
            raise RehearsalError(f"{name}: HTTP {status} (expected {expected}); body={self.redact(str(detail)[:400])}")
        return parsed

    def wait_api_ready(self, port: int | None = None, *, timeout: float = READY_WAIT_SECONDS) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_status = 0
        last_body: Any = None
        while time.monotonic() < deadline:
            active_port = self.api.ensure() if port is None else port
            try:
                status, body = self.http("GET", active_port, "/healthz/ready", timeout=10)
            except RehearsalError:
                status, body = 0, None
            last_status, last_body = status, body
            if status == 200:
                return body if isinstance(body, dict) else {}
            time.sleep(2.0)
        raise RehearsalError(f"readiness did not return 200 within {timeout}s (last HTTP {last_status}, body keys {sorted(last_body) if isinstance(last_body, dict) else type(last_body).__name__})")

    def login(self, port: int | None = None) -> str:
        data = self.api_request(
            "login",
            "POST",
            "/api/v1/auth/login",
            body={"email": DEFAULT_ADMIN_EMAIL, "password": self.admin_password},
            port=port,
        )
        token = (data or {}).get("access_token")
        if not token:
            raise RehearsalError("login returned no access_token")
        self.evidence.add_secret(str(token))
        return str(token)

    def wait_run_status(
        self,
        name: str,
        run_id: str,
        states: set[str],
        *,
        timeout: float = 120.0,
        poll: float = 2.0,
        token: str | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.api_request(name, "GET", f"/api/v1/runs/{run_id}", token=token or self.admin_token) or {}
            status = str(last.get("status"))
            if status in states:
                return last
            if status in {"failed", "cancelled", "complete"}:
                error_code = last.get("error_code")
                detail = self.redact(str(last.get("error_detail") or ""))[:300]
                raise RehearsalError(f"{name}: run {run_id} reached {status!r} (error_code={error_code!r}): {detail}")
            time.sleep(poll)
        raise RehearsalError(f"{name}: run {run_id} did not reach {sorted(states)} within {timeout}s (last status {last.get('status')!r})")

    def trigger_run(self, name: str, pipeline_id: str, *, token: str | None = None, port: int | None = None) -> str:
        token = token or self.admin_token
        created = (
            self.api_request(
                name,
                "POST",
                "/api/v1/runs",
                token=token,
                body={"pipeline_id": pipeline_id, "input_payload": {"source": "failure-injection-rehearsal"}},
                port=port,
            )
            or {}
        )
        run_id = str(created.get("id") or created.get("run_id") or "")
        if run_id:
            return run_id
        listing = self.api_request(name + "-list", "GET", f"/api/v1/runs?pipeline_id={pipeline_id}", token=token, port=port) or {}
        items = listing.get("items") or []
        if not items:
            raise RehearsalError(f"{name}: no run was created")
        newest = max(items, key=lambda item: item.get("run_number") or 0)
        return str(newest.get("run_id") or newest.get("id") or "")

    def _create_seed_schema(self) -> str:
        schema = (
            self.api_request(
                "seed-schema",
                "POST",
                "/api/v1/schemas",
                token=self.admin_token,
                body={
                    "name": f"fi-output-{uuid.uuid4().hex[:8]}",
                    "definition_json": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                },
            )
            or {}
        )
        schema_id = str(schema.get("id") or "")
        if not schema_id:
            raise RehearsalError("schema create returned no id")
        return schema_id

    def _create_seed_environment_profile(self) -> str:
        profile = (
            self.api_request(
                "seed-environment-profile",
                "POST",
                "/api/v1/environment-profiles",
                token=self.admin_token,
                body={
                    "name": f"fi-local-mxc-{uuid.uuid4().hex[:8]}",
                    "description": "rehearsal bind target (no sandbox_agent nodes are dispatched)",
                    "provider_type": "local",
                    "config_json": {"sandbox": {"engine": "mxc"}},
                    "network_policy": "none",
                    "visibility": "org",
                },
            )
            or {}
        )
        environment_profile_id = str(profile.get("id") or "")
        if not environment_profile_id:
            raise RehearsalError("environment profile create returned no id")
        return environment_profile_id

    def _create_seed_manual_pipeline(self, environment_profile_id: str) -> tuple[str, str]:
        manual = (
            self.api_request(
                "seed-manual-pipeline",
                "POST",
                PIPELINES_API_PATH,
                token=self.admin_token,
                body={"name": f"fi-manual-{uuid.uuid4().hex[:8]}", "description": "failure-injection seeded committed run"},
            )
            or {}
        )
        pipeline_id = str(manual.get("id") or "")
        if not pipeline_id:
            raise RehearsalError("manual pipeline create returned no id")
        self.api_request(
            "seed-manual-bind-profile",
            "PATCH",
            f"{PIPELINES_API_PATH}/{pipeline_id}",
            token=self.admin_token,
            body={"environment_profile_id": environment_profile_id},
        )
        manual_node_id = str(uuid.uuid4())
        self.api_request(
            "seed-manual-graph",
            "PUT",
            f"{PIPELINES_API_PATH}/{pipeline_id}/graph",
            token=self.admin_token,
            body={
                "nodes": [
                    {
                        "id": manual_node_id,
                        "node_type": "manual",
                        "position": {"x": 0, "y": 0},
                        "label": "Failure-injection human gate",
                        "output_schema_id": self.schema_id,
                    }
                ],
                "edges": [],
            },
        )
        return pipeline_id, manual_node_id

    def _complete_seed_manual_run(self, pipeline_id: str) -> str:
        run_id = self.trigger_run("seed-completed-run", pipeline_id)
        self.wait_run_status("seed-completed-parked", run_id, {"awaiting_human"})
        reviews = self.api_request("seed-reviews", "GET", f"/api/v1/runs/{run_id}/hitl/pending", token=self.admin_token) or {}
        review_list = list(reviews.get("reviews") or [])
        if len(review_list) != 1:
            raise RehearsalError(f"expected one pending review on the seeded manual run, got {len(review_list)}")
        self.manual_review_id = str(review_list[0].get("review_id") or review_list[0].get("id") or "")
        claim = (
            self.api_request(
                "seed-claim",
                "POST",
                f"/api/v1/runs/{run_id}/hitl/{self.manual_review_id}/claim",
                token=self.admin_token,
                body={},
            )
            or {}
        )
        claim_token = claim.get("claim_token")
        if not claim_token:
            raise RehearsalError("manual claim returned no claim_token")
        self.evidence.add_secret(str(claim_token))
        self.api_request(
            "seed-submit",
            "POST",
            f"/api/v1/runs/{run_id}/manual/{self.manual_review_id}/submit",
            token=self.admin_token,
            body={"claim_token": claim_token, "output": {"ok": True}},
        )
        self.wait_run_status("seed-run-complete", run_id, {"complete"})
        return run_id

    def _create_seed_connector(self) -> str:
        connector = (
            self.api_request(
                "seed-connector",
                "POST",
                "/api/v1/connectors",
                token=self.admin_token,
                body={
                    "name": f"fi-slow-rest-{uuid.uuid4().hex[:8]}",
                    "connector_type_id": "rest",
                    "credentials": json.dumps({"auth_mode": "bearer", "token": self.connector_token}),
                    "config_json": {
                        "base_url": f"{SLOW_STUB_SCHEME}://slow-stub.{NAMESPACE}.svc.cluster.local:8000",
                        "path": "/slow/{{ case }}",
                        "timeout_seconds": 120,
                    },
                    "allowed_operations": ["read", "write"],
                    "visibility": "org",
                },
            )
            or {}
        )
        connector_id = str(connector.get("id") or "")
        if not connector_id:
            raise RehearsalError("connector create returned no id")
        return connector_id

    def _seed_case_pipeline(self, case: str, environment_profile_id: str) -> str:
        pipeline = (
            self.api_request(
                f"seed-pipeline-{case}",
                "POST",
                PIPELINES_API_PATH,
                token=self.admin_token,
                body={"name": f"fi-{case}-{uuid.uuid4().hex[:8]}", "description": "failure-injection slow node"},
            )
            or {}
        )
        pipeline_id = str(pipeline.get("id") or "")
        if not pipeline_id:
            raise RehearsalError(f"pipeline create returned no id for {case}")
        self.api_request(
            f"seed-bind-profile-{case}",
            "PATCH",
            f"{PIPELINES_API_PATH}/{pipeline_id}",
            token=self.admin_token,
            body={"environment_profile_id": environment_profile_id},
        )
        node_id = str(uuid.uuid4())
        self.api_request(
            f"seed-graph-{case}",
            "PUT",
            f"{PIPELINES_API_PATH}/{pipeline_id}/graph",
            token=self.admin_token,
            body={
                "nodes": [
                    {
                        "id": node_id,
                        "node_type": "connector",
                        "position": {"x": 0, "y": 0},
                        "label": f"Slow {case} query",
                        "timeout_seconds": 300,
                        "connector_binding": {
                            "type": "rest",
                            "instance_id": self.connector_id,
                            "operation": "write",
                            "resource": "slow",
                            "data": {"case": case},
                        },
                    }
                ],
                "edges": [],
            },
        )
        return pipeline_id

    def seed_state(self) -> None:
        with self.phase("seed-state"):
            self.wait_api_ready()
            self.admin_token = self.login()
            self.schema_id = self._create_seed_schema()
            environment_profile_id = self._create_seed_environment_profile()
            self.pipeline_manual, manual_node_id = self._create_seed_manual_pipeline(environment_profile_id)
            self.completed_run_id = self._complete_seed_manual_run(self.pipeline_manual)
            self.connector_id = self._create_seed_connector()
            for case in ("graceful", "sigkill", "fast"):
                self.pipeline_runs[case] = self._seed_case_pipeline(case, environment_profile_id)
            self.seeded = {
                "pipeline_id": self.pipeline_manual,
                "completed_run_id": self.completed_run_id,
                "manual_node_id": manual_node_id,
                "review_id": self.manual_review_id,
                "connector_id": self.connector_id,
                "environment_profile_id": environment_profile_id,
                "slow_pipelines": dict(self.pipeline_runs),
            }
            self.evidence.write_json("seeded-state.json", self.seeded)

    def seeded_state_intact(self, *, port: int | None = None, token: str | None = None) -> tuple[bool, str]:
        try:
            pipeline = (
                self.api_request(
                    "verify-seeded-pipeline",
                    "GET",
                    f"/api/v1/pipelines/{self.pipeline_manual}",
                    token=token or self.admin_token,
                    port=port,
                )
                or {}
            )
            run = (
                self.api_request(
                    "verify-seeded-run",
                    "GET",
                    f"/api/v1/runs/{self.completed_run_id}",
                    token=token or self.admin_token,
                    port=port,
                )
                or {}
            )
        except RehearsalError as exc:
            return False, str(exc)
        if str(pipeline.get("id")) != self.pipeline_manual:
            return False, f"seeded pipeline changed (id {pipeline.get('id')!r})"
        if str(run.get("status")) != "complete":
            return False, f"seeded run status is {run.get('status')!r}, not complete"
        return True, "seeded pipeline and completed run intact"

    # -- request loop client / slow stub logs ----------------------------

    def start_client(
        self,
        name: str,
        *,
        duration: float,
        interval: float = 0.02,
        namespace: str | None = None,
        service: str | None = None,
    ) -> str:
        namespace = namespace or NAMESPACE
        service = service or self.backend_service
        pod_name = f"fi-client-{name}"[:63]
        self.client_namespaces[pod_name] = namespace
        self.kube("delete-old-client", "-n", namespace, "delete", "pod", pod_name, "--ignore-not-found", timeout=60, record=False)
        primary = f"http://{service}.{namespace}.svc.cluster.local:8000/api/v1/deployment"
        ready = f"http://{service}.{namespace}.svc.cluster.local:8000/healthz/ready"
        manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": pod_name, "namespace": namespace, "labels": {"app": "fi-client"}},
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {HOSTNAME_LABEL: self.deps_node} if self.deps_node else {},
                "containers": [
                    {
                        "name": "client",
                        "image": self.app_backend_image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["python", "-c", CLIENT_SCRIPT, primary, ready, str(duration), str(interval)],
                    }
                ],
            },
        }
        self.apply_json(f"apply-client-{name}", manifest)
        self.wait_for(
            f"client-{name}-running",
            lambda: (self.get_pod(namespace, pod_name).get("status") or {}).get("phase") == "Running",
            timeout=60,
            interval=0.5,
            description=f"client pod {pod_name} to start",
        )
        try:
            self.wait_for(
                f"client-{name}-warm",
                lambda: self._client_warmed(pod_name),
                timeout=90,
                interval=1.0,
                description=f"client pod {pod_name} to report 15 consecutive 200 primary samples before injection",
            )
        except RehearsalError:
            logs = self.kube("client-warm-failed-logs", "-n", namespace, "logs", pod_name, timeout=30, record=False, check=False).stdout
            self.evidence.write_text(f"client-{name}-warm-failed.log", logs)
            raise RehearsalError(f"client pod {pod_name} never warmed; log tail: {self.redact(_tail(logs))}") from None
        return pod_name

    def _client_warmed(self, pod_name: str) -> bool:
        namespace = self.client_namespaces.get(pod_name, NAMESPACE)
        proc = self.kube("client-logs-warm", "-n", namespace, "logs", pod_name, timeout=30, record=False, check=False)
        if proc.returncode != 0:
            return False
        samples: list[tuple[float, str, str]] = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) == 4 and parts[0] == "REQ":
                samples.append((float(parts[1]), parts[2], parts[3]))
        recent = samples[-10:]
        if len(recent) < 10:
            return False
        if any(code != "200" for _at, code, _ready in recent):
            return False
        return recent[-1][0] - recent[0][0] >= 0.5

    def finish_client(self, name: str, pod_name: str, *, wait_timeout: float) -> RequestMeasurement:
        namespace = self.client_namespaces.get(pod_name, NAMESPACE)
        self.wait_for(
            f"client-{name}-done",
            lambda: (self.get_pod(namespace, pod_name).get("status") or {}).get("phase") in {"Succeeded", "Failed"},
            timeout=wait_timeout,
            interval=1.0,
            description=f"client pod {pod_name} to finish",
        )
        pod = self.get_pod(namespace, pod_name)
        phase = (pod.get("status") or {}).get("phase")
        logs = self.kube("client-logs", "-n", namespace, "logs", pod_name, timeout=90, record=False).stdout
        self.client_logs[name] = logs
        self.evidence.write_text(f"client-{name}.log", logs)
        self.kube("delete-client", "-n", namespace, "delete", "pod", pod_name, "--ignore-not-found", timeout=60, record=False)
        if phase != "Succeeded":
            raise RehearsalError(f"client pod {pod_name} ended {phase!r}: {self.redact(_tail(logs))}")
        return parse_request_log(logs)

    # -- drain/replacement timeline instrumentation (FAR-3492) -----------

    def _quiet_kubectl_json(self, *args: str, timeout: float = 10.0) -> dict[str, Any] | None:
        """Run a read-only kubectl query without recording it as case evidence.

        The timeline sampler polls a few times a second; recording every poll
        would bury the meaningful commands in commands.jsonl. The timeline
        itself is the evidence.
        """
        try:
            proc = subprocess.run(  # noqa: S603  # fixed argv list, never a shell
                ["kubectl", "--context", self.context, *args],  # noqa: S607  # kubectl resolved from PATH
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode != 0:
            return None
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _summarize_pod(pod: dict[str, Any]) -> dict[str, Any]:
        meta = pod.get("metadata") or {}
        spec = pod.get("spec") or {}
        status = pod.get("status") or {}
        ready = None
        for condition in status.get("conditions") or []:
            if condition.get("type") == "Ready":
                ready = condition.get("status")
        containers: list[dict[str, Any]] = []
        state_keys = ("startedAt", "finishedAt", "reason", "exitCode", "signal", "message")
        for container in status.get("containerStatuses") or []:
            state = container.get("state") or {}
            simplified = {key: {inner: value for inner, value in (details or {}).items() if inner in state_keys} for key, details in state.items() if isinstance(details, dict)}
            containers.append(
                {
                    "name": container.get("name"),
                    "ready": container.get("ready"),
                    "restart_count": container.get("restartCount"),
                    "state": simplified,
                }
            )
        return {
            "name": meta.get("name"),
            "component": (meta.get("labels") or {}).get("app.kubernetes.io/component"),
            "node": spec.get("nodeName"),
            "phase": status.get("phase"),
            "ip": status.get("podIP"),
            "deletion_timestamp": meta.get("deletionTimestamp"),
            "ready": ready,
            "containers": containers,
        }

    @staticmethod
    def _summarize_endpoints(endpoints: dict[str, Any]) -> dict[str, Any]:
        addresses: list[str] = []
        not_ready: list[str] = []
        for subset in endpoints.get("subsets") or []:
            addresses.extend(str(item.get("ip")) for item in subset.get("addresses") or [] if item.get("ip"))
            not_ready.extend(str(item.get("ip")) for item in subset.get("notReadyAddresses") or [] if item.get("ip"))
        return {"addresses": sorted(addresses), "not_ready": sorted(not_ready)}

    @staticmethod
    def _summarize_endpoint_slice(item: dict[str, Any]) -> dict[str, Any]:
        endpoints: list[dict[str, Any]] = []
        for endpoint in item.get("endpoints") or []:
            endpoints.append(
                {
                    "addresses": list(endpoint.get("addresses") or []),
                    "node": endpoint.get("nodeName"),
                    "conditions": endpoint.get("conditions") or {},
                    "target": (endpoint.get("targetRef") or {}).get("name"),
                }
            )
        return {"name": (item.get("metadata") or {}).get("name"), "endpoints": endpoints}

    def _sample_timeline(self, path: Path, service: str, interval: float, stop: threading.Event) -> None:
        with path.open("w", encoding="utf-8") as handle:
            while not stop.is_set():
                snapshot: dict[str, Any] = {"t": time.time()}
                pods = self._quiet_kubectl_json("get", "pods", "-n", NAMESPACE, "-o", "json")
                if pods is not None:
                    snapshot["pods"] = [self._summarize_pod(pod) for pod in pods.get("items") or []]
                endpoints = self._quiet_kubectl_json("get", "endpoints", service, "-n", NAMESPACE, "-o", "json")
                if endpoints is not None:
                    snapshot["endpoints"] = self._summarize_endpoints(endpoints)
                slices = self._quiet_kubectl_json(
                    "get",
                    "endpointslices",
                    "-n",
                    NAMESPACE,
                    "-l",
                    f"kubernetes.io/service-name={service}",
                    "-o",
                    "json",
                )
                if slices is not None:
                    snapshot["endpoint_slices"] = [self._summarize_endpoint_slice(item) for item in slices.get("items") or []]
                handle.write(json.dumps(snapshot, sort_keys=True) + "\n")
                handle.flush()
                stop.wait(interval)

    def start_timeline_sampler(self, name: str, *, service: str, interval: float = 0.5) -> dict[str, Any]:
        path = self.evidence.directory / f"{name}-timeline.jsonl"
        stop = threading.Event()
        thread = threading.Thread(
            target=self._sample_timeline,
            args=(path, service, interval, stop),
            name=f"timeline-{name}",
            daemon=True,
        )
        thread.start()
        sampler = {"path": path, "stop": stop, "thread": thread, "name": name}
        self._active_samplers.append(sampler)
        return sampler

    def stop_timeline_sampler(self, sampler: dict[str, Any]) -> None:
        sampler["stop"].set()
        sampler["thread"].join(timeout=10.0)
        with contextlib.suppress(ValueError):
            self._active_samplers.remove(sampler)

    @staticmethod
    def _iso_epoch(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _timeline_snapshots(path: Path) -> list[dict[str, Any]]:
        snapshots: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                snapshots.append(parsed)
        return snapshots

    @staticmethod
    def _timeline_mark(first_hits: dict[str, float], key: str, snapshot_t: float, injection_ts: float) -> None:
        if key not in first_hits:
            first_hits[key] = round(snapshot_t - injection_ts, 3)

    def _timeline_target_events(
        self,
        target: dict[str, Any] | None,
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> str | None:
        if target is None:
            return None
        target_ip = str(target["ip"]) if target.get("ip") else None
        if not target.get("deletion_timestamp"):
            return target_ip
        deletion_epoch = self._iso_epoch(str(target["deletion_timestamp"]))
        if deletion_epoch is not None and "pod_deletion_deadline_seconds" not in first_hits:
            first_hits["pod_deletion_deadline_seconds"] = round(deletion_epoch - injection_ts, 3)
        self._timeline_mark(first_hits, "pod_deletion_observed_seconds", snapshot_t, injection_ts)
        if target.get("ready") == "False":
            self._timeline_mark(first_hits, "target_pod_not_ready_seconds", snapshot_t, injection_ts)
        self._timeline_terminated_container_events(target, snapshot_t, injection_ts, first_hits)
        return target_ip

    def _timeline_terminated_container_events(
        self,
        target: dict[str, Any],
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> None:
        for container in target.get("containers") or []:
            state = container.get("state") or {}
            if "terminated" not in state:
                continue
            self._timeline_mark(first_hits, "container_terminated_observed_seconds", snapshot_t, injection_ts)
            finished = self._iso_epoch((state.get("terminated") or {}).get("finishedAt"))
            if finished is not None and "container_finished_at_seconds" not in first_hits:
                first_hits["container_finished_at_seconds"] = round(finished - injection_ts, 3)

    def _timeline_backend_events(self, pods: list[dict[str, Any]], snapshot_t: float, injection_ts: float, first_hits: dict[str, float]) -> None:
        for pod in pods:
            if pod.get("component") != "backend":
                continue
            if pod.get("ready") == "False":
                self._timeline_mark(first_hits, "any_backend_pod_not_ready_seconds", snapshot_t, injection_ts)
            container_state = (pod.get("containers") or [{}])[0].get("state") or {}
            if "terminated" in container_state:
                self._timeline_mark(first_hits, "any_backend_container_terminated_observed_seconds", snapshot_t, injection_ts)

    def _timeline_endpoint_events(
        self,
        snapshot: dict[str, Any],
        target_ip: str | None,
        endpoint_state: dict[str, bool | None],
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> None:
        endpoints = snapshot.get("endpoints") or {}
        addresses = endpoints.get("addresses")
        if not target_ip or addresses is None:
            return
        self._timeline_ready_endpoint_events(target_ip, addresses, endpoint_state, snapshot_t, injection_ts, first_hits)
        if target_ip in (endpoints.get("not_ready") or []):
            self._timeline_mark(first_hits, "target_ip_in_not_ready_addresses_seconds", snapshot_t, injection_ts)

    def _timeline_ready_endpoint_events(
        self,
        target_ip: str,
        addresses: list[str],
        endpoint_state: dict[str, bool | None],
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> None:
        present = target_ip in addresses
        previous = endpoint_state["has_target"]
        if previous is None:
            endpoint_state["has_target"] = present
            return
        if previous == present:
            return
        key = "target_ip_ready_again_seconds" if present else "target_ip_removed_from_ready_endpoints_seconds"
        self._timeline_mark(first_hits, key, snapshot_t, injection_ts)
        endpoint_state["has_target"] = present

    def _timeline_slice_events(
        self,
        snapshot: dict[str, Any],
        target_ip: str | None,
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> None:
        for service_slice in snapshot.get("endpoint_slices") or []:
            for endpoint in service_slice.get("endpoints") or []:
                self._timeline_slice_endpoint_events(endpoint, target_ip, snapshot_t, injection_ts, first_hits)

    def _timeline_slice_endpoint_events(
        self,
        endpoint: dict[str, Any],
        target_ip: str | None,
        snapshot_t: float,
        injection_ts: float,
        first_hits: dict[str, float],
    ) -> None:
        if not target_ip or target_ip not in (endpoint.get("addresses") or []):
            return
        conditions = endpoint.get("conditions") or {}
        if conditions.get("ready") is False:
            self._timeline_mark(first_hits, "target_slice_ready_false_seconds", snapshot_t, injection_ts)
        if conditions.get("terminating") is True:
            self._timeline_mark(first_hits, "target_slice_terminating_true_seconds", snapshot_t, injection_ts)
        if conditions.get("serving") is False:
            self._timeline_mark(first_hits, "target_slice_serving_false_seconds", snapshot_t, injection_ts)

    def _timeline_replacement_events(self, pods: list[dict[str, Any]], initial_names: set[Any], target_pod: str, snapshot_t: float, injection_ts: float, first_hits: dict[str, float]) -> None:
        for pod in pods:
            if pod.get("name") in initial_names or pod.get("name") == target_pod or pod.get("ready") != "True":
                continue
            component = pod.get("component")
            if component == "backend":
                self._timeline_mark(first_hits, "replacement_backend_ready_seconds", snapshot_t, injection_ts)
            elif component == "saq-runner":
                self._timeline_mark(first_hits, "replacement_saq_runner_ready_seconds", snapshot_t, injection_ts)

    def _timeline_snapshot_events(
        self,
        snapshot: dict[str, Any],
        target_pod: str,
        initial_names: set[Any],
        injection_ts: float,
        first_hits: dict[str, float],
        state: dict[str, Any],
    ) -> None:
        snapshot_t = float(snapshot.get("t") or 0.0)
        pods = snapshot.get("pods") or []
        target = {pod.get("name"): pod for pod in pods}.get(target_pod)
        target_ip = self._timeline_target_events(target, snapshot_t, injection_ts, first_hits)
        if target_ip and not state["target_ip"]:
            state["target_ip"] = target_ip
        if target is not None:
            state["seen_target"] = True
        elif state["seen_target"]:
            self._timeline_mark(first_hits, "pod_gone_observed_seconds", snapshot_t, injection_ts)
        self._timeline_backend_events(pods, snapshot_t, injection_ts, first_hits)
        self._timeline_endpoint_events(snapshot, state["target_ip"], state["endpoint_state"], snapshot_t, injection_ts, first_hits)
        self._timeline_slice_events(snapshot, state["target_ip"], snapshot_t, injection_ts, first_hits)
        self._timeline_replacement_events(pods, initial_names, target_pod, snapshot_t, injection_ts, first_hits)

    def timeline_summary(
        self,
        sampler: dict[str, Any],
        injection_ts: float,
        *,
        target_pod: str,
    ) -> dict[str, Any]:
        """Derive transition times from the sampled Kubernetes timeline."""
        path: Path = sampler["path"]
        if not path.exists():
            return {"available": False}
        snapshots = self._timeline_snapshots(path)
        first_hits: dict[str, float] = {}
        initial_names = {pod.get("name") for pod in (snapshots[0].get("pods") or []) if pod.get("name")} if snapshots else set()
        state: dict[str, Any] = {"target_ip": None, "seen_target": False, "endpoint_state": {"has_target": None}}
        for snapshot in snapshots:
            self._timeline_snapshot_events(snapshot, target_pod, initial_names, injection_ts, first_hits, state)
        return {
            "available": True,
            "snapshots": len(snapshots),
            "target_pod": target_pod,
            "target_ip": state["target_ip"],
            "first_observed_seconds": dict(sorted(first_hits.items())),
        }

    def client_diagnostics(self, name: str) -> dict[str, Any]:
        logs = self.client_logs.get(name, "")
        error_lines = [line for line in logs.splitlines() if line.startswith("ERR ")]
        slow_lines = [line for line in logs.splitlines() if line.startswith("SLOW ")]
        body_lines = [line for line in logs.splitlines() if line.startswith("BODY ")]
        return {
            "error_lines": error_lines[:20],
            "slow_lines": slow_lines[:60],
            "body_lines": body_lines[:60],
        }

    def capture_backend_logs(self, name: str) -> dict[str, str]:
        """Save timestamped logs for the current backend pods (FAR-3492 evidence)."""
        saved: dict[str, str] = {}
        for pod in self.backend_pods():
            pod_name = str(pod["metadata"]["name"])
            proc = self.kube(
                f"capture-log-{pod_name}",
                "-n",
                NAMESPACE,
                "logs",
                pod_name,
                "--timestamps",
                timeout=60,
                record=False,
                check=False,
            )
            if proc.returncode != 0:
                continue
            relative = f"{name}-pod-{pod_name}.log"
            self.evidence.write_text(relative, proc.stdout)
            saved[pod_name] = relative
        return saved

    def slow_stub_logs(self) -> str:
        if not self.slow_stub_pod:
            raise RehearsalError("slow stub pod not resolved")
        return self.kube("slow-stub-logs", "-n", NAMESPACE, "logs", self.slow_stub_pod, timeout=60, record=False).stdout

    def count_stub(self, text: str, marker: str, case: str) -> int:
        return count_stub_events(text, marker, case)

    def wait_inflight_start(self, case: str, *, baseline: int, timeout: float = 120.0) -> None:
        self.wait_for(
            f"inflight-{case}",
            lambda: self.count_stub(self.slow_stub_logs(), "START", case) > baseline,
            timeout=timeout,
            interval=1.0,
            description=f"slow stub to receive /slow/{case} from the runs worker",
        )

    # -- PDB / backend helpers ------------------------------------------

    def backend_pdbs(self) -> list[dict[str, Any]]:
        proc = self.kube("get-pdbs", "-n", NAMESPACE, "get", "pdb", "-o", "json", timeout=60, record=False)
        items = list(json.loads(proc.stdout).get("items") or [])
        return [item for item in items if (item.get("metadata") or {}).get("labels", {}).get("app.kubernetes.io/component") == "backend"]

    def backend_pdb_info(self) -> dict[str, Any]:
        pdbs = self.backend_pdbs()
        if not pdbs:
            return {"present": False, "permits": False, "name": "", "disruptions_allowed": 0}
        pdb = pdbs[0]
        allowed = int(((pdb.get("status") or {}).get("disruptionsAllowed")) or 0)
        return {
            "present": True,
            "permits": allowed >= 1,
            "name": str((pdb.get("metadata") or {}).get("name") or ""),
            "disruptions_allowed": allowed,
            "min_available": (pdb.get("spec") or {}).get("minAvailable"),
        }

    def backend_pods(self) -> list[dict[str, Any]]:
        return self.pods(NAMESPACE, f"app.kubernetes.io/instance={RELEASE_NAME},app.kubernetes.io/component=backend")

    # -- case execution --------------------------------------------------

    def _collect_requests(
        self,
        name: str,
        measurement: RequestMeasurement,
        injection_ts: float,
        *,
        extra_timings: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self.evidence.write_json(
            f"{name}-requests.json",
            {
                "injection_epoch": injection_ts,
                "summary_after_injection": measurement.summary(after=injection_ts),
                "timings": measurement.timings_after(injection_ts),
            },
        )
        stats = measurement.summary(after=injection_ts)
        timings = measurement.timings_after(injection_ts)
        if extra_timings:
            timings.update(extra_timings)
        return stats, timings

    def case_backend_pod_kill(self) -> CaseResult:
        name = "backend-pod-kill"
        started = time.monotonic()
        with self.phase(name):
            pdb = self.backend_pdb_info()
            pods = self.backend_pods()
            ready_pods = [pod for pod in pods if self.pod_ready(pod)]
            if len(ready_pods) < 2:
                raise RehearsalError(f"expected 2 ready backend replicas before the kill, found {len(ready_pods)}")
            victim = str(ready_pods[0]["metadata"]["name"])
            pod_nodes = {str(pod["metadata"]["name"]): pod.get("spec", {}).get("nodeName") for pod in ready_pods}
            client = self.start_client("backend-pod-kill", duration=45.0)
            time.sleep(2.0)
            injection_ts = time.time()
            injection = f"force-delete backend pod {victim} (kubectl delete pod --grace-period=0 --force --wait=false; the container receives SIGKILL while the request loop is issuing GET /api/v1/deployment and /healthz/ready). Replicas before: {pod_nodes}; PDB: {pdb}"
            self.kube(
                "kill-backend-pod",
                "-n",
                NAMESPACE,
                "delete",
                "pod",
                victim,
                "--grace-period=0",
                "--force",
                WAIT_FALSE_ARG,
                timeout=60,
            )
            recovered = False
            recovery_seconds: float | None = None
            try:
                self.wait_for(
                    "backend-recovered",
                    lambda: self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-backend", 2),
                    timeout=240.0,
                    interval=2.0,
                    description="backend deployment to return to 2 ready replicas",
                )
                recovered = True
                recovery_seconds = round(time.time() - injection_ts, 3)
            except RehearsalError:
                recovered = False
            measurement = self.finish_client("backend-pod-kill", client, wait_timeout=90.0)
            stats, timings = self._collect_requests(
                name,
                measurement,
                injection_ts,
                extra_timings={"replica_recovery_seconds": recovery_seconds},
            )
            self.api.stop()
            readiness_error: str | None = None
            try:
                self.wait_api_ready(timeout=120)
            except RehearsalError as exc:
                recovered = False
                readiness_error = str(exc)
            intact, intact_detail = self.seeded_state_intact()
            steady_candidates = [value for value in (timings.get("last_error_seconds"), recovery_seconds) if value is not None]
            steady = max(steady_candidates or [0.0])
            timings["steady_healthy_seconds"] = round(steady, 3)
            work = {
                "lost_committed": 0 if intact else 1,
                "duplicated_completed": 0,
                "stranded": 0,
                "seeded_state": intact_detail,
            }
            facts = {
                "work": work,
                "requests": stats,
                "recovered_within_window": recovered,
                "pdb_present": bool(pdb["present"]),
                "pdb_permits_disruption": bool(pdb["permits"]),
                "seeded_state_intact": intact,
            }
            verdict = evaluate_case("backend-pod-kill", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=timings.get("first_success_seconds"),
                rpo=observed_rpo(intact, "committed items", "stateless API pod; Postgres-backed committed run"),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "victim_pod": victim,
                    "pod_nodes": pod_nodes,
                    "pdb": pdb,
                    "replica_recovery_seconds": recovery_seconds,
                    "readiness_error": readiness_error,
                    "injection_epoch": injection_ts,
                },
            )

    def case_node_drain(self) -> CaseResult:
        name = "node-drain"
        started = time.monotonic()
        with self.phase(name):
            pdb = self.backend_pdb_info()
            target_pod = ""
            deps_nodes = {pod.get("spec", {}).get("nodeName") for pod in self.pods(DEPS_NAMESPACE, POSTGRES_SELECTOR) + self.pods(DEPS_NAMESPACE, REDIS_SELECTOR)}
            backend = [pod for pod in self.backend_pods() if self.pod_ready(pod)]
            candidates = [pod for pod in backend if pod.get("spec", {}).get("nodeName") not in deps_nodes]
            if not candidates:
                victim = str(backend[0]["metadata"]["name"])
                self.kube("reschedule-backend", "-n", NAMESPACE, "delete", "pod", victim, WAIT_FALSE_ARG, timeout=60)
                self.wait_for(
                    "backend-2-ready",
                    lambda: self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-backend", 2),
                    timeout=240.0,
                    interval=2.0,
                    description="backend replicas ready after reschedule",
                )
                backend = [pod for pod in self.backend_pods() if self.pod_ready(pod)]
                candidates = [pod for pod in backend if pod.get("spec", {}).get("nodeName") not in deps_nodes]
            if not candidates:
                raise RehearsalError(f"no backend replica scheduled off the dependency node {deps_nodes!r}; cannot drain without evicting Postgres/Redis")
            target_node = str(candidates[0]["spec"]["nodeName"])
            target_pod = str(candidates[0]["metadata"]["name"])
            node_pods_before = [str(pod["metadata"]["name"]) for pod in self.all_pods(NAMESPACE) if pod.get("spec", {}).get("nodeName") == target_node]
            sampler = self.start_timeline_sampler("node-drain", service=self.backend_service)
            client = self.start_client("node-drain", duration=220.0)
            time.sleep(2.0)
            injection_ts = time.time()
            injection = f"kubectl drain {target_node} --ignore-daemonsets --delete-emptydir-data --timeout=240s while the backend request loop runs; PDB before: {pdb}; app pods on the node: {node_pods_before}; Postgres/Redis are pinned to a different node ({sorted(deps_nodes)})"
            drain = self.kube(
                "drain-node",
                "drain",
                target_node,
                "--ignore-daemonsets",
                "--delete-emptydir-data",
                "--timeout=240s",
                timeout=300,
                check=False,
            )
            drain_completed = drain.returncode == 0
            drain_seconds = round(time.time() - injection_ts, 3)
            self.kube("uncordon-node", "uncordon", target_node, timeout=60)
            node_info = json.loads(self.kube("get-node", "get", "node", target_node, "-o", "json", timeout=60, record=False).stdout)
            node_uncordoned = not bool((node_info.get("spec") or {}).get("unschedulable"))
            recovered = False
            workloads_seconds: float | None = None
            try:
                self.wait_for(
                    "workloads-recovered",
                    lambda: (
                        self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-backend", 2)
                        and self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-frontend", 1)
                        and self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-saq-runner", 1)
                        and self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-saq-system", 1)
                    ),
                    timeout=300.0,
                    interval=2.0,
                    description="application workloads to recover after the drain",
                )
                recovered = True
                workloads_seconds = round(time.time() - injection_ts, 3)
            except RehearsalError:
                recovered = False
            measurement = self.finish_client("node-drain", client, wait_timeout=300.0)
            self.stop_timeline_sampler(sampler)
            timeline = self.timeline_summary(
                sampler,
                injection_ts,
                target_pod=target_pod,
            )
            backend_logs = self.capture_backend_logs(name)
            stats, timings = self._collect_requests(
                name,
                measurement,
                injection_ts,
                extra_timings={"drain_seconds": drain_seconds, "workloads_recovered_seconds": workloads_seconds},
            )
            steady_candidates = [value for value in (timings.get("last_error_seconds"), workloads_seconds, drain_seconds) if value is not None]
            timings["steady_healthy_seconds"] = round(max(steady_candidates or [0.0]), 3)
            readiness_error: str | None = None
            try:
                self.wait_api_ready(timeout=120)
            except RehearsalError as exc:
                recovered = False
                readiness_error = str(exc)
            intact, intact_detail = self.seeded_state_intact()
            pdb_after = self.backend_pdb_info()
            work = {
                "lost_committed": 0 if intact else 1,
                "duplicated_completed": 0,
                "stranded": 0,
                "seeded_state": intact_detail,
            }
            facts = {
                "work": work,
                "requests": stats,
                "drain_completed": drain_completed,
                "pdb_present": bool(pdb["present"]),
                "pdb_permits_disruption": bool(pdb["permits"]),
                "workloads_recovered": recovered,
                "node_uncordoned": node_uncordoned,
                "seeded_state_intact": intact,
            }
            verdict = evaluate_case("node-drain", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=timings.get("first_success_seconds"),
                rpo=observed_rpo(intact, "committed items", "graceful drain with 2 replicas and PDB minAvailable 1"),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "target_node": target_node,
                    "target_pod": target_pod,
                    "drain_returncode": drain.returncode,
                    "drain_stderr_tail": self.redact(_tail(drain.stderr or "")),
                    "pdb_before": pdb,
                    "pdb_after": pdb_after,
                    "readiness_error": readiness_error,
                    "injection_epoch": injection_ts,
                    "app_pods_on_drained_node_before": node_pods_before,
                    "timeline": timeline,
                    "client_diagnostics": self.client_diagnostics(name),
                    "backend_logs": backend_logs,
                },
            )

    def _runs_worker_pod(self) -> str:
        return self.pod_name(
            NAMESPACE,
            f"app.kubernetes.io/instance={RELEASE_NAME},app.kubernetes.io/component=saq-runner",
        )

    def _poll_run_until_terminal(
        self,
        *,
        name: str,
        run_id: str,
        injection_ts: float,
        timeout: float,
        poll: float = 1.0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float | None]:
        deadline = time.monotonic() + timeout
        transitions: list[dict[str, Any]] = []
        last_snapshot: tuple[Any, Any, Any] | None = None
        final: dict[str, Any] = {}
        pending_seconds: float | None = None
        while time.monotonic() < deadline:
            detail = self.api_request(name, "GET", f"/api/v1/runs/{run_id}", token=self.admin_token) or {}
            snapshot = (detail.get("status"), detail.get("error_code"), detail.get("dispatcher"))
            if snapshot != last_snapshot:
                last_snapshot = snapshot
                transitions.append(
                    {
                        "at_seconds": round(time.time() - injection_ts, 3),
                        "status": detail.get("status"),
                        "error_code": detail.get("error_code"),
                        "error_detail": self.redact(str(detail.get("error_detail") or ""))[:300],
                        "claim_count": detail.get("claim_count"),
                        "dispatcher": detail.get("dispatcher"),
                    }
                )
            if detail.get("status") == "pending" and pending_seconds is None:
                pending_seconds = round(time.time() - injection_ts, 3)
            final = detail
            if str(detail.get("status")) in {"complete", "failed", "cancelled"}:
                return detail, transitions, pending_seconds
            time.sleep(poll)
        return final, transitions, pending_seconds

    def case_worker_graceful_stop(self) -> CaseResult:
        name = "worker-graceful-stop"
        started = time.monotonic()
        with self.phase(name):
            case = "graceful"
            pipeline_id = self.pipeline_runs[case]
            baseline_logs = self.slow_stub_logs()
            baseline_start = self.count_stub(baseline_logs, "START", case)
            baseline_done = self.count_stub(baseline_logs, "DONE", case)
            baseline_abort = self.count_stub(baseline_logs, "ABORT", case)
            worker = self._runs_worker_pod()
            sampler = self.start_timeline_sampler("worker-graceful-stop", service=self.backend_service)
            client = self.start_client("worker-graceful", duration=45.0)
            run_id = self.trigger_run("trigger-graceful-run", pipeline_id)
            self.wait_run_status("graceful-running", run_id, {"running"}, timeout=90)
            self.wait_inflight_start(case, baseline=baseline_start, timeout=90)
            time.sleep(1.0)
            injection_ts = time.time()
            injection = f"kubectl delete pod {worker} (graceful SIGTERM path; terminationGracePeriodSeconds 180) while run {run_id} is executing a REST connector query against the slow stub ({SLOW_DELAY_SECONDS}s response)"
            self.kube("graceful-delete-worker", "-n", NAMESPACE, "delete", "pod", worker, WAIT_FALSE_ARG, timeout=60)
            final, transitions, pending_seconds = self._poll_run_until_terminal(
                name="poll-graceful-run",
                run_id=run_id,
                injection_ts=injection_ts,
                timeout=GRACEFUL_WORKER_WAIT_SECONDS,
                poll=0.75,
            )
            completion_seconds = round(time.time() - injection_ts, 3)
            self.wait_for(
                "worker-replacement-ready",
                lambda: self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-saq-runner", 1),
                timeout=240.0,
                interval=2.0,
                description="replacement saq-runner pod to be ready",
            )
            client_measurement = self.finish_client("worker-graceful", client, wait_timeout=90.0)
            self.stop_timeline_sampler(sampler)
            timeline = self.timeline_summary(sampler, injection_ts, target_pod=worker)
            stats, timings = self._collect_requests(
                name,
                client_measurement,
                injection_ts,
                extra_timings={
                    "handback_seconds": pending_seconds,
                    "run_completion_seconds": completion_seconds,
                },
            )
            stub_logs = self.slow_stub_logs()
            executions = derive_stub_executions(
                stub_logs,
                case,
                baseline_start=baseline_start,
                baseline_done=baseline_done,
                baseline_abort=baseline_abort,
                injection_epoch=injection_ts,
            )
            completed_executions = executions.completed
            stub_done_events = executions.done
            stub_abort_events = executions.aborted
            interrupted = executions.interrupted
            timings["steady_healthy_seconds"] = completion_seconds
            intact, intact_detail = self.seeded_state_intact()
            handback_observed = pending_seconds is not None or "worker_lost" in str(final.get("error_code") or "")
            final_status = str(final.get("status") or "unknown")
            work = {
                "lost_committed": 0 if intact and final_status != "failed" else 1,
                "duplicated_completed": max(0, completed_executions - 1),
                "stranded": 0 if final_status in {"complete", "failed"} else 1,
                "run_id": run_id,
                "run_final_status": final_status,
                "run_error_code": final.get("error_code"),
                "interrupted_node_executions": interrupted,
                "completed_node_executions": completed_executions,
                "stub_done_events": stub_done_events,
                "stub_abort_events": stub_abort_events,
                "seeded_state": intact_detail,
            }
            facts = {
                "work": {key: work[key] for key in ("lost_committed", "duplicated_completed", "stranded")},
                "requests": stats,
                "handback_observed": handback_observed,
                "handback_seconds": pending_seconds,
                "recovered_within_window": final_status in {"complete", "failed"} and completion_seconds <= GRACEFUL_WORKER_WAIT_SECONDS,
                "seeded_state_intact": intact,
                "run_final_status": final_status,
                "interrupted_executions": interrupted,
                "completed_executions": completed_executions,
            }
            verdict = evaluate_case("worker-graceful-stop", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=pending_seconds if pending_seconds is not None else completion_seconds,
                rpo=observed_rpo(
                    intact,
                    "committed runs",
                    f"interrupted node re-executed after handback ({interrupted} interruption(s), {completed_executions} completed execution(s))",
                ),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "run_id": run_id,
                    "victim_worker_pod": worker,
                    "handback_bound_seconds": HAND_BACK_BOUND_SECONDS,
                    "transitions": transitions,
                    "run_error_code": final.get("error_code"),
                    "run_error_detail": self.redact(str(final.get("error_detail") or ""))[:400],
                    "injection_epoch": injection_ts,
                    "timeline": timeline,
                    "client_diagnostics": self.client_diagnostics("worker-graceful"),
                },
            )

    def case_worker_hard_kill(self) -> CaseResult:
        name = "worker-hard-kill"
        started = time.monotonic()
        with self.phase(name):
            case = "sigkill"
            pipeline_id = self.pipeline_runs[case]
            baseline_start = self.count_stub(self.slow_stub_logs(), "START", case)
            baseline_done = self.count_stub(self.slow_stub_logs(), "DONE", case)
            baseline_abort = self.count_stub(self.slow_stub_logs(), "ABORT", case)
            worker = self._runs_worker_pod()
            client = self.start_client("worker-hard-kill", duration=45.0)
            run_id = self.trigger_run("trigger-sigkill-run", pipeline_id)
            self.wait_run_status("sigkill-running", run_id, {"running"}, timeout=90)
            self.wait_inflight_start(case, baseline=baseline_start, timeout=90)
            time.sleep(1.0)
            injection_ts = time.time()
            injection = f"kubectl delete pod {worker} --grace-period=0 --force --wait=false (SIGKILL; no handback hook runs) while run {run_id} is executing the REST connector query against the slow stub"
            self.kube(
                "hard-kill-worker",
                "-n",
                NAMESPACE,
                "delete",
                "pod",
                worker,
                "--grace-period=0",
                "--force",
                WAIT_FALSE_ARG,
                timeout=60,
            )
            self.wait_for(
                "worker-replacement-ready",
                lambda: self.deployment_ready(NAMESPACE, f"{RELEASE_NAME}-{APP_NAME}-saq-runner", 1),
                timeout=240.0,
                interval=2.0,
                description="replacement saq-runner pod to be ready after the hard kill",
            )
            final, transitions, pending_seconds = self._poll_run_until_terminal(
                name="poll-sigkill-run",
                run_id=run_id,
                injection_ts=injection_ts,
                timeout=HARD_KILL_WORKER_WAIT_SECONDS,
                poll=2.0,
            )
            final_status = str(final.get("status") or "unknown")
            recovered_at = time.time() if final_status in {"complete", "failed", "cancelled"} else None
            recovery_seconds = round(recovered_at - injection_ts, 3) if recovered_at is not None else None
            client_measurement = self.finish_client("worker-hard-kill", client, wait_timeout=90.0)
            stats, timings = self._collect_requests(
                name,
                client_measurement,
                injection_ts,
                extra_timings={"recovery_seconds": recovery_seconds},
            )
            stub_logs = self.slow_stub_logs()
            executions = derive_stub_executions(
                stub_logs,
                case,
                baseline_start=baseline_start,
                baseline_done=baseline_done,
                baseline_abort=baseline_abort,
                injection_epoch=injection_ts,
            )
            completed_executions = executions.completed
            stub_done_events = executions.done
            stub_abort_events = executions.aborted
            timings["steady_healthy_seconds"] = recovery_seconds
            intact, intact_detail = self.seeded_state_intact()
            recovered_within = final_status in {"complete", "failed"} and recovery_seconds is not None and recovery_seconds <= HARD_KILL_RECOVERY_BOUND_SECONDS
            work = {
                "lost_committed": 0 if intact and final_status in {"complete", "failed"} else 1,
                "duplicated_completed": max(0, completed_executions - 1),
                "stranded": 0 if final_status in {"complete", "failed"} else 1,
                "run_id": run_id,
                "run_final_status": final_status,
                "run_error_code": final.get("error_code"),
                "interrupted_node_executions": executions.interrupted,
                "completed_node_executions": completed_executions,
                "stub_done_events": stub_done_events,
                "stub_abort_events": stub_abort_events,
                "seeded_state": intact_detail,
            }
            facts = {
                "work": {key: work[key] for key in ("lost_committed", "duplicated_completed", "stranded")},
                "requests": stats,
                "recovered_within_window": recovered_within,
                "seeded_state_intact": intact,
                "recovery_seconds": recovery_seconds,
                "recovery_bound_seconds": HARD_KILL_RECOVERY_BOUND_SECONDS,
                "run_final_status": final_status,
                "run_error_code": final.get("error_code"),
                "completed_executions": completed_executions,
            }
            verdict = evaluate_case("worker-hard-kill", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=recovery_seconds,
                rpo=observed_rpo(
                    intact,
                    "committed runs",
                    f"in-flight run recovered by the stale-heartbeat backstop (2 x SAQ_JOB_HEARTBEAT = 600s + 60s reconcile); completed executions={completed_executions}",
                ),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "run_id": run_id,
                    "victim_worker_pod": worker,
                    "transitions": transitions,
                    "run_error_code": final.get("error_code"),
                    "run_error_detail": self.redact(str(final.get("error_detail") or ""))[:400],
                    "handback_seconds_seen": pending_seconds,
                    "injection_epoch": injection_ts,
                },
            )

    def _psql_ok(self, namespace: str, pod: str) -> bool:
        proc = self.kube(
            "psql-select-1",
            "-n",
            namespace,
            "exec",
            pod,
            "--",
            "psql",
            "-U",
            "farna_control",
            "-d",
            "farna_control",
            "-tA",
            "-c",
            "SELECT 1",
            timeout=15,
            record=False,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "1"

    def _redis_dbsize(self, pod: str) -> int:
        proc = self.kube(
            "redis-dbsize",
            "-n",
            DEPS_NAMESPACE,
            "exec",
            pod,
            "--",
            "redis-cli",
            "DBSIZE",
            timeout=15,
            record=False,
            check=False,
        )
        try:
            return int(proc.stdout.strip())
        except ValueError:
            return -1

    def _redis_ping(self, pod: str) -> bool:
        proc = self.kube(
            "redis-ping-check",
            "-n",
            DEPS_NAMESPACE,
            "exec",
            pod,
            "--",
            "redis-cli",
            "ping",
            timeout=15,
            record=False,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "PONG"

    def _service_ready_endpoints(self) -> list[str] | None:
        proc = self.kube(
            "get-endpointslices",
            "-n",
            NAMESPACE,
            "get",
            "endpointslices",
            "-l",
            f"kubernetes.io/service-name={self.backend_service}",
            "-o",
            "json",
            timeout=15,
            record=False,
            check=False,
        )
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        names = {name for item in data.get("items") or [] for endpoint in item.get("endpoints") or [] if (name := _service_endpoint_name(endpoint))}
        return sorted(names)

    def _redis_worker_counts(self, redis_pod: str) -> dict[str, int] | None:
        scan = self.kube(
            "redis-scan-stats",
            "-n",
            DEPS_NAMESPACE,
            "exec",
            redis_pod,
            "--",
            "redis-cli",
            "--scan",
            "--pattern",
            "saq:*:stats",
            timeout=15,
            record=False,
            check=False,
        )
        if scan.returncode != 0:
            return None
        counts: dict[str, int] = {}
        now_ms = int(time.time() * 1000)
        for key in sorted(line.strip() for line in scan.stdout.splitlines() if line.strip()):
            zrange = self.kube(
                "redis-zrange-stats",
                "-n",
                DEPS_NAMESPACE,
                "exec",
                redis_pod,
                "--",
                "redis-cli",
                "--raw",
                "zrange",
                key,
                "0",
                "-1",
                "withscores",
                timeout=15,
                record=False,
                check=False,
            )
            if zrange.returncode != 0:
                return None
            try:
                queue, live = parse_worker_stats_zrange(key, zrange.stdout, now_ms)
            except ValueError:
                return None
            counts[queue] = counts.get(queue, 0) + live
        return counts

    def _replica_readiness_sample(self, pod: str) -> dict[str, Any] | None:
        script = (
            "import sys, urllib.error, urllib.request\n"
            "try:\n"
            "    response = urllib.request.urlopen('http://127.0.0.1:8000/healthz/ready', timeout=4)\n"
            "    code = response.status\n"
            "    body = response.read().decode('utf-8', 'replace')\n"
            "except urllib.error.HTTPError as exc:\n"
            "    code = exc.code\n"
            "    body = exc.read().decode('utf-8', 'replace')\n"
            "except Exception as exc:\n"
            "    print('TRANSPORT ' + type(exc).__name__)\n"
            "    sys.exit(0)\n"
            "print('HTTP ' + str(code))\n"
            "print(body)\n"
        )
        proc = self.kube(
            "replica-readiness-sample",
            "-n",
            NAMESPACE,
            "exec",
            pod,
            "--",
            "python3",
            "-c",
            script,
            timeout=15,
            record=False,
            check=False,
        )
        lines = proc.stdout.splitlines()
        if proc.returncode != 0 or not lines or not lines[0].startswith("HTTP "):
            return None
        try:
            code = int(lines[0].split()[1])
        except (IndexError, ValueError):
            return None
        body: Any = None
        if len(lines) > 1:
            try:
                body = json.loads("\n".join(lines[1:]))
            except json.JSONDecodeError:
                body = None
        if not isinstance(body, dict):
            return None
        checks_raw = body.get("checks") if isinstance(body.get("checks"), dict) else {}
        checks = {str(name): str(value.get("status")) for name, value in checks_raw.items() if isinstance(value, dict)}
        return {
            "http": code,
            "overall": body.get("status"),
            "degraded": sorted(name for name, status in checks.items() if status == "degraded"),
            "unavailable": sorted(name for name, status in checks.items() if status == "unavailable"),
            "checks": checks,
        }

    def _sample_redis_timeline(self, redis_pod: str, backend_pods: list[str]) -> dict[str, Any]:
        started = time.time()
        redis_up = self._redis_ping(redis_pod)
        ready_endpoints = self._service_ready_endpoints()
        workers_by_queue = self._redis_worker_counts(redis_pod)
        readiness_at = time.time()
        replicas = {pod: self._replica_readiness_sample(pod) for pod in backend_pods}
        return {
            "at": started,
            "readiness_at": readiness_at,
            "redis_up": redis_up,
            "ready_endpoints": ready_endpoints,
            "workers_by_queue": workers_by_queue,
            "replicas": replicas,
        }

    def _backend_pod_min_age_seconds(self) -> float:
        now = time.time()
        ages: list[float] = []
        for item in self.backend_pods():
            started = str((item.get("status") or {}).get("startTime") or "")
            if not started:
                continue
            try:
                started_at = datetime.fromisoformat(started).timestamp()
            except ValueError:
                continue
            ages.append(now - started_at)
        return min(ages) if ages else 0.0

    def wait_backend_past_boot_grace(self, grace_seconds: float = 140.0, timeout: float = 300.0) -> float:
        """Wait until every backend pod is older than the readiness boot grace.

        The redis-restart case measures steady-state dependency behaviour, but
        the fleet gates report ``ok`` during the first 120s of each API
        process's life. Run alone the case starts inside that window and the
        boot grace masks the dependency failure; the full rehearsal reaches it
        minutes after install. Waiting here makes a subset run measure the
        same steady state as the full run.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            age = self._backend_pod_min_age_seconds()
            if age >= grace_seconds:
                return age
            time.sleep(min(5.0, max(0.1, grace_seconds - age)))
        raise RehearsalError(f"backend pods did not pass the {grace_seconds}s readiness boot grace within {timeout}s")

    def case_postgres_restart(self) -> CaseResult:
        name = "postgres-restart"
        started = time.monotonic()
        with self.phase(name):
            pg_pod = self.pod_name(DEPS_NAMESPACE, POSTGRES_SELECTOR)
            pod_before = self.get_pod(DEPS_NAMESPACE, pg_pod)
            restarts_before = int((((pod_before.get("status") or {}).get("containerStatuses") or [{}])[0]).get("restartCount") or 0)
            self.wait_api_ready(timeout=180)
            client = self.start_client("postgres-restart", duration=60.0)
            time.sleep(2.5)
            injection_ts = time.time()
            injection = (
                f"execute `kill -QUIT 1` inside the single Postgres pod {pg_pod} (SIGQUIT immediate shutdown/crash of the "
                "postmaster; a PID-namespace init ignores SIGKILL from inside its namespace, so SIGQUIT exercises Postgres' "
                "own immediate-shutdown handler). The kubelet restarts the container in the same pod preserving the emptyDir "
                "data volume. This is a single-instance process restart, NOT a primary-to-standby failover."
            )
            kill = self.kube(
                "kill-postgres-pid1",
                "-n",
                DEPS_NAMESPACE,
                "exec",
                pg_pod,
                "--",
                "kill",
                "-QUIT",
                "1",
                timeout=30,
                check=False,
            )
            self.wait_for(
                "postgres-container-restarted",
                lambda: int((((self.get_pod(DEPS_NAMESPACE, pg_pod).get("status") or {}).get("containerStatuses") or [{}])[0]).get("restartCount") or 0) > restarts_before,
                timeout=90.0,
                interval=1.0,
                description="postgres container restartCount to increment",
            )
            self.wait_deployment_ready(DEPS_NAMESPACE, "postgres", 1, timeout=180)
            self.wait_for(
                "postgres-ready",
                lambda: self._psql_ok(DEPS_NAMESPACE, pg_pod),
                timeout=180.0,
                interval=2.0,
                description="Postgres to answer SELECT 1 after the restart",
            )
            db_restored = round(time.time() - injection_ts, 3)
            self.api.stop()
            ready_restored: float | None = None
            readiness_error: str | None = None
            try:
                self.wait_api_ready(timeout=300)
            except RehearsalError as exc:
                readiness_error = str(exc)
            else:
                ready_restored = round(time.time() - injection_ts, 3)
            measurement = self.finish_client("postgres-restart", client, wait_timeout=90.0)
            stats, timings = self._collect_requests(
                name,
                measurement,
                injection_ts,
                extra_timings={"db_restored_seconds": db_restored, "readiness_restored_seconds": ready_restored},
            )
            steady_candidates = [value for value in (timings.get("last_error_seconds"), ready_restored) if value is not None]
            timings["steady_healthy_seconds"] = round(max(steady_candidates or [0.0]), 3)
            intact, intact_detail = self.seeded_state_intact()
            recovered = bool(timings.get("first_success_seconds") is not None and ready_restored is not None and ready_restored <= 300)
            work = {
                "lost_committed": 0 if intact else 1,
                "duplicated_completed": 0,
                "stranded": 0,
                "seeded_state": intact_detail,
            }
            facts = {
                "work": work,
                "requests": stats,
                "recovered_within_window": recovered,
                "seeded_state_intact": intact,
                "failover_exercised": False,
            }
            verdict = evaluate_case("postgres-restart", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=timings.get("first_success_after_last_failure_seconds", timings.get("first_success_seconds")),
                rpo=observed_rpo(intact, "committed Postgres rows", "WAL crash recovery on the same volume; no standby => no failover"),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "injection_exit_code": kill.returncode,
                    "container_restarts_before": restarts_before,
                    "db_restored_seconds": db_restored,
                    "readiness_restored_seconds": ready_restored,
                    "readiness_error": readiness_error,
                    "failover_exercised": False,
                    "injection_epoch": injection_ts,
                },
            )

    def case_redis_restart(self) -> CaseResult:
        name = "redis-restart"
        started = time.monotonic()
        with self.phase(name):
            redis_pod = self.pod_name(DEPS_NAMESPACE, REDIS_SELECTOR)
            restarts_before = int((((self.get_pod(DEPS_NAMESPACE, redis_pod).get("status") or {}).get("containerStatuses") or [{}])[0]).get("restartCount") or 0)
            keys_before = self._redis_dbsize(redis_pod)
            self.wait_api_ready(timeout=180)
            backend_pod_age = self.wait_backend_past_boot_grace()
            client = self.start_client("redis-restart", duration=60.0)
            backend_pods = sorted(str(item["metadata"]["name"]) for item in self.backend_pods())
            sampler = _RedisTimelineSampler(self, redis_pod, backend_pods)
            sampler.start()
            injection_ts = time.time()
            try:
                time.sleep(2.5)
                injection_ts = time.time()
                injection = (
                    f"execute `kill -TERM 1` inside the single Redis pod {redis_pod} (SIGTERM to redis-server, handled by Redis; "
                    "a PID-namespace init ignores SIGKILL from inside its namespace). The container restarts in the same pod; "
                    "Redis runs with --save '' --appendonly no and has no persistence volume. This is a single-instance restart, "
                    "NOT a Redis Sentinel/Cluster failover."
                )
                kill = self.kube(
                    "kill-redis-pid1",
                    "-n",
                    DEPS_NAMESPACE,
                    "exec",
                    redis_pod,
                    "--",
                    "kill",
                    "-TERM",
                    "1",
                    timeout=30,
                    check=False,
                )
                self.wait_for(
                    "redis-container-restarted",
                    lambda: int((((self.get_pod(DEPS_NAMESPACE, redis_pod).get("status") or {}).get("containerStatuses") or [{}])[0]).get("restartCount") or 0) > restarts_before,
                    timeout=90.0,
                    interval=1.0,
                    description="redis container restartCount to increment",
                )
                self.wait_deployment_ready(DEPS_NAMESPACE, "redis", 1, timeout=180)
                self.wait_for(
                    "redis-ping",
                    lambda: self._redis_ping(redis_pod),
                    timeout=120.0,
                    interval=1.0,
                    description="Redis to answer PING after the restart",
                )
                redis_restored = round(time.time() - injection_ts, 3)
                keys_after = self._redis_dbsize(redis_pod)
                self.api.stop()
                ready_restored: float | None = None
                readiness_error: str | None = None
                try:
                    self.wait_api_ready(timeout=300)
                except RehearsalError as exc:
                    readiness_error = str(exc)
                else:
                    ready_restored = round(time.time() - injection_ts, 3)
                time.sleep(2.0)
            finally:
                timeline_samples = sampler.stop()
                timeline_summary = summarise_redis_timeline(timeline_samples, injection_ts)
                self.evidence.write_json(
                    "redis-restart-timeline.json",
                    {"injection_epoch": injection_ts, "summary": timeline_summary, "samples": timeline_samples},
                )
            measurement = self.finish_client("redis-restart", client, wait_timeout=90.0)
            stats, timings = self._collect_requests(
                name,
                measurement,
                injection_ts,
                extra_timings={
                    "redis_restored_seconds": redis_restored,
                    "readiness_restored_seconds": ready_restored,
                },
            )
            steady_candidates = [value for value in (timings.get("last_error_seconds"), ready_restored) if value is not None]
            timings["steady_healthy_seconds"] = round(max(steady_candidates or [0.0]), 3)
            intact, intact_detail = self.seeded_state_intact()

            fast_run_ok = False
            fast_detail = ""
            if intact:
                try:
                    fast_run = self.trigger_run("trigger-post-redis-run", self.pipeline_runs["fast"])
                    final = self.wait_run_status("post-redis-fast-run", fast_run, {"complete"}, timeout=120)
                    fast_run_ok = str(final.get("status")) == "complete"
                    fast_detail = f"run {fast_run} reached {final.get('status')}"
                except RehearsalError as exc:
                    fast_detail = str(exc)
            work = {
                "lost_committed": 0 if intact else 1,
                "duplicated_completed": 0,
                "stranded": 0,
                "seeded_state": intact_detail,
                "volatile_redis_keys_before": keys_before,
                "volatile_redis_keys_after": keys_after,
                "post_recovery_run": fast_detail,
            }
            recovered = bool(timings.get("first_success_seconds") is not None and ready_restored is not None and ready_restored <= 300)
            facts = {
                "work": {key: work[key] for key in ("lost_committed", "duplicated_completed", "stranded")},
                "requests": stats,
                "recovered_within_window": recovered,
                "seeded_state_intact": intact,
                "post_recovery_run_completed_once": fast_run_ok,
                "failover_exercised": False,
            }
            verdict = evaluate_case("redis-restart", facts)
            return CaseResult(
                case_id=name,
                title=CASE_TITLES[name],
                injection=injection,
                facts=facts,
                verdict=verdict,
                elapsed_seconds=time.monotonic() - started,
                rto_seconds=timings.get("first_success_after_last_failure_seconds", timings.get("first_success_seconds")),
                rpo=observed_rpo(
                    intact,
                    "committed Postgres items",
                    f"volatile Redis queue keys reset ({keys_before} -> {keys_after}); queue durability requires customer-operated Redis replication/persistence",
                ),
                required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
                errors=stats,
                work=work,
                timings=timings,
                extra={
                    "injection_exit_code": kill.returncode,
                    "container_restarts_before": restarts_before,
                    "backend_pod_age_seconds_before_injection": round(backend_pod_age, 3),
                    "redis_restored_seconds": redis_restored,
                    "readiness_restored_seconds": ready_restored,
                    "readiness_error": readiness_error,
                    "keys_before": keys_before,
                    "keys_after": keys_after,
                    "post_recovery_run": fast_detail,
                    "failover_exercised": False,
                    "injection_epoch": injection_ts,
                    "timeline": timeline_summary,
                },
            )

    # -- migration failure helpers / case -------------------------------

    def _alembic_revision(self, namespace: str, pg_pod: str) -> str:
        rows = self.psql(namespace, pg_pod, "SELECT version_num FROM alembic_version ORDER BY version_num")
        revisions = [line.strip() for line in rows.splitlines() if line.strip()]
        return revisions[0] if len(revisions) == 1 else f"unexpected:{revisions!r}"

    @staticmethod
    def _missing_migration_job_status() -> dict[str, Any]:
        return {"exists": False, "failed": False, "succeeded": False}

    @staticmethod
    def _migration_job_created_at(job: dict[str, Any]) -> str:
        metadata = job.get("metadata") or {}
        return str(metadata.get("creationTimestamp") or "")

    @staticmethod
    def _summarize_migration_job(job: dict[str, Any]) -> dict[str, Any]:
        status = job.get("status") or {}
        conditions = {str(c.get("type")): str(c.get("status")) for c in status.get("conditions") or []}
        metadata = job.get("metadata") or {}
        raw_failed = int(status.get("failed") or 0)
        raw_succeeded = int(status.get("succeeded") or 0)
        return {
            "exists": True,
            "name": str(metadata.get("name") or ""),
            "failed": conditions.get("Failed") == "True" or raw_failed >= 3,
            "succeeded": conditions.get("Complete") == "True" or raw_succeeded >= 1,
            "raw_failed": raw_failed,
            "raw_succeeded": raw_succeeded,
            "active": int(status.get("active") or 0),
        }

    def _migration_job_status(self) -> dict[str, Any]:
        proc = self.kube(
            "get-migration-jobs",
            "-n",
            MIGRATE_NAMESPACE,
            "get",
            "jobs",
            "-l",
            "app.kubernetes.io/component=migrate",
            "-o",
            "json",
            timeout=60,
            record=False,
            check=False,
        )
        if proc.returncode != 0:
            return self._missing_migration_job_status()
        items = list(json.loads(proc.stdout).get("items") or [])
        if not items:
            return self._missing_migration_job_status()
        job = max(items, key=self._migration_job_created_at)
        return self._summarize_migration_job(job)

    def _migration_partial_objects(self, namespace: str, pg_pod: str) -> list[str]:
        present: list[str] = []
        table = self.psql(namespace, pg_pod, "SELECT to_regclass('public.schema_release') IS NOT NULL")
        if table.strip() == "t":
            present.append("schema_release table (migration 0379)")
        column = self.psql(
            namespace,
            pg_pod,
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='pipelines' AND column_name='idempotency_key')",
        )
        if column.strip() == "t":
            present.append("pipelines.idempotency_key column (migration 0380)")
        return present

    def _pipeline_lock_held(self, pg_pod: str) -> bool:
        try:
            count = self.psql(
                MIGRATE_NAMESPACE,
                pg_pod,
                "SELECT count(*) FROM pg_stat_activity WHERE state='active' AND pid <> pg_backend_pid() AND query LIKE '%pg_sleep(300)%'",
            )
        except RehearsalError:
            return False
        return count.strip() not in {"0", ""}

    def _migration_waiting_on_lock(self, pg_pod: str) -> bool:
        try:
            count = self.psql(
                MIGRATE_NAMESPACE,
                pg_pod,
                "SELECT count(*) FROM pg_stat_activity WHERE state='active' AND pid <> pg_backend_pid() AND wait_event_type='Lock' AND query ILIKE '%alter table%' AND query ILIKE '%pipelines%'",
            )
        except RehearsalError:
            return False
        return count.strip() not in {"0", ""}

    def _migration_job_snapshot_dir(self) -> bool:
        try:
            proc = self.kube(
                "migration-job-snapshot-check",
                "-n",
                MIGRATE_NAMESPACE,
                "get",
                "job",
                "-l",
                "app.kubernetes.io/component=migrate",
                "-o",
                'jsonpath={.items[0].spec.template.spec.containers[0].env[?(@.name=="FARNA_CONTROL_SNAPSHOT_DIR")].value}',
                timeout=60,
                record=False,
            )
        except RehearsalError:
            return False
        return proc.stdout.strip() == "/backups"

    def _write_migration_values(self, prefix: str, *, backend_image: str, frontend_image: str) -> Path:
        return self.write_temp_file(
            prefix,
            VALUES_FILENAME,
            self.values_text(
                backend_image=backend_image,
                frontend_image=frontend_image,
                postgres_host=f"postgres.{MIGRATE_NAMESPACE}.svc.cluster.local",
                database="farna_control",
                backend_replicas=2,
                hook_delete_policy="before-hook-creation",
                redis_host=f"redis.{MIGRATE_NAMESPACE}.svc.cluster.local",
                extra_env={"FARNA_CONTROL_EVIDENCE_SIGNING_KEY": self.migration_evidence_key_pem},
                evidence_mint=False,
            ),
        )

    def _deploy_migration_dependencies(self) -> str:
        for item in self._postgres_manifests(
            MIGRATE_NAMESPACE,
            node=self.deps_node,
            password=self.db_password,
            database="farna_control",
        ) + self._redis_manifests(MIGRATE_NAMESPACE, node=self.deps_node):
            self.apply_json(f"apply-migrate-{item['kind'].lower()}-{item['metadata']['name']}", item)
        for dep in ("postgres", "redis"):
            self.kube(
                f"wait-migrate-{dep}",
                "-n",
                MIGRATE_NAMESPACE,
                "rollout",
                "status",
                f"deployment/{dep}",
                KUBECTL_TIMEOUT_180S,
                timeout=200,
            )
        pg_pod = self.pod_name(MIGRATE_NAMESPACE, POSTGRES_SELECTOR)
        self.wait_for(
            "migrate-pg-ready",
            lambda: self._psql_ok(MIGRATE_NAMESPACE, pg_pod),
            timeout=120,
            interval=2,
            description="migration Postgres ready",
        )
        return pg_pod

    def _start_migration_old_release(self, pg_pod: str, values_old: Path) -> tuple[str, str, PortForward, int]:
        self.helm(
            "helm-install-migrate-old-release",
            "install",
            MIGRATE_RELEASE,
            str(self.chart_dir),
            "--namespace",
            MIGRATE_NAMESPACE,
            "--values",
            str(values_old),
            "--wait",
            "--timeout",
            "15m",
            timeout=960,
        )
        revision_k = self._alembic_revision(MIGRATE_NAMESPACE, pg_pod)
        pg_service = f"{MIGRATE_RELEASE}-{APP_NAME}-backend"
        migrate_forward = PortForward(self.context, MIGRATE_NAMESPACE, pg_service)
        self.port_forwards.append(migrate_forward)
        old_port = migrate_forward.start()
        self.wait_api_ready(port=old_port)
        return revision_k, pg_service, migrate_forward, old_port

    def _seed_migration_old_release(self, pg_pod: str, old_port: int) -> tuple[str, dict[str, Any]]:
        old_token = self.login(port=old_port)
        old_pipeline = (
            self.api_request(
                "migrate-seed-pipeline",
                "POST",
                PIPELINES_API_PATH,
                token=old_token,
                body={"name": f"migrate-seeded-{uuid.uuid4().hex[:8]}", "description": "survives the failed migration"},
                port=old_port,
            )
            or {}
        )
        old_pipeline_id = str(old_pipeline.get("id") or "")
        if not old_pipeline_id:
            raise RehearsalError("migration old release seed pipeline returned no id")
        self.psql(
            MIGRATE_NAMESPACE,
            pg_pod,
            "CREATE TABLE IF NOT EXISTS fi_migrate_probe (k text PRIMARY KEY, v text NOT NULL); INSERT INTO fi_migrate_probe (k, v) VALUES ('probe','survives-migration') ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
            record=True,
        )
        old_version = self.api_request("migrate-old-deployment", "GET", "/api/v1/deployment", port=old_port) or {}
        return old_pipeline_id, old_version

    def _start_first_migration_upgrade(self, values_new: Path, log_handle: Any) -> subprocess.Popen[str]:
        return subprocess.Popen(  # noqa: S603
            [  # noqa: S607
                "helm",
                "--kube-context",
                self.context,
                "upgrade",
                MIGRATE_RELEASE,
                str(self.chart_dir),
                "--namespace",
                MIGRATE_NAMESPACE,
                "--values",
                str(values_new),
                "--wait",
                "--timeout",
                "10m",
            ],
            cwd=REPO_ROOT,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def _drive_migration_db_outage(
        self,
        upgrade_proc: subprocess.Popen[str],
        pg_pod: str,
        injection_ts: float,
    ) -> tuple[float | None, int | None, int]:
        kill_count = 0
        job_failed_at: float | None = None
        helm_exit: int | None = None
        deadline = time.monotonic() + 300.0
        job_failed = False
        while time.monotonic() < deadline:
            helm_exit = upgrade_proc.poll()
            job_status = self._migration_job_status()
            if job_status.get("failed") and not job_failed:
                job_failed = True
                job_failed_at = round(time.time() - injection_ts, 3)
            if job_failed or helm_exit is not None:
                break
            pod_state = self.get_pod(MIGRATE_NAMESPACE, pg_pod)
            if (pod_state.get("status") or {}).get("phase") == "Running":
                self.kube(
                    "inject-postgres-down",
                    "-n",
                    MIGRATE_NAMESPACE,
                    "exec",
                    pg_pod,
                    "--",
                    "kill",
                    "-QUIT",
                    "1",
                    timeout=6,
                    record=False,
                    check=False,
                )
                kill_count += 1
            time.sleep(0.4)
        return job_failed_at, helm_exit, kill_count

    def _settle_first_migration_upgrade(
        self,
        upgrade_proc: subprocess.Popen[str],
        helm_exit: int | None,
    ) -> int | None:
        if helm_exit is None:
            try:
                upgrade_proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                upgrade_proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    upgrade_proc.wait(timeout=10)
            helm_exit = upgrade_proc.returncode
        return helm_exit

    def _restore_migration_postgres_after_outage(self) -> str:
        self.wait_deployment_ready(MIGRATE_NAMESPACE, "postgres", 1, timeout=240)
        postgres_pod = self.pod_name(MIGRATE_NAMESPACE, POSTGRES_SELECTOR)
        self.wait_for(
            "migrate-postgres-recovered",
            lambda: self._psql_ok(MIGRATE_NAMESPACE, postgres_pod),
            timeout=240.0,
            interval=2.0,
            description="migration Postgres to answer SELECT 1 after the injected outage",
        )
        return postgres_pod

    def _observe_old_release_serving(self, migrate_forward: PortForward, old_pipeline_id: str) -> tuple[bool, str]:
        old_serving = False
        old_serving_detail = ""
        try:
            self.wait_deployment_ready(
                MIGRATE_NAMESPACE,
                f"{MIGRATE_RELEASE}-{APP_NAME}-backend",
                2,
                timeout=300,
            )
            old_port = migrate_forward.ensure()
            self.wait_api_ready(port=old_port, timeout=300)
            old_token = self.login(port=old_port)
            seeded_pipeline = (
                self.api_request(
                    "migrate-old-pipeline-after-db",
                    "GET",
                    f"{PIPELINES_API_PATH}/{old_pipeline_id}",
                    token=old_token,
                    port=old_port,
                )
                or {}
            )
            old_serving = str(seeded_pipeline.get("id")) == old_pipeline_id
            old_serving_detail = f"old release served pipeline {old_pipeline_id}"
        except RehearsalError as exc:
            old_serving_detail = str(exc)
        return old_serving, old_serving_detail

    def _helm_fix_forward_upgrade(self, values_new: Path) -> subprocess.CompletedProcess[str]:
        return self.cmd(
            "helm-upgrade-fix-forward",
            [
                "helm",
                "--kube-context",
                self.context,
                "upgrade",
                MIGRATE_RELEASE,
                str(self.chart_dir),
                "--namespace",
                MIGRATE_NAMESPACE,
                "--values",
                str(values_new),
                "--wait",
                "--timeout",
                "15m",
            ],
            timeout=960,
            check=False,
        )

    def _verify_migration_post_forward(self, postgres_pod: str, old_pipeline_id: str, new_port: int) -> bool:
        seeded_ok = False
        try:
            self.wait_api_ready(port=new_port, timeout=300)
            new_token = self.login(port=new_port)
            new_pipeline = (
                self.api_request(
                    "migrate-pipeline-after-forward",
                    "GET",
                    f"{PIPELINES_API_PATH}/{old_pipeline_id}",
                    token=new_token,
                    port=new_port,
                )
                or {}
            )
            probe_value = self.psql(MIGRATE_NAMESPACE, postgres_pod, "SELECT v FROM fi_migrate_probe WHERE k='probe'")
            seeded_ok = str(new_pipeline.get("id")) == old_pipeline_id and probe_value == "survives-migration"
        except RehearsalError as exc:
            self.evidence.write_text("migration-post-forward-error.txt", str(exc))
        return seeded_ok

    def _verify_migration_fix_forward(
        self,
        *,
        fix_forward_ok: bool,
        postgres_pod: str,
        old_pipeline_id: str,
        pg_service: str,
        migrate_forward: PortForward,
        current_revision: str,
        partial: list[str],
    ) -> tuple[str, list[str], bool, dict[str, Any], bool]:
        final_revision = current_revision
        final_partial = partial
        if fix_forward_ok:
            final_revision = self._alembic_revision(MIGRATE_NAMESPACE, postgres_pod)
            final_partial = self._migration_partial_objects(MIGRATE_NAMESPACE, postgres_pod)
        migrate_forward.stop()
        new_forward = PortForward(self.context, MIGRATE_NAMESPACE, pg_service)
        self.port_forwards.append(new_forward)
        new_port = new_forward.start()
        seeded_ok = self._verify_migration_post_forward(postgres_pod, old_pipeline_id, new_port)
        new_deployment = self.api_request("migrate-new-deployment", "GET", "/api/v1/deployment", port=new_port) if fix_forward_ok else {}
        chart_sets_snapshot = self._migration_job_snapshot_dir()
        return final_revision, final_partial, seeded_ok, new_deployment, chart_sets_snapshot

    def _migration_case_result(self, data: dict[str, Any]) -> CaseResult:
        name = data["name"]
        started = data["started"]
        injection = data["injection"]
        injection_ts = data["injection_ts"]
        revision_k = data["revision_k"]
        current_revision = data["current_revision"]
        final_revision = data["final_revision"]
        final_partial = data["final_partial"]
        partial = data["partial"]
        seeded_ok = data["seeded_ok"]
        stats = data["stats"]
        timings = data["timings"]
        fix_forward_ok = data["fix_forward_ok"]
        fix_forward_seconds = data["fix_forward_seconds"]
        upgrade2 = data["upgrade2"]
        new_deployment = data["new_deployment"]
        chart_sets_snapshot = data["chart_sets_snapshot"]
        old_serving = data["old_serving"]
        old_serving_detail = data["old_serving_detail"]
        old_version = data["old_version"]
        job_failed_at = data["job_failed_at"]
        failed_at = data["failed_at"]
        helm_exit = data["helm_exit"]
        upgrade_log = data["upgrade_log"]
        kill_count = data["kill_count"]
        db_restored = data["db_restored"]
        schema_stable = current_revision == revision_k
        migration_job_failed = job_failed_at is not None
        postgres_kill_issued = kill_count >= 1
        work = {
            "lost_committed": 0 if seeded_ok else 1,
            "duplicated_completed": 0,
            "stranded": 0,
            "seeded_pipeline": seeded_ok,
            "schema_revision_before": revision_k,
            "schema_revision_after_failure": current_revision,
            "schema_revision_after_fix_forward": final_revision,
        }
        facts = {
            "work": {key: work[key] for key in ("lost_committed", "duplicated_completed", "stranded")},
            "requests": stats,
            "migration_job_failed": migration_job_failed,
            "postgres_kill_issued": postgres_kill_issued,
            "schema_revision_stable_at_k": schema_stable,
            "partial_objects_absent": not partial,
            "old_release_serving_during_failure": old_serving,
            "fix_forward_succeeded": fix_forward_ok and final_revision != revision_k,
            "seeded_state_intact": seeded_ok,
            "chart_snapshot_present": chart_sets_snapshot,
        }
        verdict = evaluate_case("migration-db-failure", facts)
        schema_detail = f"schema stayed at K={revision_k} during the failed migration" if schema_stable else f"schema moved from K={revision_k} to {current_revision} during the failed migration"
        rpo = observed_rpo(
            seeded_ok,
            "committed rows",
            schema_detail + "; the chart pre-upgrade snapshot is on its separate PVC (FAR-2675); recovery also keeps an off-cluster dump",
        )
        return CaseResult(
            case_id=name,
            title=CASE_TITLES[name],
            injection=injection,
            facts=facts,
            verdict=verdict,
            elapsed_seconds=time.monotonic() - started,
            rto_seconds=timings.get("first_success_after_last_failure_seconds", timings.get("first_success_seconds")),
            rpo=rpo,
            required_infrastructure=REQUIRED_INFRASTRUCTURE[name],
            errors=stats,
            work=work,
            timings=timings,
            extra={
                "revision_k": revision_k,
                "revision_after_failure": current_revision,
                "partial_objects_after_failure": partial,
                "revision_after_fix_forward": final_revision,
                "partial_objects_after_fix_forward": final_partial,
                "old_release_version": old_version.get("version"),
                "old_release_serving_after_db_restore": old_serving,
                "old_release_serving_detail": old_serving_detail,
                "migration_job_failed_at_seconds": job_failed_at if job_failed_at is not None else failed_at,
                "helm_first_upgrade_exit": helm_exit,
                "helm_first_upgrade_log_tail": self.redact(_tail(upgrade_log.read_text(encoding="utf-8") if upgrade_log.exists() else "")),
                "postgres_kill_count": kill_count,
                "db_restored_seconds": db_restored,
                "fix_forward_seconds": fix_forward_seconds,
                "fix_forward_exit": upgrade2.returncode,
                "fix_forward_stderr_tail": self.redact(_tail(upgrade2.stderr or "")),
                "new_release_version": (new_deployment or {}).get("version") if isinstance(new_deployment, dict) else None,
                "chart_sets_snapshot_dir": chart_sets_snapshot,
                "injection_epoch": injection_ts,
            },
        )

    def case_migration_db_failure(self) -> CaseResult:
        name = "migration-db-failure"
        started = time.monotonic()
        with self.phase(name):
            values_old = self._write_migration_values(
                "fi-migrate-old-",
                backend_image=self.release_backend_image,
                frontend_image=self.release_frontend_image,
            )
            pg_pod = self._deploy_migration_dependencies()
            revision_k, pg_service, migrate_forward, old_port = self._start_migration_old_release(pg_pod, values_old)
            old_pipeline_id, old_version = self._seed_migration_old_release(pg_pod, old_port)

            values_new = self._write_migration_values(
                "fi-migrate-new-",
                backend_image=self.app_backend_image,
                frontend_image=self.app_frontend_image,
            )
            lock_script = "BEGIN; LOCK TABLE pipelines IN ACCESS SHARE MODE; SELECT pg_sleep(300); COMMIT;"
            # Fixed argv, no shell.
            lock_proc = subprocess.Popen(  # noqa: S603
                [  # noqa: S607
                    "kubectl",
                    "--context",
                    self.context,
                    "-n",
                    MIGRATE_NAMESPACE,
                    "exec",
                    pg_pod,
                    "--",
                    "psql",
                    "-U",
                    "farna_control",
                    "-d",
                    "farna_control",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    lock_script,
                ],
                cwd=REPO_ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            self._migration_lock_proc = lock_proc
            try:
                self.wait_for(
                    "pipeline-lock-held",
                    lambda: self._pipeline_lock_held(pg_pod),
                    timeout=30.0,
                    interval=0.5,
                    description="the rehearsal ACCESS SHARE lock on pipelines to be held",
                )
                upgrade_log = self.write_temp_file("fi-helm-log-", "first-upgrade.log", "")
                with upgrade_log.open("w", encoding="utf-8") as log_handle:
                    upgrade_proc = self._start_first_migration_upgrade(values_new, log_handle)
                    self.wait_for(
                        "migration-job-waiting-on-lock",
                        lambda: self._migration_waiting_on_lock(pg_pod),
                        timeout=120.0,
                        interval=1.0,
                        description="the Helm pre-upgrade migration Job to block on the pipelines lock",
                    )
                    client = self.start_client(
                        "migration-db-failure",
                        duration=55.0,
                        namespace=MIGRATE_NAMESPACE,
                        service=pg_service,
                    )
                    time.sleep(1.5)
                    injection_ts = time.time()
                    injection = (
                        "Hold ACCESS SHARE on pipelines (compatible with the pre-upgrade pg_dump snapshot, blocking the "
                        f"migration's ALTER TABLE), start `helm upgrade` to the current backend image (chart pre-upgrade migration "
                        f"Job snapshots then runs `alembic upgrade heads` from {revision_k}), confirm the migration is blocked on "
                        f"the lock, then repeatedly `kill -QUIT 1` the migration release's single Postgres pod ({pg_pod}) until the "
                        "Job fails. NOT a failover; the chart pre-upgrade snapshot completes before the migration begins (FAR-2675). "
                        "Finally restore Postgres and run `helm upgrade` again (fix-forward)."
                    )
                    job_failed_at, helm_exit, kill_count = self._drive_migration_db_outage(upgrade_proc, pg_pod, injection_ts)
                    helm_exit = self._settle_first_migration_upgrade(upgrade_proc, helm_exit)
                failed_at = round(time.time() - injection_ts, 3)
                postgres_pod = self._restore_migration_postgres_after_outage()
                db_restored = round(time.time() - injection_ts, 3)
                current_revision = self._alembic_revision(MIGRATE_NAMESPACE, postgres_pod)
                partial = self._migration_partial_objects(MIGRATE_NAMESPACE, postgres_pod)
                old_serving, old_serving_detail = self._observe_old_release_serving(migrate_forward, old_pipeline_id)
                measurement = self.finish_client("migration-db-failure", client, wait_timeout=90.0)
                stats, timings = self._collect_requests(
                    name,
                    measurement,
                    injection_ts,
                    extra_timings={"db_restored_seconds": db_restored},
                )
                fix_forward_started = time.monotonic()
                with contextlib.suppress(ProcessLookupError, OSError):
                    lock_proc.terminate()
                upgrade2 = self._helm_fix_forward_upgrade(values_new)
                fix_forward_seconds = round(time.monotonic() - fix_forward_started, 3)
                fix_forward_ok = upgrade2.returncode == 0
                final_revision, final_partial, seeded_ok, new_deployment, chart_sets_snapshot = self._verify_migration_fix_forward(
                    fix_forward_ok=fix_forward_ok,
                    postgres_pod=postgres_pod,
                    old_pipeline_id=old_pipeline_id,
                    pg_service=pg_service,
                    migrate_forward=migrate_forward,
                    current_revision=current_revision,
                    partial=partial,
                )
                timings["steady_healthy_seconds"] = round(db_restored + fix_forward_seconds, 3)
                return self._migration_case_result(
                    {
                        "name": name,
                        "started": started,
                        "injection": injection,
                        "injection_ts": injection_ts,
                        "revision_k": revision_k,
                        "current_revision": current_revision,
                        "final_revision": final_revision,
                        "final_partial": final_partial,
                        "partial": partial,
                        "seeded_ok": seeded_ok,
                        "stats": stats,
                        "timings": timings,
                        "fix_forward_ok": fix_forward_ok,
                        "fix_forward_seconds": fix_forward_seconds,
                        "upgrade2": upgrade2,
                        "new_deployment": new_deployment,
                        "chart_sets_snapshot": chart_sets_snapshot,
                        "old_serving": old_serving,
                        "old_serving_detail": old_serving_detail,
                        "old_version": old_version,
                        "job_failed_at": job_failed_at,
                        "failed_at": failed_at,
                        "helm_exit": helm_exit,
                        "upgrade_log": upgrade_log,
                        "kill_count": kill_count,
                        "db_restored": db_restored,
                    }
                )
            finally:
                lock_proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    lock_proc.wait(timeout=5)
                if lock_proc.poll() is None:
                    lock_proc.kill()

    # -- orchestration / teardown ---------------------------------------

    def teardown(self) -> str:
        while self._active_samplers:
            self.stop_timeline_sampler(self._active_samplers[0])
        for forward in [self.api, *self.port_forwards]:
            forward.stop()
        proc = self._migration_lock_proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        if self.args.keep:
            print(f"--keep set: leaving kind cluster {self.cluster} in place", flush=True)
            return "kept"
        if not self.cluster_created:
            return "not-created"
        try:
            self.cmd("kind-delete-cluster", ["kind", "delete", "cluster", "--name", self.cluster], timeout=300)
        except RehearsalError as exc:
            print(f"teardown failed for kind cluster {self.cluster}: {exc}", file=sys.stderr, flush=True)
            raise
        proc = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True, timeout=60, check=False)  # noqa: S607
        remaining = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        if self.cluster in remaining:
            raise RehearsalError(f"kind delete cluster {self.cluster} returned success but the cluster is still listed")
        print(f"teardown: kind cluster {self.cluster} deleted", flush=True)
        return "deleted"

    def finalize(self, *, step_error: Exception | None, teardown_status: str) -> tuple[dict[str, Any], int]:
        total_elapsed = round(time.monotonic() - self.started, 3)
        completed = step_error is None and len(self.results) == len(self.selected_cases)
        findings = [result.case_id for result in self.results if result.verdict.is_finding]
        exit_code = 0 if completed else 1
        matrix = {
            "generated_at": utc_now(),
            "host": f"{platform.node()} ({platform.platform()})",
            "cluster": self.cluster,
            "teardown": teardown_status,
            "chart": str(self.chart_dir),
            "namespace": f"{NAMESPACE} (deps: {DEPS_NAMESPACE}, migration: {MIGRATE_NAMESPACE})",
            "images": {
                "release_tag": self.release_tag,
                "app_backend_image": self.app_backend_image,
                "app_backend_digest": self.backend_image_digest,
                "app_frontend_image": self.app_frontend_image,
                "release_backend_image": self.release_backend_image,
                "release_frontend_image": self.release_frontend_image,
                "deps_images": [POSTGRES_IMAGE, REDIS_IMAGE],
            },
            "selected_cases": list(self.selected_cases),
            "completed": completed,
            "exit_code": exit_code,
            "total_elapsed_seconds": total_elapsed,
            "findings": findings,
            "contract_boundary": CONTRACT_BOUNDARY,
            "cases": [result.to_dict() for result in self.results],
            "phases": self.phases,
        }
        if step_error is not None:
            matrix["step_error"] = f"{type(step_error).__name__}: {self.redact(str(step_error))}"
        self.evidence.write_json("matrix.json", matrix)
        report = render_report(matrix)
        self.evidence.write_text("report.txt", report)
        print()
        print(report)
        for temp in self.temp_dirs:
            shutil.rmtree(temp, ignore_errors=True)
        return matrix, exit_code

    def run_injections(self) -> None:
        case_functions: dict[str, Callable[[], CaseResult]] = {
            "backend-pod-kill": self.case_backend_pod_kill,
            "node-drain": self.case_node_drain,
            "worker-graceful-stop": self.case_worker_graceful_stop,
            "worker-hard-kill": self.case_worker_hard_kill,
            "postgres-restart": self.case_postgres_restart,
            "redis-restart": self.case_redis_restart,
            "migration-db-failure": self.case_migration_db_failure,
        }
        for case_id in self.selected_cases:
            result = case_functions[case_id]()
            self.results.append(result)
            print(
                f"CASE {result.case_id}: {result.verdict.verdict} ({result.verdict.reason})",
                flush=True,
            )

    def run(self) -> int:
        step_error: Exception | None = None
        teardown_status = "not-attempted"
        try:
            self.resolve_images()
            self.create_cluster()
            self.load_images()
            self.deploy_dependencies()
            self.install_app()
            self.deploy_slow_stub()
            self.seed_state()
            self.run_injections()
        except Exception as exc:  # the matrix/report is always written; teardown always runs
            step_error = exc
            print(f"REHEARSAL ERROR: {type(exc).__name__}: {self.redact(str(exc))}", file=sys.stderr, flush=True)
        finally:
            try:
                teardown_status = self.teardown()
            except Exception as exc:
                print(f"TEARDOWN ERROR: {type(exc).__name__}: {self.redact(str(exc))}", file=sys.stderr, flush=True)
                if step_error is None:
                    step_error = exc
        _matrix, exit_code = self.finalize(step_error=step_error, teardown_status=teardown_status)
        return exit_code


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--evidence-dir", type=Path, required=True, help="directory for matrix.json, report.txt and the redacted command transcript")
    parser.add_argument(
        "--cases",
        default="",
        help="comma-separated subset of case ids to run (default: all; e.g. redis-restart)",
    )
    parser.add_argument(
        "--chart-dir",
        type=Path,
        default=None,
        help="override the Helm chart directory (default: deploy/helm/farna-control)",
    )
    parser.add_argument("--release-tag", default=DEFAULT_RELEASE_TAG, help="previous published release tag used as the migration case's FROM release")
    parser.add_argument("--app-backend-image", default="", help="backend image for the reference topology (default: build the current checkout)")
    parser.add_argument("--app-frontend-image", default="", help="frontend image for the reference topology (default: build the current checkout)")
    parser.add_argument("--cluster-name", default="", help="kind cluster name (default: unique generated name)")
    parser.add_argument("--keep", action="store_true", help="leave the kind cluster in place for debugging (never deletes a pre-existing cluster)")
    args = parser.parse_args(argv)
    try:
        parse_case_selection(args.cases)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    rehearsal = Rehearsal(args)
    return rehearsal.run()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
