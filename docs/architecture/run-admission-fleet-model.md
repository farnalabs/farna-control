# Run-admission fleet model check (FAR-3295)

> Verification deliverable. This document and the three tests it describes add **no
> production behaviour** — the admission, enqueue, claim, capacity-demote, queue
> reaper and sandbox-lease machinery is the fixed subject and is not modified. If
> the census had found a genuinely reachable forbidden combination, the task was to
> report it rather than change production here; none arose (see §7).

## 1. Why a second model

`run-lifecycle-model.md` (FAR-3116) proved that a **single** run cannot strand: its
`(status, gate)` relation is exhausted and every reachable state makes forward
progress. It deliberately excluded everything **fleet-level** — the enqueue, the
claim, the capacity demote, the queue reaper, the reserved sandbox lease and the
at-most-once ownership of one attempt. This is that complement: a small fleet of
runs whose admission, queueing and lease ownership share pipeline and organisation
capacity. It is exhaustive over the reachable configuration graph, so each property
is proven over **every** reachable configuration rather than sampled.

The engine lives in `backend/tests/architecture/run_admission_model.py`; the
property checks and the differential are in
`backend/tests/architecture/test_run_admission_fleet_model.py`; the conformance
pins (vocabulary, predicate shapes, writer census, this doc map) are in
`backend/tests/architecture/test_run_admission_wiring.py`.

## 2. The model

Two small exhaustive state graphs, both deterministic and dependency-free apart
from the production vocabulary they import:

- **Fleet** — a symmetrised multiset of at most `FLEET_CAP = 3` runs over two
  pipelines (`{0, 1}`, at most two runs each), each carrying: `status`, the
  `pipeline` (and therefore its org), the execution `owner` (none / A / B), the
  capacity `marker` (none / org / pipeline), the dispatch `phase` (pre-node /
  node-started), `dispatched` / `dispatcher` (null / saq / foreign / enqueue-failed)
  / `job` (a live SAQ job exists), and `claim_count`. Pipeline 0 is **pipeline-
  bound** (`max_concurrent_runs = 1`) with a **finite** `queue_timeout_seconds`;
  pipeline 1 is **org-bound** (`run_concurrency_limit = 1`) with a **NULL**
  `queue_timeout_seconds` (the deliberately-unbounded queue). Capacity counts two
  distinct holder sets: the **pipeline** projection (`PIPELINE_CAPACITY_STATUSES`
  = running/claimed/unknown) and the **org** projection (every non-terminal status
  except an unclaimed `pending` run).
- **Lease** — a tiny run-level fragment over `(status, phase, heartbeat, sandbox
  reservation)`, carrying the `sandbox_dispatch_state` lease and heartbeat
  staleness, so the reservation (P5) and the heartbeat-stale reset are checked
  without crossing them with every fleet shape.

**Clock.** Production resolves every age/staleness bound against the **database**
clock (`now()` in SQL, `datetime.now(UTC)` in the sweeps). Each model has ONE
monotonic clock, abstracted as an `age` move, so a reaper is treated as reachable
for any timely-eligible shape — the model checks EVENTUAL totality/liveness, never
a fixed wall-clock. `test_run_admission_wiring` pins that the age anchors really are
the database clock, because that is the assumption the abstraction rests on.

**Suffixed recovery job key.** A re-dispatch always produces a live job (it
enqueues under a FRESH `run:{id}:{suffix}`, which SAQ's unsuffixed-key dedupe never
suppresses), modelled as the boolean `job`. Collapsing it to "the dispatcher is
set" would prove a duplicate-enqueue property that is false and lose the real
at-most-once argument.

**Fail-open capacity read.** `acquire_runner_dispatch_slot` fails open on a
database error, so a capacity read can admit at cap. `GATE_ERROR_ADMITS` models
that as an explicit assumption: the proofs run with it OFF (the real gate). A test
flips it ON and shows admission then over-admits, so the capacity bound is
deliberately **not** claimed under fail-open — it is a degradation, declared, never
assumed away.

**Scale.** The shipped fleet explores **1 661 reachable configurations / 8 072
edges**; the lease fragment explores **11**. The whole file (four variants, all
properties, the differential, the vacuity control, the teeth and the report) runs in
about **13 s** on this workstation, dominated by module import; the model itself is
well under a second per variant, behind a hard `60 s` ceiling.

