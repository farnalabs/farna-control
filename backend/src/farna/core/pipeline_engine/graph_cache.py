"""In-memory LRU cache for compiled LangGraph StateGraphs.

Cache key is (pipeline_id, snapshot_id, pipeline_node_timeout_seconds) — not
snapshot_id alone, because two pipelines can share snapshot version numbers
(they're per-pipeline sequences). The node timeout is part of the key because
build_graph_from_json bakes the pipeline value into every node with a null
timeout_seconds; keying on it means PATCHing node_timeout_seconds takes effect
immediately instead of serving a stale graph until eviction.
Eviction is true LRU via OrderedDict.

The cache is safe to use from multiple threads. A process-wide lock protects
all OrderedDict and per-key-lock-registry operations; a per-key lock prevents
duplicate compilation without holding the process-wide lock while the factory
runs. Invalidation takes the same per-key lock before removing an entry, so a
compilation already in progress cannot repopulate an invalidated key.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import json
import threading
import uuid
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from typing import Annotated, Any, cast

import jmespath
from langgraph.graph import END, StateGraph

from farna.connectors.base import node_routes_binding_to_connector
from farna.core.check_engine.policy_gate_escalation import POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY
from farna.core.environment_profile_pinning import (
    RESOLVED_ENVIRONMENT_PROFILE_FIELD,
    NodeProfileBindingContext,
    get_run_environment_profile_pins,
    leaf_pin_for_node,
    reset_node_profile_binding_context,
    set_node_profile_binding_context,
)
from farna.core.graph_validator._types import (
    _GRAPH_EDGE_FIELDS,
    _GRAPH_NODE_FIELDS,
    _GRAPH_TOP_LEVEL_FIELDS,
)
from farna.core.node_output_split import DEFAULT_NODE_TYPE
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO, is_blocking_check_dto
from farna.core.pipeline_engine.errors import RouterNoMatchError
from farna.core.pipeline_engine.hitl_context import REJECT_DISPOSITION_TERMINATE, resolve_reject_disposition
from farna.core.pipeline_engine.jmespath_eval import compile_jmespath, evaluate_jmespath_condition
from farna.core.pipeline_engine.node_hitl import make_check_barrier_fn
from farna.core.pipeline_engine.node_runner import (
    make_connector_fn,
    make_hitl_review_fn,
    make_licence_gate_fn,
    make_manual_node_fn,
    make_node_fn,
    make_router_node_fn,
    make_sandbox_agent_fn,
)
from farna.core.pipeline_engine.node_runner_common import _conformance_ctx_cv
from farna.core.pipeline_engine.port_resolver import (
    synthesize_node_ports,
)
from farna.core.pipeline_engine.runtime_retry import (
    make_retrying_node_fn,
)
from farna.core.pipeline_engine.scatter_join import (
    run_join_node,
    run_scatter_node,
    validate_scatter_join_node,
)
from farna.db.crud.hitl_review_config import human_only_effective

# Cache key: (pipeline_id, snapshot_id, pipeline_node_timeout_seconds). The
# third element matters because the compiled graph bakes the effective per-node
# timeout in — without it, PATCHing node_timeout_seconds would be a no-op until
# LRU eviction/restart. The fourth element is a deterministic structural hash of
# the graph's port topology: it forces a recompile when ports or
# node types change, even though the (pipeline_id, snapshot_id, timeout) triple
# is unchanged. The executor further folds content hashes into that fourth
# element via ``struct_hash_with_check_defs`` — the pipeline retry policy
# and the node-scoped check definitions are baked into
# node/gate closures at compile time, so a change to either must miss the cache
# and recompile rather than serve a stale graph to a replay/resume.
CacheKey = tuple[uuid.UUID, uuid.UUID, int, str]

# OrderedDict-based LRU cache. Accessing an entry moves it to the end;
# when full, the least-recently-used entry (first in order) is evicted.
_CACHE: OrderedDict[CacheKey, Any] = OrderedDict()
_MAX_SIZE = 256

# Every operation that reads or mutates either shared structure takes this lock.
# Per-key compilation locks are acquired only after releasing it, because the
# factory may call back into this module.
_CACHE_LOCK = threading.RLock()
_MISSING = object()

# Canonical graph payload field sets live in the shared graph types module
# (``farna.core.graph_validator._types``) so the graph validator can reuse the
# compiler's contract without importing this module (which pulls in LangGraph).
# See that module for the field-by-field rationale. The API validates these
# fields at write time, but snapshots and imported graphs can bypass that
# boundary, so the compiler rejects unknown keys here instead of ignoring typos.


def _reject_unknown_graph_fields(graph_json: dict[str, Any]) -> None:
    """Reject fields outside the canonical graph node/edge contract.

    Underscore-prefixed keys are the engine's internal namespace, not
    user-authored graph fields: snapshot materialisation bakes
    ``_resolved_model`` / ``_model_origin`` / ``_resolved_parameters`` and the
    composite expander stamps ``_composite_parent_id`` / ``_composite_index`` /
    ``_composite_edges`` / ``_input_mapping`` / ``_output_mapping`` onto nodes
    BEFORE ``build_graph_from_json`` compiles. Exempting them keeps composite
    and snapshot pipelines compiling while still rejecting typo'd public fields.
    """
    unknown_top = set(graph_json) - _GRAPH_TOP_LEVEL_FIELDS
    if unknown_top:
        raise ValueError(f"graph_json contains unknown fields: {sorted(unknown_top)}")
    node_fields = _GRAPH_NODE_FIELDS | {"environment_profile_id", "agent_version_id"}
    for kind, entries, allowed in (
        ("node", graph_json.get("nodes", []), node_fields),
        ("edge", graph_json.get("edges", []), _GRAPH_EDGE_FIELDS),
    ):
        if not isinstance(entries, list):
            raise ValueError(f"graph_json {kind}s must be a list")
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f"graph_json {kind} at index {index} must be an object")
            unknown = {key for key in entry if not key.startswith("_")} - allowed
            if unknown:
                identifier = entry.get("id", index)
                raise ValueError(f"graph_json {kind} {identifier!r} contains unknown fields: {sorted(unknown)}")


@dataclasses.dataclass
class _CompileLock:
    lock: threading.Lock
    users: int = 0


# The registry is reference-counted. A record remains present while a caller is
# waiting for or holding its lock, so eviction cannot create a second lock for a
# key while an older compilation is still in flight.
_compile_locks: dict[CacheKey, _CompileLock] = {}

# Eviction invalidates every timeout/hash variant for a pipeline/snapshot pair.
# A caller records this generation before queueing on the per-key lock; a waiter
# that crosses eviction must not publish a result compiled for the old epoch.
InvalidationScope = tuple[uuid.UUID, uuid.UUID]
_invalidation_generations: dict[InvalidationScope, int] = {}


def _advance_invalidation_generation(scope: InvalidationScope) -> None:
    """Advance *scope* to a new cache epoch while the cache lock is held."""
    _invalidation_generations[scope] = _invalidation_generations.get(scope, 0) + 1


def _discard_invalidation_generation_if_idle(scope: InvalidationScope) -> None:
    """Drop an idle generation record after no stale caller can remain."""
    if any(key[:2] == scope for key in _compile_locks):
        return
    _invalidation_generations.pop(scope, None)


def get_or_compile(
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    factory: Callable[[], Any],
    *,
    pipeline_node_timeout_seconds: int = 300,
    graph_struct_hash: str = "",
) -> Any:
    """Return cached compiled graph or call factory() and cache the result.

    The cache key includes ``pipeline_node_timeout_seconds`` because the
    compiled graph embeds the effective per-node timeout (the pipeline value is
    used for every node with a null ``timeout_seconds``). Keying on it means a
    PATCH to the pipeline setting takes effect immediately. ``graph_struct_hash``
    folds the port topology into the key so a port change forces a fresh compile
    rather than serving a stale cached graph.

    Uses a per-key lock so concurrent calls for the same uncached key
    compile only once.
    """
    key = (pipeline_id, snapshot_id, pipeline_node_timeout_seconds, graph_struct_hash)
    scope = (pipeline_id, snapshot_id)
    with _CACHE_LOCK:
        cached = _CACHE.get(key, _MISSING)
        if cached is not _MISSING:
            _CACHE.move_to_end(key)
            return cached
        generation = _invalidation_generations.get(scope, 0)
        entry = _compile_locks.get(key)
        if entry is None:
            entry = _CompileLock(threading.Lock())
            _compile_locks[key] = entry
        entry.users += 1

    try:
        with entry.lock:
            with _CACHE_LOCK:
                cached = _CACHE.get(key, _MISSING)
                current_generation = _invalidation_generations.get(scope, 0)
                if cached is not _MISSING:
                    _CACHE.move_to_end(key)
                    return cached
                if current_generation != generation:
                    # This caller queued behind invalidation; compile in the
                    # post-invalidation epoch rather than publishing stale data.
                    generation = current_generation
            result = factory()
            with _CACHE_LOCK:
                if _invalidation_generations.get(scope, 0) != generation:
                    # The compile crossed invalidation. Return the result to this
                    # caller, but never let it repopulate the cache.
                    return result
                _CACHE[key] = result
                _CACHE.move_to_end(key)
                if len(_CACHE) > _MAX_SIZE:
                    _CACHE.popitem(last=False)
            return result
    finally:
        with _CACHE_LOCK:
            entry.users -= 1
            if entry.users == 0 and _compile_locks.get(key) is entry:
                _compile_locks.pop(key, None)
            _discard_invalidation_generation_if_idle(scope)


def compute_check_defs_hash(check_defs_by_node: dict[str, list[CheckDefDTO]] | None) -> str:
    """Deterministic content hash of the node-scoped check definitions.

    ``build_graph_from_json`` bakes ``check_definitions_by_node`` into the HITL
    gate closures (check-before-interrupt). Replays / variant runs / resumes
    reuse a snapshot_id, so on those paths the compiled graph is served from
    this cache even though the executor loads check definitions FRESH per run —
    the closures would silently keep the FIRST run's definitions. The executor
    folds this hash into ``graph_struct_hash`` so changed check definitions miss
    the cache and force a recompile with the fresh definitions.

    Canonicalisation: per-node lists are sorted by check id (DB result order is
    not guaranteed) and serialised with sorted JSON keys.  UUIDs and Decimals
    are serialised via ``json.dumps(default=str)``.

    NOTE: the prior Pydantic ``CheckDefinition`` path used
    ``model_dump(mode="json")`` which converts Decimals to floats (e.g.
    ``0.5``).  The new ``CheckDefDTO`` dataclass path uses
    ``dataclasses.asdict`` + ``json.dumps(default=str)`` which converts
    Decimals to strings (e.g. ``"0.5"``).  This means every existing check
    definition hash changes on deploy — a one-time compiled-graph cache miss
    that is harmless (the graph is recompiled on the next run with the fresh
    definitions).  Field names and sets are identical between the two paths.
    """
    if not check_defs_by_node:
        return ""
    canonical: dict[str, list[dict[str, Any]]] = {
        node: sorted(
            (dataclasses.asdict(d) for d in defs),
            key=lambda d: json.dumps(d, sort_keys=True, default=str),
        )
        for node, defs in check_defs_by_node.items()
    }
    payload = json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def struct_hash_with_check_defs(
    struct_hash: str,
    check_defs_by_node: dict[str, list[CheckDefDTO]] | None,
) -> str:
    """Fold :func:`compute_check_defs_hash` into a compile-cache struct hash.

    Empty / None check defs leave *struct_hash* unchanged so graphs compiled
    without check defs keep sharing one cache entry.
    """
    checks_hash = compute_check_defs_hash(check_defs_by_node)
    return f"{struct_hash}:{checks_hash}" if checks_hash else struct_hash


def _get_edge_val(edge: dict[str, Any], canonical: str, persisted: str) -> str:
    value = edge.get(canonical, edge.get(persisted))
    if value is None:
        raise ValueError(f"graph edge missing {canonical}")
    return str(value)


def _get_edge_type(edge: dict[str, Any]) -> str:
    value = edge.get("type", edge.get("edge_type", ""))
    return str(value) if value is not None else ""


def _make_review_id(source: str, target: str) -> str:
    return f"hitl_review_{source}_{target}"


def _make_check_barrier_id(source: str) -> str:
    return f"check_barrier_{source}"


def _block_check_node_ids(
    nodes: list[dict[str, Any]],
    check_definitions_by_node: dict[str, list[CheckDefDTO]],
) -> list[str]:
    graph_node_ids = {str(n["id"]) for n in nodes if n.get("id") is not None}
    return [str(node_id) for node_id, defs in check_definitions_by_node.items() if str(node_id) in graph_node_ids and any(is_blocking_check_dto(dto) for dto in defs)]


def plan_check_barriers(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
) -> dict[str, str]:
    """Map each block-check source node to its stable barrier node id.

    Barrier ownership is NODE-level (ADR 078): EVERY node carrying an automatic
    node-scoped ``failure_behaviour='block'`` check gets one ``check_barrier_<source>``
    barrier, regardless of whether it also has HITL gates or conditional/LLM/loop/
    router outgoing edges. All forwarding routes leave the barrier, so no route
    can bypass it, and a HITL gate on the same node cannot be skipped before the
    block check runs. ``edges`` is accepted for API stability; ownership does not
    depend on the outgoing edge mix.
    """
    if not check_definitions_by_node:
        return {}
    del edges
    return {node_id: _make_check_barrier_id(node_id) for node_id in _block_check_node_ids(nodes, check_definitions_by_node)}


def check_barrier_owned_node_ids(
    graph_json: dict[str, Any],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
) -> frozenset[str]:
    """Node ids whose automatic block checks are owned by a compiled barrier.

    The post-node check path must not evaluate a block check a second time
    (ADR 078): every automatic node-scoped block check runs once in the node's
    compiled check barrier (which fronts all forwarding routes, HITL gates
    included). This helper recomputes the same ownership the compiler applies,
    from the same graph_json and check definitions.
    """
    if not isinstance(graph_json, dict) or not check_definitions_by_node:
        return frozenset()
    nodes = graph_json.get("nodes", [])
    # Every automatic node-scoped block check is barrier-owned: the compiler
    # inserts a barrier for every such node (node-level ownership covers all
    # forwarding routes, HITL gates included). The post-node path never
    # evaluates it a second time.
    return frozenset(_block_check_node_ids(nodes, check_definitions_by_node))


# ---------------------------------------------------------------------------
# Check-barrier route/join tracking
# ---------------------------------------------------------------------------

_COMPLETED_NODES_KEY = "__completed_nodes"
_ROUTE_DONE = "done"
_ROUTE_PENDING = "pending"
_ROUTE_INACTIVE = "inactive"


@dataclasses.dataclass
class _CompileTrace:
    """Compile-time routing metadata for barrier-safe joins (ADR 078).

    When a graph has at least one check barrier, nodes record completion in
    internal state and conditional routers select synthetic choice relays. A
    join waiter can then tell whether each incoming path is done, still
    pending, or legitimately skipped, without a static wait-all deadlocking on
    an unchosen conditional branch.
    """

    relay_targets: dict[str, str] = dataclasses.field(default_factory=dict)
    relay_owner: dict[str, str] = dataclasses.field(default_factory=dict)
    relays_by_owner: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    loop_back_edges: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    loop_counter_owners: set[str] = dataclasses.field(default_factory=set)
    loop_exit_relays: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _JoinTopology:
    status_parents: dict[str, tuple[str, ...]]
    relay_owner: dict[str, str]
    relays_by_owner: dict[str, tuple[str, ...]]
    loop_counter_owners: frozenset[str]
    loop_exit_relays: dict[str, str]


def _wrap_node_completion(node_id: str, node_fn: Any) -> Any:
    """Record a node's completion in internal state after its real body returns.

    ``__completed_nodes`` is concatenated by ``_pipeline_state_reducer``, so
    parallel branches never clobber each other's completion records. The node
    body's own state update is preserved unchanged; only the internal marker
    key is appended.
    """

    async def _wrapped(state: dict[str, Any]) -> Any:
        result = node_fn(state)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, dict):
            update = dict(result)
            existing = update.get(_COMPLETED_NODES_KEY)
            prior = list(existing) if isinstance(existing, (list, tuple)) else []
            update[_COMPLETED_NODES_KEY] = [*prior, node_id]
            return update
        if result is None:
            return {_COMPLETED_NODES_KEY: [node_id]}
        return result

    _wrapped.__name__ = f"completed_{node_id}"
    return _wrapped


def _add_node_with_trace(graph: StateGraph[Any], node_id: str, node_fn: Any, trace: _CompileTrace | None) -> None:
    if trace is None:
        graph.add_node(node_id, node_fn)
        return
    graph.add_node(node_id, _wrap_node_completion(node_id, node_fn))


def _make_noop_node_fn(node_id: str) -> Any:
    def _noop(_state: dict[str, Any]) -> dict[str, Any]:
        return {}

    _noop.__name__ = node_id
    return _noop


def _install_router(
    graph: StateGraph[Any],
    source: str,
    router: Callable[[dict[str, Any]], Any],
    possible_targets: list[str],
    target_ids: set[str],
    trace: _CompileTrace | None,
) -> None:
    """Install a conditional router, relaying choices when barrier tracking is on.

    With ``trace`` enabled every router choice goes through a synthetic relay
    node (one per possible target, including ``END``). A relay executes only
    when its route is chosen, so a join waiter can read relay completions to
    distinguish a chosen-but-unfinished path from a legitimately skipped
    conditional alternative. Without barriers, compilation is unchanged.
    """
    if trace is None:
        graph.add_conditional_edges(source, router)
        return
    unique_targets = [str(target) for target in dict.fromkeys(possible_targets)]
    mapping: dict[str, str] = {}
    relay_ids: list[str] = []
    for index, target in enumerate(unique_targets):
        relay_id = f"__route_relay_{source}_{index}"
        _add_node_with_trace(graph, relay_id, _make_noop_node_fn(relay_id), trace)
        trace.relay_targets[relay_id] = target
        trace.relay_owner[relay_id] = source
        trace.relays_by_owner.setdefault(source, []).append(relay_id)
        mapping[target] = relay_id
        relay_ids.append(relay_id)
        if target != END:
            graph.add_edge(relay_id, target)
            target_ids.add(target)
    target_ids.update(relay_ids)

    def _relay_router(state: dict[str, Any]) -> Any:
        chosen = router(state)
        if isinstance(chosen, (list, tuple)):
            return [mapping.get(item, item) for item in chosen]
        return mapping.get(chosen, chosen)

    graph.add_conditional_edges(source, _relay_router)


def _router_config_targets(router_config: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for rule in router_config.get("rules", []) or []:
        for key in ("target", "target_port"):
            value = rule.get(key)
            if value is not None:
                targets.append(str(value))
    return targets


def _window_route_status(
    node_id: str,
    sequence: list[str],
    window_start: int,
    topology: _JoinTopology,
    memo: dict[str, str],
    visiting: set[str],
) -> str:
    """Route status of *node_id* over the completion window from *window_start*.

    DONE when the node completed inside the window. Otherwise a relay follows
    its owner's in-window decision (a chosen sibling makes it INACTIVE; a loop
    counter's default-exit relay stays PENDING until the exit is chosen), and a
    node follows its parents' in-window statuses: PENDING while any parent is
    still active, INACTIVE only when every parent is inactive. A node completed
    before the window is not treated as done in this iteration.

    A back/self cycle revisited while evaluating its own parent chain is
    treated as INACTIVE (the least fixed point of the parent rules): a dormant
    cycle with no active external parent is not itself a pending route, while a
    cycle driven by a completed parent still resolves PENDING. Results that
    depend on that cycle assumption are not memoised, because re-evaluating the
    cycle from another entry point can give them a different (driven) status.
    """
    status, _cycle_hit = _window_route_status_detail(node_id, sequence, window_start, topology, memo, visiting)
    return status


def _window_route_status_detail(
    node_id: str,
    sequence: list[str],
    window_start: int,
    topology: _JoinTopology,
    memo: dict[str, str],
    visiting: set[str],
) -> tuple[str, bool]:
    if _last_completion_index(sequence, node_id) >= window_start:
        return _ROUTE_DONE, False
    if node_id in memo:
        return memo[node_id], False
    if node_id in visiting:
        return _ROUTE_INACTIVE, True
    visiting.add(node_id)
    owner = topology.relay_owner.get(node_id)
    if owner is not None:
        result, cycle_hit = _window_relay_status(node_id, owner, sequence, window_start, topology, memo, visiting)
    else:
        result, cycle_hit = _window_node_status(node_id, sequence, window_start, topology, memo, visiting)
    visiting.discard(node_id)
    if not cycle_hit:
        memo[node_id] = result
    return result, cycle_hit


def _window_relay_status(
    relay_id: str,
    owner: str,
    sequence: list[str],
    window_start: int,
    topology: _JoinTopology,
    memo: dict[str, str],
    visiting: set[str],
) -> tuple[str, bool]:
    owner_status, cycle_hit = _window_route_status_detail(owner, sequence, window_start, topology, memo, visiting)
    if owner_status == _ROUTE_INACTIVE:
        return _ROUTE_INACTIVE, cycle_hit
    if owner_status != _ROUTE_DONE:
        return _ROUTE_PENDING, cycle_hit
    if owner in topology.loop_counter_owners and relay_id in topology.loop_exit_relays:
        # A loop counter chooses the loop-back relay on every continuing
        # iteration; that choice does not retire the default-exit relay, which
        # stays pending until the counter actually chooses the exit.
        return _ROUTE_PENDING, cycle_hit
    siblings = topology.relays_by_owner.get(owner, ())
    chosen_sibling = any(sibling != relay_id and _last_completion_index(sequence, sibling) >= window_start for sibling in siblings)
    return (_ROUTE_INACTIVE if chosen_sibling else _ROUTE_PENDING), cycle_hit


def _window_node_status(
    node_id: str,
    sequence: list[str],
    window_start: int,
    topology: _JoinTopology,
    memo: dict[str, str],
    visiting: set[str],
) -> tuple[str, bool]:
    parents = topology.status_parents.get(node_id, ())
    if not parents:
        # A root completed in an earlier iteration is not re-activated this
        # window; a root that never completed is still pending.
        return (_ROUTE_INACTIVE if _last_completion_index(sequence, node_id) >= 0 else _ROUTE_PENDING), False
    statuses: list[str] = []
    cycle_hit = False
    for parent in parents:
        status, parent_cycle_hit = _window_route_status_detail(parent, sequence, window_start, topology, memo, visiting)
        statuses.append(status)
        cycle_hit = cycle_hit or parent_cycle_hit
    if any(status != _ROUTE_INACTIVE for status in statuses):
        return _ROUTE_PENDING, cycle_hit
    return _ROUTE_INACTIVE, cycle_hit


def _completed_sequence(state: dict[str, Any]) -> list[str]:
    raw = state.get(_COMPLETED_NODES_KEY)
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    if isinstance(raw, set):
        return [str(item) for item in raw]
    return []


def _last_completion_index(sequence: list[str], node_id: str) -> int:
    for index in range(len(sequence) - 1, -1, -1):
        if sequence[index] == node_id:
            return index
    return -1


def _is_join_ready(incoming_preds: tuple[str, ...], sequence: list[str], topology: _JoinTopology) -> bool:
    memo: dict[str, str] = {}
    statuses = [_window_route_status(pred, sequence, 0, topology, memo, set()) for pred in incoming_preds]
    if any(status == _ROUTE_PENDING for status in statuses):
        return False
    return any(status == _ROUTE_DONE for status in statuses)


def _active_loop_exit_preds(
    loop_exit_preds: tuple[str, ...],
    topology: _JoinTopology,
    sequence: list[str],
    window_start: int,
) -> frozenset[str]:
    """Loop default-exit relays whose owning loop counter ran in this window.

    A loop default-exit relay is a current-iteration predecessor only while its
    owning loop is active in the window, marked by its counter completing at or
    after *window_start*. A loop that has already exited is not active in a
    later window, so its earlier completed exit is a static path rather than a
    fresh requirement for another loop's re-activation.
    """
    active: set[str] = set()
    for pred in loop_exit_preds:
        owner = topology.relay_owner.get(pred)
        if owner is not None and _last_completion_index(sequence, owner) >= window_start:
            active.add(pred)
    return frozenset(active)


def _pred_ready_after_target(
    pred: str,
    topology: _JoinTopology,
    sequence: list[str],
    last_target_index: int,
    revisitable_preds: frozenset[str],
) -> bool:
    """Check one incoming pred for a re-activation of a loop-revisited target.

    Revisited paths (cyclic paths and loop default-exit relays whose loop ran in
    this window) are judged only on completions after the target's last
    completion: an old completion is not this iteration's, while a conditional
    decision that chose a sibling this iteration leaves the path legitimately
    inactive. Static paths, including a loop exit whose loop already completed,
    keep their single completion.
    """
    window_start = last_target_index + 1 if pred in revisitable_preds else 0
    status = _window_route_status(pred, sequence, window_start, topology, {}, set())
    return status != _ROUTE_PENDING


def _join_activation_ready(
    incoming_preds: tuple[str, ...],
    loop_back_preds: tuple[str, ...],
    cyclic_preds: tuple[str, ...],
    loop_exit_preds: tuple[str, ...],
    topology: _JoinTopology,
    sequence: list[str],
    last_target_index: int,
) -> bool:
    """Check whether a revisited target has a fresh completed activation to dispatch.

    A loop iteration re-arms the waiter through a loop-back relay, a cyclic
    incoming path, or a loop default-exit relay completing after the target's
    last completion. Revisited incoming paths are re-evaluated within the window
    after the target's last completion, but a loop default-exit relay counts as
    revisited only when its owning loop counter ran in that window; a completed
    exit from a loop that already finished stays a satisfied static path.
    """
    triggers = (*loop_back_preds, *cyclic_preds, *loop_exit_preds)
    if not any(_last_completion_index(sequence, pred) > last_target_index for pred in triggers):
        return False
    if not incoming_preds:
        return False
    window_start = last_target_index + 1
    revisitable = frozenset(cyclic_preds) | _active_loop_exit_preds(loop_exit_preds, topology, sequence, window_start)
    return all(_pred_ready_after_target(pred, topology, sequence, last_target_index, revisitable) for pred in incoming_preds)


def _make_join_wait_fn(
    wait_id: str,
    target: str,
    incoming_preds: tuple[str, ...],
    loop_back_preds: tuple[str, ...],
    cyclic_preds: tuple[str, ...],
    loop_exit_preds: tuple[str, ...],
    topology: _JoinTopology,
) -> Any:
    """Return the barrier-aware join coordinator node function.

    It runs whenever any incoming route to *target* fires (or a router choice
    resolves). On the first activation it dispatches *target* once every
    incoming route is done or legitimately inactive and at least one is done, so
    a barrier-delayed path is waited for and a skipped conditional branch never
    deadlocks it; a loop counter's default-exit relay stays pending until the
    loop exits rather than being retired by the loop-back choice. A target
    revisited by a loop re-arms on a fresh loop-back, cyclic or loop-exit relay
    completion after the target's previous completion, evaluating loop-revisited
    paths only in that new window so each iteration dispatches once without
    suppressing later iterations.
    """
    dispatched_key = f"__join_wait_dispatched_{wait_id}"
    signal_key = f"__join_wait_signal_{wait_id}"

    async def _join_wait(state: dict[str, Any]) -> dict[str, Any]:
        sequence = _completed_sequence(state)
        target_completions = sequence.count(target)
        raw_dispatched = state.get(dispatched_key)
        dispatch_count = raw_dispatched if isinstance(raw_dispatched, int) else 0
        if dispatch_count > target_completions:
            return {signal_key: False}
        ready = (
            _is_join_ready(incoming_preds, sequence, topology)
            if target_completions == 0
            else _join_activation_ready(
                incoming_preds,
                loop_back_preds,
                cyclic_preds,
                loop_exit_preds,
                topology,
                sequence,
                _last_completion_index(sequence, target),
            )
        )
        if not ready:
            return {signal_key: False}
        return {dispatched_key: dispatch_count + 1, signal_key: True}

    _join_wait.__name__ = wait_id
    return _join_wait


def _make_join_wait_router(signal_key: str, target: str) -> Callable[[dict[str, Any]], Any]:
    def _router(state: dict[str, Any]) -> Any:
        if state.get(signal_key) is True:
            return target
        return []

    return _router


def _is_on_cycle(node_id: str, adjacency: dict[str, list[str]]) -> bool:
    """Return True when *node_id* can reach itself in *adjacency*."""
    seen: set[str] = set()
    stack = list(adjacency.get(node_id, ()))
    while stack:
        current = stack.pop()
        if current == node_id:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack.extend(adjacency.get(current, ()))
    return False


def _join_graph_adjacencies(
    graph: StateGraph[Any],
    trace: _CompileTrace,
) -> tuple[dict[str, tuple[str, ...]], dict[str, list[str]], dict[str, list[str]]]:
    raw_parents: dict[str, list[str]] = {}
    for source, target in list(graph.edges):
        if END in (source, target):
            continue
        raw_parents.setdefault(target, []).append(source)
    acyclic_adjacency: dict[str, list[str]] = {}
    full_adjacency: dict[str, list[str]] = {}
    parents_dedup: dict[str, tuple[str, ...]] = {}
    for target, raw in raw_parents.items():
        preds = tuple(dict.fromkeys(raw))
        parents_dedup[target] = preds
        for pred in preds:
            full_adjacency.setdefault(pred, []).append(target)
            if (pred, target) not in trace.loop_back_edges:
                acyclic_adjacency.setdefault(pred, []).append(target)
    for owner, relays in trace.relays_by_owner.items():
        full_adjacency.setdefault(owner, []).extend(relays)
        acyclic_adjacency.setdefault(owner, []).extend(relays)
    return parents_dedup, acyclic_adjacency, full_adjacency


def _reachable_descendants(roots: set[str], adjacency: dict[str, list[str]]) -> set[str]:
    descendants: set[str] = set(roots)
    queue = list(roots)
    while queue:
        current = queue.pop()
        for nxt in adjacency.get(current, ()):
            if nxt not in descendants:
                descendants.add(nxt)
                queue.append(nxt)
    return descendants


def _join_waiter_preds(
    target: str,
    preds: tuple[str, ...],
    descendants: set[str],
    full_adjacency: dict[str, list[str]],
    loop_back_edges: set[tuple[str, str]],
    loop_exit_relays: dict[str, str],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]] | None:
    loop_back_preds = tuple(pred for pred in preds if (pred, target) in loop_back_edges)
    acyclic_preds = tuple(pred for pred in preds if (pred, target) not in loop_back_edges)
    if len(acyclic_preds) < 2:
        return None
    if not any(pred in descendants for pred in acyclic_preds):
        return None
    cyclic_preds = tuple(pred for pred in acyclic_preds if _is_on_cycle(pred, full_adjacency))
    loop_exit_preds = tuple(pred for pred in acyclic_preds if loop_exit_relays.get(pred) == target)
    return acyclic_preds, loop_back_preds, cyclic_preds, loop_exit_preds


def _install_join_waiters(
    graph: StateGraph[Any],
    barrier_node_ids: set[str],
    trace: _CompileTrace | None,
    target_ids: set[str],
) -> None:
    """Redirect converging-target incoming routes through barrier-aware waiters.

    A target is barrier-affected when it has two or more incoming route tails
    and any tail is a check barrier or reachable from one over the acyclic
    logical graph. Its incoming edges are redirected to a ``__join_wait_<target>``
    node that dispatches the target once all active routes finish. Router relays
    also wake the waiter so a conditional decision that skips a branch resolves
    promptly. Graphs with no barrier-affected convergence compile identically
    to before.

    Loop back-edges are excluded from barrier reachability and the readiness
    set: a wait-all over a synthetic loop predecessor would deadlock on an owner
    that depends on the target itself. A converging target that is legitimately
    revisited by a loop keeps its waiter, which re-arms per iteration from the
    loop-back relay or cyclic incoming path instead of suppressing re-dispatch.
    """
    if not barrier_node_ids or trace is None:
        return
    parents_dedup, acyclic_adjacency, full_adjacency = _join_graph_adjacencies(graph, trace)
    descendants = _reachable_descendants(barrier_node_ids, acyclic_adjacency)
    topology = _JoinTopology(
        status_parents=parents_dedup,
        relay_owner=dict(trace.relay_owner),
        relays_by_owner={owner: tuple(relays) for owner, relays in trace.relays_by_owner.items()},
        loop_counter_owners=frozenset(trace.loop_counter_owners),
        loop_exit_relays=dict(trace.loop_exit_relays),
    )
    waiters: dict[str, tuple[str, tuple[str, ...]]] = {}
    for target, preds in parents_dedup.items():
        waiter_preds = _join_waiter_preds(target, preds, descendants, full_adjacency, trace.loop_back_edges, trace.loop_exit_relays)
        if waiter_preds is None:
            continue
        acyclic_preds, loop_back_preds, cyclic_preds, loop_exit_preds = waiter_preds
        wait_id = f"__join_wait_{target}"
        signal_key = f"__join_wait_signal_{wait_id}"
        wait_fn = _make_join_wait_fn(
            wait_id,
            target,
            acyclic_preds,
            loop_back_preds,
            cyclic_preds,
            loop_exit_preds,
            topology,
        )
        _add_node_with_trace(graph, wait_id, wait_fn, trace)
        graph.add_conditional_edges(wait_id, _make_join_wait_router(signal_key, target), {target: target})
        target_ids.add(wait_id)
        waiters[target] = (wait_id, preds)
    relay_ids = list(trace.relay_targets.keys())
    for target, (wait_id, preds) in waiters.items():
        for pred in preds:
            graph.edges.discard((pred, target))
            graph.add_edge(pred, wait_id)
        for relay_id in relay_ids:
            graph.add_edge(relay_id, wait_id)


# ---------------------------------------------------------------------------
# Conditional edge routing
# ---------------------------------------------------------------------------


def _make_router_pass_fn(node_id: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A pass-through node function for Router nodes.

    A Router node makes no tool/agent call — it exists solely to host the
    outgoing conditional-edges router (built in ``build_graph_from_json``). It
    returns an empty update so the merged state is unchanged.
    """

    def _pass(state: dict[str, Any]) -> dict[str, Any]:
        return {}

    _pass.__name__ = f"router_pass_{node_id}"
    return _pass


