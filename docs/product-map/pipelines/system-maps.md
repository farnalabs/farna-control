---
id: feat-system-maps
prd: N/A
adr: []
code:
  - backend/src/modulo/api/routes/system_maps.py
  - backend/src/modulo/api/schemas/system_maps.py
  - backend/src/modulo/api/dependencies.py
  - backend/src/modulo/api/routes/admin_feature_flags.py
  - backend/src/modulo/core/system_maps_discovery.py
  - backend/src/modulo/core/system_map_persistence.py
  - backend/src/modulo/core/feature_flags.py
  - backend/src/modulo/api/mcp_server.py
  - frontend/src/stores/systemMaps.ts
  - frontend/src/components/dashboard/DashboardSystemOverview.vue
  - frontend/src/components/system-maps/SystemMapDraftReview.vue
  - frontend/src/components/system-maps/SystemMapGraphEditor.vue
  - frontend/src/components/system-maps/SystemMapRevisionSidebar.vue
  - frontend/src/components/system-maps/SystemMapDiscoveryPanel.vue
  - frontend/src/components/system-maps/SystemMapRescanDialog.vue
  - frontend/src/components/system-maps/SystemMapHeaderBar.vue
  - frontend/src/views/DashboardView.vue
  - frontend/src/views/SystemMapsView.vue
  - frontend/src/views/SystemMapDetailView.vue
  - frontend/src/lib/api/schema.ts
unit-tests:
  - backend/tests/unit/api/test_system_maps_routes.py
  - backend/tests/unit/core/test_system_maps_discovery.py
  - backend/tests/unit/core/test_system_map_persistence.py
  - backend/tests/integration/test_system_maps_discovery.py
  - backend/tests/integration/test_system_maps_revision_lifecycle.py
  - backend/tests/integration/test_system_maps_discovery_rescan.py
  - frontend/src/__tests__/systemMapsStore.spec.ts
  - frontend/src/__tests__/DashboardSystemOverview.spec.ts
  - frontend/src/__tests__/SystemMapDraftReview.spec.ts
  - frontend/src/__tests__/DashboardView.spec.ts
  - frontend/src/__tests__/SystemMapsView.spec.ts
  - frontend/src/__tests__/SystemMapDetailView.spec.ts
  - frontend/src/__tests__/components/system-maps/SystemMapGraphEditor.spec.ts
  - frontend/src/__tests__/components/system-maps/SystemMapRevisionSidebar.spec.ts
  - frontend/src/__tests__/components/system-maps/SystemMapDiscoveryPanel.spec.ts
  - frontend/src/__tests__/components/system-maps/SystemMapRescanDialog.spec.ts
  - frontend/src/__tests__/components/system-maps/SystemMapHeaderBar.spec.ts
bdd: []
depends-on:
  - feat-lifecycle-maps
status: partial
---

# System Maps (Beta, internal dogfood)

An internal, default-off preview that inspects an organisation's existing
inventory (pipelines, triggers, connector instances and pipeline folders) and
materialises a deterministic, unpublished draft lifecycle map from it. The
surface has no route of its own: the discovery endpoint is
`POST /api/v1/system-maps/discover`, and the only UI is a gated System Overview
card on the existing `/` dashboard route. Because it has no manifest route it is
tracked here rather than in the `frontend/src/manifest.yaml` `features:`
registry (the dashboard route keeps its `feat-dashboard` reference); the
`system_maps` flag itself is a registered internal flag (FAR-2244 / FAR-2245).

Drafts persist through a compatibility adapter into the organisation-scoped
`lifecycle_maps` document until a dedicated System Maps schema lands. The
surface is deliberately invisible to ordinary customers and never publishes
automatically.

## Behaviours

### Beta 1: Discovery & Draft Persistence (FAR-2244 / FAR-2245)

- [x] The `system_maps` flag is a community-tier `FeatureFlag` registered in
      `INTERNAL_FLAGS` and `DEFAULT_OFF_FLAGS`, so it is off by default and
      filtered from customer-facing plan/catalogue responses
      (`effective_feature_flags`); it is visible in the admin feature-flag list
      only to a caller passing the internal System Maps gate, and the list's
      cache key is scoped by that visibility class so an internal response can
      never be served to an ordinary caller or vice versa
      (`core/feature_flags.py`, `api/routes/admin_feature_flags.py`)
