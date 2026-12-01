"""FAR-2933 — risk-tiered review content (entry 2).

Two halves are covered here:

* the deterministic decision support in
  :mod:`farna.core.library.risk_tiered_review` — the escalation floor, the
  ``max(classifier, floor)`` routing, the context routing table, the per-review
  cost model and the install-time tier→backend mapping;
* the shipped content — the risk classifier + output schema, the three reviewer
  tiers, the pipeline template that wires them behind a router, and the
  installable collection.

The routing is proven against the REAL engine function
:func:`farna.core.pipeline_engine.node_runner.make_router_node_fn` (a pure
decision function), so a guard that the shipped template declares is executed,
not just inspected. A drift-proof matrix asserts the router and the Python
``escalate_tier`` reach the same tier for every case.
"""

from __future__ import annotations

import copy
import json
from typing import Any, ClassVar
from unittest.mock import MagicMock

import jmespath
import pytest

from farna.core.library import risk_tiered_review as r
from farna.core.library_service import _seed_data
from farna.core.library_service.install import _build_bundle_from_pins, template_declares_triggers
from farna.core.pipeline_engine.executor import _seed_state
from farna.core.pipeline_engine.node_runner import make_router_node_fn

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: One representative protected path per escalation-floor category.
_PROTECTED_PATHS: dict[str, str] = {
    "auth": "backend/src/app/auth/login.py",
    "migrations": "backend/src/farna/db/migrations/0300_add_thing.py",
    "payments": "backend/src/billing/payments.py",
    "crypto": "backend/src/core/crypto/fernet_rotation.py",
    "infra": "deploy/fly/entrypoint.sh",
}

#: Real in-repo auth/secret file names that live OUTSIDE an ``auth/`` directory.
#: The floor must catch these by file name, not only by directory: a model can
#: otherwise downgrade a change to the auth route or a secret model below deep.
_REAL_REPO_PROTECTED_PATHS = [
    "backend/src/farna/api/routes/auth.py",
    "backend/src/farna/api/routes/org_login.py",
    "backend/src/farna/db/models/secret.py",
    "backend/src/farna/core/secret_patterns.py",
]

_SAFE_PATH = "docs/guides/getting-started.md"


def _route_tier(classifier_tier: str, changed_paths: list[str]) -> str:
    """Run the shipped router rules through the real engine and return the node id."""
    router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
    state: dict[str, Any] = {
        "output": {"tier": classifier_tier},
        "run_context": {"input": {"changed_paths": changed_paths}},
    }
    return router(state)


def _primitive_by_slug(slug: str) -> Any:
    matches = [p for p in _seed_data._BUILTIN_PRIMITIVES if p.slug == slug]
    assert len(matches) == 1, f"expected exactly one built-in with slug {slug!r}"
    return matches[0]


# ---------------------------------------------------------------------------
# Tier vocabulary
# ---------------------------------------------------------------------------


class TestTierVocabulary:
    def test_order_is_cheapest_to_most_thorough(self) -> None:
        assert r.tier_rank(r.TIER_LIGHT) < r.tier_rank(r.TIER_STANDARD)
        assert r.tier_rank(r.TIER_STANDARD) < r.tier_rank(r.TIER_DEEP)

    def test_max_tier_picks_the_highest_rank(self) -> None:
        assert r.max_tier(r.TIER_LIGHT, r.TIER_DEEP) == r.TIER_DEEP
        assert r.max_tier(r.TIER_DEEP, r.TIER_LIGHT) == r.TIER_DEEP
        assert r.max_tier(r.TIER_LIGHT, r.TIER_STANDARD) == r.TIER_STANDARD

    def test_unknown_tier_is_refused_loudly(self) -> None:
        with pytest.raises(ValueError, match="unknown review tier"):
            r.tier_rank("paranoid")

    def test_escalate_refuses_an_unknown_classifier_tier(self) -> None:
        with pytest.raises(ValueError, match="classifier returned unknown tier"):
            r.escalate_tier("paranoid", [_SAFE_PATH])


