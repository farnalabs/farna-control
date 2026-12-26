"""Focused branch coverage for the core readiness evaluation (FAR-1491)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

import pytest

from farna.core import health
from farna.settings import Settings


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
        redis_url="redis://localhost:6379/0",
    )


class _FakeRedis:
    """Minimal Redis double for a stats key read or heartbeat scan."""

    def __init__(
        self,
        *,
        value: bytes | None = None,
        error: BaseException | None = None,
        keys: tuple[bytes, ...] = (),
    ) -> None:
        self._value = value
        self._error = error
        self._keys = keys

    async def get(self, _key: str) -> bytes | None:
        if self._error is not None:
            raise self._error
        return self._value

    def scan_iter(self, match: str = "*", **_kwargs: Any) -> Any:
        assert match

        async def _gen() -> Any:
            for key in self._keys:
                yield key

        return _gen()

    async def aclose(self) -> None:
        return None


def test_break_glass_check_reports_findings_as_degraded() -> None:
    with (
        patch.object(health, "get_settings", return_value=_make_settings()),
        patch.object(health, "break_glass_boot_findings", return_value=[(False, "rotation path degraded")]),
    ):
        result = health._check_break_glass()
    assert result.status == "degraded"
    assert result.detail == "rotation path degraded"


def test_break_glass_check_clean_falls_back_to_default_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(health._break_glass_watchdog, "detail", "")
    with (
        patch.object(health, "get_settings", return_value=_make_settings()),
        patch.object(health, "break_glass_boot_findings", return_value=[]),
    ):
        result = health._check_break_glass()
    assert result.status == "ok"
    assert result.detail == "break-glass boot config clean"


def test_resolve_alembic_ini_falls_back_when_no_candidate_exists() -> None:
    with patch.object(health.Path, "exists", return_value=False):
        result = health._resolve_alembic_ini()
    assert result == health.Path("alembic.ini")


def test_hostname_from_worker_blob_returns_none_on_invalid_json() -> None:
    assert health._hostname_from_worker_blob("not-json") is None


def test_hostnames_from_worker_blobs_skips_empty_and_hostless_blobs() -> None:
    blobs: list[bytes | str | None] = [b"", None, b'{"metadata": {}}', b'{"metadata": {"hostname": "host-a"}}']
    assert health._hostnames_from_worker_blobs(blobs) == {"host-a"}


@pytest.mark.asyncio
async def test_collect_fleet_queues_propagates_cancellation_from_queue_config() -> None:
    with patch.object(health, "_configured_queues", side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
        await health._collect_fleet_queues(_make_settings())


@pytest.mark.asyncio
async def test_check_dispatcher_reconcile_propagates_cancellation() -> None:
    with patch.object(health, "get_settings", return_value=_make_settings()), patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeRedis()), patch.object(health, "read_dispatcher_reconcile_stats", side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
        await health._check_dispatcher_reconcile()


@pytest.mark.asyncio
async def test_sweep_stats_propagates_cancellation() -> None:
    with patch.object(health, "get_settings", return_value=_make_settings()), patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeRedis(error=asyncio.CancelledError())), pytest.raises(asyncio.CancelledError):
        await health._check_stale_run_recovery()


@pytest.mark.asyncio
async def test_sweep_stats_surfaces_error_detail() -> None:
    payload = json.dumps({"last_run_at": "2026-01-01T00:00:00+00:00", "recovered": 1, "error": "sweep_failed", "error_detail": "boom detail"})
    with (
        patch.object(health, "get_settings", return_value=_make_settings()),
        patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeRedis(value=payload.encode())),
    ):
        result = await health._check_stale_run_recovery()
    assert result.status == "degraded"
    assert result.detail is not None
    assert "(boom detail)" in result.detail


@pytest.mark.asyncio
async def test_sweep_stats_reports_missing_last_run_at() -> None:
    payload = json.dumps({"recovered": 2})
    with (
        patch.object(health, "get_settings", return_value=_make_settings()),
        patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeRedis(value=payload.encode())),
    ):
        result = await health._check_stale_run_recovery()
    assert result.status == "degraded"
    assert result.detail == "sweep last_run_at missing"


@pytest.mark.asyncio
async def test_sweep_stats_reports_unparsable_last_run_at() -> None:
    payload = json.dumps({"last_run_at": "not-a-date", "recovered": 2})
    with (
        patch.object(health, "get_settings", return_value=_make_settings()),
        patch("farna.core.health.aioredis.Redis.from_url", return_value=_FakeRedis(value=payload.encode())),
    ):
        result = await health._check_stale_run_recovery()
    assert result.status == "degraded"
    assert result.detail == "sweep last_run_at unparsable"


@pytest.mark.asyncio
async def test_cron_heartbeat_skips_none_raw_value() -> None:
    with patch(
        "farna.core.health.aioredis.Redis.from_url",
        return_value=_FakeRedis(value=None, keys=(b"saq:cron:heartbeat:fire_due_triggers:host",)),
    ):
        fresh, read_failed = await health._read_cron_heartbeat_freshness(_make_settings())
    assert not fresh
    assert not read_failed


@pytest.mark.asyncio
async def test_cron_heartbeat_propagates_cancellation() -> None:
    with (
        patch(
            "farna.core.health.aioredis.Redis.from_url",
            return_value=_FakeRedis(error=asyncio.CancelledError(), keys=(b"saq:cron:heartbeat:fire_due_triggers:host",)),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await health._read_cron_heartbeat_freshness(_make_settings())
