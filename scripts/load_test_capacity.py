#!/usr/bin/env python3
"""Measure API capacity of the real backend + Postgres across two and one replicas.

The harness starts an ephemeral Docker Compose stack on loopback ports:

  postgres:16-alpine, redis:8-alpine,
  backend-a / backend-b (the image built from ``backend/``),
  saq-runner / saq-system (the shipped workers),
  an nginx load balancer (two round-robin upstreams, then one).

It seeds state through the real REST API (admin login, a local environment
profile, a schema, pipelines, a manual-node graph, an operator API key, and
runs), then sends a fixed-rate workload and a closed-loop saturation sweep at
both replica counts against the runs list and the pipelines list. Latency
percentiles, error rate, upstream distribution, per-container CPU/memory and
Postgres connection counts are recorded. The stack is torn down in a
``finally`` block.

Run from the repository root (uses httpx, already a project dependency)::

    uv run --no-project --with httpx python scripts/load_test_capacity.py \
        --output capacity-report.json

The defaults are the documented protocol: admin JWT credential, 10 req/s at
concurrency 10 for 30s, then an 8s closed-loop sweep at concurrency
1,2,4,8,16,32,64,96,128,192, on two replicas and then one. Pass
``--auth-mode api-key`` to measure the operator API-key path instead.

The client never prints credentials; the generated Compose file contains
ephemeral per-run secrets and is deleted after teardown unless
``--keep-stack`` is passed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import platform
import re
import secrets
import shutil
import socket
import statistics
import subprocess  # nosec B404 - fixed docker argv lists, no shell
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

RUNS_ENDPOINT = "/api/v1/runs?page_size=20"
PIPELINES_ENDPOINT = "/api/v1/pipelines?page_size=20"
# Every fifth request hits the pipelines list; the rest hit the heavier runs list.
PIPELINES_EVERY_N = 5
APPLICATION_JSON = "application/json"
SERVICE_HEALTHY = "        condition: service_healthy"
IMAGE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")

POOL_SIZE_PER_REPLICA = 20
MAX_OVERFLOW_PER_REPLICA = 10
UVICORN_LIMIT_CONCURRENCY = 100

DB_SAMPLE_SQL = (
    "SELECT "
    "count(*) FILTER (WHERE datname='farna_control'), "
    "count(*) FILTER (WHERE datname='farna_control' AND usename='farna_control_app'), "
    "count(*) FILTER (WHERE datname='farna_control' AND usename='farna_control_system'), "
    "count(*) FILTER (WHERE datname='farna_control' AND usename IN ('farna_control_app','farna_control_system') AND state='active'), "
    "count(*) FILTER (WHERE datname='farna_control' AND wait_event_type='Lock'), "
    "count(*) FILTER (WHERE datname='farna_control' AND usename='farna_control_app' AND state='idle in transaction'), "
    "coalesce(string_agg(DISTINCT coalesce(wait_event_type,'') || ':' || coalesce(wait_event,''), ','), '') "
    "FROM pg_stat_activity"
)


class HarnessError(RuntimeError):
    """A mandatory setup, seeding or teardown step failed."""


@dataclass(frozen=True)
class Sample:
    endpoint: str
    status: int | None
    error: str | None
    latency_ms: float
    response_bytes: int
    upstream: str | None
    schedule_lag_ms: float | None = None
    body_sample: str | None = None
    started_at: float | None = None
    completed_at: float | None = None

    @property
    def success(self) -> bool:
        return self.status == 200 and self.error is None


@dataclass(frozen=True)
class Stage:
    name: str
    mode: str  # "open-loop" or "closed-loop"
    rate_rps: float | None
    workers: int
    duration_s: float
    warmup_s: float


def _q(value: str) -> str:
    """Render a scalar as a double-quoted YAML string."""
    return json.dumps(value)


def _trim(value: str, limit: int = 1200) -> str:
    text = value.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"... ({len(text) - limit} more chars)"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _validate_image_name(image: str) -> str:
    if not IMAGE_NAME_PATTERN.fullmatch(image):
        raise HarnessError(f"invalid Docker image name: {image!r}")
    return image


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _distribution(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}

    def _round(value: float | None) -> float | None:
        return None if value is None else round(value, 3)

    return {
        "count": len(values),
        "mean_ms": _round(statistics.fmean(values)),
        "p50_ms": _round(_percentile(values, 0.50)),
        "p95_ms": _round(_percentile(values, 0.95)),
        "p99_ms": _round(_percentile(values, 0.99)),
        "max_ms": _round(max(values)),
    }


def _run(argv: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(  # nosec B603 - fixed argv list, never shell
            argv,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(f"command timed out after {timeout:.0f}s: {' '.join(argv[:4])}") from exc
    if result.returncode != 0:
        raise HarnessError(f"command failed (exit {result.returncode}): {' '.join(argv[:4])}\nstdout: {_trim(result.stdout)}\nstderr: {_trim(result.stderr)}")
    return result


def _docker(argv: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return _run(["docker", *argv], timeout=timeout)


class Stack:
    """An ephemeral Compose project."""

    def __init__(self, *, repo_root: Path, work_dir: Path, project: str, compose_file: Path, lb_port: int, owns_work_dir: bool) -> None:
        self.repo_root = repo_root
        self.work_dir = work_dir
        self.project = project
        self.compose_file = compose_file
        self.lb_port = lb_port
        self.owns_work_dir = owns_work_dir
        self._built_image: str | None = None

    @property
    def lb_url(self) -> str:
        return f"http://127.0.0.1:{self.lb_port}"

    @property
    def lb_conf_path(self) -> Path:
        return self.work_dir / "nginx.conf"

    def compose(self, *args: str, timeout: float = 120.0, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        argv = ["docker", "compose", "-p", self.project, "-f", str(self.compose_file), *args]
        return _run(argv, cwd=cwd or self.work_dir, timeout=timeout)

    def psql(self, sql: str, *, timeout: float = 15.0) -> str:
        result = self.compose(
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            "farna_control",
            "-d",
            "farna_control",
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
            "-c",
            sql,
            timeout=timeout,
        )
        return result.stdout.strip()

    def container_id(self, service: str) -> str | None:
        result = self.compose("ps", "-q", service, timeout=30.0)
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        return lines[0] if lines else None

    def container_info(self, service: str) -> dict[str, str] | None:
        cid = self.container_id(service)
        if cid is None:
            return None
        output = _docker(["inspect", "--format", "{{.Id}}|{{.State.Pid}}|{{.Name}}", cid], timeout=30.0).stdout.strip()
        full_id, raw_pid, raw_name = output.split("|", 2)
        return {"id": full_id, "pid": raw_pid, "name": raw_name.lstrip("/")}

    def logs(self, service: str, *, tail: int = 80) -> str:
        try:
            result = self.compose("logs", "--no-color", "--tail", str(tail), service, timeout=30.0)
        except HarnessError as exc:
            return f"<could not read logs: {exc}>"
        return _trim(result.stdout + "\n" + result.stderr, 4000)

    def write_lb_config(self, upstream_services: list[str]) -> None:
        self.lb_conf_path.write_text(_nginx_config(upstream_services), encoding="utf-8")

    def reload_lb(self) -> None:
        self.compose("exec", "-T", "lb", "nginx", "-t", timeout=30.0)
        self.compose("exec", "-T", "lb", "nginx", "-s", "reload", timeout=30.0)


def _nginx_config(upstream_services: list[str]) -> str:
    servers = "\n".join(f"        server {service}:8000 max_fails=0;" for service in upstream_services)
    return f"""worker_processes 2;
