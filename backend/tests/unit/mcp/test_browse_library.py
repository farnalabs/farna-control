"""Unit tests for the search_library MCP tool (formerly browse_library)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.db.crud.base import PageResult
from farna.db.models.base import Base
from farna.db.models.library_primitive import LibraryPrimitive


def _make_mock_primitive(
    pid: str,
    name: str = "Test Primitive",
    description: str | None = "A test primitive",
    primitive_type: str = "schema",
    version: str = "1.0",
    average_rating: float | None = 4.5,
    tags: list[str] | None = None,
) -> MagicMock:
    p = MagicMock()
    p.id = pid
    p.name = name
    p.description = description
    p.primitive_type = primitive_type
    p.version = version
    p.average_rating = average_rating
    p.tags = tags or []
    return p


def _db_primitive(org_id: uuid.UUID, primitive_type: str, slug: str) -> LibraryPrimitive:
    """A local library row with the registry-style fields NULL (source=local)."""
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=org_id,
        source="local",
        primitive_type=primitive_type,
        name=slug,
        slug=slug,
        description=None,
        author="tester",
        version="1.0",
        tags=[],
        content_json={},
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


class TestSearchLibrary:
    pytestmark = pytest.mark.asyncio

    def _auth_ctx(
        self,
        org_id: str = "00000000-0000-0000-0000-000000000001",
        role: str = "viewer",
        node_allowed_tools: list[str] | None = None,
    ) -> None:
        """Seed the request ContextVars an authenticated MCP handler reads.

        Auth re-validation is patched separately per test; here we mirror the
        middleware's context so the REAL ``_check_agent_tool_scope`` gate runs
        against a live role + node ``capability_scope.allowed_tools`` (FAR-436).
        """
        from farna.api.mcp_server import _ctx_node_allowed_tools as _node_tools
        from farna.api.mcp_server import _ctx_org_id as _org
        from farna.api.mcp_server import _ctx_role as _role
        from farna.api.mcp_server import _ctx_team_id as _team

        _org.set(org_id)
        _role.set(role)
        _node_tools.set(node_allowed_tools)
        # These cases are org-wide callers (no team-scoped credential), so the
        # listing must carry no team boundary.
        _team.set(None)

    async def test_returns_formatted_items(self) -> None:
        from farna.api.mcp_server import search_library

        mock_items = [
            _make_mock_primitive(
                pid="00000000-0000-0000-0000-000000000001",
                name="PRD Input Schema",
                primitive_type="schema",
                tags=["schema", "prd"],
            ),
            _make_mock_primitive(
                pid="00000000-0000-0000-0000-000000000002",
                name="PRD Ingestion Agent",
                description="Ingests PRD documents",
                primitive_type="agent",
                average_rating=None,
                tags=["agent", "prd"],
            ),
        ]
        page_result = PageResult(
            items=mock_items,
            total=2,
            page=1,
            page_size=20,
            next_cursor=None,
            has_more=False,
        )

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=page_result,
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library()

        mock_list.assert_called_once()
        assert result == {
            "items": [
                {
                    "id": "00000000-0000-0000-0000-000000000001",
                    "name": "PRD Input Schema",
                    "description": "A test primitive",
                    "type": "schema",
                    "version": "1.0",
                    "average_rating": 4.5,
                    "tags": ["schema", "prd"],
                },
                {
                    "id": "00000000-0000-0000-0000-000000000002",
                    "name": "PRD Ingestion Agent",
                    "description": "Ingests PRD documents",
                    "type": "agent",
                    "version": "1.0",
                    "average_rating": None,
                    "tags": ["agent", "prd"],
                },
            ],
            "total": 2,
            "next_cursor": None,
            "has_more": False,
        }

    async def test_returns_empty_list_when_no_results(self) -> None:
        from farna.api.mcp_server import search_library

        page_result = PageResult(
            items=[],
            total=0,
            page=1,
            page_size=20,
            next_cursor=None,
            has_more=False,
        )

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=page_result,
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library()

        mock_list.assert_called_once()
        assert result == {
            "items": [],
            "total": 0,
            "next_cursor": None,
            "has_more": False,
        }

    async def test_passes_filter_params(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=PageResult(items=[], total=0, page=1, page_size=10),
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            await search_library(
                primitive_type="agent",
                search="test",
                cursor="abc123",
                limit=10,
            )

        mock_list.assert_called_once_with(
            mock_session.return_value.__aenter__.return_value,
            "00000000-0000-0000-0000-000000000001",
            primitive_type="agent",
            # FAR-2884: a supplied single type must win over the visibility
            # list (``list_primitives`` gives ``primitive_types`` precedence,
            # so passing both silently ignored the requested type).
            primitive_types=None,
            search="test",
            page=1,
            page_size=10,
            cursor="abc123",
            # ADR 070 §5: the caller's team boundary rides into the listing, so
            # a team-scoped key cannot list another team's private primitives.
            # This caller has no team boundary (org-wide key / user JWT).
            team_id=None,
        )

    async def test_primitive_type_filter_returns_only_that_type(self) -> None:
        """FAR-2884: a single-type filter must not leak another type's rows.

        Drives the REAL ``list_primitives`` against in-memory SQLite with one
        ``agent`` and one ``schema`` row seeded. Before the fix the MCP tool
        passed the full visibility list as ``primitive_types``, which wins over
        ``primitive_type`` inside ``list_primitives``, so an ``agent`` search
        returned the schema row (and every non-agent built-in).
        """
        from farna.api.mcp_server import _ctx_org_id, search_library

        org_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        engine = create_async_engine("sqlite+aiosqlite://")
        org_token = None
        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda sync_connection: Base.metadata.create_all(
                        sync_connection,
                        tables=[LibraryPrimitive.__table__],
                    )
                )
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                agent = _db_primitive(org_id, "agent", "leak-agent")
                schema = _db_primitive(org_id, "schema", "leak-schema")
                session.add_all([agent, schema])
                await session.commit()

                session_context = AsyncMock()
                session_context.__aenter__ = AsyncMock(return_value=session)
                session_context.__aexit__ = AsyncMock(return_value=False)

                self._auth_ctx()
                org_token = _ctx_org_id.set(org_id)
                with (
                    patch("farna.api.mcp_server.validate_current_auth", return_value=True),
                    patch("farna.api.mcp_server._session", return_value=session_context),
                    patch("farna.api.mcp_server.get_settings", return_value=MagicMock(dev_mode=False)),
                ):
                    filtered = await search_library(primitive_type="agent")
                    unfiltered = await search_library()
        finally:
            if org_token is not None:
                _ctx_org_id.reset(org_token)
            await engine.dispose()

        # A filtered call returns only rows of the requested type.
        assert {item["type"] for item in filtered["items"]} == {"agent"}
        filtered_ids = {item["id"] for item in filtered["items"]}
        assert str(agent.id) in filtered_ids
        # A filter for one type does not return another type's rows.
        assert str(schema.id) not in filtered_ids
        # An unfiltered call still returns the full set.
        unfiltered_ids = {item["id"] for item in unfiltered["items"]}
        assert {str(agent.id), str(schema.id)} <= unfiltered_ids

    async def test_uses_default_limit_of_20(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=PageResult(items=[], total=0, page=1, page_size=20),
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            await search_library()

        _, kwargs = mock_list.call_args
        assert kwargs["page_size"] == 20

    async def test_rejects_expired_token(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx()
        with patch("farna.api.mcp_server.validate_current_auth", return_value=False):
            result = await search_library()

        assert result == {
            "error": "auth_expired",
            "detail": "Token revoked or expired - re-authenticate",
        }

    async def test_authenticated_viewer_browses(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx(role="viewer")
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=PageResult(items=[], total=0, page=1, page_size=20),
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library()

        assert "insufficient_scope" not in result
        # The library-browse surface is a read at the viewer floor: the tool
        # must still perform its work — not just avoid raising.
        mock_list.assert_called_once()
        assert not result["items"]
        assert result["total"] == 0

    async def test_out_of_scope_node_denied_insufficient_scope(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx(
            role="runner",
            node_allowed_tools=["trigger_pipeline"],
        )
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                return_value=PageResult(items=[], total=0, page=1, page_size=20),
            ) as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library()

        # The FAR-436 node capability_scope.allowed_tools narrowing excludes
        # the library-browse tool, so the centralized scope gate denies the call
        # at the handler before any DB read/seam is touched.
        assert result.get("error") == "insufficient_scope", result
        assert "search_library" in result.get("detail", "")
        mock_list.assert_not_called()

    async def test_error_handling(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch(
                "farna.api.mcp_server.list_primitives",
                side_effect=RuntimeError("DB connection lost"),
            ),
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library()

        assert result == {
            "error": "server_error",
            "detail": "Failed to search library",
        }

    async def test_lifecycle_map_type_filter_is_empty_for_ordinary_caller(self) -> None:
        from farna.api.mcp_server import search_library

        self._auth_ctx(role="viewer")
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server.get_settings", return_value=MagicMock(dev_mode=False)),
            patch("farna.api.mcp_server._session") as mock_session,
            patch("farna.api.mcp_server.list_primitives") as mock_list,
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await search_library(primitive_type="lifecycle_map")

        assert result == {"items": [], "total": 0, "next_cursor": None, "has_more": False}
        mock_list.assert_not_called()

    async def test_internal_operator_searches_every_primitive_type(self) -> None:
        from farna.api.mcp_server import _ctx_key_grants, search_library

        self._auth_ctx(role="operator")
        _ctx_key_grants.set(frozenset({"library.search.in_dev", "resource.read_only"}))
        try:
            with (
                patch("farna.api.mcp_server.validate_current_auth", return_value=True),
                patch("farna.api.mcp_server.get_settings", return_value=MagicMock(dev_mode=True)),
                patch("farna.api.mcp_server._session") as mock_session,
                patch(
                    "farna.api.mcp_server.list_primitives",
                    return_value=PageResult(items=[], total=0, page=1, page_size=20),
                ) as mock_list,
            ):
                mock_session.return_value.__aenter__.return_value = AsyncMock()
                await search_library()
        finally:
            _ctx_key_grants.set(None)

        assert mock_list.await_args is not None
        assert mock_list.await_args.kwargs["primitive_types"] is None


class TestCopyLibraryPrimitiveAirGap:
    pytestmark = pytest.mark.asyncio

    def _auth_ctx(self) -> None:
        """Seed the MCP ContextVars for a runner (library.copy requires runner)."""
        from farna.api.mcp_server import _ctx_node_allowed_tools, _ctx_org_id, _ctx_role, _ctx_team_id

        _ctx_org_id.set("00000000-0000-0000-0000-000000000001")
        _ctx_role.set("runner")
        _ctx_node_allowed_tools.set(None)
        _ctx_team_id.set(None)

    async def test_air_gap_refusal_is_a_policy_refusal_not_a_server_error(self) -> None:
        """FAR-1784: an air-gap refusal maps to ``air_gap_refused``, not server_error."""
        from farna.api.mcp_server import copy_library_primitive
        from farna.core.library_service import AirGapIntegrationImportError

        self._auth_ctx()
        with (
            patch("farna.api.mcp_server.validate_current_auth", return_value=True),
            patch("farna.api.mcp_server._session") as mock_session,
            patch("farna.api.mcp_server.get_primitive", return_value=None),
            patch(
                "farna.api.mcp_server.library_copy_to_adapt",
                side_effect=AirGapIntegrationImportError("Integration 'Slack Cloud' cannot be imported while air-gap mode is on"),
            ),
        ):
            mock_session.return_value.__aenter__.return_value = AsyncMock()
            result = await copy_library_primitive(primitive_id="00000000-0000-0000-0000-000000000001")

        assert result["error"] == "air_gap_refused"
        assert "air-gap mode is on" in result["detail"]
