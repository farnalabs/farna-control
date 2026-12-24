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
- Lifecycle truth (FAR-3549): PUT/PATCH `active=false` deactivates the
  membership (`deactivated_at`) but keeps the user visible (GET 200
  `active=false`); DELETE adds `scim_deleted_at` and hides the resource (GET
  404, list excluded); POST with the same `externalId` clears both markers;
  effective `active` is the global account flag AND a live membership, so
  `active=true` reactivates a deactivated membership without lifting an operator
  ban.
- Group member resolution (FAR-3230): a member ref must be a valid UUID for a
  live human account with a live membership in the caller's organisation.
  Non-UUID, unknown, cross-org, deactivated, SCIM-deleted, service-principal
  and break-glass refs are all `400 invalidValue` naming only the client value;
  a mixed valid/invalid request writes no group or member row.
- Group membership: a valid member is persisted with the DB-valid default role
  (`viewer`), the response echoes only persisted members, and a PATCH `remove`
  deletes the membership. (Previously an `xfail(strict=True)`:
  `scim_add_group_member` defaulted to `role="member"`, which
  `ck_team_memberships_role` rejects on Postgres.)

## Running

```
cd backend
uv run --no-build --no-sync pytest tests/integration/scim -q --timeout=300
```

Requires Docker (testcontainers). The shared harness skips the suite locally when
Docker is unavailable and fails loudly in CI.
