# The `.farna` format and the runner bundle contract

<!-- FAR-3532. Audience: operators and authors who need to read, write or debug
     a `.farna` tree, a runner bundle, or an export/import round-trip. Companion:
     docs/operations/farna-agents.md (runbook), docs/farna-control-apply-github-actions.md
     (CLI apply/export/import rules). The compiler that consumes this format is
     the separate MIT package `farna-bootstrapper` (Repos/farna-bootstrapper);
     this page documents the public format, not the compiler implementation. -->

Farna Agents has two related public artefacts that use the same canonical JSON
rules: the **runner bundle** (what Farna Control stores per published agent
version and what a runner fetches) and the **`.farna` source tree** (what
`farna-bootstrapper` compiles into harness config, and what `farna-control agents
export` writes). The moat is recorded provenance and governance, not a secret
schema — this format is public.

## 1. Canonical JSON rules (shared by both)

- Compact or 2-space JSON with **sorted object keys**, UTF-8 **without BOM**, LF
  newlines, no duplicate keys, no `__proto__`, no JSON `NaN`/Infinity, no
  timestamps/hosts in the hashed content.
- Object keys are sorted by UTF-16 code unit order so Python (Farna Control)
  and TypeScript (bootstrapper) agree on byte-for-byte output.
- The **bundle digest** is SHA-256 over the exact canonical bundle bytes. The
  backend emits those bytes, pins their digest, the endpoint serves those exact
  bytes, and the bootstrapper/wrapper hashes them before any parse or write.
  There is no second "tree hash" definition.

In Farna Control the canonicaliser and validators live in
`backend/src/farna/core/agent_bundle.py`.

## 2. The runner bundle (canonical bundle object)

A published `harness` agent version stores a `bundle_text` field: the exact
canonical bundle bytes. Schema version 1 is an object with **exactly** these
top-level keys:

| Key | Type | Meaning |
|---|---|---|
| `schemaVersion` | integer `1` | Bundle contract version. An unknown version is refused. |
| `agentId` | safe identifier | The agent identity id. |
| `agentVersionId` | safe identifier | The exact immutable version id. |
| `harness` | string | Harness target. The runner wrapper accepts only `opencodev1`. |
| `personaId` | lower-case kebab id (≤64) | The generated persona id. |
| `modelId` | string (1..256) | The resolved concrete model id (from the model class). |
| `files` | sorted array | The flattened `.farna` source files (below). |

Each `files` entry is `{"path", "content"}`: `path` is a normalised relative
POSIX path inside the supported `.farna` layout, sorted by path with no
duplicates and no case collisions; `content` is UTF-8 text. Restrictions the
validators enforce on a bundle (`backend/src/farna/core/agent_bundle.py`, mirrored
at the wrapper `backend/src/farna/core/bundled_runner/runner_wrapper.py`):

- total size ≤ 2 MiB, ≤ 512 files, ≤ 512 KiB per file, path length ≤ 512;
- no absolute path, no drive letter, no backslash, no `.`/`..`/leading-dot
  segment, no control characters, no NUL, no BOM;
- **no secret references, vault key names, secret values or credentials** —
  a `secretref://`, `{{ secrets. }}`, or a secret-shaped key/literal is refused.
  MCP configuration carries environment-variable references only (`{"fromEnv": ...}`).
- The supported path prefixes are `config.jsonc`, `personas/<id>.yaml`, and
  `resources/{rules,guidance,skills,mcp,permissions,commands,hooks}/...`.

**Fetch contract.** `GET /api/v1/agent-versions/{version_id}/bundle` returns
these exact bytes for a live per-attempt `abg_` grant (runbook section 6). The
runner verifies `bundle_digest` over the raw bytes **before parsing or writing**;
a mismatch fails with `agent_bundle.digest_mismatch` / `bootstrap.digest_mismatch`
and never starts the harness.

## 3. The `.farna` source tree

`farna-bootstrapper` reads a `.farna/` directory (in a git checkout for local
source, or the materialised bundle for a run). Layout:

```
.farna/
  config.jsonc          # schemaVersion, targets, models, optional guidance config
  personas/<id>.yaml    # one persona per agent (no extends in a Control bundle)
  resources/
    rules/<id>.md       # role snippets -> harness rule/instructions units
    guidance/<id>.md    # guidance snippets (frontmatter + body)
    skills/<id>/...     # skill file sets; each must include SKILL.md
    mcp/<id>.jsonc      # MCP server config (env/header refs only)
    permissions/<id>.jsonc  # tool permission document
    commands/<id>       # command resources (where the target supports them)
    hooks/<id>          # hook resources (where the target supports them)
  lock.json             # bootstrapper lockfile (digests, provenance)
```

### 3.1 `config.jsonc` (schema version 1)

