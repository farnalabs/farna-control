"""A health-check error must never persist a credential echoed by a provider.

The save-time health check stores the provider's error text on
``last_health_check_error``, which the graph validator then surfaces. A provider
SDK that echoes the outbound ``Authorization`` header must not turn that column
into a credential leak.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.routes import model_backends

_SENTINEL = "sk-1234567890abcdef1234"


def _rls_capable_session(row: MagicMock) -> AsyncMock:
    session = AsyncMock()
    bind = MagicMock()
    bind.dialect.name = "sqlite"
    session.in_transaction = MagicMock(return_value=True)
    session.get_bind = MagicMock(return_value=bind)
    session.info = {}
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.get = AsyncMock(return_value=row)
    return session


class _EchoingBackend:
    async def health_check(self) -> object:
        raise RuntimeError(f"provider echoed Authorization: Bearer {_SENTINEL}")


@pytest.mark.asyncio
async def test_health_check_exception_is_redacted_before_persisting() -> None:
    row = MagicMock()
    row.provider = "openai"
    session = _rls_capable_session(row)
    backend = MagicMock()
    backend.id = uuid.uuid4()

    with patch.object(model_backends, "_build_backend", return_value=_EchoingBackend()):
        status_, detail = await model_backends._run_health_check_on_save_and_persist(
            session,
            backend,
            "openai",
            "gpt-4",
            None,
            {},
            org_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            org_role="admin",
        )

    assert status_ == "unhealthy"
    assert detail is not None
    assert _SENTINEL not in detail
    assert row.last_health_check_error is not None
    assert _SENTINEL not in row.last_health_check_error