# ---------------------------------------------------------------------------
# Deterministic escalation floor
# ---------------------------------------------------------------------------


class TestEscalationFloor:
    @pytest.mark.parametrize(("category", "path"), sorted(_PROTECTED_PATHS.items()))
    def test_each_protected_category_is_detected(self, category: str, path: str) -> None:
        matches = r.classify_escalation_floor([path])
        assert matches, f"floor did not match {category} path {path!r}"
        assert category in {m.category for m in matches}

    @pytest.mark.parametrize("path", sorted(_PROTECTED_PATHS.values()))
    def test_protected_change_always_routes_deep_whatever_the_classifier_says(self, path: str) -> None:
        decision = r.escalate_tier(r.TIER_LIGHT, [path])
        assert decision.tier == r.TIER_DEEP

    def test_safe_change_does_not_match_the_floor(self) -> None:
        assert not r.classify_escalation_floor([_SAFE_PATH])
        decision = r.escalate_tier(r.TIER_LIGHT, [_SAFE_PATH])
        assert decision.floor_tier is None

    def test_matching_is_case_insensitive(self) -> None:
        assert r.classify_escalation_floor(["backend/src/app/AUTH/Login.py"])

    def test_rls_matches_rls_paths_but_not_unrelated_substrings(self) -> None:
        assert r.classify_escalation_floor(["backend/src/farna/db/rls.py"])
        assert r.classify_escalation_floor(["backend/src/farna/db/policies/rls"])
        assert not r.classify_escalation_floor(["frontend/src/utils/urls.ts"])

    def test_empty_paths_are_ignored(self) -> None:
        assert not r.classify_escalation_floor([])
        assert not r.classify_escalation_floor([""])

    def test_a_bare_string_path_is_refused_loudly(self) -> None:
        # The run contract is an ARRAY of paths; a bare string would crash the
        # JMESPath guard, so it is refused at the boundary rather than coerced.
        with pytest.raises(TypeError, match="not a bare string"):
            r.classify_escalation_floor("backend/src/app/auth/login.py")

    def test_a_non_string_path_element_is_refused_loudly(self) -> None:
        with pytest.raises(TypeError, match="entries must be strings"):
            r.classify_escalation_floor(["backend/src/app/auth/login.py", 123])

    def test_floor_tier_is_deep_only_when_something_matched(self) -> None:
        assert r.escalation_floor_tier(r.classify_escalation_floor(["db/migrations/0001.py"])) == r.TIER_DEEP
        assert r.escalation_floor_tier(r.classify_escalation_floor([_SAFE_PATH])) is None

    @pytest.mark.parametrize("path", _REAL_REPO_PROTECTED_PATHS)
    def test_real_repo_auth_and_secret_paths_are_floored(self, path: str) -> None:
        assert r.classify_escalation_floor([path]), f"floor did not match real repo path {path!r}"
        assert r.escalate_tier(r.TIER_LIGHT, [path]).tier == r.TIER_DEEP


# ---------------------------------------------------------------------------
# max(classifier, floor) routing
# ---------------------------------------------------------------------------

#: (classifier tier, changed paths, expected final tier)
_ROUTING_CASES: list[tuple[str, list[str], str]] = [
    (r.TIER_LIGHT, [_SAFE_PATH], r.TIER_LIGHT),
    (r.TIER_STANDARD, [_SAFE_PATH], r.TIER_STANDARD),
    (r.TIER_DEEP, [_SAFE_PATH], r.TIER_DEEP),
    (r.TIER_LIGHT, ["backend/src/app/auth/login.py"], r.TIER_DEEP),
    (r.TIER_STANDARD, ["backend/src/farna/db/migrations/0300_x.py"], r.TIER_DEEP),
    (r.TIER_DEEP, ["backend/src/billing/payments.py"], r.TIER_DEEP),
    (r.TIER_LIGHT, [], r.TIER_LIGHT),
    # A mixed-case protected path must floor exactly like the lower-case one.
    (r.TIER_LIGHT, ["backend/src/app/Auth/Login.py"], r.TIER_DEEP),
    (r.TIER_STANDARD, ["backend/src/farna/db/Migrations/0300_X.PY"], r.TIER_DEEP),
]


