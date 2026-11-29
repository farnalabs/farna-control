---
id: feat-air-gap
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/air_gap.py
  - backend/src/farna/core/air_gap.py
  - frontend/src/views/AdminAirGapView.vue
unit-tests:
  - backend/tests/unit/api/test_air_gap_readiness.py
  - backend/tests/unit/core/test_air_gap_registry.py
  - frontend/src/__tests__/AdminAirGapView.spec.ts
status: covered
---

# Air-gap readiness

The admin-only `/admin/air-gap` page is a read-only report of the curated
in-perimeter catalogue. It does not inspect, list, edit, or hide configured
connector instances or model backends.

The mode is the instance runtime-config key `FARNA_CONTROL_AIR_GAP_MODE`, set by
a system administrator on the Runtime Config page (`/settings/runtime-config`).
While it is on, the connector-type catalogue, the model-provider presets and the
environment-profile listings are filtered to in-perimeter entries; stored
connector instances and model backends are not hidden, and this page never lists,
edits or hides them.

## Behaviors

- [x] The page reports whether air-gap mode is enabled and renders all eight categories with the curated in-perimeter ids this instance can offer.
      <!-- behaviour: air-gap-ui-01 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::reports the enabled state and every category with its available ids -->
- [x] A category with no in-perimeter entry shows an explicit gap reason; a missing per-category gap falls back to the payload's `known_gaps` map, and an unknown category id renders its raw id rather than invented copy.
      <!-- behaviour: air-gap-ui-02 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::shows an explicit gap reason for a category with no in-perimeter entry, frontend/src/__tests__/AdminAirGapView.spec.ts::falls back to known_gaps when a category's own gap is absent, frontend/src/__tests__/AdminAirGapView.spec.ts::renders an unknown category id unchanged -->
- [x] The page renders a loading state announced with accessible text, a retryable error state, and an empty state.
      <!-- behaviour: air-gap-ui-03 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::renders a loading region before the read resolves and announces it, frontend/src/__tests__/AdminAirGapView.spec.ts::shows a retry that reloads after a failed read, frontend/src/__tests__/AdminAirGapView.spec.ts::renders an empty state when no categories are reported -->
- [x] The mode state is announced through a persistent polite live region that exists before the read resolves and updates its text once it does.
      <!-- behaviour: air-gap-ui-04 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::announces the mode through a persistent live region that exists before the read resolves -->
- [x] The category report uses accessible table semantics: a caption, `scope="col"` column headers, and `scope="row"` category headers, so a gap is never conveyed by colour alone.
      <!-- behaviour: air-gap-ui-05 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::exposes table caption and scoped column and row headers -->
- [x] The page names the `FARNA_CONTROL_AIR_GAP_MODE` setting, states a system administrator sets it on the Runtime Config page, and offers no link to a route an ordinary org admin cannot open; the read-only note is exact about which catalogues are filtered and which stored records are not hidden.
      <!-- behaviour: air-gap-ui-06 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::names the FARNA_CONTROL_AIR_GAP_MODE setting and offers no link to a restricted route -->
