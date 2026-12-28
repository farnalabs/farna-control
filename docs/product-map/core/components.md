---
id: feat-components
prd: 7.14
adr: []
code:
  - backend/src/farna/components_inventory.py
  - backend/src/farna/components_inventory.json
  - backend/src/farna/api/routes/components.py
  - backend/src/farna/version_manifest/manifest.yaml
  - scripts/generate_components_inventory.py
  - frontend/src/views/ComponentsView.vue
  - frontend/src/components/runs/CapabilityDeltaRow.vue
  - frontend/src/config/navigation.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/test_components_inventory.py
  - backend/tests/unit/api/test_components_endpoint.py
  - backend/tests/architecture/test_components_inventory.py
  - backend/tests/architecture/test_components_page_copy.py
  - frontend/src/__tests__/ComponentsView.spec.ts
  - frontend/src/__tests__/manifestNavMembership.spec.ts
bdd: []
depends-on:
  - feat-core-reference-stack-tuples
  - feat-core-tracker-source-host-bindings
  - feat-core-run-binding-snapshot
status: covered
---

# Components Page

The Components page (`/components`) is the buyer-facing inventory of installed
components declared in the single pinned version manifest. The inventory is not
maintained by hand: `scripts/generate_components_inventory.py` renders the
committed `backend/src/farna/components_inventory.json` artifact from the
manifest, a drift check fails when the committed artifact diverges from a fresh
render, and `GET /api/v1/components` serves that generated artifact read-only.

Each installed component shows its version or version source, digest (or "not
pinned"), licence and licence/notices link, pin source, status and curatorial
health. The page also shows
the reference stack and its supported stack tuple, the supported stack tuples
with their exact versions, support window and proof record, the declared stack
tuples not yet supported, and the capability deltas. Curatorial health is a
curation signal about the component record, never a readiness assessment.

Each absent or degraded optional capability is rendered as a named capability
delta in one plain sentence naming the source identity, the capability and its
effect, reusing the shared capability-delta row in plain-summary mode. A delta
field that is not reported renders an explicit named placeholder rather than a
silent unknown state. Each delta's `reference` is the deterministic manifest row
locator `version_manifest.capability_deltas:<port>:<adapter>:<capability>` because
this static inventory has no run snapshot or event to reference. Buyer-facing
copy avoids the excluded terminology.

## Behaviors

- [x] COMP-01: The Components page lists every installed component from the pinned version manifest with its version or version source, digest, licence and licence/notices link, supported stack tuple, capability deltas and curatorial health, served read-only from the generated inventory
      <!-- behaviour: components-01 | tests: backend/tests/unit/api/test_components_endpoint.py::test_get_components_interface_against_a_seeded_installation_shows_every_listed_field, backend/tests/unit/test_components_inventory.py::test_seeded_manifest_inventory_records_every_component_field_from_the_version_manifest, backend/tests/architecture/test_components_inventory.py::test_committed_components_inventory_matches_the_version_manifest, frontend/src/__tests__/ComponentsView.spec.ts::renders every installed component field from a seeded inventory -->
- [x] COMP-02: Absent or degraded optional capabilities are rendered as named capability deltas in one plain sentence each naming the source identity, capability and effect, and an unreported field renders an explicit named placeholder instead of a silent unknown state
      <!-- behaviour: components-02 | tests: frontend/src/__tests__/ComponentsView.spec.ts::renders a seeded capability delta naming its source capability and effect in one sentence, frontend/src/__tests__/ComponentsView.spec.ts::renders explicit placeholders when a capability delta reports no source capability requirement or effect, backend/tests/unit/test_components_inventory.py::test_components_inventory_rejects_a_blank_capability_delta_field, backend/tests/unit/api/test_components_endpoint.py::test_get_components_interface_against_a_seeded_installation_shows_every_listed_field -->
- [x] COMP-04: The Components inventory is generated from the version manifest with no hand-maintained duplicate, and the drift check regenerates the inventory from the manifest and fails on divergence
      <!-- behaviour: components-04 | tests: backend/tests/architecture/test_components_inventory.py::test_committed_components_inventory_matches_the_version_manifest, backend/tests/architecture/test_components_inventory.py::test_hand_edited_components_inventory_fails_the_drift_check, backend/tests/architecture/test_components_inventory.py::test_manifest_component_change_fails_the_generated_inventory_drift_check, backend/tests/unit/test_components_inventory.py::test_generator_main_checks_committed_inventory_and_reports_drift -->
- [x] The Components interface copy avoids excluded buyer terms, labels curatorial health as a curation signal rather than a readiness check, backs every string with i18n keys and registers the route, navigation, roles and element inventory
      <!-- behaviour: components-05 | tests: backend/tests/architecture/test_components_page_copy.py::test_components_copy_has_no_excluded_buyer_terms, backend/tests/architecture/test_components_page_copy.py::test_components_curatorial_health_is_labelled_a_curation_signal_not_readiness, frontend/src/__tests__/ComponentsView.spec.ts::labels curatorial health as a curation signal and not a readiness check -->

## Known Gaps

- Component image digests are not pinned in the current manifest, so present components report "image digest is not pinned" as curatorial attention until the packaging pins them.
- The bundled Farna Router gateway is pending with no digest or version until its packaging work pins it by digest.

## QA History

- 2026-12-28: Added the generated Components inventory and drift check, the read-only `GET /api/v1/components` endpoint and `/components` page (version, digest, licence and licence/notices link, supported stack tuples, capability deltas, curatorial health), plain-sentence capability deltas with explicit unreported placeholders, and the copy/conformance checks.
- 2026-12-28: Added per-component licence/notices link metadata (`licence_url` on manifest components, separate wrapped-gateway and wrapper links on the bundled router), threaded it through the generated inventory, API schema and Components page safe-link rendering, and covered it with backend, interface and frontend proof.
