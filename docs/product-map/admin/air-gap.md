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
in-perimeter catalogue plus a factual count of the configured instances that
cannot run air-gapped. It reports aggregate counts of incompatible connector
instances, model backends and environment profiles (`incompatible_configured`);
it never lists, edits or hides an individual configured record, and the counts
carry no ids, names or configuration.

The mode is the instance runtime-config key `FARNA_CONTROL_AIR_GAP_MODE`, set by
a system administrator on the Runtime Config page (`/settings/runtime-config`).
While it is on, the connector-type catalogue, the model-provider presets and the
environment-profile listings are filtered to in-perimeter entries; stored
connector instances and model backends are not hidden, the use of a retained
instance that is not in-perimeter is refused at resolution time, and an
incompatible environment profile is omitted from its listing. The readiness
report counts all three classes as `incompatible_configured` in both modes.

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
- [x] The page reports a factual `incompatible_configured` count for each configured-instance class (connector instances, model backends, environment profiles) in both modes, as aggregate integers with no ids, names or configuration; an absent field renders as a zero count rather than a blank cell, and the retention policy is stated per class.
      <!-- behaviour: air-gap-ui-07 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::renders the incompatible configured counts and the retention policy, frontend/src/__tests__/AdminAirGapView.spec.ts::renders the counts unchanged while air-gap mode is off, frontend/src/__tests__/AdminAirGapView.spec.ts::renders zero counts when the payload omits incompatible_configured, backend/tests/unit/api/test_air_gap_readiness.py::test_counts_are_reported_per_instance_class -->
