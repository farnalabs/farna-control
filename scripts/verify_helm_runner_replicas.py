#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import contextlib
import ipaddress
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

from helm_runner_replicas_common import APP_NAMESPACE, MACHINE_ID, HarnessError
from helm_runner_replicas_driver import (
    CRASH_EVIDENCE_PREFIX,
    EVIDENCE_PREFIX,
    FOREIGN_MACHINE_ID,
    ORPHAN_AGE_SECONDS,
    ORPHAN_EVIDENCE_PREFIX,
    TLS_CA_FILE,
    TLS_CERT_FILE,
    TLS_KEY_FILE,
    EvidenceError,
    validate_crash_evidence,
    validate_evidence,
    validate_orphan_evidence,
    validate_tls_evidence,
)
from helm_runner_replicas_host import evidence_from_stdout

POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:8-alpine"
BASH_IMAGE = "bash:5.2"
DIND_PULL_REF = "docker:28-dind@sha256:2a232a42256f70d78e3cc5d2b5d6b3276710a0de0596c145f627ecfae90282ac"
DIND_LOCAL_REF = "farna-helm-runner-proof/dind:28-dind"
SOCKET_PROXY_PULL_REF = "lscr.io/linuxserver/socket-proxy@sha256:cba12c42b1df30a6446856028f5ab726e9d8921f1ea74be509216c5e41357d42"
SOCKET_PROXY_LOCAL_REF = "farna-helm-runner-proof/socket-proxy:latest"
WORKSPACE_NETWORK = "farna-runner-proof-workspace"
RELEASE = "farna-control"
DIND_NAMESPACE = "farna-helm-runners-dind"
DOCKER_HOST_ENDPOINT = "tcp://docker-socket-proxy:2375"
DOCKER_TLS_SERVICE = "docker-tls-engine"
DOCKER_TLS_ENDPOINT = f"tcp://{DOCKER_TLS_SERVICE}:2376"
DOCKER_TLS_SECRET = "docker-tls-client"
DOCKER_TLS_SERVER_SECRET = "docker-tls-server"
DOCKER_TLS_MOUNT_PATH = "/etc/docker/certs"
DOCKER_TLS_PORT = 2376
TLS_CERT_DAYS = "2"
RSA_KEY_SIZE = "rsa:2048"
WORKER_NODES = 2
DB_NAME = "farna_proof"
DB_USER = "farna_proof"
CRASH_OBSERVE_DEADLINE_SECONDS = 720.0
_CLUSTER_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?$")
_PLATFORM = "linux/amd64"
_VALUES_REPLICA_COUNT_ONE = "  replicaCount: 1"
_VALUES_ENABLED_FALSE = "  enabled: false"
_VALUES_IMAGE = "  image:"
_VALUES_PULL_POLICY_NEVER = "    pullPolicy: Never"
_VALUES_ENV = "  env:"

# The Helm kind rehearsal exercises runner replicas/capacity over a dedicated workspace
# bridge without a cluster egress mediator, so the runner workloads explicitly opt
# out of mediated Docker egress (the fail-closed default would otherwise refuse
# the proof workspace network).
_EGRESS_MEDIATION_ENV_LINE = '    FARNA_CONTROL_EGRESS_MEDIATION: "unmediated"'
_ROLLOUT_TIMEOUT_240S = "--timeout=240s"
_LOG_TAIL_100 = "--tail=100"
_NODEPORT_SERVICE_TYPE = "  type: NodePort\n"
_OPT_NEWKEY = "-newkey"
_OPT_NODES = "-nodes"
_OPT_KEYOUT = "-keyout"
_OPT_SHA256 = "-sha256"
_OPT_ADDEXT = "-addext"
_OPT_NAME = "--name"
_OPT_PLATFORM = "--platform"
_COMPONENT_SAQ_RUNNER = "saq-runner"
_OPT_PREFIX = "--prefix"
_SVC_SOCKET_PROXY = "socket-proxy"


