---
id: feat-components
prd: 7.14
adr: []
code:
  - backend/src/farna/components_inventory.py
  - backend/src/farna/components_inventory.json
  - backend/src/farna/component_compatibility.py
  - backend/src/farna/api/routes/components.py
  - backend/src/farna/version_manifest/manifest.yaml
  - scripts/generate_components_inventory.py
  - frontend/src/views/ComponentsView.vue
  - frontend/src/components/runs/CapabilityDeltaRow.vue
  - frontend/src/config/navigation.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/test_components_inventory.py
  - backend/tests/unit/test_component_compatibility.py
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
the reference stack and its declared stack tuple, the supported stack tuples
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

Each installed component also declares its compatibility with every declared
stack tuple and version in the version manifest. Only a supported stack tuple may
carry a compatible declaration: manifest validation and the inventory generator
reject a compatible declaration on a not-yet-supported or planned stack, so every
component on the unsupported Beta stack records an incompatible declaration with
the named reason. The generated inventory carries each declaration per component
with declared provenance and a per-field provenance map (stack name, stack
status, stack versions, compatible status, declared versions and the named reason
an incompatible declaration cannot be used), and the Components page displays them
on each component as declared compatibility records with the stack status shown
honestly, not a runtime compatibility check and never a success badge for an
unsupported stack. The page
offers a stack tuple and version selector backed by
`GET /api/v1/components/compatibility`, which explains every component's
compatibility for the selected stack and version and names the reason an
unsupported stack, version or component declaration cannot be used; each report
decision carries declared provenance and its own per-field provenance map
(component id/name and declared versions declared; computed compatible verdict,
reason, code and reference locator derived); a failed
compatibility load is announced assertively through the shared error alert and
offers a retry. Selecting a component for a stack and version is enforced
server-side by `POST /api/v1/components/compatibility/selection`: a compatible
selection returns the declaration it relied on with declared provenance and a
per-field provenance map (declared version/declaration fields, derived compatible
verdict/reason/locator), while an
undeclared stack, declared-but-unsupported stack, incompatible component
declaration or unsupported version fails closed with a named 409 reason (an
unknown component is 404).

## Behaviors

- [x] COMP-01: The Components page lists every installed component from the pinned version manifest with its version or version source, digest, licence and licence/notices link, supported stack tuple, capability deltas and curatorial health, served read-only from the generated inventory
      <!-- behaviour: components-01 | tests: backend/tests/unit/api/test_components_endpoint.py::test_get_components_interface_against_a_seeded_installation_shows_every_listed_field, backend/tests/unit/test_components_inventory.py::test_seeded_manifest_inventory_records_every_component_field_from_the_version_manifest, backend/tests/architecture/test_components_inventory.py::test_committed_components_inventory_matches_the_version_manifest, frontend/src/__tests__/ComponentsView.spec.ts::renders every installed component field from a seeded inventory -->
- [x] COMP-02: Absent or degraded optional capabilities are rendered as named capability deltas in one plain sentence each naming the source identity, capability and effect, and an unreported field renders an explicit named placeholder instead of a silent unknown state
      <!-- behaviour: components-02 | tests: frontend/src/__tests__/ComponentsView.spec.ts::renders a seeded capability delta naming its source capability and effect in one sentence, frontend/src/__tests__/ComponentsView.spec.ts::renders explicit placeholders when a capability delta reports no source capability requirement or effect, backend/tests/unit/test_components_inventory.py::test_components_inventory_rejects_a_blank_capability_delta_field, backend/tests/unit/api/test_components_endpoint.py::test_get_components_interface_against_a_seeded_installation_shows_every_listed_field -->
- [x] COMP-04: The Components inventory is generated from the version manifest with no hand-maintained duplicate, and the drift check regenerates the inventory from the manifest and fails on divergence
      <!-- behaviour: components-04 | tests: backend/tests/architecture/test_components_inventory.py::test_committed_components_inventory_matches_the_version_manifest, backend/tests/architecture/test_components_inventory.py::test_hand_edited_components_inventory_fails_the_drift_check, backend/tests/architecture/test_components_inventory.py::test_manifest_component_change_fails_the_generated_inventory_drift_check, backend/tests/unit/test_components_inventory.py::test_generator_main_checks_committed_inventory_and_reports_drift -->
