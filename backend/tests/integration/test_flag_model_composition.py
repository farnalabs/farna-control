"""Composed-system verification of the five-layer feature-flag model.

FAR-3323 / FAR-3341 / FAR-3345 / FAR-3312 rewrote the flag model across five
independent layers. Unit tests pin each reader against a mocked plan context
and a mocked session; this module drives the REAL routes against a REAL
migrated Postgres so every layer is proven to compose end to end:

* L1 licence entitlement (a capability the licence does not grant)
* L2 hard-disabled and code default-off (``HARD_DISABLED_FLAGS`` /
  ``DEFAULT_OFF_FLAGS``)
* L3 instance availability (``feature_flag_catalog.is_active``, written by
  ``PUT /api/v1/admin/feature-flags/{flag_name}/instance-availability``)
* L4 organisation position (``off`` / ``available`` / ``on``, written by the
  org-admin and org-override routes)
* L5 personal visibility is not built yet and is out of scope.

Surfaces exercised through real HTTP requests:

* ``GET /api/v1/plan`` (effective state, ``source`` and
  ``organisation_position``)
* ``GET /api/v1/admin/feature-flags`` (system-admin list,
  ``currently_active``)
* ``GET /api/v1/admin/org/feature-flags`` (org-admin list, ``enabled`` /
  ``position``)
* ``POST /api/v1/system-maps/discover`` (the ``require_org_feature`` gate)
* ``GET /api/v1/me/assistant/skills`` (``require_feature("assistant")``)
* ``GET /api/v1/teams`` (``require_entitlement("identity")``)

A note on the code default-off layer (L2 ``DEFAULT_OFF_FLAGS``): the shipped
resolver treats hard-disabled as a gate that beats every override, while a
code default-off flag is the registry default that an organisation position
overrides (the documented opt-in path for ``system_maps`` / ``library_collection``
— see ``docs/design/feature-enablement.md`` §1-2 and ``resolve_flag_layers``).
The tests below prove both facts as shipped.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.auth.jwt import create_access_token
from farna.core.feature_flags import FeatureFlagRegistry
from farna.core.license import clear_license
from farna.db.soft_delete import register_soft_delete_filter
from tests.integration._workspace import default_workspace_id

pytestmark = pytest.mark.integration


_VALID_32 = "a" * 32
#: Cross-worker advisory-lock key: the flag catalog is install-wide, so tests
#: in this module serialize against each other even when xdist splits them.
_ADVISORY_LOCK_KEY = 72991

_SYSTEM_MAPS = "system_maps"
_ASSISTANT = "assistant"
_LIBRARY_COLLECTION = "library_collection"
_SSO = "sso"
_ANALYTICS_PAGE = "analytics_page"


async def _seed_catalog(engine: AsyncEngine) -> None:
    """Mirror the boot catalog seed and clear every instance kill.

    The integration app is built without its startup lifespan, so
    ``_seed_tier_catalog`` never runs; the instance-availability route writes a
    catalog row and needs the rows present. The final UPDATE restores every
    row to the seeded available state so a kill never leaks between tests.
    """
    from farna.core.seed_data.catalog import FLAGS, TIERS

    async with engine.begin() as conn:
        for tier in TIERS:
            await conn.execute(
                text("INSERT INTO tier_catalog (tier_id, label, rank, requires_license, description) VALUES (:tier_id, :label, :rank, :requires_license, :description) ON CONFLICT (tier_id) DO NOTHING"),
                tier,
            )
        for flag in FLAGS:
            params = {
                **flag,
                "depends_on": json.dumps(flag["depends_on"]) if flag["depends_on"] is not None else None,
            }
            await conn.execute(
                text("INSERT INTO feature_flag_catalog (name, description, tier_id, depends_on, is_active) VALUES (:name, :description, :tier_id, :depends_on, true) ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, tier_id = EXCLUDED.tier_id, depends_on = EXCLUDED.depends_on"),
                params,
            )
        await conn.execute(text("UPDATE feature_flag_catalog SET is_active = true"))


@pytest_asyncio.fixture(autouse=True)
async def _reset_flag_model_state(db_engine: AsyncEngine) -> AsyncGenerator[None, None]:
    """Isolate the process-global flag state and the install-wide catalog.

    ``FeatureFlagRegistry._overrides`` and the in-memory licence are process
    globals; the catalog ``is_active`` column is install-wide. Reset both at the
    writer and hold a Postgres advisory lock across the test so the module's
    own tests cannot observe each other's instance kills under xdist.
    """
    register_soft_delete_filter()
    previous_overrides = dict(FeatureFlagRegistry._overrides)
    FeatureFlagRegistry._overrides.clear()
    clear_license()
    async with db_engine.connect() as lock_conn:
        await lock_conn.execution_options(isolation_level="AUTOCOMMIT")
        await lock_conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _ADVISORY_LOCK_KEY})
        try:
            await _seed_catalog(db_engine)
            yield
        finally:
            await _seed_catalog(db_engine)
            await lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _ADVISORY_LOCK_KEY})
            clear_license()
            FeatureFlagRegistry._overrides.clear()
            FeatureFlagRegistry._overrides.update(previous_overrides)


@asynccontextmanager
async def _flag_client(db_url: str, app_engine: AsyncEngine, *, redis_url: str) -> AsyncGenerator[AsyncClient, None]:
    """Real ASGI client with the REAL auth and plan-context dependencies.

    Unlike the shared ``integration_client``, ``get_plan_context`` is NOT
    stubbed with an all-features double: the enforcement gates must resolve the
    real licence/entitlement/instance layers from Postgres.
    """
    from farna.api.dependencies import _get_engine, get_db_session
    from farna.api.main import app
    from farna.settings import Settings, get_settings

    settings = Settings(
        database_url=db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url=redis_url,
        admin_password="",
        license_key="",
        dev_mode=True,
    )

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
        async with factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: app_engine
    app.dependency_overrides[get_db_session] = override_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def flag_client(db_url: str, app_engine: AsyncEngine) -> AsyncGenerator[AsyncClient, None]:
    """Real-dependency ASGI client with ``redis_url`` empty.

    The admin-list cache is a fail-open miss here (logged and ignored). The
    real-Redis cache test uses ``redis_flag_client`` instead.
    """
    async with _flag_client(db_url, app_engine, redis_url="") as client:
        yield client


# Real-Redis harness: mirrors tests/integration/test_rate_bucket_redis.py (CI
# starts redis:7-alpine at localhost:6379; RATE_LIMIT_REDIS_URL overrides).
_REDIS_URL = os.environ.get("RATE_LIMIT_REDIS_URL", "redis://localhost:6379")


def _redis_worker_url() -> str:
    """Per-xdist-worker logical Redis DB (main-integration runs ``-n 2``)."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or not worker.startswith("gw"):
        return _REDIS_URL
    try:
        db = int(worker[len("gw") :])
    except ValueError:
        return _REDIS_URL
    parsed = urlparse(_REDIS_URL)
    if parsed.path and parsed.path != "/":
        return _REDIS_URL
    return f"{_REDIS_URL}/{db}"


