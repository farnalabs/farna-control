from __future__ import annotations

import pytest

from farna.catalogue_bundle_requirements import (
    BETA_REFERENCE_STACK_TUPLE,
    CATALOGUE_BUNDLE_CURRENT_VERSIONS,
    CATALOGUE_BUNDLE_PIN_MISMATCH_CODE,
    CATALOGUE_BUNDLE_REQUIRED_CAPABILITY_MISSING_CODE,
    CATALOGUE_BUNDLE_REQUIREMENTS,
    CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
    CATALOGUE_BUNDLE_UNKNOWN_CODE,
    CatalogueBundleCapabilityMissingError,
    CatalogueBundlePinMismatchError,
    CatalogueBundleRequirements,
    CatalogueBundleStackMismatchError,
    CatalogueBundleUnknownError,
    SlotCapabilityFacts,
    catalogue_bundle_compatible_stack_names,
    current_run_stack_tuple,
    get_catalogue_bundle_requirements,
    resolve_catalogue_bundle_pin,
    validate_catalogue_bundle_compatibility,
    validate_catalogue_bundle_requirements,
)
from farna.core.agent_catalogue import (
    bundle_digest,
    catalogue_source_payload,
    get_agent_catalogue_bundle,
    list_agent_catalogue_bundle_versions,
    list_agent_catalogue_bundles,
)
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


def _catalogue_entry(identifier: str, version: str | None = None) -> dict[str, object]:
    bundle = get_agent_catalogue_bundle(identifier, version)
    assert bundle is not None
    return {"agent_id": "a1", "catalogue_source": catalogue_source_payload(bundle)}


def test_every_catalogue_bundle_declares_its_support_contract() -> None:
    for bundle in list_agent_catalogue_bundles():
        requirements = CATALOGUE_BUNDLE_REQUIREMENTS.get((bundle.identifier, bundle.version))
        assert requirements is not None
        assert bundle.compatible_stack_tuples == requirements.compatible_stack_tuples
        assert bundle.required_capabilities == requirements.required_capabilities
        assert bundle_digest(bundle) == requirements.content_digest
        assert bundle.deprecated is requirements.deprecated
        assert bundle.deprecation_notice == requirements.deprecation_notice
        assert bundle.replaced_by_version == requirements.replaced_by_version


def test_every_declared_bundle_version_matches_its_requirements() -> None:
    for identifier in CATALOGUE_BUNDLE_CURRENT_VERSIONS:
        versions = list_agent_catalogue_bundle_versions(identifier)
        assert versions
        for bundle in versions:
            requirements = get_catalogue_bundle_requirements(identifier, bundle.version)
            assert requirements is not None
            assert bundle.compatible_stack_tuples == requirements.compatible_stack_tuples
            assert bundle_digest(bundle) == requirements.content_digest


def test_declared_stack_tuples_are_named_in_the_version_manifest() -> None:
    manifest = load_manifest()
    declared_stacks = {stack.id: stack for stack in manifest.supported_stacks}
    assert BETA_REFERENCE_STACK_TUPLE in declared_stacks
    assert manifest.reference_stack.stack_tuple == BETA_REFERENCE_STACK_TUPLE
    for requirements in CATALOGUE_BUNDLE_REQUIREMENTS.values():
        for stack_tuple in requirements.compatible_stack_tuples:
            assert stack_tuple in declared_stacks
            assert declared_stacks[stack_tuple].status != "planned"


def test_compatible_stack_names_resolve_from_the_version_manifest() -> None:
    names = catalogue_bundle_compatible_stack_names((BETA_REFERENCE_STACK_TUPLE,))
    assert names == ("Python with uv and pytest",)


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
        (_catalogue_entry("runtime-repository"),),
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
        (_catalogue_entry("persona-pull-request-reviewer"),),
        run_stack_tuple="python-uv-pytest",
    )
    assert result is None


def test_unsupported_stack_tuple_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleStackMismatchError) as exc_info:
        validate_catalogue_bundle_requirements(
            _workspace_slots(),
            (_catalogue_entry("runtime-repository"),),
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
    assert error.compatible_stack_tuples == ("python-uv-pytest",)
    assert error.decision.port == "catalogue_bundle"


def test_absent_required_capability_fails_closed_naming_port_capability_and_adapter() -> None:
    with pytest.raises(CatalogueBundleCapabilityMissingError) as exc_info:
        validate_catalogue_bundle_requirements(
            _workspace_slots(),
            (_catalogue_entry("persona-pull-request-reviewer"),),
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
            (_catalogue_entry("runtime-repository"),),
        )
    error = exc_info.value
    assert error.requirement_port == "execution_environment"
    assert error.adapter_identifier == "unbound:execution_environment"
    assert error.capability == "workspace.create"


def test_unknown_catalogue_bundle_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            (
                {
                    "agent_id": "a1",
                    "catalogue_source": {
                        "identifier": "retired-bundle",
                        "version": "1.0.0",
                        "digest": "sha256:" + "a" * 64,
                        "provenance_class": "observed",
                    },
                },
            ),
        )
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert error.error_code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert error.bundle_identifier == "retired-bundle"
    assert error.bundle_version == "1.0.0"
    assert "retired-bundle" in str(error)
    assert "1.0.0" in str(error)


