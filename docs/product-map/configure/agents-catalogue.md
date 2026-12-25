---
id: feat-agents-catalogue
prd: N/A
adr: []
code:
  - backend/src/farna/core/agent_catalogue.py
  - backend/src/farna/api/routes/agent_catalogue.py
  - backend/src/farna/api/routes/agents.py
  - backend/src/farna/api/main.py
  - backend/src/farna/db/models/agent.py
  - backend/src/farna/db/migrations/versions/0392_agent_catalogue_source.py
  - frontend/src/views/AgentCatalogueView.vue
  - frontend/src/composables/useAgentCatalogue.ts
  - frontend/src/views/AgentEditorView.vue
  - frontend/src/config/navigation.ts
  - frontend/src/router/index.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/core/test_agent_catalogue.py
  - backend/tests/unit/api/test_agent_catalogue_roundtrip.py
  - backend/tests/unit/api/test_agent_catalogue_routes.py
  - backend/tests/architecture/test_agents_catalogue_copy.py
  - frontend/src/__tests__/AgentCatalogueView.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/tests/e2e/agent-catalogue.spec.ts
  - frontend/tests/e2e/journeys/agent-catalogue-journey.spec.ts
bdd: []
depends-on:
  - feat-pipelines
  - feat-library
status: covered
---

# Agents catalogue

The Agents surface (`/agents/catalogue`) is the buyer-facing catalogue of prebuilt runtime
and persona bundles. It has copy-to-edit provenance and no marketplace chrome:
there are no ratings, purchasing, listing or commerce affordances. Buyer-facing
"Agents" names these bundles only; the existing Agent entity keeps its name and
is described as an "Agent definition" wherever plural copy could collide.

The catalogue offers a small shipped set of runtime bundles (a repository status
check and a review workspace check) and persona bundles (Pull Request Reviewer
and Specification Implementer). Each bundle carries an identifier, an exact
version and a content digest computed from its materialised Agent configuration.
Copying a bundle creates an editable copy that uses the existing `Agent` entity
and `Agent` editor; the copy keeps the immutable "based on" source provenance
(identifier, version and digest) and reports divergence after the first edit.
Adding a bundle to a pipeline creates the existing `Agent` entity and appends an
existing-agent node to the pipeline graph through the shared graph write path.

## Behaviors

- [x] AGT-01: the Agents catalogue lists prebuilt runtime and persona bundles
      with no ratings, purchasing, listing or commerce affordance, and the
      Agents label is used only for the catalogue (navigation and copy).
      <!-- behaviour: agents-catalogue-01 | tests: backend/tests/unit/core/test_agent_catalogue.py::test_catalogue_lists_a_small_prebuilt_set_with_runtime_and_persona_bundles, frontend/src/__tests__/AgentCatalogueView.spec.ts::loads and renders the Agents catalogue bundles with no marketplace chrome, backend/tests/architecture/test_agents_catalogue_copy.py::test_catalogue_has_no_marketplace_chrome, backend/tests/architecture/test_agents_catalogue_copy.py::test_agents_label_is_used_only_for_the_catalogue -->
- [x] AGT-02: copy-to-edit creates an editable copy that records the based-on
      source bundle identifier, version and digest, starts matching its source,
      diverges on the first edit, and keeps the exact source provenance after
      editing.
      <!-- behaviour: agents-catalogue-02 | tests: backend/tests/unit/api/test_agent_catalogue_roundtrip.py::test_copy_edit_diverges_and_keeps_exact_source_provenance, frontend/src/__tests__/AgentEditorView.spec.ts::shows based-on provenance and flips to edited after the first save while keeping the source provenance, frontend/src/__tests__/AgentCatalogueView.spec.ts::shows persistent based-on provenance and divergence for an existing copy -->
- [x] AGT-03: adding a catalogue agent to a pipeline maps to the existing Agent
      entity and agent node, and interface copy keeps catalogue Agents distinct
      from the existing Agent definition on every surface.
      <!-- behaviour: agents-catalogue-03 | tests: backend/tests/unit/api/test_agent_catalogue_roundtrip.py::test_add_to_pipeline_creates_existing_agent_entity_and_agent_node, frontend/tests/e2e/agent-catalogue.spec.ts::adds a catalogue bundle to a pipeline and shows the existing Agent node, frontend/tests/e2e/journeys/agent-catalogue-journey.spec.ts::adds a catalogue bundle to a created pipeline and persists the Agent node, backend/tests/architecture/test_agents_catalogue_copy.py::test_agents_label_is_used_only_for_the_catalogue -->
- [x] The catalogue API fails loudly on an unknown bundle (404) and delegates
      pipeline graph-write failures through the shared finaliser (503 for a busy
      snapshot lock, 422 for a rejected content write, 404 when the pipeline row
      vanishes).
      <!-- behaviour: agents-catalogue-04 | tests: backend/tests/unit/api/test_agent_catalogue_routes.py::test_copy_unknown_bundle_returns_404, backend/tests/unit/api/test_agent_catalogue_routes.py::test_add_unknown_bundle_returns_404, backend/tests/unit/api/test_agent_catalogue_routes.py::test_add_to_pipeline_maps_snapshot_lock_busy_to_503, backend/tests/unit/api/test_agent_catalogue_routes.py::test_add_to_pipeline_maps_graph_write_error_through_finalizer, backend/tests/unit/api/test_agent_catalogue_routes.py::test_add_to_pipeline_saved_none_returns_404 -->
- [x] The catalogue UI copies a bundle into the existing Agent editor and adds a
      selected bundle to a chosen pipeline, then opens that pipeline editor.
      <!-- behaviour: agents-catalogue-05 | tests: frontend/src/__tests__/AgentCatalogueView.spec.ts::copies a bundle and opens the existing Agent editor, frontend/src/__tests__/AgentCatalogueView.spec.ts::adds a catalogue bundle to a selected pipeline and opens the pipeline editor, frontend/src/__tests__/AgentCatalogueView.spec.ts::reports a copy failure without navigating and retries the failed bundle -->

## Known Gaps

- AGT-04 (catalogue bundles declare the supported stack tuple and required
  capabilities; mint fails closed when the run's stack or capabilities do not
  satisfy them) and AGT-05 (version pinning, deprecation notices and
  compatibility declarations) are separate later requirements and are not
  delivered here.
- The catalogue bundles carry no input/output schemas or model backend; a fresh
  copy is editable configuration and must be bound to a model backend before it
  can run, which the pipeline runtime already fails closed on.

## QA History

- 2026-12-22: Delivered AGT-01, AGT-02 and AGT-03. The catalogue is backed by
  in-code bundles with canonical content digests; copy-to-edit stores immutable
  provenance in `agents.catalogue_source` (migration 0393) and derives
  `diverged_from_source` by re-hashing the live configuration; add-to-pipeline
  creates the existing Agent entity and appends an agent node through the shared
  graph write and snapshot path. Covered by backend unit/route/real-SQLite
  round-trip tests, the copy/terminology architecture test, Vitest interface
  tests, a mocked-transport Playwright UI flow and a real-stack Playwright
  journey that adds a bundle through the UI and verifies the persisted Agent
  node through the graph API.
