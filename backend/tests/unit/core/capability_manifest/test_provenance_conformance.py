"""Conformance cases for per-field provenance and adapter-owned facts (PROV-01, PROV-03)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.core.capability_manifest import (
    AdapterFactSpec,
    CollapsedProvenanceError,
    ProvenanceClass,
    RequiredFactMissingError,
    mint_adapter_facts,
)
from tests.unit.core.capability_manifest._provenance_conformance import (
    MissingFactNegativeControlAdapter,
    conformance_manifest,
    observed_fact,
    reported_fact,
)


@pytest.mark.parametrize(
    "collapsed",
    [
        {"field": "adapter.runtime", "provenance_class": "derived", "value": "local"},
        {"field": "adapter.runtime", "provenance_class": "reported", "value": "local"},
        {"field": "adapter.runtime", "provenance_class": "unavailable"},
    ],
    ids=["derived-without-method", "reported-without-author", "unavailable-without-reason"],
)
def test_negative_control_adapter_collapsed_field_is_rejected(collapsed: dict[str, Any]) -> None:
    manifest = conformance_manifest("collapsed-control")
    adapter = MissingFactNegativeControlAdapter(manifest=manifest, reported_facts={"adapter.runtime": collapsed})
    specs = (AdapterFactSpec(name="adapter.runtime"),)
    with pytest.raises(CollapsedProvenanceError) as exc_info:
        mint_adapter_facts(adapter.manifest, specs, adapter.adapter_facts())
    assert exc_info.value.error_code == "capability_manifest.provenance_collapsed"
    assert exc_info.value.field == "adapter.runtime"


@pytest.mark.parametrize(
    "reported_facts",
    [{}, {"adapter.runtime": None}],
    ids=["absent", "none"],
)
def test_negative_control_adapter_missing_required_fact_fails_closed_at_mint(reported_facts: dict[str, Any]) -> None:
    manifest = conformance_manifest("missing-required-control")
    adapter = MissingFactNegativeControlAdapter(manifest=manifest, reported_facts=reported_facts)
    specs = (AdapterFactSpec(name="adapter.runtime"),)
    with pytest.raises(RequiredFactMissingError) as exc_info:
        mint_adapter_facts(adapter.manifest, specs, adapter.adapter_facts())
    error = exc_info.value
    assert error.error_code == "capability_manifest.provenance_required_fact_missing"
    assert error.fact == "adapter.runtime"
    assert error.adapter == "missing-required-control"
    assert error.port == "tracker"


@pytest.mark.parametrize(
    "reported_facts",
    [
        {"adapter.runtime": observed_fact("adapter.runtime")},
        {"adapter.runtime": observed_fact("adapter.runtime"), "adapter.log_retention": None},
    ],
    ids=["absent", "none"],
)
def test_negative_control_adapter_missing_optional_fact_records_unavailable(reported_facts: dict[str, Any]) -> None:
    manifest = conformance_manifest("missing-optional-control")
    adapter = MissingFactNegativeControlAdapter(manifest=manifest, reported_facts=reported_facts)
    specs = (
        AdapterFactSpec(name="adapter.runtime"),
        AdapterFactSpec(name="adapter.log_retention", required=False),
    )
    minted = mint_adapter_facts(adapter.manifest, specs, adapter.adapter_facts())
    record = minted["adapter.log_retention"]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.value is None
    assert "missing-optional-control" in record.reason
    assert "adapter.log_retention" in record.reason
    assert record.model_dump(mode="json")["value"] is None


def test_conformance_adapter_with_complete_provenance_table_passes() -> None:
    manifest = conformance_manifest("complete-provenance-control")
    adapter = MissingFactNegativeControlAdapter(
        manifest=manifest,
        reported_facts={
            "adapter.runtime": reported_fact("adapter.runtime", "complete-provenance-control", "local"),
            "adapter.log_retention": observed_fact("adapter.log_retention", 7),
        },
    )
    specs = (
        AdapterFactSpec(name="adapter.runtime"),
        AdapterFactSpec(name="adapter.log_retention", required=False),
    )
    minted = mint_adapter_facts(adapter.manifest, specs, adapter.adapter_facts())
    assert minted["adapter.runtime"].provenance_class is ProvenanceClass.REPORTED
    assert minted["adapter.runtime"].author == "complete-provenance-control"
    assert minted["adapter.log_retention"].provenance_class is ProvenanceClass.OBSERVED
    assert minted["adapter.log_retention"].value == 7
