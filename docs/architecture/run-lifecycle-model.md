# Run-lifecycle model check (FAR-3116)

> Verification deliverable. This document and the two tests it describes add **no
> production behaviour** — the run lifecycle in `backend/src/farna/lifecycle.py` is
> treated as the fixed subject and is not modified. If the table itself were wrong,
> the task was to report it rather than change it; no such finding arose.

## 1. Why a model, not another sampler

`backend/src/farna/lifecycle.py` holds the run lifecycle as data: 16 statuses in four
non-terminal classes (`queued`, `in_flight`, `recovering`, `parked`) plus a `terminal`
class, and 47 `Transition` edges. `backend/tests/integration/test_run_lifecycle_stateful.py`
is a Hypothesis state machine driving the real production functions against Postgres —
but it *samples* interleavings. It cannot prove an invariant over every reachable state,
and it cannot express liveness at all.

The module is a dependency-free leaf (it imports nothing from `farna`), so a finite,
exhaustive state-graph explorer can be built over the same table it already declares, with
no DB, no Docker and no network.

**Tool choice: plain Python.** Every property below reduces to a first-order predicate
over a finite reachable state set, or to reachability / trap-SCC detection on that graph.
The liveness here is existential reachability ("there exists a path"), not temporal
`always eventually` under fairness. A temporal checker (TLA+/TLC, Apalache, Alloy) would
buy only the latter, and only by inventing a fairness assumption the real operator does
not satisfy, at the cost of a JVM toolchain and a second hand-maintained spec.

## 2. The model

- **Run state** is a `(status, gate)` pair. `status` ranges over the 16 statuses;
  `gate ∈ {none, open, A, B, approved, rejected}`. Two named claimants (`A`, `B`) are
  enough to express "a gate is never claimed twice".
- **Configuration** is a symmetrised multiset of at most `FLEET_CAP = 3` runs,
  canonicalised as a sorted tuple of pairs. Runs are interchangeable, and the only per-run
  identity that matters — which account holds a gate — lives in `gate`.
- **Moves** are the 47 `TRANSITIONS`, each with an explicit effect keyed by
  `(action, from_status, to_status)` and an enabling condition (capacity admission for a
  move that increases slot holders; gate validity for a claim or decision). The two
  `from_status is None` create edges add a run while the fleet is below `FLEET_CAP`.
- **Capacity counter** is derived from run statuses through a parameterised slot-holder
  set. The shipped value is exactly `lifecycle.PIPELINE_CAPACITY_STATUSES`
  (`{running, claimed, unknown}`); parameterising it is what lets the differential below
  prove the shipped semantics is the only one of four that satisfies the properties.
- **Operator-only moves** — `cancel` (from all six non-terminal statuses) and
  `recover_node` (from the recoverable terminals) — are in the reachable graph for the
  SAFETY checks but excluded from the liveness move set. This is load-bearing: every
  non-terminal status is cancellable, so counting `cancel` as progress would make liveness
  trivially true.

**Out of the model:** node execution, retries, cost/budget arithmetic, graph compilation,
and every DB mechanism (the conditional UPDATE, the CHECK constraint, RLS, tenancy,
isolation), multiple pipelines and the org-level counter. Those remain covered by the
sampled integration test and by the writer census (§6).

**Scale:** the derived variant explores **1 989 reachable configurations / 17 349
configuration-edges**. The whole file (four variants, all properties, the teeth and the
report) runs in about **4 s**.

## 3. Properties checked

Safety, over every reachable state:

| Id | Property |
|----|----------|
| S1 | `used <= cap` (catches over-admission — the FAR-2705 class). |
| S2 | A gate is claimed at most once (a claimed gate never sits on a non-claim-holding status; the claim move is disabled on an already-claimed gate). |
| S3 | No terminal run holds an open gate. |
| S4 | Every non-terminal status is in exactly one status class (guard). |
| S5 | Terminal is absorbing except the two declared `reopens_terminal` recovery edges, and nothing wider (guard on the imported table). |

Liveness, over the forward-progress move set:

| Id | Property |
|----|----------|
| L1 | No non-terminal trap: every reachable configuration can reach an all-terminal configuration by forward progress. |
| L2 | Effective decision: a human decision whose slot delta is `<= 0` (it needs no new slot) is never spuriously refused by capacity. |

Totality:

| Id | Property |
|----|----------|
| T1 | The effect map is keyed by every table triple; a missing key raises `KeyError`, never a silent no-op. The key set is asserted equal to the table's triple set. |
| T2 | Writer census (separate file): every statically resolvable run-status write names a declared status, and every `target_status` is a declared target from a declared source. |

## 4. A finding: literal L1 is vacuous, so L1 is measured over forward progress

The task instruction was to confirm the variants actually trap *before* trusting them.
Doing so surfaced a defect in the literal property, not in the code:

- Measured as "reach an all-terminal configuration over every edge except
  cancel/recover", **L1 fails for no variant at all** — not even a capacity-leaking one.
  Every non-terminal status has a capacity-free edge to a terminal (`fail`, `check_fail`,
  `stall`, a timeout, …), so "all runs terminal" is always one give-up move away. That
  measurement is pinned by `test_literal_l1_cannot_distinguish_the_variants`, which shows a
  leaking variant passing literal L1.
