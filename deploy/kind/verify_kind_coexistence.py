#!/usr/bin/env python3
"""Kind coexistence rehearsal: two releases on one database, via Helm.

FAR-3150. This is the Kubernetes leg of the coexistence rehearsal
(``scripts/verify_compose_coexistence.py``). It creates a throwaway kind
cluster, installs in-cluster Postgres and Redis, installs release N-1 through
the Helm chart, seeds the same REST state the Compose harness seeds, installs
release N through the chart (its pre-install migration Job moves the schema
while N-1 still serves), and re-runs the shared A-D assertions through both
releases' Services (kubectl port-forward). The cluster is always deleted in a
finally block, and elapsed time plus per-phase timings are recorded in
``matrix.json`` / ``report.txt``.

Image sourcing:

* ``--from-tag`` always pulls the previous release's published backend and
  frontend images from GHCR.
* ``--to-tag`` defaults to ``head``, which builds the current checkout's
  backend (``backend/Dockerfile``) and frontend (``frontend/Dockerfile.prod``)
  images locally and loads them into kind as release N.
* An explicit ``--to-tag`` (for example ``v0.4.10``) instead pulls that
  release's published backend and frontend images, so both sides are pulled
  and no local build runs.
* Postgres and Redis images are pulled as well.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess  # nosec B404 - fixed argv lists, no shell
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from coexistence_assertions import (  # noqa: E402
    CoexistenceRehearsal,
    CommandResult,
    Evidence,
    RehearsalError,
    _generate_fernet_key,
    _redact,
    _write_final_evidence,
    build_worker_signal_script,
    render_matrix,
)

CHART_DIR = REPO_ROOT / "deploy/helm/farna-control"
BACKEND_REPO = "ghcr.io/farnalabs/farna-control/backend"
FRONTEND_REPO = "ghcr.io/farnalabs/farna-control/frontend"
HEAD_BACKEND_REPO = "farna-coexistence/backend"
HEAD_FRONTEND_REPO = "farna-coexistence/frontend"
POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:8-alpine"
DEPS_NAMESPACE = "farna-coexistence-deps"
FROM_NAMESPACE = "farna-coexistence-from"
TO_NAMESPACE = "farna-coexistence-to"
FROM_RELEASE = "coexist-from"
TO_RELEASE = "coexist-to"
BACKEND_SERVICE_SUFFIX = "-farna-control-backend"
MIGRATION_JOB_SUFFIX = "-farna-control-migrate"
_POSTGRES_DB = "farna_control"
_POSTGRES_USER = "farna_control"
_PLATFORM_LINUX_AMD64 = "linux/amd64"
_COEXIST_DB_PREFIX = "coexist-"
_COEXIST_ADMIN_PREFIX = "Rehearsal-"

_STABLE_TAG_RE = re.compile(r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$")
_TAG_RE = re.compile(r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)(?:-rc(?P<rc>0|[1-9]\d*))?$")
_IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CLUSTER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HEAD = "head"
_FROM_TAG_OPTION = "--from-tag"
_TO_TAG_OPTION = "--to-tag"


class KindError(RehearsalError):
    """A mandatory kind setup or teardown operation failed."""


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _git_tags() -> set[str]:
    proc = subprocess.run(
        ["git", "tag", "--list"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise KindError(f"git tag --list failed: {(proc.stderr or proc.stdout).strip()}")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _stable_version(tag: str) -> tuple[int, int, int] | None:
    match = _STABLE_TAG_RE.fullmatch(tag)
    if match is None:
        return None
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def _tag_base(tag: str) -> tuple[int, int, int]:
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise KindError(f"not a published release tag (vX.Y.Z or vX.Y.Z-rcN): {tag!r}")
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def _head_sha() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise KindError(f"could not resolve HEAD short sha: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def _require_image_tag(flag: str, value: str) -> None:
    if not _IMAGE_TAG_RE.fullmatch(value):
        raise KindError(f"{flag} is not a valid image tag: {value!r}")


def _default_from_tag(explicit_from: str, stable: list[str]) -> str:
    selected_from = explicit_from or (stable[-1] if stable else "")
    if not selected_from:
        raise KindError("no published stable tag exists to use as release N-1; pass --from-tag")
    _require_image_tag(_FROM_TAG_OPTION, selected_from)
    return selected_from


def _previous_stable_tag(stable: list[str], selected_to: str) -> str:
    selected_to_base = _tag_base(selected_to)
    below = [tag for tag in stable if (_stable_version(tag) or (0, 0, 0)) < selected_to_base]
    if not below:
        raise KindError(f"no published stable tag is strictly below --to-tag {selected_to!r}; pass --from-tag explicitly")
    return below[-1]


def resolve_targets(from_tag: str, to_tag: str) -> tuple[str, str, bool, str]:
    """Resolve the release pair.

    Returns ``(from_tag, to_target, to_is_head, head_sha)``.  ``to_tag`` blank
    or ``head`` means "build the current checkout as release N" (the default,
    mirroring the Compose leg), paired with the newest published stable release
    unless ``--from-tag`` names one.  An explicit ``--to-tag`` names a published
    image tag (both releases then come from GHCR); a blank ``--from-tag`` picks
    the greatest published stable tag below a release-version ``--to-tag``.
    """
    tags = _git_tags()
    stable = sorted((tag for tag in tags if _stable_version(tag) is not None), key=lambda tag: _stable_version(tag) or (0, 0, 0))
    explicit_from = from_tag.strip()
    explicit_to = to_tag.strip()
    if explicit_to in ("", _HEAD):
        selected_from = _default_from_tag(explicit_from, stable)
        return selected_from, _HEAD, True, _head_sha()
    _require_image_tag(_TO_TAG_OPTION, explicit_to)
    selected_from = explicit_from or _previous_stable_tag(stable, explicit_to)
    _require_image_tag(_FROM_TAG_OPTION, selected_from)
    if selected_from == explicit_to:
        raise KindError(f"--from-tag and --to-tag must be different releases (both are {selected_from!r})")
    return selected_from, explicit_to, False, ""


def _dependency_manifest(password: str) -> str:
    return f"""\
