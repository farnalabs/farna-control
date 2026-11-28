"""Unit tests for the collection runnability check (FAR-762 / 0308 hardening / FAR-2838 / FAR-2840).

``compute_runnable`` is derived on read: an install is runnable when every
connector requirement is ``configured+bound`` and — only when the bundle's graph
actually uses a model — the org has at least one active model backend. A
soft-deleted (uninstalled) install is RETIRED history and is never runnable —
the explicit ``deleted_at`` guard mirrors ``uninstall._load_install`` (0308),
because ``session.get`` can resolve such a row from the session identity map,
bypassing the global soft-delete filter.

FAR-2838 adds ``compute_readiness``: the same verdict with one structured
``ReadinessRequirement`` per unmet requirement (``compute_runnable`` is a thin
boolean view over it), so a caller can name what is missing.

FAR-2840 makes the model-backend requirement graph-derived: a node uses a model
unless its ``node_type`` is in ``NO_MODEL_NODE_TYPES`` (``manual``, ``hitl``,
``join``, ``router``, ``dispatch``), so a model-free bundle is runnable with
every connector configured and no model backend at all. The mocked session's
``execute`` is queued with exactly the reads the code should make — a test that
expects one read fails loudly if the code makes a second — which pins the
"model-free bundles never touch ``model_backends``" half of the rule.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.library_service.runnability import (
    NO_MODEL_NODE_TYPES,
    compute_readiness,
    compute_runnable,
)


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


def _graphs_result(*graphs: object) -> MagicMock:
    """A result whose ``scalars().all()`` returns *graphs*.

    Call it with no arguments to model an install with no pipeline entity;
    call it with an empty list to model one pipeline whose graph has no nodes.
    """
    scalars = MagicMock()
    scalars.all = MagicMock(return_value=list(graphs))
    result = MagicMock()
    result.scalars = MagicMock(return_value=scalars)
    return result


def _backend(present: bool) -> MagicMock:
    """A model-backend lookup result (a row when *present*, else nothing)."""
    return _scalar_result(uuid.uuid4() if present else None)


def _graph(*node_types: str | None) -> list[dict]:
    """A pipeline graph with one node per given ``node_type``.

    Passing ``None`` emits a node with NO ``node_type`` key at all, which is the
    engine's "absent means agent" case.
    """
    nodes: list[dict] = []
    for index, node_type in enumerate(node_types):
        node: dict = {"id": f"node-{index}"}
        if node_type is not None:
            node["node_type"] = node_type
        nodes.append(node)
    return nodes


def _session(install: MagicMock | None, *execute_results: MagicMock) -> AsyncMock:
    """A mocked session that yields *execute_results* to successive ``execute`` calls.

    An exhausted queue raises, so a test expecting one read fails if the code
    under test performs a second.
    """
    session = AsyncMock()
    session.get = AsyncMock(return_value=install)
    session.execute = AsyncMock(side_effect=list(execute_results))
    return session


class TestComputeRunnable:
    async def test_missing_install_is_not_runnable(self) -> None:
        session = _session(None)
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_soft_deleted_install_is_not_runnable(self) -> None:
        """A retired (uninstalled) install must never report runnable."""
        session = _session(_install(deleted_at="2026-10-13T00:00:00+00:00"))
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_live_install_with_model_backend_is_runnable(self) -> None:
        session = _session(_install(checklist=[]), _graphs_result(_graph("agent")), _backend(present=True))
        assert await compute_runnable(session, uuid.uuid4()) is True

    async def test_unconfigured_connector_is_not_runnable(self) -> None:
        session = _session(_install(checklist=[{"status": "missing"}]), _graphs_result(_graph("agent")), _backend(present=True))
        assert await compute_runnable(session, uuid.uuid4()) is False

    async def test_no_model_backend_is_not_runnable(self) -> None:
        """A model-using graph with no backend is not runnable (FAR-2840 keeps this)."""
        session = _session(_install(checklist=[]), _graphs_result(_graph("agent")), _backend(present=False))
        assert await compute_runnable(session, uuid.uuid4()) is False


class TestComputeReadiness:
    """FAR-2838: the structured verdict names every unmet requirement."""

    async def test_missing_install_reports_retired(self) -> None:
        session = _session(None)

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["install.retired"]

    async def test_soft_deleted_install_reports_retired(self) -> None:
        session = _session(_install(deleted_at="2026-10-13T00:00:00+00:00"))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["install.retired"]

    async def test_unbound_connector_names_the_connector_type(self) -> None:
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "pending"}]),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["connector.unbound"]
        assert "github" in readiness.unmet[0].detail

    async def test_non_dict_checklist_entry_is_ignored(self) -> None:
        """A malformed (non-dict) checklist entry imposes no requirement."""
        session = _session(
            _install(
                checklist=[
                    "not-a-dict",
                    {"connector_type_id": "github", "status": "configured+bound"},
                ]
            ),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_unbound_connector_without_a_type_id_is_named_unknown(self) -> None:
        """A checklist entry with no connector_type_id still reports a requirement."""
        session = _session(
            _install(checklist=[{"status": "missing"}]),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["connector.unbound"]
        assert "unknown" in readiness.unmet[0].detail

    async def test_missing_model_backend_is_reported(self) -> None:
        session = _session(_install(checklist=[]), _graphs_result(_graph("agent")), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_ready_install_has_no_unmet_requirements(self) -> None:
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "configured+bound"}]),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_every_unmet_requirement_is_reported_together(self) -> None:
        """Both connectors AND the missing backend are listed, not just the first."""
        session = _session(
            _install(
                checklist=[
                    {"connector_type_id": "github", "status": "pending"},
                    {"connector_type_id": "slack", "status": "configured+bound"},
                    {"connector_type_id": "github", "status": "missing"},
                ]
            ),
            _graphs_result(_graph("agent")),
            _backend(present=False),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        codes = [requirement.code for requirement in readiness.unmet]
        assert codes == ["connector.unbound", "connector.unbound", "model_backend.missing"]
        assert not readiness.runnable


class TestGraphDerivedModelRequirement:
    """FAR-2840: the model-backend requirement comes from the bundle graph."""

    async def test_no_model_graph_is_runnable_without_a_model_backend(self) -> None:
        """A manual + dispatch + hitl bundle with connectors configured needs no model."""
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "configured+bound"}]),
            _graphs_result(_graph("manual", "dispatch", "hitl")),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        # Only the graph read happened: model_backends was never queried.
        assert session.execute.await_count == 1

    async def test_model_graph_still_reports_the_missing_backend(self) -> None:
        session = _session(_install(checklist=[]), _graphs_result(_graph("agent")), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_model_graph_with_a_backend_is_runnable(self) -> None:
        session = _session(_install(checklist=[]), _graphs_result(_graph("agent")), _backend(present=True))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_mixed_graph_still_requires_a_model_backend(self) -> None:
        """One model-using node is enough; the manual node does not exempt it."""
        session = _session(_install(checklist=[]), _graphs_result(_graph("manual", "agent")), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_absent_node_type_is_treated_as_model_using(self) -> None:
        """An absent node_type defaults to ``agent``, so a backend is required."""
        session = _session(_install(checklist=[]), _graphs_result(_graph(None)), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_unknown_node_type_is_treated_as_model_using(self) -> None:
        """An unrecognised node_type must never silently become model-free."""
        session = _session(_install(checklist=[]), _graphs_result(_graph("some_future_node")), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_sandbox_agent_and_composite_require_a_model_backend(self) -> None:
        """The other model-using types named by the rule are not exempt."""
        session = _session(_install(checklist=[]), _graphs_result(_graph("sandbox_agent", "composite")), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_no_pipeline_entity_imposes_no_model_requirement(self) -> None:
        """An install with no pipeline child row needs no model backend."""
        session = _session(_install(checklist=[]), _graphs_result())

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_empty_graph_imposes_no_model_requirement(self) -> None:
        """A pipeline with no nodes needs no model backend (the install guard owns emptiness)."""
        session = _session(_install(checklist=[]), _graphs_result([]))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_null_graph_imposes_no_model_requirement(self) -> None:
        """A graph that is not a list has no readable nodes, so no requirement."""
        session = _session(_install(checklist=[]), _graphs_result(None))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_malformed_node_entry_is_treated_as_model_using(self) -> None:
        """A corrupt (non-dict) node entry cannot be shown model-free, so a backend is required."""
        session = _session(_install(checklist=[]), _graphs_result(["not-a-node"]), _backend(present=False))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_connector_and_model_requirements_are_reported_together(self) -> None:
        """WHICH requirement is unmet: an unbound connector AND the missing backend."""
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "missing"}]),
            _graphs_result(_graph("agent")),
            _backend(present=False),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        codes = [requirement.code for requirement in readiness.unmet]
        assert len(codes) == 2
        assert "connector.unbound" in codes
        assert "model_backend.missing" in codes

    @pytest.mark.parametrize("node_type", sorted(NO_MODEL_NODE_TYPES))
    async def test_every_declared_no_model_node_type_needs_no_backend(self, node_type: str) -> None:
        """The whole documented no-model set is pinned, one type at a time."""
        session = _session(_install(checklist=[]), _graphs_result(_graph(node_type)))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1
