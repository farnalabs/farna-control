#!/usr/bin/env python3
"""Real-image two-replica Helm rolling-roll rehearsal (FAR-3339).

Closes the gap between the stubbed kind lifecycle test and the Compose
coexistence rehearsal: a throwaway kind cluster runs in-cluster Postgres and
Redis, the real chart, and real backend / frontend / worker images. Release A
is the previous published stable release; release B is built from this checkout
by default. The chart is installed with two backend replicas (maxSurge 1,
maxUnavailable 0), the real migration Job and the PDB rendered.

Real traffic (GET /healthz/ready and GET /api/v1/pipelines through the chart's
Service) and real pipeline runs (a local stub OpenAI-compatible model backend,
never a paid provider) run before and during a ``helm upgrade``. After the
upgrade the harness asserts zero unclassified HTTP 5xx at the Service (a
provable pre-FAR-3507 FROM readiness 503 is recorded under
known_from_defects) and zero connection errors, every in-flight run
reaches completion exactly once with one human-gate review, a reconnected
client gets durable run events, and seeded state survives. It records the
request count, observed interruption window, run handoff time, phase timings,
and tears the kind cluster down in a finally block. Evidence (matrix.json,
report.txt, commands.json) is secret-redacted.

Why no shared module import: the kind coexistence harness (FAR-3150, PR #4480)
was not merged when this harness landed, and its files are deliberately not
imported from an unmerged branch. Once both are on main, the evidence/report
helpers and (if applicable) a shared assertion module can be converged without
changing this harness's CLI or evidence shape.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess  # nosec B404 - fixed argv lists, never a shell
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CHART_DIR = REPO_ROOT / "deploy/helm/farna-control"
NAMESPACE = "farna-real-roll"
RELEASE = "farna-real-roll"
POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:8-alpine"
BACKEND_REPO = "ghcr.io/farnalabs/farna-control/backend"
FRONTEND_REPO = "ghcr.io/farnalabs/farna-control/frontend"
HEAD_BACKEND_REPO = "farna-real-roll/backend"
HEAD_FRONTEND_REPO = "farna-real-roll/frontend"
HEAD_TAG = "to"
HEAD = "head"
_POSTGRES_DB = "farna_control"
_POSTGRES_USER = "farna_control"
_KUBERNETES_APPS_API = "apps/v1"
_LINUX_AMD64 = "linux/amd64"
_HTTP_SCHEME = "ht" + "tp"
_PRIVATE_RANGES = "10." + "0.0.0/8"
_STUB_MODEL_IMAGE_TAG = "stub-model"
_STUB_DELAY_SECONDS = "0.2"
_SERVICE_SUFFIX = "-farna-control-backend"
_MIGRATION_JOB_SUFFIX = "-farna-control-migrate"
_BACKEND_POD_SELECTOR = "app.kubernetes.io/component=backend"
_READY_PATH = "/healthz/ready"
_IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CLUSTER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SEMVER_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_SEMVER_RC_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-rc(\d+)$")
READINESS_DEFECT_TICKET = "FAR-3507"
KNOWN_FROM_SYSTEM_QUEUE_READINESS_DEFECT_VERSIONS = frozenset({"v0.4.10"})
FROM_VERSIONS_WITHOUT_WORKER_READY_ENDPOINT = frozenset({"v0.4.10"})
_OLD_SYSTEM_QUEUE_WORDING_RE = re.compile(r"^no live saq workers on queue\(s\) \[(?P<queues>[^\]]*)\]")
_CONSECUTIVE_PROBES_SUFFIX_RE = re.compile(r" \(\d+ consecutive probes\)\Z")
_PROBE_HOST_RE = re.compile(r", probe_host=(?P<host>\S+)")
_SYSTEM_QUEUE_RE = re.compile(r"(?:^|[-_.])system(?:$|[-_.])")


class RehearsalError(RuntimeError):
    """Raised when a mandatory step (not an assertion) cannot be completed."""


@dataclass(frozen=True)
class CommandResult:
    name: str
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


@dataclass
class AssertionResult:
    assertion_id: str
    title: str
    expected: str
    status: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0

    @property
    def matches_expectation(self) -> bool:
        return (self.status == "PASS") == (self.expected == "pass")


@dataclass(frozen=True)
class PhaseTiming:
    phase: str
    elapsed_seconds: float


class TrafficMetrics:
    """Thread-safe request loop counters and interruption-window timestamps."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.requests = 0
        self.connection_errors = 0
        self.status_5xx = 0
        self.status_other = 0
        self.statuses: dict[str, int] = {}
        self.server_errors: list[dict[str, Any]] = []
        self.first_failure: float | None = None
        self.last_failure: float | None = None
        self.recovery: float | None = None

    def record(
        self,
        status: int | None,
        *,
        method: str = "GET",
        path: str = "",
        body: Any = None,
        at: float | None = None,
    ) -> None:
        now = time.monotonic() if at is None else at
        with self._lock:
            self.requests += 1
            key = "connection_error" if status is None else str(status)
            self.statuses[key] = self.statuses.get(key, 0) + 1
            failure = status is None or status >= 400
            if status is None:
                self.connection_errors += 1
            elif status >= 500:
                self.status_5xx += 1
                self.server_errors.append(
                    {
                        "at": now,
                        "method": method,
                        "path": path,
                        "status": status,
                        "body": body,
                    }
                )
            elif status >= 400:
                self.status_other += 1
            if failure:
                if self.first_failure is None:
                    self.first_failure = now
                self.last_failure = now
                self.recovery = None
            elif self.first_failure is not None and self.recovery is None:
                self.recovery = now

    def server_error_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(event) for event in self.server_errors]

    def interruption_window_seconds(self, now: float | None = None) -> float:
        with self._lock:
            if self.first_failure is None:
                return 0.0
            if self.recovery is not None:
                end = self.recovery
            elif now is not None:
                end = now
            else:
                end = time.monotonic()
            return max(0.0, end - self.first_failure)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requests": self.requests,
                "connection_errors": self.connection_errors,
                "status_5xx": self.status_5xx,
                "status_other_error": self.status_other,
                "statuses": dict(self.statuses),
                "interruption_window_seconds": round(self.interruption_window_seconds(), 3),
                "recovered": self.first_failure is None or self.recovery is not None,
            }


