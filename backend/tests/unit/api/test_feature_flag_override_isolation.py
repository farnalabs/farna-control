"""Deterministic regression pin for feature-flag override isolation between unit tests.

``FeatureFlagRegistry._overrides`` is a process-global class map. A unit test
that calls ``set_override`` without clearing it leaked that override into a
later plan-bootstrap test in the same xdist worker. The guard is the autouse
``_restore_feature_flag_overrides`` fixture in ``tests/unit/conftest.py``: it
snapshots the map before each test and restores it after.

This pin drives that fixture's generator directly - setup, leaked override,
teardown - so it does not depend on two tests landing on the same xdist worker.
"""

from __future__ import annotations

from collections.abc import Callable, Generator

from farna.core.feature_flags import FeatureFlagRegistry, get_registry
from tests.unit.conftest import _restore_feature_flag_overrides


def _raw_fixture() -> Callable[[], Generator[None, None, None]]:
    return getattr(  # type: ignore[no-any-return]
        _restore_feature_flag_overrides,
        "__wrapped__",
        _restore_feature_flag_overrides,
    )


def test_teardown_discards_a_leaked_override_and_restores_the_baseline() -> None:
    original = dict(FeatureFlagRegistry._overrides)
    FeatureFlagRegistry._overrides.clear()
    FeatureFlagRegistry._overrides["sso"] = False
    try:
        fixture = _raw_fixture()()
        try:
            next(fixture)
            FeatureFlagRegistry._overrides["library_collection"] = True
        finally:
            next(fixture, None)

        assert FeatureFlagRegistry._overrides == {"sso": False}
    finally:
        FeatureFlagRegistry._overrides.clear()
        FeatureFlagRegistry._overrides.update(original)


def test_teardown_refreshes_the_global_registry_flag_state() -> None:
    original = dict(FeatureFlagRegistry._overrides)
    FeatureFlagRegistry._overrides.pop("library_collection", None)
    try:
        registry = get_registry()
        fixture = _raw_fixture()()
        try:
            next(fixture)
            registry.set_override("library_collection", True)
            flag = registry.get_flag("library_collection")
            assert flag is not None
            assert flag.currently_active is True
        finally:
            next(fixture, None)

        flag = registry.get_flag("library_collection")
        assert flag is not None
        assert flag.currently_active is False
        assert "library_collection" not in FeatureFlagRegistry._overrides
    finally:
        FeatureFlagRegistry._overrides.clear()
        FeatureFlagRegistry._overrides.update(original)
        get_registry()._refresh()