- [x] Every discovery request is gated three times and fails closed: the
      router-level `_require_internal_system_maps_access` (developer mode plus
      the dedicated `system_maps_access` grant through `require_in_dev_operator`),
      the `require_feature("system_maps")` entitlement gate (disabled -> 402),
      and the handler's `require_permission("system_maps_access")` role floor; a
      caller without the grant, without dev mode, or below the operator floor is
      refused before any inventory read (`api/routes/system_maps.py`,
      `api/dependencies.py`; `test_system_maps_routes.py`)
- [x] `POST /api/v1/system-maps/discover` inspects only the caller's
      organisation: live pipelines (`deleted_at IS NULL`, `archived_at IS NULL`),
      live triggers, live connector instances and pipeline folders, with an
      explicit `organisation_id` predicate on every inventory query. The RLS
      organisation and user context are bound inside the same
      `session.begin()` block as the reads and the draft write
      (`api/routes/system_maps.py`; `test_system_maps_routes.py` tenant-scoping
      case, `test_system_maps_discovery.py` RLS case)
- [x] Discovery is deterministic and explainable: sources are sorted by
      `(kind, identifier, name)`; nodes are built only for the supported kinds
      (pipeline, trigger, connector, folder); edges are emitted only for
      explicit relationships (trigger targets a pipeline, pipeline belongs to a
      folder), every edge carries `config_json.suggested = true` plus a reason,
      and duplicate edges are de-duplicated in a stable sort order
      (`core/system_maps_discovery.py`; `test_system_maps_discovery.py`)
- [x] Unsupported or unresolvable sources are reported, never guessed: an
      unknown source kind, a trigger with no pipeline binding, a trigger whose
      pipeline is not in the inventory, a pipeline whose folder is not in the
      inventory, and an improvement-loop/tagged pipeline with no supported
      non-self relationship each appear in `skipped` with a reason, and a
      non-empty `skipped` list raises a warning (an empty inventory raises its
      own warning instead) (`core/system_maps_discovery.py`;
      `test_system_maps_discovery.py`)
- [x] Stage types are honest about provenance: a discovery pipeline node maps
      to `modulo`, a trigger node to `manual` (it carries no Modulo pipeline of
      its own), and connector/folder nodes to `placeholder` (external systems,
      never presented as Modulo) before normalisation
      (`api/routes/system_maps.py::_stage_type`;
      `test_system_maps_routes.py`)
- [x] The endpoint returns 201 with a full discovery report (sources inspected,
      node/edge counts, inferred nodes and edges, skipped sources, warnings,
      draft map/revision ids, revision number, `published=false`) and persists
      exactly one draft revision from the same content; the report shape is
      idempotent for an unchanged inventory
      (`api/schemas/system_maps.py`, `api/routes/system_maps.py`;
      `test_system_maps_routes.py`)
- [x] Draft persistence is safe against name collisions with user-authored
      maps: a discovery draft is marked `system_maps_discovery_draft` in
      `content_json`, an existing discovery-owned map with the same name is
      reused, a user-authored map with the same name is refused with 409, and a
      save re-checks discovery ownership. A revision id is a uuid5 over the map
      id and the discovery fingerprint, so an unchanged inventory resolves to
      the same revision identity (`core/system_map_persistence.py`);
      `test_system_map_persistence.py`, `test_system_maps_discovery.py`
- [x] Draft writes reuse the shipped lifecycle-map write invariants: the row is
      locked `FOR UPDATE`, the pipeline-uniqueness check runs, and the derived
      stage projection is rebuilt in the same transaction; the content bounds
      are enforced by the lifecycle-map normaliser, so a draft that violates
      them fails 422 rather than 500, and a pipeline conflict or map-name
      conflict maps to 409 (`api/routes/system_maps.py::_persist_discovery_draft`,
      `core/system_map_persistence.py`)
- [x] Discovery emits a `system_map_discovery_drafted` audit event on resource
      `system_map` for both success and failure through the shared `audited()`
      dependency (`api/routes/system_maps.py`)
