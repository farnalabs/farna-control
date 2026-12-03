"""FAR-2934 — branch-fixer content (entry 3).

Two halves are covered here:

* the deterministic decision support in
  :mod:`farna.core.library.branch_fixer` — the push_mode enum, the
  failure-class attempt budgets, the no-test-edits and footprint guards, the
  escalation record and the router-rule generation;
* the shipped content — the failure classifier, the fixer, the guard nodes, the
  same-branch and new-branch write paths, the escalation record schema, the
  pipeline template and the installable collection.

The routing is proven against the REAL engine function
:func:`farna.core.pipeline_engine.node_runner.make_router_node_fn` (a pure
decision function), so a guard the shipped template declares is executed, not
just inspected. A drift-proof matrix asserts the router and the Python guard
functions reach the same decision.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

import jmespath
import pytest

from farna.core.library import branch_fixer as b
from farna.core.library_service import _seed_data
from farna.core.library_service.install import _build_bundle_from_pins, template_declares_triggers
from farna.core.pipeline_engine.executor import _seed_state
from farna.core.pipeline_engine.node_runner import make_router_node_fn

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _primitive_by_slug(slug: str) -> Any:
    matches = [p for p in _seed_data._BUILTIN_PRIMITIVES if p.slug == slug]
    assert len(matches) == 1, f"expected exactly one built-in with slug {slug!r}"
    return matches[0]


def _run_router(rules: list[dict[str, Any]], state: dict[str, Any]) -> str:
    router = make_router_node_fn({"rules": rules}, node_id="guard")
    return router(state)


def _budget_state(failure_class: b.FailureClass, attempts_used: int) -> dict[str, Any]:
    return {
        "output": {"failure_class": failure_class.value},
        "run_context": {"input": {"attempts_used": attempts_used}},
    }


def _change_state(failure_class: b.FailureClass, changed_paths: list[str], **input_extra: Any) -> dict[str, Any]:
    return {
        "output": {"failure_class": failure_class.value, "changed_paths": changed_paths},
        "run_context": {"input": {"attempts_used": 0, **input_extra}},
    }


_SAFE_PATH = "backend/src/farna/api/routes/pipelines.py"
_TEST_PATH = "backend/tests/unit/api/test_pipelines.py"
_VENDORED_PATH = "node_modules/left-pad/index.js"

# ---------------------------------------------------------------------------
# push_mode — the privilege switch
# ---------------------------------------------------------------------------


class TestPushMode:
    def test_accepts_exactly_the_two_values(self) -> None:
        assert b.validate_push_mode("same_branch") is b.PushMode.SAME_BRANCH
        assert b.validate_push_mode("new_branch") is b.PushMode.NEW_BRANCH
        assert b.validate_push_mode(b.PushMode.NEW_BRANCH) is b.PushMode.NEW_BRANCH

    @pytest.mark.parametrize("bad", ["sideways", "same-branch", "NEW_BRANCH", "", 1, True, None])
    def test_refuses_anything_else(self, bad: object) -> None:
        with pytest.raises(b.PushModeError):
            b.validate_push_mode(bad)

    def test_absent_payload_resolves_to_same_branch_default(self) -> None:
        assert b.extract_push_mode({}) is None
        assert b.resolve_push_mode({}) is b.PushMode.SAME_BRANCH

    def test_present_value_is_extracted_and_validated(self) -> None:
        assert b.extract_push_mode({"push_mode": "new_branch"}) is b.PushMode.NEW_BRANCH
        with pytest.raises(b.PushModeError):
            b.extract_push_mode({"push_mode": "sideways"})

    def test_new_branch_name_is_deterministic(self) -> None:
        sha = "0123456789abcdef0123456789abcdef01234567"
        assert b.new_branch_name(42, sha) == "fixer/42-0123456"
        assert b.new_branch_name("42", sha) == b.new_branch_name(42, sha)

    @pytest.mark.parametrize(
        ("pr", "sha"),
        [
            (0, "0123456"),
            (-1, "0123456"),
            (1, "zzzzzzz"),
            (1, "abc"),
            (True, "0123456"),
            ("abc", "0123456"),
            ("0", "0123456"),
            (1, 1234567),
        ],
        ids=["zero", "negative", "non-hex-sha", "short-sha", "bool", "non-digit", "zero-string", "non-string-sha"],
    )
    def test_new_branch_name_refuses_bad_input(self, pr: object, sha: object) -> None:
        with pytest.raises(ValueError, match="must be"):
            b.new_branch_name(pr, sha)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Failure classes and attempt budgets
# ---------------------------------------------------------------------------


class TestFailureClasses:
    @pytest.mark.parametrize(
        ("description", "expected"),
        [
            ("ruff format --check failed", b.FailureClass.FORMATTING),
            ("prettier found formatting issues", b.FailureClass.FORMATTING),
            ("eslint reported 3 errors", b.FailureClass.LINT),
            ("mypy: type-check failed", b.FailureClass.TYPE),
            ("pytest: 2 failed", b.FailureClass.UNIT_TEST),
            ("integration tests failed", b.FailureClass.INTEGRATION_TEST),
            ("playwright e2e suite failed", b.FailureClass.INTEGRATION_TEST),
            ("the build could not compile", b.FailureClass.BUILD),
            ("something odd happened", b.FailureClass.OTHER),
            ("", b.FailureClass.OTHER),
            (None, b.FailureClass.OTHER),
        ],
        ids=[
            "ruff-format",
            "prettier",
            "eslint",
            "mypy",
            "pytest",
            "integration",
            "playwright",
            "build",
            "unknown",
            "blank",
            "none",
        ],
    )
    def test_classification(self, description: str | None, expected: b.FailureClass) -> None:
        assert b.failure_class_of(description) is expected

    def test_every_class_has_both_budgets(self) -> None:
        assert set(b.ATTEMPT_BUDGETS) == set(b.FAILURE_CLASSES)
        assert set(b.FOOTPRINT_BUDGETS) == set(b.FAILURE_CLASSES)

    def test_attempt_budget_is_keyed_by_failure_class(self) -> None:
        assert b.attempt_budget(b.FailureClass.FORMATTING) == 1
        assert b.attempt_budget(b.FailureClass.INTEGRATION_TEST) == 2
        assert b.attempt_budget("integration_test") == 2

    def test_unknown_class_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown failure class"):
            b.attempt_budget("paranoid")

    def test_budget_runs_out_when_the_limit_is_reached(self) -> None:
        first = b.attempt_budget_for(b.FailureClass.FORMATTING, 0)
        assert not first.exhausted()
        assert first.remaining() == 1
        second = b.attempt_budget_for(b.FailureClass.FORMATTING, 1)
        assert second.exhausted()
        assert second.remaining() == 0

    def test_negative_attempts_are_refused(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            b.attempt_budget_for(b.FailureClass.FORMATTING, -1)


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


class TestNoTestEditsGuard:
    @pytest.mark.parametrize(
        "path",
        [
            "backend/tests/unit/test_x.py",
            "tests/test_y.py",
            "backend/src/farna/api/test_routes.py",
            "src/foo_test.go",
            "src/foo.test.ts",
            "frontend/src/Foo.spec.ts",
            "conftest.py",
            "test_root.py",
            "e2e/login.spec.ts",
        ],
        ids=["unit", "root-tests", "test-prefixed", "go-suffix", "test-dot", "spec-dot", "conftest", "root-prefix", "e2e"],
    )
    def test_test_paths_are_recognised(self, path: str) -> None:
        assert b.is_test_path(path)

    @pytest.mark.parametrize(
        "path",
        ["backend/src/farna/api/routes/pipelines.py", "frontend/src/App.vue", "docs/testing.md", "latest_release.py"],
    )
    def test_non_test_paths_are_not_flagged(self, path: str) -> None:
        assert not b.is_test_path(path)

    @pytest.mark.parametrize("bad", [None, "", 123], ids=["none", "empty", "non-string"])
    def test_non_path_values_are_not_test_paths(self, bad: object) -> None:
        assert not b.is_test_path(bad)  # type: ignore[arg-type]

    def test_test_file_paths_lists_only_tests(self) -> None:
        assert b.test_file_paths([_SAFE_PATH, _TEST_PATH]) == (_TEST_PATH,)

    def test_a_fix_that_edits_a_test_is_refused_with_the_path(self) -> None:
        verdict = b.evaluate_scoped_changes([_TEST_PATH], b.FailureClass.UNIT_TEST)
        assert not verdict.allowed
        assert any(_TEST_PATH in reason for reason in verdict.reasons)


class TestFootprintGuard:
    def test_a_fix_inside_the_scope_is_allowed(self) -> None:
        verdict = b.evaluate_scoped_changes([_SAFE_PATH], b.FailureClass.INTEGRATION_TEST)
        assert verdict.allowed
        assert not verdict.reasons

    def test_vendored_paths_are_refused(self) -> None:
        verdict = b.evaluate_scoped_changes([_VENDORED_PATH], b.FailureClass.LINT)
        assert not verdict.allowed
        assert any("vendored" in reason for reason in verdict.reasons)

    @pytest.mark.parametrize(
        "path",
        [
            "frontend/node_modules/left-pad/index.js",
            "backend/.venv/lib/python3.12/site-packages/x.py",
            "frontend/dist/app.js",
            "frontend/vendor/x.js",
            "frontend/.pnpm-store/v3/index.json",
            "backend/build/lib/farna/x.py",
        ],
        ids=["nested-node_modules", "nested-venv", "nested-dist", "nested-vendor", "nested-pnpm-store", "nested-build"],
    )
    def test_nested_vendored_or_generated_paths_are_refused(self, path: str) -> None:
        assert b.is_forbidden_path(path)
        verdict = b.evaluate_scoped_changes([path], b.FailureClass.LINT)
        assert not verdict.allowed
        assert any("vendored" in reason for reason in verdict.reasons)

    @pytest.mark.parametrize(
        "path",
        [
            "frontend/src/utils/distribution.ts",
            "backend/src/farna/core/builders/pipeline.py",
            "docs/product-map/build/dashboard.md",
            "docs/vendor-notes.md",
        ],
        ids=["distribution", "builders", "product-map-build-docs", "vendor-notes"],
    )
    def test_look_alike_paths_are_not_refused(self, path: str) -> None:
        assert not b.is_forbidden_path(path)
        assert b.evaluate_scoped_changes([path], b.FailureClass.LINT).allowed

    @pytest.mark.parametrize("bad", [None, "", 123], ids=["none", "empty", "non-string"])
    def test_non_path_values_are_not_forbidden(self, bad: object) -> None:
        assert not b.is_forbidden_path(bad)  # type: ignore[arg-type]

    def test_scope_widening_beyond_the_file_budget_is_refused(self) -> None:
        many = [f"backend/src/file_{i}.py" for i in range(6)]
        verdict = b.evaluate_scoped_changes(many, b.FailureClass.FORMATTING)
        assert not verdict.allowed
        assert any("footprint budget" in reason for reason in verdict.reasons)

    def test_declared_allowed_paths_narrow_the_scope(self) -> None:
        verdict = b.evaluate_scoped_changes(
            [_SAFE_PATH],
            b.FailureClass.LINT,
            allowed_paths=["backend/src/farna/api/"],
        )
        assert verdict.allowed
        outside = b.evaluate_scoped_changes(
            ["frontend/src/App.vue"],
            b.FailureClass.LINT,
            allowed_paths=["backend/src/farna/api/"],
        )
        assert not outside.allowed
        assert any("declared scope" in reason for reason in outside.reasons)

    def test_caller_can_override_the_file_cap(self) -> None:
        verdict = b.evaluate_scoped_changes(
            [f"backend/src/file_{i}.py" for i in range(4)],
            b.FailureClass.FORMATTING,
            max_changed_files=10,
        )
        assert verdict.allowed


# ---------------------------------------------------------------------------
# Escalation record — the evidence
# ---------------------------------------------------------------------------


class TestEscalationRecord:
    @pytest.mark.parametrize("reason_code", b.REASON_CODES)
    def test_every_reason_code_produces_a_named_reason(self, reason_code: str) -> None:
        record = b.build_escalation_record(
            reason_code=reason_code,
            failure_class=b.FailureClass.INTEGRATION_TEST,
            attempts_used=1,
            push_mode=b.PushMode.SAME_BRANCH,
        )
        assert record.reason_code == reason_code
        assert record.reason
        assert record.push_mode == "same_branch"
        assert record.attempt_budget == 2

    def test_record_is_json_serialisable(self) -> None:
        record = b.build_escalation_record(
            reason_code=b.REASON_FOOTPRINT_EXCEEDED,
            failure_class=b.FailureClass.FORMATTING,
            attempts_used=0,
            push_mode="new_branch",
            changed_paths=["a.py", "b.py"],
        )
        assert json.loads(json.dumps(record.to_json()))["reason_code"] == b.REASON_FOOTPRINT_EXCEEDED

    def test_budget_exhausted_reason_names_the_class_and_budget(self) -> None:
        record = b.build_escalation_record(
            reason_code=b.REASON_ATTEMPT_BUDGET_EXHAUSTED,
            failure_class=b.FailureClass.FORMATTING,
            attempts_used=1,
            push_mode=b.PushMode.SAME_BRANCH,
        )
        assert "formatting" in record.reason
        assert "1" in record.reason

    def test_test_edit_reason_names_the_test_path(self) -> None:
        record = b.build_escalation_record(
            reason_code=b.REASON_TEST_EDIT_REFUSED,
            failure_class=b.FailureClass.UNIT_TEST,
            attempts_used=0,
            push_mode=b.PushMode.SAME_BRANCH,
            changed_paths=[_TEST_PATH],
        )
        assert _TEST_PATH in record.reason

    def test_success_still_names_a_reason(self) -> None:
        succeeded = b.build_escalation_record(
            reason_code=b.REASON_FIX_SUCCEEDED,
            failure_class=b.FailureClass.LINT,
            attempts_used=0,
            push_mode=b.PushMode.NEW_BRANCH,
            detail="commit abc123",
        )
        assert "fix applied" in succeeded.reason
        assert "abc123" in succeeded.reason
        no_fix = b.build_escalation_record(
            reason_code=b.REASON_NO_FIX_NEEDED,
            failure_class=b.FailureClass.LINT,
            attempts_used=0,
            push_mode=b.PushMode.SAME_BRANCH,
        )
        assert no_fix.reason

    def test_unknown_reason_code_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown escalation reason_code"):
            b.build_escalation_record(
                reason_code="because",
                failure_class=b.FailureClass.OTHER,
                attempts_used=0,
                push_mode=b.PushMode.SAME_BRANCH,
            )

    def test_invalid_push_mode_is_refused(self) -> None:
        with pytest.raises(b.PushModeError):
            b.build_escalation_record(
                reason_code=b.REASON_FIX_SUCCEEDED,
                failure_class=b.FailureClass.OTHER,
                attempts_used=0,
                push_mode="sideways",
            )


# ---------------------------------------------------------------------------
# Router rules proved through the real engine (drift-proof)
# ---------------------------------------------------------------------------


class TestBudgetRouter:
    @pytest.mark.parametrize(
        ("failure_class", "attempts_used", "expected"),
        [
            (b.FailureClass.FORMATTING, 0, b.NODE_FIXER),
            (b.FailureClass.FORMATTING, 1, b.NODE_ESCALATE_BUDGET),
            (b.FailureClass.INTEGRATION_TEST, 0, b.NODE_FIXER),
            (b.FailureClass.INTEGRATION_TEST, 1, b.NODE_FIXER),
            (b.FailureClass.INTEGRATION_TEST, 2, b.NODE_ESCALATE_BUDGET),
        ],
    )
    def test_formatting_and_integration_get_their_own_budgets(
        self,
        failure_class: b.FailureClass,
        attempts_used: int,
        expected: str,
    ) -> None:
        routed = _run_router(b.build_budget_guard_rules(), _budget_state(failure_class, attempts_used))
        assert routed == expected
        # Cross-check: the router and the Python guard agree.
        verdict = b.evaluate_attempt_budget(failure_class, attempts_used)
        assert (routed == b.NODE_FIXER) is verdict.allowed

    def test_missing_attempts_means_first_attempt_and_proceeds(self) -> None:
        state = {"output": {"failure_class": "integration_test"}, "run_context": {"input": {}}}
        assert _run_router(b.build_budget_guard_rules(), state) == b.NODE_FIXER

    def test_missing_failure_class_falls_through_to_the_fixer(self) -> None:
        state = {"run_context": {"input": {"attempts_used": 5}}}
        assert _run_router(b.build_budget_guard_rules(), state) == b.NODE_FIXER

    def test_has_a_default_rule(self) -> None:
        assert any(rule.get("default") for rule in b.build_budget_guard_rules())


class TestTestFileRouter:
    @pytest.mark.parametrize("path", [_TEST_PATH, "src/foo.spec.ts", "conftest.py"])
    def test_a_fix_that_edits_a_test_routes_to_the_escalation(self, path: str) -> None:
        routed = _run_router(b.build_test_file_guard_rules(), _change_state(b.FailureClass.UNIT_TEST, [path]))
        assert routed == b.NODE_ESCALATE_TEST
        assert not b.evaluate_scoped_changes([path], b.FailureClass.UNIT_TEST).allowed

    def test_a_safe_fix_proceeds_to_the_footprint_guard(self) -> None:
        routed = _run_router(b.build_test_file_guard_rules(), _change_state(b.FailureClass.UNIT_TEST, [_SAFE_PATH]))
        assert routed == b.NODE_FOOTPRINT_GUARD

    def test_malformed_changed_paths_never_crash_the_router(self) -> None:
        router = make_router_node_fn({"rules": b.build_test_file_guard_rules()}, node_id="guard")
        assert router({"output": {"changed_paths": "backend/tests/test_x.py"}, "run_context": {"input": {}}}) == b.NODE_FOOTPRINT_GUARD
        assert router({"output": {"changed_paths": [123, {"x": 1}]}, "run_context": {"input": {}}}) == b.NODE_FOOTPRINT_GUARD


class TestFootprintRouter:
    def test_too_many_files_routes_to_escalation(self) -> None:
        many = [f"backend/src/file_{i}.py" for i in range(6)]
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.FORMATTING, many))
        assert routed == b.NODE_ESCALATE_FOOTPRINT

    def test_vendored_path_routes_to_escalation(self) -> None:
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.LINT, [_VENDORED_PATH]))
        assert routed == b.NODE_ESCALATE_FOOTPRINT

    @pytest.mark.parametrize(
        "path",
        [
            "frontend/node_modules/left-pad/index.js",
            "backend/.venv/lib/x.py",
            "frontend/dist/app.js",
            "frontend/vendor/x.js",
        ],
        ids=["nested-node_modules", "nested-venv", "nested-dist", "nested-vendor"],
    )
    def test_nested_forbidden_path_routes_to_escalation(self, path: str) -> None:
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.LINT, [path]))
        assert routed == b.NODE_ESCALATE_FOOTPRINT
        assert not b.evaluate_scoped_changes([path], b.FailureClass.LINT).allowed

    @pytest.mark.parametrize("path", b.FORBIDDEN_PATH_SEGMENTS, ids=list(b.FORBIDDEN_PATH_SEGMENTS))
    def test_a_bare_forbidden_segment_path_routes_to_escalation(self, path: str) -> None:
        """A path that is exactly a forbidden segment name drifts no longer.

        ``is_forbidden_path`` matches a bare segment (``node_modules``); the
        router predicate must reach the same verdict, not only for rooted or
        nested forms.
        """
        assert b.is_forbidden_path(path)
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.LINT, [path]))
        assert routed == b.NODE_ESCALATE_FOOTPRINT

    def test_authored_product_map_build_docs_are_not_generated_output(self) -> None:
        path = "docs/product-map/build/dashboard.md"
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.LINT, [path]))
        assert routed == b.NODE_PUSH_ROUTE
        assert b.evaluate_scoped_changes([path], b.FailureClass.LINT).allowed

    def test_a_scoped_fix_proceeds_to_the_push_mode_route(self) -> None:
        routed = _run_router(b.build_footprint_guard_rules(), _change_state(b.FailureClass.INTEGRATION_TEST, [_SAFE_PATH]))
        assert routed == b.NODE_PUSH_ROUTE

    def test_a_caller_supplied_cap_is_respected(self) -> None:
        routed = _run_router(
            b.build_footprint_guard_rules(),
            _change_state(b.FailureClass.FORMATTING, [_SAFE_PATH], max_changed_files=0),
        )
        assert routed == b.NODE_ESCALATE_FOOTPRINT

    def test_a_missing_failure_class_uses_the_default_footprint(self) -> None:
        many = {"output": {"changed_paths": [f"backend/src/file_{i}.py" for i in range(4)]}, "run_context": {"input": {}}}
        assert _run_router(b.build_footprint_guard_rules(), many) == b.NODE_ESCALATE_FOOTPRINT
        few = {"output": {"changed_paths": many["output"]["changed_paths"][:2]}, "run_context": {"input": {}}}
        assert _run_router(b.build_footprint_guard_rules(), few) == b.NODE_PUSH_ROUTE


class TestPushModeRouter:
    def test_new_branch_routes_to_the_new_branch_writer(self) -> None:
        state = {"run_context": {"input": {"push_mode": "new_branch"}}}
        assert _run_router(b.build_push_mode_router_rules(), state) == b.NODE_PUSH_NEW

    @pytest.mark.parametrize("state", [{}, {"run_context": {"input": {}}}, {"run_context": {"input": {"push_mode": "same_branch"}}}])
    def test_absent_or_same_branch_routes_to_the_same_branch_writer(self, state: dict[str, Any]) -> None:
        assert _run_router(b.build_push_mode_router_rules(), state) == b.NODE_COMMIT_SAME

    def test_has_a_default_rule(self) -> None:
        assert any(rule.get("default") for rule in b.build_push_mode_router_rules())

    def test_all_guard_rules_are_valid_jmespath(self) -> None:
        for rules in (
            b.build_budget_guard_rules(),
            b.build_test_file_guard_rules(),
            b.build_footprint_guard_rules(),
            b.build_push_mode_router_rules(),
        ):
            for rule in rules:
                if "guard" in rule:
                    assert jmespath.compile(rule["guard"]) is not None


# ---------------------------------------------------------------------------
# Content integrity + seed registration + materialisation
# ---------------------------------------------------------------------------


class TestContentAndSeed:
    def test_expected_primitives_are_registered(self) -> None:
        expected = [
            (b.FAILURE_SCHEMA_SLUG, "schema"),
            (b.ESCALATION_SCHEMA_SLUG, "schema"),
            (b.PIPELINE_SLUG, "pipeline_template"),
            (b.COLLECTION_SLUG, "library_collection"),
        ]
        for slug, primitive_type in expected:
            primitive = _primitive_by_slug(slug)
            assert primitive.primitive_type == primitive_type

    def test_collection_is_published(self) -> None:
        assert _primitive_by_slug(b.COLLECTION_SLUG).status == "published"

    def test_pins_resolve_within_the_builtin_registry(self) -> None:
        collection = _primitive_by_slug(b.COLLECTION_SLUG)
        known = {(p.slug, p.version) for p in _seed_data._BUILTIN_PRIMITIVES}
        for pin in collection.content_json["manifest_pins"]:
            assert (pin["slug"], pin["version"]) in known

    def test_pipeline_declares_no_triggers(self) -> None:
        assert not template_declares_triggers(_primitive_by_slug(b.PIPELINE_SLUG).content_json)

    def test_pipeline_has_the_guards_and_both_write_paths(self) -> None:
        nodes = b.BRANCH_FIXER_PIPELINE["graph_nodes"]
        node_ids = {node["id"] for node in nodes}
        assert {
            b.NODE_BUDGET_GUARD,
            b.NODE_TEST_GUARD,
            b.NODE_FOOTPRINT_GUARD,
            b.NODE_PUSH_ROUTE,
            b.NODE_COMMIT_SAME,
            b.NODE_PUSH_NEW,
            b.NODE_ESCALATE_BUDGET,
            b.NODE_ESCALATE_TEST,
            b.NODE_ESCALATE_FOOTPRINT,
        } <= node_ids

    def test_push_mode_route_targets_both_writers_with_a_default(self) -> None:
        router = next(node for node in b.BRANCH_FIXER_PIPELINE["graph_nodes"] if node["id"] == b.NODE_PUSH_ROUTE)
        rules = router["router_config"]["rules"]
        targets = {rule.get("target") for rule in rules}
        assert {b.NODE_COMMIT_SAME, b.NODE_PUSH_NEW} <= targets
        assert any(rule.get("default") for rule in rules)

    def test_same_branch_agent_commits_to_the_branch_and_new_branch_never_touches_it(self) -> None:
        agents = b.BRANCH_FIXER_PIPELINE["agents"]
        same = next(agent for agent in agents if agent["name"] == "Commit Fix To Review Branch")
        new = next(agent for agent in agents if agent["name"] == "Push Fix To New Branch")
        assert "Never push to main" in same["prompt_template"]
        assert "NEVER force-push" in same["prompt_template"]
        assert "NEVER touch the branch under review" in new["prompt_template"]
        assert "fixer/<pr-number>-<7-char short sha>" in new["prompt_template"]
        assert "NEVER push to main" in new["prompt_template"]

    def test_collection_ships_the_guards_push_mode_and_evidence(self) -> None:
        content = b.BRANCH_FIXER_COLLECTION
        assert content["push_mode"]["default"] == "same_branch"
        assert set(content["push_mode"]["values"]) == {"same_branch", "new_branch"}
        assert set(content["attempt_budget"]["by_failure_class"]) == {item.value for item in b.FAILURE_CLASSES}
        assert content["footprint"]["forbidden_path_segments"]
        assert content["footprint"]["forbidden_path_exempt_prefixes"]
        assert set(content["escalation_record"]["reason_codes"]) == set(b.REASON_CODES)
        assert "failure_class" in content["evidence"]["run_record"]

    def test_schemas_require_the_contract(self) -> None:
        assert {"failure_class", "reasons"} <= set(b.FAILURE_CLASSIFICATION_SCHEMA["required"])
        assert {"reason_code", "reason", "failure_class", "attempts_used", "attempt_budget", "push_mode"} <= set(b.ESCALATION_RECORD_SCHEMA["required"])

    def test_collection_materialises_a_routed_pipeline(self) -> None:
        collection = _primitive_by_slug(b.COLLECTION_SLUG)
        pins = [_primitive_by_slug(pin["slug"]) for pin in collection.content_json["manifest_pins"]]
        bundle = _build_bundle_from_pins(pins)
        graph_nodes = bundle["pipeline"]["graph_nodes_json"]
        router = next(node for node in graph_nodes if node.get("node_type") == "router")
        node_ids = {node["id"] for node in graph_nodes}
        # Router rule targets are remapped to the freshly materialised node ids.
        assert {rule.get("target") for rule in router["router_config"]["rules"]} <= node_ids
        assert len(bundle["agents"]) == 7
        assert len(bundle["schemas"]) == 2

    def test_real_run_seed_supplies_push_mode_to_the_router(self) -> None:
        snapshot = _MagicSnapshot()
        state = _seed_state(snapshot, {"push_mode": "new_branch"})
        assert state["run_context"]["input"]["push_mode"] == "new_branch"
        assert _run_router(b.build_push_mode_router_rules(), state) == b.NODE_PUSH_NEW
        default_state = _seed_state(snapshot, {})
        assert _run_router(b.build_push_mode_router_rules(), default_state) == b.NODE_COMMIT_SAME


class _MagicSnapshot:
    """Minimal snapshot stub for ``_seed_state`` (mirrors the risk-test helper)."""

    run_context_defaults: ClassVar[dict[str, Any]] = {}
    default_autonomy_level: ClassVar[None] = None
    max_autonomy_level: ClassVar[None] = None
