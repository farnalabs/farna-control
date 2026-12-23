"""Plumbing for the native-install runner matrix proof (FAR-3494).

This module is NOT a test module (pytest does not collect it). It holds the
pieces ``test_native_runner_matrix.py`` needs to drive a REAL native install
(installed from the signed bundle, booted by the launcher) without reaching
inside the product:

* :class:`NativeMatrixConfig` - the install facts handed over by
  ``scripts/linux/native-runner-matrix.sh`` (API base URL, data dir, install
  root, admin credentials) plus the composed ``DATABASE_ADMIN_URL`` read from
  the install's own ``config.env``;
* :class:`NativeMatrixApi` - the installed app's public REST surface (login,
  org sandbox concurrency, environment profiles, pipelines, graph, manual
  runs, node output, runners status);
* read-back helpers against the installed Postgres (the dispatch-marker
  population using the SHIPPED marker predicates; run/attempt helpers reused
  from the shared two-worker harness);
* :class:`MxcProcessObserver` - real executor process evidence from ``/proc``:
  the bundled ``<install_root>/mxc/lxc-exec`` processes actually running, the
  workspace each was granted, and how many overlapped;
* :class:`DockerEngineObserver` - real engine evidence from the Docker event
  stream and container list: workspace containers created/started/exec'd and
  torn down per run id, and how many overlapped.

Every wait is bounded by an explicit deadline and polls an observable fact.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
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

#: ``runs`` statuses that mean the run will make no further progress.
TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "rejected", "superseded"})


class NativeMatrixError(AssertionError):
    """A bounded wait expired or an observed fact contradicted the contract."""


# ---------------------------------------------------------------------------
# Install facts
# ---------------------------------------------------------------------------


def read_composed_env(data_dir: Path) -> dict[str, str]:
    """Parse the launcher-written ``config.env`` (dotenv) from the data dir.

    Parsed with python-dotenv (the parser the product's dotenv read uses)
    rather than a hand-rolled splitter, with interpolation off so a literal
    value is returned unchanged. Unlike the CLI's private evidence reader this
    raises when the file is unreadable: a missing composed config is a matrix
    precondition failure, not "no key configured".
    """
    path = data_dir / "config.env"
    try:
        with path.open(encoding="utf-8") as stream:
            parsed = dotenv_values(stream=stream, interpolate=False)
    except OSError as exc:
        raise NativeMatrixError(f"cannot read the install's composed config at {path}: {exc}") from exc
    return {key: value for key, value in parsed.items() if value is not None}


def _asyncpg_sqlalchemy_url(url: str) -> str:
    """Normalise the installed DB URL to the asyncpg SQLAlchemy scheme.

    The shared boot normaliser (``farna.db.url_utils.fix_database_url``) owns
    the legacy ``postgres://`` rewrite. The remaining ``postgresql://`` to
    ``postgresql+asyncpg://`` step stays local because no public product helper
    exposes it (``farna.cli.backup._as_asyncpg_url`` is private, Click-coupled
    and rewrites a legacy database name).
    """
    fixed = fix_database_url(url)
    if fixed.startswith("postgresql://"):
        return "postgresql+asyncpg://" + fixed[len("postgresql://") :]
    return fixed


@dataclass(frozen=True)
class NativeMatrixConfig:
    """The installed native app this proof drives."""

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
        """The Linux executor path the bundled layout must resolve from."""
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
    """Read the installed CLI's ``status --json`` product record (bounded 30s).

    This is the launcher's own child/health surface: the ``saq-runs`` component
    reports the runs-worker names, pids, observed count and expected count.
    """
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
    """Parse ``/proc/<pid>/environ`` into a mapping (NUL-separated KEY=VALUE)."""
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
    """Read ``/proc/<pid>/cmdline`` as an argv list."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError as exc:
        raise NativeMatrixError(f"cannot read /proc/{pid}/cmdline for pid {pid}: {exc}") from exc
    return [part for part in raw.decode("utf-8", errors="replace").split("\0") if part]


def child_pids_of(pid: int) -> list[int]:
    """Direct child pids of *pid* from ``/proc/<pid>/task/<pid>/children``."""
    children_path = Path(f"/proc/{pid}/task/{pid}/children")
    try:
        raw = children_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise NativeMatrixError(f"cannot read {children_path} for the child pids of pid {pid}: {exc}") from exc
    return [int(token) for token in raw.split() if token.isdigit()]


# ---------------------------------------------------------------------------
# API client (public REST surface of the installed app)
# ---------------------------------------------------------------------------


def _require_ok(response: httpx.Response, what: str) -> Any:
    if response.status_code >= 400:
        raise NativeMatrixError(f"{what} failed: HTTP {response.status_code}: {response.text[:1500]}")
    return response.json()


class NativeMatrixApi:
    """Minimal client for the installed app's public API."""

    #: Re-authenticate well inside the access token's lifetime. The matrix runs
    #: for many minutes (a capacity park waits the ~300s re-dispatch TTL), so a
    #: single login can expire mid-test and turn a legitimate API call into
    #: HTTP 401 (observed: the token expired at ~900s during the cap=1 test).
    _TOKEN_REFRESH_SECONDS = 300.0

    def __init__(self, config: NativeMatrixConfig) -> None:
        self._config = config
        self._client = httpx.AsyncClient(
            base_url=config.base_url,
            timeout=httpx.Timeout(120.0, connect=15.0),
            trust_env=False,
        )
        #: ``None`` means no login has happened yet, so the first API call
        #: always authenticates regardless of host uptime (``time.monotonic``
        #: starts near 0 on a freshly booted host, which a 0.0 sentinel would
        #: misread as a token issued inside the refresh window).
        self._token_issued_at: float | None = None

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
        """Log in on first use, then refresh before the access token expires mid-run."""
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

    async def create_pipeline(self, name: str) -> str:
        await self._ensure_fresh_token()
        response = await self._client.post("/api/v1/pipelines", json={"name": name, "max_concurrent_runs": 10})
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
    """A sandbox_agent script-mode graph node (its token is read from input.json)."""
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


# ---------------------------------------------------------------------------
# Postgres read-back against the installed database
# ---------------------------------------------------------------------------


async def live_marker_entries(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    conn: Any | None = None,
) -> dict[uuid.UUID, str]:
    """``run_id -> marker provider`` for the gate's LIVE marker population.

    Uses the shipped tombstone-exclusion predicate so the population matches
    ``count_active_runner_dispatches_for_org`` exactly. Pass *conn* to reuse an
    existing connection (the sampler holds one); omit it to open a connection.
    """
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
    """Read each run's ``runs.claimed_by`` product record (worker identity).

    The executor stamps ``hostname:pid`` of the worker process that claimed and
    executed the run (``_WORKER_ID``), so the set of values names the worker
    processes that did the work.
    """
    from sqlalchemy import select

    from farna.db.models import Run

    stmt = select(Run.id, Run.claimed_by).where(Run.id.in_(run_ids))
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt)).all()
    return {row[0]: row[1] for row in rows}


