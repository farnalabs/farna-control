# Farna Agents operator runbook

<!-- FAR-3532 (rollout, operator docs and legacy cleanup). Audience: operators
     enabling, verifying, rolling back and running versioned Farna Agents on a
     self-hosted Farna Control install. Companion pages: docs/architecture.md
     (the "Per-node EnvironmentProfile binding", "Snapshot agent version
     pinning" and feature-flag settability prose), docs/operations/
     farna-files-format.md (the public `.farna` bundle/source schema),
     docs/farna-control-apply-github-actions.md (CLI apply/export/import),
     docs/security/bundled-runner-operator-guide.md (runner trust boundary). -->

This runbook is operator-facing: how Farna Agents work at run time, the exact
flags and migrations that turn them on, the rollout sequence with verification
and rollback, the runner/BYO preflight, remote source mode, and the legacy
prompt deprecation plan. Behaviour design lives in `docs/architecture.md`; this
page records the shipped, runnable surface and the operational steps.

## 1. What Farna Agents are

An agent is a governed, versioned artefact a run can prove it used. One
`agents` identity table carries a `kind` and an immutable `agent_versions`
history; existing agents were backfilled to a published version 1 (section 4).
There is no parallel agent registry and no runtime "latest" resolution — a run
pins an exact version UUID and verifies its digest.

- `inline_llm` agent: the existing prompt/model agent used by inline `agent`
  nodes. Backfilled rows default to this kind; inline behaviour is unchanged.
- `harness` agent: an agent executed by a coding harness inside a runner
  (`sandbox_agent` node). This is the new capability.
- Agent version: one immutable revision (`draft` → `published` → `archived`),
  the unit pinned into snapshots. A published version row is frozen at the
  database level; only `published → archived` is allowed (section 7; enforced
  by migration `0402_agent_version_purge_triggers` in section 8).

Every factual claim below was checked against the code on this branch. The
`kind`/slug/current-version identity columns live in
`backend/src/farna/db/models/agent.py`; the version rows and their child
reference tables live in `backend/src/farna/db/models/agent_version.py`.

### 1.1 Snippet library

Reusable markdown prose, versioned and stored in folders and tags. The tables
are `snippet_folders`, `snippets`, `snippet_versions`, `tags` and
`snippet_tags` (`backend/src/farna/db/models/snippet.py`; all org-global tenant
scope per `backend/src/farna/db/tenant_scope.py`). Snippet folders and snippets
carry `workspace_id` containment, and live snippet-folder name uniqueness is
per workspace. Snippet kinds are `role` (compiled
as a bootstrapper `rule` unit) and `guidance` (compiled as a bootstrapper
`guidance` unit with validated frontmatter). An agent version references an
exact `snippet_version_id`, never a moving snippet head; editing a snippet
creates a new snippet version and leaves existing agent versions and snapshots
untouched until a new agent version pins the new snippet version.

### 1.2 Composition resources

A harness version attaches typed references (child tables of
`backend/src/farna/db/models/agent_version.py`):

- Harness: exactly one harness target per harness version. The persisted
  vocabulary in `backend/src/farna/db/models/snapshot_agent_pin.py` is
  `HARNESS_TARGETS = ("claudecode", "opencode", "opencodev1")`, but the shipped
  runner wrapper supports only `opencodev1` (`SUPPORTED_TARGETS = ("opencodev1",)`
  in `backend/src/farna/core/bundled_runner/runner_wrapper.py`); a bundle naming
  any other target fails closed at the wrapper.
- Model: harness versions resolve `model_class` through the existing ADR 037
  model-class registry path at publish, core validation and snapshot mint; a
  missing/unknown class fails closed before dispatch (`agent_version_model_class_unresolved`).
  Inline versions keep `model_backend_id`.
- Role/guidance snippets: ordered `role` references plus `guidance` references
  (`agent_version_snippets`).
- Skills/files: text files (`agent_version_files`) with path-safety,
  case-insensitive uniqueness per version, size and count caps.
- MCP servers: references to approved rows in the existing `mcp_servers`
  registry (`agent_version_mcp_servers`), each pinning the observed
  `tools_hash` and an optional tool allowlist. Unapproved, `approved-stale`,
  blocked or hash-mismatched servers fail closed (`agent_mcp_unapproved`,
  `agent_mcp_tools_changed`). Credentials are never embedded in a version or
  bundle; emitted MCP config carries environment-variable references only.
- Secret references: references only (`secretref://KEY`, normalised from
  `{{ secrets.KEY }}`), stored in `agent_version_secret_refs`, keyed by target
  env var. Literal secret values are rejected at write; values resolve from the
  org vault only at provision, never at version creation, snapshot creation,
  export or listing. A missing declared reference fails closed
  (`agent_secret_ref_missing`).
- Permissions: a validated permission document (`permissions_json`).
  Inheritance may narrow or remove a category but never widen an inherited
  restriction.

### 1.3 Single-parent extends (resolved at publish, never live)

`extends` is `parent_version_id` on a child version, pointing at one exact
**published** parent version in the same org. The backend flattens the parent
chain plus child deltas into `resolved_json` at version creation/publish and
records the digest; a child operations by stable target keys (include, override,
append, remove), never list indexes. Depth is capped at 8
(`MAX_EXTENDS_DEPTH` in `backend/src/farna/core/agent_composition.py`); cycles
are rejected. Republishing a parent creates a new parent version and **never**
changes an existing child — updating a child to a newer base is an explicit
action that creates a new child version. Because parents must already be
published, inheritance is authoring-time only and there is no live inheritance
link; this is what keeps snapshots deterministic. The bootstrapper never walks
a parent chain in the Farna Agents path — it receives one flattened persona
with no `extends`.

### 1.4 Secrets: references only, `secret.use`

`secret.use` (`backend/src/farna/core/secret_use.py`) gates every persisted
org-vault secret-reference write across agent versions, node `env_vars`,
composite templates, environment-profile `secret_refs`, library/bundle install
and import, publish/rollback and CLI apply. Enforcement compares the effective
delta after mask resolution: an exact unchanged masked echo of a stored binding
is allowed with the normal update permission; any new binding, changed key or
target, copy/fork/import, or re-bind requires `secret.use`. Pre-existing
bindings are grandfathered by explicit stamps written in migration
`0395_secret_use_grandfather` (table `secret_ref_grandfathers`); any edit to a
grandfathered binding follows the delta rule. Viewer and runner roles never
hold `secret.use`.

## 2. Pipeline pinning and provenance

A node carries an exact `agent_version_id` (UUID). In
`backend/src/farna/api/routes/pipelines.py` the field is accepted only on
`sandbox_agent` and `agent` nodes, and the server-reserved
`_resolved_agent_version_id` stamp is rejected on client writes. There is no
runtime latest resolution.

At snapshot mint (see "Snapshot agent version pinning" in
`docs/architecture.md`) each bound node resolves its immutable
`agent_versions` row, validates it is published and its kind matches the node,
and records:

- a normalised row in `snapshot_agent_pins`
  (`backend/src/farna/db/models/snapshot_agent_pin.py`): snapshot FK
  `ON DELETE CASCADE`, `agent_version` FK `ON DELETE RESTRICT`, org-scoped with
  RLS, carrying node id, agent and version ids/version number,
  `resolved_digest`, `bundle_digest`, parent version id, harness, model class
  and resolved model, bootstrapper version requirement, required capabilities,
  snippet/file/MCP pin summaries and the node addendum override hash;
- the `pipeline_snapshots.agent_pins_json` summary (the API/evidence read view).

The table FK — not the JSON — is what enforces the replay RESTRICT contract.
Per-node runner profiles are pinned separately in
`pipeline_snapshots.environment_profile_pins_json` (migration
`0392_node_environment_profile_pins`; flag semantics in section 3.1).

**Two digests.** `resolved_digest` is SHA-256 over the canonical internal
resolved model (governance/masking view, includes reference-only secret
bindings); `bundle_digest` is SHA-256 over the exact runner-facing canonical
bundle bytes (no secrets). Both are written at publish to
`backend/src/farna/core/agent_bundle.py` and stored on the immutable version.
A verifier confirms the same agent content by `bundle_digest`.

**Replay is independent of live rows.** Pinned materialisation reads only the
frozen `agent_versions` row and stored bundle digest — never the live Agent row,
live snippets, or a regenerated bundle. `bundle_text` is never re-derived from
mutable dependencies. Old snapshots and unversioned nodes keep their previous
path (NULL `agent_pins_json`, no pin rows); nothing is retroactively rewritten.

**Run detail and evidence.** Run detail carries an `agent_provenance` block
(`build_run_agent_provenance` in `backend/src/farna/core/run_field_provenance.py`,
surfaced on the run detail response in `backend/src/farna/api/routes/runs.py`)
split by provenance class so a consumer can never collapse them:

- `pins` — derived snapshot facts (the exact pinned version and both digests);
- `observed` — runner facts Farna Control recorded (run status, typed error
  code, bootstrap outcome, observed exit codes);
- `reported` — the agent's own `output.json` claim (`status`, `summary`,
  `pr_url`), always tagged with its agent author and never styled as observed.

