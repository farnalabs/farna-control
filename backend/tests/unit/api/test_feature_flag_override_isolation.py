"""Deterministic regression pin for FeatureFlagRegistry override isolation.

The merge train's backend-unit shard 1 failed because a test called
``FeatureFlagRegistry.set_override("library_collection", True)`` and never
cleared the class-level map; a later test on the same xdist worker saw the
flag active while asserting the default-OFF plan payload. The guard is the
autouse ``_restore_feature_flag_overrides`` fixture in ``tests/unit/conftest.py``:
it snapshots ``_overrides`` before each test and restores the baseline after.

This pin drives the fixture's generator directly - setup, leaked override,
teardown - rather than relying on two separate tests running in sequence,
because CI runs unit tests with ``-n 2 --dist worksteal`` which can place
sibling tests on different workers.
"""

from __future__ import annotations

from collections.abc import Callable, Generator

from farna.core.feature_flags import FeatureFlagRegistry
from tests.unit.conftest import _restore_feature_flag_overrides


def _raw_fixture() -> Callable[[], Generator[None, None, None]]:
    return getattr(  # type: ignore[no-any-return]
        _restore_feature_flag_overrides,
        "__wrapped__",
        _restore_feature_flag_overrides,
    )


def test_teardown_discards_a_leaked_override_and_restores_the_baseline() -> None:
    FeatureFlagRegistry._overrides.clear()
    FeatureFlagRegistry._overrides["sso"] = False
    try:
        fixture = _raw_fixture()()
        try:
            next(fixture)
            FeatureFlagRegistry._overrides["library_collection"] = True
            assert FeatureFlagRegistry._overrides.get("library_collection") is True
        finally:
            next(fixture, None)

        assert FeatureFlagRegistry._overrides.get("library_collection") is None
        assert FeatureFlagRegistry._overrides == {"sso": False}
    finally:
        FeatureFlagRegistry._overrides.clear()
