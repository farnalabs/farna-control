# Sensitive Data Handling in Agent Outputs

This document describes what constitutes sensitive data in Farna Control agent outputs,
how the platform protects it, and best practices for agent authors.

---

## What Constitutes Sensitive Data

Sensitive data includes any value that, if exposed, could compromise security,
privacy, or access control. In Farna Control, sensitive data falls into these categories:

| Category | Examples | Typical keys |
|---|---|---|
| **API credentials** | API keys, tokens, secrets | `api_key`, `token`, `secret`, `credential` |
| **Authentication secrets** | Passwords, auth tokens, bearer tokens | `password`, `passwd`, `auth_token`, `bearer_token` |
| **Encryption material** | Encryption keys, session keys | `encryption_key`, `session_key`, `fernet_key` |
| **Service identifiers** | Access keys, client secrets | `access_key`, `secret_key`, `client_secret`, `private_key` |
| **OAuth material** | Refresh tokens, client IDs | `refresh_token`, `client_id` |

### Key pattern detection

Farna Control detects sensitive fields by matching key names against known patterns.
The detection is **case-insensitive** and normalises dashes and spaces to
underscores before matching. Any key whose lowercased, normalised name
**contains** any of these substrings is treated as sensitive:

- `token`
- `secret`
- `api_key`
- `password`
- `passwd`
- `key`
- `credential`
- `database_url`
- `encryption`
- `signing`
- `private`

This substring-based approach means `auth_token`, `bearer_token`,
`webhook_secret`, and `session_key` are all automatically caught without
being listed explicitly.

---

## How Farna Control Handles Sensitive Data

### 1. API response masking

All API responses that could contain sensitive values (connector configs,
SSO provider details, observability settings, agent outputs) mask those
values as `••••••` (six bullet characters, Unicode `U+2022`).

Masking is applied at these points:

| Endpoint / tool | Mechanism | Coverage |
|---|---|---|
| `GET /api/v1/connectors/{id}` | `mask_config_json()` on `config_json` | Top-level sensitive keys |
| `GET /api/v1/triggers/{id}` | `mask_config_json()` on `config_json` | Top-level sensitive keys |
| MCP `get_trigger` / `update_trigger` tools — FAR-1732 | `mask_config_json()` on `config_json` in `_trigger_detail_dict` (`mcp_server.py`) | Same masking as the REST trigger detail; the `input_template` echo derives from the masked config |
| `GET /api/v1/settings/observability` | `_mask_headers()` on OTLP headers | Known header keys |
| `GET /api/v1/runs/{run_id}/nodes/{node_id}/output` | `_mask_output_value()` recursive traversal | Nested sensitive keys, depth-limited to 20 |
| `GET /api/v1/runs/{run_id}/io` | `_mask_output_value()` on `outputs_json` | Nested sensitive keys |
| `GET /api/v1/runs/{run_id}/events` and `GET /api/v1/runs/{run_id}/ws` (`run_events.payload`) | Redacted at the **publish site** before persistence: the executor scrubs error detail before publishing, so the durable `run_events.payload` column never stores a raw traceback; the WebSocket forwarder re-scrubs error fields on read as defence-in-depth | Error-bearing payload keys (`detail` / `error` / `stall_reason`) are scrubbed before the row is written, so replay serves the same redacted payload and there is no separate read-side unmasking surface |
| `GET /api/v1/runs/{run_id}/export-fixture` | `_mask_output_value()` on `outputs_json` and `input_payload`; `mask_pipeline_graph_node()` on each node of `snapshot_graph_json` (via the shared snapshot-graph helper) | Nested sensitive keys; snapshot graph node credentials masked as on the graph read |
| `POST /api/v1/runs/diff` | `_mask_output_value()` on both sides | Nested sensitive keys |
| `POST /api/v1/runs/{run_id}/nodes/{node_id}/prompt/reveal` | `_mask_prompt_text()` / `_mask_message_list()` | Regex-based credential masking in prompt text |
| `get_run_output` MCP tool | `_mask_output_value()` from `runs.py` | Nested sensitive keys, returns `masked_fields` list |
| Admin SSO routes | `SensitiveValue` Pydantic type | Auto-masks on serialisation |
| `GET /api/v1/pipelines/{id}/graph` (and convert/revert responses) | `mask_pipeline_graph_node()` on every node | Sensitive env-var keys masked whole; remaining env values + context file contents redacted by the canonical secret-VALUE patterns; `composite_parameter_values` / `parameter_overrides` deep-masked |
| `GET /api/v1/pipelines/{id}/snapshots/{snapshot_id}` | `mask_pipeline_graph_node()` on each node of `graph_json` | Same node masking as the graph read |
| Snapshot diff endpoint | `mask_pipeline_graph_node()` on `nodes_added` / `nodes_removed` and the diffed graphs | Same node masking |
| `GET /api/v1/composite-templates/...` (list / get / create / patch / restore / editor GET+PUT) | `mask_pipeline_graph_node()` on every node of `sub_pipeline_graph_json` (via `_mask_sub_pipeline_graph` / `_mask_template_response`) | Same node masking as the pipeline graph read; the editor PUT and the PATCH endpoint resolve mask echoes against the stored template nodes via `merge_masked_graph_nodes()` |
| `POST /api/v1/pipelines/{id}/save-as-composite` | No write-side masking (FAR-1374) - `resolve_and_reject_mask_sentinels()` runs instead | The template stores the pipeline's declared credential values AS-IS (parity with `pipelines.graph_nodes_json`, which has never masked on write); every template READ surface masks. A submitted mask sentinel is refused 422 (`COMPOSITE_SUBGRAPH_MASKED_CREDENTIAL`) before anything persists |
| MCP `get_pipeline_graph` tool | `mask_pipeline_graph_node()` on every node of the response | Same node masking as the REST graph read |
| MCP `update_pipeline_graph` tool | `merge_masked_graph_nodes()` before the write; `mask_pipeline_graph_node()` on the response | Same read/write neutrality as the REST graph endpoint |
| MCP `modulo://pipelines/{id}/snapshots/{snapshot_id}` resource | `mask_pipeline_graph_node()` on each node of `graph_json` before rendering | Same node masking as the REST snapshot detail |
| `POST /api/v1/library/export/{pipeline_id}?format=v1` | `strip_graph_node_credentials()` on `graph_nodes_json` — **STRIP**, not mask | Credential entries are removed and recorded in `redacted_credentials`, never masked (see §6) |
| Every `LibraryPrimitiveResponse` read surface (`GET /api/v1/libraries` list / get / create / patch / delete / restore / adapt responses, contributions list, `GET /api/v1/library/contribute` list) — FAR-1380 | `mask_pipeline_graph_node()` on every node inside a **composite** primitive's `content_json` (via the `LibraryPrimitiveResponse._mask_composite_graph_credentials` model validator — one serialization chokepoint shared by all ten surfaces) | Same node masking as the pipeline graph read; non-composite primitives pass through byte-identical |
| MCP `modulo://library/{type}/{slug}` resource — FAR-1380 | `mask_pipeline_graph_node()` on the composite primitive's `content_json` nodes before rendering the Content Summary | Same node masking as the pipeline graph read |

