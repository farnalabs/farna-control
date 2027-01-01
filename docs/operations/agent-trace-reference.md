# Agent trace reference

> Last updated: 2027-01-01
>
> Scope: the optional typed pointer a run keeps to the trace its agent harness wrote to the customer's own Langfuse instance. Decision record: `Repos/devtools/adr/080-agent-trace-reference.md` (ADR 080).

A run keeps one small typed reference per node attempt, pointing at the trace the agent harness wrote to the customer's Langfuse. Farna links out to the customer's own session view; it does not store, load or render trace content. The trace is harness-reported, not platform-observed.

## 1. What a trace reference is, and is not

- **A pointer only.** A `run_trace_refs` row stores host, project id, the three stored correlation tags, the observed OpenCode session id, an optional outbound link and the status. No trace content is stored; there is no embedded viewer and no render-time call to Langfuse.
- **Not evidence.** The harness writes the trace with sandbox-held credentials and the sandbox is agent-writable, so the trace is harness-reported. It is not audit evidence, not tamper-proof, and not in the signed evidence pack.
- **Default off.** Nothing is injected into a sandbox unless the organisation enables an agent trace destination; an unconfigured deployment is unchanged.

Sources: `core/trace_refs.py`, `core/langfuse_readback.py`, `db/models/run_trace_ref.py` and migration `0417_run_trace_refs.py` under `backend/src/farna/`.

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
| `confirmed_at` | Read-back confirmation timestamp; set only by a matched read-back, `null` otherwise. |

### Status ladder

The closed set (`TRACE_STATUS_LADDER`, CHECK-enforced) is `configured | session_seen | confirmed | pending | stale | absent | unverifiable`. `derive_trace_status` derives the initial status from what Farna observed at finalise; the confirmation read-back sweep (section 4) moves it along the rest of the ladder:

| Status | Meaning | Producer |
|---|---|---|
| `configured` | Target configured; no session id observed for this node attempt. | `derive_trace_status` |
| `session_seen` | Session id observed and a target exists; link built, never checked against Langfuse. | `derive_trace_status` |
| `unverifiable` | Session id observed, but no usable target to build or verify a link. | `derive_trace_status` |
| `confirmed` | An API read-back observed the trace at `confirmed_at`. | read-back match |
| `pending` | Between node end and a conclusive read-back (a transient read failure, or no match within the grace window). | read-back |
| `stale` | A previously confirmed trace was missing on a later recheck. | read-back no-match |
| `absent` | No matching trace found after the grace window. | read-back no-match |

Upserts on the same row merge by rank (`_STATUS_RANK`), so a later lower-ranked observation cannot downgrade a stored status, and `confirmed`/`stale` are sticky unless requested.

**Provenance.** `trace_ref_provenance()` labels each fact separately: the trace is **reported** (harness-reported), the session id is **observed** (read from the harness stream), and the tags are **derived** (run, node and attempt). `confirmed_at` is a Farna-observed confirmation that a matching observation existed in the configured Langfuse project at that time; it is not trace content, and the trace itself stays harness-reported. No status is a claim about trace content.

**Link builder.** `build_trace_link` builds `{host}/project/{project_id}/sessions/{session_id}` with `link_kind = "session"`. It accepts an `http`/`https` host only (no credentials, query or fragment) and returns `(None, None)` unless host, project id and session id are all usable. The UI runs the link through `safeExternalUrl` and renders a link only for `session_seen` or `confirmed`; every other state is tag-only.

## 3. Correlation facts

Farna writes three base Langfuse trace tags at sandbox boot through the OpenCode plugin's `tags` option (`build_tags` in `core/trace_refs.py`, shared with `build_agent_trace_tags`): `farna:run_id=<run_id>`, `farna:node_id=<node_id>`, `farna:attempt=<n>`. When a usable organisation slug is available it appends a fourth tag: `farna:instance=<slug>`.

**Attempt semantics.** `<n>` is the dispatch claim number carried by the node dispatch attempt key (`run:<run_id>:node:<node_id>:<claim_count>`), the run's claim count at the moment the node dispatch was reserved (`runs.claim_count`, see `runner_capacity._reserve_runner_dispatch_slot`). It increments on re-claim/re-dispatch of the run, and is not a per-node retry counter or a model-retry count inside one sandbox. `parse_attempt_number` (which derives `farna:attempt` and the `run_trace_refs.attempt` value), `opencode_trace_config.attempt_number_from_attempt_key` and `trace_refs.build_tags` all read that same suffix and share this meaning; no per-node counter or schema column was added. `parse_attempt_number` returns `1` when the suffix is not digits (for example a fail-open hashed claim suffix or a missing key).