error_log /dev/stderr warn;
pid /var/run/nginx.pid;

events {{
    worker_connections 4096;
}}

http {{
    access_log off;
    client_body_temp_path /tmp/client_body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    default_type application/octet-stream;

    upstream capacity_backend {{
{servers}
    }}

    server {{
        listen 80;

        location / {{
            proxy_pass http://capacity_backend;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header Connection "close";
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_connect_timeout 2s;
            proxy_read_timeout 60s;
            proxy_next_upstream off;
            add_header X-Capacity-Upstream $upstream_addr always;
        }}
    }}
}}
"""


def _compose_document(
    *,
    repo_root: Path,
    image: str,
    lb_port: int,
    port_a: int,
    port_b: int,
    db_password: str,
    secret_key: str,
    fernet_key: str,
    admin_email: str,
    admin_password: str,
    saq_password: str,
) -> str:
    env = {
        "DATABASE_URL": f"postgresql+asyncpg://farna_control_app:{db_password}@db:5432/farna_control",
        "DATABASE_ADMIN_URL": f"postgresql+asyncpg://farna_control:{db_password}@db:5432/farna_control",
        "FARNA_CONTROL_SYSTEM_DATABASE_URL": f"postgresql+asyncpg://farna_control_system:{db_password}@db:5432/farna_control",
        "FARNA_CONTROL_DB": "postgres",
        "SECRET_KEY": secret_key,
        "FERNET_KEY": fernet_key,
        "SSRF_ALLOW_PRIVATE_RANGES": "",
        "REDIS_URL": "redis://redis:6379/0",
        "FARNA_CONTROL_PUBLIC_URL": f"http://127.0.0.1:{lb_port}",
        "FARNA_CONTROL_USERS": f"{admin_email}:{admin_password}",
        "FARNA_CONTROL_FIRST_RUN_SETUP": "0",
    }
    manifest = repo_root / "frontend" / "src" / "manifest.yaml"

    def env_block(extra: dict[str, str] | None = None) -> str:
        lines = ["    environment:"]
        for name, value in {**env, **(extra or {})}.items():
            lines.append(f"      {name}: {_q(value)}")
        return "\n".join(lines)

    def app_service(name: str, *, ports: list[str], command: str | None = None, healthcheck: bool = False, depends_backend: bool = False, extra_env: dict[str, str] | None = None, grace: str = "60s") -> str:
        lines = [
            f"  {name}:",
            f"    image: {_q(image)}",
            '    restart: "unless-stopped"',
            f"    stop_grace_period: {grace}",
        ]
        if command is not None:
            lines.append(f"    command: {json.dumps(command.split())}")
        depends = ["      db:", SERVICE_HEALTHY, "      redis:", SERVICE_HEALTHY]
        if depends_backend:
            depends += ["      backend-a:", "        condition: service_healthy"]
        lines += ["    depends_on:", *depends, env_block(extra_env)]
        if ports:
            lines.append("    ports:")
            lines += [f"      - {_q(port)}" for port in ports]
        lines += [
            "    volumes:",
            f"      - {_q(f'{manifest}:/app/manifest.yaml:ro')}",
            '      - "evidence:/var/lib/farna/evidence"',
        ]
        if healthcheck:
            lines += [
                "    healthcheck:",
                '      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:8000/healthz\', timeout=3).read()"]',
                "      interval: 3s",
                "      timeout: 5s",
                "      retries: 100",
                "      start_period: 180s",
            ]
        return "\n".join(lines)

    db_block = f"""services:
  db:
    image: "postgres:16-alpine"
    restart: "unless-stopped"
    environment:
      POSTGRES_USER: "farna_control"
      POSTGRES_PASSWORD: {_q(db_password)}
      POSTGRES_DB: "farna_control"
    volumes:
      - "dbdata:/var/lib/postgresql/data"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -p 5432 -U farna_control -d farna_control"]
      interval: 2s
      timeout: 5s
      retries: 60
      start_period: 60s

  redis:
    image: "redis:8-alpine"
    restart: "unless-stopped"
    command: ["redis-server", "--maxmemory", "256mb", "--maxmemory-policy", "volatile-lru"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      timeout: 3s
      retries: 30
"""
    lb_conf_mount = "{work_dir}/nginx.conf:/etc/nginx/nginx.conf:ro"
    lb_block = f"""  lb:
    image: "nginx:alpine"
    restart: "unless-stopped"
    depends_on:
      backend-a:
        condition: service_healthy
      backend-b:
        condition: service_healthy
    ports:
      - {_q(f"127.0.0.1:{lb_port}:80")}
    volumes:
      - {_q(lb_conf_mount)}

volumes:
  dbdata:
  evidence:
"""
    blocks = [
        db_block,
        app_service("backend-a", ports=[f"127.0.0.1:{port_a}:8000"], healthcheck=True),
        app_service("backend-b", ports=[f"127.0.0.1:{port_b}:8000"], healthcheck=True),
        app_service(
            "saq-runner",
            ports=[],
            command="python -m saq farna.core.saq_worker.runs_settings",
            grace="180s",
        ),
        app_service(
            "saq-system",
            ports=[],
            command="python -m farna.core.saq_worker",
            depends_backend=True,
            grace="180s",
            extra_env={"SAQ_AUTH_USERNAME": "admin", "SAQ_AUTH_PASSWORD": saq_password},
        ),
        lb_block,
    ]
    return "\n".join(blocks)


def _write_stack_files(
    *,
    work_dir: Path,
    repo_root: Path,
    image: str,
    lb_port: int,
    port_a: int,
    port_b: int,
    db_password: str,
    secret_key: str,
    fernet_key: str,
    admin_email: str,
    admin_password: str,
    saq_password: str,
) -> tuple[Path, Path]:
    compose_path = work_dir / "docker-compose.yml"
    doc = _compose_document(
        repo_root=repo_root,
        image=image,
        lb_port=lb_port,
        port_a=port_a,
        port_b=port_b,
        db_password=db_password,
        secret_key=secret_key,
        fernet_key=fernet_key,
        admin_email=admin_email,
        admin_password=admin_password,
        saq_password=saq_password,
    )
    # The volume mount needs the absolute path of the generated nginx.conf.
    doc = doc.replace("{work_dir}", str(work_dir))
    compose_path.write_text(doc, encoding="utf-8")
    lb_conf = work_dir / "nginx.conf"
    lb_conf.write_text(_nginx_config(["backend-a", "backend-b"]), encoding="utf-8")
    return compose_path, lb_conf


def _wait_http(url: str, *, timeout: float, label: str) -> None:
    deadline = time.monotonic() + timeout
    last = "no attempt"
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=3.0)
            if response.status_code == 200:
                return
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(1.0)
    raise HarnessError(f"{label} did not return HTTP 200 within {timeout:.0f}s (last: {last})")


def _api(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    expected: tuple[int, ...] = (200, 201, 202),
    timeout: float = 60.0,
) -> httpx.Response:
    headers = {"Accept": APPLICATION_JSON}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = client.request(method, path, headers=headers, json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        raise HarnessError(f"{method} {path} failed: {type(exc).__name__}: {exc}") from exc
    if response.status_code not in expected:
        raise HarnessError(f"{method} {path} returned HTTP {response.status_code} (expected {expected}): {_trim(response.text, 600)}")
    return response


def _seed_stack(stack: Stack, *, admin_email: str, admin_password: str, seed_runs: int) -> tuple[dict[str, Any], str, str]:
    """Seed through the real REST API and return (report info, operator key, admin JWT)."""
    suffix = uuid.uuid4().hex[:8]
    with httpx.Client(base_url=stack.lb_url, timeout=60.0, follow_redirects=False) as client:
        login = _api(client, "POST", "/api/v1/auth/login", body={"email": admin_email, "password": admin_password})
        token = login.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise HarnessError("login did not return an access_token")
        me = _api(client, "GET", "/api/v1/auth/me", token=token).json()
        if me.get("org_role") != "admin":
            raise HarnessError(f"seeded admin login resolved to org_role {me.get('org_role')!r}, expected 'admin'")

        schema = _api(
            client,
            "POST",
            "/api/v1/schemas",
            token=token,
            body={
                "name": f"capacity-output-{suffix}",
                "definition_json": {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": []},
            },
        ).json()
        schema_id = schema.get("id")
        if not isinstance(schema_id, str) or not schema_id:
            raise HarnessError("schema creation returned no id")

        # The current release requires an execution-environment binding at run
        # mint. The OS-sandboxed `local` provider is always registered, so bind
        # an explicit local profile to the pipeline (no external provider key).
        profile = _api(
            client,
            "POST",
            "/api/v1/environment-profiles",
            token=token,
            body={
                "name": f"capacity-local-{suffix}",
                "provider_type": "local",
                "config_json": {"sandbox": {"engine": "mxc"}},
                "network_policy": "none",
            },
        ).json()
        profile_id = profile.get("id")
        if not isinstance(profile_id, str) or not profile_id:
            raise HarnessError("environment profile creation returned no id")

        pipeline = _api(
            client,
            "POST",
            "/api/v1/pipelines",
            token=token,
            body={
                "name": f"capacity-runs-{suffix}",
                "description": "capacity harness run source",
                "max_concurrent_runs": max(1000, seed_runs * 4),
            },
        ).json()
        pipeline_id = pipeline.get("id")
        if not isinstance(pipeline_id, str) or not pipeline_id:
            raise HarnessError("pipeline creation returned no id")
        _api(
            client,
            "PATCH",
            f"/api/v1/pipelines/{pipeline_id}",
            token=token,
            body={"environment_profile_id": profile_id},
        )

        _api(
            client,
            "PUT",
            f"/api/v1/pipelines/{pipeline_id}/graph",
            token=token,
            body={
                "nodes": [
                    {
                        "id": str(uuid.uuid4()),
                        "node_type": "manual",
                        "position": {"x": 0, "y": 0},
                        "label": "Capacity manual gate",
                        "output_schema_id": schema_id,
                    }
                ],
                "edges": [],
            },
        )
        for index in range(5):
            _api(client, "POST", "/api/v1/pipelines", token=token, body={"name": f"capacity-extra-{suffix}-{index}"})

        import_key = _api(
            client,
            "POST",
            "/api/v1/api-keys",
            token=token,
            body={"name": f"capacity-load-{suffix}", "role": "operator"},
        ).json()
        load_key = import_key.get("key_value")
        if not isinstance(load_key, str) or not load_key.startswith("mk_"):
            raise HarnessError("api key creation returned no mk_ key_value")

        key_probe = _api(client, "GET", "/api/v1/runs?page_size=1", token=load_key)
        if key_probe.status_code != 200:
            raise HarnessError(f"operator API key could not read runs list: HTTP {key_probe.status_code}")

        seed_started = time.monotonic()
        seeded_by_admin = 0
        seeded_by_key = 0
        for index in range(seed_runs):
            use_key = index % 2 == 1
            body = {"pipeline_id": pipeline_id, "input_payload": {"seed": index + 1}}
            attempt = 0
            while True:
                attempt += 1
                response = client.request(
                    "POST",
                    "/api/v1/runs",
                    headers={"Authorization": f"Bearer {load_key if use_key else token}", "Accept": "application/json"},
                    json=body,
                    timeout=60.0,
                )
                if response.status_code in (200, 201, 202):
                    break
                if response.status_code == 429 and attempt <= 3:
                    time.sleep(2.0)
                    continue
                raise HarnessError(f"seeding run {index + 1} returned HTTP {response.status_code}: {_trim(response.text, 600)}")
            if use_key:
                seeded_by_key += 1
            else:
                seeded_by_admin += 1
        seed_elapsed = time.monotonic() - seed_started

    statuses_initial = _run_status_counts(stack)
    settled, settle_elapsed, statuses_final = _wait_runs_settled(stack, timeout=120.0)
    total_runs = _single_int(stack.psql("SELECT count(*) FROM runs"))
    seeding = {
        "runs_requested": seed_runs,
        "runs_created_by_admin_jwt": seeded_by_admin,
        "runs_created_by_operator_key": seeded_by_key,
        "runs_total_in_database": total_runs,
        "pipelines_created": 6,
        "environment_profiles_created": 1,
        "environment_profile_provider_type": "local",
        "seed_elapsed_s": round(seed_elapsed, 2),
        "run_statuses_initial": statuses_initial,
        "run_statuses_final": statuses_final,
        "runs_settled": settled,
        "settle_elapsed_s": round(settle_elapsed, 2),
        "load_credentials_available": ["admin JWT", "operator API key (mk_ role=operator)"],
    }
    return seeding, load_key, token


def _run_status_counts(stack: Stack) -> dict[str, int]:
    output = stack.psql("SELECT status || '|' || count(*) FROM runs GROUP BY status ORDER BY status")
    counts: dict[str, int] = {}
    for line in output.splitlines():
        status, sep, raw_count = line.partition("|")
        if sep:
            try:
                counts[status] = int(raw_count)
            except ValueError:
                continue
    return counts


def _single_int(output: str) -> int:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise HarnessError(f"expected one scalar row, got {lines!r}")
    return int(lines[0])


def _wait_runs_settled(stack: Stack, *, timeout: float) -> tuple[bool, float, dict[str, int]]:
    started = time.monotonic()
    deadline = started + timeout
    active_states = {"pending", "running", "queued"}
    clean_polls = 0
    counts = _run_status_counts(stack)
    while time.monotonic() < deadline:
        counts = _run_status_counts(stack)
        if not active_states.intersection(counts):
            clean_polls += 1
            if clean_polls >= 2:
                return True, time.monotonic() - started, counts
        else:
            clean_polls = 0
        time.sleep(1.5)
    return False, time.monotonic() - started, counts


def _endpoint_for(index: int) -> tuple[str, str]:
    if index % PIPELINES_EVERY_N == PIPELINES_EVERY_N - 1:
        return "pipelines-list", PIPELINES_ENDPOINT
    return "runs-list", RUNS_ENDPOINT


async def _one_request(client: httpx.AsyncClient, index: int, timeout_s: float, origin: float) -> Sample:
    endpoint, path = _endpoint_for(index)
    started = time.perf_counter()
    started_at = started - origin
    status: int | None = None
    error: str | None = None
    response_bytes = 0
    upstream: str | None = None
    body_sample: str | None = None
    try:
        response = await client.get(path, timeout=timeout_s)
        latency_ms = (time.perf_counter() - started) * 1000.0
        status = response.status_code
        response_bytes = len(response.content)
        upstream = response.headers.get("x-capacity-upstream")
        if status == 200:
            try:
                payload = response.json()
            except ValueError:
                error = "invalid_json"
            else:
                if not isinstance(payload, dict) or "items" not in payload:
                    error = "unexpected_payload"
        else:
            body_sample = _trim(response.text, 200)
    except httpx.TimeoutException:
        latency_ms = (time.perf_counter() - started) * 1000.0
        error = "timeout"
    except httpx.HTTPError as exc:
        latency_ms = (time.perf_counter() - started) * 1000.0
        error = type(exc).__name__
    return Sample(
        endpoint=endpoint,
        status=status,
        error=error,
        latency_ms=latency_ms,
        response_bytes=response_bytes,
        upstream=upstream,
        body_sample=body_sample,
        started_at=started_at,
        completed_at=time.perf_counter() - origin,
    )


async def _open_loop(
    base_url: str,
    token: str,
    *,
    rate_rps: float,
    concurrency: int,
    duration_s: float,
    timeout_s: float,
) -> tuple[list[Sample], float]:
    total = max(1, round(rate_rps * duration_s))
    interval = 1.0 / rate_rps
    semaphore = asyncio.Semaphore(concurrency)
    headers = {"Authorization": f"Bearer {token}", "Accept": APPLICATION_JSON}
    limits = httpx.Limits(max_connections=concurrency + 16, max_keepalive_connections=concurrency + 16)
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=httpx.Timeout(timeout_s, connect=5.0), limits=limits) as client:
        start = time.perf_counter()

        async def fire(index: int) -> Sample:
            due = start + index * interval
            delay = due - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            async with semaphore:
                lag_ms = (time.perf_counter() - due) * 1000.0
                sample = await _one_request(client, index, timeout_s, start)
            return Sample(
                endpoint=sample.endpoint,
                status=sample.status,
                error=sample.error,
                latency_ms=sample.latency_ms,
                response_bytes=sample.response_bytes,
                upstream=sample.upstream,
                schedule_lag_ms=lag_ms,
                body_sample=sample.body_sample,
                started_at=sample.started_at,
                completed_at=sample.completed_at,
            )

        samples = await asyncio.gather(*(fire(index) for index in range(total)))
        elapsed = time.perf_counter() - start
    return list(samples), elapsed


async def _closed_loop(
    base_url: str,
    token: str,
    *,
    workers: int,
    run_duration_s: float,
    timeout_s: float,
) -> tuple[list[Sample], float]:
    headers = {"Authorization": f"Bearer {token}", "Accept": APPLICATION_JSON}
    limits = httpx.Limits(max_connections=workers + 16, max_keepalive_connections=workers + 16)
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=httpx.Timeout(timeout_s, connect=5.0), limits=limits) as client:
        samples: list[Sample] = []
        start = time.perf_counter()
        deadline = start + run_duration_s
        counter = 0

        async def worker() -> None:
            nonlocal counter
            while time.perf_counter() < deadline:
                index = counter
                counter += 1
                samples.append(await _one_request(client, index, timeout_s, start))

        await asyncio.gather(*(worker() for _ in range(workers)))
        elapsed = time.perf_counter() - start
    return samples, elapsed


def _sample_counts(samples: list[Sample]) -> tuple[dict[str, int], dict[str, int], dict[str, str], dict[str, int]]:
    status_counts: dict[str, int] = {}
    error_counts: dict[str, int] = {}
    error_bodies: dict[str, str] = {}
    upstream_counts: dict[str, int] = {}
    for sample in samples:
        status_key = str(sample.status) if sample.status is not None else "no_response"
        status_counts[status_key] = status_counts.get(status_key, 0) + 1
        if sample.body_sample and status_key not in error_bodies:
            error_bodies[status_key] = sample.body_sample
        if not sample.success:
            error_key = _sample_error_key(sample)
            error_counts[error_key] = error_counts.get(error_key, 0) + 1
        upstream = sample.upstream or "none"
        upstream_counts[upstream] = upstream_counts.get(upstream, 0) + 1
    return status_counts, error_counts, error_bodies, upstream_counts


def _sample_error_key(sample: Sample) -> str:
    if sample.status is not None and sample.status != 200:
        return f"http_{sample.status}"
    if sample.status is None:
        return sample.error or "transport_error"
    return sample.error or "invalid_response"


def _endpoint_summary(samples: list[Sample], endpoint: str) -> dict[str, Any]:
    group = [sample for sample in samples if sample.endpoint == endpoint]
    successes = [sample for sample in group if sample.success]
    response_bytes = [sample.response_bytes for sample in group if sample.status is not None]
    return {
        "attempted": len(group),
        "successes": len(successes),
        "errors": len(group) - len(successes),
        "error_rate": round((len(group) - len(successes)) / len(group), 6) if group else 0.0,
        "latency": _distribution([sample.latency_ms for sample in group]),
        "bytes_mean": round(statistics.fmean(response_bytes), 1) if response_bytes else None,
    }


def _summarise_samples(samples: list[Sample]) -> dict[str, Any]:
    successes = [sample for sample in samples if sample.success]
    failures = len(samples) - len(successes)
    status_counts, error_counts, error_bodies, upstream_counts = _sample_counts(samples)
    response_bytes = [sample.response_bytes for sample in samples if sample.status is not None]
    return {
        "attempted": len(samples),
        "successes": len(successes),
        "errors": failures,
        "error_rate": round(failures / len(samples), 6) if samples else 1.0,
        "status_counts": dict(sorted(status_counts.items())),
        "error_counts": dict(sorted(error_counts.items())),
        "error_body_examples": dict(sorted(error_bodies.items())),
        "latency": _distribution([sample.latency_ms for sample in samples]),
        "success_latency": _distribution([sample.latency_ms for sample in successes]),
        "bytes_mean": round(statistics.fmean(response_bytes), 1) if response_bytes else None,
        "upstreams": dict(sorted(upstream_counts.items())),
        "by_endpoint": {endpoint: _endpoint_summary(samples, endpoint) for endpoint in ("runs-list", "pipelines-list")},
    }


def _container_cgroup(stack: Stack, service: str) -> Path | None:
    info = stack.container_info(service)
    if not info:
        return None
    try:
        pid = int(info["pid"])
    except ValueError:
        return None
    if pid <= 0:
        return None
    try:
        lines = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    relative = next((line.split("::", 1)[1].strip().lstrip("/") for line in lines if line.startswith("0::")), None)
    if not relative:
        return None
    candidate = Path("/sys/fs/cgroup") / relative
    return candidate if (candidate / "cpu.stat").is_file() else None


def _resolve_cgroups(stack: Stack, services: list[str]) -> dict[str, Path]:
    return {service: cgroup for service in services if (cgroup := _container_cgroup(stack, service)) is not None}


def _read_cpu_usec(cgroup: Path) -> int | None:
    try:
        for line in (cgroup / "cpu.stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("usage_usec "):
                return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _read_mem_bytes(cgroup: Path) -> int | None:
    try:
        return int((cgroup / "memory.current").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


class ResourceSampler:
    """Sample container cgroup CPU/memory and Postgres connections during a stage."""

    def __init__(self, stack: Stack, cgroups: dict[str, Path], *, interval_s: float = 0.5) -> None:
        self.stack = stack
        self.cgroups = cgroups
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._records: list[dict[str, Any]] = []
        self._prev_cpu: dict[str, int | None] = {}
        self._prev_ts = 0.0

    def start(self) -> None:
        self._records = []
        self._stop.clear()
        self._prev_ts = time.monotonic()
        self._prev_cpu = {service: _read_cpu_usec(path) for service, path in self.cgroups.items()}
        self._thread = threading.Thread(target=self._loop, name="capacity-resource-sampler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._sample()

    def _sample(self) -> None:
        now = time.monotonic()
        delta_us = max(1.0, (now - self._prev_ts) * 1_000_000.0)
        current = {service: _read_cpu_usec(path) for service, path in self.cgroups.items()}
        cpu_pct: dict[str, float | None] = {}
        mem_mb: dict[str, float | None] = {}
        for service, cgroup in self.cgroups.items():
            previous = self._prev_cpu.get(service)
            value = current.get(service)
            cpu_pct[service] = None if previous is None or value is None else round((value - previous) / delta_us * 100.0, 2)
            mem = _read_mem_bytes(cgroup)
            mem_mb[service] = None if mem is None else round(mem / (1024.0 * 1024.0), 2)
        db_row: tuple[int, int, int, int, int, int, str] | None = None
        try:
            raw = self.stack.psql(DB_SAMPLE_SQL, timeout=10.0)
            parts = raw.splitlines()[0].split("|")
            if len(parts) == 7:
                db_row = (int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]), parts[6])
        except (HarnessError, ValueError, IndexError):
            db_row = None
        self._records.append({"cpu_pct": cpu_pct, "mem_mb": mem_mb, "db": db_row})
        self._prev_cpu = current
        self._prev_ts = now

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)
        self._sample()
        services: dict[str, Any] = {}
        for service in sorted(self.cgroups):
            cpu_values = [record["cpu_pct"][service] for record in self._records if record["cpu_pct"].get(service) is not None]
            mem_values = [record["mem_mb"][service] for record in self._records if record["mem_mb"].get(service) is not None]
            services[service] = {
                "cpu_pct_mean": round(statistics.fmean(cpu_values), 1) if cpu_values else None,
                "cpu_pct_max": round(max(cpu_values), 1) if cpu_values else None,
                "mem_mb_max": round(max(mem_values), 1) if mem_values else None,
                "cpu_samples": len(cpu_values),
            }
        db_values = [record["db"] for record in self._records if record["db"] is not None]
        wait_events: set[str] = set()
        for row in db_values:
            wait_events.update(part.strip() for part in row[6].split(",") if part.strip())
        db_summary = {
            "samples": len(db_values),
            "max_total_connections": max((row[0] for row in db_values), default=None),
            "max_app_connections": max((row[1] for row in db_values), default=None),
            "max_system_connections": max((row[2] for row in db_values), default=None),
            "max_active_connections": max((row[3] for row in db_values), default=None),
            "max_lock_waiters": max((row[4] for row in db_values), default=None),
            "max_app_idle_in_transaction": max((row[5] for row in db_values), default=None),
            "observed_wait_events": sorted(wait_events),
        }
        return {"sample_count": len(self._records), "services": services, "database": db_summary}


def _map_upstreams(raw_counts: dict[str, int], addr_to_service: dict[str, str]) -> dict[str, int]:
    mapped: dict[str, int] = {}
    for address, count in raw_counts.items():
        name = addr_to_service.get(address, address)
        mapped[name] = mapped.get(name, 0) + count
    return dict(sorted(mapped.items()))


def _address_map(stack: Stack) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for service in ("backend-a", "backend-b"):
        info = stack.container_info(service)
        if not info:
            continue
        raw = _docker(["inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", info["id"]], timeout=30.0).stdout.strip()
        if raw:
            mapping[f"{raw}:8000"] = service
    return mapping


async def _run_stage(
    *,
    stack: Stack,
    base_url: str,
    token: str,
    stage: Stage,
    addr_to_service: dict[str, str],
    cgroups: dict[str, Path],
    timeout_s: float,
) -> dict[str, Any]:
    sampler = ResourceSampler(stack, cgroups)
    if stage.mode == "open-loop":
        if stage.warmup_s > 0:
            await _open_loop(base_url, token, rate_rps=stage.rate_rps or 0.0, concurrency=stage.workers, duration_s=stage.warmup_s, timeout_s=timeout_s)
        sampler.start()
        try:
            samples, elapsed = await _open_loop(base_url, token, rate_rps=stage.rate_rps or 0.0, concurrency=stage.workers, duration_s=stage.duration_s, timeout_s=timeout_s)
        finally:
            resources = sampler.stop()
        rate_window_s = elapsed
        throughput_note = "successful requests divided by measured elapsed seconds of the scheduled window"
    else:
        # One continuous closed-loop run: [0, warmup) is discarded, and the
        # measurement window is [warmup, warmup + duration). Requests that
        # complete inside the window are the measured population (latency,
        # errors and throughput), so neither the startup burst of workers nor the
        # trailing in-flight requests distort the steady-state rate.
        window_start = stage.warmup_s
        window_end = stage.warmup_s + stage.duration_s
        task = asyncio.create_task(_closed_loop(base_url, token, workers=stage.workers, run_duration_s=window_end, timeout_s=timeout_s))
        if stage.warmup_s > 0:
            await asyncio.sleep(stage.warmup_s)
        sampler.start()
        try:
            await asyncio.sleep(stage.duration_s)
        finally:
            resources = sampler.stop()
        all_samples, elapsed = await task
        samples = [sample for sample in all_samples if sample.completed_at is not None and window_start <= sample.completed_at < window_end]
        rate_window_s = stage.duration_s
        throughput_note = "successful requests whose completion falls inside the measured window, divided by the window seconds"

    summary = _summarise_samples(samples)
    summary["upstreams"] = _map_upstreams(summary["upstreams"], addr_to_service)
    summary.update(
        {
            "name": stage.name,
            "mode": stage.mode,
            "requested_duration_s": stage.duration_s,
            "warmup_s": stage.warmup_s,
            "measurement_window_s": round(rate_window_s, 3),
            "elapsed_s": round(elapsed, 3),
            "workers_or_concurrency": stage.workers,
            "target_rate_rps": stage.rate_rps,
            "achieved_attempt_rate_rps": round(summary["attempted"] / rate_window_s, 2) if rate_window_s > 0 else 0.0,
            "throughput_rps": round(summary["successes"] / rate_window_s, 2) if rate_window_s > 0 else 0.0,
            "throughput_definition": throughput_note,
            "resources": resources,
        }
    )
    if stage.mode == "open-loop":
        lags = [sample.schedule_lag_ms for sample in samples if sample.schedule_lag_ms is not None]
        summary["schedule_lag"] = _distribution(lags)
    return summary


def _stage_plan(args: argparse.Namespace) -> list[Stage]:
    stages = [
        Stage(
            name=f"fixed-rate-{args.rate:g}rps-c{args.concurrency}",
            mode="open-loop",
            rate_rps=args.rate,
            workers=args.concurrency,
            duration_s=args.duration,
            warmup_s=args.warmup,
        )
    ]
    stages.extend(
        Stage(
            name=f"saturation-c{worker_count}",
            mode="closed-loop",
            rate_rps=None,
            workers=worker_count,
            duration_s=args.sweep_duration,
            warmup_s=args.sweep_warmup,
        )
        for worker_count in args.sweep
    )
    return stages


async def _run_replica_set(
    *,
    stack: Stack,
    label: str,
    base_url: str,
    token: str,
    stages: list[Stage],
    addr_to_service: dict[str, str],
    cgroups: dict[str, Path],
    timeout_s: float,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for stage in stages:
        print(f"[{label}] stage {stage.name} ...", file=sys.stderr, flush=True)
        result = await _run_stage(stack=stack, base_url=base_url, token=token, stage=stage, addr_to_service=addr_to_service, cgroups=cgroups, timeout_s=timeout_s)
        results.append(result)
        print(
            f"[{label}] {stage.name}: throughput={result['throughput_rps']} rps success, p95={result['success_latency']['p95_ms']} ms, error_rate={result['error_rate']}, upstreams={result['upstreams']}",
            file=sys.stderr,
            flush=True,
        )
    fixed = results[0]
    error_free = [result for result in results if math.isclose(result["error_rate"], 0.0)]
    peak = max(results, key=lambda item: item["throughput_rps"])
    peak_error_free = max(error_free, key=lambda item: item["throughput_rps"]) if error_free else None
    peak_rate = peak_error_free["throughput_rps"] if peak_error_free is not None else peak["throughput_rps"]
    headroom_rps = round(peak_rate - fixed["throughput_rps"], 2)
    headroom_pct = round((headroom_rps / peak_rate) * 100.0, 1) if peak_rate > 0 else None
    return {
        "stages": results,
        "summary": {
            "fixed_rate_stage": fixed["name"],
            "fixed_rate_throughput_rps": fixed["throughput_rps"],
            "peak_throughput_rps": peak["throughput_rps"],
            "peak_throughput_stage": peak["name"],
            "peak_error_free_throughput_rps": peak_error_free["throughput_rps"] if peak_error_free is not None else None,
            "peak_error_free_stage": peak_error_free["name"] if peak_error_free is not None else None,
            "fixed_rate_headroom_rps_vs_peak_error_free": headroom_rps,
            "fixed_rate_headroom_pct_vs_peak_error_free": headroom_pct,
        },
    }


def _routing_check(base_url: str, expected_services: list[str]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        for _ in range(24):
            response = client.get("/healthz")
            if response.status_code != 200:
                raise HarnessError(f"/healthz via load balancer returned HTTP {response.status_code}")
            key = response.headers.get("x-capacity-upstream") or "none"
            counts[key] = counts.get(key, 0) + 1
    return {"requests": 24, "expected_services": expected_services, "upstream_counts": dict(sorted(counts.items()))}


def _assert_routing(mapping: dict[str, str], counts: dict[str, int], expected_services: set[str], label: str) -> None:
    mapped: dict[str, int] = {}
    for address, count in counts.items():
        mapped[mapping.get(address, address)] = mapped.get(mapping.get(address, address), 0) + count
    observed = {name for name in mapped if name in expected_services}
    if observed != expected_services:
        raise HarnessError(f"{label}: expected load-balancer traffic on {sorted(expected_services)}, observed {sorted(mapped.items())}")


def _environment_info(repo_root: Path, image: str, built: bool) -> dict[str, Any]:
    try:
        commit = _run(["git", "-C", str(repo_root), "rev-parse", "HEAD"], timeout=15.0).stdout.strip()
    except HarnessError:
        commit = None
    try:
        docker_version = _docker(["version", "--format", "{{.Server.Version}}"], timeout=15.0).stdout.strip()
    except HarnessError:
        docker_version = None
    load = os.getloadavg() if hasattr(os, "getloadavg") else None
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "load_avg_at_start": [round(value, 2) for value in load] if load else None,
        "repo_commit": commit,
        "backend_image": image,
        "backend_image_built_by_harness": built,
        "docker_server_version": docker_version,
        "python": sys.version.split()[0],
    }


def _build_image(repo_root: Path, *, image: str, timeout: float) -> None:
    image = _validate_image_name(image)
    print(f"building backend image {image} ...", file=sys.stderr, flush=True)
    try:
        result = subprocess.run(  # nosec B603 - fixed argv list, never shell
            ["docker", "build", "-t", image, str(repo_root / "backend")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(f"docker build timed out after {timeout:.0f}s") from exc
    if result.returncode != 0:
        raise HarnessError(f"docker build failed (exit {result.returncode}):\n{_trim(result.stdout + chr(10) + result.stderr, 3000)}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rate", type=float, default=10.0, help="Fixed-rate offered load in requests/second")
    parser.add_argument("--concurrency", type=int, default=10, help="Max in-flight requests for the fixed-rate stage")
    parser.add_argument("--duration", type=float, default=30.0, help="Measured fixed-rate stage duration in seconds")
    parser.add_argument("--warmup", type=float, default=3.0, help="Fixed-rate warmup seconds (discarded)")
    parser.add_argument("--sweep", default="1,2,4,8,16,32,64,96,128,192", help="Comma-separated closed-loop concurrency levels")
    parser.add_argument("--sweep-duration", type=float, default=8.0, help="Measured seconds per saturation sweep level")
    parser.add_argument("--sweep-warmup", type=float, default=2.0, help="Warmup seconds per saturation sweep level")
    parser.add_argument("--seed-runs", type=int, default=80, help="Runs to create through POST /api/v1/runs before load")
    parser.add_argument("--auth-mode", choices=("api-key", "jwt"), default="jwt", help="Credential the load generator uses: seeded admin JWT (default) or seeded operator API key")
    parser.add_argument("--request-timeout", type=float, default=15.0, help="Per-request client timeout in seconds")
    parser.add_argument("--build-timeout", type=float, default=1800.0)
    parser.add_argument("--backend-image", help="Use an existing local image instead of building backend/")
    parser.add_argument("--project-name", help="Compose project name (default: capacity-<random>)")
    parser.add_argument("--work-dir", type=Path, help="Directory for generated compose/nginx files (default: temp)")
    parser.add_argument("--output", type=Path, help="Write the JSON report to this path")
    parser.add_argument("--keep-stack", action="store_true", help="Debug only: skip teardown and keep generated files")
    return parser


def _parse_sweep(raw: str) -> list[int]:
    levels: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        value = int(token)
        if value < 1:
            raise HarnessError("sweep levels must be >= 1")
        levels.append(value)
    if not levels:
        raise HarnessError("--sweep must contain at least one concurrency level")
    return levels


def _prepare_stack(args: argparse.Namespace, repo_root: Path) -> tuple[Stack, str, str]:
    run_tag = secrets.token_hex(4)
    project = args.project_name or f"capacity-{run_tag}"
    built = args.backend_image is None
    image = _validate_image_name(args.backend_image or f"farna-control-capacity:{project}")
    if built:
        _build_image(repo_root, image=image, timeout=args.build_timeout)
    else:
        _docker(["image", "inspect", image], timeout=30.0)

    owns_work_dir = args.work_dir is None
    if args.work_dir is not None:
        work_dir = args.work_dir.resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        work_dir = Path(tempfile.mkdtemp(prefix="farna-capacity-"))
    work_dir.chmod(0o700)
    lb_port = _free_port()
    port_a = _free_port()
    port_b = _free_port()
    admin_email = "admin@capacity.test"
    admin_password = secrets.token_hex(12)
    db_password = secrets.token_hex(16)
    saq_password = secrets.token_hex(12)
    secret_key = secrets.token_urlsafe(32)
    fernet_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    compose_file, _ = _write_stack_files(
        work_dir=work_dir,
        repo_root=repo_root,
        image=image,
        lb_port=lb_port,
        port_a=port_a,
        port_b=port_b,
        db_password=db_password,
        secret_key=secret_key,
        fernet_key=fernet_key,
        admin_email=admin_email,
        admin_password=admin_password,
        saq_password=saq_password,
    )
    stack = Stack(repo_root=repo_root, work_dir=work_dir, project=project, compose_file=compose_file, lb_port=lb_port, owns_work_dir=owns_work_dir)
    stack._built_image = image if built else None
    return stack, admin_email, admin_password


def _start_stack(stack: Stack) -> None:
    print(f"starting stack {stack.project} on lb port {stack.lb_port} ...", file=sys.stderr, flush=True)
    stack.compose("up", "-d", "--wait", "--wait-timeout", "600", "db", "redis", timeout=700.0)
    stack.compose("up", "-d", "--wait", "--wait-timeout", "600", "backend-a", timeout=700.0)
    stack.compose("up", "-d", "--wait", "--wait-timeout", "600", "backend-b", timeout=700.0)
    stack.compose("up", "-d", "--wait", "--wait-timeout", "300", "saq-runner", "saq-system", timeout=400.0)
    stack.write_lb_config(["backend-a", "backend-b"])
    stack.compose("up", "-d", "--wait", "--wait-timeout", "120", "lb", timeout=180.0)
    _wait_http(f"{stack.lb_url}/healthz", timeout=60.0, label="load balancer /healthz")


def _teardown(stack: Stack, *, keep_stack: bool) -> None:
    if keep_stack:
        print(f"--keep-stack set; leaving compose project {stack.project} and {stack.work_dir} in place", file=sys.stderr)
        return
    failed = False
    try:
        stack.compose("down", "-v", "--remove-orphans", "--timeout", "30", timeout=180.0)
    except HarnessError as exc:
        failed = True
        print(f"WARNING: compose down failed: {exc}", file=sys.stderr)
    remaining = _docker(["ps", "-a", "--filter", f"label=com.docker.compose.project={stack.project}", "--format", "{{.Names}}"], timeout=30.0).stdout.strip()
    if remaining:
        failed = True
        print(f"WARNING: stack containers remain: {remaining.splitlines()}", file=sys.stderr)
    if stack._built_image is not None:
        try:
            _docker(["image", "rm", stack._built_image], timeout=60.0)
        except HarnessError as exc:
            print(f"WARNING: could not remove built image {stack._built_image}: {exc}", file=sys.stderr)
    if failed and stack.work_dir.exists():
        print(f"WARNING: kept work dir {stack.work_dir} because teardown was incomplete", file=sys.stderr)
    elif stack.owns_work_dir:
        shutil.rmtree(stack.work_dir, ignore_errors=True)
    elif stack.work_dir.exists():
        print(f"note: --work-dir was supplied; generated files (with ephemeral secrets) remain in {stack.work_dir}", file=sys.stderr)


async def _measure(stack: Stack, *, load_key: str, stages: list[Stage], addr_to_service: dict[str, str], timeout_s: float) -> dict[str, Any]:
    base_url = stack.lb_url
    sampling_services = ["backend-a", "backend-b", "db", "redis", "lb"]
    routing_two = _routing_check(base_url, ["backend-a", "backend-b"])
    _assert_routing(addr_to_service, routing_two["upstream_counts"], {"backend-a", "backend-b"}, "two-replica routing check")
    cgroups_two = _resolve_cgroups(stack, sampling_services)
    two = await _run_replica_set(
        stack=stack,
        label="replicas=2",
        base_url=base_url,
        token=load_key,
        stages=stages,
        addr_to_service=addr_to_service,
        cgroups=cgroups_two,
        timeout_s=timeout_s,
    )
    two["routing_check"] = {"services": routing_two["expected_services"], "upstream_counts": _map_upstreams(routing_two["upstream_counts"], addr_to_service)}

    # Move to one replica: remove backend-b from the upstream, reload nginx, wait
    # until every request lands on backend-a, then stop backend-b.
    stack.write_lb_config(["backend-a"])
    stack.reload_lb()
    deadline = time.monotonic() + 15.0
    while True:
        probe = _routing_check(base_url, ["backend-a"])
        mapped = _map_upstreams(probe["upstream_counts"], addr_to_service)
        if set(mapped) == {"backend-a"}:
            break
        if time.monotonic() >= deadline:
            raise HarnessError(f"load balancer did not converge to backend-a after reload: {mapped}")
        await asyncio.sleep(0.5)
    stack.compose("stop", "--timeout", "30", "backend-b", timeout=60.0)
    info_b = stack.container_info("backend-b")
    if info_b is not None:
        raise HarnessError("backend-b container is still running after stop")
    routing_one = _routing_check(base_url, ["backend-a"])
    _assert_routing(addr_to_service, routing_one["upstream_counts"], {"backend-a"}, "one-replica routing check")
    cgroups_one = _resolve_cgroups(stack, ["backend-a", "db", "redis", "lb"])
    one = await _run_replica_set(
        stack=stack,
        label="replicas=1",
        base_url=base_url,
        token=load_key,
        stages=stages,
        addr_to_service=addr_to_service,
        cgroups=cgroups_one,
        timeout_s=timeout_s,
    )
    one["routing_check"] = {"services": routing_one["expected_services"], "upstream_counts": _map_upstreams(routing_one["upstream_counts"], addr_to_service)}
    return {"replicas_2": two, "replicas_1": one}


def _print_summary(report: dict[str, Any]) -> None:
    print("== Farna Control capacity measurement ==")
    for key in ("replicas_2", "replicas_1"):
        block = report["results"][key]
        print(f"\n{key}:")
        for stage in block["stages"]:
            resources = stage["resources"]
            backend_cpu = {name: values.get("cpu_pct_max") for name, values in resources["services"].items() if name.startswith("backend-")}
            print(
                f"  {stage['name']:<24} mode={stage['mode']:<11} try={stage['attempted']:>6} ok={stage['successes']:>6} "
                f"err={stage['errors']:>4} ({stage['error_rate']:.4%}) thr={stage['throughput_rps']:>7} rps "
                f"p50={stage['success_latency']['p50_ms']} p95={stage['success_latency']['p95_ms']} p99={stage['success_latency']['p99_ms']} max={stage['success_latency']['max_ms']} ms "
                f"upstreams={stage['upstreams']} backend_cpu_pct_max={backend_cpu} db_conn_max={resources['database']['max_total_connections']}"
            )
        print(f"  summary: {block['summary']}")


def main() -> int:
    args = _parser().parse_args()
    if args.rate <= 0 or args.concurrency < 1 or args.duration <= 0 or args.warmup < 0 or args.sweep_duration <= 0 or args.sweep_warmup < 0:
        raise SystemExit("rate, duration and sweep-duration must be positive; concurrency >= 1; warmup >= 0")
    args.sweep = _parse_sweep(args.sweep)
    repo_root = Path(__file__).resolve().parents[1]
    stack: Stack | None = None
    try:
        stack, admin_email, admin_password = _prepare_stack(args, repo_root)
        env_info = _environment_info(repo_root, stack._built_image or (args.backend_image or ""), args.backend_image is None)
        try:
            _start_stack(stack)
        except HarnessError:
            for service in ("db", "redis", "backend-a", "backend-b", "saq-runner", "saq-system", "lb"):
                print(f"--- {service} logs ---\n{stack.logs(service, tail=60)}", file=sys.stderr)
            raise
        postgres_max_connections = _single_int(stack.psql("SHOW max_connections"))
        seeding, load_api_key, admin_jwt = _seed_stack(stack, admin_email=admin_email, admin_password=admin_password, seed_runs=args.seed_runs)
        load_token = admin_jwt if args.auth_mode == "jwt" else load_api_key
        addr_to_service = _address_map(stack)
        stages = _stage_plan(args)
        results = asyncio.run(_measure(stack, load_key=load_token, stages=stages, addr_to_service=addr_to_service, timeout_s=args.request_timeout))
        report = {
            "environment": env_info,
            "stack": {
                "compose_project": stack.project,
                "load_balancer": "nginx:alpine (worker_processes=2) round-robin, Connection: close upstream, proxy_next_upstream off",
                "database": "postgres:16-alpine",
                "redis": "redis:8-alpine",
                "services": ["db", "redis", "backend-a", "backend-b", "saq-runner", "saq-system", "lb"],
                "workers_included": True,
            },
            "configured_limits": {
                "uvicorn_limit_concurrency_per_replica": UVICORN_LIMIT_CONCURRENCY,
                "db_pool_size_per_replica": POOL_SIZE_PER_REPLICA,
                "db_max_overflow_per_replica": MAX_OVERFLOW_PER_REPLICA,
                "db_pool_max_connections_per_replica": POOL_SIZE_PER_REPLICA + MAX_OVERFLOW_PER_REPLICA,
                "postgres_max_connections": postgres_max_connections,
                "source": "backend/entrypoint.sh --limit-concurrency 100; backend/src/farna/db/session.py pool_size=20 max_overflow=10",
            },
            "protocol": {
                "endpoints": [f"GET {RUNS_ENDPOINT} (4/5 of requests)", f"GET {PIPELINES_ENDPOINT} (1/5 of requests)"],
                "credential": "operator API key (mk_ role=operator)" if args.auth_mode == "api-key" else "admin JWT access token",
                "fixed_rate": {"rate_rps": args.rate, "concurrency": args.concurrency, "duration_s": args.duration, "warmup_s": args.warmup},
                "sweep": {"concurrency_levels": args.sweep, "duration_s": args.sweep_duration, "warmup_s": args.sweep_warmup},
                "request_timeout_s": args.request_timeout,
                "latency_percentiles": "linear interpolation over successful responses (and over all attempts under latency)",
            },
            "seeding": seeding,
            "results": results,
            "notes": [
                "The fixed-rate stage opens a request every 1/rate seconds, bounded by the concurrency semaphore.",
                "Closed-loop stages keep N workers continuously issuing requests until the measured window ends.",
                "The workers are present and idle except while the seeded manual-node runs park at awaiting_human.",
                "Container CPU is read from each container cgroup (cpu.stat usage_usec delta); 100% = one full core.",
                "The load balancer is an nginx round-robin over the two backend services; its upstream is recorded from the X-Capacity-Upstream response header.",
            ],
        }
        encoded = json.dumps(report, indent=2, sort_keys=True)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded + "\n", encoding="utf-8")
        _print_summary(report)
        return 0
    except HarnessError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if stack is not None:
            _teardown(stack, keep_stack=args.keep_stack)


if __name__ == "__main__":
    raise SystemExit(main())