class TestEscalateTier:
    @pytest.mark.parametrize(("classifier", "paths", "expected"), _ROUTING_CASES)
    def test_final_tier_is_max_of_classifier_and_floor(self, classifier: str, paths: list[str], expected: str) -> None:
        assert r.escalate_tier(classifier, paths).tier == expected

    def test_model_may_raise_but_the_floor_never_lowers(self) -> None:
        raised = r.escalate_tier(r.TIER_DEEP, [_SAFE_PATH])
        assert raised.tier == r.TIER_DEEP
        floored = r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["auth"]])
        assert floored.tier == r.TIER_DEEP

    def test_escalated_flag_tracks_a_floor_raise(self) -> None:
        assert r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["auth"]]).escalated
        assert not r.escalate_tier(r.TIER_DEEP, [_SAFE_PATH]).escalated

    def test_reasons_carry_both_the_classifier_and_the_floor(self) -> None:
        decision = r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["migrations"]], classifier_reasons=["touches one file"])
        assert "touches one file" in decision.reasons
        assert r.ESCALATION_FLOOR[1].reason in decision.reasons

    def test_cost_follows_the_final_tier(self) -> None:
        decision = r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["payments"]])
        assert decision.cost.tier == r.TIER_DEEP
        assert decision.cost.model_role == r.TIER_MODEL_ROLES[r.TIER_DEEP].role

    def test_protected_change_never_below_deep_for_every_category(self) -> None:
        for path in _PROTECTED_PATHS.values():
            for classifier in r.TIER_ORDER:
                assert r.escalate_tier(classifier, [path]).tier == r.TIER_DEEP


# ---------------------------------------------------------------------------
# Router rules proven through the real engine function (drift-proof)
# ---------------------------------------------------------------------------


class TestReviewRouter:
    def test_guards_are_valid_jmespath(self) -> None:
        rules = r.build_review_router_rules()
        guarded = [rule for rule in rules if "guard" in rule]
        assert len(guarded) == 2
        for rule in guarded:
            assert jmespath.compile(rule["guard"]) is not None

    @pytest.mark.parametrize(("classifier", "paths", "expected"), _ROUTING_CASES)
    def test_router_and_escalate_tier_agree(self, classifier: str, paths: list[str], expected: str) -> None:
        routed_node = _route_tier(classifier, paths)
        assert routed_node == r.ROUTER_TARGET_NODES[expected]
        # Cross-check: the router and the Python decision reach the SAME tier.
        assert r.ROUTER_TARGET_NODES[r.escalate_tier(classifier, paths).tier] == routed_node

    def test_floor_forces_deep_over_a_confident_light_classifier(self) -> None:
        assert _route_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["auth"]]) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]
        assert _route_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["infra"]]) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]

    def test_router_floor_is_case_insensitive(self) -> None:
        # The Python floor lowers each path; the generated guard must agree for a
        # mixed-case protected path, or the router silently downgrades it.
        mixed = "backend/src/app/Auth/Login.py"
        assert _route_tier(r.TIER_LIGHT, [mixed]) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]
        assert r.ROUTER_TARGET_NODES[r.escalate_tier(r.TIER_LIGHT, [mixed]).tier] == _route_tier(r.TIER_LIGHT, [mixed])

    def test_missing_changed_paths_falls_through_to_the_classifier_tier(self) -> None:
        router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
        assert router({"output": {"tier": r.TIER_STANDARD}}) == r.ROUTER_TARGET_NODES[r.TIER_STANDARD]
        assert router({"output": {"tier": r.TIER_LIGHT}}) == r.ROUTER_TARGET_NODES[r.TIER_LIGHT]

    def test_malformed_changed_paths_never_crash_the_router(self) -> None:
        # The guard type-checks the value and each element, so a bare string or
        # a non-string element leaves the floor inert instead of raising.
        router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
        bare_string = {"output": {"tier": r.TIER_STANDARD}, "run_context": {"input": {"changed_paths": "backend/src/app/auth/x.py"}}}
        assert router(bare_string) == r.ROUTER_TARGET_NODES[r.TIER_STANDARD]
        mixed = {"output": {"tier": r.TIER_LIGHT}, "run_context": {"input": {"changed_paths": [123, {"x": 1}, "backend/src/app/Auth/x.py"]}}}
        assert router(mixed) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]
        non_string_only = {"output": {"tier": r.TIER_LIGHT}, "run_context": {"input": {"changed_paths": [123, {"x": 1}]}}}
        assert router(non_string_only) == r.ROUTER_TARGET_NODES[r.TIER_LIGHT]

    def test_router_has_a_default_rule(self) -> None:
        rules = r.build_review_router_rules()
        assert any(rule.get("default") for rule in rules)

    @pytest.mark.parametrize("path", _REAL_REPO_PROTECTED_PATHS)
    def test_router_floors_real_repo_auth_and_secret_paths(self, path: str) -> None:
        assert _route_tier(r.TIER_LIGHT, [path]) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]


