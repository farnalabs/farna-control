#!/usr/bin/env python3

from __future__ import annotations

import base64
import ipaddress
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
    _ROLLOUT_TIMEOUT_240S,
    APP_NAMESPACE,
    BASH_IMAGE,
    DIND_LOCAL_REF,
    DIND_PULL_REF,
    DOCKER_HOST_ENDPOINT,
    DRIVER_SCRIPT,
    MACHINE_ID,
    POSTGRES_IMAGE,
    REDIS_IMAGE,
    SOCKET_PROXY_LOCAL_REF,
    SOCKET_PROXY_PULL_REF,
    WORKSPACE_NETWORK,
    ChartImages,
    ChartSecrets,
    HarnessError,
    RunnerChartOptions,
    _prefixed_uuid,
    render_chart_values,
    render_dependencies_manifest,
    render_dind_manifest,
    render_kind_config,
    resolve_cluster_name,
)
from verify_helm_runner_replicas_distinct_engines import (
    DIND_NAMESPACE_A,
    DIND_NAMESPACE_B,
    ORPHAN_OBSERVE_DEADLINE_SECONDS,
    PEER_DOCKER_HOST_ENV,
    PRIMARY_DEPLOYMENT_COMPONENTS,
    PRIMARY_RELEASE,
    SECONDARY_DEPLOYMENT,
    SECONDARY_NAMESPACE,
    SECONDARY_RELEASE,
)

SHAPE = "helm-runner-replicas-separate-hosts"
MODE = "separate-hosts"
DOCKER_HOST_PROXY = DOCKER_HOST_ENDPOINT
POSTGRES_HOST_PORT = 15432
POSTGRES_NODE_PORT = 30432
REDIS_HOST_PORT = 16379
REDIS_NODE_PORT = 30379
PEER_PROXY_HOST_PORT = 22375
PEER_PROXY_NODE_PORT = 30375
HOST_WORKER_NODES = 1
_TARGET_RE = re.compile(r"^[A-Za-z0-9_.:@%+-]+$")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9_.:%-]+$")
_REPO_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_NUMERIC_HOST_RE = re.compile(r"^[0-9.]+$")
_HOST_IDENTITY_SCRIPT = 'printf "OS=%s\\n" "$(uname -s)"; printf "HOSTNAME=%s\\n" "$(hostname)"; mid="$(cat /etc/machine-id 2>/dev/null || cat /var/lib/dbus/machine-id 2>/dev/null)"; printf "MACHINE_ID=%s\\n" "$mid"; printf "DOCKER_ID=%s\\n" "$(docker info --format "{{.ID}}")"'


@dataclass(frozen=True)
class HostEndpoint:
    label: str
    target: str
    user: str
    host: str
    ssh_port: int
    address: str
    repo_root: str


@dataclass(frozen=True)
class HostIdentity:
    label: str
    address: str
    hostname: str
    machine_id: str
    docker_daemon_id: str


@dataclass(frozen=True)
class RepoSourceIdentity:
    label: str
    revision: str
    tree: str
    dirty: bool


@dataclass(frozen=True)
class SeparateHostsPlan:
    host_a: HostEndpoint
    host_b: HostEndpoint
    cluster_a: str
    cluster_b: str

    def postgres_endpoint(self) -> str:
        return _format_host_port(self.host_a.address, POSTGRES_HOST_PORT)

    def redis_endpoint(self) -> str:
        return _format_host_port(self.host_a.address, REDIS_HOST_PORT)

    def peer_docker_endpoint(self) -> str:
        return f"tcp://{_format_host_port(self.host_b.address, PEER_PROXY_HOST_PORT)}"

    def host_a_extra_ports(self) -> list[dict[str, Any]]:
        listen_address = _require_bind_ip(self.host_a.address, "a")
        return [
            {"container_port": POSTGRES_NODE_PORT, "host_port": POSTGRES_HOST_PORT, "listen_address": listen_address},
            {"container_port": REDIS_NODE_PORT, "host_port": REDIS_HOST_PORT, "listen_address": listen_address},
        ]

    def host_b_extra_ports(self) -> list[dict[str, Any]]:
        listen_address = _require_bind_ip(self.host_b.address, "b")
        return [{"container_port": PEER_PROXY_NODE_PORT, "host_port": PEER_PROXY_HOST_PORT, "listen_address": listen_address}]


@dataclass(frozen=True)
class ProofTokens:
    db_password: str
    secret_key: str
    fernet_key: str
    saq_password: str
    admin_password: str

    def redactions(self) -> set[str]:
        return {self.db_password, self.secret_key, self.fernet_key, self.saq_password, self.admin_password}


@dataclass(frozen=True)
class CleanupTarget:
    host_label: str
    namespace: str
    pod: str
    container_ids: tuple[str, ...]


