from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from aiodocker.exceptions import DockerError
from dotenv import dotenv_values

from farna.core.bundled_runner.runner_reconciler import _DockerWorkspaceSource
from farna.core.runtime_provider.local import WORKSPACE_DIR_PREFIX
from farna.core.runtime_provider.process_sandbox import MXC_PROBE_CONTAINER_PREFIX
from farna.core.workspace_labels import RUN_ID as RUN_LABEL_KEY
from farna.db.url_utils import fix_database_url
from tests.docker._two_worker_harness import (
    marker_bearing_run_ids,
    run_diagnostics,
)

_log = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "rejected", "superseded"})


class NativeMatrixError(AssertionError):
    pass


def read_composed_env(data_dir: Path) -> dict[str, str]:
    path = data_dir / "config.env"
    try:
        with path.open(encoding="utf-8") as stream:
            parsed = dotenv_values(stream=stream, interpolate=False)
    except OSError as exc:
        raise NativeMatrixError(f"cannot read the install's composed config at {path}: {exc}") from exc
    return {key: value for key, value in parsed.items() if value is not None}


def _asyncpg_sqlalchemy_url(url: str) -> str:
    fixed = fix_database_url(url)
    if fixed.startswith("postgresql://"):
        return "postgresql+asyncpg://" + fixed[len("postgresql://") :]
    return fixed


@dataclass(frozen=True)
class NativeMatrixConfig:
    base_url: str
    data_dir: Path
    install_root: Path
    admin_email: str
    admin_password: str
    cli: Path | None = None

    @classmethod
    def from_env(cls) -> NativeMatrixConfig | None:
        base_url = os.environ.get("FARNA_NATIVE_MATRIX_BASE_URL", "").strip()
        if not base_url:
            return None
        data_dir = os.environ.get("FARNA_NATIVE_MATRIX_DATA_DIR", "").strip()
        install_root = os.environ.get("FARNA_NATIVE_MATRIX_INSTALL_ROOT", "").strip()
        email = os.environ.get("FARNA_NATIVE_MATRIX_ADMIN_EMAIL", "").strip()
        password = os.environ.get("FARNA_NATIVE_MATRIX_ADMIN_PASSWORD", "").strip()
        cli = os.environ.get("FARNA_NATIVE_MATRIX_CLI", "").strip()
        missing = [
            name
            for name, value in (
                ("FARNA_NATIVE_MATRIX_DATA_DIR", data_dir),
                ("FARNA_NATIVE_MATRIX_INSTALL_ROOT", install_root),
                ("FARNA_NATIVE_MATRIX_ADMIN_EMAIL", email),
                ("FARNA_NATIVE_MATRIX_ADMIN_PASSWORD", password),
            )
            if not value
        ]
        if missing:
            raise NativeMatrixError(f"incomplete native matrix configuration: missing {', '.join(missing)}")
        return cls(
            base_url=base_url,
            data_dir=Path(data_dir),
            install_root=Path(install_root),
            admin_email=email,
            admin_password=password,
            cli=Path(cli) if cli else None,
        )

    @property
    def bundled_executor(self) -> Path:
        return self.install_root / "mxc" / "lxc-exec"

    @property
    def database_admin_url(self) -> str:
        composed = read_composed_env(self.data_dir)
        url = composed.get("DATABASE_ADMIN_URL", "").strip()
        if not url:
            raise NativeMatrixError(f"the install's composed config ({self.data_dir / 'config.env'}) has no DATABASE_ADMIN_URL")
        return _asyncpg_sqlalchemy_url(url)

    @property
    def launcher_log_path(self) -> Path:
        return self.data_dir / "launcher.log"

    def launcher_log_text(self) -> str:
        try:
            return self.launcher_log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


