---
id: feat-determination
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/determination.py
  - backend/src/farna/determination/models.py
  - backend/src/farna/determination/scanner.py
  - backend/src/farna/determination/inference.py
  - backend/src/farna/determination/draft.py
  - backend/src/farna/determination/review.py
  - backend/src/farna/determination/comparison.py
  - backend/src/farna/determination/rerun.py
  - frontend/src/views/DeterminationView.vue
  - frontend/src/components/determination/DeterminationScanPanel.vue
  - frontend/src/components/determination/DeterminationProposalPanel.vue
  - frontend/src/components/determination/DeterminationReviewPanel.vue
  - frontend/src/components/determination/DeterminationComparisonPanel.vue
  - frontend/src/components/determination/DeterminationComparisonProvenance.vue
  - frontend/src/components/determination/DeterminationRerunPanel.vue
  - frontend/src/components/determination/DeterminationRerunAttempt.vue
  - frontend/src/components/determination/DeterminationRerunSourceSummary.vue
  - frontend/src/components/determination/DeterminationEvidenceRefs.vue
  - frontend/src/components/determination/DeterminationEvidencePanel.vue
  - frontend/src/components/determination/DeterminationProvenanceTrail.vue
  - frontend/src/components/determination/evidencePresentation.ts
  - frontend/src/components/determination/confidencePresentation.ts
  - frontend/src/components/determination/comparisonPresentation.ts
  - frontend/src/components/determination/rerunPresentation.ts
  - frontend/src/composables/useDetermination.ts
  - frontend/src/router/index.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/api/test_determination_endpoint.py
  - backend/tests/unit/api/test_determination_error_handling.py
  - backend/tests/unit/api/test_determination_review.py
  - backend/tests/unit/api/test_determination_comparison.py
  - backend/tests/unit/api/test_determination_rerun.py
  - backend/tests/unit/determination/test_draft.py
  - backend/tests/unit/determination/test_inference.py
  - backend/tests/unit/determination/test_proposal_contract.py
  - backend/tests/unit/determination/test_review.py
  - backend/tests/unit/determination/test_scanner.py
  - backend/tests/unit/determination/test_comparison.py
  - backend/tests/unit/determination/test_rerun.py
  - frontend/src/__tests__/DeterminationView.spec.ts
  - frontend/src/__tests__/determination/DeterminationEvidence.spec.ts
  - frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts
  - frontend/src/__tests__/determination/DeterminationComparisonPanel.spec.ts
  - frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts
  - frontend/src/__tests__/determination/DeterminationPanels.spec.ts
  - frontend/src/__tests__/determination/useDetermination.spec.ts
bdd:
  - backend/tests/bdd/features/determination/determination.feature
delivery-tasks: []
depends-on:
  - feat-connectors
  - feat-core-evidence-store
status: covered
---

# Determination (`/determination`)

The read-only SDLC determination surface (`/determination`). It is
release-gated out of the alpha: the route is `unreleased` in the product
manifest until GA, so it appears under the PIPELINES sidebar group only when
developer mode is enabled and is never shown in a demo session. It sits behind
the `determination.scan` permission (operator floor). It samples
the organisation's connected sources, infers lifecycle findings from what it
observed, turns those findings into an editable pipeline proposal, and records
a reviewer's decision on that proposal. Nothing on this route activates a
proposal: producing or reviewing a proposal never creates a pipeline, enables a
trigger, or writes to a connected tool.

## Behaviors

- [x] The `/determination` route runs `GET /api/v1/determination` and renders every sampled source (connector type, resource, record count, connector id, error) and every inferred finding (category, finding, evidence, confidence, uncertainty) with a polite live loading region and a retryable error alert (`frontend/src/views/DeterminationView.vue`, `frontend/src/components/determination/DeterminationScanPanel.vue`).
      <!-- behaviour: determination-01 | tests: backend/tests/unit/api/test_determination_endpoint.py::test_returns_200_with_scan_results, frontend/src/__tests__/DeterminationView.spec.ts::runs determination and renders the sampled sources and findings, frontend/src/__tests__/DeterminationView.spec.ts::re-runs the scan from the error panel retry -->