@dataclass
class RemoteHost:
    endpoint: HostEndpoint
    context: str
    timeout: int = 300
    keep: bool = False
    cluster_owned: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)
    redactions: set[str] = field(default_factory=set)
    temp_files: list[str] = field(default_factory=list)

    def redact(self, text: str) -> str:
        value = text
        for secret in self.redactions:
            if secret:
                value = value.replace(secret, "***")
        return value

    def _record(self, name: str, argv: list[str], elapsed: float, exit_code: int) -> None:
        self.steps.append(
            {
                "host": self.endpoint.label,
                "name": name,
                "argv": [self.redact(part) for part in argv],
                "elapsed_seconds": elapsed,
                "exit_code": exit_code,
            }
        )

    def run(
        self,
        name: str,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        input_bytes: bytes | None = None,
        expected: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[bytes]:
        command = remote_shell_command(argv, cwd=cwd)
        ssh_argv = build_ssh_argv(self.endpoint, command)
        started = time.monotonic()
        try:
            proc = subprocess.run(ssh_argv, input=input_bytes, capture_output=True, timeout=timeout or self.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            elapsed = round(time.monotonic() - started, 3)
            self._record(name, argv, elapsed, 124)
            raise HarnessError(f"{self.endpoint.label} {name} timed out after {timeout or self.timeout}s") from exc
        elapsed = round(time.monotonic() - started, 3)
        self._record(name, argv, elapsed, proc.returncode)
        if proc.returncode not in expected:
            stderr = self.redact(proc.stderr.decode("utf-8", errors="replace")[-4000:])
            stdout = self.redact(proc.stdout.decode("utf-8", errors="replace")[-2000:])
            raise HarnessError(f"{self.endpoint.label} {name} exited {proc.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}")
        return proc

    def kube(self, name: str, *args: str, timeout: int | None = None, input_bytes: bytes | None = None, expected: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        return self.run(name, ["kubectl", "--context", self.context, *args], timeout=timeout, input_bytes=input_bytes, expected=expected)

    def kube_text(self, name: str, *args: str, timeout: int | None = None, input_bytes: bytes | None = None, expected: tuple[int, ...] = (0,)) -> str:
        return self.kube(name, *args, timeout=timeout, input_bytes=input_bytes, expected=expected).stdout.decode("utf-8", errors="replace")

    def helm(self, name: str, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess[bytes]:
        return self.run(name, ["helm", "--kube-context", self.context, *args], timeout=timeout)

    def run_in_pod(self, name: str, pod: str, container: str, args: list[str], *, namespace: str, timeout: int, expected: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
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

    def write_temp_file(self, name: str, content: str) -> str:
        template = f"farna-separate-hosts-{uuid.uuid4().hex[:12]}-{name}.XXXXXX"
        path = self.run(f"mktemp-{name}", ["mktemp", "-t", template], timeout=60).stdout.decode("utf-8", errors="replace").strip()
        if not path:
            raise HarnessError(f"mktemp on host {self.endpoint.label} returned no path")
        self.run(f"write-{name}", ["sh", "-c", f"cat > {shlex.quote(path)}"], input_bytes=content.encode("utf-8"), timeout=120)
        self.temp_files.append(path)
        return path

    def remove_temp_files(self) -> str | None:
        paths = list(self.temp_files)
        if not paths:
            return None
        try:
            self.run("remove-temp-files", ["rm", "-f", *paths], timeout=60, expected=(0, 1))
        except Exception as exc:
            return self.redact(f"temp file cleanup on host {self.endpoint.label} failed: {type(exc).__name__}: {exc}")
        self.temp_files.clear()
        return None


def _strip_brackets(host: str) -> str:
    return host.strip().strip("[]").rstrip(".").lower()


def _address_is_loopback_or_unspecified(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return mapped.is_loopback or mapped.is_unspecified
        sixtofour = address.sixtofour
        if sixtofour is not None and (sixtofour.is_loopback or sixtofour.is_unspecified):
            return True
    return address.is_loopback or address.is_unspecified


def _is_loopback_literal(host: str) -> bool:
    normalized = _strip_brackets(host)
    if not normalized or normalized in {"local", "localhost"}:
        return True
    if normalized.endswith(".localhost"):
        return True
    parsed = _parse_ip_literal(normalized)
    if parsed is not None:
        return _address_is_loopback_or_unspecified(parsed)
    return bool(_NUMERIC_HOST_RE.fullmatch(normalized))


def _legacy_ipv4_numbers(normalized: str) -> list[int] | None:
    parts = normalized.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    if any(not part.isdigit() for part in parts):
        return None
    if any(len(part) > 1 and part.startswith("0") for part in parts):
        return None
    numbers = [int(part) for part in parts]
    last_index = len(numbers) - 1
    limits = [0xFF if index < last_index else (1 << (8 * (4 - index))) - 1 for index in range(last_index + 1)]
    if any(number > limit for number, limit in zip(numbers, limits, strict=True)):
        return None
    return numbers


def _parse_ip_literal(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    normalized = _strip_brackets(value)
    if not normalized:
        return None
    try:
        return ipaddress.ip_address(normalized)
    except ValueError:
        pass
    numbers = _legacy_ipv4_numbers(normalized)
    if numbers is None:
        return None
    total = 0
    last_index = len(numbers) - 1
    for index, number in enumerate(numbers):
        shift = 8 * (4 - index) if index == last_index else 8
        total = (total << shift) | number
    return ipaddress.IPv4Address(total)


def _require_bind_ip(address: str, label: str) -> str:
    parsed = _parse_ip_literal(address)
    if parsed is None:
        raise HarnessError(f"host {label} advertised address must be an IP literal so kind host-port mappings bind only that interface: {address!r}")
    if _address_is_loopback_or_unspecified(parsed):
        raise HarnessError(f"refusing loopback or unspecified advertised address {address!r} for host {label}")
    return str(parsed)


def _format_host_port(address: str, port: int) -> str:
    normalized = _strip_brackets(address)
    if ":" in normalized:
        return f"[{normalized}]:{port}"
    return f"{normalized}:{port}"


def parse_ssh_target(raw: str) -> tuple[str, str]:
    value = raw.strip()
    if not value:
        raise HarnessError("SSH host endpoint must not be empty")
    if not _TARGET_RE.fullmatch(value):
        raise HarnessError(f"SSH host endpoint contains unsupported characters: {raw!r}")
    if value.startswith("-"):
        raise HarnessError(f"SSH host endpoint must not start with '-': {raw!r}")
    if value.count("@") > 1:
        raise HarnessError(f"SSH host endpoint must contain at most one '@': {raw!r}")
    if "@" in value:
        user, host = value.rsplit("@", 1)
        if not user or not host:
            raise HarnessError(f"SSH host endpoint has an empty user or host: {raw!r}")
    else:
        user, host = "", value
    if user.startswith("-") or host.startswith("-"):
        raise HarnessError(f"SSH host endpoint user and host must not start with '-': {raw!r}")
    if _is_loopback_literal(host):
        raise HarnessError(f"refusing loopback or local SSH host endpoint {raw!r}; the separate-hosts proof requires two distinct machines")
    return user, host


def validate_advertised_address(address: str, label: str) -> str:
    value = address.strip()
    if not value:
        raise HarnessError(f"host {label} advertised address must not be empty")
    if not _ADDRESS_RE.fullmatch(value):
        raise HarnessError(f"host {label} advertised address contains unsupported characters: {address!r}")
    if value.startswith("-"):
        raise HarnessError(f"host {label} advertised address must not start with '-': {address!r}")
    parsed = _parse_ip_literal(value)
    if parsed is None:
        raise HarnessError(f"host {label} advertised address must be an IP literal: {address!r}")
    if _address_is_loopback_or_unspecified(parsed):
        raise HarnessError(f"refusing loopback advertised address {address!r} for host {label}")
    return str(parsed)


def build_host_endpoint(
    label: str,
    target: str,
    *,
    ssh_port: int,
    address: str,
    repo_root: str,
) -> HostEndpoint:
    user, host = parse_ssh_target(target)
    if not 1 <= int(ssh_port) <= 65535:
        raise HarnessError(f"host {label} SSH port out of range: {ssh_port!r}")
    raw_address = address.strip()
    if raw_address:
        advertised = validate_advertised_address(raw_address, label)
    elif _parse_ip_literal(host) is not None:
        advertised = validate_advertised_address(host, label)
    else:
        raise HarnessError(f"host {label} advertised address was blank but SSH host {host!r} is not an IP literal; pass the host {label} IP address reachable from the other host")
    repo = repo_root.strip()
    if not repo or not _REPO_RE.fullmatch(repo):
        raise HarnessError(f"host {label} repo path must be an absolute shell-safe path: {repo_root!r}")
    if any(part == ".." for part in repo.split("/")):
        raise HarnessError(f"host {label} repo path must not contain '..' segments: {repo_root!r}")
    return HostEndpoint(
        label=label,
        target=target.strip(),
        user=user,
        host=host,
        ssh_port=int(ssh_port),
        address=advertised,
        repo_root=repo,
    )


def validate_distinct_host_endpoints(host_a: HostEndpoint, host_b: HostEndpoint) -> None:
    if _strip_brackets(host_a.host) == _strip_brackets(host_b.host):
        raise HarnessError(f"refusing the same SSH host for both endpoints: {host_a.host!r}")
    if host_a.target.lower() == host_b.target.lower():
        raise HarnessError(f"refusing identical SSH targets for both hosts: {host_a.target!r}")
    if _strip_brackets(host_a.address) == _strip_brackets(host_b.address):
        raise HarnessError(f"refusing the same advertised address for both hosts: {host_a.address!r}")


def build_separate_hosts_plan(host_a: HostEndpoint, host_b: HostEndpoint, cluster_base: str) -> SeparateHostsPlan:
    validate_distinct_host_endpoints(host_a, host_b)
    _require_bind_ip(host_a.address, "a")
    _require_bind_ip(host_b.address, "b")
    base = resolve_cluster_name(cluster_base)
    cluster_a = f"{base}-a"
    cluster_b = f"{base}-b"
    return SeparateHostsPlan(host_a=host_a, host_b=host_b, cluster_a=cluster_a, cluster_b=cluster_b)


def build_ssh_argv(endpoint: HostEndpoint, command: str) -> list[str]:
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-p",
        str(endpoint.ssh_port),
        endpoint.target,
        command,
    ]


def remote_shell_command(argv: list[str], *, cwd: str | None = None) -> str:
    command = shlex.join(argv)
    if cwd:
        return f"cd {shlex.quote(cwd)} && {command}"
    return command


def parse_host_identity(output: str, *, label: str, address: str) -> HostIdentity:
    fields: dict[str, str] = {}
    for line in output.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name in {"OS", "HOSTNAME", "MACHINE_ID", "DOCKER_ID"}:
            fields[name] = value.strip()
    os_name = fields.get("OS", "")
    if os_name != "Linux":
        raise HarnessError(f"host {label} reports OS {os_name!r}; the separate-hosts proof requires Linux hosts with /etc/machine-id and a local Docker daemon")
    missing = [name for name in ("HOSTNAME", "MACHINE_ID", "DOCKER_ID") if not fields.get(name)]
    if missing:
        raise HarnessError(f"host {label} identity probe returned no {', '.join(missing)}")
    return HostIdentity(
        label=label,
        address=address,
        hostname=fields["HOSTNAME"],
        machine_id=fields["MACHINE_ID"],
        docker_daemon_id=fields["DOCKER_ID"],
    )


def validate_distinct_host_identities(identity_a: HostIdentity, identity_b: HostIdentity) -> None:
    if identity_a.machine_id == identity_b.machine_id:
        raise HarnessError(f"both endpoints report the same machine-id {identity_a.machine_id!r}; refusing a same-host proof")
    if identity_a.docker_daemon_id == identity_b.docker_daemon_id:
        raise HarnessError(f"both endpoints report the same Docker daemon id {identity_a.docker_daemon_id!r}; refusing a shared-engine proof")


def probe_host_identity(host: RemoteHost) -> HostIdentity:
    proc = host.run("probe-host-identity", ["sh", "-c", _HOST_IDENTITY_SCRIPT], timeout=60)
    return parse_host_identity(proc.stdout.decode("utf-8", errors="replace"), label=host.endpoint.label, address=host.endpoint.address)


def validate_host_tools(host: RemoteHost) -> None:
    script = 'for tool in kind kubectl helm docker; do command -v "$tool" >/dev/null 2>&1 || { echo "$tool"; exit 1; }; done'
    host.run("check-host-tools", ["sh", "-c", script], timeout=60)


def probe_repo_revision(host: RemoteHost, repo_root: str) -> str:
    proc = host.run("git-rev-parse-HEAD", ["git", "-C", repo_root, "rev-parse", "--verify", "HEAD"], timeout=60)
    revision = proc.stdout.decode("utf-8", errors="replace").strip()
    if not _COMMIT_SHA_RE.fullmatch(revision):
        raise HarnessError(f"host {host.endpoint.label} checkout revision is not a 40-character commit SHA: {revision!r}")
    return revision


def probe_repo_tree(host: RemoteHost, repo_root: str) -> str:
    proc = host.run("git-rev-parse-tree", ["git", "-C", repo_root, "rev-parse", "HEAD^{tree}"], timeout=60)
    tree = proc.stdout.decode("utf-8", errors="replace").strip()
    if not _COMMIT_SHA_RE.fullmatch(tree):
        raise HarnessError(f"host {host.endpoint.label} checkout tree is not a 40-character tree SHA: {tree!r}")
    return tree


def probe_repo_dirty(host: RemoteHost, repo_root: str) -> bool:
    proc = host.run("git-status-porcelain", ["git", "-C", repo_root, "status", "--porcelain"], timeout=60)
    return bool(proc.stdout.decode("utf-8", errors="replace").strip())


def probe_repo_source_identity(host: RemoteHost, repo_root: str) -> RepoSourceIdentity:
    revision = probe_repo_revision(host, repo_root)
    tree = probe_repo_tree(host, repo_root)
    dirty = probe_repo_dirty(host, repo_root)
    if dirty:
        raise HarnessError(f"host {host.endpoint.label} checkout is dirty; the separate-hosts proof requires a clean checkout on both hosts")
    return RepoSourceIdentity(label=host.endpoint.label, revision=revision, tree=tree, dirty=False)


def validate_matching_source_identity(identity_a: RepoSourceIdentity, identity_b: RepoSourceIdentity) -> None:
    for identity in (identity_a, identity_b):
        if identity.dirty:
            raise HarnessError(f"host {identity.label} checkout is dirty; the separate-hosts proof requires a clean checkout on both hosts")
    if identity_a.revision != identity_b.revision:
        raise HarnessError(f"host checkouts are at different revisions: a={identity_a.revision} b={identity_b.revision}; the separate-hosts proof requires the same clean checkout revision and tree on both hosts")
    if identity_a.tree != identity_b.tree:
        raise HarnessError(f"host checkouts have different tree digests: a={identity_a.tree} b={identity_b.tree}; the separate-hosts proof requires the same clean checkout revision and tree on both hosts")


def probe_image_id(host: RemoteHost, image_ref: str) -> str:
    proc = host.run("docker-image-inspect", ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], timeout=60)
    image_id = proc.stdout.decode("utf-8", errors="replace").strip()
    if not _IMAGE_ID_RE.fullmatch(image_id):
        raise HarnessError(f"host {host.endpoint.label} Docker image id for {image_ref!r} is not a sha256 digest: {image_id!r}")
    return image_id


def _kind_clusters(host: RemoteHost) -> set[str]:
    proc = host.run("kind-get-clusters", ["kind", "get", "clusters"], timeout=60)
    return {line.strip() for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()}


def preflight_remote_cluster(host: RemoteHost, cluster: str) -> None:
    if cluster in _kind_clusters(host):
        raise HarnessError(f"kind cluster {cluster!r} already exists on host {host.endpoint.label}; refusing to reuse or delete a pre-existing cluster")


def _parse_created_timestamps(output: str, cluster: str) -> list[datetime]:
    created: list[datetime] = []
    for line in output.splitlines():
        value = line.strip()
        if not value:
            continue
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise HarnessError(f"invalid container creation timestamp {value!r} for kind cluster {cluster!r}") from exc
        if timestamp.tzinfo is None:
            raise HarnessError(f"container creation timestamp {value!r} for kind cluster {cluster!r} has no timezone")
        created.append(timestamp)
    return created


def _claim_failed_create(host: RemoteHost, cluster: str, attempt_started: datetime) -> bool:
    container_ids = [
        line.strip()
        for line in host.run(
            "docker-list-kind-cluster-containers",
            ["docker", "ps", "-a", "--filter", f"label=io.x-k8s.kind.cluster={cluster}", "--format", "{{.ID}}"],
            timeout=60,
        )
        .stdout.decode("utf-8", errors="replace")
        .splitlines()
        if line.strip()
    ]
    if not container_ids:
        return False
    created = _parse_created_timestamps(
        host.run("docker-inspect-kind-cluster-containers", ["docker", "inspect", "--format", "{{.Created}}", *container_ids], timeout=60).stdout.decode("utf-8", errors="replace"),
        cluster,
    )
    if any(created_at <= attempt_started for created_at in created):
        raise HarnessError(f"kind cluster {cluster!r} on host {host.endpoint.label} has node containers at or before this create attempt; refusing to delete a foreign cluster")
    return True


def create_remote_cluster(host: RemoteHost, cluster: str, extra_ports: list[dict[str, Any]]) -> None:
    attempt_started = datetime.now(UTC)
    config = render_kind_config(HOST_WORKER_NODES, extra_port_mappings=extra_ports)
    config_path = host.write_temp_file("kind-config.yaml", config)
    try:
        host.run("kind-create-cluster", ["kind", "create", "cluster", "--name", cluster, "--config", config_path, "--wait", "180s"], timeout=300)
    except (HarnessError, OSError) as exc:
        try:
            owns_cluster = _claim_failed_create(host, cluster, attempt_started)
        except (HarnessError, OSError) as ownership_exc:
            raise HarnessError(f"kind cluster {cluster!r} ownership on host {host.endpoint.label} could not be proven after create failure; refusing to delete it: {ownership_exc}; create error: {exc}") from ownership_exc
        if owns_cluster:
            host.cluster_owned = True
        raise
    host.cluster_owned = True
    host.kube(
        "wait-nodes",
        "wait",
        "--for=condition=Ready",
        "nodes",
        "--all",
        "--timeout=120s",
        timeout=180,
    )


def teardown_remote_cluster(host: RemoteHost, cluster: str) -> str:
    if not host.cluster_owned:
        return "not-created"
    if getattr(host, "keep", False):
        return "kept"
    result = host.run("kind-delete-cluster", ["kind", "delete", "cluster", "--name", cluster], timeout=240, expected=(0, 1))
    if cluster in _kind_clusters(host):
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise HarnessError(f"kind cluster {cluster} on host {host.endpoint.label} still exists after deletion (exit {result.returncode}): {stderr}")
    return "deleted"


def teardown_hosts(hosts: dict[str, RemoteHost], clusters: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    statuses: dict[str, str] = {}
    errors: list[str] = []
    for label in ("a", "b"):
        host = hosts[label]
        try:
            statuses[label] = teardown_remote_cluster(host, clusters[label])
        except Exception as exc:
            statuses[label] = "failed"
            errors.append(host.redact(f"teardown {label} failed: {type(exc).__name__}: {exc}"))
    return statuses, errors


def create_namespace(host: RemoteHost, namespace: str) -> None:
    host.kube(f"create-namespace-{namespace}", "create", "namespace", namespace, timeout=60)


def prepare_images(
    host: RemoteHost,
    cluster: str,
    repo_root: str,
    image_tag: str,
    *,
    include_frontend: bool,
    include_dependencies: bool,
) -> tuple[str, str]:
    backend_repo = "farna-helm-runner-proof/backend"
    frontend_repo = "farna-helm-runner-proof/frontend"
    backend_ref = f"{backend_repo}:{image_tag}"
    frontend_ref = f"{frontend_repo}:{image_tag}"
    host.run(
        "docker-build-backend",
        ["docker", "build", "--platform", "linux/amd64", "--provenance=false", "--sbom=false", "-f", "backend/Dockerfile", "-t", backend_ref, "backend"],
        cwd=repo_root,
        timeout=1800,
    )
    if include_frontend:
        host.run(
            "docker-build-frontend",
            ["docker", "build", "--platform", "linux/amd64", "--provenance=false", "--sbom=false", "-f", "frontend/Dockerfile.prod", "-t", frontend_ref, "frontend"],
            cwd=repo_root,
            timeout=1200,
        )
    pulls = [DIND_PULL_REF, SOCKET_PROXY_PULL_REF, BASH_IMAGE]
    if include_dependencies:
        pulls.extend([POSTGRES_IMAGE, REDIS_IMAGE])
    for ref in pulls:
        host.run("docker-pull", ["docker", "pull", ref], timeout=900)
    host.run("docker-tag-dind", ["docker", "tag", DIND_PULL_REF, DIND_LOCAL_REF], timeout=60)
    host.run("docker-tag-socket-proxy", ["docker", "tag", SOCKET_PROXY_PULL_REF, SOCKET_PROXY_LOCAL_REF], timeout=60)
    loads = [backend_ref, DIND_LOCAL_REF, SOCKET_PROXY_LOCAL_REF]
    if include_frontend:
        loads.append(frontend_ref)
    if include_dependencies:
        loads.extend([POSTGRES_IMAGE, REDIS_IMAGE])
    for ref in loads:
        host.run("kind-load-image", ["kind", "load", "docker-image", ref, "--name", cluster], timeout=900)
    return backend_repo, frontend_repo


def apply_dependencies(host: RemoteHost, db_password: str) -> None:
    manifest = render_dependencies_manifest(APP_NAMESPACE, db_password=db_password, node_ports={"postgres": POSTGRES_NODE_PORT, "redis": REDIS_NODE_PORT})
    path = host.write_temp_file("dependencies.yaml", manifest)
    host.kube("apply-deps", "apply", "-f", path, timeout=120)
    host.kube("wait-postgres", "-n", APP_NAMESPACE, "rollout", "status", "deployment/postgres", _ROLLOUT_TIMEOUT_240S, timeout=300)
    host.kube("wait-redis", "-n", APP_NAMESPACE, "rollout", "status", "deployment/redis", _ROLLOUT_TIMEOUT_240S, timeout=300)


def _dind_pod(host: RemoteHost, dind_namespace: str, suffix: str) -> str:
    raw = host.kube_text(
        f"dind-pod-{suffix}",
        "-n",
        dind_namespace,
        "get",
        "pod",
        "-l",
        "app=docker-engine",
        "-o",
        "jsonpath={.items[0].metadata.name}",
        timeout=60,
    ).strip()
    if not raw:
        raise HarnessError(f"could not resolve the docker-engine pod in {dind_namespace} on host {host.endpoint.label}")
    return raw


def _engine_id(host: RemoteHost, dind_namespace: str, pod: str) -> str:
    raw = host.kube_text("engine-id", "-n", dind_namespace, "exec", pod, "-c", "dind", "--", "docker", "info", "--format", "{{.ID}}", timeout=60).strip()
    if not raw:
        raise HarnessError(f"docker info returned no engine ID for pod {pod} on host {host.endpoint.label}")
    return raw


def _load_workspace_image(host: RemoteHost, cluster: str, namespace: str, pod: str) -> None:
    script = f"set -o pipefail; docker save {shlex.quote(BASH_IMAGE)} | kubectl --context {shlex.quote(cluster)} -n {shlex.quote(namespace)} exec -i {shlex.quote(pod)} -c dind -- docker load"
    host.run("dind-load-workspace-image", ["bash", "-c", script], timeout=240)


def apply_dind_engine(host: RemoteHost, dind_namespace: str, app_namespace: str, *, node_port: int | None, suffix: str) -> dict[str, str]:
    manifest = render_dind_manifest(dind_namespace, app_namespace=app_namespace, node_port=node_port)
    path = host.write_temp_file(f"dind-{suffix}.yaml", manifest)
    host.kube(f"apply-dind-{suffix}", "apply", "-f", path, timeout=120)
    host.kube(f"wait-dind-{suffix}", "-n", dind_namespace, "rollout", "status", "deployment/docker-engine", _ROLLOUT_TIMEOUT_240S, timeout=300)
    pod = _dind_pod(host, dind_namespace, suffix)
    _load_workspace_image(host, host.context, dind_namespace, pod)
    host.kube(f"dind-create-workspace-network-{suffix}", "-n", dind_namespace, "exec", pod, "-c", "dind", "--", "docker", "network", "create", WORKSPACE_NETWORK, timeout=120)
    return {"namespace": dind_namespace, "pod": pod, "engine_id": _engine_id(host, dind_namespace, pod)}


def build_chart_images(backend_repo: str, frontend_repo: str, image_tag: str) -> ChartImages:
    return ChartImages(
        backend_repository=backend_repo,
        backend_tag=image_tag,
        frontend_repository=frontend_repo,
        frontend_tag=image_tag,
    )


def build_chart_secrets(tokens: ProofTokens) -> ChartSecrets:
    return ChartSecrets(
        db_password=tokens.db_password,
        secret_key=tokens.secret_key,
        fernet_key=tokens.fernet_key,
        saq_password=tokens.saq_password,
    )


def render_primary_values(plan: SeparateHostsPlan, *, images: ChartImages, secrets: ChartSecrets, admin_users: str, worker_node: str) -> str:
    return render_chart_values(
        namespace=APP_NAMESPACE,
        images=images,
        secrets=secrets,
        admin_users=admin_users,
        runner=RunnerChartOptions(
            replica_count=1,
            machine_id=MACHINE_ID,
            docker_host_override=DOCKER_HOST_PROXY,
            extra_backend_env={PEER_DOCKER_HOST_ENV: plan.peer_docker_endpoint()},
            worker_concurrency="1",
            node_selector={"kubernetes.io/hostname": worker_node},
        ),
    )


def render_secondary_values(plan: SeparateHostsPlan, *, images: ChartImages, secrets: ChartSecrets, worker_node: str) -> str:
    return render_chart_values(
        namespace=SECONDARY_NAMESPACE,
        images=images,
        secrets=secrets,
        admin_users="",
        postgres_port=POSTGRES_HOST_PORT,
        redis_port=REDIS_HOST_PORT,
        postgres_host=plan.host_a.address,
        redis_host=plan.host_a.address,
        runner=RunnerChartOptions(
            replica_count=1,
            machine_id=MACHINE_ID,
            docker_host_override=DOCKER_HOST_PROXY,
            saq_runner_only=True,
            worker_concurrency="1",
            node_selector={"kubernetes.io/hostname": worker_node},
        ),
    )


def install_release(host: RemoteHost, values_path: str, release: str, namespace: str) -> None:
    chart_dir = f"{host.endpoint.repo_root}/deploy/helm/farna-control"
    host.run(f"helm-lint-{release}", ["helm", "lint", chart_dir, "--values", values_path], timeout=120)
    host.helm(
        f"helm-install-{release}",
        "upgrade",
        "--install",
        release,
        chart_dir,
        "--namespace",
        namespace,
        "--values",
        values_path,
        "--wait",
        "--timeout",
        "15m",
        timeout=1000,
    )
    host.kube(f"wait-runner-rollout-{release}", "-n", namespace, "rollout", "status", f"deployment/{release}-saq-runner", "--timeout=180s", timeout=240)


def cluster_node_names(host: RemoteHost) -> list[str]:
    raw = host.kube_text("get-cluster-nodes", "get", "nodes", "-o", "jsonpath={.items[*].metadata.name}", timeout=60)
    return sorted(name for name in raw.split() if name)


def _pods_by_label(host: RemoteHost, namespace: str, selector: str, step: str) -> list[dict[str, Any]]:
    raw = host.kube_text(step, "-n", namespace, "get", "pods", "-l", selector, "-o", "json", timeout=60)
    payload = json.loads(raw)
    items = payload.get("items")
    if not isinstance(items, list):
        raise HarnessError(f"pods query {selector!r} on host {host.endpoint.label} returned no items list")
    return items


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


def _deployment_items(host: RemoteHost, namespace: str, release: str, step: str) -> list[dict[str, Any]]:
    raw = host.kube_text(step, "-n", namespace, "get", "deployments", "-l", f"app.kubernetes.io/instance={release}", "-o", "json", timeout=60)
    return list(json.loads(raw).get("items", []))


def _deployment_components(items: list[dict[str, Any]]) -> list[str]:
    return sorted(str(((item.get("metadata") or {}).get("labels") or {}).get("app.kubernetes.io/component") or "") for item in items)


def _deployment_names(items: list[dict[str, Any]]) -> list[str]:
    return sorted(str((item.get("metadata") or {}).get("name") or "") for item in items)


def _worker_nodes(nodes: list[str], label: str) -> list[str]:
    if len(nodes) != HOST_WORKER_NODES + 1:
        raise HarnessError(f"host {label} kind cluster expected {HOST_WORKER_NODES + 1} nodes, found {nodes}")
    workers = sorted(node for node in nodes if not node.endswith("-control-plane"))
    if len(workers) != HOST_WORKER_NODES:
        raise HarnessError(f"host {label} kind cluster expected {HOST_WORKER_NODES} worker node, found {workers}")
    return workers


def _runner_pods(host_a: RemoteHost, host_b: RemoteHost) -> tuple[dict[str, Any], dict[str, Any]]:
    primary_items = _pods_by_label(host_a, APP_NAMESPACE, f"app.kubernetes.io/instance={PRIMARY_RELEASE},app.kubernetes.io/component=saq-runner", "get-primary-runner-pods")
    secondary_items = _pods_by_label(host_b, SECONDARY_NAMESPACE, f"app.kubernetes.io/instance={SECONDARY_RELEASE},app.kubernetes.io/component=saq-runner", "get-secondary-runner-pods")
    if len(primary_items) != 1 or len(secondary_items) != 1:
        raise HarnessError(f"expected one saq-runner pod per host, found primary={len(primary_items)} secondary={len(secondary_items)}")
    primary_runner = _pod_summary(primary_items[0], "saq-runner", APP_NAMESPACE)
    secondary_runner = _pod_summary(secondary_items[0], "saq-runner", SECONDARY_NAMESPACE)
    if primary_runner["release"] != PRIMARY_RELEASE or secondary_runner["release"] != SECONDARY_RELEASE:
        raise HarnessError(f"runner pods did not map to their releases: {primary_runner['release']!r}, {secondary_runner['release']!r}")
    return primary_runner, secondary_runner


def _validate_runner_hosts(runner: dict[str, Any]) -> None:
    if runner["docker_host"] != DOCKER_HOST_PROXY:
        raise HarnessError(f"runner {runner['release']} Docker host was {runner['docker_host']!r}, expected {DOCKER_HOST_PROXY!r}")
    if runner["machine_id"] != MACHINE_ID:
        raise HarnessError(f"runner {runner['release']} machine id was {runner['machine_id']!r}, expected {MACHINE_ID!r}")


def _validate_runner_nodes(primary_runner: dict[str, Any], secondary_runner: dict[str, Any], *, worker_a: str, worker_b: str) -> None:
    if primary_runner["node"] != worker_a:
        raise HarnessError(f"primary runner node {primary_runner['node']!r} did not match host A worker {worker_a!r}")
    if secondary_runner["node"] != worker_b:
        raise HarnessError(f"secondary runner node {secondary_runner['node']!r} did not match host B worker {worker_b!r}")


def _collect_release_extras(host_a: RemoteHost, host_b: RemoteHost) -> dict[str, Any]:
    system_items = _pods_by_label(host_a, APP_NAMESPACE, f"app.kubernetes.io/instance={PRIMARY_RELEASE},app.kubernetes.io/component=saq-system", "get-system-pods")
    if len(system_items) != 1:
        raise HarnessError(f"expected exactly one primary saq-system pod, found {len(system_items)}")
    systems = [_pod_summary(system_items[0], "saq-system", APP_NAMESPACE)]
    secondary_system_items = _pods_by_label(host_b, SECONDARY_NAMESPACE, "app.kubernetes.io/component=saq-system", "get-secondary-system-pods")
    if secondary_system_items:
        raise HarnessError(f"expected no secondary saq-system pod, found {len(secondary_system_items)}")
    secondary_all = _pods_by_label(host_b, SECONDARY_NAMESPACE, f"app.kubernetes.io/instance={SECONDARY_RELEASE}", "get-secondary-pods")
    secondary_components = sorted(str(((item.get("metadata") or {}).get("labels") or {}).get("app.kubernetes.io/component") or "") for item in secondary_all)
    if secondary_components != ["saq-runner"]:
        raise HarnessError(f"secondary release pods were {secondary_components}, expected only saq-runner")
    secondary_deployments = _deployment_names(_deployment_items(host_b, SECONDARY_NAMESPACE, SECONDARY_RELEASE, "get-secondary-deployments"))
    if secondary_deployments != [SECONDARY_DEPLOYMENT]:
        raise HarnessError(f"secondary release deployments were {secondary_deployments}, expected [{SECONDARY_DEPLOYMENT!r}]")
    primary_components = _deployment_components(_deployment_items(host_a, APP_NAMESPACE, PRIMARY_RELEASE, "get-primary-deployments"))
    if primary_components != PRIMARY_DEPLOYMENT_COMPONENTS:
        raise HarnessError(f"primary release deployments were {primary_components}, expected {PRIMARY_DEPLOYMENT_COMPONENTS}")
    return {
        "system_pods": systems,
        "secondary_release_pods": secondary_components,
        "secondary_release_deployments": secondary_deployments,
        "primary_release_components": primary_components,
    }


def collect_placement(host_a: RemoteHost, host_b: RemoteHost, *, worker_a: str, worker_b: str) -> dict[str, Any]:
    primary_runner, secondary_runner = _runner_pods(host_a, host_b)
    for runner in (primary_runner, secondary_runner):
        _validate_runner_hosts(runner)
    _validate_runner_nodes(primary_runner, secondary_runner, worker_a=worker_a, worker_b=worker_b)
    extras = _collect_release_extras(host_a, host_b)
    return {
        "runner_pods": {PRIMARY_RELEASE: primary_runner["name"], SECONDARY_RELEASE: secondary_runner["name"]},
        "runner_pod_nodes": {"a": primary_runner["node"], "b": secondary_runner["node"]},
        "runner_namespaces": {PRIMARY_RELEASE: APP_NAMESPACE, SECONDARY_RELEASE: SECONDARY_NAMESPACE},
        "runner_docker_hosts": {PRIMARY_RELEASE: DOCKER_HOST_PROXY, SECONDARY_RELEASE: DOCKER_HOST_PROXY},
        "runner_machine_ids": {PRIMARY_RELEASE: MACHINE_ID, SECONDARY_RELEASE: MACHINE_ID},
        "runner_hosts_by_release": {PRIMARY_RELEASE: "a", SECONDARY_RELEASE: "b"},
        **extras,
    }


def _evidence_from_stdout(proc: subprocess.CompletedProcess[bytes], prefix: str, label: str) -> dict[str, Any]:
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


def _engine_probe(host: RemoteHost, pod: str, *, namespace: str, expected_host: str, expected_engine_id: str, suffix: str) -> dict[str, Any]:
    proc = host.run_in_pod(f"engine-probe-{suffix}", pod, "saq-runner", ["engine-probe", "{}"], timeout=120, namespace=namespace)
    evidence = _evidence_from_stdout(proc, ENGINE_PROBE_EVIDENCE_PREFIX, f"engine probe {suffix}")
    if evidence.get("docker_host") != expected_host:
        raise HarnessError(f"engine probe {suffix} reported docker_host {evidence.get('docker_host')!r}, expected {expected_host!r}")
    if evidence.get("engine_id") != expected_engine_id:
        raise HarnessError(f"engine probe {suffix} reported engine_id {evidence.get('engine_id')!r}, expected {expected_engine_id!r}")
    return evidence


def _backend_pod(host: RemoteHost) -> str:
    raw = host.kube_text(
        "get-backend-pod",
        "-n",
        APP_NAMESPACE,
        "get",
        "pods",
        "-l",
        f"app.kubernetes.io/instance={PRIMARY_RELEASE},app.kubernetes.io/component=backend",
        "-o",
        "jsonpath={.items[0].metadata.name}",
        timeout=60,
    ).strip()
    if not raw:
        raise HarnessError("could not resolve the primary backend pod")
    return raw


def _inject_orphan(host: RemoteHost, runner_pod: str, *, namespace: str, suffix: str) -> dict[str, Any]:
    payload = {
        "orphan_run_id": str(uuid.uuid4()),
        "foreign_run_id": str(uuid.uuid4()),
        "foreign_machine_id": FOREIGN_MACHINE_ID,
        "created_at_epoch": int(time.time()) - ORPHAN_AGE_SECONDS,
    }
    proc = host.run_in_pod(f"inject-orphan-{suffix}", runner_pod, "saq-runner", ["orphan-inject", json.dumps(payload)], timeout=180, namespace=namespace)
    return _evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, f"{suffix} orphan injection")


def _observe_orphan(host: RemoteHost, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "orphan_container_id": injected["orphan_container_id"],
        "foreign_container_id": injected["foreign_container_id"],
        "orphan_run_id": injected["orphan_run_id"],
        "foreign_run_id": injected["foreign_run_id"],
        "not_before_epoch": float(injected["injected_at_epoch"]),
        "deadline_seconds": ORPHAN_OBSERVE_DEADLINE_SECONDS,
    }
    proc = host.run_in_pod("observe-orphan-recovery", backend_pod, "backend", ["orphan-observe", json.dumps(payload)], namespace=APP_NAMESPACE, timeout=int(ORPHAN_OBSERVE_DEADLINE_SECONDS) + 60, expected=(0, 1))
    observed = _evidence_from_stdout(proc, ORPHAN_EVIDENCE_PREFIX, "orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_orphan_evidence(evidence)
    return evidence


def _observe_peer_orphans(host: RemoteHost, backend_pod: str, injected: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "peer_orphan_container_id": injected["orphan_container_id"],
        "peer_foreign_container_id": injected["foreign_container_id"],
        "peer_orphan_run_id": injected["orphan_run_id"],
        "peer_foreign_run_id": injected["foreign_run_id"],
    }
    proc = host.run_in_pod("observe-peer-orphans", backend_pod, "backend", ["peer-observe", json.dumps(payload)], namespace=APP_NAMESPACE, timeout=180, expected=(0, 1))
    observed = _evidence_from_stdout(proc, PEER_ORPHAN_EVIDENCE_PREFIX, "peer orphan observation")
    evidence = {**injected, **observed, "expected_machine_id": MACHINE_ID}
    validate_peer_orphan_evidence(evidence)
    return evidence


def _cleanup_engine_containers(host: RemoteHost, namespace: str, pod: str, container_ids: tuple[str, ...]) -> str | None:
    ids = [container_id for container_id in container_ids if container_id]
    if not ids or not pod:
        return None
    try:
        host.kube("cleanup-engine-containers", "-n", namespace, "exec", pod, "-c", "dind", "--", "docker", "rm", "-f", *ids, timeout=60, expected=(0, 1))
    except Exception as exc:
        message = host.redact(f"cleanup engine containers on {namespace}/{pod} failed: {type(exc).__name__}: {exc}")
        print(f"warning: {message}", file=sys.stderr)
        return message
    return None


def run_orphan_suite(hosts: dict[str, RemoteHost], backend_pod: str, runner_a_pod: str, runner_b_pod: str, dind_pods: dict[str, dict[str, str]], cleanup_targets: list[CleanupTarget]) -> dict[str, Any]:
    peer_injected = _inject_orphan(hosts["b"], runner_b_pod, namespace=SECONDARY_NAMESPACE, suffix="peer")
    cleanup_targets.append(CleanupTarget("b", str(dind_pods["b"]["namespace"]), str(dind_pods["b"]["pod"]), (str(peer_injected["orphan_container_id"]), str(peer_injected["foreign_container_id"]))))
    injected_a = _inject_orphan(hosts["a"], runner_a_pod, namespace=APP_NAMESPACE, suffix="engine-a")
    cleanup_targets.append(CleanupTarget("a", str(dind_pods["a"]["namespace"]), str(dind_pods["a"]["pod"]), (str(injected_a["orphan_container_id"]), str(injected_a["foreign_container_id"]))))
    evidence_a = _observe_orphan(hosts["a"], backend_pod, injected_a)
    evidence_peer = _observe_peer_orphans(hosts["a"], backend_pod, peer_injected)
    return {"engine_a": evidence_a, "peer_engine_b": evidence_peer}


def _host_evidence(plan: SeparateHostsPlan, identity: HostIdentity, label: str) -> dict[str, Any]:
    endpoint = plan.host_a if label == "a" else plan.host_b
    cluster = plan.cluster_a if label == "a" else plan.cluster_b
    return {
        "label": label,
        "address": endpoint.address,
        "endpoint": endpoint.target,
        "hostname": identity.hostname,
        "machine_id": identity.machine_id,
        "docker_daemon_id": identity.docker_daemon_id,
        "cluster": cluster,
        "repo_root": endpoint.repo_root,
    }


def _validate_host_address(label: str, address: Any) -> None:
    parsed_address = _parse_ip_literal(str(address))
    if parsed_address is None:
        raise EvidenceError(f"host {label} advertised address is not an IP literal: {address!r}")
    if str(parsed_address) != str(address):
        raise EvidenceError(f"host {label} advertised address is not canonical: {address!r}")
    if _address_is_loopback_or_unspecified(parsed_address):
        raise EvidenceError("a host advertised address is loopback")


def _validate_host_entry(label: str, entry: Any, cluster: Any) -> None:
    if not isinstance(entry, dict):
        raise EvidenceError(f"host {label} evidence is not an object")
    if entry.get("label") != label:
        raise EvidenceError(f"host {label} evidence label was {entry.get('label')!r}")
    for key in ("endpoint", "address", "hostname", "machine_id", "docker_daemon_id", "cluster", "repo_root"):
        if not entry.get(key):
            raise EvidenceError(f"host {label} evidence is missing {key}")
    if entry["cluster"] != cluster:
        raise EvidenceError(f"host {label} cluster was {entry['cluster']!r}, expected {cluster!r}")
    _validate_host_address(label, entry["address"])


def _validate_distinct_host_entries(matrix: dict[str, Any], hosts: dict[str, Any]) -> None:
    if hosts["a"]["endpoint"] == hosts["b"]["endpoint"]:
        raise EvidenceError("both host endpoints are identical")
    if hosts["a"]["address"] == hosts["b"]["address"]:
        raise EvidenceError("both hosts share one advertised address")
    if hosts["a"]["machine_id"] == hosts["b"]["machine_id"]:
        raise EvidenceError("both hosts report the same machine-id")
    if hosts["a"]["docker_daemon_id"] == hosts["b"]["docker_daemon_id"]:
        raise EvidenceError("both hosts report the same Docker daemon id")
    if matrix.get("host_identities_distinct") is not True:
        raise EvidenceError("host_identities_distinct is not true")


def _validate_host_entries(matrix: dict[str, Any]) -> dict[str, Any]:
    hosts = matrix.get("hosts")
    if not isinstance(hosts, dict) or set(hosts) != {"a", "b"}:
        raise EvidenceError(f"hosts evidence is missing a/b: {hosts!r}")
    clusters = {"a": matrix.get("cluster_a"), "b": matrix.get("cluster_b")}
    if not clusters["a"] or not clusters["b"]:
        raise EvidenceError("cluster_a and cluster_b must be named")
    if clusters["a"] == clusters["b"]:
        raise EvidenceError("cluster_a and cluster_b must be distinct")
    for label in ("a", "b"):
        _validate_host_entry(label, hosts[label], clusters[label])
    _validate_distinct_host_entries(matrix, hosts)
    return hosts


def _validate_sha_map(matrix: dict[str, Any], key: str, description: str) -> dict[str, str]:
    values = matrix.get(key)
    if not isinstance(values, dict) or set(values) != {"a", "b"}:
        raise EvidenceError(f"{key} is invalid: {values!r}")
    for label in ("a", "b"):
        value = values[label]
        if not isinstance(value, str) or not _COMMIT_SHA_RE.fullmatch(value):
            raise EvidenceError(f"{key}.{label} is not a 40-character {description} SHA: {value!r}")
    return values


def _validate_matching_host_map(matrix: dict[str, Any], key: str, description: str, difference_label: str) -> None:
    values = _validate_sha_map(matrix, key, description)
    if values["a"] != values["b"]:
        raise EvidenceError(f"host checkout {difference_label} differ: a={values['a']!r} b={values['b']!r}")


def _validate_git_dirty(matrix: dict[str, Any]) -> None:
    dirty = matrix.get("git_dirty")
    if not isinstance(dirty, dict) or set(dirty) != {"a", "b"}:
        raise EvidenceError(f"git_dirty is invalid: {dirty!r}")
    for label in ("a", "b"):
        value = dirty[label]
        if value is not False:
            if value is True:
                raise EvidenceError(f"host {label} checkout was dirty")
            raise EvidenceError(f"git_dirty.{label} is not a boolean: {value!r}")


def _validate_image_ids(matrix: dict[str, Any]) -> None:
    image_ids = matrix.get("image_ids")
    if not isinstance(image_ids, dict) or set(image_ids) != {"a", "b"}:
        raise EvidenceError(f"image_ids is invalid: {image_ids!r}")
    for label in ("a", "b"):
        entry = image_ids[label]
        if not isinstance(entry, dict) or set(entry) != {"backend", "frontend"}:
            raise EvidenceError(f"image_ids.{label} is invalid: {entry!r}")
        for component in ("backend", "frontend"):
            value = entry[component]
            if not isinstance(value, str) or not _IMAGE_ID_RE.fullmatch(value):
                raise EvidenceError(f"image_ids.{label}.{component} is not a sha256 image id: {value!r}")


def _validate_cross_host_identity(matrix: dict[str, Any]) -> None:
    _validate_matching_host_map(matrix, "git_revisions", "commit", "revisions")
    _validate_matching_host_map(matrix, "git_trees", "tree", "trees")
    _validate_git_dirty(matrix)
    _validate_image_ids(matrix)


def _validate_engine_ids(matrix: dict[str, Any]) -> dict[str, str]:
    engine_ids = matrix.get("engine_ids")
    if not isinstance(engine_ids, dict) or set(engine_ids) != {"a", "b"}:
        raise EvidenceError(f"engine_ids is invalid: {engine_ids!r}")
    if not engine_ids["a"] or not engine_ids["b"]:
        raise EvidenceError("engine_ids must be non-empty")
    if engine_ids["a"] == engine_ids["b"]:
        raise EvidenceError("both engines report the same engine id")
    return engine_ids


def _validate_engine_placement_entry(label: str, entry: Any, cluster: Any, engine_id: str) -> None:
    if not isinstance(entry, dict):
        raise EvidenceError(f"engine_placement.{label} is not an object")
    if entry.get("host") != label:
        raise EvidenceError(f"engine_placement.{label} host was {entry.get('host')!r}")
    if entry.get("cluster") != cluster:
        raise EvidenceError(f"engine_placement.{label} cluster was {entry.get('cluster')!r}")
    if entry.get("engine_id") != engine_id:
        raise EvidenceError(f"engine_placement.{label} engine id does not match the observed engine id")
    if entry.get("proxy_endpoint") != DOCKER_HOST_PROXY:
        raise EvidenceError(f"engine_placement.{label} proxy endpoint was {entry.get('proxy_endpoint')!r}")


def _validate_engine_placement_entries(matrix: dict[str, Any], engine_ids: dict[str, str]) -> None:
    placement_engine = matrix.get("engine_placement")
    if not isinstance(placement_engine, dict) or set(placement_engine) != {"a", "b"}:
        raise EvidenceError(f"engine_placement is invalid: {placement_engine!r}")
    expected_clusters = {"a": matrix["cluster_a"], "b": matrix["cluster_b"]}
    for label in ("a", "b"):
        _validate_engine_placement_entry(label, placement_engine[label], expected_clusters[label], engine_ids[label])


def _validate_runner_engine_probes(matrix: dict[str, Any], engine_ids: dict[str, str]) -> None:
    probes = matrix.get("runner_engine_probes")
    if not isinstance(probes, dict) or set(probes) != {"a", "b"}:
        raise EvidenceError(f"runner_engine_probes is invalid: {probes!r}")
    for label in ("a", "b"):
        probe = probes[label]
        if probe.get("docker_host") != DOCKER_HOST_PROXY:
            raise EvidenceError(f"runner probe {label} docker_host was {probe.get('docker_host')!r}")
        if probe.get("engine_id") != engine_ids[label]:
            raise EvidenceError(f"runner probe {label} engine id does not match host {label}'s engine")


def _validate_engine_placement(matrix: dict[str, Any]) -> dict[str, Any]:
    engine_ids = _validate_engine_ids(matrix)
    _validate_engine_placement_entries(matrix, engine_ids)
    _validate_runner_engine_probes(matrix, engine_ids)
    return engine_ids


def _validate_runner_placement(matrix: dict[str, Any]) -> None:
    if matrix.get("runner_hosts_by_release") != {PRIMARY_RELEASE: "a", SECONDARY_RELEASE: "b"}:
        raise EvidenceError(f"runner host mapping was {matrix.get('runner_hosts_by_release')!r}")
    if matrix.get("runner_machine_ids") != {PRIMARY_RELEASE: MACHINE_ID, SECONDARY_RELEASE: MACHINE_ID}:
        raise EvidenceError(f"runner machine ids were {matrix.get('runner_machine_ids')!r}")
    if matrix.get("runner_docker_hosts") != {PRIMARY_RELEASE: DOCKER_HOST_PROXY, SECONDARY_RELEASE: DOCKER_HOST_PROXY}:
        raise EvidenceError(f"runner Docker hosts were {matrix.get('runner_docker_hosts')!r}")
    if matrix.get("secondary_release_pods") != ["saq-runner"]:
        raise EvidenceError(f"secondary release pods were {matrix.get('secondary_release_pods')!r}")
    if matrix.get("secondary_release_deployments") != [SECONDARY_DEPLOYMENT]:
        raise EvidenceError(f"secondary release deployments were {matrix.get('secondary_release_deployments')!r}")
    if matrix.get("primary_release_components") != PRIMARY_DEPLOYMENT_COMPONENTS:
        raise EvidenceError(f"primary release components were {matrix.get('primary_release_components')!r}")
    runner_pods = matrix.get("runner_pods")
    if not isinstance(runner_pods, dict) or set(runner_pods) != {PRIMARY_RELEASE, SECONDARY_RELEASE}:
        raise EvidenceError(f"runner_pods is invalid: {runner_pods!r}")
    if not runner_pods[PRIMARY_RELEASE] or not runner_pods[SECONDARY_RELEASE]:
        raise EvidenceError("runner pod names must be recorded")
    cluster_nodes = matrix.get("cluster_nodes")
    expected_cluster_nodes = {
        "a": sorted([f"{matrix['cluster_a']}-control-plane", f"{matrix['cluster_a']}-worker"]),
        "b": sorted([f"{matrix['cluster_b']}-control-plane", f"{matrix['cluster_b']}-worker"]),
    }
    if cluster_nodes != expected_cluster_nodes:
        raise EvidenceError(f"cluster_nodes was {cluster_nodes!r}, expected {expected_cluster_nodes!r}")
    expected_worker_nodes = {"a": [f"{matrix['cluster_a']}-worker"], "b": [f"{matrix['cluster_b']}-worker"]}
    if matrix.get("worker_nodes") != expected_worker_nodes:
        raise EvidenceError(f"worker_nodes was {matrix.get('worker_nodes')!r}, expected {expected_worker_nodes!r}")
    expected_runner_nodes = {"a": expected_worker_nodes["a"][0], "b": expected_worker_nodes["b"][0]}
    if matrix.get("runner_pod_nodes") != expected_runner_nodes:
        raise EvidenceError(f"runner_pod_nodes was {matrix.get('runner_pod_nodes')!r}, expected {expected_runner_nodes!r}")


def _validate_driver_and_orphans(matrix: dict[str, Any]) -> None:
    hosts = matrix["hosts"]
    expected_shared = {
        "postgres": _format_host_port(str(hosts["a"]["address"]), POSTGRES_HOST_PORT),
        "redis": _format_host_port(str(hosts["a"]["address"]), REDIS_HOST_PORT),
    }
    if matrix.get("shared_dependency_endpoints") != expected_shared:
        raise EvidenceError(f"shared_dependency_endpoints was {matrix.get('shared_dependency_endpoints')!r}, expected {expected_shared!r}")
    expected_peer = f"tcp://{_format_host_port(str(hosts['b']['address']), PEER_PROXY_HOST_PORT)}"
    if matrix.get("peer_docker_endpoint") != expected_peer:
        raise EvidenceError(f"peer_docker_endpoint was {matrix.get('peer_docker_endpoint')!r}, expected {expected_peer!r}")
    if _is_loopback_literal(str(hosts["b"]["address"])):
        raise EvidenceError("peer host advertised address is loopback")
    driver_evidence = matrix.get("evidence")
    if not isinstance(driver_evidence, dict):
        raise EvidenceError("driver evidence is missing")
    validate_distinct_engines_evidence(driver_evidence)
    expected_endpoints = {"a": DOCKER_HOST_PROXY, "b": expected_peer}
    if driver_evidence.get("engine_endpoints") != expected_endpoints:
        raise EvidenceError(f"driver engine endpoints were {driver_evidence.get('engine_endpoints')!r}, expected {expected_endpoints!r}")
    orphan_recovery = matrix.get("orphan_recovery")
    if not isinstance(orphan_recovery, dict):
        raise EvidenceError("orphan_recovery is missing")
    validate_orphan_evidence(orphan_recovery.get("engine_a"))
    validate_peer_orphan_evidence(orphan_recovery.get("peer_engine_b"))
    keep = matrix.get("keep", False)
    if not isinstance(keep, bool):
        raise EvidenceError(f"keep was {keep!r}, expected a boolean")
    expected_teardown = "kept" if keep else "deleted"
    if matrix.get("teardown") != {"a": expected_teardown, "b": expected_teardown}:
        raise EvidenceError(f"teardown was {matrix.get('teardown')!r}, expected both clusters {expected_teardown}")


def validate_separate_hosts_evidence(matrix: dict[str, Any]) -> None:
    if matrix.get("shape") != SHAPE:
        raise EvidenceError(f"shape was {matrix.get('shape')!r}, expected {SHAPE!r}")
    if matrix.get("mode") != MODE:
        raise EvidenceError(f"mode was {matrix.get('mode')!r}, expected {MODE!r}")
    if matrix.get("passed") is not True:
        raise EvidenceError(f"matrix did not pass: {matrix.get('error')!r}")
    _validate_host_entries(matrix)
    _validate_cross_host_identity(matrix)
    _validate_engine_placement(matrix)
    _validate_runner_placement(matrix)
    _validate_driver_and_orphans(matrix)


def _write_separate_evidence(evidence_dir: Path, matrix: dict[str, Any], hosts: dict[str, RemoteHost]) -> None:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    redacted = dict(matrix)
    if redacted.get("error"):
        redacted["error"] = hosts["a"].redact(str(redacted["error"]))
    (evidence_dir / "matrix.json").write_text(json.dumps(redacted, indent=2, sort_keys=True, default=list), encoding="utf-8")
    steps = [step for label in ("a", "b") for step in hosts[label].steps]
    (evidence_dir / "commands.jsonl").write_text("\n".join(json.dumps(step, sort_keys=True) for step in steps) + "\n", encoding="utf-8")
    lines = [
        f"shape: {matrix.get('shape')}",
        f"mode: {matrix.get('mode')}",
        f"passed: {matrix.get('passed', False)}",
        f"elapsed_seconds: {matrix.get('elapsed_seconds')}",
        f"teardown: {json.dumps(matrix.get('teardown'), sort_keys=True)}",
    ]
    report_keys = ("hosts", "git_revisions", "git_trees", "git_dirty", "image_ids", "engine_ids", "engine_placement", "runner_engine_probes", "runner_hosts_by_release", "runner_pod_nodes", "cluster_nodes", "worker_nodes", "peer_docker_endpoint", "shared_dependency_endpoints", "orphan_recovery")
    lines.extend(f"{key}: {json.dumps(matrix[key], sort_keys=True, default=list)}" for key in report_keys if key in matrix)
    if matrix.get("error"):
        lines.append(f"error: {matrix['error']}")
    (evidence_dir / "report.txt").write_text(hosts["a"].redact("\n".join(lines)) + "\n", encoding="utf-8")


def _collect_host_diagnostics(host: RemoteHost, namespaces: list[str]) -> str:
    parts: list[str] = []
    for namespace in namespaces:
        for name, args in (
            ("pods", ["-n", namespace, "get", "pods", "-o", "wide"]),
            ("events", ["-n", namespace, "get", "events", "--sort-by=.lastTimestamp"]),
            ("logs", ["-n", namespace, "logs", "-l", "app.kubernetes.io/component=saq-runner", "--tail=200", "--prefix"]),
        ):
            try:
                output = host.kube_text(f"diagnostic-{name}-{namespace}", *args, timeout=30).strip()
            except Exception as exc:
                output = f"<diagnostic {name} {namespace} failed: {exc}>"
            parts.append(f"=== {host.endpoint.label} {namespace} {name} ===\n{output}")
    return host.redact("\n\n".join(parts))


def _cleanup_targets(hosts: dict[str, RemoteHost], targets: list[CleanupTarget]) -> list[str]:
    errors: list[str] = []
    for target in targets:
        error = _cleanup_engine_containers(hosts[target.host_label], target.namespace, target.pod, target.container_ids)
        if error:
            errors.append(error)
    return errors


def _finalize_separate_hosts(
    hosts: dict[str, RemoteHost],
    clusters: dict[str, str],
    matrix: dict[str, Any],
    evidence_dir: Path,
    *,
    cleanup_targets: list[CleanupTarget],
    started: float,
) -> None:
    cleanup_errors = _cleanup_targets(hosts, cleanup_targets)
    temp_errors = [error for label in ("a", "b") if (error := hosts[label].remove_temp_files())]
    teardown_status, teardown_errors = teardown_hosts(hosts, clusters)
    errors = cleanup_errors + temp_errors + teardown_errors
    if errors:
        matrix["passed"] = False
        existing_error = matrix.get("error")
        combined = "; ".join(errors)
        matrix["error"] = f"{existing_error}; {combined}" if existing_error else combined
    matrix["teardown"] = teardown_status
    if matrix.get("passed") is True:
        try:
            validate_separate_hosts_evidence(matrix)
        except EvidenceError as exc:
            matrix["passed"] = False
            matrix["error"] = hosts["a"].redact(f"evidence validation failed: {exc}")
    matrix["elapsed_seconds"] = round(time.monotonic() - started, 3)
    matrix["host"] = f"{platform.node()} ({platform.platform()})"
    _write_separate_evidence(evidence_dir, matrix, hosts)
    print((evidence_dir / "report.txt").read_text(encoding="utf-8"), flush=True)
    if matrix.get("error"):
        print(f"helm runner separate-host proof failed: {hosts['a'].redact(str(matrix['error']))}", file=sys.stderr)


def _generate_tokens() -> ProofTokens:
    return ProofTokens(
        db_password=_prefixed_uuid("proof-db-"),
        secret_key=uuid.uuid4().hex + uuid.uuid4().hex,
        fernet_key=base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
        saq_password=uuid.uuid4().hex,
        admin_password=_prefixed_uuid("Proof-"),
    )


def _run_proof_phases(
    hosts: dict[str, RemoteHost],
    plan: SeparateHostsPlan,
    matrix: dict[str, Any],
    cleanup_targets: list[CleanupTarget],
) -> None:
    tokens = _generate_tokens()
    for host in hosts.values():
        host.redactions.update(tokens.redactions())
    image_tag = f"separate-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    identity_a = probe_host_identity(hosts["a"])
    identity_b = probe_host_identity(hosts["b"])
    validate_distinct_host_identities(identity_a, identity_b)
    validate_host_tools(hosts["a"])
    validate_host_tools(hosts["b"])
    preflight_remote_cluster(hosts["a"], plan.cluster_a)
    preflight_remote_cluster(hosts["b"], plan.cluster_b)
    repo_a, repo_b = hosts["a"].endpoint.repo_root, hosts["b"].endpoint.repo_root
    source_a = probe_repo_source_identity(hosts["a"], repo_a)
    source_b = probe_repo_source_identity(hosts["b"], repo_b)
    validate_matching_source_identity(source_a, source_b)
    matrix["git_revisions"] = {"a": source_a.revision, "b": source_b.revision}
    matrix["git_trees"] = {"a": source_a.tree, "b": source_b.tree}
    matrix["git_dirty"] = {"a": source_a.dirty, "b": source_b.dirty}
    matrix.update(
        {
            "hosts": {"a": _host_evidence(plan, identity_a, "a"), "b": _host_evidence(plan, identity_b, "b")},
            "host_identities_distinct": True,
            "cluster_a": plan.cluster_a,
            "cluster_b": plan.cluster_b,
        }
    )
    create_remote_cluster(hosts["a"], plan.cluster_a, plan.host_a_extra_ports())
    create_remote_cluster(hosts["b"], plan.cluster_b, plan.host_b_extra_ports())
    create_namespace(hosts["a"], APP_NAMESPACE)
    create_namespace(hosts["a"], DIND_NAMESPACE_A)
    create_namespace(hosts["b"], SECONDARY_NAMESPACE)
    create_namespace(hosts["b"], DIND_NAMESPACE_B)
    backend_a, frontend_a = prepare_images(hosts["a"], plan.cluster_a, repo_a, image_tag, include_frontend=True, include_dependencies=True)
    backend_b, frontend_b = prepare_images(hosts["b"], plan.cluster_b, repo_b, image_tag, include_frontend=True, include_dependencies=False)
    image_ids = {
        "a": {
            "backend": probe_image_id(hosts["a"], f"{backend_a}:{image_tag}"),
            "frontend": probe_image_id(hosts["a"], f"{frontend_a}:{image_tag}"),
        },
        "b": {
            "backend": probe_image_id(hosts["b"], f"{backend_b}:{image_tag}"),
            "frontend": probe_image_id(hosts["b"], f"{frontend_b}:{image_tag}"),
        },
    }
    matrix["image_ids"] = image_ids
    apply_dependencies(hosts["a"], tokens.db_password)
    engine_a = apply_dind_engine(hosts["a"], DIND_NAMESPACE_A, APP_NAMESPACE, node_port=None, suffix="a")
    engine_b = apply_dind_engine(hosts["b"], DIND_NAMESPACE_B, SECONDARY_NAMESPACE, node_port=PEER_PROXY_NODE_PORT, suffix="b")
    if engine_a["engine_id"] == engine_b["engine_id"]:
        raise HarnessError(f"both hosts reported the same Docker engine ID {engine_a['engine_id']!r}")
    nodes_a = cluster_node_names(hosts["a"])
    nodes_b = cluster_node_names(hosts["b"])
    worker_a = _worker_nodes(nodes_a, "a")[0]
    worker_b = _worker_nodes(nodes_b, "b")[0]
    images = build_chart_images(backend_a, frontend_a, image_tag)
    secrets = build_chart_secrets(tokens)
    primary_values = hosts["a"].write_temp_file("primary-values.yaml", render_primary_values(plan, images=images, secrets=secrets, admin_users=f"admin@proof.test:{tokens.admin_password}", worker_node=worker_a))
    secondary_values = hosts["b"].write_temp_file("secondary-values.yaml", render_secondary_values(plan, images=images, secrets=secrets, worker_node=worker_b))
    install_release(hosts["a"], primary_values, PRIMARY_RELEASE, APP_NAMESPACE)
    install_release(hosts["b"], secondary_values, SECONDARY_RELEASE, SECONDARY_NAMESPACE)
    placement = collect_placement(hosts["a"], hosts["b"], worker_a=worker_a, worker_b=worker_b)
    runner_a_pod = str(placement["runner_pods"][PRIMARY_RELEASE])
    runner_b_pod = str(placement["runner_pods"][SECONDARY_RELEASE])
    probe_a = _engine_probe(hosts["a"], runner_a_pod, namespace=APP_NAMESPACE, expected_host=DOCKER_HOST_PROXY, expected_engine_id=engine_a["engine_id"], suffix="a")
    probe_b = _engine_probe(hosts["b"], runner_b_pod, namespace=SECONDARY_NAMESPACE, expected_host=DOCKER_HOST_PROXY, expected_engine_id=engine_b["engine_id"], suffix="b")
    backend_pod = _backend_pod(hosts["a"])
    proc = hosts["a"].run_in_pod("run-separate-hosts-driver", backend_pod, "backend", ["distinct-engines"], namespace=APP_NAMESPACE, timeout=600)
    driver_evidence = _evidence_from_stdout(proc, EVIDENCE_PREFIX, "separate-hosts driver")
    validate_distinct_engines_evidence(driver_evidence)
    expected_endpoints = {"a": DOCKER_HOST_PROXY, "b": plan.peer_docker_endpoint()}
    if driver_evidence.get("engine_endpoints") != expected_endpoints:
        raise HarnessError(f"driver engine endpoints were {driver_evidence.get('engine_endpoints')!r}, expected {expected_endpoints!r}")
    orphan_recovery = run_orphan_suite(hosts, backend_pod, runner_a_pod, runner_b_pod, {"a": engine_a, "b": engine_b}, cleanup_targets)
    matrix.update(
        {
            "engine_ids": {"a": engine_a["engine_id"], "b": engine_b["engine_id"]},
            "engine_placement": {
                "a": {"host": "a", "cluster": plan.cluster_a, "engine_id": engine_a["engine_id"], "proxy_endpoint": DOCKER_HOST_PROXY},
                "b": {"host": "b", "cluster": plan.cluster_b, "engine_id": engine_b["engine_id"], "proxy_endpoint": DOCKER_HOST_PROXY},
            },
            "runner_engine_probes": {"a": probe_a, "b": probe_b},
            "peer_docker_endpoint": plan.peer_docker_endpoint(),
            "shared_dependency_endpoints": {"postgres": plan.postgres_endpoint(), "redis": plan.redis_endpoint()},
            "cluster_nodes": {"a": nodes_a, "b": nodes_b},
            "worker_nodes": {"a": [worker_a], "b": [worker_b]},
            "evidence": driver_evidence,
            "orphan_recovery": orphan_recovery,
            "passed": True,
            **placement,
        }
    )


def run_separate_hosts(args: Any) -> int:
    evidence_dir = args.evidence_dir.resolve()
    started = time.monotonic()
    keep = bool(getattr(args, "keep", False))
    matrix: dict[str, Any] = {"shape": SHAPE, "mode": MODE, "keep": keep}
    try:
        host_a_endpoint = build_host_endpoint("a", args.host_a, ssh_port=args.host_a_ssh_port, address=args.host_a_address, repo_root=args.host_a_repo)
        host_b_endpoint = build_host_endpoint("b", args.host_b, ssh_port=args.host_b_ssh_port, address=args.host_b_address, repo_root=args.host_b_repo)
        plan = build_separate_hosts_plan(host_a_endpoint, host_b_endpoint, args.cluster_name)
    except (HarnessError, OSError) as exc:
        print(f"helm runner separate-host proof could not start: {exc}", file=sys.stderr)
        return 1
    evidence_dir.mkdir(parents=True, exist_ok=True)
    hosts = {
        "a": RemoteHost(endpoint=host_a_endpoint, context=f"kind-{plan.cluster_a}", timeout=args.timeout, keep=keep),
        "b": RemoteHost(endpoint=host_b_endpoint, context=f"kind-{plan.cluster_b}", timeout=args.timeout, keep=keep),
    }
    clusters = {"a": plan.cluster_a, "b": plan.cluster_b}
    cleanup_targets: list[CleanupTarget] = []
    try:
        _run_proof_phases(hosts, plan, matrix, cleanup_targets)
    except (HarnessError, EvidenceError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        matrix["passed"] = False
        matrix["error"] = hosts["a"].redact(f"{type(exc).__name__}: {exc}")
        diagnostics = [_collect_host_diagnostics(hosts[label], [APP_NAMESPACE, DIND_NAMESPACE_A] if label == "a" else [SECONDARY_NAMESPACE, DIND_NAMESPACE_B]) for label in ("a", "b") if hosts[label].cluster_owned]
        if diagnostics:
            (evidence_dir / "diagnostics.txt").write_text("\n\n".join(diagnostics), encoding="utf-8")
    finally:
        _finalize_separate_hosts(hosts, clusters, matrix, evidence_dir, cleanup_targets=cleanup_targets, started=started)
    return 0 if matrix.get("passed") else 1
