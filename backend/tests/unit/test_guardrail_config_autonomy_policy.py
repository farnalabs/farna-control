"""Unit tests for the FAR-1176 autonomy policy schema in guardrail config-as-code.

Covers the policy DTO defaults/validation, YAML parse/dump round-trip, the
content hash (default policy excluded for pre-S2 compatibility, non-default
included), the dedicated policy hash, diff reporting, the applied-snapshot pin
reader and drift detection with a non-default policy.
"""

from __future__ import annotations

import uuid

import pytest

from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.guardrails import GuardrailConfigError
from farna.core.guardrails.config import (
    AutonomyPolicy,
    AutonomyPolicyThresholds,
    AutonomySampleMinimums,
    GuardrailConfigSet,
    GuardrailPin,
    build_config_set_from_definitions,
    check_guardrail_drift,
    config_item_from_engine_definition,
    diff_config_sets,
    dump_config_set,
    hash_autonomy_policy,
    hash_config_set,
    load_config_set,
    pin_autonomy_policy,
    to_check_config,
)

_ORG_ID = uuid.uuid4()

_BASE_YAML = """
version: 1
guardrails:
  - id: no-aws-keys
    name: Block AWS keys
    action: block
    detection:
      type: regex
      pattern: 'AKIA[0-9A-Z]{16}'
      field: body
"""

_POLICY_YAML = """
version: 1
guardrails:
  - id: no-aws-keys
    name: Block AWS keys
    action: block
    detection:
      type: regex
      pattern: 'AKIA[0-9A-Z]{16}'
      field: body
autonomy_policy:
  rolling_window_days: 14
  baseline_window_days: 21
  thresholds:
    persistent_violation_rate: 0.2
    evasion_drift_margin: 0.1
    escape_rate: 0.3
    human_rejection_rate: 0.4
  sample_minimums:
    persistent_violation_corrections: 5
    evasion_guarded_runs: 6
    escape_bypassed_runs: 7
    fired_gate_decisions: 8
  cooldown_days: 5
  hysteresis_clean_gates: 3
"""

_DEFAULT_POLICY_YAML = """
version: 1
guardrails: []
autonomy_policy:
  rolling_window_days: 30
  baseline_window_days: 30
  thresholds:
    persistent_violation_rate: 0.10
    evasion_drift_margin: 0.05
    escape_rate: 0.05
    human_rejection_rate: 0.20
  sample_minimums:
    persistent_violation_corrections: 20
    evasion_guarded_runs: 20
    escape_bypassed_runs: 10
    fired_gate_decisions: 10
  cooldown_days: 14
  hysteresis_clean_gates: 10
"""


def _definitions(config_sets: list[GuardrailConfigSet]) -> list[CheckDefinition]:
    definitions: list[CheckDefinition] = []
    for config_set in config_sets:
        for item in config_set.guardrails:
            definitions.append(
                CheckDefinition(
                    id=uuid.uuid4(),
                    org_id=_ORG_ID,
                    name=item.id,
                    check_type=CheckType.GUARDRAIL,
                    config=to_check_config(
                        item,
                        max_guardrails_per_node=config_set.max_guardrails_per_node,
                        guardrail_timeout_seconds=config_set.guardrail_timeout_seconds,
                    ),
                    failure_behaviour="warn",
                )
            )
    return definitions


def _pin(snapshot_yaml: str, *, applied_hash: str | None) -> GuardrailPin:
    return GuardrailPin(
        org_id=_ORG_ID,
        applied_hash=applied_hash,
        serialized_snapshot=snapshot_yaml,
        status="clean",
    )


