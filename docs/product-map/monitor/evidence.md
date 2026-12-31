---
id: feat-evidence
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/evidence.py
  - backend/src/farna/api/routes/compliance.py
  - backend/src/farna/core/evidence_redaction.py
  - backend/src/farna/credential_redaction.py
  - backend/src/farna/capture/contract.py
  - backend/src/farna/capture/redaction.py
  - backend/src/farna/compliance/evidence_index.py
  - backend/src/farna/compliance/pack.py
  - backend/src/farna/core/evidence_pack/build.py
  - backend/src/farna/core/evidence_pack/manifest.py
  - backend/src/farna/core/evidence_pack/redaction.py
  - backend/src/farna/core/evidence_pack/excluded_fields.py
  - backend/src/farna/core/evidence_pack/verify.py
  - backend/src/farna/core/evidence_pack/run_record.py
  - backend/src/farna/core/redaction_vocabulary.py
  - backend/src/farna/cli/evidence.py
  - backend/src/farna/api/routes/audit.py
  - scripts/verify_evidence_pack.py
  - backend/src/farna/db/crud/observation_capture.py
  - backend/src/farna/db/models/evidence_redaction_rule.py
  - backend/src/farna/db/models/observation_capture.py
  - backend/src/farna/db/migrations/versions/0350_baseline_schema.py
  - backend/src/farna/db/migrations/versions/0383_observation_captures.py
  - backend/src/farna/db/migrations/versions/0404_observation_capture_redaction.py
  - frontend/src/views/EvidenceView.vue
  - frontend/src/views/ComplianceEvidenceIndexView.vue
  - frontend/src/views/AdminEvidenceRedactionView.vue
unit-tests:
  - backend/tests/unit/api/test_evidence_routes.py
  - backend/tests/unit/api/test_compliance_endpoint.py
  - backend/tests/unit/core/evidence/test_evidence_redaction.py
  - backend/tests/unit/core/test_capture_allowlist.py
  - backend/tests/unit/core/test_credential_redaction.py
  - backend/tests/unit/core/evidence_pack/test_evidence_pack_credential_scrub.py
  - backend/tests/unit/core/evidence_pack/test_evidence_pack_redaction.py
  - backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py
  - backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py
  - backend/tests/unit/core/evidence_pack/test_run_record_route_helper.py
  - backend/tests/unit/api/test_audit_evidence_pack_route.py
  - backend/tests/unit/api/test_audit_evidence_pack_redaction_route.py
  - backend/tests/unit/scripts/test_verify_evidence_pack_parity.py
  - backend/tests/integration/test_evidence_pack_redaction_e2e.py
  - backend/tests/unit/db/test_observation_capture.py
  - backend/tests/unit/compliance/test_evidence_index.py
  - backend/tests/integration/test_compliance_evidence_index.py
  - backend/tests/integration/test_observation_capture.py
  - backend/tests/architecture/test_observation_raw_store.py
  - frontend/src/__tests__/EvidenceView.spec.ts
  - frontend/src/__tests__/ComplianceEvidenceIndexView.spec.ts
  - frontend/src/__tests__/AdminEvidenceRedactionView.spec.ts
depends-on:
  - feat-core-evidence-store
status: partial
---

# Evidence Dashboard, Compliance Index & Redaction Boundary

The read-only `/evidence` dashboard (FAR-944 chunk 9b) over the core evidence
fact store, with a SERVER-SIDE field-level redaction boundary: a caller's role
resolves a rule from `evidence_redaction_rules` (most-specific-wins by
`key_pattern`, else the `*` catch-all for that role, else the built-in
fail-closed default) and the covered evidence-value keys are replaced with the
`[REDACTED]` sentinel before the payload is serialized. Redaction is name-based
(a class covers a fixed set of JSON key NAMES), not a default-deny allowlist.
The `/evidence` route renders under the RUNS sidebar group, and the
`/admin/evidence-redaction` editor under the ADMINISTRATION sidebar group lets
an admin maintain the rules the boundary consults.

