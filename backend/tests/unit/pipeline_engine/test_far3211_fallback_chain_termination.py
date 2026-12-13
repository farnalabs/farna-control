"""FAR-3211: prove the fallback chain terminates and records which rung it used.

Two mechanisms make up "the chain" a run can walk when a model provider refuses
work:

* the ROTATION in :class:`~farna.core.model_backend_hub.ModelBackendHub`
  (``get_with_rotation`` / ``_find_healthy_fallback``), which selects a usable
  backend for one dispatch; and
* the write-time CYCLE GUARD in
  ``api.routes.model_backends._fallback_graph_has_cycle``, which refuses to
  persist a fallback graph containing a cycle.

Properties pinned here:

2. The chain terminates: no configuration of fallback pointers can produce an
   infinite loop or revisit a rung within one dispatch. The hub advances at most
   ONE hop through configured fallbacks per dispatch and never follows a
   fallback's own fallbacks; its last-resort scan is a single bounded pass. The
   API guard makes a cyclic stored graph impossible in the first place.
3. The rung actually used is recorded: a ``RotatedResult`` distinguishes a
   first-rung success (``rotated=False``, ``used_fallback_id=None``) from a
   fallback (``rotated=True``, ``used_fallback_id=<rung>``), and a
   ``model_failover`` audit event names the primary and the fallback.
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from farna.api.routes.model_backends import _fallback_graph_has_cycle
from farna.core.model_backend_hub import BackendUnavailableError, ModelBackendHub
from farna.model_backends.stub.backend import StubModelBackend


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _build_hub(
    adjacency: dict[uuid.UUID, list[uuid.UUID]],
    healthy: set[uuid.UUID],
) -> ModelBackendHub:
    """Register one stub backend per node, install the fallback map, set health."""
    nodes = set(adjacency) | {child for children in adjacency.values() for child in children}
    hub = ModelBackendHub()
    for node in nodes:
        hub.register(node, StubModelBackend())
    for node in nodes:
        hub._fallbacks[node] = list(adjacency.get(node, []))
    for node in nodes:
        if node not in healthy:
            hub.mark_unhealthy(node)
    return hub


def _rotate(
    hub: ModelBackendHub,
    backend_id: uuid.UUID,
    audit: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> Any:
    """Run one ``get_with_rotation`` dispatch to completion (a fresh event loop)."""
    return asyncio.run(hub.get_with_rotation(backend_id, audit_logger=audit))


def _recording_audit(store: list[dict[str, Any]]) -> Callable[[dict[str, Any]], Awaitable[None]]:
    async def _logger(event: dict[str, Any]) -> None:
        store.append(event)

    return _logger


def _uuid(index: int) -> uuid.UUID:
    """A deterministic, non-nil UUID for small non-negative indices."""
    return uuid.UUID(int=index + 1)


# ---------------------------------------------------------------------------
# Property 2: the chain terminates (no infinite loop, no nested traversal)
# ---------------------------------------------------------------------------
def test_hub_advances_at_most_one_configured_hop_per_dispatch() -> None:
    """A→B→C chain returns B in ONE dispatch — it never follows B's fallback C.

    This is the rung-revisit proof for the rotation: a single dispatch resolves
    exactly one usable backend via the primary's OWN fallback list and stops.
    """
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: [c], c: [c]}, healthy={b, c})
    result = _rotate(hub, a)
    assert result.rotated is True
    assert result.used_fallback_id == b
    assert result.used_fallback_id != c


def test_find_healthy_fallback_reads_only_the_primary_list() -> None:
    """``_find_healthy_fallback`` never recurses into a fallback's own fallbacks.

    With A→B→C configured and only C healthy, the CONFIGURED-fallback lookup for
    A inspects A's list ``[B]`` (B unhealthy) and returns ``None`` — it never
    reaches C through B. A cycle A↔B therefore cannot be followed into a loop.
    """
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: [c], c: []}, healthy={c})
    assert hub._find_healthy_fallback(a) is None


def test_last_resort_scan_reaches_an_unconfigured_healthy_rung() -> None:
    """The only way to a nested rung is the separate, single-pass scan branch."""
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: [c], c: []}, healthy={c})
    result = _rotate(hub, a)
    assert result.rotated is True
    assert result.used_fallback_id == c


def test_hub_does_not_follow_an_injected_two_cycle() -> None:
    """A cyclic fallback map (bypassing the API guard) still terminates in one hop.

    The hub is given A→B and B→A directly. Rotating A with B healthy returns B;
    B's pointer back to A is never consulted, so the cycle cannot loop.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: [a]}, healthy={b})
    result = _rotate(hub, a)
    assert result.rotated is True
    assert result.used_fallback_id == b


_PATHOLOGICAL_GRAPHS: list[dict[int, list[int]]] = [
    {0: [0]},  # self-loop
    {0: [1], 1: [0]},  # 2-cycle
    {0: [1], 1: [2], 2: [0]},  # 3-cycle
    {0: [0, 1, 2], 1: [0, 1, 2], 2: [0, 1, 2]},  # complete digraph with self-edges
    {0: [1, 2], 1: [3], 2: [3], 3: []},  # diamond (a legitimate DAG)
]


