# Run-event continuity

Run events used to be served by an in-process broker: a 100-event ring buffer per
run and a registry created per process. A run executes in the SAQ `runs` worker,
while sockets and REST reads are served by the web process, so a client could
never replay a run it was not connected to the executor for — and a reconnect to
another instance, or to the next release after a rolling upgrade, lost every
event in the gap.

This document states the invariant FAR-3134 implements, the storage and
transport that carry it, and the wire contract the frontend builds against.

## The invariant

**A run's events are replayable from durable storage for at least the reconnect
window, and the cursor (`seq`) is meaningful across processes and instances.**

Three consequences:

1. `seq` is per run, 1-based, monotonic and unique. It is the client's cursor.
   The allocator is seeded from `MAX(seq)` for the run, so a resumed run
   continues the sequence instead of resetting it.
2. Postgres is the source of truth for order and history. Redis, when configured,
   is optional LIVE fan-out only; it is never a source of history.
3. A cursor older than what retention kept is reported explicitly
   (`cursor_expired`), never as an empty success.

## Storage

Table `run_events` (migration `0376_run_events`):

| column | meaning |
|---|---|
| `run_id` | FK to `runs.id`, `ON DELETE CASCADE` (the run is the tenant anchor and the run-retention path) |
| `seq` | per-run cursor; `UNIQUE (run_id, seq)` |
| `event_type` | the broker event type (`node_started`, `node.stdout_chunk`, `run_completed`, ...) |
| `payload` | the event payload as published (`jsonb`) |
| `event_timestamp` | the producer's timestamp (replay reproduces it) |
| `created_at` | insert time; drives the retention sweep |

No `organisation_id` of its own: `run_events` is an aggregate child of the
org-scoped `runs` row. Every read resolves the run under the caller's
organisation context first and only then filters by `run_id`, so there is no
direct by-id read that could cross a tenant boundary.

### Write path

The executor creates the broker with a durable store and seeds `start_seq` from
`MAX(seq)` for the run. `RunEventBroker.publish()` stays synchronous and returns
immediately: the event is queued and a per-broker writer task persists an ordered
batch, then delivers it to live subscribers. Delivery happens after the commit,
so anything a client has already seen is replayable. A write failure is surfaced
at ERROR (`event_broker.persistence_failed`) and counted on the broker; it never
blocks or fails the run. Run finalisation awaits `broker.flush()` so the terminal
event is durable before the process moves on.

## Retention

Bounded in two tiers, both enforced by the existing hourly retention cron via
`crud.run.batch_delete_old_terminal_runs`:

- events of a TERMINAL run older than `RUN_EVENT_RETENTION_DAYS` (7) are deleted
  by `crud.run_events.purge_expired_run_events`;
- events are deleted with their run by the FK cascade at the 90-day run-retention
  purge and on organisation deletion.

A LIVE run's events are never removed by age, so retention cannot punch a hole in
a running stream.

## Wire contract

### WebSocket: `GET /api/v1/runs/{run_id}/ws?since_event_seq=N&token=...`

Frames are the existing `RunEvent` objects, unchanged:

```json
{"seq": 42, "type": "node.stdout_chunk", "run_id": "…", "payload": {"node_id": "…", "chunk": "…"}, "timestamp": "…"}
```

`since_event_seq` is the last sequence the client applied. Send `0` for a fresh
connection. The server replays from durable storage, then streams live events.
It may deliver a duplicate (a replay/live overlap); clients deduplicate on `seq`.

Three non-event frames:

```json
{"status": "cursor_expired", "requested_seq": 3, "oldest_seq": 12, "run_id": "…"}
{"status": "terminal", "run_status": "complete", "run_id": "…"}
{"error": "run_not_found", "detail": "Run … not found"}
```

- `cursor_expired` is sent at most once, before any replayed event, when
  `since_event_seq` is older than the retained window. The client must refetch
  the run state (REST) and may continue from `oldest_seq`.
- `terminal` is sent when the run has ended (a terminal event was replayed, the
  run status is terminal, or the local broker closed). A terminal run still
  replays its retained events BEFORE this frame, so a reconnect does not drop the
  gap.
- Close code `4001` is an auth/cursor failure; `4004` is an unknown (or
  out-of-scope) run.

There is no upper clamp on `since_event_seq`: any non-negative cursor is valid.

### REST: `GET /api/v1/runs/{run_id}/events?since_seq=N&node_id=…`

The response body is unchanged (`run_id`, `events[]` with `seq`, `event_type`,
`payload`, `ts`). It serves `node_started`, `node_completed`, `node_failed`,
`node.stdout_chunk` and `node.stderr_chunk` from durable storage.

When `since_seq` predates the retained window the endpoint returns **HTTP 410**
with the standard RFC 9457 problem body:

```json
{
  "type": "urn:problem:modulo:gone",
  "title": "Gone",
  "status": 410,
  "detail": "Cursor 3 is older than the retained run-event window (oldest retained seq 12). Refetch the run state.",
  "code": "cursor_expired"
}
```

Clients discriminate on `code == "cursor_expired"` and refetch run state.

## Frontend guidance (separate follow-up slice)

- Reconnect on close with exponential backoff and jitter; remember the last
  applied `seq` and send it as `since_event_seq`.
- Deduplicate on `seq`; a duplicate is expected, a gap is not.
- On `cursor_expired` (WS frame or REST 410), refetch the run detail and resume
  the stream from the returned `oldest_seq`.
- Size proxy read timeouts and add a heartbeat so an idle stream is not cut
  (nginx's default `proxy_read_timeout` is 60s).

## What was retired

- The in-process `deque(maxlen=100)` replay ring and
  `RunEventBroker.replay_since`/`buffered_count`. The broker is now live fan-out
  only.
- The `since_event_seq > 10_000` clamp in the WebSocket handler. It reset a
  legitimate durable cursor to 0, dropping the gap it was meant to replay.
- The REST events endpoint no longer reads `get_registry()` (the web process's
  local broker); it reads `run_events`.

What remains: `configure_registry` / the optional Redis live fan-out. It has no
production caller today and carries no history; the durable store is the replay
path.

## Non-goals and limits

- Live streaming across regions is out of scope. Cross-instance delivery is a
  1s durable poll per connected socket (`_POLL_INTERVAL_SECONDS`); the local
  broker queue is immediate when the socket shares a process with the executor.
- Run events are not part of the evidence pack or any signed artefact. Folding
  them into signed evidence is a separate decision.

## Evidence

- `backend/tests/unit/pipeline_engine/test_run_event_store.py` — replay after a
  simulated process death, cursor expiry, concurrent ordering, retention.
- `backend/tests/unit/api/test_run_ws.py` and
  `backend/tests/unit/api/test_websocket_reconnection_bdd.py` — durable replay,
  live cross-registry delivery, cursor-expired frame, deduplication.
- `backend/tests/unit/api/test_run_events_endpoint.py` — REST contract and the
  410 cursor-expired response.
