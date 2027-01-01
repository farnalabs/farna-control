"""Readiness sub-check for schema/release alignment (ADR 072, FAR-3205).

The sub-check reports ``ok`` when the database is at this release, ``degraded``
with the direction and release distance in every other readable case, and
NEVER ``unavailable`` on skew. An unreadable database release identity is a
distinct undeterminable outcome that advances the ADR 043 Decision 3
consecutive-probe counter and escalates to ``unavailable`` after the grace tier;
a transient read never gates.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

import farna.api.routes.health as route_health_mod
import farna.core.health as health_mod
from farna.api.main import app
from farna.core.health import CheckResult, _check_schema_alignment, evaluate_readiness
from farna.schema_release.db_reader import SchemaReadError
from farna.settings import Settings, get_settings

_DB_URL = "postgresql+asyncpg://localhost/test"
_OTHER_CHECKS = (
    "database",
    "redis",
    "checkpointer",
    "migrations",
    "db_hygiene",
    "saq_workers",
    "system_crons",
    "dispatcher_reconcile",
    "stale_run_recovery",
    "slot_reconciliation",
    "hitl_park_sweep",
    "runner_workspace_reconcile",
    "runner_marker_sweep",
    "runner_health_probe",
    "decision_record_reconcile",
    "legacy_agent_return_sweep",
    "break_glass",
)


def _settings() -> Settings:
    return Settings(
        database_url=_DB_URL,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        redis_url="redis://localhost:6379/0",
    )


def _ok(name: str) -> CheckResult:
    return CheckResult(status="ok", latency_ms=1.0, detail=f"{name} ok")


@pytest.fixture(autouse=True)
def _reset_schema_alignment_counter() -> Any:
    previous_start = health_mod._START_TIME
    health_mod._consecutive_schema_alignment_unreadable_probes = 0
    health_mod._START_TIME = datetime.now(UTC) - timedelta(hours=1)
    yield
    health_mod._consecutive_schema_alignment_unreadable_probes = 0
    health_mod._START_TIME = previous_start


@pytest.fixture(autouse=True)
def _api_contract_warm_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3492: readiness waits on a background OpenAPI build; these route
    tests exercise the schema-alignment sub-check, not that unrelated build."""
    monkeypatch.setattr(route_health_mod, "_api_contract_warm_ready", lambda _app: True)


async def _run_check(
    *,
    database_release: str | None,
    source: str = "schema_release",
    image_release: str = "0.4.10",
    read_error: Exception | None = None,
) -> CheckResult:
    settings = _settings()
    identity_reader = AsyncMock(side_effect=read_error) if read_error is not None else AsyncMock(return_value=(database_release, source))
    with (
        patch("farna.core.health.get_settings", return_value=settings),
        patch("farna.core.health.get_version", return_value=image_release),
        patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
        patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
        patch("farna.core.health._read_runtime_release_identity", identity_reader),
    ):
        return await _check_schema_alignment()


def _patch_other_checks() -> ExitStack:
    stack = ExitStack()
    for name in _OTHER_CHECKS:
        if name == "break_glass":
            # _check_break_glass is a synchronous check.
            stack.enter_context(patch("farna.core.health._check_break_glass", return_value=_ok(name)))
        else:
            stack.enter_context(patch(f"farna.core.health._check_{name}", AsyncMock(return_value=_ok(name))))
    return stack


@pytest.mark.asyncio
async def test_aligned_database_reports_ok() -> None:
    result = await _run_check(database_release="0.4.10")
    assert result.status == "ok"
    assert result.detail is not None
    assert "aligned" in result.detail


@pytest.mark.asyncio
async def test_n_minus_one_image_against_schema_n_is_degraded_with_distance() -> None:
    """An N-1 image reading a database stamped by release N: degraded with
    direction and distance, never unavailable."""
    result = await _run_check(database_release="0.4.10", image_release="0.4.9")
    assert result.status == "degraded"
    assert result.detail is not None
    assert "0.4.10" in result.detail
    assert "0.4.9" in result.detail
    assert "ahead of" in result.detail
    assert "by 1 release(s)" in result.detail
    assert "never unavailable" in result.detail


@pytest.mark.asyncio
async def test_pod_several_releases_behind_reports_distance() -> None:
    result = await _run_check(database_release="0.4.0", image_release="0.4.10")
    assert result.status == "degraded"
    assert result.detail is not None
    assert "behind image release" in result.detail
    assert "behind of" not in result.detail
    assert "by 9 release(s)" in result.detail
    assert "migrates the schema forward" in result.detail


@pytest.mark.asyncio
async def test_skew_never_becomes_unavailable_even_at_a_large_distance() -> None:
    """Skew is degraded at every readable distance - never a 503."""
    for _ in range(6):
        result = await _run_check(database_release="0.9.0", image_release="0.4.10")
        assert result.status == "degraded"
        assert result.status != "unavailable"
        assert result.detail is not None
        assert "ahead of" in result.detail