Graph READ masking must not corrupt data on WRITE: the graph endpoints are
full-replace, so a PUT round-tripping a masked GET would otherwise persist
the mask literals over the stored secrets. `merge_masked_graph_nodes()`
resolves mask echoes against the stored graph before a graph write commits —
an echoed value is restored from storage, an echo with no stored counterpart
is dropped (fail closed), and keys the caller removed stay removed. The same
echo-merge invariant holds on the MCP tool surface and on the pipeline graph
write. The composite-template write surfaces (create / PATCH / editor PUT /
save-as-composite) go further (FAR-1374): after the echo-merge, a sentinel the
merge could not map to a stored value is refused with 422
(`COMPOSITE_SUBGRAPH_MASKED_CREDENTIAL`) instead of being dropped, so a fresh
mask sentinel is neither persisted nor silently lost. **The library composite
write surfaces follow the same FAR-1374 rule (FAR-1380)**:   `POST /api/v1/libraries` create, `PATCH /api/v1/libraries/{id}` and
`POST /api/v1/library/contribute` each resolve the submitted
composite `content_json` nodes against the stored sub-graph via
`resolve_and_reject_mask_sentinels()` (no stored counterpart on create or
contribute) — a submitted mask sentinel is refused 422 with the same issue
code, never persisted.
**CLI hashing parity (FAR-1232).** The declarative `farna-control apply` CLI compares
its YAML declarations against the API's MASKED reads, so the CLI carries its own
redaction (`strip_secret_shaped_graph` in `farna/cli/apply/models.py`): pipeline
graph node env vars, context files, composite parameter values and parameter
overrides pass through the identical mask tiers (`is_sensitive_env_key` + the
canonical `farna.credential_redaction` value patterns, re-exported by
`farna.core.secret_patterns` + deep-dict masking).
Because re-redacting already-redacted content is idempotent, the declared and the
stored-masked sides hash equal whenever the declaration matches stored state (no
phantom re-send per plan run). The same redaction runs on BOTH plan sides, so a
graph drift breakdown compares like-for-like rather than showing mask-only
"modified" entries. A rotated secret is invisible to that hash (both sides show
the mask sentinel) — `--refresh-secrets` re-sends the declared graph (true values
write through) for pipelines whose resolved graph declares secret-shaped
entries, and triggers keep the existing config_json refresh behaviour.

**Audited non-graph surfaces (FAR-1232).** No pipeline-graph serialisation was
found on: the feedback, HITL, variant-group, and run daily-facts surfaces
(structured records carry no graph payloads); the pipeline list / detail REST
endpoints (node COUNT only, never node contents); the workflow engine internals
and demo seed fixtures (server-internal, never client-facing). The sentinel-mask
storage pattern means the org read never exposes a clear secret for these
surfaces to leak. **Composite library-primitive content was previously NOT
masked on any read surface — the FAR-1374 control statement scoped it out
pending a dedicated ticket; that gap is now closed on every enumerated read
surface by FAR-1380 (rows above), including the MCP resource detail.**

### 2. Log redaction

Every log record passes through `SensitiveFieldFilter`, which redacts
18 known sensitive key patterns before the record is written. This prevents
accidental credential leakage in log files, structured JSON logs, and
aggregation systems.

The log redaction list (`logging_config._SENSITIVE_KEYS`) is more
comprehensive than the response masking list because logs capture internal
state that the public API never exposes (e.g. `fernet_key`, `private_key`).

### 3. Encryption at rest

Credentials are never stored as plaintext in the database:

- **Connector credentials** — encrypted with Fernet symmetric encryption
  using `FERNET_KEY` before storage.
- **LangSmith API keys** — encrypted with Fernet before storage in
  `otel_config_json`.
- **SSO provider secrets** — stored as-is in the `sso_providers` table
  (the column itself is restricted via RLS).
- **Directory check credentials** — encrypted with Fernet using `FERNET_KEY` in
  `directory_connections.credential_ciphertext`, deliberately outside the
  `secrets` table that pipelines can reach. The read-only directory credential is
  write-only through the admin API and is never returned in any response, is
  left out of the organisation data export, and is re-encrypted by the Fernet
  key rotation.
- **Secrets backend** — pluggable: Fernet DB encryption, HashiCorp Vault,
  or AWS Secrets Manager.