The same feature owns the per-instance **compliance evidence index** (FAR-2036):
`/admin/compliance/evidence-index` renders pack metadata, framework coverage and
one entry per artifact type the instance produces, keyed to the mapping rows the
artifact satisfies, with the deprecated `/admin/evidence` URL kept as a
compatibility alias to the same view.

## Behaviors

- [x] `GET /api/v1/evidence` lists a run's evidence rows (required `run_id` UUID;
      optional `node_id` and `key` filters) scoped to the caller's organization
      through RLS, with the field-level redaction boundary applied server-side
      before serialization; permitted fields (`key`,
      `subject_type`/`subject_id`, `observed_at`, timestamps, pass/fail
      outcomes) survive unredacted
      <!-- behaviour: evidence-01 | tests: none -->
- [x] `GET /api/v1/evidence/{evidence_id}` returns a single org-scoped evidence
      row with the same server-side redaction applied and 404s an id absent for
      the org
      <!-- behaviour: evidence-02 | tests: none -->
- [x] Redaction rules are readable and editable by org admins only:
      `GET /api/v1/evidence/redaction-rules` lists the org's rules and
      `PUT /api/v1/evidence/redaction-rules` upserts one by
      `(key_pattern, role, redacted_fields)`, gated by
      `evidence.redaction.manage` (admin) via `require_system_or_org_admin`,
      with unknown redaction classes rejected 422 (a rule can never be a silent
      no-op); writes are audited (`evidence_redaction_rule_upserted`)
      <!-- behaviour: evidence-03 | tests: none -->
- [x] The baseline schema migration creates `evidence_redaction_rules`
      (OrgScoped + soft-delete, `UNIQUE (organisation_id, key_pattern, role)`,
      role CHECK in admin/operator/viewer), the baseline RLS migration applies
      the four-step RLS pattern,
      and the seed data migration creates the mandatory catch-all row `key_pattern='*'` / `role='viewer'` /
      `redacted_fields='{sensitive_output, internal_metadata}'` for every
      existing organization
      <!-- behaviour: evidence-04 | tests: none -->
- [x] The `/evidence` route renders under the RUNS sidebar group;
      `EvidenceView.vue` fetches the already-redacted payload and renders it
      as-is with NO client-side redaction or conditional field hiding, with
      i18n-backed strings and `role=status`/`aria-live` status regions
      <!-- behaviour: evidence-05 | tests: none -->
- [x] The `/admin/evidence-redaction` route (ADMINISTRATION sidebar group, admin role)
      renders `AdminEvidenceRedactionView.vue`, which lists the org's rules and
      creates or edits them through the same
      `PUT /api/v1/evidence/redaction-rules` upsert keyed on
      `(key_pattern, role)`: a create needs an unused pair and at least one
      redacted class, both rejected inline before any request; an edit keeps
      `key_pattern` and `role` fixed and changes only `redacted_fields`; and
      there is no delete control (the API has no delete endpoint either). The
      class checkboxes are limited to the backend `REDACTION_CLASS_FIELDS`
      vocabulary, the seeded `*` / `viewer` catch-all is marked mandatory (with
      a warning when it is absent), and the page configures the SERVER boundary
      only - it never redacts or hides evidence values in the client
      <!-- behaviour: evidence-06 | tests: none -->
- [x] `GET /api/v1/compliance/evidence-index` returns the organization's
      per-instance evidence index, gated by `compliance.evidence_index.read`,
      scoped to the caller's organization from the authenticated principal
      (never a query parameter) through RLS, and optionally scoped to an audit
      period with the half-open `from`/`to` parameters (a start after the end is
      rejected 422; no period means the organization's full history, recorded as
      null `period_from`/`period_to`). On Postgres the transaction carries a
      30s transaction-local `statement_timeout` and a timeout is answered 503
      with an audit-period remedy, not a pinned connection. Each artifact type
      the instance produces is returned with its status/provenance/record
      count/location; an absent type is returned as `absent` and named in
      `missing_artifact_types`, customer-owned record types are deliberately
      omitted, and `pack_version`/`pack_content_hash` pin which pack produced
      the index
      <!-- behaviour: evidence-07 | tests: none -->