@pytest_asyncio.fixture
async def real_redis_url() -> AsyncGenerator[str, None]:
    """A reachable real Redis URL, or a loud skip when no Redis is running."""
    url = _redis_worker_url()
    probe = aioredis.from_url(url, decode_responses=True)
    try:
        await probe.ping()
    except Exception as exc:  # connectivity probe, not test logic
        await probe.aclose()
        pytest.skip(f"real Redis not available at {_REDIS_URL}: {exc}")
    await probe.aclose()
    yield url


@pytest_asyncio.fixture
async def real_redis(real_redis_url: str) -> AsyncGenerator[aioredis.Redis, None]:
    """A real Redis client on the worker's logical DB, flushed at both ends."""
    client = aioredis.from_url(real_redis_url, decode_responses=True)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


@pytest_asyncio.fixture
async def redis_flag_client(
    real_redis_url: str,
    db_url: str,
    app_engine: AsyncEngine,
) -> AsyncGenerator[AsyncClient, None]:
    """Real-dependency ASGI client whose settings point ``redis_url`` at Redis."""
    async with _flag_client(db_url, app_engine, redis_url=real_redis_url) as client:
        yield client


async def _seed_org_with_member(db_engine: AsyncEngine, role: str = "admin") -> tuple[uuid.UUID, uuid.UUID]:
    """Create a fresh organisation plus one active member with ``role``."""
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {
                "id": str(org_id),
                "name": f"Flag Composition {org_id.hex[:8]}",
                "slug": f"flag-composition-{org_id.hex[:8]}",
            },
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {
                "id": str(account_id),
                "email": f"flag-{role}-{account_id.hex[:8]}@test.local",
                "name": f"flag-{role}",
            },
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, :role)"),
            {
                "mid": str(uuid.uuid4()),
                "aid": str(account_id),
                "oid": str(org_id),
                "role": role,
            },
        )
    return org_id, account_id