- `schemaVersion`: literal `1`.
- `targets`: a map of target id → `{ "active": <personaId>? }`. At least one
  target, at most eight; each id must be a target the build supports
  (`claudecode`, `opencode`, `opencodev1`). `active` selects profile mode
  (exactly that persona owns the workspace). An unimplemented `exclude` field is
  rejected, not ignored.
- `models`: optional map `modelClass → { target → concrete model id }`. Model
  class names are lower-case kebab ids; every target in a mapping must be a
  configured target.
- `guidance`: optional `{ userOwned: [{ path, sha256 }] }` to declare a
  user-owned `AGENTS.md` the compiler did not write, so the guidance inventory
  does not report it as drift.

Farna Control writes a minimal `config.jsonc` per bundle:
`{"schemaVersion": 1, "targets": {<harness>: {"active": <personaId>}}, "models":
{<modelClass>: {<harness>: <modelId>}}}`.

### 3.2 `personas/<id>.yaml`

A persona is a strict object:

- `kind`: literal `persona`; `id`: lower-case kebab id.
- `displayName` (1..80), `purpose` (1..120).
- `resources`: list of `kind/id` references (e.g. `rule/role-base`,
  `guidance/backend`, `skill/review`, `mcp/docs`, `permission/<id>`,
  `model/<id>`), ≤200 entries, no duplicates.
- `model`: optional model-class id.
- `mode`: optional OpenCode agent mode (`primary` | `subagent` | `all`); absent
  means the emitted default. Not carried for targets that have no such concept.
- `extends`: optional single parent persona id (authoring-only). A Farna Control
  **bundle never carries `extends`** — the backend flattens the parent chain at
  publish so the runner receives one resolved persona (runbook section 1.3). A
  hand-authored `.farna` tree may use `extends`; when importing such a tree,
  the parent persona must be in the same import or import fails rather than
  silently flattening.

### 3.3 Guidance frontmatter

A guidance file has YAML frontmatter then the markdown body:

- `kind: guidance`, `id`, `displayName`.
- `load`: `always` (default; every session reads it) or `scoped` (must name at
  least one repo-relative `scope` glob; an `always` unit must not).
- `emit`: `router` (default: a root `AGENTS.md` router entry plus, for a scoped
  unit, `.farna-guidance/<id>.md`) or `native` (write the body to `<directory>/AGENTS.md`).
  A `native` unit is necessarily `load: scoped` and names exactly one
  `directory`.
- `safety: true`: always-on, cannot be scoped away.

The root `AGENTS.md` always-on surface has a 20 KiB ceiling
(`GUIDANCE_ALWAYS_MAX_BYTES` in `backend/src/farna/core/agent_composition.py`);
exceeding it fails `agent_guidance_size_exceeded` at publish.

### 3.4 `lock.json`

The bootstrapper's derived lockfile (current schema version 3, still reads
version 1/2). It records source kind and, for a `farna-control` remote source,
the agent id/version id and `bundle_digest`, plus the renderer/bootstrapper pins,
and warns when a remote source used the network. It never records fetch time,
URL credentials, the token, or the host. Same bundle bytes produce an identical
lockfile.

## 4. Bootstrapper CLI: local vs `farna-control` remote source

`farna-bootstrapper` commands: `init`, `doctor`, `generate`, `check`, `report`.
`generate`, `check` and `doctor` accept two source modes:

- `--source local` (default): reads the `.farna/` directory in the repo/checkout;
  makes **no** network request.
- `--source farna-control`: fetches one pinned bundle from a Farna Control
  instance before the offline compiler runs. It requires an exact version id and
  expected digest — there is no `latest`:

```sh
farna-bootstrapper generate \
  --source farna-control \
  --agent-version-id <uuid> \
  --expect-digest <sha256> \
  --persona <personaId>
```

Remote-source rules (the bootstrapper's `--control-url` /
`FARNA_CONTROL_URL` base, token from env only):

- The base URL comes from `--control-url` or `FARNA_CONTROL_URL`; the bearer
  token comes **only** from the `FARNA_CONTROL_AGENT_BUNDLE_TOKEN` environment
  variable — never argv, files, logs or generated output. The bootstrapper never
  records a token or Authorization header.
- **HTTPS is required by default.** Plain HTTP needs an explicit
  `--allow-insecure-http` opt-in (loopback or a private endpoint). The control
  URL is pinned to the operator origin: no credential-bearing URLs, no
  cross-origin redirects (redirects are refused). Private-CA/TLS trust uses
  `NODE_EXTRA_CA_CERTS`.