## 3. Rollout flags, soak order and rollback

Two behaviour flags drive the rollout. Both are Community flags and both are in
`DEFAULT_OFF_FLAGS` in `backend/src/farna/core/feature_flags.py` (default OFF
on every tier).

| Flag | Default | Tier | Org-settable | Settability surface |
|---|---|---|---|---|
| `farna_agents` | OFF | Community (`CORE_FEATURE_FLAGS`) | Yes (`org_admin_settable=True`) | `/api/v1/admin/org/feature-flags/{flag_name}` (`org.feature_flags.manage`) and the instance page |
| `node_environment_profile_binding` | OFF | Community | No | Instance system-admin only: `/api/v1/admin/feature-flags/{flag_name}` (`system.config.manage`) |

Verified against `backend/src/farna/core/feature_flags.py`: `farna_agents` is
declared with `org_admin_settable=True` and is listed in `CORE_FEATURE_FLAGS`;
`node_environment_profile_binding` carries no `org_admin_settable` and is in
neither `OPTIONAL_FEATURE_FLAGS` nor `CORE_FEATURE_FLAGS`, so `feature_category`
resolves it to `not_configurable` with reason `system_admin_only`. Both
resolvers (`resolve_farna_agents`, `resolve_node_environment_profile_binding`)
fail closed (return `False`) on any read error.

