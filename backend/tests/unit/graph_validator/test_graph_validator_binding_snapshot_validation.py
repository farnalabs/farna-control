"""Mutation-focused tests for snapshot-aware GraphValidator checks."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterator, Mapping
from types import SimpleNamespace
from typing import Any

from farna import settings
from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot
from farna.core.graph_validator import GraphValidator, ValidationResult
from farna.db.models.agent import Agent
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _CheckingSession:
    def __init__(self, rows: list[Any], *, entity: type[Any], expected_ids: tuple[uuid.UUID, ...]) -> None:
        self.rows = rows
        self.entity = entity
        self.expected_ids = [str(value).replace("-", "") for value in expected_ids]

    async def execute(self, statement: Any) -> _Rows:
        assert statement is not None
        description = statement.column_descriptions
        assert description
        assert description[0].get("entity") is self.entity
        sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower().replace("-", "")
        for value in self.expected_ids:
            assert value.lower() in sql
        return _Rows(self.rows)


class _EnvSession:
    def __init__(
        self,
        *,
        profile: Any,
        profile_id: uuid.UUID,
        agent_rows: list[Any],
        agent_ids: tuple[uuid.UUID, ...] = (),
    ) -> None:
        self.profile = profile
        self.profile_id = profile_id
        self.agent_rows = agent_rows
        self.agent_ids = agent_ids

    async def get(self, model: Any, ident: Any) -> Any:
        assert model is EnvironmentProfile
        assert ident == self.profile_id
        return self.profile

    async def execute(self, statement: Any) -> _Rows:
        assert statement is not None
        description = statement.column_descriptions
        assert description
        assert description[0].get("entity") is Agent
        sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower().replace("-", "")
        for value in self.agent_ids:
            assert str(value).replace("-", "").lower() in sql
        return _Rows(self.agent_rows)


class _NonDictMapping(Mapping[str, Any]):
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class _PresentDefaultDict(dict[str, Any]):
    def get(self, key: Any, default: Any = None) -> Any:
        if key == "present" and key not in self:
            return default if default is not None else True
        return super().get(key, default)


def _backend(backend_id: uuid.UUID, *, name: str, status: str = "active", error: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=backend_id, name=name, status=status, last_health_check_error=error)


def _profile(
    profile_id: uuid.UUID,
    *,
    name: str = "Snap Profile",
    capabilities: list[str] | None = None,
    max_node_seconds: int | None = 1800,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id,
        organisation_id=uuid.uuid4(),
        name=name,
        provider_type="e2b",
        image_ref="python:3.12-slim",
        capabilities_json=capabilities if capabilities is not None else ["docker"],
        config_json={},
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=max_node_seconds,
        visibility="org",
        owner_team_id=None,
        status="active",
    )


def _replace_slot(snapshots: tuple[Any, ...], slot_name: str, **changes: Any) -> tuple[Any, ...]:
    return tuple(dataclasses.replace(snapshot, **changes) if snapshot.slot == slot_name else snapshot for snapshot in snapshots)


async def test_live_model_backends_report_every_error_with_exact_detail() -> None:
    missing = uuid.uuid4()
    inactive = uuid.uuid4()
    unhealthy = uuid.uuid4()
    pins = [
        {"node_id": "invalid", "model_backend_id": "not-a-uuid"},
        {"model_backend_id": str(missing)},
        {"node_id": "missing-node", "model_backend_id": str(missing)},
        {"node_id": "inactive-node", "model_backend_id": str(inactive)},
        {"node_id": "unhealthy-node", "model_backend_id": str(unhealthy)},
    ]
    rows = [
        _backend(inactive, name="Inactive", status="disabled"),
        _backend(unhealthy, name="Unhealthy", error="refused"),
    ]
    session = _CheckingSession(rows, entity=ModelBackend, expected_ids=(missing, inactive, unhealthy))
    result = ValidationResult()
    clear_run_binding_snapshot()
    await GraphValidator()._check_model_backends(pins, session, result)
    assert [(issue.code, issue.message, issue.node_id) for issue in result.issues] == [
        ("MODEL_BACKEND_NOT_FOUND", f"Model backend {missing} not found", None),
        ("MODEL_BACKEND_NOT_FOUND", f"Model backend {missing} not found", "missing-node"),
        ("MODEL_BACKEND_INACTIVE", f"Model backend {inactive} ('Inactive') has status 'disabled'", "inactive-node"),
        ("MODEL_BACKEND_UNHEALTHY", f"Model backend 'Unhealthy' (id={unhealthy}) is unhealthy: refused", "unhealthy-node"),
    ]


async def test_frozen_model_backends_report_every_error_with_exact_detail() -> None:
    frozen_missing = uuid.uuid4()
    live_missing = uuid.uuid4()
    inactive = uuid.uuid4()
    unhealthy = uuid.uuid4()
    lookup = {
        str(live_missing): {"provider": "custom", "model_id": "m", "default_params": {}, "fallback_backend_ids": None},
        str(inactive): {"provider": "custom", "model_id": "m", "default_params": {}, "fallback_backend_ids": None},
        str(unhealthy): {"provider": "custom", "model_id": "m", "default_params": {}, "fallback_backend_ids": None},
    }
    snapshots = build_slot_snapshots(model_backend_lookup=lookup, extra_model_backend_ids=tuple(lookup))
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        pins = [
            {"node_id": "invalid", "model_backend_id": "not-a-uuid"},
            {"node_id": "frozen-missing", "model_backend_id": str(frozen_missing)},
            {"node_id": "live-missing-node", "model_backend_id": str(live_missing)},
            {"node_id": "inactive-node", "model_backend_id": str(inactive)},
            {"node_id": "unhealthy-node", "model_backend_id": str(unhealthy)},
        ]
        session = _CheckingSession(
            [
                _backend(inactive, name="Inactive", status="disabled"),
                _backend(unhealthy, name="Unhealthy", error="refused"),
            ],
            entity=ModelBackend,
            expected_ids=(frozen_missing, live_missing, inactive, unhealthy),
        )
        result = ValidationResult()
        await GraphValidator()._check_model_backends(pins, session, result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message, issue.node_id) for issue in result.issues] == [
        ("MODEL_BACKEND_NOT_FOUND", f"Model backend {frozen_missing} not found", "frozen-missing"),
        ("MODEL_BACKEND_NOT_FOUND", f"Model backend {live_missing} not found", "live-missing-node"),
        ("MODEL_BACKEND_INACTIVE", f"Model backend {inactive} ('Inactive') has status 'disabled'", "inactive-node"),
        ("MODEL_BACKEND_UNHEALTHY", f"Model backend 'Unhealthy' (id={unhealthy}) is unhealthy: refused", "unhealthy-node"),
    ]


async def test_frozen_model_slot_absent_does_not_call_frozen_helper(monkeypatch: Any) -> None:
    backend_id = uuid.uuid4()
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("frozen_model_backends must not be called for an absent model slot")

    monkeypatch.setattr("farna.binding_snapshot.snapshot_by_slot", lambda snapshots: {})
    monkeypatch.setattr("farna.binding_snapshot.frozen_model_backends", _boom)
    try:
        result = ValidationResult()
        session = _CheckingSession([], entity=ModelBackend, expected_ids=(backend_id,))
        await GraphValidator()._check_model_backends([{"model_backend_id": str(backend_id)}], session, result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.node_id) for issue in result.issues] == [("MODEL_BACKEND_NOT_FOUND", None)]


async def test_frozen_model_without_parsed_ids_keeps_empty_live_lookup(monkeypatch: Any) -> None:
    backend_id = uuid.uuid4()
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    monkeypatch.setattr("farna.core.graph_validator.try_parse_uuids", lambda raw_ids: ([], []))
    monkeypatch.setattr("farna.core.graph_validator.try_parse_uuid", lambda raw: backend_id)
    monkeypatch.setattr("farna.binding_snapshot.frozen_model_backends", lambda slot: {str(backend_id): {"name": "Backend"}})
    try:
        result = ValidationResult()
        session = _CheckingSession([], entity=ModelBackend, expected_ids=())
        await GraphValidator()._check_model_backends([{"model_backend_id": "raw"}], session, result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message) for issue in result.issues] == [("MODEL_BACKEND_NOT_FOUND", f"Model backend {backend_id} not found")]


async def test_frozen_environment_slot_absent_does_not_call_frozen_helper(monkeypatch: Any) -> None:
    profile_id = uuid.uuid4()
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("frozen_environment_profile must not be called for an absent environment slot")

    monkeypatch.setattr("farna.binding_snapshot.snapshot_by_slot", lambda snapshots: {})
    monkeypatch.setattr("farna.binding_snapshot.frozen_environment_profile", _boom)
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, {"nodes": []}, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message, issue.node_id) for issue in result.issues] == [("ENV_PROFILE_NOT_FOUND", f"EnvironmentProfile {profile_id} not found", None)]


async def test_frozen_environment_missing_profile_reports_exact_error(monkeypatch: Any) -> None:
    profile_id = uuid.uuid4()
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    set_run_binding_snapshot(build_slot_snapshots(), run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, {"nodes": []}, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message) for issue in result.issues] == [("ENV_PROFILE_NOT_FOUND", f"EnvironmentProfile {profile_id} not found")]


async def test_frozen_environment_agents_skip_absent_and_only_report_present_missing(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    profile_id = uuid.uuid4()
    present_missing = uuid.uuid4()
    present_false = uuid.uuid4()
    absent_present_key = uuid.uuid4()
    default_get = uuid.uuid4()
    unknown_agent = uuid.uuid4()
    profile = _profile(profile_id, name="Snap Profile", max_node_seconds=1000)
    entries = [
        {"agent_id": str(present_missing), "present": True, "name": "Missing Agent", "required_environment_capabilities": ["gpu"]},
        {"agent_id": str(present_false), "present": False, "name": "Absent Agent", "required_environment_capabilities": ["gpu"]},
        {"agent_id": str(absent_present_key), "name": "No Present Key", "required_environment_capabilities": ["gpu"]},
    ]
    snapshots = build_slot_snapshots(graph_json={"nodes": []}, environment_profile=profile, conformance_agents=tuple(entries))
    env_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    binding_config = dict(env_slot.binding_config)
    binding_config["conformance_agents"] = [
        *entries,
        _PresentDefaultDict({"agent_id": str(default_get), "name": "Default Get", "required_environment_capabilities": ["gpu"]}),
    ]
    snapshots = _replace_slot(snapshots, "execution_environment", binding_config=binding_config)
    graph = {
        "nodes": [
            {"id": "no-agent"},
            {"id": "unknown-agent", "agent_id": str(unknown_agent)},
            {"id": "present-missing", "agent_id": str(present_missing)},
            {"id": "present-false", "agent_id": str(present_false)},
            {"id": "no-present-key", "agent_id": str(absent_present_key)},
            {"id": "default-get", "agent_id": str(default_get)},
        ]
    }
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, graph, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message) for issue in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            "Agent 'Missing Agent' requires capabilities ['gpu'] not declared by EnvironmentProfile 'Snap Profile'",
        )
    ]


async def test_frozen_environment_non_dict_binding_config_and_entries_are_ignored(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    profile_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    profile = _profile(profile_id, max_node_seconds=1000)
    snapshots = build_slot_snapshots(
        environment_profile=profile,
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "present": True,
                "name": "Agent",
                "required_environment_capabilities": ["gpu"],
            },
        ),
    )
    env_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    graph = {"nodes": [{"id": "a", "agent_id": str(agent_id)}]}
    mapping_snapshots = _replace_slot(snapshots, "execution_environment", binding_config=_NonDictMapping(dict(env_slot.binding_config)))
    set_run_binding_snapshot(mapping_snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, graph, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert result.is_valid

    binding_config = dict(env_slot.binding_config)
    binding_config["conformance_agents"] = ["not-a-dict", *list(env_slot.binding_config.get("conformance_agents", []))]
    list_snapshots = _replace_slot(snapshots, "execution_environment", binding_config=binding_config)
    set_run_binding_snapshot(list_snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, graph, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert [issue.code for issue in result.issues] == ["ENV_MISSING_CAPABILITIES"]


async def test_frozen_environment_missing_nodes_key_and_none_max_seconds(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    profile_id = uuid.uuid4()
    profile = _profile(profile_id, max_node_seconds=None)
    snapshots = build_slot_snapshots(environment_profile=profile)
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile_id, {}, _EnvSession(profile=None, profile_id=profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert result.is_valid


async def test_frozen_environment_wall_clock_boundary_and_exceeds(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    boundary_profile_id = uuid.uuid4()
    boundary = build_slot_snapshots(environment_profile=_profile(boundary_profile_id, max_node_seconds=1000))
    set_run_binding_snapshot(boundary, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(boundary_profile_id, {"nodes": []}, _EnvSession(profile=None, profile_id=boundary_profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert result.is_valid

    exceeds_profile_id = uuid.uuid4()
    exceeds = build_slot_snapshots(environment_profile=_profile(exceeds_profile_id, max_node_seconds=1001))
    graph = {"nodes": [{"id": "sb-1", "node_type": "sandbox_agent", "timeout_seconds": 1200}]}
    set_run_binding_snapshot(exceeds, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(exceeds_profile_id, graph, _EnvSession(profile=None, profile_id=exceeds_profile_id, agent_rows=[]), result)
    finally:
        clear_run_binding_snapshot()
    assert [(issue.code, issue.message, issue.node_id) for issue in result.issues] == [
        (
            "ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING",
            f"Environment profile {exceeds_profile_id} max_node_seconds=1001 exceeds the run transport ceiling of 1000s",
            None,
        ),
        (
            "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP",
            "Sandbox agent node 'sb-1' timeout_seconds 1200 exceeds the selected environment profile capability max_node_seconds=1000",
            "sb-1",
        ),
    ]


async def test_live_environment_profile_missing_and_node_defaults(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    clear_run_binding_snapshot()
    for graph in ({"nodes": []}, {}):
        profile_id = uuid.uuid4()
        result = ValidationResult()
        session = _EnvSession(profile=None, profile_id=profile_id, agent_rows=[])
        await GraphValidator()._check_environment_capabilities(profile_id, graph, session, result)
        assert [(issue.code, issue.message) for issue in result.issues] == [("ENV_PROFILE_NOT_FOUND", f"EnvironmentProfile {profile_id} not found")]
    profile_id = uuid.uuid4()
    result = ValidationResult()
    session = _EnvSession(profile=_profile(profile_id, max_node_seconds=1000), profile_id=profile_id, agent_rows=[])
    await GraphValidator()._check_environment_capabilities(profile_id, {}, session, result)
    assert result.is_valid


async def test_live_environment_agent_query_and_wall_clock_boundary(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    clear_run_binding_snapshot()
    profile_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    profile = _profile(profile_id, name="Live Profile", max_node_seconds=1000)
    agent = SimpleNamespace(id=agent_id, name="Live Agent", required_environment_capabilities=["gpu"])
    graph = {"nodes": [{"id": "a", "agent_id": str(agent_id)}]}
    result = ValidationResult()
    session = _EnvSession(profile=profile, profile_id=profile_id, agent_rows=[agent], agent_ids=(agent_id,))
    await GraphValidator()._check_environment_capabilities(profile_id, graph, session, result)
    assert [(issue.code, issue.message) for issue in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            "Agent 'Live Agent' requires capabilities ['gpu'] not declared by EnvironmentProfile 'Live Profile'",
        )
    ]


async def test_live_environment_exceeds_reports_exact_ceiling_error(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(saq_run_timeout=1000))
    clear_run_binding_snapshot()
    profile_id = uuid.uuid4()
    profile = _profile(profile_id, max_node_seconds=2000)
    result = ValidationResult()
    session = _EnvSession(profile=profile, profile_id=profile_id, agent_rows=[])
    await GraphValidator()._check_environment_capabilities(profile_id, {"nodes": []}, session, result)
    assert [(issue.code, issue.message) for issue in result.issues] == [
        (
            "ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING",
            f"Environment profile {profile_id} max_node_seconds=2000 exceeds the run transport ceiling of 1000s",
        )
    ]


def test_profile_wall_clock_capability_handles_empty_graph_and_names_sandbox_node() -> None:
    profile = SimpleNamespace(max_node_seconds=1000)
    empty = ValidationResult()
    GraphValidator._check_profile_wall_clock_capability(profile, {}, empty, transport_cap=1000)
    assert empty.is_valid

    graph = {
        "nodes": [
            {"id": "plain", "node_type": "agent"},
            {"id": "sb-1", "node_type": "sandbox_agent", "timeout_seconds": 1200},
        ]
    }
    result = ValidationResult()
    GraphValidator._check_profile_wall_clock_capability(profile, graph, result, transport_cap=1000)
    assert [(issue.code, issue.message, issue.node_id) for issue in result.issues] == [
        (
            "SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP",
            "Sandbox agent node 'sb-1' timeout_seconds 1200 exceeds the selected environment profile capability max_node_seconds=1000",
            "sb-1",
        )
    ]
