---
id: feat-core-secrets-backend
prd: N/A
adr: []
code:
  - backend/src/farna/core/secrets_backend/__init__.py
  - backend/src/farna/core/secrets_backend/fernet.py
  - backend/src/farna/core/secrets_backend/openbao.py
  - backend/src/farna/core/secrets_backend/vault.py
  - backend/src/farna/core/secrets_backend/aws.py
  - backend/src/farna/core/fernet_rotation.py
unit-tests:
  - backend/tests/unit/secrets_backend/test_factory.py
  - backend/tests/unit/secrets_backend/test_fernet_backend.py
  - backend/tests/unit/secrets_backend/test_openbao_backend.py
  - backend/tests/unit/secrets_backend/test_vault_backend.py
  - backend/tests/unit/secrets_backend/test_aws_backend.py
  - backend/tests/unit/secrets_backend/test_run_sync.py
  - backend/tests/unit/core/test_fernet_rotation.py
bdd:
  - backend/tests/bdd/features/infra/secrets_backend.feature
depends-on: []
status: covered
---

# Secrets Backend

The pluggable at-rest secret store for external credential material. The
current production writers through it are model-backend API keys
(`api/routes/model_backends.py`) and the organization secret vault
(`api/mcp_server.py`); the connector hub *prefers* this backend on read and
falls back to the connector row's own ciphertext column. Notification-endpoint
and OTel export keys are written direct-Fernet into their own columns and are
re-wrapped by ``fernet_rotation.py`` - they are not routed through the
pluggable store. The ``SecretsBackend`` ABC exposes async ``get_secret`` /
``set_secret``
/ ``delete_secret``; the factory selects ``fernet`` (default, Fernet-encrypted
rows in the ``secrets`` table), ``openbao`` (OpenBao, Vault-API compatible KV v2
with per-organisation path scoping), ``vault`` (HashiCorp Vault) or ``aws``
(Secrets Manager). External backends are available on every tier - there is no
entitlement gate on them (FAR-2100 retired the `external_secrets` flag that
could never fire), and no license state changes which backend the factory
builds (FAR-2059 / FAR-2060). Farna Control never bundles or embeds a Vault or
OpenBao server; the licensing rationale (OpenBao MPL-2.0 vs Vault BUSL-1.1) is
recorded in `docs/security/secret-management.md`.
``fernet_rotation.py``
re-encrypts every encrypted store to a new key with an ``old_key`` fallback for
no-downtime rotation. Infra-only surface - no UI route, so it is tracked here
rather than in the manifest registry.

## Behaviors

- [x] ``SecretsBackend`` ABC with async ``get_secret`` / ``set_secret`` /
      ``delete_secret`` and a ``KeyError`` contract for a missing key
      <!-- behaviour: secrets-backend-01 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_unknown_key_raises, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_operations_raise_without_session, backend/tests/unit/secrets_backend/test_fernet_backend_real_store.py::test_missing_key_raises_key_error -->
- [x] Secret keys are validated / normalized (non-empty string, stripped) -
      invalid keys raise ``ValueError``, never touch the store
      <!-- behaviour: secrets-backend-02 | tests: backend/tests/unit/secrets_backend/test_factory.py::test_validate_key_rejects_blank_keys, backend/tests/unit/secrets_backend/test_factory.py::test_validate_key_strips_whitespace, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_operations_reject_empty_key -->
- [x] Factory ``create_secrets_backend`` selects the backend from
      ``backend_name`` / ``FARNA_CONTROL_SECRETS_BACKEND`` (``fernet`` default,
      ``openbao``, ``vault``, ``aws``); unknown name → ``ValueError`` listing
      the choices
      <!-- behaviour: secrets-backend-03 | tests: backend/tests/unit/secrets_backend/test_factory.py::test_fernet_backend_created, backend/tests/unit/secrets_backend/test_factory.py::test_unknown_backend_raises_value_error, backend/tests/unit/secrets_backend/test_factory.py::test_env_var_selects_backend_when_no_backend_name, backend/tests/unit/secrets_backend/test_factory.py::test_explicit_backend_name_beats_env_var, backend/tests/unit/secrets_backend/test_factory.py::test_backend_name_normalized -->