- [x] Generate draft calls `POST /api/v1/determination/draft` and renders the returned `alpha.determination-proposal.v1` `ProposalContract`: contract version, attempt status, overall confidence, review state, the uncertainty list, observed facts, derived elements, unresolved assumptions, unavailable evidence, provenance references and the attempt source inventory; every fact, derived element and assumption lists its own evidence references (`frontend/src/components/determination/DeterminationProposalPanel.vue`, `frontend/src/components/determination/DeterminationEvidenceRefs.vue`).
      <!-- behaviour: determination-02 | tests: backend/tests/unit/api/test_determination_endpoint.py::test_returns_200_with_draft_graph -->
- [x] The review panel records `approve`, `reject` or `needs_review` through `POST /api/v1/determination/review`; a reject is refused client-side while the reason is blank, and a refused decision surfaces the server's 422 ProblemDetail detail verbatim in an assertive live region (`frontend/src/components/determination/DeterminationReviewPanel.vue`, `frontend/src/composables/useDetermination.ts`).
      <!-- behaviour: determination-03 | tests: backend/tests/unit/api/test_determination_review.py::test_needs_review_is_recorded, backend/tests/unit/api/test_determination_review.py::test_reject_with_reason_is_recorded, frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::refuses a reject without a reason and then emits it with the reason, frontend/src/__tests__/DeterminationView.spec.ts::refuses a reject with no reason and surfaces the server detail when one is refused -->
- [x] Approval is blocked while any low or unknown-confidence unresolved assumption is unacknowledged: each blocking assumption renders an acknowledgement checkbox, the approve control stays disabled until all are acknowledged, and the remaining count is announced politely (`frontend/src/components/determination/DeterminationReviewPanel.vue`).
      <!-- behaviour: determination-04 | tests: frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::blocks approve until all blocking assumptions are acknowledged, frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::restores the approve block when an acknowledgement is removed again -->
- [x] Derived elements are correctable before submission: statement and confidence are editable in place, an element can be removed and restored, and only actual changes are sent as `corrected_derived_elements` alongside `removed_derived_element_ids`; a blank statement blocks every decision (`frontend/src/components/determination/DeterminationReviewPanel.vue`, `frontend/src/composables/useDetermination.ts`).
      <!-- behaviour: determination-05 | tests: frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::refuses every decision while a derived statement is blank, frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::sends a removed element by id until it is restored, frontend/src/__tests__/determination/DeterminationReviewPanel.spec.ts::sends a correction only when the value actually changed, frontend/src/__tests__/DeterminationView.spec.ts::sends only the derived-element corrections and removals the reviewer actually made -->
- [x] The backend refuses an approve while an unacknowledged low/unknown-confidence assumption remains (422), refuses an acknowledged id or corrected element that is not part of the proposal, revalidates corrections as a full `ProposalContract`, and pins `activation_status` to `not_activated` (`backend/src/farna/determination/review.py`).
      <!-- behaviour: determination-06 | tests: backend/tests/unit/determination/test_review.py::test_approve_blocked_by_unacknowledged_low_confidence_assumption, backend/tests/unit/determination/test_review.py::test_approve_blocked_by_unacknowledged_unknown_confidence_assumption, backend/tests/unit/determination/test_review.py::test_acknowledging_an_unknown_assumption_is_refused, backend/tests/unit/determination/test_review.py::test_correction_of_an_observed_fact_is_refused, backend/tests/unit/determination/test_review.py::test_approve_sets_approved_and_stays_not_activated, backend/tests/unit/api/test_determination_review.py::test_approve_blocked_by_unacknowledged_assumption -->
- [x] The decision is recorded as one audit-chain event (`determination.proposal_review_decided`, resource type `determination_proposal`) carrying the decision, reason, acknowledged assumption ids, corrected/removed derived-element ids, `decided_at` and the actor; the route reuses the operator-scope `determination.scan` permission rather than adding a new key (`backend/src/farna/api/routes/determination.py`).
      <!-- behaviour: determination-07 | tests: backend/tests/unit/api/test_determination_review.py::test_approve_records_review_and_audit, backend/tests/unit/api/test_determination_review.py::test_viewer_returns_403 -->
- [x] A recorded decision shows `review_state`, the deciding actor, `decided_at` and an explicit not-activated statement; generating a new draft clears the previous result because the proposal id changed (`frontend/src/components/determination/DeterminationReviewPanel.vue`, `frontend/src/composables/useDetermination.ts`).
      <!-- behaviour: determination-08 | tests: frontend/src/__tests__/DeterminationView.spec.ts::clears a recorded decision when a new draft is generated, frontend/src/__tests__/determination/DeterminationPanels.spec.ts::renders a recorded decision -->
