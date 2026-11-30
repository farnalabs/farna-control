"""FAR-2918: self-report is bounded by the credential's team, twice.

A journey row is canonical per ``(organisation_id, kind, ref)`` and carries no
team in its UPSERT key, so the map-scoped team gate alone cannot stop a
team-scoped credential advancing a journey the same work item minted from
another team's run. Two layers close that:

* the endpoint applies the credential boundary to the MAP (an org-visible map
  owned by another team is refused, and the refusal happens before any
  confirm/advance work);
* the per-ref match and advance are confined to journeys owned by NULL or by
  the credential's team, so a mixed reported set advances only the in-team
  refs and the rest count as unmatched.

The endpoint layer is driven directly (unit tier, service seams patched); the
per-ref layer runs the REAL statements against an in-memory SQLite database, so
the predicate is exercised, not mocked. Controls cover the unbound credential,
the key's own team, and NULL-owner maps/journeys. Every refusal asserts the
typed ``team_boundary_violation`` code, not prose.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.lifecycle_maps import (
    JourneySelfReportRequest,
    JourneySelfReportResponse,
    self_report_journeys_endpoint,
)
from farna.api.team_scope import TEAM_BOUNDARY_VIOLATION_CODE, TeamBoundaryViolationError
from farna.auth.jwt import TenantPrincipal
from farna.core.lifecycle_map.advancement import advance_journeys, confirm_reported_refs
from farna.db.lifecycle_refs import canonical_work_item_id
from farna.db.models.base import Base
from farna.db.models.journey import Journey
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_MAP_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _principal(team_id: uuid.UUID | None, *, org_role: str = "operator") -> TenantPrincipal:
    return TenantPrincipal(
        username="self-report-key",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=org_role,
        via_api_key=True,
        team_id=team_id,
    )


def _map(owner_team_id: uuid.UUID | None) -> SimpleNamespace:
    return SimpleNamespace(id=_MAP_ID, owner_team_id=owner_team_id, version=1)


def _session() -> AsyncMock:
    # A shared helper double is driven by arbitrary production code the test
    # cannot see, so it must express the whole synchronous AsyncSession contract
    # (``begin()`` as an async context manager included). Build it through the
    # sanctioned helper rather than hand-rolling the transaction stub.
    return configure_mock_session(AsyncMock(), allow_empty_execute=True)


async def _call_endpoint(
    principal: TenantPrincipal,
    lifecycle_map: SimpleNamespace,
    *,
    confirm: AsyncMock,
    advance: AsyncMock,
) -> JourneySelfReportResponse:
    session = _session()
    request = JourneySelfReportRequest(work_item_refs=[{"kind": "issue", "ref": "FAR-100"}])
    with (
        patch("farna.api.routes.lifecycle_maps.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.lifecycle_maps.set_rls_user_context", new=AsyncMock()),
        patch("farna.api.routes.lifecycle_maps.get_lifecycle_map", new=AsyncMock(return_value=lifecycle_map)),
        patch("farna.api.routes.lifecycle_maps.confirm_reported_refs", new=confirm),
        patch("farna.api.routes.lifecycle_maps.advance_journeys", new=advance),
    ):
        return await self_report_journeys_endpoint(_MAP_ID, request, session, principal, principal)


class TestSelfReportEndpointBoundary:
    async def test_team_a_key_is_refused_for_team_b_org_visible_map_before_writes(self) -> None:
        confirm = AsyncMock(return_value=([], 0))
        advance = AsyncMock(return_value=0)
        with pytest.raises(TeamBoundaryViolationError) as exc_info:
            await _call_endpoint(_principal(_TEAM_A), _map(_TEAM_B), confirm=confirm, advance=advance)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["error"] == TEAM_BOUNDARY_VIOLATION_CODE
        confirm.assert_not_awaited()
        advance.assert_not_awaited()

    async def test_org_wide_key_may_report_into_team_b_map(self) -> None:
        confirm = AsyncMock(return_value=([{"kind": "issue", "ref": "FAR-100", "source": "agent"}], 0))
        advance = AsyncMock(return_value=1)
        response = await _call_endpoint(_principal(None), _map(_TEAM_B), confirm=confirm, advance=advance)

        assert response.accepted == 1
        assert confirm.await_args.kwargs["owner_team_scope"] is None
        assert advance.await_args.kwargs["owner_team_scope"] is None

    async def test_team_a_key_may_report_into_team_a_map(self) -> None:
        confirm = AsyncMock(return_value=([{"kind": "issue", "ref": "FAR-100", "source": "agent"}], 0))
        advance = AsyncMock(return_value=1)
        response = await _call_endpoint(_principal(_TEAM_A), _map(_TEAM_A), confirm=confirm, advance=advance)

        assert response.accepted == 1
        assert confirm.await_args.kwargs["owner_team_scope"] == _TEAM_A
        assert advance.await_args.kwargs["owner_team_scope"] == _TEAM_A

    async def test_team_scoped_key_may_report_into_null_owner_map(self) -> None:
        confirm = AsyncMock(return_value=([{"kind": "issue", "ref": "FAR-100", "source": "agent"}], 0))
        advance = AsyncMock(return_value=1)
        response = await _call_endpoint(_principal(_TEAM_A), _map(None), confirm=confirm, advance=advance)

        assert response.accepted == 1
        assert confirm.await_args.kwargs["owner_team_scope"] == _TEAM_A
        assert advance.await_args.kwargs["owner_team_scope"] == _TEAM_A


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=[Journey.__table__]))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db_session:
        yield db_session
    await engine.dispose()


class TestPerRefTeamScope:
    async def test_foreign_journey_is_unmatched_and_not_advanced(self, session: AsyncSession) -> None:
        for ref, owner_team_id in (("team-a", _TEAM_A), ("team-b", _TEAM_B)):
            session.add(
                Journey(
                    organisation_id=_ORG_ID,
                    owner_team_id=owner_team_id,
                    kind="issue",
                    ref=ref,
                    canonical_work_item_id=canonical_work_item_id(_ORG_ID, "issue", ref),
                    run_count=0,
                )
            )
        await session.flush()
        entries = [
            {"kind": "issue", "ref": "team-a", "source": "agent"},
            {"kind": "issue", "ref": "team-b", "source": "agent"},
        ]

        confirmed, unmatched = await confirm_reported_refs(session, _ORG_ID, entries, owner_team_scope=_TEAM_A)
        advanced = await advance_journeys(
            session,
            _ORG_ID,
            run_id=None,
            pipeline_id=None,
            refs=confirmed,
            status="complete",
            completed_at=_NOW,
            run_created_at=_NOW,
            owner_team_scope=_TEAM_A,
        )
        await session.commit()

        assert confirmed == [entries[0]]
        assert unmatched == 1
        assert advanced == 1
        rows = {row.ref: row for row in (await session.execute(Journey.__table__.select())).mappings()}
        assert rows["team-a"]["run_count"] == 1
        assert rows["team-b"]["run_count"] == 0

    async def test_advance_refuses_a_foreign_journey_handed_directly(self, session: AsyncSession) -> None:
        session.add(
            Journey(
                organisation_id=_ORG_ID,
                owner_team_id=_TEAM_B,
                kind="issue",
                ref="foreign",
                canonical_work_item_id=canonical_work_item_id(_ORG_ID, "issue", "foreign"),
                run_count=0,
            )
        )
        await session.flush()

        advanced = await advance_journeys(
            session,
            _ORG_ID,
            run_id=None,
            pipeline_id=None,
            refs=[{"kind": "issue", "ref": "foreign", "source": "agent"}],
            status="complete",
            completed_at=_NOW,
            run_created_at=_NOW,
            owner_team_scope=_TEAM_A,
        )
        await session.commit()

        assert advanced == 0
        row = (await session.execute(Journey.__table__.select().where(Journey.ref == "foreign"))).mappings().one()
        assert row["run_count"] == 0

    async def test_advance_without_a_scope_still_advances_a_team_owned_journey(self, session: AsyncSession) -> None:
        session.add(
            Journey(
                organisation_id=_ORG_ID,
                owner_team_id=_TEAM_B,
                kind="issue",
                ref="unscoped",
                canonical_work_item_id=canonical_work_item_id(_ORG_ID, "issue", "unscoped"),
                run_count=0,
            )
        )
        await session.flush()

        advanced = await advance_journeys(
            session,
            _ORG_ID,
            run_id=None,
            pipeline_id=None,
            refs=[{"kind": "issue", "ref": "unscoped", "source": "agent"}],
            status="complete",
            completed_at=_NOW,
            run_created_at=_NOW,
        )
        await session.commit()

        assert advanced == 1

    async def test_null_owner_journey_is_allowed_for_team_scoped_key(self, session: AsyncSession) -> None:
        session.add(
            Journey(
                organisation_id=_ORG_ID,
                owner_team_id=None,
                kind="issue",
                ref="org-wide",
                canonical_work_item_id=canonical_work_item_id(_ORG_ID, "issue", "org-wide"),
                run_count=0,
            )
        )
        await session.flush()

        entries, unmatched = await confirm_reported_refs(
            session,
            _ORG_ID,
            [{"kind": "issue", "ref": "org-wide", "source": "agent"}],
            owner_team_scope=_TEAM_A,
        )
        advanced = await advance_journeys(
            session,
            _ORG_ID,
            run_id=None,
            pipeline_id=None,
            refs=entries,
            status="complete",
            completed_at=_NOW,
            run_created_at=_NOW,
            owner_team_scope=_TEAM_A,
        )
        await session.commit()

        assert entries
        assert unmatched == 0
        assert advanced == 1