## 3. Properties checked

| Id | Property | Test |
|----|----------|------|
| **P1** | Ownership: a duplicate job loses the claim fence — a fresh (`running`) claim is never superseded, so at most one attempt owns execution. | `test_p1_a_duplicate_claim_of_a_live_run_loses` |
| **P2a** | Totality: the union of the reaper/claim/re-dispatch arms bounds every reachable NON-excluded pending shape; no configuration is a pending trap. | `test_p2_totality_covers_every_pending_shape` |
| **P2** | Liveness: every reachable configuration can reach "every run terminal or the deliberately-unbounded pending state" using only forward progress (a run leaves `running` only by `complete`), so no run is stuck without ever executing. The bound is `liveness_bound_seconds` = T + one sweep period + this pipeline's share of the per-tick row budget — eventual, fleet-dependent, never a fixed number. | `test_p2_liveness_forward_progress` |
| **P2-safety** | The queue supersession only ever terminalises a `pending` run; it never rejects a live `running` run. | `test_p2_supersession_never_terminalises_a_live_run` |
| **P3** | Supersession: "started" means NODE-started, not ever-claimed. No path produces `pending` + capacity marker + node-started (`_demote_for_capacity` legitimately writes pending-with-marker from `running`, but only PRE-node). | `test_p3_no_pending_marker_is_node_started` |
| **P4** | Lease: a run with a live claim has no outgoing re-dispatch transition, and only a STALE heartbeat makes a run re-dispatchable. | `test_p4_a_live_claim_is_never_redispatched` |
| **P5** | Reservation: the sandbox `script_executing` lease has exactly one holder — a live lease is only ever held by a `running` run and never survives a reset. | `test_p5_the_script_lease_has_a_single_holder` |

The totality (P2a) and liveness (P2) are both reported because they answer
different questions: P2a is "does the reaper union cover every pending shape at
all", P2 is "can the work actually get done" — the second is where a broken
admission deadlocks.

## 4. The differential — each wrong variant fails

| Id | Variant | Fails | Why |
|----|---------|-------|-----|
| **D1** | `expiry_no_pending_guard` | P2-safety | Dropping `status = 'pending'` lets the queue supersession reject a RUNNING run that still carries a stale capacity marker (a demote that was re-dispatched and re-claimed — the claim never clears `error_code`). Test: `test_differential_expiry_without_pending_guard_fails`. |
| **D2** | `redispatch_ignores_reservation` | P5 | A heartbeat-stale reset that ignores the live sandbox lease leaves `pending` + live `script_executing` reachable, so the work could run twice. Test: `test_differential_redispatch_ignoring_a_live_reservation_fails`. |
| **D3** | `admission_no_self_credit` | P2 (liveness) | Counting the run's own `running` row makes a legitimately-admittable run demote itself at `cap - 1`; on the finite pipeline it is then expired instead of run, so it never executes. Test: `test_differential_admission_without_self_credit_fails`. |

The shipped variant passes every property; each wrong variant fails exactly the
property it breaks.

## 5. The vacuous-liveness control

The literal liveness "every configuration reaches an all-terminal state over every
edge" is **vacuous**: every pending run can always be failed by a give-up
terminaliser, so a model whose admission wrongly refuses a run still "reaches
terminal". `test_vacuous_liveness_cannot_distinguish` proves `literal_liveness_traps`
is **empty for the broken `admission_no_self_credit` variant** — i.e. the literal
property cannot distinguish it — while the operative liveness (`forward_traps`, which
forbids the give-up edges) reports the deadlock.

## 6. Teeth

Every checker is shown to have teeth (a synthetic violating graph is flagged):
`test_p1_teeth_a_superseded_live_claim_is_flagged`,
`test_p2_totality_teeth_a_bound_pending_run_is_a_trap`,
`test_p3_teeth_a_pending_marker_node_started_state_is_flagged`,
`test_p4_teeth_a_redispatched_live_claim_is_flagged`,
`test_p5_teeth_a_pending_script_lease_is_flagged`, and
`test_gate_error_is_a_declared_fail_open` for the fail-open assumption. The writer
census and the P3 structural guard (§7) are the drift alarms that keep the proven
properties true as the code grows.

## 7. The writer census (step one of the ticket)

