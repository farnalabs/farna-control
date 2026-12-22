---
id: feat-core-saml-integration
prd: 9.4
adr: []
code:
  - backend/src/farna/auth/saml_handler.py
  - backend/src/farna/auth/sso.py
unit-tests:
  - backend/tests/unit/auth/test_saml_parse_datetime.py
  - backend/tests/unit/auth/test_saml_audience_containment.py
  - backend/tests/unit/auth/test_sso.py
  - backend/tests/integration/auth/test_saml_per_org_regression.py
bdd:
  - backend/tests/bdd/features/auth/sso_saml.feature
  - backend/tests/bdd/steps/test_sso_saml.py
depends-on:
  - feat-auth-jwt-auth
status: covered
---

# SAML Integration

SAML 2.0 upstream integration via python3-saml: IdP metadata parsing,
`AuthnRequest` generation, and `SAMLResponse` parsing with full XML digital
signature verification, wired into the SSO ACS flow (`feat-sso`).

## Behaviors

- [x] `AuthnRequest` generation from the IdP metadata (optional SP signing)
      <!-- behaviour: saml-integration-01 | tests: backend/tests/unit/auth/test_sso.py::test_saml_auth_url_uses_metadata -->
- [x] `SAMLResponse` parsing with XML digital signature verification against the
      IdP X.509 certificate from metadata
      <!-- behaviour: saml-integration-02 | tests: backend/tests/integration/auth/test_keycloak_saml_real_http_flow.py::test_real_keycloak_saml_acs_flow -->
- [x] IdP metadata parsing via `OneLogin_Saml2_IdPMetadataParser`
      <!-- behaviour: saml-integration-03 | tests: backend/tests/unit/auth/test_sso.py::test_parses_sso_url_and_entity_id -->
- [x] SAML ACS flow validates the assertion, resolves the provider, and issues a
      JWT pair (`feat-auth-jwt-auth`)
      <!-- behaviour: saml-integration-04 | tests: backend/tests/bdd/features/auth/sso_saml.feature -->
- [x] Signed vs unsigned responses fail closed (no silent unsigned response accept)
      <!-- behaviour: saml-integration-05 | tests: backend/tests/unit/auth/test_saml_audience_containment.py::test_unsigned_response_rejected -->
- [x] An assertion that parses but fails validation (bad signature, expired
      conditions, missing or mismatched audience) surfaces a typed
      `SamlAuthError` and never authenticates
      <!-- behaviour: saml-integration-06 | tests: backend/tests/unit/auth/test_saml_audience_containment.py::test_mismatched_audience_rejected -->
- [x] Cross-org assertion reuse fails closed (FAR-1010): an assertion minted
      for one provider's entity ID, replayed at another provider's ACS, is
      rejected 401 ("SAML response validation failed" - python3-saml's own
      strict-mode audience check rejects the replayed assertion first) - on top of
      python3-saml's conditional audience/destination/recipient checks,
      `ModuloSamlAuth._enforce_audience_restriction` enforces audience
      containment itself (fail closed), and the Destination/Recipient
      validation derives from the real per-provider ACS URL rather than a
      hardcoded localhost (FAR-1011). Assertions are also validated against
      the per-provider entity ID recovered from the ACS URL path (RelayState is
      an integrity signal only, never the routing key)
      (`auth/saml_handler.py`, `test_saml_audience_containment`,
      `test_saml_per_org_regression`, `test_sso`)
      <!-- behaviour: saml-integration-07 | tests: backend/tests/unit/auth/test_saml_audience_containment.py::test_response_for_provider_a_rejected_at_provider_b, backend/tests/unit/auth/test_sso.py::test_response_for_provider_a_rejected_at_provider_b, backend/tests/integration/auth/test_saml_per_org_regression.py::test_org_a_assertion_rejected_at_org_b_acs -->
- [x] Per-organization provider isolation: metadata XML and the ACS surface
      are per-provider; an org's assertion is accepted only at the matching
      org's ACS (`test_saml_per_org_regression`)
      <!-- behaviour: saml-integration-08 | tests: backend/tests/integration/auth/test_saml_per_org_regression.py::test_per_provider_metadata_emits_each_orgs_own_entity_and_acs, backend/tests/integration/auth/test_saml_per_org_regression.py::test_org_a_assertion_rejected_at_org_b_acs -->

## Known Gaps

- **python3-saml is a PyPI dependency, not vendored** - declared as
  `python3-saml>=1.16.0` in `backend/pyproject.toml` and locked to 1.16.0 in
  `backend/uv.lock`; behavior is verified against that locked version in the
  BDD suite.

## QA History

- 2026-12-20: **Improve Architecture product-map walk**: wrote the missing proof
  for the signed-vs-unsigned fail-closed behaviour (`saml-integration-05`) - a
  new `test_unsigned_response_rejected` unit test drives the real SAML
  handler's `process_response` with a real IdP certificate in the metadata
  and NO signature stub, asserting python3-saml's real signature validation
  refuses the unsigned response with `SamlAuthError` (the same meeting the
  stubbed-signature path accepts). The entry is now fully bound and its derived
  status is `covered`; the signed-vs-unsigned baseline entry is cleared.

- 2026-12-14: **Improve Architecture product-map walk**: bound seven of the eight
  ticked behaviours to their proving tests and cleared their shrink-only
  baseline entries. AuthnRequest generation, IdP metadata parsing, the ACS
  JWT-pair flow, the typed `SamlAuthError` on validation failure, and the
  cross-org / per-provider isolation behaviours now cite the unit, integration
  and BDD artefacts that exercise them (the real Keycloak round-trip test is the
  proof for XML digital signature verification). Narrowed `saml-integration-06`
  to the typed-`SamlAuthError` clause the bound test proves: the ACS route now
  renders browser-facing failures as a 303 login redirect (FAR-1791/1794), so
  the stale route-level "401/500" claim was removed. Left `saml-integration-05`
  (signed vs unsigned fail closed) unbound: no test asserts unsigned-response
  rejection, so it remains frozen in the baseline.

- 2026-10-03: **Improve Architecture product-map walk** – closed the
  `feat-core-saml-integration` tracker lag left by FAR-1010 (cross-org
  assertion audience containment) and FAR-1011 (per-provider
  Destination/Recipient pinning): the manifest `feat-sso` registry carried
  the shipped "replayed to org B's ACS is rejected" behavior, but the
  human-readable graph entry for the implementing surface
  (`auth/saml_handler.py`) had no behavior line and cited only the
  datetime-parser unit suite. Added the checked behaviors - the fail-closed
  `_enforce_audience_restriction` containment on top of python3-saml's
  conditional checks, the real-ACS-URL Destination/Recipient pinning, and the
  per-provider ACS isolation - plus the `test_saml_audience_containment.py`,
  `test_saml_per_org_regression.py` and `test_sso.py` citations.
  `_ORPHANED_BDD_FEATURES` stays empty.

- 2026-08-25: **product-map review pass** - entry added to close the
  dangling `depends-on: feat-core-saml-integration` edge in `auth/sso-provider-ui.md`.
  Behaviors re-verified against `auth/saml_handler.py`, `sso_saml.feature`, and unit
  tests. Status: covered.
