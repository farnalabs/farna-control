from types import ModuleType

import pytest


class UnitTestUnattributedPersistenceError(RuntimeError):
    pass


def refuse_unattributed_persistence() -> object:
    from farna.api import dependencies as deps

    factory = deps.get_or_create_system_session_factory
    if getattr(factory, "__module__", None) != "farna.api.dependencies" or getattr(factory, "__name__", None) != "get_or_create_system_session_factory":
        return factory()
    raise UnitTestUnattributedPersistenceError("Unit tests must not open a real system session for unattributed error persistence; patch the _get_unattributed_session_factory seam or supply a test double.")


def install_unattributed_persistence_guard(monkeypatch: pytest.MonkeyPatch, logging_config_module: ModuleType) -> None:
    monkeypatch.setattr(logging_config_module, "_get_unattributed_session_factory", refuse_unattributed_persistence)