- [x] Each evidence reference is a per-element drill-down: a toggle (with `aria-expanded` / `aria-controls`) reveals the matching sampled source record from the attempt source inventory (connector type, resource, record count, status and error) without leaving the element, cross-links to that source row with a "Locate source record" control that highlights and scrolls to it, and an unmatched `source_id` says so explicitly instead of rendering nothing; each source row in the provenance trail's source inventory shows how many element-level evidence references cite it (`frontend/src/components/determination/DeterminationEvidenceRefs.vue`, `frontend/src/components/determination/DeterminationProposalPanel.vue`, `frontend/src/components/determination/DeterminationProvenanceTrail.vue`).
      <!-- behaviour: determination-09 | tests: frontend/src/__tests__/DeterminationView.spec.ts::drills an evidence reference into its sampled source record and cross-links the source row, frontend/src/__tests__/DeterminationView.spec.ts::states when an evidence reference cites a source absent from the inventory, frontend/src/__tests__/DeterminationView.spec.ts::surfaces a failed source record in the evidence drill-down, frontend/src/__tests__/DeterminationView.spec.ts::omits the cross-link count when no element cites an inventory source -->
- [x] Per-element evidence drill-down (FAR-2472): selecting an observed fact, derived element or unresolved assumption opens a modal panel naming the element kind, its statement, its confidence and (for an assumption) its own uncertainty, and listing every evidence reference with its reference id, source id, locator and provenance; an element with no references states that explicitly instead of showing an empty panel. The panel is a native modal dialog (focus-contained, accessible name, Escape and a Close button both dismiss it) and is keyed by element id, so removing or correcting one element never renumbers another's references (`frontend/src/components/determination/DeterminationEvidencePanel.vue`, `frontend/src/components/determination/DeterminationEvidenceRefs.vue`, `frontend/src/components/determination/evidencePresentation.ts`).
      <!-- behaviour: determination-10 | tests: frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::opens a well-supported observed element with its references and provenance, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::closes on Escape and on the Close button, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::states explicitly that an element has no supporting evidence, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::lists every reference of a multi-source element with its recorded provenance, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::shows a low-confidence element with its own uncertainty and marks it derived -->
- [x] The proposal carries a provenance trail for the proposal as a whole (FAR-2472): the determination attempt id and status, the contract version, the overall confidence and uncertainty, the proposal-level provenance references, the full source inventory (source id, connector type, resource, sample count, available/unavailable plus the connector error) and, once a review decision exists, the decision record (decision, deciding actor, decided_at) - with an explicit no-decision state before one is recorded (`frontend/src/components/determination/DeterminationProvenanceTrail.vue`).
      <!-- behaviour: determination-11 | tests: frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::states that no decision has been recorded yet, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::renders the decision record once a review decision exists -->
- [x] Observed and derived content are never collapsed (FAR-2472): every proposal element renders its kind badge (Observed / Derived / Unresolved assumption) and every evidence reference renders its own provenance badge, with observed, derived/inferred and unavailable styled distinctly; unavailable evidence stays a first-class section with its requested resource and reason. Locators, reasons and connector errors are rendered as text (never v-html) and a value that looks like a credential is replaced with an explicit withheld notice rather than displayed (`frontend/src/components/determination/evidencePresentation.ts`).
      <!-- behaviour: determination-12 | tests: frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::withholds credential-shaped values but keeps ordinary locators readable, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::marks every proposal element with its kind so an inference is never shown as observed, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::renders unavailable evidence as a first-class section with its reason and resource, frontend/src/__tests__/determination/DeterminationEvidence.spec.ts::withholds credential-shaped provenance locators and source errors -->