async def seed_stale_terminal_marker(engine: Any, run_id: uuid.UUID, *, provider: str) -> str:
    """Stamp a deliberately stale non-fence marker on a terminal run.

    Built with the shipped marker vocabulary so the sweep's classification is
    exercised against a real candidate row.
    """
    from sqlalchemy import text

    from farna.core.runner_capacity import build_dispatch_marker

    written_at = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 3600))
    marker = build_dispatch_marker("far-3494-stale-proof", provider)
    # build_dispatch_marker stamps written_at=now; rewrite it to an hour ago.
    parsed = json.loads(marker)
    parsed["written_at"] = written_at
    marker = json.dumps(parsed)
    async with engine.connect() as conn, conn.begin():
        result = await conn.execute(
            text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid AND status <> 'running'"),
            {"marker": marker, "rid": str(run_id)},
        )
        affected = result.rowcount
    if affected != 1:
        raise NativeMatrixError(f"could not seed a stale marker on terminal run {run_id}: {affected} rows updated")
    return marker


async def wait_until_markers_cleared(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
    poll_seconds: float = 2.0,
) -> float:
    """Wait for the shipped reconcile sweep to clear every marker; returns seconds."""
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
    """Wait until *expected* runs carry a LIVE dispatch marker at once.

    Reads the shipped live-marker predicate from product records. This waits on
    a SUSTAINED state (the marker stays live for the node's whole hold window),
    not on a single poll sample: it returns as soon as the expected number of
    the named runs hold a marker simultaneously.
    """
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
    """Wait until EVERY run is parked ``pending`` with *expected_error_code*.

    Reads product records (``runs.status`` and ``runs.error_code``) directly. A
    claim-time capacity park leaves the run ``pending`` carrying
    ``org_capacity_limited`` for the re-dispatch TTL (``SAQ_RUN_TTL`` = 300s
    plus the reconcile tick), so this is a SUSTAINED product-record state, not
    a fleeting sample window: the wait cannot miss it by sampling too slowly.
    """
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
    """Sample the gate's LIVE marker population until every run is terminal.

    One database connection is held for the whole wait (one short read
    transaction per sample) instead of opening new connections on each poll.
    Every field on the returned observation is a SAMPLE (peak marker count and
    providers); parked/re-claimed facts are asserted deterministically from
    product records by :func:`wait_until_runs_parked` and the shared
    ``claim_counts`` helper.
    """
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


