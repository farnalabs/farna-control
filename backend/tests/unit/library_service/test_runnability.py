"""Unit tests for the collection runnability check (FAR-762 / 0308 hardening / FAR-2838).

``compute_runnable`` is derived on read: an install is runnable when every
connector requirement is ``configured+bound`` and the org has at least one
active model backend. A soft-deleted (uninstalled) install is RETIRED
history and is never runnable — the explicit ``deleted_at`` guard mirrors
``uninstall._load_install`` (0308), because ``session.get`` can resolve such
a row from the session identity map, bypassing the global soft-delete
filter.

FAR-2838 adds ``compute_readiness``: the same verdict with one structured
``ReadinessRequirement`` per unmet requirement (``compute_runnable`` is a thin
boolean view over it), so a caller can name what is missing.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

from farna.core.library_service.runnability import compute_readiness, compute_runnable


def _install(
    *,
    org_id: uuid.UUID | None = None,
    checklist: list | None = None,
    deleted_at=None,
) -> MagicMock:
    """Create a mock CollectionInstall.

    ``deleted_at`` defaults to None explicitly: a bare ``MagicMock``
    auto-creates it as a truthy mock, which the retired-install guard
    rejects as already-uninstalled.
    """
    inst = MagicMock()
    inst.organisation_id = org_id or uuid.uuid4()
    inst.connector_checklist = checklist
    inst.deleted_at = deleted_at
    return inst


def _scalar_result(value) -> MagicMock:
    """A result whose ``scalar_one_or_none()`` returns *value*."""
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=value)
    return result


class TestComputeRunnable:
    async def test_missing_install_is_not_runnable(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=None)
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_soft_deleted_install_is_not_runnable(self) -> None:
        """A retired (uninstalled) install must never report runnable."""
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(deleted_at="2026-10-13T00:00:00+00:00"))
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_live_install_with_model_backend_is_runnable(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[]))
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))
        assert await compute_runnable(session, uuid.uuid4()) is True

    async def test_unconfigured_connector_is_not_runnable(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[{"status": "missing"}]))
        # ``compute_readiness`` always evaluates EVERY requirement (so the unmet
        # list is complete), so the model-backend read runs even when a
        # connector is already unmet.
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_no_model_backend_is_not_runnable(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[]))
        session.execute = AsyncMock(return_value=_scalar_result(None))
        assert await compute_runnable(session, uuid.uuid4()) is False


class TestComputeReadiness:
    """FAR-2838: the structured verdict names every unmet requirement."""

    async def test_missing_install_reports_retired(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=None)

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["install.retired"]

    async def test_soft_deleted_install_reports_retired(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(deleted_at="2026-10-13T00:00:00+00:00"))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["install.retired"]

    async def test_unbound_connector_names_the_connector_type(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[{"connector_type_id": "github", "status": "pending"}]))
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["connector.unbound"]
        assert "github" in readiness.unmet[0].detail

    async def test_non_dict_checklist_entry_is_ignored(self) -> None:
        """A malformed (non-dict) checklist entry imposes no requirement."""
        session = AsyncMock()
        session.get = AsyncMock(
            return_value=_install(
                checklist=[
                    "not-a-dict",
                    {"connector_type_id": "github", "status": "configured+bound"},
                ]
            )
        )
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_unbound_connector_without_a_type_id_is_named_unknown(self) -> None:
        """A checklist entry with no connector_type_id still reports a requirement."""
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[{"status": "missing"}]))
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["connector.unbound"]
        assert "unknown" in readiness.unmet[0].detail

    async def test_missing_model_backend_is_reported(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[]))
        session.execute = AsyncMock(return_value=_scalar_result(None))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_ready_install_has_no_unmet_requirements(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=_install(checklist=[{"connector_type_id": "github", "status": "configured+bound"}]))
        session.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_every_unmet_requirement_is_reported_together(self) -> None:
        """Both connectors AND the missing backend are listed, not just the first."""
        session = AsyncMock()
        session.get = AsyncMock(
            return_value=_install(
                checklist=[
                    {"connector_type_id": "github", "status": "pending"},
                    {"connector_type_id": "slack", "status": "configured+bound"},
                    {"connector_type_id": "github", "status": "missing"},
                ]
            )
        )
        session.execute = AsyncMock(return_value=_scalar_result(None))

        readiness = await compute_readiness(session, uuid.uuid4())

        codes = [requirement.code for requirement in readiness.unmet]
        assert codes == ["connector.unbound", "connector.unbound", "model_backend.missing"]
        assert not readiness.runnable