def _token(
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    role: str = "admin",
    is_system_admin: bool = False,
) -> str:
    return create_access_token(
        subject=f"{role}-{account_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(account_id),
        org_role=role,
        is_system_admin=is_system_admin,
        client_kind="browser",
    )


async def _get_plan_flag(client: AsyncClient, headers: dict[str, str], flag_name: str) -> dict[str, object]:
    response = await client.get("/api/v1/plan", headers=headers)
    assert response.status_code == 200, response.text
    flags = {flag["name"]: flag for flag in response.json()["flags"]}
    assert flag_name in flags
    return flags[flag_name]


async def _get_admin_list_flag(client: AsyncClient, headers: dict[str, str], flag_name: str) -> dict[str, object]:
    response = await client.get("/api/v1/admin/feature-flags", headers=headers)
    assert response.status_code == 200, response.text
    flags = {flag["name"]: flag for flag in response.json()["flags"]}
    assert flag_name in flags
    return flags[flag_name]


async def _get_org_admin_list_flag(client: AsyncClient, headers: dict[str, str], flag_name: str) -> dict[str, object] | None:
    response = await client.get("/api/v1/admin/org/feature-flags", headers=headers)
    assert response.status_code == 200, response.text
    flags = {flag["name"]: flag for flag in response.json()["flags"]}
    return flags.get(flag_name)


async def _assert_flag_surfaces(
    client: AsyncClient,
    *,
    org_headers: dict[str, str],
    sys_headers: dict[str, str],
    flag_name: str,
    active: bool,
    source: str,
    position: str | None,
    org_admin_listed: bool,
) -> None:
    """Assert the plan payload, admin list and org-admin list all agree."""
    plan_flag = await _get_plan_flag(client, org_headers, flag_name)
    assert plan_flag["currently_active"] is active
    assert plan_flag["source"] == source
    assert plan_flag["organisation_position"] == position

    admin_flag = await _get_admin_list_flag(client, sys_headers, flag_name)
    assert admin_flag["currently_active"] is active

    org_flag = await _get_org_admin_list_flag(client, org_headers, flag_name)
    if org_admin_listed:
        assert org_flag is not None
        assert org_flag["enabled"] is active
        assert org_flag["position"] == position
    else:
        assert org_flag is None


async def _discover_system_map(client: AsyncClient, headers: dict[str, str], *, org_id: uuid.UUID, db_engine: AsyncEngine):
    workspace_id = await default_workspace_id(db_engine, org_id)
    return await client.post(
        "/api/v1/system-maps/discover",
        json={"name": f"flag-composition-{uuid.uuid4().hex[:8]}", "workspace_id": str(workspace_id)},
        headers=headers,
    )


async def _assistant_skills(client: AsyncClient, headers: dict[str, str]):
    return await client.get("/api/v1/me/assistant/skills", headers=headers)


async def _teams_list(client: AsyncClient, headers: dict[str, str]):
    return await client.get("/api/v1/teams", headers=headers)


