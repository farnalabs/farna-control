"""Test configuration for SCIM unit tests.

Sets minimal env vars so ``get_settings()`` (called by module-level imports
in ``farna.api.main``) can construct a ``Settings`` instance. Shared
constants and factories live in ``helpers.py``; the SCIM ``audited()`` seams
and the dependency-override lifecycle live here so every SCIM test module
gets them exactly once.
"""

import os
import sys
from collections.abc import AsyncGenerator, Callable, Generator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.unit.scim.helpers import ORG_ID, make_mock_session, make_settings

# The recorded-traffic replay imports the repository-root conformance harness.
_SCRIPTS_DIR = str(Path(__file__).resolve().parents[4] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")


@pytest.fixture(autouse=True)
def stub_scim_audit() -> Generator[None, None, None]:
    """Stub the two audit seams the SCIM routes need in a unit tier without a DB.

    FAR-1472/FAR-3232: the success event is written INSIDE the mutation
    transaction via ``append_machine_audit_event`` (atomicity), and the
    ``audited(...)`` dependency still writes the FAILED-attempt event on a fresh
    ``audit_session``. Both need a database; the unit tier has none, so the
    route-session success append is replaced with an ``AsyncMock`` and the
    fresh audit session with a configured double. The audit-specific tests patch
    ``append_machine_audit_event`` themselves to assert its call.
    """

    from farna.api.main import app
    from farna.core.audit_coverage import audit_session
    from tests.unit.api.mock_session import configure_mock_session

    async def _audit_session() -> AsyncGenerator[AsyncMock, None]:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        yield session

    app.dependency_overrides[audit_session] = _audit_session
    with patch("farna.api.routes.scim.append_machine_audit_event", new=AsyncMock()):
        yield
    app.dependency_overrides.pop(audit_session, None)


@pytest.fixture
def scim_client() -> Generator[Callable[..., TestClient], None, None]:
    """Build a ``TestClient`` with the standard SCIM dependency doubles.

    Tests that need non-default ``Settings`` (no token, no licence, empty
    public URL) or a custom plan context call this instead of editing
    ``app.dependency_overrides`` by hand. Overrides are removed in teardown, so
    a failing assertion cannot leak state into the next test.
    """

    from farna.api.dependencies import _get_engine, get_db_session
    from farna.api.main import app
    from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
    from farna.settings import get_settings

    installed: list[Callable[..., object]] = []

    def _install(
        *,
        settings: Callable[[], object] = make_settings,
        session: MagicMock | None = None,
        principal: bool = True,
        plan_context: Callable[[], object] | None = None,
    ) -> TestClient:
        mock_session = session if session is not None else make_mock_session()

        async def _override_session() -> AsyncGenerator[MagicMock, None]:
            yield mock_session

        overrides: dict[Callable[..., object], Callable[..., object]] = {
            # Wrap the factory: FastAPI inspects the provider's signature, and
            # ``make_settings(**overrides)`` would expose a required ``overrides``
            # query parameter on every route the dependency is attached to.
            get_settings: lambda: settings(),
            get_db_session: _override_session,
            _get_engine: lambda: MagicMock(),
        }
        if principal:
            overrides[get_scim_principal] = lambda: ScimPrincipal(organisation_id=ORG_ID)
        if plan_context is not None:
            overrides[get_scim_plan_context] = plan_context

        for dependency, provider in overrides.items():
            app.dependency_overrides[dependency] = provider
            installed.append(dependency)
        return TestClient(app)

    yield _install
    for dependency in installed:
        app.dependency_overrides.pop(dependency, None)
