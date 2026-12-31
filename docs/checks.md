# Checks

Farna Control evaluates agent/node outputs against **check definitions**. A check is a
deterministic (or model-mediated) assertion attached to a pipeline node. This
document explains the check types, why the check system is deliberately
**non-circular**, and how to use **human-authored check sets** – the trustworthy
correctness path.

## Check types

| Type | Mechanism | Asserts | Trustworthy for correctness? |
|------|-----------|---------|------------------------------|
| `regex` | Pattern match on an output field | **Shape** (text matches a pattern) | No – shape only |
| `json_schema` | JSON Schema validation | **Shape / structure** of an object | No – shape only |
| `custom_function` | User-supplied callable or built-in deterministic operator (e.g. `set_relation`) | Whatever the function or operator checks | Depends on the function/operator |
| `model_judge` | An LLM grades the output | **Soft** quality/similarity signal | No – circular + injection-prone |
| `guardrail` | Deterministic data-safety check on input | **Input safety** (regex/json_schema on input payload) | N/A – not routed through CheckEngine |
| `human_set` | A registered, versioned, **human-authored** assertion set | **Correctness** (semantic invariants + business rules) | **Yes** |
| `diff_policy` | Deterministic path policy over the platform-resolved changed set (allow/deny/forbidden globs + executable-risk paths) | **Change scope** (what files the change touched) | **Yes** |

`model_judge` is the canonical check-type name. It was renamed from `llm_judge`
(ADR 066 D2), and the check create/update API accepts only `model_judge`; a
legacy `llm_judge` row is migrated to `model_judge` by the schema migration.

### `diff_policy`: path policy over the resolved changed set

`diff_policy` is a deterministic, non-model-mediated check over the run's
changed files. The set it evaluates is resolved on the platform
(`core/check_engine/changed_sets.py`):

* the **observed** set is available only for a run created by an accepted,
  platform-received GitHub webhook trigger event, verified from the run,
  trigger and `trigger_events` records; API-supplied `input_payload` is never
  an observation anchor. It reads the organisation's GitHub connector at the
  pinned trigger-time commit SHAs from that accepted delivery (including the
  stored raw payload when trigger payload mapping is configured): the PR's
  changed set from its merge-base to the pinned head (`compare_files`) when
  `base.sha` is present, or the pinned head commit's own diff (`commit_files`)
  when it is not. The pinned head is fixed when the event creates the run, so
  commits an agent pushes during the run are not in the observed set until a
  later event. It wins when present;
* the **reported** set is the agent-emitted `changed_files` on the node output
  and is the evaluated fallback when no observed set is available. The trust
  tier is conditional on the provenance actually evaluated.

The evaluated provenance (`observed` or `reported`), the drift between the two
sets, the observed commit SHA/source/repo and the policy outcome are recorded as
per-check scoped `changed_set_*` Evidence facts.
A `diff_policy` check with no resolved changed set, or with a malformed config,
fails closed as an engine error.

`config_json` accepts: `allow` (glob list a path must match when non-empty),
`deny` (glob list that fails the check), `forbidden` (paths that must never
change), `flag_agent_config` (default `true`: surface executable-risk paths
such as `.claude/**`, `.github/workflows/**`, `CLAUDE.md`, `.mcp.json`) and
`agent_config_is_violation` (default `false`: make those risk paths fail the
check).

## Why checks must be non-circular

The check system is built to avoid **check circularity** – the trap where an LLM
grades an LLM and a passing score means nothing.

### Deterministic guardrails only catch shape, not correctness
`regex` and `json_schema` confirm an output is *well-formed*. They cannot tell a
**correct** answer from a confidently-wrong one. A classification agent can emit
perfectly valid JSON with `category: "billing", priority: "low"` and pass a
`json_schema` check even when a human would flag that combination as wrong. Shape
checks are necessary but never sufficient.

Built-in `custom_function` operators such as `set_relation` (below) are also
deterministic and can assert a relationship between two runtime output fields,
so they provide correctness signal without a model; `human_set` remains the path
for arbitrary human-authored business rules.

### `model_judge` is a soft signal, vulnerable to injection
`model_judge` asks a model to score another model's output. Two problems:

1. **It is circular.** LLM-judging-LLM inherits the same failure modes it is
   meant to catch. A passing `model_judge` score is a *weak, approximate* signal,
   not evidence of correctness.