async def test_instance_kill_beats_organisation_on_for_every_reader(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """An instance kill beats an organisation position of On on every surface."""
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    # L4: the organisation sets On.
    on_response = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_SYSTEM_MAPS}",
        json={"position": "on"},
        headers=org_headers,
    )
    assert on_response.status_code == 200, on_response.text
    assert on_response.json()["enabled"] is True
    assert on_response.json()["position"] == "on"

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=True,
        source="organisation",
        position="on",
        org_admin_listed=True,
    )
    allowed = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert allowed.status_code == 201, allowed.text

    # L3: the instance kills the flag. It beats the organisation On position.
    kill_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SYSTEM_MAPS}/instance-availability",
        json={"available": False},
        headers=sys_headers,
    )
    assert kill_response.status_code == 200, kill_response.text
    assert kill_response.json() == {"name": _SYSTEM_MAPS, "available": False}

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=False,
        source="instance",
        position="on",
        org_admin_listed=True,
    )
    refused = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert refused.status_code == 402, refused.text
    problem = refused.json()
    assert problem["type"] == "urn:problem:modulo:feature_required"
    assert problem["instance"] == _SYSTEM_MAPS

    # Restoring instance availability lets the organisation On position stand
    # again: the layers compose rather than the kill mutating the org layer.
    restore_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SYSTEM_MAPS}/instance-availability",
        json={"available": True},
        headers=sys_headers,
    )
    assert restore_response.status_code == 200, restore_response.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=True,
        source="organisation",
        position="on",
        org_admin_listed=True,
    )
    allowed_again = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert allowed_again.status_code == 201, allowed_again.text


async def test_organisation_position_off_available_and_on_compose_through_every_reader(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """Off refuses; Available and On are allowed; every reader agrees."""
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    # Baseline: no organisation position, default-OFF flag stays off.
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=False,
        source="default",
        position=None,
        org_admin_listed=True,
    )
    baseline_denied = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert baseline_denied.status_code == 402, baseline_denied.text

    # Off: disabled with source organisation and refused by the enforcement gate.
    off_response = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_SYSTEM_MAPS}",
        json={"position": "off"},
        headers=org_headers,
    )
    assert off_response.status_code == 200, off_response.text
    assert off_response.json()["enabled"] is False
    assert off_response.json()["position"] == "off"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=False,
        source="organisation",
        position="off",
        org_admin_listed=True,
    )
    off_denied = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert off_denied.status_code == 402, off_denied.text
    assert off_denied.json()["instance"] == _SYSTEM_MAPS

    # Available: allowed (the server flag is true), source organisation.
    available_response = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_SYSTEM_MAPS}",
        json={"position": "available"},
        headers=org_headers,
    )
    assert available_response.status_code == 200, available_response.text
    assert available_response.json()["enabled"] is True
    assert available_response.json()["position"] == "available"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=True,
        source="organisation",
        position="available",
        org_admin_listed=True,
    )
    available_allowed = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert available_allowed.status_code == 201, available_allowed.text

    # On: allowed, source organisation.
    on_response = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_SYSTEM_MAPS}",
        json={"position": "on"},
        headers=org_headers,
    )
    assert on_response.status_code == 200, on_response.text
    assert on_response.json()["enabled"] is True
    assert on_response.json()["position"] == "on"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SYSTEM_MAPS,
        active=True,
        source="organisation",
        position="on",
        org_admin_listed=True,
    )
    on_allowed = await _discover_system_map(flag_client, org_headers, org_id=org_id, db_engine=db_engine)
    assert on_allowed.status_code == 201, on_allowed.text


