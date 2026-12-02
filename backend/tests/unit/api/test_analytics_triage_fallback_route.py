"""Unit tests for GET /api/v1/analytics/triage-fallback-rate (FAR-2938).

The route is a thin adapter over ``query_fallback_rate``; these tests pin the
window normalisation, the pipeline pass-through, the response mapping and the
typed-error mapping with the query boundary patched out. The metric computation
itself is covered in ``tests/unit/core/test_triage.py``.
"""

from __future__ import annotations

import uuid
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.api.routes import analytics as route
from farna.auth.jwt import TenantPrincipal
from farna.core.analytics.service import AnalyticsDatabaseError
from farna.core.triage import FallbackRate

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000c3")


def _principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="triage-user",
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
    )


class _AsyncContext:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def begin(self) -> _AsyncContext:
        return _AsyncContext()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _factory() -> MagicMock:
    return MagicMock(return_value=_FakeSession())


async def _call(**overrides: Any) -> route.TriageFallbackRateResponse:
    kwargs: dict[str, Any] = {
        "pipeline_id": None,
        "date_from": None,
        "date_to": None,
        "limit": 1000,
        "settings": MagicMock(),
        "principal": _principal(),
        "_": None,
    }
    kwargs.update(overrides)
    with (
        patch.object(route, "_analytics_session_factory", return_value=_factory()),
        patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
        patch.object(
            route,
            "query_fallback_rate",
            new=AsyncMock(return_value=FallbackRate(total=4, fallbacks=1, auto_applied=3, rate=0.25)),
        ),
    ):
        return await route.analytics_triage_fallback_rate(**kwargs)


class TestTriageFallbackRoute:
    async def test_returns_rate_and_counts(self) -> None:
        response = await _call()
        assert isinstance(response, route.TriageFallbackRateResponse)
        assert response.total == 4
        assert response.fallbacks == 1
        assert response.auto_applied == 3
        assert response.rate == pytest.approx(0.25)

    async def test_pipeline_filter_and_window_are_passed_through(self) -> None:
        from datetime import UTC, datetime

        date_from = datetime(2026, 1, 1, tzinfo=UTC)
        date_to = datetime(2026, 2, 1, tzinfo=UTC)
        with (
            patch.object(route, "_analytics_session_factory", return_value=_factory()),
            patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
            patch.object(
                route,
                "query_fallback_rate",
                new=AsyncMock(return_value=FallbackRate(total=0, fallbacks=0, auto_applied=0, rate=None)),
            ) as query,
        ):
            response = await route.analytics_triage_fallback_rate(
                pipeline_id=_PIPELINE,
                date_from=date_from,
                date_to=date_to,
                limit=10,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        kwargs = query.await_args.kwargs
        assert kwargs["pipeline_id"] == _PIPELINE
        assert kwargs["date_from"] == date_from
        assert kwargs["date_to"] == date_to
        assert kwargs["limit"] == 10
        assert response.pipeline_id == str(_PIPELINE)
        assert response.rate is None

    def test_triage_bounds_defaults_to_the_last_30_days(self) -> None:
        effective_from, effective_to = route._triage_bounds(None, None)
        assert effective_to.tzinfo is route.UTC
        assert effective_from.tzinfo is route.UTC
        assert effective_to - effective_from == route.timedelta(days=30)

    def test_triage_bounds_normalises_naive_datetimes_to_utc(self) -> None:
        naive_from = route.datetime(2026, 1, 1)
        naive_to = route.datetime(2026, 2, 1)
        effective_from, effective_to = route._triage_bounds(naive_from, naive_to)
        assert effective_from == route.datetime(2026, 1, 1, tzinfo=route.UTC)
        assert effective_to == route.datetime(2026, 2, 1, tzinfo=route.UTC)
        assert effective_from.tzinfo is route.UTC
        assert effective_to.tzinfo is route.UTC

    async def test_truncation_signal_is_returned(self) -> None:
        with (
            patch.object(route, "_analytics_session_factory", return_value=_factory()),
            patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
            patch.object(
                route,
                "query_fallback_rate",
                new=AsyncMock(return_value=FallbackRate(total=2, fallbacks=1, auto_applied=1, rate=0.5, truncated=True)),
            ),
        ):
            response = await route.analytics_triage_fallback_rate(
                pipeline_id=None,
                date_from=None,
                date_to=None,
                limit=2,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        assert response.truncated is True

    async def test_scoped_team_boundary_is_resolved_and_passed_to_the_query(self) -> None:
        team = uuid.uuid4()
        with (
            patch.object(route, "_analytics_session_factory", return_value=_factory()),
            patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
            patch.object(route, "_resolve_scoped_team_ids", new=AsyncMock(return_value=(team,))) as resolve,
            patch.object(
                route,
                "query_fallback_rate",
                new=AsyncMock(return_value=FallbackRate(total=1, fallbacks=1, auto_applied=0, rate=1.0)),
            ) as query,
        ):
            await route.analytics_triage_fallback_rate(
                pipeline_id=None,
                date_from=None,
                date_to=None,
                limit=10,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        resolve.assert_awaited_once()
        assert query.await_args.kwargs["team_ids"] == (team,)

    async def test_inverted_window_maps_to_422(self) -> None:
        with pytest.raises(HTTPException) as excinfo:
            await route.analytics_triage_fallback_rate(
                pipeline_id=None,
                date_from=route.datetime(2026, 2, 1, tzinfo=route.UTC),
                date_to=route.datetime(2026, 1, 1, tzinfo=route.UTC),
                limit=10,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        assert excinfo.value.status_code == 422

    async def test_database_error_maps_to_503(self) -> None:
        with (
            patch.object(route, "_analytics_session_factory", return_value=_factory()),
            patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
            patch.object(
                route,
                "query_fallback_rate",
                new=AsyncMock(side_effect=AnalyticsDatabaseError("db down")),
            ),
            pytest.raises(HTTPException) as excinfo,
        ):
            await route.analytics_triage_fallback_rate(
                pipeline_id=None,
                date_from=None,
                date_to=None,
                limit=10,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        assert excinfo.value.status_code == 503

    async def test_http_exception_is_reraised_unchanged(self) -> None:
        with (
            patch.object(route, "_analytics_session_factory", return_value=_factory()),
            patch.object(route, "set_rls_org", new=AsyncMock(return_value=None)),
            patch.object(
                route,
                "query_fallback_rate",
                new=AsyncMock(side_effect=HTTPException(status_code=404, detail="gone")),
            ),
            pytest.raises(HTTPException) as excinfo,
        ):
            await route.analytics_triage_fallback_rate(
                pipeline_id=None,
                date_from=None,
                date_to=None,
                limit=10,
                settings=MagicMock(),
                principal=_principal(),
                _=None,
            )
        assert excinfo.value.status_code == 404
