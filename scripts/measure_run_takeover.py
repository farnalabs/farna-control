#!/usr/bin/env python3
"""Measure run-takeover latency on the coexistence stack (FAR-3149).

The coexistence rehearsal (``verify_compose_coexistence.py``) proves the
previous and next release can serve one database and one Redis queue; its
``B-queue-shared`` assertion reported a takeover that took ~3.5s on one run and
~156s on another. This script turns that single observation into a repeatable
DISTRIBUTION, names where the time goes from the run records themselves, and
makes before/after comparable on ONE pinned image by bind-mounting the source
tree instead of rebuilding the image per variant.

It reuses the rehearsal's stack plumbing (compose project, ports, generated
secrets, evidence transcript, teardown) — it is a measurement mode, not a
second stack.

Scenarios
---------
queue
    The observed scenario: the previous release's runs worker is frozen
    (``SIGSTOP``) and a run is enqueued through the previous release's REST
    API. The only worker able to drain it is the next release's, off the shared
    Redis queue. This is the fast path when it works.

pending
    The deploy-takeover shape: a run is left ``pending`` with NO SAQ job, the
    row ``worker_handoff`` writes when a draining worker hands a run back (and
    the shape every capacity-deferred admission has). With the organisation's
    run-concurrency limit reached, ``dispatch_run`` defers a new run without
    enqueueing it; completing the slot-holding run frees capacity, and the
    deferred run can then only be recovered by ``dispatcher_reconcile``. The
    measured trigger is the deploy drain RELEASE (``POST
    /api/v1/deployment/drain?active=false``) — the moment a rollout declares
    itself done, which is where the fix nudges the reconcile.

Phases (from the run records, not a client clock)
-------------------------------------------------
``created_at`` -> first ``claimed`` entry in ``dispatch_phase_history`` ->
first ``first_node_dispatched`` entry -> observed ``awaiting_human``. The third
leg (node execution + the HITL gate write) is the residual between the measured
wall clock and the two DB-timestamped legs.

Usage
-----
Before/after on one image (the recommended form — only the mounted source
differs, so the image and its dependency set are constant):

    python3 scripts/measure_run_takeover.py \
      --from-src /tmp/takeover-src-before --to-src /tmp/takeover-src-after \
      --from-label origin/main --to-label fix/FAR-3149 \
      --evidence-dir /tmp/takeover-before-after

The harness generates its own secrets under a temp directory and tears the
Compose project down in a ``finally`` block, exactly like the rehearsal.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify_compose_coexistence import (  # sibling script, imported after sys.path setup
    Evidence,
    Rehearsal,
    RehearsalError,
    _free_loopback_port,
    _project_name_for,
    _safe_project_name,
    _teardown,
    _validate_image_ref,
    _write_env_file,
)

POSTGRES_SERVICE = "postgres"
POSTGRES_DB = "farna_control"
POSTGRES_USER = "farna_control"

#: Pinned image both app copies run. The source tree is mounted over
#: ``/app/src`` (the image's editable install), so the image's dependency set is
#: constant across before/after — only the code differs.
_DEFAULT_IMAGE = "ghcr.io/farnalabs/farna-control:v0.4.9-rc3"

_OUTPUT_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": []}
_MANUAL_OUTPUT = {"ok": True}

#: Bound a single run's wait. A pending run that is never recovered by the
#: cadence under test would otherwise hang the measurement.
_RUN_WAIT_SECONDS = 400


class MeasurementError(RuntimeError):
    """A mandatory setup step failed (as opposed to a sample that was slow)."""


def _percentile(values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile (no interpolation) — honest for small samples."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _distribution(values: list[float]) -> dict[str, float | int | None]:
    clean = [v for v in values if v is not None]
    if not clean:
        return {"count": 0, "min": None, "median": None, "p90": None, "max": None}
    return {
        "count": len(clean),
        "min": round(min(clean), 3),
        "median": round(statistics.median(clean), 3),
        "p90": round(_percentile(clean, 0.9) or 0.0, 3),
        "max": round(max(clean), 3),
    }


def _write_compose_override(
    path: Path,
    *,
    from_src: Path | None,
    to_src: Path | None,
    drain_token: str,
) -> Path:
    """Measurement-only compose override.

    * ``volumes``: bind-mount each variant's source tree at ``/app/src`` (the
      image's editable install), read-only — the measurement must never write
      into a source tree and the application only reads its package directory.
      This is what makes before/after comparable on ONE pinned image (the image
      and its dependency set stay constant; only the code differs).
    * ``FARNA_CONTROL_DEPLOY_DRAIN_TOKEN`` on ``to-app``: the coexistence compose
      file deliberately carries no drain token, and the measured trigger is the
      deploy drain release. Supplying it here keeps ``deploy/compose/**`` (the
      weekly rehearsal's fixture) untouched.
    """
    lines = ["services:"]
    if from_src is not None:
        lines += ["  from-app:", "    volumes:", f"      - {from_src.resolve()}:/app/src:ro"]
    lines += ["  to-app:"]
    if to_src is not None:
        lines += ["    volumes:", f"      - {to_src.resolve()}:/app/src:ro"]
    lines += ["    environment:", f"      FARNA_CONTROL_DEPLOY_DRAIN_TOKEN: {drain_token}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _validate_src(directory: Path, name: str) -> Path:
    resolved = directory.resolve()
    if not (resolved / "farna" / "__init__.py").is_file():
        raise MeasurementError(f"{name} must be a backend/src directory containing farna/__init__.py: {resolved}")
    return resolved


class TakeoverMeasurement:
    def __init__(self, *, rehearsal: Rehearsal, poll_interval: float) -> None:
        self.rehearsal = rehearsal
        self.poll_interval = poll_interval
        self.pipeline_id = ""
        self.manual_node_id = ""
        self.token = ""
        self.drain_token = ""
        self.warmup_sample: dict[str, Any] | None = None
        self.samples: dict[str, list[dict[str, Any]]] = {"queue": [], "pending": []}

    # -- HTTP / state helpers ---------------------------------------------

    def _wait_status(self, name: str, run_id: str, states: set[str], *, deadline_seconds: float) -> tuple[float, dict[str, Any]]:
        """Poll one run from the FROM API until it reaches *states*.

        Returns ``(monotonic observation time, last detail)``. Polls at
        ``poll_interval`` so the measurement resolution is not the rehearsal's
        coarse 2s cadence.
        """
        deadline = time.monotonic() + deadline_seconds
        last: dict[str, Any] = {}
        while True:
            last = self.rehearsal._run_detail(f"{name}", self.rehearsal.from_port, self.token, run_id)
            if str(last.get("status")) in states:
                return time.monotonic(), last
            if time.monotonic() >= deadline:
                raise MeasurementError(f"{name}: run {run_id} never reached {sorted(states)} (last {last.get('status')!r})")
            time.sleep(self.poll_interval)

    def _run_row(self, run_id: str) -> dict[str, Any]:
        statement = f"SELECT row_to_json(t) FROM (SELECT id::text, created_at, started_at, dispatched_at, error_code, dispatch_phase, dispatch_phase_entered_at, dispatch_phase_history FROM runs WHERE id = '{uuid.UUID(run_id)}') t"
        result = self.rehearsal.psql(f"row-{run_id}", statement)
        raw = result.stdout.strip()
        if not raw:
            raise MeasurementError(f"run {run_id} was not found in the database")
        return json.loads(raw)

    def _release_drain(self, name: str) -> tuple[float, datetime]:
        """Call the deploy drain release (the measured takeover trigger).

        Returns ``(monotonic, UTC wall clock)`` taken AT the call. The UTC value
        is what the DB-timestamped claim time is compared against: the app
        containers and this process share the host kernel clock, so the two are
        comparable (unlike a client-side duration, which would include the
        pre-trigger deferral).
        """
        started = time.monotonic()
        started_utc = datetime.now(UTC)
        status, _body, payload = self.rehearsal._curl(
            name,
            self.rehearsal.to_port,
            "POST",
            "/api/v1/deployment/drain?active=false",
            token=self.drain_token,
        )
        if status != 200:
            raise MeasurementError(f"{name}: drain release returned HTTP {status}: {payload[:200]}")
        return started, started_utc

    def _set_org_run_concurrency(self, limit: int | None) -> None:
        self.rehearsal.api(
            "measure-set-run-concurrency",
            self.rehearsal.from_port,
            "PUT",
            "/api/v1/admin/org/run-concurrency",
            token=self.token,
            body={"run_concurrency_limit": limit},
        )

    def _complete_parked_run(self, label: str, run_id: str) -> None:
        reviews = self.rehearsal._pending_reviews(f"{label}-reviews", self.rehearsal.from_port, self.token, run_id)
        if len(reviews) != 1:
            raise MeasurementError(f"{label}: expected exactly one pending review, got {len(reviews)}")
        review_id = str(reviews[0].get("review_id"))
        claim = self.rehearsal._claim_review(f"{label}-claim", self.rehearsal.from_port, self.token, run_id, review_id)
        self.rehearsal.api(
            f"{label}-submit",
            self.rehearsal.from_port,
            "POST",
            f"/api/v1/runs/{run_id}/manual/{review_id}/submit",
            token=self.token,
            body={"claim_token": claim, "output": _MANUAL_OUTPUT},
        )
        self._wait_status(f"{label}-complete", run_id, {"complete"}, deadline_seconds=_RUN_WAIT_SECONDS)

    # -- setup -------------------------------------------------------------

    def seed(self) -> None:
        """Create the minimal real state: schema + pipeline + one manual node."""
        rehearsal = self.rehearsal
        self.token = rehearsal.login("measure-login", rehearsal.from_port)
        schema = rehearsal.api(
            "measure-create-schema",
            rehearsal.from_port,
            "POST",
            "/api/v1/schemas",
            token=self.token,
            body={"name": f"takeover-output-{rehearsal.project_name}", "definition_json": _OUTPUT_SCHEMA},
        )
        schema_id = str((schema or {}).get("id") or "")
        if not schema_id:
            raise MeasurementError("schema creation returned no id")
        pipeline = rehearsal.api(
            "measure-create-pipeline",
            rehearsal.from_port,
            "POST",
            "/api/v1/pipelines",
            token=self.token,
            body={"name": f"takeover-pipeline-{rehearsal.project_name}", "description": "FAR-3149 takeover latency measurement"},
        )
        self.pipeline_id = str((pipeline or {}).get("id") or "")
        if not self.pipeline_id:
            raise MeasurementError("pipeline creation returned no id")
        self.manual_node_id = str(uuid.uuid4())
        rehearsal.api(
            "measure-set-graph",
            rehearsal.from_port,
            "PUT",
            f"/api/v1/pipelines/{self.pipeline_id}/graph",
            token=self.token,
            body={
                "nodes": [
                    {
                        "id": self.manual_node_id,
                        "node_type": "manual",
                        "position": {"x": 0, "y": 0},
                        "label": "Takeover human gate",
                        "output_schema_id": schema_id,
                    }
                ],
                "edges": [],
            },
        )

    # -- scenarios ---------------------------------------------------------

    def warmup(self) -> dict[str, Any]:
        """One throwaway takeover cycle BEFORE the measured samples.

        A freshly started runs worker pays a one-time lazy-initialisation cost
        on its FIRST executed run (measured once at ~11.6s: the job starts and
        the run row is not claimed until the worker's engine/graph machinery is
        up). That cost is real but it is not the takeover PATH under test — it
        is paid by any first job on a new worker — so it is measured as its own
        documented sample and excluded from the distribution. The warmup run is
        completed afterwards so it neither parks at the gate nor holds the org
        slot the pending scenario needs.
        """
        rehearsal = self.rehearsal
        triggered = time.monotonic()
        run_id = rehearsal._trigger_run("warmup-trigger", rehearsal.from_port, self.token, self.pipeline_id)
        observed, _detail = self._wait_status("warmup-wait", run_id, {"awaiting_human"}, deadline_seconds=_RUN_WAIT_SECONDS)
        wall = observed - triggered
        row = self._run_row(run_id)
        self._complete_parked_run("warmup-complete", run_id)
        sample = self._sample("warmup", 0, run_id, wall, row, "awaiting_human", trigger_utc=_parse_ts(row.get("created_at")))
        print(f"  warmup   {wall:.2f}s run={run_id} phases={sample['phases']}", flush=True)
        return sample

    def wait_for_reconcile_machinery(self, *, deadline_seconds: float = 150.0) -> None:
        """Warm the reconcile path in the TO copy before any measured sample.

        The reconcile is the code path the pending scenario exercises. Its
        first execution in a freshly started system worker pays a one-time lazy
        initialisation (engine creation + first sweeps) — measured at ~7-12s on
        a cold worker, and it is paid by the cron's first tick too, so it is not
        a property of the takeover path. A live deployment's system worker has
        been serving its cron for minutes by the time a rollout reaches its
        drain release, so every measured sample must be steady-state.

        The warm-up is a drain release followed by a wait for the reconcile it
        causes (in the fixed code) or for the next cron tick (in the unfixed
        code — the release is a no-op there). ``last_run_at`` must be at or
        after the warm-up's start, so a reconcile inherited from the frozen FROM
        copy's earlier cron cannot satisfy the wait.
        """
        started = datetime.now(UTC)
        self._release_drain("warm-drain-release")
        deadline = time.monotonic() + deadline_seconds
        found = False
        while time.monotonic() < deadline and not found:
            result = self.rehearsal.compose(
                "reconcile-stats",
                "exec",
                "-T",
                "redis",
                "redis-cli",
                "--raw",
                "GET",
                "saq:cron:stats:dispatcher_reconcile",
                expected="captured",
            )
            raw = result.stdout.strip()
            if raw:
                try:
                    last_run_at = _parse_ts(json.loads(raw).get("last_run_at"))
                except (json.JSONDecodeError, AttributeError):
                    last_run_at = None
                found = last_run_at is not None and last_run_at >= started
            if not found:
                time.sleep(1.0)
        if not found:
            raise MeasurementError("no dispatcher_reconcile tick completed after the warm-up; the system worker is not serving its cron")

    def signal_from_system_worker(self, signal_name: str) -> dict[str, Any]:
        """Send a signal (by NAME) to the FROM instance's SAQ system worker.

        The coexistence image runs ``supervisord`` with no ``[unix_http_server]``
        stanza, so ``supervisorctl`` cannot address a program (exit 7). The
        equivalent, and the same mechanism ``verify_compose_coexistence``
        already uses for the runs worker, is a signal to the matching /proc
        entry inside the FROM container we own. The system worker's command is
        ``python -m farna.core.saq_worker``; the runs worker's is
        ``python -m saq farna.core.saq_worker.runs_settings``, so the matcher
        excludes the runs-settings suffix.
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
            "    if b'farna.core.saq_worker' in cmd and b'saq_worker.runs_settings' not in cmd and b'python' in cmd:\n"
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
        result = self.rehearsal.compose(f"from-system-worker-{signal_name.lower()}", "exec", "-T", "from-app", "python", "-c", code)
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "{}"
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {"signalled": [], "states": {}, "raw": line}

    def measure_queue(self, iterations: int) -> None:
        """Trigger runs through FROM N times (its runs worker is already frozen)."""
        rehearsal = self.rehearsal
        for index in range(iterations):
            name = f"queue-{index}"
            triggered = time.monotonic()
            run_id = rehearsal._trigger_run(f"{name}-trigger", rehearsal.from_port, self.token, self.pipeline_id)
            observed, detail = self._wait_status(f"{name}-wait", run_id, {"awaiting_human"}, deadline_seconds=_RUN_WAIT_SECONDS)
            wall = observed - triggered
            row = self._run_row(run_id)
            # The queue scenario's trigger IS the enqueue, whose DB time is the
            # run's created_at — so the DB leg is already trigger-relative.
            sample = self._sample("queue", index, run_id, wall, row, str(detail.get("status")), trigger_utc=_parse_ts(row.get("created_at")))
            self.samples["queue"].append(sample)
            print(f"  queue[{index}] {wall:.2f}s run={run_id} phases={sample['phases']}", flush=True)

    def measure_pending(self, iterations: int) -> None:
        """Defer a run without a job, free its slot, then trigger the drain release."""
        self._set_org_run_concurrency(1)
        try:
            self._measure_pending_loop(iterations)
        finally:
            self._set_org_run_concurrency(None)

    def _measure_pending_loop(self, iterations: int) -> None:
        rehearsal = self.rehearsal
        for index in range(iterations):
            name = f"pending-{index}"
            # A run parked at the human gate holds the org's one slot.
            blocking = rehearsal._trigger_run(f"{name}-blocking", rehearsal.from_port, self.token, self.pipeline_id)
            self._wait_status(f"{name}-blocking-park", blocking, {"awaiting_human"}, deadline_seconds=_RUN_WAIT_SECONDS)
            # The deferred run: dispatch_run defers it without enqueueing a job.
            deferred = rehearsal._trigger_run(f"{name}-deferred", rehearsal.from_port, self.token, self.pipeline_id)
            self._wait_status(f"{name}-deferred-pending", deferred, {"pending"}, deadline_seconds=30.0)
            self._assert_no_job(name, deferred)
            # Free the slot.
            self._complete_parked_run(f"{name}-free-slot", blocking)
            # The measured trigger: the deploy drain release.
            released, released_utc = self._release_drain(f"{name}-drain-release")
            observed, detail = self._wait_status(f"{name}-wait", deferred, {"awaiting_human"}, deadline_seconds=_RUN_WAIT_SECONDS)
            wall = observed - released
            row = self._run_row(deferred)
            sample = self._sample("pending", index, deferred, wall, row, str(detail.get("status")), trigger_utc=released_utc)
            self.samples["pending"].append(sample)
            print(f"  pending[{index}] {wall:.2f}s run={deferred} phases={sample['phases']}", flush=True)
            # Free the slot again so the next iteration starts clean.
            self._complete_parked_run(f"{name}-drain-slot", deferred)

    def _assert_no_job(self, name: str, run_id: str) -> None:
        """The scenario premise: the deferred run has no dispatch recorded."""
        row = self._run_row(run_id)
        if row.get("dispatched_at") is not None:
            raise MeasurementError(f"{name}: deferred run {run_id} already has dispatched_at set; the capacity deferral did not happen")

    # -- sample shaping ----------------------------------------------------

    def _sample(
        self,
        scenario: str,
        index: int,
        run_id: str,
        wall_seconds: float,
        row: dict[str, Any],
        final_status: str,
        *,
        trigger_utc: datetime | None,
    ) -> dict[str, Any]:
        phases = _phase_split(row)
        phases["trigger_to_claim"] = _round_seconds(phases.pop("claim_at"), trigger_utc)
        legs = [phases.get("trigger_to_claim"), phases.get("claim_to_first_node")]
        phases["after_first_node"] = (
            None if any(leg is None for leg in legs) else round(max(wall_seconds - float(sum(legs)), 0.0), 3)  # type: ignore[arg-type]
        )
        return {
            "scenario": scenario,
            "index": index,
            "run_id": run_id,
            "final_status": final_status,
            "wait_seconds": round(wall_seconds, 3),
            "phases": phases,
            "row": {
                "created_at": row.get("created_at"),
                "started_at": row.get("started_at"),
                "dispatched_at": row.get("dispatched_at"),
                "error_code": row.get("error_code"),
                "dispatch_phase": row.get("dispatch_phase"),
            },
        }

    # -- reporting ---------------------------------------------------------

    def report(self) -> dict[str, Any]:
        scenarios: dict[str, Any] = {}
        for scenario, samples in self.samples.items():
            if not samples:
                continue
            trigger_legs = [s["phases"]["trigger_to_claim"] for s in samples]
            scenarios[scenario] = {
                "count": len(samples),
                # A pending sample is "nudge-honoured" when the run was
                # dispatched within one SAQ poll of the drain release rather
                # than waiting out the 60s reconcile cron. Reported so a
                # distribution whose tail is the cron is never silently
                # presented as if every sample took the fast path.
                "trigger_honoured_count": sum(1 for leg in trigger_legs if leg is not None and leg <= 5.0),
                "total_wait_seconds": _distribution([s["wait_seconds"] for s in samples]),
                "trigger_to_claim_seconds": _distribution(trigger_legs),
                "enqueue_to_claim_seconds": _distribution([s["phases"]["enqueue_to_claim"] for s in samples]),
                "claim_to_first_node_seconds": _distribution([s["phases"]["claim_to_first_node"] for s in samples]),
                "after_first_node_seconds": _distribution([s["phases"]["after_first_node"] for s in samples]),
                "samples": samples,
            }
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "host": f"{platform.node()} ({platform.platform()})",
            "pipeline_id": self.pipeline_id,
            "warmup": self.warmup_sample,
            "scenarios": scenarios,
        }


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _load_history(value: Any) -> list[dict[str, Any]]:
    """Decode ``dispatch_phase_history`` into a list of dict entries."""
    history = value or []
    if isinstance(history, str):
        try:
            history = json.loads(history)
        except json.JSONDecodeError:
            return []
    if not isinstance(history, list):
        return []
    return [entry for entry in history if isinstance(entry, dict)]


def _first_phase_ts(history: list[dict[str, Any]], phase: str) -> datetime | None:
    """The ``entered_at`` of the first entry for *phase*, if any."""
    for entry in history:
        if entry.get("phase") != phase:
            continue
        entered = _parse_ts(entry.get("entered_at"))
        if entered is not None:
            return entered
    return None


def _phase_split(row: dict[str, Any]) -> dict[str, Any]:
    """DB-timestamped phases: created -> claim -> first node (claim kept raw)."""
    created = _parse_ts(row.get("created_at"))
    history = _load_history(row.get("dispatch_phase_history"))
    claim = _first_phase_ts(history, "claimed")
    first_node = _first_phase_ts(history, "first_node_dispatched")
    enqueue_to_claim = (claim - created).total_seconds() if claim is not None and created is not None else None
    claim_to_first_node = (first_node - claim).total_seconds() if first_node is not None and claim is not None else None
    return {
        "claim_at": claim,
        "enqueue_to_claim": _round(enqueue_to_claim),
        "claim_to_first_node": _round(claim_to_first_node),
    }


def _round_seconds(end: datetime | None, start: datetime | None) -> float | None:
    if end is None or start is None:
        return None
    return round(max((end - start).total_seconds(), 0.0), 3)


def _round(value: float | None) -> float | None:
    return None if value is None else round(max(value, 0.0), 3)


def render_report(payload: dict[str, Any], *, from_label: str, to_label: str, image: str) -> str:
    lines = [
        "Run takeover latency (FAR-3149)",
        "==============================",
        "",
        f"image        : {image}",
        f"from variant : {from_label}",
        f"to variant   : {to_label}",
        f"host         : {payload['host']}",
        f"generated    : {payload['generated_at']}",
        "",
    ]
    warmup = payload.get("warmup")
    if warmup:
        lines.append(f"warmup (excluded; first job on a fresh runs worker): {warmup['wait_seconds']:.2f}s phases={warmup['phases']}")
        lines.append("")
    for scenario, data in payload["scenarios"].items():
        lines.append(f"scenario: {scenario} (n={data['count']}, trigger honoured within 5s: {data['trigger_honoured_count']}/{data['count']})")
        lines.append("  metric                        count   min    median  p90     max")
        for label, key in (
            ("total takeover (wall-clock)", "total_wait_seconds"),
            ("  trigger -> claim", "trigger_to_claim_seconds"),
            ("  enqueue -> claim (DB)", "enqueue_to_claim_seconds"),
            ("  claim -> first node (DB)", "claim_to_first_node_seconds"),
            ("  first node -> parked (residual)", "after_first_node_seconds"),
        ):
            dist = data[key]
            lines.append(f"  {label:<29} {dist['count']:>5}  {_fmt(dist['min']):>5}  {_fmt(dist['median']):>6}  {_fmt(dist['p90']):>6}  {_fmt(dist['max']):>6}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _capture_worker_logs(rehearsal: Rehearsal, evidence_dir: Path) -> None:
    """Copy each app copy's supervisor log tails into the evidence directory.

    Supervisord writes each program's stdout/stderr to
    ``/var/log/supervisor/``, NOT to the container's own stdout, so
    ``docker compose logs`` does not show the nudge / reconcile lines. The tails
    are what lets a reader attribute a slow sample to a specific code path
    (nudge accepted, reconcile dispatched, worker claimed) without re-running.
    """
    for service in ("from-app", "to-app"):
        for log_name in (
            "saq-runs.out.log",
            "saq-runs.err.log",
            "saq-runs-2.out.log",
            "saq-runs-2.err.log",
            "saq-system.out.log",
            "saq-system.err.log",
            "backend.out.log",
            "backend.err.log",
        ):
            try:
                result = rehearsal.compose(
                    f"capture-{service}-{log_name}",
                    "exec",
                    "-T",
                    service,
                    "tail",
                    "-n",
                    "500",
                    f"/var/log/supervisor/{log_name}",
                    expected="captured",
                )
            except Exception as exc:
                print(f"log capture failed for {service}/{log_name}: {exc}", file=sys.stderr)
                continue
            (evidence_dir / f"{service}-{log_name}").write_text(result.stdout[-400_000:], encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--compose-file", type=Path, default=Path(__file__).resolve().parents[1] / "deploy" / "compose" / "docker-compose.coexistence.yml")
    parser.add_argument("--image", default=_DEFAULT_IMAGE, help="image both app copies run (default: %(default)s)")
    parser.add_argument("--from-src", type=Path, help="backend/src tree bind-mounted into the FROM copy")
    parser.add_argument("--to-src", type=Path, help="backend/src tree bind-mounted into the TO copy")
    parser.add_argument("--from-label", default="from", help="label for the FROM variant in the report")
    parser.add_argument("--to-label", default="to", help="label for the TO variant in the report")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=12, help="queue-scenario samples (default: %(default)s)")
    parser.add_argument("--pending-iterations", type=int, default=6, help="pending-scenario samples (default: %(default)s)")
    parser.add_argument("--scenario", choices=("queue", "pending", "both"), default="both")
    parser.add_argument("--poll-interval", type=float, default=0.15, help="run-state poll interval seconds (default: %(default)s)")
    parser.add_argument("--timeout", type=int, default=240, help="per-command timeout (seconds)")
    parser.add_argument("--project-name")
    parser.add_argument("--keep", action="store_true", help="skip teardown (debugging only)")
    return parser.parse_args(argv)


def _prepare_harness(args: argparse.Namespace) -> tuple[Rehearsal, TakeoverMeasurement, dict[str, Any]]:
    """Validate inputs and build the compose project + measurement harness."""
    compose_file = args.compose_file.resolve()
    if not compose_file.is_file():
        raise MeasurementError(f"compose file does not exist: {compose_file}")
    compose_dir = compose_file.parent
    image = _validate_image_ref(args.image, name="--image")
    from_src = _validate_src(args.from_src, "--from-src") if args.from_src else None
    to_src = _validate_src(args.to_src, "--to-src") if args.to_src else None

    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)

    from_port = _free_loopback_port()
    to_port = _free_loopback_port()
    while to_port == from_port:
        to_port = _free_loopback_port()
    project_name = _safe_project_name(args.project_name) if args.project_name else _project_name_for(compose_file.parent, evidence_dir)

    work_dir = Path(tempfile.mkdtemp(prefix="takeover-measure-"))
    env_file = work_dir / "compose.env"
    drain_token = uuid.uuid4().hex
    env_secrets = _write_env_file(
        env_file,
        from_image=image,
        to_image=image,
        from_version=args.from_label,
        to_version=args.to_label,
        from_port=from_port,
        to_port=to_port,
        extra_env={"FARNA_CONTROL_DEPLOY_DRAIN_TOKEN": drain_token},
    )
    evidence = Evidence(evidence_dir, secrets=env_secrets)
    # Always written: the drain token has to reach the TO container, and the
    # source mounts are added when the caller supplies them.
    extra_compose_files = [_write_compose_override(work_dir / "override.yml", from_src=from_src, to_src=to_src, drain_token=drain_token)]

    rehearsal = Rehearsal(
        compose_file=compose_file,
        compose_dir=compose_dir,
        env_file=env_file,
        project_name=project_name,
        from_image=image,
        to_image=image,
        from_version=args.from_label,
        to_version=args.to_label,
        from_port=from_port,
        to_port=to_port,
        evidence=evidence,
        timeout=args.timeout,
        extra_compose_files=extra_compose_files,
    )
    measurement = TakeoverMeasurement(rehearsal=rehearsal, poll_interval=args.poll_interval)
    measurement.drain_token = drain_token
    context: dict[str, Any] = {
        "compose_file": compose_file,
        "compose_dir": compose_dir,
        "image": image,
        "evidence_dir": evidence_dir,
        "project_name": project_name,
        "env_file": env_file,
        "evidence": evidence,
    }
    return rehearsal, measurement, context


def _freeze_from_system_worker(measurement: TakeoverMeasurement) -> None:
    """Freeze the FROM copy's system worker so the TO copy serves every reconcile.

    The measurement must attribute reconciliation to the release under test.
    Both app copies poll ONE shared system queue, so freeze the FROM copy's
    system worker: every reconcile (cron or nudge) is then served by the TO
    copy — the exact A/B, with no dependence on which process wins the
    dequeue race.
    """
    from_system_freeze = measurement.signal_from_system_worker("SIGSTOP")
    if not from_system_freeze.get("signalled") or any(state != "T" for state in (from_system_freeze.get("states") or {}).values()):
        raise MeasurementError(f"could not freeze the FROM system worker: {from_system_freeze}")


def _measure_queue(args: argparse.Namespace, rehearsal: Rehearsal, measurement: TakeoverMeasurement) -> None:
    """The observed "previous release frozen" queue scenario.

    Freeze the FROM runs worker so the shared-queue drain can only be performed
    by the TO copy.
    """
    freeze = rehearsal._signal_from_runs_worker("SIGSTOP")
    try:
        if not freeze.get("signalled") or any(state != "T" for state in (freeze.get("states") or {}).values()):
            raise MeasurementError(f"could not freeze the FROM runs worker: {freeze}")
        measurement.measure_queue(args.iterations)
    finally:
        rehearsal._signal_from_runs_worker("SIGCONT")


def _resume_from_system_worker(measurement: TakeoverMeasurement) -> None:
    try:
        measurement.signal_from_system_worker("SIGCONT")
    except Exception:
        print("could not resume the FROM system worker", file=sys.stderr)


def _finish_run(args: argparse.Namespace, rehearsal: Rehearsal, context: dict[str, Any]) -> None:
    _capture_worker_logs(rehearsal, context["evidence_dir"])
    if not args.keep:
        _teardown(
            context["compose_file"],
            context["project_name"],
            context["env_file"],
            context["compose_dir"],
            timeout=args.timeout,
            evidence=context["evidence"],
        )
    else:
        print(f"--keep: leaving compose project {context['project_name']} up", flush=True)


def _run_measurement(
    args: argparse.Namespace,
    rehearsal: Rehearsal,
    measurement: TakeoverMeasurement,
    context: dict[str, Any],
) -> tuple[dict[str, Any] | None, Exception | None]:
    payload: dict[str, Any] | None = None
    step_error: Exception | None = None
    from_system_frozen = False
    try:
        rehearsal.command("docker-version", ["docker", "version"], expected="success")
        rehearsal.compose("up-from", "up", "-d", "--remove-orphans", "from-app")
        rehearsal.wait_ready("from-ready", rehearsal.from_port)
        measurement.seed()
        _freeze_from_system_worker(measurement)
        from_system_frozen = True
        rehearsal.compose("up-to-alongside", "up", "-d", "--remove-orphans", "to-app")
        rehearsal.wait_ready("to-ready", rehearsal.to_port)
        # The warm-up runs with the FROM runs worker LIVE on purpose. Freezing
        # it before the warm-up would hand the warm-up's own job to a STOPPED
        # consumer: Redis delivers a pushed element to the first blocked client
        # (FIFO), and a SIGSTOPped worker's outstanding BLMOVE can win that
        # hand-off, so the job leaves the queue into a frozen socket and the
        # live worker never sees it. That is a property of freezing a consumer,
        # not of takeover, and it would contaminate the first sample.
        measurement.warmup_sample = measurement.warmup()
        # Pending scenario first, with the FROM runs worker STILL LIVE: the
        # question is how fast a no-job pending run is RECOVERED (by the TO
        # system worker's reconcile), not which runs worker executes it — and
        # both releases' executor code is identical in the fix. Keeping FROM's
        # worker live removes the frozen-consumer hand-off hazard above from
        # the recovery samples.
        measurement.wait_for_reconcile_machinery()
        # Pending first: it needs the org cap exclusively, and it cleans up
        # its own parked runs (which would otherwise hold the cap).
        if args.scenario in ("pending", "both"):
            measurement.measure_pending(args.pending_iterations)
        if args.scenario in ("queue", "both"):
            _measure_queue(args, rehearsal, measurement)
        payload = measurement.report()
    except Exception as exc:  # recorded, then re-raised after evidence is written
        step_error = exc
    finally:
        if from_system_frozen:
            _resume_from_system_worker(measurement)
        _finish_run(args, rehearsal, context)
    return payload, step_error


def _emit_results(
    args: argparse.Namespace,
    payload: dict[str, Any] | None,
    step_error: Exception | None,
    context: dict[str, Any],
) -> int:
    if payload is not None:
        if step_error is not None:
            payload["step_error"] = f"{type(step_error).__name__}: {step_error}"
        report = render_report(payload, from_label=args.from_label, to_label=args.to_label, image=context["image"])
        (context["evidence_dir"] / "takeover-latency.json").write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
        (context["evidence_dir"] / "takeover-latency.txt").write_text(report, encoding="utf-8")
        print()
        print(report)
    if step_error is not None:
        print(f"takeover measurement did not complete: {type(step_error).__name__}: {step_error}", file=sys.stderr)
        return 1
    return 0


def _run(args: argparse.Namespace) -> int:
    rehearsal, measurement, context = _prepare_harness(args)
    payload, step_error = _run_measurement(args, rehearsal, measurement, context)
    return _emit_results(args, payload, step_error, context)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return _run(args)
    except (MeasurementError, RehearsalError) as exc:
        print(f"takeover measurement could not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
