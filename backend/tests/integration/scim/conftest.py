"""Fixtures for the real-Postgres SCIM conformance suite (FAR-3236).

The unit SCIM tests replace the session with ``AsyncMock`` and the BDD feature
replaces the database with a mock, which is how a ``team_memberships`` CHECK
violation and a global-active autoflush stayed invisible. This suite runs the
REAL SCIM routes against a REAL migrated Postgres with the REAL schema and RLS.

It reuses the shared integration harness (``tests/integration/conftest.py``:
testcontainers Postgres, ``migrated_db_url``, ``db_engine``, and the
``app_engine`` that ``SET ROLE``s to a non-superuser so RLS applies). Only what
is genuinely SCIM-specific lives here:

* a dedicated organisation per test, seeded with the principal each behaviour
  needs (admin caller, live/suspended/banned humans, a break-glass row, and a
  foreign-org account), so no test can observe another's rows or audit chain;
* a client that wires the app's real SCIM router (mounted on demand because the
  router is only auto-mounted when ``FARNA_CONTROL_SCIM_ENABLED`` is set at
  import) against the real ``app_engine`` session.

The feature gate and the shared-secret principal are the only seams replaced:
``get_scim_plan_context`` reports every feature enabled, and
``get_scim_principal`` pins the target org. Everything under test — routes,
CRUD, SQL, RLS, the SECURITY DEFINER, and the audit append — is real.
"""

import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

_VALID_32 = "a" * 32


class _AllFeatures:
    """Plan-context stub reporting every feature enabled (the gate is not under test)."""

    def feature_enabled(self, name: str) -> bool:
        return True

    def list_enabled_features(self) -> list[str]:
        return []

    def tier(self) -> str:
        return "enterprise"

    def entitlements(self) -> frozenset[str]:
        from farna.core.entitlements import entitlement_keys

        return entitlement_keys()

    def has_license_key(self) -> bool:
        return True


def _ensure_scim_routes_mounted() -> None:
    """Mount the SCIM router if the app was imported without it.

    ``farna.api.main`` mounts the router only when ``FARNA_CONTROL_SCIM_ENABLED``
    was set at import time. Collection order can import the app before this
    suite's settings exist, so mount it explicitly (idempotently) rather than
    depend on import order. No production code is changed.
    """
    from farna.api.main import app
    from farna.api.routes.scim import router as scim_router

    mounted = {getattr(route, "path", None) for route in app.routes}
    if "/scim/v2/Users" not in mounted:
        app.include_router(scim_router)


@dataclass(frozen=True)
class ScimSeed:
    """The organisation and principals one SCIM test operates on."""

    org_id: uuid.UUID
    admin_id: uuid.UUID
    live_id: uuid.UUID
    suspended_id: uuid.UUID
    deleted_id: uuid.UUID
    banned_id: uuid.UUID
    break_glass_id: uuid.UUID
    service_id: uuid.UUID
    foreign_org_id: uuid.UUID
    foreign_account_id: uuid.UUID


async def _insert_account(
    conn: AsyncConnection,
    *,
    account_id: uuid.UUID,
    email: str,
    display_name: str,
    created_at: datetime,
    active: bool = True,
    is_break_glass: bool = False,
) -> None:
    await conn.execute(
        text(
            "INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active, is_break_glass, break_glass_expires_at, created_at) VALUES (:id, :email, :name, :hash, 'local', :active, :bg, :exp, :created_at)",
        ),
        {
            "id": str(account_id),
            "email": email,
            "name": display_name,
            # A break-glass row carries a hash that a refused SCIM sweep must not
            # be able to re-randomise; every other fixture row gets a plain hash.
            "hash": "seed-password-hash",
            "active": active,
            "bg": is_break_glass,
            "exp": datetime(2030, 1, 1, tzinfo=UTC) if is_break_glass else None,
            "created_at": created_at,
        },
    )


async def _insert_service_account(
    conn: AsyncConnection,
    *,
    account_id: uuid.UUID,
    display_name: str,
    created_at: datetime,
) -> None:
    """Insert a service principal (no human identity: email/password NULL)."""
    await conn.execute(
        text(
            "INSERT INTO accounts (id, display_name, kind, auth_provider, active, is_system_admin, is_break_glass, created_at) VALUES (:id, :name, 'service', NULL, true, false, false, :created_at)",
        ),
        {"id": str(account_id), "name": display_name, "created_at": created_at},
    )


async def _insert_membership(
    conn: AsyncConnection,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    role: str,
    deactivated: bool = False,
    scim_deleted: bool = False,
) -> None:
    await conn.execute(
        text(
            "INSERT INTO org_memberships (id, account_id, organisation_id, role, deactivated_at, scim_deleted_at) VALUES (:id, :aid, :oid, :role, :deactivated_at, :scim_deleted_at)",
        ),
        {
            "id": str(uuid.uuid4()),
            "aid": str(account_id),
            "oid": str(org_id),
            "role": role,
            "deactivated_at": datetime.now(UTC) if deactivated else None,
            "scim_deleted_at": datetime.now(UTC) if scim_deleted else None,
        },
    )


async def _insert_org(conn: AsyncConnection, org_id: uuid.UUID, label: str) -> None:
    await conn.execute(
        text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
        {"id": str(org_id), "name": f"SCIM {label}", "slug": f"scim-{org_id.hex[:12]}"},
    )


