"""Unit tests for the capability-driven binding decision core controller."""

from __future__ import annotations

from dataclasses import dataclass

from farna.core.controller import decide_binding
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    DELTA_REASON_NOT_OBSERVED,
    DELTA_REASON_PROBE_FAILED,
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingDecision,
    CapabilityProbeResult,
    binding_refusal_message,
)

EXECUTION_ENVIRONMENT = "execution_environment"


@dataclass(frozen=True)
class _Manifest:
    port: str
    contract_version: str
    supported_capabilities: frozenset[str]
    adapter_identity: str = "test-adapter"


def _manifest(
    capabilities: tuple[str, ...],
    *,
    port: str = EXECUTION_ENVIRONMENT,
    contract_version: str = "1.0",
    adapter_identity: str = "test-adapter",
) -> _Manifest:
    return _Manifest(
        port=port,
        contract_version=contract_version,
        supported_capabilities=frozenset(capabilities),
        adapter_identity=adapter_identity,
    )


def _probe(
    capabilities: tuple[str, ...],
    *,
    port: str = EXECUTION_ENVIRONMENT,
    contract_version: str = "1.0",
    succeeded: bool = True,
) -> CapabilityProbeResult:
    return CapabilityProbeResult(
        port=port,
        contract_version=contract_version,
        observed_capabilities=frozenset(capabilities),
        succeeded=succeeded,
    )


def test_eligible_when_required_capabilities_are_declared_and_observed() -> None:
    decision = decide_binding(
        _manifest(("a", "b")),
        _probe(("a", "b")),
        required_capabilities=("a",),
        optional_capabilities=("b",),
    )
    assert decision.eligible is True
    assert decision.refusal_code is None
    assert not decision.missing_required
    assert not decision.capability_deltas
    assert decision.available_capabilities == frozenset({"a", "b"})