apiVersion: v1
kind: Service
metadata:
  name: postgres
  namespace: {DEPS_NAMESPACE}
spec:
  selector:
    app: coexist-postgres
  ports:
    - name: postgres
      port: 5432
      targetPort: 5432
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: postgres
  namespace: {DEPS_NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: coexist-postgres
  template:
    metadata:
      labels:
        app: coexist-postgres
    spec:
      containers:
        - name: postgres
          image: {POSTGRES_IMAGE}
          imagePullPolicy: IfNotPresent
          env:
            - name: POSTGRES_DB
              value: {_POSTGRES_DB}
            - name: POSTGRES_USER
              value: {_POSTGRES_USER}
            - name: POSTGRES_PASSWORD
              value: "{password}"
          ports:
            - containerPort: 5432
          readinessProbe:
            exec:
              command: ["sh", "-c", "pg_isready -U {_POSTGRES_USER} -d {_POSTGRES_DB}"]
            periodSeconds: 2
            timeoutSeconds: 3
            failureThreshold: 60
          volumeMounts:
            - name: data
              mountPath: /var/lib/postgresql/data
      volumes:
        - name: data
          emptyDir: {{}}
---
apiVersion: v1
kind: Service
metadata:
  name: redis
  namespace: {DEPS_NAMESPACE}
spec:
  selector:
    app: coexist-redis
  ports:
    - name: redis
      port: 6379
      targetPort: 6379
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: redis
  namespace: {DEPS_NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: coexist-redis
  template:
    metadata:
      labels:
        app: coexist-redis
    spec:
      containers:
        - name: redis
          image: {REDIS_IMAGE}
          imagePullPolicy: IfNotPresent
          args: ["redis-server", "--maxmemory", "256mb", "--maxmemory-policy", "volatile-lru", "--save", ""]
          ports:
            - containerPort: 6379
          readinessProbe:
            exec:
              command: ["redis-cli", "ping"]
            periodSeconds: 2
            timeoutSeconds: 3
            failureThreshold: 60
      # Throwaway queue: no persistence volume.
"""


def _values_text(
    *,
    backend_repo: str,
    backend_tag: str,
    frontend_repo: str,
    frontend_tag: str,
    password: str,
    secret_key: str,
    fernet_key: str,
    saq_password: str,
    admin_password: str,
    evidence_key_pem: str,
    replicas: int,
) -> str:
    evidence_key_block = "\n".join(f"      {line}" for line in evidence_key_pem.rstrip("\n").splitlines())
    return f"""\
# Generated per-rehearsal values (ephemeral credentials; never committed).
namespace:
  create: false
postgres:
  host: postgres.{DEPS_NAMESPACE}.svc.cluster.local
  port: 5432
  database: {_POSTGRES_DB}
  username: farna_control_app
  adminUsername: {_POSTGRES_USER}
  systemUsername: farna_control_system
  password: "{password}"
redis:
  embedded: false
  host: redis.{DEPS_NAMESPACE}.svc.cluster.local
  port: 6379
  db: 0
backend:
  replicaCount: {replicas}
  image:
    repository: {backend_repo}
    tag: "{backend_tag}"
    pullPolicy: IfNotPresent
  admin:
    users: "admin@farna.dev:{admin_password}"
  env:
    SECRET_KEY: "{secret_key}"
    FERNET_KEY: "{fernet_key}"
    SAQ_AUTH_USERNAME: "coexist-admin"
    SAQ_AUTH_PASSWORD: "{saq_password}"
    FARNA_CONTROL_EVIDENCE_SIGNING_KEY: |
{evidence_key_block}
saqRunner:
  replicaCount: {replicas}
  image:
    repository: {backend_repo}
    tag: "{backend_tag}"
    pullPolicy: IfNotPresent
  # Keep the real SAQ worker command unchanged but run it as a child of a
  # tiny shell wrapper, so the worker is not PID 1 in the container's PID
  # namespace. Linux ignores SIGSTOP sent from inside a PID namespace to its
  # PID 1; the shared B-queue-shared assertion freezes the FROM runs worker
  # with SIGSTOP to attribute the shared-queue drain to TO. The process is
  # still the product's own `python -m saq farna.core.saq_worker.runs_settings`.
  command: ["/bin/sh", "-c", "python -m saq farna.core.saq_worker.runs_settings & wait"]
saqSystem:
  replicaCount: {replicas}
  image:
    repository: {backend_repo}
    tag: "{backend_tag}"
    pullPolicy: IfNotPresent
frontend:
  replicaCount: {replicas}
  image:
    repository: {frontend_repo}
    tag: "{frontend_tag}"
    pullPolicy: IfNotPresent
migration:
  enabled: true
  # Keep the completed Job so this rehearsal can verify its success timestamp
  # and ordering before the release's workloads. The production default deletes
  # the Job on both success and failure (asserted by the chart lifecycle test).
  hookDeletePolicy: "before-hook-creation"
  image:
    repository: {backend_repo}
    tag: "{backend_tag}"
    pullPolicy: IfNotPresent
# Released images up to v0.4.10 predate read-only Secret support in
# farna.launcher.evidence_key (their boot entrypoint chmods the mounted key to
# 0600, which a read-only Secret volume refuses). Use the chart's documented
# mint:false path and supply the same Ed25519 key inline to both releases.
evidenceSigningKey:
  mint: false
"""


class KindRehearsal(CoexistenceRehearsal):
    """Coexistence assertions driven through kubectl/port-forward on kind."""

    def __init__(
        self,
        *,
        cluster: str,
        from_namespace: str,
        to_namespace: str,
        from_release: str,
        to_release: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.cluster = cluster
        self.context = f"kind-{cluster}"
        self.from_namespace = from_namespace
        self.to_namespace = to_namespace
        self.from_release = from_release
        self.to_release = to_release
        self.chart_dir = CHART_DIR
        self.command_cwd = REPO_ROOT
        self.phases: list[dict[str, Any]] = []
        self.postgres_pod = ""
        self._port_forwards: list[subprocess.Popen[str]] = []

    # -- timing ------------------------------------------------------------

    @contextlib.contextmanager
    def phase(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic() - started
            self.phases.append({"phase": name, "elapsed_seconds": round(elapsed, 3)})
            print(f"phase: {name} ({elapsed:.1f}s)", flush=True)

    # -- command wrappers --------------------------------------------------

    def kube(self, name: str, *args: str, expected: str = "success", timeout: int | None = None) -> CommandResult:
        return self.command(name, ["kubectl", "--context", self.context, *args], expected=expected, timeout=timeout)

    def helm(self, name: str, *args: str, timeout: int | None = None) -> CommandResult:
        return self.command(name, ["helm", "--kube-context", self.context, *args], timeout=timeout)

    def _pod_name(self, name: str, *, selector: str, namespace: str) -> str:
        result = self.kube(name, "-n", namespace, "get", "pods", "-l", selector, "-o", "jsonpath={.items[0].metadata.name}", timeout=60)
        pod = result.stdout.strip()
        if not pod:
            raise KindError(f"no pod matched selector {selector!r} in namespace {namespace}")
        return pod

    def _release_namespace(self, release: str) -> str:
        return self.to_namespace if release == "to" else self.from_namespace

    # -- transport primitives ---------------------------------------------

    def psql(self, name: str, statement: str, *, expected: str = "success") -> CommandResult:
        if not self.postgres_pod:
            raise KindError("postgres pod has not been resolved yet")
        return self.kube(
            name,
            "-n",
            DEPS_NAMESPACE,
            "exec",
            self.postgres_pod,
            "--",
            "psql",
            "-U",
            _POSTGRES_USER,
            "-d",
            _POSTGRES_DB,
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
            "-c",
            statement,
            expected=expected,
        )

    def snapshot_database(self) -> None:
        if not self.postgres_pod:
            raise KindError("postgres pod has not been resolved yet")
        result = self.kube(
            "pg-dump-pre-migration",
            "-n",
            DEPS_NAMESPACE,
            "exec",
            self.postgres_pod,
            "--",
            "pg_dump",
            "-U",
            _POSTGRES_USER,
            "-d",
            _POSTGRES_DB,
            timeout=max(self.timeout, 300),
        )
        destination = self.evidence.directory / "pre-migration.dump"
        destination.write_text(_redact(result.stdout, self.evidence.secrets), encoding="utf-8")
        if not result.stdout.strip():
            raise KindError("pre-migration pg_dump produced no output")

    def worker_log_text(self, release: str) -> str:
        namespace = self._release_namespace(release)
        release_name = self.to_release if release == "to" else self.from_release
        result = self.kube(
            f"{release}-runs-worker-log",
            "-n",
            namespace,
            "logs",
            "-l",
            f"app.kubernetes.io/instance={release_name},app.kubernetes.io/component=saq-runner",
            "--tail=-1",
            "--prefix",
            expected="captured",
            timeout=120,
        )
        return result.text

    def _signal_from_runs_worker(self, signal_name: str) -> dict[str, Any]:
        pod = self._pod_name(
            "from-runs-worker-pod",
            selector=f"app.kubernetes.io/instance={self.from_release},app.kubernetes.io/component=saq-runner",
            namespace=self.from_namespace,
        )
        result = self.kube(
            f"from-runs-worker-{signal_name.lower()}",
            "-n",
            self.from_namespace,
            "exec",
            pod,
            "--",
            "python",
            "-c",
            build_worker_signal_script(signal_name),
            timeout=60,
        )
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "{}"
        try:
            return json.loads(line)
        except json.JSONDecodeError as exc:
            raise KindError(f"could not parse worker signal result: {line!r}") from exc

    def alembic_heads_in_image(self, name: str, release: str) -> str:
        namespace = self._release_namespace(release)
        release_name = self.to_release if release == "to" else self.from_release
        pod = self._pod_name(name + "-pod", selector=f"app.kubernetes.io/instance={release_name},app.kubernetes.io/component=backend", namespace=namespace)
        result = self.kube(name, "-n", namespace, "exec", pod, "--", "alembic", "heads", timeout=120)
        heads = {line[: -len("(head)")].strip() for line in result.stdout.splitlines() if line.strip().endswith("(head)")}
        if len(heads) != 1:
            raise KindError(f"{name}: the {release} image reports {len(heads)} Alembic head(s) {sorted(heads)!r}; expected exactly one")
        return next(iter(heads))

    # -- port-forward ------------------------------------------------------

    def start_port_forward(self, name: str, namespace: str, service: str, port: int) -> None:
        argv = ["kubectl", "--context", self.context, "-n", namespace, "port-forward", f"service/{service}", f"{port}:8000"]
        process = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv list
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._port_forwards.append(process)
        self.evidence.record(CommandResult(name, tuple(argv), 0, "", ""), outcome="started")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stderr = process.stderr.read() if process.stderr else ""
                raise KindError(f"port-forward for {service} exited early: {stderr.strip()}")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
            time.sleep(0.2)
        raise KindError(f"port-forward for {service} did not start listening on 127.0.0.1:{port} within 60s")

    def stop_port_forwards(self) -> None:
        for process in self._port_forwards:
            if process.poll() is None:
                process.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=10)
                if process.poll() is None:
                    process.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=5)
        self._port_forwards.clear()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Image sourcing:\n"
            "  --from-tag always pulls the previous release's published backend and\n"
            "  frontend images from GHCR.\n"
            "  --to-tag head (default) builds the current checkout's backend and\n"
            "  frontend images locally and loads them into kind.\n"
            "  An explicit --to-tag pulls that release's published images instead;\n"
            "  both sides are then pulled and no local build runs."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(_FROM_TAG_OPTION, default=os.environ.get("FROM_TAG", ""), help="previous published release tag to pull (blank = newest stable tag, or the stable tag below --to-tag)")
    parser.add_argument(_TO_TAG_OPTION, default=os.environ.get("TO_TAG", _HEAD), help="next release image tag, or 'head' (default) to build the current checkout; an explicit tag pulls that release's published images")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=180, help="per-command timeout in seconds (readiness uses a 420s floor)")
    parser.add_argument("--cluster-name", default="", help="kind cluster name (blank = unique generated name)")
    parser.add_argument("--keep", action="store_true", help="leave the kind cluster in place for debugging")
    return parser.parse_args(argv)


def _teardown_cluster(cluster: str) -> None:
    proc = subprocess.run(  # noqa: S603
        ["kind", "delete", "cluster", "--name", cluster],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
        check=False,
    )
    if proc.returncode != 0:
        raise KindError(f"kind delete cluster --name {cluster} failed with exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
    clusters = subprocess.run(
        ["kind", "get", "clusters"],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if clusters.returncode == 0 and cluster in {line.strip() for line in clusters.stdout.splitlines()}:
        raise KindError(f"kind get clusters still lists {cluster!r} after deletion")


@dataclass(frozen=True)
class _ReleaseTargets:
    from_tag: str
    to_target: str
    to_is_head: bool
    to_label: str
    to_backend_repo: str
    to_backend_tag: str
    to_frontend_repo: str
    to_frontend_tag: str


@dataclass(frozen=True)
class _RehearsalCredentials:
    admin_email: str
    admin_password: str
    saq_password: str
    secret_key: str
    fernet_key: str
    password: str
    evidence: Evidence


@dataclass(frozen=True)
class _RehearsalFiles:
    env_dir: Path
    values_dir: Path
    env_file: Path
    from_values: Path
    to_values: Path
    deps_manifest: Path


def _resolve_release_targets(from_tag: str, to_tag: str) -> _ReleaseTargets:
    from_tag, to_target, to_is_head, head_sha = resolve_targets(from_tag.strip(), to_tag.strip())
    if to_is_head:
        to_label = f"head-{head_sha}"
        return _ReleaseTargets(
            from_tag=from_tag,
            to_target=to_target,
            to_is_head=True,
            to_label=to_label,
            to_backend_repo=HEAD_BACKEND_REPO,
            to_backend_tag=to_label,
            to_frontend_repo=HEAD_FRONTEND_REPO,
            to_frontend_tag=to_label,
        )
    return _ReleaseTargets(
        from_tag=from_tag,
        to_target=to_target,
        to_is_head=False,
        to_label=to_target,
        to_backend_repo=BACKEND_REPO,
        to_backend_tag=to_target,
        to_frontend_repo=FRONTEND_REPO,
        to_frontend_tag=to_target,
    )


def _resolve_cluster_name(raw_name: str) -> str:
    cluster = raw_name.strip() or f"farna-coexist-{uuid.uuid4().hex[:10]}"
    if not _CLUSTER_NAME_RE.fullmatch(cluster):
        raise KindError(f"--cluster-name must be a valid kind cluster name (lowercase letters, digits, hyphens): {cluster!r}")
    return cluster


def _prefixed_uuid(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex}"


def _build_rehearsal_credentials(evidence_dir: Path) -> _RehearsalCredentials:
    password = _prefixed_uuid(_COEXIST_DB_PREFIX)
    secret_key = uuid.uuid4().hex + uuid.uuid4().hex
    fernet_key = _generate_fernet_key()
    saq_password = uuid.uuid4().hex
    admin_email = "admin@farna.dev"
    admin_password = _prefixed_uuid(_COEXIST_ADMIN_PREFIX)
    secrets = {password, secret_key, fernet_key, saq_password, admin_password}
    return _RehearsalCredentials(
        admin_email=admin_email,
        admin_password=admin_password,
        saq_password=saq_password,
        secret_key=secret_key,
        fernet_key=fernet_key,
        password=password,
        evidence=Evidence(evidence_dir, secrets=secrets),
    )


def _write_evidence_signing_key(values_dir: Path) -> str:
    evidence_key_path = values_dir / "evidence-signing-key.pem"
    keygen = subprocess.run(  # noqa: S603
        ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(evidence_key_path)],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if keygen.returncode != 0:
        raise KindError(f"openssl genpkey failed: {(keygen.stderr or keygen.stdout).strip()}")
    return evidence_key_path.read_text(encoding="utf-8")


def _prepare_rehearsal_files(targets: _ReleaseTargets, credentials: _RehearsalCredentials) -> _RehearsalFiles:
    env_dir = Path(tempfile.mkdtemp(prefix="kind-coexist-env-"))
    values_dir = Path(tempfile.mkdtemp(prefix="kind-coexist-values-"))
    evidence_key_pem = _write_evidence_signing_key(values_dir)
    credentials.evidence.add_secret(evidence_key_pem)
    env_file = env_dir / "rehearsal.env"
    env_file.write_text(f"FARNA_CONTROL_USERS={credentials.admin_email}:{credentials.admin_password}\n", encoding="utf-8")
    from_values = values_dir / "from.yaml"
    to_values = values_dir / "to.yaml"
    from_values.write_text(
        _values_text(
            backend_repo=BACKEND_REPO,
            backend_tag=targets.from_tag,
            frontend_repo=FRONTEND_REPO,
            frontend_tag=targets.from_tag,
            password=credentials.password,
            secret_key=credentials.secret_key,
            fernet_key=credentials.fernet_key,
            saq_password=credentials.saq_password,
            admin_password=credentials.admin_password,
            evidence_key_pem=evidence_key_pem,
            replicas=1,
        ),
        encoding="utf-8",
    )
    to_values.write_text(
        _values_text(
            backend_repo=targets.to_backend_repo,
            backend_tag=targets.to_backend_tag,
            frontend_repo=targets.to_frontend_repo,
            frontend_tag=targets.to_frontend_tag,
            password=credentials.password,
            secret_key=credentials.secret_key,
            fernet_key=credentials.fernet_key,
            saq_password=credentials.saq_password,
            admin_password=credentials.admin_password,
            evidence_key_pem=evidence_key_pem,
            replicas=1,
        ),
        encoding="utf-8",
    )
    deps_manifest = values_dir / "deps.yaml"
    deps_manifest.write_text(_dependency_manifest(credentials.password), encoding="utf-8")
    return _RehearsalFiles(
        env_dir=env_dir,
        values_dir=values_dir,
        env_file=env_file,
        from_values=from_values,
        to_values=to_values,
        deps_manifest=deps_manifest,
    )


def _choose_ports() -> tuple[int, int]:
    from_port = _free_loopback_port()
    to_port = _free_loopback_port()
    while to_port == from_port:
        to_port = _free_loopback_port()
    return from_port, to_port


def _build_head_images(rehearsal: KindRehearsal, targets: _ReleaseTargets) -> None:
    with rehearsal.phase("build-head-images"):
        rehearsal.command(
            "docker-build-backend-head",
            [
                "docker",
                "build",
                "--platform",
                _PLATFORM_LINUX_AMD64,
                "--provenance=false",
                "--sbom=false",
                "-f",
                str(REPO_ROOT / "backend/Dockerfile"),
                "-t",
                f"{targets.to_backend_repo}:{targets.to_backend_tag}",
                str(REPO_ROOT / "backend"),
            ],
            timeout=1800,
        )
        rehearsal.command(
            "docker-build-frontend-head",
            [
                "docker",
                "build",
                "--platform",
                _PLATFORM_LINUX_AMD64,
                "--provenance=false",
                "--sbom=false",
                "-f",
                str(REPO_ROOT / "frontend/Dockerfile.prod"),
                "-t",
                f"{targets.to_frontend_repo}:{targets.to_frontend_tag}",
                str(REPO_ROOT / "frontend"),
            ],
            timeout=1800,
        )


def _load_images(
    rehearsal: KindRehearsal,
    cluster: str,
    *,
    targets: _ReleaseTargets,
    published_images: list[str],
    dependency_images: list[str],
    values_dir: Path,
) -> None:
    with rehearsal.phase("image-load"):
        app_images = list(published_images)
        if targets.to_is_head:
            app_images.extend([f"{targets.to_backend_repo}:{targets.to_backend_tag}", f"{targets.to_frontend_repo}:{targets.to_frontend_tag}"])
        # The published per-release images are linux/amd64-only and the
        # built HEAD images are single-platform; load each one by name.
        # Postgres and Redis are multi-arch Docker Hub manifest lists and
        # `kind load docker-image` rejects them (ctr import --all-platforms
        # asks for digests Docker did not export), so save only linux/amd64
        # to an archive and load that instead.
        for image in app_images:
            safe_name = re.sub(r"[^a-z0-9]+", "-", image.lower()).strip("-")
            rehearsal.command(f"kind-load-{safe_name}", ["kind", "load", "docker-image", image, "--name", cluster], timeout=900)
        deps_archive = values_dir / "deps-images-linux-amd64.tar"
        rehearsal.command(
            "docker-save-deps-amd64",
            ["docker", "image", "save", "--platform", _PLATFORM_LINUX_AMD64, "-o", str(deps_archive), *dependency_images],
            timeout=600,
        )
        rehearsal.command("kind-load-deps-archive", ["kind", "load", "image-archive", str(deps_archive), "--name", cluster], timeout=900)


def _phase_cluster_and_images(
    rehearsal: KindRehearsal,
    cluster: str,
    *,
    targets: _ReleaseTargets,
    values_dir: Path,
) -> None:
    with rehearsal.phase("cluster-create"):
        rehearsal.command("kind-create-cluster", ["kind", "create", "cluster", "--name", cluster, "--wait", "180s"], timeout=300)
        for namespace in (DEPS_NAMESPACE, FROM_NAMESPACE, TO_NAMESPACE):
            rehearsal.kube(f"create-namespace-{namespace}", "create", "namespace", namespace, timeout=60)

    dependency_images = [POSTGRES_IMAGE, REDIS_IMAGE]
    published_images = [f"{BACKEND_REPO}:{targets.from_tag}", f"{FRONTEND_REPO}:{targets.from_tag}"]
    if not targets.to_is_head:
        published_images.extend([f"{BACKEND_REPO}:{targets.to_target}", f"{FRONTEND_REPO}:{targets.to_target}"])
    with rehearsal.phase("image-pull"):
        for image in [*published_images, *dependency_images]:
            print(f"pulling {image}", flush=True)
            safe_name = re.sub(r"[^a-z0-9]+", "-", image.lower()).strip("-")
            rehearsal.command(f"docker-pull-{safe_name}", ["docker", "pull", image], timeout=900)

    if targets.to_is_head:
        _build_head_images(rehearsal, targets)
    _load_images(
        rehearsal,
        cluster,
        targets=targets,
        published_images=published_images,
        dependency_images=dependency_images,
        values_dir=values_dir,
    )


def _phase_dependencies_ready(rehearsal: KindRehearsal, deps_manifest: Path) -> None:
    with rehearsal.phase("dependencies-ready"):
        rehearsal.kube("apply-dependencies", "apply", "-f", str(deps_manifest), timeout=120)
        rehearsal.kube(
            "wait-dependencies",
            "-n",
            DEPS_NAMESPACE,
            "wait",
            "--for=condition=available",
            "deployment/postgres",
            "deployment/redis",
            "--timeout=180s",
            timeout=240,
        )
        rehearsal.postgres_pod = rehearsal._pod_name("deps-postgres-pod", selector="app=coexist-postgres", namespace=DEPS_NAMESPACE)
        rehearsal.psql("deps-postgres-stage", "SELECT 1")
        redis_pod = rehearsal._pod_name("deps-redis-pod", selector="app=coexist-redis", namespace=DEPS_NAMESPACE)
        pong = rehearsal.kube("deps-redis-ping", "-n", DEPS_NAMESPACE, "exec", redis_pod, "--", "redis-cli", "ping", timeout=60)
        if pong.stdout.strip() != "PONG":
            raise KindError(f"in-cluster Redis did not answer PING: {pong.stdout.strip()!r}")


def _helm_install(
    rehearsal: KindRehearsal,
    phase_name: str,
    command_name: str,
    release: str,
    namespace: str,
    values_file: Path,
) -> None:
    with rehearsal.phase(phase_name):
        rehearsal.helm(
            command_name,
            "install",
            release,
            str(CHART_DIR),
            "--namespace",
            namespace,
            "--values",
            str(values_file),
            "--wait",
            "--timeout",
            "15m",
            timeout=1000,
        )


def _phase_seed_state(rehearsal: KindRehearsal, from_port: int) -> tuple[list[dict[str, Any]], str | None]:
    with rehearsal.phase("seed-state"):
        rehearsal._seed(from_port)
        from_token = rehearsal.login("from-api-login-events", from_port)
        from_events: list[dict[str, Any]] = []
        from_events_error: str | None = None
        try:
            from_events = rehearsal.read_run_events("from-events-before-disconnect", from_port, from_token, rehearsal._seeded["inflight_run_id"], 0)
        except RehearsalError as exc:
            from_events_error = str(exc)
            print(
                f"::warning::previous release events pre-read failed; continuing without it: {_redact(from_events_error, rehearsal.evidence.secrets)}",
                file=sys.stderr,
            )
    return from_events, from_events_error


def _phase_pre_migration_snapshot(rehearsal: KindRehearsal, evidence_dir: Path) -> tuple[str, tuple[str, ...]]:
    with rehearsal.phase("pre-migration-snapshot"):
        rehearsal.snapshot_database()
        rehearsal.write_probe_row()
        before_revisions = rehearsal.database_revisions("database-revisions-before-migration")
        from_head = rehearsal.alembic_heads_in_image("from-image-heads", "from")
        if before_revisions != (from_head,):
            raise KindError(f"database is at {before_revisions!r} before release N, expected the FROM head {from_head!r}")
        (evidence_dir / "schema-revisions.json").write_text(
            json.dumps({"from_head": from_head, "before_migration": list(before_revisions)}, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return from_head, before_revisions


def _phase_verify_migration(
    rehearsal: KindRehearsal,
    evidence_dir: Path,
    from_head: str,
    before_revisions: tuple[str, ...],
) -> None:
    with rehearsal.phase("verify-migration"):
        to_head = rehearsal.alembic_heads_in_image("to-image-heads", "to")
        after_revisions = rehearsal.database_revisions("database-revisions-after-migration")
        if after_revisions != (to_head,):
            raise KindError(f"database is at {after_revisions!r} after release N installed, expected the TO head {to_head!r}")
        migration_job = f"{TO_RELEASE}{MIGRATION_JOB_SUFFIX}"
        job_status = rehearsal.kube(
            "to-migration-job-status",
            "-n",
            TO_NAMESPACE,
            "get",
            "job",
            migration_job,
            "-o",
            "jsonpath={.status.succeeded}:{.status.completionTime}",
            timeout=60,
        ).stdout.strip()
        succeeded_value, _sep, completion_time = job_status.partition(":")
        if succeeded_value != "1" or not completion_time:
            raise KindError(f"the TO pre-install migration Job {migration_job!r} has no successful completion: {job_status!r}")
        first_backend_pod_created = rehearsal.kube(
            "to-first-backend-pod-timestamp",
            "-n",
            TO_NAMESPACE,
            "get",
            "pods",
            "-l",
            f"app.kubernetes.io/instance={TO_RELEASE},app.kubernetes.io/component=backend",
            "--sort-by=.metadata.creationTimestamp",
            "-o",
            "jsonpath={.items[0].metadata.creationTimestamp}",
            timeout=60,
        ).stdout.strip()
        try:
            job_done = datetime.fromisoformat(completion_time)
            pod_created = datetime.fromisoformat(first_backend_pod_created)
        except ValueError as exc:
            raise KindError(f"could not parse migration Job completion/backend pod timestamps: {completion_time!r}, {first_backend_pod_created!r}") from exc
        if job_done > pod_created:
            raise KindError(f"the pre-install migration Job completed AFTER the first TO backend pod was created ({completion_time} > {first_backend_pod_created})")
        (evidence_dir / "schema-revisions.json").write_text(
            json.dumps(
                {
                    "from_head": from_head,
                    "before_migration": list(before_revisions),
                    "to_head": to_head,
                    "after_migration": list(after_revisions),
                    "schema_moved": before_revisions != after_revisions,
                    "migration_job": migration_job,
                    "migration_job_completion_time": completion_time,
                    "first_to_backend_pod_creation_time": first_backend_pod_created,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )


def _phase_assertions(
    rehearsal: KindRehearsal,
    from_port: int,
    to_port: int,
    from_events: list[dict[str, Any]],
    from_events_error: str | None,
) -> None:
    with rehearsal.phase("assertions-a-to-d"):
        from_assert_token = rehearsal.login("from-api-login-assert", from_port)
        to_assert_token = rehearsal.login("to-api-login-assert", to_port)
        rehearsal.assert_from_serves(from_assert_token)
        rehearsal.assert_from_readiness()
        rehearsal.assert_handover(to_assert_token)
        rehearsal.assert_queue_shared(from_assert_token)
        rehearsal.assert_events_across_reconnect(to_assert_token, from_events, from_events_read_error=from_events_error)
        rehearsal.assert_seeded_data(from_assert_token, to_assert_token, rehearsal._api_key_value)


def _perform_rehearsal(
    rehearsal: KindRehearsal,
    *,
    targets: _ReleaseTargets,
    cluster: str,
    from_port: int,
    to_port: int,
    files: _RehearsalFiles,
    evidence_dir: Path,
) -> None:
    print(f"kind coexistence cluster: {cluster}", flush=True)
    print(f"releases: {targets.from_tag} (from) -> {targets.to_label} (to)", flush=True)
    _phase_cluster_and_images(rehearsal, cluster, targets=targets, values_dir=files.values_dir)
    _phase_dependencies_ready(rehearsal, files.deps_manifest)
    _helm_install(rehearsal, "helm-install-from", "helm-install-from", FROM_RELEASE, FROM_NAMESPACE, files.from_values)
    with rehearsal.phase("from-port-forward-ready"):
        rehearsal.start_port_forward("from-port-forward", FROM_NAMESPACE, f"{FROM_RELEASE}{BACKEND_SERVICE_SUFFIX}", from_port)
        rehearsal.wait_ready("from-ready", from_port)
    from_events, from_events_error = _phase_seed_state(rehearsal, from_port)
    from_head, before_revisions = _phase_pre_migration_snapshot(rehearsal, evidence_dir)
    _helm_install(rehearsal, "helm-install-to-migration-and-serving", "helm-install-to", TO_RELEASE, TO_NAMESPACE, files.to_values)
    _phase_verify_migration(rehearsal, evidence_dir, from_head, before_revisions)
    with rehearsal.phase("to-port-forward-ready"):
        rehearsal.start_port_forward("to-port-forward", TO_NAMESPACE, f"{TO_RELEASE}{BACKEND_SERVICE_SUFFIX}", to_port)
        rehearsal.wait_ready("to-ready", to_port)
    _phase_assertions(rehearsal, from_port, to_port, from_events, from_events_error)


def _finalize_rehearsal(
    rehearsal: KindRehearsal,
    *,
    cluster: str,
    keep: bool,
    step_error: Exception | None,
    files: _RehearsalFiles,
    evidence_dir: Path,
    from_port: int,
    to_port: int,
    started: float,
) -> tuple[Exception | None, dict[str, Any]]:
    rehearsal.stop_port_forwards()
    if keep:
        rehearsal.phases.append({"phase": "cluster-kept", "elapsed_seconds": 0.0})
        print(f"--keep set: leaving kind cluster {cluster}", flush=True)
    else:
        try:
            with rehearsal.phase("teardown-kind-cluster"):
                _teardown_cluster(cluster)
            print(f"teardown: kind cluster {cluster} deleted", flush=True)
        except Exception as exc:  # report teardown failure, do not mask the original error
            if step_error is None:
                step_error = exc
            print(f"teardown failed for kind cluster {cluster}: {exc}", file=sys.stderr)
    for path in (files.env_dir, files.values_dir):
        with contextlib.suppress(OSError):
            shutil.rmtree(path, ignore_errors=True)
    total_elapsed = time.monotonic() - started
    meta = {
        "shape": "kind",
        "from_image": rehearsal.from_image,
        "to_image": rehearsal.to_image,
        "from_version": rehearsal.from_version,
        "to_version": rehearsal.to_version,
        "from_release": FROM_RELEASE,
        "to_release": TO_RELEASE,
        "cluster": cluster,
        "namespace": f"{FROM_NAMESPACE} / {TO_NAMESPACE}",
        "chart": str(CHART_DIR),
        "from_port": from_port,
        "to_port": to_port,
        "host": f"{platform.node()} ({platform.platform()})",
        "phases": rehearsal.phases,
        "elapsed_seconds": round(total_elapsed, 3),
        "teardown": "kept" if keep else "deleted",
    }
    matrix = render_matrix(rehearsal.result, meta)
    if step_error is not None:
        matrix["step_error"] = f"{type(step_error).__name__}: {step_error}"
        matrix["passed_expectations"] = False
    report = _write_final_evidence(evidence_dir, matrix, rehearsal.evidence.secrets)
    print()
    print(report)
    if step_error is not None:
        print(
            _redact(f"kind coexistence rehearsal stopped before the matrix completed: {type(step_error).__name__}: {step_error}", rehearsal.evidence.secrets),
            file=sys.stderr,
        )
    return step_error, matrix


def _run_rehearsal(args: argparse.Namespace) -> int:
    targets = _resolve_release_targets(args.from_tag, args.to_tag)
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    cluster = _resolve_cluster_name(args.cluster_name)
    credentials = _build_rehearsal_credentials(evidence_dir)
    files = _prepare_rehearsal_files(targets, credentials)
    from_port, to_port = _choose_ports()

    started = time.monotonic()
    step_error: Exception | None = None
    matrix: dict[str, Any] = {}
    rehearsal = KindRehearsal(
        cluster=cluster,
        from_namespace=FROM_NAMESPACE,
        to_namespace=TO_NAMESPACE,
        from_release=FROM_RELEASE,
        to_release=TO_RELEASE,
        env_file=files.env_file,
        project_name=cluster,
        from_image=f"{BACKEND_REPO}:{targets.from_tag}",
        to_image=f"{targets.to_backend_repo}:{targets.to_backend_tag}",
        from_version=targets.from_tag,
        to_version=targets.to_label,
        from_port=from_port,
        to_port=to_port,
        evidence=credentials.evidence,
        timeout=args.timeout,
    )
    try:
        _perform_rehearsal(
            rehearsal,
            targets=targets,
            cluster=cluster,
            from_port=from_port,
            to_port=to_port,
            files=files,
            evidence_dir=evidence_dir,
        )
    except Exception as exc:  # matrix is always written; teardown always runs
        step_error = exc
    finally:
        step_error, matrix = _finalize_rehearsal(
            rehearsal,
            cluster=cluster,
            keep=args.keep,
            step_error=step_error,
            files=files,
            evidence_dir=evidence_dir,
            from_port=from_port,
            to_port=to_port,
            started=started,
        )
    return 0 if matrix["passed_expectations"] else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return _run_rehearsal(args)
    except (KindError, RehearsalError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"kind coexistence rehearsal could not start: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