async def launcher_status(config: NativeMatrixConfig) -> dict[str, Any]:
    cli = config.cli
    if cli is None:
        raise NativeMatrixError("FARNA_NATIVE_MATRIX_CLI is not configured; the worker-topology proof needs the installed CLI's status --json")
    if not cli.is_file():
        raise NativeMatrixError(f"the configured native matrix CLI does not exist: {cli}")
    proc = await asyncio.create_subprocess_exec(
        str(cli),
        "status",
        "--json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
    except TimeoutError as exc:
        proc.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        raise NativeMatrixError(f"'farna-control status --json' did not answer within 30s: {cli}") from exc
    if proc.returncode != 0:
        raise NativeMatrixError(f"'farna-control status --json' exited {proc.returncode}: {stderr.decode('utf-8', errors='replace')[:1000]}")
    try:
        parsed = json.loads(stdout.decode("utf-8"))
    except ValueError as exc:
        raise NativeMatrixError(f"'farna-control status --json' returned unparseable JSON: {stdout[:1000]!r}") from exc
    if not isinstance(parsed, dict):
        raise NativeMatrixError(f"'farna-control status --json' returned a non-object payload: {type(parsed).__name__}")
    return parsed


def read_proc_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError as exc:
        raise NativeMatrixError(f"cannot read /proc/{pid}/environ for worker {pid}: {exc}") from exc
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        key, sep, value = entry.decode("utf-8", errors="replace").partition("=")
        if sep:
            env[key] = value
    return env


def read_proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError as exc:
        raise NativeMatrixError(f"cannot read /proc/{pid}/cmdline for pid {pid}: {exc}") from exc
    return [part for part in raw.decode("utf-8", errors="replace").split("\0") if part]


def child_pids_of(pid: int) -> list[int]:
    children_path = Path(f"/proc/{pid}/task/{pid}/children")
    try:
        raw = children_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise NativeMatrixError(f"cannot read {children_path} for the child pids of pid {pid}: {exc}") from exc
    return [int(token) for token in raw.split() if token.isdigit()]


def _require_ok(response: httpx.Response, what: str) -> Any:
    if response.status_code >= 400:
        raise NativeMatrixError(f"{what} failed: HTTP {response.status_code}: {response.text[:1500]}")
    return response.json()


class NativeMatrixApi:
    _TOKEN_REFRESH_SECONDS = 300.0

    def __init__(self, config: NativeMatrixConfig) -> None:
        self._config = config
        self._client = httpx.AsyncClient(
            base_url=config.base_url,
            timeout=httpx.Timeout(120.0, connect=15.0),
            trust_env=False,
        )
        self._token_issued_at: float | None = None
        self._workspace_id: str | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def login(self) -> None:
        response = await self._client.post(
            "/api/v1/auth/login",
            json={"email": self._config.admin_email, "password": self._config.admin_password},
        )
        payload = _require_ok(response, "POST /api/v1/auth/login")
        token = payload.get("access_token")
        if not token:
            raise NativeMatrixError(f"login returned no access_token: {payload}")
        self._client.headers["Authorization"] = f"Bearer {token}"
        self._token_issued_at = time.monotonic()

    async def _ensure_fresh_token(self) -> None:
        if self._token_issued_at is None or time.monotonic() - self._token_issued_at >= self._TOKEN_REFRESH_SECONDS:
            await self.login()

    async def set_concurrency(self, limit: int | None) -> dict[str, Any]:
        await self._ensure_fresh_token()
        response = await self._client.put(
            "/api/v1/admin/org/sandbox-concurrency",
            json={"sandbox_concurrency_limit": limit},
        )
        return _require_ok(response, "PUT /api/v1/admin/org/sandbox-concurrency")

    async def get_concurrency(self) -> dict[str, Any]:
        await self._ensure_fresh_token()
        response = await self._client.get("/api/v1/admin/org/sandbox-concurrency")
        return _require_ok(response, "GET /api/v1/admin/org/sandbox-concurrency")

    async def runners_status(self) -> dict[str, Any]:
        await self._ensure_fresh_token()
        response = await self._client.get("/api/v1/runners/status")
        return _require_ok(response, "GET /api/v1/runners/status")

    async def list_profiles(self) -> list[dict[str, Any]]:
        await self._ensure_fresh_token()
        response = await self._client.get("/api/v1/environment-profiles", params={"page": 1, "page_size": 100})
        payload = _require_ok(response, "GET /api/v1/environment-profiles")
        return list(payload.get("items", []))

    async def create_local_profile(self, name: str) -> str:
        await self._ensure_fresh_token()
        response = await self._client.post(
            "/api/v1/environment-profiles",
            json={
                "name": name,
                "provider_type": "local",
                "config_json": {"sandbox": {"engine": "mxc"}},
                "network_policy": "none",
                "max_node_seconds": 300,
                "persistence_policy": "ephemeral",
            },
        )
        payload = _require_ok(response, f"POST /api/v1/environment-profiles ({name})")
        return str(payload["id"])

    async def _default_workspace_id(self) -> str:
        if self._workspace_id is None:
            response = await self._client.get("/api/v1/workspaces", params={"page": 1, "page_size": 100})
            payload = _require_ok(response, "GET /api/v1/workspaces")
            items = payload.get("items", [])
            if not items:
                raise NativeMatrixError("GET /api/v1/workspaces returned no workspaces for pipeline creation")
            self._workspace_id = str(items[0]["id"])
        return self._workspace_id

    async def create_pipeline(self, name: str) -> str:
        await self._ensure_fresh_token()
        workspace_id = await self._default_workspace_id()
        response = await self._client.post(
            "/api/v1/pipelines",
            json={"workspace_id": workspace_id, "name": name, "max_concurrent_runs": 10},
        )
        payload = _require_ok(response, f"POST /api/v1/pipelines ({name})")
        return str(payload["id"])

    async def replace_graph(self, pipeline_id: str, node: dict[str, Any]) -> None:
        await self._ensure_fresh_token()
        response = await self._client.put(
            f"/api/v1/pipelines/{pipeline_id}/graph",
            json={"nodes": [node], "edges": []},
        )
        _require_ok(response, f"PUT /api/v1/pipelines/{pipeline_id}/graph")

    async def bind_environment_profile(self, pipeline_id: str, profile_id: str) -> None:
        await self._ensure_fresh_token()
        response = await self._client.patch(
            f"/api/v1/pipelines/{pipeline_id}",
            json={"environment_profile_id": profile_id},
        )
        _require_ok(response, f"PATCH /api/v1/pipelines/{pipeline_id} (bind profile)")

    async def trigger_run(self, pipeline_id: str, *, matrix_token: str) -> str:
        await self._ensure_fresh_token()
        response = await self._client.post(
            "/api/v1/runs",
            json={"pipeline_id": pipeline_id, "input_payload": {"matrix_token": matrix_token}},
        )
        payload = _require_ok(response, f"POST /api/v1/runs ({pipeline_id})")
        return str(payload["run_id"])

    async def node_output(self, run_id: uuid.UUID, node_id: str) -> dict[str, Any]:
        await self._ensure_fresh_token()
        response = await self._client.get(f"/api/v1/runs/{run_id}/nodes/{node_id}/output")
        return _require_ok(response, f"GET /api/v1/runs/{run_id}/nodes/{node_id}/output")


def script_node(node_id: str, *, hold_seconds: int) -> dict[str, Any]:
    command = f'TOKEN=$(sed -n \'s/.*"matrix_token"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p\' /home/user/input.json | head -n 1); printf \'{{"status":"completed","summary":"matrix-proof-%s"}}\' "$TOKEN" > /home/user/output.json; printf \'matrix-hold-%s\\n\' "$TOKEN"; sleep {hold_seconds}'
    return {
        "id": node_id,
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "label": "native-matrix-sandbox",
        "mode": "script",
        "template_id": "opencode",
        "script_command": command,
        "timeout_seconds": 180,
    }


async def live_marker_entries(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    conn: Any | None = None,
) -> dict[uuid.UUID, str]:
    from sqlalchemy import select, text

    from farna.db.crud.run import RUNNER_TOMBSTONE_EXCLUSION_SQL
    from farna.db.models import Run

    stmt = select(Run.id, Run.sandbox_dispatch_state).where(
        Run.id.in_(run_ids),
        Run.status == "running",
        Run.sandbox_dispatch_state.isnot(None),
        text(RUNNER_TOMBSTONE_EXCLUSION_SQL),
    )
    if conn is not None:
        rows = (await conn.execute(stmt)).all()
    else:
        async with engine.connect() as own_conn:
            rows = (await own_conn.execute(stmt)).all()
    entries: dict[uuid.UUID, str] = {}
    for row in rows:
        provider = "unknown"
        try:
            parsed = json.loads(row[1])
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("provider"), str):
            provider = parsed["provider"]
        entries[row[0]] = provider
    return entries


