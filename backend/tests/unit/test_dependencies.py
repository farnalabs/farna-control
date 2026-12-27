"""Unit tests for api/dependencies.py — engine creation, session management, plan context."""

import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import ProgrammingError


class TestGetOrCreateEngine:
    """Test engine creation with pool config.

    Since dist/cleanup-engine-unify, ``get_or_create_engine`` delegates to
    ``farna.db.session.get_shared_engine`` — the assertions below exercise the
    REAL unified path (get_or_create_engine -> get_shared_engine ->
    _build_engine -> create_async_engine) instead of a separate API-local
    factory.
    """

    def setup_method(self):
        import farna.api.dependencies as deps
        import farna.db.session as session_mod

        deps._engine = None
        session_mod._shared_engine = None

    def teardown_method(self):
        """Never leak a patched engine singleton into the rest of the suite.

        ``get_or_create_engine`` caches through ``farna.db.session.get_shared_engine``,
        so a test that builds an engine while ``create_async_engine`` is patched
        would otherwise leave that auto ``MagicMock`` in the process-global
        singleton. A later test that drives the REAL ``create_run`` then runs
        the DB capacity probe against it: the mock's ``scalar_one()`` returns a
        never-awaited coroutine, which surfaces as a
        ``PytestUnraisableExceptionWarning`` failure on an unrelated test.
        """
        import farna.api.dependencies as deps
        import farna.db.session as session_mod

        deps._engine = None
        session_mod._shared_engine = None

    def test_engine_with_postgres_pool_config(self):
        """Postgres backends get pool_pre_ping, pool_size, max_overflow, pool_recycle, pool_timeout."""
        from farna.api.dependencies import get_or_create_engine

        settings = MagicMock()
        settings.db = "postgres"
        settings.database_url = "postgresql+asyncpg://u:p@localhost/db"
        # FAR-1524: pool_recycle is settings-driven (db_pool_recycle_seconds),
        # default 1500s — below the Fly HAProxy 30m session window.
        settings.db_pool_recycle_seconds = 1500

        with (
            patch("farna.db.session.get_settings", return_value=settings),
            patch("farna.db.session.create_async_engine") as mock_create,
        ):
            get_or_create_engine(settings)
            mock_create.assert_called_once()
            kw = mock_create.call_args[1]
            assert kw["pool_pre_ping"] is True
            assert kw["pool_size"] == 20
            assert kw["max_overflow"] == 10
            assert kw["pool_recycle"] == 1500
            assert kw["pool_recycle"] < 1800  # FAR-1524: under the HAProxy 30m window
            assert kw["pool_timeout"] == 30
            assert kw["connect_args"]["timeout"] == 10

    def test_engine_with_sqlite_skips_pool_config(self):
        """SQLite backends skip pool settings (not supported by pysqlite)."""
        from farna.api.dependencies import get_or_create_engine

        settings = MagicMock()
        settings.db = "sqlite"
        settings.database_url = "sqlite+aiosqlite:///./test.db"

        with (
            patch("farna.db.session.get_settings", return_value=settings),
            patch("farna.db.session.create_async_engine") as mock_create,
        ):
            get_or_create_engine(settings)
            kw = mock_create.call_args[1]
            assert "pool_size" not in kw
            assert "max_overflow" not in kw
            assert "pool_recycle" not in kw
            assert "pool_timeout" not in kw
            assert kw["pool_pre_ping"] is True

    def test_engine_connect_args_includes_timeout_for_all_backends(self):
        """All backends get connect_args with timeout=10."""
        from farna.api.dependencies import get_or_create_engine

        settings = MagicMock()
        settings.db = "sqlite"
        settings.database_url = "sqlite+aiosqlite:///./test.db"

        with (
            patch("farna.db.session.get_settings", return_value=settings),
            patch("farna.db.session.create_async_engine") as mock_create,
        ):
            get_or_create_engine(settings)
            kw = mock_create.call_args[1]
            assert kw["connect_args"]["timeout"] == 10

    def test_engine_is_singleton(self):
        """get_or_create_engine returns the same engine on second call."""
        import farna.api.dependencies as deps
        from farna.api.dependencies import get_or_create_engine

        deps._engine = None

        settings = MagicMock()
        settings.db = "postgres"
        settings.database_url = "postgresql+asyncpg://u:p@localhost/db"

        with (
            patch("farna.db.session.get_settings", return_value=settings),
            patch("farna.db.session.create_async_engine") as mock_create,
        ):
            engine1 = get_or_create_engine(settings)
            engine2 = get_or_create_engine(settings)
            mock_create.assert_called_once()
            assert engine1 is engine2


