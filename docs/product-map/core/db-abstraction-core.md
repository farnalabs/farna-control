---
id: feat-core-db-abstraction-core
prd: N/A
adr:
  - ADR 002 (database-abstraction-strategy)
code:
  - backend/src/farna/db/session.py
  - backend/src/farna/db/rls.py
  - backend/src/farna/db/repositories/base.py
  - backend/src/farna/db/repositories/generic.py
  - backend/src/farna/db/repositories/postgres.py
  - backend/src/farna/db/repositories/locks.py
  - backend/src/farna/db/migrations
unit-tests:
  - backend/tests/unit/db/test_session.py
  - backend/tests/unit/db/test_repositories_base.py
  - backend/tests/unit/db/test_repositories_generic.py
  - backend/tests/unit/db/test_repositories_locks.py
  - backend/tests/unit/db/test_multi_backend_bdd.py
  - backend/tests/unit/db/test_rls_multibackend.py
bdd:
  - backend/tests/bdd/features/organisation/multi_backend.feature
  - backend/tests/bdd/steps/test_multi_backend.py
depends-on: []
status: covered
---

# Database Abstraction Core

The data layer (ADR 002): PostgreSQL (tested server versions 16, 17 and 18) as
the only supported runtime database engine,
with SQLite used only by the automated test suite, repository + session plumbing,
and org-scoped tenant context injection.

## Behaviors

- [x] Repository base (`BaseRepository`) provides the shared `paginate` /
      `execute` helpers, the abstract `apply_tenant_filter` hook and the shared
      concrete `set_org_context` helper used by the generic and Postgres
      repositories
      <!-- behaviour: db-abstraction-core-01 | tests: backend/tests/unit/db/test_repositories_base.py::test_paginate_returns_page_result, backend/tests/unit/db/test_repositories_base.py::test_execute_proxies_to_session, backend/tests/unit/db/test_repositories_generic.py::test_set_org_context_calls_set_rls_org -->
- [x] `GenericRepository` works across backends (explicit `WHERE organisation_id`
      via `apply_tenant_filter`); `PostgresRepository` overrides only
      `apply_tenant_filter` (returns the statement unchanged - RLS does the
      filtering), while the shared `BaseRepository.set_org_context` →
      `db/rls.set_rls_org` writes `set_config('app.organisation_id', …, true)` on
      Postgres for transaction-local tenant isolation
      <!-- behaviour: db-abstraction-core-02 | tests: backend/tests/unit/db/test_multi_backend_bdd.py::test_set_org_context_calls_set_config, backend/tests/unit/db/test_multi_backend_bdd.py::test_apply_tenant_filter_returns_stmt_unchanged, backend/tests/unit/db/test_multi_backend_bdd.py::test_apply_tenant_filter_injects_where_for_org_entity -->
- [x] `set_org_context` requires an active transaction (raises otherwise) and skips
      the DB call when a non-Postgres backend is active
      <!-- behaviour: db-abstraction-core-03 | tests: backend/tests/unit/db/test_multi_backend_bdd.py::test_set_org_context_raises_without_transaction, backend/tests/unit/db/test_multi_backend_bdd.py::test_set_org_context_does_not_call_set_config, backend/tests/unit/db/test_repositories_generic.py::test_set_org_context_calls_set_rls_org -->
- [x] `apply_tenant_filter` injects a `WHERE organisation_id = ...` predicate for
      org-scoped entities; skips entities without an org column and handles joined
      multi-org entities
      <!-- behaviour: db-abstraction-core-04 | tests: backend/tests/unit/db/test_multi_backend_bdd.py::test_apply_tenant_filter_injects_where_for_org_entity, backend/tests/unit/db/test_multi_backend_bdd.py::test_apply_tenant_filter_skips_entity_without_org_column, backend/tests/unit/db/test_multi_backend_bdd.py::test_apply_tenant_filter_handles_join_multiple_org_entities, backend/tests/unit/db/test_repositories_generic.py::test_apply_tenant_filter_adds_where_for_join -->
- [x] Advisory locks are backend-portable (`locks.py`)
      <!-- behaviour: db-abstraction-core-05 | tests: backend/tests/unit/db/test_repositories_locks.py::test_postgres_returns_postgres_lock, backend/tests/unit/db/test_repositories_locks.py::test_sqlite_returns_generic_lock, backend/tests/unit/db/test_repositories_locks.py::test_deterministic_same_input, backend/tests/unit/db/test_multi_backend_bdd.py::test_postgres_lock_calls_pg_try_advisory_lock, backend/tests/unit/db/test_multi_backend_bdd.py::test_generic_lock_uses_asyncio_lock -->
- [x] ALTER/revision path is Alembic-migratable against Postgres (migrations dir)
      <!-- behaviour: db-abstraction-core-06 | tests: backend/tests/integration/test_initial_migration.py::test_migrated_schema_matches_orm_metadata, backend/tests/integration/test_initial_migration.py::test_initial_migration_creates_domain_tables -->
- [x] Multi-backend conformance is exercised by the `multi_backend` BDD feature and
      `test_multi_backend_bdd.py`
      <!-- behaviour: db-abstraction-core-07 | tests: backend/tests/unit/db/test_multi_backend_bdd.py -->

## Known Gaps

- **PostgreSQL is the only supported runtime database** - SQLite is test-only,
      and MariaDB/MySQL are unsupported (ADR 068). Dialect-specific features
      (e.g. `SET LOCAL` RLS) do not exist elsewhere, so a non-Postgres test run
      records the org in `session.info` and relies on the `do_orm_execute`
      listener to inject `WHERE organisation_id = :oid` (`db/rls.py`).
- **Migrations run against Postgres only** in CI (per ADR 002 conformance scope).

## QA History

- 2026-11-29: **Improve Architecture product-map walk** - bound the six
  previously unbound `feat-core-db-abstraction-core` behaviours (`db-abstraction-core-01`
  to `06`) to their proving tests, which had shipped but carried `tests: none`
  since bindings were introduced. The shared `paginate` / `execute` /
  `set_org_context` helpers bind to `test_repositories_base.py` and
  `test_repositories_generic.py`; generic-versus-Postgres dispatch and the
  transaction requirement bind to `test_multi_backend_bdd.py`; tenant-filter
  injection (org entities, no-org entities, joined multi-org entities) binds to
  `test_multi_backend_bdd.py` and `test_repositories_generic.py`; backend-portable
  advisory locks bind to `test_repositories_locks.py` and
  `test_multi_backend_bdd.py`; the Alembic revision path binds to the real
  Postgres `test_initial_migration.py` schema-parity suite. The frontmatter
  `status` is now derived `covered` (was `partial`); the unbound-behaviours
  baseline shrank by six. No behavior change - graph accuracy only.

- 2026-10-10: **qa-iterate product-map pass** - corrected drifted claims. Added
  `db/rls.py` (the real `set_rls_org` / tenant-filter listener implementation) to
  `code:` - the entry previously attributed the org-context write to
  `PostgresRepository`, which only overrides `apply_tenant_filter`. Fixed the
  non-existent `RepositoryBase` name to `BaseRepository` and its described role.
  Corrected the Known Gaps wording (non-Postgres is not "stubbed" - it uses
  `session.info` + the `do_orm_execute` WHERE injection). Status: covered.

- 2026-08-25: **product-map review pass** - entry added to close the
  dangling `depends-on: feat-core-db-abstraction-core` edge in `teams/org-entity.md`.
  Behaviors re-verified against `db/repositories/*`, `db/session.py`, and the
  multi-backend unit/BDD suites. Status: covered.