### 3.1 Flag semantics

- `node_environment_profile_binding` gates **acceptance** of per-node and
  composite `environment_profile_id` bindings. With the flag OFF, a non-null
  node/composite binding is rejected with `node_environment_profile_binding_disabled`
  at graph/template save, workflow/collection import and snapshot mint
  (`validate_node_environment_profile_bindings` in
  `backend/src/farna/core/environment_profile_pinning.py`). A NULL/unbound node
  keeps the legacy pipeline-default route regardless of the flag. Turning the
  flag off therefore **stops new bindings**; it does not retroactively change
  pins already written.
- `farna_agents` is the versioned-records transition flag. With it ON, the
  agent read model returns the frozen current published version content
  (`_build_agent_response` in `backend/src/farna/api/routes/agents.py`);
  new writes create versions. With it OFF, legacy inline agents and inline /
  sandbox nodes keep working through the legacy path. Backfill
  (`0401_farna_agent_backfill`, section 4) is independent of the flag — the
  version rows exist after upgrade whether or not the flag is on, so flipping
  it off never loses data.

### 3.2 Rollout sequence

1. Upgrade to this release. Migrations `0399`–`0404` (section 8) run: schema,
   backfill v1, pins, grants, grandfather stamps, capability backfill. No
   behaviour changes for orgs with both flags OFF.