class TestGetDbSession:
    """Test get_db_session async generator."""

    @pytest.mark.asyncio
    async def test_yields_session_on_success(self):
        """Happy path: session is yielded and usable."""
        from farna.api.dependencies import get_db_session

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        mock_factory = MagicMock()
        mock_factory.return_value = mock_session

        gen = get_db_session(factory=mock_factory)
        session = await gen.__anext__()
        assert session is mock_session

        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()

    @pytest.mark.asyncio
    async def test_programming_error_converted_to_501(self):
        """ProgrammingError raised during session use is converted to HTTPException 501."""
        from fastapi import HTTPException

        from farna.api.dependencies import get_db_session

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        mock_factory = MagicMock()
        mock_factory.return_value = mock_session

        gen = get_db_session(factory=mock_factory)
        await gen.__anext__()

        with pytest.raises(HTTPException) as exc_info:
            await gen.athrow(ProgrammingError("stmt", "params", "orig"))
        assert exc_info.value.status_code == 501
        assert "Run database migrations" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_non_programming_error_propagates(self):
        """Non-ProgrammingError exceptions propagate through unchanged."""
        from farna.api.dependencies import get_db_session

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        mock_factory = MagicMock()
        mock_factory.return_value = mock_session

        gen = get_db_session(factory=mock_factory)
        await gen.__anext__()

        with pytest.raises(RuntimeError, match="test error"):
            await gen.athrow(RuntimeError("test error"))

    @pytest.mark.asyncio
    async def test_teardown_awaits_deferred_refusal_audit_drain(self, monkeypatch):
        """The session boundary awaits the session's deferred refusal-audit drain."""
        import farna.composition_root.binding_validation as binding_validation
        from farna.api.dependencies import get_db_session

        drain = AsyncMock()
        monkeypatch.setattr(binding_validation, "drain_pending_capability_refusal_audits", drain)
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        mock_factory = MagicMock()
        mock_factory.return_value = mock_session

        gen = get_db_session(factory=mock_factory)
        session = await gen.__anext__()
        assert session is mock_session
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()
        drain.assert_awaited_once_with(mock_session)

    @pytest.mark.asyncio
    async def test_teardown_skips_drain_when_session_factory_raises(self, monkeypatch):
        import farna.composition_root.binding_validation as binding_validation
        from farna.api.dependencies import get_db_session

        drain = AsyncMock()
        monkeypatch.setattr(binding_validation, "drain_pending_capability_refusal_audits", drain)
        failing_factory = MagicMock(side_effect=RuntimeError("engine unavailable"))
        gen = get_db_session(factory=failing_factory)
        with pytest.raises(RuntimeError, match="engine unavailable"):
            await gen.__anext__()
        drain.assert_not_awaited()


class TestPgConnectionString:
    """Test pg_connection_string URL transformation (FAR-1426).

    The helper strips the SQLAlchemy driver prefix and NEVER forces an
    sslmode: an explicit sslmode is preserved, and a URL without one is
    returned unchanged so the driver applies its own default (libpq
    ``prefer`` — TLS with plaintext fallback).
    """

    @pytest.mark.parametrize(
        ("input_url", "expected"),
        [
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db",
                "postgresql://user:pass@localhost/db",
                id="asyncpg_prefix_no_sslmode_not_forced",
            ),
            pytest.param(
                "postgresql+psycopg://user:pass@localhost/db",
                "postgresql://user:pass@localhost/db",
                id="psycopg_prefix_no_sslmode_not_forced",
            ),
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db?sslmode=require",
                "postgresql://user:pass@localhost/db?sslmode=require",
                id="preserves_sslmode_require",
            ),
            pytest.param(
                "postgresql://user:pass@localhost/db",
                "postgresql://user:pass@localhost/db",
                id="noop_for_plain_postgresql",
            ),
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db?connect_timeout=10",
                "postgresql://user:pass@localhost/db?connect_timeout=10",
                id="preserves_existing_query_params_without_forcing_sslmode",
            ),
            pytest.param(
                "postgresql+psycopg://user:pass@localhost:5432/mydb?sslmode=require&connect_timeout=30",
                "postgresql://user:pass@localhost:5432/mydb?sslmode=require&connect_timeout=30",
                id="multiple_existing_params_sslmode",
            ),
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db?sslmode=disable",
                "postgresql://user:pass@localhost/db?sslmode=disable",
                id="already_disabled_preserved",
            ),
        ],
    )
    def test_pg_connection_string(self, input_url: str, expected: str) -> None:
        from farna.api.dependencies import pg_connection_string

        result = pg_connection_string(input_url)
        assert result == expected

    @pytest.mark.parametrize(
        "input_url",
        [
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db",
                id="no_query_string",
            ),
            pytest.param(
                "postgresql+asyncpg://user:pass@localhost/db?connect_timeout=10",
                id="existing_query_string",
            ),
        ],
    )
    def test_pg_connection_string_never_forces_sslmode_disable(self, input_url: str) -> None:
        """Regression (FAR-1426): URLs without an explicit sslmode must not
        be silently downgraded to plaintext — forcing sslmode=disable broke
        real checkpointer connections on TLS-required deployments."""
        from farna.api.dependencies import pg_connection_string

        result = pg_connection_string(input_url)
        assert "sslmode=disable" not in result
        # The driver prefix must still be stripped either way.
        assert "postgresql+asyncpg://" not in result
        assert result.startswith("postgresql://")


def test_importing_scim_rate_limiter_app_has_no_circular_import() -> None:
    """Regression: importing the app must not form a circular import across
    agent_resolution, environment_profile_pinning, team_visibility and graph_validator."""
    script = "from farna.api.main import app\nfrom farna.core.agent_resolution import load_agent_versions\nassert app is not None\nassert callable(load_agent_versions)\n"
    completed = subprocess.run(  # noqa: S603 - fixed argv; the current interpreter, no shell
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
