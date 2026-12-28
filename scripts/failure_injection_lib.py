"""Pure logic for the kind failure-injection rehearsal (FAR-3140).

The harness (``deploy/kind/failure_injection_rehearsal.py``) runs the
injections against a throwaway kind cluster and hands the observed facts to
:func:`evaluate_case`. Everything that decides a verdict, parses a request-loop
log, redacts evidence and renders the published matrix/report lives here so it
is unit-tested without a cluster (``backend/tests/unit/scripts/
test_failure_injection_rehearsal.py``).

The contract boundary is a statement of what the product documents, not a
description of today's code: :data:`CONTRACT_BOUNDARY` defines "inside the
contract" and "a defect". A case whose verdict is ``OUTSIDE-CONTRACT`` is an
expected, documented limitation (a finding to publish, not a broken gate); a
case whose verdict is ``DEFECT`` violates an inside-the-contract guarantee.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: The failure cases the rehearsal executes, in order. Required by FAR-3140.
CASE_IDS: tuple[str, ...] = (
    "backend-pod-kill",
    "worker-graceful-stop",
    "worker-hard-kill",
    "node-drain",
    "postgres-restart",
    "redis-restart",
    "migration-db-failure",
)

CASE_TITLES: dict[str, str] = {
    "backend-pod-kill": "Kill a backend pod mid-request (two replicas, PDB in place)",
    "worker-graceful-stop": "Graceful stop of the SAQ runs worker mid-run (SIGTERM handback)",
    "worker-hard-kill": "Hard kill of the SAQ runs worker mid-run (SIGKILL)",
    "node-drain": "Drain a node with the PodDisruptionBudget in place",
    "postgres-restart": "Restart the single Postgres instance (not a failover)",
    "redis-restart": "Restart the single Redis instance (not a failover)",
    "migration-db-failure": "Fail the database during a Helm pre-upgrade migration Job",
}

#: Verdict tokens written into matrix.json / report.txt.
VERDICT_INSIDE = "INSIDE-CONTRACT"
VERDICT_OUTSIDE = "OUTSIDE-CONTRACT"
VERDICT_DEFECT = "DEFECT"

#: Maximum handback time allowed for the graceful worker stop case.
GRACEFUL_HANDBACK_CEILING_SECONDS = 90.0

#: The documented boundaries the verdicts compare against (published in the report).
CONTRACT_BOUNDARY = """\
Inside the documented contract:
- Committed Postgres state (a run row and its terminal status, HITL review
  decisions, durable run_events, audit rows) that committed before a failure is
  never lost or rewritten by the failure.
- A graceful worker stop (SIGTERM on the SAQ runs worker, as the Helm pod
  termination sends) hands in-flight runs back within the 90s shutdown ceiling
  (30s grace + 60s cancellation hard deadline, including the handback write). A run
  that is safe to requeue (idempotent graph and a retry policy that permits it)
  is reset to pending and re-executed, so the interrupted node may run again.
  Committed run state must be completed exactly once. An external write whose
  delivery was ambiguous when the executor was cancelled may re-fire under the
  connector's documented fail_open on_unknown mode (possible duplicate); a
  connector or graph that opted into suppression (idempotency header,
  fail_closed, or a retry policy that forbids re-execution) must not duplicate
  it. A graceful worker replacement keeps the runs queue's SAQ worker heartbeat
  continuous: a replacement saq-runner pod is Ready only once its own heartbeat
  is registered in Redis, the outgoing worker refreshes its heartbeat until it
  exits, and maxSurge 1 / maxUnavailable 0 keeps the old worker until then, so
  /healthz/ready does not return 503 for the saq_workers runs queue during the
  replacement.
- In the deferred topology rehearsal (design evidence only, PKG-10, not a Beta
  or v1 supported topology), a graceful backend pod replacement or node drain
  with two replicas, the chart's PodDisruptionBudget (minAvailable 1),
  maxSurge 1 / maxUnavailable 0 and preStop / termination grace is expected to
  leave at least one backend pod Ready with zero server 5xx, zero readiness 503/timeouts and zero client-visible transport errors. A newly Ready backend pod serves its first request within
  the 5s client timeout: the one-time API contract index (OpenAPI schema +
  closed-query-parameter map) is built before readiness reports Ready, never on
  the event loop during the first request. The exception is a request already
  in flight to a pod that is hard-killed (SIGKILL): that connection may reset,
  the Service must serve subsequent requests from a ready replica, the server
  must not return 5xx, and no committed state may be lost.
- A database failure during a migration leaves the schema at the last committed
  revision K: the migration chain is one transaction (unless an explicitly
  annotated autocommit migration is in the chain). The previous release
  continues operating once the database is available, and fix-forward (a new helm upgrade)
  applies the chain from K. The database roles and migrations remain owned by
  the chart's single migration Job.

Outside the documented contract (expected degradation; the customer must
operate the infrastructure that removes it):
- A single-instance Postgres restart is not a failover. Recovery targets that
  need a standby require customer-operated PostgreSQL replication with standby
  promotion and durable storage — deferred topology design evidence (PKG-10),
  not a Beta or v1 supported topology. The chart ships no Postgres; its
  pre-upgrade snapshot PVC is a cluster-local recovery point, not a database
  failover or off-cluster backup.
- A single-instance Redis restart without persistence loses volatile queue,
  rate-limit and coordination keys. Committed run state remains in Postgres and
  dispatcher reconcile re-dispatches pending rows. Queue durability requires
  customer-operated Redis replication/persistence (Sentinel/Cluster/AOF) —
  deferred topology design evidence (PKG-10), not a Beta or v1 supported
  topology.