- The bundle response is bounded (≤ 2 MiB, timeouts enforced, file-count and
  per-file-size caps, UTF-8 text only, normalised relative paths inside the
  source root, no `..`/absolute/symlink, no executable bits, strict sorted-keys
  canonical JSON). The bootstrapper hashes the **raw bytes** and requires the
  digest to equal `--expect-digest` before parsing or writing; a mismatch fails
  with a typed source-digest error. Same bytes compile to identical output and
  lockfile; no cache in this release. `check` in remote mode fetches the same
  pinned version/digest and reports drift, never repairs. A remote failure never
  falls back to a local `.farna`.
- Remote-source failures use the bootstrapper's F013+ source diagnostics
  (`F013_SOURCE_CONFIG`, `F014_SOURCE_AUTH_FAILED`, `F015_SOURCE_UNREACHABLE`,
  `F016_SOURCE_DIGEST_MISMATCH`, `F017_SOURCE_INVALID_BUNDLE`,
  `F018_SOURCE_TOO_LARGE`, `F019_SOURCE_PATH_UNSAFE`,
  `F020_SOURCE_UNSUPPORTED_SCHEMA`), mapped by the runner wrapper to the
  `agent_bundle.*` / `bootstrap.*` run error codes (runbook section 6.1).

`init` and `report` never fetch.

**How the Farna Control runner uses this.** On a Farna Control `sandbox_agent`
dispatch the runner wrapper does the fetch in an **isolated Python subprocess**
that holds the `abg_` token and control URL, stages the bundle, then runs
`farna-bootstrapper generate --source local` over the materialised `.farna` in a
run-scoped profile directory — so the token never enters the bootstrapper or
harness environment in the shipped path (runbook section 6). The bootstrapper's
own `--source farna-control` mode is the same bundle contract for standalone
operator/CLI use.

## 5. Export and import with the `farna-control` CLI

Export one published agent version to a deterministic flattened `.farna` tree
(read-only; uses the export endpoint, not the runner bundle endpoint):

```sh
farna-control agents export <slug> --version <n|uuid> --format farna --output .farna
```

It calls the export endpoint, writes the files, and adds a deterministic
`export-manifest.json` (`schemaVersion` 1, `format`, `agent_id`,
`agent_version_id`, `version_no`, `bundle_digest`, the sorted `files` list, and
any MCP `tools_hash` pins). The CLI refuses unsafe or colliding paths, symlinks
in the target path, existing regular target files (the whole set is preflighted
before writing), any secret reference or credential-shaped literal, and any MCP
resource whose `tools_hash` pin cannot be preserved. `--version` defaults to the
current published version. The CLI reads `FARNA_CONTROL_URL` and
`FARNA_CONTROL_API_KEY` (operator key; no DB access).

Import a `.farna` tree through the normal plan/apply flow (additive only, never
destructive):

```sh
farna-control apply --from-farna path/to/.farna --plan
farna-control apply --from-farna path/to/.farna
```

Mapping and limitations (full rules in
`docs/farna-control-apply-github-actions.md`):

- persona → a harness agent version 1 (`displayName` → name, `purpose` →
  description, `model` → `model_class`); `resources/rules` → role snippets;
  `resources/guidance` → guidance snippets; `resources/skills` → files;
  `resources/permissions` → the merged permission document;
  `resources/mcp` → references to existing approved servers (resolved by name,
  then by the exported `mcp-<hex>` bundle id), each requiring its `tools_hash`
  pin in `export-manifest.json`.
- `extends` must name another harness persona in the same import, otherwise
  import fails rather than silently flattening.
- Unsupported resource kinds (commands/hooks not yet modelled), unknown files or
  top-level paths, unknown fields, duplicate persona ids (including a `.yaml` vs
  `.yaml`/`.yml` stem collision), duplicate resource ids or skill paths, secret
  references or literal credentials anywhere, symlinks, unsafe paths, disallowed
  extensions, oversized trees and unresolved references all fail loudly with the
  file path and reason. Imported content is data, never executed.
- Model class declarations must resolve (or import reports the error). Apply
  never auto-creates MCP servers, model backends, secrets, environment profiles
  or agent versions, and never deletes or overwrites an immutable version.
- An exported tree re-imported produces the same canonical agent content digest
  when no source-only metadata is lost; if the mapping loses metadata, import
  reports it rather than claiming equality.

## 6. Round-trip guarantees

- Both bundle and export carry references only — no secret values, no vault key
  names, no credentials; MCP config uses environment-variable references only.
- Immutability is by digest: re-publishing with the same bytes yields the same
  `bundle_digest`; a change is a new version. A pinned version stays replayable
  after live edits or deletion (the `snapshot_agent_pins` RESTRICT FK).
- `farna-control` is the execution source of truth (what a run used is the
  snapshot-pinned version and digest); a `.farna`/git tree is the authoring
  origin and the import/export format. There is no continuous two-way sync.
