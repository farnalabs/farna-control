# Architecture Guide

Farna Control is a self-hosted Delivery Governance Platform: govern the software development lifecycle as AI and automation take on more of the work. Its operating loop is **record → evaluate → control → improve**: capture automated work, assess outputs and evidence, control progression through gates and human decisions, and improve the delivery system from observed results. The current implementation demonstrates this through governed, repeatable AI-assisted software delivery pipelines; its pipeline engine applies graph engineering to compose agents, connectors, gates, and humans into an explicit graph. Issue-to-PR is one governed workflow, not the whole product. This document covers the system architecture, tech stack, key components, data flow, database schema, authentication, and deployment.

## System overview

```
┌──────────────────────────────────────────────────────────────┐
│                    Browser UI (Vue 3 SPA)                     │
│  Single app theme: dark by default, light toggle available   │
│  Pinia stores → Composables → Views → Components             │
│  PrimeVue component library                             │
└──────────────────────┬───────────────────────────────────────┘
                       │ HTTP REST + WebSocket (Event Bus)
┌──────────────────────▼───────────────────────────────────────┐
│                   API Layer (FastAPI)                         │
│  Routes → Dependencies → Auth → ViewModel Commands           │
│  MCP Server at /mcp (HTTP + SSE)                             │
└──────────────────────┬───────────────────────────────────────┘
                       │
┌──────────────────────▼───────────────────────────────────────┐
│                  Core Engine (Python)                         │
│  ┌────────────┐  ┌──────────┐  ┌──────────┐  ┌───────────┐  │
│  │ Pipeline   │  │  HITL    │  │  Check   │  │ Trigger   │  │
│  │ Engine     │  │ Manager  │  │  Engine  │  │ Engine    │  │
│  └────────────┘  └──────────┘  └──────────┘  └───────────┘  │
│  ┌────────────┐  ┌──────────┐  ┌──────────┐  ┌───────────┐  │
│  │ Connector  │  │  Model   │  │  Audit   │  │ Feedback  │  │
│  │ Hub        │  │BackendHub│  │  Logger  │  │ Manager   │  │
│  └────────────┘  └──────────┘  └──────────┘  └───────────┘  │
│  ┌────────────┐  ┌──────────┐  ┌──────────┐  ┌───────────┐  │
│  │ Notifier   │  │ Runtime  │  │  Schema  │  │ Library   │  │
│  │            │  │ Provider │  │ Registry │  │ Service   │  │
│  └────────────┘  └──────────┘  └──────────┘  └───────────┘  │
└──────────────────────┬───────────────────────────────────────┘
                       │ LangGraph (StateGraph execution)
                       │ SQLAlchemy async (asyncpg)
┌──────────────────────▼───────────────────────────────────────┐
│              PostgreSQL 16 + Redis 8                          │
│  Models → Migrations → RLS → LangGraph checkpoints            │
│  SAQ worker jobs (Redis-backed)                                │
│  Rate limiting (Redis token bucket or in-memory)              │
└──────────────────────────────────────────────────────────────┘
```

## Tech Stack

| Layer | Technology | Purpose |
|-------|-----------|---------|
| **Backend** | Python 3.12-3.14 | Runtime (the Docker images build on 3.14) |
| **API framework** | FastAPI | REST + WebSocket + MCP server |
| **Graph execution** | LangGraph (StateGraph) | Pipeline agent orchestration |
| **ORM** | SQLAlchemy 2.0 (async) | Database access |
| **Migrations** | Alembic | Schema versioning |
| **Task queue** | SAQ + Redis | Async job processing (required for replica coordination) |
| **Auth** | PyJWT[crypto], authlib (v1) | JWT, OAuth 2.0 |
| **LLM SDKs** | anthropic, openai | Model backend integrations |
| **Observability** | OpenTelemetry | Tracing, metrics |
| **Frontend** | Vue 3 + TypeScript | SPA |
| **State** | Pinia | Client-side state |
| **UI primitives** | PrimeVue | Component library (themed via `primevue-theme.ts` token bridge) |
| **Routing** | Vue Router | Client-side routing |
| **Styling** | CSS custom properties | Theming (single palette, light/dark toggle) |
| **Database** | PostgreSQL 16 | Primary data store |
| **Cache/queue** | Redis 8 | SAQ broker, rate limiting |
| **Container** | Docker Compose | Local dev, production |
| **Orchestration** | Docker Compose + Fly.io | Fly.io deployment path for the Farna Control app and staging infrastructure; self-hosted deployments use Docker Compose or the native bundle |

## Key Components

### API Layer (`farna/api/`)

FastAPI application providing REST endpoints, WebSocket event streaming, and the Remote MCP server at `/mcp`. Implements the ViewModel pattern: every user action maps to a named command. Routes are thin: they validate input, resolve dependencies (auth, org context, PlanContext), and delegate to core engine services.

`POST /api/v1/determination/draft` returns an editable, read-only proposal contract (`proposal`) alongside the draft graph. The versioned `alpha.determination-proposal.v1` contract (`backend/src/farna/determination/models.py`) keeps observed facts separate from derived elements, records confidence and uncertainty, preserves evidence references and a complete source inventory, names unavailable evidence and unresolved assumptions, and records the determination attempt and review state. Its activation status is always `not_activated`: producing a proposal never publishes or executes a pipeline, so the endpoint's existing read-only semantics and audit event are unchanged.

`POST /api/v1/determination/review` records a reviewer's decision on such a proposal (`backend/src/farna/determination/review.py`). It accepts the proposal contract, a `decision` of `approve`, `reject` or `needs_review`, an optional reason, optional corrections to derived elements (`corrected_derived_elements` edits a derived element's statement and/or confidence, `removed_derived_element_ids` removes one), and optional `acknowledged_assumption_ids`. Reject requires a non-blank reason. Approval is refused (422) while any unresolved assumption has `low` or `unknown` confidence and is not acknowledged by id; every acknowledged id must belong to the proposal, and corrections may only name the proposal's derived elements (an observed fact or an unknown id is refused). Corrections are applied to a copy and the result is revalidated as a full `ProposalContract`, which is returned with its `review_state` set from the decision.

Review never activates a proposal: `activation_status` stays `not_activated`, no pipeline is created, no trigger is enabled and nothing is written to a connected tool; the response carries the reviewed contract plus the actor, timestamp and applied correction ids. The decision is recorded as one audit-chain event (`determination.proposal_review_decided`, resource type `determination_proposal`) carrying the decision, reason, acknowledged assumption ids, corrected and removed derived-element ids, `decided_at` and the actor, with the coarse `api_access_post` event from `audited()`. There is no review table and no migration: the audit event is the record of the decision (the reviewed proposal document itself is returned to the caller, not stored). The route reuses the `determination.scan` permission (operator scope) rather than adding a new permission key.

`POST /api/v1/determination/compare` compares a base proposal with a target proposal (`backend/src/farna/determination/comparison.py`). Each side supplies its `ProposalContract` plus the draft nodes and edges it was generated with, and `compare_proposals` (pure and deterministic) returns the versioned `alpha.determination-comparison.v1` result: added, removed and changed nodes (stable id = the draft node id) and edges (stable id = `source->target`), every changed property named with its base and target values, and each item's source side plus that side's provenance bundle (provenance kinds, evidence references, confidence, uncertainty). A changed item carries both sides' bundles, so observed/base content is never flattened into proposed/target content; each side summary also carries its proposal id, attempt id, review state, `activation_status` and unavailable evidence. Behaviour changes are reported only where the draft graph actually encodes them: an edge's `hitl_review` flag is the approval/HITL gate and a node's `node_type` is the automated (`agent`) versus manual (`manual`) distinction, so an added or removed approval gate, a removed HITL edge, a manual step added or removed, and an automated step replaced by (or promoted to) a manual one are explicit categories. Triggers are not represented by a proposal contract or by draft nodes and edges, so no trigger category exists, and nothing in the result predicts downstream impact. The route reuses `determination.scan`, takes no database session of its own, persists the comparison nowhere and activates nothing; it marks the request a no-op write so `audited()` does not add a success event for a read-only comparison (a failed attempt is still recorded).

`POST /api/v1/determination/rerun` reruns the determination against a prior attempt (`backend/src/farna/determination/rerun.py`). Proposals are never persisted, so the prior attempt reaches a rerun as client-supplied input (`prior_proposal`), exactly like the proposal passed to review; it is input and is never mutated. The route runs a fresh scan and inference, produces a NEW attempt id, and returns the `alpha.determination-rerun.v1` contract: the fresh proposal, both attempts' identity/confidence/uncertainty/provenance/unavailable evidence/source inventory, the corrections carried forward (the prior attempt's corrected and removed derived-element ids, re-applied to the fresh attempt by statement and recorded even when unmatched), the source-inventory differences (new, missing, newly available, newly unavailable, sample-count changes), and a per-inference classification of `retained`, `new`, `not_reproduced`, `removed`, `confidence_changed` or `evidence_changed`. A prior inference the fresh attempt does not reproduce is `not_reproduced` when the sampled inputs are unchanged and `removed` only when the inputs genuinely changed; the two are never conflated. Partial source availability or insufficient evidence is surfaced as `incomplete` (with the fresh attempt's `completed_with_gaps` status and explicit reasons), never presented as a confident full result, and a source the current scan no longer produces is reported as missing rather than dropped. Rerun is read-only - no activation, no publish, no external write, no proposal persistence - and follows the draft route's audit convention (coarse `audited()` event `determination_rerun_performed`, resource type `determination_attempt`) and the existing `determination.scan` permission. There is no rerun table and no migration.

Includes:
- CORS middleware (configurable via `CORS_ORIGINS`)
- Rate limiting middleware (Redis token bucket or in-memory fallback)
- OTel instrumentation middleware
- MCP server adapter (HTTP + SSE transport)

### Pipeline Engine (`farna/core/pipeline_engine/`)

Built on LangGraph's `StateGraph` with `dict[str, Any]` state. Each pipeline snapshot compiles to a StateGraph at run-start. Node types: `agent`, `sandbox_agent`, `manual` (human output), `composite` (expand-only), `router` (ordered JMESPath rules + `default`, lowers to the conditional-edge compile path, FAR-402 P1), `hitl` (human-in-the-loop gate that compiles to the existing synthetic-gate path, FAR-402 P1), `join` (fan-in for scatter/gather patterns), `dispatch` (fires a CI-runner operation through a connector binding, FAR-1141), `connector` (an API-authorable node type whose whole job is its `connector_binding`: the binding is routed to the bound connector by `make_connector_fn`, FAR-2089), and `licence_gate` (a deterministic, model-free gate that reads a manifest snapshot from the run input, evaluates it against the pipeline's collection-install baseline, and fails the run on a blocking licence/dependency verdict, FAR-2935). Edges carry HITL gate config, rejection routing, or a `loop`/`conditional`/`normal`/`reject` edge type; a `loop` edge also persists a nullable `max_iterations` cap and a `default_target` exit node id, both threaded through every graph serializer so a saved loop compiles with the same cap and exit the author set.