**Optional `farna:instance` tag.** The slug is the organisation slug and is non-secret. It is omitted when no usable slug exists or the best-effort slug read fails; the read failure logs `sandbox_agent.agent_trace.instance_slug_read_failed` and dispatch continues. Normalisation trims surrounding whitespace, rejects `None`, empty values, control characters and any character outside ASCII letters, digits, underscore, dot, colon and hyphen (a disallowed slug is rejected and the tag omitted, never rewritten), then truncates deterministically. Langfuse documents a maximum of 200 characters per tag (https://langfuse.com/docs/tracing-features/tags) and drops over-length tags; the `farna:instance=` prefix is 15 characters, so a slug is capped at 185 characters and the full tag is always at most 200. The instance tag is a dispatch-time plugin tag only: `run_trace_refs` keeps its three stored tag columns (`run_tag`, `node_tag`, `attempt_tag`) with no schema change.

**Observed session id.** `parse_session_id` in `backend/src/farna/core/agent_event_evidence.py` reads the top-level `sessionID` from the retained OpenCode JSONL stream; it is stored as `session_id` on the ref. The Langfuse plugin stamps the same value as `session.id` (ADR 080); verified in FAR-3802, where sessionId equalled the opencode `sessionID` observed in the stream.

**The tag is a discovery index, not a join key or proof.** The sandbox is agent-writable, so a tag can be absent, wrong or spoofed. The join is tag plus observed session id: the tag narrows to run, node and attempt, and the observed session id picks the session. A tag alone is reusable across nodes and attempts; a session id alone does not distinguish nodes, attempts or sub-agent sessions.

## 4. Configuration and boot wiring

### Organisation settings

The `agent_trace` block lives on the observability settings endpoint (`GET`/`PUT /api/v1/settings/observability`, feature-gated on `observability`, `backend/src/farna/api/routes/observability.py`), stored at `organisations.otel_config_json.agent_trace`. The organisation settings UI (`SettingsObservabilityView.vue`) exposes the block and sends vault key names as `secretref://<key>` references.

| Field | Notes |
|---|---|
| `enabled` | Boolean, default `false`. |
| `provider` | `langfuse`; empty while disabled, required when enabled. |
| `host` | Langfuse base URL; validated by `validate_outbound_url_async` when enabled. |
| `project_id` | Langfuse project id (non-secret URL id). |
| `public_key_ref`, `secret_key_ref` | Write keys used by the sandbox harness; `secretref://` vault references only, a raw secret is rejected with 422. |
| `read_public_key_ref`, `read_secret_key_ref` | Optional Langfuse read-back pair, separate from the write keys and never injected into a sandbox; `secretref://` vault references only, a raw secret is rejected with 422. |

A partial update merges onto the stored block and validates the effective block; when enabled, `provider`, `host`, `project_id` and both write refs are required, while the read refs stay optional. The write is one atomic nested patch of only the supplied sub-fields. The response returns `enabled`, `provider`, `host`, `project_id` and the booleans `has_public_key_ref` / `has_secret_key_ref` / `has_read_public_key_ref` / `has_read_secret_key_ref`, never the refs or key values.

### Per-dispatch wiring

Both sandbox dispatch paths resolve the destination through `_resolve_agent_trace_payload` (`core/pipeline_engine/node_sandbox_commands.py`): `sandbox_agent/execution.py::_sandbox_prepare_exec_environment` and `bundled_runner/runner_dispatch.py::_resolve_sandbox_envs_with_script_setup`.

It returns `None` while the destination is off; a settings-read failure logs `sandbox_agent.agent_trace.settings_read_failed` and degrades to default-off. When enabled it validates the provider, required fields and node capability (`node_supports_opencode_trace`: script mode is never traceable; an explicit `opencode`/`opencodev1` harness, an `opencode` command token, or an `opencode`/`*-opencode` template is determinable OpenCode; anything else is refused), then resolves both vault refs under the org RLS context. Any refusal raises `AgentTraceUnavailableError` (`error_code = "config.error"`) instead of silently sending nothing.

`_build_sandbox_envs` then injects, after node `env_vars_extra` so a node cannot redirect the destination:

- `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL`; the keys are sandbox-visible by design because the harness writes the trace with them.
- a merged `OPENCODE_CONFIG_CONTENT` (`build_opencode_trace_config` in `core/opencode_trace_config.py`), applied after the egress-helper config so provider routing and the plugin both survive. The entry is `["@langfuse/opencode-observability-plugin", {"tags": [run_tag, node_tag, attempt_tag]}]`, with the optional `farna:instance=<slug>` appended when a usable slug is readable; existing keys and plugins are preserved and duplicates collapsed. Invalid existing JSON or a non-list `plugin` raises `OpenCodeTraceConfigError`, surfaced as `AgentTraceUnavailableError`.

**Plugin resolution in the bundled runner.** The first-party runner image (`deploy/docker/runner-opencode.Dockerfile`) preinstalls the pinned plugin version (`LANGFUSE_OPENCODE_PLUGIN_VERSION`, currently `0.7.0`) into `/opt/farna-opencode-plugins` at build time with `--ignore-scripts`, and verifies the installed package version and `dist/index.js` at build time; no runtime npm install is needed. Before starting opencode, the runner wrapper (`core/bundled_runner/runner_wrapper.py`) rewrites the Langfuse plugin entries in `OPENCODE_CONFIG_CONTENT` — both the bare package spec and versioned `@langfuse/opencode-observability-plugin@<version>` spellings — to `file:///opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js` when that file exists, preserving plugin options such as `tags` and unrelated plugin entries. When the preinstalled file is absent (for example a BYO or E2B image), the wrapper leaves the config unchanged and opencode resolves the package spec from npm as before; `OPENCODE_TRACE_PLUGIN_SPEC` in `core/opencode_trace_config.py` stays the package spec. Malformed `OPENCODE_CONFIG_CONTENT` is left unchanged by the rewrite. The Farna Control OpenCode E2B template preinstall is not covered by this change and is tracked as FAR-3827.

### Trace-ref target on the Farna side

`record_run_trace_refs` is called from the terminal finalize paths (`finalize_cost`, `salvage_cancelled_run_cost`, `_finalize_failed_run` in `core/cost_controller/finalize.py`). It resolves the target through `resolve_langfuse_target_for_org` (`core/trace_refs.py`), so the org `agent_trace` block is the source for host and project id. An explicitly stored block (enabled or disabled) is authoritative and never falls back to process environment; the `LANGFUSE_HOST` / `LANGFUSE_PROJECT_ID` env fallback (`resolve_langfuse_target`) applies only when no block was ever stored.

Recording is fail-open: it reads merged node telemetry (`agent_stdout` plus `attempt_key`) and retained raw-output markers, writes one row per `(node_id, attempt, provider)`, and skips a node attempt with neither a session id nor a target. Any failure is logged and swallowed; a trace ref never changes a run's outcome.

### Read-back confirmation and sweep

`core/langfuse_readback.py` verifies a ref against the Langfuse project's read API once the organisation has an enabled `agent_trace` block with a usable `host` and `project_id` and both read refs (`read_public_key_ref`, `read_secret_key_ref`). Without the read refs the sweep records `orgs_skipped_no_read_key` and leaves every status unchanged: an unconfigured or write-only deployment never advances a status to `confirmed`.

The read call is `GET {host}/api/public/v2/observations` with HTTP Basic auth from the read key pair, `fields=core,basic,trace_context` and a `fromStartTime` lookback of 30 days before the ref row's creation. When the ref has an observed session id the request filters with `sessionId=<id>`; otherwise it uses the v4 structured `filter` array on the `tags` column with the run tag. A response confirms the ref only when an observation carries all three exact derived tags (`farna:run_id=<run_id>`, `farna:node_id=<node_id>`, `farna:attempt=<n>`) and, when known, the observed `sessionId`. An unmatched page that still carries a pagination cursor is inconclusive, never evidence of absence.

Transitions (`apply_readback_outcome`, pure):

- match -> `confirmed` with `confirmed_at` (an existing timestamp is preserved while the ref stays confirmed; a stale ref that matches again gets a fresh timestamp);
- no match within the 600s grace window -> `pending`; past it -> `absent`; a previously confirmed ref that misses -> `stale`;
- transient failure (timeout, non-2xx, malformed payload, inconclusive cursor page, refused client) -> `pending` for an unverified ref and unchanged for a settled one (`confirmed`, `stale`, `absent`);
- `unverifiable` is never rewritten.

Every failure is logged without credentials and carries a typed `failure_kind`: `auth` (401/403), `network` (transport errors, 5xx, client unavailability) or `contract` (other 4xx, malformed/oversized payload). A failed read-back never upgrades a status.

The sweep (`verify_trace_refs_sweep`) runs from the 60s system reconcile (`_sweep_trace_refs` in `core/cron_helpers.py`), so a killed or timed-out run whose ref was recorded at finalise is rechecked later instead of being marked absent at node end. It is bounded to 50 refs per organisation and 15 seconds per tick, reads refs only for the currently configured `host` and `project_id` (a destination change never sends the live read key to an old host), reads in one short transaction, performs HTTP reads outside it, and applies each update with a compare-and-set on the status it read (a concurrent writer wins; the next tick re-evaluates). Pacing uses the row's `updated_at` as last-checked: unverified refs (`configured`, `session_seen`, `pending`) every 300s; settled re-audit refs (`confirmed`, `stale`) every 24h. `absent` is settled and `unverifiable` has no read target. Every query and update is scoped by `organisation_id` inside that organisation's RLS context.

### Reading and rendering

- REST: `GET /api/v1/runs/{run_id}` returns `trace_refs` (`RunResponse.trace_refs`, list of `TraceRefResponse`); an operational or timeout read failure degrades the field to `null` and logs `runs.trace_refs_unavailable`.
- MCP: `get_run_status(detail=true)` returns `trace_refs` via the same `trace_ref_contract` serializer; `detail=false` omits it.
- UI: `frontend/src/components/runs/RunTraceRefsBlock.vue` renders the run-level block and per-node inline rows in `RunDetailView.vue`, with a copy-tag button and a link only in the states in section 2.

## 5. Known limits and pending verification

| Ticket | Limit / pending item |
|---|---|
| FAR-3802 | Verified against self-hosted Langfuse 4.108.0 and opencode 1.18.35 with plugin 0.7.0. OpenCode fetched the plugin from npm, honoured `OPENCODE_CONFIG_CONTENT` and loaded it. The plugin read `LANGFUSE_BASE_URL` (fallback `LANGFUSE_BASEURL`). All observations carried the exact tags `farna:run_id`, `farna:node_id`, `farna:attempt`, and `sessionId` equalled the opencode `sessionID` observed in the stream. The generation captured the prompt and the output including the model's reasoning ("thinking") block and `usage_details` with reasoning tokens; the plugin README and source confirm tool content is sent too. Remaining item: the Farna runner sandbox's ability to resolve the plugin was tracked as FAR-3807 (below); the first-party runner image now preinstalls it and the wrapper resolves the file URL. |
| FAR-3803 | Confirmation read-back and sweep built: optional read refs on `agent_trace`, bounded `GET /api/public/v2/observations` read-back, and the 60s reconcile sweep. Read-back API finding: Langfuse 4.108 (events-only mode) returns 404 for the legacy `GET /api/public/traces` (list and by id: "This endpoint is not available on deployments running in Langfuse v4 events_only mode"); the v4 read API is `GET /api/public/v2/observations` (requires `fromStartTime`; the `sessionId` and `tags` filters were verified to return the trace's observations), which is what the sweep targets. Not verified live against a Langfuse instance by this ticket's tests (HTTP is mocked; the API shape rests on the FAR-3802/3803 investigation). |
| FAR-3804 | Settings UI built in `SettingsObservabilityView.vue`; the block is also configurable through the settings API. |
| FAR-3805 | Implemented: `farna:attempt` kept as the dispatch claim number (suffix of the dispatch attempt key; increments on re-claim/re-dispatch, not a model-retry count inside one sandbox) and documented across `parse_attempt_number`, `attempt_number_from_attempt_key`, `build_tags` and `run_trace_refs.attempt`; optional `farna:instance=<slug>` tag appended at dispatch when the organisation slug is readable (non-secret, normalised, omitted on unreadable/unusable slug, capped at 185 slug chars so the tag stays within Langfuse's 200-character limit); no schema column added. |
| FAR-3806 | Run-detail Agent trace block follow-ups: copy-failure styling and a RunDetailView wiring test. |
| FAR-3807 | First-party runner image preinstalls plugin 0.7.0 at `/opt/farna-opencode-plugins` (`LANGFUSE_OPENCODE_PLUGIN_VERSION`) and the runner wrapper rewrites the trace plugin entry to its file URL when that file exists; BYO/E2B images without the preinstall keep package-spec resolution and still need npm access. The Farna Control OpenCode E2B template preinstall is not covered by this change and is tracked as FAR-3827. Image smoke asserts the preinstalled file, installed version 0.7.0 and local module import, and that the wrapper emits the file URL; it also runs real opencode in the image with that file URL against loopback fake model and Langfuse endpoints and asserts the exported OTLP trace spans carry `farna:run_id`, `farna:node_id` and `farna:attempt` plus the opencode `session.id`. This smoke proof covers real opencode, the preinstalled plugin, the wrapper rewrite and loopback fake model/Langfuse endpoints; a full live Farna Agents bundled-runner engine run against a real or self-hosted Langfuse is not covered by this change and is tracked as FAR-3828. |

## 6. Investigation: start in Farna

1. Open the run detail. The Agent trace block lists one row per node attempt with its status, tags and, when available, a link to the customer's Langfuse session.
2. Copy `farna:run_id=<run_id>` and search the customer's Langfuse for it; the `farna:node_id` and `farna:attempt` tags narrow to one node attempt.
3. Read the observed `session_id` from the same ref. The join is tag plus observed session id.
4. When no link is shown, the row still carries the tags: search by tag. A missing link is not evidence the trace is absent; it means Farna has no usable link. Only `absent` (no match in a read-back past the grace window) reports a missing trace, and only when the organisation configured the read credential; `session_seen` and `pending` mean not yet confirmed.
5. An MCP-capable assistant connected to the Farna Control MCP (which returns `trace_refs` on `get_run_status` detail) and a Langfuse MCP can read the ref from Farna and look up the trace in Langfuse by tag and session id.

## 7. What is not claimed

- The trace is harness-reported and agent-writable: not verified by Farna, not observed by Farna, not evidence, not audit evidence, not tamper-proof.
- No status is a claim about trace content or complete coverage of what the agent did.
- Enabling tracing copies the organisation's Langfuse write keys into the sandbox and the harness sends trace data to the customer's own Langfuse. Any "nothing leaves your instance" statement must carry that qualification.
- Farna stores no trace content and renders no trace content. When the optional read credential is configured, Farna queries the Langfuse observations read API to confirm a ref's existence; that read-back is a Farna-observed existence check, not a verification of the trace's content, and a machine without the read credential never reads traces. Do not claim Farna never reads traces on a read-back-enabled deployment.
- No partnership, bundled service or one-click setup is implied: the customer supplies their own Langfuse and its keys.

## 8. Code map

Paths are under `backend/src/farna/` unless noted.

- `core/trace_refs.py`: contract, tags, link builder, status derivation, record/load.
- `core/langfuse_readback.py`: read credentials resolution, bounded observations read-back, pure status transition, per-org sweep; wired from `_sweep_trace_refs` in `core/cron_helpers.py`.
- `core/opencode_trace_config.py`: config merge, tags, capability check, `AgentTraceUnavailableError`.
- `deploy/docker/runner-opencode.Dockerfile`: first-party runner image; preinstalls the pinned Langfuse trace plugin.
- `core/bundled_runner/runner_wrapper.py`: runner bootstrap wrapper; resolves the trace plugin to the preinstalled file URL when present.
- `core/pipeline_engine/node_sandbox_commands.py`: `_build_sandbox_envs`, `_resolve_agent_trace_payload`; callers in `core/pipeline_engine/sandbox_agent/execution.py` and `core/bundled_runner/runner_dispatch.py`.
- `api/routes/observability.py`: settings API; `core/cost_controller/finalize.py`: ref persistence call sites.
- `db/models/run_trace_ref.py`, `db/migrations/versions/0417_run_trace_refs.py`: table and migration; `api/routes/runs.py`, `api/mcp_tools/runs.py`: exposure.
- `frontend/src/components/runs/RunTraceRefsBlock.vue`, `frontend/src/views/RunDetailView.vue`: UI.
- `core/agent_event_evidence.py`: `parse_session_id`.
- `Repos/devtools/adr/080-agent-trace-reference.md`: decision record.