2. Confirm `0404_bundled_runner_capabilities` ran: existing seeded Docker
   (`provider_type = 'runner_docker'`) and `Kubernetes Runner` profiles now
   advertise `harness:opencodev1` and `bootstrapper:farna-bootstrapper` (see
   the verification query in section 3.3).
3. Verify runner images. The first-party Bundled Runner image
   (`deploy/docker/runner-opencode.Dockerfile`) pins Node 22.22.0,
   `farna-bootstrapper` 0.5.1 and the wrapper; preflight it (section 5).
4. System administrator turns `node_environment_profile_binding` ON for the
   instance, then mints a test snapshot that pins a non-default per-node profile
   and confirms the pin + digest and dispatch honour it. Drain any runs with
   non-default pins before a later worker downgrade (section 3.3).
5. Turn `farna_agents` ON per org (org admin) or instance-wide; soak the
   versioned read/write path. Publish a `harness` agent version, pin it on a
   `sandbox_agent` node, run it end-to-end (verification queries in section 3.3).
6. Confirm run detail `agent_provenance` shows the pinned version, both digests,
   and separated derived/observed/reported blocks.
7. After soak, migrate dogfood pipelines off `npx --yes farna-bootstrapper`
   onto the pinned runner image + remote/local source path.

### 3.3 Verification, rollback, and what stays immutable after disabling

Verification queries (read-only, run as `farna_migrate`/owner):

```sql
-- backfilled published v1 inline versions
SELECT count(*) FROM agent_versions WHERE status = 'published' AND version_no = 1;

-- seeded profiles advertise the harness/bootstrapper capabilities
SELECT name, provider_type, capabilities_json
FROM environment_profiles
WHERE deleted_at IS NULL
  AND (provider_type = 'runner_docker' OR (provider_type = 'kubernetes' AND name = 'Kubernetes Runner'));

-- per-run pins exist for a snapshot under test
SELECT node_id, agent_version_id, bundle_digest
FROM snapshot_agent_pins WHERE snapshot_id = :snapshot_id;
```

Verification through the product: `GET /api/v1/agents/{id}/versions` lists
backfilled/published versions; `GET /api/v1/agents/{id}/versions/{vid}/preview`
returns the resolved bundle digest; run detail returns `agent_provenance`;
`GET /api/v1/agent-versions/{vid}/bundle` returns 403 unless a live `abg_`
grant is presented (section 6).

Rollback:

- Turn `node_environment_profile_binding` OFF to stop accepting **new**
  per-node/composite bindings. Existing pins on live runs remain authoritative
  for those runs; drain in-flight runs with non-default pinned runners before
  downgrading a worker that cannot read those pins.
- Turn `farna_agents` OFF to revert the agent read/write model to the legacy
  path. The `agent_versions` rows, backfilled v1, snapshot pins and bundle
  digests stay in place and replayable; legacy columns remain live as the
  previous release's source of truth.
- A downgraded release keeps replay intact: `0401_farna_agent_backfill`'s
  downgrade is a no-op (additive rows, immutable published versions, legacy
  columns authoritative) and `0404_bundled_runner_capabilities`'s downgrade is a
  deliberate no-op (removing a capability token could strand a live profile).
- **No destructive drop in this release.** `prompt_version_history` and the
  other legacy Agent columns are not dropped, and no legacy prompt endpoint is
  removed (section 7). Removal is a later release after soak.

## 4. Backfill and dual-write (migration `0401_farna_agent_backfill`)