class TestPolicySchema:
    def test_defaults(self) -> None:
        policy = AutonomyPolicy()
        assert policy.rolling_window_days == 30
        assert policy.baseline_window_days == 30
        assert policy.thresholds == AutonomyPolicyThresholds()
        assert policy.sample_minimums == AutonomySampleMinimums()
        assert policy.cooldown_days == 14
        assert policy.hysteresis_clean_gates == 10

    def test_yaml_parses_all_fields(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        policy = config_set.autonomy_policy
        assert policy.rolling_window_days == 14
        assert policy.baseline_window_days == 21
        assert policy.thresholds.persistent_violation_rate == pytest.approx(0.2)
        assert policy.thresholds.evasion_drift_margin == pytest.approx(0.1)
        assert policy.thresholds.escape_rate == pytest.approx(0.3)
        assert policy.thresholds.human_rejection_rate == pytest.approx(0.4)
        assert policy.sample_minimums.persistent_violation_corrections == 5
        assert policy.sample_minimums.evasion_guarded_runs == 6
        assert policy.sample_minimums.escape_bypassed_runs == 7
        assert policy.sample_minimums.fired_gate_decisions == 8
        assert policy.cooldown_days == 5
        assert policy.hysteresis_clean_gates == 3

    def test_absent_policy_block_uses_defaults(self) -> None:
        config_set = load_config_set(_BASE_YAML)
        assert config_set.autonomy_policy == AutonomyPolicy()

    def test_invalid_policy_values_rejected(self) -> None:
        bad_threshold = _POLICY_YAML.replace("persistent_violation_rate: 0.2", "persistent_violation_rate: 1.5")
        with pytest.raises(GuardrailConfigError):
            load_config_set(bad_threshold)
        bad_window = _POLICY_YAML.replace("rolling_window_days: 14", "rolling_window_days: 0")
        with pytest.raises(GuardrailConfigError):
            load_config_set(bad_window)
        bad_minimum = _POLICY_YAML.replace("fired_gate_decisions: 8", "fired_gate_decisions: 0")
        with pytest.raises(GuardrailConfigError):
            load_config_set(bad_minimum)

    def test_dump_round_trip_preserves_policy(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        dumped = dump_config_set(config_set)
        reloaded = load_config_set(dumped)
        assert reloaded.autonomy_policy == config_set.autonomy_policy
        assert hash_config_set(reloaded) == hash_config_set(config_set)


class TestHashing:
    def test_default_policy_is_excluded_from_content_hash(self) -> None:
        legacy = load_config_set(_BASE_YAML)
        policy_block = _DEFAULT_POLICY_YAML.replace("version: 1\nguardrails: []\n", "")
        explicit_default = load_config_set(_BASE_YAML + policy_block)
        assert hash_config_set(legacy) == hash_config_set(explicit_default)

    def test_non_default_policy_changes_content_hash(self) -> None:
        base = load_config_set(_BASE_YAML)
        with_policy = load_config_set(_POLICY_YAML)
        assert hash_config_set(base) != hash_config_set(with_policy)

    def test_policy_hash_is_stable_sha256(self) -> None:
        policy = load_config_set(_POLICY_YAML).autonomy_policy
        first = hash_autonomy_policy(policy)
        second = hash_autonomy_policy(AutonomyPolicy.model_validate(policy.model_dump()))
        assert first == second
        assert len(first) == 64
        int(first, 16)
        assert first != hash_autonomy_policy(AutonomyPolicy())


class TestDiff:
    def test_policy_change_appears_in_diff(self) -> None:
        current = load_config_set(_BASE_YAML)
        proposed = load_config_set(_POLICY_YAML)
        changes = diff_config_sets(current, proposed)
        policy_changes = [change for change in changes if change.id == "autonomy_policy"]
        assert len(policy_changes) == 1
        change = policy_changes[0]
        assert change.action == "update"
        assert change.name == "Autonomy policy"
        assert change.old_hash == hash_autonomy_policy(AutonomyPolicy())
        assert change.new_hash == hash_autonomy_policy(proposed.autonomy_policy)

    def test_identical_policy_produces_no_policy_change(self) -> None:
        current = load_config_set(_POLICY_YAML)
        proposed = load_config_set(_POLICY_YAML)
        assert not diff_config_sets(current, proposed)

    def test_guardrail_only_change_does_not_report_policy_change(self) -> None:
        current = load_config_set(_BASE_YAML)
        proposed = load_config_set(_BASE_YAML.replace("AKIA[0-9A-Z]{16}", "SK-[0-9A-Z]{24}"))
        changes = diff_config_sets(current, proposed)
        assert len(changes) == 1
        assert changes[0].id == "no-aws-keys"


class TestPinAndDrift:
    def test_pin_autonomy_policy_reads_applied_snapshot(self) -> None:
        pin = _pin(_POLICY_YAML, applied_hash=hash_config_set(load_config_set(_POLICY_YAML)))
        assert pin_autonomy_policy(pin).rolling_window_days == 14

    def test_pin_autonomy_policy_defaults_when_absent_or_malformed(self) -> None:
        assert pin_autonomy_policy(None) == AutonomyPolicy()
        assert pin_autonomy_policy(_pin("", applied_hash=None)) == AutonomyPolicy()
        assert pin_autonomy_policy(_pin("not: [valid", applied_hash=None)) == AutonomyPolicy()

    def test_non_default_policy_does_not_read_as_drift(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        definitions = _definitions([config_set])
        pin = _pin(_POLICY_YAML, applied_hash=hash_config_set(config_set))
        assert check_guardrail_drift(definitions, pin) is False

    def test_live_row_change_with_non_default_policy_is_drift(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        pin = _pin(_POLICY_YAML, applied_hash=hash_config_set(config_set))
        mutated = load_config_set(_POLICY_YAML.replace("action: block", "action: warn"))
        assert check_guardrail_drift(_definitions([mutated]), pin) is True

    def test_legacy_pin_without_policy_still_reads_clean(self) -> None:
        config_set = load_config_set(_BASE_YAML)
        definitions = _definitions([config_set])
        pin = _pin(_BASE_YAML, applied_hash=hash_config_set(config_set))
        assert check_guardrail_drift(definitions, pin) is False

    def test_build_config_set_from_definitions_restores_policy(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        rebuilt = build_config_set_from_definitions(_definitions([config_set]), autonomy_policy=config_set.autonomy_policy)
        assert rebuilt.autonomy_policy == config_set.autonomy_policy
        assert hash_config_set(rebuilt) == hash_config_set(config_set)

    def test_rebuilt_without_policy_uses_default(self) -> None:
        config_set = load_config_set(_POLICY_YAML)
        rebuilt = build_config_set_from_definitions(_definitions([config_set]))
        assert rebuilt.autonomy_policy == AutonomyPolicy()

    def test_rebuild_definitions_round_trip_helper_unchanged(self) -> None:
        # Sanity: the existing config item <-> engine definition round trip is
        # untouched by the policy field.
        config_set = load_config_set(_POLICY_YAML)
        item = config_set.guardrails[0]
        engine = CheckDefinition(
            id=uuid.uuid4(),
            org_id=_ORG_ID,
            name=item.id,
            check_type=CheckType.GUARDRAIL,
            config=to_check_config(item),
            failure_behaviour="warn",
        )
        rebuilt_item = config_item_from_engine_definition(engine)
        assert rebuilt_item.id == item.id
        assert rebuilt_item.action == item.action


def test_autonomy_policy_is_part_of_the_pinned_snapshot_round_trip() -> None:
    config_set = load_config_set(_POLICY_YAML)
    pin = GuardrailPin(
        org_id=_ORG_ID,
        applied_hash=hash_config_set(config_set),
        serialized_snapshot=dump_config_set(config_set),
        status="clean",
    )
    restored = pin_autonomy_policy(pin)
    assert restored == config_set.autonomy_policy
    assert restored.rolling_window_days == 14