### 4. The reveal endpoint

When an admin needs to see a masked value, the `POST /api/v1/admin/sensitive/reveal`
endpoint provides temporary unmasking:

1. The admin sends a request with `resource_type`, `resource_id`, and optional `field`.
2. The server validates the admin role, fetches the resource, and applies RLS.
3. The plaintext value is returned immediately in the response body.
4. A 30-second Redis-backed token is generated for authenticated follow-up use.

Supported resource types: `connector`, `sso_provider`, `observability`.

### 5. Agent output masking in MCP

The `get_run_output` MCP tool returns agent outputs with sensitive fields
masked. It also returns a `masked_fields` list so the calling agent knows
which fields were redacted. This allows agents to proceed with their workflow
while being aware of redacted data.

### 6. Library export bundle (stripped, never masked)

`POST /api/v1/library/export/{pipeline_id}?format=v1` builds the **v1
portability bundle** — a ZIP carrying the pipeline's graph nodes, agents,
schemas and model backends so a pipeline can be reconstructed on a *fresh*
Farna Control instance. Because it is cross-instance, it uses **strip** semantics:

| Surface | Mechanism | Coverage |
|---|---|---|
| `POST /api/v1/library/export/{pipeline_id}?format=v1` (`export_pipeline_bundle`) | `strip_graph_node_credentials()` on `pipeline.graph_nodes_json` | `env_vars` entries removed when the KEY is classified sensitive (`is_sensitive_env_key`) or the VALUE matches a secret pattern; `context_files` entries removed when the file CONTENT matches a secret pattern; `composite_parameter_values` / `parameter_overrides` entries removed recursively through nested dicts and lists (key tier + value tier at every depth) |

**Credentials are never exported; re-provision them on import.** Each removal
is recorded in the bundle's top-level `redacted_credentials` list as
`{node_id, field, path, reason}`. Importing that bundle emits a warning naming
every removed key/path — *"N credential(s) were not exported with this bundle;
re-provision them on this instance: …"* — and the import otherwise behaves as
before. Non-secret node content (app URLs, regions, retry counts, positions) is
exported unchanged.

This surface deliberately does **not** use the `••••••` mask. On a
same-instance read surface a mask placeholder means "unchanged — restore the
stored value" (`merge_masked_graph_nodes` resolves it on write); in a bundle
imported onto an instance that has no stored value, that meaning would silently
drop the credential with no warning. Removing the entry — and telling the
operator exactly what is missing — is the only safe semantics for a
cross-instance artefact.

If stripping itself fails, the whole credential-bearing field is dropped
(fail-closed, mirroring `mask_pipeline_graph_node`) and recorded as a
`stripping_failed` redaction, so a detector fault can never leak a raw
credential into an exported bundle.

`?format=v2` (ADR 015) carries no graph-node payload, so it needs no stripping.

### 7. Graph-storing entities × serialization paths (FAR-1232 matrix)

Three entities store graph node payloads (credentials can live inside
`env_vars`, `context_files`, `composite_parameter_values`, `parameter_overrides`):

| Entity column | Model | Tested |
|---|---|---|
| `pipelines.graph_nodes_json` | `db/models/pipeline.py:86` | Y |
| `pipeline_snapshots.graph_json` | `db/models/pipeline_snapshot.py:68` | Y |
| `composite_templates.sub_pipeline_graph_json` | `db/models/composite_template.py:15` | Y |

The snapshot's sibling columns (`connector_bindings_json`,
`pipeline_snapshot.py:69`; `schema_pins_json`, `:70`; `composite_bindings_json`,
`:73`) store **scalar metadata only** — ids, names, types — never node
credential payloads (built by `_build_connector_bindings`,
`db/crud/pipeline_snapshot.py:231`, and friends). They are out of masking scope.

**Fourth graph-storing entity (FAR-1380): `library_primitives.content_json`** —
only when `primitive_type = "composite"` (then `content_json` IS a sub-pipeline
graph: `{"nodes": [...], "edges": [...]}` with the same credential-bearing node
fields). Non-composite primitives (their `content_json` is agent prompts /
fixture maps etc.) are out of scope and pass through byte-identical.

| Path (composite primitive) | Coverage |
|---|---|
| `GET /api/v1/libraries` (list) | **Masked** — `_mask_composite_graph_credentials` validator (`api/routes/library.py`, LibraryPrimitiveResponse); the list endpoint validates ORM rows into `LibraryPrimitiveResponse` |
| `GET /api/v1/libraries/{id}` | **Masked** — same validator |
| `POST /api/v1/libraries` (create response) | **Masked** — same validator; the WRITE is gated: `resolve_and_reject_mask_sentinels(submitted_nodes, None)` refuses a fresh sentinel 422 before the primitive is created |
| `PATCH /api/v1/libraries/{id}` (rule + response) | **Masked + echo-merge + sentinel 422** — `resolve_and_reject_mask_sentinels(incoming_nodes, stored_nodes)` against the CURRENT sub-graph resolves a round-tripped echo and refuses an unmappable one |
| `DELETE` / `restore` / `adapt` / contribute + contributions list responses | **Masked** — same validator |
| `GET /api/v1/library/contribute` (fixture contributions list) | **Masked** — same validator |
| MCP `modulo://library/{type}/{slug}` resource | **Masked** — nodes masked before the Content Summary render (`api/mcp_server.py`) |
| MCP `search_library` tool / `modulo://library` resource / REST admin global-search `_search_library` (`api/routes/admin.py:514`) | **No node payload** — ids/names/ratings only; nothing to mask |
| `POST /library/{pid}/create-pipeline` / `create-lifecycle-map` / collections install | **Write (store)** — graph/lifecycle content is materialized server-side into real entities; the newly created entity's own read surfaces mask (see the pipeline rows above) |
| Adaptive org copy (`POST /libraries/{id}/adapt`, MCP `copy_library_primitive`) | **Write (store)** — `_build_copy_args` copies the primitive's `content_json` verbatim into the NEW row (service-level; `core/library_service/__init__.py`); that copy's reads are masked (rows above). A request-scoped echo cannot reach this path — the request carries only an id |

