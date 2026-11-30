"""Package-local test isolation for the ``cron_helpers`` unit suite (FAR-1612).

The unit-level ``_far681_any_credential_default`` autouse fixture
(``tests/unit/conftest.py``) imports the entire FastAPI application
(``farna.api.main``) on first use. No test under ``tests/unit/cron_helpers/``
touches the app or its dependency overrides -- they exercise cron scheduling /
dispatcher-reconcile logic entirely against mocks -- so for this package that
import is pure overhead: ~13-25 s of CPU-bound pydantic model construction,
paid again by every fresh test process.

That import is also this suite's dominant, load-sensitive cost. On a busy host
(all agents share the machine) it balloons far past the per-test budget, so a
whole-file run spends most of its wall-clock importing the app before the first
dot is printed -- the shape that reads as a hang. Overriding the fixture with a
no-op for this package removes the app import; behaviour is unchanged because
no module here resolves a FastAPI dependency (verified: the whole
``tests/unit/cron_helpers/`` tree has zero references to ``get_current_user``,
``dependency_overrides``, ``TestClient`` or ``farna.api``).

Caveat (FAR-1229): pytest keys a conftest's autouse-fixture names to the exact
``Package`` node current when that conftest was parsed, so an argv that detours
out of ``tests/unit/cron_helpers/`` and back in -- e.g.
``pytest tests/unit/cron_helpers/a.py tests/unit/test_x.py
tests/unit/cron_helpers/b.py`` -- collects the later file under a fresh node
whose autouse names were never registered, and this shadow silently drops for
it (the app-importing parent fixture returns). Perf-only here -- no
``cron_helpers`` test needs the overrides -- unlike the 401 breakage FAR-1229
describes.
"""

from __future__ import annotations

from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.unit.cron_helpers._helpers import _patch_env


class _NullAsyncSession:
    """Inert async session double for the default DB-seam mocks.

    Shaped as an async context manager (and a sessionmaker call result) so the
    fail-open sweeps that reach ``_open_factory()``/``_open_system_factory()``
    without their own patch run to completion against nothing instead of
    opening an ``asyncpg`` engine.
    """

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def begin(self) -> _NullAsyncSession:
        return self

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        return MagicMock()

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def add(self, *args: Any, **kwargs: Any) -> None:
        return None


def _null_sessionmaker() -> Any:
    """A sessionmaker double that yields ``_NullAsyncSession`` when called."""
    sessionmaker = MagicMock(name="cron_helpers.sessionmaker")
    sessionmaker.return_value = _NullAsyncSession()
    return sessionmaker