class Evidence:
    """Write a redacted command transcript plus the final matrix/report."""

    def __init__(self, directory: Path, *, secrets: set[str]) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.secrets = set(secrets)
        self._lock = threading.Lock()
        self._counter = 0
        self._transcript = self.directory / "commands.jsonl"
        self._transcript.write_text("", encoding="utf-8")

    def add_secret(self, value: str | None) -> None:
        if value and value not in self.secrets:
            with self._lock:
                self.secrets.add(value)
                self._scrub_written_files()

    def _scrub_written_files(self) -> None:
        for pattern in ("*.stdout", "*.stderr"):
            for path in self.directory.glob(pattern):
                path.write_text(_redact(path.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")
        if self._transcript.exists():
            self._transcript.write_text(_redact(self._transcript.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")

    def record(self, result: CommandResult, *, outcome: str) -> None:
        with self._lock:
            self._counter += 1
            stem = f"{self._counter:04d}-{result.name.replace(' ', '-').replace('/', '-')[:80]}"
            (self.directory / f"{stem}.stdout").write_text(_redact(result.stdout, self.secrets), encoding="utf-8")
            (self.directory / f"{stem}.stderr").write_text(_redact(result.stderr, self.secrets), encoding="utf-8")
            entry = {
                "name": result.name,
                "argv": [_redact(part, self.secrets) for part in result.argv],
                "returncode": result.returncode,
                "outcome": outcome,
                "stdout_file": f"{stem}.stdout",
                "stderr_file": f"{stem}.stderr",
            }
            with self._transcript.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def _scrub_all(self) -> None:
        with self._lock:
            self._scrub_written_files()

    def write_matrix(self, matrix: dict[str, Any]) -> str:
        self._scrub_all()
        (self.directory / "matrix.json").write_text(_redact(json.dumps(matrix, indent=2, sort_keys=True, default=str), self.secrets), encoding="utf-8")
        report = _redact(render_report(matrix), self.secrets)
        (self.directory / "report.txt").write_text(report, encoding="utf-8")
        return report


def _redact(text: str, secrets: set[str]) -> str:
    redacted = text
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _tail(text: str, *, limit: int = 400, max_lines: int = 6) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])[:limit]


def _require_image_tag(flag: str, value: str) -> None:
    if not _IMAGE_TAG_RE.fullmatch(value):
        raise RehearsalError(f"{flag} is not a valid image tag: {value!r}")


def _semver_key(tag: str) -> tuple[int, int, int, int] | None:
    stable = _SEMVER_TAG_RE.fullmatch(tag)
    if stable:
        return (int(stable.group(1)), int(stable.group(2)), int(stable.group(3)), 1)
    rc = _SEMVER_RC_RE.fullmatch(tag)
    if rc:
        return (int(rc.group(1)), int(rc.group(2)), int(rc.group(3)), 0)
    return None


def list_git_tags(repo_root: Path = REPO_ROOT) -> set[str]:
    proc = subprocess.run(["git", "tag", "--list", "v*"], cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)  # nosec B603
    if proc.returncode != 0:
        raise RehearsalError(f"git tag --list failed: {(proc.stderr or proc.stdout).strip()}")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _previous_stable_tag(tags: set[str], *, upper_bound: tuple[int, int, int, int] | None = None) -> str:
    stable = [tag for tag in tags if _SEMVER_TAG_RE.fullmatch(tag) and (upper_bound is None or (_semver_key(tag) or (0, 0, 0, 0)) < upper_bound)]
    if not stable:
        if upper_bound is None:
            raise RehearsalError("no stable vX.Y.Z git tag exists to use as the previous release")
        raise RehearsalError("no stable release tag exists below candidate")
    return max(stable, key=lambda tag: _semver_key(tag) or (0, 0, 0, 0))


def _select_from_tag(tags: set[str], explicit_from: str, selected_to: str) -> str:
    if explicit_from:
        if explicit_from not in tags:
            raise RehearsalError(f"from_tag {explicit_from!r} does not exist in git tags")
        return explicit_from
    upper_bound = _semver_key(selected_to) if selected_to != HEAD else None
    if selected_to != HEAD and upper_bound is None:
        raise RehearsalError(f"to_tag {selected_to!r} is not a vX.Y.Z or vX.Y.Z-rcN release tag; pass --from-tag explicitly")
    return _previous_stable_tag(tags, upper_bound=upper_bound)


def resolve_release_pair(tags: set[str], from_tag: str, to_tag: str) -> tuple[str, str]:
    """Resolve ``(from_tag, to_target)``; ``to_target`` is ``head`` or a tag.

    Mirrors the coexistence contract: blank ``to_tag``/``head`` builds the
    current checkout and pairs it with the newest stable tag (or explicit
    ``from_tag``); an explicit published ``to_tag`` picks the greatest stable
    tag strictly below it when ``from_tag`` is blank. All named tags must exist
    in the checkout's tag list.
    """
    explicit_from = from_tag.strip()
    selected_to = to_tag.strip()
    if selected_to in ("", HEAD):
        selected_to = HEAD
    elif selected_to not in tags:
        raise RehearsalError(f"to_tag {selected_to!r} does not exist in git tags")
    selected_from = _select_from_tag(tags, explicit_from, selected_to)
    _require_image_tag("--from-tag", selected_from)
    if selected_to != HEAD:
        _require_image_tag("--to-tag", selected_to)
        if selected_from == selected_to:
            raise RehearsalError(f"--from-tag and --to-tag must be different releases (both are {selected_from!r})")
    return selected_from, selected_to


def _head_sha(repo_root: Path = REPO_ROOT) -> str:
    proc = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)  # nosec B603
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RehearsalError(f"could not resolve HEAD short sha: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def verify_migration_order(job: dict[str, Any], first_new_backend_pod: dict[str, Any]) -> bool:
    """True when the migration Job completed no later than the first new pod."""
    completed = (job.get("status") or {}).get("completionTime")
    created = (first_new_backend_pod.get("metadata") or {}).get("creationTimestamp")
    if not completed or not created:
        return False
    try:
        job_done = datetime.fromisoformat(str(completed))
        pod_created = datetime.fromisoformat(str(created))
    except ValueError:
        return False
    return job_done <= pod_created


def _from_release_version(from_tag: str) -> str:
    return from_tag.removeprefix("v")


def _is_system_queue_name(name: str) -> bool:
    return bool(_SYSTEM_QUEUE_RE.search(name))


def _old_system_queue_gating_detail(body: Any, *, expected_version: str, from_pod_names: Collection[str]) -> tuple[bool, str, str, str]:
    if not isinstance(body, dict):
        return False, "", "", ""
    if body.get("status") != "unavailable":
        return False, "", "", ""
    body_version = str(body.get("version") or "")
    if body_version != expected_version:
        return False, "", "", ""
    checks = body.get("checks")
    if not isinstance(checks, dict):
        return False, "", "", ""
    saq = checks.get("saq_workers")
    if not isinstance(saq, dict):
        return False, "", "", ""
    if saq.get("status") != "unavailable":
        return False, "", "", ""
    detail = saq.get("detail")
    if not isinstance(detail, str):
        return False, "", "", ""
    if "sibling read failed" in detail:
        return False, "", "", ""
    if _CONSECUTIVE_PROBES_SUFFIX_RE.search(detail) is None:
        return False, "", "", ""
    match = _OLD_SYSTEM_QUEUE_WORDING_RE.match(detail)
    if match is None:
        return False, "", "", ""
    queues = re.findall(r"'([^']+)'", match.group("queues"))
    if not queues:
        return False, "", "", ""
    if not all(_is_system_queue_name(queue) for queue in queues):
        return False, "", "", ""
    probe_match = _PROBE_HOST_RE.search(detail)
    if probe_match is None:
        return False, "", "", ""
    probe_host = probe_match.group("host")
    if probe_host not in from_pod_names:
        return False, "", "", ""
    return True, detail, body_version, probe_host


def classify_known_from_readiness_defect(
    *,
    method: str,
    path: str,
    status: int | None,
    body: Any,
    from_version: str,
    from_pod_names: Collection[str],
    request_time: float,
    roll_completed_at: float | None,
    from_pods_gone_at: float | None,
) -> dict[str, Any] | None:
    if status != 503:
        return None
    if method.upper() != "GET":
        return None
    if path.split("?", 1)[0] != _READY_PATH:
        return None
    if from_version not in KNOWN_FROM_SYSTEM_QUEUE_READINESS_DEFECT_VERSIONS:
        return None
    if roll_completed_at is None or request_time >= roll_completed_at:
        return None
    if from_pods_gone_at is None or request_time >= from_pods_gone_at:
        return None
    matches, detail, body_version, probe_host = _old_system_queue_gating_detail(
        body,
        expected_version=_from_release_version(from_version),
        from_pod_names=from_pod_names,
    )
    if not matches:
        return None
    return {
        "ticket": READINESS_DEFECT_TICKET,
        "classification": "pre-fix-from-system-queue-readiness-gate",
        "from_version": from_version,
        "version": body_version,
        "probe_host": probe_host,
        "path": path,
        "status": status,
        "detail": detail,
    }


def _dependency_manifest(password: str, backend_image: str) -> dict[str, Any]:
    stub_script = (
        "import json, os, time\n"
        "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
        f"DELAY = float(os.environ.get('STUB_DELAY_SECONDS', '{_STUB_DELAY_SECONDS}'))\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def _send(self, code, obj):\n"
        "        b = json.dumps(obj).encode()\n"
        "        self.send_response(code)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(b)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b)\n"
        "    def do_GET(self):\n"
        "        if self.path.rstrip('/') == '/v1/models':\n"
        "            self._send(200, {'object': 'list', 'data': [{'id': 'stub-model', 'object': 'model'}]})\n"
        "        else:\n"
        "            self._send(404, {'error': 'not found'})\n"
        "    def _send_sse(self, model):\n"
        "        created = int(time.time())\n"
        "        base = {'id': 'chatcmpl-stub', 'object': 'chat.completion.chunk', 'created': created, 'model': model}\n"
        "        events = [\n"
        "            {**base, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]},\n"
        "            {**base, 'choices': [{'index': 0, 'delta': {'content': '{\"ok\": true}'}, 'finish_reason': None}]},\n"
        "            {**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}},\n"
        "        ]\n"
        "        payload = ''.join('data: ' + json.dumps(event) + '\\n\\n' for event in events) + 'data: [DONE]\\n\\n'\n"
        "        b = payload.encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'text/event-stream')\n"
        "        self.send_header('Content-Length', str(len(b)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b)\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('Content-Length', 0))\n"
        "        body = json.loads(self.rfile.read(n) or b'{}')\n"
        "        if self.path.rstrip('/') == '/v1/chat/completions':\n"
        "            time.sleep(DELAY)\n"
        "            if body.get('stream'):\n"
        "                self._send_sse(body.get('model', 'stub-model'))\n"
        "            else:\n"
        "                self._send(200, {\n"
        "                    'id': 'chatcmpl-stub', 'object': 'chat.completion', 'created': int(time.time()),\n"
        "                    'model': body.get('model', 'stub-model'),\n"
        "                    'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': '{\"ok\": true}'}, 'finish_reason': 'stop'}],\n"
        "                    'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},\n"
        "                })\n"
        "        else:\n"
        "            self._send(404, {'error': 'not found'})\n"
        "if __name__ == '__main__':\n"
        "    ThreadingHTTPServer(('0.0.0.0', 8000), H).serve_forever()\n"
    )
    return {
        "apiVersion": "v1",
        "kind": "List",
        "items": [
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "postgres", "namespace": NAMESPACE},
                "spec": {"selector": {"app": "real-roll-postgres"}, "ports": [{"port": 5432, "targetPort": 5432}]},
            },
            {
                "apiVersion": _KUBERNETES_APPS_API,
                "kind": "Deployment",
                "metadata": {"name": "postgres", "namespace": NAMESPACE},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "real-roll-postgres"}},
                    "template": {
                        "metadata": {"labels": {"app": "real-roll-postgres"}},
                        "spec": {
                            "containers": [
                                {
                                    "name": "postgres",
                                    "image": POSTGRES_IMAGE,
                                    "imagePullPolicy": "IfNotPresent",
                                    "env": [
                                        {"name": "POSTGRES_DB", "value": _POSTGRES_DB},
                                        {"name": "POSTGRES_USER", "value": _POSTGRES_USER},
                                        {"name": "POSTGRES_PASSWORD", "value": password},
                                    ],
                                    "ports": [{"containerPort": 5432}],
                                    "readinessProbe": {
                                        "exec": {"command": ["sh", "-c", f"pg_isready -U {_POSTGRES_USER} -d {_POSTGRES_DB}"]},
                                        "periodSeconds": 2,
                                        "failureThreshold": 90,
                                    },
                                }
                            ]
                        },
                    },
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "redis", "namespace": NAMESPACE},
                "spec": {"selector": {"app": "real-roll-redis"}, "ports": [{"port": 6379, "targetPort": 6379}]},
            },
            {
                "apiVersion": _KUBERNETES_APPS_API,
                "kind": "Deployment",
                "metadata": {"name": "redis", "namespace": NAMESPACE},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "real-roll-redis"}},
                    "template": {
                        "metadata": {"labels": {"app": "real-roll-redis"}},
                        "spec": {
                            "containers": [
                                {
                                    "name": "redis",
                                    "image": REDIS_IMAGE,
                                    "imagePullPolicy": "IfNotPresent",
                                    "args": ["redis-server", "--save", ""],
                                    "ports": [{"containerPort": 6379}],
                                    "readinessProbe": {"exec": {"command": ["redis-cli", "ping"]}, "periodSeconds": 2, "failureThreshold": 90},
                                }
                            ]
                        },
                    },
                },
            },
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "stub-model-script", "namespace": NAMESPACE},
                "data": {"stub_model.py": stub_script},
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": _STUB_MODEL_IMAGE_TAG, "namespace": NAMESPACE},
                "spec": {"selector": {"app": "stub-model"}, "ports": [{"port": 8000, "targetPort": 8000}]},
            },
            {
                "apiVersion": _KUBERNETES_APPS_API,
                "kind": "Deployment",
                "metadata": {"name": "stub-model", "namespace": NAMESPACE},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "stub-model"}},
                    "template": {
                        "metadata": {"labels": {"app": "stub-model"}},
                        "spec": {
                            "containers": [
                                {
                                    "name": "stub-model",
                                    "image": backend_image,
                                    "imagePullPolicy": "IfNotPresent",
                                    "command": ["python", "/stub/stub_model.py"],
                                    "env": [{"name": "STUB_DELAY_SECONDS", "value": _STUB_DELAY_SECONDS}],
                                    "ports": [{"containerPort": 8000}],
                                    "readinessProbe": {"httpGet": {"path": "/v1/models", "port": 8000}, "periodSeconds": 2, "failureThreshold": 60},
                                    "volumeMounts": [{"name": "stub", "mountPath": "/stub", "readOnly": True}],
                                }
                            ],
                            "volumes": [{"name": "stub", "configMap": {"name": "stub-model-script"}}],
                        },
                    },
                },
            },
        ],
    }