Every existing `agents` row becomes a published `agent_versions` row at
`version_no = 1`, `kind = 'inline_llm'`, `source = 'migration'`, copying every
frozen field an inline snapshot overlays (prompt template, model backend,
commands, token budget, parameter schema, input/output schema pins, schema
profile, required capabilities) into the immutable version. The agent id is
preserved so existing `agent_id` node references stay valid;
`agents.current_version_id` points at the new v1 row; missing slugs are assigned
collision-safely per org before the update (an existing slug is never
rewritten). The backfill treats `prompt_version_history` as legacy read-only
input — it is neither copied into versions nor used to fabricate earlier
versions. It is not frozen, though: the retained legacy prompt routes remain
active this release and still append to and rewrite it (section 7). The
backfill is idempotent (rows with `current_version_id` set are skipped, an
existing published v1 is only linked, slugs written only where NULL) and runs
as parameterised DML on the migration's own transaction, never importing a live
application resolver (a test pins the frozen copy's output to the application
resolver). Library-installed agents backfill the same way on install.

## 5. Runner / BYO preflight

First-party images ship the runtime the wrapper needs. The Bundled Runner image
(`deploy/docker/runner-opencode.Dockerfile`) pins Node `22.22.0`,
`farna-bootstrapper` `0.5.1` (built from a pinned source-commit tarball with a
SHA-256 integrity check, no runtime `npm install`), `opencode-ai` `1.18.29`, and
installs the wrapper to `/usr/local/bin/farna-runner-wrapper`. The E2B
`modulo-opencode` template (`Repos/devtools/e2b-templates/opencode`) pins Node
`22.22.0`. A BYO image is the operator's responsibility; preflight must confirm
the wrapper, bootstrapper, Node and Python exist or dispatch fails closed.

**Environment-profile capabilities.** A harness version dispatches only onto a
node's effective `EnvironmentProfile` whose `capabilities_json` advertises
`harness:<target>` plus the version's required capabilities; the first-party
seeds advertise `harness:opencodev1` and `bootstrapper:farna-bootstrapper`
(constants in `backend/src/farna/db/bundled_runner_template.py`, backfilled by
migration `0404_bundled_runner_capabilities`). A missing harness token, an
unsatisfiable capability, or an image lacking the runtime fails closed and names
the node and effective profile — no fallback to another harness or image.

**Wrapper preflight.** Before the pinned-node dispatch runs, the runner executes
the preflight probe (`RUNNER_RUNTIME_PREFLIGHT_SCRIPT` in
`backend/src/farna/core/bundled_runner/runner_wrapper.py`):

```sh
test -x /usr/local/bin/farna-runner-wrapper \
  && command -v farna-bootstrapper >/dev/null 2>&1 \
  && command -v node >/dev/null 2>&1 \
  && command -v python3 >/dev/null 2>&1 \
  && FARNA_BOOTSTRAP_ERROR_PATH=/tmp/farna-runner-preflight-error.json \
     python3 /usr/local/bin/farna-runner-wrapper --preflight >/dev/null 2>&1
```

`--preflight` reports JSON fields `wrapper_present`, `bootstrapper_present`,
`bootstrapper_path`, `bootstrapper_version`, `min_bootstrapper_version`,
`bootstrapper_compatible`, `supported_targets` and `control_url_configured`.
The minimum bootstrapper version the wrapper accepts is `0.5.1`
(`MIN_BOOTSTRAPPER_VERSION`); an older or absent bootstrapper exits non-zero with
`bootstrap.runtime_missing` or `bootstrap.version_incompatible`.

**Control URL configuration.** The runner-reachable control URL for bundle fetch
is resolved in order (`resolve_agent_bundle_control_url` in
`backend/src/farna/core/agent_bundle_grants.py`):

1. `FARNA_CONTROL_AGENT_BUNDLE_CONTROL_URL` (explicit),
2. `FARNA_CONTROL_EGRESS_BROKER_URL`,
3. `FARNA_CONTROL_PUBLIC_URL` (default `http://localhost:8000`).