- [x] The Components interface copy avoids excluded buyer terms, labels curatorial health as a curation signal rather than a readiness check, backs every string with i18n keys and registers the route, navigation, roles and element inventory
      <!-- behaviour: components-05 | tests: backend/tests/architecture/test_components_page_copy.py::test_components_copy_has_no_excluded_buyer_terms, backend/tests/architecture/test_components_page_copy.py::test_components_curatorial_health_is_labelled_a_curation_signal_not_readiness, frontend/src/__tests__/ComponentsView.spec.ts::labels curatorial health as a curation signal and not a readiness check -->
- [x] COMP-05: Each component's declared compatibility across supported stack tuples and versions is displayed on the Components page with declared provenance and used to explain unsupported selections; the compatibility report marks every component and names why an unsupported stack, version or component declaration cannot be used, and a compatible selection returns the declaration it relied on while an unsupported selection is refused with a named reason
      <!-- behaviour: components-06 | tests: backend/tests/unit/test_component_compatibility.py::test_compatible_selection_returns_the_declaration_it_relied_on, backend/tests/unit/test_component_compatibility.py::test_selection_refuses_an_incompatible_component_declaration_naming_the_declared_reason, backend/tests/unit/test_component_compatibility.py::test_selection_refuses_an_unsupported_version_naming_the_declared_versions, backend/tests/unit/test_component_compatibility.py::test_selection_refuses_a_declared_but_unsupported_stack_naming_its_pending_reason, backend/tests/unit/test_component_compatibility.py::test_compatibility_report_reports_selection_allowed_only_when_every_component_is_compatible, backend/tests/unit/api/test_components_endpoint.py::test_compatibility_report_shows_every_component_and_names_why_an_incompatible_component_cannot_be_used, backend/tests/unit/api/test_components_endpoint.py::test_compatibility_report_names_the_reason_a_declared_stack_is_not_supported, backend/tests/unit/api/test_components_endpoint.py::test_compatibility_report_names_the_reason_a_version_is_not_supported, backend/tests/unit/api/test_components_endpoint.py::test_selection_of_a_compatible_component_returns_the_declaration_it_relied_on, backend/tests/unit/api/test_components_endpoint.py::test_selection_is_refused_with_the_declared_reason_for_an_incompatible_component, backend/tests/unit/api/test_components_endpoint.py::test_selection_is_refused_for_an_unsupported_version_naming_the_supported_versions, backend/tests/unit/api/test_components_endpoint.py::test_selection_is_refused_for_a_declared_but_unsupported_stack, frontend/src/__tests__/ComponentsView.spec.ts::renders each component compatibility declaration per stack and version with the recorded reason, frontend/src/__tests__/ComponentsView.spec.ts::explains a compatible selection and the reason an incompatible component cannot be used, frontend/src/__tests__/ComponentsView.spec.ts::names the reason an unsupported version cannot be used, frontend/src/__tests__/ComponentsView.spec.ts::names the reason a declared stack tuple that is not supported yet cannot be used, frontend/src/__tests__/ComponentsView.spec.ts::explains an undeclared selected stack tuple, frontend/src/__tests__/ComponentsView.spec.ts::shows a compatibility load error while the component inventory still renders -->

## Known Gaps

- Component image digests are not pinned in the current manifest, so present components report "image digest is not pinned" as curatorial attention until the packaging pins them.
- The bundled Farna Router gateway is pending with no digest or version until its packaging work pins it by digest.

## QA History

- 2026-12-28: Added the generated Components inventory and drift check, the read-only `GET /api/v1/components` endpoint and `/components` page (version, digest, licence and licence/notices link, supported stack tuples, capability deltas, curatorial health), plain-sentence capability deltas with explicit unreported placeholders, and the copy/conformance checks.
- 2026-12-28: Added per-component licence/notices link metadata (`licence_url` on manifest components, separate wrapped-gateway and wrapper links on the bundled router), threaded it through the generated inventory, API schema and Components page safe-link rendering, and covered it with backend, interface and frontend proof.
- 2026-12-31: Added COMP-05 component compatibility declarations: each manifest component and the bundled router declare compatibility for every declared stack tuple and version with declared provenance, the generated inventory publishes the declarations, the Components page displays them as declared records and explains unsupported selections through `GET /api/v1/components/compatibility`, and `POST /api/v1/components/compatibility/selection` enforces compatible selections while refusing unsupported stacks, versions and declarations with named reasons.
- 2026-12-31: Hardened COMP-05 after QA: compatible declarations are only allowed for supported stack tuples (with the Beta Python tuple declarations now incompatible and the UI showing stack status honestly), selection responses carry declared provenance, the compatibility load error uses the assertive shared alert with retry, and the Components E2E mock fixture is validated against the production guards with an exact-pathname compatibility matcher.