@pytest.mark.asyncio
async def test_unreadable_identity_degrades_then_escalates_at_the_grace_tier() -> None:
    """ADR 043 Decision 3: undeterminable is degraded and advances the counter."""
    for probe in range(1, 4):
        result = await _run_check(database_release=None, source="unrecorded")
        assert result.status == "degraded"
        assert result.detail is not None
        assert f"({probe}/4 probes)" in result.detail

    fourth = await _run_check(database_release=None, source="unrecorded")
    assert fourth.status == "unavailable"
    assert fourth.detail is not None
    assert "4 consecutive probes" in fourth.detail


@pytest.mark.asyncio
async def test_transient_read_error_never_gates_and_a_readable_probe_resets_the_counter() -> None:
    first = await _run_check(database_release=None, read_error=SchemaReadError("connection refused"))
    assert first.status == "degraded"
    assert first.detail is not None
    assert "(1/4 probes)" in first.detail

    readable = await _run_check(database_release="0.4.10", image_release="0.4.10")
    assert readable.status == "ok"
    assert health_mod._consecutive_schema_alignment_unreadable_probes == 0

    again = await _run_check(database_release=None, read_error=SchemaReadError("connection refused"))
    assert again.status == "degraded"
    assert again.detail is not None
    assert "(1/4 probes)" in again.detail


@pytest.mark.asyncio
async def test_read_failure_logs_the_traceback(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="farna.core.health"):
        result = await _run_check(database_release=None, read_error=SchemaReadError("connection refused"))
    assert result.status == "degraded"
    record = next(record for record in caplog.records if "_check_schema_alignment read failed" in record.message)
    assert record.exc_info is not None


@pytest.mark.asyncio
async def test_unexpected_exception_propagates_instead_of_masking_a_programming_error() -> None:
    with pytest.raises(RuntimeError, match="bug in the check"):
        await _run_check(database_release=None, read_error=RuntimeError("bug in the check"))
    assert health_mod._consecutive_schema_alignment_unreadable_probes == 0


def test_skew_aggregate_is_ready_http_200_never_unavailable() -> None:
    settings = _settings()
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with (
            _patch_other_checks(),
            patch("farna.core.health.get_settings", return_value=settings),
            patch("farna.core.health.get_version", return_value="0.4.9"),
            patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
            patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
            patch("farna.core.health._read_runtime_release_identity", AsyncMock(return_value=("0.4.10", "schema_release"))),
        ):
            response = TestClient(app).get("/healthz/ready")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        assert body["checks"]["schema_alignment"]["status"] == "degraded"
        detail = body["checks"]["schema_alignment"]["detail"]
        assert detail is not None
        assert "by 1 release(s)" in detail
    finally:
        app.dependency_overrides.clear()


def test_sustained_unreadable_identity_escalates_the_aggregate_to_unavailable() -> None:
    settings = _settings()
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with (
            _patch_other_checks(),
            patch("farna.core.health.get_settings", return_value=settings),
            patch("farna.core.health.get_version", return_value="0.4.10"),
            patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
            patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
            patch("farna.core.health._read_runtime_release_identity", AsyncMock(side_effect=SchemaReadError("connection refused"))),
        ):
            client = TestClient(app)
            first = client.get("/healthz/ready")
            assert first.status_code == 200
            assert first.json()["checks"]["schema_alignment"]["status"] == "degraded"

            for _ in range(3):
                last = client.get("/healthz/ready")
            assert last.status_code == 503
            body = last.json()
            assert body["status"] == "unavailable"
            assert body["checks"]["schema_alignment"]["status"] == "unavailable"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_evaluate_readiness_exposes_schema_alignment_check() -> None:
    with (
        _patch_other_checks(),
        patch("farna.core.health.get_settings", return_value=_settings()),
        patch("farna.core.health.get_version", return_value="0.4.10"),
        patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
        patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
        patch(
            "farna.core.health._read_runtime_release_identity",
            AsyncMock(return_value=("0.4.10", "schema_release")),
        ),
    ):
        result = await evaluate_readiness()
    assert result.checks["schema_alignment"].status == "ok"


def test_rollback_previous_image_stays_ready_with_the_distance_in_detail() -> None:
    """A previous image rolled back onto the newer schema reports the distance
    in readiness detail and stays ready (HTTP 200), never unavailable."""
    settings = _settings()
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with (
            _patch_other_checks(),
            patch("farna.core.health.get_settings", return_value=settings),
            patch("farna.core.health.get_version", return_value="0.4.9"),
            patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
            patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
            patch(
                "farna.core.health._read_runtime_release_identity",
                AsyncMock(return_value=("0.4.10", "schema_release")),
            ),
        ):
            response = TestClient(app).get("/healthz/ready")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        detail = body["checks"]["schema_alignment"]["detail"]
        assert detail is not None
        assert "ahead of" in detail
        assert "by 1 release(s)" in detail
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_timeout_is_degraded_and_counts_as_unreadable() -> None:
    settings = _settings()
    with (
        patch("farna.core.health.get_settings", return_value=settings),
        patch("farna.core.health.get_version", return_value="0.4.10"),
        patch("farna.db.session.get_shared_engine", MagicMock(return_value=MagicMock())),
        patch("farna.core.health._image_head_revision", MagicMock(return_value="0379_schema_release_identity")),
        patch(
            "farna.core.health._read_runtime_release_identity",
            AsyncMock(side_effect=TimeoutError("timed out")),
        ),
    ):
        result = await _check_schema_alignment()
    assert result.status == "degraded"
    assert result.detail is not None
    assert "timed out" in result.detail
    assert "(1/4 probes)" in result.detail


