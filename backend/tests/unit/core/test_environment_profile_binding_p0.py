"""Per-node EnvironmentProfile binding, composite scope and pin contracts (FAR-3512)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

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
    EnvironmentProfileBindingError,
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
    validate_node_environment_profile_bindings,
)
from farna.core.feature_flags import NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, get_registry
from farna.core.graph_validator import GraphValidator
from farna.core.pipeline_engine.graph_cache import _wrap_environment_profile_context
from farna.db.crud.pipeline_snapshot import _build_environment_profile_pins

ORG = uuid.uuid4()
PROFILE_A = uuid.uuid4()
PROFILE_B = uuid.uuid4()
PROFILE_C = uuid.uuid4()
PROFILE_CAP = uuid.uuid4()
PROFILE_DEFAULT_ID = uuid.uuid4()
PROFILE_T = uuid.uuid4()
PROFILE_WALL = uuid.uuid4()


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

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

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

    team_private = _profile(PROFILE_A, visibility="team", owner_team_id=uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        await _validate_sub_graph_environment_profiles(
            _FakeSession(profiles=[team_private]),
            org_id=ORG,
            graph=valid_graph,
        )
    assert exc.value.status_code == 422
    assert "environment_profile_team_mismatch" in exc.value.detail

    _flag_off()
    with pytest.raises(HTTPException) as exc:
        await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph=valid_graph)
    assert exc.value.status_code == 422


async def test_composite_template_validation_recurses_nested_composites_and_rejects_team_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner_id = uuid.uuid4()
    outer_id = uuid.uuid4()
    team_a = uuid.uuid4()
    inner_template = SimpleNamespace(
        id=inner_id,
        organisation_id=ORG,
        sub_pipeline_graph_json={
            "nodes": [{"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}],
            "edges": [],
        },
    )
    outer_template = SimpleNamespace(
        id=outer_id,
        organisation_id=ORG,
        sub_pipeline_graph_json={
            "nodes": [{"id": "nested", "node_type": "composite", "composite_ref": str(inner_id)}],
            "edges": [],
        },
    )
    _flag_on()
    monkeypatch.setattr("farna.core.feature_flags.resolve_node_environment_profile_binding", AsyncMock(return_value=True))
    graph = {"nodes": [{"id": "top", "node_type": "composite", "composite_ref": str(outer_id)}]}
    org_profile_session = _CompositeValidationSession(
        profiles=[_profile(PROFILE_A)],
        templates={outer_id: outer_template, inner_id: inner_template},
    )
    await _validate_sub_graph_environment_profiles(org_profile_session, org_id=ORG, graph=graph)
    assert any("FROM composite_templates" in str(statement) for statement in org_profile_session.statements)

    team_profile_session = _CompositeValidationSession(
        profiles=[_profile(PROFILE_A, visibility="team", owner_team_id=team_a)],
        templates={outer_id: outer_template, inner_id: inner_template},
    )
    with pytest.raises(HTTPException) as exc:
        await _validate_sub_graph_environment_profiles(team_profile_session, org_id=ORG, graph=graph)
    assert exc.value.status_code == 422
    assert "environment_profile_team_mismatch" in exc.value.detail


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
        workspace="Default",
        graph={"nodes": [node.model_dump(mode="json")], "edges": []},
    )
    assert resolve_node_environment_profiles(entity, {"environment_profiles": {str(PROFILE_A): {"id": str(PROFILE_A)}}}) is None
    missing = resolve_node_environment_profiles(entity, {"environment_profiles": {}})
    assert missing is not None
    assert "does not resolve" in missing
    assert resolve_node_environment_profiles(entity, {"environment_profiles_error": "boom"}) == "cannot resolve node environment_profile_id references: boom"
    with pytest.raises(ValueError, match="only allowed on sandbox_agent and composite nodes"):
        ApplyGraphNode(id=uuid.uuid4(), node_type="agent", position={"x": 0, "y": 0}, environment_profile_id=PROFILE_A)
    no_binding = PipelineEntity(name="plain", workspace="Default", graph={"nodes": [], "edges": []})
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
        self.raw_statements: list[Any] = []

    async def execute(self, statement: Any) -> _RefRows:
        sql = str(statement)
        self.statements.append(sql)
        self.raw_statements.append(statement)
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


async def test_profile_crud_delete_refuses_referenced_profile() -> None:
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
    monkeypatch.setattr(route_mod, "get_environment_profile", AsyncMock(return_value=_profile(PROFILE_A)))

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
                "unknown:ref",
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
      workspace: Default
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


def test_pipeline_graph_node_rejects_reserved_stamp_and_wrong_node_type() -> None:
    from pydantic import ValidationError

    from farna.api.routes.pipelines import PipelineGraphNode

    base = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "agent_commands": ["echo hi"],
        "agent_prompt": "do it",
    }
    node = PipelineGraphNode.model_validate({**base, "environment_profile_id": str(PROFILE_A)})
    assert node.environment_profile_id == PROFILE_A
    with pytest.raises(ValidationError, match="server-reserved"):
        PipelineGraphNode.model_validate({**base, "_resolved_environment_profile_id": str(PROFILE_A)})
    with pytest.raises(ValidationError, match="only allowed on sandbox_agent and composite nodes"):
        PipelineGraphNode.model_validate({"id": str(uuid.uuid4()), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}, "environment_profile_id": str(PROFILE_A)})
    plain = PipelineGraphNode.model_validate({"id": str(uuid.uuid4()), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}})
    assert plain.environment_profile_id is None


def test_cli_plan_view_reports_environment_profile_errors() -> None:
    from farna.cli.apply.pipeline_apply import _plan_pipeline_view

    node = ApplyGraphNode(
        id=uuid.uuid4(),
        node_type="sandbox_agent",
        position={"x": 0, "y": 0},
        environment_profile_id=PROFILE_A,
        template_id="opencode",
        agent_commands=["echo hi"],
        agent_prompt="do it",
    )
    entity = PipelineEntity(name="pipe", workspace="Default", graph={"nodes": [node.model_dump(mode="json")], "edges": []})
    workspace_id = "00000000-0000-0000-0000-0000000000a0"
    current_entities = {
        "environment_profiles": {},
        "workspace_ids_by_name": {"default": workspace_id},
        "workspace_ids_by_id": {workspace_id: workspace_id},
    }
    reason = _plan_pipeline_view(entity, {}, current_entities, None)
    assert isinstance(reason, str)
    assert "does not resolve" in reason

    wrong_node = SimpleNamespace(id=uuid.uuid4(), node_type="agent", environment_profile_id=PROFILE_A)
    wrong_entity = SimpleNamespace(graph=SimpleNamespace(nodes=[wrong_node]))
    wrong_reason = resolve_node_environment_profiles(wrong_entity, {"environment_profiles": {str(PROFILE_A): {}}})
    assert wrong_reason is not None
    assert "only allowed" in wrong_reason

    good_entities = {
        **current_entities,
        "environment_profiles": {str(PROFILE_A): {"id": str(PROFILE_A)}},
        "users": {},
    }
    good_reason = _plan_pipeline_view(entity, {}, good_entities, None)
    assert isinstance(good_reason, tuple)


async def test_expander_non_sandbox_and_empty_scope_branches() -> None:
    template_id = uuid.uuid4()
    template = _template(
        template_id,
        [
            {"id": "leaf-agent", "node_type": "agent"},
            {"id": "leaf-sandbox", "node_type": "sandbox_agent"},
        ],
    )
    session = _ExpanderSession({template_id: template})
    nodes = [
        {"id": "top-agent", "node_type": "agent"},
        {"id": "scope", "node_type": "composite", "composite_ref": str(template_id), "environment_profile_id": "   "},
        {"id": "top-sandbox", "node_type": "sandbox_agent"},
    ]
    expanded, _, _ = await expand_composites_in_graph(
        session,
        ORG,
        nodes,
        [],
        pipeline_default_profile_id=PROFILE_B,
    )
    leaf_agent = next(n for n in expanded if n.get("_composite_parent_id") == "scope" and n.get("_composite_index") == 0)
    assert RESOLVED_ENVIRONMENT_PROFILE_FIELD not in leaf_agent
    top_agent = next(n for n in expanded if n.get("id") == "top-agent")
    assert RESOLVED_ENVIRONMENT_PROFILE_FIELD not in top_agent
    leaf_sandbox = next(n for n in expanded if n.get("_composite_parent_id") == "scope" and n.get("_composite_index") == 1)
    assert leaf_sandbox["_environment_profile_scope_source"] == "pipeline_default"
    top_sandbox = next(n for n in expanded if n.get("id") == "top-sandbox")
    assert top_sandbox[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_B)


async def test_expander_inherits_outer_scope_when_inner_has_no_profile() -> None:
    inner_id = uuid.uuid4()
    outer_id = uuid.uuid4()
    inner = _template(inner_id, [{"id": "inner-leaf", "node_type": "sandbox_agent"}])
    outer = _template(
        outer_id,
        [
            {"id": "outer-leaf", "node_type": "sandbox_agent"},
            {"id": "nested", "node_type": "composite", "composite_ref": str(inner_id)},
        ],
    )
    session = _ExpanderSession({outer_id: outer, inner_id: inner})
    nodes = [{"id": "outer-scope", "node_type": "composite", "composite_ref": str(outer_id), "environment_profile_id": str(PROFILE_A)}]
    expanded, _, _ = await expand_composites_in_graph(session, ORG, nodes, [])
    inner_leaf = next(n for n in expanded if n.get("_composite_parent_id") == "nested")
    assert inner_leaf[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_A)
    assert inner_leaf["_environment_profile_scope_source"] == "composite:outer-scope"


async def test_dispatch_node_context_without_pin_routes_effective_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(PROFILE_A)

    async def _loader(_factory: Any, _org: Any, _profile_id: Any) -> Any:
        return profile

    async def _route(profile_arg: Any) -> Any:
        return SimpleNamespace(provider_type="e2b", profile=profile_arg)

    async def _team(_factory: Any, _org: Any, _pipeline_id: Any) -> Any:
        return None

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _loader)
    monkeypatch.setattr(runner_dispatch, "_resolve_route_for_profile", _route)
    monkeypatch.setattr(runner_dispatch, "_pipeline_owner_team_for_dispatch", _team)
    token = set_node_profile_binding_context(NodeProfileBindingContext(node_id="n", effective_profile_id=str(PROFILE_A), scope_source="node", pinned_digest=None, has_pin=False))
    try:
        route = await resolve_sandbox_dispatch_route(None, ORG, None)
        assert route.provider_type == "e2b"
    finally:
        reset_node_profile_binding_context(token)


async def test_feature_flag_resolver_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.feature_flags import resolve_node_environment_profile_binding

    get_registry().clear_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG)
    assert await resolve_node_environment_profile_binding(org_id=None, session=None) is False

    class _FakeRegistry:
        def __init__(self) -> None:
            self._overrides: dict[str, bool] = {}
            self._flags: list[Any] = []

        async def resolve_flag(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

    monkeypatch.setattr("farna.core.feature_flags.get_registry", lambda: _FakeRegistry())
    assert await resolve_node_environment_profile_binding(org_id=ORG, session=None) is True
    monkeypatch.setattr("farna.core.feature_flags.get_registry", get_registry)

    class _BoomSession:
        async def execute(self, _stmt: Any) -> Any:
            raise RuntimeError("db down")

    assert await resolve_node_environment_profile_binding(org_id=ORG, session=_BoomSession()) is False

    class _CancelSession:
        async def execute(self, _stmt: Any) -> Any:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await resolve_node_environment_profile_binding(org_id=ORG, session=_CancelSession())


async def test_housekeeping_delete_guard_and_uuid_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import housekeeping
    from farna.db.crud.environment_profile import EnvironmentProfileInUseError
    from farna.db.models.environment_profile import EnvironmentProfile

    async def _refs(*_args: Any, **_kwargs: Any) -> list[str]:
        return ["pipeline:p1"]

    monkeypatch.setattr("farna.db.crud.environment_profile.find_environment_profile_references", _refs)
    with pytest.raises(EnvironmentProfileInUseError):
        await housekeeping.delete_one_in_savepoint(object(), EnvironmentProfile, str(PROFILE_A), ORG)  # type: ignore[arg-type]

    class _BeginNested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_args: object) -> bool:
            return False

    class _NoRowsSession:
        def begin_nested(self) -> _BeginNested:
            return _BeginNested()

        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    assert await housekeeping.delete_one_in_savepoint(_NoRowsSession(), EnvironmentProfile, "not-a-uuid", ORG) is False  # type: ignore[arg-type]

    async def _no_refs(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr("farna.db.crud.environment_profile.find_environment_profile_references", _no_refs)
    assert await housekeeping.delete_one_in_savepoint(_NoRowsSession(), EnvironmentProfile, str(PROFILE_A), ORG) is False  # type: ignore[arg-type]
    assert housekeeping._is_uuid_string("not-a-uuid") is False
    assert housekeeping._is_uuid_string(str(PROFILE_A)) is True


async def test_environment_profile_crud_unreferenced_and_missing_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.db.crud.environment_profile import (
        _node_environment_profile_ids,
        delete_environment_profile,
        soft_delete_environment_profile,
    )

    assert not _node_environment_profile_ids("not-a-dict")
    assert not _node_environment_profile_ids({"environment_profile_id": None, "_resolved_environment_profile_id": " "})
    assert _node_environment_profile_ids({"environment_profile_id": str(PROFILE_A)}) == {str(PROFILE_A)}

    class _CrudSession(_RefSession):
        def __init__(self, *, profile: Any, refs: list[str] | None = None, update_result: Any = None) -> None:
            super().__init__(profile=profile)
            self.refs = list(refs or [])
            self.update_result = update_result
            self.deleted: list[Any] = []
            self.flushed = False

        async def execute(self, statement: Any) -> _RefRows:
            sql = str(statement)
            if "FROM environment_profiles" in sql:
                return _RefRows([], scalar=self.profile)
            if sql.strip().lower().startswith("update") or "UPDATE environment_profiles" in sql:
                return _RefRows([], scalar=self.update_result)
            if "FROM composite_templates" in sql or "FROM pipeline_snapshots" in sql:
                return _RefRows([])
            if "FROM pipelines" in sql:
                if self.refs:
                    return _RefRows([(uuid.uuid4(), PROFILE_A, [])])
                return _RefRows([])
            return _RefRows([])

        async def flush(self) -> None:
            self.flushed = True

        async def delete(self, obj: Any) -> None:
            self.deleted.append(obj)

    assert await soft_delete_environment_profile(_CrudSession(profile=None), PROFILE_A) is None  # type: ignore[arg-type]
    profile = _profile(PROFILE_A)
    session = _CrudSession(profile=profile, update_result=profile)
    result = await soft_delete_environment_profile(session, PROFILE_A)  # type: ignore[arg-type]
    assert result is profile
    assert session.flushed

    missing_session = _CrudSession(profile=None)
    monkeypatch.setattr("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=None))
    assert await delete_environment_profile(missing_session, PROFILE_A) is False  # type: ignore[arg-type]

    monkeypatch.setattr("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile))
    delete_session = _CrudSession(profile=profile)
    assert await delete_environment_profile(delete_session, PROFILE_A) is True  # type: ignore[arg-type]
    assert delete_session.deleted == [profile]


async def test_scope_change_guard_blocks_template_refs_and_matches_owner_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.api.routes import environment_profiles as route_mod

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(route_mod, "team_blind_org_scope", _scope)
    profile = _profile(PROFILE_A)
    owner = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()

    async def _collect(*_args: Any, **_kwargs: Any) -> dict[str, list[str]]:
        return {
            str(PROFILE_A): [
                f"snapshot:{snapshot_id}",
                f"snapshot_pin:{snapshot_id}:leaf",
                "composite_template:tpl:leaf",
            ]
        }

    monkeypatch.setattr(route_mod, "collect_environment_profile_references", _collect)
    with pytest.raises(HTTPException) as exc:
        await route_mod._assert_scope_change_keeps_bindings_eligible(
            _RefSession(
                profile=profile,
                owner_rows=[(pipeline_id, owner)],
                snapshot_owner_rows=[(snapshot_id, pipeline_id)],
            ),  # type: ignore[arg-type]
            profile_id=PROFILE_A,
            org_id=ORG,
            updates={"visibility": "team", "owner_team_id": owner},
        )
    assert exc.value.status_code == 422

    async def _collect_match(*_args: Any, **_kwargs: Any) -> dict[str, list[str]]:
        return {str(PROFILE_A): [f"pipeline_node:{pipeline_id}:leaf"]}

    monkeypatch.setattr(route_mod, "collect_environment_profile_references", _collect_match)
    session = _RefSession(profile=profile, owner_rows=[(pipeline_id, owner)])
    await route_mod._assert_scope_change_keeps_bindings_eligible(
        session,  # type: ignore[arg-type]
        profile_id=PROFILE_A,
        org_id=ORG,
        updates={"visibility": "team", "owner_team_id": owner},
    )


class _GvResult:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rows = list(rows or [])

    def scalars(self) -> _GvResult:
        return self

    def all(self) -> list[Any]:
        return self.rows

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None


class _GvSession:
    def __init__(
        self,
        profiles: dict[uuid.UUID, Any] | None = None,
        agents: list[Any] | None = None,
        *,
        owner_team: Any = None,
        owner_raises: bool = False,
    ) -> None:
        self.profiles = dict(profiles or {})
        self.agents = list(agents or [])
        self.owner_team = owner_team
        self.owner_raises = owner_raises

    async def get(self, _model: Any, ident: Any) -> Any:
        return self.profiles.get(ident)

    async def execute(self, statement: Any) -> _GvResult:
        sql = str(statement)
        if "FROM agents" in sql:
            return _GvResult(self.agents)
        if "FROM pipelines" in sql and "owner_team_id" in sql:
            if self.owner_raises:
                raise RuntimeError("owner lookup failed")
            return _GvResult([self.owner_team] if self.owner_team is not None else [])
        return _GvResult([])


async def test_graph_validator_effective_profile_pin_branch_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-a", required_environment_capabilities=["gpu"])
    profile_a = _profile(PROFILE_A, capabilities_json=[], max_node_seconds="bad")
    profile_cap = _profile(PROFILE_B, capabilities_json=["docker"], max_node_seconds=50)
    profiles = {PROFILE_A: profile_a, PROFILE_B: profile_cap}
    session = _GvSession(profiles=profiles, agents=[agent])
    validator = GraphValidator()

    result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": "not-a-list"},
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json={"leaves": {"bad": "x", "null": {"effective_profile_id": None}}},
    )
    assert result.is_valid

    missing_default = uuid.uuid4()
    pins = {
        "leaves": {
            "leaf-a": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
            "leaf-dup": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
            "leaf-missing": build_pin_entry(effective_profile_id=str(uuid.uuid4()), scope_source="composite:outer", profile_runtime_digest="d"),
            "leaf-null": build_pin_entry(effective_profile_id=None, scope_source=None, profile_runtime_digest=None),
            "leaf-absent-node": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d"),
            "leaf-unknown-agent": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
        }
    }
    graph = {
        "nodes": [
            {"id": "leaf-a", "node_type": "sandbox_agent", "agent_id": str(agent_id), "timeout_seconds": 100},
            {"id": "leaf-a-dupe", "node_type": "sandbox_agent", "agent_id": str(agent_id)},
            {"id": "leaf-bad-agent", "node_type": "sandbox_agent", "agent_id": "not-a-uuid"},
            {"id": "leaf-unknown-agent", "node_type": "sandbox_agent", "agent_id": str(uuid.uuid4())},
            {"id": "leaf-missing", "node_type": "sandbox_agent", "timeout_seconds": 200},
        ]
    }
    result = ValidationResult()
    await validator._check_environment_capabilities(
        missing_default,
        graph,
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json=pins,
    )
    assert any(issue.code == "ENV_MISSING_CAPABILITIES" for issue in result.issues)
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id is None for issue in result.issues)
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "leaf-missing" for issue in result.issues)

    result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf-cap", "node_type": "sandbox_agent", "timeout_seconds": 100}]},
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json={"leaves": {"leaf-cap": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d")}},
    )
    assert any(issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP" for issue in result.issues)


async def test_graph_validator_effective_profiles_node_binding_and_frozen_snapshot_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    profiles = {
        PROFILE_A: _profile(PROFILE_A, capabilities_json=["docker"], max_node_seconds=None),
        PROFILE_B: _profile(PROFILE_B, capabilities_json=["docker"], max_node_seconds=4000),
    }
    session = _GvSession(profiles=profiles)
    validator = GraphValidator()
    graph = {
        "nodes": [
            {"id": "wrong", "node_type": "agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "comp", "node_type": "composite", "environment_profile_id": str(PROFILE_A)},
            {"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "inherited", "node_type": "sandbox_agent"},
        ]
    }
    result = ValidationResult()
    await validator._check_environment_capabilities(PROFILE_B, graph, session, result)  # type: ignore[arg-type]
    assert any(issue.code == "NODE_ENV_PROFILE_INVALID" and issue.node_id == "wrong" for issue in result.issues)
    assert any(issue.code == "ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING" for issue in result.issues)

    snapshots = build_slot_snapshots(environment_profile=_profile(PROFILE_A, capabilities_json=["docker"], max_node_seconds=100))
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
            _GvSession(profiles={}),  # type: ignore[arg-type]
            result,
            environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d")}},
        )
        assert result.is_valid
    finally:
        clear_run_binding_snapshot()

    clear_run_binding_snapshot()
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
            session,  # type: ignore[arg-type]
            result,
            environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d")}},
        )
        assert result.is_valid
    finally:
        clear_run_binding_snapshot()

    result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id="not-a-uuid", scope_source="node", profile_runtime_digest="d")}},
        pipeline_id=uuid.uuid4(),
    )
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" for issue in result.issues)


async def test_graph_validator_team_visibility_and_owner_lookup_branches() -> None:
    from farna.core.graph_validator import ValidationResult

    team_owner = uuid.uuid4()
    other_owner = uuid.uuid4()
    team_profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_owner)
    session = _GvSession(profiles={PROFILE_A: team_profile})
    validator = GraphValidator()
    graph = {"nodes": [{"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]}

    result = ValidationResult()
    await validator._check_environment_capabilities(None, graph, session, result)  # type: ignore[arg-type]
    assert any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    two_team_graph = {
        "nodes": [
            {"id": "leaf-1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "leaf-2", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
        ]
    }
    result = ValidationResult()
    await validator._check_environment_capabilities(None, two_team_graph, session, result)  # type: ignore[arg-type]
    assert sum(1 for issue in result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH") == 2

    match_session = _GvSession(profiles={PROFILE_A: team_profile}, owner_team=team_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(None, graph, match_session, result, pipeline_id=uuid.uuid4())  # type: ignore[arg-type]
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    mismatch_session = _GvSession(profiles={PROFILE_A: team_profile}, owner_team=other_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(None, graph, mismatch_session, result, pipeline_id=uuid.uuid4())  # type: ignore[arg-type]
    assert any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    raise_session = _GvSession(profiles={PROFILE_A: team_profile}, owner_raises=True)
    result = ValidationResult()
    await validator._check_environment_capabilities(None, graph, raise_session, result, pipeline_id=uuid.uuid4())  # type: ignore[arg-type]
    assert any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    legacy_profile_id = uuid.uuid4()
    legacy_profile = _profile(legacy_profile_id, visibility="team", owner_team_id=team_owner)
    legacy_session = _GvSession(profiles={legacy_profile_id: legacy_profile}, owner_team=other_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(legacy_profile_id, {"nodes": []}, legacy_session, result)  # type: ignore[arg-type]
    assert any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    match_legacy_session = _GvSession(profiles={legacy_profile_id: legacy_profile}, owner_team=team_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(legacy_profile_id, {"nodes": []}, match_legacy_session, result, pipeline_id=uuid.uuid4())  # type: ignore[arg-type]
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    assert await validator._resolve_pipeline_owner_team(_GvSession(), None) is None  # type: ignore[arg-type]
    assert await validator._resolve_pipeline_owner_team(_GvSession(owner_raises=True), uuid.uuid4()) is None  # type: ignore[arg-type]
    assert await validator._resolve_pipeline_owner_team(_GvSession(owner_team=team_owner), uuid.uuid4()) == team_owner  # type: ignore[arg-type]
    assert await validator._resolve_pipeline_owner_team(_GvSession(owner_team="not-a-uuid"), uuid.uuid4()) is None  # type: ignore[arg-type]


async def test_collect_environment_profile_references_skips_malformed_rows() -> None:
    from farna.db.crud.environment_profile import collect_environment_profile_references

    class _MalformedRefSession:
        async def execute(self, statement: Any) -> _RefRows:
            sql = str(statement)
            if "FROM pipelines" in sql:
                return _RefRows([SimpleNamespace(), (1, None, None), (2, "", [])])
            if "FROM composite_templates" in sql:
                return _RefRows([SimpleNamespace(), (1, "not-a-dict"), (2, {"nodes": ["not-a-dict", {"id": "n", "environment_profile_id": ""}]})])
            if "FROM pipeline_snapshots" in sql:
                return _RefRows([SimpleNamespace(), (1, "", None, None), (2, None, {"leaves": {"n": {"effective_profile_id": ""}}}, {"nodes": [{"id": "n", "environment_profile_id": str(PROFILE_B)}]})])
            return _RefRows([])

    refs = await collect_environment_profile_references(_MalformedRefSession(), ORG)  # type: ignore[arg-type]
    assert str(PROFILE_B) in refs
    assert refs[str(PROFILE_B)] == ["snapshot_node:2:n"]


def test_workflow_import_rejects_reserved_stamp_and_preserves_binding() -> None:
    from farna.core.workflow_import_export import _strip_unknown_node_fields

    warnings: list[str] = []
    nodes = [{"id": "n", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]
    cleaned = _strip_unknown_node_fields(nodes, warnings)
    assert cleaned[0]["environment_profile_id"] == str(PROFILE_A)
    assert not warnings
    with pytest.raises(ValueError, match="server-reserved"):
        _strip_unknown_node_fields([{"id": "n", "_resolved_environment_profile_id": str(PROFILE_A)}], [])


# ---------------------------------------------------------------------------
# FAR-3512 review MAJOR 1: persisted run error code + registry mapping
# ---------------------------------------------------------------------------


def test_pin_mismatch_exception_maps_to_registered_non_retryable_code() -> None:
    from farna.core.pipeline_engine.error_codes import (
        ERROR_CODE_REGISTRY,
        LEGACY_ALIASES,
        is_retryable,
        map_legacy_code,
    )

    raw_name = "EnvironmentProfilePinMismatchError"
    assert raw_name == EnvironmentProfilePinMismatchError.__name__
    assert LEGACY_ALIASES[raw_name] == ENVIRONMENT_PROFILE_PIN_MISMATCH
    assert map_legacy_code(raw_name) == ENVIRONMENT_PROFILE_PIN_MISMATCH
    assert map_legacy_code(ENVIRONMENT_PROFILE_PIN_MISMATCH) == ENVIRONMENT_PROFILE_PIN_MISMATCH
    spec = ERROR_CODE_REGISTRY[ENVIRONMENT_PROFILE_PIN_MISMATCH]
    assert spec.retryable is False
    assert spec.error_class == "config"
    assert is_retryable(raw_name) is False


async def test_pin_mismatch_executor_persists_canonical_error_code() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from farna.core.pipeline_engine.executor import PipelineExecutor

    executor = PipelineExecutor(MagicMock())
    run = MagicMock()
    run.variant_config_snapshot = None
    run.owner_team_id = None
    run.pipeline_id = uuid.uuid4()
    run.snapshot_id = uuid.uuid4()
    pipeline = MagicMock()
    pipeline.max_concurrent_runs = 5
    pipeline.retry_policy = None
    scalars = {
        "pipeline_id": run.pipeline_id,
        "max_concurrent": 5,
        "pipeline_retry_policy": None,
        "guard": MagicMock(),
        "snapshot_id": run.snapshot_id,
        "thread_id": uuid.uuid4(),
        "is_correction_run": False,
        "run_number": 1,
    }
    capacity_run = MagicMock()
    capacity_run.status = "running"
    executor._load_execution_context = AsyncMock(return_value=(run, pipeline, MagicMock(), {}, {}))
    executor._capture_execution_scalars = MagicMock(return_value=scalars)
    executor._check_capacity = AsyncMock(return_value=capacity_run)
    executor._check_spend_ceiling_gate = AsyncMock(return_value=None)
    executor._init_run_environment = AsyncMock(return_value=(MagicMock(), MagicMock(), MagicMock()))
    executor._load_check_defs_for_pipeline = AsyncMock(return_value=[])
    executor._build_check_defs_by_node = MagicMock(return_value={})
    executor._run_post_stream_and_teardown = AsyncMock(return_value=("failed", "environment_profile_pin_mismatch", "pin changed"))
    executor._finalize_run_after_stream = AsyncMock(return_value=MagicMock())
    executor._maybe_retry_after_policy = AsyncMock()

    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise EnvironmentProfilePinMismatchError(node_id="n1", profile_id=str(PROFILE_A), pinned_digest="old", current_digest="new")

    executor._prepare_and_stream = _raise
    result = await executor.execute(run_id=uuid.uuid4(), org_id=uuid.uuid4(), input_payload={"input": {}})
    assert result is not None
    _, kwargs = executor._finalize_run_after_stream.call_args
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == ENVIRONMENT_PROFILE_PIN_MISMATCH
    executor._maybe_retry_after_policy.assert_not_called()


# ---------------------------------------------------------------------------
# FAR-3512 review MAJOR 4: composite template lookup is team-blind
# ---------------------------------------------------------------------------


async def test_composite_template_validation_uses_team_blind_org_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    used: list[tuple[Any, Any]] = []

    @asynccontextmanager
    async def _fake_scope(session: Any, org_id: Any) -> Any:
        used.append((session, org_id))
        yield

    _flag_on()
    session = _FakeSession(profiles=[_profile(PROFILE_A)])
    monkeypatch.setattr("farna.db.crud.team_scope.team_blind_org_scope", _fake_scope)
    graph = {"nodes": [{"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]}
    await _validate_sub_graph_environment_profiles(session, org_id=ORG, graph=graph)
    assert used == [(session, ORG)]


# ---------------------------------------------------------------------------
# FAR-3512 review MAJOR 8: canonical feature-flag layering with instance kill
# ---------------------------------------------------------------------------


async def test_node_profile_flag_org_override_composes_with_instance_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import feature_flags as ff

    registry = ff.FeatureFlagRegistry(current_tier="community")
    registry._catalog_backed = False
    registry._apply_catalog_availability([{"name": NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, "is_active": False}])
    monkeypatch.setattr(ff, "get_registry", lambda: registry)
    settings_json = {"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: True}}
    session = _FakeSession(settings_json=settings_json)
    assert await ff.resolve_node_environment_profile_binding(org_id=ORG, session=session) is False

    # System force-on opens the gate, and an org OFF still wins inside it
    # (layer composition, not an early-return on _overrides).
    registry._apply_catalog_availability([{"name": NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, "is_active": True}])
    registry.set_override(NODE_ENVIRONMENT_PROFILE_BINDING_FLAG, True)
    org_off = _FakeSession(settings_json={"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: False}})
    assert await ff.resolve_node_environment_profile_binding(org_id=ORG, session=org_off) is False
    org_on = _FakeSession(settings_json={"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: True}})
    assert await ff.resolve_node_environment_profile_binding(org_id=ORG, session=org_on) is True


async def test_mcp_graph_update_routes_node_profile_validation_error() -> None:
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock, patch

    from fastapi import HTTPException as FastAPIHTTPException

    from farna.api.mcp_tools import pipelines as ms

    pipeline = MagicMock()
    pipeline.owner_team_id = None
    pipeline.graph_nodes_json = []

    class _LockResult:
        def scalar_one_or_none(self) -> Any:
            return pipeline

    session = AsyncMock()
    session.execute = AsyncMock(return_value=_LockResult())

    @asynccontextmanager
    async def _fake_session(_org_id: uuid.UUID) -> Any:
        yield session

    nodes = [{"id": str(uuid.uuid4()), "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "environment_profile_id": str(PROFILE_A)}]
    validation = AsyncMock(side_effect=FastAPIHTTPException(status_code=422, detail="node_environment_profile_binding_disabled: flag required"))
    replace = AsyncMock(return_value=(nodes, []))
    with (
        patch.object(ms, "_session", _fake_session),
        patch.object(ms, "_team_scoped_key_mismatch", return_value=False),
        patch.object(ms, "merge_masked_graph_nodes", new=lambda incoming, _stored: incoming),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new=AsyncMock()),
        patch("farna.db.crud.pipeline.get_pipeline", new=AsyncMock(return_value=pipeline)),
        patch("farna.db.crud.pipeline.replace_pipeline_graph", new=replace),
        patch("farna.api.routes.pipelines._validate_node_environment_profile_bindings", new=validation),
    ):
        result = await ms._replace_pipeline_graph_txn(
            ORG,
            uuid.uuid4(),
            str(uuid.uuid4()),
            nodes,
            [],
            is_privileged=True,
            graph_account_id=None,
            is_guardrail_admin=False,
        )
    assert result == {"error": "validation_failed", "detail": "node_environment_profile_binding_disabled: flag required"}
    validation.assert_awaited_once()
    replace.assert_not_awaited()


async def test_mcp_trigger_pipeline_maps_environment_profile_binding_error() -> None:
    from unittest.mock import patch

    from farna.api.mcp_tools import runs as ms

    error = EnvironmentProfileBindingError("environment profile missing", error_code=NODE_ENV_PROFILE_INVALID)
    with patch.object(ms, "_trigger_pipeline_impl", new=AsyncMock(side_effect=error)):
        result = await ms.trigger_pipeline(pipeline_id=str(uuid.uuid4()))
    assert result == {
        "error": "validation_failed",
        "error_code": NODE_ENV_PROFILE_INVALID,
        "detail": str(error),
    }


# ---------------------------------------------------------------------------
# FAR-3512 review round 2: canonical reference ids, mint capability/timeout,
# workflow import and collection install validation.
# ---------------------------------------------------------------------------


def test_canonical_profile_id_text_handles_uppercase_braced_padded_and_invalid() -> None:
    from farna.core.environment_profile_pinning import _profile_id_text

    assert _profile_id_text(f"  {{{str(PROFILE_A).upper()}}}  ") == str(PROFILE_A)
    assert _profile_id_text(f" {str(PROFILE_A).upper()} ") == str(PROFILE_A)
    assert _profile_id_text("not-a-uuid") == "not-a-uuid"
    assert _profile_id_text("   ") is None
    assert _profile_id_text(None) is None
    assert _profile_id_text(PROFILE_A) == str(PROFILE_A)
    scope_id, source = resolve_effective_profile_scope(
        node_profile_id=f" {{{str(PROFILE_A).upper()}}} ",
        enclosing_scope=None,
        pipeline_default_profile_id=None,
    )
    assert (scope_id, source) == (str(PROFILE_A), "node")


async def test_noncanonical_template_reference_blocks_delete_and_scope_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.api.routes import environment_profiles as route_mod
    from farna.db.crud.environment_profile import (
        EnvironmentProfileInUseError,
        _node_environment_profile_ids,
        collect_environment_profile_references,
        soft_delete_environment_profile,
    )

    braced = f"  {{{str(PROFILE_A).upper()}}}  "
    assert _node_environment_profile_ids({"environment_profile_id": braced}) == {str(PROFILE_A)}
    template_id = uuid.uuid4()
    template_session = _RefSession(
        profile=_profile(PROFILE_A),
        templates=[(template_id, {"nodes": [{"id": "tpl-leaf", "node_type": "sandbox_agent", "environment_profile_id": braced}]})],
    )
    refs = await collect_environment_profile_references(template_session, ORG)  # type: ignore[arg-type]
    assert refs[str(PROFILE_A)] == [f"composite_template:{template_id}:tpl-leaf"]

    class _DeleteSession(_RefSession):
        def __init__(self) -> None:
            super().__init__(
                profile=_profile(PROFILE_A),
                templates=[(template_id, {"nodes": [{"id": "tpl-leaf", "node_type": "sandbox_agent", "environment_profile_id": braced}]})],
            )

        async def flush(self) -> None:
            return None

        async def delete(self, _obj: Any) -> None:
            return None

    with pytest.raises(EnvironmentProfileInUseError) as exc:
        await soft_delete_environment_profile(_DeleteSession(), PROFILE_A)  # type: ignore[arg-type]
    assert "composite_template" in str(exc.value)

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(route_mod, "team_blind_org_scope", _scope)
    owner_a = uuid.uuid4()
    with pytest.raises(HTTPException) as scope_exc:
        await route_mod._assert_scope_change_keeps_bindings_eligible(
            _RefSession(
                profile=_profile(PROFILE_A),
                templates=[(template_id, {"nodes": [{"id": "tpl-leaf", "node_type": "sandbox_agent", "environment_profile_id": braced}]})],
            ),  # type: ignore[arg-type]
            profile_id=PROFILE_A,
            org_id=ORG,
            updates={"visibility": "team", "owner_team_id": owner_a},
        )
    assert scope_exc.value.status_code == 422
    assert "environment_profile_binding_team_mismatch" in scope_exc.value.detail


async def test_mint_pin_builder_refuses_composite_and_pipeline_default_capability_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _flag_on()
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-gpu", required_environment_capabilities=["gpu"])
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None)

    # Composite-inherited profile lacks the required capability.
    session = _FakeSession(profiles=[_profile(PROFILE_A, capabilities_json=[])], rows=[agent])
    composite_nodes = [
        {
            "id": "composite-leaf",
            "node_type": "sandbox_agent",
            "agent_id": str(agent_id),
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
            "_environment_profile_scope_source": "composite:scope-node",
        }
    ]
    with pytest.raises(EnvironmentProfileBindingError, match="requires capabilities"):
        await _build_environment_profile_pins(session, pipeline, composite_nodes)

    # Composite-inherited profile wall-clock ceiling is below the leaf timeout.
    session = _FakeSession(profiles=[_profile(PROFILE_A, max_node_seconds=100)], rows=[agent])
    timeout_nodes = [
        {
            "id": "composite-leaf",
            "node_type": "sandbox_agent",
            "timeout_seconds": 200,
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
            "_environment_profile_scope_source": "composite:scope-node",
        }
    ]
    with pytest.raises(EnvironmentProfileBindingError, match="timeout_seconds 200 exceeds"):
        await _build_environment_profile_pins(session, pipeline, timeout_nodes)

    # Pipeline-default effective profile gets the same checks.
    default_pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=PROFILE_A, owner_team_id=None)
    default_nodes = [
        {
            "id": "default-leaf",
            "node_type": "sandbox_agent",
            "agent_id": str(agent_id),
            "timeout_seconds": 50,
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
            "_environment_profile_scope_source": "pipeline_default",
        }
    ]
    session = _FakeSession(profiles=[_profile(PROFILE_A, capabilities_json=[])], rows=[agent])
    with pytest.raises(EnvironmentProfileBindingError, match="requires capabilities"):
        await _build_environment_profile_pins(session, default_pipeline, default_nodes)

    # A profile above the run transport ceiling is refused before insert.
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=50))
    transport_nodes = [
        {
            "id": "transport-leaf",
            "node_type": "sandbox_agent",
            RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
            "_environment_profile_scope_source": "pipeline_default",
        }
    ]
    session = _FakeSession(profiles=[_profile(PROFILE_A, max_node_seconds=100)], rows=[agent])
    with pytest.raises(EnvironmentProfileBindingError, match="exceeds the run transport ceiling"):
        await _build_environment_profile_pins(session, default_pipeline, transport_nodes)


def _workflow_import_bundle(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "format_version": "1",
        "pipeline": {"name": "Imported Profile Pipeline", "graph_nodes_json": [node]},
        "agents": [],
        "schemas": [],
        "edges": [],
        "model_backends": [],
    }


class _ImportValidationSession:
    def __init__(self, profiles: list[Any] | None = None) -> None:
        self.profiles = list(profiles or [])

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def execute(self, statement: Any) -> Any:
        sql = str(statement)
        if "FROM environment_profiles" in sql:
            return _Rows(self.profiles)
        return _Rows([])

    def add(self, _obj: Any) -> None:
        return None

    async def flush(self) -> None:
        return None


def _import_binding_cases() -> list[tuple[str, dict[str, Any], bool, list[Any], uuid.UUID | None, str]]:
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    team_profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_a, name="team-profile")
    missing_id = uuid.uuid4()
    return [
        (
            "flag-off",
            {"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            False,
            [_profile(PROFILE_A)],
            None,
            "node_environment_profile_binding_disabled",
        ),
        (
            "non-sandbox",
            {"id": "n1", "node_type": "agent", "environment_profile_id": str(PROFILE_A)},
            True,
            [_profile(PROFILE_A)],
            None,
            "only allowed on sandbox_agent and composite nodes",
        ),
        (
            "missing-profile",
            {"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(missing_id)},
            True,
            [],
            None,
            "does not resolve to an environment profile in this organisation",
        ),
        (
            "team-mismatch",
            {"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            True,
            [team_profile],
            team_b,
            "environment_profile_team_mismatch",
        ),
    ]


@pytest.mark.parametrize(
    ("case", "node", "flag_on", "profiles", "owner_team_id", "expected"),
    _import_binding_cases(),
    ids=lambda value: value if isinstance(value, str) and len(value) < 40 else None,
)
async def test_workflow_import_refuses_invalid_node_environment_profile_binding(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    node: dict[str, Any],
    flag_on: bool,
    profiles: list[Any],
    owner_team_id: uuid.UUID | None,
    expected: str,
) -> None:
    from farna.core import workflow_import_export as import_mod

    monkeypatch.setattr(import_mod, "_validate_owner_team", AsyncMock())
    monkeypatch.setattr("farna.core.feature_flags.resolve_node_environment_profile_binding", AsyncMock(return_value=flag_on))
    session = _ImportValidationSession(profiles)
    with pytest.raises(EnvironmentProfileBindingError, match=expected):
        await import_mod.materialize_import(
            session,  # type: ignore[arg-type]
            org_id=ORG,
            created_by=uuid.uuid4(),
            bundle=_workflow_import_bundle(node),
            owner_team_id=owner_team_id,
        )
    assert session.profiles == profiles


@pytest.mark.parametrize(
    ("case", "node", "flag_on", "profiles", "owner_team_id", "expected"),
    _import_binding_cases(),
    ids=lambda value: value if isinstance(value, str) and len(value) < 40 else None,
)
async def test_collection_install_refuses_invalid_node_environment_profile_binding(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    node: dict[str, Any],
    flag_on: bool,
    profiles: list[Any],
    owner_team_id: uuid.UUID | None,
    expected: str,
) -> None:
    from farna.core import workflow_import_export as import_mod
    from farna.core.library_service import install as install_mod

    monkeypatch.setattr(import_mod, "_validate_owner_team", AsyncMock())
    monkeypatch.setattr("farna.core.feature_flags.resolve_node_environment_profile_binding", AsyncMock(return_value=flag_on))
    session = _ImportValidationSession(profiles)
    primitive = SimpleNamespace(id=uuid.uuid4(), version="1.0", source="local")
    with pytest.raises(EnvironmentProfileBindingError, match=expected):
        await install_mod._materialise_install(
            session,  # type: ignore[arg-type]
            org_id=ORG,
            created_by=uuid.uuid4(),
            primitive=primitive,  # type: ignore[arg-type]
            collection_row_id=uuid.uuid4(),
            resolved_pins=[],
            bundle=_workflow_import_bundle(node),
            pipeline_name_override="Imported Profile Pipeline",
            owner_team_id=owner_team_id,
        )


async def test_mint_pin_builder_valid_and_malformed_capability_timeout_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    _flag_on()
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-gpu", required_environment_capabilities=["gpu"])
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None)

    base_node = {
        "id": "leaf-ok",
        "node_type": "sandbox_agent",
        "agent_id": str(agent_id),
        RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
        "_environment_profile_scope_source": "node",
    }
    # Compatible agent, malformed profile ceiling -> skips timeout comparison.
    profile_bad_max = _profile(PROFILE_A, capabilities_json=["gpu"], max_node_seconds="bad")
    pins = await _build_environment_profile_pins(_FakeSession(profiles=[profile_bad_max], rows=[agent]), pipeline, [dict(base_node)])
    assert pins is not None
    assert pins["leaves"]["leaf-ok"]["effective_profile_id"] == str(PROFILE_A)

    # Compatible agent, numeric ceiling, malformed node timeout -> skipped.
    profile_cap = _profile(PROFILE_A, capabilities_json=["gpu"], max_node_seconds=100)
    malformed_timeout = {**base_node, "timeout_seconds": "bad"}
    pins = await _build_environment_profile_pins(_FakeSession(profiles=[profile_cap], rows=[agent]), pipeline, [malformed_timeout])
    assert pins is not None

    # Compatible agent, timeout under ceiling -> accepted.
    ok_timeout = {**base_node, "timeout_seconds": 50}
    pins = await _build_environment_profile_pins(_FakeSession(profiles=[profile_cap], rows=[agent]), pipeline, [ok_timeout])
    assert pins is not None


async def test_mint_pin_builder_flag_off_validates_pipeline_default_leaf() -> None:
    _flag_off()
    profile = _profile(PROFILE_A, capabilities_json=[], max_node_seconds=100)
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=PROFILE_A, owner_team_id=None)
    leaf = {
        "id": "default-leaf",
        "node_type": "sandbox_agent",
        "timeout_seconds": 50,
        RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_A),
        "_environment_profile_scope_source": "pipeline_default",
    }
    assert await _build_environment_profile_pins(_FakeSession(profiles=[profile]), pipeline, [leaf]) is None

    no_resolved = {"id": "unresolved-leaf", "node_type": "sandbox_agent"}
    assert await _build_environment_profile_pins(_FakeSession(profiles=[profile]), pipeline, [no_resolved]) is None


def test_node_environment_profile_ids_preserves_invalid_reference_text() -> None:
    from farna.db.crud.environment_profile import _node_environment_profile_ids

    assert _node_environment_profile_ids({"environment_profile_id": "not-a-uuid"}) == {"not-a-uuid"}


async def test_mint_pin_builder_flag_off_skips_unloaded_effective_profile() -> None:
    _flag_off()
    profile = _profile(PROFILE_A, capabilities_json=[], max_node_seconds=100)
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=PROFILE_A, owner_team_id=None)
    leaf = {
        "id": "stamped-leaf",
        "node_type": "sandbox_agent",
        RESOLVED_ENVIRONMENT_PROFILE_FIELD: str(PROFILE_B),
        "_environment_profile_scope_source": "pipeline_default",
    }
    assert await _build_environment_profile_pins(_FakeSession(profiles=[profile]), pipeline, [leaf]) is None


async def test_dispatch_default_route_without_node_context_or_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=None))
    route = await resolve_sandbox_dispatch_route(None, ORG, None)
    assert route.provider_type == "none"
    assert route.profile is None


async def test_mint_pin_builder_and_expander_canonicalise_uppercase_composite_scope() -> None:
    from farna.core.composite_engine.expander import expand_composites_in_graph

    _flag_on()
    template_id = uuid.uuid4()
    template = _template(template_id, [{"id": "leaf", "node_type": "sandbox_agent"}])
    composite = {
        "id": "scope",
        "node_type": "composite",
        "composite_ref": str(template_id),
        "environment_profile_id": f"  {{{str(PROFILE_A).upper()}}}  ",
    }
    expanded, _, _ = await expand_composites_in_graph(
        _ExpanderSession({template_id: template}),
        ORG,
        [composite],
        [],
        pipeline_default_profile_id=None,
    )
    assert len(expanded) == 1
    leaf = expanded[0]
    assert leaf[RESOLVED_ENVIRONMENT_PROFILE_FIELD] == str(PROFILE_A)
    assert leaf["_environment_profile_scope_source"] == "composite:scope"
    pipeline = SimpleNamespace(organisation_id=ORG, environment_profile_id=None, owner_team_id=None)
    pins = await _build_environment_profile_pins(_FakeSession(profiles=[_profile(PROFILE_A)]), pipeline, expanded)
    assert pins is not None
    leaf_pin = next(iter(pins["leaves"].values()))
    assert leaf_pin["effective_profile_id"] == str(PROFILE_A)
    assert leaf_pin["scope_source"] == "composite:scope"
    assert leaf_pin["profile_runtime_digest"]


async def test_graph_validator_profile_lookup_uses_team_blind_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.core.graph_validator import GraphValidator, ValidationResult

    used: list[tuple[Any, Any]] = []

    @asynccontextmanager
    async def _scope(session: Any, org_id: Any) -> Any:
        used.append((session, org_id))
        yield

    monkeypatch.setattr("farna.db.crud.team_scope.team_blind_org_scope", _scope)
    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    session = _FakeSession(profiles=[_profile(PROFILE_A, capabilities_json=["gpu"])])
    graph = {"nodes": [{"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]}
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,  # type: ignore[arg-type]
        result,
        pipeline_owner_team_id=None,
        org_id=ORG,
    )
    assert used == [(session, ORG)]
    assert not any(issue.code == "ENV_PROFILE_NOT_FOUND" for issue in result.issues)


async def test_scope_change_guard_snapshot_pin_matches_owner_and_lookup_includes_archived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from farna.api.routes import environment_profiles as route_mod

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(route_mod, "team_blind_org_scope", _scope)
    profile = _profile(PROFILE_A)
    owner_a = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()

    async def _collect(*_args: Any, **_kwargs: Any) -> dict[str, list[str]]:
        return {
            str(PROFILE_A): [
                f"snapshot_pin:{snapshot_id}:leaf",
                f"snapshot_node:{snapshot_id}:leaf",
            ]
        }

    monkeypatch.setattr(route_mod, "collect_environment_profile_references", _collect)
    session = _RefSession(
        profile=profile,
        owner_rows=[(pipeline_id, owner_a)],
        snapshot_owner_rows=[(snapshot_id, pipeline_id)],
    )
    await route_mod._assert_scope_change_keeps_bindings_eligible(
        session,  # type: ignore[arg-type]
        profile_id=PROFILE_A,
        org_id=ORG,
        updates={"visibility": "team", "owner_team_id": owner_a},
    )
    lookup_stmts = [s for s in session.raw_statements if "FROM pipelines" in str(s) and "owner_team_id" in str(s) and "environment_profile_id" not in str(s)]
    assert lookup_stmts
    assert all(stmt.get_execution_options().get("include_deleted") is True for stmt in lookup_stmts)


async def test_graph_validator_pipeline_owner_lookup_includes_archived_and_org_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from farna.core.graph_validator import GraphValidator

    @asynccontextmanager
    async def _scope(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr("farna.db.crud.team_scope.team_blind_org_scope", _scope)
    owner_team = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    class _OwnerSession:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        def get_bind(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        async def execute(self, statement: Any) -> Any:
            self.statements.append(statement)
            return SimpleNamespace(scalar_one_or_none=lambda: owner_team)

    session = _OwnerSession()
    resolved = await GraphValidator()._resolve_pipeline_owner_team(
        session,  # type: ignore[arg-type]
        pipeline_id,
        org_id=ORG,
    )
    assert resolved == owner_team
    assert len(session.statements) == 1
    stmt = session.statements[0]
    assert stmt.get_execution_options().get("include_deleted") is True
    assert "organisation_id" in str(stmt)
    assert "pipelines.id" in str(stmt)


class _CompositeValidationSession:
    def __init__(
        self,
        *,
        profiles: list[Any] | None = None,
        templates: dict[uuid.UUID, Any] | None = None,
        settings_json: Any = None,
    ) -> None:
        self.profiles = list(profiles or [])
        self.templates = dict(templates or {})
        self.settings_json = settings_json
        self.statements: list[Any] = []

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        sql = str(statement)
        if "FROM organisations" in sql:
            result = _Rows([])
            result.scalar_one_or_none = lambda: self.settings_json  # type: ignore[method-assign]
            return result
        if "FROM composite_templates" in sql:
            bound_values: set[str] = set()
            try:
                bound_values = {str(v) for v in statement.compile().params.values()}
            except (AttributeError, TypeError):
                bound_values = set()
            row = None
            for tid, template in self.templates.items():
                if str(tid) in sql or str(tid) in bound_values:
                    row = template
                    break
            result = _Rows([])
            result.scalar_one_or_none = lambda: row  # type: ignore[method-assign]
            return result
        if "FROM environment_profiles" in sql:
            return _Rows(self.profiles)
        return _Rows([])


async def test_validate_node_environment_profile_bindings_recurses_nested_composites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    inner_id = uuid.uuid4()
    outer_id = uuid.uuid4()
    inner_template = SimpleNamespace(
        id=inner_id,
        organisation_id=ORG,
        sub_pipeline_graph_json={
            "nodes": [
                {
                    "id": "leaf",
                    "node_type": "sandbox_agent",
                    "environment_profile_id": str(PROFILE_A),
                }
            ],
            "edges": [],
        },
    )
    outer_template = SimpleNamespace(
        id=outer_id,
        organisation_id=ORG,
        sub_pipeline_graph_json={
            "nodes": [
                {
                    "id": "nested-composite",
                    "node_type": "composite",
                    "composite_ref": str(inner_id),
                }
            ],
            "edges": [],
        },
    )
    session = _CompositeValidationSession(
        profiles=[_profile(PROFILE_A, visibility="team", owner_team_id=team_a)],
        templates={outer_id: outer_template, inner_id: inner_template},
    )
    monkeypatch.setattr("farna.core.feature_flags.resolve_node_environment_profile_binding", AsyncMock(return_value=True))
    with pytest.raises(EnvironmentProfileBindingError, match="environment_profile_team_mismatch"):
        await validate_node_environment_profile_bindings(
            session,
            [{"id": "top", "node_type": "composite", "composite_ref": str(outer_id)}],
            ORG,
            team_b,
        )
    # Re-saving for the owning team passes recursively.
    await validate_node_environment_profile_bindings(
        session,
        [{"id": "top", "node_type": "composite", "composite_ref": str(outer_id)}],
        ORG,
        team_a,
    )


async def test_owner_team_change_revalidates_stored_node_bindings_rest_and_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from fastapi import HTTPException as FastAPIHTTPException

    from farna.api.mcp_tools import pipelines as mcp_pipelines
    from farna.api.routes import pipelines as route_mod

    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_a)
    stored_node = {"id": "leaf", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}
    locked = SimpleNamespace(
        id=uuid.uuid4(),
        owner_team_id=team_a,
        visibility="org",
        environment_profile_id=None,
        graph_nodes_json=[stored_node],
    )
    session = _CompositeValidationSession(profiles=[profile], settings_json={"feature_overrides": {NODE_ENVIRONMENT_PROFILE_BINDING_FLAG: True}})
    monkeypatch.setattr("farna.core.feature_flags.resolve_node_environment_profile_binding", AsyncMock(return_value=True))
    principal = SimpleNamespace(organisation_id=ORG, account_id=uuid.uuid4(), org_role="admin", team_id=None)

    # REST shared owner-change validator path.
    with pytest.raises(FastAPIHTTPException) as rest_exc:
        await route_mod._assert_environment_profile_binding_valid(
            session,  # type: ignore[arg-type]
            principal,  # type: ignore[arg-type]
            locked,  # type: ignore[arg-type]
            {"owner_team_id": team_b},
            graph_replaced=False,
        )
    assert rest_exc.value.status_code == 422
    assert "environment_profile_team_mismatch" in rest_exc.value.detail

    # MCP _apply_owner_team_pipeline entry point.
    update_pipeline = AsyncMock()
    with (
        patch.object(route_mod, "_reapply_team_gate_inside_mutation_txn", new=AsyncMock(return_value=locked)),
        patch.object(route_mod, "_assert_team_transition_allowed", new=AsyncMock()),
        patch.object(route_mod, "_enforce_stored_bindings_on_team_change", new=AsyncMock()),
        patch.object(route_mod, "_assert_environment_profile_binding_valid", wraps=route_mod._assert_environment_profile_binding_valid),
        patch("farna.api.team_scope.validate_owner_team_for_create", new=AsyncMock()),
        patch("farna.db.crud.pipeline.update_pipeline", new=update_pipeline),
        pytest.raises(FastAPIHTTPException) as mcp_exc,
    ):
        await mcp_pipelines._apply_owner_team_pipeline(
            session,  # type: ignore[arg-type]
            principal,
            uuid.uuid4(),
            team_b,
            ORG,
        )
    assert mcp_exc.value.status_code == 422
    assert "environment_profile_team_mismatch" in mcp_exc.value.detail
    update_pipeline.assert_not_awaited()


class _OwnerSqlSession:
    def __init__(self, owner_team: Any, *, profiles: dict[uuid.UUID, Any] | None = None, agents: list[Any] | None = None, extra_agent_rows: list[Any] | None = None) -> None:
        self.owner_team = owner_team
        self.profiles = dict(profiles or {})
        self.agents = list(agents or [])
        self.extra_agent_rows = list(extra_agent_rows or [])
        self.statements: list[str] = []
        self.owner_queries = 0

    def get_bind(self) -> Any:
        return object()

    async def get(self, model: Any, ident: Any) -> Any:
        from farna.db.models.environment_profile import EnvironmentProfile

        assert model is EnvironmentProfile
        return self.profiles.get(ident)

    async def execute(self, statement: Any) -> Any:
        sql = str(statement)
        self.statements.append(sql)
        if "FROM agents" in sql:
            assert sql.startswith("SELECT agents.")
            assert "agents.id IN" in sql
            params = statement.compile().params
            requested: set[uuid.UUID] = set()
            for value in params.values():
                if isinstance(value, (set, list, tuple)):
                    requested.update(item for item in value if isinstance(item, uuid.UUID))
                elif isinstance(value, uuid.UUID):
                    requested.add(value)
            rows = [agent for agent in self.agents if getattr(agent, "id", None) in requested]
            return _GvResult(rows + self.extra_agent_rows)
        if "FROM pipelines" in sql and "owner_team_id" in sql:
            self.owner_queries += 1
            return _GvResult([self.owner_team] if self.owner_team is not None else [])
        return _GvResult([])


def _capture_team_scope(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    from contextlib import asynccontextmanager

    calls: list[tuple[Any, Any]] = []

    @asynccontextmanager
    async def fake_scope(session: Any, org_id: Any) -> Any:
        calls.append((session, org_id))
        yield

    monkeypatch.setattr("farna.db.crud.team_scope.team_blind_org_scope", fake_scope)
    return calls


async def test_graph_validator_validate_entrypoints_thread_binding_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.graph_validator import ValidationResult

    validator = GraphValidator()
    captured: dict[str, Any] = {}

    async def fake_validate_definition(graph_json: Any, session: Any, **kwargs: Any) -> Any:
        captured.clear()
        captured.update({"graph_json": graph_json, "session": session, **kwargs})
        return ValidationResult()

    monkeypatch.setattr(validator, "validate_definition", fake_validate_definition)
    pid = uuid.uuid4()
    snapshot = SimpleNamespace(
        graph_json={"nodes": []},
        connector_bindings_json=[],
        model_backend_pins_json=[],
        environment_profile_id=PROFILE_A,
        environment_profile_pins_json={"leaves": {}},
        pipeline_id=pid,
        organisation_id=ORG,
    )
    await validator.validate(snapshot, "session-sentinel")  # type: ignore[arg-type]
    assert not captured["connector_bindings"]
    assert not captured["model_backend_pins"]
    assert captured["environment_profile_id"] == PROFILE_A
    assert captured["environment_profile_pins_json"] == {"leaves": {}}
    assert captured["pipeline_id"] == pid
    assert captured["org_id"] == ORG

    missing = SimpleNamespace(
        graph_json={"nodes": []},
        connector_bindings_json=[],
        model_backend_pins_json=[],
        environment_profile_id=None,
    )
    await validator.validate(missing, "session-sentinel")  # type: ignore[arg-type]
    assert captured["environment_profile_pins_json"] is None
    assert captured["pipeline_id"] is None
    assert captured["org_id"] is None

    sync_noops = (
        "_check_hitl_review_descriptions",
        "_check_hitl_review_subject_paths",
        "_check_hitl_review_response_contracts",
        "_check_hitl_on_reject",
        "_check_topology",
        "_check_edges",
        "_check_ports",
        "_check_sandbox_agent_config",
        "_check_node_idempotent",
        "_check_failure_and_retry",
        "_check_parallel_run_context_writes",
        "_check_schema_compatibility",
        "_check_unknown_graph_fields",
        "_check_guardrail_caps",
        "_check_guardrail_correction_bindings",
    )
    async_noops = (
        "_check_schema_compatibility_deep",
        "_check_input_schema_compatibility",
        "_check_node_send_budget_bindings",
        "_check_connector_bindings",
        "_check_model_backends",
        "_check_composite_nodes",
        "_check_parameter_references",
    )
    definition_validator = GraphValidator()
    for name in sync_noops:
        monkeypatch.setattr(definition_validator, name, lambda *args, **kwargs: None)
    for name in async_noops:
        monkeypatch.setattr(definition_validator, name, AsyncMock())
    monkeypatch.setattr("farna.core.graph_validator._load_bound_sandbox_agent_commands", AsyncMock(return_value={}))
    team = uuid.uuid4()

    async def capture_definition(*args: Any, **kwargs: Any) -> None:
        captured.clear()
        captured.update(kwargs)

    monkeypatch.setattr(definition_validator, "_check_environment_capabilities", capture_definition)
    await definition_validator.validate_definition(
        {"nodes": []},
        "session-sentinel",  # type: ignore[arg-type]
        connector_bindings=[],
        model_backend_pins=[],
        environment_profile_id=PROFILE_A,
        environment_profile_pins_json={"leaves": {}},
        pipeline_id=pid,
        pipeline_owner_team_id=team,
        org_id=ORG,
    )
    assert captured["environment_profile_pins_json"] == {"leaves": {}}
    assert captured["pipeline_id"] == pid
    assert captured["pipeline_owner_team_id"] == team
    assert captured["org_id"] == ORG

    run_validator = GraphValidator()
    for name in ("_check_topology", "_check_sandbox_agent_config", "_check_node_idempotent", "_check_failure_and_retry", "_check_edges", "_check_ports", "_check_parallel_run_context_writes", "_check_unknown_graph_fields"):
        monkeypatch.setattr(run_validator, name, lambda *args, **kwargs: None)
    for name in ("_check_schema_compatibility_deep", "_check_input_schema_compatibility", "_check_node_send_budget_bindings", "_check_connector_bindings", "_check_model_backends", "_check_composite_nodes", "_check_parameter_references"):
        monkeypatch.setattr(run_validator, name, AsyncMock())

    async def capture_run(*args: Any, **kwargs: Any) -> None:
        captured.clear()
        captured.update(kwargs)

    monkeypatch.setattr(run_validator, "_check_environment_capabilities", capture_run)
    run_snapshot = SimpleNamespace(
        graph_json={"nodes": []},
        connector_bindings_json=[],
        model_backend_pins_json=[],
        environment_profile_id=PROFILE_A,
        environment_profile_pins_json={"leaves": {}},
        pipeline_id=pid,
        organisation_id=ORG,
    )
    await run_validator.validate_for_run(run_snapshot, {}, "session-sentinel")  # type: ignore[arg-type]
    assert captured["environment_profile_pins_json"] == {"leaves": {}}
    assert captured["pipeline_id"] == pid
    assert captured["org_id"] == ORG

    run_missing = SimpleNamespace(
        graph_json={"nodes": []},
        connector_bindings_json=[],
        model_backend_pins_json=[],
        environment_profile_id=None,
    )
    await run_validator.validate_for_run(run_missing, {}, "session-sentinel")  # type: ignore[arg-type]
    assert captured["environment_profile_pins_json"] is None
    assert captured["pipeline_id"] is None
    assert captured["org_id"] is None


def test_graph_validator_unknown_fields_and_sandbox_e2b_gate() -> None:
    from farna import settings as farna_settings
    from farna.core.graph_validator import ValidationResult

    result = ValidationResult()
    GraphValidator._check_unknown_graph_fields(
        {"nodes": [{"id": "leaf", "environment_profile_id": str(PROFILE_A)}], "edges": []},
        result,
    )
    assert result.is_valid

    bad_result = ValidationResult()
    GraphValidator._check_unknown_graph_fields(
        {"nodes": [{"id": "leaf", "XXenvironment_profile_idXX": str(PROFILE_A)}], "edges": []},
        bad_result,
    )
    assert any(issue.code == "GRAPH_UNKNOWN_NODE_FIELD" for issue in bad_result.issues)

    over = farna_settings.MAX_NODE_TIMEOUT_SECONDS + 100

    def sandbox_node(**overrides: Any) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": "leaf",
            "node_type": "sandbox_agent",
            "timeout_seconds": over,
            "template_id": "opencode",
            "agent_commands": ["echo hi"],
            "mode": "llm",
            "_resolved_model": "model-a",
        }
        node.update(overrides)
        return node

    cases = [
        (PROFILE_A, sandbox_node(), False),
        (None, sandbox_node(environment_profile_id=str(PROFILE_A)), False),
        (None, sandbox_node(_resolved_environment_profile_id=str(PROFILE_A)), False),
        (None, sandbox_node(), True),
    ]
    for env_profile_id, node, expected in cases:
        gate_result = ValidationResult()
        GraphValidator._check_sandbox_agent_config(
            {"nodes": [node]},
            gate_result,
            environment_profile_id=env_profile_id,
        )
        assert any(issue.code == "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" for issue in gate_result.issues) is expected


async def test_graph_validator_owner_lookup_filters_org_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_team_scope(monkeypatch)
    team_id = uuid.uuid4()
    pid = uuid.uuid4()
    session = _OwnerSqlSession(team_id)
    validator = GraphValidator()

    assert await validator._resolve_pipeline_owner_team(session, pid) == team_id  # type: ignore[arg-type]
    sql_only_id = session.statements[-1]
    assert "pipelines.id = :" in sql_only_id
    assert "organisation_id" not in sql_only_id
    assert "!=" not in sql_only_id
    assert not calls

    assert await validator._resolve_pipeline_owner_team(session, pid, org_id=ORG) == team_id  # type: ignore[arg-type]
    sql_org = session.statements[-1]
    assert "pipelines.id = :" in sql_org
    assert "pipelines.organisation_id = :" in sql_org
    assert "!=" not in sql_org
    assert calls[-1] == (session, ORG)


async def test_effective_environment_profiles_pin_and_binding_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    monkeypatch.setattr("farna.binding_snapshot.get_run_binding_snapshot", lambda: None)
    validator = GraphValidator()
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-a", required_environment_capabilities=["docker"])
    missing = uuid.uuid4()
    missing_default = uuid.uuid4()
    profile_a = _profile(PROFILE_A, capabilities_json=["docker"], max_node_seconds=50)
    profile_default = _profile(PROFILE_DEFAULT_ID, capabilities_json=[], max_node_seconds=50)
    session = _OwnerSqlSession(None, profiles={PROFILE_A: profile_a, PROFILE_DEFAULT_ID: profile_default}, agents=[agent])
    pins = {
        "leaves": {
            "bad": "not-a-dict",
            "null": {"effective_profile_id": None},
            "invalid": build_pin_entry(effective_profile_id="not-a-uuid", scope_source="node", profile_runtime_digest="d"),
            "missing-leaf": build_pin_entry(effective_profile_id=str(missing), scope_source="composite:outer", profile_runtime_digest="d"),
            "dup-a": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
            "dup-b": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
            "leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
        }
    }
    graph = {
        "nodes": [
            "junk",
            {"id": "leaf", "node_type": "sandbox_agent", "agent_id": str(agent_id), "timeout_seconds": 100},
            {"id": "missing-leaf", "node_type": "composite"},
        ]
    }
    result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_DEFAULT_ID,
        graph,
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json=pins,
    )
    not_found = [issue for issue in result.issues if issue.code == "ENV_PROFILE_NOT_FOUND"]
    assert {issue.node_id for issue in not_found} == {"missing-leaf", "invalid"}
    missing_issue = next(issue for issue in not_found if issue.node_id == "missing-leaf")
    assert missing_issue.message == f"EnvironmentProfile {missing} not found for node 'missing-leaf' (scope composite:outer)"
    invalid_issue = next(issue for issue in not_found if issue.node_id == "invalid")
    assert invalid_issue.message == "EnvironmentProfile not-a-uuid not found for node 'invalid' (scope node)"
    timeout_issue = next(issue for issue in result.issues if issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP")
    assert timeout_issue.node_id == "leaf"

    default_missing_result = ValidationResult()
    await validator._check_environment_capabilities(
        missing_default,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        session,  # type: ignore[arg-type]
        default_missing_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d")}},
    )
    default_issue = next(issue for issue in default_missing_result.issues if issue.code == "ENV_PROFILE_NOT_FOUND")
    assert default_issue.node_id is None
    assert default_issue.message == f"EnvironmentProfile {missing_default} not found"

    wall_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_WALL,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        session,  # type: ignore[arg-type]
        wall_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_WALL), scope_source="node", profile_runtime_digest="d")}},
    )
    # Profile not in session, so add it and re-run to exercise the wall-clock branch.
    wall_profile = _profile(PROFILE_WALL, capabilities_json=["docker"], max_node_seconds=2000)
    session.profiles[PROFILE_WALL] = wall_profile
    wall_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_WALL,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        session,  # type: ignore[arg-type]
        wall_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_WALL), scope_source="node", profile_runtime_digest="d")}},
    )
    wall_issues = [issue for issue in wall_result.issues if issue.code == "ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING"]
    assert len(wall_issues) == 2
    assert {issue.node_id for issue in wall_issues} == {"leaf", None}
    expected_wall_message = f"Environment profile {PROFILE_WALL} max_node_seconds=2000 exceeds the run transport ceiling of 1000s"
    assert all(issue.message == expected_wall_message for issue in wall_issues)

    at_cap_session = _OwnerSqlSession(
        None,
        profiles={PROFILE_CAP: _profile(PROFILE_CAP, capabilities_json=["docker"], max_node_seconds=1000)},
    )
    at_cap_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_CAP,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        at_cap_session,  # type: ignore[arg-type]
        at_cap_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_CAP), scope_source="node", profile_runtime_digest="d")}},
    )
    assert not any(issue.code == "ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING" for issue in at_cap_result.issues)

    malformed_leaves_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": []},
        session,  # type: ignore[arg-type]
        malformed_leaves_result,
        environment_profile_pins_json={"leaves": ["not", "a", "dict"]},
    )
    assert malformed_leaves_result.is_valid

    profile_bound = _profile(PROFILE_B, capabilities_json=[], max_node_seconds=50)
    profile_comp = _profile(PROFILE_C, capabilities_json=[], max_node_seconds=50)
    bind_session = _OwnerSqlSession(
        None,
        profiles={PROFILE_A: _profile(PROFILE_A, capabilities_json=["docker"], max_node_seconds=None), PROFILE_B: profile_bound, PROFILE_C: profile_comp, PROFILE_DEFAULT_ID: profile_default},
        agents=[agent],
    )
    missing_bound = uuid.uuid4()
    graph2 = {
        "nodes": [
            "junk",
            {"id": "wrong", "node_type": "agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "wrong2", "node_type": "manual", "environment_profile_id": str(PROFILE_A)},
            {"node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "comp", "node_type": "composite", "environment_profile_id": str(PROFILE_C), "agent_id": str(agent_id), "timeout_seconds": 100},
            {"id": "leaf-missing", "node_type": "sandbox_agent", "environment_profile_id": str(missing_bound)},
            {"id": "bound", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_B), "agent_id": str(agent_id), "timeout_seconds": 300},
            {"id": "unbound", "node_type": "sandbox_agent", "agent_id": str(agent_id), "timeout_seconds": 100},
            {"id": "manual", "node_type": "manual", "agent_id": str(agent_id), "timeout_seconds": 100},
        ]
    }
    bind_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_DEFAULT_ID,
        graph2,
        bind_session,  # type: ignore[arg-type]
        bind_result,
    )
    invalid_issues = [issue for issue in bind_result.issues if issue.code == "NODE_ENV_PROFILE_INVALID"]
    assert {issue.node_id for issue in invalid_issues} == {"wrong", "wrong2", "None"}
    wrong_issue = next(issue for issue in invalid_issues if issue.node_id == "wrong")
    assert wrong_issue.message == "Node 'wrong' declares environment_profile_id, which is only allowed on sandbox_agent and composite nodes"
    missing_bound_issue = next(issue for issue in bind_result.issues if issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "leaf-missing")
    assert missing_bound_issue.message == f"EnvironmentProfile {missing_bound} not found for node 'leaf-missing' (scope node)"
    assert not any(issue.node_id == "comp" for issue in bind_result.issues)
    assert not any(issue.node_id == "manual" for issue in bind_result.issues)
    bound_cap_issues = [issue for issue in bind_result.issues if issue.code == "ENV_MISSING_CAPABILITIES" and issue.node_id == "bound"]
    assert len(bound_cap_issues) == 1
    default_cap_issues = [issue for issue in bind_result.issues if issue.code == "ENV_MISSING_CAPABILITIES" and issue.node_id is None]
    assert len(default_cap_issues) == 1
    unbound_timeout = [issue for issue in bind_result.issues if issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP" and issue.node_id == "unbound"]
    assert len(unbound_timeout) == 1
    bound_timeout = [issue for issue in bind_result.issues if issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP" and issue.node_id == "bound"]
    assert len(bound_timeout) == 1


class _TeamLikeVisibility:
    def __bool__(self) -> bool:
        return True

    def __eq__(self, other: object) -> bool:
        return other == "team"

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)


async def test_effective_environment_profiles_frozen_team_and_agent_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    validator = GraphValidator()

    profile_frozen_id = uuid.uuid4()
    missing_frozen = uuid.uuid4()
    frozen = SimpleNamespace(id=profile_frozen_id, capabilities_json=["docker"], max_node_seconds=None, visibility="org", owner_team_id=None)
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", lambda slot: frozen)
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    try:
        frozen_session = _OwnerSqlSession(None, profiles={})
        frozen_pins = {
            "leaves": {
                "frozen-leaf": build_pin_entry(effective_profile_id=str(profile_frozen_id), scope_source="node", profile_runtime_digest="d"),
                "invalid-leaf": build_pin_entry(effective_profile_id="not-a-uuid", scope_source="node", profile_runtime_digest="d"),
                "missing-leaf": build_pin_entry(effective_profile_id=str(missing_frozen), scope_source="composite:outer", profile_runtime_digest="d"),
            }
        }
        frozen_graph = {
            "nodes": [
                {"id": "frozen-leaf", "node_type": "sandbox_agent"},
                {"id": "invalid-leaf", "node_type": "sandbox_agent"},
                {"id": "missing-leaf", "node_type": "composite"},
            ]
        }
        frozen_result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            frozen_graph,
            frozen_session,  # type: ignore[arg-type]
            frozen_result,
            environment_profile_pins_json=frozen_pins,
        )
        not_found_nodes = {issue.node_id for issue in frozen_result.issues if issue.code == "ENV_PROFILE_NOT_FOUND"}
        assert not_found_nodes == {"invalid-leaf", "missing-leaf"}
    finally:
        clear_run_binding_snapshot()

    # Frozen profile with an explicit None id must not claim the literal "None" profile key.
    frozen_none_id = SimpleNamespace(id=None, capabilities_json=[], max_node_seconds=None, visibility="org", owner_team_id=None)
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", lambda slot: frozen_none_id)
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    try:
        none_result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            {"nodes": [{"id": "None", "node_type": "sandbox_agent"}]},
            _OwnerSqlSession(None, profiles={}),  # type: ignore[arg-type]
            none_result,
            environment_profile_pins_json={"leaves": {"None": build_pin_entry(effective_profile_id="None", scope_source="node", profile_runtime_digest="d")}},
        )
        none_issue = next(issue for issue in none_result.issues if issue.code == "ENV_PROFILE_NOT_FOUND")
        assert none_issue.node_id == "None"
    finally:
        clear_run_binding_snapshot()

    # Frozen profile with no id attribute must be skipped, not crash getattr.
    frozen_no_id = SimpleNamespace(name="no-id", capabilities_json=[], max_node_seconds=None, visibility="org", owner_team_id=None)
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", lambda slot: frozen_no_id)
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    try:
        missing_after = uuid.uuid4()
        no_id_result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
            _OwnerSqlSession(None, profiles={}),  # type: ignore[arg-type]
            no_id_result,
            environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(missing_after), scope_source="node", profile_runtime_digest="d")}},
        )
        assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "leaf" for issue in no_id_result.issues)
    finally:
        clear_run_binding_snapshot()

    # An active snapshot tuple without the execution-environment slot must not call the frozen helper at all.
    called_slots: list[Any] = []

    def _raise_on_frozen(slot: Any) -> Any:
        called_slots.append(slot)
        raise AssertionError("frozen_environment_profile must not be called without an execution slot")

    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", _raise_on_frozen)
    set_run_binding_snapshot((), run_id=uuid.uuid4())
    try:
        no_slot_profile = _profile(PROFILE_B, capabilities_json=["docker"], max_node_seconds=None)
        no_slot_result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
            _OwnerSqlSession(None, profiles={PROFILE_B: no_slot_profile}),  # type: ignore[arg-type]
            no_slot_result,
            environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d")}},
        )
        assert not called_slots
        assert no_slot_result.is_valid
    finally:
        clear_run_binding_snapshot()

    clear_run_binding_snapshot()
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", lambda slot: None)

    # A missing first target must not stop later targets from being judged.
    break_profile = _profile(PROFILE_B, capabilities_json=["docker"], max_node_seconds=50)
    break_missing = uuid.uuid4()
    break_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "missing", "node_type": "composite"}, {"id": "leaf", "node_type": "sandbox_agent", "timeout_seconds": 100}]},
        _OwnerSqlSession(None, profiles={PROFILE_B: break_profile}),  # type: ignore[arg-type]
        break_result,
        environment_profile_pins_json={
            "leaves": {
                "missing": build_pin_entry(effective_profile_id=str(break_missing), scope_source="node", profile_runtime_digest="d"),
                "leaf": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d"),
            }
        },
    )
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "missing" for issue in break_result.issues)
    assert any(issue.code == "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP" and issue.node_id == "leaf" for issue in break_result.issues)

    # Team-visibility branch matrix.
    calls = _capture_team_scope(monkeypatch)
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    profile_team = _profile(PROFILE_T, visibility="team", owner_team_id=team_a, capabilities_json=["docker"], max_node_seconds=None)
    team_session = _OwnerSqlSession(team_b, profiles={PROFILE_T: profile_team})
    team_pins = {"leaves": {"node-leaf": build_pin_entry(effective_profile_id=str(PROFILE_T), scope_source="composite:outer", profile_runtime_digest="d")}}
    team_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_T,
        {"nodes": [{"id": "node-leaf", "node_type": "sandbox_agent"}]},
        team_session,  # type: ignore[arg-type]
        team_result,
        environment_profile_pins_json=team_pins,
        org_id=ORG,
    )
    team_issues = [issue for issue in team_result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH"]
    assert len(team_issues) == 2
    node_team_issue = next(issue for issue in team_issues if issue.node_id == "node-leaf")
    assert node_team_issue.message == (f"Environment profile {PROFILE_T} for node 'node-leaf' (scope composite:outer) is team-private and not owned by this pipeline's owner team")
    default_team_issue = next(issue for issue in team_issues if issue.node_id is None)
    assert default_team_issue.message == (f"Environment profile {PROFILE_T} for pipeline default (scope pipeline_default) is team-private and not owned by this pipeline's owner team")
    assert calls
    assert all(call == (team_session, ORG) for call in calls)

    # No-pins default-target scope_source comes from the binding branch too.
    org_profile = _profile(PROFILE_A, capabilities_json=["docker"], max_node_seconds=None)
    no_pins_team_session = _OwnerSqlSession(team_b, profiles={PROFILE_T: profile_team, PROFILE_A: org_profile})
    no_pins_team_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_T,
        {"nodes": [{"id": "bound", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)}]},
        no_pins_team_session,  # type: ignore[arg-type]
        no_pins_team_result,
        org_id=ORG,
    )
    no_pins_default_team = next(issue for issue in no_pins_team_result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" and issue.node_id is None)
    assert no_pins_default_team.message == (f"Environment profile {PROFILE_T} for pipeline default (scope pipeline_default) is team-private and not owned by this pipeline's owner team")

    # Explicit pipeline_owner_team_id that matches must not be discarded.
    owner_match_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "node-leaf", "node_type": "sandbox_agent"}]},
        team_session,  # type: ignore[arg-type]
        owner_match_result,
        environment_profile_pins_json=team_pins,
        pipeline_owner_team_id=team_a,
    )
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in owner_match_result.issues)

    # A supplied owner team must short-circuit pipeline owner resolution even when a pipeline_id exists.
    short_circuit_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "node-leaf", "node_type": "sandbox_agent"}]},
        team_session,  # type: ignore[arg-type]
        short_circuit_result,
        environment_profile_pins_json=team_pins,
        pipeline_owner_team_id=team_a,
        pipeline_id=uuid.uuid4(),
    )
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in short_circuit_result.issues)

    # Pipeline owner resolution happens once per validation, using the caller's org.
    calls.clear()
    resolve_session = _OwnerSqlSession(team_b, profiles={PROFILE_T: profile_team})
    resolve_pins = {
        "leaves": {
            "leaf1": build_pin_entry(effective_profile_id=str(PROFILE_T), scope_source="node", profile_runtime_digest="d"),
            "leaf2": build_pin_entry(effective_profile_id=str(PROFILE_T), scope_source="node", profile_runtime_digest="d"),
        }
    }
    resolve_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf1", "node_type": "sandbox_agent"}, {"id": "leaf2", "node_type": "sandbox_agent"}]},
        resolve_session,  # type: ignore[arg-type]
        resolve_result,
        environment_profile_pins_json=resolve_pins,
        pipeline_id=uuid.uuid4(),
        org_id=ORG,
    )
    assert resolve_session.owner_queries == 1
    assert len([issue for issue in resolve_result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH"]) == 2
    assert calls
    assert all(call == (resolve_session, ORG) for call in calls)

    # Missing visibility defaults to org; a non-str equal-to-team visibility is not team-private.
    no_visibility_id = uuid.uuid4()
    no_visibility = SimpleNamespace(id=no_visibility_id, capabilities_json=["docker"], max_node_seconds=None, owner_team_id=None)
    no_visibility_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        _OwnerSqlSession(team_b, profiles={no_visibility_id: no_visibility}),  # type: ignore[arg-type]
        no_visibility_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(no_visibility_id), scope_source="node", profile_runtime_digest="d")}},
    )
    assert no_visibility_result.is_valid

    team_like_id = uuid.uuid4()
    team_like = _profile(team_like_id, visibility=_TeamLikeVisibility(), owner_team_id=None, capabilities_json=["docker"], max_node_seconds=None)
    team_like_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        _OwnerSqlSession(team_b, profiles={team_like_id: team_like}),  # type: ignore[arg-type]
        team_like_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(team_like_id), scope_source="node", profile_runtime_digest="d")}},
    )
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in team_like_result.issues)

    # Profile capability list handling: truthy list keeps capabilities, missing attr defaults cleanly.
    capped_id = uuid.uuid4()
    capped_profile = _profile(capped_id, capabilities_json=["docker"], max_node_seconds=None)
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-a", required_environment_capabilities=["docker"])
    capped_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent", "agent_id": str(agent_id)}]},
        _OwnerSqlSession(None, profiles={capped_id: capped_profile}, agents=[agent]),  # type: ignore[arg-type]
        capped_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(capped_id), scope_source="node", profile_runtime_digest="d")}},
    )
    assert not any(issue.code == "ENV_MISSING_CAPABILITIES" for issue in capped_result.issues)

    no_caps_id = uuid.uuid4()
    no_caps_profile = SimpleNamespace(id=no_caps_id, max_node_seconds=None, visibility="org", owner_team_id=None)
    no_caps_agent_id = uuid.uuid4()
    no_caps_agent = SimpleNamespace(id=no_caps_agent_id, name="agent-b", required_environment_capabilities=[])
    no_caps_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent", "agent_id": str(no_caps_agent_id)}]},
        _OwnerSqlSession(None, profiles={no_caps_id: no_caps_profile}, agents=[no_caps_agent]),  # type: ignore[arg-type]
        no_caps_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(no_caps_id), scope_source="node", profile_runtime_digest="d")}},
    )
    assert no_caps_result.is_valid

    no_max_id = uuid.uuid4()
    no_max_profile = SimpleNamespace(id=no_max_id, capabilities_json=["docker"], visibility="org", owner_team_id=None)
    no_max_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        _OwnerSqlSession(None, profiles={no_max_id: no_max_profile}),  # type: ignore[arg-type]
        no_max_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(no_max_id), scope_source="node", profile_runtime_digest="d")}},
    )
    assert no_max_result.is_valid

    # Default target agent loop: invalid first agent does not break later agents; duplicate agents are deduped.
    plain_id = uuid.uuid4()
    plain_profile = _profile(plain_id, capabilities_json=[], max_node_seconds=None)
    org_profile_id = PROFILE_A
    org_profile = _profile(org_profile_id, capabilities_json=["docker"], max_node_seconds=None)
    gate_agent_id = uuid.uuid4()
    gate_agent = SimpleNamespace(id=gate_agent_id, name="gate-agent", required_environment_capabilities=["docker"])
    gate_session = _OwnerSqlSession(
        None,
        profiles={plain_id: plain_profile, org_profile_id: org_profile},
        agents=[gate_agent],
        extra_agent_rows=[SimpleNamespace(name="no-id-row")],
    )
    invalid_then_valid = ValidationResult()
    await validator._check_environment_capabilities(
        plain_id,
        {
            "nodes": [
                {"id": "bound", "node_type": "sandbox_agent", "environment_profile_id": str(org_profile_id)},
                {"id": "bad-agent", "node_type": "sandbox_agent", "agent_id": "not-a-uuid"},
                {"id": "good-agent", "node_type": "sandbox_agent", "agent_id": str(gate_agent_id)},
            ]
        },
        gate_session,  # type: ignore[arg-type]
        invalid_then_valid,
    )
    cap_issues = [issue for issue in invalid_then_valid.issues if issue.code == "ENV_MISSING_CAPABILITIES"]
    assert len(cap_issues) == 1
    assert cap_issues[0].node_id is None

    duplicate_result = ValidationResult()
    await validator._check_environment_capabilities(
        plain_id,
        {
            "nodes": [
                {"id": "bound", "node_type": "sandbox_agent", "environment_profile_id": str(org_profile_id)},
                {"id": "good-agent", "node_type": "sandbox_agent", "agent_id": str(gate_agent_id)},
                {"id": "good-agent-2", "node_type": "sandbox_agent", "agent_id": str(gate_agent_id)},
            ]
        },
        gate_session,  # type: ignore[arg-type]
        duplicate_result,
    )
    duplicate_caps = [issue for issue in duplicate_result.issues if issue.code == "ENV_MISSING_CAPABILITIES"]
    assert len(duplicate_caps) == 1
    assert duplicate_caps[0].node_id is None


async def test_legacy_single_environment_profile_branches_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    calls = _capture_team_scope(monkeypatch)
    validator = GraphValidator()
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    profile_team = _profile(PROFILE_T, visibility="team", owner_team_id=team_a, capabilities_json=["docker"], max_node_seconds=50)

    mismatch_result = ValidationResult()
    scope_session = _OwnerSqlSession(team_b, profiles={PROFILE_T: profile_team})
    await validator._check_environment_capabilities(
        PROFILE_T,
        {"nodes": []},
        scope_session,  # type: ignore[arg-type]
        mismatch_result,
        pipeline_id=uuid.uuid4(),
        org_id=ORG,
    )
    mismatch_issue = next(issue for issue in mismatch_result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH")
    assert mismatch_issue.message == (f"Environment profile {PROFILE_T} (pipeline default) is team-private and not owned by this pipeline's owner team")
    assert calls
    assert all(call == (scope_session, ORG) for call in calls)

    # Matching explicit owner team prevents resolution and mismatch.
    owner_match_result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_T,
        {"nodes": []},
        _OwnerSqlSession(team_b, profiles={PROFILE_T: profile_team}),  # type: ignore[arg-type]
        owner_match_result,
        pipeline_owner_team_id=team_a,
        pipeline_id=uuid.uuid4(),
    )
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in owner_match_result.issues)

    no_visibility_id = uuid.uuid4()
    no_visibility = SimpleNamespace(id=no_visibility_id, capabilities_json=["docker"], max_node_seconds=50, owner_team_id=None)
    no_visibility_result = ValidationResult()
    await validator._check_environment_capabilities(
        no_visibility_id,
        {"nodes": []},
        _OwnerSqlSession(team_b, profiles={no_visibility_id: no_visibility}),  # type: ignore[arg-type]
        no_visibility_result,
    )
    assert no_visibility_result.is_valid

    team_like_id = uuid.uuid4()
    team_like = _profile(team_like_id, visibility=_TeamLikeVisibility(), owner_team_id=None, capabilities_json=["docker"], max_node_seconds=50)
    team_like_result = ValidationResult()
    await validator._check_environment_capabilities(
        team_like_id,
        {"nodes": []},
        _OwnerSqlSession(team_b, profiles={team_like_id: team_like}),  # type: ignore[arg-type]
        team_like_result,
    )
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in team_like_result.issues)


async def test_graph_validator_environment_capabilities_normalises_missing_or_invalid_nodes() -> None:
    from farna.core.graph_validator import ValidationResult

    validator = GraphValidator()
    for graph_json in (None, {"nodes": "not-a-list"}, {"nodes": []}):
        result = ValidationResult()
        await validator._check_environment_capabilities(
            None,
            graph_json,  # type: ignore[arg-type]
            _GvSession(),  # type: ignore[arg-type]
            result,
        )
        assert result.is_valid


async def test_graph_validator_node_bindings_use_exact_node_id_key() -> None:
    from farna.core.graph_validator import ValidationResult

    missing = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": "leaf",
                "node_type": "sandbox_agent",
                "environment_profile_id": str(missing),
            }
        ]
    }
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        _GvSession(),  # type: ignore[arg-type]
        result,
    )
    issue = next(issue for issue in result.issues if issue.code == "ENV_PROFILE_NOT_FOUND")
    assert issue.node_id == "leaf"
    assert "for node 'leaf'" in issue.message


async def test_graph_validator_effective_profiles_pin_leaves_non_dict_is_empty() -> None:
    from farna.core.graph_validator import ValidationResult

    result = ValidationResult()
    await GraphValidator()._check_effective_environment_profiles(
        environment_profile_id=None,
        nodes=[],
        pins={"leaves": ["not-a-dict"]},
        session=_GvSession(),  # type: ignore[arg-type]
        result=result,
        pipeline_id=None,
        pipeline_owner_team_id=None,
    )
    assert result.is_valid


async def test_graph_validator_composite_node_missing_profile_names_composite_scope() -> None:
    from farna.core.graph_validator import ValidationResult

    missing = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": "comp-node",
                "node_type": "composite",
                "environment_profile_id": str(missing),
            }
        ]
    }
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        _GvSession(),  # type: ignore[arg-type]
        result,
    )
    issue = next(issue for issue in result.issues if issue.code == "ENV_PROFILE_NOT_FOUND")
    assert issue.node_id == "comp-node"
    assert "(scope composite:comp-node)" in issue.message


async def test_graph_validator_pin_scope_fallback_names_node_for_missing_and_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    validator = GraphValidator()
    missing = uuid.uuid4()
    missing_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        _GvSession(),  # type: ignore[arg-type]
        missing_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(missing), scope_source=None, profile_runtime_digest="d")}},
    )
    missing_issue = next(issue for issue in missing_result.issues if issue.code == "ENV_PROFILE_NOT_FOUND")
    assert "(scope node)" in missing_issue.message

    team_owner = uuid.uuid4()
    other_team = uuid.uuid4()
    profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_owner, capabilities_json=["docker"], max_node_seconds=50)
    mismatch_result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        {"nodes": [{"id": "leaf", "node_type": "sandbox_agent"}]},
        _GvSession(profiles={PROFILE_A: profile}),  # type: ignore[arg-type]
        mismatch_result,
        environment_profile_pins_json={"leaves": {"leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source=None, profile_runtime_digest="d")}},
        pipeline_owner_team_id=other_team,
    )
    mismatch_issue = next(issue for issue in mismatch_result.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH")
    assert "(scope node)" in mismatch_issue.message


async def test_graph_validator_effective_profiles_continue_after_frozen_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    frozen = SimpleNamespace(id=PROFILE_A, capabilities_json=["docker"], max_node_seconds=50, visibility="org", owner_team_id=None)
    monkeypatch.setattr("farna.binding_snapshot.get_run_binding_snapshot", lambda: object())
    monkeypatch.setattr("farna.binding_snapshot.snapshot_by_slot", lambda _snapshots: {"execution_environment": object()})
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", lambda _slot: frozen)
    profile_b = _profile(PROFILE_B, capabilities_json=["docker"], max_node_seconds=50)
    session = _OwnerSqlSession(None, profiles={PROFILE_B: profile_b})
    pins = {
        "leaves": {
            "frozen-leaf": build_pin_entry(effective_profile_id=str(PROFILE_A), scope_source="node", profile_runtime_digest="d"),
            "later-leaf": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d"),
        }
    }
    graph = {
        "nodes": [
            {"id": "frozen-leaf", "node_type": "sandbox_agent"},
            {"id": "later-leaf", "node_type": "sandbox_agent"},
        ]
    }
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,  # type: ignore[arg-type]
        result,
        environment_profile_pins_json=pins,
    )
    assert result.is_valid


async def test_graph_validator_collects_capabilities_after_missing_target() -> None:
    from farna.core.graph_validator import ValidationResult

    missing = uuid.uuid4()
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(id=agent_id, name="agent-gpu", required_environment_capabilities=["gpu"])
    profile_b = _profile(PROFILE_B, capabilities_json=[], max_node_seconds=50)
    pins = {
        "leaves": {
            "missing-leaf": build_pin_entry(effective_profile_id=str(missing), scope_source="node", profile_runtime_digest="d"),
            "good-leaf": build_pin_entry(effective_profile_id=str(PROFILE_B), scope_source="node", profile_runtime_digest="d"),
        }
    }
    graph = {
        "nodes": [
            {"id": "missing-leaf", "node_type": "sandbox_agent"},
            {"id": "good-leaf", "node_type": "sandbox_agent", "agent_id": str(agent_id)},
        ]
    }
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        _GvSession(profiles={PROFILE_B: profile_b}, agents=[agent]),  # type: ignore[arg-type]
        result,
        environment_profile_pins_json=pins,
    )
    assert any(issue.code == "ENV_PROFILE_NOT_FOUND" and issue.node_id == "missing-leaf" for issue in result.issues)
    assert any(issue.code == "ENV_MISSING_CAPABILITIES" and issue.node_id == "good-leaf" for issue in result.issues)


async def test_graph_validator_owner_resolution_uses_org_and_caches_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    team_owner = uuid.uuid4()
    pid = uuid.uuid4()
    profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_owner, capabilities_json=["docker"], max_node_seconds=50)
    graph = {
        "nodes": [
            {"id": "leaf-1", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
            {"id": "leaf-2", "node_type": "sandbox_agent", "environment_profile_id": str(PROFILE_A)},
        ]
    }

    validator = GraphValidator()
    org_calls: list[Any] = []

    async def _resolve_with_owner(session: Any, pipeline_id: Any, *, org_id: Any = None) -> Any:
        org_calls.append(org_id)
        return team_owner

    monkeypatch.setattr(validator, "_resolve_pipeline_owner_team", _resolve_with_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        graph,
        _GvSession(profiles={PROFILE_A: profile}),  # type: ignore[arg-type]
        result,
        pipeline_id=pid,
        org_id=ORG,
    )
    assert org_calls == [ORG]
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result.issues)

    lookup_calls: list[int] = []

    async def _resolve_none(session: Any, pipeline_id: Any, *, org_id: Any = None) -> Any:
        lookup_calls.append(1)
        return None

    monkeypatch.setattr(validator, "_resolve_pipeline_owner_team", _resolve_none)
    result_none = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        graph,
        _GvSession(profiles={PROFILE_A: profile}),  # type: ignore[arg-type]
        result_none,
        pipeline_id=pid,
        org_id=ORG,
    )
    mismatch_count = sum(1 for issue in result_none.issues if issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH")
    assert mismatch_count == 2
    assert lookup_calls == [1]

    # An explicit owner match or a missing pipeline id skips resolution.
    monkeypatch.setattr(validator, "_resolve_pipeline_owner_team", _resolve_with_owner)
    org_calls.clear()
    result_explicit = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        graph,
        _GvSession(profiles={PROFILE_A: profile}),  # type: ignore[arg-type]
        result_explicit,
        pipeline_owner_team_id=team_owner,
        pipeline_id=pid,
    )
    assert not org_calls
    assert not any(issue.code == "ENVIRONMENT_PROFILE_TEAM_MISMATCH" for issue in result_explicit.issues)
    result_no_pipeline = ValidationResult()
    await validator._check_environment_capabilities(
        None,
        graph,
        _GvSession(profiles={PROFILE_A: profile}),  # type: ignore[arg-type]
        result_no_pipeline,
    )
    assert not org_calls


async def test_legacy_single_environment_profile_uses_team_blind_scope_and_org_owner_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.graph_validator import ValidationResult

    monkeypatch.setattr("farna.core.graph_validator.settings.get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    monkeypatch.setattr("farna.binding_snapshot.get_run_binding_snapshot", lambda: None)
    calls = _capture_team_scope(monkeypatch)
    team_owner = uuid.uuid4()
    pid = uuid.uuid4()
    profile = _profile(PROFILE_A, visibility="team", owner_team_id=team_owner, capabilities_json=["docker"], max_node_seconds=50)
    session = _OwnerSqlSession(None, profiles={PROFILE_A: profile})
    validator = GraphValidator()
    owner_calls: list[Any] = []

    async def _resolve_owner(s: Any, pipeline_id: Any, *, org_id: Any = None) -> Any:
        owner_calls.append(org_id)
        return team_owner

    monkeypatch.setattr(validator, "_resolve_pipeline_owner_team", _resolve_owner)
    result = ValidationResult()
    await validator._check_environment_capabilities(
        PROFILE_A,
        {"nodes": []},
        session,  # type: ignore[arg-type]
        result,
        pipeline_id=pid,
        org_id=ORG,
    )
    assert result.is_valid
    assert calls == [(session, ORG)]
    assert owner_calls == [ORG]
