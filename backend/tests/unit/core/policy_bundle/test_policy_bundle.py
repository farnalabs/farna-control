"""Unit tests for the read-only policy bundle contract."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from farna.core.policy_bundle import (
    POLICY_BUNDLE_SCHEMA,
    BakedPolicyBundle,
    PolicyBundleDigestMismatchError,
    PolicyBundleFormatError,
    PolicyBundleNotReadOnlyError,
    PolicyBundlePin,
    PolicyBundlePinFormatError,
    PolicyOutcome,
    PolicyRule,
    compute_policy_bundle_digest,
    control_plane_policy_bundle_pin,
    load_baked_bundle,
    parse_baked_bundle,
)
from farna.core.policy_decision.authoring import PolicyBundle, PolicyBundleAuthoringError, author_policy_bundle, bake_policy_bundle


def _bundle():
    return author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(
            PolicyRule(rule_id="allow-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),
            PolicyRule(rule_id="deny-egress", action="model.egress", effect=PolicyOutcome.DENY, description="deny by default"),
        ),
    )


def test_bundle_digest_is_deterministic_and_changes_with_content() -> None:
    bundle = _bundle()
    same = _bundle()
    changed = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.2",
        rules=bundle.rules,
    )
    assert bundle.digest == same.digest
    assert len(bundle.digest) == 64
    assert changed.digest != bundle.digest


def test_baked_bundle_round_trips_through_verify() -> None:
    bundle = _bundle()
    baked = parse_baked_bundle(bundle.to_baked_bytes(), expected_digest=bundle.digest)
    assert baked.bundle_id == "floor-bundle"
    assert baked.version == "2026.12.1"
    assert baked.digest == bundle.digest
    assert baked.rules == bundle.rules


def test_parse_rejects_tampered_digest() -> None:
    bundle = _bundle()
    payload = json.loads(bundle.to_baked_bytes())
    payload["rules"][0]["effect"] = "deny"
    with pytest.raises(PolicyBundleDigestMismatchError):
        parse_baked_bundle(json.dumps(payload).encode("utf-8"))


def test_parse_rejects_mismatched_expected_digest() -> None:
    bundle = _bundle()
    with pytest.raises(PolicyBundleDigestMismatchError):
        parse_baked_bundle(bundle.to_baked_bytes(), expected_digest="0" * 64)


def test_parse_rejects_invalid_documents() -> None:
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(b"not json")
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(b"[]")
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(json.dumps({"schema": "other"}).encode("utf-8"))


def test_parse_rejects_duplicate_rule_ids_and_unknown_effects() -> None:
    rules = [
        {"rule_id": "dup", "action": "sandbox.dispatch", "effect": "allow", "description": ""},
        {"rule_id": "dup", "action": "model.egress", "effect": "deny", "description": ""},
    ]
    payload = {
        "schema": POLICY_BUNDLE_SCHEMA,
        "bundle_id": "b",
        "version": "1",
        "digest": "0" * 64,
        "rules": rules,
    }
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(json.dumps(payload).encode("utf-8"))
    bad_effect = dict(payload)
    bad_effect["rules"] = [{"rule_id": "r1", "action": "sandbox.dispatch", "effect": "maybe", "description": ""}]
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(json.dumps(bad_effect).encode("utf-8"))


def test_load_baked_bundle_reads_file_and_missing_file_fails_closed(tmp_path: Path) -> None:
    bundle = _bundle()
    path = tmp_path / "bundle.json"
    path.write_bytes(bundle.to_baked_bytes())
    loaded = load_baked_bundle(path, expected_digest=bundle.digest)
    assert loaded.digest == bundle.digest
    with pytest.raises(PolicyBundleFormatError):
        load_baked_bundle(tmp_path / "missing.json")


def test_baked_bundle_rejects_assignment_and_direct_construction_mismatch() -> None:
    bundle = _bundle()
    baked = parse_baked_bundle(bundle.to_baked_bytes())
    assert dataclasses.is_dataclass(baked)
    with pytest.raises(dataclasses.FrozenInstanceError):
        baked.version = "tampered"  # type: ignore[misc]
    with pytest.raises(PolicyBundleDigestMismatchError):
        BakedPolicyBundle(bundle_id=bundle.bundle_id, version=bundle.version, digest="0" * 64, rules=bundle.rules)
    with pytest.raises(PolicyBundleFormatError):
        BakedPolicyBundle(bundle_id=bundle.bundle_id, version=bundle.version, digest=bundle.digest, rules=("not-a-rule",))  # type: ignore[arg-type]
    rule = PolicyRule(rule_id="dup", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    with pytest.raises(PolicyBundleFormatError):
        parse_baked_bundle(
            json.dumps(
                {
                    "schema": POLICY_BUNDLE_SCHEMA,
                    "bundle_id": "b",
                    "version": "1",
                    "digest": compute_policy_bundle_digest(bundle_id="b", version="1", rules=(rule, rule)),
                    "rules": [rule.canonical_dict(), rule.canonical_dict()],
                }
            ).encode("utf-8")
        )


def test_rule_validation_and_canonical_dict() -> None:
    rule = PolicyRule(rule_id="r1", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    assert rule.canonical_dict() == {"action": "sandbox.dispatch", "description": "", "effect": "allow", "rule_id": "r1"}
    with pytest.raises(PolicyBundleFormatError):
        PolicyRule(rule_id="", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    with pytest.raises(PolicyBundleFormatError):
        PolicyRule(rule_id="r1", action="sandbox.dispatch", effect="allow")  # type: ignore[arg-type]


def test_baked_bundle_rejects_non_tuple_rules_and_duplicate_rule_ids() -> None:
    rule = PolicyRule(rule_id="dup", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    with pytest.raises(PolicyBundleFormatError, match="rules must be a tuple"):
        BakedPolicyBundle(bundle_id="b", version="1", digest="x", rules=[rule])  # type: ignore[arg-type]
    with pytest.raises(PolicyBundleFormatError, match="duplicate policy rule id"):
        BakedPolicyBundle(bundle_id="b", version="1", digest="0" * 64, rules=(rule, rule))


def test_parse_rejects_missing_fields_and_malformed_rules() -> None:
    base = {"schema": POLICY_BUNDLE_SCHEMA, "bundle_id": "b", "version": "1", "digest": "0" * 64, "rules": []}
    missing_bundle_id = {key: value for key, value in base.items() if key != "bundle_id"}
    with pytest.raises(PolicyBundleFormatError, match="bundle_id"):
        parse_baked_bundle(json.dumps(missing_bundle_id).encode("utf-8"))
    not_a_list = {**base, "rules": {"rule_id": "r1"}}
    with pytest.raises(PolicyBundleFormatError, match="must be a list"):
        parse_baked_bundle(json.dumps(not_a_list).encode("utf-8"))
    not_an_object = {**base, "rules": [42]}
    with pytest.raises(PolicyBundleFormatError, match="must be an object"):
        parse_baked_bundle(json.dumps(not_an_object).encode("utf-8"))
    bad_description = {
        **base,
        "rules": [{"rule_id": "r1", "action": "sandbox.dispatch", "effect": "allow", "description": 7}],
    }
    with pytest.raises(PolicyBundleFormatError, match="description must be a string"):
        parse_baked_bundle(json.dumps(bad_description).encode("utf-8"))


def test_authored_bundle_rejects_non_tuple_rules_and_non_rule_entries() -> None:
    rule = PolicyRule(rule_id="r1", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    with pytest.raises(PolicyBundleAuthoringError, match="rules must be a tuple"):
        PolicyBundle(bundle_id="b", version="1", rules=[rule])  # type: ignore[arg-type]
    with pytest.raises(PolicyBundleAuthoringError, match="PolicyRule instances"):
        PolicyBundle(bundle_id="b", version="1", rules=("not-a-rule",))  # type: ignore[arg-type]


def test_bake_policy_bundle_returns_verifiable_bytes() -> None:
    bundle = _bundle()
    baked = bake_policy_bundle(bundle)
    assert baked == bundle.to_baked_bytes()
    assert parse_baked_bundle(baked, expected_digest=bundle.digest).digest == bundle.digest


def test_compute_digest_covers_rule_order() -> None:
    first_rule = PolicyRule(rule_id="r1", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    second_rule = PolicyRule(rule_id="r2", action="model.egress", effect=PolicyOutcome.DENY)
    forward = compute_policy_bundle_digest(bundle_id="b", version="1", rules=(first_rule, second_rule))
    reversed_digest = compute_policy_bundle_digest(bundle_id="b", version="1", rules=(second_rule, first_rule))
    assert forward == compute_policy_bundle_digest(bundle_id="b", version="1", rules=(first_rule, second_rule))
    assert forward != reversed_digest


def test_policy_bundle_pin_round_trips_and_rejects_mutable_or_malformed_pins() -> None:
    pin = control_plane_policy_bundle_pin()
    assert pin.read_only is True
    assert pin.artefact == "baked"
    assert pin.adapter_digest == f"sha256:{pin.digest}"
    assert PolicyBundlePin.from_dict(pin.to_dict()) == pin
    payload = pin.to_dict()
    with pytest.raises(PolicyBundleNotReadOnlyError):
        PolicyBundlePin(bundle_id="b", version="1", digest="0" * 64, read_only=False)
    with pytest.raises(PolicyBundleNotReadOnlyError):
        PolicyBundlePin(bundle_id="b", version="1", digest="0" * 64, artefact="writable")
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin(bundle_id="b", version="1", digest="not-a-digest")
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin(bundle_id="", version="1", digest="0" * 64)
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin(bundle_id="b", version=" ", digest="0" * 64)
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({key: value for key, value in payload.items() if key != "schema"})
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({**payload, "schema": "wrong"})
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({**payload, "bundle_id": ""})
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({**payload, "version": " "})
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({**payload, "digest": "0" * 63})
    with pytest.raises(PolicyBundlePinFormatError):
        PolicyBundlePin.from_dict({**payload, "artefact": 3})
    with pytest.raises(PolicyBundleNotReadOnlyError):
        PolicyBundlePin.from_dict({**payload, "read_only": False})
