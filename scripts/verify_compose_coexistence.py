#!/usr/bin/env python3
"""Coexistence rehearsal: prove a previous release and the next release can serve one database.

FAR-3129. The upgrade rehearsal (``verify_compose_upgrade_rollback.py``) proves a
single-release cutover and the recovery path. It does NOT prove the window that
makes a rolling, zero-downtime upgrade possible: a previous release and the next
release both serving the SAME Postgres and the SAME Redis queue at the same
time. This harness builds that window against Docker Compose and asserts, with a
machine-readable and human-readable pass/fail matrix, what actually holds.

What it does (default: previous published release -> current HEAD build):

1. Bring up the previous release (``FROM``) with Postgres and Redis, and seed
   real state through its REST API: the organisation, a schema, a pipeline, one
   COMPLETED run, an in-flight run parked at a human gate, and an API key.
2. Read the in-flight run's event stream from the FROM instance (this is the
   client that later reconnects).
3. Migrate the database to the next release's (``TO``) single Alembic head with
   the product's own runner (``alembic upgrade heads``, which takes the
   product's migration advisory lock), while FROM keeps serving.
4. Bring up the TO release ALONGSIDE FROM, against the same database and Redis,
   on a different host port.
5. Assert:
   A. FROM serves the reads and the writes it supports against the new schema,
      hitting real endpoints, and reports a readiness body consistent with its
      own checks (a database ahead of the image is expected to report the
      ``migrations`` check degraded, not to crash).
   B. A run FROM enqueued and left parked is handed over and completed by TO,
      with exactly one human-gate review (no duplicate side effect).
   C. A client that read run events from FROM, disconnected, then reconnected to
      TO still receives the run's events across the gap from the durable
      ``run_events`` log.
   D. The state seeded before the migration is still readable and correct after
      it, through both releases, including the API key.

Exit status is 0 when every assertion matches its expectation (all expect
PASS), and 1 otherwise - an HTTP error or an empty replay fails assertion C.
The evidence directory holds
``matrix.json`` (machine-readable), ``report.txt`` (human-readable), a
``commands.jsonl`` transcript, and a pre-migration ``pg_dump``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import socket
import subprocess  # nosec B404 - fixed docker/curl argv lists, no shell
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Compose services this harness drives. The app copies are the two releases.
_POSTGRES_SERVICE = "postgres"
_REDIS_SERVICE = "redis"
_FROM_SERVICE = "from-app"
_TO_SERVICE = "to-app"

_POSTGRES_DB = "farna_control"
_POSTGRES_USER = "farna_control"

#: The readiness endpoint served by nginx on port 80 of each app copy.
_READY_PATH = "/healthz/ready"

#: The all-in-one image's readiness can legitimately take minutes on a cold,
#: loaded host (the whole migration chain plus the boot seeders). This is the
#: floor for a healthy wait; a not-ready wait is bounded by --timeout only.
_READY_MINIMUM_WAIT_SECONDS = 420

#: How long a seeded or handed-over run may take to reach its next state.
_RUN_STATE_WAIT_SECONDS = 300

#: The previously published release used when neither --from-tag nor
#: --from-image is given. Documented in docs/operations/coexistence-rehearsal.md;
#: a rehearsal is meant to be re-pinned to the current previous release.
_DEFAULT_FROM_TAG = "v0.4.7"

#: Sentinel for "build the current HEAD as the next release".
_HEAD_SENTINEL = "head"

#: Bound the one-time HEAD image build so a wedged ``docker build`` is killed
#: rather than running until the job's 120-minute limit. Larger than the
#: per-command ``--timeout`` because a cold, loaded build legitimately takes
#: minutes.
_HEAD_BUILD_TIMEOUT_SECONDS = 1800

_IMAGE_REPO = "ghcr.io/farnalabs/farna-control"
_ALL_IN_ONE_DOCKERFILE = "deploy/docker/Dockerfile.all-in-one"

#: A schema the seeded pipeline's manual node writes its output against.
_OUTPUT_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": []}
_MANUAL_OUTPUT = {"ok": True}

#: Marker table written straight into the database before the migration and
#: read back after it, independent of any application code path. Values are
#: module literals, never interpolated from input.
_PROBE_TABLE = "coexistence_rehearsal_probe"
_PROBE_KEY = "pre-migration"
_PROBE_VALUE = "survives-the-migration"

#: Environment names whose values must never appear in the evidence transcript.
_SECRET_ENV_PARTS = ("SECRET", "PASSWORD", "TOKEN", "FERNET", "CREDENTIAL", "PRIVATE_KEY", "API_KEY")

_HEAD_BUILD_TAG = "coexistence-head"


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


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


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


def _validate_image_ref(value: str, *, name: str) -> str:
    """Accept a tag or a full image reference; reject shell metacharacters.

    A bare tag (``v0.4.7``) becomes ``<repo>:<tag>``. A value containing a
    registry/repository separator is used verbatim. The value reaches argv
    elements only (no shell), but it is still validated so a typo cannot become
    a surprising image.
    """
    if not value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", value):
        raise RehearsalError(f"{name} is not a valid image tag or reference: {value!r}")
    if "/" in value or "@" in value or value.count(":") > 1:
        return value
    return f"{_IMAGE_REPO}:{value}"


def _safe_project_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-_")
    return (cleaned or "coexistence")[:60]


def _free_loopback_port() -> int:
    """Return a currently-free loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _project_name_for(worktree: Path, evidence_dir: Path) -> str:
    digest = hashlib.sha256(f"{worktree}:{evidence_dir}:{os.getpid()}".encode()).hexdigest()[:10]
    return _safe_project_name(f"coexist-{digest}")


