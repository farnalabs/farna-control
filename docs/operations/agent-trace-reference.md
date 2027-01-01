# Agent trace reference

> Last updated: 2027-01-01
>
> Scope: the optional typed pointer a run keeps to the trace its agent harness wrote to the customer's own Langfuse instance. Decision record: `Repos/devtools/adr/080-agent-trace-reference.md` (ADR 080).

A run keeps one small typed reference per node attempt, pointing at the trace the agent harness wrote to the customer's Langfuse. Farna links out to the customer's own session view; it does not store, load or render trace content. The trace is harness-reported, not platform-observed.

## 1. What a trace reference is, and is not

- **A pointer only.** A `run_trace_refs` row stores host, project id, the three correlation tags, the observed OpenCode session id, an optional outbound link and the status. No trace content is stored; there is no embedded viewer and no render-time call to Langfuse.
- **Not evidence.** The harness writes the trace with sandbox-held credentials and the sandbox is agent-writable, so the trace is harness-reported. It is not audit evidence, not tamper-proof, and not in the signed evidence pack.
- **Default off.** Nothing is injected into a sandbox unless the organisation enables an agent trace destination; an unconfigured deployment is unchanged.

Sources: `core/trace_refs.py`, `db/models/run_trace_ref.py` and migration `0417_run_trace_refs.py` under `backend/src/farna/`.

## 2. Record shape

One row per `(run_id, node_id, attempt, provider)`; `run_id` cascades with the run and migration `0417_run_trace_refs` applies the `rls_org_isolation` policy.

| Field | Meaning |
|---|---|
| `provider` | Trace viewer kind; only `langfuse` is produced. |
| `node_id`, `attempt` | The node attempt the reference points at. |
| `host`, `project_id` | Snapshotted destination; a later settings change cannot retarget an existing link. |
| `run_tag`, `node_tag`, `attempt_tag` | The exact tags Farna derived for this attempt. |
| `session_id` | The OpenCode session id observed on the harness output stream, when present. |
| `link`, `link_kind` | Outbound Langfuse session link (or `null`); only `session` is produced (`trace` is reserved in the CHECK constraint). |
| `status` | One value from the closed ladder below. |
| `provenance` | Per-fact provenance classes, kept separate. |
| `confirmed_at` | Confirmation read-back timestamp; always `null` in this slice. |

### Status ladder

The closed set (`TRACE_STATUS_LADDER`, CHECK-enforced) is `configured | session_seen | confirmed | pending | stale | absent | unverifiable`. `derive_trace_status` derives the status from what Farna observed:

| Status | Meaning | Produced now? |
|---|---|---|
| `configured` | Target configured; no session id observed for this node attempt. | Yes |
| `session_seen` | Session id observed and a target exists; link built, never checked against Langfuse. | Yes |
| `unverifiable` | Session id observed, but no usable target to build or verify a link. | Yes |
| `confirmed` | Reserved: an API read-back found the trace at `confirmed_at`. | No (FAR-3803) |
| `pending` | Reserved: between node end and the confirmation recheck. | No (FAR-3803) |
| `stale` | Reserved: a confirmed trace missing on a later recheck. | No (FAR-3803) |
| `absent` | Reserved: no matching trace found after a grace window. | No (FAR-3803) |

No production caller passes an explicit status or `confirmed_at` today. Upserts merge by rank (`_STATUS_RANK`), so a later lower-ranked observation cannot downgrade a stored status, and `confirmed`/`stale` are sticky unless requested.

**Provenance.** `trace_ref_provenance()` labels each fact separately: the trace is **reported** (harness-reported), the session id is **observed** (read from the harness stream), and the tags are **derived** (run, node and attempt). No status is a claim about trace content; at most it records observed correlation, or (later) a read-back timestamp.

**Link builder.** `build_trace_link` builds `{host}/project/{project_id}/sessions/{session_id}` with `link_kind = "session"`. It accepts an `http`/`https` host only (no credentials, query or fragment) and returns `(None, None)` unless host, project id and session id are all usable. The UI runs the link through `safeExternalUrl` and renders a link only for `session_seen` or `confirmed`; every other state is tag-only.

## 3. Correlation facts