The URL must be `http`/`https` with a host and must not carry userinfo (else
`agent_bundle_control_url_invalid`). Provider reachability of a loopback/
`localhost` host: a Docker-family provider (`runner_docker`, `docker`,
`local_docker`) is rewritten to `host.docker.internal` (port preserved); a `local`
provider keeps the loopback URL; E2B, Kubernetes and other container providers
fail with `agent_bundle_control_url_unreachable` — set
`FARNA_CONTROL_AGENT_BUNDLE_CONTROL_URL` to a container-reachable (non-loopback)
URL for those.

## 6. Remote source mode and the `.farna` runtime

The runner-side contract is implemented in
`backend/src/farna/core/agent_bundle_grants.py` (grant + isolated fetch) and
`backend/src/farna/core/bundled_runner/runner_wrapper.py` (wrapper).

**Dedicated per-attempt grant.** Each pinned-node dispatch attempt mints a
short-TTL `abg_`-prefixed bundle-fetch grant through `CredentialIssuer`
(`mint_agent_bundle_grant`). It is bound to `(organisation_id, run_id,
snapshot_id, node_id, attempt_id, agent_version_id, bundle_digest, audience)`;
the token is stored only as a lookup prefix plus SHA-256 hash. TTL is bounded by
node timeout + 60s margin, remaining run budget, and 86400s
(`compute_agent_bundle_grant_ttl_seconds`); it is never refreshable. One grant is
minted per attempt (HITL resume/retry mints a new one, revoking the live one as
`superseded`); grants are revoked on node completion (`node_completed`), run
teardown (`run_teardown`) and by a compensating sweep of terminal/expired grants
(`revoke_agent_bundle_grant_sweep`). Mint is fail-closed — a pinned node never
dispatches without its dedicated credential.