@pytest.mark.asyncio
async def test_unknown_direction_with_a_readable_release_stays_degraded_and_does_not_escalate() -> None:
    """Only genuine read failures or a missing identity advance the grace counter.

    A readable database paired with an uncomparable image release is still skew:
    degraded-only, never unavailable, and it resets any prior unreadable streak.
    """
    unreadable = await _run_check(database_release=None, source="unrecorded")
    assert unreadable.status == "degraded"
    assert health_mod._consecutive_schema_alignment_unreadable_probes == 1

    for _ in range(5):
        result = await _run_check(database_release="not-a-release", image_release="not-an-image")
        assert result.status == "degraded"
        assert result.detail is not None
        assert "not-a-release" in result.detail
        assert "not-an-image" in result.detail
        assert "cannot be ordered" in result.detail
        assert "database release identity unreadable" not in result.detail
        assert "probes)" not in result.detail
        assert health_mod._consecutive_schema_alignment_unreadable_probes == 0


class _AsyncConnectionContext:
    def __init__(self, connection: object) -> None:
        self._connection = connection

    async def __aenter__(self) -> object:
        return self._connection

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_read_runtime_release_identity_delegates_to_the_async_reader() -> None:
    from farna.core import health as health_module

    connection = object()
    engine = MagicMock()
    engine.connect.return_value = _AsyncConnectionContext(connection)
    with patch(
        "farna.core.health.resolve_release_identity_async",
        AsyncMock(return_value=("0.4.10", "this release's head")),
    ) as reader:
        result = await health_module._read_runtime_release_identity(engine, "0.4.10", "0999_untagged")
    assert result == ("0.4.10", "this release's head")
    reader.assert_awaited_once_with(connection, image_release="0.4.10", image_head="0999_untagged")


@pytest.mark.asyncio
async def test_unmapped_head_revision_resolves_to_the_image_release_not_unavailable(tmp_path: Path) -> None:
    """Finding 2: an unmapped head revision with no stamped identity resolves
    via the shipped head wiring and readiness is ok/degraded, never unavailable."""
    import sqlite3

    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "head.db"
    raw = sqlite3.connect(db_path)
    raw.execute("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)")
    raw.execute("INSERT INTO alembic_version VALUES ('0999_untagged_revision')")
    raw.commit()
    raw.close()
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    settings = _settings()
    try:
        with (
            patch("farna.core.health.get_settings", return_value=settings),
            patch("farna.core.health.get_version", return_value="0.4.10"),
            patch("farna.core.health._image_head_revision", MagicMock(return_value="0999_untagged_revision")),
            patch("farna.db.session.get_shared_engine", MagicMock(return_value=async_engine)),
        ):
            for _ in range(5):
                result = await _check_schema_alignment()
                assert result.status == "ok"
                assert result.detail is not None
                assert "aligned" in result.detail
    finally:
        await async_engine.dispose()


def test_image_head_revision_reads_the_cached_single_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health_mod, "_load_repo_heads", lambda _settings: {"0379_schema_release_identity"})
    assert health_mod._image_head_revision(_settings()) == "0379_schema_release_identity"


def test_image_head_revision_is_none_when_ambiguous_or_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health_mod, "_load_repo_heads", lambda _settings: {"head-a", "head-b"})
    assert health_mod._image_head_revision(_settings()) is None

    def _boom(_settings: Settings) -> set[str]:
        raise RuntimeError("tree unreadable")

    monkeypatch.setattr(health_mod, "_load_repo_heads", _boom)
    assert health_mod._image_head_revision(_settings()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_error",
    [OSError("network unreachable"), SQLAlchemyError("database unavailable")],
    ids=["oserror", "sqlalchemy"],
)
async def test_os_and_sqlalchemy_read_failures_count_as_unreadable(read_error: Exception) -> None:
    """Connection-level read errors degrade and advance the grace counter."""
    result = await _run_check(database_release=None, read_error=read_error)
    assert result.status == "degraded"
    assert result.detail is not None
    assert "database release identity unreadable" in result.detail
    assert "(1/4 probes)" in result.detail
    assert health_mod._consecutive_schema_alignment_unreadable_probes == 1