- [x] The canonical `/admin/compliance/evidence-index` route renders
      `ComplianceEvidenceIndexView.vue`, with the deprecated `/admin/evidence`
      route kept as a compatibility alias to that same view. The page shows pack
      metadata, framework coverage, present/absent/customer-supplied artifact
      status, identifiers/locations/provenance/mapping row IDs, missing artifact
      warnings and the human-only lower-bound warning; a pipeline-snapshot
      identifier renders as a concise label plus a link to that exact version
      and the raw identifier behind a details disclosure with a copy action,
      while every other identifier stays verbatim
      <!-- behaviour: evidence-08 | tests: none -->
- [x] Beta observation capture is metadata and configuration only (OBS-01):
      `farna.capture.contract` publishes a closed allowlist schema (every
      object rejects additional properties) for configuration snapshots,
      governance events, tool-call and model-call metadata, approvals and
      policy decisions, and rejects raw-reasoning, memory and private-state
      field names with a named scope error before any durable write.
      `observation_captures` (migration 0383) persists validated records keyed
      to the run, and run creation records the allowlisted configuration
      snapshot through the same capture boundary
      <!-- behaviour: evidence-09 | tests: backend/tests/unit/core/test_capture_allowlist.py::test_capture_allowlist_rejects_raw_reasoning_memory_and_private_state_fields, backend/tests/unit/db/test_observation_capture.py::test_seeded_run_persists_only_allowlisted_configuration_capture -->
- [x] Redaction runs before the durable writes of run input and error detail,
      node outputs and telemetry (including recovery markers), variant-batch
      state, HITL gate briefings and decision payloads, feedback records and
      correction state, guardrail compensation summaries, run classification
      records, evidence facts, capture rows, audit, run-event and error-event
      payloads, check results and evidence files; a seeded credential and an
      opaque credential under a credential key are absent from every durable
      record, operator view and signed evidence output after a real run
      <!-- behaviour: evidence-10 | tests: backend/tests/unit/db/test_observation_capture.py::test_redaction_runs_before_insert, backend/tests/unit/db/crud/test_run_node_outputs_repo.py::test_replace_scrubs_credentials_from_outputs_and_telemetry, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_approve_scrubs_credentials_from_persisted_decision_payload, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_create_gate_scrubs_credentials_from_context_and_config, backend/tests/unit/core/feedback_manager/test_feedback_manager.py::test_scrubs_credentials_from_rejected_output_and_reason, backend/tests/unit/core/feedback_manager/test_feedback_manager.py::test_get_or_create_scrubs_rejected_output_and_reason, backend/tests/unit/test_guardrail_correction_e2e.py::test_e2e_correction_state_scrubs_credentials_before_persistence, backend/tests/unit/test_guardrail_compensation.py::test_compensate_blocked_run_scrubs_credentials_from_summary, backend/tests/unit/pipeline_engine/test_run_classification.py::test_persist_classification_scrubs_credentials_from_payload, backend/tests/unit/db/test_evidence_first_producer.py::test_append_evidence_scrubs_credentials_from_value, backend/tests/integration/test_observation_capture.py::test_real_postgres_seeded_credential_is_absent_from_capture_audit_and_pack, backend/tests/integration/test_observation_capture.py::test_real_postgres_seeded_credential_absent_from_every_durable_record_after_real_run -->
- [x] A scrub failure writes only a tombstone capture payload and marks the
      capture degraded; the failed value is absent from the capture row
      <!-- behaviour: evidence-11 | tests: backend/tests/unit/db/test_observation_capture.py::test_scrub_failure_writes_tombstone_and_marks_capture_degraded, backend/tests/integration/test_observation_capture.py::test_real_postgres_scrub_failure_writes_tombstone_and_no_raw_row -->