Before modelling P3 the writers of `status='pending'`, the two capacity markers,
`claim_token`, `dispatched_at` and `sandbox_dispatch_state` were enumerated. The
pinned sets (each a stable "these files write this field", asserted by a
`test_writer_census_*` test in `test_run_admission_wiring.py`):

| Field | Writer files |
|-------|--------------|
| `status='pending'` | `core/dispatch.py`, `core/pipeline_engine/executor_parts/admission.py`, `core/pipeline_engine/executor_parts/run_execute.py`, `core/pipeline_engine/recovery.py`, `core/run_admission.py`, `core/worker_handoff.py` |
| capacity markers | `core/cron_helpers.py`, `core/dispatch.py`, `core/pipeline_engine/executor_parts/admission.py` |
| `claim_token` | `core/dispatch.py`, `core/pipeline_execution.py`, `db/models/run.py` |
| `dispatched_at` | `core/dispatch.py`, `core/run_admission.py`, `core/worker_handoff.py` |
| `sandbox_dispatch_state` | `core/cron_helpers.py`, `core/pipeline_engine/node_inflight.py`, `core/runner_capacity.py` |

The `sandbox_dispatch_state` writer lived in `core/pipeline_engine/node_runner.py`
until the FAR-3163 concurrency/in-flight seam extraction (PR #4292) moved it to
`core/pipeline_engine/node_inflight.py`; `node_runner` now only delegates to it and
keeps no SQL write of its own.

What the census showed, and why P3 holds:

- **The only path that writes `pending` + a capacity marker is the executor's
  pre-execution admission demote** (`_demote_for_capacity` / `_org_capacity_deferred`).
  It runs right after `claim_run_async` flips the run `running` and resets
  `dispatch_phase='claimed'`, and it names no node-start phase — so it is always
  PRE-node. `test_no_writer_produces_pending_marker_and_node_started` pins that the
  demote source carries no `first_node_dispatched`.
- **The one pending-reset that can see an arbitrary `running` row excludes the
  node-started phase** from its reset arm (`_RECONCILE_RUNS_SQL` carries
  `dispatch_phase <> :first_node_phase`), so a node-started run is never reset to
  `pending` by it.
- **The fenced pending reset clears `error_code`** (`status='pending', error_code=NULL`),
  so a node-started run reset to pending never keeps a capacity marker.
- **The zero-node guardrail override flips to `pending`; the node-started override
  flips to `running`** — pre-node only, never pending-from-node-started.

No combination predicted by the ticket was found reachable that the properties say
is not; the census is what makes that a checked claim rather than an assumption.

Known limit of the census: it resolves static writer shapes (constant SQL and
call-site arguments). A dynamically constructed status (a parameter or a computed
value), a bound SQL parameter, or a writer that reaches a column through an ORM
`**kwargs` spread is not statically resolvable; those are surfaced by the
exhaustive model and the sampled integration interleaving, not by the census.

## 8. The integration interleaving

`backend/tests/integration/test_run_lifecycle_stateful.py` is extended with two
tests that drive the real functions against Postgres — claim, demote for capacity
(`_admit_under_capacity`), then the real `stale_run_recovery_sweep`. Together they
prove both bounds that keep a demoted run from stranding.
`test_queue_expiry_supersedes_a_capacity_demoted_run` covers a pipeline with a
finite `queue_timeout_seconds`: the aged demoted run is superseded (`rejected` /
`queue.expired`) and never re-dispatched (queue expiry runs before the stranded
re-dispatch arm). `test_null_queue_timeout_leaves_a_demoted_run_redispatchable`
covers a pipeline with a NULL `queue_timeout_seconds`: the run is left queued and
re-dispatchable (the stranded re-dispatch refreshes its heartbeat).

## 9. How to run it

From `backend/`:

```text
uv run --no-sync pytest tests/architecture/test_run_admission_fleet_model.py \
    tests/architecture/test_run_admission_wiring.py -q

# the model report (reachable/edge counts, per-variant verdicts, elapsed)
uv run --no-sync pytest tests/architecture/test_run_admission_fleet_model.py \
    --log-cli-level=INFO -o log_cli=true -q

# the test-style scanner these files must satisfy
uv run --no-sync pytest tests/architecture/test_test_suite_quality.py -q
```

## 10. CI

No workflow change is needed: the backend architecture job already runs
`tests/architecture/` on every PR, so both new files are picked up automatically.