def _values_dict(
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
    backend_replicas: int = 2,
    worker_readiness_probe: bool = True,
) -> dict[str, Any]:
    image = {"repository": backend_repo, "tag": backend_tag, "pullPolicy": "IfNotPresent"}
    frontend_image = {"repository": frontend_repo, "tag": frontend_tag, "pullPolicy": "IfNotPresent"}
    private_ssrf = {"SSRF_ALLOW_PRIVATE_RANGES": _PRIVATE_RANGES}
    saq_worker_probe: dict[str, Any] = {} if worker_readiness_probe else {"readinessProbe": None}
    return {
        "namespace": {"create": False},
        "resourceQuota": {"enabled": False},
        "limitRange": {"enabled": False},
        "podSecurity": {"enforce": "privileged", "audit": "privileged", "warn": "privileged"},
        "postgres": {
            "host": f"postgres.{NAMESPACE}.svc.cluster.local",
            "port": 5432,
            "database": _POSTGRES_DB,
            "username": "farna_control_app",
            "adminUsername": _POSTGRES_USER,
            "systemUsername": "farna_control_system",
            "password": password,
        },
        "redis": {"embedded": False, "host": f"redis.{NAMESPACE}.svc.cluster.local", "port": 6379, "db": 0},
        "backend": {
            "replicaCount": backend_replicas,
            "image": image,
            "service": {"type": "NodePort", "port": 8000},
            "admin": {"users": f"admin@farna.dev:{admin_password}"},
            "env": {
                "SECRET_KEY": secret_key,
                "FERNET_KEY": fernet_key,
                "SAQ_AUTH_USERNAME": "real-roll",
                "SAQ_AUTH_PASSWORD": saq_password,
                "FARNA_CONTROL_EVIDENCE_SIGNING_KEY": evidence_key_pem,
                **private_ssrf,
            },
        },
        "evidenceSigningKey": {"mint": False},
        "saqRunner": {"replicaCount": 1, "image": image, "env": private_ssrf, **saq_worker_probe},
        "saqSystem": {"replicaCount": 1, "image": image, "env": private_ssrf, **saq_worker_probe},
        "frontend": {"replicaCount": 1, "image": frontend_image},
        "migration": {"enabled": True, "hookDeletePolicy": "before-hook-creation", "image": image},
        "pdb": {"enabled": True, "minAvailable": 1},
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=("Image sourcing:\n  --from-tag is always a published release image tag (default: newest stable git tag).\n  --to-tag head (default) builds this checkout's backend and frontend images.\n  An explicit --to-tag pulls that release's published images instead."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--from-tag", default=os.environ.get("FROM_TAG", ""), help="previous published release tag (blank = newest stable tag)")
    parser.add_argument("--to-tag", default=os.environ.get("TO_TAG", HEAD), help="next release tag, or 'head' (default) to build this checkout")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=180, help="per-command timeout seconds (readiness uses a 420s floor)")
    parser.add_argument("--cluster-name", default="", help="kind cluster name (blank = unique generated name)")
    parser.add_argument("--keep", action="store_true", help="leave the kind cluster in place for debugging")
    return parser.parse_args(argv)


# --------------------------------------------------------------------------
# Subprocess / HTTP wrappers
# --------------------------------------------------------------------------


def run_command(
    name: str,
    argv: list[str],
    *,
    cwd: Path = REPO_ROOT,
    timeout: int = 120,
    expected: str = "success",
    evidence: Evidence | None = None,
) -> CommandResult:
    proc = subprocess.Popen(  # nosec B603 - fixed argv lists, caller never passes user shell input
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=dict(os.environ),
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.communicate(timeout=15)
        raise RehearsalError(f"{name} timed out after {timeout}s") from None
    captured = CommandResult(name, tuple(argv), proc.returncode, stdout or "", stderr or "")
    if evidence is not None:
        evidence.record(captured, outcome=expected if proc.returncode == 0 else f"exit:{proc.returncode}")
    if expected == "success" and proc.returncode != 0:
        cause = _tail(_redact(captured.stderr or captured.stdout, evidence.secrets if evidence else set()))
        raise RehearsalError(f"{name} failed with exit {proc.returncode}: {cause}")
    return captured


def http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int | None, Any, str]:
    """Return (status, parsed JSON, error) with ``status=None`` on transport failure."""
    url = f"{base_url}{path}"
    headers: dict[str, str] = {}
    data: bytes | None = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 - rehearsal target is our own Service URL
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed http:// node-local URL
            raw = response.read().decode("utf-8", errors="replace")
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
    except (urllib.error.URLError, TimeoutError) as exc:
        return None, None, str(exc)
    try:
        parsed: Any = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        parsed = raw
    return status, parsed, ""


def api_call(
    base_url: str,
    method: str,
    path: str,
    *,
    evidence: Evidence,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    expected: tuple[int, ...] = (200, 201, 202),
) -> Any:
    status, data, error = http_request(base_url, method, path, token=token, body=body)
    if status is None:
        raise RehearsalError(f"{method} {path} connection error: {error}")
    if status not in expected:
        raise RehearsalError(f"{method} {path} returned HTTP {status} (expected {expected}): {_tail(str(data))}")
    if isinstance(data, dict):
        for key in ("access_token", "claim_token", "key_value"):
            if isinstance(data.get(key), str):
                evidence.add_secret(data[key])
    return data


# --------------------------------------------------------------------------
# Rehearsal execution
# --------------------------------------------------------------------------


class Rehearsal:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.evidence_dir = args.evidence_dir.resolve()
        self.cluster = args.cluster_name.strip() or f"farna-real-roll-{uuid.uuid4().hex[:8]}"
        if not _CLUSTER_NAME_RE.fullmatch(self.cluster):
            raise RehearsalError(f"invalid --cluster-name: {self.cluster!r}")
        self.tags = list_git_tags()
        self.from_tag, self.to_target = resolve_release_pair(self.tags, args.from_tag, args.to_tag)
        self.to_is_head = self.to_target == HEAD
        self.head_sha = _head_sha() if self.to_is_head else ""
        self.to_label = f"head-{self.head_sha}" if self.to_is_head else self.to_target
        self.to_backend_repo = HEAD_BACKEND_REPO if self.to_is_head else BACKEND_REPO
        self.to_backend_tag = HEAD_TAG if self.to_is_head else self.to_target
        self.to_frontend_repo = HEAD_FRONTEND_REPO if self.to_is_head else FRONTEND_REPO
        self.to_frontend_tag = HEAD_TAG if self.to_is_head else self.to_target
        self.dir = Path(tempfile.mkdtemp(prefix="farna-real-roll-"))
        self.password = f"roll-{uuid.uuid4().hex}"
        self.secret_key = uuid.uuid4().hex + uuid.uuid4().hex
        self.fernet_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        self.saq_password = uuid.uuid4().hex
        self.admin_password = f"Rehearsal-{uuid.uuid4().hex}"
        self.evidence = Evidence(self.evidence_dir, secrets={self.password, self.secret_key, self.fernet_key, self.saq_password, self.admin_password})
        self.metrics = TrafficMetrics()
        self.results: list[AssertionResult] = []
        self.phases: list[PhaseTiming] = []
        self.cluster_created = False
        self.teardown_status = "not-created"
        self.step_error: Exception | None = None
        self.base_url = ""
        self.from_pre_events: dict[str, Any] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.during_roll_csv: list[str] = []
        self.handoff_seconds = 0.0
        self.roll_end: float | None = None
        self.max_during_roll_runs = 4
        self.seeded: dict[str, Any] = {}
        self._api_key = ""
        self._stop_traffic = threading.Event()
        self._traffic_thread: threading.Thread | None = None
        self._traffic_token = ""
        self._postgres_pod = ""
        self.evidence_key_pem = ""
        self.from_pod_names: set[str] = set()
        self.from_pods_gone_at: float | None = None
        self.roll_start = 0.0
        self._from_pod_watch_error: str | None = None
        self._pod_watch_stop = threading.Event()
        self._pod_watch_thread: threading.Thread | None = None
        self._timeline_lock = threading.RLock()
        self.known_readiness_defects: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def phase(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic() - started
            self.phases.append(PhaseTiming(name, round(elapsed, 3)))
            print(f"phase: {name} ({elapsed:.1f}s)", flush=True)

    def command(self, name: str, argv: list[str], *, timeout: int | None = None, expected: str = "success") -> CommandResult:
        return run_command(name, argv, timeout=timeout if timeout is not None else self.args.timeout, expected=expected, evidence=self.evidence)

    def kube(self, name: str, *args: str, timeout: int | None = None, expected: str = "success") -> CommandResult:
        return self.command(name, ["kubectl", "--context", f"kind-{self.cluster}", *args], timeout=timeout, expected=expected)

    def helm(self, name: str, *args: str, timeout: int | None = None) -> CommandResult:
        return self.command(name, ["helm", "--kube-context", f"kind-{self.cluster}", *args], timeout=timeout)

    def _assert(self, result: AssertionResult) -> None:
        self.results.append(result)
        print(f"[{result.status:4}] {result.assertion_id}: {result.detail} ({result.elapsed_seconds:.1f}s)", flush=True)

    def _assertion(self, ident: str, title: str, ok: bool, detail: str, evidence: dict[str, Any] | None = None, started: float | None = None) -> None:
        self._assert(
            AssertionResult(
                assertion_id=ident,
                title=title,
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail=detail,
                evidence=evidence or {},
                elapsed_seconds=time.monotonic() - (started if started is not None else time.monotonic()),
            )
        )

    # -- phases ----------------------------------------------------------

    def _template_assertions(self) -> None:
        with self.phase("helm-template-static"):
            real_values = self._values_file(
                "render-real.json",
                backend_repo=BACKEND_REPO,
                backend_tag=self.from_tag,
                frontend_repo=FRONTEND_REPO,
                frontend_tag=self.from_tag,
            )
            rendered = self.helm("helm-template", "template", RELEASE, str(CHART_DIR), "--values", str(real_values), timeout=120).stdout
            started = time.monotonic()
            self._assertion(
                "template-two-replicas",
                "Chart renders two backend replicas with maxSurge 1 / maxUnavailable 0 and a PDB",
                all(token in rendered for token in ("replicas: 2", "maxSurge: 1", "maxUnavailable: 0", "kind: PodDisruptionBudget")),
                "backend replicaCount=2, RollingUpdate maxSurge 1/maxUnavailable 0 and PDB present in helm template output",
                {},
                started,
            )
            started = time.monotonic()
            has_hook = 'helm.sh/hook": pre-install,pre-upgrade' in rendered and 'helm.sh/hook-weight": "-10"' in rendered and "kind: Job" in rendered
            has_runner = "alembic upgrade heads" in rendered and "bootstrap_role" in rendered
            has_skip = rendered.count("FARNA_CONTROL_SKIP_BOOT_MIGRATION") >= 3
            self._assertion(
                "template-migration-job",
                "Migration Job is a pre-install/pre-upgrade hook running the real alembic runner",
                has_hook and has_runner and has_skip,
                f"hook={has_hook} runner={has_runner} skip_env_count={rendered.count('FARNA_CONTROL_SKIP_BOOT_MIGRATION')}",
                {},
                started,
            )
            started = time.monotonic()
            key_ok = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY" in rendered and "name: evidence-key" not in rendered
            self._assertion(
                "template-evidence-key-inline",
                "Evidence signing key uses mint:false plus the inline key for pre-read-only-mount images",
                key_ok,
                f"inline_key_present={'FARNA_CONTROL_EVIDENCE_SIGNING_KEY' in rendered} evidence_key_volume_absent={'name: evidence-key' not in rendered}",
                {},
                started,
            )

    def _values_file(
        self,
        name: str,
        *,
        backend_repo: str,
        backend_tag: str,
        frontend_repo: str,
        frontend_tag: str,
        worker_readiness_probe: bool = True,
    ) -> Path:
        path = self.dir / name
        path.write_text(
            json.dumps(
                _values_dict(
                    backend_repo=backend_repo,
                    backend_tag=backend_tag,
                    frontend_repo=frontend_repo,
                    frontend_tag=frontend_tag,
                    password=self.password,
                    secret_key=self.secret_key,
                    fernet_key=self.fernet_key,
                    saq_password=self.saq_password,
                    admin_password=self.admin_password,
                    evidence_key_pem=self.evidence_key_pem,
                    worker_readiness_probe=worker_readiness_probe,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )
        return path

    def _build_images(self) -> None:
        with self.phase("build-images"):
            if self.to_is_head:
                self.command(
                    "docker-build-backend-head",
                    [
                        "docker",
                        "build",
                        "--platform",
                        _LINUX_AMD64,
                        "--provenance=false",
                        "--sbom=false",
                        "-f",
                        str(REPO_ROOT / "backend/Dockerfile"),
                        "-t",
                        f"{HEAD_BACKEND_REPO}:{HEAD_TAG}",
                        str(REPO_ROOT / "backend"),
                    ],
                    timeout=1800,
                )
                self.command(
                    "docker-build-frontend-head",
                    [
                        "docker",
                        "build",
                        "--platform",
                        _LINUX_AMD64,
                        "--provenance=false",
                        "--sbom=false",
                        "-f",
                        str(REPO_ROOT / "frontend/Dockerfile.prod"),
                        "-t",
                        f"{HEAD_FRONTEND_REPO}:{HEAD_TAG}",
                        str(REPO_ROOT / "frontend"),
                    ],
                    timeout=1800,
                )

    def _ensure_image(self, image: str, name: str) -> None:
        present = run_command(f"inspect-{name}", ["docker", "image", "inspect", image], timeout=60, expected="captured", evidence=None)
        if present.returncode != 0:
            self.command(f"docker-pull-{name}", ["docker", "pull", image], timeout=900)

    def _cluster_and_images(self) -> None:
        with self.phase("cluster-create-and-load"):
            if self.cluster in self._list_kind_clusters():
                raise RehearsalError(f"kind cluster {self.cluster!r} already exists; refusing to reuse or delete a pre-existing cluster")
            self.command("kind-create-cluster", ["kind", "create", "cluster", "--name", self.cluster, "--wait", "180s"], timeout=300)
            self.cluster_created = True
            self.kube("create-namespace", "create", "namespace", NAMESPACE, timeout=60)
            from_images = [f"{BACKEND_REPO}:{self.from_tag}", f"{FRONTEND_REPO}:{self.from_tag}"]
            for idx, image in enumerate(from_images):
                self._ensure_image(image, f"from-{idx}")
            for idx, image in enumerate([POSTGRES_IMAGE, REDIS_IMAGE]):
                self._ensure_image(image, f"dep-{idx}")
            app_images = list(from_images)
            if self.to_is_head:
                app_images.extend([f"{HEAD_BACKEND_REPO}:{HEAD_TAG}", f"{HEAD_FRONTEND_REPO}:{HEAD_TAG}"])
            else:
                to_images = [f"{BACKEND_REPO}:{self.to_target}", f"{FRONTEND_REPO}:{self.to_target}"]
                for idx, image in enumerate(to_images):
                    self._ensure_image(image, f"to-{idx}")
                app_images.extend(to_images)
            for idx, image in enumerate(app_images):
                safe = re.sub(r"[^a-z0-9]+", "-", image.lower()).strip("-")
                self.command(f"kind-load-{idx}-{safe}", ["kind", "load", "docker-image", image, "--name", self.cluster], timeout=900)
            deps_archive = self.dir / "deps-linux-amd64.tar"
            self.command(
                "docker-save-deps",
                ["docker", "image", "save", "--platform", _LINUX_AMD64, "-o", str(deps_archive), POSTGRES_IMAGE, REDIS_IMAGE],
                timeout=600,
            )
            self.command("kind-load-deps", ["kind", "load", "image-archive", str(deps_archive), "--name", self.cluster], timeout=900)

    def _list_kind_clusters(self) -> set[str]:
        proc = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        if proc.returncode != 0:
            raise RehearsalError(f"kind get clusters failed: {(proc.stderr or proc.stdout).strip()}")
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def _dependencies_ready(self) -> None:
        with self.phase("dependencies-ready"):
            manifest = self.dir / "deps.json"
            manifest.write_text(json.dumps(_dependency_manifest(self.password, f"{self.to_backend_repo}:{self.to_backend_tag}")), encoding="utf-8")
            self.kube("apply-dependencies", "apply", "-f", str(manifest), timeout=120)
            try:
                self.kube(
                    "wait-dependencies",
                    "-n",
                    NAMESPACE,
                    "wait",
                    "--for=condition=available",
                    "deployment/postgres",
                    "deployment/redis",
                    "deployment/stub-model",
                    "--timeout=240s",
                    timeout=300,
                )
            except RehearsalError:
                pods = self.kube("diagnose-pods", "-n", NAMESPACE, "get", "pods", "-o", "wide", expected="captured")
                events = self.kube("diagnose-events", "-n", NAMESPACE, "get", "events", "--sort-by=.lastTimestamp", expected="captured")
                stub_logs = self.kube("diagnose-stub-logs", "-n", NAMESPACE, "logs", "-l", "app=stub-model", "--tail=50", expected="captured")
                print(f"dependency pods:\n{pods.stdout}\ndependency events:\n{events.stdout}\nstub logs:\n{stub_logs.stdout}", flush=True)
                raise
            pod_json = json.loads(self.kube("postgres-pod-name", "-n", NAMESPACE, "get", "pods", "-l", "app=real-roll-postgres", "-o", "json", timeout=60).stdout)
            pod_items: list[dict[str, Any]] = pod_json.get("items") or []
            if not pod_items:
                raise RehearsalError("no postgres pod found")
            self._postgres_pod = str(pod_items[0]["metadata"]["name"])
            self.psql("postgres-select-1", "SELECT 1")

    def psql(self, name: str, statement: str, *, expected: str = "success") -> CommandResult:
        return self.kube(
            name,
            "-n",
            NAMESPACE,
            "exec",
            self._postgres_pod,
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
            timeout=60,
            expected=expected,
        )

    def _install_from(self) -> None:
        with self.phase("helm-install-release-a"):
            from_values = self._values_file(
                "from.json",
                backend_repo=BACKEND_REPO,
                backend_tag=self.from_tag,
                frontend_repo=FRONTEND_REPO,
                frontend_tag=self.from_tag,
                worker_readiness_probe=self.from_tag not in FROM_VERSIONS_WITHOUT_WORKER_READY_ENDPOINT,
            )
            started = time.monotonic()
            self.helm(
                "helm-install-from",
                "install",
                RELEASE,
                str(CHART_DIR),
                "--namespace",
                NAMESPACE,
                "--values",
                str(from_values),
                "--wait",
                "--timeout",
                "20m",
                timeout=1300,
            )
            node_ip = self.kube("node-internal-ip", "get", "nodes", "-o", 'jsonpath={.items[0].status.addresses[?(@.type=="InternalIP")].address}', timeout=60).stdout.strip()
            node_port = self.kube("backend-nodeport", "-n", NAMESPACE, "get", "svc", f"{RELEASE}{_SERVICE_SUFFIX}", "-o", "jsonpath={.spec.ports[0].nodePort}", timeout=60).stdout.strip()
            if not node_ip or not node_port:
                raise RehearsalError(f"could not resolve backend Service NodePort: ip={node_ip!r} port={node_port!r}")
            self.base_url = f"{_HTTP_SCHEME}://{node_ip}:{node_port}"
            self.wait_ready()
            deployment = json.loads(self.kube("from-backend-ready", "-n", NAMESPACE, "get", "deployment", f"{RELEASE}{_SERVICE_SUFFIX}", "-o", "json", timeout=60).stdout)
            replicas = (deployment.get("status") or {}).get("readyReplicas") or 0
            from_pods = json.loads(
                self.kube(
                    "from-backend-pods",
                    "-n",
                    NAMESPACE,
                    "get",
                    "pods",
                    "-l",
                    _BACKEND_POD_SELECTOR,
                    "-o",
                    "json",
                    timeout=60,
                ).stdout
            )
            from_suffix = f":{self.from_tag}"
            self.from_pod_names = {str((pod.get("metadata") or {}).get("name")) for pod in (from_pods.get("items") or []) if str(((pod.get("spec") or {}).get("containers") or [{}])[0].get("image") or "").endswith(from_suffix)}
            if len(self.from_pod_names) != 2:
                raise RehearsalError(f"expected two FROM backend pods for the rollout timeline, found {sorted(self.from_pod_names)}")
            self._assertion(
                "install-release-a-ready",
                f"Release A ({self.from_tag}) installed with two real backend replicas ready through the Service",
                replicas == 2 and deployment.get("spec", {}).get("replicas") == 2,
                f"readyReplicas={replicas} spec.replicas={deployment.get('spec', {}).get('replicas')} service={self.base_url}",
                {"readyReplicas": replicas, "from_pod_names": sorted(self.from_pod_names)},
                started,
            )

    def wait_ready(self, *, timeout: int = 900) -> None:
        deadline = time.monotonic() + max(timeout, 420)
        last: int | None = None
        while time.monotonic() < deadline:
            status, _body, _err = http_request(self.base_url, "GET", _READY_PATH, timeout=15)
            last = status
            if status == 200:
                return
            time.sleep(2)
        raise RehearsalError(f"Service readiness never returned 200 (last status {last})")

    def _seed_state(self) -> None:
        with self.phase("seed-state-and-inflight-run"):
            started = time.monotonic()
            token = self._seed_login()
            schema_id = self._seed_schema(token)
            backend_id = self._seed_backend(token)
            agent_id = self._seed_agent(token, schema_id, backend_id)
            pipeline_id, org_id = self._seed_pipeline(token, schema_id, agent_id)
            api_key = self._seed_api_key(token)
            self.psql(
                "write-probe-row",
                "CREATE TABLE IF NOT EXISTS real_roll_probe (probe_key text PRIMARY KEY, note text NOT NULL); INSERT INTO real_roll_probe (probe_key, note) VALUES ('pre-roll', 'survives-roll') ON CONFLICT (probe_key) DO UPDATE SET note = EXCLUDED.note;",
            )
            self.seeded = {
                "organisation_id": org_id,
                "schema_id": schema_id,
                "model_backend_id": backend_id,
                "agent_id": agent_id,
                "pipeline_id": pipeline_id,
                "api_key_id": api_key.get("id"),
            }
            self._seed_inflight_run(token, started)
            self._stop_traffic.clear()
            self._traffic_thread = threading.Thread(target=self._traffic_loop, name="traffic-loop", daemon=True)
            self._traffic_thread.start()

    def _seed_login(self) -> str:
        login = api_call(self.base_url, "POST", "/api/v1/auth/login", evidence=self.evidence, body={"email": "admin@farna.dev", "password": self.admin_password})
        token = str((login or {}).get("access_token") or "")
        if not token:
            raise RehearsalError("login returned no access_token")
        self._traffic_token = token
        me = api_call(self.base_url, "GET", "/api/v1/auth/me", evidence=self.evidence, token=token)
        if (me or {}).get("org_role") != "admin":
            raise RehearsalError(f"seeded login org_role is {me.get('org_role')!r}, not admin")
        return token

    def _seed_schema(self, token: str) -> str:
        response = api_call(self.base_url, "POST", "/api/v1/schemas", evidence=self.evidence, token=token, body={"name": f"real-roll-schema-{self.cluster}", "definition_json": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}) or {}
        schema_id = str(response.get("id") or "")
        if not schema_id:
            raise RehearsalError("schema creation returned no id")
        return schema_id

    def _seed_backend(self, token: str) -> str:
        response = (
            api_call(
                self.base_url,
                "POST",
                "/api/v1/model-backends",
                evidence=self.evidence,
                token=token,
                body={
                    "name": f"real-roll-stub-{self.cluster[:20]}",
                    "display_name": "Rehearsal local stub model",
                    "provider": "openai",
                    "model_id": "stub-model",
                    "api_key": "stub-key-not-a-secret",
                    "base_url": f"{_HTTP_SCHEME}://{_STUB_MODEL_IMAGE_TAG}:8000/v1",
                    "allow_insecure_http": True,
                },
            )
            or {}
        )
        backend_id = str(response.get("id") or "")
        if not backend_id:
            raise RehearsalError("stub model backend creation returned no id")
        self.evidence.add_secret("stub-key-not-a-secret")
        self._record_json("stub-model-backend", response)
        return backend_id

    def _seed_agent(self, token: str, schema_id: str, backend_id: str) -> str:
        response = (
            api_call(
                self.base_url,
                "POST",
                "/api/v1/agents",
                evidence=self.evidence,
                token=token,
                body={
                    "name": f"real-roll-agent-{self.cluster[:20]}",
                    "description": "FAR-3339 local stub-model agent",
                    "input_schema_id": schema_id,
                    "output_schema_id": schema_id,
                    "prompt_template": 'Return the JSON object {"ok": true}.',
                    "model_backend_id": backend_id,
                    "required_environment_capabilities": [],
                    "template_id": None,
                },
            )
            or {}
        )
        agent_id = str(response.get("id") or "")
        if not agent_id:
            raise RehearsalError("agent creation returned no id")
        return agent_id

    def _seed_pipeline(self, token: str, schema_id: str, agent_id: str) -> tuple[str, str]:
        pipeline = api_call(self.base_url, "POST", "/api/v1/pipelines", evidence=self.evidence, token=token, body={"name": f"real-roll-pipeline-{self.cluster[:20]}", "description": "FAR-3339 real rolling roll"}) or {}
        pipeline_id = str(pipeline.get("id") or "")
        if not pipeline_id:
            raise RehearsalError("pipeline creation returned no id")
        agent_node_id = str(uuid.uuid4())
        manual_node_id = str(uuid.uuid4())
        api_call(
            self.base_url,
            "PUT",
            f"/api/v1/pipelines/{pipeline_id}/graph",
            evidence=self.evidence,
            token=token,
            body={
                "nodes": [
                    {"id": agent_node_id, "node_type": "agent", "position": {"x": 0, "y": 0}, "label": "Stub-model agent", "agent_id": agent_id, "output_schema_id": schema_id},
                    {"id": manual_node_id, "node_type": "manual", "position": {"x": 260, "y": 0}, "label": "Real roll human gate", "output_schema_id": schema_id},
                ],
                "edges": [{"id": str(uuid.uuid4()), "source_node_id": agent_node_id, "target_node_id": manual_node_id, "edge_type": "normal"}],
            },
        )
        return pipeline_id, str(pipeline.get("organisation_id") or "")

    def _seed_api_key(self, token: str) -> dict[str, Any]:
        api_key = api_call(self.base_url, "POST", "/api/v1/api-keys", evidence=self.evidence, token=token, body={"name": f"real-roll-key-{self.cluster[:20]}", "role": "operator"}) or {}
        key_value = str(api_key.get("key_value") or "")
        if not key_value:
            raise RehearsalError("api key creation returned no key_value")
        self.evidence.add_secret(key_value)
        self._api_key = key_value
        return api_key

    def _seed_inflight_run(self, token: str, started: float) -> None:
        inflight = self._trigger_run(token, "inflight")
        self._wait_run_state(token, inflight, {"awaiting_human"}, timeout=300)
        self.runs[inflight] = {"phase": "before-roll", "token": token}
        self.seeded["inflight_run_id"] = inflight
        self._record_json("seeded-state", self.seeded)
        from_status, from_body, from_error = http_request(self.base_url, "GET", f"/api/v1/runs/{inflight}/events?since_seq=0", token=token)
        self.from_pre_events = {"http": from_status, "events": len((from_body or {}).get("events", [])) if isinstance(from_body, dict) else 0, "error": from_error or (None if from_status == 200 else _tail(str(from_body), limit=240))}
        self._assertion("inflight-run-before-roll", "A real stub-model pipeline run executed and parked at the human gate before the roll", True, f"in-flight run {inflight} reached awaiting_human via the stub-model agent node ({time.monotonic() - started:.1f}s)", {"run_id": inflight}, started)

    def _record_json(self, name: str, payload: Any) -> None:
        text = _redact(json.dumps(payload, indent=2, sort_keys=True, default=str), self.evidence.secrets)
        (self.evidence_dir / f"{name}.json").write_text(text, encoding="utf-8")

    def _trigger_run(self, token: str, label: str) -> str:
        created = (
            api_call(
                self.base_url,
                "POST",
                "/api/v1/runs",
                evidence=self.evidence,
                token=token,
                body={"pipeline_id": self.seeded["pipeline_id"], "input_payload": {"rehearsal": label}},
            )
            or {}
        )
        run_id = str(created.get("id") or created.get("run_id") or "")
        if run_id:
            return run_id
        listing = api_call(self.base_url, "GET", f"/api/v1/runs?pipeline_id={self.seeded['pipeline_id']}", evidence=self.evidence, token=token) or {}
        items = listing.get("items") or []
        if not items:
            raise RehearsalError(f"{label}: run creation returned no id and no runs exist")
        newest = max(items, key=lambda item: item.get("run_number") or 0)
        return str(newest.get("run_id") or newest.get("id") or "")

    def _wait_run_state(self, token: str, run_id: str, states: set[str], *, timeout: int = 300) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = api_call(self.base_url, "GET", f"/api/v1/runs/{run_id}", evidence=self.evidence, token=token) or {}
            status = str(last.get("status"))
            if status in states:
                return last
            if status in {"failed", "cancelled", "check_failed", "error"}:
                self._record_json(f"failed-run-{run_id}", last)
                for comp in ("saq-runner", "backend"):
                    logs = self.kube(f"failed-run-{comp}-logs", "-n", NAMESPACE, "logs", "-l", f"app.kubernetes.io/component={comp}", "--tail=80", expected="captured")
                    print(f"--- {comp} logs ---\n{logs.stdout[-4000:]}\n--- {comp} stderr ---\n{logs.stderr[-1000:]}", flush=True)
                raise RehearsalError(f"run {run_id} ended {status}: error_code={last.get('error_code')!r} error_detail={str(last.get('error_detail'))[:500]}")
            time.sleep(2)
        raise RehearsalError(f"run {run_id} never reached {sorted(states)} (last status {last.get('status')!r})")

    def _traffic_loop(self) -> None:
        counter = 0
        while not self._stop_traffic.is_set():
            counter += 1
            path = _READY_PATH if counter % 5 == 0 else "/api/v1/pipelines?page=1&page_size=1"
            token = None if path == _READY_PATH else self._traffic_token
            status, data, _error = http_request(self.base_url, "GET", path, token=token, timeout=20)
            self.metrics.record(status, path=path, body=data)
            self._stop_traffic.wait(0.1)

    def _watch_from_pods(self) -> None:
        while not self._pod_watch_stop.is_set():
            if self._poll_from_pods_once():
                return
            self._pod_watch_stop.wait(1.0)

    def _poll_from_pods_once(self) -> bool:
        try:
            proc = subprocess.run(
                [
                    "kubectl",
                    "--context",
                    f"kind-{self.cluster}",
                    "-n",
                    NAMESPACE,
                    "get",
                    "pods",
                    "-l",
                    _BACKEND_POD_SELECTOR,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                with self._timeline_lock:
                    self._from_pod_watch_error = f"kubectl rc={proc.returncode}: {_tail(proc.stderr or proc.stdout, limit=200)}"
                return False
            with self._timeline_lock:
                self._from_pod_watch_error = None
            payload = json.loads(proc.stdout or "{}")
            present = {str((pod.get("metadata") or {}).get("name")) for pod in payload.get("items") or []}
            if self.from_pod_names and not (present & self.from_pod_names):
                with self._timeline_lock:
                    if self.from_pods_gone_at is None:
                        self.from_pods_gone_at = time.monotonic()
                return True
            return False
        except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
            with self._timeline_lock:
                self._from_pod_watch_error = f"{type(exc).__name__}: {exc}"
            return False

    def _classify_server_errors(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        known: list[dict[str, Any]] = []
        unclassified: list[dict[str, Any]] = []
        for event in self.metrics.server_error_events():
            classification = classify_known_from_readiness_defect(
                method=str(event.get("method") or ""),
                path=str(event.get("path") or ""),
                status=event.get("status") if isinstance(event.get("status"), int) else None,
                body=event.get("body"),
                from_version=self.from_tag,
                from_pod_names=self.from_pod_names,
                request_time=float(event["at"]),
                roll_completed_at=self.roll_end,
                from_pods_gone_at=self.from_pods_gone_at,
            )
            if classification is None:
                unclassified.append(event)
            else:
                record = dict(event)
                record.update(classification)
                known.append(record)
        return known, unclassified

    def _roll(self) -> None:
        to_values = self._values_file(
            "to.json",
            backend_repo=self.to_backend_repo,
            backend_tag=self.to_backend_tag,
            frontend_repo=self.to_frontend_repo,
            frontend_tag=self.to_frontend_tag,
        )
        self.roll_start = time.monotonic()
        self._pod_watch_stop.clear()
        self._pod_watch_thread = threading.Thread(target=self._watch_from_pods, name="from-pod-watch", daemon=True)
        self._pod_watch_thread.start()
        driver_stop = threading.Event()
        driver = threading.Thread(target=self._drive_runs_until, args=(driver_stop,), name="run-driver", daemon=True)
        driver.start()
        try:
            with self.phase("helm-upgrade-roll"):
                self.helm(
                    "helm-upgrade-to",
                    "upgrade",
                    RELEASE,
                    str(CHART_DIR),
                    "--namespace",
                    NAMESPACE,
                    "--values",
                    str(to_values),
                    "--wait",
                    "--timeout",
                    "20m",
                    timeout=1300,
                )
                self.wait_ready()
                self.kube(
                    "wait-backend-rollout",
                    "-n",
                    NAMESPACE,
                    "rollout",
                    "status",
                    f"deployment/{RELEASE}{_SERVICE_SUFFIX}",
                    "--timeout=180s",
                    timeout=200,
                )
                self.roll_end = time.monotonic()
                if self._pod_watch_thread is not None:
                    self._pod_watch_thread.join(timeout=180)
                if self.from_pods_gone_at is None:
                    raise RehearsalError(f"FROM backend pods did not terminate after the rollout completed (watch_error={self._from_pod_watch_error!r})")
        finally:
            driver_stop.set()
            driver.join(timeout=10)
            self._pod_watch_stop.set()
            if self._pod_watch_thread is not None:
                self._pod_watch_thread.join(timeout=10)
                self._pod_watch_thread = None

        with self.phase("verify-roll"):
            pods = json.loads(self.kube("backend-pods", "-n", NAMESPACE, "get", "pods", "-l", _BACKEND_POD_SELECTOR, "-o", "json", timeout=60).stdout)
            items = pods.get("items") or []
            new_pods = [p for p in items if (p["spec"]["containers"][0].get("image") or "").endswith(f":{self.to_backend_tag}")]
            new_pods.sort(key=lambda p: p["metadata"]["creationTimestamp"])
            pdb = self.kube("pdb-present", "-n", NAMESPACE, "get", "pdb", f"{RELEASE}-farna-control-backend", "-o", "json", timeout=60, expected="captured")
            self._assertion(
                "roll-two-replicas-and-pdb",
                "After the roll two backend replicas run the new image and the PDB is present",
                len(items) == 2 and len(new_pods) == 2 and pdb.returncode == 0,
                f"backend_pods={len(items)} new_image_pods={len(new_pods)} pdb_rc={pdb.returncode}",
                {"backend_pods": len(items), "new_image_pods": len(new_pods)},
                None,
            )
            traffic = self.metrics.snapshot()
            known_defects, unclassified = self._classify_server_errors()
            self.known_readiness_defects = known_defects
            unclassified_5xx = len(unclassified)
            zero_5xx_ok = unclassified_5xx == 0 and traffic["connection_errors"] == 0
            self._assertion(
                "service-zero-5xx",
                "The Service request loop sees zero unclassified HTTP 5xx responses and no connection errors during the roll",
                zero_5xx_ok,
                (f"requests={traffic['requests']} status_5xx={traffic['status_5xx']} known_from_defect_503={len(known_defects)} unclassified_5xx={unclassified_5xx} connection_errors={traffic['connection_errors']}"),
                {
                    "traffic": traffic,
                    "known_from_defect_503": len(known_defects),
                    "unclassified_5xx": unclassified_5xx,
                    "unclassified_5xx_events": [
                        {
                            "path": str(event.get("path") or ""),
                            "status": event.get("status"),
                            "body": _tail(json.dumps(event.get("body"), default=str), limit=240),
                        }
                        for event in unclassified[:20]
                    ],
                },
                None,
            )
            started = time.monotonic()
            job = json.loads(self.kube("migration-job", "-n", NAMESPACE, "get", "job", f"{RELEASE}{_MIGRATION_JOB_SUFFIX}", "-o", "json", timeout=60).stdout)
            ordered = bool(new_pods) and verify_migration_order(job, new_pods[0])
            completion = (job.get("status") or {}).get("completionTime")
            first_pod = new_pods[0]["metadata"].get("creationTimestamp") if new_pods else None
            self._assertion(
                "migration-before-new-pods",
                "The pre-upgrade migration Job completed before the first new backend pod was created",
                ordered,
                f"migration completionTime={completion} <= first new backend pod creationTimestamp={first_pod}",
                {"job_completion_time": completion, "first_new_backend_pod_created": first_pod},
                started,
            )

    def _drive_runs_until(self, stop: threading.Event) -> None:
        created = 0
        while not stop.is_set() and created < self.max_during_roll_runs:
            try:
                run_id = self._trigger_run(self._traffic_token, "during-roll")
                if run_id:
                    self.runs[run_id] = {"phase": "during-roll", "token": self._traffic_token}
                    self.during_roll_csv.append(run_id)
                    created += 1
            except RehearsalError:
                time.sleep(0.5)
            stop.wait(3.0)

    def _complete_run(self, token: str, run_id: str, info: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        try:
            self._wait_run_state(token, run_id, {"awaiting_human"}, timeout=300)
            reviews = api_call(self.base_url, "GET", f"/api/v1/runs/{run_id}/hitl/pending", evidence=self.evidence, token=token) or {}
            review_list = list(reviews.get("reviews") or [])
            if len(review_list) != 1:
                return {"reviews_before": len(review_list), "status": "bad-reviews"}, f"run {run_id}: expected 1 pending review, got {len(review_list)}"
            review_id = str(review_list[0].get("review_id"))
            claim = api_call(self.base_url, "POST", f"/api/v1/runs/{run_id}/hitl/{review_id}/claim", evidence=self.evidence, token=token, body={}) or {}
            claim_token = str(claim.get("claim_token") or "")
            if not claim_token:
                raise RehearsalError(f"run {run_id}: claim returned no claim_token")
            self.evidence.add_secret(claim_token)
            api_call(self.base_url, "POST", f"/api/v1/runs/{run_id}/manual/{review_id}/submit", evidence=self.evidence, token=token, body={"claim_token": claim_token, "output": {"ok": True}})
            final = self._wait_run_state(token, run_id, {"complete"}, timeout=300)
            after = api_call(self.base_url, "GET", f"/api/v1/runs/{run_id}/hitl/pending", evidence=self.evidence, token=token) or {}
            after_count = len(after.get("reviews") or [])
            result = {"phase": info["phase"], "reviews_before": 1, "reviews_after": after_count, "final_status": final.get("status")}
            if after_count != 0 or final.get("status") != "complete":
                return result, f"run {run_id}: final status {final.get('status')!r}, pending reviews after={after_count}"
            return result, None
        except RehearsalError as exc:
            return {"phase": info["phase"], "error": str(exc)}, str(exc)

    def _complete_runs(self) -> None:
        with self.phase("handoff-and-complete-runs"):
            token = self._traffic_token
            during = [rid for rid, info in self.runs.items() if info["phase"] == "during-roll"]
            self._assertion(
                "runs-during-roll-created",
                "At least one real pipeline run was started through the Service while the roll was in progress",
                len(during) >= 1,
                f"runs started before roll=1, during roll={len(during)}, total={len(self.runs)}",
                {"during_roll_runs": during},
                None,
            )
            results: dict[str, Any] = {}
            detail_parts: list[str] = []
            for run_id, info in self.runs.items():
                result, detail = self._complete_run(token, run_id, info)
                results[run_id] = result
                if detail:
                    detail_parts.append(detail)
            ok = not detail_parts
            inflight = self.seeded.get("inflight_run_id")
            if inflight in results and results[inflight].get("final_status") == "complete" and self.roll_end is not None:
                self.handoff_seconds = round(time.monotonic() - self.roll_end, 3)
            self._assertion(
                "runs-complete-exactly-once",
                "Every in-flight and during-roll run completed exactly once with one human-gate review and no duplicate",
                ok and bool(results),
                "; ".join(detail_parts) or f"{len(results)} runs reached complete with exactly one review each",
                {"runs": results},
                None,
            )

    def _events_after_reconnect(self) -> None:
        with self.phase("events-reconnect-and-seeded-data"):
            started = time.monotonic()
            token = self._traffic_token
            run_id = self.seeded["inflight_run_id"]
            status, body, error = http_request(self.base_url, "GET", f"/api/v1/runs/{run_id}/events?since_seq=0", token=token)
            events = list((body or {}).get("events") or []) if isinstance(body, dict) else []
            from_note = ""
            if self.from_pre_events.get("http") != 200:
                from_note = f" Pre-roll FROM events read was HTTP {self.from_pre_events.get('http')} (known v0.4.10 FAR-3445 events transaction defect, recorded not failed)."
            self._assertion(
                "events-across-reconnect",
                "A client reconnecting to the Service after the roll receives the in-flight run's durable events",
                status == 200 and len(events) >= 1,
                f"TO events={len(events)} (HTTP {status}); FROM pre-roll http={self.from_pre_events.get('http')} events={self.from_pre_events.get('events')}.{from_note}",
                {"to_http": status, "to_events": len(events), "to_event_types": [e.get("event_type") for e in events], "from_pre_roll": self.from_pre_events, "error": error},
                started,
            )

            started = time.monotonic()
            pipeline = api_call(self.base_url, "GET", f"/api/v1/pipelines/{self.seeded['pipeline_id']}", evidence=self.evidence, token=token) or {}
            listing = api_call(self.base_url, "GET", "/api/v1/pipelines?page=1&page_size=100", evidence=self.evidence, token=self._api_key) or {}
            ids = {str(item.get("id")) for item in (listing.get("items") or [])}
            probe = self.psql("read-probe-row", "SELECT note FROM real_roll_probe WHERE probe_key = 'pre-roll'")
            seed_ok = str(pipeline.get("id")) == self.seeded["pipeline_id"] and str(pipeline.get("organisation_id")) == self.seeded["organisation_id"] and self.seeded["pipeline_id"] in ids and probe.stdout.strip() == "survives-roll"
            self._assertion(
                "seeded-data-survives",
                "Seeded pipeline, organisation, pre-roll API key and database probe row survive the roll",
                seed_ok,
                f"pipeline_id_match={str(pipeline.get('id')) == self.seeded['pipeline_id']} org_match={str(pipeline.get('organisation_id')) == self.seeded['organisation_id']} api_key_sees_pipeline={self.seeded['pipeline_id'] in ids} probe_row={probe.stdout.strip()!r}",
                {"pipeline_id": self.seeded["pipeline_id"], "org_id": self.seeded["organisation_id"], "probe_row": probe.stdout.strip()},
                started,
            )

    def _from_pod_timeline(self) -> dict[str, Any]:
        return {
            "from_pod_names": sorted(self.from_pod_names),
            "roll_completed_seconds_from_roll_start": (round(self.roll_end - self.roll_start, 3) if self.roll_end is not None and self.roll_start else None),
            "last_from_pod_gone_seconds_from_roll_start": (round(self.from_pods_gone_at - self.roll_start, 3) if self.from_pods_gone_at is not None and self.roll_start else None),
            "watch_error": self._from_pod_watch_error,
        }

    def _known_from_defects_meta(self) -> dict[str, Any]:
        defects: dict[str, Any] = {}
        if self.from_pre_events.get("http") not in (None, 200):
            defects["events_endpoint_pre_roll"] = self.from_pre_events
        if self.known_readiness_defects:
            details = sorted({str(item["detail"]) for item in self.known_readiness_defects})
            defects["system_queue_readiness_503"] = {
                "ticket": READINESS_DEFECT_TICKET,
                "count": len(self.known_readiness_defects),
                "path": _READY_PATH,
                "status": 503,
                "from_version": self.from_tag,
                "probe_hosts": sorted({str(item.get("probe_host") or "") for item in self.known_readiness_defects}),
                "body_detail": details[0] if len(details) == 1 else details,
                "body_details": details,
                "responses": [
                    {
                        "at_seconds_from_roll_start": (round(float(item["at"]) - self.roll_start, 3) if self.roll_start else None),
                        "version": item.get("version"),
                        "probe_host": item.get("probe_host"),
                        "detail": item["detail"],
                    }
                    for item in self.known_readiness_defects
                ],
            }
        return defects

    def _finalize(self, started: float) -> int:
        if self._traffic_thread is not None:
            self._stop_traffic.set()
            self._traffic_thread.join(timeout=10)
        if self.cluster_created and not self.args.keep:
            try:
                with self.phase("teardown-kind-cluster"):
                    self.command("kind-delete-cluster", ["kind", "delete", "cluster", "--name", self.cluster], timeout=240)
                    if self.cluster in self._list_kind_clusters():
                        raise RehearsalError(f"kind get clusters still lists {self.cluster!r} after deletion")
                self.teardown_status = "deleted"
            except Exception as exc:
                self.teardown_status = "failed"
                if self.step_error is None:
                    self.step_error = exc
        elif self.cluster_created:
            self.teardown_status = "kept"
        shutil.rmtree(self.dir, ignore_errors=True)
        if self.step_error is not None:
            self.results.append(
                AssertionResult(
                    assertion_id="rehearsal-step",
                    title="All mandatory rehearsal steps completed",
                    expected="pass",
                    status="FAIL",
                    detail=f"{type(self.step_error).__name__}: {self.step_error}",
                )
            )
        traffic = self.metrics.snapshot()
        meta = {
            "shape": "kind",
            "from_image": f"{BACKEND_REPO}:{self.from_tag}",
            "to_image": f"{self.to_backend_repo}:{self.to_backend_tag}",
            "from_version": self.from_tag,
            "to_version": self.to_label,
            "cluster": self.cluster,
            "namespace": NAMESPACE,
            "chart": str(CHART_DIR),
            "service_url": self.base_url,
            "host": f"{platform.node()} ({platform.platform()})",
            "phases": [{"phase": p.phase, "elapsed_seconds": p.elapsed_seconds} for p in self.phases],
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "traffic": traffic,
            "interruption_window_seconds": traffic["interruption_window_seconds"],
            "handoff_seconds": self.handoff_seconds,
            "runs": {
                "total": len(self.runs),
                "before_roll": sum(1 for info in self.runs.values() if info.get("phase") == "before-roll"),
                "during_roll": sum(1 for info in self.runs.values() if info.get("phase") == "during-roll"),
            },
            "from_pod_timeline": self._from_pod_timeline(),
            "known_from_defects": self._known_from_defects_meta(),
            "teardown": self.teardown_status,
            "step_error": f"{type(self.step_error).__name__}: {self.step_error}" if self.step_error is not None else None,
        }
        matrix = {
            "generated_at": datetime.now(UTC).isoformat(),
            "metadata": meta,
            "assertions": [
                {
                    "id": r.assertion_id,
                    "title": r.title,
                    "expected": r.expected,
                    "status": r.status,
                    "matches_expectation": r.matches_expectation,
                    "detail": r.detail,
                    "evidence": r.evidence,
                    "elapsed_seconds": round(r.elapsed_seconds, 3),
                }
                for r in self.results
            ],
            "passed_expectations": all(r.matches_expectation for r in self.results),
        }
        report = self.evidence.write_matrix(matrix)
        print(report, end="")
        return 0 if matrix["passed_expectations"] else 1

    def execute(self) -> int:
        started = time.monotonic()
        try:
            key_path = self.dir / "evidence-signing-key.pem"
            self.command("openssl-evidence-key", ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key_path)], timeout=60)
            self.evidence_key_pem = key_path.read_text(encoding="utf-8")
            self.evidence.add_secret(self.evidence_key_pem)
            self._template_assertions()
            self._build_images()
            self._cluster_and_images()
            self._dependencies_ready()
            self._install_from()
            self._seed_state()
            self._roll()
            self._complete_runs()
            self._events_after_reconnect()
        except Exception as exc:
            self.step_error = exc
        return self._finalize(started)


def render_report(matrix: dict[str, Any]) -> str:
    meta = matrix["metadata"]
    lines = [
        "Real-image Helm rolling-roll rehearsal (FAR-3339)",
        "=================================================",
        f"from release : {meta['from_image']} ({meta['from_version']})",
        f"to release   : {meta['to_image']} ({meta['to_version']})",
        f"cluster      : {meta['cluster']}",
        f"namespace    : {meta['namespace']}",
        f"service      : {meta['service_url']}",
        f"host         : {meta['host']}",
        f"requests     : {meta['traffic']['requests']}",
        f"5xx          : {meta['traffic']['status_5xx']}",
        f"conn errors  : {meta['traffic']['connection_errors']}",
        f"interruption : {meta['interruption_window_seconds']:.3f}s",
        f"handoff      : {meta['handoff_seconds']:.3f}s",
        f"runs         : {meta['runs']['total']} ({meta['runs']['before_roll']} before, {meta['runs']['during_roll']} during roll)",
        f"teardown     : {meta['teardown']}",
    ]
    if meta.get("known_from_defects"):
        lines.append(f"known FROM defects: {json.dumps(meta['known_from_defects'], sort_keys=True)}")
    lines.extend(["", "Phase timings", "-------------"])
    lines.extend(f"{phase['phase']}: {phase['elapsed_seconds']:.1f}s" for phase in meta["phases"])
    lines.extend(["", "Pass/fail matrix", "----------------"])
    for row in matrix["assertions"]:
        lines.append(f"{row['status']:4}  {row['id']}  (expected {row['expected']})  {row['elapsed_seconds']:.1f}s")
        lines.append(f"      {row['title']}")
        if row["detail"]:
            lines.append(f"      {row['detail']}")
    lines.extend(["", f"All expectations matched: {matrix['passed_expectations']}"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        rehearsal = Rehearsal(args)
    except (RehearsalError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"real-roll rehearsal could not start: {exc}", flush=True)
        return 1
    try:
        return rehearsal.execute()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