Farna writes three Langfuse trace tags at sandbox boot through the OpenCode plugin's `tags` option (`build_tags` in `core/trace_refs.py`, shared with `build_agent_trace_tags`): `farna:run_id=<run_id>`, `farna:node_id=<node_id>`, `farna:attempt=<n>`.

**Attempt semantics.** `<n>` is the numeric suffix of the dispatch attempt key (`run:<run_id>:node:<node_id>:<suffix>`), the run's claim count at dispatch (`runs.claim_count`, see `runner_capacity._reserve_runner_dispatch_slot`). `parse_attempt_number` returns `1` when the suffix is not digits (for example a fail-open hashed claim suffix or a missing key). It is not a per-node attempt counter; the meaning is tracked in FAR-3805.

**Observed session id.** `parse_session_id` in `backend/src/farna/core/agent_event_evidence.py` reads the top-level `sessionID` from the retained OpenCode JSONL stream; it is stored as `session_id` on the ref. The Langfuse plugin stamps the same value as `session.id` (ADR 080); verified in FAR-3802, where sessionId equalled the opencode `sessionID` observed in the stream.

**The tag is a discovery index, not a join key or proof.** The sandbox is agent-writable, so a tag can be absent, wrong or spoofed. The join is tag plus observed session id: the tag narrows to run, node and attempt, and the observed session id picks the session. A tag alone is reusable across nodes and attempts; a session id alone does not distinguish nodes, attempts or sub-agent sessions.

## 4. Configuration and boot wiring

### Organisation settings

The `agent_trace` block lives on the observability settings endpoint (`GET`/`PUT /api/v1/settings/observability`, feature-gated on `observability`, `backend/src/farna/api/routes/observability.py`), stored at `organisations.otel_config_json.agent_trace`.

| Field | Notes |
|---|---|
| `enabled` | Boolean, default `false`. |
| `provider` | `langfuse`; empty while disabled, required when enabled. |
| `host` | Langfuse base URL; validated by `validate_outbound_url_async` when enabled. |
| `project_id` | Langfuse project id (non-secret URL id). |
| `public_key_ref`, `secret_key_ref` | `secretref://` vault references only; a raw secret is rejected with 422. |

A partial update merges onto the stored block and validates the effective block; when enabled, `provider`, `host`, `project_id` and both refs are required. The write is one atomic nested patch of only the supplied sub-fields. The response returns `enabled`, `provider`, `host`, `project_id` and the booleans `has_public_key_ref` / `has_secret_key_ref`, never the refs or key values.

### Per-dispatch wiring

Both sandbox dispatch paths resolve the destination through `_resolve_agent_trace_payload` (`core/pipeline_engine/node_sandbox_commands.py`): `sandbox_agent/execution.py::_sandbox_prepare_exec_environment` and `bundled_runner/runner_dispatch.py::_resolve_sandbox_envs_with_script_setup`.

It returns `None` while the destination is off; a settings-read failure logs `sandbox_agent.agent_trace.settings_read_failed` and degrades to default-off. When enabled it validates the provider, required fields and node capability (`node_supports_opencode_trace`: script mode is never traceable; an explicit `opencode`/`opencodev1` harness, an `opencode` command token, or an `opencode`/`*-opencode` template is determinable OpenCode; anything else is refused), then resolves both vault refs under the org RLS context. Any refusal raises `AgentTraceUnavailableError` (`error_code = "config.error"`) instead of silently sending nothing.

`_build_sandbox_envs` then injects, after node `env_vars_extra` so a node cannot redirect the destination:

- `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL`; the keys are sandbox-visible by design because the harness writes the trace with them.
- a merged `OPENCODE_CONFIG_CONTENT` (`build_opencode_trace_config` in `core/opencode_trace_config.py`), applied after the egress-helper config so provider routing and the plugin both survive. The entry is `["@langfuse/opencode-observability-plugin", {"tags": [run_tag, node_tag, attempt_tag]}]`; existing keys and plugins are preserved and duplicates collapsed. Invalid existing JSON or a non-list `plugin` raises `OpenCodeTraceConfigError`, surfaced as `AgentTraceUnavailableError`.

