from __future__ import annotations

import logging

import pytest

import tests.unit.conftest as _unit_conftest
from tests.helpers.unattributed_persistence_guard import (
    UnitTestUnattributedPersistenceError,
    refuse_unattributed_persistence,
)


def test_guard_fixture_is_autouse() -> None:
    assert _unit_conftest._guard_unattributed_persistence._fixture_function_marker.autouse is True
    assert _unit_conftest._restore_root_logging._fixture_function_marker.autouse is True


def test_guard_fixture_replaces_unattributed_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import logging_config as logging_config_mod

    _unit_conftest._guard_unattributed_persistence.__wrapped__(monkeypatch)

    assert logging_config_mod._get_unattributed_session_factory is refuse_unattributed_persistence
    with pytest.raises(UnitTestUnattributedPersistenceError):
        logging_config_mod._get_unattributed_session_factory()


def test_guard_fixture_leaves_general_system_session_factory_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.api.dependencies as deps

    factory_before = deps.get_or_create_system_session_factory
    session_factory_before = deps._SYSTEM_SESSION_FACTORY
    _unit_conftest._guard_unattributed_persistence.__wrapped__(monkeypatch)

    assert deps.get_or_create_system_session_factory is factory_before
    assert deps._SYSTEM_SESSION_FACTORY is session_factory_before


def test_guard_fixture_honours_deps_factory_double(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.api.dependencies as deps
    from farna.core import logging_config as logging_config_mod

    _unit_conftest._guard_unattributed_persistence.__wrapped__(monkeypatch)
    sentinel = object()
    monkeypatch.setattr(deps, "get_or_create_system_session_factory", lambda: sentinel)

    assert logging_config_mod._get_unattributed_session_factory() is sentinel


def test_restore_root_logging_reverts_leaked_handlers_and_level() -> None:
    root = logging.getLogger()
    generator = _unit_conftest._restore_root_logging.__wrapped__()
    next(generator)
    handlers_before = list(root.handlers)
    level_before = root.level
    leaked = logging.NullHandler()
    try:
        root.addHandler(leaked)
        root.setLevel(logging.CRITICAL)
        with pytest.raises(StopIteration):
            next(generator)
    finally:
        generator.close()

    assert leaked not in root.handlers
    assert root.handlers == handlers_before
    assert root.level == level_before
