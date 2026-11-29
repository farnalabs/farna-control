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

## Behaviors

- [x] The page reports whether air-gap mode is enabled and links administrators to Runtime Config for the toggle.
      <!-- behaviour: air-gap-ui-01 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::reports the enabled state and every category with its available ids -->
- [x] The page reports all eight categories with available curated ids or an explicit gap reason, including a clear statement that the report is read-only and does not represent configured instances.
      <!-- behaviour: air-gap-ui-02 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::shows an explicit gap reason for a category with no in-perimeter entry -->
- [x] The page provides loading, retryable error, and empty states.
      <!-- behaviour: air-gap-ui-03 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::shows a retry that reloads after a failed read, frontend/src/__tests__/AdminAirGapView.spec.ts::renders an empty state when no categories are reported -->
- [x] The category report uses accessible table semantics and announces the current mode state without relying on colour alone.
      <!-- behaviour: air-gap-ui-04 | tests: frontend/src/__tests__/AdminAirGapView.spec.ts::reports the enabled state and every category with its available ids -->