- The operative L1 therefore excludes the give-up edges (failure/timeout terminalisation)
  and the operator edges, and requires reachability to `complete` through forward moves
  only. That property is non-vacuous and *does* distinguish the buggy capacity semantics.

This is reported rather than papered over: the deadlock that matters is a run that cannot
make forward progress at all, not one that can always be failed.

## 5. The differential — only the shipped semantics passes

Four capacity semantics are checked. The three buggy ones each fail a named property; the
shipped one is clean.

| Variant | Slot holders | Admission | Verdict | Concrete reachable witness |
|---------|--------------|-----------|---------|----------------------------|
| `derived` (shipped) | `{running, claimed, unknown}` | correct delta (`used − from + to ≤ cap`) | **clean** (S1, L1, L2) | — |
| `park_holds_slot` | adds `awaiting_human`, `hitl_parked` | correct delta | **FAILS S1 + L1** | `(awaiting_human, open) ×3`: three parked runs exceed cap 2 because the park/defer edges gain a slot without admission; once `used > cap`, every holder-to-holder move re-checks `used ≤ cap` and is refused, freezing progress. This is the 2026-09-04 projection-disagreement shape. |
| `resume_counts_self` | `{running, claimed, unknown}` | resume checks `used < cap` without crediting the moving run's own row | **FAILS L1 + L2** | `(claimed A, claimed A)`: the pipeline is full, but resuming a `claimed` run is a delta-0 move (it already holds a slot) and the bug still refuses it. L2 also fires on `(claimed, …)` at cap. L1 trap: two claimed runs and no forward escape (a decided run never resumes). |
| `claim_no_admission` | `{running, claimed, unknown}` | claim/resume skip the cap check | **FAILS S1** | three claimed runs (`used = 3 > cap 2`). It does not trap: over-admission keeps running work running. |

Note the shape differs from a naive expectation: `park_holds_slot` fails S1 (the leak)
and only *then* L1 (the leak freezes progress); it does **not** fail L2, because in
capacity-legal states a parked run's resume is a delta-0 move and is admitted. Only
`resume_counts_self` fails L2, which is exactly the delta-0 refusal it models. This was
established by exploration, not assumed.

## 6. Teeth and the writer census

- **Teeth.** `test_a_mutated_terminal_edge_trips_the_absorption_guard` appends an illegal
  terminal edge to an in-memory copy of the table and asserts `lifecycle_violations`
  reports it by name. `test_a_mutated_capacity_edge_trips_s1` appends an un-admitted move
  into a slot-holding status and asserts S1 fires. `test_a_relaxed_claim_guard_permits_a_second_claimant`
  relaxes the claim guard and shows a second account acquiring the gate, while the shipped
  guard refuses it. The checker is not a tautology.
- **Writer census (T2, `test_run_lifecycle_writer_census.py`).** A static AST scan of
  `backend/src/farna` resolves the four writer shapes — `transition_run(target_status=…)`,
  `update_run_status(…, <status>, …)`, any `target_status=`, and raw
  `UPDATE runs … SET status = '<literal>'` — and asserts every resolvable literal is a
  declared status and every target is a declared target/edge. Against the tip it resolves
  **33 write sites, 5 of them dynamic**.

  **Known gaps (not papered over):** a dynamically constructed status (`status`,
  `ctx.status`, `write.status`) is only surfaced, never validated; a raw-SQL write with a
  bound or `CAST` status (`SET status = :parked_status`, `SET status = CAST(:target …)`)
  carries no literal; a raw-SQL write naming a *valid-but-wrong* status cannot be judged
  statically; and `transition_run`'s `allowed_from` is generally a computed frozenset, so
  that source side is not checked. The exhaustive model is the primary proof; the census
  is a cheap drift alarm, not a replacement.

## 7. How to run it

From `backend/`:

```text
# the whole deliverable
uv run --no-sync pytest tests/architecture/test_run_lifecycle_model.py \
    tests/architecture/test_run_lifecycle_writer_census.py -q

# see the model report (reachable/edge counts, per-variant verdicts, elapsed)
uv run --no-sync pytest tests/architecture/test_run_lifecycle_model.py \
    --log-cli-level=INFO -o log_cli=true -q

# the test-style scanner these files must satisfy
uv run --no-sync pytest tests/architecture/test_test_suite_quality.py -q
```

The report is emitted through `logging` (the test-style scanner forbids bare `print()` in
test modules). On this workstation the two files run in **19.8 s**; the model check itself
is **under 1 s**, and it asserts a hard `120 s` ceiling so a future state explosion fails
loudly rather than silently slowing the architecture job.

## 8. CI

No workflow change is needed: the existing backend architecture job already runs
`tests/architecture/` on every PR, so both files are picked up automatically with no
`ci.yml` edit.

## 9. The fleet-level complement

This model proves that a SINGLE run cannot strand. It deliberately excludes the
fleet-level machinery — the enqueue, the claim, the capacity demote, the queue
reaper, the reserved sandbox lease and the at-most-once ownership of one attempt.
Those are proven separately by the run-admission fleet model in
`docs/architecture/run-admission-fleet-model.md` (properties P1–P5: ownership,
totality and liveness, supersession, lease and reservation), whose
`backend/tests/architecture/test_run_admission_fleet_model.py` is the exhaustive
complement to this file. Read the two together: this document owns the per-run
transition relation; the fleet document owns how many runs may sit in it and which
one is allowed to execute.
