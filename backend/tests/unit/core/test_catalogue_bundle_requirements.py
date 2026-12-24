from __future__ import annotations

import pytest

from farna.catalogue_bundle_requirements import (
    BETA_SUPPORTED_STACK_TUPLE,
    CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE,
    CATALOGUE_BUNDLE_REQUIREMENTS,
    CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
    CATALOGUE_BUNDLE_UNKNOWN_CODE,
    CatalogueBundleCapabilityMissingError,
    CatalogueBundleStackMismatchError,
    CatalogueBundleUnknownError,
    SlotCapabilityFacts,
    current_run_stack_tuple,
    validate_catalogue_bundle_requirements,
)
from farna.core.agent_catalogue import list_agent_catalogue_bundles
from farna.port_contracts import Port, port_contract
from farna.ports import BindingDecision, BindingRefusedError
from farna.version_manifest import load_manifest


def _slot(slot: str, adapter_identifier: str, capabilities: tuple[str, ...] = ()) -> SlotCapabilityFacts:
    return SlotCapabilityFacts(slot=slot, adapter_identifier=adapter_identifier, resolved_capabilities=capabilities)


def _workspace_slots() -> tuple[SlotCapabilityFacts, ...]:
    return (
        _slot(
            "execution_environment",
            "e2b",
            (
                "workspace.create",
                "workspace.exec",
                "workspace.file.read",
                "workspace.file.write",
                "workspace.teardown",
            ),
        ),
        _slot("source_host", "unbound:source_host"),
    )


def test_every_catalogue_bundle_declares_its_support_contract() -> None:
    for bundle in list_agent_catalogue_bundles():
        requirements = CATALOGUE_BUNDLE_REQUIREMENTS.get(bundle.identifier)
        assert requirements is not None
        assert bundle.supported_stack_tuple == requirements.supported_stack_tuple
        assert bundle.required_capabilities == requirements.required_capabilities


def test_declared_stack_tuples_are_named_in_the_version_manifest() -> None:
    manifest = load_manifest()
    declared_stack_ids = {stack.id for stack in manifest.supported_stacks}
    assert BETA_SUPPORTED_STACK_TUPLE in declared_stack_ids
    assert manifest.reference_stack.stack_tuple == BETA_SUPPORTED_STACK_TUPLE
    for requirements in CATALOGUE_BUNDLE_REQUIREMENTS.values():
        assert requirements.supported_stack_tuple in declared_stack_ids


def test_required_capabilities_use_the_closed_port_capability_vocabulary() -> None:
    for requirements in CATALOGUE_BUNDLE_REQUIREMENTS.values():
        seen: set[tuple[str, str]] = set()
        for requirement in requirements.required_capabilities:
            port = Port(requirement.port)
            contract = port_contract(port)
            assert requirement.capability in contract.capabilities
            key = (requirement.port, requirement.capability)
            assert key not in seen
            seen.add(key)


def test_current_run_stack_tuple_is_the_pinned_reference_stack_tuple() -> None:
    manifest = load_manifest()
    assert current_run_stack_tuple() == manifest.reference_stack.stack_tuple


def test_a_satisfied_bundle_passes_at_mint() -> None:
    result = validate_catalogue_bundle_requirements(
        _workspace_slots(),
        ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository"}},),
    )
    assert result is None


def test_a_non_catalogue_surface_entry_is_skipped() -> None:
    result = validate_catalogue_bundle_requirements(
        (),
        (
            {"agent_id": "a1"},
            {"agent_id": "a2", "catalogue_source": None},
            "not-a-mapping",
        ),
    )
    assert result is None


def test_malformed_catalogue_provenance_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": ["not", "a", "mapping"]},),
        )
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert "<missing>" in str(error)


def test_explicit_run_stack_tuple_satisfies_the_review_bundle_source_host_requirement() -> None:
    slots = (
        _slot(
            "execution_environment",
            "e2b",
            ("workspace.exec", "workspace.file.read", "workspace.file.write"),
        ),
        _slot("source_host", "github", ("pull_request.read",)),
    )
    result = validate_catalogue_bundle_requirements(
        slots,
        ({"agent_id": "a1", "catalogue_source": {"identifier": "persona-pull-request-reviewer"}},),
        run_stack_tuple="python-uv-pytest",
    )
    assert result is None


def test_unsupported_stack_tuple_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleStackMismatchError) as exc_info:
        validate_catalogue_bundle_requirements(
            _workspace_slots(),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository"}},),
            run_stack_tuple="typescript-pnpm-vitest",
        )
    error = exc_info.value
    assert isinstance(error, BindingRefusedError)
    assert error.code == CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE
    assert error.error_code == CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE
    assert str(error) == error.detail
    assert "runtime-repository" in str(error)
    assert "python-uv-pytest" in str(error)
    assert "typescript-pnpm-vitest" in str(error)
    assert error.decision.port == "catalogue_bundle"


def test_absent_required_capability_fails_closed_naming_port_capability_and_adapter() -> None:
    with pytest.raises(CatalogueBundleCapabilityMissingError) as exc_info:
        validate_catalogue_bundle_requirements(
            _workspace_slots(),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "persona-pull-request-reviewer"}},),
        )
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE
    assert error.error_code == CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE
    assert error.bundle_identifier == "persona-pull-request-reviewer"
    assert error.requirement_port == "source_host"
    assert error.capability == "pull_request.read"
    assert error.adapter_identifier == "unbound:source_host"
    assert "source_host" in str(error)
    assert "pull_request.read" in str(error)
    assert "unbound:source_host" in str(error)
    assert error.decision.missing_required == ("pull_request.read",)


def test_absent_required_capability_names_unbound_adapter_when_the_slot_is_missing() -> None:
    with pytest.raises(CatalogueBundleCapabilityMissingError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository"}},),
        )
    error = exc_info.value
    assert error.requirement_port == "execution_environment"
    assert error.adapter_identifier == "unbound:execution_environment"
    assert error.capability == "workspace.create"


def test_unknown_catalogue_bundle_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "retired-bundle"}},),
        )
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert error.error_code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert error.bundle_identifier == "retired-bundle"
    assert "retired-bundle" in str(error)


def test_missing_catalogue_identifier_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "   "}},),
        )
    error = exc_info.value
    assert not error.bundle_identifier
    assert "<missing>" in str(error)


def test_base_binding_refused_error_keeps_its_generic_message() -> None:
    decision = BindingDecision(
        port="execution_environment",
        eligible=False,
        refusal_code="missing_required_capability",
        missing_required=("workspace.exec",),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    error = BindingRefusedError(decision, adapter_identity="e2b")
    assert error.detail is None
    assert "Binding refused (missing_required_capability)" in str(error)
    assert "workspace.exec" in str(error)


def test_non_string_catalogue_identifier_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": 123}},),
        )
    error = exc_info.value
    assert not error.bundle_identifier
    assert "<missing>" in str(error)