**Plugin resolution in the bundled runner.** The first-party runner image (`deploy/docker/runner-opencode.Dockerfile`) preinstalls the pinned plugin version (`LANGFUSE_OPENCODE_PLUGIN_VERSION`, currently `0.7.0`) into `/opt/farna-opencode-plugins` at build time with `--ignore-scripts`, and verifies the installed package version and `dist/index.js` at build time; no runtime npm install is needed. Before starting opencode, the runner wrapper (`core/bundled_runner/runner_wrapper.py`) rewrites the Langfuse plugin entries in `OPENCODE_CONFIG_CONTENT` — both the bare package spec and versioned `@langfuse/opencode-observability-plugin@<version>` spellings — to `file:///opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js` when that file exists, preserving plugin options such as `tags` and unrelated plugin entries. When the preinstalled file is absent (for example a BYO or E2B image), the wrapper leaves the config unchanged and opencode resolves the package spec from npm as before; `OPENCODE_TRACE_PLUGIN_SPEC` in `core/opencode_trace_config.py` stays the package spec. Malformed `OPENCODE_CONFIG_CONTENT` is left unchanged by the rewrite. The E2B `opencode` / `modulo-opencode` template preinstall is not covered by this change and is tracked as FAR-3827.

### Trace-ref target on the Farna side

`record_run_trace_refs` is called from the terminal finalize paths (`finalize_cost`, `salvage_cancelled_run_cost`, `_finalize_failed_run` in `core/cost_controller/finalize.py`). It resolves the target through `resolve_langfuse_target_for_org` (`core/trace_refs.py`), so the org `agent_trace` block is the source for host and project id. An explicitly stored block (enabled or disabled) is authoritative and never falls back to process environment; the `LANGFUSE_HOST` / `LANGFUSE_PROJECT_ID` env fallback (`resolve_langfuse_target`) applies only when no block was ever stored.

Recording is fail-open: it reads merged node telemetry (`agent_stdout` plus `attempt_key`) and retained raw-output markers, writes one row per `(node_id, attempt, provider)`, and skips a node attempt with neither a session id nor a target. Any failure is logged and swallowed; a trace ref never changes a run's outcome.

### Reading and rendering

- REST: `GET /api/v1/runs/{run_id}` returns `trace_refs` (`RunResponse.trace_refs`, list of `TraceRefResponse`); an operational or timeout read failure degrades the field to `null` and logs `runs.trace_refs_unavailable`.
- MCP: `get_run_status(detail=true)` returns `trace_refs` via the same `trace_ref_contract` serializer; `detail=false` omits it.
- UI: `frontend/src/components/runs/RunTraceRefsBlock.vue` renders the run-level block and per-node inline rows in `RunDetailView.vue`, with a copy-tag button and a link only in the states in section 2.

## 5. Known limits and pending verification