@pytest_asyncio.fixture
async def scim_seed(db_engine: AsyncEngine) -> ScimSeed:
    """A fresh organisation with every principal the SCIM behaviours need.

    Written as the testcontainer superuser, which bypasses RLS for the seed; the
    routes themselves run as the non-superuser ``app_engine`` role so every
    assertion is made under real RLS.
    """
    org_id = uuid.uuid4()
    foreign_org_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    live_id = uuid.uuid4()
    suspended_id = uuid.uuid4()
    deleted_id = uuid.uuid4()
    banned_id = uuid.uuid4()
    break_glass_id = uuid.uuid4()
    service_id = uuid.uuid4()
    foreign_account_id = uuid.uuid4()
    run = uuid.uuid4().hex[:10]
    # Deterministic created_at ordering: the excluded principals (service,
    # break-glass, tombstoned) sort BEFORE every live human, so a list that
    # pages before excluding them would underfill page one.
    base = datetime(2020, 1, 1, tzinfo=UTC)

    async with db_engine.begin() as conn:
        await _insert_org(conn, org_id, "Conformance Org")
        await _insert_org(conn, foreign_org_id, "Foreign Org")

        await _insert_service_account(
            conn,
            account_id=service_id,
            display_name="SCIM Service Principal",
            created_at=base,
        )
        await _insert_account(
            conn,
            account_id=break_glass_id,
            email=f"break-glass-{run}@example.com",
            display_name="Break Glass",
            created_at=base + timedelta(days=1),
            is_break_glass=True,
        )
        await _insert_account(
            conn,
            account_id=suspended_id,
            email=f"suspended-{run}@example.com",
            display_name="Suspended User",
            created_at=base + timedelta(days=2),
        )
        await _insert_account(
            conn,
            account_id=deleted_id,
            email=f"deleted-{run}@example.com",
            display_name="Deleted User",
            created_at=base + timedelta(days=2, hours=12),
        )
        await _insert_account(
            conn,
            account_id=admin_id,
            email=f"admin-{run}@example.com",
            display_name="SCIM Admin",
            created_at=base + timedelta(days=3),
        )
        await _insert_account(
            conn,
            account_id=live_id,
            email=f"live-{run}@example.com",
            display_name="Live User",
            created_at=base + timedelta(days=4),
        )
        await _insert_account(
            conn,
            account_id=banned_id,
            email=f"banned-{run}@example.com",
            display_name="Banned User",
            created_at=base + timedelta(days=5),
            active=False,
        )
        await _insert_account(
            conn,
            account_id=foreign_account_id,
            email=f"foreign-{run}@example.com",
            display_name="Foreign User",
            created_at=base + timedelta(days=6),
        )

        # The admin is inserted first so the SCIM caller resolution and the team
        # creator lookup pick a real, active, non-break-glass admin.
        await _insert_membership(conn, org_id=org_id, account_id=admin_id, role="admin")
        await _insert_membership(conn, org_id=org_id, account_id=live_id, role="runner")
        await _insert_membership(conn, org_id=org_id, account_id=suspended_id, role="runner", deactivated=True)
        # A SCIM-deleted membership: both markers set, hidden from SCIM reads.
        await _insert_membership(conn, org_id=org_id, account_id=deleted_id, role="runner", deactivated=True, scim_deleted=True)
        # The banned account keeps a LIVE membership: the ban is the global
        # ``accounts.active`` flag and must survive every SCIM membership write.
        await _insert_membership(conn, org_id=org_id, account_id=banned_id, role="runner")
        await _insert_membership(conn, org_id=org_id, account_id=break_glass_id, role="operator")
        await _insert_membership(conn, org_id=org_id, account_id=service_id, role="viewer")
        # The foreign account is a member of ANOTHER org only.
        await _insert_membership(conn, org_id=foreign_org_id, account_id=foreign_account_id, role="runner")

    return ScimSeed(
        org_id=org_id,
        admin_id=admin_id,
        live_id=live_id,
        suspended_id=suspended_id,
        deleted_id=deleted_id,
        banned_id=banned_id,
        break_glass_id=break_glass_id,
        service_id=service_id,
        foreign_org_id=foreign_org_id,
        foreign_account_id=foreign_account_id,
    )


@pytest_asyncio.fixture
async def scim_client(
    scim_seed: ScimSeed,
    migrated_db_url: str,
    app_engine: AsyncEngine,
) -> AsyncGenerator[AsyncClient, None]:
    """An ``AsyncClient`` over the real app, bound to the seeded org via ``app_engine``."""
    from farna.api.dependencies import _get_engine, get_db_session
    from farna.api.main import app
    from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
    from farna.settings import Settings, get_settings

    _ensure_scim_routes_mounted()

    settings = Settings(
        database_url=migrated_db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
        public_url="http://test",
    )

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        async with factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: app_engine
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_scim_principal] = lambda: ScimPrincipal(organisation_id=scim_seed.org_id)
    app.dependency_overrides[get_scim_plan_context] = lambda: _AllFeatures()

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
            yield client
    finally:
        for dependency in (
            get_settings,
            _get_engine,
            get_db_session,
            get_scim_principal,
            get_scim_plan_context,
        ):
            app.dependency_overrides.pop(dependency, None)


def scim_headers() -> dict[str, str]:
    """The bearer the real ``get_scim_principal`` seam would read.

    The principal is overridden for the suite, but sending a token keeps the
    requests shaped like a real SCIM client (and any future un-overridden run
    still exercises the header path).
    """
    return {"Authorization": "Bearer conformance-token"}