# ---------------------------------------------------------------------------
# Real MXC executor process evidence (/proc)
# ---------------------------------------------------------------------------


@dataclass
class MxcExecution:
    """One real bundled-executor process observed via /proc."""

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
    """Samples ``/proc`` for executions of the bundled MXC executor.

    Real process evidence, not a mock: a process counts only when its
    ``/proc/<pid>/exe`` resolves to the bundled executor AND the request file it
    was started with names a node workspace (the shared
    :data:`farna.core.runtime_provider.local.WORKSPACE_DIR_PREFIX` layout) -
    the adapter's own discovery probes are excluded. One execution is one
    distinct ``containerId`` from that request.
    """

    def __init__(self, expected_executor: Path, *, poll_seconds: float = 0.2) -> None:
        self._expected = expected_executor.resolve()
        self._poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.executions: dict[str, MxcExecution] = {}
        self.executor_paths_seen: set[str] = set()
        self.peak_concurrent = 0
        self.peak_container_ids: frozenset[str] = frozenset()
        #: Parent process ids of the executions alive at the peak sample.
        self.peak_parent_pids: frozenset[int] = frozenset()
        #: Highest concurrent executor count observed under each parent pid
        #: (the SAQ runs worker that spawned it).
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
                exe = os.readlink(f"/proc/{pid}/exe")  # noqa: PTH115 - reading a /proc symlink, not a user path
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
        """The executor process's parent pid (the SAQ worker that spawned it)."""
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


# ---------------------------------------------------------------------------
# Real Docker engine evidence (event stream + container list)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DockerEventRecord:
    action: str
    container_id: str
    run_id: str | None
    ts: float


class DockerEngineObserver:
    """Records workspace container events and live-container samples by run id."""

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
        with contextlib.suppress(Exception):
            await self._docker.events.stop()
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
        # A failed list is a real engine/transport error: let it propagate out
        # of the sampler task so stop() re-raises it and a liveness assertion
        # can never pass on an empty sample fabricated from an error.
        filters = json.dumps({"label": [RUN_LABEL_KEY]})
        while not self._stopped:
            containers = await self._docker.containers.list(filters=filters)
            now = time.time()
            # Same label/identity parse the product's workspace-orphan reconciler
            # uses (current + legacy run-id keys), so a container the observer
            # counts is one the reconciler would recognise.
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
        """(first create/start ts, last die/destroy ts) for a run, if fully observed.

        Returns ``None`` unless BOTH a start and a die/destroy event were
        observed: an unobserved end is never fabricated from the current clock.
        """
        events = self.events_for_run(run_id)
        starts = [event.ts for event in events if event.action in ("create", "start")]
        ends = [event.ts for event in events if event.action in ("die", "destroy")]
        if not starts or not ends:
            return None
        return min(starts), max(ends)


async def container_absent(docker: Any, container_id: str, *, deadline_seconds: float = 30.0) -> bool:
    """Wait until the container id is gone from the engine (bounded).

    Only a Docker 404 ("no such container") counts as absent; every other
    engine/client failure re-raises so a teardown check can never pass on an
    engine error.
    """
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