async def run_status_and_errors(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    conn: Any | None = None,
) -> dict[uuid.UUID, tuple[str, str | None]]:
    from sqlalchemy import select

    from farna.db.models import Run

    stmt = select(Run.id, Run.status, Run.error_code).where(Run.id.in_(run_ids))
    if conn is not None:
        rows = (await conn.execute(stmt)).all()
    else:
        async with engine.connect() as own_conn:
            rows = (await own_conn.execute(stmt)).all()
    return {row[0]: (row[1], row[2]) for row in rows}


async def run_claimed_by(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> dict[uuid.UUID, str | None]:
    from sqlalchemy import select

    from farna.db.models import Run

    stmt = select(Run.id, Run.claimed_by).where(Run.id.in_(run_ids))
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt)).all()
    return {row[0]: row[1] for row in rows}


async def wait_until_markers_cleared(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
    poll_seconds: float = 2.0,
) -> float:
    started = time.monotonic()
    deadline = started + deadline_seconds
    while time.monotonic() < deadline:
        remaining = await marker_bearing_run_ids(engine, run_ids)
        if not remaining:
            return time.monotonic() - started
        await asyncio.sleep(poll_seconds)
    remaining = await marker_bearing_run_ids(engine, run_ids)
    raise NativeMatrixError(f"dispatch markers still present after {deadline_seconds:.0f}s: {sorted(str(rid) for rid in remaining)}")