async def test_hard_disabled_flag_cannot_be_enabled_by_instance_or_organisation_writes(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """``assistant`` is hard-disabled: inert instance/org writes are refused.

    FAR-3433: a write that can never take effect (the build-level hard-disabled
    gate beats both the instance and organisation layers) is refused with a
    typed 409 instead of accepted as a silent no-op, and no override is stored.
    """
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_ASSISTANT,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    baseline_skills = await _assistant_skills(flag_client, org_headers)
    assert baseline_skills.status_code == 402, baseline_skills.text
    assert baseline_skills.json()["instance"] == _ASSISTANT

    # Instance write trying to turn it on: refused, no kill/restore is stored.
    instance_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_ASSISTANT}/instance-availability",
        json={"available": True},
        headers=sys_headers,
    )
    assert instance_response.status_code == 409, instance_response.text
    assert instance_response.json()["code"] == "flag_hard_disabled"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_ASSISTANT,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    after_instance_skills = await _assistant_skills(flag_client, org_headers)
    assert after_instance_skills.status_code == 402, after_instance_skills.text

    # Org-admin surface refuses to write an organisation position for it.
    org_admin_write = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_ASSISTANT}",
        json={"position": "on"},
        headers=org_headers,
    )
    assert org_admin_write.status_code == 403, org_admin_write.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_ASSISTANT,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )

    # System-admin org-override write is refused (typed 409), nothing stored.
    override_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_ASSISTANT}/org-override",
        json={"position": "on"},
        headers=sys_headers,
    )
    assert override_write.status_code == 409, override_write.text
    assert override_write.json()["code"] == "flag_not_org_overridable"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_ASSISTANT,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    after_override_skills = await _assistant_skills(flag_client, org_headers)
    assert after_override_skills.status_code == 402, after_override_skills.text

    # The legacy toggle shares the same refusal.
    toggle_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_ASSISTANT}",
        json={"position": "on"},
        headers=sys_headers,
    )
    assert toggle_write.status_code == 409, toggle_write.text
    assert toggle_write.json()["code"] == "flag_not_org_overridable"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_ASSISTANT,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )


async def test_code_default_off_flag_instance_write_does_not_enable_it(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """L2 code default-off: an instance write cannot turn the flag on.

    A ``DEFAULT_OFF_FLAGS`` flag is the registry default, and an instance
    availability write only opens/closes the instance gate — it is not a switch
    that turns a default-OFF flag on. The shipped model DOES let an explicit
    organisation position enable an org-overridable default-OFF flag (proven in
    ``test_code_default_off_flag_org_position_is_the_documented_opt_in`` below);
    see ``docs/design/feature-enablement.md`` §1-2.
    """
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_LIBRARY_COLLECTION,
        active=False,
        source="default",
        position=None,
        org_admin_listed=True,
    )

    instance_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_LIBRARY_COLLECTION}/instance-availability",
        json={"available": True},
        headers=sys_headers,
    )
    assert instance_response.status_code == 200, instance_response.text
    assert instance_response.json() == {"name": _LIBRARY_COLLECTION, "available": True}
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_LIBRARY_COLLECTION,
        active=False,
        source="default",
        position=None,
        org_admin_listed=True,
    )


async def test_code_default_off_flag_org_position_is_the_documented_opt_in(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """An organisation position of On enables an org-overridable DEFAULT_OFF flag.

    This pins the SHIPPED composition for L2 code default-off vs L4
    organisation position: ``resolve_flag_layers`` overrides the registry
    default with an explicit organisation position (the documented opt-in path
    for ``system_maps`` / ``library_collection`` — FAR-2595, design doc §2). It
    is recorded as a test because the sweep brief expected a code default-off
    flag to resist an organisation position too; the shipped model deliberately
    does not, and only ``HARD_DISABLED_FLAGS`` / ``NON_ORG_OVERRIDABLE_FLAGS``
    are gates.
    """
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_LIBRARY_COLLECTION,
        active=False,
        source="default",
        position=None,
        org_admin_listed=True,
    )

    on_response = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_LIBRARY_COLLECTION}",
        json={"position": "on"},
        headers=org_headers,
    )
    assert on_response.status_code == 200, on_response.text
    assert on_response.json()["enabled"] is True
    assert on_response.json()["position"] == "on"
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_LIBRARY_COLLECTION,
        active=True,
        source="organisation",
        position="on",
        org_admin_listed=True,
    )