- [x] A signed evidence pack over redacted-derived artefacts carries a signed
      `exclusion_manifest` enumerating the redacted fields and the run-record
      omission inventory (`redacted_fields`, `excluded_fields`,
      `redacted_event_count` and the completeness-boundary `note`), where
      `excluded_fields` is derived from the Run schema (every run column the run
      record does not export plus the legacy raw-output/telemetry columns and
      run-IO projection fields, using real names such as `input_payload`,
      `outputs_json`, `node_telemetry_json`, `fixture_map` and `node_labels`);
      offline verification using only the artefact and the published key checks
      the manifest shape (a non-string list item is unchecked, never a crash),
      re-verifies the recomputed chain, and cross-checks the manifest for
      completeness against the redacted artefacts (rejecting unenumerated
      redacted fields, claimed-but-absent redacted fields,
      redaction-vocabulary fields left unredacted, an unenumerated excluded
      inventory field, a declared excluded field present at the top level of the
      run record, a never-exported data field outside the `binding_snapshot`
      user-configuration subtree (in any audit-event payload or in the run
      record; that subtree is exempt from the any-depth scan because its
      `binding_config` carries user-supplied model parameters), event-count
      mismatches and disagreement with the signed redaction descriptor), fails
      on tamper, surfaces the redaction note and the
      exclusion boundary in human and JSON output, and never claims completeness
      beyond the manifest. The standalone verifier implements the same checks
      and output.
      <!-- behaviour: evidence-13 | tests: backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py::test_valid_pack_verifies_offline_with_the_published_key, backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py::test_tampered_pack_fails_offline_verification, backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py::test_manifest_enumerates_redacted_and_excluded_fields, backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py::test_verifier_surfaces_the_redaction_note_and_completeness_boundary, backend/tests/unit/scripts/test_verify_evidence_pack_parity.py::test_standalone_verifier_matches_platform, backend/tests/integration/test_evidence_pack_redaction_e2e.py::test_redacted_pack_verifies_offline_and_hides_secrets -->
- [x] OBS-07 capture-degraded evidence pack: a run whose scrub failed is marked
      `capture_degraded` in the signed `run-record.json` and the signed manifest
      (`capture_degraded` plus a degraded note stating the record is not
      complete), a redacted pack's signed `exclusion_manifest` additionally
      notes `capture_degraded`, the degraded capture count and affected classes
      with a `degraded_note` while keeping the base completeness-boundary
      `note` unchanged; both the platform offline verifier and the standalone
      verifier return the manifest's capture-degraded marker and note on their
      result (including JSON) and CLI output, pinned by a degraded parity
      fixture, and a clean pack omits those fields. The marker is derived from
      the existing `observation_captures.capture_degraded` state, never a
      parallel column; the surface assertions check the degraded marker and
      qualifier are present on degraded records and absent on clean controls
      rather than asserting a non-existent field.
      <!-- behaviour: evidence-14 | tests: backend/tests/unit/core/evidence_pack/test_evidence_pack_exclusion_manifest.py::test_capture_degraded_pack_notes_the_degraded_state_and_never_labels_complete, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_capture_degraded_record_carries_the_marker_and_never_claims_complete, backend/tests/unit/api/test_audit_evidence_pack_route.py::test_default_pack_marks_the_run_record_capture_degraded_and_never_complete, backend/tests/unit/api/test_audit_evidence_pack_route.py::test_redacted_pack_notes_the_degraded_state_in_the_exclusion_manifest, backend/tests/unit/scripts/test_verify_evidence_pack_parity.py::test_standalone_text_and_json_surface_capture_degraded_like_platform -->