Key design:
- Compiled graphs cached by `(pipeline_id, snapshot_id, node_timeout_seconds, struct_hash)` with LRU eviction (see [Graph Cache Strategy](#graph-cache-strategy))
- `run_context` and `artifact` are sibling keys in state – context-setter-only write enforcement
- Human/manual nodes produce `interrupt()` in LangGraph
- `@cancellable_node` decorator wraps every node for graceful cancellation and per-node timeouts (`asyncio.wait_for`)
- Pipeline nesting max depth: 3 levels

#### Pipeline Executor Patterns

The `PipelineExecutor` (`backend/src/farna/core/pipeline_engine/executor.py`) orchestrates a single run end-to-end. It implements several cross-cutting patterns:

**Capacity Gates (admission control)**
- Per-pipeline: `max_concurrent_runs` counted over `running`/`claimed`/`unknown` runs (excludes `awaiting_human`/`hitl_parked`)
- Per-org sandbox: `sandbox_concurrency_limit` for `sandbox_agent` nodes
- Per-org run: `run_concurrency_limit` counted over active run statuses
- A capacity-deferred run stays `pending` with `pipeline_capacity` or `org_capacity_limited` marker and is re-dispatched when a slot frees
- Queued capacity rows are admitted in `(queue_priority, created_at, id)` order (0..9, lower runs sooner; default 5) and priority never bypasses the per-pipeline or org cap
- Reconciliation sweeps (cron) terminalize stale `running` runs and clear leaked slots

**Retry Policy (FAR-402 P5)**
- Pipeline-level `retry_policy` defines `max_retries` and `on` events: `stall`, `timeout`, `failure`, `check_failed`
- Per-node `retry` blocks override the pipeline default
- Retry re-executes the WHOLE run (fenced pending-reset + backoff + SAQ job re-dispatch)
- Over-budget guard refuses retry when the attempt already consumed the graph's node-budget allowance
- Never-retryable codes: script-mode terminal codes (side-effect safety), provider billing faults (401/402)
- Per-class execution cap: an error-code registry entry may carry `max_attempts`, the most executions of the run's graph that class may consume (first attempt included). Six classes are marked with a 2-attempt cap (i.e. one retry): `sandbox.no_output_json` (a no-output death is usually deterministic: measured at about 136.8 minutes across 5 attempts, about 27 minutes per attempt including provisioning, before the terminal failure, while one retry keeps recovery for a genuine provider hiccup), the transient infrastructure harness classes `harness.executor_failed`, `harness.dispatch_failed`, `harness.heartbeat_stale` and `harness.worker_lost`, and `agent.stall` (the stall failure class written by both the in-execute stalled outcome and the zombie watchdog kill; it stays registry non-retryable, and the cap bounds its re-dispatch through the executor retry-policy path and the watchdog retry path). The executor retry-policy path enforces the cap for every marked class (the in-execute transient requeue enforces it for `sandbox.no_output_json`); the worker handoff re-run gate enforces the `harness.worker_lost` cap; the heartbeat-stale slot-reconciliation reset enforces the `harness.heartbeat_stale` cap; the dispatcher-reconcile re-enqueue backstop enforces the cap for the row's recorded error class; and the watchdog retry path (`watchdog_retry._attempt_count_if_retryable`) enforces it for the kill's error code — `agent.stall` carries the cap, the other watchdog kill code `node.deadline_exceeded` carries none — with legacy spellings resolved through the registry aliases (shared rule `cron_helpers._spent_class_attempt_cap`). Direct terminalisation writers (for example the `harness.dispatch_failed` resets) grant no retry, so the cap does not apply to them

**Terminalization & Error Codes**
- Canonical dotted error codes (`agent.failed`, `node.timeout`, `node.deadline_exceeded`, `check.blocked`, `harness.idempotency_gate`, `sandbox.tier_refused`)
- Legacy aliases mapped via shared `map_legacy_code` table so dotted and legacy spellings behave identically
- Write-time canonicalization: every production writer persists the canonical dotted code into `runs.error_code` — the shared run-status write boundary (`update_run_status`, `transition_run`, `cancel_run`) plus `fail_run_terminal` canonicalise through the shared alias table, while the raw terminalizers and direct stamp writers emit canonical constants directly; the executor never stores a raw exception class name as the code (`DockerError` → `sandbox.spawn`, `SandboxNodeFailedError` → `sandbox.no_output_json`, an unclassified generic executor failure → `harness.executor_failed`) and the raw class name is retained in `runs.error_detail`. Status-named terminal markers with no dotted taxonomy entry (`budget_exceeded`, the cost/spend-ceiling reasons, `dual_write_failed`, `compensation_failed`) pass through unchanged
- Agent failure elevation (A1): self-reported agent failure elevates to `agent.failed` (feature-flagged)
- Session-lost classification: envelope retained text surfaces classified to provider codes (e.g., `model.insufficient_funds` for HTTP 402) rather than masked as retryable `sandbox.no_output_json`
- **Hard-stop terminal verdict (FAR-2888):** a `block` check or guardrail raises `CheckBlockedError` / `GuardrailBlockedError`, which the streaming exception wrapper maps to the committed terminal pair `check_failed` / `check.blocked` (legacy `check_blocked` rows still resolve to the same code). The graph ends there, so no downstream node runs. A pipeline that sets `run_context_defaults.terminal_verdict` (shape `{"node_id": "<graph node id>"}`, frozen onto the run's snapshot) has the engine publish the verdict itself once the terminal status has committed. For a gate that ends the graph, that is the ONE post-commit tail `_run_post_finalize_side_effects` (the same tail `execute()` and `resume()` converge on, after `finalize_cost` has committed); a node-conversion save that would strand the opt-in is refused with a 422 at save time; and a policy-gate pin-mismatch hard stop (a terminal `check_failed` / `check.blocked` run that returns from `execute()` / `resume()` before finalize) publishes from the entry point immediately after its own terminalizing transaction commits; and an ingestion-edge guardrail block (a payload refused at creation, which leaves the run terminal before dispatch so it never reaches the executor at all) publishes through `core/dispatch.py::dispatch_run`, the post-commit dispatch seam, with the same snapshot config and forced `state="failure"` semantics. The named node must be a `connector` node whose binding routes the `write` verb (validated with a 422 at pipeline create/update and on every graph write, including the node-conversion save, the MCP full-graph replacement, the MCP connector-bind path and the snapshot rollback); the engine reads the SNAPSHOT's graph and defaults, merges the run's committed `input_payload` into the binding's `data` with the connector-node rule, forces `state="failure"` and a `description` naming the gate (from `runs.error_detail`, sanitised and capped), and writes through a fresh connector hub. Failure-isolated: a missing hub, a bad config or a failed write is logged and never raises out of the publish path or changes the already-committed status; only `check.blocked` publishes. The pure rules (config resolution, payload build) live in `core/pipeline_engine/terminal_publisher.py`.

**Idempotency Gate (FAR-228)**
- Guard A (early skip): node output carries `output_json.idempotency_gate` → skip re-firing `agent_signal` triggers
- Guard B (retry suppression): run markers carry `delivery_done` → suppress transient node failure retry
- Fenced by claim token so a superseded executor cannot stamp a successor's run

See [Run admission and healing](#run-admission-and-healing-far-604) for capacity gate details and reconciliation sweeps.

#### Graph Cache Strategy

The `graph_cache` module (`backend/src/farna/core/pipeline_engine/graph_cache.py`) provides an in-memory LRU cache for compiled LangGraph `StateGraph` objects.

**Cache Key**
`(pipeline_id, snapshot_id, pipeline_node_timeout_seconds, graph_struct_hash)`

- `pipeline_id` + `snapshot_id`: identifies the frozen pipeline definition
- `pipeline_node_timeout_seconds`: the pipeline-level timeout is baked into every node with a null timeout; keying on it means a PATCH to `node_timeout_seconds` takes effect immediately
- `graph_struct_hash`: deterministic hash of the graph's port topology (FAR-416/F1) + pipeline retry policy + node-scoped check definitions (FAR-502); forces recompile when ports, node types, retry policy, or check definitions change

**Compilation Pipeline**
1. `_assemble_nodes`: builds raw node functions, computes DAG ancestor sets (FAR-795), wraps each with the retry/compensation wrapper (FAR-402 P5)
2. `_assemble_edges`: compiles edges via dispatch precedence (Router > HITL node > loop > LLM routing > conditional > normal), inserts HITL gate nodes, loop counter nodes, routers
3. Entry point: first node not in `target_ids` (no incoming forwarding edges)

**Eviction**
- True LRU via `OrderedDict` (max 256 entries)
- Per-key `threading.Lock` prevents double compilation if factory becomes async
- `evict(pipeline_id, snapshot_id)` removes all variants for a snapshot pair

**Cache-Consistent Derived Data**
- Port topology hash (`compute_port_topology_hash`) and check defs hash (`compute_check_defs_hash`) are pure functions of `graph_json` - identical for every compile of the same snapshot
- DAG ancestor sets (`_compute_dag_ancestor_ids`) derived from forwarding edges only (reject edges excluded)
- Node type map for HITL gate check path (source node's CONTRACT output, not merged state)

See `backend/src/farna/core/pipeline_engine/graph_cache.py` for implementation.

### Check Engine (`farna/core/check_engine/`)

Post-node automated quality checks. Runs before any HITL gate check on the same edge. Supports six check types (see `docs/checks.md` for the full contract, including which types are trustworthy for correctness claims):

| Type | Description |
|------|-------------|
| `model_judge` | LLM-as-judge – passes agent output to a model for scoring (soft signal only, never a correctness gate) |
| `regex` | Pattern match against output (shape only) |
| `json_schema` | Validate output against a JSON Schema (shape only) |
| `custom_function` | User-defined Python function or a built-in deterministic operator resolved by name (e.g. `set_relation`) |
| `guardrail` | Deterministic data-safety check on the input payload (not routed through `CheckEngine`) |
| `human_set` | Registered, versioned, human-authored assertion set (the trustworthy correctness path) |

Each check has a pass threshold and failure behavior: `warn` (soft – run continues), `escalate` (suspend the run for a human decision through the shared HITL escalation path), or `block` (hard – run fails at this node). Check results feed into the Feedback System.

**Reviewer Independence Note (FAR-2031):** `model_judge` checks may share a model backend with the node under evaluation – the `ModelBackendHub` decrypts credentials once per run and the same backend ID can be referenced by both the node and its check. This is acceptable because `model_judge` is explicitly a soft-signal check (default `failure_behaviour: "warn"`), the evaluated content is wrapped with a guard instruction and delimiters to prevent prompt injection, and `human_set` checks provide the trustworthy correctness path. For correctness-critical gates, use `human_set` checks.

### HITL Manager (`farna/core/hitl_manager/`)

Manages Human-in-the-Loop gates using LangGraph's `interrupt()`. Atomic claim semantics via `SELECT ... FOR UPDATE` on `hitl_claims` table. Claim tokens are opaque random strings (alpha) or short-lived JWTs (v1).

Features:
- `human_only` flag – blocks LLM approval via MCP; defaults to `true` (FAR-609) so every gate is human-only unless it explicitly opts out, and non-browser credentials cannot claim or decide such gates (REST claim route + MCP review_hitl claim both enforce it). Reject is not an agent escape hatch: it requires a claim token, and non-browser principals can no longer claim a default-human_only gate, so only a principal already holding a claim can reject; agent-only runs on default gates require browser-human intervention (intended policy)
- `required_team_id` – restricts claims to specific team members
- Claim expiry background job (default: 60s interval, Postgres advisory lock for single-worker execution)
- `manual` node type – same as HITL but human provides full output
- `hitl` node type (FAR-402 P1) – a draggable human-in-the-loop gate; compiles to the same synthetic-gate path as a legacy edge-level HITL gate. `manual` remains the non-gating human-output step.
- Review window (FAR-1257) and approaching-deadline warning (FAR-1270) – the effective window is resolved ONCE at gate fire (pipeline override > org default > `HITL_CLAIM_TTL_SECONDS` + `HITL_REVIEW_CANCEL_GRACE_SECONDS`, clamped to 60s..7d) and stamped as `hitl_claims.terminalize_at`; the dispatcher-reconcile terminalizer cancels the run at that deadline, and a fire-once `hitl_deadline_warning` cron emails the gate-fire recipients at the halfway lead so a human can act first. Both mechanisms are described under "Run admission and healing" below.

**Decision-payload contract (normative, FAR-541):** every resume decision is a dict `{"action": <verdict>, "review_id": <the identity it resolves>}` plus any per-action members (`output`, `modified_output`, `reason`, `notes`). `HITLManager._decide` is the single stamp authority: it stamps a payload that lacks `review_id` with the claim row's gate id and refuses (422) a payload stamped for a *different* gate; call-site stamps (API routes, MCP) remain because they feed the direct `executor.resume` injection that bypasses `_decide`. A decision is honored ONLY by the gate/node its stamp names: every consumer verifies the stamp against its own identity and fails closed on a missing/foreign stamp (re-interrupt, never resume):

| Writer | Stamp (`review_id`) | Consumer | Recognized actions |
|---|---|---|---|
| `POST /runs/{id}/hitl/{gate}/approve`, `/approve-with-modification`, `/reject`, `/deliver-manual`; MCP `review_hitl` | the gate id from the URL | `_hitl_review_resume_result` | `approved` (incl. `modified_output`), `rejected`, `deliver_manual` |
| `POST /runs/{id}/manual/{node}/submit` | the manual node's id | `_manual_node` | any dict payload stamped with this node's id completes the node (the documented writer is `manual_output` (+ `output`)) |
| `POST /runs/{id}/nodes/{node}/recover` (operator break-glass) | the run's pending claim row's gate id (node id for manual nodes; the guardrail gate id for conformance blocks); unstamped when no undecided row exists | `_manual_node` / `_handle_conformance_resume` | `skip`, `replay` |
| Conformance override via HITL API | the blocked node id or the block's guardrail gate id | `_handle_conformance_resume` | `approved`, `deliver_manual` (override); `rejected` fails closed |

Interrupt payloads carry the same identity: the gate node interrupts with its `review_id`, a manual node with `review_id: <node_id>`, a conformance block with the block's guardrail gate id. The executor keys the pending `hitl_claims` row on that `review_id` verbatim. The dispatcher reconcile resumes an `awaiting_human`/`claimed` run ONLY per this scoping matrix: claimed-undecided, skip (under the `uq_hitl_claims_run_gate` `UNIQUE (run_id, review_id)` constraint a claimed-undecided row and a committed decision for the same gate cannot coexist; crash recovery for claimed runs routes through the no-undecided-rows branch once the decision commits); unclaimed undecided row, conservative skip; no undecided rows, crash-recovery resume when the decision's stamp routes it to a consumer that accepts it. `hitl_review_*`/guardrail identities accept only the verdict actions; MANUAL-node identities also accept a committed `manual_output` with its `output` (legacy pre-stamping rows are stranded by design, at most the 2026-09-02 incident cohort; ops remedy is a manual DB stamp or ticket, no backfill migration). Recover-node refuses HITL gate targets (422), gate decisions must go through approve/reject; user node ids squatting the reserved `hitl_review_` prefix are rejected at graph-validation time.

**Gate coalescing (FAR-604 D4):** when a run reaches a HITL gate and an OPEN gate (undecided, same gate id) already covers the same work item on ANOTHER run of the pipeline, matched via the webhook coalesce key stamped on `runs.input_payload`, the gate is NOT raised twice. The gate revision (FAR-3694: the SHA-256 composite of `runs.input_hash` and a canonical governance-content fingerprint of the run's frozen snapshot — graph, agent/prompt/model/schema/connector pins, guardrails, policy gates, environment profile, config and autonomy levels; snapshot row id and version excluded, so two snapshot rows with identical governance content compare equal) is stamped at gate raise and compared by coalescing. If the revision is unchanged, the duplicate run is terminalized `failed`/`executor_superseded` and the existing gate decides for the work item (the model does not support multiple runs per gate, `uq_hitl_claims_run_gate`, so reuse means skipping the duplicate gate). If the revision changed, the old gate is auto-closed with a system-committed `rejected` decision (loudly audited as `hitl.gate_superseded`; a claimed gate is released from its claimant in the same write) and the old run, if parked, un-parks so the committed-decision resume machinery routes it through the gate's reject route when one is configured. With no reject route (and no explicit `on_reject: proceed`) the old run now ENDS `rejected` with `error_code=hitl.superseded` (FAR-1487, labelled "Superseded by a newer version" and never counted as a human reject), while the new run raises fresh.

### Connector Hub (`farna/connectors/`)

Abstraction over external tool integrations. Each connector has a concrete `ConnectorType` id (e.g. `github`, `shell`, `slack`); the table below groups them by family for readability. ConnectorInstance is a configured, authenticated binding. ConnectorHub decrypts credentials once at run-start into a run-scoped context object – credentials never enter LangGraph state, checkpoints, OTel spans, or logs.

| Connector | Family | Operations |
|-----------|------|------------|
| `FilesystemConnector` | `git-host` | read/write files, git commit/push |
| `GitHubConnector` | `git-host` | read/write via API, create PR |
| `GitLabConnector` | `git-host` | read/write via API, merge requests |
| `BitbucketConnector` | `git-host` | read/write via API |
| `GiteaConnector` | `git-host` | read/write via API |
| `AzureReposConnector` | `git-host` | read/write via API |
| `ShellConnector` | `shell` | run commands in a runtime-provider workspace |
| `SlackConnector` | `messaging` | send messages, search channels |
| `DiscordConnector` | `messaging` | send messages |
| `MicrosoftTeamsConnector` | `messaging` | send messages |
| `JiraConnector` | `issue-tracker` | create/search/update issues |
| `LinearConnector` | `issue-tracker` | create/search/update issues |
| `TrelloConnector` | `issue-tracker` | create/search/update cards |
| `AsanaConnector` | `issue-tracker` | create/search/update tasks |
| `MondayConnector` | `issue-tracker` | create/search/update items |
| `ShortcutConnector` | `issue-tracker` | create/search/update stories |
| `YouTrackConnector` | `issue-tracker` | create/search/update issues |
| `PlaneConnector` | `issue-tracker` | create/search/update work items |
| `NotionConnector` | `documentation` | read/write pages and databases |
| `ConfluenceConnector` | `documentation` | read/write pages |
| `DropboxPaperConnector` | `documentation` | read/write pages |
| `PagerDutyConnector` | `incident-management` | trigger/acknowledge/resolve incidents |
| `OpsgenieConnector` | `incident-management` | create/acknowledge/resolve alerts |
| `SentryConnector` | `error-tracking` | list/search issues, create events |
| `DatadogConnector` | `monitoring` | query metrics, create monitors |
| `GrafanaConnector` | `monitoring` | query dashboards and alerts |
| `SonarQubeConnector` | `monitoring` | query project quality gates |
| `SnykConnector` | `monitoring` | list vulnerabilities |
| `RestConnector` | `rest` | verb-agnostic HTTP read/write against a declared endpoint (see `docs/rest-connector.md`) |
| `N8NConnector` | `rest` | trigger n8n workflows |
| `JenkinsConnector` | `ci-cd` | trigger/query builds |
| `CircleCIConnector` | `ci-cd` | trigger/query pipelines |
| `BuildkiteConnector` | `ci-cd` | trigger/query builds |
| `AzurePipelinesConnector` | `ci-cd` | trigger/query pipelines |
| `TeamCityConnector` | `ci-cd` | trigger/query builds |
| `NpmConnector` | `package-manager` | query package metadata |
| `PyPIConnector` | `package-manager` | query package metadata |
| `OnePasswordConnector` | `secrets` | read secrets |
| `AzureKeyVaultConnector` | `secrets` | read secrets |
| `SharePointConnector` | `documentation` | read/write files and pages |
| `CodeClimateConnector` | `quality` | query code quality metrics |

There are 41 concrete connectors; the `ConnectorType` enum has 43 members, including the provider-dispatched `ci-runner` / `ticket-tracker` families and `custom`. See `farna/connectors/`.

#### SSRF-safe Outbound Egress Guard

The `ssrf` module (`backend/src/farna/core/ssrf.py`) provides the shared SSRF (Server-Side Request Forgery) protection for every outbound network hop in Farna Control. It is used by notification endpoints, SSO test connections, observability test paths, error forwarders, every `base_url`-bearing connector, and OpenAI-compatible model backends.

**Threat Model**
- Blocks private/link-local/cloud-metadata/CGNAT ranges via DNS resolution
- Loopback is blocked by default but allowlistable via `SSRF_ALLOW_PRIVATE_RANGES` (cluster-wide CIDR list)
- Link-local (`169.254.0.0/16`), multicast, CGNAT (`100.64.0.0/10`), benchmarking (`198.18.0.0/15`), current-network (`0.0.0.0/8`), and cloud-metadata endpoints (AWS IMDS `169.254.169.254`, Aliyun `100.100.100.200`, AWS IMDS IPv6 `fd00:ec2::254`) are **non-negotiable** - no allowlist can open them
- IPv6 site-local (`fec0::/10`) and multicast (`ff00::/8`) are also non-negotiable

**Two Validation Paths**
1. **Validate-then-connect** (`validate_outbound_url` / `validate_outbound_url_async`): resolves hostname, verifies all resolved addresses are non-internal, returns. Does NOT pin the address - a hostname under attacker DNS control can resolve to public at validation time and internal at connect time (DNS rebinding). This matches pre-existing connector/model-backend call sites.
2. **Pinned transport** (`pinned_async_client` / `pinned_async_client_sync`): resolves and validates once, then forces the TCP connection to the validated address set while keeping the **original hostname for TLS SNI and certificate verification**. This closes the DNS-rebinding window. Preferred for new call sites that own their client construction.

**Pinned Transport Behaviour**
- Pins the **full validated IP set** (not just `ips[0]`), fails over/round-robins across it on connect
- Re-resolves after `resolve_ttl_seconds` (default 300s, configurable via `SSRF_RESOLVE_TTL`) or when every pinned address fails to connect - self-heals decommissioned/stale IPs
- Re-resolved set containing a private/internal address is refused fail-closed
- Loudness guard (`PinDroppedError`) proves the pin backend was consulted; if httpcore stops routing the private `_pool._network_backend` attribute, the failure is loud, not silent

**Allowlist Semantics**
- `SSRF_ALLOW_PRIVATE_RANGES`: cluster-wide env var, comma-separated CIDRs (e.g., `127.0.0.0/8,::1/128` for dual-stack loopback)
- **Dual-stack loopback needs BOTH entries**: `localhost` resolves to `127.0.0.1` AND `::1`; validation fails closed if ANY resolved address is blocked
- Tenant-scoped `allow_networks` parameter layers on top of the global floor for a single connector/model backend
- The allowlist is consulted AFTER the non-negotiable floor - it can never weaken link-local/multicast/metadata blocks
- Model-backend save-time validation applies the operator-managed global policy to literal private targets; hostname DNS validation remains at runtime in the pinned client so save does not create a second, inconsistent resolver path
- Connector `allowed_hosts` is a hostname restriction only; it is distinct from the operator's private-IP CIDR authorization

**Proxy Trust**
- `SSRF_TRUST_PROXY` (default `false`): when `true`, honours `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` env vars
- Enabling proxy trust means the proxy re-resolves the target server-side; the pin map sees only the proxy host, so pinning is effectively bypassed
- Warning logged when proxy env vars are present and `trust_env=true`

**Known Residual Risks (FAR-526C)**
The `no-raw-httpx-client` semgrep rule forbids `httpx.AsyncClient`/`httpx.Client` construction outside `ssrf.py` and the REST connector's pinned transport seam. Explicitly OUT OF SCOPE (known residual):
- SDK-internal clients (`langchain_openai`, `anthropic`, `openai` SDKs) - mitigated by injecting pinned client where SDK supports it
- Core support modules building their own client (`core/notifier`, `core/error_tracking/**`, `core/watchdog/worker_liveness`, `core/reports/scheduler`) - multiple destination hosts, pending per-call-site pin
- `cli/apply` - sync executor, no sync pinned factory exists; target is single operator-configured `FARNA_CONTROL_URL`

**Configuration Reference** - see `docs/configuration-reference.md` "Outbound Egress Guard (SSRF)" for all environment variables.

#### Integration Validation Levels (FAR-935)

Every connector type and model backend provider resolves to a validation level: a four-tier classification of how thoroughly the integration has been tested:

| Level | Meaning |
|-------|---------|
| `unit-only` | Hand-written mocks / SDK patched; no real server contacted |
| `contract-recorded` | Replaying a recorded real interaction |
| `self-hosted-e2e` | Exercised against a real container-hosted server in CI |
| `canary-green` | Live call against the real vendor API succeeded recently |

The baseline (ceiling) for each integration type is defined in a static map in `core/validation_level.py`. The current level is written to the DB by the health/canary sweep (`core/connector_hub/health_sweep.py`), which mirrors the `last_health_check_at` pattern: a successful canary writes the baseline level, while a failed canary degrades the level one step below. The level is surfaced on `get_integration_status` (MCP tool), the connectors REST API, and the model-backends REST API.

### Model Backend Hub (`farna/model_backends/`)

Registered LLM provider wrappers. Agent definitions bind to a model backend at pipeline-save time; `model_id` is resolved from `PipelineSnapshot.model_backend_pins_json` at run time – not the live entity – ensuring consistency across pauses/resumes.

Model backends stay first-class for Runner nodes too (ADR 029): D6 (FAR-592) ships per-agent runner bindings, which resolve the referenced Model Backend at provision time and keep its value host-side in the egress broker behind the per-run token (`FARNA_CONTROL_EGRESS_BROKER_TOKEN`) — never in the workspace env, mounted files or visible configuration. The container's OpenCode config points its provider at the control-plane broker proxy with the opaque token; the broker verifies the token and injects the provider credential on the outbound request (see Per-agent runner bindings below).

| Provider | Status |
|----------|--------|
| Anthropic Claude | Alpha |
| OpenAI GPT | Alpha |
| Azure OpenAI | V1 |
| Bedrock | V1 |
| Ollama | V1 |
| DeepSeek | V1 |
| Gemini | V1 |
| Grok | V1 |
| Groq | V1 |
| Mistral | V1 |
| Cohere | V1 |
| Vertex AI | V1 |
| Together AI | V1 |
| OpenRouter | V1 |
| Perplexity | V1 |
| Fireworks | V1 |
| Ai21 | V1 |
| Qwen | V1 |
| WatsonX | V1 |
| vLLM | V1 |
| TGI | V1 |
| LLamaCpp | V1 |
| LM Studio | V1 |
| LocalAI | V1 |
| Jan | V1 |
| OpenCode | V1 |
| *(26 production providers plus the `stub` test double (27 directories); see `farna/model_backends/`)* | |

### Trigger Engine (`farna/core/trigger_engine/`)

Accepts manual, webhook, cron, polling, and agent_signal trigger types. Creates Run records and initiates pipeline execution. Webhook flood protection via Postgres `SELECT ... FOR UPDATE SKIP LOCKED`. Payload deduplication via `webhook_dedup_hashes` table with configurable window.

### Audit Logger (`farna/core/audit_logger/`)

Immutable event recording for all state-changing actions. Written in alpha; viewer/export is team-gated. All events carry `organisation_id`, `actor_id`, `action`, `resource_type`, `resource_id`, and `timestamp`. An export can be emitted as **offline-verifiable evidence**: an Ed25519-signed canonical manifest over the exported files and the re-derived chain result, publishable with the org's verification key and checkable with only the artifact + key; see [`docs/offline-verifiable-evidence.md`](offline-verifiable-evidence.md). Chain continuity is evaluated by one server-side evaluator (`continuity.py::evaluate_chain_continuity`): `GET /api/v1/admin/audit/verify` includes its `verified` / `lapse_detected` / `broken_chain` / `unverified` status and timestamps (`last_verified_at` is null while `unverified`; retry exhaustion under changing concurrent-snapshot observations is `unverified`, never `broken_chain`, while an identical head/count mismatch across fresh retries remains `broken_chain` only for an untruncated chain (a truncated chain is `unverified`)), the `/admin/audit` page renders a persistent chain-health block and distinguishes an inconclusive verify result from a broken chain, the `dispatcher_reconcile` sweep discovers organisations with chain heads or audit events, alerts once per incident through the Notifier (`audit_chain_lapse`) and clears open alert state only on a `verified` result, and the compliance evidence index carries the continuity status plus an explicit `continuity_gap` marker on the `audit_chain` artifact.

### Compliance Control Mapping (`farna/compliance/`)

Maps Farna Control's controls and evidence to the frameworks buyers actually test - SOC 2 Trust Services Criteria (CC6, CC7, CC8 plus the evidence layer), ISO/IEC 42001 clauses touching change approval, oversight and traceability, and the EU AI Act obligations that apply to a system changing software under human oversight. The mapping content is versioned YAML shipped in the product (`backend/src/farna/compliance/mappings/`, `pack_version` + a deterministic content hash), not a website document, so it moves with the release it describes. Coverage is attributed per row and per framework (`satisfied` / `supported` / `customer-responsibility` / `gap`) and every row states the provenance of its evidence (`observed` / `derived` / `customer-supplied`); the loader rejects a pack that claims everything, presents a customer control as Farna Control's, or drops a required SOC 2 clause.

`GET /api/v1/compliance/evidence-index` (permission `compliance.evidence_index.read`, admin) generates the per-instance evidence index: the audit chain, run snapshots, HITL decisions (including human-only approvals), check results, autonomy promotions and demotions, the signed release evidence packs, the release SBOM and the build identity - each keyed to the mapping rows it satisfies, each with its identifiers, location and provenance. A mapped artifact with no records is reported `absent` with a reason and named in `missing_artifact_types`; it is never omitted. The index records the pack version and content hash that produced it. See [`docs/security/compliance-control-mapping.md`](security/compliance-control-mapping.md).

### Notification System (`farna/core/notifier/`)

Push notifications (WebSocket events) and outbound webhooks. Per-endpoint HMAC-signed delivery with 3 retries and dead-letter logging. Endpoints auto-disable after repeated failures. Team-scoped notification endpoints.

### Runtime Provider Hub (`farna/core/runtime_provider/`)

Agent execution environments for the Runner tier (ADR 029: Agent Execution Tiers + the Bundled Runner). Farna Control has exactly two node execution mechanisms: the **Inline Prompt** (`node_type: agent`), an in-process model call in the SAQ worker resolved through the Model Backend Hub with no isolation, and the **Runner** (`node_type: sandbox_agent`), where the agent runtime executes inside a provisioned workspace (provision -> execute -> collect structured output). The RuntimeProvider ABC (parallel to ConnectorHub/ModelBackendHub) resolves the EnvironmentProfile for a Runner dispatch deterministically (delivered by D2): an explicit `provider_hint` or `provider_type` match wins, and anything unresolvable raises `ProviderNotConfiguredError` naming the env var that would register the provider; there is no silent fallback. Providers: `local` (always registered, host processes; its provider-neutral `workspace_metadata` is ignored), `e2b` (registered when an E2B API key is configured via `FARNA_CONTROL_E2B_API_KEY` or the runtime-config override AND the E2B provider module imports; metadata maps to E2B sandbox metadata), `runner_docker` (registered when a Docker endpoint (`FARNA_CONTROL_DOCKER_HOST`/`DOCKER_HOST`) is configured, passes the FAR-1038 TLS gate AND the Docker provider module imports — an unusable endpoint stays unregistered with remediation; an unrelated `FARNA_CONTROL_RUNNER_*` variable never registers it, FAR-996; `docker` and legacy `local_docker` are explicit aliases of the same Docker tier), and `kubernetes` (alias `k8s`; registered when `FARNA_CONTROL_KUBERNETES_ENABLED` is a non-falsy value AND the `kubernetes-asyncio` SDK imports AND the Kubernetes provider module imports; workspace pods run in `FARNA_CONTROL_KUBERNETES_NAMESPACE`, default `modulo`, under ServiceAccount `FARNA_CONTROL_KUBERNETES_SERVICE_ACCOUNT`, default `default`). Runners come in three packagings of the same tier: **Bundled Runner (Docker)** (the `runner_docker` provider ships with D2; D4 completes it with the first-party runner image and the compose overlay behind a filtered socket-proxy), **remote Docker** (the same provider pointed at a remote engine via `FARNA_CONTROL_DOCKER_HOST`), and **External Runner (E2B)** (the operator's own E2B account via `AsyncSandbox.create`), plus the bare `local` provider tier, counted by the capacity gate alongside Docker. Hubs are fresh per `build_hub()` factory call (no singleton) and provider-owned clients are released via `aclose()`. D2 removed the unused WorkspaceLease scaffolding, including its API reader (FAR-587): workspace state lives in `runs.sandbox_dispatch_state`, and `GET /runs/{run_id}/workspace-lease` answers a deliberate 410. D8 replaced the dispatch-time capacity check with an atomic advisory-locked gate accounting Runner capacity by run dispatch-state, behind the default-OFF `RUNNER_CAPACITY_GATE_ENABLED` rollout flag (see [Runner capacity gate](#runner-capacity-gate-far-594-d8)).

**Per-node EnvironmentProfile binding and composite scope.** A `sandbox_agent` node may declare an optional `environment_profile_id`, and a `composite` node may declare one as a runner scope for the sandbox leaves inside its expanded sub-pipeline (composite template sub-nodes may also declare their own). Nested expansion resolves the effective runner with nearest-enclosing precedence — leaf node, nearest enclosing composite, each outer composite, then the pipeline snapshot default — and uses the legacy default route only when no binding exists at any level. At snapshot mint every expanded sandbox leaf is pinned explicitly in `pipeline_snapshots.environment_profile_pins_json` (effective profile id or null, scope source, and a canonical SHA-256 runtime digest over the profile's execution-relevant fields) and stamped with the server-only `_resolved_environment_profile_id`; old snapshots keep NULL pins and legacy semantics. A declared binding that is missing, soft-deleted, foreign-organisation, team-invisible, capability-incompatible or wall-clock-incompatible fails closed with typed errors (`node_environment_profile_invalid`, `pipeline_environment_profile_invalid`) at save, template save, workflow/collection import, snapshot mint and dispatch, and a profile changed after mint fails dispatch with `environment_profile_pin_mismatch`; an unbound NULL keeps the legacy route. Node acceptance and pin writing are gated by the default-off Community flag `node_environment_profile_binding` (flag-off rejects non-null node/composite bindings; rollback requires draining runs with non-default pins before downgrading workers). Housekeeping unused-profile scans, profile delete/soft-delete and team visibility/owner guards cover live pipeline graph nodes, composite template sub-graphs and snapshot pins.

**Snapshot agent version pinning and pinned materialisation.** A `sandbox_agent` node may declare an optional exact `agent_version_id` pin for a published `harness` agent version, and an inline `agent` node may pin a published `inline_llm` version; there is no runtime "latest" resolution and a pin is only accepted when the version kind matches the node type and any bound `agent_id` matches the version's agent. At snapshot mint each pinned node resolves its immutable `agent_versions` row, validates it is published, copies the frozen inline fields (prompt template, model backend, commands, token budget, parameter schema, schema pins, schema profile) and harness model class onto the snapshot node, and validates harness/required capabilities against the node's effective environment profile. A harness version's harness target must be a supported `farna-bootstrapper` target (first target `opencodev1`) and its model class resolves through the existing ADR 037 model-class registry path at publish/core validation, graph save and snapshot mint, failing closed with typed errors (`agent_version_harness_unsupported`, `agent_version_capability_mismatch`, `agent_version_model_class_unresolved`) naming the node and effective profile; missing or unknown classes and missing registries are refused before dispatch, with no fallback to another harness, image or profile. The node's effective EnvironmentProfile must advertise the `harness:<target>` token plus the version's resolver-merged required capabilities (`resolved_json.requiredEnvironmentCapabilities` when present, the version column as legacy fallback); EnvironmentProfile capability tokens are bounded and `harness:<target>` tokens must name a supported target; the seeded Bundled Runner (Docker) and Kubernetes Runner profiles advertise `harness:opencodev1` and `bootstrapper:farna-bootstrapper`, and migration `0404_bundled_runner_capabilities` backfills those tokens into existing live seeded rows while preserving operator-configured tokens. The mint writes the normalised `snapshot_agent_pins` table (snapshot FK CASCADE, `agent_version` FK RESTRICT, org-scoped with RLS; migration `0393_snapshot_agent_pins`) plus the `pipeline_snapshots.agent_pins_json` summary carrying the node id, agent and version ids/version number, `resolved_digest`, `bundle_digest`, parent version id, harness, model class and resolved model, bootstrapper version requirement, snippet version ids/digests, file digests, MCP ids/tools hashes, required capabilities and the node addendum override hash; `prompt_pins`, `schema_pins` and `model_backend_pins` are extended for versioned nodes. Pinned materialisation reads only the frozen version row and stored bundle digest (never the live Agent row, live snippets or a regenerated bundle); legacy unversioned nodes and old snapshots keep their previous path with NULL `agent_pins_json` and no pin rows. Snapshot clones copy the pins and rollback strips the server-only `_resolved_agent_version_id` stamp, and the `agent_version` RESTRICT FK plus published-version immutability keep a pinned version replayable after live edits or deletion of live Agent state.

**Run-scoped agent bundle endpoint and dedicated fetch grant (FAR-3521).** `GET /api/v1/agent-versions/{version_id}/bundle` serves the exact immutable `bundle_text` bytes stored on a published `agent_versions` row; it never resolves `latest`, never regenerates bytes and returns no secret references or values. The endpoint accepts ONLY a dedicated per-attempt agent bundle-fetch credential (`abg_` token) stored in `agent_bundle_grants` (migration `0394_agent_bundle_grants`, org-scoped with RLS): the table binds `(organisation_id, run_id, snapshot_id, node_id, attempt_id, agent_version_id, bundle_digest, audience)` and stores only a lookup prefix plus SHA-256 hash. Every request is re-validated against the live run status, the active dispatch attempt marker, the live `snapshot_agent_pins` row (matching version and `bundle_digest`) and the published version's stored bytes; draft, archived, foreign, wrong-run/node/attempt/version and digest-mismatched requests are refused. At node dispatch a pinned agent version mints one grant through `CredentialIssuer` fail-closed (no fallback, no refresh), TTL bounded by node timeout and remaining run budget, and runs an isolated bootstrap fetch subprocess that alone receives the reserved `FARNA_CONTROL_URL` and `FARNA_CONTROL_AGENT_BUNDLE_TOKEN` env vars; the harness command env excludes the token, URL and fetch-only variables and receives only the non-secret staged bundle path (`FARNA_CONTROL_AGENT_BUNDLE_PATH`). The runner-reachable control URL resolves from operator configuration `FARNA_CONTROL_AGENT_BUNDLE_CONTROL_URL` (falling back to `FARNA_CONTROL_EGRESS_BROKER_URL`, then `FARNA_CONTROL_PUBLIC_URL`) and is resolved per provider: Docker rewrites loopback to `host.docker.internal`, local allows loopback, and E2B/Kubernetes require a non-loopback public or private service URL. Grants are revoked on node completion, attempt end, run cancellation (in the cancel transaction) and finalisation, plus the compensating sweep wired into the dispatcher reconcile tick. Generic org API keys, runner-role keys, run-scoped runner keys and JWTs are explicitly refused (403). Mint, fetch and denial audits carry ids and digests only, never token values.

**Runner bootstrap wrapper, pinned images and typed bootstrap errors (FAR-3522).** A pinned `harness` agent node executes through the runner-side bootstrap wrapper (`backend/src/farna/core/bundled_runner/runner_wrapper.py`, installed at `/usr/local/bin/farna-runner-wrapper` in the first-party image): the runner writes the bootstrap manifest (`agent_version_id`, expected `bundle_digest`, harness target, persona, resolved model, prompt path, source) and command file, then invokes the wrapper for both the Bundled Runner and E2B/Kubernetes/local sandbox paths. The wrapper verifies the isolated-fetch staged bundle bytes against the pinned digest, materialises the `.farna` source into a run-scoped profile directory, runs the pinned bootstrapper (`generate --source local --persona <id>`), records provenance (`agent_version_id`, `bundle_digest`, source kind, bootstrapper version, harness target, lock digest, outcome), strips every fetch-only environment variable, and starts the harness with `OPENCODE_CONFIG` / `OPENCODE_CONFIG_DIR` pointing at the generated profile. Wrapper failures write a typed `bootstrap-error.json` envelope (`bootstrap.manifest_invalid`, `bootstrap.digest_mismatch`, `bootstrap.runtime_missing`, `bootstrap.version_incompatible`, `bootstrap.compile_failed`, `bootstrap.path_collision`, `agent_bundle.*`, ...) and never fabricate `output.json`; the engine consumes the envelope and maps the orchestration codes to canonical run error codes (`agent_bundle.digest_mismatch`, `bootstrap.runtime_missing`, `bootstrap.digest_mismatch`, ...), with bootstrap auth/integrity failures non-retryable by policy. The first-party `runner-opencode` image pins Node 22.22.0 by tarball SHA-256 (x64 and arm64), the remote-source-capable `farna-bootstrapper` by source-archive SHA-256/commit (built at image build time, pruned to production deps; no runtime npm), and the wrapper executable; dispatch runs a runtime preflight in the workspace and fails closed with `bootstrap.runtime_missing` when a BYO image lacks the wrapper, bootstrapper or Node. `farna-runner-wrapper --preflight` reports wrapper/bootstrapper presence, version compatibility, supported targets and control-URL configuration. The image smoke contract (`scripts/smoke_runner_wrapper_image.sh`, CI job `image-smoke` in `runner-ci-harness.yml`) covers local-source generate/check, loopback remote-source generate, digest tamper, auth refusal, wrapper token isolation/provenance, missing-runtime failure and no-token log scanning. The Farna Control OpenCode E2B template carries the same pinned Node/bootstrapper/wrapper runtime contract (template source in `Repos/devtools/e2b-templates/opencode`; rebuilt through the E2B template rebuild workflow).

**Run detail and evidence provenance for Farna Agent pins (FAR-3530).** A run whose frozen snapshot carries agent pins exposes `RunResponse.agent_provenance` on run detail with three separate blocks so a consumer can never collapse a provenance class: `pins` are derived snapshot facts read from `agent_pins_json` and `environment_profile_pins_json` (node id, agent id/name, exact agent version id/version_no, parent version id, `kind`, `harness`, model class/id, `bootstrap_version_requirement` and `bootstrap_target`, `resolved_digest`, `bundle_digest`, capabilities, snippet/file/MCP pin summaries and the effective environment profile id/scope/runtime digest); `observed` holds facts Farna Control records (run status, run error code, a typed bootstrap failure code with its derived stage — `agent_bundle.*` and fetch-side `bootstrap.*` config codes are the `fetch` stage, remaining `bootstrap.*` codes are the `bootstrap` stage — and per-node runner exit codes read from stored node telemetry); `reported` holds the agent's own `output.json` status/summary/PR URL with `author: agent` and is never styled as observed. The pin models are an explicit typed allowlist, so secret references, vault key names, values and tokens can never enter the response; the block is `null` for runs whose snapshot has no agent pins. The signed single-run evidence pack's `run-record.json` embeds the same `agent_provenance` derived pins and run-level observed facts (run status, error code and bootstrap failure; the evidence path loads neither node telemetry nor outputs, so `exit_codes` and `reported.outputs` are empty there, and the `agent_provenance` block is omitted when the run has no pins) and canonicalises bootstrap-domain run error codes through the same bootstrap-aware mapping while keeping legacy and unmapped non-bootstrap codes verbatim; the record verifies offline through the existing manifest signature and file-digest checks. The run detail `RunAgentProvenance` card renders the three classes with distinct provenance badges, links to the viewer-permitted Agent Version read view (`/agents/:id/version?version=<agent_version_id>`, `agent.list`) when the caller holds that permission, shows the exact pinned version id and digests, shows typed bootstrap/mismatch failure codes and stages, and surfaces observed/reported empty states; agent-reported status, summary and PR URL are secret-masked before slicing. The read view reads the version through the existing viewer-level `GET /api/v1/agents/{agent_id}/versions/{version_id}` (the same masked agent-version read used by agent management) and renders only its immutable metadata fields (exact version id/version_no, status, kind, harness, model class, parent version, resolved/bundle digests, required capabilities and published time). The release-evidence collector hashes the same pinned run-record bytes (including `agent_provenance`) as the signed pack's `run-record.json`. The contract is exercised by `tests/unit/core/test_run_agent_provenance.py`, `tests/unit/api/test_runs_agent_provenance.py`, `tests/unit/api/test_agent_version_read_endpoint.py`, `tests/integration/test_run_agent_provenance_e2e.py`, `tests/unit/core/release_evidence/test_collect.py`, `frontend/src/__tests__/RunAgentProvenance.spec.ts`, `frontend/src/__tests__/RunDetailAgentProvenance.spec.ts`, `frontend/src/__tests__/AgentVersionView.spec.ts` and `frontend/tests/e2e/run-detail-agent-provenance.spec.ts`.

**Per-run governance posture (FAR-1706).** The run-detail endpoint, MCP `get_run_status` and the signed evidence-pack run record expose a read-time `governance_posture` record composed by one shared module (`backend/src/farna/core/governance_posture.py`) from the frozen records the run read contract already carries: the serialized snapshot-pin provenance (`agent_provenance`, derived from `agent_pins_json` and `environment_profile_pins_json`) and the rendered immutable binding snapshot (`binding_snapshot`). Nothing is persisted: no table, write path or migration. The record is `{schema_version, run_id, ...}` with each fact as its own `ProvenanceRecord` (observed / derived with a named method / reported with an author / unavailable with a reason) so no aggregate projection collapses a class and a filter compares the per-fact typed fields directly. `credential_scope` exposes the frozen agent connector grants and bound connector surfaces (registry-gated agents carry no grant), `run_scope` exposes the granted connector types, bound connector instance ids and registry-gated agent ids, `launched_config_verification` records the frozen snapshot pins plus the binding snapshot identity and checks whether the pins and frozen agent surfaces agree (states `consistent` / `mismatch` / `unverifiable` — never a fabricated verified state), and `egress_posture` resolves the frozen environment profile network policy and runtime tier through the canonical FAR-1690 typed `EgressPosture` resolver, stating explicitly that node-level egress overrides are not part of the binding snapshot. `requested_target` is `unavailable` because ADR 055 defines no `authorized_targets` run-fact on this release, and `node_start_conformance_revalidation` is `unavailable` because node-start conformance re-validation writes run-scoped `guardrail.conformance_blocked_midrun` / `guardrail.conformance_warned_midrun` audit events and records no outcome on the run-record read contract. The same composer feeds `RunResponse.governance_posture` (`GET /api/v1/runs/{run_id}`), the MCP `get_run_status` response and the signed evidence pack `run-record.json`; a frozen-record read failure on the MCP read degrades the source-dependent fields to unavailable with a distinct read-failure reason. Run detail (`RunDetailView.vue`) renders the record with each field line, provenance badge and method/reason qualifier; creation responses carry a null `governance_posture` like `binding_snapshot`. The contract is exercised by `backend/tests/unit/core/test_governance_posture.py`, `backend/tests/unit/api/test_runs_agent_provenance.py`, `backend/tests/unit/api/test_runs_endpoint.py`, `backend/tests/unit/api/test_mcp_run_status_detail.py`, `backend/tests/unit/mcp/test_mcp_governance_posture.py`, `backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py`, `frontend/src/__tests__/RunGovernancePosture.spec.ts` and `frontend/src/__tests__/RunDetailGovernancePosture.spec.ts`.

E2B direct-path inventory, sanctioned-site list, and the rewire plan that moved every E2B dispatch onto the RuntimeProvider ABC (FAR-1050 deliverable 1). The `FARNA_CONTROL_E2B_VIA_PROVIDER` flag the plan originally gated on was **retired by slice R6 (PR #1033)**: the provider path is now unconditional, and `via_provider` survives only as a historical attribution field on the dispatch marker and node telemetry: [`docs/design/e2b-provider-conformance-rewire.md`](design/e2b-provider-conformance-rewire.md).

#### Bundled Runner (Docker) packaging (D4, FAR-590)

The Bundled Runner is the self-hosted default Runner packaging: a first-party `ghcr.io/farnalabs/farna-control/runner-opencode` image (`deploy/docker/runner-opencode.Dockerfile` – digest-pinned base, version-pinned opencode via the `OPENCODE_VERSION` build arg, non-root `runner` uid 1001, tini PID 1) executed as a hardened workspace container on the deployment's own Docker engine.

- **Dispatch adapter (`farna/core/bundled_runner/runner_dispatch.py`)** – the sandbox_agent dispatch branches on the node's effective profile's provider type (the per-node pin or the same-org-enforced pipeline snapshot default, consumed at dispatch). `runner_docker` routes through a per-dispatch `build_hub()`-resolved Docker provider with both `sandbox_mode` values supported; the E2B path is untouched and gains a LOUD dispatch-time timeout validation (GraphValidator parity at <=3300, no silent clamp). The D4 upgrade rule: pipeline-level refs to providers that were never dispatch-relevant (`local`, legacy-inert `local_docker`) raise a typed `SandboxDispatchUnboundError` at dispatch instead of silently activating old bindings.
- **Streaming exec primitive** – the RuntimeProvider ABC gains `exec_command_stream` (async decoded chunks + a kill handle, `ExecProcess`) alongside the collect-then-return `exec_command`. Script-mode's live-log drain and stall/no-output detection work on Docker exactly as on E2B; an engine/proxy drop mid-stream surfaces as a stream ERROR – the dispatch classifies it retryable and a zero exit code is NEVER fabricated. A stall (no output within the stall window) or a total timeout fires the kill handle.
- **Workspace hardening (at provision)** – non-root user (uid 1001 on first-party images), read-only rootfs + tmpfs `workdir`/`/tmp` (512m/128m; on a host-backed run the `workdir` tmpfs is the private per-run control directory, mode `0700`, and the selected host folder is bind-mounted at `/workspace`), dropped capabilities + `no-new-privileges`, 1.0 CPU / 1 GiB, a dedicated job network (never the compose/backend network): the internal `farna-runner-mediated` network by default, or `modulo-runner-workspace` only with `FARNA_CONTROL_EGRESS_MEDIATION=unmediated`; per-profile `none` egress opt-in; and provider-neutral `workspace_metadata` mapped to container Labels: `modulo.run.id`, `modulo.org.id`, `modulo.node.id`, plus the machine deployment-identity label (`modulo.machine.id`, from `FARNA_CONTROL_RUNNER_MACHINE_ID` with a hostname fallback) and a creation-marker label.
- **Compose overlay (`deploy/compose/runner.yml`)** – opt-in via the `runner` compose profile. It adds a digest-pinned **filtered socket proxy** (the linuxserver/socket-proxy class; per-category allowlist derived mechanically from the backend's real Docker API surface – containers list/create/start/stop/remove + inspect + exec-create, exec-start/inspect, images inspect/list/create, ping/version/info; no networks endpoints, the workspace network is compose-defined) as the DEFAULT Docker endpoint via `FARNA_CONTROL_DOCKER_HOST`, runs the egress mediator on the same backend image with the same `FERNET_KEY`, and declares both the internal `farna-runner-mediated` network (the default mediated job network) and the `modulo-runner-workspace` bridge (the explicit unmediated opt-out), with explicit engine-side names and holder/mediator service references because compose does not create unreferenced networks. The app and workers use the Docker-specific `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER=http://backend:8000` (all-in-one: `http://farna-control:80`, through nginx because uvicorn's 8000 is loopback-only), while the mediator sets the global `FARNA_CONTROL_EGRESS_BROKER_URL` to the same origin and reaches it on the private `farna-egress-control` network (attached to the mediator and the app broker, not the compose default network). E2B/Kubernetes sandboxes keep the provider-agnostic explicit/public URL. Mediated workspaces never join the compose network, so they cannot reach the proxy endpoint or backend directly; the proxy and mediator publish no host ports, and the mediator's private-origin exemption is limited to plain-HTTP `POST` requests under `/api/v1/egress/broker/<run_id>/proxy/` and the pinned `GET /api/v1/agent-versions/<uuid>/bundle` fetch. Full posture + residual exposure: [`docs/security/bundled-runner-trust-boundary.md`](security/bundled-runner-trust-boundary.md); setup: [`docs/security/bundled-runner-operator-guide.md`](security/bundled-runner-operator-guide.md).
- **Native launcher and the runner networks (FAR-3050, FAR-3369)** – a compose install gets `modulo-runner-workspace` and the internal `farna-runner-mediated` network from the overlay, but the desktop/native launcher owns its Docker engine directly, so the launcher ensures both at boot: it inspects the engine and creates the bridge/internal network only when genuinely absent (typed `networks` API, idempotent, `present` is a no-op, a 409 create race re-inspects and counts as present only with the required shape), and a create the engine rejects is reported. For the mediated network the engine inspect must report `Internal: true`; a same-named non-internal network is reported `misconfigured`, never treated as success. It also registers a host-side `python -m farna.core.egress_mediator` child bound to the internal network's bridge gateway (the native path has no compose mediator service), sets the mediator URL and Docker broker origin for its API/workers/mediator, and `farna-control doctor` checks that mediator's `/health` while the launcher is running. It never fails the boot – a missing/stopped engine is `not_applicable`/`unreachable`, which is logged and reported by `farna-control doctor` (`runner-network`), where a REACHABLE engine with a missing or non-internal required network FAILS the check. An endpoint that refuses `/networks/*` (the filtered socket proxy) is reported as `unreachable`, never treated as "absent", so the ensure can never try to manage networks through a proxy that denies them.
- **Orphan reconciler (`runner_reconciler.py`, system cron every 5 min)** – leak repair without WorkspaceLease: lists labelled workspace containers (machine-scoped by the deployment-identity label), cross-references active runs (fail-safe: ANY cross-reference error aborts the sweep destroying nothing and emits `runner.reconciler.sweep_aborted`), destroys orphans older than the 5-min grace period with a destroy-path false-positive re-check (`runner.reconciler.suspected_false_positive` is the D4 rollback signal), applies the 24h max-lifetime backstop regardless of run state (`runner.workspace.reclaimed_max_lifetime`), and runs in a LOG-ONLY soak mode until `RUNNER_RECONCILER_DESTROY_ENABLED=true`. Liveness rides the shared sweep-stats contract (`saq:cron:stats:runner_workspace_reconcile`), surfaced as the advisory `runner_workspace_reconcile` check on `/healthz/ready`.
- **Seeded Environment Profiles "Bundled Runner (Docker)" and "Kubernetes Runner"** – provider-conditional seeding: `farna/db/seed.py` asks the shared registration gate `configured_runner_providers()` (the same predicates `build_hub` uses) and seeds a profile only for a provider that actually registered (including provider-module importability) — "Bundled Runner (Docker)" (`provider_type` `runner_docker`) when a Docker endpoint is configured, passes the FAR-1038 TLS gate and the Docker provider module imports, and "Kubernetes Runner" (`provider_type` `kubernetes`) when `FARNA_CONTROL_KUBERNETES_ENABLED` is enabling, the `kubernetes-asyncio` SDK imports and the Kubernetes provider module imports. E2B registers with no shipped profile (profile-less default route), seeds no profile (it needs none) and logs no skip warning; an install with no registered runner provider (a default fresh install with no configured engine) seeds no profile and logs a skip warning naming the remediation (the missing configuration, Docker TLS remediation, unimportable provider dependency, or missing Kubernetes SDK) — the gate includes each provider module's importability, so an enabled provider whose module fails to import is treated as unregistered. Seeding is idempotent per provider at org-creation (and the first tenant org's API-boot re-seed), so an existing live row of that provider is kept and never rewritten, and a template change surfaces as drift. Each seeded profile pins its provider type, the release-baked digest constant (`farna/db/bundled_runner_template.py`; the committed default is the all-zero placeholder, and `release-unified.yml` rewrites it in the CI checkout to the published `runner-opencode` manifest digest before the all-in-one/backend images are built, gated by `scripts/check_released_runner_image_ref.py`), the shared hardening/timeout preset and its provider's own shipped `config_json` (`template` identifier `bundled-runner-docker` for Docker, `kubernetes-runner` for Kubernetes — so existing seeded Docker rows do not drift on upgrade; the Docker config carries the dedicated workspace bridge network, the Kubernetes config omits it because Kubernetes pods run in the cluster namespace); `persistence_policy` is LOCKED to `ephemeral` for `runner_docker` (CRUD validator rejects `retained`/`cache`, dispatch re-checks) and the Kubernetes Runner template also ships `ephemeral`. Template drift is computed live against each provider's own shipped constants (`template_drift_status` / `template_drift_fields`) – only seeded rows participate: every `runner_docker` row and a `kubernetes` row carrying the seeded `Kubernetes Runner` name (`is_seeded_runner_profile`; an operator-created Kubernetes profile with another name reports not-seeded/no drift, an apply is inert, and housekeeping still lists it as an unused-profile cleanup candidate) – divergent rows surface "shipped template updated - apply" (D5 UI) instead of being silently re-applied; apply resolves the row's own provider template (`template_owned_fields_for_profile`, keyed by provider type and the seeded Kubernetes name) and refreshes that provider's template-owned fields, rewriting the reference only while the template still owns it (empty, the placeholder, or a first-party runner reference at any digest, and only when the shipped constant is a real release pin); an operator-set reference in another repository survives and is not reported as drift.
- **Docker-marked acceptance suite** – `backend/tests/docker/` (marker `docker`, run explicitly with `pytest -m docker`; `FARNA_CONTROL_RUNNER_DIND_TESTS=1` opts into the dind engine-kill strip) verifies hardening, streaming live output, container/engine kill classifying retryable (never `ExecResult(0)`), destroy, reconciler orphan destroy + active-run spare, and the proxy allowlist matrix with the runtime completeness assertion (the exercise must trigger no proxy rejection). CI/compose wiring of this suite plus the GHCR publish job's remaining image scans (structure test, trivy/grype gates, cosign/SBOM) is the D4 v1/CI follow-up item; the runner digest is baked at release time and gated by `scripts/check_released_runner_image_ref.py`.

### Auth System (`farna/auth/`)

Authentication and authorization – JWT, API keys, OIDC/SAML (v1), Basic Auth (alpha). Dual-layer scope enforcement for MCP (middleware + ViewModel command layer). See dedicated section below.

### Schema Registry (`farna/core/schema_registry/`)

Versioned JSON Schema definitions (Draft 2020-12). Schemas are org-scoped, versioned (semver), reusable, and composable. Abstract schemas enable type-constraint matching during workflow import. Schema inference generates draft schemas from sample connector data.

### Agents catalogue (`farna/core/agent_catalogue.py`)

The buyer-facing Agents catalogue (`/agents/catalogue`) lists a small set of prebuilt runtime and persona bundles. `GET /api/v1/agents/catalogue` reads the in-code bundles; `POST /api/v1/agents/catalogue/{identifier}/copy` creates an editable `Agent` entity from a bundle through the shared `create_agent` CRUD and stores immutable "based on" provenance (bundle identifier, exact version and content digest) in `agents.catalogue_source`; `AgentResponse.diverged_from_source` re-hashes the live Agent configuration against that digest to report divergence after the first edit. `POST /api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}` creates the same `Agent` entity and appends an `agent` node through the shared locked graph-write and snapshot path. The catalogue has no ratings, purchasing, listing or commerce surface, and copy/navigation use the plural label "Agents" only for this catalogue; the existing `Agent` entity is described as an "Agent definition" where plural copy could collide.

### Library Service (`farna/core/library_service/`)

Manages the local library of reusable primitives (agents, schemas, workflows, integrations). Copy-to-adapt via `CopyToAdaptWizard` UI component (ownership picker + optional binding step).

Versioned agents and snippets travel through the library and workflow bundles as pinned definitions: an agent primitive or bundle entry carries its `kind`, immutable `agent_version`, source provenance, harness/model class/profile/capability settings, embedded immutable snippet definitions with slug+version pins, files, MCP references and reference-only (`secretref://`) secret bindings — never literal credentials. Library install and workflow import materialise the snippet versions, agent version row and write-once child rows under the target organisation, publishing a harness version only after the target's model-class registry, approved MCP servers and vault keys resolve; inline legacy agents import with kind `inline_llm` and versioned inline entries stay drafts because there is no inline publish path. Library/bundle imports carrying agent secret references require the caller's effective `secret.use` permission and fail closed otherwise; the minimal `secret.use` key/dependency added on this branch is reconciled with the fuller sibling FAR-3523 definition at integration. Preflight runs the same versioned-agent planner, composition validation (snippet/file/MCP/secret operation modes and targets, snippet kinds) and git-content pin gate used by import and agent materialisation, plus definition checks (pinned snippet/version refs, files, schema_profile/harness/model_class, MCP references, vault-backed secret references) and declared node environment-profile bindings, without writing, so unsatisfiable or unpinned agent definitions are refused before install. The built-in catalogue includes a minimal draft harness starter agent (`harness-agent-starter`) with role and guidance snippets, three non-executable abstract role blueprints (`implementer-base`, `reviewer-base`, `fixer-base`) that follow a minimum sufficient harness rule (one canonical place per rule, a short role contract, shared delivery, evidence, scope and safety guidance, and the reviewer verdict contract with an explicit blocking and severity standard), three executable stack-independent generic default roles (`implementer`, `reviewer`, `fixer`), and six optional executable stack specializations: `python-implementer`, `python-reviewer`, `python-fixer`, `vue-typescript-implementer`, `vue-typescript-reviewer` and `vue-typescript-fixer`; the default starter package is the `starter-factory` collection, which pins the three non-executable blueprints before the three executable generic roles and carries only their shared role/work/evidence/safety/verdict and discover-first guidance snippets, plus three recipe pipeline templates (`starter-issue-to-pr-pipeline`, `starter-pr-review-pipeline` and `starter-fix-ci-pipeline`) whose nodes reference the generic roles by slug and version and resolve to an existing published org agent version or materialise the base-first role chain. Python and TypeScript/Vue specializations remain separate optional catalogue primitives and are never part of the default collection. The recipes publish a working configured starter factory; no benchmark-efficacy superiority claim is made (efficacy measurement is a separate gate). Each executable role extends exactly one published blueprint through the portable `extends` seed reference, which materialisation resolves to `parent_version_id`, and adds only its identity prompt, discover-first guidance (the generic roles share `generic-check-discovery-guidance`, which tells the agent to inspect project configuration, package scripts, CI and docs for real commands and conventions; the optional stack presets add labelled stack assumptions that are explicitly overridable), the harness launch `agent_commands` (`opencode run --model {{ model }}`) and permission refinements that never widen the base posture; the generic roles carry no stack preset, skill file or stack-specific snippet; stack check commands never live in `agent_commands`, which is the command the sandbox runs to start the harness. The shared presets (`python-stack-preset`, `vue-typescript-stack-preset`) and scoped migration safety guidance (`migration-safety-guidance`, `load: scoped`) are reusable guidance snippets attached to the relevant specializations rather than a second parent; no generic always-on lenses or one-line skill files ship, and permissions document that the coarse `shell: ask` category cannot express command-level rules and needs an approver in unattended runs. Concrete specializations extend exactly one published blueprint through `parent_version_id` or `extends`; bundled and template agent entries thread `is_executable` through materialisation (including legacy non-versioned entries), versioned entries also thread `parent_version_id` and `extends`, library assembly and workflow import refuse to bind a non-executable blueprint to a pipeline node, and graph save plus snapshot mint reject a node that references a non-executable agent by `agent_version_id` or `agent_id` with `agent_not_executable`. A specialization export carries only the child's own operations and re-imports over its parent. The optional reviewer-only stack pack also ships as the installable `reviewer-starter` collection: it pins the non-executable `reviewer-base` v1 blueprint before the `reviewer-starter-review-pipeline` template, whose review node references `python-reviewer` v1 by `agent_slug`/`agent_version` and which embeds the `vue-typescript-reviewer` v1 definition, with a documented `reviewer_picker` mapping (Python bound by default; TypeScript/Vue installed so the node can be repointed), adds no connector, secret or hosted-endpoint requirement, and installs a valid review pipeline on a fresh organisation with only a model backend. This is an optional reviewer-only stack pack backed by the FAR-3705 per-target evidence, not the default Starter Factory collection, and it makes no claim that the full six-agent roster is publishable. Preflight validates a bundle-internal parent against the earlier bundle agent's plan without writing, so the same fresh organisation reports the collection installable. See [`docs/operations/agent-role-blueprints.md`](./operations/agent-role-blueprints.md). No community marketplace is introduced by this surface.

Pipeline-template materialisation (the seeded/library install path, `POST /api/v1/pipelines/from-template/{id}` and `POST /api/v1/libraries/{id}/create-pipeline`) copies every live graph-node and graph-edge field the template declares onto the installed pipeline: connector bindings, router/HITL config, sandbox fields, conditional-edge `condition_expression` and ports. Because every node id is regenerated on install, node-id references nested inside that config – a Router rule's `target`/`target_port` and a HITL config's `reject_target`/`correction_target` – are remapped onto the new ids (a value that is not a known template node id is left unchanged, exactly as edge endpoints are), so a Router or HITL kick-back never routes to a dangling node. Two deliberate exceptions are `policy_gate` (checks and gates are not cloned, so a declared block is stripped with a recorded warning, FAR-1666) and `agent_id` (a template binds agents by `agent_index`, never by an instance-scoped id). A `pipeline_template` graph node may also reference a built-in library agent by `agent_slug` and `agent_version` instead of an embedded agent entry; the installer resolves the reference to an existing published org agent version (pinning the node to that agent and version) or materialises the agent's base-first parent chain from the catalogue, without binding a non-executable blueprint. A template **cannot materialise triggers**: any accepted primitive whose content declares a non-empty `triggers` list – including a `workflow` export bundle (`content.bundle`, `content.pipeline`) and a collection's nested pins – is refused before any write, rather than installed silently without a trigger that would never fire – create the trigger after install, or use `farna-control apply`. A template's `connector_binding` names a connector **type** (`connector_type_id`), not a live instance, so materialisation resolves that type to an ACTIVE connector instance in the installing organisation and rewrites the persisted binding to the live `ConnectorBinding` shape (`type` + the local `instance_id`, preserving `operation`/`dispatch_action`/`resource`/`filters`/`data`); a type with no active local instance, or no type at all, is refused loudly (422) rather than persisted as an unresolvable binding. The same binding is then subject to the connector team-visibility gate every graph save enforces (a team-private connector owned by another team is the named 409).

### Declarative Configuration CLI (`farna/cli/apply/`) – FAR-681

`farna-control apply -f <config.yaml>` applies an org's schemas (+ versions), model backends, snippets (+ versions), agents (+ versions), pipelines, triggers and System Maps to a live deployment from one YAML file (`api_version: farna.dev/v1`), driven by `FARNA_CONTROL_URL` + `FARNA_CONTROL_API_KEY` (bearer `mk_` org key). Planning is name-based upsert (RLS-bound to the key's org): each entity chooses created / updated / unchanged / blocked from a canonical managed-field hash, so rerun is idempotent and runtime state (`next_fire_at`, `streak_epoch`, ...) never causes drift. Keys: entities apply in dependency order with per-entity containment; secrets are refs-only (`${env:VAR}` / `secretref://<key>` -- inline literals are a validation error; the server masks stored secrets, so `--refresh-secrets` re-sends trigger configs whose secrets rotated); backend writes are health-check-verified; `--dry-run/--plan` reports without writing; `--diff` is a read-only drift report (plan-shaped, labelled `mode=drift`, with graph node/edge breakdown for drifted pipelines) used as a CI gate -- exit 0 when the org matches the config, exit 1 on drift (created/updated/blocked), and real apply exits 1 on any blocked/failed entity.

Snippets are applied by org-scoped slug and immutable version number: `versions` carry body and guidance config, `folder` references an existing live folder by name (never auto-created), and `tags` are managed metadata. Agent identities (`slug`, `name`, `description`, `kind`) carry immutable version declarations (`version`, exact `extends` parent, `harness`, `model_class`, pinned snippet refs, files, MCP refs, secret refs, permissions, capabilities, and inline prompt/model/schema fields). A repeated declaration with the same canonical content digest is a no-op; the same version with different content blocks the entity rather than overwriting a published or archived version. Draft agent versions are editable and converge to the declared content before a harness version is published. Apply is additive only and never deletes or prunes versions, snippets, agents, folders, tags or pipeline nodes. Preflight validates snippet versions, extends parents, approved MCP servers and observed `tools_hash`, `secretref://` vault keys (requiring the caller's effective `secret.use` permission from `GET /api/v1/auth/permissions`, fail closed, then checking keys via the operator-only `list_secrets` surface), model backends, schemas, parameter schemas and node environment-profile bindings before any write; it never auto-creates MCP servers, model backends, secrets, environment profiles or agent versions. Pipeline graph nodes may reference `agent` (slug or unique name); a node `agent_version` is rejected explicitly at preflight until the graph-node model gains an exact agent-version field, and environment-profile refs on sandbox/composite nodes are validated at plan time. `farna-control agents export <slug> --version <n> --format farna --output <dir>` writes the API's deterministic flattened `.farna` tree plus `export-manifest.json` (including MCP `tools_hash` pins), validating the supported layout, refusing unsafe paths, existing file collisions, symlinks and any secret reference or credential-shaped content. `farna-control apply --from-farna <dir>` maps a `.farna` tree (personas, rules, guidance, permissions, MCP references, skills) to an additive apply config and fails loudly on unsupported kinds, unsafe paths, symlinks, literal credentials, missing MCP `tools_hash` pins or unresolved references; `extends` must resolve inside the same import and model classes must be declared in `config.jsonc`.

#### Git-sourced content refs (FAR-220)

A `sandbox_agent` node's content fields (`agent_prompt`, each `agent_commands` item, and `script_command`) may reference a file tracked in a git repository instead of inlining the content (the "checkout-and-execute" / "fetch-and-render" pattern, productized):

```
git+<repo-url>[@<ref>]#<path>
```

- `git+` marks the value as a ref (it sits in a string field exactly like `secretref://` does, as an alternative value, not a new field). A value that merely *mentions* `git+` mid-string stays inline content.
- `<repo-url>` uses the same scheme set managed workspace inputs accept (`https://`, `ssh://`, SCP-style `git@host:path`). Credentials are forbidden in the URL, since `@` after the repository is reserved for the ref separator.
- `@<ref>` is an optional branch / tag / commit SHA; omitted means `HEAD`. A 40-hex value is a **pin**.
- `#<path>` is a repository-relative file path (non-empty, no `..`, no `#`, no newlines).

Lifecycle (the shared parse/resolve/pin helpers live in `farna/core/pipeline_engine/git_content.py`; the save-time gate is part of the graph validator):

1. **Graph-save validation** (`GraphValidator`, codes `GIT_CONTENT_REF_INVALID` / `GIT_CONTENT_REF_UNPINNED`): a `git+` value must parse, and stored graphs must carry a **pinned** `@<40-hex>` ref, so every run snapshot (which deep-copies the live graph at snapshot creation) surfaces the resolved commit SHA for audit. Movable refs are rejected at save with a hint to pin them or use `farna-control apply`. Composite-template sandbox sub-nodes obey the same gate. Agent rows are gated at every write path too: the REST/MCP Agent saves run `validate_agent_git_content_values` directly, the `PUT /graph` Agent-command sync validates each incoming list before writing the row (the graph validator only checks `sandbox_agent` nodes, so an `agent`-type node could otherwise carry an unpinned ref into the row ungated), and prompt rollback re-validates the restored template (a legacy history entry must not re-poison a clean row). A `GitContentRefError` from any of these surfaces is mapped to HTTP 422 and rolls back the enclosing write.
2. **Pin-on-apply**: `farna-control apply` resolves a movable spec ref to its current commit SHA at plan time (`git ls-remote`, bounded, fail-closed; an unresolvable ref BLOCKS the entity) and rewrites the field to the canonical pinned form. The desired managed view, the write payload, the stored graph, and every subsequent run snapshot therefore hold the same pinned SHA.
3. **Run-time rendering**: at the agent-command rendering point (`node_runner`), a whole-field pinned ref is fetched at exactly that commit (host-side `git clone --no-checkout` + `git show <sha>:<path>`) and the file content replaces the ref before dispatch (fetched content then flows through the normal Jinja render for llm mode / verbatim for script mode). Unpinned refs and fetch failures raise typed errors, so the node fails closed rather than dispatching the raw ref string. Host-side fetch is public-repository-only in this increment (no credential material is ever embedded in the ref or the process environment); private-repo credential support is a later increment.
4. **Drift (`--diff`)**: because the desired side is the resolved pin and the deployed side is the stored pin, the managed-field hash reports `updated` when the tracked ref moved (branch/tag advanced, spec changed, or the deployed graph was saved unpinned). `drift_detail` additionally names the move per content field as a `git_content` list (`{node, field, desired, current}` with the full old/new refs), rendered as `drift detail git-content ...` lines, so a CI gate on `--diff` fails on content drift and the report shows the actual commit transition. Re-running `farna-control apply` converges the deployed pin.

## Feature Flags

Feature flags are declared once in `_KNOWN_FLAGS` (`core/feature_flags.py`). The DB seed catalog (`core/seed_data/catalog.py`) derives from it automatically. Flags gate behavior behind tier thresholds and per-org overrides.

**Policy:** A feature flag is permitted only if BOTH the enabled state AND the disabled state are safe AND CI-tested in both states. If the "off" state breaks behavior (the feature cannot function without the flag), delete the flag and hardcode the behavior. Flags that fail-closed silently are worse than no flag at all.

**Two-level settability (FAR-2302).** Each flag carries `org_admin_settable: bool = False` and the default is fail-closed. Only a flag that explicitly opts in may be set by an organization admin for their own organization, through `GET/PUT/DELETE /api/v1/admin/org/feature-flags[/{flag_name}]` (`org.feature_flags.manage`, `admin`, non-delegable). `FeatureFlagRegistry` keeps the classification when it loads the DB catalog, so a catalog-only flag is system-administrator-only by default. Every other flag – the instance-wide feature-flags page (`system.config.manage`) is the only surface – is a system administrator's to set. The org surface also refuses team-tier flags regardless of the classification (a team flag needs a license), and excludes `mcp_human_linked_hitl_authority`, which has its own dedicated org control at `/api/v1/admin/org/mcp-human-linked-hitl-authority`, so there is exactly one UI per flag. The curated community-tier opt-ins are the low-sensitivity usage flags (`user_scoped_mcp_keys`, `api_key_grants`, `webhook_notification_log`, `dashboard_charts`, `library_collection`, `autonomy_gating`, `analytics_page`, `farna_agents`) plus the default-OFF Beta-preview `system_maps` authoring flag; `ORG_ADMIN_SETTABLE_FLAGS` is derived from the per-flag `org_admin_settable` declaration, so it stays in step with `_KNOWN_FLAGS`. A future sensitive org-scoped flag – telemetry/metrics export, or anything that widens an auth or data-egress boundary – must default to system-administrator-only (`org_admin_settable=False`) and be opened only by a deliberate, reviewed change.

The reference-integrity guard test (`tests/architecture/test_feature_flag_reference_integrity.py`) enforces this: every flag name referenced by a gate must exist in `_KNOWN_FLAGS` (no phantoms), and every flag in `_KNOWN_FLAGS` must have at least one external reference (no orphans).

## Data Flow

### Pipeline run lifecycle

1. **Trigger** – A trigger fires (manual POST, webhook HMAC-verified, cron schedule, or agent_signal). TriggerEngine validates input against the entry agent's `input_schema`. A Run record is created in `pending` status. TriggerEvent is logged.

2. **Snapshot** – The pipeline's current definition is frozen as a PipelineSnapshot (all agent versions, schema pins, connector bindings, model backend pins, environment profile, and per-node environment-profile pins). The run now executes against this immutable snapshot; the snapshot is tagged `version_kind='run'`.

   **Live-edit history + release channels (ADR 049 / FAR-402 P6):** the snapshot
   machinery is reused for versioning beyond run-start freezes. The editor's
   save action creates a new snapshot tagged `version_kind='edit'` (the live-edit
   chain), leaving prior rows immutable so rollback is a pointer swap to a prior
   snapshot. A snapshot also carries a `channel` column (`none` | `stable` |
   `canary`, CHECK-constrained in `db/models/pipeline_snapshot.py`), which the
   explicit save-edit endpoint (`POST /api/v1/pipelines/{pipeline_id}/snapshots`,
   `save_edit_snapshot_endpoint`) tags from an optional `channel` field, so the
   channel is a tag only today. `TriggerEngine.resolve_snapshot_id_for_trigger`
   is a release-channel resolver hook (a trigger bound to `stable`/`canary`
   would resolve to the latest non-draft snapshot under that channel), but no
   trigger fire path calls it and `release_channel` is not a recognised trigger
   `config_json` key, so the write gate rejects it and a trigger cannot carry a
   channel binding through the API. What triggers do today is pin a concrete
   `snapshot_id` in `config_json` (the recognised `snapshot_id` key, read by the
   cron, polling, ongoing and agent_signal fire paths). Unpinned, cron and
   polling freeze the live graph at fire time, ongoing and agent_signal use the
   pipeline's newest existing snapshot (ongoing auto-creates one from the live
   graph only when none exists), and the other trigger fire paths freeze the
   live graph at run start; no fire path consults `channel`.
   `diff_snapshots` surfaces port-signature deltas + a deterministic downstream
   impact oracle (`compute_port_change_impact`), and a save-time check
   (`check_port_change_breaking`) flags port changes that would drop/alter data
   read by a downstream edge.

   **Run-frozen authored parameter values (FAR-1397).** At snapshot mint each
   node's resolved parameter values are frozen twice on the immutable snapshot:
   baked onto the frozen graph node as `_resolved_parameters` and recorded in
   `pipeline_snapshots.parameter_bindings_json`. A check reads the authored
   values the agent received through one reader
   (`core/run_authored_values.py`) exposed as
   `GET /api/v1/runs/{run_id}/authored-values` (viewer `run.status`, JWT or org
   API key, same org/team scope clamp as run detail), the MCP tool
   `get_run_authored_values` (`run.status`), and the snapshot detail read model
   (masked `parameter_bindings_json`; historic snapshot graphs strip
   `_resolved_parameters`). Every read returns explicit `run_snapshot`
   provenance and reads ONLY from the run's snapshot (bindings primary, frozen
   graph fallback for legacy snapshots), never from the live pipeline or live
   parameter set; credential-shaped keys and values are masked. The composed
   prompt is deliberately not stored (it embeds resolved values, run input,
   prior outputs and potentially credentials) - the frozen authored values are
   the instruction record and `prompt/reveal` reconstructs the prompt from the
   frozen configuration. `prompt_pins_json` continues to record the
   snapshot-minted template digest (and `bundle_digest` for versioned agents);
   it is not re-verified on read.

3. **Compile** – PipelineExecutor loads the snapshot, compiles the `StateGraph`, and caches it by `(pipeline_id, snapshot_id)`.

4. **Execute** – Each node:
   a. ConnectorHub resolves bound ConnectorInstances and decrypts credentials once per run
   b. ModelBackendHub resolves the pinned model backend
   c. The agent's Jinja2 prompt is rendered (sandboxed environment) with `run_context` and previous outputs
   d. The LLM is called through the model backend
   e. Output is validated against the output Schema
   f. CheckEngine runs configured checks (model_judge, regex, json_schema, custom_function, human_set)
   g. If a check fails with `block` behavior, run enters `failed` state
   h. If the outgoing edge has a HITL gate, `interrupt()` pauses the run

5. **HITL** – A human claims the gate (atomic DB lock), inspects context, and approves or rejects. Approval continues to the next node; rejection routes to the reject-target node when a reject route is configured (`reject_target` or a reject edge) or produces a FeedbackRecord, and with no reject route it ENDS the run with the terminal `rejected` status (FAR-1487; not `failed`, not `cancelled`). The disposition is `route` (a reject destination exists), `terminate` (the default) or `proceed` (an explicit `on_reject: proceed` on the gate continues down the approve path, as before); an automated `correction_target` wins over terminating, and the reviewer briefing states the consequence in all three cases.

6. **Complete** – After the terminal node, the run transitions to `complete` or `failed`. OTel spans, audit events, and run metrics are persisted. Notifications are dispatched.

#### Run admission and healing (FAR-604)

Dispatch admission is capacity-gated twice: per pipeline (`max_concurrent_runs`,
counted over `running`/`claimed`/`unknown` runs; `awaiting_human` and
`hitl_parked` are EXCLUDED: a run parked on a human decision is not executing,
and a human decision may take days without starving admission; the 2026-09-04
incident had 20 `awaiting_human` runs consuming a 20-cap pipeline for 26h) and
per org (`run_concurrency_limit`, still counted over
`running`/`awaiting_human`/`hitl_parked`/`claimed`/`unknown`; the org-wide
worker pool stays bounded by parked runs). A capacity-deferred run stays
`pending` (marked
`pipeline_capacity` / `org_capacity_limited`) and is re-dispatched when a slot
frees; `pipeline.max_concurrent_runs` must be >= 1 (create/update reject 0 and
negatives; 0 would silently wedge admission forever; pausing admission is the
org triggers pause). Capacity-queued runs are ordered by a static priority:
`pipelines.queue_priority` and the run's snapshotted `runs.queue_priority`
(integer 0..9, default 5, lower runs sooner; migration
`0414_pipeline_run_queue_priority`). `create_run` copies the pipeline's value
and a child run inherits its parent run's snapshotted value; later pipeline
edits never change queued runs. The reconciler's budgeted candidate page and
Redis keyset cursor order by `(queue_priority, created_at, id)` ascending, and
`dispatch_run` parks a new run on the capacity queue (`pipeline_capacity`) when
a better-key capacity-marked pending run exists whose pipeline is not at its
own cap (`resume_run` is exempt). Priority never bypasses the per-pipeline or
org caps. The shared `expire_timed_out_queue_runs` helper runs inside the
reconciler's per-org transaction before candidate selection (and in
`stale_run_recovery_sweep` before stranded re-dispatch), so no tick can
dispatch a capacity-queued run past its `queue_timeout_seconds`. Several
independent mechanisms keep those gates healthy:

- **Slot reconciliation sweep:** a system cron (every 5 min) terminalizes
  `running` runs whose heartbeat is stale past `SLOT_RECONCILE_STALE_SECONDS`
  (default 30 min) with the `worker_lost` error code, force-releasing the
  pipeline slots a crashed worker leaked. Journeys and daily facts advance for
  each released run.
- **Worker-shutdown handoff (FAR-1627):** the production deploy path waits for
  active sandbox-backed runs to reach zero before starting the Fly worker
  replacement. This prevents the normal deploy from SIGTERMing a run that has
  already created a sandbox. The worker still has a shutdown handoff for hard
  restarts, crashes, and races: a worker can be SIGTERMed while agent runs are
  mid-execution. Instead of leaving those runs `running` until the 30-minute
  heartbeat TTL above detects the loss (and
  misattributes it to the dispatch path), the worker's SAQ `shutdown` hook
  processes every run it still owns the moment shutdown begins, and each run
  takes one of two paths. If a re-run is safe – a pre-node run (zero nodes
  executed, so nothing can double-execute) within its retry budget, or a
  node-started run whose graph is idempotent and whose `retry_policy` permits
  the re-run – the claim is freed (row reset to `pending`,
  `dispatched_at`/`dispatcher`/`heartbeat_at` cleared) and stamped with the
  truthful `harness.worker_lost` code plus a detail naming the shutdown;
  `dispatcher_reconcile` re-dispatches it on its next 60s tick, so an
  in-flight run at a release is handed back within ~1 minute of the new worker
  becoming ready – never 30-35 minutes. If a re-run is NOT safe – a
  non-idempotent node-started graph, or a `retry_policy` that forbids it – the
  run is failed in place with the same `harness.worker_lost` code and a detail
  naming why, rather than being put on the un-gated re-dispatch leg (which
  would re-EXECUTE a side-effecting node). Both writes are claim-token-fenced
  (a successor's re-claim is never clobbered) and cancellation-requested runs
  belong to the cancel path. The hook only hands back runs whose task actually
  observed SAQ's cancellation: SAQ runs the shutdown callbacks even when
  cancellation timed out, so a stuck, still-live predecessor's run is left
  untouched rather than re-dispatched against it. The heartbeat TTL remains
  the backstop for a hard crash (SIGKILL / OOM), where no shutdown hook runs,
  and for any run the observation gate skips.
- **Over-budget retry guard (FAR-2025):** a run-level retry re-executes the
  WHOLE run, so it is refused when the attempt that just ended had already
  consumed the graph's node-budget allowance – the sum of its resolved
  per-node `timeout_seconds` (the pipeline-level `node_timeout_seconds` fills
  in any node that does not set one), less a 300 s window for provisioning,
  the post-run envelope, and a task's own end-of-budget reserve. Such an
  attempt is an over-budget TASK, not a transient failure: spending the same
  allowances again cannot rescue it, so the retry only multiplies slot
  occupancy. The guard lives in the shared `_can_retry_after_policy`, so it
  covers both retry paths (the in-execute decision and the watchdog hook that
  reuses it) and applies whatever event the policy matched. Unknown timing
  data fails OPEN (the retry is allowed, as before). The worker-shutdown
  handback and the nodeless-zombie re-dispatch do not consume node budget and
  are unaffected.
- **HITL review-window terminalizer (FAR-648, FAR-1257):** a sweep wired into
  `dispatcher_reconcile` (every 60s) cancels an `awaiting_human` run whose open
  gate is still UNCLAIMED and UNDECIDED past the resolved review window:
  `cancelled` / `hitl_review_expired`, which releases the org concurrency slot
  (pipeline capacity was already released when the run left `running`). The
  window is resolved once at fire time (pipeline override > org default >
  `HITL_CLAIM_TTL_SECONDS` + `HITL_REVIEW_CANCEL_GRACE_SECONDS`, clamped to
  60s..7d) and stamped as `hitl_claims.terminalize_at`, so stamped rows ignore
  the grace knob while legacy unstamped rows keep the old arithmetic. A run
  with ANY claimed or still-in-window undecided gate is left alone (live human
  work), cancellation-requested runs belong to the cancel path, and analytics
  classifies these runs as `excluded` / `hitl_timeout` rather than a deliberate
  `operator_or_hitl_cancelled` cancel.
- **HITL approaching-deadline warning (FAR-1270):** a dedicated
  `hitl_deadline_warning` SAQ cron (every 60s) emails the same recipients the
  gate-fire alert uses while an unclaimed, undecided gate is still inside its
  lead band, `min(max(window / 2, 60s), window, 3600s)` before the deadline, so
  someone can approve/reject BEFORE the terminalizer cancels. At most ONE
  warning per gate (Redis `SET NX` fire-once marker, in-process backstop when
  Redis is down), skipped when the gate is already claimed or decided, already
  past its deadline, covered by a claimed open sibling gate, or has no opted-in
  recipients.
- **HITL park-on-expiry sweep:** a system cron (every 5 min) parks a run whose
  open HITL gate expired UNANSWERED: the run moves `awaiting_human` to
  `hitl_parked` (a non-terminal status that holds no pipeline capacity). The
  deadline is `HITL_PARK_GRACE_SECONDS` (default 24h) after expiry for legacy
  unstamped rows, but since FAR-1257 the sweep anchors on the review deadline
  (`terminalize_at` + a positive margin), so the terminalizer above always acts
  first and parking is unreachable for the unclaimed-expired class at stamped
  rows (a parked run still holds the org slot, which is why the terminalizer
  exists). The STATUS itself is the parked signal the HITL UI reads to show
  "expired, parked". Park is not decide: the gate row stays OPEN AND CLAIMABLE
  (a claim takes a fresh TTL), and the moment a decision commits
  (`HITLManager._decide`, API or MCP) the run un-parks to `awaiting_human` and
  re-enters normal admission: approve resumes from the checkpoint through the
  normal resume path; reject routes to the gate's `reject_target`/reject edge
  when one is configured, and when the gate declares no reject route the run
  ENDS with the terminal `rejected` status (FAR-1487; `on_reject: proceed`
  opts back into continuing along the normal edge). Each park is logged loudly
  (`hitl_park.parked`).
- **Queue coalescing (latest-wins):** for webhook deliveries with a stable
  work-item key (GitHub: `repository.full_name` + `pull_request.number`, or
  `issue.number`; anything else, no key, no coalescing), a new delivery folds
  into the pipeline's UNSTARTED `pending` run for the same key instead of
  inserting a row: the pending run's input payload is replaced and its
  `created_at` bumped, and a `coalesced` TriggerEvent is recorded. On by
  default; disable per trigger with `config_json.coalesce_pending: false`.
  Replays never coalesce.
- **CI-failure coalesce (Branch Fixer deduplication, FAR-1034):**

  > This section reflects the behavior on the `dist/conflict-dispatch-dedupe` branch (PR #2186); it merges after that PR.

  **Purpose.** Prevent duplicate Branch Fixer dispatches for the same failing PR at the same head SHA. The canonical payload-hash deduplication (`webhook_dedup_hashes`) cannot suppress these deliveries, for two different reasons per sender:

  - `ci.yml`'s `notify-pr-failure` job includes the volatile `runUrl` of the failed CI run in its payload, so every delivery hashes differently and would mint a full Branch Fixer run.
  - `branch-fixer.yml` has never carried `runUrl`. Before #2036 its payload omitted `headSha` entirely, so no coalesce key could be derived and every delivery dispatched; today its only volatile content is the caller-composed `failureDescription`, and a head movement dispatches fresh by design.

  CI-failure coalescing therefore keys the suppression on the stable `(prNumber, headSha)` subset instead.

  **Identity key.** `derive_ci_failure_coalesce_key` produces `ci-failure:pr:<n>:sha:<sha>` from the payload's `prNumber` and `headSha` fields. A PR with no `headSha` derives no key and is never coalesced. A new commit changes the head SHA and dispatches fresh.

  **Two legs (executed in order).**

  1. **Age window (primary, fast path).** Default 3600s (`_CI_FAILURE_COALESCE_WINDOW_SECONDS`). Overridable per trigger via `config_json.ci_failure_coalesce_window_seconds`, clamped to a minimum of 1s and a maximum of 7 days (`_CI_FAILURE_COALESCE_WINDOW_MAX_SECONDS`). A repeat delivery whose derived key already has a live entry in `webhook_dedup_hashes` (TTL = the window) is suppressed immediately. A `coalesced` TriggerEvent is recorded and `CiFailureCoalescedError` raised. The route commits the event inside its transaction and acks the sender with a handled 202.

  2. **In-flight run (secondary).** When the age window has elapsed, a same-key delivery is STILL suppressed if any run for the same pipeline and derived key is non-terminal. Implemented in `has_in_flight_ci_failure_run` (called via the shared `_suppress_ci_failure` path). The check is pipeline-scoped, bounded by `CI_FAILURE_INFLIGHT_BACKSTOP_SECONDS` (default 7200s), and limited to `COALESCE_CANDIDATE_LIMIT` recent candidates. Each candidate run's key is recomputed and compared against the key derived at entry: the engine-stamped key is authoritative, with derivation from the candidate's `input_payload` as the legacy/verbatim-payload fallback. Fail-open: an unreadable query logs `ci_failure_coalesce.inflight_check_failed` and falls through to the age decision – dispatch is never blocked.

  **Audit.** Both legs funnel through the same suppression point. The `coalesced` TriggerEvent and `CiFailureCoalescedError` carry the stable marker `ci_failure_coalesced:<key>` in `error_detail`. The log distinguishes the leg (`"inside the <window>s coalesce window"` vs `"a run for the same PR + head SHA is still in flight"`), but the event shape is identical.

  **Config.** The age window is per-trigger via the optional `config_json.ci_failure_coalesce_window_seconds` override; a trigger without an override (the Branch Fixer CI-failure trigger among them) uses the 3600s default. The in-flight backstop is a global constant. Trigger mappings live in the Branch Fixer pipeline's configuration rather than the repository, so which mappings carry a `headSha` is a deployment fact; a mapping whose payload has no `headSha` (for example a review-trigger mapping that does not include one) derives no key and can never coalesce, by the rule above.

  **Why the second leg exists.** The Branch Fixer `sandbox_agent` node has a 3300s (55 min) runtime cap and the node-deadline watchdog can re-dispatch it, so a single logical run can occupy the pipeline for up to ~110 min against a 1-hour default window (the exact re-dispatch count and node timeout are pipeline configuration). Without the in-flight leg, a same-key delivery after the window elapsed would mint a second full run while the first was still executing, doubling concurrency consumption.

- **Dispatcher backpressure (per-funnel wedge posture):** trigger dispatch
  refuses NEW runs when the pipeline's pending queue exceeds
  `max(3 x max_concurrent_runs, 5)` rows, or its oldest genuinely-wedged
  pending run is older than `TRIGGER_BACKPRESSURE_MAX_AGE_SECONDS` (default
  60 min). `org_capacity_limited` rows are excluded from the age leg (a busy
  org is not a wedged pipeline), while `pipeline_capacity` rows still count: a
  pipeline pinned at its own cap (possibly by a leaked slot) is itself the
  wedge this guard exists to break. How the refusal reaches the delivery
  depends on the funnel (FAR-1342):

  | Funnel | At a wedged pipeline | Why |
  |---|---|---|
  | Webhook | HTTP 429, no run created | The delivery is discrete and the sender can retry; refusing beats queueing work that will never run. |
  | Cron | The fire is CONSUMED and recorded: a `backpressure_skipped` TriggerEvent plus `last_fired_at` stamped | A cron fire has no sender to retry it; the next scheduled fire carries the future. `next_fire_at` was already advanced at enqueue time, so the epoch is consumed rather than re-fired (the missed-fire catch-up only re-fires an epoch advanced but never fired). |
  | Polling | Skipped and recorded; the next poll interval re-fires | The poll repeats naturally on its own schedule, so deferral is free. |
  | Manual / MCP | Exempt: no backpressure check | A human explicitly asked for this run; capacity gates may still DEFER its dispatch, but they do not refuse it. |

  Invariant: **a pending run may wait indefinitely while its pipeline makes
  progress; a pipeline making NO progress stops accepting new work.** A
  delivery that IS admitted and then capacity-queued is not lost: it waits
  indefinitely by default (FAR-1883), and a pipeline may bound that wait with
  its nullable `queue_timeout_seconds` (anchored on the queued run's
  `created_at`), whose expiry ENDS the run as a supersession (`rejected` /
  `queue.expired`) - visible and filterable, but out of failure counts and
  paging, with the queue-state alert as the escalation path whether or not a
  timeout is configured. Every refusal is recorded: the webhook arm re-writes
  its `backpressure_skipped` event in a fresh transaction after the main
  transaction unwinds (otherwise the in-transaction write would roll back with
  the refusal), and all three refusing funnels record the same
  `validation_result`, so an operator sees the skip in
  `/api/v1/admin/trigger-events` and the per-trigger event log, and it is
  counted in the capacity-outcome summary. The FAR-1344 wedge alert evaluates
  the same predicate on every dispatcher-reconcile tick, pairing the skip with
  a notification. Webhook replays bypass the guard (an intentional re-fire must
  never be refused). The guard fails OPEN on a read error (admits, with a
  warning) and is today shape-based: a slow-but-progressing pipeline can still
  be refused until FAR-1355's progress-based detection replaces it.
- **Legacy stale-run sweep:** pending runs past the never-dispatched window
  (`SAQ_NEVER_DISPATCHED_WINDOW`) and legacy non-SAQ `running` rows with 5+
  claims (`worker_lost`) are terminalized or re-dispatched as before. There is
  no instance-wide queued TTL: one TTL per state class, so capacity-marked
  rows are bounded only by the pipeline's `queue_timeout_seconds` (above),
  while never-dispatched and enqueue-failed rows keep their own windows.

#### Runner capacity gate (FAR-594 D8)

Sandbox-agent dispatches (every `sandbox_mode`, every provider tier) reserve a
runner slot through ONE atomic transaction --
`runner_capacity.acquire_runner_dispatch_slot` -- replacing the pre-D8 racy
check-then-act count. Transaction shape: `SET LOCAL lock_timeout`
(`RUNNER_CAPACITY_LOCK_TIMEOUT_MS`, default 2s) → **own-row
claim-token-fenced lock FIRST** → per-org advisory lock (the RESERVED
`modulo:runner-capacity:org-v1` namespace, per-org derived; never the shared
`_uuid_to_lock_keys` keyspace) → lock-free count → decide → the fenced
dispatch-marker UPDATE commits the reservation → the workspace provisions
OUTSIDE the transaction. The uniform row→advisory ordering is shared with the
resume path (`executor.resume` writes the run row before its advisory lock),
which makes the scheme cycle-free by construction, including same-run
dispatch+resume overlap. SQLSTATE 55P03 (lock_timeout) degrades to a RETRYABLE
capacity denial with the distinct `runner.capacity.lock_degraded` event; 40P01
is a separate `runner.capacity.deadlock_degraded` alarm (expected impossible
under the uniform ordering). Every other DB error fails OPEN
(`runner.capacity.gate_error`) and the dispatch marker is still written
best-effort in its own transaction; if even that write fails
(`sandbox_agent.best_effort_marker_failed`) the dispatch proceeds
markerless fail-open; the sweep and the re-dispatch path own healing, a DB
hiccup must never become a dispatch outage.

- **Count population (unified across all four capacity paths: dispatch gate,
  resume gate, HITL pre-check, claim-time read):** flag ON: `running` runs
  holding a live dispatch marker only. `awaiting_human`/`pending`/`claimed`/
  `unknown`/`hitl_parked` hold no slot (a parked HITL run cannot starve the
  org; the resume re-acquires a slot when the approval re-dispatches through
  the decided-gate auto-resume loop). The count excludes the run's OWN marker,
  so a re-dispatch of a run still carrying a fence-carrying stale marker
  cannot self-block. Flag OFF: the pre-D8 population exactly
  (`ACTIVE_RUN_STATUSES`, no tombstone exclusion) -- the flag-off window is the
  pre-D8 behavior, not a hybrid.
- **Tier attribution:** the gate's marker write carries `"provider"`
  (`runner_docker` | `e2b` | `local`) + `"written_at"`. Legacy tier-less
  markers count as Docker-tier (fail-safe) and age out via the sweep.
- **Tier-scoped default:** with the rollout flag
  (`RUNNER_CAPACITY_GATE_ENABLED`) ON and the org key ABSENT, the
  Docker-tier default 4 gates host-resource dispatches (Docker+Local+Kubernetes)
  only (e2b carries its
  own platform-side quota and is neither counted into that bucket nor denied
  by it); an explicit value gates ALL runner dispatches; an explicit `null` is
  no gate; `0` is deny-all. Flag OFF keeps the pre-D8 behavior exactly: the
  pre-D8 count population above (no advisory lock; the bounded `lock_timeout`
  applies in both flag states; `enforced_cap` semantics; absent key = no gate), the legacy
  `_uuid_to_lock_keys` keyspace on the resume path, and NO HITL tombstone.
  The flag is short-lived (removed at v1).
- **HITL boundary (flag ON):** at interrupt handling, before the run enters
  `awaiting_human`, any remaining NON-FENCE dispatch marker becomes the
  `{"state": "cleared_at_hitl"}` tombstone: capacity-neutral (the count is
  running-only AND excludes tombstones) while still recording the dispatch.
  The exactly-once `script_executing` fence is NEVER tombstoned (a fence
  proves a script PROCESS may have started; replacing it would let the fence
  be re-acquired, double-execute). Flag OFF the tombstone does not fire at
  all (pre-D8: the marker simply survives the park).
- **State-aware reconciliation sweep** (wired into `dispatcher_reconcile`
  every 60s and a dedicated 5-min `runner_marker_sweep` cron): clears non-fence
  markers on genuinely terminal runs and markers stale beyond 25h
  (`RUNNER_MARKER_STALE_SECONDS`; marker `written_at`, legacy tier-less
  fall back to `runs.updated_at`); a stale clear on a non-terminal RUNNING run
  also terminalizes the run (`worker_lost`; the slot is reclaimed by killing
  the zombie, so no running-without-marker-without-workspace state can be
  minted) unless the row itself is FRESH (a freshly-resumed long-parked run:
  only the stale marker is cleared, never a live attempt); every
  clear/transition UPDATE is CAS-guarded on the classified marker text (a
  concurrent fresh-marker commit makes the UPDATE match 0 rows; the sweep
  never clobbers a reservation it did not classify), the candidate scan is
  batched (500-row cursor pages) over the
  `ix_runs_org_runner_marker_sweep` partial index, and any org-index or
  org-pass failure raises `RunnerMarkerSweepError` carrying the partial
  counts (the cron wrapper persists them + re-raises, retries engage).
  Fence-carrying `script_executing` components on NON-terminal rows are
  NEVER cleared (precedence over staleness); on TERMINAL rows the
  rollback detector's anomaly-code exemption outranks the fence, and a
  terminal non-anomaly crash-leaked fence clears past the staleness cap.
  Runs `dispatcher_reconcile` considers recoverable keep their markers (the
  sweep evaluates the reconciler's OWN OR-composed recovery predicates,
  parity by construction, evaluated lazily and never for terminal rows);
  terminal runs carrying the rollback detector's anomaly error
  codes keep their markers (`rollback_thresholds._count_claim_without_marker`
  requires them). Every COMMITTED clear emits `runner.capacity.marker_cleared`;
  the coordination note the D4 container reconciler consumes (the cleared
  run is terminal or capacity-neutral, so its workspace becomes an orphan the
  D4 reconciler owns destroying); a rolled-back org pass emits nothing. After
  each org's pass the live count is asserted ≤ cap with
  `runner.capacity.violation` on a genuine breach (a cap-less org never
  violates); the D8 rollback signal. The claim-time demotion
  (`_check_capacity`) remains an explicitly
  ADVISORY, lock-free, population-only read (its own-row lock exists only at
  the fenced demote write); the sweep is its named backstop.

### Work-item refs → Lifecycle Map journeys (FAR-794)

Every run records the work items it serves as canonical refs (`kind` + `ref`, e.g. `linear`/`FAR-123`, `github`/`owner/repo#123`) in `runs.work_item_refs`, anchored to deterministic `journeys` rows (`uuid5(org:kind:ref)`, derivable at create and finalize time, no mint races). The refs travel through ONE reserved input-payload key, `_work_item_refs`: reserved (a trigger `payload_mapping` can never target it and a context-setter node may never write it) but EXEMPT from the create-time reserved-key strip so refs survive the coalesce identity: the engine re-stamps the stored value with canonicalized entries before hashing, so a forged key cannot escalate provenance.

Provenance is ENGINE-ASSIGNED per supply channel; the wire `source` value is never trusted. `caller` for authenticated channels (manual REST/MCP triggers, operator reruns), `derived` for extraction-driven channels (webhook, cron, polling, agent_signal, replay), `agent` for a node's own emission. The persisted vocabulary is exactly `caller` / `derived` / `agent`: the legacy `reported` alias is accepted on every read/intake path and normalised to `agent` at intake/merge boundaries (create intake, coalesce merge, finalize merge, self-report, node output collection), and migration `0409_work_item_refs_reported_backfill` rewrote stored `runs.work_item_refs` entries and journey provenance values to `agent`. ONE shape validator (`farna.db.lifecycle_refs.validate_ref_entry`) owns kind/ref canonicalization, the source vocabulary, and status (`done`/`attempted`) for every surface.

Minting is owned by provenance: `caller`/`derived` refs mint journey rows at run creation and again at terminal finalize via a rank-guarded upsert (`agent(0) < derived(1) < caller(2)`: provenance only ever upgrades, never downgrades; `first_seen_source` is immutable after mint; `latest_*`/`run_count` stay owned by the finalize evidence CAS). `agent`-sourced refs are collected and stored on the run. With the org setting `work_item_agent_minting_enabled` off (the default), they are only confirmed against EXISTING journey rows (advisory, match-only) and never mint. With it on, a missing journey row mints an `agent`-provenance row subject to the per-org rolling budget (`FARNA_CONTROL_AGENT_MINT_BUDGET_LIMIT`, default 500 per `FARNA_CONTROL_AGENT_MINT_BUDGET_WINDOW_MINUTES`, default 60); a dismissed tombstone still suppresses the mint, and an existing row only receives a rank-0 no-op write, so agent provenance can never upgrade or downgrade it. Suppressed agent mints are counted. Coalesced deliveries merge refs into the surviving run with the same rank-guarded union and re-mint newly-seen entries.

Completeness over precision: the unified cap (`work_item_refs_cap`, env `FARNA_CONTROL_WORK_ITEM_REFS_CAP`, default 100, clamped to [1, 100000]) refuses caller-provenanced refs over the limit at admission (HTTP 422 on the REST create-run and rerun routes, a structured `work_item_refs_cap_exceeded` error on MCP `trigger_pipeline`) and bounds self-report normalization, the finalize merge, and node-input injection with one value; cap drops drain lowest-provenance first (agent → derived → caller, then array position) and are counted. Pipelines declaring `work_item_refs_required: true` in `run_context_defaults` refuse a delivery that supplied no refs: HTTP 422 with a `work_item_refs_required` error on the MCP and webhook paths, and a 422 whose detail is prose on the REST path (reject-and-retry for webhooks, not acked-as-accepted).

Nodes opt in to reading the run's refs by declaring a `work_item_refs` input property in the node's `input_schema_json`: the create-time refs are injected read-only as a `{{ work_item_refs }}` template variable at node start (a read failure degrades to fewer refs, never a failed node). Journeys carry `provenance` + `first_seen_source` columns (baseline migration `0350_baseline_schema.py`; `runs.work_item_refs` containment is served by the existing partial GIN index) and the refs pipeline emits OTel counters (`modulo_work_item_refs_by_source_total`, `..._unknown_source_total`, `..._shadow_strip_hits_total`, `..._malformed_total`, `..._cap_dropped_total`).

### WebSocket event flow

```
LangGraph astream_events()
  → Per-run event broker (in-process pub/sub)
    → WebSocket connections subscribe (per Vue tab)
    → MCP SSE connections subscribe (per LLM client)
```

In multi-worker deployments: Redis pub/sub replaces in-process broker.
On reconnect: client re-fetches current state via `GET /api/v1/runs/{id}`, then replays missed events via `?since_event_seq=N` (ring buffer, 100 events).

## Database Schema

### Core entities

```
Organisation
  ├── User (org-scoped)
  │   ├── TeamMembership (user_id, team_id, team_role)
  │   └── ApiKey (user_id, role, key_hash)
  ├── Team (org-scoped)
  │   └── TeamMembership (as above)
  ├── Pipeline (org-scoped, optional owner_team_id, visibility)
  │   ├── PipelineSnapshot (immutable, run-start freeze)
  │   ├── Trigger (pipeline_id, trigger_type, config_json)
  │   ├── PipelineEdge (pipeline_id, source, target, edge_type, hitl_review_config, max_iterations, default_target)
  │   └── Run (pipeline_id, snapshot_id, status, state machine)
  │       ├── hitl_claims (run_id, review_id, claimed_by, claim_token, expires_at)
  │       └── TriggerEvent (trigger_id, validation_result, run_id)
  ├── Stage (org-scoped, optional owner_team_id, visibility)
  ├── Schema (org-scoped)
  │   └── SchemaVersion (schema_id, version, definition_json)
  ├── Agent (org-scoped, soft-deleted; slug, kind, current_version_id)
  │   └── AgentVersion (published v1.., immutable; legacy prompt_version_history retained)
  ├── ConnectorInstance (org-scoped, optional owner_team_id)
  ├── ModelBackend (org-scoped)
  ├── EnvironmentProfile (org-scoped)
  ├── LibraryPrimitive (org-scoped, primitive_type, content_json)
  ├── AuditEvent (org-scoped, immutable)
  ├── Check (org-scoped)
  ├── FeedbackRecord (org-scoped, run_id, node_id)
  └── VariantGroup (org-scoped, run comparisons)
```

### RLS enforcement

Every table carries `organisation_id`. Row-Level Security is enforced via `SET LOCAL app.organisation_id` inside transactions. The session pool resets org context on checkout. LangGraph checkpoint tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) do not have RLS – this is a known gap for SaaS (V2).

### Agent versions (FAR-3516)

Existing inline Agents are backfilled by migration `0401_farna_agent_backfill` into one published `agent_versions` row (`version_no = 1`, `kind = 'inline_llm'`, `source = 'migration'`) that preserves the existing agent id and copies every frozen inline field (`prompt_template`, `model_backend_id`, `agent_commands`, `token_budget`, `parameter_schema_id`, input/output schema pins, `schema_profile`, `required_environment_capabilities`) together with the canonical resolved-model and runner-bundle digests; missing slugs are assigned collision-safely per organisation. `agents.current_version_id` points at that frozen row, legacy columns stay live, and `prompt_version_history` is left as legacy compatibility data (not copied into versions; no earlier versions are fabricated). The backfill is idempotent and does not import the live resolver. Legacy Agent CRUD helpers (`create_agent`, `update_agent`, `add_prompt_version`, `rollback_prompt_version`) and the direct Agent write paths (graph `agent_commands` sync, collection-upgrade reconciliation, demo seed) dual-write a new published version (`source = 'authored'` or `'library'`) from the same frozen canonicalisation in `db/crud/agent_version.py`; `update_agent` takes a bounded row lock before allocating the next version. Legacy Agent deletion (`delete_agent`) is a soft delete so versions remain replayable. Organisation purge and collection uninstall of an unmodified installed agent purge the target agent versions through the transaction-local purge setting honoured by migration `0402_agent_version_purge_triggers` (and clear `current_version_id`/cross-agent parent links), then remove the agent; organisation purge also removes snippet versions, snippets, folders and tags under the same purge-aware mechanism. Schema, parameter-schema and model-backend deletion guards plus housekeeping scans count soft-deleted agents and version references. The `farna_agents` Community behaviour flag (default off, org-admin settable) and its `resolve_farna_agents` resolver are installed as the transition gate; while off, Agent read responses and inline/sandbox node execution keep the legacy path, and when on the Agent create/update responses are built from the current published version. Version-based GET/list reads and the remaining resolver surface land with the later API slice.

### Key constraints

- `(trigger_id, payload_hash)` unique on `webhook_dedup_hashes` – deduplication window
- `(run_id, review_id)` unique on `hitl_claims` – one claim per gate per run
- SchemaVersion deletion protected by active agent/pipeline references
- ModelBackend deletion protected by active references (soft-delete via `status: deprecated`) – agent_runner_bindings carries RESTRICT FKs, so a bound backend cannot be deleted while any agent binding references it (the CRUD pre-delete inventory reports "in use by N agents"; the FK is the race-proof backstop)

### Per-agent runner bindings (Model Backends, FAR-592 / D6)

Model Backend credentials are configure-once-reuse-everywhere: an agent declares **runner bindings** (`agent_runner_bindings`, org-scoped table behind `rls_org_isolation` + RLS grants) of the shape `{model_backend, target_env_var, source_field}`. At provision time, in the runner dispatch path, a fresh short-lived `ModelBackendHub` resolves ONLY the referenced backends, decrypts via the secrets backend, seals the credential into the per-run egress broker token, and is explicitly disposed. Node `env_vars_extra` still merges last and the node still wins for non-provider variables (the PR Reviewer's `GITHUB_TOKEN` override keeps working). The job container never receives the provider credential itself: it receives only the short-lived, audience-bound, run-scoped broker token. Bindings whose target env var has no mediated provider endpoint, and runner bindings on script-mode sandboxes, are refused with `egress.broker_binding_unsupported` rather than silently dropped.

Tier applicability: bindings resolve on container/workspace tiers (the credential stays host-side on the egress broker); the Local (host-subprocess) provider refuses at provision time (typed error, `sandbox.tier_refused`) unless the profile's `config_json.allow_runner_env_bindings` is set. Resolution failure is a first-class retryable error (`sandbox.binding_resolution`) whose rate is the D6 rollback trigger. The refusal is terminal end-to-end: the runtime retry/compensation machinery treats `SandboxTierRefusedError` as never-retryable, the executor's run-level handler terminal-fails it directly (before the transient requeue machinery), and the pipeline `retry_policy` gate is skipped for it – a deterministic refusal is only ever resolved by reconfiguration, never by re-dispatch. Bindings accept **org-visible backends only** (`visibility = 'org'`): a save referencing a missing or team-visible backend is rejected with 400 ("bindings accept org-visible backends only"); team-visible backends are a share surface, not a credential source for another agent. Loading a provided-but-unresolvable environment profile also fails CLOSED (refusal) rather than defaulting to the open tier.

The posture for bound values (distinguish from the FAR-296 per-run minted key): the value is a standing user-configured provider credential retained host-side on the egress broker and injected by the control-plane proxy route after token verification — it is not readable by the job container. Mitigations: bindings may never target a Farna Control-reserved var (`RESERVED_ENV_VARS` + `FARNA_CONTROL_*` / `GIT_*` – a tested, named denylist; the denylist limitation documented), every resolution is audit-logged without values, save-time validation covers name shape/uniqueness/source-field surface, and manage endpoints sit behind the elevated `model_backend.binding.manage` permission. Docs recommend a dedicated restricted runner key per backend. Related org-secret machinery (`env_vars`, `{{ secrets.* }}`, `env_vars_extra`) stays the org-secret alternative; D6 serves per-agent Model-Backend credentials – a different source, not a replacement.

### Model-endpoint profile bindings (EGRESS-03)

The model-endpoint port exposes two real endpoint-profile bindings behind one closed configuration schema (`farna.endpoint_profiles`): `direct_provider` (an OpenAI-compatible provider, optionally with a validated provider base URL override) and `gateway` (an operator-supplied LiteLLM-compatible gateway base URL). The production selection path is the pipeline's `config_json.endpoint_profile`: the REST create/update route validates and normalizes it against the closed schema fail-closed (422 on an unknown profile, unsupported provider or rejected endpoint), GraphValidator rejects an invalid declared selection at graph save and run validation (`ENDPOINT_PROFILE_CONFIG_INVALID`), pipeline snapshot creation freezes `config_json` onto `pipeline_snapshots.config_json`, and run-binding mint validates the frozen selection again and pins the normalized profile in the `model_endpoint` slot snapshot (`binding_config.endpoint_profile`) with the corresponding named binding's adapter manifest. The per-run broker token seals the pinned profile (`epr`) and the sandbox broker token mint reads it from that slot; the broker proxy routes the upstream call to the selected profile's base URL with its timeout, and the observed `model_call_metadata` capture records the profile name only when a profile was sealed (never a fabricated default). The SSRF floor and the profile validator share one permitted-networks function: a validated loopback gateway/provider endpoint passes that loopback allowlist to the pinned client, so a self-hosted loopback gateway accepted at bind time is reachable at connect time while every other destination keeps the default SSRF floor. Both profiles pass the conformance kit, real loopback live parity and a single-seam swap proof that changes only the model-endpoint slot.

### Org-vault secret reference writes (`secret.use`, FAR-3523)

Persisting an org-vault secret reference is gated systemically by the operator-level `secret.use` permission (`backend/src/farna/core/secret_use.py`). The gate applies after mask resolution to agent version `secret_refs` (REST and MCP), pipeline graph node `env_vars` (REST graph/update/node conversion/snapshot rollback/clone/MCP), composite-template sub-graph nodes, environment profile `secret_refs`, library primitive content authoring/copy, library/bundle install and workflow import, snippet version bodies, and `farna-control apply`. Agent-row updates that change a bound pipeline node's delivery context (including clearing a nullable prompt, commands, model/parameter binding or schema profile, prompt apply/rollback, installed-collection upgrade reconciliation of an unmodified Agent, and including composite-template subgraphs bound to the Agent) check each bound graph's secret references; a graph-save Agent-command sync enforces the same check against every pipeline and template sharing the Agent before rewriting the shared row. Environment-profile dependency scanning resolves both a node's explicit `agent_version_id` and its `agent_id` current version on pipeline and template nodes. Registry primitive downloads are imports and require `secret.use` before creation, and soft-delete restore endpoints for pipelines, library primitives, composite templates and environment profiles require it before reactivating stored resources, even when the restored content carries no secret reference. Viewer and runner never hold `secret.use`; a grant-bearing API key must list it explicitly, and key minting cannot exceed the caller's own effective role (the lower of live membership role and the calling credential's clamped role) or grant set. An operator-role legacy key holds it through the role bundle, and `api_key_created` records `secret_use_granted` when a minted key holds it.

Existing exact stored bindings are grandfathered only by the migration stamp in `secret_ref_grandfathers` (migration `0395_secret_use_grandfather`); an agent-version child inherits its ancestors' effective stamps through the parent-version chain. The same migration appends an audited `secret_use_key_granted` event per pre-existing active operator role-bundle API key (and grant-set key already listing `secret.use`) recording the decision to grant it `secret.use`. Every key-minting surface, including the admin default-key regeneration endpoint, emits `api_key_created` carrying `secret_use_granted` when the minted role/grants hold `secret.use`. A write without `secret.use` may retain only an exact, stamped, unchanged binding (including the exact masked echo returned by a read) with the normal update permission. Any new binding, changed key or target, new resource/version/node, copy/fork/import, publish/restore/rollback introduction, or `farna-control apply` request (the CLI sends the `X-Farna-Control-Apply: cli` header, and an API-key pipeline `PATCH` is never grandfathered server-side regardless of the header) requires `secret.use`. A delivery-context change for a bound secret (`agent_commands`, node command/script/prompt/capability configuration, image/profile/network/persistence settings, injected env mapping or target) also requires `secret.use`; an environment profile delivery change also checks graph and composite-template nodes, agent version secret references and dependent agent-bound nodes that inherit the profile.

Denied writes are audited as `secret_use_denied` with the actor, surface, operation, resource, reason, target/node and secret key names only - never a secret value. Runtime org-vault resolutions are audited as `secret_resolved` with the run id, node id, secret key name and outcome (resolved or missing), never a value. Workflow export strips `{{ secrets.KEY }}` env references and records a `secret_reference` redaction so portable bundles carry no secret references.

## Authentication & Authorization

### Authentication methods

| Method | Status | Use case |
|--------|--------|----------|
| JWT (access + refresh) | Alpha | Browser UI sessions – 15-min access, sliding 24-h refresh (idle-logout window; configurable 1–168h via `FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS`) |
| API key (bearer token) | Alpha | CI/CD, MCP clients – scope-aware role ceiling (`org` keys: operator/runner; `user` keys: the owner's live role, including admin) + caller-scoped (`org`/`user` scope axis, ADR 030) |
| Basic Auth | Alpha | Multi-user alpha (`FARNA_CONTROL_USERS` env var) |
| OAuth 2.0 (authlib) | V1 | MCP clients (PKCE, exact redirect_uri) |
| OIDC / SAML 2.0 | V1 (team) | SSO with JIT provisioning |
| SCIM 2.0 provisioning | Disabled (planned for Beta) | IdP-pushed users and groups. Built and tested behind `/scim/v2/*`, but the router is mounted only when `FARNA_CONTROL_SCIM_ENABLED=true` (default off), so the routes and OpenAPI paths do not exist in a shipped deployment. Enabling it requires an explicit `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`; there is no first-org fallback. |

### JWT Security

- Access tokens: 15-min expiry
- Refresh tokens: sliding 24-h expiry by default (configurable 1–168h via `FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS`), rotated on use (each rotation mints a fresh token with the full lifetime, so this IS the idle-logout window: a session abandoned longer than the TTL cannot refresh and is logged out)
- Algorithm pinning: `HS256` only – `none` and other algs rejected
- SECRET_KEY: minimum 32 bytes (256 bits) – refused at startup if insufficient
- Token family invalidation on revocation
- WebSocket auth via short-lived opaque `ws-token` (60s TTL, single-use, in `Authorization` header, never query string)

### API keys

Format: `mk_<lookup_prefix>_<random_secret>`. Stored as SHA-256 hash. The role ceiling is split by credential **provenance**, not transport: an **org-scoped** key (org-wide, team-scoped, service-owned or per-run; such a key is an unattributed machine identity) is capped at `operator` (trigger runs, approve HITL) and `runner` (trigger runs, read-only); a **user-scoped** key is human-linked and carries its owner's **live** org role, including `admin` (ADR 047 re-reads the role on every call, so a demotion or removal degrades/revokes the key). An admin action taken with a user-scoped key is audited against the human owner, not a generic `api_key` principal. Keys shown once at creation. Listing API keys requires an operator or admin role because the response includes account attribution (`account_kind` and `account_display_name`) and the account email for human owners only; service-account email is always `null`. List and MCP responses never include the raw key value, hashed secret, or any other secret material. Internal per-run sandbox keys (`run:<run_id>:node:<node_id>`, role `runner`, org scope, short TTL, linked to the run by `run_id`) are lifecycle credentials minted by `core/credential_issuer.py` for every sandbox dispatch, validated only until expiry, revoked at run finalization and by the compensating sweep (`auth/api_key.py::revoke_run_api_key_sweep`), and excluded from the user-facing API key listing on both REST and MCP (`auth/api_key.py::list_api_keys` filters by `run_id` and the internal name shape, so an expired or orphaned key stays hidden). Lifecycle changes to a user-scoped key are owner-bound: a key owner at or above the runner permission floor (update requires `api_key.update`, revoke requires `api_key.revoke`) may update or revoke their own key, the admin override is the dedicated admin-only `api_key.manage_any` permission key, and a different non-admin caller is denied before the mutation (HTTP 403 on REST update/revoke, `insufficient_scope` on MCP revoke); missing or partial actor context fails closed. Org-scoped and service-account keys retain their existing management behaviour, and all successful lifecycle changes keep the existing audit attribution. KEYS-05 lifecycle automation runs hourly in the system cron: a key with `rotation_interval_days` is rotated once `rotation_due_at` passes (the replacement preserves owner/role/scope/grants and receives a fresh lifetime; the old key is revoked with `key_rotation` and each rotation is committed per key BEFORE its one-time secret is emailed to a live human owner or the org's active human admins — if SMTP is unconfigured or delivery fails, compensation restores the old key and drops the undelivered replacement so the old key stays active, and a later key, notice or audit failure cannot roll back a rotation whose email was sent; the secret is never persisted or logged), active keys inside the seven-day expiry window receive one metadata-only in-app notice stamped `expiry_notice_sent_at`, and active keys whose owner is no longer an active identity are reported as orphaned and revoked with `account_decommissioned`; the orphaned-key report carries one provenance record per emitted field, keyed by the emitted field name (observed key facts including owner_kind, expires_at and last_used_at; derived masked prefix and identity reconciliation; unavailable owner/timestamp facts with a reason; and report-level records for organisation_id, generated_at, keys_evaluated, active_identities, orphaned_keys and reconciled_active_keys). The orphaned-key report is exposed read-only over MCP (`get_orphaned_api_keys`), the rotation policy can be set at MCP key mint or via `set_api_key_rotation_policy`, and the hourly system cron writes one metadata-only `api_key_lifecycle_run` system audit event per acting organisation in its own transaction after the lifecycle actions commit (an audit-append failure is logged and counted without undoing a rotation whose email was already sent, and a later rotation or expiry-notice stage failure is logged and reported in `failed_stages` without discarding earlier committed actions). Identity-provider (SCIM) deprovisioning revokes the account's live keys in the same transaction as the membership tombstone through `db/crud/api_key.py::revoke_keys_for_deprovisioned_identity`; the orphaned-key report (`auth/key_lifecycle.py::build_orphaned_key_report`) reconciles owners against active identities and never reads or returns key material.

Every key carries a **caller scope** (`scope` column, immutable post-mint):
`org` (org-level machine identity, the historical default; includes
team-scoped and per-run sandbox keys) or `user` (a per-user key that acts as
its creator's identity and is quota'd to 10 active per account). User-scoped
minting is REST-JWT-only (Settings > MCP create dialog or
`POST /api/v1/api-keys`), gated by the org `user_scoped_mcp_keys` flag
(ADR 030); the MCP `create_api_key` tool mints org-scoped keys only. MCP tools whose permission key ends in `.self` (e.g.
`get_hitl_email_alerts`) are caller-scoped: they target the caller's own
account and are denied under org-wide/run-scoped keys. Key lifecycle events
are audited (`api_key_created` / `api_key_revoked`) on both the REST and MCP
surfaces with `auth_type` / `key_scope` / masked-prefix payload stamps.

**Service accounts (FAR-1478, ADR 056 / 058).** A service principal is a
first-class `accounts` row (`kind='service'`, carrying no email, password or
SSO identity – structurally unreachable by every login/invite/SSO/SCIM path,
FAR-1385 slice 1; `accounts.kind` itself is immutable after insert, enforced
by the `trg_accounts_kind_immutable` DB trigger, so a human row can never be
flipped into a service row – or vice versa – by any writer). Org admins
provision, read, list, rename and decommission them at
`/api/v1/service-accounts`; an `admin` org-role grant on a service
principal is rejected with 422 at the surface and structurally refused by a
DB trigger (`trg_org_memberships_service_role_ceiling`, in the baseline migration `0351_baseline_rls.py`) – the
role ceiling is `operator`, never admin. Service accounts hold team
memberships through the normal team surface (team roles never include admin).
Keys minted for a service principal are OWNED by it (`org_api_keys.account_id`
is the service account, never the minting human): a human admin bootstraps one
via `POST /api/v1/service-accounts/{id}/keys`, and the service principal
mints its own with its own `mk_` credential (MCP `create_api_key`, or the same
endpoint acting as the principal itself – a key may only mint keys for its own
principal). Service-owned keys are capped at **365 days** (ADR 058's tiered
TTL – the service half of the 365d-service / 90d-user-scoped resolution),
enforced at the `create_api_key` AND `update_api_key` choke points so every
surface – mint and extension alike – refuses the same way (a mint-only cap
would let any runner/operator extend a service-owned key arbitrarily via
`PUT /api/v1/api-keys/{id}`). Decommission is explicit and one-way: it stamps
`accounts.decommissioned_at` (CHECK-restricted to service rows), tombstones
the org membership, flips `active` off and bulk-revokes every live key – a
service account survives human offboarding and is retired only by that
deliberate act; the human user-admin surface refuses service targets that are
members of the caller's org (non-members surface as 404 first, so the
rejection never discloses a cross-org service account).

**Grant-sets on API keys (FAR-1477, ADR 058; flag `api_key_grants`, default OFF).**
`org_api_keys.grants` is a nullable, space-joined list of `PERMISSIONS` keys,
tri-state: `NULL` = legacy role-bundle behavior (unchanged), empty = explicit
deny-all, a list = the exact set. Enforcement is
`effective = grants ∩ bundle(live_role)` on both the REST resolver
(`_assert_tenant_permission`) and the MCP chokepoint (`resolve_tool_access`);
the grant leg only ever narrows and is not lifted by the authz kill switch.
Minting (`POST /api/v1/api-keys` with `grants`) caps requested grants to the
caller's LIVE capability and rejects non-delegable keys. Delegability is a
single registry-level flag, `farna.auth.permissions.is_delegable`, read live
at enforcement and mint time (never-grantable: `api_key.*`, `oauth.client.*`,
`system.*`, `org.delete`, break-glass controls; HITL decision permissions are
registry-delegable, while the gate's `human_only` policy and the MCP
human-linked-authority flag control whether a credential may act); OAuth scopes
and principals must consume it rather than keep a second list. With the
flag OFF a grant-bearing key is denied (401), never widened to its role, and
`grants` on mint is rejected (422). With the flag ON, user-scoped keys default
to and are capped at 90 days. Grants are immutable after mint. The MCP
`create_api_key` tool accepts the same optional `grants` (always an org-scoped
key, so no 90-day user-key TTL) and runs the same mint cap and flag gate as
REST. The Settings > MCP create-key dialog offers a grant picker, sourced from
`GET /api/v1/api-keys/grantable-permissions` (delegable permissions only,
empty with the flag OFF); it omits `grants` unless the user restricts the key.
Privilege helpers that gate admin/operator-only extras inside a route (cost
breaker, guardrail strip, HITL weakening, In-Dev reveal) also require the
matching permission (`cost.manage`, `guardrail.manage`, `pipeline.graph.update`,
`*.list.in_dev`) in the grant-set when the key carries one; a malformed
grant value is denied, never read as unrestricted. The grant decision is carried
into the service layer: for REST callers `replace_pipeline_graph` and
`rollback_to_snapshot` compute the final HITL-privilege and guardrail-admin
flags exactly as before (the live role re-read under the row lock stays
authoritative for REST callers, including upgrading a stale-low flag), then
apply the explicit `grants_deny_privilege` / `grants_deny_guardrail_admin`
parameters, which can only NARROW the result and so a live admin role never
overrides a grants denial (an admin-owned key holding only
`pipeline.graph.update` cannot strip a guardrail binding). The grant flag and
grant-set are resolved after the key-validation DB session closes (never nested
inside it, to avoid holding two pooled connections per request). A transient
failure reading the flag for a grant-bearing key (the strict read propagates the
registry's org-override read error instead of treating it as OFF) answers 503
(not 401) on REST and a retryable denial on MCP; NULL-grants keys never read the
flag. Long-lived MCP connections re-run the grant resolver on every
re-validation. **Rollback caveat:** a key minted with grants (non-NULL
`grants`, including the empty deny-all) becomes a full-role key if code older
than this change ignores the column or if the column is dropped. Migration
0281's downgrade therefore refuses to run while any grant-bearing key exists.
Before rolling code back below this change, turn the `api_key_grants` flag off
and revoke every grant-bearing key. Minting reads the flag strictly: a transient
read failure answers a retryable 503 instead of silently skipping the grants
gate or the 90-day user-key cap. A grant above the key's own minted/live role has no effect,
since `effective = grants ∩ bundle(role)`; the mint cap checks the minter's
capability, not the new key's role. **Known REST/MCP asymmetry (open design question):** over MCP
every read-only tool is gated by the single coarse `resource.read_only` key,
not the fine-grained REST read keys (`pipeline.list`, `pipeline.graph.read`,
...), so MCP reads are all-or-nothing per grant-set; REST enforces the fine keys.

**Read-credential allowlist and justified additions (FAR-2727 / FAR-3769).**
Read routes should normally accept an `mk_` org API key; widening the route is
the default fix. A read that is deliberately not `mk_`-capable must be declared
in `backend/tests/unit/api/read_credential_jwt_only_allowlist.txt` as
`<kind>\t<method>\t<path>\t<reason>[\t<owner>]`, and the file header freezes the
four-way route counts (`read routes total = jwt_only + shared_secret +
any_credential + public/exempt`, with `jwt_only` and `shared_secret` pinned to
the parsed entries). The FAR-2699 ratchet guard
(`scripts/run_check_ratchet_baseline.py`) treats an added route, or a kind
change on an existing route, as a loosening against the base revision. A
genuinely new human-only / non-`mk_` admin read has one narrow path: add a
five-field `jwt_only` entry with a non-empty reason and named owner, update
`jwt_only` and `read routes total` together so the frozen header stays
consistent, and obtain the human-applied per-PR GitHub label
`read-credential-addition-approved`. CI reads that label from the trusted
`pull_request` event payload and binds the approval to that event's PR number
(`pull_request.number`; a payload without a positive PR number fails closed,
and only `pull_request`/`pull_request_target` events are approval-bearing). The
merge train cannot see a single PR's label, so it accepts approval only
through the `approved_read_credential_addition` caller input (default empty):
a JSON array of `{"pr": <PR number>, "routes": ["<METHOD> <path>", ...]}`
objects binding each explicitly approved `(method, path)` entry to its owning
PR. The guard approves only those exact added entries; a branch-wide boolean
or bare label is rejected as malformed, and a malformed event/marker fails
closed. The approval is per-PR and outside the diff. Removing the label
reverts to shrink-only and the same addition fails; a label on another PR does
not approve this diff, and on the merge train one labelled PR cannot authorise
another PR's added route because every approved route names its owning PR. A
kind change on an existing route and a new `shared_secret` route outside
`/scim/v2/` always fail, even with the label (the sanctioned SCIM
shared-secret addition is unchanged). An approved addition is printed as an
`ALLOWED ADDED jwt_only ... via PR approval label ... for PR #<number>; owner
...` evidence line on the PR event path, or `... via
RATCHET_READ_CREDENTIAL_ADDITION_APPROVED approval marker for PR #<number>;
owner ...` on the merge-validation path. Precedent: FAR-3752 folded a new pre-auth
error read into an already-listed route because no sanctioned addition path
existed then; that was a workaround, not the fix — it hid a new read under an
existing entry instead of declaring the route on its own with a reason, owner
and human PR approval.


### Row-Level Security

All tenant isolation is at the database layer via `SET LOCAL app.organisation_id` inside transactions. Every query runs within the org scope. This prevents cross-tenant leaks even if application-level scoping is bypassed. Team-visibility resources return 404 (not 403) for non-members – no existence enumeration.

### Soft-Delete Scoping (FAR-1025)

Soft-deleted rows (models inheriting `SoftDeleteMixin`) are **automatically excluded** from every ORM SELECT via a global `do_orm_execute` listener registered at startup (`farna.db.soft_delete`). The listener injects `WHERE deleted_at IS NULL` through `with_loader_criteria`, so new read paths automatically exclude soft-deleted rows without requiring an explicit hand-written predicate.

**Every model with a `deleted_at` column MUST inherit `SoftDeleteMixin`.** This is enforced by the architecture test `tests/architecture/test_soft_delete_mixin_coverage.py`, which enumerates all registered mappers and fails CI if any model declares `deleted_at` without the mixin. The mixin provides the column definition (`DateTime(timezone=True), nullable=True, default=None`), so normalized models remove their locally-declared `deleted_at` to avoid duplication.

**Opt-out convention:** Legitimate read paths that must see soft-deleted rows (restore flows, historical lookups, purge operations, version resolution) opt out per-statement:

```python
from farna.db.soft_delete import include_soft_deleted

stmt = include_soft_deleted(select(Model).where(Model.id == uid))
```

Or equivalently:

```python
stmt = select(Model).where(Model.id == uid).execution_options(include_deleted=True)
```

The opt-out is scoped to the individual statement and does not leak across concurrent operations on the same session. Existing hand-written `deleted_at.is_(None)` predicates are now redundant but harmless: they are left in place to avoid risky churn.

**CRUD `include_deleted` parameter pattern:** CRUD functions that accept `include_deleted: bool = False` must bridge to the opt-out when `include_deleted=True`:

```python
if include_deleted:
    stmt = include_soft_deleted(stmt)
else:
    stmt = stmt.where(Model.deleted_at.is_(None))
```

Without this bridge, `include_deleted=True` becomes a no-op because the global filter still injects `deleted_at IS NULL`.

### Run-Execution Service Identity (ADR 038)

When a pipeline runs, the run executes with the **pipeline owner's authority**, not the triggering user's grants. This is a service identity scoped to the pipeline's `owner_team_id` (or the org when `owner_team_id` is NULL).

**Key properties:**

- The only user-facing access check is "can you trigger this pipeline?" (the `trigger_run` team gate). Once triggered, the run inherits the pipeline owner's identity.
- Referenced resources (schema, connector, model backend, agent) are usable by the run **regardless of the triggerer's direct access**. The engine resolves the pipeline's team membership to determine which resources the run may access.
- **Secrets are brokered**: injected into the run environment by the engine, never readable by the user. A user gaining pipeline access must never gain secret read access.
- A run may only use secrets scoped to the **pipeline's owner team**; cross-team secret use requires moving the secret to an org-visible scope.
- `runs.owner_team_id` is **metadata** (for dashboard aggregation), not a security control. Run access is derived from pipeline access; runs do not need their own team gate.

See ADR 038 (rbac-security-boundary) for the full decision.

### Folder Security Model (ADR 038)

`PipelineFolder` is **organization-scoped only**: it has no `owner_team_id`, no `visibility`, and no security cascade. Pipeline ownership is explicit on the pipeline itself (`Pipeline.owner_team_id`), not inherited from a folder. Folders are a UI organization concept, not a security boundary.

This is an explicit decision: any future proposal to add folder-level security (inherited ownership, visibility cascading, team-scoped folder access) must address ADR 038's rationale for rejecting folders-as-security. See ADR 038 for the full reasoning.

### MCP Scope Enforcement – Dual Layer

1. **Token middleware** – validates required scope on every request
2. **ViewModel command layer** – re-validates scope for every command

Both layers must agree. This prevents scope bypass via routing misconfiguration.

### Rate limiting

Hardcoded sliding-window rules enforced by `RateLimitMiddleware` (see `backend/src/farna/api/middleware/rate_limiter.py`):

| Path prefix | Limit | Window |
|-------------|-------|--------|
| `/api/v1/auth/demo` (demo auto-login) | 10 per IP | 1 hour |
| `/api/v1/runs` | 60 | 60s |
| `/api/v1/triggers` | 100 | 60s |
| `/api/v1/errors/ingest` | 10 | 60s |
| HITL review actions (`/api/v1/runs/{run_id}/hitl/{review_id}/{action}` and `/api/v1/runs/{run_id}/manual/{review_id}/submit`, POST) | 20 per user (aggregate) | 60s |
| `/mcp` | 200 | 60s |
| Auth endpoints (`/api/v1/auth/`) | 10 attempts | 60s (configurable via `FARNA_CONTROL_AUTH_MAX_ATTEMPTS` and `FARNA_CONTROL_AUTH_WINDOW_SECONDS`) |

Pre-auth anonymous GETs have their own enumeration-defence rules (FAR-856 / FAR-1978 / FAR-2059), all 60/min per IP: `/api/v1/auth/login-context`, `/api/v1/auth/org-login/`, `/api/v1/auth/sso/providers`, `/api/v1/auth/oidc/` and `/api/v1/auth/saml/`. The demo auto-login rule is declared first so no later prefix can shadow it.

Redis-backed sliding window (ZADD + ZREMRANGEBYSCORE). When Redis is unavailable the registry is a no-op limiter that allows every request, except the demo rule, which falls back to a process-local token-bucket floor (10/hour) that survives both a missing Redis and a runtime registry failure. The per-IP auth backoff requires Redis and is disabled without it (`FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED`). Separate application-level limits use a per-process `TokenBucketRegistry` (the MCP `trigger_pipeline` 60/min and HITL-decision limits, and the guardrail-override limit).

Password login has a second, independent brute-force dimension that does not depend on Redis: a **per-account lockout** stored in PostgreSQL (`login_lockouts`, `backend/src/farna/auth/login_lockout.py`, migration `0393_login_lockouts`). Rotating source IPs cannot bypass it because every attempt for the same normalised email counts against one account-level counter. The key is a SHA-256 hash of the trimmed, lower-cased email address, so the table never stores the address and an unknown email is tracked identically to a real account; a locked account answers `429` with `Retry-After` (and the same generic message) for both, so the lockout is not an enumeration oracle. Each attempt is recorded atomically under a row lock before password verification, so parallel guesses cannot exceed the threshold; a successful login resets the counter and strike. Defaults: 5 failed attempts in a 900s window; the next attempt is refused with `429` and arms a 900s cool-down that doubles per repeat lockout (strike) up to 3600s, and the cool-down expires on its own. `FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_ENABLED` is the kill switch and the thresholds/windows are configurable via `FARNA_CONTROL_AUTH_ACCOUNT_MAX_ATTEMPTS`, `FARNA_CONTROL_AUTH_ACCOUNT_WINDOW_SECONDS`, `FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_SECONDS` and `FARNA_CONTROL_AUTH_ACCOUNT_MAX_LOCKOUT_SECONDS`. Live break-glass accounts are exempt from the per-account lockout (their random, non-discoverable addresses and high-entropy one-time credentials keep emergency recovery reachable without a practical enumeration oracle) but remain subject to the per-IP dimension. Each lockout trigger emits a `login_account_locked` audit event under the account's organisation (the earliest active membership) or the system org when no account resolves with an active membership, with the account id as resource and the email hash, strike count and cool-down in the payload (never the raw email), plus a structured log line. Because the state is in PostgreSQL, it survives a process or Redis restart; Redis per-IP backoff is ephemeral (the root compose Redis has no data volume, and the production compose Redis persists to a volume but runs `volatile-lru` under a maxmemory bound and relies on RDB snapshots, so it is not a durability guarantee for lockout state).

The HITL budget is AGGREGATE per identity (JWT user, API-key prefix, or IP) across runs, gates, review actions, AND both surfaces; the bucket key normalizes the whole variable tail (FAR-611), so rotating gates, runs, or actions cannot dodge the 20/min cap (the 2026-09-05 bulk-approve sweep spread 22 decisions across per-gate buckets and was never throttled). The manual-output submit route (`/runs/{run_id}/manual/{review_id}/submit`, an approve-capability HITL surface whose path has no `/hitl/` segment, shares the SAME aggregate bucket, so a sweep alternating `/hitl/` review actions and `/manual/` submits exhausts one budget. MCP review actions sit behind the general `/mcp` 200/min rule rather than the HITL rule; they are machine-surface, human_only gates are already denied there, and tightening the MCP budget is follow-up work if MCP-side sweeps ever warrant it.

## Deployment Architecture

### Modes

| Mode | Components | Use case |
|------|-----------|----------|
| **Native single-install** | Single host: API, workers, bundled PostgreSQL 16 and Redis 8 | Workstation or single-machine evaluation (ADR 031) |
| **Docker Compose** | Backend + Frontend + PostgreSQL 16 + (optional) Redis 8 + (optional) OTel stack | Single-server production |

Both modes run the same bundled stack on PostgreSQL 16, the lowest tested major.
PostgreSQL (tested server versions 16, 17 and 18) is the only supported runtime
database engine. SQLite is used only by the automated test suite and is not a
deployment backend (ADR 068; ADR 071,
`Repos/devtools/adr/071-supported-postgresql-range.md`, defines the tested range).

### Docker Compose

Compose files (`docker-compose*.yml` at the repo root; the non-default ones live under `deploy/compose/`):
- `docker-compose.yml` – full local stack, built from source (Postgres 16, Redis 8); the Python services run the code baked into the image
- `docker-compose.dev.yml` – live-edit override for `docker-compose.yml` (re-adds the `./backend/src` bind mount; see [Compose first-boot latency](compose-first-boot-performance.md))
- `docker-compose.local.yml` – with observability profile (otel-collector, Prometheus, Grafana)
- `deploy/compose/docker-compose.prod.yml` – self-hosted single-server production (prebuilt image)
- `deploy/compose/docker-compose.test.yml` – CI test environment

### Kubernetes (Helm)

A maintained, vendor-neutral Helm chart ships at `deploy/helm/farna-control/`
(validated end-to-end on EKS, FAR-1052, 2026-09-23). It deploys the Farna Control
stack; the Kubernetes runtime provider that runs agent workspaces as
long-lived pods also ships (FAR-1051) - enabled with
`FARNA_CONTROL_KUBERNETES_ENABLED` and selected per dispatch via an Environment
Profile with `provider_type: kubernetes`, so agents run under the customer's
ServiceAccount in their own cluster - and its kind conformance gate is green
(FAR-1053), while the scheduled managed-cluster leg has not run yet (its
kubeconfig secrets are not provisioned); see
`docs/deployment/k8s-conformance-parity.md`, or the public reader-facing
guide at https://farna.dev/control/docs/kubernetes. Docker Compose
(`deploy/compose/docker-compose.prod.yml`) remains the default self-hosted
install; the managed deployment path is Fly.io.

### Redis dependency

Redis is **required** for production: SAQ (the only dispatch path) uses Redis as
its job broker. Redis is also required for:
- Cross-pod coordination (cron triggers, polling, task queues)
- Distributed rate limiting (Redis token bucket)
- WebSocket event broker (Redis pub/sub)

Without Redis: SAQ dispatch, cron firing, and the scheduler are unavailable.
In-memory rate limiting and in-memory event broker are fallbacks for
non-production use.

### Scaling

- **Vertical**: Uvicorn worker processes (`uvicorn --workers`) for multi-core single replica
- **Horizontal**: deferred design work (PKG-10), not a Beta or v1 supported topology; the Beta proven shape is one host and one runner

### Deferred topologies

The Beta proven shape is Linux amd64, Docker Engine, Compose v2, one host, one
runner. Higher-availability and multi-host topologies are deferred design work
at the Later milestone with named requirements and a trigger to specify them;
they are not implied by the single-host Beta shape. No Beta or v1 surface or
claim states high availability: the copy and claim check in
`backend/tests/architecture/test_high_availability_copy.py` scans the
documentation (`docs`), buyer-facing frontend copy, the deployment tree
(`deploy`, including Helm, Compose and kind rehearsal entrypoints) and root
Compose files, operational scripts (`scripts`), CI configuration (`.github`,
including workflows and the pipeline heartbeat manifest) and the shipped plugin
(`plugins`),
`farna.topology_support` validates the deferred register and rejects a declared
packaging shape that states high availability, and a later topology ships with
its own support entry and its own recorded proof cell reference that resolves
to a passing proof cell declared in the version manifest. The register is documented in
[docs/product-map/infra/deferred-topologies.md](product-map/infra/deferred-topologies.md).

### CI/CD Pipeline

Hosted Ubicloud runners (ubicloud-standard-2). Workflows:
- Lint, type-check, unit test, frontend build, audit, and WCAG contrast test on every push
- Containers are built once and published to ghcr.io from `main` (a short-SHA tag plus `:latest`) or, on a release `cut` / `recut`, with versioned tags (`release-unified.yml`). Every GHCR push is gated by image smoke checks (for example `import farna` and `nginx -t`); the release path also checks `opencode --version` on the runner image. The publish path does not yet scan the built image - the trivy/grype image gates and cosign/SBOM attest are the D4 v1/CI follow-up item noted above (the Bundled Runner digest is baked at release time and gated by `scripts/check_released_runner_image_ref.py`). CI's Trivy check is a filesystem scan of the repository (dependency CVEs + misconfigurations), not a scan of the built images
- Staging smoke, WCAG, and regression suites share one dependency/browser setup while retaining separate result artifacts
- Release: Unified Pipeline (`.github/workflows/release-unified.yml`) owns `cut` / `recut` / `promote` / `dry-run`; it is `workflow_dispatch`-only and semver-driven. The promote path owns stable image and Helm publication; see `docs/release-process.md`

### Observability

OpenTelemetry-native. Default exporter: stdout JSON. Configurable OTLP/**HTTP** endpoint (HTTP/protobuf, port 4318) for Jaeger, Grafana Tempo, or any OTel-compatible backend; a gRPC endpoint on 4317 is not used by the shipped exporters. Optional LangSmith exporter. Pre-built Grafana dashboards for pipeline performance, HITL review, and cost tracking.

### Supporting Resources

- [System Requirements](./system-requirements.md) – minimum resources, supported databases
- [Configuration Reference](./configuration-reference.md) – full environment variable reference
- [Deployment Guide](./deployment.md) – production deployment instructions
- [Deployment Journeys](./deployment-journey.md) – three deployment paths
- [Upgrade Process](./upgrade-process.md) – upgrading existing deployments
- [Public Launch Checklist](./public-launch-checklist.md) – production readiness verification

---

## Design notes

Detailed design notes for cross-cutting work live under `docs/design/`:

- [E2B Provider-Conformance Rewire](design/e2b-provider-conformance-rewire.md) - inventory and flag-gated plan for moving the E2B managed-sandbox dispatch onto the RuntimeProvider contract (FAR-1050); slices R4 to R6 shipped and retired the flag
- [Execution Graph Composition](design/execution-graph-composition.md) - execution-graph composition ergonomics: routing and branching, fan-out/fan-in, conditional transitions, HITL as a step, and node-level tool and context scoping (FAR-402)
- [Feature Enablement](design/feature-enablement.md) - feature enablement and personal sidebar visibility: the enablement model, the admin and personal Features pages, disabled-state copy, and the demo treatment (FAR-3310)

### First-run onboarding: one canonical surface

First-run onboarding has exactly one canonical surface: the `FirstRunWizardModal`
rendered by the authenticated shell (`frontend/src/components/onboarding/FirstRunWizardModal.vue`).
It reads readiness from `GET /api/v1/onboarding/first-run`, records the caller's
own dismissal at `POST /api/v1/onboarding/dismiss`, runs the first agent against
the shipped Simplest Workflow bundle (one model backend, no connector or schema)
and shows the run evidence together with the runner prerequisite gate.

The legacy surfaces are retired. `/onboarding` redirects to `/`; the
`OnboardingWizard` view, `FirstRunFastPath` component, `OnboardingBanner`
checklist and `useOnboarding` store were removed with their specs, and the
legacy action routes (`GET /api/v1/onboarding/status`,
`POST /api/v1/onboarding/actions/{id}/complete` and `.../skip`) are gone. An
`/onboarding` bookmark resolves to the dashboard, where the first-run modal
opens if the caller still has an outstanding step. Two legacy rapid-start
helpers remain outside the wizard contract: `POST /api/v1/onboarding/seed-examples`
and `POST /api/v1/onboarding/starter-pipeline` (used by the e2e seeder).

## Architecture Decision Records

ADRs document key trade-offs and are maintained alongside this project's private development tooling (migrated out of this repo 2026-09-02, FAR-434).

| ADR | Title | Status |
|-----|-------|--------|
| 001 | Agent Execution Environment as a V1 Primitive | Implemented (provider/tier model superseded by ADR 029) |
| 002 | Multi-Backend Database Abstraction Strategy | Draft |
| 044 | Agent Dispatch Model | Supersedes ADR 001 |
| 003 | Packaging & Distribution Strategy | Superseded by ADR 031 |
| 045 | Agent as a Self-Contained Bundle | Accepted |
| 004 | User Offboarding Uses Deactivation (Not Hard Deletion) | Accepted |
| 046 | Agent Architecture: Two-Tier Orchestration + Execution | Superseded by ADR 029 |
| 005 | Self-Hosted Deployments Use One Org; Teams Are the Separation Boundary | Active |
| 006 | Dashboard Performance: Application Cache Over Materialized View | Active |
| 007 | Assistant UI Commands: Frontend-Mediated Browser Automation | Active |
| 008 | Core Shared Manifest: Single Source of Truth for Page Structure | Active |
| 009 | Frontend Monitor Backend Abstraction | Accepted |
| 010 | Integration Tier Classification (Native / Preview / In-Dev) | Accepted |
| 011 | Assistant Context Sources: Configurable Knowledge Domains with Progressive Disclosure | Active |
| 012 | Migrate to Managed Fly Postgres | Proposed – implementation deferred until production data warrants backups |
| 014 | Assistant Stream: JWT as MCP API Key | Accepted |
| 015 | Bundle Format v2 (YAML) | Accepted |
| 016 | Agent Log Observability | Accepted |
| 017 | Celery to SAQ Migration | Accepted |
| 047/018 | Centralized Authorization: Shared Permission Registry for REST + MCP | v9 – revised after 7 plan-review-iterate cycles |
| 019 | Cost Formula Engine + E2B Rate/Fallback Decision | Accepted |
| 020 | Analytics: run_daily_facts + typed-params query surface | Accepted |
| 025 | Generic REST Integration Connector | Accepted |
| 029 | Agent Execution Tiers + the Bundled Runner | Accepted |
| 038 | RBAC as a Security Boundary: One Rule, One Principal | Accepted |

Note: duplicate ADR numbers were resolved by FAR-1157 (devtools commit `b65b5de`): where two files shared a number, the later arrival was renumbered (003 Agent Dispatch Model → 044, 004 Agent as a Self-Contained Bundle → 045, 005 Agent Architecture: Two-Tier → 046, 017 Centralized Authorization → 047, 021 E2B Session Liveness → 048, 025 Live-Edit History + Release Channels → 049 and Execution-Graph Router/HITL Nodes → 050, 042 Managed Sandbox Adapter Pattern → 051), so each number now names exactly one ADR file (the keeper files: 003 Packaging & Distribution, 004 User Offboarding, 005 Single-Org Self-Hosted, 017 Celery to SAQ, 021 Worker Resilience, 025 Generic REST Integration Connector, 042 Governed Run Contract, which kept their numbers). Centralized Authorization still exists as two copies, `Repos/devtools/adr/047-centralized-authorization.md` (superseded by the canonical `Repos/devtools/adr/018-centralized-authorization.md`), so it is listed once above under the combined number 047/018.

## Import Contracts (enforced by import-linter)

`backend/.importlinter` is the sole source of truth for Python module boundaries. The
CI and pre-commit `lint-imports` command reads that file directly; there is no parallel
module manifest or graph scanner. The contracts are an incremental ratchet over the
current modular monolith, not a claim that the package has already been fully split.

The twelve current contracts are deliberately small and green against the existing tree:

| Contract name | Source | Forbidden or protected surface |
|---|---|---|
| API layer uses pipeline_engine, not LangGraph directly | `farna.api` | `langgraph` |
| Run lifecycle table is a dependency-free leaf | `farna.lifecycle` | `farna` |
| Connectors layer is independent of API | `farna.connectors` | `farna.api`, `farna.auth` |
| Core is zero-coupled to modulo-cloud | `farna.core`, `farna.api`, `farna.connectors` | `modulo_cloud` |
| OTel bridge does not import core business logic | `farna.otel_bridge` | selected `farna.core` packages |
| Core layer never sees FastAPI | `farna.core` | `farna.api` |
| DB layer has no business logic imports | `farna.db` | `farna.core`, `farna.api` |
| Connectors don't reach into core | `farna.connectors` | `farna.core` |
| Concrete runtime providers are only imported inside `core/runtime_provider` | `farna` | concrete runtime-provider modules |
| Shared utility package has an explicit consumer boundary | selected top-level packages | `farna.util`, imported only by listed consumers |
| Core controller imports no adapter (ARCH-01) | `farna.core` | `farna.adapters` (direct and indirect; zero exceptions) |
| Concrete adapters are imported only by the composition root (ARCH-01) | protected package | `farna.adapters`, imported only by `farna.composition_root` |

## Reference stack ports and adapters

The Beta reference stack splits each layer above the core controller into a port
contract (`backend/src/farna/ports/`), a concrete adapter (`backend/src/farna/adapters/`)
and a composition root (`backend/src/farna/composition_root/`). The core controller
(`backend/src/farna/core/controller/`) decides binding eligibility with
`decide_binding(manifest, probe, ...)`: it reads the manifest port, contract version
and declared capabilities plus the probe's observed capabilities, fail-closes on
missing required capabilities or probe/manifest mismatches, and records missing
optional capabilities as named deltas. It never reads adapter identity, and the
architecture suite's identity scanner rejects identity tokens in the core controller
package. `backend/src/farna/composition_root/execution_environment.py` is the only
importer of the execution-environment adapter and evaluates the sandbox-test
binding through that core decision before provisioning. Binding selection and
assembly for an installation happen only in the composition root:
`farna.composition_root.selection.select_execution_environment_provider` is the
sole production caller of `RuntimeProviderHub.resolve` (and its registration
lookups), and `farna.composition_root.installation.mint_installation_bindings`
selects, assembles and validates every bound slot. Every run-creation origin
converges on `create_run`, whose shared mint gate
(`farna.composition_root.binding_validation.validate_snapshot_installation_bindings`)
validates the frozen snapshot's bound profile before any run row is inserted or
job starts: a profile-less snapshot resolves the default `e2b` execution-environment
route and fails closed with `UnboundSlotError` naming the slot and requirement
only when that default provider is not configured or the hub cannot be built; a
non-UUID profile id, a missing profile row, or a provider the hub cannot resolve
fails closed with `UnboundSlotError` naming the slot and requirement, and an
ineligible capability binding fails closed with
`BindingRefusedError` naming the refusal, port, bound adapter and missing
capabilities; REST maps both to 409 via `mint_refusal_http` and the MCP
`binding_refused` detail uses the same named message, so both surfaced
contracts identify the refused port, missing capability and adapter. The validation module is
adapter-free so the DB seam can invoke the composition root without making
`farna.core` transitively import `farna.adapters`; the structural
manifest/probe view is shared with the execution-environment adapter through
`farna.core.runtime_provider.execution_environment_capabilities`. This covers REST manual and
rerun, MCP manual trigger, trigger test, webhook/replay/tracker intake,
cron/polling/ongoing fire jobs, agent signal, Slack app_mention, feedback
correction and variant weighted/batch runs; the dispatch-route resolution gate
stays as a second fail-closed backstop before a sandbox job starts. The
returned assembly drives the profile test's provisioning. Architecture tests
confine concrete adapter imports, adapter assembly calls and runtime-provider
binding selection to that package. The execution-environment adapter exposes
the closed capability manifest through
`RuntimeProviderAdapter.capability_manifest` (workspace create, exec, file
read, file write and teardown required; `log.tail` and `isolation.enforce`
provider-declared optional) and rejects an unknown capability, unknown contract
version or incompatible major version with the named capability-manifest
errors. Route resolution validates the selected provider against the required
capability set through the same binding decision and fails closed with
`SandboxCapabilityRefusedError` (code `missing_required_capability`) before a
route is returned; the run-scoped dispatch seam checks the frozen
execution-environment slot's pinned capabilities the same way before resolving
a route regardless of whether a profile is bound (a profile-less snapshot pins
the default E2B provider adapter), so a snapshot missing a required capability
refuses before any workspace or job is created (a selected live provider is
probed only, never provisioned).


Each run also records an immutable run binding snapshot (`backend/src/farna/binding_snapshot/`,
table `run_binding_snapshots`, migration 0385) minted inside `create_run` before the
first node executes: one row per closed port slot with the contract version, adapter
identifier/version/digest and manifest digest. Resolved capabilities are derived from the
real bound adapter where one exists: the execution-environment adapter manifest is derived
from the concrete runtime-provider class (so provider-declared optional capabilities such
as `log.tail` and `isolation.enforce` are recorded present, and only genuinely absent
contract capabilities become named deltas) and the concrete model-endpoint adapter's
declared capabilities (for example `completion.structured` is recorded present for
adapters that declare native structured output such as Anthropic and OpenAI-compatible
providers). The tracker and source-host slots bind the named Beta adapters (`linear` and
`github`) only from an active graph-bound configured connector of the matching type; with
no such bound connector they record the same honest unbound state as any other unbound
slot and never claim the reference capability surface. Slots with no bound concrete
adapter (the four non-overlay slots, plus an execution-environment slot bound to an
unresolved provider, or a model-endpoint, tracker or source-host slot with no binding)
record an explicit unbound adapter identity with no claimed capabilities and a named
`unbound` delta for every contract capability. A profile-less run pins the default
execution-environment provider adapter (`e2b`) in its execution-environment slot, matching
the default route the hub resolves at mint and dispatch.
The snapshot also records the model requested classes and identities
(separate values, never joined) with per-field provenance, and the served model
identity resolved at mint: a requested model class the gateway serves records
its concrete served identity with the `gateway_served_class` origin, a class the
gateway does not serve but with a declared fallback proceeds only through that
fallback with a distinct `declared_fallback` origin, and an unserved class with
no declared fallback refuses the mint with the named
`model_endpoint.model_class_not_served` error (a run with no requested model
class records served identity unavailable with a reason). It also records the
frozen dispatch binding
configuration
(model backend membership/identity/config including fallback chains, check/model-judge and
correction backends, run-level variant overrides, and the identity/config of every bound
runner-credential backend; frozen environment profile including its Local-tier
runner-binding opt-in; frozen agent connector-grant / capability / conformance /
runner-binding definitions; frozen connector conformance surfaces). A BEFORE UPDATE
trigger and ORM listener reject any update after mint. The model backend hub,
schema-contract provider, sandbox dispatch route, runner-binding resolution (binding
definitions, opt-in decision and bound backend identity), mid-run conformance capability
manifest and graph-validator model / environment checks resolve from the frozen snapshot
(loaded or minted once for a legacy run before execution), including after pause and
resume, so later live model backend membership/config/name, agent
capability/connector-grant/runner-binding or environment-profile changes or deletion
cannot alter a minted run's dispatch facts. Dispatch also refuses any run whose
pinned execution-environment slot lacks a required capability, and a selected live
provider whose probe lacks one, with the named `SandboxCapabilityRefusedError`
(code `missing_required_capability`, mapped to the `sandbox.dispatch_unbound`
error code) before any workspace or job is created; changing the live
environment binding after mint leaves the historical snapshot unchanged.
The unbound `agent_runtime` slot's configuration also records, per sandbox agent node,
the skills and MCP servers offered by its pinned agent bundle, with digests derived from
the bundle bytes, a `reported` tool-definition digest dating from agent version publish, and explicit `unavailable` or
`not_observed` values for what Farna cannot observe (FAR-3612).
Historical reads — the run-detail response (run
record page and first-run receipt) and the signed evidence-pack run record — render the
frozen slot values from the immutable `run_binding_snapshots` rows only, never from a live
adapter, binding or configuration row, and never mint a snapshot on a read path; a legacy run
with no minted snapshot renders a null snapshot on the run record and omits the field from
the signed record. The rendered snapshot also carries its snapshot-level identity (owning
run id, mint timestamp and a derived canonical snapshot digest) and per-field provenance for
those identity facts; the run record, first-run receipt and signed evidence-pack record
render the same identity and provenance, the digest is sealed over the masked rendered
snapshot bytes (and resealed after evidence redaction), and offline verification confirms
the signed snapshot identity and provenance match the run record (SNAP-05).

Operator controls remain live and fail closed: model-backend deactivation
(`status != "active"`) and recorded health errors block a minted run at graph validation,
the model-backend hub loads only active backends, and a bound runner-credential backend
must still exist and be active when its credential is resolved. Model-backend credentials
are decrypted from the live secrets backend/ciphertext at hub setup and runner-binding
values come from the live secret store; those decrypted credentials are not copied into
the snapshot. The snapshot does freeze the binding configuration verbatim in immutable
rows — including any credential-shaped values an operator placed in an environment
profile's `config_json` or a model-backend's `default_params` — and the historical render
paths apply the canonical config mask so the run-detail response and signed run record
never render those values raw. Concrete connector-instance credentials, health and
binding/ACL validation still resolve through the live connector rows at execution setup.

### Versioned conformance kit and adapter registration

`backend/src/farna/core/conformance_kit/` runs one versioned component list
against an adapter under test, real or fault-injecting fake: capability probe,
canonical governance-envelope diff, per-field provenance table, fault battery,
edge battery, wire fixtures (the kit's captured-wire component; the low-risk
tracker/source-host bindings supply explicitly synthetic reference wire fixtures
with provenance, not recorded live captures), redaction and credential checks and
negative controls. The canonical governance-envelope diff asserts in every
adapter run that the adapter's envelope equals the port's contract-reference
envelope (the base-cell envelope for that port) field by field: schema, event
identifiers, names, types and causal identifiers, policy decisions, audit
events, provenance labels, identifiers, causal order and redaction markers.
The only normalization is applied when an envelope is built: supplied event names
are sorted into canonical contract order with deterministic
`<port>:event:<ordinal>` identifiers and causal links; the diff itself does not
sort, deduplicate or omit anything, so any real difference is reported as a
path-qualified diagnostic. The redaction and credential component rejects a credential leaked into an
event field or error message; negative controls inject each CONF-02 violation,
including a renamed event, a dropped causal identifier and reordered causal
records, require a named diagnostic for each and are themselves mutation-tested so a kit
component that cannot fail is detected. Each result records
the kit contract version, port contract version, adapter digest and manifest
digest. The captured-wire fixture component is replayed through
`backend/src/farna/composition_root/conformance_wire_replay.py` for the low-risk
rules-projection, tracker (`linear`, `jira`) and source-host (`github`,
`gitlab`) bindings against the committed synthetic reference fixture files
through the real composition-root adapters and connectors; the CI cell matrix
check and architecture suite execute that replay and compare it with the
committed evidence block, and `scripts/generate_ci_cell_matrix.py --write`
records the results with synthetic reference fixture provenance, making no live
provider call and claiming no live parity.
The execution-environment conformance projection derives its manifest,
probe observations, governance envelope, provenance records, fail-closed binding
fault outcomes, deterministic probe/binding edge outcomes and live manifest/probe
wire replays from the real `RuntimeProviderAdapter` and its provider; the
fault-injecting fake starts from a conforming fake provider and injects one
concrete defect into each of the seven adapter-output components, so the kit rejects
those components. An adapter
probe that raises fails closed with an empty observed capability set and a probe
refusal. Contract versions follow an additive-within-a-major-version policy: a
minor version adds capabilities or events without breaking the base contract, so a
minor-version adapter is compatible with the base contract and passes the kit,
while a major-version mismatch fails closed with a named error naming the port,
contract version and adapter. `ConformanceKitRegistry` stores kit results and gates
adapter registration on a stored passing result for a compatible contract version,
adapter digest and kit contract version; a changed adapter digest without a fresh
passing result or an incompatible major contract version is refused with
`AdapterRegistrationBlockedError`; a result whose component rows failed or carried
diagnostics is refused even if its passed flag is set, so a deliberately broken
fake cannot pass registration or claim support before proof. The binding decision
treats same-major contract versions as compatible and refuses a malformed or
different major version. The composition root builds the closed
execution-environment manifest and routes registration through that gate with
`register_execution_environment_adapter`.

### Tracker and source-host bindings

The tracker and source-host ports carry named bindings in
`farna.reference_bindings` and the pinned version manifest. The Beta proof
tracker binding is `linear` and the added named tracker binding is `jira`
(each requires `ticket.link`, `ticket.read` and `ticket.write`; optional
`work_item.list` is recorded as a capability delta with the declared degraded
mode). The Beta proof source-host binding is `github` and the added named
source-host binding is `gitlab` (each requires `branch.create`, `commit.create`,
`pull_request.create`, `pull_request.read` and `repo.read`; optional
`repo.write`). The concrete `TrackerAdapter`/`JiraTrackerAdapter` and
`SourceHostAdapter`/`GitLabSourceHostAdapter` live under `farna.adapters` and
are assembled only by `farna.composition_root.tracker` and
`farna.composition_root.source_host`; the added bindings use the existing real
`JiraConnector` and `GitLabConnector` (the GitLab connector exposes single-project
read and branch-create resources for the source-host port). Each adapter exposes a closed capability
manifest and a structural probe over its bound connector; `require_tracker_binding`
and `require_source_host_binding` judge the binding through the core controller
and fail closed with a named `BindingRefusedError` when a required capability is
absent. The conformance kit runs for all four tracker and source-host named
bindings with synthetic reference
wire fixtures stored beside each adapter package (`reference_wire_fixtures.json`
for the Beta bindings, `jira_reference_wire_fixtures.json` and
`gitlab_reference_wire_fixtures.json` for the added bindings) and declared with
provenance `recorded_from_live_provider: false` and
`live_parity_claimed: false`. They are hand-authored from the connector
implementation and the provider API contract, not recorded live captures, and
cover every required tracker operation (`read_ticket`, `write_ticket_status`,
`write_ticket_comment`, `link_ticket`, `find_ticket_link`) and every
required/optional source-host capability operation (`read_repository`,
`read_repository_file`, `read_pull_request`, `find_pull_request`,
`create_pull_request`, `create_branch`, `read_branch`, `create_commit`,
`write_repository_file`). Each replays through the real connector with exact
method, path, request body shape and response assertions; request or response
drift fails the kit's wire-fixture component. Production mint resolves the
tracker and source-host slots only from the frozen graph's active configured
connectors matching a port's named binding types (`linear` or `jira` for tracker;
`github` or `gitlab` for source-host). API-created runs resolve the concrete
adapters through `farna.composition_root.tracker` / `source_host` and pass that
resolver into run creation; core-originated runs build the same closed manifest
and structural probe facts through the neutral shared binding module
(`farna.tracker_source_host_bindings`), because the core controller's import
closure must stay adapter-free. The legacy-snapshot ensure path uses the same
default resolver. The configured connector's `allowed_operations` ACL limits the
capabilities the probe observes, and the adapters gate their operations with the
same ACL; a restricted connector that cannot satisfy the port's required
capabilities is not selected as the slot binding (the slot records the honest
unbound state rather than blocking unrelated runs), while an explicitly supplied
binding missing a required capability fails closed at mint. Both paths feed the
real manifest and probe facts into the core
controller's single `decide_binding` path; a missing required capability, port
or contract mismatch, undeclared observed capability or failed probe fails closed
with a named `BindingRefusedError`, and no bound connector yields the honest
unbound slot state. An absent optional capability is recorded as a named
`CapabilityDelta` (port, contract version, adapter identity and version,
capability, optional requirement, reason, effect and snapshot reference) using
the decision's computed reason and the declared degraded-mode reason and effect
when one is declared. Required-capability mint refusals record the named
``run.binding_capability_refused`` audit event (pipeline resource, attempted
snapshot id, port, adapter and missing capability names, no credentials). The
event is queued on the caller session and written from a fresh session only
after the caller's outermost transaction ends (commit or rollback), so an
earlier caller-side audit write that holds the organisation's audit-chain row
lock (for example ``guardrail.skipped``) can never block or drop the refusal
event; the rollback removes the caller's writes but not the deferred refusal
audit. Each append attempt keeps a bounded row-lock wait (5s) and retries up to
three times with backoff, and a persistent failure is logged at ERROR. The
typed refusal still fails closed if the audit append is unavailable. The run detail response
exposes ``capability_deltas`` display rows and the run detail page renders a
Binding capability deltas section labelling port, adapter, capability,
requirement, reason, effect and snapshot reference. Components view rendering is
owned by FAR-3390. A single-seam swap proof runs the production run-binding
snapshot builder (`build_slot_snapshots`) with the same binding-agnostic pipeline graph
definition and swaps one slot to an explicitly reference-derived test adapter
(not a shipped named binding and not a live end-to-end cell), proving the
pipeline graph definition is unchanged and the capability decision and governance
fields match. The added low-risk named bindings (`jira` tracker, `gitlab`
source host) also have single-seam swap cells resolved through the production
configured-connector resolver and swapped through the same snapshot builder with
no pipeline change; no live parity is claimed for these low-risk ports. The
agent-runtime and model-endpoint named bindings record separate local live
parity evidence as described above.

### Governed ticket-to-PR loop

`backend/src/farna/core/ticket_to_pr/` implements the governed ticket-to-PR
loop against a run created by the tracker event intake path. A tracker
`webhook` trigger opts in through `config_json.ticket_to_pr` naming the
repository, base branch and the tracker and source-host connector instances;
`backend/src/farna/api/services/ticket_to_pr_delivery.py` resolves those
connectors through `ConnectorHub` (credentials decrypted once for the delivery
and discarded), selects the named composition-root adapter for each bound
connector type (`linear`/`jira` for tracker, `github`/`gitlab` for source host)
and honours the run's mint snapshot binding, refusing a configured connector
whose type conflicts with the bound slot. The control-plane policy decision point authors the
`farna-control-ticket-to-pr-writes` bundle and, before any external write,
records and enforces an allowing decision for `source_host.branch.create`,
`source_host.pull_request.create` and `tracker.ticket.link`. A deny or a
missing matching rule raises `PolicyWriteRefusedError` before any branch, pull
request or tracker write executes. The pending delivery claim is committed in
its own transaction before the external writes and holds a write lease
that is refreshed while the run is active, so a concurrent trigger records a
pending deduplicated outcome instead of executing a second write. The claimed
repository and base branch are stored on the delivery so a resume uses the
original base branch. Before each external write the
loop records a durable per-step intent on the delivery row (branch, pull request
or ticket link), and each completed step is recorded in its own transaction, so
a partial failure keeps a visible pending claim that refuses a duplicate write.
For the GitHub binding, creating the branch seeds an initial empty commit above
the base commit (the `source_host.branch.create` write action covers the branch
and that initial commit) so the branch differs from its base before the pull
request is opened.
An explicit policy gate resumes a pending delivery only after re-verifying the
recorded policy decisions: each recorded decision id must exist in the
organisation with an allowing outcome that covers all three write actions, and
the supplied gate is evaluated freshly for the resuming run, so a deny, a
missing record or a fabricated decision id refuses the resume before any write.
When a write succeeded externally but its completion marker was not persisted,
the resumed run reads the existing branch ref, the open pull request for the
branch and base, or the existing tracker linkage comment before creating
anything, reconciling the step instead of duplicating it; if a lookup fails the
delivery stays pending and no duplicate write is attempted. On success the loop
records ticket
linkage and pull-request evidence as per-field provenance records (observed
provider fields, a derived branch name with a named method, unavailable fields
with a reason) in the append-only evidence store under the run producer's
`ticket_to_pr_` keys and in one `ticket_to_pr_deliveries` row (migration 0393,
RLS enabled and forced, with the composite `(organisation_id, created_at)`
index). The delivery's unique
`(organisation, ticket_ref, repository)` key makes the loop idempotent: a
repeated trigger for a completed ticket returns the existing delivery and
records a `deduplicated` outcome without a second branch, pull-request or
linkage write. A trigger on a pending delivery without a resuming explicit gate
records a `pending` outcome (`deduplicated` true) without a write, while a
trigger with an explicit gate resumes the remaining steps under the verified
policy gate and lease. The end-to-end proof run drives the real tracker-intake route and
background delivery, real Postgres, the real composition-root adapters and the
real policy decision and enforcement points with in-process provider HTTP wire
fixtures; it does not claim live provider parity.

### Conformance CI cell matrix

`backend/src/farna/ci_cell_matrix/` defines the conformance CI cell matrix as one
base end-to-end cell named in the pinned version manifest, one single-seam-swap
cell per closed port, a deterministic pairwise covering array over the ports that
share a run path, live parity checks for the runtime and gateway seams, and
negative-control checks for mutation runs, the import contract and redaction.
`scripts/generate_ci_cell_matrix.py` renders the committed cells in
`docs/ci-cell-matrix.md` and fails on drift or a meta-check failure. The
meta-check asserts the matrix shape and rejects a full cross-product job set; the
architecture suite (`backend/tests/architecture/test_ci_cell_matrix.py`) runs the
drift check and the meta-check. There is no full cross-product adapter matrix.

The ARCH-05 binding-swap proof lives in
`backend/src/farna/ci_cell_matrix/cell_execution.py` and the committed
binding-agnostic reference pipeline definition at
`backend/src/farna/ci_cell_matrix/pipeline_definition.yaml`. The definition names
only closed port capabilities, never a binding. The base cell and each
single-seam-swap cell execute that same definition unchanged: the base cell
selects the reference contract-reference binding for every port and a swap cell
selects the reference-derived alternate contract-reference binding for exactly
its one port, with every other port on its reference binding. The alternate
binding is derived from the reference contract-reference fixture: its manifest
clones the reference manifest payload with a distinct adapter identity, digest
and conformance-kit proof reference, its adapter carries a distinct
captured-wire fixture, and it reuses the reference capability set, governance
events, provenance table, fault battery and edge battery. The alternate binding
is validated by the versioned conformance kit before use, and each node is
resolved through its selected binding's capability probe and binding decision;
the contract-reference bindings do not invoke a live adapter. Each cell's
canonical governance envelope preserves every used port's canonical envelope
exactly, keyed by port in closed-port order, with no sorting, deduplication,
field merging or omission; the cell composition wrapper carries the schema
`farna.cell-governance-envelope/1.0` while each used port's envelope keeps the
canonical `farna.governance-envelope/1.0` schema. The generated block in `docs/ci-cell-matrix.md`
records both cells with their binding assignment, the unchanged pipeline
definition digest, the cell governance-envelope digest and the canonical
governance-envelope diff between the base cell and each single-seam-swap cell
(empty when identical), and whether the definition matches the base cell. The
execution proof rejects a swap cell whose pipeline definition, canonical
governance-envelope diff or governance-envelope digest does not match the base
cell or its assigned bindings (reporting the path-qualified diff diagnostics),
whose binding swap moves no binding or a non-swapped port, whose pipeline node
outcomes do not match the executed definition and bindings, or whose cell is
missing. The proof covers a reference-derived alternate contract-reference
fixture and does not claim an independently implemented alternate adapter. The
live parity evidence is recorded in `docs/ci-cell-matrix.md` by
`backend/src/farna/ci_cell_matrix/live_parity.py` and executed and checked by
`scripts/generate_ci_cell_matrix.py` and the architecture suite: the real second
bindings are named in `farna.reference_bindings`, recorded as additional named
bindings in `backend/src/farna/version_manifest/manifest.yaml`, and assembled by
the composition root. The runtime seam uses the local-process agent-runtime
adapter (`farna.adapters.agent_runtime`), which creates sessions and executes
each task in a real local subprocess; the gateway seam records one live parity
result for each of its two endpoint-profile bindings - `direct-provider-endpoint`
and `external-gateway-endpoint` - both implemented by the HTTP model-endpoint
adapter (`farna.adapters.model_endpoint`), which issues real HTTP requests to an
in-process loopback OpenAI-compatible model-endpoint target.
Each binding passes the conformance kit, executes a canonical workload defined by
the contract-reference canonical workload specification
(`farna.core.conformance_kit.workloads`), and its observed output is compared
with the contract-reference canonical workload output. The loopback target
computes its deterministic completion in its own gateway implementation rather
than importing the contract-reference helper, so a unilateral drift between the
two implementations fails parity. These
targets are local (the runtime executes a local subprocess and the gateway
target is an in-process loopback HTTP service); no external sandbox, external
model provider, external network or credential is exercised, and each recorded
result states that limitation. A
recorded result is validated against the contract-reference binding identifier,
digest and canonical workload output digest. Captured-wire fixture replay
results for the low-risk rules-projection, tracker and source-host bindings are
recorded for synthetic reference wire fixtures replayed through the real
adapters and connectors; they make no live provider call and claim no live
parity, and a claim of live parity for a low-risk port is rejected by the matrix
evidence check. `scripts/generate_ci_cell_matrix.py --write` regenerates both the
generated cells and the live parity and captured-wire evidence block, and its
check mode drift-checks both. The architecture suite also executes and
drift-checks the recorded live parity and captured-wire evidence. The pairwise
and negative-control cell executions remain separate deliveries.

### Repository probe for named stack tuples

`backend/src/farna/core/repository_probe/` probes a repository for a named stack
tuple declared in the pinned version manifest. The Beta proof tuple
`python-uv-pytest` inspects only fixed root-level configuration files
(`pyproject.toml`, `uv.lock`, `pytest.ini`, `ruff.toml`, `.ruff.toml`) and
either passes with the toolchain, test and lint commands discovered from
observed repository facts or declines with a named reason (`unknown_stack`,
`stack_not_supported`, `repository_unrecognised`, `toolchain_not_uv`,
`test_tooling_not_pytest`, `lint_tooling_not_found`, `pyproject_invalid`,
`repository_not_found`, `repository_path_not_allowed`). The supported v1
`typescript-pnpm-vitest` tuple inspects its fixed root-level files
(`package.json`, `pnpm-lock.yaml`, `tsconfig.json`, the eslint config files and
the vitest config files): it passes with `pnpm install --frozen-lockfile` (or
`pnpm install` when no lockfile is present), `pnpm exec vitest run` and
`pnpm exec eslint .` when pnpm, vitest, eslint and TypeScript linkage (a
`typescript` package dependency or `tsconfig.json`) are declared, and declines
with a named reason when `package.json` is missing or invalid, TypeScript
linkage is absent (declined as `repository_unrecognised` naming the missing
`typescript` dependency and `tsconfig.json`), pnpm is not declared, vitest is
not declared or the eslint lint tooling is missing. Each
discovered command carries a derived provenance record naming the probe method
and observed evidence records; a command is never labelled observed or
estimated, and a missing tool is a decline rather than an empty command. No
generic fallback probe exists, so a repository outside the named tuple is
declined rather than claimed as supported. The `typescript-pnpm-vitest-base`
proof cell is proved end to end by `scripts/run_typescript_stack_proof.py`: it
probes the committed fixture repository under
`backend/tests/fixtures/typescript_supported_stack/fixture`, executes the
probe-discovered pnpm 12.31.0, vitest 5.1.2 and eslint 10.17.0 commands plus
the TypeScript 6.0.2 compiler typecheck on Node 26 with exit 0, runs the shared
reference-stack conformance kit, and records the exact commands, exit codes,
observed evidence, per-field provenance and unavailable unclaimed items in
`backend/tests/fixtures/typescript_supported_stack/receipt.json`.
`POST /api/v1/onboarding/repository-probe` (operator-level
`pipeline.create`) exposes the probe to the first-run wizard, which shows the
named decline reason and stops without creating a run; an optional
`FARNA_CONTROL_REPOSITORY_PROBE_ROOT` confines probed paths to a configured
root. An architecture copy check
(`backend/tests/architecture/test_repository_probe_copy.py`) rejects arbitrary
repository support wording in buyer-facing copy and templates.

A named supported stack tuple is added only as a full versioned tuple with
exact language, toolchain, package manager, test and lint versions, a support
window, recorded repository probe and declined outcomes, a passing proof cell,
and its own dedicated end-to-end test named in the proof cell evidence
(`backend/tests/architecture/test_version_manifest_tables.py`). The
supported-stack generation check in `scripts/generate_version_manifest_tables.py`
parses every `test_*.py` module under `backend/tests/` with the AST and accepts
a supported stack only when one collectable module-level `def test_*` function
has the stack id's normalised tokens and an `e2e` or `end_to_end` token in its
name, is named in that stack's proof cell evidence, has a real body (at least
one assertion or a non-print call), and belongs to exactly one supported stack.
The test is rejected when it is skipped or xfailed by a decorator (including
`unittest.skip`, `skipif`, `skipIf`, `skipUnless`, `xfail` or `expectedFailure`),
a module-level `pytestmark` assignment or mutation (append/extend/insert,
subscript assignment, `+=`, tuple/list-unpacking assignment into `pytestmark`,
named-expression values, named-expression receivers and container aliases
mutated with a skip or xfail marker (`(pm := pytestmark).append(...)`,
`(pm := pytestmark)[0:0] = [...]` and `(alias := marks).append(...)` or an
alias variable mutated on a later line before `pytestmark = marks`), loop
targets over literal list/tuple/set (or dict key) iterables whose elements
resolve to skip, xfail, importorskip, skip-exception or helper references at
module or function scope (`for s in [pytest.skip]: s(...)`,
`for s in [pytest.xfail]: s(...)`, `for f in [helper]: f()` and
`for exc in [pytest.skip.Exception]: exc(...)`), immediately invoked lambda chains (including
passed or returned lambdas) whose result is or contains a skip or xfail marker,
comprehension/`list(...)` marker containers, class-attribute marker containers,
module-level and helper-local name/list/tuple-unpacking aliases (including
starred tuple targets), and bound-method aliases), a module-level
`skip`/`importorskip` call or raised skip exception, or a runtime `skip`,
`xfail`, `importorskip`, raised skip exception or skip-exception constructor
call such as `pytest.skip.Exception(...)` or `unittest.SkipTest(...)` in the
test body (including through a loop-target alias), a
module-level or function-local alias to a skip call or helper (including
`s = pytest.skip`, `f = helper`, local import aliases and walrus aliases;
conflicting or conditional assignments to one name are merged conservatively
rather than taking the last value), a class or staticmethod helper call, a
constant-name `getattr` lookup used as a decorator or alias
(`@getattr(pytest, "mark").skip(...)` and `skip = getattr(pytest, "skip")`), a
same-module or ancestor-conftest fixture it uses (including autouse, fixture
dependency chains across conftest levels, `usefixtures` with literal,
constant-propagated or concatenated string fixture names including through an
intermediate marker variable or a starred literal or constant-bound
list/tuple/set of such strings (`usefixtures(*["fixture"])`,
`usefixtures(*[BASE + "_fixture"])` and `usefixtures(*FIXTURES)` for a constant
list `FIXTURES`), and `getfixturevalue`
with a literal or constant-propagated fixture name; conflicting or conditional
string-constant assignments are merged conservatively), or a module helper or
module-level lambda helper it calls (including a helper that mutates
`pytestmark` directly by assignment, including tuple/list-unpacking assignment
or a value supplied through a parameter, transitively, or through a container
parameter, or returns a skip marker list, a parameter-supplied value or a skip
decorator, or invokes a parameter-supplied lambda whose body yields a skip or
xfail marker). A test module is also rejected
when it is hidden from collection by a module-level falsy `__test__` assignment
(including empty container values, `set()` and a statically falsy module-level
alias variable such as `flag = False; __test__ = flag` or an alias chain; a
name ever assigned a statically falsy value is treated conservatively as falsy
even if later rebound to a truthy value), a
module-level falsy `test_name.__test__` assignment (including empty container
values, `set()` and a statically falsy alias variable), a falsy assignment
through an alias of the test function, a module-scope
`setattr(test_name, "__test__", False)` (including a statically falsy alias
value) including one used in an import-time expression such as
`_ = setattr(...)` or a class base expression, a function in the module that
declares `global __test__` and assigns a statically falsy value to `__test__`
(including through a function-local falsy alias, whether or not its call is
observed at import time),
or by a literal `collect_ignore` or `collect_ignore_glob` entry in the module's
own or an ancestor conftest, covering either the module file or an ancestor
directory (glob matching mirrors pytest's absolute-path pattern matching, not a
bare basename). The effective module binding is resolved in source order, so a
later redefinition wins and a rebinding (including class, import, loop-target,
context-manager and exception-target shadowing, tuple and starred tuple/list
target rebinding, walrus rebinding, a global-mutating module helper) or `del`
removes the test. Every falsy-marker check evaluates each unpacked assignment
target/value pair separately (so `__test__, x = False, True`,
`[__test__, x] = [False, True]`, `flag = False; __test__, x = flag, True`, a
global helper's `__test__, x = False, True`,
`a, test_name.__test__, b = 1, False, 2` and a literal starred tuple/list
element in the right-hand side such as `__test__, x = *[False], True` are
detected), and a conditional expression is evaluated on its selected branch
when its test is a literal constant (`__test__ = False if True else True` is
falsy) and otherwise treated as falsy when either branch is statically falsy.
Detection is static and conservative over the test module and ancestor conftest
ASTs: a conditional module-level skip rejects the module rather than risking a
false pass, while a skipped sibling in the same module is ignored. Constructs
beyond these forms (for example computed or non-constant `getattr` attribute
names, non-literal `collect_ignore` values, a fixture name computed by a
non-constant expression or function call, a starred `usefixtures` argument
whose iterable is not a statically resolvable literal or constant-bound
list/tuple/set such as `usefixtures(*fixture_names())`, a falsy `__test__`
value computed by a non-static expression such as `flag = bool(0)`, an unpacked
falsy-marker assignment whose right-hand side is not a literal tuple/list or
contains a non-literal or starred-set element (for example
`pair = (1, False); a, test_name.__test__ = pair` or
`__test__, x = *values, True`) or whose starred structure cannot be matched
statically, a conditional expression whose test is not a literal constant and
neither branch is statically falsy, a loop iterable that is not a literal
list/tuple/set or dict such as a variable container, a skip callable stored
inside a container or mapping element such as `fs[0]()` or `d["s"]()`,
`functools.partial`, starred unpacking whose arity cannot be matched statically
and whose right-hand side is not statically skip-marked, or a skip helper
defined in a non-conftest external module) are outside its scope. Together with
manifest validation and the supported-stack row check, generation also rejects
any entry marked supported that lacks a tuple version, the support window, the
probe or declined outcome, or the proof cell, so an unproven tuple is never
rendered as supported.

### Detection-only hooks and projected rules

In-harness hooks and projected rule files are detection or reported data only;
they are not prevention. `backend/src/farna/detection_only.py` records
hook and projected-rule outputs with reported provenance naming the author and
the canonical `detection-only` label, fails closed on a prevention claim, and
checks recorded evidence. Migration 0388 creates
the run-scoped `detection_only_outputs` table with CHECK constraints for the
reported class, the true detection-only flag and the canonical label;
`GET /api/v1/runs/{run_id}/detection-only-outputs` serves them through the
org-scoped run loader and fails the response on any prevention claim. The run
detail page renders the section with Detection only and Reported labels. The
architecture copy test (`backend/tests/architecture/test_detection_only_copy.py`)
fails when a prevention claim attaches to the interface copy, the full
product-map entry, the Vue component template, the API disclosure or the
detection-only backend docstrings.

### Instance rules surface

The Instance rules page (`frontend/src/views/WorkspaceRulesView.vue`, route
`/workspace-rules`) renders the read-only compiled rule artefact and links its
repository source. `GET /api/v1/workspace-rules` returns the state from
`organisations.workspace_rules_json` (migration `0400_workspace_rules`),
evaluates the four named drift states through the rules-projection port and
labels projected rule files as reported detection-only data. Only GET routes
exist for the surface, so an edit attempt to the compiled artefact answers 405,
and the ORM raises when a whole-value update changes a recorded compiled
artefact field. The run binding
snapshot records the compiled artefact digest in the `rules_projection` slot at
mint, and `GET /api/v1/runs/{run_id}/workspace-rules` resolves that digest from
the immutable snapshot rows only. The copy/architecture check
(`backend/tests/architecture/test_workspace_rules_copy.py`) fails when a
prevention claim is attached to projected rules or hook outputs.

### First-run wizard (Beta reference stack)

The first-run wizard (`frontend/src/components/onboarding/ReferenceStackWizard.vue`,
mounted inside `FirstRunWizardActionScreen.vue`) walks a new organisation
through five buyer-facing setup steps — Connections, Model routing, Workspace
rules, Execution environment and Components — and then starts one governed
ticket-to-PR run over the Beta reference stack tuple `python-uv-pytest`.

`GET /api/v1/onboarding/reference-stack` builds the five steps from the
organisation's real connected state (`backend/src/farna/core/first_run/reference_stack_wizard.py`):
each step carries an honest state (`ready`, `needs_setup` or `unavailable`), a
remedy when setup is needed, and per-field provenance whose observed, derived,
reported and unavailable classes stay distinct. The execution-environment step
and `ready_to_run` use the same preferred organisation-visible profile the
governed run uses (falling through to a ready profile when a preferred one is
unusable), a `local_docker` profile is reported not ready with a remedy because
it is not dispatch-capable, and model routing counts only organisation-visible
active model backends. The manifest marks `python-uv-pytest` `not_yet_supported`, so the
preflight reports that status and the packaging shape (`Linux amd64, Docker
Engine, Compose v2, one host, one runner`) rather than claiming support. When
any dispatch requirement is unmet, the preflight carries a single `stop_state`
with one failure code, its one-sentence explanation and a named remedy, built
from the same requirement vocabulary the governed run refuses with; the wizard
stops at that requirement, shows the code, sentence and remedy and offers a
re-check action, so an unmet requirement leaves no dead-end state. Every
requirement condition (missing, team-private or capability-missing tracker or
source host, missing model routing, missing or team-private runner profile and
not-ready runner environment) maps to exactly one code, one sentence and one
named remedy, and the run refusal returns them separately as the problem
`code`, the one-sentence `detail` and the named `remedy` extension.

`POST /api/v1/onboarding/reference-stack/run` validates and trims its ticket
reference, repository, base branch and repository path at the request boundary
(HTTP 422 on blank or unusable input, before any row is written), probes the
repository against the reference stack tuple before any requirement resolution
or run creation, and refuses a declined probe with HTTP 409 carrying
`first_run.reference_stack.repository_probe_declined`, the named decline reason
as its one-sentence explanation and a remedy naming the stack, creating no
pipeline, snapshot, delivery or run. The wizard runs the repository probe first
and stops with the decline reason without requesting a run when it declines.
The endpoint canonicalises the ticket
reference before the advisory lock, delivery lookup and run creation (so
`far-3388` and `FAR 3388` resolve to one canonical `FAR-3388` delivery), creates
the wizard pipeline and its snapshot, starts one governed ticket-to-PR run
through the existing tracker and source-host connections, and returns a receipt
carrying the run's snapshot identity, its recorded policy decisions and
per-field provenance. A missing connection or environment profile, a
team-private connection or environment profile (the wizard pipeline is
organisation-owned, so the shared team-visibility predicates refuse a
team-private resource), an inactive or team-private model backend, a not-ready
runner environment (including a `local_docker` profile, which is not
dispatch-capable) or a wizard pipeline name collision, archived row or paused
row is refused with HTTP 409 carrying a typed error code and remedy. The
preflight's connection step names a team-private or capability-missing
connection rather than masking it as unconfigured, and the stack tuple the
receipt reports is frozen into the run record at mint. The preflight's
`ready_to_run` gates on the same connection, model-routing and
execution-environment step states, and concurrent duplicate submissions
serialise on a Postgres advisory lock keyed on the canonical ticket reference
and repository so a repeat or racing submission returns the single existing run
and receipt without starting another run; pipeline and snapshot allocation
serialise on a per-organisation lock so different-ticket requests share one
pipeline with distinct snapshot versions. After the governed loop the wizard
run is terminalized (`complete` on success, `failed` with the error code on
failure) so the run record agrees with the receipt, and a pending delivery left
by an earlier failed attempt is resumed and reconciled on retry. The copy check
(`backend/tests/architecture/test_first_run_wizard_copy.py`) scans the
buyer-facing locale, component, composable, manifest, generated schema
descriptions and backend strings including docstrings, normalises
underscore/hyphen separators when matching excluded buyer terms, and fails
when any carries one.

### Boundary exceptions

An `ignore_imports` entry is a deliberate transitional seam, not a general escape hatch.
Every exception must remain in `backend/.importlinter`, include a nearby explanation, and
keep the contract green. Add an exception only when the import is present in the current
tree and the narrow seam is understood. Removing an exception is preferred when the
production dependency disappears. The architecture tests in
`backend/tests/architecture/test_import_linter_policy.py` ratchet this policy shape;
they do not reimplement import-linter's dependency graph.

Import-linter cannot express every semantic rule. The narrowly scoped
`test_runtime_provider_contract.py` backstop therefore protects the concrete
runtime-provider implementation modules from direct consumers, while the
import-linter `protected` contract protects the shared utility package's allowed
consumer set. New boundary rules should first be added as import-linter
contracts. Add a focused architecture test only when the rule is genuinely
outside import-linter's contract vocabulary, and document the reason beside the
test.

## Policy decision and enforcement boundary

The Beta reference stack splits policy decisions from enforcement. The policy
decision point (`backend/src/farna/core/policy_decision/`) lives in the control
plane and owns policy authoring, policy decisions and their evidence; it records
each decision with the policy bundle identity, version and canonical digest in
`policy_decisions`. The read-only contract both sides share lives in
`backend/src/farna/core/policy_bundle/`. The thin policy enforcement point
(`backend/src/farna/core/policy_enforcement/`) is the runtime/runner-side
component: it consumes a read-only or baked policy bundle, imports only the
read-only bundle view, and applies a control-plane outcome only when it is bound
to that exact bundle version and digest and agrees with the bundle's rule effect
(denying an unmatched action); it performs no policy authoring and owns no
policy decision store. Architecture tests in
`backend/tests/architecture/test_policy_decision_boundary.py` enforce that
boundary. The run-mint path (`create_run`) records the control-plane decision
through the policy decision point and pins the read-only baked control-plane
policy bundle in the run binding snapshot's `policy_decision` and
`policy_enforcement` slots (identity, version, canonical digest and a read-only
baked artefact marker). The Bundled Runner dispatch path verifies the snapshot
pin against the baked bundle and the recorded outcome before any job starts, so
changing the baked bundle later leaves the historical snapshot and decision rows
unchanged and fails dispatch closed on the pin mismatch. The runner provisions
the baked bundle into the job workspace as a read-only artefact (mode `0444` in
a `0555` directory), refuses runner-managed writes targeting the protected path,
and re-verifies the read-only mode and digest before and after the job command:
a modification or replacement that lands in the workspace is recorded as a
`policy.violation.recorded` audit event through the existing background audit
mechanism and fails the node closed. This guard is an in-container artefact
control, not host-compromise protection. The legacy E2B route wiring,
runner-image bundle bake and the packaging enforcement sidecar ship with
follow-on FLOOR requirements.

The local Docker runner (EXEC-04) starts each Bundled Runner job container
together with an enforcement sidecar container from the same digest-pinned
runner image (`backend/src/farna/core/runtime_provider/enforcement_sidecar.py`).
The sidecar shares the job container's network namespace (`NetworkMode:
container:<job container id>`), runs as a non-root uid with a read-only rootfs,
dropped capabilities and the same seccomp/AppArmor confinement as the job
container, carries the pinned policy bundle identity (`FARNA_POLICY_BUNDLE_ID`,
`FARNA_POLICY_BUNDLE_VERSION`, `FARNA_POLICY_BUNDLE_DIGEST`) in its environment
and mounts no host path. A dispatch whose profile resolves to the local Docker
provider (`runner_docker`) sets `WorkspaceSpec.enforcement_sidecar`;
the provider refuses a non-digest-pinned image ref before creating any container
(`ImageDigestPinRequiredError`), starts the sidecar after the job container,
removes the job container if the sidecar cannot start and removes the sidecar on
`destroy_workspace`. The sidecar container runs the same digest-pinned runner
image as the job container; a separately packaged enforcement-sidecar image and
its version-manifest entry remain follow-on PKG work, so
`backend/src/farna/version_manifest/manifest.yaml` still marks the
`enforcement_sidecar` component `pending`. The live base-cell test
`backend/tests/integration/test_enforcement_sidecar_base_cell.py` inspects the
running pair and asserts the six-name closed enforcement floor through
`inspect_enforcement_floor`: `immutable_image` (both containers reference the
pinned image ref and digest and share one image id), `read_only_policy` (sidecar
read-only rootfs plus the pinned policy bundle identity env, and a denied write
to the read-only policy bundle in the job workspace), `non_root_execution`
(non-root uid in both container configs and both live probes),
`no_ambient_provider_credentials`
(`inspect_container_snapshot_for_provider_credentials` over both container
snapshots and `assert_no_provider_credentials_in_container` over both probe
environments and mount tables), `mediated_egress` (the sidecar
shares the job container's network namespace, is attached to no network of its
own, and the job's network mode is `none` or a named workspace network, never
`host`, `default` or `bridge`), and `restricted_mounts` (no host bind mount
except the single allowlisted `/workspace` destination, Docker-managed anonymous
volumes are not host binds, and no `docker.sock` reference in mounts or the job
mount table). The inspection is a runtime check of container configuration and
in-container probes; it does not claim host-compromise protection.

### Sandbox enforcement floor

The out-of-process sandbox floor contract defines six properties for a governed
run: immutable image, read-only policy, non-root execution, no ambient provider
credentials, mediated egress and restricted mounts.
`backend/src/farna/core/sandbox_floor.py` owns the closed six-property
vocabulary, the per-run job container spec and the enforcement-sidecar spec. A
floor-protected container spec is refused before any container starts when its
image reference is not digest-pinned, its root filesystem or baked control-plane
policy bundle is not read-only with the pinned digest, execution is allowed as
root instead of uid/gid 1001:1001, an ambient provider credential is present,
the network is not the single internal per-run network shared with its peer,
a host mount exists beyond the single read-only policy bundle file, or tmpfs
exists outside the fixed `/tmp` and `/home/user` workdirs (no Docker socket, no
host root). The launcher starts the internal per-run network, the job
container and the enforcement sidecar, and removes the exact containers and
network it started. Live inspection maps Docker inspect snapshots plus
in-container probe outputs (`/proc/1/environ`, `/proc/self/mountinfo`, `id -u`,
root and policy write probes, and a direct external egress attempt against a
reachable target listener, with a missing probe tool reported as a probe error
rather than a blocked connection) to met or missing per property, and a missing
property raises the named `sandbox.floor_violation` error naming that property.
The live base-cell proof in
`backend/tests/integration/test_sandbox_floor_base_cell.py` starts the job
container and the enforcement sidecar on a live Docker engine and asserts each
property in both: the read-only root is proven by the root mount `ro` flag in
`/proc/self/mountinfo`, and a control container on a separate non-internal
bridge reaches a host default-route TCP listener (an off-subnet host address,
not the bridge gateway) through its default route that the internal-only floor
containers (whose network configures no default route) are blocked from; a plain
container started without the floor is the live
negative control. What ships
today is this contract module, its start-time refusal and the live base-cell
proof. Per-run sandbox dispatch wiring is not built yet: no governed-run
dispatch starts the job container and enforcement sidecar through
`start_sandbox_floor`, validates the spec through `validate_sandbox_floor_spec`
or inspects the started containers through `inspect_sandbox_floor`; that wiring
lands with EXEC-04 (FAR-3403). Scope limit: the claim is limited to these six
listed properties and is not a claim about host compromise or escape.

Absence of a required policy-floor component fails closed (FLOOR-04). The
neutral `backend/src/farna/floor_components.py` leaf defines the closed
`FloorComponent` vocabulary (policy decision point, policy enforcement point,
egress mediator), one named failure code per component
(`floor.policy_decision_point_absent`, `floor.policy_enforcement_point_absent`,
`floor.egress_mediator_absent`) and exactly one sentence per code. The shared
run-mint gate in `create_run` refuses before any run row, snapshot decision or
job exists, and the dispatch seams (`run_bundled_runner_node`,
`_sandbox_agent_impl`, the policy gate and the sandbox env builder) check the
same components before any provider or sandbox is created, so removal of a
component refuses the run before any job starts or continues; there is no
silent fallback to unguarded or unmediated execution. The codes are registered
in the run error-code taxonomy and the mint refusal maps to HTTP 409 across the
run-creation origins. Fault-injection proofs in
`backend/tests/integration/test_floor_fail_closed.py`, unit proofs in
`backend/tests/unit/core/test_floor_components.py` and the call-site guard in
`backend/tests/architecture/test_floor_fail_closed_boundary.py` cover the
checks.

## Rules projection port

The rules-projection port (`backend/src/farna/ports/rules_projection.py`) is a
closed capability contract with `rules.compile`, `rules.digest.pin`,
`rules.drift.detect` and `rules.project`. The Beta binding
`python-workspace-rules` (`backend/src/farna/adapters/rules_projection/`) is
assembled only by the composition root and supports the `python-uv-pytest`
stack tuple; any other stack tuple fails closed with a named error, and the
TypeScript stack projection is deferred to v1 with its own fixture and
single-seam swap cell. The binding compiles bootstrapper-style
`.farna/resources` rule and guidance sources into a read-only compiled rule
artefact, pins its canonical digest, reports the four named drift states (in
sync, source changed, compiled stale, source missing) and projects the compiled
documents into workspace files. Synthetic reference conformance fixtures replay
the Python-stack compile, pin, drift and project operations through the versioned
conformance kit; the binding is recorded in the pinned version manifest with its
capability proof. Known credential value formats and sensitive-key assignments in rule source
(path, content or parsed frontmatter) or in a compiled artefact (content or
metadata) fail closed with a named error naming only the offending path, so
they are never projected. Encoded credential forms (escaped slashes, markdown
punctuation escapes, repeated unicode or backslash escapes, percent-encoding
and HTML entities) are normalised before matching, and plain-letter values
under plural sensitive keys (including comment-separated block values and
flow-collection entries) are refused unless they are placeholders, benign
collections/identifiers, null/boolean markers or prose. Compiled rule targets are confined to
`AGENTS.md`, `.farna-rules/` and `.farna-guidance/`. Projected rule files are reported, detection-only data
recorded with reported provenance and the canonical detection-only label; they
are never prevention and projection leaves the out-of-process sandbox floor
properties unchanged.

## Testing Strategy

| Layer | Tool | Speed | DB |
|-------|------|-------|----|
| Unit | pytest | <30s | None (mocked) |
| Integration | testcontainers | <2m | Real Postgres |
| BDD | pytest-bdd | <5m | Real Postgres |
| E2E | Playwright | <10m | Real Postgres + Frontend |

## Graph Contract Direction and Boundaries

**Authoritative path: Pydantic → FastAPI OpenAPI → generated TypeScript.**

The pipeline graph contract has a single source of truth:

1. **Pydantic models** (`backend/src/farna/api/routes/pipelines.py`):
   `PipelineGraphNode`, `PipelineGraphEdge`, `PipelineGraphUpdate`, `PipelineGraphResponse`
   and their nested types (`GraphPosition`, `ConnectorBinding`, `FanOutConfig`, etc.)
   are the *only* authoritative definitions. They carry field constraints, enums,
   validators, and serialisation logic (e.g. `strip_unset_connector_binding_inputs`).

2. **FastAPI OpenAPI** (auto-generated): The route handlers
   `GET /api/v1/pipelines/{pipeline_id}/graph` (response_model=`PipelineGraphResponse`)
   and `PUT /api/v1/pipelines/{pipeline_id}/graph` (request_body=`PipelineGraphUpdate`,
   response_model=`PipelineGraphResponse`) cause FastAPI to emit the full graph
   contract into `openapi.json`. No manual schema authoring is required or permitted.

3. **Generated TypeScript** (`frontend/src/lib/api/schema.ts`): The pinned
   generator `pnpm dlx openapi-typescript@7.13.0` consumes the OpenAPI document
   and produces `components['schemas']` with exact field names, nullability,
   enums, defaults, and nested `$ref` structure. This file is **committed** and
   updated only by the pinned generator (the `schema-freshness` CI gate fails on
   drift). Hand-edits are forbidden.

**What is explicitly NOT part of this contract:**
- A parallel JSON Schema file (`graph.schema.json` or similar). No second
  validation artifact is added; the Pydantic → OpenAPI → TypeScript pipeline
  is the complete contract.
- A second hand-authored JSON Schema artifact. The `schema-freshness` and
  `vue-tsc` gates still police the generated contract. The FAR-2457 canonical
  graph-write gate (`scripts/run_validate_graph_schema.py`, with the
  `.semgrep/canonical-graph-write.yml` rule in pre-commit and CI) is a usage
  check, not a schema source: it fails a frontend graph write that does not
  import and call `validateCanonicalGraph`, whose dependency-free allowlist
  mirrors the backend compiler's accepted node/edge fields.

**Boundaries enforced by tests (FAR-2475):**
- `backend/tests/architecture/test_graph_openapi_contract.py` asserts the
  published OpenAPI components (required/optional/nullable fields, enums,
  defaults, pattern vs enum for `edge_type`, additionalProperties behaviour,
  write-vs-response differences) against **literal pinned expectations**. A
  drift in the Pydantic model fails the test, not the implementation.
- `backend/tests/unit/api/test_pipeline_graph_roundtrip.py` drives the REAL
  REST write/read handlers (`replace_pipeline_graph_endpoint` /
  `get_pipeline_graph_endpoint`) against an in-memory SQLite database,
  asserting semantic field preservation from payload → response → persisted
  JSON → edit snapshot. Includes connector binding write-vs-response parity,
  env-var masking, and MCP/REST equivalence (both funnel through
  `replace_pipeline_graph`).
- `backend/tests/integration/api/test_pipeline_graph_contract.py` (Docker-only)
  mirrors the unit assertions against real Postgres with native advisory locks
  and RLS.
- `frontend/src/types/pipeline-graph-projection.ts` + spec
  (`frontend/src/__tests__/pipeline-graph-projection.spec.ts`) consume the
  generated `components['schemas']` and map to smaller canvas/layout types,
  keeping UI-only layout fields (`selected`, `dragging`, `width`, `height`,
  `zIndex`, edge styling) **strictly separate** from the semantic projection.
  The spec proves the adapter omits UI-only fields and rejects unknown wire
  keys.

**Write-vs-Response differences (intentional):**
- `PipelineGraphUpdate` (request) and `PipelineGraphResponse` (response)
  share identical `nodes`/`edges` `$ref`s, but the response adds
  `validation_issues` and `schema_translation_report` arrays. The response
  serializer strips unset connector binding inputs (`filters`, `data`) that the
  write path persists as ABSENT, so a GET→edit→PUT round-trip is stable.
- Sensitive env vars / context files / parameter overrides are masked on
  every read (`mask_pipeline_graph_node` with `SENSITIVE_VALUE_MASK`) but
  persisted as the real values. A round-tripping masked read does NOT
  overwrite secrets (resolved by `merge_masked_graph_nodes` before write).

**MCP/REST equivalence:**
Both the REST `PUT /graph` and MCP `update_pipeline_graph` validate via
`PipelineGraphUpdate`, serialise via `strip_unset_connector_binding_inputs`,
and persist via `replace_pipeline_graph` (same service layer). The unit test
`test_mcp_and_rest_persist_identical_graph` asserts persisted JSON equivalence
for non-masked fields (and runs whenever the unit suite runs).

**Frontend consumption:**
The editor never uses the full wire types directly. Instead,
`projectGraph` / `projectGraphNode` / `projectGraphEdge` in
`frontend/src/types/pipeline-graph-projection.ts` project the generated
types to smaller `CanvasNodeProjection` / `CanvasEdgeProjection` types.
UI-only state (`selected`, `dragging`, `width`, `height`, `zIndex`,
edge animation/style) lives in separate `CanvasNodeUiState` /
`CanvasEdgeUiState` interfaces and is NEVER sourced from the API payload.
The adapter is pure (constructs new objects), so extra wire keys are dropped.

| Layer | Artifact | Purpose |
|-------|----------|---------|
| Pydantic | `PipelineGraphNode`, `PipelineGraphEdge`, ... | Authoritative definition |
| OpenAPI | `components.schemas.PipelineGraphNode`, ... | Published contract |
| TypeScript | `components['schemas']['PipelineGraphNode']` | Frontend type safety |
| Adapter | `projectGraph*` | Canvas projection (semantic only) |
| UI state | `CanvasNodeUiState` | Editor-owned layout only |

**Adding a new graph field:**
1. Add the field to the relevant Pydantic model with constraints.
2. If it is a write-only or response-only field, document the difference
   in the model docstring and the table above.
3. Run the architecture test; it will fail until the pinned expectation
   is updated (intentional drift detection).
4. Regenerate `frontend/src/lib/api/schema.ts` via `pnpm dlx openapi-typescript@7.13.0`.
5. If the field is UI-relevant, add it to `projectGraphNode`/`projectGraphEdge`.
6. If the field is UI-only (layout, styling), add it to `CanvasNodeUiState`
   instead - it does not belong in the wire contract.
7. For a **node** field, add it to `TEMPLATE_GRAPH_NODE_FIELDS` (carried
   verbatim by template materialisation) in
   `backend/src/farna/core/library_service/install.py`. The coverage guard test
   in `backend/tests/unit/core/library_service/test_install_coverage.py` fails
   until the new field is accounted for (it treats `id`, `agent_id` and
   `output_schema_id` as synthesised/remapped, and `policy_gate` as carried then
   stripped by the import engine). An **edge** field is added to
   `TEMPLATE_GRAPH_EDGE_FIELDS` the same way.

Coverage: `[tool.coverage.run]` in `backend/pyproject.toml` measures **branch** coverage
(not just line coverage) over `src/farna`, and `[tool.coverage.report]` sets
`fail_under = 89`. There is no per-module threshold in that config. Mutation testing
(`[tool.mutmut]`) is configured separately: its `source_paths` is only the whole-package
copy root (`src/farna/`), and the real mutation surface is `only_mutate`, which lists
`db/rls.py`, `core/license.py`, `core/graph_validator/*`,
`core/runtime_config/key_bridge.py`, `auth/jwt.py`, `core/ssrf.py` and
`core/evidence_pack/verify.py`.

### Frontend API-path guard

`backend/tests/architecture/test_frontend_api_paths_resolve.py` extracts every `/api/` string and template literal from `frontend/src` product code, normalizes it (`${expr}` and `:param` → `{param}`, query/fragment stripped), and asserts it resolves (RFC 6570 segment semantics) against the `paths` keys of the generated OpenAPI schema (`frontend/src/lib/api/schema.ts`). A literal that resolves to no schema path fails CI with its `file:line`, unless it is listed in that test's `ALLOWLIST` with a reason. This catches frontend calls to endpoints that were renamed or removed on the backend, which unit tests cannot see because they mock the HTTP layer.