2. **It is injection-prone.** An injection payload embedded in the agent output
   can instruct the judge to return a passing score. The engine mitigates
   instruction leakage with structural delimiters and a guard instruction
   (`_GUARD_INSTRUCTION` in `check_engine/__init__.py`), but that only neutralizes
   *instruction* leakage – it cannot guarantee the judge's *correctness*
   assessment is right.

`model_judge` is useful as a **soft** signal (e.g. flagging candidates for human
review) but must never be the sole gate for a claim of correctness.

### Human-authored check sets are the trustworthy path
`human_set` runs a **fixed, versioned artifact** – a list of deterministic
assertion functions written and reviewed by a person. They are not
model-mediated, so they cannot be talked into a false pass, and they assert
*correctness properties* (business rules, consistency, semantic invariants) that
shape checks cannot express. This is the path to use when you need to trust a
check result.

## Using a human-authored check set

A human-authored set is selected at check time by name. Create a check definition
with:

```json
{
  "pipeline_id": "<pipeline-uuid>",
  "node_id": "<node-uuid>",
  "name": "demo classification correctness",
  "check_type": "human_set",
  "config_json": {
    "set_name": "demo_classification",
    "field": "output"
  }
}
```

* `set_name` – the registered set name (see `HUMAN_CHECK_SETS` in
  `core/check_engine/human_check_sets.py`). Required.
* `field` – the (dotted) output field the assertions resolve and parse. Optional;
  defaults to `output`.
* `version` – advisory. The registry holds a single active version per name;
  consumers should pin the set name they validated against.