class TestChangedPathsProducer:
    """The real run seed carries ``changed_paths`` from the input contract to the router.

    ``run_context.input.changed_paths`` is not invented by the router: the engine
    seeds ``run_context.input`` from the run's input payload, and the classifier's
    ``input_schema`` names ``changed_paths`` as required. These tests run the REAL
    ``_seed_state`` and then the REAL router, so the producer chain is executed
    end to end rather than mocked.
    """

    @staticmethod
    def _seeded_router_state(input_payload: dict[str, Any]) -> dict[str, Any]:
        snapshot = MagicMock()
        snapshot.run_context_defaults = {}
        snapshot.default_autonomy_level = None
        snapshot.max_autonomy_level = None
        state = _seed_state(snapshot, dict(input_payload))
        state["output"] = {"tier": r.TIER_LIGHT}
        return state

    def test_real_run_seed_supplies_changed_paths_to_the_router(self) -> None:
        changed = ["backend/src/app/Auth/Login.py"]
        state = self._seeded_router_state({"changed_paths": changed})
        assert state["run_context"]["input"]["changed_paths"] == changed
        router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
        assert router(state) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]

    def test_absent_changed_paths_leaves_the_floor_inert(self) -> None:
        state = self._seeded_router_state({"description": "no file list supplied"})
        router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
        assert router(state) == r.ROUTER_TARGET_NODES[r.TIER_LIGHT]

    def test_installed_contract_drives_the_floor_from_a_run_payload(self) -> None:
        # Prove the contract that REACHES an installed run: materialise the
        # collection, read the classifier NODE's persisted input contract, build
        # a run payload that satisfies it, then run the REAL seed + REAL router.
        collection = _primitive_by_slug(r.COLLECTION_SLUG)
        pins = [_primitive_by_slug(pin["slug"]) for pin in collection.content_json["manifest_pins"]]
        bundle = _build_bundle_from_pins(pins)
        classify_node = next(n for n in bundle["pipeline"]["graph_nodes_json"] if n.get("label") == "Risk Classifier")
        contract = classify_node["input_schema_json"]
        payload = {"changed_paths": ["backend/src/app/Auth/Login.py"]}
        assert set(contract["required"]) <= set(payload)
        state = self._seeded_router_state(payload)
        router = make_router_node_fn({"rules": r.build_review_router_rules()}, node_id=r.ROUTE_NODE_ID)
        assert router(state) == r.ROUTER_TARGET_NODES[r.TIER_DEEP]


