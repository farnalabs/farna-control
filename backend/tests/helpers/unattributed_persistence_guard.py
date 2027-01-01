"""Guard unattributed error persistence from dialling a real database in unit tests.

The unit suite runs without a real database, but ``_provisioned_system_engine``
presents a provisioned ``system_database_url`` so the fallback predicate reads
False exactly as it does in production. The FAR-3752 unattributed persistence
path in ``logging_config.py`` must not dial it from a unit-test process
(FAR-3820). This guard covers only the ``_get_unattributed_session_factory``
seam so general system-session route tests keep their existing lazy-session
behaviour.
"""

import pytest

UNIT_TEST_UNATTRIBUTED_PERSISTENCE_GUARD_ATTR = "_farna_unit_test_unattributed_persistence_guard"

#: The real ``farna.api.dependencies.get_or_create_system_session_factory``
#: captured when the guard is installed. A test that explicitly replaces that
#: symbol with a double is honoured; only the real factory is refused.
_REAL_DEPS_FACTORY: object | None = None


class UnitTestUnattributedPersistenceError(RuntimeError):
    """Raised when a unit test reaches the real unattributed persistence seam."""


def refuse_unattributed_persistence() -> object:
    """Refuse the real system session factory for unattributed persistence.

    A test that has replaced ``farna.api.dependencies.get_or_create_system_session_factory``
    with its own double receives that double; calling the real factory is the
    unit-suite defect this guard exists to stop.
    """
    from farna.api import dependencies as deps

    factory: object = deps.get_or_create_system_session_factory
    real_factory = _REAL_DEPS_FACTORY
    if real_factory is not None and factory is not real_factory:
        return factory()
    raise UnitTestUnattributedPersistenceError("Unit tests must not open a real system session for unattributed error persistence; override or patch the _get_unattributed_session_factory seam, or supply a test double.")


setattr(refuse_unattributed_persistence, UNIT_TEST_UNATTRIBUTED_PERSISTENCE_GUARD_ATTR, True)


def install_unattributed_persistence_guard(monkeypatch: pytest.MonkeyPatch, logging_config_module: object) -> None:
    """Replace the unattributed persistence session-factory seam with the refusal guard."""
    global _REAL_DEPS_FACTORY
    from farna.api import dependencies as deps

    _REAL_DEPS_FACTORY = deps.get_or_create_system_session_factory
    monkeypatch.setattr(logging_config_module, "_get_unattributed_session_factory", refuse_unattributed_persistence)