Every serialization path for the three graph entities, one cell per path:

| Path | pipelines.graph_nodes_json | pipeline_snapshots.graph_json | composite_templates.sub_pipeline_graph_json |
|---|---|---|---|
| REST graph GET `GET /pipelines/{id}/graph` | **Masked** — `_graph_response` calls `mask_pipeline_graph_node` per node (`api/routes/pipelines.py:1790`); test `test_pipeline_graph_masking.py:283` | N/A (not this entity) | N/A |
| REST graph PUT (full replace) | **Write + echo-merge** — `merge_masked_graph_nodes` resolves masked echoes against storage before persisting (`pipelines.py` PUT graph route); test `test_pipeline_graph_masking.py:300` | N/A | N/A |
| REST pipeline list / detail / patch / archive / clone / folder-move | **Stripped** — `PipelineResponse` has no graph field; `node_count` only via `_pipeline_response` (`pipelines.py:2213-2228`); clone copies the column server-side (`db/crud/pipeline.py:1141`, in `_read_clone_source_snapshot` at `:1057`) | N/A (not on this entity) | N/A |
| REST save-as-composite `POST /pipelines/{id}/save-as-composite` | **Write (store) + sentinel 422 (FAR-1374)** — copied nodes persist as-is (no write-side masking; parity with the pipeline graph write), and `resolve_and_reject_mask_sentinels` refuses a submitted mask sentinel with 422 before the template is created (`pipelines.py` save-as-composite route); test `routes/test_composite_authoring.py` `TestSaveAsCompositeCredentialStorage` | N/A | write side of the same flow |
| REST snapshot list `GET /pipelines/{id}/snapshots` | N/A | **Stripped** — list response omits `graph_json` (`_snapshot_to_response`, `pipelines.py:3523`) | N/A |
| REST snapshot detail + tag + rollback-recovered detail `GET/PATCH .../snapshots/{sid}` | N/A | **Masked** — `_snapshot_to_detail_response` uses `_masked_snapshot_graph` (`pipelines.py:3539`, used at `:3568`); test `test_pipeline_graph_masking.py:372` | N/A |
| REST snapshot diff `POST .../snapshots/diff` | N/A | **Masked** — diffed graphs via `_masked_snapshot_graph` and added/removed nodes via `mask_pipeline_graph_node` (`pipelines.py:3820`, `:3825`) | N/A |
| REST run fixture export `GET /runs/{run_id}/export-fixture` | N/A | **Masked** — `snapshot_graph_json = _masked_snapshot_graph(...)` (`runs.py:2106`, cited in the FAR-1181 comment at `:2101-2105`); test `test_pipeline_graph_masking.py:420` | N/A |
| Composite template list / get / create-response / patch / restore / editor GET+PUT | N/A | N/A | **Masked + echo-merge + sentinel 422** — `_mask_template_response` / `_mask_sub_pipeline_graph` (`api/routes/composite_templates.py:136`, `:41`); echo writes merge against storage (`merge_masked_graph_nodes` via `resolve_and_reject_mask_sentinels`), and a sentinel the merge cannot map to a stored value is refused 422 (FAR-1374); tests `test_composite_templates_api.py` (`test_get_template_masks_secret_env_and_context_files`, `test_list_templates_masks_graph_nodes`, `test_patch_resolves_mask_echoes_before_storing_graph`, `test_editor_put_resolves_mask_echo_and_masks_response`, `test_create_rejects_mask_sentinel_with_422`, `test_patch_rejects_fresh_mask_sentinel_with_422`, `test_editor_put_rejects_fresh_mask_sentinel_with_422`) |
| MCP `get_pipeline_graph` tool | **Masked** — `mask_pipeline_graph_node` per node (`api/mcp_server.py:2666`) | N/A | N/A |
| MCP graph-update tool | **Write + echo-merge + masked response** — `merge_masked_graph_nodes` (`mcp_server.py:2836`), updated nodes masked (`:2884`) | N/A | N/A |
| MCP standalone graph-update path | same as above (`mcp_server.py:2956-2969` internal list build before merge) | N/A | N/A |
| MCP `modulo://pipelines/{id}` resource | **Stripped** — status/count only (`mcp_server.py:8987`, `:8992`) | N/A | N/A |
| MCP `modulo://pipelines/{id}/snapshots/{sid}` resource | N/A | **Masked** — nodes masked at `mcp_server.py:9103` before rendering; test `test_pipeline_graph_masking.py:519`. `connector_bindings_json` rendered raw at `:9113` — safe: scalar ids/names only (see sibling-column note above) | N/A |
| Library export v1 `POST /library/export/{pipeline_id}?format=v1` | **Stripped** — `strip_graph_node_credentials` (`core/workflow_import_export/__init__.py:553` into `:484`); removals recorded in `redacted_credentials` (`:572`); test `test_pipeline_graph_masking.py:629` | N/A | N/A |
| Library export v2 `?format=v2` (ADR 015) | **Stripped (no node payload)** — `_build_v2_bundle` emits no `graph_nodes_json` (`core/workflow_import_export/__init__.py:795-817`, id collection at `:820-842`); test `test_pipeline_graph_masking.py:713` | N/A | N/A |
| Library import analyse / upload-zip `POST /library/import/(analyse|upload-zip)` | **Write-side input echo, N/A** — the analyse response echoes `bundle_json` the CALLER just submitted (`library.py:1035`); no stored graph data is read | N/A | N/A |
| Library import confirm `POST /library/import/confirm` | **Write (store)** — `materialize_import` persists `graph_nodes_json` (`core/workflow_import_export/__init__.py:1427-1449`); read paths mask afterwards. Starts stripped (v1 bundles carry no credentials) | N/A | N/A |
| Library create-from-template `POST /library/{pid}/create-pipeline` | **Write (store)** — graph nodes copied from library primitive content into a fresh pipeline (`library.py:1767`); read paths mask afterwards | N/A | N/A |
| Templates create-from-template `POST /templates/{id}/create-pipeline` | **Write (store)** — `pipeline.graph_nodes_json = resolved_nodes` (`api/routes/templates.py:270`); response carries ids/counts only (`:281`) | N/A | N/A |
| CLI `farna-control apply` plan / apply | **Hash-tier redaction + real write** — declarations hash through `strip_secret_shaped_graph`; writes carry the DECLARED values through `PATCH /pipelines` (the receiving API masks reads) (`cli/apply/pipeline_apply.py:255-256`, `:340-343`, `:367-368`); tests `test_apply_pipeline.py:426` (masked plan matches), `:897` (real write, `test_created_graph_secret_env_var_writes_declared_value`), `:484` (`--refresh-secrets`), `test_apply_models.py:782` (`strip_secret_shaped_graph`) | N/A | N/A |
| Collections install / library service (internal writers) | **Write (store)** — `core/library_service/install.py:419`, `:448` assemble bundle graphs from library pins; `_seed_data.py` nodes are in-repo seed content (`:378` etc.) | N/A | N/A |
| Run-time internals (entry-node checks, node labels, prompt-reveal agent lookup, rerun payload validation) | N/A | **Not applicable (internal reads, no serialization)** — `runs.py:1020` (`_find_entry_candidates`), `:1772` (`_build_node_labels` → label strings only), `:3147` (`_lookup_agent_for_node`), `:1306` (rerun validation); the prompt reveal response masks prompt TEXT separately (`_mask_message_list`, `runs.py:2944` def, `:3273` call) | **Not applicable** — composite expansion is server-internal (`core/composite_engine/expander.py`) |
| Feedback / HITL / check-coverage / admin coverage / analytics | N/A | **Not applicable (derived scalars only)** — feedback node-name map (`api/routes/feedback.py:378-388`, emits display names), HITL gate-label maps (`api/routes/hitl.py:1152-1159`, `:1562`), check coverage node ids (`api/routes/checks.py:1676-1690`), admin coverage-gap ids (`api/routes/admin.py:2806`, `:2825`), analytics node-count/timeout facts (`core/analytics/__init__.py:285-354`) | N/A |
| Housekeeping connectors-visited scan | N/A | **Not applicable (internal)** — `core/housekeeping.py:202-212` reads connector instance ids from `connector_bindings_json` | N/A |
| Demo seed / graph validator / cost finalize / capability scope / guardrail compensation | **Write+internal** — `db/seed_demo.py`, `core/graph_validator/`, `core/cost_controller/finalize.py` (`derive_node_type_map`), `core/capability_scope.py`, `core/guardrails/compensation.py` produce or consume graphs server-side; snapshot-graph hash cleaned by migration 0147 tooling (`core/analytics/maintenance.py:268-297`) | same | same |

