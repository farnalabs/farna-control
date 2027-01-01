---
id: feat-agents-catalogue
prd: N/A
adr: []
code:
  - backend/src/farna/core/agent_catalogue.py
  - backend/src/farna/catalogue_bundle_requirements.py
  - backend/src/farna/catalogue_bundle_content.py
  - backend/src/farna/api/routes/agent_catalogue.py
  - backend/src/farna/api/routes/agents.py
  - backend/src/farna/api/main.py
  - backend/src/farna/binding_snapshot/mint.py
  - backend/src/farna/db/models/agent.py
  - backend/src/farna/db/migrations/versions/0393_agent_catalogue_source.py
  - backend/src/farna/db/migrations/versions/0422_definition_workspace_scope_remainder.py
  - frontend/src/views/AgentCatalogueView.vue
  - frontend/src/composables/useAgentCatalogue.ts
  - frontend/src/views/AgentEditorView.vue
  - frontend/src/config/navigation.ts
  - frontend/src/router/index.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/core/test_agent_catalogue.py
  - backend/tests/unit/core/test_catalogue_bundle_lifecycle.py
  - backend/tests/unit/api/test_agent_catalogue_roundtrip.py
  - backend/tests/unit/api/test_agent_catalogue_routes.py
  - backend/tests/architecture/test_agents_catalogue_copy.py
  - frontend/src/__tests__/AgentCatalogueView.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/tests/e2e/agent-catalogue.spec.ts
  - frontend/tests/e2e/journeys/agent-catalogue-journey.spec.ts
  - backend/tests/unit/core/test_catalogue_bundle_requirements.py
  - backend/tests/integration/test_catalogue_bundle_mint.py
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

Each bundle version declares the named stack tuples it is compatible with (the
pinned reference-stack tuple `python-uv-pytest`, which the version manifest
records as `not_yet_supported` until its base proof cell passes) and the closed
capability-manifest capabilities it needs. A bundle version can also carry a
deprecation notice and the version that replaces it; the catalogue lists every
declared version, renders each version's compatibility declaration and shows the
deprecation notice for a deprecated version. Selecting a bundle version for copy
or add-to-pipeline pins that exact version, refuses a stack tuple outside its
compatibility declaration with a named error, and records the pinned version and
digest. At run mint a catalogue-sourced Agent's pinned version declaration is
checked against the run's stack tuple and the resolved capabilities of the run's
bound slots; an incompatible stack tuple or an absent required capability fails
closed with a named error, while a satisfied bundle mints normally. A pinned
historical version keeps resolving after it is deprecated and superseded, so a
historical run stays bound to the version it was minted with.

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
- [x] AGT-04: every catalogue bundle version declares the named stack tuple
      compatibility and the closed-manifest required capabilities it needs; at
      mint a catalogue-sourced Agent is refused with a named error when the
      run's stack tuple is outside its pinned version's compatibility
      declaration or a declared capability is absent from the bound adapter,
      and a satisfied bundle mints normally.
      <!-- behaviour: agents-catalogue-06 | tests: backend/tests/unit/core/test_catalogue_bundle_requirements.py::test_every_catalogue_bundle_declares_its_support_contract, backend/tests/unit/core/test_catalogue_bundle_requirements.py::test_unsupported_stack_tuple_fails_closed_with_a_named_error, backend/tests/unit/core/test_catalogue_bundle_requirements.py::test_absent_required_capability_fails_closed_naming_port_capability_and_adapter, backend/tests/integration/test_catalogue_bundle_mint.py::test_catalogue_unsupported_stack_fails_at_mint_with_named_error, backend/tests/integration/test_catalogue_bundle_mint.py::test_catalogue_absent_required_capability_fails_at_mint_with_named_error, backend/tests/integration/test_catalogue_bundle_mint.py::test_catalogue_satisfied_bundle_mints_normally, backend/tests/unit/db/test_run_binding_snapshot.py::test_catalogue_satisfied_bundle_mints_normally -->
- [x] AGT-05: catalogue bundle lifecycle supports version pinning, deprecation
      notices and compatibility declarations across named stack tuples; a
      bundle version's compatibility declaration is rendered and enforced at
      selection, and a pinned historical run resolves its pinned bundle version
      after deprecation.
      <!-- behaviour: agents-catalogue-07 | tests: backend/tests/unit/core/test_catalogue_bundle_lifecycle.py::test_pinned_historical_version_resolves_after_deprecation, backend/tests/unit/core/test_catalogue_bundle_lifecycle.py::test_payload_declares_compatibility_and_deprecation_for_every_version, backend/tests/unit/db/test_run_binding_snapshot.py::test_catalogue_pinned_historical_version_mints_after_deprecation, backend/tests/integration/test_catalogue_bundle_mint.py::test_catalogue_pinned_historical_version_resolves_after_deprecation, backend/tests/unit/api/test_agent_catalogue_routes.py::test_catalogue_selection_refuses_an_incompatible_stack_tuple, frontend/src/__tests__/AgentCatalogueView.spec.ts::renders each bundle compatibility declaration, frontend/src/__tests__/AgentCatalogueView.spec.ts::shows a deprecation notice for a historical version and pins it when copying or adding -->

## Known Gaps

- The Beta reference stack exposes only the `python-uv-pytest` stack tuple
  (which the version manifest records as `not_yet_supported` until its base
  proof cell passes), so a real run cannot select a different stack tuple yet;
  the stack-tuple mismatch refusal is wired and proven against a simulated run
  on the alternative declared `typescript-pnpm-vitest` tuple. Per-run or
  per-installation stack selection is later stack-selection work.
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
- 2026-12-24: Delivered AGT-04. Every shipped catalogue bundle records its
  named target stack tuple (`python-uv-pytest`, which the version manifest
  records as `not_yet_supported`) and closed-manifest required capabilities;
  mint validates each catalogue-sourced Agent against the run's stack tuple and
  resolved slot capabilities, failing closed with named
  `catalogue_bundle.stack_tuple_mismatch` and
  `catalogue_bundle.required_capability_missing` refusals (also mapped to 409
  through the existing mint-refusal handling), and malformed catalogue
  provenance fails closed with `catalogue_bundle.unknown_bundle`. Covered by
  unit declaration and validation tests plus real-Postgres integration tests
  for an unsupported stack (simulated by switching the run's stack tuple to
  the alternative declared `typescript-pnpm-vitest` tuple), an absent required
  capability and a satisfied bundle minting normally.
- 2026-12-25: Delivered AGT-05. Bundle versions carry compatibility
  declarations, a content digest and optional deprecation notice and
  replacement version; the catalogue lists every declared version and renders
  each compatibility declaration and deprecation notice, copy and
  add-to-pipeline accept a pinned version and refuse a stack tuple outside the
  version's compatibility declaration with a named 409 refusal, and mint
  validates the Agent's pinned version and digest so a historical run still
  resolves its pinned version after deprecation. Covered by lifecycle unit
  tests, a real-Postgres pinned historical run mint test, API selection tests
  and Vitest interface tests.