- [x] MCP callers only see the `system_maps` flag when they hold the same
      internal System Maps grant (developer mode, operator role floor, grant
      check through `grants_permit`); ordinary callers never see the internal
      flag in flag listings (`api/mcp_server.py::_mcp_flag_visible`)
- [x] The dashboard shows a System Overview card only after the internal access
      probe settles AND the flag resolves enabled for a caller holding both
      `system_maps_access` and `system.config.manage`; the store revalidates on
      every access-token change, rejects stale responses from a previous
      principal, de-duplicates concurrent probes, and fails closed on a missing
      token, a malformed flag payload or a probe error
      (`frontend/src/stores/systemMaps.ts`, `frontend/src/views/DashboardView.vue`;
      `systemMapsStore.spec.ts`, `DashboardSystemOverview.spec.ts`)
- [x] The System Maps list view (`SystemMapsView`) renders paginated published
      maps with create map dialog, action menu (view, edit, discover, delete),
      and delete confirmation (`frontend/src/views/SystemMapsView.vue`;
      `SystemMapsView.spec.ts`)
- [x] The System Map detail view (`SystemMapDetailView`) composes header bar,
      graph editor, revision sidebar, discovery panel, and rescan dialog
      (`frontend/src/views/SystemMapDetailView.vue`;
      `SystemMapDetailView.spec.ts`)

### Beta 2: Revision Lifecycle & Version-Aware Reads (FAR-2288)

- [x] **Revision CRUD**: Create draft revisions with nodes, relationships, and
      loop configs; validate bindings against pipelines, connectors, evals, and
      teams; auto-assign revision numbers (`api/routes/system_maps.py`,
      `test_system_maps_routes.py`, `test_system_maps_revision_lifecycle.py`)
- [x] **Publish validation**: Publish endpoint validates acyclicity, loop
      configs, and pipeline bindings; returns 200 with validation errors in body
      (wire-contract preservation) instead of 422; cannot publish empty draft
      or invalid graph (`api/routes/system_maps.py`, `test_system_maps_routes.py`)
- [x] **Archive revision**: Archives revision, clears map's published_revision_id
      if it was the active one; cannot archive already-archived (`api/routes/system_maps.py`)
- [x] **Delete revision**: Soft-deletes draft revisions; blocks deletion of
      published revisions (must archive first) (`api/routes/system_maps.py`)
- [x] **Version-aware read model**: Three new endpoints for time-travel reads:
      `GET /revisions/by-time?at=...` (revision active at timestamp),
      `GET /revisions/current` (currently published), `GET /revisions/history`
      (all revisions with effective_from/effective_to and is_current flag)
      (`api/routes/system_maps.py`, `api/schemas/system_maps.py`,
      `test_system_maps_routes.py`)
- [x] **Diff revisions**: `POST /revisions/{rev_id}/diff` compares two revisions
      (nodes/relationships/loop_configs added/removed/modified); defaults to
      current draft when target omitted (`api/routes/system_maps.py`,
      `api/schemas/system_maps.py`, `test_system_maps_routes.py`)
- [x] **Restore as new**: `POST /revisions/{rev_id}/restore-as-new` creates a
      new draft from a published/archived revision; rejects draft sources;
      preserves revision history (`api/routes/system_maps.py`,
      `api/schemas/system_maps.py`, `test_system_maps_routes.py`)
- [x] **Cross-tenant isolation**: All revision endpoints enforce organisation
      scoping via RLS; a caller never sees another org's maps or revisions
      (`test_system_maps_revision_lifecycle.py`)
- [x] **Access control preserved**: All Beta 2 endpoints inherit the triple
      gate (dev mode + feature flag + operator role + system_maps_access grant)
      (`api/routes/system_maps.py`)

### Beta 2: Discovery Review & Re-scan (FAR-2288)

- [x] **Discovery review panel**: Slide-over panel (`SystemMapDiscoveryPanel`)
      lists sources inspected, inferred nodes (with accept/reject per node),
      inferred edges (with accept/reject per edge), skipped sources, and
      warnings; emits accept/reject/save events (`frontend/src/components/system-maps/SystemMapDiscoveryPanel.vue`,
      `SystemMapDiscoveryPanel.spec.ts`)