# ---------------------------------------------------------------------------
# Context routing table
# ---------------------------------------------------------------------------


class TestContextRouting:
    def test_api_change_routes_api_contracts(self) -> None:
        ids = {ref.id for ref in r.route_context(["backend/src/farna/api/routes/pipelines.py"])}
        assert "api-contracts" in ids

    def test_frontend_change_routes_design_tokens(self) -> None:
        ids = {ref.id for ref in r.route_context(["frontend/src/views/PipelineListView.vue"])}
        assert "design-tokens" in ids

    def test_migration_change_routes_migration_and_rls_rules(self) -> None:
        ids = {ref.id for ref in r.route_context(["backend/src/farna/db/migrations/0300_x.py"])}
        assert "migration-rls" in ids

    def test_architecture_change_routes_adrs(self) -> None:
        ids = {ref.id for ref in r.route_context(["Repos/devtools/adr/050-x.md"])}
        assert "adr" in ids

    def test_multiple_files_of_one_kind_route_once(self) -> None:
        refs = r.route_context(["frontend/src/a.vue", "frontend/src/b.vue"])
        assert [ref.id for ref in refs].count("design-tokens") == 1

    def test_safe_change_routes_no_context(self) -> None:
        assert not r.route_context([_SAFE_PATH])


# ---------------------------------------------------------------------------
# Cost per review + route record
# ---------------------------------------------------------------------------


class TestCostAndRouteRecord:
    def test_cost_increases_with_the_tier(self) -> None:
        light = r.estimate_review_cost(r.TIER_LIGHT).estimated_usd
        standard = r.estimate_review_cost(r.TIER_STANDARD).estimated_usd
        deep = r.estimate_review_cost(r.TIER_DEEP).estimated_usd
        assert light < standard
        assert standard < deep

    def test_cost_model_covers_every_tier(self) -> None:
        assert set(r.COST_PER_REVIEW) == set(r.TIER_ORDER)
        assert set(r.TIER_MODEL_ROLES) == set(r.TIER_ORDER)

    def test_route_record_is_json_serialisable(self) -> None:
        record = r.build_route_record(r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["auth"]]))
        rendered = json.dumps(record)
        assert isinstance(rendered, str)

    def test_route_record_carries_tier_reasons_and_cost(self) -> None:
        decision = r.escalate_tier(r.TIER_LIGHT, [_PROTECTED_PATHS["crypto"]], classifier_reasons=["renamed a helper"])
        record = r.build_route_record(decision)
        assert record["tier"] == r.TIER_DEEP
        assert record["escalated"] is True
        assert "renamed a helper" in record["reasons"]
        assert record["cost"]["estimated_usd"] == r.estimate_review_cost(r.TIER_DEEP).estimated_usd

    def test_route_record_context_is_rendered(self) -> None:
        record = r.build_route_record(r.escalate_tier(r.TIER_STANDARD, ["frontend/src/a.vue"]))
        assert any(entry["id"] == "design-tokens" for entry in record["context"])


# ---------------------------------------------------------------------------
# Install-time tier → backend mapping (survives edits to the entry)
# ---------------------------------------------------------------------------


