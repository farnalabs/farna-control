from types import ModuleType

import pytest


class UnitTestUnattributedPersistenceError(RuntimeError):
    pass


def _is_real_dependency_factory(factory: object) -> bool:
    code = getattr(factory, "__code__", None)
    filename = str(getattr(code, "co_filename", "")).replace("\\", "/")
    return getattr(factory, "__module__", None) == "farna.api.dependencies" and getattr(code, "co_name", None) == "get_or_create_system_session_factory" and filename.endswith("farna/api/dependencies.py")


def refuse_unattributed_persistence() -> object:
    from farna.api import dependencies as deps

    factory = deps.get_or_create_system_session_factory
    if _is_real_dependency_factory(factory):
        raise UnitTestUnattributedPersistenceError("Unit tests must not open a real system session for unattributed error persistence; patch the _get_unattributed_session_factory seam or supply a test double.")
    return factory()


def install_unattributed_persistence_guard(monkeypatch: pytest.MonkeyPatch, logging_config_module: ModuleType) -> None:
    monkeypatch.setattr(logging_config_module, "_get_unattributed_session_factory", refuse_unattributed_persistence)