**Uncovered surface flagged (follow-up recommended).**
`backend/scripts/copy-run-as-fixture.py:83,92` writes the run's raw
`input_payload`, `outputs_json` and the **raw** `snapshot.graph_json` into a
fixture file — no `_mask_output_value` / `_masked_snapshot_graph` masking,
unlike the API fixture-export route (`runs.py:2106-2129`, tested at
`test_pipeline_graph_masking.py:420`). Dev-operations only (writes files under
`tests/fixtures/runs/` by default), so the live product surfaces stay covered,
but the script should reuse the shipped maskers before its next use. Fixing it
needs more than a one-liner (mask three values + a falsifying test), so it is
logged as a follow-up rather than patched here.

### 8. Durable-write redaction and scrub-failure tombstones (OBS-02 / OBS-03)

Credentials are also scrubbed at the **durable-write boundary** — before a
payload is hashed, validated, encoded or persisted — using the shared
`farna.credential_redaction` scrubbers: `scrub_credentials(..., sentinel=...,
scrub_keys=True)` for structured JSONB payloads and `scrub_text_credentials`
(which applies `mask_secret_values_in_text`) for text columns. A scrub failure
on a capture-style surface writes a deterministic **tombstone** payload instead
of the raw value and marks the row capture-degraded, so a detector fault can
never persist or leak the unscrubbed value.