def test_missing_required_capability_fails_closed() -> None:
    decision = decide_binding(
        _manifest(("a",)),
        _probe(("a",)),
        required_capabilities=("a", "z"),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert decision.missing_required == ("z",)


def test_declared_but_unobserved_required_capability_fails_closed() -> None:
    decision = decide_binding(
        _manifest(("a", "b")),
        _probe(("a",)),
        required_capabilities=("b",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert decision.missing_required == ("b",)


def test_optional_capability_absence_records_named_deltas() -> None:
    decision = decide_binding(
        _manifest(("a", "declared_only")),
        _probe(("a",)),
        required_capabilities=("a",),
        optional_capabilities=("declared_only", "never_declared"),
    )
    assert decision.eligible is True
    assert not decision.missing_required
    deltas = {delta.capability: delta for delta in decision.capability_deltas}
    assert tuple(deltas) == ("declared_only", "never_declared")
    assert deltas["declared_only"].reason == DELTA_REASON_NOT_OBSERVED
    assert deltas["never_declared"].reason == DELTA_REASON_NOT_DECLARED
    assert deltas["declared_only"].required is False
    assert "declared_only" in deltas["declared_only"].effect


def test_optional_overlapping_required_is_not_double_counted() -> None:
    decision = decide_binding(
        _manifest(("a",)),
        _probe(("a",)),
        required_capabilities=("a",),
        optional_capabilities=("a", "b"),
    )
    assert tuple(delta.capability for delta in decision.capability_deltas) == ("b",)


def test_probe_failure_fails_closed_and_records_probe_failed_deltas() -> None:
    decision = decide_binding(
        _manifest(("a", "optional")),
        _probe(("a",), succeeded=False),
        required_capabilities=("a",),
        optional_capabilities=("optional",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_PROBE_FAILED
    assert decision.missing_required == ("a",)
    assert not decision.available_capabilities
    assert decision.capability_deltas[0].reason == DELTA_REASON_PROBE_FAILED


def test_port_mismatch_fails_closed_before_other_checks() -> None:
    decision = decide_binding(
        _manifest(("a",), port=EXECUTION_ENVIRONMENT),
        _probe(("a",), port="tracker", contract_version="2.0"),
        required_capabilities=("a",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_PORT_MISMATCH
    assert decision.port == EXECUTION_ENVIRONMENT


def test_contract_version_mismatch_fails_closed() -> None:
    decision = decide_binding(
        _manifest(("a",), contract_version="1.0"),
        _probe(("a",), contract_version="2.0"),
        required_capabilities=("a",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH


def test_minor_contract_version_is_compatible_within_the_major() -> None:
    decision = decide_binding(
        _manifest(("a",), contract_version="1.0"),
        _probe(("a",), contract_version="1.1"),
        required_capabilities=("a",),
    )
    assert decision.eligible is True
    assert decision.refusal_code is None


def test_malformed_contract_version_fails_closed() -> None:
    decision = decide_binding(
        _manifest(("a",), contract_version="1.0"),
        _probe(("a",), contract_version="v-one"),
        required_capabilities=("a",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH


def test_undeclared_observed_capability_fails_closed() -> None:
    decision = decide_binding(
        _manifest(("a",)),
        _probe(("a", "extra")),
        required_capabilities=("a",),
    )
    assert decision.eligible is False
    assert decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY


def test_declared_degraded_mode_mapping_supplies_the_optional_delta_reason_and_effect() -> None:
    @dataclass(frozen=True)
    class _ManifestWithModes:
        port: str
        contract_version: str
        supported_capabilities: frozenset[str]
        degraded_modes: object

    manifest = _ManifestWithModes(
        port=EXECUTION_ENVIRONMENT,
        contract_version="1.0",
        supported_capabilities=frozenset({"a"}),
        degraded_modes=({"capability": "optional-x", "reason": "declared reason", "effect": "declared effect"},),
    )
    decision = decide_binding(
        manifest,
        _probe(("a",)),
        required_capabilities=("a",),
        optional_capabilities=("optional-x",),
    )
    delta = decision.capability_deltas[0]
    assert delta.capability == "optional-x"
    assert delta.reason == "declared reason"
    assert delta.effect == "declared effect"


def test_malformed_declared_degraded_modes_fall_back_to_the_computed_reason_and_generic_effect() -> None:
    @dataclass(frozen=True)
    class _ManifestWithModes:
        port: str
        contract_version: str
        supported_capabilities: frozenset[str]
        degraded_modes: object

    for raw_modes in (42, "not-a-collection", [{"capability": "optional-x"}], [object()]):
        manifest = _ManifestWithModes(
            port=EXECUTION_ENVIRONMENT,
            contract_version="1.0",
            supported_capabilities=frozenset({"a"}),
            degraded_modes=raw_modes,
        )
        decision = decide_binding(
            manifest,
            _probe(("a",)),
            required_capabilities=("a",),
            optional_capabilities=("optional-x",),
        )
        delta = decision.capability_deltas[0]
        assert delta.reason == DELTA_REASON_NOT_DECLARED
        assert "Optional capability" in delta.effect


def test_binding_refusal_message_names_the_actual_port_for_non_execution_environment_slots() -> None:
    decision = decide_binding(
        _manifest(("a",), port="tracker"),
        _probe(("a",), port="tracker"),
        required_capabilities=("a", "ticket.write"),
    )
    message = binding_refusal_message(decision)
    assert "tracker" in message
    assert "ticket.write" in message
    assert "execution environment" not in message
    for refusal_code in (
        REFUSAL_MISSING_REQUIRED_CAPABILITY,
        REFUSAL_PORT_MISMATCH,
        REFUSAL_CONTRACT_VERSION_MISMATCH,
        REFUSAL_PROBE_FAILED,
        REFUSAL_UNDECLARED_CAPABILITY,
        None,
    ):
        port_decision = BindingDecision(
            port="tracker",
            eligible=False,
            refusal_code=refusal_code,
            missing_required=("ticket.write",),
            capability_deltas=(),
            available_capabilities=frozenset(),
        )
        port_message = binding_refusal_message(port_decision)
        assert "tracker" in port_message
        assert "execution environment" not in port_message


def test_binding_refusal_message_names_port_capability_and_adapter_when_supplied() -> None:
    decision = BindingDecision(
        port="tracker",
        eligible=False,
        refusal_code=REFUSAL_MISSING_REQUIRED_CAPABILITY,
        missing_required=("ticket.write",),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    message = binding_refusal_message(decision, adapter_identity="linear")
    assert "port 'tracker'" in message
    assert "adapter 'linear'" in message
    assert "ticket.write" in message


def test_decision_ignores_adapter_identity_on_the_manifest() -> None:
    left = decide_binding(
        _manifest(("a",), adapter_identity="adapter-one"),
        _probe(("a",)),
        required_capabilities=("a",),
    )
    right = decide_binding(
        _manifest(("a",), adapter_identity="adapter-two-alias"),
        _probe(("a",)),
        required_capabilities=("a",),
    )
    assert left == right