@dataclass(frozen=True)
class MarkerObservation:
    peak: int
    peak_run_ids: frozenset[uuid.UUID]
    peak_providers: dict[uuid.UUID, str]
    samples: int
    statuses: dict[uuid.UUID, str]


async def wait_until_live_markers_reach(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    expected: int,
    deadline_seconds: float,
    poll_seconds: float = 0.5,
) -> dict[uuid.UUID, str]:
    deadline = time.monotonic() + deadline_seconds
    entries: dict[uuid.UUID, str] = {}
    while time.monotonic() < deadline:
        entries = await live_marker_entries(engine, run_ids)
        if len(entries) >= expected:
            return entries
        await asyncio.sleep(poll_seconds)
    raise NativeMatrixError(f"only {len(entries)} of {expected} expected live dispatch marker(s) were present within {deadline_seconds:.0f}s\n" + await run_diagnostics(engine, run_ids))


async def wait_until_runs_parked(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    expected_error_code: str,
    deadline_seconds: float = 120.0,
    poll_seconds: float = 0.5,
) -> dict[uuid.UUID, str]:
    deadline = time.monotonic() + deadline_seconds
    parked: dict[uuid.UUID, str] = {}
    while time.monotonic() < deadline:
        rows = await run_status_and_errors(engine, run_ids)
        parked = {run_id: error_code for run_id, (status, error_code) in rows.items() if status == "pending" and error_code == expected_error_code}
        if len(parked) == len(run_ids):
            return parked
        await asyncio.sleep(poll_seconds)
    raise NativeMatrixError(f"not every run entered the sustained parked state (pending, error_code={expected_error_code!r}) within {deadline_seconds:.0f}s; parked so far: {sorted(str(rid) for rid in parked)}\n" + await run_diagnostics(engine, run_ids))


async def sample_markers_until_terminal(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
    poll_seconds: float = 0.2,
) -> MarkerObservation:
    deadline = time.monotonic() + deadline_seconds
    peak = 0
    peak_ids: frozenset[uuid.UUID] = frozenset()
    peak_providers: dict[uuid.UUID, str] = {}
    samples = 0
    async with engine.connect() as conn:
        while time.monotonic() < deadline:
            async with conn.begin():
                entries = await live_marker_entries(engine, run_ids, conn=conn)
                status_rows = await run_status_and_errors(engine, run_ids, conn=conn)
            samples += 1
            if len(entries) > peak:
                peak = len(entries)
                peak_ids = frozenset(entries)
                peak_providers = dict(entries)
            statuses = {run_id: status for run_id, (status, _error_code) in status_rows.items()}
            if len(statuses) == len(run_ids) and all(status in TERMINAL_STATUSES for status in statuses.values()):
                return MarkerObservation(
                    peak=peak,
                    peak_run_ids=peak_ids,
                    peak_providers=peak_providers,
                    samples=samples,
                    statuses=statuses,
                )
            await asyncio.sleep(poll_seconds)
    raise NativeMatrixError(f"runs did not all finish within {deadline_seconds:.0f}s while sampling live dispatch markers\n" + await run_diagnostics(engine, run_ids))