- [x] Migration comparison (FAR-2473): the `/determination` surface holds a generated draft as the current baseline in memory (its attempt id and proposal id shown, with clear and replace controls), compares it with the latest generated draft as the proposed target through `POST /api/v1/determination/compare`, and renders added, removed and changed nodes, edges and properties - each changed property naming the property plus both values - with each side's provenance kinds, evidence references, confidence and uncertainty. Current and proposed content carry distinct side badges; approval and automation changes are rendered only from the categories the response contains; structurally identical proposals show an explicit empty state; a failed comparison surfaces the 422 verbatim in an assertive live region and clears the previous result; and the panel states that comparing activates, publishes and mutates nothing (`frontend/src/components/determination/DeterminationComparisonPanel.vue`, `frontend/src/components/determination/DeterminationComparisonProvenance.vue`, `frontend/src/components/determination/comparisonPresentation.ts`, `frontend/src/composables/useDetermination.ts`, `backend/src/farna/determination/comparison.py`).
      <!-- behaviour: determination-13 | tests: backend/tests/unit/determination/test_comparison.py::test_identical_sides_produce_no_changes, backend/tests/unit/determination/test_comparison.py::test_added_node_is_reported_with_target_provenance, backend/tests/unit/determination/test_comparison.py::test_changed_node_names_the_property_and_both_values, backend/tests/unit/api/test_determination_comparison.py::test_compare_returns_the_structured_comparison, frontend/src/__tests__/determination/DeterminationComparisonPanel.spec.ts::states that comparing activates and mutates nothing, frontend/src/__tests__/determination/DeterminationComparisonPanel.spec.ts::shows the identical-inputs empty state and hides every change section, frontend/src/__tests__/determination/DeterminationComparisonPanel.spec.ts::renders only the approval and automation categories the response contains, frontend/src/__tests__/determination/DeterminationComparisonPanel.spec.ts::surfaces a failed compare in an assertive region and drops the previous result -->
- [x] Rerun determination (FAR-2474): `POST /api/v1/determination/rerun` sends the proposal on screen as the prior attempt plus the review panel's current corrections (corrected element edits and removed element ids, carried forward by prior element id) and renders the `RerunResult` - both attempts' id, proposal id, status, confidence, uncertainty, unavailable evidence and provenance; the per-inference classification as six distinct groups (retained, new, not_reproduced, removed, confidence_changed, evidence_changed) with counts and both sides' confidence and evidence references. Not reproduced is rendered quietly with an explicit statement that the unchanged inputs simply did not reproduce the inference - it is never styled or worded as removed, false or wrong - while removed is the only destructive styling and explains that the sampled inputs changed. Input changes render new sources, missing sources, newly available, newly unavailable and sample-count changes, with an explicit inputs-unchanged state when the set did not change. Carried-forward corrections render matched ids and every unmatched correction id with its reason. An incomplete result (completed_with_gaps, missing sources or a source that became unavailable) is a loud warning banner listing the returned reasons, never presented as authoritative; errors use aria-live=assertive and status uses aria-live=polite. The panel states that a rerun creates a new attempt and changes nothing - no activation, no publish, no mutation of the prior attempt (`frontend/src/components/determination/DeterminationRerunPanel.vue`, `frontend/src/components/determination/DeterminationRerunAttempt.vue`, `frontend/src/components/determination/DeterminationRerunSourceSummary.vue`, `frontend/src/components/determination/rerunPresentation.ts`, `frontend/src/composables/useDetermination.ts`, `backend/src/farna/determination/rerun.py`).
      <!-- behaviour: determination-14 | tests: backend/tests/unit/determination/test_rerun.py::test_rerun_returns_the_fresh_attempt_and_never_mutates_the_prior, backend/tests/unit/determination/test_rerun.py::test_unchanged_inputs_absent_element_is_not_reproduced, backend/tests/unit/determination/test_rerun.py::test_changed_sample_count_absent_element_is_removed, backend/tests/unit/determination/test_rerun.py::test_retained_new_confidence_and_evidence_changes_are_distinct, backend/tests/unit/api/test_determination_rerun.py::test_rerun_returns_a_new_attempt_and_retains_unchanged_elements, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::states that a rerun creates a new attempt and changes nothing, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::shows a loud incomplete banner with the returned reasons, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::renders each classification group from the returned changes, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::keeps not_reproduced and removed stylistically distinct, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::renders carried-forward corrections and surfaces unmatched ids, frontend/src/__tests__/determination/DeterminationRerunPanel.spec.ts::renders an explicit inputs-unchanged state rather than no input section -->

## Deferrals

- Proposal activation (creating or enabling a pipeline from an approved proposal) is deliberately out of scope: the contract and the review response pin `activation_status` to `not_activated`.

## QA History

- 2026-11-10: **Improve Architecture product-map walk** - wired `determination.feature` into the executing BDD suite for proposal review decisions (approval with acknowledged assumptions, reject requiring a non-empty reason, and approval blocked by unacknowledged low-confidence assumptions), proposal comparison, and determination rerun. Replaced `bdd: []` with the executing feature file citation, updated frontmatter `code:` and `unit-tests:` citations with the comparison and rerun modules, and aligned tracked behaviors with the shipped comparison (FAR-2473) and rerun (FAR-2474) surfaces.
