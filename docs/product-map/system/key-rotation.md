---
id: feat-key-rotation
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/admin_rotation.py
  - backend/src/farna/core/fernet_rotation.py
  - backend/src/farna/core/audit_coverage.py
  - backend/src/farna/api/dependencies.py
  - backend/src/farna/api/main.py
unit-tests:
  - backend/tests/unit/api/test_toctou_fixes.py
  - backend/tests/unit/api/test_break_glass_rotation_mint_deny.py
  - backend/tests/unit/api/test_break_glass_mint_deny.py
  - backend/tests/unit/core/test_fernet_rotation.py
  - backend/tests/integration/test_fernet_rotation_triggers_jsonb_set.py
  - backend/tests/integration/test_fernet_rotation_system_config.py
bdd: []
depends-on: [feat-core-secrets-backend]
status: covered
---

# Fernet Key Rotation

The system-administrator control plane for re-encrypting every Fernet-encrypted
store under a new `FERNET_KEY` without downtime. It is the operational half of
`feat-core-secrets-backend`: the core module re-wraps ciphertext, and this
surface starts, locks and reports a whole-instance rotation over
`/api/v1/admin/rotation`. It ships REST only, with no manifest route, no admin
screen and no MCP tool, so it is tracked here rather than in the manifest
`features:` registry. An operator follows `docs/security/secret-management.md`
(POST to start, poll the status endpoint until the result lands), which is the
documented key-rotation procedure.

## Behaviors

- [x] `POST /api/v1/admin/rotation/rotate-key` accepts
      `{new_fernet_key, old_fernet_key?}` and returns `202 Accepted` with
      `status: accepted`, a `task_id` and a message; re-encryption runs as a
      background task so the old key stays valid for reads while it runs
      (`api/routes/admin_rotation.py`; `docs/security/secret-management.md`).
      <!-- behaviour: key-rotation-01 | tests: backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_normal_admin_can_rotate_key -->
- [x] The old key is `old_fernet_key` when supplied and otherwise the running
      `settings.fernet_key`, so the previous key remains the read fallback until
      the rotation completes.
      <!-- behaviour: key-rotation-02 | tests: backend/tests/unit/core/test_fernet_rotation.py::test_old_key_builds_fallback_fernet, backend/tests/unit/core/test_fernet_rotation.py::test_old_key_empty_uses_no_fallback, backend/tests/unit/core/test_fernet_rotation.py::test_falls_back_to_old_fernet_on_invalid_token -->
- [x] A new key shorter than 32 bytes is rejected with `422` before any write
      (`_validate_fernet_key`).
      <!-- behaviour: key-rotation-03 | tests: backend/tests/unit/api/test_admin_rotation_fernet_key.py::test_rotate_key_rejects_an_unconstructable_key_synchronously -->
- [x] Access requires the strict system permission `admin.rotation.manage`
      (`require_system_permission`, so only `is_system_admin` passes and the
      broad `system.config.manage` grant no longer authorizes rotation), and
      the route is additionally guarded by `deny_break_glass_mint`: a
      break-glass administrator may not mint a new instance-wide encryption key
      (403) (`api/routes/admin_rotation.py`, `api/dependencies.py`;
      `test_break_glass_rotation_mint_deny.py`, `test_break_glass_mint_deny.py`,
      `test_admin_rotation_fernet_key.py`).
      <!-- behaviour: key-rotation-04 | tests: backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_break_glass_cannot_rotate_key, backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_denied_break_glass_cannot_rotate_key, backend/tests/unit/api/test_admin_rotation_fernet_key.py::test_non_system_admin_cannot_access_rotation_endpoints, backend/tests/unit/api/test_admin_rotation_fernet_key.py::test_old_broad_permission_does_not_grant_rotation_access -->
- [x] The start route is audited twice: the shared `audited()` dependency
      records the coarse `api_access_post` success/attempt event, and the
      handler appends `fernet_key_rotation_started` only AFTER the lock is held,
      so a request that loses the race cannot record a start for a rotation that
      never runs. A failed start-audit append releases the lock and fails the
      request (`core/audit_coverage.py`, `admin_rotation.py`).
      <!-- behaviour: key-rotation-05 | tests: backend/tests/unit/api/test_toctou_fixes.py::test_rotate_key_records_started_audit_after_acquiring_the_lock, backend/tests/unit/api/test_toctou_fixes.py::test_rotate_key_conflict_writes_no_started_audit_event -->