class TestTierBackendMapping:
    _BACKENDS: ClassVar[dict[str, str]] = {"light": "backend-cheap", "standard": "backend-mid", "deep": "backend-best"}

    def test_builds_a_complete_mapping(self) -> None:
        mapping = r.build_tier_backend_mapping(self._BACKENDS)
        assert mapping.backend_for(r.TIER_DEEP) == "backend-best"

    def test_install_config_round_trips(self) -> None:
        mapping = r.build_tier_backend_mapping(self._BACKENDS)
        config = mapping.to_install_config()
        assert r.INSTALL_CONFIG_KEY in config
        restored = r.tier_backend_mapping_from_install_config(config)
        assert restored.mapping == mapping.mapping

    def test_every_tier_requires_a_backend(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="missing backend"):
            r.build_tier_backend_mapping({"light": "b", "standard": "c"})

    def test_unknown_tier_is_refused(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="unknown review tier"):
            r.build_tier_backend_mapping({**self._BACKENDS, "paranoid": "x"})

    def test_empty_backend_id_is_refused(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="empty backend id"):
            r.build_tier_backend_mapping({"light": "b", "standard": "  ", "deep": "d"})

    def test_non_string_backend_value_is_refused_not_coerced_to_none(self) -> None:
        # A persisted ``null`` backend value must fail loudly, not become the
        # literal backend id "None" via str() coercion.
        config = {"tier_backend_mapping": {"light": "b", "standard": None, "deep": "d"}, "model_roles": {}}
        with pytest.raises(r.TierBackendMappingError, match="non-string backend id"):
            r.tier_backend_mapping_from_install_config(config)

    def test_mapping_survives_edits_to_the_entry(self) -> None:
        mapping = r.build_tier_backend_mapping(self._BACKENDS)
        entry = copy.deepcopy(r.REVIEW_TIER_COLLECTION)
        # Simulate someone editing the entry content after install.
        entry["tier_backend_mapping"]["model_roles"]["light"] = "tampered"
        entry["tier_backend_mapping"]["requires"] = ["light"]
        # The install-scoped mapping is its own object; entry edits never reach it.
        assert mapping.mapping == self._BACKENDS
        assert mapping.backend_for(r.TIER_LIGHT) == "backend-cheap"

    def test_entry_ships_roles_not_backends(self) -> None:
        roles = r.REVIEW_TIER_COLLECTION["tier_backend_mapping"]["model_roles"]
        assert set(roles) == set(r.TIER_ORDER)
        for role in roles.values():
            assert role in {"cheap", "mid", "best"}

    # -- FAR-2958: the install-time capture of the mapping ------------------

    def test_entry_two_declares_the_mapping_step(self) -> None:
        assert r.entry_declares_tier_backend_mapping(r.REVIEW_TIER_COLLECTION)

    def test_an_entry_without_the_step_declares_nothing(self) -> None:
        assert not r.entry_declares_tier_backend_mapping({"graph_nodes": []})
        assert not r.entry_declares_tier_backend_mapping(None)

    def test_install_accepts_a_partial_mapping(self) -> None:
        """An operator may install before every tier is bound; readiness names the rest."""
        mapping = r.build_install_tier_backend_mapping({"light": "backend-cheap", "deep": "backend-best"})
        assert mapping.mapping == {"light": "backend-cheap", "deep": "backend-best"}
        assert r.unmapped_review_tiers(mapping.to_install_config()) == (r.TIER_STANDARD,)

    def test_install_refuses_an_unknown_tier(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="unknown review tier"):
            r.build_install_tier_backend_mapping({"light": "b", "paranoid": "x"})

    def test_install_refuses_a_blank_backend_id(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="empty backend id"):
            r.build_install_tier_backend_mapping({"light": "  "})

    def test_install_keeps_the_model_roles_on_the_record(self) -> None:
        mapping = r.build_install_tier_backend_mapping(self._BACKENDS)
        config = mapping.to_install_config()
        assert config["model_roles"] == {tier: r.TIER_MODEL_ROLES[tier].role for tier in r.TIER_ORDER}

    def test_an_entry_without_the_step_reports_no_unbound_tiers(self) -> None:
        """A partial-looking config on an install with no mapping step is not applicable."""
        assert not r.unmapped_review_tiers({})
        assert not r.unmapped_review_tiers({"schemas": {}})

    def test_no_bound_tier_is_named_for_an_empty_mapping(self) -> None:
        empty = r.build_install_tier_backend_mapping(None)
        assert r.unmapped_review_tiers(empty.to_install_config()) == r.TIER_ORDER

    def test_a_non_string_persisted_value_counts_as_unbound(self) -> None:
        """A corrupt/hand-edited record must read as unbound, never as bound."""
        config = {r.INSTALL_CONFIG_KEY: {"light": "b", "standard": None, "deep": "d"}}
        assert r.unmapped_review_tiers(config) == (r.TIER_STANDARD,)

    def test_a_non_mapping_persisted_config_counts_as_unbound(self) -> None:
        """A corrupt record whose mapping value is not an object names every tier."""
        config = {r.INSTALL_CONFIG_KEY: "not-a-mapping"}
        assert r.unmapped_review_tiers(config) == r.TIER_ORDER

    def test_backend_for_refuses_an_unbound_tier(self) -> None:
        mapping = r.build_install_tier_backend_mapping({"light": "b"})
        with pytest.raises(r.TierBackendMappingError, match="no backend bound"):
            mapping.backend_for(r.TIER_DEEP)


