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

FAR-2840 makes the model-backend requirement graph-derived. WHETHER a node
uses a model is a SHAPE question, not a ``node_type`` question: the rule
mirrors the branch order of ``graph_cache._make_node_fn`` and reuses the
engine's own routing predicate (``farna.connectors.base.node_routes_binding_to_connector``),
so a node whose binding the engine routes to a connector, ``manual`` /
``router`` / ``join``, and a ``hitl`` node without an ``agent_id`` impose no
requirement, while ``sandbox_agent``, ``agent`` (even carrying a binding),
``hitl`` WITH an ``agent_id``, ``composite`` and an absent/unknown type all do.
The mocked session's ``execute`` is queued with exactly the reads the code
should make — a test that expects one read fails loudly if the code makes a
second — which pins the "model-free bundles never touch ``model_backends``"
half of the rule.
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
    resolved_manifest: dict | None = None,
) -> MagicMock:
    """Create a mock CollectionInstall.

    ``deleted_at`` defaults to None explicitly: a bare ``MagicMock``
    auto-creates it as a truthy mock, which the retired-install guard
    rejects as already-uninstalled. ``resolved_manifest`` is set explicitly for
    the same reason — the tier → backend readiness check reads it, and a
    bare mock value is not a mapping.
    """
    inst = MagicMock()
    inst.organisation_id = org_id or uuid.uuid4()
    inst.connector_checklist = checklist
    inst.deleted_at = deleted_at
    inst.resolved_manifest = resolved_manifest
    return inst


def _scalar_result(value) -> MagicMock:
    """A result whose ``scalar_one_or_none()`` returns *value*."""
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=value)
    return result


def _graphs_result(*graphs: object, configs: list[object] | None = None) -> MagicMock:
    """A result whose ``scalars().all()`` returns *graphs* and ``all()`` returns rows.

    Call it with no arguments to model an install with no pipeline entity;
    call it with an empty list to model one pipeline whose graph has no nodes.
    ``configs`` optionally supplies the per-pipeline config_json values paired
    with *graphs* for the onboarding-job model requirement.
    """
    scalars = MagicMock()
    scalars.all = MagicMock(return_value=list(graphs))
    config_values = list(configs) if configs is not None else [None] * len(graphs)
    rows = list(zip(graphs, config_values, strict=True))
    result = MagicMock()
    result.scalars = MagicMock(return_value=scalars)
    result.all = MagicMock(return_value=rows)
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


def _node(node_type: str | None = "agent", **fields: object) -> dict:
    """One complete graph node; ``node_type=None`` omits the key entirely.

    Extra *fields* are set verbatim, so a test can pin a node's SHAPE
    (``agent_id``, ``connector_binding``), which is what the readiness rule
    actually reads.
    """
    node: dict = {"id": f"node-{node_type}"}
    if node_type is not None:
        node["node_type"] = node_type
    node.update(fields)
    return node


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