- [x] OBS-06 Beta absence guard: no raw observation or capture store exists in
      Beta. The architecture gate detects declared raw-store names/tables from
      the shared forbidden-field and sensitive-output redaction vocabularies
      (not only names carrying a literal raw token) and raw-content columns on
      any model, table or migration, and fails closed if a future raw store is
      introduced without a registered admin break-glass permission key (never a
      redacted operator-view key, including a cross-area operator-view key
      whether literal or imported) and every gated read handler calls that
      permission gate with required reason and time-bound parameters passed to
      its audit call
      <!-- behaviour: evidence-12 | tests: backend/tests/architecture/test_observation_raw_store.py::test_beta_has_no_raw_observation_store, backend/tests/architecture/test_observation_raw_store.py::test_future_raw_store_declares_separate_break_glass_contract, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_without_break_glass_controls_fails_closed, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_with_unrelated_audited_function_is_not_a_read_handler, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_reusing_redacted_operator_view_key_fails_closed, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_reusing_cross_area_operator_view_key_fails_closed, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_break_glass_key_must_gate_a_route, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_detector_catches_raw_columns_on_observation_models, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_detector_catches_forbidden_vocabulary_store_and_column_names, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_detector_catches_raw_output_column_on_non_observation_model, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_detector_catches_raw_output_column_added_by_migration, backend/tests/architecture/test_observation_raw_store.py::test_raw_store_detector_ignores_legitimate_non_raw_names -->

## OBS-06 conditional contract

A raw capture store is not part of Beta. This feature introduces no raw
reasoning, memory, transcript, private runtime state or unredacted observation
store. If a raw store is introduced in v1 or later, the raw store and its
controls must land in the same major change. Its reads must use a separate
break-glass permission key in the admin role, never the redacted operator-view
key; require and record a reason and time bound for every read; and emit one
audit event per read. The architecture gate in
`backend/tests/architecture/test_observation_raw_store.py` is the Beta absence
check and a structural precondition check for that future contract: it detects
declared raw-store names, tables and raw-content columns on any model, table or
migration (including raw-content vocabulary names that omit a literal raw
token), and fails closed unless the related code carries a registered admin
break-glass key that every gated read handler calls as its permission gate,
with required reason and time-bound parameters whose values pass to an
audit-emission call. It is a naming and structure check, not proof of runtime
enforcement; a future raw-store change must also add unit and integration tests
proving each read records reason and time bound and emits an audit event. The
gate does not create a raw store or imply that one exists.

## Redaction rule editor

The editor is the human surface over the `GET`/`PUT`
`/api/v1/evidence/redaction-rules` endpoints. Because the `PUT` is an upsert,
the page is careful about identity:

- **Create** requires a `(key_pattern, role)` pair that is not already listed
  and at least one redacted class. The page rejects both problems inline, so a
  new rule cannot silently overwrite an existing pair's classes, and a
  zero-class rule cannot silently turn redaction off for every key it matches.
- **Edit** changes only `redacted_fields`. The `key_pattern` and `role` inputs
  are disabled while editing, and the page has no delete: changing a rule's
  identity means creating a new rule and keeping the old one.
- The seeded catch-all (`key_pattern='*'`, `role='viewer'`) is badged as
  mandatory, and the page warns when that row is missing. The badge does not
  make it global: rules match per role, so the catch-all is the viewer
  fallback; other untrusted roles with no rule of their own fall back to the
  built-in default (both classes redacted), while `admin` and `operator` are
  trusted and see unredacted evidence when no rule targets them.
- The class vocabulary is the backend's `REDACTION_CLASS_FIELDS`
  (`sensitive_output`, `internal_metadata`). An unrecognized stored class stays
  visible so it can be removed, and an unrecognized stored role is shown
  read-only with Save disabled.
- The page never redacts or hides evidence values itself; it only configures
  the server-side boundary.

## Known Gaps

- There is no delete endpoint or delete control for a redaction rule, so a
  retired rule stays in the list. The editor can change its classes, and the
  upsert restores a soft-deleted rule in place, but neither surface deletes
  one.
- Risk/Assessment (sub-scope B, FAR-941) is tracked by a separate ticket and is
  not part of this entry; the decision-record NULL-duplicate grouping
  (acceptance criteria 12-14) belongs to the decision-record read path and is
  not implemented here.