async def test_ungranted_entitlement_stays_disabled_with_source_default_against_every_write(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """L1: a capability the community licence does not grant cannot be enabled."""
    org_id, account_id = await _seed_org_with_member(db_engine)
    org_headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    sys_headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=True)}"}

    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    teams_baseline = await _teams_list(flag_client, org_headers)
    assert teams_baseline.status_code == 402, teams_baseline.text
    assert teams_baseline.json()["instance"] == "identity"

    # Org-admin surface cannot set a team-tier flag.
    org_admin_write = await flag_client.put(
        f"/api/v1/admin/org/feature-flags/{_SSO}",
        json={"position": "on"},
        headers=org_headers,
    )
    assert org_admin_write.status_code == 403, org_admin_write.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )

    # System-admin organisation-position writes are refused by the team-tier gate.
    toggle_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SSO}",
        json={"position": "on"},
        headers=sys_headers,
    )
    assert toggle_write.status_code == 403, toggle_write.text
    override_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SSO}/org-override",
        json={"position": "on"},
        headers=sys_headers,
    )
    assert override_write.status_code == 403, override_write.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    teams_after_org_writes = await _teams_list(flag_client, org_headers)
    assert teams_after_org_writes.status_code == 402, teams_after_org_writes.text

    # Instance availability write (available=true) cannot grant the entitlement.
    available_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SSO}/instance-availability",
        json={"available": True},
        headers=sys_headers,
    )
    assert available_write.status_code == 200, available_write.text
    assert available_write.json() == {"name": _SSO, "available": True}
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    teams_after_available = await _teams_list(flag_client, org_headers)
    assert teams_after_available.status_code == 402, teams_after_available.text

    # A kill changes provenance to instance; restoring returns to default-off.
    kill_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SSO}/instance-availability",
        json={"available": False},
        headers=sys_headers,
    )
    assert kill_write.status_code == 200, kill_write.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="instance",
        position=None,
        org_admin_listed=False,
    )
    teams_after_kill = await _teams_list(flag_client, org_headers)
    assert teams_after_kill.status_code == 402, teams_after_kill.text

    restore_write = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_SSO}/instance-availability",
        json={"available": True},
        headers=sys_headers,
    )
    assert restore_write.status_code == 200, restore_write.text
    await _assert_flag_surfaces(
        flag_client,
        org_headers=org_headers,
        sys_headers=sys_headers,
        flag_name=_SSO,
        active=False,
        source="default",
        position=None,
        org_admin_listed=False,
    )
    teams_after_restore = await _teams_list(flag_client, org_headers)
    assert teams_after_restore.status_code == 402, teams_after_restore.text


async def test_instance_availability_write_is_visible_to_another_orgs_plan_immediately(
    flag_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """L3 is install-wide: another organisation's plan read reflects it at once.

    The instance-availability write is made by a system admin in org A; org B
    has no organisation position and reads its plan straight after with no wait.
    ``GET /api/v1/plan`` reads the layers from Postgres on every request (no
    Redis cache), so the change is observed immediately. The admin-list Redis
    cache is a fail-open miss here because ``redis_url`` is empty; the real
    cross-org Redis key delete is exercised against a live Redis by
    ``test_instance_availability_change_invalidates_another_orgs_admin_list_cache``
    (and the delete itself by the unit test
    ``TestInstanceAvailabilityCacheInvalidation``).
    """
    org_a, account_a = await _seed_org_with_member(db_engine)
    org_b, account_b = await _seed_org_with_member(db_engine)
    headers_a = {"Authorization": f"Bearer {_token(org_a, account_a)}"}
    headers_b = {"Authorization": f"Bearer {_token(org_b, account_b)}"}
    sys_a_headers = {"Authorization": f"Bearer {_token(org_a, account_a, is_system_admin=True)}"}
    sys_b_headers = {"Authorization": f"Bearer {_token(org_b, account_b, is_system_admin=True)}"}

    plan_b_before = await _get_plan_flag(flag_client, headers_b, _ANALYTICS_PAGE)
    assert plan_b_before["currently_active"] is True
    assert plan_b_before["source"] == "default"
    assert plan_b_before["organisation_position"] is None
    plan_a_before = await _get_plan_flag(flag_client, headers_a, _ANALYTICS_PAGE)
    assert plan_a_before["currently_active"] is True
    admin_b_before = await _get_admin_list_flag(flag_client, sys_b_headers, _ANALYTICS_PAGE)
    assert admin_b_before["currently_active"] is True

    kill_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_ANALYTICS_PAGE}/instance-availability",
        json={"available": False},
        headers=sys_a_headers,
    )
    assert kill_response.status_code == 200, kill_response.text
    assert kill_response.json() == {"name": _ANALYTICS_PAGE, "available": False}

    # No wait: org B's very next plan read reflects org A's instance kill.
    plan_b_after = await _get_plan_flag(flag_client, headers_b, _ANALYTICS_PAGE)
    assert plan_b_after["currently_active"] is False
    assert plan_b_after["source"] == "instance"
    assert plan_b_after["organisation_position"] is None
    plan_a_after = await _get_plan_flag(flag_client, headers_a, _ANALYTICS_PAGE)
    assert plan_a_after["currently_active"] is False
    assert plan_a_after["source"] == "instance"
    admin_b_after = await _get_admin_list_flag(flag_client, sys_b_headers, _ANALYTICS_PAGE)
    assert admin_b_after["currently_active"] is False

    restore_response = await flag_client.put(
        f"/api/v1/admin/feature-flags/{_ANALYTICS_PAGE}/instance-availability",
        json={"available": True},
        headers=sys_a_headers,
    )
    assert restore_response.status_code == 200, restore_response.text
    plan_b_restored = await _get_plan_flag(flag_client, headers_b, _ANALYTICS_PAGE)
    assert plan_b_restored["currently_active"] is True
    assert plan_b_restored["source"] == "default"