@dataclass
class MxcExecution:
    container_id: str
    pid: int
    parent_pid: int
    workspace_dir: str
    profile_id: str | None
    executor_path: str
    first_seen: float
    last_seen: float


def _profile_id_from_workspace(workspace_dir: str) -> str | None:
    name = Path(workspace_dir).name
    if not name.startswith(WORKSPACE_DIR_PREFIX):
        return None
    candidate = name[len(WORKSPACE_DIR_PREFIX) :][:36]
    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        return None


class MxcProcessObserver:
    def __init__(self, expected_executor: Path, *, poll_seconds: float = 0.2) -> None:
        self._expected = expected_executor.resolve()
        self._poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.executions: dict[str, MxcExecution] = {}
        self.executor_paths_seen: set[str] = set()
        self.peak_concurrent = 0
        self.peak_container_ids: frozenset[str] = frozenset()
        self.peak_parent_pids: frozenset[int] = frozenset()
        self.per_parent_peak: dict[int, int] = {}
        self.samples = 0

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while self._running:
            self._sample_once()
            await asyncio.sleep(self._poll_seconds)

    def _sample_once(self) -> None:
        self.samples += 1
        now = time.time()
        live_now: dict[str, tuple[int, int, str, str | None, str]] = {}
        proc = Path("/proc")
        if not proc.is_dir():
            return
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                exe = str(Path(f"/proc/{pid}/exe").readlink())
            except OSError:
                continue
            try:
                resolved = Path(exe).resolve()
            except OSError:
                continue
            if resolved != self._expected:
                continue
            self.executor_paths_seen.add(str(resolved))
            try:
                raw_cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            args = [part for part in raw_cmdline.decode("utf-8", errors="replace").split("\0") if part]
            config_path = self._config_argument(args)
            if config_path is None:
                continue
            try:
                request = json.loads(Path(config_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            container_id = request.get("containerId")
            workspace_dir = (request.get("process") or {}).get("cwd")
            if not isinstance(container_id, str) or not isinstance(workspace_dir, str):
                continue
            if container_id.startswith(MXC_PROBE_CONTAINER_PREFIX):
                continue
            if not Path(workspace_dir).name.startswith(WORKSPACE_DIR_PREFIX):
                continue
            parent_pid = self._parent_pid(pid)
            if parent_pid is None:
                continue
            live_now[container_id] = (pid, parent_pid, workspace_dir, _profile_id_from_workspace(workspace_dir), str(resolved))
        for container_id, (pid, parent_pid, workspace_dir, profile_id, executor_path) in live_now.items():
            existing = self.executions.get(container_id)
            if existing is None:
                self.executions[container_id] = MxcExecution(
                    container_id=container_id,
                    pid=pid,
                    parent_pid=parent_pid,
                    workspace_dir=workspace_dir,
                    profile_id=profile_id,
                    executor_path=executor_path,
                    first_seen=now,
                    last_seen=now,
                )
            else:
                existing.last_seen = now
        per_parent_now: dict[int, int] = {}
        for _pid, parent_pid, _workspace_dir, _profile_id, _executor_path in live_now.values():
            per_parent_now[parent_pid] = per_parent_now.get(parent_pid, 0) + 1
        for parent_pid, count in per_parent_now.items():
            if count > self.per_parent_peak.get(parent_pid, 0):
                self.per_parent_peak[parent_pid] = count
        if len(live_now) > self.peak_concurrent:
            self.peak_concurrent = len(live_now)
            self.peak_container_ids = frozenset(live_now)
            self.peak_parent_pids = frozenset(per_parent_now)

    @staticmethod
    def _parent_pid(pid: int) -> int | None:
        try:
            status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for line in status_text.splitlines():
            if line.startswith("PPid:"):
                fields = line.split()
                if len(fields) >= 2 and fields[1].isdigit():
                    return int(fields[1])
        return None

    @staticmethod
    def _config_argument(args: list[str]) -> str | None:
        for index, arg in enumerate(args):
            if arg == "--config" and index + 1 < len(args):
                return args[index + 1]
        return None


@dataclass(frozen=True)
class DockerEventRecord:
    action: str
    container_id: str
    run_id: str | None
    ts: float


class DockerEngineObserver:
    def __init__(self, docker: Any, *, poll_seconds: float = 0.2) -> None:
        self._docker = docker
        self._poll_seconds = poll_seconds
        self._subscriber: Any = None
        self._tasks: list[asyncio.Task[None]] = []
        self._stopped = False
        self.events: list[DockerEventRecord] = []
        self.samples: list[frozenset[str]] = []

    async def start(self) -> None:
        filters = json.dumps({"type": ["container"]})
        self._subscriber = self._docker.events.subscribe(filters=filters)
        deadline = time.monotonic() + 30.0
        while self._docker.events.json_stream is None:
            if time.monotonic() >= deadline:
                raise NativeMatrixError("docker event stream did not open within 30s")
            await asyncio.sleep(0.05)
        self._tasks = [asyncio.create_task(self._consume_events()), asyncio.create_task(self._sample_containers())]

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for task in self._tasks:
            task.cancel()
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        try:
            await self._docker.events.stop()
        except Exception:
            _log.warning("docker event stream stop failed", exc_info=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result

    async def _consume_events(self) -> None:
        if self._subscriber is None:
            return
        while True:
            event = await self._subscriber.get()
            if event is None:
                return
            if event.get("Type") != "container":
                continue
            actor = event.get("Actor") or {}
            attributes = actor.get("Attributes") or {}
            run_id = attributes.get(RUN_LABEL_KEY)
            container_id = str(actor.get("ID") or event.get("id") or "")
            time_nano = event.get("timeNano")
            try:
                if time_nano is not None:
                    ts = int(time_nano) / 1_000_000_000
                elif event.get("time") is not None:
                    ts = float(event["time"])
                else:
                    raise NativeMatrixError(f"docker event carries neither timeNano nor time: {event!r}")
            except NativeMatrixError:
                raise
            except (TypeError, ValueError) as exc:
                raise NativeMatrixError(f"docker event carries an unparseable timestamp: {event!r}") from exc
            self.events.append(
                DockerEventRecord(
                    action=str(event.get("Action") or ""),
                    container_id=container_id,
                    run_id=run_id,
                    ts=ts,
                )
            )

    async def _sample_containers(self) -> None:
        filters = json.dumps({"label": [RUN_LABEL_KEY]})
        while not self._stopped:
            containers = await self._docker.containers.list(filters=filters)
            now = time.time()
            live = frozenset(entry.run_id for container in containers for entry in (_DockerWorkspaceSource._parse_container(container, now),) if entry is not None)
            self.samples.append(live)
            await asyncio.sleep(self._poll_seconds)

    def events_for_run(self, run_id: uuid.UUID) -> list[DockerEventRecord]:
        target = str(run_id)
        return [event for event in self.events if event.run_id == target]

    def container_ids_for_run(self, run_id: uuid.UUID) -> frozenset[str]:
        return frozenset(event.container_id for event in self.events if event.run_id == str(run_id) and event.action == "create" and event.container_id)

    def peak_concurrent_for(self, run_ids: tuple[uuid.UUID, ...]) -> int:
        targets = frozenset(str(run_id) for run_id in run_ids)
        return max((len(sample & targets) for sample in self.samples), default=0)

    def activity_interval(self, run_id: uuid.UUID) -> tuple[float, float] | None:
        events = self.events_for_run(run_id)
        starts = [event.ts for event in events if event.action in ("create", "start")]
        ends = [event.ts for event in events if event.action in ("die", "destroy")]
        if not starts or not ends:
            return None
        return min(starts), max(ends)


async def container_absent(docker: Any, container_id: str, *, deadline_seconds: float = 30.0) -> bool:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        try:
            await docker.containers.get(container_id)
        except DockerError as exc:
            if getattr(exc, "status", None) == 404:
                return True
            raise
        await asyncio.sleep(0.5)
    return False