- A hard kill (SIGKILL) of a worker bypasses the graceful handback. Its
  documented backstop is the stale-heartbeat recovery path
  (2 x SAQ_JOB_HEARTBEAT = 600s) plus the reconcile window (60s) and the
  re-execution of the run.
- The Helm migration Job takes a pre-upgrade snapshot on the separate
  `migration.snapshot.*` PVC before Alembic when a migration is pending
  (FAR-2675). After data corruption or a destructive migration, the
  controller-managed recovery is to stop writers, restore that snapshot with a
  one-off restore pod, then `helm rollback`; `helm rollback` reverts Kubernetes
  objects only and never data. An out-of-band pg_dump / farna-control backup
  remains required for cluster loss and is recommended before production
  upgrades.

A defect is any observation that breaches the inside-the-contract statements: a
committed run/review/event/audit row lost; a completed external side effect
duplicated; a run stranded with no recovery path or recovered with a
misattributed error code; a server 5xx while a ready replica exists; a node
drain blocked by the PDB while a healthy replica could serve; a partial schema
revision after a failed migration; the application failing to become ready
after its dependency is restored.
"""

#: Infrastructure each case assumes / requires the customer to operate.
REQUIRED_INFRASTRUCTURE: dict[str, str] = {
    "backend-pod-kill": ("Kubernetes 1.27+ control plane; 2+ nodes; >=2 backend replicas spread across nodes (pod anti-affinity/topology spread); the chart PDB (minAvailable 1); a load-balanced Service; shared evidence-key Secret."),
    "worker-graceful-stop": ("Kubernetes; one SAQ runs worker replica with terminationGracePeriodSeconds >= 180 (chart default); durable Postgres holding run state; Redis queue; pod scheduling headroom for the replacement worker; worker shutdown grace >= 90s ceiling."),
    "worker-hard-kill": ("Kubernetes; SAQ runs worker; durable Postgres for run rows; Redis queue; stale-heartbeat recovery window sized at 2 x SAQ_JOB_HEARTBEAT (600s) + 60s reconcile tick. Node must be able to restart the worker pod."),
    "node-drain": ("Kubernetes; 2+ nodes; backend replicas >=2 spread across nodes with the chart PDB (minAvailable 1) and maxSurge 1/maxUnavailable 0; preStop + termination grace; kubelet eviction support. Frontend and worker replicas evictable with their grace periods."),
    "postgres-restart": (
        "External PostgreSQL 16 with durable storage. Recovery through a standby requires customer-operated PostgreSQL replication with promotion (for example managed replication or Patroni) — deferred topology design evidence (PKG-10), not a Beta or v1 supported topology; this rehearsal restarts a single instance and does not perform a failover. The chart snapshot PVC is not a failover or off-cluster backup."
    ),
    "redis-restart": ("External Redis 8. Queue durability and availability across a Redis failure require customer-operated Redis replication/persistence (Sentinel/Cluster with AOF or equivalent) — deferred topology design evidence (PKG-10), not a Beta or v1 supported topology. This rehearsal restarts a single volatile Redis (no persistence) and measures the app."),
    "migration-db-failure": (
        "External PostgreSQL 16 with durable storage (customer-operated replication recommended); chart pre-install/pre-upgrade migration Job as sole migrator and snapshot owner; separate retained snapshot PVC plus an operator-managed out-of-band pg_dump / farna-control backup before helm upgrade for cluster-loss recovery."
    ),
}

#: Request-loop log grammar produced by the in-cluster client pod:
#:   REQ <epoch_seconds> <primary_http_code_or_0> <ready_http_code_or_dash>
#:   SUMMARY <optional json>
_CLIENT_LOG_PREFIX = "REQ "


@dataclass(frozen=True)
class RequestSample:
    """One request-loop observation from the in-cluster client."""

    at: float
    code: int
    ready_code: int | None


@dataclass
class RequestMeasurement:
    """Parsed request-loop log plus derived per-injection timings/counts."""

    samples: list[RequestSample] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.samples)

    def statuses(self, *, after: float | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for sample in self._window(after):
            key = str(sample.code)
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: int(item[0])))

    def ready_statuses(self, *, after: float | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for sample in self._window(after):
            if sample.ready_code is None:
                continue
            key = str(sample.ready_code)
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: int(item[0])))

    def _window(self, after: float | None) -> list[RequestSample]:
        if after is None:
            return list(self.samples)
        return [sample for sample in self.samples if sample.at >= after]

    def summary(self, *, after: float | None = None) -> dict[str, Any]:
        window = self._window(after)
        ok = sum(1 for s in window if 200 <= s.code < 300)
        http_4xx = sum(1 for s in window if 400 <= s.code < 500)
        http_5xx = sum(1 for s in window if 500 <= s.code < 600)
        conn_errors = sum(1 for s in window if s.code == 0)
        ready_ok = sum(1 for s in window if s.ready_code is not None and 200 <= s.ready_code < 300)
        ready_5xx = sum(1 for s in window if s.ready_code is not None and 500 <= s.ready_code < 600)
        ready_connection_errors = sum(1 for s in window if s.ready_code == 0)
        return {
            "total": len(window),
            "ok": ok,
            "http_4xx": http_4xx,
            "http_5xx": http_5xx,
            "connection_errors": conn_errors,
            "statuses": self.statuses(after=after),
            "ready_ok": ready_ok,
            "ready_5xx": ready_5xx,
            "ready_connection_errors": ready_connection_errors,
            "ready_statuses": self.ready_statuses(after=after),
        }

    def first_success_after(self, timestamp: float) -> float | None:
        for sample in self.samples:
            if sample.at >= timestamp and 200 <= sample.code < 300:
                return sample.at
        return None

    def first_ready_after(self, timestamp: float) -> float | None:
        for sample in self.samples:
            if sample.at >= timestamp and sample.ready_code is not None and 200 <= sample.ready_code < 300:
                return sample.at
        return None

    def last_failure_after(self, timestamp: float) -> float | None:
        latest: float | None = None
        for sample in self.samples:
            if sample.at >= timestamp and not (200 <= sample.code < 300):
                latest = sample.at
        return latest

    def last_error_after(self, timestamp: float) -> float | None:
        latest: float | None = None
        for sample in self.samples:
            if sample.at < timestamp:
                continue
            primary_failed = not (200 <= sample.code < 300)
            ready_failed = sample.ready_code is not None and not (200 <= sample.ready_code < 300)
            if primary_failed or ready_failed:
                latest = sample.at
        return latest

    def timings_after(self, timestamp: float) -> dict[str, float | None]:
        first_ok = self.first_success_after(timestamp)
        first_ready = self.first_ready_after(timestamp)
        last_failure = self.last_failure_after(timestamp)
        last_error = self.last_error_after(timestamp)
        recovery_anchor = last_failure if last_failure is not None else timestamp
        recovered = self.first_success_after(recovery_anchor)
        return {
            "first_success_seconds": None if first_ok is None else round(max(0.0, first_ok - timestamp), 3),
            "first_ready_seconds": None if first_ready is None else round(max(0.0, first_ready - timestamp), 3),
            "first_success_after_last_failure_seconds": None if recovered is None else round(max(0.0, recovered - timestamp), 3),
            "last_failure_seconds": None if last_failure is None else round(max(0.0, last_failure - timestamp), 3),
            "last_error_seconds": None if last_error is None else round(max(0.0, last_error - timestamp), 3),
        }


def parse_request_log(text: str) -> RequestMeasurement:
    """Parse the in-cluster request-loop stdout into a request measurement.

    Malformed non-empty ``REQ`` lines raise ``ValueError`` (a silent skip would
    under-count errors and turn a failing service into an apparent pass).
    """
    measurement = RequestMeasurement()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line.startswith(_CLIENT_LOG_PREFIX):
            continue
        parts = line.split()
        if len(parts) != 4:
            raise ValueError(f"request log line {line_number} is malformed: {line!r}")
        try:
            at = float(parts[1])
            code = int(parts[2])
            ready = None if parts[3] == "-" else int(parts[3])
        except ValueError as exc:
            raise ValueError(f"request log line {line_number} is malformed: {line!r}") from exc
        measurement.samples.append(RequestSample(at=at, code=code, ready_code=ready))
    return measurement


def parse_case_selection(raw: str) -> tuple[str, ...]:
    """Resolve a comma-separated ``--cases`` selection into ordered case ids.

    Empty input selects every case. A requested id that is not in CASE_IDS (or a
    selection with no ids at all) raises ValueError so a typo cannot silently run
    nothing.
    """
    if not raw.strip():
        return CASE_IDS
    requested = [part.strip() for part in raw.split(",") if part.strip()]
    if not requested:
        raise ValueError("case selection contains no case id")
    unknown = sorted(set(requested) - set(CASE_IDS))
    if unknown:
        raise ValueError(f"unknown case id(s): {', '.join(unknown)}")
    return tuple(case_id for case_id in CASE_IDS if case_id in requested)


def parse_worker_stats_zrange(key: str, raw_output: str, now_ms: int) -> tuple[str, int]:
    """Parse ``redis-cli --raw zrange <key> 0 -1 withscores`` into (queue, live).

    SAQ's ``RedisQueue.write_worker_info`` scores each ``saq:{queue}:stats``
    zset member with the entry's expiry instant in MILLISECONDS, so a member is
    live iff its score is at or after ``now_ms``.
    """
    parts = key.split(":")
    if len(parts) < 3 or parts[0] != "saq" or parts[-1] != "stats":
        raise ValueError(f"unexpected SAQ stats key: {key!r}")
    queue = ":".join(parts[1:-1])
    tokens = raw_output.split()
    if len(tokens) % 2 != 0:
        raise ValueError("zrange --withscores output must alternate member and score")
    live = 0
    for index in range(1, len(tokens), 2):
        try:
            score = float(tokens[index])
        except ValueError as exc:
            raise ValueError(f"non-numeric zset score {tokens[index]!r}") from exc
        if score >= now_ms:
            live += 1
    return queue, live


def _seconds_after(at: float, injection_epoch: float) -> float:
    return round(max(0.0, at - injection_epoch), 3)


def _timeline_endpoint_window(after: list[dict[str, Any]], injection_epoch: float) -> tuple[int | None, int | None, float | None, float | None]:
    endpoint_counts = [len(ready) for sample in after if isinstance((ready := sample.get("ready_endpoints")), list)]
    zero_endpoint_times = [_seconds_after(float(sample["at"]), injection_epoch) for sample in after if isinstance(sample.get("ready_endpoints"), list) and not sample["ready_endpoints"]]
    return (
        min(endpoint_counts) if endpoint_counts else None,
        max(endpoint_counts) if endpoint_counts else None,
        zero_endpoint_times[0] if zero_endpoint_times else None,
        zero_endpoint_times[-1] if zero_endpoint_times else None,
    )


def _timeline_redis_window(after: list[dict[str, Any]], injection_epoch: float) -> tuple[float | None, float | None]:
    first_up: float | None = None
    last_down: float | None = None
    for sample in after:
        at = float(sample["at"])
        redis_up = sample.get("redis_up")
        if not isinstance(redis_up, bool):
            continue
        if redis_up:
            if first_up is None:
                first_up = _seconds_after(at, injection_epoch)
        else:
            last_down = _seconds_after(at, injection_epoch)
    return first_up, last_down


def _record_replica_checks(
    check_events: dict[str, dict[str, dict[str, float | int]]],
    replica: dict[str, Any],
    relative: float,
) -> None:
    for check_field in ("unavailable", "degraded"):
        for name in replica.get(check_field) or []:
            entry = check_events[check_field].setdefault(
                name,
                {"first_seconds": relative, "last_seconds": relative, "samples": 0},
            )
            entry["first_seconds"] = min(float(entry["first_seconds"]), relative)
            entry["last_seconds"] = max(float(entry["last_seconds"]), relative)
            entry["samples"] = int(entry["samples"]) + 1


def _timeline_replica_samples(after: list[dict[str, Any]], injection_epoch: float) -> tuple[dict[str, dict[str, dict[str, float | int]]], int, int]:
    check_events: dict[str, dict[str, dict[str, float | int]]] = {"unavailable": {}, "degraded": {}}
    readiness_200 = 0
    readiness_503 = 0
    for sample in after:
        readiness_at = sample.get("readiness_at", sample["at"])
        at = float(readiness_at) if isinstance(readiness_at, (int, float)) else float(sample["at"])
        relative = _seconds_after(at, injection_epoch)
        replicas = sample.get("replicas")
        if not isinstance(replicas, dict):
            continue
        for replica in replicas.values():
            if not isinstance(replica, dict):
                continue
            http = replica.get("http")
            if http == 200:
                readiness_200 += 1
            elif http == 503:
                readiness_503 += 1
            _record_replica_checks(check_events, replica, relative)
    return check_events, readiness_200, readiness_503


def _timeline_worker_window(after: list[dict[str, Any]], injection_epoch: float) -> tuple[float | None, float | None]:
    workers_lost: float | None = None
    workers_restored: float | None = None
    for sample in after:
        workers = sample.get("workers_by_queue")
        if not isinstance(workers, dict):
            continue
        at = float(sample["at"])
        live_total = sum(int(count) for count in workers.values())
        if live_total == 0:
            if workers_lost is None:
                workers_lost = _seconds_after(at, injection_epoch)
        elif workers_lost is not None and workers_restored is None:
            workers_restored = _seconds_after(at, injection_epoch)
    return workers_lost, workers_restored


def summarise_redis_timeline(samples: list[dict[str, Any]], injection_epoch: float) -> dict[str, Any]:
    """Summarise Redis-restart timeline samples relative to the injection instant.

    Each sample is ``{at, readiness_at?, redis_up, ready_endpoints,
    workers_by_queue, replicas}`` where ``replicas`` maps pod name to
    ``{http, overall, degraded, unavailable, checks}``. Replica events use
    ``readiness_at`` (the replica probes run after the infra reads) and fall
    back to ``at``. Events are reported relative to ``injection_epoch`` so the
    timeline lines up with the request-loop samples.

    A sample carrying an ``error`` or a missing/null field was not measured
    (the probe failed) and is skipped for that measurement instead of being
    folded in as a zero/False reading; ``skipped_samples`` counts error samples.
    """
    valid = [sample for sample in samples if "error" not in sample and isinstance(sample.get("at"), (int, float))]
    skipped_samples = len(samples) - len(valid)
    after = [sample for sample in valid if float(sample["at"]) >= injection_epoch]
    first_up, last_down = _timeline_redis_window(after, injection_epoch)
    min_endpoints, max_endpoints, zero_first, zero_last = _timeline_endpoint_window(after, injection_epoch)
    check_events, readiness_200, readiness_503 = _timeline_replica_samples(after, injection_epoch)
    workers_lost, workers_restored = _timeline_worker_window(after, injection_epoch)

    return {
        "sample_count": len(samples),
        "skipped_samples": skipped_samples,
        "first_redis_up_seconds": first_up,
        "redis_down_last_seconds": last_down,
        "min_ready_endpoints": min_endpoints,
        "max_ready_endpoints": max_endpoints,
        "endpoints_zero_first_seconds": zero_first,
        "endpoints_zero_last_seconds": zero_last,
        "readiness_200_samples": readiness_200,
        "readiness_503_samples": readiness_503,
        "unavailable_checks": check_events["unavailable"],
        "degraded_checks": check_events["degraded"],
        "workers_lost_first_seconds": workers_lost,
        "workers_restored_seconds": workers_restored,
    }


def count_stub_events(text: str, marker: str, case: str) -> int:
    """Count slow-stub log events for one case and lifecycle marker."""
    needle = f"{marker} /slow/{case}"
    return sum(1 for line in text.splitlines() if line.startswith(needle))


@dataclass(frozen=True)
class _StubEvent:
    marker: str
    timestamp: float


_STUB_MARKERS = ("START", "DONE", "ABORT")


@dataclass(frozen=True)
class StubExecutionCounts:
    """Node executions and external-write events observed at the slow stub."""

    started: int
    done: int
    aborted: int
    completed: int
    interrupted: int


def _stub_events_after_baseline(
    text: str,
    case: str,
    *,
    baseline_start: int,
    baseline_done: int,
    baseline_abort: int,
) -> list[_StubEvent]:
    baselines = {"START": baseline_start, "DONE": baseline_done, "ABORT": baseline_abort}
    seen = {"START": 0, "DONE": 0, "ABORT": 0}
    path = f"/slow/{case}"
    events: list[_StubEvent] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] not in _STUB_MARKERS or parts[1] != path:
            continue
        marker = parts[0]
        try:
            timestamp = float(parts[2])
        except ValueError:
            continue
        seen[marker] += 1
        if seen[marker] <= baselines[marker]:
            continue
        events.append(_StubEvent(marker=marker, timestamp=timestamp))
    return events


def derive_stub_executions(
    text: str,
    case: str,
    *,
    baseline_start: int,
    baseline_done: int,
    baseline_abort: int,
    injection_epoch: float,
) -> StubExecutionCounts:
    """Derive per-injection node execution counts from baseline-subtracted stub events.

    The slow stub is shared across the whole rehearsal, so counts taken before
    the injection are subtracted to isolate this case's START/DONE/ABORT events.
    A ``DONE`` is a completed node execution only when its request started
    *after* the injection: a request that started before the injection and whose
    server-side write finished afterwards belongs to the interrupted execution
    (the documented ``fail_open`` ambiguous-write exposure), not a second
    completion.
    """
    started = count_stub_events(text, "START", case) - baseline_start
    done = count_stub_events(text, "DONE", case) - baseline_done
    aborted = count_stub_events(text, "ABORT", case) - baseline_abort
    if started < 0 or done < 0 or aborted < 0:
        raise ValueError(f"slow-stub event counts regressed against baseline: started={started}, completed={done}, aborted={aborted}")
    events = _stub_events_after_baseline(
        text,
        case,
        baseline_start=baseline_start,
        baseline_done=baseline_done,
        baseline_abort=baseline_abort,
    )
    order = {"START": 0, "DONE": 1, "ABORT": 1}
    pending_starts: list[_StubEvent] = []
    completed = 0
    interrupted = 0
    for event in sorted(events, key=lambda item: (item.timestamp, order[item.marker])):
        if event.marker == "START":
            pending_starts.append(event)
            continue
        if not pending_starts:
            continue
        start = pending_starts.pop(0)
        if start.timestamp <= injection_epoch < event.timestamp:
            interrupted += 1
        elif event.marker == "DONE" and start.timestamp > injection_epoch:
            completed += 1
    interrupted += sum(1 for start in pending_starts if start.timestamp <= injection_epoch)
    return StubExecutionCounts(
        started=started,
        done=done,
        aborted=aborted,
        completed=completed,
        interrupted=interrupted,
    )


def observed_rpo(intact: bool, noun: str, detail: str = "") -> str:
    """Build the RPO text from the observed seeded-state fact.

    A static "0 ... lost" claim is truthful only when the seeded state was
    verified intact; otherwise the RPO says the committed state is not intact.
    """
    clause = f"0 {noun} lost" if intact else f"seeded committed state NOT intact ({noun} may be lost)"
    return f"{clause}; {detail}" if detail else clause


def redact(text: str, secrets: set[str] | frozenset[str]) -> str:
    """Replace every known secret value with ``[REDACTED]`` (longest first)."""
    redacted = text
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class Evidence:
    """Write a redacted command transcript into the evidence directory."""

    def __init__(self, directory: Any, *, secrets: set[str] | None = None) -> None:
        from pathlib import Path

        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.secrets: set[str] = set(secrets or ())
        self._counter = 0
        self._transcript = self.directory / "commands.jsonl"
        self._transcript.write_text("", encoding="utf-8")

    def add_secret(self, value: str | None) -> None:
        if value:
            self.secrets.add(value)
            self._scrub()

    def _scrub(self) -> None:
        for path in self.directory.glob("*.stdout"):
            path.write_text(redact(path.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")
        for path in self.directory.glob("*.stderr"):
            path.write_text(redact(path.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")
        if self._transcript.exists():
            self._transcript.write_text(redact(self._transcript.read_text(encoding="utf-8"), self.secrets), encoding="utf-8")

    def record(self, name: str, argv: list[str], returncode: int, stdout: str, stderr: str, *, outcome: str) -> str:
        self._counter += 1
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in name)[:60]
        stem = f"{self._counter:04d}-{safe}"
        (self.directory / f"{stem}.stdout").write_text(redact(stdout, self.secrets), encoding="utf-8")
        (self.directory / f"{stem}.stderr").write_text(redact(stderr, self.secrets), encoding="utf-8")
        entry = {
            "name": name,
            "argv": [redact(part, self.secrets) for part in argv],
            "returncode": returncode,
            "outcome": outcome,
            "stdout_file": f"{stem}.stdout",
            "stderr_file": f"{stem}.stderr",
        }
        with self._transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return stem

    def write_json(self, name: str, payload: Any) -> None:
        rendered = redact(json.dumps(payload, indent=2, sort_keys=True, default=str), self.secrets)
        (self.directory / name).write_text(rendered + "\n", encoding="utf-8")

    def write_text(self, name: str, content: str) -> None:
        (self.directory / name).write_text(redact(content, self.secrets), encoding="utf-8")


@dataclass
class CaseVerdict:
    verdict: str
    inside_contract: bool
    defects: list[str] = field(default_factory=list)
    reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def is_finding(self) -> bool:
        return self.verdict != VERDICT_INSIDE


def _require(mapping: dict[str, Any], key: str) -> Any:
    if key not in mapping:
        raise ValueError(f"missing required observation {key!r}")
    return mapping[key]


def _common_defects(facts: dict[str, Any]) -> list[str]:
    work = _require(facts, "work")
    defects: list[str] = []
    lost = int(_require(work, "lost_committed"))
    if lost > 0:
        defects.append(f"{lost} committed work item(s) lost")
    duplicated = int(_require(work, "duplicated_completed"))
    if duplicated > 0:
        defects.append(f"{duplicated} completed side effect(s)/run(s) duplicated")
    stranded = int(_require(work, "stranded"))
    if stranded > 0:
        defects.append(f"{stranded} run(s) stranded with no recovery path")
    return defects


def _boolean_defect(facts: dict[str, Any], key: str, message: str) -> list[str]:
    return [] if _require(facts, key) is True else [message]


def _backend_pod_kill_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    defects: list[str] = []
    defects += _boolean_defect(facts, "recovered_within_window", "backend replicas did not recover within the observation window")
    defects += _boolean_defect(facts, "pdb_present", "the backend PodDisruptionBudget was not rendered at two replicas")
    defects += _boolean_defect(facts, "pdb_permits_disruption", "the backend PDB did not permit a disruption (disruptionsAllowed < 1)")
    defects += _boolean_defect(facts, "seeded_state_intact", "seeded committed state did not survive the pod kill")
    requests = _require(facts, "requests")
    if int(_require(requests, "http_5xx")) > 0:
        defects.append(f"service returned {requests['http_5xx']} HTTP 5xx response(s) after the pod kill")
    notes = ["connection resets on the killed pod's in-flight request are data-plane symptoms, not lost committed work"]
    return True, defects, notes


def _worker_graceful_stop_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    defects: list[str] = []
    defects += _boolean_defect(facts, "handback_observed", "the draining worker did not hand the in-flight run back")
    defects += _boolean_defect(facts, "recovered_within_window", "the run did not complete within the observation window after the graceful stop")
    defects += _boolean_defect(facts, "seeded_state_intact", "seeded committed state did not survive the graceful worker stop")
    requests = _require(facts, "requests")
    if int(_require(requests, "ready_5xx")) > 0:
        defects.append(f"backend readiness returned {requests['ready_5xx']} HTTP 5xx response(s) during the graceful worker replacement")
    if int(_require(requests, "ready_connection_errors")) > 0:
        defects.append(f"backend readiness probe saw {requests['ready_connection_errors']} transport error(s) during the graceful worker replacement")
    handback_seconds = _require(facts, "handback_seconds")
    if handback_seconds is None or float(handback_seconds) > GRACEFUL_HANDBACK_CEILING_SECONDS:
        defects.append(f"handback took {handback_seconds!r}s, beyond the {GRACEFUL_HANDBACK_CEILING_SECONDS:.0f}s graceful stop window")
    if str(_require(facts, "run_final_status")) != "complete":
        defects.append(f"run ended {facts['run_final_status']!r}, not complete, after the safe requeue")
    if int(_require(facts, "interrupted_executions")) < 1:
        raise ValueError("graceful worker stop observed no in-flight node execution")
    if int(_require(facts, "completed_executions")) != 1:
        defects.append(f"the interrupted node completed {facts['completed_executions']} time(s), expected exactly 1")
    return True, defects, []


def _worker_hard_kill_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    notes = ["SIGKILL bypasses the graceful handback contract; the documented backstop is the stale-heartbeat sweep"]
    defects: list[str] = []
    defects += _boolean_defect(facts, "recovered_within_window", "the run did not recover within the documented stale-heartbeat backstop window")
    defects += _boolean_defect(facts, "seeded_state_intact", "seeded committed state did not survive the hard kill")
    recovery_seconds = _require(facts, "recovery_seconds")
    recovery_bound = float(_require(facts, "recovery_bound_seconds"))
    if recovery_seconds is None or float(recovery_seconds) > recovery_bound:
        defects.append(f"run recovery took {recovery_seconds!r}s, beyond the {recovery_bound:.0f}s documented stale-heartbeat backstop")
    final_status = str(_require(facts, "run_final_status"))
    if final_status == "failed":
        error_code = str(_require(facts, "run_error_code") or "")
        allowed = {
            "harness.worker_lost",
            "worker_lost",
            "executor_stalled",
            "harness.stale_heartbeat",
            "node_deadline_exceeded",
            "harness.node_deadline_exceeded",
            "heartbeat_stale",
            "harness.heartbeat_stale",
            "no_progress",
            "run.no_progress",
        }
        if error_code not in allowed:
            defects.append(f"run was terminal-failed with misattributed error code {error_code!r}")
    elif final_status != "complete":
        defects.append(f"run ended {final_status!r}, not complete or a truthful worker-lost terminal state")
    if int(_require(facts, "completed_executions")) > 1:
        defects.append(f"the node completed {facts['completed_executions']} times after the hard kill (duplicate completed work)")
    return False, defects, notes


def _node_drain_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    defects: list[str] = []
    defects += _boolean_defect(facts, "drain_completed", "the node drain did not complete within the bound (PDB or grace blocked it)")
    defects += _boolean_defect(facts, "pdb_present", "the backend PDB was not rendered at two replicas")
    defects += _boolean_defect(facts, "pdb_permits_disruption", "the backend PDB did not permit the drain disruption")
    defects += _boolean_defect(facts, "workloads_recovered", "workloads did not return to a steady ready state after the drain")
    defects += _boolean_defect(facts, "node_uncordoned", "the drained node was not uncordoned")
    defects += _boolean_defect(facts, "seeded_state_intact", "seeded committed state did not survive the node drain")
    requests = _require(facts, "requests")
    if int(_require(requests, "http_5xx")) > 0:
        defects.append(f"service returned {requests['http_5xx']} HTTP 5xx response(s) during the graceful node drain")
    if int(_require(requests, "connection_errors")) > 0:
        defects.append(f"service request loop saw {requests['connection_errors']} connection error(s) during the graceful node drain")
    if int(_require(requests, "ready_5xx")) > 0:
        defects.append(f"backend readiness returned {requests['ready_5xx']} HTTP 5xx response(s) during the graceful node drain")
    if int(_require(requests, "ready_connection_errors")) > 0:
        defects.append(f"backend readiness probe saw {requests['ready_connection_errors']} transport error(s) during the graceful node drain")
    return True, defects, []


def _postgres_restart_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    notes = ["single-instance Postgres restart is NOT a failover; recovery targets that need a standby require customer-operated PostgreSQL replication — deferred topology design evidence (PKG-10), not a Beta or v1 supported topology"]
    defects: list[str] = []
    defects += _boolean_defect(facts, "recovered_within_window", "the application did not recover after the Postgres restart")
    defects += _boolean_defect(facts, "seeded_state_intact", "committed state did not survive the Postgres restart")
    if bool(_require(facts, "failover_exercised")):
        raise ValueError("postgres-restart must not claim a failover was exercised on a single instance")
    return False, defects, notes


def _redis_restart_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    notes = ["single-instance volatile Redis restart is NOT a failover; committed run state is Postgres-owned and survives"]
    defects: list[str] = []
    defects += _boolean_defect(facts, "recovered_within_window", "the application did not recover after the Redis restart")
    defects += _boolean_defect(facts, "seeded_state_intact", "committed state did not survive the Redis restart")
    defects += _boolean_defect(facts, "post_recovery_run_completed_once", "a run triggered after Redis recovery did not complete exactly once")
    if bool(_require(facts, "failover_exercised")):
        raise ValueError("redis-restart must not claim a failover was exercised on a single instance")
    return False, defects, notes


def _migration_db_failure_findings(facts: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    notes = ["Helm's migration Job owns the pre-upgrade snapshot on the separate PVC; recovery is stop writers, restore with a one-off pod, then helm rollback; keep an out-of-band dump for cluster loss"]
    defects: list[str] = []
    defects += _boolean_defect(facts, "migration_job_failed", "the migration Job never failed, so the database outage was not demonstrated")
    defects += _boolean_defect(facts, "postgres_kill_issued", "no Postgres kill was issued, so the database outage was not injected")
    defects += _boolean_defect(facts, "schema_revision_stable_at_k", "the database schema did not remain at revision K during the failed migration")
    defects += _boolean_defect(facts, "partial_objects_absent", "partial migration objects were visible after the database failure")
    defects += _boolean_defect(facts, "old_release_serving_during_failure", "the previous release did not serve once the database was restored before fix-forward")
    defects += _boolean_defect(facts, "fix_forward_succeeded", "a second helm upgrade did not apply the migration chain from K")
    defects += _boolean_defect(facts, "seeded_state_intact", "seeded committed state did not survive the failed migration and fix-forward")
    defects += _boolean_defect(facts, "chart_snapshot_present", "the chart's migration Job did not mount the pre-upgrade snapshot volume (FAR-2675)")
    return True, defects, notes


def evaluate_case(case_id: str, facts: dict[str, Any]) -> CaseVerdict:
    """Evaluate one case's observed facts against the documented boundary.

    Every expected observation is required: a missing fact raises
    ``ValueError`` instead of defaulting to a pass.
    """
    if case_id not in CASE_IDS:
        raise ValueError(f"unknown case id: {case_id!r}")
    defects = _common_defects(facts)
    notes: list[str] = []
    inside = True

    if case_id == "backend-pod-kill":
        inside, case_defects, case_notes = _backend_pod_kill_findings(facts)
    elif case_id == "worker-graceful-stop":
        inside, case_defects, case_notes = _worker_graceful_stop_findings(facts)
    elif case_id == "worker-hard-kill":
        inside, case_defects, case_notes = _worker_hard_kill_findings(facts)
    elif case_id == "node-drain":
        inside, case_defects, case_notes = _node_drain_findings(facts)
    elif case_id == "postgres-restart":
        inside, case_defects, case_notes = _postgres_restart_findings(facts)
    elif case_id == "redis-restart":
        inside, case_defects, case_notes = _redis_restart_findings(facts)
    else:
        inside, case_defects, case_notes = _migration_db_failure_findings(facts)
    defects += case_defects
    notes += case_notes

    if defects:
        verdict = VERDICT_DEFECT
        reason = "; ".join(defects)
    elif not inside:
        verdict = VERDICT_OUTSIDE
        reason = "failure mode is outside the documented guarantee; observed behaviour matches the documented degraded/recovery path"
    else:
        verdict = VERDICT_INSIDE
        reason = "observed behaviour matches the documented contract"
    return CaseVerdict(verdict=verdict, inside_contract=inside, defects=defects, reason=reason, notes=notes)


@dataclass
class CaseResult:
    """One published row of the rehearsal matrix + its evidence details."""

    case_id: str
    title: str
    injection: str
    facts: dict[str, Any]
    verdict: CaseVerdict
    elapsed_seconds: float = 0.0
    rto_seconds: float | None = None
    rpo: str = ""
    required_infrastructure: str = ""
    errors: dict[str, Any] = field(default_factory=dict)
    work: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "injection": self.injection,
            "verdict": self.verdict.verdict,
            "inside_contract": self.verdict.inside_contract,
            "is_finding": self.verdict.is_finding,
            "reason": self.verdict.reason,
            "defects": list(self.verdict.defects),
            "notes": list(self.verdict.notes),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "rto_seconds": self.rto_seconds,
            "rpo": self.rpo,
            "required_infrastructure": self.required_infrastructure,
            "errors": self.errors,
            "work": self.work,
            "timings": self.timings,
            "extra": self.extra,
            "facts": self.facts,
        }


def _format_seconds(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.1f}s"


def render_matrix_table(cases: list[CaseResult]) -> str:
    """Render the published pass/finding matrix as a Markdown table."""
    header = "| Case | Verdict | First success | Steady/Recovery | HTTP 5xx | Conn errors | Lost | Duplicated | RTO | RPO |"
    separator = "|---|---|---|---|---|---|---|---|---|---|"
    lines = [header, separator]
    for case in cases:
        errors = case.errors
        work = case.work
        first = case.timings.get("first_success_seconds")
        steady = case.timings.get("steady_healthy_seconds", case.timings.get("recovery_seconds"))
        lost = work.get("lost_committed", "n/a")
        duplicated = work.get("duplicated_completed", "n/a")
        lines.append(
            "| {case} | {verdict} | {first} | {steady} | {fives} | {conn} | {lost} | {dup} | {rto} | {rpo} |".format(
                case=case.case_id,
                verdict=case.verdict.verdict,
                first=_format_seconds(first),
                steady=_format_seconds(steady),
                fives=errors.get("http_5xx", "n/a"),
                conn=errors.get("connection_errors", "n/a"),
                lost=lost,
                dup=duplicated,
                rto=_format_seconds(case.rto_seconds),
                rpo=case.rpo or "n/a",
            )
        )
    return "\n".join(lines)


def _matrix_case_result(case: dict[str, Any]) -> CaseResult:
    return CaseResult(
        case_id=case["case_id"],
        title=case["title"],
        injection=case["injection"],
        facts={},
        verdict=CaseVerdict(
            verdict=case["verdict"],
            inside_contract=bool(case.get("inside_contract")),
            defects=list(case.get("defects") or []),
        ),
        rto_seconds=case.get("rto_seconds"),
        rpo=str(case.get("rpo") or ""),
        errors=dict(case.get("errors") or {}),
        work=dict(case.get("work") or {}),
        timings=dict(case.get("timings") or {}),
    )


def _case_detail_lines(case: dict[str, Any]) -> list[str]:
    lines = [
        "-" * 64,
        f"CASE {case['case_id']}: {case['title']}",
        f"verdict: {case['verdict']} (inside_contract={case.get('inside_contract')}, finding={case.get('is_finding')})",
        f"reason: {case.get('reason')}",
    ]
    lines.extend(f"note: {note}" for note in case.get("notes") or [])
    lines.extend(
        [
            f"injection: {case.get('injection')}",
            f"required_infrastructure: {case.get('required_infrastructure')}",
            f"rto_seconds: {case.get('rto_seconds')}",
            f"rpo: {case.get('rpo')}",
            f"elapsed_seconds: {case.get('elapsed_seconds')}",
            "errors: " + json.dumps(case.get("errors") or {}, sort_keys=True),
            "work: " + json.dumps(case.get("work") or {}, sort_keys=True),
            "timings: " + json.dumps(case.get("timings") or {}, sort_keys=True),
        ]
    )
    if case.get("extra"):
        lines.append("detail: " + json.dumps(case["extra"], sort_keys=True))
    if case.get("defects"):
        lines.append("defects: " + "; ".join(str(defect) for defect in case["defects"]))
    lines.append("")
    return lines


def render_report(matrix: dict[str, Any]) -> str:
    """Render the human-readable report.txt from the matrix payload."""
    cases = list(matrix.get("cases") or [])
    findings = [case["case_id"] for case in cases if case.get("is_finding")]
    lines: list[str] = [
        "Failure-injection rehearsal (kind / Helm reference topology)",
        "=" * 64,
        f"generated_at: {matrix.get('generated_at')}",
        f"host: {matrix.get('host')}",
        f"cluster: {matrix.get('cluster')} (teardown: {matrix.get('teardown')})",
        f"chart: {matrix.get('chart')}",
        f"release tag/images: {matrix.get('images')}",
        f"namespace: {matrix.get('namespace')}",
        f"completed: {matrix.get('completed')} (exit: {matrix.get('exit_code')})",
        f"total_elapsed_seconds: {matrix.get('total_elapsed_seconds')}",
        f"findings (outside contract or defect): {', '.join(findings) if findings else 'none'}",
        "",
        "Contract boundary",
        "-----------------",
        str(matrix.get("contract_boundary", CONTRACT_BOUNDARY)).rstrip(),
        "",
        render_matrix_table([_matrix_case_result(case) for case in cases]),
        "",
    ]
    for case in cases:
        lines.extend(_case_detail_lines(case))
    lines.append(f"elapsed phases: {json.dumps(matrix.get('phases') or [], sort_keys=True)}")
    if matrix.get("step_error"):
        lines.append(f"step_error: {matrix['step_error']}")
    return "\n".join(lines) + "\n"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()
