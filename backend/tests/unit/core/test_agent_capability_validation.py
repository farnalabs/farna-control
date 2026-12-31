"""FAR-3520 - harness, model-class and capability validation contracts."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from farna.core.agent_composition import AgentIdentity, AgentVersionInput
from farna.core.agent_resolution import preview_agent_version, resolve_agent_version
from farna.core.agent_validation import (
    PROFILE_CAPABILITY_INVALID,
    AgentVersionValidationError,
    required_capabilities_for_pin_entry,
    required_capabilities_for_version,
    resolve_model_class_model_id,
    validate_agent_version_for_publish,
    validate_capability_tokens,
    validate_harness_target,
    validate_profile_capability_tokens,
)
from farna.core.environment_profile_pinning import AgentVersionBindingError
from farna.core.graph_validator import GraphValidator, ValidationResult
from farna.core.model_class_registry import ModelClassResolutionError
from farna.db.bundled_runner_template import build_bundled_runner_profile_values
from farna.db.crud.pipeline_snapshot import (
    _build_agent_pin_entries,
    _build_environment_profile_pins,
    _materialize_agent_fields,
    _resolve_model_classes_for_snapshot,
    _SnapshotSource,
    _validate_agent_version_for_node,
)
from farna.db.models.snapshot_agent_pin import (
    AGENT_VERSION_CAPABILITY_INVALID,
    AGENT_VERSION_CAPABILITY_MISMATCH,
    AGENT_VERSION_HARNESS_UNSUPPORTED,
    AGENT_VERSION_KIND_MISMATCH,
    AGENT_VERSION_MODEL_CLASS_MISMATCH,
    AGENT_VERSION_MODEL_CLASS_MISSING,
    AGENT_VERSION_MODEL_CLASS_UNRESOLVED,
    build_agent_pins_summary,
)

ORG = uuid.uuid4()
NODE_A = "11111111-1111-4111-8111-111111111111"
NODE_B = "22222222-2222-4222-8222-222222222222"
VERSION_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _VersionSession:
    def __init__(self, versions: list[Any]) -> None:
        self.versions = versions

    async def execute(self, _statement: Any) -> _Rows:
        return _Rows(self.versions)


def _registry(tmp_path: Any, classes: dict[str, Any] | None = None) -> str:
    path = tmp_path / "model-management.json"
    payload = classes if classes is not None else {"classes": {"builder": {"model": "gpt-4o-mini"}}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _version(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": VERSION_ID,
        "organisation_id": ORG,
        "agent_id": AGENT_ID,
        "version_no": 1,
        "status": "published",
        "kind": "harness",
        "parent_version_id": None,
        "harness": "opencodev1",
        "model_class": "builder",
        "required_environment_capabilities": ["harness:opencodev1"],
        "resolved_json": {"requiredEnvironmentCapabilities": ["harness:opencodev1"]},
        "token_budget": None,
        "prompt_template": None,
        "model_backend_id": None,
        "agent_commands": None,
        "parameter_schema_id": None,
        "schema_profile": None,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "resolved_digest": "a" * 64,
        "bundle_digest": "b" * 64,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _node(node_id: str = NODE_A, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": node_id,
        "node_type": "sandbox_agent",
        "agent_version_id": str(VERSION_ID),
        "agent_commands": ["opencode run"],
    }
    base.update(overrides)
    return base


def _profile(profile_id: uuid.UUID, *, name: str = "profile", capabilities: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id,
        name=name,
        capabilities_json=capabilities if capabilities is not None else ["harness:opencodev1"],
        max_node_seconds=3300,
        visibility="org",
        owner_team_id=None,
    )


def _pipeline(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": ORG,
        "environment_profile_id": None,
        "owner_team_id": None,
        "name": "pipeline",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _input_version(**overrides: Any) -> AgentVersionInput:
    base = AgentVersionInput(
        id="11111111-1111-4111-8111-111111111111",
        agent_id="agent-1",
        organisation_id="org-1",
        version_no=1,
        status="published",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        required_environment_capabilities=("harness:opencodev1",),
    )
    return replace(base, **overrides)


def _identity(agent_version_id: str = "11111111-1111-4111-8111-111111111111") -> AgentIdentity:
    return AgentIdentity(
        agent_id="agent-1",
        agent_version_id=agent_version_id,
        persona_id="builder",
        display_name="Builder",
        purpose="Builds changes.",
    )


def test_publish_helper_validates_harness_model_class_and_merged_capabilities(tmp_path: Any) -> None:
    registry_path = _registry(tmp_path)
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    result = validate_agent_version_for_publish(version, registry_path=registry_path)
    assert result.kind == "harness"
    assert result.harness == "opencodev1"
    assert result.model_class == "builder"
    assert result.resolved_model_id == "gpt-4o-mini"
    assert result.required_environment_capabilities == ("harness:opencodev1", "gpu")
    assert result.required_profile_capabilities == ("harness:opencodev1", "gpu")


def test_publish_helper_uses_resolved_harness_and_model_class_for_inherited_child(tmp_path: Any) -> None:
    registry_path = _registry(tmp_path)
    child = _version(
        harness=None,
        model_class=None,
        resolved_json={
            "harness": "opencodev1",
            "model": {"modelClass": "builder", "modelId": "gpt-4o-mini"},
            "requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"],
        },
    )
    result = validate_agent_version_for_publish(child, registry_path=registry_path)
    assert result.harness == "opencodev1"
    assert result.model_class == "builder"
    assert result.resolved_model_id == "gpt-4o-mini"
    assert result.required_profile_capabilities == ("harness:opencodev1", "gpu")

    conflicting = _version(
        model_class="reviewer",
        resolved_json={"harness": "opencodev1", "model": {"modelClass": "builder", "modelId": "gpt-4o-mini"}},
    )
    with pytest.raises(AgentVersionValidationError) as conflict_exc:
        validate_agent_version_for_publish(conflicting, registry_path=registry_path)
    assert conflict_exc.value.code == AGENT_VERSION_MODEL_CLASS_MISMATCH

    conflicting_harness = _version(
        harness="opencode",
        resolved_json={"harness": "opencodev1", "model": {"modelClass": "builder", "modelId": "gpt-4o-mini"}},
    )
    with pytest.raises(AgentVersionValidationError) as harness_conflict_exc:
        validate_agent_version_for_publish(conflicting_harness, registry_path=registry_path)
    assert harness_conflict_exc.value.code == AGENT_VERSION_HARNESS_UNSUPPORTED


def test_publish_helper_can_validate_shape_without_resolving_model() -> None:
    version = _version()
    result = validate_agent_version_for_publish(version, registry_path="", resolve_model_class=False)
    assert result.resolved_model_id is None
    assert result.harness == "opencodev1"
    assert result.model_class == "builder"


def test_publish_helper_uses_column_capability_fallback_and_inline_kind(tmp_path: Any) -> None:
    registry_path = _registry(tmp_path)
    harness = validate_agent_version_for_publish(
        _version(resolved_json=None, required_environment_capabilities=["gpu"]),
        registry_path=registry_path,
    )
    assert harness.required_environment_capabilities == ("gpu",)
    assert harness.required_profile_capabilities == ("gpu", "harness:opencodev1")

    inline = validate_agent_version_for_publish(
        _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=["gpu"], resolved_json=None),
        registry_path=registry_path,
    )
    assert inline.harness is None
    assert inline.model_class is None
    assert inline.resolved_model_id is None
    assert inline.required_profile_capabilities == ("gpu",)

    empty_inline = validate_agent_version_for_publish(
        _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=None, resolved_json=None),
        registry_path=registry_path,
    )
    assert not empty_inline.required_environment_capabilities
    string_cap_inline = validate_agent_version_for_publish(
        _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities="gpu", resolved_json=None),
        registry_path=registry_path,
    )
    assert string_cap_inline.required_environment_capabilities == ("gpu",)
    non_list_resolved = validate_agent_version_for_publish(
        _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=["gpu"], resolved_json={"requiredEnvironmentCapabilities": "bad"}),
        registry_path=registry_path,
    )
    assert non_list_resolved.required_environment_capabilities == ("gpu",)


def test_publish_helper_rejects_missing_unsupported_and_malformed_fields(tmp_path: Any) -> None:
    registry_path = _registry(tmp_path)
    cases = [
        ({"kind": "unknown"}, AGENT_VERSION_KIND_MISMATCH),
        ({"harness": None}, AGENT_VERSION_HARNESS_UNSUPPORTED),
        ({"harness": "unsupported"}, AGENT_VERSION_HARNESS_UNSUPPORTED),
        ({"model_class": None}, AGENT_VERSION_MODEL_CLASS_MISSING),
        ({"model_class": "Bad Class"}, AGENT_VERSION_MODEL_CLASS_UNRESOLVED),
        ({"model_class": "unknown-class"}, AGENT_VERSION_MODEL_CLASS_UNRESOLVED),
        ({"required_environment_capabilities": ["bad capability"], "resolved_json": None}, AGENT_VERSION_CAPABILITY_INVALID),
    ]
    for overrides, expected_code in cases:
        with pytest.raises(AgentVersionValidationError) as exc_info:
            validate_agent_version_for_publish(_version(**overrides), registry_path=registry_path)
        assert exc_info.value.code == expected_code
        assert exc_info.value.error_code == expected_code

    inline_cases = [
        {"kind": "inline_llm", "harness": "opencodev1", "model_class": None},
        {"kind": "inline_llm", "harness": None, "model_class": "builder"},
    ]
    for overrides in inline_cases:
        with pytest.raises(AgentVersionValidationError) as exc_info:
            validate_agent_version_for_publish(_version(**overrides), registry_path=registry_path)
        assert exc_info.value.code == AGENT_VERSION_KIND_MISMATCH


def test_publish_helper_fails_closed_without_registry(tmp_path: Any) -> None:
    with pytest.raises(AgentVersionValidationError) as exc_info:
        validate_agent_version_for_publish(_version(), registry_path="")
    assert exc_info.value.code == AGENT_VERSION_MODEL_CLASS_UNRESOLVED
    assert "could not be resolved" in exc_info.value.detail
    assert resolve_model_class_model_id("builder", registry_path=_registry(tmp_path)) == "gpt-4o-mini"

    with pytest.raises(AgentVersionValidationError) as missing_model_exc:
        resolve_model_class_model_id(None, registry_path="")
    assert missing_model_exc.value.code == AGENT_VERSION_MODEL_CLASS_MISSING


def test_validate_harness_target_and_capability_tokens() -> None:
    assert validate_harness_target("opencodev1") == "opencodev1"
    with pytest.raises(AgentVersionValidationError) as blank_exc:
        validate_harness_target("   ")
    assert blank_exc.value.code == AGENT_VERSION_HARNESS_UNSUPPORTED
    with pytest.raises(AgentVersionValidationError) as unsupported_exc:
        validate_harness_target("other")
    assert unsupported_exc.value.code == AGENT_VERSION_HARNESS_UNSUPPORTED
    assert unsupported_exc.value.detail.count("opencodev1") == 1
    assert validate_capability_tokens(["harness:opencodev1", "gpu"]) == ("harness:opencodev1", "gpu")
    with pytest.raises(AgentVersionValidationError) as cap_exc:
        validate_capability_tokens(["bad token"])
    assert cap_exc.value.code == AGENT_VERSION_CAPABILITY_INVALID


def test_profile_capability_tokens_accept_harness_bootstrapper_and_reject_unknown_harness() -> None:
    tokens = validate_profile_capability_tokens(["harness:opencodev1", "bootstrapper:farna-bootstrapper", "docker"])
    assert tokens == ("harness:opencodev1", "bootstrapper:farna-bootstrapper", "docker")
    with pytest.raises(AgentVersionValidationError) as unsupported_exc:
        validate_profile_capability_tokens(["harness:other"])
    assert unsupported_exc.value.code == PROFILE_CAPABILITY_INVALID
    with pytest.raises(AgentVersionValidationError) as malformed_exc:
        validate_profile_capability_tokens(["bad capability"])
    assert malformed_exc.value.code == PROFILE_CAPABILITY_INVALID


def test_required_capability_helpers_merge_resolved_and_harness_tokens() -> None:
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    assert required_capabilities_for_version(version) == ["harness:opencodev1", "gpu"]
    assert required_capabilities_for_version(_version(required_environment_capabilities=["gpu"], resolved_json=None)) == ["gpu", "harness:opencodev1"]
    entry = {"kind": "harness", "harness": "opencodev1", "capabilities": ["harness:opencodev1", "gpu"]}
    assert required_capabilities_for_pin_entry(entry) == ["harness:opencodev1", "gpu"]
    missing_token_entry = {"kind": "harness", "harness": "opencodev1", "capabilities": ["gpu"]}
    assert required_capabilities_for_pin_entry(missing_token_entry) == ["gpu", "harness:opencodev1"]


async def test_graph_validator_live_version_rejects_unresolved_model_and_unsupported_harness(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path, {"classes": {}}))
    cases = [
        (_version(model_class="missing-class"), AGENT_VERSION_MODEL_CLASS_UNRESOLVED),
        (_version(harness="other"), AGENT_VERSION_HARNESS_UNSUPPORTED),
        (_version(required_environment_capabilities=["bad capability"], resolved_json=None), AGENT_VERSION_CAPABILITY_INVALID),
        (_version(), AGENT_VERSION_MODEL_CLASS_MISMATCH),
    ]
    nodes = [
        _node(),
        _node(),
        _node(),
        _node(model_class="reviewer"),
    ]
    for (version, expected_code), node in zip(cases, nodes, strict=True):
        result = ValidationResult()
        await GraphValidator()._check_agent_version_pins(
            {"nodes": [node], "edges": []},
            _VersionSession([version]),
            result,
        )
        assert expected_code in {issue.code for issue in result.issues}


async def test_graph_validator_snapshot_pin_requires_harness_model_and_resolved_id() -> None:
    pins = build_agent_pins_summary(
        {
            NODE_A: {
                "node_id": NODE_A,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": None,
                "model_id": None,
                "capabilities": ["harness:opencodev1"],
            }
        }
    )
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([]),
        result,
        agent_pins_json=pins,
    )
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            AGENT_VERSION_MODEL_CLASS_MISSING,
            f"Node '{NODE_A}' snapshot agent pin for harness version '{VERSION_ID}' has no model class",
            NODE_A,
        ),
        (
            AGENT_VERSION_MODEL_CLASS_UNRESOLVED,
            f"Node '{NODE_A}' snapshot agent pin for harness version '{VERSION_ID}' has no resolved model id",
            NODE_A,
        ),
    ]

    unsupported = build_agent_pins_summary(
        {
            NODE_A: {
                "node_id": NODE_A,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "other",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["harness:opencodev1"],
            }
        }
    )
    unsupported_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([]),
        unsupported_result,
        agent_pins_json=unsupported,
    )
    assert [(i.code, i.message, i.node_id) for i in unsupported_result.issues] == [
        (
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"Node '{NODE_A}' snapshot agent pin harness target 'other' is not supported (supported: claudecode, opencode, opencodev1)",
            NODE_A,
        )
    ]

    bad_caps = build_agent_pins_summary(
        {
            NODE_A: {
                "node_id": NODE_A,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["bad capability"],
            }
        }
    )
    bad_caps_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([]),
        bad_caps_result,
        agent_pins_json=bad_caps,
    )
    assert [(i.code, i.message, i.node_id) for i in bad_caps_result.issues] == [
        (
            AGENT_VERSION_CAPABILITY_INVALID,
            f"Node '{NODE_A}' snapshot agent pin required capability 'bad capability' is not a bounded capability token",
            NODE_A,
        )
    ]


async def test_graph_validator_live_harness_validation_uses_version_fields(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    resolved_bad_caps = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["bad capability"]},
    )
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([resolved_bad_caps]),
        result,
    )
    assert [(issue.code, issue.node_id) for issue in result.issues] == [(AGENT_VERSION_CAPABILITY_INVALID, NODE_A)]

    column_bad_caps = _version(
        required_environment_capabilities=["bad capability"],
        resolved_json=None,
    )
    column_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([column_bad_caps]),
        column_result,
    )
    assert [(issue.code, issue.node_id) for issue in column_result.issues] == [(AGENT_VERSION_CAPABILITY_INVALID, NODE_A)]

    non_dict_mapping = _version(
        resolved_json=MappingProxyType(
            {
                "harness": "other",
                "model": {"modelClass": "reviewer"},
                "requiredEnvironmentCapabilities": ["harness:opencodev1"],
            }
        ),
    )
    mapping_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([non_dict_mapping]),
        mapping_result,
    )
    assert mapping_result.is_valid


async def test_mint_validates_per_node_effective_profile_capability_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    good_profile_id = uuid.uuid4()
    bad_profile_id = uuid.uuid4()
    good_profile = _profile(good_profile_id, name="good-profile", capabilities=["harness:opencodev1"])
    bad_profile = _profile(bad_profile_id, name="bad-profile", capabilities=["docker"])
    pipeline = _pipeline(environment_profile_id=None)
    node_a = _node(NODE_A, _resolved_environment_profile_id=str(good_profile_id))
    node_b = _node(NODE_B, _resolved_environment_profile_id=str(bad_profile_id))
    version = _version()
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "farna.db.crud.pipeline_snapshot._load_profiles_for_pins",
        AsyncMock(return_value={str(good_profile_id): good_profile, str(bad_profile_id): bad_profile}),
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(
            _VersionSession([]),
            pipeline,
            [node_a, node_b],
            agent_version_by_node={NODE_A: version, NODE_B: version},
        )
    assert exc_info.value.error_code == AGENT_VERSION_HARNESS_UNSUPPORTED
    assert NODE_B in str(exc_info.value)
    assert "bad-profile" in str(exc_info.value)


async def test_graph_validator_per_node_pins_use_their_own_effective_profile() -> None:
    good_profile_id = uuid.uuid4()
    bad_profile_id = uuid.uuid4()
    profiles = {
        good_profile_id: _profile(good_profile_id, name="good-profile", capabilities=["harness:opencodev1"]),
        bad_profile_id: _profile(bad_profile_id, name="bad-profile", capabilities=["docker"]),
    }

    class _ProfileSession:
        async def get(self, _model: Any, ident: Any) -> Any:
            return profiles.get(ident)

    env_pins = {
        "schemaVersion": 1,
        "leaves": {
            NODE_A: {"effective_profile_id": str(good_profile_id), "scope_source": "node", "profile_runtime_digest": "a" * 64},
            NODE_B: {"effective_profile_id": str(bad_profile_id), "scope_source": "node", "profile_runtime_digest": "b" * 64},
        },
    }
    agent_pins = build_agent_pins_summary(
        {
            NODE_A: {
                "node_id": NODE_A,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["harness:opencodev1"],
            },
            NODE_B: {
                "node_id": NODE_B,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["harness:opencodev1"],
            },
        }
    )
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        {"nodes": [_node(NODE_A), _node(NODE_B)], "edges": []},
        _ProfileSession(),
        result,
        environment_profile_pins_json=env_pins,
        agent_pins_json=agent_pins,
    )
    capability_issues = [issue for issue in result.issues if issue.code == "ENV_MISSING_CAPABILITIES"]
    assert len(capability_issues) == 1
    assert capability_issues[0].node_id == NODE_B
    assert "bad-profile" in capability_issues[0].message


async def test_mint_accepts_inherited_capabilities_when_profile_advertises_all(monkeypatch: pytest.MonkeyPatch) -> None:
    profile_id = uuid.uuid4()
    profile = _profile(profile_id, name="inclusive-profile", capabilities=["harness:opencodev1", "gpu"])
    pipeline = _pipeline(environment_profile_id=profile_id)
    node = _node(_resolved_environment_profile_id=str(profile_id))
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile_id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    pins = await _build_environment_profile_pins(
        _VersionSession([]),
        pipeline,
        [node],
        agent_version_by_node={NODE_A: version},
    )
    assert pins is not None
    assert pins["leaves"][NODE_A]["effective_profile_id"] == str(profile_id)


async def test_mint_capability_mismatch_names_node_and_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    profile_id = uuid.uuid4()
    profile = _profile(profile_id, name="no-gpu-profile", capabilities=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile_id)
    node = _node(_resolved_environment_profile_id=str(profile_id))
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile_id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(_VersionSession([]), pipeline, [node], agent_version_by_node={NODE_A: version})
    assert exc_info.value.error_code == AGENT_VERSION_CAPABILITY_MISMATCH
    assert NODE_A in str(exc_info.value)
    assert "no-gpu-profile" in str(exc_info.value)


def test_validate_agent_version_for_node_rejects_unsupported_harness_and_malformed_model_class(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    with pytest.raises(AgentVersionBindingError) as harness_exc:
        _validate_agent_version_for_node(_node(), _version(harness="other"))
    assert harness_exc.value.error_code == AGENT_VERSION_HARNESS_UNSUPPORTED
    with pytest.raises(AgentVersionBindingError) as model_exc:
        _validate_agent_version_for_node(_node(), _version(model_class="Bad Class"))
    assert model_exc.value.error_code == AGENT_VERSION_MODEL_CLASS_UNRESOLVED


async def test_graph_save_binding_rejects_unresolved_model_class(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_resolution import validate_node_agent_version_bindings
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path, {"classes": {}}))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(
            _VersionSession([_version(model_class="missing-class")]),
            [_node()],
            ORG,
        )
    assert exc_info.value.error_code == AGENT_VERSION_MODEL_CLASS_UNRESOLVED
    assert NODE_A in str(exc_info.value)
    assert "missing-class" in str(exc_info.value)

    with pytest.raises(AgentVersionBindingError) as conflict_exc:
        await validate_node_agent_version_bindings(
            _VersionSession([_version()]),
            [_node(model_class="reviewer")],
            ORG,
        )
    assert conflict_exc.value.error_code == AGENT_VERSION_MODEL_CLASS_MISMATCH


async def test_validate_for_run_blocks_harness_profile_capability_mismatch() -> None:
    from datetime import UTC, datetime

    from tests.unit.graph_validator._helpers import snapshot as snapshot_stub

    bad_profile = _profile(uuid.uuid4(), name="dispatch-profile", capabilities=["docker"])
    graph = {
        "nodes": [
            {
                "id": NODE_A,
                "node_type": "sandbox_agent",
                "template_id": "opencode",
                "agent_version_id": str(VERSION_ID),
                "agent_commands": ["opencode run"],
                "agent_prompt": "do work",
                "model_class": "builder",
                "_resolved_agent_version_id": str(VERSION_ID),
            }
        ],
        "edges": [],
    }
    snap = snapshot_stub(graph, created_at=datetime(2027, 1, 1, tzinfo=UTC), environment_profile_id=None)
    snap.agent_pins_json = build_agent_pins_summary(
        {
            NODE_A: {
                "node_id": NODE_A,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["harness:opencodev1"],
            }
        }
    )
    snap.environment_profile_pins_json = {
        "schemaVersion": 1,
        "leaves": {
            NODE_A: {"effective_profile_id": str(bad_profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64},
        },
    }
    session = AsyncMock()
    session.get = AsyncMock(return_value=bad_profile)
    result = await GraphValidator().validate_for_run(snap, {}, session)
    assert not result.is_valid
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in result.issues}
    assert any(issue.node_id == NODE_A for issue in result.issues)


def test_snapshot_mint_model_class_resolution_uses_adr037_for_versioned_node(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    registry_path = _registry(tmp_path, {"classes": {"builder": {"model": "gpt-4o-mini"}}})
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(model_class_registry_path=registry_path))
    version = _version(model_class="builder")
    node = _node(model_class="builder")
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE_A: version},
    )
    _resolve_model_classes_for_snapshot(source, version_kind="run")
    assert node["_resolved_model"] == "gpt-4o-mini"
    assert node["_model_origin"] == "node_model_class"

    bad_version = _version(model_class="unknown-class")
    bad_node = _node(model_class="unknown-class")
    bad_source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[bad_node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[bad_version],
        agent_version_by_node={NODE_A: bad_version},
    )
    with pytest.raises(ModelClassResolutionError) as exc_info:
        _resolve_model_classes_for_snapshot(bad_source, version_kind="run")
    assert NODE_A in str(exc_info.value.detail)


def test_resolution_entry_validates_before_building_artifacts(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    from farna.core import agent_resolution as resolution_mod

    build_calls: list[str] = []

    def _unexpected_build(*_args: Any, **_kwargs: Any) -> Any:
        build_calls.append("build")
        raise AssertionError("artifact build ran for an invalid version definition")

    monkeypatch.setattr(resolution_mod, "build_resolved_model_with_digest", _unexpected_build)
    monkeypatch.setattr(resolution_mod, "build_runner_bundle", _unexpected_build)
    cases = [
        (_input_version(harness="unsupported"), AGENT_VERSION_HARNESS_UNSUPPORTED),
        (_input_version(model_class="missing-class"), AGENT_VERSION_MODEL_CLASS_UNRESOLVED),
        (_input_version(model_class="Bad Class"), AGENT_VERSION_MODEL_CLASS_UNRESOLVED),
        (_input_version(model_class=None), AGENT_VERSION_MODEL_CLASS_MISSING),
        (_input_version(required_environment_capabilities=("bad capability",)), AGENT_VERSION_CAPABILITY_INVALID),
    ]
    for version, expected_code in cases:
        with pytest.raises(AgentVersionValidationError) as exc_info:
            resolve_agent_version(version, {}, snippets={}, identity=_identity(), resolved_model_id="gpt-4o-mini")
        assert exc_info.value.code == expected_code
    with pytest.raises(AgentVersionValidationError) as preview_exc:
        preview_agent_version(_input_version(harness="unsupported"), {}, snippets={}, identity=_identity(), resolved_model_id="gpt-4o-mini")
    assert preview_exc.value.code == AGENT_VERSION_HARNESS_UNSUPPORTED
    assert not build_calls


def test_resolution_entry_accepts_inherited_harness_model_class_and_capabilities(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    parent = _input_version(
        id="parent-version",
        required_environment_capabilities=("harness:opencodev1",),
    )
    child = _input_version(
        id="child-version",
        parent_version_id="parent-version",
        harness=None,
        model_class=None,
        required_environment_capabilities=("gpu",),
    )
    result = resolve_agent_version(child, {"parent-version": parent}, snippets={}, identity=_identity("child-version"), resolved_model_id="gpt-4o-mini")
    assert result.resolved_json["harness"] == "opencodev1"
    assert result.resolved_json["model"]["modelClass"] == "builder"
    assert result.resolved_json["model"]["modelId"] == "gpt-4o-mini"
    assert result.resolved_json["requiredEnvironmentCapabilities"] == ["gpu", "harness:opencodev1"]


async def test_seeded_bundled_runner_profile_satisfies_harness_mint_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    values = build_bundled_runner_profile_values()
    profile_id = uuid.uuid4()
    profile = _profile(profile_id, name=values["name"], capabilities=list(values["capabilities_json"]))
    pipeline = _pipeline(environment_profile_id=profile_id)
    node = _node(_resolved_environment_profile_id=str(profile_id))
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1"]},
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile_id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    pins = await _build_environment_profile_pins(_VersionSession([]), pipeline, [node], agent_version_by_node={NODE_A: version})
    assert pins is not None
    assert pins["leaves"][NODE_A]["effective_profile_id"] == str(profile_id)


def test_resolution_entry_stops_ancestor_walk_on_missing_parent(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_composition import AgentCompositionError as CompositionError
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    orphan = _input_version(parent_version_id="missing-parent")
    with pytest.raises(CompositionError) as exc_info:
        resolve_agent_version(orphan, {}, snippets={}, identity=_identity(), resolved_model_id="gpt-4o-mini")
    assert exc_info.value.code == "agent_version_missing"


async def test_inherited_child_resolved_json_passes_graph_save_and_mint(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.agent_resolution import validate_node_agent_version_bindings
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry(tmp_path))
    version = _version(
        harness=None,
        model_class=None,
        resolved_json={
            "harness": "opencodev1",
            "model": {"modelClass": "builder", "modelId": "gpt-4o-mini"},
            "requiredEnvironmentCapabilities": ["harness:opencodev1"],
        },
    )
    await validate_node_agent_version_bindings(_VersionSession([version]), [_node()], ORG)
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node()], "edges": []},
        _VersionSession([version]),
        result,
    )
    assert result.is_valid
    assert _validate_agent_version_for_node(_node(), version) is None

    materialised = _node()
    _agents, _by_id, _schemas, _versions, by_node = await _materialize_agent_fields(
        _VersionSession([version]),
        [materialised],
        organisation_id=ORG,
    )
    assert by_node[NODE_A] is version
    assert materialised["model_class"] == "builder"

    profile_id = uuid.uuid4()
    profile = _profile(profile_id, capabilities=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile_id)
    mint_node = _node(_resolved_environment_profile_id=str(profile_id))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile_id): profile}))
    monkeypatch.setattr(
        "farna.db.crud.pipeline_snapshot.get_settings",
        lambda: SimpleNamespace(saq_run_timeout=3300, model_class_registry_path=_registry(tmp_path)),
    )
    pins = await _build_environment_profile_pins(_VersionSession([]), pipeline, [mint_node], agent_version_by_node={NODE_A: version})
    assert pins is not None
    assert pins["leaves"][NODE_A]["effective_profile_id"] == str(profile_id)

    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[materialised],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE_A: version},
    )
    _resolve_model_classes_for_snapshot(source, version_kind="run")
    entries = _build_agent_pin_entries(source)
    assert entries[NODE_A]["harness"] == "opencodev1"
    assert entries[NODE_A]["model_class"] == "builder"
    assert entries[NODE_A]["model_id"] == "gpt-4o-mini"


def test_shape_definition_falls_back_to_resolved_json_and_rejects_conflicts() -> None:
    from farna.db.models.snapshot_agent_pin import AgentVersionDefinitionError, validate_agent_version_shape_definition

    resolved = {
        "harness": "opencodev1",
        "model": {"modelClass": "builder", "modelId": "gpt-4o-mini"},
        "requiredEnvironmentCapabilities": ["harness:opencodev1"],
    }
    harness, model_class, capabilities = validate_agent_version_shape_definition(
        kind="harness",
        harness=None,
        model_class=None,
        resolved_json=resolved,
    )
    assert harness == "opencodev1"
    assert model_class == "builder"
    assert capabilities == ("harness:opencodev1",)
    with pytest.raises(AgentVersionDefinitionError) as harness_exc:
        validate_agent_version_shape_definition(
            kind="harness",
            harness="opencode",
            model_class=None,
            resolved_json=resolved,
        )
    assert harness_exc.value.code == AGENT_VERSION_HARNESS_UNSUPPORTED
    with pytest.raises(AgentVersionDefinitionError) as model_exc:
        validate_agent_version_shape_definition(
            kind="harness",
            harness=None,
            model_class="reviewer",
            resolved_json=resolved,
        )
    assert model_exc.value.code == AGENT_VERSION_MODEL_CLASS_MISMATCH


def test_resolved_json_fallback_handles_blank_model_class_and_harness_without_model_class() -> None:
    from farna.db.crud.pipeline_snapshot import _apply_agent_version_fields
    from farna.db.models.snapshot_agent_pin import effective_model_class_value

    assert effective_model_class_value(None, {"model": {"modelClass": ""}}) is None
    assert effective_model_class_value(None, {"model": {"modelClass": 5}}) is None
    node = _node()
    version = _version(model_class=None, resolved_json={})
    _apply_agent_version_fields(node, version)
    assert "model_class" not in node
