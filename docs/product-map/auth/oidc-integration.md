---
id: feat-core-oidc-integration
prd: 9.4
adr: []
code:
  - backend/src/farna/auth/oidc_verify.py
  - backend/src/farna/auth/sso.py
unit-tests:
  - backend/tests/unit/auth/test_oidc_verify.py
  - backend/tests/integration/auth/test_oidc_rls_resolution.py
bdd:
  - backend/tests/bdd/features/auth/sso_oidc.feature
  - backend/tests/bdd/steps/test_sso_oidc.py
depends-on:
  - feat-auth-jwt-auth
status: covered
---

# OIDC Integration

OpenID Connect upstream integration: discovery-document fetch, JWKS retrieval and
caching, and signature verification of the provider-issued `id_token`, wired into
the SSO callback flow (`feat-sso`).

## Behaviors

- [x] Provider `jwks_uri` is discovered from the OpenID Connect discovery document
      <!-- behaviour: oidc-integration-01 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_fetches_and_caches_jwks, backend/tests/unit/auth/test_oidc_verify.py::test_raises_on_missing_jwks_uri -->
- [x] JWKS is fetched over HTTPS and cached in-memory with a 1-hour TTL
      <!-- behaviour: oidc-integration-02 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_fetches_and_caches_jwks, backend/tests/unit/auth/test_oidc_verify.py::test_cache_expires_after_ttl -->
- [x] `id_token` JWT signature is verified against the matching JWK
      <!-- behaviour: oidc-integration-03 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_verify_valid_token, backend/tests/unit/auth/test_oidc_verify.py::test_fails_with_wrong_key -->
- [x] `iss` must match the provider issuer; `aud` must match the client id; `exp`
      must not be expired
      <!-- behaviour: oidc-integration-04 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_fails_on_wrong_issuer, backend/tests/unit/auth/test_oidc_verify.py::test_fails_on_wrong_audience, backend/tests/unit/auth/test_oidc_verify.py::test_fails_on_expired_token -->
- [x] `alg` is restricted to an allowlist (`none` is rejected); key-type / algorithm
      mismatches fail closed
      <!-- behaviour: oidc-integration-05 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_unsupported_alg_rejected, backend/tests/unit/auth/test_oidc_verify.py::test_fails_to_build_key_from_malformed_jwk -->
- [x] OIDC SSO callback exchanges the authorization code and issues a JWT pair
      (`feat-auth-jwt-auth`)
      <!-- behaviour: oidc-integration-06 | tests: backend/tests/unit/auth/test_oidc_verify.py::test_callback_calls_verify, backend/tests/bdd/features/auth/sso_oidc.feature -->

## Known Gaps

- **JWKS cache is in-memory per process** - no shared/distributed cache across
  workers; a rotated key set resolves within one TTL per worker.

## QA History

- 2026-12-09: **product-map review pass** - bound all six behaviours to their
  existing proving tests in `backend/tests/unit/auth/test_oidc_verify.py`
  (`test_fetches_and_caches_jwks`, `test_raises_on_missing_jwks_uri`,
  `test_cache_expires_after_ttl`, `test_verify_valid_token`,
  `test_fails_with_wrong_key`, the issuer/audience/expiry claim tests,
  `test_unsupported_alg_rejected`, `test_fails_to_build_key_from_malformed_jwk`,
  `test_callback_calls_verify`) plus the registered
  `auth/sso_oidc.feature` for the callback leg, so the entry moves from
  `partial` to derived `covered` and its six frozen baseline entries are removed.
  The in-memory JWKS cache gap above remains.

- 2026-09-21: **product-map review pass** - added
  `backend/tests/integration/auth/test_oidc_rls_resolution.py` (real-Postgres
  multi-org RLS regression for the per-provider OIDC surface, closing the
  `feat-sso` deferral). Proves the system leg resolves an OIDC provider owned by
  a non-first org via the real `farna_control_system` role, unknown slugs fail closed
  all-None (never RuntimeError→500), the app fallback resolves only the first
  org's provider inside a scoped transaction (FAR-1058 parity - the resolver now
  opens its own `session.begin()` when the caller has none), an unbound app
  session sees zero OIDC providers, and `GET /oidc/{provider}/login`
  307-redirects cross-org while an unknown slug is a 400 not a 500.

- 2026-08-25: **product-map review pass** - entry added to close the
  dangling `depends-on: feat-core-oidc-integration` edge in `auth/sso-provider-ui.md`.
  Behaviors re-verified against `auth/oidc_verify.py`, `sso_oidc.feature`, and unit
  tests. Status: covered.