# ---------------------------------------------------------------------------
# Content integrity
# ---------------------------------------------------------------------------


class TestContentIntegrity:
    def test_schema_requires_tier_and_reasons(self) -> None:
        required = set(r.RISK_VERDICT_SCHEMA["required"])
        assert {"tier", "classifier_tier", "reasons"} <= required

    def test_classifier_prompt_states_the_floor_for_every_category(self) -> None:
        prompt = r.RISK_CLASSIFIER_AGENT["prompt_template"]
        for rule in r.ESCALATION_FLOOR:
            assert rule.category in prompt

    def test_pipeline_has_a_router_and_three_tier_nodes(self) -> None:
        nodes = r.REVIEW_TIER_PIPELINE["graph_nodes"]
        routers = [n for n in nodes if n["node_type"] == "router"]
        assert len(routers) == 1
        node_ids = {n["id"] for n in nodes}
        assert set(r.ROUTER_TARGET_NODES.values()) <= node_ids

    def test_router_targets_the_three_tiers_with_a_default(self) -> None:
        router = next(n for n in r.REVIEW_TIER_PIPELINE["graph_nodes"] if n["node_type"] == "router")
        targets = {rule.get("target") for rule in router["router_config"]["rules"]}
        assert set(r.ROUTER_TARGET_NODES.values()) <= targets
        assert any(rule.get("default") for rule in router["router_config"]["rules"])

    def test_classifier_node_carries_the_output_schema(self) -> None:
        classifier = next(n for n in r.REVIEW_TIER_PIPELINE["graph_nodes"] if n["id"] == r.CLASSIFY_NODE_ID)
        assert classifier["output_schema_json"]["required"]

    def test_classifier_input_contract_survives_materialisation(self) -> None:
        # The reviewer's gap: the embedded-agent dict ``input_schema`` is dropped
        # at install, so the template-dict assertion was vacuous. The contract is
        # carried on the graph NODE and must survive ``_build_bundle_from_pins``.
        collection = _primitive_by_slug(r.COLLECTION_SLUG)
        pins = [_primitive_by_slug(pin["slug"]) for pin in collection.content_json["manifest_pins"]]
        bundle = _build_bundle_from_pins(pins)
        classify_node = next(n for n in bundle["pipeline"]["graph_nodes_json"] if n.get("label") == "Risk Classifier")
        schema = classify_node["input_schema_json"]
        assert "changed_paths" in schema["required"]
        assert schema["properties"]["changed_paths"]["type"] == "array"
        assert schema["properties"]["changed_paths"]["items"] == {"type": "string"}

    @pytest.mark.parametrize(
        ("tier", "needle"),
        [
            (r.TIER_LIGHT, "LIGHT tier"),
            (r.TIER_STANDARD, "STANDARD tier"),
            (r.TIER_DEEP, "DEEP tier"),
        ],
    )
    def test_reviewer_prompts_describe_their_depth(self, tier: str, needle: str) -> None:
        assert needle in r.REVIEWER_AGENTS[tier]["prompt_template"]

    def test_deep_reviewer_is_adversarial_with_full_context(self) -> None:
        prompt = r.REVIEWER_AGENTS[r.TIER_DEEP]["prompt_template"]
        assert "ADVERSARIAL" in prompt
        assert "FULL context" in prompt

    def test_collection_pins_the_schema_and_pipeline(self) -> None:
        slugs = {pin["slug"] for pin in r.REVIEW_TIER_COLLECTION["manifest_pins"]}
        assert slugs == {r.SCHEMA_SLUG, r.PIPELINE_SLUG}

    def test_collection_ships_floor_context_and_cost(self) -> None:
        collection = r.REVIEW_TIER_COLLECTION
        assert {entry["category"] for entry in collection["escalation_floor"]} == set(r.PROTECTED_CATEGORIES)
        assert collection["context_routing_table"]
        assert set(collection["cost_per_review"]) == set(r.TIER_ORDER)