@pytest.mark.parametrize("raw_adjacency", _PATHOLOGICAL_GRAPHS)
def test_rotation_terminates_for_pathological_fallback_graphs(raw_adjacency: dict[int, list[int]]) -> None:
    """Every pathological graph finishes a dispatch in bounded time (no loop).

    The test completing at all is the termination observation; the assertions
    pin that an all-unhealthy graph raises (rather than spinning) and a graph
    with one healthy rung returns it.
    """
    adjacency = {_uuid(node): [_uuid(child) for child in children] for node, children in raw_adjacency.items()}
    nodes = set(adjacency) | {child for children in adjacency.values() for child in children}
    primary = _uuid(0)

    no_health = _build_hub(adjacency, healthy=set())
    with pytest.raises(BackendUnavailableError):
        _rotate(no_health, primary)

    others = nodes - {primary}
    if not others:
        # Single-node graph (e.g. a self-loop): making the primary healthy is the
        # only terminating path, and it must resolve on the first rung.
        primary_healthy = _build_hub(adjacency, healthy={primary})
        result = _rotate(primary_healthy, primary)
        assert result.rotated is False
    else:
        survivor = next(iter(others))
        one_healthy = _build_hub(adjacency, healthy={survivor})
        result = _rotate(one_healthy, primary)
        assert result.rotated is True
        assert result.used_fallback_id == survivor


_NODE_COUNT = 3
#: Every subset of the node set a single node may list as its fallbacks.
_FALLBACK_SUBSETS: list[tuple[int, ...]] = [(), (0,), (1,), (2,), (0, 1), (0, 2), (1, 2), (0, 1, 2)]


def _reference_has_cycle(adjacency: dict[int, list[int]]) -> bool:
    """Independent, textbook DFS cycle detection over the same adjacency."""
    nodes = set(adjacency) | {child for children in adjacency.values() for child in children}
    grey, black = 1, 2
    color: dict[int, int] = dict.fromkeys(nodes, 0)

    def visit(node: int) -> bool:
        color[node] = grey
        for child in adjacency.get(node, []):
            child_color = color.get(child, 0)
            if child_color == grey:
                return True
            if child_color == 0 and visit(child):
                return True
        color[node] = black
        return False

    return any(color[node] == 0 and visit(node) for node in sorted(nodes))


def _rows_from(adjacency: dict[int, list[int]]) -> list[SimpleNamespace]:
    return [SimpleNamespace(id=_uuid(node), fallback_backend_ids=[str(_uuid(child)) for child in adjacency.get(node, [])]) for node in range(_NODE_COUNT)]


def test_api_cycle_guard_classifies_every_three_node_graph() -> None:
    """The write-time guard agrees with an independent detector on all 512 graphs.

    Exhaustive over every 3-node fallback configuration (each node lists any
    subset of the three). This proves the guard rejects EVERY cyclic
    configuration (so a stored cycle is impossible) and accepts every acyclic
    one (so legitimate DAGs are not blocked).
    """
    for combo in itertools.product(_FALLBACK_SUBSETS, repeat=_NODE_COUNT):
        adjacency: dict[int, list[int]] = {node: list(combo[node]) for node in range(_NODE_COUNT)}
        rows = _rows_from(adjacency)
        assert _fallback_graph_has_cycle(rows, None, []) is _reference_has_cycle(adjacency), adjacency


def test_api_cycle_guard_rejects_a_proposed_update_that_closes_a_cycle() -> None:
    """Updating A to fall back to B, when B already falls back to A, is rejected."""
    a, b = _uuid(0), _uuid(1)
    rows = [SimpleNamespace(id=a, fallback_backend_ids=[]), SimpleNamespace(id=b, fallback_backend_ids=[str(a)])]
    assert _fallback_graph_has_cycle(rows, a, [b]) is True


def test_api_cycle_guard_accepts_a_legitimate_shared_downstream_rung() -> None:
    """A diamond (two nodes share one downstream rung) is a DAG, not a cycle."""
    a, b, c, d = _uuid(0), _uuid(1), _uuid(2), _uuid(3)
    rows = [
        SimpleNamespace(id=a, fallback_backend_ids=[]),
        SimpleNamespace(id=b, fallback_backend_ids=[str(d)]),
        SimpleNamespace(id=c, fallback_backend_ids=[str(d)]),
        SimpleNamespace(id=d, fallback_backend_ids=[]),
    ]
    assert _fallback_graph_has_cycle(rows, a, [b, c]) is False


# ---------------------------------------------------------------------------
# Property 3: the rung actually used is recorded
# ---------------------------------------------------------------------------
def test_first_rung_success_is_not_flagged_rotated() -> None:
    """A healthy primary returns ``rotated=False`` with no fallback id recorded."""
    a = uuid.uuid4()
    hub = _build_hub({a: []}, healthy={a})
    result = _rotate(hub, a)
    assert result.rotated is False
    assert result.used_fallback_id is None
    assert result.original_id == a
    assert result.backend is hub._backends[a]


def test_fallback_use_is_flagged_and_audited() -> None:
    """A fallback records which rung was used and emits a ``model_failover`` event."""
    a, b = uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: []}, healthy={b})
    events: list[dict[str, Any]] = []
    result = _rotate(hub, a, audit=_recording_audit(events))
    assert result.rotated is True
    assert result.used_fallback_id == b
    assert result.original_id == a
    assert events == [{"event_type": "model_failover", "primary_id": str(a), "fallback_id": str(b)}]


def test_last_resort_scan_records_the_rung_it_used() -> None:
    """The last-resort scan branch also records the rung and audits the failover."""
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hub = _build_hub({a: [b], b: [], c: []}, healthy={c})
    events: list[dict[str, Any]] = []
    result = _rotate(hub, a, audit=_recording_audit(events))
    assert result.rotated is True
    assert result.used_fallback_id == c
    assert events == [{"event_type": "model_failover", "primary_id": str(a), "fallback_id": str(c)}]


def test_rotation_raises_when_no_rung_is_usable() -> None:
    """With no usable rung the rotation raises rather than returning a phantom."""
    a = uuid.uuid4()
    hub = _build_hub({a: []}, healthy=set())
    with pytest.raises(BackendUnavailableError):
        _rotate(hub, a)