def _kind_listen_address(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise HarnessError(f"kind port mapping requires an explicit listen_address: {raw!r}")
    value = raw.strip().strip("[]")
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError as exc:
        raise HarnessError(f"kind port mapping listen_address must be an IP literal: {raw!r}") from exc
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast:
        raise HarnessError(f"kind port mapping listen_address must be a specific non-loopback address: {raw!r}")
    return str(parsed)


def render_kind_config(worker_nodes: int = WORKER_NODES, extra_port_mappings: list[dict[str, Any]] | None = None) -> str:
    if worker_nodes < 1:
        raise HarnessError("a kind cluster with more than one node requires at least one worker node")
    lines = [
        "kind: Cluster",
        "apiVersion: kind.x-k8s.io/v1alpha4",
        "nodes:",
        "  - role: control-plane",
    ]
    mappings = extra_port_mappings or []
    if mappings:
        lines.append("    extraPortMappings:")
    for mapping in mappings:
        container_port = int(mapping["container_port"])
        host_port = int(mapping["host_port"])
        if not 1 <= container_port <= 65535 or not 1 <= host_port <= 65535:
            raise HarnessError(f"kind port mapping out of range: {mapping!r}")
        listen_address = _kind_listen_address(mapping.get("listen_address"))
        lines.extend(
            [
                f"      - containerPort: {container_port}",
                f"        hostPort: {host_port}",
                f"        listenAddress: {json.dumps(listen_address)}",
                "        protocol: TCP",
            ]
        )
    lines.extend("  - role: worker" for _ in range(worker_nodes))
    return "\n".join(lines) + "\n"


def render_dind_manifest(
    namespace: str,
    *,
    app_namespace: str,
    image: str = DIND_LOCAL_REF,
    proxy_image: str = SOCKET_PROXY_LOCAL_REF,
    engine_name: str = "docker-engine",
    service_name: str = "docker-socket-proxy",
    node_port: int | None = None,
) -> str:
    if node_port is not None and not 30000 <= node_port <= 32767:
        raise HarnessError(f"dind proxy node port out of range: {node_port!r}")
    proxy_type = _NODEPORT_SERVICE_TYPE if node_port is not None else ""
    proxy_node_port = f"      nodePort: {node_port}\n" if node_port is not None else ""
    return f"""\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {engine_name}
  namespace: {namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: {engine_name}
  template:
    metadata:
      labels:
        app: {engine_name}
    spec:
      automountServiceAccountToken: false
      containers:
        - name: dind
          image: {image}
          imagePullPolicy: Never
          securityContext:
            privileged: true
          command: ["dockerd"]
          args:
            - --host=unix:///shared/docker.sock
          env:
            - name: DOCKER_HOST
              value: unix:///shared/docker.sock
          volumeMounts:
            - name: docker-socket
              mountPath: /shared
          readinessProbe:
            exec:
              command: ["docker", "info"]
            periodSeconds: 2
            timeoutSeconds: 5
            failureThreshold: 90
        - name: socket-proxy
          image: {proxy_image}
          imagePullPolicy: Never
          env:
            - name: SOCKET_PATH
              value: /shared/docker.sock
            - name: CONTAINERS
              value: "1"
            - name: EXEC
              value: "1"
            - name: IMAGES
              value: "1"
            - name: PING
              value: "1"
            - name: VERSION
              value: "1"
            - name: INFO
              value: "1"
            - name: POST
              value: "1"
            - name: EVENTS
              value: "1"
            - name: ALLOW_ARCHIVE
              value: "0"
            - name: ALLOW_CHANGES
              value: "0"
            - name: ALLOW_EXPORT
              value: "0"
            - name: ALLOW_LOGS
              value: "0"
            - name: ALLOW_TOP
              value: "0"
            - name: LOG_LEVEL
              value: "info"
          ports:
            - name: docker-proxy
              containerPort: 2375
          volumeMounts:
            - name: docker-socket
              mountPath: /shared
              readOnly: true
          readinessProbe:
            tcpSocket:
              port: 2375
            periodSeconds: 2
            timeoutSeconds: 3
            failureThreshold: 90
      volumes:
        - name: docker-socket
          emptyDir: {{}}
---
apiVersion: v1
kind: Service
metadata:
  name: {service_name}
  namespace: {namespace}
spec:
{proxy_type}  selector:
    app: {engine_name}
  ports:
    - name: docker-proxy
      port: 2375
      targetPort: 2375
{proxy_node_port}---
apiVersion: v1
kind: Service
metadata:
  name: {service_name}
  namespace: {app_namespace}
spec:
  type: ExternalName
  externalName: {service_name}.{namespace}.svc.cluster.local
"""


def render_dind_tls_manifest(
    namespace: str,
    *,
    app_namespace: str,
    image: str = DIND_LOCAL_REF,
    server_secret: str = DOCKER_TLS_SERVER_SECRET,
    service_name: str = DOCKER_TLS_SERVICE,
) -> str:
    return f"""\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: docker-engine-tls
  namespace: {namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: docker-engine-tls
  template:
    metadata:
      labels:
        app: docker-engine-tls
    spec:
      automountServiceAccountToken: false
      containers:
        - name: dind
          image: {image}
          imagePullPolicy: Never
          securityContext:
            privileged: true
          command: ["dockerd"]
          args:
            - --host=unix:///shared/docker.sock
            - --host=tcp://0.0.0.0:{DOCKER_TLS_PORT}
            - --tlsverify
            - --tlscacert=/certs/ca.pem
            - --tlscert=/certs/server-cert.pem
            - --tlskey=/certs/server-key.pem
          env:
            - name: DOCKER_HOST
              value: unix:///shared/docker.sock
          ports:
            - name: docker-tls
              containerPort: {DOCKER_TLS_PORT}
          volumeMounts:
            - name: docker-socket
              mountPath: /shared
            - name: docker-tls-server
              mountPath: /certs
              readOnly: true
          readinessProbe:
            exec:
              command: ["docker", "info"]
            periodSeconds: 2
            timeoutSeconds: 5
            failureThreshold: 90
      volumes:
        - name: docker-socket
          emptyDir: {{}}
        - name: docker-tls-server
          secret:
            secretName: {server_secret}
            defaultMode: 0400
---
apiVersion: v1
kind: Service
metadata:
  name: {service_name}
  namespace: {namespace}
spec:
  selector:
    app: docker-engine-tls
  ports:
    - name: docker-tls
      port: {DOCKER_TLS_PORT}
      targetPort: {DOCKER_TLS_PORT}
---
apiVersion: v1
kind: Service
metadata:
  name: {service_name}
  namespace: {app_namespace}
spec:
  type: ExternalName
  externalName: {service_name}.{namespace}.svc.cluster.local
"""


def render_tls_extensions(hostname: str, namespace: str, *, usage: str) -> str:
    if usage not in ("server", "client"):
        raise HarnessError(f"unsupported TLS certificate usage: {usage!r}")
    lines = ["basicConstraints = CA:FALSE", "keyUsage = digitalSignature, keyEncipherment"]
    if usage == "server":
        names = sorted({hostname, f"{hostname}.{namespace}", f"{hostname}.{namespace}.svc", f"{hostname}.{namespace}.svc.cluster.local"})
        san = ",".join([*(f"DNS:{name}" for name in names), "IP:127.0.0.1"])
        lines.extend(["extendedKeyUsage = serverAuth", f"subjectAltName = {san}"])
    else:
        lines.append("extendedKeyUsage = clientAuth")
    return "\n".join(lines) + "\n"


def tls_cert_commands(cert_dir: Path) -> list[list[str]]:
    ca_key = cert_dir / "ca-key.pem"
    ca_cert = cert_dir / TLS_CA_FILE
    server_key = cert_dir / "server-key.pem"
    server_csr = cert_dir / "server.csr"
    server_cert = cert_dir / "server-cert.pem"
    server_ext = cert_dir / "server.ext"
    client_key = cert_dir / "client-key.pem"
    client_csr = cert_dir / "client.csr"
    client_cert = cert_dir / "client-cert.pem"
    client_ext = cert_dir / "client.ext"
    return [
        [
            "openssl",
            "req",
            "-x509",
            _OPT_NEWKEY,
            RSA_KEY_SIZE,
            _OPT_NODES,
            _OPT_KEYOUT,
            str(ca_key),
            "-out",
            str(ca_cert),
            "-days",
            TLS_CERT_DAYS,
            _OPT_SHA256,
            "-subj",
            "/CN=farna-helm-runner-proof-ca",
            _OPT_ADDEXT,
            "basicConstraints=critical,CA:TRUE",
            _OPT_ADDEXT,
            "keyUsage=critical,keyCertSign,cRLSign",
            _OPT_ADDEXT,
            "subjectKeyIdentifier=hash",
        ],
        [
            "openssl",
            "req",
            "-new",
            _OPT_NEWKEY,
            RSA_KEY_SIZE,
            _OPT_NODES,
            _OPT_KEYOUT,
            str(server_key),
            "-out",
            str(server_csr),
            "-subj",
            f"/CN={DOCKER_TLS_SERVICE}",
        ],
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(server_csr),
            "-CA",
            str(ca_cert),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(server_cert),
            "-days",
            TLS_CERT_DAYS,
            _OPT_SHA256,
            "-extfile",
            str(server_ext),
        ],
        [
            "openssl",
            "req",
            "-new",
            _OPT_NEWKEY,
            RSA_KEY_SIZE,
            _OPT_NODES,
            _OPT_KEYOUT,
            str(client_key),
            "-out",
            str(client_csr),
            "-subj",
            "/CN=farna-helm-runner-proof-client",
        ],
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(client_csr),
            "-CA",
            str(ca_cert),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(client_cert),
            "-days",
            TLS_CERT_DAYS,
            _OPT_SHA256,
            "-extfile",
            str(client_ext),
        ],
    ]