- [x] **Operator edits preserved on re-scan**: Discovery draft can be edited
      via graph editor; re-scan produces diff against current draft; operator
      accepts/rejects individual changes; apply merges accepted changes while
      preserving unconflicted operator edits (`SystemMapRescanDialog.vue`,
      `SystemMapRescanDialog.spec.ts`)
- [x] **Re-scan diff UI**: Modal dialog (`SystemMapRescanDialog`) shows added/
      removed/ambiguous nodes, relationships, and loop configs with clear
      visual distinction; ambiguous matches flagged with warning tone
      (`SystemMapRescanDialog.vue`, `SystemMapRescanDialog.spec.ts`)
- [x] **Graph editor**: Interactive node/relationship/loop config editor
      (`SystemMapGraphEditor`) with add/remove node, add/remove relationship,
      position drag, metadata inline edit; read-only for published/archived
      revisions (`SystemMapGraphEditor.vue`, `SystemMapGraphEditor.spec.ts`)
- [x] **Revision sidebar**: Lists all revisions sorted by number descending;
      shows status badges (published/archived/draft), effective dates;
      emits select-revision, new-draft, discover events
      (`SystemMapRevisionSidebar.vue`, `SystemMapRevisionSidebar.spec.ts`)
- [x] **Header bar**: Context-aware actions: save draft, publish (draft only),
      archive (published only), rescan, discover, toggle history sidebar;
      read-only badges for published/archived (`SystemMapHeaderBar.vue`,
      `SystemMapHeaderBar.spec.ts`)

## Known Gaps (Beta 3)

- **No loop dispatch runtime**: Improvement loop nodes have configuration
  (`target_signal`, `observation_window`, `action_pipeline`, `budget`,
  `cooldown`, `outcome_metric`) but no runtime admission/consumption engine
  executes them. This is tracked in FAR-2236 / FAR-2288 Beta 3.
- **No per-ticket UI**: System Maps are not yet associated with Linear/Jira
  tickets or HITL review gates. The revision lifecycle is manual.
- **No BDD coverage**: Discovery, persistence, revision lifecycle, and
  version-aware reads are covered by unit/integration tests but no Gherkin
  feature files exist for the System Maps surface.
- **No dedicated System Maps schema**: Drafts are stored as lifecycle-map rows
  with a discovery marker until the dedicated System Maps schema (FAR-2236)
  lands, so the surface inherits lifecycle-map content bounds and name
  uniqueness. A name collision with a user-authored lifecycle map is a 409, not
  an automatic suffix.
- **No MCP discovery tool**: The MCP layer only hides/shows the `system_maps`
  flag; there is no equivalent of the REST discovery endpoint exposed as an
  agent tool.
- **No public API exposure**: All endpoints remain behind the internal
  `system_maps` gate (dev mode + operator + grant). No customer-facing surface
  exists yet.

## QA History

- 2026-10-31: **Improve Architecture product-map walk** - closed the feature-graph
  gap left by FAR-2244 (backend discovery) and FAR-2245 (dashboard draft-review
  card): the shipped System Maps preview had no behaviour-tracker entry in either
  product-map layer. Added this entry (code, unit/integration test and frontend
  spec citations, the internal-flag visibility rules, the triple access gate, the
  deterministic discovery contract, the collision-safe lifecycle-map persistence
  adapter, the audit event, the store's fail-closed revalidation, and the MCP
  flag-visibility gate) and linked it from the graph root. Recorded the real
  remaining gap honestly: the UI never calls the shipped discovery endpoint, so
  the entry stays `partial` with no BDD file. `_ORPHANED_BDD_FEATURES` stays
  empty.
- 2026-11-02: **FAR-2288 Beta 2 delivery** - added revision lifecycle (create/
  edit/publish/archive/delete/diff/restore), version-aware read model (by-time/
  current/history), discovery review panel (accept/reject), re-scan diff dialog,
  graph editor, revision sidebar, header bar. All backed by Postgres integration
  tests (`test_system_maps_revision_lifecycle.py`, `test_system_maps_discovery_rescan.py`)
  and frontend component unit tests. Cross-tenant isolation verified. Access
  control gates preserved. Product-map entry updated to `partial` with all Beta 2
  behaviours checked.
