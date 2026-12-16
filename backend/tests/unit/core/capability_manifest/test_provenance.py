"""Unit tests for per-field provenance records and adapter-owned fact minting."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from farna.core.capability_manifest import (
    AdapterFactSpec,
    AdapterFactSpecError,
    CapabilityManifest,
    CollapsedProvenanceError,
    ProvenanceClass,
    ProvenanceRecord,
    ProvenanceRecordError,
    RequiredFactMissingError,
    UnknownAdapterFactError,
    load_capability_manifest,
    mint_adapter_facts,
)

_DIGEST = "sha256:" + "d" * 64


def _manifest(identifier: str = "test-adapter") -> CapabilityManifest:
    return load_capability_manifest(
        {
            "port": "tracker",
            "contract_version": "1.0",
            "adapter": {"identifier": identifier, "version": "1.0.0", "digest": _DIGEST},
            "required_capabilities": ["ticket.read"],
            "optional_capabilities": [],
            "degraded_modes": [],
            "configuration_schema": {"type": "object", "properties": {}},
            "credential_requirements": [],
            "observability_events": ["tracker.read"],
            "adapter_private_events": [],
            "licence_metadata": {"licence": "MIT", "bundled_components": []},
            "proof_references": [],
        }
    )


def _record_payload(field: str = "f", provenance_class: str = "observed", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"field": field, "provenance_class": provenance_class, "value": "v"}
    payload.update(extra)
    return payload


@pytest.mark.parametrize(
    "payload",
    [
        {"field": "f", "provenance_class": "observed", "value": "v"},
        {"field": "f", "provenance_class": "derived", "value": 2, "method": "sum"},
        {"field": "f", "provenance_class": "reported", "value": "v", "author": "adapter"},
        {"field": "f", "provenance_class": "unavailable", "reason": "not exposed"},
    ],
    ids=["observed", "derived", "reported", "unavailable"],
)
def test_each_provenance_class_validates_with_required_metadata(payload: dict[str, Any]) -> None:
    record = ProvenanceRecord.model_validate(payload)
    assert record.field == "f"
    assert record.provenance_class.value == payload["provenance_class"]
    assert ProvenanceRecord.model_validate(record.model_dump(mode="json")) == record


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"field": "f", "provenance_class": "derived", "value": 1}, "requires a method"),
        ({"field": "f", "provenance_class": "derived", "value": 1, "method": "   "}, "requires a method"),
        ({"field": "f", "provenance_class": "derived", "value": 1, "method": "m", "author": "a"}, "must not carry an author"),
        ({"field": "f", "provenance_class": "derived", "value": 1, "method": "m", "reason": "r"}, "must not carry a reason"),
        ({"field": "f", "provenance_class": "derived", "method": "m"}, "requires a value"),
        ({"field": "f", "provenance_class": "reported", "value": "v"}, "requires an author"),
        ({"field": "f", "provenance_class": "reported", "value": "v", "author": ""}, "requires an author"),
        ({"field": "f", "provenance_class": "reported", "value": "v", "author": "a", "method": "m"}, "must not carry a method"),
        ({"field": "f", "provenance_class": "reported", "value": "v", "author": "a", "reason": "r"}, "must not carry a reason"),
        ({"field": "f", "provenance_class": "reported", "author": "a"}, "requires a value"),
        ({"field": "f", "provenance_class": "unavailable"}, "requires a reason"),
        ({"field": "f", "provenance_class": "unavailable", "reason": " "}, "requires a reason"),
        ({"field": "f", "provenance_class": "unavailable", "reason": "r", "method": "m"}, "must not carry a method"),
        ({"field": "f", "provenance_class": "unavailable", "reason": "r", "author": "a"}, "must not carry an author"),
        ({"field": "f", "provenance_class": "unavailable", "reason": "r", "value": 0}, "must not carry a value"),
        ({"field": "f", "provenance_class": "observed"}, "requires a value"),
        ({"field": "f", "provenance_class": "observed", "value": "v", "method": "m"}, "must not carry a method"),
        ({"field": "f", "provenance_class": "observed", "value": "v", "author": "a"}, "must not carry an author"),
        ({"field": "f", "provenance_class": "observed", "value": "v", "reason": "r"}, "must not carry a reason"),
    ],
    ids=[
        "derived-missing-method",
        "derived-blank-method",
        "derived-with-author",
        "derived-with-reason",
        "derived-missing-value",
        "reported-missing-author",
        "reported-blank-author",
        "reported-with-method",
        "reported-with-reason",
        "reported-missing-value",
        "unavailable-missing-reason",
        "unavailable-blank-reason",
        "unavailable-with-method",
        "unavailable-with-author",
        "unavailable-with-value",
        "observed-missing-value",
        "observed-with-method",
        "observed-with-author",
        "observed-with-reason",
    ],
)
def test_collapsed_provenance_record_is_rejected(payload: dict[str, Any], reason: str) -> None:
    with pytest.raises(CollapsedProvenanceError) as exc_info:
        ProvenanceRecord.model_validate(payload)
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_collapsed"
    assert error.field == "f"
    assert error.provenance == payload["provenance_class"]
    assert reason in error.reason
    assert reason in str(error)


def test_provenance_record_rejects_unknown_fields_and_unknown_class() -> None:
    with pytest.raises(ValidationError):
        ProvenanceRecord.model_validate(_record_payload(extra="value"))
    with pytest.raises(ValidationError):
        ProvenanceRecord.model_validate(_record_payload(provenance_class="estimated"))
    with pytest.raises(ValidationError):
        ProvenanceRecord.model_validate(_record_payload(field=""))


def test_mint_records_each_adapter_fact_with_its_provenance() -> None:
    manifest = _manifest("mint-adapter")
    specs = (
        AdapterFactSpec(name="adapter.runtime"),
        AdapterFactSpec(name="adapter.log_retention", required=False),
    )
    supplied = ProvenanceRecord.model_validate({"field": "adapter.log_retention", "provenance_class": "derived", "value": 7, "method": "retention.days"})
    facts = {
        "adapter.runtime": {
            "field": "adapter.runtime",
            "provenance_class": "reported",
            "value": "local",
            "author": "mint-adapter",
        },
        "adapter.log_retention": supplied,
    }
    minted = mint_adapter_facts(manifest, specs, facts)
    assert list(minted) == ["adapter.runtime", "adapter.log_retention"]
    assert minted["adapter.runtime"].provenance_class is ProvenanceClass.REPORTED
    assert minted["adapter.runtime"].author == "mint-adapter"
    assert minted["adapter.log_retention"] == supplied


def test_optional_unavailable_fact_from_adapter_is_preserved() -> None:
    manifest = _manifest()
    facts = {
        "adapter.runtime": _record_payload("adapter.runtime"),
        "adapter.telemetry": {
            "field": "adapter.telemetry",
            "provenance_class": "unavailable",
            "reason": "provider does not expose telemetry",
        },
    }
    specs = (
        AdapterFactSpec(name="adapter.runtime"),
        AdapterFactSpec(name="adapter.telemetry", required=False),
    )
    minted = mint_adapter_facts(manifest, specs, facts)
    assert minted["adapter.telemetry"].provenance_class is ProvenanceClass.UNAVAILABLE
    assert minted["adapter.telemetry"].reason == "provider does not expose telemetry"


@pytest.mark.parametrize(
    "facts",
    [
        {},
        {"adapter.runtime": None},
        {
            "adapter.runtime": {
                "field": "adapter.runtime",
                "provenance_class": "unavailable",
                "reason": "not exposed",
            },
        },
    ],
    ids=["absent", "none", "unavailable"],
)
def test_missing_required_adapter_fact_fails_closed_at_mint(facts: dict[str, Any]) -> None:
    manifest = _manifest("mint-adapter")
    with pytest.raises(RequiredFactMissingError) as exc_info:
        mint_adapter_facts(manifest, (AdapterFactSpec(name="adapter.runtime"),), facts)
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_required_fact_missing"
    assert error.fact == "adapter.runtime"
    assert error.port == "tracker"
    assert error.contract_version == "1.0"
    assert error.adapter == "mint-adapter"
    assert "adapter.runtime" in str(error)
    assert "mint-adapter" in str(error)


@pytest.mark.parametrize(
    "facts",
    [
        {"adapter.runtime": _record_payload("adapter.runtime")},
        {"adapter.runtime": _record_payload("adapter.runtime"), "adapter.log_retention": None},
    ],
    ids=["absent", "none"],
)
def test_missing_optional_adapter_fact_records_unavailable_with_reason(facts: dict[str, Any]) -> None:
    manifest = _manifest("mint-adapter")
    specs = (
        AdapterFactSpec(name="adapter.runtime"),
        AdapterFactSpec(name="adapter.log_retention", required=False),
    )
    minted = mint_adapter_facts(manifest, specs, facts)
    record = minted["adapter.log_retention"]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.value is None
    assert "mint-adapter" in record.reason
    assert "adapter.log_retention" in record.reason
    assert record.model_dump(mode="json")["value"] is None


def test_raw_collapsed_adapter_fact_is_rejected_at_mint() -> None:
    manifest = _manifest()
    facts = {"adapter.runtime": {"field": "adapter.runtime", "provenance_class": "derived", "value": "x"}}
    with pytest.raises(CollapsedProvenanceError) as exc_info:
        mint_adapter_facts(manifest, (AdapterFactSpec(name="adapter.runtime"),), facts)
    assert exc_info.value.provenance == "derived"
    assert "method" in exc_info.value.reason


def test_adapter_fact_record_must_match_expected_field() -> None:
    manifest = _manifest()
    facts = {"adapter.runtime": _record_payload("other.field")}
    with pytest.raises(ProvenanceRecordError) as exc_info:
        mint_adapter_facts(manifest, (AdapterFactSpec(name="adapter.runtime"),), facts)
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_invalid_record"
    assert error.field == "adapter.runtime"
    assert "other.field" in str(error)


def test_adapter_fact_must_be_record_or_mapping() -> None:
    manifest = _manifest()
    facts = {"adapter.runtime": "plain-value"}
    with pytest.raises(ProvenanceRecordError) as exc_info:
        mint_adapter_facts(manifest, (AdapterFactSpec(name="adapter.runtime"),), facts)
    assert exc_info.value.field == "adapter.runtime"
    assert "must be a provenance record" in str(exc_info.value)


def test_duplicate_adapter_fact_spec_is_rejected() -> None:
    manifest = _manifest()
    specs = (AdapterFactSpec(name="adapter.runtime"), AdapterFactSpec(name="adapter.runtime"))
    with pytest.raises(AdapterFactSpecError) as exc_info:
        mint_adapter_facts(manifest, specs, {})
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_invalid_fact_spec"
    assert error.field == "adapter.runtime"


def test_unknown_adapter_fact_is_rejected() -> None:
    manifest = _manifest("mint-adapter")
    facts = {
        "adapter.runtime": _record_payload("adapter.runtime"),
        "adapter.surprise": _record_payload("adapter.surprise"),
    }
    with pytest.raises(UnknownAdapterFactError) as exc_info:
        mint_adapter_facts(manifest, (AdapterFactSpec(name="adapter.runtime"),), facts)
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_unknown_fact"
    assert error.fact == "adapter.surprise"
    assert error.adapter == "mint-adapter"


def test_adapter_fact_spec_defaults_to_required() -> None:
    spec = AdapterFactSpec(name="adapter.runtime")
    assert spec.required is True
