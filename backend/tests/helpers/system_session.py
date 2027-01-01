"""Guard unexpected system-session opens in the database-free unit suite.

The unit suite runs without a real database, but ``_provisioned_system_engine``
presents a provisioned ``system_database_url`` so the fallback predicate reads
False exactly as it does in production. Every test that needs a system session
must supply its own double. This guard makes an unexpected real system-session
open fail loudly instead of dialling the configured URL (FAR-3820).
"""

import pytest

UNIT_TEST_SYSTEM_SESSION_GUARD_ATTR = "_farna_unit_test_system_session_guard"


class UnitTestSystemSessionAttemptError(RuntimeError):
    """Raised when a unit test tries to open the real system session factory."""


def refuse_system_session_factory(*_args: object, **_kwargs: object) -> object:
    """Refuse a real system-session factory in a database-free unit test."""
    raise UnitTestSystemSessionAttemptError("Unit tests must not open the real system session; override get_system_db_session or patch get_or_create_system_session_factory with a test double.")


setattr(refuse_system_session_factory, UNIT_TEST_SYSTEM_SESSION_GUARD_ATTR, True)


def install_system_session_guard(monkeypatch: pytest.MonkeyPatch, deps_module: object) -> None:
    """Replace the system-session factory with the unit-test refusal guard."""
    monkeypatch.setattr(deps_module, "_SYSTEM_SESSION_FACTORY", refuse_system_session_factory)