- There is no raw capture store in Beta, so the v1-conditional break-glass read
  path is deliberately not implemented. It must be implemented with the raw
  store, in the same major change, if that store is ever approved. The
  architecture gate detects raw-store naming (including shared
  forbidden-field/redaction vocabulary names) and raw-content columns on any
  model, table or migration as structural preconditions; it cannot prove
  runtime enforcement, so a future raw-store change must also add unit and
  integration tests for each read.
- `frontend/src/views/EvidenceIndexView.vue` is a superseded view: the
  `/admin/evidence` URL now renders `ComplianceEvidenceIndexView.vue` and no
  router entry mounts the old component, but it and its
  `frontend/src/__tests__/evidence-index.spec.ts` remain in the tree. It is not
  part of the shipped surface and carries no product-map element inventory.

## QA History

- 2026-10-28: **Improve Architecture product-map walk** (first pass on this
  entry). Fixed MINOR (product-map completeness): the `/evidence` page shipped
  six static testids (`evidence-run-id`, `evidence-node-id`, `evidence-key`,
  `evidence-load`, `evidence-loading`, `evidence-count`) plus the shared
  `ErrorAlert` retry, but the manifest had **no `elements` inventory for the
  route at all** - so the page's whole testable surface was invisible to
  Assistant's `search_documentation` indexer and to `/api/v1/manifest`. The
  blind spot was structural: `OWNED_PAGES` in
  `backend/tests/architecture/test_product_map_consistency.py` (the map that
  drives both the reverse-testid-coverage guard and the phantom-element guard)
  omitted `/evidence`, so `test_mapped_route_elements_cover_owning_view_testids`
  proved nothing about the page even though its docstring claims to cover
  "every whole-page view component". Registered the inventory and added
  `/evidence` to `OWNED_PAGES`, so a future testid on the page must be
  documented or CI fails. Also added the shipped
  `frontend/src/__tests__/EvidenceView.spec.ts` (18 specs covering the load
  form, blank-run-id rejection, no-fetch-on-mount, auto-load from query params,
  redacted-value rendering, loading/empty/error states, retry, and
  circular/undefined value formatting) to the frontmatter - it existed but was
  not listed. Verified the rest of the entry against the code: the list/detail
  reads are org-scoped and redacted server-side, the rule upsert is
  admin-gated and audited, the baseline schema + org creation both seed the
  `*`/viewer catch-all, and the editor's create/edit guards match the
  documented contract. No behavior change.

- 2026-10-28: **Improve Architecture product-map walk** (second pass on this
  entry, compliance evidence index). Fixed MINOR (product-map completeness +
  stale inventory): the compliance index view shipped two focusable scroll
  regions (`compliance-evidence-index-coverage-scroll`,
  `compliance-evidence-index-artifacts-scroll`) and the shared
  `error-alert-retry` (the load error passes `:on-retry`), but none were in the
  manifest `elements` inventory, and `/admin/compliance/evidence-index` was
  absent from `OWNED_PAGES` in
  `backend/tests/architecture/test_product_map_consistency.py` - so
  `test_mapped_route_elements_cover_owning_view_testids` never checked the
  page's static testids and a future control could ship invisible to
  `/api/v1/manifest` and Assistant's docs indexer. Registered the three
  elements and added the route to `OWNED_PAGES`. Also fixed the deprecated
  `/admin/evidence` inventory: it still listed `EvidenceIndexView.vue` testids
  (`evidence-index-page`, `page-header-right`, `evidence-index-refresh`,
  `evidence-index-loading`) although that URL has rendered
  `ComplianceEvidenceIndexView.vue` since the canonical route shipped - a
  phantom surface the guard could not see because the alias was not in
  `OWNED_PAGES`. Dropped the stale block; the canonical route owns the
  inventory. Verified the tracker against the code: the route is gated by
  `compliance.evidence_index.read`, org comes from the principal through RLS,
  `from`/`to` are half-open with a 422 on an inverted period, the Postgres
  statement timeout is transaction-local, customer-owned record types are
  omitted by design, and the alias resolves to the same view. No behavior
  change.