| Ticket | Limit / pending item |
|---|---|
| FAR-3802 | Verified against self-hosted Langfuse 4.108.0 and opencode 1.18.35 with plugin 0.7.0. OpenCode fetched the plugin from npm, honoured `OPENCODE_CONFIG_CONTENT` and loaded it. The plugin read `LANGFUSE_BASE_URL` (fallback `LANGFUSE_BASEURL`). All observations carried the exact tags `farna:run_id`, `farna:node_id`, `farna:attempt`, and `sessionId` equalled the opencode `sessionID` observed in the stream. The generation captured the prompt and the output including the model's reasoning ("thinking") block and `usage_details` with reasoning tokens; the plugin README and source confirm tool content is sent too. The host verification ran with npm access; the runner-sandbox resolution gap is addressed by FAR-3807 below. |
| FAR-3807 | First-party runner image preinstalls plugin 0.7.0 at `/opt/farna-opencode-plugins` (`LANGFUSE_OPENCODE_PLUGIN_VERSION`) and the runner wrapper rewrites the trace plugin entry to its file URL when that file exists; BYO/E2B images without the preinstall keep package-spec resolution and still need npm access. The E2B `opencode` / `modulo-opencode` template preinstall is not covered by this change and is tracked as FAR-3827. Image smoke asserts the preinstalled file, installed version 0.7.0 and local module import, and that the wrapper emits the file URL; it also runs real opencode in the image with that file URL against loopback fake model and Langfuse endpoints and asserts the exported OTLP trace spans carry `farna:run_id`, `farna:node_id` and `farna:attempt` plus the opencode `session.id`. This smoke proof covers real opencode, the preinstalled plugin, the wrapper rewrite and loopback fake model/Langfuse endpoints; a full live Farna Agents bundled-runner engine run against a real or self-hosted Langfuse is not covered by this change and is tracked as FAR-3828. |
| FAR-3803 | Confirmation read-back and sweep not built; `confirmed`, `pending`, `stale` and `absent` are reserved; no read credential exists. Read-back API finding: Langfuse 4.108 (events-only mode) returns 404 for the legacy `GET /api/public/traces` (list and by id: "This endpoint is not available on deployments running in Langfuse v4 events_only mode"). The v4 read API is `GET /api/public/v2/observations` (requires `fromStartTime`; the `sessionId` and `tags` filters were verified to return the trace's observations). FAR-3803 must target this v2 observations API, not the legacy traces endpoint. |
| FAR-3804 | Settings UI not built; the block is configurable only through the settings API today. |
| FAR-3805 | `farna:attempt` semantics decision and optional `farna:instance` tag (`farna:instance` not implemented). |
| FAR-3806 | Run-detail Agent trace block follow-ups: copy-failure styling and a RunDetailView wiring test. |

## 6. Investigation: start in Farna

1. Open the run detail. The Agent trace block lists one row per node attempt with its status, tags and, when available, a link to the customer's Langfuse session.
2. Copy `farna:run_id=<run_id>` and search the customer's Langfuse for it; the `farna:node_id` and `farna:attempt` tags narrow to one node attempt.
3. Read the observed `session_id` from the same ref. The join is tag plus observed session id.
4. When no link is shown, the row still carries the tags: search by tag. A missing link is not evidence the trace is absent; it means Farna has no usable link.
5. An MCP-capable assistant connected to the Farna Control MCP (which returns `trace_refs` on `get_run_status` detail) and a Langfuse MCP can read the ref from Farna and look up the trace in Langfuse by tag and session id.

## 7. What is not claimed

- The trace is harness-reported and agent-writable: not verified by Farna, not observed by Farna, not evidence, not audit evidence, not tamper-proof.
- No status is a claim about trace content or complete coverage of what the agent did.
- Enabling tracing copies the organisation's Langfuse write keys into the sandbox and the harness sends trace data to the customer's own Langfuse. Any "nothing leaves your instance" statement must carry that qualification.
- Farna stores no trace content and makes no trace-viewer read call in this slice. Once a read credential is added for confirmation (FAR-3803), Farna will query the project; do not claim Farna never reads traces.
- No partnership, bundled service or one-click setup is implied: the customer supplies their own Langfuse and its keys.

## 8. Code map

Paths are under `backend/src/farna/` unless noted.

- `core/trace_refs.py`: contract, tags, link builder, status derivation, record/load.
- `core/opencode_trace_config.py`: config merge, tags, capability check, `AgentTraceUnavailableError`.
- `deploy/docker/runner-opencode.Dockerfile`: first-party runner image; preinstalls the pinned Langfuse trace plugin.
- `core/bundled_runner/runner_wrapper.py`: runner bootstrap wrapper; resolves the trace plugin to the preinstalled file URL when present.
- `core/pipeline_engine/node_sandbox_commands.py`: `_build_sandbox_envs`, `_resolve_agent_trace_payload`; callers in `core/pipeline_engine/sandbox_agent/execution.py` and `core/bundled_runner/runner_dispatch.py`.
- `api/routes/observability.py`: settings API; `core/cost_controller/finalize.py`: ref persistence call sites.
- `db/models/run_trace_ref.py`, `db/migrations/versions/0417_run_trace_refs.py`: table and migration; `api/routes/runs.py`, `api/mcp_tools/runs.py`: exposure.
- `frontend/src/components/runs/RunTraceRefsBlock.vue`, `frontend/src/views/RunDetailView.vue`: UI.
- `core/agent_event_evidence.py`: `parse_session_id`.
- `Repos/devtools/adr/080-agent-trace-reference.md`: decision record.