**Pinned bundle endpoint.** `GET /api/v1/agent-versions/{version_id}/bundle`
(`backend/src/farna/api/routes/agent_bundles.py`) accepts **only** a live `abg_`
grant as `Authorization: Bearer`. Generic `mk_` org keys, runner-role keys,
run-scoped runner keys and user JWTs are refused with 403 (`mk_` refusals are
audited). The endpoint validates every claim against the live snapshot pin and
active attempt, then returns the exact stored `bundle_text` bytes with
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff` and
`X-Farna-Bundle-Digest`. It never resolves `latest`, never regenerates a bundle,
and serves nothing for a draft/archived/unpinned version. The standalone
operator path is the separate export endpoint (section 7 / format doc), not this
one.

**Isolated fetch; token never reaches the harness.** The token-bearing channel
is handed only to an isolated fetch subprocess (`fetch_env` in
`prepare_agent_bundle_bootstrap`): `FARNA_CONTROL_URL`,
`FARNA_CONTROL_AGENT_BUNDLE_TOKEN`, `FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID`,
`FARNA_CONTROL_AGENT_BUNDLE_DIGEST`, `FARNA_CONTROL_AGENT_BUNDLE_PATH`,
`FARNA_BOOTSTRAP_ERROR_PATH`. The subprocess (BOOTSTRAP_FETCH_SCRIPT) GETs the
bundle with the bearer token (30s timeout, redirects refused, 2 MiB cap), hashes
the raw response, requires it to equal the pinned digest **before** writing, and
stages it at `/home/user/.farna/agent-bundle.json`; on failure it writes
`/home/user/.farna/bootstrap-error.json` and exits 78. These names are in
`RESERVED_ENV_VARS` (`backend/src/farna/db/runner_binding_constraints.py`) so a
node `env_vars` or profile cannot override them. The harness runs under a
sanitised environment that excludes the `FETCH_ONLY_ENV` set, so the token/URL
never reach harness env, argv, files, logs or generated config.

**Wrapper verifies digest before parse/write and runs the pinned bootstrapper.**
The wrapper reads a manifest (schema_version 1; fields `agent_version_id`,
`expected_bundle_digest`, `harness`, `persona`, `model`, `prompt_path`,
`source`), re-hashes the staged bundle bytes and aborts on any mismatch before
parsing, validates the strict bundle schema and `.farna` paths, materialises the
`.farna` source into a run-scoped profile directory, runs the pinned
`farna-bootstrapper generate --source local --persona <id>` over it, records
provenance (`bootstrap-provenance.json`, with the generated lock digest), and
then starts the harness pointing at the generated config. There is **no fallback**
to a repository `.farna`, a stale cache or a default harness; a generated path
that collides with a tracked file fails with `bootstrap.path_collision`; a
bootstrap failure writes a typed error envelope and never manufactures
`output.json`. The normal prompt contract stays `/home/user/prompt.md` →
`/home/user/output.json` plus the observed exit code.

> Air-gap / local source: an offline self-hoster uses
> `farna-control agents export` (the `.farna` tree, format doc) plus a local
> `.farna` source and the pinned bootstrapper in the image. The bundle contract
> is identical; only transport differs. There is no silent switch between remote
> and local source.

### 6.1 Typed bootstrap/bundle error codes

All fail closed before the harness starts. For the codes in the table below,
the registry entries and class/severity/retryability are in
`backend/src/farna/core/pipeline_engine/error_codes.py`.

| Code | Class | Severity | Retryable | Meaning |
|---|---|---|---|---|
| `agent_bundle.unreachable` | sandbox | warning | yes | Fetch unreachable or timed out; no cache/repo fallback |
| `agent_bundle.auth_failed` | security | warning | no | Grant refused, expired, revoked, or wrong run/node/version/digest |
| `agent_bundle.invalid` | config | warning | no | Bundle schema/path/identity invalid; no write |
| `agent_bundle.too_large` | config | warning | no | Bundle over 2 MiB or file-count cap |
| `agent_bundle.digest_mismatch` | security | critical | no | Raw bundle bytes ≠ pinned `bundle_digest` |
| `bootstrap.digest_mismatch` | security | critical | no | Wrapper re-hash ≠ manifest expected digest; no parse/compile |
| `bootstrap.runtime_missing` | config | warning | no | Image lacks wrapper, bootstrapper, Node or Python |
| `bootstrap.version_incompatible` | config | warning | no | Bootstrapper older than 0.5.1 or unparseable version |
| `bootstrap.compile_failed` | config | warning | no | Bootstrapper generate/check failed |
| `bootstrap.path_collision` | config | warning | no | Generated profile collided with a tracked path |
| `bootstrap.manifest_invalid` | config | warning | no | Wrapper manifest malformed |
| `bootstrap.control_url_missing` / `bootstrap.control_url_invalid` | config | warning | no | Control URL absent or invalid inside the runner |
| `environment_profile_pin_mismatch` | config | warning | no | Pinned profile runtime digest changed or profile deleted after mint |

Two environment-profile binding faults are not `ERROR_CODE_REGISTRY` entries:
`node_environment_profile_invalid` and `pipeline_environment_profile_invalid`
are write/mint API validation codes defined in
`backend/src/farna/core/environment_profile_pinning.py` (raised as
`EnvironmentProfileBindingError` when a declared per-node/composite/pipeline
profile is missing, foreign, invisible or incompatible). They carry no
registry class, alert severity or retryability.

## 7. Legacy prompt deprecation plan

**Legacy surface (kept this release).** The mutable `agents.prompt_version_history`
JSONB column and the prompt endpoints under `/api/v1/agents/{agent_id}/prompts...`
(`backend/src/farna/api/routes/agents.py`) remain:
`GET /{agent_id}/prompts`, `GET /{agent_id}/prompts/{version}`,
`POST /{agent_id}/prompts/{version}/optimize`,
`POST /{agent_id}/prompts/{version}/apply`,
`PUT /{agent_id}/prompts/rollback/{version}`,
`POST /{agent_id}/prompts/diff`. They are compatibility routes and remain
active this release (not gated by `farna_agents`); `prompt_version_history` is
not migrated into runnable versions (section 4) and is still appended to and
rewritten by these legacy prompt routes.

**New surface.** Versioned agents use `/api/v1/agents/{agent_id}/versions`
(list/create), `/versions/{version_id}` (get/patch draft),
`/versions/{version_id}/publish`, `/versions/{version_id}/archive`,
`/versions/{version_id}/preview`, and export
`/api/v1/agents/{agent_id}/export?version=&format=farna`
(`backend/src/farna/api/routes/agent_versions.py`). Snippets use
`/api/v1/snippets` and `/api/v1/snippet-folders`
(`backend/src/farna/api/routes/snippets.py`, `snippet_folders.py`). Permissions:
`agent.list` (viewer), `agent.create`/`update`/`delete`/`publish`/`export`
(operator), `snippet.list` (viewer), `snippet.manage` (operator),
`secret.use` (operator) — `backend/src/farna/auth/permissions.py`.

**Migration to agent versions.** An operator (with `farna_agents` ON) creates an
`agent_versions` draft from the agent, moves prompt prose into `role`/`guidance`
snippets (or the inline `prompt_template` field on an inline version), pins the
exact version on the node via `agent_version_id`, publishes, and snapshots.
Existing node inline `agent_prompt`/`agent_commands` continue through the
compatibility path unchanged; nothing is auto-retargeted — the move is explicit
per agent.

**Phases.**

1. Compatibility window (this release): legacy columns and prompt endpoints
   stay live and dual-write is not required for reads — the versioned read path
   is authoritative only for agents that have a current published version and
   the flag on. Audit events `agent_version_created`, `agent_version_published`,
   `agent_version_archived`, `snippet_*`, `agent_parent_pinned`,
   `agent_exported`, `agent_bundle_grant_minted`, `agent_bundle_fetched`,
   `agent_bundle_grant_denied` (ids/digests only, never secret values or full
   prompt bodies).
2. Communication/deprecation: announce the versions API as the forward path,
   add redirects/links from the legacy agent editor to `/agents/{id}/versions`,
   and surface usage of legacy prompt endpoints during soak.
3. Removal (a later release, only after soak): delete the legacy prompt
   endpoints and drop `prompt_version_history` and any other retired Agent
   columns. **No column is dropped in this release.** Immutability is enforced
   by migration `0402_agent_version_purge_triggers` (DB triggers that reject
   published-version UPDATE/DELETE except inside an explicit
   `app.agent_versions_purge` transaction used by hard-delete/uninstall).

## 8. Migration reference (Farna Agents chain, by Alembic revision id)

Additive revisions in apply order on this branch:

| Revision | Purpose |
|---|---|
| `0392_node_environment_profile_pins` | Add `pipeline_snapshots.environment_profile_pins_json` (per-node runner pins) |
| `0399_farna_agent_schema` | Snippet/folder/version/tag, `agent_versions` and child reference tables, Agent identity columns, RLS, immutability triggers |
| `0400_workspace_rules` | Instance rules support |
| `0401_farna_agent_backfill` | Backfill every Agent to a published inline v1, collision-safe slugs, set `current_version_id` |
| `0402_agent_version_purge_triggers` | Purge-aware immutability triggers (hard-delete/uninstall path) |
| `0393_snapshot_agent_pins` | `snapshot_agent_pins` table (`agent_version` FK RESTRICT, snapshot FK CASCADE) |
| `0394_agent_bundle_grants` | `agent_bundle_grants` dedicated per-attempt grant table |
| `0403_agent_version_remove_modes` | `remove`/`repin` modes on version child references |
| `0395_secret_use_grandfather` | `secret_ref_grandfathers` grandfather stamps |
| `0404_bundled_runner_capabilities` | Backfill `harness:opencodev1` and `bootstrapper:farna-bootstrapper` into live seeded runner profiles |

File names and Alembic revision ids do not always match (a file named
`0395_node_environment_profile_pins.py` carries revision
`0392_node_environment_profile_pins`); trust the revision id and
`down_revision` chain, which are the authoritative ordering.