- [x] External backends (``openbao`` / ``vault`` / ``aws``) are available on
      ALL tiers with no entitlement or license gate (FAR-2100): a configured
      backend is always constructed and is never silently downgraded to
      ``fernet`` on a license lapse (FAR-2059 / FAR-2060) - an unconfigured
      OpenBao or Vault backend fails hard in its own constructor instead
      <!-- behaviour: secrets-backend-04 | tests: backend/tests/unit/secrets_backend/test_factory.py::test_external_backend_created_by_name, backend/tests/unit/secrets_backend/test_factory.py::test_external_backend_constructed_regardless_of_fernet_key, backend/tests/unit/secrets_backend/test_factory.py::test_unconfigured_vault_backend_fails_hard_not_silently, backend/tests/unit/secrets_backend/test_factory.py::test_unconfigured_openbao_backend_fails_hard_not_silently, backend/tests/unit/secrets_backend/test_factory.py::test_external_secrets_flag_is_not_registered -->
- [x] ``fernet`` backend encrypts values with ``cryptography.fernet.Fernet``
      and persists them in the ``secrets`` table with an
      ``(organisation_id, key)`` scope
      <!-- behaviour: secrets-backend-05 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_creates_new_row_via_upsert, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_writes_with_current_key_after_rotation, backend/tests/unit/secrets_backend/test_fernet_backend_real_store.py::test_roundtrip_persists_encrypted_at_rest -->
- [x] ``fernet`` backend is RLS-aware - reads the organization id from the
      session (``app.organisation_id`` via ``current_setting``, falling back
      to ``session.info`` on non-Postgres backends) and scopes every row to
      that org; missing org context fails closed with an actionable error
      <!-- behaviour: secrets-backend-06 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_falls_back_to_session_info_on_non_postgres, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_no_rls_context_raises, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_wrong_org_raises_key_error, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_executes_delete_scoped_to_key_and_org, backend/tests/unit/secrets_backend/test_fernet_backend_real_store.py::test_cross_org_cannot_read_another_orgs_secret -->
- [x] ``set_secret`` upserts under ``(organisation_id, key)`` with a
      row-lock + TOCTOU retry (``IntegrityError`` → one retry, then re-raise)
      <!-- behaviour: secrets-backend-07 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_creates_new_row_via_upsert, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_updates_existing_row_via_upsert, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_integrity_error_retries_then_succeeds, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_integrity_error_exhausted_raises -->
- [x] ``get_secret`` retrieves and decrypts; a stored value the current key
      cannot decrypt is re-tried with an optional old key (no-downtime
      rotation) and fails with ``ValueError`` when no key matches
      <!-- behaviour: secrets-backend-08 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_returns_decrypted_value, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_old_key_fallback_decrypts, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_both_keys_fail_raises_value_error, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_corrupted_data_raises_value_error -->
- [x] Invalid Fernet keys surface a friendly config ``ValueError`` at
      construction, never an opaque ``binascii`` error
      <!-- behaviour: secrets-backend-09 | tests: backend/tests/unit/secrets_backend/test_fernet_backend.py::test_invalid_fernet_key_at_construction_raises, backend/tests/unit/secrets_backend/test_fernet_backend.py::test_invalid_old_key_at_construction_raises -->
- [x] ``openbao`` / ``vault`` / ``aws`` backends call out synchronously via
      ``run_sync`` (bounded thread-pool execution with a configurable timeout)
      <!-- behaviour: secrets-backend-10 | tests: backend/tests/unit/secrets_backend/test_run_sync.py::test_runs_in_worker_thread, backend/tests/unit/secrets_backend/test_run_sync.py::test_timeout_raises_timeout_error, backend/tests/unit/secrets_backend/test_run_sync.py::test_propagates_exception, backend/tests/unit/secrets_backend/test_vault_backend.py::test_client_failures_wrap_as_runtime_error_or_propagate_cancellation, backend/tests/unit/secrets_backend/test_openbao_backend.py::test_client_failures_wrap_as_runtime_error_or_propagate_cancellation, backend/tests/unit/secrets_backend/test_aws_backend.py::test_get_secret_timeout_wraps_as_runtime_error -->
- [x] Implementations never log or leak secret values in exceptions,
      tracebacks or span attributes
      <!-- behaviour: secrets-backend-11 | tests: backend/tests/unit/secrets_backend/test_fernet_backend_real_store.py::test_decrypted_values_never_leak_into_logs, backend/tests/unit/secrets_backend/test_fernet_backend_real_store.py::test_wrong_key_raises_value_error -->