| Durable write surface | Mechanism | Tombstone / failure behaviour |
|---|---|---|
| `observation_captures.payload` (`db/crud/observation_capture.py::capture_record`) | `capture/redaction.py::scrub_capture_payload` (`scrub_credentials`, sentinel `[REDACTED]`, key scrub) before allowlist validation and before staging the row | On scrub failure persists `{"tombstone": true, "capture_degraded": true, "reason": "scrub_failed"}` and sets `capture_degraded = True` (column added by migration `0404_observation_capture_redaction`); the raw payload never reaches the row, a warning is logged (OBS-03) |
| `runs.input_payload` (`db/crud/run.py::create_run`, `coalesce_pending_run`, `pipeline_engine/recovery.py::guardrail_override`), `variant_batch_state.input_payload` (`db/crud/variant_group.py::upsert_batch_state`) and recovery markers (`pipeline_engine/recovery.py::_apply_recovery_markers`) | `_scrub_run_input_payload` → `scrub_capture_payload` BEFORE `_input_hash` derivation and persistence (the override recomputes `input_hash` from the scrubbed payload) | On scrub failure stores the same tombstone payload (never the raw value) and logs `run.input_payload_scrub_failed` |
| `run_node_outputs` JSONB columns (`outputs_json`, `node_telemetry_json`, `raw_output_markers`, `artifacts_json`, `schema_enforcement_json`) via `db/crud/run_node_outputs.py::_sanitise_jsonb_for_store` | Single shared entry point every JSONB writer passes through: `_sanitise_jsonb` (illegal code points, tuples→lists) then `scrub_credentials(..., sentinel="[REDACTED]", scrub_keys=True)` | Fail-closed: a scrub exception propagates and aborts the write; each rewrite is logged |
| `run_events.payload` (`pipeline_engine/event_store.py::RunEventStore.append_batch`) | `scrub_credentials` before insert, in addition to the publish-site error-detail scrub (§1) | n/a |
| `audit_events.payload_json` (`core/audit_logger/__init__.py::append_audit_event`) and `system_audit_events.payload_json` (`core/system_audit_logger.py::append_system_audit_event`) | `scrub_credentials(..., sentinel="[REDACTED]", scrub_keys=True)` before the append | n/a |
| `evidence.value` (`core/check_engine/evidence_layer.py::append_evidence`) | `scrub_credentials` at the single authorised write path | n/a |
| `check_results.{judge_result_json,detail}` and `check_suite_runs.error_detail` (`pipeline_engine/check_persist_order.py::_persist_check_outcome`, `core/check_engine/execute_suite_run.py::_case_result_row`, `_fail_run`) | Structured scrub of `judge_result_json`; `scrub_text_credentials` on `detail` / `error_detail` | n/a |
| `runs.run_classification` (`pipeline_engine/classify.py::persist_classification`) | `scrub_credentials` on the payload before the update | n/a |
| `runs.error_detail` write paths (`db/crud/run.py` guardrail/status/transition writers, `core/cron_helpers.py`, `core/cost_controller/finalize.py`, `core/pipeline_execution.py::fail_run_terminal`) | `scrub_text_credentials` before persistence | n/a |
| `runs.blocked_partial_summary` (`core/guardrails/compensation.py::compensate_blocked_run`) | `scrub_credentials` on the guardrail summary before the savepoint write | n/a |
| `feedback_records.{rejected_output,rejection_reason,correction_state}` (`core/feedback_manager/__init__.py`, `queries.py`, `single_node_correction.py`) | `scrub_credentials` for JSONB, `scrub_text_credentials` for text, before persistence | n/a |
| `hitl_claims.{context_json,gate_config_json,decision_payload}` (`core/hitl_manager/__init__.py::create_gate`, decision writer) and the checkpointed HITL briefing (`pipeline_engine/hitl_context.py`, `node_hitl.py`) | `scrub_credentials(..., sentinel="<redacted>", scrub_keys=True)` on structured gates/decisions/subject/parent/artifacts/condition value; `scrub_text_credentials` on reason strings | Idempotent on already-scrubbed briefings |
| `error_events.{message,stacktrace,context_json}` (`core/error_tracking/__init__.py`, `db/crud/error_tracking.py`) | `scrub_text_credentials` on `message` / `stacktrace`, structured `scrub_credentials` on `context_json` | n/a |
| Evidence-pack run record (`core/evidence_pack/run_record.py::build_run_record`) | `scrub_run_record_credentials` scrubs the record before it is canonicalised and signed | n/a |
| Redacted evidence pack (`api/routes/audit.py::evidence_pack_endpoint` with `redact=true`, `core/evidence_pack/redaction.py`, `core/evidence_pack/excluded_fields.py`) | Event payloads and the run record are redacted before signing over the redacted-derived artefacts; the signed manifest carries a signed `exclusion_manifest` enumerating the redacted fields and the run-record omission inventory (derived from the Run schema - every run column the run record does not export plus the raw-output/telemetry and run-IO projection fields), and offline verification cross-checks the manifest against the redacted artefacts and the recomputed chain without claiming completeness beyond the manifest (OBS-05) | The signed manifest states the completeness boundary; an unenumerated redacted field, a claimed-but-absent redacted field, an unenumerated excluded inventory field, a declared excluded field present at the top level of run-record.json, a never-exported data field outside the `run-record.json.binding_snapshot` subtree (exempt from the any-depth scan because its `binding_config` carries user-supplied model parameters), or a count/descriptor mismatch fails verification; the `binding_snapshot` subtree is not an excluded-inventory entry and is not checked by the declared-exclusion rules; a malformed manifest shape reads unchecked, never a crash |

### 9. Raw captured content and the v1-conditional break-glass contract (OBS-06)

Beta has no raw capture store: observation capture is metadata and configuration
only, and raw reasoning, memory, transcripts and private runtime state are
rejected by the closed allowlist before any durable write. Beta does not expose
or imply raw captured content.

If a raw store is introduced in v1 or later, its controls must ship in the same
major change. Raw reads must use a separate break-glass permission key in the
admin role (never a redacted operator-view key such as `evidence.read`), require
and record a reason and a time bound for every read, and emit one audit event
per read. The Beta architecture gate in
`backend/tests/architecture/test_observation_raw_store.py` detects declared
raw-store names, tables and raw-content columns, and fails closed unless the
related code carries a registered admin break-glass key and every gated read
handler calls that permission gate with required reason and time-bound
parameters whose values pass to an audit-emission call (never reusing a redacted
operator-view key, including a cross-area operator-view key, whether literal or
resolved from an imported constant). The detector uses these criteria:

