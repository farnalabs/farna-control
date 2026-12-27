---
id: feat-core-rules-projection
prd: N/A
adr: []
code:
  - backend/src/farna/ports/rules_projection.py
  - backend/src/farna/adapters/rules_projection/__init__.py
  - backend/src/farna/adapters/rules_projection/reference_wire_fixtures.json
  - backend/src/farna/composition_root/rules_projection.py
  - backend/src/farna/reference_bindings.py
  - backend/src/farna/version_manifest/manifest.yaml
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py
  - backend/tests/unit/core/rules_projection/test_rules_projection.py
  - backend/tests/unit/composition_root/test_rules_projection.py
  - backend/tests/unit/test_version_manifest.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-conformance-kit
  - feat-core-detection-only
status: covered
---

# Workspace Rules Projection Port

The rules-projection port compiles bootstrapper-style rule sources (the
`.farna/resources/rules` and `.farna/resources/guidance` frontmatter layout)
into a read-only compiled rule artefact, pins its canonical digest, detects the
four named drift states (in sync, source changed, compiled stale, source
missing) and projects the compiled documents into workspace files. The Beta
binding `python-workspace-rules` supports the Python stack tuple
`python-uv-pytest` only and is recorded in the pinned version manifest with its
closed capability manifest and conformance proof. The TypeScript stack
projection is not claimed yet: its own fixture and single-seam swap cell remain
a separate v1 acceptance item, so the supported TypeScript stack tuple's proof
cell does not claim rules projection.

Projected rule files are reported, detection-only data. Every projected file
carries reported provenance naming the binding as author and the canonical
detection-only label, with a corresponding detection-only output record. Known credential value formats and sensitive-key assignments in rule source
(path, content or parsed frontmatter) or in a compiled artefact (content or
metadata) are refused: the operation fails closed with a named error naming
only the offending path, masked when the path itself is credential-shaped, and
never the credential value. Credential detection normalises encoded forms
(JSON/YAML escaped slashes, markdown punctuation escapes, repeated unicode or
backslash escapes, percent-encoding and HTML entities) and refuses plain-letter
values under plural sensitive keys, including comment-separated block values
and flow-collection entries, unless they are placeholders, benign
collections/identifiers, null/boolean markers or prose. Compiled rule targets are
confined to `AGENTS.md`, `.farna-rules/` and `.farna-guidance/`, and a document
id is validated before it can become a target path. Projecting rules leaves the out-of-process sandbox floor properties (baked policy
bundle identity, version and digest, policy application decisions, workspace
isolation fields and egress policy) unchanged.

## Behaviors

- [x] The rules-projection port declares a closed capability manifest and the Beta Python-stack binding passes full conformance fixture replay and registration, with the named binding recorded in the version manifest
      <!-- behaviour: rules-projection-01 | tests: backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_python_rules_projection_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_rules_projection_manifest_and_probe_are_closed_and_declare_python_stack, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_reference_wire_fixtures_declare_synthetic_provenance_and_cover_python_projection_operations, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_reference_wire_fixtures_replay_through_the_real_adapter, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_reference_wire_fixture_drift_fails_the_conformance_kit, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_version_manifest_names_beta_rules_projection_binding_and_records_conformance_proof, backend/tests/unit/composition_root/test_rules_projection.py::test_build_rules_projection_adapter_exposes_named_beta_binding_and_closed_manifest, backend/tests/unit/test_version_manifest.py::test_manifest_names_beta_proof_tracker_and_source_host_bindings, backend/tests/unit/test_version_manifest.py::test_manifest_requires_beta_proof_rules_projection_binding -->
- [x] The Beta projection supports only the Python stack; a TypeScript stack projection request is not accepted and is not claimed until v1 ships its fixture and single-seam swap cell
      <!-- behaviour: rules-projection-02 | tests: backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_typescript_stack_projection_is_refused_and_not_claimed, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_typescript_stack_projection_is_refused_with_named_error -->
- [x] Rule projection compiles, pins the compiled artefact digest and detects the four named drift states
      <!-- behaviour: rules-projection-03 | tests: backend/tests/unit/core/rules_projection/test_rules_projection.py::test_compile_pin_and_project_python_stack_rules_are_deterministic, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_detect_drift_names_all_four_states -->
- [x] A credential-shaped value in rule source is not accepted with a named error and is never projected
      <!-- behaviour: rules-projection-04 | tests: backend/tests/unit/core/rules_projection/test_rules_projection.py::test_credential_seeded_rule_source_is_refused_and_never_projected, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_credential_shaped_rule_source_path_is_refused_without_leaking_it, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_credential_in_non_document_rule_source_is_refused, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_credential_carrying_compiled_artefact_is_refused_by_projection_pin_and_drift, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_credential_in_compiled_artefact_metadata_is_refused_by_projection, backend/tests/unit/core/conformance_kit/test_rules_projection_conformance.py::test_credential_seeded_adapter_outputs_pass_redaction_check_and_a_leak_fails_the_kit -->
- [x] Projected rule files are reported detection-only data and projection leaves the out-of-process sandbox floor properties unchanged
      <!-- behaviour: rules-projection-05 | tests: backend/tests/unit/core/rules_projection/test_rules_projection.py::test_projected_rules_are_reported_detection_only_data, backend/tests/unit/core/rules_projection/test_rules_projection.py::test_projection_keeps_enforcement_boundary_properties_unchanged -->

## Known Gaps

- The Workspace rules surface (RULES-01 read-only compiled artefact and source, RULES-02 drift display, RULES-03 interface provenance labels) ships in feat-core-workspace-rules; production mint records the compiled artefact digest in the run binding snapshot rules_projection slot. The Beta binding uses synthetic reference fixtures only; no live parity is claimed for this low-risk port. The TypeScript stack projection fixture and its single-seam swap cell are v1 acceptance and are not claimed here.

## QA History

- 2026-12-22: Added the closed rules-projection capability port, the named Beta `python-workspace-rules` binding for the Python stack, synthetic reference conformance fixtures with replay and drift negative controls, the four named drift states, credential exclusion across rule source and compiled artefacts, detection-only reported projection output, sandbox floor property inspection and the version-manifest binding and capability proof.
- 2026-12-23: Hardened credential exclusion to normalise escaped, percent-encoded and HTML-entity credential forms in rule bodies, paths and error text, and to refuse plain-letter secret values under plural sensitive-key assignments in inline, comment-separated block and flow-collection forms while keeping benign plural prose, collections, identifiers and placeholders projectable.
- 2026-12-24: Referenced the shipped Workspace rules surface (feat-core-workspace-rules) and the run-snapshot compiled artefact digest; the Beta scope and conformance fixtures are unchanged.
