"""Architecture pin: the unit suite's unattributed-persistence guard and logging restore.

``tests/unit/conftest.py`` installs an autouse seam guard via
``tests.helpers.unattributed_persistence_guard.install_unattributed_persistence_guard``
in ``_provisioned_system_engine`` so the unattributed error-persistence path
never dials the provisioned system database URL from a unit test (FAR-3820). It
also restores root logging handlers and level after every unit test via
``_restore_root_logging``. These tests pin the guard, that the general system
session factory stays untouched, that an explicit test double on the
dependencies factory is honoured, the gate ordering that keeps the import gate
intact, and the logging restore behaviour.

``tests/architecture/`` is used deliberately: it is outside ``tests/unit/``, so
the unit-level autouse fixtures are not active here; the fixture functions are
invoked directly with a synthetic request node instead.
"""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path

import pytest

import tests.unit.conftest as _unit_conftest
from tests.helpers.unattributed_persistence_guard import (
    UnitTestUnattributedPersistenceError,
    refuse_unattributed_persistence,
)

_FAKE_MODNAME = "unattributed_persistence_guard_probe"


def _fake_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> types.SimpleNamespace:
    """Synthetic FixtureRequest whose node module resolves to *source*."""
    path = tmp_path / f"{_FAKE_MODNAME}.py"
    path.write_text(source, encoding="utf-8")
    module = types.ModuleType(_FAKE_MODNAME)
    module.__file__ = str(path)
    monkeypatch.setitem(sys.modules, _FAKE_MODNAME, module)
    node = types.SimpleNamespace(obj=types.SimpleNamespace(__module__=_FAKE_MODNAME))
    return types.SimpleNamespace(node=node)


def test_provisioned_engine_installs_unattributed_persistence_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fixture patches the seam and the refusal raises by name."""
    from farna.core import logging_config as logging_config_mod

    request = _fake_request(tmp_path, monkeypatch, "from farna.api.main import app\n")

    _unit_conftest._provisioned_system_engine.__wrapped__(request, monkeypatch)

    assert logging_config_mod._get_unattributed_session_factory is refuse_unattributed_persistence
    with pytest.raises(UnitTestUnattributedPersistenceError):
        logging_config_mod._get_unattributed_session_factory()


def test_provisioned_engine_leaves_general_system_session_factory_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard is scoped: general route system sessions are not replaced."""
    import farna.api.dependencies as deps

    request = _fake_request(tmp_path, monkeypatch, "from farna.api.main import app\n")
    factory_before = deps._SYSTEM_SESSION_FACTORY

    _unit_conftest._provisioned_system_engine.__wrapped__(request, monkeypatch)

    assert deps._SYSTEM_SESSION_FACTORY is factory_before


def test_guard_honours_an_explicit_deps_factory_double(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test that swaps the deps factory for a double is passed through."""
    import farna.api.dependencies as deps
    from farna.core import logging_config as logging_config_mod

    request = _fake_request(tmp_path, monkeypatch, "from farna.api.main import app\n")
    _unit_conftest._provisioned_system_engine.__wrapped__(request, monkeypatch)
    sentinel = object()
    monkeypatch.setattr(deps, "get_or_create_system_session_factory", lambda: sentinel)

    assert logging_config_mod._get_unattributed_session_factory() is sentinel


def test_provisioned_engine_skip_path_does_not_import_dependencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate returns before the guard import, so the skip path stays clean."""
    request = _fake_request(tmp_path, monkeypatch, "value = 1\n")
    for marker in _unit_conftest._AUTH_STACK_MARKERS:
        monkeypatch.delitem(sys.modules, marker, raising=False)

    _unit_conftest._provisioned_system_engine.__wrapped__(request, monkeypatch)

    assert "farna.api.dependencies" not in sys.modules
    assert _unit_conftest._AUTH_DEPS_MODULE not in sys.modules


def test_restore_root_logging_reverts_leaked_handlers_and_level() -> None:
    """The restore fixture rewinds root logging mutations after a test."""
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