@pytest.fixture(autouse=True)
def _cron_helpers_db_seams(request: pytest.FixtureRequest) -> Any:
    """Never let a ``cron_helpers`` unit test open a real DB engine.

    Many tests in this package mock only the seam they drive (often
    ``_open_system_factory``) and call a production path whose *other*
    post-commit helpers (``_record_fact_for_terminalized_run``,
    ``_emit_terminal_run_telemetry``) reach ``_open_factory()``. With no
    Postgres that opened a real asyncpg engine and paid a connect timeout per
    call (FAR-2704: ``test_facts_all_written_under_cap`` took ~43 s and logged
    ``ConnectionRefusedError``), which is pure cost for a unit suite.

    Default: bind both factories to an inert sessionmaker and no-op the two
    post-commit helpers. A test that patches any of these itself still wins --
    its patch is stacked after this fixture. ``_record_fact_for_terminalized_run``
    delegates to the real recorder when the test has swapped in its own
    ``_open_factory`` fake, so the handful of tests that deliberately exercise
    the real recorder keep working unchanged.

    The new-run creation path (``create_run``) also calls
    ``enforce_capacity_gate()``, which measures ``pg_database_size(...)``
    through ``farna.db.capacity._query_used_bytes`` on the process-wide shared
    engine. With no Postgres every such call spent seconds in a refused
    connect (FAR-2704: ``TestCreateRunPauseClassification`` paid ~4 s and one
    ``ConnectionRefusedError`` per case). ``_query_used_bytes`` returning
    ``None`` is the module's own "unknown" outcome -- ``db_capacity_status``
    reports ``used_bytes=0`` / ``capacity_percent=None`` / ``alert_level="ok"``
    and ``capacity_hard_stop`` treats an unknown percent as safe -- i.e. exactly
    what the unreachable-DB path already did, minus the connection attempt.

    A test that genuinely needs the real production path requests the
    ``allow_real_engine`` fixture; it undoes these patches for that test only.
    """
    import farna.core.cron_helpers as ch
    from farna.db import capacity as db_capacity

    default_patch = pytest.MonkeyPatch()

    fake_open = MagicMock(name="cron_helpers._open_factory", return_value=_null_sessionmaker())
    fake_system_open = MagicMock(name="cron_helpers._open_system_factory", return_value=_null_sessionmaker())
    default_patch.setattr(ch, "_open_factory", fake_open)
    # ``test_dispatcher_reconcile_system_url_gate`` asserts that the REAL
    # ``_open_system_factory``/``_get_system_engine`` fails closed (raises)
    # when the system URL is unset -- a path that cannot open an engine. Leave
    # that seam real for those tests; every other module gets the inert mock.
    node_path = getattr(request.node, "path", None)
    if getattr(node_path, "name", "") != "test_dispatcher_reconcile_system_url_gate.py":
        default_patch.setattr(ch, "_open_system_factory", fake_system_open)

    original_record_fact = ch._record_fact_for_terminalized_run

    async def _record_fact_without_real_engine(run_id: Any, org_id: Any) -> None:
        # A test that installs its own factory is exercising the real recorder
        # against that fake; everything else gets the inert no-op.
        if ch._open_factory is not fake_open:
            await original_record_fact(run_id, org_id)

    default_patch.setattr(ch, "_record_fact_for_terminalized_run", _record_fact_without_real_engine)
    default_patch.setattr(ch, "_emit_terminal_run_telemetry", AsyncMock(name="cron_helpers._emit_terminal_run_telemetry"))

    # Never let ``enforce_capacity_gate`` (reached from ``create_run``) open a
    # real connection to measure ``pg_database_size``; ``None`` is its own
    # documented "unknown" result and keeps the gate inert. See the docstring.
    async def _query_used_bytes_unknown(engine: Any, *args: Any, **kwargs: Any) -> None:
        return None

    default_patch.setattr(db_capacity, "_query_used_bytes", _query_used_bytes_unknown)

    vars(request.node)["_cron_helpers_default_db_seams"] = default_patch
    try:
        yield
    finally:
        default_patch.undo()


@pytest.fixture
def allow_real_engine(request: pytest.FixtureRequest) -> Any:
    """Opt a single test out of the default DB-seam mocks (real engine path)."""
    # Ensure the autouse seam fixture is set up (and recorded on the item)
    # before undoing it, regardless of fixture ordering.
    request.getfixturevalue("_cron_helpers_db_seams")
    default_patch = getattr(request.node, "_cron_helpers_default_db_seams", None)
    if default_patch is not None:
        default_patch.undo()
    return default_patch


@pytest.fixture(autouse=True)
def _cron_helpers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the required env (``DATABASE_URL``/``SECRET_KEY``/``FERNET_KEY``)
    for every test in this package.

    Every test here previously repeated a ``(monkeypatch) -> _patch_env(monkeypatch)``
    prologue (~90 sites); the autouse fixture makes it package-wide. Any test that
    still needs to vary a value does it in its own body via ``monkeypatch.setenv``
    (the same MonkeyPatch instance, layered after this fixture).
    """
    _patch_env(monkeypatch)


@pytest.fixture(autouse=True)
def _far681_any_credential_default() -> None:
    """Package-local no-op override of the unit-level app-importing fixture.

    Shadows ``tests/unit/conftest.py``'s same-named autouse fixture for the
    ``cron_helpers`` package only. See the module docstring for why this package
    never needs the FastAPI app or its dependency overrides.
    """