- [x] Only one rotation may run at a time. With Redis configured the guard is a
      cross-process `SET NX` key carrying a unique owner token and a 30-minute
      TTL; without Redis an in-process owner token guarded by an `asyncio.Lock`
      spans the background task. An active rotation answers `409 Conflict`
      (`admin_rotation.py`; `TestRotationGuardRedisLock` in
      `test_toctou_fixes.py`).
      <!-- behaviour: key-rotation-06 | tests: backend/tests/unit/api/test_toctou_fixes.py::test_acquire_lock_fails_when_held, backend/tests/unit/api/test_toctou_fixes.py::test_second_concurrent_rotate_key_without_redis_409 -->
- [x] The lock acquisition fails CLOSED: a Redis error while acquiring answers
      `503` rather than letting two rotations run, and release deletes the key
      only when it still holds this rotation's owner token (atomic Lua compare
      and delete), so a rotation that outlived the TTL cannot delete a
      successor's lock.
      <!-- behaviour: key-rotation-07 | tests: backend/tests/unit/api/test_toctou_fixes.py::test_acquire_lock_redis_error_returns_503, backend/tests/unit/api/test_toctou_fixes.py::test_stale_owner_cannot_release_successors_lock, backend/tests/unit/api/test_toctou_fixes.py::test_release_lock_calls_lua_script -->
- [x] The status read fails OPEN: `GET /api/v1/admin/rotation/status` answers
      `{rotation_in_progress, last_rotation_result}`, reads the Redis lock when
      configured and otherwise the in-process owner guard, and reports
      `rotation_in_progress: false` when Redis is unreachable (the acquire path,
      not the status read, is the authoritative gate). It needs the same strict
      `admin.rotation.manage` permission.
      <!-- behaviour: key-rotation-08 | tests: backend/tests/unit/api/test_toctou_fixes.py::test_is_rotation_active_checks_redis, backend/tests/unit/api/test_toctou_fixes.py::test_is_rotation_active_reports_in_memory_guard, backend/tests/unit/api/test_toctou_fixes.py::test_is_rotation_active_fails_open_when_redis_unreachable -->
- [x] Rotation is refused with `503` when
      `FARNA_CONTROL_SYSTEM_DATABASE_URL` is unset: without the cross-org
      `farna_control_system` (BYPASSRLS) role the RLS-scoped UPDATEs would
      silently match zero rows, so the route refuses loudly instead of reporting
      a hollow success. The background task repeats the guard and records a
      `failed` result if the role disappears before it runs.
      <!-- behaviour: key-rotation-09 | tests: backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_rotate_key_refuses_when_system_role_unprovisioned, backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_run_rotation_background_refuses_when_system_role_unprovisioned -->
- [x] The background task runs on the cross-org system session factory and
      re-encrypts every encrypted store through
      `rotate_all_encrypted_data` (secrets, connector instances, model backends,
      notification endpoints, triggers, OTel config, durable runtime-config
      overrides stored in `system_config`, checkpoints / checkpoint blobs /
      writes), appending `fernet_key_rotation_completed` with the
      `tables_processed` / `total_rows_reencrypted` counts in the SAME
      transaction as the re-encryption, then stores the completed result. The
      lock is released in `finally` on success, failure and crash recovery
      (`core/fernet_rotation.py`, `admin_rotation.py`;
      `test_fernet_rotation.py`,
      `test_fernet_rotation_triggers_jsonb_set.py`,
      `test_fernet_rotation_system_config.py`).
      <!-- behaviour: key-rotation-10 | tests: backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_run_rotation_background_uses_system_factory, backend/tests/unit/api/test_toctou_fixes.py::test_background_task_releases_with_acquired_token, backend/tests/unit/core/test_fernet_rotation.py::test_rotates_all_stores_and_aggregates, backend/tests/unit/core/test_fernet_rotation.py::test_re_encrypts_durable_override_via_narrow_jsonb_set, backend/tests/unit/core/test_fernet_rotation.py::test_system_config_failure_propagates_instead_of_reporting_success, backend/tests/integration/test_fernet_rotation_system_config.py::test_rotates_durable_runtime_config_override -->