- **Store declarations** (class, table, filename and SQL `CREATE TABLE` names)
  are raw-content stores when the name carries a `raw` or `unredacted` marker
  with a store/content marker, or when it combines an observation/capture/store
  marker (`capture`, `observation`, `trace`, `transcript`, `store` and their
  plurals) with a term from the shared forbidden-field
  (`FORBIDDEN_FIELD_CATEGORIES`) or sensitive-output evidence redaction
  (`REDACTION_CLASS_FIELDS["sensitive_output"]`) vocabulary, or with a content
  carrier such as `content`, `payload`, `transcript`, `text`, `messages`,
  `prompt`, `output`, `reasoning` or `memory`. This is why `TranscriptStore`,
  `ObservationContent` and `CapturePayload` are detected without a literal
  `raw` token.
- **Raw-content columns** are detected on every model, table and migration,
  regardless of the table name. The scanner reads ORM assignment targets and
  explicit `mapped_column`/`Column` database names, `add_column` calls
  (including a single-argument batch `add_column(Column(...))`), `create_table`
  and `Table` column declarations, and raw SQL `CREATE TABLE` column lists and
  `ALTER TABLE ... ADD COLUMN` statements inside string constants. A column
  matches when its normalised name contains a shared forbidden-field or
  sensitive-output term (for example `chain_of_thought`, `transcript`,
  `model_response`, `raw_output`), or when it carries a `raw` or `unredacted`
  marker plus a content noun. Ambiguous configuration/report terms (`prompt`,
  `output_text`) count only inside an observation/capture store. Non-content
  suffixes whose final token names a metadata or configuration attribute — a
  hash, marker, count, size, id, path, url, status, limit, budget, effort,
  enabled flag, version, mode, type or similar (`raw_output_markers`,
  `raw_payload_hash`, `system_prompt_hash`, `reasoning_effort`,
  `memory_limit_mb`, `messages_enabled`) — are not treated as raw content. A
  `raw` marker plus a store/content marker on an observation/capture store (for
  example `raw_payload` on `observation_captures`) is still detected.
- **Names outside the raw-content contract are not flagged**: for example
  `observation_captures.payload`, `agents.prompt_template`,
  `licence_gate_verdicts.output_text`, `run_node_outputs.raw_output_markers`
  and `checks.pre_version_raw`. Transport-payload columns such as
  `webhook_payloads.raw_payload` and `webhook_payloads.raw_body` (and
  `trigger_events.raw_payload_hash`) are not part of the observation raw-content
  vocabulary and remain governed by their own retention and redaction paths,
  not this gate.

Detection is vocabulary-bound: a declaration that carries none of the shared
forbidden-field/redaction terms, content carriers or an explicit
`raw`/`unredacted` marker is not detected, so a future raw store must still be
reviewed as a change and ship its runtime tests. The gate is a naming and
structure check, not proof of runtime enforcement; a future raw-store change
must also add unit and integration tests proving each read records reason and
time bound and emits an audit event. Its negative
controls separately pin optional reason and time-bound arguments, a missing
reason argument, a missing audit emission, an audit call missing reason or time
bound, static placeholders, a mixed gated handler set, an ungated key, a reused
operator-view key, forbidden-vocabulary store and column names, and a raw
column added to a non-observation model or migration through ORM, `add_column`,
`create_table`, `Table`, raw SQL `CREATE TABLE`/`ALTER TABLE` and a
`mapped_column` database name; positive controls pin legitimate names outside
the raw-content contract that must not be flagged.

---

## Best Practices for Agent Authors

### Do not include credentials in LLM prompts

When constructing agent prompts or system messages, avoid embedding API keys,
tokens, or secrets as literal values. Instead:

- Reference stored connectors by their ID (the pipeline engine resolves these).
- Use the secrets backend (`SecretsBackend`) to retrieve credentials at runtime.
- Pass input payloads that contain references, not raw secrets.

### Use structured output with safe key names

If your agent needs to output credential-like data for downstream processing,
use key names that are **not** caught by the sensitive key patterns (e.g.
`credential_ref` instead of `credential`, `auth_id` instead of `auth_token`).

### Handle masked fields gracefully in downstream agents

When reading another agent's output through `get_run_output`, check the
`masked_fields` list. If a field you need is masked, consider:
- Using the reveal endpoint if you have admin access.
- Restructuring the pipeline so credentials flow through internal state
  rather than agent outputs.
- Adding a connector or secrets backend lookup step.

### Avoid logging sensitive data

Never log raw credentials, tokens, or secrets using `logger.info()` or
`logger.debug()`. If you must log the presence of a credential, log its
key name and a boolean presence indicator:

```python
_log.info("Connector configured", extra={"has_api_key": bool(api_key)})
```

### Use the `SensitiveValue` Pydantic type for new response models

If you add a new API response model that includes a sensitive field, annotate
the field with the `SensitiveValue` type from `sensitive_mask.py`:

```python
from farna.api.middleware.sensitive_mask import SensitiveValue


class MyResponse(BaseModel):
    public_data: str
    secret_value: SensitiveValue | None = None
```

This auto-masks the field on serialisation with zero additional code.

---

## How to Configure Which Fields Are Considered Sensitive

Sensitive key patterns are defined in three places:

### API response masking and library export stripping

Canonical file: `backend/src/farna/credential_redaction.py`. It defines the
sensitive-key classifier (`_SENSITIVE_KEY_PATTERNS`, `is_sensitive_key`,
`is_sensitive_env_key`), the secret-value patterns (`SECRET_VALUE_PATTERNS`,
`mask_secret_values_in_text`) and the structured scrubbers
(`scrub_credentials`, `scrub_text_credentials`). It is a dependency-free leaf
(no other `farna` imports), so core redaction and export paths
(`workflow_import_export`, §6), the DB/capture durable-write boundaries (§8) and
the API layer can all share the exact same definitions without violating the
`core-does-not-import-api` contract.