def test_unknown_bundle_version_fails_closed_with_a_named_error() -> None:
    entry = _catalogue_entry("runtime-repository")
    source = dict(entry["catalogue_source"])  # type: ignore[arg-type]
    source["version"] = "9.9.9"
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements((), ({"agent_id": "a1", "catalogue_source": source},))
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_UNKNOWN_CODE
    assert "9.9.9" in str(error)


def test_pinned_digest_mismatch_fails_closed_with_a_named_error() -> None:
    entry = _catalogue_entry("runtime-repository")
    source = dict(entry["catalogue_source"])  # type: ignore[arg-type]
    source["digest"] = "sha256:" + "0" * 64
    with pytest.raises(CatalogueBundlePinMismatchError) as exc_info:
        validate_catalogue_bundle_requirements(_workspace_slots(), ({"agent_id": "a1", "catalogue_source": source},))
    error = exc_info.value
    assert error.code == CATALOGUE_BUNDLE_PIN_MISMATCH_CODE
    assert error.bundle_identifier == "runtime-repository"
    assert error.bundle_version == "1.0.0"
    assert "runtime-repository" in str(error)


def test_missing_catalogue_identifier_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "   "}},),
        )
    error = exc_info.value
    assert not error.bundle_identifier
    assert "<missing>" in str(error)


def test_missing_catalogue_version_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository"}},),
        )
    error = exc_info.value
    assert error.bundle_identifier == "runtime-repository"
    assert error.bundle_version is None
    assert "runtime-repository" in str(error)


def test_missing_catalogue_digest_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository", "version": "1.0.0"}},),
        )
    error = exc_info.value
    assert error.bundle_identifier == "runtime-repository"
    assert error.bundle_version == "1.0.0"
    assert "runtime-repository" in str(error)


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


def test_resolve_catalogue_bundle_pin_returns_the_pinned_version_declaration() -> None:
    bundle = get_agent_catalogue_bundle("runtime-repository")
    assert bundle is not None
    requirements = resolve_catalogue_bundle_pin(bundle.identifier, bundle.version, bundle_digest(bundle))
    assert requirements.version == bundle.version
    assert requirements.content_digest == bundle_digest(bundle)


def test_validate_catalogue_bundle_compatibility_accepts_and_refuses_by_stack_tuple() -> None:
    accepted = validate_catalogue_bundle_compatibility("runtime-repository", "1.0.0", BETA_REFERENCE_STACK_TUPLE)
    assert accepted.compatible_stack_tuples == (BETA_REFERENCE_STACK_TUPLE,)
    with pytest.raises(CatalogueBundleStackMismatchError) as exc_info:
        validate_catalogue_bundle_compatibility("runtime-repository", "1.0.0", "typescript-pnpm-vitest")
    assert exc_info.value.code == CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE


def test_catalogue_bundle_requirements_reject_malformed_declarations() -> None:
    base: dict[str, object] = {
        "identifier": "runtime-repository",
        "version": "1.0.0",
        "compatible_stack_tuples": ("python-uv-pytest",),
        "required_capabilities": (),
        "content_digest": "sha256:" + "a" * 64,
    }
    with pytest.raises(ValueError, match="non-empty identifier"):
        CatalogueBundleRequirements(**{**base, "identifier": " "})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty version"):
        CatalogueBundleRequirements(**{**base, "version": " "})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least one compatible stack tuple"):
        CatalogueBundleRequirements(**{**base, "compatible_stack_tuples": ()})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="blank compatible stack tuple"):
        CatalogueBundleRequirements(**{**base, "compatible_stack_tuples": (" ",)})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must carry a deprecation notice"):
        CatalogueBundleRequirements(**{**base, "deprecated": True})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="carries a deprecation notice but is not deprecated"):
        CatalogueBundleRequirements(**{**base, "deprecation_notice": "Do not use"})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="names a replacement but is not deprecated"):
        CatalogueBundleRequirements(**{**base, "replaced_by_version": "1.1.0"})  # type: ignore[arg-type]


def test_non_string_catalogue_version_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository", "version": 123}},),
        )
    error = exc_info.value
    assert error.bundle_identifier == "runtime-repository"
    assert error.bundle_version is None


def test_non_string_catalogue_digest_fails_closed_with_a_named_error() -> None:
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_requirements(
            (),
            ({"agent_id": "a1", "catalogue_source": {"identifier": "runtime-repository", "version": "1.0.0", "digest": 123}},),
        )
    error = exc_info.value
    assert error.bundle_version == "1.0.0"


def test_get_requirements_returns_none_for_an_unknown_identifier() -> None:
    assert get_catalogue_bundle_requirements("not-a-bundle") is None