- [x] A failed rotation appends `fernet_key_rotation_failed` to the initiating
      org's audit chain with the error type and a bounded, key-redacted message
      on a fresh app-role session (RLS set to that org, so the failure is
      recorded even when the refusal is the unprovisioned system role). The
      append is best-effort: an audit-write failure is logged and never masks
      the in-memory `failed` result or skips the lock release
      (`api/routes/admin_rotation.py`,
      `test_break_glass_rotation_mint_deny.py::test_run_rotation_background_records_failed_audit_event`,
      `::test_rotation_failure_audit_write_error_does_not_mask_failure`,
      `::test_run_rotation_background_refuses_when_system_role_unprovisioned`).
      <!-- behaviour: key-rotation-11 | tests: backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_run_rotation_background_records_failed_audit_event, backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_rotation_failure_audit_write_error_does_not_mask_failure, backend/tests/unit/api/test_break_glass_rotation_mint_deny.py::test_run_rotation_background_refuses_when_system_role_unprovisioned -->

## Known Gaps

- **The last rotation result is process-local and in memory.** `_last_rotation_result`
  lives on the API process that started the task, so in a multi-worker
  deployment a status poll served by another worker can report
  `last_rotation_result: null` even after a completed rotation, and a restart
  clears the result (the Redis lock still reports in-progress correctly).
  Persisting the result (or re-deriving it from the audit chain) is not shipped.
- **A worker restart abandons a running rotation.** Rotation is an in-process
  `asyncio` task; the re-encryption transaction rolls back and the Redis lock
  expires after its TTL, so the operator must start again. There is no resume,
  no cancellation endpoint, and no progress percentage.
- **No UI.** Rotation is a documented `curl` procedure only (deliberate for an
  `admin.rotation.manage` operational control), so there is no admin page to
  start it, show progress, or display the last result.
- **Rotation is instance-wide, not per organisation.** Every org's ciphertext is
  re-encrypted under the one instance `FERNET_KEY`; there is no per-org key or
  per-org rotation scope, matching the single-key `fernet` backend.

## QA History

- 2026-12-29: **FAR-3661** - added the durable runtime-config overrides in
  `system_config` to the rotated-store list in `key-rotation-10` and bound the
  new unit and integration rotation tests
  (`test_fernet_rotation_system_config.py`,
  `test_re_encrypts_durable_override_via_narrow_jsonb_set`,
  `test_system_config_failure_propagates_instead_of_reporting_success`).

- 2026-12-24: **Improve Architecture product-map walk** - closed the
  audit-on-failure gap: `_run_rotation_background` now appends
  `fernet_key_rotation_failed` (error type plus a bounded, key-redacted message)
  on both the unprovisioned-system-role refusal and the exception path, on a
  fresh app-role session with RLS set to the initiating org. The append is
  best-effort so it cannot mask the `failed` result or skip the lock release.
  Added `key-rotation-11` with three proving tests in
  `test_break_glass_rotation_mint_deny.py`; removed the Known Gap bullet.

- 2026-12-10: **Improve Architecture product-map walk** - bound all ten ticked
  behaviours to named proving tests (was: five unbound, three module-only
  weak bindings). Added
  `test_rotate_key_records_started_audit_after_acquiring_the_lock` and
  `test_is_rotation_active_fails_open_when_redis_unreachable`
  (`backend/tests/unit/api/test_toctou_fixes.py`) and
  `test_run_rotation_background_refuses_when_system_role_unprovisioned`
  (`backend/tests/unit/api/test_break_glass_rotation_mint_deny.py`), and
  strengthened `test_normal_admin_can_rotate_key` to pin the `202` accepted
  body. The entry now derives `covered` with no frozen baseline entries and
  drops the three weak bindings from the ratchet; the honest limitations above
  remain.

- 2026-11-24: **Improve Architecture product-map walk** - entry added for a
  shipped but untracked system-administrator surface. The route, permission
  gate, break-glass mint-deny, audit events, Redis/in-process lock, `503`
  system-role guard and status semantics were verified against
  `api/routes/admin_rotation.py`, `core/fernet_rotation.py`,
  `docs/security/secret-management.md` and the cited unit/integration suites.
  Status: covered, with the process-local result, no-resume, audit-on-failure,
  no-UI and instance-wide-scope limitations recorded as honest gaps.
