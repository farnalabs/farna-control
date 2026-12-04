"""FAR-2939 — the two entries ship a disabled weekly schedule and the right roles."""

from __future__ import annotations

from farna.core.continuous_improvement import content
from farna.core.continuous_improvement.runtime import (
    ROLE_BUG_HUNTER_OUTPUT,
    ROLE_COVERAGE,
    ROLE_IMPROVE_CODEBASE_OUTPUT,
)
from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG
from farna.core.library_service.install import (
    _normalise_trigger_declaration,
    collect_trigger_declarations,
)


def _node_by_role(pipeline: dict, role: str) -> dict:
    for node in pipeline["graph_nodes"]:
        if node.get("role") == role:
            return node
    raise AssertionError(f"no node with role {role!r}")


def test_both_collections_ship() -> None:
    assert ("library_collection", "improve-codebase") in _BUILTIN_BY_SLUG
    assert ("library_collection", "bug-hunter") in _BUILTIN_BY_SLUG
    assert ("pipeline_template", content.IMPROVE_CODEBASE_PIPELINE_SLUG) in _BUILTIN_BY_SLUG
    assert ("pipeline_template", content.BUG_HUNTER_PIPELINE_SLUG) in _BUILTIN_BY_SLUG


def test_each_pipeline_declares_a_disabled_weekly_cron_trigger() -> None:
    for pipeline in (content.IMPROVE_CODEBASE_PIPELINE, content.BUG_HUNTER_PIPELINE):
        triggers = pipeline["triggers"]
        assert len(triggers) == 1
        trigger = triggers[0]
        assert trigger["trigger_type"] == "cron"
        assert trigger["active"] is False
        assert trigger["cron_expression"] == content.WEEKLY_CRON_EXPRESSION
        assert trigger["daily_spend_limit"] == content.WEEKLY_DAILY_SPEND_LIMIT
        assert trigger["daily_spend_limit"] > 0


def test_the_install_path_collects_the_disabled_trigger() -> None:
    """The trigger the template declares is what install materialises."""
    declarations = collect_trigger_declarations(content.IMPROVE_CODEBASE_PIPELINE, owner="Improve Codebase")
    assert len(declarations) == 1
    assert declarations[0]["active"] is False
    assert declarations[0]["trigger_type"] == "cron"


def test_the_install_normaliser_accepts_the_disabled_trigger() -> None:
    """The declaration survives install's own validation unchanged."""
    declaration = collect_trigger_declarations(content.BUG_HUNTER_PIPELINE, owner="Bug Hunter")[0]
    fields = _normalise_trigger_declaration(declaration, owner="Bug Hunter", seen_names=set())
    assert fields["active"] is False
    assert fields["trigger_type"] == "cron"
    assert fields["cron_expression"] == content.WEEKLY_CRON_EXPRESSION
    assert fields["daily_spend_limit"] == content.WEEKLY_DAILY_SPEND_LIMIT


def test_pipeline_roles_select_the_right_output_contract() -> None:
    improve = _node_by_role(content.IMPROVE_CODEBASE_PIPELINE, ROLE_IMPROVE_CODEBASE_OUTPUT)
    bug = _node_by_role(content.BUG_HUNTER_PIPELINE, ROLE_BUG_HUNTER_OUTPUT)
    assert improve["node_type"] == "agent"
    assert bug["node_type"] == "agent"
    for pipeline in (content.IMPROVE_CODEBASE_PIPELINE, content.BUG_HUNTER_PIPELINE):
        assert _node_by_role(pipeline, ROLE_COVERAGE)["node_type"] == "agent"


def test_the_bug_hunter_pipeline_has_no_pull_request_publishing_node() -> None:
    """Structural proof: the bug-hunter graph contains only agent nodes."""
    node_types = {node["node_type"] for node in content.BUG_HUNTER_PIPELINE["graph_nodes"]}
    assert node_types == {"agent"}
    # And no node declares a pull-request output kind.
    for node in content.BUG_HUNTER_PIPELINE["graph_nodes"]:
        assert node.get("role") != "improve_codebase_output"


def test_the_scout_schema_caps_findings_at_one() -> None:
    """The schema enforces the entry's 'at most one finding per run' promise."""
    findings = content.SCOUT_OUTPUT_SCHEMA["properties"]["findings"]
    assert findings["maxItems"] == 1