# ---------------------------------------------------------------------------
# Seed registration + materialisation (pure, no DB)
# ---------------------------------------------------------------------------


class TestSeedRegistration:
    def test_every_content_primitive_is_registered(self) -> None:
        expected = [
            (r.SCHEMA_SLUG, "schema"),
            (r.CLASSIFIER_AGENT_SLUG, "agent"),
            (r.REVIEWER_AGENT_SLUGS[r.TIER_LIGHT], "agent"),
            (r.REVIEWER_AGENT_SLUGS[r.TIER_STANDARD], "agent"),
            (r.REVIEWER_AGENT_SLUGS[r.TIER_DEEP], "agent"),
            (r.PIPELINE_SLUG, "pipeline_template"),
            (r.COLLECTION_SLUG, "library_collection"),
        ]
        for slug, primitive_type in expected:
            primitive = _primitive_by_slug(slug)
            assert primitive.primitive_type == primitive_type

    def test_collection_is_published(self) -> None:
        assert _primitive_by_slug(r.COLLECTION_SLUG).status == "published"

    def test_pins_resolve_within_the_builtin_registry(self) -> None:
        collection = _primitive_by_slug(r.COLLECTION_SLUG)
        known = {(p.slug, p.version) for p in _seed_data._BUILTIN_PRIMITIVES}
        for pin in collection.content_json["manifest_pins"]:
            assert (pin["slug"], pin["version"]) in known

    def test_pipeline_declares_no_triggers(self) -> None:
        assert not template_declares_triggers(_primitive_by_slug(r.PIPELINE_SLUG).content_json)

    def test_builtin_ids_and_slugs_are_unique(self) -> None:
        ids = [p.id for p in _seed_data._BUILTIN_PRIMITIVES]
        assert len(ids) == len(set(ids))
        keys = [(p.primitive_type, p.slug) for p in _seed_data._BUILTIN_PRIMITIVES]
        assert len(keys) == len(set(keys))


class TestMaterialisation:
    def test_collection_materialises_a_routed_pipeline(self) -> None:
        collection = _primitive_by_slug(r.COLLECTION_SLUG)
        pins = [_primitive_by_slug(pin["slug"]) for pin in collection.content_json["manifest_pins"]]
        bundle = _build_bundle_from_pins(pins)
        graph_nodes = bundle["pipeline"]["graph_nodes_json"]
        router = next(n for n in graph_nodes if n.get("node_type") == "router")
        node_ids = {n["id"] for n in graph_nodes}
        targets = {rule.get("target") for rule in router["router_config"]["rules"]}
        # Router rule targets are remapped to the freshly materialised node ids.
        assert targets <= node_ids
        assert len(bundle["agents"]) == 4
        assert len(bundle["schemas"]) == 1