- [x] ``fernet_rotation`` - no-downtime key rotation: ``decrypt_with_fallback``
      decays to the old key, ``re_encrypt_*`` re-wraps plaintext under the new
      key, and ``rotate_all_encrypted_data`` re-encrypts every encrypted store
      (secrets table, connector instances, model backends, notification
      endpoints, OTel config, checkpoints / checkpoint blobs / writes),
      returning per-store counts
      <!-- behaviour: secrets-backend-12 | tests: backend/tests/unit/core/test_fernet_rotation.py::test_falls_back_to_old_fernet_on_invalid_token, backend/tests/unit/core/test_fernet_rotation.py::test_re_encrypts_old_encrypted_data_with_new_key, backend/tests/unit/core/test_fernet_rotation.py::test_rotates_all_stores_and_aggregates -->

## Known Gaps

- **External backends are exercised against stubbed SDKs, not a live service.**
  ``openbao`` / ``vault`` / ``aws`` construction and calls are unit-tested with
  the vendor SDK patched out; there is no live-service integration test. All
  three backends are available on every tier - the ``external_secrets``
  entitlement was retired by FAR-2100, so no license state gates or downgrades
  the selected backend.
  ``secrets_backend.feature`` (added 2026-09-19) locks the Fernet store and the
  factory, including the no-downgrade invariant, end to end instead.

## QA History

- 2026-11-29: **Improve Architecture product-map walk** - bound all twelve
  previously unbound `feat-core-secrets-backend` behaviours (`secrets-backend-01`
  to `12`) to their existing proving tests. The ABC / KeyError contract binds to
  the Fernet backend and real-store suites; key validation, factory selection and
  the every-tier external-backend invariant bind to `test_factory.py`; Fernet
  encryption, tenant scoping, the org/RLS-resolution fallback, upsert/TOCTOU and
  the old-key decrypt fallback bind to `test_fernet_backend.py` and
  `test_fernet_backend_real_store.py`; the bounded-`run_sync` contract binds to
  `test_run_sync.py` plus the Vault/AWS timeout paths; the no-leak guarantee and
  rotation fallback/re-wrap bind to the real-store log guard and
  `test_fernet_rotation.py`. Corrected the stale Known Gap that claimed external
  backends require a paid plan - FAR-2100 retired that entitlement. The frontmatter
  `status` is now derived `covered` (was `partial`); the unbound-behaviours
  baseline shrank by twelve. No behavior change - graph accuracy only.

- 2026-10-10: **qa-iterate product-map pass** - corrected the summary scope: the
  pluggable backend's production writers are model-backend keys
  (`api/routes/model_backends.py`) and the org secret vault
  (`api/mcp_server.py`), with the connector hub preferring it on read and falling
  back to the connector row's ciphertext; notification-endpoint and OTel keys are
  written direct-Fernet and only re-wrapped by `fernet_rotation`. Status: covered.

- 2026-09-19: **product-map review pass** - closed the "No
  BDD feature files" gap. Registered ``backend/tests/bdd/features/infra/
  secrets_backend.feature`` into the executing BDD suite from
  ``steps/test_secrets_backend.py``, driving the REAL
  ``farna.core.secrets_backend`` seams network-free and DB-free - the
  ``FernetSecretsBackend`` persists/reads real rows in an in-memory aiosqlite
  engine (round-trip, in-place upsert, delete, whitespace-normalized keys),
  organization scoping via the real ``WHERE organisation_id = :oid`` SQL the
  backend emits (org A can read what org A wrote; org B gets ``KeyError``),
  ``validate_key`` / ``_read_org_id_from_session`` fail-closed rejections
  (blank key, no session, missing RLS context), real-key rotation fallback +
  alien/corrupt ciphertext ``ValueError``, and the real factory default /
  unknown-name / unlicensed-``vault``-fallback logic (forced exactly as the
  unit suite does). `_ORPHANED_BDD_FEATURES` stays empty. Status: covered.
- 2026-08-27: **product-map review pass** - entry added to
  close the feature-graph gap for a shipped infra-only surface consumed by the
  connector / model-backend / notification / OTel-export credential paths but
  invisible to the product map. Behaviors verified against
  ``core/secrets_backend/*``, ``core/fernet_rotation.py`` and the
  ``secrets_backend`` + ``fernet_rotation`` unit suites. Status: covered.
