"""FAR-3028: boot phase ordering on a fresh install.

The database role bootstrap must run BEFORE the app-role connectivity probe,
otherwise a first boot with no app role yet spends the probe's retry backoff
(three attempts + 2s/4s sleeps) failing with a password error before
``_run_migrations`` creates the roles anyway.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from farna.api import main


class _StopBootError(Exception):
    """Sentinel raised by a stubbed later boot phase to end the probe."""


@pytest.mark.anyio
async def test_role_bootstrap_precedes_connectivity_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_bootstrap(_settings: object) -> None:
        calls.append("bootstrap")

    async def fake_verify(_settings: object) -> None:
        calls.append("verify")

    async def stop(_settings: object) -> None:
        raise _StopBootError

    monkeypatch.setattr(main, "_run_bootstrap", fake_bootstrap)
    monkeypatch.setattr(main, "_verify_db_connectivity", fake_verify)
    monkeypatch.setattr(main, "_run_migrations", stop)

    with pytest.raises(_StopBootError):
        await main._run_boot_guards_and_seeds(MagicMock())

    assert calls == ["bootstrap", "verify"]