def _make_hitl_pass_fn(node_id: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A pass-through node function for an agent-less HITL node with an edge gate.

    A HITL node carrying only a node-level ``hitl_config`` (no agent, no
    connector) has nothing to execute itself: its pause is the synthetic HITL
    gate compiled from its outgoing normal edge. Compiling the node body as a
    *manual* node as well produced TWO sequential pauses for one review — a
    manual interrupt under the node id, then the edge-gate interrupt under
    ``hitl_review_<source>_<target>`` (FAR-2866). The sample data shows one
    pause, claimed under the edge-gate id, so this body is a no-op and the gate
    is the single pause. The manual body is kept where no edge gate compiles
    (no outgoing normal edge), so a HITL node never loses its only pause.
    """

    def _pass(state: dict[str, Any]) -> dict[str, Any]:
        return {}

    _pass.__name__ = f"hitl_pass_{node_id}"
    return _pass


class RouterConfigError(ValueError):
    """Typed compile-time error for an invalid Router node configuration."""


def _validate_router_config(router_config: dict[str, Any], node_id: str) -> None:
    """Enforce Router-node compile-time invariants.

    A Router node MUST declare a ``default`` rule so every run has a defined
    terminal hop. This is enforced ONLY for new Router nodes (backward-compat:
    legacy ``conditional`` edges without a default remain valid — they fall
    back to the first normal target via ``_make_conditional_router``).
    """
    rules = router_config.get("rules") or []
    has_default = any(rule.get("default") for rule in rules)
    if not has_default and router_config.get("mode") != "classifier":
        raise RouterConfigError(f"Router node {node_id!r} has no 'default' rule; every Router node must declare an explicit default target.")


def _make_gate_kickback_router(
    normal_target: str,
    reject_target_str: str,
    *,
    review_id: str,
) -> Callable[[dict[str, Any]], str]:
    """Build a router that kicks back to reject_target on HITL rejection.

    Reject→correction edge: a gate config MAY declare a
    ``correction_target``. The router still kicks a rejection back to the plain
    ``reject_target`` — the correction DISPATCH happens in the gate node itself
    (``node_runner._hitl_review``), which invokes
    ``FeedbackManager.dispatch_reject_correction`` on a rejected gate that
    declares a ``correction_target`` (the automated reject→correction path).
    Routing a rejection to the ``correction_target`` here would be dead routing
    state; T1's ``recover_node`` override stays the break-glass path.

    Gate-identity check: this router sits on the gate's outgoing edge,
    so it normally runs immediately after the gate node consumed and validated
    a decision stamped for THIS gate. But the edge is ALSO reachable when the
    gate completed WITHOUT consuming a decision (condition / check-condition /
    autonomy skip), and ``_hitl_decision`` is never cleared from state — a
    stale ``rejected`` from an EARLIER gate would misroute this edge to the
    reject target. The decision's stamp must therefore match ``review_id``; a
    stale/foreign/missing stamp routes to the normal target.
    """

    def _router(state: dict[str, Any]) -> str:
        decision = state.get("_hitl_decision")
        if decision and isinstance(decision, dict) and decision.get("review_id") == review_id and decision.get("action") == "rejected":
            return reject_target_str
        return normal_target

    return _router


def _make_gate_terminate_router(
    normal_target: str,
    *,
    review_id: str,
) -> Callable[[dict[str, Any]], str]:
    """Build a router that ENDs the run on a stamped HITL rejection.

    The gate has no reject destination and no explicit ``on_reject: proceed``
    (nor a ``correction_target``), so a rejection must terminate instead of
    silently continuing to the approve target. Uses the SAME gate-identity
    gate-identity stamp check as :func:`_make_gate_kickback_router` - a
    stale/foreign/missing stamp (the gate was skipped and ``_hitl_decision``
    belongs to an earlier gate) routes to the normal target, never END.

    Returns LangGraph ``END``; the stream then exits NORMALLY, so
    ``executor._finalize_run_after_stream`` is responsible for downgrading the
    run to ``rejected`` (keyed on the gate artifact AND the committed
    ``hitl_claims`` row) rather than ``complete``.
    """

    def _router(state: dict[str, Any]) -> str:
        decision = state.get("_hitl_decision")
        if decision and isinstance(decision, dict) and decision.get("review_id") == review_id and decision.get("action") == "rejected":
            return END
        return normal_target

    return _router


class NoMatchingConditionError(ValueError, RouterNoMatchError):
    """No conditional edge matched and no fallback target exists (FAR-2865).

    Raised at run time by :func:`_make_conditional_router` rather than silently
    routing to whichever conditional edge happens to be declared last: edge
    order is not a routing decision. The skip is order-dependent, not a property
    of the seeded Demo Governance Pipeline — in that seed's declared order the
    last edge is the review edge, so the old ``compiled[-1]`` fallback routed
    *to* review; had the review edge been declared earlier, the same fallback
    would have skipped it.

    ``node`` is the source node whose outgoing conditional edges were evaluated
    and ``conditions`` lists every condition expression in declaration order.
    ``missing_field`` names the field a condition referenced that the state did
    not carry, when the evaluator could identify it.

    It subclasses :class:`RouterNoMatchError` (and keeps ``ValueError``) so the
    executor's existing no-match terminalization maps it to ``router_no_match`` /
    ``router.no_match`` exactly as it does a Router node no-match. A conditional
    edge is a routing decision like the Router primitive lowers onto the same
    machinery; without this the run would terminalize as an unclassified
    ``failed`` (``harness.unknown``), the inverse of the no-match contract
    pinned by ``test_execute_router_no_match_not_classed_as_failed``.
    """

    def __init__(
        self,
        *,
        node: str | None,
        conditions: list[str],
        missing_field: str | None = None,
    ) -> None:
        self.node = node
        # RouterNoMatchError's terminalization reads ``node_id``.
        self.node_id = node
        self.conditions = conditions
        self.missing_field = missing_field
        node_part = f"node {node!r}" if node is not None else "a node"
        cond_part = ", ".join(repr(expr) for expr in conditions) if conditions else "<none>"
        detail = f"the condition field {missing_field!r} is absent from the run state, so every condition evaluated false" if missing_field is not None else "every condition evaluated false"
        super().__init__(f"No conditional route matched for {node_part}: {detail}. Conditions: [{cond_part}]. Add a normal (unconditional) outgoing edge or an explicit default_target so an unmatched condition has a defined route; refusing to fall back to the last-declared conditional target.")


_PATH_ROOT_NODE_TYPES = frozenset({"subexpression", "index_expression", "projection", "filter_projection", "value_projection"})


def _field_root_name(node: dict[str, Any]) -> list[str]:
    """The root field name of a ``field`` AST node (``[]`` when not a string)."""
    value = node.get("value")
    return [value] if isinstance(value, str) else []


def _collect_child_roots(children: Any, *, skip_exprefs: bool) -> list[str]:
    """Collect root field names from AST *children*.

    ``skip_exprefs`` drops ``&expr`` arguments: a ``function_expression``'s
    exprefs address elements inside another argument's scope, never the root.
    """
    names: list[str] = []
    for child in children:
        if skip_exprefs and isinstance(child, dict) and child.get("type") == "expref":
            continue
        names.extend(_root_field_names(child))
    return names


def _root_field_names(node: Any) -> list[str]:
    """Path-root field names referenced by a parsed JMESPath AST node.

    Only fields that address the ROOT state object are returned: for ``a.b.c``
    that is ``a`` alone (``b``/``c`` are nested accessors), and for
    ``artifacts[?node_id=='x'].passed`` it is ``artifacts`` alone (``node_id``
    and ``passed`` address elements inside the list, not the run state). That
    keeps the missing-field probe honest — it only ever claims a TOP-LEVEL state
    field is absent.

    Two expression shapes need special handling or they leak element-scoped
    names as if they were root fields:

    * a ``pipe`` (``a | b.c``) evaluates its right side against the LEFT
      side's value, so only the left side references the root state (``a``);
    * a ``function_expression`` (``contains(map(&status, artifacts), 'ok')``)
      takes its arguments as children, and an ``expref`` argument (``&status``,
      ``&risk``) addresses an element inside ANOTHER argument's scope, never the
      root — so exprefs are skipped, not recursed into.
    """
    if not isinstance(node, dict):
        return []
    node_type = node.get("type")
    children = node.get("children") or []
    if node_type == "field":
        return _field_root_name(node)
    if node_type in _PATH_ROOT_NODE_TYPES or node_type == "pipe":
        # Only the first child is the path root; the rest are accessors into it.
        return _root_field_names(children[0]) if children else []
    if node_type == "expref":
        # ``&foo`` is evaluated against an element of another argument.
        return []
    return _collect_child_roots(children, skip_exprefs=node_type == "function_expression")


def _extract_missing_field(expr: str, state: dict[str, Any]) -> str | None:
    """Return the path-root field *expr* references that *state* lacks, if any.

    Returns ``None`` when every referenced root field is present, or when the
    expression shape cannot be probed — so the error stays honest rather than
    guessing at a field name.
    """
    parsed = compile_jmespath(expr)
    if parsed is None:
        return None
    for name in _root_field_names(parsed.parsed):
        if name not in state:
            return name
    return None


def _first_missing_condition_field(state: dict[str, Any], compiled: list[tuple[str, str]]) -> str | None:
    """The first condition field absent from *state*, or ``None``."""
    for expr, _target in compiled:
        missing = _extract_missing_field(expr, state)
        if missing is not None:
            return missing
    return None


def _make_conditional_router(
    conditional_edges: list[dict[str, Any]],
    normal_targets: list[str],
    default_target: str | None,
    *,
    source: str | None = None,
) -> Callable[[dict[str, Any]], str]:
    """Build a router function for conditional outgoing edges from a source node.

    Each conditional edge carries a ``condition_expression`` (JMESPath) that
    is evaluated against the full state dict.  The first matching edge's
    target is returned.

    Fallback precedence when no condition matches:

    1. the first *normal_target* (an unconditional edge from the same source,
       a deliberate graph default);
    2. *default_target* (an explicit ``default_target`` on a conditional edge).

    With neither, the router FAILS CLOSED with :class:`NoMatchingConditionError`
    naming the node and its condition expressions. It must never route to the
    last-declared conditional target: which edge is last depends on edge order,
    so an unmatched condition could silently skip a human review gate whenever
    the review edge is declared before the fallback target (FAR-2865).
    """
    compiled: list[tuple[str, str]] = []
    for edge in conditional_edges:
        expr: str = edge.get("condition_expression", "")
        target = _get_edge_val(edge, "target", "target_node_id")
        compiled.append((expr, target))

    condition_expressions = [expr for expr, _target in compiled]

    def _router(state: dict[str, Any]) -> str:
        for expr, target in compiled:
            if evaluate_jmespath_condition(state, expr):
                return target
        if normal_targets:
            return normal_targets[0]
        if default_target:
            return default_target
        if not compiled:
            raise ValueError("no edges to route through")
        raise NoMatchingConditionError(
            node=source,
            conditions=condition_expressions,
            missing_field=_first_missing_condition_field(state, compiled),
        )

    return _router


def _make_llm_router(
    routing_edges: list[dict[str, Any]],
    normal_targets: list[str],
    default_target: str | None,
) -> Callable[[dict[str, Any]], str]:
    """Build a router for LLM-driven conditional edges.

    Reads ``_llm_next_node`` from state (set by the LLM agent node) and
    returns the target of the first outgoing edge whose ``routing_label``
    matches.  If no match is found, returns *default_target*, then the first
    *normal_targets* entry, then the last routing edge's target, or raises.
    """
    label_to_target: dict[str, str] = {}
    for edge in routing_edges:
        label = edge.get("routing_label")
        if label:
            target = _get_edge_val(edge, "target", "target_node_id")
            label_to_target[str(label)] = target

    def _router(state: dict[str, Any]) -> str:
        next_node = state.get("_llm_next_node")
        if next_node and str(next_node) in label_to_target:
            return label_to_target[str(next_node)]
        if default_target:
            return default_target
        if normal_targets:
            return normal_targets[0]
        if label_to_target:
            return list(label_to_target.values())[-1]
        raise ValueError("no edges to route through")

    return _router


def _make_loop_counter_id(source: str, target: str) -> str:
    """Return the deterministic synthetic node id for a loop edge's counter."""
    return f"__loop_counter_{source}_{target}"


def make_loop_counter_fn(loop_key: str) -> Any:
    """Return an async node function that increments a loop edge's counter.

    LangGraph discards in-place mutations of the state dict performed by
    routers (the state dict is shallow-copied per superstep), so a router
    cannot persist ``_iteration_counts`` across iterations and
    ``max_iterations`` never trips — the run loops until GraphRecursionError.

    The idiomatic fix is a real NODE that returns the incremented counter as
    a state update. This node does no LLM/sandbox work: it reads the current
    counts, bumps the one for *loop_key*, and returns
    ``{"_iteration_counts": counts}`` (a genuine update the reducer persists).
    """

    async def _counter_node(state: dict[str, Any]) -> dict[str, Any]:
        counts = dict(state.get("_iteration_counts") or {})
        counts[loop_key] = int(counts.get(loop_key, 0)) + 1
        await asyncio.sleep(0)
        return {"_iteration_counts": counts}

    _counter_node.__name__ = f"loop_counter_{loop_key}"
    return _counter_node


def _hit_max_iterations(state: dict[str, Any], loop_key: str, max_iterations: int) -> bool:
    """Return True when the loop counter for *loop_key* has reached *max_iterations*."""
    if max_iterations <= 0:
        return False
    counts = state.get("_iteration_counts")
    count = int(counts.get(loop_key, 0)) if isinstance(counts, dict) else 0
    return count >= max_iterations


def _make_loop_counter_router(
    loop_key: str,
    target: str,
    default_target: str,
    max_iterations: int,
    condition_expression: str | None,
) -> Callable[[dict[str, Any]], str]:
    """Build a read-only router for a loop edge's counter node.

    The counter node just returned the incremented count as a real state
    update, so this router reads ``_iteration_counts`` and decides whether to
    continue looping or exit to *default_target*. It never mutates state.

    Router logic (first match wins):
    1. If *max_iterations* > 0 and counter >= max_iterations → exit to default_target
    2. If *condition_expression* is set and truthy → loop back to *target*
    3. If *condition_expression* is set and falsy → exit to default_target
    4. If neither condition nor max_iterations → always loop back to *target*
       (relies on RunawayGuard for infinite-loop protection)
    """
    compiled_expr = jmespath.compile(condition_expression) if condition_expression else None

    def _router(state: dict[str, Any]) -> str:
        if _hit_max_iterations(state, loop_key, max_iterations):
            return default_target
        if compiled_expr is not None:
            if evaluate_jmespath_condition(state, condition_expression):
                return target
            return default_target
        return target

    return _router


# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------


# Keys whose values should be CONCATENATED (not replaced) when multiple nodes
# write to the same channel in the same superstep (e.g. parallel branches).
# Ordering: LangGraph applies a reducer once per task completion in the
# superstep's completion order, so the concatenation order == completion order.
# NOTE: only LIST-valued keys actually concatenate — dict-valued keys here
# (none today; `_iteration_counts` is dict-valued but written by loop counters)
# fall through to whole-key replacement. See `_pipeline_state_reducer`.
_CONCAT_KEYS: frozenset[str] = frozenset(
    {
        "artifacts",
        "_hitl_reviews",
        "_hitl_gates",  # _hitl_gates: transition shim
        "_run_context_write_log",
        "_iteration_counts",
        _COMPLETED_NODES_KEY,
        POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY,
    }
)


def _should_concat_list(current: dict[str, Any], key: str, value: Any) -> bool:
    """True when *value* should be appended to the existing list for *key*."""
    return key in _CONCAT_KEYS and key in current and isinstance(current[key], list) and isinstance(value, list)


def _should_merge_run_context(current: dict[str, Any], key: str, value: Any) -> bool:
    """True when *value* is a run_context dict to merge per-key over the current one."""
    return key == "run_context" and isinstance(value, dict) and isinstance(current.get(key), dict)


def _pipeline_state_reducer(current: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Merge a single state update, concatenating list-valued keys for parallel writes.

    Two distinct parallel-write semantics (§8.18 run-context last-write-wins):

    - ``_CONCAT_KEYS`` (lists): every writer's list is appended, in superstep
      completion order. Each parallel branch contributes its own entries, so
      ``artifacts`` / ``_run_context_write_log`` / ``_hitl_reviews`` never
      clobber each other.
    - ``run_context`` (dict): merged per-key with LAST-WRITE-WINS — each write
      applies only the keys it carries onto the current ``run_context``; when
      two parallel context-setters write the SAME key, the write whose reducer
      application lands last (superstep completion order) wins. This preserves
      seeded keys (``cancelled``, ``input``, ``_pipeline_default_autonomy``,
      ``_pipeline_max_autonomy``)
      and parallel writes to DISJOINT keys both land. The outcome is
      deterministic for a given run but order-dependent, which is why
      same-key parallel writes are flagged as a pipeline validation warning at
      save time (see ``GraphValidator._check_parallel_run_context_writes``).

    Known limitation — ``_iteration_counts`` is NOT list-valued: the loop-edge
    counter node returns a DICT (``make_loop_counter_fn``), so it never matches
    the ``_CONCAT_KEYS`` concat branch and falls through to whole-key
    replacement. This is correct for a single loop, but two loops running in
    the same superstep (a fan-out whose branches each carry a loop edge) would
    last-write-wins clobber each other's counters. Mitigation: the compile path
    routes ALL outgoing edges of a loop source through the counter (single
    target), so parallel loops require a deliberate multi-loop fan-out — an
    uncommon shape that should be revisited with a per-key merge if needed.

    A non-dict ``run_context`` update falls back to whole-key replacement
    (legacy behaviour).
    """
    result = dict(current)
    for k, v in update.items():
        if _should_concat_list(result, k, v):
            result[k] = result[k] + v
        elif _should_merge_run_context(result, k, v):
            result[k] = {**result[k], **v}
        else:
            result[k] = v
    return result


def _compute_dag_ancestor_ids(
    node_ids: list[str],
    edges: list[dict[str, Any]],
) -> dict[str, frozenset[str]]:
    """Compute each node's transitive DAG-ancestor id set.

    Ancestors are computed over FORWARDING edges only — reject edges are
    EXCLUDED: a reject edge is a correction kick-back that re-enters the same
    logical flow (its source's own ancestors already flow to the reject
    target through the re-run), not a new data dependency (matching
    ``_group_forwarding_edges`` / the retry-wrapper adjacency above, which
    also skip reject edges).

    Cycle-safe: the closure is a BFS over the REVERSE forwarding adjacency
    with a visited set, so a malformed cyclic graph can never loop forever (a
    cycle simply makes its members mutual ancestors). The target node's own
    id is NEVER in its own set. Pure over the graph_json — no I/O, computed
    once per compile (cache-consistent: derives from the same topology the
    struct hash covers).
    """
    reverse: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for edge_def in edges:
        if _get_edge_type(edge_def) == "reject":
            continue
        src = str(_get_edge_val(edge_def, "source", "source_node_id"))
        tgt = str(_get_edge_val(edge_def, "target", "target_node_id"))
        reverse.setdefault(tgt, []).append(src)
        reverse.setdefault(src, [])
    ancestry: dict[str, frozenset[str]] = {}
    for node_id in node_ids:
        seen: set[str] = set()
        stack = list(reverse.get(node_id, []))
        while stack:
            current = stack.pop()
            if current in seen or current == node_id:
                continue
            seen.add(current)
            stack.extend(reverse.get(current, []))
        ancestry[node_id] = frozenset(seen)
    return ancestry


def _wrap_environment_profile_context(  # NOSONAR S3776 - per-node profile context wrapper contract
    node_def: dict[str, Any],
    node_fn: Any,
) -> Any:
    if node_def.get("node_type") != "sandbox_agent" or RESOLVED_ENVIRONMENT_PROFILE_FIELD not in node_def:
        return node_fn
    node_id = str(node_def.get("id"))

    async def _scoped_node(state: dict[str, Any]) -> Any:
        effective_raw = node_def.get(RESOLVED_ENVIRONMENT_PROFILE_FIELD)
        effective_id = str(effective_raw) if effective_raw is not None else None
        pins = get_run_environment_profile_pins()
        entry = leaf_pin_for_node(pins, node_id) if pins is not None else None
        scope_source = entry.get("scope_source") if isinstance(entry, dict) else None
        pinned_digest = entry.get("profile_runtime_digest") if isinstance(entry, dict) else None
        binding = NodeProfileBindingContext(
            node_id=node_id,
            effective_profile_id=effective_id,
            scope_source=scope_source,
            pinned_digest=pinned_digest,
            has_pin=isinstance(entry, dict),
        )
        binding_token = set_node_profile_binding_context(binding)
        conformance_token = None
        current_ctx = _conformance_ctx_cv.get()
        if current_ctx is not None and len(current_ctx) >= 3:
            updated = list(current_ctx)
            updated[2] = uuid.UUID(effective_id) if effective_id is not None else None
            conformance_token = _conformance_ctx_cv.set(tuple(updated))
        try:
            return await node_fn(state)
        finally:
            if conformance_token is not None:
                _conformance_ctx_cv.reset(conformance_token)
            reset_node_profile_binding_context(binding_token)

    return _scoped_node


def _make_node_fn(
    node_def: dict[str, Any],
    *,
    timeout: int,
    session_factory: Callable[..., Any] | None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
    dag_ancestor_ids: frozenset[str] | None = None,
    has_edge_gate: bool = False,
) -> Any:
    """Build the LangGraph node function for a single node def (no graph add).

    ``has_edge_gate`` is true when this node's outgoing normal edges will
    compile a synthetic HITL gate (computed by :func:`_assemble_nodes` through
    the shared :func:`classify_source_dispatch`). It only affects an
    agent-less, connector-less ``hitl`` node: its body passes straight through
    so the compiled edge gate is the ONE pause (FAR-2866), instead of a second
    manual pause under the node id.
    """
    node_id: str = str(node_def["id"])
    role: str | None = node_def.get("role")
    node_type: str = node_def.get("node_type", "agent")
    max_input_length: int | None = node_def.get("max_input_length")
    token_budget: int | None = node_def.get("token_budget")

    if node_type not in ("agent", "manual", "connector", "dispatch", "sandbox_agent", "router", "hitl", "licence_gate"):
        raise ValueError(f"Unknown node_type {node_type!r} for node {node_id!r}")

    connector_binding = node_def.get("connector_binding")

    if node_type in ("dispatch", "connector") and not connector_binding:
        # A dispatch node's whole job is its binding. With
        # none it used to fall through to the general agent-node factory and
        # silently execute as an LLM node — no dispatch, no error. Fail LOUD at
        # graph build instead (the API model rejects the shape at save time;
        # this catches hand-written and legacy graphs).

        # A ``connector`` node is the same shape — its whole job is the

        # binding, and the ownerless fall-through below is the general LLM
        # factory. A binding-less connector node therefore ran as an agent node
        # with no agent instead of failing; same guard, same message shape.
        raise ValueError(f"{node_type.capitalize()} node {node_id!r} has no connector_binding")

    if node_type == "sandbox_agent":
        sandbox_fn = make_sandbox_agent_fn(
            node_def,
            timeout=timeout,
            session_factory=session_factory,
            pipeline_stdout_retention_config=pipeline_stdout_retention_config,
        )
        return _wrap_environment_profile_context(node_def, sandbox_fn)
    if node_type == "licence_gate":
        # FAR-2935: a deterministic, model-free policy gate. It reads the run's
        # manifest snapshot, evaluates the versioned policy + baseline waivers
        # (recording the verdict) and raises when the verdict blocks.
        return make_licence_gate_fn(node_def, timeout=timeout)
    # The ONE routing predicate, shared with ``connector_binding_operation`` /
    # ``node_fires_dispatch_job`` (connectors.base): a binding is routed to the
    # connector unless this node type builds its own node function first
    # (sandbox_agent above; an ``agent`` node with an ``agent_id`` below, which
    # runs the LLM factory). Keying the run classifier on the binding WITHOUT
    # this gate stamped an ``agent``-node graph ``dispatched`` although nothing
    # fires, so both sides now ask the same function.
    if node_routes_binding_to_connector(node_def):
        return make_connector_fn(node_def, timeout=timeout, session_factory=session_factory)
    if node_type == "manual":
        return make_manual_node_fn(node_def, timeout=timeout)
    if node_type == "router":
        # Router node: a pure decision node. It produces no artifact of its
        # own — it simply passes state through so the conditional-edges router
        # (built in build_graph_from_json) can pick the next hop.
        return _make_router_pass_fn(node_id)
    if node_type == "hitl":
        # HITL node: produces output like a normal node (agent / connector /
        # manual) and its OUTGOING edges are gated by the node's hitl_config
        # (injected at compile time in build_graph_from_json). The gate path is
        # identical to the legacy edge-level HITL gate.
        if node_def.get("agent_id"):
            return _maybe_wrap_continuous_improvement(
                make_node_fn(
                    node_def,
                    role=role,
                    timeout=timeout,
                    max_input_length=max_input_length,
                    token_budget=token_budget,
                    dag_ancestor_ids=dag_ancestor_ids,
                ),
                node_def,
                role=role,
                session_factory=session_factory,
            )
        if connector_binding:
            return make_connector_fn(node_def, timeout=timeout, session_factory=session_factory)
        if has_edge_gate:
            # FAR-2866: the node itself has nothing to execute and its outgoing
            # normal edge compiles the HITL gate — let the gate be the single
            # pause instead of also interrupting as a manual node.
            return _make_hitl_pass_fn(node_id)
        return make_manual_node_fn(node_def, timeout=timeout)
    # agent nodes (with or without a frozen agent_id) and connector nodes
    # without a binding default to the general agent node factory.
    return _maybe_wrap_continuous_improvement(
        make_node_fn(
            node_def,
            role=role,
            timeout=timeout,
            max_input_length=max_input_length,
            token_budget=token_budget,
            dag_ancestor_ids=dag_ancestor_ids,
        ),
        node_def,
        role=role,
        session_factory=session_factory,
    )


def _maybe_wrap_continuous_improvement(
    node_fn: Any,
    node_def: dict[str, Any],
    *,
    role: str | None,
    session_factory: Callable[..., Any] | None,
) -> Any:
    """Wrap a continuous-improvement agent node with its record step (FAR-2939).

    Only the two catalogue pipelines' agent nodes carry these roles, so every
    other graph is unaffected. The import is lazy to keep the engine's import
    graph unchanged for the common path.
    """
    from farna.core.pipeline_engine.continuous_improvement_nodes import (
        is_continuous_improvement_role,
        wrap_continuous_improvement_node,
    )

    if role is None or not is_continuous_improvement_role(role):
        return node_fn
    return wrap_continuous_improvement_node(node_fn, node_def, role=role, session_factory=session_factory)


def make_scatter_node_fn(
    node_def: dict[str, Any],
    *,
    timeout: int,
    session_factory: Callable[..., Any] | None = None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
) -> Any:
    """Build the runtime node function for a scatter (fan-out) node.

    At execution the split source port is read from ``state``; it is expanded
    into N child branches (each a unique ``child_id``) which are executed
    sequentially by the standard node factory in P3. Per-child outputs are
    written back into state keyed by their child id, plus a
    ``__scatter_manifest__`` map so a downstream join can locate them. An empty
    split source succeeds vacuously (no child calls).
    """
    parent_id = str(node_def["id"])
    fan_out = node_def["fan_out"]
    split = fan_out.get("split") if isinstance(fan_out, dict) else fan_out.split

    async def _fn(state: dict[str, Any]) -> dict[str, Any]:
        items = state.get(split) or [] if split is not None else []
        status_map: dict[str, str] = {}

        async def execute_child(child_def: dict[str, Any]) -> Any:
            child_fn = _make_node_fn(
                child_def,
                timeout=timeout,
                session_factory=session_factory,
                pipeline_stdout_retention_config=pipeline_stdout_retention_config,
            )
            child_id = str(child_def["id"])
            item = child_def.get("scatter_item")
            # Deliver the per-item payload to the child so each branch processes
            # its OWN item rather than an identical copy of the parent state.
            # The item is injected as the child's run_context input (the
            # conventional agent input channel, rendered into the prompt as
            # ``{{ input }}``) and mirrored under ``__scatter_item__`` for direct
            # template reference (``{{ state.__scatter_item__ }}``).
            child_state = dict(state)
            run_ctx = dict(child_state.get("run_context") or {})
            run_ctx["input"] = item
            child_state["run_context"] = run_ctx
            child_state["__scatter_item__"] = item
            try:
                out = await child_fn(child_state)
                status_map[child_id] = "succeeded"
                return out
            except Exception as exc:  # record per-branch failure
                # A child failure must NOT abort the whole scatter: record the
                # failed branch so a downstream join can apply its partial-failure
                # policy (``join_partial_policy="fail"`` raises; the default
                # ``collect_and_proceed`` aggregates the partial result). This is
                # what makes ``__scatter_read`` statuses real at runtime
                # §4 B).
                status_map[child_id] = "failed"
                return {"error": str(exc), "_scatter_child_failed": True}

        results = await run_scatter_node(node_def, items=list(items), execute_child=execute_child)
        manifest = [str(k) for k in results]
        update: dict[str, Any] = dict(results)
        if manifest:
            update["__scatter_manifest__"] = {parent_id: manifest}
        if status_map:
            update["__scatter_status__"] = status_map
        return update

    return _fn


def make_join_node_fn(
    node_def: dict[str, Any],
) -> Any:
    """Build the runtime node function for a join (fan-in) node.

    Gathers each collected branch's output from ``state`` (located via the
    ``__scatter_manifest__`` written by the upstream scatter node), then
    aggregates them per the node's ``aggregate`` spec. The aggregated value is
    written back under the join node's own id.
    """
    node_id = str(node_def["id"])
    collect = node_def.get("collect") or []

    def _fn(state: dict[str, Any]) -> dict[str, Any]:
        manifest_map = state.get("__scatter_manifest__", {})
        status_map = state.get("__scatter_status__", {})
        collected = [
            {
                "node_id": child_id,
                "output": state.get(child_id),
                "status": status_map.get(child_id, "succeeded"),
            }
            for spec in collect
            for child_id in manifest_map.get(spec.get("node") if isinstance(spec, dict) else spec.node, [])
        ]
        result = run_join_node(node_def, collected=collected)
        return {node_id: result.get("aggregated")}

    return _fn


def _build_raw_node_fn(
    node_def: dict[str, Any],
    *,
    timeout: int,
    session_factory: Callable[..., Any] | None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
    dag_ancestor_ids: frozenset[str] | None = None,
    has_edge_gate: bool = False,
) -> Any:
    """Return the raw (un-retry-wrapped) callable for a node def.

    The same branching used by the node-adding path (join / scatter /
    agent / connector / manual / sandbox). Returns the callable rather than
    adding it to the graph so the retry/compensation wrapper can be applied
    around it (runtime wiring). *has_edge_gate* is forwarded to
    :func:`_make_node_fn` (see there).
    """
    node_type: str = node_def.get("node_type", "agent")

    # Compile-time fail-closed validation of scatter/join
    # configuration (typed error surfaces before any execution).
    validate_scatter_join_node(node_def)

    if node_type == "join":
        return make_join_node_fn(node_def)

    if node_def.get("fan_out") is not None and node_type in ("agent", "sandbox_agent"):
        return make_scatter_node_fn(
            node_def,
            timeout=timeout,
            session_factory=session_factory,
            pipeline_stdout_retention_config=pipeline_stdout_retention_config,
        )

    return _make_node_fn(
        node_def,
        timeout=timeout,
        session_factory=session_factory,
        pipeline_stdout_retention_config=pipeline_stdout_retention_config,
        dag_ancestor_ids=dag_ancestor_ids,
        has_edge_gate=has_edge_gate,
    )


def _build_reject_targets(edges: list[dict[str, Any]]) -> dict[str, str]:
    """Map each source that has a reject edge to that edge's target."""
    return {_get_edge_val(edge_def, "source", "source_node_id"): _get_edge_val(edge_def, "target", "target_node_id") for edge_def in edges if _get_edge_type(edge_def) == "reject"}


def _group_forwarding_edges(edges: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group non-reject edges by their source node id."""
    source_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for edge_def in edges:
        if _get_edge_type(edge_def) == "reject":
            continue
        source = _get_edge_val(edge_def, "source", "source_node_id")
        source_edges[source].append(edge_def)
    return source_edges


def _normal_targets_for(edges: list[dict[str, Any]], target_ids: set[str]) -> list[str]:
    """Collect a node's normal edge targets, registering each as a graph target."""
    normal_targets = []
    for edge_def in edges:
        tgt = _get_edge_val(edge_def, "target", "target_node_id")
        normal_targets.append(tgt)
        target_ids.add(tgt)
    return normal_targets


def _resolve_loop_default_target(loop_edge: dict[str, Any], normal_targets: list[str], source: str) -> str:
    """Resolve a loop edge's exit target: explicit, first normal target, or error."""
    default_target_raw = loop_edge.get("default_target")
    if default_target_raw:
        return str(default_target_raw)
    if normal_targets:
        return normal_targets[0]
    msg = f"loop edge from '{source}' requires default_target (no normal targets available)"
    raise ValueError(msg)


def _add_loop_edges(
    graph: StateGraph[Any],
    source: str,
    loop_edges: list[dict[str, Any]],
    normal: list[dict[str, Any]],
    target_ids: set[str],
    *,
    entry_node: str | None = None,
    trace: _CompileTrace | None = None,
) -> None:
    """Compile loop edges via synthetic counter nodes and read-only routers.

    The counter lives on a synthetic NODE, not the router: LangGraph discards
    router-side in-place state mutations across supersteps, so max_iterations
    would never trip and the run would hang until GraphRecursionError. The
    counter node returns the incremented count as a real state update, and a
    read-only router on it picks the next hop. ``entry_node`` is the barrier
    node the counter is attached to when a check barrier fronts *source*
    (ADR 078), so the barrier runs before the loop router can pick a hop.
    """
    normal_targets = [_get_edge_val(edge_def, "target", "target_node_id") for edge_def in normal]
    target_ids.update(normal_targets)
    attach = entry_node or source

    for loop_edge in loop_edges:
        target = _get_edge_val(loop_edge, "target", "target_node_id")
        max_iterations = int(loop_edge.get("max_iterations", 0))
        condition_expression = loop_edge.get("condition_expression")
        default_target_str = _resolve_loop_default_target(loop_edge, normal_targets, source)

        loop_key = f"{source}->{target}"
        counter_id = _make_loop_counter_id(source, target)
        _add_node_with_trace(graph, counter_id, make_loop_counter_fn(loop_key), trace)
        graph.add_edge(attach, counter_id)

        counter_router = _make_loop_counter_router(
            loop_key,
            target,
            default_target_str,
            max_iterations,
            condition_expression,
        )
        _install_router(graph, counter_id, counter_router, [target, default_target_str], target_ids, trace)
        if trace is not None:
            trace.loop_counter_owners.add(counter_id)
            for relay_id in trace.relays_by_owner.get(counter_id, ()):
                relay_target = trace.relay_targets[relay_id]
                if relay_target == target:
                    trace.loop_back_edges.add((relay_id, target))
                else:
                    trace.loop_exit_relays[relay_id] = relay_target
        target_ids.add(target)
        target_ids.add(default_target_str)


def _find_conditional_default(conditional_edges: list[dict[str, Any]]) -> str | None:
    """Return the last explicit default_target declared on any conditional edge."""
    default_target: str | None = None
    for edge_def in conditional_edges:
        dft = edge_def.get("default_target")
        if dft:
            default_target = str(dft)
    return default_target


def _add_llm_routing(
    graph: StateGraph[Any],
    source: str,
    source_node_def: dict[str, Any],
    conditional: list[dict[str, Any]],
    normal: list[dict[str, Any]],
    target_ids: set[str],
    *,
    entry_node: str | None = None,
    trace: _CompileTrace | None = None,
) -> None:
    """Compile LLM-driven conditional routing for a source node.

    All outgoing edges from this node are handled by the LLM router.
    ``entry_node`` is the barrier node the router is attached to when a check
    barrier fronts *source* (ADR 078).
    """
    llm_edges = conditional or normal
    normal_targets = _normal_targets_for(normal, target_ids)
    default_target: str | None = source_node_def.get("default_target")

    router = _make_llm_router(llm_edges, normal_targets, default_target)
    possible_targets = [_get_edge_val(edge, "target", "target_node_id") for edge in llm_edges]
    possible_targets.extend(normal_targets)
    if default_target:
        possible_targets.append(str(default_target))
    _install_router(graph, entry_node or source, router, possible_targets, target_ids, trace)


def _add_conditional_routing(
    graph: StateGraph[Any],
    source: str,
    conditional: list[dict[str, Any]],
    normal: list[dict[str, Any]],
    target_ids: set[str],
    *,
    entry_node: str | None = None,
    trace: _CompileTrace | None = None,
) -> None:
    """Compile JMESPath conditional routing for a source node.

    All outgoing edges from this source are handled by the router.
    ``entry_node`` is the barrier node the router is attached to when a check
    barrier fronts *source* (ADR 078); the error message still names *source*.
    """
    normal_targets = _normal_targets_for(normal, target_ids)
    default_target = _find_conditional_default(conditional)

    router = _make_conditional_router(conditional, normal_targets, default_target, source=source)
    possible_targets = [_get_edge_val(edge, "target", "target_node_id") for edge in conditional]
    possible_targets.extend(normal_targets)
    if default_target:
        possible_targets.append(str(default_target))
    _install_router(graph, entry_node or source, router, possible_targets, target_ids, trace)


def _add_hitl_review_edge(
    graph: StateGraph[Any],
    source: str,
    target: str,
    hitl_config: dict[str, Any],
    *,
    target_ids: set[str],
    gate_node_ids: set[str],
    reject_targets_by_source: dict[str, str],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    node_type_map: dict[str, str],
    edge_source: str | None = None,
    trace: _CompileTrace | None = None,
) -> None:
    """Insert a HITL gate node between *edge_source* and *target*.

    *source* remains the logical pipeline node (review id, reject lookup, check
    ownership) while ``edge_source`` is the graph tail that feeds the gate — a
    check barrier node when one fronts *source* (ADR 078). Kick-back target
    priority: gate config ``reject_target`` first, then the source's reject edge
    target.
    """
    review_id = _make_review_id(source, target)
    hitl_config["review_id"] = review_id
    # Kick-back target for HITL rejection routing.
    # Priority: gate config reject_target > reject edge target.
    reject_target: str | None = hitl_config.get("reject_target")
    if reject_target is None:
        reject_target = reject_targets_by_source.get(source)
    # Stamp the compile-time disposition onto the gate config BEFORE
    # the gate fn is built, so the gate node's rejected artifact carries it
    # (the executor finalize keys its ``rejected`` downgrade on it).
    hitl_config["reject_disposition"] = resolve_reject_disposition(hitl_config, has_reject_route=bool(reject_target))
    node_checks = check_definitions_by_node.get(source) if check_definitions_by_node is not None else None
    _add_node_with_trace(
        graph,
        review_id,
        make_hitl_review_fn(
            hitl_config,
            check_definitions=node_checks,
            session_factory=session_factory,
            org_id=org_id,
            node_type_map=node_type_map,
        ),
        trace,
    )
    graph.add_edge(edge_source or source, review_id)

    if reject_target:
        reject_target_str = str(reject_target)
        gate_router = _make_gate_kickback_router(
            target,
            reject_target_str,
            review_id=review_id,
        )
        _install_router(graph, review_id, gate_router, [target, reject_target_str], target_ids, trace)
        target_ids.add(reject_target_str)
    elif resolve_reject_disposition(hitl_config, has_reject_route=False) == REJECT_DISPOSITION_TERMINATE:
        # No reject route, no correction_target, no explicit
        # ``on_reject: proceed`` -> a stamped rejection ENDS the run. The
        # approve target stays reachable via the same conditional edge.
        _install_router(graph, review_id, _make_gate_terminate_router(target, review_id=review_id), [target, END], target_ids, trace)
    else:
        # Explicit ``on_reject: proceed`` (or an automated correction_target):
        # a rejection continues to the approve target, as before.
        graph.add_edge(review_id, target)

    gate_node_ids.add(review_id)
    target_ids.add(review_id)


def _add_normal_edges(
    graph: StateGraph[Any],
    source: str,
    normal: list[dict[str, Any]],
    *,
    target_ids: set[str],
    gate_node_ids: set[str],
    reject_targets_by_source: dict[str, str],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    node_type_map: dict[str, str],
    edge_source: str,
    trace: _CompileTrace | None = None,
) -> None:
    """Add direct edges (or HITL-gated edges) for a source's normal edges.

    ``edge_source`` is the barrier node that replaces *source* as the tail of
    every forwarding edge when a check barrier fronts it (ADR 078), including
    the tail feeding each HITL gate. ``check_definitions_by_node`` here is the
    gate-filtered map: the barrier owns automatic block checks, so gates keep
    only their non-block checks. Aggregated convergence waits are installed
    after all edges exist by :func:`_install_join_waiters`.
    """
    for edge_def in normal:
        target = _get_edge_val(edge_def, "target", "target_node_id")
        hitl_config = edge_def.get("hitl_review_config")
        if hitl_config:
            _add_hitl_review_edge(
                graph,
                source,
                target,
                hitl_config,
                target_ids=target_ids,
                gate_node_ids=gate_node_ids,
                reject_targets_by_source=reject_targets_by_source,
                check_definitions_by_node=check_definitions_by_node,
                session_factory=session_factory,
                org_id=org_id,
                node_type_map=node_type_map,
                edge_source=edge_source,
                trace=trace,
            )
        else:
            target_ids.add(target)
            graph.add_edge(edge_source, target)


# ---------------------------------------------------------------------------
# build_graph_from_json assembly helpers (S3776 decomposition)
#
# The builder's orchestration splits into three phases with identical graph
# mutation ordering to the original single function: (1) _assemble_nodes adds
# every pipeline node's wrapped callable, (2) _assemble_edges compiles every
# edge / gate / router, (3) the caller picks the entry point from the returned
# target-id set.
# ---------------------------------------------------------------------------


def _classify_outgoing_edges(
    src_edges: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a source's forwarding edges into conditional / loop / normal lists."""
    conditional = [e for e in src_edges if _get_edge_type(e) == "conditional"]
    loop_edges = [e for e in src_edges if _get_edge_type(e) == "loop"]
    normal = [e for e in src_edges if _get_edge_type(e) not in ("conditional", "loop")]
    return conditional, loop_edges, normal


def _inject_node_hitl_configs(
    source: str,
    normal: list[dict[str, Any]],
    source_node_def: dict[str, Any],
) -> None:
    """Stamp a HITL node's ``hitl_config`` onto each of its normal outgoing edges.

    HITL node: compile-equivalent to the legacy edge-level
    HITL gate. Inject the node's hitl_config onto every outgoing (normal) edge
    so the existing synthetic-gate path picks it up unchanged. Mutates the edge
    dicts in place, before :func:`_add_normal_edges` reads them back.
    """
    hitl_config = dict(source_node_def.get("hitl_config") or {})
    for edge in normal:
        review_id = _make_review_id(source, _get_edge_val(edge, "target", "target_node_id"))
        edge["hitl_review_config"] = {**hitl_config, "review_id": review_id}


def _register_router_rule_targets(nodes: list[dict[str, Any]], target_ids: set[str]) -> None:
    """Register every Router-node rule/default target in *target_ids*.

    Router nodes route via ``router_config`` (not outgoing edges), so their rule
    targets are never seen by the edge-driven ``target_ids`` population. The
    entry-point selection below must not pick a router's rule target as the
    pipeline entry node (a router whose rule target sorts first in *nodes* would
    otherwise become the entry, leaving the real entry + router dead).
    """
    router_nodes = [n for n in nodes if (n.get("node_type") or "agent") == "router"]
    for router_node in router_nodes:
        router_config = router_node.get("router_config") or {}
        for rule in router_config.get("rules", []) or []:
            target = rule.get("target") or rule.get("target_port")
            if target is not None:
                target_ids.add(str(target))


def _group_retry_adjacency(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Build the per-node incoming/outgoing edge sets used by the retry wrapper.

    Reject edges are excluded (a reject edge is a kick-back, not a new data
    dependency). Returned as ``(incoming_by_node, outgoing_by_node)``, both
    pre-seeded with every node id so each node resolves to a list.
    """
    incoming_by_node: dict[str, list[dict[str, Any]]] = {str(n["id"]): [] for n in nodes}
    outgoing_by_node: dict[str, list[dict[str, Any]]] = {str(n["id"]): [] for n in nodes}
    for edge_def in edges:
        if _get_edge_type(edge_def) == "reject":
            continue
        src = _get_edge_val(edge_def, "source", "source_node_id")
        tgt = _get_edge_val(edge_def, "target", "target_node_id")
        outgoing_by_node.setdefault(str(src), []).append(edge_def)
        incoming_by_node.setdefault(str(tgt), []).append(edge_def)
    return incoming_by_node, outgoing_by_node


def _assemble_nodes(
    graph: StateGraph[Any],
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    *,
    pipeline_node_timeout_seconds: int,
    session_factory: Callable[..., Any] | None,
    pipeline_retry_policy: dict[str, Any] | None,
    node_idempotency_key: Callable[[str, dict[str, Any]], str | None] | None,
    pipeline_stdout_retention_config: dict[str, Any] | None,
    trace: _CompileTrace | None = None,
) -> None:
    """Build and add every pipeline node's wrapped callable to *graph*.

    Per-node DAG-ancestor id sets (over forwarding edges), frozen at
    compile time and threaded into the agent node fns so the node-start
    work_item_refs injection (node_runner ``make_node_fn``) can union the
    ancestors' emissions with the create-time refs through the pure
    ``collect_injected_refs`` collector. Derived purely from graph_json
    topology — cache-consistent with the struct hash.

    Every node's raw callable is built FIRST, then each is wrapped with the P5
    retry/compensation wrapper. Wrapping after a full pass lets the wrapper
    resolve OTHER nodes' raw fns (per-edge retry re-executes the SOURCE; a
    compensation edge invokes the on_failure_target), which is impossible in a
    single pass (the source/target fn may not exist yet).
    """
    dag_ancestors_by_node = _compute_dag_ancestor_ids([str(n["id"]) for n in nodes], edges)
    forwarding_by_source = _group_forwarding_edges(edges)

    raw_fns: dict[str, Any] = {}
    for node_def in nodes:
        node_timeout = node_def.get("timeout_seconds")
        timeout = pipeline_node_timeout_seconds if node_timeout is None else node_timeout
        # FAR-2866: does this node's own outgoing edge compile a HITL gate? An
        # agent-less HITL node must then NOT also pause as a manual node. The
        # flag uses the same shared classifier ``_link_sources`` dispatches on
        # (M7), so the node body and the edge compile can never disagree about
        # whether a gate exists.
        node_id = str(node_def["id"])
        has_edge_gate = bool(classify_source_dispatch(forwarding_by_source.get(node_id, []), node_def).gate_edges)
        raw_fns[node_id] = _build_raw_node_fn(
            node_def,
            timeout=timeout,
            session_factory=session_factory,
            pipeline_stdout_retention_config=pipeline_stdout_retention_config,
            dag_ancestor_ids=dag_ancestors_by_node.get(node_id),
            has_edge_gate=has_edge_gate,
        )

    # Node-id-to-def lookup for the retry wrapper (source fail-closed + retry config).
    retry_nodes_by_id: dict[str, dict[str, Any]] = {str(n["id"]): n for n in nodes}
    # Per-node incoming/outgoing edge sets for per-edge retry + compensation.
    incoming_by_node, outgoing_by_node = _group_retry_adjacency(nodes, edges)

    for node_def in nodes:
        node_id = str(node_def["id"])
        wrapped = make_retrying_node_fn(
            raw_fns[node_id],
            node_id=node_id,
            node_def=node_def,
            pipeline_retry_policy=pipeline_retry_policy,
            outgoing_edges=outgoing_by_node.get(node_id, []),
            incoming_edges=incoming_by_node.get(node_id, []),
            raw_fn_resolver=raw_fns.get,
            idempotency_key=node_idempotency_key,
            node_defs=retry_nodes_by_id,
        )
        _add_node_with_trace(graph, node_id, wrapped, trace)


@dataclasses.dataclass(frozen=True)
class SourceDispatch:
    """Which compile branch a source takes, and the edges of that branch.

    Single source of truth (M7) shared by :func:`_link_sources` (which
    COMPILES the branch) and :func:`_effective_gate_edges_for_source` (which
    the chunk-12 fail-closed human-mode validation reads) — the validator
    previously re-stated the dispatch precedence, so a change to
    ``_link_sources`` would silently desync it and reopen the silent
    no-pause hole §3.3 exists to close.

    ``gate_edges`` are the forwarding edges of the selected branch that
    actually compile an HITL review gate node:

    * ``router`` / ``loop`` / ``llm`` / ``conditional`` — none (those
      branches never reach :func:`_add_normal_edges` →
      :func:`_add_hitl_review_edge`).
    * ``hitl`` — every normal edge: :func:`_inject_node_hitl_configs`
      stamps the node-level ``hitl_config`` onto each one, so each compiles
      a gate (an absent/empty node-level config still stamps
      ``{"review_id": ...}``).
    * ``normal`` — the normal edges carrying an edge-level
      ``hitl_review_config``.
    """

    branch: str  # "router" | "hitl" | "loop" | "llm" | "conditional" | "normal"
    conditional: list[dict[str, Any]]
    loop_edges: list[dict[str, Any]]
    normal: list[dict[str, Any]]
    gate_edges: list[dict[str, Any]]


def classify_source_dispatch(
    src_edges: list[dict[str, Any]],
    source_node_def: dict[str, Any],
) -> SourceDispatch:
    """Classify *source*'s outgoing edges under the dispatch precedence.

    Precedence (unchanged from the original builder): Router node config >
    HITL node config > loop edges > LLM routing mode > conditional edges >
    normal edges. This is THE precedence — ``_link_sources`` dispatches on
    ``.branch`` and the chunk-12 validation reads ``.gate_edges``.
    """
    conditional, loop_edges, normal = _classify_outgoing_edges(src_edges)
    node_type = source_node_def.get("node_type", "agent")
    if node_type == "router":
        branch = "router"
    elif node_type == "hitl":
        branch = "hitl"
    elif loop_edges:
        branch = "loop"
    elif source_node_def.get("routing_mode") == "llm":
        branch = "llm"
    elif conditional:
        branch = "conditional"
    else:
        branch = "normal"

    if branch == "hitl":
        gate_edges = list(normal)
    elif branch == "normal":
        gate_edges = [e for e in normal if e.get("hitl_review_config")]
    else:
        gate_edges = []
    return SourceDispatch(
        branch=branch,
        conditional=conditional,
        loop_edges=loop_edges,
        normal=normal,
        gate_edges=gate_edges,
    )


def _link_sources(
    graph: StateGraph[Any],
    source: str,
    src_edges: list[dict[str, Any]],
    *,
    nodes_by_id: dict[str, dict[str, Any]],
    target_ids: set[str],
    gate_node_ids: set[str],
    reject_targets_by_source: dict[str, str],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    node_type_map: dict[str, str],
    barrier_id: str | None = None,
    trace: _CompileTrace | None = None,
) -> None:
    """Compile one source node's outgoing edges onto *graph*.

    Dispatch precedence comes from :func:`classify_source_dispatch` — the
    SAME classifier the chunk-12 human-mode validation reads (M7), so the
    compiled branch and the validated branch can never desync:
    Router node config > HITL node config > loop edges > LLM routing mode >
    conditional edges > normal edges.

    ``barrier_id`` is the automated check barrier compiled for this source
    (ADR 078) whenever it carries an automatic blocking check: *source* feeds
    the barrier and every forwarding route (direct edges, HITL gates, router,
    loop counter, conditional/LLM router) is attached to the barrier instead of
    *source*, so no successor, gate condition or routing decision can bypass it.
    """

    source_node_def = nodes_by_id.get(source, {})
    dispatch = classify_source_dispatch(src_edges, source_node_def)
    conditional, loop_edges, normal = dispatch.conditional, dispatch.loop_edges, dispatch.normal
    entry_node = barrier_id or source
    if barrier_id is not None:
        graph.add_edge(source, barrier_id)

    if dispatch.branch == "router":
        # Router node: lowers to the existing
        # conditional-edge compile path via the shared JMESPath evaluator.
        # Compile-time default-rule enforcement guards mis-configured graphs.
        router_config = dict(source_node_def.get("router_config") or {})
        _validate_router_config(router_config, source)
        router = make_router_node_fn(router_config, node_id=source)
        _install_router(graph, entry_node, router, _router_config_targets(router_config), target_ids, trace)
    elif dispatch.branch == "hitl":
        # HITL node: stamp the node-level hitl_config onto
        # every outgoing normal edge, then compile them via the legacy
        # synthetic-gate path unchanged.
        _inject_node_hitl_configs(source, normal, source_node_def)
        _add_normal_edges(
            graph,
            source,
            normal,
            target_ids=target_ids,
            gate_node_ids=gate_node_ids,
            reject_targets_by_source=reject_targets_by_source,
            check_definitions_by_node=check_definitions_by_node,
            session_factory=session_factory,
            org_id=org_id,
            node_type_map=node_type_map,
            edge_source=entry_node,
            trace=trace,
        )
    elif dispatch.branch == "loop":
        _add_loop_edges(graph, source, loop_edges, normal, target_ids, entry_node=entry_node, trace=trace)
    elif dispatch.branch == "llm":
        _add_llm_routing(graph, source, source_node_def, conditional, normal, target_ids, entry_node=entry_node, trace=trace)
    elif dispatch.branch == "conditional":
        _add_conditional_routing(graph, source, conditional, normal, target_ids, entry_node=entry_node, trace=trace)
    else:
        _add_normal_edges(
            graph,
            source,
            normal,
            target_ids=target_ids,
            gate_node_ids=gate_node_ids,
            reject_targets_by_source=reject_targets_by_source,
            check_definitions_by_node=check_definitions_by_node,
            session_factory=session_factory,
            org_id=org_id,
            node_type_map=node_type_map,
            edge_source=entry_node,
            trace=trace,
        )


def _assemble_edges(
    graph: StateGraph[Any],
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    *,
    node_type_map: dict[str, str],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    barriers: dict[str, str] | None = None,
) -> set[str]:
    """Compile every edge of the graph (HITL gates, loop counters, routers).

    Returns ``target_ids`` — every node id reachable as an edge, gate, router
    or synthetic relay/wait target — which the caller uses for entry-point
    selection.
    """
    # Build reject-edge lookup for kick-back routing.
    reject_targets_by_source = _build_reject_targets(edges)
    # Group forwarding edges by source (skip reject).
    source_edges = _group_forwarding_edges(edges)

    target_ids: set[str] = set()
    gate_node_ids: set[str] = set()

    # Build a node-id-to-def lookup for quick access.
    nodes_by_id: dict[str, dict[str, Any]] = {str(n["id"]): n for n in nodes}

    _register_router_rule_targets(nodes, target_ids)

    planned_barriers = dict(barriers) if barriers is not None else plan_check_barriers(nodes, edges, check_definitions_by_node)
    definitions_by_node = check_definitions_by_node or {}
    trace = _CompileTrace() if planned_barriers else None
    for source_id, barrier_id in planned_barriers.items():
        node_checks = definitions_by_node.get(source_id)
        _add_node_with_trace(
            graph,
            barrier_id,
            make_check_barrier_fn(
                source_id,
                check_definitions=node_checks,
                session_factory=session_factory,
                org_id=org_id,
                node_type_map=node_type_map,
                barrier_id=barrier_id,
            ),
            trace,
        )
        target_ids.add(barrier_id)
        gate_node_ids.add(barrier_id)

    # Gates share the node's check list minus the automatic block checks the
    # barrier evaluates once; warn/observation checks and human-governed defs
    # stay on the gate unchanged.
    gate_defs_by_node = {node_id: [dto for dto in defs if not is_blocking_check_dto(dto)] for node_id, defs in definitions_by_node.items()}

    for source, src_edges in source_edges.items():
        _link_sources(
            graph,
            source,
            src_edges,
            nodes_by_id=nodes_by_id,
            target_ids=target_ids,
            gate_node_ids=gate_node_ids,
            reject_targets_by_source=reject_targets_by_source,
            check_definitions_by_node=gate_defs_by_node,
            session_factory=session_factory,
            org_id=org_id,
            node_type_map=node_type_map,
            barrier_id=planned_barriers.get(source),
            trace=trace,
        )
    # A checked node with no compiled forwarding edges still gets its barrier
    # as its terminal successor so the block check remains enforced.
    for source_id, barrier_id in planned_barriers.items():
        if source_id not in source_edges:
            graph.add_edge(source_id, barrier_id)
    _install_join_waiters(graph, set(planned_barriers.values()), trace, target_ids)
    return target_ids


def _effective_gate_edges_for_source(
    src_edges: list[dict[str, Any]],
    source_node_def: dict[str, Any],
) -> list[dict[str, Any]]:
    """The forwarding edges of a source node that will actually compile an HITL gate.

    M7: this no longer re-states :func:`_link_sources`' dispatch precedence —
    it delegates to the SHARED :func:`classify_source_dispatch`, the same
    classifier ``_link_sources`` dispatches on, so the two can never desync
    (a desync would silently reopen the no-pause hole §3.3 exists to close).
    Only the paths that reach :func:`_add_normal_edges` →
    :func:`_add_hitl_review_edge` insert a gate node, and an HITL-typed node
    stamps its own ``hitl_config`` onto EVERY normal edge so each one
    compiles a gate. Used by the chunk-12 fail-closed human-mode validation.
    """
    return list(classify_source_dispatch(src_edges, source_node_def).gate_edges)


def _validate_human_mode_pause_edges(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None,
) -> None:
    """Fail-closed graph-build validation.

    A node whose check list contains a HUMAN-mode-governed DTO must be the
    source of EXACTLY ONE edge that compiles an HITL review gate, and that
    gate's config must not carry a FALSY ``human_only`` (``false``, ``0``,
    ``""`` — any value the runtime's ``human_only_effective`` resolves to
    False; a node-level ``hitl_config`` bypasses the Pydantic model, so
    the identity check against ``False`` alone was bypassable). Without
    a pause edge the human-governed check would be skipped with nothing to
    decide it (a silent no-decision hole); with two, one gate would raise
    two interrupts for a single evaluation; and a human-decided gate is
    definitionally human-only, so an explicit opt-out is
    rejected. Violations raise ``ValueError`` — run start fails loudly, the
    run never begins.
    """
    if not check_definitions_by_node:
        return
    human_nodes = {str(node_id) for node_id, dtos in check_definitions_by_node.items() if any(getattr(dto, "policy_gate_evaluation_mode", None) == "human" for dto in dtos)}
    if not human_nodes:
        return

    nodes_by_id: dict[str, dict[str, Any]] = {str(n["id"]): n for n in nodes if n.get("id")}
    source_edges = _group_forwarding_edges(edges)

    for node_id in sorted(human_nodes):
        source_node_def = nodes_by_id.get(node_id, {})
        gate_edges = _effective_gate_edges_for_source(source_edges.get(node_id, []), source_node_def)
        if len(gate_edges) != 1:
            raise ValueError(f"human-mode policy-gate check on node {node_id} requires EXACTLY ONE outgoing edge that compiles an HITL review gate; found {len(gate_edges)}. A human-governed check with no pause edge would never be decided (chunk 12 §3.3).")
        hitl_config = gate_edges[0].get("hitl_review_config")
        if hitl_config is None and source_node_def.get("node_type") == "hitl":
            # The edge-level config is stamped at compile time from the
            # node-level hitl_config; validate the source of the stamp.
            hitl_config = source_node_def.get("hitl_config")
        # M5: the SAME semantics the runtime enforces — a falsy opt-out
        # (``false``, ``0``, ``""`` — a node-level hitl_config bypasses the
        # Pydantic model, so any of these can persist) is rejected, not just
        # the literal ``False``. ``human_only_effective`` is the
        # single source the runtime resolution reads through.
        if isinstance(hitl_config, dict) and human_only_effective(hitl_config) is False:
            raise ValueError(f"human-mode policy-gate check on node {node_id}: the HITL review config sets human_only={hitl_config.get('human_only')!r} (falsy) — a human-decided gate is definitionally human-only (chunk 12 §3.3).")


def build_graph_from_json(
    graph_json: dict[str, Any],
    *,
    check_definitions_by_node: dict[str, list[CheckDefDTO]] | None = None,
    session_factory: Callable[..., Any] | None = None,
    org_id: uuid.UUID | None = None,
    pipeline_node_timeout_seconds: int = 300,
    pipeline_retry_policy: dict[str, Any] | None = None,
    node_idempotency_key: Callable[[str, dict[str, Any]], str | None] | None = None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
) -> Any:
    """Compile a StateGraph from the serialised graph_json stored in a snapshot.

    graph_json schema:
        {
          "nodes": [{"id": "<uuid>", "agent_id": "<uuid>", "role": "..."}],
          "edges": [{"source": "<uuid>", "target": "<uuid>",
                      "type": "normal", "hitl_review_config": {...}}]
        }

    For edges that carry a ``hitl_review_config``, an intermediate gate node is
    inserted between the source and target.  At runtime the gate node checks
    the effective autonomy level (from pipeline default or run_context) and
    either interrupts for human review or auto-approves.  The gate node also
    supports:
      - Conditional gating via ``condition`` JMESPath expression on the gate
        config (evaluated against state before autonomy checks).
      - Check-before-interrupt via ``check_definitions_by_node`` keyed by the
        source node id.

    Conditional edges (``type: "conditional"``) are compiled via
    ``add_conditional_edges`` with a JMESPath-based router.  If a source has
    any conditional edges, *all* of its outgoing edges are handled by the
    router — normal edges from that source serve as fallback targets (the
    router picks ONE target; this is NOT a fan-out).

    Parallel fan-out: when a source has
    MULTIPLE normal (non-conditional, non-loop) outgoing edges and no
    conditional/llm-routing/loop edges, each edge is added directly via
    ``graph.add_edge(source, target)`` — LangGraph's native parallel fan-out.
    All downstream branches run in the same superstep (wall-clock ≈ max, not
    sum) and their state updates are merged by ``_pipeline_state_reducer``
    (list keys concatenate in completion order; ``run_context`` merges
    per-key last-write-wins). Single-outgoing-edge sources compile identically
    to before, so the semantics for graphs without fan-out are unchanged.

    Returns a compiled LangGraph that accepts dict[str, Any] state.
    """
    _reject_unknown_graph_fields(graph_json)
    state_schema = cast("type[Any]", Annotated[dict[str, Any], _pipeline_state_reducer])
    graph: StateGraph[Any] = StateGraph(state_schema)

    # Lazy backfill. Synthesize default out/in ports for
    # legacy (port-less) nodes at load/first-compile. Ports are ADDITIVE metadata
    # over the flat run_context/artifact dict — the runtime still reads/writes
    # the flat dict unchanged; this only ensures every node has a port model.
    nodes: list[dict[str, Any]] = [synthesize_node_ports(n) for n in graph_json.get("nodes", [])]
    edges: list[dict[str, Any]] = graph_json.get("edges", [])

    if not nodes:
        raise ValueError("graph_json has no nodes")

    # Node type map for the HITL gate check path — the gate validates
    # the source node's CONTRACT output (not the merged state), so it needs the
    # source node's type to split the envelope. Derived from the immutable
    # graph_json, so it is identical for every compiled snapshot.
    node_type_map = {str(n["id"]): (n.get("node_type") or DEFAULT_NODE_TYPE) for n in nodes if n.get("id")}

    # Fail closed BEFORE compiling: a human-mode
    # governed check without exactly one HITL pause edge (or with an explicit
    # human_only=false opt-out) must refuse to start rather than silently
    # decide nothing at runtime.
    _validate_human_mode_pause_edges(nodes, edges, check_definitions_by_node)

    barriers = plan_check_barriers(nodes, edges, check_definitions_by_node)
    trace = _CompileTrace() if barriers else None

    _assemble_nodes(
        graph,
        nodes,
        edges,
        pipeline_node_timeout_seconds=pipeline_node_timeout_seconds,
        session_factory=session_factory,
        pipeline_retry_policy=pipeline_retry_policy,
        node_idempotency_key=node_idempotency_key,
        pipeline_stdout_retention_config=pipeline_stdout_retention_config,
        trace=trace,
    )

    target_ids = _assemble_edges(
        graph,
        nodes,
        edges,
        node_type_map=node_type_map,
        check_definitions_by_node=check_definitions_by_node,
        session_factory=session_factory,
        org_id=org_id,
        barriers=barriers,
    )

    entry_candidates = [str(n["id"]) for n in nodes if str(n["id"]) not in target_ids]
    if not entry_candidates:
        raise ValueError("graph_json has a cycle or no entry node")
    graph.set_entry_point(entry_candidates[0])

    return graph.compile()


def evict(pipeline_id: uuid.UUID, snapshot_id: uuid.UUID) -> None:
    """Remove every cached entry for a (pipeline_id, snapshot_id) pair.

    A snapshot can hold multiple compiled graphs — one per
    pipeline_node_timeout_seconds — so all variants are removed. An in-flight
    compilation is serialized with invalidation: its result is discarded, and
    it cannot repopulate the cache after this function returns.
    """
    scope = (pipeline_id, snapshot_id)
    with _CACHE_LOCK:
        _advance_invalidation_generation(scope)
        keys = {
            *[k for k in _CACHE if k[0] == pipeline_id and k[1] == snapshot_id],
            *[k for k in _compile_locks if k[0] == pipeline_id and k[1] == snapshot_id],
        }
        if not keys:
            _discard_invalidation_generation_if_idle(scope)
    for key in keys:
        with _CACHE_LOCK:
            entry = _compile_locks.get(key)
        if entry is None:
            with _CACHE_LOCK:
                _CACHE.pop(key, None)
            continue
        with entry.lock, _CACHE_LOCK:
            _CACHE.pop(key, None)
            _discard_invalidation_generation_if_idle(scope)
