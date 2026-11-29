"""Air-gap filtering and import protection for library integrations.

FAR-1784: while the instance air-gap mode is on, the library catalogue must not
offer an ``integration`` primitive whose connector type cannot run in-perimeter,
and an in-perimeter integration must never be imported into the workspace.

The org-row filter is issued in SQL (shared by the COUNT and the page, so
``total`` / ``has_more`` / pagination stay exact) and takes the curated capable
set as an argument, so this module only proves the filter shape; the service
tests prove the whole path with the air-gap toggle.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.library import copy_to_adapt_endpoint
from farna.auth.jwt import TenantPrincipal
from farna.core.air_gap import AIR_GAP_CAPABLE_CONNECTOR_TYPES, AIR_GAP_MODE_KEY
from farna.core.library_service import (
    _BUILTIN_PRIMITIVES,
    AirGapIntegrationImportError,
    air_gap_integration_import_refusal,
    copy_to_adapt,
    list_primitives,
)
from farna.core.runtime_config.store import get_runtime_config_store
from farna.db.crud.library_primitive import _build_list_conditions
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.base import Base
from farna.db.models.library_primitive import LibraryPrimitive
from tests.unit.library_service.helpers import mock_session as _mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _primitive(*, primitive_type: str = "integration", connector_type: str | None = "rest", name: str = "Integration") -> MagicMock:
    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.organisation_id = _ORG_ID
    primitive.source = "local"
    primitive.primitive_type = primitive_type
    primitive.name = name
    primitive.slug = name.lower().replace(" ", "-")
    primitive.description = name
    primitive.content_json = {} if connector_type is None else {"connector_type": connector_type}
    primitive.tier = "native"
    primitive.version = "1.0"
    primitive.tags = []
    return primitive


def _row(name: str, *, connector_type: str | None, primitive_type: str = "integration") -> LibraryPrimitive:
    content = {} if connector_type is None else {"connector_type": connector_type}
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        source="local",
        primitive_type=primitive_type,
        name=name,
        slug=name.lower().replace(" ", "-"),
        description=name,
        author="tester",
        version="1.0",
        tags=[],
        content_json=content,
        source_url=None,
        forked_from=None,
        checksum=None,
        ed25519_signature=None,
        verified=None,
        download_count=None,
        average_rating=None,
        review_count=None,
        owner_team_id=None,
        visibility="org",
        account_id=None,
        tier="native",
    )


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=[LibraryPrimitive.__table__]))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as value:
        yield value
    await engine.dispose()


def _set_air_gap(enabled: bool) -> None:
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true" if enabled else "false")


@pytest.fixture(autouse=True)
def _reset_air_gap() -> Iterator[None]:
    get_runtime_config_store().clear_override(AIR_GAP_MODE_KEY)
    yield
    get_runtime_config_store().clear_override(AIR_GAP_MODE_KEY)


@pytest.fixture(autouse=True)
def _isolate_builtins() -> Iterator[None]:
    """Keep the in-code registry out of the org-row assertions.

    The built-in test installs its own entries; every other test starts from an
    empty registry so a future real integration built-in cannot change an
    org-row total.
    """
    original = list(_BUILTIN_PRIMITIVES)
    _BUILTIN_PRIMITIVES[:] = []
    yield
    _BUILTIN_PRIMITIVES[:] = original


def _compile(*, primitive_type: str | None, primitive_types: list[str] | None) -> str:
    conditions = _build_list_conditions(
        org_id=_ORG_ID,
        primitive_type=primitive_type,
        primitive_types=primitive_types,
        search=None,
        source=None,
        excluded_tiers=[],
        air_gap_connector_types=AIR_GAP_CAPABLE_CONNECTOR_TYPES,
    )
    statement = select(LibraryPrimitive).where(*conditions)
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize(
    ("primitive_type", "primitive_types"),
    [
        ("integration", None),
        (None, ["agent", "integration"]),
        ("agent", ["agent"]),
        (None, None),
    ],
    ids=["single-integration", "list-integration", "other-type", "general-listing"],
)
def test_air_gap_sql_filter_is_emitted_for_every_request_when_supplied(
    primitive_type: str | None,
    primitive_types: list[str] | None,
) -> None:
    """The predicate follows the SET, not the request type (FAR-1784)."""
    sql = _compile(primitive_type=primitive_type, primitive_types=primitive_types)
    assert "connector_type" in sql


def test_air_gap_sql_filter_is_absent_when_not_supplied() -> None:
    """Off mode passes ``None`` and the SQL is byte-identical to before."""
    conditions = _build_list_conditions(
        org_id=_ORG_ID,
        primitive_type=None,
        primitive_types=None,
        search=None,
        source=None,
        excluded_tiers=[],
        air_gap_connector_types=None,
    )
    statement = select(LibraryPrimitive).where(*conditions)
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "connector_type" not in sql


def test_air_gap_sql_filter_is_shared_by_count_and_page() -> None:
    conditions = _build_list_conditions(
        org_id=_ORG_ID,
        primitive_type="integration",
        primitive_types=None,
        search=None,
        source=None,
        excluded_tiers=[],
        air_gap_connector_types=AIR_GAP_CAPABLE_CONNECTOR_TYPES,
    )
    compile_kwargs = {"literal_binds": True}
    count_sql = str(select(LibraryPrimitive.id).where(*conditions).compile(dialect=postgresql.dialect(), compile_kwargs=compile_kwargs))
    page_sql = str(select(LibraryPrimitive).where(*conditions).compile(dialect=postgresql.dialect(), compile_kwargs=compile_kwargs))
    assert "connector_type" in count_sql
    assert "connector_type" in page_sql
    assert count_sql.split("WHERE", 1)[1] == page_sql.split("WHERE", 1)[1]


def test_air_gap_sql_expression_compiles_on_postgres_and_sqlite() -> None:
    conditions = _build_list_conditions(
        org_id=_ORG_ID,
        primitive_type="integration",
        primitive_types=None,
        search=None,
        source=None,
        excluded_tiers=[],
        air_gap_connector_types=AIR_GAP_CAPABLE_CONNECTOR_TYPES,
    )
    statement = select(LibraryPrimitive).where(*conditions)
    compile_kwargs = {"literal_binds": True}
    postgres_sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs=compile_kwargs))
    sqlite_sql = str(statement.compile(dialect=sqlite.dialect(), compile_kwargs=compile_kwargs))
    assert "connector_type" in postgres_sql
    assert "connector_type" in sqlite_sql
    assert "JSON_EXTRACT" in sqlite_sql.upper()


async def test_air_gap_on_filters_org_integration_rows(session: AsyncSession) -> None:
    _set_air_gap(True)
    session.add_all(
        [
            _row("Gitea", connector_type="gitea"),
            _row("GitLab", connector_type="gitlab"),
            _row("Slack", connector_type="slack"),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID, primitive_type="integration")

    assert page.total == 2
    assert {item.name for item in page.items} == {"Gitea", "GitLab"}


async def test_air_gap_off_leaves_org_integration_rows_unchanged(session: AsyncSession) -> None:
    _set_air_gap(False)
    session.add_all(
        [
            _row("Gitea", connector_type="gitea"),
            _row("Slack", connector_type="slack"),
            _row("Undeclared", connector_type=None),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID, primitive_type="integration")

    assert page.total == 3
    assert {item.name for item in page.items} == {"Gitea", "Slack", "Undeclared"}


async def test_air_gap_on_pagination_total_is_exact_with_a_filtered_first_page(session: AsyncSession) -> None:
    _set_air_gap(True)
    session.add_all(
        [
            _row("Gitea", connector_type="gitea"),
            _row("GitLab", connector_type="gitlab"),
            _row("Jenkins", connector_type="jenkins"),
            _row("Slack", connector_type="slack"),
            _row("Sentry", connector_type="sentry"),
        ]
    )
    await session.flush()

    first = await list_primitives(session, _ORG_ID, primitive_type="integration", page=1, page_size=2)
    second = await list_primitives(session, _ORG_ID, primitive_type="integration", page=2, page_size=2)

    assert first.total == 3
    assert first.has_more is True
    assert len(first.items) == 2
    assert second.total == 3
    assert second.has_more is False
    assert len(second.items) == 1
    # All three capable rows are reachable and no cloud row ever appears;
    # ordering ties on ``created_at`` make page membership order-independent.
    assert {item.name for item in first.items} | {item.name for item in second.items} == {"Gitea", "GitLab", "Jenkins"}
    assert all(item.content_json.get("connector_type") in AIR_GAP_CAPABLE_CONNECTOR_TYPES for item in first.items + second.items)


async def test_air_gap_on_cursor_path_excludes_cloud_integrations(session: AsyncSession) -> None:
    """The keyset (cursor) branch must apply the same air-gap narrowing.

    The offset path already proves the filter; this drives the OTHER branch of
    ``list_library_primitives`` (``cursor is not None``) with an explicit
    keyset cursor, so a cloud integration can never leak through pagination
    while air-gap mode is on, and ``total`` stays the filtered universe count.
    """
    _set_air_gap(True)
    rows = [
        _row("Capable Newest", connector_type="gitea"),
        _row("Cloud Older", connector_type="slack"),
        _row("Capable Middle", connector_type="gitlab"),
        _row("Cloud Oldest", connector_type="github"),
        _row("Capable Oldest", connector_type="jenkins"),
    ]
    for offset, row in enumerate(rows):
        row.created_at = datetime(2025, 1, 1, 12, 0) - timedelta(minutes=offset)
    session.add_all(rows)
    await session.flush()

    cursor = CursorPaginator.encode_cursor(rows[2].created_at, rows[2].id)
    page = await list_primitives(session, _ORG_ID, primitive_type="integration", page_size=10, cursor=cursor)

    # Strictly older than "Capable Middle": two older rows remain, one of them
    # a cloud integration that the filter must remove. The cursor branch's
    # ``total`` counts the remaining (cursor-narrowed) universe, so it is 1 —
    # without the air-gap filter it would be 2 and include the cloud row.
    assert page.total == 1
    assert {item.name for item in page.items} == {"Capable Oldest"}
    assert all(item.content_json.get("connector_type") in AIR_GAP_CAPABLE_CONNECTOR_TYPES for item in page.items)


async def test_air_gap_on_excludes_integration_without_connector_type(session: AsyncSession) -> None:
    _set_air_gap(True)
    session.add(_row("Undeclared", connector_type=None))
    await session.flush()

    page = await list_primitives(session, _ORG_ID, primitive_type="integration")

    assert page.total == 0
    assert not page.items


async def test_air_gap_on_mixed_type_request_keeps_non_integration_rows(session: AsyncSession) -> None:
    _set_air_gap(True)
    session.add_all(
        [
            _row("Agent Primitive", connector_type="github", primitive_type="agent"),
            _row("Cloud Integration", connector_type="github"),
            _row("Capable Integration", connector_type="rest"),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID, primitive_types=["agent", "integration"])

    assert page.total == 2
    assert {item.name for item in page.items} == {"Agent Primitive", "Capable Integration"}


async def test_air_gap_on_general_listing_hides_cloud_integrations(session: AsyncSession) -> None:
    """An UNFILTERED catalogue request must not leak a cloud integration.

    The original hole: the filter only ran when the request asked for
    integration primitives, so a plain ``GET /library`` returned a cloud
    integration while air-gap mode was on.
    """
    _set_air_gap(True)
    session.add_all(
        [
            _row("Cloud Integration", connector_type="github"),
            _row("Capable Integration", connector_type="rest"),
            _row("Agent Primitive", connector_type=None, primitive_type="agent"),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID)

    assert page.total == 2
    assert {item.name for item in page.items} == {"Capable Integration", "Agent Primitive"}


async def test_air_gap_off_general_listing_returns_full_set(session: AsyncSession) -> None:
    _set_air_gap(False)
    session.add_all(
        [
            _row("Cloud Integration", connector_type="github"),
            _row("Capable Integration", connector_type="rest"),
            _row("Agent Primitive", connector_type=None, primitive_type="agent"),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID)

    assert page.total == 3
    assert {item.name for item in page.items} == {
        "Cloud Integration",
        "Capable Integration",
        "Agent Primitive",
    }


async def test_air_gap_on_search_hides_cloud_integrations(session: AsyncSession) -> None:
    """A search must not surface a cloud integration while air-gap mode is on."""
    _set_air_gap(True)
    session.add_all(
        [
            _row("Cloud Integration", connector_type="github"),
            _row("Cloud Integration Capable", connector_type="rest"),
            _row("Cloud Runner", connector_type=None, primitive_type="agent"),
        ]
    )
    await session.flush()

    page = await list_primitives(session, _ORG_ID, search="Cloud")

    assert page.total == 2
    assert {item.name for item in page.items} == {"Cloud Integration Capable", "Cloud Runner"}


@pytest.mark.parametrize(
    ("air_gap", "expected"),
    [
        (True, ["Built-in Agent", "Built-in Capable"]),
        (False, ["Built-in Agent", "Built-in Capable", "Built-in Cloud"]),
    ],
    ids=["on-hides-cloud-builtin", "off-keeps-cloud-builtin"],
)
async def test_air_gap_general_listing_filters_in_memory_builtins(
    session: AsyncSession,
    air_gap: bool,
    expected: list[str],
) -> None:
    """An UNFILTERED catalogue request must not leak a cloud built-in."""
    _set_air_gap(air_gap)
    original = list(_BUILTIN_PRIMITIVES)
    capable = _primitive(connector_type="rest", name="Built-in Capable")
    cloud = _primitive(connector_type="slack", name="Built-in Cloud")
    agent = _primitive(connector_type=None, primitive_type="agent", name="Built-in Agent")
    _BUILTIN_PRIMITIVES[:] = [capable, cloud, agent]
    try:
        page = await list_primitives(session, _ORG_ID)
    finally:
        _BUILTIN_PRIMITIVES[:] = original
    assert sorted(item.name for item in page.items) == expected


@pytest.mark.parametrize(
    ("air_gap", "expected"),
    [
        (True, ["Built-in Capable"]),
        (False, ["Built-in Capable", "Built-in Cloud"]),
    ],
    ids=["on-filters-builtins", "off-keeps-builtins"],
)
async def test_air_gap_filters_in_memory_builtins(
    session: AsyncSession,
    air_gap: bool,
    expected: list[str],
) -> None:
    _set_air_gap(air_gap)
    original = list(_BUILTIN_PRIMITIVES)
    capable = _primitive(connector_type="rest", name="Built-in Capable")
    cloud = _primitive(connector_type="slack", name="Built-in Cloud")
    _BUILTIN_PRIMITIVES[:] = [capable, cloud]
    try:
        page = await list_primitives(session, _ORG_ID, primitive_type="integration")
    finally:
        _BUILTIN_PRIMITIVES[:] = original
    assert sorted(item.name for item in page.items) == expected


@pytest.mark.parametrize(
    ("air_gap", "expected"),
    [
        (True, ["Built-in Capable"]),
        (False, ["Built-in Capable", "Built-in Undeclared"]),
    ],
    ids=["on-hides-undeclared-builtin", "off-keeps-undeclared-builtin"],
)
async def test_air_gap_hides_builtin_integration_without_connector_type(
    session: AsyncSession,
    air_gap: bool,
    expected: list[str],
) -> None:
    """A built-in integration that declares no connector_type cannot prove capability.

    The built-in registry path must apply the SAME "no connector_type means not
    capable" rule the import guard uses, so an undeclared built-in integration
    is hidden in air-gap mode and returned unchanged when the mode is off.
    """
    _set_air_gap(air_gap)
    original = list(_BUILTIN_PRIMITIVES)
    capable = _primitive(connector_type="rest", name="Built-in Capable")
    undeclared = _primitive(connector_type=None, name="Built-in Undeclared")
    _BUILTIN_PRIMITIVES[:] = [capable, undeclared]
    try:
        page = await list_primitives(session, _ORG_ID, primitive_type="integration")
    finally:
        _BUILTIN_PRIMITIVES[:] = original
    assert sorted(item.name for item in page.items) == expected


@pytest.mark.parametrize(
    ("connector_type", "expected"),
    [
        ("github", True),
        ("rest", False),
        (None, True),
    ],
    ids=["cloud", "capable", "missing"],
)
def test_import_guard_explains_air_gap_refusal(connector_type: str | None, expected: bool) -> None:
    _set_air_gap(True)
    primitive = _primitive(connector_type=connector_type, name="Cloud Integration")
    reason = air_gap_integration_import_refusal(primitive)
    assert (reason is not None) is expected
    if reason is not None:
        assert "Cloud Integration" in reason
        assert "air-gap mode" in reason
        assert "github" in reason or "none declared" in reason


def test_import_guard_is_off_for_cloud_integrations() -> None:
    _set_air_gap(False)
    assert air_gap_integration_import_refusal(_primitive(connector_type="github")) is None


async def test_copy_to_adapt_service_refuses_builtin_cloud_integration_in_air_gap() -> None:
    """The import function itself guards a built-in integration with no DB row."""
    _set_air_gap(True)
    builtin = _primitive(connector_type="github", name="Built-in GitHub")
    builtin.visibility = "community"
    with (
        patch("farna.core.library_service.set_rls_org", new=AsyncMock()),
        patch("farna.core.library_service.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.core.library_service._BUILTIN_BY_ID", {builtin.id: builtin}),
        pytest.raises(AirGapIntegrationImportError) as exc_info,
    ):
        await copy_to_adapt(_mock_session(), _ORG_ID, builtin.id)
    assert "Built-in GitHub" in str(exc_info.value)


async def test_copy_to_adapt_route_rejects_cloud_integration_in_air_gap() -> None:
    _set_air_gap(True)
    primitive = _primitive(connector_type="github", name="GitHub Cloud")
    principal = TenantPrincipal(
        username="test-user",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        is_system_admin=False,
        key_grants=None,
    )
    session = MagicMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    with (
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.copy_to_adapt", new=AsyncMock()) as copy_mock,
        patch("farna.api.routes.library.validate_owner_team_for_create", new=AsyncMock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await copy_to_adapt_endpoint(uuid.uuid4(), MagicMock(target_team_id=None), session=session, principal=principal)
    assert exc_info.value.status_code == 422
    assert "GitHub Cloud" in str(exc_info.value.detail)
    copy_mock.assert_not_awaited()


def _route_principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="test-user",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        is_system_admin=False,
        key_grants=None,
    )


def _route_session() -> MagicMock:
    session = MagicMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return session


async def test_copy_to_adapt_route_maps_service_refusal_to_422() -> None:
    """Exercise the route's ``except AirGapIntegrationImportError`` arm.

    The pre-transaction guard cannot see a built-in (no DB row), so the service
    raises AFTER the pre-check passes; the route must still answer a clear 422
    with the refusal text, not a 500.
    """
    _set_air_gap(True)
    # A CAPABLE integration so the route-level pre-check returns no refusal and
    # execution continues into ``copy_to_adapt``; the service is then forced to
    # raise the refusal, proving the route's own except arm (not the pre-check).
    capable = _primitive(connector_type="rest", name="Capable But Guarded")
    with (
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=capable)),
        patch(
            "farna.api.routes.library.copy_to_adapt",
            new=AsyncMock(side_effect=AirGapIntegrationImportError("Air-gap refusal from the service guard")),
        ) as copy_mock,
        patch("farna.api.routes.library.validate_owner_team_for_create", new=AsyncMock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await copy_to_adapt_endpoint(uuid.uuid4(), MagicMock(target_team_id=None), session=_route_session(), principal=_route_principal())
    assert exc_info.value.status_code == 422
    assert "Air-gap refusal from the service guard" in str(exc_info.value.detail)
    copy_mock.assert_awaited_once()


def test_air_gap_refusal_is_a_value_error_not_a_permission_error() -> None:
    """The exception base must match the 422 policy-precondition status.

    A ``PermissionError`` that both REST arms answered with 422 made the type
    and the status incoherent; the refusal is a domain/value error.
    """
    assert issubclass(AirGapIntegrationImportError, ValueError)
    assert not issubclass(AirGapIntegrationImportError, PermissionError)