`backend/src/farna/core/secret_patterns.py` is a **re-export shim** that keeps
the historical `farna.core.secret_patterns` import path working for core and API
callers (it also owns the corrupted-mask detector and the trigger-config key
vocabulary). `backend/src/farna/api/middleware/sensitive_mask.py` re-exports the
API-layer names from `farna.core.secret_patterns`.

```python
_SENSITIVE_KEY_PATTERNS = frozenset(
    {
        "token",
        "secret",
        "api_key",
        "password",
        "passwd",
        "key",
        "credential",
        "database_url",
        "encryption",
        "signing",
        "private",
    }
)
```

To add a new pattern, edit `_SENSITIVE_KEY_PATTERNS` (or the secret-value
patterns) in `backend/src/farna/credential_redaction.py` and verify tests pass;
do not define a second copy in `secret_patterns.py`. The function
`is_sensitive_key(key)` performs case-insensitive substring matching, so
adding `"pwd"` would catch `db_pwd`, `ldap_pwd`, etc. Env-var names matched
wholesale by `is_sensitive_env_key(key)` (on top of the substring patterns)
are `FARNA_CONTROL_USERS`, `DATABASE_URL` and `PYPI_TOKEN`.

### Log redaction

File: `backend/src/farna/core/logging_config.py`

```python
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "api_secret",
        "access_key",
        "secret_key",
        "token",
        "password",
        "passwd",
        "secret",
        "private_key",
        "credential",
        "fernet_key",
        "auth_token",
        "bearer_token",
        "refresh_token",
        "client_secret",
        "client_id",
        "session_key",
        "encryption_key",
    }
)
```

For log redaction, each key is matched **exactly** (case-insensitive) — not
as a substring. This prevents over-redaction of benign fields.

### Prompt text masking

File: `backend/src/farna/api/routes/runs.py`, function `_mask_prompt_text()`

Regex patterns are defined for each sensitive key prefix. When adding a new
pattern, add both the regex and the replacement.

---

## What Happens When Sensitive Data Leaks

### Detection

- **Log monitoring** — The structured JSON logger emits all log records
  with redacted sensitive fields. If a raw credential appears in logs, it
  indicates the `SensitiveFieldFilter` missed a pattern.
- **Span attribute inspection** — Observability test steps verify that no
  known credential keys appear in OpenTelemetry span attributes (see
  `tests/bdd/steps/test_observability.py`).
- **MCP masked_fields** — The `get_run_output` tool reports which fields
  were masked, allowing automated detection of fields that should have been
  masked but were not.

### Audit events

Sensitive data access via the reveal endpoint is gated by:
1. **Authentication** — the caller must have a valid session.
2. **Role check** — only `admin` role can reveal.
3. **RLS enforcement** — cross-organisation access returns 404.
4. **Resource-level authorisation** — each resource type has its own query.

Failed reveal attempts (wrong role, resource not found, unknown type) return
appropriate HTTP errors but do **not** log the requested value.

### Incident response

If sensitive data is discovered in an unmasked location:
1. Rotate the affected credentials immediately.
2. Identify the leak path (e.g. unredacted log, missing masking on a new
   endpoint, prompt template exposing secrets).
3. Add the missing key pattern to the appropriate `_SENSITIVE_KEY_PATTERNS`
   or `_SENSITIVE_KEYS` set.
4. Add a test that would have caught the leak.
5. Update the product contract/schema documentation to reflect the new key pattern.

---

## Implementation Review

### Existing coverage

| Protection layer | Status | Key files |
|---|---|---|
| API response masking | ✅ Complete | `sensitive_mask.py` |
| Agent output masking | ✅ Complete | `runs.py`, `mcp_server.py` |
| Prompt text masking | ✅ Complete | `runs.py` |
| Log redaction | ✅ Complete | `logging_config.py` |
| Encryption at rest | ✅ Complete | `secrets_backend/` |
| Reveal endpoint | ✅ Complete | `sensitive_mask.py` |
| Library export bundle (v1) credential stripping | ✅ Complete | `core/workflow_import_export.py` (`strip_graph_node_credentials`, import warning) |
| Durable-write redaction and scrub-failure tombstones (OBS-02 / OBS-03) | ✅ Complete | `credential_redaction.py`, `capture/redaction.py`, `db/crud/observation_capture.py`, `db/crud/run.py`, `db/crud/run_node_outputs.py` (§8) |
| Signed redacted-derived evidence pack with exclusion manifest and offline verification (OBS-05) | ✅ Complete | `core/evidence_pack/redaction.py`, `core/evidence_pack/verify.py`, `api/routes/audit.py`, `cli/evidence.py`, `scripts/verify_evidence_pack.py` (§8) |
| Raw captured content (OBS-06) | ✅ Beta absence guard; v1-conditional controls | No raw store exists in Beta; `tests/architecture/test_observation_raw_store.py` is a naming/structure precondition gate for a future raw store (separate admin break-glass key, gated read route, reason, time bound and audit handler); runtime proof ships with a future raw store (§9) |
| BDD test coverage | ✅ Complete | `dom_sensitive_data.feature` |
| Unit test coverage | ✅ Complete | `test_sensitive_mask.py`, `test_credential_redaction.py` |

### Known gaps and mitigations

| Gap | Status | Mitigation |
|---|---|---|
| `passwd` pattern not in `sensitive_mask.py` | ✅ Fixed | Added to `_SENSITIVE_KEY_PATTERNS` and prompt mask regex |
| `get_run_io_endpoint` output masking | ✅ Fixed | Applies `_mask_output_value` to outputs |
| `export_run_fixture` output masking | ✅ Fixed | Applies `_mask_output_value` to outputs and input payload |