def build_compose_command(compose_file: Path, project_name: str, env_file: Path, *args: str) -> list[str]:
    return [
        "docker",
        "compose",
        "-p",
        project_name,
        "--env-file",
        str(env_file),
        "-f",
        str(compose_file),
        *args,
    ]


# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------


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
        """Re-redact artefacts written before this secret was known.

        Runtime credentials (the login access token, the minted API-key value
        and the HITL claim token) only exist after their HTTP response has been
        captured, so the stdout/stderr artefacts and the transcript written by
        ``record`` briefly hold them. Re-scrubbing on every newly learned secret
        guarantees that the evidence directory uploaded as a CI artifact never
        carries a minted credential.
        """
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
            # argv can carry a JSON body with a password or an access token, so
            # it is redacted exactly like stdout/stderr.
            "argv": [_redact(part, self.secrets) for part in result.argv],
            "returncode": result.returncode,
            "outcome": outcome,
            "stdout_file": f"{stem}.stdout",
            "stderr_file": f"{stem}.stderr",
        }
        with self._transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return stem


# --------------------------------------------------------------------------
# The rehearsal
# --------------------------------------------------------------------------


class Rehearsal:
    def __init__(
        self,
        *,
        compose_file: Path,
        compose_dir: Path,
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
        extra_compose_files: list[Path] | None = None,
    ) -> None:
        self.compose_file = compose_file
        # FAR-3149: additive compose overrides (e.g. a source bind-mount used by
        # the takeover measurement to A/B two source trees on one image). The
        # weekly rehearsal itself passes none, so its behaviour is unchanged.
        self.extra_compose_files = list(extra_compose_files or ())
        self.compose_dir = compose_dir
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
        # The minted API-key value is used from memory only; it is never written
        # to the evidence directory (the id is what the seeded state records).
        self._api_key_value = ""

    # -- command / compose plumbing ---------------------------------------

    def _base_env(self) -> dict[str, str]:
        return dict(os.environ)

    def command(self, name: str, argv: list[str], *, expected: str = "success", timeout: int | None = None) -> CommandResult:
        raw = subprocess.run(  # argv list, never a shell
            argv,
            cwd=self.compose_dir,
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

    def compose(self, name: str, *args: str, expected: str = "success", timeout: int | None = None) -> CommandResult:
        argv = [
            "docker",
            "compose",
            "-p",
            self.project_name,
            "--env-file",
            str(self.env_file),
            "-f",
            str(self.compose_file),
            *(part for override in self.extra_compose_files for part in ("-f", str(override))),
            *args,
        ]
        return self.command(name, argv, expected=expected, timeout=timeout)

    # -- HTTP helpers ------------------------------------------------------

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
        """Poll readiness until the body is reachable and (by default) returns 200."""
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

    # -- database helpers --------------------------------------------------

    def psql(self, name: str, statement: str, *, expected: str = "success") -> CommandResult:
        return self.compose(
            name,
            "exec",
            "-T",
            _POSTGRES_SERVICE,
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

    def alembic_heads_in_image(self, name: str, service: str) -> str:
        result = self.compose(name, "run", "--rm", "--no-deps", "--entrypoint", "alembic", service, "heads")
        heads = {line[: -len("(head)")].strip() for line in result.stdout.splitlines() if line.strip().endswith("(head)")}
        if len(heads) != 1:
            raise RehearsalError(f"{name}: the image reports {len(heads)} Alembic head(s) {sorted(heads)!r}; expected exactly one")
        return next(iter(heads))

    def database_revisions(self, name: str) -> tuple[str, ...]:
        result = self.psql(name, "SELECT version_num FROM alembic_version ORDER BY version_num")
        return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())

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
        # The org id is the scoping identity the seeded state must still carry
        # after the migration. `/auth/me` does not surface it in every release,
        # so read it from the pipeline the API just created for this org.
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

        # A COMPLETED run: trigger, wait for the human gate, submit the manual
        # output, wait for completion. Uses only real endpoints, no model.
        completed_run_id = self._trigger_run("from-api-trigger-completed", base_port, token, pipeline_id)
        self._drive_manual_gate_to_completion("from", base_port, token, completed_run_id)

        # The IN-FLIGHT run: trigger and leave it parked at the human gate. This
        # is the run that spans the migration and is handed over to the next
        # release (assertions B and C).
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
        # Register the secret so the response body recorded by the create call is
        # scrubbed, but keep the value OUT of the persisted seeded state.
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

    def _record_json(self, name: str, payload: Any) -> None:
        rendered = json.dumps(payload, indent=2, sort_keys=True, default=str)
        (self.evidence.directory / f"{name}.json").write_text(_redact(rendered, self.evidence.secrets), encoding="utf-8")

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
        parked = self._wait_run_state(f"{label}-completed-run-parked", port, token, run_id, {"awaiting_human"})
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
        del parked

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
        # "matches what it actually reports", not "is green": the product's
        # aggregate verdict is computed by health.evaluate_readiness from the
        # NON-advisory GATING checks only. break_glass, event_loop_lag and the
        # sweep checks are advisory and never move it, and dispatcher_reconcile
        # gates only at its "unavailable" tier. Re-deriving the expectation from
        # every body check would therefore always read "degraded" in this stack
        # (break_glass is always degraded here) and fail the rehearsal
        # spuriously, so assert only what the body itself guarantees: the HTTP
        # code matches the aggregate, the aggregate is a real verdict, and
        # migrations — the one check this rehearsal deliberately muddies — is a
        # non-unavailable verdict. A database ahead of the image is expected to
        # report `migrations: degraded`.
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

    def _signal_from_runs_worker(self, signal_name: str) -> dict[str, Any]:
        """Send a signal (by NAME) to the FROM instance's SAQ runs worker only.

        SIGSTOP/SIGCONT force the shared-queue drain to be performed by the TO
        instance: the job stays on the shared Redis queue, but only the TO runs
        worker is able to claim it while the FROM worker is stopped. This runs
        entirely inside the FROM container we own; it never signals a process
        on the host. The signal is named (never numeric) because Linux signal
        numbers differ from the historical values (SIGSTOP is 19, not 16): a
        numeric guess once killed the worker instead of freezing it. The
        reported ``states`` are the post-signal /proc states, so a caller can
        prove the worker was actually frozen (state ``T``), not merely signalled.
        """
        code = (
            "import json, os, signal, time\n"
            f"sig = getattr(signal, {signal_name!r})\n"
            "me = os.getpid()\n"
            "found = []\n"
            "for pid in os.listdir('/proc'):\n"
            "    if not pid.isdigit() or int(pid) == me:\n"
            "        continue\n"
            "    try:\n"
            "        cmd = open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\\x00', b' ')\n"
            "    except OSError:\n"
            "        continue\n"
            "    if b'saq_worker.runs_settings' in cmd and b'python' in cmd and b'-m saq' in cmd:\n"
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
            "    # SIGSTOP is delivered asynchronously; poll briefly until every\n"
            "    # matched worker reports the stopped state ('T').\n"
            "    deadline = time.time() + 3.0\n"
            "    while time.time() < deadline and not (found and all(state == 'T' for state in states.values())):\n"
            "        time.sleep(0.05)\n"
            "        states = read_states()\n"
            "print(json.dumps({'signalled': found, 'states': states}))\n"
        )
        result = self.compose(f"from-runs-worker-{signal_name.lower()}", "exec", "-T", _FROM_SERVICE, "python", "-c", code)
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "{}"
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {"signalled": [], "states": {}, "raw": line}

    def assert_queue_shared(self, from_token: str) -> None:
        """A run enqueued by FROM is drained by TO on the shared queue, exactly once.

        The FROM runs worker is frozen for the duration so the claim can only be
        made by the TO instance; the job stays on the shared Redis queue
        throughout, which is the point being proven.
        """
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
            # Mark for resume as soon as any worker was signalled, so a partial
            # freeze can never be left stopped if the state check below fails.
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
            # Attribute the drain to the TO instance by its own worker log (soft
            # evidence: the run id may be logged indirectly, so absence is not a
            # failure - the frozen FROM worker is the primary proof).
            logs = self.compose("to-runs-worker-log", "logs", "--no-color", "to-app", expected="captured")
            evidence["to_worker_log_mentions_run"] = run_id in logs.text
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

    def assert_events_across_reconnect(
        self,
        to_token: str,
        from_events: list[dict[str, Any]],
        *,
        from_events_read_error: str | None = None,
    ) -> None:
        started = time.monotonic()
        run_id = self._seeded["inflight_run_id"]
        from_last_seq = max((int(event.get("seq") or 0) for event in from_events), default=0)
        # The reconnecting client reads TO from cursor 0, so the assertion
        # reflects only what TO can replay from the durable shared log.
        to_client_cursor = 0
        after_reconnect: list[dict[str, Any]] = []
        read_error: str | None = None
        try:
            to_events = self.read_run_events("to-reconnect-events", self.to_port, to_token, run_id, to_client_cursor)
        except RehearsalError as exc:
            # An HTTP error (including a 500) is a failed assertion, not a
            # swallowed step error: record it in the matrix with detail.
            read_error = str(exc)
        else:
            after_reconnect = [event for event in to_events if int(event.get("seq") or 0) > to_client_cursor]
        evidence = {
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
        # The reconnecting client must receive the events emitted between the
        # disconnect and the reconnect from the durable log (FAR-3134).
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
        """Mismatches when reading the seeded run + pipeline through one release."""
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

    def _pre_migration_api_key_problem(self, key_value: str, evidence: dict[str, Any]) -> str | None:
        """Problem text if the API key minted before the migration stops authenticating."""
        try:
            key_pipelines = self.api("seeded-api-key-auth", self.to_port, "GET", "/api/v1/pipelines", token=key_value)
            evidence["api_key_authenticated"] = True
            evidence["api_key_pipeline_count"] = len((key_pipelines or {}).get("items") or []) if isinstance(key_pipelines, dict) else None
        except RehearsalError as exc:
            return f"the pre-migration API key no longer authenticates: {exc}"
        return None

    def _probe_row_problem(self, evidence: dict[str, Any]) -> str | None:
        """Problem text if the application-independent marker row did not survive."""
        try:
            marker = self.psql("seeded-probe-row", f"SELECT note FROM {_PROBE_TABLE} WHERE probe_key = '{_PROBE_KEY}'")
            evidence["probe_row"] = marker.stdout.strip()
            if marker.stdout.strip() != _PROBE_VALUE:
                return "the database probe row written before the migration is missing or changed"
        except RehearsalError as exc:
            return str(exc)
        return None

    def assert_seeded_data(self, from_token: str, to_token: str, key_value: str) -> None:
        started = time.monotonic()
        evidence: dict[str, Any] = {}
        detail_parts: list[str] = []
        for label, port, token in (("from", self.from_port, from_token), ("to", self.to_port, to_token)):
            detail_parts.extend(self._seeded_run_mismatches(label, port, token, evidence))
        # The API key minted before the migration must still authenticate.
        api_key_problem = self._pre_migration_api_key_problem(key_value, evidence)
        if api_key_problem is not None:
            detail_parts.append(api_key_problem)
        # The application-independent marker row must survive.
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

    # -- the local step helper --------------------------------------------

    def write_probe_row(self) -> None:
        statement = f"CREATE TABLE IF NOT EXISTS {_PROBE_TABLE} (probe_key text PRIMARY KEY, note text NOT NULL); INSERT INTO {_PROBE_TABLE} (probe_key, note) VALUES ('{_PROBE_KEY}', '{_PROBE_VALUE}') ON CONFLICT (probe_key) DO UPDATE SET note = EXCLUDED.note;"
        self.psql("write-probe-row", statement)

    def snapshot_database(self) -> None:
        destination = self.evidence.directory / "pre-migration.dump"
        # pg_dump to stdout, captured by this process and written to the host.
        result = self.compose("pg-dump-pre-migration", "exec", "-T", _POSTGRES_SERVICE, "pg_dump", "-U", _POSTGRES_USER, "-d", _POSTGRES_DB)
        destination.write_text(_redact(result.stdout, self.evidence.secrets), encoding="utf-8")
        if not result.stdout.strip():
            raise RehearsalError("pre-migration pg_dump produced no output")


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip():
            values[name.strip()] = value.strip().strip('"').strip("'")
    return values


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
        f"compose      : {meta['compose_file']}",
        f"project      : {meta['project_name']}",
        f"ports        : from={meta['from_port']} to={meta['to_port']}",
        f"host         : {meta['host']}",
        f"generated    : {matrix['generated_at']}",
        "",
        "Pass/fail matrix",
        "----------------",
    ]
    for row in matrix["assertions"]:
        lines.append(f"{row['status']:4}  {row['id']}  (expected {row['expected']})  {row['elapsed_seconds']:.1f}s")
        lines.append(f"      {row['title']}")
        if row["detail"]:
            lines.append(f"      {row['detail']}")
    lines.extend(
        [
            "",
            f"All expectations matched: {matrix['passed_expectations']}",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_final_evidence(directory: Path, matrix: dict[str, Any], secrets: set[str]) -> str:
    """Write the redacted ``matrix.json`` and ``report.txt``; return the report.

    The evidence directory is uploaded whole as a CI artifact, so both files
    are redacted exactly like the command transcript — the matrix's
    ``step_error`` and assertion details can embed an API response body that
    carries a minted credential.
    """
    matrix_text = _redact(json.dumps(matrix, indent=2, sort_keys=True, default=str), secrets)
    (directory / "matrix.json").write_text(matrix_text, encoding="utf-8")
    report = _redact(render_report(matrix), secrets)
    (directory / "report.txt").write_text(report, encoding="utf-8")
    return report


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--compose-file", type=Path, default=Path(__file__).resolve().parents[1] / "deploy" / "compose" / "docker-compose.coexistence.yml")
    parser.add_argument("--from-tag", default=os.environ.get("FROM_TAG", _DEFAULT_FROM_TAG), help="previous published release tag (default: %(default)s)")
    parser.add_argument("--to-tag", default=os.environ.get("TO_TAG", _HEAD_SENTINEL), help="next release tag, or 'head' to build the current checkout (default: %(default)s)")
    parser.add_argument("--from-image", help="full image reference for the previous release (overrides --from-tag)")
    parser.add_argument("--to-image", help="full image reference for the next release (overrides --to-tag)")
    parser.add_argument("--from-port", type=int, help="host port for the previous release (default: a free loopback port)")
    parser.add_argument("--to-port", type=int, help="host port for the next release (default: a free loopback port)")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=180, help="per-command timeout (seconds)")
    parser.add_argument("--project-name", help="compose project name (default: derived from worktree + pid)")
    parser.add_argument("--keep", action="store_true", help="skip teardown (debugging only)")
    parser.add_argument("--no-build", action="store_true", help="never build HEAD; require an explicit published --to-tag/--to-image")
    return parser.parse_args(argv)


def _resolve_images(args: argparse.Namespace, repo_root: Path) -> tuple[str, str, str, str]:
    if args.from_image:
        from_image = _validate_image_ref(args.from_image, name="--from-image")
        from_version = args.from_tag
    else:
        from_image = _validate_image_ref(args.from_tag, name="--from-tag")
        from_version = args.from_tag

    if args.to_image:
        to_image = _validate_image_ref(args.to_image, name="--to-image")
        to_version = args.to_tag
    elif args.to_tag == _HEAD_SENTINEL:
        if args.no_build:
            raise RehearsalError("--to-tag head needs a build; pass --to-image/--to-tag, or drop --no-build")
        to_image = _build_head_image(repo_root)
        to_version = _HEAD_BUILD_TAG
    else:
        to_image = _validate_image_ref(args.to_tag, name="--to-tag")
        to_version = args.to_tag
    return from_image, to_image, from_version, to_version


def _build_head_image(repo_root: Path) -> str:
    """Build the current checkout as the all-in-one image and return its ref."""
    image = _validate_image_ref(f"{_IMAGE_REPO}:{_HEAD_BUILD_TAG}", name="--to-image")
    argv = [
        "docker",
        "build",
        "-f",
        str(repo_root / _ALL_IN_ONE_DOCKERFILE),
        "-t",
        image,
        str(repo_root),
    ]
    print(f"Building current HEAD as {image} ...", flush=True)
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_HEAD_BUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RehearsalError(f"HEAD build exceeded {_HEAD_BUILD_TIMEOUT_SECONDS}s and was killed") from exc
    if result.returncode != 0:
        raise RehearsalError(f"HEAD build failed with exit {result.returncode}: {_tail(result.stderr, limit=800)}")
    return image


def _write_env_file(
    path: Path,
    *,
    from_image: str,
    to_image: str,
    from_version: str,
    to_version: str,
    from_port: int,
    to_port: int,
    extra_env: dict[str, str] | None = None,
) -> set[str]:
    """Generate the compose interpolation + application environment."""
    db_password = os.environ.get("FARNA_CONTROL_DB_PASSWORD") or uuid.uuid4().hex
    secret_key = os.environ.get("SECRET_KEY") or (uuid.uuid4().hex + uuid.uuid4().hex)
    # FERNET_KEY must be a real Fernet key: urlsafe base64 of 32 bytes.
    fernet_key = os.environ.get("FERNET_KEY") or _generate_fernet_key()
    saq_user = os.environ.get("SAQ_AUTH_USERNAME") or "rehearsal"
    saq_password = os.environ.get("SAQ_AUTH_PASSWORD") or uuid.uuid4().hex
    admin_email = "admin@farna.dev"
    admin_password = os.environ.get("REHEARSAL_ADMIN_PASSWORD") or f"Rehearsal-{uuid.uuid4().hex}"
    values = {
        "FARNA_CONTROL_DB_PASSWORD": db_password,
        "SECRET_KEY": secret_key,
        "FERNET_KEY": fernet_key,
        "SAQ_AUTH_USERNAME": saq_user,
        "SAQ_AUTH_PASSWORD": saq_password,
        "FARNA_CONTROL_USERS": f"{admin_email}:{admin_password}",
        "FROM_IMAGE": from_image,
        "TO_IMAGE": to_image,
        "FROM_VERSION": from_version,
        "TO_VERSION": to_version,
        "FROM_PORT": str(from_port),
        "TO_PORT": str(to_port),
        "FARNA_CONTROL_LOG_LEVEL": os.environ.get("FARNA_CONTROL_LOG_LEVEL", "info"),
    }
    if extra_env:
        values.update(extra_env)
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    # Extra values are redacted too: an added value may itself be a credential
    # (the takeover measurement's deploy drain token), and redacting a harmless
    # one costs nothing.
    return {db_password, secret_key, fernet_key, saq_password, admin_password, *(extra_env or {}).values()}


def _generate_fernet_key() -> str:
    import base64
    import secrets as _secrets

    return base64.urlsafe_b64encode(_secrets.token_bytes(32)).decode("ascii")


def _teardown(compose_file: Path, project_name: str, env_file: Path, compose_dir: Path, *, timeout: int, evidence: Evidence) -> None:
    argv = build_compose_command(compose_file, project_name, env_file, "down", "--volumes", "--remove-orphans", "--timeout", "30")
    try:
        result = subprocess.run(argv, cwd=compose_dir, env=dict(os.environ), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
        evidence.record(CommandResult("teardown", tuple(argv), result.returncode, result.stdout or "", result.stderr or ""), outcome="teardown" if result.returncode == 0 else f"teardown-exit:{result.returncode}")
        print(f"Teardown project {project_name}: exit {result.returncode}", flush=True)
    except subprocess.TimeoutExpired:
        print(f"Teardown of {project_name} timed out; containers may remain", file=sys.stderr)


def _run_rehearsal(args: argparse.Namespace) -> int:
    compose_file = args.compose_file.resolve()
    if not compose_file.is_file():
        raise RehearsalError(f"compose file does not exist: {compose_file}")
    compose_dir = compose_file.parent
    repo_root = compose_file.resolve().parents[2]

    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)

    from_image, to_image, from_version, to_version = _resolve_images(args, repo_root)

    from_port = args.from_port or _free_loopback_port()
    to_port = args.to_port
    if to_port is None:
        to_port = _free_loopback_port()
        while to_port == from_port:
            to_port = _free_loopback_port()

    project_name = _safe_project_name(args.project_name) if args.project_name else _project_name_for(compose_file.parent, evidence_dir)
    # The generated environment file holds the rehearsal's secrets (DB
    # password, SECRET_KEY, FERNET_KEY, admin password). Keep it OUTSIDE the
    # evidence directory, which is uploaded as a CI artifact, and delete it in
    # the finally block.
    env_dir = Path(tempfile.mkdtemp(prefix="coexistence-env-"))
    env_file = env_dir / "compose.env"
    env_secrets = _write_env_file(env_file, from_image=from_image, to_image=to_image, from_version=from_version, to_version=to_version, from_port=from_port, to_port=to_port)
    evidence = Evidence(evidence_dir, secrets=env_secrets)
    rehearsal = Rehearsal(
        compose_file=compose_file,
        compose_dir=compose_dir,
        env_file=env_file,
        project_name=project_name,
        from_image=from_image,
        to_image=to_image,
        from_version=from_version,
        to_version=to_version,
        from_port=from_port,
        to_port=to_port,
        evidence=evidence,
        timeout=args.timeout,
    )
    meta = {
        "from_image": from_image,
        "to_image": to_image,
        "from_version": from_version,
        "to_version": to_version,
        "compose_file": str(compose_file),
        "project_name": project_name,
        "from_port": from_port,
        "to_port": to_port,
        "host": f"{platform.node()} ({platform.platform()})",
        "worktree": str(repo_root),
    }
    step_error: Exception | None = None
    try:
        _execute(rehearsal)
    except Exception as exc:  # recorded, then reraised after the matrix is written
        step_error = exc
        raise
    finally:
        if not args.keep:
            _teardown(compose_file, project_name, env_file, compose_dir, timeout=args.timeout, evidence=evidence)
        _shutil_rmtree(env_dir)
        matrix = render_matrix(rehearsal.result, meta)
        if step_error is not None:
            matrix["step_error"] = f"{type(step_error).__name__}: {step_error}"
            matrix["passed_expectations"] = False
        # The whole evidence directory is uploaded as a CI artifact, so the
        # matrix and report get the same defense-in-depth redaction as the
        # command transcript: ``step_error`` and assertion details can embed a
        # response body carrying a minted credential.
        report = _write_final_evidence(evidence_dir, matrix, evidence.secrets)
        print()
        print(report)
        if step_error is not None:
            print(_redact(f"rehearsal stopped before the matrix completed: {type(step_error).__name__}: {step_error}", evidence.secrets), file=sys.stderr)
    return 0 if matrix["passed_expectations"] else 1


def _shutil_rmtree(path: Path) -> None:
    import shutil

    with contextlib.suppress(OSError):
        shutil.rmtree(path, ignore_errors=True)


def _execute(rehearsal: Rehearsal) -> None:
    rehearsal.command("docker-version", ["docker", "version"], expected="success")

    # 1. Previous release, with its own Postgres and Redis.
    rehearsal.compose("up-from", "up", "-d", "--remove-orphans", _FROM_SERVICE)
    rehearsal.wait_ready("from-ready", rehearsal.from_port)

    # 2. Seed real state and start the in-flight run.
    rehearsal._seed(rehearsal.from_port)
    from_token = rehearsal.login("from-api-login-events", rehearsal.from_port)
    # This pre-read only feeds C's evidence/detail: assertion C reads the
    # candidate at cursor 0 and decides on the candidate's response. A previous
    # release that predates the durable run-event read (or serves its endpoint
    # with a bug) is recorded as a visible warning here and must not abort the
    # whole rehearsal before any assertion runs.
    from_events: list[dict[str, Any]] = []
    from_events_read_error: str | None = None
    try:
        from_events = rehearsal.read_run_events("from-events-before-disconnect", rehearsal.from_port, from_token, rehearsal._seeded["inflight_run_id"], 0)
    except (RehearsalError, subprocess.SubprocessError) as exc:
        from_events_read_error = str(exc)
        print(
            f"::warning::previous release events pre-read failed; continuing without it: {_redact(from_events_read_error, rehearsal.evidence.secrets)}",
            file=sys.stderr,
        )

    # 3. Migrate the database with the product's own runner, FROM still serving.
    rehearsal.snapshot_database()
    rehearsal.write_probe_row()
    before = rehearsal.database_revisions("database-revisions-before-migration")
    to_head = rehearsal.alembic_heads_in_image("to-image-heads", _TO_SERVICE)
    rehearsal.compose("migrate-alignment", "run", "--rm", "--no-deps", "--entrypoint", "python", _TO_SERVICE, "-m", "farna.db.alignment")
    rehearsal.compose("migrate", "run", "--rm", "--no-deps", "--entrypoint", "alembic", _TO_SERVICE, "upgrade", "heads", timeout=max(rehearsal.timeout, 900))
    after = rehearsal.database_revisions("database-revisions-after-migration")
    if after != (to_head,):
        raise RehearsalError(f"the database is at {', '.join(after) or '<none>'} after migrating, expected the TO head {to_head!r} (was {', '.join(before) or '<none>'})")

    # 4. The next release alongside the previous one, same database and Redis.
    rehearsal.compose("up-to-alongside", "up", "-d", "--remove-orphans", _TO_SERVICE)
    rehearsal.wait_ready("to-ready", rehearsal.to_port)

    # 5. Assertions.
    from_token = rehearsal.login("from-api-login-assert", rehearsal.from_port)
    to_token = rehearsal.login("to-api-login-assert", rehearsal.to_port)
    rehearsal.assert_from_serves(from_token)
    rehearsal.assert_from_readiness()
    rehearsal.assert_handover(to_token)
    rehearsal.assert_queue_shared(from_token)
    rehearsal.assert_events_across_reconnect(to_token, from_events, from_events_read_error=from_events_read_error)
    rehearsal.assert_seeded_data(from_token, to_token, rehearsal._api_key_value)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return _run_rehearsal(args)
    except (RehearsalError, subprocess.TimeoutExpired) as exc:
        print(f"coexistence rehearsal could not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