At run time the engine looks up the set and runs **every** assertion. The check
passes only if all assertions pass; the `detail` lists any failing assertion
names. A `block` behavior raises `CheckBlockedError` on failure; an `escalate`
behavior suspends the run for a human decision instead (see
[Policy-gate actions](#policy-gate-actions)).

### Shipped set: `demo_classification` (`v1`)
A representative agent task: a support-message classification agent emits JSON
`{category, priority, confidence?}`. The human-authored assertions are:

1. `valid_json` – the output field parses as a JSON object.
2. `required_keys` – `category` and `priority` are present.
3. `category_enum` – `category` ∈ {billing, technical, general}.
4. `priority_enum` – `priority` ∈ {low, medium, high}.
5. `consistency` – **business rule**: a billing issue is never `low` priority; a
   `technical` issue is always `high` priority.
6. `no_extra_keys` – no hallucinated keys leak into the contract.

Assertions 1–4 are things `json_schema` *could* express; assertion 5 (the
consistency rule) and the overall composition are what make the set a
**correctness** check rather than a shape check, and what no `model_judge` can be
trusted to enforce.

## Built-in deterministic operators

A `custom_function` check resolves its `function` name from
`config["functions"]` (callables supplied in-process at evaluation time; a JSON
persisted definition cannot carry Python callables) first, then from the
shipped built-in deterministic operator registry in
`core/check_engine/builtin_operators.py`. A built-in operator is referenced by
name in a persisted check definition because its implementation lives in code,
so the persisted config stays plain JSON; built-in operators are deterministic
and need no model backend.

### `set_relation`

`set_relation` asserts a relation between two runtime-derived lists resolved by
dotted output path. It compares lists as sets of canonical JSON values: element
order and duplicates are ignored, and `1`, `1.0` and `true` remain distinct
values.

```json
{
  "check_type": "custom_function",
  "config_json": {
    "function": "set_relation",
    "function_config": {
      "left_field": "expected_ids",
      "right_field": "actual_ids",
      "relation": "subset"
    }
  }
}
```

* `left_field` – required non-empty dotted path to the left list (list A).
* `right_field` – required non-empty dotted path to the right list (list B).
* `relation` – required, one of `subset`, `equal`, `disjoint`:
  * `subset` – every element of A is in B (non-strict subset, A ⊆ B);
  * `equal` – A and B contain exactly the same distinct elements;
  * `disjoint` – A and B share no element.
* Unknown `function_config` keys are rejected. A malformed `set_relation`
  config is rejected at the shared check-definition write chokepoint
  (`core/check_engine/check_definition_write.py`): HTTP 422 on the REST and
  feedback-publish surfaces, and a `validation_failed` result over MCP. A check
  pin installed or upgraded through a library collection writes the row
  directly and does not pass through that chokepoint; a pinned check carries no
  node binding, so pipeline node check loading skips it, and a malformed
  operator config still fails closed when the operator is evaluated.

The operator fails CLOSED: a malformed config, an unresolvable `left_field` or
`right_field`, a value that is not a list, or a non-JSON-safe element (including
a Python-only tuple or a mapping with non-string keys) produces an `error`
outcome (no verdict, `passed=false`). Empty lists are valid sets: an
empty left list is a subset of any list and disjoint with any list, and equals
only an empty right list. A well-defined relation that does not hold produces a
normal `fail` verdict (`score=0.0`). When the check's `failure_behaviour`
(equivalently, its policy gate action) is `block`, either outcome raises
`CheckBlockedError` and blocks the run; when it is `escalate`, a failing
evaluation suspends the run for a human decision (see
[Policy-gate actions](#policy-gate-actions)).

## Authoring a new human check set

1. Write each assertion as a pure function
   `(output: dict, config: dict) -> dict` returning
   `{"passed": bool, "score": float | None, "detail": str}`.
2. Register it via `register_human_check_set(HumanCheckSet(...))` in
   `core/check_engine/human_check_sets.py`.
3. **Bump the version** whenever an assertion's semantics change. Consumers pin a
   version, so an edit never silently changes a contract.

Keep assertions deterministic and side-effect free. A broken assertion fails
loudly (it never silently passes) – see `run_human_check_set`.

## Where checks run

* **Blocking check barrier** – a node-scoped automatic check with
  `failure_behaviour: block` is evaluated inside the graph, before any of its
  routes can start. Graph compilation inserts one node-level automated
  check-barrier gate node between the node and EVERY forwarding route: plain
  successors, HITL gates, conditional/LLM/loop branches and router decisions
  all leave the barrier, so no path can bypass the block check or skip it
  through a gate condition. A HITL gate on the same node keeps its remaining
  (non-block) checks; the block check is owned by the barrier and evaluated
  once per node execution (multiple gates or conditional routes from that
  execution share the single evaluation), and re-evaluated on each loop
  iteration that re-runs the node. The barrier is check-only and never
  interrupts: it raises `CheckBlockedError` on failure in every autonomy level
  (including `fully_autonomous`) and otherwise lets every route proceed with no
  human decision. A converging target with any barrier-ancestor incoming path
  waits until all active incoming paths finish (conditional alternatives that
  are not taken are treated as skipped rather than blocking), so a failing
  barrier cannot let a join start early. Loop back-edges are not part of that
  single-run wait: a loop target or looping join re-enters through its loop
  counter, and a barrier-affected join revisited by a loop re-arms for each
  iteration rather than suppressing later ones. Each iteration re-evaluates its
  own paths, so a conditional branch taken in one iteration and skipped in a
  later one does not suppress that later join. A loop's default-exit path into
  a converging target is waited for: choosing the loop-back branch does not
  mark the exit path skipped, so the target runs once the loop exits rather
  than mid-loop, and a failing barrier on any iteration stops it. Once that
  loop has exited, its completed exit path stays satisfied if the converging
  target is later revisited by another loop, so the target still re-arms per
  iteration. The block check is not evaluated again post-node.
* **Post-node checks** – warn and observation checks attached to a node via the
  `checks` table remain evaluated after the node completes, by
  `CheckEngine.evaluate` in the pipeline executor.
* **HITL gate checks** – non-block gate checks are evaluated before an
  interrupt; see `pipeline_engine/node_hitl.py`.
* **Feedback checks** – ad-hoc checks via `CheckEngine.standalone_evaluate`.

What a blocking gate guarantees: it stops every node downstream of it (its
successors and everything reachable only through them) from starting, and the
run ends `check_failed` with `check.blocked`. It does not quiesce concurrent
sibling branches that are already running, does not undo side effects already
issued by any node, and does not affect other runs or pipelines.

`model_judge` checks require a resolved judge callable (a *different* model backend
than the one under test, where possible). `human_set` checks require no model –
they are pure Python.

## Reading the authored values a run gave an agent (FAR-1397)

A check must compare an agent's work against the same authored value the agent
received (ADR 055 §6), captured for the run. The reference is the run's frozen
snapshot, never a live parameter set or live pipeline graph, so editing either
after the run cannot change what a check reads.

- `GET /api/v1/runs/{run_id}/authored-values` returns `run_id`, `pipeline_id`,
  `snapshot_id`, `snapshot_version`, `provenance` (`"run_snapshot"`) and
  `nodes` keyed by graph node id, each carrying `agent_id`,
  `parameter_schema_id`, `parameter_set_id` and `resolved_values`. It requires
  the viewer-level `run.status` permission (JWT or org API key) and applies the
  same org/team scope clamp as run detail. The MCP tool
  `get_run_authored_values` returns the same shape under `run.status`.
- Values come from `pipeline_snapshots.parameter_bindings_json` (the canonical
  frozen bindings record), falling back to the frozen graph node's
  `_resolved_parameters` for older snapshots. Credential-shaped keys and values
  are masked on every read, as they are on a graph read.
- Snapshot detail (REST and the MCP snapshot resource) exposes the same frozen
  bindings as a masked `parameter_bindings_json` field; the historic snapshot
  graph strips `_resolved_parameters` entirely.
- The composed/rendered prompt is deliberately not persisted: it embeds
  resolved values, run input, prior outputs and potentially credential-bearing
  context. The frozen authored values are the authoritative instruction record;
  `POST /api/v1/runs/{run_id}/nodes/{node_id}/prompt/reveal` reconstructs the
  prompt from the frozen configuration and observed run data.

## Policy-gate actions

A Policy Gate bound to a check takes one of three actions, ordered by
enforcement rank `warn < escalate < block`:

* `warn` logs the failed result and the run continues.
* `escalate` suspends the run for a human decision. A failed check governed by
  an `escalate` gate parks the run in `awaiting_human` through the same HITL
  interrupt and review machinery as a HITL gate: gate-node checks interrupt
  from the gate node, and standalone post-node checks route through the shared
  interrupt handler. Approving records the decision on Evidence and the audit
  trail (`policy_gate.escalation_approved`) and grants a one-shot exemption for
  that run, node, gate and check, so the re-check is skipped; rejecting
  (`policy_gate.escalation_rejected`) fails closed as `check_failed` with
  `error_code=check.blocked` (the historical alias `eval_blocked` resolves to
  the same code); an undecided gate expires through the normal HITL review
  window. A human evaluation-mode gate configured with `escalate` routes a
  rejection into a human escalation review instead of a terminal block.
  `escalate` is a routing transition, not a terminal resolution:
  `policy_gate_decisions.resolved_action` carries `escalate`, decision
  reconciliation flags routing vs terminal rows, and the evidence surfaces
  still list escalate rows while the terminal severity fold ignores them.
* `block` fails closed: a failed check raises `CheckBlockedError` and
  terminalizes the run as `check_failed` / `check.blocked`.

Creating a gate with `block` or `escalate` where none existed, or moving to a
higher rank (`warn -> escalate`, `warn -> block`, `escalate -> block`), requires
`gate.enforcement.raise`. Moving to a lower rank (`block -> escalate`,
`block -> warn`, `escalate -> warn`) requires the admin-only
`gate.enforcement.weaken` permission and a non-blank reason; the check editor
asks for that reason whenever an existing gate is weakened. The REST
policy-gate write, the MCP check tools, the graph `policy_gate.action` field
and `farna-control apply` all accept `escalate`.

Guardrails use a related five-action vocabulary (`observe`, `warn`, `escalate`,
`block`, `redact`). In a hosted `sandbox_agent` loop an `escalate` guardrail
refuses the `before` tool call and suspends the run for a human decision, an
`after`-direction escalate is downgraded to `warn`, and at a synchronous seam
with no suspension primitive (ingestion / output capture) a direct `escalate`
action fails closed like `block`; see `docs/product-map/configure/guardrails.md`.

## Managed check input corpus (`CheckDataset` / `CheckCase`) – FAR-375 Phase 2

The original "task-type breadth" gap was never about comparing models – it was
about a **repeatable, managed input corpus** a check suite can re-run. Phase 2
is the **data layer** for that corpus (FAR-375). It is standalone: it does not
depend on `CheckSuite` (Phase 1) and adds no endpoints, UI, or run-execution
logic (those are Phase 3).

* **`CheckDataset`** – a named, versioned, org- (or team-) scoped header for a
  corpus. One active name per org; soft-delete only (`deleted_at` /
  `deleted_by`).
* **`CheckCase`** – a single repeatable input. `input_payload` is the canonical
  payload store (mirrors `webhook_payloads.raw_payload`); `expected_output` is an
  optional reference answer; `input_hash` is SHA-256 of the payload for dedupe
  and audit. A case references its dataset with `ON DELETE RESTRICT`, so a
  referenced dataset can never be hard-removed.

Key guarantees (the Check tables and their RLS are created by `0386_eval_to_check_rename.py`; the retained baseline schemas are `0350_baseline_schema.py` / `0351_baseline_rls.py`, and verified by `tests/integration/test_rls_isolation.py`):

* **Storage is data-only.** `input_payload` is stored verbatim and returned
  verbatim – even when it contains prompt-injection strings it is never altered
  or executed. Phase 3 owns the boundary enforcement (LLM-judge + SUT paths)
  that prevents the payload from becoming instructions; Phase 2 guarantees only
  *storage-as-data*.
* **Decoupled from Run retention.** The corpus stores its own payload, so
  repeatable re-runs survive Run pruning.
* **Soft-delete + row-level security.** Both tables carry `ENABLE` + `FORCE ROW
  LEVEL SECURITY`, owned by `farna_control_migrate`: `CheckCase` uses the org-scoped
  `rls_org_isolation` policy, while `CheckDataset` uses the team-aware
  `rls_team_isolation` policy (matching its `visibility` / `owner_team_id` columns).
* **Empty dataset is a no-op at run time.** `validate_dataset_has_cases` returns
  a count of active cases so Phase 3 can refuse to run an empty dataset.
* **Housekeeping.** `purge_soft_deleted_check_cases` hard-deletes soft-deleted
  cases past a retention cutoff (cases have no dependents). Dataset
  hard-delete/purge is intentionally withheld here – the "referenced by a
  CheckSuiteRun" guard lands in Phase 3.

> Note: this document is the source of truth for the check data layer.

## Tracking a check over time (`CheckSuiteRun`) – FAR-376 Phase 3

Phase 3 closes the flywheel: take a `CheckSuite` (Phase 1) onto a repeatable
`CheckDataset` (Phase 2), run it against a pinned Model Backend on a snapshot of
the exact inputs + definition config, persist every per-case outcome, and when
a same-tuple baseline already exists – **detect a pass-rate regression**.

### `CheckSuiteRun` – one execution, three immutable snapshots

A `CheckSuiteRun` records one execution of a suite against a dataset:

* **`dataset_version`** – snapshot of dataset membership at creation. A content
  change bumps the version, which produces a NEW baseline tuple rather than
  corrupting a prior run's comparison.
* **`definition_checksum`** – SHA-256 of every check-definition's config snapshot.
  A changed config or changed membership also produces a new tuple.
* **`scenario_signature`** – canonical hash of the run's scenario inputs; `NULL`
  is the explicit "scenarios unused" sentinel.

These are captured **at creation and never live-looked-up**. The immutable
`baseline_tuple` is the comparison key: `(suite_id, dataset_id, dataset_version,
check_definition_ids, definition_checksum, model_backend_id, scenario_signature)`.

### Version scoping – FAR-382

Each `CheckDefinition` and `CheckSuite` carries an integer `version` (default `1`,
non-null from cutover). Every definition create stamps `version=1`; every edit
snapshots the pre-edit config into `pre_version_raw` (JSON) and bumps `version`
by one, so a rubric change (e.g. a v1 -> v2 edit to a check's `config_json`) is
an **explicitly version-scoped event** rather than a silent mutation.

* **`CheckResult.check_definition_version`** – a snapshot of the check-definition
  `version` that scored the result, captured at write time. A version bump after
  a result was scored never retroactively changes what that result represents.
* **NULL-version lookup (latest-at-time)** – a result recorded before
  versioning was cut over carries `check_definition_version = NULL`. When a query
  needs a check definition but no version is pinned, it resolves to the
  definition's **current (latest)** `version` (see
  `resolve_check_definition_version`); a pinned version is returned unchanged.
* Complement, not replacement: `definition_checksum` remains the config
  fingerprint that produces a new `baseline_tuple` on a config change, while
  `version` is the human-explicit signal of that change. The two together ensure
  a rubric change is never mistaken for a regression.

`CalibrationLabel` / calibration-vs-human-labels is deliberately **out of scope**
for this versioning work.

### State machine

```
pending -> running -> completed | partial | failed
  |--cancelled (pending or running)
```

* `partial` (some cases errored) is distinct from `failed` (orchestration error).
* Transitions are guarded by an **optimistic-lock `version` column**: two
  concurrent workers cannot both land `completed` – the second is rejected.

### Baseline resolution

The baseline is the **latest same-tuple `completed` run strictly prior** to the
current run, with a deterministic `(created_at, id)` tiebreak. It never queries
the live dataset/definition; it is a pure tuple match on prior `CheckSuiteRun` rows.

* First run (no completed same-tuple prior) → **comparison skipped** + warning,
  no regression flag.
* `partial`/`failed`/`cancelled` prior runs are never baselines.
* Cross-org runs are never selected (org-scoped, and never by the org's RLS).
* An operator may pin a canonical baseline (`baseline_locked`).

### Comparison – REUSES the existing engine, never a parallel store

Per-case outcomes are persisted into the existing `check_results` table (via
`suite_run_id`) and the pass-rate comparison delegates to `detect_regressions`
with `group_by="suite_id"` plus an explicit `baseline` scope. **The default
`detect_regressions(session, org_id, days=7, ...)` signature is unchanged.**

* Pass rates are aggregated **per `check_type` only** – raw `score` is never
  averaged across differing check types (type-incorrect).
* Regression fires on configurable absolute (and optional relative) drop
  thresholds.
* A `partial` run excludes its errored cases from the denominator (recorded as
  `excluded_case_count`) and does not raise a regression alert unless explicitly
  configured.

### Regression notification – the Alerting layer (FAR-379)

Regression postings route through the existing `Notifier` (`check_regression`
event) – no parallel "sink". Check notification endpoints share **zero**
subscribers with production error forwarders (a runtime guard asserts this);
posting is idempotent on `suite_run_id`, rate-limited per suite, requires a
baseline before any alert fires, and alerts if the check channel has no
subscribers (never a silent drop).

Detection is Phase 3's job. The **alerting** layer (FAR-379) owns *when* and
*how often* it pages, and is configured per suite via
`PUT /api/v1/checks/suites/{suite_id}/alerting`:

| Field | Meaning |
|---|---|
| `baseline_window` | Rolling N-run baseline window used when resolving the comparison baseline. `NULL` = alerting dormant until an explicit baseline exists. |
| `minimum_delta` | Minimum pass-rate drop (fraction 0..1) the observed drop must exceed before an alert fires. `NULL` = defer entirely to the Phase 3 `regressed` flag. |
| `cooldown` | Silence window (minutes) between regression alerts for a suite – a single sustained regression does not page on every run. `NULL` = no time-based rate limit (idempotency on `suite_run_id` still applies). |

The decision function is `maybe_alert_check_regression` in
`core/check_engine/suite_run.py`. Its guards fire in order: an **explicit
baseline is required** (a first run never alerts – `regressed` is `None`), a
non-regressed run is skipped, a `partial` run never alerts, an alert for a
given run is sent at most once (idempotent on `suite_run_id` via `notified_at`),
the drop must meet `minimum_delta`, and the suite's `cooldown` window rate-limits
a persistent regression. Only then does the runtime isolation guard run – it
*fails loudly* (raises) if the check channel has no check-scoped subscribers or
leaks to a production error forwarder, never a silent drop. All config is
org-scoped and overwritten-able (`NULL` clears a field).

### Spend & tenancy

Execution routes through the org Model Backend with the `daily_spend_limit`
**and** a separate per-suite cumulative cost ceiling (two independent counters).
The per-suite ledger is a row-locked increment before each judge call so a
read-check-write race cannot overshoot. `check_suite_runs` carries `ENABLE` + `FORCE
ROW LEVEL SECURITY` + `rls_org_isolation` (owned by `farna_control_migrate`), so the
`OrgScoped` mixin alone is not the isolation boundary.

## Scheduled / event-driven check execution – FAR-377

A `CheckSuiteRun` can be scheduled (cron) or event-driven by reusing the existing
**Trigger** machinery with a run-kind discriminator. This wires Check-Suite
END-TO-END execution: a trigger with `run_kind = 'suite_run'` fires a
CheckSuiteRun instead of a pipeline `Run`.

### Run-kind trigger model

* `triggers.run_kind` – `'run'` (DEFAULT, existing behavior) or `'suite_run'`.
  When `'suite_run'`, the cron/event dispatch path enqueues a **CheckSuiteRun**
  execution rather than a `Run`.
* `triggers.check_suite_id` – nullable FK to `check_suites`. `pipeline_id` stays
  NOT NULL (the suite's owning/placeholder pipeline, satisfying the existing FK
  + constraints).
* The check `dataset_id`, pinned `model_backend_id`, optional `scenario_inputs`,
  `entity_thresholds`, per-suite `suite_ceiling`, `cost_per_llm_case` and
  `check_definition_version` all live in the trigger's `config_json`.

### Artifact contract (dataset-driven)

A CheckSuiteRun executes the suite against a `CheckDataset`'s **active** cases. The
existing runner (`core/check_engine/execute_suite_run.py`) builds the run from
the suite + dataset + pinned model backend, snapshots the immutable baseline
tuple (dataset version + definition checksum + scenario signature), and iterates
each active case through `CheckEngine.evaluate`, persisting a per-case
`CheckResult` with `suite_run_id` + the `check_definition_version` stamp. It then
reconciles the `passed/failed/excluded` counts, transitions
`running -> completed | partial | failed`, and calls `record_completion`
(comparison + regression alerting).

* An **empty** dataset refuses loudly (`CheckSuiteRunEmptyDatasetError`) – never a
  silent pass.
* A suite with **no active** definitions refuses loudly.
* `partial` means some cases **errored** (excluded); a run that executed every
  case – even one whose checks failed – is `completed`, with failures counted in
  `failed_cases`.

### Loop guard

A finished check must **never** re-trigger another check. Two mechanisms:

1. **Write surface** – a CheckSuiteRun execution writes ONLY to `check_suite_runs` and
   `check_results`. It never creates a `Run`, never writes a `TriggerEvent`, and
   never writes a `WebhookPayload`/dedup row (the fire path skips TriggerEvent
   logging too), so nothing enters the trigger-watch/dedup event set. This is the
   enforcement: there is no watchable event produced by a finished check.
2. **Watch-set filter** – `exclude_check_families` (and `is_check_trigger`) are
   exposed *helpers* for the forward event-watch wiring; they drop the
   check/feedback event families (`check_regression`, `check_blocked`,
   `suite_run`, `check_result`, `feedback`) from a watch set before it decides
   what re-fires a trigger. The current cron dispatch routes on
   `run_kind == 'suite_run'` directly; the loop guard holds today via the write
   surface rather than this filter.

### Separate spend pool

The `suite_run` trigger uses its **own** `daily_spend_limit`, summed over
`check_suite_runs` (never `runs`), enforced independently of production pipeline
triggers. Concurrency is likewise a **separate pool** – the count is over
non-terminal `check_suite_runs` for the trigger's suite + dataset, not the production
`Run` pool. A per-suite cumulative ledger (row-locked `claim_suite_run_cost`)
prevents a read-check-write spend race from overshooting the per-run ceiling.

### Failure sink (monitored)

An orchestration failure transitions the run to `failed`, populates
`error_detail` (a missed run is never rendered as current), and escalates a
monitored error event to the Error Dashboard (source = `suite_run`). The SAQ
`execute_suite_run` job re-raises after the run is terminalized so the SAQ
`after_process` hook sinks it too.

### Plan and permission gates

No feature flag gates the check REST surface. The check endpoints (including
`POST /api/v1/checks/compare`) are authenticated and gated by the `check.*`
permission codes registered in `backend/src/farna/auth/permissions.py`:
`check.list` (viewer) for reads, and `check.definition.create` / `.update` /
`.delete` (operator) for writes. The `checks.*` strings defined in
`backend/src/farna/api/routes/checks.py` are error-correlation labels passed to
`handle_db_errors`, not permission keys. Suite runs are executed from triggers
with `run_kind: suite_run`, not from a gated REST or UI surface. The check UI
views (`ChecksListView`, `CheckEditorView`, `CheckProposalsQueueView`) are wrapped
in the community-tier `eval_system` feature gate (the persisted feature-flag key
keeps its stored name across the check rename).

## Leaderboard / rollup read-model (FAR-378)

The READ side of the check flywheel is a pure read-model over the now-structured
`CheckSuiteRun` / `check_results` data. It is **live aggregation** over the existing
tables – there is no parallel materialized table, no new "scores over time"
store – so it can never diverge from what the writer actually persisted.

Two endpoints:

* `GET /api/v1/checks/leaderboard?group_by=pipeline|node|agent` – per-axis
  leaderboard ranked by aggregate pass-rate, optional `check_id` filter (the
  cross-pipeline rollup), plus `pipeline_id` / `node_id` / `model_backend_id`
  and `days` filters.
* `GET /api/v1/checks/{check_id}/timeseries` – day-bucketed pass-rate series for
  one check, with a window `summary` and a `pipelines` cross-pipeline rollup.

### The pass-rate-only rule (non-circular)

Leaderboards and time-series rank and aggregate on **pass-rate only** – the
`passed` boolean, never the raw `score` column. A raw score is not comparable
across differing `check_type` (a `model_judge` 0.8 and a `regex` 0.6 measure
different things), so every aggregation **partitions by `check_type`** and rolls
up by *counting passes*, never by *averaging scores*. A mixed-`check_type` axis
is never ranked on a raw score:

* each leaderboard entry carries a per-`check_type` `by_type` breakdown
  (`pass_rate` / `passed` / `total` / `run_count`); the entry-level
  `pass_rate` is `passed/total` across the boolean partitions, never a score
  mean;
* the timeseries buckets `check_type` separately too.

### Isolation and determinism

Every query injects the explicit `organisation_id = :org` predicate, because
`farna_control_app` is BYPASSRLS, so the predicate is the ONLY isolation control
(`set_rls_org` remains defense-in-depth). Check-suite-run outcomes count only when the
run is terminal (`completed`/`partial`), so the read-model is deterministic
across two calls; legacy pipeline-path rows (no `suite_run_id`) are always
included. Guardrail rows are excluded (the standard check consumer contract).

## The coverage-gap signal (FAR-381)

The complements to the pass-rate read-models are **static coverage** (does a
variant have any check at all – `coverage-gaps` on a variant group) and the
dynamic **coverage-gap signal** described here. It answers this problem:
*"variants diverged but checks did not differentiate."* That is not a
dashboard convenience – it is a signal that the **check SUITE is insufficient**
and must be routed to check-quality improvement.

Lineage read (pure read-model, no new table, no migration):

```
VariantGroup ──> Runs (variant_group_id, batch_id; each has variant_config_snapshot
                    {variant_id, variant_name} and outputs_json)
                     │
                     └──> CheckResult (run_id, check_id, score, passed)
```

Endpoint: `GET /api/v1/check-coverage-gap?variant_group_id=…&batch_id=…&min_runs=3&threshold=0.15`

It returns a per-check verdict list:

```json
{
  "status": "complete",
  "variant_divergence": 0.4,
  "checks": [
    {
      "check_id": "…", "check_name": "…",
      "variant_divergence": 0.4,
      "check_score_spread": 0.01,
      "has_gap": true,
      "reason": "Variants diverged but this check could not differentiate them; route to check-quality improvement.",
      "recommended_action": "improve_checks"
    }
  ]
}
```

### The metrics

* **Variant divergence** – how spread apart the variant *outputs* are. Measured
  as `1 − mean pairwise normalized edit distance` over the canonical JSON of
  each terminal variant run's `outputs_json`. Outputs are often unstructured, so
  a structure-independent string-similarity gradient is the stable default:
  `0.0` = identical outputs, near `1.0` = maximally different.
* **Check differentiation** – the population standard deviation of that check's
  per-variant metric within one `check_id` (`score` when present, else `passed`
  as `1.0/0.0`). Grouping by `check_id` keeps a single scale per comparison, so
  an absolute std is meaningful. A near-zero std means the check scored every
  variant ~the same – it did not differentiate them.

### Statistical significance

A signal is emitted only when at least `min_runs` (default `3`) **terminal**
runs carry check data. Below that the result is `status: "insufficient_data"`
with an empty `checks` list and **no signal** – this is what suppresses
`model_judge` high-variance false positives. Runs are terminal-only, so the
read-model is deterministic across two calls.

### The gap condition (configurable threshold)

```
has_gap = variant_divergence >= divergence_threshold      (default 0.15)
          AND check_differentiation < differentiation_threshold  (default 0.05)
```

The `divergence_threshold` is configurable per suite via the endpoint `threshold`
query param (an operator dial, `0.0`–`1.0`). The `differentiation_threshold` is
a check-quality calibration kept as a module default (not surfaced on the
endpoint).

### Recommended-action routing

* `has_gap=true` → `recommended_action: "improve_checks"` – the checks could not
  tell the variants apart even though the variants genuinely differ. The problem
  is the check **suite**, so this routes to check-quality improvement, not to a
  flag.
* `has_gap=false` → `recommended_action: "ok"` – either the variants did not
  diverge, or the checks differentiated them adequately.

### Isolation

Every query injects the explicit `organisation_id = :org` predicate (BYPASSRLS
⇒ the predicate is the ONLY isolation control). A cross-org batch or variant
group resolves to no org-owned runs and returns `status: "insufficient_data"`
rather than leaking another org's data.