async def test_instance_availability_change_invalidates_another_orgs_admin_list_cache(
    redis_flag_client: AsyncClient,
    real_redis: aioredis.Redis,
    db_engine: AsyncEngine,
) -> None:
    """L3 cross-org cache invalidation against a real Redis (FAR-3433).

    Every other test in this module runs with ``redis_url=""``, so the admin
    list's 60s Redis cache is a fail-open miss and ``_invalidate_all_flag_caches``
    is never exercised end to end. Here org B's list read really populates Redis;
    an instance-availability kill made by org A must delete org B's cached
    payload, so org B's next read is fresh rather than a stale 60s cache entry.
    """
    org_a, account_a = await _seed_org_with_member(db_engine)
    org_b, account_b = await _seed_org_with_member(db_engine)
    sys_a_headers = {"Authorization": f"Bearer {_token(org_a, account_a, is_system_admin=True)}"}
    sys_b_headers = {"Authorization": f"Bearer {_token(org_b, account_b, is_system_admin=True)}"}

    # Warm org B's admin feature-flag list cache. Assert the key is really in
    # Redis so a fail-open cache miss cannot make this test pass vacuously.
    admin_b_before = await _get_admin_list_flag(redis_flag_client, sys_b_headers, _ANALYTICS_PAGE)
    assert admin_b_before["currently_active"] is True
    cache_key_b = f"feature-flags:{org_b}"
    cached_payload = await real_redis.get(cache_key_b)
    assert cached_payload is not None
    cached_flags = {flag["name"]: flag for flag in json.loads(cached_payload)["flags"]}
    assert cached_flags[_ANALYTICS_PAGE]["currently_active"] is True

    # Org A's system admin kills the flag on this instance.
    kill_response = await redis_flag_client.put(
        f"/api/v1/admin/feature-flags/{_ANALYTICS_PAGE}/instance-availability",
        json={"available": False},
        headers=sys_a_headers,
    )
    assert kill_response.status_code == 200, kill_response.text
    assert kill_response.json() == {"name": _ANALYTICS_PAGE, "available": False}

    # The install-wide invalidation removed org B's cached entry.
    assert await real_redis.get(cache_key_b) is None

    # Org B's next admin-list read is rebuilt fresh from Postgres, not stale.
    admin_b_after = await _get_admin_list_flag(redis_flag_client, sys_b_headers, _ANALYTICS_PAGE)
    assert admin_b_after["currently_active"] is False

    restore_response = await redis_flag_client.put(
        f"/api/v1/admin/feature-flags/{_ANALYTICS_PAGE}/instance-availability",
        json={"available": True},
        headers=sys_a_headers,
    )
    assert restore_response.status_code == 200, restore_response.text
    assert restore_response.json() == {"name": _ANALYTICS_PAGE, "available": True}
