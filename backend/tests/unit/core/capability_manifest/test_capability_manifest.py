"""Unit tests for the closed capability manifest schema and contract refusals."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from farna.core.capability_manifest import (
    CapabilityDeltaError,
    CapabilityManifest,
    CapabilityManifestError,
    ConfigurationSchemaError,
    DegradedModeError,
    DuplicateCapabilityError,
    DuplicateEventError,
    GovernanceEnvelopeError,
    IncompatibleContractVersionError,
    ManifestDigestMismatchError,
    RequiredCapabilityMissingError,
    UnknownCapabilityError,
    UnknownContractVersionError,
    UnknownGovernanceEventError,
    UnknownPortError,
    capability_delta,
    contract_versions_compatible,
    dump_capability_manifest,
    load_capability_manifest,
    manifest_json_schema,
    prepare_manifest_for_mint,
    verify_manifest_digest,
)

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


def _adapter(identifier: str = "test-adapter", digest: str = _DIGEST_A) -> dict[str, Any]:
    return {"identifier": identifier, "version": "1.0.0", "digest": digest}


def _payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "port": "agent_runtime",
        "contract_version": "1.0",
        "adapter": _adapter(),
        "required_capabilities": ["session.create", "session.execute"],
        "optional_capabilities": ["session.stream"],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [
            {"name": "api_key", "target": "authorization", "injection": "host_side_broker"},
        ],
        "observability_events": ["agent.event"],
        "adapter_private_events": ["adapter.debug"],
        "licence_metadata": {
            "licence": "MIT",
            "bundled_components": [{"name": "runtime-core", "licence": "MIT", "digest": _DIGEST_B}],
        },
        "proof_references": [
            {
                "kind": "conformance_kit",
                "reference": "kit/agent_runtime/1",
                "passed": True,
                "contract_version": "1.0",
                "adapter_digest": _DIGEST_A,
                "kit_contract_version": "1.0",
            },
        ],
    }
    base.update(overrides)
    return base


def test_manifest_schema_round_trip_preserves_fields_and_digest() -> None:
    manifest = load_capability_manifest(_payload())
    encoded = manifest.model_dump_json()
    reloaded = CapabilityManifest.model_validate_json(encoded)
    assert reloaded == manifest
    assert reloaded.manifest_digest == manifest.manifest_digest
    assert dump_capability_manifest(reloaded) == dump_capability_manifest(manifest)
    assert reloaded.credential_requirements[0].injection == "host_side_broker"
    assert reloaded.licence_metadata.bundled_components[0].name == "runtime-core"


def test_manifest_json_schema_is_closed() -> None:
    schema = manifest_json_schema()
    assert schema["additionalProperties"] is False
    required = set(schema["required"])
    assert {"port", "contract_version", "adapter", "required_capabilities", "optional_capabilities"} <= required
    assert {"configuration_schema", "licence_metadata"} <= required


def test_manifest_with_all_fields_validates() -> None:
    manifest = load_capability_manifest(
        _payload(
            degraded_modes=[
                {"name": "no-cancel", "capability": "session.cancel", "reason": "provider lacks cancel", "effect": "cancel unavailable"},
            ],
        )
    )
    assert manifest.port.value == "agent_runtime"
    assert manifest.degraded_modes[0].capability == "session.cancel"
    assert manifest.supported_capabilities == frozenset({"session.create", "session.execute", "session.stream"})


def test_unknown_capability_is_rejected_with_named_context() -> None:
    with pytest.raises(UnknownCapabilityError) as exc_info:
        load_capability_manifest(_payload(required_capabilities=["session.create", "not.a.capability"]))
    error = exc_info.value
    assert error.error_code == "capability_manifest.unknown_capability"
    assert error.capability == "not.a.capability"
    assert error.port == "agent_runtime"
    assert error.contract_version == "1.0"
    assert error.adapter == "test-adapter"
    assert "agent_runtime" in str(error)
    assert "test-adapter" in str(error)


def test_unknown_capability_in_optional_and_degraded_mode_is_rejected() -> None:
    with pytest.raises(UnknownCapabilityError):
        load_capability_manifest(_payload(optional_capabilities=["mystery.operation"]))
    with pytest.raises(UnknownCapabilityError):
        load_capability_manifest(
            _payload(
                degraded_modes=[
                    {"name": "bad", "capability": "mystery.operation", "reason": "missing", "effect": "reduced"},
                ],
            )
        )


def test_unknown_contract_version_is_rejected_with_named_context() -> None:
    with pytest.raises(UnknownContractVersionError) as exc_info:
        load_capability_manifest(_payload(contract_version="v-one"))
    error = exc_info.value
    assert error.error_code == "capability_manifest.unknown_contract_version"
    assert error.port == "agent_runtime"
    assert error.contract_version == "v-one"
    assert error.adapter == "test-adapter"
    assert "agent_runtime" in str(error)
    assert "test-adapter" in str(error)


def test_minor_contract_version_within_major_is_compatible() -> None:
    for version in ("1.1", "1.99"):
        manifest = load_capability_manifest(_payload(contract_version=version))
        assert manifest.contract_version == version
        assert manifest.port.value == "agent_runtime"
        assert "session.create" in manifest.supported_capabilities
    with pytest.raises(UnknownCapabilityError):
        load_capability_manifest(
            _payload(contract_version="1.1", required_capabilities=["session.create", "not.a.capability"]),
        )


def test_contract_version_compatibility_is_additive_within_a_major_version() -> None:
    assert contract_versions_compatible("1.0", "1.1")
    assert contract_versions_compatible("1.7", "1.0")
    assert not contract_versions_compatible("1.0", "2.0")
    assert not contract_versions_compatible("v-one", "1.0")
    assert not contract_versions_compatible("1.0", None)


def test_unknown_port_is_rejected() -> None:
    with pytest.raises(UnknownPortError) as exc_info:
        load_capability_manifest(_payload(port="imaginary_port"))
    assert exc_info.value.port == "imaginary_port"
    assert "imaginary_port" in str(exc_info.value)


def test_duplicate_and_overlapping_capabilities_are_rejected() -> None:
    with pytest.raises(DuplicateCapabilityError):
        load_capability_manifest(_payload(required_capabilities=["session.create", "session.create"]))
    with pytest.raises(DuplicateCapabilityError):
        load_capability_manifest(_payload(required_capabilities=["session.create"], optional_capabilities=["session.create"]))


def test_degraded_mode_requires_an_absent_capability() -> None:
    with pytest.raises(DegradedModeError) as exc_info:
        load_capability_manifest(
            _payload(
                degraded_modes=[
                    {"name": "bad", "capability": "session.create", "reason": "not absent", "effect": "reduced"},
                ],
            )
        )
    assert exc_info.value.mode == "bad"
    assert exc_info.value.capability == "session.create"


def test_degraded_mode_names_must_be_unique() -> None:
    with pytest.raises(DegradedModeError):
        load_capability_manifest(
            _payload(
                degraded_modes=[
                    {"name": "same", "capability": "session.cancel", "reason": "r", "effect": "e"},
                    {"name": "same", "capability": "session.teardown", "reason": "r", "effect": "e"},
                ],
            )
        )


def test_configuration_schema_must_be_an_object_schema() -> None:
    with pytest.raises(ConfigurationSchemaError) as exc_info:
        load_capability_manifest(_payload(configuration_schema={"type": "array"}))
    assert exc_info.value.error_code == "capability_manifest.invalid_configuration_schema"
    assert "object" in str(exc_info.value)


def test_unknown_governance_event_is_rejected() -> None:
    with pytest.raises(UnknownGovernanceEventError) as exc_info:
        load_capability_manifest(_payload(observability_events=["agent.event", "invented.event"]))
    assert exc_info.value.event == "invented.event"
    assert exc_info.value.port == "agent_runtime"


def test_private_event_cannot_collide_with_governance_envelope() -> None:
    with pytest.raises(GovernanceEnvelopeError):
        load_capability_manifest(_payload(adapter_private_events=["agent.event"]))


def test_duplicate_events_are_rejected_with_named_context() -> None:
    with pytest.raises(DuplicateEventError):
        load_capability_manifest(_payload(observability_events=["agent.event", "agent.event"]))
    with pytest.raises(DuplicateEventError):
        load_capability_manifest(_payload(adapter_private_events=["private.event", "private.event"]))


def test_empty_event_names_are_rejected() -> None:
    with pytest.raises(ValidationError):
        load_capability_manifest(_payload(observability_events=[""]))
    with pytest.raises(ValidationError):
        load_capability_manifest(_payload(adapter_private_events=[""]))


def test_direct_model_validation_rejects_unknown_port_with_named_error() -> None:
    with pytest.raises(UnknownPortError):
        CapabilityManifest.model_validate(_payload(port="imaginary_port"))


def test_newer_major_contract_version_refuses_before_mint() -> None:
    payload = _payload(contract_version="2.0")
    with pytest.raises(IncompatibleContractVersionError) as exc_info:
        prepare_manifest_for_mint(payload, required_capabilities=["session.create"])
    error = exc_info.value
    assert error.error_code == "capability_manifest.incompatible_contract_version"
    assert error.port == "agent_runtime"
    assert error.contract_version == "2.0"
    assert error.adapter == "test-adapter"
    assert "agent_runtime" in str(error)
    assert "2.0" in str(error)
    assert "test-adapter" in str(error)


def test_load_also_refuses_newer_major_contract_version() -> None:
    with pytest.raises(IncompatibleContractVersionError):
        load_capability_manifest(_payload(contract_version="9.1"))


def test_prepare_for_mint_requires_requested_capabilities() -> None:
    manifest = prepare_manifest_for_mint(_payload(), required_capabilities=["session.create"])
    assert manifest.port.value == "agent_runtime"
    with pytest.raises(RequiredCapabilityMissingError) as exc_info:
        prepare_manifest_for_mint(_payload(), required_capabilities=["session.cancel"])
    error = exc_info.value
    assert error.capability == "session.cancel"
    assert error.port == "agent_runtime"
    assert error.contract_version == "1.0"
    assert error.adapter == "test-adapter"


def test_prepare_for_mint_rejects_unknown_required_capability() -> None:
    with pytest.raises(UnknownCapabilityError):
        prepare_manifest_for_mint(_payload(), required_capabilities=["nonexistent.capability"])


def test_capability_delta_records_optional_absence() -> None:
    manifest = load_capability_manifest(_payload())
    delta = capability_delta(
        manifest,
        "session.cancel",
        required=False,
        reason="provider lacks cancel",
        effect="cancel unavailable",
        reference="snapshot/1",
    )
    assert delta is not None
    assert delta.capability == "session.cancel"
    assert delta.required is False
    assert delta.port.value == "agent_runtime"
    assert delta.adapter_identifier == "test-adapter"
    assert delta.reason == "provider lacks cancel"


def test_capability_delta_rejects_required_absence_and_present_capability() -> None:
    manifest = load_capability_manifest(_payload())
    with pytest.raises(RequiredCapabilityMissingError):
        capability_delta(manifest, "session.cancel", required=True, reason="r", effect="e", reference="snapshot/1")
    with pytest.raises(CapabilityDeltaError):
        capability_delta(manifest, "session.stream", required=False, reason="r", effect="e", reference="snapshot/1")
    with pytest.raises(UnknownCapabilityError):
        capability_delta(manifest, "not.a.capability", required=False, reason="r", effect="e", reference="snapshot/1")
    assert capability_delta(manifest, "session.create", required=True, reason="r", effect="e", reference="snapshot/1") is None


def test_proof_reference_claimability_requires_current_passing_proof() -> None:
    manifest = load_capability_manifest(_payload())
    assert manifest.claimable_as_supported() is True
    failed = load_capability_manifest(
        _payload(
            proof_references=[
                {"kind": "conformance_kit", "reference": "kit/1", "passed": False, "contract_version": "1.0", "adapter_digest": _DIGEST_A, "kit_contract_version": "1.0"},
            ],
        )
    )
    assert failed.claimable_as_supported() is False
    digest_mismatch = load_capability_manifest(
        _payload(
            proof_references=[
                {"kind": "conformance_kit", "reference": "kit/1", "passed": True, "contract_version": "1.0", "adapter_digest": _DIGEST_B, "kit_contract_version": "1.0"},
            ],
        )
    )
    assert digest_mismatch.claimable_as_supported() is False
    stale_contract = load_capability_manifest(
        _payload(
            proof_references=[
                {"kind": "conformance_kit", "reference": "kit/1", "passed": True, "contract_version": "0.9", "adapter_digest": _DIGEST_A, "kit_contract_version": "1.0"},
            ],
        )
    )
    assert stale_contract.claimable_as_supported() is False
    stale_kit = load_capability_manifest(
        _payload(
            proof_references=[
                {"kind": "conformance_kit", "reference": "kit/1", "passed": True, "contract_version": "1.0", "adapter_digest": _DIGEST_A, "kit_contract_version": "0.9"},
            ],
        )
    )
    assert stale_kit.claimable_as_supported() is False


def test_manifest_digest_verification_fails_closed() -> None:
    manifest = load_capability_manifest(_payload())
    verify_manifest_digest(manifest, manifest.manifest_digest)
    with pytest.raises(ManifestDigestMismatchError) as exc_info:
        verify_manifest_digest(manifest, "sha256:" + "0" * 64)
    assert exc_info.value.expected == "sha256:" + "0" * 64
    assert exc_info.value.actual == manifest.manifest_digest
    assert exc_info.value.port == "agent_runtime"
    assert exc_info.value.contract_version == "1.0"
    assert exc_info.value.adapter == "test-adapter"


def test_manifest_rejects_non_mapping_payload() -> None:
    with pytest.raises(CapabilityManifestError):
        load_capability_manifest("not-a-mapping")  # type: ignore[arg-type]


def test_version_refusal_names_missing_adapter_context() -> None:
    payload = _payload(contract_version="2.0", adapter="not-a-mapping")
    with pytest.raises(IncompatibleContractVersionError) as exc_info:
        load_capability_manifest(payload)
    assert exc_info.value.adapter == "<missing>"
    assert exc_info.value.contract_version == "2.0"


def test_configuration_schema_must_be_json_serialisable() -> None:
    with pytest.raises(ConfigurationSchemaError):
        load_capability_manifest(
            _payload(configuration_schema={"type": "object", "properties": {"value": {"default": {1, 2}}}}),
        )


def test_supported_stack_proof_alone_is_not_adapter_support() -> None:
    manifest = load_capability_manifest(
        _payload(
            proof_references=[
                {"kind": "supported_stack", "reference": "stack/python-uv", "passed": True, "contract_version": "1.0", "adapter_digest": _DIGEST_A},
            ],
        )
    )
    assert manifest.claimable_as_supported() is False


def test_prepare_for_mint_accepts_loaded_manifest() -> None:
    manifest = load_capability_manifest(_payload())
    prepared = prepare_manifest_for_mint(manifest, required_capabilities=["session.stream"])
    assert prepared is manifest


def test_prepare_for_mint_rejects_non_manifest_source() -> None:
    with pytest.raises(CapabilityManifestError):
        prepare_manifest_for_mint("not-a-manifest")  # type: ignore[arg-type]


def test_manifest_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        load_capability_manifest(_payload(extra_field=True))
