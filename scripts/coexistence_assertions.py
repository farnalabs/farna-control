#!/usr/bin/env python3
"""Shared coexistence-rehearsal assertions, evidence and report machinery.

The Compose harness (``scripts/verify_compose_coexistence.py``) and the kind
harness (``deploy/kind/verify_kind_coexistence.py``) prove the same window: a
previous release and the next release serve one Postgres and one Redis queue at
the same time. Assertions A-D, state seeding, evidence redaction and the
pass/fail matrix live here so the two transports cannot drift.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets as _secrets
import socket
import subprocess  # nosec B404 - fixed argv lists, no shell
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: The readiness endpoint served by the backend.
_READY_PATH = "/healthz/ready"

#: Readiness can legitimately take minutes on a cold, loaded host. This is the
#: floor for a healthy wait; a not-ready wait is bounded by --timeout only.
_READY_MINIMUM_WAIT_SECONDS = 420

#: How long a seeded or handed-over run may take to reach its next state.
_RUN_STATE_WAIT_SECONDS = 300

#: A schema the seeded pipeline's manual node writes its output against.
_OUTPUT_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": []}
_MANUAL_OUTPUT = {"ok": True}

#: Application-independent marker row probed before/after the migration.
_PROBE_TABLE = "coexistence_rehearsal_probe"
_PROBE_KEY = "pre-migration"
_PROBE_VALUE = "survives-the-migration"

#: Environment names whose values must never appear in the evidence transcript.
_SECRET_ENV_PARTS = ("SECRET", "PASSWORD", "TOKEN", "FERNET", "CREDENTIAL", "PRIVATE_KEY", "API_KEY")


class RehearsalError(RuntimeError):
    """Raised when a mandatory step (not an assertion) cannot be completed."""


@dataclass(frozen=True)
class CommandResult:
    """One captured command, for the evidence transcript."""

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
    """One row of the pass/fail matrix."""

    assertion_id: str
    title: str
    expected: str  # "pass" | "fail"
    status: str  # "PASS" | "FAIL"
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0

    @property
    def matches_expectation(self) -> bool:
        return (self.status == "PASS") == (self.expected == "pass")


def _is_secret_env_name(name: str) -> bool:
    upper = name.strip().upper()
    return any(part in upper for part in _SECRET_ENV_PARTS)


def _redact(text: str, secrets: set[str]) -> str:
    redacted = text
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _tail(text: str, *, limit: int = 400, max_lines: int = 6) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])[:limit]


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip():
            values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _generate_fernet_key() -> str:
    return base64.urlsafe_b64encode(_secrets.token_bytes(32)).decode("ascii")


class PortForward:
    """One kubectl port-forward process, restartable and always terminated on cleanup."""

    def __init__(self, context: str, namespace: str, service: str, *, port: int | None = None) -> None:
        self.context = context
        self.namespace = namespace
        self.service = service
        self.port = _free_port() if port is None else port
        self.process: subprocess.Popen[str] | None = None

    @property
    def argv(self) -> list[str]:
        return [
            "kubectl",
            "--context",
            self.context,
            "-n",
            self.namespace,
            "port-forward",
            f"service/{self.service}",
            f"{self.port}:8000",
        ]

    def start(self, timeout: float = 45.0) -> int:
        self.process = subprocess.Popen(
            self.argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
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


class Evidence:
    """Write a redacted command transcript plus the final matrix/report."""

    def __init__(self, directory: Path, *, secrets: set[str]) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.secrets = set(secrets)
        self._counter = 0
        self._transcript = self.directory / "commands.jsonl"
        self._transcript.write_text("", encoding="utf-8")

    def add_secret(self, value: str | None) -> None:
        if value and value not in self.secrets:
            self.secrets.add(value)
            self._scrub_written_files()

    def _scrub_written_files(self) -> None:
        for pattern in ("*.stdout", "*.stderr"):
            for path in self.directory.glob(pattern):
                path.write_text(_redact(path.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")
        if self._transcript.exists():
            self._transcript.write_text(_redact(self._transcript.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")

    def record(self, result: CommandResult, *, outcome: str) -> str:
        self._counter += 1
        stem = f"{self._counter:04d}-{result.name}"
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
        return stem


class CoexistenceRehearsal:
    """Transport-agnostic seeding, assertions A-D and evidence recording."""

    def __init__(
        self,
        *,
        env_file: Path,
        project_name: str,
        from_image: str,
        to_image: str,
        from_version: str,
        to_version: str,
        from_port: int,
        to_port: int,
        evidence: Evidence,
        timeout: int,
    ) -> None:
        self.env_file = env_file
        self.project_name = project_name
        self.from_image = from_image
        self.to_image = to_image
        self.from_version = from_version
        self.to_version = to_version
        self.from_port = from_port
        self.to_port = to_port
        self.evidence = evidence
        self.timeout = timeout
        self.result: list[AssertionResult] = []
        self._seeded: dict[str, Any] = {}
        self._api_key_value = ""
        self.command_cwd: Path | None = None

    # -- command / HTTP plumbing ------------------------------------------

    def _base_env(self) -> dict[str, str]:
        return dict(os.environ)

    def command(self, name: str, argv: list[str], *, expected: str = "success", timeout: int | None = None) -> CommandResult:
        raw = subprocess.run(  # nosec B603 - caller passes a fixed argv list, never a shell
            argv,
            cwd=self.command_cwd,
            env=self._base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout if timeout is not None else self.timeout,
            check=False,
        )
        captured = CommandResult(name, tuple(argv), raw.returncode, raw.stdout or "", raw.stderr or "")
        self.evidence.record(captured, outcome=expected if raw.returncode == 0 else f"exit:{raw.returncode}")
        if expected == "success" and raw.returncode != 0:
            cause = _tail(_redact(captured.stderr, self.evidence.secrets))
            raise RehearsalError(f"{name} failed with exit {raw.returncode}: {cause}")
        return captured

    def _curl(self, name: str, port: int, method: str, path: str, *, token: str | None = None, body: dict[str, Any] | None = None) -> tuple[int, Any, str]:
        url = f"http://127.0.0.1:{port}{path}"
        argv = ["curl", "--silent", "--show-error", "--max-time", str(max(5, min(self.timeout, 30))), "--request", method]
        if token is not None:
            self.evidence.add_secret(token)
            argv.extend(["--header", f"Authorization: Bearer {token}"])
        if body is not None:
            argv.extend(["--header", "Content-Type: application/json", "--data-raw", json.dumps(body)])
        argv.extend(["--write-out", "\n%{http_code}", url])
        result = self.command(name, argv, expected="captured")
        payload, _sep, status_text = result.stdout.rpartition("\n")
        try:
            status = int(status_text.strip())
        except ValueError as exc:
            raise RehearsalError(f"{name}: malformed HTTP status {status_text!r}") from exc
        data: Any = None
        if payload.strip():
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                data = payload
        if isinstance(data, dict) and isinstance(data.get("access_token"), str):
            self.evidence.add_secret(data["access_token"])
        return status, data, payload

    def api(self, name: str, port: int, method: str, path: str, *, token: str | None = None, body: dict[str, Any] | None = None, expected: tuple[int, ...] = (200, 201, 202)) -> Any:
        status, data, payload = self._curl(name, port, method, path, token=token, body=body)
        if status not in expected:
            raise RehearsalError(f"{name} returned HTTP {status} (expected {expected}); body: {_tail(payload)}")
        return data

    def wait_ready(self, name: str, port: int, *, expected_http: int = 200) -> dict[str, Any]:
        deadline = time.monotonic() + max(self.timeout, _READY_MINIMUM_WAIT_SECONDS)
        attempt = 0
        last_status = -1
        last_body: dict[str, Any] = {}
        while True:
            attempt += 1
            status, body, _payload = self._curl(f"{name}-attempt-{attempt}", port, "GET", _READY_PATH)
            last_status = status
            last_body = body if isinstance(body, dict) else {}
            if status == expected_http:
                return last_body
            if time.monotonic() >= deadline:
                break
            time.sleep(2.0)
        raise RehearsalError(f"{name}: readiness never returned HTTP {expected_http} within {max(self.timeout, _READY_MINIMUM_WAIT_SECONDS)}s (last HTTP {last_status}, body keys {sorted(last_body)})")

    # -- transport primitives implemented by the two harnesses -------------

    def psql(self, name: str, statement: str, *, expected: str = "success") -> CommandResult:
        raise NotImplementedError

    def snapshot_database(self) -> None:
        raise NotImplementedError

    def worker_log_text(self, release: str) -> str:
        raise NotImplementedError

    def _signal_from_runs_worker(self, signal_name: str) -> dict[str, Any]:
        raise NotImplementedError

    # -- database helpers --------------------------------------------------

    def database_revisions(self, name: str) -> tuple[str, ...]:
        result = self.psql(name, "SELECT version_num FROM alembic_version ORDER BY version_num")
        return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())

    def _pre_migration_api_key_problem(self, key_value: str, evidence: dict[str, Any]) -> str | None:
        try:
            key_pipelines = self.api("seeded-api-key-auth", self.to_port, "GET", "/api/v1/pipelines", token=key_value)
            evidence["api_key_authenticated"] = True
            evidence["api_key_pipeline_count"] = len((key_pipelines or {}).get("items") or []) if isinstance(key_pipelines, dict) else None
        except RehearsalError as exc:
            return f"the pre-migration API key no longer authenticates: {exc}"
        return None

    def _probe_row_problem(self, evidence: dict[str, Any]) -> str | None:
        try:
            marker = self.psql("seeded-probe-row", f"SELECT note FROM {_PROBE_TABLE} WHERE probe_key = '{_PROBE_KEY}'")
            evidence["probe_row"] = marker.stdout.strip()
            if marker.stdout.strip() != _PROBE_VALUE:
                return "the database probe row written before the migration is missing or changed"
        except RehearsalError as exc:
            return str(exc)
        return None

    def write_probe_row(self) -> None:
        statement = f"CREATE TABLE IF NOT EXISTS {_PROBE_TABLE} (probe_key text PRIMARY KEY, note text NOT NULL); INSERT INTO {_PROBE_TABLE} (probe_key, note) VALUES ('{_PROBE_KEY}', '{_PROBE_VALUE}') ON CONFLICT (probe_key) DO UPDATE SET note = EXCLUDED.note;"
        self.psql("write-probe-row", statement)

    # -- seeding -----------------------------------------------------------

    def login(self, name: str, port: int) -> str:
        email, password = self._admin_credentials()
        data = self.api(name, port, "POST", "/api/v1/auth/login", body={"email": email, "password": password})
        token = (data or {}).get("access_token")
        if not token:
            raise RehearsalError(f"{name}: login returned no access_token")
        return str(token)

    def _admin_credentials(self) -> tuple[str, str]:
        values = _parse_env_file(self.env_file)
        raw = values.get("FARNA_CONTROL_USERS", "")
        entry = next((part.strip() for part in raw.split(",") if part.strip()), "")
        if ":" not in entry:
            raise RehearsalError("FARNA_CONTROL_USERS must contain at least one <email>:<password> admin entry")
        email, _sep, password = entry.partition(":")
        self.evidence.add_secret(password)
        return email, password

    def _record_json(self, name: str, payload: Any) -> None:
        rendered = json.dumps(payload, indent=2, sort_keys=True, default=str)
        (self.evidence.directory / f"{name}.json").write_text(_redact(rendered, self.evidence.secrets), encoding="utf-8")

    def _seed(self, base_port: int) -> None:
        token = self.login("from-api-login", base_port)
        me = self.api("from-api-me", base_port, "GET", "/api/v1/auth/me", token=token) or {}
        role = me.get("org_role")
        if role != "admin":
            raise RehearsalError(f"the rehearsal login resolved to org_role {role!r}, not 'admin'")

        schema = (
            self.api(
                "from-api-create-schema",
                base_port,
                "POST",
                "/api/v1/schemas",
                token=token,
                body={"name": f"coexistence-output-{self.project_name}", "definition_json": _OUTPUT_SCHEMA},
            )
            or {}
        )
        schema_id = str(schema.get("id") or "")
        if not schema_id:
            raise RehearsalError("schema creation returned no id")

        pipeline = (
            self.api(
                "from-api-create-pipeline",
                base_port,
                "POST",
                "/api/v1/pipelines",
                token=token,
                body={"name": f"coexistence-pipeline-{self.project_name}", "description": "previous/next release coexistence rehearsal"},
            )
            or {}
        )
        pipeline_id = str(pipeline.get("id") or "")
        if not pipeline_id:
            raise RehearsalError("pipeline creation returned no id")
        org_id = str(pipeline.get("organisation_id") or me.get("organisation_id") or "")
        if not org_id:
            raise RehearsalError("could not read the seeded organisation id from the created pipeline")

        manual_node_id = str(uuid.uuid4())
        self.api(
            "from-api-set-graph",
            base_port,
            "PUT",
            f"/api/v1/pipelines/{pipeline_id}/graph",
            token=token,
            body={
                "nodes": [
                    {
                        "id": manual_node_id,
                        "node_type": "manual",
                        "position": {"x": 0, "y": 0},
                        "label": "Coexistence human gate",
                        "output_schema_id": schema_id,
                    }
                ],
                "edges": [],
            },
        )

        completed_run_id = self._trigger_run("from-api-trigger-completed", base_port, token, pipeline_id)
        self._drive_manual_gate_to_completion("from", base_port, token, completed_run_id)

        inflight_run_id = self._trigger_run("from-api-trigger-inflight", base_port, token, pipeline_id)
        self._wait_run_state("from-inflight-parked", base_port, token, inflight_run_id, {"awaiting_human"})

        api_key = (
            self.api(
                "from-api-create-key",
                base_port,
                "POST",
                "/api/v1/api-keys",
                token=token,
                body={"name": f"coexistence-key-{self.project_name}", "role": "operator"},
            )
            or {}
        )
        key_value = api_key.get("key_value")
        if not key_value:
            raise RehearsalError("api key creation returned no key_value")
        self.evidence.add_secret(key_value)
        self._api_key_value = str(key_value)

        self._seeded = {
            "email": me.get("email"),
            "organisation_id": org_id,
            "schema_id": schema_id,
            "pipeline_id": pipeline_id,
            "manual_node_id": manual_node_id,
            "completed_run_id": completed_run_id,
            "inflight_run_id": inflight_run_id,
            "api_key_id": api_key.get("id"),
        }
        self._record_json("seeded-state", self._seeded)

    def _trigger_run(self, name: str, port: int, token: str, pipeline_id: str) -> str:
        created = self.api(name, port, "POST", "/api/v1/runs", token=token, body={"pipeline_id": pipeline_id, "input_payload": {"seed": name}}) or {}
        run_id = str(created.get("id") or created.get("run_id") or "")
        if run_id:
            return run_id
        listing = self.api(name + "-list", port, "GET", f"/api/v1/runs?pipeline_id={pipeline_id}", token=token) or {}
        items = listing.get("items") or []
        if not items:
            raise RehearsalError(f"{name}: no run was created")
        newest = max(items, key=lambda item: item.get("run_number") or 0)
        return str(newest.get("run_id") or newest.get("id") or "")

    def _run_detail(self, name: str, port: int, token: str, run_id: str) -> dict[str, Any]:
        return self.api(name, port, "GET", f"/api/v1/runs/{run_id}", token=token) or {}

    def _wait_run_state(self, name: str, port: int, token: str, run_id: str, states: set[str]) -> dict[str, Any]:
        deadline = time.monotonic() + max(self.timeout, _RUN_STATE_WAIT_SECONDS)
        last: dict[str, Any] = {}
        attempt = 0
        while True:
            attempt += 1
            last = self._run_detail(f"{name}-attempt-{attempt}", port, token, run_id)
            if str(last.get("status")) in states:
                return last
            if time.monotonic() >= deadline:
                break
            time.sleep(2.0)
        raise RehearsalError(f"{name}: run {run_id} never reached {sorted(states)} (last status {last.get('status')!r})")

    def _pending_reviews(self, name: str, port: int, token: str, run_id: str) -> list[dict[str, Any]]:
        data = self.api(name, port, "GET", f"/api/v1/runs/{run_id}/hitl/pending", token=token) or {}
        return list(data.get("reviews") or [])

    def _claim_review(self, name: str, port: int, token: str, run_id: str, review_id: str) -> str:
        data = self.api(name, port, "POST", f"/api/v1/runs/{run_id}/hitl/{review_id}/claim", token=token, body={}) or {}
        claim_token = data.get("claim_token")
        if not claim_token:
            raise RehearsalError(f"{name}: claim returned no claim_token")
        self.evidence.add_secret(claim_token)
        return str(claim_token)

    def _drive_manual_gate_to_completion(self, label: str, port: int, token: str, run_id: str) -> None:
        self._wait_run_state(f"{label}-completed-run-parked", port, token, run_id, {"awaiting_human"})
        reviews = self._pending_reviews(f"{label}-completed-run-reviews", port, token, run_id)
        if len(reviews) != 1:
            raise RehearsalError(f"{label}: expected exactly one pending review for a manual node, got {len(reviews)}")
        review_id = str(reviews[0].get("review_id"))
        claim = self._claim_review(f"{label}-completed-run-claim", port, token, run_id, review_id)
        self.api(
            f"{label}-completed-run-submit",
            port,
            "POST",
            f"/api/v1/runs/{run_id}/manual/{review_id}/submit",
            token=token,
            body={"claim_token": claim, "output": _MANUAL_OUTPUT},
        )
        self._wait_run_state(f"{label}-completed-run-done", port, token, run_id, {"complete"})

    # -- assertions --------------------------------------------------------

    def _assert(self, result: AssertionResult) -> None:
        self.result.append(result)
        print(f"[{result.status:4}] {result.assertion_id}: {result.title} ({result.elapsed_seconds:.1f}s)")
        if result.detail:
            print(f"         {result.detail}")

    def assert_from_serves(self, token: str) -> None:
        started = time.monotonic()
        evidence: dict[str, Any] = {}
        detail_parts: list[str] = []
        ok = True
        try:
            pipeline = self.api("from-serve-read-pipeline", self.from_port, "GET", f"/api/v1/pipelines/{self._seeded['pipeline_id']}", token=token)
            evidence["read_pipeline_status"] = 200
            evidence["read_pipeline_name"] = (pipeline or {}).get("name")
            if str((pipeline or {}).get("id")) != self._seeded["pipeline_id"]:
                ok = False
                detail_parts.append("read: the seeded pipeline was not returned")
            write = self.api(
                "from-serve-write-schema",
                self.from_port,
                "POST",
                "/api/v1/schemas",
                token=token,
                body={"name": f"coexistence-from-write-{uuid.uuid4().hex[:8]}", "definition_json": _OUTPUT_SCHEMA},
            )
            evidence["write_schema_status"] = 201
            evidence["write_schema_id"] = (write or {}).get("id")
        except RehearsalError as exc:
            ok = False
            detail_parts.append(str(exc))
        self._assert(
            AssertionResult(
                assertion_id="A-from-serves",
                title="Previous release serves reads and writes against the next schema",
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail="; ".join(detail_parts) or "GET pipeline and POST schema both succeeded through the FROM instance after migration",
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )

    def assert_from_readiness(self) -> None:
        started = time.monotonic()
        status, body, _payload = self._curl("from-readiness", self.from_port, "GET", _READY_PATH)
        body = body if isinstance(body, dict) else {}
        checks = body.get("checks") or {}
        statuses = {name: (check or {}).get("status") for name, check in checks.items()}
        unavailable = sorted(name for name, value in statuses.items() if value == "unavailable")
        degraded = sorted(name for name, value in statuses.items() if value == "degraded")
        aggregate = body.get("status")
        migrations_status = statuses.get("migrations")
        http_consistent = (status == 503) == (aggregate == "unavailable")
        aggregate_valid = aggregate in {"ok", "degraded", "unavailable"}
        migrations_ok = migrations_status in {"ok", "degraded"}
        ok = bool(checks) and aggregate_valid and http_consistent and migrations_ok
        evidence = {
            "http": status,
            "aggregate": aggregate,
            "checks": statuses,
            "migrations_status": migrations_status,
        }
        self._assert(
            AssertionResult(
                assertion_id="A-from-readiness",
                title="Previous release readiness body is internally consistent after the migration",
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail=(f"HTTP {status}, aggregate {aggregate!r}, migrations {migrations_status!r}, degraded={degraded}, unavailable={unavailable}"),
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )

    def read_run_events(self, name: str, port: int, token: str, run_id: str, since_seq: int) -> list[dict[str, Any]]:
        data = self.api(name, port, "GET", f"/api/v1/runs/{run_id}/events?since_seq={since_seq}", token=token) or {}
        return list(data.get("events") or [])

    def assert_handover(self, to_token: str) -> None:
        started = time.monotonic()
        run_id = self._seeded["inflight_run_id"]
        evidence: dict[str, Any] = {"run_id": run_id}
        detail_parts: list[str] = []
        ok = True
        try:
            reviews = self._pending_reviews("to-handover-reviews", self.to_port, to_token, run_id)
            evidence["pending_reviews_before"] = len(reviews)
            if len(reviews) != 1:
                raise RehearsalError(f"expected exactly one pending review on the handed-over run, got {len(reviews)}")
            review_id = str(reviews[0].get("review_id"))
            claim = self._claim_review("to-handover-claim", self.to_port, to_token, run_id, review_id)
            self.api(
                "to-handover-submit",
                self.to_port,
                "POST",
                f"/api/v1/runs/{run_id}/manual/{review_id}/submit",
                token=to_token,
                body={"claim_token": claim, "output": _MANUAL_OUTPUT},
            )
            final = self._wait_run_state("to-handover-done", self.to_port, to_token, run_id, {"complete"})
            evidence["final_status"] = final.get("status")
            after = self._pending_reviews("to-handover-reviews-after", self.to_port, to_token, run_id)
            evidence["pending_reviews_after"] = len(after)
            if after:
                ok = False
                detail_parts.append(f"{len(after)} review(s) still pending after completion (duplicate side effect)")
        except RehearsalError as exc:
            ok = False
            detail_parts.append(str(exc))
        self._assert(
            AssertionResult(
                assertion_id="B-handover",
                title="A run started by the previous release is completed by the next release, exactly once",
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail="; ".join(detail_parts) or "the parked run was resumed and completed by the TO instance with one review and no duplicate",
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )

    def assert_queue_shared(self, from_token: str) -> None:
        started = time.monotonic()
        evidence: dict[str, Any] = {}
        detail_parts: list[str] = []
        ok = True
        suspended = False
        try:
            freeze = self._signal_from_runs_worker("SIGSTOP")
            evidence["from_worker_freeze"] = freeze
            pids = freeze.get("signalled") or []
            states = freeze.get("states") or {}
            suspended = bool(pids)
            if not pids or any(state != "T" for state in states.values()):
                raise RehearsalError(f"could not freeze the FROM runs worker (signalled {pids}, states {states}); the cross-release drain cannot be attributed")
            run_id = self._trigger_run("shared-queue-trigger", self.from_port, from_token, self._seeded["pipeline_id"])
            evidence["run_id"] = run_id
            final = self._wait_run_state("shared-queue-drained", self.from_port, from_token, run_id, {"awaiting_human"})
            evidence["status"] = final.get("status")
            reviews = self._pending_reviews("shared-queue-reviews", self.from_port, from_token, run_id)
            evidence["reviews"] = len(reviews)
            if len(reviews) != 1:
                ok = False
                detail_parts.append(f"expected exactly one review (no duplicate execution), got {len(reviews)}")
            logs_text = self.worker_log_text("to")
            evidence["to_worker_log_mentions_run"] = run_id in logs_text
        except RehearsalError as exc:
            ok = False
            detail_parts.append(str(exc))
        finally:
            if suspended:
                try:
                    resume = self._signal_from_runs_worker("SIGCONT")
                    evidence["from_worker_resume"] = resume
                except RehearsalError as exc:
                    detail_parts.append(f"could not resume the FROM runs worker: {exc}")
        self._assert(
            AssertionResult(
                assertion_id="B-queue-shared",
                title="A run enqueued by the previous release is drained by the next release on the shared queue, exactly once",
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail="; ".join(detail_parts) or "the run was drained to the human gate with exactly one review",
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )

    def assert_events_across_reconnect(self, to_token: str, from_events: list[dict[str, Any]], *, from_events_read_error: str | None = None) -> None:
        started = time.monotonic()
        run_id = self._seeded["inflight_run_id"]
        from_last_seq = max((int(event.get("seq") or 0) for event in from_events), default=0)
        to_client_cursor = 0
        after_reconnect: list[dict[str, Any]] = []
        read_error: str | None = None
        try:
            to_events = self.read_run_events("to-reconnect-events", self.to_port, to_token, run_id, to_client_cursor)
        except RehearsalError as exc:
            read_error = str(exc)
        else:
            after_reconnect = [event for event in to_events if int(event.get("seq") or 0) > to_client_cursor]
        evidence: dict[str, Any] = {
            "run_id": run_id,
            "from_events_count": len(from_events),
            "from_last_seq": from_last_seq,
            "from_event_types": [event.get("event_type") for event in from_events],
            "to_client_cursor": to_client_cursor,
            "to_events_count": len(after_reconnect),
            "to_event_types": [event.get("event_type") for event in after_reconnect],
        }
        if from_events_read_error is not None:
            evidence["from_events_read_error"] = from_events_read_error
        if read_error is not None:
            evidence["read_error"] = read_error
        from_note = ""
        if from_events_read_error is not None:
            from_note = f"; previous release events pre-read failed: {from_events_read_error}"
        ok = read_error is None and len(after_reconnect) >= 1
        if ok:
            detail = f"FROM events={len(from_events)} (last seq {from_last_seq}){from_note}, TO replayed {len(after_reconnect)} event(s) after reconnect from cursor {to_client_cursor}."
        elif read_error is not None:
            detail = f"FROM events={len(from_events)} (last seq {from_last_seq}){from_note}, TO events after reconnect=0. Reading the events endpoint failed: {read_error}"
        else:
            detail = f"FROM events={len(from_events)} (last seq {from_last_seq}){from_note}, TO events after reconnect=0. The durable log returned no events for the run."
        self._assert(
            AssertionResult(
                assertion_id="C-events-across-reconnect",
                title="A client reconnected to the next release receives the run's events across the gap",
                expected="pass",
                status="PASS" if ok else "FAIL",
                detail=detail,
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )

    def _seeded_run_mismatches(self, label: str, port: int, token: str, evidence: dict[str, Any]) -> list[str]:
        seeded = self._seeded
        mismatches: list[str] = []
        try:
            run = self._run_detail(f"seeded-run-{label}", port, token, seeded["completed_run_id"])
            pipeline = self.api(f"seeded-pipeline-{label}", port, "GET", f"/api/v1/pipelines/{seeded['pipeline_id']}", token=token) or {}
            org = str(pipeline.get("organisation_id") or "")
            evidence[f"{label}_run_status"] = run.get("status")
            evidence[f"{label}_pipeline_name"] = pipeline.get("name")
            if str(run.get("status")) != "complete":
                mismatches.append(f"{label}: completed run is now {run.get('status')!r}")
            if org != seeded["organisation_id"]:
                mismatches.append(f"{label}: pipeline organisation {org!r} != seeded {seeded['organisation_id']!r}")
        except RehearsalError as exc:
            mismatches.append(str(exc))
        return mismatches

    def assert_seeded_data(self, from_token: str, to_token: str, key_value: str) -> None:
        started = time.monotonic()
        evidence: dict[str, Any] = {}
        detail_parts: list[str] = []
        for label, port, token in (("from", self.from_port, from_token), ("to", self.to_port, to_token)):
            detail_parts.extend(self._seeded_run_mismatches(label, port, token, evidence))
        api_key_problem = self._pre_migration_api_key_problem(key_value, evidence)
        if api_key_problem is not None:
            detail_parts.append(api_key_problem)
        probe_row_problem = self._probe_row_problem(evidence)
        if probe_row_problem is not None:
            detail_parts.append(probe_row_problem)
        self._assert(
            AssertionResult(
                assertion_id="D-seeded-data",
                title="Seeded organisation, pipeline, completed run and API key survive the migration",
                expected="pass",
                status="PASS" if not detail_parts else "FAIL",
                detail="; ".join(detail_parts) or "all seeded objects and the API key were readable and correct through both releases",
                evidence=evidence,
                elapsed_seconds=time.monotonic() - started,
            )
        )


def build_worker_signal_script(signal_name: str) -> str:
    """Signal script executed INSIDE the FROM release's runs-worker container.

    It signals only processes whose cmdline carries the runs-worker settings
    module, and reports /proc states. Only used by the harnesses.
    """
    return (
        "import json, os, signal, time\n"
        f"sig = getattr(signal, {signal_name!r})\n"
        "me = os.getpid()\n"
        "found = []\n"
        "for pid in os.listdir('/proc'):\n"
        "    if not pid.isdigit() or int(pid) == me:\n"
        "        continue\n"
        "    try:\n"
        "        cmd = open(f'/proc/{pid}/cmdline', 'rb').read()\n"
        "    except OSError:\n"
        "        continue\n"
        "    parts = [part for part in cmd.split(b'\\x00') if part]\n"
        "    # Match the python interpreter itself, not a shell wrapper whose -c\n"
        "    # string also contains the same words.\n"
        "    if (\n"
        "        parts\n"
        "        and b'python' in os.path.basename(parts[0])\n"
        "        and b'-m' in parts\n"
        "        and b'saq' in parts\n"
        "        and any(b'saq_worker.runs_settings' in part for part in parts[1:])\n"
        "    ):\n"
        "        os.kill(int(pid), sig)\n"
        "        found.append(int(pid))\n"
        "\n"
        "def read_states():\n"
        "    result = {}\n"
        "    for pid in found:\n"
        "        try:\n"
        "            result[pid] = open(f'/proc/{pid}/stat').read().split()[2]\n"
        "        except OSError:\n"
        "            result[pid] = 'gone'\n"
        "    return result\n"
        "\n"
        "states = read_states()\n"
        "if sig == signal.SIGSTOP:\n"
        "    deadline = time.time() + 3.0\n"
        "    while time.time() < deadline and not (found and all(state == 'T' for state in states.values())):\n"
        "        time.sleep(0.05)\n"
        "        states = read_states()\n"
        "print(json.dumps({'signalled': found, 'states': states}))\n"
    )


# --------------------------------------------------------------------------
# Report rendering
# --------------------------------------------------------------------------


def render_matrix(results: list[AssertionResult], meta: dict[str, Any]) -> dict[str, Any]:
    return {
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
            for r in results
        ],
        "passed_expectations": all(r.matches_expectation for r in results),
    }


def render_report(matrix: dict[str, Any]) -> str:
    meta = matrix["metadata"]
    lines = [
        "Coexistence rehearsal (FAR-3129)",
        "================================",
        "",
        f"from release : {meta['from_image']} ({meta['from_version']})",
        f"to release   : {meta['to_image']} ({meta['to_version']})",
    ]
    if meta.get("shape") == "kind":
        lines.extend(
            [
                f"cluster      : {meta.get('cluster', '')}",
                f"namespace    : {meta.get('namespace', '')}",
                f"chart        : {meta.get('chart', '')}",
                f"releases     : {meta.get('from_release', '')} -> {meta.get('to_release', '')} (migration Job pre-install hook)",
                f"ports        : from={meta['from_port']} to={meta['to_port']} (kubectl port-forward)",
            ]
        )
    else:
        lines.extend(
            [
                f"compose      : {meta['compose_file']}",
                f"project      : {meta['project_name']}",
                f"ports        : from={meta['from_port']} to={meta['to_port']}",
            ]
        )
    lines.extend([f"host         : {meta['host']}", f"generated    : {matrix['generated_at']}"])
    if meta.get("phases"):
        lines.extend(["", "Phase timings", "-------------"])
        lines.extend(f"{phase['phase']}: {phase['elapsed_seconds']:.1f}s" for phase in meta["phases"])
    if meta.get("elapsed_seconds") is not None:
        lines.append(f"total elapsed: {meta['elapsed_seconds']:.1f}s")
    lines.extend(["", "Pass/fail matrix", "----------------"])
    for row in matrix["assertions"]:
        lines.append(f"{row['status']:4}  {row['id']}  (expected {row['expected']})  {row['elapsed_seconds']:.1f}s")
        lines.append(f"      {row['title']}")
        if row["detail"]:
            lines.append(f"      {row['detail']}")
    if matrix.get("step_error"):
        lines.extend(["", f"Step error: {matrix['step_error']}"])
    lines.extend(["", f"All expectations matched: {matrix['passed_expectations']}"])
    return "\n".join(lines) + "\n"


def _write_final_evidence(directory: Path, matrix: dict[str, Any], secrets: set[str]) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    matrix_text = _redact(json.dumps(matrix, indent=2, sort_keys=True, default=str), secrets)
    (directory / "matrix.json").write_text(matrix_text, encoding="utf-8")
    report = _redact(render_report(matrix), secrets)
    (directory / "report.txt").write_text(report, encoding="utf-8")
    return report
