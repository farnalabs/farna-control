# Real-Postgres SCIM conformance suite (FAR-3236)

These tests run the SCIM 2.0 routes from `farna.api.routes.scim` against a real
migrated Postgres (testcontainers, the shared `tests/integration` harness), not a
mocked session. They exist because the unit suite replaces the session with
`AsyncMock` and the BDD feature replaces the database with a mock, which let a
`team_memberships` CHECK violation and a global-active autoflush stay invisible.

## What is real vs replaced

Real: the routes, the CRUD layer, SQL, the schema (including CHECK constraints),
row-level security, the `deactivate_break_glass` SECURITY DEFINER, and the audit
append/chain.

Replaced (only):

- `get_scim_plan_context` reports every feature enabled (the plan gate is not
  what this suite tests).
- `get_scim_principal` pins the target organisation (the shared-secret token
  path is covered by the unit tests).
- The SCIM router is mounted on demand, because `farna.api.main` only mounts it
  when `FARNA_CONTROL_SCIM_ENABLED` is set at import time.

## Coverage

- Break-glass: absent from the list, 404 on get/put/patch/delete like an unknown
  id, generic 409 on an email collision, and the row is unchanged after a full
  sweep.
- Global `accounts.active`: create/PUT/PATCH/DELETE never write it, and an
  operator ban survives a full cycle.
- Audit: a mutation writes one machine-principal event (`channel=scim`,
  `principal_kind=machine`, actor-less) inside its transaction; a forced append
  failure rolls the mutation back.
- Fail-closed reads: a ProgrammingError maps to 501 and a SQLAlchemyError to 503,
  never a 200 empty collection.
- Membership-scoped `active`: PUT/PATCH echo it, GET reports it, `active=true`
  revives a tombstoned membership without lifting an operator ban.
- Cross-org: a foreign-org member and a break-glass member are not applied to a
  group.

## Known finding

`test_group_creation_persists_a_valid_member` is `xfail(strict=True)`: on real
Postgres a SCIM group cannot persist a valid member. `scim_add_group_member`
defaults `role="member"`, but `ck_team_memberships_role` only admits
`('viewer','runner','operator')`, so the insert raises SQLSTATE 23514 and the
route answers 409. The mocked unit/BDD tests never execute the CHECK. The marker
turns into an XPASS (a suite failure) once the product default is corrected,
which is the signal to remove it.

## Running

```
cd backend
uv run --no-build --no-sync pytest tests/integration/scim -q --timeout=300
```

Requires Docker (testcontainers). The shared harness skips the suite locally when
Docker is unavailable and fails loudly in CI.