def generate_docker_tls_certs(cert_dir: Path) -> dict[str, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    (cert_dir / "server.ext").write_text(render_tls_extensions(DOCKER_TLS_SERVICE, DIND_NAMESPACE, usage="server"), encoding="utf-8")
    (cert_dir / "client.ext").write_text(render_tls_extensions(DOCKER_TLS_SERVICE, DIND_NAMESPACE, usage="client"), encoding="utf-8")
    for argv in tls_cert_commands(cert_dir):
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HarnessError(f"openssl certificate generation could not run: {exc}") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace")[-2000:]
            raise HarnessError(f"openssl certificate generation failed with exit {proc.returncode}: {stderr}")
    return {
        "ca": cert_dir / TLS_CA_FILE,
        "server_cert": cert_dir / "server-cert.pem",
        "server_key": cert_dir / "server-key.pem",
        "client_cert": cert_dir / "client-cert.pem",
        "client_key": cert_dir / "client-key.pem",
    }


def _tls_env_values(component: str, container: dict[str, Any]) -> dict[str, str]:
    env_entries = container.get("env") or []
    env = {str(entry.get("name")): str(entry.get("value", "")) for entry in env_entries}
    if env.get("DOCKER_TLS_VERIFY") != "1":
        raise HarnessError(f"{component} pod is missing DOCKER_TLS_VERIFY=1: {env.get('DOCKER_TLS_VERIFY')!r}")
    if env.get("DOCKER_CERT_PATH") != DOCKER_TLS_MOUNT_PATH:
        raise HarnessError(f"{component} pod DOCKER_CERT_PATH was {env.get('DOCKER_CERT_PATH')!r}, expected {DOCKER_TLS_MOUNT_PATH!r}")
    insecure = env.get("FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT", "").strip()
    if insecure and insecure not in ("0", "false", "False"):
        raise HarnessError(f"{component} pod set FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT={insecure!r}")
    return env


def _tls_mount(component: str, container: dict[str, Any]) -> dict[str, Any]:
    mounts = {str(mount.get("name")): mount for mount in (container.get("volumeMounts") or [])}
    tls_mount = mounts.get("docker-tls")
    if tls_mount is None:
        raise HarnessError(f"{component} pod has no docker-tls volumeMount")
    if tls_mount.get("mountPath") != DOCKER_TLS_MOUNT_PATH or tls_mount.get("readOnly") is not True:
        raise HarnessError(f"{component} pod docker-tls mount contract is wrong: {tls_mount!r}")
    return tls_mount


def _tls_secret(component: str, spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    volumes = {str(volume.get("name")): volume for volume in (spec.get("volumes") or [])}
    tls_volume = volumes.get("docker-tls")
    if tls_volume is None or not isinstance(tls_volume.get("secret"), dict):
        raise HarnessError(f"{component} pod has no docker-tls secret volume")
    secret = tls_volume["secret"]
    if secret.get("secretName") != DOCKER_TLS_SECRET:
        raise HarnessError(f"{component} pod docker-tls secret was {secret.get('secretName')!r}, expected {DOCKER_TLS_SECRET!r}")
    items = {str(item.get("key")): str(item.get("path")) for item in (secret.get("items") or [])}
    expected_items = {TLS_CA_FILE: TLS_CA_FILE, TLS_CERT_FILE: TLS_CERT_FILE, TLS_KEY_FILE: TLS_KEY_FILE}
    if items != expected_items:
        raise HarnessError(f"{component} pod docker-tls secret items were {items!r}, expected {expected_items!r}")
    return secret, items


def validate_tls_pod_spec(component: str, pod: dict[str, Any]) -> dict[str, Any]:
    spec = pod.get("spec") or {}
    containers = spec.get("containers") or []
    if not containers:
        raise HarnessError(f"{component} pod has no containers")
    container = next((item for item in containers if (item.get("name") == component)), containers[0])
    env = _tls_env_values(component, container)
    tls_mount = _tls_mount(component, container)
    secret, items = _tls_secret(component, spec)
    metadata = pod.get("metadata") or {}
    return {
        "component": component,
        "pod": str(metadata.get("name") or ""),
        "node": str(spec.get("nodeName") or ""),
        "docker_tls_verify": env["DOCKER_TLS_VERIFY"],
        "docker_cert_path": env["DOCKER_CERT_PATH"],
        "mount_path": str(tls_mount["mountPath"]),
        "secret_name": str(secret["secretName"]),
        "secret_items": items,
        "read_only": True,
    }


def render_dependencies_manifest(namespace: str, *, db_password: str, node_ports: dict[str, int] | None = None) -> str:
    ports = node_ports or {}
    postgres_node_port = ports.get("postgres")
    redis_node_port = ports.get("redis")
    for service_name, value in (("postgres", postgres_node_port), ("redis", redis_node_port)):
        if value is not None and not 30000 <= value <= 32767:
            raise HarnessError(f"{service_name} node port out of range: {value!r}")
    postgres_type = _NODEPORT_SERVICE_TYPE if postgres_node_port is not None else ""
    postgres_node = f"      nodePort: {postgres_node_port}\n" if postgres_node_port is not None else ""
    redis_type = _NODEPORT_SERVICE_TYPE if redis_node_port is not None else ""
    redis_node = f"      nodePort: {redis_node_port}\n" if redis_node_port is not None else ""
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
{postgres_type}  selector:
    app: postgres
  ports:
    - name: postgres
      port: 5432
      targetPort: 5432
{postgres_node}---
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
{redis_type}  selector:
    app: redis
  ports:
    - name: redis
      port: 6379
      targetPort: 6379
{redis_node}"""


def _common_env_block(docker_host: str, machine_id: str = MACHINE_ID) -> list[str]:
    return [
        f"    FARNA_CONTROL_DOCKER_HOST: {json.dumps(docker_host)}",
        f"    FARNA_CONTROL_RUNNER_MACHINE_ID: {json.dumps(machine_id)}",
        '    RUNNER_CAPACITY_GATE_ENABLED: "true"',
        '    RUNNER_RECONCILER_DESTROY_ENABLED: "true"',
        '    SAQ_RUN_RETRIES: "20"',
        '    SAQ_REENQUEUE_WINDOW: "2"',
        '    SAQ_RUN_TIMEOUT: "600"',
        '    SAQ_RUNS_QUEUE: "runs"',
    ]


@dataclass(frozen=True)
class ChartImages:
    backend_repository: str
    backend_tag: str
    frontend_repository: str
    frontend_tag: str


@dataclass(frozen=True)
class ChartSecrets:
    db_password: str
    secret_key: str
    fernet_key: str
    saq_password: str


@dataclass(frozen=True)
class RunnerChartOptions:
    replica_count: int = 2
    machine_id: str = MACHINE_ID
    docker_host_override: str | None = None
    saq_runner_only: bool = False
    extra_backend_env: dict[str, str] | None = None
    worker_concurrency: str = "3"
    node_selector: dict[str, str] | None = None


def render_chart_values(
    *,
    namespace: str,
    images: ChartImages,
    secrets: ChartSecrets,
    admin_users: str,
    postgres_port: int = 5432,
    redis_port: int = 6379,
    postgres_host: str | None = None,
    redis_host: str | None = None,
    docker_tls: bool = False,
    runner: RunnerChartOptions | None = None,
) -> str:
    options = runner or RunnerChartOptions()
    docker_host = options.docker_host_override or (DOCKER_TLS_ENDPOINT if docker_tls else DOCKER_HOST_ENDPOINT)
    effective_postgres_host = postgres_host or f"postgres.{namespace}.svc.cluster.local"
    effective_redis_host = redis_host or f"redis.{namespace}.svc.cluster.local"
    lines = [
        "namespace:",
        "  create: false",
        "resourceQuota:",
        _VALUES_ENABLED_FALSE,
        "limitRange:",
        _VALUES_ENABLED_FALSE,
        "podSecurity:",
        "  enforce: privileged",
        "  audit: privileged",
        "  warn: privileged",
    ]
    if options.saq_runner_only:
        lines.append("saqRunnerOnly: true")
    lines.extend(
        [
            "postgres:",
            f"  host: {json.dumps(effective_postgres_host)}",
            f"  port: {postgres_port}",
            f"  database: {json.dumps(DB_NAME)}",
            "  username: farna_control_app",
            f"  adminUsername: {json.dumps(DB_USER)}",
            "  systemUsername: farna_control_system",
            f"  password: {json.dumps(secrets.db_password)}",
            "redis:",
            f"  host: {json.dumps(effective_redis_host)}",
            f"  port: {redis_port}",
            "  db: 0",
            "backend:",
            _VALUES_REPLICA_COUNT_ONE,
            _VALUES_IMAGE,
            f"    repository: {json.dumps(images.backend_repository)}",
            f"    tag: {json.dumps(images.backend_tag)}",
            _VALUES_PULL_POLICY_NEVER,
            "  admin:",
            f"    users: {json.dumps(admin_users)}",
            _VALUES_ENV,
            f"    SECRET_KEY: {json.dumps(secrets.secret_key)}",
            f"    FERNET_KEY: {json.dumps(secrets.fernet_key)}",
            '    SAQ_AUTH_USERNAME: "proof"',
            f"    SAQ_AUTH_PASSWORD: {json.dumps(secrets.saq_password)}",
            *_common_env_block(docker_host, options.machine_id),
            _EGRESS_MEDIATION_ENV_LINE,
        ]
    )
    for key, value in sorted((options.extra_backend_env or {}).items()):
        lines.append(f"    {key}: {json.dumps(value)}")
    runner_lines = [
        "saqRunner:",
        f"  replicaCount: {options.replica_count}",
        "  affinity:",
        "    podAntiAffinity:",
        "      requiredDuringSchedulingIgnoredDuringExecution:",
        "        - labelSelector:",
        "            matchExpressions:",
        "              - key: app.kubernetes.io/component",
        "                operator: In",
        "                values:",
        "                  - saq-runner",
        "          topologyKey: kubernetes.io/hostname",
    ]
    if options.node_selector:
        runner_lines.append("  nodeSelector:")
        runner_lines.extend(f"    {key}: {json.dumps(value)}" for key, value in sorted(options.node_selector.items()))
    lines.extend(
        [
            *runner_lines,
            _VALUES_IMAGE,
            f"    repository: {json.dumps(images.backend_repository)}",
            f"    tag: {json.dumps(images.backend_tag)}",
            _VALUES_PULL_POLICY_NEVER,
            _VALUES_ENV,
            *_common_env_block(docker_host, options.machine_id),
            _EGRESS_MEDIATION_ENV_LINE,
            f"    SAQ_WORKER_CONCURRENCY: {json.dumps(options.worker_concurrency)}",
            "saqSystem:",
            _VALUES_REPLICA_COUNT_ONE,
            _VALUES_IMAGE,
            f"    repository: {json.dumps(images.backend_repository)}",
            f"    tag: {json.dumps(images.backend_tag)}",
            _VALUES_PULL_POLICY_NEVER,
            _VALUES_ENV,
            *_common_env_block(docker_host, options.machine_id),
            _EGRESS_MEDIATION_ENV_LINE,
            "frontend:",
            _VALUES_REPLICA_COUNT_ONE,
            _VALUES_IMAGE,
            f"    repository: {json.dumps(images.frontend_repository)}",
            f"    tag: {json.dumps(images.frontend_tag)}",
            _VALUES_PULL_POLICY_NEVER,
            "migration:",
            _VALUES_ENABLED_FALSE if options.saq_runner_only else "  enabled: true",
            _VALUES_IMAGE,
            f"    repository: {json.dumps(images.backend_repository)}",
            f"    tag: {json.dumps(images.backend_tag)}",
            _VALUES_PULL_POLICY_NEVER,
        ]
    )
    if docker_tls:
        lines.extend(
            [
                "docker:",
                "  tls:",
                "    enabled: true",
                f"    existingSecret: {json.dumps(DOCKER_TLS_SECRET)}",
                f"    mountPath: {json.dumps(DOCKER_TLS_MOUNT_PATH)}",
            ]
        )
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
        raise HarnessError(f"--cluster-name must be a valid kind cluster name (DNS label, at most 61 lowercase letters, digits and internal hyphens): {cluster!r}")
    return cluster


def preflight_cluster_name(cluster: str) -> None:
    if cluster in _list_kind_clusters():
        raise HarnessError(f"kind cluster {cluster!r} already exists; refusing to reuse or delete a pre-existing cluster")


def require_tools(*, tls: bool = False) -> None:
    tools = ["kind", "kubectl", "helm", "docker"]
    if tls:
        tools.append("openssl")
    for tool in tools:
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
    _dind_pod: str = ""

    def _redact(self, text: str) -> str:
        value = text
        for secret in self._redactions:
            if secret:
                value = value.replace(secret, "***")
        return value

    def redact(self, text: str) -> str:
        return self._redact(text)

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
            fd, config_name = tempfile.mkstemp(prefix="helm-runner-kind-", suffix=".yaml")
            os.close(fd)
            config_file = Path(config_name)
            try:
                config_file.write_text(render_kind_config(), encoding="utf-8")
                try:
                    self.command(
                        "kind-create-cluster",
                        ["kind", "create", "cluster", _OPT_NAME, self.cluster, "--config", str(config_file), "--wait", "180s"],
                        timeout=300,
                    )
                except (HarnessError, OSError) as exc:
                    try:
                        owns_cluster = self._claim_failed_create(attempt_started)
                    except (HarnessError, OSError) as ownership_exc:
                        raise HarnessError(f"kind cluster {self.cluster!r} ownership could not be proven after create failure; refusing to delete it: {ownership_exc}; create error: {exc}") from ownership_exc
                    if owns_cluster:
                        self.cluster_owned = True
                    raise
            finally:
                with contextlib.suppress(OSError):
                    config_file.unlink()
            self.cluster_owned = True
            for namespace in (APP_NAMESPACE, DIND_NAMESPACE):
                self.kube(f"create-namespace-{namespace}", "create", "namespace", namespace, timeout=60)
            self.kube("wait-nodes", "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=120s", timeout=180)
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
                    _OPT_PLATFORM,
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
                    _OPT_PLATFORM,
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
            self.command("kind-load-backend", ["kind", "load", "docker-image", backend_ref, _OPT_NAME, self.cluster], timeout=600)
            self.command("kind-load-frontend", ["kind", "load", "docker-image", frontend_ref, _OPT_NAME, self.cluster], timeout=600)
            self.command("docker-pull-postgres", ["docker", "pull", POSTGRES_IMAGE], timeout=600)
            self.command("docker-pull-redis", ["docker", "pull", REDIS_IMAGE], timeout=600)
            self.command("docker-pull-dind", ["docker", "pull", DIND_PULL_REF], timeout=900)
            self.command("docker-pull-socket-proxy", ["docker", "pull", SOCKET_PROXY_PULL_REF], timeout=600)
            self.command("docker-pull-bash", ["docker", "pull", BASH_IMAGE], timeout=300)
            self.command("docker-tag-dind", ["docker", "tag", DIND_PULL_REF, DIND_LOCAL_REF], timeout=60)
            self.command("docker-tag-socket-proxy", ["docker", "tag", SOCKET_PROXY_PULL_REF, SOCKET_PROXY_LOCAL_REF], timeout=60)
            archive = Path(tempfile.gettempdir()) / f"farna-helm-runners-deps-{uuid.uuid4().hex[:8]}.tar"
            self._redactions.add(str(archive))
            try:
                self.command(
                    "docker-save-deps",
                    ["docker", "image", "save", _OPT_PLATFORM, _PLATFORM, "-o", str(archive), POSTGRES_IMAGE, REDIS_IMAGE, DIND_LOCAL_REF, SOCKET_PROXY_LOCAL_REF],
                    timeout=900,
                )
                self.command("kind-load-deps", ["kind", "load", "image-archive", str(archive), _OPT_NAME, self.cluster], timeout=900)
            finally:
                with contextlib.suppress(OSError):
                    archive.unlink()
        return backend_repo, frontend_repo

    def load_workspace_image_into_dind(self, dind_pod: str, bash_archive: Path, *, namespace: str = DIND_NAMESPACE) -> None:
        archive_bytes = bash_archive.read_bytes()
        self.kube(
            "dind-load-workspace-image",
            "-n",
            namespace,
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

    def apply_dependencies(
        self,
        *,
        db_password: str,
        dind_manifest: Path,
        deps_manifest: Path,
        bash_archive: Path,
        tls_mode: bool = False,
        cert_dir: Path | None = None,
    ) -> str:
        deps_manifest.write_text(render_dependencies_manifest(APP_NAMESPACE, db_password=db_password), encoding="utf-8")
        self._redactions.add(db_password)
        with self.phase("dependencies"):
            if tls_mode:
                if cert_dir is None:
                    raise HarnessError("TLS proof mode requires a certificate directory")
                certs = generate_docker_tls_certs(cert_dir)
                self.kube(
                    "create-app-tls-secret",
                    "-n",
                    APP_NAMESPACE,
                    "create",
                    "secret",
                    "generic",
                    DOCKER_TLS_SECRET,
                    f"--from-file=ca.pem={certs['ca']}",
                    f"--from-file=cert.pem={certs['client_cert']}",
                    f"--from-file=key.pem={certs['client_key']}",
                    timeout=60,
                )
                self.kube(
                    "create-dind-tls-secret",
                    "-n",
                    DIND_NAMESPACE,
                    "create",
                    "secret",
                    "generic",
                    DOCKER_TLS_SERVER_SECRET,
                    f"--from-file=ca.pem={certs['ca']}",
                    f"--from-file=server-cert.pem={certs['server_cert']}",
                    f"--from-file=server-key.pem={certs['server_key']}",
                    timeout=60,
                )
                dind_manifest.write_text(render_dind_tls_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE), encoding="utf-8")
            else:
                dind_manifest.write_text(render_dind_manifest(DIND_NAMESPACE, app_namespace=APP_NAMESPACE), encoding="utf-8")
            self.command("docker-save-workspace-image", ["docker", "save", BASH_IMAGE, "-o", str(bash_archive)], timeout=180)
            self.kube("apply-dind", "apply", "-f", str(dind_manifest), timeout=120)
            self.kube("apply-deps", "apply", "-f", str(deps_manifest), timeout=120)
            dind_deployment = "deployment/docker-engine-tls" if tls_mode else "deployment/docker-engine"
            self.kube("wait-dind", "-n", DIND_NAMESPACE, "rollout", "status", dind_deployment, _ROLLOUT_TIMEOUT_240S, timeout=300)
            self.kube("wait-postgres", "-n", APP_NAMESPACE, "rollout", "status", "deployment/postgres", _ROLLOUT_TIMEOUT_240S, timeout=300)
            self.kube("wait-redis", "-n", APP_NAMESPACE, "rollout", "status", "deployment/redis", _ROLLOUT_TIMEOUT_240S, timeout=300)
            dind_selector = "app=docker-engine-tls" if tls_mode else "app=docker-engine"
            dind_pod = self.kube_text("dind-pod", "-n", DIND_NAMESPACE, "get", "pod", "-l", dind_selector, "-o", "jsonpath={.items[0].metadata.name}", timeout=60).strip()
            if not dind_pod:
                raise HarnessError("could not resolve the docker-engine pod")
            self._dind_pod = dind_pod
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

    def _component_pods(self, component: str, expected: int) -> list[dict[str, Any]]:
        raw = self.kube_text(
            f"get-{component}-pods",
            "-n",
            APP_NAMESPACE,
            "get",
            "pods",
            "-l",
            f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/component={component}",
            "-o",
            "json",
            timeout=60,
        )
        payload = json.loads(raw)
        pods: list[dict[str, Any]] = []
        for item in payload.get("items", []):
            name = str(item.get("metadata", {}).get("name"))
            status = item.get("status", {})
            if status.get("phase") != "Running":
                raise HarnessError(f"{component} pod {name} is not Running: {status.get('phase')}")
            conditions = {condition.get("type"): condition.get("status") for condition in status.get("conditions", [])}
            if conditions.get("Ready") != "True":
                raise HarnessError(f"{component} pod {name} is not Ready: {conditions}")
            node_name = str(item.get("spec", {}).get("nodeName") or "")
            if not node_name:
                raise HarnessError(f"{component} pod {name} has no nodeName")
            pods.append({"name": name, "node": node_name})
        if len(pods) != expected:
            raise HarnessError(f"expected {expected} Running Ready {component} pods, found {pods}")
        return sorted(pods, key=lambda pod: pod["name"])

    def runner_pods(self) -> list[dict[str, Any]]:
        pods = self._component_pods(_COMPONENT_SAQ_RUNNER, 2)
        nodes = sorted({pod["node"] for pod in pods})
        if len(nodes) != 2:
            raise HarnessError(f"expected two saq-runner pods on distinct nodes, got {pods}")
        return pods

    def system_pods(self) -> list[dict[str, Any]]:
        return self._component_pods("saq-system", 1)

    def cluster_node_names(self) -> list[str]:
        raw = self.kube_text(
            "get-cluster-nodes",
            "get",
            "nodes",
            "-o",
            "jsonpath={.items[*].metadata.name}",
            timeout=60,
        )
        return sorted(name for name in raw.split() if name)

    def backend_pod(self) -> str:
        raw = self.kube_text(
            "get-backend-pod",
            "-n",
            APP_NAMESPACE,
            "get",
            "pods",
            "-l",
            f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/component=backend",
            "-o",
            "jsonpath={.items[0].metadata.name}",
            timeout=60,
        ).strip()
        if not raw:
            raise HarnessError("could not resolve the backend pod")
        return raw

    def run_in_pod(
        self,
        name: str,
        pod: str,
        container: str,
        args: list[str],
        *,
        timeout: int,
        expected: tuple[int, ...] = (0,),
        namespace: str = APP_NAMESPACE,
    ) -> subprocess.CompletedProcess[bytes]:
        return self.kube(
            name,
            "-n",
            namespace,
            "exec",
            "-i",
            pod,
            "-c",
            container,
            "--",
            "python",
            "-",
            *args,
            input_bytes=DRIVER_SCRIPT.read_bytes(),
            timeout=timeout,
            expected=expected,
        )

    @staticmethod
    def _evidence_from_stdout(proc: subprocess.CompletedProcess[bytes], prefix: str, label: str) -> dict[str, Any]:
        return evidence_from_stdout(proc, prefix, label)

    def run_driver(self, backend_pod: str, *, tls_mode: bool = False) -> dict[str, Any]:
        args = ["proof-tls"] if tls_mode else []
        proc = self.run_in_pod("run-evidence-driver", backend_pod, "backend", args, timeout=600)
        evidence = self._evidence_from_stdout(proc, EVIDENCE_PREFIX, "evidence driver")
        if tls_mode:
            validate_tls_evidence(evidence)
        else:
            validate_evidence(evidence)
        return evidence

    def tls_workload_evidence(self, backend_pod: str, runner_pods: list[str], system_pod: str) -> list[dict[str, Any]]:
        workloads = [("backend", backend_pod), *[(_COMPONENT_SAQ_RUNNER, pod) for pod in runner_pods], ("saq-system", system_pod)]
        evidence: list[dict[str, Any]] = []
        for component, pod_name in workloads:
            raw = self.kube_text(
                f"get-tls-{component}-pod",
                "-n",
                APP_NAMESPACE,
                "get",
                "pod",
                pod_name,
                "-o",
                "json",
                timeout=60,
            )
            pod = json.loads(raw)
            evidence.append(validate_tls_pod_spec(component, pod))
        return evidence

    def crash_begin(self, backend_pod: str) -> dict[str, Any]:
        proc = self.run_in_pod("crash-begin", backend_pod, "backend", ["crash-begin", "{}"], timeout=240)
        return self._evidence_from_stdout(proc, CRASH_EVIDENCE_PREFIX, "crash begin")

    def kill_runner_pod(self, pod_name: str, *, expected_runner_pods: list[str]) -> None:
        if pod_name not in expected_runner_pods:
            raise HarnessError(f"job worker hostname {pod_name!r} is not one of the proof runner pods {expected_runner_pods}")
        self.kube("delete-crash-runner-pod", "-n", APP_NAMESPACE, "delete", "pod", pod_name, "--grace-period=0", "--force", timeout=120)
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            check = self.kube(
                "check-crash-runner-pod-deleted",
                "-n",
                APP_NAMESPACE,
                "get",
                "pod",
                pod_name,
                "-o",
                "name",
                timeout=30,
                expected=(0, 1),
            )
            if check.returncode != 0:
                return
            time.sleep(1.0)
        raise HarnessError(f"runner pod {pod_name} still existed 90s after force delete")

    def crash_terminalize(self, backend_pod: str, crash_context: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "crash_run_id": crash_context["crash_run_id"],
            "crash_org_id": crash_context["crash_org_id"],
            "crash_workspace_container_id": crash_context["crash_workspace_container_id"],
        }
        proc = self.run_in_pod("crash-terminalize", backend_pod, "backend", ["crash-terminalize", json.dumps(payload)], timeout=180)
        return self._evidence_from_stdout(proc, CRASH_EVIDENCE_PREFIX, "crash terminalize")

    def crash_observe(self, backend_pod: str, crash_context: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "crash_run_id": crash_context["crash_run_id"],
            "crash_org_id": crash_context["crash_org_id"],
            "crash_workspace_container_id": crash_context["crash_workspace_container_id"],
            "crash_foreign_container_id": crash_context["crash_foreign_container_id"],
            "crash_foreign_run_id": crash_context["crash_foreign_run_id"],
            "crash_created_at_epoch": crash_context["crash_created_at_epoch"],
            "crash_terminalized_at_epoch": crash_context["crash_terminalized_at_epoch"],
            "deadline_seconds": CRASH_OBSERVE_DEADLINE_SECONDS,
        }
        proc = self.run_in_pod(
            "crash-observe",
            backend_pod,
            "backend",
            ["crash-observe", json.dumps(payload)],
            timeout=int(CRASH_OBSERVE_DEADLINE_SECONDS) + 120,
        )
        return self._evidence_from_stdout(proc, CRASH_EVIDENCE_PREFIX, "crash observe")

    def cleanup_injected_direct(self, container_ids: list[str]) -> None:
        ids = [container_id for container_id in container_ids if container_id]
        if not ids:
            return
        if not self._dind_pod:
            print("no docker-engine pod is recorded; cannot run fallback orphan cleanup", file=sys.stderr)
            return
        try:
            self.kube(
                "orphan-fallback-cleanup",
                "-n",
                DIND_NAMESPACE,
                "exec",
                self._dind_pod,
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
            print(f"fallback orphan cleanup could not run: {exc}", file=sys.stderr)

    def run_orphan_recovery(self, runner_pod: str, backend_pod: str, expected_machine_id: str) -> dict[str, Any]:
        orphan_run_id = str(uuid.uuid4())
        foreign_run_id = str(uuid.uuid4())
        inject_payload = {
            "orphan_run_id": orphan_run_id,
            "foreign_run_id": foreign_run_id,
            "foreign_machine_id": FOREIGN_MACHINE_ID,
            "created_at_epoch": int(time.time()) - ORPHAN_AGE_SECONDS,
        }
        injected: dict[str, Any] | None = None
        try:
            inject_proc = self.run_in_pod(
                "inject-orphan-container",
                runner_pod,
                _COMPONENT_SAQ_RUNNER,
                ["orphan-inject", json.dumps(inject_payload)],
                timeout=180,
            )
            injected = self._evidence_from_stdout(inject_proc, ORPHAN_EVIDENCE_PREFIX, "orphan injection")
            observe_payload = {
                "orphan_container_id": injected["orphan_container_id"],
                "foreign_container_id": injected["foreign_container_id"],
                "orphan_run_id": orphan_run_id,
                "foreign_run_id": foreign_run_id,
                "not_before_epoch": float(injected["injected_at_epoch"]),
                "deadline_seconds": 420.0,
            }
            observe_proc = self.run_in_pod(
                "observe-orphan-recovery",
                backend_pod,
                "backend",
                ["orphan-observe", json.dumps(observe_payload)],
                timeout=480,
                expected=(0, 1),
            )
            observed = self._evidence_from_stdout(observe_proc, ORPHAN_EVIDENCE_PREFIX, "orphan observation")
            evidence = {**injected, **observed, "expected_machine_id": expected_machine_id}
            validate_orphan_evidence(evidence)
            return evidence
        except Exception:
            if injected is not None:
                self.cleanup_injected_direct([str(injected.get("orphan_container_id") or ""), str(injected.get("foreign_container_id") or "")])
            raise

    def collect_diagnostics(self) -> str:
        commands = [
            ("pods", ["-n", APP_NAMESPACE, "get", "pods", "-o", "wide"]),
            ("pods-dind", ["-n", DIND_NAMESPACE, "get", "pods", "-o", "wide"]),
            ("events", ["get", "events", "-A", "--sort-by=.lastTimestamp"]),
            ("saq-runner-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=saq-runner", "--tail=200", _OPT_PREFIX]),
            ("saq-system-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=saq-system", _LOG_TAIL_100, _OPT_PREFIX]),
            ("backend-logs", ["-n", APP_NAMESPACE, "logs", "-l", "app.kubernetes.io/component=backend", _LOG_TAIL_100, _OPT_PREFIX]),
            ("docker-engine-logs", ["-n", DIND_NAMESPACE, "logs", "-l", "app=docker-engine", "--all-containers=true", _LOG_TAIL_100, _OPT_PREFIX]),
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
            result = self.command("kind-delete-cluster", ["kind", "delete", "cluster", _OPT_NAME, self.cluster], timeout=240, expected=(0, 1))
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
        f"mode: {matrix.get('mode', _SVC_SOCKET_PROXY)}",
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
        "endpoint_mode",
        "socket_proxy_denied_path",
        "socket_proxy_denied_status",
    )
    lines.extend(f"{key}: {json.dumps(evidence[key], sort_keys=True)}" for key in keys if key in evidence)
    if isinstance(evidence.get("tls"), dict):
        lines.append(f"tls: {json.dumps(evidence['tls'], sort_keys=True)}")
    lines.extend(f"{key}: {json.dumps(matrix[key], sort_keys=True)}" for key in ("cluster_nodes", "runner_pod_nodes", "system_pods", "orphan_recovery", "crash_recovery", "tls_workload_delivery") if key in matrix)
    if matrix.get("error"):
        lines.append(f"error: {matrix['error']}")
    (evidence_dir / "report.txt").write_text(harness._redact("\n".join(lines)) + "\n", encoding="utf-8")


def _run_tls_suite(
    harness: RunnerReplicaHarness,
    backend_pod: str,
    runner_pods: list[str],
    system_pod: str,
    evidence: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], None]:
    tls_workloads = harness.tls_workload_evidence(backend_pod, runner_pods, system_pod)
    orphan_recovery = harness.run_orphan_recovery(runner_pods[0], backend_pod, str(evidence["expected_machine_id"]))
    return tls_workloads, orphan_recovery, None


def _run_crash_suite(
    harness: RunnerReplicaHarness,
    backend_pod: str,
    runner_pods: list[str],
    evidence: dict[str, Any],
    crash_cleanup_ids: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    crash_begin = harness.crash_begin(backend_pod)
    crash_cleanup_ids.append(str(crash_begin["crash_workspace_container_id"]))
    killed_pod = str(crash_begin["crash_worker_hostname"])
    harness.kill_runner_pod(killed_pod, expected_runner_pods=runner_pods)
    crash_terminal = harness.crash_terminalize(backend_pod, crash_begin)
    crash_cleanup_ids.append(str(crash_terminal["crash_foreign_container_id"]))
    surviving_runner = next(pod for pod in runner_pods if pod != killed_pod)
    orphan_recovery = harness.run_orphan_recovery(surviving_runner, backend_pod, str(evidence["expected_machine_id"]))
    crash_context = {**crash_begin, **crash_terminal, "crash_pod_deleted": True, "crash_killed_pod": killed_pod}
    crash_observed = harness.crash_observe(backend_pod, crash_context)
    crash_evidence = {**crash_context, **crash_observed}
    validate_crash_evidence(crash_evidence)
    return [], orphan_recovery, crash_evidence


def _run_proof_phases(
    harness: RunnerReplicaHarness,
    temp_dir: Path,
    *,
    tls_mode: bool,
    crash_cleanup_ids: list[str],
    matrix: dict[str, Any],
) -> None:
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
    harness.apply_dependencies(
        db_password=db_password,
        dind_manifest=dind_manifest,
        deps_manifest=deps_manifest,
        bash_archive=bash_archive,
        tls_mode=tls_mode,
        cert_dir=temp_dir / "certs" if tls_mode else None,
    )
    values_path = temp_dir / "values.yaml"
    values_path.write_text(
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
            docker_tls=tls_mode,
        ),
        encoding="utf-8",
    )
    harness.install_chart(values_path)
    cluster_nodes = harness.cluster_node_names()
    if len(cluster_nodes) != WORKER_NODES + 1:
        raise HarnessError(f"expected {WORKER_NODES + 1} kind nodes, found {cluster_nodes}")
    runner_placements = harness.runner_pods()
    system_placements = harness.system_pods()
    backend_pod = harness.backend_pod()
    evidence = harness.run_driver(backend_pod, tls_mode=tls_mode)
    runner_pods = [pod["name"] for pod in runner_placements]
    if tls_mode:
        tls_workloads, orphan_recovery, crash_evidence = _run_tls_suite(harness, backend_pod, runner_pods, system_placements[0]["name"], evidence)
    else:
        tls_workloads, orphan_recovery, crash_evidence = _run_crash_suite(harness, backend_pod, runner_pods, evidence, crash_cleanup_ids)
    matrix.update(
        {
            "runner_pods": runner_pods,
            "runner_pod_nodes": {pod["name"]: pod["node"] for pod in runner_placements},
            "runner_nodes_distinct": len({pod["node"] for pod in runner_placements}) == 2,
            "system_pods": system_placements,
            "cluster_nodes": cluster_nodes,
            "runner_replica_count": len(runner_pods),
            "endpoint_mode": "tls" if tls_mode else "socket_proxy",
            "orphan_recovery": orphan_recovery,
            "backend_image": f"{backend_repo}:{image_tag}",
            "frontend_image": f"{frontend_repo}:{image_tag}",
            "evidence": evidence,
            "passed": True,
        }
    )
    if tls_workloads:
        matrix["tls_workload_delivery"] = tls_workloads
    if crash_evidence is not None:
        matrix["crash_recovery"] = crash_evidence


def _write_failure_diagnostics(harness: RunnerReplicaHarness, evidence_dir: Path) -> None:
    if not harness.cluster_owned:
        return
    try:
        (evidence_dir / "diagnostics.txt").write_text(harness.collect_diagnostics(), encoding="utf-8")
    except OSError as diag_exc:
        print(f"could not write diagnostics: {diag_exc}", file=sys.stderr)


def _finalize_run(
    harness: RunnerReplicaHarness,
    matrix: dict[str, Any],
    evidence_dir: Path,
    *,
    temp_dir: Path,
    crash_cleanup_ids: list[str],
    started: float,
) -> None:
    if crash_cleanup_ids:
        harness.cleanup_injected_direct(crash_cleanup_ids)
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
        print(f"helm runner replica rehearsal failed: {harness._redact(str(matrix['error']))}", file=sys.stderr)


def _run(args: argparse.Namespace) -> int:
    cluster = resolve_cluster_name(args.cluster_name)
    preflight_cluster_name(cluster)
    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    mode = getattr(args, "mode", _SVC_SOCKET_PROXY)
    tls_mode = mode == "tls"
    harness = RunnerReplicaHarness(cluster=cluster, context=f"kind-{cluster}", timeout=args.timeout, keep=args.keep)
    started = time.monotonic()
    matrix: dict[str, Any] = {"shape": "helm-runner-replicas", "mode": mode, "cluster": cluster, "chart": str(CHART_DIR)}
    temp_dir = Path(tempfile.mkdtemp(prefix="helm-runner-replicas-values-"))
    crash_cleanup_ids: list[str] = []
    try:
        _run_proof_phases(harness, temp_dir, tls_mode=tls_mode, crash_cleanup_ids=crash_cleanup_ids, matrix=matrix)
    except (HarnessError, EvidenceError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        matrix["passed"] = False
        matrix["error"] = harness._redact(f"{type(exc).__name__}: {exc}")
        _write_failure_diagnostics(harness, evidence_dir)
    finally:
        _finalize_run(
            harness,
            matrix,
            evidence_dir,
            temp_dir=temp_dir,
            crash_cleanup_ids=crash_cleanup_ids,
            started=started,
        )
    return 0 if matrix.get("passed") else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live kind rehearsal for two Helm saq-runner pods behind one filtered Docker socket proxy, a TLS-only remote Docker endpoint, or two distinct Docker engines.")
    parser.add_argument("--cluster-name", default="", help="kind cluster name (blank = unique generated name)")
    parser.add_argument("--evidence-dir", type=Path, default=Path(tempfile.gettempdir()) / "helm-runner-replicas-evidence")
    parser.add_argument(
        "--mode",
        choices=(_SVC_SOCKET_PROXY, "tls", "distinct-engines", "separate-hosts"),
        default=_SVC_SOCKET_PROXY,
        help="Docker endpoint topology: filtered socket proxy (includes crash orphan proof), TLS-only remote engine, two distinct filtered socket-proxy engines across two runner releases, or two releases on two explicit SSH hosts",
    )
    parser.add_argument("--timeout", type=int, default=300, help="default per-command timeout in seconds")
    parser.add_argument("--keep", action="store_true", help="leave the kind cluster in place for debugging")
    parser.add_argument("--host-a", default="", help="SSH target for the primary host, for example user@host")
    parser.add_argument("--host-b", default="", help="SSH target for the secondary host, for example user@host")
    parser.add_argument("--host-a-address", default="", help="address of host A reachable from host B (default: host part of --host-a)")
    parser.add_argument("--host-b-address", default="", help="address of host B reachable from host A (default: host part of --host-b)")
    parser.add_argument("--host-a-ssh-port", type=int, default=22, help="SSH port for host A")
    parser.add_argument("--host-b-ssh-port", type=int, default=22, help="SSH port for host B")
    parser.add_argument("--host-a-repo", default="", help="path of the repository checkout on host A")
    parser.add_argument("--host-b-repo", default="", help="path of the repository checkout on host B")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.mode == "separate-hosts":
            if shutil.which("ssh") is None:
                raise HarnessError("required tool 'ssh' is not on PATH")
            from verify_helm_runner_replicas_separate_hosts import run_separate_hosts

            return run_separate_hosts(args)
        require_tools(tls=args.mode == "tls")
        if args.mode == "distinct-engines":
            from verify_helm_runner_replicas_distinct_engines import run_distinct_engines

            return run_distinct_engines(args)
        return _run(args)
    except (HarnessError, OSError) as exc:
        print(f"helm runner replica rehearsal could not start: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
