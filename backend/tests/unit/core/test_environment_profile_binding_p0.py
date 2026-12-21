"""Per-node EnvironmentProfile binding, composite scope and pin contracts (FAR-3512)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from farna.api.routes.composite_templates import _validate_sub_graph_environment_profiles
from farna.api.routes.pipelines import _validate_node_environment_profile_bindings
from farna.cli.apply.models import ApplyGraphNode, PipelineEntity
from farna.cli.apply.pipeline_apply import resolve_node_environment_profiles
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import (
    EnvironmentProfilePinMismatchError,
    SandboxDispatchUnboundError,
    resolve_sandbox_dispatch_route,
)
from farna.core.composite_engine.expander import expand_composites_in_graph
from farna.core.environment_profile_pinning import (
    ENVIRONMENT_PROFILE_PIN_MISMATCH,
    NODE_ENV_PROFILE_INVALID,
    PIPELINE_ENV_PROFILE_INVALID,
    RESOLVED_ENVIRONMENT_PROFILE_FIELD,
    NodeProfileBindingContext,
    build_pin_entry,
    canonical_profile_runtime_digest,
    get_node_profile_binding_context,
    leaf_pin_for_node,
    parse_environment_profile_pins,
    reset_node_profile_binding_context,
    resolve_effective_profile_scope,
    set_node_profile_binding_context,
    set_run_environment_profile_pins,
)
from farna.core.feature_flags import NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, get_registry
from farna.core.graph_validator import GraphValidator
from farna.core.pipeline_engine.graph_cache import _wrap_environment_profile_context
from farna.db.crud.pipeline_snapshot import _build_environment_profile_pins

ORG = uuid.uuid4()
PROFILE_A = uuid.uuid4()
PROFILE_B = uuid.uuid4()


def _profile(profile_id: uuid.UUID, **overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": profile_id,
        "organisation_id": ORG,
        "name": f"profile-{profile_id}",
        "provider_type": "e2b",
        "image_ref": "python:3.12-slim",
        "capabilities_json": ["docker"],
        "config_json": {"timeout_seconds": 300},
        "network_policy": "outbound",
        "max_node_seconds": 3300,
        "secret_refs_json": ["vault-ref"],
        "persistence_policy": "ephemeral",
        "initialisation_strategy": "git_clone",
        "visibility": "org",
        "owner_team_id": None,
        "status": "active",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, *, settings_json: Any = None, profiles: list[Any] | None = None, rows: list[Any] | None = None) -> None:
        self.settings_json = settings_json
        self.profiles = list(profiles or [])
        self.rows = list(rows or [])
        self.statements: list[str] = []

    async def execute(self, statement: Any) -> Any:
        sql = str(statement)
        self.statements.append(sql)
        if "FROM organisations" in sql:
            result = _Rows([])
            result.scalar_one_or_none = lambda: self.settings_json  # type: ignore[method-assign]
            return result
        if "FROM environment_profiles" in sql:
            return _Rows(self.profiles)
        return _Rows(self.rows)

    async def get(self, model: Any, ident: Any) -> Any:
        for row in self.profiles:
            if getattr(row, "id", None) == ident:
                return row
        return None


def _flag_on() -> None:
    get_registry().set_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, True)


def _flag_off() -> None:
    get_registry().set_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, False)


@pytest.fixture(autouse=True)
def _reset_flag() -> Any:
    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)
    set_run_environment_profile_pins(None)
    token = set_node_profile_binding_context(None)
    yield
    reset_node_profile_binding_context(token)
    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)


def test_canonical_runtime_digest_is_stable_sorted_and_excludes_visibility() -> None:
    profile = _profile(PROFILE_A)
    digest = canonical_profile_runtime_digest(profile)
    assert len(digest) == 64
    assert digest == canonical_profile_runtime_digest(_profile(PROFILE_A))
    changed_visibility = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())
    assert canonical_profile_runtime_digest(changed_visibility) == digest
    changed_runtime = _profile(PROFILE_A, network_policy="none")
    assert canonical_profile_runtime_digest(changed_runtime) != digest
    nested = _profile(PROFILE_A, config_json={"id": uuid.UUID(int=1), "items": [uuid.UUID(int=2)], "obj": SimpleNamespace(value=1)})
    assert len(canonical_profile_runtime_digest(nested)) == 64


def test_resolve_effective_profile_scope_precedence_and_pin_helpers() -> None:
    assert resolve_effective_profile_scope(node_profile_id=PROFILE_A, enclosing_scope=("outer", "composite:outer"), pipeline_default_profile_id=PROFILE_B) == (str(PROFILE_A), "node")
    assert resolve_effective_profile_scope(node_profile_id=None, enclosing_scope=("outer", "composite:outer"), pipeline_default_profile_id=PROFILE_B) == ("outer", "composite:outer")
    assert resolve_effective_profile_scope(node_profile_id=None, enclosing_scope=None, pipeline_default_profile_id=PROFILE_B) == (str(PROFILE_B), "pipeline_default")
    assert resolve_effective_profile_scope(node_profile_id="", enclosing_scope=None, pipeline_default_profile_id=None) == (None, None)
    pins = {"schemaVersion": 1, "leaves": {"n1": build_pin_entry(effective_profile_id=None, scope_source=None, profile_runtime_digest=None)}}
    assert parse_environment_profile_pins(pins) == pins
    assert parse_environment_profile_pins({"leaves": "bad"}) is None
    assert leaf_pin_for_node(pins, "n1") == {"effective_profile_id": None, "scope_source": None, "profile_runtime_digest": None}
    assert leaf_pin_for_node(pins, "missing") is None
    assert leaf_pin_for_node(None, "n1") is None


class _TemplateResult:
    def __init__(self, template: Any) -> None:
        self._template = template

    def scalar_one_or_none(self) -> Any:
        return self._template


class _ExpanderSession:
    def __init__(self, templates: dict[uuid.UUID, Any]) -> None:
        self._templates = templates

    async def execute(self, statement: Any) -> _TemplateResult:
        params = {str(value) for value in statement.compile().params.values()}
        for template_id, template in self._templates.items():
            if str(template_id) in params:
                return _TemplateResult(template)
        return _TemplateResult(None)


def _template(template_id: uuid.UUID, nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=template_id, version="1.0.0", sub_pipeline_graph_json={"nodes": nodes, "edges": edges or []})


async def test_nested_composite_scope_precedence_propagates_to_expanded_leaves() -> None:
    inner_id = uuid.uuid4()
    outer_id = uuid.uuid4()
    inner = _template(
        inner_id,
        [
            {"id": "inner-leaf-own", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_B)},
            {"id": "inner-leaf-inherit", "node_type": "sandbox_agent"},
        ],
    )
    outer = _template(
        outer_id,
        [
            {"id": "outer-leaf", "node_type": "sandbox_agent"},
            {"id": "nested-inner", "node_type": "composite", "composite_ref": str(inner_id), "environment_profile_id": str(PROFILE_A)},
        ],
    )
    nested_without_own_outer = uuid.uuid4()
    session = _ExpanderSession({outer_id: outer, inner_id: inner})
    nodes = [
        {"id": "top-composite", "node_type": "composite", "composite_ref": str(outer_id), "environment_profile_id": str(PROFILE_A)},
        {"id": "top-leaf", "node_type": "sandbox_agent"},
        {"id": "top-leaf-own", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_B)},
    ]
    expanded, _edges, _bindings = await expand_composites_in_graph(
        session,
        ORG,
        nodes,
        [],
        pipeline_default_profile_id=PROFILE_B,
    )
    by_parent = {n.get("_composite_parent_id"): n for n in expanded if n.get("_composite_parent_id") == "top-composite"}
    assert by_parent["top-composite"]["_resolved_environment_profile_id"] == str(PROFILE_A)
    inner_leaf_own = next(n for n in expanded if n.get("node_type") == "sandbox_agent" and n.get("environment_profile_id") == str(PROFILE_B) and n.get("_composite_index") == 0)
    assert inner_leaf_own[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_B)
    inherit_leaf = next(n for n in expanded if n.get("node_type") == "sandbox_agent" and n.get("_composite_index") == 1 and n.get("_composite_parent_id") == "nested-inner")
    assert inherit_leaf[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_A)
    assert inherit_leaf["_environment_profile_scope_source"] == "composite:nested-inner"
    top_leaf = next(n for n in expanded if n.get("id") == "top-leaf")
    assert top_leaf[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_B)
    assert top_leaf["_environment_profile_scope_source"] == "pipeline_default"
    top_leaf_own = next(n for n in expanded if n.get("id") == "top-leaf-own")
    assert top_leaf_own[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_B)
    assert nested_without_own_outer != outer_id


async def test_unbound_sandbox_leaf_stamps_null_resolved_profile() -> None:
    session = _ExpanderSession({})
    nodes = [{"id": "leaf", "node_type": "sandbox_agent"}]
    expanded, _, _ = await expand_composites_in_graph(session, ORG, nodes, [])
    assert expanded[0][RESOLVED_ENVIRONMENT_PROFILE_FIELD] is None
    assert expanded[0]["_environment_profile_scope_source"] is None


async def test_snapshot_pin_builder_writes_explicit_null_and_digest_entries() -> None:
    _flag_on()
    profile = _profile(PROFILE_A)
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=PROFILE_A, owner_team_id=None)
    nodes = [
        {
            "id": "leaf-a",
            "node_type": "sandbox_agent",
            "environment_profile_id": str(PROFILE_A),
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
            "_environment_profile_scope_source": "node",
        },
        {
            "id": "leaf-null",
            "node_type": "sandbox_agent",
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: None,
            "_environment_profile_scope_source": None,
        },
    ]
    pins = await _build_environment_profile_pins(_FakeSession(profiles=[profile]), pipeline, nodes)
    assert pins is not None
    assert pins["schemaVersion"] == 1
    assert pins["leaves"]["leaf-a"]["effective_profile_id"] == str(PROFILE_A)
    assert pins["leaves"]["leaf-a"]["scope_source"] == "node"
    assert pins["leaves"]["leaf-a"]["profile_runtime_digest"] == canonical_profile_runtime_digest(profile)
    assert pins["leaves"]["leaf-null"] == {"effective_profile_id": None, "scope_source": None, "profile_runtime_digest": None}
    assert "_environment_profile_scope_source" not in nodes[0]
    assert nodes[0][RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_A)


async def test_snapshot_pin_builder_fails_closed_for_missing_team_and_flag_off() -> None:
    _flag_on()
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None)
    nodes = [{"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A), RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A), "_environment_profile_scope_source": "node"}]
    with pytest.raises(ValueError, match=NODE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[]), pipeline, nodes)

    team_profile = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())
    with pytest.raises(ValueError, match=NODE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[team_profile]), pipeline, nodes)

    _flag_off()
    with pytest.raises(ValueError, match=NODE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[_profile(PROFILE_A)]), pipeline, nodes)
    assert await _build_environment_profile_pins(_FakeSession(profiles=[]), SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None), []) is None

    _flag_on()
    composite_nodes = [{"id": "leaf", "node_type": "sandbox_agent", RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A), "_environment_profile_scope_source": "composite:scope-node"}]
    with pytest.raises(ValueError, match="composite node 'scope-node'"):
        await _build_environment_profile_pins(_FakeSession(profiles=[]), SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None), composite_nodes)
    invalid_id_nodes = [{"id": "leaf", "node_type": "sandbox_agent", RESOLVED_ENVIRONMENT_PROFILE_FIELD: "not-a-uuid", "_environment_profile_scope_source": "node"}]
    with pytest.raises(ValueError, match=NODE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[]), SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None), invalid_id_nodes)


async def test_snapshot_pin_builder_pipeline_default_fails_closed_and_flag_off_leaves_legacy() -> None:
    _flag_off()
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=PROFILE_A, owner_team_id=None)
    with pytest.raises(ValueError, match=PIPELINE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[]), pipeline, [])
    result = await _build_environment_profile_pins(_FakeSession(profiles=[_profile(PROFILE_A)]), pipeline, [])
    assert result is None
    with pytest.raises(ValueError, match=PIPELINE_ENV_PROFILE_INVALID):
        await _build_environment_profile_pins(_FakeSession(profiles=[_profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())]), pipeline, [])
    invalid_default = SimpleNamespace(organisation_id=ORG, environment_profile_id="not-a-uuid", owner_team_id=None)
    assert await _build_environment_profile_pins(_FakeSession(profiles=[]), invalid_default, []) is None


async def test_snapshot_pin_builder_reads_org_flag_override_from_session() -> None:
    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)
    session = _FakeSession(settings_json={"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: True}}, profiles=[_profile(PROFILE_A)])
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None)
    nodes = [{"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A), RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A), "_environment_profile_scope_source": "node"}]
    pins = await _build_environment_profile_pins(session, pipeline, nodes)
    assert pins is not None
    assert pins["leaves"]["leaf"]["effective_profile_id"] == str(PROFILE_A)
    assert any("FROM organisations" in sql for sql in session.statements)


async def test_graph_validator_flags_node_profile_errors_and_pins() -> None:
    validator = GraphValidator()
    session = _FakeSession(profiles=[_profile(PROFILE_A, capabilities_json=[]), _profile(PROFILE_B, max_node_seconds=100)])
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-a", required_environment_capabilities=["gpu"])
    session.rows = [agent]
    result = validator._new_result() if hasattr(validator, "_new_result") else None
    from farna.core.graph_validator import ValidationResult

    result = ValidationResult()
    graph = {
        "nodes": [
            {"id": "wrong-type", "node_type": "agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "leaf", "node_type": "sandbox_agent", "agent_id": str(agent_id), "environment_profile_id": str(PROFILE_A)},
        ]
    }
    await validator._check_environment_capabilities(None, graph, session, result)
    assert any(issue.code == "ENV_MISSING_CAPABILITIES" and issue.node_id == "leaf" for issue in result.issues)
    wrong = [issue for issue in result.issues if issue.code == "NODE_ENV_PROFILE_INVALID"]
    assert wrong
    assert wrong[0].node_id == "wrong-type"

    pinned = {"schemaVersion": 1, "leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d")}}
    result2 = ValidationResult()
    pinned_graph = {"nodes": [{"id": "leaf", "node_type": "sandbox_agent", "timeout_seconds": 200, "agent_id": str(agent_id), "_resolved_environment_profile_id": str(PROFILE_B)}]}
    await validator._check_environment_capabilities(None, pinned_graph, session, result2, environment_profile_pins_json=pinned)
    assert any(issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP" and issue.node_id == "leaf" for issue in result2.issues)

    missing_pins = {"schemaVersion": 1, "leaves": {"leaf": build_pin_entry(effective_profile_id=str(uuid.uuid4()), scope_source="composite:outer", profile_runtime_digest="d")}}
    result3 = ValidationResult()
    await validator._check_environment_capabilities(None, pinned_graph, session, result3, environment_profile_pins_json=missing_pins)
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "leaf" for issue in result3.issues)


async def test_graph_validator_team_mismatch_names_node_and_pipeline() -> None:
    from farna.core.graph_validator import ValidationResult

    team_profile = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())
    session = _FakeSession(profiles=[team_profile])
    result = ValidationResult()
    graph = {"nodes": [{"id": "c", "node_type": "composite", "environment_profile_id": str(PROFILE_A)}]}
    await GraphValidator()._check_environment_capabilities(None, graph, session, result, pipeline_owner_team_id=uuid.uuid4())
    assert any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" and issue.node_id == "c" for issue in result.issues)


async def test_dispatch_node_context_unbound_missing_pin_and_team_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def _loader(_factory: Any, _org: Any, profile_id: Any) -> Any:
        calls.append(profile_id)
        return None

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _loader)
    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=None, scope_source=None, pinned_digest=None, has_pin=True))
    try:
        route = await resolve_sandbox_dispatch_route(None, ORG, str(PROFILE_A))
        assert route.provider_type == "none"
        assert not calls
    finally:
        reset_node_profile_binding_context(token)

    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id="not-a-uuid", scope_source="node", pinned_digest=None, has_pin=True))
    try:
        with pytest.raises(SandboxDispatchUnboundError, match=NODE_ENV_PROFILE_INVALID):
            await resolve_sandbox_dispatch_route(None, ORG, None)
    finally:
        reset_node_profile_binding_context(token)

    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="node", pinned_digest=None, has_pin=True))
    try:
        with pytest.raises(SandboxDispatchUnboundError, match=NODE_ENV_PROFILE_INVALID):
            await resolve_sandbox_dispatch_route(None, ORG, None)
    finally:
        reset_node_profile_binding_context(token)

    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="pipeline_default", pinned_digest=None, has_pin=True))
    try:
        with pytest.raises(SandboxDispatchUnboundError, match=PIPELINE_ENV_PROFILE_INVALID):
            await resolve_sandbox_dispatch_route(None, ORG, None)
    finally:
        reset_node_profile_binding_context(token)


async def test_dispatch_node_context_pin_match_and_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(PROFILE_A)
    digest = canonical_profile_runtime_digest(profile)

    async def _loader(_factory: Any, _org: Any, profile_id: Any) -> Any:
        return profile

    async def _team(_factory: Any, _org: Any, _pipeline_id: Any) -> Any:
        return None

    async def _route(profile_arg: Any) -> Any:
        return SimpleNamespace(provider_type="e2b", profile=profile_arg)

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _loader)
    monkeypatch.setattr(runner_dispatch, "_pipeline_owner_team_for_dispatch", _team)
    monkeypatch.setattr(runner_dispatch, "_resolve_route_for_profile", _route)
    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="node", pinned_digest=digest, has_pin=True))
    try:
        route = await resolve_sandbox_dispatch_route(None, ORG, None)
        assert route.provider_type == "e2b"
    finally:
        reset_node_profile_binding_context(token)

    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="node", pinned_digest="stale", has_pin=True))
    try:
        with pytest.raises(EnvironmentProfilePinMismatchError, match=ENVIRONMENT_PROFILE_PIN_MISMATCH):
            await resolve_sandbox_dispatch_route(None, ORG, None)
    finally:
        reset_node_profile_binding_context(token)

    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="node", pinned_digest=None, has_pin=True))
    try:
        with pytest.raises(EnvironmentProfilePinMismatchError, match=ENVIRONMENT_PROFILE_PIN_MISMATCH):
            await resolve_sandbox_dispatch_route(None, ORG, None)
    finally:
        reset_node_profile_binding_context(token)


async def test_dispatch_legacy_declared_invalid_and_org_visible_team_path(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _loader(_factory: Any, _org: Any, profile_id: Any) -> Any:
        return None

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _loader)
    with pytest.raises(SandboxDispatchUnboundError, match=PIPELINE_ENV_PROFILE_INVALID):
        await resolve_sandbox_dispatch_route(None, ORG, "not-a-uuid")
    team_profile = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())

    async def _team(_factory: Any, _org: Any, _pipeline_id: Any) -> Any:
        return uuid.uuid4()

    async def _route(profile_arg: Any) -> Any:
        return SimpleNamespace(provider_type="e2b", profile=profile_arg)

    monkeypatch.setattr(runner_dispatch, "_pipeline_owner_team_for_dispatch", _team)
    monkeypatch.setattr(runner_dispatch, "_resolve_route_for_profile", _route)
    with pytest.raises(SandboxDispatchUnboundError, match="environment_profile_team_mismatch"):
        await resolve_sandbox_dispatch_route(None, ORG, PROFILE_A, frozen_profile=team_profile)


async def test_graph_cache_wrapper_sets_per_node_context_and_isolates_parallel_nodes() -> None:
    from farna.core.pipeline_engine import node_runner

    pins = {
        "schemaVersion": 1,
        "leaves": {
            "node-a": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="da"),
            "node-b": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="composite:outer", profile_runtime_digest="db"),
        },
    }
    set_run_environment_profile_pins(pins)
    node_runner.set_conformance_ctx(None, ORG, PROFILE_A, uuid.uuid4(), [], False, uuid.uuid4())
    seen: dict[str, tuple[Any, Any]] = {}
    ready_a = asyncio.Event()
    ready_b = asyncio.Event()

    async def _make(node_id: str, own: asyncio.Event, other: asyncio.Event) -> Any:
        async def _inner(_state: dict[str, Any]) -> dict[str, Any]:
            own.set()
            await other.wait()
            ctx = node_runner.get_conformance_ctx()
            seen[node_id] = (ctx[2] if ctx is not None else None, get_node_profile_binding_context())
            return {}

        return _wrap_environment_profile_context(
            {"id": node_id, "node_type": "sandbox_agent", RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A if node_id == "node-a" else PROFILE_B)},
            _inner,
        )

    fn_a = await _make("node-a", ready_a, ready_b)
    fn_b = await _make("node-b", ready_b, ready_a)
    try:
        await asyncio.gather(fn_a({}), fn_b({}))
        assert seen["node-a"][0] == PROFILE_A
        assert seen["node-a"][1].pinned_digest == "da"
        assert seen["node-b"][0] == PROFILE_B
        assert seen["node-b"][1].pinned_digest == "db"
        assert get_node_profile_binding_context() is None
        assert node_runner.get_conformance_ctx() is not None
    finally:
        node_runner._conformance_ctx_cv.set(None)


async def test_graph_cache_wrapper_without_pin_or_context_is_resilient() -> None:
    async def _inner(_state: dict[str, Any]) -> str:
        return "ok"

    original = _wrap_environment_profile_context({"id": "x", "node_type": "agent"}, _inner)
    assert original is _inner
    wrapped = _wrap_environment_profile_context({"id": "x", "node_type": "sandbox_agent", RESOLVED_ENVIRONMENT_PROFILE_FIELD: None}, _inner)
    assert await wrapped({}) == "ok"
    assert get_node_profile_binding_context() is None


async def test_route_node_binding_validation_rejects_and_accepts() -> None:
    _flag_on()
    node = SimpleNamespace(id=uuid.uuid4(), node_type="sandbox_agent", environment_profile_id=PROFILE_A)
    session = _FakeSession(profiles=[_profile(PROFILE_A)])
    await _validate_node_environment_profile_bindings(session, [node], ORG, None)
    assert any("FROM environment_profiles" in sql for sql in session.statements)

    await _validate_node_environment_profile_bindings(session, [{"id": "d", "node_type": "composite", "environment_profile_id": str(PROFILE_A)}], ORG, None)
    await _validate_node_environment_profile_bindings(session, [{"id": "plain", "node_type": "agent"}], ORG, None)

    bad_type = SimpleNamespace(id=uuid.uuid4(), node_type="agent", environment_profile_id=PROFILE_A)
    with pytest.raises(HTTPException) as exc:
        await _validate_node_environment_profile_bindings(session, [bad_type], ORG, None)
    assert exc.value.status_code == 422

    with pytest.raises(HTTPException) as exc:
        await _validate_node_environment_profile_bindings(_FakeSession(profiles=[]), [node], ORG, None)
    assert NODE_ENV_PROFILE_INVALID in exc.value.detail

    team = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        await _validate_node_environment_profile_bindings(_FakeSession(profiles=[team]), [node], ORG, uuid.uuid4())
    assert "environment_profile_team_mismatch" in exc.value.detail

    bad_uuid = SimpleNamespace(id=uuid.uuid4(), node_type="sandbox_agent", environment_profile_id="bad")
    with pytest.raises(HTTPException) as exc:
        await _validate_node_environment_profile_bindings(session, [bad_uuid], ORG, None)
    assert NODE_ENV_PROFILE_INVALID in exc.value.detail

    _flag_off()
    with pytest.raises(HTTPException) as exc:
        await _validate_node_environment_profile_bindings(session, [node], ORG, None)
    assert exc.value.status_code == 422


async def test_composite_template_binding_validation_paths() -> None:
    _flag_on()
    session = _FakeSession(profiles=[_profile(PROFILE_A)])
    valid_graph = {"nodes": [{"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]}
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph=valid_graph)
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph={"nodes": [{"id": "u", "node_type": "sandbox_agent", "environment_profile_id": PROFILE_A}]})
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph={"nodes": []})
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph={"nodes": ["not-a-dict"]})
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph={"nodes": "bad"})

    for node, match in (
        ({"id": "n1", "_resolved_environment_profile_id": str(PROFILE_A)}, "server-reserved"),
        ({"id": "n1", "node_type": "agent", "environment_profile_id": str(PROFILE_A)}, "only allowed"),
        ({"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": "bad"}, NODE_ENV_PROFILE_INVALID),
        ({"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_B)}, NODE_ENV_PROFILE_INVALID),
    ):
        with pytest.raises(HTTPException) as exc:
            await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph={"nodes": [node]})
        assert exc.value.status_code == 422
        assert match in exc.value.detail

    _flag_off()
    with pytest.raises(HTTPException) as exc:
        await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph=valid_graph)
    assert exc.value.status_code == 422


def test_cli_apply_node_environment_profile_preflight_and_validation() -> None:
    node_id = uuid.uuid4()
    node = ApplyGraphNode(
        id=node_id,
        node_type="sandbox_agent",
        position={"x": 0, "y": 0},
        environment_profile_id=PROFILE_A,
        template_id="opencode",
        agent_commands=["echo hi"],
    )
    assert node.api_node_payload()["environment_profile_id"] == str(PROFILE_A)
    entity = PipelineEntity(
        name="pipe",
        graph={"nodes": [node.model_dump(mode="json")], "edges": []},
    )
    assert resolve_node_environment_profiles(entity, {"environment_profiles": {str(PROFILE_A): {"id": str(PROFILE_A)}}}) is None
    missing = resolve_node_environment_profiles(entity, {"environment_profiles": {}})
    assert missing is not None
    assert "does not resolve" in missing
    assert resolve_node_environment_profiles(entity, {"environment_profiles_error": "boom"}) == "cannot resolve node environment_profile_id references: boom"
    with pytest.raises(ValueError, match="only allowed on sandbox_agent and composite nodes"):
        ApplyGraphNode(id=uuid.uuid4(), node_type="agent", position={"x": 0, "y": 0}, environment_profile_id=PROFILE_A)
    no_binding = PipelineEntity(name="plain", graph={"nodes": [], "edges": []})
    assert resolve_node_environment_profiles(no_binding, {}) is None


class _RefRows:
    def __init__(self, rows: list[Any], *, scalar: Any = None) -> None:
        self._rows = rows
        self._scalar = scalar

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _RefRows:
        return self

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class _RefSession:
    def __init__(
        self,
        *,
        pipelines: list[Any] | None = None,
        templates: list[Any] | None = None,
        snapshots: list[Any] | None = None,
        profile: Any = None,
        owner_rows: list[Any] | None = None,
        snapshot_owner_rows: list[Any] | None = None,
    ) -> None:
        self.pipelines = list(pipelines or [])
        self.templates = list(templates or [])
        self.snapshots = list(snapshots or [])
        self.profile = profile
        self.owner_rows = list(owner_rows or [])
        self.snapshot_owner_rows = list(snapshot_owner_rows or [])
        self.statements: list[str] = []

    async def execute(self, statement: Any) -> _RefRows:
        sql = str(statement)
        self.statements.append(sql)
        if "FROM composite_templates" in sql:
            return _RefRows(self.templates)
        if "FROM pipeline_snapshots" in sql:
            if "pipeline_snapshots.environment_profile_pins_json" in sql:
                return _RefRows(self.snapshots)
            return _RefRows(self.snapshot_owner_rows)
        if "FROM pipelines" in sql:
            if "pipelines.graph_nodes_json" in sql:
                return _RefRows(self.pipelines)
            if "pipelines.owner_team_id" in sql and "pipelines.environment_profile_id" not in sql:
                return _RefRows(self.owner_rows)
            return _RefRows([])
        if "FROM environment_profiles" in sql:
            return _RefRows([], scalar=self.profile)
        return _RefRows([])


async def test_collect_environment_profile_references_covers_all_surfaces() -> None:
    from farna.db.crud.environment_profile import collect_environment_profile_references, find_environment_profile_references

    pipeline_id = uuid.uuid4()
    template_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    pipeline_row = (
        pipeline_id,
        PROFILE_A,
        [
            {"id": "sandbox-leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "composite-scope", "node_type": "composite", "_resolved_environment_profile_id": str(PROFILE_A)},
            "not-a-dict",
        ],
    )
    template_row = (template_id, {"nodes": [{"id": "tpl-leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]})
    snapshot_row = (
        snapshot_id,
        PROFILE_A,
        {"leaves": {"leaf": {"effective_profile_id": str(PROFILE_A)}, "null-leaf": {"effective_profile_id": None}, "bad": "x"}},
        {"nodes": [{"id": "stamped", "_resolved_environment_profile_id": str(PROFILE_A)}, None]},
    )
    session = _RefSession(pipelines=[pipeline_row], templates=[template_row], snapshots=[snapshot_row])
    refs = await collect_environment_profile_references(session, ORG)  # type: ignore[arg-type]
    assert str(pipeline_id) in " ".join(refs[str(PROFILE_A)])
    labels = refs[str(PROFILE_A)]
    assert any(label.startswith(f"pipeline:{pipeline_id}") for label in labels)
    assert f"pipeline_node:{pipeline_id}:composite-scope" in labels
    assert f"composite_template:{template_id}:tpl-leaf" in labels
    assert f"snapshot:{snapshot_id}" in labels
    assert f"snapshot_pin:{snapshot_id}:leaf" in labels
    assert f"snapshot_node:{snapshot_id}:stamped" in labels
    found = await find_environment_profile_references(session, ORG, PROFILE_A)  # type: ignore[arg-type]
    assert found == labels
    missing = await find_environment_profile_references(session, ORG, PROFILE_B)  # type: ignore[arg-type]
    assert not missing


async def test_profile_crud_delete_refuses_referenced_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.db.crud.environment_profile import EnvironmentProfileInUseError, delete_environment_profile, soft_delete_environment_profile

    profile = _profile(PROFILE_A)

    class _DeleteSession(_RefSession):
        def __init__(self) -> None:
            super().__init__(profile=profile, pipelines=[(uuid.uuid4(), PROFILE_A, [])])

        async def flush(self) -> None:
            return None

        async def delete(self, _obj: Any) -> None:
            return None

    session = _DeleteSession()
    with pytest.raises(EnvironmentProfileInUseError) as exc:
        await soft_delete_environment_profile(session, PROFILE_A)  # type: ignore[arg-type]
    assert "environment_profile_in_use" in str(exc.value)
    with pytest.raises(EnvironmentProfileInUseError):
        await delete_environment_profile(session, PROFILE_A)  # type: ignore[arg-type]


async def test_delete_profile_route_blocks_referenced_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.api.routes import environment_profiles as route_mod

    class _Begin:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_args: object) -> bool:
            return False

    class _Session:
        def begin(self) -> _Begin:
            return _Begin()

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(route_mod, "set_rls_org", _noop)
    monkeypatch.setattr(route_mod, "set_rls_user_context", _noop)
    monkeypatch.setattr(route_mod, "team_blind_org_scope", _scope)

    async def _refs(*_args: Any, **_kwargs: Any) -> list[str]:
        return ["pipeline:p1"]

    monkeypatch.setattr(route_mod, "find_environment_profile_references", _refs)
    principal = SimpleNamespace(organisation_id=ORG, account_id=uuid.uuid4(), org_role="admin")
    with pytest.raises(HTTPException) as exc:
        await route_mod.delete_profile(PROFILE_A, session=_Session(), principal=principal)  # type: ignore[arg-type]
    assert exc.value.status_code == 409
    assert "environment_profile_in_use" in exc.value.detail

    async def _no_refs(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

    async def _soft_delete(*_args: Any, **_kwargs: Any) -> Any:
        return _profile(PROFILE_A)

    monkeypatch.setattr(route_mod, "find_environment_profile_references", _no_refs)
    monkeypatch.setattr(route_mod, "soft_delete_environment_profile", _soft_delete)
    assert await route_mod.delete_profile(PROFILE_A, session=_Session(), principal=principal) is None  # type: ignore[arg-type]


async def test_scope_change_guard_includes_node_template_and_snapshot_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.api.routes import environment_profiles as route_mod

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(route_mod, "team_blind_org_scope", _scope)
    profile = _profile(PROFILE_A)
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()

    async def _collect(*_args: Any, **_kwargs: Any) -> dict[str, list[str]]:
        return {
            str(PROFILE_A): [
                f"pipeline_node:{pipeline_id}:leaf",
                f"snapshot:{snapshot_id}",
                f"snapshot_pin:{snapshot_id}:leaf",
                "composite_template:tpl:leaf",
            ]
        }

    monkeypatch.setattr(route_mod, "collect_environment_profile_references", _collect)
    session = _RefSession(
        profile=profile,
        owner_rows=[(pipeline_id, owner_b)],
        snapshot_owner_rows=[(snapshot_id, pipeline_id)],
    )
    with pytest.raises(HTTPException) as exc:
        await route_mod._assert_scope_change_keeps_bindings_eligible(
            session,  # type: ignore[arg-type]
            profile_id=PROFILE_A,
            org_id=ORG,
            updates={"visibility": "team", "owner_team_id": owner_a},
        )
    assert exc.value.status_code == 422
    assert "environment_profile_binding_team_mismatch" in exc.value.detail


def test_cli_apply_fetches_environment_profiles_when_node_declares_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from farna.cli.apply.executor import ApplyExecutor, ApplyHttpError
    from farna.cli.apply.loader import parse_apply_documents

    config_text = f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000b1
            node_type: sandbox_agent
            position: {{x: 0, y: 0}}
            environment_profile_id: {PROFILE_A}
            template_id: opencode
            agent_commands: [echo hi]
"""
    config = parse_apply_documents(config_text)
    with httpx.Client() as client:
        executor = ApplyExecutor("https://api.test", "key", client=client)
        calls: list[str] = []

        def _fake_get_paginated(path: str, params: Any = None) -> list[dict[str, Any]]:
            calls.append(path)
            if path == "/environment-profiles":
                return [{"id": str(PROFILE_A), "name": "profile"}]
            return []

        monkeypatch.setattr(executor, "_get_paginated", _fake_get_paginated)
        current = executor.fetch_current(config)
        assert "/environment-profiles" in calls
        assert str(PROFILE_A) in current["environment_profiles"]
        assert current["environment_profiles_error"] is None

        def _failing_get_paginated(path: str, params: Any = None) -> list[dict[str, Any]]:
            if path == "/environment-profiles":
                raise ApplyHttpError("boom", status_code=500, method="GET", path=path)
            return []

        monkeypatch.setattr(executor, "_get_paginated", _failing_get_paginated)
        current_error = executor.fetch_current(config)
        assert not current_error["environment_profiles"]
        assert current_error["environment_profiles_error"] == "boom"