class TestTierBackendReadiness:
    """FAR-2958: a mapping captured at install must bind every review tier.

    The mapping lives on the install RECORD, so the verdict is derived from the
    record — an install with a partial mapping is not ready and the requirement
    names the unbound tier, rather than that tier silently falling back to
    whatever backend its node happens to carry.
    """

    async def test_partial_mapping_is_not_ready_and_names_the_tier(self) -> None:
        session = _session(
            _install(
                checklist=[],
                resolved_manifest={"tier_backend_mapping": {"light": "backend-cheap", "deep": "backend-best"}},
            ),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["tier_backend.unmapped"]
        assert "'standard'" in readiness.unmet[0].detail

    async def test_complete_mapping_is_ready(self) -> None:
        session = _session(
            _install(
                checklist=[],
                resolved_manifest={"tier_backend_mapping": {"light": "b1", "standard": "b2", "deep": "b3"}},
            ),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_an_install_with_no_mapping_step_is_unaffected(self) -> None:
        """An ordinary entry records no mapping, so no tier requirement exists."""
        session = _session(_install(checklist=[], resolved_manifest={"warnings": []}), _graphs_result(_graph("agent")), _backend(present=True))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_an_empty_mapping_names_every_tier(self) -> None:
        session = _session(
            _install(checklist=[], resolved_manifest={"tier_backend_mapping": {}}),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == [
            "tier_backend.unmapped",
            "tier_backend.unmapped",
            "tier_backend.unmapped",
        ]
        named = {requirement.detail for requirement in readiness.unmet}
        assert any("'light'" in detail for detail in named)
        assert any("'standard'" in detail for detail in named)
        assert any("'deep'" in detail for detail in named)

    async def test_a_corrupt_persisted_value_reads_as_unbound(self) -> None:
        """A null backend id must be reported, never silently treated as bound."""
        session = _session(
            _install(
                checklist=[],
                resolved_manifest={"tier_backend_mapping": {"light": "b1", "standard": None, "deep": "b3"}},
            ),
            _graphs_result(_graph("agent")),
            _backend(present=True),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["tier_backend.unmapped"]
        assert "'standard'" in readiness.unmet[0].detail

    async def test_the_tier_requirement_is_reported_with_the_others(self) -> None:
        """An unbound connector, an unbound tier and a missing backend all surface."""
        session = _session(
            _install(
                checklist=[{"connector_type_id": "github", "status": "missing"}],
                resolved_manifest={"tier_backend_mapping": {"light": "b1"}},
            ),
            _graphs_result(_graph("agent")),
            _backend(present=False),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        codes = [requirement.code for requirement in readiness.unmet]
        assert codes == [
            "connector.unbound",
            "tier_backend.unmapped",
            "tier_backend.unmapped",
            "model_backend.missing",
        ]


class TestGraphDerivedModelRequirement:
    """FAR-2840: the model-backend requirement comes from the bundle graph."""

    async def test_no_model_graph_is_runnable_without_a_model_backend(self) -> None:
        """A manual + dispatch + hitl bundle with connectors configured needs no model.

        The dispatch node carries the ``connector_binding`` its whole job depends
        on (a binding-less dispatch cannot build at all), and the hitl node
        carries neither an ``agent_id`` nor a binding, so every node here is one
        of the engine's non-LLM shapes.
        """
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "configured+bound"}]),
            _graphs_result(
                [
                    _node("manual"),
                    _node("dispatch", connector_binding={"connector_type_id": "github", "operation": "dispatch"}),
                    _node("hitl"),
                ]
            ),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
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
        """The whole unconditionally model-free set is pinned, one type at a time.

        ``hitl`` is deliberately absent from the set: it is conditionally
        model-using, so its two shapes are pinned in
        :class:`TestShapeAccurateModelRequirement` instead.

        A ``dispatch`` node cannot build without a binding (``_make_node_fn``
        raises), but the readiness verdict for that shape is the documented one
        all the same — see
        ``test_dispatch_without_a_binding_keeps_the_documented_verdict``.
        """
        session = _session(_install(checklist=[]), _graphs_result(_graph(node_type)))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1


class TestShapeAccurateModelRequirement:
    """FAR-2840 follow-up: the rule mirrors ``_make_node_fn``'s branch order.

    A node's model requirement is a SHAPE question: the engine builds the
    connector function for any node whose binding it routes, before it ever
    looks at ``manual`` / ``hitl``, and a ``hitl`` node with an ``agent_id``
    builds the LLM function. Both directions are pinned so the readiness
    verdict cannot drift from the engine.
    """

    async def test_connector_node_with_a_binding_needs_no_model_backend(self) -> None:
        """``connector`` + binding routes to the connector function: no model call."""
        session = _session(
            _install(checklist=[{"connector_type_id": "github", "status": "configured+bound"}]),
            _graphs_result([_node("connector", connector_binding={"connector_type_id": "github"})]),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        # Only the graph read happened: model_backends was never queried.
        assert session.execute.await_count == 1

    async def test_dispatch_node_with_a_binding_needs_no_model_backend(self) -> None:
        """A buildable ``dispatch`` node routes its binding: no model requirement."""
        session = _session(
            _install(checklist=[]),
            _graphs_result([_node("dispatch", connector_binding={"connector_type_id": "github_actions_ci", "operation": "dispatch"})]),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_dispatch_without_a_binding_keeps_the_documented_verdict(self) -> None:
        """A binding-less dispatch cannot build, but the readiness rule stays deterministic.

        ``_make_node_fn`` raises for this shape before any factory runs, so there
        is no graph the engine could execute — the save-time validator and the
        install guard own that shape. The readiness verdict is still the
        documented one (``dispatch`` is in ``NO_MODEL_NODE_TYPES``) rather than a
        guess that depends on which shape reaches the check.
        """
        session = _session(_install(checklist=[]), _graphs_result([_node("dispatch")]))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_hitl_node_with_an_agent_id_requires_a_model_backend(self) -> None:
        """The under-requirement the node_type-only cut had: a hitl agent IS a model call."""
        session = _session(
            _install(checklist=[]),
            _graphs_result([_node("hitl", agent_id=str(uuid.uuid4()))]),
            _backend(present=False),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_hitl_node_with_a_binding_and_no_agent_id_needs_no_model_backend(self) -> None:
        """A binding-carrying hitl node is routed to the connector function first."""
        session = _session(
            _install(checklist=[]),
            _graphs_result([_node("hitl", connector_binding={"connector_type_id": "github"})]),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_hitl_node_with_neither_agent_nor_binding_needs_no_model_backend(self) -> None:
        """A hitl node with no agent and no binding is a manual step."""
        session = _session(_install(checklist=[]), _graphs_result([_node("hitl")]))

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is True
        assert not readiness.unmet
        assert session.execute.await_count == 1

    async def test_agent_node_with_a_binding_and_an_agent_id_still_requires_a_model(self) -> None:
        """The routing predicate skips the connector branch for ``agent`` + ``agent_id``."""
        session = _session(
            _install(checklist=[]),
            _graphs_result(
                [
                    _node(
                        "agent",
                        agent_id=str(uuid.uuid4()),
                        connector_binding={"connector_type_id": "github"},
                    )
                ]
            ),
            _backend(present=False),
        )

        readiness = await compute_readiness(session, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]

    async def test_the_rule_consults_the_engines_routing_predicate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patching the engine's predicate flips the verdict for the SAME node.

        This is the drift alarm: if the readiness rule ever re-implements "does
        this binding reach a connector?" instead of asking the engine, patching
        ``node_routes_binding_to_connector`` stops changing the verdict and this
        test fails.
        """
        node = _node("connector", connector_binding={"connector_type_id": "github"})

        routed = _session(_install(checklist=[]), _graphs_result([dict(node)]))
        assert (await compute_readiness(routed, uuid.uuid4())).runnable is True
        assert routed.execute.await_count == 1

        def _never_routes(candidate: object) -> bool:
            return False

        monkeypatch.setattr(
            "farna.connectors.base.node_routes_binding_to_connector",
            _never_routes,
        )
        unrouted = _session(_install(checklist=[]), _graphs_result([dict(node)]), _backend(present=False))

        readiness = await compute_readiness(unrouted, uuid.uuid4())

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]


class TestGroupedConnectorRequirements:
    async def test_one_bound_connector_satisfies_an_alternative_group(self) -> None:
        checklist = [
            {"connector_type_id": "github", "status": "configured+bound", "requirement_group": "code_source"},
            {"connector_type_id": "gitlab", "status": "pending", "requirement_group": "code_source"},
        ]
        session = _session(_install(checklist=checklist), _graphs_result(_graph("agent")), _backend(present=True))
        readiness = await compute_readiness(session, uuid.uuid4())
        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_unbound_group_reports_one_requirement_naming_the_alternatives(self) -> None:
        checklist = [
            {"connector_type_id": "github", "status": "pending", "requirement_group": "code_source"},
            {"connector_type_id": "gitlab", "status": "pending", "requirement_group": "code_source"},
        ]
        session = _session(_install(checklist=checklist), _graphs_result(_graph("agent")), _backend(present=True))
        readiness = await compute_readiness(session, uuid.uuid4())
        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["connector.unbound"]
        assert "github" in readiness.unmet[0].detail
        assert "gitlab" in readiness.unmet[0].detail


async def test_onboarding_job_manual_placeholder_requires_a_model_backend() -> None:
    graph = [{"id": "deliver-ticket", "node_type": "manual"}]
    config = {"onboarding_job": {"job": "deliver-a-ticket"}}
    session = _session(
        _install(checklist=[]),
        _graphs_result(graph, configs=[config]),
        _backend(False),
    )
    readiness = await compute_readiness(session, uuid.uuid4())
    assert readiness.runnable is False
    assert [requirement.code for requirement in readiness.unmet] == ["model_backend.missing"]
